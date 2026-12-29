"""Direct Supabase collector. Schema is administrator-managed; writes are not replayed."""
import argparse
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import sys
import time
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from database.collector_connection import LockedSession, private_engine, verify_connection
from database.run_outcome import exit_code, panel_problem
from scripts.backup_supabase import backup
from scripts.sync_supabase import private_json, stamp

LOCK = 731400220  # Same lock as retired sync and website collectors.


@contextmanager
def pinned_collection(db, store):
    with db.engine.connect() as c:
        if not c.execute(text('SELECT pg_try_advisory_lock(:key)'), {'key': LOCK}).scalar():
            raise RuntimeError('Another collection or sync holds the lock')
        c.commit()  # Keep the session lock, not an idle transaction, during browser waits.
        previous_db, previous_store = db.SessionLocal, store.sessions
        maker = sessionmaker(bind=c, class_=LockedSession, expire_on_commit=False)
        db.SessionLocal = store.sessions = maker
        try:
            yield c
        finally:
            db.SessionLocal, store.sessions = previous_db, previous_store
            if not c.closed and not c.invalidated:
                c.rollback()
                c.execute(text('SELECT pg_advisory_unlock(:key)'), {'key': LOCK})
                c.commit()


def preflight(engine, role, sleep=time.sleep):
    # Retry only before evidence writes; ambiguous commits must never be replayed.
    for attempt in range(3):
        try:
            return verify_connection(engine, role)
        except OperationalError:
            if attempt == 2:
                raise
            sleep(15 * (attempt + 1))


def expire_interrupted(c):
    with c.begin():
        c.execute(text("""UPDATE website_collection_runs SET status='failed',finished_at=timezone('UTC',now()),
          errors=errors+1, report='{"status":"failed","stopped_reason":"previous_direct_process_interrupted"}'
          WHERE session_id LIKE 'direct-%' AND status='running' AND finished_at IS NULL"""))
        c.execute(text("""UPDATE scraping_logs SET status='failed',end_time=timezone('UTC',now()),
          errors_count=coalesce(errors_count,0)+1,error_message='previous_direct_process_interrupted'
          WHERE session_id LIKE 'direct-%' AND status='running' AND end_time IS NULL"""))


def verify_writes(c):
    """Real role operations, rolled back. No fabricated listing or price evidence."""
    tx = c.begin()
    try:
        # Update the existing budget to exactly itself; test row permissions and locking.
        c.execute(text('UPDATE website_collection_budget SET search_visits=search_visits WHERE id=1'))
        c.execute(text('UPDATE car_listings SET price=price WHERE listing_id=(SELECT listing_id FROM car_listings ORDER BY listing_id LIMIT 1)'))
        c.execute(text("""INSERT INTO website_collection_runs(session_id,started_at,status,source_query,search_limit,detail_limit,
          search_attempted,detail_attempted,discovery_complete,details_completed,observations,new_listings,errors)
          VALUES('verify-'||gen_random_uuid(),timezone('UTC',now()),'verification','no-source-visits',3,20,0,0,0,0,0,0,0)"""))
        c.execute(text("""INSERT INTO scraping_logs(session_id,start_time,status,total_listings_found,new_listings_added,
          updated_listings,errors_count,missing_from_window_count) VALUES('verify-'||gen_random_uuid(),timezone('UTC',now()),
          'verification',0,0,0,0,0)"""))
        from market_labels import refresh_labels
        refresh_labels(c)
        return {'rolled_back': True, 'source_visits': 0, 'listing_evidence_inserted': 0}
    finally:
        tx.rollback()


def panel_coverage(store, config):
    """Which configured models were read today (UTC), over all of today's runs."""
    from run_website_sync import utcnow
    try:
        read = store.observed_models(utcnow().date())
    except Exception:  # panel tables not installed
        return None
    configured = [m.key for m in config.models if m.configured]
    missing = [key for key in configured if key not in read]
    return {'tracked': len(configured), 'read': len(configured) - len(missing), 'missing': missing}


