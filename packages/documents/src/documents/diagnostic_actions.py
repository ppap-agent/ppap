"""Customer actions from one frozen result. No judging, guessing a fix target, or reading documents."""

from collections.abc import Collection, Iterable


def _instruction(point: dict) -> tuple[str, str] | None:
    for name in {
        "missing_required_field": ("field",),
        "missing_document": ("document",),
        "wrong_document": ("document", "part_number", "found_part_number"),
        "mismatch": ("field", "expected", "actual", "expected_role", "actual_role"),
        "out_of_range": ("field", "unit", "value"),
        "condition_failed": ("requirement", "observation"),
        "blocked_by": ("dependency_clause_id", "dependency_point_id"),
        "unread": ("scope", "reason"),
        "rule_underspecified": ("rule_quote", "question"),
    }.get(point["kind"], ()):
        if not isinstance(point.get(name), str) or not point[name].strip():
            return None
    match point["kind"]:
        case "execution_failed":
            return "reread", "检查执行失败，尚未取得业务结论。"
        case "diagnostic_unavailable":
            return "reread", "尚未取得可核验的诊断依据；先核对原件，不据此要求整改。"
        case "missing_document" | "wrong_document":
            subject = f"零件号 {point['part_number']} 的" if point.get("part_number") else ""
            if point["kind"] == "missing_document":
                return "supply", f"补交{subject}《{point['document']}》。"
            return "supply", f"换交{subject}《{point['document']}》；当前提交的零件号为 {point['found_part_number']}。"
        case "missing_required_field":
            return "complete_field", f"在所示原件位置写明{point['field']}。"
        case "mismatch":
            return "verify", f"核对{point['field']}：{point['expected_role']}为「{point['expected']}」，{point['actual_role']}为「{point['actual']}」。两处不一致，尚不能确定应改哪一处。"
        case "out_of_range":
            unit = point["unit"]
            limits = []
            if point.get("lower") is not None:
                limits.append(f"{'≥' if point['lower_inclusive'] else '>'} {point['lower']} {unit}")
            if point.get("upper") is not None:
                limits.append(f"{'≤' if point['upper_inclusive'] else '<'} {point['upper']} {unit}")
            if limits:
                return "verify", f"核对{point['field']}：原件记录为 {point['value']} {unit}，条款要求{' 且 '.join(limits)}。"
        case "condition_failed":
            requirement, observation = (str(point[key]).strip().rstrip("。；;. ") for key in ("requirement", "observation"))
            return "verify", f"要求：{requirement}。原件：{observation}。请核对所列依据。"
        case "blocked_by":
            return "blocked", "前提尚未确认，本项暂不能完成核对；前提明确后重新检查本项。"
        case "unread":
            return "reread", f"重新取证：{point['scope']}。未读到的原因：{point['reason']}。"
        case "rule_underspecified":
            return "clarify", f"请规则负责人澄清「{point['rule_quote']}」：{point['question']}"
    return None


def _project_point(point: dict, evidence: list[dict], target: str, status: str, visible: Collection[str]) -> dict | None:
    sources = []
    if not isinstance(point["point_id"], str) or not point["point_id"] or not isinstance(point["sources"], list):
        return None
    for source in point["sources"]:
        # Take presentation fields only from the access-checked view, never from an unverified point.
        match = next((e for e in evidence if e["file_version_id"] == source["file_version_id"] and e["locator"] == source["locator"] and e.get("excerpt", "") == source.get("excerpt", "")), None)
        if match is None:
            return None
        sources.append(match)
    kind = point["kind"]
    if kind in {"missing_document", "wrong_document"}:
        checked = point.get("checked_versions")
        if not isinstance(checked, list) or target not in checked or not all(version in visible for version in checked):
            return None
        if kind == "wrong_document" and not any(e["file_version_id"] != target for e in sources):
            return None
    elif kind not in {"execution_failed", "diagnostic_unavailable"} and not sources:
        return None
    if kind == "missing_required_field" and any(e["file_version_id"] != target for e in sources):
        return None
    if point["kind"] == "mismatch" and len(sources) < 2:
        return None
    if not (action := _instruction(point)):
        return None
    kind, instruction = action
    if status != "NG" and kind not in {"blocked", "reread", "clarify"}:
        return None
    row = dict(point_id=point["point_id"], kind=point["kind"], action_kind=kind, instruction=instruction, sources=sources)
    if kind == "blocked":
        row.update(dependency_clause_id=point["dependency_clause_id"], dependency_point_id=point["dependency_point_id"])
    return row


# Point-id prefix by which a checker says a point is about the batch, not its clause (see ``_obligation``); the same
# prefix on a fact question's field says the question is about the batch, asked once for every file asking it.
BATCH_POINT = "batch:"


