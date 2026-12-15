"""The Web and Feishu Project can spend an enterprise's PPAP points only once."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from threading import Barrier

import httpx
from documents.ai import AIResult
from fastapi.testclient import TestClient
from product.identity import SESSION_COOKIE
from product.store.meego import MeegoStore
from worker import process_claimed

from apps.api.tests.test_meego import feishu_login, workbook_bytes
from apps.api.tests.test_meego_node import EnterpriseSpace


class SharedSpace(EnterpriseSpace):
    def route(self, request):
        if request.method == "GET" and "/partner_ai/v1/tenant_ai_items/" in request.url.path:
            # Only the enterprise's PPAP points are available, even if both entries race for the last file.
            item = {"enabled": True, "user_quota": 0, "ai_package_purchased": False}
            return httpx.Response(200, json={"code": 0, "data": {"tenant_ai_item": item}})
        return super().route(request)


@contextmanager
def web_login(space, enterprise):
    principal, cookie = feishu_login(space.api, enterprise, "web")
    with closing(TestClient(space.client.app, cookies={SESSION_COOKIE: cookie})) as web:
        yield web, principal


def prepare_web_submission(space, web, principal):
    """Prepare a separate Web task before either entry spends any points."""
    data = workbook_bytes(part="P-2")
    staged = space.api.create_staging(principal, "Web 控制计划.xlsx", "application/octet-stream", len(data))
    version = space.api.finalize_version(space.api.put_blob(staged, data))
    validation = space.api.accept_file_validation(principal, str(uuid.uuid4()), version.file_id, version.id)
    process_claimed(space.worker, space.worker.claim_job("web"), "web")
    file = {"file_version_id": version.id, "validation_id": validation["id"], "selection": "selected", "removal_reason": None}
    body = {"request_id": str(uuid.uuid4()), "customer_preference": "UAES", "files": [file]}
    created = web.post("/audit-tasks", json=body).raise_for_status().json()

    def recognize(operation, **_):
        return AIResult({"document_type": "控制计划"} if operation == "document_classification" else {"part_number": "P-2", "customer": "UAES"})

    process_claimed(space.worker, space.worker.claim_job("web"), "web", rule_ai=recognize)
    path = f"/audit-tasks/{created['id']}"
    task = web.get(path).raise_for_status().json()
    assert task["estimated_points"] == 500
    command = {"request_id": str(uuid.uuid4()), "expected_revision": task["input_revision"], "expected_confirmation_basis_digest": task["confirmation_basis_digest"]}
    return lambda: web.post(path + "/confirm", json=command)


def check_balance(space, web, remaining):
    usage = web.get("/audit-usage").raise_for_status().json()
    assert usage["summary"]["free_remaining"]["value"] == space.space_info()["points"]["remaining"] == remaining
    return usage["entries"]


def test_web_and_project_debit_the_same_enterprise_but_attribute_each_round_to_its_sender(auth_store_factory, monkeypatch):
    with SharedSpace(auth_store_factory, monkeypatch, 1000) as space, web_login(space, space.host.enterprise) as (web, sender):
        space.api.settings.current_tenant_allowlist += ",other-enterprise"
        space.api.settings.feishu_trial_quota_overrides["other-enterprise"] = 700
        with web_login(space, "other-enterprise") as (other, _):
            confirm = prepare_web_submission(space, web, sender)
            assert not check_balance(space, web, 1000)
            accepted = confirm().raise_for_status().json()
            [entry] = check_balance(space, web, 500)
            assert entry["reference"]["round_id"] == accepted["round_id"]
            space.finish_round(passed=True)

            space.submit_round()
            assert space.summary()["submission"]["state"] == "accepted"
            entries = check_balance(space, web, 0)
            assert len(entries) == 2 and all(row["points"] == 500 for row in entries)
            supplier, _ = MeegoStore(space.api).load_host_session(space.supplier["Authorization"].removeprefix("Bearer "))
            # Neither charge should create a new Feishu reporting obligation.
            assert space.charged() == (2, [(sender.user_id, 500, True, "none"), (supplier.principal.user_id, 500, True, "none")])
            assert not space.feishu_calls
            isolated = other.get("/audit-usage").raise_for_status().json()
            assert isolated["summary"]["free_remaining"]["value"] == 700 and isolated["total"] == 0


def test_missing_usage_item_is_not_a_full_or_empty_balance(auth_store_factory, monkeypatch):
    with SharedSpace(auth_store_factory, monkeypatch, 1000) as space, web_login(space, space.host.enterprise) as (web, _):
        monkeypatch.setattr(space.api.settings, "feishu_ai_item_id", "")
        assert not check_balance(space, web, None)


def test_web_and_project_cannot_both_spend_the_last_500_points(auth_store_factory, monkeypatch):
    with SharedSpace(auth_store_factory, monkeypatch, 500) as space, web_login(space, space.host.enterprise) as (web, sender):
        confirm = prepare_web_submission(space, web, sender)
        accept = space.api.confirm_audit_task
        ready = Barrier(2, timeout=30)

        def together(*args, **kwargs):
            ready.wait()
            return accept(*args, **kwargs)

        monkeypatch.setattr(space.api, "confirm_audit_task", together)
        with ThreadPoolExecutor(1) as pool:
            project = pool.submit(space.submit_round)
            response = confirm()
            project.result(timeout=30)
        submission = space.summary()["submission"]
        if response.status_code == 201:
            assert submission["state"] == "blocked" and submission["reason_code"] == "points_insufficient"
        else:
            assert response.status_code == 409 and response.json()["error"] == "usage_balance_empty"
            assert submission["state"] == "accepted"
        assert len(check_balance(space, web, 0)) == 1
        rounds, charges = space.charged()
        assert rounds == 1 and len(charges) == 1 and charges[0][1] == 500
