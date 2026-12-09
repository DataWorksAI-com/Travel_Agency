"""
orchestrator_config.py -- wires each subagent's actual entry point behind
the SubagentClient interface, so orchestrator.py never needs to know how
a given subagent is reached.

Import paths below were verified against main as merged on 23 Aug 2026
(through PR #20). Remaining TODO markers
correspond to open decisions in ORCHESTRATOR_DESIGN.md -- resolve those,
then update this file, not orchestrator.py.
"""

import os
import sys
from pathlib import Path

from subagent_client import DEFAULT_MAX_TOKENS, LocalFunctionClient

REPO_ROOT = Path(__file__).resolve().parent


def _build_destination_client() -> LocalFunctionClient:
    # Real, merged. destination_agent/__init__.py:20 exports `answer` as an
    # alias of run_destination_agent specifically so the orchestrator can
    # import it under the team-standard name (PRs #15/#16). The
    # destination_recommender vs destination_recommender_alice split that
    # made this uncertain is resolved -- both are merged into main.
    from destination_agent import answer
    return LocalFunctionClient(answer)


def _build_flights_client() -> LocalFunctionClient:
    # STILL A STOPGAP -- the one slot whose contract has not changed.
    # Flights exports a plain dict spec, not a callable, so it goes through
    # LocalFunctionClient.from_dict_spec(). See ORCHESTRATOR_DESIGN.md #2:
    # if the group aligns Flights to expose answer() like every other
    # subagent, switch to the normal pattern below.
    # The model is set HERE, not in Flights' spec: which model a slot runs on
    # depends on this system's budget, latency and determinism needs, not on
    # the agent, so it is the orchestrator's decision (llm_config, FLIGHTS_MODEL
    # to override). Likewise the output ceiling,
    # subagent_client.DEFAULT_MAX_TOKENS, rather than each agent capping itself.
    from flights_agent import flights_subagent
    from llm_config import TRIAL_MODEL, get_chat_model, model_spec

    max_tokens = flights_subagent.get("max_tokens", DEFAULT_MAX_TOKENS)
    small_local_model = model_spec("flights") == TRIAL_MODEL
    return LocalFunctionClient.from_dict_spec(
        flights_subagent,
        model=get_chat_model(
            "flights", max_tokens=min(max_tokens, 256) if small_local_model else max_tokens
        ),
        max_model_calls=5 if small_local_model else None,
    )

    # once aligned:
    # from flights_agent import answer
    # return LocalFunctionClient(answer)


def _build_money_customs_client() -> LocalFunctionClient:
    # Real on THIS BRANCH, not yet on main. money_customs_agent.py:111
    # defines answer(task) over money_tools.py (which IS on main).
    #
    # The note that used to sit here said exchange_rate_emily's HEAD was a
    # direct ancestor of this branch and that both money files were
    # byte-identical to hers. That was true when written and is no longer:
    # she has since added 93e6d52 ("Money tool fix -- returns the confidence
    # level to Orchestrator"), which puts match_score on every return path.
    #
    # Measured 26 Aug 2026, main is the stale one, not us:
    #
    #   money_tools.py, match_score occurrences
    #     origin/main                  11
    #     origin/exchange_rate_emily   25
    #     this branch                  26
    #
    # So this import points at a SUPERSET of her latest tool layer, and main
    # does not have money_customs_agent.py at all -- only money_tools.py.
    # Do not "resync from main" on the assumption that main is the reference
    # for this slot; that would drop both her match_score contract and the
    # agent itself.
    #
    # The single line where we differ from her is deliberate: found is
    # match_score >= CONFIDENCE_THRESHOLD here, where hers is hardcoded True
    # (see fd9f868).
    #
    # An earlier version of this comment said git would resolve that "in
    # whichever direction the last push runs". That overstated it. The merge
    # base already had True and she never modified that line, so a normal merge
    # keeps the side that DID change it -- ours -- whichever of PR #21 and
    # PR #22 lands first. It only reverts on a force-push, a hand-resolved
    # conflict, or a later deliberate change of hers.
    #
    # Still worth knowing, because there is no conflict marker either way: if
    # this slot ever starts reporting found for a country it holds no data for,
    # look at this line first.
    # The folder name has an '&', so it can't be a package; put it on the path.
    sys.path.append(str(REPO_ROOT / "money&customs_agent"))
    from money_customs_agent import answer
    return LocalFunctionClient(answer)


# ---------------------------------------------------------------------------
# Built lazily (not at import time) so a missing/unfinished subagent branch
# doesn't crash the whole orchestrator on startup -- only the first call to
# that specific subagent fails, and it fails as a plain-text problem
# description (per SubagentClient.call's contract), not an import error
# that takes down everything else.
# ---------------------------------------------------------------------------

_BUILDERS = {
    "destination": _build_destination_client,
    "flights": _build_flights_client,
    "money_customs": _build_money_customs_client,
}

_clients_cache = {}

# SLIM/A2A: agents named in TRAVEL_SLIM_AGENTS (comma-separated, e.g.
# "flights" or "flights,destination") are reached over SLIM as separate A2A
# servers (a2a_server.py), registered as <namespace>/<group>/<agent>. Every
# other agent stays an in-process call.
SLIM_NAMESPACE = "agntcy"
SLIM_GROUP = "travel"


def slim_agents() -> set[str]:
    raw = os.getenv("TRAVEL_SLIM_AGENTS", "")
    return {part.strip() for part in raw.split(",") if part.strip()}


def build_local_client(name: str) -> LocalFunctionClient:
    """The in-process client for one agent, whatever TRAVEL_SLIM_AGENTS says.
    a2a_server.py serves this, so a served agent never calls itself over SLIM."""
    return _BUILDERS[name]()


def _build_client(name: str):
    if name in slim_agents():
        from subagent_client import SlimSubagentClient

        return SlimSubagentClient(
            identity=f"{SLIM_NAMESPACE}/{SLIM_GROUP}/{name}",
            slim_url=os.getenv("SLIM_URL", "http://localhost:46357"),
            shared_secret=os.getenv("SLIM_SHARED_SECRET", ""),
        )
    return build_local_client(name)


def get_client(name: str) -> LocalFunctionClient:
    """Get (and lazily build) the client for one subagent by name."""
    if name not in _clients_cache:
        try:
            _clients_cache[name] = _build_client(name)
        except Exception as exc:
            # Wrap the *build* failure the same way SubagentClient.call
            # wraps a *call* failure, so a broken/missing subagent import
            # degrades to one clear error message instead of crashing
            # orchestrator startup.
            #
            # NOTE: `exc` itself can't be referenced inside the closure
            # below -- Python deletes an `except ... as exc:` binding as
            # soon as the except block ends, so capture the message into
            # a plain variable first, which the closure CAN still see.
            error_message = str(exc)

            class _BrokenClient:
                async def call(self, task: str) -> str:
                    return f"[{name} unavailable] {error_message}"

            _clients_cache[name] = _BrokenClient()
    return _clients_cache[name]
