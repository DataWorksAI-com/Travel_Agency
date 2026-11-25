"""Chainlit chat UI for the whole travel pipeline.

A thin wrapper only. This file contains no planning logic and knows nothing
about any individual agent. It calls exactly one thing --
orchestrator.plan_trip (orchestrator.py:146) -- and renders what comes back.

There is deliberately NO reference to a stand-in, a fake or a dummy anywhere
below. Whether a given agent is the real one or a deterministic stand-in is
decided one layer down, at the seam (ui/agent_seam.py), by rebinding
orchestrator.get_client. That is what makes "swap in the real agents" a
config change rather than a UI rewrite.

Launch from the repo root:
    chainlit run app.py -w
"""

# truststore MUST be injected before anything can open an HTTPS connection.
# The agents' own modules do this too, but app.py is the process entry point,
# so it has to happen here first. This network intercepts HTTPS with a
# certificate Windows trusts but Python does not; without the injection,
# calls hang ~5 minutes and then fail with no useful error.
import truststore

truststore.inject_into_ssl()

import sys
import traceback
from pathlib import Path

# The orchestrator and the agents use package-absolute imports, which only
# resolve with the repo root on sys.path. Anchor to this file's own location
# so the launch directory does not matter.
REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import chainlit as cl
from chainlit.config import config

# Keep the desktop UI in English even when Windows/browser locale is Chinese.
config.ui.name = "Travel Agency"
config.ui.language = "en-US"

from orchestrator import ROUTE_LABELS, TripProgress, describe_route, plan_trip, prepare_request, request_intent
from orchestrator_config import a2a_url, slot_enabled
from ui.agent_seam import DUMMY, FAILED, LABELS, REAL, install_seam
from ui.request_parse import complete_flight_request, describe, parse_request
from local_llm import local_enabled, local_settings
from agent_result import AgentResult, Status

WELCOME = (
    "**Travel Planning Assistant**\n\n"
    "Choose an agent beside the message box, or leave it on **Auto**. "
    "If a flight or trip is missing a departure city, you can reply with that city."
)

THINKING = "Working on your request…"

ROUTE_MODE = "travel_route"
ROUTE_CHOICES = {
    "auto": ("Sparkles", "Choose based on your request."),
    "destination": ("MapPin", "Recommend or describe a destination."),
    "flights": ("Plane", "Search for flights between two cities or airports."),
    "money_customs": ("Banknote", "Look up exchange rates and local money customs."),
    "itinerary": ("Route", "Plan a trip using the enabled agents."),
}

ERROR_MESSAGE = (
    "Sorry, something went wrong while planning that trip. Please try again, "
    "or rephrase your request. (Details were written to the terminal.)"
)

EMPTY_MESSAGE = (
    "I did not get a plan back for that. Try naming a destination, where you "
    "are travelling from, and a budget."
)

# How the seam's effective mode is labelled in the step header. The UI knows
# these are labels; it does not know how the seam decides between them.
MODE_LABEL = {
    REAL: "local LLM agent" if local_enabled() else "live agent",
    DUMMY: "sample data",
    # An outcome, not a configurable mode -- a slot set to REAL whose agent
    # could not be reached. Labelled distinctly from "sample data" because
    # the difference is the whole point: sample data was asked for, this was
    # not. The step body carries the cause.
    FAILED: "NOT CONNECTED",
}


def _as_text(value):
    """Normalise a reply into displayable text.

    plan_trip returns a str today (orchestrator.py:132-143 builds one), but
    an agent reached through a real client can hand back AIMessage.content,
    typed str | list[str | dict]. Rendering that raw would show a Python
    repr to the user.
    """
    if isinstance(value, str):
        return value

    if isinstance(value, list):
        parts = []
        for block in value:
            if isinstance(block, dict):
                parts.append(block.get("text", ""))
            else:
                parts.append(str(block))
        return "\n".join(part for part in parts if part)

    if value is None:
        return ""

    return str(value)


