"""Brand stock overview: parsing, budget/cap/pause, idempotent upsert, backups. Fake client + SQLite: no OLX, no live DB."""
from contextlib import contextmanager
from datetime import date, datetime, timedelta
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from database.brand_stock import (MAX_BRAND_REQUESTS, BrandBudgetExhausted, BrandStockBudget, BrandStockObservation,
                                  BrandStockStore, brand_overview, create_brand_tables, load_cached_brands, rotated,
                                  tracked_models_by_brand)
from database.market_panel import DEFAULT_CONFIG, MarketPanelBudget, load_config
from database.models import Base
from database.website_tracking import WebsiteBudget, create_website_tables
from run_brand_stock import MAX_CONSECUTIVE_FAILURES, collect_brand_stock, exit_code
from scrapers.olx_brand_stock import (BRAND_LIST_URL, BrandApiClient, BrandPayloadError, brand_total_url,
                                      parse_brand_list, parse_total)
from scrapers.olx_website_collector import WebsiteBlocked, WebsiteReadError

FIXTURES = Path(__file__).parent / 'fixtures'


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding='utf-8'))


def brands(n):
    return [{'id': i, 'name': f'Marka {i}', 'slug': f'marka-{i}'} for i in range(1, n + 1)]


class ParsingTests(unittest.TestCase):
    def test_brand_url_is_the_validated_light_query(self):
        self.assertEqual('https://api.olx.ba/search?category_id=18&brand=89&brands=89&per_page=1', brand_total_url(89))
        self.assertEqual('https://api.olx.ba/categories/18/brands', BRAND_LIST_URL)
        for bad in (0, -1, 'x', None):
            with self.assertRaises((ValueError, TypeError)):
                brand_total_url(bad)

    def test_meta_total_is_read_from_real_responses(self):
        self.assertEqual(3825, parse_total(fixture('olx_brand_search_golf.json')))   # brand 89, models 1587
        self.assertEqual(6557, parse_total(fixture('olx_brand_search_audi.json')))   # brand 7

    def test_meta_total_rejects_anything_that_is_not_a_real_count(self):
        good = fixture('olx_brand_search_audi.json')
        for meta in ({'total': '6557'}, {'total': 6557.0}, {'total': True}, {'total': -1}, {'total': None}, {},
                     {'total': 10, 'selected_category': 22}):
            with self.assertRaises(BrandPayloadError, msg=meta):
                parse_total({**good, 'meta': meta})
        for payload in (None, [], {}, {'meta': 'x'}, {'data': []}):
            with self.assertRaises(BrandPayloadError):
                parse_total(payload)
        self.assertEqual(0, parse_total({'meta': {'total': 0, 'selected_category': 18}}))

    def test_the_committed_brand_list_parses_and_covers_every_tracked_model(self):
        cached = load_cached_brands()
        self.assertEqual(137, len(cached))
        self.assertEqual(137, len({b['id'] for b in cached}))
        parsed = parse_brand_list({'data': cached})
        self.assertEqual([b['id'] for b in cached], [b['id'] for b in parsed])
        by_id = {b['id']: b['name'] for b in cached}
        self.assertEqual(('Volkswagen', 'Audi', 'Škoda'), (by_id[89], by_id[7], by_id[77]))
        tracked = tracked_models_by_brand(load_config(DEFAULT_CONFIG).models)
        self.assertEqual(set(), set(tracked) - set(by_id))
        self.assertEqual(['vw-golf'], [m['key'] for m in tracked[89] if m['key'] == 'vw-golf'])

    def test_brand_list_parsing_drops_bad_entries_and_refuses_a_short_list(self):
        raw = [{'id': 5, 'name': '  Alfa   Romeo ', 'slug': 'alfa-romeo', 'icon_url': 'x'}, {'id': 5, 'name': 'dup'},
               {'id': '6', 'name': 'string id'}, {'id': True, 'name': 'bool'}, {'id': 7, 'name': ''}, 'junk', None,
               {'id': 0, 'name': 'zero'}] + brands(30)[10:]
        parsed = parse_brand_list({'data': raw})
        self.assertEqual({'id': 5, 'name': 'Alfa Romeo', 'slug': 'alfa-romeo'}, parsed[0])
        self.assertEqual(1 + 20, len(parsed))
        self.assertNotIn('icon_url', parsed[0])
        with self.assertRaises(BrandPayloadError):
            parse_brand_list(fixture('olx_brands_sample.json'))  # 6 brands: not the real list
        with self.assertRaises(BrandPayloadError):
            parse_brand_list({'data': 'x'})


