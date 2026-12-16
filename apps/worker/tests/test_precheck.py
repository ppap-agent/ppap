"""A failed or stalled precheck must not terminate the long-lived worker."""

from __future__ import annotations

import json
import threading
import time

import pytest
from worker import precheck
from worker.precheck import _run


def test_file_admission_skips_only_unneeded_originals():
    def row(name, selection="selected"):
        file = {"id": name, "original_filename": name, "file_id": name, "sha256": "digest"}
        return {"file": file, "selection": selection, "validation": {"state": "valid"}, "match": {"state": "unmatched"}}

    scan = row("scanned.pdf")
    assert precheck._sources({"files": [row("unmatched.xlsx"), row("excluded.pdf", "unselected"), scan]}) == [scan]


@pytest.mark.parametrize("failure", ["worker_lost", "timeout", "checker_failed"])
def test_precheck_process_failure_is_bounded_and_does_not_poison_the_next_job(tmp_path, failure):
    cancelled = threading.Event()
    if failure == "worker_lost":
        cancelled.set()
    deadline = time.monotonic() + (0 if failure == "timeout" else 30)
    (tmp_path / "task").write_text("invalid data")
    assert _run(tmp_path, cancelled, deadline, lambda _: True) == {"error": failure}
    assert not (tmp_path / "result").exists()


def test_isolated_process_can_read_a_local_original_without_service_credentials(tmp_path):
    import pymupdf

    with pymupdf.open() as pdf:
        pdf.new_page()
        pdf.save(tmp_path / "source.pdf")
    file = {
        "selection": "selected",
        "file": {"id": "original", "original_filename": "test.pdf"},
        "validation": {"state": "valid"},
        "match": {"state": "unmatched"},
        "source": "source.pdf",
    }
    (tmp_path / "task").write_text(json.dumps({"files": [file]}))
    result = _run(tmp_path, threading.Event(), time.monotonic() + 30, lambda _: True)
    assert result["precheck"]["conclusion"] == "not_run"
    assert [item["file_version_id"] for item in result["precheck"]["image_files"]] == ["original"]


def test_lost_lease_at_progress_stops_the_running_child(tmp_path, monkeypatch):
    import subprocess
    import sys

    processes = []
    spawn = subprocess.Popen

    def busy(_command, **options):
        command = """from pathlib import Path
import time
Path("progress").write_text('{"completed":1,"total":3}')
time.sleep(60)
"""
        process = spawn([sys.executable, "-I", "-c", command], **options)
        processes.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", busy)
    cancelled = threading.Event()
    response = _run(tmp_path, cancelled, time.monotonic() + 10, lambda _: False)
    assert cancelled.is_set() and response == {"error": "worker_lost"}
    assert processes[0].poll() is not None
