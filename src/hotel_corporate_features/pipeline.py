from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Iterable, Sequence

from hotel_corporate_features.booking_feature_audit import (
    AtomicExportResult,
    BookingAuditEntry,
    BookingFeatureAuditService,
)
from hotel_corporate_features.cold_property_fallback import (
    ColdPropertyFallbackService,
    ResolvedFeatureBundle,
)
from hotel_corporate_features.compliance_score_eval import (
    ComplianceEvaluationBatch,
    ComplianceScoreEvalService,
)
from hotel_corporate_features.config_loader import RuntimeConfig
from hotel_corporate_features.encoder_compat_layer import EncoderCompatLayerService
from hotel_corporate_features.hotel_feature_vault import (
    HotelFeatureRecord,
    HotelFeatureVaultService,
    VaultQueryFilter,
)
from hotel_corporate_features.room_bundle_ranker import (
    RoomBundleRankerService,
    RoomRankingResult,
)
from hotel_corporate_features.team_room_rebalance import (
    TeamPlanConfirmation,
    TeamRoomPlan,
    TeamRoomRebalanceService,
)
from hotel_corporate_features.travel_policy_codec import (
    PolicyResolutionResult,
    TravelPolicyCodecService,
)


@dataclass(frozen=True)
class RecommendationWorkflowResponse:
    """Aggregated response across all 7 corporate hotel feature modules."""

    policy_resolution: PolicyResolutionResult
    resolved_bundles: tuple[ResolvedFeatureBundle, ...]
    evaluation_batch: ComplianceEvaluationBatch
    ranking_result: RoomRankingResult
    audit_entry: BookingAuditEntry

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.policy_resolution.context.request_id,
            "policy_resolution": self.policy_resolution.to_dict(),
            "feature_resolution_summary": {
                "codec_code_version": self.audit_entry.codec_code_version,
                "feature_config_hash": self.audit_entry.feature_config_hash,
                "candidate_count": len(self.resolved_bundles),
                "fallback_count": self.audit_entry.fallback_count,
                "schema_versions": sorted(
                    {bundle.record.source_schema_version for bundle in self.resolved_bundles}
                ),
                "excluded_future_events_total": sum(
                    bundle.fallback_trace.excluded_future_events_count
                    for bundle in self.resolved_bundles
                ),
            },
            "evaluation": self.evaluation_batch.to_dict(),
            "ranking": self.ranking_result.to_dict(),
            "audit": {
                "audit_id": self.audit_entry.audit_id,
                "payload_sha256": self.audit_entry.payload_sha256,
                "recorded_at": self.audit_entry.recorded_at,
                "policy_bundle_version": self.audit_entry.policy_bundle_version,
                "matched_rule_id": self.audit_entry.matched_rule_id,
                "feature_config_hash": self.audit_entry.feature_config_hash,
            },
        }


