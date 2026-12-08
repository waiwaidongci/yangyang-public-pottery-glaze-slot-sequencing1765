"""Verify actual upstream completion and concrete studio turnover reservations."""
from service.domain import pottery_turnover
from service.domain.operations import Fact
from tests.test_domain_workflow import Workbench


class TurnoverTests(Workbench):
    def setUp(self):
        super().setUp()
        self.bench, self.rack, self.narrow = [pottery_turnover.normalize(row) for row in self.feed["rows"][:-1]]
        self.query = pottery_turnover.query({name: self.plan[name] for name in pottery_turnover.REQUIRED})
        self.begin, self.end = self.plan["start_at"], self.plan["end_at"]

    def test_turnover_delays_bench_to_align_with_rack_arrival(self):
        order = pottery_turnover.timeline(self.bench, self.rack, self.query, self.k, self.begin, self.end)
        self.assertEqual(order["bench_start"], self.rack["start_at"] - 350)
        self.assertEqual(order["rack_start"], self.rack["start_at"])
        self.assertEqual(order["transfer_seconds"], 120)
        self.assertEqual(order["earliest_collect"] - order["rack_start"], 360)

    def test_no_actual_completion_removes_all_candidates(self):
        blocks = [self.bench, self.rack]
        result, details = pottery_turnover.propose(blocks, self.query, {}, self.begin, self.end, [])
        self.assertEqual(result, [])
        self.assertEqual(details, {self.subject: "ready_completion_unconfirmed"})

    def test_future_completion_data_is_a_degraded_run(self):
        fake = Fact(1, self.subject, self.k - 1, self.k - 1, {"kind": "piece", "status": "ready", "ready_at": self.k})
        options, reasons = pottery_turnover.propose([self.bench, self.rack], self.query, {self.subject: fake}, self.begin, self.end, [])
        self.assertEqual(options, [])
        self.assertEqual(reasons[self.subject], "completion_timestamp_in_future")

    def test_small_rack_cannot_host_a_wider_piece(self):
        self.assertEqual(pottery_turnover.eligible(self.narrow, self.query, None, self.begin, self.end), "ware_too_large")

    def test_dry_minimum_must_fit_before_rack_slot_closes(self):
        cut = self.rack | {"end_at": self.rack["start_at"] + self.query["dry_minimum"] - 1}
        self.assertIsNone(pottery_turnover.timeline(self.bench, cut, self.query, self.k, self.begin, self.end))

    def test_execution_reserves_actual_intervals_for_three_resources(self):
        self.start()
        option = self.run_step(3)["options"][0]
        times = option["evidence"]
        by_subject = {item["subject"]: item for item in option["claims"]}
        self.assertEqual(set(by_subject), {self.subject, self.bench["id"], self.rack["id"]})
        self.assertEqual(by_subject[self.bench["id"]]["end_at"], times["bench_done"] + self.bench["buffer"])
        self.assertEqual(by_subject[self.rack["id"]]["end_at"], times["latest_collect"])
