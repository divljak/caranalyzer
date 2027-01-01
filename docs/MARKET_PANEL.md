# Market panel

Goal: answer "which cars sell fast here, and how does model X sell?" by following the same 35
models every day, instead of only the newest ~150 ads of the whole car category.

Nothing here is a confirmed sale. "Gone" means the ad left OLX. Every price is an asking price.

## What one day does (when switched on)

After the existing feed run (3 newest-first pages + up to 20 ad-page checks), for each tracked model
in `config/tracked_models.json` that has an OLX filter:

1. **One** search request: the model's first result page, newest first.
2. `model_stock_observations`: OLX's own "N oglasa" total for that model (stock), the page-1 ad ids in
   order, how many of them we had never seen (arrivals), and how many dropped out (below).
3. The page-1 ads are upserted into `car_listings` / `listing_snapshots` as usual and join the panel in
   `model_panel_listings` (with `model_key`). Engine, kW, fuel and gearbox parsed from the title go to
   `listing_specs`; ad-page checks later overwrite them with the ad's own labels.
4. **Window drops.** An ad that was on yesterday's page 1 and is missing today, while an ad that was
   *older* than it is still on page 1, was not pushed down by newer ads. It gets `dropped_at` and a
   `listing_disappearances` event, which puts it at the front of the existing direct-check lane for
   confirmation (`unavailable` x3 over 72 h -> `removed_unconfirmed`). Ads below the floor may only have
   moved to page 2 and are never counted.
5. Detail-check lane (still 20 per day, same rules): panel window drops go first inside the existing
   disappearance share (50 %); up to 30 % of the slots re-check panel ads that are 30+ days old and that
   nothing has seen since their day 30, so their 30-day outcome becomes known.

## OLX requests per day (hard limits)

| What | Requests |
| --- | --- |
| Feed: newest pages (unchanged) | 3 (+1 only for the single page-1 retry) |
| Ad-page checks (panel-aware priority) | up to 20 |
| Market panel: one page-1 search per configured model | 35 |
| Market panel retries for timed-out models (`panel_retries`) | 0-5 |
| **Total** | **at most 60 (`daily_request_cap`), hard** |

- Every visit is counted before navigation, at least 15 s apart (shared spacing with the feed).
- Panel searches have their own counter (`market_panel_budget`) and the cap counts feed + details + panel.
- Code ceilings, whatever the config says: panel <= 40, cap <= 60, delay >= 15 s, feed <= 3, details <= 20.
- WebsiteBlocked (403/429/challenge): 24 h pause for all website checks, the run stops at once. A pause
  already in force means no visit. Three failed models in a row stop the run.
- An ad the database rejects (out of range, too long, constraint) is logged and skipped. Its model and the
  rest of the run continue; a page where most ads are rejected counts as a failed model.
- A same-day rerun (the schedule fallback) visits only models not yet read that day, within the same caps.

### Timeouts and retries

- **Feed:** the first search page that times out gets one retry (3 min later, fresh browser). A page that still
  times out is skipped (`skipped_pages` in the run report); the other pages, ad checks and panel still run.
  A timed-out ad page is recorded as `check_failed`; two in a row stop the ad checks, not the run.
- **Panel:** finish every first read before retrying timed-out models once, after a 60 s pause. Each retry
  must leave one fallback visit per model still unread. Five misses keep all five spare visits for the
  fallback; fewer misses can use spare visits in this run without starving later models.
- **Budget:** while a tracked model is unread, ad-page checks stop at 16 so that 35 + 5 panel visits fit under
  60. After the panel, the checks that were held back and are not needed run (back up to 20 on a normal day).
- **Coverage:** `market_panel.coverage` in the run report lists the models still unread today. Any missing model
  fails the run, so the fallback does not count the day as done, and the health check names them.
- Mileage that is negative or above 500,000 km is stored as unknown.

### When the panel fails the run

