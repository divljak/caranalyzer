"""Market-panel metrics: how fast each tracked model (x 3-year band x engine) leaves OLX.

Pure Python over rows from two small SQL reads, so it runs the same on PostgreSQL and on the
SQLite unit-test database. Nothing here is a confirmed sale: "gone" means the ad left OLX
(confirmed by ad-page checks, pending confirmation, or inferred from the model's page-1 window),
and every price is an ASKING price.

Every threshold the labels use is a named constant below.
"""
from collections import defaultdict
from datetime import date, datetime, timedelta
import math

# -- confidence gate ---------------------------------------------------------------------------
MIN_PANEL_DAYS = 21          # days of panel observations before any speed label or ranking
MIN_GONE = 10                # disappeared ads (with a known start) before any speed label
RELIABLE_PANEL_DAYS = 28
RELIABLE_GONE = 30           # "pouzdano" needs this many disappeared ads AND 28 panel days
MIN_30D_COHORT = 10          # ads with a known 30-day outcome before showing "% nestalo u 30 dana"
CONFIDENCE_NONE, CONFIDENCE_ROUGH, CONFIDENCE_RELIABLE = 'nema dovoljno podataka', 'okvirno', 'pouzdano'

# -- speed label (median days on market of disappeared ads; share gone within 30 days) ---------
FAST_MAX_DAYS = 21           # brzo: median <= 21 days ...
FAST_MIN_SHARE_30D = 0.40    # ... and (if known) at least 40 % gone within 30 days
SLOW_MIN_DAYS = 45           # sporo: median > 45 days, or (if known) under 20 % gone within 30 days
SLOW_MAX_SHARE_30D = 0.20
# izbjegavaj = sporo AND stock rising >= 10 % over 30 days AND falling asking prices
# (average first->last ask drop >= 5 %, or >= 30 % of ads cut their price).
AVOID_STOCK_RISE = 0.10
AVOID_AVG_DROP_PCT = 5.0
AVOID_CUT_SHARE = 0.30
LABEL_FAST, LABEL_MEDIUM, LABEL_SLOW, LABEL_AVOID = 'brzo', 'srednje', 'sporo', 'izbjegavaj'

# -- other -------------------------------------------------------------------------------------
TREND_FLAT = 0.05            # stock change within +-5 % is "flat"
ACTIVE_DAYS = 14             # an ad seen within 14 days counts as currently listed (asking-price stats)
TURNOVER_MIN_DAYS = 14       # stock-flow estimate needs 14+ days of arrivals
TURNOVER_WINDOW_DAYS = 30
CONFIRMED_GONE = {'removed_unconfirmed', 'source_reported_ended', 'source_reported_sold'}
BAND_YEARS = 3
CAVEATS = ['Nestao oglas ≠ potvrđena prodaja.', 'Cijene su tražene, ne prodajne.',
           'Zaliha je broj oglasa za cijeli model na OLX-u ("N oglasa"), ne za godište ili motor.']


def percentile(values, q):
    """Linear interpolation, the same as PostgreSQL percentile_cont."""
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    position = (len(values) - 1) * q
    low, high = math.floor(position), math.ceil(position)
    return values[low] + (values[high] - values[low]) * (position - low)


def year_band(year):
    """3-year bands aligned on 2000: 2012-2014, 2015-2017, ..."""
    if not year:
        return None
    start = 2000 + BAND_YEARS * math.floor((year - 2000) / BAND_YEARS)
    return (start, start + BAND_YEARS - 1)


def band_label(band):
    return f'{band[0]}–{band[1]}' if band else 'godište nepoznato'


def _as_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, str):
        return date.fromisoformat(value[:10])
    return value


def _as_dt(value):
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace('Z', '').split('+')[0])
    return value


def _days(delta):
    return delta.total_seconds() / 86400


def _round(value, digits=0):
    return None if value is None else round(value, digits) if digits else round(value)


# ---------------------------------------------------------------- per listing

