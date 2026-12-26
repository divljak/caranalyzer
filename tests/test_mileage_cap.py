"""Impossible mileage is unknown in every parser path and at the DB write. Offline: no OLX, SQLite only."""
from datetime import datetime
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config.settings import VALIDATION, plausible_mileage
from database.db_manager import DatabaseManager
from database.models import Base, CarListing
from scrapers.olx_api_collector import OLXAPICollector
from scrapers.olx_live_collector import OLXLiveCollector
from scrapers.olx_website_collector import parse_detail, parse_search, search_url
from tests.test_website_sync import detail_page

# Over the cap, km and year run together (would overflow int32), and a value seen in the live table.
IMPOSSIBLE = ('500001', '3771232006', '90000000')


def card(lid, km):
    return dict(url=f'/artikal/golf-{lid}', title='VW Golf 7 2.0 TDI', price='25.000 KM',
                tags=['Dizel', f'{km} km', '2016'], dealer=False)


def listing(lid='800001', **extra):
    return {'listing_id': lid, 'listing_url': f'https://olx.ba/artikal/{lid}', 'title': 'VW Golf',
            'make': 'Volkswagen', 'model': 'Golf', 'price': 25000, **extra}


class ParserTests(unittest.TestCase):
    def test_helper_keeps_possible_readings_only(self):
        self.assertEqual(500000, VALIDATION['max_mileage'])
        for value in (0, 1, 150000, 500000, '150000'):
            self.assertEqual(int(value), plausible_mileage(value), value)
        for value in (-1, 500001, 90000000, 3771232006, None, '', 'abc', float('inf')):
            self.assertIsNone(plausible_mileage(value), value)

    def test_search_cards(self):
        query = search_url(1)
        cards = [card('800001', '150.000'), card('800002', '500.000')]
        cards += [card(str(800003 + i), km) for i, km in enumerate(IMPOSSIBLE)]
        page = parse_search(dict(url=query, blocked=False, result_heading=f'{len(cards)} oglasa', current_page=1,
                                 last_page=1, cards=cards), 1, query)
        self.assertEqual([150000, 500000, None, None, None], [x['mileage'] for x in page['listings']])

    def test_ad_page(self):
        for raw, expected in (('150.000 km', 150000), *((f'{km} km', None) for km in IMPOSSIBLE)):
            page = detail_page('79589391')
            page['attributes']['Kilometraža'] = raw
            result = parse_detail(page, '79589391')
            self.assertEqual(('listed', expected), (result['outcome'], result['listing']['mileage']), raw)

    def test_live_and_api_collectors(self):
        self.assertEqual(150000, OLXLiveCollector._extract_mileage(['150.000 km']))
        for km in IMPOSSIBLE:
            self.assertIsNone(OLXLiveCollector._extract_mileage([f'{km} km']), km)
        for raw, expected in (('150000', 150000), ('90000000', None), ('3771232006', None), ('-5', None)):
            item = {'id': 800001, 'title': 'VW Golf', 'price': 25000,
                    'special_labels': [{'label': 'Kilometraža', 'value': raw}]}
            self.assertEqual(expected, OLXAPICollector._parse_listing(item, page=1, per_page=40)['mileage'], raw)


class WriteBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite:///:memory:')
        Base.metadata.create_all(self.engine)
        self.db = DatabaseManager.__new__(DatabaseManager)
        self.db.engine, self.db.SessionLocal = self.engine, sessionmaker(bind=self.engine)

    def tearDown(self):
        self.engine.dispose()

    def mileage(self, lid='800001'):
        with self.db.get_session() as session:
            return session.get(CarListing, lid).mileage

    def test_verified_upsert_never_writes_an_impossible_value(self):
        for i, km in enumerate((-1, 500001, 90000000, 3771232006)):
            self.db.upsert_verified_listing(listing(str(800010 + i), mileage=km), observed_at=datetime(2026, 12, 1))
            self.assertIsNone(self.mileage(str(800010 + i)), km)

    def test_a_bad_reading_does_not_replace_a_stored_one(self):
        self.db.upsert_verified_listing(listing(mileage=150000))
        self.db.upsert_verified_listing(listing(mileage=90000000))
        self.assertEqual(150000, self.mileage())
        self.db.add_or_update_listing({'listing_id': '800001', 'mileage': 3771232006, 'price': 24000})
        self.assertEqual(150000, self.mileage())


if __name__ == '__main__':
    unittest.main()
