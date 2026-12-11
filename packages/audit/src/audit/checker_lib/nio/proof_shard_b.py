"""Shared pure readers for NIO shard B: DVP&R (N06), DV/PV test reports (N07), checking-fixture approval (N11), tooling approval (N12).

Every function is a pure reader of one ``Original``: it opens the Excel (or the confirmed PDF conversion) through
``open_carrier_workbook``, reads what is physically written, and returns a ``ClauseProof``. A missing label, column or sheet of a
completely read workbook is a supplier defect (``Violated``); a cell the reader could not observe is ``Undetermined``. Nothing here
asks a model for a verdict.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from documents.original import Original
from documents.table.address import ref
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.worksheet.worksheet import Worksheet

from audit.clauses import PreparedProof, UnreadableOriginal
from audit.contracts import AuditEvidence, AuditInput, EvidenceSource, GroupContextInput
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, ExcelRange, FileSpan, PdfPage
from audit.proofs import (
    ClauseProof,
    Met,
    PointOutcome,
    ReadScope,
    ScopeDefect,
    Undetermined,
    UnreadGap,
    Violated,
    is_blank_token,
)
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    finish_carrier,
    issue_proof,
    met_outcome,
    open_carrier_workbook,
    undetermined_unread,
    unique_point_id,
    violated_in_set,
    violated_non_empty,
    violated_scope,
)
from audit.tools.compare import compact
from audit.tools.layout_extractors import ColumnBindSpec, DetailRow, FieldBindSpec
from audit.tools.layout_extractors import scan_detail_rows as raw_scan_detail_rows
from audit.tools.scan_transcription import UNREADABLE

# ── Frozen clause text (the default when no frozen rule is supplied) ─────────────────────────────────

CLAUSE_TEXT: dict[str, str] = {
    "N06:1": (
        "识别“零部件设计验证计划和报告（DVP&R）”表中是否包含“版本号”、“修订日期”、“修订部门/姓名”、“零件/总成名称”、“适用车型”、“零件/总成编号”、“供应商名称”字段，包"
        "含则继续识别，任一字段不存在则不通过。当“版本号”、“修订日期”、“修订部门/姓名”、“零件/总成名称”、“适用车型”、“零件/总成编号”、“供应商名称”内容都不为空则通过，否则不"
        "通过。注意：“零部件设计验证计划和报告（DVP&R）”表指名称含“DVP&R”、“试验项目”、“子计划”、“工作表”或“Table”的工作表，没有此类工作表则不通过；没有名称符合的"
        "工作表时，改用表头同一行含“序号”、“试验项目”、“试验要求”、“试验类型”中至少两项的工作表，仍没有则不通过；有多张此类工作表时，各字段取第一个找到该字段的工作表；字段在表头区查"
        "找，“版本号”、“修订日期”、“修订部门/姓名”的内容取字段名下方的单元格，其余字段的内容取字段名右侧填写的内容；内容为“/”或“NA”视为空。"
    ),
    "N06:2": (
        "识别“零部件设计验证计划和报告（DVP&R）”表中是否包含“序号”、“试验项目”、“试验要求”、“试验标准/方法”、“试验类型”、“完成节点”、“试验地点”、“数量”、“状态”、“"
        "外观属性”、“计划开始”、“计划结束”列，包含则继续识别，任一列不存在则不通过；当“序号”、“试验项目”、“试验要求”、“试验标准/方法”、“试验类型”、“完成节点”、“试验地点”"
        "、“数量”、“状态”、“外观属性”、“计划开始”、“计划结束”列下内容均不为空则通过，否则不通过。注意：整行合并的行不检查：只检查“序号”为数字（如1、2、1.1）的行，“序号”为"
        "空、为“一、”等分组标题或其他文字的行不检查，“序号”纵向合并时，合并区域内每一行都按该序号作为可检查的行；表格到“职责说明”行结束；没有任何可检查的行则不通过。“零部件设计验证计"
        "划和报告（DVP&R）”表指名称含“DVP&R”、“试验项目”、“子计划”、“工作表”或“Table”的工作表，没有此类工作表则不通过；没有名称符合的工作表时，改用表头同一行含“序"
        "号”、“试验项目”、“试验要求”、“试验类型”中至少两项的工作表，仍没有则不通过；所有此类工作表都检查，任一张中找不到上述表头则不通过；“试验标准/方法”列也接受列名“试验标准方法"
        "”；内容为“/”或“NA”算已填写，只有空白单元格算空。"
    ),
    "N06:3": (
        "识别是否有“试验类型”、“状态”列，如果没有则不通过，如果有则继续识别；“状态”列按列名定位，不要求其位于“试验样本描述”列之下。只检查“试验类型”列下内容为“PV”的行，其余行不"
        "检查；这些行的“状态”列内容为“硬模件”则通过，否则不通过。注意：“PV”不关注英文的大小写，忽略空格，须整格为“PV”（如“PV试验”不算PV）；“硬模件”须整格一致（忽略空格）"
        "；整行合并的行不检查：只检查“序号”为数字（如1、2、1.1）的行，“序号”为空、为“一、”等分组标题或其他文字的行不检查，“序号”纵向合并时，合并区域内每一行都按该序号作为可检查"
        "的行；表格到“职责说明”行结束；没有任何可检查的行则不通过（有可检查的行但其中没有PV行则通过）。“零部件设计验证计划和报告（DVP&R）”表指名称含“DVP&R”、“试验项目”、"
        "“子计划”、“工作表”或“Table”的工作表，没有此类工作表则不通过；没有名称符合的工作表时，改用表头同一行含“序号”、“试验项目”、“试验要求”、“试验类型”中至少两项的工作表"
        "，仍没有则不通过；所有此类工作表都检查，任一张中找不到上述表头则不通过。"
    ),
    "N06:4": (
        "识别是否有“计划开始”、“计划结束”两列（按列名定位，不要求其位于“试验样本描述”列之下），如果没有则不通过，如果有则继续识别；当“计划开始”列的内容早于同行的“计划结束”列的内容"
        "则通过，否则不通过。注意：同一天不算早于；任一日期为空、为“/”或“NA”、或不是可识别的日期（可识别的写法：Excel日期、2024-01-05、2024/1/5、2024.1."
        "5、2024年1月5日）均不通过；整行合并的行不检查：只检查“序号”为数字（如1、2、1.1）的行，“序号”为空、为“一、”等分组标题或其他文字的行不检查，“序号”纵向合并时，合并"
        "区域内每一行都按该序号作为可检查的行；表格到“职责说明”行结束；没有任何可检查的行则不通过。“零部件设计验证计划和报告（DVP&R）”表指名称含“DVP&R”、“试验项目”、“子计"
        "划”、“工作表”或“Table”的工作表，没有此类工作表则不通过；没有名称符合的工作表时，改用表头同一行含“序号”、“试验项目”、“试验要求”、“试验类型”中至少两项的工作表，仍没"
        "有则不通过；所有此类工作表都检查，任一张中找不到上述表头则不通过。"
    ),
    "N06:5": (
        "识别是否有“试验实际开始日期”、“试验实际结束日期”两列（按列名定位，不要求其位于“试验报告栏”列之下），如果没有则不通过，如果有则继续识别；当“试验实际开始日期”列的内容早于同行"
        "的“试验实际结束日期”列的内容则通过，否则不通过。注意：同一天不算早于；任一日期为空、为“/”或“NA”、或不是可识别的日期（可识别的写法：Excel日期、2024-01-05、2"
        "024/1/5、2024.1.5、2024年1月5日）均不通过，尚未开始或尚未结束的试验（实际日期为空）同样不通过；整行合并的行不检查：只检查“序号”为数字（如1、2、1.1）的行"
        "，“序号”为空、为“一、”等分组标题或其他文字的行不检查，“序号”纵向合并时，合并区域内每一行都按该序号作为可检查的行；表格到“职责说明”行结束；没有任何可检查的行则不通过。“零部"
        "件设计验证计划和报告（DVP&R）”表指名称含“DVP&R”、“试验项目”、“子计划”、“工作表”或“Table”的工作表，没有此类工作表则不通过；没有名称符合的工作表时，改用表头"
        "同一行含“序号”、“试验项目”、“试验要求”、“试验类型”中至少两项的工作表，仍没有则不通过；所有此类工作表都检查，任一张中找不到上述表头则不通过。"
    ),
    "N06:6": (
        "识别是否有“实际试验结果”列（按列名定位，不要求其位于“试验报告栏”列之下；列名为“试验结果”也算），如果没有则不通过，如果有则继续识别；当“实际试验结果”列的内容为“合格”或“视"
        "同”或“偏差认可”则通过，否则不通过。注意：须整格为这三个值之一（忽略空格），如“不合格”、“合格（见报告）”均不通过，内容为空也不通过；整行合并的行不检查：只检查“序号”为数字（"
        "如1、2、1.1）的行，“序号”为空、为“一、”等分组标题或其他文字的行不检查，“序号”纵向合并时，合并区域内每一行都按该序号作为可检查的行；表格到“职责说明”行结束；没有任何可检"
        "查的行则不通过。“零部件设计验证计划和报告（DVP&R）”表指名称含“DVP&R”、“试验项目”、“子计划”、“工作表”或“Table”的工作表，没有此类工作表则不通过；没有名称符"
        "合的工作表时，改用表头同一行含“序号”、“试验项目”、“试验要求”、“试验类型”中至少两项的工作表，仍没有则不通过；所有此类工作表都检查，任一张中找不到上述表头则不通过。"
    ),
    "N06:7": (
        "识别是否有“试验报告编号”列（按列名定位，不要求其位于“试验报告栏”列之下；列名为“报告编号”或“文件编号”也算），如果没有则不通过，如果有则继续识别；当“试验报告编号”列的内容不"
        "为空则通过，否则不通过。注意：内容为“/”或“NA”视为空；整行合并的行不检查：只检查“序号”为数字（如1、2、1.1）的行，“序号”为空、为“一、”等分组标题或其他文字的行不检查"
        "，“序号”纵向合并时，合并区域内每一行都按该序号作为可检查的行；表格到“职责说明”行结束；没有任何可检查的行则不通过。“零部件设计验证计划和报告（DVP&R）”表指名称含“DVP&"
        "R”、“试验项目”、“子计划”、“工作表”或“Table”的工作表，没有此类工作表则不通过；没有名称符合的工作表时，改用表头同一行含“序号”、“试验项目”、“试验要求”、“试验类型"
        "”中至少两项的工作表，仍没有则不通过；所有此类工作表都检查，任一张中找不到上述表头则不通过。"
    ),
    "N07:1": (
        "不限模板，是供应商自己做的报告还是三方机构做的报告，识别文件中是否有“文件编号”或“报告编号”或“编号”字段，且内容不为空则通过，否则不通过。注意：“试验报告编号”、“检测报告编号"
        "”、“Report No”也算编号字段；内容为“/”或“NA”、或只有字段名本身，视为空。试验报告表格上方（表头行之上；找不到表格表头时为前20行）有单独的编号字段时，以该字段为准"
        "：字段名所在单元格冒号后的文字，或其右侧8格内第一个有内容的单元格，不为空则通过、为空则不通过，此时不要求有试验项表格；没有这样的字段时，检查试验项表格中的编号列：每个“序号”为数"
        "字的试验项（“序号”纵向合并时合并区域内每一行）都须填写，没有试验项则不通过。试验报告指名称含“试验报告”、“检测报告”、“DVP”、“DPVR”或“Test Report”的工作"
        "表，没有此类工作表则不通过；没有名称符合的工作表时，改用表头同一行含“序号”、“编号”（或“报告编号”等编号列名）、“试验类型”、“结论”（或“试验结果”等判定列名）中至少两项的工"
        "作表，仍没有则不通过；所有此类工作表都检查，表格上方没有编号字段时，任一张中找不到上述表头则不通过。"
    ),
    "N07:2": (
        "当实验的判定或结论为“符合”或“通过”或“合格”或“P”或“pass”时则通过，否则不通过。若为F，则不通过。注意文字需要严格一致，不经过语言翻译之后的结果，不接受意思相近的其他文"
        "字描述；须整格为上述值之一，只忽略空格和英文大小写，如“不符合”、“基本符合”、“合格，详见附件”均不通过，判定或结论为空也不通过。报告中每个试验项的判定或结论都须满足，试验项指报"
        "告表格中“序号”为数字的行，“序号”为空、为“一、”等分组标题或其他文字的行不检查，“序号”纵向合并时，合并区域内每一行都按该序号作为试验项；表格到“职责说明”、“备注”或“本页结"
        "束”行结束；判定或结论指列名为“实际试验结果”、“试验结果”、“结果判定”、“判定结果”、“判定结论”、“检测结论”、“结论”、“判定”或“Conclusion”的列，找不到该列或"
        "没有试验项则不通过。试验报告指名称含“试验报告”、“检测报告”、“DVP”、“DPVR”或“Test Report”的工作表，没有此类工作表则不通过；没有名称符合的工作表时，改用表"
        "头同一行含“序号”、“编号”（或“报告编号”等编号列名）、“试验类型”、“结论”（或“试验结果”等判定列名）中至少两项的工作表，仍没有则不通过；所有此类工作表都检查，任一张中找不到"
        "上述表头则不通过。"
    ),
    "N07:3": (
        "识别是否有“试验类型”字段（“试验阶段”、“测试阶段”、“项目阶段”也算），没有则不通过；有则该字段对应的值为“DV”或“PV”则通过，否则不通过。注意：“DV”或“PV”无需考虑"
        "英文的大小写，忽略空格；“DV测试”、“DV阶段”、“PV测试”、“PV阶段”也算，其他写法（如“DV试验”）及空值不通过；报告中每个试验项都须满足，试验项指报告表格中“序号”为数"
        "字的行，“序号”为空、为“一、”等分组标题或其他文字的行不检查，“序号”纵向合并时，合并区域内每一行都按该序号作为试验项；表格到“职责说明”、“备注”或“本页结束”行结束，没有试验"
        "项则不通过。试验报告指名称含“试验报告”、“检测报告”、“DVP”、“DPVR”或“Test Report”的工作表，没有此类工作表则不通过；没有名称符合的工作表时，改用表头同一行"
        "含“序号”、“编号”（或“报告编号”等编号列名）、“试验类型”、“结论”（或“试验结果”等判定列名）中至少两项的工作表，仍没有则不通过；所有此类工作表都检查，任一张中找不到上述表头"
        "则不通过。"
    ),
    "N07:4": (
        "当文件中包含印章则通过，否则不通过。注意：任一试验报告工作表中检测到印章即通过；试验报告指名称含“试验报告”、“检测报告”、“DVP”、“DPVR”或“Test Report”的工"
        "作表，没有此类工作表则不通过；没有名称符合的工作表时，改用表头同一行含“序号”、“编号”（或“报告编号”等编号列名）、“试验类型”、“结论”（或“试验结果”等判定列名）中至少两项的"
        "工作表，仍没有则不通过。"
    ),
    "N07:5": (
        "当文件中包含“试验前”、“试验中”、“试验后”的图片则通过，否则不通过。注意：条款中的“实验中”即“试验中”；三个阶段的图片都须有，每个试验报告工作表各自须满足；图片按所在列的标题"
        "（“试验前图片”、“试验中图片”、“试验后图片”、“测试前照片”、“测试中照片”、“测试后照片”等）归属阶段；图片须位于该列、从第一个试验项行起的区域内，没有某阶段的图片列即视为没"
        "有该阶段图片；只有阶段文字或列标题而没有图片不算有图片；工作表缺少某阶段图片、且表中有无法定位到单元格的图片时，判无法判断，转人工复核（其他工作表已不通过时仍判不通过）；工作表中没"
        "有试验项（“序号”为数字的行）则不通过。试验报告指名称含“试验报告”、“检测报告”、“DVP”、“DPVR”或“Test Report”的工作表，没有此类工作表则不通过；没有名称符"
        "合的工作表时，改用表头同一行含“序号”、“编号”（或“报告编号”等编号列名）、“试验类型”、“结论”（或“试验结果”等判定列名）中至少两项的工作表，仍没有则不通过；所有此类工作表都"
        "检查，任一张中找不到上述表头则不通过。"
    ),
    "N07:6": (
        "识别报告中是否包含“样品数量”或“样本数量”字段，如果不包含则不通过，如果包含则继续识别；当“样品数量”或“样本数量”对应内容不为空则通过，否则不通过。注意：列名为“样品数”、“样"
        "本数”或“试验样本描述”也算；没有这些列时使用“数量”列；每个试验报告工作表中的每个试验项都须填写，试验项指报告表格中“序号”为数字的行，“序号”为空、为“一、”等分组标题或其他文"
        "字的行不检查，“序号”纵向合并时，合并区域内每一行都按该序号作为试验项；表格到“职责说明”、“备注”或“本页结束”行结束，工作表中没有试验项则不通过；内容为“/”或“NA”、只有字"
        "段名本身、或含“详见”、“参见”、“说明”、“备注”、“附件”、“附页”、“同上”且不含数字的说明文字（如“详见附件”），视为空。试验报告指名称含“试验报告”、“检测报告”、“DV"
        "P”、“DPVR”或“Test Report”的工作表，没有此类工作表则不通过；没有名称符合的工作表时，改用表头同一行含“序号”、“编号”（或“报告编号”等编号列名）、“试验类型”"
        "、“结论”（或“试验结果”等判定列名）中至少两项的工作表，仍没有则不通过；所有此类工作表都检查，任一张中找不到上述表头则不通过。"
    ),
    "N11:1": (
        "识别是否有“检具清单”和“检具认可报告”（按工作表名称含这两个词识别，名称含“指南”的不算；名称都不含时按表头识别：前80行、前12列内有“所附文件”栏的工作表视为检具认可报告，表"
        "头含“序号”“零件号”列的工作表视为检具清单），缺任一份，则该项判定为NG；同名工作表有多张时也判定为NG；如果有则继续识别；“检具认可报告”中除“备注”区域之外的其他内容是否为空"
        "，检查的内容为：“零件号”、“零件名”、“G.D&T图号”、“产品图纸更改级别”、“总成号”、“年型”、“设计方”、“制造方”、“检具号”、“三坐标检测机构”、“检具认可负责人”（"
        "表中没有此栏时，“技术中心检具负责人”说明文字中须写出负责人姓名）、“日期”各字段（字段内容取标签右侧8格内第一个有内容的单元格，“/”“NA”算有内容），“所附文件”区域中每个文"
        "件的状态，以及“结论”内容（只写“NA”“N/A”或只有模板提示“认可状态及后续是否有行动措施”的算空）；任一字段找不到或为空，或“所附文件”区域没有任何文件，则该项判定为NG，如"
        "果不为空，则继续识别；“检具清单”须有“序号”、“零件号”、“零件名称”、“检具号”、“检具名称”、“检具数量”列，缺少则不通过；只检查“序号”有内容的行，没有“序号”的行不检查，"
        "没有任何“序号”有内容的行时不通过；这些行的“零件号”、“零件名称”、“检具号”、“检具名称”、“检具数量”列内容均不为空则通过，否则不通过；“备注”及以上列之外的其他列不检查；"
    ),
    "N11:2": (
        "识别“检具清单”（名称含“检具清单”的工作表，识别方式同条款1）的标题的前缀是否为车型代号，例如“W04项目检具清单”：在表格左上部（前12行、前12列）找含“项目检具清单”的标题"
        "，标题中紧挨“项目检具清单”之前须是车型代号（1至5个英文字母加1至4位数字，如“W04”），代号之前可以有其他文字，如包含则通过，否则不通过；找不到含“项目检具清单”的标题（如只"
        "写“W04检具清单”）也不通过"
    ),
    "N11:3": (
        "若“检具认可报告”的“所附文件”区域，有对应文件勾选“不合格”或“非完成”（该文件的状态栏中同时有勾选符号“√”“✔”“☑”“✅”之一和“不合格”“非完成”或“未完成”字样），则“"
        "结论”区域内容必须不能为空（结论栏右侧或下方的文字，去掉模板提示“认可状态及后续是否有行动措施”后仍有内容才算不为空，此处“NA”也算有内容），否则不通过；没有这样的文件时通过；“"
        "所附文件”区域找不到或没有任何文件时不通过"
    ),
    "N12:1": (
        "识别模具验收报告（名称为“模具验收报告”或“模具验收文件”的工作表，名称含“变更”的和隐藏的工作表不算；没有时按含“工艺类型”等表头的工作表识别）中是否有“零件供应商名称”、“提交"
        "日期”字段，如果不包含则不通过，如果包含则继续识别；当“零件供应商名称”、“提交日期”字段内容（字段右侧第一个有内容的单元格，“零件供应商名称”在右侧4格内、“提交日期”在右侧3格"
        "内）不为空则通过，否则不通过；“/”等占位符算有内容。"
    ),
    "N12:2": (
        "识别模具验收报告中是否包含“工艺类型”、“一级分总成零件名称”、“分总成组件或分序模具名称”、“模具制造供应商”、“模具存放地点”、“零件质量评估”、“模具分供方及实物VS 数据&"
        "标准验收”、“模具量产性能评估”、“模具维保评估”列，以及这四个评估栏下的子项列“零件外观符合要求”、“零件尺寸符合要求”、“零件性能符合要求”、“模具分供方是否符合IR报告要求”"
        "、“模具实物符合设计数据”、“模具是否存在重大加工缺陷如违规烧焊等”、“实物钢材选型符合模具标准”、“实物标准件(包含注塑模具热流道，冲压模具氮气弹簧等)符合模具标准”、“模具生产"
        "节拍符合IR要求”、“模具生产良率符合IR要求”、“模具性能符合要求生产平顺无异常”、“模具总体产能符合IR要求”、“模具维保手册齐全”、“模具数据保存完整”、“模具备件准备充分”"
        "，如果不包含则不通过，否则继续识别；只检查“工艺类型”下存在内容的行（内容含“请填写”的模板提示行不检查），从表头下开始，遇到“工艺类型”为空的行或“编制”行即停止，之后的行不检查"
        "；这些行的“一级分总成零件名称”、“分总成组件或分序模具名称”、“模具制造供应商”、“模具存放地点”列以及上述各评估子项列内容均不为空则通过，否则不通过（四个评估栏按其子项列判断）"
        "；“/”等占位符算有内容，纵向合并的单元格按合并内容计，“工艺类型”纵向合并时合并区域内每一行都检查；每张模具验收报告工作表都检查，任一张没有需检查的行时不通过"
    ),
    "N12:3": (
        "识别模具验收报告中是否包含“模具设计尺寸”列（及“工艺类型”列），如果不包含则不通过，否则继续识别；只检查“工艺类型”下存在内容的行（范围同关键列完整性条款：含“请填写”的模板提示"
        "行不检查，遇到“工艺类型”为空的行或“编制”行即停止），“工艺类型”纵向合并时合并区域内每一行都检查；没有需检查的行时不通过；这些行“模具设计尺寸”列下的内容是否是按照长×宽×高的"
        "格式进行填写的，如果是则通过，否则不通过，为空也不通过；注意：长×宽×高的格式可视为数字×数字×数字的格式，数字可带小数，乘号只认“×”（字母x、“*”不算），不能带单位，空格忽略"
    ),
    "N12:4": (
        "识别模具验收报告中是否包含“实物照片”列，如果不包含则不通过，如果包含则继续识别“实物照片”列下内容是否有图片存在，只认放在“实物照片”列中的图片，文件其他位置的图片（如logo、"
        "签名）不算，“实物照片”列表头以下（到工作表末尾）至少有一张图片即通过，任一张模具验收报告工作表满足即可，否则不通过；该列下没有图片、但文件中有无法确定所在位置的图片时判无法判断，"
        "转人工复核"
    ),
    "N12:5": (
        "识别模具验收报告中是否包含“编制”、“审核”字段，如果不包含则不通过，如果包含则继续识别，当“编制”、“审核”内容均不为空则通过，否则不通过；内容指字段右侧8格内的文字，字段右侧没"
        "有文字（即使有签名图片）算空；文字只是模板提示（含“签名”且含“管理部门”“负责人”或“合作伙伴”，如“管理部门负责人签名”）时，须在该栏（字段所在行及上下各一行、从字段起向右8列"
        "内）有签名图片，否则算空；无法确定该栏是否有签名图片时判无法判断，转人工复核"
    ),
    "N12:6": (
        "识别模具验收报告中是否包含“实物确认”列（及“工艺类型”列），如果不包含则不通过，如果包含则继续识别；检查表头下的数据行，遇到“编制”行（“工艺类型”至“实物确认”各列中出现“编制"
        "”字样）或连续6行在这些列中全空即停止，中间的空行跳过：“工艺类型”有内容的行，以及“工艺类型”为空但从“工艺类型”到“实物确认”之间各列至少有两格有内容的行都要检查，“工艺类型”"
        "含“请填写”的模板提示行不检查；这些行“实物确认”列下的内容（去掉空格后）为“有”或“无”则通过，为空或其他内容则不通过；纵向合并的单元格按合并区域的内容读取（如合并的“实物确认”"
        "对区域内每一行都算填写）；没有需检查的行时不通过"
    ),
}


# ── Preferred quotes: verbatim passages of the frozen clause text ───────────────────────────────────


@dataclass(frozen=True)
class Quotes:
    """Verbatim passages of the frozen clause a defect may quote; ``quote_clause`` falls back to the whole clause."""

    rule: tuple[str, ...]
    column: tuple[str, ...] = ()
    rows: tuple[str, ...] = ()
    sheet: tuple[str, ...] = ()


_SECTION_TABLE_ROWS = "没有任何可检查的行则不通过"
_DVPR_SHEET = "没有此类工作表则不通过"
_DVPR_HEADER = "任一张中找不到上述表头则不通过"

QUOTES: dict[str, Quotes] = {
    "N06:1": Quotes(
        rule=("当“版本号”、“修订日期”、“修订部门/姓名”、“零件/总成名称”、“适用车型”、“零件/总成编号”、“供应商名称”内容都不为空则通过，否则不通过",),
        column=("任一字段不存在则不通过",),
        sheet=(_DVPR_SHEET,),
    ),
    "N06:2": Quotes(
        rule=("列下内容均不为空则通过，否则不通过",),
        column=("任一列不存在则不通过", _DVPR_HEADER),
        rows=(_SECTION_TABLE_ROWS,),
        sheet=(_DVPR_SHEET,),
    ),
    "N06:3": Quotes(
        rule=("这些行的“状态”列内容为“硬模件”则通过，否则不通过",),
        column=("如果没有则不通过", _DVPR_HEADER),
        rows=(_SECTION_TABLE_ROWS,),
        sheet=(_DVPR_SHEET,),
    ),
    "N06:4": Quotes(
        rule=("当“计划开始”列的内容早于同行的“计划结束”列的内容则通过，否则不通过",),
        column=("如果没有则不通过", _DVPR_HEADER),
        rows=(_SECTION_TABLE_ROWS,),
        sheet=(_DVPR_SHEET,),
    ),
    "N06:5": Quotes(
        rule=("当“试验实际开始日期”列的内容早于同行的“试验实际结束日期”列的内容则通过，否则不通过",),
        column=("如果没有则不通过", _DVPR_HEADER),
        rows=(_SECTION_TABLE_ROWS,),
        sheet=(_DVPR_SHEET,),
    ),
    "N06:6": Quotes(
        rule=("当“实际试验结果”列的内容为“合格”或“视同”或“偏差认可”则通过，否则不通过",),
        column=("如果没有则不通过", _DVPR_HEADER),
        rows=(_SECTION_TABLE_ROWS,),
        sheet=(_DVPR_SHEET,),
    ),
    "N06:7": Quotes(
        rule=("当“试验报告编号”列的内容不为空则通过，否则不通过",),
        column=("如果没有则不通过", _DVPR_HEADER),
        rows=(_SECTION_TABLE_ROWS,),
        sheet=(_DVPR_SHEET,),
    ),
    "N07:1": Quotes(
        rule=("且内容不为空则通过，否则不通过",),
        column=("任一张中找不到上述表头则不通过",),
        rows=("没有试验项则不通过",),
        sheet=("没有此类工作表则不通过",),
    ),
    "N07:2": Quotes(
        rule=("当实验的判定或结论为“符合”或“通过”或“合格”或“P”或“pass”时则通过，否则不通过",),
        column=("找不到该列或没有试验项则不通过", "任一张中找不到上述表头则不通过"),
        rows=("找不到该列或没有试验项则不通过",),
        sheet=("没有此类工作表则不通过",),
    ),
    "N07:3": Quotes(
        rule=("该字段对应的值为“DV”或“PV”则通过，否则不通过",),
        column=("没有则不通过", "任一张中找不到上述表头则不通过"),
        rows=("没有试验项则不通过",),
        sheet=("没有此类工作表则不通过",),
    ),
    "N07:4": Quotes(
        rule=("当文件中包含印章则通过，否则不通过",),
        sheet=("没有此类工作表则不通过",),
    ),
    "N07:5": Quotes(
        rule=("当文件中包含“试验前”、“试验中”、“试验后”的图片则通过，否则不通过", "三个阶段的图片都须有"),
        column=("任一张中找不到上述表头则不通过",),
        rows=("工作表中没有试验项（“序号”为数字的行）则不通过",),
        sheet=("没有此类工作表则不通过",),
    ),
    "N07:6": Quotes(
        rule=("当“样品数量”或“样本数量”对应内容不为空则通过，否则不通过",),
        column=("如果不包含则不通过", "任一张中找不到上述表头则不通过"),
        rows=("工作表中没有试验项则不通过",),
        sheet=("没有此类工作表则不通过",),
    ),
    "N11:1": Quotes(
        rule=("任一字段找不到或为空，或“所附文件”区域没有任何文件，则该项判定为NG", "这些行的“零件号”、“零件名称”、“检具号”、“检具名称”、“检具数量”列内容均不为空则通过，否则不通过"),
        column=("“检具清单”须有“序号”、“零件号”、“零件名称”、“检具号”、“检具名称”、“检具数量”列，缺少则不通过",),
        rows=("没有任何“序号”有内容的行时不通过",),
        sheet=("缺任一份，则该项判定为NG",),
    ),
    "N11:2": Quotes(
        rule=("标题中紧挨“项目检具清单”之前须是车型代号",),
        sheet=("名称含“检具清单”的工作表", "找不到含“项目检具清单”的标题（如只写“W04检具清单”）也不通过"),
    ),
    "N11:3": Quotes(
        rule=("则“结论”区域内容必须不能为空",),
        rows=("“所附文件”区域找不到或没有任何文件时不通过",),
        sheet=("“所附文件”区域找不到或没有任何文件时不通过",),
    ),
    "N12:1": Quotes(
        rule=("当“零件供应商名称”、“提交日期”字段内容（字段右侧第一个有内容的单元格，“零件供应商名称”在右侧4格内、“提交日期”在右侧3格内）不为空则通过，否则不通过",),
        column=("如果不包含则不通过",),
        sheet=("没有时按含“工艺类型”等表头的工作表识别",),
    ),
    "N12:2": Quotes(
        rule=("这些行的“一级分总成零件名称”、“分总成组件或分序模具名称”、“模具制造供应商”、“模具存放地点”列以及上述各评估子项列内容均不为空则通过，否则不通过",),
        column=("如果不包含则不通过",),
        rows=("任一张没有需检查的行时不通过",),
        sheet=("每张模具验收报告工作表都检查",),
    ),
    "N12:3": Quotes(
        rule=("这些行“模具设计尺寸”列下的内容是否是按照长×宽×高的格式进行填写的，如果是则通过，否则不通过，为空也不通过",),
        column=("如果不包含则不通过",),
        rows=("没有需检查的行时不通过",),
        sheet=("识别模具验收报告中是否包含“模具设计尺寸”列",),
    ),
    "N12:4": Quotes(
        rule=("“实物照片”列表头以下（到工作表末尾）至少有一张图片即通过，任一张模具验收报告工作表满足即可，否则不通过",),
        column=("如果不包含则不通过",),
        sheet=("识别模具验收报告中是否包含“实物照片”列",),
    ),
    "N12:5": Quotes(
        rule=("当“编制”、“审核”内容均不为空则通过，否则不通过", "字段右侧没有文字（即使有签名图片）算空"),
        column=("如果不包含则不通过",),
        sheet=("识别模具验收报告中是否包含“编制”、“审核”字段",),
    ),
    "N12:6": Quotes(
        rule=("这些行“实物确认”列下的内容（去掉空格后）为“有”或“无”则通过，为空或其他内容则不通过",),
        column=("如果不包含则不通过",),
        rows=("没有需检查的行时不通过",),
        sheet=("识别模具验收报告中是否包含“实物确认”列",),
    ),
}


# ── Small text and cell helpers ──────────────────────────────────────────────────────────────────

_SERIAL = re.compile(r"\d+(?:\.\d+)?")
_BLANK_PLACEHOLDERS = ("/", "NA")
_MAX_WITNESSES = 24
_EXCEL_FORMATS = frozenset({"xlsx", "xlsm", "xls"})


def squash(value: object) -> str:
    """Comparable label text: width-folded, case-folded, with spaces and punctuation removed."""
    return re.sub(r"[\W_]+", "", compact(value))


def text_of(value: object) -> str:
    return "" if value is None else str(value)


def is_test_row(fields: Mapping[str, RawFact[Any]]) -> bool:
    """A test-item row: its 序号 is a number (1, 2, 1.1). Group titles such as “一、” and blank serials are not."""
    fact = fields.get("序号")
    if isinstance(fact, Unread):
        return True
    return isinstance(fact, Read) and bool(_SERIAL.fullmatch("".join(text_of(fact.raw).split())))


def row_tag(row: DetailRow) -> str:
    fact = row.fields.get("序号")
    if isinstance(fact, Read):
        return f"序号{text_of(fact.raw).strip()}"
    return f"第{row.row_index}行"


_EXCEL_SERIAL_RANGE = (20_000, 80_000)
_EXCEL_SERIAL_EPOCH = datetime(1899, 12, 30)


def parse_date(raw: object) -> date | None:
    """A written date: an Excel date or serial, or 2024-01-05, 2024/1/5, 2024.1.5, 2024年1月5日. Anything else is not a date."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return _from_serial(float(raw))
    text = str(raw).strip()
    if not text or "xxxx" in text.lower():
        return None
    if re.fullmatch(r"\d+(?:\.0+)?", text) and (serial := _from_serial(float(text))) is not None:
        return serial
    written = text.replace("年", "-").replace("月", "-").replace("日", "")
    written = re.sub(r"\s+", " ", written).strip()
    written = re.sub(r"^(\d{4}[./-]\d{1,2}[./-]\d{1,2})\s+.*$", r"\1", written)
    for pattern in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(written, pattern).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(written).date()
    except ValueError:
        return None