The collector exits 1 (red job, Telegram alert, the fallback does not count the day as done) when the panel
did not finish, raised, was paused or refused, stopped after three failed models in a row, or left **any**
tracked model unread today (also after a planned budget stop). Skipped ads do not fail it. The morning digest
then shows a warning instead of "Sve radi". The rule is `panel_problem` in `database/run_outcome.py`.
- The model order rotates daily, so a stop never skips the same models every day.

Extra run time: measured ~2 min per model (15 s spacing + page load), ~70 min for 35 models. `daily-collect.yml` timeout is 100 min.

## Metrics (`market_metrics.py`)

Groups: model, model + 3-year band (2012-2014, 2015-2017, ...), model + band + engine token
("2.0 TDI", "1.6 dizel"; "motor nepoznat" when the ad does not say).

| Metric | Definition |
| --- | --- |
| Stock + 7/30-day trend | Model-level "N oglasa" (not per band/engine). Arrow: +-5 % is flat. |
| % gone within 30 days | Ads first seen 30+ days ago with a known outcome: gone by day 30, or seen listed on/after day 30. Unknown fates are left out. Shown only with n >= 10. |
| Median days on market | Gone ads with a known start (ads already listed on the panel's first day are excluded). Gone = confirmed removal, pending removal, or window drop. |
| Asking price median / p25 / p75 | Ads seen in the last 14 days and not gone. |
| Last price before gone, avg first->last drop | Gone ads. |
| Stock-flow estimate | avg stock / (arrivals per day - stock growth per day), 14+ days of data. Reposted ads count as arrivals, so it reads short. |
| Confidence | `nema dovoljno podataka` below 21 panel days or < 10 gone ads; `pouzdano` from 30 gone ads and 28 days; otherwise `okvirno`. No label or ranking below the gate. |
| Speed label | `brzo` median <= 21 d (and >= 40 % gone in 30 d if known); `sporo` median > 45 d or < 20 % gone in 30 d; else `srednje`. `izbjegavaj` = sporo + stock up >= 10 % in 30 d + avg drop >= 5 % or >= 30 % of ads cut price. |

All thresholds are constants at the top of `market_metrics.py`.

The speed labels are currently hidden on the dashboard while the formula is reworked: set
`SPEED_LABELS_PAUSED` to `false` in `frontend/src/refined/panel.ts` to show them again. The API still
returns them.

Known biases: for high-volume models page 1 covers only 1-3 days of new ads, so window drops catch
mostly fast disappearances; the day-30 follow-up lane is there to balance that, but it is small
(~6 checks/day). Medians early on read short (only fast ads have had time to go).

## Dashboard (`/brzo`, `/provjeri`)

GET-only endpoints in `dealer_api.py`:

| Endpoint | What |
| --- | --- |
| `/api/panel/overview?level=engine\|band\|model` | ranked groups, `avoid`, `collecting`, panel days, thresholds, caveats |
| `/api/panel/models` | tracked models from the config (no database read) |
| `/api/panel/models/{key}?year_min&year_max&engine&km_max` | stat cards, chart points, cheapest active ads, recently gone ads |
| `/api/panel/brands` | every OLX car brand by active ads + week-over-week change (see "Brand stock overview") |

Before the migration is applied the endpoints answer with empty data and
`panel_installed: false`; every other database error is a generic 503. The pages show
`n` next to every number, the caveats, and "Podaci se skupljaju — prvi pouzdan poredak
nakon ~3–4 sedmice praćenja." until a group passes the confidence gate.

## Turning it on (Ogi)

1. ~~Apply `supabase/migrations/20261206120000_market_panel.sql`~~ Done: applied live on 6 Dec 2026 as version 20261206132202. It also
   lets `car_analyzer_app` read `listing_disappearances` and the `listing_market_days*` views.
2. Fill the OLX filters. For each model: open olx.ba, choose Automobili, the make and the model, copy the
   URL, then `python scripts/tracked_models.py set vw-golf '<url>'`. `python scripts/tracked_models.py todo`
   lists what is missing. Models without a filter are skipped and cost no request.
3. Try one run: Actions -> Daily collection -> Run workflow with `market_panel` ticked (add `force` if
   today's run already succeeded).
4. Daily: `market_panel` now defaults to `true` (so the VPS dispatch gets it) and the schedule fallback sets it
   explicitly; untick it for a feed-only run. Verify mode never visits OLX.

Without step 1 the flag fails safe: the panel reports `failed` and the run exits 1, while the feed result and
backups are unchanged.

## Brand stock overview (`/brzo?prikaz=marke`)

Goal: how many active car ads **every** OLX brand has (all 137, not only the 35 tracked models) and how that
changes week over week. OLX has no per-model counts in a light API, but it does give per-brand totals.
A brand total counts active ads. **It says nothing about how fast they sell** (the page says so too).

### What it collects

Once a week (Sunday), separate from the daily run: `scripts/direct_collector.py --brand-stock`
(`run_brand_stock.py`, `scrapers/olx_brand_stock.py`, `database/brand_stock.py`).

1. `GET https://api.olx.ba/categories/18/brands` -> the brand list (1 request). If it cannot be read, the
   committed `config/olx_brands.json` (137 brands, fetched 6 Dec 2026) is used instead.
2. For each brand, **one** `GET https://api.olx.ba/search?category_id=18&brand=<id>&brands=<id>&per_page=1`;
   `meta.total` is the number stored. The order rotates weekly, so a stopped run does not always miss the same brands.
3. One row per brand and UTC day in `brand_stock_observations` (observed_on, brand_id, brand_name, total,
   collected_at), upserted on `(observed_on, brand_id)`. Every brand is written as soon as it is read, so a stopped
   run keeps what it got, and a rerun on the same day skips brands it already has (no duplicates, no wasted requests).

### How `meta.total` was validated (6 Dec 2026, 8 real requests, 15 s apart, all HTTP 200)

| Query | `meta.total` | Compared with |
| --- | --- | --- |
| `category_id=18` (no brand) | 48,725 | equals the "Vozila" `count` in the same response |
| `brand=89` (Volkswagen) | 11,977 | >= Golf + Passat + Tiguan on the site (3,817 + 2,888 + 1,257 = 7,962) |
| `brand=7` (Audi) | 6,557 | >= A4 + A6 + A3 on the site (1,365 + 1,323 + 1,049 = 3,737) |
| `brand=77` (Skoda) | 3,797 | >= Octavia on the site (1,685) |
| `brand=89, models=1587` (Golf) | 3,825 | site showed 3,817 earlier that day (+8) |
| `brand=77, models=1450` (Octavia) | 1,694 | site showed 1,685 earlier that day (+9) |
| `/categories/18/brands` | 137 brands | `{id, name, slug, icon_url}`, no duplicates |

Findings:

- **`meta.total` is the same number the site shows for the same filter**: the two model-level checks differ from the
  site by +8 and +9 ads (0.2-0.5 %), the drift of ads published between the morning panel run and the check. The
  brand filter itself works: the first ad of each response carries the requested `brand_id`.
- **The 48,725 vs 47,791 gap is not a query problem.** "Automobili 47,791" is `active_listings` in the response's
  `aggregations`: a static, cached counter, identical in all 7 search responses (even brand-filtered ones) and
  identical to the number seen hours earlier, while the live `meta.total` moved from 48,746 to 48,725. A 100-ad page
  of the category (page 7) held only `listing_type=sell`, `status=active`, `category_id=18`, `type=single`,
  `visible=true` ads, so there is no visible second population (wanted ads, other categories) to filter out.
  Nothing was added to the query. The live count for a brand is the number to use.
- Sum over all brands: three brands alone are 22,331 ads (46 % of 48,725) and every sampled ad had a `brand_id`,
  so the sum of 137 live brand totals is expected within a few percent of the live category total. That sum is
  shown on the page ("zbir svih marki") and is a sanity check for the first run, not an exact identity.

### Request budget (separate from the panel)

| What | Requests |
| --- | --- |
| Brand list | 1 |
| One search per brand | 137 today |
| **Per week** | **~138, hard cap 150 per UTC day** (counted before sending, failures included) |

- At least 15 s between requests (the shared spacing in `website_collection_budget`), ~16 s in practice -> ~37 min.
  The workflow timeout is 75 min (build ~3 min + run ~37 min + two backups ~3 min).
- Own counter `brand_stock_budget`; it never touches `market_panel_budget` (60/day cap) or the feed counters.
  Code ceilings, whatever the caller asks: 150 requests, spacing >= 15 s.
- **Pause**: 403/429/challenge (a non-JSON 200 that looks like a challenge counts too) -> `WebsiteBlocked`: all
  website checks are paused for 24 h (`pause_until`, shared with the feed and the panel), the run stops at once,
  nothing more is sent and the exit code is 1 (the failure alert fires). A pause already in force means no request.
  Read failures (HTTP 5xx, timeouts, odd payloads) are never retried; three in a row stop the run.
- Exit code: 0 when finished, when the migration is not applied (see below) or after only isolated read failures;
  1 for anything that stopped the run early (refusal, existing pause, request cap, three failures, database error).

### Running it

- **Weekly**: `.github/workflows/brand-stock.yml`, Sundays 12:30 UTC. The *schedule* only runs when the repository
  variable `BRAND_STOCK_ENABLED` is exactly `true` (Settings -> Secrets and variables -> Actions -> Variables).
- **Manually** (always allowed, also before the variable is set): Actions -> "Brand stock overview" -> Run workflow.
  It uses the same concurrency group as the daily run, so the two never run at once.
- **Safe before the migration**: without the tables the collector prints "Brand stock tables are not installed ...
  nothing to do, no OLX request was made." and exits 0 (backups still run). The dashboard answers with an empty list.
- Locally there is no shortcut: the run needs the collector and backup credentials like the daily collection.

### What the migration adds (`supabase/migrations/20261207090000_brand_stock.sql`, not applied)

- `brand_stock_observations`: `id`, `observed_on date`, `brand_id int`, `brand_name text`, `total int >= 0`,
  `collected_at timestamptz`, `UNIQUE (observed_on, brand_id)`.
- `brand_stock_budget`: `day date` primary key, `brand_visits int >= 0`.
- RLS on both. `car_analyzer_collector`: select, insert, update (no delete). `car_analyzer_backup` and
  `car_analyzer_app` (the hosted dashboard): select only. Same policies as the market panel tables.
- Both tables are in the backups whenever they exist (`scripts/sync_supabase.py` OPTIONAL, canonical and off-VPS
  validators). After applying it, record it in `supabase/applied-history.json` and drop it from `PENDING` in
  `tests/test_migration_source_history.py` (as was done for the panel migration).

### Dashboard

`GET /api/panel/brands` (read-only; inside the optional link gate together with `/brzo`) returns every brand by
latest total (descending), each with `change` / `change_pct` against the observation closest to 7 days earlier
(5-16 days; none -> `null`, shown as "nema prethodne sedmice"), the observation date, and the tracked models of
that brand (links to `/provjeri/<key>`). Before the migration or before the first weekly run it returns
`brands: []` and `installed: false`, not a 500. The "Pregled marki" view of `/brzo` (`/pregled` redirects to it) has a search box (ignores
case and diacritics), three orderings (most ads, biggest rise, biggest fall) and shows the observation date and the
caveat "Broj oglasa po marki; ne govori koliko se brzo prodaju.".

## Backups

The per-run backup (`scripts/backup_supabase.py`, encrypted GitHub artifact) now always includes
`listing_disappearances`, and includes the four panel tables (and the two brand stock tables) whenever they exist. Restore and the
canonical/off-VPS validators accept both older 12-table and newer snapshots.
