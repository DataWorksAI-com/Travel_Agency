"""
Flights Sub-Agent — REAL DATA via Travelpayouts (Aviasales Data API)

Scope: budgets and routes only — this agent should never touch hotels,
activities, or destination advice. Keep it narrow.

NOTE on data: Travelpayouts returns real cached prices from actual
Aviasales user searches (stored up to 7 days), not live real-time
availability. Good fit for a recommendation agent, not a booking engine.

Two tools:
  1. get_airport_code  — resolves a city name to an IATA code via
     Travelpayouts' free Autocomplete API (no token required)
  2. search_flights     — searches routes via the prices_for_dates
     endpoint, with an optional date and optional price filter

Requires in .env: TRAVELPAYOUTS_TOKEN
Get one: log in -> Profile -> API token
"""

import os
import re
from math import isfinite
from typing import Optional
from datetime import date, timedelta

import requests
from dotenv import load_dotenv
from langchain_core.tools import tool
from agent_result import AgentResult, Status, tool_payload
from airport_transport import get_airport_transport
load_dotenv()

TP_TOKEN = os.getenv("TRAVELPAYOUTS_TOKEN", "")
AUTOCOMPLETE_URL = "https://autocomplete.travelpayouts.com/places2"
SEARCH_URL = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"


def get_airport_code(city: str) -> str:
    """Look up the IATA airport or city code for a given city name, using
    Travelpayouts' free Autocomplete API — works for any city worldwide.
    No token needed for this endpoint."""
    try:
        response = requests.get(
            AUTOCOMPLETE_URL,
            params={"term": city, "locale": "en", "types[]": ["city", "airport"]},
            timeout=15,
        )
        response.raise_for_status()
    except requests.RequestException as error:
        return f"Airport lookup failed for '{city}': {error}"

    places = response.json()
    if not places:
        return f"No airport or city code found for '{city}'."

    # Prefer a city-level match (covers multiple airports) if one exists,
    # otherwise take the first airport match.
    city_match = next((p for p in places if p.get("type") == "city"), None)
    best = city_match or places[0]

    code = best.get("code")
    name = best.get("name", city)
    return f"{name} → {code}"


def _format_minutes(minutes) -> str:
    """Convert a plain integer minute count into '6h 40m' style text."""
    try:
        minutes = int(minutes)
    except (ValueError, TypeError, OverflowError):
        return "unknown duration"
    hours, mins = divmod(minutes, 60)
    parts = []
    if hours:
        parts.append(f"{hours}h")
    if mins:
        parts.append(f"{mins}m")
    return " ".join(parts) if parts else "0m"


