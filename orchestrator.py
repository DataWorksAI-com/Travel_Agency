"""
orchestrator.py -- routes, sequences, and assembles the five subagents into
one itinerary response.

This is a SKELETON. It runs today against LocalFunctionClient stand-ins
(see orchestrator_config.py) and is deliberately structured so real
subagent code -- and later, a real SLIM transport -- can be dropped in
without changing the logic below. See ORCHESTRATOR_DESIGN.md for the
open decisions this file currently makes a provisional call on.

Sequencing, per the actual dependencies found while reviewing each
subagent's code (not a guess):
  1. Destination runs first -- Flights/Restaurants/Activities all need a
     resolved city; Destination is the only subagent that can produce one
     from either a named city or vague preferences.
  2. Flights, Restaurants, Activities run in parallel -- none of the three
     depends on either of the other two's output.
  3. Budget runs last -- its own docstring states its knowledge is "purely
     the priced line items it receives from the other sub-agents," so it
     cannot run before they have.

Money & Customs is NOT its own pipeline stage (see ORCHESTRATOR_DESIGN.md,
decision #3) -- it's called once here, by the orchestrator itself, and its
facts are folded into the task strings sent to the subagents that need
them, rather than every subagent importing it independently.
"""

import asyncio
import sys
import os
import re
from dataclasses import dataclass

from orchestrator_config import get_client, slot_enabled
from agent_result import AgentResult, Status
from desktop.dining_policy import UNAVAILABLE as DINING_UNAVAILABLE, is_dining_only
from ui.agent_seam import LABELS, _looks_like_error
from ui.request_parse import airport_route, complete_flight_request, country_for_city, has_currency_pair, parse_request

# The only slot names that may reach get_client. Worth a guard now that a model
# picks them: orchestrator_config.get_client swallows its own KeyError, so an
# unknown name returns "[typo unavailable] 'typo'", and agent_seam falls back to
# modes.get(name, DUMMY) -- sample data. A hallucinated slot would come back as
# plausible prose instead of an error.
SLOTS = ("destination", "flights", "restaurants", "activities", "budget", "money_customs")
ROUTE_LABELS = {
    "auto": "Auto",
    "destination": "Destination",
    "flights": "Flights",
    "money_customs": "Money & Customs",
    "itinerary": "Full itinerary",
}

_FLIGHT_INTENT = re.compile(
    r"\b(?:flights?|airfares?|plane tickets?|airline tickets?)\b|^\s*fly\b|航班|机票|飞往|飞到", re.I
)
_ITINERARY_INTENT = re.compile(
    r"\b(?:itinerary|trip plan(?:ning)?)\b|"
    r"\b(?:plan|planning|organize|organise)\b[^.!?]*\b(?:trip|vacation|holiday|getaway)\b"
    r"|行程|(?:规划|安排)[^。！？]*(?:旅行|旅游|度假)",
    re.I,
)
_OTHER_CATEGORY_INTENT = re.compile(
    r"\b(?:hotels?|restaurants?|activities|lodging|accommodation)\b|酒店|住宿|餐厅|景点",
    re.I,
)
_MONEY_INTENT = re.compile(
    r"\b(?:tipping|should (?:I|we) tip|exchange rates?|currency|haggling|money customs)\b|汇率|货币|小费|换汇",
    re.I,
)
_DESTINATION_INTRO = re.compile(
    r"(?:^|\band\s+|[.!?。！？；;，,]\s*)"
    r"(?:(?:please\s+)?(?:tell me about|information about|describe)\s+|(?:请|帮我)?介绍(?:一下)?\s*)",
    re.I,
)
_REQUEST_CLAUSE_END = re.compile(
    r"\band\b|[.!?。！？；;，,]|(?:以及|再说说|并(?:且|告诉我)|还有|和(?:当地)?小费)", re.I
)
_GREETING = re.compile(
    r"(?:hi|hello|hey|hi there|hello there|good (?:morning|afternoon|evening)|thanks|thank you"
    r"|你好|您好|嗨|哈喽|早上好|晚上好|谢谢)",
    re.I,
)
_DESTINATION_AND_MONEY = ("destination", "money_customs")
_DESTINATION_RECOMMENDATION = re.compile(
    r"\b(?:recommend|suggest|pick|choose|find)\b[^.!?]*"
    r"\b(?:destinations?|cities|city|places?|countries|country|islands?|beach(?:es)?)\b"
    r"|\bwhere should (?:i|we) (?:go|travel|visit)\b|推荐[^。！？]*(?:目的地|哪里|地方|城市|海岛|国家)",
    re.I,
)
_DESTINATION_HEADER = re.compile(
    r"^\s*(?:#+[ \t]+)?\*{0,2}(?:Recommended Destination|Destination)"
    r"\*{0,2}:[ \t]*\*{0,2}(?P<place>[^\r\n]+)",
    re.I | re.M,
)
_MISSING_FARE = re.compile(
    r"\b(?:no (?:cached )?flights?|no (?:cached )?fares?|(?:flight prices|fares?) (?:are )?unavailable"
    r"|flight search failed|no (?:verified |cached )?(?:flight )?(?:quotes?|prices?))\b",
    re.I,
)
_FARE_AMOUNT = re.compile(
    r"[$€£¥]\s*\d|\b(?:USD|CAD|EUR|GBP|MXN|JPY|AUD|CNY)\s*\d|"
    r"\d(?:[\d,.]*\d)?\s*(?:USD|CAD|EUR|GBP|MXN|JPY|AUD|CNY)\b"
)


