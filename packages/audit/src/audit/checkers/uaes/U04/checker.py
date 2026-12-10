"""UAES materials and sub-suppliers. Verify list contents, sign-off, drawing identity and two-way material traceability."""

import re
from functools import partial
from typing import Any

from audit.checker_lib.uaes.diagnostic_sites import cell_site, examined_range, occurrence, sites
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.identity import labelled_number, other_project
from audit.checker_lib.uaes.materials import (
    ACTIVE,
    INACTIVE,
    MaterialList,
    cell_text,
    complete_designations,
    covers,
    drawing_part,
    flow_text_absent,
    label_contains,
    layout_id,
    placeholder,
    read_material_list,
    revision_cells,
    signer_label,
)
from audit.checker_lib.uaes.resources import combine
from audit.checker_lib.uaes.resources.material_list import (
    CHOICE_GROUPS,
    DOCUMENT,
    DRAWING,
    FLOW,
    FORMATS,
    HEADER_REQUIRED,
    OWN_FIELDS,
    PART_NAME,
    PART_NUMBER,
    PDF_SPECS,
    PICTURE,
    PRINTED_HEADERS,
    PROJECT,
    PURCHASING,
    RECORD_REQUIRED,
    SIGNATURES,
    SUPPLIER_COMBINED,
    SUPPLIER_EXTRA,
    SUPPLIER_ROLES,
)
from audit.checker_lib.uaes.tables import required_section, sheet_extent
from audit.clauses import Verdict, clause, na, ng, ok, unable
from audit.contracts import DiagnosticPoint, MismatchPoint, MissingFieldPoint, UnreadPoint
from audit.engine.rule_engine import Decision, GuardStop
from audit.tools.audit_diagnostics import condition_failure, diagnosed, missing_document, visual_witnesses, wrong_document
from audit.tools.batch import candidate_files, counterpart_kind_matches, original_name
from audit.tools.compare import all_of, compact, match_by_keys, missing
from audit.tools.label_binding import bind_label
from audit.tools.visual import is_present

READ = partial(read_material_list, resource=combine(DOCUMENT), layouts=PDF_SPECS)


def _template_filler(value: Any) -> str | None:
    """A value still showing the template's placeholder, which fills nothing: an all-X mask ("CPJ-XXXXXX", product
    owner 2026-12-04) or a "Y/N" left unchosen."""
    raw = str(value if value is not None else "").strip()
    text = compact(raw).upper().replace("／", "/")
    return raw if text == "Y/N" or re.fullmatch(r"[0-9A-Z._/-]*X{3,}", text) else None


def _rows_text(rows: list[int]) -> str:
    """第9–12、14行: consecutive rows as one range."""
    spans: list[list[int]] = []
    for row in sorted(set(rows)):
        if spans and row == spans[-1][1] + 1:
            spans[-1][1] = row
        else:
            spans.append([row, row])
    return "第" + "、".join(f"{a}–{b}" if b > a else f"{a}" for a, b in spans) + "行"


