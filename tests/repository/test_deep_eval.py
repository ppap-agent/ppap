"""Deep report scoring against the benchmark pinned by each run."""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BENCHMARK = ROOT / "assets/uaes/benchmarks/HEAD"


def _lines(name: str) -> list[dict]:
    return [json.loads(line) for line in (BENCHMARK / name).read_text(encoding="utf-8").splitlines() if line.strip()]


def _ng_rows() -> tuple[str, list[dict], list[dict]]:
    """A benchmark batch and its expected rows whose reference is NG; the scoring reads the real reference."""
    reference = {(row["batch"], row["file"], row["clause"]): row["verdict"] for row in _lines("reference-judgments.jsonl")}
    by_batch: dict[str, list[dict]] = {}
    for row in _lines("expected-rows.jsonl"):
        by_batch.setdefault(row["batch"], []).append(row)
    batch, rows = next((batch, rows) for batch, rows in by_batch.items() if len({r["file"] for r in rows}) > 1 and sum(reference[(r["batch"], r["file"], r["clause"])] == "NG" for r in rows) >= 3)
    return batch, rows, [row for row in rows if reference[(row["batch"], row["file"], row["clause"])] == "NG"]


def _receipts(batch: str) -> list[dict]:
    return [
        {"kind": "recognition", "batch": batch, "source": row["file"], "state": "matched" if row["expected_role"] == "target" else "reference"}
        for row in _lines("file-inventory.jsonl")
        if row["batch"] == batch
    ]


def _finding(row: dict, program: str, deep: str, *, state: str = "completed", decision: str = "confirmed") -> dict:
    return {"kind": "finding", "batch": row["batch"], "source": row["file"], "clause": row["clause"], "status": deep, "program": program, "decision": decision, "target_state": state}


