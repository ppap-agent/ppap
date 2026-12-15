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
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Literal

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


class PluginChange(BaseModel):
    """One Feishu Project plugin's secret or event token set, the plugin added, removed or made the default; the others stay."""

    model_config = ConfigDict(extra="forbid")

    base_revision: int = Field(gt=0)
    plugin_id: str = Field(min_length=1, max_length=200, pattern=r"^\S+$")
    # A new value replaces the one kept; null keeps it.
    secret: str | None = Field(default=None, min_length=1, max_length=4096)
    event_token: str | None = Field(default=None, min_length=1, max_length=4096)
    remove: bool = False
    # Requests that name no plugin go to the default one; its secret moves with it, the previous default keeps its own.
    make_default: bool = False
    confirm_secrets: list[str] = Field(default_factory=list, max_length=16)


class ConfigRevert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_revision: int = Field(gt=0)
    target_revision: int = Field(gt=0)
    confirm_secrets: list[str] = Field(default_factory=list, max_length=16)


def _refuse(code: str, status: int, **detail: Any) -> JSONResponse:
    return JSONResponse({"error": code, **detail}, status_code=status)


def _repeated(value: str | None) -> bool:
    """A list of people naming someone twice: one person is listed once."""
    people = _listed(value)
    return len(people) != len(set(people))


def _identity_set(value: str) -> frozenset[tuple[str, str]]:
    return Settings._identities(value, rc.OPERATORS)


def _defaults() -> dict[str, str]:
    """What the services use for an item left unset: the setting's own default, as the item stores it."""
    found = {}
    for field in Settings.model_fields.values():
        value = field.default
        if field.alias and isinstance(value, (bool, int, str)) and value != "":
            found[field.alias] = str(value).lower() if isinstance(value, bool) else str(value)
    return found


DEFAULTS = _defaults()
NOT_SIGNED_IN = "未登录过 PPAP 的人员"
NO_NAME = "姓名未记录"
PLUGIN_ITEMS = ("PPAP_MEEGO_PLUGIN_ID", "PPAP_MEEGO_PLUGIN_SECRET", "PPAP_MEEGO_PLUGINS", "PPAP_MEEGO_EVENT_TOKENS")


def people(settings: Settings, names: TenantNames, identities: list[str], fallback: frozenset[tuple[str, str]] = frozenset()) -> list[dict]:
    """Each identity with the name it last signed in with and its enterprise's name."""
    pairs = [tuple(identity.split(":", 1)) for identity in identities]
    known: dict[tuple[str, str], str] = {}
    if pairs:
        with connect(settings, "api") as conn:
            rows = conn.execute(
                """SELECT DISTINCT ON (tenant_key, subject) tenant_key, subject, display_name FROM product.identities
                   WHERE provider = 'feishu' AND app_id = %s AND (tenant_key, subject) IN (SELECT * FROM unnest(%s::text[], %s::text[]))
                   ORDER BY tenant_key, subject, created_at DESC""",
                (settings.feishu_app_id, [pair[0] for pair in pairs], [pair[1] for pair in pairs]),
            ).fetchall()
        known = {(row[0], row[1]): row[2] for row in rows}
    enterprises = names(sorted({pair[0] for pair in pairs})) if pairs else {}
    hints = names.hints(enterprises) if pairs else {}
    return [
        {
            "identity": f"{key}:{subject}",
            # Signed in without a name kept: 姓名未记录; never signed in: 未登录过 PPAP 的人员.
            "name": (known[(key, subject)] or NO_NAME) if (key, subject) in known else NOT_SIGNED_IN,
            "enterprise": enterprises.get(key),
            "enterprise_hint": hints.get(key),
            "fallback": (key, subject) in fallback,
            "admitted": settings.tenant_allowed(key),
        }
        for key, subject in pairs
    ]


def people_of(ops, identities: list[str]) -> dict[str, dict]:
    return {person["identity"]: person for person in people(ops.settings, ops.names, identities)}


def _listed(value: str | None) -> list[str]:
    return [part.strip() for part in (value or "").split(",") if part.strip()]


