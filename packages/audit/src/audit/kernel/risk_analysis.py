"""Clause declarations; the field names, thresholds and exception policies belong to the rule that uses them."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from math import prod
from typing import Any, Literal

from audit.checker_lib.uaes.diagnostic_sites import cell_site, checked_text_range, examined_range, occurrence, sites
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.fmea import (
    _DATE,
    _KNOWN,
    Characteristic,
    DrawnFeature,
    Item,
    PdfStepItem,
    Rows,
    _flat,
    _norm,
    action_failure_witness,
    characteristic_name,
    confirmed_same_operation,
    different_operation,
    mark_class,
    mark_tokens,
    meaningful,
    name_readings,
    operation_labels,
    own_class,
    placeholder,
    resolved_class,
    step_ids,
    substantive,
    tolerance,
    unknown_marks,
)
from audit.checker_lib.uaes.resources import pfmea, pgqp1
from audit.checker_lib.uaes.score_descriptions import DETECT, EFFECT, PREVENT, Unsettled, read_categories, wording_question, written_absent
from audit.checker_lib.uaes.tables import ScanSheet, sheet_extent
from audit.contracts import AuditInput, EvidenceSource
from audit.engine.rule_engine import Decision, ReadAbort, Sheet, Table
from audit.engine.rule_engine.context import unable as incomplete
from audit.kernel.table_receipts import observed_conflict, supply_defects, table_gap, table_met, table_proof, table_unread, with_confirmed
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, FileSpan, PdfCell, PdfPage, WordCell
from audit.proofs import (
    OPERATION_PAIR_CRITERION,
    ClauseProof,
    ClosedSearch,
    Defect,
    FeatureLists,
    Met,
    NotApplicable,
    OperationSources,
    PlanFeatures,
    PointOutcome,
    ReadFailure,
    ReadScope,
    RelationCheckpoint,
    RiskScores,
    RuleGap,
    ScopeDefect,
    SearchCriterion,
    SearchFacts,
    SearchHit,
    SearchResult,
    SupplyDefect,
    Undetermined,
    UnreadGap,
    Violated,
)
from audit.tools.audit_ir import Read, Unread, check_scalar
from audit.tools.batch import original_name, registered_counterparts, version_of
from audit.tools.compare import contains_match, normalized_text_key, part_number_in_excerpt, same_unique
from audit.tools.part_consensus import has_batch_part_consensus
from audit.tools.relations import matching_rows
from audit.tools.scan_transcription import BLOCK_MARKS, UNREADABLE, text_visible

_CLASSIFICATION = "“特殊特性”列或“分类”列对关键、重要或特殊特性有符号标识"
_LIST_PART = "同批次须提交同项目、同物料编号的独立特殊特性清单"
_LIST_KEYS = "第 3、4 项所称“特性标识一致”含特性名称、公差/规格与符号三项，任一项不一致即按标识不一致判"
_PLAN_KEYS = "已覆盖的特性，其名称、公差/规格与特殊特性符号也须与 PGQP1 一致"
_PLAN_PART = "同批次须存在同零件号的独立《采购件质量计划》文件，且含 PGQP1 表"
_PROCESS = "过程流程图（PFD）中的全部主工序，均须在 PFMEA 中被覆盖并开展失效分析"
_FLOW_PART_MISMATCH = "同批次已提交过程流程图，但其零件号（物料编号）与本文件不一致、且同批次送审资料无据证实总成与子件或版本对应关系的，按比对源错配判不通过"


def _written_part(part: str, source: EvidenceSource | None) -> str:
    if source is None:
        return part
    pattern = r"\s*".join(map(re.escape, "".join(part.split())))
    hit = re.search(pattern, source.excerpt)
    return hit.group(0).strip() if hit else part


def _read_sources(read: Rows) -> tuple[EvidenceSource, ...]:
    return tuple(read.facts.reads.sources)


def _proof(
    read: Rows,
    *,
    defects: Iterable[Defect] = (),
    gaps: Iterable[str] = (),
    summary: str = "",
    notes: Iterable[str] = (),
    pending: Iterable[Undetermined] = (),
    relation_checks: tuple[RelationCheckpoint, ...] = (),
) -> ClauseProof:
    outcomes: list[PointOutcome] = [Violated(defect=point) for point in dict.fromkeys(defects)]
    outcomes.extend(Undetermined(gap=UnreadGap(point_id=f"pfmea-unread:{index}", scope_label="PFMEA 条款范围", reason=reason)) for index, reason in enumerate(dict.fromkeys(gaps), start=1))
    outcomes.extend(pending)
    return table_met(read, summary, notes) if summary and not outcomes else table_proof(read, outcomes, notes, relation_checks=relation_checks)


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


def _supply_failure(read: Rows, reason: str, quote: str) -> ClauseProof:
    defects: list[Defect] = []
    for defect in supply_defects(read):
        found = "".join((defect.found_part_number or "").split())
        if defect.mode == "missing" or any(source.file_version_id != read.doc.file_version_id and found in "".join(source.excerpt.split()) for source in defect.sources):
            defects.append(defect)
        else:
            defects.append(_failed_at(read, defect.point_id, quote, defect.document, reason, *defect.sources).model_copy(update={"point_id": defect.point_id}))
    return _proof(read, defects=defects or (_failed_at(read, "batch-counterpart", quote, "提交符合条文要求的同批文件", reason),), notes=(reason,) if defects else ())


def _absent_action(name: str, label: str | None, raw: object) -> str:
    """What the original shows for one missing high-risk action fact, its column called by the original's own name."""
    text = "" if raw is None else str(raw).strip()
    if label is None:
        return f"没有{name}栏"
    if text in BLOCK_MARKS:
        return f"“{label}”栏只见黑色遮挡块（{text}），按条文视为未填{name}"
    if raw == UNREADABLE:
        absent = "无措施" if name == "建议措施" else f"未填{name}"
        return f"“{label}”栏各次识读均为{absent}，写法不一致"
    return f"“{label}”栏写的是“{text}”" if text else f"“{label}”栏空着"


def _risk_actions(labels: Mapping[str, str], combined: bool, present: Mapping[str, bool], written: Mapping[str, object]) -> tuple[str, str]:
    """(what the original shows, what a high-risk row needs) for the facts it lacks, by the columns the form has and
    their own names: a combined owner/date column is one column, a fact already written is not asked for again."""
    shown: list[str] = []
    asks: list[str] = []
    if present.get("建议措施") is False:
        label = labels.get("建议措施")
        shown.append(_absent_action("建议措施", label, written["建议措施"]))
        asks.append(f"在“{label}”栏写明措施" if label else "写明建议措施")
    missing = [name for name in ("责任人", "目标完成日期") if present.get(name) is False]
    if combined and missing:
        label, text = labels["责任人"], str(written["责任人"] or "").strip()
        lacking = "和".join(missing)
        if text == UNREADABLE or text in BLOCK_MARKS:
            shown.append(_absent_action(lacking, label, text))
        else:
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
    for row in range(max(1, header - 1), min(sheet.ws.max_row, header + 2) + 1):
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
    if field in item.score_sites:
        return item.score_sites[field]
    col = item.columns.get(field)
    if col is None:
        return None
    source = cell_site(read, item.sheet, item.row, col)
    # Rows may carry a value forward across cells. A blank cell cannot support the inherited value.
    return source if source is not None and _norm(source.excerpt) == _norm(item.values.get(field, "")) else None


@dataclass(frozen=True)
class ScoreConflict:
    clause: str
    field: str
    forbidden: tuple[str, ...]
    explanation: str
    target: str
    operands: tuple[str, ...]


def excluded_values(plan: RiskScores, s: int | None, o: int | None, d: int | None) -> Iterator[ScoreConflict]:
    """Only request facts that can contradict a score. Cite the applicable frozen condition."""
    low, high = plan.cosmetic
    if s is not None and s < plan.safety_min:
        yield ScoreConflict("2", EFFECT, ("safety",), f"安全或法规后果，S={s}低于{plan.safety_min}", f"安全或法规后果的 S 评 {plan.safety_min}～{plan.bounds.upper}", ("严重度",))
    if s is not None and not low <= s <= high:
        yield ScoreConflict("2", EFFECT, ("minor_only",), f"仅轻微外观后果，S={s}不在{low}～{high}", f"仅轻微外观后果的 S 评 {low}～{high}", ("严重度",))
    if o is not None and o <= plan.absent_control_max:
        yield ScoreConflict(
            "3",
            PREVENT,
            ("absent", "instruction_only"),
            f"无预防控制或仅人工指导书，O={o}≤{plan.absent_control_max}",
            f"无预防控制或只有人工指导书的，O 不评 {plan.absent_control_max} 及以下",
            ("频度",),
        )
    if o is not None and o >= plan.physical_control_min:
        yield ScoreConflict("3", PREVENT, ("physical",), f"有物理防错，O={o}≥{plan.physical_control_min}", f"有物理防错的，O 不评 {plan.physical_control_min} 及以上", ("频度",))
    if s is not None and s >= plan.lock_required_at and o == plan.bounds.lower:
        yield ScoreConflict(
            "锁止",
            PREVENT,
            ("absent", "instruction_only", "other"),
            f"S={s}≥{plan.lock_required_at}，未设物理防错或全自动锁死，O={o}",
            f"S≥{plan.lock_required_at} 而没有物理防错或全自动锁死的，O 不评 {o}",
            ("严重度", "频度"),
        )
    if d is not None and plan.bounds.upper is not None and d < plan.bounds.upper:
        yield ScoreConflict("4", DETECT, ("absent",), f"无探测措施，D={d}<{plan.bounds.upper}", f"无探测措施的，D 评 {plan.bounds.upper}", ("探测度",))
    if d is not None and d <= plan.manual_sample_max:
        yield ScoreConflict("4", DETECT, ("manual_spot",), f"人工抽检，D={d}≤{plan.manual_sample_max}", f"人工抽检的，D 不评 {plan.manual_sample_max} 及以下", ("探测度",))
    if d is not None and d >= plan.automatic_min:
        yield ScoreConflict("4", DETECT, ("automatic_poka",), f"自动防错，D={d}≥{plan.automatic_min}", f"自动防错的，D 不评 {plan.automatic_min} 及以上", ("探测度",))


def _history_search(read: Rows, criterion: SearchCriterion, role: str) -> SearchResult:
    ctx = read.scope
    citation = role == "lesson"
    partial: list[str] = []
    if citation:
        if hit := read.lesson_citation(ctx):
            return hit
        observation = "表头、附录、变更履历和修订说明的已读文字中没有写明具体问题、批次或产品的经验教训"
        if read.doc.path.suffix.lower() == ".pdf":
            history = read.pdf_history
            if not history.citation_scope:
                raise incomplete("经验教训的检索区域含未读内容，尚不能确认缺少引用。")
            return ClosedSearch(history.citation_scope, observation)
    else:
        unlocated = False
        for sheet, row, columns, values in read.revision_rows(ctx):
            shown = "；".join(f"{name}“{' '.join(str(value).split())}”" for name, value in values.items() if meaningful(value))
            where = f"“{sheet.title}”第{row}行（{shown}）"
            if all(meaningful(value) and not placeholder(value) for value in values.values()):
                sources = tuple(source for column in columns.values() if (source := cell_site(read, sheet, row, column)) is not None)
                if len(sources) == len(columns):
                    return SearchHit(sources, f"修改记录有效：{where}")
                unlocated = True
            elif len(partial) < 3:
                partial.append(where)
        if read.doc.path.suffix.lower() == ".pdf":
            history = read.pdf_history
            if history.revision:
                return history.revision
            if history.revision_scope and not unlocated:
                return ClosedSearch(history.revision_scope, "已检索全部扫描页的表头、附录、表尾和履历，未见版本号、日期、修改内容与修改人齐全的同一条记录。")
            if history.revision_headings:
                point = criterion.roles[role]
                reason = "已定位修订线索，尚未核实版本、日期、修改内容和修改人是否属于同一条记录，需对照履历行与签署位置。"
                return (UnreadGap(point_id=point.point_id, scope_label=point.requirement, reason=reason, sources=history.revision_headings),)
        if unlocated:
            raise incomplete("修改记录所需字段未全部定位到原件。")
        if read.doc.path.suffix.lower() == ".pdf":
            raise incomplete(read.unreadable() or "PDF 表格外的页面文字未按修改记录格式检索，需核对其中的履历。")
        detail = f"（已检索全部工作表的全部行，读到不完整的记录：{'；'.join(partial)}）" if partial else "（已检索全部工作表的全部行）"
        observation = "没有一条同时写明版本号、修改日期、修改内容描述与修改人的修改记录" + detail

    regions: list[EvidenceSource] = []
    label = "经验教训引用" if citation else "修改记录"
    for ws in ctx.workbook.worksheets if ctx.workbook else ():
        sheet = Sheet(ctx, ws)
        height, width = sheet_extent(sheet)
        excluded = read.failure_area(sheet) if citation else None
        # Failure descriptions are not historical inputs. The revision block can occur anywhere.
        body = excluded[0] if excluded else range(0)
        spans = ((1, body.start - 1), (body.stop, height)) if body else ((1, height),)
        if place := read.unread_graphic(sheet, excluded):
            if excluded and (views := read.history_views(sheet, spans, excluded)):
                regions.extend(views)
                continue
            raise incomplete(f"{label}检索未完成，{place}。")
        for first, last in spans:
            if first > last:
                continue
            region = checked_text_range(read, sheet, first, 1, last, width)
            if region is None:
                raise incomplete(f"{label}的检索区域含未读原件单元格。")
            regions.append(region)
    if not regions:
        raise incomplete(f"未能定位{label}的检索范围。")
    return ClosedSearch(tuple(regions), observation)