def listing_facts(row, now):
    """One panel ad -> start, gone time/basis, activity and prices."""
    panel_first = _as_dt(row['panel_first_seen_at'])
    car_first = _as_dt(row.get('first_seen_at')) or panel_first
    verified = _as_dt(row.get('last_verified_at'))
    listed = _as_dt(row.get('last_listed_at'))
    dropped = _as_dt(row.get('dropped_at'))
    last_seen = max(d for d in (_as_dt(row.get('panel_last_seen_at')), verified, listed, panel_first) if d)
    status = row.get('status')
    gone_at = basis = None
    if status in CONFIRMED_GONE:
        gone_at, basis = _as_dt(row.get('unavailable_since')) or _as_dt(row.get('last_success_at')), 'confirmed'
    elif status == 'unavailable_pending' and row.get('unavailable_since'):
        gone_at, basis = _as_dt(row['unavailable_since']), 'pending'
    elif dropped and (verified is None or verified < dropped) and (listed is None or listed < dropped):
        gone_at, basis = dropped, 'window'
    start = min(car_first, panel_first)
    # Ads already listed on the panel's first day have an unknown start (left-censored),
    # unless our feed saw them earlier, close to when they were posted.
    start_known = not row.get('entered_at_start') or car_first < panel_first - timedelta(days=1)
    price = row['price'] if row.get('price_status') == 'priced' and (row.get('price') or 0) > 0 else None
    first_price = row.get('first_price') if (row.get('first_price') or 0) > 0 else None
    outcome_30d = None
    if start_known and start <= now - timedelta(days=30):
        if gone_at is not None and gone_at <= start + timedelta(days=30):
            outcome_30d = 'gone'
        elif last_seen >= start + timedelta(days=30):
            outcome_30d = 'listed'
    year = row.get('year')
    return {
        'listing_id': str(row['listing_id']), 'model_key': row['model_key'], 'title': row.get('title'),
        'year': year, 'band': year_band(year), 'mileage': row.get('mileage'),
        'engine_token': row.get('engine_token'), 'fuel': row.get('spec_fuel') or row.get('fuel_type'),
        'gearbox': row.get('gearbox') or row.get('transmission'), 'power_kw': row.get('power_kw'),
        'start': start, 'start_known': start_known, 'last_seen': last_seen,
        'gone_at': gone_at, 'gone_basis': basis,
        'days_listed': _days(gone_at - start) if gone_at and start_known and gone_at >= start else None,
        'active': gone_at is None and last_seen >= now - timedelta(days=ACTIVE_DAYS),
        'price': price, 'first_price': first_price,
        'drop_pct': (first_price - price) / first_price * 100 if price and first_price else None,
        'outcome_30d': outcome_30d,
    }


# ---------------------------------------------------------------- per model stock

def _closest(observations, target, tolerance):
    best = min(observations, key=lambda o: abs((_as_date(o['observed_on']) - target).days), default=None)
    if best is None or abs((_as_date(best['observed_on']) - target).days) > tolerance:
        return None
    return best


def _change(latest, earlier):
    if not latest or not earlier or not earlier['source_total']:
        return None
    return (latest['source_total'] - earlier['source_total']) / earlier['source_total']


def trend_arrow(change):
    if change is None:
        return None
    return 'up' if change >= TREND_FLAT else 'down' if change <= -TREND_FLAT else 'flat'


def stock_summary(observations, today):
    """Stock now, 7/30-day change and a stock-flow (Little's law) estimate of days on market."""
    observations = sorted(observations, key=lambda o: _as_date(o['observed_on']))
    if not observations:
        return {'current': None, 'observed_on': None, 'change_7d': None, 'change_30d': None, 'trend': None,
                'panel_days': 0, 'series': [], 'turnover': turnover(())}
    latest = observations[-1]
    latest_day = _as_date(latest['observed_on'])
    first_day = _as_date(observations[0]['observed_on'])
    change_7d = _change(latest, _closest(observations[:-1], latest_day - timedelta(days=7), 2))
    change_30d = _change(latest, _closest(observations[:-1], latest_day - timedelta(days=30), 4))
    return {'current': latest['source_total'], 'observed_on': latest_day.isoformat(),
            'change_7d': change_7d, 'change_30d': change_30d, 'trend': trend_arrow(change_30d if change_30d is not None else change_7d),
            'panel_days': (latest_day - first_day).days + 1,
            'series': [{'day': _as_date(o['observed_on']).isoformat(), 'stock': o['source_total']} for o in observations[-90:]],
            'turnover': turnover([o for o in observations if _as_date(o['observed_on']) > latest_day - timedelta(days=TURNOVER_WINDOW_DAYS)])}


