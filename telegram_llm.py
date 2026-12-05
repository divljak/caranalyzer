"""Optional Gemini layer: understands loose messages and phrases replies like a chat.

Gemini never decides what is true. It does two jobs:

1. ``interpret``: turn a chat message (plus recent turns and the previous answer's scope)
   into a small request that is validated here against fixed limits and then handled by the
   same read-only database queries as every other question. For small talk or a vague
   question it may also write a short reply, which is only accepted if it carries no facts
   (no numbers that were not already in the conversation, no links).
2. ``phrase``: rewrite the database's own answer as a few natural sentences. A reply is
   accepted only if every number in it already appears in the database answer, the user's
   message or the recent turns, and it contains no links; otherwise the caller sends the
   plain database answer instead.

Any failure returns ``None`` so the bot falls back to its normal replies. Only chat text and
the database answer text leave the server. The API key is sent in a header, never in a URL,
and no error text, message text or key is ever logged.
"""

from contextvars import ContextVar
from dataclasses import dataclass, replace
import json
import logging
import os
import re
import time

import requests

from telegram_intent import _search_tokens
from telegram_intent import (
    CORRECTABLE,
    PRICE_CHECK_YEARS,
    Filters,
    Intent,
    MAX_QUESTION,
    MILEAGE_RANGE,
    PRICE_RANGE,
    YEAR_RANGE,
    canonical_search,
    clean_search,
    fold,
    generation_hint,
    merge_filters,
    stated_filters,
)


LOG = logging.getLogger("telegram_llm")
# The outcome of the latest phrase() call in this context ("used", or why it fell back). Read by the
# interaction log; holds a short status only, never text.
PHRASE_STATUS = ContextVar("telegram_llm_phrase_status", default="")
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
DEFAULT_MODEL = "gemini-3.5-flash-lite"
TIMEOUT_SECONDS = 4.5  # read timeout for one call; the per-message budget below usually ends it sooner
CONNECT_TIMEOUT_SECONDS = 2
# Everything Gemini does for one message (interpret + phrase) must fit in this many seconds from when the
# message arrived; after that the plain database answer is sent. A 429 pauses Gemini for a while so a
# rate-limited key is not hit again for the phrasing call or the next few messages.
MESSAGE_BUDGET_SECONDS = 6.0
MIN_CALL_SECONDS = 0.8
RATE_LIMIT_BACKOFF_SECONDS = 30
_DEADLINE = ContextVar("telegram_llm_deadline", default=None)  # monotonic time, or None (no budget)
_FAILED = ContextVar("telegram_llm_failed", default="")  # why an earlier call for this message failed
_BACKOFF = {"until": 0.0}  # process-wide: no Gemini calls before this monotonic time (after HTTP 429)
MAX_REPLY_CHARS = 700
MAX_FACTS_CHARS = 3500
MAX_HISTORY_TURNS = 6
MAX_TURN_CHARS = 300
LANGUAGE_NAMES = {"bs": "Bosnian", "en": "English"}
INTENTS = ("status", "latest", "trends", "find", "model_stats", "price_check", "compare", "suggest", "liquidity",
           "follow",
           "following",
           "shortlist", "clarify", "chitchat", "unsupported")

PERSONA = """You are Garaža, a friendly, relaxed assistant in a private chat about used cars on \
OLX (Bosnia). Reply in the language named in the "language" field (Bosnian or English), warmly and briefly, \
like a person texting. You know NOTHING about cars, prices or listings yourself: the only facts you \
may use are the ones given to you from our database. Never state a price, count, year, mileage, \
date or any car fact (reliability, common faults, value, forecasts) that was not given to you, and \
never recommend a specific car from your own knowledge or call any car "the best" or "the smartest" \
choice: you may only point out what the database facts show.

The "chat" field says whether this is a "private" chat or a "group". Never mention tagging, mentioning \
or replying to you, and never explain how to reach you: the person is already talking to you, and the \
bot handles that itself."""