def _from_serial(serial: float) -> date | None:
    if not _EXCEL_SERIAL_RANGE[0] <= serial <= _EXCEL_SERIAL_RANGE[1]:
        return None
    return (_EXCEL_SERIAL_EPOCH + timedelta(days=serial)).date()


class Cell:
    """What one cell physically holds, resolved through its merged range, with its translated citation."""

    __slots__ = ("view", "row", "col", "value", "unread", "_source")

    def __init__(self, view: SheetView, row: int, col: int, value: Any, unread: str | None) -> None:
        self.view = view
        self.row = row
        self.col = col
        self.value = value
        self.unread = unread
        self._source: EvidenceSource | None = None

    @property
    def text(self) -> str:
        return text_of(self.value)

    @property
    def blank(self) -> bool:
        return not self.text.strip()

    @property
    def source(self) -> EvidenceSource:
        if self._source is None:
            raw = EvidenceSource(
                file_version_id=self.view.carrier.file_version_id,
                kind="structure",
                locator=ExcelCell(sheet=self.view.ws.title, cell=ref(self.row, self.col)),
                excerpt=self.text[:500],
            )
            self._source = self.view.carrier.translate_source(raw)
        return self._source


class SheetView:
    """Merge-aware, bounds-safe cell access for one worksheet."""

    def __init__(self, carrier: CarrierWorkbook, ws: Worksheet) -> None:
        self.carrier = carrier
        self.ws = ws
        self.max_row: int = ws.max_row or 1
        self.max_col: int = ws.max_column or 1
        self._spans: dict[tuple[int, int], tuple[int, int, int, int]] = {}
        for merged in ws.merged_cells.ranges:
            if merged.min_row == merged.max_row and merged.min_col == merged.max_col:
                continue
            span = (merged.min_row, merged.min_col, merged.max_row, merged.max_col)
            for row in range(merged.min_row, merged.max_row + 1):
                for col in range(merged.min_col, merged.max_col + 1):
                    self._spans[(row, col)] = span

    def span(self, row: int, col: int) -> tuple[int, int, int, int]:
        return self._spans.get((row, col), (row, col, row, col))

    def cell(self, row: int, col: int) -> Cell:
        anchor_row, anchor_col, _, _ = self.span(row, col)
        if anchor_row > self.max_row or anchor_col > self.max_col:
            return Cell(self, anchor_row, anchor_col, None, None)
        raw = self.ws.cell(anchor_row, anchor_col)
        value = raw.value
        unread: str | None = None
        where = ref(anchor_row, anchor_col)
        if getattr(raw, "data_type", None) == "e":
            unread = f"单元格{where}是Excel错误值“{text_of(value)}”"
        elif value is None and self.carrier.uncomputed(self.ws, anchor_row, anchor_col):
            unread = f"单元格{where}是尚无计算结果的公式"
        elif isinstance(value, str) and UNREADABLE in value:
            unread = f"单元格{where}机器转写看不清"
        elif value is not None and text_of(value).strip() and self.carrier.source_format in {"pdf", "docx"}:
            probe = EvidenceSource(
                file_version_id=self.carrier.file_version_id,
                kind="structure",
                locator=ExcelCell(sheet=self.ws.title, cell=where),
                excerpt=text_of(value)[:500],
            )
            if self.carrier.try_translate_source(probe) is None:
                unread = f"单元格{where}转换文字未能在原件定位核实"
        return Cell(self, anchor_row, anchor_col, value, unread)

    def text(self, row: int, col: int) -> str:
        return self.cell(row, col).text

    def region(self, first_row: int, first_col: int, last_row: int, last_col: int) -> EvidenceSource:
        raw = EvidenceSource(
            file_version_id=self.carrier.file_version_id,
            kind="structure",
            locator=ExcelRange(sheet=self.ws.title, start=ref(max(1, first_row), max(1, first_col)), end=ref(max(1, last_row), max(1, last_col))),
        )
        return self.carrier.translate_source(raw)

    def head(self, rows: int = 30, cols: int = 20) -> EvidenceSource:
        """A citation that this sheet was examined: its first written cell (a cell verifies even where a region cannot)."""
        first = next(self.anchors(max_rows=rows, max_cols=cols), None)
        return (first or self.cell(1, 1)).source

    def anchors(self, *, max_rows: int, max_cols: int) -> Iterator[Cell]:
        """Written cells in reading order, each merged range once at its top-left cell."""
        for row in range(1, min(self.max_row, max_rows) + 1):
            for col in range(1, min(self.max_col, max_cols) + 1):
                if self.span(row, col)[:2] != (row, col):
                    continue
                value = self.ws.cell(row, col).value
                if value is None or (isinstance(value, str) and not value.strip()):
                    continue
                yield self.cell(row, col)


