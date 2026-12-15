"""UAES sample inspection reports. Read the required items and each item's own acceptance evidence."""

import re
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Literal

from documents.original import Original
from documents.table.address import ref

from audit.checker_lib.uaes.diagnostic_sites import cell_site, examined_range, occurrence, sites
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.inspection import InspectionReports, Nominal, Report, numeric_text, read_inspection, reading, unfilled
from audit.checker_lib.uaes.inspection_drawing import numbered_drawing
from audit.checker_lib.uaes.inspection_release import read_releases
from audit.checker_lib.uaes.resources import combine
from audit.checker_lib.uaes.resources.inspection import (
    CHECKMARKS,
    INSPECTION,
    PDF_SPECS,
    REPORTS,
)
from audit.engine.rule_engine import Row
from audit.models import EvidenceSource
from audit.proofs import (
    ClauseProof,
    ConflictDefect,
    IndexedDrawing,
    InSetExpect,
    Met,
    NotApplicable,
    NumericInterval,
    ReportResults,
    ReportSignatures,
    SampleColumns,
    SupplyDefect,
    TargetDefect,
    Undetermined,
    UnreadGap,
    Violated,
    observed_defect,
    outcome_sources,
)
from audit.tools.audit_ir import Read, Unread
from audit.tools.batch import has_unavailable_counterpart, named_files, original_name, related_files, version_of
from audit.tools.compare import any_of, compact, same_unique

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
APPROVAL = "顾客工程批准或偏差许可"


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


def proof(inspection: InspectionReports, outcomes, notes=()) -> ClauseProof:
    """Everything this read cited is searched evidence of the proof, whatever outcome it supports."""
    return ClauseProof.from_points(outcomes, inspection.tables.reads.sources, notes=notes)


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


def measured_rows(inspection: InspectionReports, report: Report, unknown: list[Place]) -> list[Row]:
    """A sample without a requirement cannot inherit a tolerance from its neighbour."""
    rows = []
    for position, row in enumerate(report.rows):
        if report.group_heading(position):
            continue
        if compact(row.value(f"{report.title}要求")):
            rows.append(row)
        elif samples := list(readings(inspection, report, row.row_index)):
            cell_site(inspection.tables, report.sheet, row.row_index, row.columns[f"{report.title}要求"].header_col)
            unknown.append(Place.of(f"“{report.sheet.title}”第{row.row_index}行有实测值，未确定对应要求", report.sheet, row.row_index, samples[0][0]))
    return rows


def compare_measurements(
    inspection: InspectionReports, report: Report, row: Row, requirement, interval: NumericInterval | Nominal | None
) -> tuple[list[tuple[str, int, NumericInterval]], list[Place]]:
    where = f"“{report.sheet.title}”第{row.row_index}行"
    asked = row.columns[f"{report.title}要求"].header_col
    cell_site(inspection.tables, report.sheet, row.row_index, asked)
    if interval is None:
        unread = re.search(r"\d", numeric_text(requirement))
        return [], [Place.of(f"{where}要求“{requirement}”的范围或单位未能确定", report.sheet, row.row_index, asked)] if unread else []

    outside, unknown = [], []
    samples = list(readings(inspection, report, row.row_index))
    if not any(column in report.band for column, _, _ in samples):
        unknown.append(Place.of(f"{where}要求“{requirement}”没有供应商实测值", report.sheet, row.row_index, report.band[0]))
    for column, original, number_format in samples:
        unit = report.measurement_unit(column)
        measured = reading(original, number_format, interval.unit, unit.raw if unit else "")
        if isinstance(interval, Nominal):
            if measured is None or measured.lower != interval.value or measured.upper != interval.value:
                unknown.append(Place.of(f"{where}要求“{requirement}”只写名义值、没有公差，实测值“{original}”是否超差未能判定", report.sheet, row.row_index, column))
            continue
        held = interval.holds(measured) if measured is not None else None
        if held is False:
            outside.append((str(original), column, interval))
        elif held is None:
            reason = "读数或单位未能与要求对应" if measured is None else "读数范围跨越要求边界"
            unknown.append(Place.of(f"{where}实测值“{original}”与要求“{requirement}”无法比较，{reason}", report.sheet, row.row_index, column))
    return outside, unknown