def require_citation_and_record(criterion: SearchCriterion, read: Rows) -> SearchFacts:
    results: dict[str, SearchResult] = {}
    for name, role in criterion.roles.items():
        try:
            results[name] = _history_search(read, criterion, name)
        except ReadAbort as stop:
            if stop.decision != Decision.UNABLE:
                raise
            results[name] = (UnreadGap(point_id=role.point_id, scope_label=role.requirement, reason=stop.message),)
    return SearchFacts(results)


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


# AIAG-VDA action priority for PFMEA sheets that use AP instead of RPN.
_O_BANDS, _D_BANDS = ((8, 10), (6, 7), (4, 5), (2, 3), (1, 1)), ((7, 10), (5, 6), (2, 4), (1, 1))
_AP = {
    (9, 10): ("HHHH", "HHHH", "HHHM", "HMLL", "LLLL"),
    (7, 8): ("HHHH", "HHHM", "HMMM", "MMLL", "LLLL"),
    (4, 6): ("HHMM", "MMML", "MLLL", "LLLL", "LLLL"),
    (2, 3): ("MMLL", "LLLL", "LLLL", "LLLL", "LLLL"),
    (1, 1): ("LLLL", "LLLL", "LLLL", "LLLL", "LLLL"),
}


def _action_priority(s: int, o: int, d: int) -> str:
    row = next(value for (low, high), value in _AP.items() if low <= s <= high)
    band = next(index for index, (low, high) in enumerate(_O_BANDS) if low <= o <= high)
    column = next(index for index, (low, high) in enumerate(_D_BANDS) if low <= d <= high)
    return row[band][column]


def _action_rows(read: Rows, item: Item, columns: Mapping[str, int], initial_rows: set[tuple[str, int]]) -> Iterator[int]:
    """One initial tuple can span several independent actions and revised ratings."""
    yield item.row
    sheet = item.sheet
    if not sheet.ctx.ops:
        return
    ends = []
    for role in RiskScores.roles:
        if role not in item.columns:
            return
        span = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, item.row, item.columns[role])
        if not span:
            return
        ends.append(span.max_row)
    followup = [name for name in columns if name in {"建议措施", "责任人", "目标日期", "采取的措施"} or name.endswith("'")]
    for row in range(item.row + 1, min(ends) + 1):
        if (sheet.title, row) in initial_rows:
            break  # Another cause can share the three ratings but owns its own actions.
        if any(read.anchored_here(sheet, row, columns[name]) and read.bound_value(item, row, name, columns) not in (None, "") for name in followup):
            yield row


def compare_row_values(read: Rows, selection: RiskScores) -> ClauseProof:
    from audit.clause_execution import active_clause
    from audit.tools import survey
    from audit.tools.scan_transcription import GridSurvey, _CellText, crosscheck_cells
    from audit.tools.visual import visual_frame

    disputed: dict[EvidenceSource, Unread] = {}
    run = active_clause.get()
    reviewing = False
    cell_checks: dict[PdfPage, str | ReadFailure | None] = {}
    deferred: set[EvidenceSource] = set()

    def focus(site: PdfPage) -> str | ReadFailure | None:
        if site not in cell_checks:
            version = read.doc.file_version_id
            scan = read.facts.transcribed_page(version, site.page)
            if not scan or not scan.pair.grids:
                return None
            cell_checks[site] = scan.reread_cell(read.doc.path, visual_frame(site, version=version))
        return cell_checks[site]

    panels = read.score_panels(selection, focus)

    def close_read(source: EvidenceSource) -> Read[str] | Unread:
        if source.kind != "visual" or not isinstance(source.locator, PdfPage):
            return Read(source.excerpt, source)
        scan = read.facts.transcribed_page(source.file_version_id, source.locator.page)
        if not scan or not scan.pair.grids:
            return Read(source.excerpt, source)
        # Replay actual close-ups once per cell. An unobserved cell remains
        # eligible for a fresh read after the independent panel survey.
        if source.locator not in cell_checks and not reviewing and run and run.supplied:
            index = len(run.image_readings)
            if index >= len(run.supplied.image_readings) or run.supplied.image_readings[index].operation != _CellText.__name__:
                deferred.add(source)
                return Unread("原格放大后仍未确认读数", source)
        text = focus(source.locator)
        if isinstance(text, ReadFailure):
            return Unread(text.reason, source, failure=text)
        if text is None:
            return Unread("原格放大后仍未确认读数", source)
        if text.strip() != source.excerpt.strip():
            return Unread("扫描评分与原格放大读数不一致", source)
        return Read(source.excerpt, source)

    # A calculation can identify a conflict, never the digit that should replace an operand.
    # First collect the exact operands for all such points. Only revisit those tables.
    operands: dict[PdfPage, EvidenceSource] = {}
    supported: set[PdfPage] = set()
    errors: dict[PdfPage, ReadFailure] = {}

    def product_gap(where: str, sources: Sequence[EvidenceSource | None]) -> Undetermined | None:
        selected = {source.locator: source for source in sources if source is not None and isinstance(source.locator, PdfPage) and source.locator in cell_checks}
        if collecting:
            operands.update(selected)
            return None
        missing = [site for site in selected if site not in supported]
        if not missing:
            return None
        failure = next((errors[site] for site in missing if site in errors), None)
        reason = failure.reason if failure else "整表核读未确认乘积所用的原格读数"
        return table_gap(f"{where}/product", "风险值核算", reason, (selected[site] for site in missing), failure=failure)

    collecting = True
    original = _score_panels(read, selection, panels, close_read, disputed, product_gap)
    collecting = False
    if operands:
        version = read.doc.file_version_id
        pages = (page for number in sorted({loc.page for loc in operands}) if (page := read.facts.transcribed_page(version, number)))
        for site, text in crosscheck_cells(read.doc.path, version, pages, set(operands)).items():
            source = operands[site]
            if isinstance(text, ReadFailure):
                errors[site] = text
            elif text is not None:
                if text.strip() == source.excerpt.strip():
                    supported.add(site)
                else:
                    disputed[source] = Unread("扫描评分与整表原格读数不一致", source)
    before = len(run.image_readings) if run else 0
    prior = {site: len(sheet.observations[key]) for sheet in panels for key, site in sheet.sites.items()} if survey.enabled(GridSurvey) else {}
    if read.facts.survey_scans(panels) or (deferred and run and len(run.image_readings) > before):
        reviewing = True
        for source in deferred:
            disputed.pop(source, None)
        fresh = {
            site: sheet.observations[key][-1]
            for sheet in panels
            for key, site in sheet.sites.items()
            if key not in sheet.without_crop and len(sheet.observations[key]) > prior[site] and sheet.confirmed(key)
        }
        supported.update(fresh)
        # A null close-up made no claim. An independent view of this exact cell can
        # supply its check, never override a conflicting digit or a failed request.
        recovered = {site: text for site, text in fresh.items() if site in cell_checks and cell_checks[site] is None}
        cell_checks.update(recovered)
        for source in tuple(disputed):
            if isinstance(source.locator, PdfPage) and (observed := recovered.get(source.locator)) is not None and observed.strip() == source.excerpt.strip():
                disputed.pop(source, None)
    if reviewing or operands.keys() - supported:
        return _score_panels(read, selection, panels, close_read, disputed, product_gap)
    return original