async def _on_agent_done(slot, effective_mode, task, reply, elapsed):
    """Seam `after` hook: render one finished agent as a Chainlit step.

    The step is opened and closed inside this coroutine rather than spanning
    the agent call, because Flights/Restaurants/Activities run concurrently
    (orchestrator.py:76-80) and Chainlit tracks step nesting in a contextvar
    -- three steps held open across that gather would nest arbitrarily.
    Closing each one here keeps the transcript flat and ordered by
    completion.
    """
    label = LABELS.get(slot, slot.title())
    suffix = _mode_label(slot, effective_mode)
    if isinstance(reply, AgentResult) and reply.status not in (Status.OK, Status.UNAVAILABLE):
        suffix += f", {reply.status.value.replace('_', ' ')}"

    # The elapsed time is shown because the mode label alone cannot be
    # trusted as evidence: `live agent` is what the slot was CONFIGURED as,
    # while the duration is what actually happened. Sample data returns in
    # ~0.0s; a real agent cannot. Reading the two together is how someone
    # watching the demo tells a live answer from a plausible-looking one.
    async with cl.Step(
        name=f"{label} ({suffix}, {elapsed:.1f}s)", type="tool"
    ) as step:
        step.input = task
        step.output = _as_text(reply)


# Installed once, at import, for the whole process. `before` is left unset:
# the step is emitted on completion (see _on_agent_done).
AGENT_MODES = install_seam(after=_on_agent_done)


def _mode_label(slot: str, mode: str) -> str:
    if mode == REAL and a2a_url(slot):
        return "A2A service"
    return MODE_LABEL.get(mode, mode)


def _modes_summary() -> str:
    """What each slot is CONFIGURED as -- not what it will manage to do.

    A slot configured `real` still reports NOT CONNECTED at run time if
    its agent cannot be reached, so this list is an intent, not a
    promise. The per-agent steps are the record of what actually ran.
    """
    lines = []
    for slot, label in LABELS.items():
        if not slot_enabled(slot):
            continue
        mode = AGENT_MODES.get(slot, DUMMY)
        lines.append(f"- {label}: {_mode_label(slot, mode)}")
    return "\n".join(lines)


@cl.on_chat_start
async def on_chat_start():
    await cl.context.emitter.set_modes([
        cl.Mode(
            id=ROUTE_MODE,
            name="Travel task",
            options=[
                cl.ModeOption(id=route, name=ROUTE_LABELS[route], icon=icon, description=description, default=route == "auto")
                for route, (icon, description) in ROUTE_CHOICES.items()
                if route in ("auto", "itinerary") or slot_enabled(route)
            ],
        ),
    ])
    await cl.Message(content=WELCOME).send()
    if local_enabled():
        await cl.Message(content=f"**Local LLM: {local_settings()[1]}**\n\nModel inference runs on this computer. Travel data tools may still use online services. Cloud LLM fallback is disabled.").send()
    await cl.Message(
        content="**Enabled agents**\n\n" + _modes_summary()
    ).send()


@cl.on_message
async def on_message(message: cl.Message):
    request = (message.content or "").strip()

    if not request:
        await cl.Message(content=EMPTY_MESSAGE).send()
        return

    progress = TripProgress()
    selected_route = (message.modes or {}).get(ROUTE_MODE, "auto")
    if not isinstance(selected_route, str) or selected_route not in ROUTE_LABELS:
        selected_route = "auto"
    pending = cl.user_session.get("pending_travel_request")
    intent = request_intent(request)
    if pending and pending[3] == selected_route and intent == "destination":
        previous_request, field, destination_reply, _ = pending
        completed = complete_flight_request(previous_request, field, request)
        if completed:
            request = completed
            progress.destination_reply = destination_reply
    if selected_route != "auto" or intent != "greeting":
        cl.user_session.set("pending_travel_request", None)
    request = prepare_request(request, selected_route)

    # Placeholder doubles as the loading indicator, then becomes the answer.
    reply = cl.Message(content=THINKING)
    await reply.send()

    try:
        # plan_trip takes four separate arguments, not one free-text line
        # (orchestrator.py:146-151), so the request is split here and the
        # split is shown, not hidden -- a bad parse should look like one.
        parsed = parse_request(request)

        async with cl.Step(name="Request parsed", type="tool") as step:
            step.input = request
            step.output = describe(parsed) + describe_route(request, parsed, progress, selected_route=selected_route)

        answer = _as_text(
            await plan_trip(
                task=parsed["task"],
                origin_country=parsed["origin_country"],
                destination_country=parsed["destination_country"],
                stated_budget=parsed["stated_budget"],
                progress=progress,
                selected_route=selected_route,
            )
        ).strip() or EMPTY_MESSAGE
        if progress.missing_place:
            cl.user_session.set(
                "pending_travel_request", (request, progress.missing_place, progress.destination_reply, selected_route)
            )
    except Exception:
        # Never let an exception reach the browser as a crashed session.
        traceback.print_exc()
        answer = ERROR_MESSAGE

    reply.content = answer
    await reply.update()
