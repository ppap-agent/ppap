"""PPAP field roles shared by the installer and the server's writeback (#389, ADR 0003).

A space has three standard fields on a work item type: the round's 「PPAP 审核结论」 (a single select PPAP writes 符合 /
不符合 / 待审核 and an SQE may set to 人工放行), 「PPAP 审核意见」 (rich text holding the latest round's record for the
supplier) and 「PPAP 核对项」 (rich text holding what the SQE checks at approval in it). The supplier's files are read from
the flow's own attachment fields, each bound to a document type in the space's settings; PPAP has no attachment field of
its own, and the 「PPAP 资料」 field earlier versions created is an ordinary attachment field now. Other fields earlier
versions created (「PPAP 审核报告」, 「PPAP 意见表」, 「PPAP 轮次」) stay reserved (``LEGACY``): never created, bound, read
or written, and left as they are in spaces that still have them.
"""

from collections import Counter
from dataclasses import dataclass

# CreateField accepts custom labels; Feishu assigns option IDs. Writeback uses the IDs in the read-back definition.
CONCLUSION_OPTIONS = ("符合", "不符合", "待审核", "人工放行")
# Each option's colour when PPAP creates it (颜色名-1 light, -3 deep: /b/helpcenter/1p8d7djs/3ywaejjy). A space's own
# colours stand: an existing option is never recoloured.
CONCLUSION_COLORS = {"符合": "green-1", "不符合": "red-1", "待审核": "orange-1", "人工放行": "blue-1"}
# Spaces that created their conclusion field before 2026-11-23 named 待审核 this; it is renamed in place, keeping its ID.
LEGACY_UNKNOWN_OPTION = "尚有未确定项"
KINDS = {"select": "单选。", "multi_file": "附件。", "multi_text": "富文本。"}


def active_options(field: dict) -> dict[str, str]:
    """Return only uniquely addressable labels. Feishu uses 1 for disabled and 2 for enabled."""
    options = field.get("options")
    if not isinstance(options, list):
        return {}
    candidates = [o for o in options if isinstance(o, dict) and isinstance(o.get("label"), str) and o["label"] and o.get("is_disabled") != 1]
    labels = Counter(o["label"] for o in candidates)
    ids = Counter(o["value"] for o in candidates if isinstance(o.get("value"), str))
    return {o["label"]: o["value"] for o in candidates if labels[o["label"]] == 1 and o.get("is_disabled") == 2 and isinstance(o.get("value"), str) and o["value"].strip() and ids[o["value"]] == 1}


def option_color(field: dict, value: str | None) -> str | None:
    """The colour Feishu Project keeps for the option ``value`` names (such as "red-1"), from the field's definition."""
    options = field.get("options")
    found = [o.get("color") for o in options if isinstance(o, dict) and o.get("value") == value] if value and isinstance(options, list) else []
    return found[0] if len(found) == 1 and isinstance(found[0], str) and found[0] else None


def _labelled(field: dict) -> set[str]:
    """Every label the field has an option for, usable or not."""
    options = field.get("options")
    return {o["label"] for o in options if isinstance(o, dict) and isinstance(o.get("label"), str)} if isinstance(options, list) else set()


def missing_options(field: dict) -> list[dict]:
    """What the conclusion field still lacks, as option changes: the older 尚有未确定项 renamed to 待审核 (same ID), the rest added.

    A label that has an option already, even a disabled or ambiguous one, is not added again: that is for a person.
    Added options go after all the field's options, in ``CONCLUSION_OPTIONS`` order: sent without ``config_order``, an
    added option landed second (demo space, 2026-12-11). 创建自定义字段 (/b/helpcenter/1p8d7djs/3ywaejjy) says
    ``config_order`` is the insert position, later options shifting back (「中间插入后面选项顺延」), and its example gives
    the first and only child option ``config_order: 1``; 获取字段信息 reads each option's ``order`` as 「选项顺序」
    (3tsposa2), and on the demo space ``order`` reads back 0, 1, 2, 3. No doc states where ``config_order`` starts. The
    first added option gets the highest ``order`` read back plus 2 (the number of options plus 1 when none is read), the
    next one more: counted from 1 that is the position after the last option; counted from 0 it is one past it, which the
    example's 1 for a lone option shows is accepted, and it still sorts after every ``order`` read back. Where the option
    lands with ``config_order`` has not been checked on a demo space yet.
    """
    usable, labelled = active_options(field), _labelled(field)
    options = field["options"] if isinstance(field.get("options"), list) else []
    orders = [int(o["order"]) for o in options if isinstance(o, dict) and (type(o.get("order")) is int or (isinstance(o.get("order"), str) and o["order"].isdigit()))]
    after = max(orders) + 2 if orders else len(options) + 1
    changes = []
    for label in CONCLUSION_OPTIONS:
        if label in labelled:
            continue
        if label == "待审核" and LEGACY_UNKNOWN_OPTION in usable:
            changes.append({"label": label, "value": usable[LEGACY_UNKNOWN_OPTION], "action": 1})
        else:
            changes.append({"label": label, "color": CONCLUSION_COLORS[label], "action": 0, "config_order": after})
            after += 1
    return changes