class FakeResponse:
    def __init__(self, status=200, payload=None, text_body=''):
        self.status_code, self.payload, self.text = status, payload, text_body

    def json(self):
        if self.payload is None:
            raise ValueError('no json')
        return self.payload


class ClientTests(unittest.TestCase):
    def client(self, *responses):
        session = Mock()
        session.get.side_effect = list(responses)
        return BrandApiClient(session), session

    def test_one_plain_get_with_the_collectors_headers_and_no_retry(self):
        client, session = self.client(FakeResponse(payload=fixture('olx_brand_search_audi.json')))
        self.assertEqual(6557, client.brand_total(7))
        session.get.assert_called_once()
        args, kwargs = session.get.call_args
        self.assertEqual(brand_total_url(7), args[0])
        self.assertEqual('application/json', kwargs['headers']['Accept'])
        self.assertIn('Mozilla', kwargs['headers']['User-Agent'])
        self.assertEqual((5, 20), kwargs['timeout'])

    def test_403_429_and_challenge_pages_are_refusals(self):
        for response in (FakeResponse(403), FakeResponse(429), FakeResponse(200, None, '<html>Please verify you are human</html>'),
                         FakeResponse(200, None, '<title>Just a moment</title> cf captcha challenge')):
            client, session = self.client(response)
            with self.assertRaises(WebsiteBlocked):
                client.brand_total(7)
            session.get.assert_called_once()  # a refusal is never retried

    def test_other_failures_are_read_errors_not_refusals(self):
        import requests
        for response in (FakeResponse(500), FakeResponse(404), FakeResponse(200, None, '<html>maintenance</html>'),
                         FakeResponse(200, {'meta': {}})):
            client, _ = self.client(response)
            with self.assertRaises(WebsiteReadError) as raised:
                client.brand_total(7)
            self.assertNotIsInstance(raised.exception, WebsiteBlocked)
        session = Mock()
        session.get.side_effect = requests.Timeout('slow')
        with self.assertRaises(WebsiteReadError) as raised:
            BrandApiClient(session).brand_list()
        self.assertNotIsInstance(raised.exception, WebsiteBlocked)
        self.assertNotIn('slow', str(raised.exception))  # class name only, never URL or payload text

    def test_brand_list_goes_through_the_parser(self):
        client, session = self.client(FakeResponse(payload={'data': brands(25)}))
        self.assertEqual(25, len(client.brand_list()))
        self.assertEqual(BRAND_LIST_URL, session.get.call_args.args[0])


class FakeClient:
    """Scripted OLX: `fail` maps brand_id (or 'list') to an exception to raise."""

    def __init__(self, clock, items, totals=None, fail=None):
        self.clock, self.items, self.totals, self.fail = clock, items, totals or {}, fail or {}
        self.requests = []

    def _visit(self, key):
        self.requests.append((key, self.clock.t))
        self.clock.t += timedelta(seconds=0.4)  # response time
        if key in self.fail:
            raise self.fail[key]

    def brand_list(self):
        self._visit('list')
        return list(self.items)

    def brand_total(self, brand_id):
        self._visit(brand_id)
        return self.totals.get(brand_id, 1000 + brand_id)


class Clock:
    def __init__(self, t):
        self.t = t
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += timedelta(seconds=seconds)


class RunTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite:///:memory:')
        Base.metadata.create_all(self.engine)
        self.store = BrandStockStore(self.engine)
        self.clock = Clock(datetime(2026, 12, 13, 12, 30))  # a Sunday

    def tearDown(self):
        self.engine.dispose()

    def order(self, n=30):
        """Brand ids in the order this week's run visits them (the order rotates weekly)."""
        return [b['id'] for b in rotated(brands(n), self.clock.t.date())]

    def run_week(self, n=30, *, fail=None, totals=None, client=None, **kwargs):
        client = client or FakeClient(self.clock, brands(n), totals, fail)
        report = collect_brand_stock(self.store, client, now=self.clock.now, sleep=self.clock.sleep,
                                     fallback_brands=kwargs.pop('fallback', brands(n)), **kwargs)
        return report, client

    def rows(self):
        with sessionmaker(bind=self.engine)() as s:
            return {(r.observed_on, r.brand_id): r for r in s.query(BrandStockObservation)}

    def test_full_run_stores_every_brand_with_one_request_each_plus_the_list(self):
        report, client = self.run_week(30)
        self.assertEqual(('completed', 31, 30), (report['status'], report['requests_used'], report['observed']))
        self.assertEqual('live', report['brand_list_source'])
        self.assertEqual(30 + 1, len(client.requests))
        rows = self.rows()
        self.assertEqual(30, len(rows))
        row = rows[(date(2026, 12, 13), 7)]
        self.assertEqual(('Marka 7', 1007), (row.brand_name, row.total))
        self.assertIsNotNone(row.collected_at)
        self.assertEqual(sum(1000 + i for i in range(1, 31)), report['total_ads'])
        self.assertEqual(0, exit_code(report))
        self.assertEqual(31, self.store.brand_used(self.clock.t))

    def test_requests_are_at_least_15_seconds_apart(self):
        _, client = self.run_week(12)
        times = [t for _, t in client.requests]
        gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:])]
        self.assertTrue(all(g >= 15 for g in gaps), gaps)
        self.assertLess(max(gaps), 16.5)
        self.assertEqual(len(client.requests) - 1, len(self.clock.sleeps))  # none before the first request

    def test_own_budget_leaves_the_feed_and_panel_counters_alone(self):
        with sessionmaker(bind=self.engine).begin() as s:
            s.add(WebsiteBudget(id=1, day=self.clock.t.date(), search_visits=3, detail_visits=20))
            s.add(MarketPanelBudget(day=self.clock.t.date(), panel_visits=35))
        report, _ = self.run_week(5)
        self.assertEqual('completed', report['status'])
        with sessionmaker(bind=self.engine)() as s:
            budget = s.get(WebsiteBudget, 1)
            self.assertEqual((3, 20), (budget.search_visits, budget.detail_visits))
            self.assertEqual(35, s.get(MarketPanelBudget, self.clock.t.date()).panel_visits)
            self.assertEqual(6, s.get(BrandStockBudget, self.clock.t.date()).brand_visits)

    def test_the_request_cap_stops_the_run_and_keeps_what_it_got(self):
        report, client = self.run_week(30, max_requests=10)
        self.assertEqual(('partial', 'request_cap', 10), (report['status'], report['stopped_reason'], report['requests_used']))
        self.assertEqual(10, len(client.requests))
        self.assertEqual(9, len(self.rows()))  # the list used one request
        self.assertEqual(1, exit_code(report))

    def test_ceilings_cannot_be_raised_by_the_caller(self):
        self.assertEqual(150, MAX_BRAND_REQUESTS)
        with self.assertRaises(ValueError):
            collect_brand_stock(self.store, Mock(), max_requests=151)
        with self.assertRaises(ValueError):
            collect_brand_stock(self.store, Mock(), max_requests=0)
        with self.assertRaises(ValueError):
            self.store.reserve_brand(self.clock.t, 151, 15)
        with self.assertRaises(ValueError):
            self.store.reserve_brand(self.clock.t, 150, 14.9)

    def test_the_daily_counter_survives_a_rerun_so_two_runs_cannot_exceed_the_cap(self):
        first, _ = self.run_week(30, max_requests=10)
        self.assertEqual(10, first['requests_used'])
        second, client = self.run_week(30, max_requests=10)  # same day: counter already at 10
        self.assertEqual(0, second['requests_used'])
        self.assertEqual('budget_exhausted', second['status'])
        self.assertEqual([], client.requests)
        with self.assertRaises(BrandBudgetExhausted):
            self.store.reserve_brand(self.clock.t, 10, 15)

    def test_a_refusal_stops_at_once_and_pauses_everything_for_24_hours(self):
        first, second, third = self.order()[:3]
        client = FakeClient(self.clock, brands(30), fail={third: WebsiteBlocked('HTTP 429')})
        report, _ = self.run_week(client=client)
        self.assertEqual(('paused', 'source_refusal'), (report['status'], report['stopped_reason']))
        self.assertEqual(['list', first, second, third], [k for k, _ in client.requests])  # nothing after the refusal
        self.assertEqual(2, len(self.rows()))  # partial run stores what it got
        self.assertEqual(1, exit_code(report))
        with sessionmaker(bind=self.engine)() as s:
            pause = s.get(WebsiteBudget, 1).pause_until
        self.assertGreaterEqual(pause, self.clock.t + timedelta(hours=23, minutes=59))
        # A rerun while paused makes no request at all ...
        again, client2 = self.run_week(30)
        self.assertEqual(('paused', 'persistent_pause', 0), (again['status'], again['stopped_reason'], again['requests_used']))
        self.assertEqual([], client2.requests)
        self.assertEqual(1, exit_code(again))
        # ... and works again once the pause is over (new day, new counter), continuing from the stored brands.
        self.clock.t += timedelta(hours=24, minutes=1)
        resumed, client3 = self.run_week(30)
        self.assertEqual('completed', resumed['status'])
        self.assertEqual(30, len({k[1] for k in self.rows()}))

    def test_a_refusal_on_the_brand_list_request_makes_no_brand_request(self):
        client = FakeClient(self.clock, brands(30), fail={'list': WebsiteBlocked('HTTP 403')})
        report, _ = self.run_week(client=client)
        self.assertEqual(('paused', 'source_refusal', 1), (report['status'], report['stopped_reason'], report['requests_used']))
        self.assertEqual(['list'], [k for k, _ in client.requests])
        self.assertEqual({}, self.rows())

    def test_an_isolated_read_failure_is_not_retried_and_does_not_stop_the_run(self):
        bad = self.order(10)[3]
        client = FakeClient(self.clock, brands(10), fail={bad: WebsiteReadError('HTTP 500')})
        report, _ = self.run_week(client=client)
        self.assertEqual(('partial', None, 9), (report['status'], report['stopped_reason'], report['observed']))
        self.assertEqual(1, [k for k, _ in client.requests].count(bad))
        self.assertEqual([bad], [f['brand_id'] for f in report['failures']])
        self.assertEqual(0, exit_code(report))  # every brand was tried; one transient failure is not an outage
        self.assertNotIn((date(2026, 12, 13), bad), self.rows())

    def test_three_failures_in_a_row_stop_the_run(self):
        order = self.order(10)
        fail = {i: WebsiteReadError('HTTP 500') for i in order[1:4]}
        report, client = self.run_week(10, fail=fail)
        self.assertEqual(MAX_CONSECUTIVE_FAILURES, 3)
        self.assertEqual(('partial', 'consecutive_failures'), (report['status'], report['stopped_reason']))
        self.assertEqual(['list'] + order[:4], [k for k, _ in client.requests])
        self.assertEqual(1, exit_code(report))

    def test_a_success_resets_the_consecutive_failure_count(self):
        order = self.order(8)
        fail = {order[i]: WebsiteReadError('HTTP 500') for i in (1, 2, 4, 5)}
        report, _ = self.run_week(8, fail=fail)
        self.assertIsNone(report['stopped_reason'])
        self.assertEqual(4, report['observed'])

    def test_an_unreadable_brand_list_falls_back_to_the_committed_cache(self):
        client = FakeClient(self.clock, brands(5), fail={'list': BrandPayloadError('not the list')})
        report, _ = self.run_week(client=client, fallback=brands(7))
        self.assertEqual(('partial', 'cache', 7), (report['status'], report['brand_list_source'], report['observed']))
        self.assertEqual('brand_list', report['failures'][0]['phase'])
        self.assertEqual(0, exit_code(report))

    def test_without_an_injected_fallback_the_committed_file_is_used(self):
        client = FakeClient(self.clock, [], fail={'list': WebsiteReadError('HTTP 500')})
        report = collect_brand_stock(self.store, client, now=self.clock.now, sleep=lambda s: None, max_requests=3)
        self.assertEqual('cache', report['brand_list_source'])
        self.assertEqual(137, report['brands_planned'])  # the real committed list

    def test_rerun_the_same_day_does_not_duplicate_and_skips_brands_already_stored(self):
        first, _ = self.run_week(30)
        again, client = self.run_week(30)
        self.assertEqual(30, len(self.rows()))
        self.assertEqual(('completed', 1, 0, 30), (again['status'], again['requests_used'], again['observed'],
                                                  again['skipped_already_observed']))
        self.assertEqual(['list'], [k for k, _ in client.requests])  # only the brand list was read again

    def test_upsert_updates_the_same_row_instead_of_adding_one(self):
        day = date(2026, 12, 13)
        at = datetime(2026, 12, 13, 12, 31)
        self.assertTrue(self.store.record_total(day, 89, 'Volkswagen', 11977, at))
        self.assertFalse(self.store.record_total(day, 89, 'Volkswagen', 12001, at + timedelta(minutes=5)))
        rows = self.rows()
        self.assertEqual(1, len(rows))
        self.assertEqual(12001, rows[(day, 89)].total)
        self.assertEqual(1, self.store.record_total(day + timedelta(days=7), 89, 'Volkswagen', 12100, at))
        self.assertEqual({89}, self.store.observed_brand_ids(day))

    def test_the_order_rotates_weekly_so_a_stopped_run_does_not_always_skip_the_same_brands(self):
        names = [b['id'] for b in brands(20)]
        week1 = [b['id'] for b in rotated(brands(20), date(2026, 12, 13))]
        week2 = [b['id'] for b in rotated(brands(20), date(2026, 12, 20))]
        self.assertEqual(sorted(names), sorted(week1))
        self.assertNotEqual(week1[0], week2[0])
        self.assertEqual(week1, [b['id'] for b in rotated(brands(20), date(2026, 12, 14))])  # same week, same order
        self.assertEqual([], rotated([], date(2026, 12, 13)))

    def test_exit_codes(self):
        self.assertEqual(0, exit_code({'status': 'skipped', 'stopped_reason': 'migration_not_applied'}))
        self.assertEqual(0, exit_code({'status': 'completed'}))
        for report in ({'status': 'paused', 'stopped_reason': 'source_refusal'}, {'status': 'failed'},
                       {'status': 'budget_exhausted'}, {'status': 'partial', 'stopped_reason': 'request_cap', 'observed': 5},
                       {'status': 'partial', 'stopped_reason': None, 'observed': 0}):
            self.assertEqual(1, exit_code(report), report)


