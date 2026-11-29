"""Search-disappearance events and their priority bucket; no network, no extra OLX visits."""
from datetime import datetime, timedelta
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.collection_priority import select_priority
from database.db_manager import DatabaseManager
from database.models import Base
from database.website_tracking import ListingDisappearance, WebsiteListingState, WebsiteStore
from run_website_sync import sync
from scrapers.olx_website_collector import parse_detail
from tests.test_website_sync import detail_page, search_page


class DisappearanceTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite:///:memory:')
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine)
        self.db = DatabaseManager.__new__(DatabaseManager)
        self.db.engine, self.db.SessionLocal = self.engine, self.sessions
        self.store = WebsiteStore(self.engine)
        self.clock = datetime(2026, 11, 1, 7, 0)

    def tearDown(self):
        self.engine.dispose()

    def run_search(self, ids, detail_checks=0, break_discovery=False):
        """One day's run over a single complete page (or one made incomplete)."""
        self.clock += timedelta(days=1)
        page = search_page(ids=tuple(ids), total=len(ids))
        page.update(current_page=None, last_page=None)
        if break_discovery:
            page['cards'][0]['price'] = 'unexpected'  # a rejected card makes discovery incomplete
        calls = []

        class Browser:
            def read(_, url, kind):
                calls.append(kind)
                return page if kind == 'search' else detail_page(url.rsplit('/', 1)[-1])

        report = sync(self.db, self.store, Browser(), search_pages=3, detail_checks=detail_checks,
                      now=lambda: self.clock, sleep=lambda s: None, page_order='forward')
        return report, calls

    def events(self):
        with self.sessions() as s:
            return {(e.listing_id, e.reappeared_on is not None) for e in s.query(ListingDisappearance)}

    def test_complete_run_records_disappearance_and_reappearance_closes_it(self):
        self.assertEqual(1, self.run_search(['101', '102', '103'])[0]['discovery_complete'])
        self.assertEqual(set(), self.events())  # no earlier window to compare with
        report, _ = self.run_search(['101'])
        self.assertEqual(1, report['discovery_complete'])
        self.assertEqual({('102', False), ('103', False)}, self.events())
        self.assertEqual({'opened': 2, 'closed': 0, 'open_after': 2}, report['disappearances'])
        self.run_search(['101'])  # still gone: no duplicate open events
        self.assertEqual({('102', False), ('103', False)}, self.events())
        report, _ = self.run_search(['101', '102'])
        self.assertEqual({('102', True), ('103', False)}, self.events())
        self.assertEqual(1, report['disappearances']['closed'])
        with self.sessions() as s:  # never a sale/removal claim from search alone
            self.assertTrue(all(c.is_active for c in s.query(__import__('database.models', fromlist=['CarListing']).CarListing)))
            self.assertIsNone(s.get(WebsiteListingState, '103').unavailable_since)

    def test_partial_discovery_writes_and_closes_nothing(self):
        self.run_search(['101', '102', '103'])
        report, _ = self.run_search(['101'], break_discovery=True)
        self.assertEqual(0, report['discovery_complete'])
        self.assertNotIn('disappearances', report)
        self.assertEqual(set(), self.events())
        self.run_search(['101'])
        self.run_search(['101'], break_discovery=True)
        self.run_search(['101', '102', '103'], break_discovery=True)  # reappearance on a partial run
        self.assertEqual({('102', False), ('103', False)}, self.events())

    def test_candidates_prefer_disappeared_ads_inside_the_budget(self):
        for lid in ('201', '202', '203', '204', '205', '206'):
            self.db.upsert_verified_listing(parse_detail(detail_page(lid), lid)['listing'], observed_at=self.clock)
        run = self.store.start_run('d', self.clock, 'q', 3, 20)
        # 206 is the newest unchecked ad (normally first); 202/204 left the search window.
        self.store.record_search_disappearances(run, self.clock, 'q', {'202', '204'}, set())
        later = self.clock + timedelta(hours=1)
        picked = self.store.candidates(later, 4)
        self.assertEqual(4, len(picked))
        self.assertEqual({'202', '204'}, set(picked[:2]))
        self.assertEqual(len(picked), len(set(picked)))
        self.assertEqual(3, len(self.store.candidates(later, 3)))
        self.assertEqual(1, len(self.store.candidates(later, 1)))  # limit is never exceeded
        # Nothing disappeared => the old order is unchanged.
        self.store.record_search_disappearances(run, later, 'q', set(), {'202', '204'})
        self.assertNotEqual({'202', '204'}, set(self.store.candidates(later, 2)))

    def test_disappeared_ad_already_seen_listed_since_is_not_rechecked_first(self):
        for lid in ('301', '302', '303'):
            self.db.upsert_verified_listing(parse_detail(detail_page(lid), lid)['listing'], observed_at=self.clock)
        run = self.store.start_run('d', self.clock, 'q', 3, 20)
        self.store.record_search_disappearances(run, self.clock, 'q', {'301'}, set())
        self.store.record_check(run, '301', self.clock + timedelta(hours=1), {'outcome': 'listed'})
        self.assertNotEqual('301', self.store.candidates(self.clock + timedelta(days=2), 3)[0])

    def test_full_run_spends_the_same_detail_budget(self):
        for lid in ('401', '402', '403', '404'):
            self.db.upsert_verified_listing(parse_detail(detail_page(lid), lid)['listing'], observed_at=self.clock)
        self.run_search(['401', '402', '403', '404'])
        report, calls = self.run_search(['401'], detail_checks=2)
        self.assertEqual(2, calls.count('detail'))
        self.assertEqual(2, report['detail_attempted'])
        self.assertEqual(1, calls.count('search'))


class PriorityLaneTests(unittest.TestCase):
    NOW = datetime(2026, 11, 29, 8, 0)

    @staticmethod
    def row(n, **kw):
        base = dict(listing_id=str(n), source='olx.ba', collection_method='olx_website', status='listed',
                    first_seen_at=datetime(2026, 11, 20) + timedelta(hours=n), recognized_model=True,
                    make='VW', model='Golf', year=2015, mileage=1, fuel_type='diesel', transmission='manual',
                    next_check_at=None, last_checked_at=None, last_listed_at=datetime(2026, 11, 1))
        return {**base, **kw}

    def test_disappeared_ads_get_capped_priority_without_exceeding_allowance(self):
        gone = datetime(2026, 11, 28)
        rows = [self.row(n) for n in range(1, 40)]
        rows += [self.row(100 + n, search_missing_since=gone + timedelta(minutes=n)) for n in range(30)]
        plan = select_priority(rows, self.NOW, 20)
        ids = plan['selected_ids']
        self.assertEqual(20, len(ids))
        gone_ids = [i for i in ids if int(i) >= 100]
        self.assertGreaterEqual(len(gone_ids), 8)
        self.assertLessEqual(len(gone_ids), 12)  # capped share: other work is not starved
        self.assertEqual(['100', '101', '102'], ids[:3])  # oldest disappearance first

    def test_recently_confirmed_listed_or_removal_states_are_not_in_the_lane(self):
        gone = datetime(2026, 11, 28)
        rows = [self.row(1, search_missing_since=gone, last_success_at=gone + timedelta(hours=1)),
                self.row(2, search_missing_since=gone, status='removed_unconfirmed')]
        plan = select_priority(rows, self.NOW, 20)
        self.assertNotIn('search_disappeared', plan['priority_counts'])


if __name__ == '__main__':
    unittest.main()