@clause("MSL:1", title="材料产品及分供清单非备注字段不得为空，字段缺失与内容为空分开计", formats=FORMATS, read=READ)
def clause_1(form: MaterialList) -> Verdict:
    ctx = form.tables.scope
    absent_fields: list[str] = []
    points: list[DiagnosticPoint | None] = []

    def field_point(name, observed, sources, *, blank=False, requirement=None):
        key = occurrence(name, sources)
        if blank and sources:
            points.append(MissingFieldPoint(point_id=key, field=name, sources=sources))
        else:
            points.append(condition_failure(point_id=key, requirement=requirement or f"“{name}”填写实际内容", observation=observed, sources=sources))

    def required_labels(schema: dict, observed) -> list[str]:
        seen = {name for name, spellings in schema.items() if any(label_contains(text, spellings) for text in observed)}
        return missing(schema, seen)

    empty: list[Any] = []
    # Blank record cells by sheet and column, so a column left blank over several rows is named once.
    blank_cells: dict[tuple[str, str, str], list[tuple[Any, int, int]]] = {}
    unknown: list[Any] = []
    checked = 0
    for sheet in form.lists(ctx):
        section = required_section(sheet, "材料清单区")
        header, serial = section.resolved.header_row, section.column("材料序号")
        # Header fields: labels above the table, each with its value right of it.
        top = form.header_area(sheet, header)
        # An optional field (e.g. IMDS) must be filled when printed. Unlike the signed
        # mandatory fields, a missing optional field is not a defect.
        mandatory_and_printed = {**PRINTED_HEADERS, **HEADER_REQUIRED}
        all_labels = (*SUPPLIER_COMBINED, *(alias for aliases in mandatory_and_printed.values() for alias in aliases))
        for name, aliases in mandatory_and_printed.items():
            # Match the complete printed role (or one language of a bilingual header), not a body column.
            seen = False
            for label in top:
                text = label.value()
                joint = bind_label(text, SUPPLIER_COMBINED) if name in SUPPLIER_ROLES else None
                binding = joint or bind_label(text, aliases)
                if not binding:
                    continue
                seen = True
                field, raw = binding.located(sheet, label)
                place = Place.of(f"表头{name}", sheet, field.row_index, field.col_index)
                if bind_label(raw, all_labels):
                    unknown.append(f"表头{name}的相邻格也是字段标签，未定位填写位置")
                elif raw is None or not str(raw).strip():
                    empty.append(place)
                    field_point(name, f"“{name}”未填写", sites(cell_site(form.tables, sheet, field.row_index, field.col_index)), blank=True)
                elif filler := _template_filler(raw):
                    empty.append(Place.of(f"表头{name}仍是模板占位“{filler}”", sheet, field.row_index, field.col_index))
                    field_point(name, f"“{name}”仍是模板占位“{filler}”", sites(cell_site(form.tables, sheet, field.row_index, field.col_index)))
                elif joint and len([v for v in re.split(r"[/／;；\n]", str(raw)) if v.strip()]) != 2:
                    unknown.append(f"表头共用栏的名称和代码未能分别定位：{raw}")
            if not seen and name in HEADER_REQUIRED:
                absent_fields.append(f"表头“{name}”")
                field_point(name, f"表头没有“{name}”栏", sites(examined_range(form.tables, sheet, 1, 1, header - 1, sheet_extent(sheet)[1])), requirement=f"表头设“{name}”栏并填写")
        # Record columns, named by the header rows above the data.
        _rows, width = sheet_extent(sheet)
        leaves: dict[int, tuple[str, str | None]] = {}
        heads: dict[int, str] = {}
        for column in range(1, width + 1):
            texts = list(dict.fromkeys(str(sheet.cell(row, column).value() or "").strip() for row in range(header, serial.data_start_row)))
            texts = [text for text in texts if text]
            if not texts:
                continue
            heads[column] = compact("".join(texts))
            if any("备注" in text for text in texts):
                continue
            own = any(compact(field) in compact("".join(texts)) for field in OWN_FIELDS)
            group = None if own else next((name for name in CHOICE_GROUPS if name in compact(texts[0])), None)
            leaves[column] = (form.leaf_label(texts), group)
        for name in required_labels(RECORD_REQUIRED, heads.values()):
            absent_fields.append(f"表体“{name}”列")
            field_point(
                name,
                f"表体没有“{name}”列",
                sites(examined_range(form.tables, sheet, header, 1, serial.data_start_row - 1, width)),
                requirement=f"表体设“{name}”列，每条记录都填写",
            )
        pictures = form.pictures(sheet)
        for row in section.rows("材料序号"):
            index = row.row_index
            filled = {column for column in leaves if sheet.cell(index, column).has_data()}
            fillers = {column: filler for column in filled if (filler := _template_filler(sheet.cell(index, column).value()))}
            filled -= set(fillers)
            for column, (label, _group) in leaves.items():
                if PICTURE in label and column not in filled and pictures and covers(pictures, (index, index), (column, column)):
                    filled.add(column)
            if not filled - {serial.header_col}:
                continue  # A numbered template row nobody filled in is not a record.
            checked += 1
            empty_groups = set()
            for column, (label, group) in leaves.items():
                if column in filled:
                    continue
                if group is not None:
                    if not any(other in filled for other, (_label, member) in leaves.items() if member == group):
                        empty_groups.add(group)
                elif PICTURE in label and pictures is None:
                    unknown.append(Place.of(f"第{index}行{label}的图片是否存在未能从原件读取", sheet, index, column))
                else:
                    state = f"仍是模板占位“{fillers[column]}”" if column in fillers else "未填"
                    blank_cells.setdefault((sheet.title, label, state), []).append((sheet, index, column))
                    field_point(
                        label,
                        f"“{label}”{state}",
                        sites(cell_site(form.tables, sheet, index, column)),
                        blank=column not in fillers and PICTURE not in label,
                        requirement=f"“{label}”栏放入零件图片" if PICTURE in label and column not in fillers else None,
                    )
            first = {group: min(column for column, (_label, member) in leaves.items() if member == group) for group in empty_groups}
            for group in sorted(empty_groups):
                blank_cells.setdefault((sheet.title, group, "未选择"), []).append((sheet, index, first[group]))
                group_cells = sites(*(cell_site(form.tables, sheet, index, col) for col, (_label, member) in leaves.items() if member == group))
                field_point(group, f"“{group}”各选项都没有填写", group_cells, requirement=f"“{group}”在各选项中填写一项")
    places = [form.tables.named(place) for place in empty]
    for (_title, label, state), cells in blank_cells.items():
        for sheet, row, column in cells:
            form.tables.cite(sheet, row, column)
        places.append(f"{_rows_text([row for _sheet, row, _column in cells])}“{label}”{'均' if len(cells) > 1 else ''}{state}")
    count = len(empty) + sum(len(cells) for cells in blank_cells.values())
    parts = []
    if absent_fields:
        parts.append(f"字段缺失{len(absent_fields)}项（本表未设该栏，须增设并填写）：" + "、".join(absent_fields))
    if count:
        parts.append(f"内容为空{count}处（有该栏但未填写）：" + "；".join(places[:12]) + ("等" if len(places) > 12 else ""))
    if parts:
        return diagnosed(ng("材料产品及分供清单" + "。".join(parts) + "。", None), *points, complete=not unknown and not form.tables.limitation)
    if unknown:
        return unable("检查程序未能确认：" + "；".join(map(form.tables.named, unknown[:8])) + "，需人工复核。", None)
    if not checked:
        return unable("材料产品及分供清单没有已填写的记录行，不能按空清单通过。", None)
    return ok(f"表头字段齐全并已填写；已逐行核实{checked}条记录，除备注外字段齐全且均已填写。", None)


