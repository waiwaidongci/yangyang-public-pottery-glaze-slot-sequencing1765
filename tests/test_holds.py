"""End-to-end contracts for rack margin readback, holds and same-shift rescheduling."""
from concurrent.futures import ThreadPoolExecutor
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError


def row(slot_id, kind, start, end, room="south", dimension=42, priority=6, buffer=60):
    return {"id": slot_id, "kind": kind, "room": room, "finishes": ["matte"],
            "max_dimension": dimension, "start_at": start, "end_at": end,
            "buffer": buffer, "priority": priority}


class HoldWorkbench(unittest.TestCase):
    feed = "shift-feed"
    start = 1_800_000_000
    end = start + 7_200
    known = start - 3_600
    pieces = ("piece-1", "piece-2", "piece-3")

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "holds.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        rows = [
            row("bench-A", "bench", self.start + 1_200, self.start + 3_600),
            row("bench-B", "bench", self.start + 1_200, self.start + 3_600),
            row("rack-east", "rack", self.start + 600, self.end),
            row("rack-west", "rack", self.start + 600, self.end),
            row("rack-north", "rack", self.start + 600, self.end),
        ]
        self.dispatch("stage-glaze-room-calendar", {"feed": self.feed, "rows": rows})
        self.dispatch("publish-glaze-room-calendar",
                      {"feed": self.feed, "expected_version": 0, "reason": "开班班次目录"})
        for index, piece in enumerate(self.pieces, 1):
            self.dispatch("record-clay-piece-progress", {
                "fact_id": f"ready-{index}", "subject": piece,
                "recorded_at": self.known - 100 + index,
                "effective_at": self.known - 100 + index,
                "state": {"kind": "piece", "status": "ready", "ready_at": self.known - 600},
                "expected_event": 0})

    def dispatch(self, action, data, request_id=None):
        return self.app.dispatch(action, data, request_id)[0]

    def plan(self, plan_id, piece, **changes):
        data = {"plan_id": plan_id, "known_at": self.known, "start_at": self.start, "end_at": self.end,
                "piece": piece, "room": "south", "finish": "matte", "ware_cm": 25,
                "bench_seconds": 230, "dry_minimum": 360, "dry_maximum": 3_600, "limit": 10}
        data.update(changes)
        return self.dispatch("recommend-glaze-turnover", data)

    def readback(self, piece="piece-1", **changes):
        data = {"room": "south", "piece": piece, "finish": "matte", "ware_cm": 25,
                "dry_minimum": 360, "known_at": self.known,
                "shift_start": self.start, "shift_end": self.end}
        data.update(changes)
        return self.dispatch("read-rack-margin", data)

    def reserve(self, hold_id, plan_id, rack_id, piece, request_id=None, at=None, **changes):
        self.plan(plan_id, piece)
        data = {"hold_id": hold_id, "plan_id": plan_id, "option_id": f"bench-A+{rack_id}",
                "rack_id": rack_id, "actor": "desk-lin", "at": at or self.known + 100,
                "shift_start": self.start, "shift_end": self.end}
        data.update(changes)
        return self.dispatch("reserve-rack-hold", data, request_id)

    def statuses(self, report):
        return {entry["rack_id"]: entry["status"] for entry in report["racks"]}


