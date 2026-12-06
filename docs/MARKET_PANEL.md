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
| Ad-page checks (unchanged count, panel-aware priority) | 20 |
| Market panel: one page-1 search per configured model | 35 |
| **Total** | **58, at most 59; hard cap 60** |

- Every visit is counted before navigation, at least 15 s apart (shared spacing with the feed).
- Panel searches have their own counter (`market_panel_budget`) and the cap counts feed + details + panel.
- Code ceilings, whatever the config says: panel <= 40, cap <= 60, delay >= 15 s, feed <= 3, details <= 20.
- WebsiteBlocked (403/429/challenge): 24 h pause for all website checks, the run stops at once. A pause
  already in force means no visit. Three read failures in a row stop the panel for the day.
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

Without step 1 the flag fails safe: the panel reports `failed` and the feed result, exit code and backups
are unchanged.

## Backups

The per-run backup (`scripts/backup_supabase.py`, encrypted GitHub artifact) now always includes
`listing_disappearances`, and includes the four panel tables whenever they exist. Restore and the
canonical/off-VPS validators accept both older 12-table and newer snapshots.
