"""Li Auto L15 项目问题清单: each clause is a declared check proved over the carrier workbook."""

from audit.checker_lib.li.proof_shard_d import issue_rule_1, issue_rule_2, issue_rule_3, issue_rule_4
from audit.clauses import clause, clause_rule_text
from audit.contracts import GroupContextInput
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from documents.original import Original

_RULE_1 = (
    "识别“项目问题清单”表中是否包含“车型”、“供应商名称”、“零件编号”、“零件名称”字段，如果不包含则不通过，否则继续识别“车型”、“供应商"
    "名称”、“零件编号”、“零件名称”字段是否均不为空，如果是则通过，否则不通过"
)
_RULE_2 = (
    "当“过程审核问题是否完全关闭？”、“检验体系审核问题是否完全关闭？”、“供应商追溯体系评审问题是否完全关闭？”、“其他专项问题”四个字段存在"
    "任一字段下内容为“No”时，识别“问题描述”列下是否存在内容不为空的行，如果存在则通过，否则不通过"
)
_RULE_3 = "当“问题描述”列下内容不为空，且对应行的“对应措施”、“时间节点”、“负责人”均不为空，且“时间节点”下的内容比当前时间晚则通过，否则不通过"
_RULE_4 = "当“问题描述”下内容不为空，则识别对应行的“整车/总成功/性能性、SOP+3产能风险、安全性、法律法规风险”列下内容是否为“Yes”或“No”，如果是则通过，否则不通过"


@clause("L15:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput):
    return issue_rule_1(doc, clause_rule_text(doc, batch, default=_RULE_1))


@clause("L15:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput):
    return issue_rule_2(doc, clause_rule_text(doc, batch, default=_RULE_2))


@clause("L15:3", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput):
    return issue_rule_3(doc, clause_rule_text(doc, batch, default=_RULE_3))


@clause("L15:4", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput):
    return issue_rule_4(doc, clause_rule_text(doc, batch, default=_RULE_4))
