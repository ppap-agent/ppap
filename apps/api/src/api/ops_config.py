"""Live configuration in the back office (`/ops`, #390): read it, change it, revert it, keep the operator list.

Reads are for platform operators on their own web sign-in, as for usage. A change is a signing moment: only the person's
web session, signed in within the last 30 minutes, makes it; a changed secret also needs the person's explicit
confirmation. A change names the revision it was made on and is refused when another revision came first. Secrets go in
and are never read back: responses and logs carry whether one is set and its fingerprint only.

Changing a model, its endpoint or reasoning effort changes the execution environment accepted rounds froze, so it goes
through the switch gate (deploy/tke/README.md): intake paused, no accepted work left, every instance on the current
revision; intake resumes only once every instance runs the switched revision.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from product import runtime_config as rc
from product.db import connect
from product.logs import emit
from product.model_endpoint import ModelEndpointError, normalize_base_url, valid_model
from product.settings import Settings
from pydantic import BaseModel, ConfigDict, Field

from api import web_contract as wc
from api.ops import TenantNames, operator_refusal
from api.signing import RECENT_SIGN_IN, signing


class ConfigChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_revision: int = Field(gt=0)
    # Non-secret names to their new value; null unsets one.
    values: dict[str, str | None] = Field(default_factory=dict, max_length=64)
    # Secret names to their new value; null unsets one. Written, never read back.
    secrets: dict[str, str | None] = Field(default_factory=dict, max_length=16)
    # The secrets the person confirmed replacing; it must name exactly the secrets this change touches.
    confirm_secrets: list[str] = Field(default_factory=list, max_length=16)


class ConfigRevert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_revision: int = Field(gt=0)
    target_revision: int = Field(gt=0)
    confirm_secrets: list[str] = Field(default_factory=list, max_length=16)


def _refuse(code: str, status: int, **detail: Any) -> JSONResponse:
    return JSONResponse({"error": code, **detail}, status_code=status)


def _identity_set(value: str) -> frozenset[tuple[str, str]]:
    return Settings._identities(value, rc.OPERATORS)


class OpsConfig:
    def __init__(self, store: Any, settings: Settings, names: TenantNames):
        self.store, self.settings, self.names = store, settings, names

    def conn(self):
        return connect(self.settings, "api")

    # --- reads -------------------------------------------------------------------------------------------------------

    def view(self, session) -> dict:
        with self.conn() as conn:
            found = rc.current(conn)
            instances = rc.loads(conn)
            unfinished = rc.unfinished_work(conn)
        items = []
        for item in rc.ITEMS:
            if item.secret:
                sealed = (found.secrets if found else {}).get(item.name)
                items.append(self._item(item, set=sealed is not None, value=None, fingerprint=sealed["fingerprint"] if sealed else None))
            else:
                value = (found.values if found else {}).get(item.name)
                items.append(self._item(item, set=value is not None, value=value, fingerprint=None))
        signed_in = session.signed_in_at
        return {
            "revision": found.public() if found else None,
            "items": items,
            "bootstrap": [{"name": name, "location": location} for name, location in rc.BOOTSTRAP],
            "instances": instances,
            "intake": {"paused": found is not None and found.values.get(rc.INTAKE_PAUSED) == "true", "unfinished": unfinished},
            "may_change_until": (signed_in + RECENT_SIGN_IN).isoformat() if signed_in else None,
        }

    @staticmethod
    def _item(item: rc.Item, **state: Any) -> dict:
        return {"name": item.name, "label": item.label, "group": item.group, "kind": item.kind, "secret": item.secret, "execution": item.execution, **state}

    def history(self) -> dict:
        with self.conn() as conn:
            revisions = rc.history(conn)
        identities = set()
        for found in revisions:
            for change in found.changes:
                if change["name"] == rc.OPERATORS:
                    identities |= {*rc.operator_identities(change["before"] or ""), *rc.operator_identities(change["after"] or "")}
        people = {person["identity"]: person["name"] + (f"（{person['enterprise']}）" if person["enterprise"] else "") for person in self._people(sorted(identities))}
        return {"revisions": [found.public() for found in revisions], "people": people}

    def _people(self, identities: list[str], fallback: frozenset[tuple[str, str]] = frozenset()) -> list[dict]:
        """Each identity with the name it last signed in with and its enterprise's name."""
        pairs = [tuple(identity.split(":", 1)) for identity in identities]
        known: dict[tuple[str, str], str] = {}
        if pairs:
            with self.conn() as conn:
                rows = conn.execute(
                    """SELECT DISTINCT ON (tenant_key, subject) tenant_key, subject, display_name FROM product.identities
                       WHERE provider = 'feishu' AND app_id = %s AND (tenant_key, subject) IN (SELECT * FROM unnest(%s::text[], %s::text[]))
                       ORDER BY tenant_key, subject, created_at DESC""",
                    (self.settings.feishu_app_id, [pair[0] for pair in pairs], [pair[1] for pair in pairs]),
                ).fetchall()
            known = {(row[0], row[1]): row[2] for row in rows}
        enterprises = self.names(sorted({pair[0] for pair in pairs})) if pairs else {}
        return [
            {"identity": f"{key}:{subject}", "name": known.get((key, subject)) or "未登录过 PPAP 的人员", "enterprise": enterprises.get(key), "fallback": (key, subject) in fallback}
            for key, subject in pairs
        ]

    def operators(self) -> dict:
        with self.conn() as conn:
            found = rc.current(conn)
        fallback = self.settings.fallback_operator_identities()
        managed = rc.operator_identities((found.values if found else {}).get(rc.OPERATORS, ""))
        everyone = [f"{key}:{subject}" for key, subject in sorted(fallback)] + [identity for identity in managed if tuple(identity.split(":", 1)) not in fallback]
        return {"revision": found.id if found else None, "operators": self._people(everyone, fallback)}

    def candidates(self, query: str) -> dict:
        """People who have signed in to PPAP with Feishu whose name matches, operators left out."""
        current = {f"{key}:{subject}" for key, subject in self.settings.platform_operator_identities()}
        with self.conn() as conn:
            rows = conn.execute(
                """SELECT DISTINCT ON (tenant_key, subject) tenant_key, subject FROM product.identities
                   WHERE provider = 'feishu' AND app_id = %s AND display_name ILIKE %s
                   ORDER BY tenant_key, subject, created_at DESC LIMIT 40""",
                (self.settings.feishu_app_id, "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"),
            ).fetchall()
        found = [f"{row[0]}:{row[1]}" for row in rows if f"{row[0]}:{row[1]}" not in current][:20]
        return {"people": self._people(found)}

    # --- writes ------------------------------------------------------------------------------------------------------

    def change(self, session, body: ConfigChange) -> JSONResponse:
        unknown = [name for name in body.values if name not in rc.BY_NAME or rc.BY_NAME[name].secret] + [name for name in body.secrets if name not in rc.BY_NAME or not rc.BY_NAME[name].secret]
        if unknown:
            return _refuse("config_name_unknown", 400, names=sorted(unknown))
        with self.conn() as conn:
            before = rc.current(conn)
        if before is None:
            return _refuse("config_revision_missing", 409)
        if body.base_revision != before.id:
            return _refuse("config_revision_conflict", 409, revision=before.id)
        key = rc.encryption_key(os.environ)
        values = dict(before.values)
        for name, value in body.values.items():
            if value is None:
                values.pop(name, None)
            else:
                values[name] = value
        secrets = dict(before.secrets)
        plain: dict[str, str] = {}
        for name, value in body.secrets.items():
            if value:
                secrets[name], plain[name] = rc.seal(key, name, value), value
            else:
                secrets.pop(name, None)
        return self._store(session, before, values, secrets, plain, body.confirm_secrets, reverted_to=None)

    def revert(self, session, body: ConfigRevert) -> JSONResponse:
        with self.conn() as conn:
            before, target = rc.current(conn), rc.revision(conn, body.target_revision)
        if before is None or target is None:
            return _refuse("not_found", 404)
        if body.base_revision != before.id:
            return _refuse("config_revision_conflict", 409, revision=before.id)
        return self._store(session, before, dict(target.values), dict(target.secrets), {}, body.confirm_secrets, reverted_to=target.id)

    def _store(self, session, before: rc.Revision, values: dict, secrets: dict, plain: dict[str, str], confirmed: list[str], *, reverted_to: int | None) -> JSONResponse:
        changes = rc.diff(before, values, secrets)
        if not changes:
            return _refuse("config_unchanged", 409)
        touched = {change["name"] for change in changes}
        changed_secrets = sorted(change["name"] for change in changes if change["secret"])
        if sorted(set(confirmed)) != changed_secrets:
            return _refuse("secret_confirmation_required", 409, names=changed_secrets)
        key = rc.encryption_key(os.environ)
        try:
            environ = self._environ(before, values, secrets, plain, key)
        except rc.ConfigError as error:
            return _refuse(error.code, 409, **error.detail)
        problems = self._problems(before, values, touched, environ)
        if problems:
            return _refuse("config_invalid", 422, names=problems)
        switching = rc.switches_execution(before, values, touched)
        with self.conn() as conn:
            gate = self._gate(conn, before, values, switching)
        if gate is not None:
            return gate
        models = sorted({rc.BY_NAME[name].model for name in touched if rc.BY_NAME[name].model})
        if models:
            failed = self._model_check(environ)
            if failed:
                emit("config_model_check_failed", models=failed)
                return _refuse("model_check_failed", 422, models=failed)
        principal = session.principal
        try:
            with self.conn() as conn, conn.transaction():
                if switching:
                    # Acceptances that read intake open have committed and count as unfinished work; checked again.
                    rc.lock_intake(conn)
                    gate = self._gate(conn, before, values, switching)
                    if gate is not None:
                        return gate
                stored = rc.write(conn, before, values, secrets, author=(principal.display_name or "运营人员", principal.tenant_key, principal.subject), reverted_to=reverted_to)
        except rc.ConfigError as error:
            if error.code == "config_revision_conflict":
                with self.conn() as conn:
                    return _refuse(error.code, 409, revision=rc.current_id(conn))
            return _refuse(error.code, 409)
        return JSONResponse({"revision": stored.public()})

    def _environ(self, before: rc.Revision, values: dict, secrets: dict, plain: dict[str, str], key: str) -> dict[str, str]:
        """This API's environment as the new revision would make it, for validation and the model check."""
        managed = {item.name for item in rc.ITEMS}
        environ = {name: value for name, value in os.environ.items() if name not in managed}
        environ.update({name: value for name, value in values.items() if name in managed})
        for name, sealed in secrets.items():
            environ[name] = plain[name] if name in plain else rc.unseal(key, name, sealed)
        return environ

    def _problems(self, before: rc.Revision, values: dict, touched: set[str], environ: dict[str, str]) -> list[str]:
        problems = set()
        allowed = set()
        for entry in values.get("PPAP_TENANT_MODEL_ALLOWED_BASE_URLS", "").split(","):
            if entry.strip():
                try:
                    allowed.add(normalize_base_url(entry.strip()))
                except ModelEndpointError:
                    problems.add("PPAP_TENANT_MODEL_ALLOWED_BASE_URLS")
        for name in touched:
            item, value = rc.BY_NAME[name], values.get(name)
            if item.secret or value is None:
                continue
            try:
                if item.kind == "url":
                    # A model endpoint goes only where the endpoint whitelist allows, as for an enterprise's own key.
                    if normalize_base_url(value) not in allowed:
                        problems.add(name)
                elif item.kind == "effort" and value not in rc.EFFORTS and value != "":
                    problems.add(name)
                elif item.kind == "bool" and value not in {"true", "false"}:
                    problems.add(name)
                elif item.kind == "int" and (not value.isdigit()):
                    problems.add(name)
                elif item.kind == "json":
                    json.loads(value)
                elif name.endswith("_MODEL") and name.startswith("PPAP_MODEL_"):
                    valid_model(value)
            except (ModelEndpointError, ValueError):
                problems.add(name)
        if rc.OPERATORS in touched:
            problems |= self._operator_problems(before, values)
        if not problems:
            try:
                rc.settings_from(environ)
            except Exception as error:
                problems |= set(rc.invalid_names(error))
        return sorted(problems)

    def _operator_problems(self, before: rc.Revision, values: dict) -> set[str]:
        try:
            managed = _identity_set(values.get(rc.OPERATORS, ""))
        except ValueError:
            return {rc.OPERATORS}
        if not (self.settings.fallback_operator_identities() | managed):
            return {rc.OPERATORS}
        added = managed - _identity_set(before.values.get(rc.OPERATORS, ""))
        if added:
            # Someone added must have signed in to PPAP with Feishu: the list holds their identity in its app.
            people = self._people([f"{key}:{subject}" for key, subject in sorted(added)])
            if any(person["name"] == "未登录过 PPAP 的人员" for person in people):
                return {rc.OPERATORS}
        return set()

    def _gate(self, conn, before: rc.Revision, values: dict, switching: bool) -> JSONResponse | None:
        behind = sum(1 for row in rc.loads(conn) if row["reporting"] and row["revision"] != before.id)
        unfinished = rc.unfinished_work(conn)
        paused_before = before.values.get(rc.INTAKE_PAUSED) == "true"
        paused_after = values.get(rc.INTAKE_PAUSED) == "true"
        if switching:
            if not (paused_before and paused_after) or unfinished or behind:
                return _refuse("execution_switch_not_ready", 409, paused=paused_before, unfinished=unfinished, behind=behind)
        elif paused_before and not paused_after and behind:
            return _refuse("instances_not_current", 409, behind=behind)
        return None

    def _model_check(self, environ: dict[str, str]) -> list[str]:
        """The model uses the new configuration cannot serve: one text, one structured and one vision call each."""
        from documents.model_access import ModelUnavailable, platform_model_access
        from product.tenant_models import check_capabilities

        accesses: dict = {}
        failed = []
        for purpose in ("text", "vision", "coding"):
            try:
                accesses[purpose] = platform_model_access(purpose, environ)  # type: ignore[arg-type]
            except ModelUnavailable:
                failed.append(purpose)
        if failed:
            return failed
        candidate = SimpleNamespace(accesses=accesses)
        try:
            missing = check_capabilities(candidate)  # type: ignore[arg-type]
        except Exception:
            return ["text", "vision"]
        return sorted({"text" if name == "structured" else name for name in missing})


