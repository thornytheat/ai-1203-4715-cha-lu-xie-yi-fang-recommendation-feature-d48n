from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Sequence

from hotel_corporate_features.team_room_rebalance.contracts import (
    RoomInventoryExhaustedError,
    StaleTeamRoomPlanError,
    TeamPlanConfirmation,
    TeamRoomPlan,
    TeamRoomPlanAlreadyConfirmedError,
    TeamRoomPlanError,
    WithdrawalEvent,
)
from hotel_corporate_features.travel_policy_codec.service import parse_iso_timestamp

from .planner import TeamRoomRebalancePlanner


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class TeamRoomInventoryLedger:
    """SQLite WAL ledger for group room inventory, withdrawals, holds, and confirmations.

    Concurrency model: every mutating confirmation opens ``BEGIN IMMEDIATE`` so two
    meeting groups racing for the last physical room are serialized; the loser sees
    the decremented stock and fails deterministically. Idempotency keys plus the
    ``(confirmation_key)`` unique constraint make retries safe against double holds.
    """

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self.planner = TeamRoomRebalancePlanner()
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
                CREATE TABLE IF NOT EXISTS team_room_inventory (
                    hotel_id TEXT NOT NULL,
                    room_plan_id TEXT NOT NULL,
                    hotel_name TEXT NOT NULL,
                    contract_rate_cny TEXT NOT NULL,
                    breakfast_tier TEXT NOT NULL,
                    refund_policy_code TEXT NOT NULL,
                    commute_distance_km REAL NOT NULL,
                    vat_invoice_supported INTEGER NOT NULL,
                    available_count INTEGER NOT NULL,
                    inventory_version INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (hotel_id, room_plan_id)
                );

                CREATE TABLE IF NOT EXISTS team_room_withdrawals (
                    withdrawal_id TEXT PRIMARY KEY,
                    hotel_id TEXT NOT NULL,
                    room_plan_id TEXT NOT NULL,
                    withdrawn_count INTEGER NOT NULL,
                    effective_at TEXT NOT NULL,
                    effective_inventory_version INTEGER NOT NULL,
                    applied_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_withdrawals_plan
                    ON team_room_withdrawals (hotel_id, room_plan_id);

                CREATE TABLE IF NOT EXISTS team_room_holds (
                    hold_id TEXT PRIMARY KEY,
                    confirmation_key TEXT NOT NULL,
                    team_id TEXT NOT NULL,
                    plan_id TEXT NOT NULL,
                    hotel_id TEXT NOT NULL,
                    room_plan_id TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    assignment_kind TEXT NOT NULL,
                    held_existing INTEGER NOT NULL,
                    held_at TEXT NOT NULL,
                    UNIQUE (confirmation_key, member_id)
                );
                CREATE INDEX IF NOT EXISTS idx_holds_team ON team_room_holds (team_id);
                CREATE INDEX IF NOT EXISTS idx_holds_plan ON team_room_holds (plan_id);
                CREATE INDEX IF NOT EXISTS idx_holds_room
                    ON team_room_holds (hotel_id, room_plan_id);

                CREATE TABLE IF NOT EXISTS team_room_confirmations (
                    confirmation_key TEXT PRIMARY KEY,
                    confirmation_id TEXT NOT NULL UNIQUE,
                    plan_id TEXT NOT NULL,
                    team_id TEXT NOT NULL,
                    inventory_fingerprint TEXT NOT NULL,
                    confirmation_status TEXT NOT NULL,
                    held_at TEXT NOT NULL,
                    plan_json TEXT NOT NULL
                );
                """
            )

    def journal_mode(self) -> str:
        with self._connect() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"

    # ------------------------------------------------------------------ #
    # Inventory & withdrawal ingestion
    # ------------------------------------------------------------------ #
    def upsert_inventory(self, items: Sequence[Any]) -> None:
        """Upsert room inventory. Higher/equal incoming version wins; stale writes are ignored."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            for raw in items:
                hotel_id = str(raw["hotel_id"]).strip()
                room_plan_id = str(raw["room_plan_id"]).strip()
                incoming_version = int(raw.get("inventory_version", 1))
                existing = conn.execute(
                    "SELECT inventory_version FROM team_room_inventory WHERE hotel_id = ? AND room_plan_id = ?",
                    (hotel_id, room_plan_id),
                ).fetchone()
                if existing is not None and int(existing["inventory_version"]) > incoming_version:
                    # Out-of-order supplier snapshot must not roll back newer state.
                    continue
                conn.execute(
                    """
                    INSERT INTO team_room_inventory (
                        hotel_id, room_plan_id, hotel_name, contract_rate_cny,
                        breakfast_tier, refund_policy_code, commute_distance_km,
                        vat_invoice_supported, available_count, inventory_version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(hotel_id, room_plan_id) DO UPDATE SET
                        hotel_name=excluded.hotel_name,
                        contract_rate_cny=excluded.contract_rate_cny,
                        breakfast_tier=excluded.breakfast_tier,
                        refund_policy_code=excluded.refund_policy_code,
                        commute_distance_km=excluded.commute_distance_km,
                        vat_invoice_supported=excluded.vat_invoice_supported,
                        available_count=excluded.available_count,
                        inventory_version=excluded.inventory_version,
                        updated_at=excluded.updated_at
                    """,
                    (
                        hotel_id,
                        room_plan_id,
                        str(raw.get("hotel_name", hotel_id)),
                        str(raw["contract_rate_cny"]),
                        str(raw.get("breakfast_tier", "none")),
                        str(raw.get("refund_policy_code", "partial_before_18h")),
                        float(raw.get("commute_distance_km", 3.0)),
                        1 if raw.get("vat_invoice_supported", True) else 0,
                        max(0, int(raw["available_count"])),
                        incoming_version,
                        str(raw.get("updated_at", now_iso)),
                    ),
                )

    def record_withdrawal(self, raw: dict[str, Any]) -> WithdrawalEvent:
        """Persist a supplier withdrawal event idempotently and apply stock reduction once."""
        event = WithdrawalEvent(
            withdrawal_id=str(raw["withdrawal_id"]).strip(),
            hotel_id=str(raw["hotel_id"]).strip(),
            room_plan_id=str(raw["room_plan_id"]).strip(),
            withdrawn_count=max(0, int(raw["withdrawn_count"])),
            effective_at=parse_iso_timestamp(raw["effective_at"]),
            effective_inventory_version=int(raw.get("effective_inventory_version", 1)),
        )
        applied_at = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                duplicate = conn.execute(
                    "SELECT withdrawal_id FROM team_room_withdrawals WHERE withdrawal_id = ?",
                    (event.withdrawal_id,),
                ).fetchone()
                if duplicate is None:
                    conn.execute(
                        """
                        INSERT INTO team_room_withdrawals (
                            withdrawal_id, hotel_id, room_plan_id, withdrawn_count,
                            effective_at, effective_inventory_version, applied_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            event.withdrawal_id,
                            event.hotel_id,
                            event.room_plan_id,
                            event.withdrawn_count,
                            event.effective_at.isoformat(),
                            event.effective_inventory_version,
                            applied_at,
                        ),
                    )
                    # Reduce current stock, never below zero; bump version to invalidate plans.
                    conn.execute(
                        """
                        UPDATE team_room_inventory
                        SET available_count = MAX(0, available_count - ?),
                            inventory_version = MAX(inventory_version, ?)
                        WHERE hotel_id = ? AND room_plan_id = ?
                        """,
                        (
                            event.withdrawn_count,
                            event.effective_inventory_version,
                            event.hotel_id,
                            event.room_plan_id,
                        ),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return event

    def load_effective_withdrawals(self, as_of: datetime) -> list[WithdrawalEvent]:
        """Withdrawal events whose effective time has already passed at ``as_of``."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM team_room_withdrawals ORDER BY effective_at ASC, withdrawal_id ASC"
            ).fetchall()
        events = [
            WithdrawalEvent(
                withdrawal_id=row["withdrawal_id"],
                hotel_id=row["hotel_id"],
                room_plan_id=row["room_plan_id"],
                withdrawn_count=int(row["withdrawn_count"]),
                effective_at=parse_iso_timestamp(row["effective_at"]),
                effective_inventory_version=int(row["effective_inventory_version"]),
            )
            for row in rows
        ]
        return [event for event in events if event.effective_at <= as_of]

    def load_inventory(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM team_room_inventory ORDER BY hotel_id ASC, room_plan_id ASC"
            ).fetchall()
        return [
            {
                "hotel_id": row["hotel_id"],
                "room_plan_id": row["room_plan_id"],
                "hotel_name": row["hotel_name"],
                "contract_rate_cny": row["contract_rate_cny"],
                "breakfast_tier": row["breakfast_tier"],
                "refund_policy_code": row["refund_policy_code"],
                "commute_distance_km": float(row["commute_distance_km"]),
                "vat_invoice_supported": bool(row["vat_invoice_supported"]),
                "available_count": int(row["available_count"]),
                "inventory_version": int(row["inventory_version"]),
            }
            for row in rows
        ]

    # ------------------------------------------------------------------ #
    # Confirmation with stale-plan guard, race serialization, idempotency
    # ------------------------------------------------------------------ #
    def confirm_plan(
        self,
        plan: TeamRoomPlan,
        idempotency_key: str,
    ) -> TeamPlanConfirmation:
        """Atomically hold the rooms required by ``plan`` against current live inventory.

        Guarantees:
          * a plan whose fingerprint no longer matches live inventory (late withdrawal /
            version bump) is rejected as stale — withdrawn rooms can never be confirmed;
          * BEGIN IMMEDIATE serializes concurrent groups so the last room goes to one group;
          * the same idempotency key replays the original confirmation without double holds.
        """
        key = str(idempotency_key).strip()
        if not key:
            raise ValueError("idempotency_key is required")
        held_at = datetime.now(timezone.utc).isoformat()

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                # 1) Idempotent replay: identical key returns the original confirmation.
                prior = conn.execute(
                    "SELECT * FROM team_room_confirmations WHERE confirmation_key = ?",
                    (key,),
                ).fetchone()
                if prior is not None:
                    if prior["plan_id"] != plan.plan_id:
                        conn.rollback()
                        raise TeamRoomPlanAlreadyConfirmedError(
                            f"Idempotency key {key!r} already bound to plan {prior['plan_id']}"
                        )
                    held_rows = conn.execute(
                        "SELECT * FROM team_room_holds WHERE confirmation_key = ? ORDER BY member_id ASC",
                        (key,),
                    ).fetchall()
                    conn.commit()
                    return self._confirmation_from_rows(prior, held_rows, "already_confirmed_replayed")

                # 2) Reject unfulfillable plans outright.
                if plan.plan_status != "ready":
                    conn.rollback()
                    raise TeamRoomPlanError(
                        f"Plan {plan.plan_id} is {plan.plan_status} and cannot be confirmed"
                    )

                # 3) Stale-plan guard: every plan room must still exist at the same version
                #    and the global fingerprint must still match live inventory + withdrawals.
                live_rows = conn.execute(
                    "SELECT * FROM team_room_inventory"
                ).fetchall()
                live_by_key = {
                    (row["hotel_id"], row["room_plan_id"]): row for row in live_rows
                }
                withdrawal_rows = conn.execute(
                    "SELECT withdrawal_id FROM team_room_withdrawals"
                ).fetchall()
                live_withdrawal_ids = sorted(row["withdrawal_id"] for row in withdrawal_rows)
                for blocked_id in plan.blocked_withdrawal_ids:
                    if blocked_id not in set(live_withdrawal_ids):
                        conn.rollback()
                        raise StaleTeamRoomPlanError(
                            f"Plan references unknown withdrawal {blocked_id}; rebuild required"
                        )
                live_fingerprint = self._fingerprint_from_rows(live_rows, live_withdrawal_ids)
                if live_fingerprint != plan.inventory_fingerprint:
                    conn.rollback()
                    raise StaleTeamRoomPlanError(
                        "Inventory changed after plan generation (supplier withdrawal/version bump); "
                        "the stale room list cannot be confirmed — please rebuild the plan"
                    )

                # 4) Verify per-room stock against *other* teams' already-held rooms.
                held_counts: dict[tuple[str, str], int] = {}
                existing_counts: dict[tuple[str, str], int] = {}
                for assignment in plan.assignments:
                    room_key = (assignment.hotel_id, assignment.room_plan_id)
                    if assignment.held_existing:
                        existing_counts[room_key] = existing_counts.get(room_key, 0) + 1
                    else:
                        held_counts[room_key] = held_counts.get(room_key, 0) + 1

                other_hold_rows = conn.execute(
                    "SELECT hotel_id, room_plan_id, COUNT(*) AS hold_count "
                    "FROM team_room_holds WHERE held_existing = 0 GROUP BY hotel_id, room_plan_id"
                ).fetchall()
                other_holds = {
                    (row["hotel_id"], row["room_plan_id"]): int(row["hold_count"])
                    for row in other_hold_rows
                }

                for room_key, need in held_counts.items():
                    live = live_by_key.get(room_key)
                    if live is None:
                        conn.rollback()
                        raise StaleTeamRoomPlanError(
                            f"Room plan {room_key} no longer exists; rebuild required"
                        )
                    available = int(live["available_count"])
                    occupied_by_others = other_holds.get(room_key, 0)
                    retained_existing = existing_counts.get(room_key, 0)
                    free_units = available - occupied_by_others - retained_existing
                    if free_units < need:
                        conn.rollback()
                        raise RoomInventoryExhaustedError(
                            f"Only {max(0, free_units)} free unit(s) remain for {room_key}, "
                            f"but plan requires {need}"
                        )

                # 5) Persist holds + confirmation atomically (all-or-nothing).
                confirmation_id = "CONF-" + _sha256_text(f"{key}:{plan.plan_id}:{held_at}")[:16]
                for assignment in plan.assignments:
                    hold_id = "HOLD-" + _sha256_text(
                        f"{key}:{assignment.member_id}:{assignment.hotel_id}:{assignment.room_plan_id}"
                    )[:16]
                    conn.execute(
                        """
                        INSERT INTO team_room_holds (
                            hold_id, confirmation_key, team_id, plan_id, hotel_id,
                            room_plan_id, member_id, assignment_kind, held_existing, held_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            hold_id,
                            key,
                            plan.team_id,
                            plan.plan_id,
                            assignment.hotel_id,
                            assignment.room_plan_id,
                            assignment.member_id,
                            assignment.assignment_kind,
                            1 if assignment.held_existing else 0,
                            held_at,
                        ),
                    )
                conn.execute(
                    """
                    INSERT INTO team_room_confirmations (
                        confirmation_key, confirmation_id, plan_id, team_id,
                        inventory_fingerprint, confirmation_status, held_at, plan_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        key,
                        confirmation_id,
                        plan.plan_id,
                        plan.team_id,
                        plan.inventory_fingerprint,
                        "confirmed",
                        held_at,
                        _canonical_json(plan.to_dict()),
                    ),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        held_rows = self._connect().execute(
            "SELECT * FROM team_room_holds WHERE confirmation_key = ? ORDER BY member_id ASC",
            (key,),
        ).fetchall()
        confirmation_row = self._connect().execute(
            "SELECT * FROM team_room_confirmations WHERE confirmation_key = ?",
            (key,),
        ).fetchone()
        return self._confirmation_from_rows(confirmation_row, held_rows, "confirmed")

    # ------------------------------------------------------------------ #
    # Read helpers
    # ------------------------------------------------------------------ #
    def list_confirmations(self, *, team_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if team_id:
                rows = conn.execute(
                    "SELECT * FROM team_room_confirmations WHERE team_id = ? ORDER BY held_at DESC",
                    (team_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM team_room_confirmations ORDER BY held_at DESC"
                ).fetchall()
        return [
            {
                "confirmation_key": row["confirmation_key"],
                "confirmation_id": row["confirmation_id"],
                "plan_id": row["plan_id"],
                "team_id": row["team_id"],
                "inventory_fingerprint": row["inventory_fingerprint"],
                "confirmation_status": row["confirmation_status"],
                "held_at": row["held_at"],
            }
            for row in rows
        ]

    def list_holds(self, *, team_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if team_id:
                rows = conn.execute(
                    "SELECT * FROM team_room_holds WHERE team_id = ? ORDER BY member_id ASC",
                    (team_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM team_room_holds ORDER BY team_id ASC, member_id ASC"
                ).fetchall()
        return [
            {
                "hold_id": row["hold_id"],
                "confirmation_key": row["confirmation_key"],
                "team_id": row["team_id"],
                "plan_id": row["plan_id"],
                "hotel_id": row["hotel_id"],
                "room_plan_id": row["room_plan_id"],
                "member_id": row["member_id"],
                "assignment_kind": row["assignment_kind"],
                "held_existing": bool(row["held_existing"]),
                "held_at": row["held_at"],
            }
            for row in rows
        ]

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def _fingerprint_from_rows(live_rows: Sequence[sqlite3.Row], withdrawal_ids: list[str]) -> str:
        version_map = {
            f"{row['hotel_id']}|{row['room_plan_id']}": int(row["inventory_version"])
            for row in live_rows
        }
        stock_map = {
            f"{row['hotel_id']}|{row['room_plan_id']}": int(row["available_count"])
            for row in live_rows
        }
        canonical = _canonical_json(
            {
                "inventory_versions": dict(sorted(version_map.items())),
                "inventory_stock": dict(sorted(stock_map.items())),
                "effective_withdrawals": sorted(withdrawal_ids),
            }
        )
        return _sha256_text(canonical)

    @staticmethod
    def _confirmation_from_rows(
        confirmation_row: sqlite3.Row,
        held_rows: Sequence[sqlite3.Row],
        status: str,
    ) -> TeamPlanConfirmation:
        return TeamPlanConfirmation(
            confirmation_id=confirmation_row["confirmation_id"],
            plan_id=confirmation_row["plan_id"],
            team_id=confirmation_row["team_id"],
            idempotency_key=confirmation_row["confirmation_key"],
            confirmation_status=status,
            held_rooms=tuple(
                {
                    "hotel_id": row["hotel_id"],
                    "room_plan_id": row["room_plan_id"],
                    "member_id": row["member_id"],
                    "assignment_kind": row["assignment_kind"],
                    "held_existing": bool(row["held_existing"]),
                }
                for row in held_rows
            ),
            inventory_fingerprint=confirmation_row["inventory_fingerprint"],
            held_at=confirmation_row["held_at"],
        )
