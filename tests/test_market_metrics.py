"""Market-panel metrics on fixtures: gates, labels, stock trend and empty data. No network."""
from datetime import date, datetime, timedelta
import unittest

from database.market_panel import TrackedModel
import market_metrics as mm

NOW = datetime(2026, 12, 31, 12)
GOLF = TrackedModel(key='vw-golf', make='Volkswagen', model='Golf', label='VW Golf',
                    generations={'Golf 7': (2012, 2019)}, engine_hints=('2.0 TDI',), year_hint=(2004, 2020))
PASSAT = TrackedModel(key='vw-passat', make='Volkswagen', model='Passat', label='VW Passat')
MODELS = [GOLF, PASSAT]


def ad(lid, model_key='vw-golf', first_days_ago=40, gone_after=None, basis='window', price=20000, first_price=None,
       year=2016, engine='2.0 TDI', mileage=150000, start_day=False, seen_days_ago=None):
    first = NOW - timedelta(days=first_days_ago)
    row = {'listing_id': str(lid), 'model_key': model_key, 'panel_first_seen_at': first, 'first_seen_at': first,
           'panel_last_seen_at': first, 'last_verified_at': first, 'last_listed_at': None, 'dropped_at': None,
           'entered_at_start': start_day, 'title': f'VW {lid}', 'year': year, 'mileage': mileage, 'price': price,
           'price_status': 'priced', 'first_price': first_price or price, 'status': 'listed',
           'unavailable_since': None, 'last_success_at': None, 'engine_token': engine, 'spec_fuel': 'diesel',
           'gearbox': 'manual', 'power_kw': 110}
    if seen_days_ago is not None:
        row['last_verified_at'] = NOW - timedelta(days=seen_days_ago)
    if gone_after is not None:
        gone = first + timedelta(days=gone_after)
        if basis == 'window':
            row['dropped_at'] = gone
            row['last_verified_at'] = min(row['last_verified_at'], gone - timedelta(hours=1))
        else:
            row['status'] = 'removed_unconfirmed' if basis == 'confirmed' else 'unavailable_pending'
            row['unavailable_since'] = gone
    return row


def observations(model_key='vw-golf', days=30, start=500, end=500, new_per_day=10):
    rows = []
    for i in range(days):
        day = NOW.date() - timedelta(days=days - 1 - i)
        rows.append({'model_key': model_key, 'observed_on': day, 'source_total': round(start + (end - start) * i / max(1, days - 1)),
                     'page_listings': 50, 'new_listings': None if i == 0 else new_per_day, 'dropped_listings': 0,
                     'days_since_previous': None if i == 0 else 1, 'inflow_saturated': False})
    return rows


class HelperTests(unittest.TestCase):
    def test_percentile_matches_percentile_cont(self):
        self.assertEqual(2.5, mm.percentile([1, 2, 3, 4], 0.5))
        self.assertEqual(1.75, mm.percentile([1, 2, 3, 4], 0.25))
        self.assertIsNone(mm.percentile([], 0.5))
        self.assertEqual(7, mm.percentile([7, None], 0.5))

    def test_three_year_bands(self):
        self.assertEqual((2012, 2014), mm.year_band(2013))
        self.assertEqual((2015, 2017), mm.year_band(2015))
        self.assertEqual((2009, 2011), mm.year_band(2011))
        self.assertIsNone(mm.year_band(None))
        self.assertEqual('2012–2014', mm.band_label((2012, 2014)))


