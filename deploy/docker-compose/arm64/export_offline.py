"""Prepare the ARM64 Compose directory and one docker-save archive on an online host."""

import argparse
import json
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from init import SANDBOX_IMAGE

ROOT = Path(__file__).resolve().parent
PLATFORM = "linux/arm64"


def docker(*args: str) -> None:
    subprocess.run(["docker", *args], cwd=ROOT, check=True)


def prepare(directory: Path, arch: str = "arm64") -> tuple[list[str], dict[str, str]]:
    compose: dict[str, Any] = json.loads(
        subprocess.check_output(
            ["docker", "compose", "config", "--no-path-resolution", "--format", "json"],
            cwd=ROOT,
        )
    )
    if arch not in ("amd64", "arm64"):
        raise ValueError(f"Unsupported architecture: {arch}")
    compose["name"] = f"cubeplex-{arch}"
    compose["networks"]["default"]["name"] = f"cubeplex-{arch}_default"
    templates = ROOT.parent / "config"
    sandbox = tomllib.loads((templates / "opensandbox.toml.example").read_text("utf-8"))
    runtime = (SANDBOX_IMAGE, sandbox["runtime"]["execd_image"], sandbox["egress"]["image"])
    pulls = {ref: ref for ref in runtime}
    builds: list[str] = []
    for name, service in compose["services"].items():
        if service["platform"] != PLATFORM:
            raise ValueError(f"Unexpected platform for {name}")
        service["platform"] = f"linux/{arch}"
        service["image"] = service["image"].replace("cubeplex-arm64-", f"cubeplex-{arch}-")
        service["pull_policy"] = "never"
        ref = service["image"]
        if service.pop("build", None):
            builds.append(name)
        elif "@sha256:" in ref:
            # docker load restores tags, but may not restore the registry index digest.
            alias = f"cubeplex-offline/{name}:{ref.split('@sha256:')[1][:16]}"
            pulls[ref] = service["image"] = alias
        for mount in service.get("volumes", []):
            source = Path(mount["source"]).as_posix()
            if source == "/var/run/docker.sock":
                continue
            if source.startswith("../config/"):
                source = source[3:]
            mount["source"] = "./" + source
            mount["bind"] = {"create_host_path": source.split("/")[0] == "state"}

    services = compose["services"]
    local = {services[name]["image"] for name in builds}
    for service in services.values():
        image = service["image"]
        if image not in local and image not in pulls.values():
            pulls[image] = image

    (directory / "config").mkdir()
    for file in (
        "opensandbox.toml.example",
        "config.production.local.yaml.example",
        "config.production.secrets.yaml.example",
    ):
        shutil.copyfile(templates / file, directory / "config" / file)
    for file in ("init.py", "bucket.py"):
        shutil.copyfile(ROOT / file, directory / file)
    (directory / "compose.yaml").write_text(json.dumps(compose, indent=2) + "\n", "utf-8")
    images = sorted(local.union(pulls.values()))
    (directory / "images.txt").write_text("\n".join(images) + "\n", "utf-8", newline="\n")
    subprocess.run(["docker", "compose", "config", "-q"], cwd=directory, check=True)
    return builds, pulls


def verify_archive(path: Path, images: list[str], arch: str = "arm64") -> None:
    missing = set(images)
    with tarfile.open(path, "r:") as archive:

        def read_json(name: str) -> Any:
            stream = archive.extractfile(name)
            if stream is None:
                raise ValueError(f"Missing archive file: {name}")
            return json.load(stream)

        for entry in read_json("manifest.json"):
            config = read_json(entry["Config"])
            if (config["os"], config["architecture"]) != ("linux", arch):
                raise ValueError(f"Unexpected image platform: {entry['RepoTags']}")
            for tag in entry["RepoTags"] or []:
                missing.discard(tag.removeprefix("docker.io/").removeprefix("library/"))
    if missing:
        raise ValueError(f"Images missing from archive: {sorted(missing)}")


def export(directory: Path, builds: list[str], pulls: dict[str, str]) -> None:
    docker("compose", "build", "--build-arg", "NEXT_PUBLIC_MCP_ALLOW_REMOTE_ICONS=false", *builds)
    for source, tag in pulls.items():
        docker("pull", "--platform", PLATFORM, source)
        if source != tag:
            docker("tag", source, tag)
    images = (directory / "images.txt").read_text("utf-8").splitlines()
    archive = directory / "images.tar"
    docker("image", "save", "--platform", PLATFORM, "-o", str(archive), *images)
    verify_archive(archive, images)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", nargs="?", type=Path, default=ROOT / "offline")
    parser.add_argument("--plan", action="store_true", help="Only render files and image list")
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists():
        parser.error(f"Choose a new output directory: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as staging:
        directory = Path(staging) / "bundle"
        directory.mkdir()
        builds, pulls = prepare(directory)
        if not args.plan:
            export(directory, builds, pulls)
        directory.rename(output)
    print(f"{'Plan only' if args.plan else 'Offline bundle'}: {output}")


if __name__ == "__main__":
    main()
