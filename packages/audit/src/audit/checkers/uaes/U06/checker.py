"""Compare observed quantities, coverage, and paired specification fields."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction

from audit.checker_lib.uaes.capability import (
    _DRAWING,
    _EMPTY,
    _PGQP1,
    _QUAL,
    FORMATS,
    PART_LABELS,
    PLAN_LAYOUTS,
    REPORT_LAYOUTS,
    ReportTableReads,
    _placed,
    column_rows,
    counted_fields,
    declared_header,
    header_mentions,
    metric,
    read_named_parameters,
    read_report_tables,
    solid_fill,
    target_table_rows,
)
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.identity import DRAWING_NUMBER_LABELS, drawing_parts
from audit.checker_lib.uaes.materials import drawing_identity as drawing_identity_of
from audit.checker_lib.uaes.materials import layout_id
from audit.checker_lib.uaes.resources.capability import _NAME, _PROC, DRAWING_SECTION, DRAWING_TABLE, PLAN_SECTION, SUMMARY_FIELDS, SUMMARY_SECTION
from audit.clauses import clause
from audit.contracts import AuditInput
from audit.engine.rule_engine import Decision, GuardStop, Sheet
from audit.engine.rule_engine.context import unable
from audit.models import EvidenceSource, ExcelCell, FileSpan
from audit.proofs import (
    ClauseProof,
    ConflictDefect,
    InBoundsExpect,
    Met,
    NotApplicable,
    PointOutcome,
    ReadScope,
    ScopeDefect,
    TargetDefect,
    Undetermined,
    UnreadGap,
    Violated,
    proof_all,
)
from audit.tools.audit_diagnostics import LocatedComponents, operand_sources
from audit.tools.batch import original_name
from audit.tools.compare import all_of, any_of, compact, missing
from audit.tools.quantity_ir import TextAt, format_amount, parse_spec
from audit.tools.read import decimal_value
from audit.tools.records import single
from audit.tools.table_layout import strict_section

_MIN_READINGS = 125
_CPK, _PPK = Decimal("1.33"), Decimal("1.67")
_STATISTICS = ("Cpk", "Ppk")
_SC = {"sc/特殊特性", "特殊特性", "特殊特性标识", "特殊特性标记"}
_WHITE = {"FFFFFFFF", "00FFFFFF", "theme:0"}
_YELLOW = {"FFFFFF00", "00FFFF00"}
_MARK = {"√", "✓", "x", "*", "是", "yes", "sc", "cc", "kc", "k", "g", "s", "★", "●"}

# Exact passages of the frozen clause texts (preset_rules.json); a proof may only quote the rule it was made for.
SAMPLE_LIMIT = "样本数量不少于 125"
CPK_LIMIT = "即 Cpk ≥ 1.33"
CPK_VALID = "报告中的 Process Capability（Cpk）值不低于 1.33"
PPK_LIMIT = "即 Ppk ≥ 1.67"
PPK_MISSING = "任一报告只给出 Cpk、没有给出 Ppk 值的，本条不通过"
SUMMARY_REQUIRED = "文件必须包含能力值汇总清单"
SUMMARY_ROW = "若有任一结果值低于目标值，则该行“反应计划”或“备注”必须有内容"
SUMMARY_CPK_BLANK = "该行反应计划和备注都空白的，本条不通过"
SUMMARY_PPK_BLANK = "清单中某一行 CPK 达标、PPK 结果留空，且该行反应计划和备注也空白的，本条不通过"
DIRECTORY_PAGE = "过程能力分析报告必须包含目录页"
SPECIAL_IN_DIRECTORY = "PGQP1 中全部标记为特殊特性的特性，必须出现在过程能力分析报告目录中"
PROCESS_IN_DIRECTORY = "PGQP1 中的全部过程特性，必须出现在过程能力分析报告目录中"
STUDY_COMPLETE = "目录有记录、报告内无对应研究页或研究页无可读能力值的，按“报告未齐套”判不通过"
DRAWING_COVERAGE = "均须能在能力研究报告中找到对应研究页；缺失即不通过"
DRAWING_SPEC = "名义值、上公差、下公差须分别数值相同"


def _site(read: ReportTableReads) -> EvidenceSource:
    return EvidenceSource(file_version_id=read.doc.file_version_id, kind="structure", locator=FileSpan(), excerpt="")


def _located(read: ReportTableReads, *sources: EvidenceSource | None) -> tuple[EvidenceSource, ...]:
    """A defect always points somewhere: the named operands, else what this read cited, else the whole file."""
    found = tuple(dict.fromkeys(source for source in sources if source is not None))
    return found or tuple(read.facts.reads.sources[:5]) or (_site(read),)


def _defect(read: ReportTableReads, point_id: str, requirement: str, observation: str, quote: str, sources: Iterable[EvidenceSource | None] = ()) -> Violated:
    found = _located(read, *sources)
    scope = ReadScope(total=max(1, len(found)), checked=max(1, len(found)))
    return Violated(defect=ScopeDefect(point_id=point_id, requirement=requirement, observation=observation, rule_quote=quote, scope=scope, sources=found))


def _gap(point_id: str, label: str, reason: str, sources: Iterable[EvidenceSource | None] = ()) -> Undetermined:
    return Undetermined(gap=UnreadGap(point_id=point_id, scope_label=label, reason=reason, sources=tuple(dict.fromkeys(source for source in sources if source is not None))))


def _bounded(
    read: ReportTableReads,
    *,
    point_id: str,
    field: str,
    source: EvidenceSource | None,
    value: Decimal,
    unit: str,
    quote: str,
    requirement: str,
    observation: str,
    lower: Decimal,
) -> Violated:
    """The measured number that breaks a bound is a target defect; a cell that cannot carry that proof is a scope defect on it."""
    if source is not None and source.kind == "structure" and source.file_version_id == read.doc.file_version_id:
        try:
            expect = InBoundsExpect(value=value, unit=unit, lower=lower)
            return Violated(defect=TargetDefect(point_id=point_id, field=field, source=source, actual=source.excerpt.strip(), expect=expect, rule_quote=quote))
        except ValueError:
            pass
    return _defect(read, point_id, requirement, observation, quote, (source,))


def _distinct(outcomes: Iterable[PointOutcome]) -> tuple[PointOutcome, ...]:
    """One proof point per id; repeated obligations on the same place keep their own entries."""
    seen: Counter[str] = Counter()
    result: list[PointOutcome] = []
    for outcome in outcomes:
        point = outcome.defect if isinstance(outcome, Violated) else outcome.gap if isinstance(outcome, Undetermined) else None
        if point is not None:
            seen[point.point_id] += 1
            if seen[point.point_id] > 1:
                point = point.model_copy(update={"point_id": f"{point.point_id}#{seen[point.point_id]}"})
                outcome = Violated(defect=point) if isinstance(outcome, Violated) else Undetermined(gap=point)  # type: ignore[arg-type]
        result.append(outcome)
    return tuple(result)


def _pending(outcomes: Iterable[PointOutcome]) -> tuple[PointOutcome, ...]:
    """What still needs attention: proven defects and open questions. A clause with neither keeps its passes."""
    items = tuple(outcomes)
    return tuple(item for item in items if isinstance(item, (Violated, Undetermined))) or items


def _read_sources(read: ReportTableReads) -> tuple[EvidenceSource, ...]:
    """What this read cited, with the page receipts of every table conversion it relied on (its own file and each related one)."""
    receipts = (read.facts.conversion, *(coverage.conversion for coverage in read.facts.related_reads))
    return tuple(dict.fromkeys((*read.facts.reads.sources, *(source for receipt in receipts if receipt is not None for source in receipt.sources))))


def _proof(read: ReportTableReads, outcomes: Iterable[PointOutcome], notes: Iterable[str] = ()) -> ClauseProof:
    """Everything this read cited is searched evidence of the proof, whatever outcome it supports."""
    chosen = _distinct(_pending(outcomes)) or (_gap("evidence-missing", "原件事实", "未取得可追溯的原件事实，不能判为通过。"),)
    sources = _read_sources(read)
    count = max(1, len(sources))
    gaps = tuple(outcome.gap for outcome in chosen if isinstance(outcome, Undetermined) and isinstance(outcome.gap, UnreadGap))
    return ClauseProof(
        outcomes=chosen,
        notes=tuple(dict.fromkeys(note.strip() for note in notes if note and note.strip())),
        scope=ReadScope(total=count, checked=count, unread=gaps, searched_sources=sources),
    )


def _met(read: ReportTableReads, summary: str, notes: Iterable[str] = ()) -> ClauseProof:
    sources = _read_sources(read)
    if not sources:
        return _proof(read, [_gap("evidence-missing", "原件事实", "未取得可追溯的原件事实，不能判为通过。")], notes)
    return _proof(read, [Met(witnesses=sources, summary=summary)], notes)


def _open(read: ReportTableReads, point_id: str, label: str, reason: str, sources: Iterable[EvidenceSource | None] = ()) -> ClauseProof:
    return _proof(read, [_gap(point_id, label, reason, sources)])


def _not_applicable(read: ReportTableReads, basis: str) -> ClauseProof:
    return _proof(read, [NotApplicable(basis=basis, witnesses=tuple(read.facts.reads.sources))])


def _supplied(read: ReportTableReads, outcomes: Iterable[PointOutcome], notes: Iterable[str] = ()) -> ClauseProof:
    """The documents this read found missing are defects of the clause; the host only adds them to a verdict it already has."""
    return _proof(read, [*outcomes, *(Violated(defect=defect) for defect in read.supply_defects)], notes)


def _part(read: ReportTableReads, *outcomes: PointOutcome, summary: str = "", notes: Iterable[str] = ()) -> ClauseProof:
    """One independent requirement of a clause: its defects and open readings, or a passing witness to be kept only if every part passes."""
    return ClauseProof(outcomes=tuple(outcomes) or (Met(witnesses=(_site(read),), summary=summary or "符合条款要求"),), notes=tuple(notes))


def _combined(read: ReportTableReads, *parts: ClauseProof, passed: str = "") -> ClauseProof:
    """All requirements are required: proven defects survive open readings, and an unverified requirement cannot pass."""
    joined = proof_all(*parts)
    if joined.status == "PASS":
        return _met(read, passed or "；".join(part.derive_reason().rstrip("。") for part in parts) + "。", joined.notes)
    return _proof(read, joined.outcomes, joined.notes)


def _shows(value: str, source: EvidenceSource) -> bool:
    """Whether the host will find ``value`` written in the cited cell, as it checks a conflict's two sides."""
    if source.kind != "structure":
        return True
    if isinstance(source.locator, ExcelCell):
        expected, found = decimal_value(value), decimal_value(source.excerpt)
        if expected is not None and found is not None:
            return expected == found
    return "".join(value.split()) in "".join(source.excerpt.split())


