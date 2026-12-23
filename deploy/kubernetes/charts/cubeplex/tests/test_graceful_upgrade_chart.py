"""helm template contracts for non-blocking graceful rolling upgrades."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

CHART_DIR = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm not on PATH")

_STUB_VALUES: dict[str, Any] = {
    "opensandbox": {"enabled": False},
    "backend": {
        "sandbox": {
            "cubepod": {"base_url": "http://cubepod-gateway:8080"},
        },
        "secrets": {
            "auth": {
                "jwt_secret": "a" * 64,
                "csrf_secret": "b" * 64,
                "vault_key": "c" * 44,
            },
            "sandbox": {
                "domain": "opensandbox.example.svc.cluster.local:80",
                "api_key": "sandbox-api-key-generated",
            },
            "llm": {
                "model_presets": {
                    "tiers": {
                        "pro": {
                            "enabled": True,
                            "primary": "openai/gpt-5.6-terra",
                            "fallbacks": [],
                        }
                    },
                    "default_preset": "pro",
                },
                "providers": {},
            },
        },
    },
    "postgres": {"auth": {"password": "pg-password-generated"}},
    "redis": {"auth": {"password": "redis-password-generated"}},
    "rustfs": {"auth": {"secretKey": "rustfs-secret-generated"}},
}


def _deep_merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in extra.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def _chart_for_template(tmp_path: Path) -> Path:
    dest = tmp_path / "cubeplex"
    dest.mkdir()
    shutil.copy(CHART_DIR / "Chart.yaml", dest / "Chart.yaml")
    shutil.copy(CHART_DIR / "values.yaml", dest / "values.yaml")
    shutil.copytree(CHART_DIR / "templates", dest / "templates")
    files_dir = CHART_DIR / "files"
    if files_dir.is_dir():
        shutil.copytree(files_dir, dest / "files")
    chart = yaml.safe_load((dest / "Chart.yaml").read_text())
    chart.pop("dependencies", None)
    (dest / "Chart.yaml").write_text(yaml.safe_dump(chart, sort_keys=False))
    return dest


def _helm_template(tmp_path: Path, extra: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    chart = _chart_for_template(tmp_path)
    values = yaml.dump(_deep_merge(_STUB_VALUES, extra or {}), sort_keys=False)
    proc = subprocess.run(
        [
            "helm",
            "template",
            "cubeplex",
            str(chart),
            "-f",
            str(chart / "values.yaml"),
            "-f",
            "-",
        ],
        input=values,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        pytest.fail(f"helm template failed:\n{proc.stderr or proc.stdout}")
    return [doc for doc in yaml.safe_load_all(proc.stdout) if doc]


def _deployment(docs: list[dict[str, Any]], component: str) -> dict[str, Any]:
    for doc in docs:
        if doc.get("kind") != "Deployment":
            continue
        labels = (doc.get("metadata") or {}).get("labels") or {}
        if labels.get("app.kubernetes.io/component") == component:
            return doc
    pytest.fail(f"Deployment for component={component!r} not found")


def _backend_config(docs: list[dict[str, Any]]) -> dict[str, Any]:
    for doc in docs:
        if doc.get("kind") == "ConfigMap" and (doc.get("metadata") or {}).get("name", "").endswith(
            "-backend-config"
        ):
            raw = (doc.get("data") or {})["config.production.local.yaml"]
            return yaml.safe_load(raw)
    pytest.fail("Backend ConfigMap not found")


def test_backend_defaults_configure_long_drain_and_rolling_surge(tmp_path: Path) -> None:
    docs = _helm_template(tmp_path)
    deploy = _deployment(docs, "backend")
    cfg = _backend_config(docs)

    for role in ("backend", "dispatcher", "worker", "interactive"):
        container = _deployment(docs, role)["spec"]["template"]["spec"]["containers"][0]
        env = {var["name"]: var for var in container["env"]}
        ref = env["CUBEPLEX_MULTI_AGENT__BROKER_URL"]["valueFrom"]["secretKeyRef"]
        assert ref == {"name": "cubeplex-broker", "key": "broker_url"}
    assert any(
        doc["kind"] == "StatefulSet" and doc["metadata"]["name"] == "cubeplex-broker-master"
        for doc in docs
    )
    api = deploy["spec"]["template"]["spec"]["containers"][0]
    digest = next(v for v in api["env"] if v["name"] == "CUBEPLEX_AUTH__SETUP_KEY_SHA256")
    assert digest["valueFrom"]["secretKeyRef"] == {"name": "cubeplex-setup", "key": "sha256"}
    strategy = deploy["spec"]["strategy"]
    assert strategy["type"] == "RollingUpdate"
    assert strategy["rollingUpdate"]["maxUnavailable"] == 0
    assert strategy["rollingUpdate"]["maxSurge"] == 5

    pod_spec = deploy["spec"]["template"]["spec"]
    # 21600s drain + 120s headroom = 21720s
    assert pod_spec["terminationGracePeriodSeconds"] == 21720
    container = pod_spec["containers"][0]
    assert container["lifecycle"]["preStop"]["exec"]["command"] == ["sh", "-c", "sleep 5"]

    assert cfg["production"]["lifecycle"]["graceful_drain_timeout_seconds"] == 21600


def test_backend_drain_timeout_override_keeps_pod_grace_period_aligned(tmp_path: Path) -> None:
    docs = _helm_template(
        tmp_path,
        {
            "backend": {
                "gracefulDrain": {
                    "timeoutSeconds": 43200,
                    "terminationHeadroomSeconds": 180,
                    "preStopSleepSeconds": 0,
                },
                "configOverrides": {
                    "lifecycle": {
                        "stale_run_threshold_seconds": 300,
                    }
                },
            }
        },
    )
    deploy = _deployment(docs, "backend")
    cfg = _backend_config(docs)

    pod_spec = deploy["spec"]["template"]["spec"]
    assert pod_spec["terminationGracePeriodSeconds"] == 43380
    assert "lifecycle" not in pod_spec["containers"][0]

    lifecycle = cfg["production"]["lifecycle"]
    assert lifecycle["graceful_drain_timeout_seconds"] == 43200
    assert lifecycle["stale_run_threshold_seconds"] == 300


def test_frontend_defaults_configure_zero_downtime_rolling_update(tmp_path: Path) -> None:
    docs = _helm_template(tmp_path)
    deploy = _deployment(docs, "frontend")

    strategy = deploy["spec"]["strategy"]
    assert strategy["type"] == "RollingUpdate"
    assert strategy["rollingUpdate"]["maxUnavailable"] == 0
    assert strategy["rollingUpdate"]["maxSurge"] == 1

    container = deploy["spec"]["template"]["spec"]["containers"][0]
    assert container["lifecycle"]["preStop"]["exec"]["command"] == ["sh", "-c", "sleep 5"]


@pytest.mark.parametrize(
    ("env_timeout", "override", "expected"),
    [(None, 960, 1320), ("3000", 960, 3120), ("30", 960, 960), (None, 3600, 3600)],
)
def test_worker_grace_covers_the_effective_attempt_timeout(
    tmp_path: Path, env_timeout: str | None, override: int, expected: int
) -> None:
    env = {"CUBEPLEX_MULTI_AGENT__ATTEMPT_TIMEOUT_SECONDS": env_timeout} if env_timeout else {}
    docs = _helm_template(
        tmp_path,
        {
            "backend": {
                "env": env,
                "configOverrides": {"multi_agent": {"attempt_timeout_seconds": 1200}},
            },
            "workers": {
                "enabled": True,
                "brokerSecret": "broker",
                "terminationGracePeriodSeconds": override,
            },
        },
    )
    for role in ("dispatcher", "interactive", "worker"):
        pod = _deployment(docs, role)["spec"]["template"]["spec"]
        assert pod["terminationGracePeriodSeconds"] == expected


def test_api_and_workers_mount_the_same_private_ca(tmp_path: Path) -> None:
    ca_path = "/etc/cubeplex/intranet-ca.pem"
    settings = {"ca_file": ca_path, "workspace_ids": ["ws-intra"]}
    docs = _helm_template(
        tmp_path,
        {
            "backend": {
                "multiAgentCaConfigMap": "intranet-ca",
                "configOverrides": {"multi_agent": settings},
            },
            "workers": {"enabled": True, "brokerSecret": "broker"},
        },
    )
    assert _backend_config(docs)["production"]["multi_agent"] == settings
    for role in ("backend", "dispatcher", "interactive", "worker"):
        pod = _deployment(docs, role)["spec"]["template"]["spec"]
        mounts = {m["mountPath"]: m for m in pod["containers"][0]["volumeMounts"]}
        assert ca_path in mounts and mounts[ca_path]["readOnly"]
        assert mounts[ca_path]["subPath"] == "intranet-ca.pem"
        volumes = {v["name"]: v for v in pod["volumes"]}
        assert volumes[mounts[ca_path]["name"]]["configMap"]["name"] == "intranet-ca"


def test_worker_pools_share_the_api_image_and_isolate_interactive(tmp_path: Path) -> None:
    docs = _helm_template(tmp_path, {"workers": {"enabled": True, "brokerSecret": "broker"}})
    api = _deployment(docs, "backend")["spec"]["template"]["spec"]["containers"][0]
    for role, queue in (
        ("dispatcher", None),
        ("interactive", "interactive,flow.interactive,host.interactive"),
        (
            "worker",
            "agent,external,background,maintenance,flow.agent,flow.external,host.agent",
        ),
    ):
        pod = _deployment(docs, role)["spec"]["template"]["spec"]
        container = pod["containers"][0]
        assert container["image"] == api["image"]
        assert "exec" in container["readinessProbe"]
        assert pod["terminationGracePeriodSeconds"] > 900
        if queue:
            assert container["args"][container["args"].index("-Q") + 1] == queue
        else:
            assert "cubeplex.services.execution_dispatch" in container["args"]


@pytest.mark.parametrize("seconds", [None, 1800])
def test_frontend_preview_timeout(tmp_path: Path, seconds: int | None) -> None:
    override = {"frontend": {"agentPreviewTimeoutSeconds": seconds}} if seconds else {}
    docs = _helm_template(tmp_path, override)
    frontend = _deployment(docs, "frontend")
    container = frontend["spec"]["template"]["spec"]["containers"][0]
    env = {item["name"]: item["value"] for item in container["env"]}
    assert env["CUBEPLEX_AGENT_PREVIEW_TIMEOUT_SECONDS"] == str(seconds or 1260)
