"""Daily market panel: one first-page search per tracked model. Off unless explicitly switched on.

Rules (same as the existing collector, enforced in MarketPanelStore.reserve_panel):
- every visit is counted before navigation, at least 15 s apart, under a hard daily cap;
- a refusal (403/429/challenge -> WebsiteBlocked) pauses ALL website checks for 24 h and stops
  the run at once; a pause already in force means no visit at all;
- timed-out models get at most one delayed retry after all first reads, only when a fallback visit
  remains for every unread model; other read failures are not retried;
- three failed models in a row stop the run;
- an ad the database rejects is logged and skipped, never its model or the run;
- a same-day rerun (the fallback) visits only the models that were not read yet.
Browser and clock are injected so tests never visit OLX.
"""
from datetime import datetime, timezone
from itertools import chain
import logging
import time

from selenium.common.exceptions import WebDriverException
from sqlalchemy.exc import SQLAlchemyError

from database.db_manager import BAD_ROW_ERRORS, db_error_reason
from database.market_panel import PanelBudgetExhausted, panel_search_url
from database.website_tracking import SourcePaused
from scrapers.olx_website_collector import (TIMEOUT_ERRORS, WebsiteBlocked, WebsiteDOMTimeout, WebsiteReadError,
                                            parse_search, recover)
from scrapers.vehicle_specs import engine_token, parse_specs

MAX_CONSECUTIVE_FAILURES = 3
# Pause on a fresh, idle Chromium before a timed-out model is read once more.
PAGE_RETRY_DELAY = 60

log = logging.getLogger(__name__)


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def rotated(models, day):
    """Start at a different model each day, so a budget or failure stop does not always skip the same ones."""
    models = list(models)
    if not models:
        return models
    shift = day.toordinal() % len(models)
    return models[shift:] + models[:shift]


def card_specs(item):
    """Title specs; the card's own fuel label fills in when the title does not name one."""
    specs = parse_specs(item.get('title'), None)
    if specs['fuel'] is None and item.get('fuel_type'):
        specs['fuel'] = item['fuel_type']
        specs['engine_token'] = engine_token(specs['engine_liters'], specs['engine_family'], specs['fuel'])
        specs['source'] = specs['source'] or 'title'
    return specs


def failure_reason(exc):
    if isinstance(exc, WebsiteDOMTimeout):
        return 'dom_timeout'
    return 'browser_error' if isinstance(exc, WebDriverException) else 'read_error'


def store_page(db, store, model, url, page, observed_at, report):
    """Upsert one result page ad by ad; returns the ids that could not be stored."""
    unstored = set()
    for item in page['listings']:
        item['source_query'] = url
        stored = False
        try:
            db.upsert_verified_listing(item, observed_at=observed_at)
            stored = True
            report['listings_upserted'] += 1
            store.note_listed(item['listing_id'], observed_at)
            store.upsert_specs(item['listing_id'], card_specs(item), observed_at)
        except BAD_ROW_ERRORS as exc:  # this ad only; its session is already rolled back
            reason = db_error_reason(exc)
            log.warning('Panel ad %s (%s) skipped: %s', item['listing_id'], model.key, reason)
            report['skipped_listings'].append(
                {'model_key': model.key, 'listing_id': item['listing_id'], 'reason': reason})
            if not stored:
                unstored.add(item['listing_id'])
    return unstored


def mostly_unstored(unstored, listings):
    """Most of a page rejected is a systematic problem, not one bad ad."""
    return len(unstored) >= 2 and len(unstored) * 2 > len(listings)


def retry_allowance(store, budget, pending, now):
    """Spare visits after reserving one fallback read for every model still missing."""
    left = min(budget.panel_visits - store.panel_used(now), budget.daily_request_cap - store.requests_used(now))
    return max(0, left - pending)


