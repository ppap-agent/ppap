"""UAES measurement-system clauses: assemble original facts into each signed requirement."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from audit.checker_lib.uaes.control_plan import _independent_name
from audit.checker_lib.uaes.identity import labelled_number, parts_in
from audit.checker_lib.uaes.msa import (
    _ANALYSIS,
    _ATTRIBUTE,
    _CORE,
    _CORE_LABEL,
    _CP,
    _DECLARED_NA,
    _HUMAN,
    _LISTS,
    _PGQP1,
    _PLACEHOLDERS,
    _VARIABLE,
    FORMATS,
    MsaFacts,
    PlanMethod,
    PlanRow,
    Report,
    _c,
    _fmt,
    _spec_identity,
    characteristic_match,
    declared_kind,
    gauge_family,
    gauge_kind,
    literal_rating,
    plan_feature_match,
    read_msa,
    read_msa_or_pages,
    read_statements,
    spec_tokens,
    support,
    verdict,
)
from audit.checker_lib.uaes.resources import control_plan
from audit.clauses import Verdict, clause, na, ng, ok, unable
from audit.contracts import BlockedByPoint, DiagnosticPoint, EvidenceSource, MismatchPoint, MissingFieldPoint, OutOfRangePoint, UnreadPoint
from audit.engine.rule_engine import GuardStop, Sheet
from audit.fact_questions import FactQuestion
from audit.tools.audit_diagnostics import condition_failure, diagnosed, minimum_violation
from audit.tools.batch import original_name
from audit.tools.compare import all_of, any_of, missing
from audit.tools.rules import require, rule_all
from audit.tools.scan_transcription import UNREADABLE
from documents.files.text_rows import scanned_pages
from documents.table.address import ref


@dataclass(frozen=True)
class Limits:
    approved_grr: Decimal
    reject_grr: Decimal
    minimum_ndc: Decimal
    minimum_kappa: Decimal


LIMITS = Limits(Decimal(10), Decimal(30), Decimal(5), Decimal("0.75"))

# What a plan row's core field should hold (MSA:1); "/", "N/A", "—", "无" declare the first four not applicable.
_PLAN_VALUE = {
    "零件号": "填写零件号／适用范围（项目名、机种名等也算），不适用的写“/”“N/A”“—”或“无”",
    "特性名称": "填写特性名称（测量项目／测量参数），不适用的写“/”“N/A”“—”或“无”",
    "量具名称": "填写测量设备／量具名称，不适用的写“/”“N/A”“—”或“无”",
    "量具编号": "填写量具编号／设备代码，不适用的写“/”“N/A”“—”或“无”",
    "计划分析类型": "写明 GR&R、Kappa、Cgk、稳定性、偏倚、线性等分析类型之一",
}

# The conclusion wordings MSA:2 accepts for each kind of study; MSA:1's list for any other.
_ACCEPTED = {
    "GRR": "结论写“测量系统可以接受”或意思相同的表述（如“合格”“OK”）",
    "Kappa": "结论写“Acceptable”（含可接受、合格、Good、PASS 等等价写法）",
    "": "结论写“可接受”“合格”“通过”“OK”或 Acceptable、Gauge is OK、Gage is OK、Measurement system is acceptable、Good、PASS、满足要求、符合要求、能接受等等价写法",
}


def conditions(report: Report, facts: dict, limits: Limits, read: MsaFacts | None = None, *, quoted_bounds: bool = False) -> Iterator[Verdict]:
    """Independent conditions on one original, used by both the per-file and the batch requirement."""

    def witnessed(decision: Verdict, role: str, values, requirement: str, observation: str, *, quote: str = "", bound: tuple[str, Decimal] | None = None, supports: tuple[str, ...] = ()) -> Verdict:
        if decision.status != "NG" or read is None:
            return decision
        values = tuple(dict.fromkeys(values))
        if quoted_bounds and quote and bound:
            side, threshold = bound
            points = []
            for value in values:
                sources = read.cited_observations(report, role, (value,))
                points.append(
                    OutOfRangePoint(
                        point_id=f"{report.where}/{role}/{value}",
                        sources=sources,
                        field={"overall": "总体 Kappa"}.get(role, role),
                        value=value,
                        unit="%" if role == "%GRR" else "无量纲",
                        rule_quote=quote,
                        upper=threshold if side == "upper" else None,
                        lower=threshold if side == "lower" else None,
                    )
                    if sources
                    else None
                )
            return diagnosed(decision, *points, complete=True)
        measurements = read.cited_observations(report, role, values)
        documents = [read.cited_observations(report, name, report.supports.get(name, ())) for name in supports]
        sources = (*measurements, *(source for group in documents for source in group))
        point = condition_failure(point_id=f"{report.where}/{role}", requirement=requirement, observation=observation, sources=sources) if measurements else None
        return diagnosed(decision, point, complete=all(documents))

    ratings = [(value, literal_rating(value) or facts.get(("conclusion", value), "unknown")) for value in report.conclusions]
    raw = "；".join(value for value, _ in ratings)
    tentative = any(state == "marginal" for _, state in ratings)
    rejected = [value for value, state in ratings if state not in {"unknown", "accept"}]
    yield witnessed(
        require(
            all_of(None if state == "unknown" else state == "accept" for _, state in ratings),
            passed=f"{report.label}结论“{raw}”为可接受",
            failed=f"{report.label}结论为有条件接受/临界类“{raw}”，须整改后复评，按不通过处理" if tentative else f"{report.label}结论“{raw}”不是可接受",
            unknown=f"{report.label}未读到结论" if not ratings else f"{report.label}结论“{raw}”不能确定是否为可接受的写法",
        ),
        "conclusion",
        rejected,
        ("整改后复评，" if tentative else "") + _ACCEPTED.get(report.kind, _ACCEPTED[""]),
        "结论写" + "、".join(f"“{value}”" for value in rejected),
    )

    def documented(*roles: str) -> bool | None:
        state = support(report, facts, *roles)
        return None if state == "unknown" else state == "documented"

    if report.kind == "GRR":
        grr, ndc = report.grr, report.ndc
        # A waiver can explain a borderline value, not an unread measurement or an unconditional failure.
        if grr is None:
            yield unable(f"{report.label}未能读出%GRR，底层指标是否达标尚未核实", None)
        else:
            yield witnessed(
                require(
                    grr <= limits.reject_grr,
                    passed=f"%GRR为{grr}%，不高于{limits.reject_grr}%",
                    failed=f"{report.label}%GRR为{format(grr.normalize(), 'f')}%，大于{limits.reject_grr}%，即使结论写可接受也按数据失真判不通过",
                    unknown="",
                ),
                "%GRR",
                (grr,),
                f"%GRR不高于{limits.approved_grr}%；{limits.approved_grr}%～{limits.reject_grr}%须附本次研究的客户批准或整改说明",
                f"%GRR为{format(grr.normalize(), 'f')}%",
                quote="%GRR > 30%",
                bound=("upper", limits.reject_grr),
            )
            if limits.approved_grr < grr <= limits.reject_grr:
                yield witnessed(
                    require(
                        documented("approval", "correction"),
                        passed="本次有客户批准或整改说明",
                        failed=f"{report.label}%GRR为{grr}%（{limits.approved_grr}%～{limits.reject_grr}%），未附客户批准或整改说明",
                        unknown=f"{report.label}%GRR为{grr}%，未能核实本次研究的客户批准或整改说明",
                    ),
                    "%GRR",
                    (grr,),
                    f"%GRR不高于{limits.approved_grr}%，或附本次研究的客户批准或整改说明",
                    f"%GRR为{format(grr.normalize(), 'f')}%，没有附客户批准或整改说明",
                    supports=("approval", "correction"),
                )
        yield witnessed(
            require(
                None if ndc is None else (ndc >= limits.minimum_ndc or documented("waiver")),
                passed="ndc达标或有公差带豁免说明",
                failed=f"{report.label}ndc为{ndc}，小于{limits.minimum_ndc}且无公差带豁免说明",
                unknown=f"{report.label}未能读出ndc，底层指标是否达标尚未核实" if ndc is None else f"{report.label}ndc为{ndc}，未能核实本次研究的公差带豁免说明",
            ),
            "ndc",
            (ndc,),
            f"ndc不小于{limits.minimum_ndc}，或附公差带豁免说明",
            f"ndc为{ndc}，没有公差带豁免说明",
            supports=("waiver",),
        )
    if report.kind == "Kappa":
        values = report.overall or report.kappas
        low = [value for value in values if value < limits.minimum_kappa]
        yield witnessed(
            require(
                all_of(value >= limits.minimum_kappa for value in values),
                passed=f"Kappa不低于{limits.minimum_kappa}",
                failed=f"{report.label}Kappa为{'、'.join(str(v) for v in low)}，低于{limits.minimum_kappa}，即使结论写可接受也按数据失真判不通过",
                unknown=f"{report.label}未能读出Kappa值，底层指标是否达标尚未核实",
            ),
            "overall" if report.overall else "Kappa",
            low,
            f"Kappa不低于{limits.minimum_kappa}",
            "Kappa为" + "、".join(str(v) for v in low),
            quote="Kappa < 0.75",
            bound=("lower", limits.minimum_kappa),
        )


def _written_parts(read: MsaFacts) -> set[str]:
    """Every part number the round's submitted originals write after their own labels (a reference file is not
    submitted); empty when one cannot be read: then nothing is said of them."""
    from audit.checker_lib.uaes.special_characteristics import labelled_parts

    found: set[str] = set()
    for item in read.batch.by_audit_id.values() if read.batch else ():
        if (item.file_metadata or {}).get("role") == "reference":
            continue
        try:
            found.update(number for number, _place in labelled_parts(str(item.file_url)))
        except Exception:  # noqa: BLE001 - only wording depends on it, never the verdict.
            return set()
    return found


def checked(report: Report) -> str:
    """What was actually read and checked on a passing report, in the report's own terms."""
    said = "；".join(report.conclusions)
    if report.kind == "GRR":
        grrs = "、".join(f"{_fmt(value)}%" for value in report.grrs) if len(report.grrs) > 1 else f"{_fmt(report.grr)}%"
        return f"{report.label}结论“{said}”，%GRR {grrs}，ndc {_fmt(report.ndc)}"
    if report.kind == "Kappa":
        values = report.overall or report.kappas
        which = "总体Kappa" if report.overall else "Kappa值"
        return f"{report.label}结论“{said}”，{which}{'、'.join(_fmt(v) for v in values)}均不低于0.75"
    return f"{report.label}结论“{said}”（计数型分析，没有Kappa值）"


