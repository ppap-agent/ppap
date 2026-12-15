"""Special characteristic list: restrict the row set, require fields, and join like-for-like source records."""

import re
import unicodedata
from collections.abc import Iterator
from itertools import groupby
from typing import Any

from documents.files.text_rows import scanned_pages
from documents.table.address import col_number, ref

from audit.checker_lib.uaes.control_plan import _independent_name, _spec_key
from audit.checker_lib.uaes.diagnostic_sites import cell_site, examined_range, occurrence, sites, textbox_sites
from audit.checker_lib.uaes.identity import labelled_number, parts_in
from audit.checker_lib.uaes.resources.special_list import PART_NAME, PART_NUMBER
from audit.checker_lib.uaes.special_characteristics import (
    NAMES,
    PGQP1_LAYOUTS,
    FeatureList,
    described,
    embedded_graphics,
    filled,
    header_fields,
    labelled_cells,
    mark_tokens,
    normalized,
    pair_keys,
    part_column,
    position_key,
    process_reference,
    row_observations,
    self_declared_class,
    signing_fields,
)
from audit.checker_lib.uaes.tables import required_section, sheet_extent
from audit.clauses import ClauseReadError
from audit.contracts import EvidenceSource
from audit.engine.rule_engine import Decision, ReadAbort, Sheet, Table
from audit.evidence import resolve
from audit.models import ExcelRange
from audit.proofs import (
    BlockedGap,
    ClauseProof,
    ConflictDefect,
    FactQuestion,
    FeatureMatching,
    FeatureRecords,
    Met,
    NonEmptyExpect,
    NotApplicable,
    PointOutcome,
    ReadScope,
    RelationCheckpoint,
    RelationCriterion,
    ScopeDefect,
    SignedHeader,
    SupplyDefect,
    TargetDefect,
    Undetermined,
    UnreadGap,
    Violated,
)
from audit.tools.audit_ir import Read
from audit.tools.batch import candidate_files, original_name, version_of
from audit.tools.compare import compact
from audit.tools.part_consensus import has_batch_part_consensus
from audit.tools.read import evidence_source, worksheets
from audit.tools.records import matching_indices, missing_fields
from audit.tools.visual import is_present, read_visual_fields

# Supplier signatures and stamp: the target state, and what an original lacking it shows.
UNSIGNED = {"prepared": "编制栏没有手写签字", "checked": "审核栏没有手写签字", "approved": "批准栏没有手写签字", "stamp": "签署区没有印章"}
# SCL:2's four column kinds, with the header names the clause accepts for each.
# The four fields every row fills (SCL:2), by the columns that hold each.
COLUMN_FORMS = {"编号/序号": "“编号/序号”", "特性名称": "“产品特性/过程特性/特殊特性名称”", "特性及公差": "“特性及公差/特性值”", "特性类型/类别": "“特性类型/特性类别”"}


_MATERIAL = "特殊特性清单中“物料名称”和“物料编号”两个字段都必须有非空内容"
_HEADER = "表头须有零件号、零件名称、版次或日期、编制人四类字段"
_SIGNATURE = "供应商侧的编制、审核、批准栏须有手写签字并加盖印章（受控章或公章均可）"
_JOINT_SIGNATURE = "联合签署版（客户与供应商共同签署）按模板要求逐栏签署"
_COLUMNS = "特殊特性清单必须包含“编号/序号”“产品特性/过程特性/特殊特性名称”“特性及公差/特性值”“特性类型/特性类别”四类列"
_RECORD = "每一条“编号/序号”有值的记录中，同行其余三类列的内容也必须非空"
_REQUIRED = "缺少任何必需列或任何应填内容即不通过"
_CLASS = "属管控项（特殊特性清单或控制计划中的特殊特性）的行，三类列仍不得为空"
_PART_MATCH = "跨文件一致性先做同号校验（零件号、物料编号归一后相等），再取值比对"
_OWN_PART = "特殊特性清单为多件号混装、所交资料又不能确定本件号的，判比对源错配"
_COVERAGE = "特殊特性清单须完整覆盖图纸与 PGQP1 中的全部特殊特性，且同一特性在三处的名称、规格公差、分类符号一致"
_MARK = "配对成功而类别符号不同判不通过"


def original_receipts(form: FeatureList) -> tuple[EvidenceSource, ...]:
    return tuple(source for source in form.tables.reads.sources if source.file_version_id == form.doc.file_version_id) or (evidence_source(form.doc.file_version_id, {"kind": "file_version"}, ""),)


def located_cells(form: FeatureList, places) -> tuple[EvidenceSource, ...]:
    return tuple(dict.fromkeys(source for at in places if (source := cell_site(form.tables, *at)) is not None))


def verifiable_range(form: FeatureList, receipt: EvidenceSource) -> tuple[EvidenceSource, ...]:
    """Keep an inspected native range, splitting it around cells the original reader cannot verify."""
    locator = receipt.locator
    if not isinstance(locator, ExcelRange):
        return (receipt,)
    original, _ = form.tables.originals[receipt.file_version_id]
    snapshot = original.snapshot
    table = next(table for table in snapshot["tables"] if table["id"] == locator.sheet)
    start = re.fullmatch(r"([A-Z]+)([0-9]+)", locator.start)
    end = re.fullmatch(r"([A-Z]+)([0-9]+)", locator.end)
    assert start and end  # ExcelRange validates both addresses.
    top, left = int(start[2]), col_number(start[1])
    bottom, right = min(int(end[2]), table["rows"]), min(col_number(end[1]), table["cols"])

    def ranges(top: int, left: int, bottom: int, right: int) -> tuple[EvidenceSource, ...]:
        if top > bottom or left > right:
            return ()
        region = ExcelRange(kind="xlsx_range", sheet=locator.sheet, start=ref(top, left), end=ref(bottom, right))
        height, width = bottom - top + 1, right - left + 1
        try:
            known = resolve(snapshot, region).known
        except ValueError:
            known = False
        if known:
            return (receipt if region == locator else receipt.model_copy(update={"locator": region}),)
        if height >= width and top < bottom:
            middle = (top + bottom) // 2
            return (*ranges(top, left, middle, right), *ranges(middle + 1, left, bottom, right))
        if left < right:
            middle = (left + right) // 2
            return (*ranges(top, left, bottom, middle), *ranges(top, middle + 1, bottom, right))
        return ()

    verified = ranges(top, left, bottom, right)
    if verified != (receipt,):
        if receipt in form.tables.reads.sources:
            form.tables.reads.sources.remove(receipt)
        form.tables.reads.include(verified)
    return verified


