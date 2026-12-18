"""Customer actions from one frozen result. No judging, guessing a fix target, or reading documents.

``project_diagnostic_actions`` is the one place that words ``problem`` (what the original shows), ``fix`` (what to make
true), ``instruction`` and ``obligation_key`` of an action, for the ``proof_points`` of a schema 2 ``ClauseProof`` and for
the historical, read-only ``diagnostic_points`` of schema 1. Web, Feishu, MCP, PDF and the opinion read them and
never put their own words on a point.
"""

import hashlib
import json
import re
from collections.abc import Collection, Iterable

SQE_ACTIONS = frozenset({"blocked", "reread", "clarify", "review"})
# Stand-ins for a result without a diagnostic (no verified point, or a check that did not run): they name nothing to
# check beyond the clause itself.
PLACEHOLDERS = frozenset({"diagnostic_unavailable", "execution_failed"})
MERGE_SCOPES = frozenset({"clause", "file", "batch"})
# Units a checker names for a ratio (Kappa, Cpk): a number reads as itself.
DIMENSIONLESS = frozenset({"无量纲", "无单位"})
GENERIC_FIX = "按依据条款修改后重新提交。"
# 问题 of a schema 1 point that has no operands to word it from.
_V1_PROBLEMS = {
    "execution_failed": "检查执行失败，尚未取得业务结论",
    "diagnostic_unavailable": "尚未取得可核验的诊断依据",
    "blocked_by": "前置检查项尚未确认",
    "unread": "尚未读全原件",
    "rule_underspecified": "条款口径待澄清",
}
_END = "。；;. "


def interrupted_review(finding: dict | None) -> bool:
    record = (((finding or {}).get("locator") or {}).get("semantic") or {}).get("deep_review") or {}
    return (record.get("interruption") or record.get("rejection")) in {"inspection_timeout", "inspection_failed"}


def unfinished_reviews(audit: dict) -> list[str]:
    return [str(check["rule_item"]["id"]) for check in audit.get("checks", ()) if interrupted_review(check.get("finding"))]


def _text(value: object) -> str:
    """One line: every whitespace run one space."""
    return re.sub(r"\s+", " ", str(value if value is not None else "")).strip()


def _operand(point: dict, key: str) -> str:
    return _text(point.get(key)).rstrip(_END)


def _bounds(point: dict, unit: str) -> list[str]:
    """「≥ 1.33」「≤ 2 mm」 from the bounds of an out-of-range point."""
    parts = []
    for bound, inclusive, closed, opened in (("lower", "lower_inclusive", "≥", ">"), ("upper", "upper_inclusive", "≤", "<")):
        if point.get(bound) is not None:
            parts.append(f"{closed if point.get(inclusive, True) else opened} {_text(point[bound])}" + (f" {unit}" if unit else ""))
    return parts


def _match_source(src: dict, evidence: list[dict]) -> dict | None:
    """The access-checked evidence row a point's source names; presentation fields come only from it."""
    if not isinstance(src, dict):
        return None
    return next((e for e in evidence if e.get("file_version_id") == src.get("file_version_id") and e.get("locator") == src.get("locator") and e.get("excerpt", "") == src.get("excerpt", "")), None)


def _match_all(raw: object, evidence: list[dict], *, required: bool = False) -> list[dict] | None:
    if not isinstance(raw, (list, tuple)):
        return None
    found = [row for source in raw if (row := _match_source(source, evidence)) is not None]
    return found if len(found) == len(raw) and (found or not required) else None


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


def _v1_words(point: dict, instruction: str, suggestions: object) -> tuple[str, str]:
    """(问题, 怎么改) of a schema 1 point, from its structured operands only; never from prose."""
    kind = point["kind"]
    value = {
        key: _operand(point, key)
        for key in ("document", "part_number", "found_part_number", "field", "expected", "actual", "expected_role", "actual_role", "value", "unit", "requirement", "observation")
    }
    part = f"零件号 {value['part_number']} 的" if value["part_number"] else ""
    match kind:
        case "missing_document":
            return f"缺少{part}《{value['document']}》", "补交。"
        case "wrong_document":
            problem = f"提交的《{value['document']}》零件号为 {value['found_part_number']}" + (f"，不是 {value['part_number']}" if value["part_number"] else "")
            return problem, f"换成零件号 {value['part_number']} 的《{value['document']}》。" if value["part_number"] else f"换成正确的《{value['document']}》。"
        case "missing_required_field":
            # The point sits on the place to fill: the field is there and left empty, not missing from the form.
            field = value["field"].strip("“”")
            return f"“{field}”没有填写", f"需要：“{field}”填写实际内容。"
        case "mismatch":
            problem = f"{value['field']}不一致：{value['expected_role']}为「{value['expected']}」，{value['actual_role']}为「{value['actual']}」"
            return problem, f"核对{value['expected_role']}和{value['actual_role']}，改成一致。"
        case "out_of_range":
            unit = "" if value["unit"] in DIMENSIONLESS else value["unit"]
            limits = " 且 ".join(_bounds(point, unit))
            return f"{value['field']}为 {' '.join(filter(None, (value['value'], unit)))}" + (f"，条款要求{limits}" if limits else "，不在条款要求的范围内"), "核对后改正。"
        case "condition_failed":
            return value["observation"] or "不满足条款要求", f"需要：{value['requirement']}。" if re.search(r"\w", value["requirement"]) else GENERIC_FIX
    return _text(suggestions) or _V1_PROBLEMS.get(kind, "不符合条款要求"), instruction


