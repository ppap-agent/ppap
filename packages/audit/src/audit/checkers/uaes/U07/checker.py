"""Clause declarations; the field names, thresholds and exception policies belong to the rule that uses them."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from decimal import Decimal
from math import prod
from typing import Any

from audit.checker_lib.uaes.diagnostic_sites import cell_site, checked_text_range, examined_range, occurrence, sites
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.fmea import (
    _DATE,
    _KNOWN,
    _LISTS,
    _PGQP1,
    _SCORES,
    FORMATS,
    TABLES,
    Item,
    PdfStepItem,
    Rows,
    _flat,
    _norm,
    action_failure_witness,
    action_priority,
    characteristic_name,
    confirmed_same_operation,
    different_operation,
    mark_class,
    mark_tokens,
    meaningful,
    operation_labels,
    own_class,
    placeholder,
    resolved_class,
    step_ids,
    substantive,
    tolerance,
    unknown_marks,
)
from audit.checker_lib.uaes.resources import pgqp1
from audit.checker_lib.uaes.score_descriptions import DETECT, EFFECT, PREVENT, read_categories, written_absent
from audit.checker_lib.uaes.tables import sheet_extent
from audit.clauses import clause
from audit.contracts import EvidenceSource
from audit.engine.rule_engine import Decision, ReadAbort, Sheet, Table
from audit.engine.rule_engine.context import unable as incomplete
from audit.models import FileSpan
from audit.proofs import BoundsCriterion, ClauseProof, Defect, Met, NotApplicable, PointOutcome, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated
from audit.tools.audit_ir import Read, check_bounds
from audit.tools.batch import has_unavailable_counterpart, original_name, related_files
from audit.tools.compare import any_of, same_unique
from audit.tools.relations import matching_rows

_LESSON = "PFMEA 必须体现“经验教训”作为输入"
_REVISION = "其中至少一条记录须同时写明版本号、修改日期、修改内容描述与修改人"
_SCORED = "均为 1～10 的整数且不得为空"
_CAUSE_SCORES = "每一失效原因行的初始 S、O、D 三列均须有取值，空白或占位词均不通过"
_CLASSIFICATION = "“特殊特性”列或“分类”列对关键、重要或特殊特性有符号标识"
_LIST_PART = "同批次须提交同项目、同物料编号的独立特殊特性清单"
_LIST_KEYS = "第 3、4 项所称“特性标识一致”含特性名称、公差/规格与符号三项，任一项不一致即按标识不一致判"
_PLAN_KEYS = "已覆盖的特性，其名称、公差/规格与特殊特性符号也须与 PGQP1 一致"
_PLAN_PART = "同批次须存在同零件号的独立《采购件质量计划》文件，且含 PGQP1 表"
_PROCESS = "过程流程图（PFD）中的全部主工序，均须在 PFMEA 中被覆盖并开展失效分析"
_SCORE_RULES = {
    "1": _SCORED,
    "2": "安全或法规后果为 9～10，仅轻微外观后果为 2～4",
    "3": "O 与失效起因及预防控制一致",
    "4": "D 与探测控制的方法、时机一致",
    "5": "相同失效模式及相同控制条件下 S/O/D 评分应一致",
    "6": _CAUSE_SCORES,
    "7": "RPN 须等于 S×O×D；以 AP 替代 RPN 的表，AP 须等于该 S/O/D 对应的行动优先级查表值",
    "高风险": "第 6 步的建议措施、责任人与目标完成日期均须有实质内容",
    "措施后": "改进后 S′/O′/D′ 须完整取 1～10 整数，且改进后风险不得高于初始风险",
}


def _read_sources(read: Rows) -> tuple[EvidenceSource, ...]:
    return tuple(read.facts.reads.sources)


def _proof(
    read: Rows,
    *,
    defects: Iterable[Defect] = (),
    gaps: Iterable[str] = (),
    summary: str = "",
    notes: Iterable[str] = (),
    met: Iterable[Met] = (),
) -> ClauseProof:
    sources = _read_sources(read)
    outcomes: list[PointOutcome] = []
    used: set[str] = set()
    for defect in dict.fromkeys(defects):
        point_id = defect.point_id
        suffix = 2
        while point_id in used:
            point_id = f"{defect.point_id}#{suffix}"
            suffix += 1
        if defect.point_id != point_id:
            defect = defect.model_copy(update={"point_id": point_id})
        used.add(point_id)
        outcomes.append(Violated(defect=defect))
    unread = tuple(UnreadGap(point_id=f"pfmea-unread:{index}", scope_label="PFMEA 条款范围", reason=reason) for index, reason in enumerate(dict.fromkeys(gaps), start=1))
    outcomes.extend(Undetermined(gap=gap) for gap in unread)
    outcomes.extend(met)
    if not outcomes:
        if sources and summary:
            outcomes.append(Met(witnesses=sources, summary=summary))
        else:
            unread = (UnreadGap(point_id="pfmea-unlocated", scope_label="PFMEA 条款范围", reason="未取得可追溯的原件事实，需人工复核。"),)
            outcomes.append(Undetermined(gap=unread[0]))
    count = max(1, len(sources))
    return ClauseProof(outcomes=tuple(outcomes), notes=tuple(text for text in notes if text), scope=ReadScope(total=count, checked=count, unread=unread, searched_sources=sources))


def _check_with_read_gaps(read: Rows, check: Callable[[Rows], ClauseProof]) -> ClauseProof:
    try:
        return check(read)
    except ReadAbort as stop:
        if stop.decision != Decision.UNABLE:
            raise
        return _proof(read, gaps=(stop.message,))


def _failed_at(read: Rows, code: str, quote: str, requirement: str, observed: str, *required: EvidenceSource | None) -> ScopeDefect:
    sources = tuple(dict.fromkeys(source for source in required if source is not None)) or _read_sources(read)
    if not sources:
        sources = (EvidenceSource(file_version_id=read.doc.file_version_id, kind="structure", locator=FileSpan()),)
    return ScopeDefect(
        point_id=occurrence(code, sources),
        requirement=requirement,
        observation=observed,
        rule_quote=quote,
        scope=ReadScope(total=len(sources), checked=len(sources), searched_sources=sources),
        sources=sources,
    )


def _supply_failure(read: Rows, reason: str, quote: str, *, gaps: Iterable[str] = ()) -> ClauseProof:
    defects: list[Defect] = []
    for defect in read.supply_defects:
        found = "".join((defect.found_part_number or "").split())
        if defect.mode == "missing" or any(source.file_version_id != read.doc.file_version_id and found in "".join(source.excerpt.split()) for source in defect.sources):
            defects.append(defect)
        else:
            defects.append(_failed_at(read, defect.point_id, quote, defect.document, reason, *defect.sources).model_copy(update={"point_id": defect.point_id}))
    return _proof(read, defects=defects or (_failed_at(read, "batch-counterpart", quote, "提交符合条文要求的同批文件", reason),), gaps=gaps, notes=(reason,) if defects else ())


def _absent_action(name: str, label: str | None, raw: object) -> str:
    """What the original shows for one missing high-risk action fact, its column called by the original's own name."""
    text = "" if raw is None else str(raw).strip()
    if label is None:
        return f"没有{name}栏"
    return f"“{label}”栏写的是“{text}”" if text else f"“{label}”栏空着"


def _risk_actions(labels: Mapping[str, str], combined: bool, present: Mapping[str, bool], written: Mapping[str, object]) -> tuple[str, str]:
    """(what the original shows, what a high-risk row needs) for the facts it lacks, by the columns the form has and
    their own names: a combined owner/date column is one column, a fact already written is not asked for again."""
    shown: list[str] = []
    asks: list[str] = []
    if not present["建议措施"]:
        label = labels.get("建议措施")
        shown.append(_absent_action("建议措施", label, written["建议措施"]))
        asks.append(f"在“{label}”栏写明措施" if label else "写明建议措施")
    missing = [name for name in ("责任人", "目标完成日期") if not present[name]]
    if combined and missing:
        label, text = labels["责任人"], str(written["责任人"] or "").strip()
        lacking = "和".join(missing)
        shown.append(f"“{label}”栏写的是“{text}”，没有写{lacking}" if text else f"“{label}”栏空着")
        asks.append(f"在“{label}”栏写明{lacking}")
    elif missing:
        for name in missing:
            label = labels.get("目标日期" if name == "目标完成日期" else name)
            shown.append(_absent_action(name, label, written[name]))
            asks.append(f"在“{label}”栏写明{name}" if label else f"写明{name}")
    return "；".join(shown), "，".join(asks) + "，不留空，不填“无”“N/A”"


def _column_label(sheet: Sheet, header: int, column: int, words: tuple[str, ...], fallback: str) -> str:
    """A column's own name in the original's header band, from the heading cell that names it (one of ``words``): its
    Chinese words (「责任者与目标完成日期」), else that cell's text; ``fallback`` without such a cell."""
    for row in range(max(1, header - 1), header + 3):
        value = sheet.ws.cell(row, column).value
        text = " ".join(str(value or "").split())
        if text and any(word in _norm(text) for word in words):
            names = re.findall(r"[一-鿿][一-鿿、/／与及和]*[一-鿿]", text)
            return max(names, key=len) if names else text
    return fallback


def _ranges(read: Rows, items: list[Item], *roles: str) -> tuple[EvidenceSource | None, ...]:
    """The actual PFMEA body rows/columns checked, not arbitrary evidence elsewhere in the workbook."""
    intervals: dict[tuple[int, int], tuple[Sheet, int, int]] = {}
    for item in items:
        for role in roles:
            if (col := item.columns.get(role)) is not None:
                key = id(item.sheet.ws), col
                sheet, lo, hi = intervals.get(key, (item.sheet, item.row, item.row))
                intervals[key] = sheet, min(lo, item.row), max(hi, item.row)
    return tuple(examined_range(read, sheet, lo, col, hi, col) for (_, col), (sheet, lo, hi) in intervals.items())


