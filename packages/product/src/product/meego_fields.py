"""Selectable native field options for configuration and writeback."""

from collections import Counter


def active_options(field: dict) -> dict[str, str]:
    """Return only uniquely addressable labels. Feishu uses 1 for disabled and 2 for enabled."""
    options = field.get("options")
    if not isinstance(options, list):
        return {}
    candidates = [o for o in options if isinstance(o, dict) and isinstance(o.get("label"), str) and o["label"] and o.get("is_disabled") != 1]
    labels = Counter(o["label"] for o in candidates)
    ids = Counter(o["value"] for o in candidates if isinstance(o.get("value"), str))
    return {o["label"]: o["value"] for o in candidates if labels[o["label"]] == 1 and o.get("is_disabled") == 2 and isinstance(o.get("value"), str) and o["value"].strip() and ids[o["value"]] == 1}