@clause("MSA:1", title="MSA计划表五类核心字段与控制计划量具覆盖", formats=FORMATS, read=read_msa)
def clause_1(read: MsaFacts) -> Verdict:
    ctx = read.scope
    rows, tables = read.plans(ctx, read.target)
    if not tables:
        if pages := read.unread_pages():
            return unable(f"原件第{'、'.join(map(str, pages))}页没有文字层（扫描件），尚不能确认本文件是否含测量系统分析计划表，需人工复核。", None)
        if places := read.unreadable_lists(ctx, read.target):
            return unable(f"{'、'.join(places)}量具表的列头有看不清的格（扫描页机器两次转写不一致），尚不能确认它是不是测量系统分析计划表，需对照原件。", None)
        return na("不适用：本文件不含测量系统分析计划表（没有同时含量具名称类与测量项目/测量参数/测量特性类列头的清单表），本条判定对象不在本文件。", None)
    problems, notes, opens, read_as = [], [], [], []
    identity_only_problems = 0
    row_points: list[DiagnosticPoint] = []
    for table in tables:
        # A header part number counts as the 零件号/适用范围 of every row of a table without that column.
        missing_labels = [_CORE_LABEL[name] for name in missing(_CORE_LABEL, table["roles"])]
        if missing_labels:
            identity_only_problems += missing_labels == [_CORE_LABEL["零件号"]]
            problems.append(f"计划表{table['where']}没有{'、'.join(missing_labels)}列（每一行都没有这一项）")
            # 零件号/适用范围 is the plan-identity point's; the other missing columns are added at the read heading.
            if (columns := [label for label in missing_labels if label != _CORE_LABEL["零件号"]]) and table["heading"]:
                said = "、".join(f"“{label}”" for label in columns)
                if point := condition_failure(
                    point_id=f"{table['where']}/columns",
                    requirement=f"计划表设{said}列，每行填写",
                    observation=f"计划表没有{said}列",
                    sources=table["heading"],
                ):
                    row_points.append(point)
        if "序号" not in table["roles"]:
            problems.append(f"计划表{table['where']}没有序号/NO列")
        for place in table["places"]:
            read.named(place)
        read_as.extend(table["notes"])
    if not rows:
        return ng("测量系统分析计划表没有任何有效行。", None)
    for row in rows:
        for name in ("序号", *_CORE):
            if name in row.fields:
                read.named(row.fields[name])
        where = read.named(row.place) if row.place is not None else f"“{row.sheet}”第{row.row}行"

        def record_field(name: str, text: str, observation: str = "") -> None:
            problems.append(text)
            if name == "零件号":
                return  # All-row absence is the independently linkable plan-identity obligation.
            sources = read.located_fields(row, name)
            if not sources:
                return
            label, place = _CORE_LABEL.get(name, name), row.fields[name]
            if not _c(row.values[name]):
                # Do not turn an uncached formula or synthetic PDF table position into a blank-cell fix.
                if place.cell is None or read.doc.path.suffix.lower() not in {".xlsx", ".xlsm", ".xls"}:
                    return
                ws, rr, cc = place.cell
                if not read.uncomputed(Sheet(ctx, ws), rr, cc):
                    row_points.append(MissingFieldPoint(point_id=f"{where}/{name}", field=label, sources=sources))
            elif point := condition_failure(point_id=f"{where}/{name}", requirement=_PLAN_VALUE.get(name, f"填写{label}"), observation=observation, sources=sources):
                row_points.append(point)

        if "序号" in row.values and not row.values["序号"]:
            record_field("序号", f"{where}序号/NO为空")
        for name in _CORE:
            if name not in row.values:
                continue
            value = _c(row.values[name])
            label = _CORE_LABEL[name]
            if not value:
                identity_only_problems += name == "零件号"
                record_field(name, f"{where}{label}为空")
            elif name == "计划分析类型":
                if value in _PLACEHOLDERS or value in _DECLARED_NA:
                    record_field(name, f"{where}计划分析类型填的是占位词“{row.values[name]}”", f"填的是占位词“{row.values[name]}”")
                elif not any(term in value for term in _ANALYSIS):
                    record_field(name, f"{where}计划分析类型“{row.values[name]}”未写明GR&R、Kappa、Cgk、稳定性、偏倚、线性中的任一种", f"写的是“{row.values[name]}”，没写明分析类型")
            elif value in _PLACEHOLDERS and value not in _DECLARED_NA:
                record_field(name, f"{where}{label}填的是占位词“{row.values[name]}”", f"填的是占位词“{row.values[name]}”")
        if row.values.get("_extra"):
            notes.append(f"{where}{row.values['_extra']}为空")
    plans = read.batch_files(_CP)
    skipped: list[str] = []
    # Questions for the SQE: what the checker leaves to a person, asked whatever the conclusion (it is not changed).
    questions: list[FactQuestion] = []
    if not plans:
        # 同批确认未提交《控制计划》、计划表本身各项齐全时，覆盖这一项无法比对，记待审核。
        opens.append("同批次没有提交《控制计划》，“控制计划所列量具均有计划行”这一项无法比对")
    else:
        techniques: dict[str, list] = {}
        # Each control plan cell's file, so a question says where the SQE finds what it asks about.
        plan_names: dict[int, str] = {}
        for plan in plans:
            source = f"《{original_name(plan)}》"
            try:
                values = read.column_values(plan, control_plan, "控制计划", "控制计划区", "评价测量技术")
            except GuardStop as stop:
                if stop.status != "UNABLE":
                    raise
                opens.append(f"{source}量具覆盖尚未核实：{stop.message.rstrip('。')}")
                continue
            if gap := read.facts.coverage_gap(plan):
                opens.append(f"{source}量具覆盖尚未核实：{gap.rstrip('。')}")
            if not values:
                opens.append(f"{source}未读到“评价测量技术”列内容，尚不能核对计划表的量具覆盖")
            for text, place in values:
                techniques.setdefault(text, []).append(place)
                plan_names[id(place)] = original_name(plan)
        planned = {gauge_family(row.gauge) or _c(row.gauge) for row in rows}
        missing_gauges: list[str] = []
        skipped = []
        written = {_c(row.gauge) for row in rows} - {""}
        undecided: list[str] = []
        undecided_at: dict[str, list] = {}
        # The control plan's cells that use each gauge family, so a missing plan row points to where the gauge is used.
        uses: dict[str, list] = {}
        # What the control plan writes for each gauge family, as written (「投影」, not the family's name 投影仪).
        written_as: dict[str, list[str]] = {}
        for technique, used_at in ((part, techniques[text]) for text in techniques for part in re.split(r"[；;、+，,\n]", text) if part.strip()):
            words = _c(technique)
            # Out of scope by the clause: destructive chemical / metallographic tests, the equipment's internal process parameters.
            if any(term in words for term in ("金相", "化学", "光谱", "设备参数")):
                skipped.append(technique)
                continue
            families = {canonical for table in (_VARIABLE, _ATTRIBUTE) for canonical, spellings in table.items() if any(spelling in words for spelling in spellings)}
            if "检具" in families and families - {"检具"}:
                families.discard("检具")
            if families:
                for family in families:
                    uses.setdefault(family, []).extend(used_at)
                    # The words the original writes for the gauge (「投影」 in 「投影 CMM」), or the whole entry.
                    spellings = [spelling for table in (_VARIABLE, _ATTRIBUTE) for spelling in table.get(family, ()) if spelling in words]
                    found = next((hit.group(0) for spelling in spellings if (hit := re.search(r"\s*".join(map(re.escape, spelling)), technique, re.IGNORECASE))), None)
                    written_as.setdefault(family, []).append(found or " ".join(technique.split()))
                missing_gauges.extend(missing(sorted(families), planned | set(missing_gauges)))
            elif any(term in words for term in _HUMAN) and not any(term in words for term in ("自动", "传感")):
                skipped.append(technique)
            elif not any(words in name or name in words for name in written):
                # Neither a gauge this checker knows nor a planned row: whether it is in scope is engineering's call.
                undecided.append(technique)
                undecided_at.setdefault(technique, []).extend(used_at)
        if undecided:
            named = "、".join(f"“{item}”" for item in dict.fromkeys(undecided[:8]))
            opens.append(f"控制计划测量技术{named}是否属可变数据量具或计数型专用检具未能认定，计划表也没有同名行，需人工判断")
            # What the SQE settles, in plain words; the suite's plan is one, so the question is about the batch.
            # The question sits in this file (one place); where the control plan writes each of them is said in it.
            at = [place for item in dict.fromkeys(undecided[:8]) for place in undecided_at.get(item, ()) if place.cell is not None]
            sheets = {(plan_names.get(id(place), ""), place.cell[0].title) for place in at}
            where = f"《{next(iter(sheets))[0]}》工作表「{next(iter(sheets))[1]}」" if len(sheets) == 1 and next(iter(sheets))[0] else ""

            def cells(item: str) -> str:
                found = list(dict.fromkeys(ref(place.cell[1], place.cell[2]) for place in undecided_at.get(item, ()) if place.cell is not None))
                return f"（{'、'.join(found[:4])}{'等' if len(found) > 4 else ''}）" if where and found else ""

            listed = "、".join(f"“{item}”{cells(item)}" for item in dict.fromkeys(undecided[:8]))
            ask = f"控制计划{where}的测量技术写了{listed}，计划表里没有同名的行：其中哪些是量具，要在测量系统分析计划表里设行？"
            # At the plan table's heading row, where such rows are added (the control plan's cells are another file's).
            if asked := read.question("control-plan-gauges", ask, *tables[0]["heading"], span=True, merge_scope="batch"):
                questions.append(asked)
        if missing_gauges:
            problems.append(f"控制计划“测量技术/评价方法”列使用的{'、'.join(missing_gauges)}在测量系统分析计划表中没有对应行")
            heading = tables[0]["heading"]
            if heading:
                said = "".join(f"“{words}”" for words in dict.fromkeys(words for gauge in missing_gauges for words in written_as.get(gauge, (gauge,))))
                if point := condition_failure(
                    point_id="control-plan-gauges",
                    requirement=f"计划表为控制计划测量技术写的{said}设计划行",
                    observation=f"控制计划测量技术写了{said}，计划表中没有这些量具的行",
                    sources=(*heading, *read.place_sources(place for gauge in missing_gauges for place in uses.get(gauge, ()))),
                ):
                    row_points.append(point)
    # Reviewer notes follow the conclusion as their own sentences, never glued on after its full stop.
    asides = [("提示：" + "；".join(notes[:3]) + ("等" if len(notes) > 3 else "") + "（这些不是本条要求的字段，不影响结论）")] if notes else []
    if read_as:
        asides.append("说明：" + "；".join(read_as))
    if skipped:
        asides.append(f"提示：控制计划中以下测量技术未纳入量具覆盖核对（人工目视，或属设备内部工艺参数/破坏性化学、金相试验）：{'、'.join(skipped[:8])}")
    if opens:
        asides.append(f"待复核：{'；'.join(opens)}")
    hint = "".join(f"{aside}。" for aside in asides)
    if problems:
        identity = read.absent_plan_identity(rows, tables)
        # No 零件号/适用范围 column is a column to add, not a cell to fill: said so, at the heading read.
        lacking = [table["where"] for table in tables if "零件号" not in table["roles"]]
        label = _CORE_LABEL["零件号"]
        absent_column = condition_failure(
            point_id="plan-identity",
            requirement=f"计划表设“{label}”列，每行填写",
            observation=f"计划表{'、'.join(lacking) if len(lacking) < len(tables) else ''}没有“{label}”列" + ("，其余计划表这一栏空着" if len(lacking) < len(tables) else ""),
            sources=identity,
        )
        points: tuple[DiagnosticPoint, ...] = ()
        if identity and not lacking:
            points = (MissingFieldPoint(point_id="plan-identity", field=label, sources=identity),)
        elif identity and absent_column:
            points = (absent_column,)
        result = ng(
            "；".join(problems[:6]) + ("等" if len(problems) > 6 else "") + "。" + hint,
            None,
            diagnostic_points=(*points, *row_points),
            diagnostic_complete=(bool(points) or bool(row_points)) and (identity_only_problems if points else 0) + len(row_points) == len(problems) and not opens,
        )
        return replace(result, fact_questions=tuple(questions))
    if opens:
        return unable("计划表的核心字段已核对，但还不能确认控制计划量具覆盖，需人工复核。" + hint, None, fact_questions=tuple(questions))
    return ok(f"测量系统分析计划表全部{len(rows)}个有效行的序号及五类核心字段均已填写，计划分析类型明确，控制计划中的量具均有对应行。" + hint, None)