def _record_site(read: Rows, item: Item | PdfStepItem, field: str) -> EvidenceSource | None:
    if isinstance(item, PdfStepItem):
        return item.sources.get(field)
    col = item.columns.get(field)
    if col is None:
        return None
    source = cell_site(read, item.sheet, item.row, col)
    # Rows may carry a value forward across cells. A blank cell cannot support the inherited value.
    return source if source is not None and _norm(source.excerpt) == _norm(item.values.get(field, "")) else None


def excluded_values(s, o, d):
    """(field, forbidden categories, NG explanation, the target state the supplier must reach, scores the rule reads)."""
    if s < 9:
        yield EFFECT, {"safety"}, f"安全或法规后果，S={s}低于9", "安全或法规后果的 S 评 9～10", ("严重度",)
    if not 2 <= s <= 4:
        yield EFFECT, {"minor_only"}, f"仅轻微外观后果，S={s}不在2～4", "仅轻微外观后果的 S 评 2～4", ("严重度",)
    if o <= 3:
        yield PREVENT, {"absent", "instruction_only"}, f"无预防控制或仅人工指导书，O={o}≤3", "无预防控制或只有人工指导书的，O 不评 3 及以下", ("频度",)
    if o >= 8:
        yield PREVENT, {"physical"}, f"有物理防错，O={o}≥8", "有物理防错的，O 不评 8 及以上", ("频度",)
    if s >= 9 and o == 1:
        yield PREVENT, {"absent", "instruction_only", "other"}, f"S={s}≥9，未设物理防错或全自动锁死，O=1", "S≥9 而没有物理防错或全自动锁死的，O 不评 1", ("严重度", "频度")
    if d < 10:
        yield DETECT, {"absent"}, f"无探测措施，D={d}<10", "无探测措施的，D 评 10", ("探测度",)
    if d <= 3:
        yield DETECT, {"manual_spot"}, f"人工抽检，D={d}≤3", "人工抽检的，D 不评 3 及以下", ("探测度",)
    if d >= 8:
        yield DETECT, {"automatic_poka"}, f"自动防错，D={d}≥8", "自动防错的，D 不评 8 及以上", ("探测度",)


@clause("PFMEA:1", title="经验教训引用与修改记录", formats=FORMATS, read=TABLES)
def require_citation_and_record(read: Rows) -> ClauseProof:
    return _check_with_read_gaps(read, _require_citation_and_record)


def _require_citation_and_record(read: Rows) -> ClauseProof:
    ctx = read.scope
    gap = ""
    try:
        basis = read.lesson_citation(ctx)
    except ReadAbort as stop:
        if stop.decision != Decision.UNABLE:
            raise
        basis, gap = None, stop.message

    met: list[Met] = []
    if basis:
        if lesson_sources := _read_sources(read):
            met.append(Met(witnesses=lesson_sources, summary=basis))
        else:
            basis, gap = None, "经验教训引用的原件位置未核实。"

    complete = False
    partial: list[str] = []
    record_gap = ""
    for sheet, row, columns, values in read.revision_rows(ctx):
        shown = "；".join(f"{name}“{' '.join(str(value).split())}”" for name, value in values.items() if meaningful(value))
        where = f"“{sheet.title}”第{row}行（{shown}）"
        if all(meaningful(value) and not placeholder(value) for value in values.values()):
            witnesses = tuple(source for column in columns.values() if (source := cell_site(read, sheet, row, column)) is not None)
            if len(witnesses) == len(columns):
                met.append(Met(witnesses=witnesses, summary=f"修改记录有效：{where}"))
                complete = True
                record_gap = ""
                break
            record_gap = "修改记录所需字段未全部定位到原件"
        elif len(partial) < 3:
            partial.append(where)
    pdf = read.doc.path.suffix.lower() == ".pdf"
    if pdf and not complete:
        record_gap = read.unreadable() or record_gap
    worksheets = ctx.workbook.worksheets if ctx.workbook else ()
    # A sheet longer or wider than the scanned extent was not read whole.
    truncated = any(sheet_extent(Sheet(ctx, ws)) != (ws.max_row, ws.max_column) for ws in worksheets)
    gaps = [reason for reason in (gap, f"{record_gap}，修改记录尚未读取，需人工复核。" if record_gap else "") if reason]
    if pdf and not complete and not record_gap:
        gaps.append("PDF 表格外的页面文字未按修改记录格式检索，需核对其中的履历。")
    if not pdf and (not basis or not complete) and truncated:
        return _proof(read, gaps=(*gaps, "部分表格超出已读范围，需核对未读行列中的引用和修改记录。"), met=met)
    defects: list[Defect] = []
    coverage: list[EvidenceSource | None] = []
    # The citation is sought outside the failure table body only; the source names exactly those rows.
    searched_ranges: list[EvidenceSource | None] = []
    if pdf and not basis and not gap:
        searched_ranges.extend(read.pdf_citation_search())
    elif not pdf and (not basis and not gap or not complete):
        for ws in worksheets:
            sheet = Sheet(ctx, ws)
            height, width = sheet_extent(sheet)
            if not complete and not record_gap:
                if place := read.unread_graphic(sheet):
                    record_gap = place
                    gaps.append(f"修改记录检索未完成，{place}。")
                else:
                    coverage.append(checked_text_range(read, sheet, 1, 1, height, width))
            if basis or gap:
                continue
            failure_area = read.failure_area(sheet)
            if place := read.unread_graphic(sheet, failure_area):
                gap = place
                gaps.append(f"经验教训引用检索未完成，{place}。")
                continue
            body, _ = failure_area
            if not body:
                searched_ranges.append(checked_text_range(read, sheet, 1, 1, height, width))
                continue
            if body.start > 1:
                searched_ranges.append(checked_text_range(read, sheet, 1, 1, body.start - 1, width))
            if body.stop <= height:
                searched_ranges.append(checked_text_range(read, sheet, body.stop, 1, height, width))
    if not basis and not gap and (not searched_ranges or None in searched_ranges):
        gaps.append("经验教训的检索区域含未读内容，尚不能确认缺少引用。")
    elif not basis and not gap:
        defects.append(
            _failed_at(
                read,
                "lesson-citation",
                _LESSON,
                "在表头、附录、变更履历或修订说明中引用历史问题、客户抱怨、过往失效案例或类似产品问题，写明具体的问题、批次或产品",
                "表头、附录、变更履历和修订说明的已读文字中没有写明具体问题、批次或产品的经验教训",
                *searched_ranges,
            )
        )
    if not pdf and not complete and not record_gap and (not coverage or None in coverage):
        gaps.append("修改记录的检索区域含未读原件单元格，尚不能确认缺少记录。")
    elif not pdf and not complete and not record_gap:
        detail = f"（已检索全部工作表的全部行，读到不完整的记录：{'；'.join(partial)}）" if partial else "（已检索全部工作表的全部行）"
        defects.append(
            _failed_at(
                read,
                "revision-record",
                _REVISION,
                "设修改记录或变更履历（独立工作表、末页表尾或表头履历块均可），至少一条记录同时写明版本号、修改日期、修改内容描述与修改人",
                "没有一条同时写明版本号、修改日期、修改内容描述与修改人的修改记录" + detail,
                *coverage,
            )
        )
    return _proof(read, defects=defects, gaps=gaps, met=met)


def design_evidence(text: str) -> bool | None:
    """Only an asserted change to the design can support a lower severity, not its mere mention."""
    subjects = r"(?:产品设计|结构设计|设计|产品结构|结构|design)"
    changes = r"(?:更改|变更|更改了|修改|优化|重新设计|change[ds]?|revis(?:ed|ion))"
    positive = rf"{subjects}(?:已|已完成|已经)?{changes}|{changes}(?:了)?{subjects}|redesigned|design\s+(?:change[ds]?|revised)"
    parts = re.split(r"[，,；;。.!！]", text.casefold())
    outcomes: set[bool | None] = set()
    for part in parts:
        if not re.search(subjects, part):
            continue
        if re.search(rf"(?:无|未|不(?:涉及|含)|无需|撤销|取消)(?:进行|实施|发生|涉及)?{subjects}|{subjects}(?:未变|不变)|(?:no|without)\s+design\s+change", part):
            outcomes.add(False)
        elif re.search(r"拟|待|建议|计划|考虑|如果|尚|未|不|取消|撤销|草案|propos|plan|pending|consider", part):
            outcomes.add(None)
        elif re.search(positive, part):
            outcomes.add(True)
        else:
            outcomes.add(None)
    if len(outcomes) > 1:
        return None
    return next(iter(outcomes), False)


_INITIAL_SCORE = BoundsCriterion(unit="分", lower=Decimal(1), upper=Decimal(10), integer_only=True, require_number=True)


@clause("PFMEA:2", title="S/O/D评分合理性七项", formats=FORMATS, read=TABLES, field_criteria={f"初始{letter}": _INITIAL_SCORE for letter in _SCORES.values()})
def compare_row_values(read: Rows) -> ClauseProof:
    return _check_with_read_gaps(read, _compare_row_values)


