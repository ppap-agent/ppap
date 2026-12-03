"""Members read the rulebook revisions the product ships; without a session nothing is read."""

import json
import uuid

from api import create_app
from fastapi.testclient import TestClient
from product import build_product_store
from product.identity import SESSION_COOKIE
from product.settings import Settings


def test_members_read_rulebook_revisions(auth_store_factory, tmp_path):
    rules = tmp_path / "acme" / "rulebook" / "v1.0" / "m0" / "rules"
    rules.mkdir(parents=True)
    (rules / "A.json").write_text(json.dumps({"title": "A 文件", "rules": [{"id": "A:1", "rule_to_check": "签字"}, {"id": "A:2", "rule_to_check": "盖章"}]}), encoding="utf-8")
    store = auth_store_factory(Settings(feishu_app_id="rulebooks", usage_charge_enabled=False, template_root=str(tmp_path)))
    member = store.upsert_feishu_identity("acme-t", "ou_reader", "读者")
    client = TestClient(create_app(store.settings, auth_store=build_product_store(store.settings, objects=store.objects, role="api")))
    assert client.get("/rulebooks/acme").status_code == 401
    client.cookies.set(SESSION_COOKIE, store.create_session(member))
    assert [(row["version"], row["revision"], row["clause_count"]) for row in client.get("/rulebooks/acme").json()["revisions"]] == [("v1.0", 0, 2)]
    view = client.get("/rulebooks/acme/v1.0/0").json()
    assert [clause["id"] for document in view["documents"] for clause in document["clauses"]] == ["A:1", "A:2"]
    assert client.get("/rulebooks/other").json() == {"revisions": []}
    assert client.get("/rulebooks/acme/v1.0/9").status_code == 404


def test_operator_writes_the_next_revision_once_with_its_grounds(auth_store_factory, tmp_path):
    rules = tmp_path / "uaes" / "rulebook" / "v9.0" / "m0" / "rules"
    rules.mkdir(parents=True)
    (rules / "A.json").write_text(json.dumps({"title": "A 文件", "rules": [{"id": "A:1", "rule_to_check": "须“已签名”"}, {"id": "A:2", "rule_to_check": "盖章"}]}), encoding="utf-8")
    store = auth_store_factory(Settings(feishu_app_id="rulebooks-w", usage_charge_enabled=False, template_root=str(tmp_path), platform_operators="acme-t:ou_owner"))
    api = build_product_store(store.settings, objects=store.objects, role="api")
    owner, member = (TestClient(create_app(store.settings, auth_store=api)) for _ in range(2))
    owner.cookies.set(SESSION_COOKIE, store.create_session(store.upsert_feishu_identity("acme-t", "ou_owner", "负责人")))
    member.cookies.set(SESSION_COOKIE, store.create_session(store.upsert_feishu_identity("acme-t", "ou_reader", "读者")))

    def body(text, changes):
        documents = [{"key": "A", "title": "A 文件", "clauses": [{"id": "A:1", "category": "", "text": text}, {"id": "A:2", "category": "", "text": "盖章"}]}]
        return {"version": "v9.0", "revision": 1, "base": {"version": "v9.0", "revision": 0}, "documents": documents, "changes": changes, "origin": "clarification"}

    grounds = {"A:1": {"kind": "changed", "note": "电子签名也算已签名", "sources": [{"question_key": "A:1#1", "answerers": ["张三"]}]}}
    assert member.post("/rulebooks/uaes/revisions", json=body("须“已签名”，手写或电子均可", grounds)).status_code == 403
    # A changed clause without grounds is not a revision; neither is a renamed clause.
    assert owner.post("/rulebooks/uaes/revisions", json=body("须“已签名”，手写或电子均可", {})).json()["error"] == "invalid_rulebook_revision"
    created = owner.post("/rulebooks/uaes/revisions", json=body("须“已签名”，手写或电子均可", grounds))
    assert created.status_code == 200 and created.json()["changes"] == {"same": 0, "changed": 1, "new": 0}
    assert owner.post("/rulebooks/uaes/revisions", json=body("须“已签名”，手写或电子均可", grounds)).json()["id"] == created.json()["id"]
    assert owner.post("/rulebooks/uaes/revisions", json=body("须“已签名”，仅手写", grounds)).status_code == 409
    # The earlier revision is untouched, and no revision is a rule an audit could be bound to.
    assert member.get("/rulebooks/uaes/v9.0/0").json()["documents"][0]["clauses"][0]["text"] == "须“已签名”"
    assert [row["revision"] for row in member.get("/rulebooks/uaes").json()["revisions"]] == [0, 1]
    assert not [rule for rule in member.get("/rules").json()["rules"] if rule["title"] == "A 文件"]

    assert member.post("/rulebooks/uaes/v9.0/1/clarified").status_code == 403
    assert owner.post("/rulebooks/uaes/v9.0/1/clarified").json()["clarified"] is True


