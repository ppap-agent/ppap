"""Work-item review binds real audit proofs to the current native originals and the SQE's host identity."""

import json
from dataclasses import replace
from uuid import uuid4

import pytest
from api.meego_review import review_response
from api.meego_routes import Seen
from audit.fact_questions import BooleanFactEvaluation, FactQuestion
from audit.models import EvidenceSource, ExcelCell
from audit.proofs import ClauseProof, ReadScope, ScopeDefect, Undetermined, UnreadGap
from product.meego import MeegoClient, WorkItemRef
from product.store import meego_submissions, meego_writebacks
from product.store.meego import MeegoStore
from product.store.meego_approvals import Space
from product.store.meego_review import effective_opinion

from apps.api.tests.test_meego import CUSTOMER_PLUGIN, ITEM, OBJECT_REF, ApprovedSpace, feishu_login, output_bindings
from apps.api.tests.test_meego_node import NodeSpace

REVIEW = ITEM + "/review"


def _questions(space, monkeypatch, *, text=False):
    finish = space.worker.complete_job

    def complete(job, worker, result, state):
        for finding in result.get("findings", []):
            if finding["status"] != "UNABLE":
                continue
            locator = finding["locator"]
            fid, field, semantic = locator["file_version_id"], locator["rule_item_id"], locator["semantic"]
            site = ExcelCell(sheet="控制计划", cell="B2")
            source = EvidenceSource(file_version_id=fid, kind="visual", locator=site, excerpt="签字栏")
            rule = semantic["rule_text"]
            absent = ScopeDefect(point_id=field, requirement=rule, observation="人工确认签字缺失", rule_quote=rule, scope=ReadScope(total=1, checked=1), sources=(source,))
            question = FactQuestion(file_version_id=fid, field=field, prompt="原件此处是否有签字？", answer_type="boolean", locator=site, when_false=absent)
            gap = UnreadGap(point_id=field, scope_label="签字", reason="签字待核实", sources=(source,))
            proof = ClauseProof(outcomes=(Undetermined(gap=gap),), fact_questions=(question,), fact_evaluation=BooleanFactEvaluation(file_version_id=fid, facts={field: None}, description="已签字"))
            if text:
                note = question.model_copy(update={"prompt": "原件此处填写了什么？", "answer_type": "text", "when_false": None})
                proof = ClauseProof(outcomes=(Undetermined(gap=gap),), fact_questions=(note,))
            semantic.update(clause_proof=proof.model_dump(mode="json"), sources=[source.model_dump(mode="json")])
            finding["suggestions"] = proof.derive_reason()
        return finish(job, worker, result, state)

    monkeypatch.setattr(space.worker, "complete_job", complete)


def _seen(space):
    space.acting(space.admin_key)
    session, binding = MeegoStore(space.api).load_host_session(space.admin["Authorization"].split()[1])
    installation = Space(space.tenant_id, CUSTOMER_PLUGIN, binding["meego_tenant_key"], "A")
    item = WorkItemRef.parse(OBJECT_REF)
    client = MeegoClient(space.http, space.api.settings, plugin_id=CUSTOMER_PLUGIN)
    chosen, listed = meego_submissions.read_current(space.api, installation, item, client, space.admin_key)
    return Seen(session.principal, client, space.admin_key, item, installation, chosen, listed)


def _request(view, value=True):
    question = view["questions"][0]
    return {
        "round_id": view["round_id"],
        "operation_id": str(uuid4()),
        "expected_revision": view["revision"],
        "file_version_id": question["file_version_id"],
        "field": question["field"],
        "expected_question_fingerprint": question["fingerprint"],
        "value": value,
        "rationale": "已核对原件签字栏。",
    }


def _package(space, round_id):
    with space.seed._conn() as conn:
        return conn.execute("SELECT payload FROM engine.jobs WHERE kind='package_report_pdf' AND audit_round_id=%s", (round_id,)).fetchone()[0]