def _plain(amount: Fraction) -> str:
    """The written magnitude of a normalised amount: the number a cell shows, without its unit."""
    return format((Decimal(amount.numerator) / Decimal(amount.denominator)).normalize(), "f")


def _conflict_or_scope(
    read: ReportTableReads,
    point_id: str,
    field: str,
    quote: str,
    requirement: str,
    observation: str,
    left: tuple[str, str, EvidenceSource | None],
    right: tuple[str, str, EvidenceSource | None],
    extra: tuple[EvidenceSource, ...] = (),
) -> Violated:
    """Two written values that disagree are a conflict only when each cell shows its own value; otherwise a scope defect on both."""
    (left_role, left_value, left_source), (right_role, right_value, right_source) = left, right
    if (
        left_source
        and right_source
        and left_role != right_role
        and left_value != right_value
        and (left_source.file_version_id, left_source.locator) != (right_source.file_version_id, right_source.locator)
        and _shows(left_value, left_source)
        and _shows(right_value, right_source)
    ):
        try:
            return Violated(
                defect=ConflictDefect(
                    point_id=point_id,
                    field=field,
                    left_role=left_role,
                    right_role=right_role,
                    left_value=left_value,
                    right_value=right_value,
                    left_source=left_source,
                    right_source=right_source,
                    extra_sources=tuple(source for source in extra if source not in (left_source, right_source)),
                )
            )
        except ValueError:
            pass
    return _defect(read, point_id, requirement, observation, quote, (left_source, right_source, *extra))


@clause("PCE:1", title="所有能力认证报告样本数不少于125且Cpk不低于1.33", formats=FORMATS, read=read_report_tables)
def minimum_count_and_value(read: ReportTableReads) -> ClauseProof:
    outcomes: list[PointOutcome] = []
    said: list[str] = []
    for report in read.read_reports(read.scope):
        readings, cpk = (report.values.get(field) for field in ("读数次数", "Cpk"))
        for key, value, minimum, quote, unit in (("读数次数", readings, Decimal(_MIN_READINGS), SAMPLE_LIMIT, "次"), ("Cpk", cpk, _CPK, CPK_LIMIT, "无量纲")):
            source = read.metric_source(report, key)
            if key in report.errors:
                error = report.errors[key]
                text = _placed(f"{report.where}{error}", error, report.where)
                said.append(f"工艺能力认证报告{read.named(text)}，原件中不是有效数值，不满足阈值要求")
                cell = read.facts.cite(*error.cell) if isinstance(error, Place) and error.cell and not read.pdf else None
                outcomes.append(_defect(read, f"{report.where}/{key}/invalid", _MEASURED[key], _bare(error), quote if key == "读数次数" else CPK_VALID, (cell,)))
            elif value is None or (key == "读数次数" and report.bounded and value >= _MIN_READINGS):
                default_gap = "实测结果区域的数值个数只是有读数单元格的上限，不少于125但不能确认" if key == "读数次数" else "未读到Cpk"
                gap = report.gaps.get(key, default_gap)
                text = _placed(f"{report.where}：" + gap, gap, report.where)
                outcomes.append(_gap(f"{report.where}/{key}/unread", f"{report.where}的{'样本数' if key == '读数次数' else key}", read.named(text), (source,)))
            elif value < minimum:
                if key == "读数次数" and report.bounded:
                    # An upper bound can prove shortfall but cannot prove the minimum.
                    text = _placed(f"工艺能力认证报告{report.where}的实测结果区域有读数的单元格最多{readings}个，少于125", report.where)
                    outcomes.append(_defect(read, f"{report.where}/{key}", _MEASURED[key], text, quote, (source,)))
                else:
                    text = (
                        f"工艺能力认证报告{report.where}读数次数（Number of readings）为{readings}，少于125"
                        if key == "读数次数"
                        else f"工艺能力认证报告{report.where}Process Capability (Cpk)为{cpk}，低于1.33"
                    )
                    outcomes.append(
                        _bounded(read, point_id=f"{report.where}/{key}", field=key, source=source, value=value, unit=unit, quote=quote, requirement=_MEASURED[key], observation=text, lower=minimum)
                    )
                said.append(read.named(text))
    if not outcomes:
        return _met(read, "全部工艺能力认证报告样本数不少于125，Cpk均不低于1.33（恰为1.33按达标）。")
    return _proof(read, outcomes, said)


