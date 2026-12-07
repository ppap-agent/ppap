"""UAES sample history. Verify the change table and the completeness of each delivery record."""

from dataclasses import replace
from datetime import date

from audit.checker_lib.uaes.resources.sample_history import CHANGE, DELIVERY, DIMENSIONS, FIELDS
from audit.checker_lib.uaes.sample_history import read_history
from audit.checker_lib.uaes.tables import PLACEHOLDERS
from audit.clauses import Verdict, clause, na, ng, ok, unable
from audit.contracts import GroupContextInput, MissingFieldPoint, UnreadPoint
from audit.tools.audit_diagnostics import condition_failure, diagnosed
from audit.tools.compare import compact
from audit.tools.records import missing_fields
from audit.tools.rules import require, rule_all
from documents.original import Original

_UNSURE = ("履历", "其他", "其它", "备注")
_FORMATS = frozenset({".xlsx", ".xlsm", ".xls", ".pdf", ".docx"})


@clause("SSH:1", title="工程更改一览表及五个字段", formats=_FORMATS)
def required_columns(doc: Original, batch: GroupContextInput) -> Verdict:
    with read_history(doc) as history:
        if isinstance(history, Verdict):
            return history
        if not history.titled(CHANGE):
            if not history.sheets:
                return history.conclude(unable, "PDF原件未能转换出表格，检查程序未能确认是否有“工程更改一览表”，需人工复核。")
            if history.limitation:
                return history.conclude(unable, f"未找到“工程更改一览表”，但原件表格未能完整读出（{history.limitation.rstrip('。')}），需人工复核。")
            scope = tuple(source for sheet in history.sheets for source in history.inspected(sheet, 1, sheet.ws.max_row))
            return diagnosed(
                history.conclude(ng, "文件中没有“工程更改一览表”。"),
                condition_failure(point_id="change-list", requirement=CHANGE, observation="已核对工作表，没有工程更改一览表", sources=scope),
                complete=True,
            )

        def assess(header):
            where = header.description(CHANGE)
            missing = missing_fields(header.columns, {name: (name,) for name in FIELDS})
            if missing:
                used = {column for columns in header.columns.values() for column, _text in columns}
                unsure = [text for column, text in header.written if column not in used and any(compact(term) in compact(text) for term in _UNSURE)]
                if unsure:
                    return unable(f"{where}未能对应{'、'.join(missing)}；表头中的“{'”“'.join(unsure)}”能否算作该字段，需人工裁定。", None)
                scope = history.header_witnesses(header)
                return diagnosed(
                    ng(f"{where}缺少{'、'.join(missing)}字段。", None),
                    *(condition_failure(point_id=f"{header.sheet.title}:{header.row}:column:{name}", requirement=name, observation="本表表头缺少该字段", sources=scope) for name in missing),
                    complete=True,
                )
            pairs = "；".join(f"{name}：{'、'.join(text for _column, text in columns)}" for name, columns in header.columns.items())
            return ok(f"{where}含五个字段（{pairs}）。", None)

        combined = rule_all(*(assess(header) for header in history.headers(CHANGE, CHANGE)))
        return history.conclude(lambda reason, evidence: replace(combined, reason=reason, evidence=evidence), combined.reason)


