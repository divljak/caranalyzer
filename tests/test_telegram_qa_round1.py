"""QA fix round 1 (29 Nov 2026 conversation simulation, 94 chats on main after #64 / #66).

R1 "a koji je od tih najpouzdaniji?" searched a car called "tih"; R2 "najviše oglašavaju" after a search kept the
model; R3 "asdfg do 5000 KM" quietly reused the previous search. Also: negated fuel / gearbox, a real price for
"dobre prilike", follow-ups that keep the model ("golf 20" -> "2015", group "a dizel?"), new general questions that
must not inherit it, and the suggest / deals query plan.

Parser and flow tests need nothing; database tests need a throwaway PostgreSQL (DEALER_TEST_DATABASE_URL).
"""

from datetime import datetime, timedelta, timezone
import os
import re
import unittest
from unittest.mock import Mock, patch

from sqlalchemy import create_engine, text

import telegram_bot
from telegram_bot import TelegramConfig, process_update
from telegram_intent import (Filters, Intent, continue_lookup, is_gibberish, looks_like_followup, opens_as_followup,
                             parse_question)

ENV = {
    "TELEGRAM_BOT_TOKEN": "test-only-token",
    "TELEGRAM_WEBHOOK_SECRET": "test_only_webhook_secret_123",
    "TELEGRAM_CHAT_ID": "-5332163835",
    "TELEGRAM_ALLOWED_USER_IDS": "123, 456",
    "TELEGRAM_BOT_USERNAME": "garazabot",
}
CONFIG = TelegramConfig.from_env(ENV)
MEMORIES = ("_SCOPES", "_BUDGETS", "_HISTORY", "_LANGS", "_ACTIVE", "_PENDING")


def setUpModule():
    patcher = patch.dict(os.environ, {}, clear=False)
    patcher.start()
    for name in ("GEMINI_API_KEY", "TELEGRAM_DEFAULT_LANGUAGE", "TELEGRAM_GROUP_WINDOW_SECONDS"):
        os.environ.pop(name, None)
    globals()["_env_patch"] = patcher


def tearDownModule():
    _env_patch.stop()


def clear_memories():
    for name in MEMORIES:
        store = getattr(telegram_bot, name, None)
        if store is not None:
            store.clear()


class Chat:
    """Messages through the real process_update; answer_intent is captured (no database)."""

    def __init__(self, kind="private", user=123):
        self.kind, self.user, self.uid, self.intents = kind, user, 0, []
        clear_memories()

    def say(self, body, user=None):
        self.uid += 1
        sender = user or self.user
        chat = {"id": sender, "type": "private"} if self.kind == "private" else {"id": -5332163835, "type": "group"}
        if self.kind == "group":
            body = "@garazabot " + body
        update = {"update_id": self.uid, "message": {"message_id": self.uid, "chat": chat, "from": {"id": sender},
                                                     "text": body}}

        def fake_answer(engine, intent, config, **kw):
            self.intents.append(intent)
            return "answer", None

        with patch("telegram_bot.answer_intent", side_effect=fake_answer), patch("telegram_log.record"):
            process_update(update, Mock(), CONFIG, call=Mock(return_value={"message_id": 1}), llm=None, phraser=None)
        return self.intents[-1]


# ---- R1: "od tih" ---------------------------------------------------------------------------------------