@dataclass
class TripProgress:
    destination_reply: str | None = None
    missing_place: str = ""


def request_intent(task: str, *, selected_route: str = "auto") -> str:
    """Classify the request once for both dispatch and the UI."""
    if selected_route != "auto" and selected_route in ROUTE_LABELS:
        return selected_route
    task = task.strip().rstrip(".!?。！？")
    if _GREETING.fullmatch(task):
        return "greeting"
    if os.getenv("TRAVEL_STANDALONE") == "1" and is_dining_only(task):
        return "dining_unavailable"
    if _ITINERARY_INTENT.search(task):
        return "itinerary"
    wants_money = bool(_MONEY_INTENT.search(task)) or has_currency_pair(task)
    wants_destination = bool(_DESTINATION_RECOMMENDATION.search(task))
    for intro in _DESTINATION_INTRO.finditer(task):
        subject = _REQUEST_CLAUSE_END.split(task[intro.end():], maxsplit=1)[0].strip()
        if subject and not (_MONEY_INTENT.search(subject) or has_currency_pair(subject)):
            wants_destination = True
            break
    if _FLIGHT_INTENT.search(task) or airport_route(task):
        if _OTHER_CATEGORY_INTENT.search(task) or wants_money or wants_destination:
            return "itinerary"
        return "flights"
    if wants_money:
        return "destination_and_money" if wants_destination else "money_customs"
    if wants_destination:
        return "destination"
    bare_place = re.fullmatch(r"[^\W\d_]+(?:[ '\-][^\W\d_]+){0,4}", task, re.UNICODE)
    planning_words = re.search(r"\b(?:plan|trip|travel|recommend|want|find|help)\b", task, re.I)
    return "destination" if bare_place and not planning_words else "itinerary"


def is_flight_request(task: str) -> bool:
    return request_intent(task) == "flights"


def prepare_request(task: str, selected_route: str = "auto") -> str:
    """Interpret a bare place as the destination when Flights was selected."""
    if selected_route == "flights":
        parsed = parse_request(task)
        if not parsed["_origin_place"] and not parsed["_destination_place"] and not _FLIGHT_INTENT.search(task):
            return complete_flight_request(task, "destination", task) or task
    return task


def missing_flight_place(task: str, *, selected_route: str = "auto") -> str:
    """Return the first missing place for a standalone flight request."""
    if request_intent(task, selected_route=selected_route) != "flights":
        return ""
    parsed = parse_request(prepare_request(task, selected_route))
    if not parsed["_origin_place"]:
        return "origin"
    if not parsed["_destination_place"]:
        return "destination"
    return ""


def _place_question(task: str, field: str) -> str:
    if re.search(r"[\u3400-\u9fff]", task):
        return "你从哪个城市或机场出发？" if field == "origin" else "你要飞往哪个城市或机场？"
    return f"Which city or airport are you flying {'from' if field == 'origin' else 'to'}?"


