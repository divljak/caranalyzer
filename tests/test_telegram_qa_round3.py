"""QA round 3 (28 Nov 2026 conversation simulation): the three priority fixes.

1. Negated fuel / gearbox ("bez automatika", "nije dizel", "osim dizela", "ne želim automatik") excludes the value.
2. "Dobre prilike" and the cheapest-first lists ignore placeholder prices (1 KM, 123 KM ...).
3. A refinement after a price check, model summary or compare ("a benzin?") keeps the model.

Parser tests need nothing; database tests need a throwaway PostgreSQL (DEALER_TEST_DATABASE_URL).
"""

from datetime import datetime, timedelta, timezone
import os
import re
import unittest
from unittest.mock import Mock, patch

from sqlalchemy import create_engine, text

import telegram_bot
from telegram_bot import TelegramConfig, process_update
from telegram_intent import Filters, Intent, continue_lookup, parse_question

ENV = {
    "TELEGRAM_BOT_TOKEN": "test-only-token",
    "TELEGRAM_WEBHOOK_SECRET": "test_only_webhook_secret_123",
    "TELEGRAM_CHAT_ID": "-5332163835",
    "TELEGRAM_ALLOWED_USER_IDS": "123, 456",
}
CONFIG = TelegramConfig.from_env(ENV)


def setUpModule():
    patcher = patch.dict(os.environ, {}, clear=False)
    patcher.start()
    for name in ("GEMINI_API_KEY", "TELEGRAM_DEFAULT_LANGUAGE", "TELEGRAM_GROUP_WINDOW_SECONDS"):
        os.environ.pop(name, None)
    globals()["_env_patch"] = patcher


def tearDownModule():
    _env_patch.stop()


def filters(message, context=None):
    return parse_question(message, context).filters


# ---- 1. negation ----------------------------------------------------------------------------------

class NegationParserTests(unittest.TestCase):
    def test_negated_gearbox(self):
        for message in ("golf bez automatika", "golf 7, ne želim automatik", "golf ne automatik",
                        "golf without automatic", "golf nije automatik"):
            f = filters(message)
            self.assertEqual("!automatic", f.transmission, message)
            self.assertEqual("", f.fuel, message)
            self.assertEqual("golf", f.search, message)

    def test_negated_fuel(self):
        for message in ("golf nije dizel", "golf ne dizel", "passat osim dizela", "golf not diesel",
                        "golf bez dizela", "golf ne želim dizel"):
            f = filters(message)
            self.assertEqual("!diesel", f.fuel, message)
            self.assertEqual("", f.transmission, message)
            self.assertIn(f.search, {"golf", "passat"}, message)

    def test_the_negator_is_not_left_in_the_model_search(self):
        self.assertEqual("passat", filters("passat osim dizela").search)
        self.assertEqual("golf", filters("golf bez automatika do 10000 KM").search)
        self.assertEqual(10_000, filters("golf bez automatika do 10000 KM").budget)

    def test_a_positive_value_is_unchanged(self):
        self.assertEqual("diesel", filters("golf dizel").fuel)
        self.assertEqual("automatic", filters("golf automatik").transmission)
        self.assertEqual("diesel", filters("dizel, ne benzin").fuel)  # the positive one wins

    def test_exclusions_are_independent_per_attribute(self):
        f = filters("golf dizel bez automatika")
        self.assertEqual(("diesel", "!automatic"), (f.fuel, f.transmission))

    def test_title_and_button_round_trip(self):
        original = Filters("golf", fuel="!diesel", transmission="!manual")
        for lang in ("bs", "en"):
            title = telegram_bot._filter_title(original, lang)
            context = telegram_bot.context_from_reply(title)
            self.assertEqual(("!diesel", "!manual"), (context.filters.fuel, context.filters.transmission), title)
        callback = telegram_bot.refine_callback(original)
        back = telegram_bot.parse_refine_callback(callback)
        self.assertEqual(("golf", "!diesel", "!manual"), (back.search, back.fuel, back.transmission))
        positive = telegram_bot.parse_refine_callback(telegram_bot.refine_callback(Filters("golf", fuel="diesel")))
        self.assertEqual("diesel", positive.fuel)

    def test_a_follow_up_exclusion_keeps_the_model(self):
        context = parse_question("golf do 10000 KM")
        f = filters("a bez dizela", context)
        self.assertEqual(("golf", 10_000, "!diesel"), (f.search, f.budget, f.fuel))


