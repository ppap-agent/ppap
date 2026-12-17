"""The package report of one finished round: what the whole submission came to, what is missing, which files have no
result and what to fix first, frozen as one plain JSON (``package_input``) that the PDF and the Feishu document render.

A pure projection of the round's frozen result (INV-11, INV-14): no model call, no checker run, no original read. Its
items are the opinion's (``opinion_sheet.project_round``), numbered as the Feishu Project records number them; each
file's figures are counted as a file report's chapter one counts them (``documents.audit_pdf.file_summary``), from
the same clause outcomes the items come from. A file names its report only when the round made one, and is marked
where its figures are not that report's: original facts settled some of its clauses (``facts``), or the report was
frozen under the rules of its day (``differs``). A file whose audit failed without an NG has no figures. A finding is
one NG clause of one file (an NG result that names no clause counts once for its file), and each file's 不符合 counts
its findings; an item fixes one or more findings and is counted once however many it fixes (INV-01, INV-07); a
finding names its items and, apart, its checks. Only a document a checker proved missing counts as missing; a type of
the customer's type set that no input has is listed apart and never counted (2026-12-14). A round that did not run to
its end has, as its opinion, no items: only the files without a result. Text is for people: file names and clause
numbers, never an internal id outside the ``file_version_id`` keys.
"""

from __future__ import annotations

import json

from documents.audit_pdf import file_summary

from product.customers import RegisteredCustomer, by_key, customer_name, input_type, type_names
from product.files import original_filename
from product.opinion_sheet import SUPPLIER_ACTIONS, Check, Row, project_round
from product.report_evidence import comparison
from product.store.task_view import report_eligible, round_file_audits

VERSION = 1
REPORT_SUFFIX = "-审核报告.pdf"
# What the cover says the package is about, each as every audited file's recognition reads it.
IDENTITY = ("customer", "project", "model", "part_number", "part")
# Most urgent first: an unleveled NG fails its file as A and B do, so it ranks before C (INV-08).
LEVELS = ("A", "B", None, "C")
REFERENCE_REASON = "比对资料，不单独审核"
UNMAPPED = "未对应条款"
INCOMPLETE = "审核未完成"
# A file whose audit failed with no NG: neither a conclusion nor a count stands (#385 content3-2).
FAILED = "未取得完整结果"
# A file the round made no report for, though its results would have one today (#385 content3-1).
NOT_MADE = "这一轮结束时没有为它生成单份报告。"
# What a file report's chapter one says of its file (``file_summary``).
FIGURES = ("conclusion", "rating", "ng", "pending")


def _type_name(registered: RegisteredCustomer | None, code: str | None) -> str | None:
    """The name people read for a type code, as the opinion names a file's type."""
    if not code:
        return None
    # Li Auto and NIO use one rule label for two distinct input types.
    if code in {"T01", "T01a"} and registered and registered.type_set and code in registered.type_set.types:
        return input_type(registered, code)["name"]
    return type_names().get(code) or code


def _report_filename(name: str) -> str:
    """The name the Worker gives a file's report PDF."""
    return original_filename(name)[: 255 - len(REPORT_SUFFIX)] + REPORT_SUFFIX


def _no_report_reason(audit: dict | None) -> str:
    """Why a file has no formal report, as the report page says it; a failed execution says why it failed."""
    if not audit:
        return "尚未取得全部审核项的结果"
    failure = audit.get("failure") if audit["execution"] == "review_failed" else None
    message = failure.get("message") if isinstance(failure, dict) else None
    return message if isinstance(message, str) and message.strip() else str(audit["report"]["reason"])


def _severity(check: dict) -> str | None:
    semantic = ((check.get("finding") or {}).get("locator") or {}).get("semantic")
    level = semantic.get("severity") if isinstance(semantic, dict) else None
    return level if level in {"A", "B", "C"} else None


def _defect_category(action: dict, point: dict | None) -> tuple[str, str]:
    """Typed defect category and count unit of a projected supplier action, never inferred from prose."""
    kind = str(action.get("kind") or "")
    if kind == "missing_document" or (kind == "supply_defect" and ((point or {}).get("mode") == "missing" or "missing_document" in action)):
        return "缺少文件", "份"
    if kind in {"wrong_document", "supply_defect"}:
        return "文件零件号不符", "份"
    if kind == "missing_required_field":
        return "必填项未填", "处"
    if kind == "out_of_range":
        return "数值超出范围", "处"
    if kind == "target_defect":
        expect = (point or {}).get("expect")
        expect_kind = expect.get("kind") if isinstance(expect, dict) else ""
        return {
            "non_empty": ("必填项未填", "处"),
            "in_bounds": ("数值超出范围", "处"),
            "in_set": ("不在允许值内", "处"),
            "equals": ("与权威来源不一致", "处"),
            "future_dates": ("日期不满足期限", "处"),
        }.get(str(expect_kind), ("字段不符合要求", "处"))
    if kind in {"conflict_defect", "mismatch"}:
        return "两处不一致", "处"
    if kind in {"scope_defect", "condition_failed"}:
        return "不满足条款要求", "处"
    return "不符合项", "处"


