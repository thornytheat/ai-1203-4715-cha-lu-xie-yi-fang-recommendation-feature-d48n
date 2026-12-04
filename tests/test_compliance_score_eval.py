from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import unittest

from hotel_corporate_features.cold_property_fallback import ColdPropertyFallbackService
from hotel_corporate_features.compliance_score_eval import ComplianceScoreEvalService
from hotel_corporate_features.encoder_compat_layer import EncoderCompatLayerService
from hotel_corporate_features.hotel_feature_vault import HotelFeatureRecord
from hotel_corporate_features.travel_policy_codec import TravelBookingContext


def _booking_context() -> TravelBookingContext:
    return TravelBookingContext(
        request_id="REQ-EVAL-01",
        employee_id="EMP-100",
        department_code="CORP-ENG",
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


def _build_bundle(
    encoder: EncoderCompatLayerService,
    fallback: ColdPropertyFallbackService,
    *,
    hotel_id: str,
    rate: str,
    commute_km: float = 2.0,
    refund: str = "free_before_18h",
    vat_ok: bool = True,
    fulfillment: float = 0.94,
    logit: float = 1.9,
):
    record = HotelFeatureRecord(
        hotel_id=hotel_id,
        room_plan_id=f"PLAN-{hotel_id}",
        hotel_name=f"Hotel-{hotel_id}",
        city_code="SHA",
        district_code="LUJIAZUI",
        chain_group_code="atour",
        property_star_rating=4.0,
        contract_rate_cny=Decimal(rate),
        breakfast_tier="single",
        breakfast_addon_cny=Decimal("0.00"),
        refund_policy_code=refund,
        commute_distance_km=commute_km,
        vat_invoice_supported=vat_ok,
        historical_fulfillment_rate=fulfillment,
        base_compliance_logit=logit,
        historical_impression_position=2,
        feature_updated_at=datetime(2026, 11, 17, tzinfo=timezone.utc),
        source_schema_version="v2",
        is_newly_signed=False,
    )
    encoded = encoder.encode_record(record)
    return fallback.resolve_feature_bundle(
        record,
        encoded,
        [],
        datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc),
    )