@clause("MSA:2", title="计划量具与GRR/Kappa报告匹配及报告结论与指标", formats=FORMATS, read=read_msa_or_pages)
def clause_2(read: MsaFacts) -> Verdict:
    ctx = read.scope
    batch_parts: list[set[str]] = []

    def written_parts(part: str) -> bool:
        """Whether a submitted original writes a part number other than ``part``: read once, only when asked."""
        if not batch_parts:
            batch_parts.append(_written_parts(read))
        return bool(batch_parts[0] - {part.strip()})

    plan, main, scanned = read.suite_plan(ctx)
    underlying = read.reports_of(ctx, read.target)
    own = [report for report in underlying if report.kind != "Cgk"]
    study_results = [(report, rule_all(*conditions(report, {}, LIMITS, read, quoted_bounds=True))) for report in own]
    if not any(result.status == "NG" for _, result in study_results):
        unresolved = [report for report, result in study_results if result.status == "UNABLE"]
        facts = read_statements(unresolved, approved_grr=LIMITS.approved_grr, reject_grr=LIMITS.reject_grr, minimum_ndc=LIMITS.minimum_ndc)
        if facts:
            study_results = [(report, rule_all(*conditions(report, facts, LIMITS, read, quoted_bounds=True)) if result.status == "UNABLE" else result) for report, result in study_results]
    failures, opens, notes, passed = [], [], [], []
    questions: list[FactQuestion] = []
    local_points: list[DiagnosticPoint] = []
    covered_failures = 0
    for report, result in study_results:
        read.cite_report(report)
        if report.kind in ("GRR", "Kappa"):
            ctx.record_execution()
        if result.status == "PASS":
            passed.append(checked(report))
        elif result.status == "NG":
            failures.append(result.reason.rstrip("。"))
            local_points.extend(result.diagnostic_points)
            covered_failures += result.diagnostic_complete
        else:
            opens.append(result.reason.rstrip("。"))
    if without := [report for report in own if report.kind == "Kappa" and not report.overall and len(report.kappas) > 1]:
        notes.append(f"{without[0].label}{'等' + str(len(without)) + '份Kappa研究' if len(without) > 1 else ''}没有总体Kappa，已按0.75逐项核对各评价者的分项值；请供应商在报告中补充总体Kappa")
    suite_level = read.mine(main)
    reports = read.all_reports(ctx)
    # With a plan in the batch, a Cg/Cgk report writing no gauge number counts as absent here (product owner,
    # 2026-12-06): no defect of this clause lands on it; its gauge's defects go to that gauge's GR&R or Kappa report,
    # else to the plan's file.
    voided = {id(report) for report in reports if plan and _unnumbered_cgk(report, plan)}
    void = lambda report: id(report) in voided  # noqa: E731
    elsewhere: list[str] = []  # Defects of other files' gauges: not in this file's scope.
    # A suite without any plan table fails in every one of its files (product owner, 2026-11-24).
    if not plan:
        if scanned:
            opens.append(f"同批次《{'》《'.join(scanned)}》有读不清的扫描页（没有文字层，或量具表列头看不清），尚不能确认是否有测量系统分析计划表")
        else:
            failures.append("文件内及同批次文件中没有测量系统分析计划表")
    if suite_level:
        if not any(report.kind in ("GRR", "Kappa") for report in reports):
            if any(read.unread_pages(item) for item in read.suite()):
                opens.append("套件包含扫描页，不能仅根据文本提取断定缺少GR&R或Kappa报告")
            else:
                failures.append("文件内及同批次文件中没有重复性及再现性（GR&R）报告或Kappa报告")
    groups: dict[tuple[str, str, tuple[str, ...], str], list[PlanRow]] = {}
    for row in plan:
        gauge = row.gauge
        where = f"《{original_name(row.item)}》{row.place if row.place is not None else f'“{row.sheet}”第{row.row}行'}"
        key = gauge_family(gauge) or _c(gauge)
        if UNREADABLE in gauge:
            # A name the transcription could not read is no gauge without a report: the item is not audited.
            opens.append(f"{where}量具名称看不清（扫描页机器两次转写不一致），该项未审，需对照原件")
            continue
        if not _c(gauge) or _c(gauge) in _PLACEHOLDERS:
            if suite_level:
                opens.append(f"{where}量具名称{'为空' if not _c(gauge) else '为占位词“' + gauge + '”'}，该项未审")
            continue
        if gauge_kind(gauge) == "mixed":
            if read.mine(read.gauge_file(ctx, key, "", main, void)):
                opens.append(f"{where}量具名称“{gauge}”跨计数型与计量型，无法判定属哪一类，需人工判断")
            continue
        groups.setdefault((key, row.part_number, row.part_candidates, row.values.get("特性名称", "")), []).append(row)
    # A passing sibling never authenticates this file's own study.
    for report in own:
        if report.kind in ("GRR", "Kappa") and not report.names and not _c(report.characteristic):
            # The report's own defect: with neither key written it matches no plan row, so this item is not audited.
            opens.append(f"{report.label}没有写量具名称，也没有写所判特性，对不上计划表的任何一行，该项未审；请在本报告写明量具名称和所判特性")
            # What the SQE settles is the report's own result; which plan row it is the study of is the supplier's to
            # write (this clause's finding on the plan row says so), not asked here. What was read of it is said.
            read_of = []
            if report.kind == "Kappa" and not report.overall and len(report.kappas) > 1:
                # The values by what the original heads them with, against 0.75.
                low = [value for value in report.kappas if value < LIMITS.minimum_kappa]
                read_of.append(f"报告没有总体 Kappa，{_kappa_values(report)}" + ("都不低于 0.75" if not low else f"有{len(low)}个低于 0.75"))
            if said := _conclusions(report):
                read_of.append(said)
            ask = report.label + (f"：{'；'.join(read_of)}。" if read_of else "") + "这份报告自身的结果是否合格？"
            # At the cells the question asks about: what the report says it is (part number, gauge) through its values
            # and conclusions, one range.
            if asked := read.question(f"report-row:{report.label}", ask, *report.identity_cells, *report.result_cells, *report.study_cells, span=True):
                questions.append(asked)
            continue
        plan_matches = [(part, others, feature) for (_key, part, others, feature), rows in groups.items() if report.named(rows[0].gauge)]
        if not plan_matches or report.kind not in ("GRR", "Kappa"):
            continue
        same_part = [feature for part, _others, feature in plan_matches if report.subject_codes == {part}]
        if not same_part:
            code = next(iter(report.subject_codes)) if len(report.subject_codes) == 1 else None
            # A plan header writing several numbers leaves the plan's part undetermined (product owner, 2026-12-04): a
            # report whose part differs from every one of them is still proven another part's study.
            if code and all((code not in others) if others else (part and _c(part) not in _PLACEHOLDERS | _DECLARED_NA) for part, others, _ in plan_matches):
                headed = sorted({number for _part, others, _ in plan_matches for number in others})
                failures.append(f"{report.label}所写零件号{code}与计划中该量具的零件号不符" + (f"（计划表头写{'、'.join(headed)}，报告零件号与每一个都不同）" if headed else ""))
                expected = {part for part, others, _ in plan_matches if part and not others}
                if len(expected) == 1 and not headed:
                    wanted_part = next(iter(expected))
                    required = [
                        src
                        for (_key, part, others, _feature), candidates in groups.items()
                        if part == wanted_part and not others and report.named(candidates[0].gauge)
                        for row in candidates
                        for src in read.located_fields(row, "零件号")
                    ]
                    actual = read.cited_observations(report, "part", (code,))
                    # One exact pair suffices only when this is the only expected identity for the gauge.
                    if required and actual and required[0].locator != actual[0].locator:
                        local_points.append(
                            MismatchPoint(
                                point_id=f"{report.where}/part",
                                field="同量具的零件号",
                                expected_role="测量系统计划",
                                actual_role="本报告",
                                expected=wanted_part,
                                actual=code,
                                sources=(required[0], actual[0]),
                            )
                        )
                        covered_failures += 1
            elif code and (listed := next((others for _part, others, _ in plan_matches if code in others), ())):
                opens.append(f"{report.label}所写零件号{code}是计划表头所写{'、'.join(listed)}之一，计划的零件号定不下来，不能确认它对应的计划行")
            else:
                opens.append(f"{report.label}未能唯一核实对应计划行的零件号")
        else:
            checks = [plan_feature_match(feature, report) for feature in same_part]
            if any_of(checks) is not True:
                if None in checks:
                    opens.append(f"{report.label}所判特性未能与同零件、同量具的计划行明确对应")
                else:
                    failures.append(f"{report.label}未写出与同零件、同量具计划行匹配的特性")
    matched_here: list[str] = []
    for (key, part, others, feature), rows in groups.items():
        for row in rows:
            for field in ("零件号", "特性名称", "量具名称", "量具编号"):
                if field in row.fields:
                    read.named(row.fields[field])
        gauge = rows[0].gauge
        kind = gauge_kind(gauge)
        if kind == "unknown":
            kind = declared_kind(row.values.get("_gauge_type", "") for row in rows)
        counting = kind == "counting"
        wanted = "Kappa" if counting else "GRR"
        candidates = [r for r in reports if r.kind == wanted and r.named(gauge)]
        readings = [(r, plan_feature_match(feature, r)) for r in candidates if r.subject_codes == {part}]
        matched = [r for r, ok in readings if ok is True]
        # With an undetermined plan part, only a study whose part is one of the header's numbers (or unwritten) is open.
        undetermined = [r for r in candidates if not r.subject_codes or r.subject_codes & set(others)] if others else []
        unknown = (
            (bool(undetermined) if others else not part or _c(part) in _DECLARED_NA | _PLACEHOLDERS)
            or not feature
            or _c(feature) in _PLACEHOLDERS
            or bool(scanned)
            or any(not r.subject_codes or (part in r.subject_codes and len(r.subject_codes) > 1) for r in candidates)
            or any(ok is None for _, ok in readings)
        )
        ctx.record_execution()  # Match the specific part, gauge and characteristic before counting reports.
        distinct = {r.signature for r in matched}
        where = "、".join(row.where or f"第{row.row}行" for row in rows)
        label = "以评价者为对象的Kappa研究" if counting else "GR&R报告"
        owner = read.gauge_file(ctx, key, wanted, main, void)
        defect = ""
        shortfall = False
        near: list[Report] = []
        # Without any study of the required kind naming this gauge, the missing study is proven whatever the row's part or characteristic.
        if not matched and unknown and (candidates or scanned):
            if read.mine(owner):
                if undetermined:
                    opens.append(f"计划表{where}“{gauge}”的零件号定不下来（表头写{'、'.join(others)}），{'、'.join(r.label for r in undetermined[:2])}所写零件号是其中之一或未写，未能核实对应关系")
                else:
                    opens.append(f"计划表{where}“{gauge}”未能核实同一零件号及所判特性“{feature}”的报告")
            continue
        if not matched:
            near = [r for r in reports if r.named(gauge) and not void(r)]
            why = ""
            if near:
                kinds = {"GRR": "GR&R报告", "Kappa": "Kappa研究", "Attr": "计数型分析（无Kappa值）", "Cgk": "Cg/Cgk报告"}
                described = []
                for r in near[:3]:
                    said = "“" + r.characteristic + "”" if _c(r.characteristic) else "未写"
                    described.append(f"{r.label}为{kinds[r.kind]}，零件号{'、'.join(sorted(r.subject_codes)) or '未写'}，所判特性{said}")
                why = "（同名报告：" + "；".join(described) + "）"
            defect = f"计划表{where}“{gauge}”（零件号{rows[0].values.get('零件号') or '未写'}）没有零件号与量具名称匹配、且写明所判特性的{label}{why}"
        else:
            # Each distinct gauge number is one gauge; copies of the plan in several files count every number any of
            # them writes (product owner, 2026-12-06).
            ids = {number for row in rows for number in (row.copy_numbers or {row.values.get("量具编号", ""): ()})}
            copies = [(row, row.copy_numbers) for row in rows if row.copy_numbers]
            inconsistent_plans = len({(r.sheet, r.values.get("序号")) for r in rows}) < len(rows) and len({original_name(r.item) for r in rows}) > 1
            if len(rows) > 1 and (inconsistent_plans or any(not v or _c(v) in _PLACEHOLDERS | _DECLARED_NA for v in ids) or (len(distinct) < len(ids) and len(matched) >= len(ids))):
                if read.mine(owner):
                    opens.append(f"计划表{where}“{gauge}”的台数或独立研究份数未能确认")
                continue
            if len(distinct) < len(ids):
                if unknown and read.mine(owner):
                    opens.append(f"计划表{where}“{gauge}”的报告份数未能核实")
                    continue
                shortfall = True
                defect = f"同类量具报告份数不足：计划表列出{len(ids)}台“{gauge}”（{where}），匹配的{label}只有{len(distinct)}份"
                if copies:
                    written = "；".join(f"{row.where or f'第{row.row}行'}：" + "，".join(f"《{'》《'.join(files)}》写{number}" for number, files in numbers.items()) for row, numbers in copies)
                    defect += (
                        f"（计划表在同批几份文件里各有一份副本，各副本写的量具编号不一致：{written}；各副本里出现过的每个不同编号各算一台，台数因此增多。"
                        f"请核对各副本的量具编号并改成一致，或为另一编号的量具补{label}）"
                    )
        titles = Counter(_c(r.where) for r in matched)
        if not defect and len(distinct) > 1 and any(n > 1 for n in titles.values()) and len({_c(n) for r in matched for n in r.numbers}) < len(matched) and read.mine(owner):
            notes.append(f"计划表{where}“{gauge}”的{len(matched)}份{label}名称相同，已按评价者、样本或测量日期不同分别计数；请报告按量具编号命名")
        if read.mine(owner):
            if defect:
                failures.append(defect)
                operands = tuple(src for row in rows for src in read.located_fields(row, "零件号", "量具名称", "特性名称", "量具编号"))
                paired = len(local_points)
                # A plan alone cannot prove the absence or number of other people's studies.
                # Attach only a failed pairing whose two sides can actually be shown.
                for index, (candidate, matches_feature) in enumerate(readings):
                    refs = read.cited_observations(candidate, "feature", candidate.studied)
                    part_refs = read.cited_observations(candidate, "part", (part,))
                    if not matched and matches_feature is False and operands and refs and part_refs:
                        point = condition_failure(
                            point_id=f"{key}/{part}/{feature}/{where}/{index}",
                            requirement=f"有零件号、量具名称与计划行相同，且写明所判特性“{feature}”的{label}",
                            observation=f"计划行特性为“{feature}”，同零件号同量具的{_studied('所判特性', candidate.studied)}",
                            sources=(*operands, *part_refs, *refs),
                        )
                        if point:
                            local_points.append(point)
                # What the supplier sees, in plain words: what the plan and the studies write, and what to make of it.
                plain: tuple[str, str, str, tuple[EvidenceSource, ...]] | None = None
                if shortfall and copies:
                    # Each row's copies once; a row named again only when the plan lists the gauge on several rows.
                    written = "；".join(
                        (f"{row.where or f'第{row.row}行'}：" if len(copies) > 1 else "") + "，".join(f"《{'》《'.join(files)}》写{number}" for number, files in numbers.items())
                        for row, numbers in copies
                    )
                    # The number each matched study writes, where it was read: which copy of the plan disagrees with it.
                    studied = [(study, read.cited_observations(study, "number", study.numbers)) for study in matched if study.numbers]
                    said = "；".join(dict.fromkeys(f"{study.label}的{label}写{'、'.join(dict.fromkeys(study.numbers))}" for study, cells in studied if cells))
                    plain = (
                        f"{where}-copies",
                        f"各份计划表{where}“{gauge}”的量具编号改成一致；确有另一台的，为它补{label}",
                        f"计划表{where}“{gauge}”的量具编号各份写得不一样：{written}" + (f"；{said}" if said else ""),
                        (
                            *read.place_sources(place for row in rows for places in row.copy_places.values() for place in places),
                            *(src for study in matched for src in read.report_sources(study)),
                            *(src for _study, cells in studied for src in cells),
                        ),
                    )
                elif not matched and len(local_points) == paired:
                    shown = {"GRR": "GR&R报告", "Kappa": "Kappa研究", "Attr": "计数型分析，没有Kappa值", "Cgk": "Cg/Cgk报告"}
                    studies = list(
                        dict.fromkeys(
                            f"{study.label}是{shown[study.kind]}，零件号写{'、'.join(sorted(study.subject_codes)) or '空着'}，"
                            + (
                                f"所判特性写“{study.characteristic}”"
                                if _c(study.characteristic)
                                # A gauge name written with more than the gauge (「塞规5.6-5.8mm」) is said as written.
                                else f"量具名称写“{study.names[0]}”，没有单独写所判特性"
                                if study.names and _c(study.names[0]) != _c(gauge)
                                else "没写所判特性"
                            )
                            for study in near[:3]
                        )
                    )
                    # A study of the required kind writing neither gauge nor characteristic matches no plan row: named
                    # with what it writes, so the supplier sees it may be this row's study, its gauge and characteristic
                    # unwritten.
                    blank = [
                        study
                        for study in reports
                        if study.kind == wanted and not study.names and not _c(study.characteristic) and (not study.subject_codes or study.subject_codes == {part}) and not void(study)
                    ][:2]
                    studies += [f"{study.label}是{shown[study.kind]}，零件号写{'、'.join(sorted(study.subject_codes)) or '空着'}，没写量具名称和所判特性，对不上这一行" for study in blank]
                    # A plan with copies in the suite's other files writes the part number in each: every copy is named
                    # and changed, not only the row of one of them.
                    copies_at = read.place_sources(place for row in rows for place in row.copy_parts)
                    plans = "各份计划表" if copies_at else f"计划表{where}"
                    change = "各份计划表的零件号都改过来" if copies_at else "计划行也改过来"
                    # When the batch's files write other part numbers too, the plan row's may be another part's: the
                    # study is told to write the part handed in and the plan to match it, not to copy the row.
                    numbered = f"零件号写本次送审零件的零件号（{plans}写的是{part}，若不是本次送审的零件号，{change}）" if _c(part) and written_parts(part) else "零件号与计划行一致"
                    # With a blank study of the kind in the batch, it is either completed or another study made.
                    blank_files = "".join(dict.fromkeys(f"《{study.file}》" for study in blank))
                    plain = (
                        f"{where}-study",
                        f"在{blank_files}写明量具“{gauge}”和所判特性（或者为“{gauge}”另做一份{label}，量具名称与计划行一致，写明所判特性），{numbered}"
                        if blank
                        else f"为“{gauge}”做{label}，{numbered}，量具名称与计划行一致，写明所判特性"
                        if _c(part) and written_parts(part)
                        else f"为“{gauge}”做{label}，零件号、量具名称与计划行一致，写明所判特性",
                        # The plan row's part number is said too: the supplier makes the study's match it.
                        f"计划表{where}“{gauge}”" + (f"写零件号{part}" if _c(part) else "") + ("；" if _c(part) else "：") + ("；".join(studies) if studies else f"没有对应的{label}"),
                        # A blank study at the cell writing its part number: what is filled in it sits beside it.
                        (
                            *operands,
                            *copies_at,
                            *(src for study in near[:3] for src in read.report_sources(study)),
                            *(src for study in blank for src in read.cited_observations(study, "part", study.subject_codes) or read.report_sources(study)),
                        ),
                    )
                if plain and (point := condition_failure(point_id=f"{key}/{part}/{plain[0]}", requirement=plain[1], observation=plain[2], sources=plain[3])):
                    local_points.append(point)
                    covered_failures += 1
            else:
                matched_here.append(f"计划表{where}“{gauge}”有{len(distinct)}份零件号、量具名称匹配且写明所判特性的{label}（{'、'.join(dict.fromkeys(r.label for r in matched))}）")
        elif defect:
            elsewhere.append(f"“{gauge}”的问题写在《{original_name(owner)}》的意见里")
    if elsewhere:
        notes.append("计划表中" + "；".join(elsewhere))
    tail = ("提示：" + "；".join(notes[:4]) + "。") if notes else ""
    if failures:
        return diagnosed(ng("；".join(failures[:5]) + ("等" if len(failures) > 5 else "") + "。" + tail, None), *local_points, complete=len(failures) == covered_failures and not opens)
    if opens:
        return unable("；".join(opens[:4]) + "，需人工复核。" + tail, None, fact_questions=tuple(questions))
    done = []
    if passed:
        done.append("本文件报告" + "；".join(passed))
    done.extend(matched_here)
    if not done:
        if elsewhere or (underlying and all(report.kind == "Cgk" for report in underlying)):
            ctx.record_execution()  # The original or a scoped comparison establishes the local boundary.
            done.append("本文件没有GR&R或Kappa报告，已核对没有归本文件的量具缺陷")
        else:
            return unable("尚不能核实本文件对应的报告或量具，不按空结果通过。" + tail, None)
    if absent := [report for report in underlying if void(report)]:
        done.append(f"{'、'.join(report.label for report in absent)}为Cg/Cgk报告，“测量设备”区没写量具编号，本条按不存在处理，不在它上面记本条的缺陷")
    if read.doc.path.suffix.lower() == ".pdf" and ctx.workbook is None:
        # No translated table is needed when this original supplies only readable studies and another original supplies their plan rows.
        if suite_level or not own or read.unread_pages() or read.pdf_mentions("测量系统分析计划", "MSA计划"):
            return unable("PDF原件未能读出计划表，且不能确认仅凭报告原页和同批次计划已覆盖本文件，需人工复核。", None)
        for report in own:
            if report.kind not in ("GRR", "Kappa") or not report.pdf_evidence:
                return unable(f"{report.label}原页未取得足以判定的报告证据，需人工复核。", None)
            matching = next(
                (
                    row.place
                    for (_key, part, _others, feature), rows in groups.items()
                    for row in rows
                    if not read.mine(row.item) and all_of((report.named(row.gauge), report.subject_codes == {part}, plan_feature_match(feature, report))) is True
                ),
                None,
            )
            if matching is None:
                return unable(f"{report.label}未能从原页和同批次计划核实零件号、量具与特性，需人工复核。", None)
            read.named(matching)
    return ok("；".join(done) + "。" + tail, None)


