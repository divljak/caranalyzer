"""Dealer dashboard API (GET only) and the optional, off-by-default link gate. No network, no live DB."""
import os
import unittest
from datetime import datetime
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

import dealer_api
from database.models import Base
from database.market_panel import PANEL_TABLES
from tests.test_market_metrics import NOW, ad, observations

KEY = 'k' * 40


def sqlite_engine(with_panel=True):
    # One shared in-memory database: the endpoints run in a worker thread.
    engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
    # Without the panel: the database as it is before the migration is applied.
    Base.metadata.create_all(engine, tables=[t for t in Base.metadata.sorted_tables
                                             if with_panel or t not in PANEL_TABLES])
    return engine


def panel_rows():
    """30 days of Golf data: 12 fast window drops, 3 still listed; one Passat ad still collecting."""
    rows = [ad(i, first_days_ago=35, gone_after=5 + i % 4, mileage=120000 + i * 5000, year=2015 + i % 3)
            for i in range(12)]
    rows += [ad(100 + i, first_days_ago=10, seen_days_ago=1, price=18000 + i * 1000, mileage=90000 + i * 40000)
             for i in range(3)]
    rows += [ad(200, model_key='vw-passat', first_days_ago=3, seen_days_ago=1, engine=None)]
    return observations(days=30, start=500, end=520), rows


class PanelApiTests(unittest.TestCase):
    def setUp(self):
        dealer_api.panel_config.cache_clear()
        self.client = TestClient(dealer_api.app)  # no lifespan: nothing is created in any database

    def get(self, path, engine=None, data=None):
        with patch.object(dealer_api, 'engine', engine or sqlite_engine()), \
             patch.object(dealer_api, 'panel_now', return_value=NOW):
            if data is None:
                return self.client.get(path)
            with patch.object(dealer_api.market_metrics, 'load_panel', return_value=data):
                return self.client.get(path)

    def test_empty_panel_is_a_collecting_state_not_an_error(self):
        response = self.get('/api/panel/overview')
        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual(([], [], []), (body['ranked'], body['avoid'], body['collecting']))
        self.assertFalse(body['ready'])
        self.assertTrue(body['panel_installed'])
        self.assertEqual(0, body['panel_days'])
        self.assertEqual(35, body['models_tracked'])
        self.assertEqual(35, len(body['models']))
        self.assertIn('Nestao oglas ≠ potvrđena prodaja.', body['caveats'])
        self.assertIsNone(body['confirmed_sales'])

    def test_missing_panel_tables_are_reported_not_raised(self):
        response = self.get('/api/panel/overview', engine=sqlite_engine(with_panel=False))
        self.assertEqual(200, response.status_code, response.text)
        self.assertFalse(response.json()['panel_installed'])
        response = self.get('/api/panel/models/vw-golf', engine=sqlite_engine(with_panel=False))
        self.assertEqual(200, response.status_code)
        self.assertEqual(0, response.json()['summary']['n'])

    def test_other_database_errors_stay_closed(self):
        engine = sqlite_engine()
        with patch.object(dealer_api.market_metrics, 'load_panel', side_effect=RuntimeError('secret dsn')):
            with patch.object(dealer_api, 'engine', engine):
                response = self.client.get('/api/panel/overview')
        self.assertEqual(503, response.status_code)
        self.assertNotIn('secret', response.text)

    def test_overview_ranks_after_the_gate_and_shows_n(self):
        body = self.get('/api/panel/overview?level=model', data=panel_rows()).json()
        self.assertTrue(body['ready'])
        golf = body['ranked'][0]
        self.assertEqual(('vw-golf', 'VW Golf', 'brzo'), (golf['model_key'], golf['label'], golf['speed']))
        self.assertEqual((15, 12, 3), (golf['n'], golf['n_gone'], golf['n_active']))
        self.assertEqual(520, golf['stock'])
        self.assertEqual('okvirno', golf['confidence'])
        self.assertEqual(['vw-passat'], [g['model_key'] for g in body['collecting']])
        self.assertEqual('nema dovoljno podataka', body['collecting'][0]['confidence'])

    def test_engine_level_groups_and_bad_level(self):
        body = self.get('/api/panel/overview', data=panel_rows()).json()
        self.assertEqual('engine', body['level'])
        self.assertTrue(all(g['engine'] for g in body['ranked'] + body['collecting']))
        self.assertIn('motor nepoznat', {g['engine'] for g in body['collecting']})
        self.assertEqual(422, self.get('/api/panel/overview?level=city').status_code)

    def test_model_lookup_filters_and_links(self):
        body = self.get('/api/panel/models/vw-golf?km_max=130000&engine=2.0%20TDI', data=panel_rows()).json()
        self.assertEqual({'year_min': None, 'year_max': None, 'engine': '2.0 TDI', 'km_max': 130000}, body['filters'])
        self.assertTrue(all(p['km'] <= 130000 for p in body['points']))
        self.assertEqual(['100', '101'], [c['listing_id'] for c in body['cheapest']])  # 90 000 and 130 000 km
        self.assertEqual('https://olx.ba/artikal/100', body['cheapest'][0]['url'])
        self.assertTrue(body['recently_gone'])
        self.assertTrue(all(g['days_listed'] is not None for g in body['recently_gone']))
        self.assertEqual('VW Golf', body['model']['label'])

    def test_model_lookup_validation(self):
        self.assertEqual(404, self.get('/api/panel/models/lada-niva').status_code)
        self.assertEqual(422, self.get('/api/panel/models/vw-golf?year_min=2020&year_max=2015').status_code)
        self.assertEqual(422, self.get('/api/panel/models/vw-golf?km_max=-1').status_code)

    def test_model_list_is_config_only(self):
        with patch.object(dealer_api, 'engine', None):
            body = self.client.get('/api/panel/models').json()
        self.assertEqual('full', body['access'])
        golf = next(m for m in body['models'] if m['key'] == 'vw-golf')
        self.assertEqual(('VW Golf', True), (golf['label'], golf['tracked_on_olx']))
        self.assertIn('Golf 7', golf['generations'])

    def test_panel_endpoints_are_read_only(self):
        for path in ['/api/panel/overview', '/api/panel/models', '/api/panel/models/vw-golf']:
            self.assertEqual(405, self.client.post(path, json={}).status_code, path)

    def test_dashboard_pages_are_served_by_the_spa_route(self):
        for path in ['/brzo', '/provjeri', '/provjeri/vw-golf']:
            # 200 with a built frontend, 503 "build the frontend first" without one; never 404.
            self.assertIn(self.client.get(path).status_code, {200, 503}, path)

    def test_sqlite_end_to_end_empty_model(self):
        response = self.get('/api/panel/models/vw-golf')
        self.assertEqual(200, response.status_code)
        body = response.json()
        self.assertEqual(([], [], []), (body['points'], body['cheapest'], body['recently_gone']))
        self.assertIsNone(body['summary']['speed'])


