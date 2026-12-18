"""UAES measurement-system clauses: assemble original facts into each signed requirement."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, NamedTuple

from documents.files.text_rows import scanned_pages
from documents.table.address import ref

from audit.checker_lib.uaes.control_plan import _independent_name
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.measurement_system_rules import (
    GRR_APPROVAL,
    GRR_LIMIT,
    KAPPA_LIMIT,
    NDC_LIMIT,
    SC_REPORT,
    _excel_percent,
)
from audit.checker_lib.uaes.msa import (
    _ATTRIBUTE,
    _DECLARED_NA,
    _HUMAN,
    _KAPPA_REFERENCE,
    _PLACEHOLDERS,
    LocatedMethod,
    MsaFacts,
    PlanMethod,
    PlanOperation,
    PlanRow,
    PlanScope,
    Report,
    Statement,
    SupportRole,
    _c,
    _fmt,
    _spec_identity,
    attribute_instrument,
    characteristic_match,
    declared_kind,
    gauge_family,
    gauge_kind,
    literal_rating,
    measurement_techniques,
    plan_feature_match,
    planned_method,
    read_statements,
    spec_tokens,
    support,
)
from audit.checker_lib.uaes.resources import control_plan
from audit.engine.rule_engine import ReadAbort, Sheet
from audit.kernel.table_receipts import observed_conflict, pending_outcomes, table_met, table_not_applicable, table_proof, table_supplied, table_unread
from audit.kernel.table_receipts import table_gap as _gap
from audit.models import EvidenceSource, ExcelCell, FileSpan
from audit.proofs import (
    BlockedGap,
    BoundsCriterion,
    ClauseProof,
    FactQuestion,
    FeatureStudies,
    GaugeCapability,
    Met,
    NonEmptyExpect,
    OutgoingStudy,
    PlanCoverage,
    PlanStudy,
    PointOutcome,
    ReadFailure,
    RuleGap,
    StudyCoverage,
    TargetCheckpoint,
    TargetDefect,
    Undetermined,
    UnreadGap,
    Violated,
    bound_value,
    observed_defect,
    proof_all,
)
from audit.tools.audit_ir import Read, Unread, check_scalar
from audit.tools.batch import original_name, version_of
from audit.tools.compare import all_of, any_of, inline_field_value, missing
from audit.tools.scan_transcription import UNREADABLE
from audit.tools.text import CellReadings

# Exact passages of the frozen clause texts (preset_rules.json); a proof may only quote the rule it was made for.
PLAN_FIELDS = "每一有效行的五类核心字段均不得为空"
PLAN_SERIAL = "计划表中“序号/NO”列须有内容"
PLAN_ANALYSIS = "该字段须明确写出 GR&R、Kappa、Cgk、稳定性、偏倚、线性等分析类型之一"
PLAN_COVERAGE = "均须在计划表中有对应行"
EVERY_GAUGE = "计划表每一种量具须有匹配的报告"
PLAN_ROWS = "只预印序号、其余完全空白的备用行，不是有效计划行"
SUITE_PLAN = "同批次没有测量系统分析计划表的，每份测量系统分析文件都判不通过"
SUITE_REPORT = "并有重复性及再现性（GR&R）报告或 Kappa 报告"
MATCH_KEY = "匹配键为零件号＋特性/量具名称"
FEATURE_STATED = "报告也须同时写明所判特性，只写量具名称不能认定匹配"
REPORT_COUNT = "同类量具的分析报告份数，不得少于计划表所列该类量具的台数"
GRR_CONCLUSION = "每份 GR&R 报告的结论须为“测量系统可以接受”"
KAPPA_CONCLUSION = "每份 Kappa 报告的结论须为“Acceptable”"
PGQP1_PLAN = "同批次必须提交包含 PGQP1 表的《采购件质量计划》文件"
KAPPA_FILE = "须有同批次提交、与零件号匹配、且载明覆盖该量具所判特性的 Kappa 独立文件"
OUTGOING_KAPPA = "则同批次必须有相同零件号、相同量具名称（或量具名称为“综合检具”）的 Kappa 独立文件"
CG_PAIR = "文件内须存在 Cg 与 Cgk 两个能力指数，且位于同一评定区块"
CG_VALUES = "评定区只有一个指数、或指数值只有标签而无实测值（空白、公式未算出）的，不通过"
SC_SOURCE = "PGQP1（同批未提交 PGQP1 时回退特殊特性清单）"
SC_COVERAGE = "任一特殊特性在套件内找不到对应量具，或对应量具无报告、报告结论不合格，均不通过"


def _site(read: MsaFacts) -> EvidenceSource:
    return EvidenceSource(file_version_id=read.doc.file_version_id, kind="structure", locator=FileSpan(), excerpt="")


def _why(proof: ClauseProof) -> str:
    """The reason of the open and failed parts of a combined requirement, without its passing parts."""
    return ClauseProof(outcomes=pending_outcomes(proof.outcomes), notes=proof.notes).derive_reason().rstrip("。")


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


def _statements(report: Report, selection: StudyCoverage, *, conclusion_only: bool = False) -> Iterator[Statement]:
    """A numeric failure cannot discharge an independent conclusion, approval or waiver."""
    for text in report.conclusions:
        yield "conclusion", text
    if conclusion_only or report.kind != "GRR":
        return
    if report.grr is not None and selection.bound("%GRR").accepts(str(report.grr)) and not selection.bound("无需批准的%GRR").accepts(str(report.grr)):
        for role in ("approval", "correction"):
            for text in report.supports.get(role, ()):
                yield role, text
    if report.ndc is not None and not selection.bound("ndc").accepts(str(report.ndc)):
        for text in report.supports.get("waiver", ()):
            yield "waiver", text


def conditions(report: Report, facts: CellReadings, read: MsaFacts, *, selection: StudyCoverage, quoted: str = "", conclusion_only: bool = False) -> Iterator[ClauseProof]:
    """Independent conditions on one original, used by both the per-file and the batch requirement.

    Each is a small proof: a passing witness, an open reading, or the defects with the sentence the supplier is shown.
    ``quoted`` is the passage of the calling clause that makes a failing report a defect, when it is not MSA:2's own."""
    where = report.where if read.mine(report.item) else f"{version_of(report.item)}/{report.where}"

    def held(summary: str, *sources: EvidenceSource) -> ClauseProof:
        if not sources:
            return unread("conclusion", "报告结论", f"{report.label}未能定位报告结论")
        return ClauseProof(outcomes=(Met(witnesses=sources, summary=summary),))

    def unread(point: str, label: str, reason: str, *roles: str) -> ClauseProof:
        sites: list[EvidenceSource] = []
        failures = []
        for role in roles:
            for value in report.conclusions if role == "conclusion" else report.supports.get(role, ()):
                if isinstance(problem := facts.get((role, value)), ReadFailure):
                    failures.append(problem)
                    sites.extend(observed(role, (value,)))
        if failures:
            reason = f"{report.label}{label}：" + "；".join(failure.reason for failure in dict.fromkeys(failures))
        return ClauseProof(outcomes=(_gap(f"{where}/{point}", label, reason, sites, failure=failures[0] if failures else None),))

    def broken(
        note: str,
        role: str,
        values,
        requirement: str,
        observation: str,
        rule: str,
        *,
        supports: tuple[str, ...] = (),
    ) -> ClauseProof:
        values = tuple(dict.fromkeys(values))
        measurements = read.cited_observations(report, role, values)
        documents = (source for name in supports for source in read.cited_observations(report, name, report.supports.get(name, ())))
        defect = observed_defect(f"{where}/{role}", requirement, observation, rule, (*measurements, *documents))
        return ClauseProof(outcomes=(defect,), notes=(note,))

    def observed(role: str, values: Iterable) -> tuple[EvidenceSource, ...]:
        return read.cited_observations(report, role, values)

    def metric(role: str, values: Iterable[Decimal], criterion: BoundsCriterion, quote: str, field: str = "") -> ClauseProof:
        field = field or ("总体 Kappa" if role == "overall" else role)
        parts: list[ClauseProof] = []
        sources = read.observation_sources(report, role, values)
        if not sources:
            return unread(role, field, f"{report.label}未能定位{field}实测值")
        for value, source, percent_format in dict.fromkeys(sources):
            label = re.split(r"[:：=]", source.excerpt, maxsplit=1)[0].strip()
            labels = {"%grr", "%r&r"} if role == "%GRR" else {_c(role)}
            inline = inline_field_value(source.excerpt, label) if _c(label) in labels else None
            raw = inline if inline is not None else source.excerpt
            amount = bound_value(raw, criterion.unit)
            fact: Read | Unread
            bound, name = criterion, field
            if percent_format and isinstance(source.locator, ExcelCell) and amount is not None and amount * 100 == value:
                # The reader converted this Excel percentage to percentage points.
                bound, name = _excel_percent(criterion), field + "（百分比单元格原值）"
                fact = Read(raw, source)
            elif amount == value:
                fact = Read(raw, source, inline_label=label if inline is not None else None)
            else:
                fact = Unread(f"原件未定位到可核验的{field}数值", source)
            if read.mine(report.item):
                parts.append(check_scalar(fact, bound, point_id=f"{where}/{field}/{len(parts) + 1}", field=name, rule_quote=quote))
            # A companion supplies an operand for the suite. Only its own file owns its correction.
            elif isinstance(fact, Unread) or (met := bound.evaluate(fact.raw)) is None:
                parts.append(unread(role, field, f"{report.label}未能定位{field}实测值"))
            elif met:
                parts.append(held(f"{field}符合要求", source))
            else:
                parts.append(broken(f"{field}为{value}", role, (value,), quote, f"{field}为{value}", quote))
        return proof_all(*parts)

    ratings = [(value, literal_rating(value) or facts.get(("conclusion", value), "unknown")) for value in report.conclusions]
    raw = "；".join(value for value, _ in ratings)
    tentative = any(state == "marginal" for _, state in ratings)
    rejected = [value for value, state in ratings if state in {"reject", "marginal"}]
    accepted = all_of(None if state == "unknown" or isinstance(state, ReadFailure) else state == "accept" for _, state in ratings)
    if accepted is True:
        yield held(f"{report.label}结论“{raw}”为可接受", *observed("conclusion", report.conclusions))
    elif accepted is False:
        yield broken(
            f"{report.label}结论为有条件接受/临界类“{raw}”，须整改后复评，按不通过处理" if tentative else f"{report.label}结论“{raw}”不是可接受",
            "conclusion",
            rejected,
            ("整改后复评，" if tentative else "") + _ACCEPTED.get(report.kind, _ACCEPTED[""]),
            "结论写" + "、".join(f"“{value}”" for value in rejected),
            quoted or (GRR_CONCLUSION if report.kind == "GRR" else KAPPA_CONCLUSION),
        )
    if accepted is None or any(state == "unknown" or isinstance(state, ReadFailure) for _, state in ratings):
        yield unread("conclusion", "报告结论", f"{report.label}未读到结论" if not ratings else f"{report.label}结论“{raw}”不能确定是否为可接受的写法", "conclusion")

    if conclusion_only:
        return

    def documented(*roles: SupportRole) -> bool | None:
        state = support(report, facts, *roles)
        return None if state == "unknown" else state == "documented"

    def supported(role: str, value: Decimal, rule: str, *records: str) -> ClauseProof:
        sources = tuple(src for record in records for src in observed(record, report.supports.get(record, ())))
        if not sources:
            return unread(role, rule, "未能定位本次研究的批准、整改或豁免说明")
        details = "、".join(source.excerpt for source in sources)
        reason = f"{report.label}{role}为{value}，依据“{rule}”采用本次说明“{details}”"
        return held(reason, *observed(role, (value,)), *sources).model_copy(update={"notes": (reason,)})

    if report.kind == "GRR":
        maximum = selection.bound("%GRR")
        unapproved = selection.bound("无需批准的%GRR")
        minimum = selection.bound("ndc")
        grr, ndc = report.grr, report.ndc
        # A waiver can explain a borderline value, not an unread measurement or an unconditional failure.
        if grr is None:
            yield unread("%GRR", "%GRR", f"{report.label}未能读出%GRR，底层指标是否达标尚未核实")
        else:
            text = format(grr.normalize(), "f")
            measured = metric("%GRR", report.grrs or (grr,), maximum, quoted or GRR_LIMIT)
            if measured.status == "NG":
                measured = measured.model_copy(update={"notes": (f"{report.label}%GRR为{text}%，大于{maximum.upper}%，即使结论写可接受也按数据失真判不通过",)})
            yield measured
            if unapproved.accepts(str(grr)):
                yield metric("%GRR", report.grrs or (grr,), unapproved, quoted or GRR_APPROVAL, "无需批准的%GRR")
            elif maximum.accepts(str(grr)):
                approved = documented("approval", "correction")
                if approved is True:
                    yield supported("%GRR", grr, quoted or GRR_APPROVAL, "approval", "correction")
                elif approved is False:
                    yield broken(
                        f"{report.label}%GRR为{grr}%（{unapproved.upper}%～{maximum.upper}%），未附客户批准或整改说明",
                        "%GRR",
                        (grr,),
                        f"%GRR不高于{unapproved.upper}%，或附本次研究的客户批准或整改说明",
                        f"%GRR为{text}%，没有附客户批准或整改说明",
                        quoted or GRR_APPROVAL,
                        supports=("approval", "correction"),
                    )
                else:
                    yield unread("%GRR/approval", "客户批准或整改说明", f"{report.label}%GRR为{grr}%，未能核实本次研究的客户批准或整改说明", "approval", "correction")
        if ndc is None:
            yield unread("ndc", "ndc", f"{report.label}未能读出ndc，底层指标是否达标尚未核实")
        else:
            if minimum.accepts(str(ndc)):
                yield metric("ndc", report.values("ndc"), minimum, quoted or NDC_LIMIT)
            elif (waived := documented("waiver")) is True:
                yield supported("ndc", ndc, quoted or NDC_LIMIT, "waiver")
            elif waived is False:
                yield broken(
                    f"{report.label}ndc为{ndc}，小于{minimum.lower}且无公差带豁免说明",
                    "ndc",
                    (ndc,),
                    f"ndc不小于{minimum.lower}，或附公差带豁免说明",
                    f"ndc为{ndc}，没有公差带豁免说明",
                    quoted or NDC_LIMIT,
                    supports=("waiver",),
                )
            else:
                yield unread("ndc/waiver", "公差带豁免说明", f"{report.label}ndc为{ndc}，未能核实本次研究的公差带豁免说明", "waiver")
    if report.kind == "Kappa":
        values = report.overall or report.kappas
        if not values:
            yield unread("Kappa", "Kappa值", f"{report.label}未能读出Kappa值，底层指标是否达标尚未核实")
        else:
            yield metric("overall" if report.overall else "Kappa", values, selection.bound("Kappa"), quoted or KAPPA_LIMIT)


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