def _compare_row_values(read: Rows) -> ClauseProof:
    ctx = read.scope
    # A row may prove a numeric defect without successfully reading what its scoring describes.
    items = read.items(ctx, allow_unresolved=(EFFECT, PREVENT, DETECT))
    deferred_descriptions = []
    gaps: list[str] = []
    low_detection: list[str] = []
    middle_occurrence: list[str] = []

    points: list[Defect] = []
    score_proofs: list[ClauseProof] = []
    all_scored = True

    def check_score(source: EvidenceSource, label: str, where: str, quote: str) -> bool:
        check = check_bounds(Read(source.excerpt, source), _INITIAL_SCORE, point_id=f"{where}/score-{label}", field=f"初始{label}", rule_quote=quote)
        score_proofs.append(check)
        points.extend(outcome.defect for outcome in check.outcomes if isinstance(outcome, Violated))
        return check.status == "PASS"

    def fail(kind: str, code: str, requirement: str, observation: str, *sources: EvidenceSource | None) -> None:
        points.append(_failed_at(read, code, _SCORE_RULES[kind], requirement, observation, *sources))

    columns_by_sheet: dict[str, dict[str, int]] = {}
    by_condition: dict[tuple[str, ...], tuple[Item, tuple[int, int, int]]] = {}
    risk_order = {"L": 0, "M": 1, "H": 2}
    action_fields = ("建议措施", "责任人", "目标日期")
    for item in items:
        sheet = item.sheet
        extra = columns_by_sheet.setdefault(sheet.title, read.header_columns(sheet))
        where = item.where()
        gaps.extend(f"{where}的{role}未读清" for role in sorted(item.unresolved))
        # 6. Each failure-cause row writes its own initial S, O and D; blank and placeholder are separate problems.
        cause_column = item.columns.get("失效起因")
        cause_row = cause_column is not None and read.anchored_here(sheet, item.row, cause_column) and meaningful(read.raw(sheet, item.row, cause_column))
        scores: dict[str, int] = {}
        for name, letter in _SCORES.items():
            column = item.columns[name]
            raw = read.raw(sheet, item.row, column)
            value = item.values.get(name, "")
            if cause_row and (raw is None or not str(raw).strip()):
                if read.uncomputed(sheet, item.row, column):
                    gaps.append(f"{where}{letter}是没有计算结果的公式")
                    continue
                read.at(item, name)
                source = cell_site(read, sheet, item.row, column)
                if source is not None and source.file_version_id == read.doc.file_version_id and not source.excerpt.strip():
                    check_score(source, letter, where, _CAUSE_SCORES)
                else:
                    points.append(_failed_at(read, f"score-{letter}:{where}", _CAUSE_SCORES, f"填写初始{letter}", f"{where}初始{letter}为空白", source, _record_site(read, item, "失效起因")))
                continue
            if cause_row and placeholder(raw):
                read.at(item, name)
                fail(
                    "6",
                    f"score-{letter}",
                    f"每个失效起因行的初始{letter}填 1～10 的整数，不填占位词",
                    f"初始{letter}填的是占位词“{str(raw).strip()}”",
                    cell_site(read, sheet, item.row, column),
                    _record_site(read, item, "失效起因"),
                )
                continue
            if not value:
                continue
            number = read.integer(value)
            if raw is not None and str(raw).strip():
                if str(read.doc.path).lower().endswith(".pdf") and re.fullmatch(r"\d+(\s+\d+)+", value):
                    gaps.append(f"{where}{letter}读出“{' '.join(value.split())}”，一格中有多个数字，未能确定本行评分")
                    continue
                source = _record_site(read, item, name)
                if source is None:
                    gaps.append(f"{where}未能将初始{letter}评分定位到原件")
                    continue
                if not check_score(source, letter, where, _SCORED):
                    continue
            # A carried score was checked at the earlier row where it was written.
            if number is not None and _INITIAL_SCORE.accepts(str(number)):
                scores[name] = number
        if len(scores) < 3:
            all_scored = False  # The score-dependent checks could not run for this row.
            continue
        s, o, d = scores["严重度"], scores["频度"], scores["探测度"]
        initial = s, o, d
        deferred_descriptions.append((item, *initial))
        # Reminders only; neither changes the conclusion.
        if d < 3:
            low_detection.append(where)
        if 4 <= o <= 7 and PREVENT not in item.unresolved and written_absent(read, item, PREVENT):
            middle_occurrence.append(f"{where}O={o}")
        # 5. Same failure mode and same controls, same scores.
        same_fields = ("失效模式", "失效起因", "预防控制", "探测控制")
        if not item.unresolved.intersection(same_fields):
            condition = tuple(_norm(item.values.get(name, "")) for name in same_fields)
            if condition in by_condition and by_condition[condition][1] != initial:
                first, earlier = by_condition[condition]
                # Both rows' scores are the operands; a condition cell carried over from a merged cell above has no
                # site of its own and is not cited.
                written = [site for entry in (first, item) for role in same_fields if (site := _record_site(read, entry, role))]
                fail(
                    "5",
                    "equal-condition-scores",
                    "同一失效的评分改成一致",
                    f"第{first.row}、{item.row}行失效模式、起因、控制相同，S/O/D 写成{'/'.join(map(str, earlier))}和{s}/{o}/{d}",
                    *(_record_site(read, entry, role) for entry in (first, item) for role in _SCORES),
                    *written,
                )
            by_condition.setdefault(condition, (item, initial))
        # 7. RPN = S×O×D, or AP by the action-priority table.
        risk_value = prod(initial)
        use_rpn, use_ap = "RPN" in extra, "AP" in extra and "RPN" not in extra
        ap = action_priority(*initial) if use_ap else None
        high_risk = any_of((s >= 9, use_rpn and risk_value > 100, use_ap and ap == "H"))
        if use_rpn:
            raw = read.raw(sheet, item.row, extra["RPN"])
            rpn = read.integer(raw) if meaningful(raw) else None
            if rpn is None and read.uncomputed(sheet, item.row, extra["RPN"]):
                gaps.append(f"{where}RPN是没有计算结果的公式")
            elif (rpn is None and cause_row) or (rpn is not None and rpn != risk_value):
                read.cite(sheet, item.row, extra["RPN"])
                fail(
                    "7",
                    "risk-product",
                    f"RPN 等于本行 S×O×D，即 {s}×{o}×{d}＝{risk_value}",
                    f"RPN 写的是“{str(raw).strip()}”" if rpn is None and raw is not None and str(raw).strip() else f"RPN 写的是 {rpn}" if rpn is not None else "RPN 空着",
                    cell_site(read, sheet, item.row, extra["RPN"]),
                    *(_record_site(read, item, role) for role in _SCORES),
                )
        elif use_ap:
            written = read.raw(sheet, item.row, extra["AP"])
            raw = _norm(written).upper()
            shown = "" if written is None else " ".join(str(written).split())
            if raw != ap:
                read.cite(sheet, item.row, extra["AP"])
                fail(
                    "7",
                    "risk-priority",
                    f"AP 等于按本行 S/O/D＝{s}/{o}/{d} 查行动优先级表的等级 {ap}",
                    f"AP 写的是“{shown}”" if raw else "AP 空着",
                    cell_site(read, sheet, item.row, extra["AP"]),
                    *(_record_site(read, item, role) for role in _SCORES),
                )

        # A high-risk item requires all three facts in the same row. A combined owner/date column
        # must actually contain each; its mere non-emptiness cannot supply the absent fact.
        if high_risk is True:
            action, owner, date = (read.raw(sheet, item.row, extra[name]) if name in extra else None for name in action_fields)
            combined = extra.get("责任人") is not None and extra["责任人"] == extra.get("目标日期")
            text = "" if owner is None else str(owner)
            present = {
                "建议措施": substantive(action),
                "责任人": substantive(owner) and (not combined or bool(re.search(r"[一-鿿a-zA-Z]", _DATE.sub("", text)))),
                "目标完成日期": bool(_DATE.search(text)) if combined else substantive(date),
            }
            if not all(present.values()):
                for name in action_fields:
                    if name in extra:
                        read.cite(sheet, item.row, extra[name])
                why = f"S={s}" if s >= 9 else (f"S×O×D={s}×{o}×{d}={risk_value}>100" if use_rpn else f"按S/O/D={s}/{o}/{d}查表AP=H")
                header = read.section(sheet, "PFMEA失效区").resolved.header_row
                headings = {"建议措施": ("建议措施", "recommend"), "责任人": ("责任", "responsib"), "目标日期": ("完成日期", "targetcompletion", "targetdate")}
                labels = {
                    name: _column_label(sheet, header, extra[name], headings[name], "责任人及目标完成日期" if combined and name != "建议措施" else name) for name in action_fields if name in extra
                }
                shown, needs = _risk_actions(labels, combined, present, {"建议措施": action, "责任人": owner, "目标完成日期": owner if combined else date})
                fail(
                    "高风险",
                    "risk-action",
                    needs,
                    f"{why}，属高风险项，{shown}",
                    *(_record_site(read, item, role) for role in _SCORES),
                    *(cell_site(read, sheet, item.row, extra.get("目标日期" if name == "目标完成日期" else name)) for name, seen in present.items() if not seen),
                )
        # Step 6 actions taken: complete revised scores, no higher risk, S' below S only on a design change.
        taken = read.raw(sheet, item.row, extra["采取的措施"]) if "采取的措施" in extra else None
        if substantive(taken):
            revised = {}
            for name in ("S'", "O'", "D'"):
                value = read.raw(sheet, item.row, extra[name]) if name in extra else None  # type: ignore[assignment]
                number = read.integer(value) if meaningful(value) else None
                if number is None or not 1 <= number <= 10:
                    read.cite(sheet, item.row, extra.get(name, extra["采取的措施"]))
                    shown = "" if value is None else str(value).strip()
                    observed = (
                        f"已填采取的措施，没有改进后{name[0]}′栏" if name not in extra else f"已填采取的措施，改进后{name[0]}′写的是“{shown}”" if shown else f"已填采取的措施，改进后{name[0]}′空着"
                    )
                    fail(
                        "措施后",
                        f"revised-score-{name}:{where}",
                        "已填采取的措施的行，改进后 S′、O′、D′ 都填 1～10 的整数",
                        observed,
                        cell_site(read, sheet, item.row, extra["采取的措施"]),
                        cell_site(read, sheet, item.row, extra.get(name)),
                    )
                else:
                    revised[name] = number
            if len(revised) == 3:
                followup = revised["S'"], revised["O'"], revised["D'"]
                if use_ap and ap:
                    revised_ap = action_priority(*followup)
                    if risk_order[revised_ap] > risk_order[ap]:
                        fail(
                            "措施后",
                            "revised-priority",
                            "改进后的 AP 不高于初始 AP",
                            f"按改进后 S′/O′/D′＝{'/'.join(map(str, followup))} 查表得 AP＝{revised_ap}，高于按 S/O/D＝{s}/{o}/{d} 查表的 {ap}",
                            *(_record_site(read, item, role) for role in _SCORES),
                            *(cell_site(read, sheet, item.row, extra[name]) for name in revised),
                        )
                elif prod(followup) > risk_value:
                    operands = (
                        *(_record_site(read, item, role) for role in _SCORES),
                        *(cell_site(read, sheet, item.row, extra[name]) for name in revised),
                    )
                    comparison = f"S′×O′×D′＝{'×'.join(map(str, followup))}＝{prod(followup)}，大于 S×O×D＝{s}×{o}×{d}＝{risk_value}"
                    if use_rpn:
                        points.append(_failed_at(read, "revised-rpn", _SCORE_RULES["措施后"], "改进后的 RPN 不高于初始 RPN", comparison, *operands))
                    else:
                        gaps.append(f"{where}未定位RPN或AP列，{comparison}，需核对风险分级口径")
                if followup[0] < s:
                    read.cite(sheet, item.row, extra["采取的措施"])
                    change = design_evidence(str(taken))
                    if change is False:
                        action_text = " ".join(str(taken).split())
                        action_text = action_text if len(action_text) <= 60 else action_text[:60] + "…"
                        fail(
                            "措施后",
                            "severity-change",
                            "S′ 低于 S 时，采取的措施写明已实施的设计变更；没有设计变更的，S′ 不低于 S",
                            f"改进后 S′＝{followup[0]}，低于 S＝{s}；采取的措施写的是“{action_text}”，没有写已实施的设计变更",
                            _record_site(read, item, "严重度"),
                            cell_site(read, sheet, item.row, extra["S'"]),
                            cell_site(read, sheet, item.row, extra["采取的措施"]),
                        )
                    elif change is None:
                        gaps.append(f"{where}采取的措施“{taken}”未能确认设计变更已经实施")
    early_ng = bool(points)
    skipped_checks = early_ng and (
        any(any(field not in item.unresolved for field, *_ in excluded_values(s, o, d)) for item, s, o, d in deferred_descriptions)
        or any(not {"AP", "RPN"}.intersection(columns) for columns in columns_by_sheet.values())
    )
    if not early_ng:
        for title, columns in columns_by_sheet.items():
            if not {"AP", "RPN"}.intersection(columns):
                gaps.append(f"工作表“{title}”未定位用于核对风险值的RPN或AP列")
        constraints = [(item, tuple(condition for condition in excluded_values(s, o, d) if condition[0] not in item.unresolved)) for item, s, o, d in deferred_descriptions]
        lookup = read_categories(read, ((item, dict.fromkeys(field for field, *_ in conditions)) for item, conditions in constraints))
        for item, conditions in constraints:
            for field in dict.fromkeys(field for field, *_ in conditions):
                kind, quote = lookup(item, field)
                if kind is None or kind == "unknown":
                    gaps.append(f"{item.where()}的{field}未读清")
                    continue
                for role, forbidden, explanation, target, scores in conditions:
                    if role == field and kind in forbidden:
                        for score in scores:
                            read.at(item, score)
                        fail(
                            {EFFECT: "2", PREVENT: "3", DETECT: "4"}[field],
                            f"description-{field}-{'-'.join(sorted(forbidden))}",
                            target,
                            f"{field}写的是“{quote}”，{explanation}" if quote else f"{field}空着，{explanation}",
                            _record_site(read, item, field),
                            *(_record_site(read, item, score) for score in scores),
                        )
    # Each sheet is checked by the column it has: RPN where present, otherwise AP.
    basis = "、".join(
        name
        for name, used in (
            ("填了数值的RPN均等于S×O×D", any("RPN" in columns for columns in columns_by_sheet.values())),
            ("AP均与查表一致", any("AP" in columns and "RPN" not in columns for columns in columns_by_sheet.values())),
        )
        if used
    )
    # Revised scores are checked only on sheets whose actions-taken column was located.
    untaken = [title for title, columns in columns_by_sheet.items() if "采取的措施" not in columns]
    closure = f"高风险项均闭环；工作表“{'”“'.join(untaken)}”未定位采取的措施列，措施后评分未核对" if untaken else "高风险项与已采取措施的行均闭环"
    # Item 6 binds failure-cause rows; without the cause column no row is checked as one, whatever the scores show.
    uncaused = sorted({item.sheet.title for item in items if "失效起因" not in item.columns})
    blanks = f"工作表“{'”“'.join(uncaused)}”未定位失效起因列，第6项未核对" if uncaused else "失效起因行的初始S/O/D无空白或占位"
    reminders = ""
    if middle_occurrence:
        reminders += f"提醒：{'、'.join(middle_occurrence[:3])}{f'等{len(middle_occurrence)}处' if len(middle_occurrence) > 3 else ''}的预防控制格空着或写“无”，无预防控制时O应为高值。"
    if low_detection:
        reminders += f"提醒：{'、'.join(low_detection[:3])}{f'等{len(low_detection)}处' if len(low_detection) > 3 else ''}的D低于3，请复核探测度评分。"
    if points:
        if not all_scored:
            gaps.append("S/O/D 未齐或无效的行未核对评分关联项。")
        if skipped_checks:
            gaps.append("发现评分缺陷后，未继续核对描述与分值或缺少栏位的风险值。")
        if untaken:
            gaps.append(f"工作表“{'”“'.join(untaken)}”未定位采取的措施列，措施后评分未核对。")
        if uncaused:
            gaps.append(f"工作表“{'”“'.join(uncaused)}”未定位失效起因列，第6项未核对。")
    summary = (
        f"已核对{len(deferred_descriptions)}个S/O/D齐全的失效项：均为1～10的整数，{blanks}；未触发严重度与后果、O与预防控制、D与探测控制的倒挂线"
        f"（描述与评分无矛盾）；失效模式、失效起因与控制都相同的行评分一致；{basis}；{closure}。"
    )
    proof = _proof(read, defects=points, gaps=gaps, summary=summary, notes=(reminders,))
    witnesses = tuple(outcome for item in score_proofs for outcome in item.outcomes if isinstance(outcome, Met))
    return proof.model_copy(update={"target_checks": tuple(check for item in score_proofs for check in item.target_checks), "outcomes": (*proof.outcomes, *witnesses)})