class ListingFactTests(unittest.TestCase):
    def test_gone_bases(self):
        self.assertEqual('window', mm.listing_facts(ad(1, gone_after=5), NOW)['gone_basis'])
        self.assertEqual('confirmed', mm.listing_facts(ad(2, gone_after=5, basis='confirmed'), NOW)['gone_basis'])
        self.assertEqual('pending', mm.listing_facts(ad(3, gone_after=5, basis='pending'), NOW)['gone_basis'])
        self.assertAlmostEqual(5, mm.listing_facts(ad(1, gone_after=5), NOW)['days_listed'])

    def test_window_drop_seen_again_later_is_not_gone(self):
        row = ad(1, gone_after=5)
        row['last_listed_at'] = row['dropped_at'] + timedelta(days=1)
        self.assertIsNone(mm.listing_facts(row, NOW)['gone_at'])

    def test_left_censored_start_has_no_days_on_market(self):
        fact = mm.listing_facts(ad(1, gone_after=5, start_day=True), NOW)
        self.assertFalse(fact['start_known'])
        self.assertIsNone(fact['days_listed'])
        # ...unless our feed saw it well before the panel did.
        row = ad(2, gone_after=5, start_day=True)
        row['first_seen_at'] = row['panel_first_seen_at'] - timedelta(days=3)
        self.assertTrue(mm.listing_facts(row, NOW)['start_known'])

    def test_thirty_day_outcome_needs_evidence(self):
        self.assertEqual('gone', mm.listing_facts(ad(1, gone_after=10), NOW)['outcome_30d'])
        self.assertEqual('listed', mm.listing_facts(ad(2, first_days_ago=40, seen_days_ago=5), NOW)['outcome_30d'])
        self.assertIsNone(mm.listing_facts(ad(3, first_days_ago=40), NOW)['outcome_30d'])  # fate unknown
        self.assertIsNone(mm.listing_facts(ad(4, first_days_ago=10, seen_days_ago=1), NOW)['outcome_30d'])  # too young

    def test_unpriced_and_price_drop(self):
        row = ad(1, price=18000, first_price=20000)
        self.assertEqual(10.0, mm.listing_facts(row, NOW)['drop_pct'])
        row['price_status'] = 'missing'
        self.assertIsNone(mm.listing_facts(row, NOW)['price'])


class StockTests(unittest.TestCase):
    def test_trend_and_turnover(self):
        s = mm.stock_summary(observations(start=400, end=500, days=31), NOW.date())
        self.assertEqual(500, s['current'])
        self.assertEqual('up', s['trend'])
        self.assertAlmostEqual(0.25, s['change_30d'], places=2)
        self.assertEqual(31, s['panel_days'])
        # 10 new/day, stock +100 over 30 days -> outflow ~6.7/day, average stock ~450 -> ~68 days.
        self.assertEqual(10.0, s['turnover']['arrivals_per_day'])
        self.assertAlmostEqual(68, s['turnover']['estimated_days'], delta=2)

    def test_flat_short_and_empty(self):
        s = mm.stock_summary(observations(days=8), NOW.date())
        self.assertEqual('flat', s['trend'])
        self.assertIsNone(s['change_30d'])
        self.assertIsNone(s['turnover']['estimated_days'])  # under 14 days of arrivals
        empty = mm.stock_summary([], NOW.date())
        self.assertEqual((None, 0, None), (empty['current'], empty['panel_days'], empty['trend']))

    def test_growing_stock_without_outflow_has_no_estimate(self):
        s = mm.stock_summary(observations(start=100, end=500, new_per_day=5), NOW.date())
        self.assertIsNone(s['turnover']['estimated_days'])


