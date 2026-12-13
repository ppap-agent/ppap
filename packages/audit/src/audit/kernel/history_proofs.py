"""UAES sample history. Verify the change table and the completeness of each delivery record."""

import unicodedata
from collections.abc import Iterable

from documents.original import Original, scalar

from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.resources.sample_history import CHANGE, DELIVERY, DIMENSIONS, FIELDS
from audit.checker_lib.uaes.sample_history import HistoryTables, HistoryUnavailable, read_history, sample_date
from audit.checker_lib.uaes.tables import HOLLOW
from audit.clauses import ClauseReadError, PreparedProof
from audit.contracts import EvidenceSource, GroupContextInput
from audit.engine.rule_engine import Decision, ReadAbort
from audit.models import ExcelCell
from audit.proofs import (
    ClauseProof,
    DeliveryRecord,
    FormColumns,
    Met,
    NotApplicable,
    PointOutcome,
    ReadScope,
    RuleGap,
    ScopeDefect,
    TargetCheckpoint,
    Undetermined,
    UnreadGap,
    Violated,
)
from audit.tools.audit_ir import Read, Unread, check_scalar
from audit.tools.compare import compact
from audit.tools.records import missing_fields

_UNSURE = ("履历", "其他", "其它", "备注")


# What each fix should leave in the original, in the clause's own words (SSH:1, SSH:2).
_CHANGE_LIST = "有“工程更改一览表”，表中有“项目”“零件号”“变更内容简述”“变更原因”“时间”五个字段"
_CHANGE_COLUMNS = {
    "项目": "表头有“项目”列，名称含义相近的也算",
    "零件号": "表头有“零件号”列，名称含义相近的也算",
    "变更内容简述": "表头有“变更内容简述”列，名称含义相近的也算",
    "变更原因": "表头有“变更原因”列，名称含义相近的也算",
    "时间": "表头有“时间”列，也可写“日期”“变更时间”“变更日期”",
}
_HISTORY_HEADER = "有样品阶段履历表头，含批次、数量、送样日期、交付目的、工程设变状态五类维度列"
_DELIVERY_COLUMNS = {
    "批次": "表头有“批次”列，也可写“样件批次号”“样件编号”“试制批号”",
    "数量": "表头有“数量”列（送样数量或生产数量），也可写“送样件数”",
    "送样日期": "表头有“送样日期”列，也可写“日期”“时间”“送样日”",
    "交付目的": "表头有“交付目的”列，也可写“变更内容”“设变说明”“目的”",
    "工程设变状态": "表头有“工程设变状态”列，也可写“设变状态”“更改状态”",
}
_RECORDS = "表头下有送样记录，每行除批次号外还填写数量、送样日期、交付目的和工程设变状态"
_DELIVERY_VALUES = {
    "批次": "每一有效行写明批次／样件批次号",
    "数量": "每一有效行写明数量（送样数量或生产数量）",
    "送样日期": "每一有效行写明送样日期",
    "交付目的": "每一有效行写明交付目的（首次送样、设计验证、工装验证、量产确认、工程更改验证等）",
    "工程设变状态": "每一有效行写明工程设变状态（已设变／未设变／无设变，或对应的更改等级）",
}
_PAST_DATE = "送样日期写已发生的送样日期，不晚于审核当天"


_CHANGE_RULE = "缺表或缺任何一类字段即不通过。"
_AMBIGUOUS_COLUMN = "表头存在疑似同义、但归一化后既不能确认等价也不能确认缺失的列名（如“变更履历”“其他”“备注”），交人工裁定并写明原列名，不判不通过。"
_DIMENSION_RULE = "样品阶段履历须包含五类维度列，且每一有效行均须填写"
_FUTURE_RULE = "任一送样日期晚于审核基准日（审核当天）的，按“未来日期”判不通过"


def _gap(point_id: str, label: str, reason: str, sources: tuple[EvidenceSource, ...] = ()) -> Undetermined:
    return Undetermined(gap=UnreadGap(point_id=point_id, scope_label=label, reason=reason, sources=sources))


