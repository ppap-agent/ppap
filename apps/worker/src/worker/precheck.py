"""Stage tenant-bound originals, then run installed zero-model checks in a disposable process."""

from __future__ import annotations

import errno
import json
import multiprocessing
import os
import resource
import signal
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from product.store.prechecks import runtime

MAX_SECONDS = 180
MAX_ADDRESS_SPACE = 2 * 1024**3


def _current(store, claimed) -> bool:
    if runtime(store) != claimed.payload["runtime"]:
        return False
    with store._conn() as conn:
        return bool(
            conn.execute(
                """SELECT 1 FROM product.audit_drafts
                   WHERE id = %s AND tenant_id = %s AND input_revision = %s AND task_fingerprint IS NOT NULL""",
                (claimed.payload["task_id"], claimed.tenant_id, claimed.payload["task"]["input_revision"]),
            ).fetchone()
        )


def _run(directory: Path, cancelled, deadline: float, progress) -> dict:
    # No application environment, object store, database credentials or model grants.
    env = {key: os.environ[key] for key in ("LANG", "LC_ALL", "TZ", "PATH") if key in os.environ}
    env.update(HOME=str(directory), TMPDIR=str(directory), OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
    with subprocess.Popen(
        [sys.executable, "-I", "-m", "worker.precheck"],
        cwd=directory,
        env=env,
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as process:
        last = None
        try:
            while process.poll() is None:
                if cancelled.is_set():
                    return {"error": "worker_lost"}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"error": "timeout"}
                try:
                    process.wait(timeout=min(0.2, remaining))
                except subprocess.TimeoutExpired:
                    pass
                if (directory / "progress").exists():
                    current = json.loads((directory / "progress").read_bytes())
                    if current != last:
                        if not progress(current):
                            cancelled.set()
                            return {"error": "worker_lost"}
                        last = current
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if process.returncode in (errno.ENOMEM, -signal.SIGKILL):
            return {"error": "resource_exhausted"}
        if process.returncode:
            return {"error": "checker_failed"}
        return json.loads((directory / "result").read_bytes())


def _sources(task: dict) -> list[dict]:
    from product.precheck import content_inputs, duplicate_target_groups

    selected = [row for row in task["files"] if row["selection"] == "selected"]
    # File admission inspects even unmatched PDFs for scans. Duplicate evidence
    # compares only spreadsheets with unequal or unknown hashes.
    required = {row["file"]["id"] for row in selected if Path(row["file"]["original_filename"]).suffix.lower() == ".pdf"}
    for group in duplicate_target_groups(selected):
        if Path(group[0]["file"]["original_filename"]).suffix.lower() in {".xlsx", ".xlsm", ".xls"}:
            hashes = {row["file"].get("sha256") for row in group}
            if len(hashes) > 1 or not all(hashes):
                required.update(row["file"]["id"] for row in group)
    inputs = content_inputs(task)
    if any(item.entry_key for _, item in inputs):
        required.update(item.file_version_id for _, item in inputs)
    return [row for row in selected if row["file"]["id"] in required]


def _stage(store, claimed, directory: Path) -> None:
    # A blocking object read cannot be stopped from another Python thread.
    # This process only uses the worker's existing read permissions. It never runs a checker.
    try:
        if not _current(store, claimed):
            raise SystemExit(errno.ESTALE)
        task = claimed.payload["task"]
        for index, row in enumerate(_sources(task)):
            file = row["file"]
            version = store.get_version(file["file_id"], file["id"])
            if not version or version.tenant_id != claimed.tenant_id or version.sha256 != file["sha256"]:
                raise SystemExit(1)
            suffix = Path(version.original_filename).suffix.lower()
            row["source"] = f"source-{index}{suffix}" if suffix[1:].isalnum() else f"source-{index}"
            path = directory / row["source"]
            path.write_bytes(store.version_bytes(version))
            path.chmod(0o400)
        (directory / "task").write_text(json.dumps(task, ensure_ascii=False))
    except MemoryError:
        raise SystemExit(errno.ENOMEM) from None
    except Exception as exc:
        if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.ENOMEM):
            raise SystemExit(errno.ENOMEM) from None
        raise SystemExit(1) from None


def _download(store, claimed, directory: Path, cancelled, deadline: float) -> str | None:
    process = multiprocessing.get_context("spawn").Process(target=_stage, args=(store, claimed, directory))
    process.start()
    try:
        while process.is_alive():
            if cancelled.is_set():
                return "worker_lost"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout"
            process.join(timeout=min(0.2, remaining))
        if process.exitcode in (errno.ENOMEM, -signal.SIGKILL):
            return "resource_exhausted"
        if process.exitcode == errno.ESTALE:
            return "worker_lost"
        return "source_unavailable" if process.exitcode else None
    finally:
        if process.is_alive():
            process.kill()
        process.join()
        process.close()


def execute(store, claimed, ident: str, cancelled) -> dict:
    deadline = time.monotonic() + MAX_SECONDS
    with TemporaryDirectory(prefix="ppap-precheck-") as name:
        directory = Path(name)
        if error := _download(store, claimed, directory, cancelled, deadline):
            return {"error": error}
        return _run(directory, cancelled, deadline, lambda counts: store.audit_progress(claimed, ident, counts))


def _child() -> None:
    # On macOS RLIMIT_AS is exposed but unusable. Deployment and CI run on Linux.
    if sys.platform.startswith("linux"):
        _, hard = resource.getrlimit(resource.RLIMIT_AS)
        limit = MAX_ADDRESS_SPACE if hard == resource.RLIM_INFINITY else min(MAX_ADDRESS_SPACE, hard)
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))

    from product.precheck_snapshot import compute_precheck

    def progress(completed: int, total: int) -> None:
        next_progress = Path("progress.next")
        next_progress.write_text(json.dumps({"completed": completed, "total": total}))
        next_progress.replace("progress")

    task = json.loads(Path("task").read_bytes())
    result = compute_precheck(task, lambda row: Path(row["source"]).resolve(), progress=progress)
    Path("result").write_text(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    try:
        _child()
    except MemoryError:
        os._exit(errno.ENOMEM)
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, errno.ENOMEM):
            os._exit(errno.ENOMEM)
        os._exit(1)
    except Exception:
        os._exit(1)
    # The result is closed, and the parent owns all temporary files. Do not let
    # native-library shutdown or background threads keep the execution slot.
    os._exit(0)
