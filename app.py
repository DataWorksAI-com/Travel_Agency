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

import asyncio
import os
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

from llm_config import check_local_llm
from orchestrator import plan_trip
from ui.agent_seam import DUMMY, FAILED, LABELS, REAL, install_seam
from ui.request_parse import describe, has_departure_date, parse_request

WELCOME = (
    "**Travel Planning Assistant**\n\n"
    "Describe the trip you want and the coordinator will run the whole "
    "pipeline: destination, money & customs, then flights.\n\n"
    "Try:\n"
    "- *Plan a week in Aruba from Boston, budget $3000*\n"
    "- *Plan a 4 night trip to Barbados for 2 people who like snorkeling "
    "and seafood, budget $5000*\n\n"
    "Include the destination and where you are leaving from -- "
    "each message is planned on its own."
)

THINKING = "Running the pipeline - each agent appears below as it finishes."

ERROR_MESSAGE = (
    "Sorry, something went wrong while planning that trip. Please try again, "
    "or rephrase your request. (Details were written to the terminal.)"
)

EMPTY_MESSAGE = (
    "I did not get a plan back for that. Try naming a destination and where "
    "you are travelling from."
)

# How the seam's effective mode is labelled in the step header. The UI knows
# these are labels; it does not know how the seam decides between them.
MODE_LABEL = {
    REAL: "live agent",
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
    the agent call, because Chainlit tracks step nesting in a contextvar --
    steps held open across concurrent calls would nest arbitrarily. Closing
    each one here keeps the transcript flat and ordered by completion.
    """
    label = LABELS.get(slot, slot.title())
    suffix = MODE_LABEL.get(effective_mode, effective_mode)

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


def _modes_summary() -> str:
    """What each slot is CONFIGURED as -- not what it will manage to do.

    A slot configured `real` still reports NOT CONNECTED at run time if
    its agent cannot be reached, so this list is an intent, not a
    promise. The per-agent steps are the record of what actually ran.
    """
    lines = []
    for slot, label in LABELS.items():
        mode = AGENT_MODES.get(slot, DUMMY)
        lines.append(f"- {label}: {MODE_LABEL.get(mode, mode)}")
    lines.append(
        "\nConfigured, not confirmed -- a `live agent` slot still reports "
        "**NOT CONNECTED** if it cannot be reached. Watch the per-agent steps."
    )
    return "\n".join(lines)


@cl.on_chat_start
async def on_chat_start():
    await cl.Message(content=WELCOME).send()
    await cl.Message(
        content="**Agents currently connected**\n\n" + _modes_summary()
    ).send()


@cl.on_message
async def on_message(message: cl.Message):
    request = (message.content or "").strip()

    if not request:
        await cl.Message(content=EMPTY_MESSAGE).send()
        return

    # One message for a missing local model, instead of every live agent
    # failing on its own with the same cause. Only live slots need a model,
    # so an all-sample-data demo still runs with Ollama stopped. The
    # orchestrator itself is a model only in agent mode.
    live = [slot for slot, mode in AGENT_MODES.items() if mode == REAL]
    if os.getenv("TRAVEL_UI_ORCHESTRATOR", "").strip().lower() == "agent":
        live.append("orchestrator")
    problem = await asyncio.to_thread(check_local_llm, live) if live else None
    if problem:
        await cl.Message(content=problem).send()
        return

    # Placeholder doubles as the loading indicator, then becomes the answer.
    reply = cl.Message(content=THINKING)
    await reply.send()

    try:
        # plan_trip takes four separate arguments, not one free-text line
        # (orchestrator.py:146-151), so the request is split here and the
        # split is shown, not hidden -- a bad parse should look like one.
        parsed = parse_request(request)
        pending = cl.user_session.get("pending_flight_request")
        if pending and has_departure_date(request) and not (
            parsed["_origin_place"] or parsed["_destination_place"]
        ):
            request = f"{pending.rstrip('.')}, departure date: {request}"
            parsed = parse_request(request)

        async with cl.Step(name="Request parsed", type="tool") as step:
            step.input = request
            step.output = describe(parsed)

        answer = _as_text(
            await plan_trip(
                task=parsed["task"],
                origin_country=parsed["origin_country"],
                destination_country=parsed["destination_country"],
                stated_budget=parsed["stated_budget"],
                destination_only=parsed["_destination_only"],
            )
        ).strip() or EMPTY_MESSAGE
        if parsed["_origin_place"] and parsed["_destination_place"]:
            cl.user_session.set(
                "pending_flight_request",
                None if has_departure_date(request) else request,
            )
    except Exception:
        # Never let an exception reach the browser as a crashed session.
        traceback.print_exc()
        answer = ERROR_MESSAGE

    reply.content = answer
    await reply.update()
