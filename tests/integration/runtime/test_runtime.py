"""Thin black-box checks against a docker compose production stack."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
API = os.environ.get("PPAP_PUBLIC_API_URL", "http://127.0.0.1:8080").rstrip("/")
WEB = os.environ.get("PPAP_WEB_URL", "http://127.0.0.1:4173").rstrip("/")


def _sha() -> str:
    forced = os.environ.get("PPAP_BUILD_SHA", "").strip()
    if forced:
        return forced
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()


def _get(path: str) -> tuple[int, dict | str]:
    with urllib.request.urlopen(API + path, timeout=5) as response:
        body = response.read().decode()
        try:
            return response.status, json.loads(body)
        except json.JSONDecodeError:
            return response.status, body


def _page(path: str) -> tuple[int, str]:
    with urllib.request.urlopen(WEB + path, timeout=5) as response:
        return response.status, response.read().decode()


class DeployRuntimeTests(unittest.TestCase):
    def test_release_images_deliver_the_checkout_checkers(self):
        root = ROOT / "packages/audit/src/audit"
        files = [root / "preset_rules.json", *(root / "checkers").rglob("*.py")]
        expected = {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
        # Read through the installed package and the path used by the unprivileged Deep process.
        probe = """
import hashlib, json, sys
from pathlib import Path
import audit
roots = [Path(audit.__file__).parent]
if sys.argv[1] == "deep":
    roots.append(Path("/opt/agent/semantic"))
for root in roots:
    files = [root / "preset_rules.json", *(root / "checkers").rglob("*.py")]
    print(json.dumps({str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}))
"""
        sha = _sha()
        for image in ("app", "deep"):
            with self.subTest(image=image):
                result = subprocess.check_output(
                    ["docker", "run", "--rm", "--network", "none", "--user", "10001:10001", "--entrypoint", "python", f"ppap-{image}:{sha}", "-B", "-c", probe, image],
                    text=True,
                    timeout=60,
                )
                manifests = result.splitlines()
                self.assertEqual(len(manifests), 2 if image == "deep" else 1)
                for manifest in manifests:
                    self.assertEqual(json.loads(manifest), expected)

    def test_deep_container_runtime_contracts(self):
        checks = Path(__file__).with_name("deep_container_cases.py")
        result = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--user",
                "0",
                "--entrypoint",
                "/app/.venv/bin/python",
                "--mount",
                f"type=bind,source={checks},target=/checks.py,readonly",
                f"ppap-app:{_sha()}",
                "/checks.py",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_api_health_version_and_ready_use_the_image_sha(self):
        sha = _sha()
        status, health = _get("/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "alive")
        status, version = _get("/version")
        self.assertEqual(status, 200)
        self.assertEqual(version["git_sha"], sha)
        status, ready = _get("/ready")
        self.assertEqual(status, 200)
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["git_sha"], sha)
        self.assertEqual(ready["postgres"]["state"], "ok")
        self.assertEqual(ready["object_storage"]["state"], "ok")

    def test_web_serves_the_app_routes_and_addon(self):
        status, body = _page("/")
        self.assertEqual(status, 200)
        self.assertIn('id="app"', body)
        self.assertIn("PPAP Audit", body)
        for path in ("/usage", "/requirements", "/files"):
            status, page = _page(path)
            self.assertEqual(status, 200)
            self.assertIn('id="app"', page)
        status, addon = _page("/addon")
        self.assertEqual(status, 200)
        self.assertIn("PPAP Audit", addon)
        self.assertIn('id="addon-root"', addon)
        status, config_body = _page("/runtime-config.json")
        self.assertEqual(status, 200)
        config = json.loads(config_body)
        self.assertEqual(config["api_url"], API)


if __name__ == "__main__":
    unittest.main()
