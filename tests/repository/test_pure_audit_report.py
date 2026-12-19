"""Only actual judgments can agree with a benchmark reference."""

import json
import os
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

BENCH = Path(__file__).resolve().parents[2] / "bench/pure-audit/eval.py"


def test_visual_cache_is_part_of_input_and_missing_usage_is_unpriced(tmp_path):
    usage = runpy.run_path(str(BENCH))["_vision_usage"]
    rates = {"vision": {"input": 2, "cached_input": 1, "output": 10}}
    assert usage(tmp_path, rates) is None
    known = {"model": "vision", "input_tokens": 50, "cached_tokens": 10, "output_tokens": 7}
    attempts = [known, {**known, "outcome": "no_response", "output_tokens": None}, {"outcome": "queue_expired"}, {"outcome": "connect_failed"}]
    (tmp_path / "vision-usage.jsonl").write_text("".join(json.dumps(item) + "\n" for item in attempts))
    assert usage(tmp_path, rates) == {"requests": 2, "not_sent": 2, "unpriced": 1, "priced_usd": 0.00016}


def test_failed_sessions_and_missing_batches_cannot_score_as_unable(tmp_path, monkeypatch):
    summary = runpy.run_path(str(BENCH))["_summary"]
    batches = ["answered", "failed", "missing", "not_selected"]
    given = {
        "reference": {(batch, "file", "A:1"): {"verdict": "UNABLE", "reason": ""} for batch in batches},
        "targets": {(batch, "file"): {"document_type": "A", "rules": [{"id": "A:1"}]} for batch in batches},
        "label": "example",
        "human": False,
    }
    monkeypatch.setitem(summary.__globals__, "compared", lambda meta: given)
    meta = {"name": "example", "batches": batches[:3], "model": "unpriced", "thinking": "high", "seconds": 0, "challenge": False}
    (tmp_path / "meta.json").write_text(json.dumps(meta))
    answer = {"kind": "verdict", "batch": "answered", "file": "file", "clause": "A:1", "status": "UNABLE", "reason": "unknown"}
    rows = [answer, {**answer, "batch": "failed", "unaudited": True}, {"kind": "failed", "batch": "missing"}]
    (tmp_path / "results.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))

    result, _, verdicts = summary(tmp_path)
    assert result["rows"] == 3 and result["unaudited"] == 2
    assert result["agree"] == result["agree_first"] == 1
    assert result["statuses"] == {"UNABLE": 1}
    assert result["types"]["A"] == result["clauses"]["A:1"] == {"rows": 3, "unaudited": 2, "agree": 1, "pass_ng": 0}
    assert set(verdicts) == {("answered", "file", "A:1")}

    # A missing reference does not remove an assignment from the denominator for completed work.
    given["targets"]["answered", "file"]["rules"].append({"id": "A:2"})
    result, _, _ = summary(tmp_path)
    assert (result["planned"], result["rows"], result["without_reference"], result["unaudited"]) == (4, 3, 1, 3)
    with (tmp_path / "results.jsonl").open("a") as handle:
        handle.write(json.dumps({**answer, "clause": "A:2", "status": "PASS"}) + "\n")
    result, _, _ = summary(tmp_path)
    assert result["unaudited"] == 2 and result["agree"] == 1
    assert result["statuses"] == {"UNABLE": 1, "PASS": 1}

    with (tmp_path / "results.jsonl").open("a") as handle:
        handle.write(json.dumps({**answer, "status": "PASS"}) + "\n")
    with pytest.raises(SystemExit, match="多个有效结论"):
        summary(tmp_path)


def test_cost_uses_individual_requests_and_counts_shared_reading_only_once(tmp_path, monkeypatch):
    summary = runpy.run_path(str(BENCH))["_summary"]
    monkeypatch.setitem(summary.__globals__, "compared", lambda meta: {"reference": {}, "targets": {}, "label": "example", "human": False})
    prices = tmp_path / "prices.json"
    monkeypatch.setitem(summary.__globals__, "PRICES", prices)
    rate = {"input": 1, "cached_input": 0.1, "cache_write": 1.25, "output": 5}
    long = {"input": 2, "cached_input": 0.2, "cache_write": 2.5, "output": 7.5}
    prices.write_text(json.dumps({"models": {"model": {**rate, "long_prompt_tokens": 1000, "long": long}}}))
    meta = {"name": "example", "batches": ["batch"], "model": "local/model", "thinking": "high", "seconds": 0, "challenge": False}
    (tmp_path / "meta.json").write_text(json.dumps(meta))
    short = {"input_tokens": 500, "cached_input_tokens": 400, "cache_write_tokens": 100, "output_tokens": 10}
    requests = [{key: 0 for key in short}, short, {**short, "cached_input_tokens": 401}]
    totals = {key: sum(req[key] for req in requests) for key in short}
    step = {**totals, "request_tokens": requests, "phase": "audit", "requests": 3, "seconds": 1, "tool_calls": 0, "timed_out": False, "recovered_error": "no response"}
    row = {"kind": "file", "batch": "batch", "file": "file", "document_type": "A", "refused": 0, "looks": 0, "steps": [step, step, {**step, "reused": True}]}
    (tmp_path / "results.jsonl").write_text(json.dumps(row) + "\n")
    result, _, _ = summary(tmp_path)
    expected = 2 * (715 + 1405.2) / 1e6
    assert result["cost_usd"] == pytest.approx(expected)
    assert result["phases"]["audit"]["cost_usd"] == pytest.approx(expected)
    assert result["tokens"]["cache_write_tokens"] == 400
    assert result["missing_coding_usage"] == 2
    assert result["session_errors"] == {"no response": 2}

    # A connection failure can stop a batch before results.json exists, after
    # billable work and a continuation. A clause's latest result includes its retries.
    monkeypatch.setitem(summary.__globals__, "_container_state", lambda name: None)
    for subdir in ("read/01", "read/01/attempt-1", "read/02", "audits/01/A-1", "audits/01/A-1/attempt-1"):
        dest = tmp_path / "batch-01" / subdir
        dest.mkdir(parents=True)
        if subdir.startswith("read"):
            (dest / "step.json").write_text(json.dumps({**step, "phase": "read", "reused": subdir == "read/02"}))
        else:
            (dest / "result.json").write_text(json.dumps({"steps": [step]}))
    (tmp_path / "wall.json").write_text("[253]")
    summary.__globals__["collect"](tmp_path, quiet=True)
    result, _, _ = summary(tmp_path)
    assert result["failed_batches"] == ["batch"] and not result["statuses"]
    assert result["wall"] == {"total": 253}
    assert result["cost_usd"] == pytest.approx(expected * 1.5)
    assert result["missing_coding_usage"] == 3

    # No final clause result was saved before the host stopped. Log collection
    # must not turn a partial reply into either a verdict or a free request.
    interrupted = tmp_path / "batch-01/audits/01/A-2"
    (interrupted / "logs/session-audit").mkdir(parents=True)
    (interrupted / "clause.txt").write_text("A:2")
    (interrupted / "files.json").write_text("[]")
    (interrupted / "logs/audit.jsonl").write_text('{"type":"message_end","message":{"role":"assistant","usage":{"input":251}}}\n')
    (interrupted / ".audit").mkdir()
    for turn in (1, 2):
        # A continuation appends to the role's log. The first checkpoint
        # remains in place if the host dies again before the new one lands.
        with (interrupted / "logs/focus.jsonl").open("a") as stream:
            stream.write('{"type":"message_start","message":{"role":"assistant"}}\n')
            stream.write('{"type":"message_end","message":{"role":"assistant","usage":{"output":11}}}\n')
            stream.write('{"type":"message_start","message":{"role":"assistant"}}\n')
        for name in ("seen", "looks", "refused"):
            with (interrupted / f".audit/{name}.jsonl").open("a") as stream:
                stream.write('{"phase":"focus","seconds":5}\n')
        for _ in range(2):
            summary.__globals__["collect"](tmp_path, quiet=True)
            result, _, _ = summary(tmp_path)
            assert result["missing_coding_usage"] == 3 + turn and not result["statuses"]
            assert result["cost_usd"] == pytest.approx(expected * 1.5 + (251 + 55 * turn) * 1e-6)
            checkpoint = json.loads((interrupted / "result.json").read_text())
            assert checkpoint["looks"] == checkpoint["refused"] == turn
            assert sum(s["look_seconds"] for s in checkpoint["steps"]) == turn * 5
            assert checkpoint["row"]["unaudited"] and checkpoint["row"]["pending_review"] == "audit"


def test_resumed_frozen_runner_can_leave_both_clause_and_batch_receipts_stale(tmp_path, monkeypatch):
    collect = runpy.run_path(str(BENCH))["collect"]
    monkeypatch.setitem(collect.__globals__, "_container_state", lambda name: None)
    batch = tmp_path / "batch-01"
    work = batch / "audits/01/A-2"
    (work / "logs").mkdir(parents=True)
    (work / "clause.txt").write_text("A:2")
    (work / "files.json").write_text("[]")
    (batch / "names.json").write_text('{"01.xlsx":"book"}')
    (tmp_path / "meta.json").write_text('{"name":"demo","thinking":"high","batches":["batch"],"types":{"batch":{"book":"A"}}}')
    row = {"clause": "A:2", "unaudited": True, "pending_review": "audit"}
    # One separate attempt, then two sittings of the same audit. A copy of
    # the receipt without logs is not an additional attempt.
    archived = work / "attempt-1"
    (archived / "logs").mkdir(parents=True)
    previous = {"row": row, "steps": [{"phase": "audit", "input_tokens": 7}], "looks": 0, "refused": 0}
    (archived / "result.json").write_text(json.dumps(previous))
    previous["steps"].append({"phase": "audit", "input_tokens": 23, "unconfirmed_requests": 1})
    (work / "attempt-2").mkdir()
    (work / "attempt-2/result.json").write_text(json.dumps(previous))
    kept = work / "result.json"
    kept.write_text(json.dumps(previous))
    os.utime(kept, (1, 1))
    target = {"name": "01.xlsx", "rows": [row], "steps": [*previous["steps"], {"phase": "read", "file": "01.xlsx", "input_tokens": 3}], "looks": 0, "refused": 0}
    (batch / "results.json").write_text(json.dumps({"targets": [target], "other_steps": [], "prepare": {}, "notes": 0, "wall": {}}))
    for phase, tokens in (("audit", 23), ("focus", 11)):
        response = {"type": "message_end", "message": {"role": "assistant", "usage": {"input": tokens}}}
        (work / f"logs/{phase}.jsonl").write_text(json.dumps(response) + '\n{"type":"message_start","message":{"role":"assistant"}}\n')
    for _ in range(2):
        collect(tmp_path, quiet=True)
        rows = [json.loads(line) for line in (tmp_path / "results.jsonl").read_text().splitlines()]
        steps = next(row["steps"] for row in rows if row["kind"] == "file")
        assert sum(s["input_tokens"] for s in steps) == 7 + 23 + 11 + 3
        assert sum(s.get("unconfirmed_requests", 0) for s in steps) == 2
        assert next(row["unaudited"] for row in rows if row["kind"] == "verdict")


@pytest.fixture
def blind_run(tmp_path, monkeypatch):
    env = runpy.run_path(str(BENCH))["main"].__globals__
    monkeypatch.setitem(env, "HERE", tmp_path)
    monkeypatch.setitem(env, "ROOT", tmp_path)
    monkeypatch.setitem(env, "_main_checkout", lambda: tmp_path)
    monkeypatch.setitem(env, "_container_state", lambda name: None)
    monkeypatch.setenv("PPAP_MODEL_VISION_MODEL", "vision")
    monkeypatch.setitem(env, "_environment", lambda checkout: {"PPAP_MODEL_VISION_MODEL": os.environ["PPAP_MODEL_VISION_MODEL"]})
    monkeypatch.setitem(env, "coding_settings", lambda config: ("local/model", "high"))
    source = "answer-in-filename.xlsx"
    batch = "answer-in-batch"
    (tmp_path / source).write_bytes(b"sample")
    (tmp_path / "other.xlsx").write_bytes(b"companion")

    def benchmark():
        return {
            "baseline": "current",
            "batches": [batch],
            "files": {batch: [source, "other.xlsx"]},
            "targets": {
                (batch, source): {"title": "process", "document_type": "doc-unit", "rules": [{"id": "A:1"}, {"id": "A:2"}]},
                (batch, "other.xlsx"): {"title": "plan", "document_type": "doc-body", "rules": [{"id": "B:1"}]},
            },
            "reference": {(batch, source, "A:1"): {"verdict": "NG", "reason": "hidden-reason"}},
        }

    monkeypatch.setitem(env, "_benchmark", benchmark)
    commands = []

    def record(args, **kwargs):
        commands.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="")

    monkeypatch.setattr(subprocess, "run", record)

    def start(*args):
        commands.clear()
        monkeypatch.setattr(sys, "argv", ["eval.py", *args])
        env["main"]()
        command = next(args for args in commands if args[:2] == ["docker", "run"])
        assert "--init" in command
        mounts = [Path(command[i + 1].split(":")[0]) for i, option in enumerate(command) if option == "-v"]
        visible = [path for mount in mounts for path in mount.rglob("*") if path.is_file()]
        for path in visible:
            assert all(hint not in path.name and hint not in path.read_text() for hint in (source, batch, "hidden-reason", "plan", "process", "doc-unit", "doc-body"))
        return next(path.parent for path in visible if path.name == "batch.json")

    return start


