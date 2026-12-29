"""Market panel: the same tracked models followed every day (stock + newest ads).

One OLX search request per tracked model per day reads the model's first result page:
the "N oglasa" total (model stock) and the newest ads, which join the panel and are then
followed until they disappear. Nothing here visits OLX; `run_market_panel.py` does the
visits through the existing browser, budget, spacing and refusal-pause rules.

Search absence is never treated as a sale. A panel ad that leaves its model's page-1 window
while an OLDER ad from the same window is still shown was not pushed down by newer ads, so
it is recorded as `dropped_at` (a strong disappearance hint) and opens a listing_disappearances
event, which puts it in the existing direct-check priority lane for confirmation.

The tables are created by supabase/migrations/20261206120000_market_panel.sql. Until that
migration is applied the panel stays off (it is also off by default on the command line).
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import re

from sqlalchemy import Boolean, Column, Date, DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.exc import SQLAlchemyError

from database.models import Base, CarListing
from database.collection_priority import PriorityWebsiteStore
from database.website_tracking import BudgetExhausted, SourcePaused, WebsiteBudget

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / 'config' / 'tracked_models.json'

# Hard ceilings, whatever the config file says. Ogi approved ~30-60 OLX requests per day.
MAX_PANEL_SEARCHES = 40
MAX_DAILY_REQUESTS = 60
MIN_DELAY_SECONDS = 15
# The existing feed may use its 3 search pages + the single page-1 retry + 20 ad pages.
FEED_RETRY_ALLOWANCE = 1
# A previous window older than this is too stale to infer anything from absence.
MAX_WINDOW_GAP = timedelta(days=7)

RESERVED_PARAMS = {'category_id', 'sort_by', 'order', 'page'}
PARAM_NAME = re.compile(r'[a-z][a-z0-9_\[\]]{0,40}')
# Family filters (BMW Serija 3/5, Mercedes C/E/GLC '(Svi)') are one comma-separated id list.
# The longest current value is 103 characters (mercedes-glc).
PARAM_VALUE = re.compile(r'[0-9A-Za-z_,.\- ]{1,200}')
KEY = re.compile(r'[a-z0-9][a-z0-9-]{1,40}')


class PanelBudgetExhausted(BudgetExhausted):
    """Today's panel searches or the total daily OLX request cap are used up."""


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class TrackedModel:
    key: str
    make: str
    model: str
    label: str
    olx_params: dict | None = None
    year_hint: tuple | None = None
    generations: dict = field(default_factory=dict)
    engine_hints: tuple = ()
    stored_ads: int | None = None

    @property
    def configured(self):
        return bool(self.olx_params)


@dataclass(frozen=True)
class PanelBudget:
    feed_search_pages: int = 3
    detail_checks: int = 20
    panel_searches: int = 35
    # Extra panel visits for models whose page timed out (same run or the fallback run). They stay
    # inside daily_request_cap: ad-page checks are held back for them and returned if unused.
    panel_retries: int = 0
    daily_request_cap: int = 60
    delay_seconds: float = 15

    def breakdown(self):
        return {'feed_search_pages': self.feed_search_pages, 'feed_page1_retry_max': FEED_RETRY_ALLOWANCE,
                'detail_checks': self.detail_checks, 'panel_searches': self.panel_searches,
                'panel_retries': self.panel_retries,
                'daily_request_cap': self.daily_request_cap, 'delay_seconds': self.delay_seconds}

    @property
    def panel_visits(self):
        """The panel's daily ceiling: one first read per model plus the retry reserve."""
        return self.panel_searches + self.panel_retries


@dataclass(frozen=True)
class PanelConfig:
    budget: PanelBudget
    models: tuple

    def by_key(self):
        return {m.key: m for m in self.models}

    def missing_olx_params(self):
        return [m.key for m in self.models if not m.configured]


