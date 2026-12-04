"""UAES control-plan clauses. The leaf selects original fields and composes the comparisons."""

from __future__ import annotations

import re
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, NamedTuple

from audit.checker_lib.uaes.control_plan import (
    _APPLICATION_PROMPT,
    _AUDIT_PROMPT,
    _ORDER_PROMPT,
    _PFD,
    _PFMEA,
    _PGQP1,
    _PLACEHOLDERS,
    _STAGES,
    FORMATS,
    ApplicationReading,
    AuditItem,
    AuditReading,
    DrawingFeature,
    OrderReading,
    PlanFacts,
    PlanRow,
    _asserted_term,
    _cjk,
    _date,
    _dimension,
    _fold,
    _independent_name,
    _key,
    _manual_only,
    _manufacturing,
    _marks,
    _plan_stage,
    _read_rows,
    _row_fields,
    _sampling,
    _spec_key,
    _spec_like,
    _stage,
    _text,
    _tolerance,
    _without_documents,
    read_plan,
)
from audit.checker_lib.uaes.identity import other_project
from audit.checker_lib.uaes.resources import control_plan, flowchart_counterpart, pfmea_counterpart, pgqp1
from audit.checker_lib.uaes.tables import sheet_extent
from audit.checker_lib.uaes.visual import controlled_stamp
from audit.clauses import UnreadableOriginal, Verdict, VerdictStatus, clause, ng, ok, read_failure, unable
from audit.engine.rule_engine import Decision, GuardStop, Table
from audit.tools.batch import candidate_files, original_name
from audit.tools.compare import all_of, any_of, compact, same_unique
from audit.tools.quantity_ir import same_spec_text
from audit.tools.relations import matching_rows
from audit.tools.rules import require, rule_all

COUNTERPARTS = {
    _PFD: ("过程流程图", flowchart_counterpart),
    _PFMEA: ("PFMEA", pfmea_counterpart),
    _PGQP1: ("采购件质量计划", pgqp1),
}


NAMES = ("CP产品特性", "CP过程特性")
SPECIFICATION = "CP规格公差"
CHARACTERISTIC_FIELDS = (*NAMES, SPECIFICATION)
CAPABILITY = ("spc", "控制图", "cpk", "ppk", "x-r", "x̄-r", "xbar", "均值极差", "单值移动极差", "i-mr")
CARRIERS = ("批次号", "批号", "炉号", "序列号", "流水号", "条码", "条形码", "二维码", "流转卡", "随工单", "lotno", "lotnumber", "batchno", "batchnumber", "serialno", "serialnumber")
NO_CPK = {"无", "/", "不要求", "无需", "否", "n/a", "na", "no", "notrequired"}
NO_DEVICE_FILLS = ("/", "n/a", "na")
MARK_HEADINGS = {"特性类型", "特殊特性", "特殊特性分类", "特殊特性特性类型", "特性类型特殊特性"}


def feature_match(row: PlanRow, name: str, spec: str) -> bool | None:
    """Independent name and complete specification in one permitted row. Never match a numeric substring."""
    key = _independent_name(name, spec)
    if not key or not _fold(spec):
        return None
    values = [PlanFacts.spanned(row, col).strip() for col in CHARACTERISTIC_FIELDS]
    anchors = False
    candidates = []
    for value in values:
        # Split a written parenthesis independently of the expected value;
        # otherwise a conflicting actual tolerance can masquerade as a new name.
        inline = re.fullmatch(r"(.+?)[（(]([^()（）]+)[）)]", value)
        if inline and _spec_like(inline[2]):
            if _independent_name(inline[1]) == key:
                anchors = True
                candidates.append(inline[2])
        elif _independent_name(value, spec) == key:
            anchors = True
            if value.endswith(spec.strip()):
                candidates.append(spec)

    if not anchors:
        return False
    for column, value in zip(CHARACTERISTIC_FIELDS, values, strict=True):
        if value and (column == SPECIFICATION or _spec_like(value)) and not _independent_name(value):
            candidates.append(value)
        elif column == SPECIFICATION and value and _independent_name(value, spec) != key:
            candidates.append(value)
    if not candidates:
        return None

    def equal(value):
        if value.strip() == spec.strip():
            return True
        if _spec_like(spec) or _spec_like(value):
            return same_spec_text(value, spec)
        return False

    comparisons = {equal(candidate) for candidate in candidates}
    return comparisons.pop() if len(comparisons) == 1 else None


def drawing_rows(rows: list[PlanRow], feature: DrawingFeature, *, unique: bool) -> list[PlanRow] | None:
    """Unknown or ambiguous operands cannot disprove a match across the permitted roles."""
    if not _independent_name(feature.name, feature.specification) or not _fold(feature.specification):
        return None
    compared = [(row, feature_match(row, feature.name, feature.specification)) for row in rows]
    present = [row for row, same in compared if same is True]
    if (unique or not present) and any(same is None for _, same in compared):
        return None
    return present


@clause("CP:1", title="逐工序核对独立的生产资源列", formats=FORMATS, read=read_plan)
def clause_1(read: PlanFacts) -> Verdict:
    scope = read.scope
    sheets = read.plan_sheets(scope)
    rows = read.plan(scope)
    # Determine actual, distinct column positions; the two alternatives cannot share evidence.
    roles = ("CP设备工装", "CP生产资源信息")
    aliases = tuple(frozenset(scope.resource.columns[role].aliases) for role in roles)
    alternatives: dict[int, list[tuple[str, str]]] = {way: [] for way in range(len(aliases))}
    witnessed: dict[int, list[tuple[Any, int, int]]] = {way: [] for way in alternatives}
    count = 0
    unread_sheets = []
    for sheet in sheets:
        section = read.section(sheet, "控制计划区")
        header = section.resolved.header_row
        columns = section.columns("工序名称", optional=("CP工序号", "评价测量技术"))
        op_col = columns["工序名称"].header_col
        width = sheet_extent(sheet)[1]
        resource_cols: list[set[int]] = [set(), set()]
        for cell in sheet.scan_non_empty(row_min=max(1, header - 3), row_max=header + 2, col_min=1, col_max=width):
            for way, labels in enumerate(aliases):
                if _cjk(str(cell.value())) in labels:
                    resource_cols[way].add(cell.col_index)
                    break
        resource_cols[1] -= resource_cols[0]
        masters = {}
        last = None
        for row in (r for r in rows if r.sheet is not None and r.sheet.ws is sheet.ws):
            key = (row.step, row.operation)
            if row.operation and key != last:
                merge = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row.row, op_col)
                idx = merge.min_row if merge else row.row
                if _fold(sheet.ws.cell(idx, op_col).value) == _fold(row.operation):
                    masters[idx] = row.operation
                    last = key
        # A numbered operation with no evaluation-method value can be absent from plan()'s
        # characteristic rows altogether. The written operation still falls under CP:1.
        if step := columns.get("CP工序号"):
            for idx in range(max(col.data_start_row for col in columns.values()), sheet_extent(sheet)[0] + 1):
                number = sheet.ws.cell(idx, step.header_col).value
                name = sheet.ws.cell(idx, op_col).value
                if name and number is not None and re.match(r"^(?:op\s*)?\d+(?:[.\-\s]|$)", str(number).strip(), re.I):
                    masters[idx] = str(name).strip()
        if not masters:
            reason = f"控制计划“{sheet.title}”未能定位工序主行，不能按空范围通过"
            unread_sheets.append(reason)
            for findings in alternatives.values():
                findings.append(("UNABLE", reason))
            continue
        count += len(masters)
        for way, cols in enumerate(resource_cols):
            if len(cols) != 1:
                alternatives[way].append(("UNABLE" if len(cols) > 1 else "NG", f"“{sheet.title}”未能唯一定位该类生产资源列" if cols else f"“{sheet.title}”无该类生产资源列"))
                continue
            col = next(iter(cols))
            for idx, name in masters.items():
                merge = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, idx, col)
                cell = sheet.ws.cell(merge.min_row, merge.min_col) if merge else sheet.ws.cell(idx, col)
                value = _fold(cell.value)

                filled = any_of((value not in _PLACEHOLDERS, all_of((value in NO_DEVICE_FILLS, _manual_only(name)))))
                if filled is True:
                    witnessed[way].append((sheet, idx, col))
                    continue
                read.cite(sheet, idx, col)
                status = "UNABLE" if filled is None or (not value and read._resource_graphic(sheet, idx, col)) else "NG"
                alternatives[way].append((status, f"“{sheet.title}”{cell.coordinate}工序“{' '.join(name.split())}”生产资源为“{cell.value or '空'}”"))
    accepted = next((way for way, problems in alternatives.items() if not problems), None)
    if accepted is not None:
        for evidence in witnessed[accepted][:10]:
            read.cite(*evidence)
        return Verdict("PASS", f"已在同一类独立生产资源列逐一核对{count}个工序主行，均已填写生产资源或合规的手工作业标记。", None)
    satisfied = any_of(all_of(False if status == "NG" else None for status, _ in problems) for problems in alternatives.values())
    if satisfied is None and unread_sheets:
        # Without a full counterexample for each allowed form of the plan, an unread sheet still prevents NG.
        return unable("；".join(unread_sheets) + "。", None)
    reasons = []
    for way, problems in alternatives.items():
        confirmed = [reason for status, reason in problems if status == "NG"]
        why = "、".join(confirmed[:5]) if confirmed else problems[0][1] + "（工序是否可豁免、位置或图形需人工核实）"
        reasons.append(f"方式{way + 1}：{why}")
    detail = "；".join(reasons + unread_sheets) + "。"
    return require(satisfied, passed=detail, failed=detail, unknown=detail)