def _project_point(point: dict, evidence: list[dict], target: str, status: str, visible: Collection[str], suggestions: object = None) -> dict | None:
    sources = []
    if not isinstance(point["point_id"], str) or not point["point_id"] or not isinstance(point["sources"], list):
        return None
    if point.get("merge_scope", "clause") not in MERGE_SCOPES:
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
    problem, fix = _v1_words(point, instruction, suggestions)
    row = dict(point_id=point["point_id"], kind=point["kind"], action_kind=kind, problem=problem, fix=fix, instruction=instruction, sources=sources)
    if point["kind"] == "missing_document":
        row["missing_document"] = _operand(point, "document")
        if part := _operand(point, "part_number"):
            row["part_number"] = part
    if kind == "blocked":
        row.update(dependency_clause_id=point["dependency_clause_id"], dependency_point_id=point["dependency_point_id"])
    return row


def _v1_merge_scope(point: dict) -> str:
    if "merge_scope" in point:
        return str(point["merge_scope"])
    # Historical Schema v1 persisted findings encoded batch obligations in point_id before merge_scope existed (INV-13).
    return "batch" if str(point.get("point_id", "")).startswith("batch:") else "clause"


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
        case _ if _v1_merge_scope(point) in {"file", "batch"}:
            # A checker marks a point that is about the file or the batch, not about its clause (which part number the
            # files are): every clause comparing the same files states it alike, and it is one thing to fix in this file.
            return ["diagnostic", target, point["point_id"]]
        case _:
            return ["diagnostic", target, clause, point["point_id"]]


def _words(action_kind: str, problem: str, fix: str, instruction: str, sources: list[dict], **extra: object) -> dict:
    return dict(action_kind=action_kind, problem=problem, fix=fix, instruction=instruction, sources=sources, **extra)


def _supply(point: dict, evidence: list[dict], target: str, visible: Collection[str]) -> tuple[dict, list[str]] | None:
    checked = point.get("checked_versions")
    if not isinstance(checked, list) or target not in checked or not all(version in visible for version in checked):
        return None
    if (sources := _match_all(point.get("sources", ()), evidence)) is None:
        return None
    doc = point["document"].strip()
    if not doc:
        return None
    part = (point.get("part_number") or "").strip()
    found = (point.get("found_part_number") or "").strip()
    subject = f"零件号 {part} 的" if part else ""
    if point["mode"] == "missing":
        extra = {"missing_document": doc, **({"part_number": part} if part else {})}
        return _words("supply", f"缺少{subject}《{doc}》", "补交。", f"补交{subject}《{doc}》。", sources, **extra), ["document", "missing_document", doc, part] if part else []
    if point["mode"] == "wrong_part" and part and found and sources and any(s["file_version_id"] != target for s in sources):
        other = sorted({s["file_version_id"] for s in sources if s["file_version_id"] != target})
        row = _words("supply", f"提交的《{doc}》零件号为 {found}，不是 {part}", f"换成零件号 {part} 的《{doc}》。", f"换交{subject}《{doc}》；当前提交的零件号为 {found}。", sources)
        return row, ["document", "wrong_document", doc, part, *other]
    return None