def _score_panels(
    read: Rows,
    selection: RiskScores,
    panels: tuple[ScanSheet, ...],
    close_read: Callable[[EvidenceSource], Read[str] | Unread],
    disputed: dict[EvidenceSource, Unread],
    product_gap: Callable[[str, Sequence[EvidenceSource | None]], Undetermined | None],
) -> ClauseProof:
    # A row may prove a numeric defect without successfully reading what its scoring describes.
    items, gaps = read.score_items(panels)
    quotes = selection.quotes
    constraints = []
    pending: list[Undetermined] = []
    low_detection: list[str] = []
    middle_occurrence: list[str] = []
    points: list[Defect] = []
    score_proofs: list[ClauseProof] = []
    confirmed: list[Met] = []
    fully_scored = 0
    obscured = {sheet.sites[key] for sheet in panels for key, ink in sheet.marked.items() if not text_visible(ink)}

    def limitation(site: EvidenceSource | None, reason: str) -> str:
        if site and site.locator in obscured:
            return "格内有遮挡，不能确认完整内容"
        return reason

    def score_fact(source: EvidenceSource) -> Read[str] | Unread:
        text = source.excerpt
        if source.kind == "visual" and text == UNREADABLE:
            return Unread(limitation(source, "原件评分未读清"), source)
        if source in disputed:
            return disputed[source]
        if text.strip() and selection.bounds.evaluate(text) is False:
            return close_read(source)
        return Read(text, source)

    def check_score(source: EvidenceSource, label: str, where: str, quote: str) -> bool:
        check = check_scalar(score_fact(source), selection.bounds, point_id=f"{where}/score-{label}", field=f"初始{label}", rule_quote=quote)
        score_proofs.append(check)
        points.extend(outcome.defect for outcome in check.outcomes if isinstance(outcome, Violated))
        pending.extend(outcome for outcome in check.outcomes if isinstance(outcome, Undetermined))
        return check.status == "PASS"

    def unread(item: Item, role: str, col: int | None, reason: str = "未读清") -> None:
        where = item.where()
        site = cell_site(read, item.sheet, item.row, col)
        if site is None and isinstance(item.sheet, ScanSheet):
            # A missing heading still belongs to the page we examined. No cell was located.
            site = read.facts.reads.record(PdfPage(page=item.sheet.page), "", visual=True)
        label = selection.roles.get(role)
        suffix = f"score-{label}" if label else role
        pending.append(table_gap(f"{where}/{suffix}", role, f"{where}的{role}{limitation(site, reason)}。", (site,)))

    def fail(kind: str, code: str, requirement: str, observation: str, *sources: EvidenceSource | None) -> None:
        points.append(_failed_at(read, code, quotes[kind], requirement, observation, *sources))

    def product_supported(where: str, *sources: EvidenceSource | None) -> bool:
        if issue := product_gap(where, sources):
            pending.append(issue)
            return False
        return True

    def risk_cell(item: Item, field: str, columns: Mapping[str, int]) -> Any:
        sheet = item.sheet
        col = columns[field]
        if item.scan_layout:
            span = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, item.row, col)
            # One printed result cannot cover independently scored rows.
            if span and any(role not in item.columns or read.anchored_here(sheet, row, item.columns[role]) for row in range(span.min_row + 1, span.max_row + 1) for role in selection.roles):
                return UNREADABLE
        return read.bound_value(item, item.row, field, columns)

    def categories(questions: Iterable[tuple[Item, tuple[ScoreConflict, ...]]]):
        return read_categories(
            read,
            ((row, dict.fromkeys(c.field for c in conditions), any(c.field == DETECT and c.forbidden != ("absent",) for c in conditions)) for row, conditions in questions),
        )

    def confirm(site: EvidenceSource | None) -> None:
        if site is not None and isinstance(fact := close_read(site), Unread):
            disputed[site] = fact

    def uncertain(item: Item, role: str) -> bool:
        return item.values.get(role) == UNREADABLE or _record_site(read, item, role) in disputed

    # Resolve disputed observations before any consumer uses a shared value.
    scanned = []
    for item in items:
        if not item.scan_layout:
            continue
        known: dict[str, int] = {}
        for role in selection.roles:
            raw = item.values.get(role)
            if (n := read.integer(raw)) is not None:
                if selection.bounds.accepts(str(n)):
                    known[role] = n
                else:
                    confirm(_record_site(read, item, role))
        checks = excluded_values(selection, known.get("严重度"), known.get("频度"), known.get("探测度"))
        scanned.append((item, tuple(check for check in checks if check.field not in item.unresolved), known))

    # Even matching products cannot confirm operand identity (e.g. swapped O and D).
    scan_description = categories((row, checks) for row, checks, _ in scanned)
    for item, conditions, _ in scanned:
        for condition in conditions:
            description = scan_description(item, condition.field)
            if isinstance(description, Read) and description.raw in condition.forbidden:
                for role in condition.operands:
                    confirm(_record_site(read, item, role))

    for item, _, observed in scanned:
        assert item.scan_layout is not None
        extra = item.scan_layout.actions
        known = {role: value for role, value in observed.items() if not uncertain(item, role)}
        for metric in ("RPN", "AP"):
            if metric not in extra:
                continue
            printed = risk_cell(item, metric, extra)
            if printed == UNREADABLE or not meaningful(printed):
                continue
            rpn = read.integer(printed)
            if len(known) == len(selection.roles):
                agrees = rpn == prod(known.values()) if metric == "RPN" else _norm(printed).upper() == _action_priority(*known.values())
                if agrees:
                    continue
            else:
                if metric != "RPN" or rpn is None or not all(uncertain(item, role) for role in selection.roles if role not in known):
                    continue
                implication = selection.partial_product(rpn, known)
                if implication is None or (implication == "action_if_equal" and selection.grading(extra) == "RPN" and selection.requires_action(rpn=rpn)):
                    continue
            sources = (cell_site(read, item.sheet, item.row, extra[metric]), *(_record_site(read, item, role) for role in known))
            for source in sources:
                confirm(source)

    def printed_risk(item: Item, field: str, columns: Mapping[str, int]) -> Any:
        column = columns[field]
        raw = risk_cell(item, field, columns)
        if item.scan_layout:
            site = cell_site(read, item.sheet, item.row, column)
            if site is not None and site in disputed:
                issue = disputed[site]
                where = item.where()
                pending.append(table_gap(f"{where}/{field}", field, f"{where}的{field}{issue.reason}。", (site,), failure=issue.failure))
                return UNREADABLE
        if raw == UNREADABLE:
            unread(item, field, column)
        return raw

    def confirm_action(point_id: str, summary: str, *operands: EvidenceSource | None) -> None:
        if None in operands:
            pending.append(table_gap(point_id, "措施", "未能定位核对措施所需的全部原件字段。", operands))
            return
        witnesses = tuple(dict.fromkeys(site for site in operands if site is not None))
        confirmed.append(Met(point_id=point_id, witnesses=witnesses, summary=summary))

    def check_action(item: Item, extra: dict[str, int], why: str, *basis: EvidenceSource | None, conditional: bool = False) -> None:
        sheet = item.sheet
        # A high-risk item requires all three facts in the same row. A combined owner/date column
        # must actually contain each; its mere non-emptiness cannot supply the absent fact.
        action, owner, date = (read.bound_value(item, item.row, name, extra) if name in extra else None for name in action_fields)
        combined = extra.get("责任人") is not None and extra["责任人"] == extra.get("目标日期")
        owner_text = _DATE.sub("", str(owner or "")).strip(" \t\r\n,，;；|/、")
        has_owner = substantive(owner_text) and bool(re.search(r"[一-鿿a-zA-Z]", owner_text))
        has_date = bool(_DATE.search(str(date or "")))
        present = {
            "建议措施": substantive(action),
            "责任人": has_owner if combined else substantive(owner_text),
            "目标完成日期": has_date if combined else substantive(date),
        }
        absence: dict[str, tuple[EvidenceSource, ...]] = {}
        for name, raw in zip(action_fields, (action, owner, date), strict=True):
            label = "目标完成日期" if name == "目标日期" else name
            if item.scan_layout and raw == UNREADABLE and (evidence := read.agreed_absence(sheet, item.row, extra[name], name)):
                absence[name] = evidence
                present[label] = False
                continue
            # A partly legible shared heading cannot turn a name alone into a date or vice versa.
            ambiguous = (name == "目标日期" and "责任人" not in extra and not has_date) or (name == "责任人" and "目标日期" not in extra and not has_owner)
            if name not in extra or raw == UNREADABLE or (item.scan_layout and ambiguous and present[label]):
                unread(item, name, extra.get(name))
                del present[label]
        if not all(present.values()):
            missing = {"目标日期" if name == "目标完成日期" else name for name, seen in present.items() if not seen}
            sources: list[EvidenceSource | None] = []
            for name in action_fields:
                if name not in missing:
                    continue
                if name in absence:
                    sources.extend(absence[name])
                elif name in extra:
                    read.cite(sheet, item.row, extra[name])
                    sources.append(cell_site(read, sheet, item.row, extra[name]))
            header = item.scan_layout.header if item.scan_layout else read.section(sheet, "PFMEA失效区").resolved.header_row
            labels = {
                name: _column_label(sheet, header, extra[name], pfmea.ACTION_FIELDS[name], "责任人及目标完成日期" if combined and name != "建议措施" else name)
                for name in action_fields
                if name in extra
            }
            shown, needs = _risk_actions(labels, combined, present, {"建议措施": action, "责任人": owner, "目标完成日期": owner if combined else date})
            if conditional:
                if not product_supported(item.where(), *basis):
                    return
                fail(
                    "组合",
                    "risk-product-or-action",
                    f"核对初始评分和 RPN，使 RPN 等于 S×O×D。若属高风险，{needs}",
                    f"{why}。若乘积成立，所有合法评分组合均触发高风险措施要求，但{shown}。两项要求无法同时满足",
                    *basis,
                    *sources,
                )
                return
            fail(
                "高风险",
                "risk-action",
                needs,
                f"{why}，属高风险项，{shown}",
                *basis,
                *sources,
            )
        elif len(present) == len(action_fields) and not conditional:
            confirm_action(
                f"{item.where()}/risk-action",
                f"{why}，建议措施、责任人和目标完成日期齐全",
                *basis,
                *(cell_site(read, sheet, item.row, extra[name]) for name in action_fields),
            )

    def check_revision(
        item: Item, row: int, columns: Mapping[str, int], severity: int | None, field: str | None, printed: Any, expected: int | str | None, values: Mapping[str, Any], line: int
    ) -> None:
        sheet = item.sheet
        part = f"第{line}组" if line else ""
        where = f"PFMEA“{sheet.title}”第{row}行{part}"

        def cell(name: str) -> EvidenceSource | None:
            return cell_site(read, sheet, row, columns.get(name))

        def unresolved(name: str, reason: str, failure: ReadFailure | None = None) -> None:
            site = cell(name)
            pending.append(table_gap(f"{where}/{name}", name, f"{where}的{name}{limitation(site, reason)}。", (site,), failure=failure))

        action = "采取的措施"
        taken = read.bound_value(item, row, action, columns) if action in columns else None
        hidden = action not in columns or taken == UNREADABLE or _norm(taken) in BLOCK_MARKS
        if hidden and line <= 1:
            unresolved(action, "未读清，无法确定是否已实施措施")
        if line == 1 and not hidden and substantive(taken):
            unresolved(action, "与多组复评分的归属未核实")
        implemented = not line and not hidden and substantive(taken)
        # A printed equation is checkable even if the action is obscured.
        # The requirement to complete the revised ratings needs evidence of the action.
        risk = next((name for name in ("RPN'", "AP'") if name in columns), None)
        raw_risk = values.get(risk) if risk else None
        if not implemented and raw_risk == UNREADABLE and risk:
            unresolved(risk, "无法确认是否有印刷风险值")
            return
        if not implemented and not substantive(raw_risk):
            return
        ratings: dict[str, int] = {}
        for name in ("S'", "O'", "D'"):
            raw = values.get(name)
            if (site := cell(name)) is not None and site in disputed:
                unresolved(name, disputed[site].reason, disputed[site].failure)
                continue
            if (item.scan_layout and name not in columns) or raw == UNREADABLE or re.fullmatch(r"\d+(?:\s+\d+)+", str(raw).strip()):
                unresolved(name, "未能与本次措施逐项配对")
                continue
            number = read.integer(raw)
            if number is not None and selection.bounds.accepts(str(number)):
                ratings[name] = number
                continue
            if not implemented:
                continue
            site = cell(name)
            if site and isinstance(fact := score_fact(site), Unread):
                unresolved(name, fact.reason, fact.failure)
                continue
            shown = str(raw).strip() if raw is not None else ""
            observation = f"没有改进后{name[0]}′栏" if name not in columns else f"改进后{name[0]}′写的是“{shown}”" if shown else f"改进后{name[0]}′空着"
            fail("措施后", f"revised-score-{name}:{where}", "已填采取的措施的行，改进后 S′、O′、D′ 都填 1～10 的整数", f"已填采取的措施，{observation}", cell(action), site)

        def read_risk(name: str) -> int | str | None:
            raw = values.get(name)
            if (source := cell(name)) is not None and source in disputed:
                unresolved(name, disputed[source].reason, disputed[source].failure)
            elif raw == UNREADABLE:
                unresolved(name, "未读清")
            elif substantive(raw):
                value = read.integer(raw) if name == "RPN'" else _norm(raw).upper()
                if value is not None and (name == "RPN'" or value in risk_order):
                    return value
                unresolved(name, "无法确定唯一的印刷风险值")
            return None

        def impossible_product(value: int | str | None) -> bool:
            if not isinstance(value, int) or risk != "RPN'":
                return False
            known = {role: ratings[letter + "'"] for role, letter in selection.roles.items() if letter + "'" in ratings}
            missing = [letter + "'" for role, letter in selection.roles.items() if role not in known]
            return all(values.get(key) == UNREADABLE or cell(key) in disputed for key in missing) and selection.partial_product(value, known) == "impossible"

        reported = read_risk(risk) if risk else None
        calculated = None
        if len(ratings) == 3:
            factors = ratings["S'"], ratings["O'"], ratings["D'"]
            calculated = _action_priority(*factors) if (risk or field) in {"AP'", "AP"} else prod(factors)
            if risk and reported == calculated:
                witnesses = tuple(site for name in (risk, *ratings) if (site := cell(name)) is not None)
                if len(witnesses) == 4:
                    confirmed.append(Met(point_id=f"{where}/revised-risk-value", witnesses=witnesses, summary=f"{part}改进后{risk}与同组 S′/O′/D′ 一致"))
                else:
                    unresolved(risk, "未能定位全部复评原值")
        if risk and reported is not None and (reported != calculated if calculated is not None else impossible_product(reported)):
            # A conflict with the computed value never identifies the erroneous operand.
            for name in (risk, *tuple(ratings)):
                source = cell(name)
                if source is not None and isinstance(fact := close_read(source), Unread):
                    disputed[source] = fact
                    unresolved(name, fact.reason, fact.failure)
                    if name == risk:
                        reported = None
                    else:
                        ratings.pop(name)
                        calculated = None
            risk_sources = (cell(risk), *(cell(name) for name in ratings))
            if reported is not None and (calculated is not None or impossible_product(reported)) and (risk != "RPN'" or product_supported(f"{where}/revised", *risk_sources)):
                basis = f"按同组三项评分应为 {calculated}" if calculated is not None else "按已确认的评分，剩余评分取任一合法组合均不满足该乘积"
                fail(
                    "7",
                    "revised-risk-value" + part,
                    f"改进后{risk}与同组 S′/O′/D′ 一致",
                    f"{part}改进后{risk}写的是 {reported}，{basis}",
                    *risk_sources,
                )
        if not implemented:
            return
        if len(ratings) == 3:
            confirm_action(f"{where}/revised-scores", "已填采取的措施，改进后 S′、O′、D′ 均为 1～10 的整数", cell(action), *(cell(name) for name in ratings))
        after_severity = ratings.get("S'")
        if severity is not None and after_severity is not None and after_severity < severity:
            change = design_evidence(str(taken))
            if change is False:
                fail(
                    "措施后",
                    "severity-change",
                    "S′ 低于 S 时，采取的措施写明已实施的设计变更；没有设计变更的，S′ 不低于 S",
                    f"改进后 S′＝{after_severity}，低于 S＝{severity}。采取的措施写的是“{' '.join(str(taken).split())}”，没有写已实施的设计变更",
                    _record_site(read, item, "严重度"),
                    cell("S'"),
                    cell(action),
                )
            elif change is None:
                unresolved(action, "未能确认设计变更已经实施")
        if field == "AP" and risk == "RPN'":
            # The product was checked above. Only compare priorities on an AP form.
            reported = read_risk("AP'") if "AP'" in columns else None
            calculated = _action_priority(ratings["S'"], ratings["O'"], ratings["D'"]) if len(ratings) == 3 else None
        elif not field or (risk and risk != field + "'"):
            if ratings:
                unresolved(action, "前后风险分级口径未能对应")
            return

        def rank(value: Any) -> int | None:
            return read.integer(value) if field == "RPN" else risk_order.get(_norm(value).upper())

        # Printed and calculated comparisons are separate sources for the same obligation.
        for initial_value, revised_value, recorded in ((printed, reported, True), (expected, calculated, False)):
            before, after = rank(initial_value), rank(revised_value)
            if before is None or after is None or after <= before:
                continue
            operands: tuple[EvidenceSource | None, ...]
            if recorded:
                operands = (cell_site(read, sheet, item.row, columns[field]), cell(field + "'"))
            else:
                operands = (*(_record_site(read, item, role) for role in selection.roles), *(cell(name) for name in ratings))
            basis = "原表" if recorded else "按评分核算"
            fail(
                "措施后",
                "revised-rpn" if field == "RPN" else "revised-priority",
                f"改进后的 {field} 不高于初始 {field}",
                f"{basis}改进后 {field} 为 {revised_value}，高于初始 {field} 的 {initial_value}",
                cell(action),
                *operands,
            )
            break

    columns_by_sheet: dict[str, dict[str, int]] = {}
    by_condition: dict[tuple[str, ...], dict[str, tuple[Item, dict[str, int]]]] = {}
    risk_order = {"L": 0, "M": 1, "H": 2}
    action_fields = tuple(pfmea.ACTION_FIELDS)
    initial_rows = {(item.sheet.title, item.row) for item in items}
    for item in items:
        sheet = item.sheet
        extra = item.scan_layout.actions if item.scan_layout else item.native_actions
        columns_by_sheet.setdefault(sheet.title, {}).update(extra)
        where = item.where()
        # 6. Each failure-cause row writes its own initial S, O and D; blank and placeholder are separate problems.
        cause_column = item.columns.get("失效起因")
        cause_row = cause_column is not None and read.anchored_here(sheet, item.row, cause_column) and meaningful(read.bound_value(item, item.row, "失效起因", extra))
        if item.values.get("失效模式") == UNREADABLE:
            unread(item, "失效模式", item.columns.get("失效模式"))
        if item.values.get("失效起因") == UNREADABLE:
            cause_row = False
            unread(item, "失效起因", cause_column)
        scores: dict[str, int] = {}
        ratings: dict[str, EvidenceSource] = {}
        for name, letter in selection.roles.items():
            if name not in item.columns:
                unread(item, name, None, "未能定位对应的初始评分列")
                continue
            column = item.columns[name]
            raw = read.bound_value(item, item.row, name, extra)
            if (not item.scan_layout and raw == UNREADABLE) or not read.score_slot(sheet, item.row, column):
                unread(item, name, column)
                continue
            # Only a physical merge binds a score to several rows. Blank
            # continuation cells must not borrow a number from the row above.
            value = "" if raw is None else str(raw).strip()
            if not value:
                if read.uncomputed(sheet, item.row, column):
                    unread(item, name, column, "是没有计算结果的公式")
                    continue
                if not cause_row and not any(item.values.get(role) not in (None, "", UNREADABLE) for role in selection.roles):
                    unread(item, name, column, "未能确认是否有独立的初始评分")
                    continue
                read.at(item, name)
                source = cell_site(read, sheet, item.row, column)
                if source is not None and source.file_version_id == read.doc.file_version_id and not source.excerpt.strip():
                    check_score(source, letter, where, quotes["6" if cause_row else "1"])
                else:
                    unread(item, name, column)
                continue
            if cause_row and placeholder(raw):
                read.at(item, name)
                fail(
                    "6",
                    f"score-{letter}",
                    f"每个失效起因行的初始{letter}填 1～10 的整数，不填占位词",
                    f"初始{letter}只见黑色遮挡块，按条文视为未填" if value in BLOCK_MARKS else f"初始{letter}填的是占位词“{value}”",
                    cell_site(read, sheet, item.row, column),
                    _record_site(read, item, "失效起因"),
                )
                continue
            if str(read.doc.path).lower().endswith(".pdf") and re.fullmatch(r"\d+(\s+\d+)+", value):
                if item.scan_layout:
                    unread(item, name, column)
                    continue
                site = read.score_in_row(item, name, extra.get("RPN", extra.get("AP")))
                if site is None:
                    unread(item, name, column, "一格中有多个数字，未能确定本行评分")
                    continue
                item.score_sites[name] = site
                value = site.excerpt
            source = _record_site(read, item, name)
            if source is None:
                unread(item, name, column, "未能定位到原件")
                continue
            if not check_score(source, letter, where, quotes["1"]):
                continue
            if (number := read.integer(value)) is not None and selection.bounds.accepts(str(number)):
                scores[name] = number
                ratings[name] = source
        # An unread score blocks the product, not checks whose own operands are available.
        s, o, d = scores.get("严重度"), scores.get("频度"), scores.get("探测度")
        # Compare each jointly read score even when another operand is missing.
        fields = selection.same_conditions
        unknown = [name for name in fields if name in item.columns and placeholder(read.raw(sheet, item.row, item.columns[name]))]
        if unknown:
            sources = tuple(cell_site(read, sheet, item.row, item.columns[name]) for name in unknown)
            pending.append(table_gap(f"{where}/same-condition", "评分一致性", f"{where}的{'、'.join(unknown)}为占位或遮挡，无法核对相同模式与控制条件。", sources))
        elif not item.unresolved.intersection(fields) and all(item.values.get(name) != UNREADABLE for name in fields):
            key = tuple(_norm(item.values.get(name, "")) for name in fields)
            group = by_condition.setdefault(key, {})
            for role in scores:
                group.setdefault(role, (item, scores))
            if different := next((group[role] for role, value in scores.items() if group[role][1][role] != value), None):
                first, earlier = different
                common = [name for name in selection.roles if name in earlier and name in scores]
                sources = tuple(_record_site(read, entry, name) for entry in (first, item) for name in (*fields, *common))
                if None in sources or not key[0]:
                    gaps.append(f"{first.where()}与{where}评分不同，未能确认失效模式及控制条件相同。")
                else:
                    role_names = "/".join(selection.roles[name] for name in common)
                    left, right = ("/".join(str(values[name]) for name in common) for values in (earlier, scores))
                    fail("5", "equal-condition-scores", "同一失效模式和控制条件下的评分改成一致", f"{first.where()}与{where}失效模式和控制条件相同，{role_names} 写成{left}和{right}", *sources)
        constraints.append((item, tuple(condition for condition in excluded_values(selection, s, o, d) if condition.field not in item.unresolved), ratings))
        # Reminders only; neither changes the conclusion.
        if d is not None and d < selection.detection_review_below:
            low_detection.append(where)
        if o is not None and selection.absent_control_max < o < selection.physical_control_min and PREVENT not in item.unresolved and written_absent(read, item, PREVENT):
            middle_occurrence.append(f"{where}O={o}")
        rows = tuple(_action_rows(read, item, extra, initial_rows))
        # A line of revised numbers alone is not a second recommendation.
        actions = [
            replace(item, row=row)
            for row in rows
            if row == item.row
            or any(name in extra and read.anchored_here(sheet, row, extra[name]) and substantive(read.bound_value(item, row, name, extra)) for name in (*action_fields, "采取的措施"))
        ]
        high_severity = selection.requires_action(severity=s)
        # A printed high risk and a calculated high risk independently
        # require action. Resolving a missing factor cannot cancel either.
        equation = selection.equation(extra)
        grade = selection.grading(extra)
        printed = printed_risk(item, equation, extra) if equation else None
        level = printed if grade == equation or grade is None else printed_risk(item, grade, extra)
        rpn = read.integer(printed) if equation == "RPN" else None
        priority = _norm(level).upper() if grade == "AP" else None
        expected: int | str | None = None
        if grade and s is not None and o is not None and d is not None:
            expected = _action_priority(s, o, d) if grade == "AP" else s * o * d
        if grade == "AP" and equation != grade and level != UNREADABLE and priority not in risk_order:
            unread(item, grade, extra[grade])
        high_written = selection.requires_action(rpn=rpn if grade == "RPN" else None, ap=priority)
        for action_item in actions:
            if high_severity:
                check_action(action_item, extra, f"S={s}", _record_site(read, item, "严重度"))
            elif grade and high_written:
                check_action(action_item, extra, f"原表{grade}={str(level).strip()}", read.facts.cite(sheet, item.row, extra[grade]))
        if "采取的措施" in extra or any(name.endswith("'") for name in extra):
            for revision_row in rows:
                groups = read.revision_lines(item, revision_row, extra)
                if not groups:
                    group_sites = (cell_site(read, sheet, revision_row, col) for name, col in extra.items() if name.endswith("'"))
                    pending.append(table_gap(f"{where}/revisions-{revision_row}", "措施后评分", f"{sheet.title}第{revision_row}行的多组复评分不能逐项配对。", group_sites))
                for ordinal, group in enumerate(groups, 1):
                    check_revision(item, revision_row, extra, s, grade, level, expected, group, ordinal if len(groups) > 1 else 0)
        if s is None or o is None or d is None:
            if rpn is None or not all(uncertain(item, role) for role in selection.roles if role not in scores):
                continue
            operands = (cell_site(read, sheet, item.row, extra["RPN"]), *(_record_site(read, item, role) for role in scores))
            if any(site is None or site in disputed for site in operands):
                continue
            basis = "、".join([f"原表 RPN={rpn}", *(f"{selection.roles[name]}={value}" for name, value in scores.items())])
            constraint = selection.partial_product(rpn, scores)
            if constraint == "impossible" and product_supported(where, *operands):
                fail("7", "risk-product", "RPN 等于本行 S×O×D", f"{basis}，剩余评分取任一合法组合均不满足该乘积", *operands)
            elif constraint == "action_if_equal" and not high_written:
                for action_item in actions:
                    check_action(action_item, extra, basis, *operands, conditional=True)
            continue
        fully_scored += 1
        initial = s, o, d
        # 7. RPN = S×O×D, or AP by the action-priority table.
        risk_value = prod(initial)
        ap = expected if isinstance(expected, str) else None
        matched = rpn == risk_value if equation == "RPN" else ap is not None and priority == ap
        if equation and matched:
            risk_sites = tuple(site for site in (cell_site(read, sheet, item.row, extra[equation]), *(_record_site(read, item, role) for role in selection.roles)) if site is not None)
            if len(risk_sites) == 4:
                confirmed.append(Met(point_id=f"{where}/initial-risk-value", witnesses=risk_sites, summary=f"初始{equation}与同组 S/O/D 一致"))
            else:
                unread(item, equation, extra[equation])
        elif equation == "RPN" and printed != UNREADABLE:
            if rpn is None and read.uncomputed(sheet, item.row, extra[equation]):
                gaps.append(f"{where}RPN是没有计算结果的公式")
            elif (rpn is None and cause_row) or (rpn is not None and product_supported(where, cell_site(read, sheet, item.row, extra[equation]), *ratings.values())):
                read.cite(sheet, item.row, extra[equation])
                fail(
                    "7",
                    "risk-product",
                    f"RPN 等于本行 S×O×D，即 {s}×{o}×{d}＝{risk_value}",
                    f"RPN 写的是“{str(printed).strip()}”" if rpn is None and printed is not None and str(printed).strip() else f"RPN 写的是 {rpn}" if rpn is not None else "RPN 空着",
                    cell_site(read, sheet, item.row, extra[equation]),
                    *(_record_site(read, item, role) for role in selection.roles),
                )
        elif equation == "AP" and printed != UNREADABLE:
            shown = "" if printed is None else " ".join(str(printed).split())
            read.cite(sheet, item.row, extra[equation])
            fail(
                "7",
                "risk-priority",
                f"AP 等于按本行 S/O/D＝{s}/{o}/{d} 查行动优先级表的等级 {ap}",
                f"AP 写的是“{shown}”" if priority else "AP 空着",
                cell_site(read, sheet, item.row, extra[equation]),
                *(_record_site(read, item, role) for role in selection.roles),
            )

        if not high_severity and not high_written and selection.requires_action(rpn=risk_value if grade == "RPN" else None, ap=ap):
            why = f"S×O×D={s}×{o}×{d}={risk_value}>{selection.high_rpn_above}" if grade == "RPN" else f"按S/O/D={s}/{o}/{d}查表AP=H"
            for action_item in actions:
                check_action(action_item, extra, why, *(_record_site(read, item, role) for role in selection.roles))
    for title, columns in columns_by_sheet.items():
        if not {"AP", "RPN"}.intersection(columns):
            gaps.append(f"工作表“{title}”未定位用于核对风险值的RPN或AP列")
    if constraints:
        native_description = categories((item, conditions) for item, conditions, _ in constraints if not item.scan_layout)
        # A line that turns on a category the clause leaves to its plain words asks once per wording read that way.
        unsettled: dict[tuple[str, str, str, str | None], list[EvidenceSource]] = {}
        # One hard line, one finding: every wording and row that crosses it.
        crossed: dict[tuple[str, str, str], list[tuple[str, str, tuple[EvidenceSource, ...]]]] = {}
        for item, conditions, ratings in constraints:
            lookup = scan_description if item.scan_layout else native_description
            for field in dict.fromkeys((*sorted(item.unresolved), *(c.field for c in conditions))):
                description = lookup(item, field)
                applicable = [condition for condition in conditions if condition.field == field]
                loose = isinstance(description, Unsettled)
                if isinstance(description, Unread) or (loose and description.source.locator in obscured):
                    reason = limitation(description.source, description.reason)
                    pending.append(table_gap(f"{item.where()}/{field}", field, f"{item.where()}的{field}{reason}。", (description.source,), failure=getattr(description, "failure", None)))
                    continue
                # S≥9 with O=1 needs a physical poka-yoke or an automatic lock established, so any other wording asks.
                asked = [c for c in applicable if loose and (description.open in c.forbidden or "other" in c.forbidden)]
                if asked:
                    category = description.open if description.open in asked[0].forbidden else None
                    unsettled.setdefault((asked[0].clause, field, description.wording, category), []).append(description.source)
                    continue
                # A wording that establishes none of the categories crosses no line.
                category = None if loose else description.raw
                quote = description.source.excerpt.strip()
                names = dict.fromkeys(name for c in applicable for name in c.operands)
                point_id = f"{item.where()}/{field}"
                if not names or not all(name in ratings for name in names):
                    pending.append(table_gap(point_id, field, f"{item.where()}的{field}未能定位对应原件评分。", (description.source,)))
                elif all(category not in c.forbidden for c in applicable):
                    confirmed.append(Met(point_id=point_id, witnesses=(description.source, *(ratings[name] for name in names))))
                    continue
                for conflict in applicable:
                    if category in conflict.forbidden and all(name in ratings for name in conflict.operands):
                        line = (conflict.clause, f"description-{field}-{'-'.join(sorted(conflict.forbidden))}", conflict.target)
                        crossed.setdefault(line, []).append((quote, conflict.explanation, (description.source, *(ratings[name] for name in conflict.operands))))
        for (kind, code, target), crossings in crossed.items():
            role = code.split("-")[1]
            wordings = dict.fromkeys(wording for wording, _, _ in crossings)
            written = "".join(f"“{wording}”" for wording in wordings if wording)
            stated = "；".join(part for part in (f"{role}写的是{written}" if written else "", f"{role}空着" if "" in wordings else "") if part)
            # "人工抽检，D=2≤3" and "人工抽检，D=3≤3" are one reason with two scores.
            reasons = dict.fromkeys(why.partition("，")[::2] for _, why, _ in crossings)
            explained = f"{next(iter(reasons))[0]}，{'、'.join(score for _, score in reasons)}" if len({reason for reason, _ in reasons}) == 1 else "；".join("，".join(pair) for pair in reasons)
            crossing = f"{stated}，{explained}" + (f"，共{len(crossings)}行" if len(crossings) > 1 else "")
            # The line itself identifies the finding, however many rows cross it.
            points.append(_failed_at(read, code, quotes[kind], target, crossing, *(site for _, _, sites in crossings for site in sites)).model_copy(update={"point_id": code}))
        for (kind, role, wording, asked_category), places in unsettled.items():
            point_id, question = wording_question(role, wording, asked_category)
            gap = RuleGap(point_id=point_id, merge_scope="batch", rule_quote=quotes[kind], question=question, sources=tuple(dict.fromkeys(places)))
            pending.append(Undetermined(gap=gap))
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
    if uncaused:
        gaps.append(f"工作表“{'”“'.join(uncaused)}”未定位失效起因列，第6项未核对。")
    reminders = []
    if middle_occurrence:
        reminders.append(f"提醒：无预防控制时 O 应为高值，请复核{'、'.join(middle_occurrence)}。")
    if low_detection:
        reminders.append(f"提醒：{'、'.join(low_detection)}的D低于{selection.detection_review_below}，请复核探测度评分。")
    if points or any(item.scan_layout for item in items):
        if fully_scored < len(items):
            gaps.append("S/O/D 未齐或无效的行未核对需三项评分的风险值及评分一致性。")
        if untaken:
            gaps.append(f"工作表“{'”“'.join(untaken)}”未定位采取的措施列，措施后评分未核对。")
    summary = (
        f"已核对{fully_scored}个S/O/D齐全的失效项：均为1～10的整数，失效起因行的初始S/O/D无空白或占位；未触发严重度与后果、O与预防控制、D与探测控制的倒挂线"
        f"（描述与评分无矛盾）；相同失效模式及控制条件下的评分一致；{basis}；{closure}。"
    )
    proof = _proof(read, defects=points, gaps=gaps, pending=pending, summary=summary, notes=reminders)
    witnesses = tuple(outcome for item in score_proofs for outcome in item.outcomes if isinstance(outcome, Met))
    proof = with_confirmed(proof, (*witnesses, *confirmed))
    return proof.model_copy(update={"target_checks": tuple(check for item in score_proofs for check in item.target_checks)})


