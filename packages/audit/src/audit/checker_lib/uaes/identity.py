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


def pair_identity(value) -> str | None:
    """A pairing key must be actual source data, not a placeholder or a label."""
    normalized = _identity(value)
    return None if normalized in _PLACEHOLDERS or normalized.rstrip(":：") in _LABELS else normalized


_ID_ATOM = re.compile(r"(?<![A-Za-z0-9_.-])[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?(?![A-Za-z0-9_.-])")
_SPACED_PART = r"F\s*[0-9][0-9A-Za-z]*(?:[ \t]+[0-9A-Za-z]+)+"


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
    unread or written ambiguously on either side is the round's project, never a reason to leave the match open."""
    mine = {"".join(str(value).split()) for value in ours if pair_identity(value)}
    other = {"".join(str(value).split()) for value in theirs if pair_identity(value)}
    return len(mine) == 1 and len(other) == 1 and mine != other
