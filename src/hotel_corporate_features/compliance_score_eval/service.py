from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import math
from typing import Any, Sequence

from hotel_corporate_features.cold_property_fallback import ResolvedFeatureBundle
from hotel_corporate_features.travel_policy_codec import TravelBookingContext

from .contracts import (
    ComplianceEvaluation,
    ComplianceEvaluationBatch,
    OfflineMetricReport,
)

FREE_CANCEL_CODES = frozenset({"free_before_18h", "free_anytime"})


def _sigmoid(logit: float) -> float:
    if logit >= 0.0:
        exp_neg = math.exp(-min(logit, 60.0))
        return 1.0 / (1.0 + exp_neg)
    exp_pos = math.exp(max(logit, -60.0))
    return exp_pos / (1.0 + exp_pos)


def _quantize_cny(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class ComplianceScoreEvalService:
    """Evaluates policy compliance with temperature scaling, OOD rejection, and safe metrics."""

    def __init__(self, calibration_config: dict[str, Any] | None = None) -> None:
        cfg = calibration_config or {}
        self._temperature = max(0.25, float(cfg.get("temperature", 1.65)))
        self._ood_mahalanobis_threshold = float(cfg.get("ood_mahalanobis_threshold", 3.8))
        self._ood_energy_threshold = float(cfg.get("ood_energy_threshold", 2.4))
        self._min_confidence = float(cfg.get("min_confidence_to_pass", 0.55))

    @property
    def temperature(self) -> float:
        return self._temperature

    def calibrate_logit(self, raw_logit: float, temperature: float | None = None) -> float:
        temp = self._temperature if temperature is None else max(0.05, float(temperature))
        return _sigmoid(raw_logit / temp)

    def fit_temperature(
        self,
        validation_logits: Sequence[float],
        validation_labels: Sequence[int],
    ) -> float:
        """Fit scalar temperature on validation logits via grid search minimizing binary NLL."""
        if len(validation_logits) != len(validation_labels) or not validation_logits:
            return self._temperature
        best_temp = self._temperature
        best_nll = float("inf")
        for step in range(5, 51):
            candidate_temp = step * 0.1
            nll = 0.0
            for logit, label in zip(validation_logits, validation_labels):
                prob = min(1.0 - 1e-9, max(1e-9, _sigmoid(logit / candidate_temp)))
                y_val = 1.0 if int(label) > 0 else 0.0
                nll -= y_val * math.log(prob) + (1.0 - y_val) * math.log(1.0 - prob)
            nll /= len(validation_logits)
            if nll < best_nll:
                best_nll = nll
                best_temp = candidate_temp
        self._temperature = round(best_temp, 4)
        return self._temperature

    @staticmethod
    def compute_ece(
        probabilities: Sequence[float],
        labels: Sequence[int],
        num_bins: int = 10,
    ) -> float | None:
        """Compute Expected Calibration Error across equal-width probability bins."""
        if not probabilities or len(probabilities) != len(labels):
            return None
        bins = max(2, int(num_bins))
        total = len(probabilities)
        ece_sum = 0.0
        for bin_idx in range(bins):
            lower = bin_idx / bins
            upper = (bin_idx + 1) / bins
            members = [
                (float(prob), 1.0 if int(lbl) > 0 else 0.0)
                for prob, lbl in zip(probabilities, labels)
                if (prob >= lower and (prob < upper or (bin_idx == bins - 1 and prob <= upper)))
            ]
            if not members:
                continue
            avg_conf = sum(p for p, _ in members) / len(members)
            avg_acc = sum(y for _, y in members) / len(members)
            ece_sum += (len(members) / total) * abs(avg_conf - avg_acc)
        return ece_sum

    def evaluate_offline_metrics(
        self,
        probabilities: Sequence[float],
        labels: Sequence[int],
        k: int = 5,
        decision_threshold: float = 0.5,
    ) -> OfflineMetricReport:
        """Compute PR-AUC, NDCG@k, Macro/Micro F1, and ECE without 0/0 crashes."""
        if len(probabilities) != len(labels):
            raise ValueError("probabilities and labels must have equal length")
        sample_count = len(probabilities)
        if sample_count == 0:
            return OfflineMetricReport(
                status="empty_input",
                sample_count=0,
                positive_count=0,
                negative_count=0,
                pr_auc=None,
                ndcg_at_k=None,
                macro_f1=None,
                micro_f1=None,
                ece=None,
                empty_positive_bucket=True,
            )

        binary_labels = [1 if int(lbl) > 0 else 0 for lbl in labels]
        positive_count = sum(binary_labels)
        negative_count = sample_count - positive_count
        ece_val = self.compute_ece(probabilities, binary_labels)

        preds = [1 if float(prob) >= decision_threshold else 0 for prob in probabilities]
        tp = sum(1 for p, y in zip(preds, binary_labels) if p == 1 and y == 1)
        fp = sum(1 for p, y in zip(preds, binary_labels) if p == 1 and y == 0)
        fn = sum(1 for p, y in zip(preds, binary_labels) if p == 0 and y == 1)
        tn = sum(1 for p, y in zip(preds, binary_labels) if p == 0 and y == 0)

        micro_denom = 2 * tp + fp + fn
        micro_f1 = (2.0 * tp / micro_denom) if micro_denom > 0 else 0.0

        pos_denom = 2 * tp + fp + fn
        neg_denom = 2 * tn + fp + fn
        pos_f1 = (2.0 * tp / pos_denom) if pos_denom > 0 else 0.0
        neg_f1 = (2.0 * tn / neg_denom) if neg_denom > 0 else 0.0
        macro_f1 = 0.5 * (pos_f1 + neg_f1)

        if positive_count == 0:
            return OfflineMetricReport(
                status="no_positive_samples",
                sample_count=sample_count,
                positive_count=0,
                negative_count=negative_count,
                pr_auc=None,
                ndcg_at_k=None,
                macro_f1=macro_f1,
                micro_f1=micro_f1,
                ece=ece_val,
                empty_positive_bucket=True,
            )

        order = sorted(range(sample_count), key=lambda idx: float(probabilities[idx]), reverse=True)
        cumulative_tp = 0
        pr_area = 0.0
        prev_recall = 0.0
        for rank_idx, sample_idx in enumerate(order, start=1):
            if binary_labels[sample_idx] == 1:
                cumulative_tp += 1
                recall = cumulative_tp / positive_count
                precision = cumulative_tp / rank_idx
                pr_area += precision * (recall - prev_recall)
                prev_recall = recall

        cutoff = min(max(1, k), sample_count)
        dcg = 0.0
        for pos_idx, sample_idx in enumerate(order[:cutoff], start=1):
            if binary_labels[sample_idx] == 1:
                dcg += 1.0 / math.log2(pos_idx + 1.0)
        ideal_hits = min(positive_count, cutoff)
        idcg = sum(1.0 / math.log2(pos_idx + 1.0) for pos_idx in range(1, ideal_hits + 1))
        ndcg_val = dcg / idcg if idcg > 0.0 else 0.0

        return OfflineMetricReport(
            status="ok",
            sample_count=sample_count,
            positive_count=positive_count,
            negative_count=negative_count,
            pr_auc=pr_area,
            ndcg_at_k=ndcg_val,
            macro_f1=macro_f1,
            micro_f1=micro_f1,
            ece=ece_val,
            empty_positive_bucket=False,
        )

    def evaluate_bundle(
        self,
        context: TravelBookingContext,
        bundle: ResolvedFeatureBundle,
    ) -> ComplianceEvaluation:
        """Evaluate one resolved hotel bundle for policy compliance, calibration, and OOD."""
        record = bundle.record
        encoded = bundle.encoded

        need_addon = context.need_breakfast and record.breakfast_tier == "none"
        effective_breakfast_fee = record.breakfast_addon_cny if need_addon else Decimal("0.00")
        nightly_base = _quantize_cny(record.contract_rate_cny + effective_breakfast_fee)
        stay_subtotal = _quantize_cny(nightly_base * Decimal(context.nights))
        stay_tax = _quantize_cny(stay_subtotal * context.tax_rate)
        stay_service = _quantize_cny(stay_subtotal * context.service_fee_rate)
        stay_grand_total = _quantize_cny(stay_subtotal + stay_tax + stay_service)
        nightly_effective = _quantize_cny(stay_grand_total / Decimal(context.nights))
        over_cap = _quantize_cny(max(Decimal("0.00"), nightly_effective - context.max_nightly_cap))
        within_cap = nightly_effective <= context.max_nightly_cap

        violations: list[str] = []
        if not within_cap:
            violations.append(f"nightly_rate_exceeds_cap:{nightly_effective}>{context.max_nightly_cap}")
        if context.require_vat_invoice and not record.vat_invoice_supported:
            violations.append("vat_invoice_unsupported")
        if context.require_free_cancel and record.refund_policy_code not in FREE_CANCEL_CODES:
            violations.append(f"refund_policy_too_strict:{record.refund_policy_code}")
        if Decimal(str(round(record.commute_distance_km, 2))) > context.max_commute_km:
            violations.append(
                f"commute_exceeds_limit:{record.commute_distance_km:.2f}>{context.max_commute_km}"
            )

        fulfill_z = (
            encoded.fulfillment_zscore
            if encoded.fulfillment_zscore is not None
            else (bundle.effective_fulfillment_rate - 0.91) / 0.06
        )
        mahalanobis = math.sqrt(
            encoded.rate_zscore ** 2 + encoded.commute_zscore ** 2 + fulfill_z ** 2
        )
        ood_reasons: list[str] = []
        if mahalanobis > self._ood_mahalanobis_threshold:
            ood_reasons.append(
                f"mahalanobis_distance:{mahalanobis:.2f}>{self._ood_mahalanobis_threshold:.2f}"
            )
        if encoded.out_of_range_flags:
            ood_reasons.extend(encoded.out_of_range_flags)
        if record.contract_rate_cny <= Decimal("0.00") or record.commute_distance_km < 0.0:
            ood_reasons.append("non_physical_negative_or_zero_feature")

        cap_float = max(1.0, float(context.max_nightly_cap))
        rate_headroom = (cap_float - float(nightly_effective)) / cap_float
        commute_limit = max(0.5, float(context.max_commute_km))
        commute_margin = (commute_limit - record.commute_distance_km) / commute_limit
        breakfast_bonus = 0.35 if (context.need_breakfast and record.breakfast_tier != "none") else 0.0
        refund_bonus = 0.40 if record.refund_policy_code in FREE_CANCEL_CODES else -0.25
        raw_logit = (
            bundle.effective_compliance_logit
            + 1.6 * rate_headroom
            + 0.75 * commute_margin
            + breakfast_bonus
            + refund_bonus
            - 0.9 * len(violations)
        )
        uncalibrated_prob = _sigmoid(raw_logit)
        calibrated_prob = self.calibrate_logit(raw_logit)

        # Energy-based OOD indicator combines high logit magnitude under distribution shift
        energy_score = abs(raw_logit) * 0.25 + mahalanobis * 0.55
        if energy_score > self._ood_energy_threshold and mahalanobis > (self._ood_mahalanobis_threshold * 0.75):
            ood_reasons.append(f"ood_energy_exceeded:{energy_score:.2f}>{self._ood_energy_threshold:.2f}")

        ood_rejected = bool(ood_reasons)
        if ood_rejected:
            calibrated_prob = min(calibrated_prob, 0.25)

        is_eligible = (
            not ood_rejected
            and not violations
            and calibrated_prob >= self._min_confidence
        )
        return ComplianceEvaluation(
            hotel_id=record.hotel_id,
            room_plan_id=record.room_plan_id,
            hotel_name=record.hotel_name,
            nightly_effective_rate=nightly_effective,
            stay_grand_total=stay_grand_total,
            over_cap_amount=over_cap,
            within_policy_cap=within_cap,
            policy_violations=tuple(violations),
            raw_logit=raw_logit,
            uncalibrated_probability=uncalibrated_prob,
            calibrated_confidence=calibrated_prob,
            calibration_temperature=self._temperature,
            mahalanobis_distance=mahalanobis,
            energy_score=energy_score,
            ood_rejected=ood_rejected,
            ood_reasons=tuple(sorted(set(ood_reasons))),
            is_eligible=is_eligible,
            bundle=bundle,
        )

    def evaluate_batch(
        self,
        context: TravelBookingContext,
        bundles: Sequence[ResolvedFeatureBundle],
    ) -> ComplianceEvaluationBatch:
        """Evaluate candidate room bundles with safe handling for empty or all-rejected pools."""
        if not bundles:
            return ComplianceEvaluationBatch(
                request_id=context.request_id,
                evaluation_status="empty_candidates",
                total_candidates=0,
                eligible_count=0,
                ood_rejected_count=0,
                policy_rejected_count=0,
                evaluations=(),
            )

        evaluations = tuple(self.evaluate_bundle(context, bundle) for bundle in bundles)
        eligible_count = sum(1 for item in evaluations if item.is_eligible)
        ood_count = sum(1 for item in evaluations if item.ood_rejected)
        policy_rejected_count = sum(
            1 for item in evaluations if (not item.ood_rejected and not item.is_eligible)
        )
        if eligible_count == 0:
            status = "no_compliant_candidates"
        else:
            status = "ok"

        return ComplianceEvaluationBatch(
            request_id=context.request_id,
            evaluation_status=status,
            total_candidates=len(evaluations),
            eligible_count=eligible_count,
            ood_rejected_count=ood_count,
            policy_rejected_count=policy_rejected_count,
            evaluations=evaluations,
        )
