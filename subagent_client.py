"""
subagent_client.py -- transport-agnostic interface for calling a subagent.

Same principle used throughout this project (get_exchange_rate's direct-REST-
call-today, MCP-wrapper-later design): the orchestrator's routing/sequencing/
assembly logic should not need to change depending on *how* a subagent is
reached. Only this layer changes.

Two implementations today:

  LocalFunctionClient -- calls a subagent's existing Python callable
      directly (build_agent()/answer(), or Flights' plain dict spec).
      This is what actually runs right now, since every subagent in the
      repo currently lives as a plain Python function, not a separately
      running service.

  SlimSubagentClient -- SLIM/A2A transport (slima2a). Calls an agent
      running as its own A2A server (a2a_server.py) through a SLIM node
      (slim_node.py). Used for the agents named in TRAVEL_SLIM_AGENTS.

Both implement the same tiny interface: `await client.call(task: str) -> str`.
The orchestrator only ever talks to that interface -- never to a transport
directly -- so swapping Local -> Slim for one subagent, or all of them,
is a one-line change in orchestrator_config.py, not a rewrite.
"""

import asyncio
import inspect
import os
from abc import ABC, abstractmethod
from typing import Callable

# Output ceiling for every dict-spec subagent, passed to get_chat_model by
# orchestrator_config. It belongs to the orchestrator, not to each agent: a
# bare model string leaves the provider's default (16384 for most) in place,
# and on a free-tier OpenRouter key the affordable max_tokens shrinks with
# remaining credit, so the slot worked until spend crossed a threshold and
# then died with "requested up to 16384 tokens, but can only afford 16382".
# Generous for this system -- every subagent is asked for a short
# itinerary-ready message. Raise it with TRAVEL_UI_MAX_TOKENS if needed.
DEFAULT_MAX_TOKENS = int(os.getenv("TRAVEL_UI_MAX_TOKENS", "2048"))


class SubagentClient(ABC):
    """Anything the orchestrator can send one task string to and get one
    self-contained message back from, regardless of transport."""

    @abstractmethod
    async def call(self, task: str) -> str:
        """Send one task string, return one self-contained message.

        Must never raise for an ordinary subagent failure -- subagents in
        this repo already follow a 'never raise, return a message
        describing the problem' contract; a transport-level failure here
        (SLIM unreachable, subagent process down) should be caught and
        turned into a similarly plain-text problem description, not an
        exception the orchestrator has to catch everywhere it calls a
        subagent.
        """
        raise NotImplementedError


class LocalFunctionClient(SubagentClient):
    """Wraps a subagent that already lives as a Python callable in this repo.

    Covers both conventions found across the group's branches:
      - build_agent()/answer(task) style (Destination, Money & Customs)
      - a plain dict spec (Flights' `flights_subagent = {...}`) -- see
        `from_dict_spec()` below for that case, until/unless Flights is
        aligned to the callable convention like everyone else (open
        decision -- see ORCHESTRATOR_DESIGN.md).
    """

    def __init__(self, answer_fn: Callable[[str], str]):
        self._answer_fn = answer_fn

    @classmethod
    def from_dict_spec(cls, spec: dict, model, *, max_model_calls: int | None = None):
        """Build a LocalFunctionClient from a plain subagent spec dict
        (Flights' current shape: {"name", "description", "system_prompt",
        "tools"}), by constructing a deep agent from it on the fly.

        Args:
            spec: the subagent's own dict.
            model: the chat model to run it on, from llm_config.get_chat_model.
                Which model a slot runs on is a deployment decision -- it
                depends on this system's budget, latency and determinism
                needs, not on the agent -- so the orchestrator sets it without
                editing the agent's file. Passed from orchestrator_config.

        TODO: this is a stopgap specifically for Flights' current dict
        contract. If the group decides to align Flights to expose its own
        build_agent()/answer() like every other subagent, this method
        becomes unnecessary and Flights can be wrapped the normal way.
        """
        from deepagents import create_deep_agent
        from langchain.agents.middleware import ModelCallLimitMiddleware

        middleware = []
        if max_model_calls is not None:
            middleware.append(
                ModelCallLimitMiddleware(run_limit=max_model_calls, exit_behavior="error")
            )

        agent = create_deep_agent(
            model=model,
            tools=spec["tools"],
            system_prompt=spec["system_prompt"],
            middleware=middleware,
        )

        def _answer(task: str) -> str:
            result = agent.invoke({"messages": [{"role": "user", "content": task}]})
            message = result["messages"][-1]
            content = getattr(message, "content", message)
            return content if isinstance(content, str) else str(content)

        return cls(_answer)

    async def call(self, task: str) -> str:
        try:
            # A subagent's answer() may be a native coroutine function or an
            # ordinary blocking function. Await the first directly, and push
            # the second to a worker thread so a slow subagent doesn't stall
            # the event loop.
            #
            # The coroutine branch is not just a tidiness fix: wrapping an
            # async answer() in asyncio.run() raises RuntimeError when a loop
            # is already running, which is always true here.
            if inspect.iscoroutinefunction(self._answer_fn):
                return await self._answer_fn(task)
            return await asyncio.to_thread(self._answer_fn, task)
        except Exception as exc:  # a transport-agnostic client never raises
            message = str(exc)
            if getattr(exc, "status_code", None) == 402 or "requires more credits, or fewer max_tokens" in message:
                message = "The model provider rejected the request because of its credit or output limit."
            return f"[subagent error] {message}"