@clause("MSA:3", title="PGQP1重要特性计数型量具的Kappa独立文件", formats=FORMATS, read=read_msa)
def clause_3(read: MsaFacts) -> Verdict:
    ctx = read.scope
    plans = read.batch_files(_PGQP1)
    if not plans:
        read.need("采购件质量计划（PGQP1）")
        return ng("同批次没有包含PGQP1表的《采购件质量计划》文件。", None)
    if len(plans) > 1:
        return unable("同批次有多份采购件质量计划，尚不能确定按哪一份核对，需人工复核。", None)
    rows, parts, sheets = read.pgqp1_rows(ctx, plans[0], exact_part=True)
    plan_gap = read.facts.coverage_gap(plans[0])
    if not sheets:
        return unable(f"尚不能确认是否包含PGQP1表：{plan_gap}", None) if plan_gap else ng("同批次《采购件质量计划》中没有PGQP1表。", None)
    counting, mixed = [], []
    for row, name, special, gauge in rows:
        kind = gauge_kind(gauge)
        if kind in {"mixed", "unknown"}:
            mixed.append(f"第{row}行“{name}”测量设备“{gauge}”")
        elif kind == "counting" and any(term in _c(gauge) for term in ("通止规", "塞规", "塞尺", "检具", "环规", "螺纹规", "计数型", "p/g", "pluggauge")):
            counting.append((row, name, special, gauge))
    if not counting:
        if plan_gap:
            return unable(f"PGQP1的计数型量具范围尚未核实：{plan_gap}", None)
        if mixed:
            return unable("PGQP1" + "；".join(mixed[:3]) + "写法看不出是否属计数型，需人工判断。", None)
        return ok("PGQP1重要特性中没有通止规、塞规、塞尺等计数型量具项目，本条无判定对象。", None)
    if len(parts) != 1:
        return unable(f"采购件质量计划PGQP1的零件号未能唯一读取（读到：{'、'.join(sorted(parts)) or '无'}），尚不能确认同零件号的Kappa文件，需人工复核。", None)
    part = next(iter(parts))
    kappas = [report for report in read.all_reports(ctx) if report.kind == "Kappa"]
    same = [report for report in kappas if report.subject_codes == {part}]
    uncertain = [r for r in kappas if not r.subject_codes or len(r.subject_codes) > 1 and part in r.subject_codes]
    missing = []
    points: list[DiagnosticPoint | None] = []
    study_gaps = [f"PGQP1的计数型量具范围尚未核实：{plan_gap.rstrip('。')}"] if plan_gap else []
    report_gap = any(read.unread_pages(item) for item in read.suite())
    for row, name, special, gauge in counting:
        terms = {_c(name), _c(special)} - _PLACEHOLDERS - {"sc", "cc", "kc", ""}
        covered = [report for report in same if terms & {_c(v) for v in report.studied}]
        if covered:
            read.cite_report(covered[0])
            continue
        # A Kappa study that states no characteristic does not "载明覆盖该量具所判特性": it covers none.
        if report_gap or uncertain:
            study_gaps.append(f"第{row}行的Kappa报告范围、件号或所判特性未能核实")
            continue
        if not covered:
            if not kappas:
                why = "同批次没有Kappa研究"
            elif not same:
                why = f"同批次没有零件号为{part}的Kappa研究"
            else:
                why = f"零件号为{part}的Kappa研究（{'、'.join(r.label for r in same[:3])}）没有载明该特性"
            observation = f"PGQP1第{row}行“{name}”（{special}）使用{gauge}，{why}"
            missing.append(observation)
            sources = read.feature_witness(f"PGQP1第{row}行", name, special, gauge)
            # Each negative comparison needs both operands. An unlocated/missing study is
            # still a supply obligation, not a per-cell defect or authority to disclose a filename.
            shown = "或".join(f"“{v}”" for v in dict.fromkeys((name, special)) if _c(v) in terms)
            for index, candidate in enumerate(same):
                compared = read.cited_observations(candidate, "feature", candidate.studied)
                candidate_part = read.cited_observations(candidate, "part", (part,))
                if sources and compared and candidate_part and shown:
                    points.append(
                        condition_failure(
                            point_id=f"{part}/{row}/{name}/{gauge}/candidate/{index}",
                            requirement=f"有零件号为{part}、载明所判特性{shown}的Kappa独立文件（以评价者为对象）",
                            observation=f"{shown}用“{gauge}”判定，零件号为{part}的Kappa{_studied('所判特性', candidate.studied)}",
                            sources=(*sources, *candidate_part, *compared),
                        )
                    )
    if mixed:
        study_gaps.append("PGQP1" + "；".join(mixed[:2]) + "写法看不出是否属计数型，需人工判断")
    tail = "另有待复核：" + "；".join(study_gaps) + "。" if study_gaps else ""
    if missing:
        read.need("Kappa报告", part=part)
        return diagnosed(ng("；".join(missing[:4]) + ("等" if len(missing) > 4 else "") + "。" + tail, None), *points)
    if study_gaps:
        return unable("；".join(study_gaps) + "。", None)
    return ok(f"PGQP1重要特性中{len(counting)}个计数型量具项目均有同零件号{part}、载明所判特性的Kappa研究。", None)


