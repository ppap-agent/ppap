"""Scoped reader observations for one clause invocation."""

from typing import Any


class ClauseScope:
    """Observations for one clause, independent of its carrier and reader."""

    def __init__(self) -> None:
        self._execution_count = 0
        self._scan_counts: list[tuple[int, bool]] = []
        self._unreadable_cell_read = False
        self._unresolved: list[str] = []
        self._unresolved_seen: set[str] = set()
        self._questions: list[dict[str, Any]] = []

    @property
    def execution_count(self) -> int:
        return self._execution_count

    def record_execution(self) -> None:
        self._execution_count += 1

    def note_unreadable_cell(self) -> None:
        """Record a selected unreadable value, separate from an incomplete search."""
        self._unreadable_cell_read = True
        self.note_unresolved("单元格内容无法读取，不能当成已知值")

    def note_scan(self, *, yielded: int, finished: bool) -> None:
        """Record one row scan. A finished scan of no rows is an empty range."""
        self._scan_counts.append((yielded, finished))
        if not finished:
            self.note_unresolved("扫描未完成，未扫描部分不能当成已检查")

    def finished_scan_scope(self) -> dict[str, int] | None:
        """Rows from one finished scan. Another scan may overlap, so the counts cannot be added."""
        if len(self._scan_counts) != 1 or not self._scan_counts[0][1]:
            return None
        total = self._scan_counts[0][0]
        return {"total": total, "checked": total, "unknown": 0}

    def note_unresolved(self, message: str) -> None:
        text = str(message or "").strip()
        if not text or text in self._unresolved_seen:
            return
        self._unresolved_seen.add(text)
        self._unresolved.append(text)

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
