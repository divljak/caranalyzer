"""Weekly brand stock: one light API search per OLX car brand. Off unless the weekly workflow runs it.

Rules (same as the market panel and the feed, enforced in BrandStockStore.reserve_brand):
- every request is counted before it is sent, at least 15 s apart, under a hard cap per run/day (150);
- a refusal (403/429/challenge -> WebsiteBlocked) pauses ALL website checks for 24 h and stops the run at
  once; a pause already in force means no request at all;
- a read failure never retries the same brand; three in a row stop the run;
- every brand is stored as soon as it is read, so a stopped run keeps what it got, and brands already
  observed today are skipped on a rerun (their row would only be rewritten).
Client, clock and sleep are injected so tests never visit OLX.
"""
from datetime import timezone
import time

from sqlalchemy.exc import SQLAlchemyError

from database.brand_stock import (MAX_BRAND_REQUESTS, MIN_DELAY_SECONDS, BrandBudgetExhausted, load_cached_brands,
                                  rotated, utcnow)
from database.website_tracking import SourcePaused
from scrapers.olx_website_collector import WebsiteBlocked, WebsiteReadError

MAX_CONSECUTIVE_FAILURES = 3


def collect_brand_stock(store, client, *, max_requests=MAX_BRAND_REQUESTS, delay_seconds=MIN_DELAY_SECONDS,
                        fallback_brands=None, now=utcnow, sleep=time.sleep):
    if not 0 < max_requests <= MAX_BRAND_REQUESTS:
        raise ValueError(f'max_requests must be 1-{MAX_BRAND_REQUESTS}')
    report = {'status': 'running', 'requests_used': 0, 'observed': 0, 'skipped_already_observed': 0,
              'brands_planned': 0, 'failures': [], 'stopped_reason': None, 'brand_list_source': None,
              'budget': {'max_requests': max_requests, 'delay_seconds': delay_seconds}, 'total_ads': 0}

    def request(call, *args):
        """One counted, spaced request. Raises the collector's own exceptions unchanged."""
        wait = store.reserve_brand(now(), max_requests, delay_seconds)
        report['requests_used'] += 1
        if wait:
            sleep(wait)
        return call(*args)

    consecutive = 0
    try:
        # 1. Brand list: live (1 request), or the committed cache when it cannot be read. Never a reason to stop.
        try:
            brands = request(client.brand_list)
            report['brand_list_source'] = 'live'
        except WebsiteBlocked:
            raise
        except WebsiteReadError as exc:
            report['failures'].append({'phase': 'brand_list', 'exception': type(exc).__name__, 'message': str(exc)[:200]})
            brands = list(fallback_brands) if fallback_brands is not None else load_cached_brands()
            report['brand_list_source'] = 'cache'
        today = now().date()
        done = store.observed_brand_ids(today)
        todo = [b for b in rotated(brands, today) if b['id'] not in done]
        report['brands_planned'] = len(todo)
        report['skipped_already_observed'] = len(brands) - len(todo)
        # 2. One search per brand.
        for brand in todo:
            try:
                total = request(client.brand_total, brand['id'])
            except WebsiteBlocked:
                raise
            except WebsiteReadError as exc:
                consecutive += 1
                report['failures'].append({'brand_id': brand['id'], 'exception': type(exc).__name__,
                                           'message': str(exc)[:200]})
                if consecutive >= MAX_CONSECUTIVE_FAILURES:
                    report['stopped_reason'] = 'consecutive_failures'
                    break
                continue
            consecutive = 0
            collected_at = now()
            store.record_total(collected_at.date(), brand['id'], brand['name'], total,
                               collected_at.replace(tzinfo=timezone.utc))
            report['observed'] += 1
            report['total_ads'] += total
        report['status'] = 'completed' if not report['failures'] and report['stopped_reason'] is None else 'partial'
    except WebsiteBlocked as exc:
        # Same as the feed: a refusal pauses every website check for 24 h; nothing else runs.
        report['failures'].append({'exception': type(exc).__name__, 'message': str(exc)[:200]})
        store.pause(now())
        report.update(status='paused', stopped_reason='source_refusal')
    except SourcePaused:
        report.update(status='paused', stopped_reason='persistent_pause')
    except BrandBudgetExhausted:
        report.update(status='partial' if report['observed'] else 'budget_exhausted', stopped_reason='request_cap')
    except SQLAlchemyError as exc:
        report['failures'].append({'exception': type(exc).__name__})
        report.update(status='failed', stopped_reason=type(exc).__name__)
    report['finished_at'] = now().isoformat() + 'Z'
    return report


def exit_code(report):
    """0: finished, nothing to do (migration not applied), or only isolated read failures after every brand was tried.

    1: anything that stopped the run early (OLX refusal, an existing pause, a request cap, three failures in a
    row, a database error) - the weekly snapshot is then missing or incomplete and the failure alert should fire.
    """
    if report.get('status') in {'completed', 'skipped'}:
        return 0
    if report.get('status') == 'partial' and report.get('stopped_reason') is None and report.get('observed'):
        return 0
    return 1
