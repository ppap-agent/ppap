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

from documents.audit_pdf import file_summary

from product.customers import RegisteredCustomer, by_key, customer_name, input_type, type_names
from product.files import original_filename
from product.opinion_sheet import Check, Row, project_round
from product.precheck_snapshot import file_warnings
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
FIGURES = ("conclusion", "rating", "ng", "pending", "warnings")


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
    precheck: dict | None,
    type_codes: dict[str, str | None],
    previous: dict | None,
    file_reports: dict[str, dict],
    meego: bool,
    backfilled: bool,
) -> dict:
    """The frozen content of a round's package report.

    ``round`` is the finished round as its file reports read it (``inputs``, ``findings``, ``coverage``, ``execution``,
    ``failure``…), with ``fact_results``: the confirmed original facts its frozen Feishu Project opinion counted, none
    otherwise (as its file reports); ``files`` the task's file rows in draft
    order, reference files included, as the round's opinion reads them (``file``, ``match`` and, for a Feishu Project
    round, the attachment's ``display_name``); ``customer`` the chosen rule set's key; ``round_number`` the number its
    items carry; ``recognition`` each file's frozen recognition; ``precheck`` the round's frozen precheck snapshot;
    ``type_codes`` each input's type code; ``previous`` the ``package_summary`` of the round it re-audits;
    ``file_reports`` each audited file the round's result attempt has a report job for, by file version, with the
    figures that job's frozen content gives (``file_summary`` of its ``report_input``); ``meego`` whether the round
    goes back to a Feishu Project work item, whose opinion numbers its items; ``backfilled`` whether it is built after the
    round's completion (backfill or regeneration), when its file reports may have been written under earlier rules."""
    inputs = round["inputs"]
    registered = by_key(customer)
    audits = round_file_audits(round, {item["file_version_id"] for item in inputs}, for_report=True)
    projection = project_round(number=round_number, audits=audits, files=files, round_inputs=inputs, customer=customer, execution=round["execution"])
    incomplete = projection.conclusion == "INCOMPLETE"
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
    warnings: list[dict] = []
    for fid in targets:
        # A round that did not run to its end lists nothing to fix, as its opinion: not even the precheck's warnings.
        file_own = [] if incomplete else file_warnings(precheck, fid)
        for warning in file_own:
            warnings.append(
                {
                    "number": warning.get("number") or f"W-{len(warnings) + 1:02d}",
                    "file": names[fid],
                    "code": warning["code"],
                    "title": warning["title"],
                    "problem": warning["problem"],
                    "action": str(warning.get("action") or "").strip(),
                    "location": warning["location"],
                }
            )
        audit = audits.get(fid)
        facts = False
        if incomplete:
            figures: dict = {"conclusion": INCOMPLETE, "rating": None, "ng": None, "pending": None, "warnings": None}
        elif audit:
            figures = file_summary({"audit": audit, "precheck_warnings": file_own})
            facts = _settled_by_facts(audit)
            # As a round that did not run to its end: no 待审核 without the clauses it could not run (#385 content3-2).
            if audit["execution"] == "review_failed" and not figures["ng"]:
                figures.update(conclusion=FAILED, rating=FAILED, ng=None, pending=None)
        else:
            figures = {"conclusion": None, "rating": None, "ng": 0, "pending": 0, "warnings": len(file_own)}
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
        listed.append({"file_version_id": fid, "name": names[fid], "type": document, "role": "target", **figures, "facts": facts, "differs": differs, "report": report})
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
                "warnings": 0,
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
    for rank, fid in enumerate(targets):
        audit = audits.get(fid)
        if not audit or incomplete:
            continue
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
                problem = own[0].problem if len(own) == 1 else f"{title}：{len(own)} 处"
            elif asked:
                problem = asked[0].check if len(asked) == 1 else f"{title}：{len(asked)} 项待核对"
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
        "filename": f"{task_number}-整包审核报告.pdf",
        "task_number": task_number,
        "round_number": round_number,
        "execution": "failed" if round["execution"] == "failed" else "completed",
        "meego": meego,
        "backfilled": backfilled,
        "conclusion": projection.conclusion,
        "audited_at": audited_at,
        "rule_group": customer_name(customer),
        "recognition": _identity(recognition, targets),
        "scope": {"targets": len(targets), "references": len(references)},
        "counts": {"findings": len(findings), "fixes": fixes, "missing": len(missing_rows), "checks": len(sheet.checks), "warnings": len(warnings)},
        "missing": {
            "documents": [{"number": row.number, "problem": row.problem, "fix": row.fix} for row in missing_rows],
            "not_submitted": [{"name": str(item.get("name") or ""), "reason": str(item.get("reason") or "")} for item in excluded_files]
            + [{"name": names[fid], "reason": REFERENCE_REASON} for fid in references],
            "no_result": no_result,
            "absent_types": _absent_types(registered, type_codes),
            "pending": pending,
        },
        "previous": previous,
        "files": listed,
        "findings": findings,
        "warnings": warnings,
        "checks": [{"number": check.number, "file": check.file, "location": check.location, "check": check.check} for check in sheet.checks],
        "details": details,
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
