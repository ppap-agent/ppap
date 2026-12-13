import re

from audit.proofs import EachRow, FormFields, InSetExpect, Signature, TextPattern

TOOLING_CONFIRM = InSetExpect(allowed=("有", "无"))


def mold_dimensions(customer: str) -> EachRow:
    size = TextPattern(re.compile(r"\d+(?:\.\d+)?(?:×\d+(?:\.\d+)?){2}"), "模具设计尺寸须按数字×数字×数字填写，不带单位")
    return EachRow(customer, "工艺类型", ("模具设计尺寸",), size)


def signatures(customer: str, *, picture_alone: bool) -> FormFields:
    signature = Signature(picture_alone, ("管理部门", "负责人", "合作伙伴"))
    return FormFields(customer, {"编制": signature, "审核": signature})
