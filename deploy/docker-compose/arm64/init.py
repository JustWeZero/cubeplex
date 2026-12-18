"""Initialize host state once, before any service opens its data directory."""

import base64
import hashlib
import os
import secrets
import sys
from pathlib import Path

SANDBOX_IMAGE = "ghcr.io/cubeplexai/cubeplex-sandbox:v0.11.0"
ROOT = Path(__file__).resolve().parent
CONFIG = "app/config.production.local.yaml"
SECRET = "app/config.production.secrets.yaml"


def initialize(state: Path) -> None:
    import yaml

    os.umask(0o077)
    config = state / "config"
    data = state / "data"
    owners = {
        "postgres": 999,
        "redis": 999,
        "broker": 999,
        "rustfs": 10001,
        "app": 1000,
        "traces": 1000,
    }
    for service, uid in owners.items():
        directory = data / service
        directory.mkdir(parents=True, exist_ok=True)
        if hasattr(os, "chown") and os.getuid() == 0:
            os.chown(directory, uid, -1)

    required = [CONFIG, SECRET, "sandbox/config.toml"]
    for service in ("postgres", "redis", "broker", "rustfs"):
        required.append(f"{service}/password")
    required.extend(["redis/redis.conf", "broker/redis.conf"])
    if all((config / name).is_file() for name in required):
        return
    if any(data.glob("*/*")) or any(config.glob("*/*")):
        raise SystemExit("Incomplete installation. Restore state/config from the matching backup.")

    def write(name: str, value: str) -> None:
        path = config / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as stream:
            stream.write(value)
        if hasattr(os, "chown") and os.getuid() == 0:
            uid = owners.get(path.parent.name, 0)
            os.chown(path.parent, uid, -1)
            os.chown(path, uid, -1)
            path.parent.chmod(0o700)

    def password(service: str) -> str:
        value = secrets.token_hex(20)
        write(f"{service}/password", value)
        return value

    def redis_url(service: str) -> str:
        key = password(service)
        write(f"{service}/redis.conf", f"requirepass {key}\nappendonly yes\ndir /data\n")
        return f"redis://:{key}@{service}:6379/0"

    template = ROOT.parent / "config"
    sandbox_key = secrets.token_hex(32)
    toml = (template / "opensandbox.toml.example").read_text(encoding="utf-8")
    write("sandbox/config.toml", toml.replace("REPLACE_ME", sandbox_key))
    local = yaml.safe_load((template / "config.production.local.yaml.example").read_bytes())
    settings = local["production"]
    settings["sandbox"].update(provider="opensandbox")
    settings["sandbox"].pop("cubepod", None)
    write(CONFIG, yaml.safe_dump(local, sort_keys=False))
    setup_key = secrets.token_hex(32)
    with (state / ".setup-key").open("x", encoding="ascii") as stream:
        stream.write(setup_key + "\n")
    credentials = {
        "auth": {
            "setup_key_sha256": hashlib.sha256(setup_key.encode()).hexdigest(),
            "jwt_secret": secrets.token_hex(32),
            "csrf_secret": secrets.token_hex(32),
            "vault_key": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
        },
        "database": {"password": password("postgres")},
        "redis": {"url": redis_url("redis")},
        "multi_agent": {"broker_url": redis_url("broker")},
        "objectstore": {"access_key": "cubeplex", "access_secret": password("rustfs")},
        "sandbox": {
            "domain": "opensandbox-server:8090",
            "api_key": sandbox_key,
            "image": SANDBOX_IMAGE,
        },
    }
    write(SECRET, yaml.safe_dump({"dynaconf_merge": True, "production": credentials}))


if __name__ == "__main__":
    initialize(Path(sys.argv[1]))
