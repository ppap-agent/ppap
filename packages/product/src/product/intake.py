"""Pause or resume intake from a release, without the back office (deploy/tke/README.md 发布 SOP).

Run in an API container: `python -m product.intake status|pause|resume [--wait MINUTES]`; it prints one JSON line.

- `pause` writes the revision that pauses intake, by the system author 部署; with `--wait` it then waits until no
  accepted work is unfinished and every reporting instance has loaded the current revision.
- `resume` writes the revision that resumes intake, under the back office's gate (`runtime_config.intake_gate`): every
  reporting instance has loaded the current revision; with `--wait` it waits for that first. It lifts only a pause a
  release set: intake paused in the back office (`paused_by_someone_else`, with who paused it) stays for whoever paused
  it to resume.
- Nothing to change (already paused, already open) writes nothing. A revision someone else stored meanwhile refuses the
  write (`config_revision_conflict`): read `status` again and decide. The exit status is 0 only when the request holds:
  for `pause`, once intake is paused and drained; for `resume`, once intake is open.
"""

from __future__ import annotations

import argparse
import json
import sys
import time

import psycopg

from product import runtime_config as rc
from product.db import connect
from product.settings import Settings

POLL_SECONDS = 15


def status(conn) -> dict:
    found = rc.current(conn)
    reporting = [row for row in rc.loads(conn) if row["reporting"]]
    return {
        "revision": found.id if found else None,
        "paused": found is not None and found.values.get(rc.INTAKE_PAUSED) == "true",
        "unfinished": rc.unfinished_work(conn),
        "instances": len(reporting),
        "behind": sum(1 for row in reporting if found is None or row["revision"] != found.id),
    }


def _settled(state: dict) -> bool:
    """Paused and drained: nothing accepted is still running, and every instance runs the pausing revision."""
    return state["paused"] and not state["unfinished"] and not state["behind"]


def _drained(conn) -> dict:
    """The status once acceptances that read intake open before the pause have committed and count as unfinished, as
    the back office checks again before a switch."""
    with conn.transaction():
        rc.lock_intake(conn)
        return status(conn)


def _pause(conn) -> rc.Revision | None:
    """The revision that paused intake as it is now: the newest one that set it paused."""
    for found in rc.history(conn):
        if any(change["name"] == rc.INTAKE_PAUSED and change["after"] == "true" for change in found.changes):
            return found
    return None


def _write(conn, paused: bool) -> dict:
    """The revision that sets intake as asked, or nothing when it already is; refused as the back office refuses it."""
    found = rc.current(conn)
    if found is None:
        return {"error": "config_revision_missing"}
    if (found.values.get(rc.INTAKE_PAUSED) == "true") == paused:
        return {"written": False}
    if not paused:
        pause = _pause(conn)
        if pause is None or pause.author_tenant_key is not None or pause.author_name != rc.DEPLOYED_BY:
            return {"error": "paused_by_someone_else", "paused_by": pause.author_name if pause else None}
    values = {**found.values, rc.INTAKE_PAUSED: "true" if paused else "false"}
    refused = rc.intake_gate(conn, found, values, switching=False)
    if refused is not None:
        return refused
    try:
        stored = rc.write(conn, found, values, found.secrets, author=(rc.DEPLOYED_BY, None, None))
    except rc.ConfigError as error:
        return {"error": error.code}
    except psycopg.Error as error:
        return {"error": "database_error", "kind": type(error).__name__}
    return {"written": True, "revision": stored.id}


def run(conn, action: str, wait_seconds: float, *, poll_seconds: float = POLL_SECONDS) -> tuple[bool, dict]:
    deadline = time.monotonic() + wait_seconds
    if action == "status":
        return True, status(conn)
    paused = action == "pause"
    while True:
        result = _write(conn, paused)
        # Resuming waits for the instances; nothing else is worth waiting for.
        if result.get("error") != "instances_not_current" or time.monotonic() >= deadline:
            break
        time.sleep(poll_seconds)
    if "error" in result:
        return False, {**result, **status(conn)}
    state = _drained(conn) if paused else status(conn)
    # Waits while paused and not yet drained; intake resumed meanwhile by someone else ends the wait.
    while paused and state["paused"] and not _settled(state) and time.monotonic() < deadline:
        time.sleep(poll_seconds)
        state = _drained(conn)
    return (_settled(state) if paused else not state["paused"]), {**result, **state}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("status", "pause", "resume"))
    parser.add_argument("--wait", type=float, default=0, metavar="MINUTES", help="how long pause waits to drain, or resume waits for the instances")
    args = parser.parse_args()
    # A process started by `kubectl exec` has only the deployment's environment: the revision supplies the rest.
    rc.load_for_job("api")
    with connect(Settings(), "api") as conn:
        held, answer = run(conn, args.action, args.wait * 60)
    print(json.dumps(answer, ensure_ascii=False))
    sys.exit(0 if held else 1)


if __name__ == "__main__":
    main()
