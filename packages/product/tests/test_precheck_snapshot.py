from hashlib import sha256

import pytest
from product import precheck, precheck_snapshot


def row(version_id):
    return {
        "file": {"id": version_id, "file_id": "f-" + version_id, "original_filename": "控制计划.xlsx", "sha256": sha256(b"x").hexdigest()},
        "selection": "selected",
        "validation": {"state": "valid"},
        "match": {
            "state": "matched",
            "document_type": "控制计划",
            "rule": {"id": "rule-1", "body": {"customers": ["理想"], "preset_key": "L08", "suite_key": "理想:L08"}},
            "metadata": {"customer": "LI", "part_number": "P1", "part": "壳体"},
        },
    }


def test_precheck_reads_only_authorized_selected_inputs_with_their_roles_and_bound_rules(tmp_path, monkeypatch):
    target, peer, removed = row("a"), row("b"), row("c")
    peer["reference_only"] = True
    removed["selection"] = "removed"
    task = {"customer_preference": "理想", "files": [target, peer, removed]}
    calls = []

    def run(inputs, sources, *, progress):
        calls.append([(item.file_version_id, item.role, item.entry_key, sources[item.file_version_id]) for item in inputs])
        progress(1, 1)
        return {}

    monkeypatch.setattr(precheck, "run_zero_model_precheck", run)
    progress = []
    paths = {key: tmp_path / key for key in ("a", "b")}
    snapshot = precheck_snapshot.compute_precheck(task, lambda item: paths[item["file"]["id"]], progress=lambda *counts: progress.append(counts))
    assert calls == [[("a", "target", "L08", paths["a"]), ("b", "reference", None, paths["b"])]]
    assert progress == [(1, 1)] and snapshot["generated_at"] and snapshot["recognition"]["part_number"] == "P1"


def test_file_only_precheck_runs_admission_gates_without_running_content_checks(monkeypatch):
    def run(*args, **kwargs):
        pytest.fail("file-only precheck ran clause checks")

    monkeypatch.setattr(precheck, "run_zero_model_precheck", run)
    valid, invalid = row("a"), row("b")
    invalid["file"]["original_filename"] = "损坏.xlsx"
    invalid["validation"] = {"state": "invalid", "reasons": ["文件损坏"]}
    report = precheck.precheck_task({"customer_preference": "理想", "files": [valid, invalid]})
    assert [(block["code"], block["file_version_id"]) for block in report["blocks"]] == [("B01", "b")]
    assert not report["warnings"]


def test_the_cover_customer_is_the_one_the_files_write_never_the_chosen_rule_set():
    written, silent = row("a"), row("b")
    written["match"]["metadata"] = {"customer": "联合汽车电子有限公司", "part_number": "P1", "part": "壳体"}
    silent["match"]["metadata"] = {"customer": None, "part_number": "P1", "part": "壳体"}
    assert precheck_snapshot.cover_recognition({"customer_preference": "UAES", "files": [written, silent]})["customer"] == "联合汽车电子有限公司"
    assert precheck_snapshot.cover_recognition({"customer_preference": "UAES", "files": [silent]})["customer"] is None
