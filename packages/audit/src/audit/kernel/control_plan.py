"""Evaluate control-plan obligations against recorded rows and their related originals."""

from __future__ import annotations

import re
import unicodedata
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, NamedTuple

from documents.table.address import ref

from audit.checker_lib.uaes.control_plan import (
    _APPLICATION_PROMPT,
    _AUDIT_PROMPT,
    _HISTORY,
    _MONTHS,
    _ORDER_PROMPT,
    _PFD,
    _PFMEA,
    _PGQP1,
    _PLACEHOLDERS,
    COUNTERPARTS,
    FULL_DIMENSION,
    PART_IDENTITY,
    TYPE_TEST,
    ApplicationReading,
    AuditItem,
    AuditKind,
    AuditReading,
    DrawingFeature,
    OrderReading,
    PartPair,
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
    _marks,
    _plan_stage,
    _racetrack_operation,
    _read_rows,
    _row_fields,
    _sampling,
    _spec_key,
    _spec_like,
    _text,
    _tolerance,
    _unnamed_dimension_spec,
    _without_documents,
    batch_interval,
    calendar_period,
    flow_features,
)
from audit.checker_lib.uaes.control_plan_rules import CHARACTERISTIC_FIELDS, NAMES, SPECIFICATION
from audit.checker_lib.uaes.diagnostic_sites import checked_text_range, occurrence
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.identity import other_project
from audit.checker_lib.uaes.resources import control_plan, flowchart_counterpart, pfmea_counterpart, pgqp1
from audit.checker_lib.uaes.tables import sheet_extent
from audit.checker_lib.uaes.visual import controlled_stamp
from audit.clauses import ClauseReadError, UnreadableOriginal, read_failure
from audit.contracts import EvidenceSource
from audit.engine.rule_engine import Decision, ReadAbort, Sheet, Table
from audit.engine.rule_engine.context import ResolvedColumn
from audit.kernel.table_receipts import supply_defects, table_gap, table_proof, with_confirmed
from audit.proofs import (
    AuditTests,
    CapabilityControl,
    ClauseProof,
    ClosedSearch,
    DrawingFeatures,
    Met,
    NotApplicable,
    OutgoingInspection,
    PlanCounterparts,
    PointOutcome,
    ProductionPlan,
    ReadFailure,
    ReadScope,
    RelationCheckpoint,
    RevisionHistory,
    SamplingPlan,
    ScopeDefect,
    SearchCriterion,
    SearchFacts,
    SearchHit,
    SearchResult,
    SpcDimensions,
    StageTrace,
    Undetermined,
    UnreadGap,
    Violated,
)
from audit.tools.batch import candidate_files, original_name
from audit.tools.compare import all_of, any_of, compact, same_unique
from audit.tools.quantity_ir import same_spec_text
from audit.tools.relations import matching_rows
from audit.tools.scan_transcription import UNREADABLE

NO_CPK = {"无", "/", "不要求", "无需", "否", "n/a", "na", "no", "notrequired"}
NO_DEVICE_FILLS = ("/", "n/a", "na")
TRACE_FORMS = "追溯标识方式（批次号／炉号／序列号／流转卡等）"
QUALITATIVE_BASIS = "特性名、文字验收要求、工序和等级都相同"
# The control plan rows read (read.plan): a row with only the operation's name, number or control method is not among them,
# so an absence said of these rows leaves the diagnosis incomplete.
PLAN_ROWS_READ = "“产品”“过程”“特殊特性”“产品/过程规格/公差”“评价/测量技术”任一栏有内容的行"
# CP:7 compares operations against those rows only, never against a row that only names an operation.
ABSENT_OPERATIONS = f"控制计划{PLAN_ROWS_READ}的工序名称/操作描述中未读到以下工序"
MARK_HEADINGS = {"特性类型", "特殊特性", "特殊特性分类", "特殊特性特性类型", "特性类型特殊特性"}

# The frozen clause words each proof cites: every quote is a verbatim part of its own clause in preset_rules.json.
CP2_TRACE_QUOTE = "进料、出入库、出货三类环节的对应行均须写明追溯标识方式（批次号／炉号／序列号／流转卡等）"
CP2_FIFO_QUOTE = "出入库、仓储、领用、发运类环节的行，须写明先进先出（FIFO）或等效的批次先后取用要求。"
CP3_TYPE_QUOTE = "控制计划文件的类型必须为“量产”或“SOP”"
CP3_STAMP_QUOTE = "文件中必须存在受控章"
CP5_QUOTE = "其“评价测量技术”“频率”“控制方法”三列中至少一列含 SPC／控制图／X-R／Cpk／Ppk 等过程能力管控要求即通过"
CP6_HEADER_QUOTE = "表头有“控制计划编号”“供应商名称”“供应商代码”“编制人”“版本号”“受控日期/创建日期/修订日期”“零件名称”“零件号”字段"
CP6_EMPTY_QUOTE = "前述控制计划编号、供应商名称、供应商代码、编制人、版本号、零件名称、零件号七项内容均不得为空"
CP6_NUMBER_QUOTE = "填“/”“N/A”“—”、与零件号相同、或只在页眉文件名中出现而表头无该字段格的，均视为未填，按字段缺失计。"
CP6_HISTORY_QUOTE = "控制计划没有变更履历的，第 4 项不满足。"
CP6_DATE_QUOTE = "控制计划变更履历最后一条的日期不得早于图纸文件中的日期"
CP7_QUOTES = {
    "过程流程图": "过程流程图中的全部工序必须在控制计划“工序名称/操作描述”中出现并分析",
    "PFMEA": "PFMEA 的“工序/功能/要求”或“过程项/过程步骤”中的全部工序必须在控制计划的相应列出现并分析",
    "PGQP1工艺": "其中全部工艺也必须在控制计划中出现并分析",
}
CP8_UNPAIRED_QUOTE = "配对不上的按缺项判不通过"
CP8_MARK_QUOTE = "配对成功而标识不一致判不通过"
CP9_QUOTE = "PGQP1 表中所有尺寸类特性，均须在控制计划“出货检验”工序行的“产品”“过程”或“产品/过程规格/公差”列中出现并分析"
CP10_QUOTE = "则其中所有型式试验都须在控制计划“产品”“过程”或“产品/过程规格/公差”列中出现并分析"
CP10_PERIOD_QUOTE = "PGQP1 明确规定型式试验或年度材质检测的执行周期时，控制计划应在对应项目写明相同或更严的周期"
CP11_QUOTE = "图纸中被标为特殊特性且有 CPK 检验要求的每一项尺寸，均须在控制计划中有对应行"
CP11_FREQUENCY_QUOTE = "且对应行的“频率/频次”内容须体现 SPC 管控（X-R 图／SPC／控制图）"
CP12_QUOTE = "图纸中所有被标记为特殊特性的尺寸与要求，均须在控制计划的“产品”“过程”或“产品/过程规格/公差”列中出现并分析"
CP13_QUOTE = "控制计划中针对 PGQP1 特性的样本容量与抽样频率，须等于或严于 PGQP1 的规定。"
CP13_UNPAIRED_QUOTE = "配对不上的按缺项判不通过"
CP13_PERIOD_QUOTE = "PGQP1 产品审核要求明确规定的全尺寸检验周期，控制计划应在对应项目写明相同或更严的周期"
CP13_MONITORING_QUOTE = "PGQP1 明确引用 F-NE-035 特殊特性表的供应商监控要求时，过程检验频次须与该要求一致或加严"
INCOMPLETE = "已列出的整改项不是全部：另有项未能读取、未能定位原件位置或未能比较，需人工复核"


def _observed(quote: str, key: str, requirement: str, observation: str, *operands: tuple[EvidenceSource, ...]) -> Violated | None:
    """Every operand needs its own original location to prove a failure."""
    if not operands or not all(operands):
        return None
    sources = tuple(dict.fromkeys(s for group in operands for s in group))
    scope = ReadScope(total=len(sources), checked=len(sources), searched_sources=sources)
    return Violated(defect=ScopeDefect(point_id=key, requirement=requirement, observation=observation, rule_quote=quote, scope=scope, sources=sources))


def _gap(point_id: str, label: str, reason: str, sources: tuple[EvidenceSource, ...] = (), *, failure: ReadFailure | None = None) -> Undetermined:
    return table_gap(point_id, label, reason.strip() or "原件事实尚未核实", sources, failure=failure)


def _anchors(read, places):
    groups = [read.anchor(place) for place in places]
    return tuple(src for group in groups for src in group) if all(groups) else ()


def _cells(read, sheet, places):
    groups = [read.window(sheet, r, c, r, c) for r, c in places]
    return tuple(src for group in groups for src in group) if all(groups) else ()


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


def _record_cell_reads(read: PlanFacts) -> None:
    """The native cells this clause compared are evidence even where it cited none by hand."""
    facts = read.facts
    for version, sheet, row, column in facts.scope.cell_reads():
        original, _layout = facts.originals[version]
        excerpt = facts.scope.cell_excerpt(version, sheet, row, column)
        if excerpt and original.path.suffix.lower() != ".pdf":
            facts.reads.record({"kind": "xlsx_cell", "sheet": sheet, "cell": ref(row, column)}, excerpt, version)


def _identity(pair: PartPair) -> RelationCheckpoint:
    return PART_IDENTITY[pair.document].checkpoint(pair.point_id, "零件号", left=pair.left, right=pair.right)


def _proof(read: PlanFacts, outcomes, notes=()) -> ClauseProof:
    """Everything this read cited is searched evidence of the proof, whatever outcome it supports."""
    _record_cell_reads(read)
    proof = table_proof(read, outcomes, notes)
    return proof.model_copy(update={"relation_checks": tuple(_identity(pair) for pair in read.peers if isinstance(pair, PartPair))})


def _met(read: PlanFacts, summary: str, notes=()) -> ClauseProof:
    _record_cell_reads(read)
    sources = tuple(read.facts.reads.sources)
    if not sources:
        return _proof(read, [_gap("evidence-missing", "原件事实", "未取得可追溯的原件事实，不能判为通过。")], notes)
    return _proof(read, [Met(witnesses=sources, summary=summary)], notes)


def _na(read: PlanFacts, basis: str, notes=()) -> ClauseProof:
    return _proof(read, [NotApplicable(basis=basis, witnesses=tuple(read.facts.reads.sources))], notes)


def _undecided(read: PlanFacts, reason: str, *, key: str = "unresolved", label: str = "控制计划原件事实", sources: tuple[EvidenceSource, ...] = (), outcomes=(), notes=()) -> ClauseProof:
    return _proof(read, [*outcomes, _gap(key, label, reason, sources)], notes)


def _peers(read: PlanFacts) -> list[PointOutcome]:
    """The peer files this clause found missing or written for another part, as the defects of the supplier's batch."""
    found: list[PointOutcome] = []
    for peer in read.peers:
        if isinstance(peer, PartPair):
            found.append(Violated(defect=_identity(peer).violation()))
        elif isinstance(peer, UnreadGap):
            found.append(Undetermined(gap=peer))
        elif not peer.regions or len(peer.regions) != peer.total:
            found.append(
                Undetermined(
                    gap=UnreadGap(point_id=peer.point_id, merge_scope="batch", scope_label="采购件质量计划中的 PGQP1 表", reason="原件的表格范围未能完整定位，无法确认缺表。", sources=peer.regions)
                )
            )
        else:
            found.append(
                Violated(
                    defect=ScopeDefect(
                        point_id=peer.point_id,
                        merge_scope="batch",
                        requirement="在已提交的采购件质量计划中提供 PGQP1 表",
                        observation="已提交的采购件质量计划中没有 PGQP1 表",
                        rule_quote=peer.quote,
                        scope=ReadScope(total=peer.total, checked=len(peer.regions), searched_sources=peer.regions),
                        sources=peer.regions,
                    )
                )
            )
    for defect in supply_defects(read):
        if defect.mode == "wrong_part" and not any(source.file_version_id != read.doc.file_version_id and defect.identifies_part(source.excerpt) for source in defect.sources):
            found.append(_gap(defect.point_id, "零件号", f"《{defect.document}》中的零件号未能定位，需核实原件。", defect.sources))
        else:
            found.append(Violated(defect=defect))
    return found


def _failed(
    read: PlanFacts,
    reason: str,
    points,
    *,
    complete: bool | None = None,
    key: str,
    requirement: str,
    sources: tuple[EvidenceSource, ...] = (),
    extra=(),
    notes=(),
) -> ClauseProof:
    """A proved failure: every located point is a defect, and a point that could not be located leaves the diagnosis open.

    The reason is the clause's own account; where no point carries it, it is the observation of the one defect stated."""
    located = [point for point in points if point is not None]
    peers = _peers(read)
    outcomes: list[PointOutcome] = [*located, *peers]
    stated = bool(outcomes)
    if not stated:
        outcomes.append(_gap(key, requirement, "检查所需的原件依据尚未定位，无法判定该项。", sources))
    open_ = complete is not True or len(located) != len(points) or not stated
    outcomes.extend(extra)
    if open_ and not any(isinstance(outcome, Undetermined) for outcome in outcomes):
        outcomes.append(_gap("diagnosis-incomplete", "整改项清单", INCOMPLETE))
    return _proof(read, outcomes, (reason, *notes) if any(isinstance(o, Violated) for o in located) else notes)


def _technical(read: PlanFacts, reason: str) -> ClauseReadError:
    return ClauseReadError(reason, read.facts.reads.evidence, checks_performed=len(read.facts.reads.sources), priority="P1")


def _headings(read, sheets):
    regions = []
    for sheet in sheets:
        row = read.section(sheet, "控制计划区").resolved.header_row
        regions.extend(read.window(sheet, max(1, row - 3), 1, min(sheet_extent(sheet)[0], row + 2), sheet_extent(sheet)[1]))
    return tuple(regions)


def _shared_description(values: list[str], spec: str) -> bool:
    """An identical, named requirement can indicate an alias. A shared dimension alone cannot."""
    description = _fold(spec)
    *names, written = values
    if not description or _fold(written) != description:
        return False
    return any((subject := _independent_name(value, spec)) and description.startswith(subject) for value in names)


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
        return None if _shared_description(values, spec) else False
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


class _ResourceOperation(NamedTuple):
    label: str
    source: tuple[int, int]
    actions: dict[int, str]


def _resource_operations(sheet: Sheet, columns: dict[str, ResolvedColumn], rows: list[PlanRow]) -> tuple[dict[int, _ResourceOperation], bool]:
    """Locate operation heads on this sheet. Only a shared, named step owns its different sub-actions."""
    op_col = columns["工序名称"].header_col
    masters: dict[int, _ResourceOperation] = {}
    for row in rows:
        if row.sheet is None or row.sheet.ws is not sheet.ws or not row.operation:
            continue
        span = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row.row, op_col)
        idx = span.min_row if span else row.row
        if _fold(sheet.ws.cell(idx, op_col).value) == _fold(row.operation):
            masters[idx] = _ResourceOperation(row.operation, (idx, op_col), {})
    step = columns.get("CP工序号")
    if not step:
        return masters, False

    # A numbered operation can have no characteristic or measurement cells at all.
    skipped = False
    start = max(col.data_start_row for col in columns.values())
    child_end = 0
    for idx in range(start, sheet_extent(sheet)[0] + 1):
        if idx <= child_end:
            continue
        raw = sheet.ws.cell(idx, step.header_col).value
        number = str(raw).strip() if raw is not None else ""
        name = sheet.ws.cell(idx, op_col).value
        span = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, idx, step.header_col) if number else None
        if (not span or span.min_col == span.max_col) and _operation_name(number) != number:
            child_end = span.max_row if span else idx
            actions = {}
            for child in range(idx, child_end + 1):
                masters.pop(child, None)
                if action := sheet.ws.cell(child, op_col).value:
                    actions[child] = str(action).strip()
            masters[idx] = _ResourceOperation(number, (idx, step.header_col), actions)
        elif re.match(r"^(?:op\s*)?\d+(?:[.\-\s]|$)", number, re.I):
            # Different steps may share an operation name cell but not their resources.
            merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, idx, op_col)
            owner = merged.min_row if merged else idx
            if label := sheet.ws.cell(owner, op_col).value:
                masters[idx] = _ResourceOperation(str(label).strip(), (owner, op_col), {})
        elif name and idx not in masters:
            skipped = True
    return masters, skipped


