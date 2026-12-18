"""A benchmark is resubmitted from its originals and submission roles alone, and every row keeps a place in the comparison."""

import json
from collections import Counter
from contextlib import nullcontext
from importlib import import_module
from pathlib import Path

import pytest
from corpus_contracts import candidate_run, uaes_samples
from corpus_contracts.benchmark_diff import BLOCKED, INCOMPLETE, NO_TARGET, READY, UAES_BENCHMARK, batch_recognition, category, compare, main
from corpus_contracts.candidate_run import benchmark_batches
from corpus_contracts.uaes_samples import Batch

ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize("interrupted", [False, True])
def test_trial_uses_the_validated_source_and_restores_installed_checkers(tmp_path, interrupted):
    from audit import standard_suites
    from audit.checkers.uaes import U08

    installed_module = import_module("audit.checkers.uaes.U08.checker")
    other = import_module("audit.checkers.uaes.U01.checker")
    original = next(s for s in standard_suites.predefined_directory_suites() if s.source_path == "uaes/U08")
    path = tmp_path / original.source_path / "checker.py"
    path.parent.mkdir(parents=True)
    source = original.program_files["checker.py"].decode()
    path.write_text(source.replace(installed_module.clause_1.title, "候选检查项", 1))
    suites, installed = candidate_run.candidates(path.parent)
    path.write_text(source)

    with pytest.raises(RuntimeError, match="trial interrupted") if interrupted else nullcontext():
        with candidate_run._local_catalog(suites, installed):
            current = import_module("audit.checkers.uaes.U08.checker")
            assert current.clause_1.title == "候选检查项"
            assert U08.checker is current
            assert import_module("audit.checkers.uaes.U01.checker") is other
            assert next(s for s in standard_suites.predefined_directory_suites() if s.source_path == original.source_path) == suites[0]
            if interrupted:
                raise RuntimeError("trial interrupted")

    assert import_module("audit.checkers.uaes.U08.checker") is installed_module
    assert U08.checker is installed_module
    assert next(s for s in standard_suites.predefined_directory_suites() if s.source_path == original.source_path) == original


