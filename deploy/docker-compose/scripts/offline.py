"""Build and install a self-contained, single-host Linux ARM64 Compose bundle."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import tarfile
from pathlib import Path
from typing import Any

PLATFORM = "linux/arm64"
UPSTREAM = {
    "redis": "redis:7-alpine",
    "rustfs": "rustfs/rustfs:latest",
    "server": "opensandbox/server:release-1.1.1",
    "execd": "opensandbox/execd:release-1.1.1",
    "egress": "opensandbox/egress:release-1.1.1",
    "sandbox": "ghcr.io/cubeplexai/cubeplex-sandbox:v0.11.0",
}
BUILDS = {
    "backend": "deploy/images/backend/Dockerfile",
    "frontend": "deploy/images/frontend/Dockerfile",
    "postgres": "deploy/docker-compose/arm64/postgres.Dockerfile",
}
SERVICES = {
    "postgres": "postgres",
    "redis": "redis",
    "broker": "redis",
    "rustfs": "rustfs",
    "opensandbox-server": "server",
    "frontend": "frontend",
    **dict.fromkeys(
        ["bucket-init", "backend-migrate", "backend", "worker", "interactive", "dispatcher"],
        "backend",
    ),
}
# Use the backend's pinned S3 client so the installer needs no separate mc image.
BUCKET_INIT = """
import boto3, os
env = os.environ
s3 = boto3.client('s3', endpoint_url='http://rustfs:9000', region_name='us-east-1',
    aws_access_key_id=env['RUSTFS_ACCESS_KEY'], aws_secret_access_key=env['RUSTFS_SECRET_KEY'])
try:
    s3.create_bucket(Bucket=env['BUCKET'])
except s3.exceptions.BucketAlreadyOwnedByYou:
    pass
