"""Finalize a decision against the observations and scan scope of its clause."""

from typing import Any

DEFAULT_NG_COLLECTION_TOPN = 5


class ClauseScope:
    """Observations for one clause, independent of its carrier and reader."""

    def __init__(self) -> None:
        self._collect_ng_enabled = False
        self._collect_ng_topn = DEFAULT_NG_COLLECTION_TOPN
        self._collected_ng_messages: list[str] = []
        self._collected_ng_seen: set[str] = set()
        self._execution_count = 0
        self._quantifier: str | None = None
        self._scope_marked_complete = False
        self._scans_finished = 0
        self._scans_partial = 0
        self._scan_counts: list[tuple[int, bool]] = []
        self._witness = False
        self._unreadable_cell_read = False
        self._unresolved: list[str] = []
        self._unresolved_seen: set[str] = set()
        self._questions: list[dict[str, Any]] = []
        self._empty_scope: tuple[str, str] | None = None

    @property
    def collect_ng_enabled(self) -> bool:
        return self._collect_ng_enabled

    @property
    def collect_ng_topn(self) -> int:
        return self._collect_ng_topn

    @property
    def collected_ng_messages(self) -> list[str]:
        return list(self._collected_ng_messages)

    @property
    def execution_count(self) -> int:
        return self._execution_count

    def record_execution(self) -> None:
        self._execution_count += 1

    def note_unreadable_cell(self) -> None:
        """Record a selected unreadable value, separate from an incomplete search."""
        self._unreadable_cell_read = True
        self.note_unresolved("单元格内容无法读取，不能当成已知值")

    def has_unreadable_cells(self) -> bool:
        return self._unreadable_cell_read

    def require_all(self) -> None:
        """PASS needs the whole required range and every necessary judgment."""
        self._quantifier = "all"

    def require_one(self) -> None:
        """One valid witness can PASS. That is not a full scan."""
        self._quantifier = "one"

    @property
    def quantifier(self) -> str | None:
        return self._quantifier

    def mark_scope_complete(self) -> None:
        self._scope_marked_complete = True
        self.record_execution()

    def note_scan_finished(self, finished: bool) -> None:
        if finished:
            self._scans_finished += 1
            return
        self._scans_partial += 1
        self.note_unresolved("扫描未完成，未扫描部分不能当成已检查")

    def note_scan(self, *, yielded: int, finished: bool) -> None:
        """Record one row scan. A finished scan of no rows is an empty range."""
        self._scan_counts.append((yielded, finished))
        self.note_scan_finished(finished)

    def finished_scans_yielded_nothing(self) -> bool:
        if not self._scan_counts or any(not finished for _yielded, finished in self._scan_counts):
            return False
        return all(yielded == 0 for yielded, _finished in self._scan_counts)

    def has_scanned_row(self) -> bool:
        """A yielded row means the range was not empty, even without an assertion."""
        return any(yielded > 0 for yielded, _finished in self._scan_counts)

    def finished_scan_scope(self) -> dict[str, int] | None:
        """Rows from one finished scan. Another scan may overlap, so the counts cannot be added."""
        if len(self._scan_counts) != 1 or not self._scan_counts[0][1]:
            return None
        total = self._scan_counts[0][0]
        return {"total": total, "checked": total, "unknown": 0}

    def empty_range_confirmed(self) -> bool:
        """No yielded row and no unfinished scan. No scan at all is still an explicit empty declaration."""
        return not self.has_scanned_row() and all(finished for _yielded, finished in self._scan_counts)

    def scope_is_complete(self) -> bool:
        if self._scans_partial:
            return False
        if self._scope_marked_complete:
            return True
        return self._scans_finished > 0

    def has_partial_scan(self) -> bool:
        return self._scans_partial > 0

    def mark_witness(self) -> None:
        self._witness = True
        self.record_execution()

    def has_witness(self) -> bool:
        return self._witness

    def note_unresolved(self, message: str) -> None:
        text = str(message or "").strip()
        if not text or text in self._unresolved_seen:
            return
        self._unresolved_seen.add(text)
        self._unresolved.append(text)

    def has_unresolved(self, message: str | None = None) -> bool:
        return message in self._unresolved if message is not None else bool(self._unresolved)

    def unresolved_summary(self) -> str:
        if not self._unresolved:
            return ""
        total = len(self._unresolved)
        topn = self._collect_ng_topn if self._collect_ng_topn > 0 else DEFAULT_NG_COLLECTION_TOPN
        shown = "；".join(self._unresolved[:topn])
        text = f"未解问题：{shown}"
        if total > topn:
            text += f"（其余{total - topn}条省略）"
        return text

    def add_question(self, question_id: str, question: str, candidates: tuple[tuple[str, str, str], ...] | list[tuple[str, str, str]], *, sources: list[dict[str, Any]]) -> None:
        """Record one user interpretation. This does not choose an answer or allow PASS."""
        qid = str(question_id or "").strip()
        text = str(question or "").strip()
        if not qid or not text:
            raise ValueError("问题需要编号和内容")
        parsed: list[dict[str, str]] = []
        seen: set[str] = set()
        for candidate in candidates:
            if len(candidate) != 3:
                raise ValueError("每个候选需要编号、名称和解释")
            cid, label, explanation = (str(part or "").strip() for part in candidate)
            if not cid or not label or not explanation or cid in seen:
                raise ValueError("候选编号、名称和解释都不能为空，且编号不能重复")
            seen.add(cid)
            parsed.append({"id": cid, "label": label, "explanation": explanation})
        if len(parsed) < 2:
            raise ValueError("待确认解释至少需要两个候选")
        current = next((item for item in self._questions if item["id"] == qid), None)
        if current is not None:
            if current["question"] != text or current["candidates"] != parsed:
                raise ValueError("同一问题的含义不一致")
            return
        self._questions.append({"id": qid, "question": text, "candidates": parsed, "sources": sources})
        self.note_unresolved(text)

    def questions(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._questions)

    def record_empty_scope(self, status: str, basis: str) -> None:
        """Keep an explicit empty-range result. This does not count as an assertion."""
        normalized = str(status or "").strip().upper()
        text = str(basis or "").strip()
        if normalized not in {"PASS", "NA", "UNABLE"} or not text:
            raise ValueError("空范围需要明确状态和非空依据")
        self._empty_scope = (normalized, text)

    def empty_scope(self) -> tuple[str, str] | None:
        return self._empty_scope

    def record_ng(self, message: str) -> None:
        if not self._collect_ng_enabled:
            return
        text = str(message or "").strip()
        if not text or text in self._collected_ng_seen:
            return
        self._collected_ng_seen.add(text)
        self._collected_ng_messages.append(text)

    def has_collected_ng(self) -> bool:
        return bool(self._collected_ng_messages)

    def build_ng_summary(self, existing: str | None = None) -> str:
        merged_messages: list[str] = []
        seen: set[str] = set()

        def _append(message: str | None) -> None:
            text = str(message or "").strip()
            if not text or text in seen:
                return
            seen.add(text)
            merged_messages.append(text)

        _append(existing)
        for item in self._collected_ng_messages:
            _append(item)

        total = len(merged_messages)
        if total == 0:
            return ""

        topn = self._collect_ng_topn if self._collect_ng_topn > 0 else DEFAULT_NG_COLLECTION_TOPN
        numbered = [f"{index}) {message}" for index, message in enumerate(merged_messages[:topn], start=1)]
        summary = f"检测到{total}条不合规：" + "；".join(numbered)
        if total > topn:
            summary += f"（其余{total - topn}条省略）"
        return summary

    def enable_ng_collection(self, topn: int) -> None:
        self._collect_ng_enabled = True
        self._collect_ng_topn = topn if isinstance(topn, int) and topn > 0 else DEFAULT_NG_COLLECTION_TOPN
        self._collected_ng_messages.clear()
        self._collected_ng_seen.clear()
        self._execution_count = 0
        self._quantifier = None
        self._scope_marked_complete = False
        self._scans_finished = 0
        self._scans_partial = 0
        self._scan_counts.clear()
        self._witness = False
        self._unreadable_cell_read = False
        self._unresolved.clear()
        self._unresolved_seen.clear()
        self._questions.clear()
        self._empty_scope = None


