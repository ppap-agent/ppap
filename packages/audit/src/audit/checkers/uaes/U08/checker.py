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
    _HISTORY,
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
from audit.checker_lib.uaes.diagnostic_sites import occurrence
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.identity import other_project
from audit.checker_lib.uaes.resources import control_plan, flowchart_counterpart, pfmea_counterpart, pgqp1
from audit.checker_lib.uaes.tables import sheet_extent
from audit.checker_lib.uaes.visual import controlled_stamp
from audit.clauses import UnreadableOriginal, Verdict, VerdictStatus, clause, ng, ok, read_failure, unable
from audit.contracts import DiagnosticPoint, EvidenceSource, UnreadPoint
from audit.engine.rule_engine import Decision, GuardStop, Sheet, Table
from audit.tools.audit_diagnostics import condition_failure, diagnosed, visual_witnesses
from audit.tools.batch import candidate_files, original_name
from audit.tools.compare import all_of, any_of, compact, same_unique
from audit.tools.quantity_ir import same_spec_text
from audit.tools.relations import matching_rows
from audit.tools.rules import require, rule_all

COUNTERPARTS = {
    _PFD: ("过程流程图", flowchart_counterpart),
    _PFMEA: ("PFMEA", pfmea_counterpart),
    _PGQP1: ("采购件质量计划（PGQP1）", pgqp1),
}


NAMES = ("CP产品特性", "CP过程特性")
SPECIFICATION = "CP规格公差"
CHARACTERISTIC_FIELDS = (*NAMES, SPECIFICATION)
CAPABILITY = ("spc", "控制图", "cpk", "ppk", "x-r", "x̄-r", "xbar", "均值极差", "单值移动极差", "i-mr")
CARRIERS = ("批次号", "批号", "炉号", "序列号", "流水号", "条码", "条形码", "二维码", "流转卡", "随工单", "lotno", "lotnumber", "batchno", "batchnumber", "serialno", "serialnumber")
NO_CPK = {"无", "/", "不要求", "无需", "否", "n/a", "na", "no", "notrequired"}
NO_DEVICE_FILLS = ("/", "n/a", "na")
TRACE_FORMS = "追溯标识方式（批次号／炉号／序列号／流转卡等）"
MARK_REQUIREMENT = "在“特性类型”“特殊特性”或“特殊特性分类”列下填写特性标记，“/”不算特性标记"
QUALITATIVE_BASIS = "特性名、文字验收要求、工序和等级都相同"
# The control plan rows read (read.plan): a row with only the operation's name, number or control method is not among them,
# so an absence said of these rows leaves the diagnosis incomplete.
PLAN_ROWS_READ = "“产品”“过程”“特殊特性”“产品/过程规格/公差”“评价/测量技术”任一栏有内容的行"
# CP:7 compares operations against those rows only, never against a row that only names an operation.
ABSENT_OPERATIONS = f"控制计划{PLAN_ROWS_READ}的工序名称/操作描述中未读到以下工序"
MARK_HEADINGS = {"特性类型", "特殊特性", "特殊特性分类", "特殊特性特性类型", "特性类型特殊特性"}


def _observed(key: str, requirement: str, observation: str, *operands: tuple[EvidenceSource, ...]):
    """An absent operand leaves this comparison unlocated; a neighbour cannot fill its evidence slot."""
    if not operands or not all(operands):
        return None
    return condition_failure(point_id=key, requirement=requirement, observation=observation, sources=tuple(s for group in operands for s in group))


def _said(text: Any, limit: int | None = 40) -> str:
    """The original's words on one line, shortened for an observation; whole (``limit=None``) where a requirement names
    them, since what to write must not be cut."""
    words = " ".join(str(text or "").split())
    return words if limit is None or len(words) <= limit else words[:limit] + "…"


def _feature(name: str, spec: str) -> str:
    """A characteristic as the supplier wrote it, whole: its name, and its specification unless the name carries it."""
    name, spec = " ".join(str(name or "").split()), " ".join(str(spec or "").split())
    return _said(name if not spec or _fold(spec) in _fold(name) else f"{name} {spec}", None)


def _unseen(where: str, name: str, spec: str) -> str:
    """What feature_match returning False for every row shows: a name written with a reworded tolerance in one cell is not compared."""
    return f"{where}没有特性名为“{_said(name)}”、公差与“{_said(spec)}”相同的行"


def _anchors(read, places):
    groups = [read.anchor(place) for place in places]
    return tuple(src for group in groups for src in group) if all(groups) else ()


def _cells(read, sheet, places):
    groups = [read.window(sheet, r, c, r, c) for r, c in places]
    return tuple(src for group in groups for src in group) if all(groups) else ()


def _unread(key: str, scope: str, reason: str, sources: tuple[EvidenceSource, ...]):
    return UnreadPoint(point_id=key, scope=scope, reason=reason, sources=sources) if sources else None


def _headings(read, sheets):
    regions = []
    for sheet in sheets:
        row = read.section(sheet, "控制计划区").resolved.header_row
        regions.extend(read.window(sheet, max(1, row - 3), 1, min(sheet_extent(sheet)[0], row + 2), sheet_extent(sheet)[1]))
    return tuple(regions)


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
    rejected: dict[int, list[tuple[EvidenceSource, ...]]] = {way: [] for way in alternatives}
    # The heading band read for a way without its own column: shown only with the sentence saying the column is missing.
    headings: dict[int, list[tuple[EvidenceSource, ...]]] = {way: [] for way in alternatives}
    witnessed: dict[int, list[tuple[Any, int, int]]] = {way: [] for way in alternatives}
    # What the original shows for each alternative, in the supplier's words: no such column, or operations left without one.
    columnless: dict[int, list[str]] = {way: [] for way in alternatives}
    # A second-way heading in the first way's column is written there, but does not count as its own column.
    sharing: list[str] = []
    unfilled: dict[int, list[str]] = {way: [] for way in alternatives}
    count = 0
    unread_sheets = []
    # Without a usable step number, an operation row naming no characteristic is not among the masters: its resource is unread.
    partial = False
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
        named = [bool(cols) for cols in resource_cols]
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
        skipped = False
        if step := columns.get("CP工序号"):
            for idx in range(max(col.data_start_row for col in columns.values()), sheet_extent(sheet)[0] + 1):
                number = sheet.ws.cell(idx, step.header_col).value
                name = sheet.ws.cell(idx, op_col).value
                if name and number is not None and re.match(r"^(?:op\s*)?\d+(?:[.\-\s]|$)", str(number).strip(), re.I):
                    masters[idx] = str(name).strip()
                elif name and idx not in masters:
                    skipped = True
        if not masters:
            reason = f"控制计划“{sheet.title}”未能定位工序主行，不能按空范围通过"
            unread_sheets.append(reason)
            for findings in alternatives.values():
                findings.append(("UNABLE", reason))
            continue
        count += len(masters)
        partial = partial or ((not columns.get("CP工序号") or skipped) and any(len(cols) == 1 for cols in resource_cols))
        for way, cols in enumerate(resource_cols):
            if len(cols) != 1:
                if not cols:
                    headings[way].append(read.window(sheet, max(1, header - 3), 1, min(header + 2, sheet_extent(sheet)[0]), width))
                    (sharing if named[way] else columnless[way]).append(sheet.title)
                lacking = f"“{sheet.title}”未另设该类生产资源列" if named[way] else f"“{sheet.title}”表头未见列名恰为该类登记写法的生产资源列"
                alternatives[way].append(("UNABLE" if len(cols) > 1 else "NG", f"“{sheet.title}”未能唯一定位该类生产资源列" if cols else lacking))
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
                if status == "NG":
                    rejected[way].append(read.window(sheet, cell.row, cell.column, cell.row, cell.column))
                    # The observation quotes the operation name; its cell is shown beside the resource cell.
                    rejected[way].append(read.window(sheet, idx, op_col, idx, op_col))
                    unfilled[way].append(f"“{' '.join(name.split())}”" + (f"填“{_said(cell.value, 12)}”" if value else "空着"))
                alternatives[way].append((status, f"“{sheet.title}”{cell.coordinate}工序“{' '.join(name.split())}”生产资源" + (f"为“{cell.value}”" if cell.value else "未读到文字")))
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
    result = require(satisfied, passed=detail, failed=detail, unknown=detail)
    if result.status != "NG":
        return result
    # Many cells can refute one alternative; preserve them together, never as independent mandatory repairs.
    witnesses = [group for choices in rejected.values() for group in choices]
    shown = []
    for way, column in enumerate(("机器/装置/夹具/工装类的列", "生产资源列")):
        if columnless[way]:
            # Only the registered headings were looked for; a heading of the same kind under another title was not.
            titles_looked_for = "或".join(f"“{label}”" for label in scope.resource.columns[roles[way]].aliases)
            # Only said when the plan has no machine/fixture column either: then that column is what is missing.
            if way == 0 or columnless[0]:
                shown.append("、".join(f"“{title}”" for title in columnless[way]) + f"表头没有标为{titles_looked_for}的列")
        if columnless[way] and (way == 0 or columnless[0]) or sharing and way == 1:
            # The heading band is the evidence of a missing or shared column; it is not shown for a sentence not said,
            # so the cells to fill are not buried under the whole heading.
            witnesses.extend(headings[way])
        if unfilled[way]:
            shown.append(f"{column}中工序" + "、".join(unfilled[way][:5]) + ("等" if len(unfilled[way]) > 5 else ""))
    if sharing:
        shown.append("、".join(f"“{title}”" for title in sharing) + "表头的生产资源列与机器/装置/夹具/工装列是同一列")
    # Rows on an unconverted page of the plan were never read.
    complete = not partial and not read.facts.limitation and all(state == "NG" for problems in alternatives.values() for state, _ in problems)
    return diagnosed(
        result,
        _observed(
            "resource-alternatives",
            "在“机器/装置/夹具/工装”列逐工序填写，或设专门的生产资源列（生产资源／生产设备／工装设备等）逐工序填写：有设备的写设备；"
            "纯人工目视、手工去毛刺、自然冷却、手工包装等不依赖设备的工序填“手工”“工作台”“目视工位”或“/”“N/A”，不要空着",
            "；".join(shown),
            *witnesses,
        ),
        complete=complete,
    )


