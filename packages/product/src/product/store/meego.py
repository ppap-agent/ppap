"""Meego plugin host: identity bindings and Bearer host sessions.

Everyone acts with their Feishu Project identity. A binding ties one Feishu Project person (plugin,
Feishu Project tenant, user_key) to their member identity in the enterprise the space is registered to. Host
sessions are ordinary product.sessions rows with channel 'meego'; they are accepted only as Bearer tokens and stop
working when the binding is revoked.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from psycopg.rows import dict_row

from product.identity import PROVIDER_MEEGO, Principal, Session, new_token, token_hash

HOST_SESSION_TTL = timedelta(hours=2)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MeegoStore:
    def __init__(self, product):
        self.product = product

    @contextmanager
    def connection(self):
        with self.product._conn() as conn:
            conn.row_factory = dict_row
            with conn.transaction():
                yield conn

    def record_entry_attempt(self, plugin_id: str, meego_tenant_key: str, user_key: str) -> None:
        """Someone opened the plugin in a Feishu Project tenant with no registered space."""
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO product.meego_entry_attempts (plugin_id, meego_tenant_key, user_key) VALUES (%s, %s, %s)
                   ON CONFLICT (plugin_id, meego_tenant_key, user_key) DO UPDATE SET last_at = clock_timestamp()""",
                (plugin_id[:128], meego_tenant_key[:128], user_key[:128]),
            )

    # Bindings and host sessions -----------------------------------------

    def member_binding(self, principal: Principal, plugin_id: str, meego_tenant_key: str, user_key: str, meego_name: str) -> dict:
        """The person's binding as a member of the enterprise the space is registered to.

        A binding made any other way, through a connected PPAP account or into another enterprise (the registration
        moved), is revoked with its sessions first, so the person continues in the registered enterprise only.
        """
        identity = (plugin_id, meego_tenant_key, user_key)
        with self.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("meego-binding:" + ":".join(identity),))
            stale = conn.execute(
                """UPDATE product.meego_bindings SET revoked_at=now()
                   WHERE plugin_id=%s AND meego_tenant_key=%s AND user_key=%s AND revoked_at IS NULL
                     AND (provider_authorization_id IS NOT NULL OR user_id<>%s OR tenant_id<>%s) RETURNING id""",
                (*identity, principal.user_id, principal.tenant_id),
            ).fetchall()
            for old in stale:
                conn.execute("UPDATE product.sessions SET revoked_at=now() WHERE meego_binding_id=%s AND revoked_at IS NULL", (old["id"],))
            conn.execute(
                """INSERT INTO product.meego_bindings (id, plugin_id, meego_tenant_key, user_key, meego_name, user_id, tenant_id)
                   VALUES (%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (plugin_id, meego_tenant_key, user_key) WHERE revoked_at IS NULL
                   DO UPDATE SET meego_name=EXCLUDED.meego_name WHERE product.meego_bindings.meego_name IS DISTINCT FROM EXCLUDED.meego_name""",
                (str(uuid.uuid4()), *identity, meego_name[:200], principal.user_id, principal.tenant_id),
            )
            return conn.execute(
                "SELECT * FROM product.meego_bindings WHERE plugin_id=%s AND meego_tenant_key=%s AND user_key=%s AND revoked_at IS NULL",
                identity,
            ).fetchone()

    def create_host_session(self, binding: dict) -> tuple[str, datetime]:
        raw = new_token()
        expires_at = _now() + HOST_SESSION_TTL
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO product.sessions (token_hash, user_id, tenant_id, expires_at, channel, meego_binding_id)
                   SELECT %s, b.user_id, b.tenant_id, %s, 'meego', b.id
                   FROM product.meego_bindings b WHERE b.id=%s AND b.revoked_at IS NULL AND b.provider_authorization_id IS NULL""",
                (token_hash(raw), expires_at, binding["id"]),
            )
        return raw, expires_at

    def load_host_session(self, raw: str) -> tuple[Session, dict] | None:
        with self.connection() as conn:
            row = conn.execute(
                """SELECT s.user_id, s.tenant_id, s.expires_at, s.created_at, i.provider, i.app_id, i.tenant_key, i.subject, m.role, i.display_name,
                          b.id AS binding_id, b.user_key, b.meego_tenant_key, b.plugin_id, b.meego_name
                   FROM product.sessions s
                   JOIN product.meego_bindings b ON b.id=s.meego_binding_id AND b.revoked_at IS NULL AND b.provider_authorization_id IS NULL
                        AND b.user_id=s.user_id AND b.tenant_id=s.tenant_id
                   JOIN product.tenants t ON t.id=s.tenant_id
                   JOIN product.identities i ON i.user_id=s.user_id AND i.tenant_key=t.external_key
                        AND i.provider=%s AND i.app_id=b.plugin_id AND i.subject=b.user_key
                   JOIN product.memberships m ON m.user_id=s.user_id AND m.tenant_id=s.tenant_id
                   WHERE s.token_hash=%s AND s.channel='meego' AND s.revoked_at IS NULL AND s.expires_at > now()
                     AND s.provider_authorization_id IS NULL
                   LIMIT 1""",
                (PROVIDER_MEEGO, token_hash(raw)),
            ).fetchone()
        if not row:
            return None
        principal = Principal(str(row["user_id"]), str(row["tenant_id"]), row["provider"], row["app_id"], row["tenant_key"], row["subject"], row["role"], row["display_name"])
        session = Session(principal, row["expires_at"])
        binding = {
            "id": str(row["binding_id"]),
            "created_at": row["created_at"],
            "user_key": row["user_key"],
            "meego_tenant_key": row["meego_tenant_key"],
            "plugin_id": row["plugin_id"],
            "meego_name": row["meego_name"],
        }
        return session, binding
