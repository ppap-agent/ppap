"""Process-flow header, detail, routing and special-characteristic checks."""

import re

from audit.checker_lib.nio.proof_shard_c import (
    FINAL_SHIPMENT,
    FLOW,
    FLOW_NAMES,
    PFD_CHARACTERISTIC_FIELDS,
    PFD_LEGENDS,
    PFD_SCL_FIELDS,
    SCL,
    START_INSPECTION,
    Proof,
    cross_rows,
    cross_witnesses,
    file_source,
    find_label,
    flow_legend_cell,
    flow_process_names,
    header_problem,
    named_sheets,
    normalize_key,
    parent_flow_rows,
    part_identity,
    positioned_value,
    read_clause,
    related,
    require_cross_rows,
    result_cell,
    scl_entries,
    scl_sheet,
    span,
    split_lines,
    table_rows,
    workbook,
)
from audit.clauses import Original, PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.proofs import ClauseProof
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from audit.tools.layout_extractors import ColumnBindSpec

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


@clause("N05:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N05:1", FLOW, "填全过程流程图表头字段") as proof:
        carrier = proof.carrier
        if carrier.issue is not None:
            return proof.finish()
        sheets, scope = named_sheets(carrier, include=FLOW_NAMES, visible=False)
        if not sheets:
            proof.miss("未找到过程流程图工作表", *scope.searched_sources)
        # A detail table begins at the paired process headings. Its rows are not
        # part of the metadata search, even if a process name happens to say “版本”.
        windows = []
        for sheet in sheets:
            number = find_label(sheet, ("工序号", "工序编号"), exact=True)
            name = find_label(sheet, ("工序名称",), exact=True)
            end = name[0] if name and number and name[0] == number[0] else sheet.max_row
            windows.append((sheet, end, span(carrier, sheet, end=end)))
        for label, aliases in _HEADINGS.items() if sheets else ():
            for sheet, end, _ in windows:
                pos = find_label(sheet, aliases, rows=end, cols=sheet.max_column, exact=True)
                if pos is not None:
                    proof.empty(label, positioned_value(carrier, sheet, *pos, revision=label == "修订日期字段"))
                    break
            else:
                proof.miss(f"缺少“{label}”", *(area for _, _, area in windows), requirement=f"填写“{label}”")
        return proof.finish()


def _detail(proof: Proof, *, required: tuple[str, ...], roles: tuple[str, ...], anchors: tuple[str, ...], inherit: tuple[str, ...]):
    carrier = proof.carrier
    sheets, selection = named_sheets(carrier, include=FLOW_NAMES, visible=False)
    if not sheets:
        proof.miss("未找到过程流程图工作表", *selection.searched_sources)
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


def _characteristics(proof: Proof, category: str) -> ClauseProof | PreparedProof:
    if proof.carrier.issue is not None:
        return proof.finish()
    char_label, type_label = category + "特殊特性", category + "特性类别"
    required = (char_label, type_label)
    roles = tuple(dict.fromkeys((*required, *_CHARACTERISTIC_ANCHORS)))
    for row in _detail(proof, required=required, roles=roles, anchors=_CHARACTERISTIC_ANCHORS, inherit=roles):
        kind, characteristic = (result_cell(row.fields[key]) for key in (type_label, char_label))
        assert kind is not None and characteristic is not None
        if characteristic.present():
            proof.met(characteristic.source)
        elif kind.unread:
            sources = (kind.source, characteristic.source) if characteristic.unread else (kind.source,)
            proof.gap(f"“{type_label}”无法确认，不能确定同行是否需要填写“{char_label}”", *sources)
        elif kind.present():
            proof.empty(char_label, characteristic)
        else:
            proof.met(kind.source)
    return proof.finish()


@clause("N05:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N05:2", FLOW, "每个有产品特性类别的行填写产品特殊特性") as proof:
        return _characteristics(proof, "产品")


