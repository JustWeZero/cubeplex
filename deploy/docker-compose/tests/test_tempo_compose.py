"""docker compose config contracts for the Tempo overlay."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

COMPOSE_DIR = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(shutil.which("docker") is None, reason="docker not on PATH")

_DUMMY_ENV = {
    "COMPOSE_DISABLE_ENV_FILE": "true",
    "POSTGRES_PASSWORD": "pg-password-generated",
    "BROKER_PASSWORD": "generated-broker-password",
    "SETUP_KEY_SHA256": "a" * 64,
    "REDIS_PASSWORD": "redis-password-generated",
    "RUSTFS_SECRET_KEY": "rustfs-secret-generated",
    "BACKEND_TAG": "v0.7.2",
    "FRONTEND_TAG": "v0.7.2",
}


def _compose_config(*files: str) -> dict[str, Any]:
    args = ["docker", "compose", "--project-directory", str(COMPOSE_DIR)]
    for name in files:
        args.extend(["-f", str(COMPOSE_DIR / name)])
    args.extend(["config", "--format", "json"])
    proc = subprocess.run(
        args,
        capture_output=True,
        text=True,
        env={**os.environ, **_DUMMY_ENV},
        check=False,
    )
    if proc.returncode != 0:
        pytest.fail(f"docker compose config failed:\n{proc.stderr or proc.stdout}")
    parsed = json.loads(proc.stdout)
    assert isinstance(parsed, dict)
    return parsed


def _service_env(service: dict[str, Any]) -> dict[str, str]:
    raw = service.get("environment") or {}
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    env: dict[str, str] = {}
    for item in raw:
        key, _, value = str(item).partition("=")
        env[key] = value
    return env


def _network_names(service: dict[str, Any]) -> set[str]:
    networks = service.get("networks") or {}
    if isinstance(networks, dict):
        return set(networks)
    return {str(name) for name in networks}


@pytest.mark.skipif(shutil.which("bash") is None, reason="installer needs bash")
def test_preparation_preserves_the_setup_key_and_broker_password(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("REDIS_PASSWORD=existing\n")
    installer = tmp_path / "scripts"
    installer.mkdir()
    shutil.copy(COMPOSE_DIR / "scripts/prepare.sh", installer)
    cmd = ["bash", "scripts/prepare.sh"]
    result = subprocess.run(cmd, cwd=tmp_path, capture_output=True, check=True)
    key = (tmp_path / ".setup-key").read_bytes().strip()
    settings = (tmp_path / ".env").read_text()
    assert len(key) == 64 and key not in result.stdout + result.stderr
    assert f"SETUP_KEY_SHA256={hashlib.sha256(key).hexdigest()}" in settings
    assert "BROKER_PASSWORD=" in settings and "REDIS_PASSWORD=existing" in settings
    (tmp_path / ".setup-key").unlink()
    subprocess.run(cmd, cwd=tmp_path, check=True)
    assert not (tmp_path / ".setup-key").exists() and (tmp_path / ".env").read_text() == settings


def test_overlay_adds_internal_tempo_and_wires_backend() -> None:
    cfg = _compose_config("compose.yaml", "compose.tempo.yaml")
    services = cfg["services"]
    assert "tempo" in services
    tempo = services["tempo"]
    assert _network_names(tempo) == {"tracing"}
    assert not tempo.get("ports")
    assert cfg.get("networks", {}).get("tracing", {}).get("internal") is True

    backend_env = _service_env(services["backend"])
    assert backend_env["CUBEPLEX_TRACING__OTLP__ENDPOINT"] == ("http://tempo:4318/v1/traces")
    assert backend_env["CUBEPLEX_TRACING__JSONL__ENABLED"] == "false"
    assert "tracing" in _network_names(services["backend"])
    assert "default" in _network_names(services["backend"])
    assert "tracing" not in _network_names(services["frontend"])
    assert "tracing" not in _network_names(services["opensandbox-server"])


def test_base_compose_has_no_tempo_or_tracing_env() -> None:
    cfg = _compose_config("compose.yaml")
    services = cfg["services"]
    assert "tempo" not in services
    backend_env = _service_env(services["backend"])
    tracing_keys = [k for k in backend_env if k.startswith("CUBEPLEX_TRACING__")]
    assert tracing_keys == []


def test_model_overrides_reach_all_processes_only_when_set(monkeypatch: pytest.MonkeyPatch) -> None:
    overrides = {
        "CUBEPLEX_MULTI_AGENT__ALLOWED_MODEL_BASE_URLS": '["https://model.intra:8443/v1"]',
        "CUBEPLEX_MULTI_AGENT__CA_FILE": "/etc/cubeplex/intranet-ca.pem",
        "CUBEPLEX_MULTI_AGENT__MODEL_READ_TIMEOUT_SECONDS": "660",
        "CUBEPLEX_MULTI_AGENT__ATTEMPT_TIMEOUT_SECONDS": "1200",
    }
    roles = ("backend", "dispatcher", "interactive", "worker")
    for key in overrides:
        monkeypatch.delenv(key, raising=False)
    services = _compose_config("compose.yaml")["services"]
    for role in roles:
        assert all(services[role]["environment"].get(key) is None for key in overrides)

    for key, value in overrides.items():
        monkeypatch.setenv(key, value)
    services = _compose_config("compose.yaml", "compose.tempo.yaml")["services"]
    for role in roles:
        assert overrides.items() <= _service_env(services[role]).items()


@pytest.mark.parametrize(("override", "seconds"), [(None, 1320), ("3600", 3600)])
def test_worker_shutdown_budget_reaches_celery_and_docker(
    monkeypatch: pytest.MonkeyPatch, override: str | None, seconds: int
) -> None:
    monkeypatch.setenv("CUBEPLEX_MULTI_AGENT__ATTEMPT_TIMEOUT_SECONDS", "1200")
    if override:
        monkeypatch.setenv("WORKER_STOP_GRACE_SECONDS", override)
    else:
        monkeypatch.delenv("WORKER_STOP_GRACE_SECONDS", raising=False)
    services = _compose_config("compose.yaml")["services"]
    for role in ("dispatcher", "interactive", "worker"):
        service = services[role]
        assert _service_env(service).get("CUBEPLEX_MULTI_AGENT__STOP_GRACE_SECONDS") == str(seconds)
        assert service["stop_grace_period"] == ("1h0m0s" if override else "22m0s")


def test_private_ca_is_optional_and_preserves_runtime_config() -> None:
    base = _compose_config("compose.yaml")["services"]
    secured = _compose_config("compose.yaml", "compose.ca.yaml")["services"]
    for role in ("backend", "dispatcher", "interactive", "worker"):
        existing = {v["target"] for v in base[role]["volumes"]}
        volumes = {v["target"]: v for v in secured[role]["volumes"]}
        assert volumes.keys() - existing == {"/etc/cubeplex/intranet-ca.pem"}
        assert existing <= volumes.keys()
        mount = volumes["/etc/cubeplex/intranet-ca.pem"]
        assert mount["read_only"] and not mount.get("bind", {}).get("create_host_path")
        assert Path(mount["source"]).name == "intranet-ca.pem"


def test_workers_default_to_a_separate_broker_and_isolate_interactive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("COMPOSE_PROFILES", raising=False)
    services = _compose_config("compose.yaml")["services"]
    assert _service_env(services["backend"])["CUBEPLEX_AUTH__SETUP_KEY_SHA256"] == "a" * 64
    assert not services["broker"].get("ports")
    assert services["broker"]["volumes"] != services["redis"]["volumes"]
    for name in ("backend", "dispatcher", "interactive", "worker"):
        assert "@broker:" in _service_env(services[name])["CUBEPLEX_MULTI_AGENT__BROKER_URL"]
    for role in ("dispatcher", "worker", "interactive"):
        service = services[role]
        assert service["image"] == services["backend"]["image"]
        assert service["healthcheck"]["test"] != services["backend"]["healthcheck"]["test"]
    assert "interactive,flow.interactive,host.interactive" in services["interactive"]["command"]
    queues = "agent,external,background,maintenance,flow.agent,flow.external,host.agent"
    assert queues in services["worker"]["command"]


@pytest.mark.parametrize("seconds", [None, "1800"])
def test_frontend_preview_timeout(seconds: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    key = "CUBEPLEX_AGENT_PREVIEW_TIMEOUT_SECONDS"
    if seconds is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, seconds)
    services = _compose_config("compose.yaml")["services"]
    assert _service_env(services["frontend"])[key] == (seconds or "1260")
    assert key not in _service_env(services["backend"])
