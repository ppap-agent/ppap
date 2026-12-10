"""UAES sample inspection reports. Read the required items and each item's own acceptance evidence."""

import re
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
from audit.clauses import Verdict, clause, na, ng, ok, unable
from audit.contracts import DiagnosticPoint, EvidenceSource, MismatchPoint, UnreadPoint
from audit.engine.rule_engine import Row
from audit.tools.audit_diagnostics import condition_failure, diagnosed, missing_document
from audit.tools.batch import has_unavailable_counterpart, named_files, original_name, related_files, version_of
from audit.tools.compare import any_of, compact, same_unique
from audit.tools.quantity_ir import same_spec_text
from documents.table.address import ref

READ = partial(read_inspection, resource=combine(INSPECTION), layouts=PDF_SPECS, reports=REPORTS)


def deviations(inspection: InspectionReports, report: Report, row: Row, requirement) -> list[Place]:
    """A nominal written without tolerance states no interval: a reading equal to it cannot exceed one, any other is undecided."""
    where = f"“{report.sheet.title}”第{row.row_index}行"
    found = re.search(r"[-+]?\d+(?:\.\d+)?", str(requirement) if isinstance(requirement, (int, float)) else numeric_text(requirement))
    nominal = float(found.group()) if found else None
    undecided = []
    for column, original, number_format in inspection.measurement_cells(report, row.row_index):
        measured = reading(original, number_format, False)
        if measured is not None and nominal is not None and measured == (nominal, nominal):
            continue
        undecided.append(Place.of(f"{where}要求“{requirement}”只写名义值、没有公差，实测值“{original}”是否超差未能判定", report.sheet, row.row_index, column))
    return undecided


def compare_measurements(inspection: InspectionReports, report: Report, row: Row, requirement) -> tuple[list[tuple[str, int]], list[Place], list[float]]:
    where = f"“{report.sheet.title}”第{row.row_index}行"
    interval = limits(requirement)
    if interval is None:
        asked = row.columns[f"{report.title}要求"].header_col
        if bare(requirement):
            return [], deviations(inspection, report, row, requirement), []
        unread = re.search(r"\d", numeric_text(requirement))
        return [], [Place.of(f"{where}要求“{requirement}”的范围未能读取", report.sheet, row.row_index, asked)] if unread else [], []

    percent = "%" in numeric_text(requirement)
    outside, unknown, values = [], [], []
    for column, original, number_format in inspection.measurement_cells(report, row.row_index):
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


def measured_violations(inspection, report, row, requirement, over, *, approval=False):
    expected = cell_site(inspection.tables, report.sheet, row.row_index, row.columns[f"{report.title}要求"].header_col)
    for value, column in over:
        pair = sites(expected, cell_site(inspection.tables, report.sheet, row.row_index, column))
        # The range is imposed by this report's requirement cell, not by a numeric literal in the frozen clause.
        yield condition_failure(
            point_id=occurrence("measurement-outside", pair),
            requirement=f"实测值在要求“{requirement}”范围内" + ("；超差时同批提交具体指向该超差项的顾客工程批准或偏差许可，或在已写明超差量的该行由顾客工程师在“顾客工程师”栏签名" if approval else ""),
            observation=f"实测值“{value}”超出要求“{requirement}”",
            sources=pair,
        )


def located_gaps(inspection, places):
    for place in places:
        source = cell_site(inspection.tables, *place.cell) if isinstance(place, Place) and place.cell is not None else None
        yield UnreadPoint(point_id=occurrence("measurement-unread", (source,)), scope="测量记录", reason=str(place), sources=(source,)) if source is not None else None


