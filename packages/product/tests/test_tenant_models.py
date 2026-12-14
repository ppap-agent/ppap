"""A tenant uses its own key when it has one, otherwise the platform models; never a silent swap."""

import hashlib
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from documents.model_access import ModelUnavailable, current_model_access
from product.model_access import tenant_model_scope
from product.settings import Settings
from product.store.model_credentials import ModelCredentialError, TenantModelStore, decrypt_credential, encrypt_credential, platform_selection
from pydantic import SecretStr

ENDPOINT = "https://models.example.test/v1"
MODELS = {"text": "tenant-text", "vision": "tenant-vision", "coding": "tenant-coding"}


@pytest.fixture(autouse=True)
def platform(monkeypatch):
    monkeypatch.setenv("PPAP_MODEL_TEXT_API_KEY", "platform-text-key")
    monkeypatch.setenv("PPAP_MODEL_TEXT_BASE_URL", "https://platform.example.test/v1")
    monkeypatch.setenv("PPAP_MODEL_TEXT_MODEL", "platform-text")
    monkeypatch.setenv("PPAP_MODEL_VISION_API_KEY", "platform-vision-key")
    monkeypatch.setenv("PPAP_MODEL_VISION_BASE_URL", "https://vision.example.test/v1")
    monkeypatch.setenv("PPAP_MODEL_VISION_MODEL", "platform-vision")
    for name in ("PPAP_MODEL_CODING_API_KEY", "PPAP_MODEL_CODING_BASE_URL", "PPAP_MODEL_CODING_MODEL"):
        monkeypatch.delenv(name, raising=False)


def settings(**changes):
    values = {"model_credential_encryption_key": SecretStr(Fernet.generate_key().decode()), "tenant_model_allowed_base_urls": ENDPOINT, "git_sha": "a" * 40}
    return Settings(**(values | changes))


class Product:
    """The store surface TenantModelStore reads a setting through, with one in-memory row per tenant."""

    def __init__(self, config):
        self.settings, self.rows = config, {}

    @contextmanager
    def _conn(self):
        yield self

    def execute(self, sql, params):
        assert sql.lstrip().startswith("SELECT")
        return SimpleNamespace(fetchone=lambda: self.rows.get(params[0]))

    def put(self, store, tenant, key, efforts=None, **models):
        """A row as the back office stores it (TenantModelStore.save)."""
        candidate = store.candidate(tenant, SecretStr(key), base_url=ENDPOINT, efforts=efforts, **models)
        self.rows[tenant] = (
            candidate.base_url,
            *candidate.models.values(),
            candidate.revision,
            candidate.ciphertext,
            datetime.now(timezone.utc),
            *candidate.efforts.values(),
            candidate.fingerprint,
            "ops",
        )
        return candidate


def test_ciphertext_is_bound_to_tenant_endpoint_models_and_revision():
    config = settings()
    tenant, revision = str(uuid4()), str(uuid4())
    key = SecretStr(str(uuid4()))
    encrypted = encrypt_credential(config, tenant, key, base_url=ENDPOINT, models=MODELS, revision=revision)
    assert key.get_secret_value() not in encrypted
    accesses = decrypt_credential(config, tenant, encrypted, base_url=ENDPOINT, models=dict(MODELS), revision=revision)
    assert {purpose: access.model for purpose, access in accesses.items()} == MODELS
    assert all(access.api_key == key and access.source == "tenant" for access in accesses.values())
    assert key.get_secret_value() not in repr(accesses)
    for changed in (
        {"tenant_id": str(uuid4())},
        {"ciphertext": encrypted[:-4] + "AAAA"},
        {"models": {**MODELS, "coding": "other"}},
        {"revision": str(uuid4())},
        {"config": settings()},
    ):
        arguments = {"config": config, "tenant_id": tenant, "ciphertext": encrypted, "base_url": ENDPOINT, "models": dict(MODELS), "revision": revision} | changed
        with pytest.raises(ModelUnavailable, match="tenant_model_unavailable"):
            decrypt_credential(arguments.pop("config"), arguments.pop("tenant_id"), arguments.pop("ciphertext"), **arguments)


def test_missing_encryption_key_never_stores_plaintext():
    config = settings(model_credential_encryption_key=SecretStr(""))
    with pytest.raises(ModelCredentialError, match="model_credential_encryption_unavailable"):
        encrypt_credential(config, str(uuid4()), SecretStr("k"), base_url=ENDPOINT, models=MODELS, revision=str(uuid4()))


