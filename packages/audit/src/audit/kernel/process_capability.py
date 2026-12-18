"""Compare observed quantities, coverage, and paired specification fields."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Any, Literal

from audit.checker_lib.uaes.capability import (
    _EMPTY,
    _PGQP1,
    _QUAL,
    PART_LABELS,
    PLAN_LAYOUTS,
    REPORT_LAYOUTS,
    Report,
    ReportTableReads,
    SampleCount,
    StudyRegion,
    _placed,
    column_rows,
    counted_fields,
    declared_header,
    header_mentions,
    metric,
    read_named_parameters,
    solid_fill,
    summary_cell,
    summary_headers,
    target_table_rows,
)
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.identity import DRAWING_NUMBER_LABELS, drawing_parts
from audit.checker_lib.uaes.materials import drawing_identity as drawing_identity_of
from audit.checker_lib.uaes.materials import layout_id, untyped_drawings
from audit.checker_lib.uaes.process_capability_rules import _STATISTICS, PPK_MISSING, SUMMARY_CPK_BLANK, SUMMARY_PPK_BLANK, SUMMARY_REQUIRED, SUMMARY_ROW
from audit.checker_lib.uaes.resources.capability import _NAME, _PROC, DRAWING_SECTION, DRAWING_TABLE, MEASURED_FIELDS, PLAN_SECTION, SUMMARY_FIELDS
from audit.clause_execution import active_clause
from audit.contracts import AuditInput
from audit.engine.rule_engine import Decision, ReadAbort, Sheet
from audit.engine.rule_engine.context import unable
from audit.kernel.table_receipts import observed_conflict, table_met, table_not_applicable, table_proof, table_supplied, table_unread
from audit.kernel.table_receipts import table_gap as _gap
from audit.models import EvidenceSource, ExcelCell, ModelObservation, NormalizedBox
from audit.proofs import (
    BoundsCriterion,
    ClauseProof,
    DirectoryCoverage,
    DrawingCoverage,
    Met,
    PerformanceLimit,
    PointOutcome,
    ProcessLimits,
    ReadScope,
    RelationCheckpoint,
    ResultsOrPlan,
    SupplyDefect,
    TableHeader,
    Undetermined,
    Violated,
    observed_defect,
    proof_all,
)
from audit.tools import survey
from audit.tools.audit_diagnostics import LocatedComponents, operand_sources
from audit.tools.audit_ir import Read, Unread, check_scalar
from audit.tools.batch import kind_matches, original_name, related_files, unidentified_files, version_of
from audit.tools.compare import all_of, any_of, compact, inline_field_value, missing, part_number_in_excerpt
from audit.tools.part_consensus import has_batch_part_consensus
from audit.tools.quantity_ir import TextAt, format_amount, parse_spec
from audit.tools.read import worksheets
from audit.tools.records import single
from audit.tools.table_layout import strict_section

_SC = {"sc/特殊特性", "特殊特性", "特殊特性标识", "特殊特性标记"}
_WHITE = {"FFFFFFFF", "00FFFFFF", "theme:0"}
_YELLOW = {"FFFFFF00", "00FFFF00"}
_MARK = {"√", "✓", "x", "*", "是", "yes", "sc", "cc", "kc", "k", "g", "s", "★", "●"}

# Exact passages of the frozen clause texts (preset_rules.json); a proof may only quote the rule it was made for.
DIRECTORY_PAGE = "过程能力分析报告必须包含目录页"
STUDY_COMPLETE = "目录有记录、报告内无对应研究页或研究页无可读能力值的，按“报告未齐套”判不通过"
DRAWING_COVERAGE = "均须能在能力研究报告中找到对应研究页；缺失即不通过"
DRAWING_SPEC = "名义值、上公差、下公差须分别数值相同"
DRAWING_PART_MISMATCH = "同批次已提交图纸，但其零件号（物料编号）与本文件不一致、且同批次送审资料无据证实总成与子件或版本对应关系的，按比对源错配判不通过"


def _written_part(part: str, source: EvidenceSource | None) -> str:
    if source is None:
        return part
    pattern = r"\s*".join(map(re.escape, "".join(part.split())))
    hit = re.search(pattern, source.excerpt)
    return hit.group(0).strip() if hit else part


def _part(read: ReportTableReads, *outcomes: PointOutcome, summary: str = "", notes: Iterable[str] = ()) -> ClauseProof:
    """One independent requirement of a clause: its defects and open readings, or a passing witness to be kept only if every part passes."""
    if outcomes:
        return ClauseProof(outcomes=outcomes, notes=tuple(notes))
    if not summary:
        return table_unread(read, "unverified", "审核范围", "未能核实本项要求。")
    return table_met(read, summary, notes)


def _combined(read: ReportTableReads, *parts: ClauseProof, passed: str = "") -> ClauseProof:
    """All requirements are required: proven defects survive open readings, and an unverified requirement cannot pass."""
    joined = proof_all(*parts)
    if joined.status == "PASS":
        return table_met(read, passed or "；".join(part.derive_reason().rstrip("。") for part in parts) + "。", joined.notes)
    return table_proof(read, joined.outcomes, joined.notes)


def _plain(amount: Fraction) -> str:
    """The written magnitude of a normalised amount: the number a cell shows, without its unit."""
    return format((Decimal(amount.numerator) / Decimal(amount.denominator)).normalize(), "f")


def _metric_proof(read: ReportTableReads, report: Report, field: str, plan: ProcessLimits | PerformanceLimit) -> ClauseProof:
    criterion = plan.fields[field]
    if field == "读数次数" and isinstance(plan, ProcessLimits):
        quote = f"样本数量{plan.count_term} {criterion.lower}"
    else:
        quote = f"即 {field} {'≥' if criterion.lower_inclusive else '>'} {criterion.lower}"
    point_id = f"{report.where}/{field}"
    value = report.values.get(field)
    source = read.metric_source(report, field)

    samples = read.measured_count(report) if field == "读数次数" else None
    if samples is not None:
        sources = samples.sources + ((source,) if source else ())
        if samples.maximum is None or not samples.sources:
            return ClauseProof(outcomes=(_gap(point_id, field, "实测区域未读清或无法唯一对应本报告。", sources),))
        enough_possible = criterion.accepts(str(samples.maximum))
        enough_confirmed = criterion.accepts(str(samples.minimum))
        if not enough_possible and (value != samples.maximum or source is None):
            observation = f"{report.where}实测结果区域有读数的单元格最多{samples.maximum}个，不满足“{quote}”"
            return ClauseProof(outcomes=(observed_defect(point_id, quote, observation, quote, sources),))
        if value is not None and samples.excludes(value):
            return ClauseProof(outcomes=(_gap(point_id, field, f"{report.where}统计读数{value}与实测区域计数不符，需核实统计范围。", sources),))
        if value is None and enough_confirmed:
            return ClauseProof(outcomes=(Met(witnesses=samples.sources, summary=f"{report.where}实测区域至少有{samples.minimum}个读数。"),))
        if enough_possible and not enough_confirmed:
            return ClauseProof(outcomes=(_gap(point_id, field, "有读数单元格的上限不能证明实测样本数。", sources),))
    if field == "Ppk" and report.only_cpk and value is None:
        return ClauseProof(outcomes=(observed_defect(point_id + "/missing", "报告给出Ppk实测值", "只列出Cpk，没有给出Ppk值", PPK_MISSING, (report.ppk_scope,)),))

    fact: Read | Unread
    error = report.errors.get(field)
    if source is None and isinstance(error, Place) and error.cell and not read.pdf:
        source = read.facts.cite(*error.cell)
    label = re.split(r"[:：=]", source.excerpt, maxsplit=1)[0].strip() if source is not None else ""
    inline = inline_field_value(source.excerpt, label) if source is not None and MEASURED_FIELDS.get(compact(label)) == field else None
    if source is not None and inline is not None and (error is not None or metric(inline) == value):
        fact = Read(inline, source, inline_label=label)
    elif source is not None and error is not None:
        fact = Read(source.excerpt, source)
    elif source is not None and value is not None and metric(source.excerpt) == value:
        fact = Read(source.excerpt, source)
    else:
        reason = report.gaps.get(field, f"{field}未能定位到原件中可核验的数值。")
        fact = Unread(read.named(_placed(f"{report.where}：{reason}", reason, report.where)), source)
        point_id += "/unread"
    proof = check_scalar(fact, criterion, point_id=point_id, field=field, rule_quote=quote)
    if samples is not None and isinstance(met := proof.outcomes[0], Met):
        counted = Met(point_id=point_id, witnesses=(*met.witnesses, *samples.sources), summary=met.summary)
        return ClauseProof(outcomes=(counted,), target_checks=proof.target_checks)
    return proof


def _report_proof(read: ReportTableReads, parts: list[ClauseProof], notes: Iterable[str] = ()) -> ClauseProof:
    return proof_all(*parts, scope=ReadScope(total=len(parts), checked=len(parts), searched_sources=read.searched_sources()), notes=tuple(notes))


def minimum_count_and_value(read: ReportTableReads, requirement: ProcessLimits) -> ClauseProof:
    return _report_proof(read, [_metric_proof(read, report, field, requirement) for report in read.read_reports(read.scope) for field in requirement.fields])


def count_reminders(read: ReportTableReads, reports, minimum: int) -> list[str]:
    """Compare a stated plan with the count in exactly the same physical report."""
    reminders = []
    by_sheet = {sheet.title: plans for sheet, plans in counted_fields(read.scope)}
    for report in reports:
        samples = read.measured_count(report)
        if samples is None:
            stated = report.values.get("读数次数")
            source = read.metric_source(report, "读数次数")
            if source is None or stated is None or stated != stated.to_integral_value() or stated < 0:
                continue
            samples = SampleCount((source,), int(stated), int(stated))
        if samples.maximum is None or not samples.sources:
            continue
        ref = report.cells.get("读数次数")
        plans = by_sheet.get(ref[0].title, {}) if ref else {}
        planned = None
        if len(plans) == 1:
            planned, cell = next(iter(plans.items()))
            if ref and samples.excludes(planned):
                read.cite(ref[0], cell.row, cell.column)
                count = samples.minimum if planned < samples.minimum else samples.maximum
                bound = "" if samples.minimum == samples.maximum else "至少" if planned < samples.minimum else "最多"
                reminders.append(f"提醒：{report.where}{cell.coordinate}规定样本数{planned}与本表实际读数{bound}{count}不符")
        elif plans:
            reminders.append(f"{report.where}载明多个不同规定样本数，不能确定计划与实际读数是否相符")
        if samples.maximum < minimum and planned != minimum:
            bound = "" if samples.minimum == samples.maximum else "最多"
            reminders.append(f"提醒：{report.where}规定样本数{minimum}与实际读数{bound}{samples.maximum}不符")
    return reminders


def explicit_minimum_value(read: ReportTableReads, requirement: PerformanceLimit) -> ClauseProof:
    reports = read.indexed_reports(read.scope)
    parts = [_metric_proof(read, report, field, requirement) for report in reports for field in requirement.fields]
    reminders = count_reminders(read, reports, requirement.reminder_count)
    if read.unreadable_pdf():
        parts.append(ClauseProof(outcomes=(_gap("ppk-unobserved", "相关页的Ppk", "另有未读页面，其Ppk未核实。"),)))
    return _report_proof(read, parts, reminders)


def target_overrides(read: ReportTableReads, part: str | None) -> tuple[dict[tuple[str, str], Decimal | None], dict[tuple[str, str], list[EvidenceSource]], list[str]]:
    targets: dict[tuple[str, str], Decimal | None] = {}
    locations: dict[tuple[str, str], list[EvidenceSource]] = {}
    gaps = ["同批有未能读取的采购件质量计划"] if read.unavailable(_PGQP1) else []
    for item in read.batch_files(_PGQP1):
        name_of_source = f"《{original_name(item)}》"
        try:
            with read.reading(item, PLAN_LAYOUTS, ("PGQP1",)):
                for sheet in worksheets(read.scope):
                    other = single(tuple(read.identities(sheet, PART_LABELS, full_sheet=True)))
                    if part and other and part != other:
                        continue
                    for name, key, cell, wanted in target_table_rows(read, sheet):
                        if not part or not other:
                            gaps.append(f"{name_of_source}列有能力目标，但零件号未能唯一核实")
                            break
                        rec = (name, key)
                        locations.setdefault(rec, []).append(read.facts.cite(sheet, cell.row, cell.column))
                        targets[rec] = None if rec in targets and targets[rec] != wanted else wanted
        except ReadAbort as stop:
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


_CPK_HINT = "请在汇总清单填入该特性的CPK目标值和研究页的实测CPK，低于目标的写明反应计划；确实不填CPK的，在反应计划或备注写明原因。"


def row_targets_or_plan(read: ReportTableReads, requirement: ResultsOrPlan) -> ClauseProof:
    outcomes: list[PointOutcome] = []
    notes: list[str] = []
    try:
        passed = check_summary_rows(read, outcomes, notes, requirement)
    except ReadAbort as stop:
        if stop.decision != Decision.UNABLE or not any(isinstance(outcome, Violated) for outcome in outcomes):
            raise
        outcomes.append(_gap("summary-unread", "能力值汇总清单", stop.message))
        passed = ""
    if passed and outcomes and isinstance(outcomes[0], Met):
        outcomes[0] = outcomes[0].model_copy(update={"summary": passed})
    return table_proof(read, outcomes, notes)


class CharacteristicRow(ModelObservation):
    bbox: NormalizedBox
    characteristic: str
    heading: str


class StudyObstruction(ModelObservation):
    kind: Literal["clipped_cell", "graphic", "table", "unknown"]
    fragment: str


class StudySheetLayout(ModelObservation):
    statistics: Literal["one_characteristic", "multiple", "unclear"]
    characteristic_rows: list[CharacteristicRow]
    unread: list[StudyObstruction]


def _native_study_only(region: StudyRegion) -> bool:
    """A plot is not a second table. Ambiguous graphics or table headings require a separate read."""
    if region.graphic_labels is None:
        return False
    if any(re.search(r"[cp]pk", compact(label)) for label in region.graphic_labels):
        return False
    titles = r"目录|目次|汇总|contents|特性名称|特性清单|characteristic|反应计划|[cp]pk(?:目标|结果|实测)"
    return not any(compact(label) in _NAME or re.search(titles, compact(label)) for label in (*region.text.splitlines(), *region.graphic_labels))


def _directory_check(read: ReportTableReads) -> PointOutcome:
    sites: tuple[EvidenceSource, ...] = ()
    if not read.pdf and read.scope.workbook is not None:
        if any(table.get("visual_evidence") for table in read.doc.snapshot["tables"]):
            regions = read.study_regions()
            if regions and all(_native_study_only(region) for region in regions.values()):
                sites = tuple(region.original for region in regions.values())
        else:
            sites = read.inventory()
    if not sites:
        return _gap("directory-unread", "过程能力报告的目录", "原件目录未能完整定位，不能确定是否缺页。", read.searched_sources())
    read.facts.reads.include(sites)
    return observed_defect("directory-page", "过程能力分析报告包含目录页", "过程能力报告没有目录页。", DIRECTORY_PAGE, sites)


def _summary_inventory(read: ReportTableReads) -> list[PointOutcome]:
    # A complete cell inventory alone says nothing about a table drawn on top.
    graphics = not read.pdf and any(table.get("visual_evidence") for table in read.doc.snapshot["tables"])
    sites = [] if graphics else list(read.inventory())
    regions = read.study_regions() if graphics else {}
    if not sites and not regions:
        return [_gap("summary-search", "能力值汇总清单", "原件的表格或图形未能完整读取，尚不能确认是否含能力值汇总清单。", read.searched_sources())]
    gaps: list[PointOutcome] = []
    for title, region in regions.items():
        if _native_study_only(region):
            sites.append(region.original)
            continue
        positions = "、".join(f"{role} 在 {cell}" for role, cell in region.statistics)
        view = survey.read_sheet(
            read.doc,
            title,
            region.area,
            f"只识别版式。整表单元格已读取，纵向统计位于{positions}。图中范围 {region.area}，原生图层位置为{'、'.join(region.graphics) or '无'}。"
            "检查各图层、表格和边缘。statistics 记录图表围绕一个特性、多个特性或不清。"
            "characteristic_rows 逐行抄出横向表格里同一行的特性标识、Cpk 或 Ppk 目标或结果的列头及整图位置 bbox（0..1000 左上右下）。"
            "包括目录、单行、单指数，无此行填 []。纵向统计、规格公差、测量子组和图表曲线不属于这种行。"
            "unread 逐处记录版式无法辨认的图形、疑似表格或不明遮挡。单元格截断用 clipped_cell 并抄连续原文。"
            "能辨明版式时不必读曲线刻度、数据点、控件状态或装饰小字。图内另有表格仍逐行抄录，无法分辨就列入 unread。",
            StudySheetLayout,
        )
        sources = (region.original, view[1]) if view else (region.original,)
        sites.extend(sources)
        if not view:
            reason = "图形尚未核对"
        elif view[0].characteristic_rows:
            reason = "疑有按特性逐行列出的能力值，需核对表头、目标及结果"
        elif view[0].statistics != "one_characteristic":
            reason = "无法确认统计区仅记录一项特性"
        elif any(area.kind != "clipped_cell" or not survey.has_anchor(area.fragment, region.text) for area in view[0].unread):
            reason = "仍有遮挡或截断的内容未能核实"
        else:
            continue
        gaps.append(_gap(f"summary-sheet:{title}", "能力值汇总清单", f"工作表「{title}」{region.area} {reason}，不能确认是否有汇总清单。", sources))
    read.facts.reads.include(tuple(sites))
    return gaps or [observed_defect("summary-missing", "文件包含能力值汇总清单", "文件中没有能力值汇总清单。", SUMMARY_REQUIRED, sites)]


def _written_target(value: Decimal | None) -> BoundsCriterion | None:
    """The rule compares declared goals inclusively. Only an absent goal uses the frozen default."""
    return BoundsCriterion(unit="无量纲", lower=value, require_number=True) if value is not None else None


def check_summary_rows(read: ReportTableReads, outcomes: list[PointOutcome], notes: list[str], requirement: ResultsOrPlan) -> str:
    """The rows' defects and open readings go to ``outcomes``; the summary a passing list earns is returned."""
    ctx = read.scope
    low_rows = unwritten_rows = covered_without_comparison = 0
    opens: list[Undetermined] = []
    saw_summary = False
    if ctx.workbook is None:
        outcomes.append(_gap("summary-unread", "能力值汇总清单", "原件汇总清单未能读出。"))
        return ""

    def sections():
        for sheet in worksheets(ctx):
            headings = list(summary_headers(sheet, _STATISTICS))
            if not headings:
                if "汇总" in compact(sheet.title):
                    opens.append(_gap(f"{sheet.title}/summary-open", "能力汇总的表头", f"“{sheet.title}”疑似能力汇总，但未能核实结果列。"))
                continue
            targets = target_overrides(read, single(tuple(read.identities(sheet, PART_LABELS, full_sheet=True))))
            for band, end in headings:
                try:
                    columns = band.columns(sheet)
                except ReadAbort as stop:
                    if not stop.unread:
                        raise
                    opens.append(_gap(f"{sheet.title}/{band.rows.start}/summary-open", "能力汇总的表头", stop.message))
                    continue
                yield sheet, band.rows, end, columns, targets

    for sheet, heading, end, cols, (overrides, target_sources, target_gaps) in sections():
        ws = sheet.ws
        saw_summary = True
        candidates, unread = read.characteristic_rows(sheet, heading[-1], cols["name"], stop=end)
        rows = []
        results = [cols[key] for key in _STATISTICS if key in cols]
        measurements = results + [cols["t" + key] for key in _STATISTICS if "t" + key in cols]
        independent: dict[int, int] = {}
        for r in candidates:
            cell = summary_cell(sheet, r, cols, "name", candidates)
            name = compact(cell.value) if cell is not None else ""
            # A merged name alone does not create another record in an empty template.
            if cell is not None and cell.row != r:
                marker = next((col for col in measurements if ws.cell(r, col).value not in (None, "") or unread(r, col)), None)
                if marker is None:
                    continue
                independent[r] = marker
            orphaned = [col for col in results if name in _EMPTY and metric(ws.cell(r, col).value) is not None]
            if cell is None or orphaned or cell.data_type == "e" or (name in _EMPTY and unread(cell.row, cell.column)):
                sites = [read.facts.cite(sheet, r, col) for col in (cols["name"], *orphaned)]
                opens.append(_gap(f"{ws.title}/{r}/name", "能力汇总的特性名称", f"{read.place(sheet, r, cols['name'])}特性名称未能核实。", sites))
            elif name not in _EMPTY | _NAME:
                rows.append(r)
        # A reaction-plan or remark column the PDF conversion did not keep is read under its printed header (574's 备注).
        marks = {key: read.pdf_column_marks(sheet, heading, cols, rows, SUMMARY_FIELDS[key]) for key in requirement.alternatives if key not in cols}
        # A completely read header without a CPK column: the list writes no CPK result on any row (m6 PCE-3 review).
        cpk_absent = "Cpk" not in cols and not header_mentions(sheet, heading, cols, "cpk")
        for r in rows:
            cells = {key: summary_cell(sheet, r, cols, key, candidates, rows) for key in cols}
            raw = {key: cell.value if cell is not None else None for key, cell in cells.items()}
            unknown = {key for key, cell in cells.items() if cell is None or (compact(cell.value) in _EMPTY and unread(cell.row, cell.column))}
            name = compact(raw.get("name"))
            at = read.place(sheet, r, cols["name"])
            identity = [read.facts.cite(sheet, r, cols["name"])]
            if r in independent:
                identity.append(read.facts.cite(sheet, r, independent[r]))
            row_evidence = list(identity)
            pending_reaction = False
            reactions: list[EvidenceSource] = []
            written_plans: list[EvidenceSource] = []
            for key in requirement.alternatives:
                if key in cols:
                    record = read.facts.cite(sheet, r, cols[key])
                    if key in unknown:
                        pending_reaction = True
                        reactions.append(record)
                        continue
                    written = cells[key].data_type != "e" and compact(raw[key]) not in _EMPTY
                elif (marked := marks.get(key)) is not None:
                    if (mark := marked[r]) is None:
                        pending_reaction = True
                        continue
                    record = mark
                    written = compact(record.excerpt) not in _EMPTY
                else:
                    continue
                reactions.append(record)
                if written:
                    written_plans.append(record)
            planned = True if written_plans else None if pending_reaction else False

            def established(on_target: bool | None) -> None:
                # A plan is an alternative, not the evidence for a claim that both values met their targets.
                witnesses = tuple(row_evidence) if on_target else (*identity, *written_plans)
                outcomes.append(Met(point_id=f"{ws.title}/{r}/results-or-reaction", witnesses=witnesses))

            def failed_row(reason: str, observation: str, *operands: EvidenceSource, hint: str = "", named: bool = True, quote: str = SUMMARY_ROW) -> None:
                # It is the combined requirement that fails. Do not instruct the supplier to rewrite a
                # measured Cpk, or present the alternative "reaction plan / explanation" as two missing fields.
                seen = f"“{raw['name']}”{observation}" if named else observation
                notes.append(reason + hint)
                condition = "不低于目标值" if requirement.cpk.lower_inclusive else "满足目标要求"
                target = f"CPK、PPK结果都填写且{condition}（目标以PGQP1为准，其次报告自带；都未载明的按{requirement.default_limits}），否则在该行反应计划或备注写明内容"
                outcomes.append(observed_defect(f"{ws.title}/{r}/results-or-reaction", target, seen, quote, (*operands, *row_evidence, *reactions)))

            # No CPK result is not a result at or above its target, whatever the target: the row is not on target.
            cpk_blank = cpk_absent or ("Cpk" in cols and compact(raw.get("Cpk")) in {"", "/"} and "Cpk" not in unknown)
            if cpk_blank and planned is False:
                operand = read.facts.cite(sheet, r, cols["Cpk"] if "Cpk" in cols else cols["name"])
                failed_row(unwritten_cpk(at, raw["name"], cpk_absent), unwritten_cpk_seen(raw.get("Cpk"), cpk_absent), operand, hint=_CPK_HINT, named=not cpk_absent, quote=SUMMARY_CPK_BLANK)
                continue
            if target_gaps:
                # A valid plan on this row satisfies either side of the threshold
                # branch. Otherwise an incomplete higher-precedence source can
                # neither establish default compliance nor disprove it.
                if planned is not True:
                    reason = f"{at}客户能力目标未核全：" + "；".join(dict.fromkeys(target_gaps))
                    opens.append(_gap(f"{ws.title}/{r}/target", "能力汇总的客户目标", reason, (*identity, *reactions)))
                else:
                    covered_without_comparison += 1
                    established(None)
                continue
            below, unresolved = [], []
            comparisons: list[bool | None] = []
            for key, default in requirement.targets:
                if key == "Cpk" and cpk_blank:
                    comparisons.append(False)
                    continue
                target_key = "t" + key
                if (name, target_key) in overrides:
                    target = _written_target(overrides[(name, target_key)])
                    row_evidence.extend(target_sources[(name, target_key)])
                else:
                    stated = raw.get(target_key)
                    column = cols.get(target_key)
                    if column is not None and (compact(stated) not in _EMPTY or target_key in unknown):
                        if column != independent.get(r):
                            row_evidence.append(read.facts.cite(sheet, r, column))
                        target = None if target_key in unknown else _written_target(metric(stated, target=True))
                    else:
                        target = default
                error = cells.get(key) is not None and cells[key].data_type == "e"
                actual = None if error or key in unknown else metric(raw.get(key))
                if key in cols and cols[key] != independent.get(r):
                    row_evidence.append(read.facts.cite(sheet, r, cols[key]))
                if target is None or actual is None:
                    unresolved.append(f"{key}结果显示 Excel 错误 {raw[key]}" if error else f"{key}目标或结果")
                    comparisons.append(None)
                else:
                    accepted = target.accepts(str(actual))
                    comparisons.append(accepted)
                    if not accepted:
                        reason = f"低于目标{target.lower}" if target.lower_inclusive else f"未满足 {key} > {target.lower}"
                        below.append(f"{key}为{actual}，{reason}")
            # A blank Ppk result, or one that only writes "/", is left empty, not an unread value: with Cpk on
            # target and neither a reaction plan nor a remark on the row, the row fails.
            ppk_blank = "Ppk" in cols and compact(raw.get("Ppk")) in {"", "/"} and "Ppk" not in unknown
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
            on_target = all_of(comparisons)
            row_state = any_of((on_target, planned))
            if row_state is False:
                if not below:
                    failed_row(unwritten_cpk(at, raw["name"], cpk_absent), unwritten_cpk_seen(raw.get("Cpk"), cpk_absent), hint=_CPK_HINT, named=not cpk_absent, quote=SUMMARY_CPK_BLANK)
                else:
                    measured = "；".join(below)
                    failed_row(f"能力汇总{at}“{raw['name']}”{measured}，同行没有反应计划或备注。", f"{measured}，没有反应计划或备注")
                continue
            if below:
                low_rows += 1
            elif cpk_blank and row_state:
                unwritten_rows += 1
            elif unresolved and row_state:
                covered_without_comparison += 1
            if row_state is True:
                established(on_target)
            else:
                fields = list(unresolved)
                if pending_reaction:
                    fields.append("反应计划或备注")
                label = "、".join(fields)
                opens.append(_gap(f"{ws.title}/{r}/results-or-reaction", label, f"{at}{label}未能核实。", (*row_evidence, *reactions)))
    if opens:
        outcomes.extend(opens)
        return ""
    if not saw_summary:
        if read.unreadable_pdf() or (read.pdf and read.pdf_mentions("汇总")):
            outcomes.append(_gap("summary-pdf", "PDF汇总清单", "PDF汇总清单结构未能完整读取。"))
        else:
            outcomes.extend(_summary_inventory(read))
        return ""
    checked = len(outcomes)
    if not checked:
        outcomes.append(_gap("summary-rows", "能力汇总的特性行", "能力汇总没有可确认的特性行。"))
        return ""
    if covered_without_comparison:
        return f"能力汇总共核对{checked}行，其中{covered_without_comparison}行结果或目标未核全，但已有反应计划或备注。其他行达到目标或已有反应计划。"
    if low_rows or unwritten_rows:
        shortfall = "低于目标" if requirement.cpk.lower_inclusive else "未达目标"
        counted = "、".join(part for part in (f"{low_rows}行{shortfall}" if low_rows else "", f"{unwritten_rows}行未写CPK结果" if unwritten_rows else "") if part)
        return f"能力汇总共核对{checked}行，{counted}，均有反应计划或备注。"
    return f"能力汇总共核对{checked}行，全部达标，反应计划不适用。"