def _target(point: dict, evidence: list[dict], target: str) -> tuple[dict, list[str]] | None:
    field = point["field"].strip()
    if not field:
        return None
    raw = point.get("source")
    if not isinstance(raw, dict) or raw.get("file_version_id") != target or (main := _match_source(raw, evidence)) is None:
        return None
    if (units := _match_all(point.get("unit_sources", ()), evidence)) is None:
        return None
    actual = str(point.get("actual", "")).strip()
    expect = point["expect"]
    shown = f"「{actual}」" if actual else "空白"
    rest = [u for u in units if u != main]
    match expect["kind"]:
        case "non_empty":
            bare = field.strip("“”")
            problem = f"“{bare}”没有填写" if not actual else f"“{bare}”写为「{actual}」，视为未填有效值"
            return _words("complete_field", problem, f"需要：“{bare}”填写实际内容。", f"在所示原件位置写明{field}。", [main, *rest]), ["missing_required_field", field]
        case "in_set":
            allowed = [str(x).strip() for x in expect.get("allowed", ()) if str(x).strip()]
            if not allowed:
                return None
            names = "、".join(f"「{a}」" for a in allowed)
            problem = f"{field}为{shown}，不在条款允许值（{names}）内"
            fix = f"依据原始记录核实{field}。填写有误时更正该栏，实际结果不符合条款时先整改并复核。"
            if exempt := expect.get("exempt_tokens"):
                exemptions = "、".join(f"「{value}」" for value in exempt)
                problem += f"，也不属于豁免值（{exemptions}）"
                fix = f"核对原件并填写实际{field}，原值为{exemptions}时豁免。"
            return _words("complete_field", problem, fix, f"{problem}。{fix}", [main, *rest]), []
        case "future_dates":
            day_only = expect["policy"]["precision"] == "day"
            cutoff = expect["as_of"].split("T")[0] if day_only else expect["as_of"].replace("T", " ")
            basis = "审核日" if day_only else "审核时刻"
            problem = f"{field}为{shown}，每个日期都须有效且晚于{basis} {cutoff}"
            fix = "请核对该行的实际整改计划，填写每个措施的有效截止日期。"
            return _words("verify", problem, fix, f"{problem}。{fix}", [main, *rest]), []
        case "in_bounds":
            if operands := expect.get("operands"):
                # Every source operand in the frozen derivation must be visible.
                raw_inputs = [source for key, value in operands.items() if key != "formula" for source in (value if isinstance(value, list) else [value]) if isinstance(source, dict)]
                if (inputs := _match_all(raw_inputs, evidence, required=True)) is None:
                    return None
                rest.extend(item for item in inputs if item != main and item not in rest)
            value, raw_unit = expect.get("value"), str(expect.get("unit", "")).strip()
            unit = "" if raw_unit in DIMENSIONLESS else raw_unit
            shown_limits, raw_limits = _bounds(expect, unit), _bounds(expect, raw_unit)
            if not shown_limits or value is None and not expect.get("require_number"):
                return None
            if expect.get("integer_only"):
                shown_limits.append("为整数")
                raw_limits.append("为整数")
            alternatives = "，或填写" + "、".join(token or "空白" for token in expect["allowed_tokens"]) if expect.get("allowed_tokens") else ""
            observed = f"{value} {unit}".strip() if value is not None else shown
            recorded = f"{value} {raw_unit}".strip() if value is not None else shown
            problem = f"{field}为 {observed}，条款要求{' 且 '.join(shown_limits)}{alternatives}"
            instruction = f"核对{field}：原件记录为 {recorded}，条款要求{' 且 '.join(raw_limits)}{alternatives}。"
            return _words("verify", problem, "核对后改正。", instruction, [main, *rest]), []
        case "equals":
            value, role = str(expect.get("authority_value", "")).strip(), str(expect.get("authority_role", "")).strip()
            if not value or not role:
                return None
            # The authority is shown only when the viewer may see it: never a value read from a hidden file.
            if (authority := _match_source(expect.get("authority_source"), evidence)) is None:
                return None
            problem, fix = f"{field}为{shown}，与权威来源{role}「{value}」不一致", f"参照{role}核对并将{field}改为「{value}」。"
            return _words("complete_field", problem, fix, f"{problem}。{fix}", [main, authority, *(u for u in units if u not in (main, authority))]), []
    return None


