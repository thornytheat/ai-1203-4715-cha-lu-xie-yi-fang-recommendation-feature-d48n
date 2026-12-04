from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import tempfile
import threading
import unittest
from pathlib import Path

from hotel_corporate_features.team_room_rebalance import (
    RoomInventoryExhaustedError,
    RoomInventoryItem,
    StaleTeamRoomPlanError,
    TeamMember,
    TeamPlanConfirmation,
    TeamRebalanceRequest,
    TeamRoomInventoryLedger,
    TeamRoomPlan,
    TeamRoomPlanAlreadyConfirmedError,
    TeamRoomRebalancePlanner,
    TeamRoomRebalanceService,
    WithdrawalEvent,
    compute_nightly_effective_rate,
)

AS_OF = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
TAX = Decimal("0.06")
SERVICE_FEE = Decimal("0.025")


def _member(
    member_id: str,
    cap: str,
    *,
    grade: str = "L2",
    existing: tuple[str, str] | None = None,
    commute: str = "8.00",
    free_cancel: bool = True,
) -> TeamMember:
    return TeamMember(
        member_id=member_id,
        employee_grade=grade,
        max_nightly_cap=Decimal(cap),
        max_commute_km=Decimal(commute),
        require_free_cancel=free_cancel,
        require_vat_invoice=True,
        existing_hotel_id=existing[0] if existing else None,
        existing_room_plan_id=existing[1] if existing else None,
    )


def _item(
    room_plan_id: str,
    rate: str,
    *,
    hotel_id: str = "H1",
    available: int = 3,
    version: int = 1,
    refund: str = "free_anytime",
    commute: float = 1.0,
    vat: bool = True,
) -> RoomInventoryItem:
    return RoomInventoryItem(
        hotel_id=hotel_id,
        room_plan_id=room_plan_id,
        hotel_name=f"Hotel-{room_plan_id}",
        contract_rate_cny=Decimal(rate),
        breakfast_tier="single",
        refund_policy_code=refund,
        commute_distance_km=commute,
        vat_invoice_supported=vat,
        available_count=available,
        inventory_version=version,
    )


def _request(
    members: tuple[TeamMember, ...],
    inventory: tuple[RoomInventoryItem, ...],
    *,
    team_id: str = "TEAM-1",
    withdrawals: tuple[WithdrawalEvent, ...] = (),
) -> TeamRebalanceRequest:
    return TeamRebalanceRequest(
        team_id=team_id,
        request_id=f"REQ-{team_id}",
        as_of_timestamp=AS_OF,
        tax_rate=TAX,
        service_fee_rate=SERVICE_FEE,
        members=members,
        inventory=inventory,
        effective_withdrawals=withdrawals,
    )


class TestNightlyRateAndCompatibility(unittest.TestCase):
    """Per-member travel-policy cap is evaluated against the all-in effective rate."""

    def setUp(self) -> None:
        self.planner = TeamRoomRebalancePlanner()

    def test_effective_rate_includes_tax_and_service_fee_quantized(self) -> None:
        effective = compute_nightly_effective_rate(Decimal("350.00"), TAX, SERVICE_FEE)
        # 350 * 1.085 = 379.75
        self.assertEqual(effective, Decimal("379.75"))

    def test_room_that_fits_one_member_cap_may_violate_another_member_cap(self) -> None:
        cheap_member = _member("M-LOW", "400.00")
        senior_member = _member("M-HIGH", "900.00", grade="L3")
        room = _item("RA", "500.00")  # effective 542.50
        low_verdict = self.planner.check_room_compatibility(
            cheap_member, room, tax_rate=TAX, service_fee_rate=SERVICE_FEE
        )
        high_verdict = self.planner.check_room_compatibility(
            senior_member, room, tax_rate=TAX, service_fee_rate=SERVICE_FEE
        )
        self.assertFalse(low_verdict.eligible)
        self.assertFalse(low_verdict.within_policy_cap)
        self.assertIn("nightly_rate_exceeds_member_cap", low_verdict.policy_violations[0])
        self.assertTrue(high_verdict.eligible)
        self.assertTrue(high_verdict.within_policy_cap)

    def test_free_cancel_and_commute_and_vat_violations_are_per_member(self) -> None:
        strict_member = _member("M-STRICT", "900.00", commute="3.00", free_cancel=True)
        strict_room = _item("RB", "300.00", refund="non_refundable", commute=5.0)
        verdict = self.planner.check_room_compatibility(
            strict_member, strict_room, tax_rate=TAX, service_fee_rate=SERVICE_FEE
        )
        self.assertFalse(verdict.eligible)
        joined = "|".join(verdict.policy_violations)
        self.assertIn("refund_policy_too_strict", joined)
        self.assertIn("commute_exceeds_member_limit", joined)

        no_vat_room = _item("RC", "300.00", vat=False)
        vat_verdict = self.planner.check_room_compatibility(
            strict_member, no_vat_room, tax_rate=TAX, service_fee_rate=SERVICE_FEE
        )
        self.assertIn("vat_invoice_unsupported", vat_verdict.policy_violations)


