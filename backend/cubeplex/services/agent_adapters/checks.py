"""Read-only external capability checks. Never submit a run or return raw errors."""

import asyncio
import json
import re
from datetime import UTC, datetime
from typing import Any

import httpx

from cubeplex.utils.time import utc_isoformat

from . import a2a, dify, hermes
from .network import apply_auth, connection_client
from .wire import Run, document


def _card_values(values: Any, *, skills: bool = False) -> list[str]:
    if not isinstance(values, list):
        return []
    result: list[str] = []
    pattern = r"[\w.+-]{1,128}" if skills else r"[\w.+*-]{1,64}/[\w.+*-]{1,64}"
    for item in values:
        if skills:
            item = item.get("id") if isinstance(item, dict) else None
        if isinstance(item, str) and re.fullmatch(pattern, item) and item not in result:
            result.append(item)
            if len(result) == 50:
                break
    return result


async def inspect_capabilities(
    client: httpx.AsyncClient, kind: str, profile: str | None = None
) -> dict[str, Any]:
    if kind == "hermes":
        info = await document(client, "v1/capabilities")
        if hermes.supports(info, Run("", "", profile=profile)):
            result = {"run_submission": True, "run_status": True}
            if profile:
                result["profile_verified"] = (
                    info.get("profile", info.get("profile_name")) == profile
                )
            return result
    elif kind == "a2a":
        info = await document(client, ".well-known/agent-card.json")
        if a2a.supports(info, str(client.base_url)):
            return {
                "agent_card": True,
                "matching_interface": True,
                "a2a": {
                    "skills": _card_values(info.get("skills"), skills=True),
                    "inputs": _card_values(info.get("defaultInputModes")),
                    "outputs": _card_values(info.get("defaultOutputModes")),
                },
            }
    elif kind in dify.MODES:
        info = await document(client, "info")
        if not dify.supports(info, kind):
            if kind == "agent":
                if info.get("mode") == "agent-chat":
                    raise AgentDiscoveryError("legacyAgent")
                raise AgentDiscoveryError("agentModeMismatch")
            raise ValueError
        parameters = await document(client, "parameters")
        fields = parameters["user_input_form"]
        if not isinstance(fields, list):
            raise ValueError
        form = []
        seen: set[str] = set()
        for field in fields:
            if not isinstance(field, dict) or len(field) != 1:
                raise ValueError
            name, spec = next(iter(field.items()))
            if not isinstance(spec, dict) or not isinstance(spec.get("variable"), str):
                raise ValueError
            if kind == "agent":
                variable = spec["variable"]
                if not variable.strip() or variable in seen or not name:
                    raise ValueError
                seen.add(variable)
                form.append(field)
            else:
                keys = ("variable", "label", "required", "max_length", "options")
                form.append({name: {k: spec[k] for k in keys if k in spec}})
        capabilities: dict[str, Any] = {"mode": dify.MODES[kind], "user_input_form": form}
        if kind == "agent":
            for key in (
                "opening_statement",
                "suggested_questions",
                "file_upload",
                "system_parameters",
            ):
                if key in parameters:
                    capabilities[key] = parameters[key]
        return capabilities
    raise ValueError


class AgentDiscoveryError(ValueError):
    pass


async def check_connection(
    settings: dict[str, Any], token: str, revision: int, value_revision: int
) -> dict[str, Any]:
    async def authorize(request: httpx.Request) -> None:
        if request.method != "GET":
            raise PermissionError
        apply_auth(request, settings["kind"], token)

    result: dict[str, Any] = {
        "revision": revision,
        "value_revision": value_revision,
        "reachable": False,
        "capabilities": {},
        "error": None,
    }
    try:
        timeout = settings["timeout_seconds"]
        async with asyncio.timeout(min(timeout, 30)):
            async with await connection_client(
                settings["endpoint"], settings["ca_pem"], timeout, authorize
            ) as client:
                capabilities = await inspect_capabilities(
                    client, settings["kind"], settings.get("remote_profile")
                )
                if token and token in json.dumps(capabilities, ensure_ascii=False):
                    raise ValueError
                result.update(reachable=True, capabilities=capabilities)
    except AgentDiscoveryError as exc:
        result.update(reachable=True, error=str(exc))
    except PermissionError:
        result["error"] = "forbidden_address"
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        result.update(
            reachable=True,
            error="authentication_failed"
            if code in (401, 403)
            else "redirect_refused"
            if 300 <= code < 400
            else "agentUnavailable"
            if settings["kind"] == "agent"
            else "http_error",
        )
    except (httpx.HTTPError, OSError, TimeoutError):
        result["error"] = "connection_failed"
    except (ValueError, KeyError, TypeError, RecursionError, AttributeError):
        error = "agentUnavailable" if settings["kind"] == "agent" else "incompatible"
        result.update(reachable=True, error=error)
    result["checked_at"] = utc_isoformat(datetime.now(UTC))
    return result
