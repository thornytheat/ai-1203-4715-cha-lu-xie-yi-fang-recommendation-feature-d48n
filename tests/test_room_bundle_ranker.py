from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import unittest

from hotel_corporate_features.cold_property_fallback import ColdPropertyFallbackService
from hotel_corporate_features.compliance_score_eval import ComplianceScoreEvalService
from hotel_corporate_features.encoder_compat_layer import EncoderCompatLayerService
from hotel_corporate_features.hotel_feature_vault import HotelFeatureRecord
from hotel_corporate_features.room_bundle_ranker import RoomBundleRankerService
from hotel_corporate_features.travel_policy_codec import TravelBookingContext


def _context() -> TravelBookingContext:
    return TravelBookingContext(
        request_id="REQ-RANK-01",
        employee_id="EMP-200",
        department_code="CORP-PROC",
        city_code="SHA",
        city_tier="tier1",
        district_code="LUJIAZUI",
        employee_grade="L2",
        booking_timestamp=datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc),
        nights=2,
        need_breakfast=True,
        require_vat_invoice=True,
        policy_bundle_version="corp-policy-2026.11",
        matched_rule_id="POL-T1-2026H2",
        matched_rule_version="2026.07",
        max_nightly_cap=Decimal("680.00"),
        breakfast_allowance=Decimal("68.00"),
        max_commute_km=Decimal("6.00"),
        require_free_cancel=True,
        tax_rate=Decimal("0.06"),
        service_fee_rate=Decimal("0.025"),
        has_policy_overlap_conflict=False,
    )


def _make_eval(
    ctx: TravelBookingContext,
    *,
    hotel_id: str,
    rate: str,
    breakfast: str,
    refund: str,
    commute_km: float,
    fulfillment: float,
    impression_pos: int,
    logit: float = 1.8,
):
    encoder = EncoderCompatLayerService({"codec_code_version": "codec-2.4.0"})
    fallback = ColdPropertyFallbackService()
    evaluator = ComplianceScoreEvalService()
    rec = HotelFeatureRecord(
        hotel_id=hotel_id,
        room_plan_id=f"PLAN-{hotel_id}",
        hotel_name=f"Hotel {hotel_id}",
        city_code="SHA",
        district_code="LUJIAZUI",
        chain_group_code="atour",
        property_star_rating=4.0,
        contract_rate_cny=Decimal(rate),
        breakfast_tier=breakfast,
        breakfast_addon_cny=Decimal("0.00"),
        refund_policy_code=refund,
        commute_distance_km=commute_km,
        vat_invoice_supported=True,
        historical_fulfillment_rate=fulfillment,
        base_compliance_logit=logit,
        historical_impression_position=impression_pos,
        feature_updated_at=datetime(2026, 11, 17, tzinfo=timezone.utc),
        source_schema_version="v2",
        is_newly_signed=False,
    )
    bundle = fallback.resolve_feature_bundle(rec, encoder.encode_record(rec), [], ctx.booking_timestamp)
    return evaluator.evaluate_bundle(ctx, bundle)