def _quoted(values) -> str:
    return "、".join(f"“{value}”" for value in dict.fromkeys(values) if _c(value))


def _studied(what: str, values) -> str:
    """What the compared study writes for ``what``, or that it writes nothing there."""
    return f"研究{what}为{quoted}" if (quoted := _quoted(values)) else f"研究没有写{what}"


def _located_rows(groups: dict[tuple[str, str, str], set[int]]) -> str:
    """Show every affected row while describing repeated findings only once."""
    locations = []
    for (sheet, operation, method), rows in groups.items():
        spans: list[tuple[int, int]] = []
        for row in sorted(rows):
            if spans and row == spans[-1][1] + 1:
                spans[-1] = (spans[-1][0], row)
            else:
                spans.append((row, row))
        positions = "、".join(str(first) if first == last else f"{first}–{last}" for first, last in spans)
        locations.append(f"“{sheet}”第{positions}行（{operation}／{method}）")
    return "、".join(locations)


# 出货检验／GP12 类工序, including 终检／最终检验 written without either word.
_OUTGOING = ("出货检验", "gp12", "终检", "最终检验")


@clause("MSA:4", title="控制计划出货检验/GP12人为检测的Kappa独立文件", formats=FORMATS, read=read_msa)
def clause_4(read: MsaFacts) -> Verdict:
    ctx = read.scope
    plans = read.batch_files(_CP)
    if not plans:
        read.need("控制计划")
        return ng("同批次没有《控制计划》。", None)
    requirements: list[Verdict] = []
    for plan in plans:
        prefix = f"《{original_name(plan)}》："
        try:
            row_count, named, rows = read.operation_rows(plan, control_plan, "控制计划", "控制计划区", "工序名称", "评价测量技术")
        except GuardStop as stop:
            if stop.status != "UNABLE":
                raise
            requirements.append(unable(prefix + stop.message, None))
            continue
        if gap := read.facts.coverage_gap(plan):
            requirements.append(unable(prefix + gap, None))
        if not row_count or not named:
            reason = "控制计划中未读到评价测量技术行，尚不能确认出货检验/GP12工序是否有人为检测" if not row_count else "控制计划缺工序名称列，属文件结构问题，不能当作没有出货检验工序"
            requirements.append(unable(prefix + reason, None))
            continue
        manual = [
            (outgoing, entry)
            for entry in rows
            if (outgoing := next((name for name in entry.owners if any(term in _c(name) for term in _OUTGOING)), "")) and any(term in _c(entry.text) for term in _HUMAN)
        ]
        if not manual:
            requirements.append(ok(prefix + "提示：本批次控制计划未发现出货检验/GP12工序，或该类工序没有人工、目视、目测等人为检测方法（客观无检测对象，按条文判通过）", None))
            continue
        try:
            part = read.plan_part(ctx, plan)
        except GuardStop:
            part = None
        if part is None:
            requirements.append(unable(prefix + "控制计划未能读出唯一的零件号，尚不能确认同零件号的Kappa文件", None))
            continue
        all_kappas = [r for r in read.all_reports(ctx) if r.kind == "Kappa"]
        kappas = [r for r in all_kappas if r.subject_codes == {part}]
        unresolved_part = any(not r.subject_codes or (len(r.subject_codes) > 1 and part in r.subject_codes) for r in all_kappas)
        missing_rows: dict[tuple[str, str, str], set[int]] = defaultdict(set)
        uncertain_rows: dict[tuple[str, str, str], set[int]] = defaultdict(set)
        traced = []
        witnesses: dict[tuple[str, str, str], list[EvidenceSource]] = defaultdict(list)
        for operation, entry in manual:
            read.named(entry.place)
            for position in entry.owner_places:
                read.named(position)
            method, row = entry.text, entry.row
            exact = next((r for r in kappas if any(_c(name) in {"综合检具", _c(method)} for name in r.names)), None)
            # A matching Kappa file counts as present whatever its conclusion (its result is judged under MSA:2).
            witness = exact or next((r for r in kappas if any(term in _c(r.title) for term in ("出货", *_OUTGOING))), None)
            if witness is not None:
                read.cite_report(witness)
                if exact is None:
                    traced.append((row, method, witness.label))
            else:
                gaps = uncertain_rows if len(entry.owners) > 1 or unresolved_part else missing_rows
                key = entry.sheet, operation, method
                gaps[key].add(row)
                if entry.place.cell:
                    witnesses[key].append(read.facts.cite(*entry.place.cell))
                witnesses[key].extend(read.facts.cite(*position.cell) for position in entry.owner_places if position.cell)
        success = "控制计划出货检验/GP12的人为检测均有同零件号的Kappa文件覆盖"
        if traced:
            positions = "、".join(f"第{row}行“{method}”" for row, method, _label in traced[:4]) + (f"等{len(traced)}行" if len(traced) > 4 else "")
            success += f"；留痕提示：{positions}由{traced[0][2]}覆盖（报告标题指向出货检验/GP12检验人员，与工序名未逐字一致）"
        findings = []
        if missing_rows:
            read.need("Kappa报告", part=part)
            absent = ng(f"{_located_rows(missing_rows)}：同批次没有零件号为{part}、量具名称相同或为综合检具、或能对应到该工序检验人员的Kappa独立文件", None)
            comparisons = []
            for key, row_ids in missing_rows.items():
                sheet, op, method = key
                for index, candidate in enumerate(kappas):
                    gauge_refs = read.cited_observations(candidate, "gauge", candidate.names)
                    part_refs = read.cited_observations(candidate, "part", (part,))
                    if witnesses[key] and gauge_refs and part_refs:
                        comparisons.append(
                            condition_failure(
                                point_id=f"{plan.audit_id}/{sheet}/{op}/{method}/candidate/{index}",
                                requirement=f"有零件号为{part}、量具名称为“{method}”或“综合检具”，或以“{op}”检验人员为分析对象的Kappa独立文件",
                                observation=f"“{op}”用“{method}”检测，零件号为{part}的Kappa{_studied('量具名称', candidate.names)}",
                                sources=(*witnesses[key], *part_refs, *gauge_refs),
                            )
                        )
            findings.append(diagnosed(absent, *comparisons))
        if uncertain_rows:
            problem = "尚不能确定工序归属或候选Kappa研究的件号"
            unresolved = unable(f"{_located_rows(uncertain_rows)}：{problem}", None)
            gaps_at = [
                UnreadPoint(point_id=f"{plan.audit_id}/{sheet}/{op}/{method}", scope=_located_rows({key: row_ids}), reason=problem, sources=tuple(witnesses[key])) if witnesses[key] else None
                for key, row_ids in uncertain_rows.items()
                for sheet, op, method in (key,)
            ]
            findings.append(diagnosed(unresolved, *gaps_at))
        checked = rule_all(*findings) if findings else ok(success, None)
        requirements.append(replace(checked, reason=prefix + checked.reason))
    return rule_all(*requirements)


