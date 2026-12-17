"""Compile reviewed report requirements from the installed rule edition, never from the report."""

from __future__ import annotations

import re
from decimal import Decimal

from audit.presets import preset_clause_text
from audit.proofs import BoundsCriterion, PerformanceLimit, ProcessLimits, ResultsOrPlan

_STATISTICS = ("Cpk", "Ppk")
PPK_MISSING = "任一报告只给出 Cpk、没有给出 Ppk 值的，本条不通过"

SUMMARY_REQUIRED = "文件必须包含能力值汇总清单"
SUMMARY_ROW = "若有任一结果值低于目标值，则该行“反应计划”或“备注”必须有内容"
SUMMARY_CPK_BLANK = "该行反应计划和备注都空白的，本条不通过"
SUMMARY_PPK_BLANK = "清单中某一行 CPK 达标、PPK 结果留空，且该行反应计划和备注也空白的，本条不通过"

SPECIAL_IN_DIRECTORY = "PGQP1 中全部标记为特殊特性的特性，必须出现在过程能力分析报告目录中"

PROCESS_IN_DIRECTORY = "PGQP1 中的全部过程特性，必须出现在过程能力分析报告目录中"

# Only the reviewed slots are variable. A different population, exception or
# additional duty needs its own reviewed declaration before it can execute.
_PROCESS = re.compile(
    r"(?:所有|每份)工艺能力认证报告须同时满足：\s*"
    r"1\. “读数次数”或“实测结果”区域的样本数量(?P<relation>不少于|至少|大于) (?P<count>[1-9][0-9]*)（按有读数的单元格计）；\s*"
    r"2\. 报告中的 Process Capability（Cpk）值(?:(?P<strict>必须大于)|不低于) (?P<limit>[0-9]+(?:\.[0-9]+)?)（即 Cpk (?(strict)>|≥) (?P=limit)）。\s*"
    r"任何一份报告不满足上述任一条件即不通过。\s*"
    r"(?(strict)Cpk 实测值恰为 (?P=limit) 判不达标。规则 2 的 Ppk 条件不变；规则 3 未载明目标值时与本条同口径。"
    r"|阈值统一取“不低于（≥）”，不取更严的“必须大于”：实测值恰为 (?P=limit) 判达标，不得卡在边界值上判不通过。规则 2、规则 3 与本条同口径，三处不得各设一套。)"
)
_PERFORMANCE = re.compile(
    r"(?:所有|每份)工艺能力认证报告中的 Performance index（Ppk）值必须不低于 (?P<limit>[0-9]+(?:\.[0-9]+)?)（即 Ppk ≥ (?P=limit)）；任一报告不满足即不通过。"
    + re.escape(PPK_MISSING)
    + r"。\s*样本量按规则 1 的 (?P<count>[1-9][0-9]*) 件口径判定，本条不另设一套计数；单值移动极差法的样本数以规定样本数为准，此处的规定样本数即上述 (?P=count) 件；"
    r"报告载明的规定样本数与实际读数不符的，增加提醒，提醒用户规定样本数与实际读数不符。除这条提醒外，本条不因规定样本数与实际读数不符判不通过，样本不足在规则 1 判。"
)


def _index(value: str, *, inclusive: bool = True) -> BoundsCriterion:
    return BoundsCriterion(unit="无量纲", lower=Decimal(value), lower_inclusive=inclusive, require_number=True)


def process_limits(text: str) -> ProcessLimits | None:
    if not (match := _PROCESS.fullmatch(text.strip())):
        return None
    count = BoundsCriterion(unit="次", lower=Decimal(match["count"]), lower_inclusive=match["relation"] != "大于", require_number=True, integer_only=True)
    return ProcessLimits({"读数次数": count, "Cpk": _index(match["limit"], inclusive=match["strict"] is None)}, match["relation"])


def performance_limit(text: str) -> PerformanceLimit | None:
    if not (match := _PERFORMANCE.fullmatch(text.strip())):
        return None
    return PerformanceLimit({"Ppk": _index(match["limit"])}, int(match["count"]))


def matches_limits(rule: str, plan: ProcessLimits | PerformanceLimit | ResultsOrPlan) -> bool:
    if isinstance(plan, ResultsOrPlan):
        # Resolve the shared thresholds once. An extra exception requires a new obligation.
        boundary = (
            "，与规则 1、规则 2 同口径——恰等于阈值判达标，不判“低于目标值”。"
            if plan.cpk.lower_inclusive
            else f"。此时 Cpk 等于 {plan.cpk.lower} 也按本条的“低于目标值”处理，Ppk 等于 {plan.ppk.lower} 仍算达标。"
        )
        return rule.strip() == (
            f"{SUMMARY_REQUIRED}（“能力值汇总”“能力汇总清单”“CPK/PPK 汇总”“过程能力汇总”等名称均算），且满足："
            f"清单中每一行若 CPK、PPK 的结果值均不低于对应目标值，则满足该行要求；{SUMMARY_ROW}。"
            "逐行列出各特性的 CPK、PPK 目标值与结果值的表，不论名称，均认作能力值汇总清单；名称为‘目录’的不例外。\n\n"
            f"缺少清单，或存在低于目标值且无对应反应计划/备注的记录，即不通过。{SUMMARY_PPK_BLANK}。清单中某一行 PPK 结果格只填“/”的，按 PPK 结果留空处理。\n\n"
            "“对应目标值”以 PGQP1 或报告自带的目标值为准，同一特性的 PGQP1 目标与报告自带目标不同时，按 PGQP1 目标；"
            f"未载明目标值的，按 {plan.default_limits} 认定{boundary}\n\n"
            "本条的条件关系为“须有清单，且（全行达标，或所有不达标行均有反应计划）”。“存在低于目标值的行”本身不单独构成不通过，只作为转入“反应计划”判定的分流信号；全行达标时，反应计划一项无判定对象，记不适用，不拖累本条。\n\n"
            "判定细则\n\n"
            f"- 清单某一行没有 CPK 结果值（留空、只填“/”，或整张清单没有 CPK 栏、CPK 只在后面各研究页上给出）的，这一行不是达标行，按看清单本身写的结果判，不到研究页去补；{SUMMARY_CPK_BLANK}。"
        )
    return plan == (performance_limit(rule) if isinstance(plan, PerformanceLimit) else process_limits(rule))


def _installed_limits() -> tuple[ProcessLimits, PerformanceLimit, ResultsOrPlan]:
    process = process_limits(preset_clause_text("UAES", "PCE:1"))
    performance = performance_limit(preset_clause_text("UAES", "PCE:2"))
    if not process or not performance or process.fields["读数次数"].lower != performance.reminder_count:
        raise ValueError("unbound_capability_report_requirements")
    summary = ResultsOrPlan(process.fields["Cpk"], performance.fields["Ppk"])
    if not matches_limits(preset_clause_text("UAES", "PCE:3"), summary):
        raise ValueError("unbound_capability_summary_requirements")
    return process, performance, summary


PROCESS, PERFORMANCE, SUMMARY = _installed_limits()