@dataclass(frozen=True)
class StandardField:
    alias: str
    name: str
    kind: str
    # A field PPAP wrote files into must carry its alias: an attachment field that merely shares the name is the space's own.
    strict_alias: bool = False

    def creation(self) -> dict:
        body: dict = {"field_name": self.name, "field_alias": self.alias, "field_type_key": self.kind}
        if self.kind == "select":
            body.update(value_type=0, field_value=[{"label": label, "color": CONCLUSION_COLORS[label]} for label in CONCLUSION_OPTIONS])
        return body

    def matches(self, field: dict) -> bool:
        return field.get("field_alias") == self.alias or field.get("field_name") == self.name

    def resolve(self, fields: list[dict]) -> tuple[dict | None, str | None]:
        matches = [f for f in fields if self.matches(f)]
        if not matches:
            return None, None
        if len(matches) != 1:
            return None, "字段名称或对接标识匹配到多个字段，请在飞书字段管理中核对。"
        f = matches[0]
        if any(other != self and other.matches(f) for other in RESERVED):
            return None, "同一字段的名称和对接标识属于不同 PPAP 用途。"
        if f.get("is_obsoleted") or not f.get("field_key"):
            return None, "字段已停用或无可用标识。"
        if f.get("field_type_key") != self.kind:
            return None, "现有字段的类型不是" + KINDS[self.kind]
        # Conclusions and opinions historically match by exact name if there is no custom alias.
        if f.get("field_alias") != self.alias and (self.strict_alias or f.get("field_alias")):
            return None, f"现有字段的对接标识不符，需要 {self.alias}。"
        return f, None

    def inspect(self, fields: list[dict]) -> dict:
        def row(state: str, detail: str) -> dict:
            return {"key": self.alias, "name": self.name, "state": state, "detail": detail}

        f, problem = self.resolve(fields)
        if f is None:
            return row("conflict", problem) if problem else row("missing", "还没有这个字段。")
        if self.kind == "select":
            usable, labelled = active_options(f), _labelled(f)
            if any(label in labelled and label not in usable for label in CONCLUSION_OPTIONS):
                return row("conflict", "结论选项有停用或重名的，请在飞书字段管理中核对。")
            if missing := [change["label"] for change in missing_options(f)]:
                return row("options_missing", "还缺选项「" + "」「".join(missing) + "」。")
        return row("ready", "已核实飞书中的字段定义。")


CONCLUSION = StandardField("ppap_conclusion", "PPAP 审核结论", "select")
OPINION = StandardField("ppap_opinion", "PPAP 审核意见", "multi_text")
CHECKS = StandardField("ppap_checks", "PPAP 核对项", "multi_text")
STANDARDS = (CONCLUSION, OPINION, CHECKS)
# Reserved, never created or written: older spaces attached report PDFs or the opinion as a workbook to these, and
# kept a round number. They stay where a space has them; reserved, they are never bound to a document type.
REPORT = StandardField("ppap_reports", "PPAP 审核报告", "multi_file", strict_alias=True)
LEGACY = (REPORT, StandardField("ppap_opinion_sheet", "PPAP 意见表", "multi_file", strict_alias=True), StandardField("ppap_round", "PPAP 轮次", "number"))
RESERVED = (*STANDARDS, *LEGACY)


def own(field: dict) -> bool:
    """Whether a field definition is one of PPAP's own, current or of an earlier version, by its alias or its name."""
    return any(standard.matches(field) for standard in RESERVED)
