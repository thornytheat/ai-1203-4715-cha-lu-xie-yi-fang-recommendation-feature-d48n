from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Iterable, Sequence

from .contracts import (
    ChargeLineItem,
    PolicyConflictRecord,
    PolicyResolutionResult,
    PolicyWindowRule,
    StayCostBreakdown,
    TravelBookingContext,
    VALID_INTERVAL_BOUNDS,
)


def parse_iso_timestamp(value: str | datetime) -> datetime:
    """Parse an ISO-8601 timestamp and ensure timezone awareness."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        normalized = value.strip()
        if normalized.endswith("Z"):
            normalized = normalized[:-1] + "+00:00"
        parsed = datetime.fromisoformat(normalized)
    else:
        raise ValueError(f"Unsupported timestamp value: {value!r}")
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def to_exact_decimal(value: Any, field_name: str = "amount") -> Decimal:
    """Convert string/int/Decimal/float inputs into exact Decimal via str."""
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{field_name} must be finite")
        return value
    if isinstance(value, bool):
        raise ValueError(f"{field_name} cannot be boolean")
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError(f"{field_name} must be finite")
        return Decimal(str(value))
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "")
        try:
            converted = Decimal(cleaned)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid decimal for {field_name}: {value!r}") from exc
        if not converted.is_finite():
            raise ValueError(f"{field_name} must be finite")
        return converted
    raise ValueError(f"Unsupported numeric type for {field_name}: {type(value).__name__}")


class TravelPolicyCodecService:
    """Decodes corporate travel context, checks window overlaps, and computes exact costs."""

    def __init__(self, policy_config: dict[str, Any]) -> None:
        self._config = dict(policy_config)
        self._bundle_version = str(policy_config.get("policy_bundle_version", "corp-policy-default"))
        self._quant = to_exact_decimal(policy_config.get("price_quantization", "0.01"), "price_quantization")
        self._default_tax_rate = to_exact_decimal(
            policy_config.get("default_tax_rate", "0.06"),
            "default_tax_rate",
        )
        self._default_service_rate = to_exact_decimal(
            policy_config.get("default_service_fee_rate", "0.025"),
            "default_service_fee_rate",
        )
        self._city_tier_caps: dict[str, dict[str, Decimal]] = {}
        for tier, grade_map in (policy_config.get("city_tier_caps") or {}).items():
            self._city_tier_caps[str(tier)] = {
                str(grade): to_exact_decimal(cap, f"city_tier_caps.{tier}.{grade}")
                for grade, cap in grade_map.items()
            }
        self._base_windows = tuple(
            self.parse_policy_window(raw_rule)
            for raw_rule in (policy_config.get("policy_windows") or [])
        )

    @property
    def policy_bundle_version(self) -> str:
        return self._bundle_version

    @property
    def quantization_step(self) -> Decimal:
        return self._quant

    def quantize_money(self, amount: Decimal) -> Decimal:
        return amount.quantize(self._quant, rounding=ROUND_HALF_UP)

    def parse_policy_window(self, raw: dict[str, Any]) -> PolicyWindowRule:
        bounds = str(raw.get("interval_bounds", "[)")).strip()
        if bounds not in VALID_INTERVAL_BOUNDS:
            raise ValueError(f"Invalid interval_bounds {bounds!r}; allowed: {sorted(VALID_INTERVAL_BOUNDS)}")
        start_ts = parse_iso_timestamp(raw["effective_from"])
        end_ts = parse_iso_timestamp(raw["effective_to"])
        if end_ts < start_ts:
            raise ValueError(f"Policy rule {raw.get('rule_id')} has effective_to < effective_from")
        if end_ts == start_ts and bounds != "[]":
            raise ValueError(f"Policy rule {raw.get('rule_id')} defines an empty interval")
        return PolicyWindowRule(
            rule_id=str(raw["rule_id"]).strip(),
            version=str(raw.get("version", self._bundle_version)).strip(),
            city_tier=str(raw["city_tier"]).strip(),
            employee_grade=str(raw["employee_grade"]).strip(),
            max_nightly_cap=self.quantize_money(to_exact_decimal(raw["max_nightly_cap"], "max_nightly_cap")),
            breakfast_allowance=self.quantize_money(
                to_exact_decimal(raw.get("breakfast_allowance", "0.00"), "breakfast_allowance")
            ),
            max_commute_km=to_exact_decimal(raw.get("max_commute_km", "8.00"), "max_commute_km").quantize(
                Decimal("0.01"),
                rounding=ROUND_HALF_UP,
            ),
            require_free_cancel=bool(raw.get("require_free_cancel", False)),
            effective_from=start_ts,
            effective_to=end_ts,
            interval_bounds=bounds,
        )

    @staticmethod
    def contains_timestamp(rule: PolicyWindowRule, timestamp: datetime) -> bool:
        target = parse_iso_timestamp(timestamp)
        left_ok = target >= rule.effective_from if rule.left_closed() else target > rule.effective_from
        right_ok = target <= rule.effective_to if rule.right_closed() else target < rule.effective_to
        return left_ok and right_ok

    @staticmethod
    def intervals_overlap(left: PolicyWindowRule, right: PolicyWindowRule) -> tuple[bool, datetime, datetime, str]:
        """Check whether two policy effective intervals intersect with explicit bound semantics."""
        if left.effective_from >= right.effective_from:
            overlap_start = left.effective_from
            start_closed = (
                left.left_closed() and right.left_closed()
                if left.effective_from == right.effective_from
                else left.left_closed()
            )
        else:
            overlap_start = right.effective_from
            start_closed = right.left_closed()

        if left.effective_to <= right.effective_to:
            overlap_end = left.effective_to
            end_closed = (
                left.right_closed() and right.right_closed()
                if left.effective_to == right.effective_to
                else left.right_closed()
            )
        else:
            overlap_end = right.effective_to
            end_closed = right.right_closed()

        if overlap_start < overlap_end:
            return True, overlap_start, overlap_end, "interior_interval_overlap"
        if overlap_start == overlap_end and start_closed and end_closed:
            return True, overlap_start, overlap_end, "closed_boundary_point_overlap"
        return False, overlap_start, overlap_end, "disjoint"

    def detect_policy_window_overlaps(
        self,
        rules: Sequence[PolicyWindowRule] | None = None,
    ) -> list[PolicyConflictRecord]:
        """Detect overlapping policy windows sharing the same city_tier and employee_grade."""
        active_rules = list(self._base_windows if rules is None else rules)
        conflicts: list[PolicyConflictRecord] = []
        for left_idx in range(len(active_rules)):
            left_rule = active_rules[left_idx]
            for right_idx in range(left_idx + 1, len(active_rules)):
                right_rule = active_rules[right_idx]
                if (
                    left_rule.city_tier != right_rule.city_tier
                    or left_rule.employee_grade != right_rule.employee_grade
                ):
                    continue
                overlapped, overlap_start, overlap_end, reason = self.intervals_overlap(left_rule, right_rule)
                if overlapped:
                    conflicts.append(
                        PolicyConflictRecord(
                            left_rule_id=left_rule.rule_id,
                            right_rule_id=right_rule.rule_id,
                            city_tier=left_rule.city_tier,
                            employee_grade=left_rule.employee_grade,
                            overlap_start=overlap_start,
                            overlap_end=overlap_end,
                            reason=reason,
                        )
                    )
        return conflicts

    def resolve_booking_context(
        self,
        request_payload: dict[str, Any],
        override_windows: Sequence[dict[str, Any]] | None = None,
    ) -> PolicyResolutionResult:
        """Parse booking request and bind it to an effective corporate policy window."""
        rules = (
            tuple(self.parse_policy_window(item) for item in override_windows)
            if override_windows is not None
            else self._base_windows
        )
        all_conflicts = self.detect_policy_window_overlaps(rules)

        city_tier = str(request_payload.get("city_tier", "tier1")).strip()
        employee_grade = str(request_payload.get("employee_grade", "L2")).strip()
        booking_ts = parse_iso_timestamp(request_payload["booking_timestamp"])
        nights = int(request_payload.get("nights", 1))
        if nights <= 0:
            raise ValueError("nights must be a positive integer")

        matched_rules = [
            rule
            for rule in rules
            if rule.city_tier == city_tier
            and rule.employee_grade == employee_grade
            and self.contains_timestamp(rule, booking_ts)
        ]
        relevant_conflicts = [
            conflict
            for conflict in all_conflicts
            if conflict.city_tier == city_tier and conflict.employee_grade == employee_grade
        ]
        matched_conflict_ids: list[str] = []
        if len(matched_rules) > 1:
            matched_conflict_ids = sorted(rule.rule_id for rule in matched_rules)
        elif relevant_conflicts:
            matched_rule_ids = {rule.rule_id for rule in matched_rules}
            for conflict in relevant_conflicts:
                if conflict.left_rule_id in matched_rule_ids or conflict.right_rule_id in matched_rule_ids:
                    matched_conflict_ids.extend([conflict.left_rule_id, conflict.right_rule_id])
            matched_conflict_ids = sorted(set(matched_conflict_ids))

        if matched_rules:
            # Deterministic tie-break: stricter cap first, then lexicographical rule_id
            selected = sorted(
                matched_rules,
                key=lambda item: (item.max_nightly_cap, item.effective_from, item.rule_id),
            )[0]
            matched_rule_id = selected.rule_id
            matched_rule_version = selected.version
            max_nightly_cap = selected.max_nightly_cap
            breakfast_allowance = selected.breakfast_allowance
            max_commute_km = selected.max_commute_km
            require_free_cancel = selected.require_free_cancel
            resolution_status = "conflict_detected_strict_cap_applied" if matched_conflict_ids else "matched"
        else:
            fallback_cap = self._city_tier_caps.get(city_tier, {}).get(employee_grade, Decimal("500.00"))
            matched_rule_id = f"FALLBACK-{city_tier.upper()}-{employee_grade.upper()}"
            matched_rule_version = self._bundle_version
            max_nightly_cap = self.quantize_money(fallback_cap)
            breakfast_allowance = Decimal("50.00")
            max_commute_km = Decimal("7.00")
            require_free_cancel = False
            resolution_status = "fallback_tier_cap"

        tax_rate = to_exact_decimal(request_payload.get("tax_rate", self._default_tax_rate), "tax_rate")
        service_fee_rate = to_exact_decimal(
            request_payload.get("service_fee_rate", self._default_service_rate),
            "service_fee_rate",
        )
        context = TravelBookingContext(
            request_id=str(request_payload["request_id"]).strip(),
            employee_id=str(request_payload["employee_id"]).strip(),
            department_code=str(request_payload.get("department_code", "CORP-OPS")).strip(),
            city_code=str(request_payload.get("city_code", "SHA")).strip(),
            city_tier=city_tier,
            district_code=str(request_payload.get("district_code", "CBD")).strip(),
            employee_grade=employee_grade,
            booking_timestamp=booking_ts,
            nights=nights,
            need_breakfast=bool(request_payload.get("need_breakfast", True)),
            require_vat_invoice=bool(request_payload.get("require_vat_invoice", True)),
            policy_bundle_version=self._bundle_version,
            matched_rule_id=matched_rule_id,
            matched_rule_version=matched_rule_version,
            max_nightly_cap=max_nightly_cap,
            breakfast_allowance=breakfast_allowance,
            max_commute_km=max_commute_km,
            require_free_cancel=require_free_cancel,
            tax_rate=tax_rate,
            service_fee_rate=service_fee_rate,
            has_policy_overlap_conflict=bool(matched_conflict_ids),
            conflict_rule_ids=tuple(matched_conflict_ids),
        )
        return PolicyResolutionResult(
            context=context,
            active_rules=tuple(matched_rules),
            conflicts=tuple(all_conflicts),
            resolution_status=resolution_status,
        )

    def accumulate_stay_charges(
        self,
        line_items: Iterable[ChargeLineItem],
        nights: int,
        max_nightly_cap: Decimal,
    ) -> StayCostBreakdown:
        """Accumulate stay line items with exact Decimal arithmetic and minimal-tick quantization."""
        if nights <= 0:
            raise ValueError("nights must be positive")
        subtotal = Decimal("0.00")
        tax_total = Decimal("0.00")
        service_fee_total = Decimal("0.00")
        for item in line_items:
            if item.quantity < 0:
                raise ValueError(f"Negative quantity for line item {item.label}")
            line_base = self.quantize_money(item.unit_amount * Decimal(item.quantity))
            line_tax = self.quantize_money(line_base * item.tax_rate)
            line_service = self.quantize_money(line_base * item.service_fee_rate)
            subtotal += line_base
            tax_total += line_tax
            service_fee_total += line_service

        subtotal = self.quantize_money(subtotal)
        tax_total = self.quantize_money(tax_total)
        service_fee_total = self.quantize_money(service_fee_total)
        grand_total = self.quantize_money(subtotal + tax_total + service_fee_total)
        nightly_effective = self.quantize_money(grand_total / Decimal(nights))
        over_cap = self.quantize_money(max(Decimal("0.00"), nightly_effective - max_nightly_cap))
        return StayCostBreakdown(
            subtotal=subtotal,
            tax_total=tax_total,
            service_fee_total=service_fee_total,
            grand_total=grand_total,
            nightly_effective_rate=nightly_effective,
            over_cap_amount=over_cap,
            within_policy_cap=(nightly_effective <= max_nightly_cap),
            quantization_step=self._quant,
        )

    def compute_batch_reimbursement_total(self, amounts: Iterable[Any]) -> Decimal:
        """Accurately sum arbitrary number of monetary amounts without binary float drift."""
        running_total = Decimal("0.00")
        for raw_amount in amounts:
            exact_val = to_exact_decimal(raw_amount, "reimbursement_amount")
            running_total += self.quantize_money(exact_val)
        return self.quantize_money(running_total)
