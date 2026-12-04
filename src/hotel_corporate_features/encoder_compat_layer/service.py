from __future__ import annotations

from collections import deque
import copy
import hashlib
import json
from typing import Any, Sequence

from hotel_corporate_features.hotel_feature_vault import HotelFeatureRecord

from .contracts import (
    CacheStatsSnapshot,
    CyclicFeatureGraphError,
    EncodedHotelVector,
    FeatureStageSpec,
)

DEFAULT_STAGE_GRAPH: tuple[FeatureStageSpec, ...] = (
    FeatureStageSpec(stage_name="schema_align", depends_on=(), param_namespace="schema"),
    FeatureStageSpec(stage_name="vocab_encode", depends_on=("schema_align",), param_namespace="vocabularies"),
    FeatureStageSpec(
        stage_name="continuous_scale",
        depends_on=("schema_align",),
        param_namespace="continuous_scalers",
    ),
    FeatureStageSpec(
        stage_name="bundle_vector",
        depends_on=("vocab_encode", "continuous_scale"),
        param_namespace="codec",
    ),
)


def _stable_sha256(payload: Any) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _assign_bin(value: float, edges: Sequence[float]) -> int:
    for index, edge in enumerate(edges):
        if value <= float(edge):
            return index
    return len(edges)


class EncoderCompatLayerService:
    """v1/v2 feature encoder with DAG cycle detection and hash-keyed cache invalidation."""

    def __init__(
        self,
        codec_config: dict[str, Any],
        stage_graph: Sequence[FeatureStageSpec] | None = None,
    ) -> None:
        self._config = copy.deepcopy(codec_config)
        self._stages = tuple(DEFAULT_STAGE_GRAPH if stage_graph is None else stage_graph)
        self._stage_order = self.validate_stage_dag(self._stages)
        self._codec_code_version = str(self._config.get("codec_code_version", "codec-2.4.0"))
        self._config_hash = self._compute_config_hash()
        self._cache: dict[str, EncodedHotelVector] = {}
        self._last_config_by_entity: dict[tuple[str, str], str] = {}
        self._hits = 0
        self._misses = 0
        self._invalidations = 0

    @staticmethod
    def validate_stage_dag(stages: Sequence[FeatureStageSpec]) -> tuple[str, ...]:
        """Validate feature transformation stages with Kahn topological sort."""
        stage_map = {stage.stage_name: stage for stage in stages}
        if len(stage_map) != len(stages):
            raise ValueError("Duplicate stage names detected in feature transformation graph")

        in_degree: dict[str, int] = {stage.stage_name: 0 for stage in stages}
        dependents: dict[str, list[str]] = {stage.stage_name: [] for stage in stages}
        for stage in stages:
            for parent in stage.depends_on:
                if parent not in stage_map:
                    raise ValueError(f"Unknown upstream stage {parent!r} required by {stage.stage_name!r}")
                dependents[parent].append(stage.stage_name)
                in_degree[stage.stage_name] += 1

        queue = deque(sorted(name for name, deg in in_degree.items() if deg == 0))
        ordered: list[str] = []
        while queue:
            current = queue.popleft()
            ordered.append(current)
            for child in sorted(dependents[current]):
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    queue.append(child)

        if len(ordered) != len(stages):
            cycle_nodes = sorted(name for name, deg in in_degree.items() if deg > 0)
            raise CyclicFeatureGraphError(
                f"Cyclic feature transformation dependency detected among stages: {', '.join(cycle_nodes)}"
            )
        return tuple(ordered)

    def _compute_config_hash(self) -> str:
        material = {
            "codec_code_version": self._codec_code_version,
            "active_schema_version": self._config.get("active_schema_version", "v2"),
            "v1_to_v2_column_map": self._config.get("v1_to_v2_column_map", {}),
            "vocabularies": self._config.get("vocabularies", {}),
            "continuous_scalers": self._config.get("continuous_scalers", {}),
            "stage_order": list(self._stage_order),
        }
        return _stable_sha256(material)[:24]

    @property
    def codec_code_version(self) -> str:
        return self._codec_code_version

    @property
    def active_config_hash(self) -> str:
        return self._config_hash

    @property
    def stage_order(self) -> tuple[str, ...]:
        return self._stage_order

    def update_codec_config(self, updated_config: dict[str, Any]) -> str:
        """Apply updated vocabularies/scalers/code version and rotate config hash immediately."""
        new_config = copy.deepcopy(updated_config)
        new_code_version = str(new_config.get("codec_code_version", self._codec_code_version))
        old_hash = self._config_hash
        self._config = new_config
        self._codec_code_version = new_code_version
        self._config_hash = self._compute_config_hash()
        if self._config_hash != old_hash:
            self._invalidations += len(self._cache)
            self._cache.clear()
        return self._config_hash

    def compute_upstream_digest(self, record: HotelFeatureRecord) -> str:
        """Compute deterministic content hash of upstream canonical feature fields."""
        snapshot = {
            "hotel_id": record.hotel_id,
            "room_plan_id": record.room_plan_id,
            "source_schema_version": record.source_schema_version,
            "contract_rate_cny": str(record.contract_rate_cny),
            "breakfast_tier": record.breakfast_tier,
            "breakfast_addon_cny": str(record.breakfast_addon_cny),
            "refund_policy_code": record.refund_policy_code,
            "commute_distance_km": round(record.commute_distance_km, 4),
            "chain_group_code": record.chain_group_code,
            "property_star_rating": round(record.property_star_rating, 2),
            "vat_invoice_supported": record.vat_invoice_supported,
            "historical_fulfillment_rate": (
                None
                if record.historical_fulfillment_rate is None
                else round(record.historical_fulfillment_rate, 6)
            ),
            "base_compliance_logit": (
                None if record.base_compliance_logit is None else round(record.base_compliance_logit, 6)
            ),
        }
        return _stable_sha256(snapshot)[:24]

    def build_cache_key(self, record: HotelFeatureRecord, upstream_digest: str) -> str:
        return _stable_sha256(
            {
                "entity": f"{record.hotel_id}:{record.room_plan_id}",
                "codec_code_version": self._codec_code_version,
                "config_hash": self._config_hash,
                "upstream_digest": upstream_digest,
            }
        )[:32]

    def encode_record(self, record: HotelFeatureRecord) -> EncodedHotelVector:
        """Encode a v1/v2 HotelFeatureRecord with automatic cache invalidation on config drift."""
        upstream_digest = self.compute_upstream_digest(record)
        cache_key = self.build_cache_key(record, upstream_digest)
        entity_key = (record.hotel_id, record.room_plan_id)

        cached = self._cache.get(cache_key)
        if cached is not None:
            self._hits += 1
            return EncodedHotelVector(
                hotel_id=cached.hotel_id,
                room_plan_id=cached.room_plan_id,
                source_schema_version=cached.source_schema_version,
                codec_code_version=cached.codec_code_version,
                config_hash=cached.config_hash,
                upstream_digest=cached.upstream_digest,
                cache_key=cached.cache_key,
                cache_hit=True,
                invalidation_reason=None,
                breakfast_tier_id=cached.breakfast_tier_id,
                refund_policy_id=cached.refund_policy_id,
                chain_group_id=cached.chain_group_id,
                rate_bin_index=cached.rate_bin_index,
                commute_bin_index=cached.commute_bin_index,
                fulfillment_bin_index=cached.fulfillment_bin_index,
                rate_zscore=cached.rate_zscore,
                commute_zscore=cached.commute_zscore,
                fulfillment_zscore=cached.fulfillment_zscore,
                out_of_range_flags=cached.out_of_range_flags,
                compatibility_notes=cached.compatibility_notes,
                stage_order=cached.stage_order,
            )

        self._misses += 1
        previous_config = self._last_config_by_entity.get(entity_key)
        invalidation_reason: str | None = None
        if previous_config is not None and previous_config != self._config_hash:
            invalidation_reason = f"config_hash_changed:{previous_config[:8]}->{self._config_hash[:8]}"
        elif previous_config is not None:
            invalidation_reason = "upstream_feature_digest_changed"

        vocabs = self._config.get("vocabularies") or {}
        scalers = self._config.get("continuous_scalers") or {}
        notes: list[str] = []
        out_of_range: list[str] = []

        if record.source_schema_version != "v2":
            notes.append(f"compat_bridged_from:{record.source_schema_version}")
        if record.evolution_report and record.evolution_report.renamed_columns:
            notes.append(f"renamed_cols:{len(record.evolution_report.renamed_columns)}")

        breakfast_vocab = vocabs.get("breakfast_tier") or {"none": 0, "single": 1, "double": 2, "executive": 3}
        refund_vocab = vocabs.get("refund_policy_code") or {
            "non_refundable": 0,
            "partial_before_18h": 1,
            "free_before_18h": 2,
            "free_anytime": 3,
        }
        chain_vocab = vocabs.get("chain_group_code") or {"independent": 0}

        breakfast_id = int(breakfast_vocab.get(record.breakfast_tier, 0))
        if record.breakfast_tier not in breakfast_vocab:
            notes.append(f"unknown_breakfast_tier:{record.breakfast_tier}")
        refund_id = int(refund_vocab.get(record.refund_policy_code, 0))
        if record.refund_policy_code not in refund_vocab:
            notes.append(f"unknown_refund_policy:{record.refund_policy_code}")
        chain_id = int(chain_vocab.get(record.chain_group_code, 0))
        if record.chain_group_code not in chain_vocab:
            notes.append(f"unknown_chain_group:{record.chain_group_code}")

        rate_val = float(record.contract_rate_cny)
        rate_cfg = scalers.get("contract_rate_cny") or {
            "bins": [300.0, 500.0, 700.0, 1000.0],
            "mean": 620.0,
            "std": 210.0,
            "min_valid": 80.0,
            "max_valid": 4500.0,
        }
        rate_bin, rate_z, rate_oor = self._scale_continuous("contract_rate_cny", rate_val, rate_cfg)
        if rate_oor:
            out_of_range.append(rate_oor)

        commute_cfg = scalers.get("commute_distance_km") or {
            "bins": [1.0, 2.5, 4.5, 7.0, 12.0],
            "mean": 3.4,
            "std": 2.1,
            "min_valid": 0.0,
            "max_valid": 35.0,
        }
        commute_bin, commute_z, commute_oor = self._scale_continuous(
            "commute_distance_km",
            record.commute_distance_km,
            commute_cfg,
        )
        if commute_oor:
            out_of_range.append(commute_oor)

        fulfill_bin: int | None = None
        fulfill_z: float | None = None
        if record.historical_fulfillment_rate is not None:
            fulfill_cfg = scalers.get("historical_fulfillment_rate") or {
                "bins": [0.75, 0.85, 0.92, 0.96, 0.99],
                "mean": 0.91,
                "std": 0.06,
                "min_valid": 0.2,
                "max_valid": 1.0,
            }
            fulfill_bin, fulfill_z, fulfill_oor = self._scale_continuous(
                "historical_fulfillment_rate",
                record.historical_fulfillment_rate,
                fulfill_cfg,
            )
            if fulfill_oor:
                out_of_range.append(fulfill_oor)
        else:
            notes.append("missing_historical_fulfillment_requires_fallback")

        vector = EncodedHotelVector(
            hotel_id=record.hotel_id,
            room_plan_id=record.room_plan_id,
            source_schema_version=record.source_schema_version,
            codec_code_version=self._codec_code_version,
            config_hash=self._config_hash,
            upstream_digest=upstream_digest,
            cache_key=cache_key,
            cache_hit=False,
            invalidation_reason=invalidation_reason,
            breakfast_tier_id=breakfast_id,
            refund_policy_id=refund_id,
            chain_group_id=chain_id,
            rate_bin_index=rate_bin,
            commute_bin_index=commute_bin,
            fulfillment_bin_index=fulfill_bin,
            rate_zscore=rate_z,
            commute_zscore=commute_z,
            fulfillment_zscore=fulfill_z,
            out_of_range_flags=tuple(out_of_range),
            compatibility_notes=tuple(notes),
            stage_order=self._stage_order,
        )
        self._cache[cache_key] = vector
        self._last_config_by_entity[entity_key] = self._config_hash
        return vector

    def encode_batch(self, records: Sequence[HotelFeatureRecord]) -> list[EncodedHotelVector]:
        return [self.encode_record(record) for record in records]

    def cache_stats(self) -> CacheStatsSnapshot:
        return CacheStatsSnapshot(
            codec_code_version=self._codec_code_version,
            active_config_hash=self._config_hash,
            cached_entries=len(self._cache),
            cache_hits=self._hits,
            cache_misses=self._misses,
            invalidations_triggered=self._invalidations,
        )

    @staticmethod
    def _scale_continuous(
        field_name: str,
        value: float,
        scaler_cfg: dict[str, Any],
    ) -> tuple[int, float, str | None]:
        mean = float(scaler_cfg.get("mean", 0.0))
        std = max(1e-6, float(scaler_cfg.get("std", 1.0)))
        bins = scaler_cfg.get("bins") or []
        min_valid = float(scaler_cfg.get("min_valid", -1e9))
        max_valid = float(scaler_cfg.get("max_valid", 1e9))
        oor_flag: str | None = None
        if value < min_valid or value > max_valid:
            oor_flag = f"{field_name}:{value:.3f}_outside_[{min_valid:.2f},{max_valid:.2f}]"
        bin_idx = _assign_bin(value, bins)
        zscore = (value - mean) / std
        return bin_idx, zscore, oor_flag
