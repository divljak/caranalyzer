"""A run stopped only by the daily page budget, with no errors, is healthy; real partial runs are not."""
import json
import unittest

import contextlib
import io
from datetime import datetime
from pathlib import Path
from database.run_outcome import (classify, exit_code, is_budget_noop, panel_problem, panel_report,
                                  stopped_reason)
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


class PanelProblemTests(unittest.TestCase):
    def failures(self, count):
        return [{'model_key': f'm-{i}', 'reason': 'dom_timeout'} for i in range(count)]

    def test_healthy_panels(self):
        for panel in (None, {},
                      {'status': 'completed', 'observed': 35, 'skipped_listings': [{'listing_id': '1'}]},
                      {'status': 'partial', 'observed': 32, 'failures': self.failures(3)},
                      {'status': 'completed', 'observed': 30, 'stopped_reason': 'daily_cap'},
                      {'status': 'completed', 'observed': 0, 'stopped_reason': None},
                      {'status': 'budget_exhausted', 'observed': 0, 'stopped_reason': 'panel_budget'},
                      {'status': 'skipped', 'stopped_reason': 'feed_paused'}):
            self.assertIsNone(panel_problem(panel), panel)

    def test_failed_or_cut_short_panels(self):
        for expected, panel in (
                ('unfinished', {'status': 'running'}),
                ('RuntimeError', {'status': 'failed', 'stopped_reason': 'RuntimeError'}),
                ('consecutive_failures', {'status': 'partial', 'stopped_reason': 'consecutive_failures'}),
                ('source_refusal', {'status': 'paused', 'stopped_reason': 'source_refusal'}),
                ('persistent_pause', {'status': 'paused', 'stopped_reason': 'persistent_pause'}),
                ('no_model_read', {'status': 'partial', 'observed': 0, 'failures': self.failures(1)}),
                ('too_many_model_failures', {'status': 'partial', 'observed': 31, 'failures': self.failures(4)})):
            self.assertEqual(expected, panel_problem(panel), panel)

    def test_any_unread_tracked_model_is_a_problem_when_coverage_is_recorded(self):
        missing = {'tracked': 35, 'read': 34, 'missing': ['vw-golf']}
        for panel in ({'status': 'completed', 'observed': 34, 'coverage': missing},
                      {'status': 'completed', 'observed': 34, 'stopped_reason': 'daily_cap', 'coverage': missing},
                      {'status': 'skipped', 'stopped_reason': 'nothing_owed', 'coverage': missing}):
            self.assertEqual('incomplete_coverage', panel_problem(panel), panel)
        self.assertIsNone(panel_problem({'status': 'completed', 'coverage': {'tracked': 35, 'read': 35, 'missing': []}}))

    def test_panel_is_read_from_the_stored_run_report(self):
        run = {'report': json.dumps({'market_panel': {'status': 'running'}})}
        self.assertEqual({'status': 'running'}, panel_report(run))
        for run in (None, {}, {'report': None}, {'report': 'source_refusal'}, {'report': '{broken'},
                    {'report': '{"stopped_reason": null}'}):
            self.assertIsNone(panel_report(run), run)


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