# ---- shared database fixture ------------------------------------------------------------------------

class DatabaseCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(os.environ["DEALER_TEST_DATABASE_URL"])

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def setUp(self):
        self.cleanup()
        self.addCleanup(self.cleanup)
        self.now = datetime.now(timezone.utc).replace(tzinfo=None)
        for store in (telegram_bot._SCOPES, telegram_bot._BUDGETS, telegram_bot._HISTORY, telegram_bot._LANGS,
                      telegram_bot._ACTIVE):
            store.clear()

    def cleanup(self):
        with self.engine.begin() as c:
            c.execute(text("DELETE FROM car_listings WHERE listing_id LIKE '__qa_r3_%'"))

    def seed(self, rows):
        """rows: (id, make, model, year, price, mileage, fuel, transmission)"""
        with self.engine.begin() as c:
            for lid, make, model, year, price, mileage, fuel, gearbox in rows:
                c.execute(text("""INSERT INTO car_listings(listing_id,make,model,year,price,price_status,mileage,
                    fuel_type,transmission,source,collection_method,last_verified_at,first_seen_at,is_active,
                    consecutive_missing_runs) VALUES (:id,:make,:model,:year,:price,'priced',:mileage,:fuel,:gearbox,
                    'olx.ba','olx_api',:last,:first,true,0)"""),
                    {"id": f"__qa_r3_{lid}", "make": make, "model": model, "year": year, "price": price,
                     "mileage": mileage, "fuel": fuel, "gearbox": gearbox,
                     "first": self.now - timedelta(days=10), "last": self.now - timedelta(days=1)})

    def chat(self, message, uid, lang_bs=True):
        call = Mock(return_value={"message_id": 1})
        update = {"update_id": uid, "message": {"chat": {"id": 123, "type": "private"}, "from": {"id": 123},
                                                "text": message}}
        with patch("telegram_log.record"):
            process_update(update, self.engine, CONFIG, call=call, llm=None, phraser=None)
        sent = [c.args[2]["text"] for c in call.call_args_list if c.args[1] in {"sendMessage", "editMessageText"}]
        return telegram_bot.html_to_text(sent[-1], keep_links=True)

    def ids(self, reply):
        return set(re.findall(r"artikal/__qa_r3_(\w+)", reply))


class NegationAnswerTests(DatabaseCase):
    def test_excluded_values_are_dropped_from_the_results(self):
        self.seed([("d1", "Volkswagen", "Golf", 2014, 9_000, 150_000, "diesel", "manual"),
                   ("d2", "Volkswagen", "Golf", 2015, 9_500, 140_000, "diesel", "automatic"),
                   ("p1", "Volkswagen", "Golf", 2014, 8_500, 160_000, "petrol", "manual"),
                   ("p2", "Volkswagen", "Golf", 2015, 9_800, 130_000, "petrol", "automatic"),
                   ("u1", "Volkswagen", "Golf", 2013, 8_000, 170_000, None, None)])
        no_diesel = self.ids(self.chat("golf nije dizel", 1))
        self.assertEqual({"p1", "p2", "u1"}, no_diesel)
        no_auto = self.ids(self.chat("golf bez automatika", 2))
        self.assertEqual({"d1", "p1", "u1"}, no_auto)
        no_auto_wish = self.ids(self.chat("golf ne želim automatik", 3))
        self.assertEqual({"d1", "p1", "u1"}, no_auto_wish)
        self.assertEqual({"p1", "p2", "u1"}, self.ids(self.chat("golf osim dizela", 4)))
        both = self.ids(self.chat("golf nije dizel bez automatika", 5))
        self.assertEqual({"p1", "u1"}, both)

    def test_the_title_says_what_was_excluded_and_a_button_keeps_it(self):
        self.seed([(f"p{i}", "Volkswagen", "Golf", 2010 + i, 8_000 + i, 150_000, "petrol", "manual") for i in range(7)])
        reply = self.chat("golf nije dizel", 10)
        self.assertRegex(reply.split("\n")[0], r"^(Viđeni oglasi|Observed listings) · golf · (ne dizel|not diesel)$")
        more = self.chat("pokaži još", 11)
        self.assertEqual(2, len(self.ids(more)))
        self.assertRegex(more.split("\n")[0], r"(ne dizel|not diesel)")

    def test_positive_filters_still_select_only_that_value(self):
        self.seed([("d1", "Volkswagen", "Golf", 2014, 9_000, 150_000, "diesel", "manual"),
                   ("p1", "Volkswagen", "Golf", 2014, 8_500, 160_000, "petrol", "manual")])
        self.assertEqual({"d1"}, self.ids(self.chat("golf dizel", 20)))