def panel_owed(store, config):
    from run_website_sync import utcnow
    coverage = panel_coverage(store, config)
    if not coverage or not coverage['missing']:
        return False
    try:
        return (store.panel_used(utcnow()) < config.budget.panel_visits
                and store.requests_used(utcnow()) < config.budget.daily_request_cap)
    except Exception:
        return False


def detail_limit(store, config, search_pages, detail_checks):
    """Today's ad-page ceiling for the feed, so the day's cap still covers the panel.

    While a tracked model is unread, everything the panel may still use (first reads and retries) is
    held back; once all are read only what the panel actually used counts.
    """
    from database.market_panel import FEED_RETRY_ALLOWANCE, MAX_DAILY_REQUESTS
    from run_website_sync import utcnow
    cap = config.budget.daily_request_cap if config else MAX_DAILY_REQUESTS
    try:
        held = store.panel_used(utcnow())
        coverage = panel_coverage(store, config) if config else None
        if coverage and coverage['missing']:
            held = max(held, config.budget.panel_visits)
    except Exception:  # panel tables not installed: nothing to hold back
        return detail_checks
    return min(detail_checks, max(0, cap - search_pages - FEED_RETRY_ALLOWANCE - held))


def released_detail_limit(store, config, search_pages, detail_checks):
    """Ad-page ceiling after the panel: give back the held visits it no longer needs."""
    from run_website_sync import utcnow
    budget, used = store.budget(utcnow()), store.panel_used(utcnow())
    missing = len(panel_coverage(store, config)['missing'])
    hold = min(missing, max(0, config.budget.panel_visits - used))
    feed = budget['search_used'] if budget['search_used'] >= search_pages else search_pages
    spare = config.budget.daily_request_cap - feed - budget['detail_used'] - used - hold
    return min(detail_checks, budget['detail_used'] + max(0, spare))


def attach_panel(store, run_id, panel):
    """Save the panel summary on the day's run; returns the error class if that failed."""
    try:
        store.attach_panel_report(run_id, {k: v for k, v in panel.items() if k != 'models'})
    except Exception as exc:
        return type(exc).__name__
    return None


def run_panel(db, store, browser, config, report):
    """After the feed: skipped when the feed was refused/paused. Never changes the feed's result."""
    if report.get('status') == 'paused':
        return {'status': 'skipped', 'stopped_reason': 'feed_paused'}
    from run_market_panel import collect_panel
    # Stored first: a run killed mid-panel (job timeout) stays 'running', which the digest reports.
    attach_panel(store, store.last_run_id, {'status': 'running'})
    try:
        panel = collect_panel(db, store, browser, config, run_id=store.last_run_id)
    except Exception as exc:  # e.g. migration not applied yet: keep the feed result, report the class only
        panel = {'status': 'failed', 'stopped_reason': type(exc).__name__}
    error = attach_panel(store, store.last_run_id, panel)
    if error:
        panel['attach_error'] = error
    return panel


