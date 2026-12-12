"""Read original cells, their merge anchors and overlapping visual evidence."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from typing import Any

from documents.table.address import ref


def displayed_excel_error(cell: dict[str, Any]) -> str | None:
    """A displayed spreadsheet error is observable even though the computed value is unknown."""
    if cell.get("state") != "unknown_excel_error":
        return None
    from xlrd.biffh import error_text_from_code

    value = cell.get("value")
    if isinstance(value, str):
        return value if value in error_text_from_code.values() else None
    if type(value) is int:
        return error_text_from_code.get(value)
    return None


class EvidenceLimitError(ValueError):
    """Host work limit; changing a model's evidence claims cannot repair it."""


@dataclass
class EvidenceBudget:
    remaining: int = 1_000_000

    def consume(self, steps: int) -> None:
        self.remaining -= steps
        if self.remaining < 0:
            raise EvidenceLimitError("Evidence resolution budget exceeded")


def _effective(table: dict[str, Any], row: int, column: int, merges: list, visuals: list[tuple[int, dict[str, Any]]] | None = None) -> dict[str, Any]:
    address = ref(row, column)
    anchor = address
    span = None
    region = [row, column, row, column]
    for r1, c1, r2, c2 in merges:
        if r1 <= row <= r2 and c1 <= column <= c2:
            anchor, span = ref(r1, c1), f"{ref(r1, c1)}:{ref(r2, c2)}"
            region = [r1, c1, r2, c2]
            break
    item = table["cells"].get(anchor, {"value": None, "state": "known"})
    value = item.get("value")
    if item.get("state") == "known" and (value is None or isinstance(value, str) and not value.strip()):
        visual_sources = [
            index for index, visual in (visuals if visuals is not None else enumerate(table.get("visual_evidence", []))) if (cover := visual_region(visual)) is None or _regions_overlap(region, cover)
        ]
        if visual_sources:
            item = {**item, "state": "unknown_visual_evidence", "source": {"visual_evidence": visual_sources}}
    anchor = item.get("anchor", anchor)
    return {**item, "cell": address, "anchor": anchor, "merge": span}


def visual_region(visual: dict[str, Any]) -> list[int] | None:
    """Cells an object covers exactly, else every cell it can reach; None means the whole sheet."""
    return visual["range"] if visual["range"] is not None else visual.get("bounds")


def _regions_overlap(left: list[int], right: list[int]) -> bool:
    return left[0] <= right[2] and right[0] <= left[2] and left[1] <= right[3] and right[1] <= left[3]


def effective(table: dict[str, Any], row: int, column: int) -> dict[str, Any]:
    return _effective(table, row, column, table.get("merges", []))


class TableReader:
    """Index layout once per reader; retain the original first-match semantics.

    The index holds merge references between row boundaries, not copied cells
    or one entry per covered row. Index construction remains budgeted.
    The frozen snapshot is never changed.
    """

    def __init__(self, table: dict[str, Any], budget: EvidenceBudget) -> None:
        self.table, self.budget = table, budget
        self.rows: list[int] = []
        self.merges: list[list] = []
        events: dict[int, list[tuple[int, list | None]]] = {}
        budget.consume(2 * len(table.get("merges", [])))
        for index, span in enumerate(table.get("merges", [])):
            first, last = max(1, span[0]), min(table["rows"], span[2])
            if first <= last:
                events.setdefault(first, []).append((index, span))
                events.setdefault(last + 1, []).append((index, None))
        active: dict[int, list] = {}
        for row in sorted(events):
            for index, span in events[row]:
                if span is None:
                    active.pop(index)
                else:
                    active[index] = span
            budget.consume(len(active) * (len(active).bit_length() + 1) + 1)
            self.rows.append(row)
            self.merges.append([active[index] for index in sorted(active)])
        self.visual_rows: list[int] = []
        self.visuals: list[list[tuple[int, dict[str, Any]]]] = []
        visual_events: dict[int, list[tuple[int, dict[str, Any] | None]]] = {}
        budget.consume(2 * len(table.get("visual_evidence", [])))
        for index, visual in enumerate(table.get("visual_evidence", [])):
            region = visual_region(visual)
            first, last = (region[0], region[2]) if region is not None else (1, table["rows"])
            visual_events.setdefault(first, []).append((index, visual))
            visual_events.setdefault(last + 1, []).append((index, None))
        active_visuals: dict[int, dict[str, Any]] = {}
        for row in sorted(visual_events):
            for index, visual in visual_events[row]:
                if visual is None:
                    active_visuals.pop(index)
                else:
                    active_visuals[index] = visual
            budget.consume(len(active_visuals) * (len(active_visuals).bit_length() + 1) + 1)
            self.visual_rows.append(row)
            self.visuals.append(sorted(active_visuals.items()))

    def cell(self, row: int, column: int) -> dict[str, Any]:
        if not 1 <= row <= self.table["rows"] or not 1 <= column <= self.table["cols"]:
            raise ValueError("Cell outside observed table")
        index = bisect_right(self.rows, row) - 1
        spans = self.merges[index] if index >= 0 else []
        self.budget.consume(len(spans) + 1)
        # Query all visual row segments touched by the effective merged cell.
        # Each object remains one source; empty grid positions are not stored.
        region = next((span for span in spans if span[1] <= column <= span[3]), [row, column, row, column])
        first = bisect_right(self.visual_rows, region[0]) - 1
        last = bisect_right(self.visual_rows, region[2])
        candidates: dict[int, dict[str, Any]] = {}
        for segment in self.visuals[max(0, first) : last]:
            self.budget.consume(len(segment) + 1)
            candidates.update(segment)
        return _effective(self.table, row, column, spans, sorted(candidates.items()))
