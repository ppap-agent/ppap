"""Live configuration kept in the back office (#390).

The deployment keeps the bootstrap and release names; every other name the API and Worker read comes from the current
revision in `product.config_revisions`. A process started as a named service (`PPAP_SERVICE`: api, worker, deep) loads
the current revision before it builds its settings, checks for a newer one every POLL_SECONDS and reports what it has
loaded. Loading replaces those names in the process environment and refreshes the process settings in place: nothing
restarts, and running work goes on. A name the revision does not hold is unset in the process; the deployment's value
is never used for it. Secrets are stored encrypted with PPAP_MODEL_CREDENTIAL_ENCRYPTION_KEY and shown only as set or
not set and a fingerprint (the first 12 hex digits of SHA-256 of the value as UTF-8).

The names and their classes are listed in deploy/tke/README.md (配置与模型来源); ITEMS below must match it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

import psycopg
from cryptography.fernet import Fernet, InvalidToken
from psycopg.types.json import Jsonb

from product.logs import emit

POLL_SECONDS = 60
# An instance that has not reported for this long is shown as not reporting and is not counted.
STALE_SECONDS = 3 * POLL_SECONDS
IMPORTED_BY = "导入"
# The other system authors: the release that took the admission list from the deployment into the revisions, and a
# release pausing or resuming intake from the command line (`product.intake`).
MIGRATED_BY = "上线迁移"
DEPLOYED_BY = "部署"
ALLOWLIST = "PPAP_CURRENT_TENANT_ALLOWLIST"
CLAUSE_REVIEWERS = "PPAP_CLAUSE_REVIEWERS"
OVERRIDES = "FEISHU_TRIAL_QUOTA_OVERRIDES"
OPERATORS = "PPAP_OPS_OPERATORS"
INTAKE_PAUSED = "PPAP_INTAKE_PAUSED"
SERVICES = ("api", "worker", "deep")


@dataclass(frozen=True)
class Item:
    name: str
    label: str
    group: str
    kind: Literal["text", "bool", "int", "json", "url", "list", "effort", "operators", "tenants", "people"] = "text"
    secret: bool = False
    # Only the API reads it; Worker containers do not receive it.
    api_only: bool = False
    # Part of the execution environment frozen when a round is accepted: changed only behind the switch gate.
    execution: bool = False


ITEMS: tuple[Item, ...] = (
    Item(INTAKE_PAUSED, "暂停受理", "受理", "bool"),
    Item("PPAP_MODEL_TEXT_BASE_URL", "端点", "文本模型", "url", execution=True),
    Item("PPAP_MODEL_TEXT_MODEL", "模型", "文本模型", execution=True),
    Item("PPAP_MODEL_TEXT_API_KEY", "密钥", "文本模型", secret=True),
    Item("PPAP_MODEL_TEXT_REASONING_EFFORT", "推理强度", "文本模型", "effort", execution=True),
    Item("PPAP_MODEL_VISION_BASE_URL", "端点", "识图模型", "url", execution=True),
    Item("PPAP_MODEL_VISION_MODEL", "模型", "识图模型", execution=True),
    Item("PPAP_MODEL_VISION_API_KEY", "密钥", "识图模型", secret=True),
    Item("PPAP_MODEL_VISION_REASONING_EFFORT", "推理强度", "识图模型", "effort", execution=True),
    # A separate Deep provider (deploy/deep/README.md); none of the three set, Deep uses the text model.
    Item("PPAP_MODEL_CODING_BASE_URL", "端点", "深度模式模型", "url", execution=True),
    Item("PPAP_MODEL_CODING_MODEL", "模型", "深度模式模型", execution=True),
    Item("PPAP_MODEL_CODING_API_KEY", "密钥", "深度模式模型", secret=True),
    Item("PPAP_MODEL_CODING_REASONING_EFFORT", "推理强度", "深度模式模型", "effort", execution=True),
    Item("PPAP_TENANT_MODEL_ALLOWED_BASE_URLS", "模型端点白名单", "模型共用", "list"),
    Item("FEISHU_AI_ITEM_ID", "飞书用量项目", "计费与额度"),
    Item("PPAP_USAGE_CHARGE_ENABLED", "扣费", "计费与额度", "bool"),
    Item("FEISHU_FREE_TRIAL_QUOTA_POINTS", "共享免费额度（点）", "计费与额度", "int"),
    Item(OVERRIDES, "企业单独的免费额度", "计费与额度", "json"),
    Item("PPAP_LEGACY_USAGE_SEARCH_URL", "旧版用量查询地址", "计费与额度"),
    # Shown and changed per enterprise; in production no list admits nobody.
    Item(ALLOWLIST, "已开通的企业", "企业", "tenants"),
    Item("PPAP_FEISHU_NOTIFICATIONS_ENABLED", "飞书任务通知", "飞书", "bool"),
    # Stored sealed with the plugin credentials, as versions before #430 read it; the back office shows it as it is.
    Item("PPAP_MEEGO_PLUGIN_ID", "飞书项目插件 ID", "飞书", secret=True, api_only=True),
    Item("PPAP_MEEGO_PLUGIN_SECRET", "飞书项目插件密钥", "飞书", secret=True, api_only=True),
    Item("PPAP_MEEGO_PLUGINS", "其他飞书项目插件", "飞书", secret=True, api_only=True),
    Item("PPAP_MEEGO_EVENT_TOKENS", "飞书项目事件验签", "飞书", secret=True, api_only=True),
    # A list of people, stored sealed as versions before #430 read it.
    Item(CLAUSE_REVIEWERS, "条文审阅人", "人员", "people", secret=True, api_only=True),
    Item(OPERATORS, "运营人员", "人员", "operators"),
)
BY_NAME = {item.name: item for item in ITEMS}

# Kept in the deployment: the back office lists their names and where they are, never a value.
BOOTSTRAP: tuple[tuple[str, str], ...] = tuple(
    (name, "部署清单")
    for name in (
        "PPAP_PG_HOST",
        "PPAP_PG_PORT",
        "PPAP_PG_DATABASE",
        "PPAP_PG_BOOTSTRAP_USER",
        "PPAP_PG_MIGRATOR_USER",
        "PPAP_PG_API_USER",
        "PPAP_PG_WORKER_USER",
        "PPAP_S3_ENDPOINT",
        "PPAP_S3_REGION",
        "PPAP_S3_BUCKET",
        "FEISHU_APP_ID",
    )
) + tuple(
    (name, "部署 Secret")
    for name in (
        "PPAP_PG_API_PASSWORD",
        "PPAP_PG_WORKER_PASSWORD",
        "PPAP_S3_ACCESS_KEY",
        "PPAP_S3_SECRET_KEY",
        "PPAP_MODEL_CREDENTIAL_ENCRYPTION_KEY",
        "FEISHU_APP_SECRET",
        "FEISHU_VERIFICATION_TOKEN",
        "PPAP_FEISHU_USAGE_SEARCH_SIGNING_KEY",
        "PPAP_ONLYOFFICE_SECRET",
        "PPAP_PLATFORM_OPERATORS",
    )
)
# Recorded by the deployment, never in the back office. The Deep review limits and the MCP switch shape a process when
# it starts (the Deep runtime's timeouts and slots, the MCP server), so they change with a deployment.
RELEASE = frozenset(
    {
        "PPAP_BUILD_SHA",
        "PPAP_DEEP_EXECUTOR_REVISION",
        "PPAP_PROFILE",
        "PPAP_SERVICE",
        "PPAP_WEB_URL",
        "PPAP_PUBLIC_API_URL",
        "PPAP_ONLYOFFICE_URL",
        "PPAP_ONLYOFFICE_API_URL",
        "PPAP_DEEP_CONTROLLER_SOCKET",
        "PPAP_DEEP_RUNTIME",
        "PPAP_DEEP_SANDBOX_PROFILE",
        "PPAP_DEEP_REVIEW_SECONDS",
        "PPAP_DEEP_REVIEW_CONCURRENCY",
        "PPAP_MCP_ENABLED",
        "LOG_FORMAT",
        "LOG_LEVEL",
    }
)
# Kept only for versions before #430 that a rollback would run (deploy/tke/README.md, 回滚兼容项): the admission list
# stays in the deployment, where the migration reads it; the static space registration stays in each revision, never
# shown or used here and carried over unchanged by every change and revert.
ROLLBACK_COMPAT = frozenset({ALLOWLIST, "PPAP_MEEGO_CONFIGURATION_INSTALLATIONS"})
WHITELIST = "PPAP_TENANT_MODEL_ALLOWED_BASE_URLS"
EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh"})
# Taken shared by every acceptance that freezes an execution environment, and alone by a revision that switches it, so
# an acceptance that read intake open commits before the switch counts the work still to finish.
INTAKE_LOCK = 0x50504150_0390


class ConfigError(ValueError):
    def __init__(self, code: str, **detail: Any):
        super().__init__(code)
        self.code, self.detail = code, detail


def encryption_key(environ: Mapping[str, str]) -> str:
    """The configuration encryption key; an isolated-dev checkout without one uses a fixed development key."""
    key = environ.get("PPAP_MODEL_CREDENTIAL_ENCRYPTION_KEY", "").strip()
    if not key and (environ.get("PPAP_PROFILE") or "isolated-dev") == "isolated-dev":
        key = base64.urlsafe_b64encode(hashlib.sha256(b"ppap_isolated_dev").digest()).decode("ascii")
    return key


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def _cipher(key: str) -> Fernet:
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeError):
        raise ConfigError("config_encryption_unavailable") from None


def seal(key: str, name: str, value: str) -> dict[str, str]:
    body = json.dumps({"name": name, "value": value}, separators=(",", ":"))
    return {"fingerprint": fingerprint(value), "ciphertext": _cipher(key).encrypt(body.encode()).decode("ascii")}


def unseal(key: str, name: str, sealed: Mapping[str, str]) -> str:
    try:
        body = json.loads(_cipher(key).decrypt(sealed["ciphertext"].encode("ascii")))
    except (InvalidToken, KeyError, ValueError, TypeError):
        raise ConfigError("config_secret_unreadable", name=name) from None
    # A ciphertext copied under another name, or a fingerprint edited beside it, is not this secret.
    if body.get("name") != name or fingerprint(body.get("value", "")) != sealed.get("fingerprint"):
        raise ConfigError("config_secret_unreadable", name=name)
    return body["value"]


@dataclass(frozen=True)
class Revision:
    id: int
    values: dict[str, str]
    secrets: dict[str, dict[str, str]]
    changes: list[dict]
    author_name: str
    author_tenant_key: str | None
    author_subject: str | None
    reverted_to: int | None
    created_at: datetime

    def public(self) -> dict:
        return {
            "id": self.id,
            "created_at": self.created_at.isoformat(),
            "author": self.author_name,
            "imported": self.author_tenant_key is None and self.author_name == IMPORTED_BY,
            "migrated": self.author_tenant_key is None and self.author_name == MIGRATED_BY,
            "reverted_to": self.reverted_to,
            "changes": self.changes,
        }

    def environ(self, key: str | None, *, service: str | None) -> dict[str, str]:
        """The names this revision sets for one kind of process; secrets only where the key is held."""
        out = {}
        for item in ITEMS:
            if item.api_only and service != "api":
                continue
            if item.secret:
                if key and item.name in self.secrets:
                    out[item.name] = unseal(key, item.name, self.secrets[item.name])
            elif item.name in self.values:
                out[item.name] = self.values[item.name]
        return out


_COLUMNS = "id, config_values, config_secrets, changes, author_name, author_tenant_key, author_subject, reverted_to, created_at"
API_ONLY_SECRETS = frozenset(item.name for item in ITEMS if item.secret and item.api_only)


def _columns(api: bool) -> str:
    # The Worker role cannot read the secrets only the API reads (migrations/0111_config_revisions.sql).
    return _COLUMNS + (", api_secrets" if api else "")


def _revision(row) -> Revision | None:
    if row is None:
        return None
    secrets = {**dict(row[2]), **(dict(row[9]) if len(row) > 9 else {})}
    return Revision(int(row[0]), dict(row[1]), secrets, list(row[3]), row[4], row[5], row[6], row[7], row[8])


def _split(secrets: Mapping[str, Mapping[str, str]]) -> tuple[dict, dict]:
    """The sealed secrets every container may read, and those only the API reads."""
    return {name: dict(sealed) for name, sealed in secrets.items() if name not in API_ONLY_SECRETS}, {name: dict(sealed) for name, sealed in secrets.items() if name in API_ONLY_SECRETS}


def current(conn, *, api: bool = True) -> Revision | None:
    return _revision(conn.execute(f"SELECT {_columns(api)} FROM product.config_revisions ORDER BY id DESC LIMIT 1").fetchone())


def current_id(conn) -> int | None:
    row = conn.execute("SELECT max(id) FROM product.config_revisions").fetchone()
    return None if row is None or row[0] is None else int(row[0])


def revision(conn, revision_id: int, *, api: bool = True) -> Revision | None:
    return _revision(conn.execute(f"SELECT {_columns(api)} FROM product.config_revisions WHERE id = %s", (revision_id,)).fetchone())


def history(conn) -> list[Revision]:
    return [_revision(row) for row in conn.execute(f"SELECT {_columns(True)} FROM product.config_revisions ORDER BY id DESC").fetchall()]  # type: ignore[misc]


def import_environ(conn, environ: Mapping[str, str], key: str) -> Revision:
    """The first revision: what the deployment injected, by the names the containers see. Later calls change nothing."""
    values = {item.name: environ[item.name] for item in ITEMS if not item.secret and item.name in environ}
    secrets = {item.name: seal(key, item.name, environ[item.name]) for item in ITEMS if item.secret and environ.get(item.name)}
    shared, api_only = _split(secrets)
    conn.execute(
        """INSERT INTO product.config_revisions (id, config_values, config_secrets, api_secrets, changes, author_name)
           VALUES (1, %s, %s, %s, '[]'::jsonb, %s) ON CONFLICT (id) DO NOTHING""",
        (Jsonb(values), Jsonb(shared), Jsonb(api_only), IMPORTED_BY),
    )
    found = current(conn)
    assert found is not None
    emit("config_revision_imported", revision=found.id, values=len(found.values), secrets=len(found.secrets))
    return found


def diff(before: Revision, values: Mapping[str, str], secrets: Mapping[str, Mapping[str, str]]) -> list[dict]:
    changes = []
    for item in ITEMS:
        if item.secret:
            old, new = (before.secrets.get(item.name) or {}).get("fingerprint"), (secrets.get(item.name) or {}).get("fingerprint")
        else:
            old, new = before.values.get(item.name), values.get(item.name)
        if old != new:
            changes.append({"name": item.name, "secret": item.secret, "before": old, "after": new})
    return changes


def write(conn, before: Revision, values: dict[str, str], secrets: dict[str, dict[str, str]], *, author: tuple[str, str | None, str | None], reverted_to: int | None = None) -> Revision:
    """Store the next revision after `before`; another revision stored since `before` refuses it. An author without an
    enterprise is a system author (`DEPLOYED_BY`)."""
    changes = diff(before, values, secrets)
    if not changes:
        raise ConfigError("config_unchanged")
    name, tenant_key, subject = author
    shared, api_only = _split(secrets)
    try:
        with conn.transaction():
            conn.execute(
                """INSERT INTO product.config_revisions
                   (id, config_values, config_secrets, api_secrets, changes, author_name, author_tenant_key, author_subject, reverted_to)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (before.id + 1, Jsonb(values), Jsonb(shared), Jsonb(api_only), Jsonb(changes), name[:200] or "运营人员", tenant_key, subject, reverted_to),
            )
    except psycopg.errors.UniqueViolation:
        raise ConfigError("config_revision_conflict") from None
    stored = revision(conn, before.id + 1)
    assert stored is not None
    emit("config_revision_saved", revision=stored.id, reverted_to=reverted_to, names=[change["name"] for change in changes])
    return stored