def run_brand_stock(args, result):
    """Weekly brand stock: one light API search per car brand. No feed, no browser, no ad pages.

    Needs migration 20261207090000_brand_stock.sql. Without it this logs a clear line and exits 0 before any
    OLX request. Same advisory lock, preflight and before/after backups as the daily run.
    """
    from database.db_manager import db_manager
    from database.brand_stock import BrandStockStore
    from run_brand_stock import collect_brand_stock, exit_code as brand_exit_code
    from scrapers.olx_brand_stock import BrandApiClient
    backup_engine = private_engine(args.backup_credentials, 'car_analyzer_backup')
    result['connection'] = preflight(db_manager.engine, 'car_analyzer_collector')
    preflight(backup_engine, 'car_analyzer_backup')
    store = BrandStockStore(db_manager.engine)
    with pinned_collection(db_manager, store):
        result['before'] = backup(backup_engine, args.state_dir, 'before')
        if store.installed():
            result['brand_stock'] = collect_brand_stock(store, BrandApiClient())
        else:
            print('Brand stock tables are not installed (migration 20261207090000_brand_stock.sql is not applied): '
                  'nothing to do, no OLX request was made.', file=sys.stderr)
            result['brand_stock'] = {'status': 'skipped', 'stopped_reason': 'migration_not_applied',
                                     'requests_used': 0, 'observed': 0}
        status = brand_exit_code(result['brand_stock'])
        result['after'] = backup(backup_engine, args.state_dir, 'after')
        result['backup_verified'] = True
        private_json(args.state_dir / 'latest-direct-backup.json', result)
    return status


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--credentials', type=Path, required=True)
    parser.add_argument('--backup-credentials', type=Path, required=True)
    parser.add_argument('--state-dir', type=Path, required=True)
    parser.add_argument('--verify-only', action='store_true')
    # Off by default. Needs migration 20261206120000_market_panel.sql and OLX filters in the config.
    parser.add_argument('--market-panel', action='store_true',
                        help='Also read page 1 of each tracked model (config/tracked_models.json)')
    parser.add_argument('--panel-config', type=Path, default=None)
    # Weekly, separate workflow (brand-stock.yml). Replaces the daily run; never combined with it.
    parser.add_argument('--brand-stock', action='store_true',
                        help='Weekly brand stock overview (all car brands) instead of the daily collection')
    args = parser.parse_args(argv)
    if args.brand_stock and (args.verify_only or args.market_panel):
        parser.error('--brand-stock cannot be combined with --verify-only or --market-panel')
    os.environ['CAR_ANALYZER_COLLECTOR'] = 'supabase'
    os.environ['COLLECTOR_CREDENTIAL_FILE'] = str(args.credentials)
    # Errors are reduced to classes below; neither URLs nor SQL parameters are logged.
    logging.basicConfig(level=logging.WARNING)
    result = {'started_at': stamp(), 'architecture': 'direct_supabase', 'verify_only': args.verify_only,
              'market_panel_enabled': args.market_panel, 'brand_stock_enabled': args.brand_stock}
    status = 1
    try:
        if args.brand_stock:
            status = run_brand_stock(args, result)
            return status  # the finally block below still writes the attempt marker and prints the summary
        from database.db_manager import db_manager
        from database.collection_priority import PriorityWebsiteStore
        from run_website_sync import utcnow, sync, top_up_details
        from scrapers.olx_website_collector import WebsiteBrowser
        from market_labels import refresh_labels
        panel_config = None
        search_pages, detail_checks, delay = 3, 20, 15
        if args.market_panel:
            from database.market_panel import DEFAULT_CONFIG, MarketPanelStore, load_config
            panel_config = load_config(args.panel_config or DEFAULT_CONFIG)
            search_pages = panel_config.budget.feed_search_pages
            detail_checks = panel_config.budget.detail_checks
            delay = panel_config.budget.delay_seconds
            result['market_panel_budget'] = panel_config.budget.breakdown()
        backup_engine = private_engine(args.backup_credentials, 'car_analyzer_backup')
        result['connection'] = preflight(db_manager.engine, 'car_analyzer_collector')
        preflight(backup_engine, 'car_analyzer_backup')
        store = (MarketPanelStore if args.market_panel else PriorityWebsiteStore)(db_manager.engine)
        with pinned_collection(db_manager, store) as c:
            result['before'] = backup(backup_engine, args.state_dir, 'before')
            if args.verify_only:
                result['verification'] = verify_writes(c)
                status = 0
            else:
                expire_interrupted(c)
                budget = store.budget(utcnow())
                paused = budget['pause_until'] and budget['pause_until'] > utcnow().isoformat() + 'Z'
                if panel_config is not None:
                    feed_details = detail_limit(store, panel_config, search_pages, detail_checks)
                else:  # a feed-only run after a panel run today must still respect the daily cap
                    from database.market_panel import MarketPanelStore
                    reader = MarketPanelStore(db_manager.engine)
                    reader.sessions = store.sessions  # stay on the pinned, locked connection
                    feed_details = detail_limit(reader, None, search_pages, detail_checks)
                exhausted = budget['search_used'] >= search_pages and budget['detail_used'] >= feed_details
                limits = {'search_pages': search_pages, 'detail_checks': feed_details, 'session_prefix': 'direct-'}

                def panel_and_top_up(browser, report):
                    result['market_panel'] = run_panel(db_manager, store, browser, panel_config, report)
                    if result['market_panel'].get('status') in {'completed', 'partial', 'budget_exhausted'}:
                        try:
                            top_up_details(db_manager, store, browser, report, store.last_run_id, delay=delay,
                                           detail_checks=released_detail_limit(store, panel_config, search_pages,
                                                                               detail_checks))
                        except Exception as exc:  # ancillary: the feed and panel results stand
                            result['detail_top_up_error'] = type(exc).__name__

                # Log honest skipped attempts without launching a browser or spending budgets.
                if paused or exhausted:
                    report = sync(db_manager, store, None, **limits)
                    # The fallback run: models the earlier run missed are read even when the feed is done.
                    if panel_config is not None and not paused and panel_owed(store, panel_config):
                        with WebsiteBrowser() as browser:
                            panel_and_top_up(browser, report)
                else:
                    with WebsiteBrowser() as browser:
                        report = sync(db_manager, store, browser, delay=delay, **limits)
                        if panel_config is not None:
                            panel_and_top_up(browser, report)
                result['collection'] = report
                coverage = panel_coverage(store, panel_config) if panel_config is not None else None
                if coverage:
                    panel = result.setdefault('market_panel', {
                        'status': 'skipped', 'stopped_reason': 'feed_paused' if paused else 'nothing_owed'})
                    panel['coverage'] = coverage
                    error = attach_panel(store, store.last_run_id, panel)
                    if error:
                        panel['attach_error'] = error
                # 0 also for a run limited only by the page budget, or a duplicate trigger after a completed run
                status = exit_code(report, store.completed_run_today(utcnow()))
                # A failed or cut-short panel fails the run even when the feed was fine, so the workflow
                # goes red, alerts, and the fallback run does not count today as done.
                problem = panel_problem(result.get('market_panel'))
                if problem:
                    status = 1
                    print(f'Market panel failed: {problem}.', file=sys.stderr)
                if coverage and coverage['missing']:
                    print(f"Partial coverage: {coverage['read']}/{coverage['tracked']} tracked models read today. "
                          f"Missing: {', '.join(coverage['missing'])}", file=sys.stderr)
                with c.begin():
                    refresh_labels(c)
            result['after'] = backup(backup_engine, args.state_dir, 'after')
            if args.verify_only and result['before']['checksums'] != result['after']['checksums']:
                raise RuntimeError('Verification changed application content')
            result['backup_verified'] = True
            marker = 'latest-direct-verification-backup.json' if args.verify_only else 'latest-direct-backup.json'
            private_json(args.state_dir / marker, result)
    except Exception as exc:
        status = 1
        result['failure_class'] = type(exc).__name__
        if hasattr(exc, 'orig'):
            result['sqlstate'] = getattr(exc.orig, 'pgcode', None)
        print('Direct collection stopped; no fallback or automatic evidence replay.', file=sys.stderr)
    finally:
        result.update(finished_at=stamp(), exit_code=status)
        args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        marker = 'latest-direct-verification.json' if args.verify_only else 'latest-direct-attempt.json'
        private_json(args.state_dir / marker, result)
        # Output useful counts/status, never complete private backup content or credentials.
        print(json.dumps(result, sort_keys=True))
    return status


if __name__ == '__main__':
    raise SystemExit(main())