def process_resources(criterion: SearchCriterion, read: PlanFacts) -> SearchFacts:
    scope = read.scope
    sheets = read.plan_sheets(scope)
    rows = read.plan(scope)
    operations = 0
    roles = criterion.roles
    aliases = {role: frozenset(_key(label).rstrip(".") for label in scope.resource.columns[role].aliases) for role in roles}
    witnesses: dict[str, list[EvidenceSource]] = {role: [] for role in roles}
    supported: dict[str, set[tuple[int, int]]] = {role: set() for role in roles}
    failures: dict[str, list[tuple[str, tuple[EvidenceSource, ...]]]] = {role: [] for role in roles}
    gaps: dict[str, list[UnreadGap]] = {role: [] for role in roles}

    def unresolved(role: str, reason: str, sites: tuple[EvidenceSource, ...] = ()) -> None:
        gaps[role].append(UnreadGap(point_id=f"{roles[role].point_id}:{len(gaps[role]) + 1}", scope_label="生产资源", reason=reason, sources=sites))

    for sheet_index, sheet in enumerate(sheets):
        section = read.section(sheet, "控制计划区")
        header = section.resolved.header_row
        columns = read.plan_columns(sheet, section)
        op_col = columns["工序名称"].header_col
        width = sheet_extent(sheet)[1]
        masters, skipped = _resource_operations(sheet, columns, rows)
        if not masters:
            for way in roles:
                unresolved(way, f"“{sheet.title}”未能定位工序主行")
            continue
        operations += len(masters)
        # A value in an operation row cannot introduce an alternative heading.
        top, bottom = max(1, header - 3), min(header + 2, min(masters) - 1)
        resource_cols: dict[str, set[int]] = {key: set() for key in roles}
        for cell in sheet.scan_non_empty(row_min=top, row_max=bottom, col_min=1, col_max=width):
            for way, labels in aliases.items():
                if _key(cell.value()).rstrip(".") in labels:
                    resource_cols[way].add(cell.col_index)
        shared = resource_cols["CP生产资源信息"] & resource_cols["CP设备工装"]
        resource_cols["CP生产资源信息"] -= shared
        for way, cols in resource_cols.items():
            if len(cols) > 1:
                unresolved(way, f"“{sheet.title}”未能唯一定位该类生产资源列", _headings(read, [sheet]))
                continue
            if not cols:
                if way == "CP生产资源信息" and shared:
                    heading = read.window(sheet, top, 1, bottom, width)
                    reason = f"“{sheet.title}”表头的生产资源列与设备工装列是同一列，未另设该类生产资源列"
                else:
                    heading = read.missing_resource_heading(sheet, top, bottom, width, min(masters), op_col, aliases[way])
                    searched = "或".join(f"“{label}”" for label in scope.resource.columns[way].aliases)
                    if way == "CP生产资源信息" and resource_cols["CP设备工装"]:
                        reason = f"“{sheet.title}”未另设标为{searched}的生产资源列"
                    else:
                        reason = f"“{sheet.title}”表头没有标为{searched}的列"
                if heading:
                    failures[way].append((reason, heading))
                else:
                    unresolved(way, f"“{sheet.title}”的原件表头未能排除该类生产资源列")
                continue
            if skipped:
                unresolved(way, "有工序名称未能对应到工序主行。")
            col = next(iter(cols))
            for idx, operation in sorted(masters.items()):
                name = operation.label
                merge = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, idx, col)
                cell = sheet.ws.cell(merge.min_row, merge.min_col) if merge else sheet.ws.cell(idx, col)
                value = _fold(cell.value)
                places = [operation.source, (cell.row, cell.column)]
                if operation.source[0] != idx:
                    places.append((idx, columns["CP工序号"].header_col))
                # A dash is not one of the express manual-operation exceptions.
                # It does not by itself establish that the operation needs a machine.
                if value in NO_DEVICE_FILLS or (value and all(unicodedata.category(char) == "Pd" for char in value)):
                    places.extend((row, op_col) for row in operation.actions)
                    manual = _manual_only("、".join((_operation_name(name), *operation.actions.values())))
                    accepted = manual if value in NO_DEVICE_FILLS or manual is False else None
                else:
                    accepted = value not in _PLACEHOLDERS
                sites = _cells(read, sheet, places)
                if not sites or UNREADABLE in name or UNREADABLE in value or accepted is None or (not value and (read.uncomputed(sheet, idx, col) or read.drawn(sheet, idx, col) is not False)):
                    page = read.facts.page_of(sheet.ws, idx, op_col)
                    where = f"第{page}页" if page else ""
                    unresolved(way, f"{where}未能核实工序“{name}”需要的设备或填写内容。", sites)
                elif accepted:
                    witnesses[way].extend(sites)
                    supported[way].add((sheet_index, idx))
                else:
                    shown = f"填“{_said(cell.value, 12)}”" if value else "空着"
                    failures[way].append((f"工序“{name}”的生产资源{shown}", sites))
    results: dict[str, SearchResult] = {}
    for way, role in roles.items():
        if read.facts.limitation:
            unresolved(way, read.facts.limitation)
        if failures[way]:
            evidence = tuple(dict.fromkeys(site for _, sites in failures[way] for site in sites))
            results[way] = ClosedSearch(evidence, "；".join(message for message, _ in failures[way]), "；".join(dict.fromkeys(gap.reason for gap in gaps[way])))
        elif gaps[way]:
            results[way] = tuple(gaps[way])
        elif witnesses[way]:
            results[way] = SearchHit(tuple(dict.fromkeys(witnesses[way])), role.requirement)
        else:
            results[way] = (UnreadGap(point_id=role.point_id, scope_label="工序主行", reason="未取得可核验的工序主行。"),)
    # Count operations with source evidence once. A header gap is not a missing operation.
    # The choice still requires one complete route for the whole plan.
    pending = [way for way, result in results.items() if isinstance(result, tuple)]
    unread: tuple[UnreadGap, ...] = ()
    checked = operations
    if pending and not any(isinstance(result, SearchHit) for result in results.values()):
        unread = tuple(gap for way in pending for gap in gaps[way])
        checked = len(set.union(*(supported[way] for way in pending)))
    return SearchFacts(results, scope=ReadScope(total=operations, checked=checked, unread=unread, searched_sources=read.searched_sources()))


def _trace_carrier(spec, carriers):
    text = re.sub(r"\s+(?=FIFO\b|先进先出|先入先出)", "，", spec, flags=re.I)
    if re.fullmatch(r"(?:correct[a-z]+)?正确的?(?:" + "|".join(carriers) + ")", _fold(text)):
        return True
    return _asserted_term(text, carriers)


_ORDER_CONTEXT = re.compile(
    r"历史|假设|例如|示例|培训|先|后|顺序|次序|时序|时间|依次|次第|早|晚|旧|新|老|积压|日期|按.*批|批.*序|升序|降序|倒序"
    r"|[fl][ie]fo|(?<![a-z])(?:first|last|order|old|earl|prior|rotat|date|sequence)"
)


def _order_instructions(fields):
    """A direct FIFO instruction is sufficient. Read qualified or alternative orderings in context."""
    direct = []
    for name, (value, _, _) in fields.items():
        for phrase in re.split(r"[,，;；、。\n]", value.casefold()):
            if re.fullmatch(r"(?:应|须|必须)?(?:实行|执行|按)?(?:先进先出|先入先出|fifo)(?:原则)?", _fold(phrase)):
                direct.append(name)
            elif _fold(phrase) != "按批次管理" and _ORDER_CONTEXT.search(phrase):
                return None
    return direct


def _delivery_destination(row: PlanRow, read: PlanFacts) -> tuple[str, tuple[str, ...]]:
    """Rejoin a word cut by vertical rules, never borrow a complete word from a different role."""
    roles = ("CP设备工装", "CP特性编号", "CP产品特性")
    destination = _fold(read.spanned(row, roles[0]))
    start = row.columns.get(roles[0])
    if start and destination.startswith("deliver") and all(row.columns.get(role) == start + i for i, role in enumerate(roles)):
        middle, last = (_fold(read.spanned(row, role)) for role in roles[1:])
        match = re.fullmatch(r"to(?:the)?(warehouse|customer|process|operation)", middle + last)
        if match and 0 < len(last) < len(match[1]):
            return destination + middle + last, roles
    return destination, roles[:1]


def _trace_stages(row: PlanRow, selection: StageTrace, read: PlanFacts) -> set[str | None]:
    """An inspection, an internal transfer and a customer shipment are different operations."""
    stages: set[str | None] = set()
    for name in row.owners():
        text = _fold(name)
        if UNREADABLE in text:
            continue
        if re.search(r"(出货检验|发运检验|发货检验|outgoinginspection)(?:\(|$)", text):
            stages.add(None)
        elif "delivery" in text:
            # In some English forms the destination is printed across the machine and characteristic cells.
            destination, fields = _delivery_destination(row, read)
            read.windows([row], *fields)
            if re.search(r"to(?:the)?warehouse", destination):
                stages.add("出入库")
            elif re.search(r"to.+(?:process|operation|step)|to(?:process|operation)$", destination):
                stages.add(None)
            elif "customer" in destination or "customer" in text:
                stages.add("出货")
            else:
                stages.update((None, "出入库", "出货"))
        else:
            stages.add(selection.stage(text))
    return stages


def trace_stages(read: PlanFacts, selection: StageTrace) -> ClauseProof:
    scope = read.scope
    rows = read.plan(scope)
    problems: list[str] = []
    unknown = [read.facts.limitation] if read.facts.limitation else []
    notes: list[str] = []
    pending = []
    unordered = []
    points: list[Violated | None] = []
    if not read.plan_column(scope, selection.specification):
        if read.facts.limitation or any(word in text for text in read.header_texts(scope) for word in ("规格", "规范", "公差", "specification", "tolerance", UNREADABLE)):
            unknown.append("控制计划表头有规格/公差字样，但检查程序未能定位全部“产品/过程规格/公差”列")
        else:
            requirement = f"设“产品/过程规格/公差”列，并在进料、出入库、出货环节的行写明{TRACE_FORMS}"
            points.append(_observed(CP2_TRACE_QUOTE, "spec-column", requirement, "表头没有“规格”“规范”“公差”列", _headings(read, read.plan_sheets(scope))))
            problems.append("控制计划表头未见含“规格”“规范”“公差”字样的列，追溯标识无处写明")

    assigned = [(row, _trace_stages(row, selection, read)) for row in rows]
    partial = bool(read.facts.limitation) or any(not stages or any(UNREADABLE in owner for owner in row.owners()) for row, stages in assigned)
    if partial:
        unknown.append("控制计划的工序范围未核全，不能判断是否缺少某个环节")
    absent_stage = False
    for stage, _ in selection.stages:
        trace = stage != "仓储或领用"
        mine: list[PlanRow] = []
        possible: list[PlanRow] = []
        for row, stages in assigned:
            if stage in stages:
                (mine if len(stages) == 1 else possible).append(row)
        if possible:
            unknown.append(f"{stage}另有行不能确定归属，未能确认每行均符要求")
        if not mine:
            if not trace or partial:
                continue
            (unknown if possible else problems).append(f"未能确认{stage}环节行" if possible else f"{PLAN_ROWS_READ}中，未读到单独归入{stage}环节的行")
            if not possible:
                absent_stage = True
                words = dict(selection.stages)[stage]
                # Only these words were looked for; a name holding one of them was given to the stage listed before it.
                said = None
                if not any(word in _fold(name) for row in rows for name in row.owners() for word in words):
                    said = f"{PLAN_ROWS_READ}中，工序名称都不含" + "、".join(f"“{word}”" for word in words)
                wanted = f"列出{stage}环节，并在该环节行的“产品/过程规格/公差”列写明{TRACE_FORMS}" + (
                    "" if stage == "进料" else "，并写明先进先出（FIFO）或等效的批次先后取用要求；“库龄不超过 N 天”等时限或效率类要求不算"
                )
                # A name holding one of the words went to another stage: only what the rows read show is said, never that the word is unwritten.
                points.append(
                    _observed(
                        CP2_TRACE_QUOTE,
                        f"stage:{stage}" if said else f"stage-unsettled:{stage}",
                        wanted,
                        said or f"{PLAN_ROWS_READ}中，未读到单独归入{stage}环节的行",
                        read.windows(rows, "工序名称", "CP工序号", "CP设备工装"),
                    )
                )
            continue
        for row in mine:
            if not trace or selection.specification not in row.columns:
                continue
            spec = read.spanned(row, selection.specification)
            where = read.at(row, selection.specification)
            carrier = _trace_carrier(spec, selection.carriers)
            if carrier is True:
                notes.append(f"{stage}追溯标识：{where}")
            else:
                unresolved = carrier is None or UNREADABLE in spec or read.graphic_in_blank([row], selection.specification)
                note = f"{stage}{where}规格/公差列未读到明确的追溯标识载体"
                (unknown if unresolved else problems).append(note)
                if not unresolved:
                    written = read.spanned(row, selection.specification)
                    # The row's stage and operation say why this row needs a carrier at all.
                    operation = "、".join(dict.fromkeys(" ".join(name.split()) for name in row.owners()))
                    shown = f"{stage}环节工序“{operation}”的这一行，" + (f"规格/公差栏写“{_said(written)}”" if written.strip() else "规格/公差栏空着") + "，没写追溯标识方式"
                    points.append(
                        _observed(
                            CP2_TRACE_QUOTE,
                            f"carrier:{stage}:{row.where}",
                            f"该行“产品/过程规格/公差”列写明{TRACE_FORMS}；只写“可追溯”“按批次管理”不算",
                            shown,
                            read.windows([row], selection.specification, "工序名称", *_delivery_destination(row, read)[1]),
                        )
                    )
        if stage != "进料":
            for row in mine:
                fields = _row_fields(row)
                if any(UNREADABLE in text for text, _, _ in fields.values()):
                    unknown.append(f"{stage}{row.where}取用顺序所在行有未读清的内容")
                    continue
                # Operation and step establish the scope but can themselves contain instructions. Retain
                # written words, not numeric-only entries that cannot express an ordering requirement.
                fields = {k: v for k, v in fields.items() if any(c.isalpha() for c in v[0])}
                keys = _order_instructions(fields)
                if keys is None:
                    pending.append((stage, row, fields))
                elif keys:
                    for k in keys:
                        text, r, c = fields[k]
                        read.cite(row.sheet, r, c)
                        notes.append(f"{stage}{row.where}「{text}」")
                else:
                    unordered.append((stage, row, fields))
    gaps = []
    readings = _read_rows("cp_fifo_order", [_text(f) for _, _, f in pending], _ORDER_PROMPT, OrderReading)
    for (stage, row, fields), facts in zip(pending + unordered, readings + [[]] * len(unordered), strict=True):
        if isinstance(facts, ReadFailure):
            sites = _cells(read, row.sheet, [(r, c) for _, r, c in fields.values()])
            gaps.append(_gap(f"order:{stage}:{row.where}", f"{stage}{row.where}取用顺序", facts.reason, sites, failure=facts))
            continue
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
            graphics = any(read.drawn(row.sheet, row.row, col) is not False for col in row.columns.values())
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
                        CP2_FIFO_QUOTE,
                        f"order:{stage}:{row.where}",
                        "该行写明先进先出（FIFO）或等效的批次先后取用要求；“库龄不超过 N 天”“库存天数”“保质期”“周转率”等时限或效率类要求不算",
                        shown,
                        # Every cell the model read, each at its own place: a quoted cell outside the role columns included.
                        # One unplaceable cell leaves the whole source unlocated, never a narrower one.
                        _cells(read, row.sheet, [(r, c) for _, r, c in fields.values()]),
                    )
                )
    detail = "；".join(problems + unknown + notes) + "。"
    if unknown:
        gaps.append(_gap("trace-order", "追溯标识与取用顺序", "；".join(unknown) if problems else detail))
    if not problems:
        return _proof(read, gaps) if gaps else _met(read, detail)
    return _failed(
        read,
        detail,
        points,
        complete=bool(points) and not gaps and not absent_stage and not read.facts.limitation,
        extra=gaps,
        key="trace-order",
        requirement=f"进料、出入库、出货环节的行写明{TRACE_FORMS}，并写明先进先出（FIFO）或等效的批次先后取用要求",
    )


def _production_type(read: PlanFacts, selection: ProductionPlan) -> PointOutcome:
    checked, unseen, where, sources = read.plan_type(read.scope)
    # Converted sheet coordinates are not positions on the PDF.
    at = "" if read.doc.path.suffix.lower() == ".pdf" or not where else f"（{where}）"
    if len(checked) != 1 or unseen or not sources:
        written = "、".join(" ".join(text.split()) for text in checked) or "无"
        return _gap("type-selection", "控制计划类型", f"控制计划类型{at}尚不能确认唯一选项及其原件位置（已识别选项：{written}），需人工复核。", sources)
    observation = f"控制计划类型为“{' '.join(checked[0].split())}”{at}"
    if _plan_stage(checked[0]) == selection.stage:
        return Met(witnesses=sources, summary=observation)
    return _observed(CP3_TYPE_QUOTE, "production-type", "控制计划类型选“量产”或“SOP”", observation, sources) or _gap("type-selection", "控制计划类型", observation)