def count_reminders(read: ReportTableReads, reports) -> list[str]:
    """Compare a stated plan with the count in exactly the same physical report."""
    reminders = []
    for sheet, plans in counted_fields(read.scope):
        related = [report for report in reports if str(report.where) == f"“{sheet.title}”"]
        if len(related) != 1 or related[0].bounded:
            continue
        readings = related[0].values.get("读数次数")
        if readings is None:
            continue
        if len(plans) == 1:
            planned, cell = next(iter(plans.items()))
            if planned != readings:
                read.cite(sheet, cell.row, cell.column)
                reminders.append(f"提醒：“{sheet.title}”{cell.coordinate}规定样本数{planned}与本表实际读数{readings}不符")
        elif plans:
            reminders.append(f"“{sheet.title}”载明多个不同规定样本数，不能确定计划与实际读数是否相符")
    return reminders


@clause("PCE:2", title="所有能力认证报告Ppk不低于1.67", formats=FORMATS, read=read_report_tables)
def explicit_minimum_value(read: ReportTableReads) -> ClauseProof:
    ctx = read.scope
    outcomes: list[PointOutcome] = []
    said: list[str] = []
    reminders_here: list[str] = []
    reports = read.indexed_reports(ctx)
    for report in reports:
        ppk = report.values.get("Ppk")
        source = read.metric_source(report, "Ppk") if ppk is not None else None
        if "Ppk" in report.errors:
            error = report.errors["Ppk"]
            text = _placed(f"{report.where}{error}", error, report.where)
            said.append(f"工艺能力认证报告{read.named(text)}，原件中不是有效数值，不满足阈值要求")
            cell = read.facts.cite(*error.cell) if isinstance(error, Place) and error.cell and not read.pdf else None
            outcomes.append(_defect(read, f"{report.where}/Ppk/invalid", _MEASURED["Ppk"], _bare(error), PPK_LIMIT, (cell,)))
        elif ppk is None and report.only_cpk:
            observation = f"工艺能力认证报告{report.where}仅列出Cpk而没有给出Ppk值"
            said.append(observation)
            outcomes.append(_defect(read, f"{report.where}/Ppk/missing", _MEASURED["Ppk"], "只列出Cpk，没有Ppk值", PPK_MISSING, (report.ppk_scope,)))
        elif ppk is None:
            gap = report.gaps.get("Ppk", "未读到Ppk")
            outcomes.append(_gap(f"{report.where}/Ppk/unread", f"{report.where}的Ppk", read.named(_placed(f"{report.where}：" + gap, gap, report.where))))
        elif ppk < _PPK:
            text = f"工艺能力认证报告{report.where}Performance index (Ppk)为{ppk}，低于1.67"
            outcomes.append(
                _bounded(
                    read,
                    point_id=f"{report.where}/Ppk",
                    field="Ppk",
                    source=source,
                    value=ppk,
                    unit="无量纲",
                    quote=PPK_LIMIT,
                    requirement=_MEASURED["Ppk"],
                    observation=text,
                    lower=_PPK,
                )
            )
            said.append(read.named(text))
        # The sample size is PCE:1's count; this clause sets none of its own and only reminds where the
        # prescribed 125 and the readings actually taken differ.
        readings = report.values.get("读数次数")
        if readings is not None and readings < _MIN_READINGS:
            count = f"最多{readings}" if report.bounded else str(readings)
            reminders_here.append(f"提醒：{report.where}规定样本数125与实际读数{count}不符")
    reminders = count_reminders(read, reports)
    tail = "；".join(reminders[:3] + reminders_here[:3])
    passed = "全部已定位的工艺能力认证报告Ppk均不低于1.67（恰为1.67按达标）。"
    if not outcomes:
        unobserved = []
        if not read.pdf:
            located = {str(report.where) for report in reports}
            for ws in ctx.workbook.worksheets:
                if ws.sheet_state == "visible" and f"“{ws.title}”" not in located and "能力认证报告" in compact(ws.title):
                    unobserved.append(f"另有“{ws.title}”研究页，尚未核实其Ppk，不按已读子集通过。")
        if read.unreadable_pdf():
            unobserved.append(f"{passed}另有未读页面，其Ppk未核实。")
        if unobserved:
            return _proof(read, [_gap("ppk-unobserved", "相关页的Ppk", text) for text in unobserved[:3]], (tail,))
        return _met(read, passed, (tail,))
    return _proof(read, outcomes, (*said, tail))


def target_overrides(read: ReportTableReads, part: str | None) -> tuple[dict[tuple[str, str], Decimal | None], dict[tuple[str, str], list[EvidenceSource]], list[str]]:
    targets: dict[tuple[str, str], Decimal | None] = {}
    locations: dict[tuple[str, str], list[EvidenceSource]] = {}
    gaps = ["同批有未能读取的采购件质量计划"] if read.unavailable(_PGQP1) else []
    for item in read.batch_files(_PGQP1):
        name_of_source = f"《{original_name(item)}》"
        try:
            with read.reading(item, PLAN_LAYOUTS, ("PGQP1",)):
                for sheet in read.sheets():
                    if compact(sheet.title) != "pgqp1":
                        continue
                    for name, key, cell in target_table_rows(read, sheet, SUMMARY_SECTION, ("tCpk", "tPpk")):
                        other = read.identity(sheet, PART_LABELS)
                        if not part or not other:
                            gaps.append(f"{name_of_source}列有能力目标，但零件号未能唯一核实")
                            break
                        if part != other:
                            continue
                        wanted = metric(cell.value, target=True)
                        rec = (name, key)
                        locations.setdefault(rec, []).append(read.facts.cite(sheet, cell.row, cell.column))
                        targets[rec] = None if rec in targets and targets[rec] != wanted else wanted
        except GuardStop as stop:
            if stop.decision != Decision.UNABLE:
                raise
            gaps.append(name_of_source + stop.message.rstrip("。"))
        if gap := read.facts.coverage_gap(item):
            gaps.append(name_of_source + gap.rstrip("。"))
    return targets, locations, gaps


def unwritten_cpk(at: str, name: object, absent: bool) -> str:
    where = "汇总表没有CPK栏" if absent else "该行CPK结果空白或只写“/”"
    return f"能力汇总{at}“{name}”清单未写CPK结果（{where}），同行没有反应计划或备注。"


def unwritten_cpk_seen(value: object, absent: bool) -> str:
    if absent:
        # The whole list lacks the column; naming the feature would read as if it had its own list.
        return "清单没有CPK栏，该行没有反应计划或备注"
    return f"CPK结果{_blank(value)}，没有反应计划或备注"


def _blank(value: object) -> str:
    return "只写“/”" if compact(value) == "/" else "空白"


def _bare(error: object) -> str:
    """A read error as the original shows it, without the converted row it was found on."""
    return re.sub(r"（第\d+行）", "", str(error))


# What the fix leaves in the original (PCE:1, PCE:2, PCE:3).
_MEASURED = {
    "读数次数": "读数次数写出实测数值，不少于125",
    "Cpk": "Cpk写出实测数值，不低于1.33",
    "Ppk": "报告给出Ppk实测数值，不低于1.67",
}
_ON_TARGET = "CPK、PPK结果都填写且不低于目标值（目标以PGQP1为准，其次报告自带；都未载明的按Cpk≥1.33、Ppk≥1.67），否则在该行反应计划或备注写明内容"


_CPK_HINT = "请在汇总清单填入该特性的CPK目标值和研究页的实测CPK，低于目标的写明反应计划；确实不填CPK的，在反应计划或备注写明原因。"


@clause("PCE:3", title="能力值汇总清单及低于目标值行的反应计划", formats=FORMATS, read=read_report_tables)
def row_targets_or_plan(read: ReportTableReads) -> ClauseProof:
    outcomes: list[PointOutcome] = []
    notes: list[str] = []
    try:
        passed = check_summary_rows(read, outcomes, notes)
    except GuardStop as stop:
        if stop.decision != Decision.UNABLE or not any(isinstance(outcome, Violated) for outcome in outcomes):
            raise
        outcomes.append(_gap("summary-unread", "能力值汇总清单", stop.message))
        passed = ""
    if outcomes:
        return _proof(read, outcomes, notes)
    return _met(read, passed, notes)