def turnover(observations):
    """Average stock / daily outflow, outflow = new ads per day - stock growth per day.

    New ads are page-1 ads we had never seen, so reposted ads count as new and a day with more
    new ads than one page holds is undercounted (`inflow_saturated`: the estimate is then an
    upper bound). Needs TURNOVER_MIN_DAYS of arrivals.
    """
    rows = [o for o in observations if o.get('new_listings') is not None and o.get('days_since_previous')]
    days = sum(o['days_since_previous'] for o in rows)
    result = {'estimated_days': None, 'arrivals_per_day': None, 'outflow_per_day': None,
              'basis_days': days, 'upper_bound': any(o.get('inflow_saturated') for o in rows)}
    if days < TURNOVER_MIN_DAYS or not observations:
        return result
    ordered = sorted(observations, key=lambda o: _as_date(o['observed_on']))
    span = (_as_date(ordered[-1]['observed_on']) - _as_date(ordered[0]['observed_on'])).days or days
    inflow = sum(o['new_listings'] for o in rows) / days
    outflow = inflow - (ordered[-1]['source_total'] - ordered[0]['source_total']) / span
    average = sum(o['source_total'] for o in ordered) / len(ordered)
    result.update(arrivals_per_day=round(inflow, 1), outflow_per_day=round(outflow, 1),
                  estimated_days=round(average / outflow) if outflow > 0 else None)
    return result


# ---------------------------------------------------------------- per group

def confidence(n_gone, panel_days):
    if panel_days < MIN_PANEL_DAYS or n_gone < MIN_GONE:
        return CONFIDENCE_NONE
    if n_gone >= RELIABLE_GONE and panel_days >= RELIABLE_PANEL_DAYS:
        return CONFIDENCE_RELIABLE
    return CONFIDENCE_ROUGH


def speed_label(median_days, share_30d, stock_change_30d, avg_drop_pct, cut_share, level):
    """None below the confidence gate. See the constants at the top for every threshold."""
    if level == CONFIDENCE_NONE or median_days is None:
        return None
    if median_days > SLOW_MIN_DAYS or (share_30d is not None and share_30d < SLOW_MAX_SHARE_30D):
        falling = ((avg_drop_pct is not None and avg_drop_pct >= AVOID_AVG_DROP_PCT)
                   or (cut_share is not None and cut_share >= AVOID_CUT_SHARE))
        rising = stock_change_30d is not None and stock_change_30d >= AVOID_STOCK_RISE
        return LABEL_AVOID if falling and rising else LABEL_SLOW
    if median_days <= FAST_MAX_DAYS and (share_30d is None or share_30d >= FAST_MIN_SHARE_30D):
        return LABEL_FAST
    return LABEL_MEDIUM


def group_metrics(facts, stock):
    gone = [f for f in facts if f['days_listed'] is not None]
    active_prices = [f['price'] for f in facts if f['active'] and f['price']]
    gone_prices = [f['price'] for f in gone if f['price']]
    drops = [f['drop_pct'] for f in gone if f['drop_pct'] is not None]
    priced = [f for f in facts if f['price'] and f['first_price']]
    cohort = [f for f in facts if f['outcome_30d']]
    share_30d = (sum(f['outcome_30d'] == 'gone' for f in cohort) / len(cohort)) if len(cohort) >= MIN_30D_COHORT else None
    cut_share = sum(f['price'] < f['first_price'] for f in priced) / len(priced) if priced else None
    median_days = percentile([f['days_listed'] for f in gone], 0.5)
    level = confidence(len(gone), stock['panel_days'])
    avg_drop = sum(drops) / len(drops) if drops else None
    label = speed_label(median_days, share_30d, stock['change_30d'], avg_drop, cut_share, level)
    return {
        'n': len(facts), 'n_active': sum(f['active'] for f in facts), 'n_active_priced': len(active_prices),
        'n_gone': len(gone), 'n_gone_confirmed': sum(f['gone_basis'] == 'confirmed' for f in gone),
        'n_30d': len(cohort),
        'price_median': _round(percentile(active_prices, 0.5)), 'price_p25': _round(percentile(active_prices, 0.25)),
        'price_p75': _round(percentile(active_prices, 0.75)),
        'gone_share_30d': _round(share_30d, 3) if share_30d is not None else None,
        'median_days_on_market': _round(median_days, 1),
        'last_price_median': _round(percentile(gone_prices, 0.5)), 'n_last_price': len(gone_prices),
        'avg_drop_pct': _round(avg_drop, 1), 'n_drop': len(drops),
        'price_cut_share': _round(cut_share, 3) if cut_share is not None else None,
        'stock': stock['current'], 'stock_change_7d': _round(stock['change_7d'], 3) if stock['change_7d'] is not None else None,
        'stock_change_30d': _round(stock['change_30d'], 3) if stock['change_30d'] is not None else None,
        'stock_trend': stock['trend'], 'stock_scope': 'model', 'panel_days': stock['panel_days'],
        'turnover_days': stock['turnover']['estimated_days'], 'turnover_upper_bound': stock['turnover']['upper_bound'],
        'confidence': level, 'speed': label,
    }