def area_receipts(form: FeatureList, sheet: Sheet, top: int, bottom: int, width: int) -> tuple[EvidenceSource, ...]:
    region = examined_range(form.tables, sheet, top, 1, bottom, width)
    if region is not None:
        return verifiable_range(form, region)
    return located_cells(form, ((sheet, row, col) for row in dict.fromkeys((top, bottom)) for col in range(1, width + 1)))


def scope_defect(
    point_id: str,
    requirement: str,
    observation: str,
    rule_quote: str,
    receipts: tuple[EvidenceSource, ...],
    *,
    batch: bool = False,
    total: int = 1,
) -> Violated:
    return Violated(
        defect=ScopeDefect(
            point_id=point_id,
            requirement=requirement,
            observation=observation,
            rule_quote=rule_quote,
            sources=receipts,
            scope=ReadScope(total=total, checked=total, searched_sources=receipts),
            merge_scope="batch" if batch else "clause",
        )
    )


def unread(form: FeatureList, point_id: str, label: str, reason: str, receipts: tuple[EvidenceSource, ...] = ()) -> Undetermined:
    return Undetermined(gap=UnreadGap(point_id=point_id, scope_label=label, reason=reason, sources=receipts or tuple(form.tables.reads.sources)))


def proof(
    form: FeatureList,
    outcomes: list[PointOutcome],
    *,
    passed: str = "",
    notes: tuple[str, ...] = (),
    questions: tuple[FactQuestion, ...] = (),
    relation_checks: tuple[RelationCheckpoint, ...] = (),
) -> ClauseProof:
    receipts = tuple(form.tables.reads.sources)
    if not outcomes:
        outcomes = [Met(witnesses=receipts, summary=passed)] if receipts else [unread(form, "list-evidence", "特殊特性清单", "未取得可追溯的原件事实")]
    return ClauseProof.from_points(outcomes, receipts, notes=notes, questions=questions, relation_checks=relation_checks)


def conflict_or_scope(
    point_id: str,
    field: str,
    requirement: str,
    observation: str,
    quote: str,
    left_role: str,
    right_role: str,
    left_value: str,
    right_value: str,
    left: tuple[EvidenceSource, ...],
    right: tuple[EvidenceSource, ...],
    fallback: tuple[EvidenceSource, ...],
    *,
    extra: tuple[EvidenceSource, ...] = (),
    criterion: RelationCriterion | None = None,
    target_version: str | None = None,
    relations: list[RelationCheckpoint] | None = None,
) -> Violated:
    def operand(value: str, receipts: tuple[EvidenceSource, ...]) -> EvidenceSource | None:
        return next((receipt for receipt in receipts if "".join(value.split()) in "".join(receipt.excerpt.split())), None)

    first, second = operand(left_value, left), operand(right_value, right)
    sources = tuple(dict.fromkeys((*left, *right, *extra)))
    if first and second and left_value.strip() and right_value.strip() and (first.file_version_id, first.locator) != (second.file_version_id, second.locator) and left_value != right_value:
        extra_sources = tuple(source for source in sources if source not in (first, second))
        if criterion is None:
            return Violated(
                defect=ConflictDefect(
                    point_id=point_id,
                    field=field,
                    left_role=left_role,
                    right_role=right_role,
                    left_value=left_value,
                    right_value=right_value,
                    left_source=first,
                    right_source=second,
                    extra_sources=extra_sources,
                )
            )
        if second.file_version_id == target_version and criterion.comparison.matches(left_value, right_value) is False:
            check = criterion.checkpoint(point_id, field, left=Read(left_value, first), right=Read(right_value, second))
            if relations is not None:
                relations.append(check)
            return Violated(defect=check.violation(extra_sources=extra_sources))
    return scope_defect(point_id, requirement, observation, quote, sources or fallback)


def feature_receipt(form, peer):
    if peer is not None and peer.source is not None:
        form.tables.reads.include((peer.source,))
        return peer.source
    return cell_site(form.tables, *peer.cell) if peer is not None and peer.cell else None


def searched_columns(form: FeatureList, rows, fields: tuple[str, ...]) -> tuple[EvidenceSource, ...]:
    """Locate the selected columns in contiguous runs of this part's rows."""
    positions: dict[tuple[str, int], set[int]] = {}
    for title, row, columns in rows:
        for field in fields:
            if field in columns:
                positions.setdefault((title, columns[field].header_col), set()).add(row.row_index)
    ranges: list[EvidenceSource] = []
    for sheet in Table(form.tables.scope).find_sheets("特殊特性清单"):
        for (title, col), selected in positions.items():
            if sheet.title == title:
                for _, run in groupby(enumerate(sorted(selected)), lambda item: item[1] - item[0]):
                    span = [n for _, n in run]
                    native = examined_range(form.tables, sheet, span[0], col, span[-1], col)
                    ranges.extend(verifiable_range(form, native) if native else located_cells(form, ((sheet, row, col) for row in span)))
    return tuple(dict.fromkeys(ranges))


def required_fields_and_marks(form: FeatureList, selection: SignedHeader) -> ClauseProof:
    outcomes: list[PointOutcome]
    if form.tables.scope.workbook is None:
        scope = "未定位清单表格"
        outcomes = [unread(form, "list-table", "物料与表头字段", "PDF原件未能读出表格，物料与表头字段尚未核实")]
    else:
        outcomes, scope = _list_fields(form, selection)
    signatures = list(_signature_outcomes(form, selection))
    notes = (scope, "签署不闭环") if any(isinstance(item, Violated) for item in signatures) else (scope,)
    return proof(form, [*outcomes, *signatures], passed=f"{scope}；物料字段和表头字段齐全；签署：已从原件核实编制、审核、批准签字与印章。", notes=notes)


