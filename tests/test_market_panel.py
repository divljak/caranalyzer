"""Market panel collection with a fake browser and SQLite. No OLX visits, no live database."""
from copy import deepcopy
from datetime import datetime, timedelta
import json
import tempfile
from pathlib import Path
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.collection_priority import select_priority
from database.db_manager import DatabaseManager
from database.market_panel import (DEFAULT_CONFIG, ConfigError, ListingSpecs, MarketPanelBudget, MarketPanelStore,
                                   ModelPanelListing, ModelStockObservation, PanelBudgetExhausted, load_config,
                                   panel_search_url, parse_config, window_drops)
from database.models import Base, CarListing
from database.website_tracking import ListingDisappearance, SourcePaused, WebsiteBudget
from run_market_panel import collect_panel, rotated
from scrapers.olx_website_collector import WebsiteBlocked, WebsiteReadError, WebsiteDOMTimeout

GOLF = {'brand': '89', 'brands': '89', 'models': '1599'}
PASSAT = {'brand': '89', 'brands': '89', 'models': '1601'}


def config_data(models=None, **budget):
    return {'version': 1,
            'budget': {'feed_search_pages': 3, 'detail_checks': 20, 'panel_searches': 35, 'daily_request_cap': 60,
                       'delay_seconds': 15, **budget},
            'models': models if models is not None else [
                {'key': 'vw-golf', 'make': 'Volkswagen', 'model': 'Golf', 'olx_params': GOLF},
                {'key': 'vw-passat', 'make': 'Volkswagen', 'model': 'Passat', 'olx_params': PASSAT},
                {'key': 'audi-a4', 'make': 'Audi', 'model': 'A4', 'olx_params': None}]}


