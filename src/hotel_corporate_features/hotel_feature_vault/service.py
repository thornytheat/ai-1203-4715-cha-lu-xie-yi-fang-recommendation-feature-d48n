from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable

from .contracts import (
    HistoricalStayEvent,
    HotelFeatureRecord,
    SchemaEvolutionReport,
    VaultQueryFilter,
)

DEFAULT_V1_TO_V2_COLUMN_MAP: dict[str, str] = {
    "corp_price": "contract_rate_cny",
    "bfast_flag": "breakfast_tier",
    "cancel_rule": "refund_policy_code",
    "dist_km": "commute_distance_km",
    "star_lvl": "property_star_rating",
    "brand_grp": "chain_group_code",
    "biz_zone": "district_code",
    "invoice_ok": "vat_invoice_supported",
    "hist_fulfill": "historical_fulfillment_rate",
    "corp_score_raw": "base_compliance_logit",
}

STAR_TEXT_MAP: dict[str, float] = {
    "三星": 3.0,
    "三钻": 3.0,
    "准四": 3.5,
    "四星": 4.0,
    "四钻": 4.0,
    "准五": 4.5,
    "五星": 5.0,
    "五钻": 5.0,
}

REFUND_ALIAS_MAP: dict[str, str] = {
    "0": "non_refundable",
    "no_cancel": "non_refundable",
    "strict": "non_refundable",
    "non_refundable": "non_refundable",
    "1": "partial_before_18h",
    "partial": "partial_before_18h",
    "partial_before_18h": "partial_before_18h",
    "2": "free_before_18h",
    "free_18h": "free_before_18h",
    "free_before_18h": "free_before_18h",
    "3": "free_anytime",
    "flexible": "free_anytime",
    "free_anytime": "free_anytime",
}


def _parse_ts(raw_value: str | datetime | None) -> datetime:
    if raw_value is None:
        return datetime(2026, 1, 1, tzinfo=timezone.utc)
    if isinstance(raw_value, datetime):
        parsed = raw_value
    else:
        cleaned = str(raw_value).strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        parsed = datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _coerce_bool(value: Any, widened: list[str], field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    widened.append(f"{field_name}:{type(value).__name__}->bool")
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on", "supported", "ok"}:
        return True
    if text in {"0", "false", "no", "n", "off", "unsupported", ""}:
        return False
    raise ValueError(f"Cannot coerce {field_name}={value!r} to bool")


def _coerce_breakfast_tier(value: Any, widened: list[str]) -> str:
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"none", "single", "double", "executive"}:
            return lowered
        widened.append("breakfast_tier:str_alias->enum")
        if lowered in {"0", "false", "no", "无早"}:
            return "none"
        if lowered in {"1", "true", "yes", "单早"}:
            return "single"
        if lowered in {"2", "双早"}:
            return "double"
        if lowered in {"3", "行政早", "exec"}:
            return "executive"
        return "none"
    widened.append(f"breakfast_tier:{type(value).__name__}->enum")
    if isinstance(value, bool):
        return "single" if value else "none"
    if isinstance(value, (int, float)):
        count = int(value)
        if count <= 0:
            return "none"
        if count == 1:
            return "single"
        if count == 2:
            return "double"
        return "executive"
    return "none"


def _coerce_decimal_rate(value: Any, widened: list[str], field_name: str) -> Decimal:
    if isinstance(value, Decimal):
        return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if not isinstance(value, str):
        widened.append(f"{field_name}:{type(value).__name__}->Decimal")
    cleaned = str(value).strip().replace("CNY", "").replace("¥", "").replace(",", "").strip()
    try:
        return Decimal(cleaned).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid monetary rate for {field_name}: {value!r}") from exc


def _coerce_star_rating(value: Any, widened: list[str]) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, int):
            widened.append("property_star_rating:int->float")
        return float(value)
    text = str(value).strip()
    widened.append(f"property_star_rating:{type(value).__name__}->float")
    if text in STAR_TEXT_MAP:
        return STAR_TEXT_MAP[text]
    numeric_text = text.replace("星", "").replace("钻", "").strip()
    return float(numeric_text)