@clause("PFMEA:3", title="按同项目同物料范围核对特殊特性", formats=FORMATS, read=TABLES)
def cover_by_identity_and_keys(read: Rows) -> ClauseProof:
    return _check_with_read_gaps(read, _cover_by_identity_and_keys)


def _cover_by_identity_and_keys(read: Rows) -> ClauseProof:
    ctx = read.scope
    # A confirmed missing batch document cannot be cured by a readable symbol on the PFMEA.
    # Conversely, an unclassified or unreadable source might be that document; do not call it missing.
    other = read.untyped()
    counterpart_error = None
    try:
        read.require_readable(_LISTS)
        lists = read.batch_files(*_LISTS)
    except OSError as exc:
        counterpart_error, lists = exc, []
    local_gap: ReadAbort | None = None
    try:
        items = read.items(ctx)
        # The shared list reader strips glyph-only classes from item.values. Restore the exact
        # dedicated-cell value here so signed marks such as ★ remain actual evidence.
        for item in items:
            if "类别" in item.columns:
                raw = read.raw(item.sheet, item.row, item.columns["类别"])
                mark = str(raw or "").strip()
                item.values["类别"] = mark
        comparison_gap = "尚未与同批特殊特性清单核对。"
        if not any("类别" in item.columns for item in items):
            header = read.known_header_sites(items)
            gaps = [comparison_gap]
            if not header:
                gaps.append("有表头字段用途未确认，需核对是否为分类栏。")
                first = {id(item.sheet.ws): item for item in reversed(items)}
                header = tuple(
                    source
                    for item in first.values()
                    for col in sorted(set(item.columns.values()))
                    if (source := cell_site(read, item.sheet, read.section(item.sheet, "PFMEA失效区").resolved.header_row, col)) is not None
                )
            defect = _failed_at(read, "classification-column", _CLASSIFICATION, "表头设“特殊特性”列或“分类”列", "已识别的表头没有“特殊特性”列或“分类”列", *header)
            return _proof(read, defects=(defect,), gaps=gaps)
        if not any(mark_tokens(item.values.get("类别", "")) for item in items):
            if read.unreadable() or any(read.graphic_at(item, item.columns["类别"]) for item in items if "类别" in item.columns):
                raise incomplete("PFMEA特殊特性/分类列中的原件图形或页面未能读取，不能确认该列是否空白。")
            defect = _failed_at(
                read,
                "classification-symbols",
                _CLASSIFICATION,
                "“特殊特性”列或“分类”列给关键、重要或特殊特性标上符号：CC／SC／YC／YS／★ 等，或同批特殊特性清单图例定义的符号",
                "已读失效项行的“特殊特性”列或“分类”列都没有类别符号",
                *_ranges(read, items, "类别"),
            )
            return _proof(read, defects=(defect,), gaps=(comparison_gap,))
        if missing := missing_value_at_marked_row(read, items):
            return missing
    except ReadAbort as stop:
        if stop.decision != Decision.UNABLE:
            raise
        local_gap = stop
    if counterpart_error is None and not lists and not other:
        read.need("特殊特性清单")
        return _supply_failure(read, "同批未提交独立特殊特性清单（第2项）。", _LIST_PART, gaps=(local_gap.message,) if local_gap else ())
    if local_gap:
        raise local_gap
    if counterpart_error:
        raise counterpart_error
    if not lists:
        raise incomplete(f"同批{len(other)}份原件类型未确定，不能判定特殊特性清单是否缺件。")
    part, unread = read.part_number(ctx)
    if not part:
        raise incomplete(f"{unread}，无法确认本物料的清单范围。")
    data, unresolved, legends = read.scoped_rows(ctx, part, read.project(read.sheets(ctx)))
    if other:
        unresolved.append(f"同批另有{len(other)}份类型未识别的原件")
    if not data:
        if unresolved:
            raise incomplete("；".join(unresolved) + "，须人工核实第2项。")
        read.need("特殊特性清单", part=part)
        return _supply_failure(read, f"同批独立特殊特性清单的已读特性行中未读到同项目、本物料号{part}的行（第2项）。", _LIST_PART)
    # No unknown symbol is passed or assigned a grade just because two spellings look the same.
    # For symbols with a legend the meaning still requires separate reading. Known signed codes,
    # including 3 and 5, continue to compare as distinct values.
    rows, visual_input, qualitative = [], [], 0
    points: list[ScopeDefect] = []
    pending: list[str] = []
    notes: list[str] = []
    for label, number, name, spec, mark, cell, operation, row_operation in data:
        local = legends.get(id(cell[0].ws), {})
        if resolved_class(mark, local) is None:
            other_codes = unknown_marks(mark) or [mark]
            unresolved.append(f"{label}第{number}行的符号“{'、'.join(other_codes)}”须核对清单图例，不能推断等级")
            continue
        if operation and spec and not re.search(r"\d", spec):
            comparison = compare_row_keys(read, items, name, spec, mark, operation, local)
            where = f"{label}第{number}行“{operation}／{name}／{spec}／{mark}”"
            if comparison is True:
                qualitative += 1
            elif comparison is False:
                read.cite(*cell)
                points.append(
                    _failed_at(
                        read,
                        f"text-characteristic:{label}:{number}",
                        _LIST_KEYS,
                        "PFMEA 分析同工序、同名、同文字规格且同类别的过程特性",
                        f"{where}在PFMEA已读出工序且写有失效模式的行中，未找到同工序、同名、同文字规格且同类别的过程特性",
                        _place_site(read, name),
                        _place_site(read, spec),
                        _place_site(read, mark),
                        *_ranges(read, items, "功能", "要求", "类别", "失效模式"),
                    )
                )
            else:
                pending.append(f"{where}缺少足以唯一核对的过程特性依据")
        elif not name and not spec:
            visual_input.append((label, number, name, spec, mark, {"mark": cell, "name": cell}))
        else:
            rows.append((f"{label}第{number}行", name, spec, mark, cell, row_operation))
    compare_columns(read, rows, items, points, notes, pending, strict_keys=True, legends=legends, named=len(lists) > 1)
    drawings: list[Any] = []
    if visual_input and not points:
        not_placed, drawings = read.with_drawn_rows(visual_input)
        placed = [(f"{label}第{number}行", name, spec, mark, cells["mark"], "") for label, number, name, spec, mark, cells in not_placed]
        rows.extend(placed)
        compare_columns(read, placed, items, points, notes, pending, strict_keys=True, legends=legends, named=len(lists) > 1)
    elif visual_input:
        pending.append("已证实特性缺陷，清单中的图片行未继续读取。")
    if drawings and not points:
        image_facts = read.item_dimensions(items) if any(name and spec for _, name, spec, _, _ in drawings) else {}
        compare_pictured_values(read, drawings, items, image_facts, points, notes, pending)
    elif drawings:
        pending.append("已证实特性缺陷，未继续定位 PFMEA 中对应的图片。")
    pending.extend(unresolved)
    skipped = sum(history_row(row[1], row[3]) for row in rows)
    count = len(rows) - skipped + len(drawings) + qualitative
    if skipped:
        pending.append(f"另有{skipped}行按修改记录行未比对。")
    return _proof(read, defects=points, gaps=pending, notes=notes, summary=f"本物料号{part}的独立特殊特性清单中{count}项特性均在PFMEA中按名称、规格及符号核对一致。")