SYSTEM_PROMPT = PERSONA + """

Your job now: turn the user's latest message into ONE JSON request. You do not answer questions.

Choose intent:
- find: the user wants listings. Set search (make/model words only, e.g. "golf", "skoda octavia"; never \
question words like "normalna", "prosječno", "cheapest", "fair", and never fuel or gearbox words), \
and any of budget_km (max price in KM), price_min_km (min price in KM), year_min, year_max, mileage_max (km), mileage_min (km). \
A range sets both ends: "od 50 - 60k" or "između 50 i 60 hiljada" is price_min_km 50000 and budget_km \
60000; "godište 2022 - 2024" is year_min 2022 and year_max 2024. Never drop either end of a range. \
A lone four-digit year ("Golf 2015") is that year only: year_min and year_max both 2015; only "od / from / since 2015", "2015+" or "novije od 2015" is year_min alone, and "do 2018" is year_max alone. \
A bare two-digit number after a model ("golf 20") is ambiguous: never turn it into a year, a price or a mileage. \
"preko / iznad / više od / over / above 40k" is price_min_km 40000 with NO budget_km, but \
"preko / više od 200.000 km" or "300 hiljada kilometara" is mileage: mileage_min 200000 (or mileage_max for "do / manje od"). Set fuel (diesel, \
petrol, hybrid, electric, lpg) for "dizel", "benzin", "hibrid", "električni", "plin/LPG", and transmission \
(automatic, manual) for "automatik", "manuelni". A generation number after a model ("Golf 7") is not part \
of search: write "golf 7" and it is handled. Set family to true when they want \
a car for a family or a roomy car (estate, MPV, SUV, kids). Set include_old to true only when they ask \
to include older or possibly expired ads. Set low_km to true for "malo kilometara", "mala kilometraža" or "low mileage" (a preference, not a limit).
- model_stats: asks what a model typically costs, with no year or price. Set search.
- price_check: asks whether a price is good or fair, or what a model of a given year normally costs \
("je li ovo dobra cijena: Audi A4 2017 22.000 KM", "is this a good price", "koliko košta Superb 2019"). \
Set search, year_min (the car's model year), asking_price_km (the price they quote, if any), mileage_max \
(the car's mileage, if given), fuel and transmission. The quoted price is the price to judge, never a budget.
- compare: compares exactly two models. Set compare_a and compare_b, plus year_min / year_max if the user gave years and family for a family car.
- trends: asks how asking prices changed. Set days (1-90).
- status: asks whether data is fresh or the collector works.
- latest: asks what is new.
- suggest: the user gives a budget and asks what to buy, what is best, smartest or best selling, or \
for suggestions. Set budget_km (and price_min_km / year_min / year_max / mileage_max if given). Without a \
budget use clarify.
- liquidity: asks which cars sell fastest or are easiest to resell. Set search, budget_km, price_min_km, \
year_min, year_max, mileage_max only if given. "km" in lower case after a number is mileage; "KM" is a price.
- follow: the user wants to follow or track a model. Set search (make/model words).
- following: asks what they follow, or what is new on the models they follow.
- shortlist: asks to see the cars they saved or shortlisted.
- clarify: wants a recommendation or is too vague to search. Put ONE short friendly question in \
reply. Ask for the maximum budget in KM first. Only if the message or the previous scope already \
gives a budget, ask for a model, year or mileage instead.
- chitchat: greeting, thanks, small talk or a question about you. Put a short friendly reply in \
reply and, where natural, ask what car they are looking for.
- unsupported: anything else, including forecasts and non-car topics. Put a short, kind reply in \
reply saying you only know what the database shows, and offer what you can look up.
For clarify, chitchat and unsupported the reply must contain no numbers unless the user wrote them, \
and no links. Prices are in KM. recent_turns (if any) is the conversation so far. If a previous \
scope is given and the message only refines it (for example "cheaper", "newer", "what about \
passat", "show me"), set refines_previous to true and fill only what changed. If the message corrects \
the previous question ("mislim da sam stavio ...", "ne, nego ...", "rekao sam ..."), use the previous \
scope's intent, set refines_previous to true and fill the corrected values; when the previous scope is \
about price, "50.000km do 60.000km" there means a price in KM unless the user talks about mileage. \
Never reply that you cannot change their searches: a correction is simply run again. Leave unused \
fields empty or null. Output JSON only."""

