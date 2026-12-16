"""File-level admission and the matched customer clauses available in quick precheck."""

from __future__ import annotations

import unicodedata
from collections import Counter, OrderedDict, defaultdict
from copy import deepcopy
from datetime import date
from io import BytesIO
from pathlib import Path
from threading import Lock
from typing import Any, Callable, Mapping

import pymupdf
from audit.fast_precheck import IMAGE_SUFFIXES, PrecheckInput, TargetFastPrecheck, precheck_type_code, run_zero_model_precheck
from documents.excel import ExcelLoader
from documents.files.text_rows import page_scanned

OUTLINE_VERSION = "clause-precheck v1"

CODES = {
    "B01": "文件无法解析",
    "B02": "多版本并存且无唯一有效件",
    "B03": "对象身份不可归属",
    "READ": "原件文字读取提示",
    "SCAN": "扫描页正文待核实",
}
RECOGNITION_FAILED = "有文件识别失败，请核对后重新识别"
IDENTITY_GAPS = {
    "matching_document_type_required": ("未能确定文件类型", "请对照原件核实文件类型和本轮送审范围。", "待确认"),
    "document_classification_failed": ("文件类型识别未完成", "请重新识别这份原件。", "解析侧"),
}
COVERAGE_GAPS = {
    "matching_document_type_rules_missing": "没有此类文件的生效规则",
    "matching_customer_rules_missing": "没有适用于该客户和文件类型的生效规则",
    "no_available_rules": "暂无可用规则",
    "matching_rules_customer_unassigned": "规则的客户范围尚未确认",
    "ambiguous_available_rules": "有多份生效规则符合条件，未自动选择",
}
READ_GAPS = {
    "empty_document_text": "未读取到文件文字",
    "document_text_unavailable": "无法读取文件文字",
    "metadata_extraction_failed": "业务信息识别失败",
}
# A placeholder or a label is not a part number that can pair two files.
_NO_IDENTITY = {"", "/", "\\", "-", "--", "—", "——", "n/a", "na", "none", "null", "tbd", "xx", "xxx", "xxxx", "?", "无", "待填", "待定", "待确认", "未填写"}
_NO_IDENTITY |= {"零件号", "零件编号", "partnumber", "partno", "partno."}


def _finding(code: str, level: str, file: dict, problem: str, evidence: str, action: str, side: str, location: str = "") -> dict:
    name = file["file"]["original_filename"]
    return {
        "code": code,
        "title": CODES[code],
        "level": level,
        "file_version_id": file["file"]["id"],
        "filename": name,
        "location": f"{name} › {location}" if location else name,
        "evidence": evidence or "(空)",
        "problem": problem,
        "action": action,
        "responsibility": side,
        "scope": "file",
    }


def customer_types(customer: str | None) -> frozenset[str] | None:
    """Registered file types for explaining unmatched files."""
    from product.customers import by_key

    registered = by_key(customer)
    return frozenset(registered.type_set.types) if registered and registered.type_set and registered.type_set.types else None


def _part(row: dict) -> str | None:
    """The recognized part number, compared literally after width and space folding; None when unreadable."""
    value = ((row.get("match") or {}).get("metadata") or {}).get("part_number")
    text = "".join(unicodedata.normalize("NFKC", str(value or "")).split()).casefold().rstrip(":：")
    return None if text in _NO_IDENTITY else text


def duplicate_target_groups(selected: list[dict]) -> list[list[dict]]:
    """B02 uses the recognized part and exact filename. Comparing originals only explains the conflict."""
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    replaced = {row.get("replacement_of_file_version_id") for row in selected} - {None}
    for row in selected:
        if (row.get("match") or {}).get("state") == "matched" and row["file"]["id"] not in replaced and (part := _part(row)):
            groups[(part, row["file"]["original_filename"])].append(row)
    return [rows for rows in groups.values() if len(rows) > 1]


def _entry(customer: str | None, match: Mapping[str, Any]) -> str | None:
    """Use the task's bound checker. A document type alone cannot select a program."""
    body = (match.get("rule") or {}).get("body") or {}
    entry = body.get("preset_key")
    if not customer or body.get("customers") != [customer] or not isinstance(entry, str) or not entry:
        return None
    return entry if body.get("suite_key") == f"{customer}:{entry}" else None


_CONTENT_CACHE: OrderedDict[tuple[date, tuple[PrecheckInput, ...]], dict[str, TargetFastPrecheck]] = OrderedDict()
_CONTENT_LOCK = Lock()


