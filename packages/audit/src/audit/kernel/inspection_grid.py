"""Inspection grid domain enumeration and evidence."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from audit.checker_lib.li.proof_shard_a import CellFact, Grid, Table, TableLayout, compact, present, text
from audit.clauses import PreparedProof
from audit.models import EvidenceSource
from audit.proofs import ClauseProof, InSetExpect, PointOutcome, ReadScope
from audit.tools.audit_ir import MissingSlot, Read, Unread
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    finish_carrier,
    met_outcome,
    undetermined_unread,
    unique_point_id,
    violated_non_empty,
    violated_scope,
)


@dataclass
class Findings:
    carrier: CarrierWorkbook
    rule: str
    outcomes: list[PointOutcome] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)
    searched: list[EvidenceSource] = field(default_factory=list)

    def point(self, label: str) -> str:
        return unique_point_id(self.seen, label)

    def add_scope(self, scope: ReadScope) -> None:
        self.searched.extend(scope.searched_sources)

    def gap(self, role: str, reason: str, *sources: EvidenceSource) -> None:
        self.outcomes.append(undetermined_unread(self.carrier, point_id=self.point(role), scope_label=role, reason=reason, sources=sources))

    def read(self, role: str, fact: CellFact) -> Read[Any] | None:
        if isinstance(fact, Read):
            return fact
        self.gap(role, fact.reason, *((fact.source,) if fact.source is not None else ()))
        return None

    def defect(self, role: str, requirement: str, observation: str, *sources: EvidenceSource) -> None:
        self.outcomes.append(
            violated_scope(
                self.carrier,
                point_id=self.point(role),
                requirement=requirement,
                observation=observation,
                rule_text=self.rule,
                preferred_quotes=(role,),
                sources=sources,
            )
        )

    def missing(self, role: str, observation: str, sources: Sequence[EvidenceSource], aliases: Sequence[str]) -> None:
        if self.carrier.source_format == "pdf":
            page_text = compact("".join(self.carrier.page_texts())).lower()
            if not page_text or any(compact(alias).lower() in page_text for alias in aliases if alias.strip()):
                self.gap(role, observation + "，原 PDF 中的结构需复核。", *sources)
                return
        self.defect(role, f"原件应包含“{role}”", observation, *sources)

    def nonempty(self, role: str, fact: CellFact, blanks: tuple[str, ...]) -> None:
        read = self.read(role, fact)
        if read is not None and not present(read, blanks):
            if not read.raw and read.source.excerpt:
                self.defect(role, f"“{role}”必须填写有效内容", f"“{role}”为空白", read.source)
            else:
                self.outcomes.append(
                    violated_non_empty(
                        self.carrier,
                        point_id=self.point(role),
                        field=role,
                        source=read.source,
                        blank_tokens=blanks,
                        rule_text=self.rule,
                        preferred_quotes=(role,),
                    )
                )

    def require_table(self, grid: Grid, layout: TableLayout, required: Sequence[str]) -> Table | None:
        searched = grid.header_region(layout)
        table = grid.table(layout)
        if table is None:
            aliases = tuple(alias for role in layout.header_roles for alias in layout.aliases[role])
            self.missing("明细表头", f"未找到“{'、'.join(required)}”对应的表头", (searched,), aliases)
            return None
        missing = [role for role in required if role not in table.columns]
        for role in missing:
            self.missing(role, f"缺少“{role}”列", (searched,), layout.aliases[role])
        if missing:
            return None
        self.searched.append(grid.region(table.header))
        return table

    def finish(self, *witnesses: EvidenceSource, notes: Sequence[str] = ()) -> ClauseProof | PreparedProof:
        if not self.outcomes:
            self.outcomes.append(met_outcome(self.carrier, *witnesses, *self.searched))
        return finish_carrier(self.carrier, self.outcomes, notes=notes)


def required_label(
    findings: Findings,
    candidates: Iterable[Grid],
    role: str,
    aliases: tuple[str, ...],
    *,
    rows: int | None = None,
    cols: int | None = None,
) -> tuple[Grid, tuple[int, int]] | None:
    found = locate_label(candidates, role, aliases, rows=rows, cols=cols)
    if isinstance(found, MissingSlot):
        findings.missing(role, f"缺少“{role}”字段", found.searched.searched_sources, aliases)
    elif isinstance(found, Unread):
        findings.read(role, found)
    else:
        grid, (row, col) = found
        findings.searched.append(grid.source(row, col, text(grid.sheet.cell(row, col).value)))
        return found
    return None


def locate_label(
    candidates: Iterable[Grid],
    role: str,
    aliases: tuple[str, ...] | InSetExpect,
    *,
    rows: int | None = None,
    cols: int | None = None,
    above: TableLayout | None = None,
) -> tuple[Grid, tuple[int, int]] | MissingSlot | Unread:
    """Return the first field in reading order. A report title is a whole cell, not a label prefix."""
    searched = []
    names = set() if isinstance(aliases, InSetExpect) else {compact(alias).lower().rstrip(":：") for alias in aliases}
    for grid in candidates:
        header = grid.header(above) if above else None
        last_row = header - 1 if header else min(rows or grid.sheet.max_row, grid.sheet.max_row)
        last_col = min(cols or grid.sheet.max_column, grid.sheet.max_column)
        region = grid.region(end=max(1, last_row), last_col=last_col)
        searched.append(region)
        if last_row < 1:
            continue
        error = False
        for row, col in grid.ops.iter_filled_cell_positions(grid.sheet, row_min=1, row_max=last_row, col_min=1, col_max=last_col):
            cell = grid.sheet.cell(row, col)
            value = compact(cell.value)
            matches = not aliases.is_violated_by(value) if isinstance(aliases, InSetExpect) else value.lower().rstrip(":：") in names
            if matches:
                return grid, (row, col)
            error |= cell.data_type == "e"
        if error:
            return Unread(f"“{role}”的搜索区域含不可读单元格。", region)
    return MissingSlot(ReadScope(total=len(searched), checked=len(searched), searched_sources=tuple(searched)))