def _list_fields(form: FeatureList, selection: SignedHeader) -> tuple[list[PointOutcome], str]:
    ctx = form.tables.scope
    try:
        _, rows, scope = form.scoped(ctx)
        open_scope = ""
    except ReadAbort as stop:
        if stop.decision != Decision.UNABLE:
            raise
        rows, scope, open_scope = [], "本件号未能确定", stop.message
    located_cells(form, form.identity_places)
    outcomes: list[PointOutcome] = []
    per_row = [(title, row, cols["零件"]) for title, row, cols in rows if "零件" in cols]
    if open_scope:
        outcomes.append(unread(form, "part-scope-selection", "本件号行范围", open_scope))
    elif per_row:
        named: set[str] = set()
        for title, row, field in per_row:
            if part_column(row.ws.cell(row.section.header_row, field.header_col).value):
                # A dedicated number column establishes the part. The header must identify its material name.
                if title in named:
                    continue
                named.add(title)
                sheet = next(sheet for sheet in worksheets(ctx) if sheet.title == title)
                end = row.section.header_row - 1
                names = [(value, at) for value, at in labelled_cells(sheet, PART_NAME, last_row=end) if compact(value)]
                if names:
                    located_cells(form, ((sheet, at.row_index, at.col_index) for _, at in names))
                    continue
                if end >= 1:
                    msg = f"“{title}”表头未见物料名称"
                    region = examined_range(form.tables, sheet, 1, 1, end, sheet_extent(sheet)[1])
                    receipts = (verifiable_range(form, region) if region else sites(cell_site(form.tables, sheet, 1, 1))) or sites(
                        cell_site(form.tables, row.ws, row.section.header_row, field.header_col)
                    )
                else:
                    msg = f"“{title}”未读到物料名称（表头以上无行，表体物料名称列未核对）"
                    receipts = sites(cell_site(form.tables, row.ws, row.section.header_row, field.header_col))
                if receipts:
                    outcomes.append(scope_defect(f"material:{title}:{row.row_index}", "写明物料名称", msg, _MATERIAL, receipts))
                else:
                    outcomes.append(unread(form, f"material:{title}:{row.row_index}", "物料名称", msg))
                continue
            text = unicodedata.normalize("NFKC", str(row.value("零件") or ""))
            identifiers = parts_in(text)
            name = text
            for identifier in identifiers:
                name = name.replace(identifier, "")
            written = form.tables.cite(row.ws, row.row_index, field.header_col)
            if not identifiers or not re.search(r"[一-鿿A-Za-z]{2,}", name):
                missing = "编号" if not identifiers else "名称"
                outcomes.append(
                    scope_defect(
                        f"material:{title}:{row.row_index}",
                        "每行的产品名称/零件号同时写明物料名称和物料编号",
                        f"产品名称/零件号写的是“{text.strip()}”，没有写物料{missing}",
                        _MATERIAL,
                        (written,),
                    )
                )
    else:
        sheets = worksheets(ctx)
        missing_fields_in_header = []
        for label, aliases in (("物料名称", PART_NAME), ("物料编号", PART_NUMBER)):
            matches = [(sheet, at) for sheet in sheets for value, at in labelled_cells(sheet, aliases) if compact(value)]
            if matches:
                located_cells(form, ((sheet, at.row_index, at.col_index) for sheet, at in matches))
            else:
                missing_fields_in_header.append(label)
        if missing_fields_in_header:
            missing = "、".join(missing_fields_in_header)
            receipts = tuple(source for sheet in sheets for source in area_receipts(form, sheet, 1, *sheet_extent(sheet)))
            outcomes.append(scope_defect("labelled-material", "写明物料名称和物料编号，两栏都填内容", f"各工作表都没有{missing}", _MATERIAL, receipts or original_receipts(form), total=len(sheets)))
    sheets = Table(ctx).find_sheets("特殊特性清单")
    if sheets:
        sheet = sheets[0]
        try:
            top = required_section(sheet, "特殊特性区").resolved.header_row
        except ReadAbort as stop:
            if stop.decision != Decision.UNABLE:
                raise
            outcomes.append(unread(form, "list-header", "清单表头", stop.message))
            return outcomes, scope
        _rows, columns = sheet_extent(sheet)
        named = {field for cell in sheet.scan_non_empty(row_min=1, row_max=top, col_min=1, col_max=columns) for field in header_fields(cell.value())}
        header_receipts = area_receipts(form, sheet, 1, top, columns)
        if absent := [field for field in selection.fields if field not in named]:
            boxes = [(source, header_fields(source.excerpt)) for source in textbox_sites(form.doc, sheet.title, first=1, last=top)]
            for field in absent:
                candidates = tuple(source for source, labels in boxes if field in labels)
                if candidates:
                    form.tables.reads.include(candidates)
                    outcomes.append(unread(form, f"header:{field}", field, f"表头文本框中有{field}，未核实它属于本清单还是表单模板", candidates))
                else:
                    outcomes.append(scope_defect(f"header:{field}", f"表头写明{field}", f"表头没有{field}", _HEADER, header_receipts or original_receipts(form), total=top))
    elif reason := form.unreadable():
        outcomes.append(unread(form, "list-header", "清单表头", f"{reason}，表头字段未核对"))
    elif header_sources := _list_header_sources(form):
        outcomes.append(Undetermined(gap=BlockedGap(point_id="list-header", dependency_clause_id="SCL:2", dependency_point_id="list-columns", sources=header_sources)))
    else:
        outcomes.append(unread(form, "list-header", "清单表头", "未定位清单表头，表头字段未核对"))

    return outcomes, scope


def _signature_outcomes(form: FeatureList, selection: SignedHeader) -> Iterator[PointOutcome]:
    fields = signing_fields(form.doc, form.tables.scope)
    slots = [(key, key, requirement, fields.supplier.get(key)) for key, requirement in selection.signatures.items()]
    slots.extend(("customer", f"customer:{i}", selection.customer_signature, area) for i, area in enumerate(fields.customer, 1))
    if embedded_graphics(form.doc.path) is False:
        inventory = evidence_source(form.doc.file_version_id, {"kind": "file_version"}, "已核对原件目录：未含绘图、媒体或嵌入对象")
        form.tables.reads.include((inventory,))
        for key, point, requirement, _ in slots:
            yield scope_defect(point, requirement, "文件里没有任何签字、签名或印章的图片", _JOINT_SIGNATURE if key == "customer" else _SIGNATURE, (inventory,))
        return
    seals: list[bool | None] = []
    searched: list[EvidenceSource] = []
    for key, point, requirement, region in slots:
        if key == "stamp" and key not in fields.supplier:
            continue
        customer = key == "customer"
        if region is None:
            if not customer:
                seals.append(None)
            if key != "stamp":
                yield unread(form, point, requirement, "未能单独定位签署栏")
            continue
        questions = {} if customer else {"stamp": "仅核对此栏内的受控章或公章，预印文字、标识和手签不算印章。"}
        if key != "stamp":
            questions[key] = requirement
        observed, error = read_visual_fields(form.batch.by_audit_id[form.doc.file_version_id], questions, native=False, region=region)
        form.tables.reads.include(observed.sources)
        if error and error.status == "ERR":
            raise ClauseReadError(error.message, form.tables.reads.evidence, priority="P1")
        if not customer:
            seals.append(is_present(observed.state("stamp"), unreadable=None))
            searched.extend(observed.witnesses("stamp", False))
        if key == "stamp":
            continue
        present = is_present(observed.state(key), unreadable=None)
        if present is False:
            yield scope_defect(point, requirement, "客户栏没有手写签字" if customer else UNSIGNED[key], _JOINT_SIGNATURE if customer else _SIGNATURE, observed.witnesses(key, False))
        elif present is None:
            yield unread(form, point, requirement, error.message if error else "尚未从原件核实", observed.sources)
    # One seal suffices. Absence requires a complete reading of each field, including a separate shared box.
    if True not in seals:
        if None in seals:
            yield unread(form, "stamp", selection.signatures["stamp"], "签署区印章尚未全部核实")
        else:
            yield scope_defect("stamp", selection.signatures["stamp"], UNSIGNED["stamp"], _SIGNATURE, tuple(searched), total=len(seals))