def _plan_field(read: MsaFacts, row: PlanRow, name: str) -> Read[str] | Unread:
    sources = read.located_fields(row, name)
    if not sources:
        return Unread(f"未能定位计划表的{name}。")
    value = row.values[name]
    if UNREADABLE in value:
        return Unread(f"计划表的{name}看不清，需对照原件。", sources[0])
    cell = row.fields[name].cell
    if not _c(value) and cell and read.uncomputed(Sheet(read.scope, cell[0]), cell[1], cell[2]):
        return Unread(f"计划表的{name}公式没有可读结果。", sources[0])
    return Read(value, sources[0])


def plan_coverage(read: MsaFacts, selection: PlanCoverage) -> ClauseProof:
    ctx = read.scope
    places: list[str] = []
    rows, tables = read.plans(ctx, read.target, unread=places)
    if not tables:
        if pages := read.unread_pages():
            return table_unread(read, "plan-table-unread", "测量系统分析计划表", f"原件第{'、'.join(map(str, pages))}页扫描内容未读全，尚不能确认本文件是否含测量系统分析计划表，需人工复核。")
        if places:
            return table_unread(
                read, "plan-table-headings", "测量系统分析计划表", f"{'、'.join(places)}量具表的列头有看不清的格（扫描页机器两次转写不一致），尚不能确认它是不是测量系统分析计划表，需对照原件。"
            )
        return table_not_applicable(read, "本文件不含测量系统分析计划表（没有同时含量具名称类与测量项目/测量参数/测量特性类列头的清单表），本条判定对象不在本文件。")
    problems, notes = [], []
    read_as: list[str] = []
    gaps: list[Undetermined] = []
    if places:
        gaps.append(_gap("plan-table-headings", "计划表范围", f"{'、'.join(places)}量具表的列头有看不清的格，尚不能确认是否还有计划行。", read.searched_sources()))
    limitation = read.facts.coverage_gap(read.target)
    if limitation:
        gaps.append(_gap("plan-coverage", "计划表范围", limitation, read.searched_sources()))
    # One proven defect for each problem; the part-number problems share the plan-identity point below.
    defects: list[PointOutcome] = []
    identity_issues: list[tuple[str, tuple[EvidenceSource, ...]]] = []
    for table in tables:
        # A header part number counts as the 零件号/适用范围 of every row of a table without that column.
        missing_labels = [selection.fields[name] for name in missing(selection.fields, table.roles)]
        for place in table.places:
            read.named(place)
        read_as.extend(table.notes)
        if table.pending:
            gaps.extend(Undetermined(gap=join.gap) for join in table.pending)
            possible = {selection.fields[k] for join in table.pending for k in join.possible if k in selection.fields}
            missing_labels = [label for label in missing_labels if label not in possible]
        if (missing_labels or "序号" not in table.roles) and not table.heading.is_complete:
            gaps.extend(Undetermined(gap=gap) for gap in table.heading.unread)
            continue
        if table.header_labelled and selection.fields["零件号"] in missing_labels:
            missing_labels.remove(selection.fields["零件号"])
            gaps.append(_gap(f"{table.where}/part-header", "零件号/适用范围", "表头存在零件号标签，但尚未读到可核实的值。", table.heading.searched_sources))
        if missing_labels:
            text = f"计划表{table.where}没有{'、'.join(missing_labels)}列（每一行都没有这一项）"
            problems.append(text)
            # 零件号/适用范围 is the plan-identity point's; the other missing columns are added at the read heading.
            columns = [label for label in missing_labels if label != selection.fields["零件号"]]
            if columns:
                said = "、".join(f"“{label}”" for label in columns)
                defects.append(observed_defect(f"{table.where}/columns", f"计划表设{said}列，每行填写", f"计划表没有{said}列", PLAN_FIELDS, table.heading.searched_sources))
            if selection.fields["零件号"] in missing_labels:
                identity_issues.append((text, table.heading.searched_sources))
        if "序号" not in table.roles:
            problems.append(f"计划表{table.where}没有序号/NO列")
            defects.append(observed_defect(f"{table.where}/serial-column", "计划表设“序号/NO”列，每行填写", "计划表没有序号/NO列", PLAN_SERIAL, table.heading.searched_sources))
    if not rows:
        if gaps:
            return table_proof(read, [*defects, *gaps])
        return table_proof(
            read, [observed_defect("plan-rows", "计划表有实际使用的有效行", "测量系统分析计划表没有任何有效行。", PLAN_ROWS, [source for table in tables for source in table.heading.searched_sources])]
        )
    gauges: list[Read[str]] = []
    for row in rows:
        where = str(row.place) if row.place is not None else f"“{row.sheet}”第{row.row}行"
        fields: dict[str, Read[str]] = {}
        for name in ("序号", *selection.fields):
            if name not in row.fields:
                continue
            fact = _plan_field(read, row, name)
            if isinstance(fact, Unread):
                gaps.append(_gap(f"{where}/{name}", name, fact.reason, (fact.source,) if fact.source else ()))
            else:
                fields[name] = fact
        if "量具名称" in fields:
            gauges.append(fields["量具名称"])

        def record_field(name: str, text: str, observation: str = "", tokens: Iterable[str] = (), quote: str = PLAN_FIELDS) -> None:
            problems.append(text)
            source = fields[name].source
            if name == "零件号":
                identity_issues.append((text, (source,)))
                return
            label = selection.fields.get(name, name)
            point_id, requirement = f"{where}/{name}", _PLAN_VALUE.get(name, f"填写{label}")
            if not _c(fields[name].raw) and isinstance(source.locator, ExcelCell) and not source.excerpt.strip():
                defects.append(Violated(defect=TargetDefect(point_id=point_id, field=label, source=source, actual="", expect=NonEmptyExpect(), rule_quote=quote)))
            elif tokens and source.kind == "structure" and source.file_version_id == read.doc.file_version_id:
                try:
                    expect = NonEmptyExpect(blank_tokens=tuple(tokens))
                    defects.append(Violated(defect=TargetDefect(point_id=point_id, field=label, source=source, actual=source.excerpt.strip(), expect=expect, rule_quote=quote)))
                except ValueError:
                    defects.append(observed_defect(point_id, requirement, observation or text, quote, (source,)))
            else:
                defects.append(observed_defect(point_id, requirement, observation or text, quote, (source,)))

        if "序号" in fields and not _c(fields["序号"].raw):
            record_field("序号", f"{where}序号/NO为空", quote=PLAN_SERIAL)
        for name in selection.fields:
            if name not in fields:
                continue
            value = _c(fields[name].raw)
            label = selection.fields[name]
            if not value:
                record_field(name, f"{where}{label}为空")
            elif name == "计划分析类型":
                if value in _PLACEHOLDERS or value in _DECLARED_NA:
                    record_field(name, f"{where}计划分析类型填的是占位词“{fields[name].raw}”", f"填的是占位词“{fields[name].raw}”", sorted(_PLACEHOLDERS | _DECLARED_NA), PLAN_ANALYSIS)
                elif not planned_method(value):
                    record_field(name, f"{where}计划分析类型“{fields[name].raw}”未明确选用的分析类型", f"写的是“{fields[name].raw}”，未明确选用的分析类型", (), PLAN_ANALYSIS)
            elif value in _PLACEHOLDERS and value not in _DECLARED_NA:
                record_field(name, f"{where}{label}填的是占位词“{fields[name].raw}”", f"填的是占位词“{fields[name].raw}”", sorted(_PLACEHOLDERS - _DECLARED_NA))
        if row.values.get("_extra"):
            notes.append(f"{where}{row.values['_extra']}为空")
    plans = read.batch_files(selection.control_plan)
    skipped: list[str] = []
    # Questions for the SQE: what the checker leaves to a person, asked whatever the conclusion (it is not changed).
    questions: list[FactQuestion | None] = []
    if not plans:
        # 同批确认未提交《控制计划》、计划表本身各项齐全时，覆盖这一项无法比对，记待审核。
        gaps.append(_gap("control-plan-coverage", "控制计划量具覆盖", "同批次没有提交《控制计划》，“控制计划所列量具均有计划行”这一项无法比对"))
    else:
        techniques: dict[str, list] = {}
        # Each control plan cell's file, so a question says where the SQE finds what it asks about.
        plan_names: dict[int, str] = {}
        for plan in plans:
            source = f"《{original_name(plan)}》"
            try:
                values = read.column_values(plan, control_plan, "控制计划", "控制计划区", "评价测量技术")
            except ReadAbort as stop:
                if stop.status != "UNABLE":
                    raise
                values = []
                gap = stop.message
            else:
                gap = read.facts.coverage_gap(plan)
                if not gap and not values:
                    gap = "未读到“评价测量技术”列内容"
            if gap:
                version = version_of(plan)
                searched = tuple(site for site in read.searched_sources() if site.file_version_id == version)
                sites = searched or (EvidenceSource(file_version_id=version, kind="structure", locator=FileSpan(), excerpt=""),)
                gaps.append(_gap("control-plan-coverage", "控制计划量具覆盖", f"{source}量具覆盖尚未核实：{gap.rstrip('。')}", sites))
            for text, place in values:
                techniques.setdefault(text, []).append(place)
                plan_names[id(place)] = original_name(plan)
        # An unlisted instrument requires a closed search on the plan side.
        complete = not places and not limitation and len(gauges) == len(rows)
        planned = {gauge_family(fact.raw) or _c(fact.raw) for fact in gauges}
        missing_gauges: list[str] = []
        skipped = []
        written = {_c(fact.raw) for fact in gauges} - {""}
        undecided_at: dict[str, list] = {}
        # The control plan's cells that use each gauge family, so a missing plan row points to where the gauge is used.
        uses: dict[str, list] = {}
        # What the control plan writes for each gauge family, as written (「投影」, not the family's name 投影仪).
        written_as: dict[str, list[str]] = {}
        for technique, families, used_at in ((part, found, places) for text, places in techniques.items() for part, found in measurement_techniques(text)):
            words = _c(technique)
            # Out of scope by the clause: destructive chemical / metallographic tests, the equipment's internal process parameters.
            if any(term in words for term in ("金相", "化学", "光谱", "设备参数")):
                skipped.append(technique)
                continue
            if families:
                for family, spelling in families.items():
                    uses.setdefault(family, []).extend(used_at)
                    # The words the original writes for the gauge (「投影」 in 「投影 CMM」), or the whole entry.
                    hit = re.search(r"\s*".join(map(re.escape, spelling)), technique, re.IGNORECASE)
                    written_as.setdefault(family, []).append(hit.group(0) if hit else " ".join(technique.split()))
                missing_gauges.extend(missing(sorted(families), planned | set(missing_gauges)))
            elif any(term in words for term in _HUMAN) and not any(term in words for term in ("自动", "传感")):
                skipped.append(technique)
            elif not any(words in name or name in words for name in written):
                # Neither a gauge this checker knows nor a planned row: whether it is in scope is engineering's call.
                undecided_at.setdefault(technique, []).extend(used_at)
        if complete and undecided_at:
            named = "、".join(f"“{item}”" for item in undecided_at)
            gaps.append(
                _gap(
                    "control-plan-coverage",
                    "控制计划量具覆盖",
                    f"控制计划测量技术{named}是否属可变数据量具或计数型专用检具未能认定，计划表也没有同名行，需人工判断",
                    read.place_sources(place for places in undecided_at.values() for place in places),
                )
            )
            # What the SQE settles, in plain words; the suite's plan is one, so the question is about the batch.
            # The question sits in this file (one place); where the control plan writes each of them is said in it.
            at = [place for item in undecided_at for place in undecided_at.get(item, ()) if place.cell is not None]
            sheets = {(plan_names.get(id(place), ""), place.cell[0].title) for place in at}
            where = f"《{next(iter(sheets))[0]}》工作表「{next(iter(sheets))[1]}」" if len(sheets) == 1 and next(iter(sheets))[0] else ""

            def cells(item: str) -> str:
                found = list(dict.fromkeys(ref(place.cell[1], place.cell[2]) for place in undecided_at.get(item, ()) if place.cell is not None))
                return f"（{'、'.join(found[:4])}{'等' if len(found) > 4 else ''}）" if where and found else ""

            listed = "、".join(f"“{item}”{cells(item)}" for item in undecided_at)
            ask = f"控制计划{where}的测量技术写了{listed}，计划表里没有同名的行：其中哪些是量具，要在测量系统分析计划表里设行？"
            # At the plan table's heading row, where such rows are added (the control plan's cells are another file's).
            questions.append(read.question("control-plan-gauges", ask, *tables[0].gauge_headings, span=True, merge_scope="batch"))
        if complete and missing_gauges:
            problems.append(f"控制计划“测量技术/评价方法”列使用的{'、'.join(missing_gauges)}在测量系统分析计划表中没有对应行")
            said = "".join(f"“{words}”" for words in dict.fromkeys(words for gauge in missing_gauges for words in written_as.get(gauge, (gauge,))))
            defects.append(
                observed_defect(
                    "control-plan-gauges",
                    f"计划表为控制计划测量技术写的{said}设计划行",
                    f"控制计划测量技术写了{said}，计划表中没有这些量具的行",
                    PLAN_COVERAGE,
                    (
                        *(site for table in tables for site in table.gauge_headings),
                        *(gauge.source for gauge in gauges),
                        *read.place_sources(place for gauge in missing_gauges for place in uses[gauge]),
                    ),
                )
            )
    # Reviewer notes follow the conclusion as their own sentences, never glued on after its full stop.
    asides = [("提示：" + "；".join(notes[:3]) + ("等" if len(notes) > 3 else "") + "（这些不是本条要求的字段，不影响结论）")] if notes else []
    if read_as:
        asides.append("说明：" + "；".join(read_as))
    if skipped:
        asides.append(f"提示：控制计划中以下测量技术未纳入量具覆盖核对（人工目视，或属设备内部工艺参数/破坏性化学、金相试验）：{'、'.join(skipped[:8])}")
    if problems:
        identity = read.absent_plan_identity(rows, tables)
        # No 零件号/适用范围 column is a column to add, not a cell to fill: said so, at the heading read.
        lacking = [table.where for table in tables if not table.pending and "零件号" not in table.roles]
        label = selection.fields["零件号"]
        identified: list[PointOutcome] = []
        if identity and lacking:
            where_lacking = "、".join(lacking) if len(lacking) < len(tables) else ""
            identified = [
                observed_defect(
                    "plan-identity",
                    f"计划表设“{label}”列，每行填写",
                    f"计划表{where_lacking}没有“{label}”列" + ("，其余计划表这一栏空着" if len(lacking) < len(tables) else ""),
                    PLAN_FIELDS,
                    identity,
                )
            ]
        elif identity:
            identified = [observed_defect("plan-identity", f"计划表每行填写“{label}”", f"计划表有行没有填写“{label}”", PLAN_FIELDS, identity)]
        else:
            identified = [observed_defect(f"plan-identity/{index}", f"计划表每行填写“{label}”", text, PLAN_FIELDS, sites) for index, (text, sites) in enumerate(identity_issues)]
        summary = "；".join(problems[:6]) + ("等" if len(problems) > 6 else "")
        return table_proof(read, [*identified, *defects, *gaps], (summary, *asides), questions)
    if gaps:
        return table_proof(read, gaps, ("计划表字段或控制计划量具覆盖尚未核实，需人工复核", *asides), questions)
    return table_met(read, f"测量系统分析计划表全部{len(rows)}个有效行的序号及五类核心字段均已填写，计划分析类型明确，控制计划中的量具均有对应行。", asides)