@clause("CP:2", title="同环节逐行核对追溯与实际取用顺序", formats=FORMATS, read=read_plan)
def clause_2(read: PlanFacts) -> Verdict:
    scope = read.scope
    rows = read.plan(scope)
    if not read.plan_column(scope, "CP规格公差"):
        if any("规格" in text or "规范" in text or "公差" in text for text in read.header_texts(scope)):
            return unable("控制计划表头有规格/公差字样，但检查程序未能定位“产品/过程规格/公差”列，需人工复核。", None)
        return Verdict("NG", "控制计划没有“产品/过程规格/公差”列，追溯标识无处写明。", None)
    problems: list[str] = []
    unknown: list[str] = []
    notes: list[str] = []
    pending = []

    for stage, _ in _STAGES:
        mine: list[PlanRow] = []
        possible: list[PlanRow] = []
        for row in rows:
            stages = {_stage(name) for name in row.owners()}
            if stage in stages:
                (mine if len(stages) == 1 else possible).append(row)
        if not mine:
            (unknown if possible else problems).append(f"未能确认{stage}环节行" if possible else f"缺少{stage}环节")
            continue
        specifications = [(row, _fold(read.spanned(row, SPECIFICATION))) for row in mine]
        if possible:
            unknown.append(f"{stage}另有行不能确定归属，未能确认每行均符要求")
        for row, spec in specifications:
            where = read.at(row, SPECIFICATION)
            carrier = _asserted_term(spec, CARRIERS)
            if carrier is True:
                notes.append(f"{stage}追溯标识：{where}")
            else:
                (unknown if carrier is None or read.graphic_in_blank([row], SPECIFICATION) else problems).append(f"{stage}{where}规格/公差列未读到明确的追溯标识载体")
        if stage != "进料":
            for row in mine:
                fields = _row_fields(row)
                # Operation and step establish the scope but can themselves contain instructions. Retain
                # written words, not numeric-only entries that cannot express an ordering requirement.
                fields = {k: v for k, v in fields.items() if any(c.isalpha() for c in v[0])}
                plain = {k: v for k, v in fields.items() if k not in ("工序名称", "CP工序号") and _fold(v[0]) not in CARRIERS}
                keys = {k for k, v in plain.items() if k in ("CP规格公差", "CP控制方法") and _fold(v[0]) in ("先进先出", "先入先出", "fifo")}
                if keys and set(plain) == keys and _fold(row.operation) in dict(_STAGES)[stage]:
                    for k in keys:
                        text, r, c = fields[k]
                        read.cite(row.sheet, r, c)
                        notes.append(f"{stage}{row.where}「{text}」")
                else:
                    pending.append((stage, row, fields))
    if problems:
        return Verdict("NG", "；".join(problems + unknown + notes) + "。", None)
    readings = _read_rows("cp_fifo_order", [_text(f) for _, _, f in pending], _ORDER_PROMPT, OrderReading)
    for (stage, row, fields), facts in zip(pending, readings, strict=True):
        if facts is None:
            unknown.append(f"{stage}{row.where}取用顺序未能完整读取")
            continue
        kinds = {fact.kind for fact in facts}
        for fact in facts:
            if fact.kind in ("oldest_first", "different_order"):
                _, r, c = fields[fact.source]
                read.cite(row.sheet, r, c)
                notes.append(f"{stage}{row.where}「{fact.quote}」")
        if "unknown" in kinds or {"oldest_first", "different_order"} <= kinds:
            unknown.append(f"{stage}{row.where}现行取用顺序不明确")
        elif "oldest_first" not in kinds:
            graphics = any(read._resource_graphic(row.sheet, row.row, col) for col in row.columns.values())
            (unknown if graphics else problems).append(f"{stage}{row.where}未确认先入批次先领/先发的现行要求")
    condition = all_of((not problems, None if unknown else True))
    detail = "；".join(problems + unknown + notes) + "。"
    return require(condition, passed=detail, failed=detail, unknown=detail)


@clause("CP:3", title="量产SOP类型及真实受控章", formats=FORMATS, read=read_plan)
def clause_3(read: PlanFacts) -> Verdict:
    scope = read.scope
    checked, unseen, where = read.plan_type(scope)
    # A PDF is read through converted tables, whose sheet and cell names are not the user's.
    at = "" if str(read.doc.path).lower().endswith(".pdf") else f"（{where}）"
    if not where:
        return unable("控制计划未能读出类型选项（样件/试生产/量产）的勾选，尚不能确认是否为量产/SOP控制计划，需人工复核。", None)
    if len(checked) != 1:
        written = "、".join(" ".join(text.split()) for text in checked) or "无"
        return unable(f"控制计划类型选项{at}没有唯一的勾选（勾选：{written}），尚不能确认类型，需人工复核。", None)
    written = " ".join(checked[0].split())
    production = require(
        _plan_stage(checked[0]) == "production",
        passed=f"控制计划类型为“{written.split('(')[0]}”{at}",
        failed=f"控制计划类型为“{written}”{at}，不是量产/SOP。",
        unknown=f"未能确认控制计划类型{at}，需人工复核。",
    )
    if production.status != "PASS":
        return unable(f"类型字段{at}写有“{written}”，但另有类型值或选项无法确定，不能认定唯一类型。", None) if unseen else production
    absent = read.pdf_without_stamp()
    mark = ng(absent, None) if absent else controlled_stamp(read.doc, read.target, read.facts.reads, unreadable_fails=False)
    if mark.status in {"UNABLE", "ERR"}:
        return mark
    # A known absent stamp is a defect even if another selection could not be observed.
    unique_selection = None if unseen else True
    condition = all_of((unique_selection, mark.status == "PASS"))
    reason = f"{production.reason}；{mark.reason}"
    pending = f"控制计划类型为“{checked[0]}”，但选项“{unseen[0]}”的勾选框在原件中不可读{at}，尚不能确认唯一为量产；{mark.reason}" if unseen else ""
    return require(condition, passed=reason, failed=reason, unknown=pending)


@clause("CP:4", title="特性类型列实际特性标记", formats=FORMATS, read=read_plan)
def clause_4(read: PlanFacts) -> Verdict:
    scope = read.scope
    role = "CP特殊特性"
    sheets = read.plan_sheets(scope)
    columns = [read.section(sheet, "控制计划区") for sheet in sheets]
    for section in columns:
        heading = read.heading_at(section, role)
        if heading is None:
            continue
        # Only the Chinese wording names the column: the English gloss, slashes and line breaks do not.
        if _cjk(heading) not in MARK_HEADINGS:
            return unable(f"控制计划的特性标记列名为“{' '.join(heading.split())}”，与条文的“特性类型”“特殊特性”相近但未登记，按条文交人工确认，不直接当作该列已具备。", None)
    rows = read.plan(scope)
    if not any(role in section.columns(optional=(role,)) for section in columns):
        heads = read.header_texts(scope)
        close = any(word in text.replace("/", "") for text in heads for word in ("特殊特性", "特性类型", "特性分类", "特性类别"))
        return require(
            None if close else False,
            passed="",
            failed="控制计划表头没有“特性类型”或“特殊特性”列。",
            unknown="控制计划表头有特殊特性/特性类型字样，但检查程序未能定位该列，需人工复核。",
        )
    # “/” only says nothing is filled in: it is no mark (CP:4 修订 6).
    marked = [row for row in rows if compact(row.cells.get(role)) not in _PLACEHOLDERS]
    slashed = [row for row in rows if compact(row.cells.get(role)) == "/"]
    # A mark drawn as a symbol picture or strokes converts to an empty cell, never to a written “/”.
    graphic = read.graphic_in_blank([row for row in rows if not compact(row.cells.get(role))], role) if not marked else None
    examples = "、".join(f"{read.at(row, role)}“{row.cells[role]}”" for row in marked[:3])
    only_slash = f"（其中{len(slashed)}行只填“/”，“/”不算特性标记）" if slashed else ""
    return require(
        True if marked else None if graphic else False,
        passed=f"控制计划“特性类型/特殊特性”列有{len(marked)}行写有特性标记，如{examples}。",
        failed=f"控制计划“特性类型/特殊特性”列在全部{len(rows)}个特性行中均没有特性标记{only_slash}，请在该列为特殊特性行填写特性标记。",
        unknown=f"控制计划{graphic}特性类型格内有图形或无法对应原页位置，检查程序未能读取标记，需人工复核。",
    )