class LabelTests(unittest.TestCase):
    def stock(self, change_30d=0.0, panel_days=30):
        return {'current': 500, 'change_7d': 0.0, 'change_30d': change_30d, 'trend': 'flat', 'panel_days': panel_days,
                'turnover': {'estimated_days': None, 'upper_bound': False}}

    def facts(self, rows):
        return [mm.listing_facts(r, NOW) for r in rows]

    def test_gate_withholds_labels(self):
        few = self.facts([ad(i, gone_after=5) for i in range(9)])
        g = mm.group_metrics(few, self.stock())
        self.assertEqual((mm.CONFIDENCE_NONE, None, 9), (g['confidence'], g['speed'], g['n_gone']))
        enough = self.facts([ad(i, gone_after=5) for i in range(12)])
        g = mm.group_metrics(enough, self.stock(panel_days=20))
        self.assertEqual((mm.CONFIDENCE_NONE, None), (g['confidence'], g['speed']))

    def test_fast_medium_slow_avoid(self):
        fast = mm.group_metrics(self.facts([ad(i, gone_after=7) for i in range(12)]), self.stock())
        self.assertEqual((mm.LABEL_FAST, mm.CONFIDENCE_ROUGH), (fast['speed'], fast['confidence']))
        medium = mm.group_metrics(self.facts([ad(i, first_days_ago=80, gone_after=30) for i in range(12)]), self.stock())
        self.assertEqual(mm.LABEL_MEDIUM, medium['speed'])
        slow_rows = [ad(i, first_days_ago=90, gone_after=60, price=18000, first_price=20000) for i in range(12)]
        slow = mm.group_metrics(self.facts(slow_rows), self.stock(change_30d=0.0))
        self.assertEqual(mm.LABEL_SLOW, slow['speed'])
        avoid = mm.group_metrics(self.facts(slow_rows), self.stock(change_30d=0.15))
        self.assertEqual(mm.LABEL_AVOID, avoid['speed'])
        self.assertEqual(10.0, avoid['avg_drop_pct'])
        steady_prices = [ad(i, first_days_ago=90, gone_after=60) for i in range(12)]
        self.assertEqual(mm.LABEL_SLOW, mm.group_metrics(self.facts(steady_prices), self.stock(0.15))['speed'])

    def test_low_30_day_share_makes_fast_median_slow(self):
        rows = [ad(i, gone_after=5) for i in range(10)]
        rows += [ad(100 + i, first_days_ago=60, seen_days_ago=1) for i in range(40)]  # still listed after 30 days
        g = mm.group_metrics(self.facts(rows), self.stock())
        self.assertAlmostEqual(0.2, g['gone_share_30d'])
        self.assertEqual(mm.LABEL_MEDIUM, g['speed'])  # 20 % is not under the 20 % slow line, not >= 40 % fast
        rows += [ad(200 + i, first_days_ago=60, seen_days_ago=1) for i in range(20)]
        self.assertEqual(mm.LABEL_SLOW, mm.group_metrics(self.facts(rows), self.stock())['speed'])

    def test_reliable_needs_30_gone_and_28_days(self):
        rows = [ad(i, gone_after=5) for i in range(30)]
        self.assertEqual(mm.CONFIDENCE_RELIABLE, mm.group_metrics(self.facts(rows), self.stock(panel_days=28))['confidence'])
        self.assertEqual(mm.CONFIDENCE_ROUGH, mm.group_metrics(self.facts(rows), self.stock(panel_days=27))['confidence'])

    def test_prices_use_active_ads_only(self):
        rows = [ad(1, first_days_ago=3, seen_days_ago=1, price=10000), ad(2, first_days_ago=3, seen_days_ago=1, price=20000),
                ad(3, first_days_ago=3, seen_days_ago=1, price=30000), ad(4, gone_after=1, price=99000)]
        g = mm.group_metrics(self.facts(rows), self.stock())
        self.assertEqual((20000, 15000, 25000, 3), (g['price_median'], g['price_p25'], g['price_p75'], g['n_active_priced']))
        self.assertEqual(99000, g['last_price_median'])


class DashboardTests(unittest.TestCase):
    def test_empty_data(self):
        d = mm.dashboard(MODELS, [], [], NOW)
        self.assertEqual(([], [], [], False, 0), (d['ranked'], d['avoid'], d['collecting'], d['ready'], d['panel_days']))
        self.assertIsNone(d['last_observed_on'])
        self.assertIn('Nestao oglas ≠ potvrđena prodaja.', d['caveats'])
        lookup = mm.model_lookup(GOLF, [], [], NOW)
        self.assertEqual((0, None, None, [], []), (lookup['summary']['n'], lookup['summary']['price_median'],
                                                  lookup['summary']['stock'], lookup['cheapest'], lookup['points']))

    def test_ranking_avoid_and_collecting(self):
        rows = [ad(i, gone_after=6) for i in range(12)]                                    # golf 2015-17 2.0 TDI fast
        rows += [ad(100 + i, gone_after=20, engine='1.6 TDI') for i in range(12)]           # golf 1.6 TDI medium
        rows += [ad(200 + i, model_key='vw-passat', first_days_ago=90, gone_after=70, price=15000, first_price=17000)
                 for i in range(12)]                                                        # passat avoid
        rows += [ad(300, engine=None, year=2008)]                                           # tiny group
        obs = observations(days=30) + observations('vw-passat', days=30, start=300, end=360)
        d = mm.dashboard(MODELS, obs, rows, NOW)
        self.assertTrue(d['ready'])
        self.assertEqual([('vw-golf', '2.0 TDI'), ('vw-golf', '1.6 TDI')], [(g['model_key'], g['engine']) for g in d['ranked']])
        self.assertEqual(['vw-passat'], [g['model_key'] for g in d['avoid']])
        self.assertEqual('motor nepoznat', d['collecting'][0]['engine'])
        self.assertEqual('2015–2017', d['ranked'][0]['band'])
        self.assertEqual('model', d['ranked'][0]['stock_scope'])
        by_model = mm.dashboard(MODELS, obs, rows, NOW, level='model')
        golf = next(g for g in by_model['ranked'] if g['model_key'] == 'vw-golf')
        self.assertEqual((25, 24), (golf['n'], golf['n_gone']))
        with self.assertRaises(ValueError):
            mm.dashboard(MODELS, obs, rows, NOW, level='colour')

    def test_unknown_model_keys_are_ignored(self):
        self.assertEqual([], mm.dashboard(MODELS, [], [ad(1, model_key='retired-model')], NOW)['collecting'])

    def test_model_lookup_filters_and_lists(self):
        rows = [ad(1, first_days_ago=2, seen_days_ago=0, price=15000, year=2013, mileage=200000),
                ad(2, first_days_ago=2, seen_days_ago=0, price=12000, year=2014, mileage=180000),
                ad(3, first_days_ago=2, seen_days_ago=0, price=9000, year=2010, mileage=250000),
                ad(4, first_days_ago=2, seen_days_ago=0, price=11000, year=2015, engine='1.6 TDI', mileage=190000),
                ad(5, gone_after=8, price=14000, first_price=15000, year=2016, mileage=150000)]
        out = mm.model_lookup(GOLF, observations(days=10), rows, NOW, year_min=2012, year_max=2019, engine='2.0 TDI',
                              km_max=220000)
        self.assertEqual(['2', '1'], [a['listing_id'] for a in out['cheapest']])
        self.assertEqual('https://olx.ba/artikal/2', out['cheapest'][0]['url'])
        self.assertEqual(['5'], [a['listing_id'] for a in out['recently_gone']])
        self.assertEqual((8.0, 'window', 14000), (out['recently_gone'][0]['days_listed'], out['recently_gone'][0]['gone_basis'],
                                                  out['recently_gone'][0]['price']))
        self.assertEqual({'active': 2, 'gone': 1}, {s: sum(p['state'] == s for p in out['points']) for s in ('active', 'gone')})
        self.assertEqual([{'engine': '2.0 TDI', 'n': 4}, {'engine': '1.6 TDI', 'n': 1}], out['engines'])
        self.assertEqual([2012, 2019], out['model']['generations']['Golf 7'])
        self.assertEqual(500, out['summary']['stock'])
        self.assertEqual(13500, out['summary']['price_median'])


