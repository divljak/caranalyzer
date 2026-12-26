"""One bad ad or model must not stop the panel, and every skip carries a reason. Offline: fake browser,
SQLite; the PostgreSQL case runs only when DEALER_TEST_DATABASE_URL points to a throwaway database."""
from datetime import datetime
import os
import unittest

from sqlalchemy import create_engine, text
from sqlalchemy.exc import DataError, OperationalError
from sqlalchemy.orm import sessionmaker

from database.collector_connection import LockedSession
from database.db_manager import DatabaseManager
from database.market_panel import (MarketPanelStore, ModelPanelListing, ModelStockObservation, panel_search_url,
                                   parse_config)
from database.models import Base, CarListing
from run_market_panel import collect_panel
from scrapers.olx_website_collector import WebsiteDOMTimeout
from tests.test_market_panel import GOLF, PASSAT, PanelRunTests, config_data, model_page


class Orig(Exception):
    pgcode = '22003'


def out_of_range():
    return DataError('INSERT', {'mileage': 3771232006}, Orig('integer out of range'))


class BadAdTests(PanelRunTests):
    """Reuses the panel test harness; the inherited tests are switched off below."""

    def reject(self, *bad_ids):
        real = self.db.upsert_verified_listing

        def upsert(item, **kwargs):
            if item['listing_id'] in bad_ids:
                raise out_of_range()
            return real(item, **kwargs)
        self.db.upsert_verified_listing = upsert

    def test_one_bad_ad_is_skipped_and_the_other_ads_and_models_continue(self):
        self.reject('800002')
        with self.assertLogs('run_market_panel', 'WARNING') as logs:
            report = self.run_day(['800001', '800002', '800003'])
        self.assertEqual(('completed', 2, 3), (report['status'], report['observed'], report['listings_upserted']))
        self.assertEqual([], report['failures'])
        self.assertEqual([{'model_key': 'vw-golf', 'listing_id': '800002', 'reason': 'DataError sqlstate=22003'}],
                         report['skipped_listings'])
        self.assertIn('800002', ''.join(logs.output))
        self.assertNotIn('3771232006', ''.join(logs.output))  # no SQL parameters in the log
        with self.sessions() as s:
            self.assertEqual({'800001', '800003', '900001'}, {r.listing_id for r in s.query(CarListing)})
            self.assertIsNone(s.get(ModelPanelListing, '800002'))

    def test_a_skipped_ad_is_still_on_the_page_so_it_is_not_a_drop(self):
        self.run_day(['800001', '800002', '800003'])
        self.next_day()
        self.reject('800002')
        self.run_day(['800001', '800002', '800003'])
        with self.sessions() as s:
            self.assertIsNone(s.get(ModelPanelListing, '800002').dropped_at)
            obs = s.query(ModelStockObservation).filter_by(model_key='vw-golf', observed_on=self.clock.date()).one()
            self.assertEqual(0, obs.dropped_listings)

    def test_a_page_where_most_ads_are_rejected_fails_that_model_only(self):
        self.reject('800001', '800002')
        report = self.run_day(['800001', '800002', '800003'])
        self.assertEqual(('partial', 1), (report['status'], report['observed']))
        self.assertEqual([('vw-golf', 'db_error', 'MostAdsRejected')],
                         [(f['model_key'], f['reason'], f['exception']) for f in report['failures']])
        self.assertEqual(['vw-passat'], [m['model_key'] for m in report['models']])

    def test_a_rejected_model_summary_is_recorded_and_the_next_model_runs(self):
        real = self.store.record_observation

        def record(model, *args, **kwargs):
            if model.key == 'vw-golf':
                raise out_of_range()
            return real(model, *args, **kwargs)
        self.store.record_observation = record
        report = self.run_day(['800001'])
        self.assertEqual(('partial', 1), (report['status'], report['observed']))
        self.assertEqual(('vw-golf', 'db_error'), (report['failures'][0]['model_key'], report['failures'][0]['reason']))

    def test_lost_database_stops_the_run_and_names_the_model(self):
        def upsert(item, **kwargs):
            raise OperationalError('INSERT', {}, Exception('server closed'))
        self.db.upsert_verified_listing = upsert
        report = self.run_day(['800001'])
        self.assertEqual(('failed', 'OperationalError', 1), (report['status'], report['stopped_reason'], len(self.visits)))
        self.assertEqual('db_error', report['failures'][0]['reason'])
        self.assertIsNotNone(report['failures'][0]['model_key'])
        self.assertEqual(['OperationalError'], [x['reason'] for x in report['not_attempted']])

    def test_model_reasons_and_models_never_reached(self):
        models = [{'key': f'm-{i}', 'make': 'VW', 'model': f'M{i}', 'olx_params': {'models': str(i)}} for i in range(5)]
        report = collect_panel(self.db, self.store, self.browser(failing=WebsiteDOMTimeout('slow')),
                               parse_config(config_data(models)), run_id=self.run_id, now=self.now,
                               sleep=lambda s: None)
        self.assertEqual('consecutive_failures', report['stopped_reason'])
        self.assertEqual(['dom_timeout'] * 3, [f['reason'] for f in report['failures']])
        self.assertEqual(['consecutive_failures'] * 2, [x['reason'] for x in report['not_attempted']])

    def test_a_same_day_rerun_reads_only_the_models_still_missing(self):
        real = self.store.record_observation

        def record(model, *args, **kwargs):
            if model.key == 'vw-passat':
                raise out_of_range()
            return real(model, *args, **kwargs)
        self.store.record_observation = record
        self.run_day(['800001'])
        self.store.record_observation = real
        self.visits.clear()
        report = self.run_day(['800001'])
        self.assertEqual([panel_search_url(PASSAT)], [url for url, _ in self.visits])
        self.assertEqual((['vw-golf'], 1, 'completed'), (report['already_observed'], report['observed'], report['status']))


