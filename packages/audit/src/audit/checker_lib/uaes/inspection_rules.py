"""Static roles and criteria for inspection."""

from audit.checker_lib.uaes.resources.inspection import EXEMPT_MARKS, EXEMPT_REPORTS, OK_VALUES, REJECT_VALUES, REPORTS
from audit.presets import preset_clause_text
from audit.proofs import (
    IndexedDrawing,
    Inspection,
    RelationCriterion,
    ReportSignatures,
    SampleColumns,
    ValueComparison,
)

BUBBLE_SPEC_COMPARISON = RelationCriterion(left_role="气泡图", right_role="检验报告", target_side="right", authority_side="left", comparison=ValueComparison.SPECIFICATION)

# Exact passages of the frozen clause text (preset_rules.json); a proof may only quote the rule it was made for.
FOUR_REPORTS_2 = "文件必须同时包含尺寸报告、材料报告、功能报告、可靠性报告四份报告"
FOUR_REPORTS_3 = "文件必须包含尺寸报告、材料报告、功能报告、可靠性报告四份报告"
DIMENSION_REPORT = "文件中必须存在尺寸报告"
OUTSIDE_1 = "定量尺寸的任一实测值超出“名义值与上下公差”构成的区间"
OUTSIDE_2 = "对于定量要求，每个要求项对应的所有实测值须在要求范围内"
SINGLE_LIMIT = "明确只有下限或只有上限时，按该限值及其比较符逐个核对"
RESULT_CONFLICT = "实测超差且同行勾选合格或填写 OK 时，同时指出结论与实测矛盾"
MISSING_VALUE = "应填写实测值的定量尺寸项只有合格结论、没有实测值的，按缺测判不通过"
REQUIREMENT_COLUMN = "每份报告的“要求”列必须有内容"
RESULT_OK = "同行“结果”为“OK”"
SIGNATURE = "该报告下方的“供应商负责人”区域必须有对应签字"
SEAL = "上述签署区还须加盖供应商有效印章"
BUBBLE_IDENTITY = "必须存在与当前物料编号、物料名称均一致的气泡图"
BUBBLE_MISSING_INDEX = "ISIR 中每一个有编号的尺寸项，气泡图上须有同号气泡"
BUBBLE_SPEC = "每个气泡号对应项的名义尺寸、上公差、下公差、几何公差（形位公差）与基准，须与图纸对应气泡处完全一致"
REPORT_MISSING_INDEX = "气泡图上每一个气泡号，ISIR 中须有对应尺寸项"

_MEASUREMENT_DETAILS = (
    ("判定细则",),
    (SINGLE_LIMIT, "区分含等号与不含等号的限值"),
    (RESULT_CONFLICT,),
    ("有明确标识的样件、模穴及测量方须分别追溯", "读数列号不得当作穴号"),
    ("供应商测 25 件、客户复测 5 件", "列数与测量件数分开核对"),
)


def _covers(text: str, *requirements: tuple[str, ...]) -> bool:
    """One declared group per paragraph or detail, including those with no defect to quote."""
    lines = [line for line in text.splitlines() if line.strip()]
    return len(lines) == len(requirements) and all(all(quote in line for quote in group) for line, group in zip(lines, requirements, strict=True))


def matches_inspection(rule: str, plan: Inspection) -> bool:
    """Bind the entire round. Only the positive column multiple is a variable slot."""
    if isinstance(plan, SampleColumns):
        _, _, rest = preset_clause_text("UAES", "IR:1").partition("\n\n")
        count = f"{DIMENSION_REPORT}，且{plan.count_quote}。列数按“有读数（非空）的列”计。整列只填“/”的列，不算有读数的列。"
        return (
            plan.multiple > 0
            and plan.report == "尺寸报告"
            and rule == f"{count}\n\n{rest}"
            and _covers(rest, ("缺少尺寸报告或实测值列数不符合要求即不通过",), (OUTSIDE_1, "顾客工程批准须具体指向该超差项"), *_MEASUREMENT_DETAILS)
        )
    if isinstance(plan, IndexedDrawing):
        return (
            plan.report == "尺寸报告"
            and plan.comparison == BUBBLE_SPEC_COMPARISON
            and rule == preset_clause_text("UAES", "IR:4")
            and _covers(
                rule,
                (BUBBLE_IDENTITY,),
                ("允许的替代形式", "ISIR 内嵌气泡图页"),
                ("双向 100% 对齐", BUBBLE_MISSING_INDEX, REPORT_MISSING_INDEX, "任一方向存在缺号即不通过"),
                (BUBBLE_SPEC, "单边限值不同的，不按等价处理"),
                ("判定细则",),
                ("“图号”栏的编号即本图的物料编号",),
                ("按各处标明的穴号分别核对尺寸要求", "不按读数列号推定穴号"),
            )
        )
    if plan.reports != tuple(REPORTS) or plan.exemptible != EXEMPT_REPORTS or plan.exemptions != EXEMPT_MARKS:
        return False
    if isinstance(plan, ReportSignatures):
        return rule == preset_clause_text("UAES", "IR:3") and _covers(
            rule, (FOUR_REPORTS_3, SIGNATURE, "同样须有对应签字"), ("要求列为空的报告不在本条签字判定的对象内",), ("缺少对应签字即不通过",), (SEAL, "合计有一处有效印章即可")
        )
    return (
        plan.accepted == OK_VALUES
        and plan.rejected == REJECT_VALUES
        and rule == preset_clause_text("UAES", "IR:2")
        and _covers(
            rule,
            (FOUR_REPORTS_2, REQUIREMENT_COLUMN, OUTSIDE_2, RESULT_OK, "对于定性要求，同行“结果”须为“OK”"),
            ("任一项未达到对应标准均不通过",),
            ("、".join(plan.exemptible) + "的对应分部整表标注", "".join(f"“{mark}”" for mark in plan.exemptions), "分部表头或首行"),
            ("不适用于尺寸报告与材料报告",),
            ("已列出的要求行仍须逐行满足实测值与“OK”结论",),
            (MISSING_VALUE,),
            *_MEASUREMENT_DETAILS,
        )
    )
