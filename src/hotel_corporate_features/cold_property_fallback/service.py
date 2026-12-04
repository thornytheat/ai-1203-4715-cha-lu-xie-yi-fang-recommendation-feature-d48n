from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
from typing import Any, Sequence

from hotel_corporate_features.encoder_compat_layer import EncodedHotelVector
from hotel_corporate_features.hotel_feature_vault import HistoricalStayEvent, HotelFeatureRecord

from .contracts import FallbackPriorTrace, ResolvedFeatureBundle


def _ensure_aware(timestamp: datetime) -> datetime:
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=timezone.utc)
    return timestamp


def _star_bucket(star_rating: float) -> str:
    if star_rating >= 4.5:
        return "upscale"
    if star_rating >= 3.5:
        return "midscale"
    return "economy"


def _rate_to_logit(probability: float) -> float:
    clipped = min(0.995, max(0.005, probability))
    return math.log(clipped / (1.0 - clipped))


class ColdPropertyFallbackService:
    """Point-in-time hierarchical fallback estimator preventing future data leakage."""

    def __init__(self, fallback_config: dict[str, Any] | None = None) -> None:
        cfg = fallback_config or {}
        self._smoothing_strength = max(0.5, float(cfg.get("smoothing_strength", 5.0)))
        self._global_fulfillment_prior = float(cfg.get("global_fulfillment_prior", 0.89))
        self._global_breakfast_score = float(cfg.get("global_breakfast_score", 0.50))
        self._global_refund_score = float(cfg.get("global_refund_score", 0.65))
        self._lookback_days = max(1, int(cfg.get("lookback_days", 90)))

    def filter_point_in_time_events(
        self,
        events: Sequence[HistoricalStayEvent],
        as_of_timestamp: datetime,
    ) -> tuple[list[HistoricalStayEvent], int, int, datetime]:
        """Keep strictly historical observations where window_start <= event_ts < as_of_ts."""
        cutoff = _ensure_aware(as_of_timestamp)
        window_start = cutoff - timedelta(days=self._lookback_days)
        eligible: list[HistoricalStayEvent] = []
        excluded_future = 0
        excluded_expired = 0

        for event in events:
            event_ts = _ensure_aware(event.event_timestamp)
            if event_ts >= cutoff:
                excluded_future += 1
                continue
            if event_ts < window_start:
                excluded_expired += 1
                continue
            eligible.append(event)
        return eligible, excluded_future, excluded_expired, window_start

    def _compute_smoothed_prior(
        self,
        cohort: Sequence[HistoricalStayEvent],
        base_fulfill: float,
        base_breakfast: float,
        base_refund: float,
    ) -> tuple[float, float, float]:
        sample_count = len(cohort)
        if sample_count == 0:
            return base_fulfill, base_breakfast, base_refund
        strength = self._smoothing_strength
        fulfilled_sum = sum(1.0 if item.fulfilled_cleanly else 0.0 for item in cohort)
        breakfast_sum = sum(item.breakfast_score for item in cohort)
        refund_sum = sum(item.refund_score for item in cohort)

        fulfill_rate = (fulfilled_sum + strength * base_fulfill) / (sample_count + strength)
        breakfast_rate = (breakfast_sum + strength * base_breakfast) / (sample_count + strength)
        refund_rate = (refund_sum + strength * base_refund) / (sample_count + strength)
        return fulfill_rate, breakfast_rate, refund_rate

    def _select_hierarchical_cohort(
        self,
        record: HotelFeatureRecord,
        eligible_events: Sequence[HistoricalStayEvent],
    ) -> tuple[str, list[HistoricalStayEvent]]:
        target_bucket = _star_bucket(record.property_star_rating)

        tier1 = [
            event
            for event in eligible_events
            if event.city_code == record.city_code
            and event.district_code == record.district_code
            and event.chain_group_code == record.chain_group_code
        ]
        if len(tier1) >= 2:
            return "district_chain_prior", tier1

        tier2 = [
            event
            for event in eligible_events
            if event.city_code == record.city_code
            and event.district_code == record.district_code
            and _star_bucket(event.property_star_rating) == target_bucket
        ]
        if len(tier2) >= 2:
            return "district_star_prior", tier2

        tier3 = [
            event
            for event in eligible_events
            if event.city_code == record.city_code
        ]
        if len(tier3) >= 1:
            return "city_historical_prior", tier3

        return "global_static_prior", []

    def resolve_feature_bundle(
        self,
        record: HotelFeatureRecord,
        encoded: EncodedHotelVector,
        historical_events: Sequence[HistoricalStayEvent],
        as_of_timestamp: datetime,
    ) -> ResolvedFeatureBundle:
        """Fill missing or cold-start features strictly from past-window observations."""
        cutoff = _ensure_aware(as_of_timestamp)
        eligible, excluded_future, excluded_expired, window_start = self.filter_point_in_time_events(
            historical_events,
            cutoff,
        )
        fallback_level, cohort = self._select_hierarchical_cohort(record, eligible)

        prior_fulfill, prior_breakfast, prior_refund = self._compute_smoothed_prior(
            cohort=cohort,
            base_fulfill=self._global_fulfillment_prior,
            base_breakfast=self._global_breakfast_score,
            base_refund=self._global_refund_score,
        )
        derived_logit = _rate_to_logit(prior_fulfill) * 0.85 + (prior_refund - 0.5) * 0.6

        needs_fulfillment_fallback = (
            record.historical_fulfillment_rate is None or record.is_newly_signed
        )
        needs_logit_fallback = record.base_compliance_logit is None or record.is_newly_signed
        used_fallback = needs_fulfillment_fallback or needs_logit_fallback

        if needs_fulfillment_fallback:
            effective_fulfillment = prior_fulfill
        else:
            effective_fulfillment = float(record.historical_fulfillment_rate)

        if needs_logit_fallback:
            effective_logit = derived_logit
        else:
            effective_logit = float(record.base_compliance_logit)

        if not used_fallback:
            reason = "complete_online_features_no_fallback"
            resolved_level = "online_direct"
        elif record.is_newly_signed:
            reason = f"newly_signed_property_imputed_via_{fallback_level}"
            resolved_level = fallback_level
        else:
            missing_parts = []
            if record.historical_fulfillment_rate is None:
                missing_parts.append("historical_fulfillment_rate")
            if record.base_compliance_logit is None:
                missing_parts.append("base_compliance_logit")
            reason = f"missing_{'+'.join(missing_parts)}_imputed_via_{fallback_level}"
            resolved_level = fallback_level

        trace = FallbackPriorTrace(
            used_fallback=used_fallback,
            fallback_level=resolved_level,
            as_of_timestamp=cutoff,
            window_start_timestamp=window_start,
            historical_sample_count=len(cohort),
            excluded_future_events_count=excluded_future,
            excluded_expired_events_count=excluded_expired,
            imputed_fulfillment_rate=prior_fulfill,
            imputed_compliance_logit=derived_logit,
            imputed_breakfast_prior=prior_breakfast,
            imputed_refund_prior=prior_refund,
            reason=reason,
        )
        return ResolvedFeatureBundle(
            record=record,
            encoded=encoded,
            effective_fulfillment_rate=effective_fulfillment,
            effective_compliance_logit=effective_logit,
            effective_breakfast_prior=prior_breakfast,
            effective_refund_prior=prior_refund,
            fallback_trace=trace,
        )

    def resolve_batch(
        self,
        records: Sequence[HotelFeatureRecord],
        encoded_vectors: Sequence[EncodedHotelVector],
        historical_events: Sequence[HistoricalStayEvent],
        as_of_timestamp: datetime,
    ) -> list[ResolvedFeatureBundle]:
        if len(records) != len(encoded_vectors):
            raise ValueError("records and encoded_vectors must have the same length")
        return [
            self.resolve_feature_bundle(record, vector, historical_events, as_of_timestamp)
            for record, vector in zip(records, encoded_vectors)
        ]
