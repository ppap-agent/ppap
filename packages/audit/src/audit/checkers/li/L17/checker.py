"""Li Auto L17 零件提交保证书: each clause is a declared check proved over the carrier workbook, DOCX or original pages."""

from audit.checker_lib.li.proof_shard_d import (
    psw_rule_1,
    psw_rule_2,
    psw_rule_3,
    psw_rule_4,
    psw_rule_5,
    psw_rule_6,
    psw_rule_7,
    psw_rule_8,
    psw_rule_9,
    psw_rule_10,
)
from audit.clauses import clause, clause_rule_text
from audit.contracts import GroupContextInput
from audit.tools.carrier_proofs import DOCX_TABLE_FORMATS
from documents.original import Original

_RULE_1 = "识别“生产件批准交付物文件清单”表中除“零件认证相关”行之外的所有行，对应的“附件”列内容是否为空，如果不为空则通过，否则不通过"
_RULE_2 = "识别“零件提交保证书”中是否包含“重量”字段，如果不包含则不通过，否则继续识别；“重量”对应的内容须为数值，且数值恰好保留小数点后四位，两者均须满足，否则不通过"
_RULE_3 = (
    "识别“零件提交保证书”中是否包含印章，如果印章中文字的最后两个字为“公司”，则直接通过；否则继续识别文件中是否包含“部门章授权声明”表格，如"
    "果不包含则不通过，否则继续识别；当“部门章授权声明”表格中有公司章则通过，否则不通过"
)
_RULE_4 = "识别“零件提交保证书”中“供应商名称/供应商代码”的内容是否为“总公司名称/代码”这种格式，是则通过，否则不通过"
_RULE_5 = "“经授权的供方代表签字”和“盖章”缺一不可"
_RULE_6 = (
    "当“零件名称”、“理想汽车零件号”、“供方料号”、“图纸号”、“模具穴号”、“工程更改版本”、“版本日期”、“重量(kg)”、“供应商名称/"
    "供应商代码”、“街道地址”、“城市”、“省”、“国家”、“顾客名称”、“设计开发”、“采购工程”、“PTC”的内容均不为空则通过，否则不通过"
)
_RULE_7 = "“提交原因”区域的选项至少有一个选项被选中，或者“其他-请在下方说明”下的内容不为空则通过，否则不通过"
_RULE_8 = (
    "识别PSW是否包含“认可情况”字段，如果不包含则不通过，否则继续识别；“认可情况”字段是否有且仅有一个选项被勾选，如果不是则不通过，否则继续"
    "识别；当“认可情况”的“批准”选项被勾选时，“提交结果”区域的选项“尺寸测量”、“外观标准”、“材料和功能试验”、“统计过程数据”须均被勾选"
    "，且“这些结果均满足所有图纸和规范要求”须勾选“是”，满足则通过，否则不通过；“认可情况”勾选“条件批准”或“拒绝”时不检查提交结果，本条通"
    "过"
)
_RULE_9 = "当认可情况勾选“条件批准”，则继续识别文件右下角日期和当前日期是否在3个月之内，在3个月内则通过，否则不通过"
_RULE_10 = (
    "当认可情况勾选“条件批准”时，补充评论内容须不为空，不为空则通过，否则不通过；认可情况未勾选“条件批准”时不检查补充评论，本条通过；“认可情"
    "况”字段缺失或未恰好勾选一项时不通过；勾选与选项的对应关系无法确定时无法判断，转人工；补充评论取“补充评论”字段名右侧填写的内容，不借用附近"
    "其他单元格的文字；补充评论中有任何文字（含“/”“无”）即算不为空；"
)


@clause("L17:1", formats=DOCX_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput):
    return psw_rule_1(doc, clause_rule_text(doc, batch, default=_RULE_1))


@clause("L17:2", formats=DOCX_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput):
    return psw_rule_2(doc, clause_rule_text(doc, batch, default=_RULE_2))


@clause("L17:3", formats=DOCX_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput):
    return psw_rule_3(doc, batch, clause_rule_text(doc, batch, default=_RULE_3))


@clause("L17:4", formats=DOCX_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput):
    return psw_rule_4(doc, clause_rule_text(doc, batch, default=_RULE_4))


@clause("L17:5", formats=DOCX_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput):
    return psw_rule_5(doc, batch, clause_rule_text(doc, batch, default=_RULE_5))


@clause("L17:6", formats=DOCX_TABLE_FORMATS)
def clause_6(doc: Original, batch: GroupContextInput):
    return psw_rule_6(doc, clause_rule_text(doc, batch, default=_RULE_6))


@clause("L17:7", formats=DOCX_TABLE_FORMATS)
def clause_7(doc: Original, batch: GroupContextInput):
    return psw_rule_7(doc, batch, clause_rule_text(doc, batch, default=_RULE_7))


@clause("L17:8", formats=DOCX_TABLE_FORMATS)
def clause_8(doc: Original, batch: GroupContextInput):
    return psw_rule_8(doc, batch, clause_rule_text(doc, batch, default=_RULE_8))


@clause("L17:9", formats=DOCX_TABLE_FORMATS)
def clause_9(doc: Original, batch: GroupContextInput):
    return psw_rule_9(doc, batch, clause_rule_text(doc, batch, default=_RULE_9))


@clause("L17:10", formats=DOCX_TABLE_FORMATS)
def clause_10(doc: Original, batch: GroupContextInput):
    return psw_rule_10(doc, batch, clause_rule_text(doc, batch, default=_RULE_10))