def test_new_audit_resume_and_retry_only_expose_neutral_files_and_related_rules(blind_run, tmp_path):
    options = ["run", "--all", "--detach", "--name"]
    first = blind_run(*options, "first")
    assert blind_run("resume", "first") == first
    (first / "dossier-v0.jsonl").write_text("reader snapshot")
    (first / "dossier.jsonl").write_text("audit opinion")
    (first / "results.json").write_text("previous verdict")
    rows = tmp_path / "rows.jsonl"
    rows.write_text(json.dumps(["answer-in-batch", "answer-in-filename.xlsx", "A:1"]) + "\n")
    second = blind_run(*options, "second", "--rows", str(rows), "--reading-from", "first")
    spec = json.loads((second / "batch.json").read_text())
    assert len(spec["files"]) == 2
    (target,) = spec["targets"]
    assert target["rules"]["rules"] == [{"id": "A:1"}]
    assert {"id": "A:2"} in target["rules"]["context"]
    assert (second / "dossier.jsonl").read_text() == "reader snapshot"
    assert not (second / "results.json").exists()


def test_changed_or_unbound_benchmark_preserves_the_original_report(blind_run):
    run = blind_run("run", "--all", "--detach", "--name", "first").parent
    original = {"rows": 2, "agree": 1}
    (run / "summary.json").write_text(json.dumps(original))
    (run / "results.jsonl").write_text("")
    meta = json.loads((run / "meta.json").read_text())
    for baseline in ("previous", None):
        if baseline:
            meta["baseline"] = baseline
        else:
            del meta["baseline"]
        (run / "meta.json").write_text(json.dumps(meta))
        for command in (["resume", "first"], ["run", "--all", "--name", "first", "--resume"], ["finish", "first"], ["report", str(run)]):
            with pytest.raises(SystemExit, match="基准"):
                blind_run(*command)
        assert json.loads((run / "summary.json").read_text()) == original
        assert (run / "results.jsonl").read_text() == ""