def _params(raw, key):
    if raw is None:
        return None
    if not isinstance(raw, dict) or not raw:
        raise ConfigError(f'{key}: olx_params must be null or a non-empty object')
    clean = {}
    for name, value in raw.items():
        value = str(value) if isinstance(value, int) and not isinstance(value, bool) else value
        if (not isinstance(name, str) or not PARAM_NAME.fullmatch(name) or name in RESERVED_PARAMS
                or not isinstance(value, str) or not PARAM_VALUE.fullmatch(value)):
            raise ConfigError(f'{key}: unsupported OLX filter {name!r}')
        clean[name] = value
    return clean


def parse_config(data):
    if not isinstance(data, dict) or data.get('version') != 1:
        raise ConfigError('Tracked-model config must be an object with "version": 1')
    raw_budget = data.get('budget') or {}
    budget = PanelBudget(**{k: raw_budget[k] for k in PanelBudget.__dataclass_fields__ if k in raw_budget})
    if not (0 <= budget.feed_search_pages <= 3 and 0 <= budget.detail_checks <= 20):
        raise ConfigError('Feed pages must be 0-3 and detail checks 0-20 (existing collector ceilings)')
    if not (0 <= budget.panel_searches and 0 <= budget.panel_retries
            and budget.panel_visits <= MAX_PANEL_SEARCHES):
        raise ConfigError(f'panel_searches + panel_retries must be 0-{MAX_PANEL_SEARCHES}')
    if not 0 < budget.daily_request_cap <= MAX_DAILY_REQUESTS:
        raise ConfigError(f'daily_request_cap must be 1-{MAX_DAILY_REQUESTS}')
    if budget.feed_search_pages + FEED_RETRY_ALLOWANCE + budget.detail_checks >= budget.daily_request_cap:
        raise ConfigError('The daily cap must leave room for the panel after the existing feed')
    if budget.delay_seconds < MIN_DELAY_SECONDS:
        raise ConfigError(f'delay_seconds must be at least {MIN_DELAY_SECONDS}')
    models, seen = [], set()
    for raw in data.get('models') or []:
        key = raw.get('key', '')
        if not KEY.fullmatch(key) or key in seen:
            raise ConfigError(f'Invalid or duplicate model key {key!r}')
        if not raw.get('make') or not raw.get('model'):
            raise ConfigError(f'{key}: make and model are required')
        seen.add(key)
        year_hint = raw.get('year_hint')
        if year_hint is not None and (len(year_hint) != 2 or year_hint[0] > year_hint[1]):
            raise ConfigError(f'{key}: year_hint must be [from, to]')
        generations = raw.get('generations') or {}
        for name, years in generations.items():
            if len(years) != 2 or years[0] > years[1]:
                raise ConfigError(f'{key}: generation {name!r} must be [from, to]')
        models.append(TrackedModel(
            key=key, make=raw['make'], model=raw['model'], label=raw.get('label') or f"{raw['make']} {raw['model']}",
            olx_params=_params(raw.get('olx_params'), key), year_hint=tuple(year_hint) if year_hint else None,
            generations={k: tuple(v) for k, v in generations.items()}, engine_hints=tuple(raw.get('engine_hints') or ()),
            stored_ads=raw.get('stored_ads')))
    return PanelConfig(budget=budget, models=tuple(models))


def load_config(path=DEFAULT_CONFIG):
    return parse_config(json.loads(Path(path).read_text(encoding='utf-8')))


def panel_search_url(olx_params, page=1):
    """The model's newest-first first page, same base scope as the feed (category 18, by date)."""
    from urllib.parse import urlencode
    params = {'category_id': 18, 'sort_by': 'date', 'order': 'desc', 'page': page}
    params.update(sorted((olx_params or {}).items()))
    # Keep commas in family model lists (e.g. models=129,1697,...) unencoded, as OLX itself writes them.
    # urlencode would otherwise turn them into %2C; doseq is off, so the list stays one parameter.
    return 'https://olx.ba/pretraga?' + urlencode(params, safe=',')


def window_drops(previous_ids, current_ids):
    """Ads of the previous page-1 window that are missing although an OLDER ad of it still shows.

    The floor is the lowest-ranked previous ad found at the BOTTOM of today's page: a renewed
    ad jumps to the top, so it cannot raise the floor. Ads below the floor may simply have been
    pushed to page 2 by newer ads; those are never reported.
    """
    previous_rank = {lid: i for i, lid in enumerate(previous_ids)}
    floor = next((previous_rank[lid] for lid in reversed(list(current_ids)) if lid in previous_rank), None)
    if floor is None:
        return []
    current = set(current_ids)
    return [lid for lid in list(previous_ids)[:floor] if lid not in current]


