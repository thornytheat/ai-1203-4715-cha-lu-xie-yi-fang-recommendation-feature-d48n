from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import unittest

from hotel_corporate_features.cold_property_fallback import ColdPropertyFallbackService
from hotel_corporate_features.encoder_compat_layer import EncoderCompatLayerService
from hotel_corporate_features.hotel_feature_vault import HistoricalStayEvent, HotelFeatureRecord


def _make_cold_record(
    *,
    district: str = "LUJIAZUI",
    chain: str = "atour",
    star: float = 4.0,
    is_newly_signed: bool = True,
    fulfillment: float | None = None,
    logit: float | None = None,
) -> HotelFeatureRecord:
    return HotelFeatureRecord(
        hotel_id="HTL-NEW-01",
        room_plan_id="PLAN-NEW",
        hotel_name="新签协议酒店",
        city_code="SHA",
        district_code=district,
        chain_group_code=chain,
        property_star_rating=star,
        contract_rate_cny=Decimal("550.00"),
        breakfast_tier="single",
        breakfast_addon_cny=Decimal("0.00"),
        refund_policy_code="free_before_18h",
        commute_distance_km=2.2,
        vat_invoice_supported=True,
        historical_fulfillment_rate=fulfillment,
        base_compliance_logit=logit,
        historical_impression_position=7,
        feature_updated_at=datetime(2026, 11, 18, tzinfo=timezone.utc),
        source_schema_version="v2",
        is_newly_signed=is_newly_signed,
    )


def _event(
    event_id: str,
    ts: datetime,
    *,
    district: str = "LUJIAZUI",
    chain: str = "atour",
    star: float = 4.0,
    fulfilled: bool = True,
    city: str = "SHA",
) -> HistoricalStayEvent:
    return HistoricalStayEvent(
        event_id=event_id,
        hotel_id=f"H-{event_id}",
        city_code=city,
        district_code=district,
        chain_group_code=chain,
        property_star_rating=star,
        fulfilled_cleanly=fulfilled,
        breakfast_score=0.85 if fulfilled else 0.1,
        refund_score=0.90 if fulfilled else 0.1,
        exposure_position=2,
        event_timestamp=ts,
    )


