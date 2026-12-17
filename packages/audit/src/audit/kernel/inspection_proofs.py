"""Prove the measurements and method of each applicable inspection row."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from openpyxl.worksheet.worksheet import Worksheet

from audit.engine.checkers.dimension_measurement_policy import (
    classify_quality_standard,
    comparable_unit,
    contains_strict_ok_token,
    in_unit,
    is_strict_ok_text,
    measurement_quantities,
    quantity_unit,
    unit_key,
)
from audit.kernel.measurement_proofs import SampleRow
from audit.models import EvidenceSource, PdfPage
from audit.proofs import ClauseProof, ExplicitMethod, InSetExpect, InspectionRows, PointOutcome, QualitativeTools, ReadScope, TargetCheckpoint, Undetermined, Violated
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread, check_each
from audit.tools.carrier_proofs import CarrierWorkbook, met_outcome, undetermined_unread, unique_point_id, violated_scope
from audit.tools.compare import compact, split_tokens
from audit.tools.layout_extractors import DetailRow, WorksheetFacts

_DATA = "检查数据"
_METHOD = "供方检查方法/检查工具"
_STANDARD = "判定标准"
_RESULT = "判定结果"


@dataclass
class _Row:
    carrier: CarrierWorkbook
    rule: str
    entry: SampleRow
    outcomes: list[PointOutcome]
    points: set[str] = field(default_factory=set)

    def defect(self, role: str, requirement: str, observation: str, *sources: EvidenceSource) -> None:
        self.outcomes.append(
            violated_scope(self.carrier, point_id=unique_point_id(self.points, f"{self.entry.point}/{role}"), requirement=requirement, observation=observation, rule_text=self.rule, sources=sources)
        )

    def gap(self, role: str, reason: str, *sources: EvidenceSource) -> None:
        self.outcomes.append(undetermined_unread(self.carrier, point_id=unique_point_id(self.points, f"{self.entry.point}/{role}"), scope_label=role, reason=reason, sources=sources))

    def read(self, role: str, fact: RawFact[Any]) -> Read[Any] | None:
        if isinstance(fact, Read):
            return fact
        if isinstance(fact, Unread):
            self.gap(role, fact.reason, *((fact.source,) if fact.source else ()))
        else:
            self.defect(role, "须有对应的" + role + "列", "缺少" + role + "列", *fact.searched.searched_sources)
        return None

    def met(self, *sources: EvidenceSource, summary: str = "") -> None:
        self.outcomes.append(met_outcome(self.carrier, *sources, point_id=unique_point_id(self.points, f"{self.entry.point}/证据"), summary=summary))

    def method(self, check: ExplicitMethod) -> bool:
        fields = self.entry.row.fields
        method = self.read(_METHOD, fields[_METHOD])
        if not method or not compact(method.raw) or compact(method.raw) in {"尺寸", "非尺寸"}:
            return False
        value = str(method.raw).strip()
        tokens = split_tokens(value)
        if "/" in value or "或" in value or compact(value).lower() in check.rejected or (tokens and all(re.fullmatch(r"-?\d+(?:\.\d+)?", token) for token in tokens)):
            self.defect(_METHOD, "应填写明确的检查方法或工具名称", f"方法/工具列内容不合格: {value}", method.source)
        else:
            self.met(method.source)
        return True

    def samples(self, check: Literal["tolerance", "distinct"] | QualitativeTools) -> bool:
        if check == "distinct":
            other = next((cell for cell in self.entry.samples if isinstance(cell, Read) and measurement_quantities(cell.raw) is None), None)
            if other:
                self.met(other.source, summary="本行含非数值数据，不比较重复值")
                return False
        known = [fact for cell in self.entry.samples if (fact := self.read(_DATA, cell)) is not None]
        if not known:
            return False
        sources = tuple(f.source for f in known)
        if check == "distinct":
            if len(known) != len(self.entry.samples):
                return False  # Whether the entire row is numeric is still unknown.
            numbers = [n for cell in known for n, _ in measurement_quantities(cell.raw) or ()]
            if len(set(numbers)) < len(numbers):
                self.defect(_DATA, "同行的数值检查数据不得重复", "同行检查数据存在重复值", *sources)
            else:
                self.met(*sources)
            return False
        if isinstance(check, QualitativeTools):
            self.tools(known, check)
            return False
        return self.tolerance(known)

    def tools(self, known: list[Read[Any]], check: QualitativeTools) -> None:
        fields = self.entry.row.fields
        sources = tuple(f.source for f in known)
        trigger = next((cell for cell in known if contains_strict_ok_token(cell.raw)), None)
        if trigger is None:
            if len(known) == len(self.entry.samples):
                self.met(*sources, summary="本行没有 OK 或合格项，无需核对工具")
            return
        for cell in known:
            if not is_strict_ok_text(cell.raw):
                self.defect(_DATA, "出现 OK 或合格的行须全部为 OK 或合格", f"该行混有其他检查数据：{cell.raw}", trigger.source, cell.source)
            else:
                self.met(cell.source)
        method = self.read(_METHOD, fields[_METHOD])
        if method:
            if any(name in compact(method.raw) for name in check.allowed):
                self.met(trigger.source, method.source)
            else:
                self.defect(_METHOD, "定性检查工具须包含" + "、".join(check.allowed), f"该行所填工具为“{method.raw}”", trigger.source, method.source)

    def tolerance(self, known: list[Read[Any]]) -> bool:
        fields = self.entry.row.fields
        sources = tuple(f.source for f in known)
        result = self.read(_RESULT, fields[_RESULT])
        if result:
            if not is_strict_ok_text(result.raw):
                self.defect(_RESULT, "判定结果须为 OK 或合格", f"判定结果不规范: {result.raw}", result.source)
            else:
                self.met(result.source)
        ok = [cell for cell in known if is_strict_ok_text(cell.raw)]
        if ok:
            if len(ok) != len(known):
                self.defect(_DATA, "定性检查数据须全为 OK 或合格", "同行混有 OK 或合格与其他检查数据", *sources)
            else:
                method = self.read(_METHOD, fields[_METHOD])
                if method:
                    if method.raw is None or not str(method.raw).strip():
                        self.defect(_METHOD, "定性检查数据须填写检查方法或工具", "检查数据为OK/合格但缺少检查方法", ok[0].source, method.source)
                    else:
                        self.met(*sources, method.source)
                        return True
            return False
        groups = []
        for cell in known:
            quantities = measurement_quantities(cell.raw)
            if quantities is None:
                self.defect(_DATA, "尺寸检查数据应为数值或全为 OK 或合格", f"检查数据非数值或占位符: {cell.raw}", cell.source)
            else:
                groups.append((cell, quantities))
        if not groups:
            return False
        standard_read = self.read(_STANDARD, fields[_STANDARD])
        if standard_read is None:
            return False
        standard_value, standard_unit = quantity_unit(str(standard_read.raw if standard_read.raw is not None else "").strip(), threshold=True)
        kind, bounds = classify_quality_standard(standard_value)
        if kind == "recognized_non_range":
            self.met(standard_read.source, *sources, summary="仅给出名义值，无公差可比")
            return False
        if bounds is None:
            self.gap(_STANDARD, f"判定标准无法解析: {standard_read.raw}", standard_read.source)
            return False
        unit = self.read("单位", fields["单位"]) if "单位" in fields else None
        if "单位" in fields and unit is None:
            return False
        row_unit = unit_key(str(unit.raw if unit.raw is not None else "").strip()) if unit else ""
        before = len(self.outcomes)
        sources = (standard_read.source, *((unit.source,) if unit else ()))
        data_sources = tuple(cell.source for cell, _ in groups)
        sample_units = {suffix for _, quantities in groups for _, suffix in quantities}
        fixed_unit = bool(standard_unit or row_unit)
        for cell, quantities in groups:
            by_unit: dict[str, list[Decimal]] = {}
            for number, suffix in quantities:
                by_unit.setdefault(suffix, []).append(number)
            for suffix, numbers in by_unit.items():
                target, issue = comparable_unit(standard_unit, row_unit, {suffix} if fixed_unit else sample_units)
                if issue:
                    affected = (cell.source,) if fixed_unit else data_sources
                    if issue == "incompatible":
                        self.defect(_DATA, "检查数据须与判定标准的单位维度一致", "检查数据与判定标准的单位维度不一致", *sources, *affected)
                    else:
                        reason = "数值单位无法可靠解析" if issue == "unknown" else "判定标准缺少单位，无法确认不同单位数值的比较基准"
                        self.gap("单位", reason, *sources, *affected)
                    if not fixed_unit:
                        break
                    continue
                values = (in_unit(number, suffix or row_unit, target) for number in numbers)
                measured = next((v for v in values if not bounds.accepts(str(v))), None)
                if measured is not None:
                    lower, upper = "(-∞", "+∞)"
                    if bounds.lower is not None:
                        lower = f"{'[' if bounds.lower_inclusive else '('}{bounds.lower}"
                    if bounds.upper is not None:
                        upper = f"{bounds.upper}{']' if bounds.upper_inclusive else ')'}"
                    locator = cell.source.locator
                    record = f"原PDF第{locator.page}页序号{self.entry.key.raw}，" if isinstance(locator, PdfPage) else ""
                    observation = f"{record}检查数据{measured}{target}超出公差范围{lower}, {upper}{target}，原件判定标准为{standard_read.raw}"
                    self.defect(_DATA, "尺寸检查数据应在判定标准的公差范围内", observation, self.entry.key.source, *sources, cell.source)
        if len(self.outcomes) == before and len(known) == len(self.entry.samples):
            self.met(*sources, *data_sources)
            return True
        return False


def _is_sequence(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return value.is_integer()
    return re.fullmatch(r"\d+(?:\.0+)?", str(value).strip()) is not None


@dataclass(frozen=True)
class InspectionBand:
    sheet: Worksheet
    header: int
    columns: Mapping[str, int]
    sections: Mapping[int, str]


@dataclass(frozen=True)
class InspectionLayout:
    bands: tuple[InspectionBand, ...]
    layout: tuple[PointOutcome, ...]
    searched: tuple[EvidenceSource, ...]
    native_samples: Callable[[object, object, object], tuple[Read[str] | Unread, ...]]


def _records(carrier: CarrierWorkbook, layout: InspectionLayout, each: InspectionRows, outcomes: list[PointOutcome]) -> Iterator[SampleRow]:
    for band in layout.bands:
        grid = WorksheetFacts(band.sheet, carrier.file_version_id, carrier.uncomputed)
        columns = band.columns
        # Printed continuations can put the first readable header after an entire section.
        first = min((band.header + 1, *band.sections))
        section = None
        for row in range(first, grid.max_row + 1):
            section = band.sections.get(row, section)
            if each.section and each.section != section:
                continue
            point = f"{band.sheet.title}!R{row}"
            serial = grid.read(row, columns["序号"])
            item = grid.read(row, columns["检查项目"])
            if isinstance(serial, Read) and not _is_sequence(grid.peek(row, columns["序号"])[0]):
                continue
            if isinstance(serial, Unread) or isinstance(item, Unread):
                for role, value in (("序号", serial), ("检查项目", item)):
                    if isinstance(value, Unread):
                        outcomes.append(undetermined_unread(carrier, point_id=f"{point}/{role}", scope_label=role, reason=value.reason, sources=(value.source,) if value.source else ()))
                continue
            if grid.text(row, columns["检查项目"]).strip().lower() in ("", "none", "null"):
                continue
            cells: tuple[Read[Any] | Unread, ...] = ()
            if each.section:
                start = columns[_DATA]
                anchors = dict.fromkeys(grid.anchor(row, col) for col in range(start, columns[_RESULT]))
                cells = tuple(grid.read(r, c) for r, c in anchors if (r != row or c >= start) and grid.is_filled(r, c))
            fields: dict[str, RawFact[Any]] = {"检查项目": item}
            if each.check == "tolerance":
                standard, result = grid.read(row, columns[_STANDARD]), grid.read(row, columns[_RESULT])
                fields.update({_STANDARD: standard, _RESULT: result})
                if "单位" in columns:
                    fields["单位"] = grid.read(row, columns["单位"])
                if isinstance(standard, Read) and isinstance(result, Read):
                    cells = layout.native_samples(serial.raw, standard.raw, result.raw) or cells
            if each.section and not cells:
                continue
            fields[_METHOD] = (
                grid.read(row, columns[_METHOD]) if _METHOD in columns else MissingSlot(ReadScope(total=1, checked=1, searched_sources=(grid.region(band.header, 1, grid.max_row, grid.max_col),)))
            )
            yield SampleRow(point, serial, DetailRow(row, fields, {}), cells)


def prove_inspections(carrier: CarrierWorkbook, rule: str, each: InspectionRows, selected: InspectionLayout) -> ClauseProof:
    outcomes = list(selected.layout)
    checks: list[TargetCheckpoint] = []
    checked = False
    check = each.check
    for entry in _records(carrier, selected, each, outcomes):
        row = _Row(carrier, rule, entry, outcomes)
        if isinstance(check, ExplicitMethod):
            checked |= row.method(check)
        elif isinstance(check, InSetExpect):
            samples = [(f"{entry.point}/{index}", carrier.translate_fact(cell)) for index, cell in enumerate(entry.samples, 1)]
            proof = check_each(samples, check, field=_DATA, rule_quote=rule)
            outcomes.extend(proof.outcomes)
            checks.extend(proof.target_checks)
            checked = True
        else:
            checked |= row.samples(check)
    if not checked and not any(isinstance(item, (Undetermined, Violated)) for item in outcomes):
        if check == "distinct" or isinstance(check, QualitativeTools):
            if not outcomes:
                outcomes.append(met_outcome(carrier, *selected.searched, summary="尺寸区无适用行"))
        else:
            outcomes.append(
                violated_scope(
                    carrier,
                    point_id="inspection-rows",
                    requirement="至少应有一条可检查的记录",
                    observation=f"未识别到可校验的{each.section or '检查方法'}记录",
                    rule_text=rule,
                    sources=selected.searched,
                )
            )
    return ClauseProof(outcomes=tuple(outcomes), target_checks=tuple(checks))
