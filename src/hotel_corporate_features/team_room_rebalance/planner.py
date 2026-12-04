from __future__ import annotations

import collections
from decimal import Decimal, ROUND_HALF_UP
import hashlib
from typing import Any, Sequence

from .contracts import (
    RoomAssignment,
    RoomCompatibility,
    RoomInventoryItem,
    TeamMember,
    TeamRebalanceRequest,
    TeamRoomPlan,
    UnassignedMember,
    WithdrawalEvent,
)

FREE_CANCEL_CODES = frozenset({"free_before_18h", "free_anytime"})
_QUANT = Decimal("0.01")


def _quantize_money(amount: Decimal) -> Decimal:
    return amount.quantize(_QUANT, rounding=ROUND_HALF_UP)


def _canonical_json(payload: Any) -> str:
    import json

    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_nightly_effective_rate(
    contract_rate: Decimal,
    tax_rate: Decimal,
    service_fee_rate: Decimal,
) -> Decimal:
    """Effective all-in nightly rate (rate + tax + service fee), quantized to 0.01."""
    gross = contract_rate * (Decimal("1") + tax_rate + service_fee_rate)
    return _quantize_money(gross)


class TeamRoomRebalancePlanner:
    """Pure, deterministic group room planner.

    Builds a bookable room plan for a meeting group while:
      * honoring each member's own travel-policy cap (per-person compliance);
      * preserving still-valid existing arrangements whenever inventory allows;
      * deciding centrally which members must swap rooms so the whole group can be booked;
      * treating already-effective supplier withdrawals as removed/blocked inventory.
    No I/O happens here so the matching is replayable and unit-testable.
    """

    # ------------------------------------------------------------------ #
    # Per-member compliance (each attendee keeps their own policy cap)
    # ------------------------------------------------------------------ #
    def check_room_compatibility(
        self,
        member: TeamMember,
        item: RoomInventoryItem,
        *,
        tax_rate: Decimal,
        service_fee_rate: Decimal,
    ) -> RoomCompatibility:
        nightly_effective = compute_nightly_effective_rate(
            item.contract_rate_cny,
            tax_rate,
            service_fee_rate,
        )
        over_cap = _quantize_money(max(Decimal("0.00"), nightly_effective - member.max_nightly_cap))
        within_cap = nightly_effective <= member.max_nightly_cap

        violations: list[str] = []
        if not within_cap:
            violations.append(
                f"nightly_rate_exceeds_member_cap:{nightly_effective}>{member.max_nightly_cap}"
            )
        if member.require_vat_invoice and not item.vat_invoice_supported:
            violations.append("vat_invoice_unsupported")
        if member.require_free_cancel and item.refund_policy_code not in FREE_CANCEL_CODES:
            violations.append(f"refund_policy_too_strict:{item.refund_policy_code}")
        if Decimal(str(round(item.commute_distance_km, 2))) > member.max_commute_km:
            violations.append(
                f"commute_exceeds_member_limit:{item.commute_distance_km:.2f}>{member.max_commute_km}"
            )

        return RoomCompatibility(
            member_id=member.member_id,
            hotel_id=item.hotel_id,
            room_plan_id=item.room_plan_id,
            eligible=not violations,
            nightly_effective_rate=nightly_effective,
            over_cap_amount=over_cap,
            within_policy_cap=within_cap,
            policy_violations=tuple(violations),
        )

    # ------------------------------------------------------------------ #
    # Fingerprinting for stale-plan / late-withdrawal protection
    # ------------------------------------------------------------------ #
    @staticmethod
    def build_inventory_fingerprint(
        inventory: Sequence[RoomInventoryItem],
        withdrawals: Sequence[WithdrawalEvent],
    ) -> tuple[str, int, dict[str, int]]:
        version_map = {
            f"{item.hotel_id}|{item.room_plan_id}": item.inventory_version for item in inventory
        }
        stock_map = {
            f"{item.hotel_id}|{item.room_plan_id}": max(0, int(item.available_count))
            for item in inventory
        }
        withdrawal_ids = sorted(event.withdrawal_id for event in withdrawals)
        canonical = _canonical_json(
            {
                "inventory_versions": dict(sorted(version_map.items())),
                "inventory_stock": dict(sorted(stock_map.items())),
                "effective_withdrawals": withdrawal_ids,
            }
        )
        fingerprint = _sha256_text(canonical)
        return fingerprint, len(withdrawal_ids), version_map

    # ------------------------------------------------------------------ #
    # Main planning entrypoint
    # ------------------------------------------------------------------ #
    def build_plan(self, request: TeamRebalanceRequest) -> TeamRoomPlan:
        members = list(request.members)
        inventory = list(request.inventory)
        withdrawals = list(request.effective_withdrawals)

        withdrawn_plan_keys = {
            f"{event.hotel_id}|{event.room_plan_id}" for event in withdrawals
        }
        blocked_withdrawal_ids = tuple(sorted(event.withdrawal_id for event in withdrawals))

        fingerprint, withdrawal_sequence, version_map = self.build_inventory_fingerprint(
            inventory,
            withdrawals,
        )
        plan_id = "PLAN-TEAM-" + _sha256_text(
            f"{request.team_id}:{request.request_id}:{fingerprint}"
        )[:16]

        # Index room plans; a withdrawn plan can never be (re)allocated.
        items_by_key = {
            f"{item.hotel_id}|{item.room_plan_id}": item for item in inventory
        }

        # Per-member compatibility matrix under each member's own cap.
        compat_by_key: dict[tuple[str, str], RoomCompatibility] = {}
        eligible_slots_by_member: dict[str, list[tuple[str, int, str]]] = {
            member.member_id: [] for member in members
        }
        # Two slot classes:
        #   ("retained", key, idx) -> the member's own surviving room; consumes no new stock
        #                             and is reachable only by that member at preference cost 0.
        #   ("bookable", key, idx) -> a free room unit (available_count net of retained units).
        all_slots: list[tuple[str, str, int]] = []
        # Only rooms actually retained (survived withdrawal AND still compliant for their
        # owner) lock a physical unit; a non-compliant existing room is released back to the
        # bookable pool so another member (or a swap) can use it.
        retained_hold_counts: dict[str, int] = {}

        for item in inventory:
            key = f"{item.hotel_id}|{item.room_plan_id}"
            if key in withdrawn_plan_keys:
                continue
            for member in members:
                compat = self.check_room_compatibility(
                    member,
                    item,
                    tax_rate=request.tax_rate,
                    service_fee_rate=request.service_fee_rate,
                )
                compat_by_key[(member.member_id, key)] = compat

            # 1) Retained slots for members whose surviving room is still compliant for them.
            retained_idx = 0
            for member in members:
                is_own_room = (
                    member.existing_hotel_id == item.hotel_id
                    and member.existing_room_plan_id == item.room_plan_id
                )
                if not is_own_room:
                    continue
                compat = compat_by_key[(member.member_id, key)]
                if not compat.eligible:
                    # Existing room now violates this member's cap: it must be swapped,
                    # so no retained slot is offered and the unit stays in the bookable pool.
                    continue
                retained_slot = ("retained", key, retained_idx)
                retained_idx += 1
                all_slots.append(retained_slot)
                eligible_slots_by_member[member.member_id].append(retained_slot)
                retained_hold_counts[key] = retained_hold_counts.get(key, 0) + 1

            # 2) Bookable slots = total stock minus units locked by retained arrangements.
            bookable_count = int(item.available_count) - retained_hold_counts.get(key, 0)
            for unit_index in range(max(0, bookable_count)):
                bookable_slot = ("bookable", key, unit_index)
                all_slots.append(bookable_slot)
                for member in members:
                    if compat_by_key[(member.member_id, key)].eligible:
                        eligible_slots_by_member[member.member_id].append(bookable_slot)

        # Deterministic edge cost encoding (smaller = preferred), with strictly nested
        # scales so higher-priority tiers always dominate rate differences:
        #   0) retained slot = the member's own surviving room (cost 0, no stock consumed),
        #   1) stay in the same hotel via a newly booked unit,
        #   2) cheapest compliant effective rate,
        #   3) stable room-plan / unit ids for full determinism.
        # A min-cost max-flow then guarantees the *maximum-cardinality* matching with the
        # *minimum total preference cost*, so the service centrally decides any necessary
        # swaps while preserving every still-valid existing arrangement whenever feasible.
        _RATE_SCALE = 10_000          # > max realistic quantized rate (4500.00 -> 450000)
        _HOTEL_SCALE = 1_000_000_000  # > any total rate contribution
        _ROOM_SCALE = 10_000_000_000

        def edge_cost(member: TeamMember, slot: tuple[str, str, int]) -> int:
            slot_class, key, unit_index = slot
            if slot_class == "retained":
                return 0
            item = items_by_key[key]
            is_same_hotel = (
                member.existing_hotel_id is not None and member.existing_hotel_id == item.hotel_id
            )
            rate_units = int(item.contract_rate_cny * Decimal("100"))
            base = _ROOM_SCALE + (0 if is_same_hotel else _HOTEL_SCALE)
            return base + rate_units * _RATE_SCALE + (unit_index + 1)

        member_index = {member.member_id: idx for idx, member in enumerate(members)}
        slot_index = {slot: idx for idx, slot in enumerate(all_slots)}
        n_members = len(members)
        n_slots = len(all_slots)
        source = 0
        member_base = 1
        slot_base = member_base + n_members
        sink = slot_base + n_slots

        # Adjacency list of edges: [to, reverse_index, capacity, cost].
        graph: list[list[list[int]]] = [[] for _ in range(sink + 1)]

        def add_edge(frm: int, to: int, capacity: int, cost: int) -> None:
            forward = [to, len(graph[to]), capacity, cost]
            backward = [frm, len(graph[frm]), 0, -cost]
            graph[frm].append(forward)
            graph[to].append(backward)

        for idx, member in enumerate(members):
            add_edge(source, member_base + idx, 1, 0)
        for slot in all_slots:
            add_edge(slot_base + slot_index[slot], sink, 1, 0)
        for member in members:
            from_node = member_base + member_index[member.member_id]
            for slot in eligible_slots_by_member[member.member_id]:
                add_edge(
                    from_node,
                    slot_base + slot_index[slot],
                    1,
                    edge_cost(member, slot),
                )

        # Successive shortest-path (SPFA over residual costs) min-cost max-flow.
        while True:
            dist = [10 ** 18] * (sink + 1)
            prev_node = [-1] * (sink + 1)
            prev_edge = [-1] * (sink + 1)
            in_queue = [False] * (sink + 1)
            dist[source] = 0
            queue = collections.deque([source])
            in_queue[source] = True
            while queue:
                node = queue.popleft()
                in_queue[node] = False
                for edge_idx, edge in enumerate(graph[node]):
                    to_node, _, capacity, cost = edge
                    if capacity > 0 and dist[node] + cost < dist[to_node]:
                        dist[to_node] = dist[node] + cost
                        prev_node[to_node] = node
                        prev_edge[to_node] = edge_idx
                        if not in_queue[to_node]:
                            queue.append(to_node)
                            in_queue[to_node] = True
            if prev_node[sink] == -1:
                break
            # Augment one unit along the shortest path.
            node = sink
            while node != source:
                frm = prev_node[node]
                edge = graph[frm][prev_edge[node]]
                edge[2] -= 1
                graph[node][edge[1]][2] += 1
                node = frm

        # Recover member -> slot assignments from residual member->slot edges.
        member_to_slot: dict[str, tuple[str, str, int]] = {}
        for member in members:
            from_node = member_base + member_index[member.member_id]
            for edge in graph[from_node]:
                to_node, _, capacity, _ = edge
                # Forward edges to slot nodes have residual capacity 0 once used.
                if slot_base <= to_node < sink and capacity == 0:
                    reverse = graph[to_node][edge[1]]
                    if reverse[2] == 1:  # reverse capacity confirms one unit flowed
                        local_slot_idx = to_node - slot_base
                        member_to_slot[member.member_id] = all_slots[local_slot_idx]
                        break

        assignments: list[RoomAssignment] = []
        unassigned: list[UnassignedMember] = []
        kept_count = refilled_count = swapped_count = 0

        for member in members:
            slot = member_to_slot.get(member.member_id)
            if slot is None:
                # Distinguish "my old room was pulled" from generic shortage.
                existing_key = (
                    f"{member.existing_hotel_id}|{member.existing_room_plan_id}"
                    if member.existing_room_plan_id and member.existing_hotel_id
                    else None
                )
                if existing_key and existing_key in withdrawn_plan_keys:
                    reason = "withdrawn_room_no_compliant_replacement_available"
                elif not eligible_slots_by_member[member.member_id]:
                    reason = "no_room_within_member_travel_policy"
                else:
                    reason = "insufficient_remaining_inventory"
                unassigned.append(UnassignedMember(member_id=member.member_id, reason=reason))
                continue

            slot_class, key, _unit_index = slot
            item = items_by_key[key]
            compat = compat_by_key[(member.member_id, key)]
            had_existing = bool(member.existing_room_plan_id and member.existing_hotel_id)
            existing_withdrawn = had_existing and (
                f"{member.existing_hotel_id}|{member.existing_room_plan_id}" in withdrawn_plan_keys
            )
            is_same_room = had_existing and (
                member.existing_hotel_id == item.hotel_id
                and member.existing_room_plan_id == item.room_plan_id
            )

            if slot_class == "retained" or is_same_room:
                kind = "kept"
                kept_count += 1
            elif existing_withdrawn or not had_existing:
                kind = "refilled"
                refilled_count += 1
            else:
                kind = "swapped"
                swapped_count += 1

            assignments.append(
                RoomAssignment(
                    member_id=member.member_id,
                    hotel_id=item.hotel_id,
                    room_plan_id=item.room_plan_id,
                    hotel_name=item.hotel_name,
                    assignment_kind=kind,
                    nightly_effective_rate=compat.nightly_effective_rate,
                    over_cap_amount=compat.over_cap_amount,
                    within_policy_cap=compat.within_policy_cap,
                    policy_violations=compat.policy_violations,
                    source_inventory_version=item.inventory_version,
                    held_existing=(kind == "kept"),
                )
            )

        assignments.sort(key=lambda entry: entry.member_id)
        plan_status = "ready" if not unassigned else "unfulfillable"

        return TeamRoomPlan(
            plan_id=plan_id,
            team_id=request.team_id,
            request_id=request.request_id,
            plan_status=plan_status,
            inventory_fingerprint=fingerprint,
            inventory_version_map=dict(sorted(version_map.items())),
            withdrawal_sequence=withdrawal_sequence,
            assignments=tuple(assignments),
            unassigned=tuple(unassigned),
            blocked_withdrawal_ids=blocked_withdrawal_ids,
            kept_count=kept_count,
            refilled_count=refilled_count,
            swapped_count=swapped_count,
        )