PHRASE_PROMPT = PERSONA + """

Your job now: answer the user's latest message in 1-4 short sentences using ONLY the database \
answer in "facts". Quote numbers exactly as they appear in the facts; do not calculate new ones, \
round them, count or add any (say "a few" or "most" instead of counting). Do not include links, \
web addresses or domain names: call the site OLX. Keep it under 500 characters. If the facts say there are no matches, that the data \
is stale, partial or a thin sample, say so plainly. If the facts say a word or model was not recognised, \
or that a different model was assumed, say that in your first sentence as your own doing (never say OLX \
did not recognise something). You may say what the data shows, but do not \
recommend a car as best, predict prices, or add general car knowledge. If the facts list cars, \
mention only the most useful points (how many, the typical range, what stands out) and set \
show_details to true when the user asked to see, find or list cars (or "show me"), so the listings \
are attached; set it to false for a pure conversational question where the summary is enough, and \
then end by offering to show the listings. recent_turns (if any) is the conversation so far. \
"first_turn" is true only for the first message of the conversation: greet (hi, zdravo) only then, or if \
the user's message is itself a greeting. On every other turn start directly with the answer, never with \
a greeting such as "Ćao!". Output JSON only."""

SCHEMA = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": list(INTENTS)},
        "search": {"type": "string"},
        "family": {"type": "boolean"},
        "include_old": {"type": "boolean"},
        "low_km": {"type": "boolean"},
        "budget_km": {"type": "integer"},
        "price_min_km": {"type": "integer"},
        "year_min": {"type": "integer"},
        "year_max": {"type": "integer"},
        "mileage_max": {"type": "integer"},
        "mileage_min": {"type": "integer"},
        "fuel": {"type": "string", "enum": ["", "diesel", "petrol", "hybrid", "electric", "lpg"]},
        "transmission": {"type": "string", "enum": ["", "automatic", "manual"]},
        "asking_price_km": {"type": "integer"},
        "days": {"type": "integer"},
        "compare_a": {"type": "string"},
        "compare_b": {"type": "string"},
        "refines_previous": {"type": "boolean"},
        "reply": {"type": "string"},
        "clarifying_question": {"type": "string"},
    },
    "required": ["intent"],
}

SUGGEST_ADDENDUM = """

This answer is a data-based shortlist for the user's budget. You may point out what stands out \
in it: which models have the most listings and roughly what they cost, and any listings priced well \
below similar ones, always as "what the data shows" and never as a guarantee or the best choice. \
Say plainly that we cannot see what actually sells: most listed is not best selling. Remind them \
to check each ad. Set show_details to true."""

LIQUIDITY_ADDENDUM = """

This answer is about which cars are easiest to resell. The facts end with a list (models or listings): \
always set show_details to true so that list is attached, and never describe the answer as a dead end \
or say there is no data when the facts contain a list. The attached list already explains, once, that \
disappearing from our search is not a confirmed sale and why: do NOT repeat that explanation, do not \
mention sales, sold cars or how the collector works. Give one short sentence on what the list shows."""

DEALS_ADDENDUM = """

This answer lists listings priced well below the same model and year in our data. Describe them as \
"what the data shows", never as a guarantee: a low asking price can also mean a problem with the car. \
Remind them to check each ad. Set show_details to true."""

PHRASE_SCHEMA = {
    "type": "object",
    "properties": {
        "reply": {"type": "string"},
        "show_details": {"type": "boolean"},
    },
    "required": ["reply", "show_details"],
}


@dataclass(frozen=True)
class LLMConfig:
    api_key: str
    model: str = DEFAULT_MODEL

    @classmethod
    def from_env(cls, environ=None):
        values = os.environ if environ is None else environ
        key = (values.get("GEMINI_API_KEY") or "").strip()
        if not key:
            return None
        model = (values.get("TELEGRAM_LLM_MODEL") or "").strip() or DEFAULT_MODEL
        if not re.fullmatch(r"[a-z0-9][a-z0-9.\-]{2,63}", model):
            return None
        return cls(api_key=key, model=model)


def _bounded(value, bounds):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = int(value)
    return value if bounds[0] <= value <= bounds[1] else None


def _numbers(text):
    """Normalised digit groups in a text ('15.000' and '15,000' both become '15000')."""
    found = set()
    for raw in re.findall(r"\d[\d.,]*\d|\d", text or ""):
        digits = re.sub(r"\D", "", raw).lstrip("0") or "0"
        found.add(digits)
    return found


