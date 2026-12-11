"""UAES sample inspection reports. Read the required items and each item's own acceptance evidence."""

import re
from collections import Counter
from functools import partial
from pathlib import Path

from audit.checker_lib.uaes.diagnostic_sites import cell_site, examined_range, occurrence, sites
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.inspection import InspectionReports, Report, bare, limits, numeric_text, read_inspection, reading, unfilled
from audit.checker_lib.uaes.inspection_drawing import numbered_drawing
from audit.checker_lib.uaes.inspection_release import read_releases
from audit.checker_lib.uaes.resources import combine
from audit.checker_lib.uaes.resources.inspection import (
    APPROVAL_KINDS,
    APPROVAL_NAMES,
    BUBBLE,
    CHECKMARKS,
    EXEMPT_MARKS,
    EXEMPT_REPORTS,
    FORMATS,
    INSPECTION,
    OK_VALUES,
    PDF_SPECS,
    REJECT_VALUES,
    REPORTS,
)
from audit.clauses import clause
from audit.engine.rule_engine import Row
from audit.models import EvidenceSource, FileSpan
from audit.proofs import ClauseProof, ConflictDefect, InSetExpect, Met, NotApplicable, ReadScope, ScopeDefect, SupplyDefect, TargetDefect, Undetermined, UnreadGap, Violated
from audit.tools.batch import has_unavailable_counterpart, named_files, original_name, related_files, version_of
from audit.tools.compare import any_of, compact, same_unique
from audit.tools.quantity_ir import same_spec_text
from documents.table.address import ref

READ = partial(read_inspection, resource=combine(INSPECTION), layouts=PDF_SPECS, reports=REPORTS)

# Exact passages of the frozen clause text (preset_rules.json); a proof may only quote the rule it was made for.
FOUR_REPORTS_2 = "文件必须同时包含尺寸报告、材料报告、功能报告、可靠性报告四份报告"
FOUR_REPORTS_3 = "文件必须包含尺寸报告、材料报告、功能报告、可靠性报告四份报告"
DIMENSION_REPORT = "文件中必须存在尺寸报告"
COLUMN_COUNT = "尺寸报告中“实测值”的列数必须为 3 或 3 的倍数"
OUTSIDE_1 = "定量尺寸的任一实测值超出“名义值与上下公差”构成的区间"
OUTSIDE_2 = "对于定量要求，每个要求项对应的所有实测值须在要求范围内"
REQUIREMENT_COLUMN = "每份报告的“要求”列必须有内容"
RESULT_OK = "同行“结果”为“OK”"
SIGNATURE = "该报告下方的“供应商负责人”区域必须有对应签字"
SEAL = "上述签署区还须加盖供应商有效印章"
BUBBLE_IDENTITY = "必须存在与当前物料编号、物料名称均一致的气泡图"
BUBBLE_MISSING_INDEX = "ISIR 中每一个有编号的尺寸项，气泡图上须有同号气泡"
REPORT_MISSING_INDEX = "气泡图上每一个气泡号，ISIR 中须有对应尺寸项"
BUBBLE_SPECIFICATION = "每个气泡号对应项的名义尺寸、上公差、下公差、几何公差（形位公差）与基准，须与图纸对应气泡处完全一致"
APPROVAL = "顾客工程批准或偏差许可"


def file_site(inspection: InspectionReports) -> EvidenceSource:
    return EvidenceSource(file_version_id=inspection.doc.file_version_id, kind="structure", locator=FileSpan(), excerpt="")


def located(inspection: InspectionReports, *sources: EvidenceSource | None) -> tuple[EvidenceSource, ...]:
    """A defect always points somewhere: the named operands, else what this read cited, else the whole file."""
    found = tuple(dict.fromkeys(source for source in sources if source is not None))
    return found or tuple(inspection.tables.reads.sources[:5]) or (file_site(inspection),)


def scope_defect(inspection: InspectionReports, *, point_id: str, requirement: str, observation: str, rule_quote: str, sources: tuple[EvidenceSource | None, ...]) -> ScopeDefect:
    found = located(inspection, *sources)
    return ScopeDefect(
        point_id=point_id,
        requirement=requirement,
        observation=observation,
        rule_quote=rule_quote,
        scope=ReadScope(total=max(1, len(found)), checked=max(1, len(found))),
        sources=found,
    )


def gap(point_id: str, label: str, reason: str, sources: tuple[EvidenceSource, ...] = ()) -> Undetermined:
    return Undetermined(gap=UnreadGap(point_id=point_id, scope_label=label, reason=reason, sources=sources))


def unread_gaps(inspection: InspectionReports, places, label: str = "测量记录") -> list[Undetermined]:
    gaps = []
    for place in places:
        source = None
        if isinstance(place, Place):
            source = cell_site(inspection.tables, *place.cell) if place.cell is not None else place.source
        found = (source,) if source is not None else ()
        gaps.append(gap(occurrence("measurement-unread", found), label, f"{place}，需人工复核", found))
    return gaps


