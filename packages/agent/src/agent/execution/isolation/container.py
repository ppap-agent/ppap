"""One audit guest at a time inside a trusted Linux application container.

This boundary drops the guest's uid, capabilities, environment and inherited
descriptors. It is deliberately named container-only: on old kernels it does
not promise a separate filesystem or network namespace for terminal tools.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from audit.policy import GUEST_UID, PI_VERSION, DeepExecutionPolicy
from audit.protocol import ControllerFault, GuestFault
from pydantic import Field

from agent.core_program import AuditJobSpec
from agent.execution.activity import ACTIVITY_FILE, Activity, parse_steps
from agent.execution.budget import MAX_ORIGINAL_BYTES, MAX_STAGED_FILES, TASK_SECONDS
from agent.execution.checkpoints import Checkpoints
from agent.execution.gateway import grant_request
from agent.execution.guest_model import ModelGrant
from agent.execution.secure_files import read_appended, read_json, read_regular

from .progress import PROGRESS_FILE, Progress, parse_progress
from .storage import write_json

logger = logging.getLogger(__name__)

MAX_OUTPUT = 16 * 1024 * 1024
MAX_OUTER_STDERR = 4096


class RuntimeConfig(DeepExecutionPolicy):
    state: Path
    gateway_socket: Path
    gateway_host: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}$")
    python_executable: Path = Path("/app/.venv/bin/python")
    pythonpath: Path = Path("/app/.venv/lib/python3.12/site-packages")
    agent_executable: Path = Path("/usr/local/bin/ppap-pi")
    setpriv_executable: Path = Path("/usr/bin/setpriv")
    prlimit_executable: Path = Path("/usr/bin/prlimit")


def _running_in_container() -> bool:
    if sys.platform != "linux" or os.geteuid() != 0:
        return False
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return True
    try:
        cgroup = Path("/proc/1/cgroup").read_text()
    except OSError:
        return False
    if any(marker in cgroup for marker in ("kubepods", "docker", "containerd", "libpod")):
        return True
    # A private cgroup namespace can show only "0::/" inside a Kubernetes pod.
    return bool(os.environ.get("KUBERNETES_SERVICE_HOST") and os.environ.get("KUBERNETES_SERVICE_PORT"))


def _descendants(root_pid: int) -> set[int]:
    parents: dict[int, int] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            status = (entry / "status").read_text()
            match = re.search(r"^PPid:\s*(\d+)$", status, re.MULTILINE)
            if match:
                parents[int(entry.name)] = int(match.group(1))
        except (OSError, ValueError):
            continue
    found: set[int] = set()
    frontier = {root_pid}
    while frontier:
        children = {pid for pid, parent in parents.items() if parent in frontier and pid not in found}
        found.update(children)
        frontier = children
    return found


def _kill_tree(process: subprocess.Popen[bytes]) -> None:
    # Capture descendants before killing their parent; a terminal tool can
    # still create another process group, so killpg alone is insufficient.
    children = _descendants(process.pid)
    for pid in children:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def _drain_stderr(pipe, tail: bytearray, *, max_reads: int | None = 16) -> None:
    reads = 0
    while max_reads is None or reads < max_reads:
        try:
            chunk = os.read(pipe.fileno(), 4096)
        except (BlockingIOError, OSError):
            break
        if not chunk:
            break
        tail.extend(chunk)
        del tail[:-MAX_OUTER_STDERR]
        reads += 1


class ContainerRuntime:
    usage_source = "provider"
    adapts_checkers = True

    def __init__(self, config: RuntimeConfig, *, model_grant_binding=None, checkpoints: Checkpoints | None = None) -> None:
        if not _running_in_container():
            raise ValueError("ContainerRuntime requires root inside a Linux container")
        for path in (config.state, config.gateway_socket, config.python_executable, config.pythonpath, config.agent_executable, config.setpriv_executable, config.prlimit_executable):
            if not path.is_absolute():
                raise ValueError("Runtime paths must be absolute")
        if not config.pythonpath.is_dir() or any(not path.is_file() for path in (config.python_executable, config.agent_executable, config.setpriv_executable, config.prlimit_executable)):
            raise ValueError("Guest Python runtime is unavailable")
        version = subprocess.run(
            [str(config.agent_executable), "--version"],
            env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp", "PI_OFFLINE": "1", "PI_TELEMETRY": "0"},
            capture_output=True,
            timeout=10,
            check=False,
        )
        if version.returncode != 0 or version.stdout.decode(errors="replace").strip() != PI_VERSION:
            raise ValueError(f"Verified Pi {PI_VERSION} is required")
        self.config = config
        self.model_grant_binding = model_grant_binding
        self.checkpoints = checkpoints
        self.config.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.config.state.chmod(0o711)
        self.journal = self.config.state / "journal"
        self.journal.mkdir(mode=0o700, exist_ok=True)
        self.attempts = self.config.state / "attempts"
        self.attempts.mkdir(mode=0o700, exist_ok=True)
        self.slot = threading.Lock()
        self.active: dict[UUID, subprocess.Popen[bytes]] = {}
        self.degraded = False

    def engine_revision(self) -> str:
        return self.config.engine_revision()

    def ready(self, operation: str = "audit") -> bool:
        if self.degraded or not self.config.python_executable.is_file() or not self.config.agent_executable.is_file():
            return False
        return self.config.gateway_socket.is_socket()

    def _stage_inputs(self, source: Path, destination: Path) -> None:
        if not source.is_absolute() or not source.is_dir() or source.is_symlink():
            raise ControllerFault("INPUT_INTEGRITY_ERROR")
        if source != destination:
            destination.mkdir(mode=0o700)
        count = 0
        for path in source.iterdir():
            count += 1
            if count > MAX_STAGED_FILES or not path.is_file() or path.is_symlink() or path.name in (".", ".."):
                raise ControllerFault("INPUT_INTEGRITY_ERROR")
            target = destination / path.name
            if source == destination:
                # The controller just wrote these into its private directory.
                info = path.stat()
                if info.st_uid != 0 or info.st_nlink != 1 or info.st_size > MAX_ORIGINAL_BYTES:
                    raise ControllerFault("INPUT_INTEGRITY_ERROR")
            else:
                try:
                    raw = read_regular(source, (path.name,), MAX_ORIGINAL_BYTES)
                except (OSError, ValueError):
                    raise ControllerFault("INPUT_INTEGRITY_ERROR") from None
                with target.open("xb") as stream:
                    stream.write(raw)
                del raw
            os.chown(target, 0, GUEST_UID)
            target.chmod(0o440)
        os.chown(destination, 0, GUEST_UID)
        destination.chmod(0o550)

    def _new_run_dir(self, execution_id: UUID, inputs: Path) -> Path:
        run = self.config.state / ("run-" + execution_id.hex)
        if run.exists():
            raise ControllerFault("ISOLATION_UNAVAILABLE")
        run.mkdir(mode=0o711)
        try:
            # Keep one disk copy even when the accepted originals total many GiB.
            # Other mounts and independently supplied inputs use the bounded copy.
            staged = run / "inputs"
            if getattr(self, "checkpoints", None) is not None and inputs.stat().st_dev == run.stat().st_dev:
                inputs.rename(staged)
                self._stage_inputs(staged, staged)
            else:
                self._stage_inputs(inputs, staged)
            work = run / "work"
            work.mkdir(mode=0o700)
            os.chown(work, GUEST_UID, GUEST_UID)
            grant = run / "grant"
            grant.mkdir(mode=0o700)
            os.chown(grant, 0, GUEST_UID)
            grant.chmod(0o550)
        except BaseException:
            shutil.rmtree(run)
            raise
        return run

    def _write_grant(self, execution_id: UUID, run: Path) -> None:
        with self.model_grant_binding(execution_id) if self.model_grant_binding is not None else nullcontext():
            # The review's effort is the execution policy's; the gateway grants the models and the other uses' efforts.
            grant = ModelGrant.model_validate({**grant_request(str(self.config.gateway_socket), "issue", execution_id), "coding_effort": self.config.reasoning_effort})
        url = urlsplit(grant.base_url)
        if (
            url.scheme != "http"
            or url.hostname not in {"127.0.0.1", "localhost"}
            or url.hostname != self.config.gateway_host
            or url.username
            or url.password
            or url.query
            or url.fragment
            or grant.model != self.config.model
        ):  # noqa: E501
            raise ControllerFault("ISOLATION_UNAVAILABLE")
        target = run / "grant" / "model.json"
        write_json(target, grant.model_dump(mode="json"))
        os.chown(target, 0, GUEST_UID)
        target.chmod(0o440)

    def _execute(
        self,
        run: Path,
        deadline: float,
        cancelled: threading.Event,
        on_progress: Callable[[Progress], None] | None,
        execution_id: UUID,
        on_activity: Callable[[Activity], None] | None = None,
        *,
        tasks: int = 1,
        clauses: dict[str, int] | None = None,
        renew: Callable[[], None] | None = None,
    ) -> float:
        """Only new work advances the idle deadline. Heartbeats and repeated progress cannot extend it."""
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(run / "work"),
            "LANG": "C.UTF-8",
            # Guest interpreter boundary: PATH excludes the venv, so this
            # process env points only at the installed site-packages.
            "PYTHONPATH": str(self.config.pythonpath),
            # The address-space limit also counts glibc's unused per-thread heap reservations.
            "MALLOC_ARENA_MAX": "2",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PPAP_GUEST_ISOLATION": "container-only",
            "PPAP_GUEST_SANDBOX": self.config.sandbox_profile,
            "PPAP_GUEST_RUN": str(run),
        }
        process = subprocess.Popen(
            [
                str(self.config.prlimit_executable),
                f"--as={self.config.memory_mib * 1024 * 1024}",
                f"--nproc={self.config.max_processes}",
                "--fsize=268435456",
                "--nofile=128",
                "--core=0",
                "--",
                str(self.config.setpriv_executable),
                "--no-new-privs",
                "--reuid=10001",
                "--regid=10001",
                "--clear-groups",
                "--bounding-set=-all",
                "--inh-caps=-all",
                "--ambient-caps=-all",
                "--",
                str(self.config.python_executable),
                "-m",
                "agent.execution.isolation.guest_entry",
            ],
            cwd=run / "work",
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            close_fds=True,
            start_new_session=True,
        )
        self.active[execution_id] = process
        last_progress: Progress | None = None
        last_task = -1
        completed: dict[str, int] = {}
        calls = 0
        next_poll = time.monotonic() + TASK_SECONDS / 2
        progress_offset = 0

        def read_new_progress() -> list[Progress]:
            """The records the guest appended since the last read, in order; it never rewrites the file."""
            nonlocal progress_offset
            try:
                progress, used = parse_progress(read_appended(run / "work", PROGRESS_FILE, progress_offset, 64 * 1024))
            except (OSError, ValueError):
                raise ControllerFault("OUTPUT_VALIDATION_ERROR") from None
            progress_offset += used
            return progress

        activity_offset = 0

        def forward_activity() -> None:
            # Untrusted guest lines: only valid, bounded steps pass; a bad file only stops the steps.
            nonlocal activity_offset
            if on_activity is None or activity_offset < 0:
                return
            try:
                steps, used = parse_steps(read_appended(run / "work", ACTIVITY_FILE, activity_offset, 64 * 1024))
            except (OSError, ValueError):
                activity_offset = -1
                return
            activity_offset += used
            for step in steps:
                try:
                    on_activity(step)
                except Exception:  # noqa: BLE001 - a lost live step never affects the audit
                    logger.debug("deep_activity_forward_failed", exc_info=True)

        stderr_tail = bytearray()
        assert process.stderr is not None
        try:
            os.set_blocking(process.stderr.fileno(), False)
            while process.poll() is None:
                _drain_stderr(process.stderr, stderr_tail)
                if cancelled.is_set():
                    raise ControllerFault("CANCELLED")
                advanced = False
                for progress in read_new_progress():
                    if progress.read_seconds_left is not None:
                        # An estimate may bring a receipt check forward. Only a receipt can renew the grant.
                        next_poll = min(next_poll, time.monotonic() + max(1, progress.read_seconds_left))
                        continue
                    if progress == last_progress:
                        continue
                    count = progress.completed_count
                    target = progress.target or ""
                    fresh_task = count is not None and last_task < count <= tasks
                    finished = progress.completed_clauses or 0
                    fresh_clause = progress.stage == "check" and completed.get(target, 0) < finished <= (clauses or {}).get(target, 0)
                    if fresh_task or fresh_clause:
                        if fresh_task and count is not None:
                            last_task = count
                        if fresh_clause:
                            completed[target] = finished
                        advanced = True
                    if on_progress is not None:
                        on_progress(progress)
                    last_progress = progress
                now = time.monotonic()
                if renew is not None and (advanced or now >= min(next_poll, deadline)):
                    # Snapshot calls at clause/task boundaries and before expiring.
                    # A pending stream never advances the completed request count.
                    try:
                        usage = grant_request(str(self.config.gateway_socket), "usage", execution_id)
                    except (OSError, ValueError):
                        raise ControllerFault("ISOLATION_UNAVAILABLE") from None
                    if usage.get("completed_requests", 0) > calls:
                        calls = usage["completed_requests"]
                        if not advanced and on_progress is not None:
                            on_progress(last_progress or Progress(phase="reading"))
                        advanced = True
                    next_poll = now + TASK_SECONDS / 4
                if advanced:
                    deadline = now + TASK_SECONDS
                    next_poll = now + TASK_SECONDS / 2
                    if renew is not None:
                        renew()
                elif now >= deadline:
                    raise ControllerFault("MODEL_TIMEOUT")
                forward_activity()
                time.sleep(0.1)
            forward_activity()
        finally:
            try:
                _kill_tree(process)
                _drain_stderr(process.stderr, stderr_tail, max_reads=None)
            finally:
                process.stderr.close()
                self.active.pop(execution_id, None)
        if process.returncode != 0:
            tail = stderr_tail.decode(errors="replace")
            try:
                token = read_json(run / "grant", ("model.json",), 8192).get("token", "")
            except (OSError, ValueError):
                token = ""
            if token:
                tail = tail.replace(token, "[redacted]")
            tail = re.sub(r"[A-Za-z0-9_-]{32,}", "[redacted]", tail)
            try:
                write_json(run / "outer-failure.json", {"exit_code": process.returncode, "stderr_tail": tail})
            except (OSError, ValueError):
                pass  # Diagnostic failure must not replace the guest failure.
            if process.returncode > 0 and "FileNotFoundError" in tail and "execution.json" in tail:
                raise ControllerFault("MODEL_PROTOCOL_ERROR")
            raise ControllerFault("ISOLATION_UNAVAILABLE")
        if on_progress is not None:
            while remaining_progress := read_new_progress():
                for progress in remaining_progress:
                    if progress.read_seconds_left is None and progress != last_progress:
                        on_progress(progress)
                        last_progress = progress
        return deadline

    def _renew_grant(self, execution_id: UUID) -> None:
        try:
            grant_request(str(self.config.gateway_socket), "renew", execution_id)
        except (OSError, ValueError):
            self.degraded = True
            raise ControllerFault("ISOLATION_UNAVAILABLE") from None

    def _seal_usage(self, execution_id: UUID, deadline: float, cancelled: threading.Event, *, drain: bool = True) -> dict[str, Any]:
        try:
            if drain:
                usage = grant_request(str(self.config.gateway_socket), "usage", execution_id)
                while usage.get("in_flight") is True:
                    if cancelled.is_set() or time.monotonic() >= deadline:
                        raise ControllerFault("CANCELLED" if cancelled.is_set() else "MODEL_TIMEOUT")
                    time.sleep(0.1)
                    usage = grant_request(str(self.config.gateway_socket), "usage", execution_id)
            # Removal and the final receipt share the grants lock. A request
            # racing the earlier read is either in this receipt or denied.
            return grant_request(str(self.config.gateway_socket), "revoke_and_usage", execution_id)
        except (OSError, ValueError):
            self.degraded = True
            raise ControllerFault("ISOLATION_UNAVAILABLE") from None

    def _export(
        self,
        run: Path,
        work: Path,
        model_operation: bool,
        execution_id: UUID,
        deadline: float,
        cancelled: threading.Event,
        *,
        settled_usage: dict[str, Any] | None = None,
    ) -> None:
        result = run / "work" / "result"
        try:
            usage = (settled_usage if settled_usage is not None else self._seal_usage(execution_id, deadline, cancelled)) if model_operation else {}
            if cancelled.is_set() or time.monotonic() >= deadline:
                raise ControllerFault("CANCELLED" if cancelled.is_set() else "MODEL_TIMEOUT")
            try:
                raw = read_regular(result, ("fault.json",), 1024)
            except FileNotFoundError:
                raw = read_regular(result, ("bundle.json",), MAX_OUTPUT)
            decoded = json.loads(raw)
            if not isinstance(decoded, dict):
                raise ValueError("Invalid result")
            if decoded.get("ok") is False:
                fault = GuestFault.model_validate(decoded)
                raise ControllerFault(fault.code)
            if model_operation:
                # Provider token counts are observations. Unknown counts leave the result
                # valid; they are reported only when every request reported them.
                for key in ("input_tokens", "output_tokens", "model_requests"):
                    decoded.pop(key, None)
                if usage.get("usage_known") is True and all(type(usage.get(key)) is int and usage[key] >= 0 for key in ("completed_requests", "input_tokens", "output_tokens")):
                    decoded["input_tokens"] = usage["input_tokens"]
                    decoded["output_tokens"] = usage["output_tokens"]
                    decoded["model_requests"] = usage["completed_requests"]
                checkpoints = getattr(self, "checkpoints", None)
                if checkpoints is not None:
                    checkpoints.save("final", decoded)
                else:
                    write_json(self.journal / (execution_id.hex + ".json"), decoded)
            write_json(work / "result" / "bundle.json", decoded)
        except ControllerFault:
            raise
        except (OSError, ValueError, TypeError, KeyError):
            raise ControllerFault("MODEL_PROTOCOL_ERROR") from None

    def run(
        self,
        spec: AuditJobSpec,
        inputs: Path,
        work: Path,
        deadline: float,
        cancelled: threading.Event,
        on_progress: Callable[[Progress], None] | None = None,
        on_activity: Callable[[Activity], None] | None = None,
    ) -> None:
        runtime_id = spec.execution_id
        while True:
            remaining = deadline - time.monotonic()
            if cancelled.is_set() or remaining <= 0:
                raise ControllerFault("CANCELLED" if cancelled.is_set() else "MODEL_TIMEOUT")
            if self.slot.acquire(timeout=min(0.1, remaining)):
                break
        try:
            if self.degraded:
                raise ControllerFault("ISOLATION_UNAVAILABLE")
            if cancelled.is_set() or time.monotonic() >= deadline:
                raise ControllerFault("CANCELLED" if cancelled.is_set() else "MODEL_TIMEOUT")
            model_operation = spec.allow_model_calls
            checkpoints = getattr(self, "checkpoints", None)
            if checkpoints is not None:
                complete = checkpoints.load("final")
                if complete is not None:
                    write_json(work / "result" / "bundle.json", complete)
                    return
            saved = self.journal / (runtime_id.hex + ".json")
            if model_operation and checkpoints is None and saved.exists():
                write_json(work / "result" / "bundle.json", read_json(self.journal, (saved.name,), MAX_OUTPUT))
                return
            attempt = self.attempts / (runtime_id.hex + ".json")
            if model_operation and checkpoints is None and attempt.exists():
                raise ControllerFault("MODEL_PROTOCOL_ERROR")
            run = self._new_run_dir(runtime_id, inputs)
            final_usage = None
            try:
                if model_operation:
                    if checkpoints is None:
                        write_json(attempt, {})
                    self._write_grant(runtime_id, run)
                renew = (lambda: self._renew_grant(runtime_id)) if model_operation else None
                deadline = self._execute(run, deadline, cancelled, on_progress, runtime_id, on_activity, tasks=spec.tasks, clauses=spec.clauses, renew=renew)
                if cancelled.is_set() or time.monotonic() >= deadline:
                    raise ControllerFault("CANCELLED" if cancelled.is_set() else "MODEL_TIMEOUT")
                if model_operation:
                    final_usage = self._seal_usage(runtime_id, deadline, cancelled)
                    if checkpoints is not None:
                        final_usage = checkpoints.usage()
                self._export(run, work, model_operation, runtime_id, deadline, cancelled, settled_usage=final_usage)
            except ControllerFault as fault:
                try:
                    if model_operation and final_usage is None and not self.degraded:
                        try:
                            final_usage = self._seal_usage(runtime_id, deadline, cancelled, drain=False)
                        except ControllerFault:
                            pass
                    self._diagnostic(run, work, fault.code, usage=final_usage)
                except Exception:
                    pass  # Preserve the original fault if private diagnostic I/O fails.
                self._export_candidate(run, work)
                raise
            finally:
                if model_operation:
                    if final_usage is None and not self.degraded:
                        try:
                            final_usage = self._seal_usage(runtime_id, deadline, cancelled, drain=False)
                        except ControllerFault:
                            pass
                if checkpoints is not None and not inputs.exists():
                    # The trusted host independently checks evidence against the
                    # same originals after the guest is gone.
                    (run / "inputs").rename(inputs)
                    inputs.chmod(0o700)
                shutil.rmtree(run)
        finally:
            self.slot.release()

    @staticmethod
    def _export_candidate(run: Path, destination: Path) -> None:
        return

    @staticmethod
    def _diagnostic(run: Path, destination: Path, code: str, *, usage: dict | None = None) -> None:
        """Keep bounded failure facts; never retain credentials or reasoning traces."""
        try:
            token = read_json(run / "grant", ("model.json",), 8192).get("token", "")
        except (OSError, ValueError):
            token = ""
        try:
            outer = read_json(run, ("outer-failure.json",), 8192)
            outer = {
                "exit_code": outer["exit_code"],
                "stderr_tail": str(outer["stderr_tail"])[-MAX_OUTER_STDERR:].replace(token, "[redacted]") if token else str(outer["stderr_tail"])[-MAX_OUTER_STDERR:],
            }
        except (OSError, ValueError, TypeError, KeyError):
            outer = None
        stages = []
        for stage in sorted((run / "work").iterdir())[:32]:
            if not stage.is_dir() or stage.is_symlink() or stage.name in {"result", "grok-home", "pi-home", ".pi-logs"}:
                continue
            # Pi writes its logs beside the stage (agent.execution.guest_model.pi_logs).
            logs = run / "work" / ".pi-logs" / stage.name
            facts: dict = {"stage": stage.name}
            tool_names = []
            try:
                facts["stderr"] = read_regular(logs, ("stderr.log",), 1024 * 1024).decode(errors="replace")[-8192:]
            except (OSError, ValueError):
                pass
            try:
                for line in read_regular(logs, ("stdout.jsonl",), MAX_OUTPUT).splitlines():
                    event = json.loads(line)
                    if isinstance(event, dict) and event.get("type") == "result":
                        # Keep terminal metadata, never the model's full output.
                        facts["terminal"] = {key: event.get(key) for key in ("stop_reason", "is_error", "usage", "num_turns")}
                    if isinstance(event, dict) and isinstance(event.get("message"), dict):
                        for block in event["message"].get("content", []):
                            if isinstance(block, dict) and block.get("type") == "tool_use":
                                tool_names.append(block.get("name"))
            except (OSError, ValueError):
                pass
            if tool_names:
                facts["tool_names"] = tool_names[:256]
            try:
                facts["validation"] = read_json(stage, ("validation-feedback.json",), 8192)
            except (OSError, ValueError):
                pass
            if len(facts) > 1:
                # Terminal errors can echo a request; redact the only guest credential.
                raw = json.dumps(facts, ensure_ascii=False)
                stages.append(json.loads(raw.replace(token, "[redacted]")) if token else facts)
        payload: dict[str, Any] = {"code": code, "stages": stages}
        if usage is not None:
            names = ("completed_requests", "input_tokens", "output_tokens", "usage_known", "in_flight")
            payload["usage"] = {key: usage[key] for key in names if type(usage.get(key)) in (int, bool)}
            failure = usage.get("transport_failure")
            if isinstance(failure, dict):
                payload["transport_failure"] = {key: failure[key] for key in ("phase", "error_type", "response_bytes", "last_event", "provider_status") if type(failure.get(key)) in (int, str)}
                timing_keys: tuple[str, ...] = ("elapsed_ms", "headers_ms", "first_chunk_ms", "last_chunk_ms", "last_chunk_gap_ms", "max_chunk_gap_ms", "chunk_count")
                timing_keys += ("queue_ms", "prepare_ms", "connect_ms", "dispatch_ms", "write_ms", "wait_headers_ms", "wait_body_ms", "read_ms", "validate_ms", "save_ms")
                payload["transport_failure"].update({key: failure[key] for key in timing_keys if key in failure and (type(failure[key]) is int or failure[key] is None)})
                if type(failure.get("client_write_failed")) is bool:
                    payload["transport_failure"]["client_write_failed"] = failure["client_write_failed"]
                client_request_id = failure.get("client_request_id")
                if type(client_request_id) is str:
                    try:
                        parsed_id = UUID(client_request_id)
                    except ValueError:
                        pass
                    else:
                        if parsed_id.version == 4 and str(parsed_id) == client_request_id:
                            payload["transport_failure"]["client_request_id"] = client_request_id
        if outer is not None:
            payload["guest"] = outer
        write_json(destination / "diagnostic.json", payload)

    def destroy(self, execution_id: UUID) -> None:
        process = self.active.get(execution_id)
        if process is not None:
            _kill_tree(process)

    def reconcile(self) -> None:
        # Grant recovery requires a live gateway; refuse new work after an
        # uncertain cleanup rather than silently reissue a capability.
        if self.degraded:
            raise ControllerFault("ISOLATION_UNAVAILABLE")

    def recover(self) -> None:
        for path in self.attempts.iterdir():
            if re.fullmatch(r"[a-f0-9]{32}\.json", path.name):
                try:
                    grant_request(str(self.config.gateway_socket), "revoke", UUID(hex=path.stem))
                except (OSError, ValueError):
                    self.degraded = True
                    raise ControllerFault("ISOLATION_UNAVAILABLE") from None
        # A stale directory may still have a live child. Do not erase its
        # workspace or accept new work until the container has been restarted
        # and an operator has resolved the incomplete attempt.
        if any(re.fullmatch(r"run-[a-f0-9]{32}", path.name) for path in self.config.state.iterdir()):
            self.degraded = True
            raise ControllerFault("ISOLATION_UNAVAILABLE")