class InstalledTests(unittest.TestCase):
    def test_missing_tables_are_reported_not_raised(self):
        engine = create_engine('sqlite:///:memory:')
        create_website_tables(engine)  # the database as it is before the migration is applied
        store = BrandStockStore(engine)
        self.assertFalse(store.installed())
        create_brand_tables(engine)
        self.assertTrue(store.installed())
        engine.dispose()

    def test_other_database_errors_are_not_hidden(self):
        store = BrandStockStore(create_engine('sqlite:///:memory:'))
        with patch.object(store, 'sessions', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                store.installed()


class CollectorModeTests(unittest.TestCase):
    """scripts/direct_collector.py --brand-stock, with the database, lock and backups replaced."""

    def args(self, state_dir):
        return SimpleNamespace(credentials='c', backup_credentials='b', state_dir=Path(state_dir))

    @contextmanager
    def environment(self, engine, collected=None, backup_calls=None):
        import scripts.direct_collector as module
        fake_db = SimpleNamespace(db_manager=SimpleNamespace(engine=engine, SessionLocal=sessionmaker(bind=engine)))
        client = Mock(side_effect=AssertionError('no OLX client may be built while the tables are missing'))

        @contextmanager
        def lock(db, store):
            yield None
        backups = backup_calls if backup_calls is not None else []
        with patch.dict(sys.modules, {'database.db_manager': fake_db}), \
                patch.object(module, 'private_engine'), patch.object(module, 'preflight', return_value={'ok': True}), \
                patch.object(module, 'pinned_collection', lock), patch.object(module, 'private_json'), \
                patch.object(module, 'backup', side_effect=lambda e, d, tag: backups.append(tag) or {'tag': tag}), \
                patch('scrapers.olx_brand_stock.BrandApiClient', client):
            yield module

    def test_without_the_migration_it_logs_and_exits_zero_before_any_olx_request(self):
        engine = create_engine('sqlite:///:memory:')
        create_website_tables(engine)
        calls = []
        with self.environment(engine, backup_calls=calls) as module, tempfile.TemporaryDirectory() as d, \
                patch('sys.stderr', new_callable=io.StringIO) as err:
            result = {}
            status = module.run_brand_stock(self.args(d), result)
        self.assertEqual(0, status)
        self.assertIn('Brand stock tables are not installed', err.getvalue())
        self.assertEqual('skipped', result['brand_stock']['status'])
        self.assertEqual(0, result['brand_stock']['requests_used'])
        self.assertEqual(['before', 'after'], calls)
        engine.dispose()

    def test_with_the_migration_it_runs_the_collector_and_maps_the_outcome(self):
        engine = create_engine('sqlite:///:memory:')
        Base.metadata.create_all(engine)
        for report, expected in (({'status': 'completed', 'observed': 137}, 0),
                                 ({'status': 'paused', 'stopped_reason': 'source_refusal'}, 1)):
            with self.environment(engine) as module, tempfile.TemporaryDirectory() as d, \
                    patch('scrapers.olx_brand_stock.BrandApiClient', Mock()), \
                    patch('run_brand_stock.collect_brand_stock', return_value=report):
                result = {}
                self.assertEqual(expected, module.run_brand_stock(self.args(d), result))
                self.assertEqual(report, result['brand_stock'])
                self.assertTrue(result['backup_verified'])
        engine.dispose()

    def test_flag_is_exclusive_with_the_daily_modes(self):
        import scripts.direct_collector as module
        base = ['--credentials', 'x', '--backup-credentials', 'y', '--state-dir', '/nonexistent']
        for extra in (['--verify-only'], ['--market-panel']):
            with patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit) as raised:
                module.main(base + ['--brand-stock'] + extra)
            self.assertEqual(2, raised.exception.code)

    def test_attempt_marker_records_the_mode(self):
        import scripts.direct_collector as module
        with patch.object(module, 'run_brand_stock', return_value=0), patch.dict(os.environ), \
                tempfile.TemporaryDirectory() as d, patch('builtins.print'):
            status = module.main(['--credentials', 'x', '--backup-credentials', 'y', '--state-dir', d, '--brand-stock'])
            result = json.loads((Path(d) / 'latest-direct-attempt.json').read_text())
        self.assertEqual(0, status)
        self.assertTrue(result['brand_stock_enabled'])
        self.assertFalse(result['market_panel_enabled'])
        self.assertEqual(0, result['exit_code'])


