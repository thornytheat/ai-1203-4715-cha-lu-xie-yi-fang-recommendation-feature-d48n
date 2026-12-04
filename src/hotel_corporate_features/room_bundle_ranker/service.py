from __future__ import annotations

import math
from typing import Any, Sequence

from hotel_corporate_features.compliance_score_eval import ComplianceEvaluation
from hotel_corporate_features.travel_policy_codec import TravelBookingContext

from .contracts import (
    ChannelScoreBreakdown,
    RankedRoomRecommendation,
    RoomRankingResult,
)

BREAKFAST_UTILITY = {
    "none": 0.0,
    "single": 1.0,
    "double": 1.6,
    "executive": 2.2,
}

REFUND_UTILITY = {
    "non_refundable": 10.0,
    "partial_before_18h": 45.0,
    "free_before_18h": 85.0,
    "free_anytime": 100.0,
}

DEFAULT_CHANNEL_WEIGHTS: dict[str, float] = {
    "rate_competitiveness": 0.35,
    "breakfast_value": 0.20,
    "refund_flexibility": 0.25,
    "commute_convenience": 0.20,
}


class RoomBundleRankerService:
    """Scale-invariant percentile+RRF multi-channel fusion with IPS exposure debiasing."""

    def __init__(self, ranking_config: dict[str, Any] | None = None) -> None:
        cfg = ranking_config or {}
        self._rrf_k = max(1.0, float(cfg.get("rrf_k", 35.0)))
        raw_weights = cfg.get("channel_weights") or DEFAULT_CHANNEL_WEIGHTS
        total_w = sum(max(0.0, float(val)) for val in raw_weights.values())
        if total_w <= 0.0:
            self._weights = dict(DEFAULT_CHANNEL_WEIGHTS)
        else:
            self._weights = {key: max(0.0, float(val)) / total_w for key, val in raw_weights.items()}
        self._ips_decay = max(0.1, float(cfg.get("ips_position_decay", 0.72)))
        self._ips_clip_min = min(1.0, max(0.05, float(cfg.get("ips_clip_min", 0.15))))

    def extract_channel_scores(
        self,
        context: TravelBookingContext,
        evaluation: ComplianceEvaluation,
        channel_scale_multipliers: dict[str, float] | None = None,
    ) -> dict[str, float]:
        """Extract heterogeneous multi-channel scores across price, breakfast, refund, commute."""
        record = evaluation.bundle.record
        multipliers = channel_scale_multipliers or {}

        cap_val = float(context.max_nightly_cap)
        eff_rate = float(evaluation.nightly_effective_rate)
        rate_competitiveness = max(0.0, cap_val - eff_rate) + 12.0 * evaluation.calibrated_confidence

        base_breakfast = BREAKFAST_UTILITY.get(record.breakfast_tier, 0.0)
        if context.need_breakfast:
            breakfast_value = base_breakfast + 0.5 * evaluation.bundle.effective_breakfast_prior
        else:
            breakfast_value = 0.4 * base_breakfast + 0.5 * evaluation.bundle.effective_breakfast_prior

        refund_flexibility = (
            REFUND_UTILITY.get(record.refund_policy_code, 30.0)
            + 15.0 * evaluation.bundle.effective_refund_prior
        )
        commute_convenience = 1.0 / (1.0 + max(0.0, record.commute_distance_km))

        raw = {
            "rate_competitiveness": rate_competitiveness,
            "breakfast_value": breakfast_value,
            "refund_flexibility": refund_flexibility,
            "commute_convenience": commute_convenience,
        }
        return {
            channel: score * float(multipliers.get(channel, 1.0))
            for channel, score in raw.items()
        }

    def estimate_propensity(self, historical_position: int) -> float:
        """Estimate exposure propensity P(examined | position) with lower clipping."""
        pos = max(1, int(historical_position))
        raw_propensity = 1.0 / (float(pos) ** self._ips_decay)
        return max(self._ips_clip_min, min(1.0, raw_propensity))

    @staticmethod
    def _compute_channel_ranks_and_percentiles(
        channel_matrix: dict[str, list[float]],
    ) -> tuple[dict[str, list[int]], dict[str, list[float]]]:
        """Assign tie-aware descending ranks and [0, 1] percentiles invariant to positive scaling."""
        ranks_by_channel: dict[str, list[int]] = {}
        pcts_by_channel: dict[str, list[float]] = {}

        for channel, values in channel_matrix.items():
            count = len(values)
            indexed = sorted(enumerate(values), key=lambda pair: pair[1], reverse=True)
            ranks = [1] * count
            pcts = [1.0] * count
            cursor = 0
            while cursor < count:
                end = cursor
                base_val = indexed[cursor][1]
                while end + 1 < count and math.isclose(indexed[end + 1][1], base_val, rel_tol=1e-9, abs_tol=1e-12):
                    end += 1
                avg_rank = 1 + (cursor + end) // 2
                avg_pos = 0.5 * (cursor + end)
                pct = 1.0 if count == 1 else 1.0 - (avg_pos / (count - 1))
                for tie_idx in range(cursor, end + 1):
                    original_idx = indexed[tie_idx][0]
                    ranks[original_idx] = avg_rank
                    pcts[original_idx] = pct
                cursor = end + 1
            ranks_by_channel[channel] = ranks
            pcts_by_channel[channel] = pcts
        return ranks_by_channel, pcts_by_channel

    def rank_eligible_rooms(
        self,
        context: TravelBookingContext,
        evaluations: Sequence[ComplianceEvaluation],
        *,
        enable_ips_debias: bool = True,
        channel_scale_multipliers: dict[str, float] | None = None,
    ) -> RoomRankingResult:
        """Fuse heterogeneous room bundle scores via percentile+RRF and apply IPS debiasing."""
        eligible = [item for item in evaluations if item.is_eligible]
        excluded_count = len(evaluations) - len(eligible)
        if not eligible:
            return RoomRankingResult(
                request_id=context.request_id,
                ranking_status="empty_eligible_pool",
                rrf_k=self._rrf_k,
                ips_enabled=enable_ips_debias,
                ranked_rooms=(),
                excluded_count=excluded_count,
            )

        channel_names = sorted(self._weights.keys())
        raw_per_item = [
            self.extract_channel_scores(context, item, channel_scale_multipliers=channel_scale_multipliers)
            for item in eligible
        ]
        channel_matrix = {
            channel: [item_scores[channel] for item_scores in raw_per_item]
            for channel in channel_names
        }
        ranks_by_channel, pcts_by_channel = self._compute_channel_ranks_and_percentiles(channel_matrix)

        raw_ips_weights: list[float] = []
        propensities: list[float] = []
        for item in eligible:
            prop = self.estimate_propensity(item.bundle.record.historical_impression_position)
            propensities.append(prop)
            if enable_ips_debias:
                # Quality-gated inverse propensity weight boosts under-exposed high-fulfillment properties
                quality_gate = max(0.0, item.bundle.effective_fulfillment_rate - 0.78) * 3.0
                ips_gain = 1.0 + 0.22 * math.log1p((1.0 / prop) - 1.0) * min(1.0, quality_gate)
            else:
                ips_gain = 1.0
            raw_ips_weights.append(ips_gain)

        mean_ips = sum(raw_ips_weights) / len(raw_ips_weights)
        normalized_ips = [weight / mean_ips for weight in raw_ips_weights]

        scored_entries: list[tuple[float, str, str, ComplianceEvaluation, ChannelScoreBreakdown]] = []
        for idx, item in enumerate(eligible):
            item_raw = raw_per_item[idx]
            item_pcts = {channel: pcts_by_channel[channel][idx] for channel in channel_names}
            item_ranks = {channel: ranks_by_channel[channel][idx] for channel in channel_names}

            rrf_score = sum(
                self._weights[channel] * (1.0 / (self._rrf_k + item_ranks[channel]))
                for channel in channel_names
            )
            rrf_max = 1.0 / (self._rrf_k + 1.0)
            rrf_normalized = rrf_score / rrf_max
            quantile_score = sum(
                self._weights[channel] * item_pcts[channel]
                for channel in channel_names
            )
            fused_base = 0.55 * quantile_score + 0.30 * rrf_normalized + 0.15 * item.calibrated_confidence
            debiased_final = fused_base * normalized_ips[idx]

            breakdown = ChannelScoreBreakdown(
                raw_scores=item_raw,
                percentile_scores=item_pcts,
                channel_ranks=item_ranks,
                rrf_score=rrf_score,
                calibrated_quantile_score=quantile_score,
                propensity_estimate=propensities[idx],
                ips_weight=normalized_ips[idx],
                debiased_final_score=debiased_final,
            )
            scored_entries.append((debiased_final, item.hotel_id, item.room_plan_id, item, breakdown))

        scored_entries.sort(key=lambda entry: (-round(entry[0], 10), entry[1], entry[2]))

        ranked_rooms: list[RankedRoomRecommendation] = []
        for rank_pos, (_, _, _, item, breakdown) in enumerate(scored_entries, start=1):
            record = item.bundle.record
            ranked_rooms.append(
                RankedRoomRecommendation(
                    rank=rank_pos,
                    hotel_id=item.hotel_id,
                    room_plan_id=item.room_plan_id,
                    hotel_name=item.hotel_name,
                    nightly_effective_rate=item.nightly_effective_rate,
                    stay_grand_total=item.stay_grand_total,
                    breakfast_tier=record.breakfast_tier,
                    refund_policy_code=record.refund_policy_code,
                    commute_distance_km=record.commute_distance_km,
                    calibrated_confidence=item.calibrated_confidence,
                    historical_impression_position=record.historical_impression_position,
                    used_fallback=item.bundle.fallback_trace.used_fallback,
                    fallback_level=item.bundle.fallback_trace.fallback_level,
                    source_schema_version=record.source_schema_version,
                    score_breakdown=breakdown,
                )
            )

        return RoomRankingResult(
            request_id=context.request_id,
            ranking_status="ok",
            rrf_k=self._rrf_k,
            ips_enabled=enable_ips_debias,
            ranked_rooms=tuple(ranked_rooms),
            excluded_count=excluded_count,
        )