def check_summary_rows(read: ReportTableReads, outcomes: list[PointOutcome], notes: list[str]) -> str:
    """The rows' defects and open readings go to ``outcomes``; the summary a passing list earns is returned."""
    ctx = read.scope
    checked = low_rows = unwritten_rows = covered_without_threshold = 0
    opens = []
    saw_summary = False
    if ctx.workbook is None:
        outcomes.append(_gap("summary-unread", "能力值汇总清单", "原件汇总清单未能读出。"))
        return ""
    for sheet in read.sheets():
        ws = sheet.ws
        # Four target/result columns themselves establish a summary, independent of its title.
        table = declared_header(sheet, SUMMARY_SECTION, "name", "Cpk", "Ppk")
        if not table:
            table = declared_header(sheet, SUMMARY_SECTION, "name", "Ppk") or declared_header(sheet, SUMMARY_SECTION, "name", "Cpk")
            if not table:
                if "汇总" in compact(ws.title):
                    opens.append(f"“{ws.title}”疑似能力汇总，但未能核实结果列")
                continue
        saw_summary = True
        start, cols = table
        overrides, target_sources, target_gaps = target_overrides(read, read.identity(sheet, PART_LABELS))
        rows = [r for r in range(start + 1, ws.max_row + 1) if (n := compact(ws.cell(r, cols["name"]).value)) not in _EMPTY and n not in _NAME]
        # A reaction-plan or remark column the PDF conversion did not keep is read under its printed header (574's 备注).
        marks = {key: read.pdf_column_marks(sheet, start, cols, rows, SUMMARY_FIELDS[key]) for key in ("plan", "note") if key not in cols}
        # A completely read header without a CPK column: the list writes no CPK result on any row (m6 PCE-3 review).
        cpk_absent = "Cpk" not in cols and not header_mentions(sheet, start, cols, "cpk")
        for r in rows:
            raw = {key: ws.cell(r, col).value for key, col in cols.items()}
            name = compact(raw.get("name"))
            checked += 1
            at = read.place(sheet, r, cols["name"])
            plans = []
            row_evidence = []
            for key in ("plan", "note"):
                if key in cols:
                    cell = ws.cell(r, cols[key])
                    row_evidence.append(read.facts.cite(sheet, r, cell.column))
                    plans.append(None if cell.value is None and read.uncomputed(sheet, r, cell.column) else cell.data_type != "e" and compact(cell.value) not in _EMPTY)
                elif (marked := marks.get(key)) is not None:
                    plans.append(marked[r])
            planned = any_of(plans) if plans else False

            def failed_row(reason: str, observation: str, *operands: EvidenceSource, hint: str = "", named: bool = True, quote: str = SUMMARY_ROW) -> None:
                # It is the combined requirement that fails. Do not instruct the supplier to rewrite a
                # measured Cpk, or present the alternative "reaction plan / explanation" as two missing fields.
                seen = f"“{raw['name']}”{observation}" if named else observation
                notes.append(reason + hint)
                outcomes.append(_defect(read, f"{ws.title}/{r}/results-or-reaction", _ON_TARGET, seen, quote, (*operands, *row_evidence)))

            # No CPK result is not a result at or above its target, whatever the target: the row is not on target.
            cpk_blank = cpk_absent or ("Cpk" in cols and compact(raw.get("Cpk")) in {"", "/"} and not read.uncomputed(sheet, r, cols["Cpk"]))
            if cpk_blank and planned is False:
                operand = read.facts.cite(sheet, r, cols["Cpk"] if "Cpk" in cols else cols["name"])
                failed_row(unwritten_cpk(at, raw["name"], cpk_absent), unwritten_cpk_seen(raw.get("Cpk"), cpk_absent), operand, hint=_CPK_HINT, named=not cpk_absent, quote=SUMMARY_CPK_BLANK)
                continue
            if target_gaps:
                # A valid plan on this row satisfies either side of the threshold
                # branch. Otherwise an incomplete higher-precedence source can
                # neither establish default compliance nor disprove it.
                if planned is not True:
                    opens.append(f"{at}客户能力目标未核全：" + "；".join(dict.fromkeys(target_gaps)))
                else:
                    covered_without_threshold += 1
                continue
            below, unresolved = [], []
            comparisons: list[bool | None] = []
            for key, default in (("Cpk", _CPK), ("Ppk", _PPK)):
                if key == "Cpk" and cpk_blank:
                    comparisons.append(False)
                    continue
                target_key = "t" + key
                if (name, target_key) in overrides:
                    target = overrides[(name, target_key)]
                    row_evidence.extend(target_sources[(name, target_key)])
                else:
                    stated = raw.get(target_key)
                    column = cols.get(target_key)
                    if column is not None and (compact(stated) not in _EMPTY or (stated is None and read.uncomputed(sheet, r, column))):
                        row_evidence.append(read.facts.cite(sheet, r, column))
                        target = metric(stated, target=True)
                    else:
                        target = default
                actual = metric(raw.get(key))
                if target is None or actual is None:
                    unresolved.append(key)
                    comparisons.append(None)
                else:
                    row_evidence.append(read.facts.cite(sheet, r, cols[key]))
                    comparisons.append(actual >= target)
                    if actual < target:
                        below.append((key, actual, target))
            # A blank Ppk result, or one that only writes "/", is left empty, not an unread value: with Cpk on
            # target and neither a reaction plan nor a remark on the row, the row fails.
            ppk_blank = "Ppk" in cols and (raw.get("Ppk") is None or compact(raw.get("Ppk")) in {"", "/"}) and not read.uncomputed(sheet, r, cols["Ppk"])
            if ppk_blank and comparisons[0] is True and planned is False:
                operand = read.facts.cite(sheet, r, cols["Ppk"])
                failed_row(
                    f"能力汇总{at}“{raw['name']}”Cpk达标，但Ppk结果没有填写（空白或只写“/”），同行没有反应计划或备注。",
                    f"Cpk达标，Ppk结果{_blank(raw.get('Ppk'))}，没有反应计划或备注",
                    operand,
                    hint="请在该行填入Ppk目标值和研究页的实测Ppk，低于目标的写明反应计划；确实不填Ppk的，在反应计划或备注写明原因。",
                    quote=SUMMARY_PPK_BLANK,
                )
                continue
            row_state = any_of((all_of(comparisons), planned))
            if row_state is False:
                if not below:
                    failed_row(unwritten_cpk(at, raw["name"], cpk_absent), unwritten_cpk_seen(raw.get("Cpk"), cpk_absent), hint=_CPK_HINT, named=not cpk_absent, quote=SUMMARY_CPK_BLANK)
                else:
                    measured = "；".join(f"{k}为{a}，低于目标{t}" for k, a, t in below)
                    failed_row(f"能力汇总{at}“{raw['name']}”{measured}，同行没有反应计划或备注。", f"{measured}，没有反应计划或备注")
                continue
            if below:
                low_rows += 1
            elif cpk_blank and row_state:
                unwritten_rows += 1
            if row_state is None:
                if not unresolved:
                    unresolved.append("反应计划或备注")
                opens.append(f"{at}{'、'.join(unresolved)}目标或结果未能核实")
    if opens:
        outcomes.extend(_gap("summary-open", "能力汇总的目标或结果", text + "，不能按达标处理") for text in opens[:3])
        return ""
    if not saw_summary:
        if read.unreadable_pdf() or (read.pdf and read.pdf_mentions("汇总")):
            outcomes.append(_gap("summary-pdf", "PDF汇总清单", "PDF汇总清单结构未能完整读取。"))
        else:
            outcomes.append(_defect(read, "summary-missing", "文件包含能力值汇总清单", "文件中没有能力值汇总清单。", SUMMARY_REQUIRED))
        return ""
    if not checked:
        outcomes.append(_gap("summary-rows", "能力汇总的特性行", "能力汇总没有可确认的特性行。"))
        return ""
    if covered_without_threshold:
        return f"能力汇总共核对{checked}行；其中{covered_without_threshold}行客户目标未核全，但已有反应计划或备注。其他行达到目标或已有反应计划。"
    if low_rows or unwritten_rows:
        counted = "、".join(part for part in (f"{low_rows}行低于目标" if low_rows else "", f"{unwritten_rows}行未写CPK结果" if unwritten_rows else "") if part)
        return f"能力汇总共核对{checked}行，{counted}，均有反应计划或备注。"
    return f"能力汇总共核对{checked}行，全部达标，反应计划不适用。"