# ---- 2. price floor ---------------------------------------------------------------------------------

class PriceFloorTests(DatabaseCase):
    def cohort(self):
        rows = [(f"t{i}", "Volkswagen", "Touran", 2016, 12_000 + 100 * i, 120_000 + 1000 * i, "diesel", None)
                for i in range(5)]
        rows += [("ph1", "Volkswagen", "Touran", 2016, 1, 90_000, "diesel", None),
                 ("ph2", "Volkswagen", "Touran", 2016, 123, 80_000, "diesel", None),
                 ("deal", "Volkswagen", "Touran", 2016, 9_000, 100_000, "diesel", None)]
        self.seed(rows)

    def test_good_deals_never_lists_a_placeholder_price(self):
        self.cohort()
        reply = self.chat("dobre prilike", 30)
        self.assertEqual({"deal"}, self.ids(reply), reply)
        self.assertNotIn("100%", reply)

    def test_shortlist_standouts_ignore_placeholders_too(self):
        self.cohort()
        reply = self.chat("šta da kupim do 20000 KM", 31)
        self.assertNotIn("artikal/__qa_r3_ph", reply)

    def test_the_floor_holds_for_a_cohort_too_small_for_the_median_check(self):
        self.seed([("r1", "Zastava", "Yugo", 1989, 1, 239_000, "petrol", None),
                   ("r2", "Zastava", "Yugo", 1990, 1_500, 200_000, "petrol", None),
                   ("r3", "Zastava", "Yugo", 1991, 2_000, 190_000, "petrol", None)])
        reply = self.chat("yugo do 5000 KM", 32)
        order = re.findall(r"artikal/__qa_r3_(\w+)", reply)
        self.assertEqual(["r3", "r2", "r1"], order, reply)  # the 1 KM ad sinks below the real ones

    def test_the_cheapest_answer_skips_placeholders(self):
        self.cohort()
        self.assertEqual(1_500, telegram_bot.MIN_REAL_PRICE)
        reply = self.chat("najjeftiniji touran 2016", 33)
        first = re.findall(r"artikal/__qa_r3_(\w+)", reply)[0]
        self.assertNotIn(first, {"ph1", "ph2"}, reply)


class CheapestFloorConstantTests(unittest.TestCase):
    """No database needed: the floor is one constant, shared by the find ranking and the cheapest-real answer."""

    def test_the_floor_is_1500_and_matches_the_deals_floor(self):
        self.assertEqual(1_500, telegram_bot.MIN_REAL_PRICE)
        self.assertEqual(telegram_bot.DEAL_MIN_PRICE, telegram_bot.MIN_REAL_PRICE)

    def test_the_find_sql_uses_the_floor_constant(self):
        self.assertIn("m.price < 1500", telegram_bot._FIND_SQL)
        self.assertNotIn("m.price < 500", telegram_bot._FIND_SQL)


class CheapestFloorListTests(DatabaseCase):
    """Placeholder prices (500, 1.111 KM) must not lead a cheapest-first list; real ads from 1.500 KM do."""

    def order(self, reply):
        return re.findall(r"artikal/__qa_r3_(\w+)", reply)

    def seed_yugos(self):
        self.seed([("p500", "Zastava", "Yugo", 1989, 500, 239_000, "petrol", None),
                   ("p1111", "Zastava", "Yugo", 1990, 1_111, 200_000, "petrol", None),
                   ("r1499", "Zastava", "Yugo", 1991, 1_499, 190_000, "petrol", None),
                   ("r1500", "Zastava", "Yugo", 1991, 1_500, 195_000, "petrol", None),
                   ("r2000", "Zastava", "Yugo", 1992, 2_000, 185_000, "petrol", None)])

    def test_500_and_1111_do_not_lead_the_cheapest_first_list(self):
        self.seed_yugos()
        order = self.order(self.chat("najjeftiniji yugo", 40))
        self.assertEqual({"r1500", "r2000"}, set(order[:2]), order)
        self.assertNotIn(order[0], {"p500", "p1111", "r1499"}, order)

    def test_ads_at_and_above_the_floor_still_appear_in_price_order(self):
        self.seed_yugos()
        order = self.order(self.chat("najjeftiniji yugo", 41))
        self.assertEqual(["r1500", "r2000"], order[:2], order)

    def test_an_explicit_budget_under_the_floor_still_lists_cars(self):
        self.seed_yugos()
        reply = self.chat("yugo do 1000 KM", 42)
        self.assertEqual(["p500"], self.order(reply), reply)  # the ask is honoured, nothing breaks, nothing real hidden

    def test_a_budget_between_the_floor_and_a_placeholder_lists_the_real_ones_first(self):
        self.seed_yugos()
        order = self.order(self.chat("yugo do 1700 KM", 43))
        self.assertEqual("r1500", order[0], order)  # the real ad leads; the placeholders and 1.499 sink
        self.assertEqual({"p500", "p1111", "r1499", "r1500"}, set(order), order)

    def test_the_nearest_real_answer_is_never_under_the_floor(self):
        self.seed_yugos()
        reply = self.chat("yugo od 2020 do 1000 KM", 44)  # nothing matches: the nearest real ad is offered
        self.assertEqual(["r1500"], self.order(reply), reply)
        self.assertIn("1.500 KM", reply)


