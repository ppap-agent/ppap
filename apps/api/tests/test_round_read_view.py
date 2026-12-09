from types import SimpleNamespace
from unittest.mock import Mock

from api.audit_routes import register_audit_routes
from fastapi import FastAPI
from fastapi.testclient import TestClient
from product.identity import Resource


def client_for(*, tenant="tenant", authenticated=True, creator="reader", finding=None, work_item=False, provider="feishu"):
    store = Mock()
    store.round_from_work_item.return_value = work_item
    store.resource.return_value = Resource("round", "tenant", "audit_round", created_by=creator)
    store.get_round.side_effect = lambda identity, *, read_view=False, principal=None: {"id": identity, "inputs": [{"file_version_id": "a"}], "findings": [finding] if finding else []}
    store.save_review.side_effect = lambda principal, identity, *args, **kwargs: {"id": identity}
    principal = SimpleNamespace(user_id="reader", tenant_id=tenant, provider=provider) if authenticated else None
    app = FastAPI()
    register_audit_routes(app, store, lambda request: principal, Mock())
    return TestClient(app)


def test_the_enterprise_reads_a_round_and_its_creator_or_the_work_items_enterprise_reviews_it():
    body = {"item_key": "coverage:version:1", "judgment": "unknown", "rationale": "需核对原件", "next_step": "", "version": 0}
    for client, expected in (
        (client_for(authenticated=False), 401),
        (client_for(tenant="other"), 403),
        (client_for(creator="colleague"), 403),
        (client_for(), 200),
        # A round from a Feishu Project work item follows the enterprise, not its creator (#388): the enterprise's
        # people review it, the member who submitted it with the Feishu Project identity alone does not.
        (client_for(creator="colleague", work_item=True), 200),
        (client_for(tenant="other", creator="colleague", work_item=True), 403),
        (client_for(work_item=True, provider="meego"), 403),
    ):
        assert client.put("/rounds/round/reviews", json=body).status_code == expected
    assert client_for(creator="colleague").get("/rounds/round").status_code == 200
    assert client_for(tenant="other").get("/rounds/round").status_code == 403


def test_round_does_not_export_private_diagnostic_operands_through_the_raw_finding():
    semantic = {
        "sources": [{"file_version_id": "a", "excerpt": "可见"}, {"file_version_id": "another-round", "excerpt": "不可公开的值"}],
        "diagnostic_schema_version": "1",
        "diagnostic_points": [{"point_id": "x", "actual": "不可公开的值"}],
        "deep_review": {"decision": "amended", "reason": "复核了证据", "program_status": "NG", "patches": [{"original_source": {"excerpt": "不可公开的值"}}]},
    }
    client = client_for(finding={"status": "NG", "locator": {"file_version_id": "a", "semantic": semantic}})
    assert client.get("/rounds/round").json()["findings"][0] == {
        "status": "NG",
        "locator": {
            "file_version_id": "a",
            "semantic": {"sources": [{"file_version_id": "a", "excerpt": "可见"}], "deep_review": {"decision": "amended", "reason": "复核了证据", "program_status": "NG"}},
        },
    }