class CorporateHotelRecommendationPipeline:
    """Orchestrates policy decoding, WAL vault, compat encoding, fallback, eval, ranking, audit."""

    def __init__(self, runtime_config: RuntimeConfig) -> None:
        self._config = runtime_config
        self.policy_codec = TravelPolicyCodecService(runtime_config.policy_rules)
        self.feature_vault = HotelFeatureVaultService(
            db_path=runtime_config.vault_db_path,
            column_map=runtime_config.codec_registry.get("v1_to_v2_column_map"),
        )
        self.encoder_layer = EncoderCompatLayerService(runtime_config.codec_registry)
        self.fallback_service = ColdPropertyFallbackService(
            runtime_config.codec_registry.get("fallback_priors")
        )
        self.compliance_eval = ComplianceScoreEvalService(
            runtime_config.codec_registry.get("calibration")
        )
        self.ranker = RoomBundleRankerService(
            runtime_config.codec_registry.get("fusion_ranking")
        )
        self.audit_service = BookingFeatureAuditService(runtime_config.audit_db_path)
        self.team_room_service = TeamRoomRebalanceService(runtime_config.team_room_db_path)

    @property
    def runtime_config(self) -> RuntimeConfig:
        return self._config

    def ingest_jsonl_historical_events(self, jsonl_path: str | Path) -> int:
        path = Path(jsonl_path)
        records: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as handle:
            for raw_line in handle:
                stripped = raw_line.strip()
                if stripped:
                    records.append(json.loads(stripped))
        ingested = self.feature_vault.ingest_historical_events(records)
        return len(ingested)

    def store_hotel_features(self, raw_records: Iterable[dict[str, Any]]) -> list[HotelFeatureRecord]:
        return self.feature_vault.upsert_hotel_features(raw_records)

    def validate_policy_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        override_windows = payload.get("policy_windows")
        request_ctx = payload.get("booking_request") or payload
        result = self.policy_codec.resolve_booking_context(
            request_ctx,
            override_windows=override_windows,
        )
        return result.to_dict()

    def run_recommendation(
        self,
        payload: dict[str, Any],
        *,
        enable_ips_debias: bool = True,
    ) -> RecommendationWorkflowResponse:
        """Execute full 7-module workflow for a corporate hotel booking request payload."""
        booking_request = payload.get("booking_request") or payload
        override_windows = payload.get("policy_windows")
        policy_result = self.policy_codec.resolve_booking_context(
            booking_request,
            override_windows=override_windows,
        )
        context = policy_result.context

        if payload.get("historical_events"):
            self.feature_vault.ingest_historical_events(payload["historical_events"])

        candidate_records: Sequence[HotelFeatureRecord]
        if "candidate_hotels" in payload:
            raw_candidates = payload.get("candidate_hotels") or []
            if raw_candidates:
                candidate_records = self.feature_vault.upsert_hotel_features(raw_candidates)
            else:
                candidate_records = []
        else:
            candidate_records = self.feature_vault.query_hotel_features(
                VaultQueryFilter(
                    city_code=context.city_code,
                    district_code=payload.get("filter_district_code"),
                    include_newly_signed=True,
                    limit=int(payload.get("candidate_limit", 100)),
                )
            )

        encoded_vectors = self.encoder_layer.encode_batch(candidate_records)
        historical_events = self.feature_vault.load_historical_events(city_code=context.city_code)
        resolved_bundles = self.fallback_service.resolve_batch(
            records=candidate_records,
            encoded_vectors=encoded_vectors,
            historical_events=historical_events,
            as_of_timestamp=context.booking_timestamp,
        )

        evaluation_batch = self.compliance_eval.evaluate_batch(context, resolved_bundles)
        ranking_result = self.ranker.rank_eligible_rooms(
            context,
            evaluation_batch.evaluations,
            enable_ips_debias=enable_ips_debias,
        )
        audit_entry = self.audit_service.record_decision(
            policy_result=policy_result,
            resolved_bundles=resolved_bundles,
            evaluation_batch=evaluation_batch,
            ranking_result=ranking_result,
            cache_stats=self.encoder_layer.cache_stats(),
        )
        return RecommendationWorkflowResponse(
            policy_resolution=policy_result,
            resolved_bundles=tuple(resolved_bundles),
            evaluation_batch=evaluation_batch,
            ranking_result=ranking_result,
            audit_entry=audit_entry,
        )

    def export_audit_snapshot(
        self,
        output_path: str | Path,
        *,
        request_id: str | None = None,
        limit: int = 500,
    ) -> AtomicExportResult:
        return self.audit_service.export_atomic_json_snapshot(
            output_path=output_path,
            request_id=request_id,
            limit=limit,
        )

    # ------------------------------------------------------------------ #
    # M8: meeting-group room rebalance (team refill / swap / inventory holds)
    # ------------------------------------------------------------------ #
    def sync_team_room_inventory(self, raw_items: list[dict[str, Any]]) -> None:
        self.team_room_service.sync_inventory(raw_items)

    def record_supplier_withdrawal(self, raw: dict[str, Any]) -> dict[str, Any]:
        return self.team_room_service.apply_supplier_withdrawal(raw)

    def plan_team_rooms(self, payload: dict[str, Any]) -> TeamRoomPlan:
        return self.team_room_service.plan_team_rooms(payload)

    def confirm_team_room_plan(
        self,
        plan: TeamRoomPlan,
        idempotency_key: str,
    ) -> TeamPlanConfirmation:
        return self.team_room_service.confirm_team_plan(plan, idempotency_key)

    def list_team_room_holds(self, *, team_id: str | None = None) -> list[dict[str, Any]]:
        return self.team_room_service.ledger.list_holds(team_id=team_id)

    def health_summary(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "hotel_corporate_features",
            "policy_bundle_version": self.policy_codec.policy_bundle_version,
            "codec_code_version": self.encoder_layer.codec_code_version,
            "feature_config_hash": self.encoder_layer.active_config_hash,
            "vault_journal_mode": self.feature_vault.journal_mode(),
            "audit_journal_mode": self.audit_service.journal_mode(),
            "team_room_journal_mode": self.team_room_service.ledger.journal_mode(),
            "cache_stats": self.encoder_layer.cache_stats().to_dict(),
        }
