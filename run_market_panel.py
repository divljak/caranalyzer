"""Daily market panel: one first-page search per tracked model. Off unless explicitly switched on.

Rules (same as the existing collector, enforced in MarketPanelStore.reserve_panel):
- every visit is counted before navigation, at least 15 s apart, under a hard daily cap;
- a refusal (403/429/challenge -> WebsiteBlocked) pauses ALL website checks for 24 h and stops
  the run at once; a pause already in force means no visit at all;
- read failures never retry the same model; three in a row stop the panel for the day.
Browser and clock are injected so tests never visit OLX.
"""
from datetime import datetime, timezone
import time

from selenium.common.exceptions import WebDriverException
from sqlalchemy.exc import SQLAlchemyError

from database.market_panel import PanelBudgetExhausted, panel_search_url
from database.website_tracking import SourcePaused
from scrapers.olx_website_collector import WebsiteBlocked, WebsiteDOMTimeout, WebsiteReadError, parse_search
from scrapers.vehicle_specs import engine_token, parse_specs

MAX_CONSECUTIVE_FAILURES = 3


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


def collect_panel(db, store, browser, config, *, run_id=None, now=utcnow, sleep=time.sleep):
    budget = config.budget
    configured = [m for m in config.models if m.configured]
    report = {'status': 'running', 'attempted': 0, 'observed': 0, 'new_listings': 0, 'dropped': 0,
              'listings_upserted': 0, 'failures': [], 'models': [], 'stopped_reason': None,
              'skipped_unconfigured': config.missing_olx_params(), 'budget': budget.breakdown(),
              'sale_inference': False}
    consecutive = 0
    try:
        for model in rotated(configured, now().date()):
            if report['attempted'] >= budget.panel_searches:
                report['stopped_reason'] = 'panel_budget'
                break
            url = panel_search_url(model.olx_params)
            wait = store.reserve_panel(now(), budget.panel_searches, budget.daily_request_cap, budget.delay_seconds)
            report['attempted'] += 1
            if wait:
                sleep(wait)
            try:
                page = parse_search(browser.read(url, 'search'), 1, url)
            except WebsiteBlocked:
                raise
            except (WebsiteReadError, WebsiteDOMTimeout, WebDriverException) as exc:
                consecutive += 1
                record = {'model_key': model.key, 'exception': type(exc).__name__, 'message': str(exc)[:200]}
                record.update(getattr(exc, 'diagnostics', None) or {})
                report['failures'].append(record)
                if consecutive >= MAX_CONSECUTIVE_FAILURES:
                    report['stopped_reason'] = 'consecutive_failures'
                    break
                restart = getattr(browser, 'restart', None)
                if restart and isinstance(exc, (WebsiteDOMTimeout, WebDriverException)):
                    restart()
                continue
            consecutive = 0
            observed_at = now()
            ids = [item['listing_id'] for item in page['listings']]
            known = store.first_seen(ids)
            for item in page['listings']:
                item['source_query'] = url
                db.upsert_verified_listing(item, observed_at=observed_at)
                store.note_listed(item['listing_id'], observed_at)
                store.upsert_specs(item['listing_id'], card_specs(item), observed_at)
                report['listings_upserted'] += 1
            summary = store.record_observation(model, observed_at, run_id, url, page, known)
            summary['rejected_cards'] = page['rejected']
            report['models'].append(summary)
            report['observed'] += 1
            report['new_listings'] += summary['new_listings'] or 0
            report['dropped'] += summary['dropped']
        report['status'] = 'completed' if not report['failures'] else 'partial'
    except WebsiteBlocked as exc:
        # Same as the feed: a refusal pauses every website check for 24 h; nothing else runs today.
        report['failures'].append({'exception': type(exc).__name__, **(getattr(exc, 'diagnostics', None) or {})})
        store.pause(now())
        report.update(status='paused', stopped_reason='source_refusal')
    except SourcePaused:
        report.update(status='paused', stopped_reason='persistent_pause')
    except PanelBudgetExhausted as exc:
        report.update(status='budget_exhausted' if not report['observed'] else 'completed',
                      stopped_reason='daily_cap' if 'cap' in str(exc) else 'panel_budget')
    except SQLAlchemyError as exc:
        report['failures'].append({'exception': type(exc).__name__})
        report.update(status='failed', stopped_reason=type(exc).__name__)
    if report['stopped_reason'] is None and len(configured) > report['attempted']:
        report['stopped_reason'] = 'panel_budget'
    report['finished_at'] = now().isoformat() + 'Z'
    return report
