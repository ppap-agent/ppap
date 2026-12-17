"""Process observations and coverage."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from audit.checker_lib.nio.proof_shard_c import (
    FLOW,
    FLOW_NAMES,
    PFD_CHARACTERISTIC_FIELDS,
    PFD_LEGENDS,
    PFD_SCL_FIELDS,
    SCL,
    find_label,
    flow_legend_cell,
    flow_process_names,
    header_fact,
    normalize_key,
    positioned_value,
    result_cell,
    scl_sheet,
    span,
    split_lines,
    workbook,
)
from audit.checker_lib.report_headers import absent_header
from audit.clauses import PreparedProof, SearchInput
from audit.kernel.process_register import Proof, cross_rows, cross_witnesses, header_problem, named_sheets, part_identity, read_clause, related, require_cross_rows, scl_entries, table_rows
from audit.proofs import ClauseProof, FollowingStep, ListCoverage, ReadScope
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import CarrierWorkbook, CellValues, SelectedRows, SelectedSteps
from audit.tools.layout_extractors import ColumnBindSpec, DetailRow

_HEADINGS = {
    "零件号字段": ("零件号", "零件号partnumber"),
    "零件名称字段": ("零件名称", "零件名称partname"),
    "项目车型字段": ("项目车型",),
    "供应商名称字段": ("供应商名称", "供应商名称suppliername"),
    "代码字段": ("代码", "代码code"),
    "编制日期字段": ("编制日期", "编制日期date"),
    "修订日期字段": ("修订日期", "修订日期date", "修订日期update", "revisiondate"),
    "版本字段": ("版本", "版本rev"),
    "团队字段": ("团队", "团队team"),
}

_CHARACTERISTIC_ANCHORS = ("工序名称", "产品特性类别", "过程特性类别")

_PFD_HEADER_KEYS = {normalize_key(alias) for aliases in PFD_CHARACTERISTIC_FIELDS.values() for alias in aliases}


def _detail(proof: Proof, *, required: tuple[str, ...], roles: tuple[str, ...], anchors: tuple[str, ...], inherit: tuple[str, ...]):
    carrier = proof.carrier
    sheets, selection = named_sheets(carrier, include=FLOW_NAMES, visible=False)
    if not sheets:
        proof.missing_sheet(carrier, "未找到过程流程图工作表", *selection.searched_sources)
        return ()
    rows, headers, scope = table_rows(
        carrier,
        sheets[0],
        {name: ColumnBindSpec((name,), exact=True) for name in roles},
        required,
        anchors=anchors,
        inherit=inherit,
        stop="说明",
        header_rows=80,
    )
    if not set(required) <= headers.keys():
        header_problem(proof, scope, f"缺少过程流程图列：{'、'.join(name for name in required if name not in headers)}")
        return ()
    if not rows:
        proof.miss("过程流程主数据区为空表", *scope.searched_sources)
    return rows


def _characteristics(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    proof = Proof(carrier, rule, "类别已填写的行须有对应特殊特性")
    roles = tuple(dict.fromkeys((*columns, *_CHARACTERISTIC_ANCHORS)))
    rows = _detail(proof, required=columns, roles=roles, anchors=_CHARACTERISTIC_ANCHORS, inherit=roles)
    return SelectedRows(tuple((f"R{row.row_index}", row) for row in rows), tuple(proof.outcomes))


def parent_flow_rows(rows: Sequence[DetailRow]) -> set[int]:
    serials: list[str] = []
    for row in rows:
        fact = result_cell(row.fields.get("工序号"))
        lines = split_lines(fact.text) if fact is not None else []
        serials.append(lines[0] if lines else "")
    parents: set[int] = set()
    for index, serial in enumerate(serials):
        if not serial or "." in serial:
            continue
        for later in serials[index + 1 :]:
            if not later:
                continue
            if later.startswith(serial + "."):
                parents.add(rows[index].row_index)
                break
            if "." not in later:
                break
    return parents


def _steps(rows: tuple[DetailRow, ...]):
    parents = parent_flow_rows(rows)
    for row in rows:
        process = result_cell(row.fields["工序名称"])
        if row.row_index not in parents and (process is None or process.unread or process.present()):
            yield row


def _operations(carrier: CarrierWorkbook, field: str) -> CellValues:
    sheets, scope = named_sheets(carrier, include=FLOW_NAMES, visible=False)
    return CellValues(
        scope, tuple(Unread(f"有{field}无法确认", item.source) if item.unread else Read(item.text, item.source) for sheet in sheets for item in flow_process_names(carrier, sheet, field))
    )


def headers(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    sheets, scope = named_sheets(carrier, include=FLOW_NAMES, visible=False)
    if not sheets:
        return absent_header(carrier, roles, scope)
    windows = []
    for sheet in sheets:
        number = find_label(sheet, ("工序号", "工序编号"), exact=True)
        name = find_label(sheet, ("工序名称",), exact=True)
        end = name[0] if name and number and name[0] == number[0] else sheet.max_row
        windows.append((sheet, end, span(carrier, sheet, end=end)))
    area = ReadScope(total=len(windows), checked=len(windows), searched_sources=tuple(window[2] for window in windows))
    facts: dict[str, RawFact[Any]] = {}
    for role in roles:
        for sheet, end, _ in windows:
            pos = find_label(sheet, _HEADINGS[role], rows=end, cols=sheet.max_column, exact=True)
            if pos is not None:
                value = positioned_value(carrier, sheet, *pos, revision=role == "修订日期字段")
                facts[role] = header_fact(value, role, _HEADINGS, area)
                break
        else:
            facts[role] = MissingSlot(area)
    return facts


def descriptions(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    proof = Proof(carrier, rule, "填写每道工序的操作描述，多道工序分行填写")
    rows = _detail(proof, required=("工序名称", "操作描述"), roles=columns, anchors=("工序名称",), inherit=("操作描述",))
    selected = ((f"R{row.row_index}", row) for row in _steps(rows))
    return SelectedRows(tuple(selected), tuple(proof.outcomes))


def marks(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedSteps:
    proof = Proof(carrier, rule, "每道工序至少填写一种图例")
    roles = (*columns, "工序号")
    rows = _detail(proof, required=columns, roles=roles, anchors=("工序名称",), inherit=roles)
    steps = []
    for row in _steps(rows):
        fields = dict(row.fields)
        for name in PFD_LEGENDS:
            cell = flow_legend_cell(carrier, fields[name], row.row_index)
            if cell is not None and not cell.unread:
                fields[name] = Read(cell.raw, cell.source)
        steps.append(DetailRow(row.row_index, fields, {}))
    return SelectedSteps(tuple(steps), tuple(proof.outcomes))


def following(query: SearchInput[FollowingStep]) -> ClauseProof | PreparedProof:
    with read_clause(query.doc, query.rule, FLOW, "返工或返修工序自身或下一道工序须包含检验或重检") as proof:
        carrier = proof.carrier
        if carrier.issue is not None:
            return proof.finish()
        sheets, selection = named_sheets(carrier, include=FLOW_NAMES, visible=False)
        requirement = query.obligation
        field = requirement.field
        if sheets and carrier.source_format == "pdf":
            for candidate in workbook(carrier).worksheets:
                if candidate not in sheets and find_label(candidate, (field,), exact=True):
                    proof.gap("有工序名称列的原页未能确认所属流程图", span(carrier, candidate))
        for sheet in sheets:
            rows, headers, scope = table_rows(
                carrier,
                sheet,
                {field: ColumnBindSpec((field,), exact=True)},
                (field,),
                anchors=(field,),
                stop="说明",
                header_rows=80,
            )
            if field not in headers:
                header_problem(proof, scope, f"缺少过程流程图列：{field}")
                continue
            processes = [item for row in rows if (item := result_cell(row.fields[field])) is not None and (item.unread or item.present())]
            before = len(proof.outcomes)
            for index, process in enumerate(processes):
                if process.unread:
                    proof.gap("工序名称无法确认", process.source)
                    continue
                if not requirement.needs_next(process.text):
                    continue
                following = processes[index + 1] if index + 1 < len(processes) else None
                if following is None:
                    proof.miss(f"工序“{process.text}”是返工/返修工序，但后面没有接续的工序", process.source, *scope.searched_sources)
                elif following.unread:
                    proof.gap("返工或返修后的工序名称无法确认", process.source, following.source)
                elif not requirement.satisfied(following.text):
                    proof.miss(f"工序“{process.text}”是返工/返修工序，但下一道不是检验或重检", process.source, following.source)
            if not processes:
                proof.miss("工序名称列未识别到有效工序", *scope.searched_sources)
            elif len(proof.outcomes) == before:
                proof.met(*(item.source for item in processes))
        if not sheets:
            proof.missing_sheet(carrier, "未找到过程流程图工作表", *selection.searched_sources)
        return proof.finish(*selection.searched_sources)


def list_coverage(query: SearchInput[ListCoverage]) -> ClauseProof | PreparedProof:
    with read_clause(query.doc, query.rule, FLOW, "特殊特性清单中每个产品或过程特性都须在过程流程图中体现") as proof:
        carrier = proof.carrier
        if carrier.issue is not None:
            return proof.finish()
        with related(proof, query.batch, SCL, single=False) as references:
            if not references:
                return proof.finish()
            sheets = workbook(carrier).worksheets
            current = [s for s in sheets if not any(mark in s.title.casefold() for mark in ("备份", "归档", "backup", "archive"))]
            flow = cross_rows(carrier, PFD_CHARACTERISTIC_FIELDS, tuple(PFD_CHARACTERISTIC_FIELDS), sheets=current)
            if flow.table_header is None and len(current) != len(sheets):
                flow = cross_rows(carrier, PFD_CHARACTERISTIC_FIELDS, tuple(PFD_CHARACTERISTIC_FIELDS), sheets=sheets)
            if not require_cross_rows(proof, flow, "过程流程图", carrier) or flow.table_header is None:
                return proof.finish()
            flow_sheet, header_end = flow.table_header
            cover_names = {normalize_key(title) for title in (*FLOW_NAMES, "封面", "Cover", "Cover Sheet")}
            covers = [s for s in current if s != flow_sheet and s.sheet_state == "visible" and (normalize_key(s.title) in cover_names or "封面" in s.title)]
            pfd_keys: set[str] = set()
            for row in flow.rows:
                for role, label in (("product", "产品"), ("process", "过程")):
                    name, classification = row.value(role + "_char_name"), row.value(role + "_char_type")
                    if name and classification and not {normalize_key(name), normalize_key(classification)} <= _PFD_HEADER_KEYS:
                        pfd_keys.add(normalize_key(f"{label}|{classification}|{name}"))
            seen: set[str] = set()
            tables = []
            for reference in references:
                sheet = scl_sheet(reference)
                if sheet is None:
                    proof.missing_sheet(reference, "缺少特殊特性清单，请补充")
                    continue
                if not part_identity(
                    proof,
                    reference,
                    (flow_sheet,),
                    (sheet,),
                    batch=query.batch,
                    target_role="过程流程图",
                    peer_doc_type=SCL,
                    left_header_end=header_end,
                    left_cover=covers[0] if len(covers) == 1 else None,
                ):
                    continue
                table = cross_rows(reference, PFD_SCL_FIELDS, tuple(PFD_SCL_FIELDS), sheets=(sheet,))
                tables.append(table)
                if not require_cross_rows(proof, table, "特殊特性清单", reference):
                    continue
                for display, row in scl_entries(table.rows):
                    key = normalize_key(f"{row.value('char_class')}|{row.value('special_type')}|{row.value('char_description')}：{row.value('char_value')}")
                    if key not in pfd_keys and key not in seen and not flow.unread:
                        proof.miss(f"特殊特性清单项目未在过程流程图覆盖：{display}", *row.sources(), *flow.sources)
                    seen.add(key)
            if not seen and tables and not any(table.unread for table in tables):
                proof.miss("特殊特性清单未提取到有效特性项", *cross_witnesses(*tables))
            if seen:
                proof.met(*cross_witnesses(flow, *tables))
            return proof.finish()
