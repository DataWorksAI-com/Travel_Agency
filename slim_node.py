"""A local SLIM node, for running agents as separate A2A services on one machine.

SLIM is the message layer the agents talk over: each A2A server and the
orchestrator connect to this node and address one another by a SLIM name such
as agntcy/travel/flights. Nothing here is specific to this project.

Run it first, in its own terminal, and leave it running:

    .venv\\Scripts\\python slim_node.py

It listens on SLIM_NODE_ENDPOINT (default 127.0.0.1:46357, the address the
agents' default SLIM_URL points at). Insecure (no TLS) and bound to localhost:
for one machine only. To let a teammate's agent reach it, bind 0.0.0.0 and
put TLS in front of it first.
"""

import asyncio
import os

import slim_bindings
from dotenv import load_dotenv
from slima2a import initialize_slim_service

load_dotenv()
ENDPOINT = os.getenv("SLIM_NODE_ENDPOINT", "127.0.0.1:46357")


async def main() -> None:
    service = await initialize_slim_service(log_level=os.getenv("SLIM_LOG_LEVEL", "info"))
    await service.run_server_async(slim_bindings.new_insecure_server_config(ENDPOINT))
    print(f"SLIM node listening on {ENDPOINT}. Ctrl+C to stop.", flush=True)
    await asyncio.Event().wait()  # run_server_async returns once listening


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