class TestTeamPlanMatching(unittest.TestCase):
    """Service-side matching: preserve valid rooms, decide swaps, refill withdrawn rooms."""

    def setUp(self) -> None:
        self.planner = TeamRoomRebalancePlanner()

    def test_team_gets_bookable_plan_with_kept_swapped_and_refilled_kinds(self) -> None:
        members = (
            _member("M1", "600.00", existing=("H1", "RA")),          # keeps RA
            _member("M2", "400.00", existing=("H1", "RB")),          # RB over cap -> swaps to RC
            _member("M3", "900.00", grade="L3"),                     # no room -> refilled
        )
        inventory = (
            _item("RA", "500.00", available=2),
            _item("RB", "450.00", available=2),
            _item("RC", "350.00", available=3),
            _item("RD", "700.00", available=2),
        )
        plan = self.planner.build_plan(_request(members, inventory))
        self.assertEqual(plan.plan_status, "ready")
        self.assertEqual(plan.kept_count, 1)
        self.assertEqual(plan.swapped_count, 1)
        self.assertEqual(plan.refilled_count, 1)
        by_member = {entry.member_id: entry for entry in plan.assignments}
        self.assertEqual(by_member["M1"].room_plan_id, "RA")
        self.assertEqual(by_member["M1"].assignment_kind, "kept")
        self.assertTrue(by_member["M1"].held_existing)
        self.assertEqual(by_member["M2"].room_plan_id, "RC")
        self.assertEqual(by_member["M2"].assignment_kind, "swapped")
        self.assertFalse(by_member["M2"].held_existing)
        self.assertEqual(by_member["M3"].assignment_kind, "refilled")
        # Every member stays within their own cap.
        self.assertTrue(all(entry.within_policy_cap for entry in plan.assignments))

    def test_surviving_existing_arrangements_are_preserved_whenever_feasible(self) -> None:
        members = (
            _member("M1", "600.00", existing=("H1", "RA")),
            _member("M2", "600.00", existing=("H1", "RA")),
        )
        # Each member already occupies one RA unit; both arrangements survive, and the
        # third RA unit stays freely bookable because kept rooms consume no extra stock.
        inventory = (_item("RA", "500.00", available=3), _item("RB", "350.00", available=2))
        plan = self.planner.build_plan(_request(members, inventory))
        self.assertEqual(plan.kept_count, 2)
        self.assertTrue(all(entry.held_existing for entry in plan.assignments))
        self.assertEqual(plan.swapped_count, 0)
        self.assertEqual(plan.refilled_count, 0)

    def test_withdrawn_room_is_refilled_and_never_reassigned_to_anyone(self) -> None:
        members = (
            _member("M1", "600.00", existing=("H1", "RA")),
            _member("M2", "600.00", existing=("H1", "RG")),  # RG withdrawn
        )
        inventory = (
            _item("RA", "500.00", available=2),
            _item("RG", "450.00", available=2),
            _item("RB", "480.00", available=2),
        )
        withdrawal = WithdrawalEvent(
            "WD-1", "H1", "RG", 1, datetime(2026, 12, 3, tzinfo=timezone.utc), 2
        )
        plan = self.planner.build_plan(
            _request(members, inventory, withdrawals=(withdrawal,))
        )
        self.assertEqual(plan.plan_status, "ready")
        self.assertIn("WD-1", plan.blocked_withdrawal_ids)
        assigned_plans = {entry.room_plan_id for entry in plan.assignments}
        self.assertNotIn("RG", assigned_plans)
        m2 = next(entry for entry in plan.assignments if entry.member_id == "M2")
        self.assertEqual(m2.assignment_kind, "refilled")
        self.assertEqual(m2.room_plan_id, "RB")

    def test_member_is_never_forced_into_room_over_their_own_cap(self) -> None:
        # Premium room only fits the senior member; junior member must stay unassigned
        # rather than being pushed over cap.
        members = (
            _member("M-JUNIOR", "400.00", existing=("H1", "RC")),
            _member("M-SENIOR", "900.00", grade="L3"),
        )
        inventory = (
            _item("RA", "500.00", available=1),  # effective 542.50, junior over cap
        )
        plan = self.planner.build_plan(_request(members, inventory))
        self.assertEqual(plan.plan_status, "unfulfillable")
        unassigned_ids = {entry.member_id for entry in plan.unassigned}
        self.assertIn("M-JUNIOR", unassigned_ids)
        senior = next(entry for entry in plan.assignments if entry.member_id == "M-SENIOR")
        self.assertEqual(senior.room_plan_id, "RA")

    def test_non_compliant_existing_room_releases_unit_back_to_bookable_pool(self) -> None:
        # M1's existing RA now exceeds their own cap; RA must be swapped (not retained),
        # freeing its physical unit so M1 can take the only cheap room and the released RA
        # can serve another member whose cap allows it.
        members = (
            _member("M1", "400.00", existing=("H1", "RA")),   # RA effective 542.50 > 400
            _member("M2", "900.00", grade="L3"),
        )
        inventory = (
            _item("RA", "500.00", available=1),   # the single unit M1 currently occupies
            _item("RC", "350.00", available=1),   # only room within M1's cap
        )
        plan = self.planner.build_plan(_request(members, inventory))
        self.assertEqual(plan.plan_status, "ready")
        by_member = {entry.member_id: entry for entry in plan.assignments}
        self.assertEqual(by_member["M1"].room_plan_id, "RC")
        self.assertEqual(by_member["M1"].assignment_kind, "swapped")
        self.assertFalse(by_member["M1"].held_existing)
        self.assertEqual(by_member["M2"].room_plan_id, "RA")
        self.assertEqual(by_member["M2"].assignment_kind, "refilled")
        self.assertEqual(plan.kept_count, 0)

    def test_inventory_shortage_is_reported_with_structured_reason(self) -> None:
        members = (_member("M1", "900.00", grade="L3"), _member("M2", "900.00", grade="L3"))
        inventory = (_item("RA", "500.00", available=1),)
        plan = self.planner.build_plan(_request(members, inventory))
        self.assertEqual(plan.plan_status, "unfulfillable")
        self.assertEqual(len(plan.assignments), 1)
        self.assertEqual(plan.unassigned[0].reason, "insufficient_remaining_inventory")

    def test_plan_fingerprint_changes_when_withdrawal_becomes_effective(self) -> None:
        members = (_member("M1", "600.00", existing=("H1", "RA")),)
        inventory = (_item("RA", "500.00", available=2, version=1),)
        before = self.planner.build_plan(_request(members, inventory))
        withdrawal = WithdrawalEvent(
            "WD-LATE", "H1", "RA", 1, datetime(2026, 12, 5, tzinfo=timezone.utc), 2
        )
        later_request = TeamRebalanceRequest(
            team_id="TEAM-1",
            request_id="REQ-TEAM-1",
            as_of_timestamp=datetime(2026, 12, 6, tzinfo=timezone.utc),
            tax_rate=TAX,
            service_fee_rate=SERVICE_FEE,
            members=members,
            inventory=inventory,
            effective_withdrawals=(withdrawal,),
        )
        after = self.planner.build_plan(later_request)
        self.assertNotEqual(before.inventory_fingerprint, after.inventory_fingerprint)
        self.assertIn("WD-LATE", after.blocked_withdrawal_ids)

    def test_planner_blocks_any_withdrawal_handed_to_it_service_filters_by_as_of(self) -> None:
        # The pure planner treats every supplied withdrawal as effective; the service layer
        # is responsible for filtering future events via as_of_timestamp (covered separately).
        members = (_member("M1", "600.00", existing=("H1", "RA")),)
        inventory = (_item("RA", "500.00", available=2, version=1),)
        future_withdrawal = WithdrawalEvent(
            "WD-FUTURE", "H1", "RA", 1, datetime(2026, 12, 10, tzinfo=timezone.utc), 9
        )
        plan = self.planner.build_plan(
            _request(members, inventory, withdrawals=(future_withdrawal,))
        )
        self.assertIn("WD-FUTURE", plan.blocked_withdrawal_ids)