@pytest.mark.parametrize(("ng", "answer", "expected"), [(0, True, "PASS"), (0, False, "NG"), (1, True, "NG")])
def test_sqe_answers_recompute_the_whole_package_without_modifying_the_report_or_charging(auth_store_factory, monkeypatch, ng, answer, expected):
    with NodeSpace(auth_store_factory, monkeypatch) as space:
        _questions(space, monkeypatch)
        round_id = space.written_round(ng=ng, unable=1)
        assert not space.summary()["can_review"]
        sqe = space.summary(who=space.admin_key, headers=space.admin)
        assert sqe["can_review"] and sqe["completion"]["state"] == "blocked"
        params = {"round_id": round_id}
        original = _package(space, round_id)
        charges = space.charged()
        first = space.client.get(REVIEW, headers=space.admin, params=params)
        assert first.status_code == 200, first.text
        view = first.json()
        assert view["pending"] == 1 and len(view["questions"]) == 1
        question = view["questions"][0]
        assert "B2" in question["label"] and question["file_name"] == "控制计划.xlsx"
        body = _request(view, answer)
        space.acting(space.supplier_key)
        assert space.client.get(REVIEW, headers=space.supplier, params=params).status_code == 403
        assert space.client.post(REVIEW, headers=space.supplier, json=body).status_code == 403
        space.acting(space.admin_key)
        space.sqe = False
        assert space.client.get(REVIEW, headers=space.admin, params=params).status_code == 403
        assert space.client.post(REVIEW, headers=space.admin, json=body).status_code == 403
        space.sqe = True
        space.part = "P-2"
        assert space.client.post(REVIEW, headers=space.admin, json=body).status_code == 409
        space.part = "P-1"
        posted = space.client.post(REVIEW, headers=space.admin, json=body)
        assert posted.status_code == 200, posted.text
        now = posted.json()
        assert now["conclusion"] == expected and now["questions"] == [] and now["pending"] == 0
        (record,) = now["records"]
        assert record["operation_id"] == body["operation_id"] and record["rationale"] == body["rationale"] and record["reviewed_at"] and record["reviewer"]
        assert record["value"] is answer and record["label"] == question["label"]
        assert space.job(round_id, meego_writebacks.RESULT)[0] == "queued"
        assert space.client.post(REVIEW, headers=space.admin, json=body).json() == now
        assert space.client.post(REVIEW, headers=space.admin, json={**body, "value": not answer}).status_code == 409
        with space.api._conn() as conn:
            opinion = effective_opinion(conn, round_id)
            assert opinion["revision"] == 1 and opinion["conclusion"] == expected
            assert bool(opinion["sheet"]["groups"]) is (expected == "NG")
            assert conn.execute("SELECT COUNT(*) FROM product.original_fact_answers WHERE round_id=%s", (round_id,)).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM product.findings WHERE round_id=%s AND status='UNABLE'", (round_id,)).fetchone()[0] == 1
        space.write_all()
        assert space.host.values["field_ppap"] == output_bindings()["conclusion"]["options"][expected]
        assert space.client.get(REVIEW, headers=space.admin, params=params).json() == now
        assert _package(space, round_id) == original and space.charged() == charges
        assert space.summary()["completion"]["state"] == ("eligible" if expected == "PASS" else "blocked")
        assert space.intercepted() is (expected != "PASS")


def test_sqe_review_requires_native_visibility_current_materials_and_a_matching_question(auth_store_factory, monkeypatch):
    with ApprovedSpace(auth_store_factory, monkeypatch) as space:
        _questions(space, monkeypatch)
        round_id = space.written_round(unable=1)
        seen = _seen(space)
        initial = review_response(space.api, seen, round_id, authorized=True)
        assert initial.status_code == 200, initial.body
        body = _request(json.loads(initial.body))
        for payload in (None, body):
            assert review_response(space.api, seen, round_id, authorized=False, body=payload).status_code == 403
            hidden = replace(seen, listed={**seen.listed, "visible_sources": set()})
            assert review_response(space.api, hidden, round_id, authorized=True, body=payload).status_code == 403
            other = replace(seen, item=WorkItemRef.parse("A/story/43"))
            assert review_response(space.api, other, round_id, authorized=True, body=payload).status_code == 409
            different_installation = replace(seen, space=replace(seen.space, plugin_id="unrelated"))
            assert review_response(space.api, different_installation, round_id, authorized=True, body=payload).status_code == 409
            native = space.host.values["field_checks"]
            space.host.values["field_checks"] = "手工填写了另一轮的结论"
            assert review_response(space.api, seen, round_id, authorized=True, body=payload).status_code == 409
            space.host.values["field_checks"] = native
            space.unread_fields.add("field_checks")
            assert review_response(space.api, seen, round_id, authorized=True, body=payload).status_code == 403
            space.unread_fields.clear()
        for change in ({"rationale": " "}, {"value": None}, {"value": 1}, {"reviewer": "别人"}):
            assert review_response(space.api, seen, round_id, authorized=True, body={**body, **change}).status_code == 400
        for change in ({"expected_revision": 5}, {"field": "自行编造"}, {"round_id": str(uuid4())}, {"file_version_id": str(uuid4())}, {"expected_question_fingerprint": "wrong"}):
            assert review_response(space.api, seen, round_id, authorized=True, body={**body, **change}).status_code == 409
        space.host.files[0]["uid"] = "revised"
        assert review_response(space.api, _seen(space), round_id, authorized=True, body=body).status_code == 409
        with space.api._conn() as conn:
            assert effective_opinion(conn, round_id) is None