def _with_study_checks(proof: ClauseProof, studies: Iterable[ClauseProof]) -> ClauseProof:
    studies = tuple(studies)
    checks = tuple(dict.fromkeys(point for study in studies for point in study.target_checks))
    ids = {check.point_id for check in checks}
    receipts = (
        outcome
        for study in studies
        if study.target_checks
        for outcome in study.outcomes
        if isinstance(outcome, Met) or isinstance(outcome, Undetermined) and outcome.gap.point_id in ids or isinstance(outcome, Violated) and outcome.defect.point_id in ids
    )
    return proof.model_copy(
        update={
            "outcomes": tuple(dict.fromkeys((*proof.outcomes, *receipts))),
            "target_checks": checks,
            "notes": tuple(dict.fromkeys((*proof.notes, *(note for study in studies if study.status == "PASS" for note in study.notes)))),
        }
    )


class _StudyKey(NamedTuple):
    """Instrument numbers determine quantity, never whether the study matches the plan."""

    gauge: str
    part: str
    candidates: tuple[str, ...]
    feature: str


@dataclass(frozen=True)
class _GaugeInventory:
    """One part, feature and gauge family. Keep all locations even when a number occurs in several files."""

    instruments: dict[str, list[PlanRow]]
    unidentified: tuple[PlanRow, ...]

    @classmethod
    def collect(cls, rows: list[PlanRow]) -> _GaugeInventory:
        instruments: dict[str, list[PlanRow]] = {}
        unidentified = []
        for row in rows:
            if number := row.instrument_number:
                instruments.setdefault(number, []).append(row)
            else:
                unidentified.append(row)
        return cls(instruments, tuple(unidentified))

    def different_copies(self) -> str:
        """Describe conflicting copies only for the same plan entry, never distinct rows of one file."""
        entries: dict[tuple[str, str], dict[str, list[PlanRow]]] = {}
        for number, rows in self.instruments.items():
            for row in rows:
                serial = _c(row.values.get("序号"))
                if serial:
                    entries.setdefault((serial, _c(row.gauge)), {}).setdefault(number, []).append(row)
        conflicts = []
        for numbers in entries.values():
            if len(numbers) < 2:
                continue
            by_file: dict[str, set[str]] = defaultdict(set)
            for number, group in numbers.items():
                for row in group:
                    by_file[version_of(row.item)].add(number)
            if len({frozenset(keys) for keys in by_file.values()}) < 2:
                continue
            parts = []
            for group in numbers.values():
                files = "》《".join(dict.fromkeys(original_name(r.item) for r in group))
                parts.append(f"《{files}》写{group[0].values['量具编号']}")
            conflicts.append("，".join(parts))
        return "；".join(conflicts)


class _StudyCount(NamedTuple):
    verified: int
    possible: int
    sites: tuple[EvidenceSource, ...]


def _independent_count(studies: list[tuple[str, str, date]], needed: int) -> int:
    """A study sharing one identifier with each of two independent studies must not displace both."""
    if len(studies) <= 1 or needed <= 1:
        return min(needed, len(studies))
    limit = min(needed, *(len(set(column)) for column in zip(*studies, strict=True)))
    if limit == len(studies):
        return limit
    best = 1
    for index, (person, sample, day) in enumerate(studies):
        if best == limit or len(studies) - index <= best:
            break
        rest = [s for s in studies[index + 1 :] if s[0] != person and s[1] != sample and s[2] != day]
        best = max(best, 1 + _independent_count(rest, limit - 1))
    return best