# ---- 3. follow-ups after a lookup -------------------------------------------------------------------

class LookupFollowUpParserTests(unittest.TestCase):
    def test_a_refinement_after_a_price_check_keeps_model_and_years(self):
        check = parse_question("koliko kosta golf 7 2016")
        self.assertEqual("price_check", check.kind)
        follow = continue_lookup(check, parse_question("a benzin?", check))
        self.assertEqual("price_check", follow.kind)
        self.assertEqual(("golf", "petrol"), (follow.filters.search, follow.filters.fuel))
        self.assertEqual((check.filters.year_min, check.filters.year_max),
                         (follow.filters.year_min, follow.filters.year_max))
        self.assertEqual(check.year, follow.year)

    def test_a_price_bound_after_a_price_check_becomes_a_listing_search(self):
        check = parse_question("koliko kosta golf 7 2016")
        follow = continue_lookup(check, parse_question("a do 8000 KM", check))
        self.assertEqual("find", follow.kind)
        self.assertEqual(("golf", 8_000), (follow.filters.search, follow.filters.budget))

    def test_a_refinement_after_a_compare_compares_the_same_models(self):
        compare = parse_question("golf 6 ili passat b6")
        self.assertEqual("compare", compare.kind)
        follow = continue_lookup(compare, parse_question("samo dizel", compare))
        self.assertEqual(("compare", compare.labels, "diesel"), (follow.kind, follow.labels, follow.filters.fuel))
        follow = continue_lookup(compare, parse_question("a do 8000 KM", compare))
        self.assertEqual(("compare", compare.labels, 8_000), (follow.kind, follow.labels, follow.filters.budget))

    def test_a_new_model_or_unrelated_message_is_not_a_refinement(self):
        check = parse_question("koliko kosta golf 7 2016")
        for message in ("passat dizel", "a octavia do 8000 KM"):
            intent = parse_question(message, check)
            self.assertIs(intent, continue_lookup(check, intent), message)
        plain = parse_question("a benzin?")
        self.assertIs(plain, continue_lookup(None, plain))


class LookupFollowUpChatTests(DatabaseCase):
    def seed_cars(self):
        rows = []
        for i in range(12):
            rows.append((f"g{i}", "Volkswagen", "Golf", 2016, 14_000 + 100 * i, 100_000 + 1000 * i,
                         "diesel" if i % 2 else "petrol", None))
        rows += [(f"o{i}", "Skoda", "Octavia", 2016, 13_000 + 100 * i, 120_000, "petrol", None) for i in range(4)]
        rows += [(f"pa{i}", "Volkswagen", "Passat", 2016, 15_000 + 100 * i, 120_000, "petrol", None) for i in range(4)]
        self.seed(rows)

    def test_price_check_then_fuel_keeps_the_model(self):
        self.seed_cars()
        first = self.chat("koliko kosta golf 7 2016", 40)
        self.assertIn("golf", first.lower())
        reply = self.chat("a benzin?", 41)
        self.assertIn("golf", reply.lower(), reply)
        self.assertRegex(reply.lower(), "benzin|petrol")
        self.assertNotIn("octavia", reply.lower())
        self.assertNotIn("passat", reply.lower())

    def test_price_check_then_price_cap_lists_only_that_model(self):
        self.seed_cars()
        self.chat("koliko kosta golf 7 2016", 42)
        reply = self.chat("a do 14500 KM", 43)
        ids = self.ids(reply)
        self.assertTrue(ids and all(i.startswith("g") for i in ids), reply)

    def test_compare_then_fuel_keeps_both_models(self):
        self.seed_cars()
        first = self.chat("golf ili passat", 44)
        self.assertRegex(first, "Poređenje|Database comparison")
        reply = self.chat("a samo benzin?", 45)
        self.assertRegex(reply, "Poređenje|Database comparison")
        self.assertRegex(reply.lower(), "benzin|petrol")
        self.assertNotIn("Octavia", reply)