@clause("IR:1", title="尺寸报告实测值列数与超差", formats=FORMATS, read=READ)
def clause_1(inspection: InspectionReports) -> Verdict:
    inspection.readable()
    reports = inspection.reports("尺寸报告")
    if not reports:
        if inspection.tables.scope.workbook is None:
            return unable("PDF原件未能读出表格，尚不能确认是否包含尺寸报告，需人工复核。", None)
        inspection.cite_sheet_names()
        if inspection.tables.limitation:
            return unable(f"未找到尺寸报告，但原件表格未能完整读出（{inspection.tables.limitation.rstrip('。')}），尚不能确认是否缺少，需人工复核。", None)
        point = condition_failure(point_id="missing-dimension-report", requirement="文件中有尺寸报告", observation="没有尺寸报告", sources=inspection.report_inventory())
        return diagnosed(ng("缺少尺寸报告。", None), point, complete=True)
    notes, wrong, outside, unknown, skipped = [], [], [], [], 0
    exceedances: list[tuple[str, str, str | None, bool]] = []
    indexes: list[str] = []
    count_points, deviations_by_item = [], []
    for report in reports:
        # A column holding only “/” has no reading (IR:1).
        filled = [column for column in report.band if any((cell := report.sheet.cell(row.row_index, column)).has_data() and not unfilled(cell.value()) for row in report.rows)]
        where = f"尺寸报告“{report.sheet.title}”"
        if not filled or len(filled) % 3:
            inspection.tables.cite(report.sheet, report.header, report.band[0])
            wrong.append(f"{where}实测值有读数的列数为{len(filled)}，不是3或3的倍数")
            area = sites(examined_range(inspection.tables, report.sheet, report.header, min(report.band), max((r.row_index for r in report.rows), default=report.header), max(report.band)))
            count_points.append(
                condition_failure(
                    point_id=occurrence("measurement-column-count", area),
                    requirement="有读数的实测值列数为3的正整数倍（整列只填“/”的列不算有读数）",
                    observation=f"有读数的实测值列为{len(filled)}列",
                    sources=area,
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
                inspection.tables.cite(report.sheet, row.row_index, row.columns[f"{report.title}要求"].header_col)
                asked = row.columns[f"{report.title}要求"].header_col
                deviations_by_item.append(tuple(measured_violations(inspection, report, row, requirement, over, approval=True)))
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
        return diagnosed(ng("；".join(wrong) + "。", None), *count_points, complete=not outside and not unknown)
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
        if not approvals and unread_permit:
            return unable(f"{listed}；本批有无法读取的批准资料，尚不能确认是否覆盖该超差项。", None)
        if not approvals and not any(inline for _, _, inline, _ in exceedances):
            return diagnosed(
                ng(f"{listed}；同批次没有顾客工程批准或偏差许可，按超差判不通过。", None, diagnostic_points=(missing_document("顾客工程批准或偏差许可"),)),
                *(point for group in deviations_by_item for point in group),
                complete=False,  # The located measurements do not locate the missing approval.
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
            decision = ng(
                f"{listed}；检验报告零件号{part}；{suffix}；至少一项超差无对应批准。",
                None,
                diagnostic_points=(missing_document("覆盖该超差项的顾客工程批准或偏差许可", part_number=part or None),),
            )
            # The measured deviation is located, but the typed points do not bind the authorization decision.
            return diagnosed(decision, *(point for state, group in zip(states, deviations_by_item, strict=True) if state == "uncovered" for point in group), complete=False)
        if "unknown" in states:
            return unable(f"{listed}；{suffix}；尚不能确定每项是否获顾客明确接受（未明用途的逐项署名不作裁决），需人工复核。", None)
        notes.append("本批超差项均有明确对应本件和超差项的顾客批准")
        if countersigned:
            notes.append(f"提醒：尺寸报告第{'、'.join(dict.fromkeys(countersigned))}项有超差行，顾客工程师已在该行“顾客工程师”栏签名，按顾客工程批准算覆盖")
    if unknown:
        return diagnosed(
            unable("；".join(notes) + "；检查程序未能确认：" + "；".join(map(inspection.tables.named, unknown[:8])) + ("等" if len(unknown) > 8 else "") + "，需人工复核是否超差。", None),
            *located_gaps(inspection, unknown),
            complete=True,
        )
    note = f"（{skipped}项要求只写名义值、报告上没有公差，实测值均等于名义值）" if skipped else ""
    return ok("；".join(notes) + f"；未发现未经批准的超差{note}。", None)


@clause("IR:2", title="四报告要求列与实测值及OK", formats=FORMATS, read=READ)
def clause_2(inspection: InspectionReports) -> Verdict:
    inspection.readable()
    reports, missing = inspection.by_titles(tuple(REPORTS))
    violations = ["文件缺少" + "、".join(missing)] if missing else []
    unknown, reminders, evaluation_gaps, checked = [], [], [], 0
    inventory = inspection.report_inventory() if missing else ()
    points: list[DiagnosticPoint | None] = [condition_failure(point_id=f"missing-report:{title}", requirement=f"文件中有{title}", observation=f"没有{title}", sources=inventory) for title in missing]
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
            inspection.tables.cite(report.sheet, report.header, report.rows[0].columns[f"{report.title}要求"].header_col if report.rows else 1)
            violations.append(f"“{report.sheet.title}”要求列没有内容")
            column = report.rows[0].columns[f"{report.title}要求"].header_col if report.rows else None
            area = sites(examined_range(inspection.tables, report.sheet, report.header, column, max(r.row_index for r in report.rows), column)) if column is not None else ()
            target = (
                "“要求”列写明要求；确无对应试验时，在分部表头或首行整表标注“无此项要求”“不适用”“N/A”“无”“见总成级试验”之一"
                if report.title in EXEMPT_REPORTS
                else "“要求”列逐项写明要求（本报告不能整表标注不适用）"
            )
            observation = "“要求”列只有不适用一类的标注" if rows else "“要求”列没有内容"
            points.append(condition_failure(point_id=occurrence("empty-requirements", area), requirement=target, observation=observation, sources=area))
            continue
        for row in rows:
            checked += 1
            where = f"“{report.sheet.title}”第{row.row_index}行"
            verdict = None
            evaluation_column = report.ok_column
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
                points.extend(measured_violations(inspection, report, row, requirement, over))
                violations.append(Place.of(f"{where}要求“{requirement}”实测值{'、'.join(value for value, _column in over)}超出要求范围", report.sheet, row.row_index, over[0][1]))
            if verdict is False:
                source = cell_site(inspection.tables, report.sheet, row.row_index, report.nok_column or report.ok_column)
                area = sites(source)
                points.append(
                    condition_failure(
                        point_id=occurrence("evaluation-not-ok", area), requirement="同行“结果”为“OK”", observation=f"“结果”栏写的是“{source.excerpt}”" if source else "“结果”不是“OK”", sources=area
                    )
                )
                violations.append(Place.of(f"{where}结果不是OK", report.sheet, row.row_index, report.nok_column or report.ok_column or 1))
            elif verdict is None and not report.evaluation_gap:
                unknown.append(Place.of(f"{where}结果栏没有可确认的OK", report.sheet, row.row_index, evaluation_column or 1))
            unknown += open_
            if limits(requirement) is not None and not values and not over and not open_:
                unknown.append(Place.of(f"{where}要求“{requirement}”没有供应商实测值", report.sheet, row.row_index, report.band[0]))
    reminder = ("；" + "；".join(reminders)) if reminders else ""
    if violations:
        pending = "；" + "；".join(evaluation_gaps) + "，需人工复核" if evaluation_gaps else ""
        return diagnosed(
            ng("；".join(map(inspection.tables.named, violations[:10])) + ("等" if len(violations) > 10 else "") + pending + reminder + "。", None),
            *points,
            *located_gaps(inspection, unknown),
            complete=not evaluation_gaps,
        )
    unresolved = [*evaluation_gaps, *unknown]
    if unresolved:
        return diagnosed(
            unable("检查程序未能确认：" + "；".join(map(inspection.tables.named, unresolved[:8])) + ("等" if len(unresolved) > 8 else "") + reminder + "，需人工复核。", None),
            *located_gaps(inspection, unknown),
            complete=not evaluation_gaps,
        )
    return ok(f"四份报告共{checked}项要求的实测值均在要求范围内且结果为OK{reminder}。", None)


@clause("IR:3", title="有要求的报告供应商负责人签字与印章", formats=FORMATS, read=READ)
def clause_3(inspection: InspectionReports) -> Verdict:
    inspection.readable(pictures=True)
    reports, missing = inspection.by_titles(tuple(REPORTS))
    applicable = [report for report in reports if inspection.requirement_rows(report) or report.title in EXEMPT_REPORTS and inspection.header_mark(report, EXEMPT_MARKS) is not None]
    if not applicable and not missing:
        return na("四份报告均在，要求列都没有内容，本条没有须签字的报告（要求列本身按IR:2判）。", None)
    unsigned = ["文件缺少" + "、".join(missing)] if missing else []
    unknown, signed, seals, open_seal = [], [], [], False
    foreign: list[str] = []

    inventory = inspection.report_inventory() if missing else ()
    points = [condition_failure(point_id=f"missing-report:{title}", requirement=f"文件中有{title}", observation=f"没有{title}", sources=inventory) for title in missing]
    seal_regions = []
    for report in applicable:
        area = inspection.signature_area(report)
        if area is None:
            points.append(None)  # No signed field can serve as an edit destination.
            unsigned.append(f"“{report.sheet.title}”没有供应商负责人签署区")
            continue
        first, left, last, right = area
        inspection.tables.cite(report.sheet, first, left)
        region = sites(examined_range(inspection.tables, report.sheet, *area))
        seal_regions.append(region)
        pictures = inspection.pictures(report)
        if pictures is None:
            unknown.append(f"“{report.sheet.title}”签署区的图片")
            continue
        inside = [(anchor, data) for anchor, data in pictures if first <= anchor[0] <= last and left <= anchor[1] <= right]
        if not inside:
            near = any(top <= last and bottom >= first and col <= right and end >= left for (top, col, bottom, end), _ in pictures)
            if near:
                unknown.append(f"“{report.sheet.title}”供应商签署区与邻栏图片重叠，无法确定签字归属")
            else:
                unsigned.append(f"“{report.sheet.title}”供应商负责人处没有签字")
                points.append(
                    condition_failure(
                        point_id=occurrence("supplier-signature", region), requirement="“供应商负责人”区域有供应商负责人的签字", observation="“供应商负责人”区域内没有读出签字图片", sources=region
                    )
                )
            continue
        facts = [(anchor, inspection.picture(data)) for anchor, data in inside]
        for anchor, fact in facts:
            locator = {"kind": "xlsx_range", "sheet": report.sheet.title, "start": ref(anchor[0], anchor[1]), "end": ref(anchor[2], anchor[3])}
            if fact.get("handwritten_signature") or fact.get("ink_seal"):
                inspection.tables.reads.record(locator, "签署区的签名" if fact.get("handwritten_signature") else "签署区的印章", visual=True)
        marks = [fact.get("handwritten_signature") for _anchor, fact in facts]
        sign = any_of(marks)
        if sign is True:
            signed.append(report.sheet.title)
        elif sign is None:
            unknown.append(f"“{report.sheet.title}”供应商负责人处图片是否为手写签名")
        else:
            unsigned.append(f"“{report.sheet.title}”供应商负责人处没有手写签字")
            points.append(
                condition_failure(
                    point_id=occurrence("supplier-signature", region), requirement="“供应商负责人”区域有供应商负责人的签字", observation="“供应商负责人”区域的图片都不是手写签名", sources=region
                )
            )
        supplier = inspection.supplier(report)
        stamps = []
        for anchor, fact in facts:
            stamp = fact.get("ink_seal")
            if stamp is True:
                issuer, kind = fact.get("issuer"), fact.get("seal_type")
                if not issuer or not supplier or anchor[3] > right or anchor[2] > last + 1:
                    stamp = None  # illegible issuer or ambiguous overlap with another area
                elif issuer.strip() != supplier:
                    stamp = False
                    foreign.append(f"“{issuer.strip()}”")
                elif kind not in {"company", "inspection"}:
                    stamp = None  # the supplier's 质量检验专用章 counts (IR:3); another special seal is not established
                inspection.tables.reads.record(
                    {"kind": "xlsx_range", "sheet": report.sheet.title, "start": ref(anchor[0], anchor[1]), "end": ref(anchor[2], anchor[3])},
                    f"章面归属：{issuer or '不清'}；章类：{kind or '不清'}",
                    visual=True,
                )
            stamps.append(stamp)
        seal = any_of(stamps)
        if seal is True:
            seals.append(report.sheet.title)
        elif seal is None:
            open_seal = True
    if unsigned:
        return diagnosed(ng("；".join(unsigned) + "。", None), *points, complete=not unknown and (bool(seals) or not applicable))
    if unknown:
        return unable("检查程序未能核实" + "、".join(unknown) + "，需人工复核。", None)
    if not seals:
        if open_seal:
            return unable("供应商负责人均已签字；签署区图片是否为供应商印章未能核实，需人工复核。", None)
        evidence = tuple(source for region in seal_regions for source in region) if all(seal_regions) else ()
        point = condition_failure(
            point_id="supplier-seal",
            requirement="须签字报告的签署区合计至少有一处供应商有效印章（供应商的“质量检验专用章”、电子章图片都算有效印章）",
            observation=("签署区印章的章面单位为" + "、".join(dict.fromkeys(foreign)) if foreign else "签署区读出的图片都不是公司印章"),
            sources=evidence,
        )
        return diagnosed(ng("要求的供应商负责人均已签字（" + "、".join(signed) + "），但签署区没有任何有效印章，签署不完整。", None), point, complete=True)
    return ok("有要求的报告（" + "、".join(signed) + "）供应商负责人均已签字，签署区有供应商印章（" + "、".join(seals) + "）。", None)


@clause("IR:4", title="同物料号与名称的气泡图及双向对齐", formats=FORMATS, read=READ)
def clause_4(inspection: InspectionReports) -> Verdict:
    identities: dict[str, dict[str, EvidenceSource]] = {}
    part, name = inspection.identity(identities)
    if "、" in part:
        return unable(f"报告上写了多个零件号（{part}），尚不能确定按哪一个核对气泡图，需人工复核。", None)
    embedded = inspection.matching_sheets(BUBBLE)
    found = named_files(inspection.batch, inspection.doc.file_version_id, BUBBLE)
    if not found and not embedded:
        if has_unavailable_counterpart(inspection.batch, BUBBLE, customer="UAES"):
            return unable("已提交的相关资料无法读取，尚不能确认是否含本件气泡图。", None)
        return ng(
            f"同批次没有物料编号“{part}”、物料名称“{name}”的气泡图，ISIR内也没有气泡图页，缺少气泡图。",
            None,
            diagnostic_points=(missing_document("气泡图", part_number=None if part == "未写" else part),),
        )
    drawings = [(inspection.doc.path, title, inspection.doc.file_version_id, None) for title in embedded]
    drawings.extend((Path(item.file_url), None, version_of(item), (item.file_metadata or {}).get("source_sha256")) for item in found)
    if len(drawings) == 1 and part not in {"", "未写"} and name not in {"", "未写"}:
        path, sheet, version, digest = drawings[0]
        drawing = numbered_drawing(path, sheet, version, inspection.tables.reads.record, expected_digest=digest)
        if drawing:
            # The drawing's part number is compared as written, only layout spaces removed.
            if (drawing.part, drawing.name) != ("".join(part.split()), name):
                if has_unavailable_counterpart(inspection.batch, BUBBLE, customer="UAES"):
                    return unable("已读图纸不是本件；另有未读资料，尚不能确认本件气泡图是否已提供。", None)
                points: list[DiagnosticPoint | None] = []
                for role, field, expected, actual in (("part", "零件号", "".join(part.split()), drawing.part), ("name", "零件名称", name, drawing.name)):
                    if expected != actual:
                        # Distinct report values are not a single expected title-block value.
                        own = identities.get(role, {})
                        pair = (next(iter(own.values())), *drawing.subjects) if len(own) == 1 and drawing.subjects else ()
                        points.append(
                            MismatchPoint(point_id=role, field=field, expected_role="检验报告", actual_role="气泡图标题栏", expected=expected, actual=actual, sources=pair)
                            if len(pair) >= 2 and pair[0].locator != pair[1].locator
                            else None
                        )
                return diagnosed(ng(f"气泡图标题栏写“{drawing.part}／{drawing.name}”，与本报告“{part}／{name}”不一致。", None), *points, complete=True)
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
                    points = []
                    for key in sorted(absent):
                        area = (index_sites[key], *drawing.pages) if drawing.pages else ()
                        points.append(
                            condition_failure(
                                point_id=f"missing-drawing-index:{key}",
                                requirement=f"气泡图上有与报告{key}号尺寸对应的{key}号气泡",
                                observation=f"报告有{key}号尺寸，气泡图上没有{key}号气泡",
                                sources=area,
                            )
                        )
                    for key in sorted(extra):
                        area = (drawing.entry_sites[key], *index_sites.values()) if key in drawing.entry_sites else ()
                        points.append(
                            condition_failure(
                                point_id=f"missing-report-index:{key}",
                                requirement=f"报告中有与{key}号气泡对应的{key}号尺寸项",
                                observation=f"气泡图有{key}号气泡，报告中没有{key}号尺寸项",
                                sources=area,
                            )
                        )
                    return diagnosed(
                        ng(f"气泡图与 ISIR 未闭环（共{len(absent) + len(extra)}个缺号）：图上缺{'、'.join(sorted(absent)) or '无'}；报告缺{'、'.join(sorted(extra)) or '无'}。", None),
                        *points,
                        complete=True,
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
                    points = []
                    for key in mismatches:
                        inscription = drawing.entries[key]
                        pair = sites(drawing.entry_sites.get(key), requirement_sites[key])
                        points.append(
                            MismatchPoint(
                                point_id=f"specification:{key}", field=f"{key}号尺寸要求", expected_role="气泡图", actual_role="检验报告", expected=inscription, actual=items[key], sources=pair
                            )
                            if inscription and len(pair) == 2
                            else None
                        )
                    return diagnosed(
                        ng("同号尺寸的名义值或单边公差不同：" + "；".join(f"{k}：报告“{items[k]}”，图纸“{drawing.entries[k]}”" for k in mismatches) + "。", None),
                        *points,
                        complete=all(value is not None for value in compared.values()),
                    )
                if all(value is True for value in compared.values()):
                    return ok(f"图纸标题栏“{part}／{name}”一致；双向核对{len(items)}个气泡号，逐号完整标注一致（原文一致或将直径前缀、对称／非对称公差写法还原为同一名义值与单边偏差）。", None)
    places = [f"ISIR内工作表“{title}”" for title in embedded] + [f"同批次《{original_name(item)}》" for item in found]
    return unable(
        f"有可能的气泡图（{'、'.join(places)}），检查程序尚不能读取气泡图的件号与气泡编号，未能核对物料编号“{part}”、物料名称“{name}”及与ISIR尺寸项的双向对齐和逐项尺寸公差，需人工复核。", None
    )