@clause("PCE:4", title="过程能力报告目录覆盖PGQP1全部特殊特性", formats=FORMATS, read=read_report_tables)
def directory_marked_records(read: ReportTableReads) -> ClauseProof:
    scoped = directory_sources(read, process_only=False)
    if isinstance(scoped, ClauseProof):
        return scoped
    absent = set(missing(scoped.expected, scoped.observed))
    return _combined(read, compare_coverage(read, scoped, absent, SPECIAL_IN_DIRECTORY))


@clause("PCE:5", title="过程能力报告目录覆盖PGQP1全部过程特性且研究页齐套", formats=FORMATS, read=read_report_tables)
def directory_and_record_coverage(read: ReportTableReads) -> ClauseProof:
    scoped = directory_sources(read, process_only=True)
    if isinstance(scoped, ClauseProof):
        return scoped
    directory = compare_coverage(read, scoped, set(missing(scoped.expected, scoped.observed)), PROCESS_IN_DIRECTORY)
    try:
        studies = check_local_studies(read, scoped)
    except GuardStop as stop:
        if stop.decision != Decision.UNABLE or directory.status != "NG":
            raise
        studies = _part(read, _gap("study-unread", "本册的研究页", stop.message))
    return _combined(read, directory, studies, passed=studies.derive_reason())


def check_local_studies(read: ReportTableReads, scoped: DirectorySources) -> ClauseProof:
    expected, local = scoped.expected, scoped.local
    studies = read.report_studies(read.scope)
    # Only the directories are pooled. A sibling's listing does not prove the study is in this volume.
    other_volumes = (set(expected) & scoped.observed) - set(local)
    check = {name: v for name, v in expected.items() if name in local}
    for name, rows in local.items():
        if any(flag in _MARK for _, flag, _ in rows):
            check.setdefault(name, (rows[0][0], all(q for _, _, q in rows)))
    part = read.directory(read.scope)[0]
    (directory_sheet,) = read.directory_sheets(read.scope)  # directory() rejects an ambiguous directory
    part_operands: dict[str, EvidenceSource] = {}
    read.identities(directory_sheet, PART_LABELS, operands=part_operands)
    gaps = ["部分条目仅在其他册；研究页不能据此跨册补足"] if other_volumes else []
    missing_studies = []
    outcomes: list[PointOutcome] = []
    for name, (at, qualitative) in check.items():
        if qualitative is True or (qualitative is None and all(q for _, _, q in local[name])):
            continue
        found = []
        ambiguous = False
        wrong_parts: list[Violated] = []
        for sheet, report in studies.get(name, []):
            stated: dict[str, EvidenceSource] = {}
            ids = read.identities(sheet, PART_LABELS, full_sheet=True, operands=stated)
            if len(ids) > 1 and part in ids:
                gaps.append(f"“{sheet.title}”研究件号互相矛盾")
                ambiguous = True
            elif not ids or ids == {part}:
                found.append((sheet, report))
            elif len(ids) == 1 and part in part_operands:
                other = next(iter(ids))
                if other in stated:
                    wrong_parts.append(
                        _conflict_or_scope(
                            read,
                            f"{name}/{sheet.title}/part",
                            f"{name}研究件号",
                            STUDY_COMPLETE,
                            "目录与同名特性研究页写的是同一个零件号",
                            f"{name}研究页写的零件号是{other}，本册目录写的是{part}",
                            ("本册目录", part, part_operands[part]),
                            ("同名特性研究页", other, stated[other]),
                        )
                    )
        if ambiguous:
            continue
        # The directory may list one name on several rows, one study page each (776 毛坯: four 2#螺栓孔 rows and
        # pages). As many pages as rows pair one to one; any other several cannot be told apart.
        if len(found) > 1 and len(found) != len(local.get(name, ())):
            gaps.append(f"“{name}”对应多张研究页，未能逐一确认。")
            continue
        if not found or not all(any(k in report.values for k in _STATISTICS) for _, report in found):
            if read.pdf:
                gaps.append(f"“{name}”的PDF研究页未能确认。")
            else:
                observation = f"{at}“{name}”在本册没有对应的可读Cpk/Ppk研究页"
                missing_studies.append(observation)
                # The directory specifies the obligation; it does not locate an absent study. A readable
                # wrong-part candidate *does* establish a narrower conflict, not proof of absence.
                shown_by: list[Violated] = []
                if not found:
                    shown_by.extend(wrong_parts)
                else:
                    for study_sheet, candidate in found:
                        if any(k in candidate.values for k in _STATISTICS):
                            continue
                        for key in _STATISTICS:
                            err = candidate.errors.get(key)
                            if isinstance(err, Place) and err.cell:
                                shown_by.append(_defect(read, f"{name}/{study_sheet.title}/{key}", "该特性的能力研究页给出Cpk或Ppk实测值", _bare(err), STUDY_COMPLETE, (read.facts.cite(*err.cell),)))
                outcomes.extend(shown_by or [_defect(read, f"study/{name}", "该特性的本册研究页给出Cpk或Ppk实测值", observation, STUDY_COMPLETE)])
        else:
            for _, report in found:
                for key in _STATISTICS:
                    if ref := report.cells.get(key):
                        read.cite(*ref)
    outcomes.extend(_gap("study-open", "本册的研究页", text) for text in gaps[:3])
    return _part(
        read,
        *outcomes,
        summary=f"按同零件号PGQP1核对{len(expected)}项，目录覆盖。定量过程特性的本册研究页均有可读Cpk或Ppk。",
        notes=("报告未齐套：" + "；".join(missing_studies),) if missing_studies else (),
    )