def _report(tmp_path, lines, meta=None, *, check=True):
    env = None
    if meta is None:
        # Freeze the fixture independently of the checkout's commit and index.
        (tmp_path / "objects").mkdir()
        env = dict(os.environ, GIT_INDEX_FILE=str(tmp_path / "index"), GIT_OBJECT_DIRECTORY=str(tmp_path / "objects"))
        subprocess.run(["git", "add", "--", str(BENCHMARK)], cwd=ROOT, env=env, check=True)
        commit = subprocess.check_output(["git", "write-tree"], cwd=ROOT, env=env, text=True).strip()
        meta = {"name": "trial", "benchmark": "HEAD", "commit": commit}
    (tmp_path / "results.jsonl").write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8")
    (tmp_path / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    done = subprocess.run([sys.executable, str(ROOT / "bench" / "deep-audit" / "deep_eval.py"), "report", str(tmp_path)], env=env, check=check, capture_output=True, text=True)
    return json.loads((tmp_path / "summary.json").read_text(encoding="utf-8")) if check else done


def test_usage_belongs_to_the_actual_send_after_a_connection_failure_or_restore(monkeypatch):
    import runpy
    from uuid import uuid4

    from agent.execution.gateway import Grants

    bench = runpy.run_path(str(ROOT / "bench/deep-audit/deep_eval.py"))
    requests, timeline = bench["_Requests"](), bench["_Timeline"]()
    requests.install(monkeypatch)
    grants = Grants("model")
    token = grants.issue(uuid4())
    for target, finish in [("unavailable", grants.finish_not_sent), ("reused", grants.finish_duplicate)]:
        timeline({"stage": "check", "target": target})
        lease, _ = grants.authorize(token, {"model": "model", "input": target}, 100)
        finish(lease)
    timeline({"stage": "check", "target": "actual"})
    lease, _ = grants.authorize(token, {"model": "model", "input": "sent"}, 100)
    grants.record_usage(lease, {"input_tokens": 5, "output_tokens": 3}, failure={"transport_error": "ProviderStatus", "provider_status": 200, "last_event": "response.failed"})
    lease, _ = grants.authorize(token, {"model": "model", "input": "sent", "reasoning": {"effort": "high"}}, 100)
    grants.record_usage(lease, {"input_tokens": 25, "output_tokens": 10})
    failed, request = requests.take(timeline)
    assert (failed["failure"], failed["input_tokens"], failed["output_tokens"]) == ("response.failed", 5, 3)
    assert request["failure"] is None
    assert (request["target"], request["effort"], request["input_tokens"], request["output_tokens"]) == ("actual", "high", 25, 10)


def test_review_outcomes_are_set_against_the_reference_over_every_expected_row(tmp_path):
    batch, rows, ng = _ng_rows()
    lines = [
        *_receipts(batch),
        _finding(ng[0], "NG", "NG"),
        _finding(ng[1], "UNABLE", "NG", decision="corrected"),
        _finding(ng[2], "NG", "PASS", decision="corrected"),
        {"kind": "deep", "batch": batch, "seconds": 10, "targets": [], "requests": []},
    ]
    summary = _report(tmp_path, lines)
    assert summary["rows"] == len(rows)
    assert (summary["program_agrees"], summary["deep_agrees"]) == (2, 2)
    assert (summary["fixed"], summary["broke"], summary["unable_settled_agrees"]) == (1, 1, 1)
    # Reviewing an NG into PASS against the reference is the direction deep mode must not take.
    assert summary["new_pass_against_reference"] == 1
    # Rows without a conclusion stay in the comparison.
    assert summary["categories"]["没有输出"]["deep"] == len(rows) - 3


def test_failed_rounds_are_counted_apart_and_their_spend_is_kept(tmp_path):
    batch, _rows, ng = _ng_rows()
    failed = next(row["batch"] for row in _lines("expected-rows.jsonl") if row["batch"] != batch)
    request = {"stage": "review", "target": "", "model": "grok-4.7", "effort": "medium", "input_tokens": 1000, "cached_tokens": 0, "output_tokens": 100, "reasoning_tokens": 0}
    lines = [
        *_receipts(batch),
        _finding(ng[0], "NG", "NG", state="degraded"),
        {"kind": "deep", "batch": batch, "seconds": 5, "targets": [], "requests": []},
        {"kind": "deep", "batch": failed, "seconds": 9, "error": "DeepError: deep_budget_exhausted", "targets": [], "requests": [request]},
    ]
    summary = _report(tmp_path, lines)
    assert summary["rows_not_reviewed"] == 1
    # A failed round has no verdicts: its rows leave the comparison, its spend stays in the totals.
    assert summary["batches"] == 1 and summary["rows"] == sum(row["batch"] == batch for row in _lines("expected-rows.jsonl"))
    assert summary["failed_batch_rows"] == sum(row["batch"] == failed for row in _lines("expected-rows.jsonl"))
    assert summary["batch_errors"][failed]["requests"] == 1 and summary["usage"]["all"]["requests"] == 1
    assert summary["usage"]["failed_batches"]["usd"] > 0


def test_partial_round_cannot_confirm_a_pass_even_when_the_review_reported_success(tmp_path):
    batch, rows, ng = _ng_rows()
    receipts = _receipts(batch)
    other = next(row for row in receipts if row["source"] != ng[0]["file"])
    other["state"] = "failed"
    lines = [*receipts, _finding(ng[0], "NG", "PASS"), {"kind": "deep", "batch": batch, "seconds": 5}]
    summary = _report(tmp_path, lines)
    assert summary["rows"] == summary["batches"] == summary["new_pass_against_reference"] == 0
    assert summary["failed_batch_rows"] == len(rows)
    assert summary["batch_errors"][batch]["error"] == "批次文件识别受阻"


def test_summary_names_the_run_and_comparison_dataset(tmp_path):
    batch, _rows, ng = _ng_rows()
    _report(tmp_path, [*_receipts(batch), _finding(ng[0], "NG", "NG"), {"kind": "deep", "batch": batch, "seconds": 3, "targets": [], "requests": []}])
    meta = json.loads((tmp_path / "meta.json").read_text(encoding="utf-8"))
    text = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "深度审核评估 trial" in text and meta["commit"] in text and "HEAD 基准" in text


def test_report_never_rescores_an_unbound_run_or_unavailable_commit_against_today(tmp_path):
    original = tmp_path / "summary.json"
    original.write_text("{}", encoding="utf-8")
    for meta in ({"name": "previous", "commit": "missing"}, {"benchmark": "HEAD", "commit": "missing"}):
        done = _report(tmp_path, [], meta, check=False)
        assert done.returncode != 0 and "HEAD 基准" in done.stderr
        assert original.read_text(encoding="utf-8") == "{}"
