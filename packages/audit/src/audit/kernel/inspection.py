"""UAES sample inspection reports. Read the required items and each item's own acceptance evidence."""

import re
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Literal

from documents.original import Original
from documents.table.address import ref

from audit.checker_lib.uaes.diagnostic_sites import cell_site, checked_text_range, examined_range, occurrence, sites
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.inspection import GeometricField, InspectionReports, Nominal, Report, geometric_value, numeric_text, read_inspection, reading, unfilled
from audit.checker_lib.uaes.inspection_drawing import DrawingMark, numbered_drawing
from audit.checker_lib.uaes.inspection_release import read_releases
from audit.checker_lib.uaes.inspection_rules import (
    BUBBLE_IDENTITY,
    BUBBLE_MISSING_INDEX,
    BUBBLE_SPEC,
    DIMENSION_REPORT,
    FOUR_REPORTS_2,
    FOUR_REPORTS_3,
    MISSING_VALUE,
    OUTSIDE_1,
    OUTSIDE_2,
    REPORT_MISSING_INDEX,
    REQUIREMENT_COLUMN,
    RESULT_CONFLICT,
    RESULT_OK,
    SEAL,
    SIGNATURE,
    SINGLE_LIMIT,
)
from audit.checker_lib.uaes.resources import combine
from audit.checker_lib.uaes.resources.inspection import (
    CHECKMARKS,
    INSPECTION,
    PDF_SPECS,
    REPORTS,
)
from audit.engine.rule_engine import Row
from audit.kernel.table_receipts import table_gap as gap
from audit.models import EvidenceSource
from audit.proofs import (
    ClauseProof,
    ConflictDefect,
    IndexedDrawing,
    InSetExpect,
    Met,
    NotApplicable,
    NumericInterval,
    ReadFailure,
    ReportResults,
    ReportSignatures,
    SampleColumns,
    SupplyDefect,
    TargetCheckpoint,
    TargetDefect,
    Undetermined,
    UnreadGap,
    Violated,
    observed_defect,
    outcome_sources,
)
from audit.tools.audit_ir import Read, Unread, check_scalar
from audit.tools.batch import has_unavailable_counterpart, named_files, original_name, related_files, version_of
from audit.tools.compare import any_of, compact, same_unique

READ = partial(read_inspection, resource=combine(INSPECTION), layouts=PDF_SPECS, reports=REPORTS)

APPROVAL = "顾客工程批准或偏差许可"


def measurement_gap(reason: str, source: EvidenceSource | None, *support: EvidenceSource | None) -> Undetermined:
    """Keep the unresolved cell first. Its own specification can explain the gap but cannot replace the reading."""
    found = (sites(source, *support) or (source,)) if source is not None else ()
    locator = source.locator if source is not None else None
    precise = locator is not None and (locator.kind in {"xlsx_cell", "pdf_cell"} or (locator.kind == "pdf_page" and locator.region is not None and None not in locator.region))
    return Undetermined(
        gap=UnreadGap(
            point_id=occurrence("measurement-unread", found),
            merge_scope="file" if precise else "clause",
            scope_label="测量记录",
            reason=f"{reason}，需人工复核",
            sources=found,
        )
    )


def proof(inspection: InspectionReports, outcomes, notes=(), *, target_checks: tuple[TargetCheckpoint, ...] = ()) -> ClauseProof:
    """Everything this read cited is searched evidence of the proof, whatever outcome it supports."""
    return ClauseProof.from_points(outcomes, inspection.tables.reads.sources, notes=notes, target_checks=target_checks)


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


def measured_rows(inspection: InspectionReports, report: Report, unknown: list[Undetermined]) -> list[Row]:
    """A sample without a requirement cannot inherit a tolerance from its neighbour."""
    rows = []
    if report.shared:
        unassigned = sum(row.row_index not in report.groups and any(inspection.measurement_cells(report, row.row_index)) for row in report.rows)
        if unassigned:
            reason = f"“{report.sheet.title}”共用实测区有{unassigned}行缺少明确的分行或填写说明，无法区分供应商与客户读数。不能凭列数推断件数或穴号"
            unknown.append(measurement_gap(reason, cell_site(inspection.tables, report.sheet, report.header, report.band.start)))
    for position, row in enumerate(report.rows):
        if report.group_heading(position):
            continue
        if compact(report.requirement(row)):
            rows.append(row)
        elif samples := list(readings(inspection, report, row.row_index)):
            cell_site(inspection.tables, report.sheet, row.row_index, row.columns[f"{report.title}要求"].header_col)
            first = cell_site(inspection.tables, report.sheet, row.row_index, samples[0][0])
            unknown.append(measurement_gap(f"“{report.sheet.title}”第{row.row_index}行有实测值，未确定对应要求", first))
    return rows


