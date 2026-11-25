"""
ui/request_parse.py -- turn one chat line into plan_trip()'s four arguments.

plan_trip (orchestrator.py:146-151) does not take free text alone. It takes
`task` plus `origin_country`, `destination_country` and `stated_budget` as
separate strings, and it only calls Money & Customs when BOTH countries are
non-empty (orchestrator.py:158). A chat box gives one line, so something has
to split it. That something belongs here, in the UI, not in the orchestrator.

This is deliberately dumb and deterministic -- no model, no network. It is
scaffolding for the orchestrator's current signature, and the honest place
for it is a visible step in the UI showing exactly what it extracted, so a
bad parse looks like a bad parse instead of a bad answer.

Known limit, not a bug in this file: plan_trip has no origin-CITY parameter
at all (measured as GAP 2 by sandbox/run_pipeline.py:97-101), so "from
Boston" can only be reduced to a country here. Nothing downstream can see
the city.
"""

from __future__ import annotations

import re
import unicodedata

# Only enough cities to resolve the ones a demo actually types. Anything not
# listed falls through to being treated as a country name, which is right
# far more often than not for this project's Caribbean destinations.
CITY_COUNTRY = {
    "boston": "USA",
    "new york": "USA",
    "nyc": "USA",
    "chicago": "USA",
    "los angeles": "USA",
    "san francisco": "USA",
    "miami": "USA",
    "seattle": "USA",
    "atlanta": "USA",
    "toronto": "Canada",
    "vancouver": "Canada",
    "london": "UK",
    "bridgetown": "Barbados",
    "oranjestad": "Aruba",
    "kingston": "Jamaica",
    "nassau": "Bahamas, The",
    "montego bay": "Jamaica",
    "cancun": "Mexico",
    "lisbon": "Portugal",
    "tokyo": "Japan",
    "paris": "France",
    "hong kong": "Hong Kong",
    "波士顿": "USA",
    "纽约": "USA",
    "东京": "Japan",
    "大阪": "Japan",
    "香港": "Hong Kong",
    "坎昆": "Mexico",
}
AIRPORT_COUNTRY = {
    "BOS": "USA",
    "CUN": "Mexico",
    "HKG": "Hong Kong",
    "HND": "Japan",
    "NRT": "Japan",
}

# A place name runs until punctuation or the next clause keyword.
_PLACE = (
    # A-Za-z alone cannot match an accented place name. On "a week in Cancun
    # [with the accent] from Boston in September", the first "in" matched as far
    # as "Canc", the lookahead failed on the accent, and the engine went on to
    # match the SECOND "in" -- reporting the destination country as "September".
    r"([A-Za-zÀ-ÿ\u3400-\u9fff][A-Za-zÀ-ÿ\u3400-\u9fff .'\-]{1,34}?)"
    r"(?=\s*(?:,|\.|;|\n|$|\bfrom\b|\bfor\b|\bwith\b|\bbudget\b|\bon\b|\bunder\b"
    r"|[!?]|\bto\b|\bbelow\b|\bwho\b|\bthat\b|\band\b|\bin\b|\bnext\b|\bduring\b))"
)

_DESTINATION_RE = re.compile(r"\b(?:to|in|visit(?:ing)?|towards?)\s+" + _PLACE, re.I)
_ROUTE_DESTINATION_RE = re.compile(r"\s+to\s+" + _PLACE, re.I)
_ORIGIN_RE = re.compile(r"\b(?:from|(?:departing|leaving)(?:\s+from)?)\s+" + _PLACE, re.I)
_CODE_PAIR = re.compile(r"\b([A-Z]{3})\b(?:\s+(?i:to)\s+|\s*[-–—→]\s*)\b([A-Z]{3})\b")
_CURRENCY_CODES = frozenset(
    "AED AUD BRL CAD CHF CNY DKK EUR GBP HKD IDR INR JPY KRW MXN MYR NOK NZD PHP SEK SGD THB TWD USD VND ZAR".split()
)
_CHINESE_ORIGIN_RE = re.compile(r"从\s*([^\n，。！？,!?]+?)(?=\s*(?:出发|飞往|飞到|到|去|[，。！？,!?]|$))")
_CHINESE_DESTINATION_RE = re.compile(
    r"(?:飞往|飞到|到|去)\s*([^\n，。！？,!?]+?)"
    r"(?=\s*(?:的?(?:航班|机票|行程|旅行|旅游|度假)"
    r"|的?[\d一二两三四五六七八九十百]+\s*(?:天|晚|日|周|星期)(?:游|的?(?:行程|旅行|旅游|度假))?"
    r"|[，。！？,!?]|$))"
)
_UNSPECIFIED_PLACE_RE = re.compile(r"^(?:somewhere|anywhere|a place|a beach|a city|a destination)\b", re.I)
_DESTINATION_VERB_RE = re.compile(r"^(?:find|book|check|search|fly|go|visit|see|plan|travel|look)\b", re.I)