def _count_studies(read: MsaFacts, reports: list[Report], needed: int) -> _StudyCount:
    """File names, page numbers and gauge numbers cannot establish independent replications."""
    if len(reports) <= 1:
        return _StudyCount(len(reports), len(reports), ())
    sites: list[EvidenceSource] = []
    known: set[tuple[str, str, date]] = set()
    unresolved = 0
    for report in reports:
        keys = []
        for role in ("appraiser", "sample", "study_date"):
            values = {v for v, _ in report.observations.get(role, ())}
            if len(values) != 1 or not (sources := read.cited_observations(report, role, values)):
                break
            value = _c(next(iter(values)))
            if not value or UNREADABLE in value or value in _PLACEHOLDERS | _DECLARED_NA:
                break
            sites.extend(sources)
            keys.append(value)
        if len(keys) == 3 and (day := re.fullmatch(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:00:00:00)?", keys[2])):
            try:
                known.add((keys[0], keys[1], date(*(int(v) for v in day.groups()))))
                continue
            except ValueError:
                pass
        unresolved += 1
    # A matching report proves one study even if its replication identifiers are incomplete.
    verified = max(1, _independent_count(sorted(known), needed))
    return _StudyCount(verified, len(known) + unresolved, tuple(dict.fromkeys(sites)))


def study_coverage(read: MsaFacts, selection: StudyCoverage) -> ClauseProof:
    ctx = read.scope
    plan, main, scope = read.suite_plan(ctx)
    underlying = read.reports_of(ctx, read.target)
    own = [report for report in underlying if report.kind != "Cgk"]
    facts = read_statements(request for report in own for request in _statements(report, selection))
    study_results = [(report, proof_all(*conditions(report, facts, read, selection=selection))) for report in own]
    proof = _report_plan_match(read, plan, main, scope, underlying, study_results, selection)
    return _with_study_checks(proof, (proof for _, proof in study_results))


def _report_plan_match(
    read: MsaFacts, plan: list[PlanRow], main: Any, scope: PlanScope, underlying: list[Report], study_results: list[tuple[Report, ClauseProof]], selection: StudyCoverage
) -> ClauseProof:
    ctx = read.scope
    own = [report for report, _result in study_results]
    batch_parts: list[set[str]] = []

    def written_parts(part: str) -> bool:
        """Whether a submitted original writes a part number other than ``part``: read once, only when asked."""
        if not batch_parts:
            batch_parts.append(_written_parts(read))
        return bool(batch_parts[0] - {part.strip()})

    failures, opens, notes, passed, said_here = [], [], [], [], []
    questions: list[FactQuestion | None] = []
    # Each proven defect and open reading, with the place it points at; the sentences the supplier is shown stay in the notes.
    outcomes: list[PointOutcome] = []

    def hold(text: str, point_id: str = "report-match", label: str = "报告与计划的对应", sources: Iterable[EvidenceSource] = ()) -> None:
        opens.append(text)
        outcomes.append(_gap(point_id, label, text, sources))

    def matching_sites(rows: Iterable[PlanRow], studies: Iterable[Report]) -> Iterable[EvidenceSource]:
        for row in rows:
            yield from (site for _, site in row.part_sites)
            yield from read.located_fields(row, "量具名称", "特性名称")
        for study in studies:
            for role, values in (("part", study.subject_codes), ("gauge", study.names), ("feature", study.studied)):
                sites = read.cited_observations(study, role, values)
                read.facts.reads.include(sites)
                yield from sites

    def fail(text: str, point_id: str, requirement: str, quote: str, sources: Iterable[EvidenceSource | None] = (), *, observation: str = "") -> None:
        failures.append(text)
        outcomes.append(observed_defect(point_id, requirement, observation or text, quote, sources))
        if observation:
            said_here.append(text)

    for report, result in study_results:
        read.cite_report(report)
        if result.status == "PASS":
            passed.append(checked(report))
        else:
            # What the study shows to be wrong or still unread, with the sentences the supplier is shown.
            outcomes.extend(pending_outcomes(result.outcomes))
            said_here.extend(result.notes)
            (failures if result.status == "NG" else opens).append(_why(result))
        if report.kind == "Kappa" and report.has_kappa_components:
            if report.overall:
                notes.append(f"{report.label}分项值：{_kappa_values(report)}。仅以总体Kappa核对门槛")
            else:
                notes.append(f"{report.label}没有总体Kappa，已按{selection.bound('Kappa').lower}逐项核对分项值；请供应商在报告中补充总体Kappa")
    suite_level = read.mine(main)
    reports = read.all_reports(ctx)
    # With a plan in the batch, a Cg/Cgk report writing no gauge number counts as absent here (product owner,
    # 2026-12-06): no defect of this clause lands on it; its gauge's defects go to that gauge's GR&R or Kappa report,
    # else to the plan's file.
    voided = {id(report) for report in reports if plan and _unnumbered_cgk(read, report, plan)}
    void = lambda report: id(report) in voided  # noqa: E731
    elsewhere: list[str] = []  # Defects of other files' gauges: not in this file's scope.
    # A suite without any plan table fails in every one of its files (product owner, 2026-11-24).
    if not plan:
        if scope.unread:
            hold(f"同批次《{'》《'.join(scope.unread)}》有扫描页未读全或量具表列头看不清，尚不能确认是否有测量系统分析计划表")
        else:
            fail("文件内及同批次文件中没有测量系统分析计划表", "msa-plan-missing", "文件内或同批次文件中有测量系统分析计划表", SUITE_PLAN, read.facts.reads.sources)
    elif scope.incomplete and suite_level:
        hold("同批次量具清单或计划表的配对范围尚未核实，需核对原件。")
    if suite_level:
        if not any(report.kind in ("GRR", "Kappa") for report in reports):
            if any(read.unread_pages(item) for item in read.suite()):
                hold("套件包含扫描页，不能仅根据文本提取断定缺少GR&R或Kappa报告")
            else:
                fail("文件内及同批次文件中没有重复性及再现性（GR&R）报告或Kappa报告", "msa-report-missing", "文件内或同批次文件中有GR&R报告或Kappa报告", SUITE_REPORT, read.facts.reads.sources)
    groups: dict[_StudyKey, list[PlanRow]] = {}
    unknown_gauges: list[PlanRow] = []
    for row in plan:
        gauge = row.gauge
        where = f"《{original_name(row.item)}》{row.place if row.place is not None else f'“{row.sheet}”第{row.row}行'}"
        key = gauge_family(gauge) or _c(gauge)
        if UNREADABLE in gauge:
            # A name the transcription could not read is no gauge without a report: the item is not audited.
            unknown_gauges.append(row)
            hold(f"{where}量具名称看不清（扫描页机器两次转写不一致），该项未审，需对照原件", sources=read.located_fields(row, "量具名称"))
            continue
        if not _c(gauge) or _c(gauge) in _PLACEHOLDERS:
            if suite_level:
                hold(f"{where}量具名称{'为空' if not _c(gauge) else '为占位词“' + gauge + '”'}，该项未审")
            continue
        if gauge_kind(gauge) == "mixed":
            if read.mine(read.gauge_file(ctx, key, "", main, void)):
                hold(f"{where}量具名称“{gauge}”跨计数型与计量型，无法判定属哪一类，需人工判断")
            continue
        groups.setdefault(_StudyKey(key, row.part_number, row.part_candidates, row.values.get("特性名称", "")), []).append(row)
    # A passing sibling never authenticates this file's own study.
    for report_index, report in enumerate(own, start=1):
        if report.kind in ("GRR", "Kappa") and not report.names and not _c(report.characteristic):
            # The report's own defect: with neither key written it matches no plan row, so this item is not audited.
            hold(f"{report.label}没有写量具名称，也没有写所判特性，对不上计划表的任何一行，该项未审；请在本报告写明量具名称和所判特性")
            # What the SQE settles is the report's own result; which plan row it is the study of is the supplier's to
            # write (this clause's finding on the plan row says so), not asked here. What was read of it is said.
            read_of = []
            if report.kind == "Kappa" and not report.overall and report.has_kappa_components:
                low = [value for value in report.kappas if not selection.bound("Kappa").accepts(str(value))]
                threshold = selection.bound("Kappa").lower
                read_of.append(f"报告没有总体 Kappa，{_kappa_values(report)}，" + (f"都不低于 {threshold}" if not low else f"有{len(low)}个低于 {threshold}"))
            if said := _conclusions(report):
                read_of.append(said)
            ask = report.label + (f"：{'；'.join(read_of)}。" if read_of else "") + "这份报告自身的结果是否合格？"
            # At the cells the question asks about: what the report says it is (part number, gauge) through its values
            # and conclusions, one range.
            if asked := read.question(f"report-row:{report_index}", ask, *report.identity_cells, *report.result_cells, *report.study_cells, span=True):
                questions.append(asked)
            continue
        plan_matches = [row for rows in groups.values() if report.named(rows[0].gauge) for row in rows]
        if not plan_matches or report.kind not in ("GRR", "Kappa"):
            continue
        open_match = (
            bool(scope.unread)
            or any(row.part_open for row in plan_matches)
            or any(row.part_open or not row.part_sites or report.subject_codes.intersection(row.part_numbers) for row in unknown_gauges)
        )
        same_part = [row for row in plan_matches if report.subject_codes == {row.part_number}]
        if not same_part:
            code = next(iter(report.subject_codes)) if len(report.subject_codes) == 1 else None
            # A report must differ from every cited candidate before it can be rejected.
            candidates_by_site = tuple(dict.fromkeys(site for row in plan_matches for site in row.part_sites))
            required = tuple(dict.fromkeys(part for part, _ in candidates_by_site))
            if code and code not in required and not open_match and all(row.part_sites for row in plan_matches):
                actual = read.cited_observations(report, "part", (code,))
                point = f"{report.where}/part"
                requirement = "报告的零件号与计划中同量具的零件号一致"
                if not actual:
                    hold(f"{report.label}未能定位报告中的零件号", point, requirement)
                    continue
                plan_gauges = [read.located_fields(row, "量具名称") for row in plan_matches]
                study_gauges = read.cited_observations(report, "gauge", report.names)
                if not study_gauges or not all(plan_gauges):
                    hold(f"{report.label}未能定位报告和计划中用于配对的量具名称", point, requirement, actual)
                    continue
                gauges = (*dict.fromkeys(s for sites in plan_gauges for s in sites), *study_gauges)
                parts = tuple(dict.fromkeys(source for _, source in candidates_by_site))
                mismatch = f"{report.label}所写零件号{code}与计划中该量具的零件号不符"
                if len(required) == 1:
                    evidence = observed_conflict(
                        point, "同量具的零件号", MATCH_KEY, requirement, mismatch, ("测量系统计划", required[0], parts[0]), ("本报告", code, actual[0]), extra=(*parts[1:], *actual[1:], *gauges)
                    )
                else:
                    mismatch += f"（计划写{'、'.join(required)}，报告零件号与每一个都不同）"
                    evidence = observed_defect(point, requirement, mismatch, MATCH_KEY, (*parts, *actual, *gauges))
                failures.append(mismatch)
                said_here.append(mismatch)
                outcomes.append(evidence)
            elif code and (listed := next((row.part_candidates for row in plan_matches if code in row.part_candidates), ())):
                hold(f"{report.label}所写零件号{code}是计划表头所写{'、'.join(listed)}之一，计划的零件号定不下来，不能确认它对应的计划行", sources=matching_sites(plan_matches, [report]))
            else:
                hold(f"{report.label}未能唯一核实对应计划行的零件号", sources=matching_sites(plan_matches, [report]))
        else:
            checks = [plan_feature_match(row.values.get("特性名称", ""), report) for row in same_part]
            if any_of(checks) is not True:
                if None in checks or (open_match and report.studied):
                    hold(f"{report.label}所判特性未能与同零件、同量具的计划行明确对应", sources=matching_sites(same_part, [report]))
                else:
                    fail(
                        f"{report.label}未写出与同零件、同量具计划行匹配的特性", f"{report.where}/feature", "报告写明与同零件、同量具计划行匹配的所判特性", FEATURE_STATED, read.report_sources(report)
                    )
    matched_here: list[str] = []
    for (key, part, others, feature), rows in groups.items():
        for row in rows:
            for field in ("零件号", "特性名称", "量具名称", "量具编号"):
                if field in row.fields:
                    read.named(row.fields[field])
        gauge = rows[0].gauge
        kind = gauge_kind(gauge)
        if kind == "unknown":
            kind = declared_kind(row.values.get("量具类型", "") for row in rows)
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
            or scope.incomplete
            or any(not r.subject_codes or (part in r.subject_codes and len(r.subject_codes) > 1) for r in candidates)
            or any(ok is None for _, ok in readings)
        )
        inventory = _GaugeInventory.collect(rows)
        instruments = len(inventory.instruments)
        count = _count_studies(read, matched, instruments + len(inventory.unidentified))
        where = "、".join(dict.fromkeys(row.where or f"第{row.row}行" for row in rows))
        label = "以评价者为对象的Kappa研究" if counting else "GR&R报告"
        owner = read.gauge_file(ctx, key, wanted, main, void)
        defect = ""
        shortfall = False
        near: list[Report] = []
        # Without any study of the required kind naming this gauge, the missing study is proven whatever the row's part or characteristic.
        if not matched and unknown and (candidates or scope.incomplete):
            if read.mine(owner):
                if undetermined:
                    hold(
                        f"计划表{where}“{gauge}”的零件号定不下来（表头写{'、'.join(others)}），{'、'.join(r.label for r in undetermined[:2])}所写零件号是其中之一或未写，未能核实对应关系",
                        sources=matching_sites(rows, undetermined),
                    )
                else:
                    hold(f"计划表{where}“{gauge}”未能核实同一零件号及所判特性“{feature}”的报告", sources=matching_sites(rows, candidates))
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
            copies = inventory.different_copies()
            # An unidentified occurrence may be another copy or a different instrument. It cannot
            # reduce a proven shortfall, nor turn an otherwise unverified count into a pass.
            if read.mine(owner) and inventory.unidentified and count.verified < instruments + len(inventory.unidentified):
                hold(
                    f"计划表{where}“{gauge}”有量具编号不明，不能确认实际台数",
                    f"{key}/{part}/{feature}/numbers",
                    "量具编号",
                    (source for row in inventory.unidentified for source in read.located_fields(row, "量具编号")),
                )
            if count.verified < instruments:
                if unknown or count.possible >= instruments:
                    if read.mine(owner):
                        hold(f"计划表{where}“{gauge}”的独立报告份数未能核实，请核对评价者、样本编号和测量日期", sources=count.sites)
                    continue
                shortfall = True
                limit = "只有" if count.verified == count.possible else "最多"
                defect = f"同类量具报告份数不足：计划表列出{instruments}台“{gauge}”（{where}），匹配的{label}{limit}{count.possible}份，至少还需补{instruments - count.possible}份"
                if copies:
                    defect += f"（各副本写的量具编号不一致：{copies}。各不同编号各算一台，请核对编号或补齐对应的{label}）"
        titles = Counter(_c(r.where) for r in matched)
        if not defect and count.verified > 1 and any(n > 1 for n in titles.values()) and len({_c(n) for r in matched for n in r.numbers}) < len(matched) and read.mine(owner):
            notes.append(f"计划表{where}“{gauge}”的{count.verified}份{label}名称相同，已按评价者、样本编号和测量日期不同分别计数；请报告按量具编号命名")
        if read.mine(owner):
            if defect:
                failures.append(defect)
                operands = tuple(src for row in rows for src in read.located_fields(row, "零件号", "量具名称", "特性名称", "量具编号"))
                if shortfall:
                    operands += (*count.sites, *(src for report in matched for src in read.report_sources(report)))
                found_here: list[Violated | Undetermined] = []
                # A plan alone cannot prove the absence or number of other people's count.
                # Attach only a failed pairing whose two sides can actually be shown.
                for index, (candidate, matches_feature) in enumerate(readings):
                    refs = read.cited_observations(candidate, "feature", candidate.studied)
                    part_refs = read.cited_observations(candidate, "part", (part,))
                    if not matched and matches_feature is False and operands and refs and part_refs:
                        found_here.append(
                            observed_defect(
                                f"{key}/{part}/{feature}/{where}/{index}",
                                f"有零件号、量具名称与计划行相同，且写明所判特性“{feature}”的{label}",
                                f"计划行特性为“{feature}”，同零件号同量具的{_studied('所判特性', candidate.studied)}",
                                MATCH_KEY,
                                (*operands, *part_refs, *refs),
                            )
                        )
                # What the supplier sees, in plain words: what the plan and the studies write, and what to make of it.
                plain: tuple[str, str, str, tuple[EvidenceSource, ...]] | None = None
                if shortfall and copies:
                    # The number each matched study writes, where it was read: which copy of the plan disagrees with it.
                    studied = [(study, read.cited_observations(study, "number", study.numbers)) for study in matched if study.numbers]
                    said = "；".join(dict.fromkeys(f"{study.label}的{label}写{'、'.join(dict.fromkeys(study.numbers))}" for study, cells in studied if cells))
                    plain = (
                        f"{where}-copies",
                        f"各份计划表{where}“{gauge}”的量具编号改成一致；确有另一台的，为它补{label}",
                        f"计划表{where}“{gauge}”的量具编号各份写得不一样：{copies}" + (f"；{said}" if said else ""),
                        (
                            *operands,
                            *(src for _study, cells in studied for src in cells),
                        ),
                    )
                elif not matched and not found_here:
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
                    copies_at = len({version_of(row.item) for row in rows}) > 1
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
                            *(src for study in near[:3] for src in read.report_sources(study)),
                            *(src for study in blank for src in read.cited_observations(study, "part", study.subject_codes) or read.report_sources(study)),
                        ),
                    )
                if plain:
                    found_here.append(observed_defect(f"{key}/{part}/{plain[0]}", plain[1], plain[2], REPORT_COUNT if shortfall else EVERY_GAUGE, plain[3]))
                if found_here:
                    said_here.append(defect)
                else:
                    found_here.append(
                        observed_defect(
                            f"{'shortfall' if shortfall else 'unmatched'}/{key}/{part}/{where}",
                            f"计划表{where}“{gauge}”的{label}份数不少于计划列出的台数" if shortfall else f"计划表{where}“{gauge}”有匹配的{label}",
                            defect,
                            REPORT_COUNT if shortfall else EVERY_GAUGE,
                            operands,
                        )
                    )
                outcomes.extend(found_here)
            else:
                matched_here.append(f"计划表{where}“{gauge}”有{count.verified}份零件号、量具名称匹配且写明所判特性的{label}（{'、'.join(dict.fromkeys(r.label for r in matched))}）")
        elif defect:
            elsewhere.append(f"“{gauge}”的问题写在《{original_name(owner)}》的意见里")
    if elsewhere:
        notes.append("计划表中" + "；".join(elsewhere))
    tail = ("提示：" + "；".join(notes) + "。") if notes else ""
    if failures:
        return table_proof(read, outcomes, (*said_here, tail))
    if opens:
        return table_proof(read, outcomes, (*said_here, tail), questions)
    done = []
    if passed:
        done.append("本文件报告" + "；".join(passed))
    done.extend(matched_here)
    if not done:
        if elsewhere or (underlying and all(report.kind == "Cgk" for report in underlying)):
            done.append("本文件没有GR&R或Kappa报告，已核对没有归本文件的量具缺陷")
        else:
            return table_unread(read, "report-unverified", "本文件对应的报告或量具", "尚不能核实本文件对应的报告或量具，不按空结果通过。" + tail)
    if absent := [report for report in underlying if void(report)]:
        done.append(f"{'、'.join(report.label for report in absent)}为Cg/Cgk报告，“测量设备”区没写量具编号，本条按不存在处理，不在它上面记本条的缺陷")
    if read.doc.path.suffix.lower() == ".pdf" and ctx.workbook is None:
        # No translated table is needed when this original supplies only readable studies and another original supplies their plan rows.
        if suite_level or not own or read.unread_pages() or read.pdf_mentions("测量系统分析计划", "MSA计划"):
            return table_unread(read, "pdf-plan-unread", "PDF原件的计划表", "PDF原件未能读出计划表，且不能确认仅凭报告原页和同批次计划已覆盖本文件，需人工复核。")
        for report in own:
            if report.kind not in ("GRR", "Kappa") or not report.pdf_evidence:
                return table_unread(read, f"{report.where}/pdf-evidence", "报告原页", f"{report.label}原页未取得足以判定的报告证据，需人工复核。")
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
                return table_unread(read, f"{report.where}/pdf-match", "报告原页与计划的对应", f"{report.label}未能从原页和同批次计划核实零件号、量具与特性，需人工复核。")
            read.named(matching)
    return table_met(read, "；".join(done) + "。", (tail,))


