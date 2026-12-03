"""Customer register: which checker leaves each customer has, and what each one is.

Clause text, category, priority, rule type and severity are not here: they are the customer's rule mainline
(``assets/<customer>/rulebook/...``), compiled by ``scripts/compile_preset_rules.py`` into ``preset_rules.json``, which
ships with the package. Which clause a program checks comes only from its leaf: ``@clause`` in ``checker.py``, or the
``methods`` of ``resources.py`` for leaves that still use the factory entry. A leaf's Suite ``rules.json`` is put
together from these three when the leaf is loaded.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Leaf:
    entry: str
    """Leaf directory and preset entry, e.g. ``U08``."""
    source_type: str
    """Document type code of the customer's file type set, e.g. ``T11`` or ``E01``."""
    level: str
    title: str
    clauses: str
    """Clause file in the customer's rule mainline (``<clauses>.json``); its clause ids read ``<clauses>:<number>``."""
    related: tuple[str, ...] = ()
    """Suites whose results this leaf's program reads."""
    unchecked: tuple[str, ...] = ()
    """Clauses of the mainline no program checks yet; shown as unchecked, never as passed."""


# Order is the customer's own entry order; the entry number is the leaf directory.
LEAVES: dict[str, tuple[Leaf, ...]] = {
    "UAES": (
        Leaf("U01", "E01", "L1", "初始样品检验报告审核规则", "IR"),
        Leaf("U02", "E02", "L1", "测量比较报告审核规则", "MCMP"),
        Leaf("U03", "E04", "L1", "实验室资质证书审核规则", "LAB"),
        Leaf("U04", "T04", "L1", "材料产品及分供清单审核规则", "MSL"),
        Leaf("U05", "T07", "L1", "测量系统分析评价审核规则", "MSA", related=("UAES:U08",)),
        Leaf("U06", "T08", "L1", "过程能力研究审核规则", "PCE"),
        Leaf("U07", "T10", "L1", "潜在过程失效模式及后果分析（PFMEA）审核规则", "PFMEA", related=("UAES:U12", "UAES:U16")),
        Leaf("U08", "T11", "L1", "控制计划（CP）审核规则", "CP", related=("UAES:U07", "UAES:U16")),
        Leaf("U09", "E03", "L2", "包装方案审核规则", "PKG"),
        Leaf("U10", "E05", "L2", "材料规范审核规则", "MSPEC"),
        Leaf("U11", "E06", "L2", "样品阶段履历审核规则", "SSH"),
        Leaf("U12", "T12", "L2", "特殊特性清单审核规则", "SCL"),
        Leaf("U13", "E07", "L2", "生产件样品照片审核规则", "PHOTO"),
        Leaf("U14", "E08", "L2", "订货规范审核规则", "ORD"),
        Leaf("U15", "E09", "L2", "试装单审核规则", "TA"),
        Leaf("U16", "T09", "L2", "过程流程图（PFD）审核规则", "PFD"),
        Leaf("U17", "T17", "L2", "零件提交保证书（PSW）审核规则", "PSW"),
        Leaf("U18", "E10", "L2", "零件追溯说明审核规则", "TRACE"),
        Leaf("U19", "E11", "L2", "顾客工程批准审核规则", "CEA"),
    ),
    "理想": (
        Leaf("L01", "T01", "L1", "01 全功能检验报告", "L01"),
        Leaf("L02", "T02", "L1", "02 零部件设计验证计划和报告", "L02"),
        Leaf("L03", "T03", "L1", "02 零部件设计验证报告（DV报告_PV报告_试验报告）", "L03"),
        Leaf("L04", "T04", "L1", "03 材料产品及分供清单", "L04"),
        Leaf("L05", "T07", "L1", "06 测量系统分析评价", "L05"),
        Leaf("L06", "T08", "L1", "07 过程能力研究", "L06"),
        Leaf("L07", "T10", "L1", "09 潜在过程失效模式及后果分析", "L07", related=("理想:L11",)),
        Leaf("L08", "T11", "L1", "10 控制计划", "L08"),
        Leaf("L09", "T05", "L2", "04 检具验收报告", "L09"),
        Leaf("L10", "T06", "L2", "05 模具验收报告", "L10"),
        Leaf("L11", "T09", "L2", "08 过程流程图", "L11"),
        Leaf("L12", "T12", "L2", "11 过程特殊特性清单", "L12"),
        Leaf("L13", "T13", "L2", "12 设备清单", "L13"),
        Leaf("L14", "T14", "L2", "13 生产系统产能评估报告", "L14"),
        Leaf("L15", "T15", "L2", "14 APQP项目问题清单", "L15"),
        Leaf("L16", "T16", "L2", "15 零部件年度试验要求", "L16"),
        Leaf("L17", "T17", "L2", "16 零件提交保证书", "L17"),
    ),
    "蔚来": (
        Leaf("N01", "T01a", "L1", "1-2规则-测量报告", "N01"),
        Leaf("N02", "T10", "L1", "9规则-潜在过程失效模式及后果分析（PFMEA）", "N02", related=("蔚来:N05",)),
        Leaf("N03", "T11", "L1", "10规则-控制计划", "N03", related=("蔚来:N02", "蔚来:N04", "蔚来:N05")),
        Leaf("N04", "T12", "L2", "11规则-特殊特性清单", "N04"),
        Leaf("N05", "T09", "L2", "8规则-过程流程图", "N05", related=("蔚来:N04",)),
        # N06–N17 are kept for reading history; 蔚来's file type set M is N01–N05.
        Leaf("N06", "T02", "L1", "02规则-零部件设计验证计划和报告", "N06"),
        Leaf("N07", "T03", "L1", "02规则-零部件设计验证报告（DV报告_PV报告_试验报告）", "N07"),
        Leaf("N08", "T04", "L1", "03规则-材料产品及分供清单", "N08"),
        Leaf("N09", "T07", "L1", "06规则-测量系统分析评价", "N09"),
        Leaf("N10", "T08", "L1", "07规则-过程能力研究", "N10"),
        Leaf("N11", "T05", "L2", "04规则-检具验收报告", "N11"),
        Leaf("N12", "T06", "L2", "05规则-模具验收报告", "N12"),
        Leaf("N13", "T13", "L2", "12规则-设备清单", "N13"),
        Leaf("N14", "T14", "L2", "13规则-生产系统产能评估报告", "N14"),
        Leaf("N15", "T15", "L2", "14规则-APQP项目问题清单", "N15"),
        Leaf("N16", "T16", "L2", "15规则-零部件年度试验要求", "N16"),
        Leaf("N17", "T17", "L2", "16规则-零件提交保证书", "N17"),
    ),
}