class MarginReadbackTests(HoldWorkbench):
    def test_readback_lists_only_open_unheld_unbooked_racks_with_reasons(self):
        report = self.readback()
        self.assertEqual(self.statuses(report),
                         {"rack-east": "available", "rack-north": "available", "rack-west": "available"})
        self.assertEqual(report["available_racks"], ["rack-east", "rack-north", "rack-west"])
        self.assertEqual(report["available_count"], 3)

        self.reserve("h-1", "plan-1", "rack-east", "piece-1")
        after = self.readback()
        self.assertEqual(after["racks"][0]["status"], "held")
        self.assertEqual(after["racks"][0]["hold_id"], "h-1")
        self.assertEqual(after["available_racks"], ["rack-north", "rack-west"])

    def test_closed_rack_and_approved_handoff_are_not_margin(self):
        self.dispatch("record-clay-piece-progress", {
            "fact_id": "close-west", "subject": "rack-west", "recorded_at": self.known - 10,
            "effective_at": self.known - 10,
            "state": {"kind": "slot", "open": False}, "expected_event": 0})
        report = self.readback()
        west = next(entry for entry in report["racks"] if entry["rack_id"] == "rack-west")
        self.assertEqual((west["status"], west["reason"]), ("unavailable", "slot_closed_or_mislabeled"))
        self.assertNotIn("rack-west", report["available_racks"])

        # An approved handoff books rack-north through the normal review path.
        self.plan("plan-book", "piece-3")
        self.dispatch("open-glaze-turnover", {"plan_id": "plan-book", "option_id": "bench-A+rack-north",
                                               "handoff": "book-review", "actor": "op-lin",
                                               "at": self.known + 200})
        self.dispatch("review-glaze-turnover", {"handoff": "book-review", "expected_sequence": 1,
                                                 "action": "approve", "actor": "op-mira",
                                                 "at": self.known + 201, "note": "复核通过"})
        booked = self.readback()
        north = next(entry for entry in booked["racks"] if entry["rack_id"] == "rack-north")
        self.assertEqual((north["status"], north["reason"]), ("booked", "approved_handoff_occupies_rack"))
        self.assertNotIn("rack-north", booked["available_racks"])

    def test_unconfirmed_piece_reads_no_margin_with_degraded_reason(self):
        report = self.readback(piece="piece-unknown")
        self.assertEqual(report["piece_status"], "unconfirmed")
        self.assertEqual(report["available_count"], 0)
        self.assertTrue(all(entry["reason"] == "ready_completion_unconfirmed" for entry in report["racks"]))

    def test_readback_guarantees_the_same_entry_can_schedule_every_listed_rack(self):
        proposal = self.plan("plan-guarantee", "piece-1")
        option_racks = {
            option["id"].split("+", 1)[1] for option in proposal["options"]
        }
        report = self.readback()
        self.assertEqual(set(report["available_racks"]), option_racks)
        # Every listed rack can actually be held through the same entry point.
        for index, rack_id in enumerate(report["available_racks"], 1):
            option = next(item for item in proposal["options"]
                          if item["id"].endswith("+" + rack_id))
            held = self.dispatch("reserve-rack-hold", {
                "hold_id": f"guarantee-{index}", "plan_id": "plan-guarantee",
                "option_id": option["id"], "rack_id": rack_id, "actor": "desk-lin",
                "at": self.known + 70, "shift_start": self.start, "shift_end": self.end})
            self.assertEqual(held["rack_id"], rack_id)
            self.dispatch("release-rack-hold", {"hold_id": f"guarantee-{index}",
                                                 "expected_sequence": 1, "actor": "desk-lin",
                                                 "at": self.known + 71, "reason": "腾架"})

    def test_pre_open_holds_free_margin_once_the_shift_has_opened(self):
        self.reserve("h-open", "plan-w", "rack-west", "piece-2")
        before = self.readback(known_at=self.start - 1)
        self.assertNotIn("rack-west", before["available_racks"])
        after = self.readback(known_at=self.start + 5)
        self.assertIn("rack-west", after["available_racks"])
        listed = self.dispatch("list-rack-holds", {"state": "expired"})
        self.assertEqual([item["hold_id"] for item in listed["holds"]], ["h-open"])


