"""Identity and Feishu OAuth surface. Not an S02 live login proof."""

from __future__ import annotations

import os
import unittest
import uuid
from unittest.mock import patch

import pytest
from api import create_app
from fastapi.testclient import TestClient
from product.feishu import (
    AppMismatch,
    AppTicket,
    FeishuError,
    UnauthenticatedEvent,
    accept_event,
    user_info,
)
from product.fixtures import SUBJECTS
from product.identity import Principal, Resource, can_modify, can_read, identity_key, safe_return_to
from product.settings import Settings


def _clean_env(**extra: str):
    keep = {key: value for key, value in os.environ.items() if not key.startswith(("PPAP_", "FEISHU_"))}
    keep.update(extra)
    return patch.dict(os.environ, keep, clear=True)


class DecisionTests(unittest.TestCase):
    def test_identity_ignores_email(self):
        key = identity_key("feishu", "cli_1", "tenant-a", "ou_1")
        self.assertEqual(key, ("feishu", "cli_1", "tenant-a", "ou_1"))
        with self.assertRaises(ValueError):
            identity_key("feishu", "cli_1", "", "ou_1")

    def test_enterprise_reads_and_only_the_creator_modifies(self):
        alice = Principal("u1", "t1", "feishu", "app", "tk1", "ou_1", "member")
        bob = Principal("u2", "t1", "feishu", "app", "tk1", "ou_2", "member")
        carol = Principal("u3", "t2", "feishu", "app", "tk2", "ou_3", "member")
        for kind in ("audit_draft", "audit_round", "file"):
            resource = Resource("r1", "t1", kind, created_by="u1")
            self.assertTrue(can_read(alice, resource) and can_modify(alice, resource))
            self.assertTrue(can_read(bob, resource))
            self.assertFalse(can_modify(bob, resource))
            self.assertFalse(can_read(carol, resource) or can_modify(carol, resource))
        # A resource whose creator is unknown is read-only for everyone; a template is never a resource read.
        self.assertFalse(can_modify(alice, Resource("r2", "t1", "audit_round")))
        self.assertFalse(can_read(alice, Resource("r3", "t1", "template", created_by="u1")))

    def test_return_to_rejects_foreign_origin(self):
        with _clean_env():
            settings = Settings()
        self.assertTrue(safe_return_to("http://127.0.0.1:4173/#/r", settings).startswith("http://127.0.0.1:4173"))
        self.assertEqual(safe_return_to("https://evil.example/#/r", settings), "http://127.0.0.1:4173/")

    def test_public_web_origin_is_canonical_return_and_cors(self):
        with _clean_env(PPAP_WEB_URL="https://ppap.example"):
            settings = Settings()
        dest = "https://ppap.example/?resource=abc"
        self.assertEqual(safe_return_to(dest, settings), dest)
        self.assertEqual(safe_return_to("https://evil.example/#/r", settings), "https://ppap.example/")
        self.assertEqual(settings.canonical_web_url(), "https://ppap.example")
        self.assertIn("https://ppap.example", settings.web_origins())
        self.assertIn("http://127.0.0.1:4173", settings.web_origins())

    def test_production_web_origin_is_explicit(self):
        with _clean_env(
            PPAP_PROFILE="production",
            PPAP_PG_API_PASSWORD="prod-api",
            PPAP_PG_WORKER_PASSWORD="prod-worker",
            PPAP_PG_MIGRATOR_PASSWORD="prod-migrator",
            PPAP_PG_BOOTSTRAP_PASSWORD="prod-boot",
            PPAP_S3_ACCESS_KEY="prod-access",
            PPAP_S3_SECRET_KEY="prod-secret",
            PPAP_S3_ENDPOINT="https://objects.example.internal",
            PPAP_MODEL_TEXT_BASE_URL="https://llm.example",
            PPAP_MODEL_TEXT_MODEL="x",
            PPAP_WEB_URL="https://app.example",
        ):
            settings = Settings()
        self.assertEqual(settings.web_origins(), ["https://app.example"])
        self.assertEqual(safe_return_to("http://127.0.0.1:4173/", settings), "https://app.example/")