class PronounFollowUpTests(unittest.TestCase):
    def test_pronouns_are_never_a_model(self):
        for message in ("a koji je od tih najpouzdaniji?", "a koji je od tih najjeftiniji",
                        "hvala, a koji je od tih bolji", "koji od njih je najbolji", "which of these is best"):
            intent = parse_question(message)
            self.assertNotIn("tih", intent.filters.search, message)
            self.assertEqual("", intent.filters.search, message)

    def test_judgement_questions_get_an_honest_refusal_that_keeps_the_scope(self):
        context = parse_question("golf do 10000 KM")
        for message in ("a koji je od tih najpouzdaniji?", "hvala, a koji je od tih bolji"):
            intent = parse_question(message, context)
            self.assertEqual(("unsupported", "judge"), (intent.kind, intent.note), message)
            self.assertEqual(("golf", 10_000), (intent.filters.search, intent.filters.budget), message)
        fresh = parse_question("a koji je od tih najpouzdaniji?")
        self.assertEqual(("unsupported", "judge"), (fresh.kind, fresh.note))

    def test_cheapest_or_lowest_mileage_of_those_sorts_the_same_search(self):
        context = parse_question("golf do 10000 KM")
        cheapest = parse_question("a koji je od tih najjeftiniji", context)
        self.assertEqual(("find", "golf", 10_000, True), (cheapest.kind, cheapest.filters.search,
                                                           cheapest.filters.budget, cheapest.filters.cheapest))
        low = parse_question("koji od njih ima najmanje kilometara", context)
        self.assertEqual(("find", "golf", True), (low.kind, low.filters.search, low.filters.low_km))
        deals = parse_question("dobre prilike")
        self.assertEqual(("deals", ("cheapest",)), (parse_question("koja je od tih najjeftinija", deals).kind,
                                                    parse_question("koja je od tih najjeftinija", deals).labels))

    def test_a_named_model_is_still_searched(self):
        intent = parse_question("koji je od tih najjeftiniji golf")
        self.assertEqual(("find", "golf", True), (intent.kind, intent.filters.search, intent.filters.cheapest))

    def test_thanks_then_a_follow_up_is_a_follow_up(self):
        self.assertTrue(looks_like_followup("hvala, a koji je od tih bolji"))
        self.assertTrue(looks_like_followup("ok a dizel"))

    def test_the_chat_keeps_the_scope_after_the_refusal(self):
        chat = Chat()
        chat.say("imam 6000 KM, sta mogu kupiti")
        refusal = chat.say("a koji je od tih najpouzdaniji?")
        self.assertEqual(("unsupported", "judge"), (refusal.kind, refusal.note))
        diesel = chat.say("samo dizel")
        self.assertEqual(("find", "", 6_000, "diesel"), (diesel.kind, diesel.filters.search, diesel.filters.budget,
                                                         diesel.filters.fuel))

    def test_the_refusal_text_and_buttons(self):
        intent = parse_question("a koji je od tih bolji", parse_question("golf do 10000 KM"))
        reply, markup = telegram_bot.answer_intent(None, intent, CONFIG, lang="bs")
        self.assertIn("Ne mogu reći koji je pouzdaniji ili bolji", reply)
        self.assertNotIn("tih", reply)
        buttons = [button for row in markup.rows for button in row]
        self.assertEqual(2, len(buttons))
        sorted_cheapest = telegram_bot.parse_refine_callback(buttons[0][1])
        self.assertEqual(("golf", 10_000, True), (sorted_cheapest.search, sorted_cheapest.budget,
                                                  sorted_cheapest.cheapest))
        self.assertTrue(telegram_bot.parse_refine_callback(buttons[1][1]).low_km)
        english, _ = telegram_bot.answer_intent(None, intent, CONFIG, lang="en")
        self.assertIn("more reliable or better", english)


# ---- R2: most listed --------------------------------------------------------------------------------------

class MostListedTests(unittest.TestCase):
    def test_most_listed_after_a_search_never_keeps_the_model(self):
        context = parse_question("golf do 12000 KM")
        for message, budget in (("koja se auta najviše oglašavaju do 30k KM", 30_000),
                                ("koji su najčešći modeli do 15000 KM", 15_000),
                                ("which cars are listed the most under 20k", 20_000),
                                ("kojih auta ima najviše do 20000 KM", 20_000)):
            for ctx in (None, context):
                intent = parse_question(message, ctx)
                self.assertEqual(("suggest", "", budget), (intent.kind, intent.filters.search,
                                                          intent.filters.budget), (message, ctx))

    def test_in_a_chat(self):
        chat = Chat()
        chat.say("golf do 12000 KM")
        intent = chat.say("koja se auta najviše oglašavaju do 30k KM")
        self.assertEqual(("suggest", ""), (intent.kind, intent.filters.search))
        chat.say("koliko kosta passat b7 2012")
        intent = chat.say("which cars are listed the most under 20k")
        self.assertEqual(("suggest", "", 20_000), (intent.kind, intent.filters.search, intent.filters.budget))


# ---- R3: keyboard mash ------------------------------------------------------------------------------------

