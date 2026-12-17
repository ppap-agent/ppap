"""Static roles and criteria for feature list."""

from audit.checker_lib.uaes.special_characteristics import NAMES
from audit.presets import preset_clause_text
from audit.proofs import FeatureMatching


def matches_coverage(rule: str, plan: FeatureMatching) -> bool:
    """Derive both statements of scope from the same directions the kernel executes."""
    text = preset_clause_text("UAES", "SCL:3")
    body, _, exceptions = text.replace("\r\n", "\n").strip().partition("\n\n判定细则\n\n")
    groups = (
        "本类目通用口径",
        "本类清单常为多件号混装母版",
        "跨文件一致性先做同号校验",
        "三方一致性按“公差值＋特性名”配对",
        "PGQP1 未随批提交时",
        "本条与规则 1、规则 2 分属不同对象",
    )
    paragraphs = body.split("\n\n")
    fixed = paragraphs[:2] + paragraphs[4:]
    if len(fixed) != len(groups) or any(not paragraph.startswith(role) for paragraph, role in zip(fixed, groups, strict=True)):
        return False
    if exceptions != (
        "- 图纸标题栏没有“物料编号”“零件号”栏时，“图号”栏的编号即本图的物料编号；“首次用于”“材料”等栏的编号不是本图的物料编号。\n"
        "- 同批图纸和 PGQP1 都未提交、特殊特性清单又为多件号混装、所交资料不能确定本件号的，本条判不通过，不记“不适用”。"
    ):
        return False
    forward = plan.each_reference_in_list
    reverse = plan.each_list_item_in_any_reference
    paragraphs[2] = ("特殊特性清单须完整覆盖图纸与 PGQP1 中的全部特殊特性，且" if forward else "") + "同一特性在三处的名称、规格公差、分类符号一致。"
    coverage = (forward or "") + (reverse or "")
    if plan.exempt_unmatched_process:
        coverage += "清单自己标了特殊特性符号、而图纸和 PGQP1 中都没有的过程特性行，也属不参加覆盖比较的行。"
    if forward and reverse:
        coverage += (
            "单向缺失即不通过，只核“清单有→图纸有”一个方向的属未审。"
            "某项特殊特性图纸和清单都有、同批已交的 PGQP1 中没有这一项的，只在出现该特性的文件之间比是否一致，PGQP1 没有这一项不影响本条。"
            "某项特殊特性 PGQP1 和清单都有、同批已交的图纸上没有的，只在出现该特性的文件之间比是否一致。"
        )
    else:
        coverage += "允许另一侧有额外项。已配对项仍须逐项一致。"
    paragraphs[3] = coverage
    return rule.replace("\r\n", "\n").strip() == "\n\n".join((*paragraphs, "判定细则", exceptions))


SIGNATURES = {
    "prepared": "供应商编制栏有手写签字（或电子手写签名图层），不是打印体姓名",
    "checked": "供应商审核栏有手写签字（或电子手写签名图层），不是打印体姓名",
    "approved": "供应商批准栏有手写签字（或电子手写签名图层），不是打印体姓名",
    "stamp": "签署区至少有一处印章（受控章或公章，含电子签章图层）",
}

ROW_FIELDS = (("编号", ("特性编号",)), ("特性名称", NAMES), ("特性及公差", ("特性值",)), ("特性类型", ("特性类别",)))
