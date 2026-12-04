from __future__ import annotations

import contextlib
import copy
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
from urllib.request import Request, urlopen

from hotel_corporate_features.cli import run_cli
from hotel_corporate_features.config_loader import load_runtime_config
from hotel_corporate_features.http_server import create_http_server
from hotel_corporate_features.pipeline import CorporateHotelRecommendationPipeline

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = PROJECT_ROOT / "sample_data"
CONFIG_DIR = PROJECT_ROOT / "configs"


class TestEndToEndWorkflow(unittest.TestCase):
    """End-to-end integration tests across all 7 modules, CLI, and HTTP API."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "data"
        self.runtime_cfg = load_runtime_config(
            config_dir=CONFIG_DIR,
            data_dir=self.data_dir,
        )
        self.pipeline = CorporateHotelRecommendationPipeline(self.runtime_cfg)
        self.pipeline.ingest_jsonl_historical_events(
            SAMPLE_DIR / "historical_stay_observations.jsonl"
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_normal_sample_runs_all_seven_modules_and_persists_audit(self) -> None:
        payload = json.loads((SAMPLE_DIR / "corporate_booking_normal.json").read_text(encoding="utf-8"))
        response = self.pipeline.run_recommendation(payload)

        self.assertEqual(response.policy_resolution.resolution_status, "matched")
        self.assertEqual(response.evaluation_batch.evaluation_status, "ok")
        self.assertEqual(response.ranking_result.ranking_status, "ok")
        # Over-cap luxury Marriott is filtered out; 3 compliant hotels remain (v2, v1, cold-start)
        self.assertEqual(response.evaluation_batch.eligible_count, 3)
        self.assertEqual(len(response.ranking_result.ranked_rooms), 3)
        self.assertEqual(response.audit_entry.fallback_count, 1)
        # Verify future event in historical_stay_observations.jsonl was excluded (TRAP-42)
        future_excluded = sum(
            bundle.fallback_trace.excluded_future_events_count
            for bundle in response.resolved_bundles
        )
        self.assertGreaterEqual(future_excluded, 1)

        integrity = self.pipeline.audit_service.verify_record_integrity(response.audit_entry.audit_id)
        self.assertTrue(integrity.is_intact)

    def test_dirty_sample_handles_overlap_v1_evolution_and_ood_rejection(self) -> None:
        """Verifies TRAP-25 overlap, TRAP-17 schema evolution, TRAP-44 OOD rejection end-to-end."""
        payload = json.loads((SAMPLE_DIR / "corporate_booking_dirty.json").read_text(encoding="utf-8"))
        response = self.pipeline.run_recommendation(payload)

        self.assertTrue(response.policy_resolution.context.has_policy_overlap_conflict)
        self.assertEqual(
            response.policy_resolution.resolution_status,
            "conflict_detected_strict_cap_applied",
        )
        self.assertEqual(response.evaluation_batch.ood_rejected_count, 1)
        self.assertEqual(response.evaluation_batch.eligible_count, 1)
        self.assertEqual(response.ranking_result.ranked_rooms[0].hotel_id, "HTL-DIRTY-V1")
        self.assertEqual(response.ranking_result.ranked_rooms[0].source_schema_version, "v1")
        self.assertTrue(response.ranking_result.ranked_rooms[0].used_fallback)

    def test_empty_compliant_sample_returns_safe_empty_pool(self) -> None:
        """Verifies TRAP-43 empty compliant pool produces structured empty ranking safely."""
        payload = json.loads((SAMPLE_DIR / "corporate_booking_empty.json").read_text(encoding="utf-8"))
        response = self.pipeline.run_recommendation(payload)
        self.assertEqual(response.evaluation_batch.evaluation_status, "no_compliant_candidates")
        self.assertEqual(response.ranking_result.ranking_status, "empty_eligible_pool")
        self.assertEqual(response.ranking_result.ranked_rooms, ())
        self.assertIsNone(response.audit_entry.top_hotel_id)

    def test_codec_config_update_rotates_audit_feature_hash_across_runs(self) -> None:
        """Verifies TRAP-54 config hash rotation propagates into audit ledger."""
        payload = json.loads((SAMPLE_DIR / "corporate_booking_normal.json").read_text(encoding="utf-8"))
        first = self.pipeline.run_recommendation(payload)

        updated_codec = copy.deepcopy(self.runtime_cfg.codec_registry)
        updated_codec["codec_code_version"] = "codec-2.5.0"
        self.pipeline.encoder_layer.update_codec_config(updated_codec)

        second = self.pipeline.run_recommendation(payload)
        self.assertNotEqual(first.audit_entry.feature_config_hash, second.audit_entry.feature_config_hash)
        self.assertEqual(second.audit_entry.codec_code_version, "codec-2.5.0")

    def test_http_server_health_routes_rank_and_audit_export_roundtrip(self) -> None:
        server = create_http_server(self.pipeline, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                health = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["vault_journal_mode"], "wal")
            self.assertEqual(health["audit_journal_mode"], "wal")

            with urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))
            route_paths = {item["path"] for item in routes["routes"]}
            self.assertIn("/api/v1/recommendations/rank", route_paths)

            normal_bytes = (SAMPLE_DIR / "corporate_booking_normal.json").read_bytes()
            rank_req = Request(
                f"http://127.0.0.1:{port}/api/v1/recommendations/rank",
                data=normal_bytes,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(rank_req, timeout=5) as resp:
                ranked = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(ranked["ranking"]["ranking_status"], "ok")
            self.assertGreaterEqual(len(ranked["ranking"]["ranked_rooms"]), 1)

            export_target = self.data_dir / "http_audit_snapshot.json"
            export_req = Request(
                f"http://127.0.0.1:{port}/api/v1/audit/export",
                data=json.dumps({"output_path": str(export_target)}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(export_req, timeout=5) as resp:
                exported = json.loads(resp.read().decode("utf-8"))
            self.assertGreaterEqual(exported["record_count"], 1)
            self.assertTrue(export_target.is_file())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_cli_recommend_and_export_snapshot_exit_zero(self) -> None:
        out_json = self.data_dir / "cli_recommendation.json"
        audit_json = self.data_dir / "cli_audit.json"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            exit_code = run_cli(
                [
                    "--config-dir",
                    str(CONFIG_DIR),
                    "--data-dir",
                    str(self.data_dir),
                    "recommend",
                    "--input",
                    str(SAMPLE_DIR / "corporate_booking_normal.json"),
                    "--history",
                    str(SAMPLE_DIR / "historical_stay_observations.jsonl"),
                    "--output",
                    str(out_json),
                    "--export-audit",
                    str(audit_json),
                ]
            )
        self.assertEqual(exit_code, 0)
        self.assertTrue(out_json.is_file())
        self.assertTrue(audit_json.is_file())
        parsed = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertEqual(parsed["ranking"]["ranking_status"], "ok")

    # ------------------------------------------------------------------ #
    # M8 team room rebalance HTTP + CLI integration
    # ------------------------------------------------------------------ #
    def _team_payload(self, team_id: str) -> dict:
        return {
            "team_id": team_id,
            "request_id": f"REQ-{team_id}",
            "as_of_timestamp": "2026-12-04T10:00:00+00:00",
            "members": [
                {
                    "member_id": f"{team_id}-M1",
                    "employee_grade": "L2",
                    "max_nightly_cap": "600.00",
                    "max_commute_km": "8.00",
                    "require_free_cancel": True,
                }
            ],
        }

    def _http(self, server, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        port = server.server_address[1]
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = Request(
            f"http://127.0.0.1:{port}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_team_room_http_plan_confirm_idempotent_retry_and_stale_guard(self) -> None:
        server = create_http_server(self.pipeline, host="127.0.0.1", port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            status, body = self._http(
                server,
                "POST",
                "/api/v1/team-rooms/inventory/sync",
                {
                    "inventory": [
                        {
                            "hotel_id": "H1",
                            "room_plan_id": "RLAST",
                            "hotel_name": "Last",
                            "contract_rate_cny": "350.00",
                            "refund_policy_code": "free_anytime",
                            "commute_distance_km": 1.0,
                            "available_count": 1,
                            "inventory_version": 1,
                        }
                    ]
                },
            )
            self.assertEqual(status, 200)
            self.assertEqual(body["synced_count"], 1)

            _, plan_a = self._http(server, "POST", "/api/v1/team-rooms/plans", self._team_payload("TA"))
            _, plan_b = self._http(server, "POST", "/api/v1/team-rooms/plans", self._team_payload("TB"))
            self.assertEqual(plan_a["plan_status"], "ready")

            status, confirmed = self._http(
                server,
                "POST",
                "/api/v1/team-rooms/confirmations",
                {"idempotency_key": "HTTP-IDEMP-A", "plan": plan_a},
            )
            self.assertEqual(status, 200)
            self.assertEqual(confirmed["confirmation_status"], "confirmed")

            # Idempotent replay returns the same confirmation without double holds.
            status, replay = self._http(
                server,
                "POST",
                "/api/v1/team-rooms/confirmations",
                {"idempotency_key": "HTTP-IDEMP-A", "plan": plan_a},
            )
            self.assertEqual(status, 200)
            self.assertEqual(replay["confirmation_status"], "already_confirmed_replayed")
            self.assertEqual(replay["confirmation_id"], confirmed["confirmation_id"])

            # The competing group loses the last room with a 409 conflict.
            status, exhausted = self._http(
                server,
                "POST",
                "/api/v1/team-rooms/confirmations",
                {"idempotency_key": "HTTP-IDEMP-B", "plan": plan_b},
            )
            self.assertEqual(status, 409)
            self.assertEqual(exhausted["error"], "room_inventory_exhausted")

            _, holds = self._http(server, "GET", "/api/v1/team-rooms/holds")
            self.assertEqual(holds["count"], 1)

            # Late withdrawal invalidates the old plan fingerprint.
            status, _ = self._http(
                server,
                "POST",
                "/api/v1/team-rooms/withdrawals",
                {
                    "withdrawal_id": "HTTP-WD-1",
                    "hotel_id": "H1",
                    "room_plan_id": "RLAST",
                    "withdrawn_count": 1,
                    "effective_at": "2026-12-05T00:00:00+00:00",
                    "effective_inventory_version": 2,
                },
            )
            self.assertEqual(status, 200)
            status, stale = self._http(
                server,
                "POST",
                "/api/v1/team-rooms/confirmations",
                {"idempotency_key": "HTTP-IDEMP-STALE", "plan": plan_b},
            )
            self.assertEqual(status, 409)
            self.assertEqual(stale["error"], "stale_team_room_plan")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_cli_team_plan_and_confirm_roundtrip(self) -> None:
        self.pipeline.sync_team_room_inventory(
            [
                {
                    "hotel_id": "H1",
                    "room_plan_id": "RA",
                    "hotel_name": "RA",
                    "contract_rate_cny": "500.00",
                    "refund_policy_code": "free_anytime",
                    "commute_distance_km": 1.0,
                    "available_count": 2,
                    "inventory_version": 1,
                }
            ]
        )
        request_path = self.data_dir / "team_request.json"
        plan_path = self.data_dir / "team_plan.json"
        request_path.write_text(
            json.dumps(
                {
                    "team_id": "TEAM-CLI",
                    "request_id": "REQ-TEAM-CLI",
                    "as_of_timestamp": "2026-12-04T10:00:00+00:00",
                    "members": [{"member_id": "M1", "max_nightly_cap": "600.00"}],
                }
            ),
            encoding="utf-8",
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            plan_exit = run_cli(
                [
                    "--config-dir",
                    str(CONFIG_DIR),
                    "--data-dir",
                    str(self.data_dir),
                    "team-plan",
                    "--input",
                    str(request_path),
                    "--output",
                    str(plan_path),
                ]
            )
        self.assertEqual(plan_exit, 0)
        self.assertTrue(plan_path.is_file())
        plan_json = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertEqual(plan_json["plan_status"], "ready")

        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            confirm_exit = run_cli(
                [
                    "--config-dir",
                    str(CONFIG_DIR),
                    "--data-dir",
                    str(self.data_dir),
                    "team-confirm",
                    "--plan",
                    str(plan_path),
                    "--idempotency-key",
                    "CLI-IDEMP-1",
                ]
            )
        self.assertEqual(confirm_exit, 0)
        confirmation = json.loads(buf2.getvalue())
        self.assertEqual(confirmation["confirmation_status"], "confirmed")


if __name__ == "__main__":
    unittest.main()
