from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from hotel_corporate_features.travel_policy_codec.service import parse_iso_timestamp, to_exact_decimal

from .contracts import (
    RoomInventoryItem,
    TeamMember,
    TeamPlanConfirmation,
    TeamRebalanceRequest,
    TeamRoomPlan,
    WithdrawalEvent,
)
from .ledger import TeamRoomInventoryLedger
from .planner import TeamRoomRebalancePlanner


def _parse_member(raw: dict[str, Any]) -> TeamMember:
    return TeamMember(
        member_id=str(raw["member_id"]).strip(),
        employee_grade=str(raw.get("employee_grade", "L2")).strip(),
        max_nightly_cap=to_exact_decimal(raw["max_nightly_cap"], "max_nightly_cap"),
        max_commute_km=to_exact_decimal(raw.get("max_commute_km", "8.00"), "max_commute_km"),
        require_free_cancel=bool(raw.get("require_free_cancel", False)),
        require_vat_invoice=bool(raw.get("require_vat_invoice", True)),
        existing_hotel_id=(
            str(raw["existing_hotel_id"]).strip() if raw.get("existing_hotel_id") else None
        ),
        existing_room_plan_id=(
            str(raw["existing_room_plan_id"]).strip() if raw.get("existing_room_plan_id") else None
        ),
    )


def _parse_inventory_item(raw: dict[str, Any]) -> RoomInventoryItem:
    return RoomInventoryItem(
        hotel_id=str(raw["hotel_id"]).strip(),
        room_plan_id=str(raw["room_plan_id"]).strip(),
        hotel_name=str(raw.get("hotel_name", raw["hotel_id"])).strip(),
        contract_rate_cny=to_exact_decimal(raw["contract_rate_cny"], "contract_rate_cny"),
        breakfast_tier=str(raw.get("breakfast_tier", "none")).strip(),
        refund_policy_code=str(raw.get("refund_policy_code", "partial_before_18h")).strip(),
        commute_distance_km=float(raw.get("commute_distance_km", 3.0)),
        vat_invoice_supported=bool(raw.get("vat_invoice_supported", True)),
        available_count=max(0, int(raw.get("available_count", 0))),
        inventory_version=max(1, int(raw.get("inventory_version", 1))),
    )


def _parse_withdrawal(raw: dict[str, Any]) -> WithdrawalEvent:
    return WithdrawalEvent(
        withdrawal_id=str(raw["withdrawal_id"]).strip(),
        hotel_id=str(raw["hotel_id"]).strip(),
        room_plan_id=str(raw["room_plan_id"]).strip(),
        withdrawn_count=max(0, int(raw["withdrawn_count"])),
        effective_at=parse_iso_timestamp(raw["effective_at"]),
        effective_inventory_version=max(1, int(raw.get("effective_inventory_version", 1))),
    )


class TeamRoomRebalanceService:
    """Application facade combining the deterministic planner with the WAL inventory ledger."""

    def __init__(self, db_path: str | Path) -> None:
        self.ledger = TeamRoomInventoryLedger(db_path)
        self.planner = TeamRoomRebalancePlanner()

    # ------------------------------------------------------------------ #
    # Ledger ingestion
    # ------------------------------------------------------------------ #
    def sync_inventory(self, raw_items: Sequence[dict[str, Any]]) -> None:
        self.ledger.upsert_inventory(raw_items)

    def apply_supplier_withdrawal(self, raw: dict[str, Any]) -> dict[str, Any]:
        event = self.ledger.record_withdrawal(raw)
        return event.to_dict()

    # ------------------------------------------------------------------ #
    # Planning
    # ------------------------------------------------------------------ #
    def build_request_from_payload(self, payload: dict[str, Any]) -> TeamRebalanceRequest:
        as_of = parse_iso_timestamp(payload["as_of_timestamp"])
        members = tuple(_parse_member(item) for item in payload.get("members", []))
        if not members:
            raise ValueError("Team rebalance payload must contain at least one member")
        member_ids = [member.member_id for member in members]
        if len(set(member_ids)) != len(member_ids):
            raise ValueError("Duplicate member_id in team payload")

        inline_inventory = payload.get("inventory")
        if inline_inventory is not None:
            inventory = tuple(_parse_inventory_item(item) for item in inline_inventory)
        else:
            inventory = tuple(
                _parse_inventory_item(item) for item in self.ledger.load_inventory()
            )
        if not inventory:
            raise ValueError("No room inventory available for planning")

        inline_withdrawals = payload.get("withdrawals")
        if inline_withdrawals is not None:
            all_withdrawals = [_parse_withdrawal(item) for item in inline_withdrawals]
        else:
            all_withdrawals = self.ledger.load_effective_withdrawals(as_of)
        effective_withdrawals = tuple(
            event for event in all_withdrawals if event.effective_at <= as_of
        )

        return TeamRebalanceRequest(
            team_id=str(payload["team_id"]).strip(),
            request_id=str(payload["request_id"]).strip(),
            as_of_timestamp=as_of,
            tax_rate=to_exact_decimal(payload.get("tax_rate", "0.06"), "tax_rate"),
            service_fee_rate=to_exact_decimal(
                payload.get("service_fee_rate", "0.025"), "service_fee_rate"
            ),
            members=members,
            inventory=inventory,
            effective_withdrawals=effective_withdrawals,
        )

    def plan_team_rooms(self, payload: dict[str, Any]) -> TeamRoomPlan:
        request = self.build_request_from_payload(payload)
        return self.planner.build_plan(request)

    def confirm_team_plan(
        self,
        plan: TeamRoomPlan,
        idempotency_key: str,
    ) -> TeamPlanConfirmation:
        return self.ledger.confirm_plan(plan, idempotency_key)
