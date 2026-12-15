"""The Feishu Project spaces PPAP serves (`product.meego_spaces`, #430), registered and disabled in the back office.

A registration names the space, its Feishu Project tenant and the enterprise that pays: the enterprise the Feishu
Project tenant belongs to, read from Feishu Project. Never accept a payer from an event. One Feishu Project tenant
belongs to one enterprise under a plugin, and a space is registered once. A registration made here has a start
(`enabled_at`): plugin sessions opened and submissions created before it do not belong to it, and each use checks the
installation again. Spaces carried over from the static registration have none and are checked on installation events.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from product.meego import MeegoClient
from product.meego_configuration import MeegoConfiguration
from product.settings import MeegoConfigurationInstallation


class Registration(MeegoConfigurationInstallation):
    enabled_at: datetime | None = None


class SpaceError(ValueError):
    def __init__(self, code: str, **detail):
        super().__init__(code)
        self.code, self.detail = code, detail


@dataclass(frozen=True)
class Author:
    name: str
    tenant_key: str
    subject: str


COLUMNS = """plugin_id, project_key, meego_tenant_key, ppap_tenant_key, work_item_type_keys, work_item_type_names, project_name,
             meego_tenant_name, enabled_at, disabled_at, disabled_by"""


def registrations(store, plugin: str) -> list[Registration]:
    """The spaces a plugin is registered in now, each with the enterprise that pays for it."""
    with store._conn() as conn:
        rows = conn.execute(
            """SELECT project_key, meego_tenant_key, ppap_tenant_key, work_item_type_keys, enabled_at FROM product.meego_spaces
               WHERE plugin_id = %s AND disabled_at IS NULL""",
            (plugin,),
        ).fetchall()
    return [Registration(project_key=key, meego_tenant_key=tenant, ppap_tenant_key=payer, work_item_type_keys=frozenset(types), enabled_at=enabled) for key, tenant, payer, types, enabled in rows]


def spaces(conn, tenant_key: str | None = None) -> list[dict]:
    """Every registration, served or not, optionally of one paying enterprise."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT {COLUMNS} FROM product.meego_spaces WHERE %s::text IS NULL OR ppap_tenant_key = %s ORDER BY ppap_tenant_key, plugin_id, project_key",
            (tenant_key, tenant_key),
        )
        return [dict(row, work_item_type_keys=sorted(row["work_item_type_keys"])) for row in cur.fetchall()]