class TestInventoryLedger(unittest.TestCase):
    """SQLite WAL ledger: stale guard, race serialization, idempotent retries."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "team_rooms.sqlite3"
        self.service = TeamRoomRebalanceService(self.db_path)
        self.service.sync_inventory(
            [
                {
                    "hotel_id": "H1",
                    "room_plan_id": "RLAST",
                    "hotel_name": "Last Room Hotel",
                    "contract_rate_cny": "350.00",
                    "refund_policy_code": "free_anytime",
                    "commute_distance_km": 1.0,
                    "available_count": 1,
                    "inventory_version": 1,
                }
            ]
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _payload(self, team_id: str) -> dict:
        return {
            "team_id": team_id,
            "request_id": f"REQ-{team_id}",
            "as_of_timestamp": AS_OF.isoformat(),
            "members": [
                {
                    "member_id": f"{team_id}-M1",
                    "employee_grade": "L2",
                    "max_nightly_cap": "600.00",
                    "max_commute_km": "8.00",
                    "require_free_cancel": True,
                }
            ],
        }

    def test_journal_mode_is_wal(self) -> None:
        self.assertEqual(self.service.ledger.journal_mode(), "wal")

    def test_concurrent_teams_race_for_last_room_only_one_wins(self) -> None:
        plan_a = self.service.plan_team_rooms(self._payload("TEAM-A"))
        plan_b = self.service.plan_team_rooms(self._payload("TEAM-B"))
        self.assertEqual(plan_a.plan_status, "ready")
        self.assertEqual(plan_b.plan_status, "ready")

        outcomes: dict[str, str] = {}
        barrier = threading.Barrier(2)

        def worker(team_id: str, plan: TeamRoomPlan) -> None:
            barrier.wait()
            try:
                self.service.confirm_team_plan(plan, f"IDEMP-{team_id}")
                outcomes[team_id] = "confirmed"
            except RoomInventoryExhaustedError:
                outcomes[team_id] = "exhausted"

        t1 = threading.Thread(target=worker, args=("TEAM-A", plan_a))
        t2 = threading.Thread(target=worker, args=("TEAM-B", plan_b))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(len(outcomes), 2)
        self.assertEqual(sorted(outcomes.values()), ["confirmed", "exhausted"])
        # Exactly one physical hold exists for the single room.
        holds = self.service.ledger.list_holds()
        self.assertEqual(len(holds), 1)
        self.assertFalse(holds[0]["held_existing"])

    def test_retry_with_same_idempotency_key_does_not_double_hold(self) -> None:
        plan = self.service.plan_team_rooms(self._payload("TEAM-IDEMP"))
        first = self.service.confirm_team_plan(plan, "IDEMP-RETRY-1")
        second = self.service.confirm_team_plan(plan, "IDEMP-RETRY-1")
        self.assertIsInstance(first, TeamPlanConfirmation)
        self.assertEqual(first.confirmation_status, "confirmed")
        self.assertEqual(second.confirmation_status, "already_confirmed_replayed")
        self.assertEqual(first.confirmation_id, second.confirmation_id)
        holds = self.service.ledger.list_holds()
        self.assertEqual(len(holds), 1)
        confirmations = self.service.ledger.list_confirmations()
        self.assertEqual(len(confirmations), 1)

    def test_same_idempotency_key_bound_to_other_plan_is_rejected(self) -> None:
        plan = self.service.plan_team_rooms(self._payload("TEAM-X"))
        self.service.confirm_team_plan(plan, "SHARED-KEY")
        other_payload = self._payload("TEAM-Y")
        other_plan = self.service.plan_team_rooms(other_payload)
        with self.assertRaises(TeamRoomPlanAlreadyConfirmedError):
            self.service.confirm_team_plan(other_plan, "SHARED-KEY")

    def test_late_withdrawal_makes_old_plan_stale_and_unconfirmable(self) -> None:
        plan = self.service.plan_team_rooms(self._payload("TEAM-STALE"))
        # Supplier withdrawal lands after the plan was generated.
        self.service.apply_supplier_withdrawal(
            {
                "withdrawal_id": "WD-LATE-1",
                "hotel_id": "H1",
                "room_plan_id": "RLAST",
                "withdrawn_count": 1,
                "effective_at": "2026-12-05T00:00:00+00:00",
                "effective_inventory_version": 2,
            }
        )
        with self.assertRaises(StaleTeamRoomPlanError):
            self.service.confirm_team_plan(plan, "IDEMP-STALE")

        # A freshly rebuilt plan reflects the withdrawal and cannot book the room either.
        rebuilt_payload = self._payload("TEAM-STALE")
        rebuilt_payload["as_of_timestamp"] = "2026-12-06T00:00:00+00:00"
        rebuilt = self.service.plan_team_rooms(rebuilt_payload)
        self.assertEqual(rebuilt.plan_status, "unfulfillable")
        self.assertIn("WD-LATE-1", rebuilt.blocked_withdrawal_ids)

    def test_withdrawal_record_is_idempotent_and_reduces_stock_once(self) -> None:
        self.service.apply_supplier_withdrawal(
            {
                "withdrawal_id": "WD-DUP",
                "hotel_id": "H1",
                "room_plan_id": "RLAST",
                "withdrawn_count": 1,
                "effective_at": "2026-12-05T00:00:00+00:00",
                "effective_inventory_version": 2,
            }
        )
        self.service.apply_supplier_withdrawal(
            {
                "withdrawal_id": "WD-DUP",
                "hotel_id": "H1",
                "room_plan_id": "RLAST",
                "withdrawn_count": 1,
                "effective_at": "2026-12-05T00:00:00+00:00",
                "effective_inventory_version": 2,
            }
        )
        inventory = self.service.ledger.load_inventory()
        self.assertEqual(inventory[0]["available_count"], 0)
        self.assertEqual(inventory[0]["inventory_version"], 2)

    def test_kept_rooms_do_not_consume_bookable_inventory_but_swaps_do(self) -> None:
        self.service.sync_inventory(
            [
                {
                    "hotel_id": "H1",
                    "room_plan_id": "RA",
                    "hotel_name": "RA",
                    "contract_rate_cny": "500.00",
                    "refund_policy_code": "free_anytime",
                    "commute_distance_km": 1.0,
                    "available_count": 2,
                    "inventory_version": 1,
                },
                {
                    "hotel_id": "H1",
                    "room_plan_id": "RC",
                    "hotel_name": "RC",
                    "contract_rate_cny": "350.00",
                    "refund_policy_code": "free_anytime",
                    "commute_distance_km": 1.0,
                    "available_count": 2,
                    "inventory_version": 1,
                },
            ]
        )
        payload = {
            "team_id": "TEAM-MIX",
            "request_id": "REQ-TEAM-MIX",
            "as_of_timestamp": AS_OF.isoformat(),
            "members": [
                {
                    "member_id": "M1",
                    "max_nightly_cap": "600.00",
                    "existing_hotel_id": "H1",
                    "existing_room_plan_id": "RA",
                },
                {"member_id": "M2", "max_nightly_cap": "900.00", "grade": "L3"},
            ],
        }
        plan = self.service.plan_team_rooms(payload)
        self.assertEqual(plan.plan_status, "ready")
        confirmation = self.service.confirm_team_plan(plan, "IDEMP-MIX")
        held_existing = [room for room in confirmation.held_rooms if room["held_existing"]]
        new_holds = [room for room in confirmation.held_rooms if not room["held_existing"]]
        self.assertEqual(len(held_existing), 1)
        self.assertEqual(len(new_holds), 1)
        # Another team can still book the remaining free unit of RC (only one new hold used).
        second_payload = {
            "team_id": "TEAM-MIX-2",
            "request_id": "REQ-TEAM-MIX-2",
            "as_of_timestamp": AS_OF.isoformat(),
            "members": [{"member_id": "Z1", "max_nightly_cap": "600.00"}],
        }
        second_plan = self.service.plan_team_rooms(second_payload)
        self.assertEqual(second_plan.plan_status, "ready")
        self.service.confirm_team_plan(second_plan, "IDEMP-MIX-2")

    def test_stale_inventory_snapshot_cannot_roll_back_newer_version(self) -> None:
        ledger = TeamRoomInventoryLedger(
            Path(self._tmp.name) / "guarded.sqlite3"
        )
        ledger.upsert_inventory(
            [
                {
                    "hotel_id": "H9",
                    "room_plan_id": "P9",
                    "contract_rate_cny": "300.00",
                    "available_count": 5,
                    "inventory_version": 3,
                }
            ]
        )
        # Out-of-order older snapshot must be ignored.
        ledger.upsert_inventory(
            [
                {
                    "hotel_id": "H9",
                    "room_plan_id": "P9",
                    "contract_rate_cny": "300.00",
                    "available_count": 99,
                    "inventory_version": 1,
                }
            ]
        )
        items = ledger.load_inventory()
        self.assertEqual(items[0]["inventory_version"], 3)
        self.assertEqual(items[0]["available_count"], 5)


class TestServicePayloadParsing(unittest.TestCase):
    """Facade parsing and as_of-based effective withdrawal filtering."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.service = TeamRoomRebalanceService(Path(self._tmp.name) / "parse.sqlite3")
        self.service.sync_inventory(
            [
                {
                    "hotel_id": "H1",
                    "room_plan_id": "RA",
                    "hotel_name": "RA",
                    "contract_rate_cny": "500.00",
                    "refund_policy_code": "free_anytime",
                    "commute_distance_km": 1.0,
                    "available_count": 3,
                    "inventory_version": 1,
                }
            ]
        )
        self.service.apply_supplier_withdrawal(
            {
                "withdrawal_id": "WD-FUT",
                "hotel_id": "H1",
                "room_plan_id": "RA",
                "withdrawn_count": 1,
                "effective_at": "2026-12-20T00:00:00+00:00",
                "effective_inventory_version": 2,
            }
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_future_withdrawal_filtered_out_by_as_of_timestamp(self) -> None:
        payload = {
            "team_id": "TEAM-PARSE",
            "request_id": "REQ-PARSE",
            "as_of_timestamp": "2026-12-04T00:00:00+00:00",
            "members": [{"member_id": "M1", "max_nightly_cap": "900.00"}],
        }
        plan = self.service.plan_team_rooms(payload)
        self.assertEqual(plan.plan_status, "ready")
        self.assertNotIn("WD-FUT", plan.blocked_withdrawal_ids)

    def test_duplicate_member_ids_rejected(self) -> None:
        payload = {
            "team_id": "TEAM-DUP",
            "request_id": "REQ-DUP",
            "as_of_timestamp": "2026-12-04T00:00:00+00:00",
            "members": [
                {"member_id": "M1", "max_nightly_cap": "900.00"},
                {"member_id": "M1", "max_nightly_cap": "900.00"},
            ],
        }
        with self.assertRaises(ValueError):
            self.service.plan_team_rooms(payload)


if __name__ == "__main__":
    unittest.main()
