"""Compatibility entry point for the standalone Flights A2A service."""

from agent_a2a import create_app as create_agent_app, main


def create_app(url, client=None):
    return create_agent_app("flights", url, client)


if __name__ == "__main__":
    main(default_slot="flights")