def describe_route(task: str, parsed: dict, progress: TripProgress, *, selected_route: str = "auto") -> str:
    intent = request_intent(task, selected_route=selected_route)
    selection = f"- **Selected mode**: {ROUTE_LABELS.get(selected_route, ROUTE_LABELS['auto'])}\n"
    if intent == "dining_unavailable":
        return selection + "- **Intent**: Dining\n- **Planned agents**: None in this mode."
    if intent == "greeting":
        return selection + "- **Intent**: Greeting\n- **Planned agents**: None."
    if intent == "destination_and_money":
        names = ", ".join(LABELS[slot] for slot in _DESTINATION_AND_MONEY if slot_enabled(slot))
        return selection + f"- **Intent**: Destination and money\n- **Planned agents**: {names or 'None'}."
    if intent == "itinerary":
        if selected_route == "auto" and os.getenv("TRAVEL_UI_ORCHESTRATOR", "deterministic").strip().lower() == "agent":
            return selection + "- **Intent**: Full itinerary\n- **Planned agents**: Selected dynamically by the orchestrator."
        slots = [
            slot for slot in ("destination", "money_customs", "flights", "restaurants", "activities", "budget")
            if slot_enabled(slot) and (slot != "destination" or progress.destination_reply is None)
        ]
        if not parsed["_origin_place"] and slot_enabled("flights"):
            current = "Destination now; " if "destination" in slots else ""
            pending = ", ".join(LABELS[slot] for slot in slots if slot != "destination")
            return selection + f"- **Intent**: Full itinerary\n- **Planned agents**: {current}{pending} after you provide a departure city."
        names = ", ".join(LABELS[slot] for slot in slots)
        return selection + f"- **Intent**: Full itinerary\n- **Planned agents**: {names}, as itinerary details become available."
    name = LABELS[intent]
    missing = missing_flight_place(task, selected_route=selected_route) if intent == "flights" else ""
    planned = name if slot_enabled(intent) else "None — agent disabled"
    if missing and slot_enabled(intent):
        planned += f" after you provide the {missing} city"
    return selection + f"- **Intent**: {name} only\n- **Planned agents**: {planned}."


def _reply_failed(reply: str) -> bool:
    return _looks_like_error(reply) or reply.lstrip().casefold().startswith("not connected")


def _has_fare(reply: str) -> bool:
    if isinstance(reply, AgentResult):
        return reply.fields.get("fares") == Status.OK
    return not _reply_failed(reply) and not _MISSING_FARE.search(reply) and bool(_FARE_AMOUNT.search(reply))


def _agent_section(slot: str, reply: str) -> str:
    text = f"=== {LABELS[slot]} ===\n{reply}"
    return AgentResult(text, reply.status, reply.fields) if isinstance(reply, AgentResult) else text


async def ask_slot(slot: str, task: str) -> str:
    """Call one subagent by slot name.

    `get_client` is looked up as a module global on purpose: ui/agent_seam.py
    rebinds `orchestrator.get_client` as its single intervention, and that only
    works if the name resolves here at call time. Importing get_client into
    another module, or caching a client at construction time, silently disables
    real/dummy mode, failure detection, timing and every per-agent UI step.
    """
    if slot not in SLOTS:
        raise ValueError(f"unknown slot {slot!r}; expected one of {SLOTS}")
    if not slot_enabled(slot):
        return f"The {slot} agent is disabled."
    if slot == "restaurants" and os.getenv("TRAVEL_STANDALONE") == "1":
        return DINING_UNAVAILABLE
    return await get_client(slot).call(task)


async def _call_money_customs_context(origin_country: str, destination_country: str) -> str:
    """Call Money & Customs once, return a short context blurb to prepend
    to other subagents' task strings.

    TODO (ORCHESTRATOR_DESIGN.md, decision #3): confirm this is really the
    right place for this call. Alternative: only call it for the subagents
    that actually need it (e.g. Restaurants for tipping, not Activities),
    rather than one blurb prepended everywhere.
    """
    task = (
        f"Traveler is going from {origin_country} to {destination_country}. "
        f"Give the exchange rate and money customs (tipping/haggling) for "
        f"{destination_country}."
    )
    return await ask_slot("money_customs", task)


async def _run_destination(task: str) -> str:
    return await ask_slot("destination", task)


async def _run_parallel_subagents(task: str, money_context: str) -> dict:
    """Run Flights, Restaurants, Activities together -- none depends on
    the others' output, only on Destination having already resolved a
    city (assumed already folded into `task` by the caller).

    TODO (ORCHESTRATOR_DESIGN.md, decision #4): this currently has no
    uniform failure policy. If one of the three comes back with an
    error-shaped message, what should happen to final assembly -- omit
    that section and say so, retry once, or something else? Decide this
    before relying on the placeholder behavior below (currently: pass
    whatever came back straight through, error message or not).
    """
    tasks = {
        "flights": task,
        "restaurants": f"{money_context}\n\n{task}" if money_context else task,
        "activities": task,
    }
    enabled = {slot: prompt for slot, prompt in tasks.items() if slot_enabled(slot)}
    replies = await asyncio.gather(*(ask_slot(slot, prompt) for slot, prompt in enabled.items()))
    return dict(zip(enabled, replies))