@clause("MSA:5", title="Cg/Cgk评定区两个指数均不低于1.33", formats=FORMATS, read=read_msa)
def clause_5(read: MsaFacts) -> Verdict:
    ctx = read.scope
    name = original_name(read.target)
    groups, requirement, judged = read.cgk_blocks(ctx)
    terms = ("cgk", "能力指数", "capabilityindex")
    sheets = ctx.workbook.worksheets if ctx.workbook is not None else ()
    written = [_c(cell.value) for ws in sheets for row in ws.iter_rows() for cell in row if cell.value not in (None, "")]
    # The heading: a sheet title or its first rows.
    heading = [_c(ws.title) for ws in sheets] + [_c(cell.value) for ws in sheets for row in ws.iter_rows(max_row=5) for cell in row if cell.value not in (None, "")]
    header = any(term in _c(name) for term in terms) or any(term in text for text in heading for term in terms) or bool(groups)
    if not groups and read.pdf_mentions("Cgk"):
        return unable("PDF原件文字层提到Cgk，检查程序尚不能从PDF读出Cg/Cgk评定区，需人工复核。", None)
    if not header:
        if pages := read.unread_pages():
            return unable(f"原件第{'、'.join(map(str, pages))}页没有文字层，尚不能确认是否含Cg/Cgk评定区，需人工复核。", None)
        return na("不适用：本文件不是含Cg/Cgk评定区的测量能力报告（文件名、工作表名和表头均无Cgk、能力指数、Capability Index）。", None)
    if not groups:
        if pages := read.unread_pages():
            return unable(f"原件第{'、'.join(map(str, pages))}页没有文字层，尚不能读出Cg/Cgk评定区，需人工复核。", None)
        if any(re.search(r"cgk?(?![a-z])", text) for text in written):
            return unable(f"《{name}》写有Cg/Cgk，但检查程序未能按“Cg/Cgk 标签＋实测值”读出评定区，需人工复核。", None)
        return ng(f"《{name}》属Cg/Cgk测量能力报告，但文件中没有Cg与Cgk评定区。", None)
    threshold = Decimal("1.33")
    other = [value for value in requirement if value != threshold]
    observed = []
    if other:
        observed.append(unable(f"文件自带要求行的阈值为{'、'.join(map(str, other))}，与1.33不同，登记冲突交客户裁决。", None))
    for cg, cgk, where, sources in groups:
        ctx.record_execution()
        pair = {"Cg": cg, "Cgk": cgk}
        absent = [label for label, value in pair.items() if value is None]
        if absent:
            # The required pair is incomplete under either threshold.
            observed.append(ng(f"{where}缺少{'、'.join(absent)}的实测值（空白、只有标签或公式未算出）", None))
        elif not other:
            low = [f"{label}={_fmt(value)}" for label, value in pair.items() if value is not None and value < threshold]
            points = [
                minimum_violation(point_id=f"{where}/{label}", field=label, value=value, minimum=threshold, rule_quote="两个指数均须 ≥ 1.33", unit="无量纲", source=source)
                for (label, value), source in zip(pair.items(), sources)
                if value is not None and value < threshold
            ]
            observed.append(
                diagnosed(
                    require(
                        not low,
                        passed=f"{where}Cg={_fmt(cg)}、Cgk={_fmt(cgk)}",
                        failed=f"{where}{'、'.join(low)}，低于{threshold}",
                        unknown="评定区未核实。",
                    ),
                    *points,
                    complete=bool(low),
                )
            )
    decision = rule_all(*observed, passed="；".join(result.reason for result in observed) + f"，均不低于{threshold}。")
    acceptable = decision.status == "PASS"
    if not other and judged is not None and judged != acceptable:
        decision = replace(decision, reason=decision.reason + f"；登记冲突：文件“测量系统是否合适”栏标“{'是' if judged else '否'}”，与实测值{'不' if judged else ''}达标矛盾，以实测值为准")
    return decision


def _kappa_values(report: Report) -> str:
    """A Kappa report's values by the row they are written in, each row named by the pairs its columns head
    (「A*B」 is two appraisers, 「A*Ref」 an appraiser against the reference): 「评价者两两之间的 Kappa（C74、E74、G74）都是 1」."""
    cells = [(value, cell) for value, cell in report.observations.get("Kappa", ()) if isinstance(cell, tuple) and len(cell) == 3]
    if len(cells) != len(report.kappas):
        return ""
    rows: dict[tuple[int, int], list[tuple[Decimal, tuple]]] = {}
    for value, cell in cells:
        rows.setdefault((id(cell[0]), cell[1]), []).append((value, cell))
    said = []
    for found in rows.values():
        heads = [_c(cell[0].cell(cell[1] - 1, cell[2]).value) if cell[1] > 1 else "" for _value, cell in found]
        if all(re.fullmatch(r"[a-z]\*(ref|基准|标准)", head) for head in heads):
            what = "各评价者与基准的 Kappa"
        elif all(re.fullmatch(r"[a-z]\*[a-z]", head) for head in heads):
            what = "评价者两两之间的 Kappa"
        else:
            what = f"第{found[0][1][1]}行的 Kappa"
        at = "、".join(ref(cell[1], cell[2]) for _value, cell in found)
        values = {value for value, _cell in found}
        said.append(f"{what}（{at}）都是 {found[0][0]}" if len(values) == 1 else f"{what}（{at}）分别是 {'、'.join(str(value) for value, _cell in found)}")
    return "；".join(said) + "，"


def _conclusions(report: Report) -> str:
    """The conclusion fields read of a report, each wording with its cells (only those read): 「读到结论栏 C75、C81 写“Good”，
    C108 写“PASS”」."""
    found: dict[str, list[str]] = {}
    for value, cell in report.observations.get("conclusion", ()):
        if isinstance(cell, tuple) and len(cell) == 3 and str(value).strip():
            found.setdefault(str(value).strip(), []).append(ref(cell[1], cell[2]))
    return "读到结论栏 " + "，".join(f"{'、'.join(cells)} 写“{value}”" for value, cells in found.items()) if found else ""


def _feature_list_facts(read: MsaFacts, ctx: Any, lists: list[Any]) -> str:
    """What the SQE needs to settle which list rows count, as read: the part numbers the suite's plan writes and where,
    and the part numbers each list's rows write and where. Nothing when they cannot be read."""
    unwritten = _PLACEHOLDERS | _DECLARED_NA
    try:
        plan_rows = [row for item in read.suite() for row in read.plans(ctx, item)[0]]
    except GuardStop:
        plan_rows = []
    parts: dict[str, list[PlanRow]] = {}
    for row in plan_rows:
        for number in (row.part_number, *row.part_candidates):
            if _c(number) and _c(number) not in unwritten:
                parts.setdefault(number.strip(), []).append(row)
    said = []
    for number, rows in sorted(parts.items()):
        first = rows[0]
        lines = sorted({row.row for row in rows if row.item is first.item and row.sheet == first.sheet})
        span = f"第{lines[0]}～{lines[-1]}行" if len(lines) > 1 else f"第{lines[0]}行"
        said.append(f"{number}（《{original_name(first.item)}》“{first.sheet}”{span}）")
    # A plan or a mixed master list may write scores of part numbers: a few are named, the rest counted (a question is short).
    text = f"本套件测量系统分析计划表写的零件号是{_some(said)}" if said else "本套件测量系统分析计划表没有写零件号"
    for item in lists:
        try:
            found = read.list_rows(ctx, item)
            found = read.list_rows(ctx, item, equipment=False) if found is None else found
        except GuardStop:
            found = None
        written = sorted({raw.strip() for _where, raw, *_ in found or () if _c(raw) and _c(raw) not in unwritten})
        lines = sorted(int(m.group(1)) for where, *_ in found or () if (m := re.search(r"第(\d+)行$", where)))
        if not written or not lines:
            continue
        has = "有" if set(written) & set(parts) else "没有"
        text += f"；《{original_name(item)}》第{lines[0]}～{lines[-1]}行写的零件号是{_some(written)}" + (f"，{has}计划表零件号的行" if parts else "")
    return text + "。"


def _some(names: list[str], shown: int = 6) -> str:
    """The first few of ``names``, the rest counted: 「A、B、C等12个」."""
    return "、".join(names[:shown]) + (f"等{len(names)}个" if len(names) > shown else "")


