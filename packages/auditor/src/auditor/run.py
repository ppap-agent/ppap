"""Audit one batch. The host schedules the work; each auditor does one small thing and leaves a record.

    prepare    no model: convert, find the tables, have the vision model read scanned pages and pictures once
    read       one reader per file notes cited facts into the dossier every auditor of the batch shares
    audit      one auditor per clause gives that clause a verdict
    focus      a clause still without a verdict: the same auditor carries on
    challenge  a second auditor tries to overturn the verdict (off unless asked for)
    arbitrate  a clause the challenger overturned goes to a third, who settles it on the originals

A clause is a session of its own, with its own time limit: a hard clause cannot starve the others.
A step runs only when the one before left it something to do.

Every prompt of a batch is the same text up to the point where its work begins (the batch's files,
their outlines, the dossier as it stood when reading ended, then the file under audit), and nothing
already sent is changed: what differs (the clause, the verdict to weigh, the time) comes after it.
The model keeps what it has computed for a beginning it has seen, so a beginning shared by many
sittings is paid for once. The auditors of a batch therefore work in one directory (the prompt
names it) and keep their own records where AUDIT_WORK points.

The batch directory holds ``batch.json`` and ``files/``; results are written to ``results.json``.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any

from auditor.coding import coding_settings
from auditor.originals import Original, Unreadable, parse_clip, squeeze, transcribe
from auditor.verdicts import Task

AGENT = Path(__file__).parent / "agent"
# Seconds between the limit an auditor is told and the moment its session is stopped.
GRACE = 30
# How long an auditor that ran out of time has to put on record what it read.
CLOSE = 240
# The dossier as it stood when reading ended: what every auditor of the batch is given, unchanged while they work.
SNAPSHOT = "dossier-v0.jsonl"
# A failed answer that says the model service is overloaded or out of reach, not that the request was wrong.
STRAINED = re.compile(r"connection|timed? ?out|terminated|overload|rate.?limit|\b(429|502|503|504)\b", re.IGNORECASE)
# So many such answers within the window, and the desk takes fewer auditors at once (about two thirds as many).
STRAIN_LIMIT = 6
STRAIN_WINDOW = 600.0
# Where the run keeps how many auditors were at work, beside the batches: one line each time it changes.
CONCURRENCY = "concurrency.jsonl"
_printing = threading.Lock()


def prepare_pi(home: Path) -> None:
    """Register only the selected Coding model. Pi resolves the key from the environment."""
    model = {
        "id": os.environ["PPAP_MODEL_CODING_MODEL"],
        "reasoning": True,
        # Without an explicit mapping Pi silently limits custom models to high.
        "thinkingLevelMap": {"xhigh": "xhigh"},
        "input": ["text"] if os.environ.get("AUDITOR_BLIND") == "1" else ["text", "image"],
        "contextWindow": 500_000,
        "maxTokens": 32_768,
    }
    provider = {"api": "openai-responses", "baseUrl": os.environ["PPAP_MODEL_CODING_BASE_URL"], "apiKey": "$PPAP_MODEL_CODING_API_KEY", "models": [model]}
    (home / "models.json").write_text(json.dumps({"providers": {"local": provider}}), encoding="utf-8")


def standing_instructions() -> Path:
    """The auditor's standing instructions and their references as one system prompt: nothing to fetch before starting."""
    parts = [(AGENT / "AUDITOR.md").read_text(encoding="utf-8")]
    parts += [path.read_text(encoding="utf-8") for path in sorted((AGENT / "references").glob("*.md"))]
    handle, path = tempfile.mkstemp(prefix="auditor-", suffix=".md")
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        stream.write("\n\n".join(parts))
    return Path(path)