class TestComplianceScoreEval(unittest.TestCase):
    """Unit tests for compliance_score_eval covering TRAP-43 and TRAP-44."""

    def setUp(self) -> None:
        self.encoder = EncoderCompatLayerService({"codec_code_version": "codec-2.4.0"})
        self.fallback = ColdPropertyFallbackService()
        self.evaluator = ComplianceScoreEvalService(
            {
                "temperature": 1.65,
                "ood_mahalanobis_threshold": 3.8,
                "ood_energy_threshold": 2.4,
                "min_confidence_to_pass": 0.55,
            }
        )
        self.context = _booking_context()

    def test_trap44_temperature_scaling_reduces_ece_on_overconfident_logits(self) -> None:
        """TRAP-44: Temperature scaling significantly reduces ECE on overconfident logits."""
        # Overconfident logits: +4.0 when empirical positive rate is ~75%, -4.0 when ~25%
        logits = [4.2, 4.0, 3.8, 4.1, -4.1, -3.9, -4.0, -4.2] * 4
        labels = [1, 1, 1, 0, 0, 0, 0, 1] * 4

        raw_probs = [self.evaluator.calibrate_logit(val, temperature=1.0) for val in logits]
        ece_before = self.evaluator.compute_ece(raw_probs, labels, num_bins=5)

        fitted_temp = self.evaluator.fit_temperature(logits, labels)
        cal_probs = [self.evaluator.calibrate_logit(val, temperature=fitted_temp) for val in logits]
        ece_after = self.evaluator.compute_ece(cal_probs, labels, num_bins=5)

        self.assertGreater(fitted_temp, 1.5)
        self.assertIsNotNone(ece_before)
        self.assertIsNotNone(ece_after)
        self.assertLess(ece_after, ece_before * 0.5)

    def test_trap44_synthetic_ood_hotel_triggers_explicit_rejection(self) -> None:
        """TRAP-44: Extreme out-of-distribution feature vector with high raw logit is rejected."""
        ood_bundle = _build_bundle(
            self.encoder,
            self.fallback,
            hotel_id="HTL-OOD",
            rate="5200.00",
            commute_km=42.0,
            fulfillment=0.99,
            logit=9.5,
        )
        result = self.evaluator.evaluate_bundle(self.context, ood_bundle)
        self.assertTrue(result.ood_rejected)
        self.assertFalse(result.is_eligible)
        self.assertLessEqual(result.calibrated_confidence, 0.25)
        self.assertGreater(len(result.ood_reasons), 0)

    def test_trap43_empty_candidates_returns_safe_status_without_exception(self) -> None:
        """TRAP-43: Empty candidate list returns structured empty_candidates state safely."""
        batch = self.evaluator.evaluate_batch(self.context, [])
        self.assertEqual(batch.evaluation_status, "empty_candidates")
        self.assertEqual(batch.total_candidates, 0)
        self.assertEqual(batch.eligible_count, 0)
        self.assertEqual(batch.evaluations, ())

    def test_trap43_all_non_compliant_candidates_returns_no_compliant_status(self) -> None:
        """TRAP-43: When all candidates violate policy cap, returns no_compliant_candidates."""
        overcap_bundle = _build_bundle(
            self.encoder,
            self.fallback,
            hotel_id="HTL-EXPENSIVE",
            rate="980.00",
            commute_km=1.5,
        )
        batch = self.evaluator.evaluate_batch(self.context, [overcap_bundle])
        self.assertEqual(batch.evaluation_status, "no_compliant_candidates")
        self.assertEqual(batch.eligible_count, 0)
        self.assertEqual(batch.policy_rejected_count, 1)

    def test_trap43_offline_metrics_safe_on_all_negative_and_empty_buckets(self) -> None:
        """TRAP-43: Offline PR-AUC/NDCG/F1 do not divide by zero on empty or all-negative buckets."""
        empty_report = self.evaluator.evaluate_offline_metrics([], [], k=5)
        self.assertEqual(empty_report.status, "empty_input")
        self.assertTrue(empty_report.empty_positive_bucket)
        self.assertIsNone(empty_report.pr_auc)

        all_neg_report = self.evaluator.evaluate_offline_metrics([0.1, 0.2, 0.3], [0, 0, 0], k=3)
        self.assertEqual(all_neg_report.status, "no_positive_samples")
        self.assertTrue(all_neg_report.empty_positive_bucket)
        self.assertIsNone(all_neg_report.pr_auc)
        self.assertIsNone(all_neg_report.ndcg_at_k)
        self.assertIsNotNone(all_neg_report.macro_f1)

    def test_offline_metrics_normal_ranking_computes_pr_auc_and_ndcg(self) -> None:
        report = self.evaluator.evaluate_offline_metrics(
            [0.92, 0.81, 0.35, 0.12],
            [1, 1, 0, 0],
            k=2,
        )
        self.assertEqual(report.status, "ok")
        self.assertAlmostEqual(report.pr_auc or 0.0, 1.0)
        self.assertAlmostEqual(report.ndcg_at_k or 0.0, 1.0)
        self.assertFalse(report.empty_positive_bucket)

    def test_compliant_in_distribution_hotel_passes_evaluation(self) -> None:
        good_bundle = _build_bundle(
            self.encoder,
            self.fallback,
            hotel_id="HTL-GOOD",
            rate="540.00",
            commute_km=1.8,
            refund="free_anytime",
            vat_ok=True,
            fulfillment=0.95,
            logit=1.85,
        )
        result = self.evaluator.evaluate_bundle(self.context, good_bundle)
        self.assertTrue(result.is_eligible)
        self.assertFalse(result.ood_rejected)
        self.assertEqual(result.policy_violations, ())
        self.assertGreaterEqual(result.calibrated_confidence, 0.55)


if __name__ == "__main__":
    unittest.main()
