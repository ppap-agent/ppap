"""Special characteristic list: restrict the row set, require fields, and join like-for-like source records."""

import re
import unicodedata
from dataclasses import replace
from typing import Any

from audit.checker_lib.uaes.control_plan import _independent_name, _spec_key
from audit.checker_lib.uaes.identity import labelled_number, parts_in
from audit.checker_lib.uaes.resources.special_list import PART_NAME, PART_NUMBER
from audit.checker_lib.uaes.special_characteristics import (
    FORMATS,
    HEADER_FIELDS,
    LEVEL,
    NAMES,
    NO_PART_COLUMN,
    ORDINARY,
    PGQP1_LAYOUTS,
    FeatureList,
    described,
    embedded_graphics,
    filled,
    header_fields,
    labelled,
    mark_tokens,
    normalized,
    number_label,
    pair_keys,
    position_key,
    process_reference,
    read_feature_list,
    row_observations,
    self_declared_class,
)
from audit.checker_lib.uaes.tables import required_section, sheet_extent
from audit.checker_lib.uaes.visual import read_visual_fields
from audit.clauses import Verdict, clause, na, ng, unable
from audit.engine.rule_engine import Decision, GuardStop, Table
from audit.tools.batch import candidate_files, original_name
from audit.tools.compare import all_of, compact
from audit.tools.read import worksheets
from audit.tools.records import matching_indices, missing_fields
from audit.tools.rules import require
from audit.tools.visual import is_present
from documents.files.text_rows import scanned_pages


@clause("SCL:1", title="物料字段、表头字段与签署闭环", formats=FORMATS, read=read_feature_list)
def required_fields_and_marks(form: FeatureList) -> Verdict:
    ctx = form.tables.scope
    if ctx.workbook is None:
        return unable("PDF原件未能读出表格，表头与签署尚未读取，需人工复核。", None)
    # Header fields and signatures are checked once, whatever the rows of this part; the material fields per row
    # wait for the part filter.
    try:
        part, rows, scope = form.scoped(ctx)
        open_scope = ""
    except GuardStop as stop:
        if stop.decision != Decision.UNABLE:
            raise
        rows, scope, open_scope = [], "本件号未能确定", stop.message
    problems: list[str] = []
    # Material name and number: on every kept row ("产品名称/零件号"), or as labelled header fields.
    per_row = [(title, row, cols["零件"]) for title, row, cols in rows if "零件" in cols]
    if open_scope:
        pass
    elif per_row:
        for title, row, field in per_row:
            if number_label(row.ws.cell(row.section.header_row, field.header_col).value):
                # This dedicated column established the part, not its name. Verify the
                # name in a separate labelled field above this sheet's scoped rows.
                sheet = next(s for s in worksheets(ctx) if s.title == title)
                names = labelled(sheet, PART_NAME, last_row=row.section.header_row - 1)
                if not any(compact(value) for value in names):
                    problems.append(f"“{title}”缺物料名称字段或内容为空")
                continue
            text = unicodedata.normalize("NFKC", str(row.value("零件") or ""))
            name = text
            for identifier in parts_in(text):
                name = name.replace(identifier, "")
            if not parts_in(text) or not re.search(r"[一-鿿A-Za-z]{2,}", name):
                form.tables.cite(row.ws, row.row_index, row.columns["零件"].header_col)
                problems.append(f"“{title}”第{row.row_index}行产品名称/零件号“{text.strip()}”缺物料{'编号' if not parts_in(text) else '名称'}")
                break
    else:
        names = [value for sheet in worksheets(ctx) for value in labelled(sheet, PART_NAME) if compact(value)]
        numbers = [value for sheet in worksheets(ctx) for value in labelled(sheet, PART_NUMBER) if compact(value)]
        missing = [label for label, values in (("物料名称", names), ("物料编号", numbers)) if not values]
        if missing:
            problems.append(f"物料{'、'.join(missing)}字段不存在或内容为空")
    # Header fields: the rows above the characteristic rows, the table header included.
    sheets = Table(ctx).find_sheets("特殊特性清单", on_missing=Decision.IGNORE)
    if sheets:
        sheet = sheets[0]
        top = required_section(sheet, "特殊特性区").resolved.header_row
        _rows, columns = sheet_extent(sheet)
        named = {field for cell in sheet.scan_non_empty(row_min=1, row_max=top, col_min=1, col_max=columns) for field in header_fields(cell.value())}
        absent = [field for field in HEADER_FIELDS if field not in named]
        if absent:
            problems.append(f"表头（第1～{top}行）缺{'、'.join(absent)}字段")
    elif reason := form.unreadable():
        return unable(f"{reason}，表头与签署尚未读取，需人工复核。", None)
    if problems:
        return ng(f"{scope}。" + "；".join(problems) + "。" + ("（各行物料字段待本件号确定后核对）" if open_scope else ""), None)
    # Signatures: an Excel original without any picture can carry neither a handwritten signature nor a stamp.
    if embedded_graphics(form.doc.path) is False:
        material_basis = "各行物料字段待本件号确定后核对" if open_scope else "物料字段与表头字段齐全"
        return ng(f"{scope}。{material_basis}；原件没有任何图片，编制、审核、批准栏没有手写签字或电子签名图层，也没有印章，签署不闭环。", None)
    if open_scope:
        return unable(f"表头字段齐全；{open_scope}", None)
    fields = {
        "prepared": "供应商编制栏有手写签字（或电子手写签名图层），不是打印体姓名",
        "checked": "供应商审核栏有手写签字（或电子手写签名图层），不是打印体姓名",
        "approved": "供应商批准栏有手写签字（或电子手写签名图层），不是打印体姓名",
        "stamp": "签署区至少有一处印章（受控章或公章，含电子签章图层）",
    }
    observed, error = read_visual_fields(form.batch.by_audit_id[form.doc.file_version_id], fields, native=False)
    form.tables.reads.include(observed.sources)
    if error:
        return error
    signed = {key: is_present(observed.state(key), unreadable=None) for key in fields}
    closed = all_of(signed.values())
    signature = require(
        closed if observed.sources else False if closed is False else None,
        passed="已从完整原件核实：编制、审核、批准签字与印章",
        failed="原件确认不满足：" + "；".join(fields[key] for key, present in signed.items() if present is False),
        unknown="编制、审核、批准签字与印章尚未全部核实，需人工确认原件。",
    )
    return replace(signature, reason=f"{scope}；物料字段与表头字段齐全；签署：{signature.reason}")