@clause("CP:2", title="同环节逐行核对追溯与实际取用顺序", formats=FORMATS, read=read_plan)
def clause_2(read: PlanFacts) -> Verdict:
    scope = read.scope
    rows = read.plan(scope)
    if not read.plan_column(scope, "CP规格公差"):
        if any("规格" in text or "规范" in text or "公差" in text for text in read.header_texts(scope)):
            result = unable("控制计划表头有规格/公差字样，但检查程序未能定位“产品/过程规格/公差”列，需人工复核。", None)
            return diagnosed(result, _unread("spec-column", "规格/公差列", result.reason, _headings(read, read.plan_sheets(scope))), complete=True)
        result = ng("控制计划表头未见含“规格”“规范”“公差”字样的列，追溯标识无处写明。", None)
        return diagnosed(
            result,
            _observed(
                "spec-column",
                f"设“产品/过程规格/公差”列，并在进料、出入库、出货环节的行写明{TRACE_FORMS}",
                "表头没有“规格”“规范”“公差”列",
                _headings(read, read.plan_sheets(scope)),
            ),
        )
    problems: list[str] = []
    unknown: list[str] = []
    notes: list[str] = []
    pending = []
    points: list[DiagnosticPoint | None] = []

    absent_stage = False
    for stage, _ in _STAGES:
        mine: list[PlanRow] = []
        possible: list[PlanRow] = []
        for row in rows:
            stages = {_stage(name) for name in row.owners()}
            if stage in stages:
                (mine if len(stages) == 1 else possible).append(row)
        if not mine:
            (unknown if possible else problems).append(f"未能确认{stage}环节行" if possible else f"{PLAN_ROWS_READ}中，未读到单独归入{stage}环节的行")
            if not possible:
                absent_stage = True
                words = dict(_STAGES)[stage]
                # Only these words were looked for; a name holding one of them was given to the stage listed before it.
                said = None
                if not any(word in _fold(name) for row in rows for name in row.owners() for word in words):
                    said = f"{PLAN_ROWS_READ}中，工序名称都不含" + "、".join(f"“{word}”" for word in words)
                points.append(
                    _observed(
                        f"stage:{stage}",
                        f"列出{stage}环节，并在该环节行的“产品/过程规格/公差”列写明{TRACE_FORMS}"
                        + ("" if stage == "进料" else "，并写明先进先出（FIFO）或等效的批次先后取用要求；“库龄不超过 N 天”等时限或效率类要求不算"),
                        said,
                        read.windows(rows, "工序名称", "CP工序号"),
                    )
                    if said
                    else None
                )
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
                unresolved = carrier is None or read.graphic_in_blank([row], SPECIFICATION)
                note = f"{stage}{where}规格/公差列未读到明确的追溯标识载体"
                (unknown if unresolved else problems).append(note)
                if not unresolved:
                    written = read.spanned(row, SPECIFICATION)
                    # The row's stage and operation say why this row needs a carrier at all.
                    operation = "、".join(dict.fromkeys(" ".join(name.split()) for name in row.owners()))
                    shown = f"{stage}环节工序“{operation}”的这一行，" + (f"规格/公差栏写“{_said(written)}”" if written.strip() else "规格/公差栏空着") + "，没写追溯标识方式"
                    points.append(
                        _observed(
                            f"carrier:{stage}:{row.where}",
                            f"该行“产品/过程规格/公差”列写明{TRACE_FORMS}；只写“可追溯”“按批次管理”不算",
                            shown,
                            read.windows([row], SPECIFICATION),
                        )
                    )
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
        return diagnosed(ng("；".join(problems + unknown + notes) + "。", None), *points, complete=not unknown and not pending and not absent_stage and not read.facts.limitation)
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
            note = f"{stage}{row.where}未确认先入批次先领/先发的现行要求"
            (unknown if graphics else problems).append(note)
            if not graphics:
                other = next((fact.quote for fact in facts if fact.kind == "different_order"), None)
                mentioned = next((fact.quote for fact in facts if fact.kind == "mention"), None)
                shown = (
                    f"写的取用顺序是“{_said(other)}”，不是先进先出"
                    if other
                    else f"写有“{_said(mentioned)}”，不是现行的先进先出或批次先后取用要求"
                    if mentioned
                    else "该行没有写先进先出或批次先后取用要求"
                )
                points.append(
                    _observed(
                        f"order:{stage}:{row.where}",
                        "该行写明先进先出（FIFO）或等效的批次先后取用要求；“库龄不超过 N 天”“库存天数”“保质期”“周转率”等时限或效率类要求不算",
                        shown,
                        # Every cell the model read, each at its own place: a quoted cell outside the role columns included.
                        # One unplaceable cell leaves the whole source unlocated, never a narrower one.
                        _cells(read, row.sheet, [(r, c) for _, r, c in fields.values()]),
                    )
                )
    condition = all_of((not problems, None if unknown else True))
    detail = "；".join(problems + unknown + notes) + "。"
    return diagnosed(require(condition, passed=detail, failed=detail, unknown=detail), *points, complete=bool(points) and not unknown and not read.facts.limitation)


@clause("CP:3", title="量产SOP类型及真实受控章", formats=FORMATS, read=read_plan)
def clause_3(read: PlanFacts) -> Verdict:
    scope = read.scope
    checked, unseen, where, type_sources = read.plan_type(scope)
    # A PDF is read through converted tables, whose sheet and cell names are not the user's.
    at = "" if str(read.doc.path).lower().endswith(".pdf") else f"（{where}）"
    if not where:
        return unable("控制计划未能读出类型选项（样件/试生产/量产）的勾选，尚不能确认是否为量产/SOP控制计划，需人工复核。", None)
    if len(checked) != 1:
        written = "、".join(" ".join(text.split()) for text in checked) or "无"
        result = unable(f"控制计划类型选项{at}没有唯一的勾选（勾选：{written}），尚不能确认类型，需人工复核。", None)
        return diagnosed(result, _unread("type-selection", "原件所选控制计划类型", result.reason, type_sources), complete=True)
    written = " ".join(checked[0].split())
    production = require(
        _plan_stage(checked[0]) == "production",
        passed=f"控制计划类型为“{written.split('(')[0]}”{at}",
        failed=f"控制计划类型为“{written}”{at}，不是量产/SOP。",
        unknown=f"未能确认控制计划类型{at}，需人工复核。",
    )
    if production.status != "PASS":
        if unseen:
            result = unable(f"类型字段{at}写有“{written}”，但另有类型值或选项无法确定，不能认定唯一类型。", None)
            return diagnosed(result, _unread("type-selection", "控制计划类型", result.reason, type_sources))
        if production.status != "NG":
            return production
        # This proves the type defect, but does not read the independent stamp obligation.
        return diagnosed(production, _observed("production-type", "控制计划类型选“量产”或“SOP”", f"控制计划类型为“{written}”", type_sources))
    before_stamp = tuple(read.facts.reads.sources)
    before_visual = len(read.facts.reads.visual_observations)
    absent = read.pdf_without_stamp()
    mark = ng(absent, None) if absent else controlled_stamp(read.doc, read.target, read.facts.reads, unreadable_fails=False)
    if mark.status in {"UNABLE", "ERR"}:
        return mark
    # A known absent stamp is a defect even if another selection could not be observed.
    unique_selection = None if unseen else True
    condition = all_of((unique_selection, mark.status == "PASS"))
    reason = f"{production.reason}；{mark.reason}"
    pending = f"控制计划类型为“{checked[0]}”，但选项“{unseen[0]}”的勾选框在原件中不可读{at}，尚不能确认唯一为量产；{mark.reason}" if unseen else ""
    result = require(condition, passed=reason, failed=reason, unknown=pending)
    if mark.status == "NG":
        witnesses = (
            tuple(source for source in read.facts.reads.sources if source not in before_stamp)
            if absent
            else visual_witnesses(read.facts.reads.visual_observations[before_visual:], "controlled_stamp", False)
        )
        return diagnosed(result, _observed("controlled-stamp", "控制计划上盖受控章", "没有受控章", witnesses), complete=not unseen)
    return result


