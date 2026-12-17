"""Contracts for the Linux ARM64 installer (no running daemon required)."""

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import offline


class OfflineTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("docker"), "Docker Compose required")
    def test_reinstall_keeps_keys_and_every_service_uses_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            offline.stage(ROOT, target, "test123")
            offline.configure(target, "127.0.0.1:31337", "127.0.0.1:31338")
            setup = target / ".setup-key"
            digest = hashlib.sha256(setup.read_text().strip().encode()).hexdigest()
            setup.unlink()
            password_file = target / "config/config.production.secrets.yaml"
            before = password_file.read_bytes()
            offline.configure(target, "127.0.0.1:31337", "127.0.0.1:31338")
            self.assertFalse(setup.exists())
            self.assertEqual(before, password_file.read_bytes())
            config = subprocess.check_output(
                ["docker", "compose", "config", "--format", "json"], cwd=target
            )
            services = json.loads(config)["services"]
            env = services["backend"]["environment"]
            self.assertEqual(digest, env["CUBEPLEX_AUTH__SETUP_KEY_SHA256"])
            for service in services.values():
                self.assertTrue(service["image"].startswith("localhost/cubeplex-test123/"))
                self.assertEqual(service["platform"], "linux/arm64")
                self.assertEqual(service["pull_policy"], "never")
            self.assertEqual(services["frontend"]["ports"][0]["host_ip"], "127.0.0.1")
            self.assertNotIn(b"api.deepseek.com", before)
            self.assertIn(b"localhost/cubeplex-test123/sandbox", before)

    def test_corruption_and_omitted_images_block_installation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            offline.stage(ROOT, target, "demo")
            (target / "bundle").write_text("revision demo")
            with self.assertRaises(FileNotFoundError):
                offline.seal(target)
            for name in offline.UPSTREAM | offline.BUILDS:
                (target / f"{name}.tar").write_bytes(b"image")
            offline.seal(target)
            offline.verify(target)
            (target / "execd.tar").write_bytes(b"corrupted")
            with self.assertRaisesRegex(SystemExit, "execd.tar"):
                offline.verify(target)
