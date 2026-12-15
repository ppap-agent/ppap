"""Enterprises' own models in the back office (`/ops`, #421): list them, set, change or remove one, and their changes.

Reads are for platform operators on their own web sign-in. A write is a signing moment as for the configuration: the
person's web session, signed in within the last 30 minutes; a new key is confirmed once more and never read back. A
write names the setting it was made on and is refused when another came first, and while the enterprise has accepted
work that froze its current model. Saving calls no model: whether the saved setting works is its own action, the
check, which calls each use once and keeps nothing.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from product import model_check
from product.logs import emit
from product.settings import Settings
from product.store.model_credentials import ModelCredentialError, TenantModelStore
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from api import web_contract as wc
from api.ops import TENANT_KEY, TenantNames, operator_refusal
from api.signing import RECENT_SIGN_IN, signing

STATUS = {
    "tenant_model_conflict": 409,
    "tenant_work_unfinished": 409,
    "tenant_model_unchanged": 409,
    "secret_confirmation_required": 409,
    "tenant_not_found": 404,
    "tenant_model_missing": 404,
    "model_credential_encryption_unavailable": 503,
}


class TenantModelChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The setting this change was made on; null when the enterprise has none.
    base_revision: str | None = None
    base_url: str = Field(min_length=1, max_length=2048)
    text_model: str = Field(min_length=1, max_length=128)
    # Left out: the text model.
    vision_model: str | None = Field(default=None, max_length=128)
    coding_model: str | None = Field(default=None, max_length=128)
    efforts: dict[Literal["text", "vision", "coding"], str] = Field(default_factory=dict)
    # Written, never read back. Left out: the current key stays, for the same endpoint only.
    api_key: SecretStr | None = Field(default=None, max_length=4096)
    confirm_key: bool = False


class TenantModelRemoval(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_revision: str = Field(min_length=1, max_length=64)


def _refuse(code: str, status: int | None = None, **detail: Any) -> JSONResponse:
    return JSONResponse({"error": code, **detail}, status_code=status or STATUS.get(code, 422))


def _refusal(error: ModelCredentialError) -> JSONResponse:
    return _refuse(error.code, **error.detail)


class OpsModels:
    def __init__(self, store: Any, names: TenantNames):
        self.models, self.names = TenantModelStore(store), names

    def view(self) -> dict:
        found = self.models.overview()
        keys = sorted({*found["tenants"], *(row["tenant_key"] for row in found["models"]), *(row["tenant_key"] for row in found["changes"])})
        names = self.names(keys) if keys else {}
        return {
            "timezone": "Asia/Shanghai",
            "tenants": [{"tenant_key": key, "name": names.get(key)} for key in found["tenants"]],
            "models": [{**row, "name": names.get(row["tenant_key"])} for row in found["models"]],
            "changes": [{**row, "name": names.get(row["tenant_key"])} for row in found["changes"]],
            "hints": self.names.hints(names) if names else {},
        }

    def _tenant(self, tenant_key: str) -> str | None:
        return self.models.tenant_id(tenant_key) if TENANT_KEY.match(tenant_key) else None

    @staticmethod
    def _author(session) -> tuple[str, str, str]:
        principal = session.principal
        return ((principal.display_name or "运营人员")[:200], principal.tenant_key, principal.subject)

    def save(self, session, tenant_key: str, body: TenantModelChange) -> JSONResponse:
        tenant_id = self._tenant(tenant_key)
        if tenant_id is None:
            return _refuse("tenant_not_found")
        try:
            current = self.models.check(tenant_id, body.base_revision)
            candidate = self.models.candidate(
                tenant_id,
                body.api_key,
                base_url=body.base_url,
                text_model=body.text_model,
                vision_model=body.vision_model,
                coding_model=body.coding_model,
                efforts=body.efforts,
            )
        except ModelCredentialError as error:
            return _refusal(error)
        if current == candidate.snapshot():
            return _refuse("tenant_model_unchanged")
        if body.api_key is not None and body.api_key.get_secret_value().strip() and not body.confirm_key:
            return _refuse("secret_confirmation_required")
        try:
            stored = self.models.save(tenant_id, candidate, base_revision=body.base_revision, author=self._author(session))
        except ModelCredentialError as error:
            return _refusal(error)
        emit("tenant_model_saved", action="changed" if current else "created")
        return JSONResponse({"model": {**stored, "tenant_key": tenant_key, "name": self.names([tenant_key]).get(tenant_key)}})

    def check_model(self, tenant_key: str) -> JSONResponse:
        """The enterprise's saved own model, each use called once; nothing is written or kept."""
        started = datetime.now(timezone.utc)
        tenant_id = self._tenant(tenant_key)
        if tenant_id is None:
            return _refuse("tenant_not_found")
        saved = self.models.saved(tenant_id)
        if saved is None:
            return _refuse("tenant_model_missing")
        setting, accesses = saved
        items = model_check.check(accesses)
        emit("model_checked", source="tenant", failed=[item["use"] for item in items if not item["ok"]])
        return JSONResponse({"revision": setting["revision"], "updated_at": setting["updated_at"], "checked_at": started.isoformat(), "items": items})

    def delete(self, session, tenant_key: str, body: TenantModelRemoval) -> JSONResponse:
        tenant_id = self._tenant(tenant_key)
        if tenant_id is None:
            return _refuse("tenant_not_found")
        try:
            self.models.delete(tenant_id, base_revision=body.base_revision, author=self._author(session))
        except ModelCredentialError as error:
            return _refusal(error)
        emit("tenant_model_saved", action="deleted")
        return JSONResponse({"model": None})


def register_ops_model_routes(app: FastAPI, store: Any, settings: Settings, session_of, names: TenantNames) -> None:
    ops = OpsModels(store, names)

    async def operator(request: Request):
        refused = await asyncio.to_thread(operator_refusal, request, session_of, settings)
        return refused, (None if refused else session_of(request))

    async def changer(request: Request):
        refused, session = await operator(request)
        if refused is None and (session.signed_in_at is None or datetime.now(timezone.utc) - session.signed_in_at > RECENT_SIGN_IN):
            refused = _refuse("reauthentication_required", 401)
        return refused, session

    @app.get("/ops/tenant-models", response_model=wc.OpsTenantModels)
    async def ops_tenant_models(request: Request) -> JSONResponse:
        refused, _ = await operator(request)
        return refused or JSONResponse(await asyncio.to_thread(ops.view))

    @app.put("/ops/tenant-models/{tenant_key}", response_model=wc.OpsTenantModelSaved, dependencies=[Depends(signing)])
    async def ops_tenant_model_save(request: Request, tenant_key: str, body: TenantModelChange) -> JSONResponse:
        refused, session = await changer(request)
        return refused or await asyncio.to_thread(ops.save, session, tenant_key, body)

    # Not a signing moment: it reads the saved setting and calls its models, changing nothing.
    @app.post("/ops/tenant-models/{tenant_key}/check", response_model=wc.OpsModelCheck)
    async def ops_tenant_model_check(request: Request, tenant_key: str) -> JSONResponse:
        refused, _ = await operator(request)
        return refused or await asyncio.to_thread(ops.check_model, tenant_key)

    @app.delete("/ops/tenant-models/{tenant_key}", response_model=wc.OpsTenantModelSaved, dependencies=[Depends(signing)])
    async def ops_tenant_model_delete(request: Request, tenant_key: str, body: TenantModelRemoval) -> JSONResponse:
        refused, session = await changer(request)
        return refused or await asyncio.to_thread(ops.delete, session, tenant_key, body)
