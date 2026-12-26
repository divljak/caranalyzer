"""Fail-closed connections, overlap/lost-lock handling, honest errors and backups."""
from contextlib import contextmanager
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
from database.models import get_database_url, create_tables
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

    def run_main(self, panel):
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