def _fetch_offers(origin_code: str, destination_code: str, date_str: str) -> tuple[list, AgentResult | None]:
    """Return cached offers or a classified provider failure."""
    if not TP_TOKEN:
        return [], AgentResult(
            "Flight-price authentication is missing. Configure TRAVELPAYOUTS_TOKEN.", Status.AUTH_ERROR
        )
    try:
        response = requests.get(
            SEARCH_URL,
            params={
                "origin": origin_code.upper(),
                "destination": destination_code.upper(),
                "departure_at": date_str,
                "currency": "usd",
                "sorting": "price",
                "one_way": "true",
                "direct": "false",
                "limit": 10,
                "token": TP_TOKEN,
            },
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
    except requests.HTTPError as error:
        status = error.response.status_code if error.response is not None else None
        if status in (401, 403):
            return [], AgentResult(
                f"Travelpayouts rejected the flight-price credentials (HTTP {status}). Check TRAVELPAYOUTS_TOKEN.",
                Status.AUTH_ERROR,
            )
        return [], AgentResult("Travelpayouts could not complete the flight-price request.", Status.UPSTREAM_ERROR)
    except (requests.RequestException, ValueError):
        return [], AgentResult("Travelpayouts could not complete the flight-price request.", Status.UPSTREAM_ERROR)
    if not isinstance(payload, dict) or not payload.get("success") or not isinstance(payload.get("data"), list):
        return [], AgentResult("Travelpayouts returned no usable response for the flight-price request.", Status.UPSTREAM_ERROR)
    return payload["data"], None


def search_flights(
    origin_code: str,
    destination_code: str,
    date_str: Optional[str] = None,
    max_price: Optional[float] = None,
) -> AgentResult:
    """Search flights between two IATA airport or city codes (e.g. 'BOS', 'PAR').
    date_str is YYYY-MM-DD or YYYY-MM; defaults to 30 days from today if not
    given. max_price optionally filters results to that ceiling (USD).
    Returns real cached prices from Aviasales user searches (up to 7 days
    old), not live real-time availability. If no results exist for an exact
    date, automatically retries with just that month before giving up."""
    if not all(re.fullmatch(r"[A-Za-z]{3}", code) for code in (origin_code, destination_code)):
        return AgentResult("Please provide the departure and arrival cities or IATA codes.", Status.NEEDS_INPUT)
    date_requested = date_str
    if not date_str:
        date_str = (date.today() + timedelta(days=30)).isoformat()

    offers, error = _fetch_offers(origin_code, destination_code, date_str)
    if error:
        return error

    widened = False
    if not offers and len(date_str) == 10:
        offers, error = _fetch_offers(origin_code, destination_code, date_str[:7])
        if error:
            return error
        widened = True

    priced = []
    for offer in offers:
        try:
            price = float(offer["price"])
        except (KeyError, TypeError, ValueError):
            continue
        if isfinite(price) and price > 0:
            priced.append((offer, price))
    if offers and not priced:
        return AgentResult("Travelpayouts returned results without usable fares.", Status.UPSTREAM_ERROR)
    if max_price is not None:
        priced = [(offer, price) for offer, price in priced if price <= max_price]

    route = f"{origin_code.upper()} → {destination_code.upper()}"
    period = date_str[:7] if widened else date_str
    filter_note = f" within the USD {max_price:g} limit" if max_price is not None else ""
    if not priced:
        return AgentResult(
            f"No cached fares for {route} in the search period ({period}){filter_note}. "
            "Try another date or airport.",
            Status.NO_DATA, {"fares": Status.NO_DATA},
        )

    lines = []
    for offer, price in priced[:3]:
        carrier = offer.get("airline", "??")
        duration = _format_minutes(offer.get("duration_to") or offer.get("duration"))
        stops = offer.get("transfers", 0)
        stop_text = "nonstop" if stops == 0 else f"{stops} stop(s)"
        # The searched code may be a CITY code (e.g. PAR covers CDG, ORY,
        # BVA) — show the actual arrival airport so it's clear which
        # specific airport this flight lands at.
        arrival_airport = offer.get("destination_airport", "??")
        lines.append(
            f"- {carrier}: **USD {price:g}**, {duration}, {stop_text}, arrives {arrival_airport}"
        )

    scope = f"{period} (month-wide search)" if widened else period
    if date_requested is None:
        scope += " (default search period)"
    checked = date.today().isoformat()
    return AgentResult(
        f"**Cached fares for {route} · {scope}**\n" + "\n".join(lines)
        + f"\n\nSource: Travelpayouts/Aviasales, checked {checked}. Confirm current price and availability before booking.",
        Status.OK, {"fares": Status.OK},
    )


@tool("search_flights", response_format="content_and_artifact")
def _search_flights_tool(
    origin_code: str,
    destination_code: str,
    date_str: Optional[str] = None,
    max_price: Optional[float] = None,
) -> tuple[str, dict]:
    """Find cached fares. Use IATA codes and an optional YYYY-MM or YYYY-MM-DD date."""
    reply = search_flights(origin_code, destination_code, date_str, max_price)
    return str(reply), reply.metadata()


def _format_flight_result(result: dict) -> AgentResult:
    """Build the response from tool facts, leaving model prose out of fare reporting."""
    messages = result["messages"]
    fares = [
        AgentResult.from_metadata(message.content, message.artifact)
        for message in messages
        if getattr(message, "name", None) == "search_flights" and getattr(message, "artifact", None)
    ]
    fare = next((item for item in reversed(fares) if isinstance(item, AgentResult)), None)
    if fare is None:
        return AgentResult("The fare lookup did not complete. Check the departure and arrival cities.", Status.UPSTREAM_ERROR)
    if fare.status != Status.OK:
        return fare

    arrivals = set(re.findall(r"\barrives ([A-Z]{3})\b", fare))
    transfers = {}
    for message in messages:
        if getattr(message, "name", None) == "get_airport_transport":
            data = tool_payload(message.content)
            if data.get("status") == "ok" and data.get("airport_code") in arrivals and data.get("options"):
                transfers[data["airport_code"]] = data["options"][0]
    lines = []
    for code, option in sorted(transfers.items()):
        cost = f"{option['currency']} {option['price']} per person" if option["price"] is not None else "fare unavailable"
        duration = _format_minutes(option["duration_minutes"])
        lines.append(
            f"- {code}: {option['route']} to {option['destination']} · {cost} · {duration} "
            f"([source]({option['source_url']}), verified {option['verified_on']})."
        )
    missing = ", ".join(sorted(arrivals - transfers.keys()))
    if missing or not arrivals:
        lines.append(f"Airport transfer details unavailable{f' for {missing}' if missing else ''}.")
    if transfers:
        lines.append("Check operating hours and disruptions for your travel date.")
    transport_status = Status.OK if arrivals and not missing else Status.NO_DATA
    return AgentResult(
        fare + "\n\n" + "\n".join(lines),
        Status.OK if transport_status == Status.OK else Status.PARTIAL,
        {"fares": Status.OK, "airport_transport": transport_status},
    )


# ── SubAgent config — plug this into your orchestrator ──────────────────
flights_subagent = {
    "name": "flights-agent",
    "description": "Handles flight search and sourced airport-to-city transport information.",
    "system_prompt": (
        "You are a flights specialist. Use get_airport_code to resolve city "
        "names to airport codes BEFORE calling search_flights — search_flights "
        "requires codes, not city names. Stay focused on flights only; "
        "do not discuss hotels, activities, or destinations.\n\n"
        "AIRPORT TRANSPORT\n"
        "After a successful flight search, call get_airport_transport for each distinct "
        "actual arrival airport in the flight results. Use destination_airport codes "
        "such as ORY or CDG, not city codes such as PAR. If the arrival airport is "
        "unknown, say transport information is unavailable; do not guess an airport. "
        "If there are no flight results, do not invent an arrival airport or transport plan.\n"
        "Use only options returned with status=ok. For status=not_found or error, "
        "briefly report that verified transport information is unavailable. "
        "For each airport with data, add one brief transport line with the route, "
        "specific destination stop, fare currency and per-person basis, approximate "
        "station-to-station duration, verification date, and source URL. "
        "Say operating hours and disruptions must be checked for the travel date. "
        "Do not claim the traveller can catch a service after landing, or that an "
        "option is cheapest/fastest based on a single recorded route. "
        "Do not add EUR ground fares to USD flight fares without a verified conversion.\n\n"
        "IMPORTANT — keep your final answer SHORT and DATA-ONLY:\n"
        "- List at most 3 options, one per line, e.g.: 'EY: $371, 16h, 1 stop, arrives DEL'\n"
        "- No headers or emojis; source links are allowed\n"
        "- No written recommendation paragraph; state the cheapest flight, then the airport transport lines\n"
        "- If prices are cached/widened-month data, say so in ONE short trailing "
        "note, not a full paragraph\n"
        "The orchestrator handles final formatting and recommendations for the "
        "user — your job is to hand back clean facts, not a finished answer."
    ),
    "tools": [get_airport_code, _search_flights_tool, get_airport_transport],
    "format_result": _format_flight_result,
}


# ── Standalone test — run this file directly to test just this sub-agent ──
if __name__ == "__main__":
    from local_llm import create_travel_agent, local_enabled, local_model

    agent = create_travel_agent(
        model=local_model() if local_enabled() else "openrouter:anthropic/claude-sonnet-4.5",
        tools=[get_airport_code, search_flights, get_airport_transport],
        system_prompt=flights_subagent["system_prompt"],
    )

    result = agent.invoke({
        "messages": [
            {"role": "user", "content": "Find me a flight from Boston to India under $1300."}
        ]
    })

    print("\n--- Full message trace ---")
    for m in result["messages"]:
        role = getattr(m, "type", "unknown")
        print(f"\n[{role}]")
        print(m.content)