def measured_violations(inspection, report, row, requirement, over, *, rule_quote, approval=False):
    expected = cell_site(inspection.tables, report.sheet, row.row_index, row.columns[f"{report.title}要求"].header_col)
    for value, column, interval in over:
        measured = cell_site(inspection.tables, report.sheet, row.row_index, column)
        headers = tuple(unit.source for unit in (report.requirement_unit, report.measurement_unit(column)) if unit)
        field = "客户实测值" if column in report.customer_band else "供应商实测值"
        pair = sites(expected, measured)
        # The range is imposed by this report's requirement cell, not by a numeric literal in the frozen clause.
        bounds = ""
        if interval.lower is not None and interval.upper is not None:
            left = "[" if interval.lower_inclusive else "("
            right = "]" if interval.upper_inclusive else ")"
            unit = "" if interval.unit == "原值" else " " + interval.unit
            bounds = f"（{left}{interval.lower}, {interval.upper}{right}{unit}）"
        yield observed_defect(
            point_id=occurrence("measurement-outside", pair),
            requirement=f"实测值在要求“{requirement}”范围内" + ("；超差时同批提交具体指向该超差项的顾客工程批准或偏差许可，或在已写明超差量的该行由顾客工程师在“顾客工程师”栏签名" if approval else ""),
            observation=f"{field}“{value}”超出要求“{requirement}”{bounds}",
            rule_quote=rule_quote,
            sources=(expected, measured, *headers),
        )


@dataclass(frozen=True)
class Deviation:
    """Keep all out-of-range samples and the approval evidence on their own report row."""

    index: str
    specification: str
    location: str
    description: Place
    points: tuple[Violated | Undetermined, ...]
    inline: Literal["signed", "unknown"] | None