def model_page(params, ids, total, titles=None, prices=None):
    return dict(url=panel_search_url(params), blocked=False, result_heading=f'{total} oglasa', current_page=1,
                last_page=max(1, -(-total // 50)),
                cards=[dict(url=f'/artikal/golf-{lid}', title=(titles or {}).get(lid, 'VW Golf 7 2.0 TDI DSG'),
                            price=(prices or {}).get(lid, '25.000 KM'), tags=['Dizel', '150.000 km', '2016'],
                            dealer=False) for lid in ids])


class ConfigTests(unittest.TestCase):
    def test_repository_config_is_valid_and_within_the_approved_budget(self):
        config = load_config(DEFAULT_CONFIG)
        b = config.budget
        self.assertEqual(35, len(config.models))
        self.assertLessEqual(b.feed_search_pages + 1 + b.detail_checks + b.panel_searches, b.daily_request_cap)
        self.assertLessEqual(b.daily_request_cap, 60)
        self.assertEqual((35, 5), (b.panel_searches, b.panel_retries))  # one read each + the retry reserve
        self.assertGreaterEqual(b.delay_seconds, 15)
        self.assertEqual(len({m.key for m in config.models}), len(config.models))
        golf = config.by_key()['vw-golf']
        self.assertEqual((2012, 2019), golf.generations['Golf 7'])
        self.assertEqual([], config.missing_olx_params())
        family = config.by_key()['bmw-serija-3'].olx_params['models']
        self.assertIn(',', family)
        self.assertIn('models=' + family, panel_search_url(config.by_key()['bmw-serija-3'].olx_params))

    def test_unconfigured_models_are_listed_as_todo(self):
        self.assertEqual(['audi-a4'], parse_config(config_data()).missing_olx_params())

    def test_ceilings_cannot_be_raised_by_the_file(self):
        for budget in ({'daily_request_cap': 61}, {'panel_searches': 41}, {'panel_retries': 6},
                       {'delay_seconds': 5},
                       {'detail_checks': 21}, {'feed_search_pages': 4}, {'daily_request_cap': 24}):
            with self.assertRaises(ConfigError, msg=budget):
                parse_config(config_data(**budget))

    def test_filters_cannot_override_scope_or_inject(self):
        for params in ({'category_id': '1'}, {'page': '2'}, {'sort_by': 'price'}, {'brand': '89&x=1'}, {}):
            with self.assertRaises(ConfigError, msg=params):
                parse_config(config_data([{'key': 'x-y', 'make': 'X', 'model': 'Y', 'olx_params': params}]))
        with self.assertRaises(ConfigError):
            parse_config(config_data([{'key': 'a-b', 'make': 'A', 'model': 'B'}] * 2))

    def test_search_url_keeps_the_feed_scope(self):
        url = panel_search_url(GOLF)
        self.assertTrue(url.startswith('https://olx.ba/pretraga?category_id=18&sort_by=date&order=desc&page=1&'))
        self.assertIn('models=1599', url)

    def test_set_command_reads_filters_from_a_pasted_url(self):
        from scripts.tracked_models import params_from_url, rank, set_params
        self.assertEqual({'brand': '89', 'models': '1599'},
                         params_from_url('https://olx.ba/pretraga?category_id=18&brand=89&models=1599&page=3'))
        with self.assertRaises(ConfigError):
            params_from_url('https://example.com/pretraga?brand=1')
        with self.assertRaises(ConfigError):
            params_from_url('https://olx.ba/pretraga?category_id=18')
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'c.json'
            path.write_text(json.dumps(config_data()))
            set_params(path, 'audi-a4', 'https://olx.ba/pretraga?category_id=18&brand=7&models=40')
            self.assertEqual([], load_config(path).missing_olx_params())
        ranked = rank([('BMW', '320D'), ('BMW', '318'), ('Mercedes-Benz', 'C 220'), ('Audi', 'A4')])
        self.assertEqual({'make': 'BMW', 'model': 'Serija 3', 'stored_ads': 2}, ranked[0])

    def test_family_filter_keeps_the_comma_list_as_one_param(self):
        # OLX's family '(Svi)' option puts every sub-model id in a single models= value.
        from urllib.parse import parse_qsl, urlsplit
        from scripts.tracked_models import params_from_url, set_params
        family = ('129,1697,2002,8614,2001,139,2000,138,1999,137,'
                  '1998,136,135,134,1997,133,1869,132,131,130')  # 88 chars, BMW Serija 3
        self.assertGreater(len(family), 60)
        pasted = f'https://olx.ba/pretraga?category_id=18&brand=11&brands=11&models={family}'
        params = params_from_url(pasted)
        self.assertEqual(family, params['models'])
        self.assertEqual(['129,1697,2002,8614,2001,139,2000,138,1999,137,1998,136,135,134,1997,133,1869,132,131,130'],
                         [v for k, v in params.items() if k == 'models'])
        parse_config(config_data([{'key': 'bmw-serija-3', 'make': 'BMW', 'model': 'Serija 3',
                                   'olx_params': params}]))
        built = panel_search_url(params)
        query = parse_qsl(urlsplit(built).query, keep_blank_values=True)
        self.assertEqual(1, sum(1 for k, _ in query if k == 'models'))
        self.assertEqual(family, dict(query)['models'])
        self.assertIn('models=' + family, built)
        self.assertNotIn('models=130', built.replace('models=' + family, ''))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'c.json'
            path.write_text(json.dumps(config_data([
                {'key': 'bmw-serija-3', 'make': 'BMW', 'model': 'Serija 3', 'olx_params': None}])))
            set_params(path, 'bmw-serija-3', pasted)
            stored = load_config(path).by_key()['bmw-serija-3'].olx_params
            self.assertEqual(family, stored['models'])
            self.assertIn('models=' + family, panel_search_url(stored))


class WindowTests(unittest.TestCase):
    def test_ad_missing_above_the_floor_is_dropped(self):
        # B vanished while older C and D are still on page 1: B was not pushed down.
        self.assertEqual(['B'], window_drops(['A', 'B', 'C', 'D'], ['N1', 'A', 'C', 'D']))

    def test_ads_pushed_below_the_page_are_not_dropped(self):
        self.assertEqual([], window_drops(['A', 'B', 'C', 'D'], ['N1', 'N2', 'A', 'B']))

    def test_renewed_ad_at_the_top_cannot_raise_the_floor(self):
        # D was renewed (jumped to the top); C was pushed down. Floor comes from the bottom (B).
        self.assertEqual([], window_drops(['A', 'B', 'C', 'D'], ['D', 'N1', 'A', 'B']))

    def test_no_overlap_or_no_baseline(self):
        self.assertEqual([], window_drops(['A', 'B'], ['N1', 'N2']))
        self.assertEqual([], window_drops([], ['N1']))


class PanelRunTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite:///:memory:')
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine)
        self.db = DatabaseManager.__new__(DatabaseManager)
        self.db.engine, self.db.SessionLocal = self.engine, self.sessions
        self.store = MarketPanelStore(self.engine)
        self.clock = datetime(2026, 12, 1, 8, 0)
        self.config = parse_config(config_data())
        self.pages = {}
        self.visits = []
        self.sleeps = []
        self.run_id = self.store.start_run('direct-test', self.clock, 'feed', 3, 20)

    def tearDown(self):
        self.engine.dispose()

    def now(self):
        self.clock += timedelta(seconds=20)
        return self.clock

    def browser(self, failing=None):
        test = self

        class Browser:
            restarts = 0

            def read(self, url, kind):
                test.visits.append((url, kind))
                if failing:
                    raise failing
                return deepcopy(test.pages[url])

            def restart(self):
                Browser.restarts += 1
        return Browser()

    def run_day(self, golf_ids, golf_total=600, passat_ids=('900001',), passat_total=300, browser=None, config=None):
        self.pages = {panel_search_url(GOLF): model_page(GOLF, golf_ids, golf_total),
                      panel_search_url(PASSAT): model_page(PASSAT, passat_ids, passat_total)}
        return collect_panel(self.db, self.store, browser or self.browser(), config or self.config,
                             run_id=self.run_id, now=self.now, sleep=self.sleeps.append)

    def next_day(self):
        self.clock = self.clock.replace(hour=8, minute=0) + timedelta(days=1)

    def test_one_request_per_configured_model_and_unconfigured_ones_are_skipped(self):
        report = self.run_day(['800001', '800002'])
        self.assertEqual('completed', report['status'])
        self.assertEqual(2, len(self.visits))
        self.assertTrue(all(kind == 'search' for _, kind in self.visits))
        self.assertEqual(['audi-a4'], report['skipped_unconfigured'])
        self.assertEqual(0, report['new_listings'])  # no baseline on day one
        with self.sessions() as s:
            stock = {o.model_key: o.source_total for o in s.query(ModelStockObservation)}
            self.assertEqual({'vw-golf': 600, 'vw-passat': 300}, stock)
            golf = s.get(ModelPanelListing, '800001')
            self.assertEqual(('vw-golf', 1, True, 25000), (golf.model_key, golf.first_rank, golf.entered_at_start,
                                                          golf.first_price))
            self.assertEqual(3, s.query(CarListing).count())
            spec = s.get(ListingSpecs, '800001')
            self.assertEqual(('2.0 TDI', 'automatic', 'DSG'), (spec.engine_token, spec.gearbox, spec.gearbox_detail))
            self.assertEqual(2, s.get(MarketPanelBudget, self.clock.date()).panel_visits)

    def test_a_legitimately_empty_model_is_read_and_skipped_on_the_fallback(self):
        from unittest.mock import patch
        from scripts.direct_collector import panel_coverage
        report = self.run_day([], golf_total=0)
        self.assertEqual(('completed', 2), (report['status'], report['observed']))
        with self.sessions() as s:
            obs = s.query(ModelStockObservation).filter_by(model_key='vw-golf').one()
            self.assertEqual((0, 0), (obs.source_total, obs.page_listings))
        with patch('run_website_sync.utcnow', return_value=self.clock):
            self.assertEqual({'tracked': 2, 'read': 2, 'missing': []}, panel_coverage(self.store, self.config))
        self.visits.clear()
        self.assertEqual(0, self.run_day([], golf_total=0)['attempted'])
        self.assertEqual([], self.visits)

    def test_new_ads_and_window_drops_are_recorded_and_open_priority_events(self):
        self.run_day(['800001', '800002', '800003', '800004'])
        self.next_day()
        report = self.run_day(['800010', '800001', '800003', '800004'], golf_total=601)
        golf = next(m for m in report['models'] if m['model_key'] == 'vw-golf')
        self.assertEqual((1, 1, 601), (golf['new_listings'], golf['dropped'], golf['source_total']))
        with self.sessions() as s:
            self.assertIsNotNone(s.get(ModelPanelListing, '800002').dropped_at)
            self.assertFalse(s.get(ModelPanelListing, '800010').entered_at_start)
            events = {(e.listing_id, e.reappeared_on is None) for e in s.query(ListingDisappearance)}
            self.assertEqual({('800002', True)}, events)
            obs = s.query(ModelStockObservation).filter_by(model_key='vw-golf', observed_on=self.clock.date()).one()
            self.assertEqual((1, 1, 1, ['800010', '800001', '800003', '800004']),
                             (obs.new_listings, obs.dropped_listings, obs.days_since_previous, json.loads(obs.listing_ids)))
        # The ad shows up again (renewed): the drop and the event are cleared.
        self.next_day()
        self.run_day(['800002', '800010', '800001', '800003'])
        with self.sessions() as s:
            self.assertIsNone(s.get(ModelPanelListing, '800002').dropped_at)
            self.assertEqual(2, s.get(ModelPanelListing, '800002').sightings)
            self.assertTrue(all(e.reappeared_on is not None for e in s.query(ListingDisappearance)))

    def test_saturated_inflow_is_flagged(self):
        self.run_day(['800001'])
        self.next_day()
        self.run_day(['800005', '800006'])
        with self.sessions() as s:
            obs = s.query(ModelStockObservation).filter_by(model_key='vw-golf', observed_on=self.clock.date()).one()
            self.assertTrue(obs.inflow_saturated)

    def test_visits_are_spaced_15_seconds(self):
        self.run_day(['800001'])
        # The clock moves 20 s per call but reserve() is called back-to-back, so spacing waits are applied.
        self.assertTrue(all(w <= 15 for w in self.sleeps))
        with self.sessions() as s:
            self.assertIsNotNone(s.get(WebsiteBudget, 1).last_visit_at)

    def test_refusal_pauses_everything_for_24_hours_and_stops_at_once(self):
        report = self.run_day(['800001'], browser=self.browser(failing=WebsiteBlocked('refused')))
        self.assertEqual(('paused', 'source_refusal'), (report['status'], report['stopped_reason']))
        self.assertEqual(1, len(self.visits))
        with self.sessions() as s:
            pause = s.get(WebsiteBudget, 1).pause_until
            self.assertGreaterEqual(pause, self.clock + timedelta(hours=23))
        # Next run inside the pause makes no visit at all.
        self.visits.clear()
        report = self.run_day(['800001'])
        self.assertEqual(('paused', 'persistent_pause'), (report['status'], report['stopped_reason']))
        self.assertEqual([], self.visits)

    def test_blocked_page_marker_also_stops(self):
        self.pages = {}
        page = model_page(GOLF, ['800001'], 600)
        page['blocked'] = True

        class Browser:
            def read(_, url, kind):
                self.visits.append(url)
                return page
        report = collect_panel(self.db, self.store, Browser(), self.config, run_id=self.run_id, now=self.now,
                               sleep=lambda s: None)
        self.assertEqual('source_refusal', report['stopped_reason'])
        self.assertEqual(1, len(self.visits))

    def test_read_failures_skip_the_model_and_three_in_a_row_stop(self):
        models = [{'key': f'm-{i}', 'make': 'VW', 'model': f'M{i}', 'olx_params': {'models': str(i)}} for i in range(6)]
        config = parse_config(config_data(models))
        report = collect_panel(self.db, self.store, self.browser(failing=WebsiteReadError('not ready')), config,
                               run_id=self.run_id, now=self.now, sleep=lambda s: None)
        self.assertEqual(('partial', 'consecutive_failures', 3), (report['status'], report['stopped_reason'],
                                                                    len(self.visits)))

    def flaky(self, timeouts):
        """A browser whose read of a model URL times out the given number of times."""
        test, left = self, dict(timeouts)

        class Browser:
            restarts = 0

            def read(self, url, kind):
                test.visits.append((url, kind))
                if left.get(url, 0):
                    left[url] -= 1
                    raise WebsiteDOMTimeout('slow')
                return deepcopy(test.pages[url])

            def restart(self):
                Browser.restarts += 1
        return Browser()

    def test_a_timed_out_model_is_retried_once_after_a_pause(self):
        browser = self.flaky({panel_search_url(GOLF): 1})
        report = self.run_day(['800001'], browser=browser, config=parse_config(config_data(panel_retries=5)))
        self.assertEqual(('completed', 2, 1, []), (report['status'], report['observed'], report['retries'],
                                                   report['failures']))
        self.assertEqual((3, 1), (len(self.visits), browser.restarts))
        self.assertEqual(2, len({url for url, _ in self.visits[:2]}))  # all first reads precede the retry
        self.assertIn(60, self.sleeps)
        with self.sessions() as s:
            self.assertEqual(3, s.get(MarketPanelBudget, self.clock.date()).panel_visits)  # the retry is counted

    def test_a_model_that_times_out_twice_is_skipped_and_the_next_one_is_read(self):
        report = self.run_day(['800001'], browser=self.flaky({panel_search_url(GOLF): 9}),
                              config=parse_config(config_data(panel_retries=5)))
        self.assertEqual(('partial', 1, 1), (report['status'], report['observed'], report['retries']))
        self.assertEqual([('vw-golf', 'dom_timeout', 2)],
                         [(f['model_key'], f['reason'], f['attempts']) for f in report['failures']])
        self.assertEqual(['vw-passat'], [m['model_key'] for m in report['models']])

    def test_a_retry_pass_does_not_count_the_same_model_as_a_third_consecutive_failure(self):
        # Both first reads fail; the first retry still fails, but the second model can recover.
        order = rotated([m for m in self.config.models if m.configured], self.clock.date())
        browser = self.flaky({panel_search_url(order[0].olx_params): 9,
                              panel_search_url(order[1].olx_params): 1})
        report = self.run_day(['800001'], browser=browser, config=parse_config(config_data(panel_retries=5)))
        self.assertEqual(('partial', 1, 2, None),
                         (report['status'], report['observed'], report['retries'], report['stopped_reason']))
        self.assertEqual([order[0].key], [f['model_key'] for f in report['failures']])

    def test_retries_preserve_a_fallback_visit_for_each_missing_model(self):
        models = [{'key': f'm-{i}', 'make': 'VW', 'model': f'M{i}', 'olx_params': {'models': str(i)}} for i in range(8)]
        config = parse_config(config_data(models, panel_searches=8, panel_retries=3))
        self.pages = {panel_search_url({'models': str(i)}):
                      model_page({'models': str(i)}, [f'70000{i}'], 10) for i in range(8)}
        order = [m.olx_params for m in rotated(config.models, self.clock.date())]
        browser = self.flaky({panel_search_url(order[i]): 9 for i in (0, 2, 4, 6)})
        report = collect_panel(self.db, self.store, browser, config, run_id=self.run_id, now=self.now,
                               sleep=self.sleeps.append)
        # Four misses exceed the three spare visits: none may be spent on immediate retries.
        self.assertEqual((8, 0, 4, 8), (report['attempted'], report['retries'], report['observed'], len(self.visits)))

    def test_parse_errors_and_refusals_are_not_retried(self):
        config = parse_config(config_data(panel_retries=5))
        report = self.run_day(['800001'], browser=self.browser(failing=WebsiteReadError('not ready')), config=config)
        self.assertEqual((0, 2), (report['retries'], len(self.visits)))
        self.visits.clear()
        report = self.run_day(['800001'], browser=self.browser(failing=WebsiteBlocked('refused')), config=config)
        self.assertEqual(('paused', 0, 1), (report['status'], report['retries'], len(self.visits)))

    def test_panel_budget_and_daily_cap_are_hard_limits(self):
        config = parse_config(config_data(panel_searches=1))
        report = self.run_day(['800001'], config=config)
        self.assertEqual((1, 'panel_budget'), (len(self.visits), report['stopped_reason']))
        # The feed already used 3 pages + 20 ad pages today and the panel 1 search: 24 requests.
        with self.store.sessions.begin() as s:
            row = s.get(WebsiteBudget, 1)
            row.day, row.search_visits, row.detail_visits = self.clock.date(), 3, 20
        self.store.reserve_panel(self.clock, 35, 25, 15)  # the 25th request still fits a cap of 25
        with self.assertRaises(PanelBudgetExhausted):
            self.store.reserve_panel(self.clock + timedelta(minutes=1), 35, 25, 15)
        with self.assertRaises(ValueError):
            self.store.reserve_panel(self.clock, 35, 61, 15)
        with self.assertRaises(ValueError):
            self.store.reserve_panel(self.clock, 35, 60, 10)

    def test_reserve_refuses_during_pause(self):
        self.store.pause(self.clock)
        with self.assertRaises(SourcePaused):
            self.store.reserve_panel(self.clock + timedelta(hours=1), 35, 60, 15)

    def test_detail_check_fills_specs_from_ad_labels(self):
        from tests.test_website_sync import detail_page
        from scrapers.olx_website_collector import parse_detail
        self.run_day(['79589391'])
        result = parse_detail(detail_page('79589391'), '79589391')
        result['evidence']['attributes'].update({'Kubikaža': '1.4', 'Snaga motora (KW)': '63'})
        self.db.upsert_verified_listing(result['listing'], observed_at=self.clock)
        self.store.record_check(self.run_id, '79589391', self.clock, result)
        with self.sessions() as s:
            spec = s.get(ListingSpecs, '79589391')
            self.assertEqual((1.4, 63, 'petrol', 'manual', 'detail+title'),
                             (float(spec.engine_liters), spec.power_kw, spec.fuel, spec.gearbox, spec.source))
        # A later title-only sighting does not overwrite ad-page fields.
        self.store.upsert_specs('79589391', {'engine_liters': 2.0, 'source': 'title'}, self.clock)
        with self.sessions() as s:
            self.assertEqual(1.4, float(s.get(ListingSpecs, '79589391').engine_liters))

    def test_rotation_changes_the_first_model_each_day(self):
        models = ['a', 'b', 'c']
        self.assertNotEqual(rotated(models, datetime(2026, 12, 1).date()), rotated(models, datetime(2026, 12, 2).date()))
        self.assertEqual([], rotated([], datetime(2026, 12, 1).date()))

    def test_attach_report_keeps_feed_status(self):
        from database.website_tracking import WebsiteRun
        self.store.finish_run(self.run_id, self.clock, {'status': 'completed', 'search_attempted': 3, 'detail_attempted': 0,
                                                        'discovery_complete': 1, 'details_completed': 0,
                                                        'observations': 1, 'new_listings': 1, 'errors': 0})
        self.store.attach_panel_report(self.run_id, {'status': 'completed', 'observed': 2})
        with self.sessions() as s:
            run = s.get(WebsiteRun, self.run_id)
            self.assertEqual('completed', run.status)
            self.assertEqual({'status': 'completed', 'observed': 2}, json.loads(run.report)['market_panel'])


class PriorityLaneTests(unittest.TestCase):
    NOW = datetime(2026, 12, 10, 8)

    def row(self, lid, **extra):
        return {'listing_id': lid, 'source': 'olx.ba', 'collection_method': 'olx_website', 'make': 'VW', 'model': 'Golf',
                'recognized_model': True, 'year': 2016, 'mileage': 1, 'fuel_type': 'diesel', 'transmission': 'manual',
                'first_seen_at': self.NOW - timedelta(days=60), 'last_checked_at': self.NOW - timedelta(days=40),
                'details_checked_at': self.NOW - timedelta(days=40), **extra}

    def test_panel_drops_go_before_older_feed_disappearances(self):
        rows = [self.row('1', search_missing_since=self.NOW - timedelta(days=9)),
                # A panel ad whose open event comes from the feed window only: no head start.
                self.row('4', search_missing_since=self.NOW - timedelta(days=8), panel_model_key='vw-golf',
                         panel_first_seen_at=self.NOW - timedelta(days=9)),
                self.row('2', search_missing_since=self.NOW - timedelta(days=1), panel_model_key='vw-golf',
                         panel_first_seen_at=self.NOW - timedelta(days=3), panel_dropped_at=self.NOW - timedelta(days=1))]
        rows.append(self.row('3'))
        plan = select_priority(rows, self.NOW, 20, max_selected=4)  # slot 4 is the protected oldest-attempt slot
        self.assertEqual([('2', 'search_disappeared'), ('1', 'search_disappeared'), ('4', 'search_disappeared')],
                         [(s['listing_id'], s['reason']) for s in plan['selected'][:3]])

    def test_old_panel_ads_without_a_day_30_sighting_get_a_capped_followup_lane(self):
        old = self.NOW - timedelta(days=40)
        rows = [self.row(str(i), panel_model_key='vw-golf', panel_first_seen_at=old,
                         last_verified_at=old + timedelta(days=2)) for i in range(10)]
        # Plenty of plain rotation, attempted longer ago, so the aging slots take those.
        rows += [self.row(str(100 + i), last_checked_at=self.NOW - timedelta(days=50)) for i in range(40)]
        plan = select_priority(rows, self.NOW, 20)
        reasons = [s['reason'] for s in plan['selected']]
        self.assertEqual(int(20 * 0.3), reasons.count('panel_followup'))
        # Seen after day 30 or being removed: no follow-up needed.
        rows = [self.row('7', panel_model_key='vw-golf', panel_first_seen_at=old, last_verified_at=old + timedelta(days=31)),
                self.row('8', panel_model_key='vw-golf', panel_first_seen_at=old, status='removed_unconfirmed')]
        self.assertNotIn('panel_followup', select_priority(rows, self.NOW, 20)['priority_counts'])

    def test_without_panel_columns_the_queue_is_unchanged(self):
        rows = [self.row(str(i)) for i in range(5)]
        plan = select_priority(rows, self.NOW, 20)
        self.assertEqual({'tracked_rotation': 5}, plan['priority_counts'])


class BackupCoverageTests(unittest.TestCase):
    def test_events_always_and_panel_tables_only_when_present(self):
        from scripts.sync_supabase import backup_tables

        class Connection:
            def __init__(self, present):
                self.present = present

            def execute(self, statement, params):
                class Result:
                    def __init__(self, value):
                        self.value = value

                    def scalar(self):
                        return self.value
                return Result(params['name'].split('.', 1)[1] in self.present)
        before = backup_tables(Connection(set()))
        self.assertIn('listing_disappearances', before)
        self.assertNotIn('model_stock_observations', before)
        after = backup_tables(Connection({'model_stock_observations', 'model_panel_listings', 'listing_specs',
                                          'market_panel_budget'}))
        self.assertEqual(before + ('model_stock_observations', 'model_panel_listings', 'listing_specs',
                                   'market_panel_budget'), after)
        self.assertLess(after.index('car_listings'), after.index('listing_disappearances'))

    def test_verify_accepts_old_and_new_snapshots_but_not_unknown_tables(self):
        import gzip
        from scripts.sync_supabase import BASE_BACKUP, digest
        from scripts.verify_delivery_backup import verify
        with tempfile.TemporaryDirectory() as d:
            for names, ok in ((BASE_BACKUP, True), (BASE_BACKUP + ('listing_disappearances', 'listing_specs'), True),
                              (BASE_BACKUP + ('surprise',), False), (BASE_BACKUP[1:], False)):
                tables = {n: [] for n in names}
                path = Path(d) / 'snap.json.gz'
                path.write_bytes(gzip.compress(json.dumps({'format': 1, 'tables': tables,
                                                           'checksums': {n: digest([]) for n in names}}).encode()))
                if ok:
                    self.assertEqual(len(names), len(verify(path)))
                else:
                    with self.assertRaises(ValueError):
                        verify(path)


if __name__ == '__main__':
    unittest.main()
