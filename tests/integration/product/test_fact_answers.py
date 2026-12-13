"""Real PostgreSQL, original source and positive in-round answer recovery."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import fitz
import pytest
from audit.contracts import AuditInput, AuditResultItem, GroupContextInput, proof_result_fields
from audit.engine.checkers.visual_facts import read_original_pdf_visual_facts
from audit.fact_questions import BooleanFactEvaluation, FactQuestion
from audit.models import EvidenceSource
from audit.proofs import ClauseProof, ReadScope, ScopeDefect, Undetermined, UnreadGap
from documents.original import Original
from product import build_product_store
from product.settings import Settings
from psycopg.types.json import Jsonb


def _check_sop_checkbox(doc: Original, batch: GroupContextInput) -> ClauseProof:
    audit = batch.by_audit_id[doc.file_version_id]
    pages: list[int] = []

    def witness(locator, excerpt, *, visual=False):
        del excerpt, visual
        if isinstance(locator, dict) and isinstance(locator.get("page"), int):
            pages.append(locator["page"])

    raw = read_original_pdf_visual_facts(audit, {"sop": "SOP阶段已勾选"}, witness)
    val = raw.get("sop") if isinstance(raw.get("sop"), bool) else None
    locator = {"kind": "pdf_page", "page": pages[0]} if pages else {"kind": "file_version"}
    source = EvidenceSource(file_version_id=doc.file_version_id, kind="visual", locator=locator, excerpt="SOP [ ]")
    field = "visual.sop"
    when_false = ScopeDefect(point_id=field, requirement="SOP阶段已勾选", observation="人工确认原件未勾选", rule_quote="SOP阶段已勾选", scope=ReadScope(total=1, checked=1), sources=(source,))
    question = FactQuestion(file_version_id=doc.file_version_id, field=field, prompt="原件上是否已勾选 SOP？", answer_type="boolean", locator=locator, when_false=when_false)
    evaluation = BooleanFactEvaluation(file_version_id=doc.file_version_id, description="SOP阶段", facts={field: val})
    gap = UnreadGap(point_id=field, scope_label="SOP阶段", reason="原件SOP勾选待确认", sources=(source,))
    return ClauseProof(outcomes=(Undetermined(gap=gap),), fact_questions=(question,), fact_evaluation=evaluation)


def prepare_fact_round(auth_store_factory, tmp_path, monkeypatch, *, note=False):
    settings = Settings(feishu_app_id="fact-answer-tests", usage_charge_enabled=False)
    store = auth_store_factory(settings)
    alice = store.upsert_feishu_identity("fact-enterprise", "alice", "Alice")
    path = tmp_path / "original.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((50, 50), "SOP [ ]")
        document.save(path)
    data = path.read_bytes()
    staged = store.create_staging(alice, "original.pdf", "application/pdf", len(data))
    version = store.finalize_version(store.put_blob(staged, data)).public()
    observed = []

    def observe(images, fields, witness, **kwargs):
        assert len(images) == 1 and "SOP [ ]" in kwargs["context_by_scope"]["pdf:1"]
        witness(images[0].locator, "SOP [ ]", visual=True)
        observed.append("model observation")
        return {"sop": None}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.observe_ocr_images", observe)
    doc = Original(version["id"], path)
    batch = GroupContextInput(by_audit_id={version["id"]: AuditInput(audit_id=version["id"], file_url=str(path))})

    machine = AuditResultItem(clause_id="R1", classification="SOP", item="SOP", priority="P0", **proof_result_fields(_check_sop_checkbox(doc, batch), source_format="pdf", clause_id="R1"))
    if note:
        original_question = machine.proof.fact_questions[0]
        note_question = original_question.model_copy(update={"field": "note", "prompt": "此处的原件备注是什么？", "answer_type": "text", "when_false": None})
        machine.proof = machine.proof.model_copy(update={"fact_questions": (original_question, note_question)})
    rules = {
        "kind": "engine",
        "type": "控制计划",
        "rule_profile": "v3",
        "customers": [],
        "models": [],
        "parts": [],
        "rules": [
            {"id": "R1", "category": "SOP", "rule_to_check": "SOP阶段已勾选", "type_of_rule": "table", "priority": "P0"},
            {"id": "R2", "category": "Original", "rule_to_check": "已核实的独立条款", "type_of_rule": "table", "priority": "P0"},
        ],
    }
    rid = _save_machine_round(store, alice, version, path, rules, machine)
    api = build_product_store(settings, objects=store.objects, role="api")
    return store, api, alice, rid, version, observed


def _save_machine_round(store, alice, version, path, rules, machine):
    rid, rule_id = str(uuid4()), str(uuid4())
    clause_id = machine.clause_id
    clause_text = next(row["rule_to_check"] for row in rules["rules"] if row["id"] == clause_id)
    locator = {
        "file_version_id": version["id"],
        "filename": path.name,
        "rule_item_id": clause_id,
        "semantic": {"diagnostic_schema_version": "2", "rule_version_id": rule_id, "rule_text": clause_text, "clause_proof": machine.proof.model_dump(mode="json")},
    }
    with store._conn() as conn:
        conn.execute("INSERT INTO product.resources(id,tenant_id,kind) VALUES(%s,%s,'audit_round')", (rid, alice.tenant_id))
        conn.execute(
            """INSERT INTO product.audit_rounds(id,tenant_id,created_by,idempotency_key,request_fingerprint,execution,result_attempt)
                        VALUES(%s,%s,%s,%s,'fact-source','completed',1)""",
            (rid, alice.tenant_id, alice.user_id, rid),
        )
        conn.execute("INSERT INTO product.rule_versions(id,tenant_id,title,body) VALUES(%s,%s,'原件事实检查',%s)", (rule_id, alice.tenant_id, Jsonb(rules)))
        conn.execute(
            "INSERT INTO product.round_inputs(round_id,file_version_id,role,rule_version_id,rule_title,rule_body) VALUES(%s,%s,'target',%s,'原件事实检查',%s)",
            (rid, version["id"], rule_id, Jsonb(rules)),
        )
        conn.execute(
            """INSERT INTO product.findings(id,round_id,item_key,classification,item,status,suggestions,locator)
                        VALUES(%s,%s,%s,'检查项',%s,%s,%s,%s)""",
            (str(uuid4()), rid, clause_id, clause_text, machine.status, machine.suggestions, Jsonb(locator)),
        )
        if any(row["id"] == "R2" for row in rules["rules"]):
            conn.execute(
                """INSERT INTO product.findings(id,round_id,item_key,classification,item,status,suggestions,locator)
                            VALUES(%s,%s,'R2','Original','Original','PASS','Known',%s)""",
                (str(uuid4()), rid, Jsonb({"file_version_id": version["id"], "rule_item_id": "R2"})),
            )
    return rid


def test_original_answer_persists_without_new_round_or_model_call(auth_store_factory, tmp_path, monkeypatch):
    store, api, alice, rid, version, observed = prepare_fact_round(auth_store_factory, tmp_path, monkeypatch)
    settings = store.settings
    original = deepcopy(api.get_round(rid))
    view = api.read_fact_answers(alice, rid)
    question = view["questions"][0]
    request = {
        "operation_id": str(uuid4()),
        "expected_revision": 0,
        "file_version_id": version["id"],
        "field": question["field"],
        "expected_question_fingerprint": question["fingerprint"],
        "value": True,
    }
    receipt = api.apply_fact_answer(alice, rid, request)
    assert receipt["results"][0]["status"] == "PASS"
    assert receipt["results"][0]["confirmed_by"] == [alice.user_id]
    assert receipt["model_calls"] == 0
    assert api.apply_fact_answer(alice, rid, request) == receipt
    reopened = build_product_store(settings, objects=store.objects, role="api")
    assert reopened.read_fact_answer_operation(alice, rid, request["operation_id"]) == receipt
    assert reopened.read_fact_answers(alice, rid)["answers"] == [receipt["answer"]]
    assert reopened.get_round(rid) == original
    # The task view reads the confirmed result per clause; the machine finding stays UNABLE.
    from product.store.fact_answers import answer_count, confirmed_results

    with store._conn() as conn:
        assert {key: result["status"] for key, result in confirmed_results(conn, rid).items()} == {"R1": "PASS"}
        # Counted as they stood before the answer (as a Feishu Project opinion sheet keeps them), the result is unchanged.
        assert answer_count(conn, rid) == 1 and confirmed_results(conn, rid, answers=0) == {}
    exported = reopened.export_fact_answers(alice, rid)
    assert [item["status"] for item in exported["machine_findings"]] == ["UNABLE", "PASS"]
    assert exported["training_eligible"] is False
    assert set(exported["answerers"]) == {alice.user_id}
    # The user-facing PDF names files and members; no round, file-version or user identifier (#331 AC-16).
    import re

    import pymupdf
    from documents.fact_confirmation_pdf import render_fact_confirmation_pdf

    with pymupdf.open(stream=render_fact_confirmation_pdf(exported), filetype="pdf") as document:
        shown = "".join(page.get_text() for page in document) + repr(document.get_toc()) + repr(document.metadata) + document.get_xml_metadata()
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", shown, re.I)
    assert all(name in shown for name in exported["originals"].values() if name)
    assert observed == ["model observation"]
    with store._conn() as conn:
        # Startup reapplies numbered migrations; a repeat must retain answers.
        conn.execute((Path(__file__).resolve().parents[3] / "migrations/0055_original_fact_answers.sql").read_text())
        assert conn.execute("SELECT receipt FROM product.original_fact_answers").fetchone()[0] == receipt
        assert conn.execute("SELECT count(*) FROM product.audit_rounds").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM product.original_fact_answers").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM product.usage_events").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM engine.jobs").fetchone()[0] == 0


def answer_request(api, alice, rid, value=True, *, field=None):
    view = api.read_fact_answers(alice, rid)
    question = next(item for item in view["questions"] if not item["answered"] and (field is None or item["field"] == field))
    return {
        "operation_id": str(uuid4()),
        "expected_revision": view["revision"],
        "file_version_id": question["file_version_id"],
        "field": question["field"],
        "expected_question_fingerprint": question["fingerprint"],
        "value": value,
    }


def test_uaes_feature_list_text_answer_is_recorded_and_exported_without_a_recomputed_verdict(auth_store_factory, tmp_path):
    from audit.checkers.uaes.U12.checker import required_record_fields
    from audit.customer_leaves import leaf_rules
    from documents.fact_confirmation_pdf import render_fact_confirmation_pdf
    from openpyxl import Workbook

    store = auth_store_factory(Settings(feishu_app_id="fact-answer-tests", usage_charge_enabled=False))
    alice = store.upsert_feishu_identity("fact-enterprise", "alice", "Alice")
    path = tmp_path / "features.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "Ax-特殊特性清单"
    for row in (("作业版本 R2",), ("零件号", "编号", "特性名称", "规格/公差", "分类"), ("A", "1", "行程", "25±0.3", "CC"), ("B", None, "长度", "11±1", None)):
        sheet.append(row)
    book.save(path)
    book.close()
    data = path.read_bytes()
    staged = store.create_staging(alice, path.name, "application/octet-stream", len(data))
    version = store.finalize_version(store.put_blob(staged, data)).public()
    machine = required_record_fields(Original(version["id"], path), GroupContextInput(by_audit_id={version["id"]: AuditInput(audit_id=version["id"], file_url=str(path))}))
    assert machine.clause_id == "SCL:2" and machine.status == "UNABLE" and machine.proof.fact_evaluation is None
    rid = _save_machine_round(store, alice, version, path, leaf_rules("UAES", "U12"), machine)
    api = build_product_store(store.settings, objects=store.objects, role="api")
    request = answer_request(api, alice, rid, "送审件号是 A")
    receipt = api.apply_fact_answer(alice, rid, request)
    assert receipt["answer"]["value"] == request["value"] and receipt["results"] == []
    assert api.read_fact_answer_operation(alice, rid, request["operation_id"]) == receipt
    exported = api.export_fact_answers(alice, rid)
    assert exported["machine_findings"][0]["status"] == "UNABLE" and exported["results"] == []
    with fitz.open(stream=render_fact_confirmation_pdf(exported), filetype="pdf") as document:
        shown = "".join("".join(page.get_text() for page in document).split())
    assert "送审件号是A" in shown and "此回答仅记录原件事实" in shown and "A3:E4" in shown
    assert "人工确认：UNABLE" not in shown


@pytest.mark.parametrize("note_first", [True, False])
def test_only_the_answer_used_by_the_frozen_condition_owns_the_result(auth_store_factory, tmp_path, monkeypatch, note_first):
    from product.store.fact_answers import confirmed_results

    store, api, alice, rid, _, _ = prepare_fact_round(auth_store_factory, tmp_path, monkeypatch, note=True)
    fields = [("note", "见原件备注"), ("visual.sop", True)]
    receipts = {field: api.apply_fact_answer(alice, rid, answer_request(api, alice, rid, value, field=field)) for field, value in (fields if note_first else reversed(fields))}
    assert receipts["note"]["results"] == []
    (result,) = receipts["visual.sop"]["results"]
    assert result["answer_ids"] == [receipts["visual.sop"]["operation_id"]]
    assert result["confirmed_at"] == receipts["visual.sop"]["answer"]["answered_at"]
    assert [source["field"] for source in result["sources"]] == ["visual.sop"]
    with store._conn() as conn:
        assert confirmed_results(conn, rid, answers=1) == ({} if note_first else {"R1": result})
        assert confirmed_results(conn, rid) == {"R1": result}


@pytest.mark.parametrize(
    "change,code",
    [
        ("revision", "fact_revision_conflict"),
        ("fingerprint", "fact_question_changed"),
        ("version", "fact_question_expired"),
        ("field", "fact_question_expired"),
        ("value", "invalid_fact_answer_request"),
    ],
)
def test_stale_or_invalid_answer_never_writes_or_changes_machine(auth_store_factory, tmp_path, monkeypatch, change, code):
    store, api, alice, rid, version, observed = prepare_fact_round(auth_store_factory, tmp_path, monkeypatch)
    original = api.get_round(rid)
    request = answer_request(api, alice, rid)
    key, value = {
        "revision": ("expected_revision", 1),
        "fingerprint": ("expected_question_fingerprint", "a" * 64),
        "version": ("file_version_id", str(uuid4())),
        "field": ("field", "other-field"),
        "value": ("value", "yes"),
    }[change]
    with pytest.raises(ValueError, match=code):
        api.apply_fact_answer(alice, rid, {**request, key: value})
    assert api.read_fact_answers(alice, rid)["answers"] == []
    assert api.get_round(rid) == original
    assert observed == ["model observation"]


@pytest.mark.parametrize("mode", ["same_operation_conflict", "different_operation_conflict", "same_request"])
def test_concurrent_answers_commit_once(auth_store_factory, tmp_path, monkeypatch, mode):
    store, api, alice, rid, version, observed = prepare_fact_round(auth_store_factory, tmp_path, monkeypatch)
    original = api.get_round(rid)
    request = answer_request(api, alice, rid)
    other = {**request, "operation_id": str(uuid4()) if mode == "different_operation_conflict" else request["operation_id"], "value": True if mode == "same_request" else False}
    ready = Barrier(2)

    def apply(payload):
        ready.wait(timeout=10)
        try:
            return api.apply_fact_answer(alice, rid, payload)
        except ValueError as exc:
            return str(exc)

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.submit(apply, request), pool.submit(apply, other)
        outcomes = [first.result(timeout=20), second.result(timeout=20)]
    if mode == "same_request":
        assert outcomes[0] == outcomes[1] and isinstance(outcomes[0], dict)
    else:
        assert sum(isinstance(item, dict) for item in outcomes) == 1
        assert ("idempotency_conflict" if mode == "same_operation_conflict" else "fact_revision_conflict") in outcomes
    view = api.read_fact_answers(alice, rid)
    assert view["revision"] == 1 and len(view["answers"]) == 1
    assert view["results"][0]["status"] == ("PASS" if view["answers"][0]["value"] else "NG")
    assert api.get_round(rid) == original
    assert observed == ["model observation"]


def test_unknown_and_answered_field_cannot_be_overwritten(auth_store_factory, tmp_path, monkeypatch):
    store, api, alice, rid, version, observed = prepare_fact_round(auth_store_factory, tmp_path, monkeypatch)
    request = answer_request(api, alice, rid, None)
    receipt = api.apply_fact_answer(alice, rid, request)
    assert receipt["answer"]["value"] is None and receipt["results"] == []
    assert api.apply_fact_answer(alice, rid, request) == receipt
    with pytest.raises(ValueError, match="fact_answer_conflict"):
        api.apply_fact_answer(alice, rid, {**request, "operation_id": str(uuid4()), "expected_revision": 1, "value": True})
    assert len(api.read_fact_answers(alice, rid)["answers"]) == 1