class TestColdPropertyFallback(unittest.TestCase):
    """Unit tests for cold_property_fallback covering TRAP-42 temporal leakage guard."""

    def setUp(self) -> None:
        self.encoder = EncoderCompatLayerService({"codec_code_version": "codec-2.4.0"})
        self.service = ColdPropertyFallbackService(
            {
                "smoothing_strength": 4.0,
                "global_fulfillment_prior": 0.88,
                "global_breakfast_score": 0.50,
                "global_refund_score": 0.65,
                "lookback_days": 90,
            }
        )
        self.as_of = datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc)

    def test_trap42_mutating_future_events_never_changes_imputed_features(self) -> None:
        """TRAP-42: Adding or modifying future observations (>= as_of) leaves priors bit-identical."""
        record = _make_cold_record()
        encoded = self.encoder.encode_record(record)
        past_events = [
            _event("P1", datetime(2026, 10, 10, tzinfo=timezone.utc), fulfilled=True),
            _event("P2", datetime(2026, 10, 25, tzinfo=timezone.utc), fulfilled=True),
            _event("P3", datetime(2026, 11, 5, tzinfo=timezone.utc), fulfilled=True),
        ]
        baseline = self.service.resolve_feature_bundle(record, encoded, past_events, self.as_of)

        polluted_with_future = past_events + [
            _event("F1", datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc), fulfilled=False),
            _event("F2", datetime(2026, 11, 25, tzinfo=timezone.utc), fulfilled=False),
            _event("F3", datetime(2026, 12, 10, tzinfo=timezone.utc), fulfilled=False),
        ]
        with_future = self.service.resolve_feature_bundle(record, encoded, polluted_with_future, self.as_of)

        self.assertEqual(baseline.effective_fulfillment_rate, with_future.effective_fulfillment_rate)
        self.assertEqual(baseline.effective_compliance_logit, with_future.effective_compliance_logit)
        self.assertEqual(baseline.effective_breakfast_prior, with_future.effective_breakfast_prior)
        self.assertEqual(baseline.effective_refund_prior, with_future.effective_refund_prior)
        self.assertEqual(with_future.fallback_trace.excluded_future_events_count, 3)

    def test_trap42_expired_events_older_than_lookback_window_excluded(self) -> None:
        """TRAP-42: Events outside the 90-day lookback window are excluded from point-in-time cohort."""
        events = [
            _event("OLD1", datetime(2026, 5, 1, tzinfo=timezone.utc), fulfilled=False),
            _event("IN1", datetime(2026, 10, 1, tzinfo=timezone.utc), fulfilled=True),
        ]
        eligible, future_cnt, expired_cnt, _ = self.service.filter_point_in_time_events(events, self.as_of)
        self.assertEqual([ev.event_id for ev in eligible], ["IN1"])
        self.assertEqual(future_cnt, 0)
        self.assertEqual(expired_cnt, 1)

    def test_hierarchical_fallback_uses_district_chain_prior_first(self) -> None:
        record = _make_cold_record(district="LUJIAZUI", chain="atour")
        encoded = self.encoder.encode_record(record)
        events = [
            _event("P1", datetime(2026, 10, 12, tzinfo=timezone.utc), district="LUJIAZUI", chain="atour"),
            _event("P2", datetime(2026, 10, 20, tzinfo=timezone.utc), district="LUJIAZUI", chain="atour"),
        ]
        bundle = self.service.resolve_feature_bundle(record, encoded, events, self.as_of)
        self.assertTrue(bundle.fallback_trace.used_fallback)
        self.assertEqual(bundle.fallback_trace.fallback_level, "district_chain_prior")
        self.assertEqual(bundle.fallback_trace.historical_sample_count, 2)

    def test_hierarchical_fallback_steps_down_to_district_star_prior(self) -> None:
        record = _make_cold_record(district="LUJIAZUI", chain="new_brand", star=4.0)
        encoded = self.encoder.encode_record(record)
        events = [
            _event("P1", datetime(2026, 10, 12, tzinfo=timezone.utc), district="LUJIAZUI", chain="huazhu", star=4.0),
            _event("P2", datetime(2026, 10, 20, tzinfo=timezone.utc), district="LUJIAZUI", chain="jinjiang", star=3.5),
        ]
        bundle = self.service.resolve_feature_bundle(record, encoded, events, self.as_of)
        self.assertEqual(bundle.fallback_trace.fallback_level, "district_star_prior")

    def test_hierarchical_fallback_steps_down_to_city_and_global_prior(self) -> None:
        record = _make_cold_record(district="REMOTE", chain="unknown_brand", star=5.0)
        encoded = self.encoder.encode_record(record)
        city_events = [
            _event("P1", datetime(2026, 10, 12, tzinfo=timezone.utc), district="LUJIAZUI", chain="atour", star=4.0),
        ]
        city_bundle = self.service.resolve_feature_bundle(record, encoded, city_events, self.as_of)
        self.assertEqual(city_bundle.fallback_trace.fallback_level, "city_historical_prior")

        global_bundle = self.service.resolve_feature_bundle(record, encoded, [], self.as_of)
        self.assertEqual(global_bundle.fallback_trace.fallback_level, "global_static_prior")
        self.assertAlmostEqual(global_bundle.effective_fulfillment_rate, 0.88)

    def test_complete_online_property_bypasses_fallback_imputation(self) -> None:
        record = _make_cold_record(is_newly_signed=False, fulfillment=0.96, logit=2.1)
        encoded = self.encoder.encode_record(record)
        bundle = self.service.resolve_feature_bundle(record, encoded, [], self.as_of)
        self.assertFalse(bundle.fallback_trace.used_fallback)
        self.assertEqual(bundle.fallback_trace.fallback_level, "online_direct")
        self.assertAlmostEqual(bundle.effective_fulfillment_rate, 0.96)
        self.assertAlmostEqual(bundle.effective_compliance_logit, 2.1)

    def test_resolve_batch_rejects_mismatched_lengths(self) -> None:
        record = _make_cold_record()
        with self.assertRaises(ValueError):
            self.service.resolve_batch([record], [], [], self.as_of)


if __name__ == "__main__":
    unittest.main()