@clause("CP:5", title="跑道尺寸过程能力控制", formats=FORMATS, read=read_plan)
def clause_5(read: PlanFacts) -> Verdict:
    scope = read.scope
    rows = read.plan(scope)

    def filled(row: PlanRow, *names: str) -> bool:
        return any(compact(read.spanned(row, name)) not in _PLACEHOLDERS for name in names)

    def temperature(row: PlanRow) -> bool:
        # 修订 6: a temperature is not a dimension, whatever its specification looks like.
        return "温度" in compact(read.spanned(row, *NAMES))

    def dimension(row: PlanRow) -> bool:
        return not temperature(row) and _dimension(read.spanned(row, *CHARACTERISTIC_FIELDS))

    def capability(row: PlanRow) -> bool | None:
        def asserted(text: str) -> bool | None:
            # An X-ray inspection is no X-R chart; a closing bracket ends the frequency it qualifies
            # (“首件/巡检（1次/4H）SPC控制”), so the requirement after it is read as its own phrase.
            text = re.sub(r"x\s*[-‐]?\s*ray", " ", text, flags=re.I)
            return _asserted_term(re.sub(r"[）)](?=\S)", "，", text), CAPABILITY)

        return any_of(asserted(read.spanned(row, role)) for role in ("评价测量技术", "CP频率", "CP控制方法"))

    def marked(row: PlanRow) -> bool:
        if filled(row, "CP特殊特性"):
            return True
        return bool(row.sheet is not None and "CP特殊特性" in row.columns and read._resource_graphic(row.sheet, row.row, row.columns["CP特殊特性"]))

    # 修订 6: a temperature row marked special, with a quantitative specification but no capability control, is a reminder.
    warm = [row for row in rows if temperature(row) and _spec_like(read.spanned(row, "CP规格公差")) and any(_manufacturing(name) for name in row.owners()) and capability(row) is False and marked(row)]
    reminder = (
        "提示：特性为温度的行不算跑道尺寸行，但"
        + "、".join(f"{read.at(row, *NAMES, 'CP特殊特性', 'CP规格公差')}“{read.spanned(row, *NAMES).strip()}”（{read.spanned(row, 'CP规格公差').strip()}）" for row in warm[:5])
        + "标了特殊特性、写了定量规格而没写过程能力管控要求，请供应商核实是否需要补充SPC等过程能力管控。"
        if warm
        else ""
    )

    def with_reminder(verdict: Verdict) -> Verdict:
        return replace(verdict, reason=verdict.reason + reminder) if reminder else verdict

    def identified(row: PlanRow) -> bool | None:
        return all_of(
            (
                filled(row, "CP产品特性", "CP过程特性"),
                filled(row, "CP特殊特性"),
                filled(row, "CP规格公差"),
                dimension(row),
                any_of(_manufacturing(name) for name in row.owners()),
            )
        )

    states = [(row, identified(row)) for row in rows]
    racetracks = [row for row, state in states if state is True]
    if not racetracks:
        undecided = [row for row, state in states if state is None]
        if undecided:
            return unable(f"{read.at(undecided[0], '工序名称')}等{len(undecided)}个标有特殊特性的尺寸行未能确定所属工序，检查程序不能判断是否为跑道尺寸行。", None)
        if not rows or read.graphic_in_blank(rows, "CP规格公差") or read.graphic_in_blank(rows, "CP产品特性") or read.graphic_in_blank(rows, "CP过程特性"):
            return Verdict("UNABLE", "控制计划的特性或规格栏未能完整读取，不能据此认定该零件没有定量尺寸特性。", None)
        # 修订 6 (literal identification): a row whose characteristic name is blank is no race-track row. It stays a reminder.
        incomplete = [
            row
            for row in rows
            if not read.spanned(row, *NAMES).strip()
            and _spec_like(read.spanned(row, "CP规格公差"))
            and not temperature(row)
            and compact(read.spanned(row, "CP特殊特性")) not in _PLACEHOLDERS
            and any(_manufacturing(op) for op in row.owners())
        ]
        hint = "提示：请供应商在控制计划或提交说明中书面确认该零件没有定量尺寸特性。"
        if incomplete:
            examples = "、".join(f"{read.at(row, 'CP特殊特性', 'CP规格公差')}“{' '.join(read.spanned(row, 'CP规格公差').split())}”" for row in incomplete[:3])
            hint = (
                f"提示：{len(incomplete)}个加工/制造行标有特殊特性、规格有数值，但“产品/过程特性”栏为空（如{examples}），"
                "这些行不算跑道尺寸行；请供应商在控制计划补写特性名称，或在提交说明中书面确认该零件没有定量尺寸特性。"
            )
        return with_reminder(Verdict("NA", f"不适用：逐行核查控制计划，未发现加工/制造工序中“产品/过程特性”“特殊特性”“规格/公差”三列均有内容的定量尺寸行，本条不适用。{hint}", None))
    # The terms are conjunctive with applicability, but any accepted method suffices on a row.
    methods = [(row, capability(row)) for row in racetracks]
    lacking = [row for row, state in methods if state is False]
    ambiguous = [row for row, state in methods if state is None]
    if not lacking and ambiguous:
        return with_reminder(unable(f"{read.at(ambiguous[0], '评价测量技术', 'CP频率', 'CP控制方法')}提到能力控制，但未能确认是当前执行的管控要求。", None))
    if not lacking:
        return with_reminder(Verdict("PASS", f"控制计划加工/制造工序的{len(racetracks)}个跑道尺寸行，评价测量技术/频率/控制方法均写明SPC、控制图或Cpk/Ppk管控。", None))
    # An unreadable cell or an unresolved operation changes the judgment of its own row only.
    certain = [row for row in lacking if all(_manufacturing(name) for name in row.owners())]
    if not certain:
        return with_reminder(unable(f"缺少过程能力管控的尺寸行（{read.at(lacking[0], 'CP控制方法')}等）位于加工/制造工序与检验等工序之间且原件没有分隔线，检查程序不能确定其归属，需人工复核。", None))
    control_roles = ("评价测量技术", "CP频率", "CP控制方法")
    verified: list[str] = []
    opened: list[str] = []
    for row in certain:
        try:
            obstruction = next(((where, role) for role in control_roles if (where := read.graphic_in_blank([row], role))), None)
            if obstruction:
                where, role = obstruction
                label = {"评价测量技术": "评价测量技术", "CP频率": "频率", "CP控制方法": "控制方法"}[role]
                opened.append(f"控制计划{where}{label}格内有图形或无法对应原页位置，检查程序未能读取，需人工复核。")
                continue
            where = read.at(row, *control_roles, *CHARACTERISTIC_FIELDS)
        except GuardStop as stop:
            if stop.decision != Decision.UNABLE:
                raise
            opened.append(stop.message)
            continue
        verified.append(f"{where}“{read.spanned(row, *NAMES).strip()}”")
    if not verified:
        return with_reminder(unable("；".join(dict.fromkeys(opened)), None))
    listed = "、".join(verified[:8]) + ("等" if len(verified) > 8 else "")
    tail = "；另有待核实项：" + "；".join(dict.fromkeys(opened)) if opened else "。"
    return with_reminder(
        ng(
            f"控制计划加工/制造工序共{len(racetracks)}个跑道尺寸行，其中{len(verified)}行的评价测量技术/频率/控制方法没有SPC、控制图或Cpk/Ppk管控：{listed}{tail}"
            "请在这些行的评价测量技术、频率或控制方法栏写明SPC、控制图或Cpk/Ppk管控要求。",
            None,
        )
    )