def finalize_clause(*, status: str, message: str, ctx: ClauseScope, bound: bool = True) -> tuple[str, str]:
    """Preserve established findings and require a completed, evidenced check for PASS."""
    status, message = (status or "").upper(), str(message or "")
    if ctx.has_collected_ng():
        summary = ctx.build_ng_summary()
        if status == "ERR":
            if bound and summary and summary not in message:
                message = f"{message}；{summary}" if message.strip() else summary
        elif status == "PASS":
            status, message = "NG", summary
        elif status == "NG":
            text = message.strip()
            if text and text not in summary and summary not in text:
                summary = ctx.build_ng_summary(existing=text)
            message = summary or text
        elif status == "UNABLE" or (bound and status == "NA"):
            status, message = "NG", ctx.build_ng_summary(existing=message.strip() or None)
    elif bound and status == "PASS" and not ctx.questions():
        empty = ctx.empty_scope()
        if ctx.finished_scans_yielded_nothing() and (empty or ctx.quantifier != "one"):
            status, message = empty or ("ERR", "空范围不能判为通过。")
        elif ctx.execution_count == 0:
            if ctx.has_scanned_row():
                status, message = "ERR", "已经扫到数据行，不能按空范围通过。" if empty else "零断言不能判为通过。"
            elif empty:
                status, message = empty
            else:
                status, message = "ERR", "零断言不能判为通过。" if message.strip() else "空结果不能判为通过。"
    return _apply_scope(status, message, ctx, bound)