class BackupCoverageTests(unittest.TestCase):
    def test_brand_tables_are_backed_up_only_when_present(self):
        from scripts.off_vps_backup import covered
        from scripts.off_vps_backup import TABLES as OFF_VPS_TABLES
        from scripts.sync_supabase import OPTIONAL, backup_tables

        class Connection:
            def __init__(self, present):
                self.present = present

            def execute(self, statement, params):
                return SimpleNamespace(scalar=lambda: params['name'].split('.', 1)[1] in self.present)
        self.assertIn('brand_stock_observations', OPTIONAL)
        self.assertIn('brand_stock_budget', OPTIONAL)
        self.assertNotIn('brand_stock_observations', backup_tables(Connection(set())))
        both = backup_tables(Connection({'brand_stock_observations', 'brand_stock_budget'}))
        self.assertEqual(('brand_stock_observations', 'brand_stock_budget'), both[-2:])
        self.assertTrue(covered(set(OFF_VPS_TABLES) | {'brand_stock_observations', 'brand_stock_budget'}))

    def test_canonical_snapshots_accept_the_brand_tables(self):
        from scripts.canonical_backup import covered
        from scripts.sync_supabase import BASE_BACKUP, EVENTS
        base = set(BASE_BACKUP + EVENTS)
        self.assertTrue(covered(base | {'brand_stock_observations', 'brand_stock_budget'}))
        self.assertFalse(covered(base | {'surprise'}))


