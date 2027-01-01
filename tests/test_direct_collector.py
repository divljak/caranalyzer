"""Fail-closed connections, overlap/lost-lock handling, honest errors and backups."""
from contextlib import contextmanager
import functools
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from database.collector_connection import credential_url, LockedSession
from database.collection_priority import PriorityWebsiteStore
from database.website_tracking import WebsiteStore
from database.models import get_database_url, create_tables
import database.market_panel
from database.run_outcome import panel_problem
from scripts.direct_collector import preflight, pinned_collection
from scripts.backup_supabase import backup
from scripts.verify_delivery_backup import verify


class ConnectionTests(unittest.TestCase):
    def test_direct_mode_never_falls_back_to_local_or_url(self):
        with patch.dict(os.environ, {'CAR_ANALYZER_COLLECTOR':'supabase','DATABASE_URL':'postgresql://localhost/local'}, clear=True):
            with self.assertRaises(KeyError):
                get_database_url()
            with self.assertRaisesRegex(RuntimeError, 'cannot create'):
                create_tables()

    def test_transaction_pooler_and_world_readable_secret_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'secret.json'
            data=dict(host='aws-0-eu-north-1.pooler.supabase.com',port=6543,dbname='postgres',
                      user='car_analyzer_collector.ojmokmsjppkqwppmrzpv',password='test-only',sslmode='require')
            p.write_text(json.dumps(data));p.chmod(0o600)
            with self.assertRaisesRegex(ValueError,'Unexpected'):
                credential_url(p,'car_analyzer_collector')
            data['port']=5432;p.write_text(json.dumps(data));p.chmod(0o644)
            with self.assertRaisesRegex(ValueError,'private'):
                credential_url(p,'car_analyzer_collector')

    def test_preflight_is_bounded_without_replaying_writes(self):
        failure=OperationalError('select',{},Exception())
        sleep=Mock()
        with patch('scripts.direct_collector.verify_connection',side_effect=failure) as connect:
            with self.assertRaises(OperationalError):
                preflight(Mock(),'car_analyzer_collector',sleep)
            self.assertEqual(3,connect.call_count)
            self.assertEqual([15,30],[c.args[0] for c in sleep.call_args_list])

    def test_lost_advisory_connection_cannot_reconnect(self):
        connection=Mock(closed=False,invalidated=True)
        with self.assertRaisesRegex(RuntimeError,'lock connection was lost'):
            LockedSession(bind=connection)


@unittest.skipUnless(os.getenv('DEALER_TEST_DATABASE_URL'),'Requires loopback audit PostgreSQL')
class LiveLockTests(unittest.TestCase):
    def setUp(self):
        self.engine=create_engine(os.environ['DEALER_TEST_DATABASE_URL'])
        self.addCleanup(self.engine.dispose)

    def test_lock_survives_commits_and_rejects_retired_sync(self):
        from types import SimpleNamespace
        db=SimpleNamespace(engine=self.engine,SessionLocal=sessionmaker(bind=self.engine))
        store=SimpleNamespace(sessions=sessionmaker(bind=self.engine))
        with pinned_collection(db,store) as c:
            with store.sessions.begin() as s:
                s.execute(text('select 1'))
            with self.engine.begin() as other:
                self.assertFalse(other.execute(text('select pg_try_advisory_xact_lock(731400220)')).scalar())
            self.assertFalse(c.in_transaction())
            with db.SessionLocal() as s:
                self.assertEqual(c.execute(text('select pg_backend_pid()')).scalar(),s.execute(text('select pg_backend_pid()')).scalar())
            c.rollback()
        with self.engine.begin() as other:
            self.assertTrue(other.execute(text('select pg_try_advisory_xact_lock(731400220)')).scalar())