def production_plan(read: PlanFacts, selection: ProductionPlan) -> ClauseProof:
    # Production type and imprint are independent obligations. Neither can supply the other's witness.
    stage = _production_type(read, selection)
    reads = read.facts.reads
    try:
        stamp, observation, sources = controlled_stamp(read.doc, read.target, reads, field=selection.stamp, verify_illegible=False)
    except ClauseReadError as error:
        if not isinstance(stage, Violated):
            raise
        return _proof(read, (stage, _gap("controlled-stamp", "控制计划的受控章", str(error))))
    imprint: PointOutcome = _gap("controlled-stamp", "控制计划的受控章", observation, sources)
    if stamp == "present" and sources:
        imprint = Met(witnesses=sources, summary=observation)
    elif stamp == "absent":
        imprint = _observed(CP3_STAMP_QUOTE, "controlled-stamp", "控制计划上盖受控章", observation, sources) or imprint
    return _proof(read, (stage, imprint))


def characteristic_marks(criterion: SearchCriterion, read: PlanFacts) -> SearchFacts:
    return SearchFacts({"mark": _special_mark(read)})


def _special_mark(read: PlanFacts) -> SearchResult:
    role = "CP特殊特性"
    scope = read.scope
    sheets = read.plan_sheets(scope)

    def gap(reason: str, sites: tuple[EvidenceSource, ...]) -> tuple[UnreadGap, ...]:
        return (UnreadGap(point_id="cp:mark", scope_label="特性标记", reason=reason, sources=sites),)

    def resembles_heading(text: str) -> bool:
        return any(word in _cjk(text) for word in ("特殊特性", "特性类型", "特性分类", "特性类别")) or "specialchar" in compact(text)

    native = read.doc.path.suffix.lower() in {".xls", ".xlsx", ".xlsm"}
    headers: list[EvidenceSource] = []
    rows: list[PlanRow] = []
    has_column = False
    uncertain = False
    for ws in scope.workbook.worksheets:
        sheet = Sheet(scope, ws)
        bands = tuple(read.plan_headings(sheet))
        if not bands and sheet in sheets:
            uncertain = True
        for band in bands:
            width = sheet_extent(sheet)[1]
            region = read.window(sheet, band.top, 1, band.start - 1, width)
            headers.extend(region)
            if native and not checked_text_range(read, sheet, band.top, 1, band.start - 1, width):
                uncertain = True
            marked: set[int] = set()
            similar: set[int] = set()
            for r in range(band.top, band.start):
                for col, label in band.cells.get(r, {}).items():
                    if _cjk(label) in MARK_HEADINGS:
                        if native and not checked_text_range(read, sheet, r, col, r, col):
                            uncertain = True
                            continue
                        span = sheet.ctx.ops.get_detailed_merge_info(ws, r, col)
                        marked.update(range(span.min_col, span.max_col + 1) if span else (col,))
                    elif resembles_heading(label) or UNREADABLE in label:
                        similar.add(col)
            if similar - marked or (not marked and not region):
                uncertain = True
            for col in sorted(marked):
                has_column = True
                rows.extend(band.project(role, col))
                # A graphic on an otherwise empty line need not trigger a text row anchor.
                if native and band.start < band.stop and not checked_text_range(read, sheet, band.start, col, band.stop - 1, col):
                    uncertain = True
    area = tuple(headers)
    for row in rows:
        value = row.cells[role]
        if compact(value) in _PLACEHOLDERS or UNREADABLE in value or resembles_heading(value):
            continue
        column = row.columns[role]
        if native and not checked_text_range(read, row.sheet, row.row, column, row.row, column):
            continue
        source = read.facts.cite(row.sheet, row.row, column, read_original_text=True)
        if compact(source.excerpt) == compact(value):
            return SearchHit((source,), f"{row.where}特性标记为“{_said(value)}”")
    if has_column:
        read.check_scan_coverage(rows)
    if uncertain or read.facts.limitation:
        return gap("控制计划特性标记的表头或列下内容未能完整核实。", (*area, *read.windows(rows, role)))
    if not has_column:
        return ClosedSearch(area, "表头没有特性类型、特殊特性或特殊特性分类列")
    window = read.windows(rows, role, require_readable=native)
    if not window or any(compact(row.cells.get(role)) not in _PLACEHOLDERS for row in rows):
        return gap("特性标记列中有未能核实的原件内容。", window or area)
    graphic = read.graphic_in_blank([row for row in rows if not compact(row.cells.get(role))], role)
    if graphic:
        return gap(f"控制计划{graphic}特性类型格内有图形或无法对应原页位置，需人工复核。", window)
    fills = tuple(dict.fromkeys(_said(row.cells.get(role), 8) for row in rows if compact(row.cells.get(role))))
    shown = "，仅有占位符“" + "、".join(fills[:3]) + "”" if fills else ""
    return ClosedSearch((*area, *window), f"所查特性行均未填写特性标记{shown}")


def _cpk_required(value: str | None) -> bool | None:
    requirement = _fold(value)
    if requirement in NO_CPK or re.fullmatch(r"(?:无|免|不作|不做|不需要|无需|不要求|no)cpk(?:检验)?(?:要求)?|cpk(?:不要求|无需|免检|notrequired)", requirement):
        return False
    if requirement in {"是", "yes", "要求", "required", "√", "✓", "cpk", "要求cpk"} or re.fullmatch(r"(?:cpk)?(?:不低于|不小于|至少|[≥>]=?)\d+(?:\.\d+)?", requirement):
        return True
    return None


def capability_control(read: PlanFacts, selection: CapabilityControl) -> ClauseProof:
    scope = read.scope
    rows = read.plan(scope)

    def filled(row: PlanRow, *names: str) -> bool:
        return any(compact(read.spanned(row, name)) not in _PLACEHOLDERS for name in names)

    def temperature(row: PlanRow) -> bool:
        # 修订 6: a temperature is not a dimension, whatever its specification looks like.
        return "温度" in compact(read.spanned(row, *selection.names))

    def dimension(row: PlanRow) -> bool:
        return not temperature(row) and _dimension(read.spanned(row, *selection.fields))

    control_roles = ("评价测量技术", "CP频率", "CP控制方法")
    operation_headers = ("工序名称", "操作描述", "过程名称", "processname", "operationdescription")

    def previous_operation(row: PlanRow) -> str:
        if row.sheet is None or "工序名称" not in row.columns:
            return ""
        col = row.columns["工序名称"]
        own_keys = {compact(name) for name in ((row.operation,) if row.operation else row.candidates) if compact(name)}
        for r in range(row.row - 1, 0, -1):
            val = str(row.sheet.cell(r, col).value() or "").strip()
            key = compact(val)
            if not key or key in own_keys:
                continue
            if any(h in key for h in operation_headers):
                break
            return val
        return ""

    def row_in_scope(row: PlanRow) -> bool | None:
        prev = previous_operation(row)
        operations = {_racetrack_operation(name, prev) for name in row.owners()}
        return operations.pop() if len(operations) == 1 else None

    def asserted(row: PlanRow, role: str) -> bool | None:
        # “X-ray” denotes an inspection, while “1次/4H）SPC控制” starts a separate control after the bracket.
        text = re.sub(r"x\s*[-‐]?\s*ray", " ", read.spanned(row, role), flags=re.I)
        return _asserted_term(re.sub(r"[）)](?=\S)", "，", text), selection.methods)

    def capability(row: PlanRow) -> bool | None:
        return any_of(asserted(row, role) for role in control_roles)

    def blank_name_dimension(row: PlanRow) -> bool:
        return not read.spanned(row, *selection.names).strip() and filled(row, "CP规格公差") and _unnamed_dimension_spec(read.spanned(row, "CP规格公差"))

    def manufacturing_dimension(row: PlanRow) -> bool | None:
        owner = row_in_scope(row)
        if filled(row, *selection.names):
            return all_of((filled(row, "CP规格公差"), dimension(row), owner))
        if blank_name_dimension(row):
            return all_of((True, owner))
        return False

    notes = [row for row in rows if _fold(read.spanned(row, "CP特殊特性")) == "※"]
    legends = {sheet: read.racetrack_legend(sheet) for sheet in {row.sheet for row in notes if row.sheet is not None}}
    explicit = {id(row): legends.get(row.sheet, ()) for row in notes}
    pending = [row for row in notes if not explicit[id(row)] and manufacturing_dimension(row) is not False]
    opened: list[str] = []
    uncertain: dict[int, str] = {}

    def bind(name: str, spec: str, places: tuple[Place, ...], source: str, required: bool | None) -> None:
        if required is False:
            return
        for row in pending:
            if explicit[id(row)]:
                continue
            same = feature_match(row, name, spec)
            if same is False:
                continue
            if same is True and required is True:
                explicit[id(row)] = _anchors(read, places)
            if not explicit[id(row)]:
                uncertain[id(row)] = f"{row.where}与{source}的对应关系或明示能力要求未能从原件确认"

    if pending and read.batch_files(_PGQP1):
        with observe_independently(opened):
            pg, _ = read.counterpart(scope, _PGQP1, "采购件质量计划（PGQP1）", pgqp1, read.part_number(scope), required=False)
            if pg is not None:
                for name, spec, places in list(read.pgqp1_capability(scope, pg)):
                    bind(name, spec, places, "PGQP1", True)
    if any(not explicit[id(row)] for row in pending):
        with observe_independently(opened):
            _, _, features = read.drawing_inventory(scope, columns=SpcDimensions().columns, required=False)
            for feature in features:
                bind(feature.name, feature.specification, feature.operands, "图纸", _cpk_required(feature.cpk))
    # One explicit source settles the mark even if another source could not be read.
    pending = [row for row in pending if not explicit[id(row)]]
    if pending:
        opened.extend(uncertain[id(row)] for row in pending if id(row) in uncertain)
    else:
        opened.clear()

    def written_mark(row: PlanRow) -> bool:
        return bool(explicit[id(row)]) if id(row) in explicit else filled(row, "CP特殊特性")

    def marked(row: PlanRow) -> bool:
        if filled(row, "CP特殊特性"):
            return written_mark(row)
        return bool(row.sheet is not None and "CP特殊特性" in row.columns and read.drawn(row.sheet, row.row, row.columns["CP特殊特性"]) is not False)

    # 修订 6: a temperature row marked special, with a quantitative specification but no capability control, is a reminder.
    warm = [row for row in rows if temperature(row) and _spec_like(read.spanned(row, "CP规格公差")) and capability(row) is False and marked(row)]
    warm_examples = []
    for row in warm[:5]:
        location = read.at(row, *(role for role in (*selection.names, "CP特殊特性", "CP规格公差") if filled(row, role)))
        warm_examples.append(f"{location}“{read.spanned(row, *selection.names).strip()}”（{read.spanned(row, 'CP规格公差').strip()}）")
    reminder = (
        "提示：特性为温度的行不算跑道尺寸行，但"
        + "、".join(warm_examples)
        + "标了特殊特性、写了定量规格，评价测量技术、频率、控制方法未见现行的过程能力管控要求，请供应商核实是否需要补充SPC等过程能力管控。"
        if warm
        else ""
    )

    def with_reminder(proof: ClauseProof, *extra_notes: str) -> ClauseProof:
        extra = tuple(note.rstrip("。") for note in (reminder, *extra_notes) if note)
        return proof.model_copy(update={"notes": (*proof.notes, *extra)}) if extra else proof

    def unread_identity(row: PlanRow) -> bool:
        # Text only: a manufacturing row naming a characteristic whose mark or specification has no text.
        if not filled(row, *selection.names) or temperature(row) or not any(_racetrack_operation(name, previous_operation(row)) for name in row.owners()):
            return False
        if filled(row, "CP特殊特性"):
            return not filled(row, "CP规格公差")
        return _spec_like(read.spanned(row, "CP规格公差")) and dimension(row)

    states = [(row, all_of((manufacturing_dimension(row), written_mark(row)))) for row in rows]
    racetracks = [row for row, state in states if state is True]
    unnamed_racetracks = [row for row in racetracks if not read.spanned(row, *selection.names).strip()]
    unnamed_note = ""
    if unnamed_racetracks:
        unnamed_examples = "、".join(f"{read.at(row, 'CP特殊特性', 'CP规格公差')}“{' '.join(read.spanned(row, 'CP规格公差').split())}”" for row in unnamed_racetracks[:3])
        unnamed_note = f"提示：{len(unnamed_racetracks)}个跑道尺寸行（如{unnamed_examples}）的“产品/过程特性”栏留空，请补填特性名称。"
    points: list[PointOutcome] = []
    if opened:
        points.append(_gap("capability-scope", "图纸或PGQP1的明示能力要求", "；".join(opened), read.windows(pending, *selection.fields, "CP特殊特性")))
    for row, state in states:
        if state is None and (not racetracks or capability(row) is not True):
            reason = f"{row.where}标有特殊特性的尺寸行未能确定所属工序，不能判断是否为加工或制造工序的跑道尺寸行。"
            points.append(_gap(f"operation-scope:{row.where}", "尺寸行所属工序", reason, read.windows([row], "工序名称", *selection.fields, "CP特殊特性")))
    if not racetracks:
        if points:
            return with_reminder(_proof(read, points))
        if not rows or read.facts.limitation or read.graphic_in_blank(rows, "CP规格公差") or read.graphic_in_blank(rows, "CP产品特性") or read.graphic_in_blank(rows, "CP过程特性"):
            return with_reminder(_undecided(read, "控制计划的特性或规格栏未能完整读取，不能据此认定该零件没有定量尺寸特性。", key="characteristic-columns", label="控制计划的特性与规格栏"))
        incomplete = [
            row
            for row in rows
            if not read.spanned(row, *selection.names).strip()
            and _spec_like(read.spanned(row, "CP规格公差"))
            and not temperature(row)
            and written_mark(row)
            and any(_racetrack_operation(op, previous_operation(row)) for op in row.owners())
        ]
        hint = "提示：请供应商在控制计划或提交说明中书面确认加工或制造工序是否确无应管控的定量尺寸特性。"
        if incomplete:
            examples = "、".join(f"{read.at(row, 'CP特殊特性', 'CP规格公差')}“{' '.join(read.spanned(row, 'CP规格公差').split())}”" for row in incomplete[:3])
            hint = (
                f"提示：{len(incomplete)}个加工/制造行标有特殊特性、规格有数值，但“产品/过程特性”栏未读到文字（如{examples}），"
                "请供应商在控制计划或提交说明中书面核实这些行是否涉及应管控的定量尺寸特性。"
            )
        has_dimensions = any(dimension(row) and filled(row, *selection.names) and filled(row, "CP规格公差") for row in rows)
        basis = "逐行核查读到的控制计划行，" + ("有定量尺寸特性，但未发现加工/制造工序中符合跑道尺寸识别条件的行" if has_dimensions else "未发现名称和规格均已写明的定量尺寸特性")
        if pending:
            basis += "，未单凭未定义的“※”认定跑道尺寸"
        return with_reminder(_na(read, basis + "，本条不适用", (hint,)))
    verified: list[str] = []
    for row in racetracks:
        method = capability(row)
        if method is True:
            sources = tuple(source for role in control_roles if asserted(row, role) is True for source in read.window(row.sheet, row.row, row.columns[role], row.row, row.columns[role]))
            if sources:
                points.append(Met(witnesses=(*explicit.get(id(row), ()), *sources), summary=f"{row.where}跑道尺寸行写明了过程能力管控。"))
            else:
                points.append(_gap(f"capability:{row.where}", "该跑道尺寸行的过程能力管控", f"未能将{row.where}的现行管控方法定位回原件。"))
            continue
        if method is None:
            reason = f"{row.where}提到能力控制，但未能确认是当前执行的管控要求。"
            points.append(_gap(f"capability:{row.where}", "跑道尺寸行的过程能力管控", reason, read.windows([row], *control_roles)))
            continue
        try:
            obstruction = next(((where, role) for role in control_roles if (where := read.graphic_in_blank([row], role))), None)
            if obstruction:
                where, role = obstruction
                label = {"评价测量技术": "评价测量技术", "CP频率": "频率", "CP控制方法": "控制方法"}[role]
                reason = f"控制计划{where}{label}格内有图形或无法对应原页位置，检查程序未能读取，需人工复核。"
                opened.append(reason)
                points.append(_gap(f"capability:{row.where}", label, reason, read.windows([row], role)))
                continue
            where = read.at(row, *control_roles, *selection.fields)
        except ReadAbort as stop:
            if stop.decision != Decision.UNABLE:
                raise
            opened.append(stop.message)
            points.append(_gap(f"capability:{row.where}", "跑道尺寸行的过程能力管控", stop.message))
            continue
        identity = ["工序名称", *(role for role in (*selection.names, "CP特殊特性", "CP规格公差") if filled(row, role))]
        controls = [read.windows([row], role) for role in control_roles if role in row.columns]
        raw_name = read.spanned(row, *selection.names).strip()
        spec_text = " ".join(read.spanned(row, "CP规格公差").split())
        subject = f"“{_said(raw_name)}”" if raw_name else f"规格“{spec_text}”（产品/过程特性栏留空）"
        point = _observed(
            CP5_QUOTE,
            f"capability:{row.where}",
            "该跑道尺寸行的“评价测量技术”“频率”“控制方法”中至少一列写明 SPC／控制图／X-R／Cpk／Ppk 等过程能力管控要求",
            f"{subject}的评价测量技术、频率、控制方法中没有写 SPC、控制图、X-R、Cpk、Ppk 等",
            *(read.windows([row], role) for role in identity),
            *((explicit[id(row)],) if id(row) in explicit else ()),
            tuple(source for group in controls for source in group) if all(controls) else (),
        )
        if point is None:
            reason = f"{where}的适用字段或管控栏未能定位回原件。"
            opened.append(reason)
            points.append(_gap(f"capability:{row.where}", "跑道尺寸行的过程能力管控", reason))
        else:
            points.append(point)
            verified.append(f"{where}{subject}")
    if not verified:
        return with_reminder(_proof(read, points), unnamed_note)
    listed = "、".join(verified[:8]) + ("等" if len(verified) > 8 else "")
    tail = "；另有待核实项：" + "；".join(dict.fromkeys(opened)) if opened else "。"
    return with_reminder(
        _failed(
            read,
            f"控制计划读到的加工/制造工序行中共{len(racetracks)}个跑道尺寸行，其中{len(verified)}行的评价测量技术/频率/控制方法未见现行的SPC、控制图或Cpk/Ppk管控要求：{listed}{tail}"
            "请在这些行的评价测量技术、频率或控制方法栏写明SPC、控制图或Cpk/Ppk管控要求。",
            points,
            # A symbol or specification may be drawn in a cell with no text.
            complete=not any(isinstance(point, Undetermined) for point in points)
            and not read.facts.limitation
            and not any(state is False and capability(row) is not True and unread_identity(row) for row, state in states),
            key="capability",
            requirement="跑道尺寸行的“评价测量技术”“频率”“控制方法”中至少一列写明 SPC／控制图／X-R／Cpk／Ppk 等过程能力管控要求",
        ),
        unnamed_note,
    )