def find_labels(view: SheetView, names: Collection[str], *, max_rows: int, max_cols: int, startswith: Collection[str] = ()) -> list[Cell]:
    """Cells whose whole text is one of ``names`` (or begins with one of ``startswith``), after squashing."""
    keys = {squash(name) for name in names}
    prefixes = tuple(squash(name) for name in startswith)
    found: list[Cell] = []
    for cell in view.anchors(max_rows=max_rows, max_cols=max_cols):
        key = squash(cell.text)
        if key in keys or (prefixes and key.startswith(prefixes) and len(key) <= 60):
            found.append(cell)
    return found


def first_right(view: SheetView, label: Cell, max_offset: int) -> Cell | None:
    """The first unobserved or non-blank cell within ``max_offset`` cells right of the label (its merged range's end)."""
    _, _, _, last_col = view.span(label.row, label.col)
    for offset in range(1, max_offset + 1):
        col = last_col + offset
        if col > view.max_col:
            break
        cell = view.cell(label.row, col)
        if cell.unread or not cell.blank:
            return cell
    return None


def header_row_groups(ws: Worksheet, groups: Sequence[Sequence[str]], *, max_rows: int = 60, max_cols: int = 60) -> int:
    """The most header words from distinct ``groups`` that one row of the sheet carries."""
    keys = [[squash(word) for word in group] for group in groups]
    best = 0
    for values in ws.iter_rows(min_row=1, max_row=min(ws.max_row or 1, max_rows), max_col=min(ws.max_column or 1, max_cols), values_only=True):
        texts = [squash(value) for value in values if value is not None]
        hits = sum(1 for group in keys if any(word and any(word in text for text in texts) for word in group))
        best = max(best, hits)
    return best


def select_report_sheets(
    carrier: CarrierWorkbook,
    *,
    names: Sequence[str],
    groups: Sequence[Sequence[str]],
    min_groups: int,
    exclude: Sequence[str] = (),
) -> tuple[tuple[Worksheet, ...], ReadScope]:
    """Sheets by name first; only when none is named so, sheets whose header row carries at least ``min_groups`` header words."""
    assert carrier.workbook is not None
    sheets, scope = carrier.select_sheets(include=names, exclude=exclude)
    if sheets:
        return sheets, scope
    excluded = [key for term in exclude if (key := compact(term))]
    eligible = [sheet for sheet in carrier.workbook.worksheets if not any(key in compact(sheet.title) for key in excluded)]
    return tuple(sheet for sheet in eligible if header_row_groups(sheet, groups) >= min_groups), scope


# ── Pictures ─────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Picture:
    box: tuple[int, int, int, int] | None
    image: Any


def sheet_pictures(ws: Worksheet) -> tuple[Picture, ...]:
    """The sheet's pictures with the 1-based cell box each covers; a picture with no cell anchor has no box."""
    found: list[Picture] = []
    for image in getattr(ws, "_images", None) or ():
        anchor = getattr(image, "anchor", None)
        start = getattr(anchor, "_from", None)
        box: tuple[int, int, int, int] | None = None
        if start is not None:
            end = getattr(anchor, "to", None) or start
            box = (start.row + 1, start.col + 1, max(start.row, end.row) + 1, max(start.col, end.col) + 1)
        found.append(Picture(box, image))
    return tuple(found)


def pictures_in(pictures: Sequence[Picture], *, row_min: int, row_max: int, col_min: int, col_max: int) -> list[Picture]:
    return [p for p in pictures if p.box is not None and p.box[0] <= row_max and p.box[2] >= row_min and p.box[1] <= col_max and p.box[3] >= col_min]


def picture_source(carrier: CarrierWorkbook, ws: Worksheet, picture: Picture) -> EvidenceSource:
    """A visual citation of the picture. Only an Excel original has cell coordinates; a converted PDF is cited as a whole."""
    if carrier.source_format in _EXCEL_FORMATS and picture.box is not None:
        locator: Any = ExcelRange(sheet=ws.title, start=ref(picture.box[0], picture.box[1]), end=ref(picture.box[2], picture.box[3]))
    else:
        locator = FileSpan()
    return EvidenceSource(file_version_id=carrier.file_version_id, kind="visual", locator=locator, excerpt="")


# ── Findings: the outcomes of one clause ─────────────────────────────────────────────────────────


class Findings:
    """Collects the point outcomes of one clause; no failure and no open point means every read point was met."""

    def __init__(self, carrier: CarrierWorkbook, rule_text: str, quotes: Quotes) -> None:
        self.carrier = carrier
        self.rule_text = rule_text
        self.quotes = quotes
        self.outcomes: list[PointOutcome] = []
        self.witnesses: list[EvidenceSource] = []
        self.checked = 0
        self._seen: set[str] = set()

    def point(self, base: str) -> str:
        return unique_point_id(self._seen, base)

    @property
    def open(self) -> bool:
        return any(isinstance(outcome, (Violated, Undetermined)) for outcome in self.outcomes)

    def witness(self, *sources: EvidenceSource) -> None:
        for source in sources:
            if len(self.witnesses) < _MAX_WITNESSES and source not in self.witnesses:
                self.witnesses.append(source)

    def blank(self, base: str, field_name: str, source: EvidenceSource, *, tokens: Sequence[str] = (), observation: str | None = None, quotes: tuple[str, ...] | None = None) -> None:
        self.outcomes.append(
            violated_non_empty(
                self.carrier,
                point_id=self.point(base),
                field=field_name,
                source=source,
                blank_tokens=tokens,
                rule_text=self.rule_text,
                preferred_quotes=quotes or self.quotes.rule,
                observation=observation,
            )
        )

    def not_in(self, base: str, field_name: str, source: EvidenceSource, allowed: Sequence[str], *, case_insensitive: bool = True, observation: str | None = None) -> None:
        self.outcomes.append(
            violated_in_set(
                self.carrier,
                point_id=self.point(base),
                field=field_name,
                source=source,
                allowed=allowed,
                case_insensitive=case_insensitive,
                rule_text=self.rule_text,
                preferred_quotes=self.quotes.rule,
                observation=observation,
            )
        )

    def defect(self, base: str, requirement: str, observation: str, *sources: EvidenceSource, kind: str = "rule") -> None:
        quotes = {"rule": self.quotes.rule, "column": self.quotes.column, "rows": self.quotes.rows, "sheet": self.quotes.sheet}[kind]
        self.outcomes.append(
            violated_scope(
                self.carrier,
                point_id=self.point(base),
                requirement=requirement,
                observation=observation,
                rule_text=self.rule_text,
                preferred_quotes=quotes + self.quotes.rule if kind != "rule" else quotes,
                sources=sources[:20],
            )
        )

    def gap(self, base: str, label: str, reason: str, sources: Sequence[EvidenceSource] = ()) -> None:
        self.outcomes.append(undetermined_unread(self.carrier, point_id=self.point(base), scope_label=label, reason=reason, sources=sources))

    def finish(self, summary: str) -> ClauseProof | PreparedProof:
        outcomes = list(self.outcomes)
        if not self.open:
            outcomes.append(met_outcome(self.carrier, *self.witnesses, summary=summary))
        total = max(1, self.checked)
        return finish_carrier(self.carrier, outcomes, scope=ReadScope(total=total, checked=total))

    def fact(self, table: TableRead, row: DetailRow, role: str) -> Read[Any] | None:
        """The row's read value of one role, or None after recording why it could not be observed."""
        fact = row.fields.get(role)
        if isinstance(fact, Read):
            return fact
        if isinstance(fact, Unread):
            self.gap(f"{table.sheet.title}!R{row.row_index}!{role}", f"{row_tag(row)}“{role}”", fact.reason, (fact.source,) if fact.source is not None else ())
        return None

    def cell(self, base: str, label: str, cell: Cell) -> Cell | None:
        """A cell that could be observed, else None after recording why it could not."""
        if cell.unread:
            self.gap(base, label, cell.unread, (cell.source,))
            return None
        return cell