@clause("SSH:2", title="送样五维度齐全有效与时间轴", formats=_FORMATS)
def required_values_and_dates(doc: Original, batch: GroupContextInput) -> Verdict:
    with read_history(doc) as history:
        if isinstance(history, Verdict):
            return history
        # A separate 样品提交履历表 is judged when present; else the 工程更改一览表 carries the history (clause's last paragraph).
        headers, carrier = history.headers(DELIVERY, DELIVERY), DELIVERY
        if not headers:
            headers, carrier = history.headers(DELIVERY, CHANGE), CHANGE
        if not headers:
            if not history.sheets:
                return history.conclude(unable, "PDF原件未能转换出表格，检查程序未能读取样品阶段履历的表头，需人工复核。")
            if history.limitation:
                return history.conclude(unable, f"未找到样品阶段履历的表头，但原件表格未能完整读出（{history.limitation.rstrip('。')}），需人工复核。")
            scope = tuple(source for sheet in history.sheets for source in history.inspected(sheet, 1, sheet.ws.max_row))
            return diagnosed(
                history.conclude(ng, "样品阶段履历中没有可识别的履历表头，缺批次、数量、送样日期、交付目的、工程设变状态五类维度列。"),
                condition_failure(point_id="history-header", requirement="送样履历表头", observation="核对原表，未识别到五维度履历表头", sources=scope),
                complete=True,
            )
        if carrier == CHANGE and all(not {"批次", "数量"} & header.columns.keys() for header in headers):
            # Only a change list without batch and quantity columns does not carry the history: as if not submitted.
            where = "；".join(header.description(carrier) for header in headers)
            return history.conclude(
                na,
                f"本文件没有“样品提交履历表”，只有{where}，其中没有批次列和数量列，没有承载样品送样履历，按未提交样品提交履历表记不适用（不记作通过）。",
            )

        def assess(header):
            where = header.description(carrier)
            pairs = "；".join(f"{'、'.join(text for _column, text in columns)}↦{name}" for name, columns in header.columns.items())
            missing = missing_fields(header.columns, {name: (name,) for name in DIMENSIONS})
            if missing:
                scope = history.header_witnesses(header)
                return diagnosed(
                    ng(f"{where}缺{'、'.join(missing)}维度列（按条款映射到的：{pairs or '无'}）。", None),
                    *(condition_failure(point_id=f"{header.sheet.title}:{header.row}:column:{name}", requirement=name, observation="本表表头缺少该维度列", sources=scope) for name in missing),
                    complete=True,
                )
            records = history.records(header, date_field="送样日期", count_field="数量", text_field="交付目的", batch_field="批次", placeholders=PLACEHOLDERS, today=date.today())
            if not records.count and records.unclear_boundary is None:
                scope = history.inspected(header.sheet, header.row, header.end_row)
                return diagnosed(
                    ng(f"{where}下没有有效行。", None),
                    condition_failure(point_id=f"{header.sheet.title}:{header.row}:records", requirement="有效送样记录", observation="表头以下已核对，未见有效送样记录", sources=scope),
                    complete=True,
                )
            problems = []
            if records.blank:
                problems.append("单元格空白：" + "、".join(map(history.named, records.blank[:8])) + ("等" if len(records.blank) > 8 else ""))
            if records.placeholder:
                problems.append("填占位词：" + "、".join(map(history.named, records.placeholder[:8])) + ("等" if len(records.placeholder) > 8 else ""))
            if records.future:
                problems.append("未来日期：" + "、".join(map(history.named, records.future[:8])))
            uncertainty = ""
            if records.invalid_date is not None:
                row, text = records.invalid_date
                uncertainty = f"{carrier}第{row}行送样日期“{text}”未能读为日期，需人工复核。"
            complete = require(
                not problems,
                passed="有效行必填字段齐全",
                failed=f"{where}（{pairs}）：" + "；".join(problems) + "。",
                unknown="有效行必填字段未能读全",
            )
            if problems:
                points = []
                for kind, places in (("blank", records.blank), ("placeholder", records.placeholder), ("future", records.future)):
                    for place in places:
                        assert place.cell is not None
                        _sheet, row, column = place.cell
                        field = next(name for name, cols in header.columns.items() if any(col == column for col, _ in cols))
                        sources = history.witness(place)
                        point_id = f"{header.sheet.title}:{row}:{column}:{kind}"
                        if kind == "blank" and sources and not sources[0].excerpt.strip():
                            points.append(MissingFieldPoint(point_id=point_id, field=field, sources=sources))
                        else:
                            points.append(condition_failure(point_id=point_id, requirement=field, observation=str(place), sources=sources))
                complete = diagnosed(complete, *points, complete=True)
            dates = require(
                None if uncertainty else True,
                passed="日期可读",
                failed="送样日期不符合要求",
                unknown=uncertainty,
            )
            boundary = require(
                True if records.unclear_boundary is None else None,
                passed="已定位履历范围",
                failed="履历范围不完整",
                unknown=f"{carrier}“{header.sheet.title}”第{records.unclear_boundary}行不能确认是履历记录还是签署区起点，不能确认全部有效行已核完，需人工复核。",
            )
            if records.invalid_date is not None:
                row, _ = records.invalid_date
                scope = history.inspected(header.sheet, row, row)
                if scope:
                    dates = diagnosed(dates, UnreadPoint(point_id=f"{header.sheet.title}:{row}:date-read", scope="送样日期", reason=uncertainty, sources=scope), complete=True)
            if records.unclear_boundary is not None:
                row = records.unclear_boundary
                scope = history.inspected(header.sheet, row, row)
                if scope:
                    boundary = diagnosed(boundary, UnreadPoint(point_id=f"{header.sheet.title}:{row}:boundary", scope="履历记录边界", reason=boundary.reason, sources=scope), complete=True)
            reminder = ""
            own = history.own_date(header)
            if own is not None and records.latest is not None and records.latest[0] > own[0]:
                reminder = f"提醒：送样日期（{history.named(records.latest[1])}）晚于这份文件自身的日期（{history.named(own[1])}），请核对日期是否填写正确。"
            # Preserve the actual source scope and legacy wording for an all-good result.
            verdict = rule_all(
                complete,
                dates,
                boundary,
                passed=f"{where}五类维度列齐全（{pairs}），{records.count}个有效行均已填写，送样日期按升序重排后无倒退、无晚于审核基准日（审核当天）的日期。",
            )
            return replace(verdict, reason=verdict.reason.rstrip("。") + "。" + reminder) if reminder else verdict

        combined = rule_all(*(assess(header) for header in headers))
        return history.conclude(lambda reason, evidence: replace(combined, reason=reason, evidence=evidence), combined.reason)