class FeishuParseTests(unittest.TestCase):
    def test_accept_event_requires_verification_token_and_app(self):
        with _clean_env(FEISHU_APP_ID="cli_test", FEISHU_APP_SECRET="secret", FEISHU_VERIFICATION_TOKEN="verify-test"):
            settings = Settings()
        ticket = {
            "header": {"event_type": "app_ticket", "token": "verify-test", "app_id": "cli_test"},
            "event": {"app_ticket": "tik", "app_id": "cli_test"},
        }
        self.assertIsInstance(accept_event(settings, ticket), AppTicket)
        self.assertIsInstance(accept_event(settings, {**ticket, "header": {**ticket["header"], "token": "nope"}}), UnauthenticatedEvent)
        missing_token = {"header": {"event_type": "app_ticket", "app_id": "cli_test"}, "event": {"app_ticket": "tik"}}
        self.assertIsInstance(accept_event(settings, missing_token), UnauthenticatedEvent)
        other_app = {
            "header": {"event_type": "app_ticket", "token": "verify-test", "app_id": "cli_other"},
            "event": {"app_ticket": "tik", "app_id": "cli_other"},
        }
        self.assertIsInstance(accept_event(settings, other_app), AppMismatch)
        with _clean_env(FEISHU_APP_ID="cli_test", FEISHU_APP_SECRET="secret"):
            bare = Settings()
        self.assertIsInstance(accept_event(bare, ticket), UnauthenticatedEvent)

    def test_user_info_requires_tenant_and_subject(self):
        class Http:
            def get(self, *args, **kwargs):
                class R:
                    status_code = 200

                    def json(self):
                        return {"data": {"email": "a@b.c", "name": "Ada"}}

                return R()

        with self.assertRaises(FeishuError):
            user_info(Http(), "token")


