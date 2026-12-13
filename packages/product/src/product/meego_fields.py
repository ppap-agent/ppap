"""PPAP field roles shared by the installer and the server's writeback (ADR 0003).

A space has three standard fields on a work item type: the round's 「PPAP 审核结论」 (a single select PPAP writes 符合 /
不符合 / 待审核), 「PPAP 审核意见」 (rich text holding the latest round's record for the
supplier) and 「PPAP 核对项」 (rich text holding what the SQE checks at approval in it). The supplier's files are read from
the flow's own attachment fields, each bound to a document type in the space's settings. PPAP output attachments use
a ``ppap_`` alias and per-attachment feedback uses ``ppap_fix_``.
"""

from collections import Counter
from dataclasses import dataclass

# CreateField accepts custom labels; Feishu assigns option IDs. Writeback uses the IDs in the read-back definition.
CONCLUSION_OPTIONS = ("符合", "不符合", "待审核")
# Each option's colour when PPAP creates it (颜色名-1 light, -3 deep: /b/helpcenter/1p8d7djs/3ywaejjy). A space's own
# colours stand: an existing option is never recoloured.
CONCLUSION_COLORS = {"符合": "green-1", "不符合": "red-1", "待审核": "orange-1"}
KINDS = {"select": "单选。", "multi_text": "富文本。"}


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
    """Append missing standard options in order, after the greatest existing position."""
    labelled = _labelled(field)
    options = field["options"] if isinstance(field.get("options"), list) else []
    orders = [int(o["order"]) for o in options if isinstance(o, dict) and (type(o.get("order")) is int or (isinstance(o.get("order"), str) and o["order"].isdigit()))]
    after = max(orders) + 2 if orders else len(options) + 1
    changes = []
    for label in CONCLUSION_OPTIONS:
        if label in labelled:
            continue
        changes.append({"label": label, "color": CONCLUSION_COLORS[label], "action": 0, "config_order": after})
        after += 1
    return changes


@dataclass(frozen=True)
class StandardField:
    alias: str
    name: str
    kind: str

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
        if any(other != self and other.matches(f) for other in STANDARDS):
            return None, "同一字段的名称和对接标识属于不同 PPAP 用途。"
        if f.get("is_obsoleted") or not f.get("field_key"):
            return None, "字段已停用或无可用标识。"
        if f.get("field_type_key") != self.kind:
            return None, "现有字段的类型不是" + KINDS[self.kind]
        if f.get("field_alias") not in (None, "", self.alias):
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


def own(field: dict) -> bool:
    """Identify the standard fields, PPAP output attachments, and attachment feedback."""
    alias = field.get("field_alias") or ""
    return any(standard.matches(field) for standard in STANDARDS) or (
        isinstance(alias, str) and (alias.startswith("ppap_fix_") or (field.get("field_type_key") == "multi_file" and alias.startswith("ppap_")))
    )