@clause("MSL:2", title="必签三方签字与按模板设置的附加签署栏", formats=FORMATS, read=READ)
def clause_2(form: MaterialList) -> Verdict:
    ctx = form.tables.scope
    sheets = form.lists(ctx)
    blank: list[str] = []
    points: list[DiagnosticPoint | None] = []
    unlocated: list[str] = []
    fields: dict[str, str] = {}
    extra_blank: list[str] = []
    extra_names: dict[str, str] = {}
    supplier_extra: list[str] = []
    for sheet in sheets:
        pictures = form.pictures(sheet)
        height, width = sheet_extent(sheet)
        cells = sheet.scan_non_empty(row_min=1, row_max=height, col_min=1, col_max=width)
        signature_columns = [(c.row_index, c.col_index) for c in cells if compact(c.value()) in {"签名", "签字", "手写签名", "手写签字"}]
        role_columns = [(c.row_index, c.col_index) for c in cells if compact(c.value()) in {"签署栏", "签署职能", "签署角色", "签署人"}]
        for index, role in enumerate(SIGNATURES):
            found = [cell for cell in cells if compact(cell.value()).startswith(compact(role))]
            if not found:
                found = [
                    cell
                    for cell in cells
                    if compact(cell.value()) == compact(role.removesuffix("签字"))
                    and any(col == cell.col_index and row < cell.row_index and (row, col + 1) in signature_columns for row, col in role_columns)
                ]
            if len(found) != 1:
                unlocated.append(f"“{sheet.title}”中{'未能定位' if not found else '有多处'}“{role}”签字栏")
                continue
            drawn, _rows = form.sign_line(ctx, sheet, found[0], pictures)
            if not drawn:
                area = sites(examined_range(form.tables, sheet, _rows[0], found[0].col_index, _rows[1], width))
                signer = role.removesuffix("签字")
                ways = "手写签名、电子签名或系统打印的签署人姓名" if role.startswith("UAES") else "手写签名或电子签名"
                points.append(condition_failure(point_id=occurrence(role, area), requirement=f"“{signer}”栏有{ways}", observation=f"“{signer}”签字标签右侧没有文字、图片或手写图形", sources=area))
                blank.append(role.replace("签字", ""))
            else:
                fields[f"must_{index}"] = (
                    f"“{role}”标签右侧的签字横线上有签字：手写签名、电子签名或系统打印的签署人姓名均为true；横线空白、只写“待会签”“待签”等尚未签署的说明为false。"
                    if role.startswith("UAES")
                    else f"“{role}”标签右侧的签字横线上有实际签名（手写签名或电子签名图片）；横线空白、只有打印体姓名为false。"
                )
        # Layer two: only the columns the template sets. A revision record's 编制/作成/Made by column names a reviser.
        revisions = revision_cells(cells)
        for cell in cells:
            text = cell_text(cell)
            name = signer_label(text, SUPPLIER_EXTRA + PURCHASING)
            if name is None or (cell.row_index, cell.col_index) in revisions:
                continue
            cell.value()
            drawn, _rows = form.sign_line(ctx, sheet, cell, pictures)
            key = f"extra_{len(extra_names)}"
            extra_names[key] = name
            if name in SUPPLIER_EXTRA:
                supplier_extra.append(name)
            if not drawn:
                area = sites(examined_range(form.tables, sheet, _rows[0], cell.col_index, _rows[1], width))
                stamped = "，供应商签署区盖有带供应商公司名称的印章" if name in SUPPLIER_EXTRA else ""
                points.append(condition_failure(point_id=occurrence(name, area), requirement=f"“{name}”栏有手写签字{stamped}", observation=f"“{name}”标签右侧没有文字、图片或手写图形", sources=area))
                extra_blank.append(name)
            else:
                fields[key] = f"“{name}”签署栏有手写签字（打印体姓名不算）；栏位空白为false。"
    if supplier_extra and not blank and not extra_blank and not unlocated:
        fields["supplier_seal"] = "供应商签署区（编制、审核、批准栏或共用盖章处）至少有一处带供应商公司名称的印章；只有一枚“受控文件”章、没有供应商公司名称章的为false。"
    pending = "；".join(unlocated) + "，检查程序未能读取，需人工复核。" if unlocated else ""
    # The submitted list's own layout decides which columns are set; only a missing 审核 column is reminded.
    if sheets and "审核" not in supplier_extra and not unlocated:
        pending += "提醒：提交的清单上没有审核栏。"
    problems = []
    if blank:
        problems.append("必签三方中" + "、".join(blank) + "未签字（签字栏右侧没有文字、图片或手写图形）")
    if extra_blank:
        problems.append("附加签署栏" + "、".join(extra_blank) + "空白，签署不闭环")
    if problems:
        return diagnosed(ng("材料产品及分供清单" + "；".join(problems) + "。" + pending, None), *points)
    if unlocated and not fields:
        return unable(pending, None)
    observed = form.visual_observation(fields)
    values = {name: is_present(observed.state(name), unreadable=None) for name in fields}
    must = [SIGNATURES[int(name.split("_")[1])].replace("签字", "") for name, value in values.items() if name.startswith("must_") and value is False]
    extra = [extra_names[name] for name, value in values.items() if name in extra_names and value is False]
    if must:
        problems.append("必签三方中" + "、".join(must) + "未签字")
    if extra:
        problems.append("附加签署栏" + "、".join(extra) + "没有手写签字，签署不闭环")
    if values.get("supplier_seal") is False:
        problems.append("供应商侧签署区没有带供应商公司名称的有效印章（只有“受控文件”章不算），签署不闭环")
    if problems:
        for key, value in values.items():
            if value is not False:
                continue
            if key.startswith("must_"):
                role = SIGNATURES[int(key.split("_")[1])]
                signer = role.removesuffix("签字")
                if role.startswith("UAES"):
                    requirement, observation = f"“{signer}”栏有手写签名、电子签名或系统打印的签署人姓名", f"“{signer}”栏没有签字"
                else:
                    requirement, observation = f"“{signer}”栏有手写签名或电子签名", f"“{signer}”栏没有手写签名或电子签名"
            elif key in extra_names:
                requirement, observation = f"“{extra_names[key]}”栏有手写签字", f"“{extra_names[key]}”栏没有手写签字"
            else:
                requirement = "供应商签署区（编制、审核、批准栏或共用盖章处）至少有一处带供应商公司名称的印章，只有“受控文件”章不算"
                observation = "供应商签署区没有带供应商公司名称的印章"
            points.append(condition_failure(point_id=key, requirement=requirement, observation=observation, sources=visual_witnesses(observed.sources, key, False)))
        return diagnosed(ng("材料产品及分供清单" + "；".join(problems) + "。" + pending, None), *points, complete=not unlocated and all(v is not None for v in values.values()))
    if unlocated:
        return unable(pending, None)
    if all_of(values.values()) is None:
        return unable("签字或印章尚未能从原件全部核实，需人工复核。" + pending, None)
    layer = "；模板设有附加签署栏" + "、".join(dict.fromkeys(supplier_extra)) + "，均已签署" if supplier_extra else "；模板未设附加签署栏，不计缺项"
    return ok("供应商负责工程师、UAES NE工程师、UAES SQD/SQE工程师三方均已签字" + layer + "。" + pending, None)


