"""Morning digest renderer, honesty rules, idempotency, and cron auth."""
import json
import os
from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

import dealer_api
from telegram_bot import Html, TelegramAPIError, TelegramConfigurationError, html_to_text
from telegram_digest import (
    CUTS_SQL,
    CLEAN_SQL,
    RUN_SQL,
    SEEN_SQL,
    DigestConfig,
    FileLedger,
    load_digest_evidence,
    MemoryLedger,
    cron_authorized,
    handle_digest,
    in_send_window,
    plan_delivery,
    render_digest,
)


SARAJEVO = ZoneInfo("Europe/Sarajevo")
SECRET = "test_only_cron_secret_123"
TOKEN = "test-only-token"
ENV = {
    "TELEGRAM_BOT_TOKEN": TOKEN,
    "TELEGRAM_CHAT_ID": "-5332163835",
    "CRON_SECRET": SECRET,
    "BOT_TIMEZONE": "Europe/Sarajevo",
    "TELEGRAM_MARKET_URL": "https://cars.example/market",
    "TELEGRAM_DIGEST_SEND": "1",
}


def utc(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


def evidence(**overrides):
    base = {
        "generated_at": utc("2026-11-05T08:45:00"),
        "run": {
            "status": "partial",
            "started_at": utc("2026-11-05T07:17:00"),
            "finished_at": utc("2026-11-05T07:21:00"),
            "search_attempted": 4,
            "detail_attempted": 6,
            "details_completed": 2,
            "observations": 110,
            "new_listings": 47,
            "errors": 5,
        },
        "clean_at": utc("2026-10-01T17:31:22"),
        "latest_snapshot": utc("2026-11-05T07:20:00"),
        "price_sample": 214,
        "price_drops": 3,
        "price_increases": 1,
        "notable_cuts": [
            {
                "listing_id": "1001",
                "make": "Volkswagen",
                "model": "Golf",
                "year": 2016,
                "asking_price": 18500,
                "previous_price": 19200,
                "observed_at": utc("2026-11-04T09:00:00"),
            },
            {
                "listing_id": "1002",
                "make": "Škoda",
                "model": "Octavia",
                "year": 2018,
                "asking_price": 24900,
                "previous_price": 26000,
                "observed_at": utc("2026-11-03T09:00:00"),
            },
        ],
        "first_seen": [
            {
                "listing_id": "2001",
                "make": "Audi",
                "model": "A4",
                "year": 2015,
                "price": 22000,
                "mileage": 160000,
                "n": 6,
                "med_price": 26800,
                "discount_pct": 18,
                "first_seen_at": utc("2026-11-05T07:18:00"),
            },
            {
                "listing_id": "2002",
                "make": "Renault",
                "model": "Megane",
                "year": 2017,
                "price": 16400,
                "mileage": 120000,
                "n": 5,
                "med_price": 19500,
                "discount_pct": 16,
                "first_seen_at": utc("2026-11-05T07:19:00"),
            },
        ],
    }
    base.update(overrides)
    return base


def visible(html_text):
    """What a reader sees (tags removed, entities decoded)."""
    return html_to_text(html_text)


class DigestRendererTests(unittest.TestCase):
    def test_partial_stale_digest_is_compact_and_honest(self):
        text = render_digest(evidence(), SARAJEVO)
        self.assertIsInstance(text, Html)
        lines = text.split("\n")
        self.assertEqual("🚗 <b>Garaža · četvrtak 5. nov</b>", lines[0])
        self.assertEqual("⚠️ Djelimičan prolaz kolektora · 47 novih oglasa · 5 grešaka"
                         " · cijene orijentaciono (zadnji čist prolaz 1. okt, 19:31)", lines[1])
        self.assertEqual(
            '📉 <a href="https://olx.ba/artikal/1001">Volkswagen Golf 2016</a> '
            "−700 KM → <b>18.500 KM</b> <s>19.200</s> (−4%)", lines[2])
        self.assertIn("Škoda Octavia 2018</a> −1.100 KM", lines[3])
        self.assertEqual(
            '🆕 <a href="https://olx.ba/artikal/2001">Audi A4 2015</a>: <b>22.000 KM</b> · '
            "18% ispod medijana 26.800 KM za 6 sličnih · 160.000 km", lines[4])
        self.assertIn("16% ispod medijana 19.500 KM za 5 sličnih · 120.000 km", lines[5])
        self.assertEqual(7, len(lines))
        self.assertTrue(lines[6].startswith("<i>Tražene cijene, ne prodajne."))
        self.assertIn("ne datum objave", lines[6])
        for gone in ("Detalji kolektora", "<blockquote", "…još", "Padovi cijena", "Najzanimljivije"):
            self.assertNotIn(gone, text)
        self.assertNotIn("olx.ba", visible(text))
        lowered = visible(text).lower()
        for banned in ("sold", "prodat", "newly posted", "novo objav", "deal", "preporuku", "najbolj"):
            self.assertNotIn(banned, lowered)

    def test_at_most_three_drops_and_three_standouts_are_shown(self):
        cuts = [dict(evidence()["notable_cuts"][0], listing_id=str(n)) for n in range(5)]
        seen = [dict(evidence()["first_seen"][0], listing_id=str(2000 + n)) for n in range(5)]
        text = render_digest(evidence(notable_cuts=cuts, first_seen=seen), SARAJEVO)
        self.assertEqual(3, text.count("📉"))
        self.assertEqual(3, text.count("🆕"))

    def test_standout_query_keeps_its_thresholds(self):
        sql = " ".join(SEEN_SQL.split())
        self.assertTrue(sql.endswith("LIMIT 3"))
        self.assertIn("r.price<=0.85*k.med_price AND r.mileage<=k.med_km", sql)
        self.assertIn("HAVING count(*)>=4", sql)

    def test_there_is_no_seven_day_or_weekly_trend_line(self):
        leftovers = {"label": "Volkswagen Golf 7", "change_pct": -4, "med_cur": 12400, "n_cur": 23}
        for cuts in (evidence()["notable_cuts"], []):
            text = render_digest(evidence(trend=leftovers, hot={"make": "VW", "n": 9, "total": 20},
                                          notable_cuts=cuts), SARAJEVO, "https://cars.example")
            for gone in ("🔥", "sedmic", "7 dana", "Najviše novih"):
                self.assertNotIn(gone, text)

    def test_deep_links_open_the_check_for_make_model_and_exact_year(self):
        cut = dict(evidence()["notable_cuts"][1], make="Mercedes-Benz", model="C 220", year=2018)
        seen = dict(evidence()["first_seen"][0], make="Land Rover", model="A&B / <x>", year=None)
        text = render_digest(evidence(notable_cuts=[cut], first_seen=[seen]), SARAJEVO,
                             "https://cars.example")
        # the family the panel tracks, URL-encoded, with & escaped for Telegram HTML
        self.assertIn('<a href="https://cars.example/provjeri?marka=Mercedes-Benz&amp;model=C-Klasa'
                      '&amp;godina=2018">Provjeri</a>', text)
        self.assertIn('href="https://cars.example/provjeri?marka=Land%20Rover&amp;'
                      'model=A%26B%20%2F%20%3Cx%3E">Provjeri</a>', text)
        self.assertEqual('📊 <a href="https://cars.example/brzo">Otvori dashboard</a>', text.split("\n")[-1])
        skoda = render_digest(evidence(), SARAJEVO, "https://cars.example")
        self.assertIn("marka=%C5%A0koda&amp;model=Octavia&amp;godina=2018", skoda)

    def test_a_market_page_url_still_links_to_the_dashboard_root(self):
        for url in ("https://cars.example/market", "https://cars.example/market/",
                    "https://cars.example/", "https://cars.example/brzo?x=1"):
            text = render_digest(evidence(), SARAJEVO, url)
            self.assertIn('href="https://cars.example/provjeri?marka=Volkswagen&amp;model=Golf&amp;godina=2016"',
                          text, url)
            self.assertIn('href="https://cars.example/brzo"', text, url)

    def test_no_dashboard_links_without_a_market_url_or_a_model(self):
        for url in (None, ""):
            text = render_digest(evidence(), SARAJEVO, url)
            self.assertNotIn("Provjeri", text)
            self.assertNotIn("dashboard", text)
        cut = dict(evidence()["notable_cuts"][0], model=None)
        text = render_digest(evidence(notable_cuts=[cut], first_seen=[]), SARAJEVO, "https://cars.example")
        self.assertNotIn("Provjeri", text)

    def test_a_run_older_than_a_day_is_not_reported_as_all_good(self):
        old = dict(evidence()["run"], status="completed", errors=0,
                   started_at=utc("2026-11-04T07:17:00"), finished_at=utc("2026-11-04T07:21:00"))
        text = render_digest(evidence(run=old, clean_at=utc("2026-11-04T07:21:00"), first_seen=[]), SARAJEVO)
        self.assertEqual("⚠️ Nema prolaza kolektora u zadnja 24h (zadnji 4. nov, 08:21)", text.split("\n")[1])
        self.assertNotIn("Sve radi", text)
        failed = dict(old, status="failed", errors=3)
        lines = render_digest(evidence(run=failed), SARAJEVO).split("\n")
        self.assertIn("nije uspio", lines[1])
        self.assertIn("Nema prolaza kolektora u zadnja 24h", lines[2])

    def test_warning_line_only_on_anomalies(self):
        clean = evidence(clean_at=utc("2026-11-04T17:31:22"),
                         run=dict(evidence()["run"], status="completed", errors=0, new_listings=47))
        self.assertNotIn("Pažnja", render_digest(clean, SARAJEVO))
        zero = evidence(clean_at=utc("2026-11-04T17:31:22"),
                        run=dict(evidence()["run"], status="completed", errors=0, new_listings=0))
        text = render_digest(zero, SARAJEVO)
        lines = text.split("\n")
        self.assertTrue(lines[1].startswith("✅"))
        self.assertEqual("⚠️ Pažnja: 0 novih oglasa u zadnjem prolazu", lines[2])
        self.assertEqual(1, text.count("Pažnja"))

    def test_warning_line_is_not_repeated_when_the_status_line_already_warns(self):
        text = render_digest(evidence(), SARAJEVO)  # partial run with 5 errors: status line is ⚠️
        self.assertNotIn("Pažnja", text)
        self.assertEqual(7, len(text.split("\n")))

    def test_anomaly_line_reports_errors_on_a_run_the_status_line_calls_ok(self):
        from telegram_digest import _anomaly_line
        run = {"new_listings": 12, "errors": 2}
        self.assertEqual("⚠️ Pažnja: 2 greške u zadnjem prolazu", _anomaly_line(run, "✅ Sve radi"))
        self.assertIsNone(_anomaly_line({"new_listings": 12, "errors": 0}, "✅ Sve radi"))

    def test_clean_run_is_one_green_line_and_hides_the_stale_warning(self):
        text = render_digest(evidence(
            clean_at=utc("2026-11-04T17:31:22"),
            run={
                "status": "completed",
                "started_at": utc("2026-11-05T07:17:00"),
                "finished_at": utc("2026-11-05T07:21:00"),
                "search_attempted": 3,
                "detail_attempted": 4,
                "details_completed": 4,
                "observations": 80,
                "new_listings": 76,
                "errors": 0,
            },
        ), SARAJEVO)
        self.assertEqual("✅ Sve radi · 76 novih oglasa · 0 grešaka", text.split("\n")[1])
        self.assertNotIn("⚠️", text)

    def test_a_run_limited_only_by_the_page_budget_reads_as_healthy(self):
        run = dict(evidence()["run"], status="partial", errors=0,
                   report=json.dumps({"stopped_reason": "discovery_budget_incomplete", "rejected": 0}))
        text = render_digest(evidence(run=run, clean_at=utc("2026-11-04T17:31:22")), SARAJEVO)
        self.assertEqual("✅ Sve radi · 47 novih oglasa · 0 grešaka · dnevni budžet stranica iskorišten",
                         text.split("\n")[1])
        self.assertNotIn("⚠️", text)

    def panel_run(self, panel, **overrides):
        run = dict(evidence()["run"], status="completed", errors=0,
                   report=json.dumps({"market_panel": panel}))
        run.update(overrides)
        return render_digest(evidence(run=run, clean_at=utc("2026-11-04T17:31:22")), SARAJEVO)

    def test_healthy_feed_with_a_failed_panel_is_not_reported_as_all_good(self):
        counts = "47 novih oglasa · 0 grešaka"
        for panel, line in (
                ({"status": "failed", "stopped_reason": "OperationalError"}, "Tržišni panel nije uspio"),
                ({"status": "partial", "stopped_reason": "consecutive_failures", "observed": 4},
                 "Tržišni panel nije uspio"),
                ({"status": "running"}, "Tržišni panel nije završen")):
            text = self.panel_run(panel)
            self.assertEqual(f"⚠️ {line} · {counts}", text.split("\n")[1])
            self.assertNotIn("Sve radi", text)

    def test_budget_limited_feed_with_a_failed_panel_warns_too(self):
        text = self.panel_run(None)
        self.assertIn("✅ Sve radi", text)
        run = dict(evidence()["run"], status="partial", errors=0, report=json.dumps(
            {"stopped_reason": "discovery_budget_incomplete", "market_panel": {"status": "failed"}}))
        text = render_digest(evidence(run=run, clean_at=utc("2026-11-04T17:31:22")), SARAJEVO)
        self.assertNotIn("Sve radi", text)
        self.assertIn("⚠️ Tržišni panel nije uspio", text)

    def test_a_feed_warning_keeps_its_line_and_the_panel_gets_its_own(self):
        text = self.panel_run({"status": "failed"}, status="partial", errors=2)
        lines = text.split("\n")
        self.assertTrue(lines[1].startswith("⚠️ Djelimičan prolaz kolektora"))
        self.assertEqual("⚠️ Tržišni panel nije uspio", lines[2])

    def test_a_healthy_panel_with_skipped_ads_stays_green(self):
        text = self.panel_run({"status": "completed", "observed": 35, "skipped_listings": [{"listing_id": "1"}]})
        self.assertEqual("✅ Sve radi · 47 novih oglasa · 0 grešaka", text.split("\n")[1])
        self.assertNotIn("⚠️", text)

    def test_missing_standouts_are_omitted(self):
        text = render_digest(evidence(first_seen=[]), SARAJEVO)
        self.assertNotIn("🆕", text)
        self.assertEqual(2, text.count("📉"))
        self.assertEqual(5, len(text.split("\n")))

    def test_no_drop_gets_a_short_line(self):
        text = render_digest(evidence(notable_cuts=[], price_drops=0), SARAJEVO)
        self.assertIn("📉 Nema novih padova cijena (24h)", text.split("\n"))
        self.assertEqual(1, text.count("📉"))

    def test_names_are_escaped_and_the_message_stays_short(self):
        cut = {"listing_id": "9<9", "make": "A&B <script>", "model": "M\"x", "year": 2020,
               "asking_price": 1000, "previous_price": 2000, "observed_at": utc("2026-11-04T09:00:00")}
        text = render_digest(evidence(notable_cuts=[cut] * 400, price_drops=400), SARAJEVO,
                             "https://cars.example")
        self.assertLessEqual(len(text), 2500)
        self.assertNotIn("<script>", text)
        self.assertIn("A&amp;B &lt;script&gt; M&quot;x 2020", text)
        self.assertIn('href="https://olx.ba/artikal/9%3C9"', text)

    def test_empty_digest_states_that_nothing_was_observed(self):
        text = render_digest({
            "generated_at": utc("2026-11-05T08:45:00"),
            "run": None,
            "clean_at": None,
            "latest_snapshot": None,
            "price_sample": 0,
            "price_drops": 0,
            "price_increases": 0,
            "notable_cuts": [],
            "first_seen": [],
        }, SARAJEVO)
        self.assertIn("⚠️ Nema završenog prolaza kolektora", text)
        self.assertIn("Nema novih padova cijena", text)
        self.assertNotIn("sold", text.lower())

    def test_queries_do_not_infer_sales_or_publish_dates(self):
        blob = "\n".join((RUN_SQL, CLEAN_SQL, CUTS_SQL, SEEN_SQL)).lower()
        self.assertIn("first_seen_at", blob)
        self.assertIn("asking_price<t.previous_price", blob.replace(" ", ""))
        for banned in ("sold", "published_date", "posted_date"):
            self.assertNotIn(banned, blob)

    def test_standout_query_orders_newest_first(self):
        sql = " ".join(SEEN_SQL.split())
        self.assertIn("ORDER BY r.first_seen_at DESC,discount_pct DESC", sql)
        self.assertIn("r.price<=0.85*k.med_price", sql)

    def test_new_cars_are_excluded_from_standouts_and_the_median_pool(self):
        sql = " ".join(SEEN_SQL.split())
        rule = "AND NOT (c.year >= 2025 AND c.mileage < 1000)"
        self.assertIn(rule, sql)
        # The rule lives in the `recent` CTE, which feeds both the candidates and the cohort median,
        # so a 2026 / 0 km car is neither a standout nor pulls the median down.
        self.assertLess(sql.index("WITH recent AS"), sql.index(rule))
        self.assertLess(sql.index(rule), sql.index("), cohort AS"))
        self.assertIn("FROM recent WHERE label<>''", sql)
        self.assertIn("FROM car_listings c", sql.split("), cohort AS")[0])

    def test_new_car_rule_keeps_used_and_high_mileage_cars_and_ignores_null_mileage(self):
        sql = " ".join(SEEN_SQL.split())
        # Only 2025+ AND < 1000 km is dropped: a 2024 car or a 2025+ car with real mileage stays.
        self.assertIn("c.year >= 2025 AND c.mileage < 1000", sql)
        self.assertNotIn("c.year >= 2024", sql)
        self.assertNotIn("c.mileage <= 1000", sql)
        # NULL mileage is not treated as new: NOT (.. AND NULL) must not be what filters it, the
        # explicit NOT NULL clause is the (pre-existing) gate and runs before the new-car rule.
        self.assertLess(sql.index("c.mileage IS NOT NULL"), sql.index("NOT (c.year >= 2025"))
        self.assertNotIn("coalesce(c.mileage", sql.lower())

    def load(self, run, rows=()):
        calls = []

        class Conn:
            def execute(self, statement, params=None):
                sql = str(statement)
                calls.append((sql, params))

                class Rows(list):
                    def first(self):
                        return run if "website_collection_runs" in sql else None

                found = list(rows) if "t.previous_price" in sql else []
                return Mock(scalar=Mock(return_value=None), mappings=Mock(return_value=Rows(found)))

        class Engine:
            def begin(self):
                outer = Mock()
                outer.__enter__ = Mock(return_value=Conn())
                outer.__exit__ = Mock(return_value=False)
                return outer

        return load_digest_evidence(Engine(), utc("2026-11-05T08:45:00")), calls

    def test_load_evidence_looks_back_exactly_24_hours(self):
        started, finished = utc("2026-11-05T07:10:00"), utc("2026-11-05T07:55:00")
        _result, calls = self.load({"started_at": started, "finished_at": finished, "status": "ok"})
        cuts = [params for sql, params in calls if "t.previous_price" in sql]
        self.assertEqual(datetime(2026, 11, 4, 8, 45), cuts[0]["cutoff"])
        self.assertEqual(datetime(2026, 11, 5, 8, 45), cuts[0]["as_of"])
        seen = [params for sql, params in calls if "discount_pct" in sql]
        self.assertEqual([{"started": started, "finished": finished}], seen)
        self.assertTrue(any("statement_timeout" in sql for sql, _ in calls))

    def test_standouts_are_not_repeated_from_an_older_run(self):
        for run in (None, {"started_at": utc("2026-11-04T07:10:00"),
                           "finished_at": utc("2026-11-04T07:55:00"), "status": "ok"}):
            result, calls = self.load(run)
            self.assertFalse(any("discount_pct" in sql for sql, _ in calls))
            self.assertEqual([], result["first_seen"])

    def test_a_car_that_dropped_twice_takes_one_place(self):
        rows = [{"listing_id": listing_id} for listing_id in ("1", "1", "2", "3", "4")]
        result, _calls = self.load(None, rows)
        self.assertEqual(["1", "2", "3"], [item["listing_id"] for item in result["notable_cuts"]])


@unittest.skipUnless(os.getenv("DEALER_TEST_DATABASE_URL"), "disposable PostgreSQL URL not supplied")
class DigestWindowSqlTests(unittest.TestCase):
    """The 24-hour window against real PostgreSQL, in a throwaway schema."""

    SCHEMA = "digest_window_test"

    def setUp(self):
        url = os.environ["DEALER_TEST_DATABASE_URL"]
        admin = create_engine(url)
        with admin.begin() as c:
            c.execute(text(f"DROP SCHEMA IF EXISTS {self.SCHEMA} CASCADE"))
            c.execute(text(f"CREATE SCHEMA {self.SCHEMA}"))
        # A non-UTC session must not move the window: stored times are naive UTC.
        self.engine = create_engine(url, connect_args={
            "options": f"-c search_path={self.SCHEMA} -c timezone=Europe/Sarajevo"})

        def drop():
            self.engine.dispose()
            with admin.begin() as c:
                c.execute(text(f"DROP SCHEMA {self.SCHEMA} CASCADE"))
            admin.dispose()

        self.addCleanup(drop)
        with self.engine.begin() as c:
            for ddl in (
                    "CREATE TABLE website_collection_runs(id serial, status text, started_at timestamptz,"
                    " finished_at timestamptz, search_attempted int, detail_attempted int,"
                    " details_completed int, observations int, new_listings int, errors int, report text)",
                    "CREATE TABLE scraping_logs(status text, errors_count int, end_time timestamp)",
                    "CREATE TABLE car_listings(listing_id text, make text, model text, year int, price numeric,"
                    " mileage int, first_seen_at timestamp, last_verified_at timestamp, source text,"
                    " collection_method text, price_status text)",
                    "CREATE TABLE dealer_vehicle_labels(listing_id text, make text, model text)",
                    "CREATE TABLE listing_snapshots(id serial, listing_id text, observed_at timestamp,"
                    " asking_price numeric, price_status text)"):
                c.execute(text(ddl))

    def drop(self, listing_id, old, new, hours_ago, now):
        with self.engine.begin() as c:
            c.execute(text("INSERT INTO car_listings(listing_id,make,model,year) VALUES (:i,'Volkswagen','Golf',2016)"),
                      {"i": listing_id})
            for price, age in ((old, hours_ago + 48), (new, hours_ago)):
                c.execute(text("INSERT INTO listing_snapshots(listing_id,observed_at,asking_price,price_status)"
                               " VALUES (:i,:at,:price,'priced')"),
                          {"i": listing_id, "price": price,
                           "at": (now - timedelta(hours=age)).replace(tzinfo=None)})

    def test_drops_older_than_24_hours_are_excluded_and_three_largest_shown(self):
        now = utc("2026-11-05T08:45:00")
        self.drop("yesterday", 40000, 20000, 24.5, now)  # the biggest, but yesterday's news
        for listing_id, cut, age in (("a", 100, 1), ("b", 900, 2), ("c", 500, 23.5), ("d", 700, 3)):
            self.drop(listing_id, 10000, 10000 - cut, age, now)
        result = load_digest_evidence(self.engine, now)
        self.assertEqual(["b", "d", "c"], [item["listing_id"] for item in result["notable_cuts"]])
        self.assertEqual(4, result["price_drops"])
        self.assertNotIn("yesterday", render_digest(result, SARAJEVO))
        tomorrow = load_digest_evidence(self.engine, now + timedelta(hours=24))
        self.assertEqual([], tomorrow["notable_cuts"])
        self.assertIn("Nema novih padova cijena (24h)", render_digest(tomorrow, SARAJEVO))


class DigestDeliveryTests(unittest.TestCase):
    def test_sarajevo_window_follows_winter_and_summer(self):
        self.assertTrue(in_send_window(utc("2026-11-05T08:45:00"), SARAJEVO))
        self.assertFalse(in_send_window(utc("2026-11-05T07:45:00"), SARAJEVO))
        self.assertTrue(in_send_window(utc("2026-07-05T07:45:00"), SARAJEVO))
        self.assertFalse(in_send_window(utc("2026-07-05T08:45:00"), SARAJEVO))

    def test_duplicate_send_is_skipped_and_failed_send_releases_the_day(self):
        ledger = MemoryLedger()
        now = utc("2026-11-05T08:45:00")
        first = plan_delivery(
            mode="send", now=now, tz=SARAJEVO, send_enabled=True,
            confirmed=False, ledger=ledger)
        second = plan_delivery(
            mode="send", now=now, tz=SARAJEVO, send_enabled=True,
            confirmed=False, ledger=ledger)
        self.assertEqual("scheduled", first["reason"])
        self.assertEqual("duplicate_send", second["reason"])
        ledger.release(first["day"])
        retry = plan_delivery(
            mode="test-send", now=now, tz=SARAJEVO, send_enabled=False,
            confirmed=True, ledger=ledger)
        self.assertEqual("test_send", retry["reason"])

    def test_file_ledger_rejects_a_second_claim_for_the_same_day(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = FileLedger(os.path.join(directory, "digest.json"))
            self.assertTrue(ledger.claim("2026-11-05"))
            self.assertFalse(ledger.claim("2026-11-05"))
            ledger.release("2026-11-05")
            self.assertTrue(ledger.claim("2026-11-05"))

    def test_disabled_and_unconfirmed_gates_do_not_claim_the_day(self):
        ledger = MemoryLedger()
        now = utc("2026-11-05T08:45:00")
        disabled = plan_delivery(
            mode="send", now=now, tz=SARAJEVO, send_enabled=False,
            confirmed=False, ledger=ledger)
        unconfirmed = plan_delivery(
            mode="test-send", now=now, tz=SARAJEVO, send_enabled=True,
            confirmed=False, ledger=ledger)
        outside = plan_delivery(
            mode="send", now=utc("2026-11-05T07:45:00"), tz=SARAJEVO,
            send_enabled=True, confirmed=False, ledger=ledger)
        self.assertEqual("send_disabled", disabled["reason"])
        self.assertEqual("test_send_unconfirmed", unconfirmed["reason"])
        self.assertEqual("outside_window", outside["reason"])
        claimed = plan_delivery(
            mode="send", now=now, tz=SARAJEVO, send_enabled=True,
            confirmed=False, ledger=ledger)
        self.assertEqual("scheduled", claimed["reason"])

    def test_handler_dry_render_and_one_test_send(self):
        ledger = MemoryLedger()
        calls = []

        def call(_config, method, payload):
            calls.append((method, payload))
            return {"message_id": 4}

        with patch("telegram_digest.load_digest_evidence", return_value=evidence()):
            dry_status, dry = handle_digest(
                Mock(), headers={"authorization": f"Bearer {SECRET}"}, mode="dry",
                environ=ENV, now=utc("2026-11-05T08:45:00"), ledger=ledger, call=call)
            self.assertEqual([], calls)
            test_status, sent = handle_digest(
                Mock(), headers={
                    "authorization": f"Bearer {SECRET}",
                    "x-digest-confirm": "SEND_TEST",
                }, mode="test-send", environ=ENV,
                now=utc("2026-11-05T06:00:00"), ledger=ledger, call=call)
            again_status, again = handle_digest(
                Mock(), headers={
                    "authorization": f"Bearer {SECRET}",
                    "x-digest-confirm": "SEND_TEST",
                }, mode="test-send", environ=ENV,
                now=utc("2026-11-05T12:00:00"), ledger=ledger, call=call)
        self.assertEqual(200, dry_status)
        self.assertEqual("dry_render", dry["reason"])
        self.assertIn("Djelimičan prolaz", dry["text"])
        self.assertIn('href="https://cars.example/brzo"', calls[0][1]["text"])
        self.assertIn("https://cars.example/provjeri?marka=Volkswagen", calls[0][1]["text"])
        self.assertTrue(dry["stale"])
        self.assertTrue(dry["partial"])
        self.assertEqual(200, test_status)
        self.assertEqual("test_send", sent["reason"])
        self.assertEqual(200, again_status)
        self.assertEqual("duplicate_send", again["reason"])
        self.assertEqual(1, len(calls))
        self.assertEqual("sendMessage", calls[0][0])
        self.assertEqual(-5332163835, calls[0][1]["chat_id"])
        self.assertNotIn(TOKEN, json.dumps(calls[0][1]))
        payload = calls[0][1]
        self.assertEqual("HTML", payload["parse_mode"])
        self.assertTrue(payload["disable_web_page_preview"])
        self.assertEqual({"is_disabled": True}, payload["link_preview_options"])
        self.assertNotIn("reply_markup", payload)

    def test_failed_send_can_be_retried(self):
        ledger = MemoryLedger()

        def explode(_config, _method, _payload):
            raise TelegramAPIError("Telegram sendMessage request failed")

        with patch("telegram_digest.load_digest_evidence", return_value=evidence()):
            status, body = handle_digest(
                Mock(), headers={
                    "authorization": f"Bearer {SECRET}",
                    "x-digest-confirm": "SEND_TEST",
                }, mode="test-send", environ=ENV, now=utc("2026-11-05T08:45:00"),
                ledger=ledger, call=explode)
        self.assertEqual(502, status)
        self.assertEqual("telegram_send_failed", body["reason"])
        self.assertNotIn(TOKEN, json.dumps(body))
        retry = plan_delivery(
            mode="test-send", now=utc("2026-11-05T08:45:00"), tz=SARAJEVO,
            send_enabled=True, confirmed=True, ledger=ledger)
        self.assertEqual("test_send", retry["reason"])


class DigestAuthTests(unittest.TestCase):
    def test_cron_auth_fails_closed(self):
        self.assertFalse(cron_authorized({}, {}))
        self.assertFalse(cron_authorized(
            {"authorization": "Bearer short"}, {"CRON_SECRET": "short"}))
        self.assertFalse(cron_authorized(
            {"authorization": "Bearer wrong-secret-value"},
            {"CRON_SECRET": SECRET}))
        self.assertTrue(cron_authorized(
            {"authorization": f"Bearer {SECRET}"}, {"CRON_SECRET": SECRET}))
        self.assertTrue(cron_authorized(
            {"x-digest-secret": SECRET}, {"TELEGRAM_CRON_SECRET": SECRET}))

    def test_configuration_errors_do_not_echo_the_token(self):
        with self.assertRaises(TelegramConfigurationError) as missing:
            DigestConfig.from_env({})
        self.assertIn("TELEGRAM_BOT_TOKEN", str(missing.exception))
        with self.assertRaises(TelegramConfigurationError) as bad:
            DigestConfig.from_env({
                "TELEGRAM_BOT_TOKEN": "super-secret-token",
                "TELEGRAM_CHAT_ID": "nope",
            })
        self.assertNotIn("super-secret-token", str(bad.exception))
        with self.assertRaisesRegex(TelegramConfigurationError, "HTTPS"):
            DigestConfig.from_env({**ENV, "TELEGRAM_MARKET_URL": "http://example.test"})

    def test_route_requires_cron_auth_and_can_dry_render(self):
        headers = {"authorization": f"Bearer {SECRET}"}
        with patch.dict(os.environ, {**ENV, "TELEGRAM_CRON_SECRET": ""}, clear=False), \
             patch.object(dealer_api, "HOSTED", True), \
             patch.dict(os.environ, {"VERCEL_ENV": "production"}), \
             patch("telegram_digest.load_digest_evidence", return_value=evidence()):
            with TestClient(dealer_api.app) as client:
                denied = client.get(dealer_api.TELEGRAM_DIGEST_PATH)
                rendered = client.get(dealer_api.TELEGRAM_DIGEST_PATH, headers=headers)
        self.assertEqual(401, denied.status_code)
        self.assertNotIn("zapažanja", denied.text)
        self.assertEqual(200, rendered.status_code)
        body = rendered.json()
        self.assertEqual("dry_render", body["reason"])
        self.assertIn("Garaža", body["text"])
        self.assertNotIn(TOKEN, rendered.text)


if __name__ == "__main__":
    unittest.main()