def _list_header_sources(form: FeatureList) -> tuple[EvidenceSource, ...]:
    return tuple(source for sheet in worksheets(form.tables.scope) for source in area_receipts(form, sheet, 1, *sheet_extent(sheet))) or original_receipts(form)


def required_record_fields(form: FeatureList, selection: FeatureRecords) -> ClauseProof:
    ctx = form.tables.scope
    sheets = Table(ctx).find_sheets("特殊特性清单")
    if not sheets:
        if reason := form.unreadable():
            return proof(form, [unread(form, "list-columns", "清单四类列", f"{reason}，尚不能确认特殊特性清单的四类列，需人工复核")])
        msg = "未定位到含四类列中至少两类的清单表头，缺列不通过。"
        return proof(
            form,
            [
                scope_defect("list-columns", "特殊特性清单包含四类必填列", msg, _COLUMNS, _list_header_sources(form)),
                unread(form, "records-unchecked", "清单行", "清单表头缺失，未核对行内必填内容"),
            ],
        )
    # A list mixing part numbers no submitted original settles: the SQE picks the rows of the part submitted.
    if form.own_part(ctx)[0] is None and not form.unreadable() and (questions := form.part_rows_question(ctx, selection.fields)):
        for receipt in tuple(form.tables.reads.sources):
            if receipt.file_version_id == form.doc.file_version_id and any(receipt.locator == question.locator for question in questions):
                verifiable_range(form, receipt)
        return proof(form, [unread(form, "part-scope-selection", "本件号行范围", form.own_part(ctx)[1])], questions=questions)
    try:
        part, rows, scope = form.scoped(ctx)
    except ReadAbort as stop:
        if stop.decision != Decision.UNABLE:
            raise
        return proof(form, [unread(form, "part-scope-selection", "本件号行范围", stop.message)])
    located_cells(form, form.identity_places)
    outcomes: list[PointOutcome] = []
    names = {"编号": "编号/序号", "特性类型": "特性类型/类别"}
    fields = {names.get(label, label): aliases for label, aliases in selection.fields}
    scoped_sheets = {title for title, _, _ in rows}
    for sheet in sheets:
        if rows and sheet.title not in scoped_sheets:
            continue
        section = required_section(sheet, "特殊特性区")
        columns = section.columns(optional=tuple(name for aliases in fields.values() for name in aliases))
        if missing := missing_fields(columns, fields):
            header = section.resolved.header_row
            region = area_receipts(form, sheet, header, header, sheet_extent(sheet)[1]) or original_receipts(form)
            outcomes.extend(scope_defect(f"column:{field}", f"清单设{COLUMN_FORMS[field]}列", f"没有{field}列", _COLUMNS, region) for field in missing)
    if not rows:
        receipts = tuple(source for sheet in sheets for source in area_receipts(form, sheet, 1, *sheet_extent(sheet)))
        outcomes.append(scope_defect("part-records", "清单填写本件号的特性记录", "已读清单行中未见本件号的特性行，应填内容缺失", _REQUIRED, receipts or original_receipts(form)))
        return proof(form, outcomes, notes=(scope,))
    problems, ordinary, exempt = [], [], []
    for title, row, columns in rows:
        name = next((str(row.value(column)).strip() for column in NAMES if filled(row, column, columns)), "")
        value = str(row.value("特性值")).strip() if filled(row, "特性值", columns) else ""
        mark = str(row.value("特性类别") or "").strip() if "特性类别" in columns else ""
        where = f"“{title}”第{row.row_index}行" + (f"（{name or value}）" if name or value else "")
        # A missing column is one schema defect. Existing columns retain their own row requirements.
        blank = [label for label, aliases in fields.items() if "特性类别" not in aliases and any(alias in columns for alias in aliases) and not any(filled(row, alias, columns) for alias in aliases)]
        own = ""
        if "特性类别" in columns and normalized(mark) in selection.ordinary:
            if own := self_declared_class(name):
                blank.append("特性类型/类别")
            elif name and value:
                exempt.append((row, columns, name, value))
            else:
                anchor = sites(cell_site(form.tables, row.ws, row.row_index, columns["特性类别"].header_col))
                outcomes.append(unread(form, f"class:{title}:{row.row_index}", where + "特性分类", "名称或特性值不全，不能与控制计划配对核实普通行豁免", anchor))
        if blank:
            confirmed = []
            for label in blank:
                candidates = fields[label]
                coords = [columns[key].header_col for key in candidates if key in columns]
                receipts = located_cells(form, ((row.ws, row.row_index, col) for col in coords))
                point_id = f"record:{title}:{row.row_index}:{candidates[0]}"
                typed = label.startswith("特性类型")
                if len(receipts) != len(set(coords)):
                    outcomes.append(unread(form, point_id, where + label, "原件格未定位或存在未读图形，不能认定缺填", receipts))
                    continue
                confirmed.append(label)
                if typed:
                    names_at = located_cells(form, ((row.ws, row.row_index, columns[col].header_col) for col in NAMES if filled(row, col, columns)))
                    receipts = (*receipts, *names_at)
                quote = _CLASS if typed else _REQUIRED if label == "编号/序号" else _RECORD
                if len(receipts) == 1 and len(coords) == 1 and not receipts[0].excerpt.strip() and receipts[0].file_version_id == form.doc.file_version_id and not typed:
                    outcomes.append(Violated(defect=TargetDefect(point_id=point_id, field=label, source=receipts[0], actual="", expect=NonEmptyExpect(), rule_quote=quote)))
                else:
                    outcomes.append(
                        scope_defect(
                            point_id,
                            "属管控项的行，特性类型/特性类别列不留空、不填“/”" if typed else f"每条特性记录填写{label}",
                            f"特性名称“{name}”自标类别{own}，特性类型/类别{'填“/”' if mark else '空着'}" if typed else f"{label}空着",
                            quote,
                            receipts,
                        )
                    )
            empty = [label for label in confirmed if not (label.startswith("特性类型") and mark)]
            stated = [f"{'、'.join(empty)}为空"] if empty else []
            stated += [f"特性类型/类别填“{mark}”，未填名称自标的类别{own}" for label in confirmed if label.startswith("特性类型") and mark]
            if stated:
                problems.append(where + "，".join(stated))
    wanted = {(_independent_name(name, value), _spec_key(value)) for _row, _columns, name, value in exempt}
    marked, pending = form.plan_marks(part, wanted)
    for row, columns, name, value in exempt:
        key = (_independent_name(name, value), _spec_key(value))
        if key in marked:
            written = tuple(form.tables.cite(row.ws, row.row_index, columns[field].header_col) for field in (*NAMES, "特性值", "特性类别") if field in columns)
            problems.append(f"清单“{row.ws.title}”第{row.row_index}行“{name}”类别为空或“/”；{marked[key]}，不属于普通行豁免")
            peer = marked[key].source
            tag = re.search(r"标为“(.+)”$", str(marked[key]))
            outcomes.append(
                scope_defect(
                    f"class:{row.ws.title}:{row.row_index}",
                    "控制计划已分类的特殊特性，清单在特性类型/特性类别列填写类别",
                    f"特性类型/类别{'填“/”' if str(row.value('特性类别') or '').strip() else '空着'}，控制计划把同一特性{f'标为“{tag[1]}”' if tag else '列为特殊特性'}",
                    _CLASS,
                    ((peer,) if peer is not None else ()) + written,
                )
            )
        elif key in pending or not process_reference(name):
            reason = "控制计划的本件号、特性与分类未能完整对应" if key in pending else "未写明仅作过程参考"
            anchor = sites(cell_site(form.tables, row.ws, row.row_index, columns["特性类别"].header_col))
            outcomes.append(unread(form, f"class:{row.ws.title}:{row.row_index}", f"{row.ws.title}第{row.row_index}行“{name}”特性分类", f"{reason}，暂不能按普通行豁免", anchor))
        else:
            ordinary.append(f"第{row.row_index}行")
            located_cells(form, ((row.ws, row.row_index, columns[field].header_col) for field in (*NAMES, "特性值", "特性类别") if field in columns))
    note = f"{'、'.join(ordinary[:5])}{f'等{len(ordinary)}行' if len(ordinary) > 5 else ''}为仅作过程参考的普通行，特性类别留空或“/”，按规填写并留痕" if ordinary else ""
    if outcomes:
        return proof(form, outcomes, notes=(scope, *problems[:5], *((note,) if note else ())))
    searched_columns(form, rows, ("特性编号", *NAMES, "特性值", "特性类别"))
    for sheet in sheets:
        if sheet.title in scoped_sheets:
            header = required_section(sheet, "特殊特性区").resolved.header_row
            area_receipts(form, sheet, header, header, sheet_extent(sheet)[1])
    return proof(form, outcomes, passed=f"{scope}；四类列齐全，各行编号、特性名称、特性及公差均已填写，特性类别{'除普通行外' if ordinary else ''}均已填写{'；' + note if note else ''}。")


