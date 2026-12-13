"""Every enterprise's accepted work that still runs, one row per piece the model switch waits for (#420).

The rows are `runtime_config.UNFINISHED_WORK`, so the configuration page's count is their number. Files and initiators
are named as the enterprise's own pages name them. Nothing here writes.
"""

from __future__ import annotations

from datetime import datetime

from product import runtime_config as rc


def operator_running(conn, app_id: str | None, as_of: datetime) -> dict:
    rows = conn.execute(
        rc.UNFINISHED_WORK
        + """
        SELECT w.kind, w.id::text, t.external_key, w.queued, w.deep_mode, w.created_at,
               COALESCE(NULLIF(person.display_name, ''), '发起人信息不可用'),
               CASE WHEN w.round_id IS NULL THEN NULL
                    WHEN EXISTS (SELECT 1 FROM product.meego_submissions m WHERE m.round_id = w.round_id AND m.state = 'accepted') THEN 'meego'
                    ELSE 'other' END,
               COALESCE((SELECT array_agg(fv.original_filename ORDER BY fv.original_filename) FROM product.round_inputs i
                         JOIN product.file_versions fv ON fv.id = i.file_version_id WHERE i.round_id = w.round_id AND i.role = 'target'),
                        (SELECT ARRAY[fv.original_filename] FROM product.file_versions fv WHERE fv.id = w.file_version_id AND fv.tenant_id = w.tenant_id),
                        '{}')
        FROM work w JOIN product.tenants t ON t.id = w.tenant_id
        LEFT JOIN LATERAL (SELECT i.display_name FROM product.identities i
            WHERE i.user_id = w.user_id AND i.provider = t.provider AND (%(app)s::text IS NULL OR i.app_id = %(app)s) AND i.tenant_key = t.external_key
            ORDER BY i.created_at, i.id LIMIT 1) person ON true
        ORDER BY w.created_at, w.id""",
        {"app": app_id},
    ).fetchall()
    items = [
        {
            "id": row[1],
            "kind": row[0],
            "tenant_key": row[2],
            "state": "queued" if row[3] else "running",
            "deep_mode": bool(row[4]),
            "accepted_at": row[5].isoformat(),
            "initiator": row[6],
            "channel": row[7],
            "files": list(row[8]),
        }
        for row in rows
    ]
    return {"as_of": as_of.isoformat(), "items": items}