def distinct(outcomes):
    """One proof point per id; repeated obligations on the same place keep their own entries."""
    seen: Counter[str] = Counter()
    result = []
    for outcome in outcomes:
        point = outcome.defect if isinstance(outcome, Violated) else outcome.gap if isinstance(outcome, Undetermined) else None
        if point is not None:
            seen[point.point_id] += 1
            if seen[point.point_id] > 1:
                point = point.model_copy(update={"point_id": f"{point.point_id}#{seen[point.point_id]}"})
                outcome = Violated(defect=point) if isinstance(outcome, Violated) else Undetermined(gap=point)
        result.append(outcome)
    return tuple(result)


def proof(inspection: InspectionReports, outcomes, notes=()) -> ClauseProof:
    """Everything this read cited is searched evidence of the proof, whatever outcome it supports."""
    sources = tuple(inspection.tables.reads.sources)
    count = max(1, len(sources))
    return ClauseProof(outcomes=distinct(outcomes), notes=tuple(note for note in notes if note), scope=ReadScope(total=count, checked=count, searched_sources=sources))


def met(inspection: InspectionReports, summary: str, notes=()) -> ClauseProof:
    sources = tuple(inspection.tables.reads.sources)
    if not sources:
        return proof(inspection, [gap("evidence-missing", "原件事实", "未取得可追溯的原件事实，不能判为通过。")])
    return proof(inspection, [Met(witnesses=sources, summary=summary)], notes)


def undecided(inspection: InspectionReports, point_id: str, label: str, reason: str, sources: tuple[EvidenceSource, ...] = (), notes=()) -> ClauseProof:
    return proof(inspection, [gap(point_id, label, reason, sources)], notes)


def readings(inspection: InspectionReports, report: Report, row: int):
    """A measurement cell is part of the evidence the moment it is compared."""
    for column, original, number_format in inspection.measurement_cells(report, row):
        cell_site(inspection.tables, report.sheet, row, column)
        yield column, original, number_format


def deviations(inspection: InspectionReports, report: Report, row: Row, requirement) -> list[Place]:
    """A nominal written without tolerance states no interval: a reading equal to it cannot exceed one, any other is undecided."""
    where = f"“{report.sheet.title}”第{row.row_index}行"
    found = re.search(r"[-+]?\d+(?:\.\d+)?", str(requirement) if isinstance(requirement, (int, float)) else numeric_text(requirement))
    nominal = float(found.group()) if found else None
    undecided_places = []
    for column, original, number_format in readings(inspection, report, row.row_index):
        measured = reading(original, number_format, False)
        if measured is not None and nominal is not None and measured == (nominal, nominal):
            continue
        undecided_places.append(Place.of(f"{where}要求“{requirement}”只写名义值、没有公差，实测值“{original}”是否超差未能判定", report.sheet, row.row_index, column))
    return undecided_places


def compare_measurements(inspection: InspectionReports, report: Report, row: Row, requirement) -> tuple[list[tuple[str, int]], list[Place], list[float]]:
    where = f"“{report.sheet.title}”第{row.row_index}行"
    asked = row.columns[f"{report.title}要求"].header_col
    cell_site(inspection.tables, report.sheet, row.row_index, asked)
    interval = limits(requirement)
    if interval is None:
        if bare(requirement):
            return [], deviations(inspection, report, row, requirement), []
        unread = re.search(r"\d", numeric_text(requirement))
        return [], [Place.of(f"{where}要求“{requirement}”的范围未能读取", report.sheet, row.row_index, asked)] if unread else [], []

    percent = "%" in numeric_text(requirement)
    outside, unknown, values = [], [], []
    for column, original, number_format in readings(inspection, report, row.row_index):
        measured = reading(original, number_format, percent)
        if measured is None:
            unknown.append(Place.of(f"{where}实测值“{original}”未能读取为数值", report.sheet, row.row_index, column))
            continue
        held = interval.holds(*measured)
        if held is False:
            outside.append((str(original), column))
        elif held is None:
            unknown.append(Place.of(f"{where}实测值“{original}”尚不能确定是否在要求“{requirement}”内", report.sheet, row.row_index, column))
        values.append(measured[1])
    return outside, unknown, values


def measured_violations(inspection, report, row, requirement, over, *, rule_quote, approval=False):
    expected = cell_site(inspection.tables, report.sheet, row.row_index, row.columns[f"{report.title}要求"].header_col)
    for value, column in over:
        measured = cell_site(inspection.tables, report.sheet, row.row_index, column)
        pair = sites(expected, measured)
        # The range is imposed by this report's requirement cell, not by a numeric literal in the frozen clause.
        yield Violated(
            defect=scope_defect(
                inspection,
                point_id=occurrence("measurement-outside", pair),
                requirement=f"实测值在要求“{requirement}”范围内"
                + ("；超差时同批提交具体指向该超差项的顾客工程批准或偏差许可，或在已写明超差量的该行由顾客工程师在“顾客工程师”栏签名" if approval else ""),
                observation=f"实测值“{value}”超出要求“{requirement}”",
                rule_quote=rule_quote,
                sources=pair or (expected, measured),
            )
        )