def cover_by_identity_and_keys(read: Rows, selection: FeatureLists) -> ClauseProof:
    """A missing classification and a missing batch list are independent obligations."""
    items: list[Item] = []
    outcomes: list[PointOutcome] = []
    try:
        items = read.items(read.scope, by_step=True)
        outcomes.extend(_classification_points(read, items))
    except ReadAbort as stop:
        if stop.decision != Decision.UNABLE:
            raise
        outcomes.append(table_gap("classification-unread", "特殊特性标识", stop.message))
    try:
        comparison = _list_comparison(read, selection, items)
    except ReadAbort as stop:
        if stop.decision != Decision.UNABLE:
            raise
        outcomes.append(table_gap("feature-list-unread", "同批特殊特性清单", stop.message))
        return table_proof(read, outcomes)
    except OSError:
        if not any(isinstance(point, Violated) for point in outcomes):
            raise
        outcomes.append(table_gap("feature-source-unread", "同批特殊特性清单", "同批原件读取失败，清单尚未核完。"))
        return table_proof(read, outcomes)
    if not outcomes:
        return comparison
    return ClauseProof.from_points((*outcomes, *comparison.outcomes), read.searched_sources(), notes=comparison.notes)


@dataclass
class FeatureChecks:
    """Retain the operands of each confirmed pair alongside missing or unresolved features."""

    defects: list[ScopeDefect] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    results: list[Met | Undetermined] = field(default_factory=list)
    changes: dict[tuple[tuple[EvidenceSource, ...], frozenset[str]], tuple[int, list[str]]] = field(default_factory=dict)
    multiple_sheets: bool = False

    def confirm(self, where: str, witnesses: tuple[EvidenceSource, ...], summary: str) -> None:
        self.results.append(Met(point_id=occurrence(f"feature:{where}", witnesses), witnesses=witnesses, summary=summary))

    def gap(self, where: str, reason: str, evidence: Iterable[EvidenceSource | None] = ()) -> None:
        self.results.append(table_gap(f"feature:{where}", where, reason, evidence))

    def proof(self, read: Rows) -> ClauseProof:
        failures = [Violated(defect=point) for point in self.defects]
        if not failures and not self.results:
            return table_unread(read, "feature-scope", "特性范围", "未能核实任何适用特性。")
        return ClauseProof.from_points((*failures, *self.results), read.searched_sources(), notes=self.notes)


