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


def _bare_field(raw: object) -> str:
    cleaned = _text(raw).strip("“”\"'「」")
    if len(cleaned) > 2 and cleaned.endswith("字段"):
        cleaned = cleaned.removesuffix("字段").strip()
    return cleaned


_QUOTED_SPAN = re.compile(r"“([^”]+)”|「([^」]+)」|\"([^\"]+)\"")


def _structural_template(text: str) -> str:
    """Canonical structural skeleton of a checker's templated message, independent of row numbers or instance values."""
    cleaned = _text(text).rstrip(_END)
    cleaned = _QUOTED_SPAN.sub("「*」", cleaned)
    cleaned = re.sub(r"第\s*\d+\s*[行页表段列处组项号]", "第*处", cleaned)
    cleaned = re.sub(r"(?:读数栏|栏|表|序号)\s*\d+", "栏*", cleaned)
    return re.sub(r"[-+]?\d+(?:\.\d+)?", "#", cleaned)


def _single_slot_template(texts: list[str]) -> tuple[str, list[str], str] | None:
    """If every text differs only at one quoted slot, return (prefix, ordered_unique_tokens, suffix)."""
    if len(texts) < 2:
        return None
    matches = [list(_QUOTED_SPAN.finditer(item)) for item in texts]
    min_slots = min(len(m) for m in matches)
    if min_slots == 0 or max(len(m) for m in matches) != min_slots:
        return None
    for slot in range(min_slots):
        first_m = matches[0][slot]
        prefix, suffix = texts[0][: first_m.start()], texts[0][first_m.end() :]
        tokens: list[str] = []
        ok = True
        for item, item_matches in zip(texts, matches, strict=True):
            m = item_matches[slot]
            if item[: m.start()] != prefix or item[m.end() :] != suffix:
                ok = False
                break
            token = next((g for g in m.groups() if g is not None), "").strip()
            if not token:
                ok = False
                break
            tokens.append(token)
        if ok:
            unique = list(dict.fromkeys(tokens))
            if len(unique) >= 2:
                return prefix, unique, suffix
    return None


def _sample_quotes(values: Iterable[str], *, limit: int = 3, unit: str = "项") -> str:
    unique = list(dict.fromkeys(v for v in values if v))
    shown = "、".join(f"「{v}」" for v in unique[:limit])
    return shown + (f"等 {len(unique)} {unit}" if len(unique) > limit else "")


def _summarize_texts(texts: Iterable[str], *, count: int, limit: int = 2) -> str:
    cleaned = [_text(t).rstrip(_END) for t in texts if _text(t).rstrip(_END)]
    unique = list(dict.fromkeys(cleaned))
    if not unique:
        return f"共 {count} 处不符合条款要求"
    if len(unique) == 1:
        return f"共 {count} 处：{unique[0]}"
    if templated := _single_slot_template(unique):
        prefix, tokens, suffix = templated
        return f"共 {count} 处：{prefix}{_sample_quotes(tokens, limit=3)}{suffix}"
    examples = "；".join(unique[:limit])
    return f"共 {count} 处（如：{examples}" + ("等）" if len(unique) > limit else "）")