@dataclass(frozen=True)
class Exceedance:
    value: str
    column: int
    interval: NumericInterval
    difference: str


def compare_measurements(inspection: InspectionReports, report: Report, row: Row, requirement, interval: NumericInterval | Nominal | None) -> tuple[list[Exceedance], list[Undetermined]]:
    where = f"“{report.sheet.title}”第{row.row_index}行"
    expected = tuple(cell_site(inspection.tables, report.sheet, *cell) for cell in report.requirement_cells(row))
    if interval is None:
        unread = re.search(r"\d", numeric_text(requirement))
        return [], [measurement_gap(f"{where}要求“{requirement}”的范围或单位未能确定", *expected)] if unread else []

    def unread_value(column: int, reason: str) -> Undetermined:
        measured = cell_site(inspection.tables, report.sheet, row.row_index, column)
        headers = [unit.source for unit in (report.requirement_unit, report.measurement_unit(column)) if unit]
        return measurement_gap(reason, measured, *expected, *headers)

    outside, unknown = [], []
    samples = list(readings(inspection, report, row.row_index))
    cavity = row.columns.get("尺寸报告穴号")
    if report.conflicting_cavity or (cavity and not report.cavity(row)):
        source = report.cavity_source if not cavity else cell_site(inspection.tables, report.sheet, row.row_index, cavity.header_col)
        reason = f"{where}穴号不明确，无法将读数归到具体模穴"
        unknown.append(measurement_gap(reason, source))
    if row.row_index in report.groups and len(samples) != len(report.band):
        missing = [c for c in report.band if not any(column == c for column, _, _ in samples)]
        unknown.append(unread_value(missing[0], f"{where}共用实测区有{len(missing)}个位置未填读数，请核实缺测或免测依据"))
    elif not any(column in report.band for column, _, _ in samples):
        unknown.append(unread_value(report.band[0], f"{where}要求“{requirement}”没有供应商实测值"))
    for column, original, number_format in samples:
        unit = report.measurement_unit(column)
        measured = reading(original, number_format, interval.unit, unit.raw if unit else "")
        if isinstance(interval, Nominal):
            if measured is None or measured.lower != interval.value or measured.upper != interval.value:
                unknown.append(unread_value(column, f"{where}要求“{requirement}”只写名义值、没有公差，实测值“{original}”是否超差未能判定"))
            continue
        held = interval.holds(measured) if measured is not None else None
        if held is False:
            difference = ""
            if measured is not None and measured.lower is not None and measured.lower == measured.upper:
                unit_name = "" if interval.unit == "原值" else " " + interval.unit
                if interval.lower is not None and measured.lower < interval.lower:
                    difference = f"，低于下限 {interval.lower - measured.lower}{unit_name}"
                elif interval.upper is not None and measured.lower > interval.upper:
                    difference = f"，高于上限 {measured.lower - interval.upper}{unit_name}"
                else:
                    difference = "，等于不包含的边界值"
            outside.append(Exceedance(str(original), column, interval, difference))
        elif held is None:
            reason = "读数或单位未能与要求对应" if measured is None else "读数范围跨越要求边界"
            unknown.append(unread_value(column, f"{where}实测值“{original}”与要求“{requirement}”无法比较，{reason}"))
    return outside, unknown


def accepted_result(inspection: InspectionReports, report: Report, row: int) -> EvidenceSource | None:
    if report.evaluation_gap or not report.ok_column:
        return None
    selected, rejected = inspection.evaluation_marks(report, row)
    if not rejected and (selected in {"ok", "合格"} or rejected is not None and selected in CHECKMARKS):
        return cell_site(inspection.tables, report.sheet, row, report.ok_column)
    return None


def result_sites(inspection: InspectionReports, report: Report, mark: EvidenceSource) -> tuple[EvidenceSource | None, ...]:
    if report.result_labels:
        return (cell_site(inspection.tables, report.sheet, report.result_labels, report.ok_column), mark)
    return (mark,)