# ---------------------------------------------------------------- tables (mirrors the migration)

class ModelStockObservation(Base):
    __tablename__ = 'model_stock_observations'
    id = Column(Integer, primary_key=True)
    model_key = Column(String(80), nullable=False)
    observed_on = Column(Date, nullable=False)
    observed_at = Column(DateTime, nullable=False)
    run_id = Column(Integer, ForeignKey('website_collection_runs.id', ondelete='RESTRICT'))
    source_query = Column(String(500), nullable=False)
    source_total = Column(Integer, nullable=False)
    page_listings = Column(Integer, nullable=False)
    priced_listings = Column(Integer, nullable=False, default=0)
    new_listings = Column(Integer)
    dropped_listings = Column(Integer)
    days_since_previous = Column(Integer)
    inflow_saturated = Column(Boolean, nullable=False, default=False)
    listing_ids = Column(Text, nullable=False)  # JSON array in page order (rank 1 first)
    __table_args__ = (UniqueConstraint('model_key', 'observed_on', name='uq_model_stock_observations_day'),)


class ModelPanelListing(Base):
    __tablename__ = 'model_panel_listings'
    listing_id = Column(String(50), ForeignKey('car_listings.listing_id', ondelete='RESTRICT'), primary_key=True)
    model_key = Column(String(80), nullable=False, index=True)
    first_seen_at = Column(DateTime, nullable=False)
    last_seen_at = Column(DateTime, nullable=False)
    first_rank = Column(Integer, nullable=False)
    last_rank = Column(Integer, nullable=False)
    sightings = Column(Integer, nullable=False, default=1)
    first_price = Column(Integer)
    last_price = Column(Integer)
    entered_at_start = Column(Boolean, nullable=False, default=False)  # already listed on day 1 of the panel
    dropped_at = Column(DateTime)


class ListingSpecs(Base):
    __tablename__ = 'listing_specs'
    listing_id = Column(String(50), ForeignKey('car_listings.listing_id', ondelete='RESTRICT'), primary_key=True)
    engine_liters = Column(Numeric(3, 1))
    engine_family = Column(String(20))
    engine_token = Column(String(30))
    power_kw = Column(Integer)
    power_hp = Column(Integer)
    fuel = Column(String(20))
    gearbox = Column(String(20))
    gearbox_detail = Column(String(20))
    source = Column(String(20), nullable=False)
    updated_at = Column(DateTime, nullable=False)


class MarketPanelBudget(Base):
    __tablename__ = 'market_panel_budget'
    day = Column(Date, primary_key=True)
    panel_visits = Column(Integer, nullable=False, default=0)


PANEL_TABLES = (ModelStockObservation.__table__, ModelPanelListing.__table__, ListingSpecs.__table__,
                MarketPanelBudget.__table__)


def create_panel_tables(engine):
    Base.metadata.create_all(engine, tables=list(PANEL_TABLES))


# ---------------------------------------------------------------- store