@clause("CP:6", title="独立表头字段、图纸身份与最后变更履历日期", formats=FORMATS, read=read_plan)
def clause_6(read: PlanFacts) -> Verdict:
    scope = read.scope
    sheets = read.plan_sheets(scope)
    headers = [(sheet, read.section(sheet, "控制计划区").resolved.header_row - 1) for sheet in sheets]
    values, missing, empty, open_fields = {}, [], [], []
    is_pdf = str(read.doc.path).lower().endswith(".pdf")

    def drawing_date(part, name, project):
        """Never use the date of a different part, name, project, or an ambiguous drawing version."""
        candidates = candidate_files(read.batch, read.target.audit_id, ("图纸", "drawing"), customer="UAES")
        if not candidates.items:
            read.need("图纸", part=part or None)
            return False, "同批次未提交图纸独立文件，第3项不满足", None
        if not part:
            return None, "控制计划未能确定物料编号，不能选择同物料图纸", None
        # The drawing's material number is its title block's 物料编号/零件号, or its 图号 without that field
        # (read.drawing_identity); compared as written, only layout spaces removed.
        mine = "".join(part.split())
        identities = {item.audit_id: read.drawing_identity(scope, item) for item in candidates.items}
        drawings = [item for item in candidates.items if identities[item.audit_id][0] != "parts_list"]
        lists = "（已排除零件清单" + "、".join(f"“{original_name(item)}”" for item in candidates.items if item not in drawings) + "）" if len(drawings) < len(candidates.items) else ""
        if not drawings:
            read.need("图纸", part=part)
            return False, f"同批次未提交图纸独立文件{lists}，第3项不满足", None
        same = [item for item in drawings if mine in identities[item.audit_id][1]]
        unread = [original_name(item) for item in drawings if identities[item.audit_id][0] == "open"]
        if not same:
            if unread:
                return None, f"同批图纸{'、'.join(unread)}的物料编号未能读出，尚不能确认是否有物料编号“{part}”的图纸", None
            others = [(original_name(item), *identities[item.audit_id][1:]) for item in drawings]
            read.need("图纸", part=part, found=sorted(others[0][1])[0])
            listed = "、".join(f"“{title}”（{field}{'、'.join(sorted(numbers))}）" for title, numbers, field in others)
            return False, f"同批次没有物料编号“{part}”的图纸独立文件：同批图纸{listed}与控制计划物料编号不同{lists}，第3项不满足", None
        if not name:
            return None, "控制计划未能确定零件名称，不能选择同物料、同名称图纸", None
        maybe, matched = list(unread), []
        for item in same:
            path = Path(str(item.file_url))
            try:
                if path.suffix.lower() == ".pdf":
                    data = read._drawing_pdf(item)
                elif path.suffix.lower() in {".xlsx", ".xlsm", ".xls"}:
                    data = read._drawing_spreadsheet(scope, item)
                else:
                    maybe.append(original_name(item))
                    continue
            except GuardStop as stop:
                if stop.decision != Decision.UNABLE:
                    raise
                maybe.append(original_name(item))
                continue
            # One round is one project: only two different projects both sides write tell another project's drawing.
            if (data["name"] and name not in data["name"]) or other_project([project] if project else [], data["project"]):
                continue
            if same_unique(data["name"], (name,), key=str) is not True:
                maybe.append(original_name(item))
                continue
            # Named review has priority over drawing date when there is no separate issue date; with drawing,
            # review and approval dates all written for the version, the approval date is the baseline (修订 6).
            signed = data["approved"] if data["approved"] and data["review"] and data["drawn"] else data["review"]
            baseline = data["issue"] | signed or data["drawn"]
            dates = {_date(text) for text in baseline}
            if not dates or None in dates or any(len({_date(text) for text in data[k]}) > 1 for k in ("issue", "review", "approved")) or len(data["version"]) > 1:
                maybe.append(original_name(item))
                continue
            matched.append((original_name(item), max(d for d in dates if d is not None)))
        if len(matched) == 1 and not maybe:
            drawing, d = matched[0]
            return True, f"同项目、同物料号和零件名的图纸“{drawing}”的基准日期为{d}", d
        if matched or maybe:
            return None, "无法从同批次原件确认唯一同项目同物料图纸及其当前版审核/签发日期" + (f"（待核对：{'、'.join(maybe)}）" if maybe else ""), None
        read.need("图纸", part=part)
        same_project = f"项目“{project}”" if project else "同项目"
        return False, f"同批次没有{same_project}、物料编号“{part}”、名称“{name}”的图纸独立文件，第3项不满足", None

    def unique(texts):
        values = {text for text, _ in texts if _fold(text) not in _PLACEHOLDERS}
        return next(iter(values)) if len(values) == 1 else None

    observed = {field: [pair for sheet, end in headers for pair in read._fields(sheet, aliases, stop=end)] for field, aliases in control_plan.INDEPENDENT_HEADER_FIELDS}
    roles_by_place: dict[str, set[str]] = {}
    for field, readings in observed.items():
        for _, place in readings:
            roles_by_place.setdefault(str(place), set()).add(field)
    shared = {place for place, fields in roles_by_place.items() if len(fields) > 1}
    raw_part = unique([pair for pair in observed["零件号"] if str(pair[1]) not in shared])
    for field, readings in observed.items():
        separate = [pair for pair in readings if str(pair[1]) not in shared]
        if readings and not separate:
            open_fields.append(f"“{field}”与其他表头字段共用值格{read.facts.named(readings[0][1])}，未能分别取证")
            continue
        readings = separate
        value = unique(readings)

        # A plan number equal to the part number counts as a missing field (修订 6 text), not as an empty one.
        number_unfilled = bool(field == "控制计划编号" and value is not None and raw_part and value == raw_part)
        # “/”“N/A”“—” in the plan number field are not filled in and also count as a missing field.
        number_unfilled = number_unfilled or (field == "控制计划编号" and value is None and any(_fold(text) for text, _ in readings))
        if number_unfilled:
            value = None
        if readings and (field == "受控日期/创建日期/修订日期" or value is not None):
            values[field] = value
            read.facts.named(readings[0][1])
        elif is_pdf and not readings:
            open_fields.append(f"PDF未能定位独立字段“{field}”")
        elif readings and not number_unfilled and not {text for text, _ in readings if _fold(text) not in _PLACEHOLDERS}:
            # 修订 6: a field cell whose content is empty is reminded, it does not count towards the missing fields.
            empty.append(field)
            read.facts.named(readings[0][1])
        else:
            missing.append(f"{field}（所填内容视为未填）" if number_unfilled else field)
            if readings:
                read.facts.named(readings[0][1])
    # The severity follows the missing field cells only; any empty content alone is “重要”.
    severity = "致命" if len(missing) >= 3 else "重要"
    header_problems = []
    if missing:
        header_problems.append(f"独立表头字段缺失（没有字段格或视为未填）：{'、'.join(missing)}（{len(missing)}项）")
    if empty:
        header_problems.append(f"表头字段内容为空：{'、'.join(empty)}")
    headers_present = require(
        not header_problems,
        passed="表头独立字段齐全",
        failed="；".join(header_problems) + f"（严重程度：{severity}），请在控制计划表头补齐这些字段并填写内容",
        unknown="",
    )
    history = read._history(scope)
    readable_history = require(
        None if history.state == "unread" else history.state not in {"absent", "empty"},
        passed="已核对变更履历",
        failed="控制计划没有可用的独立变更履历记录；表头日期不能替代最后一条变更日期，第4项不满足",
        unknown="未能完整读取控制计划变更履历最后一条记录的日期",
    )
    project = unique([pair for sheet, end in headers for pair in read._fields(sheet, control_plan.PROJECT_LABELS, stop=end)])
    baseline = None
    try:
        state, drawing_reason, baseline = drawing_date(raw_part, values.get("零件名称"), project)
        identity = require(state, passed=drawing_reason, failed=drawing_reason, unknown=drawing_reason)
    except (GuardStop, UnreadableOriginal, OSError, RuntimeError) as exc:
        identity = read_failure(exc)
        drawing_reason = "图纸身份或日期核查未完成：" + identity.reason
        identity = replace(identity, reason=drawing_reason)
    checks = [headers_present, readable_history, identity]
    change_place = ""
    if history.latest is not None and baseline is not None:
        change_place = read.facts.named(history.place)
        checks.append(
            require(
                history.latest >= baseline,
                passed=f"控制计划{change_place}最后一条变更日期{history.latest}不早于图纸",
                failed=f"控制计划{change_place}最后一条变更日期{history.latest}早于{drawing_reason}，第4项不满足",
                unknown="未能对齐变更日期与图纸基线",
            )
        )
    # Record the missing and unknown requirements independently; an unknown result never erases a defect.
    checks = [*(unable(reason, None) for reason in open_fields), *checks]
    decision = rule_all(*checks, passed=f"表头独立字段齐全；{drawing_reason}；控制计划{change_place}最后一条变更日期{history.latest}不早于图纸。")
    failures = [check.reason for check in checks if check.status == "NG"]
    opened = [check.reason for check in checks if check.status == "UNABLE"]
    if identity.status == "ERR":
        # A technical issue still prevents sign-off; carry the proved requirements into its explanation.
        tail = "；已核实不符合：" + "；".join(failures) + "。" if failures else ""
        return replace(identity, reason=identity.reason.rstrip("。") + tail if tail else identity.reason)
    if decision.status == "NG":
        if len(failures) > 1:
            read.supply_needs.clear()
        return replace(decision, reason="；".join(failures + opened) + "。")
    if decision.status == "UNABLE":
        return replace(decision, reason="；".join(opened) + "，需人工复核。")
    return decision


@contextmanager
def observe_independently(opened: list[str]):
    """An unavailable fact in one input is not an outcome for the other inputs."""
    try:
        yield
    except GuardStop as stop:
        if stop.decision != Decision.UNABLE:
            raise
        opened.append(stop.message.removesuffix("，需人工复核。").rstrip("。"))


@clause("CP:7", title="PFD PFMEA PGQP1全部工序覆盖", formats=FORMATS, read=read_plan)
def clause_7(read: PlanFacts) -> Verdict:
    scope = read.scope
    found, missing, notes, opened = read.sources_by_identity(COUNTERPARTS, required=(_PFD, _PFMEA, _PGQP1), tables={_PGQP1: "PGQP1"})
    if missing and not found:
        extra = "；另" + "；".join(opened) + "，需人工复核" if opened else ""
        return ng("；".join(missing) + "，请补充缺项文件后复审" + extra + "。", None)
    if opened and not found:
        return unable("；".join(opened) + "，需人工复核。", None)
    operations = read.operations(scope)
    gaps = []

    def check(label, step):
        # A short name of the same operation matches either way ("高压清洗" / "清洗"); two different words do not.
        # Compare the performed operation, not text in a negation or an unrelated sentence.
        key = _fold(step)

        def matches(value):
            for phrase in re.split(r"[，,；;、]", _fold(value)):
                if phrase.startswith(("不", "未", "非", "取消", "停止", "without", "not")):
                    continue
                bare = phrase.removeprefix("仅")
                if key == bare:
                    return True
                # A written process qualifier can expand an unqualified operation. Do not use arbitrary substrings.
                if any(x + y == z for x in ("高压", "低压", "手工", "人工", "自动") for y, z in ((key, bare), (bare, key))):
                    return True
            return False

        covered = any_of(matches(name) for name in operations)
        if step and covered is not True:
            gaps.append(f"{label}“{' '.join(step.split())}”")

    def steps(sheet, section, column):
        """Rows of `column` that are operations: those numbered left of it, when the original numbers its operations.

        A PFMEA lists functions and characteristics in the same column under each numbered operation; signature rows
        below a flow chart are no operation either.
        """
        rows = list(section.rows(column))
        name_col = section.column(column).header_col

        def numbered(row):
            return any(re.fullmatch(r"\d{1,4}(?:[-.]\d{1,3})?", compact(sheet.cell(row.row_index, col).value())) for col in range(1, name_col))

        if any(numbered(row) for row in rows):
            rows = [row for row in rows if numbered(row)]
        return [str(row.value(column) or "").strip() for row in rows]

    # Both source layouts use the same located-column scan, with a different sheet/section/role.
    counterpart_roles = (
        (_PFD, "过程流程图", flowchart_counterpart, "U08流程图", "U08流程区", "U08过程描述"),
        (_PFMEA, "PFMEA", pfmea_counterpart, "U08PFMEA", "U08PFMEA区", "U08PFMEA工序"),
    )
    for kind, label, layout, sheet_name, section_name, role in counterpart_roles:
        if kind not in found:
            continue
        with observe_independently(opened), read.reading(found[kind], layout.PDF_SPECS, tuple(sheet.canonical_name for sheet in layout.DOCUMENT[0])):
            for sheet in read.counterpart_sheets(scope, sheet_name, label):
                for step in steps(sheet, read.section(sheet, section_name), role):
                    check(label, step)
    if _PGQP1 in found:
        with observe_independently(opened), read.reading(found[_PGQP1], pgqp1.PDF_SPECS, tuple(sheet.canonical_name for sheet in pgqp1.DOCUMENT[0])):
            for sheet in Table(scope).find_sheets("PGQP1", on_missing=Decision.IGNORE):
                for row in read.section(sheet, "U08关键工序区").rows("U08PGQP1工艺"):
                    check("PGQP1工艺", str(row.value("U08PGQP1工艺") or "").strip())
    opened.extend(gap for item in found.values() if (gap := read.facts.coverage_gap(item)))
    if read.facts.limitation and gaps:
        opened.append(read.facts.limitation)
        gaps.clear()
    note = f"（{'；'.join(notes)}）" if notes else ""
    if missing:
        listed = list(dict.fromkeys(gaps))
        extra = f"；另以下工序未在控制计划工序名称/操作描述列出现：{'、'.join(listed[:20])}{'等' if len(listed) > 20 else ''}" if listed else ""
        extra += f"；另{'；'.join(opened)}，需人工复核" if opened else ""
        return Verdict("NG", "；".join(missing) + "，请补充缺项文件后复审" + extra + note + "。", None)
    if gaps:
        listed = list(dict.fromkeys(gaps))
        tail = "；另" + "；".join(opened) + "，需人工复核" if opened else ""
        return ng(f"以下工序未在控制计划工序名称/操作描述列出现：{'、'.join(listed[:20])}{'等' if len(listed) > 20 else ''}{tail}{note}。", None)
    if opened:
        return unable("；".join(opened) + "，需人工复核。", None)
    sources = "过程流程图、PFMEA" + ("、PGQP1" if _PGQP1 in found else "")
    return Verdict("PASS", f"{sources}的全部工序都在控制计划工序名称/操作描述列出现{note}。", None)