def measured_violations(inspection, report, row, requirement, over, *, rule_quote, approval=False):
    expected = tuple(cell_site(inspection.tables, report.sheet, *cell) for cell in report.requirement_cells(row))
    conflict = accepted_result(inspection, report, row.row_index)
    conflict_sources = []
    for item in over:
        value, column, interval = item.value, item.column, item.interval
        measured = cell_site(inspection.tables, report.sheet, row.row_index, column)
        headers = [unit.source for unit in (report.requirement_unit, report.measurement_unit(column)) if unit]
        field = "客户实测值" if report.customer(row.row_index, column) else "供应商实测值"
        labels = []
        if report.shared:
            headers.append(cell_site(inspection.tables, report.sheet, report.header, column))
            if row.row_index not in report.groups:
                field = "共用区实测值"
        if cavity := report.cavity(row):
            labels.append(f"穴号{cavity}")
            if report.cavity_source:
                headers.append(report.cavity_source)
        for name in ("尺寸报告穴号", "尺寸报告样件号"):
            if name in row.columns and compact(key := row.value(name)):
                headers.append(cell_site(inspection.tables, report.sheet, row.row_index, row.columns[name].header_col))
                if name == "尺寸报告样件号":
                    labels.append(f"样件号{key}")
        if column in report.sample_labels:
            line, sample = report.sample_labels[column]
            headers.append(cell_site(inspection.tables, report.sheet, line, column))
            labels.append(f"读数栏{sample}")
        pair = sites(*expected, measured)
        # The range is imposed by this report's requirement cell, not by a numeric literal in the frozen clause.
        bounds = ""
        if interval.lower is not None and interval.upper is not None:
            left = "[" if interval.lower_inclusive else "("
            right = "]" if interval.upper_inclusive else ")"
            unit = "" if interval.unit == "原值" else " " + interval.unit
            bounds = f"（{left}{interval.lower}, {interval.upper}{right}{unit}）"
        elif report.title == "尺寸报告":
            rule_quote = SINGLE_LIMIT
        operands = (*expected, measured, *headers)
        if all(operands):
            conflict_sources.extend(operands)
        prefix = "、".join(labels) + "，" if labels else ""
        yield observed_defect(
            point_id=occurrence("measurement-outside", pair),
            requirement=f"实测值在要求“{requirement}”范围内" + ("；超差时同批提交具体指向该超差项的顾客工程批准或偏差许可，或在已写明超差量的该行由顾客工程师在“顾客工程师”栏签名" if approval else ""),
            observation=f"{prefix}{field}“{value}”超出要求“{requirement}”{bounds}{item.difference}",
            rule_quote=rule_quote,
            sources=operands,
        )
    if conflict and conflict_sources:
        yield observed_defect(
            point_id=occurrence("measurement-ok-conflict", (conflict,)),
            requirement="按实际读数核对结果，并核实超差项的处理依据",
            observation=f"要求“{requirement}”的实测值超差，同行却标为合格（{conflict.excerpt}），结论与实测矛盾",
            rule_quote=RESULT_CONFLICT,
            sources=(*conflict_sources, *result_sites(inspection, report, conflict)),
        )


