"""What the auditor may put on record, and what is read again before it is believed.

A verdict is built from points: the things that must hold for the clause to pass. Each point is
met, unmet, na or unknown. The verdict's status has to follow from its points, so an unknown point
can never end as PASS. A point rests on citations (what a place in an original says or shows) and,
when it claims that something holds everywhere or is nowhere, on the places that were searched.

Nothing here judges whether a point is right. It checks that quotations read back from the
originals, that searched places were in fact looked at, and that the status follows from the points.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Any

from auditor.originals import SPREADSHEETS, WORD, Original, Unreadable, cell_name, parse_cell, parse_clip, parse_range, squeeze

STATUSES = ("PASS", "NG", "NA", "UNABLE")
RESULTS = ("met", "unmet", "na", "unknown")
STATE = Path(".audit")
NUMBER = re.compile(r"(?:[+\-−±][ \t]*)?(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)(?:[Ee][+\-]?\d+)?(?:[ \t]*[%％‰])?")


def _quoted(text: str) -> str:
    """Keep number boundaries before removing spaces, including between adjacent cells."""
    return squeeze(NUMBER.sub(r"\0\g<0>\0", text))


def visual_readings(blocks: list[dict[str, Any]]) -> set[tuple[Any, ...]]:
    """Include values used to exclude an object, tied to the same table, field and image."""
    return {
        (obj, key, b["file"], b["where"], b["section"], parse_clip(b.get("clip")), tuple(map(squeeze, numbers)))
        for b in blocks
        if b.get("clip") or b["where"].startswith("image:")
        for obj, *cells in b["rows"]
        for key, (result, quote) in zip(b["checks"], cells, strict=True)
        if result in ("met", "unmet", "na") and isinstance(quote, str) and (numbers := NUMBER.findall(quote))
    }


_ORDINAL_PREFIX_RE = re.compile(r"第\s*\d+\s*[行页组项条份张处]")


def _cell_number_forms(obj: str, quote: Any) -> set[tuple[str, ...]]:
    if not isinstance(quote, str):
        return set()
    nums = tuple(map(squeeze, NUMBER.findall(quote)))
    if not nums:
        return set()
    forms = {nums}
    obj_nums = tuple(map(squeeze, NUMBER.findall(_ORDINAL_PREFIX_RE.sub("", obj))))
    for k in range(len(obj_nums)):
        prefix = obj_nums[k:]
        if prefix and len(nums) > len(prefix) and nums[: len(prefix)] == prefix:
            forms.add(nums[len(prefix) :])
    return forms


def _overlap_ratio(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    smaller = min(max(1e-9, (a[2] - a[0]) * (a[3] - a[1])), max(1e-9, (b[2] - b[0]) * (b[3] - b[1])))
    return (ix * iy) / smaller


def visual_block_supported(block: dict[str, Any], side_blocks: list[dict[str, Any]], *, require_all_checks: bool = False) -> bool:
    """Whether an independent blind reading ``side_blocks`` corroborates every row and number of ``block``."""
    rows = block.get("rows") or []
    if not rows:
        return True
    b_clip = parse_clip(block.get("clip"))
    if b_clip is None:
        candidates = [
            sb for sb in side_blocks if sb["file"] == block["file"] and sb["where"] == block["where"] and parse_clip(sb.get("clip")) is None and sb["section"] == block["section"] and sb.get("rows")
        ]
    else:
        matched = [
            (s_clip, sb)
            for sb in side_blocks
            if sb["file"] == block["file"] and sb["where"] == block["where"] and sb.get("rows") and (s_clip := parse_clip(sb.get("clip"))) is not None and _overlap_ratio(b_clip, s_clip) >= 0.4
        ]
        matched.sort(key=lambda pair: (pair[0][1], pair[0][0]))
        candidates = [sb for _, sb in matched]
    if not candidates or len({tuple(sb["checks"]) for sb in candidates}) != 1:
        return False
    side_checks = candidates[0]["checks"]
    side_rows = [row for sb in candidates for row in sb["rows"]]
    if len(side_rows) != len(rows):
        return False
    if require_all_checks and len(side_checks) != len(block["checks"]):
        return False
    used_side_cols: set[int] = set()
    for t_idx in range(len(block["checks"])):
        has_numbers = any(row[t_idx + 1][0] in ("met", "unmet", "na") and bool(_cell_number_forms(row[0], row[t_idx + 1][1])) for row in rows)
        if not has_numbers and not require_all_checks:
            continue
        matched_col = None
        for s_idx in range(len(side_checks)):
            if s_idx in used_side_cols:
                continue
            ok = True
            for t_row, s_row in zip(rows, side_rows, strict=True):
                t_res, t_quote = t_row[t_idx + 1]
                s_res, s_quote = s_row[s_idx + 1]
                if t_res != s_res:
                    ok = False
                    break
                if t_res in ("met", "unmet", "na"):
                    t_forms = _cell_number_forms(t_row[0], t_quote)
                    s_forms = _cell_number_forms(s_row[0], s_quote)
                    if (t_forms or s_forms) and not (t_forms & s_forms):
                        ok = False
                        break
            if ok:
                matched_col = s_idx
                break
        if matched_col is None:
            return False
        used_side_cols.add(matched_col)
    return True


@lru_cache(maxsize=32)
def _delivered(log: Path, cwd: Path, modified_ns: int) -> set[str]:
    """Image paths and complete text readings delivered by Pi in this session."""
    requests: dict[str, str] = {}
    delivered: set[str] = set()
    with log.open("rb") as stream:
        for line in stream:
            if b'"tool_execution_' not in line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue  # the session may still be writing
            if event.get("toolName") == "bash" and event["type"] == "tool_execution_end":
                for part in event["result"]["content"]:
                    text = part.get("text", "")
                    for start in re.finditer(r"〔查阅 (\d+) 共 (\d+) 字〕\n", text):
                        if text.startswith("〔查阅结束〕", start.end() + int(start[2])):
                            delivered.add(start[1])
            if event.get("toolName") != "read":
                continue
            key = event["toolCallId"]
            if event["type"] == "tool_execution_start" and event.get("args", {}).get("path"):
                requests[key] = str((cwd / event["args"]["path"]).resolve())
            elif event["type"] == "tool_execution_end" and key in requests and not event.get("isError"):
                if any(part.get("type") == "image" for part in event["result"]["content"]):
                    delivered.add(requests[key])
    return delivered


def _rects_cover(rects: list[tuple[float, float, float, float]], target: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)) -> bool:
    """Whether the union of ``rects`` covers ``target`` in normalized page coordinates."""
    if not rects:
        return False
    tx0, ty0, tx1, ty1 = target
    xs = sorted({tx0, tx1, *(min(tx1, max(tx0, float(x))) for r in rects for x in (r[0], r[2]))})
    ys = sorted({ty0, ty1, *(min(ty1, max(ty0, float(y))) for r in rects for y in (r[1], r[3]))})
    for xa, xb in zip(xs, xs[1:]):
        if xb - xa <= 1e-6:
            continue
        mx = (xa + xb) / 2
        for ya, yb in zip(ys, ys[1:]):
            if yb - ya <= 1e-6:
                continue
            my = (ya + yb) / 2
            if not any(r[0] - 1e-6 <= mx <= r[2] + 1e-6 and r[1] - 1e-6 <= my <= r[3] + 1e-6 for r in rects):
                return False
    return True


def _spans(regions: list[dict[str, str]]) -> dict[tuple[str, str, str], list[str]]:
    spans: dict[tuple[str, str, str], list[str]] = {}
    for r in regions:
        spans.setdefault((r["file"], r["where"], r["section"]), []).append(r["clip"])
    return spans


def _covers_spans(clips: list[tuple[float, float, float, float]], spans: list[str]) -> bool:
    return all((target := parse_clip(span)) and _rects_cover(clips, target) for span in spans)


def _location(block: dict[str, Any]) -> tuple[Any, ...]:
    return block["file"], block["where"], parse_clip(block.get("clip"))


def _lines(path: Path) -> list[Any]:
    if not path.is_file():
        return []
    found = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            found.append(json.loads(line))
        except ValueError:
            continue
    return found


class Task:
    """One work directory: clauses, the batch's originals, what was looked at and what was recorded."""

    def __init__(self, work: Path | str | None = None) -> None:
        # The auditors of one batch share a working directory, so their prompts start alike;
        # each one's own records are kept where AUDIT_WORK points.
        self.work = Path(work if work is not None else os.environ.get("AUDIT_WORK") or ".")
        try:
            files = json.loads((self.work / "files.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise Unreadable("当前目录不是审核工作目录（缺少 files.json）") from None
        self.files: dict[str, Path] = {item["name"]: self.work / item["path"] for item in files}
        # The clause that may be put on record here; a reader's directory has none.
        self.clauses: list[str] = (self.work / "clause.txt").read_text(encoding="utf-8").split() if (self.work / "clause.txt").is_file() else []
        self.state = self.work / STATE
        assignment = self.work / "clauses.json"
        self.target = json.loads(assignment.read_text(encoding="utf-8")).get("file") if assignment.exists() else None
        # read, audit, focus, challenge or arbitrate: which pass of the work a record belongs to.
        self.phase = os.environ.get("AUDIT_PHASE", "audit")
        self.reread = os.environ.get("AUDIT_REREAD") == "1"
        # The passes whose reading this auditor answers for: its own, and those of the session it carries on.
        self.answers_for = set((os.environ.get("AUDIT_ANSWERS_FOR") or self.phase).split(",")) | {self.phase}
        # What is derived from the originals (renders, transcriptions) is shared by every auditor of the batch.
        self.cache = Path(os.environ.get("AUDIT_CACHE") or self.work / "scratch")
        self.dossier = Path(os.environ.get("AUDIT_DOSSIER") or self.state / "notes.jsonl")
        # Only reader observations enter the frozen batch dossier.
        self.snapshot = Path(os.environ.get("AUDIT_SNAPSHOT") or self.dossier)
        self._originals: dict[str, Original] = {}
        self.receipt: str | None = None

    def name(self, file: str) -> str:
        """A file's name in files.json, given that name or its path."""
        if file in self.files:
            return file
        for known, path in self.files.items():
            if Path(file) == path or Path(file).name == known or Path(file).name == path.name:
                return known
        raise Unreadable(f"本批没有这份原件：{file}。按任务说明的文件清单逐一填写实际文件名，不能用 * 或清单文件本身代替原件。")

    def original(self, file: str) -> Original:
        name = self.name(file)
        if name not in self._originals:
            self._originals[name] = Original(self.files[name], self.cache, include_ocr=not self.reread)
        return self._originals[name]

    def _append(self, name: str, entry: dict[str, Any]) -> None:
        self.state.mkdir(exist_ok=True)
        with (self.state / name).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")

    # What was looked at

    def saw(self, file: str, **place: Any) -> None:
        """Record that a place was put in front of the auditor."""
        if self.receipt:
            place["receipt"] = self.receipt
        self._append("seen.jsonl", {"file": self.name(file), "phase": self.phase, **place})

    def _seen(self, name: str) -> list[dict[str, Any]]:
        seen = []
        delivered: dict[str, set[str]] = {}
        for entry in _lines(self.state / "seen.jsonl"):
            if entry.get("file") != name or entry.get("phase") not in self.answers_for:
                continue
            if entry["kind"] in ("render", "image") or "receipt" in entry:
                phase = entry["phase"]
                if phase not in delivered:
                    logs = (self.work / "logs" / f"{step}.jsonl" for step in (phase, f"{phase}-close"))
                    delivered[phase] = {item for log in logs if log.is_file() for item in _delivered(log, self.cache.parent, log.stat().st_mtime_ns)}
                if (entry.get("receipt") or entry.get("path")) not in delivered[phase]:
                    continue
            seen.append(entry)
        return seen

    def _inspected(self) -> bool:
        return any(entry["kind"] not in ("find", "pictures", "transcription") for name in self.files for entry in self._seen(name))

    def looked(self, file: str, where: str, *, visual: bool = False, absence: bool = False) -> str | None:
        """None when ``where`` in ``file`` was looked at in full; otherwise what is missing."""
        name = self.name(file)
        original = self.original(name)
        # Each auditor answers for what it looked at itself, not for what an earlier pass read.
        seen = self._seen(name)
        where = where.strip()
        kind, _, rest = where.partition(":")
        if visual and kind not in {"page", "pages", "image"}:
            return "视觉覆盖要写实际查看的页面或图片"
        if kind == "find":
            return None if any(entry.get("kind") == "find" and squeeze(str(entry.get("text"))) == squeeze(rest) for entry in seen) else f"没有在这份文件里查找过「{rest}」"
        if kind in ("page", "pages"):
            match = re.fullmatch(r"(\d+)(?:-(\d+))?|\*", rest)
            if not match:
                return f"位置写法不对：{where}（应如 page:3、page:1-12、page:*）"
            first, last = (1, original.pages) if rest == "*" else (int(match.group(1)), int(match.group(2) or match.group(1)))
            if not 1 <= first <= last <= original.pages:
                return f"没有这些页：{where}（共 {original.pages} 页）"
            read = {entry["page"] for entry in seen if entry.get("kind") == "render" and not entry.get("clip")}
            clips_by_page: dict[int, list[tuple[float, float, float, float]]] = {}
            for entry in seen:
                if entry.get("kind") == "render" and entry.get("clip"):
                    ec = entry["clip"]
                    if isinstance(ec, (list, tuple)) and len(ec) == 4:
                        clips_by_page.setdefault(entry["page"], []).append((float(ec[0]), float(ec[1]), float(ec[2]), float(ec[3])))
            for page_num, rects in clips_by_page.items():
                if _rects_cover(rects):
                    read.add(page_num)
            if not visual:
                read.update(entry["page"] for entry in seen if entry.get("kind") == "page")
                slices = [entry for entry in seen if entry.get("kind") == "text_slice"]
                for page in {entry["page"] for entry in slices}:
                    reach = 0
                    for part in sorted((entry for entry in slices if entry["page"] == page), key=lambda entry: entry["start"]):
                        if part["start"] > reach:
                            break
                        reach = max(reach, part["end"])
                        if reach == part["total"]:
                            read.add(page)
                            break
            missing = [page for page in range(first, last + 1) if page not in read]
            return f"第 {'、'.join(map(str, missing[:20]))} 页没有整页看过（结构证据需读完页内原文或看全页；视觉证据只算整页渲染）" if missing else None
        if where == "pictures":
            return None if any(entry.get("kind") == "pictures" for entry in seen) else "没有列出过这份文件的内嵌图片和图形（look pictures）"
        if kind == "image":
            return None if any(entry.get("kind") == "image" and entry.get("name") == rest and not entry.get("clip") for entry in seen) else f"没有取出看过整张图片 {rest}"
        if where == "paragraphs" and original.suffix in WORD:
            read = {number for entry in seen if entry.get("kind") == "paragraphs" for number in range(entry["start"], entry["end"] + 1)}
            return None if all(number in read for number in range(1, len(original.paragraphs) + 1)) else "段落没有读完（look paragraphs 读到末尾才算）"
        if kind == "table" and rest.isdigit() and original.suffix in WORD:
            if not 1 <= int(rest) <= len(original.tables):
                return f"没有表 {rest}"
            read = {number for entry in seen if entry.get("kind") == "table" and entry.get("table") == int(rest) for number in range(entry["start"], entry["end"] + 1)}
            return None if all(number in read for number in range(1, len(original.tables[int(rest) - 1]) + 1)) else f"表 {rest} 没有读完"
        if "!" in where and original.suffix in SPREADSHEETS:
            sheet_name, _, area = where.rpartition("!")
            sheet = original.sheet(sheet_name)
            if not sheet.rows:
                return None if area == "*" and any(entry.get("kind") == "empty_sheet" and entry.get("sheet") == sheet_name for entry in seen) else "没有查看此工作表的单元格范围"
            r1, c1, r2, c2 = (1, 1, sheet.rows, sheet.columns) if area == "*" else parse_range(area)
            if r2 > sheet.rows or c2 > sheet.columns:
                return f"声明的范围 {where} 超过本表实际行列"
            if absence:
                unresolved = sheet.formulas.keys() | sheet.rich_cells
                for top, left, bottom, right in sheet.merged:
                    if (top, left) in unresolved and top <= r2 and left <= c2 and bottom >= r1 and right >= c1:
                        unresolved.add((max(top, r1), max(left, c1)))
                if unknown := next(((row, col) for row, col in unresolved if r1 <= row <= r2 and c1 <= col <= c2), None):
                    return f"{sheet_name}!{cell_name(*unknown)} 的值未知。请缩小到能证实缺项的范围或记 unknown"
            areas = [entry["area"] for entry in seen if entry.get("kind") == "cells" and entry.get("sheet") == sheet_name]
            for row in range(r1, r2 + 1):
                reach = c1
                for _top, left, _bottom, right in sorted((area for area in areas if area[0] <= row <= area[2]), key=lambda area: area[1]):
                    if left <= reach:
                        reach = max(reach, right + 1)
                if reach <= c2:
                    return f"「{sheet_name}」第 {row} 行没有读全（声明的范围是 {where}）"
            return None
        return f"位置写法不对：{where}（应如 工作表名!A5:Q250、工作表名!*、page:1-12、paragraphs、table:1、pictures、image:名称、find:文字）"

    # Citations

    def _visual(self, name: str, where: str, clip: str | None) -> str | None:
        if clip is None:
            return self.looked(name, where, visual=True)
        if not isinstance(clip, str) or not re.fullmatch(r"page:\d+", where):
            return "clip 只能写实际查看的页面区域"
        try:
            region = parse_clip(clip)
        except Unreadable as error:
            return str(error)
        if not region or region == (0.0, 0.0, 1.0, 1.0):
            return "clip 须指定局部区域。整页只能证明看过全页"
        clips = [tuple(entry["clip"]) for entry in self._seen(name) if entry["kind"] == "render" and entry["page"] == int(where[5:]) and entry.get("clip") and entry["clip"] != [0.0, 0.0, 1.0, 1.0]]
        if not _rects_cover(clips, region):
            return f"请用 read 打开覆盖 {where} {clip} 的裁片。生成图片、查看整页或转写不能证明已看过局部图"
        return None

    def _inspected_detail(self, block: dict[str, Any]) -> bool:
        """A re-opened whole image or an unrelated small crop does not settle a disputed reading."""
        target = parse_clip(block.get("clip")) or (0.0, 0.0, 1.0, 1.0)
        clips = []
        for item in self._seen(block["file"]):
            if item["kind"] not in ("image", "render") or not item.get("clip"):
                continue
            where = f"image:{item['name']}" if item["kind"] == "image" else f"page:{item['page']}"
            rect = tuple(item["clip"])
            if where == block["where"] and not _rects_cover([rect], target):
                clips.append(rect)
        return _rects_cover(clips, target)

    def citation(self, item: Any, *, dossier_lead: bool = False) -> dict[str, Any] | str:
        """The citation as recorded, or why it is refused."""
        if not isinstance(item, dict) or not all(isinstance(item.get(key), str) and item[key].strip() for key in ("file", "where", "quote")):
            return "每项证据要有 file、where、quote"
        where, quote = item["where"].strip(), item["quote"].strip()
        try:
            name = self.name(item["file"])
            text = self.original(name).text_at(where)
        except Unreadable as error:
            return str(error)
        # A stored citation says "verified": "seen"; one being submitted says "seen": true. Both are the same claim.
        if item.get("seen") is True or item.get("verified") == "seen" or text is None:
            # What is seen (a stamp, a signature, a drawn symbol, a scanned page) has no text to compare.
            if not where.startswith(("page:", "image:")):
                return "所见类证据（seen）只能引用 page: 或 image: 位置；单元格和段落要逐字引用原值"
            if not dossier_lead and (missing := self._visual(name, where, item.get("clip"))):
                return missing
            recorded: dict[str, Any] = {"file": name, "where": where, "quote": quote, "verified": "seen"}
            if isinstance(item.get("clip"), str):
                recorded["clip"] = item["clip"]
            return recorded
        if _quoted(quote) not in _quoted(text):
            return f"{where} 的原文里没有这段引文。该位置原文：{text[:300]!r}"
        return {"file": name, "where": where, "quote": quote, "verified": "text"}

    def exchange_point(self, point: dict[str, Any]) -> dict[str, Any]:
        """Add shared original-location witnesses to the local result only, never action targets."""

        def bound(item: dict[str, Any], kind: str, excerpt: str) -> dict[str, Any]:
            original = self.original(item["file"])
            locator = original.native_locator(item["where"], item.get("clip"))
            if locator is None:
                return item
            source = {"kind": kind, "locator": json.dumps({**locator, "source_sha256": original.sha256}, ensure_ascii=False), "excerpt": excerpt[:500]}
            return {**item, "source": source}

        return {
            **point,
            "evidence": [bound(item, "visual" if item["verified"] == "seen" else "structure", item["quote"]) for item in point["evidence"]],
            "searched": [bound(item, item["kind"], "") for item in point["searched"]],
        }

    # Repeated checks. Object identities and the obligations come from this auditor,
    # never from a production selector or expected counts.

    def _unread(self, name: str, where: str, clip: str | None) -> str | None:
        if missing := self.looked(name, where, visual=bool(clip or where.startswith("image:"))):
            return missing
        return self._visual(name, where, clip) if clip else None

    def _block(self, raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict) or not all(isinstance(raw.get(k), str) and raw[k].strip() for k in ("file", "where", "section")):
            raise Unreadable("每处范围请写 file、where 和 section（独立表或区域）")
        name, where, section = self.name(raw["file"]), raw["where"].strip(), raw["section"].strip()
        checks, rows = raw.get("checks"), raw.get("rows")
        place = {"file": name, "where": where}
        if clip := raw.get("clip"):
            place["clip"] = clip
        seen = bool(clip or where.startswith("image:"))
        if where.startswith("find:") or where == "pictures":
            raise Unreadable("检索清单不能作为逐对象的取值依据")
        if where.startswith(("page:", "pages:")) and not re.fullmatch(r"page:\d+", where):
            raise Unreadable("每处范围请定位到一页，如 page:3")
        if missing := self._unread(name, where, clip):
            raise Unreadable(f"{section} {missing}")
        if "empty" in raw or "unreadable" in raw:
            kind = "empty" if "empty" in raw else "unreadable"
            if not isinstance(raw[kind], str) or not raw[kind].strip() or rows or checks or raw.get("objects") or ("empty" in raw and "unreadable" in raw):
                raise Unreadable(f"{section} 无适用对象写 empty，区域不可辨写 unreadable。仅选一项说明依据，不得同时登记对象")
            if kind == "unreadable" and where.startswith("page:") and not clip:
                raise Unreadable(f"{section} 判断不可辨前，须打开局部裁片并注明 clip")
            return {**place, "section": section, kind: raw[kind].strip(), "objects": [], "checks": [], "rows": []}
        if not isinstance(checks, list) or not checks or not all(isinstance(key, str) and key.strip() for key in checks) or len(checks) != len(set(checks)):
            raise Unreadable(f"{section} 请用 checks 列出不重复的核对项名称")
        if not isinstance(rows, list) or not rows:
            raise Unreadable(f"{section} 请按对象填写 rows，无适用对象写 empty 说明依据，范围未查明时在结论写 remaining 并保留 unknown")
        if not clip and where.startswith("page:") and not self.original(name).page_text(int(where[5:])).strip():
            raise Unreadable(f"{section} 扫描页逐对象登记须打开局部裁片并注明 clip。尚未细查时保留 remaining")
        data = None
        if "!" in where and self.original(name).suffix in SPREADSHEETS:
            sheet, _, area = where.rpartition("!")
            data = self.original(name).sheet(sheet)
            r1, c1, r2, c2 = (1, 1, data.rows, data.columns) if area == "*" else parse_range(area)
        objects: set[str] = set()
        for row in rows:
            if not isinstance(row, list) or len(row) != len(checks) + 1 or not isinstance(row[0], str) or not row[0].strip():
                raise Unreadable(f"{section} 每行须先写对象标识或行号，随后逐项填写 {len(checks)} 个 [结果, 原值或依据]")
            if row[0] in objects:
                raise Unreadable(f"{section} 对象重复：{row[0]}")
            objects.add(row[0])
            source = place
            if data is not None:
                top, left, bottom, right = parse_range(row[0])
                if not (r1 <= top <= bottom <= r2 and c1 <= left <= right <= c2):
                    raise Unreadable(f"{section} 对象 {row[0]} 超出本组范围 {area}")
                source = {"file": name, "where": f"{sheet}!{row[0]}"}
            elif where.startswith("table:"):
                source = {"file": name, "where": f"{where}:{row[0]}"}
            elif where == "paragraphs":
                source = {"file": name, "where": f"paragraph:{row[0]}"}
            for key, cell in zip(checks, row[1:], strict=True):
                if not isinstance(cell, list) or len(cell) != 2 or cell[0] not in (*RESULTS, "pending"):
                    raise Unreadable(f"{section} {row[0]} {key} 缺少结果或证据")
                result, quote = cell
                if data is not None and result in ("met", "unmet") and isinstance(quote, dict) and set(quote) == {"blank"} and isinstance(quote["blank"], str):
                    r, c = parse_cell(quote["blank"])
                    if not (top <= r <= bottom and left <= c <= right) or not self.original(name).blank_cell(data, r, c):
                        raise Unreadable(f"{section} {row[0]} {key} 须指向该对象内已核实的空单元格")
                    continue
                if not isinstance(quote, str) or not quote.strip():
                    raise Unreadable(f"{section} {row[0]} {key} 请引原文。已核实的空单元格用 blank 指定地址")
                if result in ("met", "unmet") and not seen:
                    citation = self.citation({**source, "quote": quote, "seen": seen})
                    if isinstance(citation, str):
                        raise Unreadable(f"{section} {row[0]} {key} {citation}")
                    if citation["verified"] == "seen":
                        raise Unreadable(f"{section} 扫描表的读数须引用实际查看的 clip")
        expected = raw.get("objects")
        if not isinstance(expected, list) or not all(isinstance(obj, str) for obj in expected) or len(expected) != len(objects) or set(expected) != objects:
            raise Unreadable(f"{section} 各行对象须与独立清点的 objects 一一对应，未执行写 pending，已核仍无法判定写 unknown")
        return {**place, "section": section, "checks": checks, "objects": expected, "rows": rows}

    def _regions(self, raw: dict[str, Any]) -> list[dict[str, str]]:
        """Inventory the page before working through its individual tables or row spans."""
        regions, where = raw.get("regions"), raw.get("where")
        if not isinstance(raw.get("file"), str) or not isinstance(where, str) or not re.fullmatch(r"page:\d+", where) or not isinstance(regions, dict) or not regions:
            raise Unreadable("按页清点，写 file、page:页码 的 where 和各区域名称及范围的 regions")
        name = self.name(raw["file"])
        if missing := self.looked(name, where, visual=True):
            raise Unreadable(missing)
        current = _spans(self.regions())
        plan = []
        for section, clip in regions.items():
            if not section.strip() or not isinstance(clip, str) or not (rect := parse_clip(clip)):
                raise Unreadable("regions 逐一列出区域名称和页面上的实际范围")
            if rect == (0.0, 0.0, 1.0, 1.0):
                raise Unreadable("请按独立表格或正文行段清点，不用整页代替局部范围")
            if not _covers_spans([rect], current.get((name, where, section.strip()), [])):
                raise Unreadable(f"{section} 已清点过更大或不同范围。请核实原范围并另列新增区域")
            plan.append({"file": name, "where": where, "section": section.strip(), "clip": clip})
        return plan

    def regions(self) -> list[dict[str, str]]:
        # A later review inherits the work to do, never an earlier auditor's receipt.
        phases = set(self.answers_for)
        if self.phase in ("challenge", "arbitrate") and not self.reread:
            phases.update(("audit", "focus"))
        if self.phase == "arbitrate":
            phases.add("challenge")
        # A blind reader may use the same name for a shorter span. Neither edge can be lost.
        regions = [item["region"] for item in _lines(self.state / "regions.jsonl") if item["phase"] in phases]
        return list({(r["file"], r["where"], r["section"], r["clip"]): r for r in regions}.values())

    def unviewed(self) -> list[str]:
        missing: dict[str, None] = {}
        for region in self.regions():
            name, where, clip = region["file"], region["where"], region["clip"]
            for area in (None, clip):
                if self._visual(name, where, area):
                    missing[f"{name} {where} {area or '全页'}"] = None
        return list(missing)

    def region_gaps(self, blocks: list[dict[str, Any]], regions: list[dict[str, str]]) -> list[str]:
        expected = _spans(regions)
        gaps = []
        for b in blocks:
            key = b["file"], b["where"], b["section"]
            if key not in expected:
                if b.get("clip") and self.original(key[0]).suffix == ".pdf":
                    gaps.append(f"{' '.join(key)} 未在全页 regions 中清点")
                continue
            spans = expected.pop(key)
            if not (clip := parse_clip(b.get("clip"))) or not _covers_spans([clip], spans):
                gaps.append(f"{' '.join(key)} 尚未覆盖 {'、'.join(spans)} 首尾")
        # A second reader may name the same area differently. Such an alias can
        # neither discharge a first-pass area nor collapse two tables into one.
        original: set[tuple[str, str, str]] = set()
        independent: set[tuple[str, str, str]] = set()
        if expected and self.phase == "arbitrate":
            for entry in _lines(self.state / "regions.jsonl"):
                r = entry["region"]
                (independent if entry.get("reread") else original).add((r["file"], r["where"], r["section"]))
        for key, spans in expected.items():
            if key in independent and key not in original:
                areas = [r for b in blocks if (b["file"], b["where"]) == key[:2] and (r := parse_clip(b.get("clip")))]
                if len(areas) >= sum(other[:2] == key[:2] for other in independent) and _covers_spans(areas, spans):
                    continue
            gaps.append(f"{' '.join(key)} {'、'.join(spans)} 尚未逐项核实")
        return gaps

    def _prior(self, source: str, clause: str) -> dict[str, Any]:
        if self.reread:
            raise Unreadable("独立读图请按原件登记，不能沿用别人的读数")
        if source == "first" and self.phase in ("challenge", "arbitrate"):
            previous = self.recorded("focus") or self.recorded("audit")
        elif source == "challenge" and self.phase == "arbitrate":
            previous = self.recorded("challenge")
        else:
            raise Unreadable("质证可回查 first，裁决还可回查 challenge")
        if not previous.get(clause, {}).get("scope"):
            raise Unreadable("该阶段没有可沿用的逐项记录")
        return previous[clause]

    def reviewed(self, source: str) -> list[dict[str, Any]]:
        """Only arbitration compares full records from both sessions."""
        if self.phase != "arbitrate" or len(self.clauses) != 1:
            raise Unreadable("只能在裁决时读回双方的原记录")
        return self._prior(source, self.clauses[0])["scope"]

    def _replace_rows(self, change: dict[str, Any], staged: list[dict[str, Any]]) -> dict[str, Any]:
        """Re-check whole objects under their original checks. Never edit a result in isolation."""
        if set(change) != {"scope_from", "file", "where", "section", "rows"} or len(self.clauses) != 1:
            raise Unreadable("订正原行仅写 scope_from、file、where、section 和 rows。对象或核对项有变化时请重新登记整组")

        def same(b: dict[str, Any]) -> bool:
            return all(b[k] == change[k] for k in ("file", "where", "section"))

        prior = next(filter(same, self._prior(change["scope_from"], self.clauses[0])["scope"]), None)
        if not prior:
            raise Unreadable("原文件、位置和区域没有对应记录")
        block = next(filter(same, reversed(self.scopes() + staged)), prior)
        rows = change["rows"]
        if block["checks"] != prior["checks"] or block["objects"] != prior["objects"]:
            raise Unreadable("对象或核对项已变化，请重新登记整组")
        if not isinstance(rows, list) or not rows or any(not isinstance(row, list) or not row or row[0] not in block["objects"] for row in rows):
            raise Unreadable("须在原文件、位置和区域内用原对象标识提交订正后的整行")
        updates = {row[0]: row for row in rows}
        if len(rows) != len(updates):
            raise Unreadable("同一对象只提交一次订正")
        return {**block, "rows": [updates.get(row[0], row) for row in block["rows"]]}

    def add_scope(self, raw: Any) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        for block in raw if isinstance(raw, list) else [raw]:
            if isinstance(block, dict) and "regions" in block:
                for region in self._regions(block):
                    self._append("regions.jsonl", {"phase": self.phase, "region": region, "reread": self.reread})
            else:
                if isinstance(block, dict) and "scope_from" in block:
                    block = self._replace_rows(block, blocks)
                blocks.append(self._block(block))
        # An unlisted name would leave an orphan draft when the auditor corrects it.
        regions = self.regions()
        for block in blocks:
            if block.get("clip") and self.original(block["file"]).suffix == ".pdf":
                names = [r["section"] for r in regions if (r["file"], r["where"]) == (block["file"], block["where"])]
                if block["section"] not in names:
                    raise Unreadable(f"{block['where']} 请用已清点的区域名 {names}。若为新增区域，先用 regions 清点")
        for block in blocks:
            self._append("scope.jsonl", {"phase": self.phase, "block": block})
        return blocks

    def scopes(self, base: tuple[dict[str, Any], ...] = ()) -> list[dict[str, Any]]:
        latest = {(b["file"], b["where"], b["section"]): b for b in base}
        for record in _lines(self.state / "scope.jsonl"):
            if record["phase"] in self.answers_for:
                block = record["block"]
                latest[(block["file"], block["where"], block["section"])] = block
        return list(latest.values())

    def progress(self, verdict: dict[str, Any] | None) -> tuple[Counter[tuple[Any, ...]], dict[tuple[Any, ...], bool]]:
        """Track partial views separately. They do not close a region or extend the budget."""
        coverage: Counter[tuple[Any, ...]] = Counter()
        partial: dict[tuple[Any, ...], bool] = {}
        regions = self.regions()
        recorded = verdict or {}
        own = tuple(b for i, b in enumerate(recorded.get("scope", ()), 1) if i not in recorded.get("unreviewed_scope", ()))
        for raw in self.scopes(own):
            block = self._block(raw)
            location = _location(block)
            targets = [r for r in regions if (r["file"], r["where"], r["section"]) == (block["file"], block["where"], block["section"])]
            if self.region_gaps([block], targets):
                clip = parse_clip(block.get("clip"))
                if clip and any((rect := parse_clip(target["clip"])) and _rects_cover([rect], clip) for target in targets):
                    for obj, *cells in block["rows"]:
                        for check, (result, _) in zip(block["checks"], cells, strict=True):
                            partial[location, block["section"], obj, check] = result != "pending"
                continue
            # Checking a pending condition and resolving an uncertainty are distinct advances.
            credit = 1 + sum(1 if cell[0] == "unknown" else 2 for row in block["rows"] for cell in row[1:] if cell[0] != "pending")
            coverage[location] = max(credit, coverage[location])
        # A new name for the same crop cannot turn it into a complete location.
        for location in {key[0] for key in partial}:
            coverage.pop(location, None)
        return coverage, partial

    @staticmethod
    def unfinished_locations(verdict: dict[str, Any], credited: Counter[tuple[Any, ...]]) -> int:
        """Only verified locations with an outstanding check, never new labels or unread plans."""
        blocks = verdict.get("scope", ())
        checks = {name for b in blocks for name in b["checks"]}
        pending = set()
        for block in blocks:
            location = _location(block)
            if not block["rows"] or credited[location] <= 1:
                continue
            if checks.difference(block["checks"]) or any(cell[0] == "pending" for row in block["rows"] for cell in row[1:]):
                pending.add(location)
        return len(pending)

    def unlisted_pages(self, blocks: list[dict[str, Any]]) -> list[int]:
        if not self.target or (original := self.original(self.target)).suffix != ".pdf":
            return []
        pages = {b["where"] for b in blocks if b["file"] == self.target}
        return [n for n in range(1, original.pages + 1) if f"page:{n}" not in pages]

    @staticmethod
    def scope_outcomes(blocks: list[dict[str, Any]]) -> dict[str, Counter[str]]:
        outcomes: dict[str, Counter[str]] = {}
        for block in blocks:
            for row in block["rows"]:
                for key, cell in zip(block["checks"], row[1:], strict=True):
                    outcomes.setdefault(key, Counter())[cell[0]] += 1
        return outcomes

    @staticmethod
    def missing_checks(blocks: list[dict[str, Any]]) -> tuple[set[str], list[str]]:
        """Return outstanding checks with their full locations, grouping identical lists once."""
        gaps: dict[tuple[str, ...], list[str]] = {}
        for check in sorted({name for block in blocks for name in block["checks"]}):
            places = []
            for block in blocks:
                if not block["rows"]:
                    continue
                if check in block["checks"]:
                    column = block["checks"].index(check) + 1
                    if all(row[column][0] != "pending" for row in block["rows"]):
                        continue
                places.append(f"{block['file']} {block['where']} {block['section']}")
            if places:
                gaps.setdefault(tuple(places), []).append(check)
        return {key for checks in gaps.values() for key in checks}, [f"「{'」「'.join(checks)}」未核：{'、'.join(places)}" for places, checks in gaps.items()]

    def _coverage(self, verdict: dict[str, Any], points: list[dict[str, Any]], *, saved: bool) -> dict[str, Any]:
        raw = verdict.get("scope")
        source = verdict.get("scope_from")
        if source and str(verdict.get("single") or "").strip() and not self.reread:
            try:
                prior = self._prior(source, verdict["clause"])
            except Unreadable as error:
                if "没有可沿用的逐项记录" not in str(error):
                    raise
                prior = {}
        else:
            prior = self._prior(source, verdict["clause"]) if source else {}
        base = tuple(prior.get("scope", ()))
        drafted = [] if saved else self.scopes(base)
        if drafted and raw is not None:
            raise Unreadable("已有逐组登记。请用 look scope - 更正相关区域，提交结论时省略 scope")
        if raw is None:
            raw = drafted
        if not isinstance(raw, list):
            raise Unreadable("scope 必须是逐表记录。可用 look scope - 分段提交，结论中省略 scope")
        if not all(isinstance(verdict.get(key, ""), str) for key in ("single", "remaining")):
            raise Unreadable("single 或 remaining 只写一段字符串，不用数组或对象。不适用的字段直接省略")
        single, remaining = (verdict.get(key, "").strip() for key in ("single", "remaining"))
        # A partial review can carry prior groups forward, never clear a gap it did not inspect.
        blocks = []
        unreviewed = []
        for i, block in enumerate(raw, 1):
            if block in base and (remaining or not prior.get("remaining")) and self._unread(block["file"], block["where"], block.get("clip")):
                blocks.append(block)
                unreviewed.append(i)
            else:
                blocks.append(self._block(block))
        if unreviewed:
            if not self._inspected():
                raise Unreadable("定向复查也须先回查原件")
            if self.phase == "arbitrate":
                other = self._prior("challenge" if source == "first" else "first", verdict["clause"])
                if (other.get("remaining") and not remaining) or any(blocks[i - 1] not in other["scope"] for i in unreviewed):
                    raise Unreadable("须亲自回查两次审核有分歧或未查完的范围")
        regions = verdict.get("regions", []) if saved and remaining else self.regions()
        needs = {p["each"]: p for p in points if p.get("each")}
        if single and (blocks or needs or regions or remaining):
            raise Unreadable("已有逐项登记或剩余范围，不能写 single。请逐项核实，尚未完成时用 remaining 说明")
        if len(needs) != sum(bool(p.get("each")) for p in points):
            raise Unreadable("每个 each 标识只能对应一个汇总要点")
        if saved and not remaining and (latest_raw := self.scopes(tuple(blocks))) != blocks:
            latest = [self._block(b) for b in latest_raw]
            latest_outcomes = self.scope_outcomes(latest)
            latest_missing, latest_outstanding = self.missing_checks(latest)
            latest_unknown = any(b.get("unreadable") for b in latest) or any("unknown" in r for r in latest_outcomes.values())
            if (
                (latest and not latest_outcomes and verdict["status"] == "PASS")
                or latest_outcomes.keys() != needs.keys()
                or latest_outstanding
                or self.region_gaps(latest, regions)
                or (latest_unknown and not any(p["result"] == "unknown" for p in points))
                or any(
                    next(r for r in ("unmet", "unknown", "met", "na") if r in results or (r == "unknown" and key in latest_missing)) != needs[key]["result"] for key, results in latest_outcomes.items()
                )
            ):
                raise Unreadable("逐项记录已变化，须重新提交结论")
        outcomes = self.scope_outcomes(blocks)
        if blocks and not outcomes and verdict["status"] == "PASS":
            raise Unreadable("未找到适用对象不能据此判定通过")
        checks = outcomes.keys()
        if checks != needs.keys():
            raise Unreadable(f"每个 checks 名称应对应一个汇总要点的 each。尚缺 {sorted(checks - needs.keys())}，未登记 {sorted(needs.keys() - checks)}")
        if len({(b["file"], b["where"], b["section"]) for b in blocks}) != len(blocks):
            raise Unreadable("同一范围不得重复申报")
        missing_checks, outstanding = self.missing_checks(blocks)
        for key, results in outcomes.items():
            result = next(r for r in ("unmet", "unknown", "met", "na") if r in results or (r == "unknown" and key in missing_checks))
            if result != needs[key]["result"]:
                raise Unreadable(f"「{key}」的逐项记录与汇总不一致。请回查原件，先把遗漏或订正的事实登记到相应对象，再更新汇总。现有明细只支持 {result}")
        unknown = remaining or any(b.get("unreadable") for b in blocks) or any("unknown" in results for results in outcomes.values())
        if unknown and not any(p["result"] == "unknown" for p in points):
            raise Unreadable("存在未决对象，须单列 unknown 说明影响和核实办法")
        coverage: dict[str, Any] = {k: v for k, v in (("scope", blocks), ("single", single), ("remaining", remaining)) if v}
        if unreviewed:
            coverage.update(scope_from=source, unreviewed_scope=unreviewed)
        if regions:
            coverage["regions"] = regions
        gaps = self.region_gaps(blocks, regions) + outstanding
        if self.phase == "arbitrate" and visual_readings(blocks):
            second = self.recorded("challenge").get(verdict["clause"], {})
            if second.get("reread"):
                first = self._prior("first", verdict["clause"])
                first_scope = first["scope"]
                second_scope = second.get("scope", [])
                agreed = visual_readings(first_scope) & visual_readings(second_scope)
                for block in blocks:
                    disputed = visual_readings([block]) - agreed
                    if disputed and not (visual_block_supported(block, first_scope) and visual_block_supported(block, second_scope)) and not self._inspected_detail(block):
                        objects = "、".join(sorted({row[0] for row in disputed}))
                        span = f"（保持 scope 的 clip={block['clip']} 不变，分两片以上局部放大覆盖整个 {block['clip']}）" if block.get("clip") else ""
                        gaps.append(f"{block['where']} {block['section']} {objects} 的读数未获双方独立支持。请分片放大并用 read 看完该区{span}，不能辨读的保留 unknown")
        if gaps:
            if not remaining:
                raise Unreadable("请先核实各处范围。" + "；".join(gaps))
            coverage["unassessed_regions"] = gaps
        if self.target and not single:
            if not remaining and not any(block["file"] == self.target for block in blocks):
                raise Unreadable("请用 look scope - 逐对象登记目标文件。只要求存在或仅审单个对象时用 single 说明条文依据")
            missing = self.unlisted_pages(blocks)
            if missing and not remaining:
                raise Unreadable(f"未逐项说明第 {missing[:20]} 页。请用 look scope - 分段列出对象。没有适用对象写 empty，回看后仍不可辨写 unreadable")
            for page in missing:
                gap = "unseen_pages" if self.looked(self.target, f"page:{page}") else "unassessed_pages"
                coverage.setdefault(gap, []).append(page)
        return coverage

    def _point(self, point: Any) -> tuple[dict[str, Any] | None, list[str]]:
        if not isinstance(point, dict) or not isinstance(point.get("need"), str) or not point["need"].strip():
            return None, ["每个要点要有 need（条款要求的一件事）"]
        problems: list[str] = []
        result = point.get("result")
        if result not in RESULTS:
            problems.append(f"result 只能是 {' / '.join(RESULTS)}")
        evidence = point.get("evidence") or []
        searched = point.get("searched") or []
        if not isinstance(evidence, list) or not isinstance(searched, list) or len(evidence) > 20 or len(searched) > 60:
            return None, [f"要点「{point['need'][:30]}」：evidence 最多 20 项，searched 最多 60 项。只留最能说明问题的几项，其余写进 why"]
        cited = []
        for number, item in enumerate(evidence, 1):
            outcome = self.citation(item)
            if isinstance(outcome, str):
                problems.append(f"第 {number} 项证据：{outcome}")
            else:
                cited.append(outcome)
        basis = point.get("basis", "absence" if searched or not cited else "observed")
        scope = point.get("scope")
        looked = []
        for item in searched:
            if not isinstance(item, dict) or not isinstance(item.get("file"), str) or not isinstance(item.get("where"), str):
                problems.append("searched 的每一项要有 file 和 where")
                continue
            kind = item.get("kind", "visual" if item["where"].startswith("image:") else "structure")
            if kind not in ("structure", "visual"):
                problems.append("searched 的 kind 应为 structure 或 visual")
                continue
            try:
                name, where = self.name(item["file"]), item["where"].strip()
                absence = result == "unmet" and basis == "absence" and scope != "batch"
                missing = self.looked(name, where, visual=kind == "visual", absence=absence)
                search = {"file": name, "where": where, "kind": kind}
                if not missing and absence and "!" in where and not where.startswith(("find:", "image:")) and (original := self.original(name)).suffix in SPREADSHEETS:
                    tab, _, area = where.rpartition("!")
                    sheet = original.sheet(tab)
                    r1, c1, r2, c2 = (1, 1, sheet.rows, sheet.columns) if area == "*" else parse_range(area)
                    if drawn := original.drawing_in(sheet, r1, c1, r2, c2):
                        if sheet.anchor(r1, c1) == sheet.anchor(r2, c2):
                            missing = f"{tab}!{drawn} 有图形。请核实原图并写视觉范围，读不清记 unknown"
                        else:
                            search["drawing"] = f"{tab}!{drawn}"
                looked.append(search)
            except Unreadable as error:
                missing = str(error)
            if missing:
                problems.append(f"声明查过 {item['file']} {item['where']}，但{missing}")
        if result == "met" and not cited:
            problems.append("met 至少要一项能在原件定位的证据")
        if scope is not None and scope not in ("file", "batch"):
            problems.append("scope 只能是 file 或 batch")
        if result == "unmet":
            if basis == "absence":
                real_files = {x["file"] for x in looked if not x["where"].startswith("find:") and x["where"] != "pictures"}
                touched_files = {x["file"] for x in looked}
                if not real_files:
                    problems.append(
                        "断言缺项要查完条款要求的原件范围；关键词未命中或图片目录不能证明缺失。跨文件缺件应逐份核实相关原件的文件身份，在 searched 中列出实际读过的表头或页面范围。查不全记 unknown。"
                    )
                elif only_keywords := sorted(touched_files - real_files):
                    problems.append(f"在 {'、'.join(only_keywords)} 上只做过关键词检索或图片清单，不能据此排除或断言缺失；请读取各候选原件的表头/页面以核实身份，或记为 unknown。")
                if scope == "batch" and (unchecked := sorted(set(self.files) - real_files)):
                    problems.append(f"跨文件断言本批缺件（scope: batch）须逐份读取本批全部候选原件的表头或页面核实身份，尚未实际读取：{'、'.join(unchecked)}；查不全记 unknown。")
            elif basis != "observed" or not cited:
                problems.append("直接违反要有可定位证据；缺项应写 basis: absence 并列出完整查过的范围")
        if result in ("unknown", "na") and not str(point.get("why") or "").strip():
            problems.append(f"{result} 要写 why：为什么确定不了，或为什么不适用")
        fix = str(point.get("fix") or "").strip()
        verify = str(point.get("verify") or "").strip()
        if result == "unmet" and not fix:
            problems.append("unmet 要写 fix：说明有依据的下一步；不知道哪一侧有误时只建议核对")
        if result == "unknown" and not verify:
            problems.append("unknown 要写 verify：该回到原件哪里取证，或还需澄清哪句条文；不能指派供应商整改")
        if problems:
            return None, [f"要点「{point['need'][:30]}」：{problem}" for problem in problems]
        recorded = {"need": point["need"].strip(), "result": result, "why": str(point.get("why") or "").strip(), "evidence": cited, "searched": looked}
        if "each" in point:
            if not isinstance(point["each"], str) or not point["each"].strip():
                return None, ["each 须写 checks 中的一个名称"]
            recorded["each"] = point["each"].strip()
        if result == "unmet":
            recorded.update(basis=basis, fix=fix)
            if scope:
                recorded["scope"] = scope
        elif result == "unknown":
            recorded["verify"] = verify
        return recorded, []

    def check(self, verdict: Any, *, saved: bool = False) -> tuple[dict[str, Any] | None, list[str]]:
        """The verdict as it will be recorded, or why it is refused."""
        if not isinstance(verdict, dict):
            return None, ["结论应是一个对象：clause、status、reason、points"]
        problems: list[str] = []
        if self.phase in ("challenge", "arbitrate") and not self._inspected():
            problems.append("质证和裁决须亲自回查原件。请读取相关位置或用 read 打开原图。")
        clause, status, reason = verdict.get("clause"), verdict.get("status"), verdict.get("reason")
        if clause not in self.clauses:
            problems.append(f"没有这条条款：{clause}；本次条款：{'、'.join(self.clauses)}")
        if status not in STATUSES:
            problems.append(f"status 只能是 {' / '.join(STATUSES)}")
        if not isinstance(reason, str) or not reason.strip():
            problems.append("reason 不能为空")
        raw = verdict.get("points")
        if not isinstance(raw, list) or not raw or len(raw) > 30:
            return None, [*problems, "points 是 1 到 30 个要点：把条款拆成通过所必须成立的每一件事"]
        points = []
        for point in raw:
            checked, found = self._point(point)
            problems += found
            if checked:
                points.append(checked)
        if not problems:
            results = [point["result"] for point in points]
            # The status follows from the points; this is where an unknown is kept from becoming PASS.
            if status == "PASS" and (set(results) - {"met", "na"} or "met" not in results):
                problems.append("PASS 要求每个要点都是 met 或 na，且至少一个 met；有 unknown 就是 UNABLE，有 unmet 就是 NG")
            if status == "NG" and "unmet" not in results:
                problems.append("NG 至少要有一个 unmet 的要点；读不到或确定不了是 UNABLE，不是 NG")
            if status == "NA" and set(results) != {"na"}:
                problems.append("NA 要求每个要点都是 na")
            if status == "UNABLE" and "unknown" not in results:
                problems.append("UNABLE 至少要有一个 unknown 的要点，并在 why 里写明缺什么")
            if status == "UNABLE" and "unmet" in results:
                problems.append("已经有 unmet 的要点（证据证明不符合）时，结论是 NG，其余确定不了的要点照样写 unknown")
        premises: list[dict[str, str]] = []
        if (raw_premises := verdict.get("premises")) is not None:
            if not isinstance(raw_premises, list) or len(raw_premises) > 20:
                problems.append("premises 最多 20 项，每项包含 topic 和 value")
            else:
                for item in raw_premises:
                    if not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k].strip() for k in ("topic", "value")):
                        problems.append("premises 的每一项要有非空字符串 topic 和 value")
                        break
                    entry = {"topic": item["topic"].strip(), "value": item["value"].strip()}
                    if isinstance(item.get("where"), str) and item["where"].strip():
                        entry["where"] = item["where"].strip()
                    premises.append(entry)
        if problems:
            return None, problems
        checked_verdict: dict[str, Any] = {"clause": clause, "status": status, "reason": str(reason).strip(), "points": points}
        try:
            checked_verdict.update(self._coverage(verdict, points, saved=saved))
        except Unreadable as error:
            return None, [str(error)]
        if premises:
            checked_verdict["premises"] = premises
        if self.phase == "challenge" and isinstance(verdict.get("change"), str) and verdict["change"].strip():
            checked_verdict["change"] = verdict["change"].strip()
        if self.phase == "challenge" and (verdict.get("reread") if saved else self.reread):
            checked_verdict["reread"] = True
        return checked_verdict, []

    # Records

    def record(self, verdicts: Any) -> list[tuple[str, list[str]]]:
        """Check and store each verdict; returns (clause, problems) for each, problems empty when stored."""
        outcomes = []
        for verdict in verdicts if isinstance(verdicts, list) else [verdicts]:
            accepted, problems = self.check(verdict)
            clause = str(verdict.get("clause")) if isinstance(verdict, dict) else "?"
            if accepted:
                self._append("verdicts.jsonl", {**accepted, "phase": self.phase, "answers_for": sorted(self.answers_for)})
            else:
                self._append("refused.jsonl", {"phase": self.phase, "verdict": verdict, "problems": problems})
            outcomes.append((clause, problems))
        return outcomes

    def recorded(self, phase: str | None = None) -> dict[str, dict[str, Any]]:
        """The last stored verdict of each clause (of one pass, or overall), read again from the originals."""
        latest: dict[str, Any] = {}
        for verdict in _lines(self.state / "verdicts.jsonl"):
            if isinstance(verdict, dict) and verdict.get("clause") in self.clauses and phase in (None, verdict.get("phase")):
                latest[verdict["clause"]] = verdict
        # The file sits where the auditor works, so nothing in it is believed without a second reading.
        found = {}
        current, answering, reread = self.phase, self.answers_for, self.reread
        try:
            for clause, verdict in latest.items():
                self.phase = verdict.get("phase") or current
                self.answers_for = set(verdict.get("answers_for") or [self.phase])
                self.reread = bool(verdict.get("reread"))
                accepted, _problems = self.check(verdict, saved=True)
                if accepted:
                    found[clause] = {**accepted, "phase": verdict.get("phase")}
        finally:
            self.phase, self.answers_for, self.reread = current, answering, reread
        return found

    def refused(self, phase: str | None = None) -> int:
        return sum(1 for entry in _lines(self.state / "refused.jsonl") if isinstance(entry, dict) and phase in (None, entry.get("phase")))

    # The dossier: facts about the batch, each with a citation, shared by every audit of the batch

    def note(self, topic: str, fact: str, citation: Any, *, section: str | None = None) -> str | None:
        outcome = self.citation(citation)
        if isinstance(outcome, str):
            return outcome
        if not topic.strip() or not fact.strip():
            return "topic 和 fact 不能为空"
        record: dict[str, Any] = {"topic": topic.strip(), "fact": fact.strip(), **outcome, "by": f"{self.work.name}/{self.phase}"}
        if section and section.strip():
            record["section"] = section.strip()
        self.dossier.parent.mkdir(parents=True, exist_ok=True)
        with self.dossier.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        return None

    def notes(self) -> list[dict[str, Any]]:
        """The dossier, each fact read again from its source; the same fact noted twice is kept once."""
        if self.reread:
            raise Unreadable("独立读图不提供案卷。请用 look render 或 look picture 查看原图")
        kept: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for note in _lines(self.snapshot):
            if isinstance(note, dict) and not isinstance(self.citation(note, dossier_lead=True), str):
                kept.setdefault((note["file"], note["where"], note.get("clip", ""), squeeze(note["fact"])), note)
        return list(kept.values())

    def uphold(self, clause: str, reason: str) -> str | None:
        if problem := self._uphold_problem(clause, reason):
            return problem
        self._append("upheld.jsonl", {"clause": clause, "reason": reason.strip()})
        return None

    def _uphold_problem(self, clause: str, reason: str) -> str | None:
        if self.reread:
            return "独立读图须提交自己核实的逐项证据，不能沿用别人的读数"
        if self.phase != "challenge":
            return "只有质证阶段能维持初审结论"
        if clause not in self.clauses:
            return f"没有这条条款：{clause}"
        if not reason.strip():
            return "要写明复看了哪里、为什么维持"
        if not self._inspected():
            return "须先回查原件。请读取相关位置或用 read 打开原图。"
        first = self.recorded().get(clause)
        if not first or first["phase"] not in ("audit", "focus"):
            return "没有可维持的初审结论"
        if first.get("remaining"):
            return "初审仍有未完成的范围，请回查后提交完整复判"
        if self.scopes(tuple(first.get("scope", ()))) != first.get("scope", []):
            return "已订正逐项记录，请用 look submit 提交复判并更新各 each 要点"
        if self.region_gaps(first.get("scope", []), self.regions()):
            return "已发现初审未覆盖的区域，请回查并提交完整复判"
        try:
            for block in first.get("scope", ()):
                self._block(block)
        except Unreadable as error:
            return str(error)
        for point in first["points"]:
            for place in point["searched"]:
                if missing := self.looked(place["file"], place["where"], visual=place["kind"] == "visual"):
                    return f"还未核实初审范围 {place['file']} {place['where']}。{missing}"
            for item in point["evidence"]:
                if item["verified"] == "seen" and isinstance(problem := self.citation(item), str):
                    return problem
        return None

    def upheld(self) -> dict[str, str]:
        records = _lines(self.state / "upheld.jsonl")
        if not records:
            return {}
        review = Task(self.work)
        review.cache, review.phase, review.answers_for = self.cache, "challenge", {"challenge"}
        return {entry["clause"]: entry["reason"] for entry in records if not review._uphold_problem(entry["clause"], entry["reason"])}