# ── Detail tables ────────────────────────────────────────────────────────────────────────────────


@dataclass
class TableRead:
    """One worksheet's detail table: header columns bound by role, data rows, and why a header could not be established."""

    sheet: Worksheet
    rows: tuple[DetailRow, ...] = ()
    headers: Mapping[str, EvidenceSource] = field(default_factory=dict)
    columns: Mapping[str, int] = field(default_factory=dict)
    header_row: int | None = None
    problem: str | None = None
    reason: str = ""
    search: EvidenceSource | None = None
    gaps: tuple[UnreadGap, ...] = ()


def _geometry(headers: Mapping[str, EvidenceSource]) -> tuple[dict[str, int], int | None]:
    columns: dict[str, int] = {}
    rows: list[int] = []
    for role, source in headers.items():
        if isinstance(source.locator, ExcelCell):
            row, col = coordinate_to_tuple(source.locator.cell)
            columns[role] = col
            rows.append(row)
    return columns, min(rows) if rows else None


def read_table(
    carrier: CarrierWorkbook,
    sheet: Worksheet,
    columns: Mapping[str, ColumnBindSpec],
    required: Sequence[str],
    *,
    stop_tokens: Sequence[str] = (),
    header_max_row: int = 120,
    max_cols: int = 80,
    anchor_columns: Sequence[str] = (),
    row_filter: Callable[[Mapping[str, RawFact[Any]]], bool] | None = is_test_row,
    inherit_merged: bool = True,
) -> TableRead:
    """Bind the header by column roles (one header row first, then a two-row header) and read every data row beneath it."""
    attempts = []
    for band in (1, 2):
        rows, headers, scope = raw_scan_detail_rows(
            sheet,
            file_version_id=carrier.file_version_id,
            columns=columns,
            required_columns=tuple(required),
            header_max_row=header_max_row,
            header_band=band,
            max_cols=max_cols,
            inherit_merged=tuple(columns) if inherit_merged else (),
            anchor_columns=tuple(anchor_columns),
            row_filter=row_filter,
            stop_tokens=tuple(stop_tokens),
            uncomputed=carrier.uncomputed,
        )
        failure = next((gap for gap in scope.unread if gap.point_id.endswith("!表头")), None)
        attempts.append((rows, headers, scope, failure))
        if failure is None:
            break
    rows, headers, scope, failure = attempts[-1] if attempts[-1][3] is None else attempts[0]
    geometry, header_row = _geometry(headers)
    translated_headers = {role: carrier.translate_source(source) for role, source in headers.items()}
    if failure is not None:
        search = carrier.translate_source(failure.sources[0]) if failure.sources else None
        return TableRead(
            sheet,
            headers=translated_headers,
            columns=geometry,
            header_row=header_row,
            problem="ambiguous" if "出现多处" in failure.reason else "missing",
            reason=failure.reason,
            search=search,
        )
    translated_rows = tuple(
        DetailRow(
            row.row_index,
            {role: carrier.translate_fact(fact) for role, fact in row.fields.items()},
            {role: (unit, carrier.translate_source(source)) for role, (unit, source) in row.units.items()},
        )
        for row in rows
    )
    gaps = tuple(gap for gap in scope.unread if gap.point_id.endswith("!行数"))
    search = carrier.translate_source(scope.searched_sources[0]) if scope.searched_sources else None
    return TableRead(sheet, rows=translated_rows, headers=translated_headers, columns=geometry, header_row=header_row, search=search, gaps=gaps)


@dataclass(frozen=True)
class TableSpec:
    doc_type: PpapDocumentType
    kind: str
    select: Callable[[CarrierWorkbook], tuple[tuple[Worksheet, ...], ReadScope]]
    columns: Mapping[str, ColumnBindSpec]
    stop_tokens: tuple[str, ...]
    clause_label: str


def table_problem(found: Findings, table: TableRead, spec: TableSpec) -> bool:
    """Record a header that could not be established. True when the table cannot be read."""
    title = table.sheet.title
    source = table.search or SheetView(found.carrier, table.sheet).head()
    if table.problem == "ambiguous":
        found.gap(f"{title}!header", f"工作表“{title}”表头", table.reason, (source,))
        return True
    if table.problem is not None:
        found.defect(f"{title}!header", f"{spec.kind}表须含所需表头列", table.reason, source, kind="column")
        return True
    for gap in table.gaps:
        found.gap(f"{title}!rows", gap.scope_label, gap.reason, gap.sources)
    return False


def check_tables(
    found: Findings,
    tables: Sequence[TableRead],
    spec: TableSpec,
    scope: ReadScope,
    row_check: Callable[[Findings, TableRead, DetailRow], None],
    *,
    required: Sequence[str],
    each_sheet_needs_rows: bool = False,
    sheet_check: Callable[[Findings, TableRead], bool] | None = None,
) -> None:
    """Check every table's detail rows with ``row_check``; a table that cannot be established or has no test row is a defect."""
    total = 0
    for table in tables:
        sheet = table.sheet
        if table_problem(found, table, spec):
            continue
        found.witness(*(table.headers[role] for role in required if role in table.headers))
        if sheet_check is not None and not sheet_check(found, table):
            continue
        if not table.rows and each_sheet_needs_rows:
            found.defect(
                f"{sheet.title}!rows", f"工作表“{sheet.title}”须有试验项", f"工作表“{sheet.title}”中没有“序号”为数字的试验项", table.search or SheetView(found.carrier, sheet).head(), kind="rows"
            )
            continue
        total += len(table.rows)
        for row in table.rows:
            found.checked += 1
            found.witness(*(fact.source for fact in (row.fields.get("序号"),) if isinstance(fact, Read)))
            row_check(found, table, row)
    if total == 0 and not found.open:
        found.defect("rows", f"须有{spec.clause_label}试验项", f"所有{spec.kind}工作表中都没有“序号”为数字的可检查行", *scope.searched_sources, kind="rows")


def run_table(
    doc: Original,
    rule_text: str,
    spec: TableSpec,
    quotes: Quotes,
    required: Sequence[str],
    row_check: Callable[[Findings, TableRead, DetailRow], None],
    *,
    summary: str,
    each_sheet_needs_rows: bool = False,
    optional: Sequence[str] = (),
    sheet_check: Callable[[Findings, TableRead], bool] | None = None,
) -> ClauseProof | PreparedProof:
    """Read every selected worksheet's detail table and check its rows; a sheet-less original is a defect."""
    with open_carrier_workbook(doc, doc_type=spec.doc_type) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement=f"{spec.kind}表格读取", preferred_quotes=quotes.rule)
        found = Findings(carrier, rule_text, quotes)
        sheets, scope = spec.select(carrier)
        if not sheets:
            found.defect("sheet", f"须有{spec.kind}工作表", f"未找到{spec.kind}工作表（名称或表头均不符）", *scope.searched_sources, kind="sheet")
            return found.finish(summary)
        columns = {role: bind for role, bind in spec.columns.items() if role in required or role in optional}
        tables = [read_table(carrier, sheet, columns, required, stop_tokens=spec.stop_tokens) for sheet in sheets]
        check_tables(found, tables, spec, scope, row_check, required=required, each_sheet_needs_rows=each_sheet_needs_rows, sheet_check=sheet_check)
        return found.finish(summary)


def filled_check(roles: Sequence[str], *, tokens: Sequence[str] = _BLANK_PLACEHOLDERS) -> Callable[[Findings, TableRead, DetailRow], None]:
    """Every listed column of the row must be written; ``tokens`` are values that count as empty."""

    def check(found: Findings, table: TableRead, row: DetailRow) -> None:
        for role in roles:
            fact = found.fact(table, row, role)
            if fact is not None and is_blank_token(fact.raw, blank_tokens=tokens):
                found.blank(f"{table.sheet.title}!R{row.row_index}!{role}", f"{row_tag(row)}“{role}”", fact.source, tokens=tokens)

    return check


def head_fields(carrier: CarrierWorkbook, sheet: Worksheet, specs: Mapping[str, FieldBindSpec], *, max_rows: int, max_cols: int) -> dict[str, RawFact[Any]]:
    """Bind head-area fields. A label that is not within the declared head area is simply absent, not unread."""
    facts, _ = carrier.bind_fields(sheet, specs, max_rows=max_rows, max_cols=max_cols)
    absent = MissingSlot(ReadScope(total=1, checked=1))
    return {role: absent if isinstance(fact, Unread) and "超出头部字段扫描范围" in fact.reason else fact for role, fact in facts.items()}


# ── N06 零部件设计验证计划和报告（DVP&R） ───────────────────────────────────────────────────────────

_SERIAL_COLUMN = ColumnBindSpec(("序号", "序列号", "no", "no.", "序号no", "序号no."), exact=True)
_SAMPLE_WORDS = ("样品", "样本", "单次")

DVPR_NAME_TERMS = ("dvp&r", "试验项目", "子计划", "工作表", "table")
DVPR_HEADER_GROUPS = (("序号",), ("试验项目",), ("试验要求",), ("试验类型",))
DVPR_FIELD_ROLES = ("版本号", "修订日期", "修订部门/姓名", "零件/总成名称", "适用车型", "零件/总成编号", "供应商名称")
DVPR_FIELD_SPECS: dict[str, FieldBindSpec] = {
    "版本号": FieldBindSpec(("版本号",), directions=("inline", "below"), max_offset=1),
    "修订日期": FieldBindSpec(("修订日期",), directions=("inline", "below"), max_offset=1),
    "修订部门/姓名": FieldBindSpec(("修订部门/姓名", "修订部门姓名"), directions=("inline", "below"), max_offset=1),
    "零件/总成名称": FieldBindSpec(("零件/总成名称",), directions=("inline", "right"), max_offset=24),
    "适用车型": FieldBindSpec(("适用车型",), directions=("inline", "right"), max_offset=24),
    "零件/总成编号": FieldBindSpec(("零件/总成编号", "零件总成编号"), directions=("inline", "right"), max_offset=24),
    "供应商名称": FieldBindSpec(("供应商名称",), directions=("inline", "right"), max_offset=24),
}
DVPR_COLUMNS: dict[str, ColumnBindSpec] = {
    "序号": _SERIAL_COLUMN,
    "试验项目": ColumnBindSpec(("试验项目",)),
    "试验要求": ColumnBindSpec(("试验要求",)),
    "试验标准/方法": ColumnBindSpec(("试验标准/方法", "试验标准方法")),
    "试验类型": ColumnBindSpec(("试验类型",)),
    "完成节点": ColumnBindSpec(("完成节点",)),
    "试验地点": ColumnBindSpec(("试验地点",)),
    "数量": ColumnBindSpec(("数量",), exclude=_SAMPLE_WORDS),
    "状态": ColumnBindSpec(("状态",)),
    "外观属性": ColumnBindSpec(("外观属性",)),
    "计划开始": ColumnBindSpec(("计划开始",)),
    "计划结束": ColumnBindSpec(("计划结束",)),
    "试验实际开始日期": ColumnBindSpec(("试验实际开始日期",)),
    "试验实际结束日期": ColumnBindSpec(("试验实际结束日期",)),
    "实际试验结果": ColumnBindSpec(("实际试验结果", "试验结果")),
    "试验报告编号": ColumnBindSpec(("试验报告编号", "报告编号", "文件编号")),
}
DVPR_PLAN_ROLES = ("试验项目", "试验要求", "试验标准/方法", "试验类型", "完成节点", "试验地点", "数量", "状态", "外观属性", "计划开始", "计划结束")
DVPR_VALID_RESULTS = ("合格", "视同", "偏差认可")


def select_dvpr_sheets(carrier: CarrierWorkbook) -> tuple[tuple[Worksheet, ...], ReadScope]:
    return select_report_sheets(carrier, names=DVPR_NAME_TERMS, groups=DVPR_HEADER_GROUPS, min_groups=2)


DVPR_SPEC = TableSpec(PpapDocumentType.DVP_R, "DVP&R", select_dvpr_sheets, DVPR_COLUMNS, ("职责说明",), "DVP&R")


def n06_1(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    quotes = QUOTES["N06:1"]
    with open_carrier_workbook(doc, doc_type=PpapDocumentType.DVP_R) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="DVP&R表格读取", preferred_quotes=quotes.rule)
        found = Findings(carrier, rule_text, quotes)
        sheets, scope = select_dvpr_sheets(carrier)
        if not sheets:
            found.defect("sheet", "须有DVP&R工作表", "未找到DVP&R工作表（名称或表头均不符）", *scope.searched_sources, kind="sheet")
            return found.finish("")
        bound: dict[str, RawFact[Any]] = {}
        locate = {role: DVPR_COLUMNS[role] for role in ("序号", "试验项目", "试验要求", "试验类型")}
        for sheet in sheets:
            header_row = read_table(carrier, sheet, locate, (), stop_tokens=DVPR_SPEC.stop_tokens).header_row
            head_rows = min(80, header_row - 1) if header_row else 80
            if head_rows < 1:
                continue
            for role, candidate in head_fields(carrier, sheet, DVPR_FIELD_SPECS, max_rows=head_rows, max_cols=40).items():
                if role not in bound and not isinstance(candidate, MissingSlot):
                    bound[role] = candidate
        names = "、".join(f"“{sheet.title}”" for sheet in sheets)
        for role in DVPR_FIELD_ROLES:
            fact = bound.get(role)
            if fact is None:
                found.defect(f"field!{role}", f"表头区须有“{role}”字段", f"DVP&R工作表{names}的表头区均未找到“{role}”字段", *scope.searched_sources, kind="column")
            elif isinstance(fact, Unread):
                found.gap(f"field!{role}", f"字段“{role}”", fact.reason, (fact.source,) if fact.source is not None else ())
            elif isinstance(fact, Read):
                found.checked += 1
                found.witness(fact.source)
                if is_blank_token(fact.raw, blank_tokens=_BLANK_PLACEHOLDERS):
                    found.blank(f"field!{role}", f"“{role}”", fact.source, tokens=_BLANK_PLACEHOLDERS, observation=f"“{role}”字段的内容为空（空白、“/”或“NA”）")
        return found.finish("DVP&R表头区的各字段均已填写。")


