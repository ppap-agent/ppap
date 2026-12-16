from hashlib import sha256
from types import SimpleNamespace

import pytest
from product import precheck, precheck_snapshot


class Store:
    """Reads an original only through the caller's principal, as AuthStore does."""

    def __init__(self, bodies):
        self.bodies, self.reads = bodies, []

    def read_file_version(self, principal, file_id, version_id):
        self.reads.append((principal, file_id, version_id))
        return SimpleNamespace(id=version_id, sha256="same", original_filename=f"{version_id}.xlsx")

    def version_bytes(self, version):
        return self.bodies[version.id]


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


def test_precheck_cache_follows_peer_role_and_bound_leaf_and_always_checks_access(monkeypatch):
    calls = []

    def run(inputs, sources):
        calls.append(([(item.file_version_id, item.role, item.entry_key) for item in inputs], set(sources)))
        return {}

    monkeypatch.setattr(precheck, "run_zero_model_precheck", run)
    precheck._CONTENT_CACHE.clear()
    store = Store({"a": b"x", "b": b"x"})
    target, peer = row("a"), row("b")
    peer["reference_only"] = True
    task = {"customer_preference": "理想", "files": [target, peer]}
    precheck_snapshot.current_precheck(store, "alice", task)
    precheck_snapshot.current_precheck(store, "bob", task)
    target["match"]["rule"]["body"].update(preset_key="L11", suite_key="理想:L11")
    precheck_snapshot.current_precheck(store, "alice", task)
    peer["selection"] = "unselected"
    precheck_snapshot.current_precheck(store, "alice", task)
    assert calls == [
        ([("a", "target", "L08"), ("b", "reference", None)], {"a", "b"}),
        ([("a", "target", "L11"), ("b", "reference", None)], {"a", "b"}),
        ([("a", "target", "L11")], {"a"}),
    ]
    assert [(principal, fid) for principal, _, fid in store.reads if principal == "bob"] == [("bob", "a"), ("bob", "b")]


def test_precheck_reads_same_name_copies_through_the_principal(monkeypatch):
    seen = {}

    def precheck_task(task, content, read):
        seen["bytes"] = [read(item) for item in task["files"]]
        return {"warnings": []}

    monkeypatch.setattr(precheck_snapshot, "precheck_task", precheck_task)
    monkeypatch.setattr(precheck_snapshot, "run_task_content_precheck", lambda task, read: {})
    store = Store({"a": b"first", "b": b"second"})
    snapshot = precheck_snapshot.current_precheck(store, "alice", {"files": [row("a"), row("b")]})
    assert seen["bytes"] == [b"first", b"second"]
    assert store.reads == [("alice", "f-a", "a"), ("alice", "f-b", "b")]
    assert snapshot["precheck"] == {"warnings": []} and snapshot["generated_at"]


def test_file_only_precheck_runs_admission_gates_without_running_content_checks(monkeypatch):
    def run(*_args):
        pytest.fail("file-only precheck ran clause checks")

    monkeypatch.setattr(precheck, "run_zero_model_precheck", run)
    precheck._CONTENT_CACHE.clear()
    valid, invalid = row("a"), row("b")
    invalid["file"]["original_filename"] = "损坏.xlsx"
    invalid["validation"] = {"state": "invalid", "reasons": ["文件损坏"]}
    store = Store({"a": b"x"})
    task = {"customer_preference": "理想", "files": [valid, invalid]}
    snapshot = precheck_snapshot.current_precheck(store, "alice", task, include_content=False)
    assert [(block["code"], block["file_version_id"]) for block in snapshot["precheck"]["blocks"]] == [("B01", "b")]
    assert not snapshot["precheck"]["warnings"] and store.reads == []


def test_the_cover_customer_is_the_one_the_files_write_never_the_chosen_rule_set():
    written, silent = row("a"), row("b")
    written["match"]["metadata"] = {"customer": "联合汽车电子有限公司", "part_number": "P1", "part": "壳体"}
    silent["match"]["metadata"] = {"customer": None, "part_number": "P1", "part": "壳体"}
    assert precheck_snapshot.cover_recognition({"customer_preference": "UAES", "files": [written, silent]})["customer"] == "联合汽车电子有限公司"
    assert precheck_snapshot.cover_recognition({"customer_preference": "UAES", "files": [silent]})["customer"] is None