@clause("CP:8", title="PFD PFMEA PGQP1全部特殊特性覆盖", formats=FORMATS, read=read_plan)
def clause_8(read: PlanFacts) -> Verdict:
    scope = read.scope
    # 修订 6: without a purchased-part quality plan, or with one that has no PGQP1 table, this clause fails as well;
    # that missing document is counted once for the package, not again here.
    found, missing, notes, opened = read.sources_by_identity(COUNTERPARTS, required=(_PFD, _PFMEA, _PGQP1), tables={_PGQP1: "PGQP1"}, table_required=True)
    read.supply_needs[:] = [need for need in read.supply_needs if not str(need.document).startswith("采购件质量计划")]
    if missing:
        extra = "；另" + "；".join(opened) + "，需人工复核" if opened else ""
        table = "（采购件质量计划须含PGQP1表）" if any("采购件质量计划" in text for text in missing) else ""
        return ng("；".join(missing) + f"，请补充缺项文件{table}后复审" + extra + "。", None)
    if opened and not found:
        return unable("；".join(opened) + "，需人工复核。", None)
    rows = read.plan(scope)
    gaps, differ = [], []

    def same_row(name, spec):
        # These sources bind the printed acceptance specification to the specification role.
        # The name may appear in either of the two characteristic roles, never in the spec alone.
        key, wanted = _independent_name(name, spec), _spec_key(spec)
        if not key or not wanted:
            return []
        return matching_rows(
            rows,
            (key, lambda row: (_independent_name(row.cells.get(col), spec) for col in NAMES)),
            (wanted, lambda row: (_spec_key(row.cells.get(SPECIFICATION)),)),
        )

    def pair(source, where, name, spec, mark, operation=""):
        # A repeated page heading or a footer (编号 No., a date) read as a table row names no characteristic.
        folded = _fold(name)
        if not folded or folded.rstrip(".") in {"编号no", "no", "序号"}:
            return
        if not re.search(r"[a-z一-鿿]", folded):
            # A marked characteristic written only as a dimension ("Φ10±0.1") names nothing to pair by; a bare footer number carries no mark.
            if re.search(r"\d", folded) and (mark or spec):
                opened.append(f"{source}{where}“{' '.join(name.split())}”只写了尺寸、没有独立特性名，不能配对")
            return
        if _spec_like(spec):
            matched = same_row(name, spec)
        else:
            if not any(_independent_name(name, spec) == _independent_name(row.cells.get(col), spec) for row in rows for col in NAMES):
                gaps.append(f"{source}{where}“{name} {spec}”（没有同名特性）")
                return
            if not (spec and operation and mark and _fold(spec) != _fold(name)):
                opened.append(f"{source}{where}“{name}”的文字验收要求、工序或标识尚未读全，不能仅凭名称配对")
                return
            matched = [row for row in same_row(name, spec) if _fold(row.operation) == _fold(operation)]
        if not matched:
            gaps.append(f"{source}{where}“{' '.join((name + ' ' + spec).split())}”")
            return
        for witness in matched:
            read.at(witness, *CHARACTERISTIC_FIELDS, "CP特殊特性")
        if mark is None:
            return
        # A pair whose marks differ is not consistent: the control plan must mark it as the source does.
        agreement = same_unique((row.cells.get("CP特殊特性") for row in matched), (mark,), key=_marks)
        if agreement is None:
            opened.append(f"{source}{where}同名同规格对应多行且标识不同，不能用标识反选配对行")
            return
        if agreement is False:
            differ.append(f"{source}{where}“{' '.join(name.split())}”标识“{mark}”，控制计划{read.at(matched[0], 'CP特殊特性')}标识“{matched[0].cells.get('CP特殊特性') or '空'}”")

    def pair_dimension(source, where, dimension, key, mark, name):
        if not key or name is None:
            opened.append(f"{source}{where}的特性名称或尺寸图片未能完整读取")
            return
        if not _independent_name(name, dimension):
            gaps.append(f"{source}{where}“{dimension}”（原件无独立特性名，仅凭尺寸/框号不能配对）")
            return
        matched = same_row(name, dimension)
        if not matched:
            gaps.append(f"{source}{where}“{name} {dimension}”（两键不符）")
            return
        agreement = same_unique((row.cells.get("CP特殊特性") for row in matched), (mark,), key=_marks)
        if agreement is None:
            opened.append(f"{source}{where}同名同规格对应多行且标识不同，不能用标识反选配对行")
            return
        if agreement is False:
            differ.append(f"{source}{where}“{name} {dimension}”标识“{mark}”，控制计划{read.at(matched[0], 'CP特殊特性')}标识“{matched[0].cells.get('CP特殊特性') or '空'}”")

    def pair_symbol(where, name, spec, meaning):
        """A characteristic marked by a picture the chart's legend explains: paired as written; its mark is a drawn symbol."""
        if _spec_like(spec):
            matched = same_row(name, spec)
        else:
            opened.append(f"过程流程图{where}“{name}”有图形标识，但未取得该定性特性的独立文字验收要求、工序与类别，不以名称相同认定配对")
            return
        if not matched:
            gaps.append(f"过程流程图{where}“{' '.join((name + ' ' + spec).split())}”（特性编号栏图形符号：{meaning}）")
            return
        if not any(str(row.cells.get("CP特殊特性") or "").strip() for row in matched):
            differ.append(f"过程流程图{where}“{' '.join(name.split())}”标有图形符号（{meaning}），控制计划{read.at(matched[0], 'CP特殊特性')}特殊特性栏为空")
        else:
            opened.append(f"过程流程图{where}“{' '.join(name.split())}”的图形符号（{meaning}）与控制计划标识“{matched[0].cells.get('CP特殊特性')}”是否一致，检查程序不能比较图形，需人工核对")

    if _PFD in found:
        flow = found[_PFD]
        flow_pdf = str(flow.file_url).lower().endswith(".pdf")
        with observe_independently(opened), read.reading(flow, flowchart_counterpart.PDF_SPECS, tuple(sheet.canonical_name for sheet in flowchart_counterpart.DOCUMENT[0])):
            for sheet in read.counterpart_sheets(scope, "U08流程图", "过程流程图"):
                section = read.section(sheet, "U08流程区")
                if scope.optional_column(section.resolved, "U08流程特殊特性") is None:
                    symbols = read.symbol_marks(flow, sheet, section)
                    if not symbols:
                        opened.append(f"过程流程图“{sheet.title}”没有可读的特性符号列（特性标识可能是图形），检查程序未能确认其中被标识的特性")
                        continue
                    columns = {column: section.column(column).header_col for column in ("U08流程产品特性", "U08流程过程特性") if scope.optional_column(section.resolved, column) is not None}
                    for row_index, meanings in sorted(symbols.items()):
                        for meaning in dict.fromkeys(meanings):
                            if meaning is None:
                                opened.append(f"过程流程图第{row_index}行特性编号栏的图形符号在图中没有图例说明，检查程序不能确定其含义")
                                continue
                            if "特性" not in meaning:
                                continue
                            wanted = ["U08流程过程特性"] if "过程特性" in meaning else ["U08流程产品特性"] if "产品特性" in meaning else list(columns)
                            for name in wanted:
                                value = str(sheet.ws.cell(row_index, columns[name]).value or "").strip() if name in columns else ""
                                value = _without_documents(value)
                                if value:
                                    read.cite(sheet, row_index, columns[name])
                                    pair_symbol(f"第{row_index}行", value, _tolerance(value), meaning)
                    continue
                flow_rows = list(section.rows("U08过程描述", optional=("U08流程特殊特性", "U08流程产品特性", "U08流程过程特性")))
                if flow_pdf:
                    wanted = [section.column(name).header_col for name in ("U08流程产品特性", "U08流程过程特性") if scope.optional_column(section.resolved, name) is not None]
                    read.prefetch(flow, [place for row in flow_rows for place in read.pictured(flow, sheet, row.row_index, wanted, locate=True) or []])
                for row in flow_rows:
                    names = [name for name in ("U08流程产品特性", "U08流程过程特性") if name in row.columns]
                    if flow_pdf:
                        # A PDF chart may draw its characteristics as dimension pictures whose frame number is their mark.
                        for col in names:
                            drawn = read.pictured(flow, sheet, row.row_index, [row.columns[col].header_col])
                            if drawn is None:
                                opened.append("PDF版过程流程图的单元格未能在原件页面上定位，其中图片形式的特性未能读取")
                                continue
                            native = _without_documents(str(row.value(col) or "").strip())
                            for dimension, key, frame, picture_name in drawn:
                                if frame or not key:
                                    # With several drawings in one cell, do not assign the same nearby caption to all.
                                    named = native if native and len(drawn) == 1 else picture_name if not native else None
                                    pair_dimension("过程流程图", f"第{row.row_index}行", dimension, key, frame, named)
                    mark = str(row.value("U08流程特殊特性") or "").strip() if "U08流程特殊特性" in row.columns else ""
                    if compact(mark) in _PLACEHOLDERS:
                        continue
                    # In a PDF, a symbol cell holds a short code; longer text there is a neighbouring cell's words.
                    if flow_pdf and (len(mark) > 8 or re.search(r"[一-鿿]{3,}", mark)):
                        continue
                    for name in names:
                        value = _without_documents(str(row.value(name) or "").strip())
                        if value:
                            read.cite(sheet, row.row_index, row.columns[name].header_col)
                            pair("过程流程图", f"第{row.row_index}行", value, _tolerance(value), mark, row.value("U08过程描述"))
    operations = [_key(name) for name in read.operations(scope) if len(name) >= 2]

    def is_operation(name):
        key = _key(name)
        return bool(key) and any(key == operation or (len(key) >= 4 and (key in operation or operation in key)) for operation in operations)

    if _PFMEA in found:
        fmea = found[_PFMEA]
        fmea_pdf = str(fmea.file_url).lower().endswith(".pdf")
        with observe_independently(opened), read.reading(fmea, pfmea_counterpart.PDF_SPECS, tuple(sheet.canonical_name for sheet in pfmea_counterpart.DOCUMENT[0])):
            for sheet in read.counterpart_sheets(scope, "U08PFMEA", "PFMEA"):
                section = read.section(sheet, "U08PFMEA区")
                column = section.column("U08PFMEA工序")
                _height, width = sheet_extent(sheet)
                classes = section.column("U08PFMEA分类").header_col
                classified = [row for row in section.rows("U08PFMEA分类") if compact(str(row.value("U08PFMEA分类") or "").strip()) not in _PLACEHOLDERS]
                if fmea_pdf:
                    read.prefetch(fmea, [place for row in classified for place in read.pictured(fmea, sheet, row.row_index, range(column.header_col, classes), locate=True) or []])
                for row in classified:
                    mark = str(row.value("U08PFMEA分类") or "").strip()
                    name = str(sheet.cell(row.row_index, column.header_col).value() or "").strip()
                    if fmea_pdf:
                        drawn = read.pictured(fmea, sheet, row.row_index, range(column.header_col, classes))
                        if drawn is None:
                            opened.append(f"PFMEA第{row.row_index}行尺寸区域无法定位回原件，不能排除图形标识")
                        elif drawn:
                            for dimension, key, _frame, picture_name in drawn:
                                native = name if name and not is_operation(name) and len(drawn) == 1 else ""
                                pair_dimension("PFMEA", f"第{row.row_index}行", dimension, key, mark, native or picture_name)
                            continue
                    if fmea_pdf and is_operation(name):
                        # V040 writes the operation in 项目/功能 and has no characteristic column: an operation is no characteristic.
                        opened.append(f"PFMEA第{row.row_index}行分类“{mark}”所在行的项目/功能栏只写了工序名“{' '.join(name.split())[:20]}”，该表没有产品/过程特性列，检查程序未能确定被标识的特性")
                        continue
                    # The tolerance is written next to the characteristic (776/A40: the cell right of it), else inside it.
                    right = str(sheet.cell(row.row_index, column.header_col + 1).value() or "").strip() if column.header_col + 1 <= width else ""
                    spec = right if _spec_like(right) else _tolerance(name)
                    read.cite(sheet, row.row_index, column.header_col)
                    pair("PFMEA", f"第{row.row_index}行", name, spec, mark)
    if _PGQP1 in found:
        with observe_independently(opened):
            for name, spec, where, op, grade in read.important(scope, found[_PGQP1]):
                pair("PGQP1", read.facts.named(where), name, spec, grade or None, op)
    opened.extend(gap for item in found.values() if (gap := read.facts.coverage_gap(item)))
    if read.facts.limitation and gaps:
        opened.append(read.facts.limitation)
        gaps.clear()
    note = f"（{'；'.join(notes)}）" if notes else ""
    if gaps or differ:
        parts = []
        if gaps:
            parts.append(f"以下特性按“特性名＋公差值”在控制计划产品、过程、规格/公差列中配对不上：{'、'.join(gaps[:15])}{'等' if len(gaps) > 15 else ''}")
        if differ:
            parts.append(f"以下特性配对成功但特殊特性标识不一致：{'、'.join(differ[:10])}{'等' if len(differ) > 10 else ''}")
        if opened:
            parts.append("另" + "；".join(dict.fromkeys(opened)) + "，需人工复核")
        return Verdict("NG", "；".join(parts) + note + "。", None)
    if opened:
        return unable("；".join(dict.fromkeys(opened)) + f"{note}，需人工复核。", None)
    return Verdict("PASS", f"过程流程图、PFMEA{'、PGQP1' if _PGQP1 in found else ''}的被标识特性都按“特性名＋公差值”在控制计划中配对成功且标识一致{note}。", None)