def intake_paused(conn) -> bool:
    """Whether the current revision pauses intake. Read at acceptance itself, so it holds before any process reloads."""
    row = conn.execute(f"SELECT config_values->>'{INTAKE_PAUSED}' FROM product.config_revisions ORDER BY id DESC LIMIT 1").fetchone()
    return bool(row) and str(row[0]).strip().lower() == "true"


def ensure_intake_open(conn) -> None:
    """Refuse new work that would freeze the execution environment while the back office pauses intake.
    Called inside the accepting transaction, which then holds the intake lock shared until it commits."""
    conn.execute("SELECT pg_advisory_xact_lock_shared(%s)", (INTAKE_LOCK,))
    if intake_paused(conn):
        raise ValueError("intake_paused")


def intake_gate(conn, before: Revision, values: Mapping[str, str], switching: bool) -> dict | None:
    """Why `values` may not follow `before` now, or None. A switch of the execution environment needs intake paused
    before and after it, no unfinished work and every reporting instance on `before`; resuming intake needs every
    reporting instance on `before`. The back office and `product.intake` both ask this."""
    behind = sum(1 for row in loads(conn) if row["reporting"] and row["revision"] != before.id)
    unfinished = unfinished_work(conn)
    paused_before = before.values.get(INTAKE_PAUSED) == "true"
    if switching:
        if not (paused_before and values.get(INTAKE_PAUSED) == "true") or unfinished or behind:
            return {"error": "execution_switch_not_ready", "paused": paused_before, "unfinished": unfinished, "behind": behind}
    elif paused_before and values.get(INTAKE_PAUSED) != "true" and behind:
        return {"error": "instances_not_current", "behind": behind}
    return None