@clause("MSL:3", title="同批图纸的零件名称与零件号一致", formats=FORMATS, read=READ)
def clause_3(form: MaterialList) -> Verdict:
    ctx = form.tables.scope
    sheets = form.lists(ctx)
    if len(sheets) != 1:
        return unable(f"原件有{len(sheets)}份材料及分供方清单，尚不能确定按哪一份核对图纸，需人工复核。", None)
    sheet = sheets[0]
    refs = candidate_files(form.batch, form.doc.file_version_id, DRAWING, customer="UAES")
    if not refs.items:
        return ng("同批次没有图纸独立文件。", None, diagnostic_points=(missing_document("图纸"),))
    part = form.field_value(ctx, sheet, "零件号", PART_NUMBER)

    def own_site(aliases):
        cells = form.beside(ctx, sheet, aliases)
        return cell_site(form.tables, sheet, cells[0].row_index, cells[0].col_index) if len(cells) == 1 else None

    if placeholder(compact(part)):
        return unable(f"清单零件号为“{part}”，不能用于配对图纸。", None)
    records = []
    for item in refs.items:
        try:
            records.extend(form.identity_fields(ctx, item))
        except GuardStop as stop:
            if stop.status != Decision.UNABLE:
                raise
            records.append({"kind": "unknown", "where": original_name(item)})
    # A title block without a 物料编号/零件号 field states the drawing's part number in its 图号 (drawing_part).
    for index, record in enumerate(records):
        part_read, basis = drawing_part(record) if record["kind"] == "drawing" else (None, "")
        records[index] = {**record, "part": part_read, "part_basis": basis}
    drawings = [r for r in records if r["kind"] == "drawing" and r["part"]]
    unknown = [r["where"] for r in records if r["kind"] == "unknown" or r["kind"] == "drawing" and not r["part"]]
    lists = "；已按表头排除零件清单：" + "、".join(r["where"] for r in records if r["kind"] == "parts_list") if any(r["kind"] == "parts_list" for r in records) else ""

    def mismatch(key, field, expected, actual, own, other):
        pair = sites(own, other)
        if len(pair) < 2 or own.locator == other.locator or expected == actual:
            return None
        return MismatchPoint(point_id=occurrence(key, pair), field=field, expected_role="材料清单", actual_role="候选图纸", expected=expected, actual=actual, sources=pair)

    same = [r for r in drawings if r["part"] == layout_id(part)]
    if not same:
        if unknown:
            return unable("尚不能确认图纸类型或本件零件号：" + "、".join(unknown) + lists + "。", None)
        need = missing_document("图纸", part_number=part)
        if not drawings:
            return ng("同批次没有图纸独立文件" + lists + "。", None, diagnostic_points=(need,))
        details = "；".join(f"{r['where']} {r['part_basis']}“{r['part']}”" for r in drawings)
        wrong_points: list[DiagnosticPoint | None] = [
            wrong_document("图纸", part_number=part, found=r["part"], source=anchor, expected=own_site(PART_NUMBER))
            if (anchor := r.get("sites", {}).get("part_number" if r.get("part_field") else "number"))
            else None
            for r in drawings
        ]
        return diagnosed(ng(f"比对源错配：清单零件号“{part}”；{details}。没有同号图纸，未比较零件名称{lists}。", None), *wrong_points, complete=True)
    # Project and designation cannot obscure an already established wrong-number source.
    try:
        project = form.field_value(ctx, sheet, "UAES项目编号", PROJECT)
    except GuardStop as stop:
        if stop.status != Decision.UNABLE:
            raise
        project = ""  # an unread project is the round's project
    name = form.field_value(ctx, sheet, "零件名称", PART_NAME)
    if not name:
        return unable("已找到同号图纸，但清单的零件名称无法用于核对。", None)
    # One round is one project: only a drawing and a list both writing different projects are of different projects.
    ours = [] if placeholder(compact(project)) else [project]
    eligible = [r for r in same if not other_project(ours, [r.get("project")])]
    if not eligible:
        if unknown:
            return unable(f"同号图纸所列项目均不是清单项目“{project}”，另有图纸的类型或零件号尚未确认：" + "、".join(unknown) + "。", None)
        points = [mismatch("project", "项目", project, r["project"], own_site(PROJECT), r.get("sites", {}).get("project")) for r in same]
        return diagnosed(ng(f"同号图纸所列项目（{'、'.join(r['project'] for r in same)}）均不是清单项目“{project}”。", None), *points, complete=True)
    # A superseded drawing cannot supply the one matching name. If different candidates exist,
    # a positive match needs evidence it is current; an unconfirmed candidate cannot prove a negative.
    usable = [r for r in eligible if compact(r.get("status")) not in INACTIVE]
    if not usable and not unknown:
        points = []
        for r in eligible:
            area = sites(r.get("sites", {}).get("status"))
            points.append(condition_failure(point_id=occurrence("drawing-current", area), requirement="同批提交本件在用的图纸", observation=f"图纸标记为“{r['status']}”", sources=area))
        return diagnosed(ng(f"同项目、同件号“{part}”的图纸均明确标记为非在用。", None), *points, complete=True)
    matches = [r for r in usable if name in complete_designations(r.get("name", ""))[0]]
    current = next((r for r in matches if compact(r.get("status")) in ACTIVE), None)
    distinct = len({r.get("name") for r in usable}) > 1
    matched = current or next((r for r in matches if not distinct and not r.get("status")), None)
    if matched:
        written = f"项目“{matched['project']}”" if matched.get("project") and ours else "同批次提交（视为同项目）"
        return ok(f"{matched['where']} {written}、{matched['part_basis']}“{matched['part']}”、图纸名称“{matched['name']}”与清单完整名称“{name}”一致。", None)
    if matches:
        return unable("同号同项目图纸虽有相同的完整名称，但不能从原件确认该图在用。", None)
    if unknown or any(not r.get("name") or not complete_designations(r["name"])[1] for r in usable):
        return unable("候选图纸身份或完整名称边界未读全，不能判为名称不一致。", None)
    names = "；".join(f"{r['where']}：{r['name']}" for r in usable)
    points = [mismatch("designation", "零件名称", name, r["name"], own_site(PART_NAME), r.get("sites", {}).get("name")) for r in usable]
    return diagnosed(ng(f"零件名称不一致：同项目、同号图纸名称“{names}”，清单名称“{name}”。", None), *points, complete=True)