def _untyped_sites(items: Iterable[AuditInput]) -> tuple[EvidenceSource, ...]:
    return tuple(EvidenceSource(file_version_id=version_of(item), kind="structure", locator=FileSpan()) for item in items)


def _list_comparison(read: Rows, selection: FeatureLists, items: list[Item]) -> ClauseProof:
    ctx = read.scope
    other = read.untyped()
    read.require_readable(selection.documents)
    lists = read.batch_files(*selection.documents)
    if not lists and not other:
        read.need("特殊特性清单")
        return _supply_failure(read, "同批未提交独立特殊特性清单（第2项）。", _LIST_PART)
    if not lists:
        return table_unread(read, "feature-list-untyped", "同批特殊特性清单", f"同批{len(other)}份原件类型未确定，不能判定特殊特性清单是否缺件。", _untyped_sites(other))
    if not items:
        raise incomplete("PFMEA 失效项未读全，不能核对同批清单的逐项对应关系。")
    header = read.part_header(ctx)
    part = header.number
    if not part:
        return table_unread(read, "feature-list-part", "PFMEA 零件号", "PFMEA 表头未能确定唯一零件号，无法确认本物料的清单范围。", header.sources)
    data, unresolved, legends = read.scoped_rows(ctx, part, read.project(read.sheets(ctx)))
    if not data:
        if other or unresolved:
            if other:
                unresolved.append(f"另有{len(other)}份类型未确定的原件")
            return table_unread(read, "feature-list-scope", "同批特殊特性清单", "；".join(unresolved) + "，须人工核实第2项。", _untyped_sites(other))
        read.need("特殊特性清单", part=part)
        return _supply_failure(read, f"同批独立特殊特性清单的已读特性行中未读到同项目、本物料号{part}的行（第2项）。", _LIST_PART)
    # No unknown symbol is passed or assigned a grade just because two spellings look the same.
    # For symbols with a legend the meaning still requires separate reading. Known signed codes,
    # including 3 and 5, continue to compare as distinct values.
    rows, visual_input = [], []
    checks = FeatureChecks()
    if other:
        checks.gap("清单范围", f"同批另有{len(other)}份原件未确定文件类型，需确认是否还有特殊特性清单。", _untyped_sites(other))
    for entry in data:
        name, spec, mark = entry.name, entry.spec, entry.mark
        cell = name.cell
        operation = entry.operation if entry.role == "process" else ""
        local = legends.get(id(cell[0].ws), {})
        if not spec and not mark and (entry.role == "process" or not isinstance(mark, Place)):
            reason = f"{entry.where}特性没有可定位的规格/符号"
            evidence = (_place_site(read, name), _place_site(read, spec), _place_site(read, mark), _place_site(read, operation), entry.owner)
            checks.gap(entry.where, reason, evidence)
            continue
        if resolved_class(mark, local) is None:
            other_codes = unknown_marks(mark) or [mark]
            reason = f"{entry.where}的符号“{'、'.join(other_codes)}”须核对清单图例，不能推断等级"
            checks.gap(entry.where, reason, (_place_site(read, mark), entry.owner))
            continue
        if operation and spec and not re.search(r"\d", spec):
            comparison, operands = compare_row_keys(read, items, entry, local)
            where = f"{entry.where}“{operation}／{name}／{spec}／{mark}”"
            if comparison is True:
                checks.confirm(entry.where, operands, f"{where}在 PFMEA 中有同工序、同名、同文字规格及同类别的分析。")
            elif comparison is False:
                checks.defects.append(
                    _failed_at(
                        read,
                        f"text-characteristic:{entry.where}",
                        _LIST_KEYS,
                        "PFMEA 分析同工序、同名、同文字规格且同类别的过程特性",
                        f"{where}在PFMEA已读出工序且写有失效模式的行中，未找到同工序、同名、同文字规格且同类别的过程特性",
                        *operands,
                    )
                )
            else:
                checks.gap(entry.where, f"{where}缺少足以唯一核对的过程特性依据", operands)
        elif not name and not spec:
            visual_input.append(entry)
        else:
            rows.append(entry)
    drawings: list[DrawnFeature] = []
    if visual_input:
        not_placed, drawings = read.with_drawn_rows(visual_input)
        rows.extend(not_placed)
    compare_columns(read, rows, items, checks, legends=legends, named=len(lists) > 1)
    if drawings:
        image_facts = read.item_dimensions(items) if any(row.name and row.dimension for row in drawings) else {}
        compare_pictured_values(read, drawings, items, image_facts, checks)
    for reason in unresolved:
        checks.gap("清单范围", reason)
    return checks.proof(read)


def cover_by_keys(read: Rows, selection: PlanFeatures) -> ClauseProof:
    ctx = read.scope
    read.require_readable((selection.document,))
    plans = read.batch_files(selection.document)
    if not plans:
        if unknown := read.untyped():
            return table_unread(
                read, "plan-untyped", "采购件质量计划", f"同批次没有已识别的采购件质量计划，另有{len(unknown)}份原件类型未识别，尚不能确认是否缺少PGQP1，需人工复核。", _untyped_sites(unknown)
            )
        part = None
        if ctx.workbook is not None:
            try:
                part = read.part_header(ctx).number
            except ReadAbort as stop:
                if not stop.unread:
                    raise
        read.need("采购件质量计划（PGQP1）", part=part)
        return _supply_failure(read, "同批次没有提交采购件质量计划（PGQP1），整份未交。", _PLAN_PART)
    header = read.part_header(ctx)
    part = header.number
    checks = FeatureChecks()
    others, rows, has_table, same_part, unresolved_parts = [], [], False, False, []
    wrong_part_sites: list[tuple[str, EvidenceSource]] = []
    for plan in plans:
        with read.reading(plan, pgqp1.PDF_SPECS, ("PGQP1",)):
            if gap := read.facts.coverage_gap(plan):
                unresolved_parts.append(f"{original_name(plan)}（{gap}）")
            for sheet in Table(ctx).find_sheets("PGQP1"):
                has_table = True
                if part is None:
                    continue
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
                for row in pgqp1.characteristic_rows(section, optional=("公差规格",), row_anchors=("特性项目", "特殊特性")):
                    where = f"《{original_name(plan)}》PGQP1第{row.row_index}行"
                    symbol = read.field(row, "特殊特性")
                    if symbol.state == "blank" and read.drawn(sheet, row.row_index, row.columns["特殊特性"].header_col) is False:
                        continue
                    item = read.field(row, "特性项目")
                    spec = read.field(row, "公差规格")
                    evidence = (item.source, symbol.source, spec.source)
                    if symbol.state != "known" or item.state != "known" or not meaningful(item.value):
                        checks.gap(where, f"{where}未能同时确定重要特性名称与标记。", evidence)
                        continue
                    written = str(symbol.value).strip()
                    # In a layout without a separate tolerance column, SC may hold the specification itself.
                    tokens = mark_tokens(written)
                    combined = spec.state == "missing" and not (tokens and all(token in _KNOWN for token in tokens))
                    if combined:
                        spec = symbol
                    if spec.state != "known" or not item.source or not spec.source or not symbol.source:
                        checks.gap(where, f"{where}未能定位独立的名称和公差或规格。", evidence)
                        continue
                    name = Place.at(str(item.value).strip(), item.source)
                    value = Place.at(str(spec.value).strip(), spec.source)
                    mark = None if combined else Place.at(written, symbol.source)
                    rows.append(Characteristic(plan.audit_id, sheet.title, row.row_index, name, value, mark, "plan"))
    if not has_table and unresolved_parts:
        raise incomplete("；".join(unresolved_parts) + "；尚不能确认是否含 PGQP1 表。")
    if not has_table:
        defect = _failed_at(read, "pgqp1-table", _PLAN_PART, "提交的采购件质量计划含 PGQP1 表", "同批次采购件质量计划中未定位到PGQP1表。")
        return _proof(read, defects=(defect,))
    if part is None:
        return table_unread(read, "plan-part", "PFMEA 零件号", "PFMEA 表头未能确定唯一零件号，尚不能配对同零件号的采购件质量计划。", header.sources)
    for filename in unresolved_parts:
        checks.gap("PGQP1 零件号", f"PGQP1“{filename}”未能确定零件号及覆盖范围。")
    if not rows:
        if others and not same_part and not unresolved_parts:
            read.wrong_documents("采购件质量计划（PGQP1）", part, header.sources, wrong_part_sites)
            return _supply_failure(read, f"同批次PGQP1的零件号为{'、'.join(sorted(set(others)))}，与PFMEA零件号{part}不同。", _PLAN_PART)
        return checks.proof(read)
    items = read.items(ctx)
    compare_columns(read, rows, items, checks)
    return checks.proof(read)