def expected_rows(sheet: Sheet, *, process_only: bool):
    h = declared_header(sheet, PLAN_SECTION, *(("process",) if process_only else ("name", "sc")))
    if not h and process_only:
        # Without a process column, the parameters the 关键工序 section writes for a process count as process
        # characteristics to cover (revision 6). A parameter named with its unit, with or without its value written
        # beside it, is read; free wording ("监控刀具寿命、转速") is not split, so the read set is not exhaustive.
        certain = read_named_parameters(
            sheet,
            {"operation": {"process/工艺", "工艺"}, "description": {"description/描述", "工艺描述"}},
            stop=("3.specialrequirements", "3.特殊要求"),
            pattern=r"\s*([一-鿿]{2,16})\s*\((?:m?pa|kpa|bar|mm|°c|°f|rpm|nm)\)\s*(?:[:：]?\s*[+-]?\d+(?:\.\d+)?(?:\s*[-~～至]+\s*[+-]?\d+(?:\.\d+)?)?)?\s*",
        )
        if certain:
            return certain, False
    if not h:
        raise unable("PGQP1没有可逐项辨认的过程特性列或特殊特性标记列；工序名/是否做能力研究的勾选不能代替特性。")
    start, cols = h
    rows: dict[str, tuple[str, bool | None]] = {}
    for vals in column_rows(sheet, start, cols, stop=("5.productaudit", "5，产品审核", "5.产品审核")):
        name_cell = vals.get("name")
        if process_only:
            mc = vals["process"]
            mark = compact(mc.value)
            if mark in _EMPTY or mark in _PROC or mark in {"否", "no", "普通"}:
                continue
            if name_cell is not None and mark not in _MARK and mark != compact(name_cell.value):
                raise unable(f"PGQP1 {mc.coordinate}的过程特性标记或名称与特性栏关系不明。")
            if mark not in _MARK:
                name_cell = mc  # a named process characteristic, rather than a flag
        else:
            mc = vals["sc"]
            mark = compact(mc.value)
            if mark in _SC:
                continue
            if mark in {"否", "no", "普通"}:
                if solid_fill(mc) in _YELLOW:
                    raise unable(f"PGQP1 {mc.coordinate}明写普通特性但同时标黄，标记有矛盾。")
                continue
            # A flag, or a specification written straight under the SC column with or without a fill (revision 6),
            # makes the row a special characteristic. An empty SC cell does when filled yellow (product owner,
            # 2026-11-24); unfilled it is an ordinary row; any other fill is no confirmed convention.
            if mark in _EMPTY:
                fill = solid_fill(mc)
                if fill is None or fill in _WHITE:
                    continue
                if fill not in _YELLOW:
                    raise unable(f"PGQP1 {mc.coordinate}不是可确定的特殊特性标志；空白格的填色未经说明不能当作标记。")
        if not name_cell or compact(name_cell.value) in _EMPTY:
            raise unable(f"PGQP1 {mc.coordinate}对应特性未读出。")
        name = compact(name_cell.value)
        category = compact(vals["nature"].value) if "nature" in vals else ""
        qualitative = True if category in _QUAL else False if category in {"定量", "quantitative"} else None
        if name in rows and rows[name][1] != qualitative:
            raise unable(f"PGQP1 {mc.coordinate}“{name}”有不一致的特性类型。")
        rows[name] = (name_cell.coordinate, qualitative)
    return rows, True


@dataclass(frozen=True)
class DirectorySources:
    expected: dict[str, tuple[str, bool | None]]
    local: dict[str, list[tuple[str, str, bool]]]
    observed: set[str]
    possible: set[str]
    wholly_unread: bool
    exhaustive: bool
    plan_sheet: Sheet
    scope_gaps: tuple[str, ...]
    directory_scopes: tuple[EvidenceSource, ...]


def directory_sources(read: ReportTableReads, *, process_only: bool) -> DirectorySources | ClauseProof:
    ctx = read.scope
    plans = read.batch_files(_PGQP1)
    if not plans and read.unavailable(_PGQP1):
        return _open(read, "pgqp1-unavailable", "采购件质量计划", "同批有未能读取的资料，尚不能确认是否已提交采购件质量计划。")
    if not plans:
        # None of the type is in the batch: one PGQP1 is missing whichever part is submitted, as every clause needing
        # it says; a part number is named only when PGQP1s are there but none is this part's (below). The report's own
        # directory is still read first, as before: what it reads and how it fails are this clause's.
        try:
            read.directory(ctx)
        except GuardStop as stop:
            if stop.decision != Decision.UNABLE:
                raise
        read.need("采购件质量计划（PGQP1）")
        return _supplied(read, [], ("同批次没有《采购件质量计划》独立文件（整份未交）",))
    own = read.directory(ctx)
    if not own:
        if read.pdf or read.scope.workbook is None:
            return _open(read, "directory-unread", "过程能力报告的目录", "原件目录未能完整定位，不能确定是否缺页。")
        return _proof(read, [_defect(read, "directory-page", "过程能力分析报告包含目录页", "过程能力报告没有目录页。", DIRECTORY_PAGE)])
    part, family, local = own
    if not part:
        return _open(read, "directory-part", "报告目录的零件号", "报告目录未能唯一确定零件号码。")
    union = set(local)
    directory_scopes = list(read.directory_scope(ctx))
    all_directories_located = bool(directory_scopes)
    unclear = read.unavailable("过程能力研究")
    possible_names = set()
    for item in read.batch_files("过程能力研究"):
        if not read.is_table(item):
            unclear = True
            continue
        with read.reading(item, REPORT_LAYOUTS):
            other = read.directory(ctx)
            if other is None:
                # A report without a directory cannot be counted as a qualifying volume.
                continue
            opart, ofamily, rows = other
            if not opart or (opart == part and (not family or not ofamily)):
                possible_names.update(rows)
            elif opart == part and ofamily == family:
                union.update(rows)
                related_scope = read.directory_scope(ctx)
                all_directories_located = all_directories_located and bool(related_scope)
                directory_scopes.extend(related_scope)
    expected = None
    unknown_plans = read.unavailable(_PGQP1)
    scope_gaps = ["同批有未能读取的资料，尚不能确认PGQP1覆盖范围"] if unknown_plans else []
    for item in plans:
        source = f"《{original_name(item)}》"
        try:
            with read.reading(item, PLAN_LAYOUTS, ("PGQP1",)):
                for ws in ctx.workbook.worksheets:
                    if compact(ws.title) != "pgqp1":
                        continue
                    sheet = Sheet(ctx, ws)
                    p = read.identity(sheet, PART_LABELS)
                    if not p:
                        scope_gaps.append(f"{source}PGQP1零件号未能唯一读取")
                        continue
                    if p != part:
                        continue
                    if expected is not None:
                        return _open(read, "pgqp1-ambiguous", "采购件质量计划", "同零件号有多个PGQP1，不能确定有效基准。")
                    expected, exhaustive = expected_rows(sheet, process_only=process_only)
                    plan_sheet = sheet
                    for position, _category in expected.values():
                        cell = ws[position]
                        read.cite(sheet, cell.row, cell.column)
        except GuardStop as stop:
            if stop.decision != Decision.UNABLE:
                raise
            scope_gaps.append(source + stop.message.rstrip("。"))
        if gap := read.facts.coverage_gap(item):
            scope_gaps.append(source + gap.rstrip("。"))
    if expected is None and scope_gaps:
        return _open(read, "pgqp1-scope", "同零件号的PGQP1范围", "尚不能确认同零件号的PGQP1范围：" + "；".join(scope_gaps) + "。")
    if expected is None:
        read.need("采购件质量计划（PGQP1）", part=part)
        return _supplied(read, [], (f"同批没有零件号{part}的独立PGQP1表",))
    return DirectorySources(expected, local, union, possible_names, unclear, exhaustive, plan_sheet, tuple(scope_gaps), tuple(directory_scopes) if all_directories_located else ())