def lock_intake(conn) -> None:
    """Wait for acceptances in flight to commit, and hold new ones back until this transaction ends."""
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (INTAKE_LOCK,))


def switches_execution(before: Revision, values: Mapping[str, str], touched: Iterable[str]) -> bool:
    """Whether the change alters the execution environment accepted rounds froze, and so needs the switch gate.
    Removing an endpoint from the whitelist cuts off an enterprise's own model that accepted rounds may use."""
    touched = set(touched)
    if any(BY_NAME[name].execution for name in touched):
        return True
    if WHITELIST in touched:
        entries = lambda value: {entry.strip() for entry in (value or "").split(",") if entry.strip()}  # noqa: E731
        return bool(entries(before.values.get(WHITELIST)) - entries(values.get(WHITELIST)))
    return False


# Accepted work that still runs on its frozen execution environment, one row each: an audit queued or running (its own
# model jobs belong to it), and any other model job queued or running. The back office lists these rows (#420) and the
# model switch waits until there are none.
UNFINISHED_WORK = """
    WITH audits AS (SELECT id FROM product.audit_rounds WHERE execution IN ('queued', 'running')),
    work AS (
        SELECT 'audit' AS kind, a.id, a.tenant_id, a.created_by AS user_id, a.created_at, a.execution = 'queued' AS queued,
               a.deep_mode, a.id AS round_id, NULL::uuid AS file_version_id
        FROM product.audit_rounds a JOIN audits USING (id)
        UNION ALL
        SELECT CASE WHEN j.audit_round_id IS NOT NULL THEN 'audit' WHEN j.kind IN ('file_validation', 'file_analysis') THEN j.kind ELSE 'other' END,
               j.id, j.tenant_id,
               COALESCE(r.created_by, CASE WHEN j.payload->>'initiating_user_id' ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' THEN (j.payload->>'initiating_user_id')::uuid END),
               COALESCE(r.created_at, j.created_at), j.status = 'queued', COALESCE(r.deep_mode, false), j.audit_round_id,
               CASE WHEN j.payload->>'source_file_version_id' ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' THEN (j.payload->>'source_file_version_id')::uuid END
        FROM engine.jobs j LEFT JOIN product.audit_rounds r ON r.id = j.audit_round_id
        WHERE j.status IN ('queued', 'leased') AND j.payload ? 'model_identity'
          AND (j.audit_round_id IS NULL OR j.audit_round_id NOT IN (SELECT id FROM audits))
    )"""


