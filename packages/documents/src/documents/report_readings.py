"""Original cell readings shared by single-file, package and Feishu reports."""

from __future__ import annotations

from collections import defaultdict

from documents.location import cell_key, file_places

# Keep the original file version and sheet name (str) or PDF page (int) in the row key.
RowKey = tuple[str, str | int, int]
Site = tuple[RowKey, int]


def position(source: dict) -> Site | None:
    loc = source.get("locator") or {}
    fid = source.get("file_version_id")
    if not isinstance(fid, str) or not fid or not isinstance(loc, dict):
        return None
    if loc.get("kind") == "xlsx_cell" and isinstance(loc.get("sheet"), str) and (key := cell_key(loc.get("cell"))):
        return (fid, loc["sheet"], key[0]), key[1]
    if loc.get("kind") == "pdf_cell" and all(type(loc.get(k)) is int and loc[k] > 0 for k in ("page", "row", "column")):
        return (fid, loc["page"], loc["row"]), loc["column"]
    return None


def visible_readings(check: dict) -> dict[tuple[Site, str], tuple[str, str]]:
    """Use only visible evidence. Its public projection drops the distinction between cells and visual readings."""
    semantic = ((check.get("finding") or {}).get("locator") or {}).get("semantic") or {}
    origin = check.get("confirmation") or semantic
    # Older frozen sources have coordinates but may lack a kind. Never quote a visual observation as a cell value.
    original = set()
    for source in origin.get("sources") or ():
        if isinstance(source, dict) and source.get("kind") in (None, "structure") and (site := position(source)):
            value = source.get("excerpt") or ""
            if isinstance(value, str):
                original.add((site, value))
    proof = origin.get("clause_proof") or {}
    labels: dict[Site, set[str]] = defaultdict(set)
    if isinstance(proof, dict):
        for target in proof.get("target_checks") or ():
            if isinstance(target, dict) and isinstance(target.get("field"), str) and target.get("source_kind") != "visual" and (site := position(target)):
                labels[site].add(target["field"])
    readings = {}
    for source in check.get("evidence") or ():
        site = position(source)
        value = source.get("excerpt") or ""
        if site and (site, value) in original:
            label = next(iter(labels[site])) if len(labels[site]) == 1 else ""
            readings[site, value] = source["locator"].get("cell") or f"第 {site[1]} 列", label
    return readings


def _address(site: Site, cell: str) -> str:
    return f"第 {site[0][2]} 行{cell}" if isinstance(site[0][1], int) else cell


def _unique_cells(check: dict, fid: str) -> dict[Site, tuple[str, str]]:
    cells: dict[Site, tuple[str, str]] = {}
    ambiguous = set()
    for (site, value), (cell, _) in visible_readings(check).items():
        if site[0][0] != fid:
            continue
        if site in cells:
            ambiguous.add(site)
        cells[site] = (" ".join(value.split()), cell)
    for site in ambiguous:
        del cells[site]
    return cells


def _row_rating(pair: dict[str, Site], cells: dict[Site, tuple[str, str]], measured: set[Site]) -> str:
    """Frozen reports without rating checkpoints can show the explicitly headed three-column table."""
    if set(pair) != {"Cg", "Cgk"}:
        return ""
    (row, left), (other, right) = sorted(pair.values())
    if row != other or right != left + 1:
        return ""
    version, surface, number = row
    result = row, right + 1
    if result not in cells:
        return ""
    # Do not pick a word from another study, or treat a pair of unmarked options as the original verdict.
    # Skip only intervening assessments in the same columns, never a different table.
    for index in range(number - 1, 0, -1):
        header = version, surface, index
        if (header, left) in measured and (header, right) in measured:
            continue
        title = cells.get((header, right + 1), ("", ""))[0]
        if all(cells.get((header, col), ("", ""))[0].casefold() == field.casefold() for field, (_, col) in pair.items()) and title in {"判定", "是否合适"}:
            value, cell = cells[result]
            return f"{value}（{_address(result, cell)}）" if value else ""
        break
    return ""


def _bound_rating(sources: list[dict], surface: str | int, cells: dict[Site, tuple[str, str]]) -> str:
    """Require the checked original witnesses at their visible addresses, even across a merged value cell."""
    ratings = []
    for source in sources:
        site = position(source)
        if not site or site[0][1] != surface or site not in cells or source.get("kind") != "structure":
            return ""
        value, cell = cells[site]
        if not value or value != " ".join((source.get("excerpt") or "").split()):
            return ""
        ratings.append(f"{value}（{_address(site, cell)}）")
    return "、".join(dict.fromkeys(ratings))