def reciprocal_coverage(form: FeatureList, selection: FeatureMatching) -> ClauseProof:
    ctx = form.tables.scope
    # A complete batch containing neither required source has no comparison to perform,
    # independent of which rows of a mixed list would have been in scope.
    group = form.batch
    plans, drawings = form.peers("E12"), form.drawings()

    def reference_basis(has_drawing: bool) -> tuple[str, ...]:
        if not group or group.unavailable_files:
            return ()
        if not plans and has_drawing:
            return ("同批次未提交PGQP1，仅以图纸为比对基准。",)
        if plans and not has_drawing:
            return ("同批次未提交图纸，仅以PGQP1为比对基准。",)
        return ()

    def part_scope_failure(reason: str, listed: set[str], peers: set[str], *, unread_ids: bool) -> ClauseProof:
        header_places: list[tuple] = []
        header_parts = form.header_parts(ctx, places=header_places)
        left = located_cells(form, (*form.row_id_places, *header_places))
        plan_ids = located_cells(form, form.peer_id_places)
        drawing_versions = {version_of(item) for item, _ in drawings}
        drawing_ids = tuple(source for source in form.tables.reads.sources if source.file_version_id in drawing_versions)
        stated = tuple(source for receipts in form.stated_sources.values() for source in receipts)
        requirement = "同批提交零件号与清单件号一致的 PGQP1 和图纸，并确定本件号"
        listed = listed | header_parts
        observation = f"清单件号为{'、'.join(sorted(listed)) or '未读'}，比对文件表头零件号为{'、'.join(sorted(peers)) or '未读'}"
        outcomes: list[PointOutcome] = []
        if len(listed) == len(peers) == 1 and listed.isdisjoint(peers):
            role = "PGQP1" if plan_ids else "图纸"
            outcomes.append(
                conflict_or_scope(
                    "part-scope",
                    "零件号",
                    requirement,
                    observation,
                    _PART_MATCH,
                    "清单",
                    role,
                    next(iter(listed)),
                    next(iter(peers)),
                    left,
                    plan_ids or drawing_ids,
                    original_receipts(form),
                    extra=(*stated, *(drawing_ids if plan_ids else ())),
                )
            )
        else:
            outcomes.append(
                scope_defect(
                    "part-scope",
                    requirement,
                    observation,
                    _OWN_PART if len(listed) > 1 else _PART_MATCH,
                    (*left, *plan_ids, *drawing_ids, *stated) or original_receipts(form),
                )
            )
        if unread_ids:
            outcomes.append(unread(form, "peer-identities", "其余比对文件件号", "还有比对文件的件号尚未核实"))
        outcomes.append(unread(form, "coverage-unchecked", "三方特殊特性", "本件号未确定，未做双向覆盖比较"))
        scope = f"按本件号{next(iter(peers))}过滤，参与判定0行" if len(peers) == 1 and listed.isdisjoint(peers) and not unread_ids else "本件号未能唯一确定，未进入逐行比对"
        return proof(form, outcomes, notes=(scope, *reference_basis(bool(drawing_ids)), reason))

    if not plans and not drawings:
        if not group or group.unavailable_files or any(not kind or normalized(kind) in {"unknown", "未知"} for kind in group.by_doc_type):
            return proof(form, [unread(form, "comparison-documents", "图纸与PGQP1", "本轮资料范围或文件类型未核全，不能确认未提交图纸与PGQP1。")])
        if candidate_files(form.batch, form.doc.file_version_id, ("图纸", "drawing", "PGQP1", "采购件质量计划"), customer="UAES").items:
            return proof(form, [unread(form, "comparison-documents", "图纸与PGQP1", "有未归类或待核实的比对来源，不能确认未提交图纸与PGQP1。")])
        # Neither source submitted, and a list mixing several part numbers whose own part the submitted originals cannot
        # settle: the clause fails, not "不适用" (revision 6 判定细则).
        if len(listed := form.identity_sets(ctx)[0] | form.header_parts(ctx)) > 1 and form.own_part(ctx)[0] is None:
            if reason := form.unreadable():
                return proof(form, [unread(form, "part-scope-selection", "本件号行范围", f"{reason}，尚不能确定混装清单的本件号，需人工复核")])
            files: dict[str, list[str]] = {}
            for name, numbers in sorted(form.stated_parts().items()):
                for number in numbers:
                    files.setdefault(number, []).append(name)
            per_number = (f"{number}见《{'》《'.join(names[:3])}》{f'等{len(names)}份' if len(names) > 3 else ''}" for number, names in sorted(files.items()))
            written = "；".join(per_number) or "同批其他文件中未读到标明的零件号"
            reason = (
                f"零件号不一致：同批次未提交图纸与PGQP1，特殊特性清单为多件号混装（各行件号{'、'.join(sorted(listed))}）；同批各文件所写零件号：{written}。"
                "所交资料不能确定本件号，本条不通过。请确定本次送审的零件号并使各文件一致，提交该零件号的图纸和PGQP1。"
            )
            # What the other files write, read also under a label (a control plan's header form, a plan table's column),
            # each number with the files writing it: the supplier makes them one. The list may mix part numbers; that
            # is said as the background, not as the fault.
            writing = form.stated_parts(below=True)
            stated_numbers: set[str] = set().union(*writing.values()) if writing else set()
            # Files writing the same numbers together: 「《a》《b》写X，《c》写Y、Z」.
            by_numbers: dict[tuple[str, ...], list[str]] = {}
            for name, numbers in sorted(writing.items()):
                by_numbers.setdefault(tuple(sorted(numbers)), []).append(name)
            others = "，".join(
                f"{''.join(f'《{name}》' for name in names[:6])}{f'等{len(names)}份' if len(names) > 6 else ''}写{'、'.join(map(form.written, numbers))}"
                for numbers, names in sorted(by_numbers.items())
            )
            # When the files write several numbers, that is the one thing to fix, said alike by every list of the
            # batch: which numbers this list's own rows write is background (a list may mix them), not a place to
            # change, so neither said nor cited, and the lists' items are one (``opinion_sheet``). A file writing one
            # number this list has no row of is this list's own fact, at its rows.
            several = len(stated_numbers) > 1
            stated_receipts = tuple(dict.fromkeys(source for number in sorted(stated_numbers) for source in form.stated_sources.get(number, ())))
            header_places: list[tuple] = []
            form.header_parts(ctx, places=header_places)
            row_ids = () if several and stated_receipts else located_cells(form, (*form.row_id_places, *header_places))
            observation = (
                f"同批各文件写的零件号不一致：{others}"
                if several
                else f"{others}，特殊特性清单各行写的是{'、'.join(sorted(listed))}，没有这个零件号的行"
                if stated_numbers and not stated_numbers & listed
                else others or "同批其他文件没有写零件号"
            )
            point = scope_defect(
                "own-part",
                "确定本次送审的零件号，各文件写成同一个；特殊特性清单可以保留其他零件号的行，但须有本次送审零件号的行",
                observation,
                _OWN_PART,
                (*row_ids, *stated_receipts) or original_receipts(form),
                batch=True,
            )
            documents = ("图纸", "采购件质量计划（PGQP1）")
            return proof(form, [point, *(Violated(defect=SupplyDefect(point_id=f"document:{doc}:", mode="missing", document=doc)) for doc in documents)], notes=(reason,))
        try:
            _, _, scope = form.scoped(ctx)
        except ReadAbort as stop:
            if stop.decision != Decision.UNABLE:
                raise
            scope = "未按全表统计"
        located_cells(form, form.identity_places)
        basis = f"{scope}。同批次未提交图纸与PGQP1，无跨表比对对象，本条不适用，缺件只在包级计一次。"
        return ClauseProof(outcomes=(NotApplicable(basis=basis, witnesses=tuple(form.tables.reads.sources)),))
    if form.own_part(ctx)[0] is None:
        listed, peers, labels, unread_ids = form.identity_sets(ctx)
        # A list mixing several part numbers whose own part the submitted originals cannot settle is a comparison
        # source mismatch, and the clause fails (revision 6), whatever the references state.
        if len(listed | form.header_parts(ctx)) > 1 and (plans or peers or unread_ids):
            if stated := form.batch_parts():
                labels.append(f"同批其他提交文件写明的零件号{'、'.join(sorted(stated))}")
            if unread_ids:
                labels.append("另有比对文件的件号未能读出")
            reason = (
                f"零件号不一致：特殊特性清单为多件号混装（各行件号{'、'.join(sorted(listed)) or '未读'}），"
                + ("；".join(labels) or "同批其他文件中未读到标明的本件号")
                + "。所交资料不能确定本件号，不逐格比对。请统一本批各文件写的零件号，使本件号能够确定，并提交零件号一致的PGQP1和图纸。"
            )
            return part_scope_failure(reason, listed, peers, unread_ids=unread_ids)
        # Whichever listed number is this part, a resolved reference of another number, or two resolved references
        # of different numbers, prove the mismatch; with every reference resolved, one number outside the list does too.
        if peers and (len(peers) > 1 or not peers <= listed) and (not unread_ids or len(peers) > 1 or not peers & listed):
            if stated := form.batch_parts():
                labels.append(f"同批其他提交文件写明的零件号{'、'.join(sorted(stated))}")
            reason = f"零件号不一致：特殊特性清单各行件号{'、'.join(sorted(listed)) or '未读'}，{'；'.join(labels)}。各文件所写件号不能确定同一本件号，未逐格比较。请提交零件号一致的PGQP1和图纸。"
            return part_scope_failure(reason, listed, peers, unread_ids=unread_ids)
    try:
        part, rows, scope = form.scoped(ctx)
    except ReadAbort as stop:
        if stop.decision != Decision.UNABLE:
            raise
        return proof(form, [unread(form, "part-scope-selection", "本件号行范围", stop.message)])
    own_identity = located_cells(form, form.identity_places)
    own = own_identity or tuple(form.stated_sources.get(part, ()))
    pending: list[str] = []
    notes: list[str] = []
    failures: list[str] = []
    sources: list[tuple[str, list[Any]]] = []
    outcomes: list[PointOutcome] = []
    relations: list[RelationCheckpoint] = []
    identities: list[tuple[str, str, tuple[EvidenceSource, ...]]] = []
    mismatched: list[str] = []
    same_plans, same_drawings, possible_draw = 0, 0, False
    drawn: list[Any] = []
    for plan in plans:
        if mismatched:
            break  # A source of another number already fails the clause; no further original is read.
        if scanned_pages(form.tables.readable_path(plan)):
            pending.append(f"PGQP1“{original_name(plan)}”含扫描页，未证明全表已阅")
        with form.tables.reading(plan, PGQP1_LAYOUTS, ("PGQP1",)):
            sheets = Table(ctx).find_sheets("PGQP1")
            if not sheets:
                pending.append(f"已提交PGQP1“{original_name(plan)}”，未定位PGQP1页签")
            same_plan = False  # A workbook counts once however many same-number PGQP1 tabs it has.
            for sheet in sheets:
                if mismatched:
                    break
                operands = list(labelled_cells(sheet, ("Part No/零件号",)))
                numbers = set().union(*(labelled_number(v) for v, _ in operands))
                label = f"PGQP1“{original_name(plan)}”"
                if len(numbers) != 1:
                    seen = f"读到{'、'.join(sorted(numbers))}" if numbers else "未读到零件号"
                    pending.append(f"{label}本件号未核实（{seen}）")
                elif part not in numbers:
                    other = next(iter(numbers))
                    mismatched.append(f"{label}表头件号{other}")
                    receipts = located_cells(form, ((sheet, at.row_index, at.col_index) for value, at in operands if labelled_number(value) == {other}))
                    identities.append(("PGQP1", other, receipts))
                else:
                    same_plan = True
                    located_cells(form, ((sheet, at.row_index, at.col_index) for value, at in operands if labelled_number(value) == {part}))
                    try:
                        data, gaps = form.pgqp_rows(ctx, sheet, plan)
                    except ReadAbort as stop:
                        if stop.decision == Decision.ERR:
                            raise
                        data, gaps = [], [f"{label}特性区未定位：{stop.message}"]
                    sources.append(("PGQP1", data))
                    pending.extend(gaps)
            same_plans += same_plan
        if gap := form.tables.coverage_gap(plan):
            pending.append(gap)
    for source, typed in drawings:
        if mismatched:
            break
        label = f"“{original_name(source)}”"
        try:
            kind, numbers, basis = form.drawing_identity(source, typed)
        except ReadAbort as stop:
            if stop.decision == Decision.ERR:
                raise
            kind, numbers, basis = "open", set(), stop.message
        if kind == "other":
            continue
        possible_draw = True
        if kind == "open" or len(numbers) != 1:
            pending.append(f"{label}的图纸身份或本件零件号未核实（{basis}），不作已缺件/已错配")
        elif part not in numbers:
            other = next(iter(numbers))
            mismatched.append(f"图纸{label}{basis}{other}")
            version = version_of(source)
            peer = tuple(receipt for receipt in form.tables.reads.sources if receipt.file_version_id == version)
            identities.append(("图纸", other, peer))
        else:
            same_drawings += 1
            drawn.append(source)
    if not plans and not possible_draw:
        basis = f"{scope}。同批次未提交图纸与PGQP1，本条不适用，不记作通过，缺件只在包级计一次。"
        return ClauseProof(outcomes=(NotApplicable(basis=basis, witnesses=tuple(form.tables.reads.sources)),))
    notes.extend(reference_basis(possible_draw))
    if mismatched:
        for role, value, bound in identities:
            doc_name = "采购件质量计划（PGQP1）" if role == "PGQP1" else "图纸"
            peer_sources = tuple(s for s in bound if s.file_version_id != form.doc.file_version_id)
            # A part inferred from another file cannot also count as a vote from this list.
            if (
                own_identity
                and peer_sources
                and has_batch_part_consensus(form.batch, own_version=form.doc.file_version_id, own_part=part, peer_version=peer_sources[0].file_version_id, peer_part=value, case_sensitive=True)
            ):
                candidate = SupplyDefect(
                    point_id=occurrence(f"wrong-document:{doc_name}", peer_sources[:1]),
                    merge_scope="batch",
                    mode="wrong_part",
                    document=doc_name,
                    part_number=part,
                    found_part_number=value,
                    sources=peer_sources,
                )
                if any(candidate.identifies_part(s.excerpt) for s in peer_sources):
                    outcomes.append(Violated(defect=candidate))
                    continue
            outcomes.append(
                conflict_or_scope(
                    occurrence("part", (*own[:1], *bound[:1])),
                    "零件号",
                    "清单与比对原件零件号一致",
                    f"清单本件号为{part}，{role}件号为{value}",
                    _PART_MATCH,
                    "清单本件号",
                    role,
                    part,
                    value,
                    own,
                    bound,
                    original_receipts(form),
                )
            )
        if pending:
            outcomes.append(unread(form, "peer-scope", "其他比对来源", "；".join(pending)))
        outcomes.append(unread(form, "coverage-unchecked", "三方特殊特性", "比对源件号不一致，未逐格比较"))
        return proof(
            form,
            outcomes,
            notes=(
                *notes,
                f"{scope}。零件号不一致：{'；'.join(mismatched)}，与本件号{part}不同；请提交零件号一致的PGQP1和图纸。",
            ),
        )
    list_gap = form.unreadable()
    if not list_gap and not rows:
        sheets = Table(ctx).find_sheets("特殊特性清单")
        if not sheets or not all(required_section(sheet, "特殊特性区").columns(optional=("特性名称", "过程特性名称", "特性值", "特性类别")) for sheet in sheets):
            list_gap = "未定位清单特性行范围"
    if list_gap:
        pending.append(list_gap)
    items, cells = row_observations(rows)
    active = {i for i, f in enumerate(items) if normalized(f.mark) not in selection.ordinary}
    # A process characteristic row the list marks itself, which neither the drawing nor PGQP1 has, takes no part in
    # the coverage comparison (revision 6); only a row named in the list's process column is known to be one.
    process_rows = {i for i, (_title, row, columns) in enumerate(rows) if filled(row, selection.names[1], columns) and not filled(row, selection.names[0], columns)}
    # If extraction was incomplete, no absence claim in the reverse direction. A positive independent
    # mismatch or a completely reviewed, unpairable source item is still reportable.
    covered = set()
    # Record a native table's actual scoped search domain, only when a missing peer is diagnosed.
    searched: tuple[EvidenceSource, ...] | None = None
    unread_drawings = ""

    def compared() -> Iterator[tuple[str, list[Any]]]:
        nonlocal unread_drawings
        yield from list(sources)
        # PGQP1 and the list alone prove a missing row or a different mark; after that the drawings are not transcribed.
        for source in drawn:
            if failures:
                unread_drawings = "同号图纸的特殊特性未读。"
                return
            data, gaps = form.drawing_marks(source)
            sources.append(("图纸", data))
            pending.extend(gaps)
            yield "图纸", data

    for _kind, data in compared():
        criterion = next((item for item in selection.comparisons if item.left_role == _kind), None)
        this_source = set()
        for j, feature in enumerate(data):
            matches = matching_indices(feature, items, key=pair_keys, tie_break=position_key)
            if not matches:
                message = described(feature) + "：清单未找到名称＋完整规格公差对应行"
                if not feature.name or not feature.spec:
                    message = described(feature) + "：已读标记缺独立名称或规格公差，不能配对，按缺项"
                (pending if list_gap else failures).append(message)
                if not list_gap:
                    if searched is None:
                        searched = searched_columns(form, rows, (*selection.names, "特性值"))
                    peer = feature_receipt(form, feature.mark_place)
                    keys = sites(*(feature_receipt(form, value) for value in feature.key_places))
                    shown = " ".join(str(key) for key in (feature.name, feature.spec) if key)
                    keyed = bool(feature.name and feature.spec)
                    located = (*((peer,) if peer else ()), *keys, *searched)
                    outcomes.append(
                        scope_defect(
                            occurrence(f"coverage:{feature.where}", (peer,) if peer else ()),
                            f"清单为{_kind}中标为特殊特性的{f'“{shown}”' if keyed else '这一项'}设对应行，特性名称、规格公差与{_kind}一致",
                            f"清单中没有“{shown}”这一行" if keyed else f"{_kind}这一特殊特性项（标记“{feature.mark}”）缺少名称或规格公差，清单中找不到对应行",
                            _COVERAGE,
                            located or original_receipts(form),
                            total=len(rows),
                        )
                    )
                continue
            i = matches[0]
            if len(matches) != 1 or matching_indices(items[i], data, key=pair_keys, tie_break=position_key) != [j]:
                pending.append(described(feature) + "：两键仍多解，图纸区域/工序位置未能唯一定位，不以类别选择对应行")
                continue
            this_source.add(i)
            f = items[i]
            row_sources = [form.tables.cite(*place) for place in cells[i]]
            if len(notes) < 3:
                notes.append(f"{feature.where}（{feature.position or '未列区域'}）↔清单{f.where}：{f.name} / {f.spec}")
            if {selection.levels.get(token, token) for token in mark_tokens(feature.mark)} != {selection.levels.get(token, token) for token in mark_tokens(f.mark)}:
                failures.append(f"{described(feature)} 与清单{described(f)}按完整公差＋特性名配对，类别符号不同")
                original = feature_receipt(form, feature.mark_place)
                keys = sites(*(feature_receipt(form, value) for value in feature.key_places))
                _title, row, cols = rows[i]
                actual = sites(cell_site(form.tables, row.ws, row.row_index, cols["特性类别"].header_col)) if "特性类别" in cols else ()
                left = sites(original)
                outcomes.append(
                    conflict_or_scope(
                        occurrence(f"mark:{feature.where}", (*left, *actual)),
                        "特性类别",
                        "同一特性的分类符号一致",
                        f"{_kind}类别符号为“{feature.mark}”，清单类别符号为“{f.mark}”" if f.mark else f"{_kind}类别符号为“{feature.mark}”，清单未填写类别符号",
                        _MARK,
                        _kind,
                        "清单",
                        feature.mark,
                        f.mark,
                        left,
                        actual,
                        original_receipts(form),
                        extra=(*keys, *row_sources),
                        criterion=criterion,
                        target_version=form.doc.file_version_id,
                        relations=relations,
                    )
                )
            elif normalized(feature.mark) != normalized(f.mark):
                notes.append(f"{feature.where}与{f.where}符号写法“{feature.mark}”/“{f.mark}”同级")
        covered.update(this_source)
    # A list item needs a counterpart in the drawing or PGQP1, not in both: an item the drawing and the list have but
    # PGQP1 lacks (or the reverse) is compared only between the originals that have it (revision 6).
    for i in sorted(active - covered - process_rows) if not unread_drawings else ():
        message = f"清单{described(items[i])}：同号对端未找到两键配对"
        if not sources or pending:
            pending.append(message + "，对端尚未核全，未认定原件缺项")
        else:
            failures.append(message + "，按缺项不通过")
            cited = located_cells(form, cells[i])
            searched_peers = tuple(receipt for receipt in form.tables.reads.sources if receipt.file_version_id != form.doc.file_version_id)
            outcomes.append(
                scope_defect(
                    occurrence(f"reverse-coverage:{items[i].where}", cited),
                    "同号图纸或PGQP1中有对应特殊特性",
                    message,
                    _COVERAGE,
                    (*cited, *searched_peers) or original_receipts(form),
                    total=len(sources),
                )
            )
    # Without the drawings read, a process row unpaired in PGQP1 is not yet exempt; reverse coverage did not run.
    if (skipped := sorted(active & process_rows - covered)) and not unread_drawings:
        read_kinds = "和".join(kind for kind in ("图纸", "PGQP1") if any(source == kind for source, _ in sources)) or "对照原件"
        notes.insert(0, f"清单自标特殊特性的过程特性行{'、'.join(items[i].where for i in skipped[:3])}在已读的同号{read_kinds}中未配对到，不参加覆盖比较")
    summary = f"{scope}。按完整公差＋独立特性名{'' if unread_drawings else '双向'}配对，多解再核区域/工序位置；同号图纸{same_drawings}份、PGQP1 {same_plans}份。"
    if notes:
        summary += "；".join(notes[:3]) + "。"
    if pending:
        reason = "；".join(pending[:5]) + (f"等{len(pending)}处" if len(pending) > 5 else "") + "，需人工复核。"
        outcomes.append(unread(form, "coverage-pending", "对端身份或特殊特性配对", reason))
    if unread_drawings:
        outcomes.append(unread(form, "drawings-unchecked", "同号图纸", unread_drawings))
    if outcomes:
        return proof(form, outcomes, notes=(summary, *failures[:5]), relation_checks=tuple(relations))
    return proof(form, outcomes, passed=summary + f"清单{len(active) - len(skipped)}项与已读对端双向覆盖，类别符号一致。")