def test_without_readers_only_originals_and_their_views_are_reused(blind_run):
    options = ["run", "--all", "--detach", "--name"]
    first = blind_run(*options, "first")
    (first / "dossier-v0.jsonl").write_text("reader snapshot")
    (first / "cache").mkdir()
    (first / "cache" / "view.txt").write_text("transcription")
    (first / "read" / "01").mkdir(parents=True)
    (first / "read" / "01" / "step.json").write_text("{}")
    second = blind_run(*options, "second", "--no-read", "--reading-from", "first")
    assert [f["path"] for f in json.loads((second / "batch.json").read_text())["files"]] == ["files/01.xlsx", "files/02.xlsx"]
    assert (second / "files" / "02.xlsx").read_bytes() == b"companion"
    assert (second / "cache" / "view.txt").read_text() == "transcription"
    assert not (second / "read").exists() and not list(second.glob("dossier*"))
    with pytest.raises(SystemExit, match="阅卷方式"):
        blind_run(*options, "first", "--resume", "--no-read")


def test_replaced_original_invalidates_prior_observations(blind_run, tmp_path):
    options = ["run", "--all", "--detach", "--name"]
    first = blind_run(*options, "first")
    (first / "dossier-v0.jsonl").write_text("reader snapshot")
    (tmp_path / "other.xlsx").write_bytes(b"different")
    with pytest.raises(SystemExit, match="原件"):
        blind_run("resume", "first")
    with pytest.raises(SystemExit, match="原件"):
        blind_run(*options, "second", "--reading-from", "first")