class MarketPanelStore(PriorityWebsiteStore):
    """PriorityWebsiteStore plus panel writes. Used ONLY when the panel is switched on.

    Budget, pause and spacing rules are the inherited ones; the panel adds its own counter
    and a total daily cap across feed pages, ad pages and panel searches.
    """
    last_run_id = None

    def start_run(self, *args, **kwargs):
        self.last_run_id = super().start_run(*args, **kwargs)
        return self.last_run_id

    # -- budget
    def panel_used(self, now):
        with self.sessions() as session:
            row = session.get(MarketPanelBudget, now.date())
            return row.panel_visits if row else 0

    def requests_used(self, now):
        """Every OLX request counted against today's cap: feed pages, ad pages and panel searches."""
        budget = self.budget(now)
        return budget['search_used'] + budget['detail_used'] + self.panel_used(now)

    def reserve_panel(self, now, panel_limit, daily_cap, min_spacing):
        """Count a panel search BEFORE navigation (failures count too). Same pause/spacing as reserve()."""
        if not 0 <= panel_limit <= MAX_PANEL_SEARCHES or not 0 < daily_cap <= MAX_DAILY_REQUESTS:
            raise ValueError('Panel ceilings exceeded')
        if min_spacing < MIN_DELAY_SECONDS:
            raise ValueError('At least 15 seconds between visits')
        with self.sessions.begin() as session:
            row = session.query(WebsiteBudget).filter_by(id=1).with_for_update().first()
            if row is None:
                row = WebsiteBudget(id=1, day=now.date(), search_visits=0, detail_visits=0)
                session.add(row)
            if row.pause_until and row.pause_until > now:
                raise SourcePaused('Website checks are paused after a refusal')
            if row.day != now.date():
                row.day, row.search_visits, row.detail_visits = now.date(), 0, 0
            panel = session.get(MarketPanelBudget, now.date())
            if panel is None:
                panel = MarketPanelBudget(day=now.date(), panel_visits=0)
                session.add(panel)
            if panel.panel_visits >= panel_limit:
                raise PanelBudgetExhausted('Daily panel search budget is exhausted')
            if (row.search_visits or 0) + (row.detail_visits or 0) + panel.panel_visits >= daily_cap:
                raise PanelBudgetExhausted('Daily OLX request cap is reached')
            wait = max(0, min_spacing - (now - row.last_visit_at).total_seconds()) if row.last_visit_at else 0
            panel.panel_visits += 1
            row.last_visit_at = now + timedelta(seconds=wait)
            return wait

    # -- reads
    def first_seen(self, ids):
        if not ids:
            return {}
        with self.sessions() as session:
            return dict(session.query(CarListing.listing_id, CarListing.first_seen_at).filter(
                CarListing.listing_id.in_(list(ids))).all())

    def previous_observation(self, model_key, before_day):
        with self.sessions() as session:
            return session.query(ModelStockObservation).filter(
                ModelStockObservation.model_key == model_key,
                ModelStockObservation.observed_on < before_day).order_by(
                    ModelStockObservation.observed_on.desc()).first()

    def model_started_on(self, model_key):
        with self.sessions() as session:
            row = session.query(ModelStockObservation.observed_on).filter(
                ModelStockObservation.model_key == model_key).order_by(ModelStockObservation.observed_on).first()
            return row[0] if row else None

    # -- writes
    def observed_models(self, day):
        """Model keys already read on this day (a same-day rerun does not visit them again)."""
        with self.sessions() as session:
            return {row[0] for row in session.query(ModelStockObservation.model_key).filter(
                ModelStockObservation.observed_on == day)}

    def record_observation(self, model, now, run_id, query, page, known_first_seen, unstored=frozenset()):
        """Store today's stock + window for one model; returns counts. Call after the listing upserts.

        ``unstored`` are ads of this page whose upsert failed: they stay in the window (they ARE on the
        page, so they are never reported as dropped) but get no panel row.
        """
        listings = page['listings']
        ids = [item['listing_id'] for item in listings]
        previous = self.previous_observation(model.key, now.date())
        usable_previous = previous if previous and now - previous.observed_at <= MAX_WINDOW_GAP else None
        previous_ids = json.loads(usable_previous.listing_ids) if usable_previous else []
        dropped = window_drops(previous_ids, ids) if usable_previous else []
        started_on = self.model_started_on(model.key)
        first_day = started_on is None or started_on == now.date()
        with self.sessions.begin() as session:
            panel_rows = {r.listing_id: r for r in session.query(ModelPanelListing).filter(
                ModelPanelListing.listing_id.in_(ids + dropped))} if ids or dropped else {}
            new = 0
            for rank, item in enumerate(listings, 1):
                lid = item['listing_id']
                if lid in unstored:
                    continue
                price = item['price'] if item.get('price_status') == 'priced' and item.get('price') else None
                row = panel_rows.get(lid)
                if row is None:
                    seen_before = known_first_seen.get(lid)
                    fresh = usable_previous is not None and (seen_before is None or seen_before >= usable_previous.observed_at)
                    new += fresh
                    session.add(ModelPanelListing(
                        listing_id=lid, model_key=model.key, first_seen_at=now, last_seen_at=now, first_rank=rank,
                        last_rank=rank, sightings=1, first_price=price, last_price=price,
                        entered_at_start=first_day, dropped_at=None))
                else:
                    row.last_seen_at, row.last_rank, row.sightings = now, rank, (row.sightings or 0) + 1
                    row.last_price = price if price is not None else row.last_price
                    row.dropped_at = None
            for lid in dropped:
                row = panel_rows.get(lid)
                if row is not None and row.dropped_at is None:
                    row.dropped_at = now
            observation = session.query(ModelStockObservation).filter_by(
                model_key=model.key, observed_on=now.date()).first()
            if observation is None:
                observation = ModelStockObservation(model_key=model.key, observed_on=now.date())
                session.add(observation)
            observation.observed_at, observation.run_id, observation.source_query = now, run_id, query
            observation.source_total, observation.page_listings = page['source_total'], len(ids)
            observation.priced_listings = sum(1 for i in listings if i.get('price_status') == 'priced' and i.get('price'))
            observation.new_listings = new if usable_previous else None
            observation.dropped_listings = len(dropped) if usable_previous else None
            observation.days_since_previous = (now.date() - usable_previous.observed_on).days if usable_previous else None
            # Every ad on page 1 is new: arrivals may exceed one page, so inflow is a lower bound.
            observation.inflow_saturated = bool(usable_previous and ids and new >= len(ids))
            observation.listing_ids = json.dumps(ids)
        events = None
        if run_id is not None:
            try:
                # Opens prioritized direct-check events for dropped ads; closes events for ads seen again.
                events = self.record_search_disappearances(run_id, now, query, dropped, ids)
            except SQLAlchemyError as exc:
                events = {'error': type(exc).__name__}
        return {'model_key': model.key, 'source_total': page['source_total'], 'page_listings': len(ids),
                'new_listings': new if usable_previous else None, 'dropped': len(dropped),
                'window_baseline': bool(usable_previous), 'events': events}

    def upsert_specs(self, listing_id, specs, now, *, from_detail=False):
        """Title-only specs never overwrite fields that an ad-page check filled."""
        if not specs or specs.get('source') is None:
            return False
        with self.sessions.begin() as session:
            row = session.get(ListingSpecs, listing_id)
            if row is None:
                row = ListingSpecs(listing_id=listing_id)
                session.add(row)
            elif not from_detail and row.source and row.source.startswith('detail'):
                return False
            for name in ('engine_liters', 'engine_family', 'engine_token', 'power_kw', 'power_hp', 'fuel',
                         'gearbox', 'gearbox_detail'):
                value = specs.get(name)
                if value is not None or from_detail:
                    setattr(row, name, value)
            row.source, row.updated_at = specs['source'], now
            return True

    def record_check(self, run_id, listing_id, now, result):
        super().record_check(run_id, listing_id, now, result)
        if result.get('outcome') != 'listed' or not result.get('listing'):
            return
        try:
            from scrapers.vehicle_specs import parse_specs
            attrs = result.get('evidence', {}).get('attributes', {})
            self.upsert_specs(listing_id, parse_specs(result['listing'].get('title'), attrs), now, from_detail=True)
        except SQLAlchemyError as exc:  # ancillary; never fail a direct check over spec fields
            log.warning('Spec fields not stored: %s', type(exc).__name__)

    def attach_panel_report(self, run_id, panel_report):
        """Add the panel summary to the day's run report; status/counters stay the feed's own."""
        from database.website_tracking import WebsiteRun
        if run_id is None:
            return
        with self.sessions.begin() as session:
            run = session.get(WebsiteRun, run_id)
            if run is None:
                return
            report = json.loads(run.report or '{}')
            report['market_panel'] = panel_report
            run.report = json.dumps(report, ensure_ascii=False, default=str)


def utcnow():
    return datetime.utcnow()
