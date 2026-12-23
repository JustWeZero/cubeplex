"""An isolated server must never need a registry or a checkout."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(not shutil.which("docker"), reason="Requires Compose")
def test_amd64_plan_is_self_contained(tmp_path: Path) -> None:
    bundle = tmp_path / "offline"
    subprocess.run(
        [sys.executable, str(ROOT / "amd64/build.py"), "--plan", str(bundle)],
        check=True,
    )
    services = json.loads(
        subprocess.check_output(["docker", "compose", "config", "--format", "json"], cwd=bundle)
    )["services"]
    images = set((bundle / "images.txt").read_text().splitlines())
    for service in services.values():
        assert service["platform"] == "linux/amd64"
        assert "build" not in service and service["pull_policy"] == "never"
        assert service["image"] in images
        for mount in service.get("volumes", []):
            path = Path(mount["source"])
            if path.as_posix() == "/var/run/docker.sock":
                assert not mount.get("bind", {}).get("selinux")
                continue
            assert mount["bind"]["selinux"] == "z"
            assert path.is_relative_to(bundle / "state") or (
                path.is_relative_to(bundle) and path.is_file()
            )
    assert {s["image"] for s in services.values()} | {
        "ghcr.io/cubeplexai/cubeplex-sandbox:v0.11.0",
        "opensandbox/execd:release-1.1.1",
        "opensandbox/egress:release-1.1.1",
    } == images
    assert all("arm64" not in image and "@" not in image for image in images)
    assert "host.agent" in services["worker"]["command"][
        services["worker"]["command"].index("-Q") + 1
    ].split(",")
    assert not (bundle / "state").exists()
    assert not (bundle / "images.tar").exists()
    assert "/setup/amd64/init.py" in services["init"]["command"]
    assert "healthcheck" in services["frontend"]
    assert not (bundle / "install-engine.sh").exists()
    for script in ("deploy.sh", "images.txt"):
        assert b"\r" not in (bundle / script).read_bytes()