def _map(value: str | None) -> dict:
    try:
        found = json.loads(value or "{}")
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _opened(key: str, name: str, sealed: dict | None) -> str | None:
    if not sealed:
        return None
    try:
        return rc.unseal(key, name, sealed)
    except rc.ConfigError:
        return None


def plugins(found: rc.Revision | None) -> list[dict]:
    """Each Feishu Project plugin PPAP serves, by its ID, with its secret's and event token's fingerprints."""
    if found is None:
        return []
    key = rc.encryption_key(os.environ)
    default = (_opened(key, "PPAP_MEEGO_PLUGIN_ID", found.secrets.get("PPAP_MEEGO_PLUGIN_ID")) or "").strip()
    default_secret = _opened(key, "PPAP_MEEGO_PLUGIN_SECRET", found.secrets.get("PPAP_MEEGO_PLUGIN_SECRET"))
    others = _map(_opened(key, "PPAP_MEEGO_PLUGINS", found.secrets.get("PPAP_MEEGO_PLUGINS")))
    tokens = _map(_opened(key, "PPAP_MEEGO_EVENT_TOKENS", found.secrets.get("PPAP_MEEGO_EVENT_TOKENS")))
    ids = list(dict.fromkeys([plugin for plugin in [default, *map(str, others)] if plugin]))
    listed = []
    for plugin in ids:
        secret = default_secret if plugin == default else others.get(plugin)
        token = tokens.get(plugin)
        listed.append(
            {
                "plugin_id": plugin,
                "default": plugin == default,
                "secret_fingerprint": rc.fingerprint(str(secret)) if secret else None,
                "event_token_fingerprint": rc.fingerprint(str(token)) if token else None,
            }
        )
    return listed


def reviewers(found: rc.Revision | None) -> list[str]:
    if found is None:
        return []
    return _listed(_opened(rc.encryption_key(os.environ), rc.CLAUSE_REVIEWERS, found.secrets.get(rc.CLAUSE_REVIEWERS)))


def _quota(value: str | None) -> dict[str, int]:
    return {str(key): int(points) for key, points in _map(value).items() if isinstance(points, int)}


def _plugin_changes(before: rc.Revision | None, after: rc.Revision) -> list[dict]:
    old, new = {row["plugin_id"]: row for row in plugins(before)}, {row["plugin_id"]: row for row in plugins(after)}
    items = []
    for plugin in sorted(set(old) | set(new)):
        was, now = old.get(plugin), new.get(plugin)
        if bool(was and was["default"]) != bool(now and now["default"]):
            items.append({"type": "plugin", "plugin_id": plugin, "part": "default", "before": bool(was and was["default"]), "after": bool(now and now["default"])})
        for part, field in (("secret", "secret_fingerprint"), ("event_token", "event_token_fingerprint")):
            if (was or {}).get(field) != (now or {}).get(field):
                items.append({"type": "plugin", "plugin_id": plugin, "part": part, "before": (was or {}).get(field), "after": (now or {}).get(field)})
    return items