@clause("IR:1", title="尺寸报告实测值列数与超差", formats=FORMATS, read=READ)
def clause_1(inspection: InspectionReports) -> ClauseProof:
    inspection.readable()
    reports = inspection.reports("尺寸报告")
    if not reports:
        if inspection.tables.scope.workbook is None:
            return undecided(inspection, "dimension-report-unread", "尺寸报告", "PDF原件未能读出表格，尚不能确认是否包含尺寸报告，需人工复核。")
        inspection.cite_sheet_names()
        if inspection.tables.limitation:
            return undecided(
                inspection, "dimension-report-unread", "尺寸报告", f"未找到尺寸报告，但原件表格未能完整读出（{inspection.tables.limitation.rstrip('。')}），尚不能确认是否缺少，需人工复核。"
            )
        missing = scope_defect(
            inspection, point_id="missing-dimension-report", requirement="文件中有尺寸报告", observation="文件缺少尺寸报告", rule_quote=DIMENSION_REPORT, sources=inspection.report_inventory()
        )
        return proof(inspection, [Violated(defect=missing)])
    notes, wrong, outside, unknown, skipped = [], [], [], [], 0
    exceedances: list[tuple[str, str, str | None, bool]] = []
    indexes: list[str] = []
    count_defects, deviations_by_item = [], []
    for report in reports:
        # A column holding only “/” has no reading (IR:1).
        filled = [column for column in report.band if any((cell := report.sheet.cell(row.row_index, column)).has_data() and not unfilled(cell.value()) for row in report.rows)]
        where = f"尺寸报告“{report.sheet.title}”"
        if not filled or len(filled) % 3:
            header = cell_site(inspection.tables, report.sheet, report.header, report.band[0])
            wrong.append(f"{where}实测值有读数的列数为{len(filled)}，不是3或3的倍数")
            area = sites(examined_range(inspection.tables, report.sheet, report.header, min(report.band), max((r.row_index for r in report.rows), default=report.header), max(report.band)))
            count_defects.append(
                Violated(
                    defect=scope_defect(
                        inspection,
                        point_id=occurrence("measurement-column-count", area),
                        requirement="有读数的实测值列数为3的正整数倍（整列只填“/”的列不算有读数）",
                        observation=wrong[-1],
                        rule_quote=COLUMN_COUNT,
                        sources=area or (header,),
                    )
                )
            )
            continue
        notes.append(f"{where}实测值有读数的列数为{len(filled)}")
        for row in inspection.requirement_rows(report):
            indexes.append(str(row.value(f"{report.title}序号")))
            requirement = row.value(f"{report.title}要求")
            over, open_, _values = compare_measurements(inspection, report, row, requirement)
            if limits(requirement) is None and bare(requirement):
                skipped += 1
            if over:
                asked = row.columns[f"{report.title}要求"].header_col
                deviations_by_item.append(tuple(measured_violations(inspection, report, row, requirement, over, rule_quote=OUTSIDE_1, approval=True)))
                exceedances.append(
                    (
                        str(row.value(f"{report.title}序号")),
                        str(requirement),
                        inspection.inline_review(report, row.row_index),
                        inspection.states_exceedance(report, row.row_index, {asked, *report.band}),
                    )
                )
                outside.append(
                    Place.of(f"“{report.sheet.title}”第{row.row_index}行要求“{requirement}”实测值{'、'.join(value for value, _column in over)}超差", report.sheet, row.row_index, over[0][1])
                )
            unknown += open_
    if wrong:
        return proof(inspection, count_defects)
    if outside:
        listed = "；".join(map(inspection.tables.named, outside[:8])) + ("等" if len(outside) > 8 else "")
        approvals = list(
            {
                item.audit_id: item
                for item in (
                    *related_files(inspection.batch, inspection.doc.file_version_id, APPROVAL_KINDS, customer="UAES"),
                    *named_files(inspection.batch, inspection.doc.file_version_id, APPROVAL_NAMES),
                )
            }.values()
        )
        unread_permit = has_unavailable_counterpart(inspection.batch, APPROVAL_KINDS, customer="UAES")
        measured = tuple(dict.fromkeys(source for group in deviations_by_item for outcome in group for source in outcome.defect.sources))  # type: ignore[union-attr]
        if not approvals and unread_permit:
            return undecided(inspection, "approval-unread", APPROVAL, f"{listed}；本批有无法读取的批准资料，尚不能确认是否覆盖该超差项。", measured)
        if not approvals and not any(inline for _, _, inline, _ in exceedances):
            # The located measurements do not locate the missing approval: it is a document the batch lacks.
            absent = SupplyDefect(point_id=f"document:{APPROVAL}:", mode="missing", document=APPROVAL)
            return proof(
                inspection,
                [Violated(defect=absent), *(outcome for group in deviations_by_item for outcome in group), *unread_gaps(inspection, unknown)],
                (f"{listed}；同批次没有顾客工程批准或偏差许可，按超差判不通过",),
            )
        part, _ = inspection.identity()
        part = inspection.confirm_cover_identity(part)
        suppliers = {inspection.supplier(report) for report in reports}
        details, pending, native = [], [], []
        unresolved_subject = not part or part == "未写" or "、" in part
        unverified_release = False
        for item in approvals:
            if unresolved_subject:
                continue
            release = inspection.release(item, part)
            if not release:
                pending.append(item)
                continue
            other, supplier, remark, approved = release
            summary = f"《{original_name(item)}》第1页零件号{other}"
            if other != part:
                details.append(summary + "，不同零件")
                continue
            if len(suppliers) == 1 and None not in suppliers and supplier and supplier not in suppliers:
                details.append(summary + "，供应商不同")
                continue
            broad = re.fullmatch(r"(?:经检验[,，]?)?(?:产品的?)?(?:尺寸(?:[、,，](?:材料|性能|试装))*均?合格[,，]?)?(?:满足使用要求[,，]?)?(?:产品)?(?:完全认可)?[。.]?", compact(remark))
            if broad and re.search("合格|完全认可", remark):
                details.append(summary + "，仅笼统认可、未指向超差项")
                continue
            acceptance = re.fullmatch(r"(?:同意|接受)第([^项]+)项尺寸偏差[，,]要求[:：]([^，,；;]+)[，,](?:本次实测超差予以接受|同意本次实测值)[。.]*", remark.strip())
            if acceptance and approved and supplier and same_unique(suppliers, (supplier,), key=lambda value: value) is True:
                native.append((acceptance[1].strip(), compact(acceptance[2])))
            elif not approved:
                # The form was read, but its customer authority/sign-off was not established.
                unverified_release = True
            else:
                pending.append(item)
        # At most one extra text request per audited report, regardless of the number of permits/items.
        observed = read_releases(inspection.tables.reads.record, pending)
        states = []
        countersigned: list[str] = []
        for index, requirement, inline, stated in exceedances:
            if inline == "signed" and stated:
                # The customer engineer signed the row that states its exceedance: that is the item's engineering approval.
                countersigned.append(index)
                states.append("covered")
                continue
            dispositions: set[str] = set()
            for item in pending:
                records = observed.get(version_of(item))
                if not records or unresolved_subject:
                    dispositions.add("unknown")
                    continue
                actions = set()
                for event in records:
                    if (event.part.value, event.item.value) != (part, index):
                        continue
                    issuer_ok = event.issuer.value.strip() in {"UAES", "联合汽车电子有限公司", "United Automotive Electronic Systems Co., Ltd."}
                    supplier_ok = not event.supplier or suppliers == {event.supplier.value} and None not in suppliers
                    scope_ok = compact(event.specification.value) == compact(requirement) if event.specification else indexes.count(index) == 1
                    if not (issuer_ok and supplier_ok and scope_ok):
                        actions.add("unclear")
                    else:
                        actions.add(event.action)
                status = {frozenset(): "other", frozenset({"accepted"}): "covered", frozenset({"refused"}): "refused"}
                dispositions.add(status.get(frozenset(actions), "unknown"))
            dispositions.update("covered" if requirement_text == compact(requirement) else "unknown" for item_index, requirement_text in native if item_index == index)
            if unresolved_subject or unverified_release or unread_permit or "unknown" in dispositions or {"covered", "refused"} <= dispositions:
                states.append("unknown")
            elif "covered" in dispositions:
                states.append("covered")
            elif inline or dispositions == {"other"}:
                states.append("unknown")
            else:
                states.append("uncovered")
        suffix = "；".join(dict.fromkeys(details))
        if "uncovered" in states:
            # The measured deviation is located, but the typed points do not bind the authorization decision.
            uncovered = SupplyDefect(point_id=f"document:覆盖该超差项的{APPROVAL}:{part or ''}", mode="missing", document=f"覆盖该超差项的{APPROVAL}", part_number=part or None)
            reason = "；".join(item for item in (listed, f"检验报告零件号{part}", suffix, "至少一项超差无对应批准") if item)
            return proof(
                inspection,
                [
                    Violated(defect=uncovered),
                    *(outcome for state, group in zip(states, deviations_by_item, strict=True) if state == "uncovered" for outcome in group),
                    *unread_gaps(inspection, unknown),
                ],
                (reason,),
            )
        if "unknown" in states:
            return undecided(
                inspection,
                "approval-coverage-unknown",
                APPROVAL,
                "；".join(item for item in (listed, suffix) if item) + "；尚不能确定每项是否获顾客明确接受（未明用途的逐项署名不作裁决），需人工复核。",
                measured,
            )
        notes.append("本批超差项均有明确对应本件和超差项的顾客批准")
        if countersigned:
            notes.append(f"提醒：尺寸报告第{'、'.join(dict.fromkeys(countersigned))}项有超差行，顾客工程师已在该行“顾客工程师”栏签名，按顾客工程批准算覆盖")
    if unknown:
        return proof(inspection, unread_gaps(inspection, unknown), ("；".join(notes),) if notes else ())
    note = f"（{skipped}项要求只写名义值、报告上没有公差，实测值均等于名义值）" if skipped else ""
    return met(inspection, "；".join(notes) + f"；未发现未经批准的超差{note}。")