@clause("CP:4", title="特性类型列实际特性标记", formats=FORMATS, read=read_plan)
def clause_4(read: PlanFacts) -> Verdict:
    scope = read.scope
    role = "CP特殊特性"
    sheets = read.plan_sheets(scope)
    columns = [read.section(sheet, "控制计划区") for sheet in sheets]
    named: set[str] = set()
    for section in columns:
        heading = read.heading_at(section, role)
        named.add(_said(heading, 20) if heading is not None else "")
        if heading is None:
            continue
        # Only the Chinese wording names the column: the English gloss, slashes and line breaks do not.
        if _cjk(heading) not in MARK_HEADINGS:
            result = unable(f"控制计划的特性标记列名为“{' '.join(heading.split())}”，与条文的“特性类型”“特殊特性”相近但未登记，按条文交人工确认，不直接当作该列已具备。", None)
            return diagnosed(result, _unread("mark-role", "该列是否表示条款定义的特性标记", result.reason, _headings(read, sheets)), complete=True)
    rows = read.plan(scope)
    if not any(role in section.columns(optional=(role,)) for section in columns):
        heads = read.header_texts(scope)
        close = any(word in text.replace("/", "") for text in heads for word in ("特殊特性", "特性类型", "特性分类", "特性类别"))
        result = require(
            None if close else False,
            passed="",
            failed="控制计划表头未见含“特殊特性”“特性类型”“特性分类”“特性类别”字样的列。",
            unknown="控制计划表头有特殊特性/特性类型字样，但检查程序未能定位该列，需人工复核。",
        )
        window = _headings(read, sheets)
        point = (
            _unread("mark-column", "特性标记列", result.reason, window)
            if close
            else _observed(
                "mark-column",
                "设“特性类型”“特殊特性”或“特殊特性分类”列，并在该列下填写特性标记，“/”不算特性标记",
                "表头没有“特殊特性”“特性类型”“特性分类”“特性类别”列",
                window,
            )
        )
        return diagnosed(result, point, complete=True)
    # “/” only says nothing is filled in: it is no mark (CP:4 修订 6).
    marked = [row for row in rows if compact(row.cells.get(role)) not in _PLACEHOLDERS]
    slashed = [row for row in rows if compact(row.cells.get(role)) == "/"]
    # A mark drawn as a symbol picture or strokes converts to an empty cell, never to a written “/”.
    graphic = read.graphic_in_blank([row for row in rows if not compact(row.cells.get(role))], role) if not marked else None
    examples = "、".join(f"{read.at(row, role)}“{row.cells[role]}”" for row in marked[:3])
    only_slash = f"（其中{len(slashed)}行只填“/”，“/”不算特性标记）" if slashed else ""
    result = require(
        True if marked else None if graphic else False,
        passed=f"控制计划“特性类型/特殊特性”列有{len(marked)}行写有特性标记，如{examples}。",
        failed=f"控制计划“特性类型/特殊特性”列在读到的{len(rows)}个特性行中均未读到文字形式的特性标记{only_slash}，请在该列为特殊特性行填写特性标记。",
        unknown=f"控制计划{graphic}特性类型格内有图形或无法对应原页位置，检查程序未能读取标记，需人工复核。",
    )

    if marked:
        return result
    window = read.windows(rows, role)
    # One heading names the column only where every plan sheet calls it so.
    column = f"“{next(iter(named))}”列" if len(named) == 1 and "" not in named else "特性类型/特殊特性列"
    # Every cell here is empty or a placeholder (“/”“—”“无”…); name what is written, never call it empty.
    fills = list(dict.fromkeys(_said(row.cells.get(role), 8) for row in rows if compact(row.cells.get(role))))
    written = "、".join(f"“{text}”" for text in fills[:3]) + ("等" if len(fills) > 3 else "")
    shown = (
        f"{column}的特性行都没有写特性标记"
        if not fills
        else f"{column}的{len(rows)}个特性行都只填{written}"
        if all(compact(row.cells.get(role)) for row in rows)
        else f"{column}的特性行空着或只填{written}"
    )
    point = _unread("mark", "特性标记", result.reason, window) if graphic else _observed("mark", MARK_REQUIREMENT, shown, window)
    # Pictures and shapes are looked for in PDF originals only; a workbook's drawn marks stay unread.
    # An unconverted page of the PDF holds characteristic rows that were not read.
    return diagnosed(result, point, complete=read.doc.path.suffix.lower() == ".pdf" and not read.facts.limitation)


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
        + "标了特殊特性、写了定量规格，评价测量技术、频率、控制方法未见现行的过程能力管控要求，请供应商核实是否需要补充SPC等过程能力管控。"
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

    def unread_identity(row: PlanRow) -> bool:
        # Text only: a manufacturing row naming a characteristic whose mark or specification has no text.
        if not filled(row, *NAMES) or temperature(row) or not any(_manufacturing(name) for name in row.owners()):
            return False
        if filled(row, "CP特殊特性"):
            return not filled(row, "CP规格公差")
        return _spec_like(read.spanned(row, "CP规格公差")) and dimension(row)

    states = [(row, identified(row)) for row in rows]
    racetracks = [row for row, state in states if state is True]
    if not racetracks:
        undecided = [row for row, state in states if state is None]
        if undecided:
            result = unable(f"{read.at(undecided[0], '工序名称')}等{len(undecided)}个标有特殊特性的尺寸行未能确定所属工序，检查程序不能判断是否为跑道尺寸行。", None)
            return diagnosed(result, _unread("operation-scope", "尺寸行所属工序", result.reason, read.windows(undecided, "工序名称")), complete=True)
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
                f"提示：{len(incomplete)}个加工/制造行标有特殊特性、规格有数值，但“产品/过程特性”栏未读到文字（如{examples}），"
                "这些行不算跑道尺寸行；请供应商在控制计划补写特性名称，或在提交说明中书面确认该零件没有定量尺寸特性。"
            )
        return with_reminder(Verdict("NA", f"不适用：逐行核查读到的控制计划行，未发现加工/制造工序中“产品/过程特性”“特殊特性”“规格/公差”三列均有内容的定量尺寸行，本条不适用。{hint}", None))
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
    points = []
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
        points.append(
            _observed(
                f"capability:{row.where}",
                "该跑道尺寸行的“评价测量技术”“频率”“控制方法”中至少一列写明 SPC／控制图／X-R／Cpk／Ppk 等过程能力管控要求",
                f"“{_said(read.spanned(row, *NAMES))}”的评价测量技术、频率、控制方法中没有写 SPC、控制图、X-R、Cpk、Ppk 等",
                # The quoted characteristic name is shown too, not only the three columns searched.
                read.windows([row], *NAMES),
                read.windows([row], *control_roles),
            )
        )
    if not verified:
        return with_reminder(unable("；".join(dict.fromkeys(opened)), None))
    listed = "、".join(verified[:8]) + ("等" if len(verified) > 8 else "")
    tail = "；另有待核实项：" + "；".join(dict.fromkeys(opened)) if opened else "。"
    return with_reminder(
        diagnosed(
            ng(
                f"控制计划读到的加工/制造工序行中共{len(racetracks)}个跑道尺寸行，其中{len(verified)}行的评价测量技术/频率/控制方法未见现行的SPC、控制图或Cpk/Ppk管控要求：{listed}{tail}"
                "请在这些行的评价测量技术、频率或控制方法栏写明SPC、控制图或Cpk/Ppk管控要求。",
                None,
            ),
            *points,
            # A row not known to be a race-track row, and not known to state a capability control, was not checked;
            # nor was one whose mark or specification cell has no text, for a symbol or specification may be drawn there.
            complete=not opened
            and not read.facts.limitation
            and not ambiguous
            and len(verified) == len(lacking)
            and not any(state is None and capability(row) is not True for row, state in states)
            and not any(state is False and capability(row) is not True and unread_identity(row) for row, state in states),
        )
    )


