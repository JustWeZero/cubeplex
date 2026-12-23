"""Build a self-contained Linux x86-64 CubePlex release from this checkout."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(HERE.parent / "arm64"))
from export_offline import prepare, verify_archive  # noqa: E402

PLATFORM = "linux/amd64"


def docker(*args: str) -> None:
    subprocess.run(["docker", *args], cwd=REPO, check=True)


def build_images(pulls: dict[str, str]) -> None:
    for app, args in {
        "backend": ["EXPORT_LOCK=true", "MOUNT_SETTINGS=true", "APT_MIRROR_HOST"],
        "frontend": ["NEXT_PUBLIC_MCP_ALLOW_REMOTE_ICONS=false", "NPM_REGISTRY"],
    }.items():
        for name in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"):
            if os.environ.get(name):
                args.append(name)
        flags = [item for arg in args for item in ("--build-arg", arg)]
        docker(
            "buildx",
            "build",
            "--load",
            "--platform",
            PLATFORM,
            "-f",
            f"deploy/images/{app}/Dockerfile",
            *flags,
            "-t",
            f"cubeplex-amd64-{app}:local",
            ".",
        )
    for source, alias in pulls.items():
        docker("pull", "--platform", PLATFORM, source)
        if source != alias:
            docker("tag", source, alias)


def checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def render(bundle: Path) -> dict[str, str]:
    bundle.mkdir()
    _, pulls = prepare(bundle, "amd64")
    path = bundle / "compose.yaml"
    config = json.loads(path.read_bytes())
    # Shared labels let app, worker and init access the same state on SELinux hosts.
    for service in config["services"].values():
        for mount in service.get("volumes", []):
            if mount["source"].startswith("./"):
                mount["bind"]["selinux"] = "z"
    init = config["services"]["init"]
    for mount in init["volumes"]:
        if mount["source"] == "./init.py":
            target = "/setup/amd64/init.py"
            init["command"][init["command"].index(mount["target"])] = target
            mount["target"] = target
    config["services"]["frontend"]["healthcheck"] = {
        "test": [
            "CMD",
            "node",
            "-e",
            "fetch('http://127.0.0.1:3000/',{redirect:'manual'})"
            ".then(r=>process.exit(r.status<400?0:1)).catch(()=>process.exit(1))",
        ],
        "interval": "10s",
        "timeout": "5s",
        "retries": 12,
    }
    path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8", newline="\n")
    for name in ("deploy.sh", "README.txt"):
        source = (HERE / name).read_text(encoding="utf-8")
        (bundle / name).write_text(source, encoding="utf-8", newline="\n")
    return pulls


def package(bundle: Path, output: Path) -> None:
    images = (bundle / "images.txt").read_text().splitlines()
    archive = bundle / "images.tar"
    docker("image", "save", "--platform", PLATFORM, "-o", str(archive), *images)
    verify_archive(archive, images, "amd64")
    entries = sorted(path for path in bundle.rglob("*") if path.is_file())
    manifest = [f"{checksum(p)}  {p.relative_to(bundle).as_posix()}\n" for p in entries]
    (bundle / "SHA256SUMS").write_text("".join(manifest), encoding="ascii", newline="\n")

    def permissions(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.mode = 0o755 if info.isdir() or info.name.endswith(".sh") else 0o644
        return info

    temporary = bundle.parent / "release.tar"
    with tarfile.open(temporary, "w") as tar:
        tar.add(bundle, arcname="cubeplex-amd64", filter=permissions)
    digest = checksum(temporary)
    temporary.rename(output)
    output.with_suffix(".tar.sha256").write_text(
        f"{digest}  {output.name}\n", encoding="utf-8", newline="\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New .tar file or --plan preview directory")
    parser.add_argument("--plan", action="store_true", help="Render without builds or downloads")
    parser.add_argument("--local-images", action="store_true", help="Use prebuilt local images")
    args = parser.parse_args()
    output = args.output.resolve()
    if not args.plan and output.suffix != ".tar":
        parser.error("Output must be a .tar file")
    if output.exists() or output.with_suffix(".tar.sha256").exists():
        parser.error(f"Choose a new output path: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    if args.plan:
        render(output)
        return
    with tempfile.TemporaryDirectory(dir=output.parent) as stage:
        bundle = Path(stage) / "bundle"
        pulls = render(bundle)
        if not args.local_images:
            build_images(pulls)
        package(bundle, output)
    print(f"Linux x86-64 offline release: {output}")


if __name__ == "__main__":
    main()