@clause("IR:2", title="四报告要求列与实测值及OK", formats=FORMATS, read=READ)
def clause_2(inspection: InspectionReports) -> ClauseProof:
    inspection.readable()
    reports, missing = inspection.by_titles(tuple(REPORTS))
    unknown, reminders, evaluation_gaps, checked = [], [], [], 0
    inventory = inspection.report_inventory() if missing else ()
    outcomes: list = [
        Violated(defect=scope_defect(inspection, point_id=f"missing-report:{title}", requirement=f"文件中有{title}", observation=f"文件缺少{title}", rule_quote=FOUR_REPORTS_2, sources=inventory))
        for title in missing
    ]
    for report in reports:
        if report.evaluation_gap:
            evaluation_gaps.append(report.evaluation_gap)
        rows = inspection.requirement_rows(report)
        exempt_text = {compact(mark) for mark in EXEMPT_MARKS}
        only_markers = bool(rows) and all(compact(row.value(f"{report.title}要求")) in exempt_text for row in rows)
        if not rows or only_markers:
            mark = inspection.header_mark(report, EXEMPT_MARKS) if report.title in EXEMPT_REPORTS else None
            if mark is not None:
                reminders.append(f"{report.sheet.title}整表标注“{mark}”，按豁免视为要求列有内容；提示：建议供应商书面确认图纸与规范确未规定对应试验")
                continue
            column = report.rows[0].columns[f"{report.title}要求"].header_col if report.rows else None
            header = cell_site(inspection.tables, report.sheet, report.header, column or 1)
            area = sites(examined_range(inspection.tables, report.sheet, report.header, column, max(r.row_index for r in report.rows), column)) if column is not None else ()
            target = (
                "“要求”列写明要求；确无对应试验时，在分部表头或首行整表标注“无此项要求”“不适用”“N/A”“无”“见总成级试验”之一"
                if report.title in EXEMPT_REPORTS
                else "“要求”列逐项写明要求（本报告不能整表标注不适用）"
            )
            observation = f"“{report.sheet.title}”要求列只有不适用一类的标注" if rows else f"“{report.sheet.title}”要求列没有内容"
            outcomes.append(
                Violated(
                    defect=scope_defect(
                        inspection, point_id=occurrence("empty-requirements", area), requirement=target, observation=observation, rule_quote=REQUIREMENT_COLUMN, sources=area or (header,)
                    )
                )
            )
            continue
        for row in rows:
            checked += 1
            verdict = None
            evaluation_column = report.ok_column
            cell_site(inspection.tables, report.sheet, row.row_index, report.ok_column)
            if not report.evaluation_gap:
                chosen, rejected = inspection.evaluation_marks(report, row.row_index)
                if rejected is None:
                    verdict = True if chosen in OK_VALUES else False if chosen in REJECT_VALUES else None
                elif rejected in REJECT_VALUES or rejected in CHECKMARKS:
                    verdict = False
                elif rejected:
                    evaluation_column = report.nok_column  # The nonstandard rejection mark blocks confirmation.
                else:
                    verdict = True if chosen in OK_VALUES or chosen in CHECKMARKS else None
            requirement = row.value(f"{report.title}要求")
            over, open_, values = compare_measurements(inspection, report, row, requirement)
            if over:
                outcomes.extend(measured_violations(inspection, report, row, requirement, over, rule_quote=OUTSIDE_2))
            if verdict is False:
                source = cell_site(inspection.tables, report.sheet, row.row_index, report.nok_column or report.ok_column)
                area = sites(source)
                allowed = InSetExpect(allowed=tuple(value.upper() for value in sorted(OK_VALUES)), case_insensitive=True)
                if source is not None and source.file_version_id == inspection.doc.file_version_id and source.excerpt.strip() and allowed.is_violated_by(source.excerpt):
                    defect: ScopeDefect | TargetDefect = TargetDefect(
                        point_id=occurrence("evaluation-not-ok", area), field="结果", source=source, actual=source.excerpt.strip(), expect=allowed, rule_quote=RESULT_OK
                    )
                else:
                    defect = scope_defect(
                        inspection,
                        point_id=occurrence("evaluation-not-ok", area),
                        requirement="同行“结果”为“OK”",
                        observation=f"“结果”栏写的是“{source.excerpt}”" if source else "“结果”不是“OK”",
                        rule_quote=RESULT_OK,
                        sources=area,
                    )
                outcomes.append(Violated(defect=defect))
            elif verdict is None and not report.evaluation_gap:
                unknown.append(Place.of(f"“{report.sheet.title}”第{row.row_index}行结果栏没有可确认的OK", report.sheet, row.row_index, evaluation_column or 1))
            unknown += open_
            if limits(requirement) is not None and not values and not over and not open_:
                unknown.append(Place.of(f"“{report.sheet.title}”第{row.row_index}行要求“{requirement}”没有供应商实测值", report.sheet, row.row_index, report.band[0]))
    gaps = [*unread_gaps(inspection, evaluation_gaps, "结果栏"), *unread_gaps(inspection, unknown)]
    if any(isinstance(outcome, Violated) for outcome in outcomes):
        return proof(inspection, [*outcomes, *gaps], tuple(reminders))
    if gaps:
        return proof(inspection, gaps, tuple(reminders))
    return met(inspection, f"四份报告共{checked}项要求的实测值均在要求范围内且结果为OK", tuple(reminders))