def _summarize_clause_fixes(fid: str, clause: str, check: dict | None, total: int) -> str:
    """Summarize >1 supplier items on one finding strictly from typed ``ProofPoint`` / ``DiagnosticPoint`` kinds."""
    if not check:
        return f"不符合项 {total} 处"
    confirmation = check.get("confirmation")
    confirmed = confirmation.get("proof_points") if isinstance(confirmation, dict) else None
    if isinstance(confirmed, list):
        raw_points: object = confirmed
    else:
        semantic = ((check.get("finding") or {}).get("locator") or {}).get("semantic")
        semantic = semantic if isinstance(semantic, dict) else {}
        raw_points = semantic.get("proof_points" if semantic.get("diagnostic_schema_version") == "2" else "diagnostic_points")
    points = {str(p["point_id"]): p for p in raw_points if isinstance(p, dict) and p.get("point_id")} if isinstance(raw_points, list) else {}
    unique: dict[str, dict] = {}
    for action in check.get("diagnostic_actions", ()):
        if action.get("action_kind") in SUPPLIER_ACTIONS:
            raw_key = (
                ["missing_document", str(action["missing_document"]), str(action.get("part_number") or "")]
                if action.get("missing_document")
                else action.get("obligation_key") or [fid, clause, action.get("point_id")]
            )
            unique.setdefault(json.dumps(raw_key, ensure_ascii=False), action)
    if len(unique) != total:
        return f"不符合项 {total} 处"
    counts: dict[tuple[str, str], int] = {}
    for action in unique.values():
        category = _defect_category(action, points.get(str(action.get("point_id"))))
        counts[category] = counts.get(category, 0) + 1
    return "、".join(f"{label} {count} {unit}" for (label, unit), count in counts.items())


def _settled_by_facts(audit: dict) -> bool:
    """Whether original facts confirmed after the machine result changed one of the file's clauses: its figures then
    differ from its own report's, which is frozen with the machine result."""
    return any(check.get("confirmation") and check["outcome"] != (check.get("finding") or {}).get("status") for check in audit["checks"])


def _identity(recognition: dict[str, dict], targets: list[str]) -> dict[str, dict]:
    """Each identity field over the audited files: its different values, each with how many files read it, most first,
    and how many files read none. The cover names a value as the package's only when every file reads it, and never
    picks one of several (strict identity: different values are different parts)."""
    found: dict[str, dict] = {key: {"values": {}, "unread": 0} for key in IDENTITY}
    for fid in targets:
        for key in IDENTITY:
            value = (recognition.get(fid) or {}).get(key)
            if isinstance(value, str) and value.strip():
                found[key]["values"][value.strip()] = found[key]["values"].get(value.strip(), 0) + 1
            else:
                found[key]["unread"] += 1
    return {
        key: {"values": [{"value": value, "files": count} for value, count in sorted(field["values"].items(), key=lambda pair: -pair[1])], "unread": field["unread"]} for key, field in found.items()
    }


def _absent_types(registered: RegisteredCustomer | None, type_codes: dict[str, str | None]) -> dict | None:
    """The customer's types no input of the round has: listed, never counted as missing; None when the customer has no
    type set."""
    if not registered or not registered.type_set or not registered.type_set.types:
        return None
    present = {code for code in type_codes.values() if code}
    return {"version": registered.type_set.version, "types": [{"code": code, "name": _type_name(registered, code)} for code in registered.type_set.types if code not in present]}


def _excluded_file(item: dict) -> dict:
    """Only a frozen file version proves receipt. A request id alone can precede any transfer."""
    stage = item.get("stage")
    if stage not in ("selection", "transfer", "receipt"):
        stage = "uploaded" if item.get("file_version_id") else "unknown"
    return {"name": str(item.get("name") or ""), "reason": str(item.get("reason") or ""), "stage": stage}


def target_figures(audit: dict | None, *, incomplete: bool) -> dict:
    """Figures for one target in the package report and the native work item opinion."""
    if incomplete:
        return {"conclusion": INCOMPLETE, "rating": None, "ng": None, "pending": None}
    if not audit:
        return {"conclusion": None, "rating": None, "ng": 0, "pending": 0}
    figures = file_summary({"audit": audit})
    # A technical failure alone supplies neither a business verdict nor a count of pending clauses.
    if audit["execution"] == "review_failed" and not figures["ng"]:
        figures.update(conclusion=FAILED, rating=FAILED, ng=None, pending=None)
    return figures