# Same two patterns evaluation/direct_path.py:74-78 uses, so the UI and
# Budget's own parser agree on what "the budget" is.
_BUDGET_LABELLED_RE = re.compile(
    r"(?:budget|under|below|max(?:imum)?)\D{0,12}(\d[\d,]*)", re.I
)
_BUDGET_DOLLAR_RE = re.compile(r"\$\s?(\d[\d,]*)")


def _to_country(place: str | None) -> str:
    if not place:
        return ""
    cleaned = " ".join(place.split()).strip(" .,'-")
    return country_for_city(cleaned) or cleaned


def country_for_city(place: str) -> str:
    """Resolve a known city without treating an unknown city as a country."""
    folded = "".join(
        c for c in unicodedata.normalize("NFKD", place.casefold())
        if not unicodedata.combining(c)
    )
    return CITY_COUNTRY.get(folded, "")


def _place_text(match: re.Match | None) -> str:
    place = match.group(1).strip() if match else ""
    return "" if _UNSPECIFIED_PLACE_RE.match(place) else place


def airport_route(text: str) -> tuple[str, str] | None:
    """Recognize explicitly paired uppercase airport or city codes."""
    for match in _CODE_PAIR.finditer(text):
        if not _CURRENCY_CODES.issuperset(match.groups()):
            return match[1], match[2]
    return None


def has_currency_pair(text: str) -> bool:
    return any(_CURRENCY_CODES.issuperset(match.groups()) for match in _CODE_PAIR.finditer(text))


def parse_request(text: str) -> dict:
    """Return the kwargs for plan_trip, plus the raw places for display."""
    task = (text or "").strip()

    origin_match = _ORIGIN_RE.search(task)
    # An explicit route after the origin takes priority over earlier prose.
    route_destination = (
        _ROUTE_DESTINATION_RE.match(task, origin_match.end()) if origin_match else None
    )
    destination_place = _place_text(route_destination)
    if not destination_place:
        for match in _DESTINATION_RE.finditer(task):
            candidate = _place_text(match)
            if candidate and not _DESTINATION_VERB_RE.match(candidate):
                destination_place = candidate
                break
    if not destination_place:
        destination_place = _place_text(_CHINESE_DESTINATION_RE.search(task))
    origin_place = _place_text(origin_match or _CHINESE_ORIGIN_RE.search(task))
    codes = airport_route(task)
    if codes:
        origin_place, destination_place = codes
        origin_country = AIRPORT_COUNTRY.get(origin_place, "")
        destination_country = AIRPORT_COUNTRY.get(destination_place, "")
    else:
        origin_country = _to_country(origin_place)
        destination_country = _to_country(destination_place)

    budget_match = _BUDGET_LABELLED_RE.search(task) or _BUDGET_DOLLAR_RE.search(task)
    stated_budget = f"${budget_match.group(1).replace(',', '')}" if budget_match else ""
    return {
        "task": task,
        "origin_country": origin_country,
        "destination_country": destination_country,
        "stated_budget": stated_budget,
        "_origin_place": origin_place,
        "_destination_place": destination_place,
    }


def complete_flight_request(request: str, field: str, reply: str) -> str:
    """Merge a short city or airport reply into an unfinished flight request."""
    parsed = parse_request(reply)
    place = parsed[f"_{field}_place"]
    if not place:
        place = reply.strip().rstrip(".!?。！？")
        if not re.fullmatch(r"[^\W\d_]+(?:[ '\-][^\W\d_]+){0,3}", place):
            return ""
        if re.search(
            r"\b(?:yes|no|thanks?|sure|cancel|actually|tell|describe|information|plan|find|search|recommend|want|flight|hotel|trip)\b"
            r"|不知道|谢谢|取消|推荐|介绍|哪里|怎么|什么|帮我",
            place,
            re.I,
        ):
            return ""
    clause = "Departing from" if field == "origin" else "Flying to"
    completed = f"{request}\n{clause} {place}."
    if field == "origin" and parsed["_destination_place"] and not parse_request(request)["_destination_place"]:
        completed += f"\nFlying to {parsed['_destination_place']}."
    return completed


def describe(parsed: dict) -> str:
    """A short markdown block for the UI's 'what I read' step."""
    def shown(value, fallback="_not detected_"):
        return value if value else fallback

    return (
        f"- **Destination country**: {shown(parsed['destination_country'])}\n"
        f"- **Origin country**: {shown(parsed['origin_country'])}\n"
        f"- **Stated budget**: {shown(parsed['stated_budget'])}\n"
    )