def operation_role(description: str) -> Literal["transfer", "hold", "main"] | None:
    """Only a standalone move or an intermediate hold establishes an exemption."""
    move = r"搬运|运输|转运|移动|transport|movement|transfer"
    hold = r"暂存|临时(?:存放|存储|放置)|temporary\s*storage"
    if not re.search(rf"{move}|{hold}", description, re.I):
        return "main"
    # A second operation changes the scope even when it uses a logistics lane.
    if re.search(r"(?:同步|同时|并(?:进行|执行|完成))[^，,；;。]+|(?:and|while)\s+\w+ing\b", description, re.I):
        return "main"
    if re.search(hold, description, re.I) and re.search(r"成品|finished", description, re.I):
        return "main"
    if re.fullmatch(
        rf"(?:(?:仅(?:负责)?|单纯|只负责|辅助)?(?:物料|工件|零件|产品|原料)?(?:{move})(?:工序)?(?:[，,（(]?不改变产品状态[）)]?)?|(?:material |part )?(?:transport|movement|transfer)(?: only)?)",
        description,
        re.I,
    ):
        return "transfer"
    if re.fullmatch(rf"(?:工序之?间)?(?:物料|工件|零件|产品|原料)?(?:{hold})(?:工序)?(?:[，,（(]?不改变产品状态[）)]?)?", description, re.I):
        return "hold"
    return None


def cover_by_number_and_name(read: Rows, selection: OperationSources) -> ClauseProof:
    from pathlib import Path

    from documents.original import Original
    from fitz import FileDataError

    from audit.tools.read import flowchart_sections

    ctx = read.scope
    pfds, unavailable = registered_counterparts(read.batch, read.target.audit_id, PpapDocumentType.PROCESS_FLOW_CHART, *selection.aliases)
    pending_flow = unavailable or bool(read.untyped())
    attachments: list[Undetermined] = []
    sections: dict[str, set[str | int]] | None = None
    if not pfds:
        # A flow chart may be part of the submitted process documentation. A process table alone is not that chart.
        plans, unreadable = registered_counterparts(read.batch, read.target.audit_id, PpapDocumentType.CONTROL_PLAN)
        pending_flow = pending_flow or unreadable
        titles = (*PpapDocumentType.PROCESS_FLOW_CHART.iter_aliases(), *selection.aliases, "工艺流程图", "Process flow diagram")
        sections = {}
        for carrier in (read.target, *plans):
            own = carrier is read.target
            original = read.doc if own else Original(version_of(carrier), Path(carrier.file_url))
            try:
                locations = tuple(flowchart_sections(original, titles, workbook=ctx.workbook if own else None))
            except (FileDataError, OSError):
                attachments.append(table_gap(f"flow-attachment:{len(attachments) + 1}", "附页过程流程图", f"未能读取《{original_name(carrier)}》中的流程图范围。", failure=ReadFailure.FAILED))
                continue
            for location in locations:
                if isinstance(location, Unread):
                    attachments.append(table_gap(f"flow-attachment:{len(attachments) + 1}", "附页过程流程图", location.reason, (location.source,), failure=location.failure))
                else:
                    read.facts.reads.include((location.source,))
                    sections.setdefault(carrier.audit_id, set()).add(location.raw)
            if carrier.audit_id in sections:
                pfds.append(carrier)
    if not pfds:
        if pending_flow:
            attachments.append(table_gap("flow-unavailable", "过程流程图", "同批次有类型或内容尚未核实的冻结原件，尚不能确认是否提交了过程流程图，需人工复核。"))
        if attachments:
            return _proof(read, pending=attachments)
        return ClauseProof(outcomes=(NotApplicable(basis="同批次未提交过程流程图（PFD），缺件只在包级计一次。"),), scope=ReadScope(total=1, checked=1))
    if sections is None:
        header = read.part_header(ctx)
        if header.number:
            pfds, mismatched_pfds, part_gaps = read.filter_own_pfds(ctx, pfds, header.number)
            if not pfds:
                if pending_flow:
                    part_gaps.append("尚有冻结原件未定类或不能读取，尚不能排除其中有本零件的过程流程图。")
                if part_gaps or attachments:
                    return _proof(read, gaps=part_gaps, pending=attachments)
                own_site = next((s for s in header.sources if part_number_in_excerpt(header.number, s.excerpt)), header.sources[0] if header.sources else None)
                own_written = _written_part(header.number, own_site)
                mismatch_outcomes: list[PointOutcome] = []
                others = []
                for pfd_item, foreign, peer_sources in mismatched_pfds:
                    others.append(f"《{original_name(pfd_item)}》零件号“{foreign}”")
                    peer_site = next((s for s in peer_sources if part_number_in_excerpt(foreign, s.excerpt)), peer_sources[0] if peer_sources else None)
                    peer_version = version_of(pfd_item)
                    if (
                        own_site is not None
                        and peer_site is not None
                        and has_batch_part_consensus(read.batch, own_version=read.doc.file_version_id, own_part=header.number, peer_version=peer_version, peer_part=foreign, case_sensitive=True)
                    ):
                        candidate = SupplyDefect(
                            point_id=f"wrong-document:过程流程图:{header.number}:{peer_site.file_version_id}:{peer_site.locator.model_dump_json()}",
                            merge_scope="batch",
                            mode="wrong_part",
                            document="过程流程图",
                            part_number=header.number,
                            found_part_number=foreign,
                            checked_versions=(read.doc.file_version_id, peer_site.file_version_id),
                            sources=(own_site, peer_site),
                        )
                        if candidate.binds_part_pair(read.doc.file_version_id, {}):
                            mismatch_outcomes.append(Violated(defect=candidate))
                            continue
                    peer_written = _written_part(foreign, peer_site)
                    mismatch_outcomes.append(
                        observed_conflict(
                            occurrence(f"flow-part-mismatch:{peer_version}", sites(own_site, peer_site)),
                            "零件号",
                            _FLOW_PART_MISMATCH,
                            "PFMEA 与同批过程流程图的零件号（物料编号）一致",
                            f"PFMEA 零件号为“{own_written}”，过程流程图《{original_name(pfd_item)}》零件号为“{peer_written}”，属比对源错配",
                            ("PFMEA", own_written, own_site),
                            ("过程流程图", peer_written, peer_site),
                            (*header.sources, *peer_sources),
                        )
                    )
                note = f"比对源错配：PFMEA 零件号“{header.number}”，同批次过程流程图{'；'.join(others)}，零件号不一致且无总成与子件或版本对应依据，请核对并统一文件零件号或换交匹配版本"
                return table_proof(read, mismatch_outcomes, (note,))
    operations, pfd_gaps, pfd_errors = read.pfd_operations(ctx, pfds, sections=sections)
    if pending_flow:
        pfd_gaps.append("尚有冻结原件未定类或不能读取，无法核实其中是否有其它过程流程图及主工序。")
    if pfd_errors and not operations:
        raise pfd_errors[0]
    if pfd_gaps and not operations:
        return _proof(read, gaps=pfd_gaps, pending=attachments)
    pfmea_gaps: list[str] = []
    items = read.items(ctx, by_step=True)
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
    covered, moves, merged, held, renumbered, same_numbered = 0, [], [], [], [], 0
    points: list[ScopeDefect] = []
    relations: list[RelationCheckpoint] = []
    pair_gaps = attachments
    used_pair_ids: set[str] = set()
    step_of = {id(item): step for step, group in steps.items() for item in group}
    described: dict[str, list[str]] = {}
    for written, description, _name, _characteristic in operations:
        for number in step_ids(written):
            described.setdefault(number, []).append(description)

    for written, description, name, characteristic in operations:
        role = operation_role(description)
        # One PFD cell may number several operations ("7 8 9"): each number is an operation of its own.
        numbers = step_ids(written)
        if not numbers:
            pfd_gaps.append(f"{name}的工序号未读清")
            continue
        if role == "transfer":
            moves.append(f"{'/'.join(numbers)} {description}")
            continue
        if role == "hold":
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
                if pfmea_gaps or role is None:
                    reason = "尚不能确认是否仅为工序间转运或暂存" if role is None else "PFMEA 工序范围尚未核实"
                    pair_gaps.append(_operation_gap(read, step, written, description, f"{missed}，{reason}。"))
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
            handed_off = _select_candidate_operation_pair(read, step, description, characteristic, analyzed, used_pair_ids)
            if handed_off is not None:
                pid, left_src, right_src, reason = handed_off
                relations.append(OPERATION_PAIR_CRITERION.checkpoint(pid, "工序名称", left=Read(left_src.excerpt.strip(), left_src), right=Read(right_src.excerpt.strip(), right_src)))
                pair_gaps.append(table_gap(pid, f"工序{step}主工序覆盖", reason, (left_src, right_src)))
            else:
                # A name the clause does not list as the same process is another process.
                # With the whole PFMEA read and no analysis under that name anywhere, the operation is not covered.
                origin = _place_site(read, description)
                named = [(item, site) for item in analyzed if substantive(item.values.get("失效模式", "")) and _norm(item.values.get("功能", "")) and (site := _record_site(read, item, "功能"))]
                if named and origin and role == "main" and not (pfmea_gaps or pages_unread or unnumbered):
                    written_as = "、".join(f"{item.where()}“{' '.join(item.values['功能'].split())}”" for item, _ in named)
                    points.append(
                        _failed_at(
                            read,
                            f"process-coverage:{step}",
                            _PROCESS,
                            f"PFMEA 覆盖过程流程图工序{step}“{description}”，并做失效分析",
                            f"过程流程图工序{step}写的是“{description}”，同编号的{written_as}，条款没有把这两种写法认作同一道工序，PFMEA 别处也没有该工序的失效分析",
                            _place_site(read, written),
                            origin,
                            *(site for _, site in named),
                        )
                    )
                else:
                    reason = f"原文尚不能确认 PFD 工序{step}“{description}”与同编号 PFMEA 工序的核心工艺及对应失效分析。"
                    pair_gaps.append(_operation_gap(read, step, written, description, reason, analyzed))
    if pfd_errors and not points:
        raise pfd_errors[0]
    reminder = f"提醒：PFD中只负责转运的工序{'、'.join(moves)}不要求失效分析，请留意其在PFMEA中是否体现。" if moves else ""
    if held:
        reminder += f"PFD中工序之间的暂存工序{'、'.join(held)}不算主工序，不要求失效分析。"
    if renumbered:
        shown = "；".join(renumbered)
        reminder += f"提醒：两表同一工序的编号不一致，请统一编号：{shown}。" if same_numbered else f"两表工序编号不同，按工艺内容逐一对应：{shown}。"
    pending = [*pfd_gaps, *pfmea_gaps]
    if pfd_errors:
        pending.append("部分同批过程流程图读取失败，未核实其中的工序。")
    if unnumbered:
        pending.append("未编号的 PFMEA 行未按工序号核对。")
    synonyms = f"其中按核心工艺语义归并：{'；'.join(merged)}。" if merged else ""
    progress = f"已确认{covered}道主工序。{synonyms}" if covered and (pending or pair_gaps or points) else ""
    return _proof(
        read,
        defects=points,
        gaps=pending,
        pending=pair_gaps,
        relation_checks=tuple(relations),
        notes=(reminder, progress),
        summary=f"PFD全部{covered}道主工序均在PFMEA中有核心工艺相同的失效分析。{synonyms}",
    )


def _operation_gap(read: Rows, step: str, written: str, description: str, reason: str, candidates: Sequence[Item | PdfStepItem] = ()) -> Undetermined:
    origin = tuple(s for s in (_place_site(read, written), _place_site(read, description)) if s)
    evidence = (*origin, *(_record_site(read, item, "功能") for item in candidates))
    return table_gap(occurrence(f"operation:{step}", origin), f"工序{step}主工序覆盖", reason, evidence)


