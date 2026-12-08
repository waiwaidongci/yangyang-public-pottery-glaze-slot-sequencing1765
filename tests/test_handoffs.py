"""Check repairable handoff transitions, reviewers and allocation audit."""
from service.domain import handoffs
from service.errors import ServiceError
from tests.test_domain_workflow import Workbench


class HandoffTests(Workbench):
    def setUp(self):
        super().setUp()
        self.start()
        self.run_step(3)
        self.run_step(4)

    def test_another_operator_is_required_for_approval(self):
        with self.assertRaises(ServiceError) as failure:
            self.approval(actor=self.steps[4]["data"]["actor"])
        self.assertEqual(failure.exception.code, "second_review_required")
        self.assertEqual(self.approval()["state"], "approved")

    def test_identical_transition_retry_retains_unique_audit_entry(self):
        approved = self.approval()
        self.assertEqual(self.approval(), approved)
        with self.app.storage.connection() as db:
            shown = handoffs.detail(db, {"handoff": approved["id"]})
        self.assertEqual([event["action"] for event in shown["history"]], ["open", "approve"])

    def test_early_completion_keeps_approved_claims_unchanged(self):
        self.approval()
        with self.assertRaises(ServiceError) as failure:
            self.approval(action="complete", expected_sequence=2)
        self.assertEqual(failure.exception.code, "completion_early")
        with self.app.storage.connection() as db:
            self.assertEqual(handoffs.get(db, "first-review")["state"], "approved")

    def test_stale_review_sequence_cannot_override_approval(self):
        self.approval()
        with self.assertRaises(ServiceError) as error:
            self.approval(action="reject")
        self.assertEqual(error.exception.code, "handoff_moved")

    def test_inbox_tracks_state_and_releases_cancelled_allocations(self):
        with self.app.storage.connection() as db:
            self.assertEqual([item["id"] for item in handoffs.inbox(db, {})["handoffs"]], ["first-review"])
        self.approval()
        self.approval(action="cancel", expected_sequence=2)
        with self.app.storage.connection() as db:
            occupied = handoffs.occupied(db, self.plan["start_at"], self.plan["end_at"])
            state = handoffs.inbox(db, {"state": "cancelled"})
        self.assertEqual(occupied, [])
        self.assertEqual([item["id"] for item in state["handoffs"]], ["first-review"])