def revision_history(read: PlanFacts, selection: RevisionHistory) -> ClauseProof:
    scope = read.scope
    sheets = read.plan_sheets(scope)
    headers, regions = read.header_windows(sheets)
    values, missing, empty, open_fields = {}, [], [], []
    is_pdf = str(read.doc.path).lower().endswith(".pdf")
    baseline_places: tuple[Place, ...] = ()

    def drawing_date(part, name, project):
        """Never use the date of a different part, name, project, or an ambiguous drawing version."""
        nonlocal baseline_places
        try:
            candidates = candidate_files(read.batch, read.target.audit_id, selection.drawings, customer="UAES")
        except OSError as exc:
            return None, str(exc), None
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
            own = _anchors(read, [place for value, place in observed["零件号"] if value == part and str(place) not in shared])
            read.wrong_drawings(part, own, drawings)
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
            except ReadAbort as stop:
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
        values = {text for text, _ in texts if _fold(text) not in selection.blanks}
        return next(iter(values)) if len(values) == 1 else None

    observed = {field: [pair for sheet, start, end in headers for pair in read._fields(sheet, aliases, start=start, stop=end)] for field, aliases in selection.header}
    slots, slot_error = read.header_slots(regions, [field for field, readings in observed.items() if not readings])
    slot_gaps: list[EvidenceSource] = []
    searched_headers: tuple[EvidenceSource, ...] = ()
    if not is_pdf and not all(observed.values()):
        areas = [checked_text_range(read, sheet, start, 1, max(start, end), sheet_extent(sheet)[1]) for sheet, start, end in headers]
        if areas and all(area is not None for area in areas):
            searched_headers = tuple(area for area in areas if area is not None)
    roles_by_place: dict[str, set[str]] = {}
    for field, readings in observed.items():
        for _, place in readings:
            roles_by_place.setdefault(str(place), set()).add(field)
    shared = {place for place, fields in roles_by_place.items() if len(fields) > 1}
    header_points: list[Violated | None] = []
    raw_part = unique([pair for pair in observed["零件号"] if str(pair[1]) not in shared])
    for field, readings in observed.items():
        separate = [pair for pair in readings if str(pair[1]) not in shared]
        if readings and not separate:
            open_fields.append(f"“{field}”与其他表头字段共用值格{read.facts.named(readings[0][1])}，未能分别取证")
            continue
        readings = separate
        value = unique(readings)
        field_area = searched_headers
        if is_pdf and not readings:
            states = [slot.state(field) for slot in slots]
            if states and all(state == "absent" for state in states):
                field_area = tuple(source for slot in slots for source in slot.witnesses(field, False))
            else:
                slot_gaps.extend(source for slot in slots for source in slot.sources)
                detail = "各页对独立填写格的读取不一致" if len(set(states)) > 1 else "独立填写格或内容未能确认"
                open_fields.append(f"PDF表头“{field}”{detail}")
                continue

        # A plan number equal to the part number counts as a missing field (修订 6 text), not as an empty one.
        same_as_part = bool(field == "控制计划编号" and value is not None and raw_part and value == raw_part)
        # “/”“N/A”“—” in the plan number field are not filled in and also count as a missing field;
        # different real numbers in several places are differing contents, not an unfilled field.
        fills = [text for text, _ in readings if _fold(text)]
        placeholder = field == "控制计划编号" and value is None and bool(fills) and all(_fold(text) in selection.blanks for text in fills)
        number_unfilled = same_as_part or placeholder
        if number_unfilled:
            value = None
        if readings and (field == "受控日期/创建日期/修订日期" or value is not None):
            values[field] = value
            read.facts.named(readings[0][1])
        elif not readings and not field_area:
            open_fields.append(f"表头有未读清的区域，无法确认是否设有“{field}”栏")
        elif readings and not number_unfilled and not {text for text, _ in readings if _fold(text) not in selection.blanks}:
            # 修订 6: a field cell whose content is empty is reminded, it does not count towards the missing fields.
            empty.append(field)
            fill = next((text for text, _ in readings if _fold(text)), "")
            shown = f"“{field}”填“{_said(fill, 12)}”" if fill else f"“{field}”格空着"
            header_points.append(_observed(CP6_EMPTY_QUOTE, f"header:{field}", f"表头“{field}”格填写内容", shown, tuple(src for _, place in readings for src in read.anchor(place))))
            read.facts.named(readings[0][1])
        else:
            if readings and not number_unfilled:
                # These headers are present. Ambiguous values cannot establish the part or the unique plan identifier.
                if field in {"控制计划编号", "零件号", "零件名称"}:
                    open_fields.append(f"{field}（多处写有不同内容），无法确定本次对应的值")
                for _, place in readings:
                    read.facts.named(place)
                continue
            missing.append(f"{field}（所填内容视为未填）" if number_unfilled else field)
            area = tuple(src for _, place in readings for src in read.anchor(place)) if readings else field_area
            compared: tuple[tuple[EvidenceSource, ...], ...] = ()
            if same_as_part:
                shown = f"“控制计划编号”填“{_said(raw_part, 20)}”，与“零件号”格所填相同"
                # The part-number cells compared against are shown too, not only the plan number.
                compared = (_anchors(read, [place for _, place in observed["零件号"] if str(place) not in shared]),)
            elif placeholder:
                shown = f"“控制计划编号”填“{_said(fills[0], 12)}”"
            else:
                shown = f"表头没有“{field}”的独立填写格" if is_pdf else f"表头没有“{field}”栏"
            wanted = (
                "表头设“控制计划编号”栏，填写能唯一定位本份计划的编号；“/”“N/A”“—”、与零件号相同或只在页眉文件名中出现的，均视为未填"
                if field == "控制计划编号"
                else f"表头设“{field}”栏"
                if field == "受控日期/创建日期/修订日期"
                else f"表头设“{field}”栏并填写"
            )
            header_points.append(_observed(CP6_NUMBER_QUOTE if number_unfilled else CP6_HEADER_QUOTE, f"header:{field}", wanted, shown, area, *compared))
            if readings:
                read.facts.named(readings[0][1])
    # The severity follows the missing field cells only; any empty content alone is “重要”.
    severity = "致命" if len(missing) >= 3 else "重要"
    header_problems = []
    if missing:
        header_problems.append(f"独立表头字段未见以登记标签命名的字段格或视为未填：{'、'.join(missing)}（{len(missing)}项）")
    if empty:
        header_problems.append(f"表头字段未读到有效内容：{'、'.join(empty)}")
    header_complete = bool(header_points) and all(point is not None for point in header_points)
    history = read._history(scope)
    history_state: bool | None = None if history.state == "unread" else history.state not in {"absent", "empty"}
    history_reason = (
        "控制计划未读出带日期的变更履历记录" if history.state == "empty" else "控制计划工作表名和单元格中均未见" + "、".join(f"“{token}”" for token in _HISTORY if _cjk(token)) + "字样，未读到变更履历"
    ) + "；表头日期不能替代最后一条变更日期，第4项不满足"
    history_point: Violated | None = None
    if history_state is False:
        history_areas = [checked_text_range(read, Sheet(scope, ws), 1, 1, ws.max_row, ws.max_column) for ws in scope.workbook.worksheets]
        # “empty”: a revision-log title or header was found, but no dated record was recognised under it.
        titles = "、".join(f"“{token}”" for token in _HISTORY if _cjk(token))
        shown = "变更履历中没有写日期的记录" if history.state == "empty" else f"没有{titles}"
        if history_areas and all(area is not None for area in history_areas):
            history_point = _observed(
                CP6_HISTORY_QUOTE, "change-history", "附变更履历，最后一条记录写明日期，且不早于图纸文件中的日期", shown, tuple(area for area in history_areas if area is not None)
            )
        else:
            history_state = None
            history_reason = "变更履历的搜索区域未读清，无法确认是否有带日期的记录"
    project = unique([pair for sheet, start, end in headers for pair in read._fields(sheet, control_plan.PROJECT_LABELS, start=start, stop=end)])
    baseline = None
    # A missing drawing can be established even when a blank part number prevents date comparison.
    try:
        state, drawing_reason, baseline = drawing_date(raw_part, values.get("零件名称"), project)
        identity = ("PASS" if state is True else "NG" if state is False else "UNABLE", drawing_reason)
    except (ReadAbort, UnreadableOriginal, OSError, RuntimeError) as exc:
        failure = read_failure(exc)
        drawing_reason = "图纸身份或日期核查未完成：" + failure.message
        identity = (failure.status, drawing_reason)
    # Each requirement, in the order the clause states them: (status, reason).
    checks: list[tuple[str, str]] = [("UNABLE", reason) for reason in open_fields]
    if slot_error:
        checks.append((slot_error.status, slot_error.message))
    checks.append(("NG" if header_problems else "PASS", "；".join(header_problems) + f"（严重程度：{severity}）" if header_problems else "表头独立字段齐全"))
    checks.append(("UNABLE" if history_state is None else "PASS" if history_state else "NG", history_reason if history_state is not True else "已核对变更履历"))
    checks.append(identity)
    change_place = ""
    revision_point: Violated | None = None
    revision_failed = False
    if history.latest is not None and baseline is not None:
        change_place = read.facts.named(history.place)
        if history.latest >= baseline:
            checks.append(("PASS", f"控制计划{change_place}最后一条变更日期{history.latest}不早于图纸"))
        else:
            revision_failed = True
            checks.append(("NG", f"控制计划{change_place}最后一条变更日期{history.latest}早于{drawing_reason}，第4项不满足"))
            revision_point = _observed(
                CP6_DATE_QUOTE,
                "revision-date",
                "变更履历最后一条的日期不早于图纸文件中的日期（同日可以）；图纸只列制图和审核日期时，不早于审核日期；同时写有制图、审核和批准日期时，不早于批准日期",
                f"变更履历最后一条日期为{history.latest}，早于图纸日期{baseline}",
                _anchors(read, baseline_places),
                read.anchor(history.place),
            )
    failures = [reason for status, reason in checks if status == "NG"]
    opened = [reason for status, reason in checks if status in {"UNABLE", "ERR"}]
    technical = next((reason for status, reason in checks if status == "ERR"), None)
    if technical is not None and not any(header_points) and history_point is None:
        raise _technical(read, technical)
    if not failures:
        if opened:
            return _undecided(read, "；".join(opened) + "，需人工复核。", key="header-history-drawing", label="控制计划表头、变更履历与图纸")
        return _met(read, f"表头独立字段齐全；{drawing_reason}；控制计划{change_place}最后一条变更日期{history.latest}不早于图纸。")
    # Supplying the correctly identified drawing does not fix independent header or history defects.
    outcomes: list[PointOutcome] = []
    complete = True
    if header_problems:
        located = [point for point in header_points if point is not None]
        outcomes.extend(located)
        if not header_complete:
            outcomes.append(_gap("header-fields", "控制计划表头", "尚未定位全部待核对的表头字段。"))
        complete = complete and header_complete
    if history_state is False:
        outcomes.append(history_point or _gap("change-history", "变更履历", "未能定位完整的履历搜索范围。"))
        complete = complete and history_point is not None and history.state == "absent"
    if identity[0] == "NG":
        peers = _peers(read)
        outcomes.extend(peers or [_gap("drawing-identity", "同批图纸身份", "尚未取得图纸零件身份的原件依据。")])
        complete = complete and bool(peers)
    if revision_point is not None:
        outcomes.append(revision_point)
    elif revision_failed:
        outcomes.append(_gap("revision-date", "变更日期", "未能定位变更履历和图纸中的两个日期。"))
        complete = False
    if opened:
        outcomes.append(_gap("open-checks", "控制计划表头、变更履历与图纸", "；".join(opened) + "，需人工复核。", tuple(dict.fromkeys(slot_gaps))))
        complete = False
    if not complete and not any(isinstance(outcome, Undetermined) for outcome in outcomes):
        outcomes.append(_gap("diagnosis-incomplete", "整改项清单", INCOMPLETE))
    notes = []
    if header_complete:
        notes.append("；".join(header_problems) + f"（严重程度：{severity}）")
    if history_point:
        notes.append(history_reason)
    proof = _proof(read, outcomes, notes)
    if header_complete and len(missing) < 3 and history_state is not False:
        return proof.model_copy(update={"severity": "B", "severity_reason": "；".join(header_problems)[:500]})
    return proof


@contextmanager
def observe_independently(opened: list[str]):
    """An unavailable fact in one input is not an outcome for the other inputs."""
    try:
        yield
    except ReadAbort as stop:
        if stop.decision != Decision.UNABLE:
            raise
        opened.append(stop.message.removesuffix("，需人工复核。").rstrip("。"))


def _operation_name(text: str) -> str:
    """A separate step number is not part of an operation's name. Keep machine and variant qualifiers."""
    return re.sub(r"^\s*(?:\d+(?:[.-]\d+)*[.、]\s*|\d+(?:[.-]\d+)+\s+)(?=[一-鿿])", "", text)


def _operation_matches(required: str, written: str) -> bool:
    """Compare complete operation names. A bilingual caption or equipment code may extend a bare name."""
    if required == written:
        return True
    for short, long in ((required, written), (written, required)):
        if not short or long.startswith(("不", "未", "非", "取消", "停止", "without", "no", "except")):
            continue
        if any(long == prefix + short for prefix in ("高压", "低压", "手工", "人工", "自动")):
            return True
        if not re.fullmatch(r"[一-鿿]+", short):
            continue
        # Keep both directions qualified when they name different machines, variants or processes.
        if re.fullmatch(rf"(?:[a-z]{{2,}}|[a-z]+\d+)?{short}(?:\([#a-z\d./-]*\d[#a-z\d./-]*\))?(?:\d+#)?", long):
            return True
    return False


def _process_description(row: PlanRow, name: str, description: str) -> bool:
    """PGQP1 may state the operation itself in a description reproduced by the plan's analysis."""
    spec = _fold(row.text(SPECIFICATION))
    if not row.operation or not spec or not description.startswith(spec):
        return False
    if name in spec and not re.search(r"不|未|非|取消|停止|without|not", spec):
        return True
    # A separately named test with the same full specification identifies the work being performed.
    return spec == description and _spec_like(spec) and any(spec.startswith(feature + "(") for role in NAMES if (feature := _fold(row.text(role))))