@clause("CP:6", title="独立表头字段、图纸身份与最后变更履历日期", formats=FORMATS, read=read_plan)
def clause_6(read: PlanFacts) -> Verdict:
    scope = read.scope
    sheets = read.plan_sheets(scope)
    headers = [(sheet, read.section(sheet, "控制计划区").resolved.header_row - 1) for sheet in sheets]
    values, missing, empty, open_fields = {}, [], [], []
    is_pdf = str(read.doc.path).lower().endswith(".pdf")
    baseline_places: tuple[Place, ...] = ()

    def drawing_date(part, name, project):
        """Never use the date of a different part, name, project, or an ambiguous drawing version."""
        nonlocal baseline_places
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
            read.wrong_drawings(part, drawings)
            listed = "、".join(f"“{title}”（{field}{'、'.join(sorted(numbers))}）" for title, numbers, field in others)
            return False, f"同批次没有物料编号“{part}”的图纸独立文件：同批图纸{listed}与控制计划物料编号不同{lists}，第3项不满足", None
        if not name:
            return None, "控制计划未能确定零件名称，不能选择同物料、同名称图纸", None
        maybe, matched = list(unread), []
        for item in same:
            places = {}
            path = Path(str(item.file_url))
            try:
                if path.suffix.lower() == ".pdf":
                    data = read._drawing_pdf(item)
                elif path.suffix.lower() in {".xlsx", ".xlsm", ".xls"}:
                    data = read._drawing_spreadsheet(scope, item, places=places)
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
            latest = max(d for d in dates if d is not None)
            signer = "approved" if data["approved"] and data["review"] and data["drawn"] else "review"
            roles = ("issue", signer) if data["issue"] or signed else ("drawn",)
            sites = tuple(place for role in roles for value, place in places.get(role, ()) if _date(value) == latest)
            matched.append((original_name(item), latest, sites))
        if len(matched) == 1 and not maybe:
            drawing, d, baseline_places = matched[0]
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
    header_points: list[DiagnosticPoint | None] = []
    unstated = False
    differing = False
    raw_part = unique([pair for pair in observed["零件号"] if str(pair[1]) not in shared])
    for field, readings in observed.items():
        separate = [pair for pair in readings if str(pair[1]) not in shared]
        if readings and not separate:
            open_fields.append(f"“{field}”与其他表头字段共用值格{read.facts.named(readings[0][1])}，未能分别取证")
            continue
        readings = separate
        value = unique(readings)

        # A plan number equal to the part number counts as a missing field (修订 6 text), not as an empty one.
        same_as_part = bool(field == "控制计划编号" and value is not None and raw_part and value == raw_part)
        # “/”“N/A”“—” in the plan number field are not filled in and also count as a missing field;
        # different real numbers in several places are differing contents, not an unfilled field.
        fills = [text for text, _ in readings if _fold(text)]
        placeholder = field == "控制计划编号" and value is None and bool(fills) and all(_fold(text) in _PLACEHOLDERS for text in fills)
        number_unfilled = same_as_part or placeholder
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
            fill = next((text for text, _ in readings if _fold(text)), "")
            shown = f"“{field}”填“{_said(fill, 12)}”" if fill else f"“{field}”格空着"
            header_points.append(_observed(f"header:{field}", f"表头“{field}”格填写内容", shown, tuple(src for _, place in readings for src in read.anchor(place))))
            read.facts.named(readings[0][1])
        else:
            missing.append(f"{field}（所填内容视为未填）" if number_unfilled else field)
            area = (
                tuple(src for _, place in readings for src in read.anchor(place)) if readings else tuple(src for sheet, end in headers for src in read.window(sheet, 1, 1, end, sheet_extent(sheet)[1]))
            )
            compared: tuple[tuple[EvidenceSource, ...], ...] = ()
            if same_as_part:
                shown = f"“控制计划编号”填“{_said(raw_part, 20)}”，与“零件号”格所填相同"
                # The part-number cells compared against are shown too, not only the plan number.
                compared = (_anchors(read, [place for _, place in observed["零件号"] if str(place) not in shared]),)
            elif placeholder:
                shown = f"“控制计划编号”填“{_said(fills[0], 12)}”"
            elif readings:
                # Differing contents in a present, filled field: the requirement below is already met there,
                # so no repair is stated and the diagnosis does not cover this field. (The reader may take a
                # neighbouring column heading for a value: what it read is not quoted to the supplier.)
                missing[-1] = f"{field}（多处写有不同内容）"
                differing = True
                unstated = True
                read.facts.named(readings[0][1])
                continue
            else:
                shown = f"表头没有“{field}”栏"
            wanted = (
                "表头设“控制计划编号”栏，填写能唯一定位本份计划的编号；“/”“N/A”“—”、与零件号相同或只在页眉文件名中出现的，均视为未填"
                if field == "控制计划编号"
                else f"表头设“{field}”栏"
                if field == "受控日期/创建日期/修订日期"
                else f"表头设“{field}”栏并填写"
            )
            header_points.append(_observed(f"header:{field}", wanted, shown, area, *compared))
            if readings:
                read.facts.named(readings[0][1])
    # The severity follows the missing field cells only; any empty content alone is “重要”.
    severity = "致命" if len(missing) >= 3 else "重要"
    header_problems = []
    if missing:
        kinds = "独立表头字段未见以登记标签命名的字段格、视为未填或多处内容不一" if differing else "独立表头字段未见以登记标签命名的字段格或视为未填"
        header_problems.append(f"{kinds}：{'、'.join(missing)}（{len(missing)}项）")
    if empty:
        header_problems.append(f"表头字段未读到有效内容：{'、'.join(empty)}")
    # Only a missing cell or unfilled content has a repair here; differing contents already have a filled field cell.
    fixable = empty or any(not item.endswith("（多处写有不同内容）") for item in missing)
    repair = ("，请在控制计划表头补齐缺失或未填的字段并填写内容" if differing else "，请在控制计划表头补齐这些字段并填写内容") if fixable else ""
    headers_present = require(
        not header_problems,
        passed="表头独立字段齐全",
        failed="；".join(header_problems) + f"（严重程度：{severity}）{repair}",
        unknown="",
    )
    headers_present = diagnosed(headers_present, *header_points, complete=bool(header_points) and not open_fields and not unstated)
    history = read._history(scope)
    readable_history = require(
        None if history.state == "unread" else history.state not in {"absent", "empty"},
        passed="已核对变更履历",
        failed=(
            "控制计划未读出带日期的变更履历记录"
            if history.state == "empty"
            else "控制计划工作表名和单元格中均未见" + "、".join(f"“{token}”" for token in _HISTORY if _cjk(token)) + "字样，未读到变更履历"
        )
        + "；表头日期不能替代最后一条变更日期，第4项不满足",
        unknown="未能完整读取控制计划变更履历最后一条记录的日期",
    )
    if readable_history.status == "NG":
        areas = tuple(src for ws in scope.workbook.worksheets for src in read.window(Sheet(scope, ws), 1, 1, ws.max_row, ws.max_column))
        # “empty”: a revision-log title or header was found, but no dated record was recognised under it.
        titles = "、".join(f"“{token}”" for token in _HISTORY if _cjk(token))
        shown = "变更履历中没有写日期的记录" if history.state == "empty" else f"没有{titles}"
        readable_history = diagnosed(
            readable_history,
            _observed("change-history", "附变更履历，最后一条记录写明日期，且不早于图纸文件中的日期", shown, areas),
            complete=history.state == "absent",
        )
    project = unique([pair for sheet, end in headers for pair in read._fields(sheet, control_plan.PROJECT_LABELS, stop=end)])
    baseline = None
    identity: Verdict | None = None
    drawing_reason = ""
    # A proved header or history failure ends the reading: the batch drawings (items 3 and 4) are not opened.
    if headers_present.status != "NG" and readable_history.status != "NG":
        try:
            state, drawing_reason, baseline = drawing_date(raw_part, values.get("零件名称"), project)
            identity = require(state, passed=drawing_reason, failed=drawing_reason, unknown=drawing_reason)
        except (GuardStop, UnreadableOriginal, OSError, RuntimeError) as exc:
            identity = read_failure(exc)
            drawing_reason = "图纸身份或日期核查未完成：" + identity.reason
            identity = replace(identity, reason=drawing_reason)
    checks = [headers_present, readable_history, *([identity] if identity is not None else [])]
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
        if checks[-1].status == "NG":
            checks[-1] = diagnosed(
                checks[-1],
                _observed(
                    "revision-date",
                    "变更履历最后一条的日期不早于图纸文件中的日期（同日可以）；图纸只列制图和审核日期时，不早于审核日期；同时写有制图、审核和批准日期时，不早于批准日期",
                    f"变更履历最后一条日期为{history.latest}，早于图纸日期{baseline}",
                    _anchors(read, baseline_places),
                    read.anchor(history.place),
                ),
                complete=True,
            )
    # Record the missing and unknown requirements independently; an unknown result never erases a defect.
    checks = [*(unable(reason, None) for reason in open_fields), *checks]
    decision = rule_all(*checks, passed=f"表头独立字段齐全；{drawing_reason}；控制计划{change_place}最后一条变更日期{history.latest}不早于图纸。")
    failures = [check.reason for check in checks if check.status == "NG"]
    opened = [check.reason for check in checks if check.status == "UNABLE"]
    if identity is not None and identity.status == "ERR":
        # A technical issue still prevents sign-off; carry the proved requirements into its explanation.
        tail = "；已核实不符合：" + "；".join(failures) + "。" if failures else ""
        return replace(identity, reason=identity.reason.rstrip("。") + tail if tail else identity.reason)
    if decision.status == "NG":
        # Supplying the correctly identified drawing does not fix independent header or history defects.
        return replace(decision, reason="；".join(failures + opened) + "。", diagnostic_complete=decision.diagnostic_complete and identity is not None)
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
    plan_rows = read.plan(scope)
    operations = list(dict.fromkeys(row.operation for row in plan_rows if row.operation))
    gaps = []
    # Gaps whose name holds a list separator or starts with a negating character: never compared as one operation, so never said to be unread.
    uncompared: list[str] = []
    gap_points: list[DiagnosticPoint | None] = []
    operation_area = None

    def check(label, step, place):
        nonlocal operation_area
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
        # A name that holds a list separator, starts with a negating character or with "仅" (stripped from the plan's phrases only)
        # is never compared as one item: nothing can be said of the plan.
        comparable = not re.search(r"[，,；;、]", key) and not key.startswith(("仅", "不", "未", "非", "取消", "停止", "without", "not"))
        if step and covered is not True:
            gaps.append(f"{label}“{' '.join(step.split())}”")
            if not comparable:
                uncompared.append(gaps[-1])
            if operation_area is None:
                operation_area = read.windows(plan_rows, "工序名称")
            written = " ".join(step.split())
            document = "PGQP1" if label == "PGQP1工艺" else label
            noun = "工艺" if label == "PGQP1工艺" else "工序"
            gap_points.append(
                _observed(
                    f"operation:{label}:{place}",
                    f"在控制计划“工序名称/操作描述”中列出并分析{document}的{noun}“{written}”（可用简称，不能用另一道工序代替）",
                    f"控制计划{PLAN_ROWS_READ}中，“工序名称/操作描述”没有“{written}”",
                    read.anchor(place),
                    operation_area,
                )
                if comparable
                else None
            )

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
        return [(str(row.value(column) or "").strip(), Place.of(f"{sheet.title}:{row.row_index}", sheet, row.row_index, name_col)) for row in rows]

    # Both source layouts use the same located-column scan, with a different sheet/section/role.
    counterpart_roles = (
        (_PFD, "过程流程图", flowchart_counterpart, "U08流程图", "U08流程区", "U08过程描述"),
        (_PFMEA, "PFMEA", pfmea_counterpart, "U08PFMEA", "U08PFMEA区", "U08PFMEA工序"),
    )
    # A missing file or an operation proved missing ends the reading: the later counterparts are not opened.
    unopened: set[str] = set()

    def proved(kind: str) -> bool:
        if missing or (gaps and not read.facts.limitation):
            unopened.add(kind)
        return kind in unopened

    for kind, label, layout, sheet_name, section_name, role in counterpart_roles:
        if kind not in found or proved(kind):
            continue
        with observe_independently(opened), read.reading(found[kind], layout.PDF_SPECS, tuple(sheet.canonical_name for sheet in layout.DOCUMENT[0])):
            for sheet in read.counterpart_sheets(scope, sheet_name, label):
                for step, place in steps(sheet, read.section(sheet, section_name), role):
                    check(label, step, place)
    if _PGQP1 in found and not proved(_PGQP1):
        with observe_independently(opened), read.reading(found[_PGQP1], pgqp1.PDF_SPECS, tuple(sheet.canonical_name for sheet in pgqp1.DOCUMENT[0])):
            for sheet in Table(scope).find_sheets("PGQP1", on_missing=Decision.IGNORE):
                for row in read.section(sheet, "U08关键工序区").rows("U08PGQP1工艺"):
                    check("PGQP1工艺", str(row.value("U08PGQP1工艺") or "").strip(), Place.of(f"{sheet.title}:{row.row_index}", sheet, row.row_index, row.columns["U08PGQP1工艺"].header_col))
    opened.extend(gap for kind, item in found.items() if kind not in unopened and (gap := read.facts.coverage_gap(item)))
    if read.facts.limitation and gaps:
        opened.append(read.facts.limitation)
        gaps.clear()
        gap_points.clear()
    note = f"（{'；'.join(notes)}）" if notes else ""

    def absent() -> list[str]:
        unread = list(dict.fromkeys(gap for gap in gaps if gap not in uncompared))
        rest = list(dict.fromkeys(gap for gap in gaps if gap in uncompared))
        parts = [f"{ABSENT_OPERATIONS}：{'、'.join(unread[:20])}{'等' if len(unread) > 20 else ''}"] if unread else []
        if rest:
            parts.append(f"以下工序名称含顿号、逗号、分号，或以“仅”“不”“未”“非”“取消”“停止”（英文 not、without）开头，检查程序未按单个工序比对：{'、'.join(rest[:20])}{'等' if len(rest) > 20 else ''}")
        return parts

    if missing:
        extra = "".join(f"；另{part}" for part in absent())
        extra += f"；另{'；'.join(opened)}，需人工复核" if opened else ""
        return diagnosed(ng("；".join(missing) + "，请补充缺项文件后复审" + extra + note + "。", None), *gap_points)
    if gaps:
        tail = "；另" + "；".join(opened) + "，需人工复核" if opened else ""
        # Only the rows read.plan returns were searched (PLAN_ROWS_READ): the diagnosis is never complete.
        return diagnosed(ng("；另".join(absent()) + f"{tail}{note}。", None), *gap_points)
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
    read.document_points[:] = [need for need in read.document_points if not str(getattr(need, "document", None) or need.point_id.removeprefix("part-mismatch:")).startswith("采购件质量计划")]
    if missing:
        extra = "；另" + "；".join(opened) + "，需人工复核" if opened else ""
        table = "（采购件质量计划须含PGQP1表）" if any("采购件质量计划" in text for text in missing) else ""
        return ng("；".join(missing) + f"，请补充缺项文件{table}后复审" + extra + "。", None)
    if opened and not found:
        return unable("；".join(opened) + "，需人工复核。", None)
    rows = read.plan(scope)
    gaps, differ = [], []
    gap_points: list[DiagnosticPoint | None] = []
    mismatch_points: list[DiagnosticPoint | None] = []
    target_area = None

    def unpaired(name, note, witnesses, *, source, spec, observation, basis="特性名和公差值都相同"):
        nonlocal target_area
        gaps.append(note)
        if observation is None or not _independent_name(name, spec):
            # A name that gives no key (a single letter) was never compared row by row: the gap stands, nothing is said of the rows.
            return
        if _spec_like(spec) and any(feature_match(row, name, spec) is True for row in rows):
            # Name and tolerance already stand together in one permitted column: the requirement below is met there, no repair is stated.
            return
        written = _feature(name, spec)
        if target_area is None:
            target_area = read.windows(rows, *CHARACTERISTIC_FIELDS, "工序名称")
        kind = "重要特性" if source == "PGQP1" else "标识的特性"
        requirement = f"在控制计划“产品”“过程”或“产品/过程规格/公差”列写明{source}{kind}“{written}”并分析" + (f"（{basis}）" if basis else "")
        gap_points.append(_observed(occurrence(f"pair:{name}", witnesses), requirement, observation, witnesses, target_area))

    def different(name, note, witnesses, matched, *, source, mark, observation):
        differ.append(note)
        requirement = f"控制计划对应行的特殊特性标识写成与{source}相同的“{mark}”（按写法逐字一致）"
        mismatch_points.append(_observed(occurrence(f"mark:{name}", witnesses), requirement, observation, witnesses, read.windows(matched, "CP特殊特性")))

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

    def pair(source, where, name, spec, mark, operation="", *, witnesses=()):
        # A repeated page heading or a footer (编号 No., a date) read as a table row names no characteristic.
        folded = _fold(name)
        if not folded:
            # A marked row whose characteristic cell is empty was not compared: the diagnosis does not cover it.
            if mark or spec:
                skipped.append(where)
            return
        if folded.rstrip(".") in {"编号no", "no", "序号"}:
            return
        if not re.search(r"[a-z一-鿿]", folded):
            # A marked characteristic written only as a dimension ("Φ10±0.1") names nothing to pair by; a bare footer number carries no mark.
            if re.search(r"\d", folded) and (mark or spec):
                opened.append(f"{source}{where}“{' '.join(name.split())}”中未读到文字特性名（只有数字和符号），检查程序不能配对")
            return
        if _spec_like(spec):
            matched = same_row(name, spec)
        else:
            if not any(_independent_name(name, spec) == _independent_name(row.cells.get(col), spec) for row in rows for col in NAMES):
                unpaired(
                    name,
                    f"{source}{where}“{name} {spec}”（控制计划产品特性、过程特性栏未见同名特性）",
                    witnesses,
                    source=source,
                    spec=spec,
                    observation=f"控制计划产品特性、过程特性栏中没有“{_said(name)}”",
                    # Only the flow chart's witnesses hold the source's operation cell; elsewhere the clause's own words suffice.
                    basis=QUALITATIVE_BASIS if source == "过程流程图" else None,
                )
                return
            if not (spec and operation and mark and _fold(spec) != _fold(name)):
                opened.append(f"{source}{where}“{name}”的文字验收要求、工序或标识尚未读全，不能仅凭名称配对")
                return
            same = same_row(name, spec)
            matched = [row for row in same if _fold(row.operation) == _fold(operation)]
            if not matched and any(not row.operation and _fold(operation) in {_fold(c) for c in row.candidates} for row in same):
                # A same-name row between operations may belong to this one: the gap stays, but nothing is said of the rows.
                gaps.append(f"{source}{where}“{' '.join((name + ' ' + spec).split())}”（同名同要求的行位于工序之间，未能确定是否属于“{' '.join(operation.split())}”工序）")
                return
        if not matched:
            written = " ".join((name + " " + spec).split())
            if _spec_like(spec):
                unpaired(
                    name,
                    f"{source}{where}“{written}”",
                    witnesses,
                    source=source,
                    spec=spec,
                    observation=f"控制计划中没有特性名为“{_said(name)}”、规格/公差为“{_said(spec)}”的行",
                )
            else:
                # Only rows under the source's own operation are compared. PGQP1's 对应工序 cell is no source of a point,
                # so its gap stays in the reason without a point.
                unpaired(
                    name,
                    f"{source}{where}“{written}”",
                    witnesses,
                    source=source,
                    spec=spec,
                    observation=None if source == "PGQP1" else f"控制计划“{_said(operation)}”工序中没有特性名为“{_said(name)}”、规格/公差为“{_said(spec)}”的行",
                    basis=QUALITATIVE_BASIS,
                )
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
            own = matched[0].cells.get("CP特殊特性")
            different(
                name,
                f"{source}{where}“{' '.join(name.split())}”标识“{mark}”，控制计划{read.at(matched[0], 'CP特殊特性')}" + (f"标识“{own}”" if own else "特殊特性栏未读到文字标识"),
                witnesses,
                matched,
                source=source,
                mark=mark,
                observation=f"控制计划“{_said(name)}”" + (f"标“{_said(own, 12)}”" if own else "特殊特性栏空着"),
            )

    def pair_dimension(source, where, dimension, key, mark, name):
        if not key or name is None:
            opened.append(f"{source}{where}的特性名称或尺寸图片未能完整读取")
            return
        if not _independent_name(name, dimension):
            gaps.append(f"{source}{where}“{dimension}”（未读到独立特性名，仅凭尺寸/框号不能配对）")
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
            own = matched[0].cells.get("CP特殊特性")
            differ.append(f"{source}{where}“{name} {dimension}”标识“{mark}”，控制计划{read.at(matched[0], 'CP特殊特性')}" + (f"标识“{own}”" if own else "特殊特性栏未读到文字标识"))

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
            differ.append(f"过程流程图{where}“{' '.join(name.split())}”标有图形符号（{meaning}），控制计划{read.at(matched[0], 'CP特殊特性')}特殊特性栏未读到文字标识")
        else:
            opened.append(f"过程流程图{where}“{' '.join(name.split())}”的图形符号（{meaning}）与控制计划标识“{matched[0].cells.get('CP特殊特性')}”是否一致，检查程序不能比较图形，需人工核对")

    # A pair proved missing or differently marked ends the reading: the later counterparts are not opened.
    unopened: set[str] = set()
    # Marked rows that named no characteristic to compare: they leave the verdict as it is but the diagnosis incomplete.
    skipped: list[str] = []

    def proved(kind: str) -> bool:
        if differ or (gaps and not read.facts.limitation):
            unopened.add(kind)
        return kind in unopened

    if _PFD in found:
        flow = found[_PFD]
        flow_pdf = str(flow.file_url).lower().endswith(".pdf")
        with observe_independently(opened), read.reading(flow, flowchart_counterpart.PDF_SPECS, tuple(sheet.canonical_name for sheet in flowchart_counterpart.DOCUMENT[0])):
            for sheet in read.counterpart_sheets(scope, "U08流程图", "过程流程图"):
                if proved(_PFD):
                    break
                section = read.section(sheet, "U08流程区")
                if scope.optional_column(section.resolved, "U08流程特殊特性") is None:
                    symbols = read.symbol_marks(flow, sheet, section)
                    if not symbols:
                        opened.append(f"过程流程图“{sheet.title}”表头未定位到登记写法的特殊特性列，也未读到有图例说明的特性符号（特性标识可能是图形），检查程序未能确认其中被标识的特性")
                        continue
                    columns = {column: section.column(column).header_col for column in ("U08流程产品特性", "U08流程过程特性") if scope.optional_column(section.resolved, column) is not None}
                    for row_index, meanings in sorted(symbols.items()):
                        for meaning in dict.fromkeys(meanings):
                            if meaning is None:
                                opened.append(f"过程流程图第{row_index}行特性编号栏的图形符号未读到图例说明，检查程序不能确定其含义")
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
                    if not any(_without_documents(str(row.value(name) or "").strip()) for name in names):
                        skipped.append(f"第{row.row_index}行")
                    for name in names:
                        value = _without_documents(str(row.value(name) or "").strip())
                        if value:
                            read.cite(sheet, row.row_index, row.columns[name].header_col)
                            used_cols = [row.columns[key].header_col for key in (name, "U08流程特殊特性", "U08过程描述") if key in row.columns]
                            pair(
                                "过程流程图",
                                f"第{row.row_index}行",
                                value,
                                _tolerance(value),
                                mark,
                                row.value("U08过程描述"),
                                witnesses=read.window(sheet, row.row_index, min(used_cols), row.row_index, max(used_cols)),
                            )
    operations = [_key(name) for name in read.operations(scope) if len(name) >= 2]

    def is_operation(name):
        key = _key(name)
        return bool(key) and any(key == operation or (len(key) >= 4 and (key in operation or operation in key)) for operation in operations)

    if _PFMEA in found and not proved(_PFMEA):
        fmea = found[_PFMEA]
        fmea_pdf = str(fmea.file_url).lower().endswith(".pdf")
        with observe_independently(opened), read.reading(fmea, pfmea_counterpart.PDF_SPECS, tuple(sheet.canonical_name for sheet in pfmea_counterpart.DOCUMENT[0])):
            for sheet in read.counterpart_sheets(scope, "U08PFMEA", "PFMEA"):
                if proved(_PFMEA):
                    break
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
                        # An operation name in 项目/功能 (V040) is no characteristic; whether another column names one is not read.
                        opened.append(f"PFMEA第{row.row_index}行分类“{mark}”所在行的项目/功能栏写“{_said(name, 20)}”，与控制计划工序名相同或一方包含另一方，检查程序未能确定被标识的特性")
                        continue
                    # The tolerance is written next to the characteristic (776/A40: the cell right of it), else inside it.
                    right = str(sheet.cell(row.row_index, column.header_col + 1).value() or "").strip() if column.header_col + 1 <= width else ""
                    spec = right if _spec_like(right) else _tolerance(name)
                    read.cite(sheet, row.row_index, column.header_col)
                    pair(
                        "PFMEA",
                        f"第{row.row_index}行",
                        name,
                        spec,
                        mark,
                        witnesses=read.window(sheet, row.row_index, min(column.header_col, classes), row.row_index, max(column.header_col + int(bool(right)), classes)),
                    )
    if _PGQP1 in found and not proved(_PGQP1):
        with observe_independently(opened):
            for name, spec, where, op, grade, keys in read.important(scope, found[_PGQP1]):
                pair("PGQP1", read.facts.named(where), name, spec, grade or None, op, witnesses=_anchors(read, (where, *keys)))
    opened.extend(gap for kind, item in found.items() if kind not in unopened and (gap := read.facts.coverage_gap(item)))
    if read.facts.limitation and gaps:
        opened.append(read.facts.limitation)
        gaps.clear()
        gap_points.clear()
    note = f"（{'；'.join(notes)}）" if notes else ""
    if gaps or differ:
        parts = []
        if gaps:
            parts.append(f"以下特性按“特性名＋公差值”在控制计划产品、过程、规格/公差列中配对不上：{'、'.join(gaps[:15])}{'等' if len(gaps) > 15 else ''}")
        if differ:
            parts.append(f"以下特性配对成功但特殊特性标识不一致：{'、'.join(differ[:10])}{'等' if len(differ) > 10 else ''}")
        if opened:
            parts.append("另" + "；".join(dict.fromkeys(opened)) + "，需人工复核")
        complete = not opened and not unopened and not skipped and len(gap_points) == len(gaps) and len(mismatch_points) == len(differ)
        return diagnosed(ng("；".join(parts) + note + "。", None), *gap_points, *mismatch_points, complete=complete)
    if opened:
        return unable("；".join(dict.fromkeys(opened)) + f"{note}，需人工复核。", None)
    return Verdict("PASS", f"过程流程图、PFMEA{'、PGQP1' if _PGQP1 in found else ''}的被标识特性都按“特性名＋公差值”在控制计划中配对成功且标识一致{note}。", None)