class GibberishTests(unittest.TestCase):
    def test_gibberish_detection(self):
        for word in ("asdfg", "qwertz", "qwerty", "sdfsdf", "asdasd", "xkcdq", "lkjhg"):
            self.assertTrue(is_gibberish(word), word)
        for word in ("limit", "golf", "glumac", "octavia", "tiguan", "polo", "auto", "x5", "4x4", "skoda", "dizel"):
            self.assertFalse(is_gibberish(word), word)

    def test_mash_with_a_budget_is_searched_so_the_answer_is_honest(self):
        for message in ("asdfg do 5000 KM", "qwertz do 5000 KM"):
            intent = parse_question(message)
            self.assertEqual(fold_word(message), intent.filters.search, message)
            self.assertFalse(looks_like_followup(message), message)

    def test_mash_after_a_search_never_reuses_it(self):
        chat = Chat()
        chat.say("golf glumac do 10000 KM")
        intent = chat.say("asdfg do 5000 KM")
        self.assertEqual(("asdfg", 5_000), (intent.filters.search, intent.filters.budget))
        chat.say("golf do 10000 KM")
        intent = chat.say("qwertz do 5000 KM")
        self.assertEqual(("qwertz", 5_000), (intent.filters.search, intent.filters.budget))

    def test_real_leftover_words_are_still_dropped(self):
        self.assertEqual(("", 10_000), (parse_question("limit 10k KM za auto").filters.search,
                                        parse_question("limit 10k KM za auto").filters.budget))
        self.assertEqual("", parse_question("4x4 do 15k KM").filters.search)
        self.assertEqual("", parse_question("ok hajde pokazi mi nesto zanimljivo tipa blabla xyzqw do 20000 KM")
                         .filters.search)
        self.assertEqual("golf", parse_question("golf do 15000 KM").filters.search)

    def test_a_make_outside_the_typo_catalogue_is_kept_in_a_sentence(self):
        # #63 dropped these as "unknown words", so the price check asked "Which model and year?" instead of saying
        # honestly that there are no comparable listings
        for message, search in (("koliko košta Lamborghini Urus 2020", "lamborghini urus"),
                                ("is this a good price: Lada Niva 2017 9000 KM", "lada niva")):
            intent = parse_question(message)
            self.assertEqual(("price_check", search), (intent.kind, intent.filters.search), message)


def fold_word(message):
    return message.split()[0]


# ---- 4. negation ------------------------------------------------------------------------------------------

class NegationTests(unittest.TestCase):
    def test_exclusions_with_and_without_a_model(self):
        for message, fuel, gearbox, search in (("golf bez automatika", "", "!automatic", "golf"),
                                               ("golf nije dizel", "!diesel", "", "golf"),
                                               ("ne želim automatik", "", "!automatic", ""),
                                               ("bez dizela", "!diesel", "", ""),
                                               ("golf 7 dizel, ne automatik", "diesel", "!automatic", "golf")):
            f = parse_question(message).filters
            self.assertEqual((fuel, gearbox, search), (f.fuel, f.transmission, f.search), message)

    def test_exclusion_follow_up_keeps_the_model(self):
        chat = Chat()
        chat.say("golf do 10000 KM")
        intent = chat.say("a bez dizela")
        self.assertEqual(("golf", "!diesel"), (intent.filters.search, intent.filters.fuel))


# ---- 6. follow-ups that keep the model --------------------------------------------------------------------

