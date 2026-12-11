"""Li Auto L16 零部件年度试验要求: each clause is a declared check proved over the carrier workbook."""

from audit.checker_lib.li.proof_shard_d import annual_rule_1, annual_rule_2, annual_rule_3, annual_rule_4, annual_rule_5, annual_rule_6
from audit.clauses import clause, clause_rule_text
from audit.contracts import GroupContextInput
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from documents.original import Original

_RULE_1 = "识别是否有“质量等级”字段，如果没有，该项结果判定为NG；如果有，则继续识别该字段的内容是否为“关键件”、“重要件”、“一般件”之一，是则通过，否则不通过"
_RULE_2 = (
    "当“试验项目”的内容为“ELV试验”或“禁限用”或“EMC试验”时，对应行的“测试频率”列内容必须为“每两年”；当“试验项目”为其他试验时，对应行的“测试频率”列内容必须为“每年”或“每半年”；满足则通过，否则不通过"
)
_RULE_3 = "供应商名称内容必填，且填写格式必须是：供应商代码-供应商全称\n例：3DA-宁波均胜汽车安全系统有限公司"
_RULE_4 = "识别是否有“样本数量”列，如果没有则该项判定为NG；如果有则继续识别该列内容是否包含阿拉伯数字，例：3、3pcs、3件/次；如果是，则该项判定为PASS，否则判定为NG"
_RULE_5 = "识别“试验要求栏”是否有“试验项目”、“试验要求”、“试验标准/方法”三列，如果有则继续识别；当这三列下的内容均不为空则通过，否则不通过"
_RULE_6 = "识别是否有“车型”字段，如果没有则不通过，否则继续识别；当“车型”字段对应的内容不为空则通过，否则不通过"


@clause("L16:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput):
    return annual_rule_1(doc, clause_rule_text(doc, batch, default=_RULE_1))


@clause("L16:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput):
    return annual_rule_2(doc, clause_rule_text(doc, batch, default=_RULE_2))


@clause("L16:3", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput):
    return annual_rule_3(doc, clause_rule_text(doc, batch, default=_RULE_3))


@clause("L16:4", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput):
    return annual_rule_4(doc, clause_rule_text(doc, batch, default=_RULE_4))


@clause("L16:5", formats=STANDARD_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput):
    return annual_rule_5(doc, clause_rule_text(doc, batch, default=_RULE_5))


@clause("L16:6", formats=STANDARD_TABLE_FORMATS)
def clause_6(doc: Original, batch: GroupContextInput):
    return annual_rule_6(doc, clause_rule_text(doc, batch, default=_RULE_6))