def test_changed_transcription_model_invalidates_cached_observations(blind_run, monkeypatch):
    options = ["run", "--all", "--detach", "--name"]
    first = blind_run(*options, "first")
    (first / "dossier-v0.jsonl").write_text("reader snapshot")
    monkeypatch.setenv("PPAP_MODEL_VISION_MODEL", "different")
    with pytest.raises(SystemExit, match="视觉模型"):
        blind_run("resume", "first")
    with pytest.raises(SystemExit, match="视觉模型"):
        blind_run(*options, "second", "--reading-from", "first")


def test_reused_reading_surfaces_prior_vision_usage_in_summary(tmp_path, monkeypatch):
    summary = runpy.run_path(str(BENCH))["_summary"]
    monkeypatch.setitem(summary.__globals__, "compared", lambda meta: {"reference": {}, "targets": {}, "label": "example", "human": False})
    prices = tmp_path / "prices.json"
    monkeypatch.setitem(summary.__globals__, "PRICES", prices)
    prices.write_text(json.dumps({"models": {"vision": {"input": 2, "cached_input": 1, "output": 10}}}))

    first = tmp_path / "first"
    (first / "control").mkdir(parents=True)
    (first / "control" / "vision-usage.jsonl").write_text(json.dumps({"model": "vision", "input_tokens": 100, "cached_tokens": 20, "output_tokens": 10, "phase": "prepare"}) + "\n")

    second = tmp_path / "second"
    second.mkdir()
    meta = {"name": "second", "reading_from": "first", "batches": ["batch"], "model": "unpriced", "thinking": "high", "seconds": 0, "challenge": "auto"}
    (second / "meta.json").write_text(json.dumps(meta))
    (second / "results.jsonl").write_text("")

    result, lines, _ = summary(second)
    assert result["reused_vision_usage"] == {"from": "first", "requests": 1, "not_sent": 0, "unpriced": 0, "priced_usd": 0.00028}
    assert any("复用自 first 的前期视觉转写 1 次" in line for line in lines)
    assert any("质证定向" in line for line in lines)