class OverviewMathTests(unittest.TestCase):
    """The week-over-week logic (the dashboard endpoint tests live in test_brand_overview_api)."""

    @staticmethod
    def row(day, brand, total, name=None):
        return {'observed_on': day, 'brand_id': brand, 'brand_name': name or f'M{brand}', 'total': total}

    def test_orders_by_stock_and_computes_absolute_and_percent_change(self):
        rows = [self.row('2026-12-06', 1, 1000), self.row('2026-12-13', 1, 1100), self.row('2026-12-06', 2, 500),
                self.row('2026-12-13', 2, 450), self.row('2026-12-13', 3, 2000)]
        result = brand_overview(rows)
        self.assertEqual([3, 1, 2], [b['brand_id'] for b in result['brands']])
        by = {b['brand_id']: b for b in result['brands']}
        self.assertEqual((100, 10.0, 1000, '2026-12-06'), (by[1]['change'], by[1]['change_pct'], by[1]['previous_total'], by[1]['previous_on']))
        self.assertEqual((-50, -10.0), (by[2]['change'], by[2]['change_pct']))
        self.assertEqual((None, None, None, None), (by[3]['change'], by[3]['change_pct'], by[3]['previous_total'], by[3]['previous_on']))
        self.assertEqual('2026-12-13', result['observed_on'])
        self.assertEqual('2026-12-06', result['previous_on'])
        self.assertEqual(3550, result['summary']['total_ads'])
        self.assertEqual({'brands': 2, 'now': 1550, 'previous': 1500, 'change': 50, 'change_pct': 3.3},
                         result['summary']['comparable'])

    def test_missing_or_too_old_previous_week_gives_no_change(self):
        for previous in ('2026-12-12', '2026-11-20'):  # 1 day earlier, 23 days earlier
            result = brand_overview([self.row(previous, 1, 10), self.row('2026-12-13', 1, 12)])
            self.assertIsNone(result['brands'][0]['change'], previous)
        self.assertIsNone(brand_overview([self.row('2026-12-13', 1, 12)])['summary']['comparable'])

    def test_previous_total_of_zero_has_no_percent_and_a_shifted_week_still_compares(self):
        result = brand_overview([self.row('2026-12-05', 1, 0), self.row('2026-12-13', 1, 7)])  # 8 days apart
        self.assertEqual((7, None), (result['brands'][0]['change'], result['brands'][0]['change_pct']))

    def test_picks_the_snapshot_closest_to_a_week(self):
        rows = [self.row('2026-12-01', 1, 100), self.row('2026-12-06', 1, 200), self.row('2026-12-13', 1, 300)]
        self.assertEqual('2026-12-06', brand_overview(rows)['brands'][0]['previous_on'])

    def test_tracked_models_link_and_stale_brands_keep_their_own_date(self):
        tracked = tracked_models_by_brand(load_config(DEFAULT_CONFIG).models)
        rows = [self.row('2026-12-13', 89, 12000, 'Volkswagen'), self.row('2026-12-06', 5, 40, 'Old')]
        result = brand_overview(rows, tracked)
        vw, old = result['brands']
        self.assertIn('vw-golf', [m['key'] for m in vw['models']])
        self.assertEqual([], old['models'])
        self.assertEqual('2026-12-06', old['observed_on'])
        self.assertEqual('2026-12-13', result['observed_on'])

    def test_empty_input(self):
        result = brand_overview([])
        self.assertEqual(([], None, None, 0), (result['brands'], result['observed_on'], result['summary']['comparable'],
                                               result['summary']['total_ads']))
        self.assertEqual('Broj oglasa po marki; ne govori koliko se brzo prodaju.', result['caveat'])
        self.assertEqual('Podaci se skupljaju, prvi pregled stiže nakon prve nedjeljne provjere.', result['empty_state'])