@clause("PFMEA:4", title="PGQP1重要特性覆盖与一致", formats=FORMATS, read=TABLES)
def cover_by_keys(read: Rows) -> ClauseProof:
    return _check_with_read_gaps(read, _cover_by_keys)


def _cover_by_keys(read: Rows) -> ClauseProof:
    ctx = read.scope
    read.require_readable((_PGQP1,))
    plans = read.batch_files(_PGQP1)
    if not plans:
        if unknown := read.untyped():
            raise incomplete(f"同批次没有已识别的采购件质量计划，另有{len(unknown)}份原件类型未识别，尚不能确认是否缺少PGQP1，需人工复核。")
        read.need("采购件质量计划（PGQP1）")
        return _supply_failure(read, "同批次没有提交采购件质量计划（PGQP1），整份未交。", _PLAN_PART)
    part, unread = read.part_number(ctx)
    others, rows, has_table, same_part, unresolved_parts = [], [], False, False, []
    wrong_part_sites: list[tuple[str, EvidenceSource]] = []
    for plan in plans:
        with read.reading(plan, pgqp1.PDF_SPECS, ("PGQP1",)):
            if gap := read.facts.coverage_gap(plan):
                unresolved_parts.append(f"{original_name(plan)}（{gap}）")
            for sheet in Table(ctx).find_sheets("PGQP1", on_missing=Decision.IGNORE):
                has_table = True
                if part is None:
                    raise incomplete(f"{unread}，无法确定本文件零件号，尚不能配对同零件号的采购件质量计划，需人工复核。")
                numbers = sorted(read.header_parts(sheet, read.section(sheet, "重要特性区").resolved.header_row - 1, sites=wrong_part_sites))
                matches = same_unique([part], numbers, key=lambda value: value)
                if matches is None:
                    unresolved_parts.append(original_name(plan))
                    continue
                if not matches:
                    others.extend(sorted(numbers) or ["未写零件号"])
                    continue
                same_part = True
                section = read.section(sheet, "重要特性区")
                for row in section.rows("特性项目", "特殊特性", optional=("公差规格",)):
                    name = row.value("特性项目")
                    if not meaningful(name):
                        continue
                    written = str(row.value("特殊特性") or "").strip()
                    # The 776 form writes the specification under "SC/特殊特性"; a symbol column holds marks only.
                    is_mark = bool(written) and all(token in _KNOWN for token in mark_tokens(written))
                    declared_spec = str(row.value("公差规格") or "").strip() if "公差规格" in row.columns else ""
                    value = declared_spec or ("" if is_mark else written)
                    read.cite(sheet, row.row_index, row.columns["特性项目"].header_col)
                    read.cite(sheet, row.row_index, row.columns["特殊特性"].header_col)
                    if declared_spec:
                        read.cite(sheet, row.row_index, row.columns["公差规格"].header_col)
                    mark = written if written and (declared_spec or is_mark) else None
                    where = f"PGQP1“{sheet.title}”第{row.row_index}行"
                    name_cell = sheet, row.row_index, row.columns["特性项目"].header_col
                    value_cell = sheet, row.row_index, row.columns["公差规格" if declared_spec else "特殊特性"].header_col
                    if mark is not None:
                        mark = Place.of(mark, sheet, row.row_index, row.columns["特殊特性"].header_col)
                    rows.append((where, Place.of(str(name).strip(), *name_cell), Place.of(value, *value_cell), mark, name_cell, "", not written))
    if not has_table and unresolved_parts:
        raise incomplete("；".join(unresolved_parts) + "；尚不能确认是否含 PGQP1 表。")
    if not has_table:
        defect = _failed_at(read, "pgqp1-table", _PLAN_PART, "提交的采购件质量计划含 PGQP1 表", "同批次采购件质量计划中未定位到PGQP1表。")
        return _proof(read, defects=(defect,))
    if unresolved_parts and not rows:
        raise incomplete(f"PGQP1“{'、'.join(unresolved_parts)}”没有可唯一识读的零件号，不能断定没有同零件号文件。")
    if not rows:
        if others and not same_part:
            read.wrong_documents("采购件质量计划（PGQP1）", part, wrong_part_sites)
            return _supply_failure(read, f"同批次PGQP1的零件号为{'、'.join(sorted(set(others)))}，与PFMEA零件号{part}不同。", _PLAN_PART)
        defect = _failed_at(read, "pgqp1-rows", _PLAN_PART, "同零件号的 PGQP1 表列出重要特性", f"零件号{part}的PGQP1表重要特性区中未读到写有特性项目的行。")
        return _proof(read, defects=(defect,))
    items = read.items(ctx)
    points: list[ScopeDefect] = []
    notes: list[str] = []
    pending = [f"PGQP1“{name}”未能确定零件号及覆盖范围。" for name in unresolved_parts]
    compare_columns(read, rows, items, points, notes, pending, strict_keys=False)
    unmarked = sum(1 for row in rows if row[3] is None)
    if unmarked:
        notes.append(f"其中{unmarked}项PGQP1未写特殊特性符号，只核对名称与公差。")
    if skipped := sum(history_row(row[1], row[3]) for row in rows):
        pending.append(f"另有{skipped}行按修改记录行未比对。")
    return _proof(read, defects=points, gaps=pending, notes=notes, summary=f"PGQP1零件号{part}的{len(rows) - skipped}项特性均按“公差值＋特性名”在PFMEA中出现。")


def movement_only(description: str) -> bool | None:
    """This clause exempts only pure logistics, not every activity that uses a transport lane."""
    verb = r"搬运|运输|转运|移动|transport|movement|transfer"
    if not re.search(verb, description, re.I):
        return False
    if re.fullmatch(
        rf"(?:(?:仅(?:负责)?|单纯|只负责|辅助)?(?:物料|工件|零件|产品|原料)?(?:{verb})(?:工序)?(?:[，,（(]?不改变产品状态[）)]?)?|(?:material |part )?(?:transport|movement|transfer)(?: only)?)",
        description,
        re.I,
    ):
        return True
    # A second explicitly concurrent operation is not pure movement. An unfamiliar
    # routing description ("transport to X") does not alone prove a state change.
    if re.search(r"(?:同步|同时|并(?:进行|执行|完成))[^，,；;。]+|(?:and|while)\s+\w+ing\b", description, re.I):
        return False
    return None


@clause("PFMEA:5", title="PFD主工序在PFMEA中覆盖", formats=FORMATS, read=TABLES)
def cover_by_number_and_name(read: Rows) -> ClauseProof:
    return _check_with_read_gaps(read, _cover_by_number_and_name)


