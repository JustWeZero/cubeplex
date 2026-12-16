from typing import Any


def supports(info: dict[str, Any], base: str) -> bool:
    return any(
        interface.get("protocolBinding") == "HTTP+JSON"
        and interface.get("protocolVersion") == "1.0"
        and str(interface.get("url", "")).rstrip("/") == base.rstrip("/")
        for interface in info.get("supportedInterfaces", [])
    )
