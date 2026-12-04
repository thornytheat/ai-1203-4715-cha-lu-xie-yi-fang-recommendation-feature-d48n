from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

VALID_INTERVAL_BOUNDS = frozenset({"[)", "[]", "()", "(]"})


@dataclass(frozen=True)
class PolicyWindowRule:
    """Enterprise corporate hotel policy rule with explicit interval semantics."""

    rule_id: str
    version: str
    city_tier: str
    employee_grade: str
    max_nightly_cap: Decimal
    breakfast_allowance: Decimal
    max_commute_km: Decimal
    require_free_cancel: bool
    effective_from: datetime
    effective_to: datetime
    interval_bounds: str = "[)"

    def left_closed(self) -> bool:
        return self.interval_bounds[0] == "["

    def right_closed(self) -> bool:
        return self.interval_bounds[1] == "]"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "version": self.version,
            "city_tier": self.city_tier,
            "employee_grade": self.employee_grade,
            "max_nightly_cap": str(self.max_nightly_cap),
            "breakfast_allowance": str(self.breakfast_allowance),
            "max_commute_km": str(self.max_commute_km),
            "require_free_cancel": self.require_free_cancel,
            "effective_from": self.effective_from.isoformat(),
            "effective_to": self.effective_to.isoformat(),
            "interval_bounds": self.interval_bounds,
        }


@dataclass(frozen=True)
class PolicyConflictRecord:
    """Overlap conflict between two policy rules under the same city tier and grade."""

    left_rule_id: str
    right_rule_id: str
    city_tier: str
    employee_grade: str
    overlap_start: datetime
    overlap_end: datetime
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "left_rule_id": self.left_rule_id,
            "right_rule_id": self.right_rule_id,
            "city_tier": self.city_tier,
            "employee_grade": self.employee_grade,
            "overlap_start": self.overlap_start.isoformat(),
            "overlap_end": self.overlap_end.isoformat(),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ChargeLineItem:
    """Single monetary charge line item represented in exact Decimal units."""

    label: str
    unit_amount: Decimal
    quantity: int = 1
    tax_rate: Decimal = Decimal("0.00")
    service_fee_rate: Decimal = Decimal("0.00")


@dataclass(frozen=True)
class StayCostBreakdown:
    """Quantized exact cost summary for a corporate stay booking."""

    subtotal: Decimal
    tax_total: Decimal
    service_fee_total: Decimal
    grand_total: Decimal
    nightly_effective_rate: Decimal
    over_cap_amount: Decimal
    within_policy_cap: bool
    quantization_step: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "subtotal": str(self.subtotal),
            "tax_total": str(self.tax_total),
            "service_fee_total": str(self.service_fee_total),
            "grand_total": str(self.grand_total),
            "nightly_effective_rate": str(self.nightly_effective_rate),
            "over_cap_amount": str(self.over_cap_amount),
            "within_policy_cap": self.within_policy_cap,
            "quantization_step": str(self.quantization_step),
        }


@dataclass(frozen=True)
class TravelBookingContext:
    """Normalized corporate travel booking request bound to an active policy."""

    request_id: str
    employee_id: str
    department_code: str
    city_code: str
    city_tier: str
    district_code: str
    employee_grade: str
    booking_timestamp: datetime
    nights: int
    need_breakfast: bool
    require_vat_invoice: bool
    policy_bundle_version: str
    matched_rule_id: str
    matched_rule_version: str
    max_nightly_cap: Decimal
    breakfast_allowance: Decimal
    max_commute_km: Decimal
    require_free_cancel: bool
    tax_rate: Decimal
    service_fee_rate: Decimal
    has_policy_overlap_conflict: bool
    conflict_rule_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "employee_id": self.employee_id,
            "department_code": self.department_code,
            "city_code": self.city_code,
            "city_tier": self.city_tier,
            "district_code": self.district_code,
            "employee_grade": self.employee_grade,
            "booking_timestamp": self.booking_timestamp.isoformat(),
            "nights": self.nights,
            "need_breakfast": self.need_breakfast,
            "require_vat_invoice": self.require_vat_invoice,
            "policy_bundle_version": self.policy_bundle_version,
            "matched_rule_id": self.matched_rule_id,
            "matched_rule_version": self.matched_rule_version,
            "max_nightly_cap": str(self.max_nightly_cap),
            "breakfast_allowance": str(self.breakfast_allowance),
            "max_commute_km": str(self.max_commute_km),
            "require_free_cancel": self.require_free_cancel,
            "tax_rate": str(self.tax_rate),
            "service_fee_rate": str(self.service_fee_rate),
            "has_policy_overlap_conflict": self.has_policy_overlap_conflict,
            "conflict_rule_ids": list(self.conflict_rule_ids),
        }


@dataclass(frozen=True)
class PolicyResolutionResult:
    """Result of validating policy windows and resolving a booking context."""

    context: TravelBookingContext
    active_rules: tuple[PolicyWindowRule, ...]
    conflicts: tuple[PolicyConflictRecord, ...]
    resolution_status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "context": self.context.to_dict(),
            "active_rules": [rule.to_dict() for rule in self.active_rules],
            "conflicts": [conflict.to_dict() for conflict in self.conflicts],
            "resolution_status": self.resolution_status,
        }