def test_endpoint_outside_the_operator_allowlist_is_rejected():
    store = TenantModelStore(Product(settings()))
    with pytest.raises(ModelCredentialError):
        store.candidate(str(uuid4()), SecretStr("k"), base_url="https://elsewhere.example.test/v1", text_model="m")


def test_without_a_tenant_key_the_platform_models_serve_each_use():
    store = TenantModelStore(Product(settings()))
    selection = store.selection(str(uuid4()))
    assert selection == platform_selection()
    assert set(selection.identity) == {"source", "provider", "model", "vision_model", "coding_model", "revision", "deployment"}
    assert (selection.identity["source"], selection.identity["model"], selection.identity["vision_model"], selection.identity["coding_model"]) == (
        "platform",
        "platform-text",
        "platform-vision",
        "platform-text",
    )
    assert selection.access("vision").api_key.get_secret_value() == "platform-vision-key"
    assert "platform-text-key" not in str(selection.identity)


def test_a_tenant_key_replaces_every_use_and_a_broken_one_is_never_swapped_for_the_platform():
    product = Product(settings())
    store = TenantModelStore(product)
    tenant = str(uuid4())
    candidate = product.put(store, tenant, "tenant-key", text_model="tenant-text", vision_model="tenant-vision", coding_model="tenant-coding")
    assert candidate.models == MODELS and candidate.fingerprint == hashlib.sha256(b"tenant-key").hexdigest()[:12] and "tenant-key" not in repr(candidate)
    selection = store.selection(tenant)
    assert selection.identity["source"] == "tenant" and selection.identity["coding_model"] == "tenant-coding"
    assert all(selection.access(purpose).api_key.get_secret_value() == "tenant-key" for purpose in MODELS)
    row = list(product.rows[tenant])
    row[5] = row[5][:-4] + "AAAA"
    product.rows[tenant] = tuple(row)
    broken = store.selection(tenant)
    assert broken.identity["source"] == "tenant"
    for purpose in MODELS:
        with pytest.raises(ModelUnavailable, match="tenant_model_unavailable"):
            broken.access(purpose)


def test_each_use_runs_at_the_enterprises_effort_and_deep_freezes_it():
    product = Product(settings())
    store = TenantModelStore(product)
    tenant = str(uuid4())
    product.put(store, tenant, "tenant-key", text_model="tenant-text")
    plain = store.selection(tenant)
    assert {purpose: plain.access(purpose).reasoning_effort for purpose in MODELS} == {"text": "", "vision": "", "coding": ""}
    # Deep needs an effort: none set runs at medium, whatever the platform's.
    assert plain.identity["coding_effort"] == "medium"
    assert settings(PPAP_MODEL_CODING_REASONING_EFFORT="xhigh").deep_execution_policy(plain.identity).reasoning_effort == "medium"
    product.put(store, tenant, "tenant-key", text_model="tenant-text", efforts={"text": "low", "vision": "none", "coding": "high"})
    tuned = store.selection(tenant)
    assert {purpose: tuned.access(purpose).reasoning_effort for purpose in MODELS} == {"text": "low", "vision": "none", "coding": "high"}
    assert tuned.identity["coding_effort"] == "high" and tuned.identity["revision"] != plain.identity["revision"]
    assert settings().deep_execution_policy(tuned.identity).reasoning_effort == "high"
    # The platform's identity and Deep effort are as before.
    assert "coding_effort" not in platform_selection().identity
    assert settings(PPAP_MODEL_CODING_REASONING_EFFORT="xhigh").deep_execution_policy(platform_selection().identity).reasoning_effort == "xhigh"
    for efforts in ({"text": "huge"}, {"coding": "none"}, {"coding": "minimal"}):
        with pytest.raises(ModelCredentialError, match="invalid_reasoning_effort"):
            store.candidate(tenant, SecretStr("k"), base_url=ENDPOINT, text_model="m", efforts=efforts)


