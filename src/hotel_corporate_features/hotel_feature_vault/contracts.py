from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class SchemaEvolutionReport:
    """Tracks column renames and type widenings applied when normalizing a hotel record."""

    source_schema_version: str
    target_schema_version: str
    renamed_columns: tuple[str, ...] = field(default_factory=tuple)
    widened_fields: tuple[str, ...] = field(default_factory=tuple)
    missing_optional_fields: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_schema_version": self.source_schema_version,
            "target_schema_version": self.target_schema_version,
            "renamed_columns": list(self.renamed_columns),
            "widened_fields": list(self.widened_fields),
            "missing_optional_fields": list(self.missing_optional_fields),
        }


@dataclass(frozen=True)
class HotelFeatureRecord:
    """Canonical v2 hotel corporate room feature record stored in SQLite WAL vault."""

    hotel_id: str
    room_plan_id: str
    hotel_name: str
    city_code: str
    district_code: str
    chain_group_code: str
    property_star_rating: float
    contract_rate_cny: Decimal
    breakfast_tier: str
    breakfast_addon_cny: Decimal
    refund_policy_code: str
    commute_distance_km: float
    vat_invoice_supported: bool
    historical_fulfillment_rate: float | None
    base_compliance_logit: float | None
    historical_impression_position: int
    feature_updated_at: datetime
    source_schema_version: str
    is_newly_signed: bool = False
    evolution_report: SchemaEvolutionReport | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "hotel_id": self.hotel_id,
            "room_plan_id": self.room_plan_id,
            "hotel_name": self.hotel_name,
            "city_code": self.city_code,
            "district_code": self.district_code,
            "chain_group_code": self.chain_group_code,
            "property_star_rating": self.property_star_rating,
            "contract_rate_cny": str(self.contract_rate_cny),
            "breakfast_tier": self.breakfast_tier,
            "breakfast_addon_cny": str(self.breakfast_addon_cny),
            "refund_policy_code": self.refund_policy_code,
            "commute_distance_km": self.commute_distance_km,
            "vat_invoice_supported": self.vat_invoice_supported,
            "historical_fulfillment_rate": self.historical_fulfillment_rate,
            "base_compliance_logit": self.base_compliance_logit,
            "historical_impression_position": self.historical_impression_position,
            "feature_updated_at": self.feature_updated_at.isoformat(),
            "source_schema_version": self.source_schema_version,
            "is_newly_signed": self.is_newly_signed,
            "evolution_report": self.evolution_report.to_dict() if self.evolution_report else None,
        }


@dataclass(frozen=True)
class HistoricalStayEvent:
    """Historical corporate booking fulfillment observation with explicit event timestamp."""

    event_id: str
    hotel_id: str
    city_code: str
    district_code: str
    chain_group_code: str
    property_star_rating: float
    fulfilled_cleanly: bool
    breakfast_score: float
    refund_score: float
    exposure_position: int
    event_timestamp: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "hotel_id": self.hotel_id,
            "city_code": self.city_code,
            "district_code": self.district_code,
            "chain_group_code": self.chain_group_code,
            "property_star_rating": self.property_star_rating,
            "fulfilled_cleanly": self.fulfilled_cleanly,
            "breakfast_score": self.breakfast_score,
            "refund_score": self.refund_score,
            "exposure_position": self.exposure_position,
            "event_timestamp": self.event_timestamp.isoformat(),
        }


@dataclass(frozen=True)
class VaultQueryFilter:
    """Query filter for loading canonicalized hotel room features from SQLite vault."""

    city_code: str
    district_code: str | None = None
    include_newly_signed: bool = True
    limit: int = 200
