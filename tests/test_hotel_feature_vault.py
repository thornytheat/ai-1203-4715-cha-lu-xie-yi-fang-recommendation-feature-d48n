from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from hotel_corporate_features.hotel_feature_vault import (
    HotelFeatureVaultService,
    VaultQueryFilter,
)


class TestHotelFeatureVault(unittest.TestCase):
    """Unit tests for hotel_feature_vault covering SQLite WAL and TRAP-17 schema evolution."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "vault.sqlite3"
        self.service = HotelFeatureVaultService(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_sqlite_wal_mode_enabled(self) -> None:
        self.assertEqual(self.service.journal_mode(), "wal")

    def test_trap17_v1_renamed_columns_mapped_to_v2_without_key_error(self) -> None:
        """TRAP-17: Legacy v1 column names map cleanly to canonical v2 fields."""
        v1_row = {
            "hotel_id": "HTL-V1-001",
            "room_plan_id": "PLAN-V1-A",
            "hotel_name": "张江老协议酒店",
            "city_code": "SHA",
            "biz_zone": "ZHANGJIANG",
            "brand_grp": "Atour",
            "star_lvl": "四星",
            "corp_price": "¥568.50",
            "bfast_flag": True,
            "cancel_rule": "free_18h",
            "dist_km": "2.75",
            "invoice_ok": "yes",
            "hist_fulfill": "94.5%",
            "corp_score_raw": "1.72",
            "historical_impression_position": "6",
        }
        record = self.service.normalize_raw_feature_payload(v1_row)
        self.assertEqual(record.source_schema_version, "v1")
        self.assertEqual(record.district_code, "ZHANGJIANG")
        self.assertEqual(record.chain_group_code, "atour")
        self.assertEqual(record.property_star_rating, 4.0)
        self.assertEqual(record.contract_rate_cny, Decimal("568.50"))
        self.assertEqual(record.breakfast_tier, "single")
        self.assertEqual(record.refund_policy_code, "free_before_18h")
        self.assertAlmostEqual(record.commute_distance_km, 2.75)
        self.assertTrue(record.vat_invoice_supported)
        self.assertAlmostEqual(record.historical_fulfillment_rate or 0.0, 0.945)
        self.assertAlmostEqual(record.base_compliance_logit or 0.0, 1.72)
        self.assertIsNotNone(record.evolution_report)
        self.assertIn("corp_price->contract_rate_cny", record.evolution_report.renamed_columns)
        self.assertIn("bfast_flag->breakfast_tier", record.evolution_report.renamed_columns)

    def test_trap17_type_widening_handles_mixed_types_and_missing_optional_fields(self) -> None:
        """TRAP-17: Integer breakfast flags, empty optional strings, and numeric aliases coerce safely."""
        mixed_row = {
            "schema_version": "v1",
            "hotel_id": "HTL-V1-002",
            "city_code": "SHA",
            "corp_price": 499,
            "bfast_flag": 2,
            "cancel_rule": 3,
            "star_lvl": 4,
            "invoice_ok": 0,
            "hist_fulfill": "",
            "corp_score_raw": None,
        }
        record = self.service.normalize_raw_feature_payload(mixed_row)
        self.assertEqual(record.contract_rate_cny, Decimal("499.00"))
        self.assertEqual(record.breakfast_tier, "double")
        self.assertEqual(record.refund_policy_code, "free_anytime")
        self.assertFalse(record.vat_invoice_supported)
        self.assertIsNone(record.historical_fulfillment_rate)
        self.assertIsNone(record.base_compliance_logit)
        self.assertTrue(record.is_newly_signed)
        self.assertIn("historical_fulfillment_rate", record.evolution_report.missing_optional_fields)

    def test_upsert_and_query_persists_v1_and_v2_side_by_side(self) -> None:
        batch = [
            {
                "schema_version": "v1",
                "hotel_id": "HTL-A",
                "room_plan_id": "P1",
                "city_code": "SHA",
                "biz_zone": "LUJIAZUI",
                "corp_price": "530.00",
                "bfast_flag": "双早",
                "cancel_rule": "2",
                "dist_km": 1.8,
                "hist_fulfill": 0.93,
                "corp_score_raw": 1.6,
            },
            {
                "schema_version": "v2",
                "hotel_id": "HTL-B",
                "room_plan_id": "P2",
                "city_code": "SHA",
                "district_code": "LUJIAZUI",
                "contract_rate_cny": "610.00",
                "breakfast_tier": "single",
                "refund_policy_code": "free_anytime",
                "commute_distance_km": 1.2,
                "historical_fulfillment_rate": 0.96,
                "base_compliance_logit": 1.9,
            },
        ]
        stored = self.service.upsert_hotel_features(batch)
        self.assertEqual(len(stored), 2)

        loaded = self.service.query_hotel_features(
            VaultQueryFilter(city_code="SHA", district_code="LUJIAZUI")
        )
        self.assertEqual([item.hotel_id for item in loaded], ["HTL-A", "HTL-B"])
        self.assertEqual(loaded[0].breakfast_tier, "double")
        self.assertEqual(loaded[0].source_schema_version, "v1")
        self.assertEqual(loaded[1].source_schema_version, "v2")

    def test_upsert_updates_existing_room_plan_idempotently(self) -> None:
        self.service.upsert_hotel_features(
            [{"hotel_id": "HTL-UPD", "room_plan_id": "R1", "city_code": "BJS", "contract_rate_cny": "600.00"}]
        )
        self.service.upsert_hotel_features(
            [{"hotel_id": "HTL-UPD", "room_plan_id": "R1", "city_code": "BJS", "contract_rate_cny": "575.00"}]
        )
        rows = self.service.query_hotel_features(VaultQueryFilter(city_code="BJS"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].contract_rate_cny, Decimal("575.00"))

    def test_ingest_and_load_historical_events_ordered_by_timestamp(self) -> None:
        events = [
            {
                "event_id": "E2",
                "hotel_id": "H1",
                "city_code": "SHA",
                "district_code": "CBD",
                "chain_group_code": "atour",
                "property_star_rating": 4.0,
                "fulfilled_cleanly": True,
                "breakfast_score": 0.8,
                "refund_score": 0.9,
                "exposure_position": 2,
                "event_timestamp": "2026-11-05T10:00:00+08:00",
            },
            {
                "event_id": "E1",
                "hotel_id": "H1",
                "city_code": "SHA",
                "district_code": "CBD",
                "chain_group_code": "atour",
                "property_star_rating": 4.0,
                "fulfilled_cleanly": False,
                "breakfast_score": 0.5,
                "refund_score": 0.6,
                "exposure_position": 4,
                "event_timestamp": "2026-10-15T10:00:00+08:00",
            },
        ]
        self.service.ingest_historical_events(events)
        loaded = self.service.load_historical_events(city_code="SHA")
        self.assertEqual([ev.event_id for ev in loaded], ["E1", "E2"])

    def test_invalid_contract_rate_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.service.normalize_raw_feature_payload(
                {"hotel_id": "HTL-BAD", "city_code": "SHA", "corp_price": "not-a-price"}
            )


if __name__ == "__main__":
    unittest.main()