def registered_leaf(customer: str, entry: str) -> Leaf:
    leaf = next((leaf for leaf in LEAVES.get(customer, ()) if leaf.entry == entry), None)
    if leaf is None:
        raise ValueError("predefined_unregistered_leaf")
    return leaf


def leaf_rules(customer: str, entry: str) -> dict[str, Any]:
    """The Suite ``rules.json`` of a registered leaf, without its checker binding: the register's metadata and the
    compiled mainline clauses."""
    from audit.presets import preset_document_type, preset_rule

    leaf = registered_leaf(customer, entry)
    preset = preset_rule(customer, entry)
    rules: dict[str, Any] = {
        "kind": "engine",
        "type": preset_document_type(preset),
        "preset_key": entry,
        "customers": [customer],
        "models": [],
        "parts": [],
        "title": leaf.title,
        "rules": [
            {
                "id": clause.id,
                "category": clause.category,
                "priority": clause.priority,
                "rule_to_check": clause.text,
                "type_of_rule": clause.type_of_rule,
                **({"severity": clause.severity} if clause.severity else {}),
            }
            for clause in preset.clauses
        ],
        "directory_coverage": "partial" if leaf.unchecked else "complete",
    }
    if leaf.related:
        rules["related_suite_keys"] = list(leaf.related)
    return rules