@clause("CP:9", title="PGQP1尺寸类特性出货检验覆盖", formats=FORMATS, read=read_plan)
def clause_9(read: PlanFacts) -> Verdict:
    scope = read.scope
    plan, why = read.plan_only(scope)
    if plan is None:
        return Verdict("NG", why + "，请补充后复审。", None)
    dimensions = [(name, spec, where, keys) for name, spec, where, _, _, keys in read.important(scope, plan) if _dimension(f"{name} {spec}")]
    if not dimensions:
        return unable("PGQP1重要特性清单中没有读出尺寸类特性，不能按空范围通过，需人工复核。", None)
    rows = read.plan(scope)

    def outgoing_(name):
        return any(word in compact(name) for word in ("出货检验", "outgoinginspection"))

    outgoing = [row for row in rows if outgoing_(row.operation)]
    if not outgoing:
        result = unable("控制计划中未找到出货检验工序，尚不能核对PGQP1尺寸是否在出货检验中，需人工复核。", None)
        return diagnosed(result, _unread("outgoing-scope", "控制计划出货检验工序范围", result.reason, read.windows(rows, "工序名称")), complete=True)
    between = [row for row in rows if any(outgoing_(name) for name in row.candidates)]
    absent: list[str] = []
    differ: list[str] = []
    open_: list[str] = []
    points = []
    outgoing_area = None
    for name, spec, where, keys in dimensions:
        # One row carries the item: its name and its specification are not gathered from different rows.
        compared = [feature_match(row, name, spec) for row in outgoing]
        if True in compared:
            read.facts.named(where)
            read.at(outgoing[compared.index(True)], *CHARACTERISTIC_FIELDS)
            continue
        if any(feature_match(row, name, spec) is not False for row in between):
            open_.append(f"“{name} {spec}”")
        else:
            label = f"{read.facts.named(where)}“{name} {spec}”"
            (differ if None in compared else absent).append(label)
            if None not in compared:
                if outgoing_area is None:
                    outgoing_area = read.windows(outgoing, "工序名称", *CHARACTERISTIC_FIELDS)
                expected = _anchors(read, (where, *keys))
                points.append(
                    _observed(
                        occurrence("outgoing", expected),
                        f"在控制计划“出货检验”工序的同一行，于“产品”“过程”或“产品/过程规格/公差”列写明PGQP1尺寸特性“{_feature(name, spec)}”并分析",
                        _unseen("出货检验工序中", name, spec),
                        expected if not read.facts.limitation else (),
                        outgoing_area,
                    )
                )
    if absent:
        extra = f"；另{len(differ)}项未能确定是否在出货检验工序同一行出现（名称或规格不能完整比对）：{'、'.join(differ[:5])}" if differ else ""
        listed = "、".join(absent[:15]) + ("等" if len(absent) > 15 else "")
        # Only the rows read are compared: an unread page of either original is named, never counted in.
        unread = list(dict.fromkeys(gap for gap in (read.facts.limitation, read.facts.coverage_gap(plan)) if gap))
        extra += f"；另{'；'.join(unread)}，需人工复核" if unread else ""
        return diagnosed(
            ng(
                f"PGQP1读到的{len(dimensions)}项尺寸类特性中，{len(absent)}项在读到的控制计划出货检验工序（{read.at(outgoing[0], '工序名称')}起）行中"
                f"未见同一行写有该特性名和相同公差：{listed}{extra}。",
                None,
            ),
            *points,
            complete=not differ and not open_ and not read.facts.limitation and not read.facts.coverage_gap(plan),
        )
    if differ or open_:
        text = []
        if differ:
            text.append(f"{len(differ)}项未能确定是否在出货检验工序同一行出现（名称或规格不能完整比对）：{'、'.join(differ[:8])}")
        if open_:
            text.append(f"{'、'.join(open_[:8])}与出货检验相邻、原件没有分隔线的行未能排除对应")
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
    operands: tuple[Place, ...]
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
    for _, fields, _ in audit:
        item = _audit_item(fields)
        readings.append(None if item is None else [item])
    pending = [i for i, facts in enumerate(readings) if facts is None]
    for i, facts in zip(pending, _read_rows("cp_product_audit_item", [audit[i][1] for i in pending], _AUDIT_PROMPT, AuditReading), strict=True):
        readings[i] = facts
    for (where, fields, field_places), facts in zip(audit, readings, strict=True):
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
                tests.append(AuditTest(fact.name, frozenset(keys - {""}), fields, note, annual, field_places, fact.kind in ("type_test", "annual_material")))
            else:
                if fact.kind == "dimension_only_excluded":
                    dimension_only.append(note)
                notes.append(note)
    rows = read.plan(scope) if tests else []
    covered: dict[int, str] = {}
    near: dict[int, str] = {}
    # What the nearest row shows, for the supplier: the same fact as `near` without the converted row position.
    shown: dict[int, str] = {}
    # Items some row names and analyses, failed only by a frequency that is not annual. The clause asks for
    # the item and its analysis, not an annual frequency, so no repair is stated for them (owner ruling pending).
    frequency_only: set[int] = set()

    def close(i: int, row: PlanRow, named: dict[str, tuple[str, int, int]], what: str, *, frequency: bool = False) -> None:
        if frequency:
            frequency_only.add(i)
        near.setdefault(i, f"控制计划{row.where}列出了该项，但{what}")
        # Quote the plan's own cell: the item was found by a part of its name or translation, not by the PGQP1 wording.
        shown.setdefault(i, f"控制计划一行写有“{_said(next(iter(named.values()))[0])}”，但{what}")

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
                close(i, row, named, f"同一行{'、'.join(ANALYSIS_LABELS)}空着")
                continue
            frequency = analysis["CP频率"][0] if "CP频率" in analysis else ""
            if test.annual and not _annual(frequency):
                if not frequency.strip():
                    close(i, row, named, "同一行频率空着，没有写明每年", frequency=True)
                elif PER_BATCH.search(_fold(frequency)):
                    close(i, row, named, f"同一行频率为“{frequency.strip()}”，未写明每年", frequency=True)
                else:
                    open_rows.append((i, row, {**named, "CP频率": analysis["CP频率"]}))
                continue
            cells = {**named, **analysis}
            for _, r, c in cells.values():
                read.cite(row.sheet, r, c)
            covered[i] = f"控制计划{row.where}：" + "；".join(dict.fromkeys(v[0].strip() for v in cells.values()))
    # Only a frequency the rules cannot place is read, and only for an item no row has covered.
    open_rows = [(i, row, cells) for i, row, cells in open_rows if i not in covered]
    # What an item left undecided shows: the row and its frequency, never an absent item.
    unchecked: dict[int, str] = {}
    for i, row, cells in open_rows:
        unchecked.setdefault(i, f"控制计划{row.where}列出了该项，频率写“{cells['CP频率'][0].strip()}”，未确认是否为每年")
    undecided: set[int] = set()
    incomplete = len(covered) < len(tests) and (
        not rows
        or not any(read.plan_column(scope, k) for k in CHARACTERISTIC_FIELDS)
        or not any(read.plan_column(scope, k) for k in ANALYSIS)
        or any(read.graphic_in_blank(rows, k) for k in (*CHARACTERISTIC_FIELDS, *ANALYSIS))
        or read.facts.limitation
    )
    open_ids = {i for i, _, _ in open_rows}
    if not incomplete and any(test.defined and i not in covered and i not in open_ids for i, test in enumerate(tests)):
        # A defined item is already proved absent: the other items' frequencies are not read; they stay undecided.
        undecided |= open_ids
        open_rows = []
    sources = [{"PG项目名": tests[i].name, **{"PG原" + k: v for k, v in tests[i].pg.items()}, **_text(cells)} for i, _, cells in open_rows]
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
            close(i, row, {k: v for k, v in cells.items() if k != "CP频率"}, f"同一行频率写“{cells['CP频率'][0].strip()}”", frequency=True)
    absent: list[str] = []
    unstated = False
    points = []
    area = None
    for i, test in enumerate(tests):
        if i in covered:
            notes.append(f"{test.note}{'' if test.defined else '（类别未明确，控制计划同一行已列出并分析）'}；{covered[i]}")
            continue
        found = near.get(i) or unchecked.get(i, "未在控制计划指定列读到同一行对应的项目及分析")
        if not test.defined:
            unknown.append(f"{test.note}（类别未明确）；{found}")
        else:
            unresolved = incomplete or i in undecided
            detail = f"{test.note}；{found}"
            (unknown if unresolved else absent).append(detail)
            if unresolved:
                continue
            if i in frequency_only:
                unstated = True
                continue
            # The point asks for the item and its analysis; a yearly PGQP1 period also fails a frequency that is not yearly.
            unstated = unstated or test.annual
            if area is None:
                area = read.windows(rows, *CHARACTERISTIC_FIELDS, *ANALYSIS)
            wanted = f"在控制计划同一行的“产品”“过程”或“产品/过程规格/公差”列写明PGQP1产品审核要求“{_said(test.name, None)}”，并在评价测量技术、频率或控制方法写明分析"
            seen = shown.get(i, f"控制计划“产品”“过程”“产品/过程规格/公差”列中没有“{_said(test.name)}”")
            points.append(_observed(f"product-test:{i}", wanted, seen, _anchors(read, test.operands), area))
    if gap := read.facts.coverage_gap(plan):
        unknown.append(gap)
    # 修订 6: a PGQP1 that only requires an annual dimension re-check, explicitly not a type test, passes; it is not NA.
    status: VerdictStatus = "NG" if absent else "UNABLE" if unknown else "PASS" if tests or dimension_only else "NA"
    prefix = "产品审核表未定义本条范围内的型式试验或年度材质检测：" if status == "NA" else ""
    if status == "PASS" and not tests:
        prefix = "PGQP1只规定年度尺寸复核，且明确不是型式试验或年度材质检测，本条判通过："
    return diagnosed(Verdict(status, prefix + "；".join(absent + unknown + notes) + "。", None), *points, complete=bool(absent) and not unknown and not unstated)


