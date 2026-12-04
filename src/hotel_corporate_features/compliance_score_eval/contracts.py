from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from hotel_corporate_features.cold_property_fallback import ResolvedFeatureBundle


@dataclass(frozen=True)
class ComplianceEvaluation:
    """Calibrated compliance and OOD evaluation result for a single hotel room plan."""

    hotel_id: str
    room_plan_id: str
    hotel_name: str
    nightly_effective_rate: Decimal
    stay_grand_total: Decimal
    over_cap_amount: Decimal
    within_policy_cap: bool
    policy_violations: tuple[str, ...]
    raw_logit: float
    uncalibrated_probability: float
    calibrated_confidence: float
    calibration_temperature: float
    mahalanobis_distance: float
    energy_score: float
    ood_rejected: bool
    ood_reasons: tuple[str, ...]
    is_eligible: bool
    bundle: ResolvedFeatureBundle

    def to_dict(self) -> dict[str, Any]:
        return {
            "hotel_id": self.hotel_id,
            "room_plan_id": self.room_plan_id,
            "hotel_name": self.hotel_name,
            "nightly_effective_rate": str(self.nightly_effective_rate),
            "stay_grand_total": str(self.stay_grand_total),
            "over_cap_amount": str(self.over_cap_amount),
            "within_policy_cap": self.within_policy_cap,
            "policy_violations": list(self.policy_violations),
            "raw_logit": round(self.raw_logit, 6),
            "uncalibrated_probability": round(self.uncalibrated_probability, 6),
            "calibrated_confidence": round(self.calibrated_confidence, 6),
            "calibration_temperature": round(self.calibration_temperature, 4),
            "mahalanobis_distance": round(self.mahalanobis_distance, 6),
            "energy_score": round(self.energy_score, 6),
            "ood_rejected": self.ood_rejected,
            "ood_reasons": list(self.ood_reasons),
            "is_eligible": self.is_eligible,
            "used_fallback": self.bundle.fallback_trace.used_fallback,
            "fallback_level": self.bundle.fallback_trace.fallback_level,
        }


@dataclass(frozen=True)
class ComplianceEvaluationBatch:
    """Batch compliance evaluation with explicit empty-pool and no-positive states."""

    request_id: str
    evaluation_status: str
    total_candidates: int
    eligible_count: int
    ood_rejected_count: int
    policy_rejected_count: int
    evaluations: tuple[ComplianceEvaluation, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "evaluation_status": self.evaluation_status,
            "total_candidates": self.total_candidates,
            "eligible_count": self.eligible_count,
            "ood_rejected_count": self.ood_rejected_count,
            "policy_rejected_count": self.policy_rejected_count,
            "evaluations": [item.to_dict() for item in self.evaluations],
        }


@dataclass(frozen=True)
class OfflineMetricReport:
    """Zero-division-safe offline quality metrics for imbalanced or empty-positive buckets."""

    status: str
    sample_count: int
    positive_count: int
    negative_count: int
    pr_auc: float | None
    ndcg_at_k: float | None
    macro_f1: float | None
    micro_f1: float | None
    ece: float | None
    empty_positive_bucket: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "sample_count": self.sample_count,
            "positive_count": self.positive_count,
            "negative_count": self.negative_count,
            "pr_auc": None if self.pr_auc is None else round(self.pr_auc, 6),
            "ndcg_at_k": None if self.ndcg_at_k is None else round(self.ndcg_at_k, 6),
            "macro_f1": None if self.macro_f1 is None else round(self.macro_f1, 6),
            "micro_f1": None if self.micro_f1 is None else round(self.micro_f1, 6),
            "ece": None if self.ece is None else round(self.ece, 6),
            "empty_positive_bucket": self.empty_positive_bucket,
        }