def collect_panel(db, store, browser, config, *, run_id=None, now=utcnow, sleep=time.sleep,
                  retry_delay=PAGE_RETRY_DELAY):
    budget = config.budget
    configured = [m for m in config.models if m.configured]
    report = {'status': 'running', 'attempted': 0, 'retries': 0, 'observed': 0, 'new_listings': 0, 'dropped': 0,
              'listings_upserted': 0, 'failures': [], 'models': [], 'stopped_reason': None,
              'skipped_listings': [], 'already_observed': [], 'not_attempted': [],
              'skipped_unconfigured': config.missing_olx_params(), 'budget': budget.breakdown(),
              'sale_inference': False}
    consecutive = 0
    pending, tried, current = list(configured), set(), None

    def model_failed(model, reason, exception, **details):
        """One model's reason; True when too many in a row mean the run must stop."""
        nonlocal consecutive
        report['failures'] = [f for f in report['failures'] if f['model_key'] != model.key]
        report['failures'].append({'model_key': model.key, 'reason': reason, 'exception': exception, **details})
        log.warning('Panel model %s failed: %s (%s)', model.key, reason, exception)
        consecutive += 1
        if consecutive >= MAX_CONSECUTIVE_FAILURES:
            report['stopped_reason'] = 'consecutive_failures'
            return True
        return False

    try:
        today = now().date()
        done = store.observed_models(today)
        report['already_observed'] = [m.key for m in configured if m.key in done]
        pending = [m for m in rotated(configured, today) if m.key not in done]
        retry_models = []
        # chain enters the retry queue only after every first read, when the actual misses are known.
        for model in chain(pending, retry_models):
            retry = model.key in tried
            if retry:
                missing = len(pending) - report['observed']
                if not retry_allowance(store, budget, missing, now()):
                    break
                if not report['retries']:
                    consecutive = 0  # start a new pass; do not count the same model twice in a streak
                log.warning('Panel model %s timed out; retrying once after the first pass', model.key)
                sleep(retry_delay)
            elif report['attempted'] >= budget.panel_searches:
                report['stopped_reason'] = 'panel_budget'
                break
            current = model.key
            url = panel_search_url(model.olx_params)
            wait = store.reserve_panel(now(), budget.panel_visits, budget.daily_request_cap, budget.delay_seconds)
            if retry:
                report['retries'] += 1
            else:
                report['attempted'] += 1
                tried.add(model.key)
            if wait:
                sleep(wait)
            try:
                page = parse_search(browser.read(url, 'search'), 1, url)
            except WebsiteBlocked:
                raise
            except (WebsiteReadError, *TIMEOUT_ERRORS) as exc:
                if isinstance(exc, TIMEOUT_ERRORS):
                    recover(browser)
                    if not retry:
                        retry_models.append(model)
                details = {'message': str(exc)[:200], 'attempts': 2 if retry else 1,
                           **(getattr(exc, 'diagnostics', None) or {})}
                if model_failed(model, failure_reason(exc), type(exc).__name__, **details):
                    break
                continue
            observed_at = now()
            try:
                known = store.first_seen([item['listing_id'] for item in page['listings']])
                unstored = store_page(db, store, model, url, page, observed_at, report)
                if mostly_unstored(unstored, page['listings']):
                    if model_failed(model, 'db_error', 'MostAdsRejected',
                                    rejected_ads=len(unstored), page_ads=len(page['listings'])):
                        break
                    continue
                summary = store.record_observation(model, observed_at, run_id, url, page, known,
                                                   unstored=unstored)
            except BAD_ROW_ERRORS as exc:  # the model's own summary rows were rejected
                if model_failed(model, 'db_error', type(exc).__name__, message=db_error_reason(exc)):
                    break
                continue
            consecutive = 0
            report['failures'] = [f for f in report['failures'] if f['model_key'] != model.key]
            summary['rejected_cards'] = page['rejected']
            report['models'].append(summary)
            report['observed'] += 1
            report['new_listings'] += summary['new_listings'] or 0
            report['dropped'] += summary['dropped']
        report['status'] = 'completed' if not report['failures'] else 'partial'
    except WebsiteBlocked as exc:
        # Same as the feed: a refusal pauses every website check for 24 h; nothing else runs today.
        report['failures'].append({'model_key': current, 'reason': 'source_refusal', 'exception': type(exc).__name__,
                                   **(getattr(exc, 'diagnostics', None) or {})})
        store.pause(now())
        report.update(status='paused', stopped_reason='source_refusal')
    except SourcePaused:
        report.update(status='paused', stopped_reason='persistent_pause')
    except PanelBudgetExhausted as exc:
        report.update(status='budget_exhausted' if not report['observed'] else 'completed',
                      stopped_reason='daily_cap' if 'cap' in str(exc) else 'panel_budget')
    except SQLAlchemyError as exc:  # connection or schema trouble: no later write can be trusted
        reason = db_error_reason(exc)
        log.warning('Panel stopped at model %s: %s', current, reason)
        report['failures'].append({'model_key': current, 'reason': 'db_error', 'exception': type(exc).__name__,
                                   'message': reason})
        report.update(status='failed', stopped_reason=type(exc).__name__)
    if report['stopped_reason'] is None and len(pending) > report['attempted']:
        report['stopped_reason'] = 'panel_budget'
    report['not_attempted'] = [{'model_key': m.key, 'reason': report['stopped_reason']}
                               for m in pending if m.key not in tried]
    if report['not_attempted']:
        log.warning('Panel did not reach %s model(s): %s', len(report['not_attempted']), report['stopped_reason'])
    report['finished_at'] = now().isoformat() + 'Z'
    return report
