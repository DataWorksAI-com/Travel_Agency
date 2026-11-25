"""Agent status carried alongside the existing itinerary-ready text."""

import json
from enum import StrEnum


class Status(StrEnum):
    OK = "ok"
    PARTIAL = "partial"
    NEEDS_INPUT = "needs_input"
    NO_DATA = "no_data"
    AUTH_ERROR = "auth_error"
    UPSTREAM_ERROR = "upstream_error"
    UNAVAILABLE = "unavailable"


class AgentResult(str):
    """A printable reply with a machine-readable outcome."""

    def __new__(cls, text: str, status: Status, fields: dict[str, Status] | None = None):
        reply = super().__new__(cls, text)
        reply.status = status
        reply.fields = dict(fields or {})
        return reply

    def metadata(self) -> dict:
        return {"status": self.status.value, "fields": {name: status.value for name, status in self.fields.items()}}

    @classmethod
    def from_metadata(cls, text: str, metadata) -> str:
        try:
            status = Status(metadata["status"])
            fields = {name: Status(value) for name, value in metadata["fields"].items()}
        except (KeyError, TypeError, ValueError, AttributeError):
            return text
        return cls(text, status, fields)


def tool_payload(content) -> dict:
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return {}
    return content if isinstance(content, dict) else {}