@clause("N05:3", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N05:3", FLOW, "每个有过程特性类别的行填写过程特殊特性") as proof:
        return _characteristics(proof, "过程")


def _operation_rows(proof: Proof, *, legends: bool) -> ClauseProof | PreparedProof:
    if proof.carrier.issue is not None:
        return proof.finish()
    columns = ("工序名称", *PFD_LEGENDS) if legends else ("工序名称", "操作描述")
    roles = (*columns, "工序号")
    rows = _detail(proof, required=columns, roles=roles, anchors=("工序名称",), inherit=roles if legends else ("操作描述",))
    parents = parent_flow_rows(rows)
    for row in rows:
        process = result_cell(row.fields["工序名称"])
        assert process is not None
        if process.unread:
            proof.gap("工序名称无法确认", process.source)
        elif not process.present() or row.row_index in parents:
            proof.met(process.source)
        elif legends:
            symbols = tuple(value for label in PFD_LEGENDS if (value := flow_legend_cell(proof.carrier, row.fields[label], row.row_index)) is not None)
            witness = next((value for value in symbols if value.present()), None)
            if witness is not None:
                proof.met(process.source, witness.source)
            elif any(value.unread for value in symbols):
                proof.gap("工序图例无法确认", process.source, *(value.source for value in symbols if value.unread))
            else:
                proof.miss("制造、运输、存储、检验、返工、报废六栏均未标出本行工序图例", process.source, *(value.source for value in symbols))
        else:
            description = result_cell(row.fields["操作描述"])
            assert description is not None
            proof.empty("操作描述", description)
            serial = result_cell(row.fields.get("工序号"))
            if serial is not None and serial.unread:
                proof.gap("工序号无法确认", serial.source)
            if serial is not None and len(serials := split_lines(serial.text)) > 1 and description.present():
                expected = max(len(serials), len(split_lines(process.text)))
                if len(split_lines(description.text)) < expected:
                    proof.miss(f"一格有多道工序，操作描述少于{expected}行", serial.source, process.source, description.source)
    return proof.finish()


@clause("N05:4", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N05:4", FLOW, "填写每道工序的操作描述，多道工序分行填写") as proof:
        return _operation_rows(proof, legends=False)


@clause("N05:5", formats=STANDARD_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N05:5", FLOW, "每道工序至少填写制造、运输、存储、检验、返工、报废中的一种图例") as proof:
        return _operation_rows(proof, legends=True)


def _dense(text: str) -> str:
    return re.sub(r"\s+", "", text.casefold())


def _start(text: str) -> bool:
    return any(_dense(keyword) in _dense(text) for keyword in START_INSPECTION) or any(
        re.search(r"(?:原材料|原料|外购件|外协采购件).*?(?:检验|检测)", _dense(part)) is not None for part in re.split(r"[\r\n、，,；;。]+", text)
    )


def _process_exists(proof: Proof, *, incoming: bool) -> ClauseProof | PreparedProof:
    carrier = proof.carrier
    if carrier.issue is not None:
        return proof.finish()
    sheets, scope = named_sheets(carrier, include=FLOW_NAMES, visible=False)
    processes = tuple(value for sheet in sheets for value in flow_process_names(carrier, sheet))
    for item in processes:
        valid = _start(item.text) if incoming else any(keyword in _dense(item.text) for keyword in FINAL_SHIPMENT)
        if not item.unread and valid:
            proof.met(item.source, summary="找到所需工序")
            return proof.finish()
    unread = tuple(item.source for item in processes if item.unread)
    if unread:
        proof.gap("有工序名称无法确认", *unread)
    elif not processes:
        proof.miss("工序名称列未识别到有效工序", *scope.searched_sources)
        if incoming:
            for sheet in sheets:
                code = find_label(sheet, _HEADINGS["代码字段"], rows=80, cols=80, exact=True)
                if code is not None:
                    value = positioned_value(carrier, sheet, *code)
                    if not value.unread and not value.present():
                        proof.notes.append("代码字段为空")
                    break
    else:
        proof.miss("工序名称列中缺少进料检验、来料/进货检验或IQC" if incoming else "工序名称列中未包含出货/发运、FQC或OQC", *scope.searched_sources)
    return proof.finish()


@clause("N05:6", formats=STANDARD_TABLE_FORMATS)
def clause_6(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N05:6", FLOW, "工序名称中包含进料检验、IQC或同义写法") as proof:
        return _process_exists(proof, incoming=True)


@clause("N05:7", formats=STANDARD_TABLE_FORMATS)
def clause_7(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N05:7", FLOW, "工序名称中包含出货、FQC、OQC或同义写法") as proof:
        return _process_exists(proof, incoming=False)


@clause("N05:8", formats=STANDARD_TABLE_FORMATS)
def clause_8(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N05:8", FLOW, "返工或返修工序自身或下一道工序须包含检验或重检") as proof:
        carrier = proof.carrier
        if carrier.issue is not None:
            return proof.finish()
        sheets, selection = named_sheets(carrier, include=FLOW_NAMES, visible=False)
        checked = False
        for sheet in sheets:
            rows, _, scope = table_rows(
                carrier,
                sheet,
                {"工序名称": ColumnBindSpec(("工序名称",), exact=True)},
                ("工序名称",),
                anchors=("工序名称",),
                stop="说明",
                header_rows=80,
            )
            processes = [item for row in rows if (item := result_cell(row.fields["工序名称"])) is not None and (item.unread or item.present())]
            for index, process in enumerate(processes):
                if process.unread:
                    proof.gap("工序名称无法确认", process.source)
                    continue
                checked = True
                if not any(key in process.text for key in ("返工", "返修")) or any(key in process.text for key in ("检验", "重检")):
                    continue
                following = processes[index + 1] if index + 1 < len(processes) else None
                if following is None:
                    proof.miss(f"工序“{process.text}”是返工/返修工序，但后面没有接续的工序", process.source, *scope.searched_sources)
                elif following.unread:
                    proof.gap("返工或返修后的工序名称无法确认", process.source, following.source)
                elif not any(key in following.text for key in ("检验", "重检")):
                    proof.miss(f"工序“{process.text}”是返工/返修工序，但下一道不是检验或重检", process.source, following.source)
        if not checked and not proof.outcomes:
            proof.miss("工序名称列未识别到有效工序", *selection.searched_sources)
        return proof.finish(*selection.searched_sources)


@clause("N05:9", formats=STANDARD_TABLE_FORMATS)
def clause_9(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N05:9", FLOW, "特殊特性清单中每个产品或过程特性都须在过程流程图中体现") as proof:
        carrier = proof.carrier
        if carrier.issue is not None:
            return proof.finish()
        with related(proof, batch, SCL, single=False) as references:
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
                    proof.miss("缺少特殊特性清单，请补充", file_source(reference))
                    continue
                if not part_identity(proof, reference, (flow_sheet,), (sheet,), left_header_end=header_end, left_cover=covers[0] if len(covers) == 1 else None):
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