def _process_candidate(row: PlanRow, name: str, description: str) -> bool:
    """Locate a possible abbreviation. A fragment cannot prove that a process was carried out."""
    operation = _fold(row.operation)
    if not operation or operation.startswith(("不", "未", "非", "取消", "停止", "without", "not")):
        return False
    # A qualified process can name an action and describe a second action in
    # the same row. The plan may split them or use a different material name.
    action = re.sub(r"^[a-z0-9-]+|\([^()]*\)$", "", name)
    instruction = re.split(r"[,;。]", description)[0].partition("进行")[2]
    if len(action) >= 2 and action in operation and (action in description or len(instruction) >= 2 and instruction[:2] in operation):
        return True
    if len(instruction) >= 4 and operation.endswith(instruction[-2:]):
        return True
    # A process description can name equipment and a separate inspected
    # characteristic. Both must occur under the very same operation.
    equipment = re.split("检验|检测|检查", operation, 1)
    if len(equipment) == 2 and len(equipment[0]) >= 2 and equipment[0] in description:
        return any(len(term) >= 2 and term in description for term in (_fold(row.cells.get(role)) for role in NAMES))
    return False


def operation_coverage(read: PlanFacts, selection: PlanCounterparts) -> ClauseProof:
    scope = read.scope
    found, missing, notes, opened = read.sources_by_identity(COUNTERPARTS, required=selection.required, tables={_PGQP1: "PGQP1"})
    batch_requirement = "同批次提交与当前零件号一致的过程流程图、PFMEA、采购件质量计划三类独立文件"
    if missing and not found:
        extra = "；另" + "；".join(opened) + "，需人工复核" if opened else ""
        return _failed(
            read,
            "；".join(missing) + "，请补充缺项文件后复审" + extra + "。",
            [],
            complete=not opened,
            key="peer-files",
            requirement=batch_requirement,
        )
    if opened and not found:
        return _undecided(read, "；".join(opened) + "，需人工复核。", key="counterparts", label="过程流程图、PFMEA与PGQP1")
    plan_rows = read.plan(scope)
    operations = {(row.operation, row.step): row for row in plan_rows if row.operation}

    def phrases(value: str) -> list[str]:
        return [phrase for phrase in re.split(r"[，,；;、]", _fold(_operation_name(value))) if phrase]

    names_in_plan = [(phrase, row) for (name, _), row in operations.items() for phrase in phrases(name)]
    by_operation: dict[tuple[str, str], list[tuple[str, str, tuple[EvidenceSource, ...]]]] = {}
    gaps = []
    gap_points: list[Violated | None] = []
    candidates: list[Undetermined] = []
    confirmed: list[Met] = []
    operation_area = None

    def check(label, step, place, description="", description_place=None, *, number="", number_place=None):
        nonlocal operation_area
        # A short name of the same operation matches either way ("高压清洗" / "清洗"); two different words do not.
        # Compare the performed operation, not text in a negation or an unrelated sentence.
        key = _fold(_operation_name(step))

        def matches(phrase):
            return key == phrase or (not phrase.startswith(("不", "未", "非", "取消", "停止", "without", "not")) and _operation_matches(key, phrase.removeprefix("仅")))

        # Prefer an exact name. A step number can distinguish two matching names, never substitute for one.
        options = [(phrase, row) for phrase, row in names_in_plan if matches(phrase)]
        if options:
            phrase, covered = max(options, key=lambda match: (match[0] == key, bool(number) and compact(match[1].step) == number))
            source = _anchors(read, (place, number_place) if number_place is not None and len(options) > 1 else (place,))
            target = _cells(read, covered.sheet, [(r, covered.columns[key]) for r in covered.operation_rows or (covered.row,) for key in ("CP工序号", "工序名称") if key in covered.columns])
            if source and target:
                by_operation.setdefault((phrase, covered.step), []).append((key, f"operation:{label}:{place}", (*source, *target)))
            else:
                opened.append(f"{label}的工序“{step}”未能同时定位两份原件的对应行")
            return
        # A name that holds a list separator, starts with a negating character or with "仅" (stripped from the plan's phrases only)
        # is never compared as one item: nothing can be said of the plan.
        comparable = not re.search(r"[，,；;、]", key) and not key.startswith(("仅", "不", "未", "非", "取消", "停止", "without", "not"))
        if step:
            if not comparable:
                opened.append(f"{label}的工序名称“{' '.join(step.split())}”未能按单个工序比对")
                return
            if any(matches(phrase) for row in plan_rows for name in row.candidates for phrase in phrases(name)):
                opened.append(f"{label}的工序“{step}”在控制计划中有名称，尚不能确认特性归属")
                return
            if description and description_place:
                for row in plan_rows:
                    if _process_description(row, key, _fold(description)):
                        read.anchor(place)
                        read.anchor(description_place)
                        read.at(row, "工序名称", *NAMES, SPECIFICATION)
                        notes.append(f"{label}“{step}”按同一工艺描述核对到{row.where}")
                        return
                nearby = [row for row in plan_rows if _process_candidate(row, key, _fold(description))]
                if nearby:
                    sites = (*_anchors(read, (place, description_place)), *read.windows(nearby, "工序名称", *NAMES))
                    reason = f"{label}“{_said(step)}”与控制计划工序“{'、'.join(dict.fromkeys(_said(row.operation) for row in nearby))}”有部分对应，需核实对象、工序和分析范围。"
                    candidates.append(_gap(f"operation:{label}:{place}", "工艺描述与对应工序", reason, sites))
                    return
                if any(_fold(row.text(SPECIFICATION)).startswith(key) for row in plan_rows):
                    opened.append(f"{label}“{step}”在控制计划规格中有对应文字，尚不能确认工序归属及分析")
                    return
            # A number and a shared action only locate possible abbreviations. They
            # cannot prove that a different material or variant belongs to that step.
            action = re.sub(r"\([^()]*\)$", "", key)
            possible = [
                row
                for (name, code), row in operations.items()
                if number and compact(code) == number and len(action) >= 2 and (re.sub(r"\([^()]*\)$", "", _fold(name)).endswith(action[-2:]) or _fold(name).startswith(action))
            ]
            if possible:
                witnesses = _anchors(read, (place, number_place) if number_place else (place,))
                reason = f"{label}“{_said(step)}”与控制计划工序{number}“{'、'.join(_said(row.operation) for row in possible)}”名称不同，需核实对象和工序是否一致。"
                candidates.append(_gap(f"operation:{label}:{place}", "工序简称与适用范围", reason, (*witnesses, *read.windows(possible, "CP工序号", "工序名称"))))
                return
            gaps.append(f"{label}“{' '.join(step.split())}”")
            if operation_area is None:
                operation_area = read.windows(plan_rows, "工序名称")
            written = " ".join(step.split())
            document = "PGQP1" if label == "PGQP1工艺" else label
            noun = "工艺" if label == "PGQP1工艺" else "工序"
            wanted = f"在控制计划“工序名称/操作描述”中列出并分析{document}的{noun}“{written}”（可用简称，不能用另一道工序代替）"
            quote = CP7_QUOTES[label]
            gap_points.append(_observed(quote, f"operation:{label}:{place}", wanted, f"控制计划{PLAN_ROWS_READ}中，“工序名称/操作描述”没有“{written}”", read.anchor(place), operation_area))

    def steps(sheet, section, column):
        """Rows of `column` that are operations: those numbered left of it, when the original numbers its operations.

        A PFMEA lists functions and characteristics in the same column under each numbered operation; signature rows
        below a flow chart are no operation either.
        """
        rows = [row for row in section.rows(column) if row.value(column)]
        name_col = section.column(column).header_col

        numbers = {}
        for row in rows:
            for col in range(1, name_col):
                value = compact(sheet.cell(row.row_index, col).value())
                if re.fullmatch(r"\d{1,4}(?:[-.]\d{1,3})?", value):
                    numbers[row.row_index] = value, Place.of("", sheet, row.row_index, col)
                    break
        if numbers:
            rows = [row for row in rows if row.row_index in numbers]
        numbered_name = re.compile(r"^(\d+(?:[.-]\d+)*)[.、](?=\s*[一-鿿])")
        inline_numbers = any(numbered_name.match(str(row.value(column)).strip()) for row in rows)
        # A merged step spans multiple failure modes. Check its own source cell once.
        steps_by_row = {}
        for row in rows:
            merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row.row_index, name_col)
            anchor = merged.min_row if merged else row.row_index
            if anchor not in steps_by_row:
                name = str(row.value(column) or "").strip()
                prefix = numbered_name.match(name)
                # An unnumbered caption across the full width of a numbered table
                # groups the steps below it. Each of those steps still needs analysis.
                if inline_numbers and not prefix and merged and merged.min_col == 1 and merged.max_col == sheet.ws.max_column > 1:
                    continue
                number, number_place = numbers.get(row.row_index, (prefix[1] if prefix else "", None))
                steps_by_row[anchor] = (name, Place.of(f"{sheet.title}:{anchor}", sheet, anchor, name_col), number, number_place)
        return list(steps_by_row.values())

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
                for step, place, number, number_place in steps(sheet, read.section(sheet, section_name), role):
                    check(label, step, place, number=number, number_place=number_place)
    if _PGQP1 in found:
        with observe_independently(opened), read.reading(found[_PGQP1], pgqp1.PDF_SPECS, tuple(sheet.canonical_name for sheet in pgqp1.DOCUMENT[0])):
            for sheet, section in read.pg_sections(scope, found[_PGQP1], "U08关键工序区"):
                for row in read.pg_process_rows(sheet, section):
                    name, description = "U08PGQP1工艺", "U08PGQP1工艺描述"
                    check(
                        "PGQP1工艺",
                        str(row.value(name) or "").strip(),
                        Place.of(f"{sheet.title}:{row.row_index}", sheet, row.row_index, row.columns[name].header_col),
                        str(row.value(description) or "").strip(),
                        Place.of(f"{sheet.title}:{row.row_index}", sheet, row.row_index, row.columns[description].header_col),
                    )
    # One abbreviation cannot stand for two distinct operations. A list names each operation separately.
    for (phrase, _), references in by_operation.items():
        names = {name for name, _, _ in references}
        for name, point_id, witnesses in references:
            if any(not _operation_matches(name, other) for other in names):
                reason = f"控制计划“{phrase}”可能对应多道不同工序，需核实是否覆盖“{name}”。"
                candidates.append(_gap(point_id, "工序简称与适用范围", reason, witnesses))
            else:
                confirmed.append(Met(point_id=point_id, witnesses=witnesses))
    opened.extend(gap for item in found.values() if (gap := read.facts.coverage_gap(item)))
    if read.facts.limitation and gaps:
        opened.append(read.facts.limitation)
        gaps.clear()
        gap_points.clear()
    note = f"（{'；'.join(notes)}）" if notes else ""
    if opened:
        candidates.append(_gap("counterparts", "过程流程图、PFMEA与PGQP1", "；".join(opened) + "，需人工复核。"))

    def absent() -> list[str]:
        unread = list(dict.fromkeys(gaps))
        return [f"{ABSENT_OPERATIONS}：{'、'.join(unread[:20])}{'等' if len(unread) > 20 else ''}"] if unread else []

    if missing:
        extra = "".join(f"；另{part}" for part in absent())
        extra += f"；另{'；'.join(opened)}，需人工复核" if opened else ""
        proof = _failed(
            read,
            "；".join(missing) + "，请补充缺项文件后复审" + extra + note + "。",
            gap_points,
            key="peer-files",
            requirement=batch_requirement,
            extra=candidates,
        )
    elif gaps:
        tail = "；另" + "；".join(opened) + "，需人工复核" if opened else ""
        # Only the rows read.plan returns were searched (PLAN_ROWS_READ): the diagnosis is never complete.
        proof = _failed(read, "；另".join(absent()) + f"{tail}{note}。", gap_points, extra=candidates, key="operations", requirement="控制计划列出并分析过程流程图、PFMEA、PGQP1的全部工序")
    elif candidates:
        proof = _proof(read, candidates)
    else:
        sources = "过程流程图、PFMEA" + ("、PGQP1" if _PGQP1 in found else "")
        proof = _met(read, f"{sources}的全部工序都在控制计划工序名称/操作描述列出现{note}。")
    return with_confirmed(proof, confirmed)


def _compound_spec(value: str, requested: str) -> bool:
    """The complete ordered set of named limits must occupy its own statement."""
    text = _fold(value)
    if not text.startswith(requested):
        return False
    rest = text[len(requested) :]
    return not rest or bool(re.fullmatch(r"[。.;][^\d]*", rest))


def _feature_name(value: str, name: str) -> bool:
    """An appended unit locates the row. It does not supply the comparison value."""
    plain = re.sub(r"(?:℃|°C|\s+(?:h|min|s|mm|MPa))$", "", value.strip(), flags=re.I)
    return _independent_name(name) in {_independent_name(value), _independent_name(plain)}


def _unconfirmed_pair(read: PlanFacts, rows: list[PlanRow], key: str, name: str, spec: str, sources: tuple[EvidenceSource, ...]) -> Undetermined:
    """A visible mismatch rules out that row alone. An absence needs a complete search."""
    wanted = _independent_name(name, spec)
    candidates = []
    if wanted:
        for row in rows:
            values = [read.spanned(row, role) for role in CHARACTERISTIC_FIELDS]
            if any(_independent_name(value, spec) == wanted for value in values) or _shared_description(values, spec):
                candidates.append(row)
    nearby = read.windows(candidates, *CHARACTERISTIC_FIELDS)
    reason = "未能完整核实控制计划中的特性名称和规格，不能确认缺项。"
    if nearby:
        specs = dict.fromkeys(_said(read.spanned(row, SPECIFICATION)) for row in candidates)
        if all(specs):
            reason = f"控制计划候选行的规格为“{'”、“'.join(specs)}”。" + reason
    return _gap(key, "控制计划对应行", f"核对“{_feature(name, spec)}”。{reason}", (*sources, *nearby))


