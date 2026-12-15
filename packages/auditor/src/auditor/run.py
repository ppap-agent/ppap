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
    step = pi(batch, work, "read", prompt, options=options, seconds=options.read_seconds, on_answer=on_answer)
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


_IDENTITY_TOPIC_RE = re.compile(r"标题|表名|文件|身份|零件|图号|版本|修订|工程更改|客户|供应商|表头|结构")
_CONFLICT_ID_TOPIC_RE = re.compile(r"零件号|图号|版本|修订|工程更改")
_TEXT_CHARS_RE = re.compile(r"[0-9A-Za-z\u4e00-\u9fff]")
_VISUAL_DESC_RE = re.compile(
    r"红色|蓝色|绿色|黑色|紫色|手写|打印|电子|左上角|右上角|左下角|右下角|中部|底部|顶部|印章|图章|公章|专用章|签章|章|签名|签字|勾选|方框|圆圈|圆形|三角形|菱形|符号|图标|字样|清晰|可见"
)


def _format_note(note: dict[str, Any]) -> str:
    sec = f"〔{note['section']}〕" if note.get("section") else ""
    return f"- [{note['file']} {note['where']}]{sec} {note['topic']}：{note['fact']}"


def _compact_outline(text: str, max_lines: int = 4) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith(("用 look ", "表格的图形", "look page "))]
    body = lines[1:] if len(lines) > 1 else lines
    if len(body) <= max_lines:
        return "；".join(body)
    return "；".join(body[:max_lines]) + f"（其余 {len(body) - max_lines} 项见 look outline）"


def _desk_context(batch: Path, files: list[dict[str, Any]]) -> tuple[dict[str, str], dict[str, list[dict[str, Any]]]]:
    task = Task(_workdir(batch, "desk", [{"name": item["name"], "path": item["path"], "role": "other"} for item in files]))
    task.cache, task.snapshot = batch / "cache", batch / SNAPSHOT
    outlines = {item["name"]: _outline(task, item["name"]) for item in files}
    notes_by_file: dict[str, list[dict[str, Any]]] = {item["name"]: [] for item in files}
    for note in task.notes():
        notes_by_file.setdefault(note["file"], []).append(note)
    return outlines, notes_by_file


def _desk(batch: Path, files: list[dict[str, Any]], dossier: bool) -> str:
    """What every reader prompt of the batch begins with: its files and their outlines."""
    outlines, notes_by_file = _desk_context(batch, files)
    listed = "\n".join(f"  - `{item['name']}`" for item in files)
    shown_outlines = "\n\n".join(f"#### `{item['name']}`\n\n```text\n{outlines[item['name']]}\n```" for item in files)
    parts = [f"本批文件（跨文件条款才用得到别的文件）：\n{listed}", f"各文件的概况（就是 `look outline 文件名` 的结果，不必再跑）：\n\n{shown_outlines}"]
    if dossier:
        all_notes = [note for item in files for note in notes_by_file.get(item["name"], ())]
        parts.append("案卷是空的。" if not all_notes else "案卷（阅卷时记下的事实，出处都重新核对过；用到关键事实时仍要自己到出处看一眼）：\n" + "\n".join(_format_note(n) for n in all_notes))
    return "\n\n".join(parts)