class HttpAuthTests(unittest.TestCase):
    @pytest.fixture(autouse=True)
    def _owner_store(self, auth_store_factory):
        self.auth_store = auth_store_factory

    def setUp(self):
        self._env = _clean_env(
            FEISHU_APP_ID="cli_test",
            FEISHU_APP_SECRET="secret",
            FEISHU_VERIFICATION_TOKEN="verify-test",
            PPAP_BUILD_SHA="a" * 40,
        )
        self._env.start()
        self.settings = Settings()
        self.store = self.auth_store(self.settings)
        self.store.seed_isolated_dev()
        self.client = TestClient(create_app(self.settings, lambda _s: {"state": "ok"}, lambda _s: {"state": "ok"}, self.store))

    def tearDown(self):
        self._env.stop()

    def _cookie(self, subject: str) -> dict[str, str]:
        self.client.cookies.clear()
        response = self.client.post("/isolated-dev/sessions", json={"subject": subject})
        self.assertEqual(response.status_code, 200)
        raw = response.cookies.get("ppap_session")
        self.client.cookies.clear()
        return {"ppap_session": raw}

    def test_me_and_logout(self):
        cookies = self._cookie("alice")
        me = self.client.get("/me", cookies=cookies)
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["identity"]["subject"], SUBJECTS["alice"]["subject"])
        self.assertNotIn("email", str(me.json()).lower())
        gone = self.client.post("/logout", cookies=cookies)
        self.assertEqual(gone.status_code, 200)
        self.assertEqual(self.client.get("/me", cookies=cookies).status_code, 401)

    def test_request_logging_never_loads_a_session_and_each_request_still_authenticates(self):
        cookies = self._cookie("alice")
        self.client.cookies.update(cookies)
        with patch.object(self.store, "load_session", wraps=self.store.load_session) as loads:
            self.assertEqual(self.client.get("/public-config").status_code, 200)
            self.assertEqual(loads.call_count, 0, "public configuration must not authenticate just for logging")
            self.assertEqual(self.client.get("/me").status_code, 200)
            self.assertEqual(loads.call_count, 1, "logging must not repeat the route's session read")
            self.store.revoke_session(cookies["ppap_session"])
            self.assertEqual(self.client.get("/me").status_code, 401)
            self.assertEqual(loads.call_count, 2, "a later request must not reuse a prior authorization")

    def test_file_is_read_by_the_enterprise_and_versioned_by_its_creator(self):
        meta = {"original_filename": "plan.xlsx", "content_type": "application/octet-stream", "byte_size": 3}
        alice, bob, carol = self._cookie("alice"), self._cookie("bob"), self._cookie("carol")
        created = self.client.post("/files", json=meta, cookies=alice).json()
        version = f"/files/{created['file_id']}/versions/{created['id']}"
        self.assertEqual(self.client.put(version + "/blob", content=b"abc", cookies=alice).status_code, 200)
        self.assertEqual(self.client.post(version + "/finalize", cookies=alice).status_code, 200)
        self.assertEqual(self.client.get(version, cookies=bob).status_code, 200)
        self.assertEqual(self.client.get(version, cookies=carol).json(), {"error": "access_denied"})
        self.assertEqual(self.client.post(f"/files/{created['file_id']}/versions", json=meta, cookies=bob).status_code, 403)
        self.assertEqual(self.client.post(f"/files/{created['file_id']}/versions", json=meta, cookies=alice).status_code, 201)
        # Only a file takes file versions, even from the creator of another object.
        preparation = {"version": 1, "customer_preference": None, "predecessor_id": None, "uploads": [], "files": []}
        draft = self.client.post("/drafts", json={"request_id": str(uuid.uuid4()), "upload_preparation": preparation}, cookies=alice).json()["id"]
        self.assertEqual(self.client.post(f"/files/{draft}/versions", json=meta, cookies=alice).json(), {"error": "access_denied"})

    def test_sign_in_asks_for_every_enabled_user_scope(self):
        from urllib.parse import parse_qs, urlparse

        from product.feishu import USER_SCOPES

        scopes = parse_qs(urlparse(self.client.get("/login/feishu", follow_redirects=False).headers["location"]).query)["scope"][0].split(" ")
        self.assertEqual(scopes, list(USER_SCOPES))
        # Uploading to the person's Drive, reading and exporting their files, and the report document (#359) all
        # come from this one sign-in; a person who never saw a scope on the authorization page does not hold it.
        needed_by_features = ("offline_access", "drive:file:upload", "drive:drive", "docx:document:create", "docs:permission.setting:write_only", "docs:document.media:upload")
        for needed in (*needed_by_features, "partner_ai:tenant_ai_item:read"):
            self.assertIn(needed, scopes)

    def test_login_disabled_without_feishu_credentials(self):
        with _clean_env(PPAP_BUILD_SHA="a" * 40):
            settings = Settings()
        client = TestClient(create_app(settings, lambda _s: {"state": "ok"}, lambda _s: {"state": "ok"}, self.auth_store(settings)))
        self.assertEqual(client.get("/login/feishu").status_code, 409)

    def test_unauthenticated_and_unknown_resource(self):
        self.assertEqual(self.client.get("/me").status_code, 401)
        self.assertEqual(self.client.get("/files/x/versions/y").status_code, 401)
        cookies = self._cookie("alice")
        denied = self.client.get("/files/not-a-uuid/versions/not-a-uuid", cookies=cookies)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json(), {"error": "access_denied"})

    def _oauth_client(self, http, settings=None):
        settings = settings or self.settings
        return TestClient(
            create_app(
                settings,
                lambda _s: {"state": "ok"},
                lambda _s: {"state": "ok"},
                self.auth_store(settings),
                http,
            )
        )

    def _complete_login(self, client, return_to="http://127.0.0.1:4173/"):
        from urllib.parse import parse_qs, urlparse

        start = client.get("/login/feishu", params={"return_to": return_to}, follow_redirects=False)
        state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
        done = client.get("/login/feishu/callback", params={"code": "ok", "state": state}, follow_redirects=False)
        self.assertEqual(done.status_code, 303)
        raw = done.cookies.get("ppap_session")
        self.assertTrue(raw)
        return done, raw

    def test_oauth_refresh_renews_expired_access(self):
        http = _TokenHttp(expires_in=0, refresh_expires_in=2592000)
        client = self._oauth_client(http)
        _done, raw = self._complete_login(client)
        self.assertIn("authorization_code", http.grants)
        me = client.get("/me", cookies={"ppap_session": raw})
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["identity"]["subject"], "ou_ada")
        self.assertIn("refresh_token", http.grants)
        self.assertIn("Max-Age=43200", _done.headers["set-cookie"])
        # Rotation keeps the same product session, and a fresh access token
        # does not trigger another provider refresh on the next request.
        refreshes = http.grants.count("refresh_token")
        self.assertEqual(client.get("/me", cookies={"ppap_session": raw}).status_code, 200)
        self.assertEqual(http.grants.count("refresh_token"), refreshes)

    def test_oauth_expired_refresh_cannot_continue(self):
        http = _TokenHttp(expires_in=0, refresh_expires_in=0)
        client = self._oauth_client(http)
        _done, raw = self._complete_login(client)
        me = client.get("/me", cookies={"ppap_session": raw})
        self.assertEqual(me.status_code, 401)
        self.assertNotIn("refresh_token", http.grants)

    def test_allowlist_blocks_unknown_tenant_host_session(self):
        with _clean_env(
            FEISHU_APP_ID="cli_test",
            FEISHU_APP_SECRET="secret",
            FEISHU_VERIFICATION_TOKEN="verify-test",
            PPAP_CURRENT_TENANT_ALLOWLIST="2caeb428f08e175d",
            PPAP_BUILD_SHA="a" * 40,
        ):
            settings = Settings()
        client = self._oauth_client(_TokenHttp(), settings)
        host = client.post("/login/feishu/host", json={"code": "host-code"})
        self.assertEqual(host.status_code, 403)
        self.assertEqual(host.json(), {"error": "tenant_not_allowed"})
        self.assertFalse(host.cookies.get("ppap_session"))

    def test_production_without_an_admission_list_admits_nobody(self):
        with _clean_env(
            PPAP_PROFILE="production",
            PPAP_PG_API_PASSWORD="prod-api",
            PPAP_PG_WORKER_PASSWORD="prod-worker",
            PPAP_PG_MIGRATOR_PASSWORD="prod-migrator",
            PPAP_PG_BOOTSTRAP_PASSWORD="prod-boot",
            PPAP_S3_ACCESS_KEY="prod-access",
            PPAP_S3_SECRET_KEY="prod-secret",
            PPAP_S3_ENDPOINT="https://objects.example.internal",
            PPAP_MODEL_TEXT_BASE_URL="https://llm.example",
            PPAP_MODEL_TEXT_MODEL="x",
            PPAP_WEB_URL="https://app.example",
            FEISHU_APP_ID="cli_test",
            FEISHU_APP_SECRET="secret",
            FEISHU_VERIFICATION_TOKEN="verify-test",
            PPAP_BUILD_SHA="a" * 40,
        ):
            settings = Settings()
        self.assertEqual(settings.current_tenant_allowlist, "")
        client = self._oauth_client(_TokenHttp(), settings)
        host = client.post("/login/feishu/host", json={"code": "host-code"})
        self.assertEqual((host.status_code, host.json()), (403, {"error": "tenant_not_allowed"}))
        self.assertFalse(host.cookies.get("ppap_session"))

    def test_enter_edition_requires_allowlisted_session(self):
        with _clean_env(
            FEISHU_APP_ID="cli_test",
            FEISHU_APP_SECRET="secret",
            FEISHU_VERIFICATION_TOKEN="verify-test",
            PPAP_CURRENT_TENANT_ALLOWLIST="tk-live",
            PPAP_WEB_URL="http://127.0.0.1:4173",
            PPAP_PUBLIC_API_URL="http://127.0.0.1:8080",
            PPAP_BUILD_SHA="a" * 40,
        ):
            settings = Settings()
        client = self._oauth_client(_TokenHttp(), settings)
        missing = client.get("/enter-current", follow_redirects=False)
        self.assertEqual(missing.status_code, 302)
        self.assertIn("/login/feishu", missing.headers["location"])
        self.assertIn("enter-current", missing.headers["location"])
        self.assertFalse(missing.cookies.get("ppap_edition"))
        denied_host = client.post("/login/feishu/host", json={"code": "host-code"})
        self.assertEqual(denied_host.status_code, 200)
        cookie = denied_host.cookies.get("ppap_session")
        allowed = client.get("/enter-current", cookies={"ppap_session": cookie}, follow_redirects=False)
        self.assertEqual(allowed.status_code, 302)
        self.assertEqual(allowed.headers["location"], "http://127.0.0.1:4173/tasks/new")
        self.assertEqual(allowed.cookies.get("ppap_edition"), "current")
        legacy = client.get("/enter-legacy", cookies={"ppap_session": cookie}, follow_redirects=False)
        self.assertEqual(legacy.status_code, 302)
        self.assertEqual(legacy.headers["location"], "http://127.0.0.1:4173/")
        self.assertEqual(legacy.cookies.get("ppap_edition"), "legacy")

    def test_enter_current_preserves_deep_links_through_oauth(self):
        from urllib.parse import parse_qs, urlsplit

        with _clean_env(
            FEISHU_APP_ID="cli_test",
            FEISHU_APP_SECRET="secret",
            FEISHU_VERIFICATION_TOKEN="verify-test",
            PPAP_CURRENT_TENANT_ALLOWLIST="tk-live",
            PPAP_WEB_URL="http://127.0.0.1:4173",
            PPAP_PUBLIC_API_URL="http://127.0.0.1:8080",
            PPAP_BUILD_SHA="a" * 40,
        ):
            settings = Settings()
        for target in (
            "",
            "http://127.0.0.1:4173/",
            "http://127.0.0.1:4173/audit?task=frozen-task&report=frozen-report#clause-2",
            "http://127.0.0.1:4173/audit?share=frozen-share",
            "http://127.0.0.1:4173/?round=frozen-round&clause=rule-2",
            "http://127.0.0.1:4173/tasks/frozen-task?file=frozen-file&report=frozen-report#clause-2",
            "http://127.0.0.1:4173/tasks/task?expectedRound=frozen-round&file=original&clause=CP%3A8&focus=review",
            "http://127.0.0.1:4173/files?archiveDoc=frozen-document&auditRef=frozen-round",
        ):
            with self.subTest(target=target):
                client = self._oauth_client(_TokenHttp(), settings)
                start = client.get("/enter-current", params={"return_to": target}, follow_redirects=False)
                self.assertEqual(start.status_code, 302)
                self.assertFalse(start.cookies.get("ppap_edition"))
                login_url = urlsplit(start.headers["location"])
                self.assertEqual(login_url.path, "/login/feishu")
                self.assertEqual((login_url.scheme, login_url.netloc), ("http", "127.0.0.1:8080"))
                entry_url = parse_qs(login_url.query)["return_to"][0]
                self.assertEqual(urlsplit(entry_url).path, "/enter-current")
                done, raw = self._complete_login(client, entry_url)
                self.assertEqual(done.headers["location"], entry_url)
                entry = urlsplit(done.headers["location"])
                landed = client.get(entry.path + ("?" + entry.query if entry.query else ""), cookies={"ppap_session": raw}, follow_redirects=False)
                self.assertEqual(landed.status_code, 302)
                self.assertEqual(landed.headers["location"], target or "http://127.0.0.1:4173/tasks/new")
                self.assertEqual(landed.cookies.get("ppap_edition"), "current")

    def test_cancelled_edition_login_stops_and_explicit_retry_retains_the_target(self):
        from html import unescape
        from urllib.parse import parse_qs, urlsplit

        client = self._oauth_client(_TokenHttp())
        target = "http://127.0.0.1:4173/tasks/task?expectedRound=round&file=version&clause=CP%3A8&focus=review"
        start = client.get("/enter-current", params={"return_to": target}, follow_redirects=False)
        login = urlsplit(start.headers["location"])
        provider = client.get(login.path + "?" + login.query, follow_redirects=False)
        state = parse_qs(urlsplit(provider.headers["location"]).query)["state"][0]
        callback = client.get("/login/feishu/callback", params={"state": state, "error": "access_denied"}, follow_redirects=False)
        stopped = client.get(callback.headers["location"], follow_redirects=False)
        self.assertEqual(stopped.status_code, 401)
        self.assertIn("已取消飞书登录", stopped.text)
        self.assertNotIn("location", stopped.headers)
        self.assertFalse(stopped.cookies.get("ppap_edition"))
        self.assertIn('href="', stopped.text)
        retry_url = unescape(stopped.text.split('href="', 1)[1].split('"', 1)[0])
        self.assertEqual(retry_url, start.headers["location"])

    def test_enter_current_rejects_foreign_and_recursive_destinations(self):
        with _clean_env(
            FEISHU_APP_ID="cli_test",
            FEISHU_APP_SECRET="secret",
            FEISHU_VERIFICATION_TOKEN="verify-test",
            PPAP_CURRENT_TENANT_ALLOWLIST="tk-live",
            PPAP_WEB_URL="http://127.0.0.1:4173",
            PPAP_BUILD_SHA="a" * 40,
        ):
            settings = Settings()
        client = self._oauth_client(_TokenHttp(), settings)
        self.assertEqual(client.post("/login/feishu/host", json={"code": "host-code"}).status_code, 200)
        for target in (
            "https://evil.example/audit?task=other",
            "http://127.0.0.1:4173@evil.example/audit",
            "http://127.0.0.1:4173/enter-current?return_to=loop",
            "http://127.0.0.1:4173/enter-legacy",
        ):
            with self.subTest(target=target):
                result = client.get("/enter-current", params={"return_to": target}, follow_redirects=False)
                self.assertEqual(result.status_code, 302)
                self.assertEqual(result.headers["location"], "http://127.0.0.1:4173/tasks/new")

    def test_enter_edition_hides_route_from_other_tenants(self):
        with _clean_env(
            FEISHU_APP_ID="cli_test",
            FEISHU_APP_SECRET="secret",
            FEISHU_VERIFICATION_TOKEN="verify-test",
            PPAP_CURRENT_TENANT_ALLOWLIST="2caeb428f08e175d",
            PPAP_WEB_URL="http://127.0.0.1:4173",
            PPAP_PUBLIC_API_URL="http://127.0.0.1:8080",
            PPAP_BUILD_SHA="a" * 40,
        ):
            settings = Settings()
        store = self.auth_store(settings)
        store.seed_isolated_dev()
        client = TestClient(create_app(settings, lambda _s: {"state": "ok"}, lambda _s: {"state": "ok"}, store, _TokenHttp()))
        logged = client.post("/login/feishu/host", json={"code": "isolated-dev:alice"})
        self.assertEqual(logged.status_code, 200)
        cookie = logged.cookies.get("ppap_session")
        # A session of an enterprise that is not admitted ends when it is used: the person is sent to sign in, which refuses them.
        hidden = client.get("/enter-current", cookies={"ppap_session": cookie}, follow_redirects=False)
        self.assertEqual(hidden.status_code, 302)
        self.assertTrue(hidden.headers["location"].startswith("http://127.0.0.1:8080/login/feishu?"))
        self.assertFalse(hidden.cookies.get("ppap_edition"))
        hidden_deep_link = client.get(
            "/enter-current", params={"return_to": "http://127.0.0.1:4173/audit?task=private-task&report=private-report"}, cookies={"ppap_session": cookie}, follow_redirects=False
        )
        self.assertEqual(hidden_deep_link.status_code, 302)
        self.assertFalse(hidden_deep_link.cookies.get("ppap_edition"))
        hidden_legacy = client.get("/enter-legacy", cookies={"ppap_session": cookie}, follow_redirects=False)
        self.assertEqual(hidden_legacy.status_code, 302)
        self.assertFalse(hidden_legacy.cookies.get("ppap_edition"))
        self.assertIsNone(store.load_session(cookie, "web"))

    def test_allowlist_accepts_listed_tenant(self):
        with _clean_env(
            FEISHU_APP_ID="cli_test",
            FEISHU_APP_SECRET="secret",
            FEISHU_VERIFICATION_TOKEN="verify-test",
            PPAP_CURRENT_TENANT_ALLOWLIST="tk-live,2caeb428f08e175d",
            PPAP_BUILD_SHA="a" * 40,
        ):
            settings = Settings()
        client = self._oauth_client(_TokenHttp(), settings)
        host = client.post("/login/feishu/host", json={"code": "host-code"})
        self.assertEqual(host.status_code, 200)
        self.assertEqual(host.json()["identity"]["tenant_key"], "tk-live")
        self.assertTrue(host.cookies.get("ppap_session"))

    def test_docs_addon_signs_in_with_a_bearer_session_that_is_never_a_cookie(self):
        with _clean_env(
            FEISHU_APP_ID="cli_test",
            FEISHU_APP_SECRET="secret",
            FEISHU_VERIFICATION_TOKEN="verify-test",
            PPAP_CURRENT_TENANT_ALLOWLIST="tk-live",
            PPAP_BUILD_SHA="a" * 40,
        ):
            settings = Settings()
        client = self._oauth_client(_TokenHttp(), settings)
        self.assertEqual(client.post("/login/feishu/addon", json={}).status_code, 400)
        signed = client.post("/login/feishu/addon", json={"code": "host-code"})
        self.assertEqual(signed.status_code, 200, signed.text)
        self.assertEqual(signed.json()["identity"]["tenant_key"], "tk-live")
        self.assertFalse(signed.cookies.get("ppap_session"))
        self.assertNotIn("set-cookie", signed.headers)
        token = signed.json()["session_token"]
        bearer = {"Authorization": "Bearer " + token}
        self.assertEqual(client.get("/me").status_code, 401)
        me = client.get("/me", headers=bearer)
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["identity"], signed.json()["identity"])
        self.assertNotIn("session_token", me.json())
        # The add-on token is not a cookie, and a web cookie is not an add-on token.
        self.assertEqual(client.get("/me", cookies={"ppap_session": token}).status_code, 401)
        web = client.post("/login/feishu/host", json={"code": "host-code"}).cookies.get("ppap_session")
        client.cookies.clear()
        self.assertEqual(client.get("/me", headers={"Authorization": "Bearer docs_" + web}).status_code, 401)
        self.assertEqual(client.get("/me", headers={"Authorization": "Bearer docs_forged"}).status_code, 401)
        # A stale add-on token does not fall back to a valid cookie.
        self.assertEqual(client.get("/me", headers={"Authorization": "Bearer docs_forged"}, cookies={"ppap_session": web}).status_code, 401)
        self.assertEqual(client.get("/me", cookies={"ppap_session": web}).status_code, 200)