def run_task_content_precheck(task: Mapping[str, Any], read: Callable[[dict], bytes]) -> dict[str, TargetFastPrecheck]:
    """Read selected originals through the caller's authorized reader before using a cached result."""
    selected = [row for row in task.get("files", []) if row.get("selection") == "selected"]
    replaced = {row.get("replacement_of_file_version_id") for row in selected} - {None}
    customer = task.get("customer_preference")
    rows: list[tuple[dict, PrecheckInput]] = []
    for row in selected:
        file, match = row["file"], row.get("match") or {}
        if file["id"] in replaced or (row.get("validation") or {}).get("state") != "valid":
            continue
        target = match.get("state") == "matched" and not row.get("reference_only")
        if not target and not (match.get("state") == "reference" or row.get("reference_only")):
            continue
        metadata = match.get("metadata") or {}
        rows.append(
            (
                row,
                PrecheckInput(
                    file["id"],
                    file["original_filename"],
                    file.get("sha256") or "",
                    "target" if target else "reference",
                    match.get("document_type"),
                    _entry(customer, match) if target else None,
                    customer,
                    model=metadata.get("model"),
                    part=metadata.get("part"),
                    recognized_customer=metadata.get("customer"),
                ),
            )
        )
    if not any(item.entry_key for _, item in rows):
        return {}
    inputs = tuple(item for _, item in rows)
    sources = {}
    for row, item in rows:
        try:
            sources[item.file_version_id] = read(row)
        except Exception:  # noqa: BLE001 - an unreadable original stays in scope but cannot establish a missing peer
            continue
    if len(sources) != len(inputs) or any(not item.sha256 for item in inputs):
        return run_zero_model_precheck(inputs, sources)
    key = (date.today(), inputs)
    with _CONTENT_LOCK:
        cached = _CONTENT_CACHE.get(key)
        if cached is not None:
            _CONTENT_CACHE.move_to_end(key)
            return deepcopy(cached)
    result = run_zero_model_precheck(inputs, sources)
    with _CONTENT_LOCK:
        _CONTENT_CACHE[key] = deepcopy(result)
        while len(_CONTENT_CACHE) > 64:
            _CONTENT_CACHE.popitem(last=False)
    return result


def _page_ranges(pages: list[int]) -> str:
    runs: list[list[int]] = []
    for page in pages:
        if runs and page == runs[-1][-1] + 1:
            runs[-1].append(page)
        else:
            runs.append([page])
    return "、".join(f"{run[0]}~{run[-1]}" if len(run) > 1 else str(run[0]) for run in runs)


def _scanned_pages(row: dict, read: Callable[[dict], bytes] | None) -> tuple[list[int], bool]:
    """Scan pages without OCR. An unreadable PDF is a file-validation concern."""
    if read is None or Path(row["file"]["original_filename"]).suffix.lower() != ".pdf":
        return [], False
    try:
        with pymupdf.open(stream=read(row), filetype="pdf") as pdf:
            if pdf.needs_pass or not pdf.page_count:
                return [], False
            scanned = [index for index, page in enumerate(pdf, 1) if page_scanned(page)]
            return scanned, len(scanned) == pdf.page_count
    except Exception:  # noqa: BLE001 - an unreadable file cannot establish that pages are scans
        return [], False


def _grids(content: bytes, filename: str) -> dict[str, list[list[str]]] | None:
    """Each worksheet's cell values by sheet name; None for a non-spreadsheet."""
    if Path(filename).suffix.lower() not in {".xlsx", ".xlsm", ".xls"}:
        return None
    workbook = ExcelLoader.load_workbook(BytesIO(content))
    try:
        return {sheet.title: [["" if value is None else str(value) for value in row] for row in sheet.iter_rows(values_only=True)] for sheet in workbook.worksheets}
    finally:
        workbook.close()


def _cell_differences(first: dict[str, list[list[str]]], other: dict[str, list[list[str]]]) -> list[str]:
    from openpyxl.utils import get_column_letter

    found = []
    for sheet in dict.fromkeys([*first, *other]):
        if sheet not in first or sheet not in other:
            found.append(f"工作表「{sheet}」只在{'第 1 份' if sheet in first else '另一份'}中")
            continue
        a, b = first[sheet], other[sheet]
        for r in range(max(len(a), len(b))):
            left, right = a[r] if r < len(a) else [], b[r] if r < len(b) else []
            for c in range(max(len(left), len(right))):
                x, y = left[c] if c < len(left) else "", right[c] if c < len(right) else ""
                if x != y:
                    found.append(f"工作表「{sheet}」{get_column_letter(c + 1)}{r + 1}：{x or '(空)'} → {y or '(空)'}")
    return found


