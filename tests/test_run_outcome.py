"""A run stopped only by the daily page budget, with no errors, is healthy; real partial runs are not."""
import json
import unittest

import contextlib
import io
from datetime import datetime
from pathlib import Path
from database.run_outcome import classify, exit_code, is_budget_noop, stopped_reason
from database.website_tracking import WebsiteRun


class RunOutcomeTests(unittest.TestCase):
    def test_budget_limited_is_distinguished_from_real_partial_failures(self):
        budget = {"status": "partial", "errors": 0, "rejected": 0, "stopped_reason": "discovery_budget_incomplete",
                  "observations": 90}
        self.assertEqual("budget_limited", classify(budget))
        self.assertEqual(0, exit_code(budget))
        for broken in ({**budget, "errors": 1}, {**budget, "rejected": 2},
                       {**budget, "stopped_reason": "WebsiteReadError"}, {**budget, "stopped_reason": None}):
            self.assertEqual("partial", classify(broken), broken)
            self.assertEqual(1, exit_code(broken))

    def test_other_outcomes_keep_their_exit_codes(self):
        self.assertEqual(0, exit_code({"status": "completed", "errors": 0}))
        for status in ("failed", "paused", "budget_exhausted"):
            self.assertEqual(1, exit_code({"status": status, "errors": 0}), status)
        self.assertEqual("partial", classify({"status": "completed", "errors": 3}))
        self.assertEqual("none", classify(None))

    def test_stored_rows_are_read_from_the_report_json(self):
        row = {"status": "partial", "errors": 0,
               "report": json.dumps({"stopped_reason": "discovery_budget_incomplete", "rejected": 0})}
        self.assertEqual("budget_limited", classify(row))
        row["report"] = json.dumps({"stopped_reason": "discovery_budget_incomplete", "rejected": 1})
        self.assertEqual("partial", classify(row))
        self.assertIsNone(stopped_reason("not json"))
        self.assertEqual("partial", classify({"status": "partial", "errors": 0, "report": "{broken"}))


class BudgetExhaustedNoopTests(unittest.TestCase):
    """A duplicate trigger that finds the day's budget spent by a completed run is not an outage."""
    spent = {"status": "budget_exhausted", "errors": 0, "stopped_reason": "daily_page_budget"}

    def test_noop_only_after_a_completed_run_today(self):
        self.assertEqual(0, exit_code(self.spent, completed_today=True))
        self.assertEqual(1, exit_code(self.spent, completed_today=False))
        self.assertEqual(1, exit_code(self.spent))

    def test_real_failures_still_exit_nonzero_even_after_a_completed_run(self):
        for broken in ({**self.spent, "errors": 1}, {**self.spent, "rejected": 1}, {**self.spent, "paused": True},
                       {**self.spent, "stopped_reason": "persistent_pause"},
                       {"status": "paused", "errors": 0}, {"status": "paused", "errors": 1, "stopped_reason": "source_refusal"},
                       {"status": "failed", "errors": 1}, {"status": "partial", "errors": 2}):
            self.assertEqual(1, exit_code(broken, completed_today=True), broken)
        self.assertFalse(is_budget_noop(None, True))

    def test_noop_logs_a_clear_message(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            exit_code(self.spent, completed_today=True)
        self.assertIn("healthy no-op", out.getvalue())


class CompletedRunTodayTests(unittest.TestCase):
    def setUp(self):
        from sqlalchemy import create_engine
        from database.website_tracking import WebsiteStore, create_website_tables
        self.engine = create_engine("sqlite://")
        create_website_tables(self.engine)
        self.store = WebsiteStore(self.engine)
        self.now = datetime(2026, 12, 2, 8, 15)

    def run_row(self, session_id, started, status, errors=0):
        run_id = self.store.start_run(session_id, started, "q", 3, 20)
        with self.store.sessions.begin() as session:
            row = session.get(WebsiteRun, run_id)
            row.status, row.errors = status, errors

    def test_only_a_clean_completed_run_from_today_counts(self):
        self.assertFalse(self.store.completed_run_today(self.now))
        self.run_row("a", datetime(2026, 12, 1, 23, 59), "completed")
        self.run_row("b", datetime(2026, 12, 2, 6, 0), "budget_exhausted")
        self.run_row("c", datetime(2026, 12, 2, 6, 5), "completed", errors=1)
        self.run_row("d", datetime(2026, 12, 2, 6, 6), "partial")
        self.assertFalse(self.store.completed_run_today(self.now))
        self.run_row("e", datetime(2026, 12, 2, 6, 13), "completed")
        self.assertTrue(self.store.completed_run_today(self.now))


class DailyWorkflowGateTests(unittest.TestCase):
    workflow = (Path(__file__).resolve().parent.parent / ".github/workflows/daily-collect.yml").read_text()

    def test_gate_covers_dispatch_and_has_a_force_escape(self):
        self.assertNotIn('!= "schedule"', self.workflow)
        self.assertRegex(self.workflow, r"force:\n(?:.*\n){2}\s+default: false\n\s+type: boolean")
        self.assertIn('"${FORCE}" == "true"', self.workflow)
        self.assertIn("verify only", self.workflow)  # verify runs do not count as today's collection


if __name__ == "__main__":
    unittest.main()
