"""Set a candidate benchmark run beside the benchmark's reference judgments, row by row (docs/rules.md, step 7).

    uv run --no-sync python -m corpus_contracts.benchmark_diff <run JSONL> ... [--rows <selection.jsonl>] [--out <directory>]

The run is ``candidate_run --benchmark --json`` output. Rows align on (batch, file, clause) over the benchmark's fixed
expected rows. Only batches with complete recognition receipts and a target enter the clause comparison. Partial-file trials
from blocked batches retain their results as diagnostics, including those in older runs marked simply as findings. The reference judgments are a
model's, not human truth: this lays the differences out for analysis and computes no accuracy.

By default, compare the expected rows of batches present in the run. With --rows, each JSONL line selects a
benchmark row as [batch, file, clause], including rows from batches with no output. File recognition, timing and
findings outside the benchmark remain diagnostics for the supplied run.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from collections.abc import Collection
from pathlib import Path
from typing import Any

UAES_BENCHMARK = Path(__file__).resolve().parents[5] / "assets/uaes/benchmarks/HEAD"

# Production gives the checker programs of one file this many seconds (agent.execution.budget).
CHECKER_BUDGET_SECONDS = 180

CATEGORIES = (
    "一致",
    "程序通过、参考不通过",
    "程序不通过、参考通过",
    "参考待确认、程序给了结论",
    "程序待确认、参考有结论",
    "不适用对不上",
    "技术错误",
    "没有输出",
)


READY = "识别齐备"
BLOCKED = "批次文件识别受阻"
INCOMPLETE = "批次识别记录不全"
NO_TARGET = "批次没有待审目标"


def batch_recognition(states: Collection[str | None]) -> str:
    """Intake may freeze matched targets only after every selected file finished; the benchmark never records a manual removal."""
    if any(state is not None and state not in {"matched", "reference", "unmatched"} for state in states):
        return BLOCKED
    if not states or None in states:
        return INCOMPLETE
    return READY if "matched" in states else NO_TARGET


def batch_readiness(inventory: list[dict[str, Any]], recognition: dict[tuple[str, str], dict[str, Any]]) -> dict[str, str]:
    """Check every submitted file, including references with no clause rows."""
    receipt_states = defaultdict(list)
    for item in inventory:
        receipt = recognition.get((item["batch"], item["file"]), {})
        receipt_states[item["batch"]].append(receipt.get("state"))
    return {batch: batch_recognition(states) for batch, states in receipt_states.items()}


def category(program: str | None, reference: str) -> str:
    """Where one row falls; `program` is None when the run gave the row no conclusion."""
    if program is None:
        return "没有输出"
    if program == reference:
        return "一致"
    if program in {"PASS", "NG", "NA", "UNABLE"}:
        if (program, reference) == ("PASS", "NG"):
            return "程序通过、参考不通过"
        if (program, reference) == ("NG", "PASS"):
            return "程序不通过、参考通过"
        if reference == "UNABLE":
            return "参考待确认、程序给了结论"
        if program == "UNABLE":
            return "程序待确认、参考有结论"
        return "不适用对不上"
    return "技术错误"


def _jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _run_rows(paths: list[Path]) -> list[dict[str, Any]]:
    rows = []
    batches: dict[str, dict[str, tuple[str, str | None]]] = {}
    for path in paths:
        run = _jsonl(path)
        receipts: dict[str, dict[str, tuple[str, str | None]]] = {row["batch"]: {} for row in run}
        for row in run:
            if row["kind"] == "recognition":
                receipts[row["batch"]][row["source"]] = (row["state"], row.get("document_type"))
        for batch, inputs in receipts.items():
            if batches.setdefault(batch, inputs) != inputs:
                raise ValueError(f"{path}：{batch} 同批识别回执不同，请分别比较这两次运行")
        rows.extend(run)
    return rows


def _selected_keys(path: Path, expected_keys: set[tuple[str, str, str]]) -> set[tuple[str, str, str]]:
    selected = set()
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            parts = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{number} 不是有效的 JSON：{exc.msg}") from exc
        if not isinstance(parts, list) or len(parts) != 3 or not all(isinstance(part, str) for part in parts):
            raise ValueError(f"{path}:{number} 需要三个字符串组成的数组 [批次, 文件, 条款]")
        key = (parts[0], parts[1], parts[2])
        if key not in expected_keys:
            raise ValueError(f"{path}:{number} 基准没有这行：{line.strip()}")
        selected.add(key)
    return selected


def compare(benchmark: Path, runs: list[Path], *, rows_file: Path | None = None) -> dict[str, Any]:
    expected = _jsonl(benchmark / "expected-rows.jsonl")
    reference = {(row["batch"], row["file"], row["clause"]): row for row in _jsonl(benchmark / "reference-judgments.jsonl")}
    inventory = _jsonl(benchmark / "file-inventory.jsonl")
    rows = _run_rows(runs)
    findings = {}
    for row in rows:
        if row["kind"] in {"finding", "checker_trial"}:
            key = row["batch"], row["source"], row["clause"]
            if key in findings:
                raise ValueError(f"同一批次、原件和条款有多条判定（{row['clause']}），请分别比较")
            findings[key] = row
    recognition = {(row["batch"], row["source"]): row for row in rows if row["kind"] == "recognition"}
    ran = {row["batch"] for row in rows}
    expected_keys = {(row["batch"], row["file"], row["clause"]) for row in expected}
    scope = _selected_keys(rows_file, expected_keys) if rows_file is not None else {key for key in expected_keys if key[0] in ran}

    readiness = batch_readiness(inventory, recognition)
    batches = {batch: readiness.get(batch, INCOMPLETE) for batch in sorted({key[0] for key in scope})}

    aligned = []
    trials: Counter[str] = Counter()
    for row in expected:
        key = (row["batch"], row["file"], row["clause"])
        if key not in scope:
            continue
        found, judged = findings.get(key), reference[key]
        observed = found["status"] if found else None
        comparison = category(observed, judged["verdict"])
        trials[comparison] += 1
        intake = batches[row["batch"]]
        aligned.append(
            {
                "batch": row["batch"],
                "file": row["file"],
                "clause": row["clause"],
                "category": comparison if intake == READY else intake,
                "program": observed if intake == READY else None,
                "reference": judged["verdict"],
                "program_reason": found["reason"] if found and intake == READY else "",
                **({"checker_trial": {"status": observed, "reason": found["reason"], "category": comparison}} if found and intake != READY else {}),
                "reference_reason": judged["reason"],
                "recognition": {k: recognition.get((row["batch"], row["file"]), {}).get(k) for k in ("state", "document_type", "notices")},
            }
        )
    outside = [row for key, row in sorted(findings.items()) if key not in expected_keys]

    # Each file as recognition took it, against the benchmark's expected type and role (output checks only).
    clause_types = {key[:2]: key[2].split(":")[0] for key in findings}
    files = []
    for item in inventory:
        if item["batch"] not in ran:
            continue
        seen = recognition.get((item["batch"], item["file"]), {})
        audited_as = clause_types.get((item["batch"], item["file"]))
        expected_as = item["document_type"] if item["expected_role"] == "target" else "比对件"
        actual_as = audited_as or ("比对件" if seen.get("state") == "reference" else f"未进入审核（{seen.get('state') or '无识别结果'}）")
        files.append({"batch": item["batch"], "file": item["file"], "expected": expected_as, "actual": actual_as, "agrees": expected_as == actual_as, "notices": seen.get("notices") or []})
    slow = sorted(
        ({"batch": row["batch"], "file": row["source"], "seconds": row["seconds"]} for row in rows if row["kind"] == "timing" and row["seconds"] > CHECKER_BUDGET_SECONDS),
        key=lambda row: -row["seconds"],
    )

    by_clause: dict[str, Counter[str]] = {}
    for row in aligned:
        by_clause.setdefault(row["clause"], Counter())[row["category"]] += 1
    return {
        "rows": aligned,
        "outside_expected": outside,
        "files": files,
        "over_budget": slow,
        "batches": batches,
        "summary": {name: sum(1 for row in aligned if row["category"] == name) for name in (*CATEGORIES, BLOCKED, INCOMPLETE, NO_TARGET)},
        "checker_summary": {name: trials[name] for name in CATEGORIES},
        "by_clause": {clause: dict(counts) for clause, counts in sorted(by_clause.items())},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m corpus_contracts.benchmark_diff", description=__doc__.split("\n\n")[0])
    parser.add_argument("runs", type=Path, nargs="+", help="将 candidate_run --benchmark --json 的输出与 UAES 基准 HEAD 对齐")
    parser.add_argument("--rows", type=Path, help="只对齐并统计所选条款行，每行一个 JSON 数组 [批次, 文件, 条款]")
    parser.add_argument("--out", type=Path, help="写出逐行对齐（alignment.jsonl）与汇总（summary.json）的目录")
    args = parser.parse_args(argv)
    try:
        result = compare(UAES_BENCHMARK, args.runs, rows_file=args.rows)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    rows = result["rows"]
    print(f"UAES 基准 HEAD 对齐 {len(rows)} 行（{len({row['batch'] for row in rows})} 批）")
    for name, count in result["summary"].items():
        print(f"  {name}\t{count}")
    print("批次识别", dict(Counter(result["batches"].values())))
    print("逐文件检查程序试跑", result["checker_summary"])
    wrong = [row for row in result["files"] if not row["agrees"]]
    print(f"文件识别与基准预期不同 {len(wrong)} 份；基准范围外的结论 {len(result['outside_expected'])} 条；超过单文件检查时限 {CHECKER_BUDGET_SECONDS} 秒 {len(result['over_budget'])} 份")
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        with (args.out / "alignment.jsonl").open("w", encoding="utf-8") as output:
            output.writelines(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
        summary = {key: value for key, value in result.items() if key != "rows"}
        (args.out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