def _check_text(value, allowed_numbers, limit=MAX_REPLY_CHARS):
    """Return (accepted text or "", rejection reason or ""). The reason never contains the text.

    A bare mention of the site ("na olx.ba") is rewritten to "OLX" first: the model often names
    the site, and that alone used to throw away an otherwise grounded answer. Anything that is
    still a link, address, mention, markup, or a number not present in the facts is rejected.
    """
    if not isinstance(value, str):
        return "", "missing reply"
    value = re.sub(r"[ \t]+", " ", value).strip()
    value = re.sub(r"(?<![\w./])olx\.ba\b(?![/\w])", "OLX", value, flags=re.I)
    if not value:
        return "", "empty reply"
    if len(value) > limit:
        return "", "reply too long"
    if re.search(r"@|<|>|https?:|www\.|olx\.ba|\.com|\.ba\b|`|\w\.(?:ba|com|net|org|hr|rs)\b", value, re.I):
        return "", "link or markup in reply"
    if not _numbers(value) <= allowed_numbers:
        return "", "number not in the facts"
    if re.search(_CANNOT_CHANGE, fold(value)):
        return "", "refused to redo a search"
    if re.search(_BLAMES_OLX, fold(value)):
        return "", "blamed OLX for the bot's own reading"
    if re.search(_TAG_REMINDER, fold(value)):
        return "", "group tag reminder"
    return value, ""


# "u grupi moraš tagovati bota", "tag me or reply to my message": the reminder is not part of an answer.
_TAG_REMINDER = (r"\btag(?:uj|ov|ir|g)\w*|\btag me\b|\btagging\b|\b(?:mention|spomeni|oznaci)\w*\s+(?:me|mene|bota)\b|"
                 r"\b(?:reply|odgovori|odgovorite)\b[^.!?]{0,30}\b(?:my|moju|moj)\s+(?:message|poruk\w*)\b")


# "OLX didn't recognise that model": the bot read the message, not OLX.
_BLAMES_OLX = (r"\bolx\b[^.!?]{0,30}\b(?:didn'?t|did not|couldn'?t|could not|doesn'?t|does not|nije|ne)\s+"
               r"(?:\w+\s+)?(?:recogni\w*|understand\w*|find|know\w*|prepozna\w*|razum\w*|zna\w*)")


# "I can't change your searches": never true (a correction is re-run), so never sent.
_CANNOT_CHANGE = (r"\b(?:ne mogu|nemam moguc\w*|nisam u moguc\w*)\b[^.!?]{0,40}\b(?:mijenja\w*|promijen\w*|"
                  r"izmijen\w*|ispravi\w*)|\bcan'?t (?:change|edit|modify|fix|update)\b|\bcannot (?:change|edit|modify)\b|"
                  r"\b(?:unable|not able) to (?:change|edit|modify)\b")


def bounds_match(filters, message, previous=None):
    """True when ``filters`` (Gemini's reading) keeps every price and year bound the message states.

    The message is read by the free parser (with the same correction rules), so a range like
    "od 50 - 60k, 2022 - 2024" must come back as 50.000-60.000 KM and 2022-2024, not "up to 60.000".
    """
    stated = stated_filters(message, previous)
    for name in ("price_min", "budget", "year_min", "year_max", "mileage_min", "mileage_max"):
        want = getattr(stated, name)
        if want is not None and getattr(filters, name) != want:
            return False
    if stated.low_km and not filters.low_km:  # "malo kilometara" must stay a preference
        return False
    for name in ("fuel", "transmission"):  # "dizel" / "automatik" in the message must stay a filter
        want = getattr(stated, name)
        if want and getattr(filters, name) != want:
            return False
    return True


def reply_keeps_range(reply, filters):
    """A phrased reply must not narrow a range to one end ("do 60.000 KM" for 50.000–60.000 KM)."""
    found = _numbers(reply)
    for low, high in ((filters.price_min, filters.budget), (filters.year_min, filters.year_max)):
        if low and high and (str(low) in found) != (str(high) in found):
            return False
    return True


def _safe_text(value, allowed_numbers, limit=MAX_REPLY_CHARS):
    """A model-written sentence is accepted only if it carries no new facts or links."""
    return _check_text(value, allowed_numbers, limit)[0]