def test_cards_wait_across_a_freeze_until_answered_or_withdrawn_and_clarifying_closes_them(auth_store_factory, tmp_path):
    """#375: freezing the next revision closes no questionnaire; a card leaves it only when answered or withdrawn on a
    recorded decision, and marking the version clarified closes its questionnaires."""
    rules = tmp_path / "uaes" / "rulebook" / "v9.0" / "m0" / "rules"
    rules.mkdir(parents=True)
    (rules / "A.json").write_text(json.dumps({"title": "A 文件", "rules": [{"id": "A:1", "rule_to_check": "须已签名"}]}), encoding="utf-8")
    store = auth_store_factory(Settings(feishu_app_id="rulebooks-q", usage_charge_enabled=False, template_root=str(tmp_path), platform_operators="acme-t:ou_owner"))
    api = build_product_store(store.settings, objects=store.objects, role="api")
    owner, member = (TestClient(create_app(store.settings, auth_store=api)) for _ in range(2))
    owner.cookies.set(SESSION_COOKIE, store.create_session(store.upsert_feishu_identity("acme-t", "ou_owner", "负责人")))
    member.cookies.set(SESSION_COOKIE, store.create_session(store.upsert_feishu_identity("acme-t", "ou_reader", "读者")))
    owner.get("/rulebooks/uaes")

    def card(key, question="电子签名算已签名吗？", **more):
        return {"key": key, "group": "clause", "clauses": ["A 文件 规则 1"], "question": question, "options": [{"key": "yes", "label": "算"}, {"key": "no", "label": "不算"}], "items": [key], **more}

    def send(cards):
        return {"customer_id": "uaes", "rulebook": {"version": "v9.0", "revision": 0}, "cards": cards}

    assert member.post("/rule-questionnaires/cards", json=send([card("A:1#1")])).status_code == 403
    first = owner.post("/rule-questionnaires/cards", json=send([card("A:1#1")])).json()
    assert (first["total"], first["added"]) == (1, 1)
    # More cards join the same questionnaire; a card already there stays as written.
    more = owner.post("/rule-questionnaires/cards", json=send([card("A:1#1"), card("A:1#2", "只答了一半：盖章算吗？", follows="A:1#1")])).json()
    assert (more["id"], more["total"], more["added"]) == (first["id"], 2, 1)
    assert owner.post("/rule-questionnaires/cards", json=send([card("A:1#1", "换一个问题")])).status_code == 409
    assert [q.get("follows") for q in member.get(f"/rule-questionnaires/{first['id']}").json()["questions"]] == [None, "A:1#1"]
    # Sending cards tells nobody, even people who answered this version before.
    answer = {"operation_id": str(uuid.uuid4()), "question_key": "A:1#1", "expected_revision": 0, "choice": "yes", "text": None, "note": None}
    assert member.post(f"/rule-questionnaires/{first['id']}/answers", json=answer).status_code == 200
    third = owner.post("/rule-questionnaires/cards", json=send([card("A:1#3", "盖章算吗？")])).json()
    assert third["added"] == 1 and "notified" not in third
    with api._conn() as conn:
        assert conn.execute("SELECT count(*) FROM engine.jobs WHERE kind='rule_cards_notification'").fetchone()[0] == 0

    documents = [{"key": "A", "title": "A 文件", "clauses": [{"id": "A:1", "category": "", "text": "须已签名，手写或电子均可"}]}]
    changes = {"A:1": {"kind": "changed", "note": "电子签名也算", "sources": [{"question_key": "A:1#1", "answerers": ["读者"]}]}}
    revision = {"version": "v9.0", "revision": 1, "base": {"version": "v9.0", "revision": 0}, "documents": documents, "changes": changes, "origin": "clarification"}
    assert owner.post("/rulebooks/uaes/revisions", json=revision).status_code == 200
    assert member.get(f"/rule-questionnaires/{first['id']}").json()["closed"] is False

    def withdraw(key, reason="产品负责人 2026-12-03：盖章不能代替签名"):
        return {"step": "withdraw", "body": {"version": "v9.0", "cards": [{"key": key, "reason": reason}]}}

    # An answered card is not withdrawn, and a refused step writes nothing.
    answered = owner.post("/rulebooks/uaes/plan", json={"steps": [withdraw("A:1#1")]})
    assert answered.status_code == 409 and answered.json()["error"] == "question_answered", answered.json()
    assert member.post("/rulebooks/uaes/plan", json={"steps": [withdraw("A:1#3")]}).status_code == 403
    done = owner.post("/rulebooks/uaes/plan", json={"steps": [withdraw("A:1#3")]})
    assert done.status_code == 200 and done.json()["done"] == ["withdraw"] and done.json()["revision"]["revision"] == 1
    # The same decision again changes nothing; another decision on the same card is refused.
    assert owner.post("/rulebooks/uaes/plan", json={"steps": [withdraw("A:1#3")]}).status_code == 200
    assert owner.post("/rulebooks/uaes/plan", json={"steps": [withdraw("A:1#3", "另一条决定")]}).json()["error"] == "question_withdrawn"
    view = member.get(f"/rule-questionnaires/{first['id']}").json()
    withdrawn = {q["key"]: q["withdrawn"] for q in view["questions"]}
    assert withdrawn["A:1#1"] is None and withdrawn["A:1#3"]["reason"] == "产品负责人 2026-12-03：盖章不能代替签名" and view["total"] == 2
    late = {**answer, "operation_id": str(uuid.uuid4()), "question_key": "A:1#3"}
    assert member.post(f"/rule-questionnaires/{first['id']}/answers", json=late).json()["error"] == "question_withdrawn"
    # A:1#2 still waits, so the version is not marked clarified; once it is withdrawn, clarifying closes the questionnaires.
    clarified = {"step": "clarified", "body": {"version": "v9.0", "revision": 1}}
    waiting = owner.post("/rulebooks/uaes/plan", json={"steps": [clarified]})
    assert waiting.status_code == 409 and waiting.json()["error"] == "open_cards_remain", waiting.json()
    assert owner.post("/rulebooks/uaes/plan", json={"steps": [withdraw("A:1#2"), clarified]}).status_code == 200
    assert member.get(f"/rule-questionnaires/{first['id']}").json()["closed"] is True
    assert owner.post("/rule-questionnaires/cards", json=send([card("A:1#4")])).json()["error"] == "questionnaire_closed"