def _conflict(point: dict, evidence: list[dict]) -> dict | None:
    authority = point.get("authority_side")
    if authority not in (None, "left", "right"):
        return None
    left, right = _match_source(point["left_source"], evidence), _match_source(point["right_source"], evidence)
    extra = _match_all(point.get("extra_sources", ()), evidence)
    if left is None or right is None or extra is None:
        return None
    field, l_role, r_role, l_val, r_val = (point[key].strip() for key in ("field", "left_role", "right_role", "left_value", "right_value"))
    if not all((field, l_role, r_role, l_val, r_val)):
        return None
    problem = f"{field}不一致：{l_role}为「{l_val}」，{r_role}为「{r_val}」"
    instruction = f"核对{field}：{l_role}为「{l_val}」，{r_role}为「{r_val}」。"
    if authority is None:
        fix = f"核对{l_role}和{r_role}，改成一致。"
        instruction += "两处不一致，尚不能确定应改哪一处。"
    else:
        auth_role, auth_val, target_role = (l_role, l_val, r_role) if authority == "left" else (r_role, r_val, l_role)
        fix = f"以有效{auth_role}（{auth_val}）为基准核对{target_role}：若提交了非同版{auth_role}则换交有效基准件；若{target_role}按错误规格或标识编制，按基准重新核实后更新，勿直接涂改实测记录。"
        instruction += fix
    return _words("verify", problem, fix, instruction, [left, right, *(s for s in extra if s not in (left, right))])


def _scope(point: dict, evidence: list[dict]) -> dict | None:
    scope = point.get("scope")
    if not isinstance(scope, dict) or scope.get("checked") != scope.get("total") or scope.get("unread"):
        return None
    if (sources := _match_all(point["sources"], evidence, required=True)) is None:
        return None
    requirement, observation = (point[key].strip().rstrip(_END) for key in ("requirement", "observation"))
    if not requirement or not observation:
        return None
    return _words("verify", observation, f"需要：{requirement}。", f"要求：{requirement}。原件：{observation}。请核对所列依据。", sources)


def _gap(point: dict, evidence: list[dict]) -> dict | None:
    """The three evidence gaps; none of them asks the supplier for anything."""
    sources = _match_all(point.get("sources", ()), evidence, required=point["kind"] != "unread_gap")
    if sources is None:
        return None
    match point["kind"]:
        case "unread_gap":
            label, reason = (point[key].strip().rstrip(_END) for key in ("scope_label", "reason"))
            if not label or not reason:
                return None
            return _words("reread", f"尚未读全{label}：{reason}", f"对照原件核实{label}。", f"重新取证：{label}。未读到的原因：{reason}。", sources)
        case "rule_gap":
            quote, question = point["rule_quote"].strip(), point["question"].strip()
            if not quote or not question:
                return None
            if point.get("mode") == "review":
                return _words("review", f"条款「{quote}」要求人工核对本项", question, question, sources)
            return _words("clarify", f"条款「{quote}」口径待澄清", f"请规则负责人澄清：{question}", f"请规则负责人澄清「{quote}」：{question}", sources)
        case "blocked_gap":
            dep_clause, dep_point = point["dependency_clause_id"].strip(), point["dependency_point_id"].strip()
            if not dep_clause or not dep_point:
                return None
            return _words(
                "blocked",
                "前置检查项尚未确认",
                "前提明确后重新核对本项。",
                "前提尚未确认，本项暂不能完成核对；前提明确后重新检查本项。",
                sources,
                dependency_clause_id=dep_clause,
                dependency_point_id=dep_point,
            )
    return None


def _project_proof(point: dict, evidence: list[dict], target: str, status: str, visible: Collection[str], clause: str) -> dict | None:
    """One point of a schema 2 ``ClauseProof``: its words, authorized sources and obligation, or nothing."""
    if not isinstance(point["point_id"], str) or not point["point_id"] or point.get("merge_scope", "clause") not in MERGE_SCOPES:
        return None
    key: list[str] | None = None
    match point["kind"]:
        case "supply_defect":
            projected = _supply(point, evidence, target, visible)
            if projected and projected[1]:
                key = projected[1]
            elif projected:
                key = ["document", target, point["point_id"]] if point.get("merge_scope") in {"file", "batch"} else ["document", target, clause, point["point_id"]]
        case "target_defect":
            projected = _target(point, evidence, target)
            if projected and projected[1]:
                key = [projected[1][0], projected[1][1], target, point["point_id"]]
                if point.get("merge_scope", "clause") not in {"file", "batch"}:
                    key.insert(1, clause)
        case "conflict_defect":
            projected = (row, []) if (row := _conflict(point, evidence)) else None
        case "scope_defect":
            projected = (row, []) if (row := _scope(point, evidence)) else None
        case "unread_gap" | "rule_gap" | "blocked_gap":
            projected = (row, []) if (row := _gap(point, evidence)) else None
        case _:
            return None
    if not projected or status != "NG" and projected[0]["action_kind"] not in SQE_ACTIONS:
        return None
    if point["kind"] == "unread_gap" and point.get("merge_scope") == "file":
        # A reused point id alone cannot establish that two clauses need the same reading.
        # Bind the whole authorized gap without exposing a second copy of its excerpts in the key.
        if projected[0]["sources"]:
            key = ["unread_gap", target, hashlib.sha256(json.dumps(point, sort_keys=True).encode()).hexdigest()]
        else:
            key = ["diagnostic", target, clause, point["point_id"]]
    if key is None:
        key = ["diagnostic", target, point["point_id"]] if point.get("merge_scope", "clause") in {"file", "batch"} else ["diagnostic", target, clause, point["point_id"]]
    return dict(point_id=point["point_id"], kind=point["kind"], **projected[0], obligation_key=key)


