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

from destination_data.recommend import known_destination_name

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
}

# A place name runs until punctuation or the next clause keyword.
_PLACE = (
    # A-Za-z alone cannot match an accented place name. On "a week in Cancun
    # [with the accent] from Boston in September", the first "in" matched as far
    # as "Canc", the lookahead failed on the accent, and the engine went on to
    # match the SECOND "in" -- reporting the destination country as "September".
    r"([A-Za-zÀ-ÿ][A-Za-zÀ-ÿ .'\-]{1,34}?)"
    r"(?=\s*(?:[,.;!?。？！]|$|\bfrom\b|\bfor\b|\bwith\b|\bbudget\b|\bon\b|\bunder\b"
    r"|\bbelow\b|\bto\b|\bwho\b|\bthat\b|\band\b|\bin\b|\bnext\b|\bduring\b"
    r"|\bdepart(?:ing|ure)?\b|\bleav(?:e|ing)\b|\breturn(?:ing)?\b))"
)

_DESTINATION_RE = re.compile(r"\b(?:to|in|visit(?:ing)?|towards?)\s+" + _PLACE, re.I)
_ORIGIN_RE = re.compile(r"\b(?:from|departing|leaving)\s+" + _PLACE, re.I)
_MONTH_RE = re.compile(
    r"(?:early\s+|mid[-\s]+|late\s+)?(?:January|February|March|April|May|June|"
    r"July|August|September|October|November|December)",
    re.I,
)

# The traveller's stated budget: a labelled amount first, else any dollar figure.
_BUDGET_LABELLED_RE = re.compile(
    r"(?:budget|under|below|max(?:imum)?)\D{0,12}(\d[\d,]*)", re.I
)
_BUDGET_DOLLAR_RE = re.compile(r"\$\s?(\d[\d,]*)")

_DATE_MONTH = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
_TRAVEL_DATE_RE = re.compile(
    rf"\b(?:20\d{{2}}-\d{{2}}(?:-\d{{2}})?|\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?"
    rf"|{_DATE_MONTH}\.?(?:\s+\d{{1,4}}(?:st|nd|rd|th)?)"
    rf"|\d{{1,2}}(?:st|nd|rd|th)?\s+{_DATE_MONTH}"
    rf"|(?:in|on|for|during|departing|leaving|departure(?: date)?\s*:)\s+(?:(?:early|mid|late)[- ]+)?{_DATE_MONTH}"
    r"|today|tomorrow|(?:this|next)\s+(?:week(?:end)?|month|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday))\b"
    r"|(?:\d{4}年)?\d{1,2}月(?:\d{1,2}[日号])?|今天|明天|下周|下个月",
    re.I,
)
_RETURN_CLAUSE_RE = re.compile(r"\b(?:return(?:ing)?|come back|back on)\b|返程|回程", re.I)
_DEPARTURE_CLAUSE_RE = re.compile(r"\b(?:depart(?:ing|ure)?|leav(?:e|ing))\b|出发", re.I)


def has_departure_date(text: str) -> bool:
    """Recognize an explicit date or travel window, excluding a return-only date."""
    first, *return_clauses = _RETURN_CLAUSE_RE.split(text, maxsplit=1)
    if _TRAVEL_DATE_RE.search(first) or re.fullmatch(
        rf"\s*(?:(?:early|mid|late)[- ]+)?{_DATE_MONTH}[.!?]?\s*", first, re.I
    ):
        return True
    if return_clauses and (departure := _DEPARTURE_CLAUSE_RE.search(return_clauses[0])):
        return bool(_TRAVEL_DATE_RE.search(return_clauses[0], departure.start()))
    return False


def _normalise_place(place: str | None) -> str:
    cleaned = " ".join((place or "").split())
    if cleaned.casefold().replace(" ", "") in {"hongkong", "香港"}:
        return "Hong Kong"
    return cleaned


def _to_country(place: str | None) -> str:
    if not place:
        return ""
    cleaned = " ".join(place.split()).strip(" .,'-")
    if not cleaned:
        return ""
    # Accent-folded, so the accented and unaccented spellings of a city both
    # resolve. Without this "Cancun" mapped to Mexico but "Cancún" fell
    # through and was treated as if it were a country name.
    folded = "".join(
        c for c in unicodedata.normalize("NFKD", cleaned.lower())
        if not unicodedata.combining(c)
    )
    return CITY_COUNTRY.get(folded, cleaned)


def parse_request(text: str) -> dict:
    """Return the kwargs for plan_trip, plus the raw places for display."""
    task = (text or "").strip()

    origin_match = _ORIGIN_RE.search(task)
    destination_place = _normalise_place(next(
        (
            match.group(1).strip()
            for match in _DESTINATION_RE.finditer(task)
            if not _MONTH_RE.fullmatch(match.group(1).strip())
        ),
        "",
    ))
    origin_place = _normalise_place(origin_match.group(1) if origin_match else None)

    budget_match = _BUDGET_LABELLED_RE.search(task) or _BUDGET_DOLLAR_RE.search(task)
    stated_budget = f"${budget_match.group(1).replace(',', '')}" if budget_match else ""

    standalone_destination = None
    if not (origin_match or destination_place or stated_budget):
        standalone_destination = known_destination_name(_normalise_place(task.rstrip(".!?。？！")))
        if standalone_destination:
            destination_place = standalone_destination
            if task.rstrip("。？！") == "香港":
                task = f"请介绍香港（{destination_place}）的景点和适合旅行的月份。"
            else:
                task = f"Tell me about {destination_place}. Include attractions and the best months to visit if available."

    return {
        "task": task,
        "origin_country": _to_country(origin_place),
        "destination_country": _to_country(destination_place),
        "stated_budget": stated_budget,
        "_origin_place": (origin_place or "").strip(),
        "_destination_place": (destination_place or "").strip(),
        "_destination_only": standalone_destination is not None,
    }


def describe(parsed: dict) -> str:
    """A short markdown block for the UI's 'what I read' step."""
    def shown(value, fallback="_not detected_"):
        return value if value else fallback

    return (
        f"- **Destination country**: {shown(parsed['destination_country'])}\n"
        f"- **Origin country**: {shown(parsed['origin_country'])}\n"
        f"- **Stated budget**: {shown(parsed['stated_budget'])}\n"
    )
