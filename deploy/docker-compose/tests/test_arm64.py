"""Fresh install and recovery contracts for the ARM64 Compose project."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parents[1] / "arm64"


def initialize(state: Path) -> None:
    subprocess.run([sys.executable, str(ROOT / "init.py"), str(state)], check=True)


def test_recreate_preserves_credentials_and_operator_settings(tmp_path: Path) -> None:
    initialize(tmp_path)
    if hasattr(os, "getuid") and os.getuid() == 0:
        # PG18 drops privileges before walking the parent of its versioned data directory.
        assert (tmp_path / "data/postgres").stat().st_uid == 999
    config = tmp_path / "config"
    secret = config / "app/config.production.secrets.yaml"
    values = yaml.safe_load(secret.read_text())["production"]
    Fernet(values["auth"]["vault_key"])
    for service, url in (
        ("redis", values["redis"]["url"]),
        ("broker", values["multi_agent"]["broker_url"]),
    ):
        password = (config / service / "password").read_text()
        assert url == f"redis://:{password}@{service}:6379/0"
    assert values["database"]["password"] == (config / "postgres/password").read_text()
    assert values["objectstore"]["access_secret"] == (config / "rustfs/password").read_text()
    assert values["sandbox"]["api_key"] in (config / "sandbox/config.toml").read_text("utf-8")
    local = config / "app/config.production.local.yaml"
    assert yaml.safe_load(local.read_bytes())["production"]["multi_agent"]["supervisor_ready"]
    key = tmp_path / ".setup-key"
    assert hashlib.sha256(key.read_bytes().strip()).hexdigest() == values["auth"]["setup_key_sha256"]
    key.unlink()
    local.write_text(local.read_text() + "\n# operator edit\n")
    before = {p: p.read_bytes() for p in config.rglob("*") if p.is_file()}
    initialize(tmp_path)
    assert not key.exists()
    assert before == {p: p.read_bytes() for p in before}
    secret.unlink()
    with pytest.raises(subprocess.CalledProcessError):
        initialize(tmp_path)
    assert not secret.exists()


def test_lost_config_never_rotates_keys(tmp_path: Path) -> None:
    pg = tmp_path / "data/postgres"
    pg.mkdir(parents=True)
    (pg / "PG_VERSION").write_text("18")
    with pytest.raises(subprocess.CalledProcessError):
        initialize(tmp_path)
    assert not (tmp_path / "config/app/config.production.secrets.yaml").exists()


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not on PATH")
def test_default_compose_builds_branch_and_gates_workers_on_storage() -> None:
    rendered = subprocess.check_output(
        ["docker", "compose", "config", "--format", "json"], cwd=ROOT
    )
    services = json.loads(rendered)["services"]
    for name in ("init", "frontend"):
        assert Path(services[name]["build"]["context"]).resolve() == ROOT.parents[2]
    assert services["init"]["build"]["args"]["MOUNT_SETTINGS"] == "true"
    for service in services.values():
        assert service["platform"] == "linux/arm64"
        assert all(volume["type"] == "bind" for volume in service.get("volumes", []))
    for role, expected in (
        ("interactive", {"interactive", "flow.interactive", "host.interactive"}),
        (
            "worker",
            {"agent", "external", "background", "maintenance", "flow.agent",
             "flow.external", "host.agent"},
        ),
    ):
        command = services[role]["command"]
        assert set(command[command.index("-Q") + 1].split(",")) == expected
    for role in ("backend", "dispatcher", "interactive", "worker"):
        assert services[role]["image"] == services["init"]["image"]
        dependencies = services[role]["depends_on"]
        assert dependencies["backend-migrate"]["condition"] == "service_completed_successfully"
        assert dependencies["broker"]["condition"] == "service_healthy"
    for store in ("redis", "broker", "postgres", "rustfs"):
        mounts = {Path(v["source"]) for v in services[store]["volumes"]}
        assert ROOT / "state/data" / store in mounts


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not on PATH")
def test_offline_plan_covers_runtime_and_cannot_build_or_pull(tmp_path: Path) -> None:
    output = tmp_path / "bundle"
    subprocess.run(
        [sys.executable, str(ROOT / "export_offline.py"), "--plan", str(output)], check=True
    )
    services = json.loads(
        subprocess.check_output(["docker", "compose", "config", "--format", "json"], cwd=output)
    )["services"]
    assert (output / "config/config.production.secrets.yaml.example").is_file()
    images = set((output / "images.txt").read_text().splitlines())
    assert len(images) == 9
    assert all("@sha256:" not in image for image in images)
    for service in services.values():
        assert service["image"] in images
        assert service["pull_policy"] == "never"
        assert "build" not in service
        for mount in service.get("volumes", []):
            if mount["source"] == "/var/run/docker.sock":
                continue
            path = Path(mount["source"])
            assert path.is_relative_to(output)
            if path.is_relative_to(output / "state"):
                assert mount["bind"].get("create_host_path", True)
            else:
                assert path.is_file()
    initialize(tmp_path / "fresh")
    config = tmp_path / "fresh/config"
    secrets = yaml.safe_load((config / "app/config.production.secrets.yaml").read_bytes())
    assert secrets["production"]["sandbox"]["image"] in images
    assert "opensandbox/execd:release-1.1.1" in images
    assert "opensandbox/egress:release-1.1.1" in images
    assert not (output / "images.tar").exists()