def compare_coverage(read: ReportTableReads, scoped: DirectorySources, absent: set[str], quote: str) -> ClauseProof:
    gaps = [_gap("pgqp1-scope-open", "PGQP1的覆盖范围", text) for text in scoped.scope_gaps]
    if absent:
        if absent <= scoped.possible or scoped.wholly_unread:
            outcomes: list[PointOutcome] = [_gap("directory-merge", "同套报告的目录", "目录尚缺条目，但同批报告分册的归属未核实，不能确认合并范围。")]
        else:
            lacking = [name for name in scoped.expected if name in absent - scoped.possible]
            outcomes = []
            # Quote each name as PGQP1 writes it; the compacted key only matches. A parameter split out of a 关键工序
            # description cell is quoted by its name, itself a fragment of that cell, not by the whole description.
            written = {}
            for name in lacking:
                raw = str(scoped.plan_sheet.ws[scoped.expected[name][0]].value).strip()
                written[name] = raw if compact(raw) == name else name
            for name in lacking:
                cell = scoped.plan_sheet.ws[scoped.expected[name][0]]
                required = read.facts.cite(scoped.plan_sheet, cell.row, cell.column)
                # The expected item and the checked directory scopes establish a coverage defect.
                # The PGQP1 source is not the place to edit; there is no existing row to point to.
                outcomes.append(
                    _defect(
                        read,
                        f"directory/{name}",
                        f"过程能力分析报告目录按PGQP1写的名称列出“{written[name]}”",
                        f"目录没有列出“{written[name]}”",
                        quote,
                        (required, *scoped.directory_scopes),
                    )
                )
            listed = "、".join(f"{scoped.expected[name][0]}“{written[name]}”" for name in lacking[:5]) + (f"等{len(lacking)}项" if len(lacking) > 5 else "")
            return _part(read, *outcomes, *gaps, notes=(f"PGQP1 {listed}没有按PGQP1写的名称出现在同套已核实的目录中，请在过程能力分析报告目录中补列",))
    elif not scoped.exhaustive:
        outcomes = [_gap("directory-parameters", "PGQP1的过程参数", "PGQP1的已读过程参数有目录记录，但工艺描述未能拆出完整特性集合。")]
    elif not scoped.expected:
        outcomes = [_gap("directory-scope", "PGQP1的适用条目", "PGQP1中没有可确认的适用条目，不能按空范围通过。")]
    else:
        return _part(read, *gaps, summary=f"按同零件号PGQP1核对{len(scoped.expected)}项，目录覆盖。")
    return _part(read, *outcomes, *gaps)


def report_part(read: ReportTableReads) -> str | None:
    """The part number this report's directory states, written as it is apart from layout spaces."""
    try:
        own = read.directory(read.scope) if read.scope.workbook is not None else None
    except GuardStop as stop:
        if stop.decision != Decision.UNABLE:
            raise
        return None
    return layout_id(own[0]) if own and own[0] else None


def drawing_identity(read: ReportTableReads, item: AuditInput, pages: list | None = None) -> tuple[str, set[str], str, str]:
    """(kind, material number, where, field) of a PDF by its first drawing page (materials.drawing_identity)."""
    if pages is None:
        try:
            pages = read.drawing_page_types(item)
        except GuardStop as stop:
            if stop.decision == Decision.ERR:
                raise
            return "open", set(), stop.message, ""
    return drawing_identity_of(pages)


