"""Brand stock overview: how many active car ads each OLX brand has, week over week.

One light API request per brand per week (see scrapers/olx_brand_stock.py and run_brand_stock.py)
gives OLX's own "N oglasa" for the brand across the whole car category. This module holds the two
tables (mirroring supabase/migrations/20261207090000_brand_stock.sql), the budget/upsert store used
by the collector, and the read side used by the dashboard. Nothing here visits OLX.

A brand total counts active ads. It says nothing about how fast they sell.

Until the migration is applied the collector logs that the tables are not installed and exits 0, and
the dashboard answers with an empty result (installed: false).
"""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path

from sqlalchemy import Column, Date, DateTime, Integer, Text, UniqueConstraint
from sqlalchemy.exc import OperationalError, ProgrammingError

from database.models import Base
from database.website_tracking import BudgetExhausted, SourcePaused, WebsiteBudget, WebsiteStore

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BRANDS = ROOT / 'config' / 'olx_brands.json'

# Hard ceilings. One run = the brand list (1) + one search per brand (137 today) = ~138 requests, 15 s apart
# (~36 min). The cap is per UTC day and counts every request including failures, so a rerun the same day
# cannot spend more than it, and nothing here touches the 60/day market-panel cap.
MAX_BRAND_REQUESTS = 150
MIN_DELAY_SECONDS = 15
# Week-over-week window: the comparison snapshot is the one closest to 7 days earlier, within this range.
WOW_MIN_DAYS = 5
WOW_MAX_DAYS = 16
HISTORY_DAYS = 120

CAVEAT = 'Broj oglasa po marki; ne govori koliko se brzo prodaju.'
EMPTY_STATE = 'Podaci se skupljaju, prvi pregled stize nakon prve nedjeljne provjere.'


class BrandBudgetExhausted(BudgetExhausted):
    """Today's brand-stock request budget is used up."""


class BrandStockObservation(Base):
    __tablename__ = 'brand_stock_observations'
    id = Column(Integer, primary_key=True)
    observed_on = Column(Date, nullable=False)
    brand_id = Column(Integer, nullable=False)
    brand_name = Column(Text, nullable=False)
    total = Column(Integer, nullable=False)
    collected_at = Column(DateTime(timezone=True), nullable=False)
    __table_args__ = (UniqueConstraint('observed_on', 'brand_id', name='uq_brand_stock_observations_day'),)


class BrandStockBudget(Base):
    __tablename__ = 'brand_stock_budget'
    day = Column(Date, primary_key=True)
    brand_visits = Column(Integer, nullable=False, default=0)


BRAND_TABLES = (BrandStockObservation.__table__, BrandStockBudget.__table__)


def create_brand_tables(engine):
    """Tests and local databases only; production tables come from the migration."""
    Base.metadata.create_all(engine, tables=list(BRAND_TABLES))


def tables_missing(error):
    """PostgreSQL undefined_table, or SQLite's "no such table": the migration is not applied yet."""
    code = getattr(getattr(error, 'orig', None), 'pgcode', None)
    return code == '42P01' or 'no such table' in str(getattr(error, 'orig', error))


def load_cached_brands(path=DEFAULT_BRANDS):
    """The committed fallback brand list (config/olx_brands.json), used when the live list cannot be read."""
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('brands'), list):
        raise ValueError('Brand cache must be an object with "version": 1 and a brands list')
    brands, seen = [], set()
    for item in data['brands']:
        brand_id = item.get('id')
        if isinstance(brand_id, bool) or not isinstance(brand_id, int) or brand_id <= 0 or brand_id in seen:
            raise ValueError(f'Invalid or duplicate brand id {brand_id!r}')
        seen.add(brand_id)
        brands.append({'id': brand_id, 'name': str(item['name']), 'slug': str(item.get('slug') or '')})
    return brands