def _obligation(point: dict, action: dict, target: str, clause: str) -> list[str]:
    """Identity is shared across channels; a locator or wording alone can't merge two obligations."""
    match action["action_kind"]:
        case "supply" if part := point.get("part_number"):
            other = sorted({source["file_version_id"] for source in action["sources"] if source["file_version_id"] != target}) if point["kind"] == "wrong_document" else []
            return ["document", point["kind"], point["document"], part, *other]
        case "supply":
            return ["document", target, clause, point["point_id"]]
        case "complete_field":
            return ["missing_required_field", clause, point["field"], target, point["point_id"]]
        case _ if str(point["point_id"]).startswith(BATCH_POINT):
            # A checker marks a point that is about the batch, not about its clause (which part number the files are):
            # every clause comparing the same files states it alike, and it is one thing to fix in this file.
            return ["diagnostic", target, point["point_id"]]
        case _:
            return ["diagnostic", target, clause, point["point_id"]]


def project_diagnostic_actions(check: dict, *, visible_file_ids: Collection[str], target_file_version_id: str) -> list[dict]:
    """Present authorized evidence, never a source or value from a partially visible comparison.

    A list of actions is not a completeness assertion; the original finding remains unchanged.
    """
    finding = check.get("finding") or {}
    semantic = (finding.get("locator") or {}).get("semantic")
    if not isinstance(semantic, dict) or semantic.get("diagnostic_schema_version") != "1" or target_file_version_id not in visible_file_ids or finding.get("status") not in {"NG", "UNABLE", "ERR"}:
        return []
    actions = []
    evidence = [e for e in check["evidence"] if e.get("file_version_id") in visible_file_ids and e.get("locator")]
    seen = set()
    points = semantic.get("diagnostic_points")
    for point in points if isinstance(points, list) else []:
        # An incomplete historical/foreign row cannot authorize an action or hide its original verdict.
        try:
            row = _project_point(point, evidence, target_file_version_id, finding["status"], visible_file_ids)
        except (KeyError, TypeError):
            continue
        if row and row["point_id"] not in seen:
            clause = str((check.get("rule_item") or {}).get("id") or semantic.get("clause_id") or "")
            row["obligation_key"] = _obligation(point, row, target_file_version_id, clause)
            actions.append(row)
            seen.add(row["point_id"])
    return actions


def _linked(row: dict, owner_file: str | None) -> None:
    row["dependency_resolved"] = True
    if owner_file:
        row["dependency_file_version_id"] = owner_file
    row["instruction"] = f"先处理「{row['dependency_clause_id']}」标出的前提，再复验本项；这不是第二项整改，也不代表复验通过。"


def resolve_diagnostic_dependencies(checks: Iterable[dict]) -> None:
    """Resolve across the visible checks of one frozen round, never between rounds."""
    targets: dict[tuple[str, str], list[tuple[str | None, dict]]] = {}
    blocked = []
    for check in checks:
        owner_file = ((check.get("finding") or {}).get("locator") or {}).get("file_version_id")
        for row in check.get("diagnostic_actions", ()):
            if row["action_kind"] == "blocked":
                blocked.append((owner_file, row))
            elif row["action_kind"] in {"complete_field", "verify"}:
                targets.setdefault((check["rule_item"]["id"], row["point_id"]), []).append((owner_file, row))
    for subject_file, row in blocked:
        owners = targets.get((row.get("dependency_clause_id"), row.get("dependency_point_id")), [])
        owners = [
            (file_id, owner)
            for file_id, owner in owners
            if any(
                a["file_version_id"] == b["file_version_id"] and a["locator"] == b["locator"] and (file_id == subject_file or file_id == a["file_version_id"])
                for a in row["sources"]
                for b in owner["sources"]
            )
        ]
        if len(owners) == 1:
            _linked(row, owners[0][0])
        else:
            row["dependency_resolved"] = False
            row.pop("dependency_clause_id", None)
            row.pop("dependency_point_id", None)


def report_checks(audit: dict, visible_file_ids: Collection[str]) -> list[dict]:
    """A per-file PDF may reuse the round's frozen, authorized cross-file link, but never infer one."""
    checks = []
    retained = []
    for check in audit["checks"]:
        actions = project_diagnostic_actions(check, visible_file_ids=visible_file_ids, target_file_version_id=audit["file_version_id"])
        for row in actions:
            if row["action_kind"] != "blocked":
                continue
            for accepted in check.get("diagnostic_actions", ()):
                owner = accepted.get("dependency_file_version_id")
                if (
                    accepted.get("dependency_resolved") is True
                    and owner in visible_file_ids
                    and all(row.get(key) == accepted.get(key) for key in ("kind", "point_id", "sources", "dependency_clause_id", "dependency_point_id"))
                ):
                    # This view contains the dependent file only. Retain the accepted identity,
                    # not arbitrary stored wording, extra evidence, or another point's edge.
                    retained.append((row, owner, row["dependency_clause_id"], row["dependency_point_id"]))
                    break
        checks.append({**check, "diagnostic_actions": actions})
    resolve_diagnostic_dependencies(checks)
    for row, owner, clause, point in retained:
        row.update(dependency_clause_id=clause, dependency_point_id=point)
        _linked(row, owner)
    return checks