def _safe_question(value):
    value = re.sub(r"\s+", " ", value or "").strip()
    if not value or len(value) > 200 or re.search(r"[0-9@/\\<>]|https?:", value):
        return ""
    return value


def _history_numbers(history):
    found = set()
    for turn in history or []:
        found |= _numbers(turn.get("text", ""))
    return found


def intent_from_plan(plan, previous=None, message="", history=None):
    """Validate a model-produced plan and convert it to an Intent, or None."""
    if not isinstance(plan, dict):
        return None
    kind = plan.get("intent")
    if kind not in INTENTS:
        return None
    allowed = _numbers(message) | _history_numbers(history)
    reply = _safe_text(plan.get("reply"), allowed)
    if kind in {"status", "latest"}:
        return Intent(kind)
    if kind == "chitchat":
        return Intent("chitchat", reply=reply)
    if kind == "unsupported":
        return Intent("unsupported", reply=reply)
    if kind == "trends":
        days = _bounded(plan.get("days"), (1, 90)) or 7
        return Intent("trends", days=days)
    if kind == "clarify":
        return Intent("clarify", reply=reply, question=_safe_question(plan.get("clarifying_question")))
    if kind == "compare":
        first = clean_search(str(plan.get("compare_a") or ""))
        second = clean_search(str(plan.get("compare_b") or ""))
        if first and second and first.lower() != second.lower():
            years = _ordered(Filters(year_min=_bounded(plan.get("year_min"), YEAR_RANGE),
                                     year_max=_bounded(plan.get("year_max"), YEAR_RANGE),
                                     family=plan.get("family") is True))
            return Intent("compare", years, labels=(first, second))
        return Intent("clarify")
    tokens, generation = generation_hint(_search_tokens(str(plan.get("search") or "")))
    search = canonical_search(clean_search(" ".join(tokens)))
    family = plan.get("family") is True
    include_old = plan.get("include_old") is True
    fuel = plan.get("fuel") if plan.get("fuel") in FUELS else ""
    transmission = plan.get("transmission") if plan.get("transmission") in GEARBOXES else ""
    if kind == "model_stats":
        return Intent("model_stats", Filters(search)) if search else Intent("clarify")
    if kind == "price_check":
        return _price_check_plan(plan, search, generation, fuel, transmission)
    if kind == "follow":
        return Intent("follow", Filters(search)) if search else Intent("clarify", reply=reply)
    if kind == "following":
        return Intent("following")
    if kind == "shortlist":
        return Intent("shortlist")
    filters = _ordered(Filters(
        search=search,
        budget=_bounded(plan.get("budget_km"), PRICE_RANGE),
        year_min=_bounded(plan.get("year_min"), YEAR_RANGE),
        mileage_max=_bounded(plan.get("mileage_max"), MILEAGE_RANGE),
        mileage_min=_bounded(plan.get("mileage_min"), MILEAGE_RANGE),
        family=family,
        include_old=include_old,
        low_km=plan.get("low_km") is True,
        price_min=_bounded(plan.get("price_min_km"), PRICE_RANGE),
        year_max=_bounded(plan.get("year_max"), YEAR_RANGE),
        fuel=fuel,
        transmission=transmission,
    ))
    if generation and not (filters.year_min or filters.year_max):
        filters = replace(filters, year_min=generation[0], year_max=generation[1])
    if plan.get("refines_previous") is True and previous is not None and previous.kind in CORRECTABLE:
        filters = merge_filters(previous.filters, filters)
    if kind == "suggest":
        if filters.budget is None:
            return Intent("clarify", reply=reply)
        return Intent("suggest", replace(filters, search="", include_old=False))
    if kind == "liquidity":
        return Intent("liquidity", filters)
    if filters.is_empty():
        return Intent("clarify")
    return Intent("find", filters)


FUELS = ("diesel", "petrol", "hybrid", "electric", "lpg")
GEARBOXES = ("automatic", "manual")