def _scope_fix(requirement: str, *, count: int = 1) -> str:
    req = _text(requirement).rstrip(_END)
    if not req or not re.search(r"\w", req):
        return GENERIC_FIX
    if req.startswith("请"):
        return f"{req}。"
    if req.startswith("该行"):
        body = req.removeprefix("该行").lstrip("的")
        return f"请确保所示 {count} 处{body}。" if count > 1 else f"请确保该行{body}。"
    if req.startswith("在"):
        return f"请对所示 {count} 处均{req}。" if count > 1 else f"请{req}。"
    if req.startswith(("核对", "核实", "补充", "补交", "换交", "修改", "更正", "按", "将", "确保", "使", "提供", "提交", "统一", "撤回", "附上", "补齐", "检查", "依据", "参照")):
        return f"请对所示 {count} 处{req}。" if count > 1 else f"请{req}。"
    if req.startswith("有"):
        return f"请补充提供满足以下要求的资料或记录：{req}。"
    if modal := re.match(r"^([^，。；：]{0,24}?)(应当|必须|须且仅须|应|须)(.+)$", req):
        subj, word, pred = modal.group(1).strip(), modal.group(2), modal.group(3).strip()
        if pred:
            if word == "须且仅须":
                pred = f"仅{pred}"
            if not subj:
                return f"请对所示 {count} 处均{pred}。" if count > 1 else f"请{pred}。"
            return f"请确保所示 {count} 处{subj}均{pred}。" if count > 1 else f"请确保{subj}{pred}。"
    return f"请确保所示 {count} 处均满足：{req}。" if count > 1 else f"请确保{req}。"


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
    # Historical Schema v1 persisted findings encoded batch obligations in point_id before merge_scope existed.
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
    bare = _bare_field(field)
    if not bare:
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
            problem = f"「{bare}」未填写" if not actual else f"「{bare}」填为「{actual}」，属无效占位（视为未填有效值）"
            fix = f"请补充填写有效的「{bare}」。"
            instruction = f"请在所示原件位置补充填写有效的「{bare}」。" if not actual else f"{problem}。{fix}"
            return _words("complete_field", problem, fix, instruction, [main, *rest]), ["missing_required_field", field]
        case "in_set":
            allowed = [str(x).strip() for x in expect.get("allowed", ()) if str(x).strip()]
            if not allowed:
                return None
            names = "、".join(f"「{a}」" for a in allowed)
            problem = f"「{bare}」为{shown}，不在条款允许值（{names}）内"
            fix = f"请依据原始记录核实「{bare}」（允许值：{names}）：填写有误时更正该栏，实际结果不达标时请先完成整改复检。"
            if exempt := expect.get("exempt_tokens"):
                exemptions = "、".join(f"「{value}」" for value in exempt)
                problem += f"，也不属于豁免值（{exemptions}）"
                fix = f"请核对原件并填写有效的「{bare}」（允许值：{names}；原值为{exemptions}时豁免）。"
            return _words("complete_field", problem, fix, f"{problem}。{fix}", [main, *rest]), []
        case "future_dates":
            day_only = expect["policy"]["precision"] == "day"
            cutoff = expect["as_of"].split("T")[0] if day_only else expect["as_of"].replace("T", " ")
            basis = "审核日" if day_only else "审核时刻"
            problem = f"「{bare}」为{shown}，每个日期均须真实有效且晚于{basis} {cutoff}"
            fix = "请核实该项实际整改计划，填写有效且未过期的目标完成日期。"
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
            req_bounds = " 且 ".join(shown_limits) + alternatives
            problem = f"「{bare}」为 {observed}，条款要求{req_bounds}"
            if value is None:
                fix = f"请核实并填写满足条款要求（{req_bounds}）的有效数值。"
            else:
                fix = f"请对照原始数据核实「{bare}」（要求{req_bounds}）：若录入有误请按原始记录更正；若实测或计算未达标，请按条款完成整改闭环或提交有效批准依据，勿直接涂改实测数据。"
            instruction = f"核对「{bare}」：原件记录为 {recorded}，条款要求{' 且 '.join(raw_limits)}{alternatives}。{fix}"
            return _words("verify", problem, fix, instruction, [main, *rest]), []
        case "equals":
            value, role = str(expect.get("authority_value", "")).strip(), str(expect.get("authority_role", "")).strip()
            if not value or not role:
                return None
            # The authority is shown only when the viewer may see it: never a value read from a hidden file.
            if (authority := _match_source(expect.get("authority_source"), evidence)) is None:
                return None
            problem = f"「{bare}」为{shown}，与权威来源{role}「{value}」不一致"
            fix = f"请以{role}为基准核对，并将「{bare}」统一改为「{value}」。"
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
    bare = _bare_field(field)
    if not all((bare, l_role, r_role, l_val, r_val)):
        return None
    problem = f"「{bare}」不一致：{l_role}为「{l_val}」，{r_role}为「{r_val}」"
    instruction = f"核对「{bare}」：{l_role}为「{l_val}」，{r_role}为「{r_val}」。"
    if authority is None:
        fix = f"请核对{l_role}和{r_role}中的「{bare}」，确认正确依据后改成一致。"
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
    requirement, observation = (_text(point[key]).rstrip(_END) for key in ("requirement", "observation"))
    if not requirement or not observation:
        return None
    fix = _scope_fix(requirement)
    return _words("verify", observation, fix, f"要求：{requirement}。原件：{observation}。{fix}", sources)