def unnamed(conn) -> list[dict]:
    """Served spaces whose name or Feishu Project tenant name was not read yet."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(f"SELECT {COLUMNS} FROM product.meego_spaces WHERE disabled_at IS NULL AND (project_name IS NULL OR meego_tenant_name IS NULL)")
        return cur.fetchall()


def remember_names(conn, plugin: str, project: str, project_name: str | None, tenant_name: str | None) -> None:
    """Names read from Feishu Project, kept where none was kept yet."""
    conn.execute(
        """UPDATE product.meego_spaces SET project_name = COALESCE(project_name, %s), meego_tenant_name = COALESCE(meego_tenant_name, %s)
           WHERE plugin_id = %s AND project_key = %s""",
        ((project_name or "")[:200] or None, (tenant_name or "")[:200] or None, plugin, project),
    )


def record_removal(store, plugin: str, space: MeegoConfigurationInstallation) -> None:
    """Feishu Project says the plugin is gone from the space. A late observation cannot end a later registration."""
    with store._conn() as conn, conn.transaction():
        removed = conn.execute(
            """UPDATE product.meego_spaces SET disabled_at = now(), disabled_by = 'uninstalled'
               WHERE plugin_id = %s AND project_key = %s AND disabled_at IS NULL AND enabled_at IS NOT DISTINCT FROM %s
               RETURNING ppap_tenant_key""",
            (plugin, space.project_key, getattr(space, "enabled_at", None)),
        ).fetchone()
        if removed:
            conn.execute(
                "INSERT INTO product.meego_space_changes (plugin_id, project_key, ppap_tenant_key, action) VALUES (%s, %s, %s, 'uninstalled')",
                (plugin, space.project_key, removed[0]),
            )


def verify(client: MeegoClient, space: MeegoConfigurationInstallation, admin: str) -> dict[str, str]:
    """Feishu Project confirms the installation, the administrator and the types the registration names; the names of
    those types, by key."""
    if not client.settings.tenant_allowed(space.ppap_tenant_key):
        raise SpaceError("enterprise_not_allowed")
    if not client.plugin_secret:
        raise SpaceError("unknown_plugin")
    if not client.installed(space):
        raise SpaceError("installation_mismatch")
    client.user(admin, allowed_statuses=("activated",))
    if not space.work_item_type_keys:
        return {}
    _, available = MeegoConfiguration(client, admin, space.project_key).space()
    if not space.work_item_type_keys.issubset({kind["key"] for kind in available}):
        raise SpaceError("invalid_work_item_type")
    return {kind["key"]: str(kind.get("name") or kind["key"])[:100] for kind in available if kind["key"] in space.work_item_type_keys}


def _lock(conn, plugin: str) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("meego-space:" + plugin,))


def register(store, plugin: str, space: MeegoConfigurationInstallation, author: Author, *, project_name: str | None, tenant_name: str | None, type_names: dict[str, str] | None = None) -> None:
    """Register a space for its enterprise, from now on. Earlier approvals in the space are never revived."""
    with store._conn() as conn, conn.transaction():
        _lock(conn, plugin)
        rows = conn.execute(
            "SELECT project_key, meego_tenant_key, ppap_tenant_key, disabled_at IS NULL FROM product.meego_spaces WHERE plugin_id = %s",
            (plugin,),
        ).fetchall()
        for project, tenant, payer, served in rows:
            if project == space.project_key and served:
                raise SpaceError("space_already_registered")
            if project == space.project_key and tenant != space.meego_tenant_key:
                raise SpaceError("installation_conflict")
            if served and tenant == space.meego_tenant_key and payer != space.ppap_tenant_key:
                raise SpaceError("installation_conflict")
        if conn.execute(
            "SELECT 1 FROM product.meego_approvals WHERE plugin_id = %s AND project_key = %s AND withdrawn_at IS NULL LIMIT 1",
            (plugin, space.project_key),
        ).fetchone():
            raise SpaceError("prior_approvals_present")
        types = sorted(space.work_item_type_keys)
        conn.execute(
            f"""INSERT INTO product.meego_spaces ({COLUMNS})
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now(), NULL, NULL)
                ON CONFLICT (plugin_id, project_key) DO UPDATE SET ppap_tenant_key = EXCLUDED.ppap_tenant_key,
                  work_item_type_keys = EXCLUDED.work_item_type_keys, work_item_type_names = EXCLUDED.work_item_type_names, enabled_at = EXCLUDED.enabled_at, disabled_at = NULL, disabled_by = NULL,
                  direct_points = false, points_changed_by = NULL, points_changed_at = NULL,
                  project_name = COALESCE(EXCLUDED.project_name, product.meego_spaces.project_name),
                  meego_tenant_name = COALESCE(EXCLUDED.meego_tenant_name, product.meego_spaces.meego_tenant_name)""",
            (
                plugin,
                space.project_key,
                space.meego_tenant_key,
                space.ppap_tenant_key,
                Jsonb(types),
                Jsonb(type_names or {}),
                (project_name or "")[:200] or None,
                (tenant_name or "")[:200] or None,
            ),
        )
        _record(conn, plugin, space.project_key, space.ppap_tenant_key, "registered", author, types, type_names or {})


def unfinished(conn, plugin: str, project: str) -> dict:
    """What keeps a space from being disabled: submissions not yet finished there and approvals in force."""
    submissions = conn.execute(
        """SELECT count(*) FROM product.meego_submissions s
           WHERE s.plugin_id = %s AND split_part(s.object_ref, '/', 1) = %s
             AND (s.state IN ('preparing', 'waiting') OR (s.state = 'accepted' AND EXISTS (
                   SELECT 1 FROM product.audit_rounds r WHERE r.id = s.round_id AND r.execution IN ('queued', 'running'))))""",
        (plugin, project),
    ).fetchone()[0]
    writebacks = conn.execute(
        """SELECT count(*) FROM engine.jobs j
           JOIN product.meego_submissions s ON s.round_id::text = j.payload->>'round_id' AND s.state = 'accepted'
           WHERE j.kind = 'meego_writeback' AND j.status IN ('queued', 'leased')
             AND s.plugin_id = %s AND split_part(j.payload->>'object_ref', '/', 1) = %s""",
        (plugin, project),
    ).fetchone()[0]
    approvals = conn.execute(
        "SELECT count(*) FROM product.meego_approvals WHERE plugin_id = %s AND project_key = %s AND withdrawn_at IS NULL",
        (plugin, project),
    ).fetchone()[0]
    return {"submissions": int(submissions), "writebacks": int(writebacks), "approvals": int(approvals)}


def disable(store, plugin: str, project: str, author: Author) -> str:
    """Stop serving a space. Refused while work there is unfinished or an approval is in force."""
    with store._conn() as conn, conn.transaction():
        _lock(conn, plugin)
        row = conn.execute(
            "SELECT ppap_tenant_key FROM product.meego_spaces WHERE plugin_id = %s AND project_key = %s AND disabled_at IS NULL FOR UPDATE",
            (plugin, project),
        ).fetchone()
        if row is None:
            raise SpaceError("space_not_registered")
        left = unfinished(conn, plugin, project)
        if any(left.values()):
            raise SpaceError("space_work_unfinished", **left)
        conn.execute(
            "UPDATE product.meego_spaces SET disabled_at = now(), disabled_by = 'operator' WHERE plugin_id = %s AND project_key = %s",
            (plugin, project),
        )
        _record(conn, plugin, project, row[0], "disabled", author, None, None)
        return row[0]


def _record(conn, plugin: str, project: str, payer: str, action: str, author: Author, types: list[str] | None, type_names: dict[str, str] | None) -> None:
    conn.execute(
        """INSERT INTO product.meego_space_changes
             (plugin_id, project_key, ppap_tenant_key, action, work_item_type_keys, work_item_type_names, author_name, author_tenant_key, author_subject)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (
            plugin,
            project,
            payer,
            action,
            None if types is None else Jsonb(types),
            None if type_names is None else Jsonb(type_names),
            author.name[:200] or "运营人员",
            author.tenant_key,
            author.subject,
        ),
    )


def changes(conn, tenant_key: str | None = None) -> list[dict]:
    """Registrations, disablings and uninstalls, newest first, with the space's names as kept now."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """SELECT c.id, c.plugin_id, c.project_key, c.ppap_tenant_key, c.action, c.work_item_type_keys, c.work_item_type_names, c.author_name, c.created_at,
                      s.project_name, s.meego_tenant_name
               FROM product.meego_space_changes c
               LEFT JOIN product.meego_spaces s ON s.plugin_id = c.plugin_id AND s.project_key = c.project_key
               WHERE %s::text IS NULL OR c.ppap_tenant_key = %s
               ORDER BY c.created_at DESC, c.id DESC LIMIT 500""",
            (tenant_key, tenant_key),
        )
        return cur.fetchall()
