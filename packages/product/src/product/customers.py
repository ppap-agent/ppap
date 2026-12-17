"""The one customer register: a stable id, the identity key, the one name people read, and the customer's document type set M.

A customer's name and key name its rule set. Every task names its rule set by key, chosen by a person. The customer a
file writes is one of the file's facts: it is shown as recorded and never picks, renames or checks a rule set.

M is versioned. Template coverage (N_t) and rule coverage (N_r) count against the same M with
independent numerators: N_t counts types with a controlled template, N_r counts types with a current
rule, each type once however many rules it has. A missing M yields no coverage at all.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache


@dataclass(frozen=True)
class TypeSet:
    """One version of a customer's document types in audit scope, as PPAP type codes."""

    version: str
    effective_from: str
    types: tuple[str, ...]


@dataclass(frozen=True)
class RegisteredCustomer:
    id: str
    # The identity value checker resources, suite keys, rule bodies and stored records carry; never shown.
    key: str
    # The one name people read.
    name: str
    type_set: TypeSet | None
    references: tuple[str, ...] = ()


_V3_33 = "2026-11-18"
_T = tuple(f"T{index:02d}" for index in range(1, 18))

CUSTOMERS: tuple[RegisteredCustomer, ...] = (
    RegisteredCustomer(
        "uaes",
        "UAES",
        "联电科技/UAES",
        TypeSet("V3.33", _V3_33, ("T04", "T07", "T08", "T09", "T10", "T11", "T12", "T17", *(f"E{index:02d}" for index in range(1, 12)))),
        ("图纸", "E12", "E11A", "T17"),
    ),
    RegisteredCustomer("li", "理想", "理想/Li Auto", TypeSet("V3.33", _V3_33, _T)),
    RegisteredCustomer("nio", "蔚来", "蔚来/Nio", TypeSet("V3.33", _V3_33, ("T01a", "T09", "T10", "T11", "T12"))),
)

# Counterpart documents: compared against, never audited on their own and in no customer's M. E11A is the deviation
# list a customer engineering approval (E11) cover is checked against on its deviation path; it has no customer code.
COUNTERPARTS = {"E12": "采购件质量计划（PGQP1）", "E11A": "偏差认可汇总清单"}
# What a counterpart holds, for recognition to tell it from the documents it is compared with.
COUNTERPART_CONTENTS = {"E11A": "顾客工程批准偏差认可的比对清单：逐行列零件号、偏差项、UAES 评估确认、是否需要偏差"}