def test_a_plan_takes_effect_whole_or_not_at_all(auth_store_factory, tmp_path):
    """The steps checked in one confirmation are one transaction, and each needs the steps before it (#351)."""
    store = auth_store_factory(Settings(feishu_app_id="rulebooks-p", usage_charge_enabled=False, template_root=str(tmp_path), platform_operators="acme-t:ou_owner"))
    api = build_product_store(store.settings, objects=store.objects, role="api")
    owner = TestClient(create_app(store.settings, auth_store=api))
    owner.cookies.set(SESSION_COOKIE, store.create_session(store.upsert_feishu_identity("acme-t", "ou_owner", "负责人")))
    documents = [{"key": "A", "title": "A 文件", "clauses": [{"id": "A:1", "category": "", "text": "须“已签名”"}]}]
    revision = {"step": "revision", "body": {"version": "v7.0", "revision": 0, "base": None, "documents": documents, "changes": {}, "origin": "clarification"}}
    clarified = {"step": "clarified", "body": {"version": "v7.0", "revision": 0}}
    missing = {"step": "withdraw", "body": {"version": "v7.0", "cards": [{"key": "A:1#9", "reason": "产品负责人 2026-12-03：不再问"}]}}

    # A later step that does not hold: the revision before it is not written either.
    refused = owner.post("/rulebooks/uaes/plan", json={"steps": [revision, missing, clarified]})
    assert refused.status_code == 400 and refused.json()["error"] == "question_not_found", refused.json()
    assert owner.get("/rulebooks/uaes").json()["revisions"] == []
    # A step checked without the step it needs is refused, and nothing is written.
    alone = owner.post("/rulebooks/uaes/plan", json={"steps": [clarified]})
    assert alone.status_code == 409 and alone.json()["error"] == "plan_step_requires_revision"
    assert owner.post("/rulebooks/uaes/plan", json={"steps": [clarified, revision]}).json()["error"] == "invalid_rulebook_plan"
    # Only the first step checked: it alone takes effect, and the rest is recorded as left for later.
    first = owner.post("/rulebooks/uaes/plan", json={"steps": [revision], "unselected": ["clarified"], "reason": "还要再看一遍"})
    assert first.status_code == 200 and first.json()["done"] == ["revision"] and first.json()["revision"]["clarified"] is False
    # The rest in another confirmation.
    rest = owner.post("/rulebooks/uaes/plan", json={"steps": [clarified]})
    assert rest.status_code == 200 and rest.json()["revision"]["clarified"]
