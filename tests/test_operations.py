"""Exercise timestamped operational facts and replayable change feeds."""
from service.domain import operations
from service.errors import ServiceError
from tests.test_domain_workflow import Workbench


class FactTests(Workbench):
    def test_repeated_fact_is_idempotent_and_payload_collision_rejected(self):
        first = self.run_step(2)
        self.assertEqual(first, self.run_step(2))
        with self.assertRaises(ServiceError) as failure:
            self.run_step(2, effective_at=self.k)
        self.assertEqual(failure.exception.code, "fact_conflict")

    def test_later_known_fact_is_excluded_from_past_as_of_view(self):
        self.run_step(2)
        self.run_step(5, effective_at=self.k - 2)
        with self.app.storage.connection() as db:
            before = operations.snapshot(db, self.k + 19, self.k + 50)
            after = operations.snapshot(db, self.k + 20, self.k + 50)
        self.assertEqual(before[self.subject].number, 1)
        self.assertEqual(after[self.subject].number, 2)

    def test_future_effective_change_is_excluded_until_service_time(self):
        self.run_step(2)
        self.run_step(5, effective_at=self.k + 90)
        with self.app.storage.connection() as db:
            before = operations.snapshot(db, self.k + 90, self.k + 89)
            after = operations.snapshot(db, self.k + 90, self.k + 90)
        self.assertEqual((before[self.subject].number, after[self.subject].number), (1, 2))

    def test_each_subject_uses_independent_compare_and_swap(self):
        self.run_step(2)
        with self.assertRaises(ServiceError) as failure:
            self.run_step(5, expected_event=0)
        self.assertEqual(failure.exception.code, "fact_moved")
        second = self.run_step(5, subject="neighbor", expected_event=0)
        self.assertEqual(second["event"], 2)
        with self.app.storage.connection() as db:
            first = operations.changes(db, {"after": 0, "limit": 1})
            page = operations.changes(db, {"after": first["next"], "limit": 1})
        self.assertTrue(first["more"])
        self.assertFalse(page["more"])
        self.assertEqual(page["facts"][0]["subject"], "neighbor")

    def test_reconciliation_uses_known_and_effective_time(self):
        self.run_step(2)
        self.run_step(5)
        result = self.app.dispatch("compare-live-facts", {"before_known_at": self.k, "after_known_at": self.k + 30,
                                                          "applies_at": self.k + 30})[0]
        self.assertEqual([(item["prior_event"], item["current_event"]) for item in result["changes"]], [(1, 2)])