def _duplicate_evidence(rows: list[dict], read: Callable[[dict], bytes] | None) -> str:
    """附件 R-03: whether the copies agree only decides how the evidence reads, never the B02 itself."""
    count, name = len(rows), rows[0]["file"]["original_filename"]
    digests = [row["file"].get("sha256") for row in rows]
    if all(digests) and len(set(digests)) == 1:
        return f"{count} 份同名文件「{name}」逐字节相同"
    try:
        grids = [_grids(read(row), name) for row in rows] if read else None
    except Exception:  # noqa: BLE001 - an unreadable copy leaves the content uncompared, never guessed
        grids = None
    sheets = [grid for grid in grids or [] if grid is not None]
    if not grids or len(sheets) != len(grids):
        return f"{count} 份同名文件「{name}」字节不同，内容未逐格比对"
    differences = {index: _cell_differences(sheets[0], grid) for index, grid in enumerate(sheets[1:], 2)}
    if not any(differences.values()):
        return f"{count} 份同名文件「{name}」为另存／重存副本：各工作表单元格取值逐格相同"
    parts = [f"第 1 份与第 {index} 份共 {len(found)} 处不同：" + "；".join(found) for index, found in differences.items() if found]
    return f"{count} 份同名文件「{name}」为同一对象的{'两' if count == 2 else f' {count} '}个版本，" + "；".join(parts)