@unittest.skipUnless(os.getenv('DEALER_TEST_DATABASE_URL'), 'Requires the throwaway PostgreSQL built from the migrations')
class MigrationTests(unittest.TestCase):
    """CI (telegram-tests.yml) builds the schema from supabase/migrations first; this proves the tables and grants."""

    def setUp(self):
        self.engine = create_engine(os.environ['DEALER_TEST_DATABASE_URL'])
        self.addCleanup(self.engine.dispose)
        # reserve_brand shares website_collection_budget (spacing + pause) with every other OLX visit: isolate that
        # row for these tests and put back whatever was there, so no test depends on, or changes, shared state.
        with self.engine.begin() as c:
            row = c.execute(text('SELECT * FROM website_collection_budget WHERE id = 1')).mappings().first()
            self.saved_budget = dict(row) if row else None
            c.execute(text('DELETE FROM website_collection_budget WHERE id = 1'))
            c.execute(text('DELETE FROM brand_stock_observations'))
            c.execute(text('DELETE FROM brand_stock_budget'))
        self.addCleanup(self.restore)

    def restore(self):
        with self.engine.begin() as c:
            c.execute(text('DELETE FROM brand_stock_observations'))
            c.execute(text('DELETE FROM brand_stock_budget'))
            c.execute(text('DELETE FROM website_collection_budget WHERE id = 1'))
            if self.saved_budget:
                columns = ', '.join(self.saved_budget)
                values = ', '.join(f':{name}' for name in self.saved_budget)
                c.execute(text(f'INSERT INTO website_collection_budget ({columns}) VALUES ({values})'), self.saved_budget)

    def test_store_works_on_the_migrated_schema_and_is_idempotent(self):
        store = BrandStockStore(self.engine)
        self.assertTrue(store.installed())
        day, at = date(2026, 12, 13), datetime(2026, 12, 13, 12, 31)
        self.assertTrue(store.record_total(day, 89, 'Volkswagen', 11977, at))
        self.assertFalse(store.record_total(day, 89, 'Volkswagen', 12000, at))
        with self.engine.connect() as c:
            self.assertEqual([(12000,)], c.execute(text('SELECT total FROM brand_stock_observations')).all())
        self.assertEqual(0, store.reserve_brand(datetime(2026, 12, 13, 12, 30), 150, 15))
        self.assertEqual(1, store.brand_used(datetime(2026, 12, 13, 12, 30)))

    def test_unique_and_check_constraints(self):
        from sqlalchemy.exc import IntegrityError
        with self.engine.begin() as c:
            c.execute(text("INSERT INTO brand_stock_observations(observed_on,brand_id,brand_name,total,collected_at) "
                           "VALUES ('2026-12-13',1,'A',5,now())"))
        for sql in ("INSERT INTO brand_stock_observations(observed_on,brand_id,brand_name,total,collected_at) VALUES ('2026-12-13',1,'A',6,now())",
                    "INSERT INTO brand_stock_observations(observed_on,brand_id,brand_name,total,collected_at) VALUES ('2026-12-13',2,'B',-1,now())"):
            with self.assertRaises(IntegrityError), self.engine.begin() as c:
                c.execute(text(sql))

    def test_roles_collector_writes_app_and_backup_only_read(self):
        with self.engine.begin() as c:
            c.execute(text("INSERT INTO brand_stock_observations(observed_on,brand_id,brand_name,total,collected_at) "
                           "VALUES ('2026-12-13',1,'A',5,now())"))
            checks = {}
            for role in ('car_analyzer_collector', 'car_analyzer_app', 'car_analyzer_backup'):
                for table in ('brand_stock_observations', 'brand_stock_budget'):
                    for privilege in ('SELECT', 'INSERT', 'UPDATE', 'DELETE'):
                        checks[(role, table, privilege)] = c.execute(text('SELECT has_table_privilege(:r, :t, :p)'),
                                                                     {'r': role, 't': table, 'p': privilege}).scalar()
            rls = dict(c.execute(text("SELECT relname, relrowsecurity FROM pg_class WHERE relname LIKE 'brand_stock_%' AND relkind='r'")).all())
        self.assertEqual({'brand_stock_observations': True, 'brand_stock_budget': True}, rls)
        for table in ('brand_stock_observations', 'brand_stock_budget'):
            self.assertTrue(all(checks[('car_analyzer_collector', table, p)] for p in ('SELECT', 'INSERT', 'UPDATE')))
            self.assertFalse(checks[('car_analyzer_collector', table, 'DELETE')])
            for role in ('car_analyzer_app', 'car_analyzer_backup'):
                self.assertTrue(checks[(role, table, 'SELECT')])
                self.assertFalse(any(checks[(role, table, p)] for p in ('INSERT', 'UPDATE', 'DELETE')))


if __name__ == '__main__':
    unittest.main()
