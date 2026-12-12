"""The operators' usage overview (/ops/usage, #390): who may read it, and how legacy and names join current usage.
Mocked HTTP only; how each figure is computed is checked against the enterprise's own usage page in the schema tests."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from api import create_app
from api.web_contract import OpsTenantUsageDetail, OpsUsageOverview
from fastapi.testclient import TestClient
from product.feishu import UserTokens
from product.identity import SESSION_COOKIE
from product.settings import Settings
from pydantic import TypeAdapter

LEGACY_URL = "https://legacy.invalid/usage/search"


class Upstream:
    def __init__(self):
        self.legacy_down = False
        self.legacy = [
            {"tenant_key": "legacy-only", "usage_amount": {"credit": 500}, "details": json.dumps({"OpenApp_OperationTime": "2025-11-03 09:16:00"})},
            {"tenant_key": "legacy-only", "usage_amount": {"credit": 300}, "details": json.dumps({"OpenApp_OperationTime": "2025-12-01 18:05:00"})},
            {"tenant_key": "isolated-dev-b", "usage_amount": {"credit": 500}, "details": "{}"},
            {"usage_amount": {"credit": 500}, "details": "{}"},
        ]
        self.legacy_filters: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == LEGACY_URL:
            if self.legacy_down:
                return httpx.Response(500, json={"code": 1})
            body = json.loads(request.content)
            self.legacy_filters.append(body)
            rows = [row for row in self.legacy if "tenant_key" not in body or row.get("tenant_key") == body["tenant_key"]]
            return httpx.Response(200, json={"code": 0, "data": {"list": rows, "has_more": False}})
        if url.endswith("/auth/v3/app_access_token"):
            return httpx.Response(200, json={"code": 0, "app_access_token": "app-access"})
        if url.endswith("/auth/v3/tenant_access_token"):
            key = json.loads(request.content)["tenant_key"]
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "tenant:" + key})
        if url.endswith("/tenant/v2/tenant/query"):
            if request.headers.get("authorization") == "Bearer tenant:isolated-dev-a":
                return httpx.Response(200, json={"code": 0, "data": {"tenant": {"name": "甲方精密"}}})
            return httpx.Response(200, json={"code": 99991672, "msg": "no permission"})
        return httpx.Response(404, json={"code": 1})


@pytest.fixture
def ops(auth_store_factory, seed_usage_event_factory, set_trial_baseline_factory):
    env = {key: value for key, value in os.environ.items() if not key.startswith(("PPAP_", "FEISHU_"))}
    env.update(
        FEISHU_APP_ID="cli_test",
        FEISHU_APP_SECRET="secret",
        FEISHU_AI_ITEM_ID="ai-item-1",
        PPAP_BUILD_SHA="a" * 40,
        PPAP_PLATFORM_OPERATORS="isolated-dev-a:ou_alice",
        PPAP_CLAUSE_REVIEWERS="isolated-dev-a:ou_bob",
        PPAP_LEGACY_USAGE_SEARCH_URL=LEGACY_URL,
    )
    with patch.dict(os.environ, env, clear=True):
        settings = Settings()
        store = auth_store_factory(settings)
        store.seed_isolated_dev()
        store.save_app_ticket("cli_test", "tik")
        upstream = Upstream()
        http = httpx.Client(transport=httpx.MockTransport(upstream.handler))
        client = TestClient(create_app(settings, lambda _s: {"state": "ok"}, lambda _s: {"state": "ok"}, store, http))

        def sign_in(subject: str) -> None:
            client.cookies.clear()
            now = datetime.now(timezone.utc)
            raw = store.create_session(store.principal_for_fixture(subject), UserTokens("user-access", "user-refresh", now + timedelta(hours=1), now + timedelta(days=7)))
            client.cookies.set(SESSION_COOKIE, raw)

        alice, carol = store.principal_for_fixture("alice"), store.principal_for_fixture("carol")
        seed_usage_event_factory(store, alice, "ai-item-1", 1200, False, "unknown")
        seed_usage_event_factory(store, carol, "ai-item-1", 500, True, "none")
        set_trial_baseline_factory(store, "never-signed-in", "ai-item-1", 12000)
        yield client, upstream, sign_in, store, settings
        http.close()


def test_only_a_platform_operators_own_web_sign_in_reads_the_overview(ops):
    client, _, sign_in, _, settings = ops
    assert client.get("/ops/usage").json() == {"error": "unauthenticated"}
    # A named clause reviewer, an ordinary member of the operator's own enterprise, another enterprise's member.
    for subject, reviewers in (("bob", "isolated-dev-a:ou_bob"), ("bob", ""), ("carol", "isolated-dev-a:ou_bob")):
        settings.clause_reviewers = reviewers
        sign_in(subject)
        refused = client.get("/ops/usage")
        assert (refused.status_code, refused.json()) == (403, {"error": "platform_operator_required"})
        assert client.get("/ops/usage/isolated-dev-a").status_code == 403
    sign_in("alice")
    # The Docs add-on and the Feishu Project plugin call with a bearer token, even beside the operator's cookie.
    assert client.get("/ops/usage", headers={"Authorization": "Bearer docs-or-plugin"}).json() == {"error": "web_session_required"}
    assert client.get("/ops/usage").status_code == 200


def test_only_the_usage_overview_crosses_enterprises(ops):
    client, _, sign_in, store, _ = ops
    carol = store.principal_for_fixture("carol")
    staged = store.create_staging(carol, "另一家的文件.xlsx", "application/octet-stream", 4)
    sign_in("alice")
    assert client.get(f"/files/{staged.file_id}/versions/{staged.id}").status_code == 403
    own = client.get("/audit-usage", params={"range": "all"}).json()
    assert own["organization_id"] == store.principal_for_fixture("alice").tenant_id
    assert own["unattributed"]["points"] == 1200


def test_delegated_and_card_calls_are_refused_even_for_an_operator():
    from api.ops import operator_refusal
    from product.mcp import Delegation
    from starlette.requests import Request

    settings = Settings(platform_operators="isolated-dev-a:ou_alice")
    operator = object()
    for key, value in (("ppap.delegation", object.__new__(Delegation)), ("ppap.card_session", operator)):
        request = Request({"type": "http", "method": "GET", "path": "/ops/usage", "headers": [], key: value})
        refused = operator_refusal(request, lambda _request: operator, settings)
        assert refused is not None and refused.status_code == 403 and json.loads(refused.body) == {"error": "web_session_required"}


def test_every_enterprise_is_listed_with_legacy_and_its_feishu_name(ops):
    client, upstream, sign_in, store, _ = ops
    # Signed in here once, used nothing, paid in legacy: it is a current enterprise with nothing to show here.
    with store._conn() as conn:
        conn.execute("INSERT INTO product.tenants (id, provider, external_key, display_name) VALUES (gen_random_uuid(), 'feishu', 'signed-in-only', 'feishu:signed-in-only')")
    upstream.legacy.append({"tenant_key": "signed-in-only", "usage_amount": {"credit": 500}, "details": "{}"})
    sign_in("alice")
    body = client.get("/ops/usage").json()
    TypeAdapter(OpsUsageOverview).validate_python(body)
    rows = {row["tenant_key"]: row for row in body["tenants"]}
    assert set(rows) == {"isolated-dev-a", "isolated-dev-b", "legacy-only", "never-signed-in", "signed-in-only"}
    signed_in = rows["signed-in-only"]
    assert (signed_in["current"], signed_in["points"], signed_in["channels"], signed_in["legacy"]["paid_points"]) == (True, 0, {"meego": 0, "other": 0}, 500)
    assert body["legacy"] == {"available": True, "unassigned_count": 1}
    mine = rows["isolated-dev-a"]
    assert (mine["name"], mine["current"], mine["points"], mine["file_count"], mine["unattributed_points"]) == ("甲方精密", True, 1200, 0, 1200)
    assert mine["channels"] == {"meego": 0, "other": 1200}
    assert mine["free"] == {"total": 10000, "used": 0}
    # Current paid usage is never legacy's, even before Feishu confirms it.
    assert mine["legacy"] == {"paid_count": 0, "paid_points": 0, "trial_points": 0}
    assert rows["isolated-dev-b"]["name"] is None
    assert rows["isolated-dev-b"]["free"] == {"total": 10000, "used": 500}
    assert rows["isolated-dev-b"]["legacy"] == {"paid_count": 1, "paid_points": 500, "trial_points": 0}
    legacy_only = rows["legacy-only"]
    assert (legacy_only["current"], legacy_only["points"], legacy_only["free"]) == (False, 0, {"total": 10000, "used": 0})
    assert legacy_only["legacy"] == {"paid_count": 2, "paid_points": 800, "trial_points": 0}
    # A legacy trial larger than the free points counts as all of them, never more.
    assert rows["never-signed-in"]["free"] == {"total": 10000, "used": 10000}
    assert rows["never-signed-in"]["legacy"]["trial_points"] == 12000
    assert upstream.legacy_filters[0]["ai_item_id"] == "ai-item-1" and "tenant_key" not in upstream.legacy_filters[0]


def test_an_unreadable_legacy_is_said_and_current_figures_still_show(ops):
    client, upstream, sign_in, _, _ = ops
    upstream.legacy_down = True
    sign_in("alice")
    body = client.get("/ops/usage").json()
    assert body["legacy"] == {"available": False, "unassigned_count": None}
    rows = {row["tenant_key"]: row for row in body["tenants"]}
    assert "legacy-only" not in rows
    assert rows["isolated-dev-a"]["points"] == 1200
    assert rows["isolated-dev-b"]["legacy"] == {"paid_count": None, "paid_points": None, "trial_points": 0}
    detail = client.get("/ops/usage/isolated-dev-b").json()
    assert detail["legacy_records"] is None
    assert detail["tenant"]["legacy"]["paid_count"] is None
    # An enterprise unknown here cannot be said to be unknown in legacy too.
    unknown = client.get("/ops/usage/legacy-only")
    assert (unknown.status_code, unknown.json()) == (404, {"error": "legacy_unavailable"})


def test_one_enterprise_lists_its_legacy_records_in_beijing_time(ops):
    client, upstream, sign_in, _, _ = ops
    sign_in("alice")
    detail = client.get("/ops/usage/legacy-only").json()
    TypeAdapter(OpsTenantUsageDetail).validate_python(detail)
    assert upstream.legacy_filters[-1]["tenant_key"] == "legacy-only"
    assert detail["legacy_records"] == [
        {"occurred_at": "2025-12-01T18:05:00+08:00", "points": 300},
        {"occurred_at": "2025-11-03T09:16:00+08:00", "points": 500},
    ]
    assert (detail["initiators"], detail["files"]) == ([], [])
    mine = client.get("/ops/usage/isolated-dev-a").json()
    assert mine["tenant"]["name"] == "甲方精密" and mine["legacy_records"] == []
    assert client.get("/ops/usage/no-such-enterprise").status_code == 404
    assert client.get("/ops/usage/bad%20key").status_code == 404
