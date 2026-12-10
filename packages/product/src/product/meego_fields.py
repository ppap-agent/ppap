"""PPAP field roles shared by the installer, the everyday intake and the server's writeback (#389).

A space has five standard fields on a work item type: the supplier's 「PPAP 资料」, the round's 「PPAP 审核结论」 (a single
select PPAP writes 符合 / 不符合 / 待审核 and an SQE may set to 人工放行), 「PPAP 审核意见」 (rich text holding the latest
round's opinion sheet), 「PPAP 意见表」 (the same sheet as a workbook) and 「PPAP 轮次」 (a number: which round of the work
item the fields speak for, so views and charts can count rounds). The earlier 「PPAP 审核报告」 field stays reserved: it
is never created, read as materials or written.
"""

from collections import Counter
from dataclasses import dataclass

# CreateField accepts custom labels; Feishu assigns option IDs. Writeback uses the IDs in the read-back definition.
CONCLUSION_OPTIONS = ("符合", "不符合", "待审核", "人工放行")
# Spaces that created their conclusion field before 2026-11-23 named 待审核 this; it is renamed in place, keeping its ID.
LEGACY_UNKNOWN_OPTION = "尚有未确定项"
KINDS = {"select": "单选。", "multi_file": "附件。", "multi_text": "富文本。", "number": "数字。"}


def active_options(field: dict) -> dict[str, str]:
    """Return only uniquely addressable labels. Feishu uses 1 for disabled and 2 for enabled."""
    options = field.get("options")
    if not isinstance(options, list):
        return {}
    candidates = [o for o in options if isinstance(o, dict) and isinstance(o.get("label"), str) and o["label"] and o.get("is_disabled") != 1]
    labels = Counter(o["label"] for o in candidates)
    ids = Counter(o["value"] for o in candidates if isinstance(o.get("value"), str))
    return {o["label"]: o["value"] for o in candidates if labels[o["label"]] == 1 and o.get("is_disabled") == 2 and isinstance(o.get("value"), str) and o["value"].strip() and ids[o["value"]] == 1}


def _labelled(field: dict) -> set[str]:
    """Every label the field has an option for, usable or not."""
    options = field.get("options")
    return {o["label"] for o in options if isinstance(o, dict) and isinstance(o.get("label"), str)} if isinstance(options, list) else set()


def missing_options(field: dict) -> list[dict]:
    """What the conclusion field still lacks, as option changes: the older 尚有未确定项 renamed to 待审核 (same ID), the rest added.

    A label that has an option already, even a disabled or ambiguous one, is not added again: that is for a person.
    """
    usable, labelled = active_options(field), _labelled(field)
    changes = []
    for label in CONCLUSION_OPTIONS:
        if label in labelled:
            continue
        if label == "待审核" and LEGACY_UNKNOWN_OPTION in usable:
            changes.append({"label": label, "value": usable[LEGACY_UNKNOWN_OPTION], "action": 1})
        else:
            changes.append({"label": label, "action": 0})
    return changes


@dataclass(frozen=True)
class StandardField:
    alias: str
    name: str
    kind: str
    # A field PPAP writes files into must carry its alias, so it can never be mistaken for the supplier's materials.
    strict_alias: bool = False

    def creation(self) -> dict:
        body: dict = {"field_name": self.name, "field_alias": self.alias, "field_type_key": self.kind}
        if self.kind == "select":
            body.update(value_type=0, field_value=[{"label": label} for label in CONCLUSION_OPTIONS])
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
        # Materials, conclusions and opinions historically match by exact name if there is no custom alias.
        if f.get("field_alias") != self.alias and (self.strict_alias or f.get("field_alias")):
            return None, f"现有字段的对接标识不符，需要 {self.alias}。"
        return f, None

    def inspect(self, fields: list[dict]) -> dict:
        def row(state: str, detail: str) -> dict:
            return {"key": self.alias, "name": self.name, "state": state, "detail": detail}

        f, problem = self.resolve(fields)
        if f is None:
            return row("conflict", problem) if problem else row("missing", "还没有此标准字段。")
        if self.kind == "select":
            usable, labelled = active_options(f), _labelled(f)
            if any(label in labelled and label not in usable for label in CONCLUSION_OPTIONS):
                return row("conflict", "结论选项有停用或重名的，请在飞书字段管理中核对。")
            if missing := [change["label"] for change in missing_options(f)]:
                return row("options_missing", "还缺选项「" + "」「".join(missing) + "」。")
        return row("ready", "已核实飞书中的字段定义。")


MATERIAL = StandardField("ppap_files", "PPAP 资料", "multi_file")
CONCLUSION = StandardField("ppap_conclusion", "PPAP 审核结论", "select")
OPINION = StandardField("ppap_opinion", "PPAP 审核意见", "multi_text")
OPINION_SHEET = StandardField("ppap_opinion_sheet", "PPAP 意见表", "multi_file", strict_alias=True)
# Field creation takes number fields: /b/helpcenter/1p8d7djs/3ywaejjy (数字 → number).
ROUND = StandardField("ppap_round", "PPAP 轮次", "number")
STANDARDS = (MATERIAL, CONCLUSION, OPINION, OPINION_SHEET, ROUND)
# Reserved, never created or written: older spaces attached report PDFs here.
REPORT = StandardField("ppap_reports", "PPAP 审核报告", "multi_file", strict_alias=True)
RESERVED = (*STANDARDS, REPORT)