def rotated(brands, day):
    """Start at a different brand each week, so a budget or failure stop does not always skip the same brands."""
    brands = list(brands)
    if not brands:
        return brands
    shift = (day.toordinal() // 7) % len(brands)
    return brands[shift:] + brands[:shift]


# ---------------------------------------------------------------- store (collector side)

class BrandStockStore(WebsiteStore):
    """Budget, spacing, pause and upsert for the brand collector.

    The 24 h pause and the 15 s spacing are the shared ones in website_collection_budget (a refusal here
    pauses every OLX visit, exactly like a refusal in the feed or the market panel). The request counter
    is this collector's own (brand_stock_budget).
    """

    def installed(self):
        """False while the migration is not applied. Any other database error propagates."""
        try:
            with self.sessions() as session:
                session.query(BrandStockObservation.id).limit(1).all()
                session.query(BrandStockBudget.day).limit(1).all()
            return True
        except (ProgrammingError, OperationalError) as error:
            if not tables_missing(error):
                raise
            return False

    def brand_used(self, now):
        with self.sessions() as session:
            row = session.get(BrandStockBudget, now.date())
            return row.brand_visits if row else 0

    def reserve_brand(self, now, limit, min_spacing):
        """Count a request BEFORE it is sent (failures count too). Returns the seconds to wait first."""
        if not 0 <= limit <= MAX_BRAND_REQUESTS:
            raise ValueError('Brand request ceiling exceeded')
        if min_spacing < MIN_DELAY_SECONDS:
            raise ValueError('At least 15 seconds between visits')
        with self.sessions.begin() as session:
            row = session.query(WebsiteBudget).filter_by(id=1).with_for_update().first()
            if row is None:
                row = WebsiteBudget(id=1, day=now.date(), search_visits=0, detail_visits=0)
                session.add(row)
            if row.pause_until and row.pause_until > now:
                raise SourcePaused('Website checks are paused after a refusal')
            budget = session.get(BrandStockBudget, now.date())
            if budget is None:
                budget = BrandStockBudget(day=now.date(), brand_visits=0)
                session.add(budget)
            if budget.brand_visits >= limit:
                raise BrandBudgetExhausted('Daily brand-stock request budget is exhausted')
            wait = max(0, min_spacing - (now - row.last_visit_at).total_seconds()) if row.last_visit_at else 0
            budget.brand_visits += 1
            row.last_visit_at = now + timedelta(seconds=wait)
            return wait

    def observed_brand_ids(self, day):
        with self.sessions() as session:
            return {brand_id for (brand_id,) in session.query(BrandStockObservation.brand_id).filter(
                BrandStockObservation.observed_on == day)}

    def record_total(self, observed_on, brand_id, brand_name, total, collected_at):
        """Idempotent per (observed_on, brand_id): a rerun the same day updates the row instead of duplicating it."""
        with self.sessions.begin() as session:
            row = session.query(BrandStockObservation).filter_by(observed_on=observed_on, brand_id=brand_id).first()
            created = row is None
            if created:
                row = BrandStockObservation(observed_on=observed_on, brand_id=brand_id)
                session.add(row)
            row.brand_name, row.total, row.collected_at = brand_name, total, collected_at
            return created


# ---------------------------------------------------------------- read side (dashboard)

OBSERVATIONS_SQL = """SELECT observed_on, brand_id, brand_name, total FROM brand_stock_observations
WHERE observed_on >= :since ORDER BY brand_id, observed_on"""


def _as_date(value):
    return value if isinstance(value, date) and not isinstance(value, datetime) else date.fromisoformat(str(value)[:10])


def load_brand_rows(connection, now, *, history_days=HISTORY_DAYS):
    """Read-only. Raises the database's own error when the table is missing; the caller decides."""
    from sqlalchemy import text
    since = (now - timedelta(days=history_days)).date()
    return [dict(r) for r in connection.execute(text(OBSERVATIONS_SQL), {'since': since}).mappings()]


def tracked_models_by_brand(models):
    """{brand_id: [{'key', 'label'}]} for the tracked models that have an OLX brand filter."""
    result = defaultdict(list)
    for model in models:
        brand = (model.olx_params or {}).get('brand')
        if brand is not None and str(brand).isdigit():
            result[int(brand)].append({'key': model.key, 'label': model.label})
    return result


def _comparison(history, latest):
    """The snapshot closest to a week before `latest`, within WOW_MIN_DAYS..WOW_MAX_DAYS; None if none exists."""
    candidates = [(abs((latest['observed_on'] - h['observed_on']).days - 7), h) for h in history
                  if WOW_MIN_DAYS <= (latest['observed_on'] - h['observed_on']).days <= WOW_MAX_DAYS]
    return min(candidates, key=lambda c: (c[0], -c[1]['observed_on'].toordinal()))[1] if candidates else None


def brand_overview(rows, tracked_by_brand=None):
    """All brands by latest stock, with the week-over-week change (absolute and %), None when no previous week.

    A brand's "latest" is its own newest observation; `observed_on` tells the page when. Rows are
    dicts with observed_on, brand_id, brand_name, total.
    """
    tracked_by_brand = tracked_by_brand or {}
    history = defaultdict(list)
    for row in rows:
        history[int(row['brand_id'])].append({'observed_on': _as_date(row['observed_on']), 'name': row['brand_name'],
                                              'total': int(row['total'])})
    brands, snapshot_on = [], None
    for brand_id, observations in history.items():
        observations.sort(key=lambda o: o['observed_on'])
        latest = observations[-1]
        snapshot_on = max(snapshot_on, latest['observed_on']) if snapshot_on else latest['observed_on']
        previous = _comparison(observations[:-1], latest)
        change = latest['total'] - previous['total'] if previous else None
        brands.append({
            'brand_id': brand_id, 'name': latest['name'], 'total': latest['total'],
            'observed_on': latest['observed_on'].isoformat(),
            'previous_total': previous['total'] if previous else None,
            'previous_on': previous['observed_on'].isoformat() if previous else None,
            'change': change,
            'change_pct': round(change / previous['total'] * 100, 1) if previous and previous['total'] > 0 else None,
            'models': tracked_by_brand.get(brand_id, [])})
    brands.sort(key=lambda b: (-b['total'], b['name'].casefold()))
    both = [b for b in brands if b['change'] is not None]
    previous_sum = sum(b['previous_total'] for b in both)
    previous_days = Counter(b['previous_on'] for b in both)
    return {
        'observed_on': snapshot_on.isoformat() if snapshot_on else None,
        # The comparison day most brands share (a stopped or rerun week can leave a few on another day).
        'previous_on': previous_days.most_common(1)[0][0] if previous_days else None,
        'brands': brands,
        'summary': {
            'brands': len(brands), 'total_ads': sum(b['total'] for b in brands),
            'comparable': ({'brands': len(both), 'now': sum(b['total'] for b in both), 'previous': previous_sum,
                            'change': sum(b['change'] for b in both),
                            'change_pct': round(sum(b['change'] for b in both) / previous_sum * 100, 1)
                            if previous_sum else None} if both else None)},
        'caveat': CAVEAT, 'empty_state': EMPTY_STATE}


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)