def _defect(point_id: str, requirement: str, observation: str, quote: str, sources: tuple[EvidenceSource, ...]) -> PointOutcome:
    if not sources:
        return _gap(point_id, requirement, observation + "，缺少可定位的原件证据")
    return Violated(
        defect=ScopeDefect(
            point_id=point_id,
            requirement=requirement,
            observation=observation,
            rule_quote=quote,
            scope=ReadScope(total=len(sources), checked=len(sources)),
            sources=sources,
        )
    )


def _conversion_sources(history: HistoryTables) -> tuple[EvidenceSource, ...]:
    return history.conversion.sources if history.conversion else ()


def _native_sources(history: HistoryTables, sources: Iterable[EvidenceSource]) -> tuple[EvidenceSource, ...]:
    witnesses = []
    for source in sources:
        if isinstance(source.locator, ExcelCell):
            cell = history.scope.workbook[source.locator.sheet][source.locator.cell]
            if cell.data_type == "e":
                continue
            serialized = scalar(cell.value)
            if serialized != cell.value:
                source = source.model_copy(update={"excerpt": serialized})
        witnesses.append(source)
    return tuple(witnesses)


def _finish(history: HistoryTables, outcomes: list[PointOutcome], *, notes: tuple[str, ...] = (), checks: tuple[TargetCheckpoint, ...] = ()) -> PreparedProof:
    sources = tuple(dict.fromkeys((*_native_sources(history, history.citations), *_conversion_sources(history))))
    if history.limitation and all(isinstance(outcome, Met) for outcome in outcomes):
        outcomes.append(_gap("history-conversion", "原件表格", history.limitation, sources))
    return PreparedProof(
        ClauseProof(outcomes=tuple(outcomes), notes=notes, scope=ReadScope(total=len(sources), checked=len(sources), searched_sources=sources), target_checks=checks),
        evidence=history.conversion,
        priority="P1",
    )


def prove_history(doc: Original, batch: GroupContextInput, rule: str, selection: FormColumns | DeliveryRecord) -> PreparedProof:
    change = isinstance(selection, FormColumns)
    required = FIELDS if change else DIMENSIONS
    if selection.columns != required or selection.form != (CHANGE if change else DELIVERY) or (_CHANGE_RULE if change else _DIMENSION_RULE) not in rule:
        raise ClauseReadError("履历字段和条文不一致。", None)
    with read_history(doc) as history:
        if isinstance(history, HistoryUnavailable):
            gap = _gap("docx-unsupported" if doc.path.suffix.lower() == ".docx" else "history-read", selection.form, history.reason, history.evidence.sources if history.evidence else ())
            return PreparedProof(ClauseProof(outcomes=(gap,)), evidence=history.evidence, priority="P1")
        if isinstance(selection, FormColumns):
            return _columns(history, selection)
        if selection.condition not in rule or selection.changes != CHANGE:
            raise ClauseReadError("送样条件和条文不一致。", None)
        return _deliveries(history, batch, selection)


def _columns(history: HistoryTables, selection: FormColumns) -> PreparedProof:
    if not history.titled(selection.form):
        if not history.sheets or history.limitation:
            return _finish(history, [_gap("change-list", selection.form, history.limitation or "PDF原件未能转换出表格，需人工复核")])
        sources = tuple(source for sheet in history.sheets for source in history.inspected(sheet, 1, sheet.ws.max_row)) or _conversion_sources(history)
        return _finish(history, [_defect("change-list", _CHANGE_LIST, "没有“工程更改一览表”", _CHANGE_RULE, sources)])

    outcomes: list[PointOutcome] = []
    for header in history.headers(selection.form, selection.form):
        where = header.description(selection.form)
        prefix = f"{header.sheet.title}:{header.row}"
        sources = _native_sources(history, history.header_witnesses(header)) or _conversion_sources(history)
        missing = missing_fields(header.columns, {name: (name,) for name in selection.columns})
        if not missing:
            if sources:
                pairs = "；".join(f"{name}：{'、'.join(text for _column, text in columns)}" for name, columns in header.columns.items())
                outcomes.append(Met(witnesses=sources, summary=f"{where}含五个字段（{pairs}）"))
            else:
                outcomes.append(_gap(f"{prefix}:header", selection.form, "五个字段缺少可定位的原件证据"))
            continue
        used = {column for columns in header.columns.values() for column, _text in columns}
        unsure = [text for column, text in header.written if column not in used and any(compact(term) in compact(text) for term in _UNSURE)]
        if unsure:
            point_id = f"{prefix}:ambiguous-column"
            question = f"{where}未能对应{'、'.join(missing)}；表头中的“{'”“'.join(unsure)}”能否算作该字段，需人工裁定"
            outcomes.append(
                Undetermined(gap=RuleGap(mode="review", point_id=point_id, rule_quote=_AMBIGUOUS_COLUMN, question=question, sources=sources)) if sources else _gap(point_id, selection.form, question)
            )
            continue
        header_scope = sources or history.inspected(header.sheet, header.row, header.end_row)
        outcomes.extend(_defect(f"{prefix}:column:{name}", _CHANGE_COLUMNS[name], f"表头没有“{name}”列", _CHANGE_RULE, header_scope) for name in missing)
    if not outcomes:
        outcomes.append(_gap("change-list-header", selection.form, "尚未定位到可核查的工程更改一览表表头"))
    return _finish(history, outcomes)