s3.head_bucket(Bucket=env['BUCKET'])
"""


def tag(bundle: str, name: str) -> str:
    return f"localhost/cubeplex-{bundle}/{name}:arm64"


def stage(root: Path, target: Path, bundle: str) -> None:
    shutil.copy(root / "compose.yaml", target)
    shutil.copy(root / "scripts/offline.py", target)
    toml = (root / "config/opensandbox.toml.example").read_text(encoding="utf8")
    for name in ("execd", "egress"):
        toml = toml.replace(UPSTREAM[name], tag(bundle, name))
    (target / "opensandbox.template").write_text(toml, encoding="utf8")
    overrides: dict[str, dict[str, Any]] = {
        service: {"image": tag(bundle, name), "platform": PLATFORM, "pull_policy": "never"}
        for service, name in SERVICES.items()
    }
    overrides["bucket-init"].update(entrypoint=["python", "-c", BUCKET_INIT])
    (target / "compose.override.yaml").write_text(json.dumps({"services": overrides}, indent=2))


def configure(target: Path, web: str, api: str) -> None:
    config = target / "config"
    if (target / ".env").exists():
        for filename in (
            "config.production.local.yaml",
            "config.production.secrets.yaml",
            "opensandbox.toml",
        ):
            if not (config / filename).is_file():
                raise SystemExit(f"Restore missing configuration: {filename}")
        return
    config.mkdir(mode=0o700)
    override = json.loads((target / "compose.override.yaml").read_text())
    image = override["services"]["backend"]["image"].replace("/backend:", "/sandbox:")
    key = secrets.token_hex(32)
    db, redis, bucket, sandbox = (secrets.token_hex(32) for _ in range(4))
    local = {
        "deployment": {"mode": "single_tenant"},
        "api": {"public_url": f"http://{api}"},
        "public_base_url": f"http://{api}",
        "frontend_base_url": f"http://{web}",
        "auth": {"cookie_secure": False},
        "database": {"host": "postgres", "port": 5432, "user": "cubeplex", "name": "cubeplex"},
        "objectstore": {
            "provider": "s3",
            "endpoint": "http://rustfs:9000",
            "bucket": "cubeplex",
            "region": "us-east-1",
        },
        "sandbox": {"provider": "opensandbox", "secure_access": False, "use_server_proxy": False},
        "mcp": {
            "outbound_policy": "disabled",
            "icons": {"fetch_remote": False, "allow_remote": False},
        },
        "multi_agent": {"allowed_model_base_urls": ["https://api.deepseek.com"]},
    }
    private = {
        "auth": {
            "jwt_secret": secrets.token_hex(32),
            "csrf_secret": secrets.token_hex(32),
            "vault_key": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
        },
        "database": {"password": db},
        "redis": {"url": f"redis://:{redis}@redis:6379/0"},
        "objectstore": {"access_key": "cubeplex", "access_secret": bucket},
        "sandbox": {"domain": "opensandbox-server:8090", "image": image, "api_key": sandbox},
    }
    # The private parent directory limits host access. Bind mounts must be readable
    # by the unprivileged backend UID inside the container.
    for kind, data in (("local", local), ("secrets", private)):
        path = config / f"config.production.{kind}.yaml"
        path.write_text(json.dumps({"dynaconf_merge": True, "production": data}, indent=2))
        path.chmod(0o644)
    toml = (target / "opensandbox.template").read_text(encoding="utf8")
    (config / "opensandbox.toml").write_text(toml.replace("REPLACE_ME", sandbox), encoding="utf8")
    env = {
        "COMPOSE_PROJECT_NAME": "cubeplex-" + secrets.token_hex(6),
        "FRONTEND_PORT": web,
        "BACKEND_PORT": api,
        "BACKEND_TAG": "arm64",
        "FRONTEND_TAG": "arm64",
        "POSTGRES_PASSWORD": db,
        "REDIS_PASSWORD": redis,
        "BROKER_PASSWORD": secrets.token_hex(32),
        "RUSTFS_SECRET_KEY": bucket,
        "SETUP_KEY_SHA256": hashlib.sha256(key.encode()).hexdigest(),
    }
    env_file = "\n".join(f"{k}={v}" for k, v in env.items())
    for name, content in ((".setup-key", key), (".env", env_file)):
        fd = os.open(target / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as output:
            output.write(content + "\n")


FILES = [
    "bundle",
    "offline.py",
    "compose.yaml",
    "compose.override.yaml",
    "opensandbox.template",
    *(f"{name}.tar" for name in UPSTREAM | BUILDS),
]


def checksums(target: Path) -> str:
    lines = []
    for name in FILES:
        with (target / name).open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        lines.append(f"{digest}  {name}\n")
    return "".join(lines)


def seal(target: Path) -> None:
    (target / "SHA256SUMS").write_bytes(checksums(target).encode())


def verify(target: Path) -> None:
    expected = (target / "SHA256SUMS").read_text().splitlines()
    for line in checksums(target).splitlines():
        if line not in expected:
            raise SystemExit(f"Checksum mismatch: {line[66:]}")


def image_ids(path: Path, image: str) -> set[str]:
    with tarfile.open(path) as archive:

        def read(name: str) -> Any:
            file = archive.extractfile(name)
            if not file:
                raise SystemExit(f"Invalid {name} in {path}")
            return json.load(file)

        [entry] = read("manifest.json")
        [item] = read("index.json")["manifests"]
        config = read(entry["Config"])
        if entry["RepoTags"] != [image] or item["annotations"]["io.containerd.image.name"] != image:
            raise SystemExit(f"Unexpected tag in {path}")
        if (config["os"], config["architecture"]) != ("linux", "arm64"):
            raise SystemExit(f"Expected {PLATFORM} in {path}")
        # Classic Docker uses the config ID, containerd uses the manifest digest.
        return {item["digest"], "sha256:" + Path(entry["Config"]).name}


def load(path: Path, image: str) -> None:
    expected = image_ids(path, image)
    if not subprocess.check_output(["docker", "image", "ls", "-q", image]).strip():
        subprocess.run(["docker", "image", "load", "-i", path], check=True)
    value = subprocess.check_output(
        ["docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}} {{.Id}}", image],
        text=True,
    )
    platform, digest = value.split()
    if platform != PLATFORM or digest not in expected:
        raise SystemExit(f"Refusing to overwrite mismatched image: {image}")


def build(source: Path, target: Path, name: str, image: str) -> None:
    path = target / f"{name}.tar"
    if not path.exists():
        args = [
            "docker",
            "buildx",
            "build",
            "--platform",
            PLATFORM,
            "--provenance=false",
            "-t",
            image,
            "--output",
            f"type=docker,dest={path}",
        ]
        if name in UPSTREAM:
            subprocess.run([*args, "-"], input=f"FROM {UPSTREAM[name]}\n", text=True, check=True)
        else:
            if name == "backend" and os.environ.get("APT_MIRROR_HOST"):
                args.extend(["--build-arg", "APT_MIRROR_HOST"])
            if name == "frontend":
                args.extend(["--build-arg", "NEXT_PUBLIC_MCP_ALLOW_REMOTE_ICONS=false"])
            subprocess.run([*args, "-f", BUILDS[name], "."], cwd=source, check=True)
    image_ids(path, image)


def pack(target: Path) -> None:
    import tempfile

    root = Path(__file__).resolve().parents[3]
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    target.mkdir(exist_ok=True)
    metadata = target / "bundle"
    if not metadata.exists():
        if any(target.iterdir()):
            raise SystemExit("Choose an empty output directory")
        metadata.write_text(f"{commit} {secrets.token_hex(8)}")
    revision, bundle = metadata.read_text().split()
    if revision != commit or (target / ".env").exists() or (target / "SHA256SUMS").exists():
        raise SystemExit("Choose a new output directory for this build")
    # Only committed source is a build input. Exclude operator files and local credentials.
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp)
        archive = source / "source.tar"
        subprocess.run(
            [
                "git",
                "-c",
                "core.autocrlf=false",
                "archive",
                "-o",
                archive,
                commit,
                "backend",
                "frontend",
                "deploy/images",
                "deploy/docker-compose",
                ".dockerignore",
            ],
            cwd=root,
            check=True,
        )
        with tarfile.open(archive) as tar:
            tar.extractall(source, filter="data")
        stage(source / "deploy/docker-compose", target, bundle)
        subprocess.run(
            [
                "uv",
                "export",
                "--frozen",
                "--no-hashes",
                "--no-dev",
                "--no-editable",
                "--no-emit-project",
                "--output-file",
                "requirements-frozen.txt",
            ],
            cwd=source / "backend",
            stdout=subprocess.DEVNULL,
            check=True,
        )
        for name in BUILDS | UPSTREAM:
            build(source, target, name, tag(bundle, name))
    seal(target)


def install(target: Path, web: int, api: int) -> None:
    if not (0 < web <= 65535 and 0 < api <= 65535 and web != api):
        raise SystemExit("Choose two different ports between 1 and 65535")
    verify(target)
    _, bundle = (target / "bundle").read_text().split()
    for name in BUILDS | UPSTREAM:
        load(target / f"{name}.tar", tag(bundle, name))
    configure(target, f"127.0.0.1:{web}", f"127.0.0.1:{api}")
    # Keep unrelated shell overrides out of the isolated Compose project.
    clean = {
        k: v
        for k, v in os.environ.items()
        if k.startswith("DOCKER_") or k in ("PATH", "HOME", "SystemRoot", "USERPROFILE")
    }
    subprocess.run(
        [
            "docker",
            "compose",
            "up",
            "-d",
            "--pull",
            "never",
            "--no-build",
            "--wait",
            "--wait-timeout",
            "900",
        ],
        cwd=target,
        env=clean,
        check=True,
    )
    if (target / ".setup-key").exists():
        print("Retrieve .setup-key privately for first setup and remove it after use.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("pack").add_argument("output", type=Path)
    commands.add_parser("verify")
    up = commands.add_parser("install")
    up.add_argument("--web-port", type=int, default=3000)
    up.add_argument("--api-port", type=int, default=8000)
    args = parser.parse_args()
    directory = Path(__file__).resolve().parent
    if args.action == "pack":
        pack(args.output.resolve())
    elif args.action == "verify":
        verify(directory)
    else:
        install(directory, args.web_port, args.api_port)