@dataclass(frozen=True)
class Deviation:
    """Keep all out-of-range samples and the approval evidence on their own report row."""

    index: str
    specification: str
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
    unknown: list[Undetermined] = []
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
            reason = f"{where}实测值有读数的列数为{len(filled)}，不是{selection.multiple}或{selection.multiple}的倍数"
            area = sites(examined_range(inspection.tables, report.sheet, report.header, min(report.band), max((r.row_index for r in report.rows), default=report.header), max(report.band)))
            count_defects.append(
                observed_defect(
                    point_id=occurrence("measurement-column-count", area),
                    requirement=f"有读数的实测值列数为{selection.multiple}的正整数倍（整列只填“/”的列不算有读数）",
                    observation=reason,
                    rule_quote=selection.count_quote,
                    sources=area or (header,),
                )
            )
        else:
            notes.append(f"{where}实测值有读数的列数为{len(filled)}")
        for row in measured_rows(inspection, report, unknown):
            index = report.item_number(row)
            requirement = report.requirement(row)
            if report.groups.get(row.row_index, row) is row:
                items.append((index, compact(requirement)))
            standard = report.standard(requirement)
            over, open_ = compare_measurements(inspection, report, row, requirement, standard)
            if isinstance(standard, Nominal):
                skipped += 1
            if over:
                location = f"“{report.sheet.title}”第{row.row_index}行"
                values = "、".join(f"{ref(row.row_index, item.column)}={item.value}{item.difference}" for item in over)
                marked = "，同行标为合格，与实测矛盾" if accepted_result(inspection, report, row.row_index) else ""
                inline = inspection.inline_review(report, row.row_index)
                requirement_columns = {column for _, column in report.requirement_cells(row)}
                if inline == "signed" and not inspection.states_exceedance(report, row.row_index, {*requirement_columns, *report.band, *report.customer_band}):
                    inline = "unknown"
                deviations.append(
                    Deviation(
                        index=index,
                        specification=compact(requirement),
                        description=Place.of(f"{location}要求“{requirement}”实测值{values}超差{marked}", report.sheet, row.row_index, over[0].column),
                        points=tuple(measured_violations(inspection, report, row, requirement, over, rule_quote=OUTSIDE_1, approval=True)),
                        inline=inline,
                    )
                )
            unknown += open_
    outcomes = [*count_defects, *unknown]
    if deviations:
        listed = "；".join(inspection.tables.named(d.description) for d in deviations)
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
        failed = {version: records for version, records in observed.items() if isinstance(records, ReadFailure)}
        if failed:
            measured = tuple(dict.fromkeys(source for d in deviations if d.inline != "signed" for point in d.points for source in outcome_sources(point)))
            for version, failure in failed.items():
                outcomes.append(gap(f"approval-read:{version}", APPROVAL, failure.reason, measured, failure=failure))
        uncovered_points: list[Violated | Undetermined] = []
        unresolved: list[Violated | Undetermined] = []
        countersigned: list[str] = []
        accepted: list[str] = []
        for deviation in deviations:
            if deviation.inline == "signed":
                countersigned.append(str(deviation.description))
                continue
            index, specification = deviation.index, deviation.specification
            unique_item = bool(index) and items.count((index, specification)) == 1
            dispositions: set[str] = set()
            for item in pending:
                records = observed.get(version_of(item))
                if isinstance(records, ReadFailure):
                    continue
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
            elif failed:
                continue
            elif "covered" in dispositions:
                accepted.append(str(deviation.description))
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
        if not uncovered_points and not unresolved and not failed:
            notes.append("本批超差项均有明确对应本件和超差项的顾客批准")
        if accepted:
            notes.append(f"顾客批准覆盖的实测偏差：{'；'.join(accepted)}")
        if countersigned:
            notes.append(f"提醒：{'；'.join(countersigned)}。顾客工程师已在相应行的“顾客工程师”栏签名，按顾客工程批准算覆盖")
    if outcomes:
        return proof(inspection, outcomes, tuple(notes))
    note = f"（{skipped}项要求只写名义值、报告上没有公差，实测值均等于名义值）" if skipped else ""
    return met(inspection, "；".join(notes) + f"；未发现未经批准的超差{note}。")


def missing_measurement(inspection: InspectionReports, report: Report, row: Row, requirement: str) -> Violated | Undetermined | None:
    """Absence needs the whole item's reading area, independent of any tolerance."""
    first = row.row_index
    if report.shared and report.groups.get(first) is not row:
        return None
    lines = range(first, first + (3 if report.shared else 1))
    if any(any(inspection.measurement_cells(report, line)) for line in lines):
        return None
    results: list[EvidenceSource | None] = []
    for line in lines:
        if not any(inspection.evaluation_marks(report, line)):
            continue
        mark = accepted_result(inspection, report, line)
        if mark is None:
            return None
        results.extend(result_sites(inspection, report, mark))
    if not results:
        return None
    expected = tuple(cell_site(inspection.tables, report.sheet, *cell) for cell in report.requirement_cells(row))
    areas = tuple(checked_text_range(inspection.tables, report.sheet, first, band.start, lines[-1], band.stop - 1) for band in (report.band, report.customer_band) if band)
    if not areas or not all(areas):
        return None
    return observed_defect(
        point_id=occurrence("measurement-missing", sites(*expected, *results)),
        requirement="填写定量尺寸项的实测值，免测时提供对应依据",
        observation=f"要求“{requirement}”只有合格结论，实测区没有读数",
        rule_quote=MISSING_VALUE,
        sources=sites(*expected, *areas, *results),
    )


