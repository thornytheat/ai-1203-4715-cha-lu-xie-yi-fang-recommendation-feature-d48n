from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class CyclicFeatureGraphError(ValueError):
    """Raised when the feature transformation DAG contains a cycle."""


@dataclass(frozen=True)
class FeatureStageSpec:
    """Single stage in the multi-stage feature encoding DAG."""

    stage_name: str
    depends_on: tuple[str, ...] = field(default_factory=tuple)
    param_namespace: str = "global"

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_name": self.stage_name,
            "depends_on": list(self.depends_on),
            "param_namespace": self.param_namespace,
        }


@dataclass(frozen=True)
class EncodedHotelVector:
    """Encoded hotel room feature vector with full config/code provenance hashes."""

    hotel_id: str
    room_plan_id: str
    source_schema_version: str
    codec_code_version: str
    config_hash: str
    upstream_digest: str
    cache_key: str
    cache_hit: bool
    invalidation_reason: str | None
    breakfast_tier_id: int
    refund_policy_id: int
    chain_group_id: int
    rate_bin_index: int
    commute_bin_index: int
    fulfillment_bin_index: int | None
    rate_zscore: float
    commute_zscore: float
    fulfillment_zscore: float | None
    out_of_range_flags: tuple[str, ...]
    compatibility_notes: tuple[str, ...]
    stage_order: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "hotel_id": self.hotel_id,
            "room_plan_id": self.room_plan_id,
            "source_schema_version": self.source_schema_version,
            "codec_code_version": self.codec_code_version,
            "config_hash": self.config_hash,
            "upstream_digest": self.upstream_digest,
            "cache_key": self.cache_key,
            "cache_hit": self.cache_hit,
            "invalidation_reason": self.invalidation_reason,
            "breakfast_tier_id": self.breakfast_tier_id,
            "refund_policy_id": self.refund_policy_id,
            "chain_group_id": self.chain_group_id,
            "rate_bin_index": self.rate_bin_index,
            "commute_bin_index": self.commute_bin_index,
            "fulfillment_bin_index": self.fulfillment_bin_index,
            "rate_zscore": round(self.rate_zscore, 6),
            "commute_zscore": round(self.commute_zscore, 6),
            "fulfillment_zscore": (
                None if self.fulfillment_zscore is None else round(self.fulfillment_zscore, 6)
            ),
            "out_of_range_flags": list(self.out_of_range_flags),
            "compatibility_notes": list(self.compatibility_notes),
            "stage_order": list(self.stage_order),
        }


@dataclass(frozen=True)
class CacheStatsSnapshot:
    """Telemetry snapshot of the feature encoder cache and invalidations."""

    codec_code_version: str
    active_config_hash: str
    cached_entries: int
    cache_hits: int
    cache_misses: int
    invalidations_triggered: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "codec_code_version": self.codec_code_version,
            "active_config_hash": self.active_config_hash,
            "cached_entries": self.cached_entries,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "invalidations_triggered": self.invalidations_triggered,
        }