def test_benchmark_batches_submit_every_file_by_its_submission_role_under_an_opaque_name():
    inventory = [json.loads(line) for line in (UAES_BENCHMARK / "file-inventory.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    runs = benchmark_batches(UAES_BENCHMARK)
    assert [name for name, _ in runs] == [json.loads(line)["batch"] for line in (UAES_BENCHMARK / "batches.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    for name, batch in runs:
        rows = [row for row in inventory if row["batch"] == name]
        # Every submitted file reports, a defect batch's carried-over files included; nothing is carried silently.
        assert sorted(batch.files) == sorted(ROOT / row["file"] for row in rows if row["submission_role"] == "submitted")
        assert sorted(batch.references) == sorted(ROOT / row["file"] for row in rows if row["submission_role"] == "reference")
        assert not batch.others
        # The directory-derived name, which carries part numbers, never becomes the run's name.
        assert batch.part.startswith("benchmark-") and name not in batch.id


def test_a_row_without_a_conclusion_is_kept_and_differences_are_named():
    assert category(None, "PASS") == "没有输出"
    assert category("PASS", "PASS") == "一致"
    assert category("PASS", "NG") == "程序通过、参考不通过"
    assert category("NG", "PASS") == "程序不通过、参考通过"
    assert category("NG", "UNABLE") == "参考待确认、程序给了结论"
    assert category("UNABLE", "NA") == "程序待确认、参考有结论"
    assert category("NA", "NG") == "不适用对不上"
    assert category("ERR", "PASS") == "技术错误"


def test_cli_compares_selected_rows_even_when_their_batch_has_no_output(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("corpus_contracts.benchmark_diff.UAES_BENCHMARK", tmp_path)

    def write_jsonl(filename, rows):
        path = tmp_path / filename
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    a = ("first", "plan.xlsx", "CP:1")
    b = ("second", "plan.xlsx", "CP:1")
    c = ("first", "plan.xlsx", "CP:2")
    expected = [{"batch": batch, "file": file, "clause": clause} for batch, file, clause in (a, b, c)]
    write_jsonl("expected-rows.jsonl", expected)
    write_jsonl("reference-judgments.jsonl", [{**row, "verdict": "PASS", "reason": "reference"} for row in expected])
    write_jsonl("file-inventory.jsonl", [{"batch": batch, "file": "plan.xlsx", "document_type": "CP", "expected_role": "target"} for batch in ("first", "second")])
    run = write_jsonl(
        "run.jsonl",
        [
            {"kind": "recognition", "batch": a[0], "source": a[1], "state": "matched"},
            {"kind": "finding", "batch": a[0], "source": a[1], "clause": a[2], "status": "PASS", "reason": "observed"},
        ],
    )
    selected = write_jsonl("selected.jsonl", [a, b])

    for name, options, wanted in [
        ("selected", ["--rows", str(selected)], {a: "一致", b: INCOMPLETE}),
        ("default", [], {a: "一致", c: "没有输出"}),
    ]:
        out = tmp_path / name
        assert main([str(run), *options, "--out", str(out)]) == 0
        rows = [json.loads(line) for line in (out / "alignment.jsonl").read_text(encoding="utf-8").splitlines()]
        assert len(rows) == len(wanted)
        assert {(row["batch"], row["file"], row["clause"]): row["category"] for row in rows} == wanted
        assert sum(row["program"] is not None for row in rows) == 1
        counts = json.loads((out / "summary.json").read_text(encoding="utf-8"))["summary"]
        assert {label: count for label, count in counts.items() if count} == Counter(wanted.values())


@pytest.mark.parametrize(("state", "wanted"), [("reference", READY), ("unmatched", READY), ("failed", BLOCKED), ("invalid", BLOCKED), (None, INCOMPLETE)])
def test_recognition_of_every_submitted_or_reference_file_is_needed(state, wanted):
    assert batch_recognition(["matched", state]) == wanted
    assert batch_recognition(["unmatched", "reference"]) == NO_TARGET


@pytest.mark.parametrize("legacy", [True, False], ids=["archived-findings", "current-candidate"])
def test_a_failed_comparison_file_does_not_turn_a_trial_into_an_accepted_supply_defect(tmp_path, monkeypatch, capsys, legacy):
    def write(name, rows):
        path = tmp_path / name
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return path

    target, reference = "plan.xlsx", "drawing.pdf"
    selected = {"batch": "submitted", "file": target, "clause": "CP:6"}
    write("expected-rows.jsonl", [selected])
    write("reference-judgments.jsonl", [{**selected, "verdict": "NG", "reason": "independent reference"}])
    write(
        "file-inventory.jsonl",
        [
            {"batch": "submitted", "file": target, "document_type": "CP", "expected_role": "target", "submission_role": "submitted"},
            {"batch": "submitted", "file": reference, "document_type": None, "expected_role": "reference", "submission_role": "reference"},
        ],
    )
    receipts = [
        {"kind": "recognition", "state": "matched", "source": target, "document_type": "T11", "notices": []},
        {"kind": "recognition", "state": "failed", "source": reference, "document_type": None, "notices": ["document_classification_failed"]},
    ]
    trial = {"kind": "finding", "source": target, "clause": "CP:6", "status": "NG", "reason": "drawing missing from trial"}
    if legacy:
        captured = [{**row, "batch": "submitted"} for row in [*receipts, trial]]
    else:
        batch = Batch("opaque", (tmp_path / target,), references=(tmp_path / reference,))
        for path in (*batch.files, *batch.references):
            path.touch()
        monkeypatch.setattr(uaes_samples, "REPO_ROOT", tmp_path)
        monkeypatch.setattr("worker.intake.file_validation.validate_file", lambda *_: {"state": "valid"})

        def recognize(name, *_args, **_kwargs):
            row = next(item for item in receipts if item["source"] == name)
            return {**row, "matching_status": row["state"], "matched_rule_id": "U08" if name == target else None}

        monkeypatch.setattr("worker.intake.file_analysis.analyze_file", recognize)
        monkeypatch.setattr("product.precheck.run_task_content_precheck", lambda *_args, **_kwargs: {})
        monkeypatch.setattr("agent.execution.audit_runtime.run_audit", lambda *_args, **_kwargs: pytest.fail("blocked intake started an audit"))
        report = uaes_samples.run_batch(batch)
        assert {(row["kind"], row["source"]) for row in report} == {("recognition", target), ("recognition", reference), ("precheck", target)}

        def run_trial(snapshot, *_args, on_task):
            on_task(0)
            return {"findings": [{"file_version_id": snapshot.targets[0].file_version_id, "clause_id": trial["clause"], "status": trial["status"], "suggestions": trial["reason"]}]}

        monkeypatch.setattr("agent.execution.audit_runtime.run_audit", run_trial)
        monkeypatch.setattr(candidate_run, "benchmark_batches", lambda _: [("submitted", batch)])
        leaf = ROOT / "packages/audit/src/audit/checkers/uaes/U08"
        assert candidate_run.main([str(leaf), "--benchmark", "--json"]) == 0
        captured = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert {row["kind"] for row in captured} == {"recognition", "timing", "checker_trial"}
    report = compare(tmp_path, [write("run.jsonl", captured)])
    assert report["batches"] == {"submitted": BLOCKED}
    assert report["summary"][BLOCKED] == 1 and report["summary"]["一致"] == 0
    assert report["checker_summary"]["一致"] == 1
    (row,) = report["rows"]
    assert row["program"] is None and row["program_reason"] == ""
    assert row["checker_trial"] == {"status": "NG", "reason": trial["reason"], "category": "一致"}

    # Combining different candidate leaves is valid only when they ran with the same selected files and roles.
    same_attempt = write("other-leaf.jsonl", [{**r, "batch": "submitted"} for r in receipts])
    assert compare(tmp_path, [tmp_path / "run.jsonl", same_attempt])["rows"] == [row]
    repeated = write("other-run.jsonl", [{**r, "batch": "submitted"} for r in [*receipts, {**trial, "status": "PASS"}]])
    with pytest.raises(ValueError, match="多条判定"):
        compare(tmp_path, [tmp_path / "run.jsonl", repeated])
    retry = [receipts[0], {**receipts[1], "state": "reference", "notices": []}]
    rerecognized = write("new-attempt.jsonl", [{**r, "batch": "submitted"} for r in retry])
    with pytest.raises(ValueError, match="同批识别回执不同"):
        compare(tmp_path, [tmp_path / "run.jsonl", rerecognized])
