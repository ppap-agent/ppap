"""Which model an execution uses, resolved at each call and never stored in frozen inputs.

The platform's configured models are the default. A tenant may supply its own key
(tenant BYOK); the product layer then installs a scope that resolves to it. A scope is
authoritative, including an unavailable scope: inside it the process configuration is
never consulted. Resolvers run at the actual model-call boundary, so a key rotation or
removal takes effect on the next call.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit

from pydantic import SecretStr

MODEL_PROVIDER = "responses-compatible"
MODEL_USER_AGENT = "PPAP/1.0"
# Uses of a model. Coding is the Deep agent; text and vision are direct calls.
ModelPurpose = Literal["text", "vision", "coding"]
PURPOSES: tuple[ModelPurpose, ...] = ("text", "vision", "coding")
ISOLATED_DEV_LLM_BASE_URL = "https://api.trustedtunnel.app/v1"  # pragma: allowlist secret
ISOLATED_DEV_LLM_MODEL = "gpt-6.1-terra"  # pragma: allowlist secret


class ModelUnavailable(RuntimeError):
    """No usable model for this call; no provider payload or secret in errors."""

    # Codes meaning no model is granted or configured for this call: the fact stays open, it is no fault.
    UNGRANTED = frozenset({"model_unavailable", "personal_model_unavailable", "tenant_model_unavailable", "platform_model_unconfigured"})

    def __init__(self, code: str = "model_unavailable") -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class ModelAccess:
    api_key: SecretStr = field(repr=False)
    model: str
    base_url: str
    provider: str = MODEL_PROVIDER
    # "platform" or "tenant": who owns the key this call spends.
    source: str = "platform"
    revision: str = ""
    # The reasoning effort this use sends, as configured; empty sends none and the model decides.
    reasoning_effort: str = ""

    def identity(self) -> dict[str, str]:
        """Opaque execution identity: never a credential or a private endpoint URL."""
        revision = self.revision
        if self.reasoning_effort:
            revision = hashlib.sha256(json.dumps([revision, {}, self.reasoning_effort], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return {
            "source": self.source,
            "provider": self.provider,
            "model": self.model,
            "revision": revision,
            "deployment": hashlib.sha256(self.base_url.encode()).hexdigest(),
        }


def streams_only(base_url: str) -> bool:
    """The Codex Responses endpoint answers only as a stream and rejects sampling options."""
    return base_url.rstrip("/") == ISOLATED_DEV_LLM_BASE_URL or urlsplit(base_url).path.rstrip("/").endswith("/backend-api/codex")


ModelResolver = Callable[[ModelPurpose], ModelAccess]
_ACCESS: ContextVar[ModelResolver | None] = ContextVar("model_resolver", default=None)


def platform_model_access(purpose: ModelPurpose, environ: Mapping[str, str] | None = None) -> ModelAccess:
    """The platform model for one use, read from this process's configuration (or from `environ` to check a change)."""
    source = os.environ if environ is None else environ

    def _env(name: str) -> str:
        return source.get(name, "").strip()

    isolated = (_env("PPAP_PROFILE") or "isolated-dev") == "isolated-dev"
    text_url = _env("PPAP_MODEL_TEXT_BASE_URL") or (ISOLATED_DEV_LLM_BASE_URL if isolated else "")
    text_model = _env("PPAP_MODEL_TEXT_MODEL") or (ISOLATED_DEV_LLM_MODEL if isolated else "")
    if purpose == "text":
        base_url, model, key, effort = text_url, text_model, _env("PPAP_MODEL_TEXT_API_KEY"), _env("PPAP_MODEL_TEXT_REASONING_EFFORT")
    elif purpose == "vision":
        base_url, model, key, effort = _env("PPAP_MODEL_VISION_BASE_URL"), _env("PPAP_MODEL_VISION_MODEL"), _env("PPAP_MODEL_VISION_API_KEY"), _env("PPAP_MODEL_VISION_REASONING_EFFORT")
    elif purpose == "coding":
        # Deep has its own model only when both its endpoint and model are set; with neither it uses the
        # text model. Half an override, or a Deep key without a Deep endpoint, is refused, never ignored.
        # The Deep key may be held by the Controller alone: a missing key fails at call time, as for any use.
        base_url, model, key = _env("PPAP_MODEL_CODING_BASE_URL"), _env("PPAP_MODEL_CODING_MODEL"), _env("PPAP_MODEL_CODING_API_KEY")
        if bool(base_url) != bool(model) or (key and not base_url):
            raise ModelUnavailable("deep_model_config_incomplete")
        if not base_url:
            base_url, model, key = text_url, text_model, _env("PPAP_MODEL_TEXT_API_KEY")
        effort = _env("PPAP_MODEL_CODING_REASONING_EFFORT")
    else:
        raise ModelUnavailable()
    # The identity depends only on non-secret configuration, so every process agrees on it
    # even when only some hold the key. A missing key fails at call time instead.
    if not base_url or not model:
        raise ModelUnavailable("platform_model_unconfigured")
    revision = hashlib.sha256(json.dumps({"purpose": purpose, "model": model, "base_url": base_url}, sort_keys=True).encode()).hexdigest()
    return ModelAccess(api_key=SecretStr(key), model=model, base_url=base_url, source="platform", revision=revision, reasoning_effort=effort)


def model_access_scoped() -> bool:
    return _ACCESS.get() is not None


def current_model_access(purpose: ModelPurpose = "text") -> ModelAccess:
    resolver = _ACCESS.get()
    access = resolver(purpose) if resolver is not None else platform_model_access(purpose)
    if not access.api_key.get_secret_value():
        raise ModelUnavailable("platform_model_unconfigured" if access.source == "platform" else "model_unavailable")
    return access


@contextmanager
def model_access_scope(access: ModelAccess | ModelResolver | None) -> Iterator[None]:
    """Bind this execution's model. None means no model call is allowed here."""

    def resolve(purpose: ModelPurpose) -> ModelAccess:
        if access is None:
            raise ModelUnavailable()
        return access(purpose) if callable(access) else access

    token = _ACCESS.set(resolve)
    try:
        yield
    finally:
        _ACCESS.reset(token)