def unfinished_work(conn, tenant_id: str | None = None) -> int:
    """How many pieces of accepted work still run on their frozen execution environment (`UNFINISHED_WORK`): everyone's,
    or one enterprise's when its own model is about to change."""
    if tenant_id is None:
        return int(conn.execute(UNFINISHED_WORK + " SELECT count(*) FROM work").fetchone()[0])  # type: ignore[index]
    return int(conn.execute(UNFINISHED_WORK + " SELECT count(*) FROM work WHERE tenant_id = %s", (tenant_id,)).fetchone()[0])  # type: ignore[index]


def report(conn, pod: str, container: str, revision_id: int, started_at: datetime, failure: str | None) -> None:
    conn.execute(
        """INSERT INTO product.config_loads (pod, container, revision, failure, started_at, reported_at)
           VALUES (%s, %s, %s, %s, %s, clock_timestamp())
           ON CONFLICT (pod, container) DO UPDATE SET revision = EXCLUDED.revision, failure = EXCLUDED.failure,
             started_at = EXCLUDED.started_at, reported_at = EXCLUDED.reported_at""",
        (pod[:253], container[:63], revision_id, failure, started_at),
    )


def loads(conn) -> list[dict]:
    """Every container that reported, newest first; one gone for a day is forgotten."""
    conn.execute("DELETE FROM product.config_loads WHERE reported_at < clock_timestamp() - interval '1 day'")
    rows = conn.execute(
        f"""SELECT pod, container, revision, failure, started_at, reported_at,
                  reported_at >= clock_timestamp() - interval '{STALE_SECONDS} seconds'
           FROM product.config_loads ORDER BY pod, container"""
    ).fetchall()
    return [
        {"pod": row[0], "container": row[1], "revision": int(row[2]), "failure": row[3], "started_at": row[4].isoformat(), "reported_at": row[5].isoformat(), "reporting": bool(row[6])} for row in rows
    ]