def sample_columns(inspection: InspectionReports, selection: SampleColumns) -> ClauseProof:
    inspection.readable()
    reports = inspection.reports(selection.report)
    if not reports:
        if inspection.tables.scope.workbook is None:
            return undecided(inspection, "dimension-report-unread", "尺寸报告", "PDF原件未能读出表格，尚不能确认是否包含尺寸报告，需人工复核。")
        inspection.cite_sheet_names()
        if inspection.tables.limitation:
            return undecided(
                inspection, "dimension-report-unread", "尺寸报告", f"未找到尺寸报告，但原件表格未能完整读出（{inspection.tables.limitation.rstrip('。')}），尚不能确认是否缺少，需人工复核。"
            )
        missing = observed_defect(
            point_id="missing-dimension-report", requirement="文件中有尺寸报告", observation="文件缺少尺寸报告", rule_quote=DIMENSION_REPORT, sources=inspection.report_inventory()
        )
        return proof(inspection, [missing])
    unknown: list[Place] = []
    notes, skipped = [], 0
    deviations: list[Deviation] = []
    items: list[tuple[str, str]] = []
    count_defects = []
    for report in reports:
        # A column holding only “/” has no reading (IR:1).
        filled = [column for column in report.band if any((cell := report.sheet.cell(row.row_index, column)).has_data() and not unfilled(cell.value()) for row in report.rows)]
        where = f"尺寸报告“{report.sheet.title}”"
        if not filled or len(filled) % selection.multiple:
            header = cell_site(inspection.tables, report.sheet, report.header, report.band[0])
            reason = f"{where}实测值有读数的列数为{len(filled)}，不是3或3的倍数"
            area = sites(examined_range(inspection.tables, report.sheet, report.header, min(report.band), max((r.row_index for r in report.rows), default=report.header), max(report.band)))
            count_defects.append(
                observed_defect(
                    point_id=occurrence("measurement-column-count", area),
                    requirement="有读数的实测值列数为3的正整数倍（整列只填“/”的列不算有读数）",
                    observation=reason,
                    rule_quote=COLUMN_COUNT,
                    sources=area or (header,),
                )
            )
        else:
            notes.append(f"{where}实测值有读数的列数为{len(filled)}")
        for row in measured_rows(inspection, report, unknown):
            index = report.item_number(row)
            requirement = row.value(f"{report.title}要求")
            items.append((index, compact(requirement)))
            standard = report.standard(requirement)
            over, open_ = compare_measurements(inspection, report, row, requirement, standard)
            if isinstance(standard, Nominal):
                skipped += 1
            if over:
                asked = row.columns[f"{report.title}要求"].header_col
                location = f"“{report.sheet.title}”第{row.row_index}行"
                values = "、".join(value for value, _, _ in over)
                inline = inspection.inline_review(report, row.row_index)
                if inline == "signed" and not inspection.states_exceedance(report, row.row_index, {asked, *report.band, *report.customer_band}):
                    inline = "unknown"
                deviations.append(
                    Deviation(
                        index=index,
                        specification=compact(requirement),
                        location=location,
                        description=Place.of(f"{location}要求“{requirement}”实测值{values}超差", report.sheet, row.row_index, over[0][1]),
                        points=tuple(measured_violations(inspection, report, row, requirement, over, rule_quote=OUTSIDE_1, approval=True)),
                        inline=inline,
                    )
                )
            unknown += open_
    outcomes = [*count_defects, *unread_gaps(inspection, unknown)]
    if deviations:
        listed = "；".join(inspection.tables.named(d.description) for d in deviations[:8]) + ("等" if len(deviations) > 8 else "")
        approvals = list(
            {
                item.audit_id: item
                for item in (
                    *related_files(inspection.batch, inspection.doc.file_version_id, selection.approvals, customer="UAES"),
                    *named_files(inspection.batch, inspection.doc.file_version_id, selection.names),
                )
            }.values()
        )
        unread_permit = has_unavailable_counterpart(inspection.batch, selection.approvals, customer="UAES")
        if not approvals and not any(d.inline for d in deviations):
            if unread_permit:
                measured = tuple(dict.fromkeys(source for d in deviations for point in d.points for source in outcome_sources(point)))
                return proof(inspection, [*outcomes, gap("approval-unread", APPROVAL, f"{listed}；本批有无法读取的批准资料，尚不能确认是否覆盖该超差项。", measured)])
            # The located measurements do not locate the missing approval: it is a document the batch lacks.
            absent = SupplyDefect(point_id=f"document:{APPROVAL}:", mode="missing", document=APPROVAL)
            return proof(
                inspection,
                [*outcomes, Violated(defect=absent), *(point for d in deviations for point in d.points)],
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
        observed = read_releases(inspection.tables.reads.record, pending)
        uncovered_points: list[Violated | Undetermined] = []
        unresolved: list[Violated | Undetermined] = []
        countersigned: list[str] = []
        for deviation in deviations:
            if deviation.inline == "signed":
                countersigned.append(deviation.location)
                continue
            index, specification = deviation.index, deviation.specification
            unique_item = bool(index) and items.count((index, specification)) == 1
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
                    scope_ok = unique_item and (compact(event.specification.value) == specification if event.specification else sum(number == index for number, _ in items) == 1)
                    if not (issuer_ok and supplier_ok and scope_ok):
                        actions.add("unclear")
                    else:
                        actions.add(event.action)
                status = {frozenset(): "other", frozenset({"accepted"}): "covered", frozenset({"refused"}): "refused"}
                dispositions.add(status.get(frozenset(actions), "unknown"))
            dispositions.update("covered" if unique_item and requirement_text == specification else "unknown" for item_index, requirement_text in native if item_index == index)
            if unresolved_subject or unverified_release or unread_permit or "unknown" in dispositions or {"covered", "refused"} <= dispositions:
                unresolved.extend(deviation.points)
            elif "covered" in dispositions:
                continue
            elif deviation.inline or dispositions == {"other"}:
                unresolved.extend(deviation.points)
            else:
                uncovered_points.extend(deviation.points)
        suffix = "；".join(dict.fromkeys(details))
        if uncovered_points:
            # The measured deviation is located, but the typed points do not bind the authorization decision.
            uncovered = SupplyDefect(point_id=f"document:覆盖该超差项的{APPROVAL}:{part or ''}", mode="missing", document=f"覆盖该超差项的{APPROVAL}", part_number=part or None)
            reason = "；".join(item for item in (listed, f"检验报告零件号{part}", suffix, "至少一项超差无对应批准") if item)
            outcomes.append(Violated(defect=uncovered))
            outcomes.extend(uncovered_points)
            notes.append(reason)
        if unresolved:
            sources = tuple(source for point in unresolved for source in outcome_sources(point))
            reason = "；".join(item for item in (listed, suffix) if item) + "；尚不能确定每项是否获顾客明确接受（未明用途的逐项署名不作裁决），需人工复核。"
            outcomes.append(gap("approval-coverage-unknown", APPROVAL, reason, sources))
        if not uncovered_points and not unresolved:
            notes.append("本批超差项均有明确对应本件和超差项的顾客批准")
        if countersigned:
            notes.append(f"提醒：{'、'.join(countersigned)}有超差，顾客工程师已在相应行的“顾客工程师”栏签名，按顾客工程批准算覆盖")
    if outcomes:
        return proof(inspection, outcomes, tuple(notes))
    note = f"（{skipped}项要求只写名义值、报告上没有公差，实测值均等于名义值）" if skipped else ""
    return met(inspection, "；".join(notes) + f"；未发现未经批准的超差{note}。")


def report_results(inspection: InspectionReports, selection: ReportResults) -> ClauseProof:
    inspection.readable()
    reports, missing = inspection.by_titles(selection.reports)
    unknown: list[Place] = []
    reminders, evaluation_gaps, checked = [], [], 0
    inventory = inspection.report_inventory() if missing else ()
    outcomes: list = [
        observed_defect(point_id=f"missing-report:{title}", requirement=f"文件中有{title}", observation=f"文件缺少{title}", rule_quote=FOUR_REPORTS_2, sources=inventory) for title in missing
    ]
    for report in reports:
        if report.evaluation_gap:
            evaluation_gaps.append(report.evaluation_gap)
        rows = measured_rows(inspection, report, unknown)
        exempt_text = {compact(mark) for mark in selection.exemptions}
        only_markers = bool(rows) and all(compact(row.value(f"{report.title}要求")) in exempt_text for row in rows)
        if not rows or only_markers:
            mark = inspection.header_mark(report, selection.exemptions) if report.title in selection.exemptible else None
            if mark is not None:
                reminders.append(f"{report.sheet.title}整表标注“{mark}”，按豁免视为要求列有内容；提示：建议供应商书面确认图纸与规范确未规定对应试验")
                continue
            column = report.rows[0].columns[f"{report.title}要求"].header_col if report.rows else None
            header = cell_site(inspection.tables, report.sheet, report.header, column or 1)
            area = sites(examined_range(inspection.tables, report.sheet, report.header, column, max(r.row_index for r in report.rows), column)) if column is not None else ()
            target = (
                "“要求”列写明要求；确无对应试验时，在分部表头或首行整表标注“无此项要求”“不适用”“N/A”“无”“见总成级试验”之一"
                if report.title in selection.exemptible
                else "“要求”列逐项写明要求（本报告不能整表标注不适用）"
            )
            observation = f"“{report.sheet.title}”要求列只有不适用一类的标注" if rows else f"“{report.sheet.title}”要求列没有内容"
            outcomes.append(observed_defect(point_id=occurrence("empty-requirements", area), requirement=target, observation=observation, rule_quote=REQUIREMENT_COLUMN, sources=area or (header,)))
            continue
        for row in rows:
            checked += 1
            verdict = None
            evaluation_column = report.ok_column
            cell_site(inspection.tables, report.sheet, row.row_index, report.ok_column)
            if not report.evaluation_gap:
                chosen, rejected = inspection.evaluation_marks(report, row.row_index)
                if rejected is None:
                    verdict = True if chosen in selection.accepted else False if chosen in selection.rejected else None
                elif rejected in selection.rejected or rejected in CHECKMARKS:
                    verdict = False
                elif rejected:
                    evaluation_column = report.nok_column  # The nonstandard rejection mark blocks confirmation.
                else:
                    verdict = True if chosen in selection.accepted or chosen in CHECKMARKS else None
            requirement = row.value(f"{report.title}要求")
            over, open_ = compare_measurements(inspection, report, row, requirement, report.standard(requirement))
            if over:
                outcomes.extend(measured_violations(inspection, report, row, requirement, over, rule_quote=OUTSIDE_2))
            if verdict is False:
                source = cell_site(inspection.tables, report.sheet, row.row_index, report.nok_column or report.ok_column)
                area = sites(source)
                allowed = InSetExpect(allowed=tuple(value.upper() for value in sorted(selection.accepted)), case_insensitive=True)
                if source is not None and source.file_version_id == inspection.doc.file_version_id and source.excerpt.strip() and allowed.is_violated_by(source.excerpt):
                    defect: Violated | Undetermined = Violated(
                        defect=TargetDefect(point_id=occurrence("evaluation-not-ok", area), field="结果", source=source, actual=source.excerpt.strip(), expect=allowed, rule_quote=RESULT_OK)
                    )
                else:
                    defect = observed_defect(
                        point_id=occurrence("evaluation-not-ok", area),
                        requirement="同行“结果”为“OK”",
                        observation=f"“结果”栏写的是“{source.excerpt}”" if source else "“结果”不是“OK”",
                        rule_quote=RESULT_OK,
                        sources=area,
                    )
                outcomes.append(defect)
            elif verdict is None and not report.evaluation_gap:
                unknown.append(Place.of(f"“{report.sheet.title}”第{row.row_index}行结果栏没有可确认的OK", report.sheet, row.row_index, evaluation_column or 1))
            unknown += open_
    gaps = [*unread_gaps(inspection, evaluation_gaps, "结果栏"), *unread_gaps(inspection, unknown)]
    if outcomes or gaps:
        return proof(inspection, [*outcomes, *gaps], tuple(reminders))
    return met(inspection, f"四份报告共{checked}项要求的实测值均在要求范围内且结果为OK", tuple(reminders))


def report_signatures(inspection: InspectionReports, selection: ReportSignatures) -> ClauseProof:
    inspection.readable(pictures=True)
    reports, missing = inspection.by_titles(selection.reports)
    applicable = [report for report in reports if inspection.requirement_rows(report) or report.title in selection.exemptible and inspection.header_mark(report, selection.exemptions) is not None]
    if not applicable and not missing:
        return proof(inspection, [NotApplicable(basis="四份报告均在，要求列都没有内容，本条没有须签字的报告（要求列本身按IR:2判）", witnesses=tuple(inspection.tables.reads.sources))])
    unknown: list[str] = []
    signed: list[str] = []
    seals: list[str] = []
    open_seal = False
    foreign: list[str] = []

    inventory = inspection.report_inventory() if missing else ()
    outcomes: list = [
        observed_defect(point_id=f"missing-report:{title}", requirement=f"文件中有{title}", observation=f"文件缺少{title}", rule_quote=FOUR_REPORTS_3, sources=inventory) for title in missing
    ]
    anchors: list[EvidenceSource | None] = []
    seal_regions = []
    asked = "“供应商负责人”区域有供应商负责人的签字"
    for report in applicable:
        area = inspection.signature_area(report)
        if area is None:
            header = cell_site(inspection.tables, report.sheet, report.header, report.band[0])
            outcomes.append(
                observed_defect(
                    point_id=f"supplier-signature-area:{report.sheet.title}", requirement=asked, observation=f"“{report.sheet.title}”没有供应商负责人签署区", rule_quote=SIGNATURE, sources=(header,)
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
                    observed_defect(
                        point_id=occurrence("supplier-signature", region),
                        requirement=asked,
                        observation=f"“{report.sheet.title}”供应商负责人处没有签字",
                        rule_quote=SIGNATURE,
                        sources=region or (anchor,),
                    )
                )
            continue
        facts = [(box, inspection.picture(data, report.sheet.title, box)) for box, data in inside]
        for box, fact in facts:
            locator = {"kind": "xlsx_range", "sheet": report.sheet.title, "start": ref(box[0], box[1]), "end": ref(box[2], box[3])}
            if fact.handwritten_signature or fact.ink_seal:
                inspection.tables.reads.record(locator, "签署区的签名" if fact.handwritten_signature else "签署区的印章", visual=True)
        marks = [fact.handwritten_signature for _box, fact in facts]
        sign = any_of(marks)
        if sign is True:
            signed.append(report.sheet.title)
        elif sign is None:
            unknown.append(f"“{report.sheet.title}”供应商负责人处图片是否为手写签名")
        else:
            outcomes.append(
                observed_defect(
                    point_id=occurrence("supplier-signature", region),
                    requirement=asked,
                    observation=f"“{report.sheet.title}”供应商负责人处没有手写签字（区域的图片都不是手写签名）",
                    rule_quote=SIGNATURE,
                    sources=region or (anchor,),
                )
            )
        supplier = inspection.supplier(report)
        stamps = []
        for box, fact in facts:
            stamp = fact.ink_seal
            if stamp is True:
                issuer, kind = fact.issuer, fact.seal_type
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
    if outcomes or gaps:
        return proof(inspection, [*outcomes, *gaps])
    if not seals:
        if open_seal:
            return undecided(inspection, "supplier-seal-unread", "供应商印章", "供应商负责人均已签字；签署区图片是否为供应商印章未能核实，需人工复核。")
        evidence = tuple(source for region in seal_regions for source in region) if all(seal_regions) else tuple(anchors)
        defect = observed_defect(
            point_id="supplier-seal",
            requirement="须签字报告的签署区合计至少有一处供应商有效印章（供应商的“质量检验专用章”、电子章图片都算有效印章）",
            observation=("签署区印章的章面单位为" + "、".join(dict.fromkeys(foreign)) if foreign else "签署区没有公司印章"),
            rule_quote=SEAL,
            sources=evidence,
        )
        return proof(inspection, [defect], ("要求的供应商负责人均已签字（" + "、".join(signed) + "），但签署区没有任何有效印章，签署不完整",))
    return met(inspection, "有要求的报告（" + "、".join(signed) + "）供应商负责人均已签字，签署区有供应商印章（" + "、".join(seals) + "）。")


def stated(value: str, source: EvidenceSource | None) -> bool:
    return source is not None and "".join(value.split()) in "".join(source.excerpt.split())


def indexed_drawing(inspection: InspectionReports, selection: IndexedDrawing) -> ClauseProof:
    identities: dict[str, dict[str, EvidenceSource]] = {}
    part, name = inspection.identity(identities)
    if "、" in part:
        return undecided(inspection, "bubble-identity-unread", "气泡图核对的零件号", f"报告上写了多个零件号（{part}），尚不能确定按哪一个核对气泡图，需人工复核。")
    embedded = inspection.matching_sheets(selection.aliases)
    found = named_files(inspection.batch, inspection.doc.file_version_id, selection.aliases)
    if not found and not embedded:
        if has_unavailable_counterpart(inspection.batch, selection.aliases, customer="UAES"):
            return undecided(inspection, "bubble-unread", "气泡图", "已提交的相关资料无法读取，尚不能确认是否含本件气泡图。")
        number = None if part == "未写" else part
        lacking = SupplyDefect(point_id=f"document:气泡图:{number or ''}", mode="missing", document="气泡图", part_number=number)
        return proof(inspection, [Violated(defect=lacking)], (f"同批次没有物料编号“{part}”、物料名称“{name}”的气泡图，ISIR内也没有气泡图页，缺少气泡图",))
    drawings: list[tuple[Original, str | None]] = [(inspection.doc, title) for title in embedded]
    drawings.extend((Original(version_of(item), Path(item.file_url)), None) for item in found)
    if len(drawings) == 1 and part not in {"", "未写"} and name not in {"", "未写"}:
        original, sheet = drawings[0]
        drawing = numbered_drawing(original, sheet, inspection.tables.reads.record)
        if drawing:
            # The drawing's part number is compared as written, only layout spaces removed.
            if (drawing.part, drawing.name) != ("".join(part.split()), name):
                if has_unavailable_counterpart(inspection.batch, selection.aliases, customer="UAES"):
                    return undecided(inspection, "bubble-unread", "气泡图", "已读图纸不是本件；另有未读资料，尚不能确认本件气泡图是否已提供。")
                outcomes: list = []
                for role, field, expected, actual in (("part", "零件号", "".join(part.split()), drawing.part), ("name", "零件名称", name, drawing.name)):
                    if expected != actual:
                        # Distinct report values are not a single expected title-block value.
                        own = identities.get(role, {})
                        pair = (next(iter(own.values())), *drawing.subjects) if len(own) == 1 and drawing.subjects else ()
                        if len(pair) >= 2 and pair[0].locator != pair[1].locator and stated(expected, pair[0]) and stated(actual, pair[1]):
                            defect: Violated | Undetermined = Violated(
                                defect=ConflictDefect(
                                    point_id=role, field=field, left_role="检验报告", right_role="气泡图标题栏", left_value=expected, right_value=actual, left_source=pair[0], right_source=pair[1]
                                )
                            )
                        else:
                            defect = observed_defect(
                                point_id=role,
                                requirement=f"气泡图标题栏的{field}与检验报告一致",
                                observation=f"检验报告的{field}为“{expected}”，气泡图标题栏为“{actual}”",
                                rule_quote=BUBBLE_IDENTITY,
                                sources=(*own.values(), *drawing.subjects) if own and drawing.subjects else (),
                            )
                        outcomes.append(defect)
                return proof(inspection, outcomes, (f"气泡图标题栏写“{drawing.part}／{drawing.name}”，与本报告“{part}／{name}”不一致",))
            items: dict[str, tuple[EvidenceSource, Read[str]]] = {}
            complete = True
            for report in inspection.reports(selection.report):
                for row in report.rows:
                    index = report.item_number(row)
                    if not index:
                        continue
                    if index in items:
                        complete = False
                        continue
                    index_site = inspection.tables.cite(report.sheet, row.row_index, row.columns["尺寸报告序号"].header_col)
                    spec_site = inspection.tables.cite(report.sheet, row.row_index, row.columns["尺寸报告要求"].header_col)
                    value = row.value("尺寸报告要求")
                    items[index] = index_site, Read(str(value).strip() if value is not None else "", spec_site)
                if any(
                    any(term in str(cell.value()) for term in ("形位", "几何公差", "基准", "datum", "GD&T"))
                    for cell in report.sheet.scan_non_empty(row_min=report.header, row_max=report.header, col_min=1, col_max=report.sheet.ws.max_column)
                ):
                    # Other declared specification fields must not disappear in the combined inscription.
                    complete = False
            if complete and items and not inspection.tables.limitation:
                absent = sorted(items.keys() - drawing.entries.keys())
                extra = sorted(drawing.entries.keys() - items.keys())
                outcomes = []
                notes = []
                for key in absent:
                    outcomes.append(
                        observed_defect(
                            point_id=f"missing-drawing-index:{key}",
                            requirement=f"气泡图上有与报告{key}号尺寸对应的{key}号气泡",
                            observation=f"报告有{key}号尺寸，气泡图上没有{key}号气泡",
                            rule_quote=BUBBLE_MISSING_INDEX,
                            sources=(items[key][0], *drawing.pages),
                        )
                    )
                for key in extra:
                    outcomes.append(
                        observed_defect(
                            point_id=f"missing-report-index:{key}",
                            requirement=f"报告中有与{key}号气泡对应的{key}号尺寸项",
                            observation=f"气泡图有{key}号气泡，报告中没有{key}号尺寸项",
                            rule_quote=REPORT_MISSING_INDEX,
                            sources=(drawing.entries[key].source, *(source for source, _ in items.values())),
                        )
                    )
                if absent or extra:
                    notes.append(f"气泡图与 ISIR 未闭环（共{len(absent) + len(extra)}个缺号）：图上缺{'、'.join(absent) or '无'}；报告缺{'、'.join(extra) or '无'}")
                relations = []
                mismatches = []
                for key, (_, reported) in items.items():
                    if key not in drawing.entries:
                        continue
                    inscription = drawing.entries[key]
                    field = f"{key}号尺寸要求"
                    pair = sites(inscription.source, reported.source)
                    if isinstance(inscription, Unread) or not reported.raw or not stated(inscription.raw, inscription.source) or not stated(reported.raw, reported.source):
                        outcomes.append(gap(f"specification-unread:{key}", field, f"{field}在报告或气泡图上未能定位到两端原值，无法比对", pair))
                        continue
                    relation = selection.comparison.checkpoint(f"specification:{key}", field, left=inscription, right=reported)
                    relations.append(relation)
                    same = relation.evaluate()
                    if same is None:
                        outcomes.append(gap(relation.point_id, field, f"{field}在报告或气泡图上未能完整读出，无法比对", pair))
                    elif not same:
                        mismatches.append(f"{key}：报告“{reported.raw}”，图纸“{inscription.raw}”")
                        outcomes.append(Violated(defect=relation.violation()))
                if outcomes:
                    if mismatches:
                        notes.append("同号尺寸的名义值或单边公差不同：" + "；".join(mismatches))
                    conclusion = proof(inspection, outcomes, notes)
                else:
                    conclusion = met(
                        inspection, f"图纸标题栏“{part}／{name}”一致；双向核对{len(items)}个气泡号，逐号完整标注一致（原文一致或将直径前缀、对称／非对称公差写法还原为同一名义值与单边偏差）。"
                    )
                return conclusion.model_copy(update={"relation_checks": tuple(relations)})
    places = [f"ISIR内工作表“{title}”" for title in embedded] + [f"同批次《{original_name(item)}》" for item in found]
    return undecided(
        inspection,
        "bubble-drawing-unread",
        "气泡图的件号、气泡编号与尺寸公差",
        f"有可能的气泡图（{'、'.join(places)}），检查程序尚不能读取气泡图的件号与气泡编号，未能核对物料编号“{part}”、物料名称“{name}”及与ISIR尺寸项的双向对齐和逐项尺寸公差，需人工复核。",
        tuple(inspection.tables.reads.sources),
    )