def _target_opening(files: list[dict[str, Any]], outlines: dict[str, str], notes_by_file: dict[str, list[dict[str, Any]]], target_name: str) -> str:
    """Target-layered opening shared by every clause of ``target_name``: full target outline & dossier, compact peer index."""
    listed = "\n".join(f"  - `{item['name']}`{'（本次要审的文件）' if item['name'] == target_name else ''}" for item in files)
    parts = [
        f"本批文件（跨文件条款才用得到别的文件）：\n{listed}",
        f"本次受审文件 `{target_name}` 的完整概况（`look outline {target_name}` 的结果，不必再跑）：\n\n```text\n{outlines.get(target_name, '')}\n```",
    ]
    target_notes = notes_by_file.get(target_name, [])
    if target_notes:
        parts.append(f"本次受审文件 `{target_name}` 的案卷事实（关键事实仍要回到出处核对）：\n" + "\n".join(_format_note(n) for n in target_notes))
    else:
        parts.append(f"本次受审文件 `{target_name}` 在案卷中没有预先记录。")
    peers = [item["name"] for item in files if item["name"] != target_name]
    if peers:
        peer_blocks = []
        for peer in peers:
            p_notes = notes_by_file.get(peer, [])
            key_notes = [n for n in p_notes if _IDENTITY_TOPIC_RE.search(n["topic"]) or n.get("section") in ("表头区", "图框区", "封面")][:6]
            if not key_notes:
                key_notes = p_notes[:4]
            rest_count = len(p_notes) - len(key_notes)
            lines = [f"- `{peer}`：{_compact_outline(outlines.get(peer, ''))}"]
            lines.extend(f"  {_format_note(n)}" for n in key_notes)
            if rest_count > 0:
                lines.append(f"  - （另有 {rest_count} 条细目，跨文件核对需要时用 `look notes {peer}` 查看）")
            peer_blocks.append("\n".join(lines))
        parts.append("同批其他文件的概况摘要与身份索引（跨文件条款按此定位关联文件；需要某份关联文件的完整概况用 `look outline 文件名`，完整案卷用 `look notes 文件名`）：\n" + "\n".join(peer_blocks))
    return "\n\n".join(parts) + f"\n\n---\n\n要审的文件：`{target_name}`。\n\n"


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


def _bigram_overlap(needle: str, haystack: str) -> float:
    if not needle:
        return 1.0
    pairs = {needle[index : index + 2] for index in range(len(needle) - 1)} or {needle}
    return sum(1 for pair in pairs if pair in haystack) / len(pairs)


def _confirm_seen(task: Task, verdict: dict[str, Any], limit: int = 40) -> list[str]:
    """Have the vision model transcribe what a 'seen' citation points at, and note whether it reads the same.

    Returns human-readable conflict descriptions whenever both the auditor's quote and the independent
    transcription contain substantive text that disagrees, so selective challenge can re-verify the image.
    """
    done: dict[tuple[str, str, str], str] = {}
    conflicts: list[str] = []
    seen_conflicts: set[tuple[str, str, str, str]] = set()
    for point in verdict["points"]:
        for item in point["evidence"]:
            if item.get("verified") != "seen":
                continue
            key = (item["file"], item["where"], item.get("clip", ""))
            if key not in done:
                if len(done) >= limit:
                    continue
                try:
                    original = task.original(item["file"])
                    if item["where"].startswith("page:"):
                        done[key] = squeeze(transcribe(original.render(int(item["where"][5:]), 200, parse_clip(item.get("clip")))))
                    else:
                        done[key] = squeeze(transcribe(original.picture(item["where"].removeprefix("image:"))))
                except (Unreadable, ValueError):
                    continue
            quote = squeeze(item["quote"])
            agrees = _bigram_overlap(quote, done[key]) >= 0.6
            item["transcription_agrees"] = agrees
            if not agrees:
                q_text = "".join(_TEXT_CHARS_RE.findall(quote)).casefold()
                t_text = "".join(_TEXT_CHARS_RE.findall(done[key].replace("□", ""))).casefold()
                if len(q_text) >= 2 and len(t_text) >= 2:
                    codes = [code.casefold() for code in re.findall(r"[0-9A-Za-z]{2,}", quote)]
                    q_core = _VISUAL_DESC_RE.sub("", q_text)
                    code_conflict = bool(codes) and any(code not in t_text for code in codes)
                    cjk_conflict = len(q_core) >= 2 and _bigram_overlap(q_core, t_text) < 0.6 and _bigram_overlap(t_text, q_core) < 0.8
                    if code_conflict or cjk_conflict:
                        item["transcription_conflict"] = True
                        ckey = (*key, q_text)
                        if ckey not in seen_conflicts:
                            seen_conflicts.add(ckey)
                            clip_label = f" ({item['clip']})" if item.get("clip") else ""
                            conflicts.append(f"{item['file']} {item['where']}{clip_label} 所见引文 {item['quote']!r} 与独立视觉转写不一致")
    return conflicts


def _challenge_mode(options: argparse.Namespace) -> str:
    if getattr(options, "no_challenge", False):
        return "off"
    if getattr(options, "challenge", False) is True:
        return "all"
    mode = getattr(options, "challenge_mode", None)
    return mode if mode in ("off", "auto", "all") else "off"