class HoldReservationTests(HoldWorkbench):
    def test_duplicate_request_retry_returns_the_same_hold_without_new_row(self):
        first = self.reserve("h-dup", "plan-1", "rack-east", "piece-1", request_id="req-1")
        again = self.reserve("h-dup", "plan-1", "rack-east", "piece-1", request_id="req-1")
        self.assertEqual(first, again)
        rows = self.dispatch("list-rack-holds", {})["holds"]
        self.assertEqual(len(rows), 1)
        audit = self.app.recent_actions(50)
        self.assertEqual(len([event for event in audit if event["action"] == "reserve-rack-hold"]), 1)

    def test_same_rack_cannot_carry_two_live_holds(self):
        self.reserve("h-a", "plan-1", "rack-east", "piece-1")
        with self.assertRaises(ServiceError) as failure:
            self.reserve("h-b", "plan-2", "rack-east", "piece-2")
        self.assertEqual(failure.exception.code, "rack_already_held")

    def test_one_piece_cannot_hold_two_racks_in_one_shift(self):
        self.reserve("h-a", "plan-1", "rack-east", "piece-1")
        with self.assertRaises(ServiceError) as failure:
            self.reserve("h-b", "plan-1b", "rack-west", "piece-1")
        self.assertEqual(failure.exception.code, "piece_already_held")

    def test_hold_requires_rack_to_belong_to_the_selected_option(self):
        self.plan("plan-x", "piece-1")
        with self.assertRaises(ServiceError) as failure:
            self.dispatch("reserve-rack-hold", {
                "hold_id": "bad", "plan_id": "plan-x", "option_id": "bench-A+rack-east",
                "rack_id": "rack-north", "actor": "desk-lin", "at": self.known + 50,
                "shift_start": self.start, "shift_end": self.end})
        self.assertEqual(failure.exception.code, "rack_not_in_option")

    def test_released_hold_frees_its_rack_and_identifier_is_closed(self):
        self.reserve("h-rel", "plan-1", "rack-east", "piece-1")
        self.dispatch("release-rack-hold", {"hold_id": "h-rel", "expected_sequence": 1,
                                            "actor": "desk-lin", "at": self.known + 120,
                                            "reason": "客人取消"})
        self.assertIn("rack-east", self.readback()["available_racks"])
        with self.assertRaises(ServiceError) as failure:
            self.reserve("h-rel", "plan-1", "rack-east", "piece-1", at=self.known + 130)
        self.assertEqual(failure.exception.code, "hold_closed")

    def test_expired_holds_are_swept_and_reported(self):
        self.reserve("h-exp", "plan-2", "rack-west", "piece-2")
        result = self.dispatch("sweep-expired-holds", {"at": self.start + 1})
        self.assertEqual(result["expired"], ["h-exp"])
        inspect = self.dispatch("inspect-rack-hold", {"hold_id": "h-exp"})
        self.assertEqual(inspect["state"], "expired")
        self.assertIn("rack-west", self.readback(known_at=self.start + 2)["available_racks"])

    def test_explicit_expiry_must_stay_inside_the_shift(self):
        with self.assertRaises(ServiceError) as failure:
            self.reserve("h-bad-exp", "plan-1", "rack-east", "piece-1", expires_at=self.end + 10)
        self.assertEqual(failure.exception.status, 422)


class RescheduleTests(HoldWorkbench):
    def test_reschedule_keeps_hold_identifier_and_records_reason(self):
        original = self.reserve("h-move", "plan-1", "rack-east", "piece-1")
        moved = self.dispatch("reschedule-rack-hold", {
            "hold_id": "h-move", "expected_sequence": 1, "target_rack_id": "rack-west",
            "actor": "desk-wei", "at": self.known + 150, "reason": "同架位冲突，同班次改排备架"})
        self.assertEqual(moved["hold_id"], "h-move")
        self.assertEqual(moved["rack_id"], "rack-west")
        self.assertEqual(moved["sequence"], 2)
        self.assertEqual(moved["state"], "reserved")
        self.assertEqual(moved["history"][-1]["action"], "reschedule")
        self.assertEqual(moved["history"][-1]["note"], "同架位冲突，同班次改排备架")
        self.assertEqual(moved["claim"]["subject"], "rack-west")
        self.assertNotEqual(moved["option_id"], original["option_id"])
        report = self.readback()
        self.assertIn("rack-east", report["available_racks"])
        self.assertNotIn("rack-west", report["available_racks"])

    def test_reschedule_rejects_an_occupied_target_and_stale_sequence(self):
        self.reserve("h-a", "plan-1", "rack-east", "piece-1")
        self.reserve("h-b", "plan-2", "rack-west", "piece-2")
        with self.assertRaises(ServiceError) as failure:
            self.dispatch("reschedule-rack-hold", {
                "hold_id": "h-a", "expected_sequence": 1, "target_rack_id": "rack-west",
                "actor": "desk-wei", "at": self.known + 160, "reason": "尝试占用"})
        self.assertEqual(failure.exception.code, "rack_already_held")
        with self.assertRaises(ServiceError) as failure:
            self.dispatch("reschedule-rack-hold", {
                "hold_id": "h-a", "expected_sequence": 9, "target_rack_id": "rack-north",
                "actor": "desk-wei", "at": self.known + 160, "reason": "旧序号"})
        self.assertEqual(failure.exception.code, "hold_moved")

    def test_reschedule_rejects_a_closed_target_and_keeps_the_original_hold(self):
        self.reserve("h-close", "plan-1", "rack-east", "piece-1")
        self.dispatch("record-clay-piece-progress", {
            "fact_id": "close-north", "subject": "rack-north",
            "recorded_at": self.known - 10, "effective_at": self.known - 10,
            "state": {"kind": "slot", "open": False}, "expected_event": 0})
        with self.assertRaises(ServiceError) as failure:
            self.dispatch("reschedule-rack-hold", {
                "hold_id": "h-close", "expected_sequence": 1, "target_rack_id": "rack-north",
                "actor": "desk-wei", "at": self.known + 160, "reason": "改到关闭架位"})
        self.assertEqual(failure.exception.code, "rack_not_eligible")
        unchanged = self.dispatch("inspect-rack-hold", {"hold_id": "h-close"})
        self.assertEqual((unchanged["rack_id"], unchanged["state"], unchanged["sequence"]),
                         ("rack-east", "reserved", 1))