def _deliveries(history: HistoryTables, batch: GroupContextInput, selection: DeliveryRecord) -> PreparedProof:
    # A separate history table takes precedence over a change list carrying delivery records.
    headers, carrier = history.headers(selection.form, selection.form), selection.form
    if not headers:
        headers, carrier = history.headers(selection.form, selection.changes), selection.changes
    if not headers:
        if not history.sheets or history.limitation:
            return _finish(history, [_gap("history-header", selection.form, history.limitation or "PDF原件未能转换出表格，需人工复核")])
        sources = tuple(source for sheet in history.sheets for source in history.inspected(sheet, 1, sheet.ws.max_row)) or _conversion_sources(history)
        return _finish(history, [_defect("history-header", _HISTORY_HEADER, "没有“样品提交履历”“送样履历”或“工程更改一览表”", _DIMENSION_RULE, sources)])
    if carrier == selection.changes and all(not {"批次", "数量"} & header.columns.keys() for header in headers):
        where = "；".join(header.description(carrier) for header in headers)
        basis = f"本文件没有“样品提交履历表”，只有{where}，其中没有批次列和数量列，没有承载样品送样履历，按未提交样品提交履历表记不适用（不记作通过）"
        return _finish(history, [NotApplicable(basis=basis, witnesses=_native_sources(history, history.citations) or _conversion_sources(history))])

    outcomes: list[PointOutcome] = []
    notes: list[str] = []
    checks: list[TargetCheckpoint] = []
    for header in headers:
        start = len(outcomes)
        where = header.description(carrier)
        prefix = f"{header.sheet.title}:{header.row}"
        sources = _native_sources(history, history.header_witnesses(header)) or _conversion_sources(history)
        missing = missing_fields(header.columns, {name: (name,) for name in selection.columns})
        if missing:
            header_scope = sources or history.inspected(header.sheet, header.row, header.end_row)
            outcomes.extend(_defect(f"{prefix}:column:{name}", _DELIVERY_COLUMNS[name], f"表头没有“{name}”列", _DIMENSION_RULE, header_scope) for name in missing)
            continue
        count = 0
        latest = None
        filled: list[EvidenceSource] = []
        sheet = header.sheet
        try:
            for row in range(header.row + 1, header.end_row + 1):
                boundary = history.sign_off_row(sheet, row, header.columns, date_field="送样日期", count_field="数量", text_field="交付目的")
                if boundary is not False:
                    if boundary is None:
                        region = history.inspected(sheet, row, row) or _conversion_sources(history)
                        outcomes.append(_gap(f"{sheet.title}:{row}:boundary", "履历记录边界", f"{carrier}第{row}行不能确认是履历记录还是签署区起点，不能确认全部有效行已核完，需人工复核", region))
                    break
                entries = []
                for field in selection.columns:
                    for column, _ in header.columns[field]:
                        reading = history.field(header, row, column)
                        if isinstance(reading, Unread):
                            outcomes.append(
                                _gap(
                                    f"{sheet.title}:{row}:{column}:read",
                                    field,
                                    f"{carrier}第{row}行{field}：{reading.reason}，需人工复核",
                                    (reading.source,) if reading.source else _conversion_sources(history),
                                )
                            )
                            continue
                        raw, source = reading
                        if source is not None and not selection.required.is_violated_by(str(raw)):
                            outcomes.append(_gap(f"{sheet.title}:{row}:{column}:read", field, "原件单元格没有可核对的值", (source,)))
                            continue
                        entries.append((field, column, raw, source))
                if not any(field != "批次" and history.scope.ops.is_filled(raw) for field, _, raw, _ in entries):
                    continue
                count += 1
                for field, column, raw, source in entries:
                    shown = unicodedata.normalize("NFKC", "" if raw is None else str(raw)).strip()
                    place = Place.of(shown, sheet, row, column)
                    witnesses = (source,) if source else _native_sources(history, history.witness(place))
                    point_id = f"{sheet.title}:{row}:{column}"
                    empty = selection.required.is_violated_by(shown)
                    if empty:
                        observation = f"第{row}行{field}单元格空白" if not shown else f"第{row}行{field}只有“{shown}”，没有填写内容" if shown in HOLLOW else f"第{row}行{field}填占位词“{shown}”"
                    if witnesses and isinstance(witnesses[0].locator, ExcelCell):
                        witness = witnesses[0]
                        point = check_scalar(Read(witness.excerpt, witness), selection.required, point_id=f"{point_id}:value", field=field, rule_quote=selection.condition)
                        checks.extend(point.target_checks)
                        if empty:
                            outcomes.extend(point.outcomes)
                            notes.append(observation)
                        else:
                            filled.append(witness)
                    elif empty:
                        outcomes.append(_defect(f"{point_id}:value", _DELIVERY_VALUES[field], observation, selection.condition, witnesses or _conversion_sources(history)))
                    elif witnesses:
                        filled.extend(witnesses)
                    else:
                        outcomes.append(_gap(f"{point_id}:read", field, "未取得该字段的原件依据", _conversion_sources(history)))
                    if field != "送样日期" or empty:
                        continue
                    day = sample_date(raw)
                    if day is None:
                        outcomes.append(_gap(f"{point_id}:read", field, f"“{raw}”未能读为日期，需人工复核", witnesses))
                    elif day > batch.audit_date:
                        outcomes.append(
                            _defect(f"{point_id}:future", _PAST_DATE, f"第{row}行{field}为未来日期{day.isoformat()}，晚于审核当天", _FUTURE_RULE, witnesses or _conversion_sources(history))
                        )
                    if day is not None and (latest is None or day > latest[0]):
                        latest = (day, place, row)
        except ReadAbort as stop:
            if stop.status != Decision.UNABLE:
                raise
            outcomes.append(_gap(f"{prefix}:delivery-read", "送样履历记录", stop.message, sources))
        if not count and len(outcomes) == start:
            region = history.inspected(header.sheet, header.row, header.end_row) or _conversion_sources(history)
            outcomes.append(_defect(f"{prefix}:delivery-records", _RECORDS, "只有表头，没有有效的送样记录", _DIMENSION_RULE, region))
        if len(outcomes) == start:
            if sources:
                outcomes.append(Met(witnesses=(*sources, *filled), summary=f"{where}五类维度列齐全，{count}个有效行均已填写，送样日期均不晚于审核基准日"))
            else:
                outcomes.append(_gap(f"{prefix}:delivery-records", "送样履历", "检查结果缺少可定位的原件证据"))
        elif filled:
            outcomes.append(Met(witnesses=tuple(filled), summary="已核对其余已填写的送样字段"))
        own = history.own_date(header)
        if own is not None and latest is not None and latest[0] > own[0]:
            notes.append(f"提醒：第{latest[2]}行送样日期（{history.named(latest[1])}）晚于这份文件自身的日期（{history.named(own[1])}），请核对日期是否填写正确")
    return _finish(history, outcomes, notes=tuple(notes), checks=tuple(checks))
