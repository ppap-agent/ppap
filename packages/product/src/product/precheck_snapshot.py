"""Read a task precheck and freeze it with acceptance for later read-only views."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from product.precheck import precheck_task, run_task_content_precheck

COVER_FIELDS = ("customer", "project", "model", "part_number", "part")


def cover_recognition(task: dict) -> dict[str, str | None]:
    """Cover values from the frozen recognition (match metadata) of the submitted files, never display corrections.

    Differing values are all listed as the files wrote them; a field no file recognized stays empty. The customer is the
    one the files write, never the task's chosen rule set.
    """
    rows = [row for row in task.get("files", []) if row.get("selection") == "selected" and not row.get("reference_only") and (row.get("match") or {}).get("state") == "matched"]
    cover: dict[str, str | None] = {}
    for field in COVER_FIELDS:
        found = [((row.get("match") or {}).get("metadata") or {}).get(field) for row in rows]
        cover[field] = "、".join(dict.fromkeys(value.strip() for value in found if isinstance(value, str) and value.strip())) or None
    return cover


def _original(store, principal):
    """Bytes of a task row's original, read through the tenant and object authorization of ``principal``."""

    originals: dict[str, bytes] = {}

    def read(row: dict) -> bytes:
        file = row["file"]
        if file["id"] not in originals:
            originals[file["id"]] = store.version_bytes(store.read_file_version(principal, file["file_id"], file["id"]))
        return originals[file["id"]]

    return read


def current_precheck(store, principal, task: dict, *, include_content: bool = True) -> dict[str, Any]:
    """Current precheck with its generation time and cover recognition, optionally limited to file checks."""
    read = _original(store, principal)
    return {
        "generated_at": datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M"),
        "recognition": cover_recognition(task),
        # Same-name copies are compared cell by cell from their originals (R-03 evidence).
        "precheck": precheck_task(task, run_task_content_precheck(task, read) if include_content else None, read=read),
    }