def feature_coverage(read: PlanFacts, selection: PlanCounterparts) -> ClauseProof:
    scope = read.scope
    # 修订 6: without a purchased-part quality plan, or with one that has no PGQP1 table, this clause fails as well;
    # that missing document is counted once for the package, not again here.
    found, missing, notes, opened = read.sources_by_identity(
        COUNTERPARTS, required=selection.required, tables={_PGQP1: "PGQP1"}, table_quote="交了采购件质量计划、但其中没有 PGQP1 表的，本条同样判不通过"
    )
    if not found:
        if missing:
            return _failed(read, "；".join(missing), [], complete=not opened, key="peer-files", requirement="同批次提交同零件号的过程流程图、PFMEA、采购件质量计划三类独立文件")
        return _undecided(read, "；".join(opened) + "，需人工复核。", key="counterparts", label="过程流程图、PFMEA与PGQP1")
    rows = read.plan(scope)
    gaps, differ = [], []
    gap_points: list[Violated | None] = []
    mismatch_points: list[Violated | None] = []
    unresolved: list[Undetermined] = []
    confirmed: list[Met] = []
    target_area = None

    def unpaired(name, note, witnesses, *, source, spec, observation, basis="特性名和公差值都相同"):
        nonlocal target_area
        written = _feature(name, spec)
        if observation is None or not _independent_name(name, spec):
            opened.append(f"{source}“{written}”的工序或特性名尚未核实，无法确认控制计划缺项")
            return
        if target_area is None:
            target_area = read.windows(rows, *CHARACTERISTIC_FIELDS, "工序名称", require_readable=True)
        if not target_area or read.facts.limitation:
            unresolved.append(_unconfirmed_pair(read, rows, occurrence(f"pair:{name}", witnesses), name, spec, witnesses))
            return
        gaps.append(note)
        kind = "重要特性" if source == "PGQP1" else "标识的特性"
        requirement = f"在控制计划“产品”“过程”或“产品/过程规格/公差”列写明{source}{kind}“{written}”并分析" + (f"（{basis}）" if basis else "")
        gap_points.append(_observed(CP8_UNPAIRED_QUOTE, occurrence(f"pair:{name}", witnesses), requirement, observation, witnesses, target_area))

    def different(name, note, witnesses, matched, *, source, mark, observation):
        differ.append(note)
        requirement = f"控制计划对应行的特殊特性标识写成与{source}相同的“{mark}”（按写法逐字一致）"
        mismatch_points.append(_observed(CP8_MARK_QUOTE, occurrence(f"mark:{name}", witnesses), requirement, observation, witnesses, read.windows(matched, "CP特殊特性")))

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

    def pair(source, where, name, spec, mark, operation="", *, witnesses=(), listed=False):
        folded = _fold(name)
        if not _independent_name(name, spec) or folded.rstrip(".") in {"编号no", "no", "序号"}:
            # A symbol or a bare dimension cannot identify a feature, but its mark still needs an answer.
            if mark or spec:
                reason = f"{source}{where}“{_said(name)}”未能确定独立特性名，无法配对。"
                unresolved.append(_gap(occurrence(f"pair:{name}", witnesses), "被标识特性与控制计划的配对", reason, witnesses))
            return

        def pending(nearby, reason):
            selected = read.windows(nearby, "工序名称", *CHARACTERISTIC_FIELDS, "CP特殊特性")
            message = f"{source}{where}“{_said(name)}”{reason}，需核实。"
            unresolved.append(_gap(occurrence(f"pair:{name}", witnesses), "被标识特性与控制计划的配对", message, (*witnesses, *selected)))

        if source == "过程流程图" and not spec and re.search(r"详见|参见|抽检|全检|抽样检验", folded):
            # A reference or inspection instruction does not supply an independent
            # acceptance criterion. Its entire sentence is not the characteristic's name.
            stem = re.split(r"[:：]|详见|参见|抽检|全检|抽样检验", folded)[0]
            subject = stem.partition("性")[0] if "性" in stem else stem
            nearby = [row for row in rows if len(subject) >= 2 and any(_fold(read.spanned(row, role)).startswith(subject) for role in CHARACTERISTIC_FIELDS)]
            if nearby:
                pending(nearby, "含引用或检验说明，不能把整句作为特性名排除对应行，尚需核对验收要求和工序")
                return

        if source == "过程流程图" and re.search(r"不得|必须|[<>≤≥].+:", folded):
            # A requirement sentence can name several conditions and may be spread over
            # different rows. A fragment locates candidates, never a complete pair.
            terms = [_fold(t) for t in re.split(r"不得|必须|[<>＜＞≤≥：:]|控制在|\s+", name)]
            nearby = [
                row
                for row in rows
                if not row.operation or _fold(row.operation) == _fold(operation)
                if any(len(term) >= 3 and _cjk(term) and term in _fold(row.text(*CHARACTERISTIC_FIELDS)) for term in terms)
            ]
            if nearby:
                pending(nearby, "在控制计划中有部分对应文字，尚不能确认全部条件、工序与标识是否一致")
                return

        compound = source == "过程流程图" and len(re.findall(r"[一-鿿]+\d+(?:\.\d+)?[-~～±]\d", folded)) > 1
        if compound:
            matched = [row for row in rows if any(_compound_spec(read.spanned(row, col), folded) for col in CHARACTERISTIC_FIELDS)]
            spec = ""
        elif _spec_like(spec):
            matches = [(row, feature_match(row, name, spec)) for row in rows]
            matched = [row for row, match in matches if match is True]
            if not matched and any(match is None for _, match in matches):
                unresolved.append(_unconfirmed_pair(read, rows, occurrence(f"pair:{name}", witnesses), name, spec, witnesses))
                return
        else:
            named = [row for row in rows if any(_feature_name(read.spanned(row, col), name) for col in CHARACTERISTIC_FIELDS)]
            if not named:
                unpaired(
                    name,
                    f"{source}{where}“{name} {spec}”（控制计划产品、过程、规格栏未见同名特性）",
                    witnesses,
                    source=source,
                    spec=spec,
                    observation=f"控制计划产品、过程、规格栏中没有“{_said(name)}”",
                    # Only the flow chart's witnesses hold the source's operation cell; elsewhere the clause's own words suffice.
                    basis=QUALITATIVE_BASIS if source == "过程流程图" else None,
                )
                return
            if not (spec and operation and mark and _fold(spec) != _fold(name)):
                if listed:
                    pending(named, "在控制计划中有同名候选，但原表未给出独立公差或文字验收要求，不能仅凭名称和标识配对")
                else:
                    opened.append(f"{source}{where}“{name}”的文字验收要求、工序或标识尚未读全，不能仅凭名称配对")
                return
            same = same_row(name, spec)
            matched = [row for row in same if _fold(row.operation) == _fold(operation)]
            if not matched and any(not row.operation and _fold(operation) in {_fold(c) for c in row.candidates} for row in same):
                # A same-name row between operations may belong to this one: the gap stays, but nothing is said of the rows.
                pending(same, f"同名同要求的行位于工序之间，未能确定是否属于“{' '.join(operation.split())}”工序")
                return
        if matched and (listed or compound):
            same_operation = [row for row in matched if operation and _fold(row.operation) == _fold(operation)]
            if not same_operation:
                pending(matched, "有同名同规格候选，但工序归属不一致或未确认")
                return
            matched = same_operation
        if not matched:
            if compound:
                unpaired(name, f"{source}{where}“{name}”", witnesses, source=source, spec="", observation=f"控制计划未见完整复合规格“{_said(name, None)}”")
                return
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
            read.at(witness, *CHARACTERISTIC_FIELDS, "CP特殊特性", "工序名称")
        if mark is None:
            return
        # A pair whose marks differ is not consistent: the control plan must mark it as the source does.
        agreement = same_unique((row.cells.get("CP特殊特性") for row in matched), (mark,), key=_marks)
        if agreement is None:
            opened.append(f"{source}{where}同名同规格对应多行且标识不同，不能用标识反选配对行")
            return
        if agreement is True:
            selected = read.windows(matched, "工序名称", *CHARACTERISTIC_FIELDS, "CP特殊特性")
            if witnesses and selected:
                confirmed.append(Met(point_id=occurrence(f"pair:{name}", witnesses), witnesses=(*witnesses, *selected)))
            else:
                opened.append(f"{source}{where}“{_said(name)}”未能同时定位两份原件的对应行")
        else:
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

    if _PFD in found:
        flow = found[_PFD]
        flow_pdf = str(flow.file_url).lower().endswith(".pdf")
        with observe_independently(opened), read.reading(flow, flowchart_counterpart.PDF_SPECS, tuple(sheet.canonical_name for sheet in flowchart_counterpart.DOCUMENT[0])):
            for sheet in read.counterpart_sheets(scope, "U08流程图", "过程流程图"):
                section = read.section(sheet, "U08流程区")
                # Some charts put a separate symbol before each of the product and process columns.
                # A symbol in one lane cannot classify the neighbouring lane.
                marker = scope.optional_column(section.resolved, "U08流程特殊特性")
                columns = {column: section.column(column).header_col for column in ("U08流程产品特性", "U08流程过程特性") if scope.optional_column(section.resolved, column) is not None}
                markers = {name: col - 1 for name, col in columns.items() if col > 1 and compact(sheet.cell(section.resolved.header_row, col - 1).value()) == "特性符号"}
                # The last line of a wrapped “特性 / 符号” heading can match the shared “符号” alias.
                if marker and marker.header_col in markers.values():
                    marker = None
                if markers and (len(markers) != len(columns) or marker):
                    opened.append("过程流程图的产品特性和过程特性未能唯一确定对应的标识列")
                    continue
                if not markers and marker is None:
                    symbols = read.symbol_marks(flow, sheet, section)
                    if not symbols:
                        opened.append(f"过程流程图“{sheet.title}”表头未定位到登记写法的特殊特性列，也未读到有图例说明的特性符号（特性标识可能是图形），检查程序未能确认其中被标识的特性")
                        continue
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
                seen = set()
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
                    shared = str(row.value("U08流程特殊特性") or "").strip() if marker else ""
                    if compact(shared) not in _PLACEHOLDERS and not any(_without_documents(str(row.value(name) or "").strip()) for name in names):
                        opened.append(f"过程流程图第{row.row_index}行未读到被标识的特性名，无法配对")
                    for name in names:
                        mark_col = marker.header_col if marker else markers[name]
                        mark = shared if marker else str(sheet.cell(row.row_index, mark_col).value() or "").strip()
                        if compact(mark) in _PLACEHOLDERS:
                            continue
                        # Merges can span a different number of rows in each lane. Use the
                        # physical origins of all three operands to identify a single obligation.
                        origins: list[tuple[int, int]] = []
                        for index in (row.columns[name].header_col, mark_col, row.columns["U08过程描述"].header_col):
                            merged = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row.row_index, index)
                            origins.append((merged.min_row, merged.min_col) if merged else (row.row_index, index))
                        if tuple(origins) in seen or origins[0] == origins[1]:
                            continue
                        seen.add(tuple(origins))
                        if flow_pdf and (len(mark) > 8 or re.search(r"[一-鿿]{3,}", mark)):
                            opened.append(f"过程流程图第{row.row_index}行标识栏混入其他文字，无法确认特性符号")
                            continue
                        items = flow_features(str(row.value(name) or ""))
                        if not items and not marker:
                            opened.append(f"过程流程图第{row.row_index}行标识栏对应的特性名未能读清")
                        if not items:
                            continue
                        read.cite(sheet, *origins[0])
                        used_cols = [c for _, c in origins]
                        witnesses = (
                            _cells(read, sheet, origins)
                            if flow_pdf or any(r != row.row_index for r, _ in origins)
                            else read.window(sheet, row.row_index, min(used_cols), row.row_index, max(used_cols))
                        )
                        for item in items:
                            pair(
                                "过程流程图",
                                f"第{row.row_index}行",
                                item.name,
                                item.specification,
                                mark,
                                row.value("U08过程描述"),
                                witnesses=witnesses,
                                listed=len(items) > 1,
                            )
    operations = [_key(_operation_name(row.operation)) for row in rows if len(row.operation) >= 2]

    def is_operation(name):
        key = _key(_operation_name(name))
        return bool(key) and any(key == operation or (len(key) >= 4 and (key in operation or operation in key)) for operation in operations)

    if _PFMEA in found:
        fmea = found[_PFMEA]
        fmea_pdf = str(fmea.file_url).lower().endswith(".pdf")
        with observe_independently(opened), read.reading(fmea, pfmea_counterpart.PDF_SPECS, tuple(sheet.canonical_name for sheet in pfmea_counterpart.DOCUMENT[0])):
            for sheet in read.counterpart_sheets(scope, "U08PFMEA", "PFMEA"):
                section = read.section(sheet, "U08PFMEA区")
                column = section.column("U08PFMEA工序")
                _height, width = sheet_extent(sheet)
                combined = compact(read.heading_at(section, "U08PFMEA工序")) == "过程功能要求"
                if combined and column.header_col < width:
                    combined = "失效模式" in compact(sheet.cell(section.resolved.header_row, column.header_col + 1).value())
                classes = section.column("U08PFMEA分类").header_col
                classified = [row for row in section.rows("U08PFMEA分类") if compact(str(row.value("U08PFMEA分类") or "").strip()) not in _PLACEHOLDERS]
                if combined and classified:
                    # Here the left column describes the operation. Neither it nor a failure mode
                    # is evidence of the separate characteristic that this classification refers to.
                    for row in classified:
                        read.cite(sheet, row.row_index, classes)
                    opened.append(f"PFMEA有{len(classified)}行标了级别，过程功能要求和失效模式未单列对应的特性名及公差，需按原件核实")
                    continue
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
                        witnesses=_cells(read, sheet, [(row.row_index, col) for col in sorted({column.header_col, column.header_col + int(bool(right)), classes})])
                        if fmea_pdf
                        else read.window(sheet, row.row_index, min(column.header_col, classes), row.row_index, max(column.header_col + int(bool(right)), classes)),
                    )
    if _PGQP1 in found:
        with observe_independently(opened):
            for name, spec, where, op, grade, keys in read.important(scope, found[_PGQP1], opened=opened):
                pair("PGQP1", read.facts.named(where), name, spec, grade or None, op, witnesses=_anchors(read, (where, *keys)))
    opened.extend(gap for item in found.values() if (gap := read.facts.coverage_gap(item)))
    if read.facts.limitation:
        opened.append(read.facts.limitation)
        gaps.clear()
        gap_points.clear()
    note = f"（{'；'.join(notes)}）" if notes else ""
    if opened:
        unresolved.append(_gap("pairing-open", "被标识特性与控制计划的配对", "；".join(dict.fromkeys(opened)) + "，需人工复核。"))
    if missing or gaps or differ:
        parts = list(missing)
        if gaps:
            parts.append(f"以下特性按“特性名＋公差值”在控制计划产品、过程、规格/公差列中配对不上：{'、'.join(gaps[:15])}{'等' if len(gaps) > 15 else ''}")
        if differ:
            parts.append(f"以下特性配对成功但特殊特性标识不一致：{'、'.join(differ[:10])}{'等' if len(differ) > 10 else ''}")
        if opened:
            parts.append("另" + "；".join(dict.fromkeys(opened)) + "，需人工复核")
        complete = not unresolved and len(gap_points) == len(gaps) and len(mismatch_points) == len(differ)
        proof = _failed(
            read,
            "；".join(parts) + note + "。",
            [*gap_points, *mismatch_points],
            complete=complete,
            extra=unresolved,
            key="pairing",
            requirement="控制计划按“特性名＋公差值”写明并分析过程流程图、PFMEA、PGQP1的被标识特性，且特殊特性标识与之一致",
        )
    elif unresolved:
        proof = _proof(read, unresolved, notes)
    else:
        proof = _met(read, f"过程流程图、PFMEA{'、PGQP1' if _PGQP1 in found else ''}的被标识特性都按“特性名＋公差值”在控制计划中配对成功且标识一致{note}。")
    return with_confirmed(proof, confirmed)


def outgoing_inspections(read: PlanFacts, selection: OutgoingInspection) -> ClauseProof:
    scope = read.scope
    plan, why = read.plan_only(scope, table_quote="缺少文件、PGQP1 表或任何尺寸类特性即不通过")
    if plan is None:
        return _failed(
            read,
            why + "，请补充后复审。",
            [],
            complete=True,
            key="peer-files",
            requirement="同批次提交同零件号的《采购件质量计划》独立文件且其中包含 PGQP1 表",
        )
    dimensions = [(name, spec, where, keys) for name, spec, where, _, _, keys in read.important(scope, plan) if _dimension(f"{name} {spec}")]
    if not dimensions:
        return _undecided(read, "PGQP1重要特性清单中没有读出尺寸类特性，不能按空范围通过，需人工复核。", key="dimensions", label="PGQP1尺寸类特性")
    rows = read.plan(scope)

    def outgoing_(name):
        return any(word in compact(name) for word in selection.operations)

    outgoing = [row for row in rows if outgoing_(row.operation)]
    if not outgoing:
        reason = "控制计划中未找到出货检验工序，尚不能核对PGQP1尺寸是否在出货检验中，需人工复核。"
        return _undecided(read, reason, key="outgoing-scope", label="控制计划出货检验工序范围", sources=read.windows(rows, "工序名称"))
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
                        CP9_QUOTE,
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
        return _failed(
            read,
            f"PGQP1读到的{len(dimensions)}项尺寸类特性中，{len(absent)}项在读到的控制计划出货检验工序（{read.at(outgoing[0], '工序名称')}起）行中未见同一行写有该特性名和相同公差：{listed}{extra}。",
            points,
            complete=not differ and not open_ and not read.facts.limitation and not read.facts.coverage_gap(plan),
            key="outgoing",
            requirement="PGQP1表中所有尺寸类特性在控制计划“出货检验”工序行的“产品”“过程”或“产品/过程规格/公差”列中出现并分析",
        )
    if differ or open_:
        text = []
        if differ:
            text.append(f"{len(differ)}项未能确定是否在出货检验工序同一行出现（名称或规格不能完整比对）：{'、'.join(differ[:8])}")
        if open_:
            text.append(f"{'、'.join(open_[:8])}与出货检验相邻、原件没有分隔线的行未能排除对应")
        return _undecided(read, "；".join(text) + "，需人工复核。", key="outgoing-rows", label="PGQP1尺寸类特性与出货检验行")
    if gap := read.facts.coverage_gap(plan):
        return _undecided(read, gap, key="coverage", label="PGQP1原件页面")
    return _met(read, f"PGQP1全部{len(dimensions)}项尺寸类特性都在控制计划出货检验工序的同一行出现。")


# CP:10 reads a period, a material object and per-batch control from the original's own words.
MATERIAL = ("材料", "材质", "material")
TRIAL = ("试验", "test")
PER_BATCH = re.compile(r"每个?批|perbatch|eachbatch|everybatch")
# A negation, condition or example around a keyword is not a definition: such a row is read in full.
QUALIFIED = re.compile(r"不|非|无|免|除|否|若|如|例|参考|暂|待定|未定|取消|停用")
QUALIFIED_EN = re.compile(r"\b(?:no|not|non|except|exclud\w*|if|e\.g)\b")
LIMIT = re.compile(r"(?:不[大小高低]于|不超过|至少|至多|[≤≥<>±])\s*[-+]?\d")
EXCLUDED_TEST = re.compile(r"(?:非|不是|不属于|不含|不要求|无需|不做|取消|免做|排除)(?:型式试验|年度材质检测)(?:[或和及、](?:型式试验|年度材质检测))?")
AUDIT_LABELS: dict[AuditKind, str] = {
    "type_test": "型式试验",
    "annual_material": "年度材质检测",
    "dimension_only_excluded": "仅年度尺寸复核",
    "other": "未定义型式试验或年度确认",
    "other_annual": "年度确认性质未明确",
    "unknown": "项目性质未明确",
}
ANALYSIS_LABELS = ("评价测量技术", "频率", "控制方法")


