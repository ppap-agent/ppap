"""Operations on one transcribed form field. No document names, customer rules or verdicts."""

from collections.abc import Callable, Collection, Mapping, Sequence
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
    if not value.strip():
        return FieldRead(False, reason=f"{label}为空", excerpt=value or "空白")
    if value.strip() in blank:
        return FieldRead(False, reason=f"{label}只填了“{value.strip()}”", excerpt=value)
    if compact(value) in empty:
        return FieldRead(False, reason=f"{label}填“{value.strip()}”，未填写内容", excerpt=value)
    return FieldRead(True, value, excerpt=value)


def selected(raw: Mapping[str, Any], label: str, *, exactly_one: bool = False, key: Callable[[str], str] | None = None) -> FieldRead[Sequence[Mapping[str, Any]]]:
    found = presence(raw, label)
    if found.satisfied is not True:
        return FieldRead(found.satisfied, reason=found.reason)
    options = raw.get("options")
    if not options:
        return FieldRead(None, reason=f"{label}的勾选")
    checked = [option for option in options if option.get("checked") is True]

    def identity(i, option):
        # Physical options remain distinct unless this clause declares an equivalence key.
        label = str(option.get("label") or "").strip()
        return ("value", key(label)) if key and label else ("option", i)

    keys = {identity(i, option) for i, option in enumerate(options) if option.get("checked") is True}
    uncertain = [option for option in options if not isinstance(option.get("checked"), bool)]
    possible = keys | {identity(i, option) for i, option in enumerate(options) if not isinstance(option.get("checked"), bool)}
    excerpt = "、".join(str(option.get("label") or "") for option in checked) or ("勾选不明" if uncertain else "未勾选")
    if exactly_one and (len(keys) > 1 or not possible):
        return FieldRead(False, checked, f"{label}{'未勾选' if not checked else '勾选了多项'}", excerpt)
    if uncertain and (not checked or exactly_one and len(possible) != 1):
        return FieldRead(None, reason=f"{label}的勾选", excerpt=excerpt)
    return FieldRead(True, checked, excerpt=excerpt)


class FormFields:
    """Bind field predicates to a single transcription and its original witness."""

    def __init__(self, raw: Mapping[str, Mapping[str, Any]], witness: Callable[[str, str], None]) -> None:
        self.raw, self._witness = raw, witness
        self.failed: list[str] = []
        self.unknown: list[str] = []
        self.issues: list[tuple[str, str, bool | None, str]] = []

    def issue(self, name: str, label: str, satisfied: bool | None, reason: str) -> None:
        """Keep the field identity at the decision site, not reconstructed from the displayed reason."""
        self.issues.append((name, label, satisfied, reason))
        (self.failed if satisfied is False else self.unknown).append(reason)

    def require(self, name: str, label: str, test: Callable[..., FieldRead[T]], **parameters: Any) -> T | None:
        outcome = test(self.raw.get(name) or {}, label, **parameters)
        if outcome.excerpt is not None:
            self._witness(name, outcome.excerpt)
        if outcome.satisfied is not True:
            self.issue(name, label, outcome.satisfied, outcome.reason)
        return outcome.value