def reviewer_actions(actions: Iterable[dict]) -> list[dict]:
    """What a reviewer checks besides a clause's result: its SQE actions without the stand-ins. The opinion's 待核对
    items and a file report's 「另需审核员核对」 read the same ones."""
    return [action for action in actions if action.get("action_kind") in SQE_ACTIONS and action.get("kind") not in PLACEHOLDERS]


def diagnostic_is_complete(check: dict) -> bool:
    """Whether the check's ``diagnostic_actions`` say all of its result. A known defect can coexist with unfinished
    coverage or an unanswered fact, and a schema 2 point may have no action in this view (INV-04)."""
    result = check.get("confirmation")
    if not isinstance(result, dict) or result.get("status") != "NG":
        result = ((check.get("finding") or {}).get("locator") or {}).get("semantic")
        if not isinstance(result, dict):
            return False
        if result.get("diagnostic_schema_version") != "2":
            return result.get("diagnostic_complete") is True

    proof = result.get("clause_proof") or result
    scope = proof.get("scope") or {}
    points = result.get("proof_points")
    listed = {action.get("point_id") for action in check.get("diagnostic_actions", ())}
    return (
        isinstance(points, list)
        and bool(points)
        and not proof.get("fact_questions")
        and not proof.get("fact_evaluation")
        and not scope.get("unread")
        and scope.get("checked") == scope.get("total")
        and all(isinstance(point, dict) and point.get("kind") not in {"unread_gap", "rule_gap", "blocked_gap"} and point.get("point_id") in listed for point in points)
    )


def project_diagnostic_actions(check: dict, *, visible_file_ids: Collection[str], target_file_version_id: str) -> list[dict]:
    """Present authorized evidence, never a source or value from a partially visible comparison.

    A list of actions is not a completeness assertion; the original finding remains unchanged.
    """
    finding = check.get("finding") or {}
    semantic = (finding.get("locator") or {}).get("semantic")
    if not isinstance(semantic, dict) or target_file_version_id not in visible_file_ids or finding.get("status") not in {"NG", "UNABLE", "ERR"}:
        return []
    clause = str((check.get("rule_item") or {}).get("id") or semantic.get("clause_id") or "")
    version = semantic.get("diagnostic_schema_version")
    if version == "2" and finding["status"] == "ERR":
        message = "检查执行失败，尚未取得业务结论。"
        return [dict(point_id="execution", kind="execution_failed", obligation_key=["diagnostic", target_file_version_id, clause, "execution"], **_words("reread", message, message, message, []))]
    points = semantic.get("proof_points" if version == "2" else "diagnostic_points" if version == "1" else "")
    if not isinstance(points, list):
        return []
    actions = []
    evidence = [e for e in check["evidence"] if e.get("file_version_id") in visible_file_ids and e.get("locator")]
    seen = set()
    for point in points:
        # An incomplete historical/foreign row cannot authorize an action or hide its original verdict.
        try:
            if version == "2":
                row = _project_proof(point, evidence, target_file_version_id, finding["status"], visible_file_ids, clause)
            else:
                row = _project_point(point, evidence, target_file_version_id, finding["status"], visible_file_ids, finding.get("suggestions"))
                if row:
                    row["obligation_key"] = _obligation(point, row, target_file_version_id, clause)
        except (KeyError, TypeError, AttributeError):
            continue
        if row and row["point_id"] not in seen:
            actions.append(row)
            seen.add(row["point_id"])
    return actions


def _linked(row: dict, owner_file: str | None) -> None:
    row["dependency_resolved"] = True
    if owner_file:
        row["dependency_file_version_id"] = owner_file
    row["instruction"] = row["fix"] = f"先处理「{row['dependency_clause_id']}」标出的前提，再复验本项；这不是第二项整改，也不代表复验通过。"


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
