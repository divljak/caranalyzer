# Panel coverage failures, 29 December 2026–1 January 2027

## Evidence sources

Read-only SELECTs from Supabase project `ojmokmsjppkqwppmrzpv`, cross-checked against the
`collection.json` diagnostics artifacts for the five Dec 30–Jan 1 Actions runs below.
The local checkout's `.env.local` contained no `DATABASE_URL`; the existing Supabase connector
provided the SELECT access instead. No collection was triggered and no production data changed.

- `website_collection_runs.report` is JSON text. Its `market_panel` object stores failures,
  their browser diagnostics, `already_observed`, `not_attempted`, and daily `coverage`.
  Its top-level status and error counters describe the feed, not the panel.
- `model_stock_observations` has one row per `(model_key, observed_on)`, including `run_id`,
  `source_total`, `page_listings`, and the page window. These rows define successful coverage.
- `model_panel_listings` tracks individual ads, not model-read success.
- `market_panel_budget.panel_visits` counts daily panel visits, including unsuccessful attempts.
  `website_collection_budget` holds feed visits and the shared refusal pause.
- The diagnostics artifact also keeps the per-model successful summaries omitted from the stored
  run report. No workflow logs or private recovery backups were needed.

## Per-run results

“Other models” means the remaining configured keys in `config/tracked_models.json`; all 35
models have filters. Every failed read below was `WebsiteDOMTimeout` / `dom_timeout`.

| UTC date / trigger | Actions run / DB run | Models read in this run | Failed or not attempted | Coverage after run |
| --- | --- | --- | --- | --- |
| Dec 29 morning (before PR #85) | [52471118574](https://github.com/divljak/caranalyzer/actions/runs/52471118574) / 101 | All 31 other models | Failed: `volvo-xc60`, `mercedes-glc`, `skoda-superb`, `vw-passat`; no models unattempted | 31/35 (from observation rows; old code did not attach coverage) |
| Dec 29 fallback | [52575274085](https://github.com/divljak/caranalyzer/actions/runs/52575274085) / 102 | `mercedes-glc`, `skoda-superb`, `volvo-xc60`, `vw-passat` | None; other 31 already read | 35/35 |
| Dec 30 morning | [52701338223](https://github.com/divljak/caranalyzer/actions/runs/52701338223) / 103 | All 34 other models | Failed: `vw-passat` after 2 attempts; no models unattempted | 34/35 |
| Dec 30 fallback | [52800402256](https://github.com/divljak/caranalyzer/actions/runs/52800402256) / 104 | `vw-passat` | None; other 34 already read | 35/35 |
| Dec 31 morning | [52921930162](https://github.com/divljak/caranalyzer/actions/runs/52921930162) / 105 | All 30 other models | Failed: `bmw-serija-3`, `audi-a5` after 2 attempts each; `vw-passat`, `vw-tiguan`, `audi-a4` after 1 each; no models unattempted | 30/35 |
| Dec 31 fallback | [53008518112](https://github.com/divljak/caranalyzer/actions/runs/53008518112) / 106 | `audi-a5` | Failed: `bmw-serija-3` after 1 attempt; unattempted: `vw-passat`, `vw-tiguan`, `audi-a4`, reason `panel_budget`; other 30 already read | 31/35 |
| Jan 1 morning | [53105554512](https://github.com/divljak/caranalyzer/actions/runs/53105554512) / 107 | All 35 | None | 35/35 |

Successful observation totals were nonzero throughout (minimum 202–390 depending on the run).
Legitimate zero-result pages are already stored and counted as read; an offline regression covers
that behavior. Daily panel counters were 39, 37, 40, and 35 for Dec 29, 30, 31, and Jan 1 respectively.

## Diagnosis

The initial failures are real DOM verification timeouts, predating PR #85. The failed pages returned
HTTP 200, `ready_state=complete`, 48 cards and 48 priced cards, and pagination. The parser could not
read the required result count even after approximately 45 seconds on the same page
(`result_heading_present=false`, `hydration_wait=true`). They were not empty search results,
HTTP refusals, database errors, or navigation timeouts. The saved diagnostics cannot distinguish
incomplete hydration from a result-count markup variation; no unverified count is accepted.

Passat recurred on Dec 29–31, but it recovered on the Dec 29/30 fallbacks. The other affected models
varied, and Jan 1 read every model, including Passat and BMW Serija 3. The evidence does not establish
a permanently broken model filter or slug.

PR #85 exposed incomplete coverage correctly but allocated retries before knowing how many models
would need the fallback. On Dec 31, the morning used 35 first reads plus 3 retries, leaving just 2
of the 40 panel visits for 5 missing models. The fallback did run despite the feed's healthy
`budget_exhausted` no-op. It spent its two visits on BMW Serija 3 (timeout) and Audi A5 (success),
then the panel ceiling prevented visiting the remaining three. The 60-request cap also ended full:
3 feed + 17 detail + 40 panel visits. The coverage check correctly reported 31/35.

## Change and limits

Finish all first reads before retrying timed-out models. Recalculate spare visits before each retry,
reserving one future fallback visit for every model still unread. With five misses and five spare
visits, all five visits stay for the fallback; with fewer misses, same-run retries still run after a
60-second delay. At most one retry per model per run is allowed. Existing hard caps, spacing,
refusal pauses, the three-consecutive-failure stop, and incomplete-coverage alerts still apply.

This fixes avoidable fallback starvation; it does not promise that a repeatedly unverifiable OLX
page will recover. More than five missed models, repeated fallback timeouts, or a refusal can still
leave coverage incomplete and must still fail the run. Parser changes would need page evidence
beyond the saved diagnostics. No schema or model-filter changes are needed.

## Validation

The five-timeout regression failed on the original implementation (3 early retries instead of 0).
After the fix, both four- and five-model fallback recovery reach 35/35; six misses still stop at
40 panel visits and fail incomplete coverage. Regression tests also cover legitimate zero results,
first reads preceding retries, and avoiding a false three-model failure streak across passes.

All database tests used disposable loopback PostgreSQL 15 with the existing migrations and CI's
`en_US.UTF-8` locale; Python 3.13 used the existing local environment. Production Supabase was
accessed only with SELECTs. Results:

- Focused pytest (panel, direct collector, resilience, sync, navigation, PIK parsing, outcomes,
  health, and wrapper): **191 passed**, 2 subtests passed; one existing SQLAlchemy deprecation warning.
- `collector-verify.yml` collector unittest command: **250 tests, OK**, including PostgreSQL cases.
- Wrapper unittest command: **20 tests, OK**.
- Outcome/health unittest command: **31 tests, OK**.
- Mileage/panel unittest command: **14 tests, OK** (also included in the final collector run).
- `telegram-tests.yml` broad Telegram/API unittest command: **860 tests, OK, 1 skipped** because
  `frontend/dist` is absent. An initial C-locale database caused six matching failures; using CI's
  locale resolved all six without application changes.
- `git diff --check`: clean.

The Docker daemon and packaged ChromeDriver were unavailable, so the pinned image build and real
Chromium loopback checks could not run locally. No workflows or collection runs were triggered.