@clause("MSL:4", title="按材料或外协工序逐项双向溯源", formats=FORMATS, read=READ)
def clause_4(form: MaterialList) -> Verdict:
    ctx = form.tables.scope
    typed = {item.audit_id for kind, items in form.batch.by_doc_type.items() if counterpart_kind_matches(kind, FLOW, customer="UAES") for item in items}
    flows = [item for item in candidate_files(form.batch, form.doc.file_version_id, FLOW, customer="UAES").items if item.audit_id in typed or not flow_text_absent(item)]
    if not flows:
        return na("同批次未提交过程流程图，本条不适用（不记作通过）。", None)
    sheets = form.lists(ctx)
    try:
        part = form.field_value(ctx, sheets[0], "零件号", PART_NUMBER) if len(sheets) == 1 else ""
    except GuardStop:
        part = ""
    part_numbers = labelled_number(part) if not placeholder(part) else set()
    if len(part_numbers) == 1:
        own_part = next(iter(part_numbers))
        written = [(item, form.flow_part(ctx, item)) for item in flows]
        # Compare definitive identities before reading any material or operation rows. An unresolved identity
        # is not evidence of a different part, so keep it on its existing reading path.
        flows = [item for item, value in written if value is None or value == own_part]
        if not flows:
            others = "；".join(f"《{original_name(item)}》零件号“{value}”" for item, value in written)
            return na(
                f"清单零件号为“{part}”，同批次的过程流程图{others}，零件号不同，不是本零件的过程流程图；同批次没有本零件的过程流程图，本条不适用（不记作通过）。",
                None,
            )
    records, known = form.trace_records(ctx)
    if not records:
        return unable("未从分供清单的原件记录行取得材料或外协项名称，不能据此判不存在。", None)
    nodes = [entry for item in flows for entry in form.flow_entries(ctx, item)]
    if not nodes:
        return unable("流程图未读到可定位的节点；不能据此判不存在。", None)
    pending, missing, matched = [], [], []
    points: list[DiagnosticPoint | None] = []
    for left, right in ((records, nodes), (nodes, records)):
        kinds = {r.kind for r in right}
        for entry, same in match_by_keys((r for r in left if r.required is not False), right, keys=lambda r: ((r.kind, key) for key in sorted(r.keys()))):
            if not same and left is records and entry.core is True:
                same = next((node for node in nodes if node.kind == "未具名进料检验"), None)
            if same:
                matched.append(f"{entry.where}“{entry.text}”↔{same.where}“{same.text}”")
            elif left is nodes and entry.kind not in kinds and entry.required and entry.keys() and entry.kind in known:
                missing.append(f"{entry.where}“{entry.text}”在清单中无{entry.kind}记录")
                both = sites(entry.source, *form.list_scopes) if form.list_scopes else ()
                points.append(
                    condition_failure(
                        point_id=occurrence(f"coverage:{entry.kind}:{entry.text}", both),
                        requirement=(f"分供清单中有与流程图原材料“{entry.text}”对应的记录" if entry.kind == "材料" else f"分供清单中有与流程图外协工序“{entry.text}”对应的记录"),
                        observation=f"流程图有“{entry.text}”，分供清单没有对应的{'原材料' if entry.kind == '材料' else '外协工序'}记录",
                        sources=both,
                    )
                )
            else:
                pending.append(f"{entry.where}“{entry.text}”未取得同一{entry.kind}的对应依据")
                area = sites(entry.source)
                points.append(UnreadPoint(point_id=occurrence(f"pair:{entry.kind}:{entry.text}", area), scope="核对同一材料或外协项", reason=pending[-1], sources=area) if area else None)
    if missing:
        return diagnosed(ng("；".join(missing[:5]) + "。", None), *points, complete=True)
    if pending or not matched:
        return diagnosed(unable("；".join([*pending[:5], "尚未能确认逐项双向对应，不能用泛称、相邻行或其他牌号补证。"]), None), *points, complete=bool(pending))
    return ok("分供清单与流程图的材料及外协项逐项双向对应：" + "；".join(matched[:6]) + "。", None)