def n06_2(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    return run_table(
        doc,
        rule_text,
        DVPR_SPEC,
        QUOTES["N06:2"],
        ("序号", *DVPR_PLAN_ROLES),
        filled_check(DVPR_PLAN_ROLES, tokens=()),
        summary="DVP&R各试验项的试验计划列均已填写。",
    )


def _pv_requires_hard_tooling(found: Findings, table: TableRead, row: DetailRow) -> None:
    kind = found.fact(table, row, "试验类型")
    if kind is None or "".join(text_of(kind.raw).split()).casefold() != "pv":
        return
    state = found.fact(table, row, "状态")
    if state is None:
        return
    found.witness(kind.source, state.source)
    base, label = f"{table.sheet.title}!R{row.row_index}!状态", f"{row_tag(row)}“状态”"
    if is_blank_token(state.raw):
        found.blank(base, label, state.source)
    elif "".join(text_of(state.raw).split()) != "硬模件":
        found.not_in(base, label, state.source, ("硬模件",), case_insensitive=False)


def n06_3(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    return run_table(doc, rule_text, DVPR_SPEC, QUOTES["N06:3"], ("序号", "试验类型", "状态"), _pv_requires_hard_tooling, summary="试验类型为PV的试验项，状态均为“硬模件”（没有PV试验项时亦通过）。")


def date_order_check(start_role: str, end_role: str) -> Callable[[Findings, TableRead, DetailRow], None]:
    """Both dates are recognisable dates and the start is strictly earlier than the end (the same day is not earlier)."""

    def check(found: Findings, table: TableRead, row: DetailRow) -> None:
        dates: dict[str, Any] = {}
        facts: dict[str, Read[Any]] = {}
        for role in (start_role, end_role):
            fact = found.fact(table, row, role)
            if fact is None:
                continue
            base, label = f"{table.sheet.title}!R{row.row_index}!{role}", f"{row_tag(row)}“{role}”"
            if is_blank_token(fact.raw, blank_tokens=_BLANK_PLACEHOLDERS):
                found.blank(base, label, fact.source, tokens=_BLANK_PLACEHOLDERS)
                continue
            parsed = parse_date(fact.raw)
            if parsed is None:
                found.defect(base, f"“{role}”须为可识别的日期", f"{label}为“{text_of(fact.raw).strip()}”，不是可识别的日期", fact.source)
                continue
            dates[role] = parsed
            facts[role] = fact
        if len(dates) == 2 and not dates[start_role] < dates[end_role]:
            found.defect(
                f"{table.sheet.title}!R{row.row_index}!order",
                f"“{start_role}”须早于同行的“{end_role}”",
                f"{row_tag(row)}“{start_role}”为{dates[start_role]}，“{end_role}”为{dates[end_role]}，前者不早于后者",
                facts[start_role].source,
                facts[end_role].source,
            )

    return check


def n06_4(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    return run_table(doc, rule_text, DVPR_SPEC, QUOTES["N06:4"], ("序号", "计划开始", "计划结束"), date_order_check("计划开始", "计划结束"), summary="各试验项的计划开始日期均早于计划结束日期。")


def n06_5(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    return run_table(
        doc,
        rule_text,
        DVPR_SPEC,
        QUOTES["N06:5"],
        ("序号", "试验实际开始日期", "试验实际结束日期"),
        date_order_check("试验实际开始日期", "试验实际结束日期"),
        summary="各试验项的试验实际开始日期均早于试验实际结束日期。",
    )


def one_of_check(role: str, allowed: Sequence[str], *, case_insensitive: bool, tokens: Sequence[str] = ()) -> Callable[[Findings, TableRead, DetailRow], None]:
    """The whole cell (spaces ignored) is one of ``allowed``; an empty cell is its own defect."""
    keys = {"".join(item.split()).casefold() if case_insensitive else "".join(item.split()) for item in allowed}

    def check(found: Findings, table: TableRead, row: DetailRow) -> None:
        fact = found.fact(table, row, role)
        if fact is None:
            return
        base, label = f"{table.sheet.title}!R{row.row_index}!{role}", f"{row_tag(row)}“{role}”"
        if is_blank_token(fact.raw, blank_tokens=tokens):
            found.blank(base, label, fact.source, tokens=tokens)
            return
        value = "".join(text_of(fact.raw).split())
        if (value.casefold() if case_insensitive else value) not in keys:
            found.not_in(base, label, fact.source, allowed, case_insensitive=case_insensitive)

    return check


def n06_6(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    return run_table(
        doc,
        rule_text,
        DVPR_SPEC,
        QUOTES["N06:6"],
        ("序号", "实际试验结果"),
        one_of_check("实际试验结果", DVPR_VALID_RESULTS, case_insensitive=False),
        summary="各试验项的实际试验结果均为“合格”“视同”或“偏差认可”。",
    )


def n06_7(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    return run_table(doc, rule_text, DVPR_SPEC, QUOTES["N06:7"], ("序号", "试验报告编号"), filled_check(("试验报告编号",)), summary="各试验项的试验报告编号均已填写。")


# ── N07 零部件设计验证报告（DV报告 / PV报告 / 试验报告） ──────────────────────────────────────────

DPVR_NAME_TERMS = ("试验报告", "检测报告", "dvp", "dpvr", "test report")
DPVR_HEADER_GROUPS = (
    ("序号",),
    ("编号", "报告编号"),
    ("试验类型", "试验阶段", "测试阶段", "项目阶段"),
    ("结论", "试验结果", "结果判定", "判定结果", "判定结论", "检测结论", "判定", "conclusion"),
)
DPVR_NUMBER_LABELS = ("试验报告编号", "检测报告编号", "报告编号", "文件编号", "编号", "Report No", "Report No.", "Report Number")
DPVR_SAMPLE_LABELS = ("样品数量", "样本数量", "样品数", "样本数", "试验样本描述", "数量")
DPVR_PROSE_HINTS = ("详见", "参见", "说明", "备注", "附件", "附页", "同上")
DPVR_PASS_CONCLUSIONS = ("符合", "通过", "合格", "P", "pass")
DPVR_TEST_TYPES = ("DV", "PV", "DV测试", "DV阶段", "PV测试", "PV阶段")
DPVR_PHASES = (("前", "试验前图片"), ("中", "试验中图片"), ("后", "试验后图片"))
DPVR_COLUMNS: dict[str, ColumnBindSpec] = {
    "序号": _SERIAL_COLUMN,
    "试验报告编号": ColumnBindSpec(
        ("试验报告编号", "检测报告编号", "报告编号", "文件编号", "编号", "report no"),
        exclude=("零件", "样品", "样本", "图纸", "物料", "材料", "产品"),
    ),
    "实际试验结果": ColumnBindSpec(
        ("实际试验结果", "结果判定", "判定结果", "判定结论", "检测结论", "结论", "conclusion", "试验结果", "判定"),
        exclude=("标准", "依据", "要求", "方法"),
    ),
    "试验类型": ColumnBindSpec(("试验类型", "试验阶段", "测试阶段", "项目阶段")),
    "试验前图片": ColumnBindSpec(("试验前图片", "测试前照片", "试验前")),
    "试验中图片": ColumnBindSpec(("试验中图片", "测试中照片", "试验中", "实验中")),
    "试验后图片": ColumnBindSpec(("试验后图片", "测试后照片", "试验后")),
    "试验样本描述": ColumnBindSpec(("试验样本描述", "样品数量", "样本数量", "样品数", "样本数")),
    "数量": ColumnBindSpec(("数量",), exclude=(*_SAMPLE_WORDS, "试验样本描述")),
}
_DPVR_STOP = ("职责说明", "备注", "本页结束")


def select_dpvr_sheets(carrier: CarrierWorkbook) -> tuple[tuple[Worksheet, ...], ReadScope]:
    return select_report_sheets(carrier, names=DPVR_NAME_TERMS, groups=DPVR_HEADER_GROUPS, min_groups=2)


DPVR_SPEC = TableSpec(PpapDocumentType.DPVR, "试验报告", select_dpvr_sheets, DPVR_COLUMNS, _DPVR_STOP, "试验")


def n07_1(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    quotes = QUOTES["N07:1"]
    with open_carrier_workbook(doc, doc_type=PpapDocumentType.DPVR) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="试验报告表格读取", preferred_quotes=quotes.rule)
        found = Findings(carrier, rule_text, quotes)
        sheets, scope = select_dpvr_sheets(carrier)
        if not sheets:
            found.defect("sheet", "须有试验报告工作表", "未找到试验报告工作表（名称或表头均不符）", *scope.searched_sources, kind="sheet")
            return found.finish("")
        required = ("序号", "试验报告编号")
        columns = {role: DPVR_COLUMNS[role] for role in (*required, "试验类型", "实际试验结果")}
        tables = [read_table(carrier, sheet, columns, required, stop_tokens=_DPVR_STOP) for sheet in sheets]
        label_keys = {squash(label) for label in DPVR_NUMBER_LABELS}
        spec = {"报告编号": FieldBindSpec(DPVR_NUMBER_LABELS, directions=("inline", "right"), max_offset=8)}
        fields: list[tuple[Worksheet, RawFact[Any]]] = []
        for table in tables:
            last_row = table.header_row - 1 if table.header_row else 20
            if last_row < 1:
                continue
            fact = head_fields(carrier, table.sheet, spec, max_rows=last_row, max_cols=40)["报告编号"]
            if not isinstance(fact, MissingSlot):
                fields.append((table.sheet, fact))
        if fields:
            # A report-level number above the item table decides the clause; the item table is then not needed.
            for sheet, fact in fields:
                if isinstance(fact, Unread):
                    found.gap(f"{sheet.title}!number", f"工作表“{sheet.title}”报告编号字段", fact.reason, (fact.source,) if fact.source is not None else ())
                elif isinstance(fact, Read):
                    found.checked += 1
                    found.witness(fact.source)
                    empty = is_blank_token(fact.raw, blank_tokens=_BLANK_PLACEHOLDERS) or squash(fact.raw) in label_keys
                    if empty:
                        found.blank(
                            f"{sheet.title}!number", "报告编号", fact.source, tokens=(*_BLANK_PLACEHOLDERS, *DPVR_NUMBER_LABELS), observation=f"工作表“{sheet.title}”表格上方的报告编号字段内容为空"
                        )
            return found.finish("试验报告表格上方的报告编号字段已填写。")
        tokens = (*_BLANK_PLACEHOLDERS, *DPVR_NUMBER_LABELS)
        check_tables(found, tables, DPVR_SPEC, scope, filled_check(("试验报告编号",), tokens=tokens), required=required)
        return found.finish("各试验项的报告编号均已填写。")


def n07_2(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    return run_table(
        doc,
        rule_text,
        DPVR_SPEC,
        QUOTES["N07:2"],
        ("序号", "实际试验结果"),
        one_of_check("实际试验结果", DPVR_PASS_CONCLUSIONS, case_insensitive=True),
        summary="各试验项的判定或结论均为“符合”“通过”“合格”“P”或“pass”。",
    )


def n07_3(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    return run_table(
        doc,
        rule_text,
        DPVR_SPEC,
        QUOTES["N07:3"],
        ("序号", "试验类型"),
        one_of_check("试验类型", DPVR_TEST_TYPES, case_insensitive=True),
        summary="各试验项的试验类型均为DV或PV。",
    )


def _image_data(image: Any) -> bytes | None:
    getter = getattr(image, "_data", None)
    if not callable(getter):
        return None
    try:
        data = getter()
    except Exception:
        return None
    return bytes(data) if data else None


def n07_4(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    quotes = QUOTES["N07:4"]
    if doc.path.suffix.lower() == ".pdf":
        from typing import cast

        from documents.model_access import ModelUnavailable

        from audit.clauses import quote_clause
        from audit.engine.checkers.pdf_presence import read_pdf_presence
        from audit.tools.read import evidence_source

        audit = AuditInput(audit_id=doc.file_version_id, file_url=str(doc.path))
        cache = cast(dict[Any, Any], doc.read_cache).setdefault("nio-dpvr-pdf-seal", {})
        fallback = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=FileSpan())
        witnessed: list[tuple[Any, str, bool]] = []

        def witness(locator: Any, excerpt: str, **kwargs: Any) -> None:
            witnessed.append((locator, excerpt, bool(kwargs.get("visual", False))))

        try:
            present = read_pdf_presence(audit, field="seal", description="页面上是否有实际印章（红章、公章、专用章或签章）", witness=witness, operation="dpvr_seal", cache=cache)
        except Exception as exc:
            if (isinstance(exc, ModelUnavailable) and exc.code in ModelUnavailable.UNGRANTED) or type(exc).__name__ == "VisualFactsUnavailable" or getattr(exc, "status", None) == "UNABLE":
                gap = UnreadGap(point_id="seal", scope_label="原PDF印章", reason="原PDF印章尚不能确认，请核对原件", sources=(fallback,))
                return ClauseProof(outcomes=(Undetermined(gap=gap),))
            raise UnreadableOriginal("原件模型请求失败或结果尚未确认，尚未取得业务结论。", None) from exc
        sources: list[EvidenceSource] = []
        for locator, excerpt, visual in witnessed:
            if isinstance(locator, Mapping) and (locator.get("observed_value") is True or locator.get("element") == "seal" or present is not True):
                src = evidence_source(doc.file_version_id, locator, excerpt, visual=visual)
                if src not in sources:
                    sources.append(src)
        cited = tuple(sources) or (fallback,)
        scope = ReadScope(total=1, checked=1, searched_sources=cited)
        if present is True:
            return ClauseProof(outcomes=(Met(witnesses=cited, summary="原PDF检测到实际印章。"),), scope=scope)
        if present is False:
            defect = ScopeDefect(
                point_id="seal",
                requirement="文件中须包含印章",
                observation="完整原PDF中未检测到印章",
                rule_quote=quote_clause(rule_text, *quotes.rule),
                scope=scope,
                sources=cited,
            )
            return ClauseProof(outcomes=(Violated(defect=defect),), scope=scope)
        gap = UnreadGap(point_id="seal", scope_label="原PDF印章", reason="原PDF印章尚不能确认，请核对原件", sources=cited)
        return ClauseProof(outcomes=(Undetermined(gap=gap),), scope=scope)
    with open_carrier_workbook(doc, doc_type=PpapDocumentType.DPVR) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="试验报告印章检查", preferred_quotes=quotes.rule)
        found = Findings(carrier, rule_text, quotes)
        sheets, scope = select_dpvr_sheets(carrier)
        if not sheets:
            found.defect("sheet", "须有试验报告工作表", "未找到试验报告工作表（名称或表头均不符）", *scope.searched_sources, kind="sheet")
            return found.finish("")
        from documents.images.detectors import detect_seal

        failures: list[tuple[Worksheet, str]] = []
        examined = 0
        for sheet in sheets:
            for picture in sheet_pictures(sheet):
                data = _image_data(picture.image)
                if data is None:
                    continue
                examined += 1
                try:
                    present = detect_seal("data:image/jpeg;base64," + base64.b64encode(data).decode("ascii"))
                except Exception as exc:
                    failures.append((sheet, type(exc).__name__))
                    continue
                if present:
                    found.checked = 1
                    found.witness(picture_source(carrier, sheet, picture))
                    return found.finish(f"工作表“{sheet.title}”检测到印章。")
        for sheet, reason in failures:
            found.gap(f"{sheet.title}!seal", f"工作表“{sheet.title}”的图片", f"图片未能完成印章识别（{reason}），尚不能确认是否有印章", (SheetView(carrier, sheet).head(),))
        if not failures:
            found.defect("seal", "文件中须包含印章", f"已检查{len(sheets)}个试验报告工作表中的{examined}张图片，未检测到印章", *(SheetView(carrier, sheet).head() for sheet in sheets[:5]))
        return found.finish("")


def n07_5(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    quotes = QUOTES["N07:5"]
    phase_roles = tuple(role for _, role in DPVR_PHASES)
    with open_carrier_workbook(doc, doc_type=PpapDocumentType.DPVR) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="试验阶段图片检查", preferred_quotes=quotes.rule)
        found = Findings(carrier, rule_text, quotes)
        sheets, scope = select_dpvr_sheets(carrier)
        if not sheets:
            found.defect("sheet", "须有试验报告工作表", "未找到试验报告工作表（名称或表头均不符）", *scope.searched_sources, kind="sheet")
            return found.finish("")
        columns = {role: DPVR_COLUMNS[role] for role in ("序号", *phase_roles)}
        for sheet in sheets:
            table = read_table(carrier, sheet, columns, ("序号",), stop_tokens=_DPVR_STOP)
            if table_problem(found, table, DPVR_SPEC):
                continue
            title = sheet.title
            if not table.rows:
                found.defect(f"{title}!rows", f"工作表“{title}”须有试验项", f"工作表“{title}”中没有“序号”为数字的试验项", table.search or SheetView(carrier, sheet).head(), kind="rows")
                continue
            found.checked += 1
            pictures = sheet_pictures(sheet)
            unplaced = sum(1 for picture in pictures if picture.box is None)
            row_min = min(row.row_index for row in table.rows)
            row_max = max(sheet.max_row or 1, max(row.row_index for row in table.rows))
            missing: list[str] = []
            for phase, role in DPVR_PHASES:
                column = table.columns.get(role)
                hits = pictures_in(pictures, row_min=row_min, row_max=row_max, col_min=column, col_max=column) if column is not None else []
                if hits:
                    found.witness(picture_source(carrier, sheet, hits[0]))
                    if role in table.headers:
                        found.witness(table.headers[role])
                else:
                    missing.append(phase)
            if not missing:
                continue
            names = "、".join(f"试验{phase}" for phase in missing)
            where = tuple(table.headers[role] for phase, role in DPVR_PHASES if phase in missing and role in table.headers) or (table.search or SheetView(carrier, sheet).head(),)
            if unplaced:
                found.gap(f"{title}!pictures", f"工作表“{title}”的试验阶段图片", f"缺少{names}阶段图片，且有{unplaced}张图片无法定位到单元格，不能确认试验阶段图片", where)
            else:
                found.defect(f"{title}!pictures", f"工作表“{title}”须有试验前、试验中、试验后的图片", f"工作表“{title}”缺少{names}阶段图片（该阶段图片列下没有图片）", *where)
        return found.finish("各试验报告工作表均有试验前、试验中、试验后的图片。")


def _sample_check(found: Findings, table: TableRead, row: DetailRow) -> None:
    role = "试验样本描述" if "试验样本描述" in table.columns else "数量"
    fact = found.fact(table, row, role)
    if fact is None:
        return
    base, label = f"{table.sheet.title}!R{row.row_index}!{role}", f"{row_tag(row)}“{role}”"
    tokens = (*_BLANK_PLACEHOLDERS, *DPVR_SAMPLE_LABELS)
    if is_blank_token(fact.raw, blank_tokens=tokens):
        found.blank(base, label, fact.source, tokens=tokens)
        return
    value = "".join(text_of(fact.raw).split())
    if any(hint in value for hint in DPVR_PROSE_HINTS) and not re.search(r"\d", value):
        found.defect(base, f"“{role}”须填写样品数量", f"{label}为“{value}”，是说明文字而不是数量", fact.source)


def _has_sample_column(found: Findings, table: TableRead) -> bool:
    if "试验样本描述" in table.columns or "数量" in table.columns:
        return True
    title = table.sheet.title
    found.defect(
        f"{title}!sample",
        f"工作表“{title}”须有样品数量或样本数量列",
        f"工作表“{title}”表头中没有“样品数量”“样本数量”“样品数”“样本数”“试验样本描述”或“数量”列",
        table.search or SheetView(found.carrier, table.sheet).head(),
        kind="column",
    )
    return False


def n07_6(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    return run_table(
        doc,
        rule_text,
        DPVR_SPEC,
        QUOTES["N07:6"],
        ("序号",),
        _sample_check,
        summary="各试验项的样品数量或样本数量均已填写。",
        each_sheet_needs_rows=True,
        optional=("试验样本描述", "数量"),
        sheet_check=_has_sample_column,
    )


# ── N11 检具验收报告 ───────────────────────────────────────────────────────────────────────────────

FIXTURE_REPORT_FIELDS: dict[str, tuple[str, ...]] = {
    "零件号": ("零件号",),
    "零件名": ("零件名",),
    "G.D&T图号": ("G.D&T图号",),
    "产品图纸更改级别": ("产品图纸更改级别",),
    "总成号": ("总成号",),
    "年型": ("年型",),
    "设计方": ("设计方",),
    "制造方": ("制造方",),
    "检具号": ("检具号",),
    "三坐标检测机构": ("三坐标检测机构",),
}
FIXTURE_RESPONSIBLE_LABELS = ("检具认可负责人", "检具认可负责人：Verified by TPM", "Verified by TPM")
FIXTURE_DATE_LABELS = ("日期 Date:", "日期Date", "日期")
FIXTURE_ATTACHMENT_LABELS = ("1.所附文件Attachment", "所附文件Attachment", "所附文件")
FIXTURE_CONCLUSION_LABELS = ("2.结论Conclusion", "结论Conclusion", "2.结论")
FIXTURE_STATUS_WORDS = ("状态", "结果", "结论", "status")
FIXTURE_STOP_WORDS = ("备注", "remark", "2.结论", "结论", "conclusion")
FIXTURE_LIST_ROLES = ("序号", "零件号", "零件名称", "检具号", "检具名称", "检具数量")
FIXTURE_LIST_FILLED = ("零件号", "零件名称", "检具号", "检具名称", "检具数量")
FIXTURE_LIST_COLUMNS: dict[str, ColumnBindSpec] = {
    "序号": ColumnBindSpec(("序号", "no.")),
    "零件号": ColumnBindSpec(("零件号", "part#")),
    "零件名称": ColumnBindSpec(("零件名称", "partname")),
    "检具号": ColumnBindSpec(("检具号", "tool#")),
    "检具名称": ColumnBindSpec(("检具名称",)),
    "检具数量": ColumnBindSpec(("检具数量",)),
    "备注": ColumnBindSpec(("备注", "remark")),
}
FIXTURE_NEGATIVE = ("不合格", "未完成", "非完成")
FIXTURE_SELECTED = ("√", "✔", "☑", "✅")
FIXTURE_RESPONSIBLE_NAME = re.compile(r"检具(?:认可)?负责人\s*[:：]?\s*([^\s_,，。;；:：]{2,40})", re.IGNORECASE)
FIXTURE_NAME_PLACEHOLDERS = frozenset({"负责人", "姓名", "签名", "name", "none", "nan"})
FIXTURE_CONCLUSION_BOILERPLATE = re.compile(r"[（）()]+|认可状态及后续是否有行动措施")
FIXTURE_MODEL_CODE = re.compile(r"[A-Za-z]{1,5}\d{1,4}项目检具清单")
FIXTURE_FACTS = {
    "fixture_list_present": "原件中是否存在检具清单的实际表格，不以目录或附件名称代替。",
    "fixture_report_present": "原件中是否存在检具认可报告的实际表格，不以目录或附件名称代替。",
    "fixture_numbered_cells_filled": (
        "检具清单及认可报告中，全部有序号的行，除备注列外的必填单元格是否都有可见内容。"
        "斜杠/、NA、N/A是占位空值；零件号、字母数字连字符、姓名和日期是内容。不检查无序号的空白预留行。"
        "只有所有相关表格完整可读才能返回true，明确空格可返回false，模糊或范围不全返回null。"
    ),
    "fixture_attachments_present": "检具认可报告内是否存在实际的所附文件/附件状态勾选区域。",
    "fixture_attachment_choices_readable": "所附文件区域全部适用附件的状态选项是否清楚且能唯一确定实际选择；未选择、模糊或多选冲突返回null。",
    "fixture_negative_attachment_selected": "所附文件中是否有实际勾选不合格或未完成；不能用未勾选的选项印刷文字代替。只有全部附件状态完整可读才能确认false。",
    "fixture_conclusion_present": "对应附件状态的结论区域是否填写了可见内容；完整可见但空白为false，不可读为null。",
}


def _select_none(carrier: CarrierWorkbook) -> tuple[tuple[Worksheet, ...], ReadScope]:
    return (), carrier.select_sheets()[1]


FIXTURE_LIST_SPEC = TableSpec(PpapDocumentType.CHECKING_FIXTURE_APPROVAL_REPORT, "检具清单", _select_none, FIXTURE_LIST_COLUMNS, (), "检具清单")


@dataclass(frozen=True)
class FixtureSheets:
    lists: tuple[Worksheet, ...]
    reports: tuple[Worksheet, ...]
    scope: ReadScope


def _mentions(ws: Worksheet, word: str, *, max_rows: int, max_cols: int) -> bool:
    key = squash(word)
    return any(
        key in squash(value)
        for values in ws.iter_rows(min_row=1, max_row=min(ws.max_row or 1, max_rows), max_col=min(ws.max_column or 1, max_cols), values_only=True)
        for value in values
        if value is not None
    )


def fixture_sheets(carrier: CarrierWorkbook) -> FixtureSheets:
    """Fixture list and approval report by sheet name (a name containing “指南” never counts); only when no sheet is named so, by table header."""
    assert carrier.workbook is not None
    scope = carrier.select_sheets()[1]
    usable = [sheet for sheet in carrier.workbook.worksheets if "指南" not in squash(sheet.title)]
    lists = [sheet for sheet in usable if "检具清单" in squash(sheet.title)]
    reports = [sheet for sheet in usable if "检具认可报告" in squash(sheet.title)]
    if not lists and not reports:
        reports = [sheet for sheet in usable if _mentions(sheet, "所附文件", max_rows=80, max_cols=12)]
        lists = [sheet for sheet in usable if header_row_groups(sheet, (("序号",), ("零件号",)), max_rows=20, max_cols=30) >= 2]
    return FixtureSheets(tuple(lists), tuple(reports), scope)


def _unique_sheet(found: Findings, sheets: tuple[Worksheet, ...], scope: ReadScope, name: str) -> Worksheet | None:
    if not sheets:
        found.defect(f"sheet!{name}", f"须有{name}", f"未找到{name}（按工作表名称或表头均未识别）", *scope.searched_sources, kind="sheet")
        return None
    if len(sheets) > 1:
        titles = "、".join(f"“{sheet.title}”" for sheet in sheets)
        found.defect(f"sheet!{name}", f"{name}只能有一张工作表", f"识别到多张{name}工作表：{titles}", *(SheetView(found.carrier, sheet).head() for sheet in sheets[:5]), kind="sheet")
        return None
    return sheets[0]


@dataclass(frozen=True)
class Attachment:
    item: Cell
    status: Cell | None


def read_attachments(view: SheetView) -> tuple[Cell | None, list[Attachment]]:
    """The “所附文件” heading and each listed file with its status cell (the status column, else the cell right of the item)."""
    heads = find_labels(view, FIXTURE_ATTACHMENT_LABELS, max_rows=80, max_cols=12, startswith=("1.所附文件", "所附文件"))
    if not heads:
        return None, []
    head = heads[0]
    last_row = view.span(head.row, head.col)[2]
    words = tuple(squash(word) for word in FIXTURE_STATUS_WORDS)
    status_col: int | None = None
    for col in range(head.col + 1, min(view.max_col, 12) + 1):
        key = squash(view.text(head.row, col))
        if key and key.startswith(words):
            status_col = col
            break
    stops = tuple(squash(word) for word in FIXTURE_STOP_WORDS)
    items: list[Attachment] = []
    blank_streak = 0
    for row in range(last_row + 1, view.max_row + 1):
        texts = [squash(view.text(row, col)) for col in range(1, min(view.max_col, 12) + 1)]
        if any(text.startswith(stops) for text in texts if text):
            break
        item = view.cell(row, head.col)
        if item.blank:
            blank_streak += 1
            if blank_streak >= 6:
                break
            continue
        blank_streak = 0
        if squash(item.text) == "所附文件":
            continue
        if status_col is not None:
            status: Cell | None = view.cell(row, status_col)
        else:
            next_col = view.span(item.row, item.col)[3] + 1
            status = view.cell(row, next_col) if next_col <= view.max_col else None
        items.append(Attachment(item, status))
    return head, items


def read_conclusion(view: SheetView) -> tuple[Cell | None, list[Cell], str]:
    """The “结论” heading, the cells that can carry its text (right, below, below-right), and their text without template prompts."""
    labels = find_labels(view, FIXTURE_CONCLUSION_LABELS, max_rows=80, max_cols=12, startswith=("2.结论", "结论Conclusion"))
    if not labels:
        return None, [], ""
    label = labels[0]
    _, first_col, last_row, last_col = view.span(label.row, label.col)
    candidates: list[Cell] = []
    right = first_right(view, label, 6)
    if right is not None:
        candidates.append(right)
    if last_row + 1 <= view.max_row:
        candidates.append(view.cell(last_row + 1, first_col))
        if last_col + 1 <= view.max_col:
            candidates.append(view.cell(last_row + 1, last_col + 1))
    merged = "".join("".join(cell.text.split()) for cell in candidates if not cell.blank)
    return label, [cell for cell in candidates if not cell.blank], FIXTURE_CONCLUSION_BOILERPLATE.sub("", merged).strip()


def _status_negative_checked(text: str) -> bool:
    lowered = text.lower()
    return any(word in lowered for word in FIXTURE_NEGATIVE) and any(mark in lowered for mark in FIXTURE_SELECTED)


def _fixture_issue(carrier: CarrierWorkbook, rule_text: str, quotes: Quotes) -> ClauseProof:
    return issue_proof(carrier, rule_text=rule_text, requirement="检具验收报告表格读取", preferred_quotes=quotes.rule)


def _check_report_fields(found: Findings, view: SheetView) -> None:
    for role, aliases in FIXTURE_REPORT_FIELDS.items():
        _check_field(found, view, role, aliases)
    labels = find_labels(view, FIXTURE_RESPONSIBLE_LABELS, max_rows=80, max_cols=12)
    if labels:
        _check_field(found, view, "检具认可负责人", FIXTURE_RESPONSIBLE_LABELS)
    else:
        narrative = next((cell for cell in view.anchors(max_rows=80, max_cols=12) if "技术中心检具负责人" in squash(cell.text)), None)
        match = FIXTURE_RESPONSIBLE_NAME.search(narrative.text) if narrative is not None else None
        if narrative is not None:
            found.witness(narrative.source)
        if match is None or match.group(1).strip().lower() in FIXTURE_NAME_PLACEHOLDERS:
            where = narrative.source if narrative is not None else view.head(80, 12)
            found.defect("report!检具认可负责人", "检具认可负责人字段或核查叙述须写出负责人姓名", "检具认可报告中没有“检具认可负责人”字段，“技术中心检具负责人”说明文字中也没有写出负责人姓名", where)
    _check_field(found, view, "日期", FIXTURE_DATE_LABELS)


def _check_field(found: Findings, view: SheetView, role: str, aliases: Sequence[str]) -> None:
    base = f"report!{role}"
    labels = find_labels(view, aliases, max_rows=80, max_cols=12)
    if not labels:
        found.defect(base, f"检具认可报告须有“{role}”字段", f"检具认可报告中找不到“{role}”字段", view.head(80, 12))
        return
    label = labels[0]
    value = first_right(view, label, 8)
    if value is not None and value.unread:
        found.gap(base, f"“{role}”字段", value.unread, (value.source,))
        return
    found.checked += 1
    if value is None:
        found.blank(base, f"“{role}”", label.source, observation=f"检具认可报告的“{role}”字段右侧8格内没有内容")
    else:
        found.witness(label.source, value.source)


def _check_attachment_states(found: Findings, items: Sequence[Attachment]) -> None:
    for entry in items:
        name = "".join(entry.item.text.split())
        base = f"report!attachment!{entry.item.row}"
        if entry.status is None or entry.status.blank:
            source = entry.status.source if entry.status is not None else entry.item.source
            found.blank(base, f"所附文件“{name}”的状态", source, observation=f"所附文件“{name}”的状态为空")
        elif entry.status.unread:
            found.gap(base, f"所附文件“{name}”的状态", entry.status.unread, (entry.status.source,))
        else:
            found.witness(entry.status.source)


def _check_fixture_list(found: Findings, carrier: CarrierWorkbook, sheet: Worksheet) -> None:
    columns = {role: FIXTURE_LIST_COLUMNS[role] for role in (*FIXTURE_LIST_ROLES, "备注")}
    table = read_table(carrier, sheet, columns, FIXTURE_LIST_ROLES, header_max_row=20, max_cols=30, anchor_columns=("序号",), row_filter=None, inherit_merged=False)
    if table_problem(found, table, FIXTURE_LIST_SPEC):
        return
    if not table.rows:
        found.defect(f"{sheet.title}!rows", "检具清单须有“序号”有内容的行", f"检具清单“{sheet.title}”中没有任何“序号”有内容的行", table.search or SheetView(carrier, sheet).head(), kind="rows")
        return
    check = filled_check(FIXTURE_LIST_FILLED, tokens=())
    for row in table.rows:
        found.checked += 1
        check(found, table, row)
    found.witness(*(table.headers[role] for role in FIXTURE_LIST_ROLES if role in table.headers))


def n11_1(doc: Original, batch: GroupContextInput, rule_text: str) -> ClauseProof | PreparedProof:
    quotes = QUOTES["N11:1"]
    with ExitStack() as stack:
        carrier = _open_fixture(stack, doc)
        if carrier is None or carrier.issue is not None:
            return fixture_visual(doc, batch, rule_text, attachments=False)
        found = Findings(carrier, rule_text, quotes)
        sel = fixture_sheets(carrier)
        list_sheet = _unique_sheet(found, sel.lists, sel.scope, "检具清单")
        report_sheet = _unique_sheet(found, sel.reports, sel.scope, "检具认可报告")
        if report_sheet is not None:
            view = SheetView(carrier, report_sheet)
            _check_report_fields(found, view)
            head, items = read_attachments(view)
            if head is None or not items:
                found.defect("report!attachments", "检具认可报告的“所附文件”区域须列有文件", "“所附文件”区域找不到或没有任何文件", head.source if head is not None else view.head(80, 12))
            else:
                _check_attachment_states(found, items)
            label, cells, conclusion = read_conclusion(view)
            if label is None:
                found.defect("report!结论", "检具认可报告须有“结论”内容", "检具认可报告中找不到“结论”字段", view.head(80, 12))
            elif not conclusion or conclusion.lower() in {"na", "n/a", "none", "nan"}:
                found.defect("report!结论", "“结论”内容不得为空", "检具认可结论为空（只有“NA”或模板提示不算填写）", label.source, *(cell.source for cell in cells))
            else:
                found.witness(label.source, *(cell.source for cell in cells))
        if list_sheet is not None:
            _check_fixture_list(found, carrier, list_sheet)
        return found.finish("检具认可报告的各字段、所附文件状态和结论，以及检具清单的各序号行均已填写。")


def n11_2(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    quotes = QUOTES["N11:2"]
    with open_carrier_workbook(doc, doc_type=PpapDocumentType.CHECKING_FIXTURE_APPROVAL_REPORT) as carrier:
        if carrier.issue is not None:
            return _fixture_issue(carrier, rule_text, quotes)
        found = Findings(carrier, rule_text, quotes)
        sel = fixture_sheets(carrier)
        sheet = _unique_sheet(found, sel.lists, sel.scope, "检具清单")
        if sheet is None:
            return found.finish("")
        view = SheetView(carrier, sheet)
        title = next((cell for cell in view.anchors(max_rows=12, max_cols=12) if "项目检具清单" in squash(cell.text)), None)
        if title is None:
            found.defect("title", "检具清单须有含“项目检具清单”的标题", "检具清单左上部（前12行、前12列）找不到含“项目检具清单”的标题", view.head(12, 12), kind="sheet")
            return found.finish("")
        found.checked = 1
        found.witness(title.source)
        row_text = "".join(squash(view.text(title.row, col)) for col in range(1, min(view.max_col, 24) + 1))
        if not FIXTURE_MODEL_CODE.search(squash(title.text)) and not FIXTURE_MODEL_CODE.search(row_text):
            found.defect("title", "“项目检具清单”之前须是车型代号（如“W04”）", f"标题“{title.text.strip()}”中“项目检具清单”之前不是车型代号（1至5个英文字母加1至4位数字）", title.source)
        return found.finish("检具清单标题“项目检具清单”之前是车型代号。")


def n11_3(doc: Original, batch: GroupContextInput, rule_text: str) -> ClauseProof | PreparedProof:
    quotes = QUOTES["N11:3"]
    with ExitStack() as stack:
        carrier = _open_fixture(stack, doc)
        if carrier is None or carrier.issue is not None:
            return fixture_visual(doc, batch, rule_text, attachments=True)
        found = Findings(carrier, rule_text, quotes)
        sel = fixture_sheets(carrier)
        report_sheet = _unique_sheet(found, sel.reports, sel.scope, "检具认可报告")
        if report_sheet is None:
            return found.finish("")
        view = SheetView(carrier, report_sheet)
        head, items = read_attachments(view)
        if head is None or not items:
            found.defect("report!attachments", "检具认可报告的“所附文件”区域须列有文件", "“所附文件”区域找不到或没有任何文件", head.source if head is not None else view.head(80, 12), kind="rows")
            return found.finish("")
        found.checked = len(items)
        failing: list[Attachment] = []
        for entry in items:
            if entry.status is None:
                continue
            if entry.status.unread:
                found.gap(f"report!attachment!{entry.item.row}", f"所附文件“{entry.item.text.strip()}”的状态", entry.status.unread, (entry.status.source,))
            elif _status_negative_checked(entry.status.text):
                failing.append(entry)
        found.witness(head.source, *(entry.item.source for entry in items[:5]))
        if not failing:
            return found.finish("所附文件中没有勾选“不合格”或“未完成”的文件。")
        label, cells, conclusion = read_conclusion(view)
        evidence = [*(entry.status.source for entry in failing if entry.status is not None), *([label.source] if label is not None else []), *(cell.source for cell in cells)]
        if label is None or not conclusion:
            first = failing[0]
            found.defect(
                "report!结论",
                "所附文件勾选“不合格”或“未完成”时，“结论”内容不得为空",
                f"所附文件“{first.item.text.strip()}”勾选了不合格或未完成，但“结论”区域没有内容",
                *evidence,
            )
        else:
            found.witness(*evidence)
        return found.finish("所附文件勾选“不合格”或“未完成”的，“结论”区域均有内容。")


def _open_fixture(stack: ExitStack, doc: Original) -> CarrierWorkbook | None:
    """The workbook of an Excel original or a confirmed PDF conversion; a PDF whose conversion failed is read visually instead."""
    try:
        return stack.enter_context(open_carrier_workbook(doc, doc_type=PpapDocumentType.CHECKING_FIXTURE_APPROVAL_REPORT))
    except UnreadableOriginal:
        if doc.path.suffix.lower() == ".pdf":
            return None
        raise


def fixture_visual(doc: Original, batch: GroupContextInput, rule_text: str, *, attachments: bool) -> ClauseProof | PreparedProof:
    """PDF fallback: fixed predicates over located visual observations of every original page, never a model verdict."""
    import fitz

    from audit.clauses import quote_clause
    from audit.tools.visual import VisualReadError, observe

    quotes = QUOTES["N11:3" if attachments else "N11:1"]
    version = doc.file_version_id
    try:
        with fitz.open(doc.path) as document:
            pages = len(document)
            native_complete = bool(pages) and all(not page.get_image_info() and not page.get_drawings() and not list(page.annots() or ()) and not list(page.widgets() or ()) for page in document)
            text = "\n".join(page.get_text() for page in document)
    except Exception as exc:
        raise UnreadableOriginal("原件读取失败，尚未取得业务结论。", None) from exc
    if not pages:
        gap = UnreadGap(point_id="fixture-pages", scope_label="原件页面", reason="原件没有可读取的页面")
        return ClauseProof(outcomes=(Undetermined(gap=gap),))
    page_sources = tuple(EvidenceSource(file_version_id=version, kind="structure", locator=PdfPage(page=number), excerpt="") for number in range(1, min(pages, 10) + 1))
    whole = ReadScope(total=pages, checked=pages)
    quote = quote_clause(rule_text, *quotes.rule)

    def prepared(outcome: PointOutcome, sources: Sequence[EvidenceSource]) -> ClauseProof | PreparedProof:
        proof = ClauseProof(outcomes=(outcome,), scope=whole)
        kinds = {source.kind for source in proof.cited_sources()}
        used: Any = "both" if len(kinds) == 2 else next(iter(kinds), "none")
        evidence = AuditEvidence(required="structure_or_visual", used=used, source_format="pdf", prepared_format="pdf", sources=proof.cited_sources())
        return PreparedProof(proof=proof, evidence=evidence)

    def defect(point: str, requirement: str, observation: str, sources: Sequence[EvidenceSource]) -> ClauseProof | PreparedProof:
        scope_defect = ScopeDefect(point_id=point, requirement=requirement, observation=observation, rule_quote=quote, scope=whole, sources=tuple(sources[:20]) or page_sources)
        return prepared(Violated(defect=scope_defect), sources)

    def unknown(reason: str, sources: Sequence[EvidenceSource]) -> ClauseProof | PreparedProof:
        gap = UnreadGap(point_id="fixture-visual", scope_label="检具验收报告的图形事实", reason=reason, sources=tuple(sources[:20]))
        return prepared(Undetermined(gap=gap), sources)

    if native_complete:
        required = ("检具认可报告", "所附文件") if attachments else ("检具清单", "检具认可报告")
        missing = [title for title in required if title not in text]
        if missing:
            return defect("fixture-sections", "检具验收报告须包含" + "、".join(required), "缺少必要部分: " + "、".join(missing), page_sources)
    item = batch.by_audit_id.get(version) or AuditInput(audit_id=version, file_url=str(doc.path))
    try:
        reading = observe(item, FIXTURE_FACTS, operation="fixture_original_facts")
    except VisualReadError as exc:
        status = getattr(exc.cause, "status", None)
        if str(status) == "UNABLE" or type(exc.cause).__name__ == "VisualFactsUnavailable":
            return unknown("相关原件图形事实尚不能确认，请核对原件。", exc.sources)
        raise UnreadableOriginal("原件图形读取发生技术错误，未作业务判断。", None) from exc
    facts = reading.values
    sources = reading.sources
    if reading.unavailable_reason is not None:
        return unknown(reading.unavailable_reason, sources)
    if not attachments:
        values = [facts.get(key) for key in ("fixture_list_present", "fixture_report_present", "fixture_numbered_cells_filled")]
        if False in values:
            return defect("fixture-complete", "检具清单及认可报告须有所需表格，且编号行的非备注字段均已填写", "原件明确缺少所需表格或编号行的非备注字段未填写", sources)
        if all(value is True for value in values) and sources:
            return prepared(Met(witnesses=tuple(sources[:20]), summary="检具清单及认可报告所需内容已填写"), sources)
        return unknown("无法完整确认检具表格及编号行的填写情况。", sources)
    report, section = facts.get("fixture_report_present"), facts.get("fixture_attachments_present")
    readable = facts.get("fixture_attachment_choices_readable")
    negative, conclusion = facts.get("fixture_negative_attachment_selected"), facts.get("fixture_conclusion_present")
    if report is False or section is False:
        return defect("fixture-attachments", "检具认可报告须有“所附文件”区域", "原件明确缺少检具认可报告或所附文件区域", sources)
    if negative is True and conclusion is False:
        return defect("fixture-conclusion", "所附文件勾选“不合格”或“未完成”时，“结论”须有内容", "附件勾选了不合格或未完成，但对应结论未填写", sources)
    if report is True and section is True and readable is True and (negative is False or (negative is True and conclusion is True)) and sources:
        return prepared(Met(witnesses=tuple(sources[:20]), summary="附件状态与对应结论满足条款"), sources)
    return unknown("无法完整确认附件实际勾选及对应结论。", sources)


# ── N12 模具验收报告 ───────────────────────────────────────────────────────────────────────────────

TOOLING_NAMES = ("模具验收报告", "模具验收文件")
TOOLING_ANCHORS = ("工艺类型", "一级分总成零件名称", "模具制造供应商", "模具存放地点")
TOOLING_COLUMNS: dict[str, tuple[str, ...]] = {
    "工艺类型": ("工艺类型",),
    "一级分总成零件名称": ("一级分总成零件名称",),
    "分总成组件或分序模具名称": ("分总成组件或分序模具名称",),
    "模具制造供应商": ("模具制造供应商",),
    "模具存放地点": ("模具存放地点",),
    "零件质量评估": ("零件质量评估",),
    "模具分供方及实物VS 数据&标准验收": ("模具分供方及实物VS 数据&标准验收", "模具分供方及实物VS数据&标准验收"),
    "模具量产性能评估": ("模具量产性能评估",),
    "模具维保评估": ("模具维保评估",),
    "零件外观符合要求": ("零件外观符合要求",),
    "零件尺寸符合要求": ("零件尺寸符合要求",),
    "零件性能符合要求": ("零件性能符合要求",),
    "模具分供方是否符合IR报告要求": ("模具分供方是否符合IR报告要求",),
    "模具实物符合设计数据": ("模具实物符合设计数据",),
    "模具是否存在重大加工缺陷如违规烧焊等": ("模具是否存在重大加工缺陷如违规烧焊等",),
    "实物钢材选型符合模具标准": ("实物钢材选型符合模具标准",),
    "实物标准件(包含注塑模具热流道，冲压模具氮气弹簧等)符合模具标准": ("实物标准件(包含注塑模具热流道，冲压模具氮气弹簧等)符合模具标准", "实物标准件符合模具标准"),
    "模具生产节拍符合IR要求": ("模具生产节拍符合IR要求",),
    "模具生产良率符合IR要求": ("模具生产良率符合IR要求",),
    "模具性能符合要求生产平顺无异常": ("模具性能符合要求，生产平顺无异常", "模具性能符合要求生产平顺无异常"),
    "模具总体产能符合IR要求": ("模具总体产能符合IR要求",),
    "模具维保手册齐全": ("模具维保手册齐全",),
    "模具数据保存完整": ("模具数据保存完整",),
    "模具备件准备充分": ("模具备件准备充分",),
    "模具设计尺寸": ("模具设计尺寸",),
    "实物照片": ("实物照片",),
    "实物确认": ("实物确认(有/无)", "实物确认"),
}
TOOLING_GROUPS = ("零件质量评估", "模具分供方及实物VS 数据&标准验收", "模具量产性能评估", "模具维保评估")
TOOLING_FILLED = (
    "一级分总成零件名称",
    "分总成组件或分序模具名称",
    "模具制造供应商",
    "模具存放地点",
    "零件外观符合要求",
    "零件尺寸符合要求",
    "零件性能符合要求",
    "模具分供方是否符合IR报告要求",
    "模具实物符合设计数据",
    "模具是否存在重大加工缺陷如违规烧焊等",
    "实物钢材选型符合模具标准",
    "实物标准件(包含注塑模具热流道，冲压模具氮气弹簧等)符合模具标准",
    "模具生产节拍符合IR要求",
    "模具生产良率符合IR要求",
    "模具性能符合要求生产平顺无异常",
    "模具总体产能符合IR要求",
    "模具维保手册齐全",
    "模具数据保存完整",
    "模具备件准备充分",
)
TOOLING_REQUIRED = ("工艺类型", *TOOLING_FILLED[:4], *TOOLING_GROUPS, *TOOLING_FILLED[4:])
TOOLING_DIMENSION = re.compile(r"\d+(\.\d+)?×\d+(\.\d+)?×\d+(\.\d+)?")
TOOLING_CONFIRM = ("有", "无")
TOOLING_BLANK_STREAK = 6


def select_tooling_sheets(carrier: CarrierWorkbook) -> tuple[tuple[Worksheet, ...], ReadScope]:
    """Visible sheets named “模具验收报告”或“模具验收文件” (not “变更”); only when none is, those with a “工艺类型” header."""
    assert carrier.workbook is not None
    scope = carrier.select_sheets()[1]
    usable = [sheet for sheet in carrier.workbook.worksheets if sheet.sheet_state == "visible" and "变更" not in sheet.title]
    names = {squash(name) for name in TOOLING_NAMES}
    named = [sheet for sheet in usable if squash(sheet.title) in names]
    if named:
        return tuple(named), scope
    return tuple(sheet for sheet in usable if _mentions_exactly(sheet, "工艺类型")), scope


def _mentions_exactly(ws: Worksheet, word: str, *, max_rows: int = 120, max_cols: int = 80) -> bool:
    key = squash(word)
    return any(
        squash(value) == key
        for values in ws.iter_rows(min_row=1, max_row=min(ws.max_row or 1, max_rows), max_col=min(ws.max_column or 1, max_cols), values_only=True)
        for value in values
        if value is not None
    )


@dataclass
class ToolingLayout:
    """Where each wanted header sits and the first data row beneath all of them."""

    view: SheetView
    header: dict[str, Cell] = field(default_factory=dict)
    missing: tuple[str, ...] = ()

    def col(self, role: str) -> int:
        return self.header[role].col

    def start_row(self, roles: Sequence[str]) -> int:
        return max(self.view.span(self.header[role].row, self.header[role].col)[2] + 1 for role in roles)


def tooling_layout(view: SheetView, roles: Sequence[str]) -> ToolingLayout:
    """Header row = the row (with the row below it) carrying most of the anchor headers; each role is matched within those two rows."""
    anchors = [squash(word) for word in TOOLING_ANCHORS]
    by_row: dict[int, list[Cell]] = {}
    for cell in view.anchors(max_rows=121, max_cols=80):
        by_row.setdefault(cell.row, []).append(cell)
    best: tuple[int, int] | None = None
    for row in range(1, min(view.max_row, 120) + 1):
        own = [squash(cell.text) for cell in by_row.get(row, ())]
        if not any(key in text for key in anchors for text in own):
            continue
        texts = [*own, *(squash(cell.text) for cell in by_row.get(row + 1, ()))]
        hits = sum(1 for key in anchors if any(key in text for text in texts))
        if hits >= 2 and (best is None or hits > best[0]):
            best = (hits, row)
    layout = ToolingLayout(view)
    if best is None:
        layout.missing = tuple(roles)
        return layout
    header_row = best[1]
    band = [*by_row.get(header_row, ()), *by_row.get(header_row + 1, ())]
    missing: list[str] = []
    for role in roles:
        keys = [squash(alias) for alias in TOOLING_COLUMNS[role]]
        hit = next((cell for cell in band if squash(cell.text) in keys), None) or next((cell for cell in band if any(len(key) >= 4 and key in squash(cell.text) for key in keys)), None)
        if hit is None:
            missing.append(role)
        else:
            layout.header[role] = hit
    layout.missing = tuple(missing)
    return layout


def tooling_rows(layout: ToolingLayout, process_col: int, start_row: int, last_col: int) -> Iterator[int]:
    """Rows whose “工艺类型” (read through its merged range) has content, from the header down; stop at a blank one or a “编制” row."""
    view = layout.view
    seen = False
    for row in range(start_row, view.max_row + 1):
        if any(squash(view.text(row, col)).startswith("编制") for col in range(1, min(view.max_col, last_col) + 1)):
            break
        process = "".join(view.text(row, process_col).split())
        if not process:
            if seen:
                break
            continue
        seen = True
        if "请填写" in process:
            continue
        yield row


def run_tooling(
    doc: Original,
    rule_text: str,
    quotes: Quotes,
    roles: Sequence[str],
    visit: Callable[[Findings, ToolingLayout, int], None],
    *,
    summary: str,
) -> ClauseProof | PreparedProof:
    """Visit every “工艺类型” row of every tooling sheet; a sheet without the wanted columns or without such a row is a defect."""
    with open_carrier_workbook(doc, doc_type=PpapDocumentType.TOOLING_APPROVAL_REPORT) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="模具验收报告表格读取", preferred_quotes=quotes.rule)
        found = Findings(carrier, rule_text, quotes)
        sheets, scope = select_tooling_sheets(carrier)
        if not sheets:
            found.defect("sheet", "须有模具验收报告工作表", "未找到模具验收报告工作表（名称或表头均不符）", *scope.searched_sources, kind="sheet")
            return found.finish(summary)
        for sheet in sheets:
            view = SheetView(carrier, sheet)
            layout = tooling_layout(view, roles)
            title = sheet.title
            if layout.missing:
                found.defect(
                    f"{title}!columns", f"模具验收报告须含{'、'.join(f'“{role}”' for role in roles[:3])}等列", f"工作表“{title}”未找到列：{'、'.join(layout.missing)}", view.head(60, 40), kind="column"
                )
                continue
            last_col = max(layout.col(role) for role in roles)
            rows = list(tooling_rows(layout, layout.col("工艺类型"), layout.start_row(roles), last_col))
            if not rows:
                found.defect(f"{title}!rows", f"工作表“{title}”须有“工艺类型”有内容的数据行", f"工作表“{title}”未找到任何有效的工艺类型数据行", view.head(60, 40), kind="rows")
                continue
            found.witness(*(layout.header[role].source for role in roles[:6]))
            for row in rows:
                found.checked += 1
                visit(found, layout, row)
        return found.finish(summary)


def _filled_cells(roles: Sequence[str]) -> Callable[[Findings, ToolingLayout, int], None]:
    def visit(found: Findings, layout: ToolingLayout, row: int) -> None:
        view = layout.view
        process = view.cell(row, layout.col("工艺类型"))
        found.witness(process.source)
        for role in roles:
            cell = view.cell(row, layout.col(role))
            base = f"{view.ws.title}!R{row}!{role}"
            label = f"工艺类型“{process.text.strip()}”（第{row}行）“{role}”"
            if cell.unread:
                found.gap(base, label, cell.unread, (cell.source,))
            elif cell.blank:
                found.blank(base, label, cell.source)

    return visit


def n12_2(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    return run_tooling(doc, rule_text, QUOTES["N12:2"], TOOLING_REQUIRED, _filled_cells(TOOLING_FILLED), summary="模具验收报告各工艺类型行的关键列均已填写。")


def _dimension_cell(found: Findings, layout: ToolingLayout, row: int) -> None:
    view = layout.view
    cell = view.cell(row, layout.col("模具设计尺寸"))
    process = view.text(row, layout.col("工艺类型")).strip()
    base = f"{view.ws.title}!R{row}!模具设计尺寸"
    label = f"工艺类型“{process}”（第{row}行）“模具设计尺寸”"
    if cell.unread:
        found.gap(base, label, cell.unread, (cell.source,))
    elif cell.blank:
        found.blank(base, label, cell.source)
    elif not TOOLING_DIMENSION.fullmatch("".join(cell.text.split())):
        found.defect(base, "“模具设计尺寸”须按“长×宽×高”写数字（乘号为“×”，不带单位）", f"{label}为“{cell.text.strip()}”，不是数字×数字×数字", cell.source)
    else:
        found.witness(cell.source)


def n12_3(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    return run_tooling(doc, rule_text, QUOTES["N12:3"], ("工艺类型", "模具设计尺寸"), _dimension_cell, summary="模具设计尺寸均按“长×宽×高”填写。")


def _head_label(carrier: CarrierWorkbook, sheets: Sequence[Worksheet], aliases: Sequence[str], *, max_rows: int = 120, max_cols: int = 40) -> tuple[SheetView, Cell] | None:
    for sheet in sheets:
        view = SheetView(carrier, sheet)
        labels = find_labels(view, aliases, max_rows=max_rows, max_cols=max_cols)
        if labels:
            return view, labels[0]
    return None


def n12_1(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    quotes = QUOTES["N12:1"]
    fields = (("零件供应商名称", ("零件供应商名称(Supplier name)", "零件供应商名称"), 4), ("提交日期", ("提交日期(Submit date)", "提交日期"), 3))
    with open_carrier_workbook(doc, doc_type=PpapDocumentType.TOOLING_APPROVAL_REPORT) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="模具验收报告表格读取", preferred_quotes=quotes.rule)
        found = Findings(carrier, rule_text, quotes)
        sheets, scope = select_tooling_sheets(carrier)
        if not sheets:
            found.defect("sheet", "须有模具验收报告工作表", "未找到模具验收报告工作表（名称或表头均不符）", *scope.searched_sources, kind="sheet")
            return found.finish("")
        for role, aliases, reach in fields:
            base = f"head!{role}"
            hit = _head_label(carrier, sheets, aliases)
            if hit is None:
                found.defect(base, f"模具验收报告须有“{role}”字段", f"模具验收报告中找不到“{role}”字段", *scope.searched_sources, kind="column")
                continue
            view, label = hit
            value = first_right(view, label, reach)
            if value is not None and value.unread:
                found.gap(base, f"“{role}”字段", value.unread, (value.source,))
                continue
            found.checked += 1
            if value is None:
                found.blank(base, f"“{role}”", label.source, observation=f"“{role}”字段右侧{reach}格内没有内容")
            else:
                found.witness(label.source, value.source)
        return found.finish("零件供应商名称和提交日期均已填写。")


def n12_4(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    quotes = QUOTES["N12:4"]
    with open_carrier_workbook(doc, doc_type=PpapDocumentType.TOOLING_APPROVAL_REPORT) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="模具验收报告表格读取", preferred_quotes=quotes.rule)
        found = Findings(carrier, rule_text, quotes)
        sheets, scope = select_tooling_sheets(carrier)
        if not sheets:
            found.defect("sheet", "须有模具验收报告工作表", "未找到模具验收报告工作表（名称或表头均不符）", *scope.searched_sources, kind="sheet")
            return found.finish("")
        with_column: list[tuple[Worksheet, SheetView]] = []
        unplaced = 0
        for sheet in sheets:
            view = SheetView(carrier, sheet)
            layout = tooling_layout(view, ("实物照片",))
            if layout.missing:
                continue
            with_column.append((sheet, view))
            pictures = sheet_pictures(sheet)
            start = layout.start_row(("实物照片",))
            col = layout.col("实物照片")
            hits = pictures_in(pictures, row_min=start, row_max=max(sheet.max_row or 1, start), col_min=col, col_max=col)
            if hits:
                found.checked = 1
                found.witness(layout.header["实物照片"].source, picture_source(carrier, sheet, hits[0]))
                return found.finish(f"工作表“{sheet.title}”的“实物照片”列下有图片。")
            unplaced += sum(1 for picture in pictures if picture.box is None)
        if not with_column:
            found.defect("column", "模具验收报告须有“实物照片”列", "模具验收报告各工作表中均未找到“实物照片”列", *scope.searched_sources, kind="column")
        elif unplaced:
            found.gap(
                "pictures", "“实物照片”列下的图片", f"“实物照片”列下没有可定位的图片，且有{unplaced}张图片无法定位到单元格，不能确认列下是否有图片", [view.head(60, 40) for _, view in with_column[:5]]
            )
        else:
            found.defect("pictures", "“实物照片”列下须至少有一张图片", "各模具验收报告工作表的“实物照片”列表头以下均没有图片", *(view.head(60, 40) for _, view in with_column[:5]))
        return found.finish("")


def _is_signature_placeholder(text: str) -> bool:
    return "签名" in text and any(word in text for word in ("管理部门", "负责人", "合作伙伴"))


def n12_5(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    quotes = QUOTES["N12:5"]
    fields = (("编制", ("编制Edit：", "编制Edit", "编制")), ("审核", ("审核Check：", "审核Check", "审核")))
    with open_carrier_workbook(doc, doc_type=PpapDocumentType.TOOLING_APPROVAL_REPORT) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="模具验收报告表格读取", preferred_quotes=quotes.rule)
        found = Findings(carrier, rule_text, quotes)
        sheets, scope = select_tooling_sheets(carrier)
        if not sheets:
            found.defect("sheet", "须有模具验收报告工作表", "未找到模具验收报告工作表（名称或表头均不符）", *scope.searched_sources, kind="sheet")
            return found.finish("")
        for role, aliases in fields:
            base = f"head!{role}"
            hit = _head_label(carrier, sheets, aliases)
            if hit is None:
                found.defect(base, f"模具验收报告须有“{role}”字段", f"模具验收报告中找不到“{role}”字段", *scope.searched_sources, kind="column")
                continue
            view, label = hit
            value = first_right(view, label, 8)
            if value is not None and value.unread:
                found.gap(base, f"“{role}”字段", value.unread, (value.source,))
                continue
            found.checked += 1
            if value is None:
                found.blank(base, f"“{role}”", label.source, observation=f"“{role}”字段右侧8格内没有文字（即使有签名图片也算空）")
                continue
            if not _is_signature_placeholder(value.text):
                found.witness(label.source, value.source)
                continue
            # A printed “签名” prompt counts only with a signature picture beside this field.
            pictures = sheet_pictures(view.ws)
            hits = pictures_in(pictures, row_min=max(1, label.row - 1), row_max=label.row + 1, col_min=label.col, col_max=label.col + 8)
            if hits:
                found.witness(label.source, value.source, picture_source(carrier, view.ws, hits[0]))
            elif any(picture.box is None for picture in pictures):
                found.gap(base, f"“{role}”的签名", "存在无法定位到单元格的图片，不能确认该栏是否已签名", (label.source, value.source))
            else:
                found.defect(base, f"“{role}”须有签名", f"“{role}”字段只有签名提示文字“{value.text.strip()}”，所在栏没有签名图片", label.source, value.source)
        return found.finish("编制、审核均有内容或签名。")


def _confirm_rows(found: Findings, layout: ToolingLayout, process_col: int, confirm_col: int) -> int:
    """Rows from the header down that carry content in the 工艺类型–实物确认 columns; each needs a 有/无 confirmation. Returns the rows checked."""
    view = layout.view
    low, high = min(process_col, confirm_col), min(view.max_col, max(process_col, confirm_col))
    start = layout.start_row(("工艺类型", "实物确认"))
    checked = 0
    blank_streak = 0
    for row in range(start, view.max_row + 1):
        texts = ["".join(view.text(row, col).split()).lower() for col in range(low, high + 1)]
        if any("编制" in text for text in texts if text):
            break
        non_empty = sum(1 for text in texts if text)
        if non_empty == 0:
            blank_streak += 1
            if blank_streak >= TOOLING_BLANK_STREAK:
                break
            continue
        blank_streak = 0
        process = "".join(view.text(row, process_col).split()).lower()
        if "请填写" in process or (not process and non_empty < 2):
            continue
        checked += 1
        cell = view.cell(row, confirm_col)
        found.witness(cell.source)
        base = f"{view.ws.title}!R{row}!实物确认"
        label = f"第{row}行“实物确认”"
        value = "".join(cell.text.split())
        if cell.unread:
            found.gap(base, label, cell.unread, (cell.source,))
        elif not value:
            found.blank(base, label, cell.source, observation=f"{label}空着")
        elif value not in TOOLING_CONFIRM:
            found.not_in(base, label, cell.source, TOOLING_CONFIRM, case_insensitive=False, observation=f"{label}写的是“{value}”，应为“有”或“无”")
    return checked


def n12_6(doc: Original, rule_text: str) -> ClauseProof | PreparedProof:
    quotes = QUOTES["N12:6"]
    with open_carrier_workbook(doc, doc_type=PpapDocumentType.TOOLING_APPROVAL_REPORT) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="模具验收报告表格读取", preferred_quotes=quotes.rule)
        found = Findings(carrier, rule_text, quotes)
        sheets, scope = select_tooling_sheets(carrier)
        if not sheets:
            found.defect("sheet", "须有模具验收报告工作表", "未找到模具验收报告工作表（名称或表头均不符）", *scope.searched_sources, kind="sheet")
            return found.finish("")
        for sheet in sheets:
            view = SheetView(carrier, sheet)
            layout = tooling_layout(view, ("工艺类型", "实物确认"))
            title = sheet.title
            if layout.missing:
                found.defect(f"{title}!columns", "模具验收报告须含“工艺类型”和“实物确认”列", f"工作表“{title}”未找到列：{'、'.join(layout.missing)}", view.head(60, 40), kind="column")
                continue
            checked = _confirm_rows(found, layout, layout.col("工艺类型"), layout.col("实物确认"))
            if checked == 0:
                found.defect(f"{title}!rows", f"工作表“{title}”须有需检查的数据行", f"工作表“{title}”未找到任何有效的工艺类型数据行", view.head(60, 40), kind="rows")
            found.checked += checked
        return found.finish("“实物确认”列均为“有”或“无”。")