@clause("CP:11", title="图纸CPK特殊尺寸在控制计划频次中受SPC管控", formats=FORMATS, read=read_plan)
def clause_11(read: PlanFacts) -> Verdict:
    scope = read.scope
    state, reference, listed = read.drawing_inventory(scope, columns=("name", "specification", "cpk"))
    if state is False:
        return ng(reference, None)
    rows = read.plan(scope)
    failures, unopened, examined = [], [], 0
    points = []
    area = None
    for index, feature in enumerate(listed):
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
                failures.append(f"{label}：控制计划中未见特性名单独写作“{_said(feature.name)}”、且公差相同的行")
                if area is None:
                    area = read.windows(rows, *CHARACTERISTIC_FIELDS)
                written = _feature(feature.name, feature.specification)
                points.append(
                    _observed(
                        f"drawing-item:{index}",
                        f"控制计划设图纸特性“{written}”的对应行，并在其“频率/频次”写明 SPC 管控（X-R 图／SPC／控制图）",
                        _unseen("控制计划中", feature.name, feature.specification),
                        _anchors(read, feature.operands),
                        area,
                    )
                )
            continue
        for row in pairs:
            read.at(row, "CP产品特性", "CP过程特性", "CP规格公差")
        if len(pairs) != 1:
            unopened.append(f"{label}在控制计划有多行同名同规格，尚不能唯一确定对应的频率要求")
            continue
        spc_terms = ("spc", "控制图", "x-r", "x̄-r", "xbar-r")
        asserted = _asserted_term(read.spanned(pairs[0], "CP频率"), spc_terms)
        if asserted is False:
            failures.append(f"{label}对应控制计划{read.at(pairs[0], 'CP频率')}的频率/频次未见现行的SPC、控制图或X-R字样")
            frequency = read.spanned(pairs[0], "CP频率")
            points.append(
                _observed(
                    f"frequency:{index}",
                    "对应行的“频率/频次”写明 SPC 管控（X-R 图／SPC／控制图）",
                    f"“{_said(feature.name)}”对应行的频率/频次" + (f"写“{_said(frequency)}”" if frequency.strip() else "空着"),
                    _anchors(read, feature.operands),
                    read.windows(pairs, "CP频率"),
                )
            )
        elif asserted is None:
            unopened.append(f"{label}对应控制计划{read.at(pairs[0], 'CP频率')}提及SPC，但未能确定当前是否使用")
    if failures:
        return diagnosed(ng(f"图纸“{reference}”：" + "；".join(failures[:6]) + "。", None), *points, complete=not unopened and not read.facts.limitation)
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
    points = []
    area = None
    for index, feature in enumerate(listed):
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
                failures.append(f"{label}：控制计划中未见特性名单独写作“{_said(feature.name)}”、且公差相同的行")
                if area is None:
                    area = read.windows(rows, *CHARACTERISTIC_FIELDS)
                written = _feature(feature.name, feature.specification)
                points.append(
                    _observed(
                        f"drawing-item:{index}",
                        f"在控制计划“产品”“过程”或“产品/过程规格/公差”列写明图纸特殊特性“{written}”并分析",
                        _unseen("控制计划中", feature.name, feature.specification),
                        _anchors(read, feature.operands),
                        area,
                    )
                )
            continue
        for row in pairs:
            read.at(row, "CP产品特性", "CP过程特性", "CP规格公差")
    if failures:
        return diagnosed(ng(f"图纸“{reference}”：" + "；".join(failures[:6]) + "。", None), *points, complete=not unopened)
    if unopened:
        return unable("；".join(unopened[:6]) + "，须人工复核。", None)
    return ok(f"图纸“{reference}”完整明细中{examined}项特殊特性均在控制计划同一对应行写明。", None)


