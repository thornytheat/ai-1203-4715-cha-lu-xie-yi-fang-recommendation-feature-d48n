from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import unittest

from hotel_corporate_features.travel_policy_codec import (
    ChargeLineItem,
    TravelPolicyCodecService,
)


def _sample_policy_config() -> dict:
    return {
        "policy_bundle_version": "corp-policy-2026.11",
        "price_quantization": "0.01",
        "default_tax_rate": "0.06",
        "default_service_fee_rate": "0.025",
        "city_tier_caps": {
            "tier1": {"L1": "520.00", "L2": "680.00", "L3": "920.00"},
            "tier2": {"L2": "520.00"},
        },
        "policy_windows": [
            {
                "rule_id": "POL-H1",
                "version": "2026.01",
                "city_tier": "tier1",
                "employee_grade": "L2",
                "max_nightly_cap": "650.00",
                "breakfast_allowance": "60.00",
                "max_commute_km": "6.50",
                "require_free_cancel": True,
                "effective_from": "2026-01-01T00:00:00+08:00",
                "effective_to": "2026-07-01T00:00:00+08:00",
                "interval_bounds": "[)",
            },
            {
                "rule_id": "POL-H2",
                "version": "2026.07",
                "city_tier": "tier1",
                "employee_grade": "L2",
                "max_nightly_cap": "680.00",
                "breakfast_allowance": "68.00",
                "max_commute_km": "6.00",
                "require_free_cancel": True,
                "effective_from": "2026-07-01T00:00:00+08:00",
                "effective_to": "2027-01-01T00:00:00+08:00",
                "interval_bounds": "[)",
            },
        ],
    }


