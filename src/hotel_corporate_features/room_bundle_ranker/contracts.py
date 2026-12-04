from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class ChannelScoreBreakdown:
    """Heterogeneous channel raw values, percentile-calibrated scores, and RRF terms."""

    raw_scores: dict[str, float]
    percentile_scores: dict[str, float]
    channel_ranks: dict[str, int]
    rrf_score: float
    calibrated_quantile_score: float
    propensity_estimate: float
    ips_weight: float
    debiased_final_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_scores": {key: round(val, 6) for key, val in self.raw_scores.items()},
            "percentile_scores": {key: round(val, 6) for key, val in self.percentile_scores.items()},
            "channel_ranks": dict(self.channel_ranks),
            "rrf_score": round(self.rrf_score, 6),
            "calibrated_quantile_score": round(self.calibrated_quantile_score, 6),
            "propensity_estimate": round(self.propensity_estimate, 6),
            "ips_weight": round(self.ips_weight, 6),
            "debiased_final_score": round(self.debiased_final_score, 6),
        }


@dataclass(frozen=True)
class RankedRoomRecommendation:
    """Single compliant corporate hotel room entry in the final ranked list."""

    rank: int
    hotel_id: str
    room_plan_id: str
    hotel_name: str
    nightly_effective_rate: Decimal
    stay_grand_total: Decimal
    breakfast_tier: str
    refund_policy_code: str
    commute_distance_km: float
    calibrated_confidence: float
    historical_impression_position: int
    used_fallback: bool
    fallback_level: str
    source_schema_version: str
    score_breakdown: ChannelScoreBreakdown

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "hotel_id": self.hotel_id,
            "room_plan_id": self.room_plan_id,
            "hotel_name": self.hotel_name,
            "nightly_effective_rate": str(self.nightly_effective_rate),
            "stay_grand_total": str(self.stay_grand_total),
            "breakfast_tier": self.breakfast_tier,
            "refund_policy_code": self.refund_policy_code,
            "commute_distance_km": round(self.commute_distance_km, 3),
            "calibrated_confidence": round(self.calibrated_confidence, 6),
            "historical_impression_position": self.historical_impression_position,
            "used_fallback": self.used_fallback,
            "fallback_level": self.fallback_level,
            "source_schema_version": self.source_schema_version,
            "score_breakdown": self.score_breakdown.to_dict(),
        }


@dataclass(frozen=True)
class RoomRankingResult:
    """Final ranked corporate room list after scale-invariant fusion and IPS debiasing."""

    request_id: str
    ranking_status: str
    rrf_k: float
    ips_enabled: bool
    ranked_rooms: tuple[RankedRoomRecommendation, ...] = field(default_factory=tuple)
    excluded_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "ranking_status": self.ranking_status,
            "rrf_k": self.rrf_k,
            "ips_enabled": self.ips_enabled,
            "excluded_count": self.excluded_count,
            "ranked_rooms": [item.to_dict() for item in self.ranked_rooms],
        }