@clause("IR:3", title="有要求的报告供应商负责人签字与印章", formats=FORMATS, read=READ)
def clause_3(inspection: InspectionReports) -> ClauseProof:
    inspection.readable(pictures=True)
    reports, missing = inspection.by_titles(tuple(REPORTS))
    applicable = [report for report in reports if inspection.requirement_rows(report) or report.title in EXEMPT_REPORTS and inspection.header_mark(report, EXEMPT_MARKS) is not None]
    if not applicable and not missing:
        return proof(inspection, [NotApplicable(basis="四份报告均在，要求列都没有内容，本条没有须签字的报告（要求列本身按IR:2判）", witnesses=tuple(inspection.tables.reads.sources))])
    unknown: list[str] = []
    signed: list[str] = []
    seals: list[str] = []
    open_seal = False
    foreign: list[str] = []

    inventory = inspection.report_inventory() if missing else ()
    outcomes: list = [
        Violated(defect=scope_defect(inspection, point_id=f"missing-report:{title}", requirement=f"文件中有{title}", observation=f"文件缺少{title}", rule_quote=FOUR_REPORTS_3, sources=inventory))
        for title in missing
    ]
    anchors: list[EvidenceSource | None] = []
    seal_regions = []
    asked = "“供应商负责人”区域有供应商负责人的签字"
    for report in applicable:
        area = inspection.signature_area(report)
        if area is None:
            header = cell_site(inspection.tables, report.sheet, report.header, report.band[0])
            outcomes.append(
                Violated(
                    defect=scope_defect(
                        inspection,
                        point_id=f"supplier-signature-area:{report.sheet.title}",
                        requirement=asked,
                        observation=f"“{report.sheet.title}”没有供应商负责人签署区",
                        rule_quote=SIGNATURE,
                        sources=(header,),
                    )
                )
            )
            continue
        first, left, last, right = area
        anchor = cell_site(inspection.tables, report.sheet, first, left)
        anchors.append(anchor)
        region = sites(examined_range(inspection.tables, report.sheet, *area))
        seal_regions.append(region)
        pictures = inspection.pictures(report)
        if pictures is None:
            unknown.append(f"“{report.sheet.title}”签署区的图片")
            continue
        inside = [(anchor_box, data) for anchor_box, data in pictures if first <= anchor_box[0] <= last and left <= anchor_box[1] <= right]
        if not inside:
            near = any(top <= last and bottom >= first and col <= right and end >= left for (top, col, bottom, end), _ in pictures)
            if near:
                unknown.append(f"“{report.sheet.title}”供应商签署区与邻栏图片重叠，无法确定签字归属")
            else:
                outcomes.append(
                    Violated(
                        defect=scope_defect(
                            inspection,
                            point_id=occurrence("supplier-signature", region),
                            requirement=asked,
                            observation=f"“{report.sheet.title}”供应商负责人处没有签字",
                            rule_quote=SIGNATURE,
                            sources=region or (anchor,),
                        )
                    )
                )
            continue
        facts = [(box, inspection.picture(data)) for box, data in inside]
        for box, fact in facts:
            locator = {"kind": "xlsx_range", "sheet": report.sheet.title, "start": ref(box[0], box[1]), "end": ref(box[2], box[3])}
            if fact.get("handwritten_signature") or fact.get("ink_seal"):
                inspection.tables.reads.record(locator, "签署区的签名" if fact.get("handwritten_signature") else "签署区的印章", visual=True)
        marks = [fact.get("handwritten_signature") for _box, fact in facts]
        sign = any_of(marks)
        if sign is True:
            signed.append(report.sheet.title)
        elif sign is None:
            unknown.append(f"“{report.sheet.title}”供应商负责人处图片是否为手写签名")
        else:
            outcomes.append(
                Violated(
                    defect=scope_defect(
                        inspection,
                        point_id=occurrence("supplier-signature", region),
                        requirement=asked,
                        observation=f"“{report.sheet.title}”供应商负责人处没有手写签字（区域的图片都不是手写签名）",
                        rule_quote=SIGNATURE,
                        sources=region or (anchor,),
                    )
                )
            )
        supplier = inspection.supplier(report)
        stamps = []
        for box, fact in facts:
            stamp = fact.get("ink_seal")
            if stamp is True:
                issuer, kind = fact.get("issuer"), fact.get("seal_type")
                if not issuer or not supplier or box[3] > right or box[2] > last + 1:
                    stamp = None  # illegible issuer or ambiguous overlap with another area
                elif issuer.strip() != supplier:
                    stamp = False
                    foreign.append(f"“{issuer.strip()}”")
                elif kind not in {"company", "inspection"}:
                    stamp = None  # the supplier's 质量检验专用章 counts (IR:3); another special seal is not established
                inspection.tables.reads.record(
                    {"kind": "xlsx_range", "sheet": report.sheet.title, "start": ref(box[0], box[1]), "end": ref(box[2], box[3])},
                    f"章面归属：{issuer or '不清'}；章类：{kind or '不清'}",
                    visual=True,
                )
            stamps.append(stamp)
        seal = any_of(stamps)
        if seal is True:
            seals.append(report.sheet.title)
        elif seal is None:
            open_seal = True
    gaps = [gap(f"signature-unread:{index}", "供应商负责人签字", f"检查程序未能核实{text}，需人工复核。") for index, text in enumerate(unknown, 1)]
    if any(isinstance(outcome, Violated) for outcome in outcomes):
        return proof(inspection, [*outcomes, *gaps])
    if gaps:
        return proof(inspection, gaps)
    if not seals:
        if open_seal:
            return undecided(inspection, "supplier-seal-unread", "供应商印章", "供应商负责人均已签字；签署区图片是否为供应商印章未能核实，需人工复核。")
        evidence = tuple(source for region in seal_regions for source in region) if all(seal_regions) else tuple(anchors)
        defect = scope_defect(
            inspection,
            point_id="supplier-seal",
            requirement="须签字报告的签署区合计至少有一处供应商有效印章（供应商的“质量检验专用章”、电子章图片都算有效印章）",
            observation=("签署区印章的章面单位为" + "、".join(dict.fromkeys(foreign)) if foreign else "签署区没有公司印章"),
            rule_quote=SEAL,
            sources=evidence,
        )
        return proof(inspection, [Violated(defect=defect)], ("要求的供应商负责人均已签字（" + "、".join(signed) + "），但签署区没有任何有效印章，签署不完整",))
    return met(inspection, "有要求的报告（" + "、".join(signed) + "）供应商负责人均已签字，签署区有供应商印章（" + "、".join(seals) + "）。")