def _gap(point: dict, evidence: list[dict]) -> dict | None:
    """The three evidence gaps; none of them asks the supplier for anything."""
    sources = _match_all(point.get("sources", ()), evidence, required=point["kind"] != "unread_gap")
    if sources is None:
        return None
    match point["kind"]:
        case "unread_gap":
            label, reason = (_text(point[key]).rstrip(_END) for key in ("scope_label", "reason"))
            if not label or not reason:
                return None
            bare = _bare_field(label) or label
            return _words("reread", f"待核实「{bare}」：{reason}", f"请对照原件核实「{bare}」。", f"待核实「{bare}」：{reason}。", sources)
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


def _root_cause_key(point: dict, action: dict) -> tuple:
    """Deterministic typed root-cause identity within one (target_file, clause) execution."""
    kind = point["kind"]
    scope = point.get("merge_scope", "clause")
    base = (kind, scope, action["action_kind"])
    if explicit := point.get("group_key"):
        return (*base, "explicit", str(explicit).strip())
    match kind:
        case "supply_defect":
            return (*base, point["mode"], point["document"].strip(), (point.get("part_number") or "").strip(), (point.get("found_part_number") or "").strip(), tuple(action["obligation_key"]))
        case "target_defect":
            bare = _bare_field(point["field"])
            expect = point["expect"]
            ek = expect["kind"]
            if ek == "non_empty":
                return (*base, bare, ek)
            if ek == "in_set":
                return (*base, bare, ek, tuple(str(x).strip() for x in expect.get("allowed", ())), tuple(str(x).strip() for x in expect.get("exempt_tokens", ())))
            if ek == "future_dates":
                cutoff = expect["as_of"].split("T")[0] if expect["policy"]["precision"] == "day" else expect["as_of"]
                return (*base, bare, ek, expect["policy"]["precision"], cutoff)
            if ek == "equals":
                return (*base, bare, ek, str(expect.get("authority_role", "")).strip(), str(expect.get("authority_value", "")).strip())
            if ek == "in_bounds":
                if operands := expect.get("operands"):
                    formula = str((operands.get("formula") or {}).get("kind") or "formula")
                    return (*base, bare, "in_bounds_formula", formula)
                return (
                    *base,
                    bare,
                    ek,
                    str(expect.get("unit", "")).strip(),
                    str(expect.get("lower")),
                    bool(expect.get("lower_inclusive", True)),
                    str(expect.get("upper")),
                    bool(expect.get("upper_inclusive", True)),
                    bool(expect.get("integer_only")),
                    tuple(str(t) for t in expect.get("allowed_tokens", ())),
                )
        case "conflict_defect":
            return (*base, _bare_field(point["field"]), point["left_role"].strip(), point["right_role"].strip(), point.get("authority_side"))
        case "scope_defect":
            return (*base, _text(point["rule_quote"]), _structural_template(point["requirement"]))
        case "unread_gap":
            if scope == "file":
                return (*base, "file_shared", tuple(action["obligation_key"]), point["point_id"])
            return (*base, _bare_field(point["scope_label"]) or _text(point["scope_label"]), point.get("failure"), _structural_template(point["reason"]))
        case "rule_gap":
            return (*base, point.get("mode", "clarify"), _text(point["rule_quote"]), _structural_template(point["question"]))
        case "blocked_gap":
            return (*base, point["dependency_clause_id"].strip(), point["dependency_point_id"].strip(), point["point_id"])
    return (*base, point["point_id"])


