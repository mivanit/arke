"""Prevent false positives in the credential-free native acceptance script."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.native_mcp import DelegationModel, child_result


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_script_requires_actual_tool_results(harness: str) -> None:
    model = DelegationModel("nonce")
    try:
        body: dict[str, Any] = (
            {
                "messages": [{"role": "user", "content": "nonce"}],
                "tools": [
                    {"name": "mcp__arke_agents__request_agent"},
                    {"name": "mcp__arke_agents__inspect_child"},
                    {"name": "mcp__arke__arke_send"},
                ],
            }
            if harness == "claude"
            else {"input": [{"role": "user", "content": "nonce"}]}
        )

        def result(call: str, value: Any) -> None:
            wrapped = json.dumps(
                {"content": [{"type": "text", "text": json.dumps(value)}]}
            )
            if harness == "claude":
                body["messages"].append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": call,
                                "content": wrapped,
                            }
                        ],
                    }
                )
            else:
                body["input"].append(
                    {
                        "type": "custom_tool_call_output",
                        "call_id": call,
                        "output": wrapped,
                    }
                )

        def action_id() -> str:
            action = model.next_action(body)
            assert action is not None
            return action["id"]

        child = {"id": "generated-child", "parent_id": "parent", "name": "nonce"}
        assert action_id() == "create_child"
        assert not model.finished and model.child is None
        result("create_child", child)
        assert action_id() == "retry_child"
        result("retry_child", child)
        assert action_id() == "inspect_child"
        result("inspect_child", child)
        assert action_id() == "deny_bus"
        result("deny_bus", {"error": "Denied by owner"})
        assert action_id() == "allow_bus"
        result("allow_bus", {"id": 42})
        assert model.next_action(body) is None and model.finished
        assert model.child == child["id"]
        with pytest.raises(ValueError):
            child_result("tool invocation was advertised but returned no child")
    finally:
        # This unit test never starts the scripted provider thread.
        model.server.server_close()