@clause("MSA:6", title="特殊特性量具的分析报告覆盖与结论", formats=FORMATS, read=read_msa)
def clause_6(read: MsaFacts) -> Verdict:
    ctx = read.scope
    plans = read.batch_files(_PGQP1)
    msa_plan, main, plan_scanned = read.suite_plan(ctx)
    plan_gap = ""
    # (where, characteristic, requirement, gauge, part number the characteristic belongs to)
    items: list[tuple[str, str, str, str, str]]
    # Where the gauge of an item was taken from, when the characteristic source has no measuring equipment column.
    origins: dict[tuple[str, str], str] = {}
    # Characteristics whose gauge the control plan does not settle: (open finding, None = the suite's main file).
    plan_open: list[str] = []
    if plans:
        if len(plans) > 1:
            return unable("同批次有多份采购件质量计划，尚不能确定按哪一份核对，需人工复核。", None)
        rows, parts, sheets = read.pgqp1_rows(ctx, plans[0], exact_part=True)
        plan_gap = read.facts.coverage_gap(plans[0])
        if not sheets:
            return unable(f"尚不能确认是否包含PGQP1表：{plan_gap}", None) if plan_gap else ng("同批次《采购件质量计划》中没有PGQP1表，无法取得特殊特性。", None)
        if len(parts) != 1:
            return unable(f"采购件质量计划PGQP1的零件号未能唯一读取（读到：{'、'.join(sorted(parts)) or '无'}），尚不能按零件号匹配报告，需人工复核。", None)
        part = next(iter(parts))
        items = [(f"PGQP1第{row}行", name, special, gauge, part) for row, name, special, gauge in rows if _c(special)]
        if not items:
            return unable("PGQP1特殊特性列没有内容，不能按空范围通过，需人工复核。", None)
        source = "PGQP1"
    else:
        lists = [item for kind in _LISTS for item in read.batch_files(kind)]
        if not lists:
            return unable("同批次既没有PGQP1，也没有特殊特性清单，无法确定该查哪些特性，本条对本套件记待审核，需人工复核。", None)
        if len(lists) > 1:
            titles = "".join(f"《{original_name(item)}》" for item in lists[:4]) + (f"等{len(lists)}份" if len(lists) > 4 else "")
            # One question for the whole suite (the clause asks of 本套件): marked as about the batch, so it is asked once.
            # 本零件号 is what the suite's plan writes (the clause's own reading): said, with where each list writes
            # which numbers, so the SQE settles which rows count by the clause, not by a reading it does not give.
            ask = f"同批没有 PGQP1，有{len(lists)}份特殊特性清单{titles}。" + _feature_list_facts(read, ctx, lists)
            # Which list, and then this clause's conclusion on its rows: the checker does not run again on the answer,
            # so the question is not left at a file name.
            # Which part number the files write is the supplier's to make one (another clause's finding), not asked here:
            # the SQE says which list and which part's rows, and whether their gauges have qualifying reports.
            ask += "按哪一份清单、取哪个零件号的行核对？按它核对时，这些行的特殊特性所用量具是否都有写明所测特性且结论合格的分析报告？"
            try:
                own_rows, own_tables = read.plans(ctx, read.target)
            except GuardStop:
                own_rows, own_tables = [], []  # Only where the question sits: an unreadable plan leaves it at the whole file.
            # At the plan's part-number cells the question is about; the heading only without them.
            part_cells = [place.cell for row in own_rows if (place := row.fields.get("零件号")) is not None and place.cell is not None]
            at: list[Any] = list(part_cells or next((table["heading"] for table in own_tables if table["heading"]), []))
            asked = read.question("feature-list", ask, *at, span=True, merge_scope="batch")
            return unable(f"同批次未提交PGQP1，回退的特殊特性清单有{len(lists)}份，尚不能确定按哪一份核对，需人工复核。", None, fact_questions=(asked,) if asked else ())
        found = read.list_rows(ctx, lists[0])
        name = original_name(lists[0])
        header_parts: set[str] = set()
        # 产品负责人 2026-12-03: a list without a measuring equipment column takes each characteristic's gauge from
        # the same-round control plan's “评价/测量技术” column; without a control plan the alignment stays open.
        by_plan = found is None
        if by_plan:
            control_plans = read.batch_files(_CP)
            if not control_plans:
                return unable(f"同批次未提交PGQP1，回退特殊特性清单《{name}》没有测量设备栏，同批次也没有《控制计划》可取各特性所用的量具，检查程序不能按“特性→量具”对齐，需人工复核。", None)
            if len(control_plans) > 1:
                return unable(f"同批次未提交PGQP1，回退特殊特性清单《{name}》没有测量设备栏；同批次有{len(control_plans)}份控制计划，尚不能确定从哪一份取各特性所用的量具，需人工复核。", None)
            if str(lists[0].file_url).lower().endswith(".pdf"):
                if pages := scanned_pages(str(lists[0].file_url)):
                    return unable(f"同批次未提交PGQP1，回退特殊特性清单《{name}》第{'、'.join(map(str, pages))}页没有文字层（扫描件），检查程序未能读取特殊特性，需人工复核。", None)
                found, unpictured, header_parts = read.drawn_list(lists[0])
                if unpictured:
                    plan_open.append(f"特殊特性清单《{name}》另有{unpictured}个特殊特性符号旁边不是图片特性，检查程序尚未读取这些特性")
            else:
                found = read.list_rows(ctx, lists[0], equipment=False)
                if found is None:
                    return unable(f"同批次未提交PGQP1，回退特殊特性清单《{name}》；未能在清单中定位特性名称栏，检查程序不能按“特性→量具”对齐，需人工复核。", None)
        if not found:
            return unable(f"同批次未提交PGQP1，回退特殊特性清单《{name}》没有读到特性行，不能按空范围通过，需人工复核。", None)
        source = f"特殊特性清单《{name}》"
        # 本零件号: the part numbers the suite's measurement system analysis plan writes; without a plan, those its
        # analysis reports write. Each number the source writes is checked on its own (product owner, 2026-12-06).
        unwritten = _PLACEHOLDERS | _DECLARED_NA
        plan_documents = []
        if msa_plan:
            plan_documents = [entry for item in read.suite() if (entry := read.plans(ctx, item))[1]]
            every_row = [row for rows, _ in plan_documents for row in rows]
            own_parts = {number.strip() for row in every_row for number in (row.part_number, *row.part_candidates) if _c(number) and _c(number) not in unwritten}
            basis = "测量系统分析计划表写的零件号"
        else:
            own_parts = {code.strip() for report in read.all_reports(ctx) for code in report.subject_codes if _c(code) not in unwritten}
            basis = "测量系统分析报告写的零件号"
        # A plan possibly on an unread scanned page leaves 本零件号 open.
        undetermined = not msa_plan and bool(plan_scanned)
        shown = "、".join(sorted(own_parts))

        def not_listed(listed: set[str]) -> Verdict:
            # A list whose part numbers miss 本零件号 counts as no list in the batch (product owner, 2026-12-06).
            return unable(
                f"{source}写的零件号{'、'.join(sorted(listed))}里没有本零件号{shown}（本套件{basis}），按同批没有特殊特性清单处理：无法确定该查哪些特性，本条对本套件记待审核，需人工复核。",
                None,
            )

        # A PDF list states its one part in the header ("产品件号 Part No.").
        if header_parts and own_parts and not header_parts & own_parts:
            return not_listed(header_parts)
        if not own_parts and len(header_parts) == 1:
            own_parts = set(header_parts)

        # A number must be the complete value of a dedicated part field. Only a column headed as a combined
        # name and code ("产品名称/零件号 Name / Code") holds a name beside the part; there the row's part is
        # its single whole ID atom, and a cell with more than one ID stays unresolved.
        combined = read.list_part_heading(ctx, lists[0])
        row_parts = []
        for _, raw, _, _, _ in found:
            if _c(raw) in _PLACEHOLDERS | _DECLARED_NA:
                row_parts.append("")
            elif combined and not labelled_number(raw) and len(ids := parts_in(raw)) == 1:
                row_parts.append(next(iter(ids)))
            else:
                row_parts.append(raw.strip())
        written = {part for part in row_parts if part}
        if len(written) > 1:
            # A list mixing several parts contributes only the rows writing 本零件号, compared literally.
            if undetermined:
                return unable(f"{source}列有多个零件号；同批测量系统分析文件有读不清的扫描页，尚不能确认计划表写的本零件号，不能选择适用特性行。", None)
            if not own_parts and msa_plan:
                # The plan's identity is a prerequisite, not a second supplier defect. Link only to a
                # proven MSA:1 finding in a uniquely identified plan, never merely to an absent part number.
                identity = read.absent_plan_identity(*plan_documents[0]) if len(plan_documents) == 1 and not plan_scanned else ()
                blockers = (BlockedByPoint(point_id="select-listed-part", dependency_clause_id="MSA:1", dependency_point_id="plan-identity", sources=identity),) if identity else ()
                return unable(
                    f"{source}列有多个零件号（{'、'.join(sorted(written))}）；未能从本套件计划表确认本零件号，不能选择适用的清单行，本条对本套件记待审核。",
                    None,
                    diagnostic_points=blockers,
                    diagnostic_complete=bool(blockers) and not plan_open,
                )
            if not own_parts:
                return unable(f"{source}列有多个零件号；同批没有测量系统分析计划表，测量系统分析报告也没写零件号，定不下本零件号，不能选择适用特性行，需人工复核。", None)
            items = [(where, feature, value, gauge, part) for (where, _p, feature, value, gauge), part in zip(found, row_parts) if part in own_parts]
            if not items:
                return not_listed(written)
            source += f"中写着本零件号{'、'.join(sorted({item[4] for item in items}))}的行"
        elif written and own_parts and not written & own_parts:
            return not_listed(written)
        else:
            # A list writing at most one part applies to it; a list writing none applies to each 本零件号.
            list_parts = sorted(written) or sorted(own_parts) or [""]
            items = [(where, feature, value, gauge, part) for part in list_parts for where, _p, feature, value, gauge in found]
        if by_plan:
            plan = control_plans[0]
            try:
                methods, plan_part = read.plan_methods(ctx, plan)
            except GuardStop as stop:
                if stop.status != "UNABLE":
                    raise
                gap = stop.message.rstrip("。")
                return unable(f"同批次未提交PGQP1，回退特殊特性清单《{name}》没有测量设备栏；同批《{original_name(plan)}》未能读取，不能取各特性所用的量具：{gap}，需人工复核。", None)
            items = gauges_from_plan(read, items, methods, plan_part, origins, plan_open)
            if not items and not plan_open:
                return unable(f"{source}没有读到特性行，不能按空范围通过，需人工复核。", None)
            source += f"（清单没有测量设备栏，各特性所用量具取自同批《{original_name(plan)}》）"

    everything = read.all_reports(ctx)
    scanned = any(read.unread_pages(i) for i in read.suite())
    defects = []
    owned_points: list[DiagnosticPoint | None] = []
    # (open finding, the file it belongs to; None when it concerns the whole suite)
    unresolved: list[tuple[str, Any]] = [(f"PGQP1的特殊特性范围尚未核实：{plan_gap.rstrip('。')}", None)] if plan_gap else []
    unresolved += [(text, main) for text in plan_open]
    gauges: dict[str, list[str]] = {}
    keys = [(part, gauge_family(gauge) or _c(gauge)) for _where, _name, _requirement, gauge, part in items]
    names = Counter((key, _c(item[1])) for key, item in zip(keys, items))
    specs = Counter((key, _spec_identity(item[2])) for key, item in zip(keys, items))
    for (where, name, requirement, gauge, _part), (part, family) in zip(items, keys):
        desc = f"{where}“{f'{name}（{requirement}）' if name and requirement else name or requirement}”{origins.get((where, gauge), '')}"
        if not _c(gauge) or _c(gauge) in _PLACEHOLDERS:
            if read.mine(main):
                refs = read.feature_witness(where, name, requirement, gauge) if plans else read.cite_feature(where)
                owned_points.append(
                    condition_failure(
                        point_id=f"{part}/{where}/gauge",
                        requirement=f"写明特殊特性“{name or requirement}”所用的测量设备／量具",
                        observation=f"测量设备／量具填的是占位词“{gauge}”" if _c(gauge) else "没有写测量设备／量具",
                        sources=refs,
                    )
                )
            defects.append((f"{desc}没有对应的测量设备/量具", main))
            continue
        gauges.setdefault(family, []).append(desc)
        kind = gauge_kind(gauge)
        named = [r for r in everything if r.named(gauge)]
        # A report citing several part codes is not unambiguously a study of this part.
        # Unknown identity is not a mismatch. A number found only in body text cannot identify a study.
        same = [r for r in named if r.subject_codes == {part}]
        unbound = [r for r in named if not r.subject_codes or (len(r.subject_codes) > 1 and part in r.subject_codes)]
        # The landing order: the first report file (in file order) of the same gauge, else the file named after the gauge, else the main file.
        landing = read.gauge_file(ctx, family, "", main)
        if kind == "mixed":
            unresolved.append((f"{desc}测量设备“{gauge}”跨计数型与计量型", landing))
            continue
        if kind == "unknown" and not any(term in _c(gauge) for term in ("全自动", "自动在线", "内置传感器")):
            unresolved.append((f"{desc}“{gauge}”的系统级评价记录尚不能识别，不能以未读到GR&R报告代替", landing))
            continue
        kinds = ("Kappa", "Attr", "GRR") if kind == "counting" else ("GRR",)
        key = (part, family)
        unique_name, unique_requirement = names[key, _c(name)] == 1, specs[key, _spec_identity(requirement)] == 1

        def covers(r: Report) -> bool | None:
            found = characteristic_match(name, requirement, r, unique_name=unique_name, unique_requirement=unique_requirement, linear_default=True)
            # 计数型量具在本条只核“有无覆盖、结论是否合格”: a study of the gauge that names no characteristic covers its use.
            if found is None and kind == "counting" and not any(_c(v) for v in r.studied):
                return True
            return found

        matches = [(r, covers(r)) for r in same if r.kind in kinds]
        confirmed = [r for r, match in matches if match is True]
        if not confirmed:
            if not part or scanned:
                unresolved.append((f"{desc}有未能定位件号的同量具报告或套件扫描页，不能断言缺件", None))
                continue
            # An unbound report plainly studying another characteristic cannot be this one's study, whatever its part.
            if any(r.kind in kinds and covers(r) is not False and not _other_nominal(requirement, r) for r in unbound):
                unresolved.append((f"{desc}有未能定位件号的同量具报告，不能断言缺件", landing))
                continue
            # Nor can a same-part report whose one studied value is another nominal.
            if any(match is None and not _other_nominal(requirement, r) for r, match in matches):
                unresolved.append((f"{desc}未能与“{gauge}”报告所写特性唯一对齐", landing))
                continue
            others = [r for r in unbound if r.kind in kinds]
            observed = "、".join(dict.fromkeys(v for report in (*(r for r, _ in matches), *others) for v in report.studied))
            detail = f"（报告实写：{observed}）" if observed else ""
            if read.mine(landing):
                refs = read.feature_witness(where, name, requirement, gauge) if plans else read.cite_feature(where)
                for index, (candidate, match_state) in enumerate(matches):
                    read.cite_report(candidate)
                    observed_features = read.cited_observations(candidate, "feature", candidate.studied)
                    compared_part = read.cited_observations(candidate, "part", (part,))
                    if match_state is False and refs and observed_features and compared_part:
                        owned_points.append(
                            condition_failure(
                                point_id=f"{part}/{where}/{family}/study/{index}",
                                requirement=f"有零件号为{part}、量具为“{gauge}”、写明所测特性“{name or requirement}”的{'GR&R报告' if kinds == ('GRR',) else '分析报告'}",
                                observation=f"特性为“{name or requirement}”，零件号为{part}的同量具{_studied('所判特性', candidate.studied)}",
                                sources=(*refs, *compared_part, *observed_features),
                            )
                        )
            ask = f"请补用{gauge}测该特性的{'GR&R' if kinds == ('GRR',) else '或'.join(kinds)}报告（写明零件号{part}和所测特性）" if (where, gauge) in origins else "请补该特性的报告"
            defects.append((f"{desc}没有零件号{part}、量具“{gauge}”及该特性均匹配的{'或'.join(kinds)}报告{detail}，{ask}", landing))
            continue
        for r in confirmed:
            if read.mine(r.item):
                read.cite_feature(where)
                read.cite_report(r)
            outcomes = [verdict(v) for v in r.conclusions]
            # The conclusion is checked against the report's data: "可以接受" with %GRR 35% is not a qualified report.
            result = rule_all(*conditions(r, {}, LIMITS, read if read.mine(r.item) else None))
            if "reject" in outcomes or result.status == "NG":
                if read.mine(r.item):
                    owned_points.extend(result.diagnostic_points)
                defects.append((f"{desc}对应的报告不合格：{result.reason.rstrip('。') if result.status == 'NG' else r.label + '结论不合格'}", r.item))
            elif not outcomes or any(v != "accept" for v in outcomes) or result.status != "PASS":
                unresolved.append((f"{desc}对应的{r.label}未能确定合格结论", r.item))
    if not defects and not unresolved:
        for verified in gauges.values():
            for _ in verified:
                ctx.record_execution()  # The returned coverage established a matching qualified study.
    own = [text for text, landing in defects if read.mine(landing)]
    elsewhere = sorted({original_name(landing) for _text, landing in defects if not read.mine(landing)})
    pending = [text for text, landing in unresolved if landing is None or read.mine(landing)]
    pending_elsewhere = sorted({original_name(landing) for _text, landing in unresolved if landing is not None and not read.mine(landing)})
    tail = f"；另有套件级缺陷落在《{'》《'.join(elsewhere)}》，不在本文件重复计入" if elsewhere else ""
    if own:
        return diagnosed(ng("；".join(own[:5]) + ("等" if len(own) > 5 else "") + tail + "。" + ("另有待复核：" + "；".join(pending[:4]) + "。" if pending else ""), None), *owned_points)
    if pending:
        return unable("；".join(pending[:4]) + "，需人工复核。" + tail, None)
    if defects or pending_elsewhere:
        # 缺陷已按落点记在别的文件时，另一份自身合格、与该缺陷无关的报告型子文件，本条判通过。
        mine = read.reports_of(ctx, read.target)
        where = "》《".join(sorted(set(elsewhere) | set(pending_elsewhere)))
        if mine and all(rule_all(*conditions(r, {}, LIMITS)).status == "PASS" for r in mine if r.kind != "Cgk"):
            ctx.record_execution()  # This file's own studies were read and are acceptable.
            return ok(f"本文件的报告自身合格，与本套件特殊特性量具的缺陷或待复核项无关；这些问题落在《{where}》，不在本文件重复计入。", None)
        return unable(f"套件缺陷或待复核项落在《{where}》，不在本文件重复计入；尚不能确认本文件的报告自身合格，需人工复核。", None)
    return ok(f"{source}全部{len({item[0] for item in items})}项特殊特性对应的{len(gauges)}种量具均有零件匹配、写明所判特性且结论合格的分析报告。", None)