def _cover_by_number_and_name(read: Rows) -> ClauseProof:
    ctx = read.scope
    flow_types = ("过程流程图", "PFD")
    pfds = related_files(read.batch, read.target.audit_id, flow_types, customer="UAES")
    pending_flow = read.untyped() or has_unavailable_counterpart(read.batch, flow_types, customer="UAES")
    if not pfds:
        if pending_flow:
            raise incomplete("同批次有类型或内容尚未核实的冻结原件，尚不能确认是否提交了过程流程图，需人工复核。")
        return ClauseProof(outcomes=(NotApplicable(basis="同批次未提交过程流程图（PFD），缺件只在包级计一次。"),), scope=ReadScope(total=1, checked=1))
    operations, pfd_gaps, pfd_errors = read.pfd_operations(ctx, pfds)
    if pending_flow:
        pfd_gaps.append("尚有冻结原件未定类或不能读取，无法核实其中是否有其它过程流程图及主工序。")
    if pfd_errors and not operations:
        raise pfd_errors[0]
    if pfd_gaps and not operations:
        raise incomplete(f"过程流程图{'、'.join(pfd_gaps)}的工序未能读取，需人工复核。")
    pfmea_gaps: list[str] = []
    items = read.items(ctx)
    steps: dict[str, list[Item | PdfStepItem]] = {}
    unnumbered: list[Item] = []
    step_columns = []
    for sheet in {id(item.sheet.ws): item.sheet for item in items}.values():
        column = read.step_column(sheet)
        if column is None:
            pfmea_gaps.append(f"PFMEA“{sheet.title}”未定位工序号列")
            continue
        current: tuple[str, ...] = ()
        sheet_items = [entry for entry in items if entry.sheet.ws is sheet.ws]
        step_columns.append((sheet, min(entry.row for entry in sheet_items), column, max(entry.row for entry in sheet_items)))
        for sheet_item in sheet_items:
            raw = read.raw(sheet, sheet_item.row, column)
            text = "" if raw is None else str(raw).strip()
            if text:
                current = step_ids(text)
                if not current:
                    pfmea_gaps.append(f"{sheet_item.where()}的工序号未读清")
            if not current:
                unnumbered.append(sheet_item)
            for step_id in current:
                steps.setdefault(step_id, []).append(sheet_item)
    pages_unread = False
    if str(read.doc.path).lower().endswith(".pdf"):
        native, pages = read.pdf_step_items()
        pages_unread = bool(pages)
        for step, native_rows in native.items():
            steps.setdefault(step, []).extend(native_rows)
        if pages:
            pfmea_gaps.append(f"PFMEA原件第{'、'.join(map(str, pages))}页未定位到同一行的工序号、功能与失效模式")
    if pfd_errors and not steps:
        raise pfd_errors[0]
    if not steps or not operations:
        raise incomplete("未能把原件工序号、工序内容与失效模式定位到对应行，无法确认PFD主工序覆盖范围。")
    unsure: list[Any]
    unsure, covered, moves, merged, held, renumbered, same_numbered = [], 0, [], [], [], [], 0
    points: list[ScopeDefect] = []
    step_of = {id(item): step for step, group in steps.items() for item in group}
    described: dict[str, list[str]] = {}
    for written, description, _name, _characteristic in operations:
        for number in step_ids(written):
            described.setdefault(number, []).append(description)

    for written, description, name, characteristic in operations:
        only_moves = movement_only(description)
        # One PFD cell may number several operations ("7 8 9"): each number is an operation of its own.
        numbers = step_ids(written)
        if not numbers:
            pfd_gaps.append(f"{name}的工序号未读清")
            continue
        if only_moves is True:
            moves.append(f"{'/'.join(numbers)} {description}")
            continue
        if temporary_storage(description):
            held.append(f"{'/'.join(numbers)} {description}")
            continue
        for step in numbers:
            # A sub-operation retains its explicit parent number. Never accept a merely similar identifier.
            peers = matching_rows(steps.items(), (step, lambda entry: (entry[0], re.sub(r"[.\-]\d+$", "", entry[0]))))
            analyzed = [item for _, group in peers for item in group]
            proof = next(((item, witness) for item in analyzed if (witness := match_same_operation(read, description, characteristic, item))), None)
            if proof:
                item, witness = proof
                where = read.at(item, "工序号", "功能", "失效模式", "失效起因", "预防控制", "探测控制")
                covered += 1
                same_numbered += 1
                if not operation_labels(description) & operation_labels(item.values.get("功能", "")):
                    merged.append(f"工序{step}“{description}”，{where}{witness}")
                continue
            # The number is only a reference: the same process written as the same name under another number covers it.
            # One to one: a row that is the same-numbered counterpart of another PFD operation is not borrowed.
            seen = {id(item) for item in analyzed}
            candidates = (item for number, group in steps.items() for item in group if id(item) not in seen and not any(same_named_operation(other, item) for other in described.get(number, ())))
            elsewhere = next(((item, witness) for item in candidates if (witness := same_named_operation(description, item))), None)
            if elsewhere:
                item, witness = elsewhere
                where = read.at(item, "工序号", "功能", "失效模式", "失效起因", "预防控制", "探测控制")
                covered += 1
                renumbered.append(f"PFD工序{step}“{description}”对应PFMEA工序{step_of[id(item)]}（{where}{witness}）")
                continue
            # The clause names processes that are different even though they look alike.
            conflict = next(((item, terms) for item in analyzed if (terms := different_operation(description, item.values.get("功能", "")))), None)
            if conflict and not pages_unread and not any(conflict[1][0] in _norm(item.values.get("功能", "")) for item in unnumbered):
                item, (pfd_term, pfmea_term) = conflict
                where = read.at(item, "功能")
                function = " ".join(item.values.get("功能", "").split())
                expected_source = getattr(description, "source", None)
                actual_source = _record_site(read, item, "功能")
                points.append(
                    _failed_at(
                        read,
                        f"operation-identity:{step}",
                        "“喷砂”与“喷丸”是两种不同的工艺，不认作同一道工序",
                        f"两边写成同一道工艺：实际是{pfd_term}的，PFMEA第{item.row}行按{pfd_term}做失效分析；实际是{pfmea_term}的，改正过程流程图",
                        f"过程流程图工序{step}写的是“{' '.join(str(description).split())}”，PFMEA第{item.row}行写的是“{function}”",
                        expected_source,
                        actual_source,
                    )
                )
                if not sites(expected_source, actual_source):
                    pfmea_gaps.append(f"工序{step}的工艺描述未能在两份原件中同时定位。")
                continue
            if not peers:
                missed = f"PFD“{name}”工序{step}“{description}”未定位到对应PFMEA行"
                if pfmea_gaps or only_moves is None:
                    unsure.append(missed)
                else:
                    points.append(
                        _failed_at(
                            read,
                            f"process-coverage:{step}",
                            _PROCESS,
                            f"PFMEA 覆盖过程流程图工序{step}“{description}”，并做失效分析",
                            f"PFMEA 中没有过程流程图工序{step}“{description}”写有失效模式的对应行",
                            _place_site(read, written),
                            _place_site(read, description),
                            *(examined_range(read, sh, lo, col, hi, col) for sh, lo, col, hi in step_columns),
                            *_ranges(read, items, "功能", "失效模式"),
                        )
                    )
                continue
            first = analyzed[0]
            unsure.append(f"工序{step}（PFD“{description}”/产品特性“{characteristic}”，{first.where()}“{first.values.get('功能', '')}”/失效模式“{first.values.get('失效模式', '')}”）")
    if pfd_errors and not points:
        raise pfd_errors[0]
    reminder = f"提醒：PFD中只负责转运的工序{('、'.join(moves[:5]))}不要求失效分析，请留意其在PFMEA中是否体现。" if moves else ""
    if held:
        reminder += f"PFD中工序之间的暂存工序{'、'.join(held[:5])}不算主工序，不要求失效分析。"
    if renumbered:
        shown = "；".join(renumbered[:5])
        reminder += f"提醒：两表同一工序的编号不一致，请统一编号：{shown}。" if same_numbered else f"两表工序编号不同，按工艺内容逐一对应：{shown}。"
    pending = [*pfd_gaps, *pfmea_gaps]
    if unsure:
        pending.append(f"原文尚不能确认同一核心工艺及对应失效分析：{'；'.join(unsure[:5])}{f'等{len(unsure)}处' if len(unsure) > 5 else ''}")
    if pfd_errors:
        pending.append("部分同批过程流程图读取失败，未核实其中的工序。")
    if unnumbered:
        pending.append("未编号的 PFMEA 行未按工序号核对。")
    synonyms = f"其中按核心工艺语义归并：{'；'.join(merged)}。" if merged else ""
    if pending and covered:
        pending.append(f"已确认{covered}道主工序。{synonyms}")
    return _proof(read, defects=points, gaps=pending, notes=(reminder,), summary=f"PFD全部{covered}道主工序均在PFMEA中有核心工艺相同的失效分析。{synonyms}")


def temporary_storage(description: str) -> bool:
    """Only a hold between operations, written as such; finished-goods storage stays a main operation."""
    return bool(re.search(r"暂存|临时(?:存放|存储|放置)|temporary\s*storage", description, re.I)) and not re.search(r"成品|finished", description, re.I)


def same_named_operation(description: str, item: Item | PdfStepItem) -> str | None:
    """The same process under another number: the same name (or a confirmed alias) and a substantive failure mode."""
    function, mode = item.values.get("功能", ""), item.values.get("失效模式", "")
    if not substantive(mode):
        return None
    if operation_labels(description) & operation_labels(function) or confirmed_same_operation(description, function):
        return f"“{' '.join(function.split())}”，失效模式“{mode}”"
    return None


def match_same_operation(read: Rows, description: str, characteristic: str, item: Item | PdfStepItem) -> str | None:
    """The same-number row must show both a matching operation and a substantive failure mode."""
    if not substantive(mode := item.values.get("失效模式", "")):
        return None
    if found := match_written_operation(description, characteristic, item.values):
        return found
    function = item.values.get("功能", "")
    if confirmed_same_operation(description, function):
        return f"PFMEA“{' '.join(function.split())}”与PFD“{' '.join(description.split())}”经确认为同一工序，同行失效模式“{mode}”"
    if isinstance(item, Item):
        named, column = read.recorded_operation(item)
        if column is not None and operation_labels(named) & operation_labels(description):
            read.cite(item.sheet, item.row, column)
            return f"PFMEA工序名称“{named}”，同行失效模式“{mode}”"
    return action_failure_witness(description, function, mode)