def build_package_input(
    *,
    round: dict,
    files: list[dict],
    customer: str,
    task_number: str,
    round_number: int,
    audited_at: str,
    excluded_files: list[dict],
    recognition: dict[str, dict],
    type_codes: dict[str, str | None],
    previous: dict | None,
    file_reports: dict[str, dict],
    meego: bool,
    backfilled: bool,
    node_name: str | None = None,
) -> dict:
    """The frozen content of a round's package report.

    ``round`` is the finished round as its file reports read it (``inputs``, ``findings``, ``coverage``, ``execution``,
    ``failure``…), with ``fact_results``: the confirmed original facts its frozen Feishu Project opinion counted, none
    otherwise (as its file reports); ``files`` the task's file rows in draft
    order, reference files included, as the round's opinion reads them (``file``, ``match`` and, for a Feishu Project
    round, the attachment's ``display_name``); ``customer`` the chosen rule set's key; ``round_number`` the number its
    items carry; ``recognition`` each file's frozen recognition;
    ``type_codes`` each input's type code; ``previous`` the ``package_summary`` of the round it re-audits;
    ``file_reports`` each audited file the round's result attempt has a report job for, by file version, with the
    figures that job's frozen content gives (``file_summary`` of its ``report_input``); ``meego`` whether the round
    goes back to a Feishu Project work item, whose opinion numbers its items; ``backfilled`` whether it is built after the
    round's completion (backfill or regeneration), when its file reports may have been written under earlier rules."""
    inputs = round["inputs"]
    registered = by_key(customer)
    audits = round_file_audits(round, {item["file_version_id"] for item in inputs}, for_report=True)
    projection = project_round(number=round_number, audits=audits, files=files, round_inputs=inputs, customer=customer, execution=round["execution"])
    incomplete = round["execution"] == "failed"
    sheet = projection.sheet
    drafted = [row for row in files if isinstance(row.get("file"), dict)]
    raw = {**{item["file_version_id"]: item.get("original_filename") for item in inputs}, **{row["file"]["id"]: row["file"].get("original_filename") for row in drafted}}
    # A file is named as its opinion names it: a Feishu Project attachment by its label.
    names = {fid: str(name or "未命名文件") for fid, name in raw.items()}
    names.update({row["file"]["id"]: str(row["display_name"]) for row in drafted if row.get("display_name")})
    documents = {fid: document for fid, _name, document in projection.files}
    names.update({fid: name for fid, name, _document in projection.files})
    roles = {item["file_version_id"]: item["role"] for item in inputs}
    order = list(dict.fromkeys([*(row["file"]["id"] for row in drafted), *roles]))
    targets = list(dict.fromkeys([*documents, *(fid for fid in order if roles.get(fid) == "target")]))
    references = [fid for fid in order if roles.get(fid) == "reference"]

    listed: list[dict] = []
    no_result: list[dict] = []
    for fid in targets:
        audit = audits.get(fid)
        figures = target_figures(audit, incomplete=incomplete)
        facts = not incomplete and bool(audit and _settled_by_facts(audit))
        # The report the round made, never one today's rules would make (#385 content3-1).
        made = file_reports.get(fid)
        if made is not None:
            report = {"filename": _report_filename(raw.get(fid) or names[fid]), "reason": None}
        else:
            eligible = audit and report_eligible(audit["checks"], audit["execution"] != "completed", audit["unmapped_findings"])
            report = {"filename": None, "reason": NOT_MADE if eligible else _no_report_reason(audit)}
            no_result.append({"name": names[fid], "reason": report["reason"]})
        # Facts say why a file's figures are not its report's; otherwise the report counted under its day's rules.
        differs = made is not None and not facts and any(figures[key] != made[key] for key in FIGURES)
        document = documents.get(fid) or _type_name(registered, type_codes.get(fid))
        file_entry = {"file_version_id": fid, "name": names[fid], "type": document, "role": "target", **figures, "facts": facts, "differs": differs, "report": report}
        if audit and "deep_review" in audit:
            file_entry["deep_review"] = audit["deep_review"]
        listed.append(file_entry)
    for fid in references:
        listed.append(
            {
                "file_version_id": fid,
                "name": names[fid],
                "type": _type_name(registered, type_codes.get(fid)),
                "role": "reference",
                "conclusion": None,
                "rating": None,
                "ng": 0,
                "pending": 0,
                "facts": False,
                "differs": False,
                "report": {"filename": None, "reason": REFERENCE_REASON},
            }
        )

    rows: dict[tuple[str, str], list[Row]] = {}
    missing_rows: list[Row] = []
    fixes = 0
    for group in sheet.groups:
        for row in group.rows:
            if not isinstance(row, Row):
                continue
            if group.kind == "missing":
                missing_rows.append(row)
            else:
                fixes += 1
            for pair in projection.findings.get(row.number, ()):
                rows.setdefault(pair, []).append(row)
    checks: dict[tuple[str, str], list[Check]] = {}
    for check in sheet.checks:
        for pair in projection.findings.get(check.number, ()):
            checks.setdefault(pair, []).append(check)

    findings: list[dict] = []
    details: list[dict] = []
    comparisons: list[dict] = []
    for rank, fid in enumerate(targets):
        audit = audits.get(fid)
        if not audit or incomplete:
            continue
        if customer == "UAES" and (table := comparison(type_codes.get(fid), audit, names)):
            comparisons.append(table)
        found = [(index, str(check["rule_item"]["id"]), check) for index, check in enumerate(audit["checks"]) if check.get("outcome") == "NG"]
        if any(finding.get("status") == "NG" for finding in audit["unmapped_findings"]):
            found.append((len(audit["checks"]), "", None))
        clauses = []
        for index, clause, check in found:
            rule = check["rule_item"] if check else {}
            title = str(rule.get("category") or clause) if check else UNMAPPED
            level = _severity(check) if check else None
            own = rows.get((fid, clause), [])
            asked = checks.get((fid, clause), [])
            if own:
                problem = own[0].problem if len(own) == 1 else _summarize_clause_fixes(fid, clause, check, len(own))
            else:
                problem = str((check or {}).get("finding", {}).get("suggestions") or "不符合条款要求")
            # The supplier's items and the reviewer's checks apart: a check is never an order to fix (#385 content2-3).
            finding = {
                "level": level,
                "file": names[fid],
                "file_version_id": fid,
                "clause": clause,
                "title": title,
                "problem": problem,
                "fixes": [row.number for row in own],
                "checks": [entry.number for entry in asked],
            }
            findings.append({**finding, "_order": (LEVELS.index(level), rank, index)})
            shared = {row.fix for row in own}
            common = shared.pop() if len(own) > 1 and len(shared) == 1 else None
            clauses.append(
                {
                    "clause": clause,
                    "title": title,
                    "level": level,
                    "text": str(rule.get("rule_to_check") or ""),
                    "fix": common,
                    "rows": [{"number": row.number, "problem": row.problem, "fix": "" if common else row.fix, "location": projection.locations.get((row.number, fid), row.location)} for row in own],
                    "checks": [entry.number for entry in asked],
                    "recheck": f"重审时重新核对《{documents.get(fid) or names[fid]}》" + (clause or "中未对应条款的问题"),
                }
            )
        if clauses:
            details.append({"file": names[fid], "file_version_id": fid, "type": documents.get(fid), "clauses": clauses})
    findings.sort(key=lambda finding: finding["_order"])
    for finding in findings:
        del finding["_order"]

    # The clauses without a verdict, as the files' figures count them; a round that did not run to its end has none.
    pending = None if incomplete else sum(entry["pending"] or 0 for entry in listed if entry["role"] == "target")
    return {
        "version": VERSION,
        "filename": f"{task_number}-节点审核报告.pdf" if node_name else f"{task_number}-整包审核报告.pdf",
        "task_number": task_number,
        "round_number": round_number,
        "execution": "failed" if round["execution"] == "failed" else "completed",
        "meego": meego,
        "backfilled": backfilled,
        "conclusion": projection.conclusion,
        "audited_at": audited_at,
        "rule_group": customer_name(customer),
        "recognition": _identity(recognition, targets),
        "scope": {"targets": len(targets), "references": len(references), **({"node_name": node_name} if node_name else {})},
        "counts": {"findings": len(findings), "fixes": fixes, "missing": len(missing_rows), "checks": len(sheet.checks)},
        "missing": {
            "documents": [{"number": row.number, "problem": row.problem, "fix": row.fix} for row in missing_rows],
            "not_submitted": [_excluded_file(item) for item in excluded_files] + [{"name": names[fid], "stage": "uploaded", "reason": REFERENCE_REASON} for fid in references],
            "no_result": no_result,
            "absent_types": _absent_types(registered, type_codes),
            "pending": pending,
        },
        "previous": previous,
        "files": listed,
        "findings": findings,
        "checks": [{"number": check.number, "file": check.file, "location": check.location, "check": check.check} for check in sheet.checks],
        "details": details,
        "comparisons": comparisons,
    }


def package_summary(package_input: dict) -> dict:
    """What a re-audit's package report says of the round before it, read from that round's own frozen package report:
    its conclusion and its numbers, as it counted them."""
    counts = package_input["counts"]
    return {
        "task_number": package_input["task_number"],
        "round_number": package_input["round_number"],
        "conclusion": package_input["conclusion"],
        "fixes": counts["fixes"],
        "missing": counts["missing"],
        "checks": counts["checks"],
        "filename": package_input["filename"],
    }