def _build_budget_task(task: str, destination_result: str, parallel_results: dict, stated_budget: str) -> str:
    """Turn the other subagents' free-text replies into the line-item
    format Budget's tools actually expect (aggregate_costs wants a list
    of {"category", "name", "cost"} dicts).

    TODO: this is the biggest unresolved gap in the whole skeleton. Every
    other subagent returns natural-language text (per the shared
    itinerary-ready contract), but Budget's tools need structured dicts.
    Something has to parse dollar amounts and categories out of
    Flights/Restaurants/Activities' text replies before Budget can run at
    all. Options worth deciding between:
      (a) an LLM call here in the orchestrator that extracts structured
          line items from the three free-text replies
      (b) asking Flights/Restaurants/Activities to ALSO return a small
          structured block alongside their prose (breaking their current
          "reply with ONE self-contained message" contract)
      (c) something else
    Neither is implemented below -- this is a placeholder pass-through.
    """
    evidence = "\n\n".join(f"{slot.title()}: {reply}" for slot, reply in parallel_results.items())
    return (
        # The traveller's own words, first. Without this, Budget received
        # the stated budget and the other subagents' prose but never the
        # request itself, so it could not know trip length, party size or
        # dates. On "Plan a week in Aruba from Boston, budget $3000" it
        # costed THREE DAYS and reported "Assumed 3 days (a reasonable
        # default when not specified)" -- correct reasoning over inputs
        # that had the duration stripped out of them. Every other subagent
        # already receives `task` (_run_destination at :163,
        # _run_parallel_subagents at :165); Budget was the only one that
        # did not.
        f"Traveler's request: {task}\n\n"
        f"Budget: {stated_budget}\n\n"
        f"Destination info: {destination_result}\n\n"
        f"{evidence}\n\n"
        f"(NOTE: this is unstructured text, not the line-item dicts "
        f"Budget's tools expect -- see _build_budget_task's docstring.)"
    )


async def _run_budget(budget_task: str) -> str:
    return await ask_slot("budget", budget_task)


def _assemble_itinerary(destination: str, parallel: dict, budget: str | None, money_context: str = "") -> str:
    """Combine every subagent's reply into one itinerary.

    TODO (ORCHESTRATOR_DESIGN.md, decision #1): once every subagent
    agrees on a single ask-vs-assume policy, this is also where any
    'Assumption:' lines from subagents should probably be surfaced
    together, rather than buried inline per section as they are now.
    """
    sections = {"Destination": destination}
    if money_context:
        sections["Money & Customs"] = money_context
    sections.update({slot.title(): reply for slot, reply in parallel.items()})
    if budget is not None:
        sections["Budget"] = budget
    return "\n\n".join(f"=== {label} ===\n{reply}" for label, reply in sections.items())