@clause("CP:9", title="PGQP1尺寸类特性出货检验覆盖", formats=FORMATS, read=read_plan)
def clause_9(read: PlanFacts) -> Verdict:
    scope = read.scope
    plan, why = read.plan_only(scope)
    if plan is None:
        return Verdict("NG", why + "，请补充后复审。", None)
    dimensions = [(name, spec, where) for name, spec, where, _, _ in read.important(scope, plan) if _dimension(f"{name} {spec}")]
    if not dimensions:
        return unable("PGQP1重要特性清单中没有读出尺寸类特性，不能按空范围通过，需人工复核。", None)
    rows = read.plan(scope)

    def outgoing_(name):
        return any(word in compact(name) for word in ("出货检验", "outgoinginspection"))

    outgoing = [row for row in rows if outgoing_(row.operation)]
    if not outgoing:
        return unable("控制计划中未找到出货检验工序，尚不能核对PGQP1尺寸是否在出货检验中，需人工复核。", None)
    between = [row for row in rows if any(outgoing_(name) for name in row.candidates)]
    absent: list[str] = []
    differ: list[str] = []
    open_: list[str] = []
    for name, spec, where in dimensions:
        # One row carries the item: its name and its specification are not gathered from different rows.
        compared = [feature_match(row, name, spec) for row in outgoing]
        if True in compared:
            read.facts.named(where)
            read.at(outgoing[compared.index(True)], *CHARACTERISTIC_FIELDS)
            continue
        if any(feature_match(row, name, spec) is not False for row in between):
            open_.append(f"“{name} {spec}”")
        else:
            (differ if None in compared else absent).append(f"{read.facts.named(where)}“{name} {spec}”")
    if absent:
        extra = f"；另{len(differ)}项名称出现但同一行的规格写法与PGQP1不同：{'、'.join(differ[:5])}" if differ else ""
        listed = "、".join(absent[:15]) + ("等" if len(absent) > 15 else "")
        return Verdict("NG", f"PGQP1共{len(dimensions)}项尺寸类特性，其中{len(absent)}项未在控制计划出货检验工序（{read.at(outgoing[0], '工序名称')}起）的同一行出现：{listed}{extra}。", None)
    if differ or open_:
        text = []
        if differ:
            text.append(f"{len(differ)}项名称在出货检验工序出现但同一行规格写法与PGQP1不同：{'、'.join(differ[:8])}")
        if open_:
            text.append(f"{'、'.join(open_[:8])}只出现在出货检验与相邻工序之间、原件没有分隔线的行")
        return unable("；".join(text) + "，需人工复核。", None)
    if gap := read.facts.coverage_gap(plan):
        return unable(gap, None)
    return Verdict("PASS", f"PGQP1全部{len(dimensions)}项尺寸类特性都在控制计划出货检验工序的同一行出现。", None)


# CP:10 reads a period, a material object and per-batch control from the original's own words.
ANNUAL = ("/年", "每年", "年度", "yearly")
TYPE_TEST = ("型式试验", "typetest")
MATERIAL = ("材料", "材质", "material")
TRIAL = ("试验", "test")
PER_BATCH = re.compile(r"每个?批|perbatch|eachbatch|everybatch")
# A negation, condition or example around a keyword is not a definition: such a row is read in full.
QUALIFIED = re.compile(r"不|非|无|免|除|否|若|如|例|参考|暂")
QUALIFIED_EN = re.compile(r"\b(?:no|not|non|except|exclud\w*|if|e\.g)\b")
ANALYSIS = ("评价测量技术", "CP频率", "CP控制方法")
ANALYSIS_LABELS = ("评价测量技术", "频率", "控制方法")


