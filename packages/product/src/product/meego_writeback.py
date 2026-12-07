"""Summarize a finished audit Task as one Meego work-item comment.

The comment states the same per-file conclusions the PPAP web page shows (the
Task's ``audit.conclusion``), so one concept has one definition. It carries the
Round id as its marker, so a reader can tell whether this Round was already
written back before writing again. An unfinished, failed or unknown result is
never presented as passed.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode
from uuid import UUID

from product.store.task_view import PENDING_OUTCOMES

# One vocabulary with the PPAP web app (apps/web/src/audit/status-labels.ts).
CONCLUSION_LABEL = {"PASS": "符合", "NG": "不符合", "UNKNOWN": "待审核"}
# Spaces that created their conclusion field before 2026-11-23 named this option 尚有未确定项.
LEGACY_UNKNOWN_OPTION = "尚有未确定项"


def conclusion_option(options: dict[str, str], conclusion: str) -> tuple[str, str] | None:
    """The field option (label, id) for a conclusion, found by label; an UNKNOWN also finds the space's older option name."""
    labels = [CONCLUSION_LABEL[conclusion], *([LEGACY_UNKNOWN_OPTION] if conclusion == "UNKNOWN" else [])]
    return next(((label, options[label]) for label in labels if options.get(label)), None)


REFERENCE_LABEL = "作为参考资料，未单独审核"


def marker(round_id: str) -> str:
    return f"PPAP 审核轮次 {round_id}"


def task_link(web_url: str, task_id: str) -> str:
    """Open the task in the current edition; the bare site root serves the legacy edition."""
    base = (web_url or "").rstrip("/")
    target = base + "/tasks/" + quote(task_id, safe="")
    return base + "/enter-current?" + urlencode({"return_to": target})


def _selected(task: dict) -> list[dict]:
    return [row for row in task.get("files") or [] if isinstance(row, dict) and row.get("selection") == "selected"]


def writeback_state(task: dict) -> str:
    """``ready`` only when every audited file has a terminal web conclusion."""
    if not isinstance(task, dict) or task.get("state") != "completed" or not task.get("round_id"):
        return "round_incomplete"
    if task.get("execution") == "failed" or task.get("has_execution_error"):
        return "round_has_errors"
    if task.get("execution") != "completed":
        return "round_incomplete"
    audited = 0
    for row in _selected(task):
        audit = row.get("audit")
        if audit is None:
            if not row.get("reference_only") and (row.get("match") or {}).get("state") != "reference":
                return "round_incomplete"
            continue
        if audit.get("execution") == "review_failed":
            return "round_has_errors"
        if audit.get("execution") != "completed" or audit.get("conclusion") not in CONCLUSION_LABEL:
            return "round_incomplete"
        audited += 1
    return "ready" if audited else "round_incomplete"


# Customers read the comment in China; a bare UTC clock reads as the wrong time.
BEIJING = timezone(timedelta(hours=8))


def _clock(raw) -> str:
    stamp = datetime.now(timezone.utc)
    if isinstance(raw, str) and raw:
        try:
            stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            pass
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(BEIJING).strftime("%Y 年 %m 月 %d 日 %H:%M（北京时间）")


def _report_clock(round_started_at: str | None) -> str:
    if not isinstance(round_started_at, str) or not round_started_at:
        raise ValueError("round_start_missing")
    stamp = datetime.fromisoformat(round_started_at.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(BEIJING).strftime("%Y-%m-%d %H%M")


def report_names(filenames: list[str], round_started_at: str | None, round_id: str) -> list[str]:
    """Identify each report by the round UUID and its position in the frozen list.

    Original stem and Beijing time are for the reader; neither identifies a round.
    Keep the identifying suffix intact even when shortening a long file name.
    """
    clock = _report_clock(round_started_at)
    identity = str(UUID(round_id))
    prefix = "PPAP 审核报告 · "
    names = []
    for position, filename in enumerate(filenames, start=1):
        suffix = f" · {clock} · {identity}-{position}.pdf"
        stem = filename.rsplit(".", 1)[0]
        stem = stem.encode()[: 255 - len(prefix.encode()) - len(suffix.encode())].decode("utf-8", "ignore")
        names.append(prefix + stem + suffix)
    return names


def legacy_report_names(filenames: list[str], round_started_at: str | None) -> list[str]:
    """Minute-only attachment names can signal uncertain history, never prove which round wrote it."""
    clock = _report_clock(round_started_at)
    seen: dict[str, int] = {}
    names = []
    for filename in filenames:
        stem = filename.rsplit(".", 1)[0]
        count = seen[stem.casefold()] = seen.get(stem.casefold(), 0) + 1
        names.append(f"PPAP 审核报告 · {stem}{f' · 第 {count} 份' if count > 1 else ''} · {clock}.pdf")
    return names


def summary(task: dict, web_url: str) -> list[str]:
    """The comment states the round's standing as the task view defines it: the confirmed conclusion,
    and which files reached it through confirmed original facts rather than the machine alone."""
    state = writeback_state(task)
    if state != "ready":
        raise ValueError(state)
    lines = [f"PPAP 审核结果（{marker(str(task['round_id']))}）", "审核时间：" + _clock(task.get("round_started_at"))]
    ng = unsure = 0
    for row in _selected(task):
        name = str((row.get("file") or {}).get("original_filename") or "未命名资料")
        audit = row.get("audit")
        if audit is None:
            lines.append(f"{name}：{REFERENCE_LABEL}")
            continue
        outcomes = [check["outcome"] for check in audit["checks"]]
        ng += outcomes.count("NG")
        unsure += sum(outcome in {"UNABLE", "ERR", "uncovered"} for outcome in outcomes)
        confirmed = audit["confirmed_conclusion"]
        pending = sum(outcome in PENDING_OUTCOMES for outcome in outcomes)
        lines.append(
            f"{name}：{CONCLUSION_LABEL[confirmed]}"
            + (f"（另 {pending} 项待审核）" if confirmed in {"PASS", "NG"} and pending else "")
            + ("（依据人工确认的原件事实）" if confirmed != audit["conclusion"] else "")
        )
    lines.append(f"总体：{CONCLUSION_LABEL[task['conclusion']]}；不符合 {ng} 项，尚未确定 {unsure} 项")
    lines.append("查看详情：" + task_link(web_url, str(task["id"])))
    return lines