@clause("CP:13", title="PGQP1特性样本容量与抽样频率", formats=FORMATS, read=read_plan)
def clause_13(read: PlanFacts) -> Verdict:
    scope = read.scope
    if not read.batch_files(_PGQP1):
        return Verdict("NA", "不适用：同批次未提交采购件质量计划（PGQP1），本条无比对对象。", None)
    item, why = read.counterpart(scope, _PGQP1, "采购件质量计划（PGQP1）", pgqp1, read.part_number(scope))
    read.document_points.clear()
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
    points: list[DiagnosticPoint | None] = []
    unpaired_points: list[DiagnosticPoint | None] = []
    unresolved_points: list[DiagnosticPoint | None] = []
    partial = False
    area = None
    for name, spec, where, spec_place, operands, text in specified:
        label = f"{read.facts.named(where)}“{' '.join((name + ' ' + spec).split())}”（PGQP1：{' '.join(text.split())}）"
        compared = [(row, feature_match(row, name, spec)) for row in rows]
        matched = [row for row, state in compared if state is True]
        if not matched:
            undecided = any(state is None for _, state in compared)
            (open_ if undecided else unpaired).append(label)
            if not undecided:
                if area is None:
                    area = read.windows(rows, *CHARACTERISTIC_FIELDS)
                identity_sites = _anchors(read, (where, spec_place))
                written = _feature(name, spec)
                numeric = _spec_like(spec)
                basis = "特性名和公差值都相同" if numeric else "特性名和文字验收要求都相同"
                unpaired_points.append(
                    _observed(
                        occurrence("sample-pair", identity_sites),
                        f"控制计划设“{written}”的对应行（{basis}），样本容量和频率等于或严于PGQP1重要特性清单该行的过程控制要求（{_said(text, None)}）",
                        _unseen("控制计划中", name, spec) if numeric else f"控制计划中没有特性名和文字验收要求都与“{written}”相同的行",
                        identity_sites,
                        area,
                        # The quoted process control requirement is read from these cells.
                        _anchors(read, operands),
                    )
                )
            continue
        full_required, minimum, _cavity, maximum_hours, required_unit = _sampling(text)
        if not any((full_required is True, minimum is not None, maximum_hours is not None, required_unit is not None)):
            open_.append(label + "：原件写有过程控制内容，但未能确认规定的容量或频率")
            expected = _anchors(read, operands)
            # Rows sharing one merged sampling cell are still separate characteristics.
            ident = _anchors(read, (where, spec_place))
            unresolved_points.append(_unread(occurrence("sampling-terms", (*ident, *expected)), "PGQP1过程控制要求", open_[-1], expected))
            continue
        verdicts: list[tuple[bool | None, list[str], str]] = []
        # These observations are candidates only until consensus across every matching CP row is known.
        rejected: list[tuple[str, str, tuple[EvidenceSource, ...], str]] = []
        unknowns: list[tuple[str, str, tuple[EvidenceSource, ...]]] = []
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
            # What the original shows when a constraint fails, by its index in `constraints`.
            shown: dict[int, str] = {}
            kind = "whole-inspection" if full_required is True else "sample-size"
            if full_required is None:
                constraints.append((None, "PGQP1全检条件未能确认"))
            if full_required is True:
                stated = (f"样本容量写“{_said(size_text, 12)}”" if size_text.strip() else "", f"频率写“{_said(freq_text, 12)}”" if freq_text.strip() else "")
                shown[len(constraints)] = "、".join(part for part in stated if part) or "样本容量和频率中都没有写“全检”“100%”“每件”"
                constraints.append((False, "PGQP1要求100%检验，控制计划未写明现行的全检（“全检”“100%”“每件”等）"))
            elif minimum is not None:
                _, quantity, per_cavity, _, _ = _sampling(size_text)
                if column is None or compact(size_text) in _PLACEHOLDERS:
                    shown[len(constraints)] = "没有样本容量列" if column is None else f"样本容量写“{_said(size_text, 12)}”" if size_text.strip() else "样本容量空着"
                    constraints.append((False, "样本容量缺失"))
                elif quantity is None:
                    constraints.append((None, f"样本容量“{' '.join(size_text.split())}”读不出件数"))
                elif quantity < minimum and per_cavity:
                    constraints.append((None, f"样本容量“{' '.join(size_text.split())}”按腔计，腔数未知"))
                else:
                    shown[len(constraints)] = f"样本容量写“{_said(size_text, 12)}”"
                    constraints.append((quantity >= minimum, f"样本容量写“{_said(size_text, 12)}”（读作{quantity}件），少于按PGQP1原文读出的{minimum}件"))
            size_constraints = len(constraints)
            if maximum_hours is not None or required_unit is not None:
                _, _, _, hours, unit = _sampling(freq_text)
                if compact(freq_text) in _PLACEHOLDERS:
                    shown[len(constraints)] = f"频率写“{_said(freq_text, 12)}”" if freq_text.strip() else "频率空着"
                    constraints.append((False, "频率缺失"))
                elif maximum_hours is not None and hours is not None:
                    shown[len(constraints)] = f"频率写“{_said(freq_text, 12)}”"
                    constraints.append((hours <= maximum_hours, f"频率写“{_said(freq_text, 12)}”（折合每{hours:g}小时一次），稀于按PGQP1原文折合的每{maximum_hours:g}小时一次"))
                elif maximum_hours is None and unit is not None and unit == required_unit:
                    constraints.append((True, ""))
                elif maximum_hours is not None and hours is None and unit == "批":
                    # 修订 6: a plan sampling per batch cannot prove an interval of at most the PGQP1 hours.
                    written = " ".join(freq_text.split())
                    shown[len(constraints)] = f"频率写“{_said(written)}”，未读出以小时计的抽样间隔"
                    constraints.append((False, f"控制计划频率“{written}”不能和PGQP1重要特性清单该行的过程控制要求（{_said(text)}）对等，无法证明抽样间隔不超过按PGQP1原文折合的{maximum_hours:g}小时"))
                else:
                    constraints.append((None, f"频率“{' '.join(freq_text.split())}”与PGQP1的写法单位不同，检查程序不能比较疏密"))
            for j, (state, explanation) in enumerate(constraints):
                if state is True:
                    continue
                role = "whole-inspection" if full_required is None and j == 0 else kind if j < size_constraints else "interval"
                sample = read.window(row.sheet, row.row, column, row.row, column) if column is not None and role in {"whole-inspection", "sample-size"} else ()
                freq = read.windows([row], "CP频率") if role in {"whole-inspection", "interval"} else ()
                # A required column not present is not a blank known cell, and has no field edit target.
                actual = (*sample, *freq)
                if role == "whole-inspection" and (not sample or not freq):
                    actual = ()
                if state is False:
                    rejected.append((role, explanation, actual, shown[j]))
                else:
                    unknowns.append((role, explanation, actual))
            verdicts.append((any_of((full, all_of(outcome for outcome, _reason in constraints))), [reason for outcome, reason in constraints if outcome is not True], source))
        # Multiple matching rows do not authorize selecting the row with the most favorable sampling.
        paired_states = {state for state, _, _ in verdicts}
        enough = paired_states.pop() if len(paired_states) == 1 else None
        if enough is True:
            continue
        expected = _anchors(read, operands)
        ident = _anchors(read, (where, spec_place))
        if len(matched) == 1:
            for role, reason, actual in unknowns:
                key = occurrence(f"sampling-open:{role}", (*ident, *expected))
                unresolved_points.append(_unread(key, f"特性「{name} {spec}」的抽样口径", reason, (*expected, *actual) if expected and actual else ()))
        if enough is False:
            # A constraint left unchecked beside the failed one: the repairs listed are not the whole of it.
            partial |= bool(unknowns)
            written = _feature(name, spec)
            required = f"PGQP1重要特性清单该行的过程控制要求（{_said(text, None)}）"
            wanted = {
                "whole-inspection": f"“{written}”的对应行按PGQP1要求全检，写明“全检”“100%”或“每件”",
                "sample-size": f"“{written}”的对应行填写样本容量，不小于{required}",
                "interval": f"“{written}”的对应行写明频率，不稀于{required}" + ("，能说明抽样间隔不大于PGQP1规定的间隔" if maximum_hours is not None else ""),
            }
            if len(matched) == 1:
                for role, _reason, actual, observation in rejected:
                    points.append(_observed(occurrence(f"sampling:{role}", (*ident, *expected)), wanted[role], observation, ident, expected, actual))
            else:
                points.append(
                    _observed(
                        occurrence("sampling", (*ident, *expected)),
                        f"“{written}”的对应行样本容量和频率等于或严于{required}",
                        f"控制计划{len(matched)}行“{written}”的抽样都不及PGQP1：" + "；".join(dict.fromkeys(observation for *_, observation in rejected)),
                        ident,
                        expected,
                        *(actual for _, _, actual, _ in rejected),
                    )
                )
            failed.append(label + "：" + "；".join(f"{where_row}{'、'.join(why)}" for _state, why, where_row in verdicts[:3]))
        else:
            open_.append(label + "：对应行取值不唯一或不可比；" + "；".join(f"{where_row}{'、'.join(why)}" for state, why, where_row in verdicts if state is not True))
    if read.facts.limitation and unpaired:
        open_.extend(unpaired)
        unpaired.clear()
        unpaired_points.clear()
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
        return diagnosed(
            ng(f"PGQP1规定样本容量或频率的特性共{len(specified)}项，" + "；".join(parts) + "。", None),
            *points,
            *unpaired_points,
            *unresolved_points,
            complete=not open_ and not partial and not read.facts.limitation,
        )
    if open_:
        result = unable(f"PGQP1规定样本容量或频率的特性共{len(specified)}项，其中{len(open_)}项检查程序不能比较：{'、'.join(open_[:5])}，需人工复核。", None)
        return diagnosed(result, *unresolved_points)
    return Verdict("PASS", f"PGQP1规定样本容量或频率的{len(specified)}项特性，控制计划对应行的样本容量与频率都等于或严于PGQP1。", None)
