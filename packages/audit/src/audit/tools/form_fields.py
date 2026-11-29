"""Operations on one transcribed form field. No document names, customer rules or verdicts."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from audit.tools.compare import compact

T = TypeVar("T")


@dataclass(frozen=True)
class FieldRead(Generic[T]):
    """An observed value, or the specific negative/unknown fact. An excerpt can be cited in either case."""

    satisfied: bool | None
    value: T | None = None
    reason: str = ""
    excerpt: str | None = None


def presence(raw: Mapping[str, Any], label: str) -> FieldRead[bool]:
    match raw.get("present"):
        case True:
            return FieldRead(True, True)
        case False:
            return FieldRead(False, reason=f"缺少{label}字段")
        case _:
            return FieldRead(None, reason=label)


def filled(raw: Mapping[str, Any], label: str, *, blank: Collection[str], empty: Collection[str] = ()) -> FieldRead[str]:
    found = presence(raw, label)
    if found.satisfied is not True:
        return FieldRead(found.satisfied, reason=found.reason)
    value = raw.get("value")
    if not isinstance(value, str):
        return FieldRead(None, reason=label)
    if not value.strip() or value.strip() in blank:
        return FieldRead(False, reason=f"{label}为空", excerpt=value or "空白")
    if compact(value) in empty:
        return FieldRead(False, reason=f"{label}填“{value.strip()}”，未填写内容", excerpt=value)
    return FieldRead(True, value, excerpt=value)


def selected(raw: Mapping[str, Any], label: str, *, exactly_one: bool = False) -> FieldRead[Sequence[Mapping[str, Any]]]:
    found = presence(raw, label)
    if found.satisfied is not True:
        return FieldRead(found.satisfied, reason=found.reason)
    options = raw.get("options")
    if not options or any(not isinstance(option.get("checked"), bool) for option in options):
        return FieldRead(None, reason=f"{label}的勾选")
    checked = [option for option in options if option["checked"]]
    excerpt = "、".join(str(option.get("label") or "") for option in checked) or "未勾选"
    if exactly_one and len(checked) != 1:
        return FieldRead(False, checked, f"{label}{'未勾选' if not checked else '勾选了多项'}", excerpt)
    return FieldRead(True, checked, excerpt=excerpt)