def _coerce_optional_float(value: Any, widened: list[str], field_name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, str) and value.strip() == "":
        return None
    if isinstance(value, float):
        return value
    widened.append(f"{field_name}:{type(value).__name__}->float")
    if isinstance(value, str) and value.strip().endswith("%"):
        return float(value.strip()[:-1]) / 100.0
    return float(value)


class HotelFeatureVaultService:
    """SQLite WAL multi-version hotel room feature store with schema evolution support."""

    def __init__(
        self,
        db_path: str | Path,
        column_map: dict[str, str] | None = None,
    ) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._column_map = dict(DEFAULT_V1_TO_V2_COLUMN_MAP)
        if column_map:
            self._column_map.update(column_map)
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS hotel_feature_snapshots (
                    hotel_id TEXT NOT NULL,
                    room_plan_id TEXT NOT NULL,
                    hotel_name TEXT NOT NULL,
                    city_code TEXT NOT NULL,
                    district_code TEXT NOT NULL,
                    chain_group_code TEXT NOT NULL,
                    property_star_rating REAL NOT NULL,
                    contract_rate_cny TEXT NOT NULL,
                    breakfast_tier TEXT NOT NULL,
                    breakfast_addon_cny TEXT NOT NULL,
                    refund_policy_code TEXT NOT NULL,
                    commute_distance_km REAL NOT NULL,
                    vat_invoice_supported INTEGER NOT NULL,
                    historical_fulfillment_rate REAL,
                    base_compliance_logit REAL,
                    historical_impression_position INTEGER NOT NULL,
                    feature_updated_at TEXT NOT NULL,
                    source_schema_version TEXT NOT NULL,
                    is_newly_signed INTEGER NOT NULL DEFAULT 0,
                    evolution_json TEXT NOT NULL,
                    PRIMARY KEY (hotel_id, room_plan_id)
                );
                CREATE INDEX IF NOT EXISTS idx_hotel_vault_city
                    ON hotel_feature_snapshots (city_code, district_code);

                CREATE TABLE IF NOT EXISTS historical_stay_events (
                    event_id TEXT PRIMARY KEY,
                    hotel_id TEXT NOT NULL,
                    city_code TEXT NOT NULL,
                    district_code TEXT NOT NULL,
                    chain_group_code TEXT NOT NULL,
                    property_star_rating REAL NOT NULL,
                    fulfilled_cleanly INTEGER NOT NULL,
                    breakfast_score REAL NOT NULL,
                    refund_score REAL NOT NULL,
                    exposure_position INTEGER NOT NULL,
                    event_timestamp TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_stay_events_ts
                    ON historical_stay_events (city_code, event_timestamp);
                """
            )

    def journal_mode(self) -> str:
        with self._connect() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"

    def normalize_raw_feature_payload(self, raw_payload: dict[str, Any]) -> HotelFeatureRecord:
        """Map v1/v2 payloads into canonical v2 HotelFeatureRecord with evolution metadata."""
        working = dict(raw_payload)
        renamed_columns: list[str] = []
        widened_fields: list[str] = []
        missing_optional: list[str] = []

        for old_col, new_col in self._column_map.items():
            if old_col in working and new_col not in working:
                working[new_col] = working.pop(old_col)
                renamed_columns.append(f"{old_col}->{new_col}")

        inferred_version = str(
            working.get("schema_version")
            or ("v1" if renamed_columns else "v2")
        ).strip()

        hotel_id = str(working["hotel_id"]).strip()
        room_plan_id = str(working.get("room_plan_id", f"{hotel_id}-CORP-STD")).strip()
        hotel_name = str(working.get("hotel_name", hotel_id)).strip()
        city_code = str(working.get("city_code", "SHA")).strip()
        district_code = str(working.get("district_code", "CBD")).strip()
        chain_group_code = str(working.get("chain_group_code", "independent")).strip().lower()

        property_star_rating = _coerce_star_rating(working.get("property_star_rating", 4.0), widened_fields)
        contract_rate_cny = _coerce_decimal_rate(
            working["contract_rate_cny"],
            widened_fields,
            "contract_rate_cny",
        )
        breakfast_tier = _coerce_breakfast_tier(working.get("breakfast_tier", "none"), widened_fields)
        breakfast_addon_cny = _coerce_decimal_rate(
            working.get("breakfast_addon_cny", "0.00"),
            widened_fields,
            "breakfast_addon_cny",
        )

        raw_refund = working.get("refund_policy_code", "partial_before_18h")
        refund_key = str(raw_refund).strip().lower()
        if refund_key not in {"non_refundable", "partial_before_18h", "free_before_18h", "free_anytime"}:
            widened_fields.append(f"refund_policy_code:{raw_refund!r}->enum")
        refund_policy_code = REFUND_ALIAS_MAP.get(refund_key, "partial_before_18h")

        raw_dist = working.get("commute_distance_km", 3.5)
        if not isinstance(raw_dist, float):
            widened_fields.append(f"commute_distance_km:{type(raw_dist).__name__}->float")
        commute_distance_km = float(raw_dist)

        vat_invoice_supported = _coerce_bool(
            working.get("vat_invoice_supported", True),
            widened_fields,
            "vat_invoice_supported",
        )

        historical_fulfillment_rate = _coerce_optional_float(
            working.get("historical_fulfillment_rate"),
            widened_fields,
            "historical_fulfillment_rate",
        )
        if historical_fulfillment_rate is None:
            missing_optional.append("historical_fulfillment_rate")

        base_compliance_logit = _coerce_optional_float(
            working.get("base_compliance_logit"),
            widened_fields,
            "base_compliance_logit",
        )
        if base_compliance_logit is None:
            missing_optional.append("base_compliance_logit")

        raw_pos = working.get("historical_impression_position", 5)
        if not isinstance(raw_pos, int) or isinstance(raw_pos, bool):
            widened_fields.append(f"historical_impression_position:{type(raw_pos).__name__}->int")
        impression_pos = max(1, int(raw_pos))

        is_newly_signed = _coerce_bool(
            working.get("is_newly_signed", historical_fulfillment_rate is None),
            widened_fields,
            "is_newly_signed",
        ) if "is_newly_signed" in working else (historical_fulfillment_rate is None)

        report = SchemaEvolutionReport(
            source_schema_version=inferred_version,
            target_schema_version="v2",
            renamed_columns=tuple(sorted(renamed_columns)),
            widened_fields=tuple(sorted(set(widened_fields))),
            missing_optional_fields=tuple(sorted(missing_optional)),
        )
        return HotelFeatureRecord(
            hotel_id=hotel_id,
            room_plan_id=room_plan_id,
            hotel_name=hotel_name,
            city_code=city_code,
            district_code=district_code,
            chain_group_code=chain_group_code,
            property_star_rating=property_star_rating,
            contract_rate_cny=contract_rate_cny,
            breakfast_tier=breakfast_tier,
            breakfast_addon_cny=breakfast_addon_cny,
            refund_policy_code=refund_policy_code,
            commute_distance_km=commute_distance_km,
            vat_invoice_supported=vat_invoice_supported,
            historical_fulfillment_rate=historical_fulfillment_rate,
            base_compliance_logit=base_compliance_logit,
            historical_impression_position=impression_pos,
            feature_updated_at=_parse_ts(working.get("feature_updated_at")),
            source_schema_version=inferred_version,
            is_newly_signed=is_newly_signed,
            evolution_report=report,
        )

    def upsert_hotel_features(self, raw_records: Iterable[dict[str, Any]]) -> list[HotelFeatureRecord]:
        """Normalize and persist a batch of v1/v2 hotel feature records into SQLite WAL."""
        normalized = [self.normalize_raw_feature_payload(item) for item in raw_records]
        with self._connect() as conn:
            for record in normalized:
                evo_payload = json.dumps(
                    record.evolution_report.to_dict() if record.evolution_report else {},
                    ensure_ascii=False,
                    sort_keys=True,
                )
                conn.execute(
                    """
                    INSERT INTO hotel_feature_snapshots (
                        hotel_id, room_plan_id, hotel_name, city_code, district_code,
                        chain_group_code, property_star_rating, contract_rate_cny,
                        breakfast_tier, breakfast_addon_cny, refund_policy_code,
                        commute_distance_km, vat_invoice_supported,
                        historical_fulfillment_rate, base_compliance_logit,
                        historical_impression_position, feature_updated_at,
                        source_schema_version, is_newly_signed, evolution_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(hotel_id, room_plan_id) DO UPDATE SET
                        hotel_name=excluded.hotel_name,
                        city_code=excluded.city_code,
                        district_code=excluded.district_code,
                        chain_group_code=excluded.chain_group_code,
                        property_star_rating=excluded.property_star_rating,
                        contract_rate_cny=excluded.contract_rate_cny,
                        breakfast_tier=excluded.breakfast_tier,
                        breakfast_addon_cny=excluded.breakfast_addon_cny,
                        refund_policy_code=excluded.refund_policy_code,
                        commute_distance_km=excluded.commute_distance_km,
                        vat_invoice_supported=excluded.vat_invoice_supported,
                        historical_fulfillment_rate=excluded.historical_fulfillment_rate,
                        base_compliance_logit=excluded.base_compliance_logit,
                        historical_impression_position=excluded.historical_impression_position,
                        feature_updated_at=excluded.feature_updated_at,
                        source_schema_version=excluded.source_schema_version,
                        is_newly_signed=excluded.is_newly_signed,
                        evolution_json=excluded.evolution_json
                    """,
                    (
                        record.hotel_id,
                        record.room_plan_id,
                        record.hotel_name,
                        record.city_code,
                        record.district_code,
                        record.chain_group_code,
                        record.property_star_rating,
                        str(record.contract_rate_cny),
                        record.breakfast_tier,
                        str(record.breakfast_addon_cny),
                        record.refund_policy_code,
                        record.commute_distance_km,
                        int(record.vat_invoice_supported),
                        record.historical_fulfillment_rate,
                        record.base_compliance_logit,
                        record.historical_impression_position,
                        record.feature_updated_at.isoformat(),
                        record.source_schema_version,
                        int(record.is_newly_signed),
                        evo_payload,
                    ),
                )
        return normalized

    def query_hotel_features(self, query_filter: VaultQueryFilter) -> list[HotelFeatureRecord]:
        """Read canonicalized v2 hotel feature records matching city/district filter."""
        clauses = ["city_code = ?"]
        params: list[Any] = [query_filter.city_code]
        if query_filter.district_code:
            clauses.append("district_code = ?")
            params.append(query_filter.district_code)
        if not query_filter.include_newly_signed:
            clauses.append("is_newly_signed = 0")
        params.append(query_filter.limit)
        sql = (
            "SELECT * FROM hotel_feature_snapshots WHERE "
            + " AND ".join(clauses)
            + " ORDER BY hotel_id ASC, room_plan_id ASC LIMIT ?"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_feature_record(row) for row in rows]

    def ingest_historical_events(self, raw_events: Iterable[dict[str, Any]]) -> list[HistoricalStayEvent]:
        """Persist historical corporate stay observations for point-in-time prior estimation."""
        parsed_events: list[HistoricalStayEvent] = []
        with self._connect() as conn:
            for raw in raw_events:
                event = HistoricalStayEvent(
                    event_id=str(raw["event_id"]).strip(),
                    hotel_id=str(raw["hotel_id"]).strip(),
                    city_code=str(raw["city_code"]).strip(),
                    district_code=str(raw.get("district_code", "CBD")).strip(),
                    chain_group_code=str(raw.get("chain_group_code", "independent")).strip().lower(),
                    property_star_rating=float(raw.get("property_star_rating", 4.0)),
                    fulfilled_cleanly=bool(raw.get("fulfilled_cleanly", True)),
                    breakfast_score=float(raw.get("breakfast_score", 0.5)),
                    refund_score=float(raw.get("refund_score", 0.6)),
                    exposure_position=max(1, int(raw.get("exposure_position", 1))),
                    event_timestamp=_parse_ts(raw["event_timestamp"]),
                )
                conn.execute(
                    """
                    INSERT INTO historical_stay_events (
                        event_id, hotel_id, city_code, district_code, chain_group_code,
                        property_star_rating, fulfilled_cleanly, breakfast_score,
                        refund_score, exposure_position, event_timestamp
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(event_id) DO UPDATE SET
                        fulfilled_cleanly=excluded.fulfilled_cleanly,
                        breakfast_score=excluded.breakfast_score,
                        refund_score=excluded.refund_score,
                        exposure_position=excluded.exposure_position,
                        event_timestamp=excluded.event_timestamp
                    """,
                    (
                        event.event_id,
                        event.hotel_id,
                        event.city_code,
                        event.district_code,
                        event.chain_group_code,
                        event.property_star_rating,
                        int(event.fulfilled_cleanly),
                        event.breakfast_score,
                        event.refund_score,
                        event.exposure_position,
                        event.event_timestamp.isoformat(),
                    ),
                )
                parsed_events.append(event)
        return parsed_events

    def load_historical_events(self, city_code: str | None = None) -> list[HistoricalStayEvent]:
        with self._connect() as conn:
            if city_code:
                rows = conn.execute(
                    "SELECT * FROM historical_stay_events WHERE city_code = ? ORDER BY event_timestamp ASC, event_id ASC",
                    (city_code,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM historical_stay_events ORDER BY event_timestamp ASC, event_id ASC"
                ).fetchall()
        return [
            HistoricalStayEvent(
                event_id=row["event_id"],
                hotel_id=row["hotel_id"],
                city_code=row["city_code"],
                district_code=row["district_code"],
                chain_group_code=row["chain_group_code"],
                property_star_rating=float(row["property_star_rating"]),
                fulfilled_cleanly=bool(row["fulfilled_cleanly"]),
                breakfast_score=float(row["breakfast_score"]),
                refund_score=float(row["refund_score"]),
                exposure_position=int(row["exposure_position"]),
                event_timestamp=_parse_ts(row["event_timestamp"]),
            )
            for row in rows
        ]

    def _row_to_feature_record(self, row: sqlite3.Row) -> HotelFeatureRecord:
        evo_raw = json.loads(row["evolution_json"]) if row["evolution_json"] else {}
        evo_report = SchemaEvolutionReport(
            source_schema_version=str(evo_raw.get("source_schema_version", row["source_schema_version"])),
            target_schema_version=str(evo_raw.get("target_schema_version", "v2")),
            renamed_columns=tuple(evo_raw.get("renamed_columns", [])),
            widened_fields=tuple(evo_raw.get("widened_fields", [])),
            missing_optional_fields=tuple(evo_raw.get("missing_optional_fields", [])),
        )
        return HotelFeatureRecord(
            hotel_id=row["hotel_id"],
            room_plan_id=row["room_plan_id"],
            hotel_name=row["hotel_name"],
            city_code=row["city_code"],
            district_code=row["district_code"],
            chain_group_code=row["chain_group_code"],
            property_star_rating=float(row["property_star_rating"]),
            contract_rate_cny=Decimal(row["contract_rate_cny"]),
            breakfast_tier=row["breakfast_tier"],
            breakfast_addon_cny=Decimal(row["breakfast_addon_cny"]),
            refund_policy_code=row["refund_policy_code"],
            commute_distance_km=float(row["commute_distance_km"]),
            vat_invoice_supported=bool(row["vat_invoice_supported"]),
            historical_fulfillment_rate=(
                None if row["historical_fulfillment_rate"] is None else float(row["historical_fulfillment_rate"])
            ),
            base_compliance_logit=(
                None if row["base_compliance_logit"] is None else float(row["base_compliance_logit"])
            ),
            historical_impression_position=int(row["historical_impression_position"]),
            feature_updated_at=_parse_ts(row["feature_updated_at"]),
            source_schema_version=row["source_schema_version"],
            is_newly_signed=bool(row["is_newly_signed"]),
            evolution_report=evo_report,
        )