# --- settings from a mapping -------------------------------------------------------------------------------------


def settings_from(environ: Mapping[str, str]):
    """Settings validated from this mapping instead of the process environment."""
    from pydantic_settings import EnvSettingsSource

    from product.settings import Settings

    class Source(EnvSettingsSource):
        def _load_env_vars(self):  # noqa: ANN202 - the base type
            return dict(environ)

    class Candidate(Settings):
        @classmethod
        def settings_customise_sources(cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings):  # noqa: ANN206
            return (init_settings, Source(settings_cls, case_sensitive=True))

    return Candidate()


def invalid_names(error: Exception) -> list[str]:
    """The configuration names a settings validation refused; never the values it was given."""
    from pydantic import ValidationError

    from product.settings import Settings

    names: list[str] = []
    if isinstance(error, ValidationError):
        aliases = {field: info.alias or field for field, info in Settings.model_fields.items()}
        for problem in error.errors(include_input=False, include_url=False, include_context=False):
            location = problem.get("loc") or ()
            first = str(location[0]) if location else ""
            names.append(aliases.get(first, first) if first else "")
    return sorted({name for name in names if name}) or ["settings"]


# --- one process ---------------------------------------------------------------------------------------------------


def _connect(role: str):
    from product.settings import Settings

    fields = Settings.model_fields

    def value(field_name: str) -> str:
        info = fields[field_name]
        return os.environ.get(info.alias or field_name, str(info.default))

    return psycopg.connect(
        host=value("pg_host"),
        port=value("pg_port"),
        dbname=value("pg_database"),
        user=value(f"pg_{role}_user"),
        password=value(f"pg_{role}_password"),
        connect_timeout=15,
        autocommit=True,
    )