def _clause_intrinsic_risks(verdict: dict[str, Any] | None, target_notes: list[dict[str, Any]], visual_conflicts: list[str]) -> list[str]:
    if not verdict:
        return []
    risks: list[str] = []
    if visual_conflicts:
        risks.append("视觉所见引文与独立转写存在文字差异：" + "；".join(visual_conflicts[:3]))
    for point in verdict.get("points", ()):
        if point.get("result") == "unmet" and point.get("basis") == "absence":
            searched_files = {s["file"] for s in point.get("searched", ())}
            if point.get("scope") == "batch" or len(searched_files) > 1:
                risks.append(f"要点「{point['need'][:24]}」基于跨文件或全批缺失（absence）判不通过，需独立复核候选原件身份与覆盖")
                break
    if verdict["status"] in ("PASS", "NA") and target_notes:
        by_topic: dict[str, set[str]] = {}
        for note in target_notes:
            if _CONFLICT_ID_TOPIC_RE.search(note["topic"]):
                key = squeeze(note["topic"]).casefold()
                val = squeeze(note.get("quote") or note.get("fact") or "").casefold()
                if val:
                    by_topic.setdefault(key, set()).add(val)
        multi = [topic for topic, vals in by_topic.items() if len(vals) >= 2]
        if multi:
            risks.append(f"案卷记录本文件存在多组不同标识值（{'、'.join(multi[:3])}），需核实 {verdict['status']} 所依据的对象与范围是否无偏")
    return risks


