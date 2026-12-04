from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from hotel_corporate_features.booking_feature_audit import BookingFeatureAuditService
from hotel_corporate_features.cold_property_fallback import ColdPropertyFallbackService
from hotel_corporate_features.compliance_score_eval import ComplianceScoreEvalService
from hotel_corporate_features.encoder_compat_layer import EncoderCompatLayerService
from hotel_corporate_features.hotel_feature_vault import HotelFeatureRecord
from hotel_corporate_features.room_bundle_ranker import RoomBundleRankerService
from hotel_corporate_features.travel_policy_codec import TravelPolicyCodecService


def _produce_pipeline_artifacts(request_id: str = "REQ-AUD-01"):
    policy_svc = TravelPolicyCodecService(
        {
            "policy_bundle_version": "corp-policy-2026.11",
            "policy_windows": [
                {
                    "rule_id": "POL-T1-2026H2",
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
                }
            ],
        }
    )
    policy_res = policy_svc.resolve_booking_context(
        {
            "request_id": request_id,
            "employee_id": "EMP-AUD",
            "city_code": "SHA",
            "city_tier": "tier1",
            "employee_grade": "L2",
            "booking_timestamp": "2026-11-18T10:00:00+08:00",
            "nights": 2,
        }
    )
    encoder = EncoderCompatLayerService({"codec_code_version": "codec-2.4.0"})
    fallback = ColdPropertyFallbackService()
    evaluator = ComplianceScoreEvalService()
    ranker = RoomBundleRankerService()

    rec = HotelFeatureRecord(
        hotel_id="HTL-AUD-01",
        room_plan_id="PLAN-AUD-01",
        hotel_name="审计演示协议酒店",
        city_code="SHA",
        district_code="LUJIAZUI",
        chain_group_code="atour",
        property_star_rating=4.0,
        contract_rate_cny=Decimal("540.00"),
        breakfast_tier="single",
        breakfast_addon_cny=Decimal("0.00"),
        refund_policy_code="free_before_18h",
        commute_distance_km=1.5,
        vat_invoice_supported=True,
        historical_fulfillment_rate=None,
        base_compliance_logit=None,
        historical_impression_position=4,
        feature_updated_at=datetime(2026, 11, 18, tzinfo=timezone.utc),
        source_schema_version="v1",
        is_newly_signed=True,
    )
    encoded = encoder.encode_record(rec)
    bundles = [fallback.resolve_feature_bundle(rec, encoded, [], policy_res.context.booking_timestamp)]
    eval_batch = evaluator.evaluate_batch(policy_res.context, bundles)
    ranking = ranker.rank_eligible_rooms(policy_res.context, eval_batch.evaluations)
    return policy_res, bundles, eval_batch, ranking, encoder.cache_stats()


class TestBookingFeatureAudit(unittest.TestCase):
    """Unit tests for booking_feature_audit SQLite WAL ledger and atomic JSON export."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "audit.sqlite3"
        self.service = BookingFeatureAuditService(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_audit_database_uses_sqlite_wal_mode(self) -> None:
        self.assertEqual(self.service.journal_mode(), "wal")

    def test_record_decision_binds_policy_version_and_feature_config_hash(self) -> None:
        policy_res, bundles, eval_batch, ranking, cache_stats = _produce_pipeline_artifacts("REQ-BIND")
        entry = self.service.record_decision(policy_res, bundles, eval_batch, ranking, cache_stats)
        self.assertEqual(entry.policy_bundle_version, "corp-policy-2026.11")
        self.assertEqual(entry.matched_rule_id, "POL-T1-2026H2")
        self.assertEqual(entry.feature_config_hash, cache_stats.active_config_hash)
        self.assertEqual(entry.fallback_count, 1)
        self.assertEqual(entry.top_hotel_id, "HTL-AUD-01")
        self.assertEqual(len(entry.payload_sha256), 64)

    def test_verify_record_integrity_passes_for_unmodified_entry(self) -> None:
        artifacts = _produce_pipeline_artifacts("REQ-INTACT")
        entry = self.service.record_decision(*artifacts)
        report = self.service.verify_record_integrity(entry.audit_id)
        self.assertTrue(report.is_intact)
        self.assertEqual(report.expected_sha256, report.recomputed_sha256)

    def test_verify_record_integrity_detects_tampered_payload(self) -> None:
        artifacts = _produce_pipeline_artifacts("REQ-TAMPER")
        entry = self.service.record_decision(*artifacts)
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute(
                "UPDATE booking_audit_ledger SET audit_payload_json = ? WHERE audit_id = ?",
                ('{"tampered":true}', entry.audit_id),
            )
        report = self.service.verify_record_integrity(entry.audit_id)
        self.assertFalse(report.is_intact)
        self.assertNotEqual(report.expected_sha256, report.recomputed_sha256)

    def test_list_audit_entries_filters_by_request_id(self) -> None:
        self.service.record_decision(*_produce_pipeline_artifacts("REQ-FILTER-A"))
        self.service.record_decision(*_produce_pipeline_artifacts("REQ-FILTER-B"))
        only_a = self.service.list_audit_entries(request_id="REQ-FILTER-A")
        self.assertEqual(len(only_a), 1)
        self.assertEqual(only_a[0].request_id, "REQ-FILTER-A")

    def test_atomic_json_snapshot_export_writes_valid_json_without_leftover_tmp(self) -> None:
        self.service.record_decision(*_produce_pipeline_artifacts("REQ-SNAP-1"))
        self.service.record_decision(*_produce_pipeline_artifacts("REQ-SNAP-2"))
        export_dir = Path(self._tmp.name) / "exports"
        snapshot_path = export_dir / "audit_snapshot.json"
        result = self.service.export_atomic_json_snapshot(snapshot_path)
        self.assertEqual(result.record_count, 2)
        self.assertTrue(snapshot_path.is_file())
        leftover_tmp = list(export_dir.glob("*.tmp"))
        self.assertEqual(leftover_tmp, [])
        parsed = json.loads(snapshot_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["record_count"], 2)
        self.assertEqual(len(parsed["records"]), 2)

    def test_missing_audit_id_raises_key_error_on_integrity_check(self) -> None:
        with self.assertRaises(KeyError):
            self.service.verify_record_integrity("AUD-NON-EXISTENT")


if __name__ == "__main__":
    unittest.main()