class TestTravelPolicyCodec(unittest.TestCase):
    """Unit tests for travel_policy_codec covering TRAP-10 and TRAP-25."""

    def setUp(self) -> None:
        self.service = TravelPolicyCodecService(_sample_policy_config())

    def test_trap10_thousand_cent_batch_accumulation_has_zero_drift(self) -> None:
        """TRAP-10: Summing 1000 rows of 0.01 and 19.99 items avoids float drift."""
        thousand_cents = ["0.01"] * 1000
        total_cents = self.service.compute_batch_reimbursement_total(thousand_cents)
        self.assertEqual(total_cents, Decimal("10.00"))

        fractional_rows = ["19.99", "0.01", "118.45", "200.55"] * 250
        total_mixed = self.service.compute_batch_reimbursement_total(fractional_rows)
        self.assertEqual(total_mixed, Decimal("84750.00"))

    def test_trap10_multi_night_stay_cost_quantization_exact(self) -> None:
        """TRAP-10: Multi-night room + breakfast + tax/service uses Decimal quantization."""
        items = [
            ChargeLineItem(
                label="contract_room",
                unit_amount=Decimal("518.33"),
                quantity=3,
                tax_rate=Decimal("0.06"),
                service_fee_rate=Decimal("0.025"),
            ),
            ChargeLineItem(
                label="breakfast_addon",
                unit_amount=Decimal("45.10"),
                quantity=3,
                tax_rate=Decimal("0.06"),
                service_fee_rate=Decimal("0.00"),
            ),
        ]
        breakdown = self.service.accumulate_stay_charges(
            items,
            nights=3,
            max_nightly_cap=Decimal("680.00"),
        )
        self.assertEqual(breakdown.subtotal, Decimal("1690.29"))
        self.assertEqual(breakdown.tax_total, Decimal("101.42"))
        self.assertEqual(breakdown.service_fee_total, Decimal("38.87"))
        self.assertEqual(breakdown.grand_total, Decimal("1830.58"))
        self.assertEqual(breakdown.nightly_effective_rate, Decimal("610.19"))
        self.assertTrue(breakdown.within_policy_cap)
        self.assertEqual(breakdown.over_cap_amount, Decimal("0.00"))

    def test_trap25_adjacent_half_open_windows_do_not_conflict(self) -> None:
        """TRAP-25: Half-open adjacent intervals [t0, t1) and [t1, t2) are disjoint."""
        conflicts = self.service.detect_policy_window_overlaps()
        self.assertEqual(conflicts, [])
        boundary_req = {
            "request_id": "REQ-BOUNDARY",
            "employee_id": "EMP-1",
            "city_tier": "tier1",
            "employee_grade": "L2",
            "booking_timestamp": "2026-07-01T00:00:00+08:00",
            "nights": 2,
        }
        resolved = self.service.resolve_booking_context(boundary_req)
        self.assertEqual(resolved.context.matched_rule_id, "POL-H2")
        self.assertFalse(resolved.context.has_policy_overlap_conflict)
        self.assertEqual(resolved.resolution_status, "matched")

    def test_trap25_closed_boundary_touch_flagged_as_overlap_conflict(self) -> None:
        """TRAP-25: Closed intervals [t0, t1] and [t1, t2] collide at shared boundary t1."""
        overlapping_windows = [
            {
                "rule_id": "POL-CLOSED-1",
                "version": "2026.01",
                "city_tier": "tier1",
                "employee_grade": "L2",
                "max_nightly_cap": "680.00",
                "effective_from": "2026-01-01T00:00:00+08:00",
                "effective_to": "2026-07-01T00:00:00+08:00",
                "interval_bounds": "[]",
            },
            {
                "rule_id": "POL-CLOSED-2",
                "version": "2026.07",
                "city_tier": "tier1",
                "employee_grade": "L2",
                "max_nightly_cap": "620.00",
                "effective_from": "2026-07-01T00:00:00+08:00",
                "effective_to": "2027-01-01T00:00:00+08:00",
                "interval_bounds": "[]",
            },
        ]
        parsed = [self.service.parse_policy_window(item) for item in overlapping_windows]
        conflicts = self.service.detect_policy_window_overlaps(parsed)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].reason, "closed_boundary_point_overlap")

        resolved = self.service.resolve_booking_context(
            {
                "request_id": "REQ-TOUCH",
                "employee_id": "EMP-2",
                "city_tier": "tier1",
                "employee_grade": "L2",
                "booking_timestamp": "2026-07-01T00:00:00+08:00",
                "nights": 1,
            },
            override_windows=overlapping_windows,
        )
        self.assertTrue(resolved.context.has_policy_overlap_conflict)
        self.assertEqual(resolved.context.conflict_rule_ids, ("POL-CLOSED-1", "POL-CLOSED-2"))
        self.assertEqual(resolved.context.max_nightly_cap, Decimal("620.00"))
        self.assertEqual(resolved.resolution_status, "conflict_detected_strict_cap_applied")

    def test_trap25_interior_overlap_deterministic_strict_cap(self) -> None:
        """TRAP-25: Interior overlapping windows mark conflict and apply stricter cap."""
        windows = [
            {
                "rule_id": "POL-A",
                "version": "v1",
                "city_tier": "tier1",
                "employee_grade": "L2",
                "max_nightly_cap": "700.00",
                "effective_from": "2026-09-01T00:00:00+08:00",
                "effective_to": "2026-12-01T00:00:00+08:00",
                "interval_bounds": "[)",
            },
            {
                "rule_id": "POL-B",
                "version": "v2",
                "city_tier": "tier1",
                "employee_grade": "L2",
                "max_nightly_cap": "640.00",
                "effective_from": "2026-11-01T00:00:00+08:00",
                "effective_to": "2027-02-01T00:00:00+08:00",
                "interval_bounds": "[)",
            },
        ]
        result = self.service.resolve_booking_context(
            {
                "request_id": "REQ-OVL",
                "employee_id": "EMP-3",
                "city_tier": "tier1",
                "employee_grade": "L2",
                "booking_timestamp": "2026-11-15T09:00:00+08:00",
                "nights": 2,
            },
            override_windows=windows,
        )
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(result.conflicts[0].reason, "interior_interval_overlap")
        self.assertTrue(result.context.has_policy_overlap_conflict)
        self.assertEqual(result.context.matched_rule_id, "POL-B")

    def test_fallback_tier_cap_when_no_window_matches(self) -> None:
        result = self.service.resolve_booking_context(
            {
                "request_id": "REQ-NO-WIN",
                "employee_id": "EMP-4",
                "city_tier": "tier2",
                "employee_grade": "L2",
                "booking_timestamp": "2026-11-15T09:00:00+08:00",
                "nights": 2,
            }
        )
        self.assertEqual(result.resolution_status, "fallback_tier_cap")
        self.assertEqual(result.context.max_nightly_cap, Decimal("520.00"))

    def test_invalid_interval_bounds_and_non_positive_nights_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.service.parse_policy_window(
                {
                    "rule_id": "POL-BAD",
                    "city_tier": "tier1",
                    "employee_grade": "L2",
                    "max_nightly_cap": "500.00",
                    "effective_from": datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat(),
                    "effective_to": datetime(2026, 2, 1, tzinfo=timezone.utc).isoformat(),
                    "interval_bounds": "<>",
                }
            )
        with self.assertRaises(ValueError):
            self.service.resolve_booking_context(
                {
                    "request_id": "REQ-ZERO",
                    "employee_id": "EMP-5",
                    "booking_timestamp": "2026-11-10T10:00:00+08:00",
                    "nights": 0,
                }
            )


if __name__ == "__main__":
    unittest.main()