class SqliteReadTests(unittest.TestCase):
    def test_load_panel_reads_what_the_collector_wrote(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from database.db_manager import DatabaseManager
        from database.market_panel import MarketPanelStore, parse_config, panel_search_url
        from database.models import Base
        from run_market_panel import collect_panel
        from tests.test_market_panel import GOLF as GOLF_PARAMS, config_data, model_page
        engine = create_engine('sqlite:///:memory:')
        Base.metadata.create_all(engine)
        db = DatabaseManager.__new__(DatabaseManager)
        db.engine, db.SessionLocal = engine, sessionmaker(bind=engine)
        store = MarketPanelStore(engine)
        clock = [datetime(2026, 12, 1, 8)]
        config = parse_config(config_data([{'key': 'vw-golf', 'make': 'Volkswagen', 'model': 'Golf',
                                            'olx_params': GOLF_PARAMS}]))
        run_id = store.start_run('direct-x', clock[0], 'feed', 3, 20)

        def now():
            clock[0] += timedelta(seconds=30)
            return clock[0]
        for day, ids in enumerate((['1000001', '1000002', '1000003'], ['1000004', '1000001', '1000003'])):
            clock[0] = datetime(2026, 12, 1 + day, 8)
            page = model_page(GOLF_PARAMS, ids, 600 + day)

            class Browser:
                def read(_, url, kind):
                    assert url == panel_search_url(GOLF_PARAMS)
                    return page
            collect_panel(db, store, Browser(), config, run_id=run_id, now=now, sleep=lambda s: None)
        with engine.connect() as c:
            obs, rows = mm.load_panel(c, datetime(2026, 12, 2, 12))
        self.assertEqual([600, 601], [o['source_total'] for o in obs])
        self.assertEqual({'1000001', '1000002', '1000003', '1000004'}, {r['listing_id'] for r in rows})
        dropped = next(r for r in rows if r['listing_id'] == '1000002')
        self.assertIsNotNone(dropped['dropped_at'])
        self.assertEqual('2.0 TDI', dropped['engine_token'])
        d = mm.dashboard([GOLF], obs, rows, datetime(2026, 12, 2, 12))
        self.assertEqual(4, sum(g['n'] for g in d['collecting']))
        self.assertFalse(d['ready'])  # 2 days of panel data: below the gate


if __name__ == '__main__':
    unittest.main()