@clause("SCL:2", title="四类列与行内必填", formats=FORMATS, read=read_feature_list)
def required_record_fields(form: FeatureList) -> Verdict:
    ctx = form.tables.scope
    sheets = Table(ctx).find_sheets("特殊特性清单", on_missing=Decision.IGNORE)
    if not sheets:
        if reason := form.unreadable():
            return unable(f"{reason}，尚不能确认特殊特性清单的四类列，需人工复核。", None)
        return ng("原件中未见编号/序号、特性名称、特性及公差、特性类型四类列表头，缺列不通过。", None)
    part, rows, scope = form.scoped(ctx)
    for sheet in sheets:
        if rows and sheet.title not in {title for title, _row, _columns in rows}:
            continue
        columns = required_section(sheet, "特殊特性区").columns(optional=("特性编号", *NAMES, "特性值", "特性类别"))
        missing = missing_fields(columns, {"编号/序号": ("特性编号",), "特性名称": NAMES, "特性及公差": ("特性值",), "特性类型/类别": ("特性类别",)})
        if missing:
            reminder = "；" + NO_PART_COLUMN.strip("（）") if NO_PART_COLUMN in scope else ""
            return ng(f"按本件号{part}过滤。特殊特性清单“{sheet.title}”缺少{'、'.join(missing)}列；按列结构判定，参与逐行必填判定0行（不表示表体无记录）{reminder}。", None)
    if not rows:
        return ng(f"{scope}：清单中没有本件号的特性行，应填内容缺失。", None)
    problems, ordinary, unresolved, exempt = [], [], [], []
    for title, row, columns in rows:
        name = next((str(row.value(column)).strip() for column in NAMES if filled(row, column, columns)), "")
        value = str(row.value("特性值")).strip() if filled(row, "特性值", columns) else ""
        mark = str(row.value("特性类别") or "").strip() if "特性类别" in columns else ""
        where = f"“{title}”第{row.row_index}行" + (f"（{name or value}）" if name or value else "")
        blank = [label for present, label in ((filled(row, "特性编号", columns), "编号/序号"), (bool(name), "特性名称"), (bool(value), "特性及公差")) if not present]
        if normalized(mark) in ORDINARY:
            if declared := self_declared_class(name):
                blank.append("特性类型/类别（名称自标类别" + declared + "）")
            elif not blank:
                exempt.append((row, columns, name, value))
        if blank:
            column = {"编号/序号": "特性编号", "特性及公差": "特性值"}.get(blank[0], "特性类别" if blank[0].startswith("特性类型") else next((c for c in NAMES if c in columns), None))
            if column in columns:
                form.tables.cite(row.ws, row.row_index, columns[column].header_col)
            problems.append(f"{where}{'、'.join(blank)}为空")
    wanted = {(_independent_name(name, value), _spec_key(value)) for _row, _columns, name, value in exempt}
    marked, pending = form.plan_marks(part, wanted) if not problems else ({}, set())
    for row, columns, name, value in exempt:
        key = (_independent_name(name, value), _spec_key(value))
        if key in marked:
            for field in (*NAMES, "特性值", "特性类别"):
                if field in columns:
                    form.tables.cite(row.ws, row.row_index, columns[field].header_col)
            problems.append(f"清单“{row.ws.title}”第{row.row_index}行“{name}”类别为空或“/”；{marked[key]}，不属于普通行豁免")
        elif key in pending or not process_reference(name):
            unresolved.append(f"第{row.row_index}行“{name}”")
        else:
            ordinary.append(f"第{row.row_index}行")
    note = f"；{('、'.join(ordinary[:5]))}为仅作过程参考的普通行，特性类别留空或“/”，按已按规填写计（留痕）" if ordinary else ""
    return require(
        False if problems else None if unresolved else True,
        passed=f"{scope}；四类列齐全，各行编号、特性名称、特性及公差、特性类别均已填写{note}。",
        failed=f"{scope}。" + "；".join(problems[:5]) + (f"等{len(problems)}行" if len(problems) > 5 else "") + "。",
        unknown=f"{scope}；控制计划的本件号、特性与分类未能完整对应，{'、'.join(unresolved[:5])}暂不能按普通行豁免。",
    )


