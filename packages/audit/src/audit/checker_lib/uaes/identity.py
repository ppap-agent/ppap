"""Whether a written part number, revision or project is actual source data, and how a part number is read from a field."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import Any

_PLACEHOLDERS = {"", "/", "-", "--", "—", "–", "na", "n/a", "n.a.", "none", "null", "tbd", "xx", "xxx", "xxxx", "无", "待填", "待定", "待确认", "未填写"}


def _identity(value) -> str:
    # Preserve punctuation: P12-3 is not P123, and step 10.1 is not 101.
    return "".join(unicodedata.normalize("NFKC", "" if value is None else str(value)).split()).casefold()


_LABELS = {
    _identity(label)
    for label in (
        "零件号",
        "零件编号",
        "零件名称",
        "物料编号",
        "物料名称",
        "理想汽车零件号",
        "客户零件号",
        "Part number",
        "Part No",
        "Part No.",
        "零件号/Subject Number",
        "客户 P/N",
        "版本",
        "版本号",
        "工程更改版本",
        "Revision",
        "版次",
        "修订版次",
        "项目",
        "项目名称",
        "车型项目",
        "项目代号",
        "UAES项目编号",
        "客户",
        "客户名称",
        "Customer",
        "Customer Name",
        "供应商名称",
        "供应商代码",
        "日期",
    )
}


# A masked value ("CPJ-XXXXXX", "F00VHXXXX"): whatever precedes it, its variable part is all X (product owner, 2026-12-04).
_MASK = re.compile(r"[0-9a-z._/-]*x{3,}")


def pair_identity(value) -> str | None:
    """A pairing key must be actual source data, not a placeholder, a mask or a label."""
    normalized = _identity(value)
    return None if normalized in _PLACEHOLDERS or _MASK.fullmatch(normalized) or normalized.rstrip(":：") in _LABELS else normalized


_ID_ATOM = re.compile(r"(?<![A-Za-z0-9_.-])[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?(?![A-Za-z0-9_.-])")
# UAES material numbers follow the F-prefixed numbering scheme ("F01R10Y776", "F00VH…"), the customer's convention, not one sample's.
# Layout spaces inside one number ("F 01R 10Y 776"); a group that starts a number of its own ("F01R20Y574 F01R10Y527")
# is a second part, and a field writing two leaves the part undetermined (product owner, 2026-12-04).
_SPACED_PART = r"F\s*[0-9][0-9A-Za-z]*(?:[ \t]+(?!F\s*[0-9])[0-9A-Za-z]+)+"


def labelled_number(value) -> set[str]:
    """A dedicated part-number field: the whole atom is the identity, including case, suffix and punctuation."""
    raw = str(value or "").strip()
    if raw.upper() in {"", "-", "/", "N/A", "NONE", "TBD"}:
        return set()
    if re.fullmatch(r"[A-Za-z0-9]+(?:[-./_][A-Za-z0-9]+)*", raw):
        return {raw}
    if re.fullmatch(_SPACED_PART, raw):
        return {"".join(raw.split())}
    return set()


def parts_in(value: Any) -> set[str]:
    """A field that writes a part number beside a name ("F01R20V040磁性罩", Name/Code): its whole, case-sensitive ID atoms.

    Every field that may carry a part number this way is named one by one in a resource; no field is searched by shape.
    One atom is the part; none means the field writes no part number; several leave the part undetermined."""
    raw = str(value or "").strip()
    if not raw:
        return set()
    if re.fullmatch(_SPACED_PART, raw):
        return {"".join(raw.split())}
    return {token for token in _ID_ATOM.findall(raw) if any(c.isdigit() for c in token)}


DRAWING_NUMBER_LABELS = ("图号", "图纸编号", "DWG No.", "Drawing No.", "Drawing Number")


def drawing_parts(parts: Iterable[Any], numbers: Iterable[Any], *, part_field: bool | None = None) -> set[str]:
    """A drawing's own material number (part number), each written value with only its layout spaces removed.

    Product owner, 2026-12-03: a title block that prints a 物料编号/零件号 field states the material number there, and
    its 图号 (DWG No.) is not used; a title block without such a field states it in its 图号 ("F 01R 10Y 776" is
    F01R10Y776). 首次用于, 材料, 所属图纸/参考图纸 and other fields never state it. Readers transcribe each field
    separately and report whether the part field is printed (`part_field`, by default whether a value was read from
    it); only this function chooses. A printed part field left unread yields nothing, never the 图号."""
    parts = [value for value in parts if pair_identity(value)]
    chosen = parts if (bool(parts) if part_field is None else part_field) else numbers
    return {"".join(str(value).split()) for value in chosen if pair_identity(value)}


def other_project(ours: Iterable[Any], theirs: Iterable[Any]) -> bool:
    """Whether two originals of one round are proven to belong to different projects.

    Product owner, 2026-12-03: originals submitted in one round are of the same project. Only when both explicitly
    write one project each and the two differ as written (layout spaces aside) are they not; a project left blank,
    unread or written ambiguously on either side is the round's project, never a reason to leave the match open.

    A project name and a project number are not compared with each other (product owner, 2026-12-04): a value with a
    digit is a number ("68501", "A40"), one without is a name ("MQB"); a name against a number proves nothing."""
    mine = {"".join(str(value).split()) for value in ours if pair_identity(value)}
    other = {"".join(str(value).split()) for value in theirs if pair_identity(value)}
    if len(mine) != 1 or len(other) != 1 or mine == other:
        return False
    return _numbered(next(iter(mine))) == _numbered(next(iter(other)))


def _numbered(project: str) -> bool:
    return any(char.isdigit() for char in project)


def header_label(value, aliases) -> tuple[bool, str]:
    """Whether a cell is one of `aliases` as a whole label, and its inline value; never a label nested in other text.

    A bilingual form prints the translation next to the exact Chinese label: the Chinese part alone then decides, even
    with punctuation inside it ("产品名称/描述(Part name/description)")."""
    if value is None:
        return False, ""
    left, *right = re.split(r"[:：]", str(value).strip(), maxsplit=1)
    key = _fold(left)
    options = tuple(_fold(alias) for alias in aliases)
    if key not in options:
        zh = _cjk(left)
        if not zh or zh not in {_cjk(option) for option in options} or not any(char.isascii() and char.isalpha() for char in left):
            return False, ""
    return True, right[0].strip() if right else ""


def _fold(value) -> str:
    return "".join(unicodedata.normalize("NFKC", "" if value is None else str(value)).split()).casefold()


def _cjk(text: str) -> str:
    return "".join(char for char in text if "一" <= char <= "鿿")
