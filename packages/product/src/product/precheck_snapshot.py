"""Read a task precheck and freeze it with acceptance for later read-only views."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from product.precheck import OriginalReader, precheck_task, run_task_content_precheck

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


def compute_precheck(task: dict, read: OriginalReader, *, progress: Callable[[int, int], None] | None = None) -> dict[str, Any]:
    """Run against immutable originals already authorized and staged by the worker."""
    content = run_task_content_precheck(task, read, progress=progress)
    return {
        "generated_at": datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M"),
        "recognition": cover_recognition(task),
        "precheck": precheck_task(task, content, read=read),
    }
