from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any, Sequence

from hotel_corporate_features.cold_property_fallback import ResolvedFeatureBundle
from hotel_corporate_features.compliance_score_eval import ComplianceEvaluationBatch
from hotel_corporate_features.encoder_compat_layer import CacheStatsSnapshot
from hotel_corporate_features.room_bundle_ranker import RoomRankingResult
from hotel_corporate_features.travel_policy_codec import PolicyResolutionResult

from .contracts import AtomicExportResult, AuditIntegrityReport, BookingAuditEntry


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class BookingFeatureAuditService:
    """SQLite WAL audit ledger binding policy versions and feature hashes with atomic JSON export."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS booking_audit_ledger (
                    audit_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    employee_id TEXT NOT NULL,
                    city_code TEXT NOT NULL,
                    policy_bundle_version TEXT NOT NULL,
                    matched_rule_id TEXT NOT NULL,
                    matched_rule_version TEXT NOT NULL,
                    has_policy_overlap_conflict INTEGER NOT NULL,
                    codec_code_version TEXT NOT NULL,
                    feature_config_hash TEXT NOT NULL,
                    evaluation_status TEXT NOT NULL,
                    ranking_status TEXT NOT NULL,
                    total_candidates INTEGER NOT NULL,
                    eligible_count INTEGER NOT NULL,
                    fallback_count INTEGER NOT NULL,
                    ood_rejected_count INTEGER NOT NULL,
                    top_hotel_id TEXT,
                    top_room_plan_id TEXT,
                    payload_sha256 TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    audit_payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_audit_request_id
                    ON booking_audit_ledger (request_id, recorded_at DESC);
                CREATE INDEX IF NOT EXISTS idx_audit_config_hash
                    ON booking_audit_ledger (feature_config_hash);
                """
            )

    def journal_mode(self) -> str:
        with self._connect() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"

    def record_decision(
        self,
        policy_result: PolicyResolutionResult,
        resolved_bundles: Sequence[ResolvedFeatureBundle],
        evaluation_batch: ComplianceEvaluationBatch,
        ranking_result: RoomRankingResult,
        cache_stats: CacheStatsSnapshot,
    ) -> BookingAuditEntry:
        """Persist a tamper-evident audit entry tying policy version and feature hash to ranking."""
        context = policy_result.context
        recorded_at = datetime.now(timezone.utc).isoformat()
        fallback_count = sum(1 for bundle in resolved_bundles if bundle.fallback_trace.used_fallback)
        top_room = ranking_result.ranked_rooms[0] if ranking_result.ranked_rooms else None

        audit_payload: dict[str, Any] = {
            "policy_resolution": {
                "resolution_status": policy_result.resolution_status,
                "policy_bundle_version": context.policy_bundle_version,
                "matched_rule_id": context.matched_rule_id,
                "matched_rule_version": context.matched_rule_version,
                "has_policy_overlap_conflict": context.has_policy_overlap_conflict,
                "conflict_rule_ids": list(context.conflict_rule_ids),
                "conflict_count": len(policy_result.conflicts),
            },
            "feature_codec": {
                "codec_code_version": cache_stats.codec_code_version,
                "feature_config_hash": cache_stats.active_config_hash,
                "cache_hits": cache_stats.cache_hits,
                "cache_misses": cache_stats.cache_misses,
                "invalidations_triggered": cache_stats.invalidations_triggered,
            },
            "fallback_summary": [
                {
                    "hotel_id": bundle.record.hotel_id,
                    "room_plan_id": bundle.record.room_plan_id,
                    "source_schema_version": bundle.record.source_schema_version,
                    "used_fallback": bundle.fallback_trace.used_fallback,
                    "fallback_level": bundle.fallback_trace.fallback_level,
                    "excluded_future_events_count": bundle.fallback_trace.excluded_future_events_count,
                    "reason": bundle.fallback_trace.reason,
                }
                for bundle in resolved_bundles
            ],
            "evaluation_summary": {
                "evaluation_status": evaluation_batch.evaluation_status,
                "total_candidates": evaluation_batch.total_candidates,
                "eligible_count": evaluation_batch.eligible_count,
                "ood_rejected_count": evaluation_batch.ood_rejected_count,
                "policy_rejected_count": evaluation_batch.policy_rejected_count,
            },
            "ranking_summary": {
                "ranking_status": ranking_result.ranking_status,
                "ips_enabled": ranking_result.ips_enabled,
                "ranked_hotel_ids": [room.hotel_id for room in ranking_result.ranked_rooms],
            },
        }
        canonical_payload = _canonical_json(audit_payload)
        payload_sha256 = _sha256_text(canonical_payload)
        audit_id = f"AUD-{_sha256_text(f'{context.request_id}:{recorded_at}:{payload_sha256}')[:16]}"

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO booking_audit_ledger (
                    audit_id, request_id, employee_id, city_code,
                    policy_bundle_version, matched_rule_id, matched_rule_version,
                    has_policy_overlap_conflict, codec_code_version, feature_config_hash,
                    evaluation_status, ranking_status, total_candidates, eligible_count,
                    fallback_count, ood_rejected_count, top_hotel_id, top_room_plan_id,
                    payload_sha256, recorded_at, audit_payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    audit_id,
                    context.request_id,
                    context.employee_id,
                    context.city_code,
                    context.policy_bundle_version,
                    context.matched_rule_id,
                    context.matched_rule_version,
                    int(context.has_policy_overlap_conflict),
                    cache_stats.codec_code_version,
                    cache_stats.active_config_hash,
                    evaluation_batch.evaluation_status,
                    ranking_result.ranking_status,
                    evaluation_batch.total_candidates,
                    evaluation_batch.eligible_count,
                    fallback_count,
                    evaluation_batch.ood_rejected_count,
                    top_room.hotel_id if top_room else None,
                    top_room.room_plan_id if top_room else None,
                    payload_sha256,
                    recorded_at,
                    canonical_payload,
                ),
            )

        return BookingAuditEntry(
            audit_id=audit_id,
            request_id=context.request_id,
            employee_id=context.employee_id,
            city_code=context.city_code,
            policy_bundle_version=context.policy_bundle_version,
            matched_rule_id=context.matched_rule_id,
            matched_rule_version=context.matched_rule_version,
            has_policy_overlap_conflict=context.has_policy_overlap_conflict,
            codec_code_version=cache_stats.codec_code_version,
            feature_config_hash=cache_stats.active_config_hash,
            evaluation_status=evaluation_batch.evaluation_status,
            ranking_status=ranking_result.ranking_status,
            total_candidates=evaluation_batch.total_candidates,
            eligible_count=evaluation_batch.eligible_count,
            fallback_count=fallback_count,
            ood_rejected_count=evaluation_batch.ood_rejected_count,
            top_hotel_id=top_room.hotel_id if top_room else None,
            top_room_plan_id=top_room.room_plan_id if top_room else None,
            payload_sha256=payload_sha256,
            recorded_at=recorded_at,
            audit_payload=audit_payload,
        )

    def list_audit_entries(
        self,
        *,
        request_id: str | None = None,
        limit: int = 50,
    ) -> list[BookingAuditEntry]:
        with self._connect() as conn:
            if request_id:
                rows = conn.execute(
                    """
                    SELECT * FROM booking_audit_ledger
                    WHERE request_id = ?
                    ORDER BY recorded_at DESC, audit_id DESC
                    LIMIT ?
                    """,
                    (request_id, max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM booking_audit_ledger
                    ORDER BY recorded_at DESC, audit_id DESC
                    LIMIT ?
                    """,
                    (max(1, int(limit)),),
                ).fetchall()
        return [self._row_to_entry(row) for row in rows]

    def get_audit_entry(self, audit_id: str) -> BookingAuditEntry | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM booking_audit_ledger WHERE audit_id = ?",
                (audit_id,),
            ).fetchone()
        return self._row_to_entry(row) if row is not None else None

    def verify_record_integrity(self, audit_id: str) -> AuditIntegrityReport:
        entry = self.get_audit_entry(audit_id)
        if entry is None:
            raise KeyError(f"Audit record not found: {audit_id}")
        recomputed = _sha256_text(_canonical_json(entry.audit_payload))
        return AuditIntegrityReport(
            audit_id=entry.audit_id,
            request_id=entry.request_id,
            expected_sha256=entry.payload_sha256,
            recomputed_sha256=recomputed,
            is_intact=(recomputed == entry.payload_sha256),
        )

    def export_atomic_json_snapshot(
        self,
        output_path: str | Path,
        *,
        request_id: str | None = None,
        limit: int = 500,
    ) -> AtomicExportResult:
        """Write audit ledger snapshot atomically via temp file + fsync + os.replace."""
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        entries = self.list_audit_entries(request_id=request_id, limit=limit)
        exported_at = datetime.now(timezone.utc).isoformat()
        snapshot_body = {
            "schema": "hotel_corporate_features.audit_snapshot.v1",
            "exported_at": exported_at,
            "record_count": len(entries),
            "records": [entry.to_dict() for entry in entries],
        }
        serialized = json.dumps(snapshot_body, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        snapshot_sha = _sha256_text(serialized)

        tmp_fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=str(target.parent),
        )
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

        return AtomicExportResult(
            output_path=str(target),
            record_count=len(entries),
            snapshot_sha256=snapshot_sha,
            exported_at=exported_at,
        )

    @staticmethod
    def _row_to_entry(row: sqlite3.Row) -> BookingAuditEntry:
        return BookingAuditEntry(
            audit_id=row["audit_id"],
            request_id=row["request_id"],
            employee_id=row["employee_id"],
            city_code=row["city_code"],
            policy_bundle_version=row["policy_bundle_version"],
            matched_rule_id=row["matched_rule_id"],
            matched_rule_version=row["matched_rule_version"],
            has_policy_overlap_conflict=bool(row["has_policy_overlap_conflict"]),
            codec_code_version=row["codec_code_version"],
            feature_config_hash=row["feature_config_hash"],
            evaluation_status=row["evaluation_status"],
            ranking_status=row["ranking_status"],
            total_candidates=int(row["total_candidates"]),
            eligible_count=int(row["eligible_count"]),
            fallback_count=int(row["fallback_count"]),
            ood_rejected_count=int(row["ood_rejected_count"]),
            top_hotel_id=row["top_hotel_id"],
            top_room_plan_id=row["top_room_plan_id"],
            payload_sha256=row["payload_sha256"],
            recorded_at=row["recorded_at"],
            audit_payload=json.loads(row["audit_payload_json"]),
        )
