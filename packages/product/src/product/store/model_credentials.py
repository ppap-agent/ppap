"""An enterprise's own model (tenant BYOK). Without one, the enterprise uses the platform models.

Operators set, change and remove it in the back office (`/ops`, #421); no customer API or page reads or writes it. The
key is encrypted together with its tenant, destination and models, so editing a row or copying it to another tenant
cannot redirect a stored key. Each use may carry a reasoning effort. A change waits for nothing: it is refused while
the enterprise has accepted work that froze the current model, and every change is recorded without the key.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

from cryptography.fernet import Fernet, InvalidToken
from documents.model_access import MODEL_PROVIDER, PURPOSES, ModelAccess, ModelPurpose, ModelUnavailable, platform_model_access
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from product import runtime_config as rc
from product.model_endpoint import ModelEndpointError, approved_base_url, valid_model

# Direct calls send these as the model service names them; '' sends none and the model decides.
EFFORTS: frozenset[str] = rc.EFFORTS | {""}
# Deep always runs at one of these; with none set it runs at the default.
DEEP_EFFORTS = frozenset({"", "low", "medium", "high", "xhigh"})
DEEP_DEFAULT_EFFORT = "medium"
_COLUMNS = "base_url,text_model,vision_model,coding_model,revision,key_ciphertext,updated_at,text_effort,vision_effort,coding_effort,key_fingerprint,updated_by"


class ModelCredentialError(ValueError):
    def __init__(self, code: str, **detail: Any) -> None:
        self.code, self.detail = code, detail
        super().__init__(code)


def _cipher(settings) -> Fernet:
    try:
        raw = settings.model_credential_encryption_key.get_secret_value()
        return Fernet(raw.encode("ascii"))
    except (AttributeError, ValueError, UnicodeError):
        raise ModelCredentialError("model_credential_encryption_unavailable") from None


def _tenant(tenant_id: str) -> str:
    try:
        return str(UUID(tenant_id))
    except (ValueError, AttributeError, TypeError):
        raise ModelUnavailable() from None


def _endpoint(settings, base_url: str) -> str:
    try:
        return approved_base_url(settings, base_url)
    except ModelEndpointError as exc:
        raise ModelCredentialError(exc.code, fields=["base_url"]) from None


def _models(text_model: str, vision_model: str | None, coding_model: str | None) -> dict[ModelPurpose, str]:
    given = {"text": text_model, "vision": vision_model or text_model, "coding": coding_model or text_model}
    bad = []
    for purpose, model in given.items():
        try:
            valid_model(model)
        except ModelEndpointError:
            bad.append(f"{purpose}_model")
    if bad:
        raise ModelCredentialError("invalid_model_model", fields=bad)
    return {purpose: valid_model(model) for purpose, model in given.items()}  # type: ignore[misc]


def _efforts(efforts: Mapping[ModelPurpose, str] | Mapping[str, str] | None) -> dict[ModelPurpose, str]:
    chosen = {purpose: str((efforts or {}).get(purpose) or "").strip() for purpose in PURPOSES}
    bad = [f"{purpose}_effort" for purpose, effort in chosen.items() if effort not in (DEEP_EFFORTS if purpose == "coding" else EFFORTS)]
    if bad:
        raise ModelCredentialError("invalid_reasoning_effort", fields=bad)
    return chosen  # type: ignore[return-value]


def key_fingerprint(key: str) -> str:
    return rc.fingerprint(key)


def encrypt_credential(settings, tenant_id: str, api_key: SecretStr, *, base_url: str, models: dict[ModelPurpose, str], revision: str) -> str:
    key = api_key.get_secret_value().strip()
    if not 1 <= len(key) <= 4096 or any(ord(char) < 33 or ord(char) > 126 for char in key):
        raise ModelCredentialError("invalid_model_credential", fields=["api_key"])
    body = json.dumps({"tenant_id": _tenant(tenant_id), "provider": MODEL_PROVIDER, "api_key": key, "base_url": _endpoint(settings, base_url), "models": dict(models), "revision": revision})
    return _cipher(settings).encrypt(body.encode()).decode("ascii")


def decrypt_credential(
    settings, tenant_id: str, ciphertext: str, *, base_url: str, models: Mapping[ModelPurpose, str], revision: str, efforts: Mapping[ModelPurpose, str] | None = None
) -> dict[ModelPurpose, ModelAccess]:
    """The stored key for each use, only if the encrypted binding matches the row."""
    try:
        body = json.loads(_cipher(settings).decrypt(ciphertext.encode("ascii")))
        if body["tenant_id"] != _tenant(tenant_id) or body["base_url"] != base_url or body["models"] != dict(models) or body["revision"] != revision:
            raise ValueError()
        key = body["api_key"]
        if not isinstance(key, str) or not key:
            raise ValueError()
        endpoint = _endpoint(settings, body["base_url"])
        return {
            purpose: ModelAccess(api_key=SecretStr(key), model=models[purpose], base_url=endpoint, source="tenant", revision=revision, reasoning_effort=(efforts or {}).get(purpose, ""))
            for purpose in PURPOSES
        }
    except (InvalidToken, ValueError, KeyError, TypeError, UnicodeError, ModelCredentialError):
        raise ModelUnavailable("tenant_model_unavailable") from None


@dataclass(frozen=True)
class ModelSelection:
    """The models one tenant uses right now, and the identity an operation freezes."""

    identity: dict[str, str]
    accesses: dict[ModelPurpose, ModelAccess | ModelUnavailable]

    def access(self, purpose: ModelPurpose) -> ModelAccess:
        value = self.accesses[purpose]
        if isinstance(value, ModelUnavailable):
            raise value
        return value


def selection_identity(source: str, accesses: dict[ModelPurpose, ModelAccess | ModelUnavailable]) -> dict[str, str]:
    """One flat, non-secret identity covering every use; any change gives a new revision."""
    parts = {purpose: value.identity() if isinstance(value, ModelAccess) else {"unavailable": value.code} for purpose, value in accesses.items()}
    text = accesses["text"]
    return {
        "source": source,
        "provider": MODEL_PROVIDER,
        "model": text.model if isinstance(text, ModelAccess) else "unavailable",
        "vision_model": value.model if isinstance(value := accesses["vision"], ModelAccess) else "unavailable",
        "coding_model": value.model if isinstance(value := accesses["coding"], ModelAccess) else "unavailable",
        "revision": hashlib.sha256(json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        "deployment": hashlib.sha256((text.base_url if isinstance(text, ModelAccess) else "").encode()).hexdigest(),
    }


def platform_selection() -> ModelSelection:
    accesses: dict[ModelPurpose, ModelAccess | ModelUnavailable] = {}
    for purpose in PURPOSES:
        try:
            accesses[purpose] = platform_model_access(purpose)
        except ModelUnavailable as exc:
            accesses[purpose] = exc
    return ModelSelection(selection_identity("platform", accesses), accesses)


@dataclass(frozen=True)
class KeyCandidate:
    """A validated setting with its key encrypted, ready to store."""

    base_url: str
    models: dict[ModelPurpose, str]
    efforts: dict[ModelPurpose, str]
    revision: str
    fingerprint: str
    ciphertext: str = field(repr=False)

    def snapshot(self) -> dict:
        return {"base_url": self.base_url, "models": dict(self.models), "efforts": dict(self.efforts), "fingerprint": self.fingerprint}


def _snapshot(row) -> dict | None:
    if row is None:
        return None
    return {"base_url": row[0], "models": {"text": row[1], "vision": row[2], "coding": row[3]}, "efforts": {"text": row[7], "vision": row[8], "coding": row[9]}, "fingerprint": row[10]}


def _public(row) -> dict:
    return {**_snapshot(row), "revision": str(row[4]), "updated_by": row[11], "updated_at": row[6].isoformat()}  # type: ignore[dict-item]


class TenantModelStore:
    def __init__(self, product):
        self.product = product

    def _row(self, conn, tenant_id: str, *, lock: bool = False):
        return conn.execute(f"SELECT {_COLUMNS} FROM product.tenant_model_credentials WHERE tenant_id=%s" + (" FOR UPDATE" if lock else ""), (_tenant(tenant_id),)).fetchone()

    def selection(self, tenant_id: str, *, conn=None) -> ModelSelection:
        """Tenant key when the tenant has one, otherwise the platform models."""
        with nullcontext(conn) if conn is not None else self.product._conn() as connection:
            row = self._row(connection, tenant_id)
        if row is None:
            return platform_selection()
        accesses = self._accesses(tenant_id, row)
        # Deep runs at the enterprise's effort: it is part of what accepted rounds froze (Settings.deep_execution_policy).
        return ModelSelection(selection_identity("tenant", accesses) | {"coding_effort": row[9] or DEEP_DEFAULT_EFFORT}, accesses)

    def saved(self, tenant_id: str) -> tuple[dict, dict[ModelPurpose, ModelAccess | ModelUnavailable]] | None:
        """The enterprise's saved own model as the back office shows it, with the accesses its check calls; None without one."""
        with self.product._conn() as conn:
            row = self._row(conn, tenant_id)
        if row is None:
            return None
        return _public(row), self._accesses(tenant_id, row)

    def _accesses(self, tenant_id: str, row) -> dict[ModelPurpose, ModelAccess | ModelUnavailable]:
        models: dict[ModelPurpose, str] = {"text": row[1], "vision": row[2], "coding": row[3]}
        efforts: dict[ModelPurpose, str] = {"text": row[7], "vision": row[8], "coding": row[9]}
        try:
            return dict(decrypt_credential(self.product.settings, tenant_id, row[5], base_url=row[0], models=models, revision=str(row[4]), efforts=efforts))
        except ModelUnavailable as exc:
            # A broken tenant key is reported, never silently replaced by the platform model.
            return dict.fromkeys(PURPOSES, exc)

    # --- the back office ---------------------------------------------------------------------------------------------

    def tenant_id(self, tenant_key: str) -> str | None:
        with self.product._conn() as conn:
            row = conn.execute("SELECT id::text FROM product.tenants WHERE provider = 'feishu' AND external_key = %s", (tenant_key,)).fetchone()
        return row[0] if row else None

    def overview(self, *, changes: int = 200) -> dict:
        """Every enterprise this version knows, the own models set, and the latest changes: what operators may see, never a key."""
        with self.product._conn() as conn:
            tenants = [row[0] for row in conn.execute("SELECT external_key FROM product.tenants WHERE provider = 'feishu' ORDER BY external_key").fetchall()]
            rows = conn.execute(
                f"SELECT t.external_key, {', '.join('c.' + name for name in _COLUMNS.split(','))} FROM product.tenant_model_credentials c "
                "JOIN product.tenants t ON t.id = c.tenant_id ORDER BY t.external_key"
            ).fetchall()
            history = conn.execute(
                """SELECT c.id, t.external_key, c.action, c.before, c.after, c.author_name, c.created_at FROM product.tenant_model_changes c
                   JOIN product.tenants t ON t.id = c.tenant_id ORDER BY c.created_at DESC, c.id DESC LIMIT %s""",
                (changes,),
            ).fetchall()
        return {
            "tenants": tenants,
            "models": [{"tenant_key": row[0], **_public(row[1:])} for row in rows],
            "changes": [{"id": row[0], "tenant_key": row[1], "action": row[2], "before": row[3], "after": row[4], "author": row[5], "created_at": row[6].isoformat()} for row in history],
        }

    def check(self, tenant_id: str, base_revision: str | None) -> dict | None:
        """The current setting, if the change may go ahead: made on what is current, with no accepted work waiting on it."""
        with self.product._conn() as conn:
            row = self._row(conn, tenant_id)
            self._gate(conn, tenant_id, row, base_revision)
        return _snapshot(row)

    @staticmethod
    def _gate(conn, tenant_id: str, row, base_revision: str | None) -> None:
        current = str(row[4]) if row else None
        if current != base_revision:
            raise ModelCredentialError("tenant_model_conflict", revision=current)
        unfinished = rc.unfinished_work(conn, _tenant(tenant_id))
        if unfinished:
            raise ModelCredentialError("tenant_work_unfinished", unfinished=unfinished)

    def candidate(
        self,
        tenant_id: str,
        api_key: SecretStr | None,
        *,
        base_url: str,
        text_model: str,
        vision_model: str | None = None,
        coding_model: str | None = None,
        efforts: Mapping[ModelPurpose, str] | Mapping[str, str] | None = None,
    ) -> KeyCandidate:
        """The setting as entered. Without a new key the current one stays, but only for the same endpoint."""
        tenant_id, endpoint, models, chosen = _tenant(tenant_id), _endpoint(self.product.settings, base_url), _models(text_model, vision_model, coding_model), _efforts(efforts)
        if api_key is None or not api_key.get_secret_value().strip():
            with self.product._conn() as conn:
                row = self._row(conn, tenant_id)
            if row is None or row[0] != endpoint:
                raise ModelCredentialError("tenant_model_key_required", fields=["api_key"])
            _cipher(self.product.settings)
            try:
                current = decrypt_credential(self.product.settings, tenant_id, row[5], base_url=row[0], models={"text": row[1], "vision": row[2], "coding": row[3]}, revision=str(row[4]))
            except ModelUnavailable:
                # The stored key no longer reads (another master key, an edited row): it is entered again.
                raise ModelCredentialError("tenant_model_key_required", fields=["api_key"]) from None
            api_key = current["text"].api_key
        revision = str(uuid4())
        ciphertext = encrypt_credential(self.product.settings, tenant_id, api_key, base_url=endpoint, models=models, revision=revision)
        return KeyCandidate(endpoint, models, chosen, revision, key_fingerprint(api_key.get_secret_value().strip()), ciphertext)

    def save(self, tenant_id: str, candidate: KeyCandidate, *, base_revision: str | None, author: tuple[str, str, str]) -> dict:
        """Store the setting and its change record in one transaction that holds new acceptances back."""
        with self.product._conn() as conn, conn.transaction():
            # Acceptances in flight have committed once this returns, and count as the enterprise's unfinished work.
            rc.lock_intake(conn)
            row = self._row(conn, tenant_id, lock=True)
            self._gate(conn, tenant_id, row, base_revision)
            before = _snapshot(row)
            if before == candidate.snapshot():
                raise ModelCredentialError("tenant_model_unchanged")
            stored = conn.execute(
                f"""INSERT INTO product.tenant_model_credentials
                       (tenant_id,key_ciphertext,provider,base_url,text_model,vision_model,coding_model,revision,updated_by,text_effort,vision_effort,coding_effort,key_fingerprint)
                   SELECT id,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s FROM product.tenants WHERE id=%s
                   ON CONFLICT (tenant_id) DO UPDATE SET
                     key_ciphertext=EXCLUDED.key_ciphertext,provider=EXCLUDED.provider,base_url=EXCLUDED.base_url,
                     text_model=EXCLUDED.text_model,vision_model=EXCLUDED.vision_model,coding_model=EXCLUDED.coding_model,
                     revision=EXCLUDED.revision,updated_by=EXCLUDED.updated_by,updated_at=clock_timestamp(),
                     text_effort=EXCLUDED.text_effort,vision_effort=EXCLUDED.vision_effort,coding_effort=EXCLUDED.coding_effort,
                     key_fingerprint=EXCLUDED.key_fingerprint
                   RETURNING {_COLUMNS}""",
                (
                    candidate.ciphertext,
                    MODEL_PROVIDER,
                    candidate.base_url,
                    candidate.models["text"],
                    candidate.models["vision"],
                    candidate.models["coding"],
                    candidate.revision,
                    author[0],
                    candidate.efforts["text"],
                    candidate.efforts["vision"],
                    candidate.efforts["coding"],
                    candidate.fingerprint,
                    _tenant(tenant_id),
                ),
            ).fetchone()
            if not stored:
                raise ModelCredentialError("tenant_not_found")
            self._record(conn, tenant_id, "changed" if before else "created", before, candidate.snapshot(), author)
        return _public(stored)

    def delete(self, tenant_id: str, *, base_revision: str, author: tuple[str, str, str]) -> None:
        with self.product._conn() as conn, conn.transaction():
            rc.lock_intake(conn)
            row = self._row(conn, tenant_id, lock=True)
            self._gate(conn, tenant_id, row, base_revision)
            conn.execute("DELETE FROM product.tenant_model_credentials WHERE tenant_id=%s", (_tenant(tenant_id),))
            self._record(conn, tenant_id, "deleted", _snapshot(row), None, author)

    @staticmethod
    def _record(conn, tenant_id: str, action: str, before: dict | None, after: dict | None, author: tuple[str, str, str]) -> None:
        conn.execute(
            """INSERT INTO product.tenant_model_changes (tenant_id, action, before, after, author_name, author_tenant_key, author_subject)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (_tenant(tenant_id), action, Jsonb(before) if before else None, Jsonb(after) if after else None, *author),
        )
