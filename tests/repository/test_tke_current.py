"""TKE manifests are rendered by Kustomize and checked by kubeconform.

Kubernetes schema does not encode PPAP deploy policy: no node pin, no Docker
socket, usage charge stays off, the worker still starts when Deep is late,
and the edition proxy ConfigMap is the nginx conf file. Those checks read the
rendered object model. They do not scan raw manifest text.
"""

from __future__ import annotations

import json
import re
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TKE = ROOT / "deploy" / "tke"
KUBECONFORM = "ghcr.io/yannh/kubeconform:v0.6.7"
YQ = "mikefarah/yq:4.44.6"
REGISTRY = re.escape(runpy.run_path(str(TKE / "build-current.py"))["PREFIX"])


def _run(args: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, check=False, capture_output=True, text=True, **kwargs)


def _find(node, key):
    if isinstance(node, dict):
        if key in node:
            yield node[key]
        for value in node.values():
            yield from _find(value, key)
    elif isinstance(node, list):
        for item in node:
            yield from _find(item, key)


def _containers(doc: dict):
    spec = ((doc.get("spec") or {}).get("template") or {}).get("spec") or {}
    yield from spec.get("containers") or []
    yield from spec.get("initContainers") or []


class TkeCurrentDeployTests(unittest.TestCase):
    def test_kustomize_render_matches_schema_and_ppap_policy(self):
        rendered = _run([str(TKE / "render-current.sh")])
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        schema = _run(
            [
                "docker",
                "run",
                "--rm",
                "-i",
                KUBECONFORM,
                "-strict",
                "-summary",
                "-kubernetes-version",
                "1.28.0",
                "-",
            ],
            input=rendered.stdout,
        )
        self.assertEqual(schema.returncode, 0, schema.stdout + schema.stderr)
        converted = _run(["docker", "run", "--rm", "-i", YQ, "eval-all", "-o=json", "[.]"], input=rendered.stdout)
        self.assertEqual(converted.returncode, 0, converted.stderr)
        docs = json.loads(converted.stdout)
        self.assertFalse(any(doc.get("kind") == "Secret" for doc in docs))
        blob = json.dumps(docs)
        self.assertNotIn("docker.sock", blob)
        self.assertNotIn("/var/run/docker", blob)
        self.assertEqual(list(_find(docs, "nodeSelector")), [])
        config = next(doc for doc in docs if doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == "ppap-current")
        self.assertEqual(config["metadata"]["namespace"], "ppap-test")
        # Back-office items live in the configuration store (#390); the deployment never injects them.
        from product.runtime_config import ITEMS

        managed = {item.name for item in ITEMS}
        self.assertEqual(set(config["data"]) & managed, set())
        injected = {entry["name"] for doc in docs for container in _containers(doc) for entry in container.get("env", [])}
        self.assertEqual(injected & managed, set())
        images = [container["image"] for doc in docs for container in _containers(doc) if container.get("image")]
        app_containers = [container for doc in docs for container in _containers(doc) if container.get("name") in {"api", "worker", "deep", "web", "seed-suites"}]
        self.assertRegex(config["data"]["PPAP_BUILD_SHA"], r"^[0-9a-f]{40}$")
        for container in app_containers:
            # API, Worker and the Suite seed Job run the one app image; API and Worker select their process with PPAP_SERVICE.
            repository = "app" if container["name"] in {"api", "worker", "seed-suites"} else container["name"]
            self.assertRegex(container["image"], REGISTRY + repository + r"@sha256:[0-9a-f]{64}$")
            self.assertEqual(container["imagePullPolicy"], "IfNotPresent")
        self.assertTrue(any("postgres:" in image for image in images))
        self.assertTrue(any(image.startswith("docker.io/pgsty/silo:") for image in images))
        database_keys = {"PPAP_PG_API_PASSWORD", "PPAP_PG_WORKER_PASSWORD", "PPAP_PG_MIGRATOR_PASSWORD", "PPAP_PG_BOOTSTRAP_PASSWORD"}
        for doc in docs:
            for container in _containers(doc):
                name = container.get("name")
                if name not in {"api", "worker", "deep", "init-bucket", "seed-suites"}:
                    continue
                self.assertFalse(any("secretRef" in entry for entry in container.get("envFrom", [])), name)
                keys = {entry.get("valueFrom", {}).get("secretKeyRef", {}).get("key") for entry in container.get("env", [])}
                expected = {"api": {"PPAP_PG_API_PASSWORD"}, "worker": {"PPAP_PG_WORKER_PASSWORD"}, "deep": {"PPAP_PG_WORKER_PASSWORD"}, "seed-suites": {"PPAP_PG_MIGRATOR_PASSWORD"}}.get(name, set())
                self.assertEqual(keys & database_keys, expected, name)
        worker = next(container for doc in docs if doc.get("metadata", {}).get("name") == "ppap-current-worker" for container in _containers(doc) if container.get("name") == "worker")
        init_db = next(container for doc in docs if doc.get("metadata", {}).get("name") == "ppap-current-init-db" for container in _containers(doc) if container.get("name") == "init-db")
        init_command = "\n".join(init_db.get("args") or [])
        self.assertIn("sh /migrations/apply.sh", init_command)
        # Every deploy loads the release's checker leaves into the official Suite rows new rounds run.
        seed = next(container for doc in docs if doc.get("metadata", {}).get("name") == "ppap-current-seed-suites" for container in _containers(doc) if container.get("name") == "seed-suites")
        self.assertEqual(seed["command"], ["python", "-m", "product.seed_standard_suites", "--apply", "--verify-release"])

        command = "\n".join(worker.get("args") or [])
        self.assertIn('until [ -S "$PPAP_DEEP_CONTROLLER_SOCKET" ]', command)
        self.assertIn("exec python -m worker.main", command)
        deep = next(container for doc in docs if doc.get("metadata", {}).get("name") == "ppap-current-worker" for container in _containers(doc) if container.get("name") == "deep")
        self.assertEqual(next(item["value"] for item in deep["env"] if item["name"] == "PPAP_SERVICE"), "deep")
        self.assertEqual(deep.get("readinessProbe", {}).get("exec", {}).get("command"), ["python", "-m", "agent.readiness"])
        self.assertTrue(any("emptyDir" in json.dumps(doc.get("spec", {})) for doc in docs if doc.get("metadata", {}).get("name") == "ppap-current-worker"))
        proxy_conf = next(doc for doc in docs if doc.get("kind") == "ConfigMap" and doc["metadata"]["name"].startswith("edition-proxy-"))
        self.assertEqual(proxy_conf["data"]["default.conf"].strip(), (TKE / "edition-proxy.conf").read_text().strip())
        proxy_deployment = next(doc for doc in docs if doc.get("kind") == "Deployment" and doc["metadata"]["name"] == "edition-proxy")
        proxy_volume = next(volume for volume in proxy_deployment["spec"]["template"]["spec"]["volumes"] if volume["name"] == "conf")
        self.assertEqual(proxy_volume["configMap"]["name"], proxy_conf["metadata"]["name"])
        service = next(doc for doc in docs if doc.get("kind") == "Service" and doc["metadata"]["name"] == "edition-proxy")
        self.assertEqual(service["spec"]["type"], "NodePort")
        self.check_meego_ui(proxy_deployment["spec"]["template"]["spec"])

    def check_meego_ui(self, proxy: dict) -> None:
        """Both compressed and plain clients get the hosted UI regardless of the Web edition."""
        html = "<html><body>测试界面</body></html>"
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "index.html"
            source.write_text(html)
            manifest = json.loads(subprocess.check_output([sys.executable, str(TKE / "meego-ui.py"), str(source)]))
        volume = next(v for v in proxy["volumes"] if v["configMap"]["name"] == manifest["metadata"]["name"])
        mount = next(m for m in proxy["containers"][0]["volumeMounts"] if m["name"] == volume["name"])
        item = volume["configMap"]["items"][0]
        # Emulate the projected file appearing after nginx starts. Keep the probe on container loopback.
        nginx = _run(
            [
                "docker",
                "run",
                "--rm",
                "-i",
                "--network",
                "none",
                "--add-host",
                "ppap-current-api:127.0.0.1",
                "--add-host",
                "ppap-current-web:127.0.0.1",
                "--add-host",
                "ppap-current-office:127.0.0.1",
                "--add-host",
                "web-base.ppap-test.svc.cluster.local:127.0.0.1",
                "-v",
                f"{TKE / 'edition-proxy.conf'}:/etc/nginx/conf.d/default.conf:ro",
                "nginx:1.27-alpine",
                "sh",
                "-ec",
                """
                nginx -t
                nginx
                url=http://127.0.0.1/meego-ui/
                if wget -S -O /dev/null "$url" 2>/tmp/status; then exit 1; fi
                grep -q '404 Not Found' /tmp/status
                mkdir -p "$(dirname "$1")"
                base64 -d > "$1"
                wget -S -O /tmp/plain --header 'Accept-Encoding: identity' "$url"
                wget -S -O /tmp/gz --header 'Accept-Encoding: gzip' --header 'Cookie: ppap_edition=current' "$url"
                gunzip -c /tmp/gz > /tmp/decoded
                cmp /tmp/plain /tmp/decoded
                cat /tmp/plain
                """,
                "sh",
                str(Path(mount["mountPath"]) / item["path"]),
            ],
            input=manifest["binaryData"][item["key"]] + "\n",
        )
        self.assertEqual(nginx.returncode, 0, nginx.stderr)
        self.assertIn(html, nginx.stdout)
        self.assertIn("Cache-Control: no-store", nginx.stderr)
        self.assertIn("Content-Encoding: gzip", nginx.stderr)
