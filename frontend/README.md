# Car Analyzer UI

The React, TypeScript and Vite workspace is in Bosnian and has two pages. The app is `src/refined/Workspace.tsx`; shared design tokens are in `../design/tokens/`.

| Route | Page |
| --- | --- |
| `/brzo` | "Šta se brzo prodaje": the tracked models |
| `/brzo?prikaz=marke` | "Pregled marki": weekly active ads per brand |
| `/provjeri`, `/provjeri/:modelKey` | "Provjeri model": one tracked model with filters |

`/`, `/pregled`, `/market`, `/compare`, `/following` and `/models/:make/:model` redirect to these, so old bookmarks and the bot's website button keep working. The data comes from the read-only `/api/panel/*` endpoints (see `../docs/MARKET_PANEL.md`). The older Market, Model analysis, Compare and Following pages were removed; their API endpoints remain in `dealer_api.py`.

## Run against a local PostgreSQL database

Create a Python environment, install the API dependencies, and select a local PostgreSQL database. Replace the example connection below with your local connection or restored collector copy:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dealer.txt
export DATABASE_URL=postgresql+psycopg2://postgres@127.0.0.1:5432/car_analyzer_local
.venv/bin/python -m database.models
npm --prefix frontend ci
npm --prefix frontend run build
.venv/bin/python -m uvicorn dealer_api:app --host 127.0.0.1 --port 8010
```

Open http://127.0.0.1:8010/brzo for the built app. The schema command creates collector tables and applies compatible column additions; API startup creates its supporting tables. An empty database shows the "data is still being collected" state. Select a local database, because startup writes labels and supporting tables there.

For frontend development, keep the API running and start `npm --prefix frontend run dev` in a second terminal. Open http://127.0.0.1:8080/brzo. Vite proxies `/api` to port 8010.

The API uses loopback host checks and cross-origin write protection. Public hosting requires authentication and user isolation before exposing this private workspace.

## Checks

From `frontend/`:

```sh
npx tsc -p tsconfig.app.json --noEmit
npx eslint src vite.config.ts
npm run build
```

Backend parser checks can run without a database:

```sh
.venv/bin/python -m unittest discover -s tests -p test_market_labels.py
.venv/bin/python -m unittest discover -s tests -p test_listing_details.py
```

API integration tests require a separate, disposable PostgreSQL database with the schema initialized above. Set both `DATABASE_URL` and `DEALER_TEST_DATABASE_URL` to that test database before running:

```sh
.venv/bin/python -m unittest discover -s tests -p test_dealer_api.py
```

## Evidence

Asking prices are not transaction prices, and an ad that disappeared is not a confirmed sale. Always read `n` next to a number. A brand's ad count says nothing about how fast its cars sell.