def test_acceptance_freezes_and_the_gateway_binds_an_enterprises_identity():
    from agent.execution.gateway import Grants
    from audit.checker_core import ExecutionSnapshot, FrozenInput, FrozenTarget, RuleBinding, checker_digest
    from audit.standard_suites import predefined_directory_suites

    product = Product(settings())
    store = TenantModelStore(product)
    tenant = str(uuid4())
    product.put(store, tenant, "tenant-key", text_model="tenant-text", efforts={"coding": "high"})
    suite = next(item for item in predefined_directory_suites() if item.source_path == "uaes/U13")
    binding = RuleBinding(suite.suite_key, checker_digest(suite.program_files), suite.entrypoints)

    def freeze(identity):
        source = FrozenInput("target", "0" * 64, "target", "target.png")
        target = FrozenTarget("target", suite.revision_digest, suite.suite_key, suite.revision_digest, json.loads(suite.files["rules.json"]), binding)
        return ExecutionSnapshot("tenant", "initiator", (source,), (target,), "runtime", "library", identity)

    grants = Grants("inert-default", require_binding=True)
    for identity in (store.selection(tenant).identity, platform_selection().identity):
        assert freeze(identity).model_identity == identity
        with grants.bind(uuid4(), identity, lambda purpose: None):
            pass
    with pytest.raises(ValueError, match="invalid_model_identity"):
        freeze(store.selection(tenant).identity | {"api_key": "x"})
    with pytest.raises(ModelUnavailable), grants.bind(uuid4(), store.selection(tenant).identity | {"api_key": "x"}, lambda purpose: None):
        pass


def test_without_a_new_key_the_current_one_stays_for_the_same_endpoint_only():
    product = Product(settings(tenant_model_allowed_base_urls=f"{ENDPOINT},https://other.example.test/v1"))
    store = TenantModelStore(product)
    tenant = str(uuid4())
    with pytest.raises(ModelCredentialError, match="tenant_model_key_required"):
        store.candidate(tenant, None, base_url=ENDPOINT, text_model="m")
    first = product.put(store, tenant, "tenant-key", text_model="tenant-text")
    kept = store.candidate(tenant, None, base_url=ENDPOINT, text_model="tenant-text-2")
    assert kept.fingerprint == first.fingerprint and kept.accesses["text"].api_key.get_secret_value() == "tenant-key"
    with pytest.raises(ModelCredentialError, match="tenant_model_key_required"):
        store.candidate(tenant, None, base_url="https://other.example.test/v1", text_model="tenant-text")


def test_operation_scope_uses_only_the_frozen_selection():
    current = [platform_selection()]
    store = SimpleNamespace(model_selection=lambda tenant: current[0])
    frozen = dict(current[0].identity)
    with tenant_model_scope(store, tenant_id="t", expected_identity=frozen):
        assert current_model_access("text").model == "platform-text"
        current[0] = SimpleNamespace(identity={**frozen, "revision": "changed"}, access=lambda purpose: pytest.fail("must not use a changed selection"))
        with pytest.raises(ModelUnavailable, match="model_configuration_changed"):
            current_model_access("text")


def test_a_key_is_stored_only_after_text_structured_and_vision_succeed(monkeypatch):
    from documents.ai import AIError, AIResult
    from documents.model_access import ModelAccess
    from product import model_check

    accesses = {purpose: ModelAccess(api_key=SecretStr("tenant-key"), model=model, base_url=ENDPOINT, source="tenant") for purpose, model in MODELS.items()}
    seen = []

    def run(task, *, purpose="text", schema=None, **kwargs):
        selected = current_model_access(purpose)
        seen.append((purpose, selected.model, bool(schema)))
        if purpose == "vision":
            raise AIError("provider_status")
        return AIResult({"ok": True})

    monkeypatch.setattr(model_check, "run_json", run)
    assert model_check.check_capabilities(accesses) == ["vision"]
    assert seen == [("text", "tenant-text", False), ("text", "tenant-text", True), ("vision", "tenant-vision", True)]
    assert model_check.failed_uses(accesses) == ["vision"]


def test_every_process_agrees_on_the_platform_identity_whatever_keys_it_holds(monkeypatch):
    """API, Worker and the Deep Controller hold different keys but freeze one identity."""
    from documents.model_access import model_access_scope

    controller = platform_selection().identity
    for name in ("PPAP_MODEL_TEXT_API_KEY", "PPAP_MODEL_VISION_API_KEY"):
        monkeypatch.delenv(name)
    api = platform_selection()
    assert api.identity == controller
    with model_access_scope(api.access), pytest.raises(ModelUnavailable, match="platform_model_unconfigured"):
        current_model_access("text")