class _Resp:
    def __init__(self, payload, status=200):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


class _TokenHttp:
    def __init__(self, expires_in=7200, refresh_expires_in=2592000, fail_refresh=False):
        self.expires_in = expires_in
        self.refresh_expires_in = refresh_expires_in
        self.fail_refresh = fail_refresh
        self.grants: list[str] = []

    def post(self, url, **kwargs):
        body = kwargs.get("json") or {}
        grant = str(body.get("grant_type") or "")
        self.grants.append(grant)
        if grant == "refresh_token":
            if self.fail_refresh:
                return _Resp({"code": 99991663, "msg": "invalid refresh token"})
            return _Resp(
                {
                    "code": 0,
                    "access_token": "u-new",
                    "refresh_token": "ur-new",
                    "expires_in": 7200,
                    "refresh_token_expires_in": self.refresh_expires_in,
                }
            )
        return _Resp(
            {
                "code": 0,
                "access_token": "u-ada",
                "refresh_token": "ur-ada",
                "expires_in": self.expires_in,
                "refresh_token_expires_in": self.refresh_expires_in,
            }
        )

    def get(self, url, **kwargs):
        return _Resp(
            {
                "data": {
                    "tenant_key": "tk-live",
                    "open_id": "ou_ada",
                    "name": "Ada",
                    "email": "hidden@example.com",
                }
            }
        )