class MarketPanelSwitchTests(unittest.TestCase):
    def test_panel_is_off_by_default_and_skipped_after_a_feed_refusal(self):
        from scripts.direct_collector import run_panel
        store = Mock()
        self.assertEqual({'status': 'skipped', 'stopped_reason': 'feed_paused'},
                         run_panel(None, store, None, None, {'status': 'paused'}))
        store.attach_panel_report.assert_not_called()

    def test_panel_failure_never_changes_the_feed_result(self):
        from scripts.direct_collector import run_panel
        store = Mock(last_run_id=7)
        with patch('run_market_panel.collect_panel', side_effect=RuntimeError('relation missing')):
            self.assertEqual({'status': 'failed', 'stopped_reason': 'RuntimeError'},
                             run_panel(None, store, None, None, {'status': 'completed'}))
        # 'running' is stored before the panel starts, the outcome after it, also when it raised.
        self.assertEqual([(7, {'status': 'running'}), (7, {'status': 'failed', 'stopped_reason': 'RuntimeError'})],
                         [c.args for c in store.attach_panel_report.call_args_list])
        store.attach_panel_report.reset_mock()
        with patch('run_market_panel.collect_panel', return_value={'status': 'completed', 'models': []}):
            result = run_panel(None, store, None, None, {'status': 'completed'})
        self.assertEqual('completed', result['status'])
        self.assertEqual((7, {'status': 'completed'}), store.attach_panel_report.call_args.args)

    def run_main(self, panel, unread=0):
        """main() with a healthy feed and the given panel outcome; no database, browser or network."""
        import database.db_manager
        import database.market_panel
        import market_labels
        import run_website_sync
        import scrapers.olx_website_collector
        import scripts.direct_collector as module
        store = MagicMock(last_run_id=7)
        store.budget.return_value = {'pause_until': None, 'search_used': 0, 'detail_used': 0}
        store.completed_run_today.return_value = True
        store.coverage.return_value = {}
        keys = [m.key for m in database.market_panel.load_config().models]
        store.observed_models.return_value = set(keys[unread:])
        store.panel_used.return_value = store.requests_used.return_value = 35

        @contextmanager
        def pinned(db, s):
            yield MagicMock()
        feed = {'status': 'completed', 'errors': 0}
        with patch.object(module, 'preflight', return_value={}), patch.object(module, 'private_engine'), \
             patch.object(module, 'backup', return_value={}), patch.object(module, 'pinned_collection', pinned), \
             patch.object(database.db_manager, 'db_manager', MagicMock()), \
             patch.object(database.market_panel, 'MarketPanelStore', return_value=store), \
             patch.object(run_website_sync, 'sync', return_value=feed), \
             patch.object(scrapers.olx_website_collector, 'WebsiteBrowser', MagicMock()), \
             patch.object(market_labels, 'refresh_labels'), \
             patch('run_market_panel.collect_panel', return_value=panel), \
             patch.dict(os.environ), tempfile.TemporaryDirectory() as d:
            with patch('builtins.print'):
                status = module.main(['--credentials', 'x', '--backup-credentials', 'y', '--state-dir', d,
                                      '--market-panel'])
            result = json.loads((Path(d) / 'latest-direct-attempt.json').read_text())
        self.assertEqual(status, result['exit_code'])
        self.assertNotIn('failure_class', result)
        return status

    def test_exit_status_follows_the_panel(self):
        healthy = {'status': 'completed', 'observed': 35, 'failures': [], 'models': [],
                   'skipped_listings': [{'model_key': 'vw-golf', 'listing_id': '1', 'reason': 'DataError'}]}
        self.assertEqual(0, self.run_main(healthy))
        self.assertEqual(1, self.run_main(dict(healthy), unread=4))  # 31 of 35 is not a finished day
        for panel in ({'status': 'failed', 'stopped_reason': 'OperationalError'},
                      {'status': 'partial', 'stopped_reason': 'consecutive_failures', 'observed': 5},
                      {'status': 'paused', 'stopped_reason': 'source_refusal'},
                      {'status': 'partial', 'observed': 31,
                       'failures': [{'model_key': str(i)} for i in range(4)]}):
            self.assertEqual(1, self.run_main(dict(panel)), panel)

    def test_cli_flag_defaults_off(self):
        import scripts.direct_collector as module
        with patch.object(module, 'preflight', side_effect=RuntimeError('stop before any connection')), \
             patch.object(module, 'private_engine'), patch.dict(os.environ), tempfile.TemporaryDirectory() as d:
            with patch('builtins.print'):
                module.main(['--credentials', 'x', '--backup-credentials', 'y', '--state-dir', d])
            result = json.loads((Path(d) / 'latest-direct-attempt.json').read_text())
        self.assertFalse(result['market_panel_enabled'])