# ---------------------------------------------------------------- dashboard

GROUP_LEVELS = ('model', 'band', 'engine')


def _group_key(fact, level):
    if level == 'model':
        return (fact['model_key'],)
    if level == 'band':
        return (fact['model_key'], fact['band'])
    return (fact['model_key'], fact['band'], fact['engine_token'])


def _stock_by_model(observations, today):
    by_model = defaultdict(list)
    for o in observations:
        by_model[o['model_key']].append(o)
    return {key: stock_summary(rows, today) for key, rows in by_model.items()}


def dashboard(models, observations, listing_rows, now, level='engine'):
    """Ranked groups (labelled, fastest first), the avoid list, and groups still collecting."""
    if level not in GROUP_LEVELS:
        raise ValueError('Unknown grouping level')
    labels = {m.key: m.label for m in models}
    stock = _stock_by_model(observations, now.date())
    empty_stock = stock_summary([], now.date())
    groups = defaultdict(list)
    for row in listing_rows:
        if row['model_key'] in labels:
            fact = listing_facts(row, now)
            groups[_group_key(fact, level)].append(fact)
    items = []
    for key, facts in groups.items():
        model_stock = stock.get(key[0], empty_stock)
        item = {'model_key': key[0], 'label': labels[key[0]],
                'band': band_label(key[1]) if level != 'model' else None,
                'year_from': key[1][0] if level != 'model' and key[1] else None,
                'year_to': key[1][1] if level != 'model' and key[1] else None,
                'engine': (key[2] or 'motor nepoznat') if level == 'engine' else None,
                **group_metrics(facts, model_stock)}
        items.append(item)
    ranked = sorted((i for i in items if i['speed'] and i['speed'] != LABEL_AVOID),
                    key=lambda i: (i['median_days_on_market'], -(i['gone_share_30d'] or 0), -i['n_gone']))
    avoid = sorted((i for i in items if i['speed'] == LABEL_AVOID), key=lambda i: -i['median_days_on_market'])
    collecting = sorted((i for i in items if not i['speed']), key=lambda i: (-i['n_gone'], -i['n']))
    panel_days = max((s['panel_days'] for s in stock.values()), default=0)
    return {'level': level, 'ranked': ranked, 'avoid': avoid, 'collecting': collecting,
            'models_observed': len(stock), 'models_tracked': len(models), 'panel_days': panel_days,
            'last_observed_on': max((s['observed_on'] for s in stock.values() if s['observed_on']), default=None),
            'ready': bool(ranked or avoid), 'thresholds': thresholds(), 'caveats': CAVEATS,
            'confirmed_sales': None}


def thresholds():
    return {'min_panel_days': MIN_PANEL_DAYS, 'min_gone': MIN_GONE, 'reliable_gone': RELIABLE_GONE,
            'reliable_panel_days': RELIABLE_PANEL_DAYS, 'min_30d_cohort': MIN_30D_COHORT,
            'fast_max_days': FAST_MAX_DAYS, 'fast_min_share_30d': FAST_MIN_SHARE_30D,
            'slow_min_days': SLOW_MIN_DAYS, 'slow_max_share_30d': SLOW_MAX_SHARE_30D,
            'avoid_stock_rise': AVOID_STOCK_RISE, 'avoid_avg_drop_pct': AVOID_AVG_DROP_PCT,
            'avoid_cut_share': AVOID_CUT_SHARE, 'active_days': ACTIVE_DAYS}


def _ad(fact):
    return {'listing_id': fact['listing_id'], 'url': f"https://olx.ba/artikal/{fact['listing_id']}",
            'title': fact['title'], 'year': fact['year'], 'mileage': fact['mileage'],
            'engine': fact['engine_token'], 'gearbox': fact['gearbox'], 'price': fact['price'],
            'first_price': fact['first_price'], 'last_seen': fact['last_seen'].isoformat() + 'Z'}


