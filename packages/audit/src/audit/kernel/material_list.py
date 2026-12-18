"""UAES materials and sub-suppliers. Verify list contents, sign-off, drawing identity and two-way material traceability."""

import re
from functools import partial
from typing import Any

from audit.checker_lib.uaes.diagnostic_sites import cell_site, checked_text_range, examined_range, occurrence, sites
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
    OWN_FIELDS,
    PDF_SPECS,
    PICTURE,
    PRINTED_HEADERS,
    PURCHASING,
    SUPPLIER_COMBINED,
    SUPPLIER_ROLES,
)
from audit.checker_lib.uaes.tables import required_section, sheet_extent
from audit.checker_lib.uaes.workbook_drawings import native_text_table
from audit.engine.rule_engine import Decision, ReadAbort
from audit.kernel.table_receipts import observed_conflict
from audit.models import EvidenceSource, ExcelCell
from audit.proofs import (
    ClauseProof,
    ConflictDefect,
    DrawingIdentity,
    Met,
    NonEmptyExpect,
    NotApplicable,
    ProcessTrace,
    RelationCheckpoint,
    RelationCriterion,
    RequiredColumns,
    RequiredSignatures,
    SupplyDefect,
    TargetDefect,
    Undetermined,
    UnreadGap,
    Violated,
    observed_defect,
)
from audit.tools.audit_diagnostics import visual_witnesses
from audit.tools.audit_ir import Read
from audit.tools.batch import candidate_files, counterpart_kind_matches, original_name, version_of
from audit.tools.compare import all_of, compact, match_by_keys, missing, part_number_in_excerpt
from audit.tools.label_binding import bind_label
from audit.tools.part_consensus import has_batch_part_consensus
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
FLOW_PART_MISMATCH = "同批次已提交过程流程图，但其零件号（物料编号）与本文件不一致、且同批次送审资料无据证实总成与子件或版本对应关系的，按比对源错配判不通过"


def _written_part(part: str, source: EvidenceSource | None) -> str:
    if source is None:
        return part
    pattern = r"\s*".join(map(re.escape, "".join(part.split())))
    hit = re.search(pattern, source.excerpt)
    return hit.group(0).strip() if hit else part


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


def proof(form: MaterialList, outcomes, notes=(), *, relation_checks: tuple[RelationCheckpoint, ...] = ()) -> ClauseProof:
    return ClauseProof.from_points(outcomes, form.tables.reads.sources, notes=notes, relation_checks=relation_checks)


def met(form: MaterialList, summary: str, notes=(), extra: tuple[EvidenceSource, ...] = ()) -> ClauseProof:
    sources = tuple(dict.fromkeys((*form.tables.reads.sources, *extra)))
    if not sources:
        return proof(form, [gap("evidence-missing", "原件事实", "未取得可追溯的原件事实，不能判为通过。")])
    return ClauseProof.from_points((Met(witnesses=sources, summary=summary),), sources, notes=notes)


def undecided(form: MaterialList, point_id: str, label: str, reason: str, sources: tuple[EvidenceSource, ...] = (), notes=()) -> ClauseProof:
    return proof(form, [gap(point_id, label, reason, sources)], notes)


def stated(value: str, source: EvidenceSource | None) -> bool:
    return source is not None and "".join(value.split()) in "".join(source.excerpt.split())


def blank_defect(form: MaterialList, name: str, source: EvidenceSource | None) -> Violated | Undetermined:
    if source is not None and source.file_version_id == form.doc.file_version_id and not source.excerpt.strip():
        return Violated(defect=TargetDefect(point_id=occurrence(name, (source,)), field=name, source=source, actual="", expect=NonEmptyExpect(), rule_quote=NOT_EMPTY))
    return observed_defect(point_id=occurrence(name, sites(source)), requirement=f"“{name}”填写实际内容", observation=f"“{name}”未填写", rule_quote=NOT_EMPTY, sources=(source,))


def filler_defect(form: MaterialList, name: str, source: EvidenceSource | None, filler: str) -> Violated | Undetermined:
    if source is not None and source.file_version_id == form.doc.file_version_id and source.excerpt.strip() == filler:
        return Violated(defect=TargetDefect(point_id=occurrence(name, (source,)), field=name, source=source, actual=filler, expect=NonEmptyExpect(blank_tokens=(filler,)), rule_quote=NOT_EMPTY))
    return observed_defect(point_id=occurrence(name, sites(source)), requirement=f"“{name}”填写实际内容", observation=f"“{name}”仍是模板占位“{filler}”", rule_quote=NOT_EMPTY, sources=(source,))


