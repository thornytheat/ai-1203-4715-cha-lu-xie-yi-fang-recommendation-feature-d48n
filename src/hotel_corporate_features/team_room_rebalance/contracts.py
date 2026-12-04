from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any


# ---------------------------------------------------------------------------
# Domain errors
# ---------------------------------------------------------------------------
class TeamRoomPlanError(ValueError):
    """Base error for team room rebalance planning and confirmation flows."""


class StaleTeamRoomPlanError(TeamRoomPlanError):
    """Raised when a plan is confirmed against newer inventory / withdrawal state."""


class RoomInventoryExhaustedError(TeamRoomPlanError):
    """Raised when concurrent confirmations leave insufficient inventory for a plan."""


class TeamRoomPlanAlreadyConfirmedError(TeamRoomPlanError):
    """Raised when a second, non-idempotent confirmation targets an already-held plan."""


# ---------------------------------------------------------------------------
# Input contracts
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class TeamMember:
    """One attendee in a meeting group, bound to their own travel-policy limits."""

    member_id: str
    employee_grade: str
    max_nightly_cap: Decimal
    max_commute_km: Decimal
    require_free_cancel: bool
    require_vat_invoice: bool
    existing_hotel_id: str | None = None
    existing_room_plan_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "member_id": self.member_id,
            "employee_grade": self.employee_grade,
            "max_nightly_cap": str(self.max_nightly_cap),
            "max_commute_km": str(self.max_commute_km),
            "require_free_cancel": self.require_free_cancel,
            "require_vat_invoice": self.require_vat_invoice,
            "existing_hotel_id": self.existing_hotel_id,
            "existing_room_plan_id": self.existing_room_plan_id,
        }


@dataclass(frozen=True)
class RoomInventoryItem:
    """A bookable room plan with its currently remaining allocatable inventory."""

    hotel_id: str
    room_plan_id: str
    hotel_name: str
    contract_rate_cny: Decimal
    breakfast_tier: str
    refund_policy_code: str
    commute_distance_km: float
    vat_invoice_supported: bool
    available_count: int
    inventory_version: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "hotel_id": self.hotel_id,
            "room_plan_id": self.room_plan_id,
            "hotel_name": self.hotel_name,
            "contract_rate_cny": str(self.contract_rate_cny),
            "breakfast_tier": self.breakfast_tier,
            "refund_policy_code": self.refund_policy_code,
            "commute_distance_km": self.commute_distance_km,
            "vat_invoice_supported": self.vat_invoice_supported,
            "available_count": self.available_count,
            "inventory_version": self.inventory_version,
        }


@dataclass(frozen=True)
class WithdrawalEvent:
    """Supplier withdrawal record; only events whose effective time has passed apply."""

    withdrawal_id: str
    hotel_id: str
    room_plan_id: str
    withdrawn_count: int
    effective_at: datetime
    effective_inventory_version: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "withdrawal_id": self.withdrawal_id,
            "hotel_id": self.hotel_id,
            "room_plan_id": self.room_plan_id,
            "withdrawn_count": self.withdrawn_count,
            "effective_at": self.effective_at.isoformat(),
            "effective_inventory_version": self.effective_inventory_version,
        }


@dataclass(frozen=True)
class TeamRebalanceRequest:
    """Full input for building (or rebuilding) a group room plan."""

    team_id: str
    request_id: str
    as_of_timestamp: datetime
    tax_rate: Decimal
    service_fee_rate: Decimal
    members: tuple[TeamMember, ...]
    inventory: tuple[RoomInventoryItem, ...]
    effective_withdrawals: tuple[WithdrawalEvent, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "team_id": self.team_id,
            "request_id": self.request_id,
            "as_of_timestamp": self.as_of_timestamp.isoformat(),
            "tax_rate": str(self.tax_rate),
            "service_fee_rate": str(self.service_fee_rate),
            "members": [item.to_dict() for item in self.members],
            "inventory": [item.to_dict() for item in self.inventory],
            "effective_withdrawals": [item.to_dict() for item in self.effective_withdrawals],
        }


# ---------------------------------------------------------------------------
# Output contracts
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class RoomCompatibility:
    """Per-member eligibility verdict for one room plan under that member's own cap."""

    member_id: str
    hotel_id: str
    room_plan_id: str
    eligible: bool
    nightly_effective_rate: Decimal
    over_cap_amount: Decimal
    within_policy_cap: bool
    policy_violations: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "member_id": self.member_id,
            "hotel_id": self.hotel_id,
            "room_plan_id": self.room_plan_id,
            "eligible": self.eligible,
            "nightly_effective_rate": str(self.nightly_effective_rate),
            "over_cap_amount": str(self.over_cap_amount),
            "within_policy_cap": self.within_policy_cap,
            "policy_violations": list(self.policy_violations),
        }


