from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class BookingAuditEntry:
    """Persistent audit ledger record binding policy versions, feature hashes, and outcomes."""

    audit_id: str
    request_id: str
    employee_id: str
    city_code: str
    policy_bundle_version: str
    matched_rule_id: str
    matched_rule_version: str
    has_policy_overlap_conflict: bool
    codec_code_version: str
    feature_config_hash: str
    evaluation_status: str
    ranking_status: str
    total_candidates: int
    eligible_count: int
    fallback_count: int
    ood_rejected_count: int
    top_hotel_id: str | None
    top_room_plan_id: str | None
    payload_sha256: str
    recorded_at: str
    audit_payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "request_id": self.request_id,
            "employee_id": self.employee_id,
            "city_code": self.city_code,
            "policy_bundle_version": self.policy_bundle_version,
            "matched_rule_id": self.matched_rule_id,
            "matched_rule_version": self.matched_rule_version,
            "has_policy_overlap_conflict": self.has_policy_overlap_conflict,
            "codec_code_version": self.codec_code_version,
            "feature_config_hash": self.feature_config_hash,
            "evaluation_status": self.evaluation_status,
            "ranking_status": self.ranking_status,
            "total_candidates": self.total_candidates,
            "eligible_count": self.eligible_count,
            "fallback_count": self.fallback_count,
            "ood_rejected_count": self.ood_rejected_count,
            "top_hotel_id": self.top_hotel_id,
            "top_room_plan_id": self.top_room_plan_id,
            "payload_sha256": self.payload_sha256,
            "recorded_at": self.recorded_at,
            "audit_payload": self.audit_payload,
        }


@dataclass(frozen=True)
class AuditIntegrityReport:
    """Result of verifying stored audit ledger hash consistency for replay safety."""

    audit_id: str
    request_id: str
    expected_sha256: str
    recomputed_sha256: str
    is_intact: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "request_id": self.request_id,
            "expected_sha256": self.expected_sha256,
            "recomputed_sha256": self.recomputed_sha256,
            "is_intact": self.is_intact,
        }


@dataclass(frozen=True)
class AtomicExportResult:
    """Summary of an atomic JSON audit snapshot export."""

    output_path: str
    record_count: int
    snapshot_sha256: str
    exported_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_path": self.output_path,
            "record_count": self.record_count,
            "snapshot_sha256": self.snapshot_sha256,
            "exported_at": self.exported_at,
        }