def register_ops_config_routes(app: FastAPI, store: Any, settings: Settings, session_of, names: TenantNames) -> None:
    ops = OpsConfig(store, settings, names)

    async def operator(request: Request):
        refused = await asyncio.to_thread(operator_refusal, request, session_of, settings)
        return refused, (None if refused else session_of(request))

    async def changer(request: Request):
        refused, session = await operator(request)
        if refused is None and (session.signed_in_at is None or datetime.now(timezone.utc) - session.signed_in_at > RECENT_SIGN_IN):
            refused = _refuse("reauthentication_required", 401)
        return refused, session

    @app.get("/ops/config", response_model=wc.OpsConfig)
    async def ops_config(request: Request) -> JSONResponse:
        refused, session = await operator(request)
        return refused or JSONResponse(await asyncio.to_thread(ops.view, session))

    @app.get("/ops/config/revisions", response_model=wc.OpsConfigHistory)
    async def ops_config_revisions(request: Request) -> JSONResponse:
        refused, _ = await operator(request)
        return refused or JSONResponse(await asyncio.to_thread(ops.history))

    @app.get("/ops/operators", response_model=wc.OpsOperators)
    async def ops_operators(request: Request) -> JSONResponse:
        refused, _ = await operator(request)
        return refused or JSONResponse(await asyncio.to_thread(ops.operators))

    @app.get("/ops/operators/candidates", response_model=wc.OpsCandidates)
    async def ops_operator_candidates(request: Request, q: str = Query(min_length=1, max_length=50)) -> JSONResponse:
        refused, _ = await operator(request)
        return refused or JSONResponse(await asyncio.to_thread(ops.candidates, q.strip()))

    @app.put("/ops/config", response_model=wc.OpsConfigSaved, dependencies=[Depends(signing)])
    async def ops_config_change(request: Request, body: ConfigChange) -> JSONResponse:
        refused, session = await changer(request)
        return refused or await asyncio.to_thread(ops.change, session, body)

    @app.post("/ops/config/revert", response_model=wc.OpsConfigSaved, dependencies=[Depends(signing)])
    async def ops_config_revert(request: Request, body: ConfigRevert) -> JSONResponse:
        refused, session = await changer(request)
        return refused or await asyncio.to_thread(ops.revert, session, body)