class TestRoomBundleRanker(unittest.TestCase):
    """Unit tests for room_bundle_ranker covering TRAP-50 scale-invariant fusion and IPS debiasing."""

    def setUp(self) -> None:
        self.ctx = _context()
        self.ranker = RoomBundleRankerService(
            {
                "rrf_k": 35.0,
                "channel_weights": {
                    "rate_competitiveness": 0.35,
                    "breakfast_value": 0.20,
                    "refund_flexibility": 0.25,
                    "commute_convenience": 0.20,
                },
                "ips_position_decay": 0.75,
                "ips_clip_min": 0.15,
            }
        )

    def test_trap50_channel_scaling_by_constant_factor_preserves_exact_order(self) -> None:
        """TRAP-50: Multiplying any channel's raw score by 1000x does not alter fused ranking."""
        evals = [
            _make_eval(
                self.ctx,
                hotel_id="HTL-CHEAP",
                rate="460.00",
                breakfast="single",
                refund="free_before_18h",
                commute_km=3.8,
                fulfillment=0.92,
                impression_pos=3,
            ),
            _make_eval(
                self.ctx,
                hotel_id="HTL-BALANCED",
                rate="520.00",
                breakfast="double",
                refund="free_anytime",
                commute_km=1.1,
                fulfillment=0.96,
                impression_pos=4,
            ),
            _make_eval(
                self.ctx,
                hotel_id="HTL-CLOSE",
                rate="590.00",
                breakfast="single",
                refund="free_before_18h",
                commute_km=0.5,
                fulfillment=0.93,
                impression_pos=2,
            ),
        ]
        base = self.ranker.rank_eligible_rooms(self.ctx, evals, enable_ips_debias=True)
        scaled_rate = self.ranker.rank_eligible_rooms(
            self.ctx,
            evals,
            enable_ips_debias=True,
            channel_scale_multipliers={"rate_competitiveness": 1000.0},
        )
        scaled_commute = self.ranker.rank_eligible_rooms(
            self.ctx,
            evals,
            enable_ips_debias=True,
            channel_scale_multipliers={"commute_convenience": 5000.0},
        )
        base_order = [room.hotel_id for room in base.ranked_rooms]
        self.assertEqual(base_order, [room.hotel_id for room in scaled_rate.ranked_rooms])
        self.assertEqual(base_order, [room.hotel_id for room in scaled_commute.ranked_rooms])

    def test_trap50_ips_debiasing_promotes_underexposed_high_quality_tail_room(self) -> None:
        """TRAP-50: IPS inverse propensity weighting promotes high-quality tail property."""
        head_exposed = _make_eval(
            self.ctx,
            hotel_id="HTL-HEAD-POS1",
            rate="540.00",
            breakfast="double",
            refund="free_anytime",
            commute_km=2.0,
            fulfillment=0.91,
            impression_pos=1,
            logit=1.9,
        )
        tail_gem = _make_eval(
            self.ctx,
            hotel_id="HTL-TAIL-POS14",
            rate="552.00",
            breakfast="double",
            refund="free_anytime",
            commute_km=1.4,
            fulfillment=0.98,
            impression_pos=14,
            logit=1.85,
        )
        anchor_mid = _make_eval(
            self.ctx,
            hotel_id="HTL-MID-POS5",
            rate="595.00",
            breakfast="single",
            refund="free_before_18h",
            commute_km=3.2,
            fulfillment=0.89,
            impression_pos=5,
            logit=1.5,
        )
        without_ips = self.ranker.rank_eligible_rooms(
            self.ctx,
            [head_exposed, tail_gem, anchor_mid],
            enable_ips_debias=False,
        )
        with_ips = self.ranker.rank_eligible_rooms(
            self.ctx,
            [head_exposed, tail_gem, anchor_mid],
            enable_ips_debias=True,
        )
        self.assertEqual(without_ips.ranked_rooms[0].hotel_id, "HTL-HEAD-POS1")
        self.assertEqual(with_ips.ranked_rooms[0].hotel_id, "HTL-TAIL-POS14")
        self.assertGreater(
            with_ips.ranked_rooms[0].score_breakdown.ips_weight,
            with_ips.ranked_rooms[1].score_breakdown.ips_weight,
        )

    def test_propensity_is_monotonically_decreasing_and_clipped(self) -> None:
        p1 = self.ranker.estimate_propensity(1)
        p5 = self.ranker.estimate_propensity(5)
        p50 = self.ranker.estimate_propensity(50)
        self.assertAlmostEqual(p1, 1.0)
        self.assertLess(p5, p1)
        self.assertGreaterEqual(p50, 0.15)

    def test_empty_eligible_pool_returns_safe_status(self) -> None:
        ineligible = _make_eval(
            self.ctx,
            hotel_id="HTL-OVER",
            rate="990.00",
            breakfast="double",
            refund="free_anytime",
            commute_km=1.0,
            fulfillment=0.95,
            impression_pos=1,
        )
        result = self.ranker.rank_eligible_rooms(self.ctx, [ineligible])
        self.assertEqual(result.ranking_status, "empty_eligible_pool")
        self.assertEqual(result.ranked_rooms, ())
        self.assertEqual(result.excluded_count, 1)

    def test_single_eligible_room_gets_rank_one_and_full_percentiles(self) -> None:
        single = _make_eval(
            self.ctx,
            hotel_id="HTL-SOLO",
            rate="530.00",
            breakfast="single",
            refund="free_before_18h",
            commute_km=2.0,
            fulfillment=0.94,
            impression_pos=3,
        )
        result = self.ranker.rank_eligible_rooms(self.ctx, [single])
        self.assertEqual(result.ranking_status, "ok")
        self.assertEqual(len(result.ranked_rooms), 1)
        self.assertEqual(result.ranked_rooms[0].rank, 1)
        for pct in result.ranked_rooms[0].score_breakdown.percentile_scores.values():
            self.assertAlmostEqual(pct, 1.0)

    def test_tied_candidates_break_ties_deterministically_by_hotel_id(self) -> None:
        e1 = _make_eval(
            self.ctx,
            hotel_id="HTL-B",
            rate="550.00",
            breakfast="single",
            refund="free_before_18h",
            commute_km=2.0,
            fulfillment=0.94,
            impression_pos=3,
        )
        e2 = _make_eval(
            self.ctx,
            hotel_id="HTL-A",
            rate="550.00",
            breakfast="single",
            refund="free_before_18h",
            commute_km=2.0,
            fulfillment=0.94,
            impression_pos=3,
        )
        result = self.ranker.rank_eligible_rooms(self.ctx, [e1, e2])
        self.assertEqual([room.hotel_id for room in result.ranked_rooms], ["HTL-A", "HTL-B"])

    def test_breakdown_serialization_contains_all_four_channels(self) -> None:
        item = _make_eval(
            self.ctx,
            hotel_id="HTL-SER",
            rate="530.00",
            breakfast="double",
            refund="free_anytime",
            commute_km=1.4,
            fulfillment=0.95,
            impression_pos=2,
        )
        result = self.ranker.rank_eligible_rooms(self.ctx, [item])
        as_dict = result.to_dict()
        raw_scores = as_dict["ranked_rooms"][0]["score_breakdown"]["raw_scores"]
        self.assertEqual(
            set(raw_scores.keys()),
            {"rate_competitiveness", "breakfast_value", "refund_flexibility", "commute_convenience"},
        )


if __name__ == "__main__":
    unittest.main()