def plan_gauges(read: MsaFacts, selection: PlanStudy) -> ClauseProof:
    ctx = read.scope
    plans = read.batch_files(selection.source)
    if not plans:
        try:
            parts = {number for report in read.reports_of(ctx, read.target) for number in report.subject_codes}
        except ReadAbort as stop:
            if not stop.unread:
                raise
            parts = set()
        read.need("采购件质量计划（PGQP1）", part=next(iter(parts)) if len(parts) == 1 else None)
        return table_supplied(read, [], ("同批次没有包含PGQP1表的《采购件质量计划》文件",))
    if len(plans) > 1:
        return table_unread(read, "pgqp1-ambiguous", "采购件质量计划", "同批次有多份采购件质量计划，尚不能确定按哪一份核对，需人工复核。")
    rows, parts, sheets = read.pgqp1_rows(ctx, plans[0], exact_part=True)
    plan_gap = read.facts.coverage_gap(plans[0])
    if not sheets:
        if plan_gap:
            return table_unread(read, "pgqp1-table", "PGQP1表", f"尚不能确认是否包含PGQP1表：{plan_gap}")
        site = EvidenceSource(file_version_id=version_of(plans[0]), kind="structure", locator=FileSpan(), excerpt="")
        return table_proof(read, [observed_defect("pgqp1-table", "同批次《采购件质量计划》包含PGQP1表", "同批次《采购件质量计划》中没有PGQP1表。", PGQP1_PLAN, (site,))])
    counting, mixed = [], []
    for row, name, special, gauge in rows:
        kind = gauge_kind(gauge)
        if kind in {"mixed", "unknown"}:
            mixed.append(f"第{row}行“{name}”测量设备“{gauge}”")
        elif kind == "counting" and attribute_instrument(gauge):
            counting.append((row, name, special, gauge))
    if not counting:
        if plan_gap:
            return table_unread(read, "pgqp1-counting-scope", "PGQP1的计数型量具范围", f"PGQP1的计数型量具范围尚未核实：{plan_gap}")
        if mixed:
            return table_unread(read, "pgqp1-gauge-kind", "PGQP1的测量设备", "PGQP1" + "；".join(mixed[:3]) + "写法看不出是否属计数型，需人工判断。")
        for row, name, special, gauge in rows:
            read.feature_witness(f"PGQP1第{row}行", name, special, gauge)
        return table_met(read, "PGQP1重要特性中没有通止规、塞规、塞尺等计数型量具项目，本条无判定对象。")
    if len(parts) != 1:
        return table_unread(read, "pgqp1-part", "PGQP1的零件号", f"采购件质量计划PGQP1的零件号未能唯一读取（读到：{'、'.join(sorted(parts)) or '无'}），尚不能确认同零件号的Kappa文件，需人工复核。")
    part = next(iter(parts))
    kappas = [report for report in read.all_reports(ctx) if report.kind == "Kappa"]
    same = [report for report in kappas if report.subject_codes == {part}]
    uncertain = [r for r in kappas if not r.subject_codes or len(r.subject_codes) > 1 and part in r.subject_codes]
    missing = []
    found_defects: list[PointOutcome] = []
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
        compared_with: list[Violated | Undetermined] = []
        for index, candidate in enumerate(same):
            compared = read.cited_observations(candidate, "feature", candidate.studied)
            candidate_part = read.cited_observations(candidate, "part", (part,))
            if sources and compared and candidate_part and shown:
                compared_with.append(
                    observed_defect(
                        f"{part}/{row}/{name}/{gauge}/candidate/{index}",
                        f"有零件号为{part}、载明所判特性{shown}的Kappa独立文件（以评价者为对象）",
                        f"{shown}用“{gauge}”判定，零件号为{part}的Kappa{_studied('所判特性', candidate.studied)}",
                        KAPPA_FILE,
                        (*sources, *candidate_part, *compared),
                    )
                )
        found_defects.extend(
            compared_with
            or [observed_defect(f"{part}/{row}/{name}/{gauge}", f"有零件号为{part}、载明所判特性{shown or '“' + name + '”'}的Kappa独立文件（以评价者为对象）", observation, KAPPA_FILE, sources)]
        )
    if mixed:
        study_gaps.append("PGQP1" + "；".join(mixed[:2]) + "写法看不出是否属计数型，需人工判断")
    gaps = [_gap("kappa-coverage", "Kappa研究覆盖", text) for text in study_gaps]
    if missing:
        read.need("Kappa报告", part=part)
        return table_supplied(read, [*found_defects, *gaps], ("；".join(missing[:4]) + ("等" if len(missing) > 4 else ""),))
    if gaps:
        return table_proof(read, gaps)
    return table_met(read, f"PGQP1重要特性中{len(counting)}个计数型量具项目均有同零件号{part}、载明所判特性的Kappa研究。")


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
_OUTGOING_SCOPE = "若控制计划（CP）存在出货检验／GP12 类工序"


def _inspection_roles(name: str) -> set[str]:
    words = _c(name).replace("最终检验", "终检")
    return {
        match[0]
        for match in re.finditer(r"出货检验|(?<![a-z])gp12(?![a-z0-9])|终检", words)
        if not words[: match.start()].endswith(("非", "不含", "不属", "不属于", "无需")) and not words[match.end() :].startswith(("前", "后"))
    }


def _inspector_reports(read: MsaFacts, reports: list[Report], roles: dict[PlanOperation, set[str]]) -> dict[PlanOperation, tuple[Report, tuple[EvidenceSource, ...]]]:
    """Only a personnel study traceable to one of the plan's operations covers its visual methods."""
    found: dict[PlanOperation, tuple[Report, tuple[EvidenceSource, ...]]] = {}
    for report in reports:
        subjects = [(field, text) for field in ("subject", "gauge") for text, _ in report.observations.get(field, ())]
        candidates: set[PlanOperation] = set()
        evidence: list[EvidenceSource] = []
        for field, subject in [*subjects, ("title", report.title)]:
            if not any(term in _c(subject) for term in ("人员", "检验员", "检查员", "检测员", "质检员", "inspector")):
                continue
            matches = [op for op, tags in roles.items() if tags & _inspection_roles(subject)]
            # The part cell already names the worksheet. A written study subject needs its own location.
            if field != "title":
                if not (refs := read.cited_observations(report, field, (subject,))):
                    continue
                evidence.extend(refs)
            candidates.update([op for op in matches if _c(op.name) in _c(subject)] or matches)
        if len(candidates) == 1:
            found.setdefault(candidates.pop(), (report, tuple(evidence)))
    return found


def _shipping_check(op: PlanOperation, entry: LocatedMethod) -> bool:
    """A sampling frequency, inspector's name or visual method alone says nothing about outgoing inspection."""
    spec = _c(entry.fields.get("CP规格公差"))
    shipping = any(word in _c(op.name) for word in ("发货", "交付", "delivery"))
    return shipping and bool(re.search(r"(?:发货|出货|交付)前.*(?:检验|检测|检查)", spec) or _inspection_roles(spec))


def control_gauges(read: MsaFacts, selection: OutgoingStudy) -> ClauseProof:
    ctx = read.scope
    plans = read.batch_files(selection.source)
    if not plans:
        read.need("控制计划")
        return table_supplied(read, [], ("同批次没有《控制计划》",))
    outcomes: list[PointOutcome] = []
    for plan in plans:
        prefix = f"《{original_name(plan)}》："

        def hold(point: str, label: str, reason: str, sources: Iterable[EvidenceSource] = ()) -> None:
            outcomes.append(_gap(f"{plan.audit_id}/{point}", label, prefix + reason, sources))

        try:
            row_count, rows, identity = read.operation_rows(plan)
        except ReadAbort as stop:
            if stop.status != "UNABLE":
                raise
            hold("control-plan-unread", "控制计划", stop.message)
            continue
        if gap := read.facts.coverage_gap(plan):
            hold("control-plan-coverage", "控制计划", gap)
        if not row_count or not rows:
            hold(
                "control-plan-rows",
                "控制计划",
                "控制计划中未读到评价测量技术行，尚不能确认出货检验/GP12工序是否有人为检测" if not row_count else "控制计划缺工序名称列，属文件结构问题，不能当作没有出货检验工序",
            )
            continue
        roles = {op: tags for entry in rows for op in entry.owners if (tags := _inspection_roles(op.name))}
        manual: list[tuple[PlanOperation, LocatedMethod]] = []
        basis: list[EvidenceSource] = []
        transport: list[str] = []
        for entry in rows:
            mark = entry.fields.get("CP特殊特性")
            if len(entry.owners) == 1 and entry.owners[0] in roles and mark and "gp12" in _inspection_roles(mark) and (marked := read.place_sources((mark,))):
                roles[entry.owners[0]].add("gp12")
                basis.extend(marked)
            if not any(term in _c(entry.method) for term in _HUMAN):
                continue
            if not entry.owners:
                hold(f"unassigned/{entry.row}", "控制计划的工序名称", f"第{entry.row}行“{entry.method}”未能对应到工序", read.place_sources(entry.positions))
            for operation in entry.owners:
                if operation in roles:
                    manual.append((operation, entry))
                    continue
                if not _shipping_check(operation, entry):
                    continue
                sources = read.place_sources((*entry.positions, *entry.fields.values()))
                basis.extend(sources)
                features = [_c(entry.fields.get(field)) for field in ("CP产品特性", "CP过程特性")]
                conflicting = any(_inspection_roles(value) for value in entry.fields.values())
                if not sources:
                    hold(f"shipping/{entry.row}", "发货工序", "发货前检验要求未能定位到原件")
                elif not conflicting and any(term in text for text in features for term in ("运输", "搬运", "transportation")):
                    transport.append(f"第{entry.row}行“{operation.name}”标明运输或搬运，发货前检查不另作出货检验工序")
                else:
                    question = f"{prefix}第{entry.row}行“{operation.name}”要求发货前检查且有“{entry.method}”，该工序是否属于出货检验／GP12 类工序？"
                    point = f"{plan.audit_id}/{operation.sheet}/{entry.row}/shipping"
                    outcomes.append(Undetermined(gap=RuleGap(point_id=point, merge_scope="batch", rule_quote=_OUTGOING_SCOPE, question=question, sources=sources)))
        delivery = "".join(f"；{note}" for note in transport)
        if not manual:
            if not str(plan.file_url).lower().endswith(".pdf"):
                for entry in rows:
                    basis.extend(read.place_sources(entry.positions))
            else:
                basis.extend(site for site in read.searched_sources() if site.file_version_id == version_of(plan))
            summary = prefix + "提示：本批次控制计划未发现出货检验/GP12工序，或该类工序没有人工、目视、目测等人为检测方法（客观无检测对象，按条文判通过）" + delivery
            if basis:
                outcomes.append(Met(witnesses=tuple(dict.fromkeys(basis)), summary=summary))
            else:
                hold("control-plan-methods", "控制计划", "未能定位工序及评价测量技术")
            continue
        if identity is None or not (plan_refs := read.place_sources((identity,))):
            hold("control-plan-part", "控制计划的零件号", "控制计划未能读出唯一的零件号，尚不能确认同零件号的Kappa文件")
            continue
        part = str(identity)
        all_kappas = [r for r in read.all_reports(ctx) if r.kind == "Kappa"]
        kappas = [r for r in all_kappas if r.subject_codes == {part}]
        inspectors = _inspector_reports(read, kappas, roles)
        unresolved_part = any(not r.subject_codes or (len(r.subject_codes) > 1 and part in r.subject_codes) for r in all_kappas)
        missing_rows: dict[tuple[str, str, str], set[int]] = defaultdict(set)
        uncertain_rows: dict[tuple[str, str, str], set[int]] = defaultdict(set)
        traced: dict[str, list[str]] = defaultdict(list)
        witnesses: dict[tuple[str, str, str], list[EvidenceSource]] = defaultdict(list)
        for operation, entry in manual:
            method, row = str(entry.method), entry.row
            method_refs = read.place_sources(entry.positions)
            if len(method_refs) != len(entry.positions):
                hold(f"{operation.sheet}/{row}/method", "控制计划的检测方法", f"第{row}行工序及检测方法无法完整定位", method_refs)
                continue
            refs = [*plan_refs, *method_refs]
            # A matching gauge is sufficient in its own right. MSA:2 alone judges the result.
            exact = next(((r, name) for r in kappas for name in r.names if _c(name) in {"综合检具", _c(method)}), None)
            if exact:
                witness, name = exact
                subject_refs = read.cited_observations(witness, "gauge", (name,))
            elif operation in inspectors:
                witness, subject_refs = inspectors[operation]
                traced[witness.label].append(f"第{row}行“{method}”")
            else:
                gaps = uncertain_rows if len(entry.owners) > 1 or unresolved_part else missing_rows
                key = operation.sheet, str(operation.name), method
                gaps[key].add(row)
                witnesses[key].extend(refs)
                continue
            part_refs = read.cited_observations(witness, "part", (part,))
            kappa_refs = read.cited_observations(witness, "method", ("Kappa",))
            if not part_refs or (exact and not subject_refs) or (not kappa_refs and "kappa" not in _c(witness.title)):
                hold(f"{operation.sheet}/{row}/study", "Kappa原件", f"{witness.label}的件号、量具或研究类型无法完整定位", refs)
                continue
            basis.extend((*refs, *part_refs, *subject_refs, *kappa_refs))
        success = "控制计划出货检验/GP12的人为检测均有同零件号的Kappa文件覆盖" + delivery
        for label, positions in traced.items():
            shown = "、".join(positions[:4]) + (f"等{len(positions)}行" if len(positions) > 4 else "")
            success += f"；留痕提示：{shown}由{label}覆盖（分析对象对应本工序检验人员）"
        if missing_rows:
            read.need("Kappa报告", part=part)
            every = list(dict.fromkeys(source for key in missing_rows for source in witnesses[key]))
            outcomes.append(
                observed_defect(
                    f"{plan.audit_id}/missing-kappa",
                    f"有零件号为{part}、量具名称相同或为综合检具、或能对应到该工序检验人员的Kappa独立文件",
                    f"{prefix}{_located_rows(missing_rows)}：同批次没有这样的文件",
                    OUTGOING_KAPPA,
                    every,
                )
            )
            for key in missing_rows:
                sheet, op, method = key
                for index, candidate in enumerate(kappas):
                    gauge_refs = read.cited_observations(candidate, "gauge", candidate.names)
                    part_refs = read.cited_observations(candidate, "part", (part,))
                    if witnesses[key] and gauge_refs and part_refs:
                        outcomes.append(
                            observed_defect(
                                f"{plan.audit_id}/{sheet}/{op}/{method}/candidate/{index}",
                                f"有零件号为{part}、量具名称为“{method}”或“综合检具”，或以“{op}”检验人员为分析对象的Kappa独立文件",
                                f"“{op}”用“{method}”检测，零件号为{part}的Kappa{_studied('量具名称', candidate.names)}",
                                OUTGOING_KAPPA,
                                (*witnesses[key], *part_refs, *gauge_refs),
                            )
                        )
        if uncertain_rows:
            problem = "尚不能确定工序归属或候选Kappa研究的件号"
            for key, row_ids in uncertain_rows.items():
                sheet, op, method = key
                hold(f"{sheet}/{op}/{method}", _located_rows({key: row_ids}), problem, witnesses[key])
        if basis and not missing_rows and not uncertain_rows:
            outcomes.append(Met(witnesses=tuple(dict.fromkeys(basis)), summary=prefix + success))
    return table_supplied(read, outcomes)


