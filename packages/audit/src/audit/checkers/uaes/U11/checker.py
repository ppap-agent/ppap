"""UAES sample history. Verify the change table and the completeness of each delivery record."""

import unicodedata
from collections.abc import Iterable

from audit.checker_lib.uaes.resources.sample_history import CHANGE, DELIVERY, DIMENSIONS, FIELDS
from audit.checker_lib.uaes.sample_history import HistoryTables, read_history, sample_date
from audit.checker_lib.uaes.tables import HOLLOW, PLACEHOLDER_WORDS
from audit.clauses import PreparedProof, clause
from audit.contracts import EvidenceSource, GroupContextInput
from audit.engine.rule_engine import Decision, ReadAbort
from audit.models import ExcelCell
from audit.proofs import (
    ClauseProof,
    DeliveryRecord,
    FormColumns,
    Met,
    NonEmptyExpect,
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
from audit.tools.audit_ir import Read, check_scalar
from audit.tools.compare import compact
from audit.tools.records import missing_fields
from documents.original import Original, scalar

_UNSURE = ("履历", "其他", "其它", "备注")
_FORMATS = frozenset({".xlsx", ".xlsm", ".xls", ".pdf", ".docx"})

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
_VALUE_RULE = "有列但有效行内留空或填占位词的，按该行缺项判不通过。"
_REQUIRED_VALUE = NonEmptyExpect(blank_tokens=(*PLACEHOLDER_WORDS, *sorted(HOLLOW)))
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


@clause("SSH:1", title="工程更改一览表及五个字段", formats=_FORMATS, obligations=FormColumns(form=CHANGE, columns=FIELDS))
def required_columns(doc: Original, batch: GroupContextInput, selection: FormColumns) -> PreparedProof:
    with read_history(doc, selection.form) as history:
        if isinstance(history, PreparedProof):
            return history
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
                    Undetermined(gap=RuleGap(mode="review", point_id=point_id, rule_quote=_AMBIGUOUS_COLUMN, question=question, sources=sources))
                    if sources
                    else _gap(point_id, selection.form, question)
                )
                continue
            header_scope = sources or history.inspected(header.sheet, header.row, header.end_row)
            outcomes.extend(_defect(f"{prefix}:column:{name}", _CHANGE_COLUMNS[name], f"表头没有“{name}”列", _CHANGE_RULE, header_scope) for name in missing)
        if not outcomes:
            outcomes.append(_gap("change-list-header", selection.form, "尚未定位到可核查的工程更改一览表表头"))
        return _finish(history, outcomes)


@clause("SSH:2", title="送样五维度齐全有效与时间轴", formats=_FORMATS, obligations=DeliveryRecord(form=DELIVERY, changes=CHANGE, columns=DIMENSIONS, required=_REQUIRED_VALUE, condition=_VALUE_RULE))
def required_values_and_dates(doc: Original, batch: GroupContextInput, selection: DeliveryRecord) -> PreparedProof:
    with read_history(doc, selection.form) as history:
        if isinstance(history, PreparedProof):
            return history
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
            try:
                records = history.records(header, date_field="送样日期", count_field="数量", text_field="交付目的", batch_field="批次", required=selection.required, today=batch.audit_date)
            except ReadAbort as stop:
                if stop.status != Decision.UNABLE:
                    raise
                outcomes.append(_gap(f"{prefix}:delivery-read", "送样履历记录", stop.message, sources))
                continue
            if not records.count and not records.unread and records.unclear_boundary is None:
                region = history.inspected(header.sheet, header.row, header.end_row) or _conversion_sources(history)
                outcomes.append(_defect(f"{prefix}:delivery-records", _RECORDS, "只有表头，没有有效的送样记录", _DIMENSION_RULE, region))
                continue

            filled: list[EvidenceSource] = []
            for kind, places in (("filled", records.filled), ("blank", records.blank), ("placeholder", records.placeholder), ("future", records.future)):
                for place in places:
                    assert place.cell is not None
                    sheet, row, column = place.cell
                    field = next(name for name, cols in header.columns.items() if any(col == column for col, _ in cols))
                    witnesses = (place.source,) if place.source else _native_sources(history, history.witness(place))
                    point_id = f"{header.sheet.title}:{row}:{column}:{kind}"
                    raw = place.source.excerpt if place.source else sheet.cell(row, column).value()
                    shown = unicodedata.normalize("NFKC", "" if raw is None else str(raw)).strip()
                    if kind == "blank":
                        observation = f"第{row}行{field}单元格空白" if not shown else f"第{row}行{field}只有“{shown}”，没有填写内容"
                    elif kind == "placeholder":
                        observation = f"第{row}行{field}填占位词“{shown}”"
                    elif kind == "future":
                        day = sample_date(raw)
                        observation = f"第{row}行{field}为未来日期{day.isoformat() if day else shown}，晚于审核当天"
                    if kind != "future" and witnesses and isinstance(witnesses[0].locator, ExcelCell):
                        source = witnesses[0]
                        point = check_scalar(Read(source.excerpt, source), selection.required, point_id=f"{sheet.title}:{row}:{column}:value", field=field, rule_quote=selection.condition)
                        checks.extend(point.target_checks)
                        if point.status == "PASS":
                            filled.append(source)
                        else:
                            outcomes.extend(point.outcomes)
                            if kind in {"placeholder", "blank"}:
                                notes.append(observation)
                        continue
                    if kind == "filled":
                        continue
                    requirement, quote = (_PAST_DATE, _FUTURE_RULE) if kind == "future" else (_DELIVERY_VALUES[field], selection.condition)
                    outcomes.append(_defect(point_id, requirement, observation, quote, witnesses or _conversion_sources(history)))

            for (row, column, field), unread in records.unread.items():
                witnesses = (unread.source,) if unread.source is not None else _conversion_sources(history)
                outcomes.append(_gap(f"{header.sheet.title}:{row}:{column}:read", field, f"{carrier}第{row}行{field}：{unread.reason}，需人工复核", witnesses))
            if records.unclear_boundary is not None:
                row = records.unclear_boundary
                region = history.inspected(header.sheet, row, row) or _conversion_sources(history)
                outcomes.append(_gap(f"{header.sheet.title}:{row}:boundary", "履历记录边界", f"{carrier}第{row}行不能确认是履历记录还是签署区起点，不能确认全部有效行已核完，需人工复核", region))
            if len(outcomes) == start:
                if sources:
                    outcomes.append(Met(witnesses=(*sources, *filled), summary=f"{where}五类维度列齐全，{records.count}个有效行均已填写，送样日期均不晚于审核基准日"))
                else:
                    outcomes.append(_gap(f"{prefix}:delivery-records", "送样履历", "检查结果缺少可定位的原件证据"))
            elif filled:
                outcomes.append(Met(witnesses=tuple(filled), summary="已核对其余已填写的送样字段"))
            own = history.own_date(header)
            if own is not None and records.latest is not None and records.latest[0] > own[0]:
                notes.append(f"提醒：送样日期（{history.named(records.latest[1])}）晚于这份文件自身的日期（{history.named(own[1])}），请核对日期是否填写正确")
        return _finish(history, outcomes, notes=tuple(notes), checks=tuple(checks))
