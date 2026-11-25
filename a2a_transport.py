"""Text-only A2A JSON-RPC transport for the orchestrator's subagent interface."""

import asyncio
import logging

from subagent_client import SubagentClient
from agent_result import AgentResult, Status

logger = logging.getLogger(__name__)


class A2ASubagentClient(SubagentClient):
    def __init__(self, url: str, timeout: float = 60):
        self._url = url
        self._timeout = timeout

    async def call(self, task: str) -> str:
        try:
            from a2a.client import ClientConfig, create_client
            from a2a.helpers import get_artifact_text, get_message_text, new_text_message
            from a2a.types import Role, SendMessageRequest, TaskState
            from httpx import AsyncClient

            async with asyncio.timeout(self._timeout):
                async with AsyncClient(timeout=self._timeout, trust_env=False) as http:
                    config = ClientConfig(
                        httpx_client=http,
                        streaming=False,
                        supported_protocol_bindings=["JSONRPC"],
                    )
                    client = await create_client(self._url, client_config=config)
                    message = new_text_message(task, role=Role.ROLE_USER)
                    async for response in client.send_message(SendMessageRequest(message=message)):
                        if response.HasField("message"):
                            reply = response.message
                            text = get_message_text(reply)
                            if text.strip() and "travel_result" in reply.metadata:
                                return AgentResult.from_metadata(text, reply.metadata["travel_result"])
                        elif response.HasField("task"):
                            result = response.task
                            state = result.status.state
                            if state != TaskState.TASK_STATE_COMPLETED:
                                status = TaskState.Name(state).removeprefix("TASK_STATE_")
                                return f"[subagent error] A2A task ended in state {status}."
                            text = "\n".join(
                                get_artifact_text(artifact) for artifact in result.artifacts
                            ).strip() or get_message_text(result.status.message)
                        else:
                            continue
                        if text.strip():
                            return text
        except ImportError:
            return AgentResult("Install the A2A SDK to enable this service.", Status.UNAVAILABLE)
        except TimeoutError:
            return AgentResult("A2A request timed out.", Status.UNAVAILABLE)
        except Exception as exc:
            logger.warning("A2A request failed: %s", type(exc).__name__)
            return AgentResult("A2A service did not return a valid response.", Status.UNAVAILABLE)
        return AgentResult("A2A service returned no text.", Status.UNAVAILABLE)