@dataclass(frozen=True)
class RoomAssignment:
    """One member -> room plan allocation with provenance and per-cap verdict."""

    member_id: str
    hotel_id: str
    room_plan_id: str
    hotel_name: str
    assignment_kind: str  # kept | refilled | swapped
    nightly_effective_rate: Decimal
    over_cap_amount: Decimal
    within_policy_cap: bool
    policy_violations: tuple[str, ...]
    source_inventory_version: int
    held_existing: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "member_id": self.member_id,
            "hotel_id": self.hotel_id,
            "room_plan_id": self.room_plan_id,
            "hotel_name": self.hotel_name,
            "assignment_kind": self.assignment_kind,
            "nightly_effective_rate": str(self.nightly_effective_rate),
            "over_cap_amount": str(self.over_cap_amount),
            "within_policy_cap": self.within_policy_cap,
            "policy_violations": list(self.policy_violations),
            "unassigned": False,
            "source_inventory_version": self.source_inventory_version,
            "held_existing": self.held_existing,
        }


@dataclass(frozen=True)
class UnassignedMember:
    """Member for whom no compliant, in-stock room could be allocated."""

    member_id: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"member_id": self.member_id, "reason": self.reason, "unassigned": True}


@dataclass(frozen=True)
class TeamRoomPlan:
    """Deterministic, fingerprinted group room plan that can be confirmed later."""

    plan_id: str
    team_id: str
    request_id: str
    plan_status: str  # ready | unfulfillable
    inventory_fingerprint: str
    inventory_version_map: dict[str, int]
    withdrawal_sequence: int
    assignments: tuple[RoomAssignment, ...] = field(default_factory=tuple)
    unassigned: tuple[UnassignedMember, ...] = field(default_factory=tuple)
    blocked_withdrawal_ids: tuple[str, ...] = field(default_factory=tuple)
    kept_count: int = 0
    refilled_count: int = 0
    swapped_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "team_id": self.team_id,
            "request_id": self.request_id,
            "plan_status": self.plan_status,
            "inventory_fingerprint": self.inventory_fingerprint,
            "inventory_version_map": dict(self.inventory_version_map),
            "withdrawal_sequence": self.withdrawal_sequence,
            "kept_count": self.kept_count,
            "refilled_count": self.refilled_count,
            "swapped_count": self.swapped_count,
            "blocked_withdrawal_ids": list(self.blocked_withdrawal_ids),
            "assignments": [item.to_dict() for item in self.assignments],
            "unassigned": [item.to_dict() for item in self.unassigned],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "TeamRoomPlan":
        """Rebuild a plan from its serialized form for stateless HTTP confirmation."""
        assignments = tuple(
            RoomAssignment(
                member_id=str(item["member_id"]),
                hotel_id=str(item["hotel_id"]),
                room_plan_id=str(item["room_plan_id"]),
                hotel_name=str(item["hotel_name"]),
                assignment_kind=str(item["assignment_kind"]),
                nightly_effective_rate=Decimal(str(item["nightly_effective_rate"])),
                over_cap_amount=Decimal(str(item["over_cap_amount"])),
                within_policy_cap=bool(item["within_policy_cap"]),
                policy_violations=tuple(item.get("policy_violations", ())),
                source_inventory_version=int(item["source_inventory_version"]),
                held_existing=bool(item.get("held_existing", False)),
            )
            for item in payload.get("assignments", ())
        )
        unassigned = tuple(
            UnassignedMember(
                member_id=str(item["member_id"]),
                reason=str(item["reason"]),
            )
            for item in payload.get("unassigned", ())
        )
        return cls(
            plan_id=str(payload["plan_id"]),
            team_id=str(payload["team_id"]),
            request_id=str(payload["request_id"]),
            plan_status=str(payload["plan_status"]),
            inventory_fingerprint=str(payload["inventory_fingerprint"]),
            inventory_version_map=dict(payload.get("inventory_version_map", {})),
            withdrawal_sequence=int(payload.get("withdrawal_sequence", 0)),
            assignments=assignments,
            unassigned=unassigned,
            blocked_withdrawal_ids=tuple(payload.get("blocked_withdrawal_ids", ())),
            kept_count=int(payload.get("kept_count", 0)),
            refilled_count=int(payload.get("refilled_count", 0)),
            swapped_count=int(payload.get("swapped_count", 0)),
        )


@dataclass(frozen=True)
class TeamPlanConfirmation:
    """Result of an atomic inventory hold for a team room plan."""

    confirmation_id: str
    plan_id: str
    team_id: str
    idempotency_key: str
    confirmation_status: str  # confirmed | already_confirmed_replayed
    held_rooms: tuple[dict[str, Any], ...]
    inventory_fingerprint: str
    held_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "confirmation_id": self.confirmation_id,
            "plan_id": self.plan_id,
            "team_id": self.team_id,
            "idempotency_key": self.idempotency_key,
            "confirmation_status": self.confirmation_status,
            "held_rooms": [dict(item) for item in self.held_rooms],
            "inventory_fingerprint": self.inventory_fingerprint,
            "held_at": self.held_at,
        }