@dataclass
class Runtime:
    """What one container loaded and keeps loading. `service` None is a one-off job: it loads once and reports nothing."""

    service: str | None
    role: str
    environ: MutableMapping[str, str] = field(default_factory=lambda: os.environ)
    connect: Callable[[str], Any] = _connect
    loaded: int | None = None
    failure: str | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now().astimezone())
    attached: list = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def key(self) -> str:
        return encryption_key(self.environ)

    def prime(self, *, wait_seconds: float = 600) -> int | None:
        """Load the current revision before anything reads configuration.

        Before the first revision exists the deployment's values are the configuration: the API imports them as revision 1,
        and the other processes load it at their next check.
        """
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                with self.connect(self.role) as conn:
                    found = current(conn, api=self.role != "worker")
                    if found is None and self.service == "api":
                        found = import_environ(conn, dict(self.environ), self.key)
                if found is not None:
                    self._apply(found, refresh=False)
                return self.loaded
            except (psycopg.Error, OSError):
                if time.monotonic() >= deadline:
                    raise RuntimeError("config_database_unavailable") from None
            emit("config_waiting", reason="config_database_unavailable")
            time.sleep(5)

    def attach(self, settings) -> None:
        self.attached.append(settings)

    def _apply(self, found: Revision, *, refresh: bool) -> None:
        # A service without the key has its secrets unset; a one-off job leaves secrets it cannot read alone.
        names = {item.name for item in ITEMS if not (item.api_only and self.service != "api") and (self.key or self.service or not item.secret)}
        wanted = found.environ(self.key or None, service=self.service)
        candidate = {name: value for name, value in self.environ.items() if name not in names}
        candidate.update(wanted)
        validated = settings_from(candidate) if refresh else None
        with self.lock:
            for name in names:
                if name in wanted:
                    self.environ[name] = wanted[name]
                else:
                    self.environ.pop(name, None)
            for live in self.attached:
                # One dict update: a reader sees the old settings or the new ones, never a mix.
                live.__dict__.update(validated.__dict__)  # type: ignore[union-attr]
                object.__setattr__(live, "__pydantic_fields_set__", set(validated.__pydantic_fields_set__))  # type: ignore[union-attr]
            self.loaded, self.failure = found.id, None

    def poll(self) -> None:
        """Load a newer revision if there is one, then report what this container runs."""
        with self.connect(self.role) as conn:
            latest = current_id(conn)
            if latest is not None and latest != self.loaded:
                found = revision(conn, latest, api=self.role != "worker")
                if found is not None:
                    try:
                        self._apply(found, refresh=True)
                        emit("config_revision_loaded", revision=found.id)
                    except Exception as error:  # an unreadable or invalid revision keeps the one loaded
                        self.failure = getattr(error, "code", None) or "config_revision_invalid"
                        emit("config_revision_refused", revision=latest, reason=self.failure, names=invalid_names(error))
            if self.service and self.loaded is not None:
                report(conn, self.environ.get("HOSTNAME", "") or "local", self.service, self.loaded, self.started_at, self.failure)

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.poll()
            except Exception:
                emit("config_poll_failed")
            stop.wait(POLL_SECONDS)

    def start(self, stop: threading.Event) -> threading.Thread:
        thread = threading.Thread(target=self.run, args=(stop,), name="ppap-config", daemon=True)
        thread.start()
        return thread


def service_runtime() -> Runtime | None:
    """The running container's runtime when it is a named service; None in tests and tools."""
    service = os.environ.get("PPAP_SERVICE", "").strip()
    if service not in SERVICES:
        return None
    runtime = Runtime(service=service, role="api" if service == "api" else "worker")
    runtime.prime()
    return runtime


def load_for_job(role: str) -> int | None:
    """A one-off job's configuration: the current revision, without secrets it holds no key for."""
    return Runtime(service=None, role=role).prime(wait_seconds=120)


def operator_identities(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def joined(identities: Iterable[str]) -> str:
    return ",".join(dict.fromkeys(identities))
