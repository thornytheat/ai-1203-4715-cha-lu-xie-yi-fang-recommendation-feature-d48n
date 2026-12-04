from __future__ import annotations

import copy
from datetime import datetime, timezone
from decimal import Decimal
import unittest

from hotel_corporate_features.encoder_compat_layer import (
    CyclicFeatureGraphError,
    EncoderCompatLayerService,
    FeatureStageSpec,
)
from hotel_corporate_features.hotel_feature_vault import HotelFeatureRecord


def _codec_config() -> dict:
    return {
        "codec_code_version": "codec-2.4.0",
        "active_schema_version": "v2",
        "v1_to_v2_column_map": {"corp_price": "contract_rate_cny"},
        "vocabularies": {
            "breakfast_tier": {"none": 0, "single": 1, "double": 2, "executive": 3},
            "refund_policy_code": {
                "non_refundable": 0,
                "partial_before_18h": 1,
                "free_before_18h": 2,
                "free_anytime": 3,
            },
            "chain_group_code": {"independent": 0, "huazhu": 1, "atour": 5},
        },
        "continuous_scalers": {
            "contract_rate_cny": {
                "bins": [300.0, 480.0, 680.0, 950.0],
                "mean": 620.0,
                "std": 210.0,
                "min_valid": 80.0,
                "max_valid": 4500.0,
            },
            "commute_distance_km": {
                "bins": [1.0, 2.5, 4.5, 7.0],
                "mean": 3.4,
                "std": 2.1,
                "min_valid": 0.0,
                "max_valid": 35.0,
            },
            "historical_fulfillment_rate": {
                "bins": [0.75, 0.85, 0.92, 0.96],
                "mean": 0.91,
                "std": 0.06,
                "min_valid": 0.2,
                "max_valid": 1.0,
            },
        },
    }


def _make_record(rate: str = "580.00", source_version: str = "v2") -> HotelFeatureRecord:
    return HotelFeatureRecord(
        hotel_id="HTL-ENC-01",
        room_plan_id="PLAN-01",
        hotel_name="测试编码酒店",
        city_code="SHA",
        district_code="LUJIAZUI",
        chain_group_code="atour",
        property_star_rating=4.0,
        contract_rate_cny=Decimal(rate),
        breakfast_tier="double",
        breakfast_addon_cny=Decimal("0.00"),
        refund_policy_code="free_before_18h",
        commute_distance_km=2.0,
        vat_invoice_supported=True,
        historical_fulfillment_rate=0.94,
        base_compliance_logit=1.8,
        historical_impression_position=3,
        feature_updated_at=datetime(2026, 11, 18, tzinfo=timezone.utc),
        source_schema_version=source_version,
        is_newly_signed=False,
    )


class TestEncoderCompatLayer(unittest.TestCase):
    """Unit tests for encoder_compat_layer covering TRAP-54 DAG cycle & cache invalidation."""

    def setUp(self) -> None:
        self.config = _codec_config()
        self.encoder = EncoderCompatLayerService(self.config)

    def test_trap54_cyclic_feature_stage_graph_raises_error(self) -> None:
        """TRAP-54: Cyclic feature transformation graph is rejected by Kahn topological check."""
        cyclic_stages = [
            FeatureStageSpec(stage_name="stage_a", depends_on=("stage_c",)),
            FeatureStageSpec(stage_name="stage_b", depends_on=("stage_a",)),
            FeatureStageSpec(stage_name="stage_c", depends_on=("stage_b",)),
        ]
        with self.assertRaises(CyclicFeatureGraphError):
            EncoderCompatLayerService(self.config, stage_graph=cyclic_stages)

    def test_trap54_cache_hit_when_config_and_input_unchanged(self) -> None:
        """TRAP-54: Identical record under unchanged config hash hits cache safely."""
        record = _make_record()
        first = self.encoder.encode_record(record)
        second = self.encoder.encode_record(record)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(first.cache_key, second.cache_key)
        self.assertEqual(self.encoder.cache_stats().cache_hits, 1)

    def test_trap54_scaler_param_change_invalidates_old_cache_and_recomputes(self) -> None:
        """TRAP-54: Changing continuous scaler bins/mean rotates config_hash and recomputes."""
        record = _make_record(rate="580.00")
        before = self.encoder.encode_record(record)

        new_cfg = copy.deepcopy(self.config)
        new_cfg["continuous_scalers"]["contract_rate_cny"]["mean"] = 500.0
        new_cfg["continuous_scalers"]["contract_rate_cny"]["bins"] = [300.0, 550.0, 750.0]
        new_hash = self.encoder.update_codec_config(new_cfg)

        after = self.encoder.encode_record(record)
        self.assertNotEqual(before.config_hash, new_hash)
        self.assertFalse(after.cache_hit)
        self.assertIsNotNone(after.invalidation_reason)
        self.assertIn("config_hash_changed", after.invalidation_reason or "")
        self.assertNotAlmostEqual(before.rate_zscore, after.rate_zscore)
        self.assertEqual(self.encoder.cache_stats().invalidations_triggered, 1)

    def test_trap54_vocabulary_or_code_version_change_invalidates_cache(self) -> None:
        """TRAP-54: Updating vocabulary mapping or codec_code_version forces fresh encode."""
        record = _make_record()
        first = self.encoder.encode_record(record)

        updated = copy.deepcopy(self.config)
        updated["codec_code_version"] = "codec-2.5.0"
        updated["vocabularies"]["breakfast_tier"]["double"] = 9
        self.encoder.update_codec_config(updated)

        recomputed = self.encoder.encode_record(record)
        self.assertFalse(recomputed.cache_hit)
        self.assertEqual(recomputed.breakfast_tier_id, 9)
        self.assertEqual(recomputed.codec_code_version, "codec-2.5.0")
        self.assertNotEqual(first.cache_key, recomputed.cache_key)

    def test_upstream_feature_value_change_misses_cache(self) -> None:
        rec_a = _make_record(rate="580.00")
        rec_b = _make_record(rate="610.00")
        first = self.encoder.encode_record(rec_a)
        second = self.encoder.encode_record(rec_b)
        self.assertFalse(second.cache_hit)
        self.assertEqual(second.invalidation_reason, "upstream_feature_digest_changed")
        self.assertNotEqual(first.upstream_digest, second.upstream_digest)

    def test_v1_record_carries_compat_bridge_note(self) -> None:
        v1_rec = _make_record(source_version="v1")
        vector = self.encoder.encode_record(v1_rec)
        self.assertIn("compat_bridged_from:v1", vector.compatibility_notes)

    def test_out_of_range_values_recorded_in_flags(self) -> None:
        extreme = _make_record(rate="6200.00")
        vector = self.encoder.encode_record(extreme)
        self.assertTrue(any("contract_rate_cny" in flag for flag in vector.out_of_range_flags))


if __name__ == "__main__":
    unittest.main()