def match_written_operation(description: str, characteristic: str, fields: Mapping[str, str]) -> str | None:
    function, mode = fields.get("功能", ""), fields.get("失效模式", "")
    if not substantive(mode):
        return None
    source, target = operation_labels(description), operation_labels(function)
    if source & target:
        return f"“{function}”，失效模式“{mode}”"
    # A named inspection may be identified via its *specific inspection object*, not the word 'check'.
    if source & {"gp12", "检验", "检查", "inspection", "check"}:
        for name in operation_labels(characteristic):
            if any(name + suffix in target for suffix in ("检查", "检验", "检测", "inspection", "check")):
                return f"PFD检验对象“{characteristic}”，PFMEA“{function}”，失效模式“{mode}”"
    # The names recall a storage operation. Require the same concrete stock-control object in its failure analysis.
    if source & {"入库", "仓储", "仓存", "storage", "stock"} and target & {"仓存", "仓储", "入库", "storage", "stock"}:
        for field in ("失效起因", "预防控制", "探测控制"):
            for carrier in ("色标", "标签", "批次号", "库位"):
                if carrier in characteristic and carrier in fields.get(field, ""):
                    return f"“{function}”，PFD“{characteristic}”与{field}“{fields[field]}”均写明{carrier}，失效模式“{mode}”"
    return None


def _place_site(read: Rows, value) -> EvidenceSource | None:
    return cell_site(read, *value.cell) if isinstance(value, Place) and value.cell else getattr(value, "source", None)


def history_row(name: Any, mark: Any) -> bool:
    """A change-history line under the list ("图纸更新 2024/8/27") is not compared as a characteristic."""
    return mark is not None and bool(re.fullmatch(r"\d{2,4}[/.\-]\d{1,2}[/.\-]\d{1,2}", _norm(mark)) or re.search(r"改版理由|revision|版本号|日期|date", _norm(name) + _norm(mark)))


def compare_columns(
    read: Rows,
    rows: list[tuple[Any, ...]],
    items: list[Item],
    points: list[ScopeDefect],
    notes: list[str],
    pending: list[str],
    *,
    strict_keys: bool,
    legends=None,
    named: bool = False,
) -> None:
    """Compare marked characteristics by both keys, naming the source file when there are several lists."""
    table = read.pfmea_characteristics(items)
    rule_quote = _LIST_KEYS if strict_keys else _PLAN_KEYS
    descriptors: dict[str, tuple[int | None, int | None]] = {}
    # The counterpart's rows by name and specification: two rows alike but marked differently leave open which PFMEA
    # row is whose counterpart.
    keyed: dict[tuple[str, str], list[tuple[str, str, Any]]] = {}
    for where, name, value, mark, *_ in rows:
        if mark is not None and not history_row(name, mark):
            keyed.setdefault((characteristic_name(name), tolerance(value)), []).append((where, f"{name} {value}", mark))
    rest: list[str]
    for where, name, value, mark, cells, *rest in rows:
        if history_row(name, mark):
            continue
        key_name, key_tolerance = characteristic_name(name), tolerance(value)
        if not key_name and not key_tolerance:
            pending.append(f"{where}特性{f'（{mark}）' if mark else ''}的名称与规格未能从原件文字读取")
            continue
        if not key_name or not key_tolerance or key_name == key_tolerance:
            observation = f"{where}“{name} {value}”未取得独立的特性名与公差/文字规格，无法按两键配对"
            if strict_keys:
                points.append(
                    _failed_at(
                        read,
                        f"characteristic-keys:{where}:{name}:{value}",
                        rule_quote,
                        "按独立特性名和公差或规格配对",
                        observation,
                        _place_site(read, name),
                        _place_site(read, value),
                        _place_site(read, mark),
                    )
                )
            else:
                pending.append(observation)
            continue
        required = [(key_tolerance, lambda entry: entry[2])] if key_tolerance else []
        paired = [entry[0] for entry in matching_rows(table, (key_name, lambda entry: entry[1]), *required)]
        if not paired and key_name:
            paired = [item for item, _, tolerances in table if key_tolerance in tolerances and any(key_name == characteristic_name(item.values.get(field)) for field in ("失效模式", "失效起因"))]
        if not paired:
            if cells:
                read.cite(*cells)
            observation = f"PFMEA 的功能、要求、失效模式、失效起因中没有特性“{name} {value}”"
            if len(rest) > 1 and rest[1]:
                pending.append(f"{where}未见特殊特性符号，{observation}，需核实是否应纳入比对。")
                continue
            requirement = (
                f"{_named_line(where) if named else '特殊特性清单'}的特性“{name} {value}”：属产品特性的，在功能/要求/产品特性中写出并分析，或在失效模式中写出相关失效模式；"
                f"属过程特性的，在功能/要求/过程特性中写出并分析，或在失效模式/失效原因中写出相关失效模式；特性名称、公差/规格与符号三项与清单一致"
                if strict_keys
                else f"在功能/要求/过程特性中写出 PGQP1 的特性“{name} {value}”，或写出与它相关的失效模式；"
                + ("名称与公差/规格两项都写出并与 PGQP1 相同" if mark is None else "名称、公差/规格与特殊特性符号三项都写出并与 PGQP1 相同")
            )
            left, right = _place_site(read, name), _place_site(read, value)
            scope = _ranges(read, items, "功能", "要求", "失效模式", "失效起因")
            points.append(_failed_at(read, f"characteristic-coverage:{where}", rule_quote, requirement, observation, left, right, *scope))
            if not left or not right or not any(scope):
                pending.append(f"{where}的比对项或 PFMEA 查找范围未能同时定位。")
            continue
        if strict_keys and not re.search(r"\d", key_tolerance):
            pending.append(f"{where}“{name} {value}”为定性特性，原件工序与对端尚未核实，不能只凭相同文本认定配对")
            continue
        if mark is None:
            continue
        # One counterpart row paired with several PFMEA rows: map them one to one by the operation first.
        operation = rest[0] if rest else ""
        if operation and len(paired) > 1:
            same_step = [item for item in paired if same_operation(operation, analysed_operation(read, item, descriptors))]
            paired = same_step or paired
        # Every row alike by name and specification, of this counterpart document or another (a PFMEA row is measured
        # against each), this one included.
        kin = keyed.get((key_name, key_tolerance), ())
        local = (legends or {}).get(id(cells[0].ws), {}) if cells else {}
        compare_values(read, where, f"{name} {value}", mark, paired, points, notes, pending, rule_quote, local, kin=kin, named=named)


def compare_pictured_values(read: Rows, rows, items, pictured, points: list[ScopeDefect], notes: list[str], pending: list[str]) -> None:
    """Pair on two independent keys of the same feature; a dimension or a frame cannot also be its name."""
    for index, (where, name, dimension, mark, _cells) in enumerate(rows, start=1):
        code = f"{where}:{index}"
        if not dimension or name is None:
            pending.append(f"{where}的尺寸或独立特性名称未能完整读取")
            continue
        name_key, spec = characteristic_name(name), _flat(dimension)
        if not name_key or _flat(name) == spec or not re.search(r"[一-鿿]|[a-z]{2,}", name_key) or name_key in _KNOWN:
            points.append(_failed_at(read, f"pictured-keys:{code}", _LIST_KEYS, "按独立特性名和公差配对", f"{where}“{dimension}”未读到独立特性名，不能以尺寸或框号代替第二键，配对不上"))
            continue
        paired, unread = [], False
        for item in items:
            values = item.values
            names = {characteristic_name(values.get(k)) for k in ("要求", "功能", "失效模式")}
            specs = {_flat(values.get(k)) for k in ("要求", "功能", "失效模式")}
            drawings = (pictured or {}).get(id(item), [])
            if name_key in names and spec in specs or any(_flat(d) == spec and (name_key in names or name_key == characteristic_name(n)) for d, n in drawings):
                paired.append(item)
            if any(not d or (_flat(d) == spec and n is None) for d, n in drawings):
                unread = True
        if not paired:
            if pictured is None or unread:
                pending.append(f"{where}“{name} {dimension}”：PFMEA相关图片未能定位或读全，尚不能核对两键")
            else:
                points.append(_failed_at(read, f"pictured-coverage:{code}", _LIST_KEYS, "PFMEA 覆盖同名且同公差的特性", f"{where}“{name} {dimension}”（{mark}）按特性名及公差在PFMEA中配对不上，缺项"))
            continue
        compare_values(read, code, dimension, mark, paired, points, notes, pending, _LIST_KEYS)