@clause("PCE:6", title="图纸定量特殊特性纳入能力研究且规格一致", formats=FORMATS, read=read_report_tables)
def complete_key_agreement(read: ReportTableReads) -> ClauseProof:
    ctx = read.scope
    group = read.batch
    drawings: list[AuditInput] = []
    unresolved: list[str] = []
    read_pages: dict[str, list] = {}
    if group is not None:
        if read.unavailable(*_DRAWING):
            unresolved.append("同批次有无法读取的原件，尚不能排除其中有图纸")
        typed = {item.audit_id for items in group.by_doc_type.values() for item in items}
        for kind, items in group.by_doc_type.items():
            if any(t in compact(kind) for t in _DRAWING):
                drawings.extend(item for item in items if item.audit_id != read.target.audit_id)
        # An original of no recognised type is a drawing only when its own page shows a title block with its
        # drawing number; a titled parts list is not one; anything else stays open.
        for item in group.by_audit_id.values():
            if item.audit_id == read.target.audit_id or item.audit_id in typed:
                continue
            try:
                pages = read.drawing_page_types(item)
            except GuardStop as stop:
                if stop.decision == Decision.ERR:
                    raise
                pages = [{"kind": "unknown", "where": stop.message}]
            kinds = {page["kind"] for page in pages}
            if "drawing" in kinds:
                read_pages[item.audit_id] = pages
                drawings.append(item)
            elif kinds != {"parts_list"}:
                unresolved.extend(page["where"] for page in pages if page["kind"] == "unknown")
        if unresolved and not drawings:
            return _open(read, "drawing-types", "同批次原件的类型", "同批次有未识别类型的原件，尚不能从原件确认是否为图纸：" + "、".join(unresolved[:4]) + "；不能排除其中有图纸。")
    if not drawings:
        return _not_applicable(read, "同批次未提交图纸，本条无判定对象（缺件仅在包级计数）。")
    # A drawing whose title block states another number, compared as written (layout spaces aside), is another part's
    # drawing: for this report the batch then holds no drawing of its own part.
    part = report_part(read)
    if part:
        own, foreign = [], []
        for item in drawings:
            kind, numbers, _where, field = drawing_identity(read, item, read_pages.get(item.audit_id))
            if kind == "parts_list":
                continue
            if kind == "drawing" and part not in numbers:
                foreign.append(f"《{original_name(item)}》{field}{'、'.join(sorted(numbers))}")
            else:
                own.append(item)
        if not own:
            if unresolved:
                return _open(read, "drawing-types", "同批次原件的类型", "同批次有未识别类型的原件，尚不能从原件确认是否为图纸：" + "、".join(unresolved[:4]) + "；不能排除其中有本零件的图纸。")
            basis = f"同批图纸{'；'.join(foreign)}，与本报告零件号{part}不同，不是本零件的图纸；" if foreign else "同批归为图纸的原件只有零件清单；"
            return _not_applicable(read, f"{basis}同批没有提交本零件的图纸，本条无判定对象（缺件仅在包级计数）。")
        drawings = own
    # A PDF watermark or OCR numbers cannot establish an exhaustive drawing baseline. The
    # narrow structured path requires a drawing explicitly enumerating all marked characteristics.
    if len(drawings) != 1 or not read.is_table(drawings[0], formats=frozenset({".xlsx"})):
        return _open(read, "drawing-items", "图纸的全部标注", "图纸的全部标注、对象和名义值/上下公差未能逐项读取，不能从目录或相同上下限推定通过。")
    if read.pdf:
        return _open(read, "study-pdf", "PDF能力研究的特性与公差", "尚未逐页读取PDF能力研究的特性与公差。")
    directories = read.directory(ctx)
    part = directories[0] if directories else None
    inventory_gaps: dict[str | None, list[str]] = {}
    studies = read.report_studies(ctx, inventory_gaps=inventory_gaps)
    with read.reading(drawings[0], REPORT_LAYOUTS):
        sheet = single(read.sheets())
        if sheet is None:
            return _open(read, "drawing-table", "图纸的特殊特性标注表", "图纸未能识别为完整的特殊特性标注表。")
        # Without a part-number field, the drawing's 图号 states its part number (identity.drawing_parts).
        part_field = read.labelled(sheet, PART_LABELS)
        numbers = set() if part_field else read.identities(sheet, DRAWING_NUMBER_LABELS)
        drawing_part = single(tuple(drawing_parts(read.identities(sheet, PART_LABELS), numbers, part_field=part_field)))
        if part and drawing_part and drawing_part != layout_id(part) and not unresolved:
            return _not_applicable(read, f"同批图纸零件号{drawing_part}与本报告零件号{part}不同，不是本零件的图纸；同批没有提交本零件的图纸，本条无判定对象（缺件仅在包级计数）。")
        if not part or not drawing_part or drawing_part != layout_id(part):
            return _open(read, "drawing-part", "图纸与能力研究的零件号", "图纸和能力研究的零件号未核实一致。")
        # The strict same-row read disallows two nominal or tolerance columns from
        # being collapsed to the first match by a general layout resolver.
        spec_keys = ("nom", "up", "low")
        spec_roles = ("图纸:combined", *(f"图纸:{k}" for k in spec_keys))
        located = strict_section(sheet, DRAWING_SECTION, "图纸:name", "图纸:nature", optional=spec_roles, unit_roles=spec_roles)
        if located is None:
            return _open(read, "drawing-header", "图纸特性明细的表头", "未定位图纸特性明细的表头。")
        section, columns = located
        header_row = section.resolved.header_row
        titles = {compact(title) for title in ctx.resource.sheets[DRAWING_TABLE].include_keywords}
        if compact(sheet.title) not in titles and not any(compact(cell.value()) in titles for cell in sheet.scan_non_empty(row_min=1, row_max=header_row, col_min=1, col_max=sheet.ws.max_column)):
            return _open(read, "drawing-declared", "图纸的特殊特性标注表", "图纸原件未声明可逐项核对的全量特殊特性标注表。")
        incomplete, count = list(unresolved), 0
        outcomes: list[PointOutcome] = []
        said: list[str] = []
        sheet_units = read.declared_units(sheet, header_row - 1) if header_row > 1 else ()
        rows = []
        for row in section.rows_from(columns, allow_unresolved_anchors=True):
            name_cell = row.observation("图纸:name")
            nature_cell = row.observation("图纸:nature")
            rows.append((row, compact(name_cell.value) if name_cell.state == "known" else "", compact(nature_cell.value) if nature_cell.state == "known" else ""))
        quantitative = {"定量", "quantitative"}
        # Only rows that could describe a quantitative characteristic compete for the same study.
        # An unread name can match any row; an unread type with a known name affects only that name.
        competing = Counter(name for _row, name, typ in rows if name not in _EMPTY and typ not in _QUAL)
        unknown_names = any(name in _EMPTY and typ not in _QUAL for _row, name, typ in rows)
        for row, name, typ in rows:
            if typ in _QUAL:
                continue
            if name in _EMPTY:
                position = columns["图纸:name"].header_col
                read.cite(sheet, row.row_index, position)
                incomplete.append(f"{sheet.ws.cell(row.row_index, position).coordinate}的特性名称未读出")
                continue
            at = f"{row.cell('图纸:name').coordinate}“{name}”"
            if typ not in quantitative:
                position = columns["图纸:nature"].header_col
                read.cite(sheet, row.row_index, position)
                incomplete.append(f"{at}的{sheet.ws.cell(row.row_index, position).coordinate}未明确类型")
                continue
            count += 1
            candidates = studies.get(name, [])
            uncertain_studies = inventory_gaps.get(name, [])
            if not candidates:
                uncertain_studies = uncertain_studies + inventory_gaps.get(None, [])
            if uncertain_studies:
                incomplete.append(f"{at}对应的原件研究页尚未核实完整：" + "、".join(uncertain_studies))
                continue
            if not candidates:
                # The drawing row identifies the obligation, not where the missing study would be.
                # The absence stays in the reason unless the searched report inventory can be cited.
                named_at = read.facts.cite(sheet, row.row_index, columns["图纸:name"].header_col)
                outcomes.append(_defect(read, f"{name}/study", "图纸上的定量特殊特性有对应的能力研究页", f"没有对应研究页：{at}", DRAWING_COVERAGE, (named_at,)))
                continue
            if unknown_names or competing[name] > 1:
                incomplete.append(f"{at}图纸有未核实名称或同名的潜在定量特性，不能唯一匹配研究页")
                continue
            # Scope the candidates before comparing tolerances. Never pick among
            # same-name pages by whichever nominal or tolerance would pass.
            peers = []
            for study_sheet, report in candidates:
                stated = read.identities(study_sheet, PART_LABELS, full_sheet=True)
                if not stated or {layout_id(value) for value in stated} == {drawing_part}:  # within this already identified report
                    peers.append((study_sheet, report))
            peer = single(peers)
            if peer is None or len(peers) != len(candidates) or not any(key in peer[1].values for key in _STATISTICS):
                incomplete.append(f"{at}的同件号实测研究值未能唯一核实")
                continue
            study_sheet, report = peer
            drawn_components: list[LocatedComponents] = [{} for _ in spec_keys]
            for role in spec_roles:
                if role not in columns:
                    continue
                fact = read.field(row, role)
                if fact.state == "blank":
                    continue
                units = sheet_units + ((TextAt(fact.unit, fact.header),) if fact.unit and fact.header else ())
                spec = parse_spec(TextAt(fact.value, fact.source), units=units, diameter=role in {"图纸:nom", "图纸:combined"}).value if fact.state == "known" else None
                key = role.split(":")[1]
                if key == "combined" and spec and spec.components() is not None:
                    for seen, operand in zip(drawn_components, spec.operands):
                        seen.setdefault(operand.key(), operand_sources(operand))
                elif key in spec_keys and spec and spec.form == "scalar":
                    drawn_components[spec_keys.index(key)].setdefault(spec.operands[0].key(), operand_sources(spec.operands[0]))
                elif fact.state in {"known", "unresolved"}:
                    incomplete.append(f"{at}的{'组合规格' if key == 'combined' else role}尚未核实")
            for key in _STATISTICS:
                if ref := report.cells.get(key):
                    read.cite(*ref)
            observed_components, unread_fields = read.research_components(study_sheet)
            if unread_fields:
                incomplete.append(f"{at}的研究页规格尚未核实：" + "、".join(unread_fields))
            drawn = tuple(single(tuple(values)) for values in drawn_components)
            observed = tuple(single(tuple(values)) for values in observed_components)
            # Fully located different dimensions are different specifications.
            # A missing or disputed unit contributes no comparable value.
            comparisons = tuple(None if x is None or y is None else x == y for x, y in zip(drawn, observed))
            roles = ("名义值", "上公差", "下公差")
            open_fields = "、".join(role for role, agrees in zip(roles, comparisons) if agrees is None)
            failed_fields = "、".join(role for role, agrees in zip(roles, comparisons) if agrees is False)
            conflicts = "、".join(role for role, xs, ys in zip(roles, drawn_components, observed_components) if len(xs) > 1 or len(ys) > 1)
            open_reason = f"{open_fields}尚未核实" + (f"（{conflicts}有矛盾取值）" if conflicts else "")
            details = "；".join(
                f"{role}：图纸 {format_amount(x)}，研究页 {format_amount(y)}" for role, x, y, agrees in zip(roles, drawn, observed, comparisons) if x is not None and y is not None and agrees is False
            )
            agreement = all_of(comparisons)
            if agreement is None:
                incomplete.append(f"{at}{open_reason}，不把单侧上限补为零")
            elif agreement is False:
                said.append(f"{at}{failed_fields}不一致（{details}）")
                for role, x, y, xs, ys in zip(roles, drawn, observed, drawn_components, observed_components):
                    if x is not None and y is not None and x != y:
                        left, right = xs[x], ys[y]
                        outcomes.append(
                            _conflict_or_scope(
                                read,
                                f"{name}/{role}",
                                f"{name}：{role}",
                                DRAWING_SPEC,
                                f"研究页的{name}{role}与图纸相同",
                                f"{role}：图纸 {format_amount(x)}，研究页 {format_amount(y)}",
                                ("图纸", _plain(x[1]), left[0] if left else None),
                                ("研究页", _plain(y[1]), right[0] if right else None),
                                (*left[1:], *right[1:]),
                            )
                        )
                if open_fields:
                    incomplete.append(f"{at}{open_reason}")
    open_items = [_gap(f"drawing-open/{index}", "图纸与研究页的规格比对", text) for index, text in enumerate(incomplete)] or (
        [_gap("drawing-items", "图纸的定量特殊特性", "未找到可逐项核实的定量产品特殊特性。")] if not count else []
    )
    if any(isinstance(outcome, Violated) for outcome in outcomes):
        return _proof(read, [*outcomes, *open_items], (*said, "目录记录不代替研究页，不按相同上下限替代逐项比较"))
    if open_items:
        return _proof(read, open_items)
    return _met(read, f"图纸列明的{count}项定量特殊特性均有独立研究页及实测指数；名义值（去直径符号）、上公差和带符号的下公差逐项相同。")
