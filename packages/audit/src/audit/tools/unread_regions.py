"""Regional unread evidence, derived from physical locations within one clause."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from documents.table.address import ref
from openpyxl.utils.cell import coordinate_to_tuple

from audit.models import EvidenceSource, ExcelCell, ExcelRange, Locator, PdfCell, PdfPage
from audit.proofs import BooleanFactEvaluation, ClauseProof, MergeScope, ReadFailure, Undetermined, UnreadGap, UnreadRegion


@dataclass(frozen=True)
class _Rectangle:
    top: int
    left: int
    bottom: int
    right: int

    @classmethod
    def of(cls, locator: ExcelCell | ExcelRange) -> _Rectangle:
        if isinstance(locator, ExcelCell):
            row, col = coordinate_to_tuple(locator.cell)
            return cls(row, col, row, col)
        top, left = coordinate_to_tuple(locator.start)
        bottom, right = coordinate_to_tuple(locator.end)
        return cls(top, left, bottom, right)

    def contains(self, other: _Rectangle) -> bool:
        return self.top <= other.top <= other.bottom <= self.bottom and self.left <= other.left <= other.right <= self.right

    def transpose(self) -> _Rectangle:
        return _Rectangle(self.left, self.top, self.right, self.bottom)


def locator_covers(outer: Locator, inner: Locator) -> bool:
    if outer == inner:
        return True
    if isinstance(outer, ExcelRange) and isinstance(inner, (ExcelCell, ExcelRange)):
        return outer.sheet == inner.sheet and _Rectangle.of(outer).contains(_Rectangle.of(inner))
    return isinstance(outer, PdfPage) and outer.region is None and isinstance(inner, (PdfCell, PdfPage)) and outer.page == inner.page


def source_covers(outer: EvidenceSource, inner: EvidenceSource) -> bool:
    return outer.file_version_id == inner.file_version_id and outer.kind == inner.kind and locator_covers(outer.locator, inner.locator)


def sources_cover(outers: Iterable[EvidenceSource], inner: EvidenceSource) -> bool:
    pool = tuple(outers)
    if any(source_covers(outer, inner) for outer in pool):
        return True
    if not isinstance(inner.locator, ExcelRange):
        return False
    sheet = inner.locator.sheet
    pending = [_Rectangle.of(inner.locator)]
    for outer in pool:
        if outer.file_version_id != inner.file_version_id or outer.kind != inner.kind or not isinstance(outer.locator, (ExcelCell, ExcelRange)) or outer.locator.sheet != sheet:
            continue
        cover = _Rectangle.of(outer.locator)
        remaining: list[_Rectangle] = []
        for cur in pending:
            if cover.right < cur.left or cover.left > cur.right or cover.bottom < cur.top or cover.top > cur.bottom:
                remaining.append(cur)
                continue
            if cover.top > cur.top:
                remaining.append(_Rectangle(cur.top, cur.left, cover.top - 1, cur.right))
            if cover.bottom < cur.bottom:
                remaining.append(_Rectangle(cover.bottom + 1, cur.left, cur.bottom, cur.right))
            top, bottom = max(cur.top, cover.top), min(cur.bottom, cover.bottom)
            if cover.left > cur.left:
                remaining.append(_Rectangle(top, cur.left, bottom, cover.left - 1))
            if cover.right < cur.right:
                remaining.append(_Rectangle(top, cover.right + 1, bottom, cur.right))
        pending = remaining
        if not pending:
            return True
    return not pending


def independent_gap_ids(proof: ClauseProof) -> set[str]:
    ids = {r.point_id for r in proof.relation_checks}
    ids.update(q.field for q in proof.fact_questions)
    ids.update(q.when_false.point_id for q in proof.fact_questions if q.when_false)
    if isinstance(formula := proof.fact_evaluation, BooleanFactEvaluation):
        ids.update(defect.point_id for defect in formula.when_false.values())
        if formula.resolves_point:
            ids.add(formula.resolves_point)
    if operator := proof.branch_proof():
        for branch in operator.branches:
            ids.update(independent_gap_ids(branch))
    return ids


def _unread_outcomes(proof: ClauseProof) -> Iterable[UnreadGap]:
    return (o.gap for o in proof.outcomes if isinstance(o, Undetermined) and isinstance(o.gap, UnreadGap))


def _physical_gap(gap: UnreadGap, independent: set[str]) -> bool:
    return not gap.structural and gap.point_id not in independent and bool(gap.sources) and not any(s.excerpt.strip() for s in gap.sources)


def redundant_scope_gaps(proof: ClauseProof) -> set[UnreadGap]:
    """Keep coverage receipts for review while projecting a covered region only once."""
    if proof.scope is None or not proof.scope.unread:
        return set()
    independent = independent_gap_ids(proof)
    by_scope: dict[tuple[MergeScope, ReadFailure | None], list[tuple[str, EvidenceSource]]] = defaultdict(list)
    for gap in _unread_outcomes(proof):
        if _physical_gap(gap, independent):
            by_scope[gap.merge_scope, gap.failure].extend((gap.reason, source) for source in gap.sources)
    return {
        gap
        for gap in proof.scope.unread
        if _physical_gap(gap, independent)
        and (sources := by_scope.get((gap.merge_scope, gap.failure)))
        and all(any((reason == gap.reason or len(gap.sources) > 1) and source_covers(outer, inner) for reason, outer in sources) for inner in gap.sources)
    }


def _join(rectangles: list[tuple[_Rectangle, list[int]]], *, horizontal: bool) -> list[tuple[_Rectangle, list[int]]]:
    if horizontal:
        rectangles = [(box.transpose(), indices) for box, indices in rectangles]
    joined: list[tuple[_Rectangle, list[int]]] = []
    for box, indices in sorted(rectangles, key=lambda item: (item[0].left, item[0].right, item[0].top)):
        if joined:
            prior, members = joined[-1]
            if (prior.left, prior.right) == (box.left, box.right) and box.top <= prior.bottom + 1:
                members.extend(indices)
                joined[-1] = (_Rectangle(prior.top, prior.left, max(prior.bottom, box.bottom), prior.right), members)
                continue
        joined.append((box, indices))
    return [(box.transpose(), indices) for box, indices in joined] if horizontal else joined


def _combine(gaps: dict[int, UnreadGap], independent: set[str], used_ids: set[str]) -> tuple[dict[int, UnreadGap], set[int]]:
    pages: dict[tuple[MergeScope, ReadFailure | None, str, str, str, int], list[int]] = defaultdict(list)
    sheets: dict[tuple[MergeScope, ReadFailure | None, str, str, str, str], list[tuple[_Rectangle, list[int]]]] = defaultdict(list)
    for index, gap in gaps.items():
        if not _physical_gap(gap, independent) or len(gap.sources) != 1:
            continue
        source = gap.sources[0]
        key = (gap.merge_scope, gap.failure, gap.reason, source.file_version_id, source.kind)
        locator = source.locator
        if isinstance(locator, PdfPage) and locator.region is None:
            pages[(*key, locator.page)].append(index)
        elif isinstance(locator, (ExcelCell, ExcelRange)):
            box = _Rectangle.of(locator)
            if box.top <= box.bottom and box.left <= box.right:
                sheets[(*key, locator.sheet)].append((box, [index]))

    replacements: dict[int, UnreadGap] = {}
    removed: set[int] = set()

    def replace(indices: list[int], locator: PdfPage | ExcelCell | ExcelRange, position: str, count: int) -> None:
        ordered = [gaps[index] for index in sorted(indices)]
        first = ordered[0]
        labels = tuple(dict.fromkeys(label for gap in ordered for label in (gap.region.labels if gap.region else (gap.scope_label,))))[:4]
        label = f"{position}（共{count}处）"
        if len(labels) == 1:
            label = f"{labels[0]}（{position}，共{count}处）"
        elif isinstance(locator, PdfPage):
            names = "、".join(labels[:3]) + ("等" if len(labels) > 3 else "")
            label = f"{position}{names}（共{count}处）"
        base = f"{position}/unread"
        point = base
        suffix = 2
        while point in used_ids:
            point = f"{base}/{suffix}"
            suffix += 1
        used_ids.add(point)
        replacements[min(indices)] = first.model_copy(
            update={
                "point_id": point,
                "scope_label": label,
                "sources": (first.sources[0].model_copy(update={"locator": locator, "excerpt": ""}),),
                "region": UnreadRegion(count=count, labels=labels),
            }
        )
        removed.update(indices)

    for (*_, page), indices in pages.items():
        if len(indices) > 1:
            replace(indices, PdfPage(page=page), f"第{page}页", sum(region.count if (region := gaps[index].region) else 1 for index in indices))
    for (*_, sheet), rectangles in sheets.items():
        while True:
            joined = _join(_join(rectangles, horizontal=False), horizontal=True)
            if len(joined) == len(rectangles):
                break
            rectangles = joined
        for box, indices in joined:
            if len(indices) < 2:
                continue
            start, end = ref(box.top, box.left), ref(box.bottom, box.right)
            locator = ExcelCell(sheet=sheet, cell=start) if start == end else ExcelRange(sheet=sheet, start=start, end=end)
            span = start if start == end else f"{start}:{end}"
            replace(indices, locator, f"{sheet}!{span}", (box.bottom - box.top + 1) * (box.right - box.left + 1))
    return replacements, removed


def aggregate_unread_gaps(proof: ClauseProof) -> ClauseProof:
    if proof.branch_proof() is not None:
        # The displayed gaps must still be the projection of the frozen branches.
        return proof
    independent = independent_gap_ids(proof)
    used_ids = independent | {c.point_id for c in proof.target_checks}
    for outcome in proof.outcomes:
        if isinstance(outcome, Undetermined):
            used_ids.add(outcome.gap.point_id)
        elif outcome.kind == "violated":
            used_ids.add(outcome.defect.point_id)
        elif outcome.kind == "met" and outcome.point_id is not None:
            used_ids.add(outcome.point_id)
    if proof.scope:
        used_ids.update(g.point_id for g in proof.scope.unread)
    replacements, removed = _combine({index: o.gap for index, o in enumerate(proof.outcomes) if isinstance(o, Undetermined) and isinstance(o.gap, UnreadGap)}, independent, used_ids)
    outcomes = tuple(Undetermined(gap=replacements[index]) if index in replacements else outcome for index, outcome in enumerate(proof.outcomes) if index in replacements or index not in removed)
    result = proof.model_copy(update={"outcomes": outcomes}) if outcomes != proof.outcomes else proof
    if proof.scope is None or not proof.scope.unread:
        return result
    replacements, removed = _combine(dict(enumerate(proof.scope.unread)), independent, used_ids)
    outcome_regions = {(gap.merge_scope, gap.failure, gap.reason, tuple(s.location_key for s in gap.sources)): gap for gap in _unread_outcomes(result) if _physical_gap(gap, independent)}
    unread = []
    for index, original in enumerate(proof.scope.unread):
        if index in removed and index not in replacements:
            continue
        gap = replacements.get(index, original)
        if _physical_gap(gap, independent):
            gap = outcome_regions.get((gap.merge_scope, gap.failure, gap.reason, tuple(s.location_key for s in gap.sources)), gap)
        unread.append(gap)
    deduped = tuple(dict.fromkeys(unread))
    if deduped == proof.scope.unread:
        return result
    return result.model_copy(update={"scope": proof.scope.model_copy(update={"unread": deduped})})