def test_text_and_technical_gaps_cannot_be_used_as_release_decisions(auth_store_factory, monkeypatch):
    with ApprovedSpace(auth_store_factory, monkeypatch) as space:
        technical = space.written_round(unable=1)
        shown = json.loads(review_response(space.api, _seen(space), technical, authorized=True).body)
        assert shown["pending"] and not shown["questions"]
        space.replace_plan(space.supplier)
        _questions(space, monkeypatch, text=True)
        round_id = space.written_round(unable=1)
        seen = _seen(space)
        assert review_response(space.api, seen, technical, authorized=True).status_code == 409
        view = json.loads(review_response(space.api, seen, round_id, authorized=True).body)
        assert view["questions"][0]["answer_type"] == "text"
        answer = _request(view, "原件右上角记载了日期。")
        recorded = json.loads(review_response(space.api, seen, round_id, authorized=True, body=answer).body)
        assert recorded["conclusion"] == "UNKNOWN" and recorded["pending"] > 0 and not recorded["questions"]
        assert recorded["records"][0]["value"] == answer["value"]


def test_sqe_answers_follow_delivery_and_cannot_release_another_original(auth_store_factory, monkeypatch):
    with ApprovedSpace(auth_store_factory, monkeypatch) as space:
        _questions(space, monkeypatch)
        round_id = space.written_round(unable=2)
        seen = _seen(space)
        before = json.loads(review_response(space.api, seen, round_id, authorized=True).body)
        assert len(before["questions"]) == 2
        partial = json.loads(review_response(space.api, seen, round_id, authorized=True, body=_request(before)).body)
        assert partial["conclusion"] == "UNKNOWN" and len(partial["questions"]) == 1
        next_answer = _request(partial)
        assert review_response(space.api, seen, round_id, authorized=True, body=next_answer).status_code == 409
        space.write_all()
        assert review_response(space.api, seen, round_id, authorized=True, body={**next_answer, "expected_revision": 0}).status_code == 409
        final = json.loads(review_response(space.api, seen, round_id, authorized=True, body=next_answer).body)
        assert final["conclusion"] == "PASS" and len(final["records"]) == 2
        space.write_all()
        space.replace_plan(space.supplier)
        assert review_response(space.api, _seen(space), round_id, authorized=True, body=next_answer).status_code == 409
        with space.api._conn() as conn:
            assert effective_opinion(conn, round_id) is None
            assert conn.execute("SELECT COUNT(*) FROM product.meego_sqe_answers WHERE round_id=%s", (round_id,)).fetchone()[0] == 2


def test_enterprise_answer_before_delivery_cannot_decide_the_node(auth_store_factory, monkeypatch):
    with NodeSpace(auth_store_factory, monkeypatch) as space:
        _questions(space, monkeypatch)
        space.submit_round()
        space.write_all()
        round_id = space.finish_round(unable=1)
        reader, _ = feishu_login(space.api, space.host.enterprise, "enterprise-reviewer")
        request = _request(space.api.read_fact_answers(reader, round_id))
        receipt = space.api.apply_fact_answer(reader, round_id, {k: v for k, v in request.items() if k not in {"round_id", "rationale"}})
        assert receipt["results"][0]["status"] == "PASS"
        space.write_all()
        assert space.intercepted()
        space.acting(space.admin_key)
        view = space.client.get(REVIEW, headers=space.admin, params={"round_id": round_id}).json()
        assert view["conclusion"] == "UNKNOWN" and view["questions"] and not view["records"]
        reviewed = space.client.post(REVIEW, headers=space.admin, json=_request(view, False))
        assert reviewed.json()["conclusion"] == "NG"
        space.write_all()
        assert space.intercepted()