def _dimension_subjects(*labels: str) -> set[str]:
    """Keep the named object. A generic full-dimension heading has an empty subject, not a wildcard."""
    subjects = set()
    for label in labels:
        title = _fold(label)
        if FULL_DIMENSION.search(title):
            subjects.add(re.sub(rf"(?:{FULL_DIMENSION.pattern})(?:检验|检测|测量|inspection|measurement)?", "", title).strip("()/-,;:、"))
    return subjects - {""} or subjects


def _full_dimension(fields: dict[str, str]) -> bool:
    """Independent of the type-test obligation. A mixed list cannot lend a period to one of its items."""
    text = re.sub(r"(?:不含|不属于|非)型式试验", "", _fold(" ".join(fields.values())))
    return bool(FULL_DIMENSION.search(_fold(fields.get("项目")))) and not (
        any(word in text for word in (*TRIAL, *MATERIAL, "校准", "数据递交", "提交报告")) or re.search(r"不要求|无需|免检|取消|不再|例如|示例", text)
    )


def _excluded_dimension(name: str, text: str) -> bool:
    """Only explicit exclusions establish that a dimension review is outside the type-test obligation."""
    remaining, exclusions = EXCLUDED_TEST.subn("", text)
    return "尺寸" in _fold(name) and bool(exclusions) and not QUALIFIED.search(remaining) and not any(word in remaining for word in (*TRIAL, *MATERIAL))


def _annual_material(fields: dict[str, str]) -> bool:
    """A report or its submission schedule alone establishes no annual test."""
    parts = (part for value in fields.values() for part in re.split(r"[,，;；。并\n]", value))
    activity = "\n".join(part for part in parts if not re.search(r"报告|记录|report", _fold(part)))
    text = _fold(activity)
    return any(t in text for t in MATERIAL) and bool(re.search(r"检测|检验|试验|测试|inspection|test", text)) and calendar_period(activity) == 12


def _execution_period(analysis: dict[str, tuple[str, int, int]], expected: Decimal) -> bool | None:
    """Bare periods in the same analysis row are comparable. Prose, conflicting or unrelated intervals are not."""
    if not expected:
        return None
    observed = set()
    for role, (text, _, _) in analysis.items():
        period = calendar_period(text, bare=True)
        if period is not None:
            observed.add(period)
        elif calendar_period(text) is not None or role == "CP频率" and _fold(text) not in _PLACEHOLDERS:
            return None
    if not observed:
        return False
    if len(observed) != 1 or not all(observed):
        return None
    return observed.pop() <= expected


def _audit_item(fields: dict[str, str]) -> AuditItem | None:
    """A product audit row whose own words settle its kind; None leaves it to the bounded reader.

    Only one plainly named item is settled here: a list of items, a negation, a condition or an example is read in full.
    """
    name = fields.get("项目", "")
    if not name.strip() or re.search(r"[、，,；;]", name):
        return None
    text = "\n".join(fields.values())
    folded = _fold(text)
    source = "内容" if "内容" in fields else "项目"
    trial = any(word in folded for word in TRIAL)
    period = calendar_period(text)
    kind: AuditKind
    if _excluded_dimension(name, folded):
        kind = "dimension_only_excluded" if period == 12 else "other"
    elif _full_dimension(fields):
        kind = "other_annual" if period == 12 else "other"
    elif QUALIFIED.search(LIMIT.sub("", folded)) or QUALIFIED_EN.search(text.casefold()):
        return None
    elif not trial and period is None and LIMIT.search(folded) and not re.search(r"验证|确认|鉴定|型式|资格|qualif|validat", folded):
        # An acceptance limit specifies the result to measure. It does not designate a type test.
        kind = "other"
    elif any(word in folded for word in TYPE_TEST):
        # A bare heading word over a description may name the specific tests there; the reader names them.
        if _fold(name) in TYPE_TEST and "内容" in fields:
            return None
        kind = "type_test"
        source = next(key for key in ("内容", "项目") if key in fields and any(word in _fold(fields[key]) for word in TYPE_TEST))
    elif period == 12 and any(word in folded for word in MATERIAL) and not trial:
        kind = "annual_material" if _annual_material(fields) else "other_annual"
    elif PER_BATCH.search(folded) and not trial and period is None:
        kind = "other"
    else:
        return None
    return AuditItem(kind=kind, name=name, quote=fields[source], source=source, translation=None)


def _audit_kind(item: AuditItem, fields: dict[str, str]) -> AuditKind:
    """A proposed category needs its defining words in this very row, not just a valid quotation."""
    original = "\n".join(fields.values())
    text = _fold(original)
    period = calendar_period(original)
    if item.kind == "dimension_only_excluded":
        return item.kind if period == 12 and _excluded_dimension(item.name, text) else "unknown"
    if QUALIFIED.search(LIMIT.sub("", text)) or QUALIFIED_EN.search(original.casefold()):
        if item.kind == "other" and (period is None and EXCLUDED_TEST.search(text) or re.search(r"比如|例如|示例|举例", text)):
            return "other"
        return "unknown"
    if item.kind == "annual_material":
        return item.kind if period == 12 and _annual_material(fields) else "unknown"
    if item.kind == "type_test":
        return item.kind if any(term in _fold(item.quote) for term in TYPE_TEST) else "unknown"
    if item.kind == "other":
        if period is not None:
            return "other_annual"
        if any(term in text for term in TRIAL) or len(fields) == 1:
            return "unknown"
    return item.kind


class AuditTest(NamedTuple):
    """A product audit item the control plan must name and analyse in one row."""

    name: str
    keys: frozenset[str]
    pg: dict[str, str]
    note: str
    period: Decimal | None
    operands: tuple[Place, ...]
    # False when the reader left the kind open; the item is checked all the same, so its kind decides nothing once covered.
    defined: bool


def audit_tests(read: PlanFacts, selection: AuditTests) -> ClauseProof:
    scope = read.scope
    plan, why = read.plan_only(scope, table_quote="缺少必需文件、PGQP1 表或任何已定义的型式试验即不通过")
    if plan is None:
        return _failed(
            read,
            why + "，请补充后复审。",
            [],
            complete=True,
            key="peer-files",
            requirement="同批次提交同零件号的《采购件质量计划》独立文件且含 PGQP1 表",
        )
    tests: list[AuditTest] = []
    notes: list[str] = []
    unknown: list[str] = []
    dimension_only: list[str] = []
    audit = read._audit_rows(scope, plan)
    gaps: list[Undetermined] = []
    readings: list[list[tuple[AuditItem, AuditKind]] | ReadFailure] = []
    for _, fields, _ in audit:
        item = _audit_item(fields)
        readings.append([] if item is None else [(item, item.kind)])
    pending = [i for i, facts in enumerate(readings) if not facts]
    for i, facts in zip(pending, _read_rows("cp_product_audit_item", [audit[i][1] for i in pending], _AUDIT_PROMPT, AuditReading), strict=True):
        readings[i] = facts if isinstance(facts, ReadFailure) else [(f, _audit_kind(f, audit[i][1])) for f in facts or ()]
    for (where, fields, field_places), facts in zip(audit, readings, strict=True):
        if isinstance(facts, ReadFailure):
            gaps.append(_gap(f"product-test:{where}", f"{where}产品审核项目定义", facts.reason, _anchors(read, field_places), failure=facts))
            continue
        if not facts or any(not n.strip() or not any(n in value for value in fields.values()) for f, _ in facts for n in (f.name, f.translation) if n is not None):
            gaps.append(_gap(f"product-test:{where}", f"{where}产品审核项目定义", "未取得能对应原行的所有项目定义。", _anchors(read, field_places)))
            continue
        for fact, kind in facts:
            note = f"{where}「{fact.name}」{AUDIT_LABELS[kind]}：{fact.quote}"
            if kind in ("type_test", "annual_material", "other_annual", "unknown"):
                names = {n for n in (fact.name, fact.translation) if n is not None}
                # The period may be written beside the name; a row read as several items lends its period to none of them.
                period = calendar_period("\n".join(fields.values()) if len(facts) == 1 else fact.name)
                keys = {_fold(n) for n in names} | ({_fold(n).removeprefix("年度") for n in names} if period else set())
                tests.append(AuditTest(fact.name, frozenset(keys - {""}), fields, note, period, field_places, kind in ("type_test", "annual_material")))
            else:
                if kind == "dimension_only_excluded":
                    dimension_only.append(note)
                notes.append(note)
    rows = read.plan(scope) if tests else []
    covered: dict[int, Met] = {}
    near: dict[int, str] = {}
    # What the nearest row shows, for the supplier: the same fact as `near` without the converted row position.
    shown: dict[int, str] = {}
    frequency_only: dict[int, list[EvidenceSource]] = {}
    undecided: set[int] = set()

    def confirm(i: int, row: PlanRow, cells: dict[str, tuple[str, int, int]]) -> None:
        actual = tuple(dict.fromkeys(read.facts.cite(row.sheet, r, c) for _, r, c in cells.values()))
        summary = f"控制计划{row.where}：" + "；".join(dict.fromkeys(v[0].strip() for v in cells.values()))
        covered[i] = Met(point_id=f"product-test:{i}", witnesses=(*_anchors(read, tests[i].operands), *actual), summary=summary)

    def close(i: int, row: PlanRow, named: dict[str, tuple[str, int, int]], what: str, *, frequency: bool = False) -> None:
        if frequency:
            frequency_only.setdefault(i, []).extend(read.windows([row], *named, *selection.controls))
        near.setdefault(i, f"控制计划{row.where}列出了该项，但{what}")
        # Quote the plan's own cell: the item was found by a part of its name or translation, not by the PGQP1 wording.
        shown.setdefault(i, f"控制计划一行写有“{_said(next(iter(named.values()))[0])}”，但{what}")

    open_rows: list[tuple[int, PlanRow, dict[str, tuple[str, int, int]]]] = []
    for row in rows:
        characteristics = _row_fields(row, selection.features)
        analysis = {role: cell for role, cell in _row_fields(row, selection.controls).items() if _fold(cell[0]) not in _PLACEHOLDERS}
        for i, test in enumerate(tests):
            # One row names the item and writes an analysis (technique, frequency or control); never another row's period or method.
            named = {k: v for k, v in characteristics.items() if any(key in _fold(v[0]) for key in test.keys)}
            if not named or i in covered:
                continue
            if any(re.search(r"不要求|无需|取消|示例|例如|培训|校准|非型式试验", _fold(value)) for value, _, _ in named.values()):
                undecided.add(i)
                close(i, row, named, "有否定、例示或其他用途，未确认是本项试验")
                continue
            if not analysis:
                close(i, row, named, f"同一行{'、'.join(ANALYSIS_LABELS)}空着")
                continue
            if test.period is not None:
                enough = _execution_period(analysis, test.period)
                if enough is not True:
                    period_texts = [value for role, (value, _, _) in analysis.items() if role == "CP频率" or calendar_period(value) is not None]
                    if enough is None and test.period == 12 and any(not PER_BATCH.search(_fold(period)) for period in period_texts):
                        open_rows.append((i, row, {**named, **analysis}))
                        continue
                    if enough is None:
                        undecided.add(i)
                        what = "同行周期无法与PGQP1比较"
                    else:
                        what = "执行间隔长于PGQP1规定" if any(calendar_period(v) for v in period_texts) else "同行未写明执行周期"
                    close(i, row, named, what + (f"（{'、'.join(period_texts)}）" if period_texts else ""), frequency=True)
                    continue
            confirm(i, row, {**named, **analysis})
    open_rows = [(i, row, cells) for i, row, cells in open_rows if i not in covered]
    incomplete = len(covered) < len(tests) and (
        not rows
        or not any(read.plan_column(scope, k) for k in selection.features)
        or not any(read.plan_column(scope, k) for k in selection.controls)
        or any(read.graphic_in_blank(rows, k) for k in (*selection.features, *selection.controls))
        or read.facts.limitation
    )
    sources = [{"PG项目名": tests[i].name, **{"PG原" + k: v for k, v in tests[i].pg.items()}, **_text(cells)} for i, _, cells in open_rows]
    failed_periods: set[int] = set()
    for (i, row, cells), facts in zip(open_rows, _read_rows("cp_test_application", sources, _APPLICATION_PROMPT, ApplicationReading), strict=True):
        if i in covered:
            continue
        if isinstance(facts, ReadFailure):
            failed_periods.add(i)
            sites = (*_anchors(read, tests[i].operands), *_cells(read, row.sheet, [(r, c) for _, r, c in cells.values()]))
            gaps.append(_gap(f"test-frequency:{i}", f"PGQP1「{tests[i].name}」的执行周期", facts.reason, sites, failure=facts))
            near.setdefault(i, f"控制计划{row.where}列出了该项，执行周期尚未核实")
            continue
        applications = [] if facts is None else [f for f in facts if f.source in selection.controls and f.source in cells and f.name == tests[i].name]
        if any(f.kind == "test_period_annual" and calendar_period(f.quote) == 12 and not re.search(r"校准|培训|举例|示例|不必|无需|不再", f.quote) for f in applications):
            confirm(i, row, cells)
        else:
            undecided.add(i)
            close(i, row, cells, "同行未确认该项目每年执行", frequency=True)
    absent: list[str] = []
    points = []
    area = None
    for i, test in enumerate(tests):
        if i in covered:
            notes.append(f"{test.note}{'' if test.defined else '（类别未明确，控制计划同一行已列出并分析）'}；{covered[i].summary}")
            continue
        if i in failed_periods and test.defined and i not in undecided and not incomplete:
            continue
        found = near.get(i, "未在控制计划指定列读到同一行对应的项目及分析")
        if not test.defined:
            gaps.append(_gap(f"product-test:{i}", "产品审核项目类别", f"{test.note}（类别未明确）；{found}", _anchors(read, test.operands)))
        else:
            detail = f"{test.note}；{found}"
            if incomplete or (i in undecided and i not in frequency_only):
                unknown.append(detail)
                continue
            if i in frequency_only:
                original = _anchors(read, test.operands)
                field = f"PGQP1「{test.name}」的执行周期"
                if i in undecided:
                    gaps.append(_gap(f"test-frequency:{i}", field, detail, (*original, *frequency_only[i])))
                else:
                    absent.append(detail)
                    wanted = f"控制计划在“{test.name}”对应行写明执行周期，不稀于PGQP1要求（{_said(' '.join(test.pg.values()), None)}）"
                    points.append(_observed(CP10_PERIOD_QUOTE, f"test-frequency:{i}", wanted, shown[i], original, tuple(frequency_only[i])))
                continue
            absent.append(detail)
            if area is None:
                area = read.windows(rows, *selection.features, *selection.controls)
            wanted = f"在控制计划同一行的“产品”“过程”或“产品/过程规格/公差”列写明PGQP1产品审核要求“{_said(test.name, None)}”，并在评价测量技术、频率或控制方法写明分析"
            seen = shown.get(i, f"控制计划“产品”“过程”“产品/过程规格/公差”列中没有“{_said(test.name)}”")
            points.append(_observed(CP10_QUOTE, f"product-test:{i}", wanted, seen, _anchors(read, test.operands), area))
    if gap := read.facts.coverage_gap(plan):
        unknown.append(gap)
    if unknown:
        gaps.append(_gap("product-tests", "PGQP1产品审核项目", "；".join(unknown)))
    # 修订 6: a PGQP1 that only requires an annual dimension re-check, explicitly not a type test, passes; it is not NA.
    status: Literal["NG", "UNABLE", "PASS", "NA"] = "NG" if absent else "UNABLE" if gaps else "PASS" if tests or dimension_only else "NA"
    detail = "；".join(absent + unknown + notes) + "。"
    if status == "NA":
        return _na(read, "产品审核表未定义本条范围内的型式试验或年度材质检测", (detail,) if notes else ())
    if status == "PASS":
        return _met(read, ("PGQP1只规定年度尺寸复核，且明确不是型式试验或年度材质检测，本条判通过：" if not tests else "") + detail)
    if status == "UNABLE":
        return with_confirmed(_proof(read, gaps, notes), covered.values())
    proof = _failed(
        read,
        detail,
        points,
        complete=not gaps,
        extra=gaps,
        key="product-tests",
        requirement="PGQP1产品审核要求中定义的型式试验在控制计划同一行的“产品”“过程”或“产品/过程规格/公差”列中出现并分析",
    )
    return with_confirmed(proof, covered.values())