# One SLIM connection per process, shared by every SlimSubagentClient.
# slim_bindings initializes a single global service, so connecting once per
# agent would fail on the second one.
_slim_connection = None
_slim_lock: asyncio.Lock | None = None


async def _get_slim_connection(slim_url: str, secret: str):
    """(local_app, conn_id) for this process, connecting on first use."""
    global _slim_connection, _slim_lock
    if _slim_lock is None:
        _slim_lock = asyncio.Lock()
    async with _slim_lock:
        if _slim_connection is None:
            from slima2a import setup_slim_client

            # A unique name per process, so the UI and a command-line run can
            # both be connected at once without taking each other's replies.
            _, local_app, _, conn_id = await asyncio.wait_for(
                setup_slim_client(
                    namespace="agntcy", group="travel", name=f"orchestrator-{os.getpid()}",
                    slim_url=slim_url, secret=secret,
                ),
                timeout=SLIM_CONNECT_TIMEOUT,
            )
            _slim_connection = (local_app, conn_id)
        return _slim_connection


SLIM_CONNECT_TIMEOUT = float(os.getenv("SLIM_CONNECT_TIMEOUT", "15"))
# A real agent on a local model can take minutes; this only stops a call to an
# agent that is not running from waiting forever.
SLIM_CALL_TIMEOUT = float(os.getenv("SLIM_CALL_TIMEOUT", "900"))


class SlimSubagentClient(SubagentClient):
    """Calls one agent running as its own A2A server (a2a_server.py) over SLIM.

    Needs a SLIM node at `slim_url` (slim_node.py), the agent served under
    `identity` (e.g. "agntcy/travel/flights"), and the same shared secret
    (32+ characters) on both sides. Chosen per agent by TRAVEL_SLIM_AGENTS in
    orchestrator_config.py.
    """

    def __init__(self, identity: str, slim_url: str, shared_secret: str):
        self.identity = identity
        self.slim_url = slim_url
        self.shared_secret = shared_secret
        self._client = None  # built lazily on first call

    async def _ensure_client(self):
        if self._client is not None:
            return self._client
        if len(self.shared_secret) < 32:
            raise RuntimeError("SLIM_SHARED_SECRET must be set to the same 32+ character value as the agent's.")

        from a2a.client import minimal_agent_card
        from slima2a.client_transport import ClientConfig, MultiAgentClientFactory, slimrpc_channel_factory

        try:
            local_app, conn_id = await _get_slim_connection(self.slim_url, self.shared_secret)
        except asyncio.TimeoutError:
            raise RuntimeError(f"no SLIM node answered at {self.slim_url}. Start it with: python slim_node.py") from None
        config = ClientConfig(
            supported_protocol_bindings=["slimrpc"],
            streaming=False,
            slimrpc_channel_factory=slimrpc_channel_factory(local_app, conn_id),
        )
        card = minimal_agent_card(self.identity, ["slimrpc"])
        self._client = MultiAgentClientFactory(config).create(card=card)
        return self._client

    async def _send(self, task: str) -> str:
        from a2a.helpers import get_stream_response_text, new_text_message
        from a2a.types.a2a_pb2 import Role, SendMessageRequest

        client = await self._ensure_client()
        request = SendMessageRequest(message=new_text_message(task, role=Role.ROLE_USER))
        texts = []
        async for response in client.send_message(request=request):
            text = get_stream_response_text(response)
            if text:
                texts.append(text)
        return "\n".join(texts) or "[subagent error] the agent sent back an empty reply."

    async def call(self, task: str) -> str:
        try:
            return await asyncio.wait_for(self._send(task), timeout=SLIM_CALL_TIMEOUT)
        except asyncio.TimeoutError:
            return (f"[subagent unreachable over SLIM] {self.identity} did not answer within "
                    f"{SLIM_CALL_TIMEOUT:.0f}s. Is it running? python a2a_server.py {self.identity.rsplit('/', 1)[-1]}")
        except Exception as exc:
            return f"[subagent unreachable over SLIM] {exc}"
