from typing import Any


def supports(info: dict[str, Any], kind: str) -> bool:
    modes = {"workflow": "workflow", "chatflow": "advanced-chat", "agent": "agent-chat"}
    return kind in modes and info.get("mode") == modes[kind]
