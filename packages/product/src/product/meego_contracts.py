"""Manage direct enterprise points and annual coverage from the controlled API environment. Read one JSON object from stdin.

List by tenant_key. Grant an explicit registered plugin, Meego tenant, project and work item type for
[starts_at, ends_at). Withdraw by ID. Each change names the responsible operator (tenant_key:open_id).
Execution access is controlled by the deployment, not by the operator label supplied for the audit trail.
"""

import argparse
import json
import sys
import uuid
from typing import Annotated

from psycopg.rows import dict_row
from pydantic import AwareDatetime, BaseModel, StrictBool, StringConstraints, ValidationError

from product.meego_spaces import registrations
from product.store.meego_approvals import CONTRACT_STATE, Space, direct_points, lock_space
from product.store.meego_submissions import close_draft

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


class Listing(BaseModel, extra="forbid"):
    tenant_key: Name


class DirectPoints(Listing):
    plugin_id: Name
    meego_tenant_key: Name
    project_key: Name
    enabled: StrictBool
    operator: Name


class Grant(Listing):
    plugin_id: Name
    meego_tenant_key: Name
    project_key: Name
    work_item_type_key: Name
    contract_ref: Name
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    operator: Name


class Withdraw(Listing):
    id: uuid.UUID
    operator: Name


def _direct(conn, tenant_id: str, request: DirectPoints) -> dict:
    space = Space(tenant_id, request.plugin_id, request.meego_tenant_key, request.project_key)
    lock_space(conn, space)
    record = (request.plugin_id, request.meego_tenant_key, request.project_key, request.tenant_key)
    current = conn.execute(
        """SELECT direct_points FROM product.meego_spaces WHERE plugin_id=%s AND meego_tenant_key=%s
           AND project_key=%s AND ppap_tenant_key=%s AND disabled_at IS NULL FOR UPDATE""",
        record,
    ).fetchone()
    if current is None:
        raise ValueError("unregistered_space")
    if current[0] == request.enabled:
        return {"direct_points": current[0]}
    if (
        request.enabled
        and conn.execute(
            """SELECT 1 FROM product.meego_annual_contracts WHERE tenant_id=%s AND plugin_id=%s
           AND meego_tenant_key=%s AND project_key=%s AND withdrawn_at IS NULL AND ends_at > statement_timestamp()""",
            space.key,
        ).fetchone()
    ):
        raise ValueError("contract_overlap")
    conn.execute(
        """UPDATE product.meego_spaces SET direct_points=%s, points_changed_by=%s, points_changed_at=now()
           WHERE plugin_id=%s AND meego_tenant_key=%s AND project_key=%s AND ppap_tenant_key=%s""",
        (request.enabled, request.operator, *record),
    )
    # Requests awaiting approval were made on different terms. No subsequent approval may charge them.
    rows = conn.execute(
        """UPDATE product.meego_submissions SET state='blocked', reason_code='meego_contract_changed', closed_at=now()
           WHERE tenant_id=%s AND plugin_id=%s AND meego_tenant_key=%s AND split_part(object_ref,'/',1)=%s
             AND state='waiting' RETURNING draft_id""",
        space.key,
    ).fetchall()
    for (draft_id,) in rows:
        close_draft(conn, tenant_id, str(draft_id))
    return {"direct_points": request.enabled}