def _annual(text: str) -> bool:
    folded = _fold(text)
    return any(mark in folded for mark in ANNUAL)


def _audit_item(fields: dict[str, str]) -> AuditItem | None:
    """A product audit row whose own words settle its kind; None leaves it to the bounded reader.

    Only one plainly named item is settled here: a list of items, a negation, a condition or an example is read in full.
    """
    name = fields.get("项目", "")
    if not name.strip() or re.search(r"[、，,；;]", name):
        return None
    text = "\n".join(fields.values())
    folded = _fold(text)
    if QUALIFIED.search(folded) or QUALIFIED_EN.search(text.casefold()):
        return None
    source = "内容" if "内容" in fields else "项目"
    trial = any(word in folded for word in TRIAL)
    kind: Literal["type_test", "annual_material", "other"]
    if any(word in folded for word in TYPE_TEST):
        # A bare heading word over a description may name the specific tests there; the reader names them.
        if _fold(name) in TYPE_TEST and "内容" in fields:
            return None
        kind = "type_test"
        source = next(key for key in ("内容", "项目") if key in fields and any(word in _fold(fields[key]) for word in TYPE_TEST))
    elif _annual(text) and any(word in folded for word in MATERIAL) and not trial:
        kind = "annual_material"
    elif PER_BATCH.search(folded) and not trial and not _annual(text):
        kind = "other"
    else:
        return None
    return AuditItem(kind=kind, name=name, quote=fields[source], source=source, translation=None)


class AuditTest(NamedTuple):
    """A product audit item the control plan must name and analyse in one row."""

    name: str
    keys: frozenset[str]
    pg: dict[str, str]
    note: str
    # PGQP1 states a yearly period: the row's own frequency must state it too.
    annual: bool
    # False when the reader left the kind open; the item is checked all the same, so its kind decides nothing once covered.
    defined: bool


@clause("CP:10", title="按PGQP1产品审核项目逐行核对实际定义的型式试验", formats=FORMATS, read=read_plan)
def clause_10(read: PlanFacts) -> Verdict:
    scope = read.scope
    plan, why = read.plan_only(scope)
    if plan is None:
        return Verdict("NG", why + "，请补充后复审。", None)
    tests: list[AuditTest] = []
    notes: list[str] = []
    unknown: list[str] = []
    dimension_only: list[str] = []
    audit = read._audit_rows(scope, plan)
    readings: list[list[AuditItem] | None] = []
    for _, fields in audit:
        item = _audit_item(fields)
        readings.append(None if item is None else [item])
    pending = [i for i, facts in enumerate(readings) if facts is None]
    for i, facts in zip(pending, _read_rows("cp_product_audit_item", [audit[i][1] for i in pending], _AUDIT_PROMPT, AuditReading), strict=True):
        readings[i] = facts
    for (where, fields), facts in zip(audit, readings, strict=True):
        if not facts or any(not n.strip() or not any(n in value for value in fields.values()) for f in facts for n in (f.name, *([f.translation] if f.translation is not None else []))):
            unknown.append(f"{where}：未取得能对应原行的所有项目定义")
            continue
        for fact in facts:
            note = f"{where}「{fact.name}」：{fact.quote}"
            if fact.kind in ("type_test", "annual_material", "other_annual", "unknown"):
                names = {n for n in (fact.name, fact.translation) if n is not None}
                # The period may be written beside the name; a row read as several items lends its period to none of them.
                annual = _annual(" ".join((fact.name, fact.quote, *(fields.values() if len(facts) == 1 else ()))))
                keys = {_fold(n) for n in names} | ({_fold(n).removeprefix("年度") for n in names} if annual else set())
                tests.append(AuditTest(fact.name, frozenset(keys - {""}), fields, note, annual, fact.kind in ("type_test", "annual_material")))
            else:
                if fact.kind == "dimension_only_excluded":
                    dimension_only.append(note)
                notes.append(note)
    rows = read.plan(scope) if tests else []
    covered: dict[int, str] = {}
    near: dict[int, str] = {}
    open_rows: list[tuple[int, PlanRow, dict[str, tuple[str, int, int]]]] = []
    for row in rows:
        characteristics = _row_fields(row, CHARACTERISTIC_FIELDS)
        analysis = _row_fields(row, ANALYSIS)
        for i, test in enumerate(tests):
            # One row names the item and writes an analysis (technique, frequency or control); never another row's period or method.
            named = {k: v for k, v in characteristics.items() if any(key in _fold(v[0]) for key in test.keys)}
            if not named or i in covered:
                continue
            if not analysis:
                near.setdefault(i, f"控制计划{row.where}列出了该项，但同一行{'、'.join(ANALYSIS_LABELS)}都为空")
                continue
            frequency = analysis["CP频率"][0] if "CP频率" in analysis else ""
            if test.annual and not _annual(frequency):
                if not frequency.strip():
                    near.setdefault(i, f"控制计划{row.where}列出了该项，但同一行频率为空，未写明每年")
                elif PER_BATCH.search(_fold(frequency)):
                    near.setdefault(i, f"控制计划{row.where}列出了该项，但同一行频率为“{frequency.strip()}”，未写明每年")
                else:
                    open_rows.append((i, row, {**named, "CP频率": analysis["CP频率"]}))
                continue
            cells = {**named, **analysis}
            for _, r, c in cells.values():
                read.cite(row.sheet, r, c)
            covered[i] = f"控制计划{row.where}：" + "；".join(dict.fromkeys(v[0].strip() for v in cells.values()))
    # Only a frequency the rules cannot place is read, and only for an item no row has covered.
    open_rows = [(i, row, cells) for i, row, cells in open_rows if i not in covered]
    sources = [{"PG项目名": tests[i].name, **{"PG原" + k: v for k, v in tests[i].pg.items()}, **_text(cells)} for i, _, cells in open_rows]
    undecided: set[int] = set()
    for (i, row, cells), facts in zip(open_rows, _read_rows("cp_test_application", sources, _APPLICATION_PROMPT, ApplicationReading), strict=True):
        if i in covered:
            continue
        period = [] if facts is None else [f for f in facts if f.source == "CP频率" and f.name == tests[i].name]
        if any(f.kind == "test_period_annual" for f in period):
            for _, r, c in cells.values():
                read.cite(row.sheet, r, c)
            covered[i] = f"控制计划{row.where}：" + "；".join(dict.fromkeys(v[0].strip() for v in cells.values()))
        elif facts is None or any(f.kind == "unknown" for f in period):
            undecided.add(i)
        else:
            near.setdefault(i, f"控制计划{row.where}列出了该项，但同一行频率未写明每年")
    absent: list[str] = []
    incomplete = len(covered) < len(tests) and (
        not rows
        or not any(read.plan_column(scope, k) for k in CHARACTERISTIC_FIELDS)
        or not any(read.plan_column(scope, k) for k in ANALYSIS)
        or any(read.graphic_in_blank(rows, k) for k in (*CHARACTERISTIC_FIELDS, *ANALYSIS))
        or read.facts.limitation
    )
    for i, test in enumerate(tests):
        if i in covered:
            notes.append(f"{test.note}{'' if test.defined else '（类别未明确，控制计划同一行已列出并分析）'}；{covered[i]}")
            continue
        found = near.get(i, "未在控制计划指定列读到同一行对应的项目及分析")
        if not test.defined:
            unknown.append(f"{test.note}（类别未明确）；{found}")
        else:
            (unknown if incomplete or i in undecided else absent).append(f"{test.note}；{found}")
    if gap := read.facts.coverage_gap(plan):
        unknown.append(gap)
    # 修订 6: a PGQP1 that only requires an annual dimension re-check, explicitly not a type test, passes; it is not NA.
    status: VerdictStatus = "NG" if absent else "UNABLE" if unknown else "PASS" if tests or dimension_only else "NA"
    prefix = "产品审核表未定义本条范围内的型式试验或年度材质检测：" if status == "NA" else ""
    if status == "PASS" and not tests:
        prefix = "PGQP1只规定年度尺寸复核，且明确不是型式试验或年度材质检测，本条判通过："
    return Verdict(status, prefix + "；".join(absent + unknown + notes) + "。", None)


@clause("CP:11", title="图纸CPK特殊尺寸在控制计划频次中受SPC管控", formats=FORMATS, read=read_plan)
def clause_11(read: PlanFacts) -> Verdict:
    scope = read.scope
    state, reference, listed = read.drawing_inventory(scope, columns=("name", "specification", "cpk"))
    if state is False:
        return ng(reference, None)
    rows = read.plan(scope)
    failures, unopened, examined = [], [], 0
    for feature in listed:
        label = f"{feature.place}“{feature.name} {feature.specification}”"
        requirement = _fold(feature.cpk)
        if requirement in NO_CPK:
            continue
        if requirement not in {"是", "yes", "要求", "required", "√", "✓"} and "cpk" not in requirement and not re.fullmatch(r"[≥>]=?\d+(?:\.\d+)?", requirement):
            unopened.append(f"{label}的CPK检验要求“{feature.cpk}”无法确认")
            continue
        if any(word in requirement for word in ("不要求", "无需", "notrequired")):
            continue
        examined += 1

        pairs = drawing_rows(rows, feature, unique=True)
        if pairs is None:
            unopened.append(f"{label}特性名称、完整规格或对应关系不能从允许列确定")
            continue
        if not pairs:
            if read.doc.path.suffix.lower() == ".pdf":
                unopened.append(f"{label}未找到可从控制计划文字直接定位的对应项，图形尺寸仍待核实")
            else:
                failures.append(f"{label}在控制计划没有可定位的对应项")
            continue
        for row in pairs:
            read.at(row, "CP产品特性", "CP过程特性", "CP规格公差")
        if len(pairs) != 1:
            unopened.append(f"{label}在控制计划有多行同名同规格，尚不能唯一确定对应的频率要求")
            continue
        spc_terms = ("spc", "控制图", "x-r", "x̄-r", "xbar-r")
        asserted = _asserted_term(read.spanned(pairs[0], "CP频率"), spc_terms)
        if asserted is False:
            failures.append(f"{label}对应控制计划{read.at(pairs[0], 'CP频率')}的频率/频次未写现行SPC管控")
        elif asserted is None:
            unopened.append(f"{label}对应控制计划{read.at(pairs[0], 'CP频率')}提及SPC，但未能确定当前是否使用")
    if failures:
        return ng(f"图纸“{reference}”：" + "；".join(failures[:6]) + "。", None)
    if unopened:
        return unable("；".join(unopened[:6]) + "，须人工复核。", None)
    return ok(f"图纸“{reference}”完整明细中{examined}项有CPK要求的特殊尺寸均有控制计划对应行，其频率/频次写明SPC管控。", None)