def revision_entries(conn, settings: Settings, tenant_key: str | None) -> list[dict]:
    """Configuration revisions in business terms, newest first; of one enterprise, only what changed for it."""
    revisions = rc.history(conn)
    by_id = {found.id: found for found in revisions}
    entries = []
    for found in revisions:
        items: list[dict] = []
        tenants: set[str] = set()
        identities: set[str] = set()
        # Plugin credentials read per plugin: which plugin's secret or event token changed, never the stored maps.
        if any(change["name"] in PLUGIN_ITEMS for change in found.changes):
            items += _plugin_changes(by_id.get(found.id - 1), found)
        for change in found.changes:
            name = change["name"]
            item = rc.BY_NAME.get(name)
            if item is None or name in PLUGIN_ITEMS:
                continue
            if name == rc.ALLOWLIST:
                before, after = set(_listed(change["before"])), set(_listed(change["after"]))
                items.append({"type": "admission", "opened": sorted(after - before), "closed": sorted(before - after)})
                tenants |= before ^ after
            elif name == rc.OVERRIDES:
                was, now = _quota(change["before"]), _quota(change["after"])
                for key in sorted(set(was) | set(now)):
                    if was.get(key) != now.get(key):
                        items.append({"type": "quota", "tenant_key": key, "before": was.get(key), "after": now.get(key)})
                        tenants.add(key)
            elif name in (rc.OPERATORS, rc.CLAUSE_REVIEWERS):
                if name == rc.OPERATORS:
                    before, after = set(_listed(change["before"])), set(_listed(change["after"]))
                else:
                    before, after = set(reviewers(by_id.get(found.id - 1))), set(reviewers(found))
                items.append({"type": "people", "list": "operators" if name == rc.OPERATORS else "reviewers", "added": sorted(after - before), "removed": sorted(before - after)})
                identities |= before ^ after
            elif item.secret:
                items.append({"type": "secret", "name": name, "label": item.label, "group": item.group, "before": change["before"], "after": change["after"]})
            else:
                items.append({"type": "value", "name": name, "label": item.label, "group": item.group, "kind": item.kind, "before": change["before"], "after": change["after"]})
        if tenant_key is not None:
            items = [entry for entry in items if tenant_key in (*entry.get("opened", ()), *entry.get("closed", ()), entry.get("tenant_key"))]
            if not items:
                continue
        public = found.public()
        entries.append(
            {
                "id": f"config-{found.id}",
                "revision": found.id,
                "created_at": public["created_at"],
                "author": public["author"],
                "imported": public["imported"],
                "migrated": public["migrated"],
                "reverted_to": found.reverted_to,
                "items": items,
                "_tenants": sorted(tenants),
                "_people": sorted(identities),
            }
        )
    return entries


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
                items.append(self._item(item, set=sealed is not None, value=None, fingerprint=sealed["fingerprint"] if sealed else None, default=None))
            else:
                value = (found.values if found else {}).get(item.name)
                items.append(self._item(item, set=value is not None, value=value, fingerprint=None, default=DEFAULTS.get(item.name)))
        signed_in = session.signed_in_at
        return {
            "revision": found.public() if found else None,
            "items": items,
            "plugins": plugins(found),
            "bootstrap": [{"name": name, "location": location} for name, location in rc.BOOTSTRAP],
            "instances": instances,
            "intake": {"paused": found is not None and found.values.get(rc.INTAKE_PAUSED) == "true", "unfinished": unfinished},
            "may_change_until": (signed_in + RECENT_SIGN_IN).isoformat() if signed_in else None,
        }

    @staticmethod
    def _item(item: rc.Item, **state: Any) -> dict:
        return {"name": item.name, "label": item.label, "group": item.group, "kind": item.kind, "secret": item.secret, "execution": item.execution, **state}

    def _people(self, identities: list[str], fallback: frozenset[tuple[str, str]] = frozenset()) -> list[dict]:
        return people(self.settings, self.names, identities, fallback)

    def operators(self) -> dict:
        with self.conn() as conn:
            found = rc.current(conn)
        fallback = self.settings.fallback_operator_identities()
        managed = rc.operator_identities((found.values if found else {}).get(rc.OPERATORS, ""))
        everyone = [f"{key}:{subject}" for key, subject in sorted(fallback)] + [identity for identity in managed if tuple(identity.split(":", 1)) not in fallback]
        return {"revision": found.id if found else None, "operators": self._people(everyone, fallback), "reviewers": self._people(reviewers(found))}

    def candidates(self, query: str, exclude: str = "operators") -> dict:
        """People who have signed in to PPAP with Feishu whose name matches, those already on the list left out."""
        # Read from the current revision, not this instance's loaded one: someone just added is no longer a candidate.
        with self.conn() as conn:
            found = rc.current(conn)
        if exclude == "reviewers":
            current = set(reviewers(found))
        else:
            managed = rc.operator_identities((found.values if found else {}).get(rc.OPERATORS, ""))
            current = {f"{key}:{subject}" for key, subject in self.settings.fallback_operator_identities()} | set(managed)
        with self.conn() as conn:
            rows = conn.execute(
                """SELECT DISTINCT ON (tenant_key, subject) tenant_key, subject FROM product.identities
                   WHERE provider = 'feishu' AND app_id = %s AND display_name ILIKE %s
                   ORDER BY tenant_key, subject, created_at DESC LIMIT 40""",
                (self.settings.feishu_app_id, "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"),
            ).fetchall()
        listed = [f"{row[0]}:{row[1]}" for row in rows if f"{row[0]}:{row[1]}" not in current][:20]
        # Whether adding the person as an operator passes the admission check of a write (see _admission).
        values = found.values if found else {}
        admitted = set(_listed(values.get(rc.ALLOWLIST)))
        return {"people": [{**person, "admitted": rc.ALLOWLIST not in values or person["identity"].split(":", 1)[0] in admitted} for person in self._people(listed)]}

    # --- writes ------------------------------------------------------------------------------------------------------

    def change(self, session, body: ConfigChange) -> JSONResponse:
        unknown = [name for name in body.values if name not in rc.BY_NAME or rc.BY_NAME[name].secret] + [name for name in body.secrets if name not in rc.BY_NAME or not rc.BY_NAME[name].secret]
        # The plugin items hold one plugin list between them: changed only together, one plugin at a time (`plugin`).
        unknown += [name for name in (*body.values, *body.secrets) if name in PLUGIN_ITEMS]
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

    def plugin(self, session, body: PluginChange) -> JSONResponse:
        """Change one plugin inside the stored plugin maps, so no other plugin's secret has to be typed again."""
        with self.conn() as conn:
            before = rc.current(conn)
            served = conn.execute("SELECT 1 FROM product.meego_spaces WHERE plugin_id = %s AND disabled_at IS NULL LIMIT 1", (body.plugin_id,)).fetchone() is not None
        if before is None:
            return _refuse("config_revision_missing", 409)
        if body.base_revision != before.id:
            return _refuse("config_revision_conflict", 409, revision=before.id)
        key = rc.encryption_key(os.environ)
        default = (_opened(key, "PPAP_MEEGO_PLUGIN_ID", before.secrets.get("PPAP_MEEGO_PLUGIN_ID")) or "").strip()
        others = {str(plugin): str(value) for plugin, value in _map(_opened(key, "PPAP_MEEGO_PLUGINS", before.secrets.get("PPAP_MEEGO_PLUGINS"))).items()}
        tokens = {str(plugin): str(value) for plugin, value in _map(_opened(key, "PPAP_MEEGO_EVENT_TOKENS", before.secrets.get("PPAP_MEEGO_EVENT_TOKENS"))).items()}
        known = body.plugin_id == default or body.plugin_id in others
        plain: dict[str, str | None] = {}
        if body.make_default:
            if body.remove or body.secret or body.event_token:
                return _refuse("plugin_change_invalid", 422)
            if not known:
                return _refuse("not_found", 404)
            if body.plugin_id != default:
                previous = _opened(key, "PPAP_MEEGO_PLUGIN_SECRET", before.secrets.get("PPAP_MEEGO_PLUGIN_SECRET"))
                if default and previous:
                    others[default] = previous
                plain["PPAP_MEEGO_PLUGIN_ID"], plain["PPAP_MEEGO_PLUGIN_SECRET"] = body.plugin_id, others.pop(body.plugin_id)
                plain["PPAP_MEEGO_PLUGINS"] = json.dumps(others, sort_keys=True)
        elif body.remove:
            if body.plugin_id == default:
                return _refuse("plugin_default_kept", 409)
            if served:
                return _refuse("plugin_serving_spaces", 409)
            if not known:
                return _refuse("not_found", 404)
            others.pop(body.plugin_id)
            tokens.pop(body.plugin_id, None)
            plain["PPAP_MEEGO_PLUGINS"], plain["PPAP_MEEGO_EVENT_TOKENS"] = json.dumps(others, sort_keys=True), json.dumps(tokens, sort_keys=True)
        else:
            if not known and not body.secret:
                return _refuse("plugin_secret_required", 422)
            if body.secret:
                if body.plugin_id == default:
                    plain["PPAP_MEEGO_PLUGIN_SECRET"] = body.secret
                else:
                    others[body.plugin_id] = body.secret
                    plain["PPAP_MEEGO_PLUGINS"] = json.dumps(others, sort_keys=True)
            if body.event_token:
                tokens[body.plugin_id] = body.event_token
                plain["PPAP_MEEGO_EVENT_TOKENS"] = json.dumps(tokens, sort_keys=True)
        secrets = dict(before.secrets)
        opened: dict[str, str] = {}
        for name, value in plain.items():
            if value and value != "{}":
                secrets[name], opened[name] = rc.seal(key, name, value), value
            else:
                secrets.pop(name, None)
        return self._store(session, before, dict(before.values), secrets, opened, body.confirm_secrets, reverted_to=None)

    def revert(self, session, body: ConfigRevert) -> JSONResponse:
        with self.conn() as conn:
            before, target = rc.current(conn), rc.revision(conn, body.target_revision)
        if before is None or target is None:
            return _refuse("not_found", 404)
        if body.base_revision != before.id:
            return _refuse("config_revision_conflict", 409, revision=before.id)
        # Names outside this version's list (kept for a rollback, deploy/tke/README.md 回滚兼容项) stay as they are now.
        values = {name: value for name, value in before.values.items() if name not in rc.BY_NAME} | {name: value for name, value in target.values.items() if name in rc.BY_NAME}
        secrets = {name: sealed for name, sealed in before.secrets.items() if name not in rc.BY_NAME} | {name: sealed for name, sealed in target.secrets.items() if name in rc.BY_NAME}
        return self._store(session, before, values, secrets, {}, body.confirm_secrets, reverted_to=target.id)

    def _store(self, session, before: rc.Revision, values: dict, secrets: dict, plain: dict[str, str], confirmed: list[str], *, reverted_to: int | None) -> JSONResponse:
        changes = rc.diff(before, values, secrets)
        if not changes:
            return _refuse("config_unchanged", 409)
        touched = {change["name"] for change in changes}
        # A list of people is stored sealed but is no key: no second confirmation.
        changed_secrets = sorted(change["name"] for change in changes if change["secret"] and rc.BY_NAME[change["name"]].kind != "people")
        # Plugin credentials are confirmed per plugin, the way the change log reads them; another default plugin alone
        # changes no plugin's secret or event token.
        plugin_parts = _plugin_changes(before, replace(before, secrets=secrets)) if touched & set(PLUGIN_ITEMS) else []
        plugin_parts = [part for part in plugin_parts if part["part"] != "default"]
        if not plugin_parts:
            changed_secrets = [name for name in changed_secrets if name not in PLUGIN_ITEMS]
        if sorted(set(confirmed)) != changed_secrets:
            return _refuse("secret_confirmation_required", 409, names=changed_secrets, **({"plugins": plugin_parts} if plugin_parts else {}))
        key = rc.encryption_key(os.environ)
        try:
            environ = self._environ(before, values, secrets, plain, key)
        except rc.ConfigError as error:
            return _refuse(error.code, 409, **error.detail)
        protected = self._admission(values, environ, touched)
        if protected:
            return _refuse("admission_protected", 409, reason=protected)
        problems = self._problems(before, values, touched, environ)
        if problems:
            return _refuse("config_invalid", 422, names=problems)
        switching = rc.switches_execution(before, values, touched)
        with self.conn() as conn:
            gate = self._gate(conn, before, values, switching)
        if gate is not None:
            return gate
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
        """This API's environment as a revision makes it: to validate a change, and for the model check of the current one."""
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
        if rc.CLAUSE_REVIEWERS in touched and _repeated(environ.get(rc.CLAUSE_REVIEWERS)):
            problems.add(rc.CLAUSE_REVIEWERS)
        elif rc.CLAUSE_REVIEWERS in touched and environ.get(rc.CLAUSE_REVIEWERS):
            try:
                listed = sorted(Settings._identities(environ[rc.CLAUSE_REVIEWERS], rc.CLAUSE_REVIEWERS))
            except ValueError:
                problems.add(rc.CLAUSE_REVIEWERS)
            else:
                if any(person["name"] == NOT_SIGNED_IN for person in self._people([f"{key}:{subject}" for key, subject in listed])):
                    problems.add(rc.CLAUSE_REVIEWERS)
        if not problems:
            try:
                rc.settings_from(environ)
            except Exception as error:
                problems |= set(rc.invalid_names(error))
        return sorted(problems)

    def _admission(self, values: dict, environ: dict[str, str], touched: set[str]) -> str | None:
        """The admission list is never emptied or dropped, and never leaves out an operator's own enterprise."""
        if not touched & {rc.ALLOWLIST, rc.OPERATORS}:
            return None
        admitted = _listed(values.get(rc.ALLOWLIST)) if rc.ALLOWLIST in values else None
        if rc.ALLOWLIST in touched and not admitted:
            return "empty"
        if admitted is None:
            return None
        operators = self.settings.fallback_operator_identities() | _identity_set(environ.get(rc.OPERATORS, ""))
        if any(tenant not in admitted for tenant, _ in operators):
            return "operators_enterprise"
        return None

    def _operator_problems(self, before: rc.Revision, values: dict) -> set[str]:
        if _repeated(values.get(rc.OPERATORS)):
            return {rc.OPERATORS}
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
            if any(person["name"] == NOT_SIGNED_IN for person in people):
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

    def check_models(self) -> JSONResponse:
        """The platform models of the current revision, each use called once; nothing is written or kept (#421)."""
        from documents.model_access import PURPOSES, ModelUnavailable, platform_model_access
        from product import model_check

        started = datetime.now(timezone.utc)
        with self.conn() as conn:
            found = rc.current(conn)
        if found is None:
            return _refuse("config_revision_missing", 409)
        try:
            environ = self._environ(found, found.values, found.secrets, {}, rc.encryption_key(os.environ))
        except rc.ConfigError as error:
            return _refuse(error.code, 409, **error.detail)
        accesses: dict = {}
        for purpose in PURPOSES:
            try:
                accesses[purpose] = platform_model_access(purpose, environ)
            except ModelUnavailable as unavailable:
                accesses[purpose] = unavailable
        items = model_check.check(accesses)
        emit("model_checked", source="platform", failed=[item["use"] for item in items if not item["ok"]])
        return JSONResponse({"revision": str(found.id), "updated_at": found.created_at.isoformat(), "checked_at": started.isoformat(), "items": items})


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

    @app.get("/ops/operators", response_model=wc.OpsOperators)
    async def ops_operators(request: Request) -> JSONResponse:
        refused, _ = await operator(request)
        return refused or JSONResponse(await asyncio.to_thread(ops.operators))

    @app.get("/ops/operators/candidates", response_model=wc.OpsCandidates)
    async def ops_operator_candidates(request: Request, q: str = Query(min_length=1, max_length=50), list: Literal["operators", "reviewers"] = "operators") -> JSONResponse:  # noqa: A002 - the query's name
        refused, _ = await operator(request)
        return refused or JSONResponse(await asyncio.to_thread(ops.candidates, q.strip(), list))

    # Not a signing moment: it reads what is saved and calls the models, changing nothing.
    @app.post("/ops/config/model-check", response_model=wc.OpsModelCheck)
    async def ops_config_model_check(request: Request) -> JSONResponse:
        refused, _ = await operator(request)
        return refused or await asyncio.to_thread(ops.check_models)

    @app.put("/ops/config", response_model=wc.OpsConfigSaved, dependencies=[Depends(signing)])
    async def ops_config_change(request: Request, body: ConfigChange) -> JSONResponse:
        refused, session = await changer(request)
        return refused or await asyncio.to_thread(ops.change, session, body)

    @app.post("/ops/config/plugins", response_model=wc.OpsConfigSaved, dependencies=[Depends(signing)])
    async def ops_config_plugin(request: Request, body: PluginChange) -> JSONResponse:
        refused, session = await changer(request)
        return refused or await asyncio.to_thread(ops.plugin, session, body)

    @app.post("/ops/config/revert", response_model=wc.OpsConfigSaved, dependencies=[Depends(signing)])
    async def ops_config_revert(request: Request, body: ConfigRevert) -> JSONResponse:
        refused, session = await changer(request)
        return refused or await asyncio.to_thread(ops.revert, session, body)
