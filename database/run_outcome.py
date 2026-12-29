"""One reading of a collector run's outcome, shared by the exit codes, the bot, the digest and health.

The stored ``status`` stays exactly as the collector writes it (``partial`` still means "not all
discovery pages were read"), so nothing that reads the table changes meaning. What changes is how a
run is *judged*: a run that stopped only because the day's search-page budget was used up, with no
errors and no rejected pages, is ``budget_limited``. That is expected and healthy, so it exits 0 and
is shown as OK. A run with errors, rejected pages or an exception is still a real ``partial``.
"""

import json

BUDGET_LIMITED_REASONS = frozenset({"discovery_budget_incomplete"})
HEALTHY = frozenset({"ok", "budget_limited"})
# Market panel: this many single failed models in one run are tolerated (the run stays green).
PANEL_TOLERATED_MODEL_FAILURES = 3


def stopped_reason(report):
    """``stopped_reason`` from a run's stored report (JSON text or dict); None if unreadable."""
    if isinstance(report, dict):
        return report.get("stopped_reason")
    if not isinstance(report, str) or not report.lstrip().startswith("{"):
        return None
    try:
        data = json.loads(report)
    except ValueError:
        return None
    return data.get("stopped_reason") if isinstance(data, dict) else None


def _count(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def panel_report(run):
    """The market panel summary stored in a run's report; None when the run had no panel."""
    report = (run or {}).get("report")
    if isinstance(report, str):
        if not report.lstrip().startswith("{"):
            return None
        try:
            report = json.loads(report)
        except ValueError:
            return None
    panel = report.get("market_panel") if isinstance(report, dict) else None
    return panel if isinstance(panel, dict) else None


def panel_problem(panel):
    """Why a market panel run counts as failed, or None when it is healthy (or there was none).

    Failed: it did not finish, raised, was paused or refused, stopped after failures in a row, read no
    model while some failed, more than PANEL_TOLERATED_MODEL_FAILURES models failed, or any tracked
    model is still unread today (``coverage``, recorded by the collector). Not failed: skipped ads, a
    feed that was already paused (the feed result reports that itself) and, for reports without
    ``coverage``, up to that many failed models or a planned budget stop.
    """
    if not panel:
        return None
    status = str(panel.get("status") or "").lower()
    reason = panel.get("stopped_reason")
    if status == "running":
        return "unfinished"
    if status == "skipped" and reason == "feed_paused":
        return None
    if status in {"failed", "paused"} or reason == "consecutive_failures":
        return str(reason or status)
    failed = {f.get("model_key") for f in panel.get("failures") or [] if isinstance(f, dict)}
    if failed and not _count(panel.get("observed")):
        return "no_model_read"
    if len(failed) > PANEL_TOLERATED_MODEL_FAILURES:
        return "too_many_model_failures"
    coverage = panel.get("coverage")
    if isinstance(coverage, dict) and coverage.get("missing"):
        return "incomplete_coverage"
    return None


def classify(run):
    """Return ok | budget_limited | partial | failed | paused | budget_exhausted | running | none."""
    if not run:
        return "none"
    status = str(run.get("status") or "").lower()
    errors = _count(run.get("errors"))
    rejected = _count(run.get("rejected"))
    if isinstance(run.get("report"), (str, dict)):
        report = run["report"]
        reason = stopped_reason(report)
        if isinstance(report, str) and report.lstrip().startswith("{"):
            try:
                rejected = rejected or _count(json.loads(report).get("rejected"))
            except ValueError:
                pass
    else:
        reason = run.get("stopped_reason")
    if status == "completed":
        return "ok" if not errors else "partial"
    if status == "partial" and not errors and not rejected and reason in BUDGET_LIMITED_REASONS:
        return "budget_limited"
    if status in {"partial", "failed", "paused", "budget_exhausted", "running"}:
        return status
    return status or "none"


def is_healthy(run):
    return classify(run) in HEALTHY


def is_budget_noop(report, completed_today=False):
    """A ``budget_exhausted`` run with no errors, not paused, after a completed run used today's budget.

    Without a prior completed run today, ``budget_exhausted`` stays unexpected (a real failure).
    """
    if not report or not completed_today:
        return False
    return (str(report.get("status") or "").lower() == "budget_exhausted"
            and not _count(report.get("errors")) and not _count(report.get("rejected"))
            and not report.get("paused") and stopped_reason(report) != "persistent_pause")


def exit_code(report, completed_today=False):
    """Process exit code for a finished collector run: 0 for a clean, budget-limited or no-op run.

    ``completed_today`` says a ``completed`` run already used today's budget; a duplicate trigger
    that finds the budget spent is then a healthy no-op rather than an alert.
    """
    if is_budget_noop(report, completed_today):
        print("Daily budget already used by a completed run today; nothing to do (healthy no-op).")
        return 0
    return 0 if is_healthy(report) else 1