def gauge_rows(check: dict, fid: str) -> list[list[str]]:
    """One MSA:5 comparison per frozen assessment. Never pair by reading order or decide a verdict here."""
    if check["rule_item"]["id"] != "MSA:5":
        return []
    finding = check.get("finding") or {}
    status = check.get("outcome") or finding.get("status")
    if status not in {"PASS", "NG", "UNABLE"}:
        return []
    origin = check.get("confirmation") or (finding.get("locator") or {}).get("semantic") or {}
    proof = origin.get("clause_proof")
    if not isinstance(proof, dict):
        return []
    label = "MSA:5 " + ("待审核" if status == "UNABLE" else status)
    if check.get("confirmation"):
        label += "（事实确认后）"
    cells = _unique_cells(check, fid)

    rows: list[list[str]] = []
    unread = set()
    limit_issue = ""
    ratings: dict[str, list[dict]] = defaultdict(list)
    for outcome in proof.get("outcomes") or ():
        group, _, suffix = str(outcome.get("point_id", "")).rpartition("/")
        if outcome.get("kind") == "met" and group and suffix == "rating":
            ratings[group].extend(outcome["witnesses"])
            continue
        issue = outcome.get("gap") or outcome.get("defect")
        if not issue:
            continue
        point = issue.get("point_id")
        if outcome.get("gap"):
            unread.add(point)
        if point == "requirement-threshold":
            reason = limit_issue = "门槛冲突，待客户裁决"
        elif point == "requirement-unread":
            reason = "要求行未读全，适用门槛待核实"
            limit_issue = limit_issue or reason
        elif str(point).endswith("/values") or str(point).startswith("cgk-"):
            reason = "Cg/Cgk 同组证据不完整"
        else:
            continue
        sources = issue.get("sources") or ()
        visible = [
            s
            for s in sources
            if s.get("file_version_id") == fid
            and s.get("locator")
            and any(e.get("file_version_id") == fid and e.get("locator") == s["locator"] and e.get("excerpt") == s.get("excerpt") for e in check["evidence"])
        ]
        detail = issue.get("question") or issue.get("reason") or issue.get("observation")
        explanation = detail if len(visible) == len(sources) else ""
        place = file_places(s["locator"] for s in visible) if visible else "未取得具体位置"
        rows.append([label, place, "。".join(filter(None, (reason, explanation)))])

    # MSA:5 assigns a common point prefix to both checks. The prefix is not a user-facing locator.
    groups: dict[tuple[str | int, str], dict[str, list[tuple[Site, dict]]]] = {}
    measured = set()
    for target in proof.get("target_checks") or ():
        field = target.get("field")
        group, _, suffix = str(target.get("point_id", "")).rpartition("/")
        site = position(target)
        if not group or field not in ("Cg", "Cgk") or suffix != field or not site or site[0][0] != fid or target.get("source_kind") != "structure":
            continue
        measured.add(site)
        groups.setdefault((site[0][1], group), {}).setdefault(field, []).append((site, target))
    for (surface, group), targets in groups.items():
        fields = []
        limits = {}
        pair = {}
        for field in ("Cg", "Cgk"):
            candidates = targets.get(field, [])
            if len(candidates) != 1:
                fields.append(f"{field} {'多个读数待核实' if candidates else '未取得同组读数'}")
                continue
            address, target = candidates[0]
            if address not in cells:
                fields.append(f"{field} 未取得可核对读数")
                continue
            value, cell = cells[address]
            pair[field] = address
            if target["point_id"] in unread or not value:
                value = "未读到可判定数值"
            fields.append(f"{field} {value}（{_address(address, cell)}）")
            expect = target.get("expect") or {}
            quote = target.get("rule_quote") or ""
            if expect.get("kind") == "in_bounds" and expect.get("lower") is not None and quote and quote in check["rule_item"]["rule_to_check"]:
                limits[field] = quote
        if not pair:
            continue
        if len(set(limits.values())) > 1:
            limit = "门槛不一致，待核实"
        elif limits and len(limits) == len(pair):
            limit = "适用门槛 · " + next(iter(limits.values()))
        else:
            limit = "适用门槛未确认"
        rating = ""
        if len(pair) == 2:
            rating = _bound_rating(ratings.get(group, []), surface, cells) if ratings else _row_rating(pair, cells, measured)
        fields.extend((limit_issue or limit, f"原判 {rating or '未取得同组原判'}"))
        if rating and any(note.startswith(f"登记冲突：{group}判定栏") for note in proof.get("notes") or ()):
            fields.append("原判与实测达标情况冲突")
        place = f"第 {surface} 页" if isinstance(surface, int) else f"工作表「{surface}」"
        rows.append([label, place, "　".join(fields)])
    return rows