# Input descriptions explain which original to put in an explicitly bound field.
# These names do not participate in recognition or in the rule dictionary.
_INPUT_TYPES = {
    "li": {
        "T01": ("全功能检验报告", "完整功能检验表，保留实测记录和表尾信息"),
        "T02": ("设计验证计划和报告（DVP&R）", "计划与验证结果总表，保留所引用的报告编号"),
        "T03": ("DV、PV 及试验报告", "实际试验报告，可多份，与设计验证计划和报告分栏"),
        "T04": ("材料、产品及分供方清单", "零件、材料和分供信息的完整清单"),
        "T05": ("检具验收报告", "保留检具清单及检具认可报告"),
        "T06": ("模具验收报告", "模具验收记录及原件内的实物确认内容"),
        "T07": ("测量系统分析（MSA）", "理想要求的评价资料，包括量具分析记录"),
        "T08": ("过程能力研究", "保留特性清单、研究页和控制图"),
        "T09": ("过程流程图（PFD）", "工序、制造与检验流程"),
        "T10": ("过程 FMEA（PFMEA）", "过程风险分析，与设计 FMEA 分开"),
        "T11": ("控制计划（CP）", "保留生产阶段、表头和过程控制内容"),
        "T12": ("过程特殊特性清单", "零件 CCSC 特性管理及相应措施"),
        "T13": ("设备清单", "设备开发和验收内容"),
        "T14": ("生产系统产能评估报告", "产线、工序与总体产能结论"),
        "T15": ("APQP 项目问题清单", "项目问题与处理记录"),
        "T16": ("零部件年度试验要求", "年度试验要求文件"),
        "T17": ("零件提交保证书（PSW）", "提交包含交付物清单的完整原件"),
    },
    "nio": {
        "T01a": ("测量报告", "保留测点、坐标、方向及测量值"),
        "T09": ("过程流程图（PFD）", "工序与特性信息"),
        "T10": ("过程 FMEA（PFMEA）", "与过程流程图同批核对"),
        "T11": ("控制计划（CP）", "与过程流程图、过程 FMEA、特殊特性清单同批核对"),
        "T12": ("特殊特性清单", "产品与过程特殊特性"),
    },
    "uaes": {
        "T04": ("材料、产品及分供方清单", "包含原材料、子件、外协和分供明细。供应商名册不能替代"),
        "T07": ("测量系统分析（MSA）", "计划、GR&R、Kappa 等同栏多文件，需独立提交的报告保留独立原件"),
        "T08": ("过程能力研究", "保留目录、汇总和各特性研究页"),
        "T09": ("过程流程图（PFD）", "完整流程图"),
        "T10": ("过程 FMEA（PFMEA）", "仅过程风险分析，设计 FMEA 按原业务收取"),
        "T11": ("控制计划（CP）", "和流程图、PFMEA、图纸、PGQP1 同批核对"),
        "T12": ("过程特殊特性清单", "清单本身有审核规则，也参与比对"),
        "T17": ("零件提交保证书（PSW）", "提交已签署的零件提交保证书原件"),
        "E01": ("初始样品检验报告（ISIR）", "尺寸、材料、功能、可靠性保留在完整报告中，适用的豁免保留原文"),
        "E02": ("测量比较报告", "各方签署的测量比较报告，与 MSA 分开"),
        "E03": ("包装方案", "取方案原件，不能仅凭包装会签记录代替"),
        "E04": ("实验室资质证书", "证书与说明分开，保留有效期及认可信息"),
        "E05": ("材料规范", "受控材料规范，与材料及性能试验结果分开"),
        "E06": ("样品阶段变更履历", "工程更改一览表与送样记录"),
        "E07": ("生产件样品照片", "原始 JPEG、PNG、BMP、TIFF 图片。富文本内嵌图片不作为此输入"),
        "E08": ("订货规范", "供需双方确认的受控文件"),
        "E09": ("试装单", "保留流转记录、试装与检验结论及签字"),
        "E10": ("零件追溯说明", "完整追溯表，保留分供、生产和交付记录"),
        "E11": ("顾客工程批准", "批准原件，涉及偏差时保留具体范围"),
        "图纸": ("零件图纸与气泡图", "为图纸身份、尺寸和特性提供原件。ISIR 中已有可定位的气泡图时，无需为同一用途再交。其他规则需要的独立图纸仍保留"),
        "E12": ("采购件质量计划（PGQP1）", "支持控制计划、PFMEA、MSA、过程能力等同批核对"),
        "E11A": ("偏差认可汇总清单", "偏差认可需要明细时与顾客工程批准配合"),
    },
}


def declared_validation_scope(customer_key: str, declared_type: str, *, reference: bool) -> dict:
    """Resolve a declared document into the validation receipt required by its audit entry."""
    from audit.customer_leaves import LEAVES

    if not reference:
        for leaf in LEAVES.get(customer_key, ()):
            if leaf.source_type == declared_type and leaf.clauses == "PHOTO":
                return {"customer_preference": customer_key, "preset_key": leaf.entry}
    return {"declared_type": declared_type}


def required_references(customer_id: str) -> dict[str, str]:
    """The formal part-number baseline selected for trial assembly in the UAES input contract."""
    return {"E09": "T17"} if customer_id == "uaes" else {}


def select_references(settings: dict, listed: dict) -> None:
    """Use a conditional original only for a target present in this batch. Never drop a target."""
    requirements = required_references(settings["customer"])
    if not requirements:
        return
    files = listed["files"]
    targets = {file["type_code"] for file in files if not file["reference"]}
    needed = {code for target, code in requirements.items() if target in targets}
    for file in files:
        if file["reference"] and file["type_code"] in needed:
            file["required"] = True
    listed["files"] = [file for file in files if not file["reference"] or file["type_code"] not in requirements.values() or file["type_code"] in needed]
    if needed - {file["type_code"] for file in listed["files"]}:
        listed["missing_reference"] = "送审试装单需要比对零件提交保证书（PSW）。请确认原件已保存且可读取。"


def input_type(customer: RegisteredCustomer, code: str) -> dict[str, str]:
    name, detail = _INPUT_TYPES[customer.id][code]
    return {"code": code, "name": name, "detail": detail}


def find(customer_id: str) -> RegisteredCustomer | None:
    return next((customer for customer in CUSTOMERS if customer.id == customer_id), None)


def by_key(key: object) -> RegisteredCustomer | None:
    """The registered customer whose rule set a key names: a task's chosen customer, a rule's customers, a preset's customer."""
    return next((customer for customer in CUSTOMERS if customer.key == key), None)


def customer_name(key: str) -> str:
    """The name people read for a chosen rule set: a registered customer's name by its key; an enterprise's own rule set is named by itself.

    Only rule sets are named here. The customer a file writes is one of its facts and is always shown as recorded.
    """
    customer = by_key(key)
    return customer.name if customer else key