def precheck_task(task: dict[str, Any], content: Mapping[str, TargetFastPrecheck] | None = None, read: Callable[[dict], bytes] | None = None) -> dict[str, Any]:
    """Combine the task's file admission checks with verified, advisory clause findings."""
    files = [row for row in task.get("files", []) if row.get("selection") == "selected"]
    findings: list[dict] = []
    statuses: list[dict] = []
    pending: list[str] = []
    entries: dict[str, str | None] = {}
    contents = content or {}
    images: list[dict] = []
    seen_obligations: set[tuple] = set()

    # The task's chosen rule set routes every file; the customer a file writes is one of its facts, never a route (裁定 R-12).
    customer = task.get("customer_preference")
    scope = customer_types(customer)
    codes = {row["file"]["id"]: precheck_type_code((row.get("match") or {}).get("document_type"), customer) for row in files}
    for row in files:
        name, validation, match = row["file"]["original_filename"], row.get("validation") or {}, row.get("match") or {}
        fid = row["file"]["id"]
        code = codes[fid]
        scanned, whole_scan = _scanned_pages(row, read)
        if Path(name).suffix.lower() in IMAGE_SUFFIXES or whole_scan:
            images.append({"file_version_id": fid, "filename": name})
        outside = scope is not None and code is not None and code not in scope
        reasons = "；".join(str(reason) for reason in validation.get("reasons") or [])
        if validation.get("state") == "invalid":
            findings.append(_finding("B01", "block", row, "文件无法读取或格式不受支持，不能进入审核。", reasons, "解除密码或修复文件后重新上传；只接受 Excel / PDF / Word / 图片格式。", "材料侧"))
            continue
        if validation.get("state") in {"pending", "checking", "error"} or match.get("state") in {None, "pending", "matching"}:
            pending.append(row["file"]["id"])
            statuses.append({"code": "未执行", "file_version_id": row["file"]["id"], "filename": name, "note": "文件检查或识别尚未完成，本次未预检。"})
            continue
        if match.get("state") == "failed":
            statuses.append({"code": "未执行", "scope": "recognition", "file_version_id": row["file"]["id"], "filename": name, "note": RECOGNITION_FAILED + "。"})
        if row.get("reference_only"):
            continue
        if match.get("state") == "reference":
            # A counterpart-only type submitted on its own (such as PGQP1) is outside the audit scope.
            if outside:
                statuses.append({"code": "S01", "file_version_id": row["file"]["id"], "filename": name, "note": "该文件类型不在本客户的审核范围内，仅可作为其他文件的比对文件；不单独审核，不计费。"})
            continue
        gaps = list(match.get("gaps") or [])
        identity = next((gap for gap in gaps if gap in IDENTITY_GAPS), None)
        if identity:
            problem, action, side = IDENTITY_GAPS[identity]
            findings.append(_finding("B03", "block", row, problem + "，无法确定归属。", problem, action, side))
            continue
        coverage = next((gap for gap in gaps if gap in COVERAGE_GAPS), None)
        if match.get("state") == "failed" and not coverage:
            continue
        if match.get("state") == "unmatched" or coverage:
            if outside:
                statuses.append({"code": "S01", "file_version_id": row["file"]["id"], "filename": name, "note": "该文件类型不在本客户的审核范围内；该文件不进入本次审核，不计费。"})
                continue
            note = (COVERAGE_GAPS[coverage] if coverage else "未匹配到生效规则") + "；该文件不进入本次审核，不计费。"
            statuses.append({"code": "S02", "file_version_id": row["file"]["id"], "filename": name, "note": note})
            continue
        if scanned:
            pages = _page_ranges(scanned)
            problem = f"第 {pages} 页的正文未能从文字层完整读取，需在正式审核时核实。"
            findings.append(_finding("SCAN", "warn", row, problem, f"第 {pages} 页正文待核实", "可提供带完整文字层的 PDF 或可编辑的原件。", "提交方", f"第 {pages} 页"))
        elif read_gap := next((READ_GAPS[gap] for gap in gaps if gap in READ_GAPS), None):
            problem = read_gap + "，正式审核需进一步核实。"
            action = "如为扫描件，请提供可编辑的原始文件（Excel / Word）或文字版 PDF。"
            findings.append(_finding("READ", "warn", row, problem, read_gap, action, "解析侧"))
        if match.get("state") != "matched":
            continue
        entries[fid] = entry = _entry(customer, match)
        if entry is None:
            note = "该文件类型不在本客户的审核范围内。" if outside else "此文件未绑定可执行的审核规则，未检查条款。"
            statuses.append({"code": "S01" if outside else "S02", "scope": "content", "file_version_id": fid, "filename": name, "note": note})
        elif result := contents.get(fid):
            statuses.extend(result["statuses"])
            for warning in result["warnings"]:
                obligation = tuple(warning.get("obligation_key") or ())
                if obligation and obligation in seen_obligations:
                    continue
                if obligation:
                    seen_obligations.add(obligation)
                findings.append({key: value for key, value in warning.items() if key != "obligation_key"})
    for rows in duplicate_target_groups(files):
        evidence = _duplicate_evidence(rows, read)
        problem = f"同一零件提交了 {len(rows)} 份同名文件，无法确定以哪一份为准。"
        for row in rows:
            findings.append(_finding("B02", "block", row, problem, evidence, "只保留一份有效文件，移除其余同名文件后再开始审核。", "提交方"))
    by_file: dict[str, str] = {}
    for item in findings:
        current = by_file.get(item["file_version_id"])
        by_file[item["file_version_id"]] = "block" if "block" in {current, item["level"]} else "warn"
    references = {row["file"]["id"] for row in files if (row.get("match") or {}).get("state") == "reference"}
    for status in statuses:
        if status.get("scope") == "content" or status["file_version_id"] in references:
            continue
        by_file.setdefault(status["file_version_id"], "unmatched" if status["code"] in {"S01", "S02"} else "pending")
    blocks = [item for item in findings if item["level"] == "block"]
    warnings = [item for item in findings if item["level"] == "warn"]
    for index, item in enumerate(blocks, 1):
        item["number"] = f"B-{index:02d}"
    for index, item in enumerate(warnings, 1):
        item["number"] = f"W-{index:02d}"
    unread = sum(1 for fid, entry in entries.items() if entry and fid in contents for item in contents[fid]["criteria"] if item.get("unread"))
    # A failed match needs another attempt even when other files have a rule.
    recognizing = bool(pending) or task.get("state") == "matching"
    states = {(row.get("match") or {}).get("state") for row in files}
    no_target_reason = None
    if not recognizing and states <= {"reference", "unmatched", "failed"}:
        exclusions = []
        if any(row.get("selection") == "unselected" for row in task.get("files", [])):
            exclusions.append("有文件未勾选送审" if files else "未勾选送审文件")
        if references:
            exclusions.append("比对资料不单独送审")
        if "unmatched" in states:
            exclusions.append("有文件未匹配到审核规则")
        if "failed" in states:
            exclusions.append(RECOGNITION_FAILED)
        no_target_reason = "；".join(exclusions) or "未选择文件"
    if recognizing:
        conclusion = "not_run"
    elif blocks:
        conclusion = "fail"
    elif no_target_reason or "failed" in states:
        conclusion = "not_run"
    else:
        conclusion = "pass"
    rows = [
        {
            "file_version_id": row["file"]["id"],
            "filename": row["file"]["original_filename"],
            "level": by_file.get(row["file"]["id"], "reference" if row.get("reference_only") or (row.get("match") or {}).get("state") == "reference" else "ok"),
            "document_type": (row.get("match") or {}).get("document_type"),
            "customer": ((row.get("match") or {}).get("metadata") or {}).get("customer"),
            "entry_key": entries.get(row["file"]["id"]),
            **({"criteria": contents[row["file"]["id"]]["criteria"]} if entries.get(row["file"]["id"]) and row["file"]["id"] in contents else {}),
        }
        for row in files
    ]
    counts = Counter(row["level"] for row in rows)
    return {
        "outline_version": OUTLINE_VERSION,
        "conclusion": conclusion,
        **({"no_target_reason": no_target_reason} if no_target_reason else {}),
        "files": rows,
        "blocks": blocks,
        "warnings": warnings,
        "statuses": statuses,
        "unreviewed": unread,
        "image_files": images,
        "counts": {level: counts.get(level, 0) for level in ("ok", "warn", "block", "unmatched", "reference", "pending")},
    }