class FollowUpContextTests(unittest.TestCase):
    def test_short_number_answered_with_a_year_or_a_price(self):
        question = parse_question("golf 20")
        self.assertEqual(("clarify", "short_number"), (question.kind, question.note))
        year = continue_lookup(question, parse_question("2015", question))
        self.assertEqual(("find", "golf", 2015, 2015), (year.kind, year.filters.search, year.filters.year_min,
                                                         year.filters.year_max))
        price = continue_lookup(question, parse_question("20k KM", question))
        self.assertEqual(("golf", 20_000, None), (price.filters.search, price.filters.budget,
                                                  price.filters.mileage_max))

    def test_short_number_in_a_chat(self):
        chat = Chat()
        chat.say("golf 20")
        intent = chat.say("2015")
        self.assertEqual(("find", "golf", 2015, 2015), (intent.kind, intent.filters.search, intent.filters.year_min,
                                                         intent.filters.year_max))
        chat = Chat()
        chat.say("golf 20 dizel")
        intent = chat.say("20k KM")
        self.assertEqual(("golf", 20_000, "diesel"), (intent.filters.search, intent.filters.budget,
                                                      intent.filters.fuel))

    def test_compare_and_price_check_follow_ups(self):
        chat = Chat()
        chat.say("golf 6 ili passat b6")
        intent = chat.say("samo dizel")
        self.assertEqual(("compare", ("golf 6", "passat b6"), "diesel"), (intent.kind, intent.labels,
                                                                         intent.filters.fuel))
        chat = Chat()
        chat.say("koliko kosta golf 7 2016")
        intent = chat.say("a benzin?")
        self.assertEqual(("price_check", "golf", "petrol"), (intent.kind, intent.filters.search, intent.filters.fuel))

    def test_group_follow_up_of_the_same_person_keeps_the_model(self):
        chat = Chat("group")
        chat.say("golf do 10000 KM")
        intent = chat.say("a dizel?")
        self.assertEqual(("find", "golf", 10_000, "diesel"), (intent.kind, intent.filters.search,
                                                              intent.filters.budget, intent.filters.fuel))
        intent = chat.say("samo automatik")
        self.assertEqual(("golf", "automatic"), (intent.filters.search, intent.filters.transmission))

    def test_group_never_ties_another_person_or_a_bare_bound_to_it(self):
        chat = Chat("group")
        chat.say("golf do 10000 KM")
        other = chat.say("a dizel?", user=456)
        self.assertEqual(("clarify", "model"), (other.kind, other.note))
        bare = chat.say("od 2018")
        self.assertEqual(("", 2018), (bare.filters.search, bare.filters.year_min))

    def test_group_cue_needs_an_actual_refinement(self):
        self.assertTrue(opens_as_followup("a dizel?"))
        self.assertTrue(opens_as_followup("samo dizel"))
        self.assertFalse(opens_as_followup("od 2018"))
        self.assertFalse(opens_as_followup("golf dizel"))

    def test_a_new_general_question_does_not_inherit_the_model(self):
        for first in ("koliko košta pasat 2008 dizel", "astra 2008 dizel", "golf 7 dizel"):
            for message in ("daj mi nesto do 3 soma", "jeftin auto za grad do 5 hiljada",
                            "daj mi neki dobar auto za 4 soma", "sta ima do 10k", "auto do 1500 KM"):
                chat = Chat()
                chat.say(first)
                intent = chat.say(message)
                self.assertEqual(("find", "", ""), (intent.kind, intent.filters.search, intent.filters.fuel),
                                 (first, message))

    def test_relative_follow_ups_still_refine(self):
        chat = Chat()
        chat.say("golf do 10000 KM")
        intent = chat.say("a nešto jeftinije?")
        self.assertEqual("golf", intent.filters.search)
        self.assertLess(intent.filters.budget, 10_000)
        chat = Chat()
        chat.say("golf do 10000 KM")
        self.assertEqual("golf", chat.say("a dizel?").filters.search)
        for message in ("isti auto samo benzin", "taj auto ali dizel", "ima li nešto sa automatikom"):
            self.assertTrue(looks_like_followup(message), message)


# ---- 5 + 7. deals SQL ------------------------------------------------------------------------------------

class StandoutsSqlTests(unittest.TestCase):
    def capture(self, filters):
        connection = Mock()
        connection.execute.return_value.mappings.return_value = []
        telegram_bot._standouts(connection, filters)
        statement, params = connection.execute.call_args.args
        return " ".join(str(statement).split()), params

    def test_cohort_is_materialized_and_candidates_come_from_the_table(self):
        sql, params = self.capture(Filters(budget=20_000, fuel="diesel"))
        self.assertIn("WITH cohort AS MATERIALIZED", sql)
        self.assertNotIn("WITH recent AS", sql)
        self.assertNotIn("FROM recent", sql)
        self.assertIn(") r JOIN cohort k ON k.label = r.label AND k.year = r.year", sql)
        self.assertEqual("diesel", params["fuel"])

    def test_a_deal_has_a_real_price(self):
        sql, _ = self.capture(Filters())
        self.assertIn(f"c.price >= {telegram_bot.DEAL_MIN_PRICE}", sql)
        self.assertIn(f"r.price >= {telegram_bot.DEAL_MIN_PRICE_SHARE} * k.med_price", sql)
        self.assertEqual((1_500, 0.5), (telegram_bot.DEAL_MIN_PRICE, telegram_bot.DEAL_MIN_PRICE_SHARE))
        self.assertEqual(telegram_bot.COMPARE_MIN_PRICE_SHARE, telegram_bot.DEAL_MIN_PRICE_SHARE)
        self.assertIn(f"> {telegram_bot.NEW_CAR_MAX_KM}", sql)  # "1 km" on a used car is not a low mileage