def required_columns(form: MaterialList, selection: RequiredColumns) -> ClauseProof:
    ctx = form.tables.scope
    absent_fields: list[str] = []
    outcomes: list[Violated | Undetermined] = []

    def absent(name: str, section: str, requirement: str, area: EvidenceSource | None) -> None:
        if area is None:
            unknown.append(f"{section}“{name}”的检索区域未读全，无法确认缺栏")
            return
        absent_fields.append(f"{section}“{name}”")
        defect = observed_defect(point_id=occurrence(name, (area,)), requirement=requirement, observation=f"{section}没有“{name}”栏", rule_quote=FIELD_MISSING, sources=(area,))
        outcomes.append(defect)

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
        mandatory_and_printed = {**PRINTED_HEADERS, **dict(selection.header)}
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
                    outcomes.append(blank_defect(form, name, site))
                elif filler := _template_filler(raw):
                    empty.append(f"表头{name}仍是模板占位“{filler}”")
                    outcomes.append(filler_defect(form, name, site, filler))
                elif joint and len([v for v in re.split(r"[/／;；\n]", str(raw)) if v.strip()]) != 2:
                    unknown.append(f"表头共用栏的名称和代码未能分别定位：{raw}")
            if not seen and name in dict(selection.header):
                missing_headers.append(name)
        if missing_headers:
            area = checked_text_range(form.tables, sheet, form.first_field_row(sheet, top, header), 1, header - 1, sheet_extent(sheet)[1])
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
        if missing_columns := required_labels(dict(selection.record), heads.values()):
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
                        outcomes.append(filler_defect(form, label, site, fillers[column]))
                    elif PICTURE in label:
                        outcomes.append(
                            observed_defect(point_id=occurrence(label, sites(site)), requirement=f"“{label}”栏放入零件图片", observation=f"“{label}”{state}", rule_quote=NOT_EMPTY, sources=(site,))
                        )
                    else:
                        outcomes.append(blank_defect(form, label, site))
            for group in sorted(empty_groups):
                cols = [col for col, (_label, member) in leaves.items() if member == group]
                if unread.intersection(cols):
                    unknown.append(f"第{index}行“{group}”的选项未全部读清")
                    continue
                blank_cells.setdefault((sheet.title, group, "未选择"), []).append(index)
                group_cells = sites(*(locations[col] for col in cols))
                outcomes.append(
                    observed_defect(
                        point_id=occurrence(group, group_cells), requirement=f"“{group}”在各选项中填写一项", observation=f"“{group}”各选项都没有填写", rule_quote=NOT_EMPTY, sources=group_cells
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


def signature_question(role: str) -> str:
    if role.startswith("UAES"):
        return f"“{role}”栏有手写签名、电子签名或系统打印的签署人姓名。检查标签同格冒号后的内容及右侧签字区。空白、只有职能名称或“待会签”“待签”为false，其他栏的签字不算。"
    return f"“{role}”标签右侧的签字横线上有实际签名（手写签名或电子签名图片）；横线空白、只有打印体姓名为false。"


def required_signatures(form: MaterialList, selection: RequiredSignatures) -> ClauseProof:
    ctx = form.tables.scope
    sheets = form.lists(ctx)
    outcomes: list[Violated | Undetermined] = []
    unlocated: list[str] = []
    fields: dict[str, str] = {}
    field_sites: dict[str, EvidenceSource | None] = {}
    extra_names: dict[str, str] = {}
    supplier_extra: list[str] = []
    for sheet in sheets:
        pictures = form.pictures(sheet)
        height, width = sheet_extent(sheet)
        cells = sheet.scan_non_empty(row_min=1, row_max=height, col_min=1, col_max=width)
        signature_columns = [(c.row_index, c.col_index) for c in cells if compact(c.value()) in {"签名", "签字", "手写签名", "手写签字"}]
        role_columns = [(c.row_index, c.col_index) for c in cells if compact(c.value()) in {"签署栏", "签署职能", "签署角色", "签署人"}]
        # A revision record's 编制/作成/Made by column names a reviser, not a signature field.
        revisions = revision_cells(cells)
        extras = [(cell, name) for cell in cells if (cell.row_index, cell.col_index) not in revisions and (name := signer_label(cell_text(cell), selection.when_present + PURCHASING))]
        required = []
        printed = form.signature_lines(sheet, cells, selection.mandatory)
        for index, role in enumerate(selection.mandatory):
            found = [cell for cell in cells if compact(cell.value()).startswith(compact(role))]
            if role in printed:
                if len(printed[role]) != 1 or any(sum(compact(name) in compact(cell.value()) for name in selection.mandatory) < 2 for cell in found):
                    unlocated.append(f"原件中有多处“{role}”签字栏")
                    continue
                field_sites[f"must_{index}"] = printed[role][0]
                fields[f"must_{index}"] = signature_question(role)
                continue
            if not found:
                found = [
                    cell
                    for cell in cells
                    if any(col == cell.col_index and row < cell.row_index and (row, col + 1) in signature_columns for row, col in role_columns)
                    and bind_label(cell.value(), (role.removesuffix("签字"),))
                ]
            if len(found) != 1:
                unlocated.append(f"“{sheet.title}”中{'未能定位' if not found else '有多处'}“{role}”签字栏")
                continue
            required.append((found[0], role, index))

        labels = [cell for cell, _, _ in required] + [cell for cell, _ in extras]

        def field_end(label):
            return min((c.col_index - 1 for c in labels if c.row_index == label.row_index and c.col_index > label.col_index), default=width)

        for cell, role, index in required:
            right = field_end(cell)
            customer = role.startswith("UAES")
            candidate, rows = form.sign_line(sheet, cell, pictures, right, printed_role=role if customer else None)
            label = cell_site(form.tables, sheet, cell.row_index, cell.col_index)
            if not candidate:
                area = examined(form, sheet, rows[0], cell.col_index, rows[1], right, label)
                signer = role.removesuffix("签字")
                ways = "手写签名、电子签名或系统打印的签署人姓名" if customer else "手写签名或电子签名"
                outcomes.append(
                    observed_defect(
                        point_id=occurrence(role, area),
                        requirement=f"“{signer}签字”栏有{ways}",
                        observation=f"必签三方中{signer}未签字（该栏未见{ways}）",
                        rule_quote=MUST_SIGN,
                        sources=area,
                    )
                )
            else:
                fields[f"must_{index}"] = signature_question(role)
                field_sites[f"must_{index}"] = label
        for cell, name in extras:
            cell.value()
            right = field_end(cell)
            candidate, rows = form.sign_line(sheet, cell, pictures, right)
            key = f"extra_{len(extra_names)}"
            extra_names[key] = name
            label = cell_site(form.tables, sheet, cell.row_index, cell.col_index)
            if name in selection.when_present:
                supplier_extra.append(name)
            if not candidate:
                area = examined(form, sheet, rows[0], cell.col_index, rows[1], right, label)
                stamped = "，供应商签署区盖有带供应商公司名称的印章" if name in selection.when_present else ""
                state = "未见手写签字" if cell_text(cell).partition(":")[2] else "空白"
                outcomes.append(
                    observed_defect(
                        point_id=occurrence(name, area),
                        requirement=f"“{name}”栏有手写签字{stamped}",
                        observation=f"附加签署栏{name}{state}，签署不闭环",
                        rule_quote=EXTRA_SIGN,
                        sources=area,
                    )
                )
            else:
                fields[key] = f"“{name}”签署栏有手写签字（打印体姓名不算）；栏位空白为false。"
                field_sites[key] = label
    if supplier_extra and not outcomes and not unlocated:
        fields["supplier_seal"] = "供应商签署区（编制、审核、批准栏或共用盖章处）至少有一处带供应商公司名称的印章；只有一枚“受控文件”章、没有供应商公司名称章的为false。"
        field_sites["supplier_seal"] = None
    gaps = [gap(f"signature-label:{index}", "签字栏", f"{text}，检查程序未能读取，需人工复核。") for index, text in enumerate(unlocated, 1)]
    # The submitted list's own layout decides which columns are set; only a missing 审核 column is reminded.
    reminder = ("提醒：提交的清单上没有审核栏",) if sheets and "审核" not in supplier_extra and not unlocated else ()
    if outcomes:
        return proof(form, [*outcomes, *gaps], reminder)
    if len(sheets) > 1 and fields:
        # A document-level answer cannot say which copy of a repeated sign-off block was signed.
        return undecided(form, "signature-sheets", "签署栏", "材料清单有多张表，须逐表核实签字和印章。", tuple(form.tables.reads.sources), reminder)
    if unlocated and not fields:
        return proof(form, gaps, reminder)
    observed = form.visual_observation(fields)
    values = {name: is_present(observed.state(name), unreadable=None) for name in fields}
    if False in values.values():
        for key, value in values.items():
            if value is not False:
                continue
            if key.startswith("must_"):
                role = selection.mandatory[int(key.split("_")[1])]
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
                outcomes.append(observed_defect(point_id=key, requirement=requirement, observation=observation, rule_quote=quote, sources=labelled))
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


def drawing_identity(form: MaterialList, selection: DrawingIdentity) -> ClauseProof:
    ctx = form.tables.scope
    sheets = form.lists(ctx)
    if len(sheets) != 1:
        return undecided(form, "drawing-list-unread", "材料及分供方清单", f"原件有{len(sheets)}份材料及分供方清单，尚不能确定按哪一份核对图纸，需人工复核。")
    sheet = sheets[0]
    refs = candidate_files(form.batch, form.doc.file_version_id, selection.drawings, customer="UAES")
    if not refs.items:
        return proof(form, [Violated(defect=SupplyDefect(point_id="document:图纸:", mode="missing", document="图纸"))], ("同批次没有图纸独立文件",))
    part = form.field_value(ctx, sheet, "零件号", selection.number)

    def own_site(aliases):
        cells = form.beside(ctx, sheet, aliases)
        return cell_site(form.tables, sheet, cells[0].row_index, cells[0].col_index) if len(cells) == 1 else None

    part_site = own_site(selection.number)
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

    relations: list[RelationCheckpoint] = []

    def mismatch(key, field, expected, actual, own, other, quote, *, criterion: RelationCriterion | None = None) -> Violated | Undetermined:
        pair = sites(own, other)
        point_id = occurrence(key, pair)
        if expected != actual and len(pair) == 2 and (pair[0].file_version_id, pair[0].locator) != (pair[1].file_version_id, pair[1].locator) and stated(expected, pair[0]) and stated(actual, pair[1]):
            if criterion is None:
                return Violated(
                    defect=ConflictDefect(
                        point_id=point_id, field=field, left_role="材料清单", right_role="候选图纸", left_value=expected, right_value=actual, left_source=pair[0], right_source=pair[1]
                    )
                )
            if pair[0].file_version_id == form.doc.file_version_id and criterion.comparison.matches(expected, actual) is False:
                check = criterion.checkpoint(point_id, field, left=Read(expected, pair[0]), right=Read(actual, pair[1]))
                relations.append(check)
                return Violated(defect=check.violation())
        return observed_defect(point_id=point_id, requirement=f"清单的{field}与同号图纸一致", observation=f"清单{field}“{expected}”，图纸“{actual}”", rule_quote=quote, sources=(own, other))

    same = [r for r in drawings if r["part"] == layout_id(part)]
    if not same:
        if unknown:
            return undecided(form, "drawing-identity-unread", "图纸类型与零件号", "尚不能确认图纸类型或本件零件号：" + "、".join(unknown) + lists + "。")
        if not drawings:
            return proof(form, [Violated(defect=SupplyDefect(point_id=f"document:图纸:{part}", mode="missing", document="图纸", part_number=part))], ("同批次没有图纸独立文件" + lists,))
        if part_site is None or part_site.file_version_id != form.doc.file_version_id or not part_number_in_excerpt(part, part_site.excerpt):
            return undecided(form, "drawing-list-number", "清单零件号", "未能在清单原件定位完整零件号，无法确认图纸是否属于本件。", sites(part_site))
        located: list[tuple[str, EvidenceSource]] = []
        unresolved: list[Undetermined] = []
        for index, r in enumerate(drawings):
            field = "part_number" if r.get("part_field") or r.get("part_number") else "number"
            anchor = r.get("sites", {}).get(field)
            if anchor is None or anchor.file_version_id == part_site.file_version_id or not part_number_in_excerpt(r["part"], anchor.excerpt):
                sources = (part_site, anchor) if anchor else (part_site,)
                unresolved.append(gap(f"drawing-part:{index}", "图纸零件号", f"{r['where']}的{r['part_basis']}未能在原件核实，无法确认是否属于本件。", sources))
            else:
                located.append((r["part"], anchor))
        if unresolved:
            return proof(form, unresolved)
        outcomes: list[Violated | Undetermined] = []
        for number, anchor in located:
            point_id = f"wrong-document:图纸:{part}:{anchor.file_version_id}:{anchor.locator.model_dump_json()}"
            outcomes.append(Violated(defect=SupplyDefect(point_id=point_id, mode="wrong_part", document="图纸", part_number=part, found_part_number=number, sources=(part_site, anchor))))
        details = "；".join(f"{r['where']} {r['part_basis']}“{r['part']}”" for r in drawings)
        return proof(form, outcomes, (f"零件号不一致：清单零件号“{part}”；{details}。没有同号图纸，未比较零件名称{lists}",))
    # Project and designation cannot obscure an already established wrong-number source.
    try:
        project = form.field_value(ctx, sheet, "UAES项目编号", selection.project)
    except ReadAbort as stop:
        if stop.status != Decision.UNABLE:
            raise
        project = ""  # an unread project is the round's project
    name = form.field_value(ctx, sheet, "零件名称", selection.name)
    if not name:
        return undecided(form, "drawing-name-unread", "清单零件名称", "已找到同号图纸，但清单的零件名称无法用于核对。")
    project_site, name_site = own_site(selection.project), own_site(selection.name)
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
                observed_defect(
                    point_id=occurrence("drawing-current", area),
                    requirement="同批提交本件在用的图纸",
                    observation=f"图纸标记为“{r['status']}”",
                    rule_quote=DRAWING_PROJECT,
                    sources=area or tuple(r.get("sites", {}).values()),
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
    outcomes = [mismatch("designation", "零件名称", name, r["name"], name_site, r.get("sites", {}).get("name"), DRAWING_FIELDS, criterion=selection.comparison) for r in usable]
    return proof(form, outcomes, (f"零件名称不一致：同项目、同号图纸名称“{names}”，清单名称“{name}”",), relation_checks=tuple(relations))


def _trace_part(label: str, fields: tuple[EvidenceSource, ...]) -> str | Undetermined | None:
    """A same-batch chart without a number field remains eligible. A disputed field cannot decide a pairing."""
    if not fields:
        return None
    numbers = {next(iter(labelled_number(field.excerpt)), None) if not placeholder(field.excerpt) else None for field in fields}
    if len(numbers) == 1 and None not in numbers:
        return numbers.pop()
    return gap(occurrence("trace-part", fields), f"{label}的零件号", f"{label}的零件号栏未能确定唯一件号，尚不能确认对应范围。", fields)


def process_trace(form: MaterialList, selection: ProcessTrace) -> ClauseProof:
    ctx = form.tables.scope
    typed = {item.audit_id for kind, items in form.batch.by_doc_type.items() if counterpart_kind_matches(kind, selection.charts, customer="UAES") for item in items}
    charts = [item for item in candidate_files(form.batch, form.doc.file_version_id, selection.charts, customer="UAES").items if item.audit_id in typed or not flow_text_absent(item)]
    if not charts:
        return proof(form, [NotApplicable(basis="同批次未提交过程流程图，本条不适用（不记作通过）", witnesses=tuple(form.tables.reads.sources))])
    own_fields = tuple(form.tables.cite(sheet, cell.row_index, cell.col_index) for sheet in form.lists(ctx) for cell in form.beside(ctx, sheet, selection.number))
    part = _trace_part("分供清单", own_fields)
    if isinstance(part, Undetermined):
        return proof(form, [part])
    outcomes: list[Violated | Undetermined] = []
    flows, others = [], []
    mismatched: list[tuple[Any, str, tuple[EvidenceSource, ...]]] = []
    identified: dict[str, tuple[EvidenceSource, ...]] = {}
    for item in charts:
        peer_fields = form.flow_parts(ctx, item)
        value = _trace_part(f"流程图《{original_name(item)}》", peer_fields)
        if isinstance(value, Undetermined):
            outcomes.append(value)
        elif part and value and value != part:
            others.append(f"《{original_name(item)}》零件号“{value}”")
            mismatched.append((item, value, peer_fields))
        else:
            flows.append(item)
            if value:
                identified[value] = peer_fields
    if not part and len(identified) > 1:
        area = tuple(site for group in identified.values() for site in group)
        outcomes.append(gap("trace-parts", "分供清单与流程图的归属", "同批流程图件号不同，清单未指明对应件号，不能跨件归并。", area))
        return proof(form, outcomes)
    if not flows:
        if outcomes:
            return proof(form, outcomes)
        own_site = next((s for s in own_fields if part and part_number_in_excerpt(part, s.excerpt)), own_fields[0] if own_fields else None)
        own_written = _written_part(part or "", own_site)
        for item, value, peer_fields in mismatched:
            peer_site = next((s for s in peer_fields if part_number_in_excerpt(value, s.excerpt)), peer_fields[0] if peer_fields else None)
            peer_version = version_of(item)
            if (
                part
                and own_site is not None
                and peer_site is not None
                and has_batch_part_consensus(form.batch, own_version=form.doc.file_version_id, own_part=part, peer_version=peer_version, peer_part=value, case_sensitive=True)
            ):
                candidate = SupplyDefect(
                    point_id=f"wrong-document:过程流程图:{part}:{peer_site.file_version_id}:{peer_site.locator.model_dump_json()}",
                    merge_scope="batch",
                    mode="wrong_part",
                    document="过程流程图",
                    part_number=part,
                    found_part_number=value,
                    checked_versions=(form.doc.file_version_id, peer_site.file_version_id),
                    sources=(own_site, peer_site),
                )
                if candidate.binds_part_pair(form.doc.file_version_id, {}):
                    outcomes.append(Violated(defect=candidate))
                    continue
            peer_written = _written_part(value, peer_site)
            outcomes.append(
                observed_conflict(
                    occurrence(f"flow-part-mismatch:{peer_version}", tuple(s for s in (own_site, peer_site) if s is not None)),
                    "零件号",
                    FLOW_PART_MISMATCH,
                    "分供清单与同批过程流程图的零件号（物料编号）一致",
                    f"分供清单零件号为“{own_written}”，过程流程图《{original_name(item)}》零件号为“{peer_written}”，属比对源错配",
                    ("分供清单", own_written, own_site),
                    ("过程流程图", peer_written, peer_site),
                    (*own_fields, *peer_fields),
                )
            )
        note = f"比对源错配：清单零件号“{part}”，同批次过程流程图{'；'.join(others)}，零件号不一致且无总成与子件或版本对应依据，请核对并统一文件零件号或换交匹配版本"
        return proof(form, outcomes, (note,))
    records, known = form.trace_records(ctx)
    if not records:
        return proof(form, [*outcomes, gap("trace-list-unread", "分供清单的材料或外协项", "未从分供清单的原件记录行取得材料或外协项名称，不能据此判不存在。")])
    nodes = [entry for item in flows for entry in form.flow_entries(ctx, item)]
    if not nodes:
        return proof(form, [*outcomes, gap("trace-flow-unread", "流程图节点", "流程图未读到可定位的节点；不能据此判不存在。")])
    missing_items, matched = [], []
    witnesses: list[EvidenceSource] = []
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
                    observed_defect(
                        point_id=occurrence(f"coverage:{entry.kind}:{entry.text}", both),
                        requirement=(f"分供清单中有与流程图原材料“{entry.text}”对应的记录" if entry.kind == "材料" else f"分供清单中有与流程图外协工序“{entry.text}”对应的记录"),
                        observation=missing_items[-1],
                        rule_quote=FLOW_COVERAGE,
                        sources=both or (entry.source, *form.list_scopes),
                    )
                )
            else:
                area = sites(entry.source)
                outcomes.append(gap(occurrence(f"pair:{entry.kind}:{entry.text}", area), "核对同一材料或外协项", f"{entry.where}“{entry.text}”未取得同一{entry.kind}的对应依据", area))
    if missing_items:
        return proof(form, outcomes)
    if outcomes or not matched:
        if not outcomes:
            outcomes.append(gap("trace-unconfirmed", "材料或外协项的双向对应", "没有取得任何逐项双向对应的依据"))
        return proof(form, outcomes, ("尚未能确认逐项双向对应，不能用泛称、相邻行或其他牌号补证",))
    return met(form, "分供清单与流程图的材料及外协项逐项双向对应：" + "；".join(matched[:6]) + "。", extra=tuple(witnesses))
