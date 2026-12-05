"""Bot reply polish (29 Nov 2026): one "not a sale" explanation, no "Ćao!" on follow-up turns, "za te parametre"
keeps the earlier filters, and one time window for the most-listed numbers."""
import unittest
from unittest.mock import Mock

import telegram_bot
import telegram_i18n
import telegram_llm
from telegram_intent import Filters, Intent, parse_question, refers_to_same_params
from telegram_llm import LLMConfig

CFG = LLMConfig("AIza-test-only-key-0123456789", "gemini-3.5-flash-lite")
FACTS = "⏱ Najbrže nestaju iz naše pretrage · do 20.000 KM · od 2016\n1. Škoda Octavia: 12 oglasa"


def plan_reply(plan):
    import json
    response = Mock(status_code=200)
    response.json.return_value = {"candidates": [{"content": {"parts": [{"text": json.dumps(plan)}]}}]}
    return response


def phrase(reply_text, message, history=None, mode="liquidity"):
    post = Mock(return_value=plan_reply({"reply": reply_text, "show_details": True}))
    return telegram_llm.phrase(message, FACTS, CFG, post=post, history=history, mode=mode)


FIRST = parse_question("Koja auta se najbolje prodaju do 20k KM a da nisu starija od 10 godina")
FOLLOW_UP = "Koji oglasi najbrže nestaju za te parametre"


class DisappearanceParsingTests(unittest.TestCase):
    def test_fastest_disappearing_is_a_resale_question(self):
        for text in ("Koji oglasi najbrže nestaju", "koji auti brzo nestaju do 15000 KM", "najbrže nestaju oglasi",
                     "which listings disappear fastest"):
            self.assertEqual("liquidity", parse_question(text).kind, text)

    def test_za_te_parametre_keeps_budget_and_year_of_the_last_answer(self):
        intent = parse_question(FOLLOW_UP, FIRST)
        self.assertEqual("liquidity", intent.kind)
        self.assertEqual(20000, intent.filters.budget)
        self.assertEqual(FIRST.filters.year_min, intent.filters.year_min)
        self.assertIsNotNone(intent.filters.year_min)

    def test_the_stated_bound_wins_over_the_carried_one(self):
        intent = parse_question("koji najbrže nestaju za te parametre do 15000 KM", FIRST)
        self.assertEqual(15000, intent.filters.budget)
        self.assertEqual(FIRST.filters.year_min, intent.filters.year_min)

    def test_same_parameters_wording(self):
        for text in ("za te parametre", "s istim filterima", "za ove parametre", "with the same filters"):
            self.assertTrue(refers_to_same_params(text), text)
        self.assertFalse(refers_to_same_params("koji najbrže nestaju"))

    def test_model_reading_gets_the_earlier_filters_too(self):
        # Gemini copied only the budget: the year of the last answer must not be lost
        guessed = Intent("liquidity", Filters(budget=20000))
        carried = telegram_bot._carry_params(guessed, FOLLOW_UP, FIRST)
        self.assertEqual(FIRST.filters.year_min, carried.filters.year_min)
        self.assertEqual(guessed, telegram_bot._carry_params(guessed, "koji najbrže nestaju", FIRST))

    def test_liquidity_title_shows_the_carried_filters(self):
        title = telegram_bot._liquidity_title(parse_question(FOLLOW_UP, FIRST).filters, "bs")
        self.assertIn("do 20.000 KM", title)
        self.assertIn(f"od {FIRST.filters.year_min}", title)


class TimeWindowTests(unittest.TestCase):
    def test_the_most_listed_fallback_uses_the_same_90_days_as_the_suggestion(self):
        self.assertEqual(90, telegram_bot.LIQUIDITY_PROXY_DAYS)
        self.assertIn("90 days", telegram_bot._RECENT_WHERE)
        self.assertIn("90", telegram_i18n.t("bs", "suggest_models_h"))
        self.assertIn("90", telegram_i18n.t("bs", "liquidity_proxy", days=telegram_bot.LIQUIDITY_PROXY_DAYS))
        self.assertNotIn("14", telegram_i18n.t("bs", "liquidity_proxy", days=telegram_bot.LIQUIDITY_PROXY_DAYS))


class SingleCaveatTests(unittest.TestCase):
    def test_structured_answer_explains_it_once(self):
        for lang in ("bs", "en"):
            churn = telegram_i18n.t(lang, "liquidity_churn", share=100, gone=26, seen=26)
            caveat = telegram_i18n.t(lang, "liquidity_caveat")
            self.assertNotIn("kolektor", churn.lower())
            self.assertNotIn("collector", churn.lower())
            self.assertTrue("prodaja" in caveat or "sale" in caveat)

    def test_intro_repeating_the_caveat_is_dropped(self):
        reply, _ = phrase("Evo šta pokazuju podaci za te filtere. Nestanak iz pretrage ne znači da je auto prodan.",
                          FOLLOW_UP, history=[{"role": "user", "text": "x"}])
        self.assertEqual("Evo šta pokazuju podaci za te filtere.", reply)

    def test_an_intro_that_only_repeats_it_is_rejected(self):
        self.assertIsNone(phrase("Nestanak iz pretrage nije prodaja.", FOLLOW_UP))

    def test_useful_resale_intro_without_a_caveat_is_kept(self):
        # drop_sale_sentences must not swallow a useful intro that does not repeat the caveat
        reply, _ = phrase("Golfovi ovdje nestaju iz pretrage brže od ostalih. Pogledaj listu ispod.",
                          FOLLOW_UP, history=[{"role": "user", "text": "x"}])
        self.assertEqual("Golfovi ovdje nestaju iz pretrage brže od ostalih. Pogledaj listu ispod.", reply)

    def test_other_modes_keep_their_sentences(self):
        reply, _ = phrase("Najviše je Octavia. Ovo nije prodaja.", "šta ima", mode="suggest")
        self.assertIn("nije prodaja", reply)

    def test_prompt_asks_not_to_repeat_it(self):
        self.assertIn("do NOT repeat", telegram_llm.LIQUIDITY_ADDENDUM)


class GreetingTests(unittest.TestCase):
    HISTORY = [{"role": "user", "text": "Koja auta do 20k KM"}, {"role": "assistant", "text": "Evo"}]

    def test_follow_up_turn_has_no_greeting(self):
        reply, _ = phrase("Ćao! Evo šta pokazuju podaci.", FOLLOW_UP, history=self.HISTORY)
        self.assertEqual("Evo šta pokazuju podaci.", reply)
        reply, _ = phrase("Zdravo, ćao! pogledaj ovo.", FOLLOW_UP, history=self.HISTORY)
        self.assertEqual("Pogledaj ovo.", reply)

    def test_first_turn_may_greet(self):
        reply, _ = phrase("Ćao! Evo šta pokazuju podaci.", "Koji oglasi najbrže nestaju", history=[])
        self.assertTrue(reply.startswith("Ćao!"))

    def test_user_greeting_is_answered(self):
        reply, _ = phrase("Ćao! Evo.", "Ćao, koji oglasi najbrže nestaju", history=self.HISTORY)
        self.assertTrue(reply.startswith("Ćao!"))

    def test_the_prompt_input_says_whether_it_is_the_first_turn(self):
        post = Mock(return_value=plan_reply({"reply": "Evo.", "show_details": True}))
        telegram_llm.phrase(FOLLOW_UP, FACTS, CFG, post=post, history=self.HISTORY, mode="liquidity")
        sent = str(post.call_args)
        self.assertIn('first_turn', sent)
        self.assertIn("false", sent.lower())


if __name__ == "__main__":
    unittest.main()