def report_results(inspection: InspectionReports, selection: ReportResults) -> ClauseProof:
    inspection.readable()
    reports, missing = inspection.by_titles(selection.reports)
    unknown: list[Undetermined] = []
    target_checks: list[TargetCheckpoint] = []
    result_criterion = InSetExpect(
        allowed=tuple(value.upper() for value in sorted(selection.accepted)),
        rejected_tokens=tuple(value.upper() for value in sorted(selection.rejected)),
        case_insensitive=True,
    )
    reminders, checked = [], 0
    inventory = inspection.report_inventory() if missing else ()
    outcomes: list = [
        observed_defect(point_id=f"missing-report:{title}", requirement=f"文件中有{title}", observation=f"文件缺少{title}", rule_quote=FOUR_REPORTS_2, sources=inventory) for title in missing
    ]
    for report in reports:
        if report.evaluation_gap:
            unknown.append(gap("measurement-unread", "结果栏", f"{report.evaluation_gap}，需人工复核"))
        rows = measured_rows(inspection, report, unknown)
        exempt_text = {compact(mark) for mark in selection.exemptions}
        only_markers = bool(rows) and all(compact(report.requirement(row)) in exempt_text for row in rows)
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
        missing_item = None
        for row in rows:
            if report.groups.get(row.row_index, row) is missing_item:
                continue
            checked += 1
            verdict = None
            evaluation_column = report.ok_column
            ok_site = cell_site(inspection.tables, report.sheet, row.row_index, report.ok_column)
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
            requirement = report.requirement(row)
            standard = report.standard(requirement)
            if report.title == "尺寸报告" and standard is not None and not report.evaluation_gap:
                if missing_reading := missing_measurement(inspection, report, row, requirement):
                    outcomes.append(missing_reading)
                    missing_item = row
                    continue
            over, open_ = compare_measurements(inspection, report, row, requirement, standard)
            if over:
                outcomes.extend(measured_violations(inspection, report, row, requirement, over, rule_quote=OUTSIDE_2))
            if verdict is False:
                source = cell_site(inspection.tables, report.sheet, row.row_index, report.nok_column or report.ok_column)
                area = sites(source)
                if report.nok_column is None and source is not None and source.file_version_id == inspection.doc.file_version_id and result_criterion.is_violated_by(source.excerpt):
                    defect: Violated | Undetermined = Violated(
                        defect=TargetDefect(point_id=occurrence("evaluation-not-ok", area), field="结果", source=source, actual=source.excerpt.strip(), expect=result_criterion, rule_quote=RESULT_OK)
                    )
                else:
                    observation = f"“结果”栏写的是“{source.excerpt}”" if source else "“结果”不是“OK”"
                    if report.nok_column and report.result_labels:
                        area = sites(source, cell_site(inspection.tables, report.sheet, report.result_labels, report.nok_column))
                        observation = f"“不合格”栏标记为“{source.excerpt}”" if source else "同行标记为不合格"
                    defect = observed_defect(
                        point_id=occurrence("evaluation-not-ok", area),
                        requirement="同行“结果”为“OK”",
                        observation=observation,
                        rule_quote=RESULT_OK,
                        sources=area,
                    )
                outcomes.append(defect)
            elif verdict is None and not report.evaluation_gap:
                reason = f"“{report.sheet.title}”第{row.row_index}行结果栏没有可确认的OK，需人工复核"
                source = ok_site if evaluation_column == report.ok_column else cell_site(inspection.tables, report.sheet, row.row_index, evaluation_column)
                area = sites(source)
                point_id = occurrence("measurement-unread", area)
                # Split marks and the conflict with an out-of-range value need the whole row to be re-evaluated.
                if (
                    not over
                    and report.nok_column is None
                    and evaluation_column is not None
                    and source is not None
                    and source.file_version_id == inspection.doc.file_version_id
                    and source.kind == "structure"
                    and source.locator.kind == "xlsx_cell"
                    and source.locator.cell == ref(row.row_index, evaluation_column)
                ):
                    review = check_scalar(Unread(reason, source), result_criterion, point_id=point_id, field="结果", rule_quote=RESULT_OK)
                    outcomes.extend(review.outcomes)
                    target_checks.extend(review.target_checks)
                else:
                    unknown.append(gap(point_id, "结果栏", reason, area))
            unknown += open_
    if outcomes or unknown:
        return proof(inspection, [*outcomes, *unknown], tuple(reminders), target_checks=tuple(target_checks))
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