def _price_check_plan(plan, search, generation, fuel, transmission):
    """A validated price_check Intent from a plan: the quoted price is judged, never used as a cap."""
    if not search:
        return Intent("clarify", note="price_check")
    price = _bounded(plan.get("asking_price_km"), PRICE_RANGE)
    year = _bounded(plan.get("year_min"), YEAR_RANGE)
    year_max = _bounded(plan.get("year_max"), YEAR_RANGE)
    if year and year_max and year_max != year:
        year_min, year = year, None
    elif year:
        year_min, year_max = year - PRICE_CHECK_YEARS, year + PRICE_CHECK_YEARS
    elif generation:
        year_min, year_max = generation
    else:
        year_min = year_max = None
    return Intent("price_check", Filters(search, year_min=year_min, year_max=year_max, fuel=fuel,
                                         transmission=transmission),
                  price=price, year=year, mileage=_bounded(plan.get("mileage_max"), MILEAGE_RANGE))


def _ordered(filters):
    """Swap a reversed range (min above max) instead of returning nothing."""
    if filters.price_min and filters.budget and filters.price_min > filters.budget:
        filters = Filters(**{**filters.__dict__, "price_min": filters.budget, "budget": filters.price_min})
    if filters.year_min and filters.year_max and filters.year_min > filters.year_max:
        filters = Filters(**{**filters.__dict__, "year_min": filters.year_max, "year_max": filters.year_min})
    if filters.mileage_min and filters.mileage_max and filters.mileage_min > filters.mileage_max:
        filters = Filters(**{**filters.__dict__, "mileage_min": filters.mileage_max,
                             "mileage_max": filters.mileage_min})
    return filters


def _previous_scope(previous):
    if previous is None:
        return None
    if previous.kind in CORRECTABLE:
        f = previous.filters
        scope = {"intent": previous.kind, "search": f.search, "budget_km": f.budget,
                 "year_min": f.year_min, "mileage_max": f.mileage_max}
        scope.update({key: value for key, value in (("price_min_km", f.price_min), ("year_max", f.year_max),
                                                    ("mileage_min", f.mileage_min))
                      if value is not None})
        scope.update({name: True for name in ("family", "include_old", "low_km") if getattr(f, name)})
        scope.update({name: getattr(f, name) for name in ("fuel", "transmission") if getattr(f, name)})
        return scope
    if previous.kind == "trends":
        return {"intent": "trends", "days": previous.days}
    return None


_GREETING_OPENER = re.compile(
    r"^\s*(?:(?:ćao|cao|ćau|cau|zdravo|hej|hey|hi|hello|bok|selam|pozdrav|dobar dan)\b[\s!.,:;-]*)+", re.I)
_GREETING_MESSAGE = re.compile(
    r"^\W*(?:ćao|cao|ćau|zdravo|hej|hey|hi|hello|bok|selam|pozdrav|dobar dan|dobro jutro|dobra večer|"
    r"dobro večer|good (?:morning|evening|afternoon))\b", re.I)
_SALE_WORDS = re.compile(r"\b(?:prodaj\w*|prodan\w*|prodat\w*|prodav\w*|sale|sales|sold|sell\w*)\b", re.I)


def strip_greeting(reply, message, history):
    """Drop a leading "Ćao!" from a phrased reply unless it is the first turn or the user greeted."""
    if not history or _GREETING_MESSAGE.match(message or ""):
        return reply
    stripped = _GREETING_OPENER.sub("", reply, count=1).lstrip()
    if stripped and stripped != reply:
        return stripped[0].upper() + stripped[1:]
    return reply


def drop_sale_sentences(reply):
    """For a resale answer the attached list already carries the "not a sale" caveat: remove it from the intro."""
    sentences = re.split(r"(?<=[.!?])\s+", reply.strip())
    kept = [sentence for sentence in sentences if not _SALE_WORDS.search(sentence)]
    return " ".join(kept).strip()


def _clean_history(history):
    turns = []
    for turn in (history or [])[-MAX_HISTORY_TURNS:]:
        role = "assistant" if turn.get("role") in {"bot", "assistant"} else "user"
        text = re.sub(r"\s+", " ", str(turn.get("text", ""))).strip()[:MAX_TURN_CHARS]
        if text:
            turns.append({"role": role, "text": text})
    return turns