def _detect_target_risks(target_notes: list[dict[str, Any]], states: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    risks: dict[str, list[str]] = {}
    for clause, state in states.items():
        first = state.get("first")
        if first:
            found = _clause_intrinsic_risks(first, target_notes, state.get("visual_conflicts", []))
            if found:
                risks[clause] = found

    # Reconcile premises and concrete cell/location observations across sibling clauses of the same target.
    premise_by_topic: dict[str, dict[str, set[str]]] = {}
    coord_outcomes: dict[tuple[str, str], dict[str, set[str]]] = {}
    identity_unknown_clauses: list[str] = []
    for clause, state in states.items():
        first = state.get("first")
        if not first:
            continue
        for prem in first.get("premises", ()):
            t_key = squeeze(prem["topic"]).casefold()
            v_key = squeeze(prem["value"]).casefold()
            premise_by_topic.setdefault(t_key, {}).setdefault(v_key, set()).add(clause)
        for point in first.get("points", ()):
            res = point.get("result", "")
            if res == "unknown" and _CONFLICT_ID_TOPIC_RE.search(f"{point.get('need', '')} {point.get('why', '')}"):
                identity_unknown_clauses.append(clause)
            for item in point.get("evidence", ()):
                where = item.get("where", "")
                if ("!" in where and ":" not in where) or where.startswith(("paragraph:", "table:", "image:")):
                    coord_outcomes.setdefault((item["file"], where), {}).setdefault(res, set()).add(clause)

    for topic, values in premise_by_topic.items():
        if len(values) >= 2:
            involved = sorted({c for cs in values.values() for c in cs})
            for clause in involved:
                risks.setdefault(clause, []).append(f"同文件兄弟条款（{'、'.join(involved[:4])}）在前提「{topic}」上取值不一致")

    for (fname, where), by_res in coord_outcomes.items():
        if "met" in by_res and ("unmet" in by_res or "unknown" in by_res):
            involved = sorted({c for cs in by_res.values() for c in cs})
            for clause in involved:
                risks.setdefault(clause, []).append(f"同文件兄弟条款在原件同一位置 {fname} {where} 上给出了相反核对结果")

    if identity_unknown_clauses:
        flagged_by = "、".join(identity_unknown_clauses[:3])
        for clause, state in states.items():
            first = state.get("first")
            if first and first["status"] in ("PASS", "NA") and clause not in identity_unknown_clauses:
                risks.setdefault(clause, []).append(f"同文件兄弟条款（{flagged_by}）报告文件标识/版本前提无法唯一确定，需复核本条 {first['status']} 的身份前提")

    return risks


def _first_pass_clause(
    batch: Path,
    number: int,
    target: dict[str, Any],
    rule: dict[str, Any],
    files: list[dict[str, Any]],
    opening: str,
    options: argparse.Namespace,
    on_answer: Callable[[], None] | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    clause = rule["id"]
    listed = [{"name": item["name"], "path": item["path"], "role": "target" if item["name"] == target["name"] else "other"} for item in files]
    work = _workdir(batch, f"audits/{number:02d}/{re.sub(r'[^0-9A-Za-z]+', '-', clause)}", listed, clause)
    kept = work / "result.json"
    latest = kept if kept.is_file() else max(work.glob("attempt-*/result.json"), default=None)
    previous = dict(json.loads(latest.read_text(encoding="utf-8"))) if latest else {}
    if previous and not previous["row"].get("unaudited"):
        return {"settled": previous}
    if held(batch):
        return {"held": True}
    _archive_attempt(work, kept)
    task = Task(work)
    task.cache = batch / "cache"
    (work / "clauses.json").write_text(json.dumps(target["rules"], ensure_ascii=False, indent=1), encoding="utf-8")
    brief = {"clause": clause, "category": rule.get("category") or "", "rule": rule["rule_to_check"]}
    steps: list[dict[str, Any]] = []

    def sit(phase: str, prompt: str, *, carry_on: bool = False) -> None:
        nonlocal on_answer
        session = "audit" if carry_on else phase
        answers = ("audit", phase) if carry_on else (phase,)
        steps.append(pi(batch, work, phase, prompt, options=options, seconds=options.seconds, carry_on=carry_on, session=session, answers_for=answers, on_answer=on_answer))
        on_answer = None
        if steps[-1]["timed_out"] and clause not in task.recorded():
            steps.append(pi(batch, work, phase, _prompt("close", clause=clause), options=options, seconds=CLOSE, closing=True, session=session, answers_for=answers))

    failed = False
    first = None
    visual_conflicts: list[str] = []
    try:
        sit("audit", opening + _prompt("audit", **brief, seconds=_told(options.seconds)))
        if clause not in task.recorded() and not options.no_focus:
            seconds = _told(options.seconds)
            early = seconds // 2 if seconds else None
            if any((work / "logs" / "session-audit").glob("*.jsonl")):
                sit("focus", _prompt("focus", clause=clause, seconds=seconds, early=early), carry_on=True)
            else:
                sit("focus", opening + _prompt("audit", **brief, seconds=seconds) + "\n\n" + _prompt("focus", clause=clause, seconds=seconds, early=early))
        first = task.recorded().get(clause)
        if first:
            try:
                visual_conflicts = _confirm_seen(task, first)
            except Exception:
                visual_conflicts = []
    except KeyboardInterrupt:
        raise
    except Exception as error:
        failed = True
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
    return {
        "batch": batch,
        "clause": clause,
        "work": work,
        "kept": kept,
        "previous": previous,
        "task": task,
        "brief": brief,
        "steps": steps,
        "first": first,
        "visual_conflicts": visual_conflicts,
        "failed": failed,
        "disputed": False,
        "started": started,
    }


def _run_challenge_clause(
    state: dict[str, Any],
    opening: str,
    options: argparse.Namespace,
    triggers: list[str],
    on_answer: Callable[[], None] | None = None,
) -> None:
    if state.get("failed") or not state.get("first") or held(state["batch"]):
        return
    batch, work, task, brief, clause, first = state["batch"], state["work"], state["task"], state["brief"], state["clause"], state["first"]
    steps: list[dict[str, Any]] = state["steps"]
    try:
        budget = max(180, options.seconds * 2 // 3) if options.seconds else 0
        verdict = json.dumps(first, ensure_ascii=False, indent=1)
        risk_note = ("\n<触发质证的风险信号>\n" + "\n".join(f"- {item}" for item in triggers) + "\n</触发质证的风险信号>\n") if triggers else ""
        steps.append(
            pi(batch, work, "challenge", opening + _prompt("challenge", **brief, verdict=verdict, risk_note=risk_note, seconds=_told(budget)), options=options, seconds=budget, on_answer=on_answer)
        )
        second = task.recorded().get(clause)
        if second and second.get("phase") == "challenge" and second["status"] != first["status"]:
            state["disputed"] = True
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
    except KeyboardInterrupt:
        raise
    except Exception as error:
        state["failed"] = True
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


def _finalize_clause(state: dict[str, Any], *, should_challenge: bool, triggers: list[str]) -> dict[str, Any]:
    if "settled" in state:
        return state["settled"]
    if state.get("held"):
        return {"held": True}
    clause, work, kept, previous, task = state["clause"], state["work"], state["kept"], state["previous"], state["task"]
    first = None if state["failed"] else state["first"]
    final = None if state["failed"] else task.recorded().get(clause)
    disputed = False if state["failed"] else state["disputed"]
    if final and final is not first:
        try:
            _confirm_seen(task, final)
        except Exception:
            pass
    elif final and first and final["status"] == first["status"] and final.get("phase") == first.get("phase"):
        # Preserve transcription_agrees already computed on first.
        final = first
    upheld = task.upheld()
    row: dict[str, Any] = {"clause": clause}
    if final is None:
        row.update(status="UNABLE", reason="审核代理没有提交有效结论。", points=[], unaudited=True)
    else:
        row.update(status=final["status"], reason=final["reason"], points=[task.exchange_point(point) for point in final["points"]], settled_by=final.get("phase"))
        if final.get("premises"):
            row["premises"] = final["premises"]
    if first:
        row["first_status"] = first["status"]
        if should_challenge:
            row["challenged"] = clause in upheld or final is not None and final.get("phase") in ("challenge", "arbitrate")
            if triggers:
                row["challenge_triggers"] = triggers
    if clause in upheld:
        row["upheld"] = upheld[clause]
    if disputed:
        row["disputed"] = True
    row["seconds"] = previous.get("row", {}).get("seconds", 0) + round(time.monotonic() - state["started"])
    seen = work / ".audit" / "seen.jsonl"
    result = {
        "row": row,
        "steps": [*previous.get("steps", []), *({**step, "clause": clause} for step in state["steps"])],
        "refused": previous.get("refused", 0) + task.refused(),
        "looks": previous.get("looks", 0) + len(_jsonl(seen)),
    }
    part = kept.with_suffix(".part")
    part.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    part.replace(kept)
    return result


def audit_clause(
    batch: Path, number: int, target: dict[str, Any], rule: dict[str, Any], files: list[dict[str, Any]], opening: str, options: argparse.Namespace, on_answer: Callable[[], None] | None = None
) -> dict[str, Any]:
    """One clause of one target through the workflow. Never raises: a failed step leaves the clause without a verdict."""
    state = _first_pass_clause(batch, number, target, rule, files, opening, options, on_answer)
    if "settled" in state or state.get("held"):
        return state.get("settled", state)
    mode = _challenge_mode(options)
    triggers = _clause_intrinsic_risks(state.get("first"), [], state.get("visual_conflicts", [])) if mode == "auto" else []
    should_challenge = bool(state.get("first")) and (mode == "all" or (mode == "auto" and bool(triggers)))
    if should_challenge:
        _run_challenge_clause(state, opening, options, triggers)
    return _finalize_clause(state, should_challenge=should_challenge, triggers=triggers)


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
        ordered_reads: dict[int, Future[Any] | dict[str, Any]] = {}
        pending_numbers: list[int] = []
        pending_calls: list[Callable[[Callable[[], None]], Any]] = []
        for number, item in enumerate(files, 1):
            kept = batch / f"read/{number:02d}/step.json"
            step = json.loads(kept.read_text(encoding="utf-8")) if kept.is_file() else None
            if step and not _failed_before_reading(step):
                # Read already (an earlier sitting, or taken over from another run): nothing to wait a turn for.
                ordered_reads[number] = step
            else:
                pending_numbers.append(number)
                pending_calls.append(partial(read_file, batch, number, item, files, before, options))
        if pending_calls:
            for number, future in zip(pending_numbers, desk.submit(pending_calls), strict=True):
                ordered_reads[number] = future
        readers = [entry.result() if isinstance(entry, Future) else entry for number in range(1, len(files) + 1) for entry in (ordered_reads[number],)]
    reading = round(time.monotonic() - reading_started)
    auditing_started = time.monotonic()
    done: dict[tuple[int, str], dict[str, Any]] = {}
    if not any(part.get("held") for part in readers):
        _freeze(batch)
        outlines, notes_by_file = _desk_context(batch, files)
        mode = _challenge_mode(options)
        target_batches: list[tuple[int, dict[str, Any], str, list[dict[str, Any]], dict[str, Future[Any]]]] = []
        for number, target in enumerate(targets, 1):
            opening = _target_opening(files, outlines, notes_by_file, target["name"])
            # The hardest-looking clause leads, so the long ones are not all left for the end.
            rules = sorted(target["rules"]["rules"], key=lambda rule: -len(rule["rule_to_check"]))
            calls = [partial(_first_pass_clause, batch, number, target, rule, files, opening, options) for rule in rules]
            first_futures = {rule["id"]: future for rule, future in zip(rules, desk.submit(calls), strict=True)}
            target_batches.append((number, target, opening, rules, first_futures))
        for number, target, opening, rules, first_futures in target_batches:
            states = {clause: future.result() for clause, future in first_futures.items()}
            active_states = {clause: st for clause, st in states.items() if "settled" not in st and not st.get("held")}
            risks = _detect_target_risks(notes_by_file.get(target["name"], []), active_states) if mode == "auto" else {}
            to_challenge = [clause for clause, st in active_states.items() if st.get("first") and (mode == "all" or (mode == "auto" and bool(risks.get(clause))))]
            if to_challenge:
                challenge_calls = [partial(_run_challenge_clause, active_states[clause], opening, options, risks.get(clause, [])) for clause in to_challenge]
                for future in desk.submit(challenge_calls):
                    future.result()
            challenged_set = set(to_challenge)
            for rule in rules:
                cid = rule["id"]
                done[(number, cid)] = _finalize_clause(states[cid], should_challenge=cid in challenged_set, triggers=risks.get(cid, []))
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
    created_instructions = not getattr(options, "instructions", None)
    if created_instructions:
        options.instructions = standing_instructions()
    desk = Desk(options.concurrency, record=batches[0].parent / CONCURRENCY if batches else None)
    # Each sitting tells the desk when the model service strains (see ``pi``).
    options.desk = desk
    default_active = 1 if options.concurrency <= 4 else 2
    batch_workers = min(max(1, len(batches)), max(1, int(getattr(options, "batch_concurrency", None) or default_active)))
    try:
        # Keep active concurrent batches bounded so one batch's shared prompt prefix warms and stays hot on the desk.
        with ThreadPoolExecutor(4) as conversions, ThreadPoolExecutor(8) as vision, ThreadPoolExecutor(batch_workers) as batchwise:
            run_batch = partial(audit_batch, options=options, desk=desk, conversions=conversions, vision=None if options.no_transcribe else vision)
            return list(batchwise.map(run_batch, batches))
    finally:
        desk.close()
        if created_instructions and getattr(options, "instructions", None):
            Path(options.instructions).unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m auditor.run", description="审核一个或几个批次")
    parser.add_argument("batch", type=Path, nargs="+", help="含 batch.json 和 files/ 的目录；给几个就共用同一组审核代理")
    # Quality before time: by default nobody is stopped; a limit is for when time matters more.
    parser.add_argument("--seconds", type=int, default=0, help="审一条条款的时限，0 为不限；专审、裁决同此，质证为三分之二（至少 180）")
    parser.add_argument("--read-seconds", type=int, default=0, help="阅卷一份文件的时限，0 为不限")
    parser.add_argument("--concurrency", type=int, default=12, help="同时工作的审核代理数，所有批次合计")
    parser.add_argument("--batch-concurrency", type=int, default=0, help="同时排上调度台的最大批次数（0 为自动按 1–2 个批次内聚预热缓存）")
    parser.add_argument("--no-read", action="store_true")
    parser.add_argument("--no-focus", action="store_true")
    parser.add_argument("--challenge", action="store_true", help="强制每条结论再由第二个审核代理质证，改判的交第三个裁决")
    parser.add_argument("--no-challenge", action="store_true", help="关闭一切质证（含高风险触发式定向质证）")
    parser.add_argument("--challenge-mode", choices=("off", "auto", "all"), default="auto", help="质证策略：auto 按高风险信号定向触发（默认），all 全量质证，off 关闭")
    parser.add_argument("--no-transcribe", action="store_true", help="准备阶段不预先转写扫描页和图片")
    options = parser.parse_args(argv)
    options.model, options.thinking = coding_settings(os.environ)
    resolved = [batch.resolve() for batch in options.batch]
    if resolved and not os.environ.get("AUDIT_VISION_USAGE"):
        os.environ["AUDIT_VISION_USAGE"] = str((resolved[0] if len(resolved) == 1 else resolved[0].parent) / "vision-usage.jsonl")
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="pi-agent-") as home:
        prepare_pi(Path(home))
        options.pi_home = home
        outcomes = audit_batches(resolved, options)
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
