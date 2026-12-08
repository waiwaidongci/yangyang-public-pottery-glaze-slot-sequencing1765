"""Replay actual approval, held capacity and live-fact changes through Application."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError


class Workbench(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "work.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        self.steps = json.loads((Path(__file__).resolve().parents[1] / "fixtures/demo.json").read_text())
        self.feed = deepcopy(self.steps[0]["data"])
        self.plan = deepcopy(self.steps[3]["data"])
        self.k = self.plan["known_at"]
        self.initial = deepcopy(self.steps[2]["data"])
        self.subject = self.initial["subject"]

    def run_step(self, offset, **changes):
        step = self.steps[offset]
        return self.app.dispatch(step["action"], step["data"] | changes)[0]

    def start(self):
        for index in range(3):
            self.run_step(index)

    def approval(self, **changes):
        return self.run_step(7, **changes)


class MainWorkflowTests(Workbench):
    def test_source_quarantine_then_live_fact_hold_then_restore(self):
        self.start()
        self.run_step(3)
        self.run_step(4)
        self.run_step(5)
        self.assertEqual(self.run_step(6)["validity"], "no_longer_recommended")
        with self.assertRaises(ServiceError) as failure:
            self.approval()
        self.assertEqual(failure.exception.status, 409)
        self.assertEqual(self.run_step(8)["status"], "no_match")
        for offset in range(9, 13):
            self.run_step(offset)
        restored = self.run_step(13)
        self.assertEqual(restored["state"], "completed")
        self.assertEqual(restored["option"]["facts"][self.subject], 3)

    def test_loaded_saved_plan_and_fact_after_process_restart(self):
        self.start()
        candidate = self.run_step(3)
        self.run_step(4)
        restored = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        proposal = restored.dispatch("inspect-proposal", {"plan_id": candidate["plan_id"]})[0]
        shown = restored.dispatch("inspect-handoff", {"handoff": "first-review"})[0]
        self.assertEqual(proposal["options"], candidate["options"])
        self.assertEqual(shown["option"], candidate["options"][0])
        self.assertEqual(shown["option"]["facts"], {self.subject: 1})

    def test_reject_and_refresh_do_not_modify_previously_saved_evidence(self):
        self.start()
        first = self.run_step(3)
        self.run_step(4)
        self.approval(action="reject")
        self.run_step(5)
        original = self.app.dispatch("inspect-proposal", {"plan_id": first["plan_id"]})[0]
        self.assertEqual(original["options"], first["options"])

    def test_cancelled_claim_releases_conflicting_resource(self):
        self.start()
        self.run_step(3)
        self.run_step(3, plan_id="other-match")
        self.run_step(4)
        self.run_step(4, plan_id="other-match", handoff="other-review")
        self.approval()
        with self.assertRaises(ServiceError) as failure:
            self.approval(handoff="other-review")
        self.assertEqual(failure.exception.code, "capacity_taken")
        self.approval(action="cancel", expected_sequence=2)
        self.assertEqual(self.approval(handoff="other-review")["state"], "approved")

    def test_new_feed_version_breaks_commit_even_with_same_payload(self):
        self.start()
        self.run_step(3)
        self.run_step(4)
        self.run_step(0, feed="afternoon-feed")
        self.run_step(1, feed="afternoon-feed", expected_version=1)
        with self.assertRaises(ServiceError) as failure:
            self.approval()
        self.assertEqual(failure.exception.code, "feed_changed")