@clause("SCL:3", title="特殊特性与图纸、PGQP1三方一致", formats=FORMATS, read=read_feature_list)
def reciprocal_coverage(form: FeatureList) -> Verdict:
    ctx = form.tables.scope
    # A complete batch containing neither required source has no comparison to perform,
    # independent of which rows of a mixed list would have been in scope.
    group = form.batch
    plans, drawings = form.peers("E12"), form.drawings()
    if not plans and not drawings:
        if not group or group.unavailable_files or any(not kind or normalized(kind) in {"unknown", "未知"} for kind in group.by_doc_type):
            return unable("本轮资料范围或文件类型未核全，不能确认未提交图纸与PGQP1。", None)
        if candidate_files(form.batch, form.doc.file_version_id, ("图纸", "drawing", "PGQP1", "采购件质量计划"), customer="UAES").items:
            return unable("有未归类或待核实的比对来源，不能确认未提交图纸与PGQP1。", None)
        # Neither source submitted, and a list mixing several part numbers whose own part the submitted originals cannot
        # settle: the clause fails, not "不适用" (revision 6 判定细则).
        if len(listed := form.identity_sets(ctx)[0] | form.header_parts(ctx)) > 1 and form.own_part(ctx)[0] is None:
            if reason := form.unreadable():
                return unable(f"{reason}，尚不能确定混装清单的本件号，需人工复核。", None)
            files: dict[str, list[str]] = {}
            for name, numbers in sorted(form.stated_parts().items()):
                for number in numbers:
                    files.setdefault(number, []).append(name)
            written = "；".join(f"{number}见《{'》《'.join(names[:3])}》{f'等{len(names)}份' if len(names) > 3 else ''}" for number, names in sorted(files.items())) or "同批其他文件没有写明零件号"
            return ng(
                f"比对源错配：同批次未提交图纸与PGQP1，特殊特性清单为多件号混装（各行件号{'、'.join(sorted(listed))}）；同批各文件所写零件号：{written}。"
                "所交资料不能确定本件号，本条不通过。请确定本次送审的零件号并使各文件一致，提交该零件号的图纸和PGQP1。",
                None,
            )
        return na("同批次未提交图纸与PGQP1，无跨表比对对象，本条不适用；未按全表统计，缺件只在包级计一次。", None)
    if form.own_part(ctx)[0] is None:
        listed, peers, labels, unread = form.identity_sets(ctx)
        # A list mixing several part numbers whose own part the submitted originals cannot settle is a comparison
        # source mismatch, and the clause fails (revision 6), whatever the references state.
        if len(listed | form.header_parts(ctx)) > 1 and (plans or peers or unread):
            if stated := form.batch_parts():
                labels.append(f"同批其他提交文件写明的零件号{'、'.join(sorted(stated))}")
            if unread:
                labels.append("另有比对文件的件号未能读出")
            return ng(
                f"比对源错配：特殊特性清单为多件号混装（各行件号{'、'.join(sorted(listed)) or '未读'}），"
                + ("；".join(labels) or "同批其他文件没有写明本件号")
                + "。所交资料不能确定本件号，不逐格比对。请统一本批各文件写的零件号，使本件号能够确定，并提交零件号一致的PGQP1和图纸。",
                None,
            )
        # Whichever listed number is this part, a resolved reference of another number, or two resolved references
        # of different numbers, prove the mismatch; with every reference resolved, one number outside the list does too.
        if peers and (len(peers) > 1 or not peers <= listed) and (not unread or len(peers) > 1 or not peers & listed):
            if stated := form.batch_parts():
                labels.append(f"同批其他提交文件写明的零件号{'、'.join(sorted(stated))}")
            return ng(
                f"比对源错配：特殊特性清单各行件号{'、'.join(sorted(listed)) or '未读'}，{'；'.join(labels)}。各文件所写件号不能确定同一本件号，不逐格比对异号源。请提交零件号一致的PGQP1和图纸。", None
            )
    part, rows, scope = form.scoped(ctx)
    failures: list[Any]
    pending, notes, failures, sources = [], [], [], []
    same_plans, same_drawings, mismatched, possible_draw = 0, 0, [], False
    for plan in plans:
        if scanned_pages(form.tables.readable_path(plan)):
            pending.append(f"PGQP1“{original_name(plan)}”含扫描页，未证明全表已阅")
        with form.tables.reading(plan, PGQP1_LAYOUTS, ("PGQP1",)):
            sheets = Table(ctx).find_sheets("PGQP1", on_missing=Decision.IGNORE)
            if not sheets:
                pending.append(f"已提交PGQP1“{original_name(plan)}”，未定位PGQP1页签")
            for sheet in sheets:
                numbers = set().union(*(labelled_number(v) for v in labelled(sheet, ("Part No/零件号",))))
                label = f"PGQP1“{original_name(plan)}”"
                if len(numbers) != 1:
                    pending.append(f"{label}本件号未核实（读到{'、'.join(sorted(numbers)) or '空'}）")
                elif part not in numbers:
                    mismatched.append(f"{label}表头件号{next(iter(numbers))}")
                else:
                    same_plans += 1
                    try:
                        data, gaps = form.pgqp_rows(ctx, sheet, plan)
                    except GuardStop as stop:
                        if stop.decision == Decision.ERR:
                            raise
                        data, gaps = [], [f"{label}特性区未定位：{stop.message}"]
                    sources.append(("PGQP1", data))
                    pending.extend(gaps)
        if gap := form.tables.coverage_gap(plan):
            pending.append(gap)
    for source, typed in drawings:
        label = f"“{original_name(source)}”"
        try:
            kind, numbers, basis = form.drawing_identity(source, typed)
        except GuardStop as stop:
            if stop.decision == Decision.ERR:
                raise
            kind, numbers, basis = "open", set(), stop.message
        if kind == "other":
            continue
        possible_draw = True
        if kind == "open" or len(numbers) != 1:
            pending.append(f"{label}的图纸身份或本件零件号未核实（{basis}），不作已缺件/已错配")
        elif part not in numbers:
            mismatched.append(f"图纸{label}{basis}{next(iter(numbers))}")
        else:
            same_drawings += 1
            data, gaps = form.drawing_marks(source)
            sources.append(("图纸", data))
            pending.extend(gaps)
    if not plans and not possible_draw:
        return na(f"{scope}。同批次未提交图纸与PGQP1，本条不适用，不记作通过，缺件只在包级计一次。", None)
    if mismatched:
        # A comparison source of another number is a source mismatch: the clause fails (revision 6).
        failures.append(f"比对源错配：{'；'.join(mismatched)}，与本件号{part}不同，未逐格比较；请提交零件号一致的PGQP1和图纸")
    if not plans:
        notes.append("同批次未提交PGQP1，以已确认同号的图纸为唯一基准")
    if plans and not possible_draw:
        notes.append("同批次未提交图纸，以PGQP1为唯一基准")
    list_gap = form.unreadable()
    if not list_gap and not rows:
        sheets = Table(ctx).find_sheets("特殊特性清单", on_missing=Decision.IGNORE)
        if not sheets or not all(required_section(sheet, "特殊特性区").columns(optional=("特性名称", "过程特性名称", "特性值", "特性类别")) for sheet in sheets):
            list_gap = "未定位清单特性行范围"
    if list_gap:
        pending.append(list_gap)
    items, cells = row_observations(rows)
    active = {i for i, f in enumerate(items) if normalized(f.mark) not in ORDINARY}
    # A process characteristic row the list marks itself, which neither the drawing nor PGQP1 has, takes no part in
    # the coverage comparison (revision 6); only a row named in the list's process column is known to be one.
    process_rows = {i for i, (_title, row, columns) in enumerate(rows) if filled(row, NAMES[1], columns) and not filled(row, NAMES[0], columns)}
    # If extraction was incomplete, no absence claim in the reverse direction. A positive independent
    # mismatch or a completely reviewed, unpairable source item is still reportable.
    covered = set()
    for _kind, data in sources:
        this_source = set()
        for j, feature in enumerate(data):
            matches = matching_indices(feature, items, key=pair_keys, tie_break=position_key)
            if not matches:
                message = described(feature) + "：清单未找到名称＋完整规格公差对应行"
                if not feature.name or not feature.spec:
                    message = described(feature) + "：已读标记缺独立名称或规格公差，不能配对，按缺项"
                (pending if list_gap else failures).append(message)
                continue
            i = matches[0]
            if len(matches) != 1 or matching_indices(items[i], data, key=pair_keys, tie_break=position_key) != [j]:
                pending.append(described(feature) + "：两键仍多解，图纸区域/工序位置未能唯一定位，不以类别选择对应行")
                continue
            this_source.add(i)
            f = items[i]
            for place in cells[i]:
                form.tables.cite(*place)
            if len(notes) < 3:
                notes.append(f"{feature.where}（{feature.position or '未列区域'}）↔清单{f.where}：{f.name} / {f.spec}")
            if {LEVEL.get(token, token) for token in mark_tokens(feature.mark)} != {LEVEL.get(token, token) for token in mark_tokens(f.mark)}:
                failures.append(f"{described(feature)} 与清单{described(f)}按完整公差＋特性名配对，类别符号不同")
            elif normalized(feature.mark) != normalized(f.mark):
                notes.append(f"{feature.where}与{f.where}符号写法“{feature.mark}”/“{f.mark}”同级")
        covered.update(this_source)
    # A list item needs a counterpart in the drawing or PGQP1, not in both: an item the drawing and the list have but
    # PGQP1 lacks (or the reverse) is compared only between the originals that have it (revision 6).
    for i in sorted(active - covered - process_rows):
        message = f"清单{described(items[i])}：同号对端未找到两键配对"
        if not sources or pending:
            pending.append(message + "，对端尚未核全，未认定原件缺项")
        else:
            failures.append(message + "，按缺项不通过")
    if skipped := sorted(active & process_rows - covered):
        notes.insert(0, f"清单自标特殊特性的过程特性行{'、'.join(items[i].where for i in skipped[:3])}在图纸和PGQP1中都没有，不参加覆盖比较")
    summary = f"{scope}。按完整公差＋独立特性名双向配对，多解再核区域/工序位置；同号图纸{same_drawings}份、PGQP1 {same_plans}份。"
    if notes:
        summary += "；".join(notes[:3]) + "。"
    return require(
        False if failures else None if pending else True,
        passed=summary + f"清单{len(active)}项与已读对端双向覆盖，类别符号一致。",
        failed=summary + "；".join(failures[:5]) + "。" + (f"另有{len(pending)}处未核定，不作为缺陷。" if pending else ""),
        unknown=summary + "；".join(pending[:5]) + "，需人工复核。",
    )