def gauge_capability(read: MsaFacts, selection: GaugeCapability) -> ClauseProof:
    minimum = selection.fields["Cg"].lower
    ctx = read.scope
    name = original_name(read.target)
    groups, requirement = read.cgk_blocks(ctx)
    if not groups:
        terms = ("cgk", "能力指数", "capabilityindex")
        sheets = ctx.workbook.worksheets if ctx.workbook is not None else ()
        written = [(ws, row, col, _c(value)) for ws in sheets for (row, col), value in read.grid(ctx, ws).items()]
        # A printed title can follow a cover page. A plan's method cell "Cgk" is not a report title.
        heading = re.compile(r"(?:测量系统|测量|量具)?(?:能力指数|capabilityindex|cgk)(?:报告|研究|分析|评定|report|study)*")
        title = next(((ws, row, col) for ws, row, col, text in written if text != "cgk" and heading.fullmatch(text)), None)
        header = title is not None or any(term in _c(text) for text in (name, *(ws.title for ws in sheets)) for term in terms)
        if read.doc.path.suffix.lower() == ".pdf" and (header or read.pdf_mentions("Cgk", "能力指数", "Capability Index")):
            return table_unread(read, "cgk-pdf-unread", "Cg/Cgk评定区", "原件提到能力指数，但未能在 PDF 表中定位评定区，需人工复核。")
        if not header:
            if pages := read.unread_pages():
                return table_unread(read, "cgk-pages-unread", "Cg/Cgk评定区", f"原件第{'、'.join(map(str, pages))}页扫描内容未读全，尚不能确认是否含Cg/Cgk评定区，需人工复核。")
            return table_not_applicable(read, "本文件不是含Cg/Cgk评定区的测量能力报告（文件名、工作表名和表头均无Cgk、能力指数、Capability Index）。")
        if pages := read.unread_pages():
            return table_unread(read, "cgk-pages-unread", "Cg/Cgk评定区", f"原件第{'、'.join(map(str, pages))}页扫描内容未读全，尚不能读出Cg/Cgk评定区，需人工复核。")
        if any(re.search(r"cgk?(?![a-z])", text) for _, _, _, text in written):
            return table_unread(read, "cgk-block-unread", "Cg/Cgk评定区", f"《{name}》写有Cg/Cgk，但检查程序未能按“Cg/Cgk 标签＋实测值”读出评定区，需人工复核。")
        site = read.facts.cite(*title) if title else _site(read)
        return table_proof(read, [observed_defect("cgk-block", "文件内有Cg与Cgk评定区", f"《{name}》属Cg/Cgk测量能力报告，但文件中没有Cg与Cgk评定区。", CG_PAIR, (site,))])
    other = [fact for fact in requirement if isinstance(fact, Read) and fact.raw != minimum]
    unread = [fact for fact in requirement if isinstance(fact, Unread)]
    outcomes: list[PointOutcome] = []
    targets: list[TargetCheckpoint] = []
    notes: list[str] = []
    if other:
        reported = "、".join(str(fact.raw) for fact in other)
        question = f"文件自带要求行的阈值为{reported}，与{minimum}不同，登记冲突交客户裁决。该阈值是否取代{minimum}作为本条判定标准？"
        sources = tuple(dict.fromkeys(source for fact in other for source in (fact.label_source, fact.source) if source))
        outcomes.append(Undetermined(gap=RuleGap(mode="review", point_id="requirement-threshold", rule_quote=selection.conflict_quote, question=question, sources=sources)))
    if unread:
        outcomes.append(_gap("requirement-unread", "Cg/Cgk 要求", unread[0].reason, (fact.source for fact in unread)))
    for where, indices, ratings in groups:
        present = {index.field for index in indices if index.value is not None}
        absent = [label for label in selection.fields if label not in present]
        if absent:
            sources = tuple(dict.fromkeys(site for index in indices for site in (*index.labels, *index.missing)))
            if read.doc.path.suffix.lower() == ".pdf":
                outcomes.append(_gap(f"{where}/values", "Cg与Cgk实测值", f"未能确认同一评定区的{'、'.join(absent)}实测值", sources))
            else:
                # The required pair is incomplete under either threshold.
                outcomes.append(
                    observed_defect(
                        f"{where}/values",
                        "Cg与Cgk两个指数都写出实测值",
                        f"{where}缺少{'、'.join(absent)}的实测值（空白、只有标签或公式未算出）",
                        CG_VALUES,
                        sources,
                    )
                )
        if other or unread:
            continue
        pair = [
            check_scalar(index.value, selection.fields[index.field], point_id=f"{where}/{index.field}", field=index.field, rule_quote=selection.limit_quote)
            for index in indices
            if index.value is not None
        ]
        for check in pair:
            outcomes.extend(check.outcomes)
            targets.extend(check.target_checks)
        if ratings and not absent and all(check.status in {"PASS", "NG"} for check in pair):
            acceptable = all(check.status == "PASS" for check in pair)
            outcomes.append(Met(point_id=f"{where}/rating", witnesses=tuple(rating.source for rating in ratings), summary="已核对同组原判与实测达标情况"))
            for rating in ratings:
                if rating.raw != acceptable:
                    notes.append(f"登记冲突：{where}判定栏标“{rating.source.excerpt}”，与实测值{'不' if rating.raw else ''}达标矛盾，以实测值为准")
    return ClauseProof.from_points(outcomes, read.searched_sources(), notes=notes, target_checks=tuple(targets))


def _kappa_values(report: Report) -> str:
    """A Kappa report's values by the row they are written in, each row named by the pairs its columns head
    (「A*B」 is two appraisers, 「A*Ref」 an appraiser against the reference): 「评价者两两之间的 Kappa（C74、E74、G74）都是 1」."""
    cells = [(value, cell) for value, cell in report.observations.get("Kappa", ()) if isinstance(cell, tuple) and len(cell) == 3]
    if len(cells) != len(report.kappas):
        return "、".join(map(str, report.kappas))
    rows: dict[tuple[int, int], list[tuple[Decimal, tuple]]] = {}
    for value, cell in cells:
        rows.setdefault((id(cell[0]), cell[1]), []).append((value, cell))
    said = []
    for found in rows.values():
        heads = [_c(cell[0].cell(cell[1] - 1, cell[2]).value) if cell[1] > 1 else "" for _value, cell in found]
        if all(_KAPPA_REFERENCE.fullmatch(head) for head in heads):
            what = "各评价者与基准的 Kappa"
        elif all(re.fullmatch(r"[a-z]\*[a-z]", head) for head in heads):
            what = "评价者两两之间的 Kappa"
        else:
            what = f"第{found[0][1][1]}行的 Kappa"
        at = "、".join(ref(cell[1], cell[2]) for _value, cell in found)
        values = {value for value, _cell in found}
        if len(found) == 1:
            said.append(f"{what}（{at}）为 {found[0][0]}")
        else:
            said.append(f"{what}（{at}）都是 {found[0][0]}" if len(values) == 1 else f"{what}（{at}）分别是 {'、'.join(str(value) for value, _cell in found)}")
    return "；".join(said)


def _conclusions(report: Report) -> str:
    """The conclusion fields read of a report, each wording with its cells (only those read): 「读到结论栏 C75、C81 写“Good”，
    C108 写“PASS”」."""
    found: dict[str, list[str]] = {}
    for value, cell in report.observations.get("conclusion", ()):
        if isinstance(cell, tuple) and len(cell) == 3 and str(value).strip():
            found.setdefault(str(value).strip(), []).append(ref(cell[1], cell[2]))
    return "读到结论栏 " + "，".join(f"{'、'.join(cells)} 写“{value}”" for value, cells in found.items()) if found else ""


def _feature_list_facts(read: MsaFacts, ctx: Any, lists: list[Any], plan_rows: list[PlanRow]) -> str:
    """What the SQE needs to settle which list rows count, as read: the part numbers the suite's plan writes and where,
    and the part numbers each list's rows write and where. Nothing when they cannot be read."""
    unwritten = _PLACEHOLDERS | _DECLARED_NA
    parts: dict[str, list[PlanRow]] = {}
    for row in plan_rows:
        for number in row.part_numbers:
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
        except ReadAbort:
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


def _excluded_studies(read: MsaFacts, gauge: str, part: str, kinds: tuple[str, ...]) -> tuple[EvidenceSource, ...]:
    """Each suite member must be accounted for. A different gauge, part or study method excludes a report. A conclusion alone cannot."""
    reports = read.all_reports(read.scope)
    if {version_of(report.item) for report in reports} != {version_of(item) for item in read.suite()}:
        return ()
    exclusions: list[EvidenceSource] = []
    unnamed: list[Report] = []
    for report in reports:
        values: Iterable[str]
        if report.names and not report.named(gauge):
            role, values = "gauge", report.names
        elif report.subject_codes and part not in report.subject_codes:
            role, values = "part", report.subject_codes
        elif report.kind == "Kappa" and report.kind not in kinds and not report.mentions_grr:
            # The metric label identifies the method. A numeric score by itself cannot.
            role, values = "method", (report.kind,)
        elif report.kind == "Kappa" and report.subject_codes == {part} and gauge_family(gauge) in _ATTRIBUTE and not (report.names or report.numbers or report.studied or report.limits):
            unnamed.append(report)
            continue
        else:
            return ()
        if any(UNREADABLE in value or _c(value) in _PLACEHOLDERS | _DECLARED_NA for value in values):
            return ()
        observed = read.observation_sources(report, role, values)
        if {value for value, _, _ in observed} != set(values):
            return ()
        exclusions.extend(source for _, source, _ in observed)
    # MSA:6 uses the MSA:2 matching key. A same-part evaluator study cannot cover
    # a physical gauge if the complete original states neither gauge nor feature.
    for report in unnamed:
        method = read.cited_observations(report, "method", ("Kappa",))
        identity = read.cited_observations(report, "part", (part,))
        if not method or not identity or not (observation := read.study_layout(report)):
            return ()
        layout, frame, heading = observation
        if layout.coverage != "complete" or layout.part_number != part or layout.gauge_names or layout.measured_features:
            return ()
        exclusions.extend((*identity, *method, heading, frame))
    return tuple(dict.fromkeys(exclusions))