# ---- database ---------------------------------------------------------------------------------------------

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
        clear_memories()

    def cleanup(self):
        with self.engine.begin() as c:
            c.execute(text("DELETE FROM car_listings WHERE listing_id LIKE '__qa_r1_%'"))

    def seed(self, rows):
        """rows: (id, make, model, year, price, mileage, fuel)"""
        with self.engine.begin() as c:
            for lid, make, model, year, price, mileage, fuel in rows:
                c.execute(text("""INSERT INTO car_listings(listing_id,make,model,year,price,price_status,mileage,
                    fuel_type,source,collection_method,last_verified_at,first_seen_at,is_active,
                    consecutive_missing_runs) VALUES (:id,:make,:model,:year,:price,'priced',:mileage,:fuel,
                    'olx.ba','olx_api',:last,:first,true,0)"""),
                    {"id": f"__qa_r1_{lid}", "make": make, "model": model, "year": year, "price": price,
                     "mileage": mileage, "fuel": fuel, "first": self.now - timedelta(days=10),
                     "last": self.now - timedelta(days=1)})

    def chat(self, message, uid):
        call = Mock(return_value={"message_id": 1})
        update = {"update_id": uid, "message": {"chat": {"id": 123, "type": "private"}, "from": {"id": 123},
                                                "text": message}}
        with patch("telegram_log.record"):
            process_update(update, self.engine, CONFIG, call=call, llm=None, phraser=None)
        sent = [c.args[2]["text"] for c in call.call_args_list if c.args[1] in {"sendMessage", "editMessageText"}]
        return telegram_bot.html_to_text(sent[-1], keep_links=True)

    def ids(self, reply):
        return set(re.findall(r"artikal/__qa_r1_(\w+)", reply))


class DealsDatabaseTests(DatabaseCase):
    def cohort(self):
        rows = [(f"t{i}", "Volkswagen", "Touran", 2016, 12_000 + 100 * i, 120_000 + 1000 * i, "diesel")
                for i in range(6)]
        rows += [("ph1", "Volkswagen", "Touran", 2016, 1, 90_000, "diesel"),
                 ("ph2", "Volkswagen", "Touran", 2016, 1_111, 80_000, "diesel"),
                 ("half", "Volkswagen", "Touran", 2016, 5_000, 80_000, "diesel"),  # under half the median
                 ("deal", "Volkswagen", "Touran", 2016, 9_000, 100_000, "diesel"),
                 ("onekm", "Volkswagen", "Touran", 2016, 9_500, 1, "diesel")]  # placeholder mileage
        # a cheap cohort: a 1.200 KM ad is 40% under its median, but still under the absolute floor
        rows += [(f"y{i}", "Zastava", "Yugo", 1990, 2_000, 200_000, "petrol") for i in range(5)]
        rows += [("ycheap", "Zastava", "Yugo", 1990, 1_200, 150_000, "petrol")]
        self.seed(rows)

    def test_deals_never_list_placeholders_or_under_half_the_median(self):
        self.cohort()
        reply = self.chat("dobre prilike", 1)
        self.assertEqual({"deal"}, self.ids(reply), reply)
        self.assertNotRegex(reply, r"\b(?:[6-9][0-9]|100)% (?:ispod|under)")
        self.assertRegex(reply, r"ispod 1\.500 KM ili ispod pola medijana|under 1\.500 KM or under half the median")

    def test_deals_with_a_fuel_filter_find_the_same_rows(self):
        self.cohort()
        self.assertEqual({"deal"}, self.ids(self.chat("dobre prilike dizel", 2)))
        self.assertEqual(set(), self.ids(self.chat("dobre prilike benzin", 3)))
        self.assertEqual({"deal"}, self.ids(self.chat("dobre prilike nije benzin", 4)))
        self.assertNotIn("artikal/__qa_r1_ph", self.chat("šta da kupim do 20000 KM dizel", 5))


class AnswerDatabaseTests(DatabaseCase):
    def test_mash_gets_the_honest_no_match_reply(self):
        self.seed([("g1", "Volkswagen", "Golf", 2015, 9_000, 150_000, "diesel")])
        self.chat("golf do 10000 KM", 10)
        reply = self.chat("asdfg do 5000 KM", 11)
        self.assertIn("„asdfg“ se ne poklapa ni s jednom markom", reply)
        self.assertEqual(set(), self.ids(reply))

    def test_short_number_answer_lists_only_that_model_and_year(self):
        self.seed([("g15", "Volkswagen", "Golf", 2015, 14_000, 150_000, "diesel"),
                   ("g16", "Volkswagen", "Golf", 2016, 15_000, 140_000, "diesel"),
                   ("p15", "Volkswagen", "Passat", 2015, 13_000, 150_000, "diesel")])
        self.chat("golf 20", 20)
        self.assertEqual({"g15"}, self.ids(self.chat("2015", 21)))


if __name__ == "__main__":
    unittest.main()
