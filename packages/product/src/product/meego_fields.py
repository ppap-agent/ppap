"""PPAP field roles shared by the installer and the everyday Meego intake/writeback paths."""

from collections import Counter
from dataclasses import dataclass

# CreateField accepts custom labels; Feishu assigns option IDs. Writeback uses the IDs in the read-back definition.
CONCLUSION_OPTIONS = ("符合", "不符合", "尚有未确定项")


def active_options(field: dict) -> dict[str, str]:
    """Return only uniquely addressable labels. Feishu uses 1 for disabled and 2 for enabled."""
    options = field.get("options")
    if not isinstance(options, list):
        return {}
    candidates = [o for o in options if isinstance(o, dict) and isinstance(o.get("label"), str) and o["label"] and o.get("is_disabled") != 1]
    labels = Counter(o["label"] for o in candidates)
    ids = Counter(o["value"] for o in candidates if isinstance(o.get("value"), str))
    return {o["label"]: o["value"] for o in candidates if labels[o["label"]] == 1 and o.get("is_disabled") == 2 and isinstance(o.get("value"), str) and o["value"].strip() and ids[o["value"]] == 1}


@dataclass(frozen=True)
class StandardField:
    alias: str
    name: str
    kind: str

    def creation(self) -> dict:
        body: dict = {"field_name": self.name, "field_alias": self.alias, "field_type_key": self.kind}
        if self.kind == "select":
            body.update(value_type=0, field_value=[{"label": label} for label in CONCLUSION_OPTIONS])
        return body

    def matches(self, field: dict) -> bool:
        return field.get("field_alias") == self.alias or field.get("field_name") == self.name

    def resolve(self, fields: list[dict], *, legacy_report: bool = False) -> tuple[dict | None, str | None]:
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
            return None, "现有字段的类型不是" + ("单选。" if self.kind == "select" else "附件。")
        # Materials/conclusions historically match by exact name if there is no custom alias.
        # Reports must carry their reserved alias so they can never be mistaken for inputs.
        if f.get("field_alias") != self.alias and ((self == REPORT and not legacy_report) or f.get("field_alias")):
            return None, f"现有字段的对接标识不符，需要 {self.alias}。"
        return f, None

    def inspect(self, fields: list[dict]) -> dict:
        def row(state: str, detail: str, field_key: str | None = None) -> dict:
            return {"alias": self.alias, "name": self.name, "state": state, "detail": detail, "field_key": field_key}

        f, problem = self.resolve(fields)
        if f is None:
            return row("conflict", problem) if problem else row("missing", "还没有此标准字段。")
        if self.kind == "select":
            options = active_options(f)
            for label in CONCLUSION_OPTIONS:
                if label not in options:
                    return row("conflict", f"「{label}」缺少唯一启用的选项及其标识。")
        return row("ready", "已核实飞书中的字段定义。", f["field_key"])


MATERIAL = StandardField("ppap_files", "PPAP 资料", "multi_file")
CONCLUSION = StandardField("ppap_conclusion", "PPAP 审核结论", "select")
REPORT = StandardField("ppap_reports", "PPAP 审核报告", "multi_file")
STANDARDS = (MATERIAL, CONCLUSION, REPORT)