def _merge_group(entries: list[tuple[dict, dict]]) -> list[dict]:
    """Fold same-root-cause Schema v2 actions into one FindingGroup action, preserving every coordinate and point_id.

    Small pairwise cross-file conflicts (<=3 without explicit group_key) stay 1-to-1 so each row names its exact pair.
    """
    if len(entries) == 1:
        return [entries[0][1]]
    first_point, first_action = entries[0]
    if first_point["kind"] == "conflict_defect" and not first_point.get("group_key") and len(entries) <= 3:
        return [action for _pt, action in entries]
    count = len(entries)
    point_ids = [action["point_id"] for _pt, action in entries]
    merged_sources: list[dict] = []
    seen_sources: set[str] = set()
    for _pt, action in entries:
        for src in action.get("sources", ()):
            sig = json.dumps([src.get("file_version_id"), src.get("locator"), src.get("excerpt", "")], ensure_ascii=False, sort_keys=True)
            if sig not in seen_sources:
                seen_sources.add(sig)
                merged_sources.append(src)

    kind = first_point["kind"]
    problem, fix, instruction = first_action["problem"], first_action["fix"], first_action["instruction"]
    match kind:
        case "target_defect":
            bare = _bare_field(first_point["field"])
            expect = first_point["expect"]
            ek = expect["kind"]
            actuals = [str(pt.get("actual", "")).strip() for pt, _act in entries]
            if ek == "non_empty":
                blanks = sum(1 for a in actuals if not a)
                tokens = [a for a in actuals if a]
                if blanks == count:
                    problem = f"「{bare}」共 {count} 处未填写"
                elif blanks == 0:
                    problem = f"「{bare}」共 {count} 处填为{_sample_quotes(tokens, unit='种写法')}，属无效占位（视为未填有效值）"
                else:
                    problem = f"「{bare}」共 {count} 处未填有效值（空白 {blanks} 处，无效占位{_sample_quotes(tokens, unit='种写法')} {count - blanks} 处）"
                fix = f"请在所示 {count} 处位置补充填写有效的「{bare}」。"
                instruction = f"{problem}。{fix}"
            elif ek == "in_set":
                allowed = "、".join(f"「{str(x).strip()}」" for x in expect.get("allowed", ()) if str(x).strip())
                recorded = _sample_quotes([a or "空白" for a in actuals], unit="种值")
                problem = f"「{bare}」共 {count} 处不在条款允许值（{allowed}）内（原件记录为{recorded}）"
                if exempt := expect.get("exempt_tokens"):
                    problem += "，也不属于豁免值（" + "、".join(f"「{v}」" for v in exempt) + "）"
                instruction = f"{problem}。{fix}"
            elif ek == "future_dates":
                day_only = expect["policy"]["precision"] == "day"
                cutoff = expect["as_of"].split("T")[0] if day_only else expect["as_of"].replace("T", " ")
                basis = "审核日" if day_only else "审核时刻"
                recorded = _sample_quotes([a or "空白" for a in actuals], unit="种值")
                problem = f"「{bare}」共 {count} 处日期无效或不晚于{basis} {cutoff}（原件记录为{recorded}）"
                fix = f"请逐项核实所示 {count} 处的实际整改计划，填写有效且未过期的目标完成日期。"
                instruction = f"{problem}。{fix}"
            elif ek == "equals":
                value, role = str(expect.get("authority_value", "")).strip(), str(expect.get("authority_role", "")).strip()
                recorded = _sample_quotes([a or "空白" for a in actuals], unit="种值")
                problem = f"「{bare}」共 {count} 处与权威来源{role}「{value}」不一致（原件记录为{recorded}）"
                fix = f"请以{role}为基准核对，并将所示 {count} 处「{bare}」统一改为「{value}」。"
                instruction = f"{problem}。{fix}"
            elif ek == "in_bounds":
                examples = list(dict.fromkeys(act["problem"] for _pt, act in entries))
                if expect.get("operands"):
                    problem = _summarize_texts(examples, count=count, limit=2)
                    fix = f"请逐项核实所示 {count} 处「{bare}」：若录入有误请按原始记录更正；若实测或计算未达标，请按条款完成整改闭环或提交有效批准依据，勿直接涂改实测数据。"
                else:
                    raw_unit = str(expect.get("unit", "")).strip()
                    unit = "" if raw_unit in DIMENSIONLESS else raw_unit
                    limits = _bounds(expect, unit)
                    if expect.get("integer_only"):
                        limits.append("为整数")
                    alternatives = "，或填写" + "、".join(token or "空白" for token in expect["allowed_tokens"]) if expect.get("allowed_tokens") else ""
                    req_bounds = " 且 ".join(limits) + alternatives
                    vals = [f"{pt['expect']['value']} {unit}".strip() if pt["expect"].get("value") is not None else (a or "空白") for pt, a in zip((e[0] for e in entries), actuals, strict=True)]
                    problem = f"「{bare}」共 {count} 处未满足条款要求（要求{req_bounds}；原件记录如{_sample_quotes(vals, unit='处')}）"
                instruction = f"{problem}。{fix}"
        case "conflict_defect":
            bare = _bare_field(first_point["field"])
            l_role, r_role = first_point["left_role"].strip(), first_point["right_role"].strip()
            pairs = list(dict.fromkeys(f"{l_role}「{pt['left_value'].strip()}」/ {r_role}「{pt['right_value'].strip()}」" for pt, _act in entries))
            shown_pairs = "；".join(pairs[:2]) + ("等" if len(pairs) > 2 else "")
            problem = f"「{bare}」共 {count} 处不一致（如：{shown_pairs}）"
            instruction = f"{problem}。" + ("两处不一致，尚不能确定应改哪一处。" if first_point.get("authority_side") is None else fix)
        case "scope_defect":
            observations = [_text(pt["observation"]).rstrip(_END) for pt, _act in entries]
            requirements = [_text(pt["requirement"]).rstrip(_END) for pt, _act in entries]
            problem = _summarize_texts(observations, count=count, limit=2)
            unique_reqs = list(dict.fromkeys(requirements))
            if len(unique_reqs) == 1:
                synth_req = unique_reqs[0]
                fix = _scope_fix(synth_req, count=count)
            elif templated := _single_slot_template(unique_reqs):
                prefix, tokens, suffix = templated
                synth_req = f"{prefix}{_sample_quotes(tokens, limit=3)}{suffix}"
                fix = _scope_fix(synth_req, count=1)
            else:
                synth_req = unique_reqs[0]
                fix = _scope_fix(synth_req, count=count)
            instruction = f"要求：{synth_req}。原件：{problem}。{fix}"
        case "unread_gap":
            label = _bare_field(first_point["scope_label"]) or _text(first_point["scope_label"]).rstrip(_END)
            reasons = [_text(pt["reason"]).rstrip(_END) for pt, _act in entries]
            unique_reasons = list(dict.fromkeys(reasons))
            if len(unique_reasons) == 1:
                body = unique_reasons[0]
            elif templated := _single_slot_template(unique_reasons):
                prefix, tokens, suffix = templated
                body = f"{prefix}{_sample_quotes(tokens, limit=3)}{suffix}"
            else:
                body = "；".join(unique_reasons[:2]) + ("等" if len(unique_reasons) > 2 else "")
            problem = f"待核实「{label}」（共 {count} 处）：{body}"
            fix = f"请对照原件核实所示 {count} 处「{label}」。"
            instruction = f"{problem}。"
        case "rule_gap":
            quote = first_point["rule_quote"].strip()
            questions = list(dict.fromkeys(pt["question"].strip() for pt, _act in entries))
            joined_q = questions[0] if len(questions) == 1 else f"{questions[0]}（共 {count} 处，如：{'；'.join(questions[:2])}等）"
            if first_point.get("mode") == "review":
                problem = f"条款「{quote}」要求人工核对本项（共 {count} 处）"
                fix = instruction = joined_q
            else:
                problem = f"条款「{quote}」口径待澄清（共 {count} 处）"
                fix = f"请规则负责人澄清：{joined_q}"
                instruction = f"请规则负责人澄清「{quote}」：{joined_q}"

    return [
        {
            **first_action,
            "point_ids": point_ids,
            "occurrence_count": count,
            "problem": problem,
            "fix": fix,
            "instruction": instruction,
            "sources": merged_sources,
        }
    ]


def diagnostic_is_complete(check: dict) -> bool:
    """Whether the check's ``diagnostic_actions`` say all of its result. A known defect can coexist with unfinished
    coverage or an unanswered fact, and a schema 2 point may have no action in this view."""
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
    listed = {pid for action in check.get("diagnostic_actions", ()) for pid in (action.get("point_ids") or (action.get("point_id"),)) if isinstance(pid, str) and pid}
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
    actions: list[dict] = []
    grouped_v2: dict[tuple, list[tuple[dict, dict]]] = {}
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
            seen.add(row["point_id"])
            if version == "2":
                grouped_v2.setdefault(_root_cause_key(point, row), []).append((point, row))
            else:
                actions.append(row)
    if version == "2":
        return [merged for entries in grouped_v2.values() for merged in _merge_group(entries)]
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
                for pid in row.get("point_ids") or (row["point_id"],):
                    targets.setdefault((check["rule_item"]["id"], str(pid)), []).append((owner_file, row))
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