Item = tuple[str, str, str, str, str]


def _unnumbered_cgk(report: Report, plan: list[PlanRow]) -> bool:
    """MSA:2: a Cg/Cgk report whose equipment area leaves 编号 unwritten and which writes none of its gauge's plan
    numbers anywhere else."""
    if report.kind != "Cgk" or not report.unnumbered:
        return False
    numbers = {_c(number) for row in plan if report.named(row.gauge) for number in (row.copy_numbers or {row.values.get("量具编号", ""): ()})}
    return not any(number in report.text for number in numbers - ({""} | _PLACEHOLDERS | _DECLARED_NA))


def _other_nominal(requirement: str, report: Report) -> bool:
    """The report's one studied value is a bare number other than the nominal the requirement starts with
    ("12.2 +0.05/-0.1" against a study of 46.4): plainly another characteristic, whatever its unit or tolerance."""
    wanted, studied = spec_tokens(requirement), [spec_tokens(value) for value in report.studied]
    if not wanted or len(studied) != 1 or not studied[0] or len(studied[0]) != 1:
        return False
    tokens = wanted[1:] if wanted[0] == "φ" else wanted
    number = r"-?\d+(?:\.\d+)?"
    # A leading count ("2X79.73") or a name is not a nominal; the nominal is followed by a tolerance or nothing.
    if not tokens or not re.fullmatch(number, tokens[0]) or (len(tokens) > 1 and tokens[1] != "±" and not re.fullmatch(number, tokens[1])):
        return False
    return bool(re.fullmatch(number, studied[0][0])) and Decimal(tokens[0]) != Decimal(studied[0][0])


def gauges_from_plan(read: MsaFacts, items: list[Item], methods: list[PlanMethod], plan_part: str | None, origins: dict, opens: list[str]) -> list[Item]:
    """Each list characteristic once per gauge the control plan measures it with (产品负责人 2026-12-03).

    A control plan row is the characteristic's when its specification is the same once normalised; failing that,
    when its name is the same without the serial and neither row writes a different specification. The gauges are
    those every paired row's “评价/测量技术” writes (“CMM+检具全检” is CMM and 检具). No row, or no technique, leaves
    the characteristic open: no gauge is guessed."""
    # The same characteristic listed at several operations is one characteristic.
    groups: dict[tuple, list[Item]] = {}
    for index, item in enumerate(items):
        _where, name, requirement, _gauge, part = item
        spec = spec_tokens(requirement)
        key = (part, "spec", spec) if spec else (part, "name", _independent_name(name, requirement)) if _independent_name(name, requirement) else (index,)
        groups.setdefault(key, []).append(item)
    out = []
    for same in groups.values():
        where, name, requirement, _gauge, part = same[0]
        if len(same) > 1:
            where += f"等{len(same)}处"
        label = f"{name}（{requirement}）" if name and requirement else name or requirement
        if not label:
            opens.append(f"{where}的特性未能辨认，不能在控制计划中找到它的量具")
            continue
        if plan_part and part and plan_part != part:
            opens.append(f"{where}“{label}”属零件号{part}，控制计划写的是{plan_part}，不能从中取它的量具")
            continue
        spec, key = spec_tokens(requirement), _independent_name(name, requirement)
        rows = [m for m in methods if spec and m.spec_key == spec]
        if not rows and key:
            rows = [m for m in methods if m.name_key == key and (spec is None or m.spec_key is None or m.spec_key == spec)]
        if not rows:
            opens.append(f"{where}“{label}”在同批《{methods[0].file if methods else '控制计划'}》中找不到该特性行，不能确定所用量具")
            continue
        used: dict[str, list[PlanMethod]] = {}
        for m in rows:
            for written in re.split(r"[；;、+，,\n]", m.technique):
                if _c(written) and _c(written) not in _PLACEHOLDERS | _DECLARED_NA:
                    used.setdefault(gauge_family(written) or written.strip(), []).append(m)
            read.note_feature(where, m.cells)
        if not used:
            opens.append(f"{where}“{label}”在同批《{rows[0].file}》{_rows_text(rows)}没有写评价/测量技术，不能确定所用量具")
            continue
        for gauge, by in used.items():
            techniques = "、".join(dict.fromkeys(f"“{m.technique}”" for m in by))
            origins[(where, gauge)] = f"（量具{gauge}取自同批《{by[0].file}》{_rows_text(by)}的评价/测量技术栏，写{techniques}）"
            out.append((where, name, requirement, gauge, part))
    return out


def _rows_text(rows: list[PlanMethod]) -> str:
    """“第2、3、4页“【7】35±0.1”行” for the rows of one line; lines listed one after another."""
    by_line: dict[str, list[str]] = {}
    for m in rows:
        by_line.setdefault(m.line, []).append(m.place)
    parts = []
    for line, places in by_line.items():
        places = list(dict.fromkeys(places))
        pages = [p[1:-1] for p in places if p.startswith("第") and p.endswith("页")]
        where = f"第{'、'.join(pages)}页" if len(pages) == len(places) else "、".join(places)
        parts.append(f"{where}“{line}”行")
    return "、".join(parts)
