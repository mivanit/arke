"""Native harness adapters; no web server or bus required."""

from .base import Adapter, Event, Launch, SubscriptionRequired, Turn

__all__ = ["Adapter", "Event", "Launch", "SubscriptionRequired", "Turn", "adapter"]


def adapter(
    launch: Launch, *, external_sandbox: bool = False, service_tools: bool = False
) -> Adapter:
    """Open a native adapter in this process.

    Only set external_sandbox when the caller already isolated this process.
    Runner supplies it to container workers; launch profiles cannot set it.
    """
    if launch.runner != "local":
        raise ValueError("use arke.runner.Runner for container execution")
    if launch.native_home is not None:
        raise ValueError("native_home is supported only for container profiles")
    if launch.harness == "claude":
        from .claude import Claude

        return Claude(launch, service_tools=service_tools)
    if launch.harness == "codex":
        from .codex import Codex

        return Codex(
            launch, external_sandbox=external_sandbox, service_tools=service_tools
        )
    raise ValueError(f"unsupported harness: {launch.harness}")
