"""Static roles and criteria for process flow."""

from __future__ import annotations

from dataclasses import dataclass

from audit.checker_lib.uaes.process_flow import (
    _INTEGRATED,
)
from audit.checker_lib.uaes.resources import flowchart as flow_resources
from audit.proofs import (
    InspectionSymbols,
)

_NODE_RULE = "四类节点各须至少有一处对应工序或标注，缺任一类即不通过。"


@dataclass(frozen=True)
class ControlNode:
    operation: str
    declaration: str
    requirement: str
    missing_operation: str
    missing_statement: str


NODES = {
    "来料控制": ControlNode(
        operation=r"进货检验|来料(?:检验|接收|控制|免检)|进料检验|原材料(?:入库|检验)|原料入库|入厂检验|incoming\s*(?:inspect|recei)|\bIQC\b|直送上线|供方自检",
        declaration=r"(?:来料|进货)(?:顾客)?免检|(?:来料|进货)(?:直送上线|供方自检)|(?:无需|不设|不具备)(?:独立)?(?:来料|进货)(?:检验|接收|控制)(?:节点|工序)?",
        requirement=r"加一道来料控制工序（进货检验、来料接收或原材料入库检验），或写明“免检”“直送上线”“供方自检”；确实不设的，在流程图上写明",
        missing_operation=r"来料控制工序（进货检验、来料接收、原材料入库检验都没有），也没有写明免检、直送上线或供方自检",
        missing_statement=r"来料控制的免检、直送上线、供方自检等声明或不设该节点的说明",
    ),
    "发运控制": ControlNode(
        operation=r"出货检验|出厂检验|发货检验|GP\s*-?\s*12|(?:发运|发货|出货)(?:前确认|前检验|免检)|\bOQC\b|pre-?ship(?:ment)?\s*(?:inspect|check)",
        declaration=r"(?:发运|出货)(?:顾客)?免检|(?:发运|出货)(?:直送上线|供方自检)|(?:无需|不设|不具备)(?:独立)?(?:发运|出货)(?:检验|控制)(?:节点|工序)?",
        requirement=r"加一道发运控制工序（出货检验、GP12或发运前确认），或写明“免检”“顾客免检”；确实不设的，在流程图上写明",
        missing_operation=r"发运控制工序（出货检验、GP12、发运前确认都没有），也没有写明免检",
        missing_statement=r"发运控制的免检、直送上线、供方自检等声明或不设该节点的说明",
    ),
    "异常处理": ControlNode(
        operation=r"不(?:合格|良)品(?:处理|处置|隔离)|返工|返修|隔离|报废|偏差(?:放行|处理)|nonconform\w*\s*(?:disposition|segregation)|rework|scrap|quarantin|isolation",
        declaration=r"(?:无需|不设|不具备)(?:独立)?异常处理(?:节点|工序)?",
        requirement=r"加一道异常处理工序或不合格分支；确实不设的，在流程图上写明",
        missing_operation=r"异常处理工序或不合格分支（不合格品处理、返工返修、隔离、报废、偏差处理都没有）",
        missing_statement=r"不设异常处理的说明或不合格品处置的写法（如“不合格品隔离”“不合格→返工”）",
    ),
    "成品仓储与交付": ControlNode(
        operation=r"成品(?:入库|存储|仓储|包装|发运|交付)|产品(?:存储|出货)|^包装$|^发货$|^发运$|^交付$|\bpack(?:ing|aging)?\b|finished goods (?:storage|delivery)",
        declaration=r"(?:无|不设|不具备)(?:独立)?(?:成品)?仓储(?:段|节点|工序)?",
        requirement=r"加成品入库、仓储、包装或发运工序；确实不设的，在流程图上写明",
        missing_operation=r"成品仓储与交付工序（成品入库、仓储、包装、发运都没有）",
        missing_statement=r"不设成品仓储的说明",
    ),
}

_SYMBOLS = InspectionSymbols(_INTEGRATED, flow_resources.INSPECTION_ACTIVITY)