def pi(
    batch: Path,
    work: Path,
    phase: str,
    prompt: str,
    *,
    options: argparse.Namespace,
    seconds: int,
    closing: bool = False,
    carry_on: bool = False,
    session: str | None = None,
    answers_for: tuple[str, ...] = (),
    on_answer: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """One auditor at work until it finishes or its time is up (``seconds``; 0 is no limit). Returns what the step cost.

    The session runs in the batch directory, like every other of the batch, and keeps its records in
    ``work``. ``closing`` gives the same auditor one more turn after its time ran out: it keeps
    everything it read (the session is continued), may read nothing more, and puts on record what it
    has. ``carry_on`` continues the session too, with reading allowed: the auditor adds to what it
    has already read. ``on_answer`` is called once the model's first answer is back.
    """
    logs = work / "logs"
    logs.mkdir(exist_ok=True)
    kept = logs / f"session-{session or phase}"
    step = f"{phase}-close" if closing else phase
    command = ["pi", "-p", "--mode", "json", "--session-dir", str(kept), *(["--continue"] if closing or carry_on else []), "--no-context-files", "--no-extensions", "--no-skills"]
    command += ["--no-prompt-templates", "--no-themes", "--no-mcp", "--append-system-prompt", str(options.instructions), "--tools", "read,bash,write"]
    command += ["--model", options.model, "--thinking", options.thinking]
    started = time.monotonic()
    snapshot = batch / SNAPSHOT
    environment = {
        **os.environ,
        **({"AUDIT_CLOSING": "1"} if closing else {}),
        **({"AUDIT_SNAPSHOT": str(snapshot)} if snapshot.is_file() else {}),
        "AUDIT_WORK": str(work),
        "AUDIT_PHASE": phase,
        "AUDIT_ANSWERS_FOR": ",".join(answers_for or (phase,)),
        "AUDIT_CACHE": str(batch / "cache"),
        "AUDIT_DOSSIER": str(batch / "dossier.jsonl"),
        # Without a limit nothing counts down: ``look`` tells the time left only when there is a deadline.
        **({"AUDIT_DEADLINE": str(time.time() + seconds - GRACE), "AUDIT_SECONDS": str(seconds - GRACE)} if seconds else {}),
        "PI_CODING_AGENT_DIR": options.pi_home,
        "PI_OFFLINE": "1",
        "PI_TELEMETRY": "0",
    }
    timed_out = False
    output = logs / f"{step}.jsonl"
    # The prompt goes in on standard input: a batch's shared beginning can be longer than one argument may be.
    (logs / f"{step}.prompt.md").write_text(prompt, encoding="utf-8")
    with (logs / f"{step}.prompt.md").open("rb") as stdin, output.open("wb") as stdout, (logs / f"{step}.err").open("wb") as stderr:
        process = subprocess.Popen(command, cwd=batch, env=environment, stdin=stdin, stdout=stdout, stderr=stderr, start_new_session=True)
        try:
            if on_answer is None:
                process.wait(timeout=seconds or None)
            else:
                _wait_for_answer(process, output, seconds, on_answer)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
    cost: dict[str, Any] = {"phase": step, "thinking": options.thinking, "seconds": round(time.monotonic() - started), "timed_out": timed_out, "exit": process.returncode}
    # A long-context rate applies to one request, even when a step makes many requests.
    asked: list[dict[str, int]] = []
    tools = 0
    strained: list[float] = []
    for line in output.read_text(encoding="utf-8", errors="replace").splitlines():
        message, kind = _event(line)
        if kind == "answer":
            spent = message.get("usage") or {}
            asked.append(
                {
                    "input_tokens": int(spent.get("input") or 0),
                    "cached_input_tokens": int(spent.get("cacheRead") or 0),
                    "cache_write_tokens": int(spent.get("cacheWrite") or 0),
                    "output_tokens": int(spent.get("output") or 0),
                }
            )
            if message.get("errorMessage"):
                cost["error"] = str(message["errorMessage"])[:200]
                if STRAINED.search(str(message["errorMessage"])):
                    # Pi reports epoch milliseconds. A long session can end well after a transient outage.
                    stamp = message.get("timestamp")
                    strained.append(stamp / 1000 if isinstance(stamp, (float, int)) else time.time())
        elif kind == "tool":
            tools += 1
    if strained:
        cost["strained"] = len(strained)
    if (desk := getattr(options, "desk", None)) is not None:
        desk.completed(strained, ok=bool(asked) and "error" not in cost and not timed_out and process.returncode == 0)
    looks = [entry for entry in _jsonl(work / ".audit" / "looks.jsonl") if entry.get("phase") == phase]
    cost["looks"] = len(looks)
    cost["look_seconds"] = round(sum(float(entry.get("seconds") or 0) for entry in looks))
    inputs = [(u["input_tokens"] + u["cache_write_tokens"], u["cached_input_tokens"]) for u in asked]
    if inputs:
        # A request counts as missed when less than half of what it sent was found computed.
        cost["first_request"] = {"input": inputs[0][0], "cached": inputs[0][1]}
        missed = [fresh for fresh, cached in inputs[1:] if cached * 2 < fresh + cached]
        cost["later_missed"] = {"requests": len(missed), "of": len(inputs) - 1, "input": sum(missed)}
    for key in ("input_tokens", "cached_input_tokens", "cache_write_tokens", "output_tokens"):
        cost[key] = sum(request[key] for request in asked)
    return {**cost, "requests": len(asked), "tool_calls": tools, "request_tokens": asked}


def _event(line: str) -> tuple[dict[str, Any], str]:
    """A line of Pi's event stream: the message it carries and whether it is a finished answer, a tool run, or neither."""
    try:
        event = json.loads(line)
    except ValueError:
        return {}, ""
    if not isinstance(event, dict):
        return {}, ""
    message: dict[str, Any] = event["message"] if isinstance(event.get("message"), dict) else {}
    if event.get("type") == "message_end" and message.get("role") == "assistant":
        return message, "answer"
    if event.get("type") == "tool_execution_end":
        return message, "tool"
    return message, ""


def _wait_for_answer(process: subprocess.Popen[bytes], output: Path, seconds: int, on_answer: Callable[[], None]) -> None:
    """Wait for the session as ``process.wait(timeout=seconds)`` would (0: no limit), calling ``on_answer`` when its first answer is back."""
    deadline = time.monotonic() + seconds if seconds else float("inf")
    position = 0
    while True:
        try:
            process.wait(timeout=min(1.0, max(0.0, deadline - time.monotonic())))
            return
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline:
                raise
        with output.open("rb") as stream:
            stream.seek(position)
            chunk = stream.read()
        complete = chunk[: chunk.rfind(b"\n") + 1]
        position += len(complete)
        if any(_event(line)[1] == "answer" for line in complete.decode("utf-8", errors="replace").splitlines()):
            on_answer()
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
            return


def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    found = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            found.append(entry)
    return found


def _prompt(name: str, **values: Any) -> str:
    """A prompt with its values filled in. A line marked 〔限时〕 or 〔不限时〕 is kept only in a sitting
    with or without a time limit (``seconds`` given or None), the mark taken off."""
    limited = values.get("seconds") is not None
    kept = []
    for line in (AGENT / f"{name}.md").read_text(encoding="utf-8").splitlines(keepends=True):
        for mark, wanted in (("〔限时〕", True), ("〔不限时〕", False)):
            if line.startswith(mark):
                line = line[len(mark) :] if limited == wanted else ""
        kept.append(line)
    return "".join(kept).format(**values)


def _told(seconds: int) -> int | None:
    """The limit an auditor is told: a little under the one it is held to; none when there is none."""
    return seconds - GRACE if seconds else None


def _workdir(batch: Path, relative: str, files: list[dict[str, Any]], clause: str = "") -> Path:
    """A work directory: the batch's originals, its file list, and the clause audited there (none for a reader)."""
    work = batch / relative
    work.mkdir(parents=True, exist_ok=True)
    if not (work / "files").exists():
        (work / "files").symlink_to(os.path.relpath(batch / "files", work), target_is_directory=True)
    (work / "files.json").write_text(json.dumps(files, ensure_ascii=False, indent=1), encoding="utf-8")
    (work / "clause.txt").write_text(clause, encoding="utf-8")
    return work


def prepare(batch: Path, files: list[dict[str, Any]], conversions: ThreadPoolExecutor, vision: ThreadPoolExecutor | None) -> dict[str, Any]:
    """Make once what every auditor would otherwise make again. No clause is read here and nothing is judged."""
    started = time.monotonic()

    def one(item: dict[str, Any]) -> dict[str, int]:
        try:
            return Original(batch / item["path"], batch / "cache").warm(vision)
        except Exception:
            # Preparation only saves time later: a file it cannot prepare is read by the auditor as it is.
            return {}

    made = list(conversions.map(one, files))
    return {"seconds": round(time.monotonic() - started), **{key: sum(part.get(key, 0) for part in made) for key in ("pages", "pictures", "transcriptions")}}


def held(batch: Path) -> bool:
    """Whether the run was asked to wind down: sittings under way finish, no new one starts.

    The request is a file named ``hold`` beside the batches, so whoever started the run can make it
    from outside without reaching into the process."""
    return (batch.parent / "hold").exists()


def _archive_attempt(work: Path, kept: Path) -> None:
    """Preserve the old session and its receipts even when interrupted before saving its result."""
    records = [path for path in (work / ".audit", work / "logs", kept) if path.exists()]
    if records:
        archive = work / f"attempt-{time.time_ns()}"
        archive.mkdir()
        for path in records:
            path.rename(archive / path.name)


def _failed_before_reading(step: dict[str, Any]) -> bool:
    # Pi can exit normally after every request failed. A later error does not discard real observations.
    return not step.get("tool_calls") and bool(step.get("error") or step.get("timed_out") or step.get("exit"))


def read_file(batch: Path, number: int, item: dict[str, Any], files: list[dict[str, Any]], desk: str, options: argparse.Namespace, on_answer: Callable[[], None] | None = None) -> dict[str, Any]:
    """One reader goes through one file and notes what the clause auditors will all need."""
    listed = [{"name": other["name"], "path": other["path"], "role": "target" if other["name"] == item["name"] else "other"} for other in files]
    work = _workdir(batch, f"read/{number:02d}", listed)
    kept = work / "step.json"
    if held(batch):
        return {"held": True, "file": item["name"]}
    _archive_attempt(work, kept)
    prompt = desk + "\n\n" + _prompt("read", file=item["name"], seconds=_told(options.read_seconds))
    step = pi(batch, work, "read", prompt, options=options, seconds=options.read_seconds)
    kept.write_text(json.dumps({**step, "file": item["name"]}, ensure_ascii=False), encoding="utf-8")
    return {"held": True, "file": item["name"]} if _failed_before_reading(step) else {**step, "file": item["name"]}


def _freeze(batch: Path) -> None:
    """The dossier as the readers left it: the facts every auditor of the batch starts from.

    Exclude later notes even when a paused batch is resumed."""
    lines = [line for line in (batch / "dossier.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()] if (batch / "dossier.jsonl").is_file() else []
    read = []
    for line in lines:
        try:
            note = json.loads(line)
        except ValueError:
            continue
        if isinstance(note, dict) and str(note.get("by", "")).endswith("/read"):
            read.append(line + "\n")
    (batch / SNAPSHOT).write_text("".join(read), encoding="utf-8")


def _desk(batch: Path, files: list[dict[str, Any]], dossier: bool) -> str:
    """What every prompt of the batch begins with: its files, their outlines and, once the reading is done, the dossier."""
    task = Task(_workdir(batch, "desk", [{"name": item["name"], "path": item["path"], "role": "other"} for item in files]))
    task.cache, task.snapshot = batch / "cache", batch / SNAPSHOT
    listed = "\n".join(f"  - `{item['name']}`" for item in files)
    outlines = "\n\n".join(f"#### `{item['name']}`\n\n```text\n{_outline(task, item['name'])}\n```" for item in files)
    parts = [f"本批文件（跨文件条款才用得到别的文件）：\n{listed}", f"各文件的概况（就是 `look outline 文件名` 的结果，不必再跑）：\n\n{outlines}"]
    if dossier:
        parts.append(_dossier(task))
    return "\n\n".join(parts)


def _dossier(task: Task) -> str:
    notes = task.notes()
    if not notes:
        return "案卷是空的。"
    lines = [f"- [{note['file']} {note['where']}] {note['topic']}：{note['fact']}" for note in notes]
    return "案卷（阅卷时记下的事实，出处都重新核对过；用到关键事实时仍要自己到出处看一眼）：\n" + "\n".join(lines)


def _outline(task: Task, name: str) -> str:
    """What ``look outline`` says of a file, put into the prompt so nobody spends a request asking for it."""
    from auditor.tools import outline

    shown = io.StringIO()
    try:
        # Standard output is the process's: one capture at a time.
        with _printing, contextlib.redirect_stdout(shown):
            outline(task, argparse.Namespace(file=name))
    except Exception:
        return "（概况读不出来，用 look outline 看）"
    return shown.getvalue().strip()


def _confirm_seen(task: Task, verdict: dict[str, Any], limit: int = 12) -> None:
    """Have the vision model transcribe what a 'seen' citation points at, and note whether it reads the same.

    A second reading of the same place by another model. It marks agreement; it refuses nothing, since
    a stamp or a signature may have no text to transcribe.
    """
    done: dict[tuple[str, str, str], str] = {}
    for point in verdict["points"]:
        for item in point["evidence"]:
            if item.get("verified") != "seen" or len(done) >= limit:
                continue
            key = (item["file"], item["where"], item.get("clip", ""))
            if key not in done:
                try:
                    original = task.original(item["file"])
                    if item["where"].startswith("page:"):
                        done[key] = squeeze(transcribe(original.render(int(item["where"][5:]), 200, parse_clip(item.get("clip")))))
                    else:
                        done[key] = squeeze(transcribe(original.picture(item["where"].removeprefix("image:"))))
                except (Unreadable, ValueError):
                    continue
            quote = squeeze(item["quote"])
            pairs = {quote[index : index + 2] for index in range(len(quote) - 1)} or {quote}
            item["transcription_agrees"] = sum(1 for pair in pairs if pair in done[key]) / len(pairs) >= 0.6


def audit_clause(
    batch: Path, number: int, target: dict[str, Any], rule: dict[str, Any], files: list[dict[str, Any]], opening: str, options: argparse.Namespace, on_answer: Callable[[], None] | None = None
) -> dict[str, Any]:
    """One clause of one target through the workflow. Never raises: a failed step leaves the clause without a verdict.

    ``opening`` is what every prompt about this target begins with; ``on_answer`` is told when the
    first sitting's first answer is back, that is, when the model has computed that beginning."""
    started = time.monotonic()
    clause = rule["id"]
    listed = [{"name": item["name"], "path": item["path"], "role": "target" if item["name"] == target["name"] else "other"} for item in files]
    work = _workdir(batch, f"audits/{number:02d}/{re.sub(r'[^0-9A-Za-z]+', '-', clause)}", listed, clause)
    kept = work / "result.json"
    # Each result includes earlier attempts' usage. If an attempt was interrupted, the
    # latest completed attempt still holds the running totals.
    latest = kept if kept.is_file() else max(work.glob("attempt-*/result.json"), default=None)
    previous = dict(json.loads(latest.read_text(encoding="utf-8"))) if latest else {}
    if previous and not previous["row"].get("unaudited"):
        return previous
    if held(batch):
        # Not started, so nothing is kept: the next sitting of this run takes it up.
        return {"held": True}
    _archive_attempt(work, kept)
    task = Task(work)
    task.cache = batch / "cache"
    # Clauses refer to one another: the document's whole set is at hand, so nobody goes looking for it elsewhere.
    (work / "clauses.json").write_text(json.dumps(target["rules"], ensure_ascii=False, indent=1), encoding="utf-8")
    brief = {"clause": clause, "category": rule.get("category") or "", "rule": rule["rule_to_check"]}
    steps: list[dict[str, Any]] = []

    def sit(phase: str, prompt: str, *, carry_on: bool = False) -> None:
        """One sitting. Out of time without a verdict, the same auditor closes on what it read:
        most of a sitting is reading, and a fresh auditor would read it all again."""
        nonlocal on_answer
        session = "audit" if carry_on else phase
        answers = ("audit", phase) if carry_on else (phase,)
        steps.append(pi(batch, work, phase, prompt, options=options, seconds=options.seconds, carry_on=carry_on, session=session, answers_for=answers, on_answer=on_answer))
        on_answer = None
        if steps[-1]["timed_out"] and clause not in task.recorded():
            steps.append(pi(batch, work, phase, _prompt("close", clause=clause), options=options, seconds=CLOSE, closing=True, session=session, answers_for=answers))

    try:
        sit("audit", opening + _prompt("audit", **brief, seconds=_told(options.seconds)))
        # Still no verdict: the same auditor carries on, with all it has read before it.
        if clause not in task.recorded() and not options.no_focus:
            seconds = _told(options.seconds)
            early = seconds // 2 if seconds else None
            if any((work / "logs" / "session-audit").glob("*.jsonl")):
                sit("focus", _prompt("focus", clause=clause, seconds=seconds, early=early), carry_on=True)
            else:
                # The first sitting left no session to carry on (it never started): this one starts from the beginning.
                sit("focus", opening + _prompt("audit", **brief, seconds=seconds) + "\n\n" + _prompt("focus", clause=clause, seconds=seconds, early=early))
        first = task.recorded().get(clause)
        disputed = False
        if first and options.challenge:
            budget = max(180, options.seconds * 2 // 3) if options.seconds else 0
            verdict = json.dumps(first, ensure_ascii=False, indent=1)
            steps.append(pi(batch, work, "challenge", opening + _prompt("challenge", **brief, verdict=verdict, seconds=_told(budget)), options=options, seconds=budget))
            second = task.recorded().get(clause)
            # A changed status is a dispute between two auditors: a third settles it on the originals.
            if second and second.get("phase") == "challenge" and second["status"] != first["status"]:
                disputed = True
                steps.append(
                    pi(
                        batch,
                        work,
                        "arbitrate",
                        opening + _prompt("arbitrate", **brief, first=verdict, second=json.dumps(second, ensure_ascii=False, indent=1), seconds=_told(options.seconds)),
                        options=options,
                        seconds=options.seconds,
                    )
                )
        final = task.recorded().get(clause)
        if final:
            try:
                _confirm_seen(task, final)
            except Exception:
                # A confirmation is an extra reading; the verdict stands without it.
                pass
    except Exception as error:
        first, final, disputed = None, None, False
        steps.append(
            {
                "phase": "failed",
                "error": f"{type(error).__name__}: {error}"[:300],
                "seconds": 0,
                "timed_out": False,
                "requests": 0,
                "tool_calls": 0,
                "input_tokens": 0,
                "cached_input_tokens": 0,
                "output_tokens": 0,
            }
        )
    upheld = task.upheld()
    row: dict[str, Any] = {"clause": clause}
    if final is None:
        row.update(status="UNABLE", reason="审核代理没有提交有效结论。", points=[], unaudited=True)
    else:
        row.update(status=final["status"], reason=final["reason"], points=[task.exchange_point(point) for point in final["points"]], settled_by=final.get("phase"))
    if first:
        row["first_status"] = first["status"]
        if options.challenge:
            # Whether the second auditor reached a decision before its time ran out.
            row["challenged"] = clause in upheld or final is not None and final.get("phase") in ("challenge", "arbitrate")
    if clause in upheld:
        row["upheld"] = upheld[clause]
    if disputed:
        row["disputed"] = True
    row["seconds"] = previous.get("row", {}).get("seconds", 0) + round(time.monotonic() - started)
    seen = work / ".audit" / "seen.jsonl"
    result = {
        "row": row,
        "steps": [*previous.get("steps", []), *({**step, "clause": clause} for step in steps)],
        "refused": previous.get("refused", 0) + task.refused(),
        "looks": previous.get("looks", 0) + len(_jsonl(seen)),
    }
    part = kept.with_suffix(".part")
    part.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    part.replace(kept)
    return result


class Desk:
    """The auditors at work, a fixed number for the whole run, and the order in which they take up the work.

    Work comes in groups whose prompts begin alike: the clauses of one file. A group's first sitting
    goes alone; the rest wait until its first answer is back, so that the model has computed the
    shared beginning when they arrive. Groups are served in the order they came, a file's clauses
    before the next file's; while a group waits, the next one's first sitting starts.

    During model service failures, let active sittings finish and start fewer. Restore capacity
    gradually after a quiet window with successful work. Record every change.
    """

    def __init__(self, workers: int, record: Path | None = None, clock: Callable[[], float] = time.time) -> None:
        self._changed = threading.Condition()
        self._groups: list[dict[str, Any]] = []
        self._closed = False
        self._limit = max(1, workers)
        self._busy = 0
        self._strain: list[float] = []
        self._healthy = 0
        self._recover_at = 0.0
        self._record = record
        self._clock = clock
        if record and (history := _jsonl(record)):
            self._limit = min(self._limit, history[-1]["concurrency"])
            self._recover_at = clock() + STRAIN_WINDOW
        self._note("start", 0)
        self._threads = [threading.Thread(target=self._work, daemon=True) for _ in range(max(1, workers))]
        for thread in self._threads:
            thread.start()

    def submit(self, calls: Sequence[Callable[[Callable[[], None]], Any]]) -> list[Future[Any]]:
        """Each call is given a function to call once its model has answered for the first time."""
        group: dict[str, Any] = {"waiting": [(Future(), call) for call in calls], "led": False, "warm": False}
        futures = [future for future, _call in group["waiting"]]
        with self._changed:
            self._groups.append(group)
            self._changed.notify_all()
        return futures

    @property
    def limit(self) -> int:
        return self._limit

    def completed(self, failures: Sequence[float], *, ok: bool) -> None:
        with self._changed:
            now = self._clock()
            self._strain = [at for at in (*self._strain, *failures) if now - at < STRAIN_WINDOW]
            self._healthy = self._healthy + 1 if ok and not self._strain else 0
            if len(self._strain) >= STRAIN_LIMIT and self._limit > 1:
                self._limit = max(1, self._limit * 2 // 3)
                self._note("strained", len(self._strain))
                self._strain.clear()
            elif self._limit < len(self._threads) and now >= self._recover_at and self._healthy >= self._limit:
                self._limit = min(len(self._threads), self._limit + max(1, self._limit // 3))
                self._note("recovered", 0)
                self._changed.notify_all()
            else:
                return
            self._healthy = 0
            self._recover_at = now + STRAIN_WINDOW

    def _note(self, why: str, strained: int) -> None:
        line = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "concurrency": self._limit, "why": why, "strained": strained, "window": STRAIN_WINDOW}
        if why == "strained":
            print(f"模型服务吃紧（{int(STRAIN_WINDOW // 60)} 分钟内 {strained} 次连接或过载错误），同时工作的审核代理降到 {self._limit} 个", file=sys.stderr, flush=True)
        elif why == "recovered":
            print(f"模型服务恢复，同时工作的审核代理增至 {self._limit} 个", file=sys.stderr, flush=True)
        if self._record is not None:
            with self._record.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(line, ensure_ascii=False) + "\n")

    def close(self) -> None:
        with self._changed:
            self._closed = True
            self._changed.notify_all()
        for thread in self._threads:
            thread.join()

    def _warm(self, group: dict[str, Any]) -> None:
        with self._changed:
            group["warm"] = True
            self._changed.notify_all()

    def _next(self) -> tuple[dict[str, Any], Future[Any], Callable[[Callable[[], None]], Any]] | None:
        self._groups = [group for group in self._groups if group["waiting"]]
        for group in self._groups:
            if not group["led"] or group["warm"]:
                group["led"] = True
                future, call = group["waiting"].pop(0)
                return group, future, call
        return None

    def _work(self) -> None:
        while True:
            with self._changed:
                picked = self._next() if self._busy < self._limit else None
                while picked is None:
                    if self._closed and not self._groups:
                        return
                    self._changed.wait()
                    picked = self._next() if self._busy < self._limit else None
                self._busy += 1
            group, future, call = picked
            try:
                if not future.set_running_or_notify_cancel():
                    continue
                try:
                    future.set_result(call(partial(self._warm, group)))
                except BaseException as error:
                    future.set_exception(error)
            finally:
                with self._changed:
                    self._busy -= 1
                    # Done, answered or not: the rest of its group need not wait any longer.
                    group["warm"] = True
                    self._changed.notify_all()


def audit_batch(batch: Path, options: argparse.Namespace, desk: Desk, conversions: ThreadPoolExecutor, vision: ThreadPoolExecutor | None) -> dict[str, Any]:
    """One batch at the shared desk: its files are read first, then its clauses are audited a file at a time."""
    started = time.monotonic()
    spec = json.loads((batch / "batch.json").read_text(encoding="utf-8"))
    files, targets = spec["files"], spec["targets"]
    prepared = prepare(batch, files, conversions, vision)
    reading_started = time.monotonic()
    readers: list[dict[str, Any]] = []
    if not options.no_read:
        before = _desk(batch, files, dossier=False)
        reads: list[Future[Any]] = []
        for number, item in enumerate(files, 1):
            kept = batch / f"read/{number:02d}/step.json"
            step = json.loads(kept.read_text(encoding="utf-8")) if kept.is_file() else None
            if step and not _failed_before_reading(step):
                # Read already (an earlier sitting, or taken over from another run): nothing to wait a turn for.
                reads.append(Future())
                reads[-1].set_result(step)
            else:
                reads += desk.submit([partial(read_file, batch, number, item, files, before, options)])
        readers = [future.result() for future in reads]
    reading = round(time.monotonic() - reading_started)
    auditing_started = time.monotonic()
    done: dict[tuple[int, str], dict[str, Any]] = {}
    if not any(part.get("held") for part in readers):
        _freeze(batch)
        shared = _desk(batch, files, dossier=True)
        futures: dict[tuple[int, str], Future[Any]] = {}
        for number, target in enumerate(targets, 1):
            opening = f"{shared}\n\n---\n\n要审的文件：`{target['name']}`。\n\n"
            # The hardest-looking clause leads, so the long ones are not all left for the end.
            rules = sorted(target["rules"]["rules"], key=lambda rule: -len(rule["rule_to_check"]))
            calls = [partial(audit_clause, batch, number, target, rule, files, opening, options) for rule in rules]
            futures.update({(number, rule["id"]): future for rule, future in zip(rules, desk.submit(calls), strict=True)})
        done = {key: future.result() for key, future in futures.items()}
    auditing = round(time.monotonic() - auditing_started)
    waiting = sum(1 for part in [*readers, *done.values()] if part.get("held"))
    if waiting or len(done) < sum(len(target["rules"]["rules"]) for target in targets):
        # Wound down before the batch was through: what was settled is kept clause by clause, the batch has no outcome yet.
        return {"held": waiting or True, "targets": []}
    # A retry replaces a failed reading, but both attempts consumed time and may have used tokens.
    readers.extend(json.loads(path.read_text(encoding="utf-8")) for path in batch.glob("read/*/attempt-*/step.json"))
    results = []
    for number, target in enumerate(targets, 1):
        parts = [done[(number, rule["id"])] for rule in target["rules"]["rules"]]
        results.append(
            {
                "name": target["name"],
                "rows": [part["row"] for part in parts],
                "steps": [step for part in parts for step in part["steps"]] + [step for step in readers if step["file"] == target["name"]],
                "refused": sum(part["refused"] for part in parts),
                "looks": sum(part["looks"] for part in parts),
            }
        )
    audited = {target["name"] for target in targets}
    outcome = {
        "model": options.model,
        "thinking": options.thinking,
        "seconds": options.seconds,
        "concurrency": options.concurrency,
        "wall": {"total": round(time.monotonic() - started), "prepare": prepared["seconds"], "read": reading, "audit": auditing},
        "prepare": prepared,
        "notes": len(_jsonl(batch / "dossier.jsonl")),
        "other_steps": [step for step in readers if step["file"] not in audited],
        "targets": results,
    }
    (batch / "results.json").write_text(json.dumps(outcome, ensure_ascii=False, indent=1), encoding="utf-8")
    return outcome


def audit_batches(batches: list[Path], options: argparse.Namespace) -> list[dict[str, Any]]:
    """Every batch draws on the same desk, so the number of auditors at work is one limit for the whole run."""
    options.instructions = standing_instructions()
    desk = Desk(options.concurrency, record=batches[0].parent / CONCURRENCY if batches else None)
    # Each sitting tells the desk when the model service strains (see ``pi``).
    options.desk = desk
    try:
        # Limits apply to the whole run, independent of how many batches and files it contains.
        with ThreadPoolExecutor(4) as conversions, ThreadPoolExecutor(8) as vision, ThreadPoolExecutor(len(batches)) as batchwise:
            run_batch = partial(audit_batch, options=options, desk=desk, conversions=conversions, vision=None if options.no_transcribe else vision)
            return list(batchwise.map(run_batch, batches))
    finally:
        desk.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m auditor.run", description="审核一个或几个批次")
    parser.add_argument("batch", type=Path, nargs="+", help="含 batch.json 和 files/ 的目录；给几个就共用同一组审核代理")
    # Quality before time: by default nobody is stopped; a limit is for when time matters more.
    parser.add_argument("--seconds", type=int, default=0, help="审一条条款的时限，0 为不限；专审、裁决同此，质证为三分之二（至少 180）")
    parser.add_argument("--read-seconds", type=int, default=0, help="阅卷一份文件的时限，0 为不限")
    parser.add_argument("--concurrency", type=int, default=12, help="同时工作的审核代理数，所有批次合计")
    parser.add_argument("--no-read", action="store_true")
    parser.add_argument("--no-focus", action="store_true")
    parser.add_argument("--challenge", action="store_true", help="每条结论再由第二个审核代理质证，改判的交第三个裁决")
    parser.add_argument("--no-transcribe", action="store_true", help="准备阶段不预先转写扫描页和图片")
    options = parser.parse_args(argv)
    options.model, options.thinking = coding_settings(os.environ)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="pi-agent-") as home:
        prepare_pi(Path(home))
        options.pi_home = home
        outcomes = audit_batches([batch.resolve() for batch in options.batch], options)
    counts: dict[str, int] = {}
    for outcome in outcomes:
        for target in outcome["targets"]:
            for row in target["rows"]:
                status = "无输出" if row.get("unaudited") else row["status"]
                counts[status] = counts.get(status, 0) + 1
    print(json.dumps({"batches": len(outcomes), "statuses": counts, "seconds": round(time.monotonic() - started)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