class DashboardGateTests(unittest.TestCase):
    """Production stays 503 unless DASHBOARD_ACCESS_KEY is set; this PR sets no env var."""

    def client(self):
        return TestClient(dealer_api.app, base_url='https://testserver')

    def run_hosted(self, env):
        engine = sqlite_engine()
        return (patch.object(dealer_api, 'HOSTED', True), patch.object(dealer_api, 'engine', engine),
                patch.dict(os.environ, env), patch.object(dealer_api, 'panel_now', return_value=datetime(2026, 12, 6)))

    def test_production_stays_closed_without_the_env_var(self):
        env = {'VERCEL_ENV': 'production'}
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(dealer_api.DASHBOARD_KEY_ENV, None)
            patches = self.run_hosted(env)
            with patches[0], patches[1], patches[2], patches[3], self.client() as client:
                for path in ['/brzo', '/provjeri', '/api/panel/overview', '/api/panel/models', '/pristup']:
                    self.assertEqual(503, client.get(path).status_code, path)
                self.assertEqual(503, client.post('/api/dashboard-access', json={'key': KEY}).status_code)

    def test_short_key_does_not_enable_the_gate(self):
        patches = self.run_hosted({'VERCEL_ENV': 'production', dealer_api.DASHBOARD_KEY_ENV: 'short'})
        with patches[0], patches[1], patches[2], patches[3], self.client() as client:
            self.assertEqual(503, client.get('/pristup').status_code)

    def test_link_opens_only_the_dashboard(self):
        patches = self.run_hosted({'VERCEL_ENV': 'production', dealer_api.DASHBOARD_KEY_ENV: KEY})
        with patches[0], patches[1], patches[2], patches[3], self.client() as client:
            self.assertEqual(503, client.get('/api/panel/overview').status_code)  # no cookie yet
            page = client.get('/pristup')
            self.assertEqual(200, page.status_code)
            self.assertNotIn(KEY, page.text)
            headers = {'origin': 'https://testserver'}
            self.assertEqual(403, client.post('/api/dashboard-access', json={'key': 'x' * 40}, headers=headers).status_code)
            self.assertEqual(403, client.post('/api/dashboard-access', json={'key': KEY}).status_code)  # no origin
            ok = client.post('/api/dashboard-access', json={'key': KEY}, headers=headers)
            self.assertEqual(200, ok.status_code, ok.text)
            cookie = ok.headers['set-cookie']
            self.assertIn('HttpOnly', cookie)
            self.assertIn('Secure', cookie)
            self.assertIn('SameSite=lax', cookie)
            self.assertNotIn(KEY, cookie)
            self.assertEqual(200, client.get('/api/panel/overview').status_code)
            self.assertEqual('dashboard', client.get('/api/panel/models').json()['access'])
            self.assertEqual(200, client.get('/api/panel/models/vw-golf').status_code)
            for path in ['/', '/market', '/following', '/api/overview', '/api/search', '/api/candidates', '/docs']:
                self.assertEqual(503, client.get(path).status_code, path)
            self.assertEqual(503, client.post('/api/compare', json={}, headers=headers).status_code)

    def login(self, client):
        response = client.post('/api/dashboard-access', json={'key': KEY}, headers={'origin': 'https://testserver'})
        self.assertEqual(200, response.status_code, response.text)
        return response.json()['next']

    def test_a_deep_link_is_opened_after_signing_in(self):
        link = '/provjeri?marka=%C5%A0koda&model=Octavia&godina=2018'
        patches = self.run_hosted({'VERCEL_ENV': 'production', dealer_api.DASHBOARD_KEY_ENV: KEY})
        with patches[0], patches[1], patches[2], patches[3], self.client() as client:
            self.assertIn('protected preview', client.get(link).text)  # not a browser
            gate = client.get(link, headers={'accept': 'text/html,*/*'})
            self.assertEqual(503, gate.status_code)
            self.assertIn('text/html', gate.headers['content-type'])
            self.assertEqual('no-store', gate.headers['cache-control'])
            self.assertNotIn(KEY, gate.text)
            self.assertEqual(link, self.login(client))
            self.assertIsNone(self.login(client))  # used once

    def test_only_dashboard_pages_are_remembered(self):
        patches = self.run_hosted({'VERCEL_ENV': 'production', dealer_api.DASHBOARD_KEY_ENV: KEY})
        with patches[0], patches[1], patches[2], patches[3], self.client() as client:
            for value in ('https%3A%2F%2Fevil.example', '%2F%2Fevil.example', '%2Fapi%2Foverview', 'brzo'):
                client.cookies.clear()
                client.cookies.set(dealer_api.DASHBOARD_NEXT_COOKIE, value)
                self.assertIsNone(self.login(client), value)

    def test_forged_cookie_is_rejected(self):
        patches = self.run_hosted({'VERCEL_ENV': 'production', dealer_api.DASHBOARD_KEY_ENV: KEY})
        with patches[0], patches[1], patches[2], patches[3], self.client() as client:
            client.cookies.set(dealer_api.DASHBOARD_COOKIE, dealer_api.dashboard_token('y' * 40))
            self.assertEqual(503, client.get('/api/panel/overview').status_code)

    def test_preview_keeps_full_access_and_reports_it(self):
        patches = self.run_hosted({'VERCEL_ENV': 'preview'})
        with patches[0], patches[1], patches[2], patches[3], self.client() as client:
            self.assertEqual('full', client.get('/api/panel/models').json()['access'])
            self.assertEqual(200, client.get('/api/panel/overview').status_code)


if __name__ == '__main__':
    unittest.main()