def model_lookup(model, observations, listing_rows, now, *, year_min=None, year_max=None, engine='', km_max=None):
    """One model with the dealer's filters: stat cards, chart points and example ads."""
    stock = stock_summary([o for o in observations if o['model_key'] == model.key], now.date())
    all_facts = [listing_facts(r, now) for r in listing_rows if r['model_key'] == model.key]
    facts = [f for f in all_facts
             if (year_min is None or (f['year'] or 0) >= year_min)
             and (year_max is None or (f['year'] is not None and f['year'] <= year_max))
             and (not engine or f['engine_token'] == engine)
             and (km_max is None or (f['mileage'] is not None and f['mileage'] <= km_max))]
    engines = defaultdict(int)
    for f in all_facts:
        if f['engine_token']:
            engines[f['engine_token']] += 1
    active = [f for f in facts if f['active'] and f['price']]
    gone = sorted((f for f in facts if f['gone_at']), key=lambda f: f['gone_at'], reverse=True)
    points = [{'price': f['price'], 'km': f['mileage'], 'year': f['year'], 'state': 'active'} for f in active]
    points += [{'price': f['price'], 'km': f['mileage'], 'year': f['year'], 'state': 'gone'} for f in gone if f['price']]
    by_year = defaultdict(list)
    for f in active:
        if f['year']:
            by_year[f['year']].append(f['price'])
    return {
        'model': {'key': model.key, 'label': model.label, 'make': model.make, 'model': model.model,
                  'generations': {k: list(v) for k, v in model.generations.items()},
                  'engine_hints': list(model.engine_hints), 'year_hint': list(model.year_hint) if model.year_hint else None},
        'filters': {'year_min': year_min, 'year_max': year_max, 'engine': engine or '', 'km_max': km_max},
        'summary': group_metrics(facts, stock),
        'stock_series': stock['series'], 'turnover': stock['turnover'],
        'engines': [{'engine': k, 'n': v} for k, v in sorted(engines.items(), key=lambda kv: -kv[1])],
        'points': points[:400],
        'by_year': [{'year': y, 'n': len(p), 'median': _round(percentile(p, 0.5))} for y, p in sorted(by_year.items())],
        'cheapest': [_ad(f) for f in sorted(active, key=lambda f: f['price'])[:10]],
        'recently_gone': [{**_ad(f), 'gone_at': f['gone_at'].isoformat() + 'Z', 'gone_basis': f['gone_basis'],
                           'days_listed': _round(f['days_listed'], 1)} for f in gone[:10]],
        'thresholds': thresholds(), 'caveats': CAVEATS, 'confirmed_sales': None,
    }


# ---------------------------------------------------------------- SQL reads (PostgreSQL and SQLite)

OBSERVATIONS_SQL = """SELECT model_key, observed_on, source_total, page_listings, new_listings, dropped_listings,
 days_since_previous, inflow_saturated FROM model_stock_observations WHERE observed_on >= :since
 ORDER BY model_key, observed_on"""

LISTINGS_SQL = """SELECT p.listing_id, p.model_key, p.first_seen_at AS panel_first_seen_at,
 p.last_seen_at AS panel_last_seen_at, p.dropped_at, p.entered_at_start,
 c.description AS title, c.year, c.mileage, c.price, c.price_status, c.first_price, c.first_seen_at,
 c.last_verified_at, c.fuel_type, c.transmission,
 w.status, w.unavailable_since, w.last_success_at, w.last_listed_at,
 s.engine_token, s.engine_liters, s.power_kw, s.fuel AS spec_fuel, s.gearbox
FROM model_panel_listings p JOIN car_listings c ON c.listing_id = p.listing_id
LEFT JOIN website_listing_states w ON w.listing_id = p.listing_id
LEFT JOIN listing_specs s ON s.listing_id = p.listing_id
WHERE p.first_seen_at >= :since{model_filter}"""


def load_panel(connection, now, *, model_key=None, history_days=180):
    """Read-only. Returns (observations, listing_rows)."""
    from sqlalchemy import text
    since = now - timedelta(days=history_days)
    observations = [dict(r) for r in connection.execute(text(OBSERVATIONS_SQL), {'since': since.date()}).mappings()]
    params = {'since': since}
    if model_key:
        params['model_key'] = model_key
    sql = LISTINGS_SQL.format(model_filter=' AND p.model_key = :model_key' if model_key else '')
    listings = [dict(r) for r in connection.execute(text(sql), params).mappings()]
    for row in listings:
        if row.get('engine_liters') is not None:
            row['engine_liters'] = float(row['engine_liters'])
    return observations, listings
