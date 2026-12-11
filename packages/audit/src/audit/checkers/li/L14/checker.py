"""Li Auto L14 生产系统产能评估报告: each clause is a declared check proved over the carrier workbook."""

from audit.checker_lib.li.proof_shard_d import capacity_rule_1, capacity_rule_2, capacity_rule_3, capacity_rule_4, capacity_rule_5, capacity_rule_6
from audit.clauses import clause, clause_rule_text
from audit.contracts import GroupContextInput
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from documents.original import Original

_RULE_1 = (
    "识别零件产能评估表中是否包含“零件名称”、“零件号”、“供应商名称”、“供应商编码”、“产能评估总体结论”字段，如果不包含则不通过，否则继续"
    "识别；当零件产能评估表中的“零件名称”、“零件号”、“供应商名称”、“供应商编码”、“产能评估总体结论”字段对应内容均不为空则通过，否则不通"
    "过"
)
_RULE_2 = (
    "只检查“线体/工序类别”列下内容不为空的行，对应行的所有列均须不为空，否则不通过，其余行不检查。“所有列”指：线体/工序类别、参与测试线体数"
    "量、测试总时间（h）、净利用时间（h）、产出数量、合格品数、良率、单线体/工序总产出JPH、现有线体数、班次/天、小时/班（h）、每班净利用"
    "时间（h）、每月标准工作天数、累积良率、线体/工序预估月度产能、SOP+1量纲、SOP+1达成风险、SOP+2预估产能、SOP+2量纲、SO"
    "P+2达成风险、SOP+3预估产能、SOP+3量纲、SOP+3达成风险，缺少其中任一列则不通过"
)
_RULE_3 = (
    "“产能评估总体结论”对应内容须不为空，否则不通过；当“SOP+1达成风险”、“SOP+2达成风险”、“SOP+3达成风险”列下任一行内容存在"
    "“中风险”或“高风险”时，“产能评估总体结论”对应内容须包含“条件通过”或“未通过”，且“后续措施”对应内容须不为空，否则不通过；没有“中风"
    "险”或“高风险”时不检查总体结论的取值"
)
_RULE_4 = "识别“良率”、“合格品数”、“产出数量”三列，如果三列都存在则继续识别，否则不通过；当每一行的“良率”=“合格品数”÷“产出数量”则通过，否则不通过"
_RULE_5 = (
    "识别“单线体/工序总产出JPH”、“产出数量”、“净利用时间”、“参与测试线体数量”四列，如果四列都存在则继续识别，否则不通过；当每一行的“"
    "单线体/工序总产出JPH”=“产出数量”÷“净利用时间”÷“参与测试线体数量”则通过，否则不通过"
)
_RULE_6 = (
    "识别“线体/工序预估月度产能”、“单线体/工序总产出JPH”、“现有线体数”、“班次/天”、“每班净利用时间”、“每月标准工作天数”、“累积"
    "良率”七列，如果七列都存在则继续识别，否则不通过；当每一行的“线体/工序预估月度产能”=“单线体/工序总产出JPH”*“现有线体数”*“班次"
    "/天”*“每班净利用时间”*“每月标准工作天数”*“累积良率”则通过，否则不通过"
)


@clause("L14:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput):
    return capacity_rule_1(doc, clause_rule_text(doc, batch, default=_RULE_1))


@clause("L14:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput):
    return capacity_rule_2(doc, clause_rule_text(doc, batch, default=_RULE_2))


@clause("L14:3", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput):
    return capacity_rule_3(doc, clause_rule_text(doc, batch, default=_RULE_3))


@clause("L14:4", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput):
    return capacity_rule_4(doc, clause_rule_text(doc, batch, default=_RULE_4))


@clause("L14:5", formats=STANDARD_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput):
    return capacity_rule_5(doc, clause_rule_text(doc, batch, default=_RULE_5))


@clause("L14:6", formats=STANDARD_TABLE_FORMATS)
def clause_6(doc: Original, batch: GroupContextInput):
    return capacity_rule_6(doc, clause_rule_text(doc, batch, default=_RULE_6))