@clause("CP:12", title="独立图纸的特殊特性在控制计划按行覆盖", formats=FORMATS, read=read_plan)
def clause_12(read: PlanFacts) -> Verdict:
    scope = read.scope
    state, reference, listed = read.drawing_inventory(scope, columns=("name", "specification"))
    if state is False:
        return ng(reference, None)
    rows = read.plan(scope)
    failures, unopened, examined = [], [], 0
    for feature in listed:
        label = f"{feature.place}“{feature.name} {feature.specification}”"
        examined += 1

        pairs = drawing_rows(rows, feature, unique=False)
        if pairs is None:
            unopened.append(f"{label}特性名称、完整规格或对应关系不能从允许列确定")
            continue
        if not pairs:
            if read.doc.path.suffix.lower() == ".pdf":
                unopened.append(f"{label}未找到可从控制计划文字直接定位的对应项，图形尺寸仍待核实")
            else:
                failures.append(f"{label}在控制计划没有可定位的对应项")
            continue
        for row in pairs:
            read.at(row, "CP产品特性", "CP过程特性", "CP规格公差")
    if failures:
        return ng(f"图纸“{reference}”：" + "；".join(failures[:6]) + "。", None)
    if unopened:
        return unable("；".join(unopened[:6]) + "，须人工复核。", None)
    return ok(f"图纸“{reference}”完整明细中{examined}项特殊特性均在控制计划同一对应行写明。", None)


@clause("CP:13", title="PGQP1特性样本容量与抽样频率", formats=FORMATS, read=read_plan)
def clause_13(read: PlanFacts) -> Verdict:
    scope = read.scope
    if not read.batch_files(_PGQP1):
        return Verdict("NA", "不适用：同批次未提交采购件质量计划（PGQP1），本条无比对对象。", None)
    item, why = read.counterpart(scope, _PGQP1, "采购件质量计划", pgqp1, read.part_number(scope))
    read.supply_needs.clear()
    if item is None:
        return Verdict("NA", f"不适用：{why}，同批次没有本零件的PGQP1，本条无比对对象。", None)
    with read.reading(item, pgqp1.PDF_SPECS, tuple(sheet.canonical_name for sheet in pgqp1.DOCUMENT[0])):
        if not Table(scope).find_sheets("PGQP1", on_missing=Decision.IGNORE):
            if gap := read.facts.coverage_gap(item):
                return unable(gap, None)
            return Verdict("NA", "不适用：同批次采购件质量计划中没有PGQP1表，本条无比对对象。", None)
    requirements = read.pgqp1_sampling(scope, item)
    specified = [record for record in requirements if compact(record[-1]) not in _PLACEHOLDERS | {"未规定", "不要求", "无需", "notrequired"}]
    pg_gap = read.facts.coverage_gap(item)
    if pg_gap and not specified:
        return unable(pg_gap, None)
    if not specified:
        return Verdict("NA", "不适用：PGQP1重要特性清单没有对任何特性规定样本容量或频率，本条无判定对象。", None)
    rows = read.plan(scope)
    columns = {id(row.sheet): read.sample_column(row.sheet) for row in rows if row.sheet is not None}
    unpaired: list[str] = []
    failed: list[str] = []
    open_: list[str] = []
    for name, spec, where, text in specified:
        label = f"{read.facts.named(where)}“{' '.join((name + ' ' + spec).split())}”（PGQP1：{' '.join(text.split())}）"
        compared = [(row, feature_match(row, name, spec)) for row in rows]
        matched = [row for row, state in compared if state is True]
        if not matched:
            (open_ if any(state is None for _, state in compared) else unpaired).append(label)
            continue
        full_required, minimum, _cavity, maximum_hours, required_unit = _sampling(text)
        if not any((full_required is True, minimum is not None, maximum_hours is not None, required_unit is not None)):
            open_.append(label + "：原件写有过程控制内容，但未能确认规定的容量或频率")
            continue
        verdicts: list[tuple[bool | None, list[str], str]] = []
        for row in matched:
            column = columns.get(id(row.sheet))
            size_text = str(row.sheet.cell(row.row, column).value() or "").strip() if column is not None else ""
            freq_text = read.spanned(row, "CP频率")
            source = read.at(row, "CP频率")
            # Full inspection is at least as strict as any finite sampling requirement.
            full = any_of(_sampling(value)[0] for value in (size_text, freq_text))
            if full is True:
                verdicts.append((True, [], source))
                continue
            constraints: list[tuple[bool | None, str]] = []
            if full_required is None:
                constraints.append((None, "PGQP1全检条件未能确认"))
            if full_required is True:
                constraints.append((False, "PGQP1要求100%检验，控制计划不是全检"))
            elif minimum is not None:
                _, quantity, per_cavity, _, _ = _sampling(size_text)
                if column is None or compact(size_text) in _PLACEHOLDERS:
                    constraints.append((False, "样本容量缺失"))
                elif quantity is None:
                    constraints.append((None, f"样本容量“{' '.join(size_text.split())}”读不出件数"))
                elif quantity < minimum and per_cavity:
                    constraints.append((None, f"样本容量“{' '.join(size_text.split())}”按腔计，腔数未知"))
                else:
                    constraints.append((quantity >= minimum, f"样本容量{quantity}小于PGQP1的{minimum}"))
            if maximum_hours is not None or required_unit is not None:
                _, _, _, hours, unit = _sampling(freq_text)
                if compact(freq_text) in _PLACEHOLDERS:
                    constraints.append((False, "频率缺失"))
                elif maximum_hours is not None and hours is not None:
                    constraints.append((hours <= maximum_hours, f"频率每{hours:g}小时一次，稀于PGQP1的每{maximum_hours:g}小时一次"))
                elif maximum_hours is None and unit is not None and unit == required_unit:
                    constraints.append((True, ""))
                elif maximum_hours is not None and hours is None and unit == "批":
                    # 修订 6: a plan sampling per batch cannot prove an interval of at most the PGQP1 hours.
                    written = " ".join(freq_text.split())
                    constraints.append((False, f"控制计划频率“{written}”不能和PGQP1的“每{maximum_hours:g}小时一次”对等，无法证明抽样间隔不超过{maximum_hours:g}小时"))
                else:
                    constraints.append((None, f"频率“{' '.join(freq_text.split())}”与PGQP1的写法单位不同，检查程序不能比较疏密"))
            verdicts.append((any_of((full, all_of(outcome for outcome, _reason in constraints))), [reason for outcome, reason in constraints if outcome is not True], source))
        # Multiple matching rows do not authorize selecting the row with the most favorable sampling.
        paired_states = {state for state, _, _ in verdicts}
        enough = paired_states.pop() if len(paired_states) == 1 else None
        if enough is True:
            continue
        if enough is False:
            failed.append(label + "：" + "；".join(f"{where_row}{'、'.join(why)}" for _state, why, where_row in verdicts[:3]))
        else:
            open_.append(label + "：对应行取值不唯一或不可比；" + "；".join(f"{where_row}{'、'.join(why)}" for state, why, where_row in verdicts if state is not True))
    if read.facts.limitation and unpaired:
        open_.extend(unpaired)
        unpaired.clear()
    if pg_gap:
        open_.append(pg_gap)
    if unpaired or failed:
        parts = []
        if unpaired:
            parts.append(f"{len(unpaired)}项按“特性名＋公差值”在控制计划中配对不上（按缺项判）：{'、'.join(unpaired[:10])}{'等' if len(unpaired) > 10 else ''}")
        if failed:
            parts.append(f"{len(failed)}项控制计划的样本容量或频率不及PGQP1：{'、'.join(failed[:8])}{'等' if len(failed) > 8 else ''}")
        if open_:
            parts.append(f"另{len(open_)}项检查程序不能比较，需人工复核：{'、'.join(open_[:3])}")
        return Verdict("NG", f"PGQP1规定样本容量或频率的特性共{len(specified)}项，" + "；".join(parts) + "。", None)
    if open_:
        return unable(f"PGQP1规定样本容量或频率的特性共{len(specified)}项，其中{len(open_)}项检查程序不能比较：{'、'.join(open_[:5])}，需人工复核。", None)
    return Verdict("PASS", f"PGQP1规定样本容量或频率的{len(specified)}项特性，控制计划对应行的样本容量与频率都等于或严于PGQP1。", None)