def _grant(store, conn, tenant_id: str, request: Grant) -> str:
    if request.starts_at >= request.ends_at:
        raise ValueError("invalid_contract_period")
    space = Space(tenant_id, request.plugin_id, request.meego_tenant_key, request.project_key)
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("meego-install:" + request.plugin_id,))
    if not store.settings.tenant_allowed(request.tenant_key) or not any(
        entry.ppap_tenant_key == request.tenant_key and entry.meego_tenant_key == space.meego_tenant_key and entry.project_key == space.project_key and entry.allows_type(request.work_item_type_key)
        for entry in registrations(store, request.plugin_id)
    ):
        raise ValueError("unregistered_contract_scope")
    lock_space(conn, space)
    if direct_points(conn, space):
        raise ValueError("direct_points")
    scope = (*space.key, request.work_item_type_key)
    if not conn.execute(
        """SELECT 1 FROM product.meego_space_settings
           WHERE tenant_id=%s AND plugin_id=%s AND meego_tenant_key=%s AND project_key=%s AND work_item_type_key=%s AND enabled""",
        scope,
    ).fetchone():
        raise ValueError("unconfigured_contract_scope")
    overlap = conn.execute(
        """SELECT id::text, contract_ref, starts_at, ends_at FROM product.meego_annual_contracts
           WHERE tenant_id=%s AND plugin_id=%s AND meego_tenant_key=%s AND project_key=%s AND work_item_type_key=%s
             AND withdrawn_at IS NULL AND ends_at > %s AND starts_at < %s""",
        (*scope, request.starts_at, request.ends_at),
    ).fetchone()
    if overlap:
        if overlap[1:] == (request.contract_ref, request.starts_at, request.ends_at):
            return overlap[0]
        raise ValueError("contract_overlap")
    contract_id = str(uuid.uuid4())
    conn.execute(
        """INSERT INTO product.meego_annual_contracts
               (id, tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, contract_ref, starts_at, ends_at, recorded_by)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (contract_id, *scope, request.contract_ref, request.starts_at, request.ends_at, request.operator),
    )
    return contract_id


def _withdraw(conn, tenant_id: str, request: Withdraw) -> None:
    row = conn.execute(
        "SELECT plugin_id, meego_tenant_key, project_key FROM product.meego_annual_contracts WHERE tenant_id=%s AND id=%s",
        (tenant_id, request.id),
    ).fetchone()
    if not row:
        raise ValueError("unknown_contract")
    lock_space(conn, Space(tenant_id, *row))
    conn.execute(
        """UPDATE product.meego_annual_contracts SET withdrawn_at=clock_timestamp(), withdrawn_by=%s
           WHERE tenant_id=%s AND id=%s AND withdrawn_at IS NULL""",
        (request.operator, tenant_id, request.id),
    )


def manage(store, request: Listing) -> dict:
    if isinstance(request, (Grant, Withdraw, DirectPoints)):
        tenant, _, subject = request.operator.partition(":")
        if not store.settings.platform_operator(tenant, subject):
            raise ValueError("unknown_operator")
    with store._conn() as conn, conn.transaction():
        row = conn.execute("SELECT id::text FROM product.tenants WHERE provider='feishu' AND external_key=%s", (request.tenant_key,)).fetchone()
        if not row:
            raise ValueError("unknown_enterprise")
        tenant_id = row[0]
        if isinstance(request, DirectPoints):
            if request.enabled and not store.settings.tenant_allowed(request.tenant_key):
                raise ValueError("unregistered_space")
            return _direct(conn, tenant_id, request)
        if isinstance(request, Grant):
            return {"id": _grant(store, conn, tenant_id, request)}
        if isinstance(request, Withdraw):
            _withdraw(conn, tenant_id, request)
            return {"id": str(request.id)}
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""SELECT c.id::text, c.plugin_id, c.meego_tenant_key, c.project_key, c.work_item_type_key, c.contract_ref,
                           c.starts_at, c.ends_at, c.recorded_by, c.recorded_at, c.withdrawn_at, c.withdrawn_by, {CONTRACT_STATE} AS status,
                           count(s.round_id) AS rounds, coalesce(sum(s.target_count), 0) AS files
                      FROM product.meego_annual_contracts c LEFT JOIN product.meego_submissions s ON s.annual_contract_id=c.id AND s.tenant_id=c.tenant_id
                     WHERE c.tenant_id=%s GROUP BY c.id ORDER BY c.recorded_at DESC""",
                (tenant_id,),
            )
            contracts = cur.fetchall()
            cur.execute(
                """SELECT plugin_id, meego_tenant_key, project_key, points_changed_at, points_changed_by
                   FROM product.meego_spaces WHERE ppap_tenant_key=%s AND direct_points AND disabled_at IS NULL
                   ORDER BY plugin_id, project_key""",
                (request.tenant_key,),
            )
            return {"tenant_key": request.tenant_key, "contracts": contracts, "direct_spaces": cur.fetchall()}


def main() -> int:
    from product.composition import build_product_store
    from product.runtime_config import service_runtime
    from product.settings import load_settings

    commands: dict[str, type[Listing]] = {"list": Listing, "grant": Grant, "withdraw": Withdraw, "direct": DirectPoints}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=commands)
    args = parser.parse_args()
    try:
        request = commands[args.action].model_validate_json(sys.stdin.read())
        service_runtime()
        result = manage(build_product_store(load_settings(), role="api"), request)
    except ValidationError:
        print("invalid_contract_request", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, default=lambda t: t.isoformat()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