def directory_marked_records(read: ReportTableReads, requirement: DirectoryCoverage) -> ClauseProof:
    scoped = directory_sources(read, process_only=requirement.records == "process")
    if isinstance(scoped, ClauseProof):
        return scoped
    absent = set(missing(scoped.expected, scoped.observed))
    return _combined(read, compare_coverage(read, scoped, absent, requirement.quote))


def directory_and_record_coverage(read: ReportTableReads, requirement: DirectoryCoverage) -> ClauseProof:
    scoped = directory_sources(read, process_only=requirement.records == "process")
    if isinstance(scoped, ClauseProof):
        return scoped
    directory = compare_coverage(read, scoped, set(missing(scoped.expected, scoped.observed)), requirement.quote)
    try:
        studies = check_local_studies(read, scoped)
    except ReadAbort as stop:
        if stop.decision != Decision.UNABLE or directory.status != "NG":
            raise
        studies = _part(read, _gap("study-unread", "本册的研究页", stop.message))
    return _combined(read, directory, studies, passed=studies.derive_reason())


def check_local_studies(read: ReportTableReads, scoped: DirectorySources) -> ClauseProof:
    expected, local = scoped.expected, scoped.local
    inventory_gaps: dict[str | None, list[str]] = {}
    studies = read.report_studies(read.scope, inventory_gaps=inventory_gaps)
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
        wrong_parts: list[Violated | Undetermined] = []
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
                        observed_conflict(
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
        if inventory_gaps.get(name) or (not found and not wrong_parts and inventory_gaps.get(None)):
            gaps.append(f"“{name}”对应的研究页尚未核实完整。")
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
                shown_by: list[Violated | Undetermined] = []
                if not found:
                    shown_by.extend(wrong_parts)
                else:
                    for study_sheet, candidate in found:
                        if any(k in candidate.values for k in _STATISTICS):
                            continue
                        for key in _STATISTICS:
                            err = candidate.errors.get(key)
                            if isinstance(err, Place) and err.cell:
                                shown_by.append(observed_defect(f"{name}/{study_sheet.title}/{key}", "该特性的能力研究页给出Cpk或Ppk实测值", _bare(err), STUDY_COMPLETE, (read.facts.cite(*err.cell),)))
                outcomes.extend(shown_by or [observed_defect(f"study/{name}", "该特性的本册研究页给出Cpk或Ppk实测值", observation, STUDY_COMPLETE, read.inventory())])
        else:
            for _, report in found:
                for key in _STATISTICS:
                    if ref := report.cells.get(key):
                        read.cite(*ref)
    outcomes.extend(_gap("study-open", "本册的研究页", text) for text in gaps)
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
    # Presence of a directory and submission of PGQP1 are independent. Matching requires both.
    points: list[PointOutcome] = []
    try:
        own = read.directory(ctx)
    except ReadAbort as stop:
        if stop.decision != Decision.UNABLE:
            raise
        own = None
        points.append(_gap("directory-unread", "过程能力报告的目录", stop.message, read.searched_sources()))
    if not own and not points:
        points.append(_directory_check(read))
    if not plans:
        if read.unavailable(_PGQP1):
            points.append(_gap("pgqp1-unavailable", "采购件质量计划", "同批有未能读取的资料，尚不能确认是否已提交采购件质量计划。"))
            return table_proof(read, points)
        read.need("采购件质量计划（PGQP1）", part=own[0] if own and own[0] else None)
        return table_supplied(read, points, ("同批次没有《采购件质量计划》独立文件（整份未交）",))
    if not own:
        return table_proof(read, points)
    part, family, local = own
    if not part:
        return table_unread(read, "directory-part", "报告目录的零件号", "报告目录未能唯一确定零件号码。")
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
                for sheet in worksheets(ctx):
                    if compact(sheet.title) != "pgqp1":
                        continue
                    p = read.identity(sheet, PART_LABELS)
                    if not p:
                        scope_gaps.append(f"{source}PGQP1零件号未能唯一读取")
                        continue
                    if p != part:
                        continue
                    if expected is not None:
                        return table_unread(read, "pgqp1-ambiguous", "采购件质量计划", "同零件号有多个PGQP1，不能确定有效基准。")
                    expected, exhaustive = expected_rows(sheet, process_only=process_only)
                    plan_sheet = sheet
                    for position, _category in expected.values():
                        cell = sheet.ws[position]
                        read.cite(sheet, cell.row, cell.column)
        except ReadAbort as stop:
            if stop.decision != Decision.UNABLE:
                raise
            scope_gaps.append(source + stop.message.rstrip("。"))
        if gap := read.facts.coverage_gap(item):
            scope_gaps.append(source + gap.rstrip("。"))
    if expected is None and scope_gaps:
        return table_unread(read, "pgqp1-scope", "同零件号的PGQP1范围", "尚不能确认同零件号的PGQP1范围：" + "；".join(scope_gaps) + "。")
    if expected is None:
        read.need("采购件质量计划（PGQP1）", part=part)
        return table_supplied(read, [], (f"同批没有零件号{part}的独立PGQP1表",))
    return DirectorySources(expected, local, union, possible_names, unclear, exhaustive, plan_sheet, tuple(scope_gaps), tuple(directory_scopes) if all_directories_located else ())


def compare_coverage(read: ReportTableReads, scoped: DirectorySources, absent: set[str], quote: str) -> ClauseProof:
    gaps = [_gap("pgqp1-scope-open", "PGQP1的覆盖范围", text) for text in scoped.scope_gaps]
    if absent:
        if absent <= scoped.possible or scoped.wholly_unread:
            outcomes: list[PointOutcome] = [_gap("directory-merge", "同套报告的目录", "目录尚缺条目，但同批报告分册的归属未核实，不能确认合并范围。")]
        elif not scoped.directory_scopes:
            outcomes = [_gap("directory-search", "目录特性名称", "目录名称列未能完整核实，不能确定是否漏列。", read.searched_sources())]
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
                    observed_defect(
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


def report_part_with_sources(read: ReportTableReads) -> tuple[str | None, tuple[EvidenceSource, ...]]:
    """The part number this report states (from its directory sheet first, else unified across study sheets) and its cell witnesses."""
    if read.scope.workbook is None:
        return None, ()
    dirs = read.directory_sheets(read.scope)
    if len(dirs) == 1:
        operands: dict[str, EvidenceSource] = {}
        values = read.identities(dirs[0], PART_LABELS, operands=operands)
        raw = single(tuple(values))
        if raw:
            return layout_id(raw), (operands[raw],) if raw in operands else ()
    try:
        own = read.directory(read.scope)
    except ReadAbort as stop:
        if stop.decision != Decision.UNABLE:
            raise
        own = None
    if own and own[0]:
        return layout_id(own[0]), ()
    if not dirs:
        operands = {}
        values = set()
        for sheet in worksheets(read.scope):
            values.update(read.identities(sheet, PART_LABELS, operands=operands))
        if len({layout_id(v) for v in values}) == 1 and values:
            raw = next(iter(values))
            sources = tuple(src for val, src in operands.items() if layout_id(val) == layout_id(raw))
            return layout_id(raw), sources
    return None, ()


def report_part(read: ReportTableReads) -> str | None:
    """The part number this report's directory states, written as it is apart from layout spaces."""
    return report_part_with_sources(read)[0]


def _drawing_part_violation(
    read: ReportTableReads,
    own_part: str,
    own_sources: tuple[EvidenceSource, ...],
    peer: AuditInput,
    peer_part: str,
    peer_source: EvidenceSource | None,
) -> PointOutcome:
    own_site = next((s for s in own_sources if part_number_in_excerpt(own_part, s.excerpt)), own_sources[0] if own_sources else None)
    peer_version = version_of(peer)
    if (
        own_site is not None
        and peer_source is not None
        and has_batch_part_consensus(read.batch, own_version=read.doc.file_version_id, own_part=own_part, peer_version=peer_version, peer_part=peer_part, case_sensitive=True)
    ):
        candidate = SupplyDefect(
            point_id=f"wrong-document:图纸:{own_part}:{peer_source.file_version_id}:{peer_source.locator.model_dump_json()}",
            merge_scope="batch",
            mode="wrong_part",
            document="图纸",
            part_number=own_part,
            found_part_number=peer_part,
            checked_versions=(read.doc.file_version_id, peer_source.file_version_id),
            sources=(own_site, peer_source),
        )
        if candidate.binds_part_pair(read.doc.file_version_id, {}):
            return Violated(defect=candidate)
    own_written = _written_part(own_part, own_site)
    peer_written = _written_part(peer_part, peer_source)
    return observed_conflict(
        f"drawing-part-mismatch:{peer_version}:{peer_part}",
        "零件号",
        DRAWING_PART_MISMATCH,
        "过程能力研究报告与同批图纸的零件号（物料编号）一致",
        f"过程能力研究报告零件号为“{own_written}”，图纸《{original_name(peer)}》零件号（物料编号）为“{peer_written}”，属比对源错配",
        ("过程能力研究报告", own_written, own_site),
        ("图纸", peer_written, peer_source),
        own_sources,
    )


def drawing_identity(read: ReportTableReads, item: AuditInput, pages: list | None = None) -> tuple[str, set[str], str, str]:
    """(kind, material number, where, field) of a PDF by its first drawing page (materials.drawing_identity)."""
    if pages is None:
        try:
            pages = read.drawing_page_types(item)
        except ReadAbort as stop:
            if stop.decision == Decision.ERR:
                raise
            return "open", set(), stop.message, ""
    return drawing_identity_of(pages)


def complete_key_agreement(read: ReportTableReads, requirement: DrawingCoverage) -> ClauseProof:
    ctx = read.scope
    group = read.batch
    drawings: list[AuditInput] = []
    unresolved: list[str] = []
    read_pages: dict[str, list] = {}
    run = active_clause.get()
    recovered: set[str] = set()
    if group is not None:
        if read.unavailable(*requirement.document_types):
            unresolved.append("同批次有无法读取的原件，尚不能排除其中有图纸")
        drawings.extend(related_files(group, read.target.audit_id, requirement.document_types, customer="UAES"))
        if run and run.inspect_tables:
            # Unknown spreadsheets have no PDF title block. Only an explicit declaration
            # of the full feature table can nominate one; unrelated frozen roles stay out.
            eligible = {item.audit_id for item in unidentified_files(group, read.target.audit_id)}
            eligible.update(item.audit_id for kind, files in group.by_doc_type.items() if kind_matches(kind, requirement.document_types, customer="UAES") for item in files)
            eligible.difference_update([read.target.audit_id, *(file.audit_id for file in drawings)])
            titles = {compact(title) for title in ctx.resource.sheets[DRAWING_TABLE].include_keywords}
            for key, item in group.by_audit_id.items():
                if key not in eligible or not read.is_table(item, formats=frozenset({".xlsx"})):
                    continue
                with read.reading(item, REPORT_LAYOUTS):
                    tab = read.drawing_sheet()
                    if tab and compact(tab.title) in titles:
                        recovered.add(key)
                        drawings.append(item)
        classified, pending = untyped_drawings(group, read.target.audit_id, read_image=read.transcribe, witness=read.facts.reads.record, cache={}, known_tables=frozenset(recovered))
        for item, pages in classified:
            drawings.append(item)
            read_pages[item.audit_id] = pages
        unresolved.extend(pending)
        if unresolved and not drawings:
            return table_unread(read, "drawing-types", "同批次原件的类型", "同批次有未识别类型的原件，尚不能从原件确认是否为图纸：" + "、".join(unresolved[:4]) + "；不能排除其中有图纸。")
    if not drawings:
        return table_not_applicable(read, "同批次未提交图纸，本条无判定对象（缺件仅在包级计数）。")
    # A drawing whose title block states another number, compared as written (layout spaces aside), is another part's
    # drawing: for this report the batch then holds no drawing of its own part.
    part, part_sources = report_part_with_sources(read)
    if part:
        own, foreign = [], []
        foreign_items: list[tuple[AuditInput, str, EvidenceSource | None]] = []
        for item in drawings:
            item_pages = read_pages.get(item.audit_id)
            if item_pages is None and str(item.file_url).lower().endswith(".pdf"):
                try:
                    item_pages = read.drawing_page_types(item)
                except ReadAbort as stop:
                    if stop.decision == Decision.ERR:
                        raise
                    item_pages = [{"kind": "unknown", "where": stop.message}]
            if item_pages is not None:
                kind, numbers, _where, field = drawing_identity_of(item_pages)
            else:
                kind, numbers, _where, field = drawing_identity(read, item, None)
            if kind == "parts_list":
                continue
            if kind == "drawing" and part not in numbers:
                foreign.append(f"《{original_name(item)}》{field}{'、'.join(sorted(numbers))}")
                first: dict[str, Any] = next((p for p in (item_pages or ()) if p.get("kind") == "drawing"), {})
                role_key = "part_number" if first.get("part_field") else "number"
                peer_site = first.get("sites", {}).get(role_key)
                for found_num in sorted(numbers):
                    foreign_items.append((item, found_num, peer_site))
            else:
                own.append(item)
        if not own:
            if unresolved:
                return table_unread(read, "drawing-types", "同批次原件的类型", "同批次有未识别类型的原件，尚不能从原件确认是否为图纸：" + "、".join(unresolved[:4]) + "；不能排除其中有本零件的图纸。")
            if not foreign_items:
                return table_not_applicable(read, "同批归为图纸的原件只有零件清单；同批没有提交本零件的图纸，本条无判定对象（缺件仅在包级计数）。")
            violations = [_drawing_part_violation(read, part, part_sources, item, found_num, peer_site) for item, found_num, peer_site in foreign_items]
            note = f"比对源错配：本报告零件号为“{part}”，同批图纸{'；'.join(foreign)}，零件号不一致且无总成与子件或版本对应依据，请核对并统一文件零件号或换交匹配版本"
            return table_proof(read, violations, (note,))
        drawings = own
    # A PDF watermark or OCR numbers cannot establish an exhaustive drawing baseline. The
    # narrow structured path requires a drawing explicitly enumerating all marked characteristics.
    if len(drawings) != 1 or not read.is_table(drawings[0], formats=frozenset({".xlsx"})):
        return table_unread(read, "drawing-items", "图纸的全部标注", "图纸的全部标注、对象和名义值/上下公差未能逐项读取，不能从目录或相同上下限推定通过。")
    if read.pdf:
        return table_unread(read, "study-pdf", "PDF能力研究的特性与公差", "尚未逐页读取PDF能力研究的特性与公差。")
    directories = read.directory(ctx)
    part = directories[0] if directories else None
    inventory_gaps: dict[str | None, list[str]] = {}
    studies = read.report_studies(ctx, inventory_gaps=inventory_gaps)
    inventory = read.inventory()
    with read.reading(drawings[0], REPORT_LAYOUTS):
        sheet = read.drawing_sheet()
        if sheet is None:
            return table_unread(read, "drawing-table", "图纸的特殊特性标注表", "图纸未能识别为完整的特殊特性标注表。")
        # Without a part-number field, the drawing's 图号 states its part number (identity.drawing_parts).
        part_field = read.labelled(sheet, PART_LABELS)
        drawing_operands: dict[str, EvidenceSource] = {}
        raw_parts = read.identities(sheet, PART_LABELS, operands=drawing_operands)
        numbers = set() if part_field else read.identities(sheet, DRAWING_NUMBER_LABELS, operands=drawing_operands)
        drawing_part = single(tuple(drawing_parts(raw_parts, numbers, part_field=part_field)))
        if part and drawing_part and drawing_part != layout_id(part) and not unresolved:
            peer_site = next((src for val, src in drawing_operands.items() if layout_id(val) == drawing_part), None)
            violation = _drawing_part_violation(read, layout_id(part), part_sources, drawings[0], drawing_part, peer_site)
            note = (
                f"比对源错配：本报告零件号为“{part}”，同批图纸《{original_name(drawings[0])}》零件号为“{drawing_part}”，零件号不一致且无总成与子件或版本对应依据，请核对并统一文件零件号或换交匹配版本"
            )
            return table_proof(read, [violation], (note,))
        if not part or not drawing_part or drawing_part != layout_id(part):
            return table_unread(read, "drawing-part", "图纸与能力研究的零件号", "图纸和能力研究的零件号未核实一致。")
        # The strict same-row read disallows two nominal or tolerance columns from
        # being collapsed to the first match by a general layout resolver.
        spec_keys = ("nom", "up", "low")
        spec_roles = ("图纸:combined", *(f"图纸:{k}" for k in spec_keys))
        located = strict_section(sheet, DRAWING_SECTION, "图纸:name", "图纸:nature", optional=spec_roles, unit_roles=spec_roles)
        if located is None:
            return table_unread(read, "drawing-header", "图纸特性明细的表头", "未定位图纸特性明细的表头。")
        section, columns = located
        header_row = section.resolved.header_row
        titles = {compact(title) for title in ctx.resource.sheets[DRAWING_TABLE].include_keywords}
        if compact(sheet.title) not in titles and not any(compact(cell.value()) in titles for cell in sheet.scan_non_empty(row_min=1, row_max=header_row, col_min=1, col_max=sheet.ws.max_column)):
            return table_unread(read, "drawing-declared", "图纸的特殊特性标注表", "图纸原件未声明可逐项核对的全量特殊特性标注表。")
        if run and drawings[0].audit_id in recovered:
            anchor = sheet.ws.cell(header_row, columns["图纸:name"].header_col)
            run.table_headers.append(TableHeader(file_version_id=drawings[0].audit_id, key=ExcelCell(sheet=sheet.title, cell=anchor.coordinate)))
        incomplete, count = list(unresolved), 0
        outcomes: list[PointOutcome] = []
        relations: list[RelationCheckpoint] = []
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
                outcomes.append(observed_defect(f"{name}/study", "图纸上的定量特殊特性有对应的能力研究页", f"没有对应研究页：{at}", DRAWING_COVERAGE, (named_at, *inventory) if inventory else ()))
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
            if peer is None or len(peers) != len(candidates) or not any(key in peer[1].values for key in requirement.metrics):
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
            for key in requirement.metrics:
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
                            observed_conflict(
                                f"{name}/{role}",
                                f"{name}：{role}",
                                DRAWING_SPEC,
                                f"研究页的{name}{role}与图纸相同",
                                f"{role}：图纸 {format_amount(x)}，研究页 {format_amount(y)}",
                                ("图纸", _plain(x[1]), left[0] if left else None),
                                ("研究页", _plain(y[1]), right[0] if right else None),
                                (*left[1:], *right[1:]),
                                criterion=requirement.comparison,
                                target_version=read.doc.file_version_id,
                                relations=relations,
                            )
                        )
                if open_fields:
                    incomplete.append(f"{at}{open_reason}")
    open_items = [_gap(f"drawing-open/{index}", "图纸与研究页的规格比对", text) for index, text in enumerate(incomplete)] or (
        [_gap("drawing-items", "图纸的定量特殊特性", "未找到可逐项核实的定量产品特殊特性。")] if not count else []
    )
    if any(isinstance(outcome, Violated) for outcome in outcomes):
        return table_proof(read, [*outcomes, *open_items], (*said, "目录记录不代替研究页，不按相同上下限替代逐项比较"), relation_checks=tuple(relations))
    if outcomes or open_items:
        return table_proof(read, [*outcomes, *open_items])
    return table_met(read, f"图纸列明的{count}项定量特殊特性均有独立研究页及实测指数；名义值（去直径符号）、上公差和带符号的下公差逐项相同。")