def _body(system, user, schema, max_tokens, level):
    config = {"responseMimeType": "application/json", "maxOutputTokens": max_tokens}
    if level == 0:
        config["responseJsonSchema"] = schema
        config["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
    elif level == 1:
        config["responseJsonSchema"] = schema
    return {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": json.dumps(user, ensure_ascii=False)}]}],
        "generationConfig": config,
    }


def _plan_text(data):
    candidates = data.get("candidates") if isinstance(data, dict) else None
    if not candidates or not isinstance(candidates[0], dict):
        return None
    candidate = candidates[0]
    if candidate.get("finishReason") not in (None, "STOP"):
        return None
    parts = (candidate.get("content") or {}).get("parts") or []
    text = "".join(part.get("text", "") for part in parts if isinstance(part, dict))
    return text.strip() or None


def _parse_plan(text):
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        return json.loads(text)
    except ValueError:
        return None


def _key_rejected(response):
    """Gemini reports a bad key as HTTP 400 with reason API_KEY_INVALID (or a 'key' message)."""
    try:
        error = response.json().get("error") or {}
    except (ValueError, AttributeError):
        return False
    reasons = [d.get("reason") for d in error.get("details") or [] if isinstance(d, dict)]
    return "API_KEY_INVALID" in reasons or "api key not valid" in str(error.get("message", "")).lower()


def start_message(budget=MESSAGE_BUDGET_SECONDS, started=None):
    """Start the Gemini time budget for one incoming message (``started`` is a time.monotonic() value).
    Returns a token for ``end_message``."""
    return (_DEADLINE.set((time.monotonic() if started is None else started) + budget), _FAILED.set(""))


def end_message(token):
    """Close the budget opened by ``start_message`` (calls outside a message have no budget)."""
    _DEADLINE.reset(token[0])
    _FAILED.reset(token[1])


def _call_window():
    """(connect, read) timeouts for the next call, or a reason to skip Gemini for this message.

    Outside a message (no budget started, e.g. a direct call) only the plain timeouts apply."""
    deadline = _DEADLINE.get()
    if deadline is None:
        return (CONNECT_TIMEOUT_SECONDS, TIMEOUT_SECONDS), ""
    now = time.monotonic()
    if now < _BACKOFF["until"]:
        return None, "skipped: backing off after a rate limit (HTTP 429)"
    if _FAILED.get():
        return None, "skipped: an earlier Gemini call for this message failed (" + _FAILED.get() + ")"
    remaining = deadline - now
    if remaining < MIN_CALL_SECONDS:
        return None, "skipped: no time left for this message"
    return (min(CONNECT_TIMEOUT_SECONDS, remaining), min(TIMEOUT_SECONDS, remaining)), ""


def _fail(status, rate_limited=False):
    if _DEADLINE.get() is not None:  # inside a message: stop calling Gemini for it (and, after 429, for a while)
        if rate_limited:
            _BACKOFF["until"] = time.monotonic() + RATE_LIMIT_BACKOFF_SECONDS
        _FAILED.set(status)
    return None, status


def _generate(config, system, user, schema, max_tokens, post=None):
    """Return (parsed JSON | None, status string). Never raises; status has no secrets.

    Fails fast: a 429 or a timeout is not retried, and it stops further Gemini calls for this message
    (a 429 also for the next RATE_LIMIT_BACKOFF_SECONDS), so the database answer goes out in time."""
    post = post or requests.post
    last = "failed"
    for level in (0, 1, 2):
        timeout, skip = _call_window()
        if timeout is None:
            return None, skip
        try:
            response = post(
                GEMINI_URL.format(model=config.model),
                headers={"x-goog-api-key": config.api_key, "content-type": "application/json"},
                json=_body(system, user, schema, max_tokens, level),
                timeout=timeout,
            )
        except requests.RequestException:
            return _fail("network error or timeout")
        code = response.status_code
        if code == 429:
            return _fail("rate limit or free quota reached (HTTP 429)", rate_limited=True)
        if code in (401, 403):
            return _fail(f"key rejected (HTTP {code})")
        if code == 404:
            return _fail("model name not found (HTTP 404)")
        if code == 400:
            if _key_rejected(response):
                return _fail("key rejected (HTTP 400, API key not valid)")
            last = "request rejected (HTTP 400)"
            continue  # retry with a simpler request shape
        if code != 200:
            return _fail(f"Gemini error (HTTP {code})")
        try:
            text = _plan_text(response.json())
        except ValueError:
            return None, "unreadable response"
        if not text:
            return None, "empty or blocked response"
        plan = _parse_plan(text)
        if plan is None:
            return None, "response was not valid JSON"
        return plan, f"ok (request shape {level})"
    return None, last


def _language_field(user, language, chat_kind=""):
    name = LANGUAGE_NAMES.get(language)
    if name:
        user["language"] = name
    if chat_kind in {"private", "group"}:
        user["chat"] = chat_kind
    return user


def call_plan(message, previous, config, *, post=None, history=None, language="", chat_kind=""):
    """Return (plan dict | None, status string) for one chat message."""
    user = _language_field({"message": message[:MAX_QUESTION]}, language, chat_kind)
    turns = _clean_history(history)
    if turns:
        user["recent_turns"] = turns
    scope = _previous_scope(previous)
    if scope:
        user["previous_scope"] = scope
    return _generate(config, SYSTEM_PROMPT, user, SCHEMA, 400, post)


def interpret(message, previous, config, *, post=None, history=None, language="", chat_kind=""):
    """Interpret one message. Returns an Intent or None; never raises."""
    if config is None or not isinstance(message, str) or not message.strip():
        return None
    try:
        plan, status = call_plan(message, previous, config, post=post, history=history, language=language,
                                 chat_kind=chat_kind)
        if plan is None:
            LOG.warning("gemini interpretation unavailable: %s", status)
            return None
        return intent_from_plan(plan, previous, message, history)
    except Exception:  # fail closed to the deterministic reply; log no content
        LOG.warning("gemini interpretation failed unexpectedly")
        return None


def phrase(message, facts, config, *, post=None, history=None, mode="", language="", chat_kind=""):
    """Rewrite a database answer as a short chat reply.

    Returns ``(reply, show_details)`` or ``None``; never raises. ``None`` means the caller
    must send the plain database answer.
    """
    PHRASE_STATUS.set("not attempted")
    if config is None or not isinstance(message, str) or not message.strip() or not facts:
        return None
    try:
        user = _language_field({"message": message[:MAX_QUESTION], "facts": facts[:MAX_FACTS_CHARS]}, language,
                               chat_kind)
        turns = _clean_history(history)
        user["first_turn"] = not turns
        if turns:
            user["recent_turns"] = turns
        system = PHRASE_PROMPT + {"suggest": SUGGEST_ADDENDUM, "deals": DEALS_ADDENDUM,
                                         "liquidity": LIQUIDITY_ADDENDUM}.get(mode, "")
        plan, status = _generate(config, system, user, PHRASE_SCHEMA, 800, post)
        if not isinstance(plan, dict):
            LOG.warning("gemini phrasing unavailable: %s", status)
            PHRASE_STATUS.set(status)
            return None
        allowed = _numbers(facts[:MAX_FACTS_CHARS]) | _numbers(message) | _history_numbers(turns)
        reply, reason = _check_text(plan.get("reply"), allowed)
        if reply:
            reply = strip_greeting(reply, message, turns)
            if mode == "liquidity":
                reply = drop_sale_sentences(reply)
                if not reply:
                    reason = "only repeated the not-a-sale caveat"
        if not reply:
            LOG.warning("gemini phrasing rejected by validation: %s", reason)
            PHRASE_STATUS.set("rejected: " + reason)
            return None
        PHRASE_STATUS.set("used")
        return reply, plan.get("show_details") is True
    except Exception:
        LOG.warning("gemini phrasing failed unexpectedly")
        PHRASE_STATUS.set("failed unexpectedly")
        return None


def check_message(config, *, post=None):
    """Human-readable health check for the /llm command. Contains no secrets."""
    if config is None:
        return "Gemini is not configured (no valid GEMINI_API_KEY / model). Plain questions use the built-in parser only."
    outside = _DEADLINE.set(None)  # a health check always calls Gemini, even during a 429 back-off
    try:
        plan, status = call_plan("golf under 15000 KM", None, config, post=post)
    finally:
        _DEADLINE.reset(outside)
    intent = intent_from_plan(plan, None, "golf under 15000 KM") if plan else None
    if intent is None:
        return f"Gemini check failed: {status}.\nModel: {config.model}"
    return f"Gemini check: {status}.\nModel: {config.model}\nTest question understood as: {intent.kind}"