def unchecked_empty_pass(ctx: ClauseScope) -> bool:
    """A PASS whose row scans all came back empty and that asserted nothing else checked nothing.
    A clause whose empty range passes says so with record_empty_scope."""
    return ctx.finished_scans_yielded_nothing() and ctx.execution_count == 0 and ctx.empty_scope() is None


def _apply_scope(status: str, message: str, ctx: ClauseScope, bound: bool) -> tuple[str, str]:
    if not bound:
        if status == "PASS" and ctx.has_unreadable_cells():
            return "UNABLE", _scope_text("单元格证据尚不能确认，不能据此作业务判断。", ctx)
        if status == "PASS" and unchecked_empty_pass(ctx):
            return "UNABLE", "没有读到任何可检查的数据行，不能判为通过。"
        return status, message

    if status == "NA" and ctx.questions():
        return "UNABLE", _scope_text("含义未确认，不能判为不适用。", ctx)
    if status == "PASS" and ctx.quantifier == "all":
        if not ctx.scope_is_complete():
            empty_scope = ctx.empty_scope()
            if empty_scope is not None and empty_scope[0] == "PASS" and ctx.empty_range_confirmed() and not ctx.questions() and not ctx.has_unresolved():
                return "PASS", empty_scope[1]
            return "UNABLE", _scope_text("范围不完整，不能判为通过。", ctx)
        if ctx.has_unresolved():
            return "UNABLE", _scope_text("仍有未解问题，不能判为通过。", ctx)
    elif status == "PASS" and ctx.quantifier == "one":
        if ctx.questions():
            return "UNABLE", _scope_text("含义未确认，不能判为通过。", ctx)
        if not ctx.has_witness():
            empty_scope = ctx.empty_scope()
            if empty_scope is not None and empty_scope[0] == "PASS" and ctx.empty_range_confirmed() and not ctx.has_unresolved():
                return "PASS", empty_scope[1]
            return "UNABLE", _scope_text("没有有效见证，不能判为通过。", ctx)
        if not ctx.scope_is_complete() and "未完成全量扫描" not in message:
            message = f"{message}；未完成全量扫描。" if message else "未完成全量扫描。"
    elif status == "PASS" and ctx.quantifier is None and ctx.has_partial_scan():
        return "UNABLE", _scope_text("范围不完整，不能判为通过。", ctx)
    elif status == "PASS" and ctx.quantifier is None and ctx.has_unresolved():
        return "UNABLE", _scope_text("仍有未解问题，不能判为通过。", ctx)
    if status in {"NG", "UNABLE", "NA", "ERR"} and ctx.has_unresolved():
        return status, _append_unresolved(message, ctx)
    if status == "PASS" and ctx.quantifier == "one":
        return status, _append_unresolved(message, ctx)
    return status, message


def _scope_text(basis: str, ctx: ClauseScope) -> str:
    extra = ctx.unresolved_summary()
    if not extra or extra in basis:
        return basis
    return f"{basis}{extra}"


def _append_unresolved(message: str, ctx: ClauseScope) -> str:
    extra = ctx.unresolved_summary()
    if not extra or extra in message:
        return message
    return f"{message}；{extra}" if message else extra