def _coverage_gap(reason: str, sites: Iterable[EvidenceSource] = ()) -> Undetermined:
    return _gap("coverage-open", "特殊特性量具的报告覆盖", reason, sites)


def feature_studies(read: MsaFacts, selection: FeatureStudies) -> ClauseProof:
    ctx = read.scope
    plans = read.batch_files(selection.plan)
    msa_plan, main, plan_scope = read.suite_plan(ctx)
    # The suite owns the part identity. Neither source of characteristics
    # can substitute a different part even if a report matches that source.
    unwritten = _PLACEHOLDERS | _DECLARED_NA
    if plan_scope.tables:
        own_parts = {number.strip() for row in msa_plan for number in row.part_numbers if _c(number) and _c(number) not in unwritten}
        basis = "测量系统分析计划表写的零件号"
    else:
        own_parts = {code.strip() for report in read.all_reports(ctx) for code in report.subject_codes if _c(code) not in unwritten}
        basis = "测量系统分析报告写的零件号"
    shown = "、".join(sorted(own_parts))
    plan_gap = ""
    # (where, characteristic, requirement, gauge, part number the characteristic belongs to)
    items: list[tuple[str, str, str, str, str]]
    # Where the gauge of an item was taken from, when the characteristic source has no measuring equipment column.
    origins: dict[tuple[str, str], str] = {}
    # Characteristics whose gauge the control plan does not settle.
    plan_open: list[Undetermined] = []
    if plans:
        if len(plans) > 1:
            return table_unread(read, "pgqp1-ambiguous", "采购件质量计划", "同批次有多份采购件质量计划，尚不能确定按哪一份核对，需人工复核。")
        rows, parts, sheets = read.pgqp1_rows(ctx, plans[0], exact_part=True)
        plan_gap = read.facts.coverage_gap(plans[0])
        if not sheets:
            if plan_gap:
                return table_unread(read, "pgqp1-table", "PGQP1表", f"尚不能确认是否包含PGQP1表：{plan_gap}")
            site = EvidenceSource(file_version_id=version_of(plans[0]), kind="structure", locator=FileSpan(), excerpt="")
            return table_proof(
                read,
                [observed_defect("pgqp1-table", "同批次《采购件质量计划》包含PGQP1表", "同批次《采购件质量计划》中没有PGQP1表，无法取得特殊特性。", SC_SOURCE, (site,))],
            )
        if len(parts) != 1:
            return table_unread(read, "pgqp1-part", "PGQP1的零件号", f"采购件质量计划PGQP1的零件号未能唯一读取（读到：{'、'.join(sorted(parts)) or '无'}），尚不能按零件号匹配报告，需人工复核。")
        part = next(iter(parts))
        if part not in own_parts:
            part_sites = tuple(site for row in msa_plan for _, site in row.part_sites)
            return table_unread(read, "pgqp1-suite", "本套件的特殊特性", f"本套件{basis}为{shown or '未读明'}，无法确认 PGQP1 的零件号{part}对应本套件。", part_sites)
        items = [(f"PGQP1第{row}行", name, special, gauge, part) for row, name, special, gauge in rows if _c(special)]
        if not items:
            return table_unread(read, "pgqp1-features", "PGQP1的特殊特性列", "PGQP1特殊特性列没有内容，不能按空范围通过，需人工复核。")
        covered = {part}
        source = "PGQP1"
    else:
        lists = [item for kind in selection.alternatives for item in read.batch_files(kind)]
        if not lists:
            return table_unread(read, "feature-source", "需核对的特殊特性", "同批次既没有PGQP1，也没有特殊特性清单，无法确定该查哪些特性，本条对本套件记待审核，需人工复核。")
        if len(lists) > 1:
            titles = "".join(f"《{original_name(item)}》" for item in lists[:4]) + (f"等{len(lists)}份" if len(lists) > 4 else "")
            # One question for the whole suite (the clause asks of 本套件): marked as about the batch, so it is asked once.
            # 本零件号 is what the suite's plan writes (the clause's own reading): said, with where each list writes
            # which numbers, so the SQE settles which rows count by the clause, not by a reading it does not give.
            ask = f"同批没有 PGQP1，有{len(lists)}份特殊特性清单{titles}。" + _feature_list_facts(read, ctx, lists, msa_plan)
            # Which list, and then this clause's conclusion on its rows: the checker does not run again on the answer,
            # so the question is not left at a file name.
            # Which part number the files write is the supplier's to make one (another clause's finding), not asked here:
            # the SQE says which list and which part's rows, and whether their gauges have qualifying reports.
            ask += "按哪一份清单、取哪个零件号的行核对？按它核对时，这些行的特殊特性所用量具是否都有写明所测特性且结论合格的分析报告？"
            # At the plan's part-number cells the question is about; the heading only without them.
            part_cells = [place.cell for row in msa_plan if read.mine(row.item) and (place := row.fields.get("零件号")) is not None and place.cell is not None]
            headings = next((table.heading.searched_sources for table in plan_scope.tables if read.mine(table.item) and table.heading.is_complete), ())
            asked = read.question("feature-list", ask, *(part_cells or headings), span=True, merge_scope="batch")
            sites = (EvidenceSource(file_version_id=asked.file_version_id, kind="structure", locator=asked.locator),) if asked else ()
            return table_unread(read, "feature-list", "特殊特性清单", f"同批次未提交PGQP1，回退的特殊特性清单有{len(lists)}份，尚不能确定按哪一份核对，需人工复核。", sites, (asked,))
        name = original_name(lists[0])
        header_parts: set[str] = set()
        pdf = str(lists[0].file_url).lower().endswith(".pdf")
        control_plans = read.batch_files(selection.control)
        unavailable = ""
        if not control_plans:
            unavailable = "同批次没有《控制计划》可取量具"
        elif len(control_plans) > 1:
            unavailable = f"同批次有{len(control_plans)}份控制计划，尚不能确定从哪一份取量具"
        if pdf:
            if unavailable:
                return table_unread(read, "feature-gauges", "特性所用的量具", f"特殊特性清单《{name}》没有测量设备栏，{unavailable}，需人工复核。")
            if pages := scanned_pages(str(lists[0].file_url)):
                return table_unread(
                    read,
                    "feature-list-pages",
                    "特殊特性清单",
                    f"同批次未提交PGQP1，回退特殊特性清单《{name}》第{'、'.join(map(str, pages))}页没有文字层（扫描件），检查程序未能读取特殊特性，需人工复核。",
                )
            found, unpictured, header_parts = read.drawn_list(lists[0])
            if unpictured:
                plan_open.append(_coverage_gap(f"特殊特性清单《{name}》另有{len(unpictured)}个特殊特性符号旁边不是图片特性，检查程序尚未读取这些特性", unpictured))
        else:
            listed = read.list_rows(ctx, lists[0])
            if listed is None:
                return table_unread(
                    read, "feature-list-columns", "特殊特性清单", f"同批次未提交PGQP1，回退特殊特性清单《{name}》；未能在清单中定位特性名称栏，检查程序不能按“特性→量具”对齐，需人工复核。"
                )
            found = listed
        if not found:
            return table_unread(read, "feature-list-rows", "特殊特性清单", f"同批次未提交PGQP1，回退特殊特性清单《{name}》没有读到特性行，不能按空范围通过，需人工复核。")
        source = f"特殊特性清单《{name}》"

        def not_listed(listed: set[str]) -> ClauseProof:
            # A list whose part numbers miss 本零件号 counts as no list in the batch (product owner, 2026-12-06).
            return table_unread(
                read,
                "feature-list-part",
                "特殊特性清单的零件号",
                f"{source}写的零件号{'、'.join(sorted(listed))}里没有本零件号{shown}（本套件{basis}），按同批没有特殊特性清单处理：无法确定该查哪些特性，本条对本套件记待审核，需人工复核。",
            )

        # A PDF list states its one part in the header ("产品件号 Part No.").
        if header_parts and own_parts and not header_parts & own_parts:
            return not_listed(header_parts)
        if not own_parts and len(header_parts) == 1:
            own_parts = set(header_parts)

        row_parts = ["" if _c(row.part) in unwritten else row.part.strip() for row in found]
        written = {part for part in row_parts if part}
        if msa_plan and (plan_scope.unread or any(row.part_open for row in msa_plan)) and not header_parts and (not written or written - own_parts):
            plan_open.append(_coverage_gap("计划表还有未核实的零件号，尚不能确定已覆盖所有适用的特性行。", (s for row in msa_plan if row.part_open for _, s in row.part_sites)))
        if len(written) > 1:
            # A list mixing several parts contributes only the rows writing 本零件号, compared literally.
            if not msa_plan and plan_scope.incomplete:
                return table_unread(read, "select-listed-part", "适用的特性行", f"{source}列有多个零件号；同批测量系统分析文件有读不清的扫描页，尚不能确认计划表写的本零件号，不能选择适用特性行。")
            if not own_parts and msa_plan:
                # The plan's identity is a prerequisite, not a second supplier defect. Link only to a
                # proven MSA:1 finding in a uniquely identified plan, never merely to an absent part number.
                originals = {version_of(table.item) for table in plan_scope.tables}
                identity = read.absent_plan_identity(msa_plan, list(plan_scope.tables)) if len(originals) == 1 and not plan_scope.incomplete else ()
                reason = f"{source}列有多个零件号（{'、'.join(sorted(written))}）；未能从本套件计划表确认本零件号，不能选择适用的清单行，本条对本套件记待审核。"
                if identity:
                    blocked = BlockedGap(point_id="select-listed-part", dependency_clause_id="MSA:1", dependency_point_id="plan-identity", sources=identity)
                    return table_proof(read, [Undetermined(gap=blocked)], (reason,))
                part_sites = read.place_sources(row.fields["零件号"] for row in msa_plan if "零件号" in row.fields)
                return table_unread(read, "select-listed-part", "适用的特性行", reason, part_sites)
            if not own_parts:
                return table_unread(
                    read, "select-listed-part", "适用的特性行", f"{source}列有多个零件号；同批没有测量系统分析计划表，测量系统分析报告也没写零件号，定不下本零件号，不能选择适用特性行，需人工复核。"
                )
            selected_rows = [(row, part) for row, part in zip(found, row_parts) if part in own_parts]
            if not selected_rows:
                return not_listed(written)
            source += f"中写着本零件号{'、'.join(sorted(written & own_parts))}的行"
        elif written and own_parts and not written & own_parts:
            return not_listed(written)
        else:
            # A list writing at most one part applies to it; a list writing none applies to each 本零件号.
            list_parts = sorted(written) or sorted(own_parts) or [""]
            selected_rows = [(row, part) for part in list_parts for row in found]
        # Only sections without an equipment column depend on the control plan.
        covered = {part for _, part in selected_rows}
        items = [(row.where, row.name, row.value, row.gauge, part) for row, part in selected_rows if row.gauge is not None]
        by_plan = [(row.where, row.name, row.value, "", part) for row, part in selected_rows if row.gauge is None]
        if by_plan and not unavailable:
            plan = control_plans[0]
            try:
                methods, plan_part = read.plan_methods(ctx, plan)
            except ReadAbort as stop:
                if stop.status != "UNABLE":
                    raise
                unavailable = f"同批《{original_name(plan)}》未能读取：{stop.message.rstrip('。')}"
            else:
                items.extend(gauges_from_plan(read, by_plan, methods, plan_part, origins, plan_open))
                source += f"（无测量设备栏的特性所用量具取自同批《{original_name(plan)}》）"
        if by_plan and unavailable:
            gauge_sites = tuple(site for where, feature, value, gauge, _ in by_plan for site in read.feature_witness(where, feature, value, gauge))
            reason = f"{source}有特性未设测量设备栏，{unavailable}，需人工复核。"
            if not items and not plan_open:
                return table_unread(read, "feature-gauges", "特性所用的量具", reason, gauge_sites)
            plan_open.append(_coverage_gap(reason, gauge_sites))

    everything = read.all_reports(ctx)
    scanned = any(read.unread_pages(i) for i in read.suite())
    # (proven defect, the file it belongs to, the defects of the original that show it)
    defects: list[tuple[str, Any, list[Violated | Undetermined]]] = []
    gaps: list[Undetermined] = []
    pending_elsewhere: set[str] = set()

    def defer(point: Undetermined, landing: Any = None) -> None:
        if landing is None or read.mine(landing):
            gaps.append(point)
        else:
            pending_elsewhere.add(original_name(landing))

    if plan_gap:
        defer(_coverage_gap(f"PGQP1的特殊特性范围尚未核实：{plan_gap.rstrip('。')}"))
    if uncovered := own_parts - covered:
        if plan_scope.tables:
            missing_parts = [s for row in msa_plan for number, s in row.part_sites if number in uncovered]
        else:
            missing_parts = [s for r in everything for s in read.cited_observations(r, "part", r.subject_codes & uncovered)]
        defer(_coverage_gap(f"{source}尚未对应到本套件的零件号{'、'.join(sorted(uncovered))}。", missing_parts))
    for point in plan_open:
        defer(point, main)
    study_results: dict[tuple[int, bool], ClauseProof] = {}

    def assessed(report: Report, counting: bool, facts: CellReadings) -> ClauseProof:
        key = id(report), counting
        if key not in study_results:
            study_results[key] = proof_all(*conditions(report, facts, read, selection=selection, quoted=SC_COVERAGE if counting else SC_REPORT, conclusion_only=counting))
        return study_results[key]

    selected: list[tuple[Report, bool, str, tuple[EvidenceSource, ...]]] = []
    gauges: dict[str, list[str]] = {}
    keys = [(part, gauge_family(gauge) or _c(gauge)) for _where, _name, _requirement, gauge, part in items]
    names = Counter((key, _c(item[1])) for key, item in zip(keys, items))
    specs = Counter((key, _spec_identity(item[2])) for key, item in zip(keys, items))
    for (where, name, requirement, gauge, _part), (part, family) in zip(items, keys):
        desc = f"{where}“{f'{name}（{requirement}）' if name and requirement else name or requirement}”{origins.get((where, gauge), '')}"
        refs = read.feature_witness(where, name, requirement, gauge)
        if any(UNREADABLE in value for value in (name, requirement, gauge)) or _c(gauge) == "■":
            defer(_coverage_gap(f"{where}的特殊特性或测量设备未能读清", refs))
            continue
        if not _c(gauge) or _c(gauge) in _PLACEHOLDERS:
            shown_here: list[Violated | Undetermined] = []
            if read.mine(main):
                shown_here.append(
                    observed_defect(
                        f"{part}/{where}/gauge",
                        f"写明特殊特性“{name or requirement}”所用的测量设备／量具",
                        f"测量设备／量具填的是占位词“{gauge}”" if _c(gauge) else "没有写测量设备／量具",
                        SC_COVERAGE,
                        refs,
                    )
                )
            defects.append((f"{desc}没有对应的测量设备/量具", main, shown_here))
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
            defer(_coverage_gap(f"{desc}测量设备“{gauge}”跨计数型与计量型", refs), landing)
            continue
        if kind == "unknown" and not any(term in _c(gauge) for term in ("全自动", "自动在线", "内置传感器")):
            defer(_coverage_gap(f"{desc}“{gauge}”的系统级评价记录尚不能识别，不能以未读到GR&R报告代替", refs), landing)
            continue
        kinds = ("Kappa", "Attr", "GRR") if kind == "counting" else ("GRR",)
        key = (part, family)
        unique_name, unique_requirement = names[key, _c(name)] == 1, specs[key, _spec_identity(requirement)] == 1

        def covers(r: Report) -> bool | None:
            return characteristic_match(name, requirement, r, unique_name=unique_name, unique_requirement=unique_requirement, linear_default=True)

        matches = [(r, covers(r)) for r in same if r.kind in kinds]
        confirmed = [r for r, match in matches if match is True]
        if not confirmed:
            if not part or scanned:
                defer(_coverage_gap(f"{desc}有未能定位件号的同量具报告或套件扫描页，不能断言缺件", refs))
                continue
            unknown_part = [r for r in unbound if r.kind in kinds and covers(r) is not False and not _other_nominal(requirement, r)]
            unknown_feature = [r for r, match in matches if match is None and not _other_nominal(requirement, r)]
            if unknown_part or unknown_feature:
                reason = "有未能定位件号的同量具报告，不能断言缺件" if unknown_part else f"未能与“{gauge}”报告所写特性唯一对齐"
                candidates = [
                    s
                    for r in (*unknown_part, *unknown_feature)
                    for role, values in (("part", r.subject_codes), ("gauge", r.names), ("feature", r.studied))
                    for s in read.cited_observations(r, role, values)
                ]
                defer(_coverage_gap(desc + reason, (*refs, *candidates)), landing)
                continue
            others = [r for r in unbound if r.kind in kinds]
            observed = "、".join(dict.fromkeys(v for report in (*(r for r, _ in matches), *others) for v in report.studied))
            detail = f"（报告实写：{observed}）" if observed else ""
            shown_here = []
            if read.mine(landing):
                for index, (candidate, match_state) in enumerate(matches):
                    read.cite_report(candidate)
                    observed_features = read.cited_observations(candidate, "feature", candidate.studied) or tuple(
                        src.where for src in (*candidate.parameter_sources, *candidate.limit_sources) if _c(str(src.text)) in _PLACEHOLDERS and isinstance(src.where, EvidenceSource)
                    )
                    compared_part = read.cited_observations(candidate, "part", (part,))
                    compared_gauge = read.cited_observations(candidate, "gauge", candidate.names)
                    if match_state is False and refs and observed_features and compared_part and compared_gauge:
                        shown_here.append(
                            observed_defect(
                                f"{part}/{where}/{family}/study/{index}",
                                f"有零件号为{part}、量具为“{gauge}”、写明所测特性“{name or requirement}”的{'GR&R报告' if kinds == ('GRR',) else '分析报告'}",
                                f"特性为“{name or requirement}”，零件号为{part}的同量具{_studied('所判特性', candidate.studied)}",
                                SC_COVERAGE,
                                (*refs, *compared_part, *compared_gauge, *observed_features),
                            )
                        )
                if not shown_here and refs and (excluded := _excluded_studies(read, gauge, part, kinds)):
                    shown_here.append(
                        observed_defect(
                            f"{part}/{where}/{family}/study",
                            f"特殊特性“{name or requirement}”有对应的量具分析报告",
                            f"套件中没有报告同时满足量具“{gauge}”、零件号{part}和分析类型{'或'.join(kinds)}的要求",
                            SC_COVERAGE,
                            (*refs, *excluded),
                        )
                    )
                if not shown_here:
                    gaps.append(_gap(f"{part}/{where}/{family}/study", "特殊特性量具的报告覆盖", f"{desc}尚不能从同批报告中排除对应的量具研究，需核对报告范围。", refs))
                    continue
            ask = f"请补用{gauge}测该特性的{'GR&R' if kinds == ('GRR',) else '或'.join(kinds)}报告（写明零件号{part}和所测特性）" if (where, gauge) in origins else "请补该特性的报告"
            defects.append((f"{desc}没有零件号{part}、量具“{gauge}”及该特性均匹配的{'或'.join(kinds)}报告{detail}，{ask}", landing, shown_here))
            continue
        if not refs:
            defer(_coverage_gap(f"{where}未能定位对应的特性及量具依据"))
        for r in confirmed:
            read.cite_report(r)
            selected.append((r, kind == "counting", desc, refs))

    def interrupted(studies: Iterable[ClauseProof]) -> list[Undetermined]:
        # A failed read and an independently unclear finding have different owners.
        open_points = [point for study in studies for point in study.outcomes if isinstance(point, Undetermined)]
        return open_points if any(isinstance(point.gap, UnreadGap) and point.gap.failure for point in open_points) else []

    # Defer reading until the whole suite is paired. Only matched reports are applicable.
    facts = read_statements(request for report, counting, _, _ in selected for request in _statements(report, selection, conclusion_only=counting))
    for r, counting, desc, refs in selected:
        result = assessed(r, counting, facts)
        if result.status == "NG":
            shown_by: list[Violated | Undetermined] = [outcome for outcome in result.outcomes if isinstance(outcome, (Violated, Undetermined))] if read.mine(r.item) else []
            reasons = "；".join(result.notes)
            defects.append((f"{desc}对应的报告不合格" + (f"：{reasons}" if reasons else ""), r.item, shown_by))
        elif result.status != "PASS":
            if read.mine(r.item) and (points := interrupted((result,))):
                gaps.extend(point for point in points if point not in gaps)
            else:
                defer(_coverage_gap(f"{desc}对应的{r.label}未能确定合格结论", (*refs, *read.report_sources(r))), r.item)
    own = [(text, shown) for text, landing, shown in defects if read.mine(landing)]
    elsewhere = sorted({original_name(landing) for _text, landing, _shown in defects if not read.mine(landing)})
    tail = f"；另有套件级缺陷落在《{'》《'.join(elsewhere)}》，不在本文件重复计入" if elsewhere else ""
    if own:
        proven: list[PointOutcome] = []
        sentences: list[str] = []
        for text, by in own:
            if by:
                proven.extend(outcome for outcome in by if outcome not in proven)
                sentences.append(text)
            else:
                proven.append(_gap("coverage-open", "特殊特性量具的报告覆盖", "尚未取得该项覆盖缺陷的原件证据。"))
        result = table_proof(read, [*proven, *gaps], (*sentences, tail.lstrip("；")))
    elif gaps:
        result = table_proof(read, gaps, (tail.lstrip("；"),))
    elif defects or pending_elsewhere:
        # 缺陷已按落点记在别的文件时，另一份自身合格、与该缺陷无关的报告型子文件，本条判通过。
        mine = read.reports_of(ctx, read.target)
        for report in mine:
            read.cite_report(report)
        where = "》《".join(sorted(set(elsewhere) | set(pending_elsewhere)))
        applicable = [report for report in mine if report.kind != "Cgk"]
        unassessed = [r for r in applicable if (id(r), r.kind in {"Kappa", "Attr"}) not in study_results]
        if unassessed:
            facts.update(read_statements(request for report in unassessed for request in _statements(report, selection, conclusion_only=report.kind in {"Kappa", "Attr"}) if request not in facts))
        own_results = [assessed(r, r.kind in {"Kappa", "Attr"}, facts) for r in applicable]
        if own_results and all(result.status == "PASS" for result in own_results):
            result = table_met(read, f"本文件的报告自身合格，与本套件特殊特性量具的缺陷或待复核项无关；这些问题落在《{where}》，不在本文件重复计入。")
        elif missing := interrupted(own_results):
            result = table_proof(read, missing)
        else:
            result = table_unread(read, "own-reports-unconfirmed", "本文件的报告", f"套件缺陷或待复核项落在《{where}》，不在本文件重复计入；尚不能确认本文件的报告自身合格，需人工复核。")
    else:
        result = table_met(read, f"{source}全部{len({item[0] for item in items})}项特殊特性对应的{len(gauges)}种量具均有零件匹配、写明所判特性且结论合格的分析报告。")
    return _with_study_checks(result, study_results.values())