def spc_dimensions(read: PlanFacts, selection: SpcDimensions) -> ClauseProof:
    scope = read.scope
    state, reference, listed = read.drawing_inventory(scope, columns=selection.columns)
    if state is False:
        return _failed(read, reference, [], complete=True, key="drawing-files", requirement="同批次提交同项目、同物料编号的图纸独立文件")
    rows = read.plan(scope)
    failures, unopened, examined = [], [], 0
    points = []
    area = None
    for index, feature in enumerate(listed):
        label = f"{feature.place}“{feature.name} {feature.specification}”"
        requirement = _cpk_required(feature.cpk)
        if requirement is False:
            continue
        if requirement is None:
            unopened.append(f"{label}的CPK检验要求“{feature.cpk}”无法确认")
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
                        CP11_QUOTE,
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
                    CP11_FREQUENCY_QUOTE,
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
        return _failed(
            read,
            f"图纸“{reference}”：" + "；".join(failures[:6]) + "。",
            points,
            complete=not unopened and not read.facts.limitation,
            key="drawing-items",
            requirement="图纸中被标为特殊特性且有 CPK 检验要求的每一项尺寸在控制计划中有对应行，且对应行的“频率/频次”写明 SPC 管控",
        )
    if unopened:
        return _undecided(read, "；".join(unopened[:6]) + "，须人工复核。", key="drawing-items", label="图纸CPK特殊尺寸与控制计划对应行")
    return _met(read, f"图纸“{reference}”完整明细中{examined}项有CPK要求的特殊尺寸均有控制计划对应行，其频率/频次写明SPC管控。")


def drawing_feature_rows(read: PlanFacts, selection: DrawingFeatures) -> ClauseProof:
    scope = read.scope
    state, reference, listed = read.drawing_inventory(scope, columns=selection.columns)
    if state is False:
        return _failed(read, reference, [], complete=True, key="drawing-files", requirement="同批次提交同项目、同物料编号的图纸独立文件")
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
                        CP12_QUOTE,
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
        return _failed(
            read,
            f"图纸“{reference}”：" + "；".join(failures[:6]) + "。",
            points,
            complete=not unopened,
            key="drawing-items",
            requirement="图纸中所有被标记为特殊特性的尺寸与要求在控制计划的“产品”“过程”或“产品/过程规格/公差”列中出现并分析",
        )
    if unopened:
        return _undecided(read, "；".join(unopened[:6]) + "，须人工复核。", key="drawing-items", label="图纸特殊特性与控制计划对应行")
    return _met(read, f"图纸“{reference}”完整明细中{examined}项特殊特性均在控制计划同一对应行写明。")


def sampling_plan(read: PlanFacts, selection: SamplingPlan) -> ClauseProof:
    scope = read.scope
    if not read.batch_files(selection.plan):
        return _na(read, "同批次未提交采购件质量计划（PGQP1），本条无比对对象")
    part = read.part_number(scope)
    item, why = read.counterpart(scope, selection.plan, "采购件质量计划（PGQP1）", pgqp1, part, required=False)
    if item is None:
        return _na(read, f"{why}，同批次没有本零件的PGQP1，本条无比对对象")
    with read.reading(item, pgqp1.PDF_SPECS, tuple(sheet.canonical_name for sheet in pgqp1.DOCUMENT[0])):
        if not Table(scope).find_sheets("PGQP1"):
            if gap := read.facts.coverage_gap(item):
                return _undecided(read, gap, key="coverage", label="PGQP1原件页面")
            return _na(read, "同批次采购件质量计划中没有PGQP1表，本条无比对对象")
    open_: list[str] = []
    audit, requirements = [], []
    unbound: list[tuple[EvidenceSource, ...]] = []
    with observe_independently(open_):
        audit = read._audit_rows(scope, item, required=False)
    with observe_independently(open_):
        requirements = read.pgqp1_sampling(scope, item, unbound, optional=bool(audit))
    dimensions = []
    for where, fields, places in audit:
        if not _full_dimension(fields):
            continue
        text = " ".join(fields.values())
        period = calendar_period(text)
        if period:
            subjects = _dimension_subjects(*(_MONTHS.sub("", _fold(fields.get(role))) for role in ("项目", "内容")))
            dimensions.append((where, subjects, text, places, period))
        elif period is not None or _fold(fields.get("周期")) not in _PLACEHOLDERS | {"未规定", "不要求", "无需"}:
            open_.append(f"{where}全尺寸执行周期“{_said(text)}”未能确认")
    unresolved_points = [_gap(occurrence("sampling-heading", sites), "PGQP1重要特性清单", "特性标识和测量方法已定位，尚不能确定该表的抽样容量和频率栏。", sites) for sites in unbound]
    confirmed: list[Met] = []
    specified, supplier = [], []
    if any("f-ne-035" in _fold(r[-1]) for r in requirements):
        with observe_independently(open_):
            supplier = read.supplier_monitoring(scope, part)
    for name, spec, where, spec_place, operands, text in requirements:
        if compact(text) in selection.blanks | {"未规定", "不要求", "无需", "notrequired"}:
            continue
        if "f-ne-035" in _fold(text):
            key = _independent_name(name, spec)
            supplier_matches = [
                (freq, places)
                for feature, tolerance, freq, places in supplier
                if key and _independent_name(feature, tolerance) == key and spec and (spec == tolerance or same_spec_text(spec, tolerance) is True)
            ]
            if len(supplier_matches) == 1 and _fold(supplier_matches[0][0]) not in selection.blanks:
                freq, places = supplier_matches[0]
                specified.append((name, spec, where, spec_place, (*operands, *places), freq, CP13_MONITORING_QUOTE))
            else:
                cited = _anchors(read, (where, spec_place, *operands))
                unresolved_points.append(_gap(occurrence("monitoring", cited), "供应商监控要求", f"“{name} {spec}”所引F-NE-035的同件号、同特性和同规格的供应商监控要求未能唯一核实", cited))
            # A reference alone states no rate. Keep any independent numeric requirement in the process cell.
            every, quantity, _, hours, unit = _sampling(text)
            if not any((every, quantity, hours, unit, calendar_period(text))):
                continue
        specified.append((name, spec, where, spec_place, operands, text, CP13_QUOTE))
    count = len(specified) + len(dimensions)
    pg_gap = read.facts.coverage_gap(item)
    if pg_gap:
        open_.append(pg_gap)
    if open_:
        unresolved_points.append(_gap("coverage", "PGQP1原件页面与检验要求", "；".join(dict.fromkeys(open_))))
    if not count:
        if unresolved_points:
            return _proof(read, unresolved_points)
        return _na(read, "PGQP1未对重要特性规定样本容量或频率，也未规定全尺寸检验周期，本条无判定对象")
    rows = read.plan(scope)
    columns = {id(row.sheet): read.sample_column(row.sheet) for row in rows if row.sheet is not None}
    unpaired: list[str] = []
    failed: list[str] = []
    points: list[Violated | None] = []
    unpaired_points: list[Violated | None] = []
    area = None
    dimension_rows = []
    if dimensions:
        for row in rows:
            subjects = _dimension_subjects(*(read.spanned(row, role) for role in CHARACTERISTIC_FIELDS))
            if subjects:
                dimension_rows.append((row, subjects))
    for where, required_subjects, text, places, period in dimensions:
        label = f"{read.facts.named(where)}“{_said(text)}”"
        matched = [row for row, subjects in dimension_rows if len(required_subjects) == 1 and subjects == required_subjects]
        expected = _anchors(read, places)
        key = occurrence("full-dimension", expected)
        controls = ("评价测量技术", "CP频率", "CP控制方法")
        if not matched:
            if dimension_rows:
                candidates = read.windows([row for row, _ in dimension_rows], *CHARACTERISTIC_FIELDS)
                unresolved_points.append(_gap(key, label, "控制计划列有全尺寸检验，但项目名称不能确定与该项对应，不能借用其他项目的周期。", (*expected, *candidates)))
                continue
            actual = read.windows(rows, *CHARACTERISTIC_FIELDS, require_readable=True)
            if not actual or read.facts.limitation or any(read.graphic_in_blank(rows, role) for role in CHARACTERISTIC_FIELDS):
                unresolved_points.append(_gap(key, label, "控制计划全尺寸检验项目未能完整核实。", expected))
                continue
            observation = "控制计划产品、过程和规格栏中没有全尺寸检验项目"
        else:
            for row in matched:
                read.at(row, *CHARACTERISTIC_FIELDS, *controls)
            # A change-triggered inspection is independent of the scheduled product audit.
            scheduled = [row for row in matched if not re.search(r"变更|换模|首件|换线|开机", read.spanned(row, "CP频率")) or calendar_period(read.spanned(row, "CP频率")) is not None]
            states = {_execution_period(_row_fields(row, controls), period) for row in scheduled}
            if states == {True}:
                actual = read.windows(scheduled, *CHARACTERISTIC_FIELDS, *controls)
                if expected and actual:
                    confirmed.append(Met(point_id=key, witnesses=(*expected, *actual), summary=f"{label}对应的全尺寸检验周期已满足。"))
                continue
            if states != {False} or any(read.graphic_in_blank(scheduled, role) for role in controls):
                candidates = read.windows(scheduled or matched, *CHARACTERISTIC_FIELDS, *controls)
                unresolved_points.append(_gap(key, label, "控制计划全尺寸检验对应行或周期无法确定。", (*expected, *candidates)))
                continue
            actual = read.windows(scheduled, *CHARACTERISTIC_FIELDS, *controls, require_readable=True)
            written = "；".join(_said(read.spanned(row, *controls)) or "空白" for row in scheduled)
            observation = f"控制计划全尺寸检验对应行的测量技术、频率和控制方法写“{written}”，未写明周期或执行间隔更长"
        failed.append(label + "：" + observation)
        dimension_requirement = f"控制计划列明全尺寸检验项目，同行写明不稀于PGQP1要求（{_said(text, None)}）的执行周期"
        points.append(_observed(CP13_PERIOD_QUOTE, key, dimension_requirement, observation, expected, actual))
    for name, spec, where, spec_place, operands, text, quote in specified:
        origin = "PGQP1重要特性清单该行的过程控制要求" if quote == CP13_QUOTE else "PGQP1引用的F-NE-035供应商监控要求"
        label = f"{read.facts.named(where)}“{' '.join((name + ' ' + spec).split())}”（{origin}：{' '.join(text.split())}）"
        full_required, minimum, _cavity, maximum_hours, required_unit = _sampling(text)
        required_months = calendar_period(text)
        if not any((full_required is True, minimum is not None, maximum_hours is not None, required_unit is not None, required_months)):
            expected = _anchors(read, operands)
            # Rows sharing one merged sampling cell are still separate characteristics.
            ident = _anchors(read, (where, spec_place))
            unresolved_points.append(_gap(occurrence("sampling-terms", (*ident, *expected)), "PGQP1过程控制要求", label + "：未能确认规定的容量或频率", (*ident, *expected)))
            continue
        compared = [(row, feature_match(row, name, spec)) for row in rows]
        matched = [row for row, state in compared if state is True]
        if not matched:
            undecided = any(state is None for _, state in compared)
            if not undecided and area is None:
                area = read.windows(rows, *CHARACTERISTIC_FIELDS, require_readable=True)
            identity_sites = _anchors(read, (where, spec_place))
            expected = _anchors(read, operands)
            pair_key = occurrence("sample-pair", (*identity_sites, *expected))
            if undecided or not area or read.facts.limitation:
                unresolved_points.append(_unconfirmed_pair(read, rows, pair_key, name, spec, (*identity_sites, *expected)))
            else:
                unpaired.append(label)
                written = _feature(name, spec)
                numeric = _spec_like(spec)
                basis = "特性名和公差值都相同" if numeric else "特性名和文字验收要求都相同"
                unpaired_points.append(
                    _observed(
                        CP13_UNPAIRED_QUOTE,
                        pair_key,
                        f"控制计划设“{written}”的对应行（{basis}），样本容量和频率等于或严于{origin}（{_said(text, None)}）",
                        _unseen("控制计划中", name, spec) if numeric else f"控制计划中没有特性名和文字验收要求都与“{written}”相同的行",
                        identity_sites,
                        area,
                        # The quoted process control requirement is read from these cells.
                        expected,
                    )
                )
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
                if column is None or compact(size_text) in selection.blanks:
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
            if maximum_hours is not None or required_unit is not None or required_months is not None:
                _, _, _, hours, unit = _sampling(freq_text)
                months = calendar_period(freq_text)
                if required_months == 0:
                    constraints.append((None, "PGQP1检验周期写法不明确"))
                elif compact(freq_text) in selection.blanks:
                    shown[len(constraints)] = f"频率写“{_said(freq_text, 12)}”" if freq_text.strip() else "频率空着"
                    constraints.append((False, "频率缺失"))
                elif required_months is not None and months:
                    shown[len(constraints)] = f"频率写“{_said(freq_text, 12)}”"
                    constraints.append((months <= required_months, f"频率写“{_said(freq_text, 12)}”，间隔长于PGQP1规定"))
                elif maximum_hours is not None and hours is not None:
                    shown[len(constraints)] = f"频率写“{_said(freq_text, 12)}”"
                    constraints.append((hours <= maximum_hours, f"频率写“{_said(freq_text, 12)}”（折合每{hours:g}小时一次），稀于按PGQP1原文折合的每{maximum_hours:g}小时一次"))
                elif unit == required_unit == "批":
                    shown[len(constraints)] = f"频率写“{_said(freq_text, 12)}”"
                    constraints.append((batch_interval(freq_text) <= batch_interval(text), f"频率写“{_said(freq_text, 12)}”，覆盖的批次少于PGQP1要求"))
                elif maximum_hours is None and unit is not None and unit == required_unit:
                    constraints.append((True, ""))
                elif maximum_hours is not None and hours is None and unit == "批":
                    # 修订 6: a plan sampling per batch cannot prove an interval of at most the PGQP1 hours.
                    written = " ".join(freq_text.split())
                    shown[len(constraints)] = f"频率写“{_said(written)}”，未读出以小时计的抽样间隔"
                    constraints.append((False, f"控制计划频率“{written}”不能和{origin}（{_said(text)}）对等，无法证明抽样间隔不超过按PGQP1原文折合的{maximum_hours:g}小时"))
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
        if len(matched) == 1 and unknowns:
            for role, reason, actual in unknowns:
                key = occurrence(f"sampling-open:{role}", (*ident, *expected))
                unresolved_points.append(_gap(key, f"特性「{name} {spec}」的抽样口径", reason, (*ident, *expected, *actual)))
        elif enough is None or unknowns:
            key = occurrence("sampling-open", (*ident, *expected))
            reason = label + "：对应行取值不唯一或不可比。" + "；".join(f"{where_row}{'、'.join(why)}" for state, why, where_row in verdicts if state is not True)
            actual_rows = read.windows(matched, *CHARACTERISTIC_FIELDS, "CP频率")
            unresolved_points.append(_gap(key, "对应行的抽样口径", reason, (*ident, *expected, *actual_rows)))
        if enough is False:
            written = _feature(name, spec)
            required = f"{origin}（{_said(text, None)}）"
            wanted = {
                "whole-inspection": f"“{written}”的对应行按PGQP1要求全检，写明“全检”“100%”或“每件”",
                "sample-size": f"“{written}”的对应行填写样本容量，不小于{required}",
                "interval": f"“{written}”的对应行写明频率，不稀于{required}" + ("，能说明抽样间隔不大于PGQP1规定的间隔" if maximum_hours is not None else ""),
            }
            if len(matched) == 1:
                for role, _reason, actual, observation in rejected:
                    points.append(_observed(quote, occurrence(f"sampling:{role}", (*ident, *expected)), wanted[role], observation, ident, expected, actual))
            else:
                points.append(
                    _observed(
                        quote,
                        occurrence("sampling", (*ident, *expected)),
                        f"“{written}”的对应行样本容量和频率等于或严于{required}",
                        f"控制计划{len(matched)}行“{written}”的抽样都不及PGQP1：" + "；".join(dict.fromkeys(observation for *_, observation in rejected)),
                        ident,
                        expected,
                        *(actual for _, _, actual, _ in rejected),
                    )
                )
            failed.append(label + "：" + "；".join(f"{where_row}{'、'.join(why)}" for _state, why, where_row in verdicts[:3]))
    if unpaired or failed:
        parts = []
        if unpaired:
            parts.append(f"{len(unpaired)}项按“特性名＋公差值”在控制计划中配对不上（按缺项判）：{'、'.join(unpaired[:10])}{'等' if len(unpaired) > 10 else ''}")
        if failed:
            parts.append(f"{len(failed)}项控制计划的样本容量或频率不及PGQP1：{'、'.join(failed[:8])}{'等' if len(failed) > 8 else ''}")
        if unresolved_points:
            parts.append(f"另有{len(unresolved_points)}项需人工复核")
        proof = _failed(
            read,
            f"PGQP1规定样本容量或频率的项目共{count}项，" + "；".join(parts) + "。",
            [*points, *unpaired_points],
            complete=not unresolved_points and not read.facts.limitation,
            key="sampling",
            requirement="控制计划针对 PGQP1 特性的样本容量与抽样频率等于或严于 PGQP1 的规定",
            extra=unresolved_points,
        )
        return with_confirmed(proof, confirmed)
    if unresolved_points:
        return with_confirmed(_proof(read, unresolved_points), confirmed)
    return _met(read, f"PGQP1规定样本容量或频率的{count}个项目，控制计划对应行的样本容量与频率都等于或严于PGQP1。")
