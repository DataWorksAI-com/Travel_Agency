"""Serve one of this repo's agents as its own A2A server over SLIM.

The agent runs exactly as it does in-process (orchestrator_config builds it the
same way, on the same model settings); this file only puts an A2A front on it
and registers it on a SLIM node under agntcy/travel/<agent>.

    .venv\\Scripts\\python slim_node.py              # once, in its own terminal
    .venv\\Scripts\\python a2a_server.py flights     # one terminal per agent

Then set TRAVEL_SLIM_AGENTS=flights in .env, and the orchestrator reaches that
agent over SLIM instead of calling it in-process (orchestrator_config.get_client).

Needs SLIM_SHARED_SECRET (32+ characters, the same value on every process) and,
optionally, SLIM_URL (default http://localhost:46357).
"""

import argparse
import asyncio
import os
import sys

import truststore

truststore.inject_into_ssl()  # see app.py: Python must trust the network's HTTPS certificate

import slim_bindings
from a2a.helpers import new_text_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore
from a2a.types.a2a_pb2 import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
from dotenv import load_dotenv
from slima2a import setup_slim_client
from slima2a.handler import SRPCHandler
from slima2a.types.v1.a2a_pb2_slimrpc import add_A2AServiceServicer_to_server

load_dotenv()

from orchestrator_config import SLIM_GROUP, SLIM_NAMESPACE, build_local_client  # noqa: E402

DESCRIPTIONS = {
    "destination": "Destination guidance: best months to visit, weather, holidays and places to see.",
    "flights": "One-way flight prices between two airports for a departure date and an optional budget.",
    "money_customs": "Currency, exchange rates, costs and customs or entry rules for a destination.",
}


class LocalAgentExecutor(AgentExecutor):
    """Answers each A2A message with one text message from the local agent."""

    def __init__(self, name: str):
        self.name = name
        self.client = build_local_client(name)

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.get_user_input()
        print(f"[{self.name}] task: {task[:120]!r}", flush=True)
        # client.call never raises: an agent failure comes back as text, which
        # the orchestrator already knows how to report.
        reply = await self.client.call(task)
        print(f"[{self.name}] replied ({len(reply)} chars)", flush=True)
        await event_queue.enqueue_event(
            new_text_message(reply, context_id=context.context_id, task_id=context.task_id)
        )

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError("This agent answers in one step; there is nothing to cancel.")


def agent_card(name: str) -> AgentCard:
    identity = f"{SLIM_NAMESPACE}/{SLIM_GROUP}/{name}"
    return AgentCard(
        name=f"Travel Agent: {name}",
        description=DESCRIPTIONS[name],
        version="1.0.0",
        supported_interfaces=[AgentInterface(url=identity, protocol_binding="slimrpc", protocol_version="1.0")],
        capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[AgentSkill(id=name, name=name, description=DESCRIPTIONS[name], tags=["travel"])],
    )


async def serve(name: str) -> None:
    secret = os.getenv("SLIM_SHARED_SECRET", "")
    if len(secret) < 32:
        sys.exit("Set SLIM_SHARED_SECRET in .env to the same 32+ character value on every process.")
    slim_url = os.getenv("SLIM_URL", "http://localhost:46357")

    _, local_app, local_name, conn_id = await setup_slim_client(
        namespace=SLIM_NAMESPACE, group=SLIM_GROUP, name=name, slim_url=slim_url, secret=secret,
    )
    card = agent_card(name)
    handler = DefaultRequestHandler(
        agent_executor=LocalAgentExecutor(name), task_store=InMemoryTaskStore(), agent_card=card,
    )
    server = slim_bindings.Server.new_with_connection(local_app, local_name, conn_id)
    add_A2AServiceServicer_to_server(SRPCHandler(card, handler), server)
    print(f"A2A agent {SLIM_NAMESPACE}/{SLIM_GROUP}/{name} is up on SLIM at {slim_url}.", flush=True)
    await server.serve_async()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("agent", choices=sorted(DESCRIPTIONS))
    try:
        asyncio.run(serve(parser.parse_args().agent))
    except KeyboardInterrupt:
        pass