Item = tuple[str, str, str, str, str]


def _unnumbered_cgk(read: MsaFacts, report: Report, plan: list[PlanRow]) -> bool:
    """MSA:2: a Cg/Cgk report whose equipment area leaves 编号 unwritten and which writes none of its gauge's plan
    numbers anywhere else."""
    if report.kind != "Cgk" or not report.unnumbered:
        return False
    numbers = {row.instrument_number for row in plan if report.named(row.gauge)}
    return not read.cited_observations(report, "identifier", numbers)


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


def gauges_from_plan(read: MsaFacts, items: list[Item], methods: list[PlanMethod], plan_part: str | None, origins: dict, opens: list[Undetermined]) -> list[Item]:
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
        places = [place for feature in same for row in read.feature_places.get(feature[:4], ()) for place in row]
        if not label:
            opens.append(_coverage_gap(f"{where}的特性未能辨认，不能在控制计划中找到它的量具", read.place_sources(places)))
            continue
        if plan_part and part and plan_part != part:
            opens.append(_coverage_gap(f"{where}“{label}”属零件号{part}，控制计划写的是{plan_part}，不能从中取它的量具", read.place_sources(places)))
            continue
        spec, key = spec_tokens(requirement), _independent_name(name, requirement)
        rows = [m for m in methods if spec and m.spec_key == spec]
        if not rows and key:
            rows = [m for m in methods if m.name_key == key and (spec is None or m.spec_key is None or m.spec_key == spec)]
        if not rows:
            opens.append(_coverage_gap(f"{where}“{label}”在同批《{methods[0].file if methods else '控制计划'}》中找不到该特性行，不能确定所用量具", read.place_sources(places)))
            continue
        used: dict[str, list[PlanMethod]] = {}
        for m in rows:
            for written in re.split(r"[；;、+，,\n]", m.technique):
                if _c(written) and _c(written) not in _PLACEHOLDERS | _DECLARED_NA:
                    used.setdefault(gauge_family(written) or written.strip(), []).append(m)
        if not used:
            places.extend(Place.of(m.place, *cell) for m in rows for cell in m.cells)
            opens.append(_coverage_gap(f"{where}“{label}”在同批《{rows[0].file}》{_rows_text(rows)}没有写评价/测量技术，不能确定所用量具", read.place_sources(places)))
            continue
        for gauge, by in used.items():
            read.feature_places[where, name, requirement, gauge] = [(*places, *(Place.of(m.place, *cell) for m in by for cell in m.cells))]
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