def _scalar_pair_source(source: EvidenceSource | None) -> bool:
    if source is None or source.kind != "structure" or not source.excerpt.strip():
        return False
    loc = source.locator
    return isinstance(loc, (ExcelCell, PdfCell, WordCell)) or (isinstance(loc, PdfPage) and loc.region is not None and None not in loc.region)


def _sequential_step_containment(shorter: str, longer: str) -> bool:
    escaped = re.escape(shorter)
    return bool(re.search(escaped + r"(?:工序)?(?:前|后|之前|之后|完成后)", longer))


def _select_candidate_operation_pair(
    read: Rows,
    step: str,
    description: Any,
    characteristic: str,
    analyzed: Sequence[Item | PdfStepItem],
    used_ids: set[str],
) -> tuple[str, EvidenceSource, EvidenceSource, str] | None:
    """Emit a verifiable cross-table candidate checkpoint when a same-numbered PFMEA row has a substantive failure mode and near/bilingual alignment."""
    left_src = _place_site(read, description)
    if not _scalar_pair_source(left_src):
        return None
    assert left_src is not None
    left_key = normalized_text_key(left_src.excerpt)
    if len(left_key) < 2:
        return None
    best: tuple[Item | PdfStepItem, EvidenceSource] | None = None
    for cand in analyzed:
        mode = cand.values.get("失效模式", "")
        func = cand.values.get("功能", "")
        if not substantive(mode) or different_operation(str(description), func):
            continue
        right_candidates: list[EvidenceSource | None] = [_record_site(read, cand, "功能")]
        if isinstance(cand, Item):
            op_name, op_col = read.recorded_operation(cand)
            if op_col is not None and op_name:
                op_src = cell_site(read, cand.sheet, cand.row, op_col)
                if op_src is not None and _norm(op_src.excerpt) == _norm(op_name):
                    right_candidates.append(op_src)
        for right_src in right_candidates:
            if (
                not _scalar_pair_source(right_src)
                or right_src is None
                or right_src.file_version_id != read.doc.file_version_id
                or (left_src.file_version_id, left_src.locator) == (right_src.file_version_id, right_src.locator)
            ):
                continue
            right_key = normalized_text_key(right_src.excerpt)
            if len(right_key) >= 2 and contains_match(left_src.excerpt, right_src.excerpt):
                shorter, longer = (left_key, right_key) if len(left_key) <= len(right_key) else (right_key, left_key)
                if _sequential_step_containment(shorter, longer):
                    continue
                read.at(cand, "工序号", "功能", "失效模式")
                best = (cand, right_src)
                break
        if best is not None:
            break
    if best is None:
        return None
    cand, right_src = best
    pid = f"operation-pair:{step}"
    if pid in used_ids:
        seq = 2
        while f"{pid}:{seq}" in used_ids:
            seq += 1
        pid = f"{pid}:{seq}"
    used_ids.add(pid)
    cand_func = cand.values.get("功能", "")
    cand_mode = cand.values.get("失效模式", "")
    reason = f"原文尚不能确认同一核心工艺及对应失效分析：工序{step}（PFD“{description}”/产品特性“{characteristic}”，{cand.where()}“{cand_func}”/失效模式“{cand_mode}”）"
    return pid, left_src, right_src, reason


def same_named_operation(description: str, item: Item | PdfStepItem) -> str | None:
    """The same process under another number: the same name (or a confirmed alias) and a substantive failure mode."""
    function, mode = item.values.get("功能", ""), item.values.get("失效模式", "")
    if not substantive(mode) or different_operation(description, function):
        return None
    if operation_labels(description) & operation_labels(function) or confirmed_same_operation(description, function):
        return f"“{' '.join(function.split())}”，失效模式“{mode}”"
    return None


def match_same_operation(read: Rows, description: str, characteristic: str, item: Item | PdfStepItem) -> str | None:
    """The same-number row must show both a matching operation and a substantive failure mode."""
    if not substantive(mode := item.values.get("失效模式", "")):
        return None
    if different_operation(description, item.values.get("功能", "")):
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
    cause, prevention = fields.get("失效起因", ""), fields.get("预防控制", "")
    for operation in source:
        if not re.fullmatch(r"[一-鿿]{2,}", operation):
            continue
        # A differently titled step may explicitly analyse that process in both the cause and its control.
        if all(re.match(operation + r"(?!(?:工序)?(?:前|后|之前|之后|完成后))", _norm(text)) for text in (cause, prevention)):
            return f"失效起因“{cause}”与预防控制“{prevention}”均写明该工艺，失效模式“{mode}”"
        # Some rows place the inspection in the mode cell and the actual failure in the cause cell.
        if not function and _norm(mode) in {operation + ending for ending in ("检测", "检验", "性检测", "性检验")} and re.match(r"泄漏|漏气|超差|超限|不足|不合格", _norm(cause)):
            return f"失效模式栏“{mode}”，同一行失效起因“{cause}”"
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


def _feature_keys(read: Rows, row: Characteristic, paired: list[Item], operations: Sequence[str] = (), *, qualitative: bool = False) -> tuple[EvidenceSource, ...]:
    """Keep the original fields that identified each pair, independently of the class comparison."""
    refs = [_place_site(read, row.name), _place_site(read, row.spec)]
    if qualitative:
        refs.append(_place_site(read, row.mark))
    if row.owner:
        refs.append(row.owner)
    if operations or qualitative:
        refs.extend(_place_site(read, op) for op in (row.operation, *operations))
    name, spec = characteristic_name(row.name), tolerance(row.spec)
    fields = ("功能", "要求", "失效模式")
    names = (*fields, "失效起因") if row.role == "process" else fields
    for item in paired:
        name_field = next(field for field in names if characteristic_name(item.values.get(field)) == name)
        spec_field = next(field for field in (names if qualitative else fields) if tolerance(item.values.get(field)) == spec)
        refs.extend((_record_site(read, item, name_field), _record_site(read, item, spec_field)))
        if qualitative:
            refs.extend((_record_site(read, item, "失效模式"), _record_site(read, item, "类别")))
    return sites(*refs)


def compare_columns(
    read: Rows,
    rows: list[Characteristic],
    items: list[Item],
    checks: FeatureChecks,
    *,
    legends=None,
    named: bool = False,
) -> None:
    """Compare marked characteristics by both keys, naming the source file when there are several lists."""
    table = read.pfmea_characteristics(items)
    checks.multiple_sheets = len({item.sheet.title for item in items}) > 1
    descriptors: dict[str, tuple[int | None, int | None]] = {}
    # The counterpart's rows by name and specification: two rows alike but marked differently leave open which PFMEA
    # row is whose counterpart.
    keyed: dict[tuple[str, str], list[Characteristic]] = {}
    for row in rows:
        if row.mark is not None and not history_row(row.name, row.mark):
            keyed.setdefault((characteristic_name(row.name), tolerance(row.spec)), []).append(row)
    for row in rows:
        where, name, value, mark, cells = row.where, row.name, row.spec, row.mark, row.name.cell
        strict_keys = row.role != "plan"
        rule_quote = _LIST_KEYS if strict_keys else _PLAN_KEYS
        if history_row(name, mark):
            checks.gap(where, f"{where}疑似修改记录，尚不能确认是否属于特性。", (_place_site(read, name), _place_site(read, mark)))
            continue
        key_name, key_tolerance = characteristic_name(name), tolerance(value)
        if not key_name and not key_tolerance:
            checks.gap(where, f"{where}特性{f'（{mark}）' if mark else ''}的名称与规格未能从原件文字读取")
            continue
        if not key_name or not key_tolerance or key_name == key_tolerance:
            observation = f"{where}“{name} {value}”未取得独立的特性名与公差/文字规格，无法按两键配对"
            if strict_keys:
                checks.defects.append(
                    _failed_at(
                        read,
                        f"characteristic-keys:{where}:{name}:{value}",
                        rule_quote,
                        "按独立特性名和公差或规格配对",
                        observation,
                        _place_site(read, name),
                        _place_site(read, value),
                        _place_site(read, mark),
                        row.owner,
                    )
                )
            else:
                checks.gap(where, observation)
            continue
        eligible = ("失效模式", "失效起因") if row.role == "process" else ("失效模式",)
        paired = [
            item for item, names, tolerances in table if key_tolerance in tolerances and (key_name in names or any(key_name == characteristic_name(item.values.get(field)) for field in eligible))
        ]
        if not paired:
            left, right = _place_site(read, name), _place_site(read, value)
            readings = name_readings(name)
            partial: list[EvidenceSource | None] = []
            for item, _, tolerances in table:
                if key_tolerance not in tolerances:
                    continue
                fields = [role for role in ("功能", "要求", *eligible) if readings & name_readings(item.values.get(role))]
                if fields:
                    fields.extend(role for role in ("功能", "要求", "失效模式") if tolerance(item.values.get(role)) == key_tolerance)
                    partial.extend(_record_site(read, item, role) for role in fields)
            if partial:
                checks.gap(where, f"{where}与 PFMEA 的规格相同，但仅有部分双语名称一致，需核实对应关系。", (left, right, row.owner, *partial))
                continue
            observation = f"PFMEA 的功能、要求、{'、'.join(eligible)}中没有特性“{name} {value}”"
            requirement = (
                f"{row.named_line if named else '特殊特性清单'}的特性“{name} {value}”：属产品特性的，在功能/要求/产品特性中写出并分析，或在失效模式中写出相关失效模式；"
                f"属过程特性的，在功能/要求/过程特性中写出并分析，或在失效模式/失效原因中写出相关失效模式；特性名称、公差/规格与符号三项与清单一致"
                if strict_keys
                else f"在功能/要求/过程特性中写出 PGQP1 的特性“{name} {value}”，或写出与它相关的失效模式；"
                + ("名称与公差/规格两项都写出并与 PGQP1 相同" if mark is None else "名称、公差/规格与特殊特性符号三项都写出并与 PGQP1 相同")
            )
            scope = _ranges(read, items, "功能", "要求", *eligible)
            if not left or not right or not sites(*scope):
                checks.gap(where, f"{where}的比对项或 PFMEA 查找范围未能同时定位。", (left, right, row.owner, *scope))
                continue
            checks.defects.append(_failed_at(read, f"characteristic-coverage:{where}", rule_quote, requirement, observation, left, right, row.owner, *scope))
            continue
        if strict_keys and not re.search(r"\d", key_tolerance):
            checks.gap(where, f"{where}“{name} {value}”为定性特性，原件工序与对端尚未核实，不能只凭相同文本认定配对")
            continue
        # One counterpart row paired with several PFMEA rows: map them one to one by the operation first.
        operation = row.operation
        operations = []
        if operation and len(paired) > 1:
            same_step = []
            for item in paired:
                actual = analysed_operation(read, item, descriptors)
                if same_operation(operation, actual):
                    same_step.append(item)
                    operations.append(actual)
            if not same_step:
                checks.gap(where, f"{where}同名同规格对应多行，工序“{operation}”尚未与其中一行配对")
                continue
            paired = same_step
        keys = _feature_keys(read, row, paired, operations)
        if not keys:
            checks.gap(where, f"{where}特性配对字段未能在两份原件中定位")
            continue
        if mark is None:
            checks.confirm(where, keys, f"{where}的名称与规格一致。PGQP1 未写特殊特性符号，未比符号。")
            continue
        # Every row alike by name and specification, of this counterpart document or another (a PFMEA row is measured
        # against each), this one included.
        kin = keyed.get((key_name, key_tolerance), ())
        local = (legends or {}).get(id(cells[0].ws), {}) if cells else {}
        compare_values(read, row, f"{name} {value}", mark, paired, checks, rule_quote, local, kin=kin, named=named, keys=keys)