def type_code(rule_type: object, customer: object = None) -> str | None:
    """The PPAP dictionary code of a rule's document type for one customer: a customer-only E code as is, a standard type by its name.

    One type name can stand for different dictionary members per customer (PRD §1.5: 蔚来's measurement report is
    T01a, 理想's inspection report is T01, both read as 全功能检验报告). The customer's own preset entries decide;
    a customer without an entry for that name gets the plain T code.
    """
    if not isinstance(rule_type, str) or not rule_type.strip():
        return None
    text = rule_type.strip()
    if len(text) == 3 and text[0] == "E" and text[1:].isdigit():
        return text
    registered = by_key(customer)
    own = _standard_codes().get(registered.key if registered else None, {})
    return own.get(text) or _standard_codes()[None].get(text)


def recognized_type_code(document_type: str | None, customer: str | None = None) -> str | None:
    """Find the product type code of a recognized type for the requested customer."""
    import re

    from audit.kinds import PpapDocumentType

    value = (document_type or "").strip()
    if re.fullmatch(r"[TE]\d{2}a?", value):
        return value
    kind = PpapDocumentType.from_string(value)
    return None if kind == PpapDocumentType.UNKNOWN else type_code(kind.get_type_name(), customer)


def type_name(code: str) -> str:
    """The document type name rules use for a code (an E code names itself)."""
    return next((name for codes in _standard_codes().values() for name, value in codes.items() if value == code), code)


_CUSTOMER_ONLY_TYPES = {
    "E01": "初始样品检验报告",
    "E02": "测量比较报告",
    "E03": "包装方案",
    "E04": "实验室资质证书",
    "E05": "材料规范",
    "E06": "样品阶段履历",
    "E07": "生产件样品照片",
    "E08": "订货规范",
    "E09": "试装单",
    "E10": "零件追溯说明",
    "E11": "顾客工程批准",
}


@lru_cache(maxsize=1)
def type_names() -> dict[str, str]:
    """The display name for every customer's enabled type, plus counterparts."""
    codes = dict.fromkeys(code for customer in CUSTOMERS if customer.type_set for code in customer.type_set.types)
    return {**{code: _CUSTOMER_ONLY_TYPES.get(code) or type_name(code) for code in codes}, **COUNTERPARTS}


@lru_cache(maxsize=1)
def _standard_codes() -> dict[str | None, dict[str, str]]:
    """Type name → T code per preset customer, and under None the plain codes (T01, not T01a) every customer shares."""
    from audit.presets import customer_presets, preset_document_type

    codes: dict[str | None, dict[str, str]] = {None: {}}
    for preset in customer_presets():
        if not preset.source_type.startswith("T"):
            continue
        name = preset_document_type(preset)
        codes.setdefault(preset.customer, {})[name] = preset.source_type
        if len(preset.source_type) == 3:
            codes[None][name] = preset.source_type
    return codes


def covered(customer: RegisteredCustomer, codes: Iterable[str | None]) -> list[str]:
    """Types of M among `codes`, each once, in M's order."""
    present = set(codes)
    return [code for code in customer.type_set.types if code in present] if customer.type_set else []


def rule_type_codes(customer: RegisteredCustomer, rules: Iterable[dict]) -> set[str]:
    """Types with a current engine rule for this customer. `rules` are already the latest versions."""
    codes: set[str] = set()
    for rule in rules:
        named = rule.get("customers")
        if rule.get("kind") != "engine" or not isinstance(named, list):
            continue
        if customer.key in named and (code := type_code(rule.get("type"), customer.key)):
            codes.add(code)
    return codes


def in_type_set(rule: dict) -> bool:
    """Whether new tasks may use this rule: a rule naming registered customers is offered only for a type in their M.

    Rules of other types stay stored and keep their history (for example 蔚来 N06–N17 outside its five types); an
    unregistered customer or an unrecognised type is not judged here.
    """
    named = [customer for value in rule.get("customers") or [] if (customer := by_key(value))]
    codes = [(customer, type_code(rule.get("type"), customer.key)) for customer in named]
    if not named or any(code is None for _customer, code in codes):
        return True
    return any(customer.type_set and code in customer.type_set.types for customer, code in codes)


def coverage(customer: RegisteredCustomer, template_codes: Iterable[str | None], rule_codes: Iterable[str | None]) -> dict | None:
    """M and the two independent numerators, or None when M is not configured."""
    if not customer.type_set or not customer.type_set.types:
        return None
    type_set = customer.type_set
    return {
        "version": type_set.version,
        "effective_from": type_set.effective_from,
        "types": [{"code": code, "rule_type": type_name(code)} for code in type_set.types],
        "template_types": covered(customer, template_codes),
        "rule_types": covered(customer, rule_codes),
    }