for name in [n for n in vars(PanelRunTests) if n.startswith('test_')]:
    setattr(BadAdTests, name, None)  # already run by test_market_panel
del PanelRunTests


@unittest.skipUnless(os.getenv('DEALER_TEST_DATABASE_URL'), 'needs a throwaway PostgreSQL')
class PostgresOverflowTests(unittest.TestCase):
    """A real 22003 on the pinned collection connection leaves it usable for the next write."""
    SCHEMA = 'panel_resilience_test'

    def setUp(self):
        self.engine = create_engine(os.environ['DEALER_TEST_DATABASE_URL'],
                                    connect_args={'options': f'-csearch_path={self.SCHEMA}'})
        with self.engine.begin() as c:
            c.execute(text(f'DROP SCHEMA IF EXISTS {self.SCHEMA} CASCADE'))
            c.execute(text(f'CREATE SCHEMA {self.SCHEMA}'))
        Base.metadata.create_all(self.engine)
        self.connection = self.engine.connect()
        sessions = sessionmaker(bind=self.connection, class_=LockedSession, expire_on_commit=False)
        self.db = DatabaseManager.__new__(DatabaseManager)
        self.db.engine, self.db.SessionLocal = self.engine, sessions
        self.store = MarketPanelStore(self.engine)
        self.store.sessions = sessions

    def tearDown(self):
        self.connection.close()
        with self.engine.begin() as c:
            c.execute(text(f'DROP SCHEMA {self.SCHEMA} CASCADE'))
        self.engine.dispose()

    def test_integer_overflow_skips_one_ad_and_everything_else_is_written(self):
        # Price has no cap, so it still reaches Postgres and overflows int32.
        pages = {panel_search_url(GOLF): model_page(GOLF, ['800001', '800002', '800003'], 3,
                                                   prices={'800002': '3771232006 KM'}),
                 panel_search_url(PASSAT): model_page(PASSAT, ['900001'], 1)}

        class Browser:
            def read(_, url, kind):
                return pages[url]
        now = datetime(2026, 12, 1, 8, 0)
        run_id = self.store.start_run('direct-test', now, 'feed', 3, 20)
        report = collect_panel(self.db, self.store, Browser(), parse_config(config_data()), run_id=run_id,
                               now=lambda: now, sleep=lambda s: None)
        self.assertEqual(('completed', 2), (report['status'], report['observed']))
        self.assertEqual([('800002', 'DataError sqlstate=22003')],
                         [(x['listing_id'], x['reason']) for x in report['skipped_listings']])
        with self.db.get_session() as s:
            self.assertEqual({'800001', '800003', '900001'}, {r.listing_id for r in s.query(CarListing)})
            self.assertEqual(3, s.query(ModelPanelListing).count())
            self.assertEqual(2, s.query(ModelStockObservation).count())


if __name__ == '__main__':
    unittest.main()