def compare_values(
    read: Rows,
    where: str,
    feature: str,
    mark: str,
    paired: list[Item],
    points: list[ScopeDefect],
    notes: list[str],
    pending: list[str],
    rule_quote: str,
    local=None,
    *,
    kin: Sequence[tuple[str, str, Any]] = (),
    named: bool = False,
) -> None:
    """Compare a known set of candidate rows; do not use the expected class to choose which row is in scope. ``kin``:
    the counterpart rows alike by name and specification, this one among them; ``named``: rows called by their file."""
    column = "类别"
    expected = resolved_class(mark, local or {})
    values = [item.values.get(column, "") for item in paired]
    actual = {resolved_class(value, local or {}) for value in values}
    if expected is None or None in actual:
        pending.append(f"{where}特性“{feature}”类别符号未定义或存在互相冲突的图例")
        return
    if expected in actual:
        if len(actual) != 1:
            pending.append(f"{where}同名同规格对应多行且类别不一致，不能用类别反选行")
        else:
            differing = next(((item, value) for item, value in zip(paired, values) if _norm(value) != _norm(mark)), None)
            if differing:
                listed = f"“{mark}”" if mark else "清单未写类别符号"
                written = f"“{differing[1]}”" if differing[1] else "未见类别符号"
                notes.append(f"{where}{listed}与PFMEA第{differing[0].row}行{written}写法不同，按同级/分隔符等价判一致")
        return
    for item in paired[:3]:
        read.at(item, column)
    shown = "、".join(f"第{item.row}行“{value}”" if value else f"第{item.row}行未见类别符号" for item, value in zip(paired[:3], values)) + (f"等{len(paired)}行" if len(paired) > 3 else "")
    marked = _place_site(read, mark)
    operands = sites(marked, *(_record_site(read, item, column) for item in paired))
    if len(operands) != 1 + len(paired) or len({_norm(value) for value in values}) != 1 or unknown_marks(mark) or values[0] and unknown_marks(values[0]):
        observation = f"{where}特性“{feature}”标识为“{mark}”，PFMEA配对行{shown}，标识不一致"
        points.append(_failed_at(read, f"classification:{where}:{feature}", rule_quote, "配对特性的类别符号一致", observation, marked, *(_record_site(read, item, column) for item in paired)))
        pending.append(f"{where}未能定位唯一可修改的类别对应关系。")
        return
    # What each side shows: the PFMEA rows by their own words (their numbering may differ from the counterpart's), and
    # the PFMEA rows to mark as the counterpart document does (the clause measures the PFMEA against it).
    own_names = sites(*(_record_site(read, item, field) for item in paired if (field := _own_field(item))))
    operands = (*operands, *(source for source in own_names if source not in operands))
    rows = "、".join(f"第{item.row}行" for item in paired)
    shown = "、".join(f"第{item.row}行“{own}”" if (own := _own_words(item)) else f"第{item.row}行" for item in paired)
    document = next((document for document in ("特殊特性清单", "PGQP1", "图纸") if where.startswith(document)), "对照文件")
    found = re.search(r"第(\d+)行", where)
    line = _named_line(where) if named else f"{document}第{found.group(1)}行" if found else document
    written = f"写的是“{values[0]}”" if values[0] else "空着"
    # The alike rows marked differently from this one.
    alike = [(other, words, other_mark) for other, words, other_mark in kin if other != where and _norm(other_mark) != _norm(mark)]
    if len(paired) == 1 and not alike:
        requirement = f"PFMEA{rows}的类别栏标“{mark}”，与{_file_of(where) if named else document}一致"
        tail = ("" if named else f"在{document}") + f"标“{mark}”，PFMEA{shown}的类别栏{written}"
        subject = f"{line}“{feature}”" if named else f"“{feature}”"
        # Two counterpart rows paired with the same PFMEA row ask the same cell for the same mark: one change, one
        # point naming every characteristic behind it.
        for kept in points:
            if kept.requirement == requirement and kept.observation.endswith(tail):
                sources = (*kept.sources, *(source for source in operands if source not in kept.sources))
                _merge_point(points, kept, sources, observation=f"{kept.observation[: -len(tail)]}、{subject}{tail}")
                return
        observation = f"{subject}{tail}" if named else f"特性{subject}{tail}"
    else:
        # Several PFMEA rows alike, or counterpart rows alike but marked differently: which row is the counterpart is
        # not said; only the one that is takes the mark.
        documents = {_document_of(where), *(_document_of(other) for other, _words, _mark in alike)}
        if len(documents) > 1:
            # Alike rows in several counterpart documents marked differently: the PFMEA pairs with each, so no mark
            # of it agrees with all; the documents disagree on the class and are made one first. Every row by its file.
            listing = {_document_of(other) for other, _words, _mark in kin}
            count = "两" if len(listing) == 2 else str(len(listing))
            # Every alike row is listed, in reading order: two rows of one list asking the same PFMEA rows for the same
            # class then say the same thing and are one change.
            listed = "；".join(f"{_named_line(other)}“{words}”标“{other_mark}”" for other, words, other_mark in kin)
            # The class cells of every list named: each is where a list is made one.
            operands = (*operands, *(source for source in sites(*(_place_site(read, other_mark) for _other, _words, other_mark in kin)) if source not in operands))
            lines = "两" if len(kin) == 2 else str(len(kin))
            observation = f"名称（不计编号）和规格相同的{lines}行，{count}份{document}标的类别不同：{listed}；PFMEA{shown}的类别栏{written}"
            requirement = (
                f"确定这一特性的类别，{count}份{document}都改成同一个类别，PFMEA{rows}的类别栏照它标"
                if len(paired) == 1
                else f"确定这几个特性各自的类别，{count}份{document}对同一特性标成一样，PFMEA{rows}的类别栏照它标"
            )
            for kept in points:
                if kept.requirement == requirement and kept.observation == observation:
                    _merge_point(points, kept, tuple(dict.fromkeys((*kept.sources, *operands))))
                    return
        else:
            others = "；".join(f"{_named_line(other) if named else _line(document, other)}“{words}”标“{other_mark}”" for other, words, other_mark in alike)
            observation = f"特性“{feature}”在{line}标“{mark}”" + (f"（同名同规格的{others}）" if others else "") + f"；PFMEA{shown}的类别栏{written}"
            requirement = f"PFMEA{rows}中与{line}对应的那一行，类别栏标“{mark}”" if len(paired) > 1 else f"PFMEA{rows}与{line}对应的，类别栏标“{mark}”；与同名同规格的另一行对应的，按那一行标"
    points.append(_failed_at(read, f"classification:{where}", rule_quote, requirement, observation, *operands))


def _merge_point(points: list[ScopeDefect], kept: ScopeDefect, sources: tuple[EvidenceSource, ...], *, observation: str | None = None) -> None:
    """Update the single correction shared by several counterpart rows."""
    scope = ReadScope(total=len(sources), checked=len(sources), searched_sources=sources)
    points[points.index(kept)] = kept.model_copy(update={"observation": observation or kept.observation, "sources": sources, "scope": scope})


def _file_of(where: str) -> str:
    """The file of a counterpart row: 「《清单 (1).xlsx》」."""
    found = re.fullmatch(r".*?“(.+)”第\d+行", where)
    return f"《{found.group(1)}》" if found else _document_of(where)


def _own_field(item: Item) -> str | None:
    """The PFMEA field a row names its characteristic in: 功能, else 要求."""
    return next((field for field in ("功能", "要求") if str(item.values.get(field) or "").strip()), None)


def _own_words(item: Item) -> str:
    return " ".join(str(item.values.get(field) or "").split()) if (field := _own_field(item)) else ""


def _document_of(where: str) -> str:
    """The counterpart document a row is of: its place without the row (「特殊特性清单“清单.xlsx”」)."""
    return re.sub(r"第\d+行$", "", where)


def _named_line(where: str) -> str:
    """A row of another counterpart document, by its file: 「《清单 (1).xlsx》第16行」."""
    found = re.fullmatch(r".*?“(.+)”(第\d+行)", where)
    return f"《{found.group(1)}》{found.group(2)}" if found else where


def _line(document: str, where: str) -> str:
    found = re.search(r"第(\d+)行", where)
    return f"第{found.group(1)}行" if found else document


def same_operation(written: str, analysed: str) -> bool:
    return bool(operation_labels(written) & operation_labels(analysed)) or confirmed_same_operation(written, analysed)


def analysed_operation(read: Rows, item: Item, descriptors: dict[str, tuple[int | None, int | None]]) -> str:
    """The operation a PFMEA row analyses: its own operation-name cell, else the function written where its step starts."""
    sheet = item.sheet
    if sheet.title not in descriptors:
        column = read.section(sheet, "PFMEA失效区").columns(optional=("分析工序",)).get("分析工序")
        descriptors[sheet.title] = (column.header_col if column else None, read.step_column(sheet))
    col, step = descriptors[sheet.title]
    if col is not None:
        actual = read.raw(sheet, item.row, col)
    elif step is not None:
        start = next((i for i in range(item.row, 0, -1) if read.raw(sheet, i, step) not in (None, "")), None)
        actual = read.raw(sheet, start, item.columns["功能"]) if start and "功能" in item.columns else ""
    else:
        actual = ""
    return "" if actual is None else str(actual)


def compare_row_keys(read: Rows, items, name, spec, mark, operation, local):
    """Match a qualitative process characteristic only on all four named keys."""
    wanted, spec_key = characteristic_name(name), tolerance(spec)
    if not wanted or not spec_key or wanted == spec_key or not operation:
        return None
    descriptors: dict[str, tuple[int | None, int | None]] = {}
    matches = []
    for item in items:
        actual = analysed_operation(read, item, descriptors)
        fields = [item.values.get(field, "") for field in ("功能", "要求", "失效模式", "失效起因")]
        if not actual or not substantive(item.values.get("失效模式", "")) or not operation_labels(operation) & operation_labels(str(actual)):
            continue
        if wanted in {characteristic_name(field) for field in fields} and spec_key in {tolerance(field) for field in fields}:
            matches.append(item)
    if not matches:
        return False
    codes = {resolved_class(item.values.get("类别", ""), local) for item in matches}
    if len(codes) > 1 or None in codes:
        return None
    for item in matches[:2]:
        read.at(item, "功能", "要求", "类别", "失效模式")
    return codes == {resolved_class(mark, local)}


def missing_value_at_marked_row(read: Rows, items):
    conventions = set()
    for item in items:
        suffix = own_class(item.values.get("功能", ""))
        code = read.raw(item.sheet, item.row, item.columns["类别"]) if "类别" in item.columns else ""
        if suffix and code and not unknown_marks(code) and mark_class(suffix) == mark_class(code):
            conventions.add((id(item.sheet.ws), mark_class(suffix)))

    for item in items:
        name, name_col = item.values.get("功能", ""), item.columns.get("功能")
        suffix = own_class(name)
        if not suffix or (id(item.sheet.ws), mark_class(suffix)) not in conventions:
            continue
        category = item.columns.get("类别")
        if name_col is None or category is None or str(read.raw(item.sheet, item.row, name_col) or "").strip() != name:
            continue
        if read.raw(item.sheet, item.row, category) not in (None, ""):
            continue
        if read.graphic_at(item, category):
            raise incomplete(f"{read.at(item, '功能', '类别')}的类别栏可能含图形，不能认定漏标，需人工复核。")
        defect = _failed_at(
            read,
            "marked-row-classification",
            _CLASSIFICATION,
            f"在本行“特殊特性”列或“分类”列标出类别{suffix}",
            f"特性名称“{name}”带类别号{suffix}，本行类别栏空着",
            cell_site(read, item.sheet, item.row, name_col),
            cell_site(read, item.sheet, item.row, category),
        )
        return _proof(read, defects=(defect,), gaps=("证实本行漏标后，未继续核对其余行及同批清单。",))
    return None