class MorningAndFallbackTests(unittest.TestCase):
    """Fake browser and clock-free spacing; backups and the advisory lock are stubbed. No network."""
    def setUp(self):
        from database.db_manager import DatabaseManager
        from database.models import Base
        import database.market_panel  # registers the panel tables
        self.engine = create_engine('sqlite:///:memory:')
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        self.db = DatabaseManager.__new__(DatabaseManager)
        self.db.engine, self.db.SessionLocal = self.engine, sessionmaker(bind=self.engine)
        config = database.market_panel.load_config()
        self.config = config
        self.urls = {database.market_panel.panel_search_url(m.olx_params): (i, m) for i, m in enumerate(config.models)}
        # The priority queue's SQL is PostgreSQL-only; the base queue reserves the same visits.
        queue = patch.object(PriorityWebsiteStore, 'candidates', WebsiteStore.candidates)
        queue.start()
        self.addCleanup(queue.stop)

    def run_collector(self, slow_reads=()):
        """slow_reads: which distinct panel models (by order of first visit) time out on every visit."""
        import database.db_manager
        import market_labels
        import run_market_panel
        import run_website_sync
        import scrapers.olx_website_collector as browser_module
        import scripts.direct_collector as module
        from tests.test_market_panel import model_page
        from tests.test_website_sync import detail_page, search_page
        visits, order, urls = [], [], self.urls

        class Browser:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def restart(self):
                pass

            def read(self, url, kind):
                visits.append((url, kind))
                if kind == 'detail':
                    return detail_page(url.rsplit('/', 1)[-1])
                if url in urls:
                    index, model = urls[url]
                    if url not in order:
                        order.append(url)
                    if order.index(url) in slow_reads:
                        raise browser_module.WebsiteDOMTimeout('slow')
                    return model_page(model.olx_params, [str(800000 + index * 10 + n) for n in range(3)], 100)
                page = int(url.rsplit('page=', 1)[-1])
                return search_page(page, ids=tuple(str(700000 + page * 10 + n) for n in range(5)))

        @contextmanager
        def pinned(db, store):
            yield MagicMock()
        no_wait = lambda function: functools.partial(function, sleep=lambda seconds: None)
        with patch.object(module, 'preflight', return_value={}), patch.object(module, 'private_engine'), \
             patch.object(module, 'backup', return_value={}), patch.object(module, 'pinned_collection', pinned), \
             patch.object(database.db_manager, 'db_manager', self.db), \
             patch.object(run_website_sync, 'sync', no_wait(run_website_sync.sync)), \
             patch.object(run_website_sync, 'top_up_details', no_wait(run_website_sync.top_up_details)), \
             patch.object(run_market_panel, 'collect_panel', no_wait(run_market_panel.collect_panel)), \
             patch.object(browser_module, 'WebsiteBrowser', Browser), patch.object(market_labels, 'refresh_labels'), \
             patch.dict(os.environ), tempfile.TemporaryDirectory() as d:
            with patch('builtins.print'):
                status = module.main(['--credentials', 'x', '--backup-credentials', 'y', '--state-dir', d,
                                      '--market-panel'])
            result = json.loads((Path(d) / 'latest-direct-attempt.json').read_text())
        self.assertNotIn('failure_class', result)
        self.assertNotIn('detail_top_up_error', result)
        return status, result, visits

    def used(self):
        """(feed pages, ad pages, panel searches) counted today."""
        from database.market_panel import MarketPanelStore
        from run_website_sync import utcnow
        store = MarketPanelStore(self.engine)
        budget = store.budget(utcnow())
        return budget['search_used'], budget['detail_used'], store.panel_used(utcnow())

    def panel_reads(self, visits):
        return [url for url, _ in visits if url in self.urls]

    def stored_coverage(self):
        with self.engine.connect() as c:
            row = c.execute(text('SELECT report FROM website_collection_runs ORDER BY id DESC LIMIT 1')).scalar()
        return json.loads(row)['market_panel']['coverage']

    def test_a_healthy_day_keeps_all_twenty_ad_checks(self):
        status, result, _ = self.run_collector()
        self.assertEqual(0, status)
        self.assertEqual((3, 20, 35), self.used())  # 16 first, the 4 held back afterwards
        self.assertEqual({'tracked': 35, 'read': 35, 'missing': []}, self.stored_coverage())
        self.assertEqual(20, result['collection']['detail_attempted'])

    def test_the_fallback_reads_the_missed_models_within_the_daily_budget(self):
        status, result, visits = self.run_collector(slow_reads={2, 9})
        self.assertEqual(1, status)  # 33 of 35: red, so the schedule fallback runs
        self.assertEqual((2, 'incomplete_coverage'), (result['market_panel']['retries'],
                                                      panel_problem(result['market_panel'])))
        missing = self.stored_coverage()['missing']
        self.assertEqual(2, len(missing))
        self.assertEqual((3, 18, 37), self.used())  # two ad checks still held for the two models

        status, result, visits = self.run_collector()
        self.assertEqual(0, status)
        self.assertEqual(sorted(missing), sorted(self.urls[url][1].key for url in self.panel_reads(visits)))
        self.assertEqual({'tracked': 35, 'read': 35, 'missing': []}, self.stored_coverage())
        self.assertEqual((3, 18, 39), self.used())
        self.assertLessEqual(sum(self.used()), 60)

    def test_five_timeouts_leave_a_fallback_visit_for_every_missing_model(self):
        # Dec 31: immediate retries spent 3 of 5 spare visits before all 5 misses were known.
        status, result, visits = self.run_collector(slow_reads={2, 9, 17, 25, 30})
        self.assertEqual(1, status)
        self.assertEqual((30, 0), (result['market_panel']['observed'], result['market_panel']['retries']))
        missing = self.stored_coverage()['missing']
        self.assertEqual(5, len(missing))
        self.assertEqual(35, len(self.panel_reads(visits)))

        status, result, visits = self.run_collector()
        self.assertEqual(0, status)
        self.assertEqual(sorted(missing), sorted(self.urls[url][1].key for url in self.panel_reads(visits)))
        self.assertEqual({'tracked': 35, 'read': 35, 'missing': []}, self.stored_coverage())
        self.assertEqual(40, self.used()[2])
        self.assertLessEqual(sum(self.used()), 60)

    def test_four_timeouts_preserve_four_fallback_visits(self):
        status, result, _ = self.run_collector(slow_reads={2, 9, 17, 25})
        self.assertEqual((1, (3, 17, 36)), (status, self.used()))  # only 1 retry, 4 visits stay for fallback
        self.assertEqual(1, result['market_panel']['retries'])
        status, result, visits = self.run_collector()
        self.assertEqual((0, 4), (status, len(self.panel_reads(visits))))
        self.assertEqual({'tracked': 35, 'read': 35, 'missing': []}, self.stored_coverage())
        self.assertEqual(40, self.used()[2])
        self.assertLessEqual(sum(self.used()), 60)

    def test_the_fallback_stops_at_the_budget_and_still_reports_what_is_missing(self):
        status, _, _ = self.run_collector(slow_reads={2, 7, 12, 17, 22, 27})
        self.assertEqual((1, (3, 17, 35)), (status, self.used()))  # 6 misses exceed the 5 spare visits
        status, result, visits = self.run_collector()
        self.assertEqual((1, 5), (status, len(self.panel_reads(visits))))
        self.assertEqual((34, 1), (self.stored_coverage()['read'], len(self.stored_coverage()['missing'])))
        self.assertEqual(40, self.used()[2])
        self.assertLessEqual(sum(self.used()), 60)