async def plan_trip(
    task: str,
    origin_country: str = "",
    destination_country: str = "",
    stated_budget: str = "",
    *,
    progress: TripProgress | None = None,
    selected_route: str = "auto",
) -> str:
    """Top-level entry point: one user request in, one assembled itinerary out.

    Dispatches to one of two orchestrators, selected by TRAVEL_UI_ORCHESTRATOR:

      deterministic (default) -- the fixed pipeline below. No model, so it stays
                                 reproducible, offline-testable and free.
      agent                   -- orchestrator_agent.plan_trip_agentic, a deep
                                 agent that decides who to call and with what.

    Both are kept: the deterministic path is the control condition the agent is
    measured against, not merely a fallback.
    """
    if progress is not None:
        progress.missing_place = ""
    task = prepare_request(task, selected_route)
    intent = request_intent(task, selected_route=selected_route)
    if intent == "dining_unavailable":
        return DINING_UNAVAILABLE
    if intent == "greeting":
        if re.search(r"[\u3400-\u9fff]", task):
            return "你好！你想了解哪个目的地、查询哪条航线，或了解哪里的货币和小费？"
        return "Hi! I can help with destinations, flights, or local currency and tipping. What would you like to know?"
    if intent == "destination_and_money":
        slots = [slot for slot in _DESTINATION_AND_MONEY if slot_enabled(slot)]
        if not slots:
            return AgentResult("Destination and Money & Customs are currently unavailable.", Status.UNAVAILABLE)
        replies = await asyncio.gather(*(ask_slot(slot, task) for slot in slots))
        return "\n\n".join(_agent_section(slot, reply) for slot, reply in zip(slots, replies))
    if intent == "destination":
        return _agent_section("destination", await _run_destination(task))
    if intent == "flights":
        missing = missing_flight_place(task, selected_route=selected_route)
        if missing:
            if progress is not None:
                progress.missing_place = missing
            return AgentResult(_place_question(task, missing), Status.NEEDS_INPUT)
        return _agent_section("flights", await ask_slot("flights", task))
    if intent == "money_customs":
        return _agent_section("money_customs", await ask_slot("money_customs", task))
    if selected_route != "itinerary" and os.getenv("TRAVEL_UI_ORCHESTRATOR", "deterministic").strip().lower() == "agent":
        # Deferred so the deterministic path never imports deepagents or a model
        # client -- that is what keeps it offline, keyless and free to test.
        # The path insert is required because Chainlit pops sys.path[0] after
        # loading app.py, so the repo root is not importable by the time this
        # runs (ui/agent_seam.py re-runs _ensure_paths every call for the same
        # reason).
        root = os.path.dirname(os.path.abspath(__file__))
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrator_agent import plan_trip_agentic

        return await plan_trip_agentic(task, origin_country, destination_country, stated_budget)
    return await _plan_trip_fixed(task, origin_country, destination_country, stated_budget, progress=progress)


async def _plan_trip_fixed(
    task: str,
    origin_country: str = "",
    destination_country: str = "",
    stated_budget: str = "",
    *,
    progress: TripProgress | None = None,
) -> str:
    """Run the fixed itinerary pipeline and pause for missing trip details."""
    parsed = parse_request(task)
    origin_country = origin_country or parsed["origin_country"]
    destination_country = destination_country or parsed["destination_country"]
    needs_origin = not parsed["_origin_place"] and slot_enabled("flights")
    money_context = ""
    destination_result = progress.destination_reply if progress is not None else None
    if destination_result is None and origin_country and destination_country and not needs_origin and slot_enabled("money_customs"):
        money_context, destination_result = await asyncio.gather(
            _call_money_customs_context(origin_country, destination_country),
            _run_destination(task),
        )
    elif destination_result is None:
        destination_result = await _run_destination(task)

    if not parsed["_destination_place"] and not destination_country:
        match = _DESTINATION_HEADER.search(destination_result) if not _reply_failed(destination_result) else None
        selected = match["place"].strip(" *.`") if match else ""
        if not selected or any(char in selected for char in "?!"):
            if re.search(r"^\s*(?:\*{0,2})Question", destination_result or "", re.I | re.M):
                return f"=== Destination ===\n{destination_result}"
            prompt = "\n\nWhich destination should I plan for?"
            return f"=== Destination ===\n{destination_result}{prompt}"
        task = f"Resolved destination: {selected}\n\nTraveler's request: {task}"
        destination_country = country_for_city(selected) or selected

    if needs_origin:
        if progress is not None:
            progress.destination_reply = destination_result
            progress.missing_place = "origin"
        return f"=== Destination ===\n{destination_result}\n\n{_place_question(task, 'origin')}"

    if not money_context and origin_country and destination_country and slot_enabled("money_customs"):
        money_context = await _call_money_customs_context(origin_country, destination_country)

    restaurant_context = money_context if not _reply_failed(money_context) else ""
    parallel_results = await _run_parallel_subagents(task, restaurant_context)
    if not slot_enabled("budget"):
        budget_result = None
    elif _has_fare(parallel_results.get("flights", "")):
        budget_task = _build_budget_task(task, destination_result, parallel_results, stated_budget)
        budget_result = await _run_budget(budget_task)
    else:
        budget_result = "Incomplete: no airfare quote was available, so a trip total could not be calculated."

    return _assemble_itinerary(destination_result, parallel_results, budget_result, money_context)


if __name__ == "__main__":
    # Hello-world check: runs even before any real subagent code exists,
    # since orchestrator_config.get_client() degrades a missing/broken
    # subagent to a plain error message instead of crashing.
    result = asyncio.run(
        plan_trip(
            task="Plan a week in Cancun for someone who likes snorkeling and seafood.",
            origin_country="USA",
            destination_country="Mexico",
            stated_budget="$2000",
        )
    )
    print(result)
