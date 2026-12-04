from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from hotel_corporate_features.encoder_compat_layer import EncodedHotelVector
from hotel_corporate_features.hotel_feature_vault import HotelFeatureRecord


@dataclass(frozen=True)
class FallbackPriorTrace:
    """Point-in-time provenance of hierarchical cold-start fallback estimation."""

    used_fallback: bool
    fallback_level: str
    as_of_timestamp: datetime
    window_start_timestamp: datetime
    historical_sample_count: int
    excluded_future_events_count: int
    excluded_expired_events_count: int
    imputed_fulfillment_rate: float
    imputed_compliance_logit: float
    imputed_breakfast_prior: float
    imputed_refund_prior: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "used_fallback": self.used_fallback,
            "fallback_level": self.fallback_level,
            "as_of_timestamp": self.as_of_timestamp.isoformat(),
            "window_start_timestamp": self.window_start_timestamp.isoformat(),
            "historical_sample_count": self.historical_sample_count,
            "excluded_future_events_count": self.excluded_future_events_count,
            "excluded_expired_events_count": self.excluded_expired_events_count,
            "imputed_fulfillment_rate": round(self.imputed_fulfillment_rate, 6),
            "imputed_compliance_logit": round(self.imputed_compliance_logit, 6),
            "imputed_breakfast_prior": round(self.imputed_breakfast_prior, 6),
            "imputed_refund_prior": round(self.imputed_refund_prior, 6),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ResolvedFeatureBundle:
    """Complete hotel feature bundle after compatibility encoding and cold-start fallback."""

    record: HotelFeatureRecord
    encoded: EncodedHotelVector
    effective_fulfillment_rate: float
    effective_compliance_logit: float
    effective_breakfast_prior: float
    effective_refund_prior: float
    fallback_trace: FallbackPriorTrace

    def to_dict(self) -> dict[str, Any]:
        return {
            "hotel_id": self.record.hotel_id,
            "room_plan_id": self.record.room_plan_id,
            "effective_fulfillment_rate": round(self.effective_fulfillment_rate, 6),
            "effective_compliance_logit": round(self.effective_compliance_logit, 6),
            "effective_breakfast_prior": round(self.effective_breakfast_prior, 6),
            "effective_refund_prior": round(self.effective_refund_prior, 6),
            "fallback_trace": self.fallback_trace.to_dict(),
            "encoded": self.encoded.to_dict(),
        }
