"""GET /api/panel/brands (Pregled marki): data, empty table, missing table, gate. SQLite, no network, no live DB."""
from datetime import datetime
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import dealer_api
from database.brand_stock import BRAND_TABLES, BrandStockObservation, tables_missing
from database.models import Base

NOW = datetime(2026, 12, 14, 9, 0)
KEY = 'k' * 40


def sqlite_engine(with_brand_tables=True):
    engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
    Base.metadata.create_all(engine, tables=[t for t in Base.metadata.sorted_tables
                                             if with_brand_tables or t not in BRAND_TABLES])
    return engine


def add(engine, rows):
    with sessionmaker(bind=engine).begin() as session:
        for day, brand_id, name, total in rows:
            session.add(BrandStockObservation(observed_on=day, brand_id=brand_id, brand_name=name, total=total,
                                              collected_at=datetime(day.year, day.month, day.day, 12, 30)))


class BrandApiTests(unittest.TestCase):
    def setUp(self):
        dealer_api.panel_config.cache_clear()
        self.client = TestClient(dealer_api.app)

    def get(self, engine, path='/api/panel/brands'):
        with patch.object(dealer_api, 'engine', engine), patch.object(dealer_api, 'panel_now', return_value=NOW):
            return self.client.get(path)

    def test_two_weeks_of_data_ranked_with_change_and_model_links(self):
        from datetime import date
        engine = sqlite_engine()
        add(engine, [(date(2026, 12, 7), 89, 'Volkswagen', 11977), (date(2026, 12, 14), 89, 'Volkswagen', 12100),
                     (date(2026, 12, 7), 7, 'Audi', 6557), (date(2026, 12, 14), 7, 'Audi', 6500),
                     (date(2026, 12, 14), 3, 'Alfa Romeo', 200)])
        response = self.get(engine)
        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertTrue(body['installed'])
        self.assertEqual(('2026-12-14', '2026-12-07'), (body['observed_on'], body['previous_on']))
        self.assertEqual(['Volkswagen', 'Audi', 'Alfa Romeo'], [b['name'] for b in body['brands']])
        vw, audi, alfa = body['brands']
        self.assertEqual((12100, 123, 1.0), (vw['total'], vw['change'], vw['change_pct']))
        self.assertEqual((-57, -0.9), (audi['change'], audi['change_pct']))
        self.assertEqual((None, None, None), (alfa['change'], alfa['change_pct'], alfa['previous_total']))
        self.assertIn('vw-golf', [m['key'] for m in vw['models']])
        self.assertIn('audi-a4', [m['key'] for m in audi['models']])
        self.assertEqual([], alfa['models'])
        self.assertEqual(18800, body['summary']['total_ads'])
        self.assertEqual(66, body['summary']['comparable']['change'])
        self.assertEqual('Broj oglasa po marki; ne govori koliko se brzo prodaju.', body['caveat'])

    def test_empty_table_is_an_empty_result_not_an_error(self):
        response = self.get(sqlite_engine())
        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual(([], None, True), (body['brands'], body['observed_on'], body['installed']))
        self.assertEqual(0, body['summary']['total_ads'])
        self.assertEqual('Podaci se skupljaju, prvi pregled stize nakon prve nedjeljne provjere.', body['empty_state'])

    def test_missing_tables_before_the_migration_are_an_empty_result_not_a_500(self):
        response = self.get(sqlite_engine(with_brand_tables=False))
        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual(([], False), (body['brands'], body['installed']))
        self.assertIn('Podaci se skupljaju', body['empty_state'])

    def test_postgres_undefined_table_is_recognised(self):
        undefined = ProgrammingError('SELECT', {}, SimpleNamespace(pgcode='42P01'))
        self.assertTrue(tables_missing(undefined))
        self.assertFalse(tables_missing(ProgrammingError('SELECT', {}, SimpleNamespace(pgcode='42501'))))  # permission denied

    def test_other_database_errors_stay_closed_and_leak_nothing(self):
        with patch.object(dealer_api, 'engine', sqlite_engine()), \
                patch.object(dealer_api, 'load_brand_rows', side_effect=RuntimeError('secret dsn')):
            response = self.client.get('/api/panel/brands')
        self.assertEqual(503, response.status_code)
        self.assertNotIn('secret', response.text)

    def test_endpoint_is_read_only(self):
        for method in ('post', 'put', 'delete', 'patch'):
            self.assertEqual(405, getattr(self.client, method)('/api/panel/brands').status_code, method)

    def test_page_is_served_by_the_spa_route(self):
        # 200 with a built frontend, 503 "build the frontend first" without one; never 404.
        self.assertIn(self.client.get('/pregled').status_code, {200, 503})


class BrandGateTests(unittest.TestCase):
    """The optional link gate must open the new page and its API, and still nothing else."""

    def client(self):
        return TestClient(dealer_api.app, base_url='https://testserver')

    def patches(self):
        return (patch.object(dealer_api, 'HOSTED', True), patch.object(dealer_api, 'engine', sqlite_engine()),
                patch.dict(os.environ, {'VERCEL_ENV': 'production', dealer_api.DASHBOARD_KEY_ENV: KEY}),
                patch.object(dealer_api, 'panel_now', return_value=NOW))

    def test_production_without_the_cookie_is_closed(self):
        p = self.patches()
        with p[0], p[1], p[2], p[3], self.client() as client:
            for path in ('/pregled', '/api/panel/brands'):
                response = client.get(path)
                self.assertEqual(503, response.status_code, path)
                self.assertIn('protected preview', response.text)

    def test_the_link_opens_the_page_and_its_api(self):
        p = self.patches()
        with p[0], p[1], p[2], p[3], self.client() as client:
            ok = client.post('/api/dashboard-access', json={'key': KEY}, headers={'origin': 'https://testserver'})
            self.assertEqual(200, ok.status_code, ok.text)
            api = client.get('/api/panel/brands')
            self.assertEqual(200, api.status_code, api.text)
            self.assertEqual([], api.json()['brands'])
            page = client.get('/pregled')  # 200 with a built frontend; 503 "build the frontend" without, not the gate
            self.assertIn(page.status_code, {200, 503})
            self.assertNotIn('protected preview', page.text)
            self.assertEqual(503, client.get('/market').status_code)  # the rest stays closed


if __name__ == '__main__':
    unittest.main()