# ---- extra cheap fixes ------------------------------------------------------------------------------

class ExtraParserTests(unittest.TestCase):
    def test_euro_amounts_are_converted_at_the_fixed_peg(self):
        for message, search, km in (("golf do 10000 eura", "golf", 19_560), ("passat 8000€", "passat", 15_650),
                                    ("golf do 10 hiljada evra", "golf", 19_560), ("golf do 10k eur", "golf", 19_560)):
            intent = parse_question(message)
            self.assertEqual("find", intent.kind, message)
            self.assertEqual((search, km), (intent.filters.search, intent.filters.budget), message)
            self.assertTrue(any(label.startswith("eur:") for label in intent.labels), message)

    def test_a_plain_conversion_is_answered_and_other_currencies_still_clarify(self):
        intent = parse_question("koliko je 10000 eura u KM")
        self.assertEqual(("clarify", "convert"), (intent.kind, intent.note))
        text_value, _ = telegram_bot.answer_intent(None, intent, CONFIG, lang="bs")
        self.assertIn("10.000 EUR je oko 19.560 KM", text_value)
        self.assertEqual("currency", parse_question("golf do 10000 dolara").note)

    def test_the_answer_says_the_amount_was_converted(self):
        notes = telegram_bot.intent_notes(parse_question("golf do 10000 eura"), "en")
        self.assertEqual(1, len(notes))
        self.assertIn("10.000 EUR ≈ 19.560 KM", notes[0])

    def test_capital_km_after_a_mileage_word_is_money(self):
        f = filters("golf 7 malo prešao do 15000 KM")
        self.assertEqual((15_000, None), (f.budget, f.mileage_max))
        f = filters("golf prešao do 150000 km")
        self.assertEqual((None, 150_000), (f.budget, f.mileage_max))

    def test_most_listed_wording_is_the_shortlist_question(self):
        for message, budget in (("koja se auta najviše oglašavaju do 30k KM", 30_000),
                                ("koji su najčešći modeli do 15000 KM", 15_000),
                                ("koji modeli se najviše prodaju do 20000 KM", 20_000),
                                ("most listed cars up to 15000 KM", 15_000)):
            intent = parse_question(message)
            self.assertEqual(("suggest", budget), (intent.kind, intent.filters.budget), message)


class GroupFollowUpTests(DatabaseCase):
    def group(self, message, uid):
        call = Mock(return_value={"message_id": 1})
        update = {"update_id": uid, "message": {"chat": {"id": -5332163835, "type": "group"}, "from": {"id": 123},
                                                "text": "@garazabot " + message}}
        cfg = TelegramConfig.from_env({**ENV, "TELEGRAM_BOT_USERNAME": "garazabot"})
        with patch("telegram_log.record"):
            process_update(update, self.engine, cfg, call=call, llm=None, phraser=None)
        sent = [c.args[2]["text"] for c in call.call_args_list if c.args[1] in {"sendMessage", "editMessageText"}]
        return telegram_bot.html_to_text(sent[-1], keep_links=True) if sent else ""

    def test_a_bare_fuel_follow_up_in_a_group_asks_for_the_model(self):
        self.seed([("g1", "Volkswagen", "Golf", 2016, 14_000, 100_000, "diesel", None),
                   ("o1", "Skoda", "Octavia", 2016, 13_000, 100_000, "diesel", None)])
        reply = self.group("a dizel?", 60)
        self.assertRegex(reply, "Za koji model|For which model")
        self.assertEqual(set(), self.ids(reply))

    def test_a_model_search_in_a_group_is_unchanged(self):
        self.seed([("g1", "Volkswagen", "Golf", 2016, 14_000, 100_000, "diesel", None),
                   ("o1", "Skoda", "Octavia", 2016, 13_000, 100_000, "diesel", None)])
        self.assertEqual({"g1"}, self.ids(self.group("golf dizel", 61)))


if __name__ == "__main__":
    unittest.main()
