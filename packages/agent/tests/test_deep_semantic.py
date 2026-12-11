"""Small deterministic guards for the migrated semantic core."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date, datetime, time
from pathlib import Path
from unittest.mock import patch

from agent.execution.guest_model import ModelProtocolError, PiRunner, sandbox_profile
from documents.original import snapshot


class SemanticBoundaryTests(unittest.TestCase):
    def test_excel_temporal_values_are_json_safe_without_losing_precision(self) -> None:
        from openpyxl import Workbook

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "temporal.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.append([time(9, 15, 30, 125000), date(2026, 9, 26), datetime(2026, 9, 26, 9, 15)])
            workbook.save(path)
            workbook.close()
            result = snapshot(path)

        cells = json.loads(json.dumps(result))["tables"][0]["cells"]
        self.assertEqual(cells["A1"], {"value": "09:15:30.125000", "state": "known"})
        self.assertEqual(cells["B1"]["value"], "2026-09-26T00:00:00")
        self.assertEqual(cells["C1"]["value"], "2026-09-26T09:15:00")

    def test_loopback_http_gateway_requires_explicit_low_privilege_container_mode(self) -> None:
        grant = {"base_url": "http://127.0.0.1:12345/v1", "token": "x" * 32, "model": "test", "wall_seconds": 10}
        with patch.dict(os.environ, {"PPAP_GUEST_ISOLATION": "container-only", "PPAP_GUEST_SANDBOX": "off"}, clear=True):
            with patch("agent.execution.guest_model.os.getuid", return_value=10001):
                PiRunner(grant)
                PiRunner({**grant, "base_url": "http://localhost:12345/v1"})
                with self.assertRaises(ValueError):
                    PiRunner({**grant, "base_url": "http://example.test:12345/v1"})
            with patch("agent.execution.guest_model.os.getuid", return_value=0):
                with self.assertRaises(ValueError):
                    PiRunner(grant)
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                PiRunner(grant)
            PiRunner({**grant, "base_url": "https://example.test/v1"})

    def test_container_runner_does_not_start_or_kill_its_own_process_group(self) -> None:
        grant = {"base_url": "http://127.0.0.1:12345/v1", "token": "x" * 32, "model": "test", "wall_seconds": 10}
        with patch.dict(os.environ, {"PPAP_GUEST_ISOLATION": "container-only", "PPAP_GUEST_SANDBOX": "off"}, clear=True):
            with patch("agent.execution.guest_model.os.getuid", return_value=10001):
                runner = PiRunner(grant)
                with tempfile.TemporaryDirectory() as directory:
                    with patch("agent.execution.guest_model.subprocess.Popen") as popen:
                        popen.return_value.poll.return_value = 0
                        popen.return_value.returncode = 0
                        with patch("agent.execution.guest_model.os.killpg") as killpg:
                            with self.assertRaises(ModelProtocolError):
                                runner._run(Path(directory), "test", 9999999999.0, reasoning_effort="low")
                            self.assertFalse(popen.call_args.kwargs["start_new_session"])
                            killpg.assert_not_called()

    def test_container_only_requires_explicit_profile_and_guest_uid(self) -> None:
        with patch("agent.execution.guest_model.os.getuid", return_value=10001):
            for profile in ("off", "ppap"):
                with patch.dict(os.environ, {"PPAP_GUEST_ISOLATION": "container-only", "PPAP_GUEST_SANDBOX": profile}, clear=True):
                    self.assertEqual(sandbox_profile(), profile)
            for environment in (
                {},
                {"PPAP_GUEST_ISOLATION": "smolvm", "PPAP_GUEST_SANDBOX": "ppap"},
                {"PPAP_GUEST_ISOLATION": "container-only"},
                {"PPAP_GUEST_ISOLATION": "container-only", "PPAP_GUEST_SANDBOX": "strict"},
            ):
                with patch.dict(os.environ, environment, clear=True):
                    with self.assertRaises(ModelProtocolError):
                        sandbox_profile()
        with patch.dict(os.environ, {"PPAP_GUEST_ISOLATION": "container-only", "PPAP_GUEST_SANDBOX": "off"}, clear=True):
            with patch("agent.execution.guest_model.os.getuid", return_value=0):
                with self.assertRaises(ModelProtocolError):
                    sandbox_profile()
