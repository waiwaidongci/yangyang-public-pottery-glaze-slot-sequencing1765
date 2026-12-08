"""Check release integrity, quarantined rows and activation compare-and-swap."""
from service.domain import feeds
from service.errors import ServiceError
from tests.test_domain_workflow import Workbench


class FeedTests(Workbench):
    def test_first_bad_row_is_quarantined_with_one_based_position(self):
        staged = self.run_step(0)
        self.assertEqual(staged["accepted"], len(self.feed["rows"]) - 1)
        self.assertEqual([item["line"] for item in staged["quarantined"]], [len(self.feed["rows"])])
        self.assertEqual(self.run_step(0), staged)

    def test_duplicate_ids_fail_entire_feed(self):
        with self.assertRaises(ServiceError) as failure:
            self.run_step(0, rows=self.feed["rows"] + [self.feed["rows"][0]])
        self.assertEqual(failure.exception.code, "duplicate_id")
        with self.app.storage.connection() as db:
            self.assertEqual(feeds.rows(db, self.feed["feed"]), [])

    def test_feed_id_cannot_be_changed_by_a_different_payload(self):
        self.run_step(0)
        with self.assertRaises(ServiceError) as failure:
            self.run_step(0, rows=list(reversed(self.feed["rows"])))
        self.assertEqual(failure.exception.code, "feed_conflict")

    def test_version_guard_and_restore_keep_publication_history(self):
        self.start()
        self.run_step(0, feed="next-feed")
        with self.assertRaises(ServiceError) as failure:
            self.run_step(1, feed="next-feed")
        self.assertEqual(failure.exception.code, "publication_moved")
        self.assertEqual(self.run_step(1, feed="next-feed", expected_version=1)["version"], 2)
        self.assertEqual(self.run_step(1, expected_version=2)["version"], 3)
        with self.app.storage.connection() as db:
            history = feeds.history(db, {})["releases"]
        self.assertEqual([entry["version"] for entry in history], [3, 2, 1])
        self.assertEqual([entry["feed"] for entry in history], [self.feed["feed"], "next-feed", self.feed["feed"]])

    def test_validation_rejects_untyped_ambiguous_payloads(self):
        with self.assertRaises(ValueError):
            feeds.number(True, "slot", 0, 2)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            feeds.tags(["US", "us"], "zones", 5)
        with self.assertRaisesRegex(ValueError, "unsupported fields"):
            feeds.fields({"x": "wrong"}, ("label",))