def compare_pictured_values(read: Rows, rows: list[DrawnFeature], items, pictured, checks: FeatureChecks) -> None:
    """Pair on two independent keys of the same feature; a dimension or a frame cannot also be its name."""
    for index, row in enumerate(rows, start=1):
        where, name, dimension, mark = row.where, row.name, row.dimension, row.mark
        code = f"{where}:{index}"
        if not dimension or name is None:
            checks.gap(where, f"{where}的尺寸或独立特性名称未能完整读取", row.sources)
            continue
        name_key, spec = characteristic_name(name), _flat(dimension)
        if not name_key or _flat(name) == spec or not re.search(r"[一-鿿]|[a-z]{2,}", name_key) or name_key in _KNOWN:
            checks.defects.append(
                _failed_at(read, f"pictured-keys:{code}", _LIST_KEYS, "按独立特性名和公差配对", f"{where}“{dimension}”未读到独立特性名，不能以尺寸或框号代替第二键，配对不上", *row.sources)
            )
            continue
        paired, unread = [], False
        matching: list[EvidenceSource] = []
        for item in items:
            fields = ("要求", "功能", "失效模式")
            named = next((k for k in fields if characteristic_name(item.values.get(k)) == name_key), None)
            specified = next((k for k in fields if _flat(item.values.get(k)) == spec), None)
            drawings = pictured.get(id(item), [])
            if drawings is None:
                unread = True
                drawings = []
            matches = [site for d, n, site in drawings if _flat(d) == spec and (named or name_key == characteristic_name(n))]
            if named and specified:
                keys = sites(_record_site(read, item, named), _record_site(read, item, specified))
            elif matches:
                keys = sites(*matches, _record_site(read, item, named)) if named else tuple(matches)
            else:
                keys = ()
            if keys:
                paired.append(item)
                matching.extend(keys)
            elif named and specified or matches:
                unread = True
            if any(not d or (_flat(d) == spec and n is None) for d, n, _ in drawings):
                unread = True
        if not paired:
            scope = _ranges(read, items, "功能", "要求", "失效模式")
            if unread or not sites(*scope):
                checks.gap(where, f"{where}“{name} {dimension}”：PFMEA相关图片未能定位或读全，尚不能核对两键", row.sources)
            else:
                checks.defects.append(
                    _failed_at(
                        read,
                        f"pictured-coverage:{code}",
                        _LIST_KEYS,
                        "PFMEA 覆盖同名且同公差的特性",
                        f"{where}“{name} {dimension}”（{mark}）按特性名及公差在PFMEA中配对不上，缺项",
                        *row.sources,
                        *(site for records in pictured.values() if records for _, _, site in records),
                        *scope,
                    )
                )
            continue
        compare_values(read, row, dimension, mark, paired, checks, _LIST_KEYS, keys=(*row.sources, *matching))


def compare_values(
    read: Rows,
    row: Characteristic | DrawnFeature,
    feature: str,
    mark: str,
    paired: list[Item],
    checks: FeatureChecks,
    rule_quote: str,
    local=None,
    *,
    kin: Sequence[Characteristic] = (),
    named: bool = False,
    keys: tuple[EvidenceSource, ...],
) -> None:
    """Compare a known set of candidate rows; do not use the expected class to choose which row is in scope. ``kin``:
    the counterpart rows alike by name and specification, this one among them; ``named``: rows called by their file."""
    where = row.where
    column = "类别"
    expected = resolved_class(mark, local or {})
    values = [item.values.get(column, "") for item in paired]
    actual = {resolved_class(value, local or {}) for value in values}
    marked = _place_site(read, mark)
    class_sites = tuple(_record_site(read, item, column) for item in paired)
    operands = sites(marked, *class_sites)
    if not keys or not operands:
        checks.gap(where, f"{where}特性“{feature}”类别栏未能在原件定位", (*keys, marked, *class_sites))
        return
    if expected is None or None in actual:
        checks.gap(where, f"{where}特性“{feature}”类别符号未定义或存在互相冲突的图例", (*keys, *operands))
        return
    if expected in actual:
        if len(actual) != 1:
            checks.gap(where, f"{where}同名同规格对应多行且类别不一致，不能用类别反选行", (*keys, *operands))
        else:
            witnesses = tuple(dict.fromkeys((*keys, *operands)))
            checks.confirm(where, witnesses, f"{where}“{feature}”的名称、规格和类别一致。")
            differing = next(((item, value) for item, value in zip(paired, values) if _norm(value) != _norm(mark)), None)
            if differing:
                listed = f"“{mark}”" if mark else "清单未写类别符号"
                written = f"“{differing[1]}”" if differing[1] else "未见类别符号"
                checks.notes.append(f"{where}{listed}与PFMEA第{differing[0].row}行{written}写法不同，按同级/分隔符等价判一致")
        return
    if len({_norm(value) for value in values}) != 1 or unknown_marks(mark) or values[0] and unknown_marks(values[0]):
        shown = "、".join(f"第{item.row}行“{value}”" if value else f"第{item.row}行未见类别符号" for item, value in zip(paired, values, strict=True))
        observation = f"{where}特性“{feature}”标识为“{mark}”，PFMEA配对行{shown}，标识不一致"
        checks.defects.append(_failed_at(read, f"classification:{where}:{feature}", rule_quote, "配对特性的类别符号一致", observation, marked, *keys, *class_sites))
        checks.gap(where, f"{where}未能定位唯一可修改的类别对应关系。")
        return
    # What each side shows: the PFMEA rows by their own words (their numbering may differ from the counterpart's), and
    # the PFMEA rows to mark as the counterpart document does (the clause measures the PFMEA against it).
    own_names = sites(*(_record_site(read, item, field) for item in paired if (field := _own_field(item))))
    operands = tuple(dict.fromkeys((*operands, *keys, *own_names)))
    labels = [f"“{item.sheet.title}”第{item.row}行" if checks.multiple_sheets else f"第{item.row}行" for item in paired]
    rows = "、".join(labels)
    shown = "、".join(f"{label}“{own}”" if (own := _own_words(item)) else label for label, item in zip(labels, paired, strict=True))
    document = row.document if isinstance(row, Characteristic) else "特殊特性清单"
    line = (row.named_line if named else document + row.line) if isinstance(row, Characteristic) else where
    written = f"写的是“{values[0]}”" if values[0] else "空着"
    # The alike rows marked differently from this one.
    alike = [other for other in kin if other is not row and _norm(other.mark) != _norm(mark)]
    change_index = len(checks.defects)
    if len(paired) == 1 and not alike:
        origin = f"《{row.title}》" if named and isinstance(row, Characteristic) else document
        tail = ("" if named else f"在{document}") + f"标“{mark}”，PFMEA{shown}的类别栏{written}"
        subject = f"{line}“{feature}”" if named else f"“{feature}”"
        # A correction is shared by its original cell and required class, independently of display text.
        change_index, subjects = checks.changes.setdefault((sites(*class_sites), expected), (change_index, []))
        subjects.append(subject)
        requirement = f"PFMEA{rows}的类别栏标“{mark}”，与{origin if len(subjects) == 1 else document}一致"
        observation = ("" if named else "特性") + "、".join(subjects) + tail
    else:
        # Several PFMEA rows alike, or counterpart rows alike but marked differently: which row is the counterpart is
        # not said; only the one that is takes the mark.
        if isinstance(row, Characteristic) and any(other.document_id != row.document_id for other in alike):
            # Alike rows in several counterpart documents marked differently: the PFMEA pairs with each, so no mark
            # of it agrees with all; the documents disagree on the class and are made one first. Every row by its file.
            listing = {other.document_id for other in kin}
            count = "两" if len(listing) == 2 else str(len(listing))
            # Every alike row is listed, in reading order: two rows of one list asking the same PFMEA rows for the same
            # class then say the same thing and are one change.
            listed = "；".join(f"{other.named_line}“{other.name} {other.spec}”标“{other.mark}”" for other in kin)
            # The class cells of every list named: each is where a list is made one.
            peer_sites = sites(*(_place_site(read, other.mark) for other in kin))
            if not peer_sites:
                checks.gap(where, "各份清单的类别栏未能全部定位，尚不能确认冲突。", operands)
                return
            operands = tuple(dict.fromkeys((*operands, *peer_sites)))
            lines = "两" if len(kin) == 2 else str(len(kin))
            observation = f"名称（不计编号）和规格相同的{lines}行，{count}份{document}标的类别不同：{listed}；PFMEA{shown}的类别栏{written}"
            requirement = (
                f"确定这一特性的类别，{count}份{document}都改成同一个类别，PFMEA{rows}的类别栏照它标"
                if len(paired) == 1
                else f"确定这几个特性各自的类别，{count}份{document}对同一特性标成一样，PFMEA{rows}的类别栏照它标"
            )
            change_index, _ = checks.changes.setdefault(((*sites(*class_sites), *peer_sites), frozenset()), (change_index, []))
        else:
            others = "；".join(f"{other.named_line if named else other.line}“{other.name} {other.spec}”标“{other.mark}”" for other in alike)
            observation = f"特性“{feature}”在{line}标“{mark}”" + (f"（同名同规格的{others}）" if others else "") + f"；PFMEA{shown}的类别栏{written}"
            requirement = f"PFMEA{rows}中与{line}对应的那一行，类别栏标“{mark}”" if len(paired) > 1 else f"PFMEA{rows}与{line}对应的，类别栏标“{mark}”；与同名同规格的另一行对应的，按那一行标"
    if change_index < len(checks.defects):
        operands = (*checks.defects[change_index].sources, *operands)
    checks.defects[change_index : change_index + 1] = [_failed_at(read, f"classification:{where}", rule_quote, requirement, observation, *operands)]


def _own_field(item: Item) -> str | None:
    """The PFMEA field a row names its characteristic in: 功能, else 要求."""
    return next((field for field in ("功能", "要求") if str(item.values.get(field) or "").strip()), None)


def _own_words(item: Item) -> str:
    key = _own_field(item)
    return " ".join(str(item.values[key]).split()) if key else ""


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
        row = item.row
    elif step is not None:
        start = next((i for i in range(item.row, 0, -1) if read.raw(sheet, i, step) not in (None, "")), None)
        if not start or "功能" not in item.columns:
            return ""
        row, col = start, item.columns["功能"]
    else:
        return ""
    actual = read.raw(sheet, row, col)
    return Place.of("" if actual is None else str(actual), sheet, row, col)


def compare_row_keys(read: Rows, items: list[Item], entry: Characteristic, local) -> tuple[bool | None, tuple[EvidenceSource, ...]]:
    """Match a qualitative process characteristic only on all four named keys."""
    wanted, spec_key = characteristic_name(entry.name), tolerance(entry.spec)
    if not wanted or not spec_key or wanted == spec_key or not entry.operation:
        return None, ()
    descriptors: dict[str, tuple[int | None, int | None]] = {}
    candidates, matches, operations = [], [], []
    for item in items:
        fields = [item.values.get(field, "") for field in ("功能", "要求", "失效模式", "失效起因")]
        if wanted not in {characteristic_name(field) for field in fields} or spec_key not in {tolerance(field) for field in fields}:
            continue
        actual = analysed_operation(read, item, descriptors)
        candidates.append(item)
        operations.append(actual)
        if substantive(item.values.get("失效模式", "")) and operation_labels(entry.operation) & operation_labels(actual):
            matches.append(item)
    keys = _feature_keys(read, entry, candidates, operations, qualitative=True)
    if not keys or any(not op.strip() or op == UNREADABLE for op in operations):
        return None, keys
    if not matches:
        scope = sites(*_ranges(read, items, "功能", "要求", "类别", "失效模式", "失效起因"))
        return (False, (*keys, *scope)) if scope else (None, keys)
    codes = {resolved_class(item.values.get("类别", ""), local) for item in matches}
    if len(codes) > 1 or None in codes:
        return None, keys
    return codes == {resolved_class(entry.mark, local)}, keys


def _classification_points(read: Rows, items: list[Item]) -> Iterator[PointOutcome]:
    # The shared item reader treats marks consisting of glyphs alone as non-text.
    for item in items:
        if "类别" in item.columns:
            raw = read.raw(item.sheet, item.row, item.columns["类别"])
            item.values["类别"] = str(raw if raw is not None else "").strip()
    first = {item.sheet.title: item for item in reversed(items)}
    for title, row in first.items():
        if "类别" in row.columns:
            continue
        if header := read.known_header_site(row):
            yield Violated(defect=_failed_at(read, "classification-column", _CLASSIFICATION, "表头设“特殊特性”列或“分类”列", f"“{title}”的表头没有“特殊特性”列或“分类”列", header))
        else:
            yield table_gap("classification-header", "分类栏", f"“{title}”有表头字段用途未确认，需核对是否为分类栏。")
    items = [item for item in items if "类别" in item.columns]
    if not items:
        return
    if not any(mark_tokens(item.values.get("类别", "")) for item in items):
        if read.unreadable() or any(read.drawn(item.sheet, item.row, item.columns["类别"]) is not False for item in items):
            yield table_gap("classification-graphics", "分类栏", "PFMEA特殊特性/分类列中的原件图形或页面未能读取，不能确认该列是否空白。")
            return
        yield Violated(
            defect=_failed_at(
                read,
                "classification-symbols",
                _CLASSIFICATION,
                "“特殊特性”列或“分类”列给关键、重要或特殊特性标上符号：CC／SC／YC／YS／★ 等，或同批特殊特性清单图例定义的符号",
                "已读失效项行的“特殊特性”列或“分类”列都没有类别符号",
                *_ranges(read, items, "类别"),
            )
        )
        return

    conventions = set()
    for item in items:
        suffix = own_class(item.values.get("功能", ""))
        code = item.values.get("类别", "")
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
        if item.values["类别"]:
            continue
        named = cell_site(read, item.sheet, item.row, name_col)
        marked = cell_site(read, item.sheet, item.row, category)
        if not named or not marked or read.drawn(item.sheet, item.row, category) is not False:
            yield table_gap("classification-unread", "特殊特性标识", f"{item.where()}的类别栏或图形未读清，不能认定漏标，需人工复核。", (named, marked))
            continue
        yield Violated(
            defect=_failed_at(
                read,
                "marked-row-classification",
                _CLASSIFICATION,
                f"在本行“特殊特性”列或“分类”列标出类别{suffix}",
                f"特性名称“{name}”带类别号{suffix}，本行类别栏空着",
                named,
                marked,
            )
        )