class ContentionTests(HoldWorkbench):
    def setUp(self):
        super().setUp()
        self.small_feed = "tight-feed"
        rows = [
            row("bench-A", "bench", self.start + 1_200, self.start + 3_600),
            row("rack-east", "rack", self.start + 600, self.end),
            row("rack-west", "rack", self.start + 600, self.end),
        ]
        self.dispatch("stage-glaze-room-calendar", {"feed": self.small_feed, "rows": rows})
        self.dispatch("publish-glaze-room-calendar",
                      {"feed": self.small_feed, "expected_version": 1, "reason": "两架位班次"})
        self.plan("contend-1", "piece-1")
        self.plan("contend-2", "piece-2")

    def contend_call(self, contender_hold, contender_plan="contend-2", at=None, request_id=None):
        return self.dispatch("resolve-rack-contention", {
            "rack_id": "rack-east", "shift_start": self.start, "shift_end": self.end,
            "actor": "desk-chief", "at": at or self.known + 180, "reason": "两位前台同报一架位",
            "contender": {"hold_id": contender_hold, "plan_id": contender_plan,
                          "option_id": "bench-A+rack-east"}}, request_id)

    def _fresh_database(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "contention.sqlite3"
        self.app = Application(path, configure, ACTIONS, REPLAY_ACTIONS)
        rows = [
            row("bench-A", "bench", self.start + 1_200, self.start + 3_600),
            row("rack-east", "rack", self.start + 600, self.end),
            row("rack-west", "rack", self.start + 600, self.end),
        ]
        self.dispatch("stage-glaze-room-calendar", {"feed": "tight-feed", "rows": rows})
        self.dispatch("publish-glaze-room-calendar",
                      {"feed": "tight-feed", "expected_version": 0, "reason": "两架位班次"})
        for index, piece in enumerate(("piece-1", "piece-2"), 1):
            self.dispatch("record-clay-piece-progress", {
                "fact_id": f"ready-{index}", "subject": piece,
                "recorded_at": self.known - 50 + index, "effective_at": self.known - 50 + index,
                "state": {"kind": "piece", "status": "ready", "ready_at": self.known - 600},
                "expected_event": 0})
        self.plan("contend-1", "piece-1")
        self.plan("contend-2", "piece-2")

    def test_deterministic_award_is_independent_of_report_order(self):
        winners = set()
        for first in ("h-1", "h-2"):
            self._fresh_database()
            self.reserve(first, "contend-1" if first == "h-1" else "contend-2",
                         "rack-east", "piece-1" if first == "h-1" else "piece-2",
                         at=self.known + 100)
            second = "h-2" if first == "h-1" else "h-1"
            result = self.contend_call(second,
                                       "contend-2" if second == "h-2" else "contend-1")
            winners.add(result["winner"]["hold_id"])
        # Whichever desk reported first, the deterministic ruling is identical.
        self.assertEqual(winners, {"h-1"})

    def test_winner_keeps_original_rack_ten_minutes_earlier_loser_gets_backup_extra_review(self):
        self.reserve("h-1", "contend-1", "rack-east", "piece-1", at=self.known + 100)
        winner_before = self.dispatch("inspect-rack-hold", {"hold_id": "h-1"})
        result = self.contend_call("h-2")
        winner, loser = result["winner"], result["rescheduled"][0]
        self.assertEqual(winner["hold_id"], "h-1")
        self.assertEqual(winner["rack_id"], "rack-east")
        self.assertEqual(winner["evidence"]["earliest_collect"],
                         winner_before["evidence"]["earliest_collect"] - 600)
        self.assertEqual(winner["evidence"]["rack_start"],
                         winner_before["evidence"]["rack_start"] - 600)
        # The glazing bench reservation is untouched by the early award.
        self.assertEqual(winner["evidence"]["bench_start"],
                         winner_before["evidence"]["bench_start"])
        self.assertEqual(loser["hold_id"], "h-2")
        self.assertEqual(loser["rack_id"], "rack-west")
        self.assertTrue(loser["extra_review"])
        self.assertEqual(loser["state"], "contended")
        self.assertEqual(loser["history"][-1]["note"], "两位前台同报一架位")
        # Every rack still has at most one live hold.
        live = self.dispatch("list-rack-holds", {})["holds"]
        racks = [item["rack_id"] for item in live]
        self.assertEqual(len(racks), len(set(racks)))

    def test_contender_retry_is_idempotent_inside_the_ruling(self):
        self.reserve("h-1", "contend-1", "rack-east", "piece-1", at=self.known + 100)
        first = self.contend_call("h-2", request_id="ruling-1")
        again = self.contend_call("h-2", request_id="ruling-1")
        self.assertEqual(first, again)
        self.assertEqual(len(self.dispatch("list-rack-holds", {})["holds"]), 2)

    def test_loser_backup_requires_two_distinct_approvers(self):
        self.reserve("h-1", "contend-1", "rack-east", "piece-1", at=self.known + 100)
        result = self.contend_call("h-2")
        loser = result["rescheduled"][0]
        self.dispatch("open-glaze-turnover", {
            "plan_id": loser["plan_id"], "option_id": loser["option_id"],
            "handoff": "backup-review", "actor": "op-lin", "at": self.known + 190,
            "hold_id": loser["hold_id"]})
        first_pass = self.dispatch("review-glaze-turnover", {
            "handoff": "backup-review", "expected_sequence": 1, "action": "approve",
            "actor": "op-mira", "at": self.known + 191, "note": "备架第一次复核"})
        self.assertEqual(first_pass["state"], "in_review")
        self.assertEqual(first_pass["sequence"], 2)
        with self.assertRaises(ServiceError) as failure:
            self.dispatch("review-glaze-turnover", {
                "handoff": "backup-review", "expected_sequence": 2, "action": "approve",
                "actor": "op-mira", "at": self.known + 192, "note": "同一复核人"})
        self.assertEqual(failure.exception.code, "second_review_required")
        final = self.dispatch("review-glaze-turnover", {
            "handoff": "backup-review", "expected_sequence": 2, "action": "approve",
            "actor": "op-nora", "at": self.known + 193, "note": "备架第二次复核"})
        self.assertEqual(final["state"], "approved")
        hold = self.dispatch("inspect-rack-hold", {"hold_id": loser["hold_id"]})
        self.assertEqual(hold["state"], "confirmed")
        # Confirmed hold no longer counts as margin while the handoff occupies it.
        self.assertNotIn(loser["rack_id"], self.readback()["available_racks"])

    def test_contention_without_backup_rack_is_rejected(self):
        # Two parties target the same rack while the only alternative rack is closed,
        # so the same-shift reschedule has no eligible backup target.
        self.reserve("h-only", "contend-1", "rack-east", "piece-1", at=self.known + 100)
        self.dispatch("record-clay-piece-progress", {
            "fact_id": "close-backup", "subject": "rack-west", "recorded_at": self.known - 10,
            "effective_at": self.known - 10, "state": {"kind": "slot", "open": False},
            "expected_event": 0})
        with self.assertRaises(ServiceError) as failure:
            self.contend_call("h-2")
        self.assertEqual(failure.exception.code, "no_backup_rack")
        # The failed ruling leaves neither party's state half-written.
        self.assertEqual(
            self.dispatch("inspect-rack-hold", {"hold_id": "h-only"})["state"], "reserved")
        with self.assertRaises(ServiceError):
            self.dispatch("inspect-rack-hold", {"hold_id": "h-2"})


class ConcurrencyTests(HoldWorkbench):
    def test_32_parallel_requests_never_double_hold_and_meet_p95_budget(self):
        # A 100-slot room (50 benches and 50 racks) and 100 distinct pieces; two
        # front desks race for each rack, so exactly one request per rack wins.
        rows = [row(f"bench-{i:02d}", "bench", self.start + 1_200, self.start + 3_600)
                for i in range(50)]
        rows += [row(f"rack-{i:02d}", "rack", self.start + 600, self.end) for i in range(50)]
        self.dispatch("stage-glaze-room-calendar", {"feed": "bulk-feed", "rows": rows})
        self.dispatch("publish-glaze-room-calendar",
                      {"feed": "bulk-feed", "expected_version": 1, "reason": "百台面架位大班次"})
        for index in range(100):
            piece = f"piece-bulk-{index:03d}"
            self.dispatch("record-clay-piece-progress", {
                "fact_id": f"bulk-ready-{index:03d}", "subject": piece,
                "recorded_at": self.known - 500 + index,
                "effective_at": self.known - 500 + index,
                "state": {"kind": "piece", "status": "ready", "ready_at": self.known - 900},
                "expected_event": 0})
        proposals = {}
        chosen_racks = []
        for index in range(100):
            plan_id = f"bulk-plan-{index:03d}"
            proposal = self.plan(plan_id, f"piece-bulk-{index:03d}")
            option = proposal["options"][index % len(proposal["options"])]
            proposals[plan_id] = option["id"]
            chosen_racks.append(option["claims"][1]["subject"])
        # Rotate across every offered option so the 50 racks all see contention.
        self.assertEqual(len(set(chosen_racks)), len(proposal["options"]))
        self.assertLess(len(set(chosen_racks)), 100)

        def attempt(number):
            rack = chosen_racks[number]
            plan_id = f"bulk-plan-{number:03d}"
            started = time.perf_counter()
            try:
                self.dispatch("reserve-rack-hold", {
                    "hold_id": f"bulk-hold-{number:03d}", "plan_id": plan_id,
                    "option_id": proposals[plan_id], "rack_id": rack, "actor": "desk-bulk",
                    "at": self.known + 300 + number,
                    "shift_start": self.start, "shift_end": self.end},
                    request_id=f"bulk-req-{number:03d}")
                outcome = "ok"
            except ServiceError as exc:
                outcome = exc.code
            return outcome, (time.perf_counter() - started) * 1000

        with ThreadPoolExecutor(max_workers=32) as pool:
            results = list(pool.map(attempt, range(100)))
        statuses = [status for status, _ in results]
        unique_racks = len(set(chosen_racks))
        self.assertEqual(statuses.count("ok"), unique_racks)
        self.assertEqual(set(statuses), {"ok", "rack_already_held"})
        live = self.dispatch("list-rack-holds", {"limit": 100})["holds"]
        racks = [item["rack_id"] for item in live]
        self.assertEqual(len(racks), unique_racks)
        self.assertEqual(len(racks), len(set(racks)))
        latencies = sorted(duration for _, duration in results)
        p95 = latencies[int(0.95 * len(latencies)) - 1]
        self.assertLess(p95, 2_000, f"P95 latency {p95:.0f} ms exceeded 2 s budget")

    def test_parallel_retries_of_one_request_apply_once(self):
        self.plan("retry-plan", "piece-1")

        def retry(_):
            return self.app.dispatch("reserve-rack-hold", {
                "hold_id": "retry-hold", "plan_id": "retry-plan", "option_id": "bench-A+rack-east",
                "rack_id": "rack-east", "actor": "desk-lin", "at": self.known + 400,
                "shift_start": self.start, "shift_end": self.end}, request_id="retry-key")

        with ThreadPoolExecutor(max_workers=32) as pool:
            outcomes = list(pool.map(retry, range(32)))
        self.assertEqual({row["hold_id"] for row in self.dispatch("list-rack-holds", {})["holds"]},
                         {"retry-hold"})
        self.assertEqual({outcome[0]["state"] for outcome in outcomes}, {"reserved"})
        self.assertEqual(sum(not replayed for _, replayed in outcomes), 1)
