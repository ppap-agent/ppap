"""UAES materials and sub-suppliers. Verify list contents, sign-off, drawing identity and two-way material traceability."""

import re
from collections import Counter
from functools import partial
from typing import Any

from audit.checker_lib.uaes.diagnostic_sites import cell_site, checked_text_range, examined_range, native_text_table, occurrence, sites
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.identity import labelled_number, other_project
from audit.checker_lib.uaes.materials import (
    ACTIVE,
    INACTIVE,
    MaterialList,
    cell_text,
    complete_designations,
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
from audit.clauses import clause
from audit.engine.rule_engine import Decision, ReadAbort
from audit.models import EvidenceSource, ExcelCell, FileSpan
from audit.proofs import ClauseProof, ConflictDefect, Met, NonEmptyExpect, NotApplicable, ReadScope, ScopeDefect, SupplyDefect, TargetDefect, Undetermined, UnreadGap, Violated
from audit.tools.audit_diagnostics import visual_witnesses
from audit.tools.batch import candidate_files, counterpart_kind_matches, original_name
from audit.tools.compare import all_of, compact, match_by_keys, missing
from audit.tools.label_binding import bind_label
from audit.tools.visual import is_present

READ = partial(read_material_list, resource=combine(DOCUMENT), layouts=PDF_SPECS)

# Exact passages of the frozen clause text (preset_rules.json); a proof may only quote the rule it was made for.
NOT_EMPTY = "除“备注”外，其余字段均不得为空"
FIELD_MISSING = "字段整列不存在按“字段缺失”判"
MUST_SIGN = "“供应商负责工程师”“UAES NE 工程师”“UAES SQD/SQE 工程师”三方均须签字；任一方未签字即不通过"
EXTRA_SIGN = "设栏而空白、或只有签字而无印章的，按“签署不闭环”判不通过"
SEAL = "签署区只有一枚“受控文件”章、没有供应商公司名称章的，不算有效印章"
DRAWING_PROJECT = "同批次必须提交与当前项目、物料编号一致的图纸独立文件"
DRAWING_FIELDS = "分供方清单中的“零件名称”“零件号”必须分别与该图纸中的“零件名称”“零件号”一致"
FLOW_COVERAGE = "过程流程图中的外协工序（外协加工、表面处理、热处理、焊接外委、电镀等）与核心原材料，须在分供清单中有对应记录"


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


def file_site(form: MaterialList) -> EvidenceSource:
    return EvidenceSource(file_version_id=form.doc.file_version_id, kind="structure", locator=FileSpan(), excerpt="")


def located(form: MaterialList, *sources: EvidenceSource | None) -> tuple[EvidenceSource, ...]:
    """A defect always points somewhere: the named operands, else what this read cited, else the whole file."""
    found = tuple(dict.fromkeys(source for source in sources if source is not None))
    return found or tuple(form.tables.reads.sources[:5]) or (file_site(form),)


def scope_defect(form: MaterialList, *, point_id: str, requirement: str, observation: str, rule_quote: str, sources: tuple[EvidenceSource | None, ...]) -> ScopeDefect:
    found = located(form, *sources)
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


def unread_gaps(form: MaterialList, items, label: str) -> list[Undetermined]:
    gaps = []
    for item in items:
        source = None
        if isinstance(item, Place):
            source = cell_site(form.tables, *item.cell) if item.cell is not None else item.source
        found = sites(source)
        gaps.append(gap(occurrence("unread", found), label, form.tables.named(item) if isinstance(item, Place) else str(item), found))
    return gaps


def examined(form: MaterialList, sheet, top: int, left: int, bottom: int, right: int, fallback: EvidenceSource | None) -> tuple[EvidenceSource, ...]:
    """The range this read examined; a PDF original has none, so its nearest located cell stands in."""
    return sites(examined_range(form.tables, sheet, top, left, bottom, right)) or sites(fallback)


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


def proof(form: MaterialList, outcomes, notes=()) -> ClauseProof:
    """Everything this read cited is searched evidence of the proof, whatever outcome it supports."""
    sources = tuple(form.tables.reads.sources)
    count = max(1, len(sources))
    return ClauseProof(outcomes=distinct(outcomes), notes=tuple(note for note in notes if note), scope=ReadScope(total=count, checked=count, searched_sources=sources))


def met(form: MaterialList, summary: str, notes=(), extra: tuple[EvidenceSource, ...] = ()) -> ClauseProof:
    sources = tuple(dict.fromkeys((*form.tables.reads.sources, *extra)))
    if not sources:
        return proof(form, [gap("evidence-missing", "原件事实", "未取得可追溯的原件事实，不能判为通过。")])
    count = max(1, len(sources))
    return ClauseProof(outcomes=(Met(witnesses=sources, summary=summary),), notes=tuple(note for note in notes if note), scope=ReadScope(total=count, checked=count, searched_sources=sources))


def undecided(form: MaterialList, point_id: str, label: str, reason: str, sources: tuple[EvidenceSource, ...] = (), notes=()) -> ClauseProof:
    return proof(form, [gap(point_id, label, reason, sources)], notes)


def stated(value: str, source: EvidenceSource | None) -> bool:
    return source is not None and "".join(value.split()) in "".join(source.excerpt.split())


def blank_defect(form: MaterialList, name: str, source: EvidenceSource | None, label: EvidenceSource | None = None) -> ScopeDefect | TargetDefect:
    if source is not None and source.file_version_id == form.doc.file_version_id and not source.excerpt.strip():
        return TargetDefect(point_id=occurrence(name, (source,)), field=name, source=source, actual="", expect=NonEmptyExpect(), rule_quote=NOT_EMPTY)
    return scope_defect(form, point_id=occurrence(name, sites(source)), requirement=f"“{name}”填写实际内容", observation=f"“{name}”未填写", rule_quote=NOT_EMPTY, sources=(source, label))


def filler_defect(form: MaterialList, name: str, source: EvidenceSource | None, filler: str) -> ScopeDefect | TargetDefect:
    if source is not None and source.file_version_id == form.doc.file_version_id and source.excerpt.strip() == filler:
        return TargetDefect(point_id=occurrence(name, (source,)), field=name, source=source, actual=filler, expect=NonEmptyExpect(blank_tokens=(filler,)), rule_quote=NOT_EMPTY)
    return scope_defect(form, point_id=occurrence(name, sites(source)), requirement=f"“{name}”填写实际内容", observation=f"“{name}”仍是模板占位“{filler}”", rule_quote=NOT_EMPTY, sources=(source,))


@clause("MSL:1", title="材料产品及分供清单非备注字段不得为空，字段缺失与内容为空分开计", formats=FORMATS, read=READ)
def clause_1(form: MaterialList) -> ClauseProof:
    ctx = form.tables.scope
    absent_fields: list[str] = []
    outcomes: list[Violated | Undetermined] = []

    def absent(name: str, section: str, requirement: str, area: EvidenceSource | None) -> None:
        if area is None:
            unknown.append(f"{section}“{name}”的检索区域未读全，无法确认缺栏")
            return
        absent_fields.append(f"{section}“{name}”")
        defect = scope_defect(form, point_id=occurrence(name, (area,)), requirement=requirement, observation=f"{section}没有“{name}”栏", rule_quote=FIELD_MISSING, sources=(area,))
        outcomes.append(Violated(defect=defect))

    def required_labels(schema: dict, observed) -> list[str]:
        seen = {name for name, spellings in schema.items() if any(label_contains(text, spellings) for text in observed)}
        return missing(schema, seen)

    empty: list[str] = []
    blank_cells: dict[tuple[str, str, str], list[int]] = {}
    unknown: list[str] = []
    checked = 0
    native = form.doc.path.suffix.lower() in {".xls", ".xlsx", ".xlsm"}
    for sheet in form.lists(ctx):
        section = required_section(sheet, "材料清单区")
        header, serial = section.resolved.header_row, section.column("材料序号")
        table = native_text_table(form.doc, sheet.title)

        def located_field(row: int, column: int, *, picture: bool = False) -> EvidenceSource | None:
            if native:
                if table is None:
                    return None
                try:
                    cell = table.cell(row, column)
                except ValueError:
                    return None
                if cell["state"] != "known":
                    if picture and cell["state"] == "unknown_visual_evidence":
                        # An embedded image belongs to its anchor. Its bounding box can overlap unrelated fields.
                        for idx in (cell.get("source") or {}).get("visual_evidence", ()):
                            image = table.table["visual_evidence"][idx]
                            start = image.get("from") or {}
                            if (start.get("row"), start.get("column")) == (row, column) and any("/media/" in ref.get("part", "") for ref in image.get("references", ())):
                                source = EvidenceSource(file_version_id=form.doc.file_version_id, kind="visual", locator=ExcelCell(sheet=sheet.title, cell=cell["cell"]), excerpt="原件此栏有嵌入图片")
                                form.tables.reads.include((source,))
                                return source
                    return None
            return cell_site(form.tables, sheet, row, column)

        # Header fields: labels above the table, each with its value right of it.
        top = form.header_area(sheet, header)
        # An optional field (e.g. IMDS) must be filled when printed. Unlike the signed
        # mandatory fields, a missing optional field is not a defect.
        mandatory_and_printed = {**PRINTED_HEADERS, **HEADER_REQUIRED}
        all_labels = (*SUPPLIER_COMBINED, *(alias for aliases in mandatory_and_printed.values() for alias in aliases))
        missing_headers = []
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
                site = located_field(field.row_index, field.col_index)
                if site is None:
                    unknown.append(f"表头“{name}”的填写位置未读清")
                elif bind_label(raw, all_labels):
                    unknown.append(f"表头{name}的相邻格也是字段标签，未定位填写位置")
                elif raw is None or not str(raw).strip():
                    empty.append(f"表头{name}")
                    outcomes.append(Violated(defect=blank_defect(form, name, site, cell_site(form.tables, sheet, label.row_index, label.col_index))))
                elif filler := _template_filler(raw):
                    empty.append(f"表头{name}仍是模板占位“{filler}”")
                    outcomes.append(Violated(defect=filler_defect(form, name, site, filler)))
                elif joint and len([v for v in re.split(r"[/／;；\n]", str(raw)) if v.strip()]) != 2:
                    unknown.append(f"表头共用栏的名称和代码未能分别定位：{raw}")
            if not seen and name in HEADER_REQUIRED:
                missing_headers.append(name)
        if missing_headers:
            area = checked_text_range(form.tables, sheet, 1, 1, header - 1, sheet_extent(sheet)[1])
            for name in missing_headers:
                absent(name, "表头", f"表头设“{name}”栏并填写", area)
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
        if missing_columns := required_labels(RECORD_REQUIRED, heads.values()):
            area = checked_text_range(form.tables, sheet, header, 1, serial.data_start_row - 1, width)
            for name in missing_columns:
                absent(name, "表体", f"表体设“{name}”列，每条记录都填写", area)
        pictures = form.pictures(sheet)
        for row in section.rows("材料序号"):
            index = row.row_index
            raw_filled = {column for column in leaves if sheet.cell(index, column).has_data()}
            fillers = {column: filler for column in raw_filled if (filler := _template_filler(sheet.cell(index, column).value()))}
            locations = {col: located_field(index, col, picture=PICTURE in label) for col, (label, _group) in leaves.items()}
            unread = {col for col, site in locations.items() if site is None}
            filled = raw_filled - fillers.keys() - unread
            if native:
                filled.update(col for col, site in locations.items() if site is not None and site.kind == "visual" and PICTURE in leaves[col][0])
            if not filled - {serial.header_col} and not unread:
                continue
            checked += 1
            empty_groups = set()
            for column, (label, group) in leaves.items():
                if column in filled:
                    continue
                if group is not None:
                    if not any(other in filled for other, (_label, member) in leaves.items() if member == group):
                        empty_groups.add(group)
                elif column in unread:
                    unknown.append(f"第{index}行“{label}”的原件内容未读清")
                elif PICTURE in label and pictures is None:
                    unknown.append(f"第{index}行{label}的图片是否存在未能从原件读取")
                else:
                    state = f"仍是模板占位“{fillers[column]}”" if column in fillers else "未填"
                    blank_cells.setdefault((sheet.title, label, state), []).append(index)
                    site = locations[column]
                    if column in fillers:
                        outcomes.append(Violated(defect=filler_defect(form, label, site, fillers[column])))
                    elif PICTURE in label:
                        outcomes.append(
                            Violated(
                                defect=scope_defect(
                                    form,
                                    point_id=occurrence(label, sites(site)),
                                    requirement=f"“{label}”栏放入零件图片",
                                    observation=f"“{label}”{state}",
                                    rule_quote=NOT_EMPTY,
                                    sources=(site,),
                                )
                            )
                        )
                    else:
                        outcomes.append(Violated(defect=blank_defect(form, label, site)))
            for group in sorted(empty_groups):
                cols = [col for col, (_label, member) in leaves.items() if member == group]
                if unread.intersection(cols):
                    unknown.append(f"第{index}行“{group}”的选项未全部读清")
                    continue
                blank_cells.setdefault((sheet.title, group, "未选择"), []).append(index)
                group_cells = sites(*(locations[col] for col in cols))
                outcomes.append(
                    Violated(
                        defect=scope_defect(
                            form,
                            point_id=occurrence(group, group_cells),
                            requirement=f"“{group}”在各选项中填写一项",
                            observation=f"“{group}”各选项都没有填写",
                            rule_quote=NOT_EMPTY,
                            sources=group_cells,
                        )
                    )
                )
    places = list(empty)
    for (_title, label, state), rows in blank_cells.items():
        places.append(f"{_rows_text(rows)}“{label}”{'均' if len(rows) > 1 else ''}{state}")
    count = len(empty) + sum(len(cells) for cells in blank_cells.values())
    parts = []
    if absent_fields:
        parts.append(f"字段缺失{len(absent_fields)}项（本表未设该栏，须增设并填写）：" + "、".join(absent_fields))
    if count:
        parts.append(f"内容为空{count}处（有该栏但未填写）：" + "；".join(places[:12]) + ("等" if len(places) > 12 else ""))
    gaps = unread_gaps(form, unknown, "清单填写情况")
    if parts:
        return proof(form, [*outcomes, *gaps], tuple(parts))
    if unknown:
        return proof(form, gaps)
    if not checked:
        return undecided(form, "material-records-unread", "清单记录行", "材料产品及分供清单没有已填写的记录行，不能按空清单通过。")
    return met(form, f"表头字段齐全并已填写；已逐行核实{checked}条记录，除备注外字段齐全且均已填写。")


@clause("MSL:2", title="必签三方签字与按模板设置的附加签署栏", formats=FORMATS, read=READ)
def clause_2(form: MaterialList) -> ClauseProof:
    ctx = form.tables.scope
    sheets = form.lists(ctx)
    outcomes: list[Violated | Undetermined] = []
    blank: list[str] = []
    unlocated: list[str] = []
    fields: dict[str, str] = {}
    field_sites: dict[str, EvidenceSource | None] = {}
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
            label = cell_site(form.tables, sheet, found[0].row_index, found[0].col_index)
            if not drawn:
                area = examined(form, sheet, _rows[0], found[0].col_index, _rows[1], width, label)
                signer = role.removesuffix("签字")
                ways = "手写签名、电子签名或系统打印的签署人姓名" if role.startswith("UAES") else "手写签名或电子签名"
                outcomes.append(
                    Violated(
                        defect=scope_defect(
                            form,
                            point_id=occurrence(role, area),
                            requirement=f"“{signer}签字”栏有{ways}",
                            observation=f"必签三方中{signer}未签字（签字栏右侧没有文字、图片或手写图形）",
                            rule_quote=MUST_SIGN,
                            sources=area,
                        )
                    )
                )
                blank.append(role.replace("签字", ""))
            else:
                fields[f"must_{index}"] = (
                    f"“{role}”标签右侧的签字横线上有签字：手写签名、电子签名或系统打印的签署人姓名均为true；横线空白、只写“待会签”“待签”等尚未签署的说明为false。"
                    if role.startswith("UAES")
                    else f"“{role}”标签右侧的签字横线上有实际签名（手写签名或电子签名图片）；横线空白、只有打印体姓名为false。"
                )
                field_sites[f"must_{index}"] = label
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
            label = cell_site(form.tables, sheet, cell.row_index, cell.col_index)
            if name in SUPPLIER_EXTRA:
                supplier_extra.append(name)
            if not drawn:
                area = examined(form, sheet, _rows[0], cell.col_index, _rows[1], width, label)
                stamped = "，供应商签署区盖有带供应商公司名称的印章" if name in SUPPLIER_EXTRA else ""
                outcomes.append(
                    Violated(
                        defect=scope_defect(
                            form,
                            point_id=occurrence(name, area),
                            requirement=f"“{name}”栏有手写签字{stamped}",
                            observation=f"附加签署栏{name}空白，签署不闭环（“{name}”栏空着，没有签字）",
                            rule_quote=EXTRA_SIGN,
                            sources=area,
                        )
                    )
                )
                extra_blank.append(name)
            else:
                fields[key] = f"“{name}”签署栏有手写签字（打印体姓名不算）；栏位空白为false。"
                field_sites[key] = label
    if supplier_extra and not blank and not extra_blank and not unlocated:
        fields["supplier_seal"] = "供应商签署区（编制、审核、批准栏或共用盖章处）至少有一处带供应商公司名称的印章；只有一枚“受控文件”章、没有供应商公司名称章的为false。"
        field_sites["supplier_seal"] = None
    gaps = [gap(f"signature-label:{index}", "签字栏", f"{text}，检查程序未能读取，需人工复核。") for index, text in enumerate(unlocated, 1)]
    # The submitted list's own layout decides which columns are set; only a missing 审核 column is reminded.
    reminder = ("提醒：提交的清单上没有审核栏",) if sheets and "审核" not in supplier_extra and not unlocated else ()
    if blank or extra_blank:
        return proof(form, [*outcomes, *gaps], reminder)
    if unlocated and not fields:
        return proof(form, gaps, reminder)
    observed = form.visual_observation(fields)
    values = {name: is_present(observed.state(name), unreadable=None) for name in fields}
    must = [SIGNATURES[int(name.split("_")[1])].replace("签字", "") for name, value in values.items() if name.startswith("must_") and value is False]
    extra = [extra_names[name] for name, value in values.items() if name in extra_names and value is False]
    if must or extra or values.get("supplier_seal") is False:
        for key, value in values.items():
            if value is not False:
                continue
            if key.startswith("must_"):
                role = SIGNATURES[int(key.split("_")[1])]
                signer = role.removesuffix("签字")
                if role.startswith("UAES"):
                    requirement, observation = f"“{signer}”栏有手写签名、电子签名或系统打印的签署人姓名", f"必签三方中{signer}未签字（“{signer}”栏没有签字）"
                else:
                    requirement, observation = f"“{signer}”栏有手写签名或电子签名", f"必签三方中{signer}未签字（“{signer}”栏没有手写签名或电子签名）"
                quote = MUST_SIGN
            elif key in extra_names:
                requirement, observation = f"“{extra_names[key]}”栏有手写签字", f"附加签署栏{extra_names[key]}没有手写签字，签署不闭环"
                quote = EXTRA_SIGN
            else:
                requirement = "供应商签署区（编制、审核、批准栏或共用盖章处）至少有一处带供应商公司名称的印章，只有“受控文件”章不算"
                observation = "供应商侧签署区没有带供应商公司名称的有效印章（只有“受控文件”章不算），签署不闭环"
                quote = SEAL
            labelled = visual_witnesses(observed, key, False) or tuple(source for source in (field_sites.get(key),) if source is not None)
            if labelled:
                outcomes.append(Violated(defect=scope_defect(form, point_id=key, requirement=requirement, observation=observation, rule_quote=quote, sources=labelled)))
            else:
                gaps.append(gap(f"{key}-unlocated", requirement, observation + "，但缺少可定位的原件依据，需人工复核。"))
        gaps += [gap(f"{key}-unread", "签字或印章", f"{key}对应的签字或印章尚未能从原件核实，需人工复核。") for key, value in values.items() if value is None]
        return proof(form, [*outcomes, *gaps], reminder)
    if unlocated:
        return proof(form, gaps, reminder)
    if all_of(values.values()) is None:
        return undecided(form, "signature-unread", "签字或印章", "签字或印章尚未能从原件全部核实，需人工复核。", tuple(form.tables.reads.sources), reminder)
    layer = "；模板设有附加签署栏" + "、".join(dict.fromkeys(supplier_extra)) + "，均已签署" if supplier_extra else "；模板未设附加签署栏，不计缺项"
    return met(form, "供应商负责工程师、UAES NE工程师、UAES SQD/SQE工程师三方均已签字" + layer + "。", reminder)


def _written_part(record: dict, anchor: EvidenceSource, expected: str) -> str | None:
    """The drawing's part number as the anchor cell literally writes it."""
    for candidate in (record.get("part"), record.get("part_number"), record.get("number"), anchor.excerpt.strip()):
        text = str(candidate or "").strip()
        if text and stated(text, anchor) and "".join(text.split()) != "".join(expected.split()):
            return text
    return None


@clause("MSL:3", title="同批图纸的零件名称与零件号一致", formats=FORMATS, read=READ)
def clause_3(form: MaterialList) -> ClauseProof:
    ctx = form.tables.scope
    sheets = form.lists(ctx)
    if len(sheets) != 1:
        return undecided(form, "drawing-list-unread", "材料及分供方清单", f"原件有{len(sheets)}份材料及分供方清单，尚不能确定按哪一份核对图纸，需人工复核。")
    sheet = sheets[0]
    refs = candidate_files(form.batch, form.doc.file_version_id, DRAWING, customer="UAES")
    if not refs.items:
        return proof(form, [Violated(defect=SupplyDefect(point_id="document:图纸:", mode="missing", document="图纸"))], ("同批次没有图纸独立文件",))
    part = form.field_value(ctx, sheet, "零件号", PART_NUMBER)

    def own_site(aliases):
        cells = form.beside(ctx, sheet, aliases)
        return cell_site(form.tables, sheet, cells[0].row_index, cells[0].col_index) if len(cells) == 1 else None

    part_site = own_site(PART_NUMBER)
    if placeholder(compact(part)):
        return undecided(form, "drawing-part-unread", "清单零件号", f"清单零件号为“{part}”，不能用于配对图纸。")
    records = []
    for item in refs.items:
        try:
            records.extend(form.identity_fields(ctx, item))
        except ReadAbort as stop:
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

    def mismatch(key, field, expected, actual, own, other, quote) -> Violated:
        pair = sites(own, other)
        if expected != actual and len(pair) == 2 and (pair[0].file_version_id, pair[0].locator) != (pair[1].file_version_id, pair[1].locator) and stated(expected, pair[0]) and stated(actual, pair[1]):
            defect: ConflictDefect | ScopeDefect = ConflictDefect(
                point_id=occurrence(key, pair), field=field, left_role="材料清单", right_role="候选图纸", left_value=expected, right_value=actual, left_source=pair[0], right_source=pair[1]
            )
        else:
            defect = scope_defect(
                form,
                point_id=occurrence(key, pair),
                requirement=f"清单的{field}与同号图纸一致",
                observation=f"清单{field}“{expected}”，图纸“{actual}”",
                rule_quote=quote,
                sources=(own, other),
            )
        return Violated(defect=defect)

    same = [r for r in drawings if r["part"] == layout_id(part)]
    if not same:
        if unknown:
            return undecided(form, "drawing-identity-unread", "图纸类型与零件号", "尚不能确认图纸类型或本件零件号：" + "、".join(unknown) + lists + "。")
        if not drawings:
            return proof(form, [Violated(defect=SupplyDefect(point_id=f"document:图纸:{part}", mode="missing", document="图纸", part_number=part))], ("同批次没有图纸独立文件" + lists,))
        details = "；".join(f"{r['where']} {r['part_basis']}“{r['part']}”" for r in drawings)
        outcomes: list[Violated | Undetermined] = []
        for r in drawings:
            anchor = r.get("sites", {}).get("part_number" if r.get("part_field") else "number")
            if not anchor:
                continue
            origin = (part_site, anchor) if part_site else (anchor,)
            written = _written_part(r, anchor, part)
            point_id = f"wrong-document:图纸:{part}:{anchor.file_version_id}:{anchor.locator.model_dump_json()}"
            if written is not None:
                outcomes.append(Violated(defect=SupplyDefect(point_id=point_id, mode="wrong_part", document="图纸", part_number=part, found_part_number=written, sources=origin)))
            else:
                outcomes.append(
                    Violated(
                        defect=scope_defect(
                            form,
                            point_id=point_id,
                            requirement=f"图纸零件号与清单零件号“{part}”一致",
                            observation=f"{r['where']}的图纸零件号写“{r['part']}”",
                            rule_quote=DRAWING_PROJECT,
                            sources=origin,
                        )
                    )
                )
        if not outcomes:
            outcomes.append(Violated(defect=SupplyDefect(point_id=f"document:图纸:{part}", mode="missing", document="图纸", part_number=part)))
        return proof(form, outcomes, (f"零件号不一致：清单零件号“{part}”；{details}。没有同号图纸，未比较零件名称{lists}",))
    # Project and designation cannot obscure an already established wrong-number source.
    try:
        project = form.field_value(ctx, sheet, "UAES项目编号", PROJECT)
    except ReadAbort as stop:
        if stop.status != Decision.UNABLE:
            raise
        project = ""  # an unread project is the round's project
    name = form.field_value(ctx, sheet, "零件名称", PART_NAME)
    if not name:
        return undecided(form, "drawing-name-unread", "清单零件名称", "已找到同号图纸，但清单的零件名称无法用于核对。")
    project_site, name_site = own_site(PROJECT), own_site(PART_NAME)
    # One round is one project: only a drawing and a list both writing different projects are of different projects.
    ours = [] if placeholder(compact(project)) else [project]
    eligible = [r for r in same if not other_project(ours, [r.get("project")])]
    if not eligible:
        if unknown:
            return undecided(form, "drawing-identity-unread", "图纸类型与零件号", f"同号图纸所列项目均不是清单项目“{project}”，另有图纸的类型或零件号尚未确认：" + "、".join(unknown) + "。")
        outcomes = [mismatch("project", "项目", project, r["project"], project_site, r.get("sites", {}).get("project"), DRAWING_PROJECT) for r in same]
        return proof(form, outcomes, (f"同号图纸所列项目（{'、'.join(r['project'] for r in same)}）均不是清单项目“{project}”",))
    # A superseded drawing cannot supply the one matching name. If different candidates exist,
    # a positive match needs evidence it is current; an unconfirmed candidate cannot prove a negative.
    usable = [r for r in eligible if compact(r.get("status")) not in INACTIVE]
    if not usable and not unknown:
        outcomes = []
        for r in eligible:
            area = sites(r.get("sites", {}).get("status"))
            outcomes.append(
                Violated(
                    defect=scope_defect(
                        form,
                        point_id=occurrence("drawing-current", area),
                        requirement="同批提交本件在用的图纸",
                        observation=f"图纸标记为“{r['status']}”",
                        rule_quote=DRAWING_PROJECT,
                        sources=area or tuple(r.get("sites", {}).values()),
                    )
                )
            )
        return proof(form, outcomes, (f"同项目、同件号“{part}”的图纸均明确标记为非在用",))
    matches = [r for r in usable if name in complete_designations(r.get("name", ""))[0]]
    current = next((r for r in matches if compact(r.get("status")) in ACTIVE), None)
    distinct_names = len({r.get("name") for r in usable}) > 1
    matched = current or next((r for r in matches if not distinct_names and not r.get("status")), None)
    if matched:
        written = f"项目“{matched['project']}”" if matched.get("project") and ours else "同批次提交（视为同项目）"
        return met(form, f"{matched['where']} {written}、{matched['part_basis']}“{matched['part']}”、图纸名称“{matched['name']}”与清单完整名称“{name}”一致。")
    if matches:
        return undecided(form, "drawing-current-unread", "图纸是否在用", "同号同项目图纸虽有相同的完整名称，但不能从原件确认该图在用。")
    if unknown or any(not r.get("name") or not complete_designations(r["name"])[1] for r in usable):
        return undecided(form, "drawing-name-unread", "图纸名称", "候选图纸身份或完整名称边界未读全，不能判为名称不一致。")
    names = "；".join(f"{r['where']}：{r['name']}" for r in usable)
    outcomes = [mismatch("designation", "零件名称", name, r["name"], name_site, r.get("sites", {}).get("name"), DRAWING_FIELDS) for r in usable]
    return proof(form, outcomes, (f"零件名称不一致：同项目、同号图纸名称“{names}”，清单名称“{name}”",))


@clause("MSL:4", title="按材料或外协工序逐项双向溯源", formats=FORMATS, read=READ)
def clause_4(form: MaterialList) -> ClauseProof:
    ctx = form.tables.scope
    typed = {item.audit_id for kind, items in form.batch.by_doc_type.items() if counterpart_kind_matches(kind, FLOW, customer="UAES") for item in items}
    flows = [item for item in candidate_files(form.batch, form.doc.file_version_id, FLOW, customer="UAES").items if item.audit_id in typed or not flow_text_absent(item)]
    if not flows:
        return proof(form, [NotApplicable(basis="同批次未提交过程流程图，本条不适用（不记作通过）", witnesses=tuple(form.tables.reads.sources))])
    sheets = form.lists(ctx)
    try:
        part = form.field_value(ctx, sheets[0], "零件号", PART_NUMBER) if len(sheets) == 1 else ""
    except ReadAbort:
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
            return proof(
                form,
                [
                    NotApplicable(
                        basis=f"清单零件号为“{part}”，同批次的过程流程图{others}，零件号不同，不是本零件的过程流程图；同批次没有本零件的过程流程图，本条不适用（不记作通过）",
                        witnesses=tuple(form.tables.reads.sources),
                    )
                ],
            )
    records, known = form.trace_records(ctx)
    if not records:
        return undecided(form, "trace-list-unread", "分供清单的材料或外协项", "未从分供清单的原件记录行取得材料或外协项名称，不能据此判不存在。")
    nodes = [entry for item in flows for entry in form.flow_entries(ctx, item)]
    if not nodes:
        return undecided(form, "trace-flow-unread", "流程图节点", "流程图未读到可定位的节点；不能据此判不存在。")
    pending, missing_items, matched = [], [], []
    witnesses: list[EvidenceSource] = []
    outcomes: list[Violated | Undetermined] = []
    for left, right in ((records, nodes), (nodes, records)):
        kinds = {r.kind for r in right}
        for entry, same in match_by_keys((r for r in left if r.required is not False), right, keys=lambda r: ((r.kind, key) for key in sorted(r.keys()))):
            if not same and left is records and entry.core is True:
                same = next((node for node in nodes if node.kind == "未具名进料检验"), None)
            if same:
                matched.append(f"{entry.where}“{entry.text}”↔{same.where}“{same.text}”")
                witnesses.extend(source for source in (entry.source, same.source) if source is not None)
            elif left is nodes and entry.kind not in kinds and entry.required and entry.keys() and entry.kind in known:
                missing_items.append(f"{entry.where}“{entry.text}”在清单中无{entry.kind}记录")
                both = sites(entry.source, *form.list_scopes) if form.list_scopes else ()
                outcomes.append(
                    Violated(
                        defect=scope_defect(
                            form,
                            point_id=occurrence(f"coverage:{entry.kind}:{entry.text}", both),
                            requirement=(f"分供清单中有与流程图原材料“{entry.text}”对应的记录" if entry.kind == "材料" else f"分供清单中有与流程图外协工序“{entry.text}”对应的记录"),
                            observation=missing_items[-1],
                            rule_quote=FLOW_COVERAGE,
                            sources=both or (entry.source, *form.list_scopes),
                        )
                    )
                )
            else:
                pending.append(f"{entry.where}“{entry.text}”未取得同一{entry.kind}的对应依据")
                area = sites(entry.source)
                outcomes.append(gap(occurrence(f"pair:{entry.kind}:{entry.text}", area), "核对同一材料或外协项", pending[-1], area))
    if missing_items:
        return proof(form, outcomes)
    if pending or not matched:
        if not outcomes:
            outcomes.append(gap("trace-unconfirmed", "材料或外协项的双向对应", "没有取得任何逐项双向对应的依据"))
        return proof(form, outcomes, ("尚未能确认逐项双向对应，不能用泛称、相邻行或其他牌号补证",))
    return met(form, "分供清单与流程图的材料及外协项逐项双向对应：" + "；".join(matched[:6]) + "。", extra=tuple(witnesses))