def stated(value: str, source: EvidenceSource | None) -> bool:
    return source is not None and "".join(value.split()) in "".join(source.excerpt.split())


@clause("IR:4", title="同物料号与名称的气泡图及双向对齐", formats=FORMATS, read=READ)
def clause_4(inspection: InspectionReports) -> ClauseProof:
    identities: dict[str, dict[str, EvidenceSource]] = {}
    part, name = inspection.identity(identities)
    if "、" in part:
        return undecided(inspection, "bubble-identity-unread", "气泡图核对的零件号", f"报告上写了多个零件号（{part}），尚不能确定按哪一个核对气泡图，需人工复核。")
    embedded = inspection.matching_sheets(BUBBLE)
    found = named_files(inspection.batch, inspection.doc.file_version_id, BUBBLE)
    if not found and not embedded:
        if has_unavailable_counterpart(inspection.batch, BUBBLE, customer="UAES"):
            return undecided(inspection, "bubble-unread", "气泡图", "已提交的相关资料无法读取，尚不能确认是否含本件气泡图。")
        number = None if part == "未写" else part
        lacking = SupplyDefect(point_id=f"document:气泡图:{number or ''}", mode="missing", document="气泡图", part_number=number)
        return proof(inspection, [Violated(defect=lacking)], (f"同批次没有物料编号“{part}”、物料名称“{name}”的气泡图，ISIR内也没有气泡图页，缺少气泡图",))
    drawings = [(inspection.doc.path, title, inspection.doc.file_version_id, None) for title in embedded]
    drawings.extend((Path(item.file_url), None, version_of(item), (item.file_metadata or {}).get("source_sha256")) for item in found)
    if len(drawings) == 1 and part not in {"", "未写"} and name not in {"", "未写"}:
        path, sheet, version, digest = drawings[0]
        drawing = numbered_drawing(path, sheet, version, inspection.tables.reads.record, expected_digest=digest)
        if drawing:
            # The drawing's part number is compared as written, only layout spaces removed.
            if (drawing.part, drawing.name) != ("".join(part.split()), name):
                if has_unavailable_counterpart(inspection.batch, BUBBLE, customer="UAES"):
                    return undecided(inspection, "bubble-unread", "气泡图", "已读图纸不是本件；另有未读资料，尚不能确认本件气泡图是否已提供。")
                outcomes: list = []
                for role, field, expected, actual in (("part", "零件号", "".join(part.split()), drawing.part), ("name", "零件名称", name, drawing.name)):
                    if expected != actual:
                        # Distinct report values are not a single expected title-block value.
                        own = identities.get(role, {})
                        pair = (next(iter(own.values())), *drawing.subjects) if len(own) == 1 and drawing.subjects else ()
                        if len(pair) >= 2 and pair[0].locator != pair[1].locator and stated(expected, pair[0]) and stated(actual, pair[1]):
                            defect: ConflictDefect | ScopeDefect = ConflictDefect(
                                point_id=role, field=field, left_role="检验报告", right_role="气泡图标题栏", left_value=expected, right_value=actual, left_source=pair[0], right_source=pair[1]
                            )
                        else:
                            defect = scope_defect(
                                inspection,
                                point_id=role,
                                requirement=f"气泡图标题栏的{field}与检验报告一致",
                                observation=f"检验报告的{field}为“{expected}”，气泡图标题栏为“{actual}”",
                                rule_quote=BUBBLE_IDENTITY,
                                sources=(*pair, *drawing.subjects) if pair else (*own.values(), *drawing.subjects),
                            )
                        outcomes.append(Violated(defect=defect))
                return proof(inspection, outcomes, (f"气泡图标题栏写“{drawing.part}／{drawing.name}”，与本报告“{part}／{name}”不一致",))
            items = {}
            requirement_sites: dict[str, EvidenceSource] = {}
            index_sites: dict[str, EvidenceSource] = {}
            complete = True
            for report in inspection.reports("尺寸报告"):
                for row in report.rows:
                    index = str(row.value("尺寸报告序号") or "").strip()
                    if not index or index in items:
                        complete = False
                        continue
                    value = row.value("尺寸报告要求")
                    for field in ("尺寸报告序号", "尺寸报告要求"):
                        site = inspection.tables.cite(report.sheet, row.row_index, row.columns[field].header_col)
                        (requirement_sites if field == "尺寸报告要求" else index_sites)[index] = site
                    items[index] = str(value).strip() if value is not None else ""
                if any(
                    any(term in str(cell.value()) for term in ("形位", "几何公差", "基准", "datum", "GD&T"))
                    for cell in report.sheet.scan_non_empty(row_min=report.header, row_max=report.header, col_min=1, col_max=report.sheet.ws.max_column)
                ):
                    # Other declared specification fields must not disappear in the combined inscription.
                    complete = False
            if complete and items and not inspection.tables.limitation:
                absent = set(items) - set(drawing.entries)
                extra = set(drawing.entries) - set(items)
                if absent or extra:
                    outcomes = []
                    for key in sorted(absent):
                        outcomes.append(
                            Violated(
                                defect=scope_defect(
                                    inspection,
                                    point_id=f"missing-drawing-index:{key}",
                                    requirement=f"气泡图上有与报告{key}号尺寸对应的{key}号气泡",
                                    observation=f"报告有{key}号尺寸，气泡图上没有{key}号气泡",
                                    rule_quote=BUBBLE_MISSING_INDEX,
                                    sources=(index_sites[key], *drawing.pages),
                                )
                            )
                        )
                    for key in sorted(extra):
                        outcomes.append(
                            Violated(
                                defect=scope_defect(
                                    inspection,
                                    point_id=f"missing-report-index:{key}",
                                    requirement=f"报告中有与{key}号气泡对应的{key}号尺寸项",
                                    observation=f"气泡图有{key}号气泡，报告中没有{key}号尺寸项",
                                    rule_quote=REPORT_MISSING_INDEX,
                                    sources=(drawing.entry_sites.get(key), *index_sites.values()) if key in drawing.entry_sites else drawing.pages,
                                )
                            )
                        )
                    return proof(
                        inspection, outcomes, (f"气泡图与 ISIR 未闭环（共{len(absent) + len(extra)}个缺号）：图上缺{'、'.join(sorted(absent)) or '无'}；报告缺{'、'.join(sorted(extra)) or '无'}",)
                    )
                compared: dict[str, bool | None] = {}
                for key, report_text in items.items():
                    drawing_text = drawing.entries[key]
                    if not report_text or not drawing_text:
                        compared[key] = None
                    elif report_text == drawing_text:
                        compared[key] = True
                    else:
                        compared[key] = same_spec_text(report_text, drawing_text)
                mismatches = [key for key, value in compared.items() if value is False]
                if mismatches:
                    outcomes = []
                    for key in mismatches:
                        inscription = drawing.entries[key]
                        assert inscription is not None
                        pair = sites(drawing.entry_sites.get(key), requirement_sites[key])
                        if len(pair) == 2 and stated(inscription, pair[0]) and stated(items[key], pair[1]):
                            defect = ConflictDefect(
                                point_id=f"specification:{key}",
                                field=f"{key}号尺寸要求",
                                left_role="气泡图",
                                right_role="检验报告",
                                left_value=inscription,
                                right_value=items[key],
                                left_source=pair[0],
                                right_source=pair[1],
                            )
                        else:
                            defect = scope_defect(
                                inspection,
                                point_id=f"specification:{key}",
                                requirement=f"{key}号尺寸要求与图纸对应气泡处一致",
                                observation=f"{key}号尺寸要求：报告“{items[key]}”，图纸“{inscription}”",
                                rule_quote=BUBBLE_SPECIFICATION,
                                sources=(drawing.entry_sites.get(key), requirement_sites[key]),
                            )
                        outcomes.append(Violated(defect=defect))
                    gaps = [
                        gap(f"specification-unread:{key}", f"{key}号尺寸要求", f"{key}号尺寸要求在报告或气泡图上未能完整读出，无法比对", sites(drawing.entry_sites.get(key), requirement_sites[key]))
                        for key, value in compared.items()
                        if value is None
                    ]
                    return proof(inspection, [*outcomes, *gaps], ("同号尺寸的名义值或单边公差不同：" + "；".join(f"{k}：报告“{items[k]}”，图纸“{drawing.entries[k]}”" for k in mismatches),))
                if all(value is True for value in compared.values()):
                    return met(inspection, f"图纸标题栏“{part}／{name}”一致；双向核对{len(items)}个气泡号，逐号完整标注一致（原文一致或将直径前缀、对称／非对称公差写法还原为同一名义值与单边偏差）。")
    places = [f"ISIR内工作表“{title}”" for title in embedded] + [f"同批次《{original_name(item)}》" for item in found]
    return undecided(
        inspection,
        "bubble-drawing-unread",
        "气泡图的件号、气泡编号与尺寸公差",
        f"有可能的气泡图（{'、'.join(places)}），检查程序尚不能读取气泡图的件号与气泡编号，未能核对物料编号“{part}”、物料名称“{name}”及与ISIR尺寸项的双向对齐和逐项尺寸公差，需人工复核。",
        tuple(inspection.tables.reads.sources),
    )