@dataclass(frozen=True)
class ReportDimension:
    cavity: str
    index: EvidenceSource
    requirement: str
    cells: tuple[EvidenceSource, ...]
    controls: tuple[GeometricField, ...]
    cavity_sites: tuple[EvidenceSource, ...]

    def inscription(self) -> str:
        # The split-column reader groups both signed offsets in parentheses.
        return re.sub(r"\(([+-][\d.]+/[+-][\d.]+)\)", r" \1", self.requirement)


def compare_controls(entry: ReportDimension, mark: DrawingMark, field: str):
    for role, value in (("形位公差", mark.geometry), ("基准", mark.datum)):
        columns = [column for column in entry.controls if column.role == role]
        if value is None and all(column.blank for column in columns):
            continue
        evidence = sites(mark.source, entry.index, *entry.cavity_sites, *(site for column in columns for site in (column.header, column.value)))
        name = f"{field}的{role}"
        point_id = occurrence("datum" if role == "基准" else "geometry", (entry.index,))
        actual = columns[0].value.excerpt if len(columns) == 1 else ""
        drawn = geometric_value(value or "", datum=role == "基准") if value and stated(value, mark.source) else None
        measured = geometric_value(actual, datum=role == "基准")
        if drawn is None or measured is None:
            yield gap(point_id, name, f"{name}未能在两份原件上唯一对应，请核实标注与填写位置。", evidence)
        elif drawn != measured:
            yield observed_defect(point_id, f"{name}与图纸一致", f"{name}在图纸上为“{value}”，报告中为“{actual}”", BUBBLE_SPEC, evidence)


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
    if part not in {"", "未写"} and name not in {"", "未写"}:
        revisions = identities.get("drawing_revision", {})
        candidates = [numbered_drawing(original, sheet, inspection.tables.reads.record, read_revision=bool(revisions)) for original, sheet in drawings]
        expected_identity = ("".join(part.split()), name)
        if len(candidates) == 1:
            drawing = candidates[0]
        else:
            same_part = [d for d in candidates if d and (d.part, d.name) == expected_identity]
            matches = [d for d in same_part if not revisions or set(d.revisions) == revisions.keys()]
            if None in candidates or len(matches) != 1 or any("" in d.revisions or len(set(d.revisions)) > 1 for d in same_part):
                return undecided(inspection, "bubble-ambiguous", "同件气泡图", "同批有多份气泡图，未能按物料编号、名称及明示图纸版次唯一对应，需核实适用图纸。", tuple(inspection.tables.reads.sources))
            drawing = matches[0]
        if drawing:
            # The drawing's part number is compared as written, only layout spaces removed.
            if (drawing.part, drawing.name) != expected_identity:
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
            if revisions and (len(revisions) != 1 or set(drawing.revisions) != revisions.keys()):
                return undecided(
                    inspection,
                    "bubble-revision",
                    "气泡图适用版本",
                    f"报告所列图纸版次为“{'、'.join(revisions)}”，气泡图标题栏为“{'、'.join(dict.fromkeys(v or '未读出' for v in drawing.revisions))}”，未能对应同版，需核实适用图纸。",
                    sites(*revisions.values(), *drawing.subjects),
                )
            items: dict[str, list[ReportDimension]] = {}
            geometry: list[EvidenceSource] = []
            for report in inspection.reports(selection.report):
                columns = list(inspection.geometric_columns(report))
                geometry.extend(header for role, _, header in columns if not role)
                for position, row in enumerate(report.rows):
                    if report.group_heading(position) or report.groups.get(row.row_index, row) is not row:
                        continue
                    index = report.item_number(row)
                    if not index:
                        continue
                    index_site = inspection.tables.cite(report.sheet, row.row_index, row.columns["尺寸报告序号"].header_col)
                    cells = sites(*(inspection.tables.cite(report.sheet, *cell) for cell in report.requirement_cells(row)))
                    controls = tuple(inspection.geometric_field(report, row.row_index, *column) for column in columns if column[0])
                    cavity_sites = []
                    if report.cavity_source:
                        cavity_sites.append(report.cavity_source)
                    if cavity := row.columns.get("尺寸报告穴号"):
                        cavity_sites.append(inspection.tables.cite(report.sheet, row.row_index, cavity.header_col))
                    items.setdefault(index, []).append(ReportDimension(report.cavity(row), index_site, report.requirement(row), cells, controls, tuple(cavity_sites)))
            if items and not inspection.tables.limitation:
                absent = sorted(items.keys() - drawing.entries.keys())
                extra = sorted(drawing.entries.keys() - items.keys())
                outcomes = []
                notes = []
                if geometry:
                    outcomes.append(gap("geometry", "形位公差与基准", "报告另列标注，未能区分形位公差与基准栏。", sites(*geometry)))
                for key in absent:
                    outcomes.append(
                        observed_defect(
                            point_id=f"missing-drawing-index:{key}",
                            requirement=f"气泡图上有与报告{key}号尺寸对应的{key}号气泡",
                            observation=f"报告有{key}号尺寸，气泡图上没有{key}号气泡",
                            rule_quote=BUBBLE_MISSING_INDEX,
                            sources=(*(entry.index for entry in items[key]), *drawing.pages),
                        )
                    )
                for key in extra:
                    outcomes.append(
                        observed_defect(
                            point_id=f"missing-report-index:{key}",
                            requirement=f"报告中有与{key}号气泡对应的{key}号尺寸项",
                            observation=f"气泡图有{key}号气泡，报告中没有{key}号尺寸项",
                            rule_quote=REPORT_MISSING_INDEX,
                            sources=(*(mark.source for mark in drawing.entries[key].values()), *(entry.index for entries in items.values() for entry in entries)),
                        )
                    )
                if absent or extra:
                    notes.append(f"气泡图与 ISIR 未闭环（共{len(absent) + len(extra)}个缺号）：图上缺{'、'.join(absent) or '无'}；报告缺{'、'.join(extra) or '无'}")
                relations = []
                mismatches = []
                for key, entries in items.items():
                    if key not in drawing.entries:
                        continue
                    marks = drawing.entries[key]
                    common = marks.get(None) if len(marks) == 1 else None
                    cavities = {entry.cavity for entry in entries}
                    missing_label = "" in cavities and (len(entries) > 1 or any(e.cavity_sites for e in entries))
                    if len(cavities) < len(entries) or missing_label or (not common and ("" in cavities or cavities != marks.keys())):
                        sources = sites(*(mark.source for mark in marks.values()), *(s for entry in entries for s in (entry.index, *entry.cavity_sites)))
                        outcomes.append(gap(f"cavity:{key}", f"{key}号尺寸的模穴对应关系", f"{key}号尺寸未能在报告与气泡图间按穴号唯一对应。", sources))
                    for entry in entries:
                        mark = common or (marks.get(entry.cavity) if entry.cavity else None)
                        if mark is None:
                            continue
                        field = (f"穴号 {entry.cavity} 的" if entry.cavity else "") + f"{key}号尺寸要求"
                        outcomes.extend(compare_controls(entry, mark, field))
                        inscription = mark.requirement
                        point_id = f"specification-unread:{key}" if isinstance(inscription, Unread) else f"specification:{key}"
                        if len(entries) > 1:
                            point_id = occurrence(point_id, (entry.index,))
                        pair = sites(inscription.source, *(entry.cells or (entry.index,)))
                        if isinstance(inscription, Unread) or not entry.requirement or not stated(inscription.raw, inscription.source) or not entry.cells:
                            outcomes.append(gap(point_id, field, f"{field}在报告或气泡图上未能定位到两端原值，无法比对", pair))
                            continue
                        if len(entry.cells) == 1:
                            if not stated(entry.requirement, entry.cells[0]):
                                outcomes.append(gap(point_id, field, f"{field}在报告上未能定位到原值，无法比对", pair))
                                continue
                            reported = Read(entry.requirement, entry.cells[0])
                            relation = selection.comparison.checkpoint(point_id, field, left=inscription, right=reported)
                            relations.append(relation)
                            same = relation.evaluate()
                        else:
                            # Split nominal and deviations cannot be attributed to a single cell.
                            same = selection.comparison.comparison.matches(inscription.raw, entry.inscription())
                        if same is None:
                            outcomes.append(gap(point_id, field, f"{field}在报告或气泡图上未能完整读出，无法比对", pair))
                        elif not same:
                            observation = f"{field}：报告“{entry.requirement}”，图纸“{inscription.raw}”"
                            mismatches.append(observation)
                            if len(entry.cells) == 1:
                                outcomes.append(Violated(defect=relation.violation()))
                            else:
                                outcomes.append(observed_defect(point_id, f"{field}与图纸一致", observation, BUBBLE_SPEC, pair))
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
