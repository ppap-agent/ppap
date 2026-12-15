"""Write common round findings back into the source Feishu doc. Not a second ledger."""

from __future__ import annotations

import json
import re
import time
import uuid
import zlib
from collections.abc import Callable
from datetime import datetime, timezone
from urllib.parse import quote

from audit.audits import ERR, EXEC_COMPLETED, FINDING_STATUSES, NA, NG, PASS, TARGET, UNABLE
from audit.models import public_locator
from documents.package_pdf import check_cells, conclusion_line, counts_line, file_cells, files_note, finding_cells, level_word, marks, missing_parts, previous_line, scope_line

from product.customers import customer_name
from product.feishu_drive import OPEN_API


class FeishuWritebackError(Exception):
    pass


def _report_error(response, stage: str) -> FeishuWritebackError:
    # Preserve only a public numeric code, never provider messages or credentials.
    status = int(getattr(response, "status_code", 0) or 0)
    code = _response_json(response).get("code")
    detail = str(code) if type(code) is int and code != 0 else "http_" + str(status)
    # Feishu can return missing app/user permission as HTTP 400, before creation.
    outcome = "rejected" if status in (401, 403, 422, 429) or code in (99991672, 99991679) else "unknown"
    return FeishuWritebackError(f"feishu_report_{stage}_{outcome}:{detail}")


def report_title(task: dict | None) -> str:
    """The document's name as people know the task: its number and the part named by its first selected file, as the task
    list names it. Never an internal identifier."""
    parts = ["PPAP 审核报告"]
    if task:
        if task.get("number"):
            parts.append(str(task["number"]))
        named = (((row.get("match") or {}).get("metadata") or {}).get("part") for row in task.get("files") or [] if row.get("selection") == "selected")
        part = next((str(value).strip() for value in named if isinstance(value, str) and value.strip()), "")
        if part:
            parts.append(part)
    return " · ".join(parts)


def create_report_document(http, access_token: str, title: str) -> str:
    """One external attempt. Caller must persist its claim before this call."""
    try:
        response = http.post(
            OPEN_API + "/docx/v1/documents",
            headers={"Authorization": "Bearer " + access_token},
            json={"title": title[:200]},
            timeout=20,
        )
    except Exception as exc:
        raise FeishuWritebackError("feishu_report_create_unknown") from exc
    payload = _response_json(response)
    if not _ok(response) or payload.get("code") != 0:
        raise _report_error(response, "create")
    data = payload.get("data")
    document = data.get("document") if isinstance(data, dict) else None
    document_id = document.get("document_id") if isinstance(document, dict) else None
    if not isinstance(document_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", document_id):
        raise FeishuWritebackError("feishu_report_create_unknown")
    return document_id


_BATCH = 50


def _report_runs(block: dict) -> list[tuple[str, str]]:
    """Compare the visible text and link targets. Feishu supplies additional layout defaults."""
    key = {2: "text", 4: "heading2", 5: "heading3", 12: "bullet"}.get(block["block_type"])
    if not key or block.get("children"):
        raise FeishuWritebackError("feishu_report_body_conflict")
    runs: list[tuple[str, str]] = []
    for element in block[key]["elements"]:
        text = element["text_run"]
        content = text["content"]
        link = text.get("text_element_style", {}).get("link", {}).get("url", "")
        if not isinstance(content, str) or not isinstance(link, str):
            raise FeishuWritebackError("feishu_report_body_conflict")
        if runs and runs[-1][1] == link:
            content = runs.pop()[0] + content
        runs.append((content, link))
    return runs


def _report_prefix(http, token: str, doc: str, blocks: list[dict], confirmed: int) -> tuple[int, int]:
    """A lost response can account for at most one unacknowledged batch. Never repair a user's edits."""
    headers = {"Authorization": "Bearer " + token}

    def read(url: str, params: dict) -> dict:
        try:
            response = http.get(url, params=params, headers=headers, timeout=20)
        except Exception as exc:
            raise FeishuWritebackError("feishu_report_read_unknown") from exc
        payload = _response_json(response)
        if not _ok(response) or payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
            raise _report_error(response, "read")
        return payload["data"]

    try:
        document = read(OPEN_API + "/docx/v1/documents/" + doc, {})["document"]
        revision = document["revision_id"]
        if document["document_id"] != doc or type(revision) is not int or revision < 1:
            raise FeishuWritebackError("feishu_report_read_unknown")
        page = ""
        seen: set[str] = set()
        offset = 0
        while True:
            params = {"document_revision_id": revision, "page_size": 200, **({"page_token": page} if page else {})}
            data = read(docx_children_url(doc), params)
            if not isinstance(data["items"], list) or type(data["has_more"]) is not bool:
                raise FeishuWritebackError("feishu_report_read_unknown")
            for block in data["items"]:
                if offset >= len(blocks) or block["block_type"] != blocks[offset]["block_type"] or _report_runs(block) != _report_runs(blocks[offset]):
                    raise FeishuWritebackError("feishu_report_body_conflict")
                offset += 1
            if not data["has_more"]:
                break
            page = data["page_token"]
            if not data["items"] or not isinstance(page, str) or not page or page in seen:
                raise FeishuWritebackError("feishu_report_read_unknown")
            seen.add(page)
    except (AttributeError, KeyError, TypeError) as exc:
        raise FeishuWritebackError("feishu_report_read_unknown") from exc
    if offset not in (confirmed, min(confirmed + _BATCH, len(blocks))) or confirmed > len(blocks):
        raise FeishuWritebackError("feishu_report_body_conflict")
    return offset, revision


def append_report_blocks(
    http,
    access_token: str,
    document_id: str,
    blocks: list[dict],
    operation_id: str,
    *,
    checkpoint: Callable[[int], bool] | None = None,
    resume_from: int | None = None,
) -> None:
    """Append only beyond a verified prefix, under the original delivery and batch identities."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", document_id):
        raise FeishuWritebackError("invalid_file_token")
    start, revision = (0, None) if resume_from is None else _report_prefix(http, access_token, document_id, blocks, resume_from)
    if checkpoint and not checkpoint(start):
        raise FeishuWritebackError("feishu_report_lease_lost")
    for offset in range(start, len(blocks), _BATCH):
        client_token = str(uuid.uuid5(uuid.NAMESPACE_URL, operation_id + ":" + str(offset)))
        batch = blocks[offset : offset + _BATCH]
        try:
            response = http.post(
                docx_children_url(document_id),
                params={"client_token": client_token, **({"document_revision_id": revision} if revision is not None else {})},
                headers={"Authorization": "Bearer " + access_token},
                json={"index": -1, "children": batch},
                timeout=20,
            )
        except Exception as exc:
            raise FeishuWritebackError("feishu_report_write_unknown") from exc
        if not _ok(response) or _response_json(response).get("code") != 0:
            raise _report_error(response, "write")
        end = offset + len(batch)
        if checkpoint and not checkpoint(end):
            raise FeishuWritebackError("feishu_report_lease_lost")
        if revision is not None and end < len(blocks):
            data = _response_json(response).get("data")
            next_revision = data.get("document_revision_id") if isinstance(data, dict) else None
            if type(next_revision) is not int or next_revision <= revision:
                raise FeishuWritebackError("feishu_report_write_unknown")
            revision = next_revision


# Others in the enterprise read the document through its link; no one but its owner edits it; it is not shared outside
# (#359). "更新云文档权限设置" (PATCH drive/v2/permissions/:token/public?type=docx) changes only the fields sent.
READ_ONLY = {"external_access_entity": "closed", "link_share_entity": "tenant_readable"}
# Feishu takes one document's edits at most three times a second; attaching paces its edits below that.
EDIT_INTERVAL = 0.4
UPLOAD_LIMIT = 20 * 1024 * 1024


def _unknown(code: str) -> bool:
    return "_unknown" in code.split(":", 1)[0]


def _permission_url(document_id: str) -> str:
    return OPEN_API + "/drive/v2/permissions/" + document_id + "/public"


def make_read_only(http, access_token: str, document_id: str, *, reconcile: bool = False) -> tuple[str, str | None]:
    """Set the report document read-only for others (#359): ("set", None), ("failed", code) or ("unknown", code).
    Setting it again is harmless, so an unknown outcome is read back at once instead of being left unknown."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", document_id):
        return "failed", "invalid_file_token"
    headers = {"Authorization": "Bearer " + access_token}

    def read(code: str) -> tuple[str, str | None]:
        try:
            response = http.get(_permission_url(document_id), params={"type": "docx"}, headers=headers, timeout=20)
        except Exception:
            return "unknown", code
        payload = _response_json(response)
        data = payload.get("data")
        public = data.get("permission_public") if isinstance(data, dict) else None
        if not _ok(response) or payload.get("code") != 0 or not isinstance(public, dict) or not READ_ONLY.keys() <= public.keys():
            return "unknown", code
        return ("set", None) if all(public.get(key) == value for key, value in READ_ONLY.items()) else ("failed", code)

    if reconcile:
        current = read("feishu_report_permission_unknown")
        if current[0] != "failed":
            return current
    try:
        response = http.patch(_permission_url(document_id), params={"type": "docx"}, headers=headers, json=READ_ONLY, timeout=20)
    except Exception:
        code = "feishu_report_permission_unknown"
    else:
        if _ok(response) and _response_json(response).get("code") == 0:
            return "set", None
        code = str(_report_error(response, "permission"))
        if not _unknown(code):
            return "failed", code
    return read(code)


def _file_block_id(payload: dict) -> str | None:
    """The file block a creation made: Feishu answers with the view block (33) that holds it."""
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("children"), list):
        return None
    for child in data["children"]:
        if not isinstance(child, dict):
            continue
        if child.get("block_type") == 23 and isinstance(child.get("block_id"), str):
            return child["block_id"]
        inner = child.get("children") or []
        if child.get("block_type") == 33 and isinstance(inner, list) and len(inner) == 1 and isinstance(inner[0], str):
            return inner[0]
    return None


def create_file_block(http, access_token: str, document_id: str, report_id: str) -> str:
    """An empty file block at the end of the document. One external attempt: the caller persists the boundary first."""
    try:
        response = http.post(
            docx_children_url(document_id),
            params={"client_token": str(uuid.uuid5(uuid.NAMESPACE_URL, document_id + ":pdf:" + report_id))},
            headers={"Authorization": "Bearer " + access_token},
            json={"index": -1, "children": [{"block_type": 23, "file": {"token": ""}}]},
            timeout=20,
        )
    except Exception as exc:
        raise FeishuWritebackError("feishu_report_attach_unknown") from exc
    payload = _response_json(response)
    if not _ok(response) or payload.get("code") != 0:
        raise _report_error(response, "attach")
    block_id = _file_block_id(payload)
    if not block_id or not re.fullmatch(r"[A-Za-z0-9_-]+", block_id):
        raise FeishuWritebackError("feishu_report_attach_unknown")
    return block_id


def upload_report_pdf(http, access_token: str, document_id: str, block_id: str, filename: str, body: bytes) -> str:
    """The PDF is hidden until bound. Preserve the upload receipt separately from the block binding."""
    if len(body) > UPLOAD_LIMIT:
        raise FeishuWritebackError("feishu_report_attach_rejected:too_large")
    name = filename if len(filename) <= 250 else filename[:246] + ".pdf"
    form = {
        "file_name": name,
        "parent_type": "docx_file",
        "parent_node": block_id,
        "size": str(len(body)),
        "checksum": str(zlib.adler32(body)),
        "extra": json.dumps({"drive_route_token": document_id}),
    }
    try:
        response = http.post(
            OPEN_API + "/drive/v1/medias/upload_all",
            headers={"Authorization": "Bearer " + access_token},
            data=form,
            files={"file": (name, body, "application/pdf")},
            timeout=60,
        )
    except Exception as exc:
        raise FeishuWritebackError("feishu_report_attach_unknown") from exc
    payload = _response_json(response)
    data = payload.get("data")
    token = data.get("file_token") if isinstance(data, dict) else None
    if not _ok(response) or payload.get("code") != 0:
        raise _report_error(response, "attach")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        raise FeishuWritebackError("feishu_report_attach_unknown")
    return token


def bind_file_block(http, access_token: str, document_id: str, block_id: str, file_token: str) -> None:
    """Show the uploaded PDF in its file block ("更新块" replace_file); binding the same file again changes nothing."""
    try:
        response = http.patch(
            OPEN_API + "/docx/v1/documents/" + document_id + "/blocks/" + block_id,
            headers={"Authorization": "Bearer " + access_token},
            json={"replace_file": {"token": file_token}},
            timeout=20,
        )
    except Exception as exc:
        raise FeishuWritebackError("feishu_report_attach_unknown") from exc
    if not _ok(response) or _response_json(response).get("code") != 0:
        raise _report_error(response, "attach")


def _file_blocks(http, access_token: str, document_id: str) -> list[dict]:
    """Every file block in the document as it reads now: its id and the file shown in it ("" when empty)."""
    found: list[dict] = []
    page = ""
    seen: set[str] = set()
    while True:
        params = {"page_size": 500, **({"page_token": page} if page else {})}
        try:
            response = http.get(OPEN_API + "/docx/v1/documents/" + document_id + "/blocks", params=params, headers={"Authorization": "Bearer " + access_token}, timeout=20)
        except Exception as exc:
            raise FeishuWritebackError("feishu_report_attach_unknown") from exc
        payload = _response_json(response)
        if not _ok(response) or payload.get("code") != 0:
            # Not knowing what is there is not knowing whether a block was made.
            raise FeishuWritebackError("feishu_report_attach_unknown:" + str(_report_error(response, "attach")).rsplit(":", 1)[-1])
        data = payload.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("items"), list) or type(data.get("has_more")) is not bool:
            raise FeishuWritebackError("feishu_report_attach_unknown")
        for item in data["items"]:
            if not isinstance(item, dict) or type(item.get("block_type")) is not int:
                raise FeishuWritebackError("feishu_report_attach_unknown")
            if item["block_type"] == 23:
                file = item.get("file")
                if not isinstance(file, dict) or not isinstance(file.get("token"), str) or not isinstance(item.get("block_id"), str) or not item["block_id"]:
                    raise FeishuWritebackError("feishu_report_attach_unknown")
                found.append({"block_id": item["block_id"], "token": file["token"]})
        if not data["has_more"]:
            return found
        next_page = data.get("page_token")
        if not data["items"] or not isinstance(next_page, str) or not next_page or next_page in seen or len(seen) >= 99:
            raise FeishuWritebackError("feishu_report_attach_unknown")
        page = next_page
        seen.add(page)


def _made_block(http, access_token: str, document_id: str, recorded: set[str]) -> str | None:
    """A creation whose outcome is unknown, read back: the one empty file block PPAP has no record of, or None when
    there is none (it was not made). More than one cannot be told apart, so nothing is created again."""
    empty = [block["block_id"] for block in _file_blocks(http, access_token, document_id) if block["block_id"] not in recorded and not block["token"]]
    if len(empty) > 1:
        raise FeishuWritebackError("feishu_report_attach_unknown:ambiguous")
    return empty[0] if empty else None


def pending_attachments(originals: list[dict]) -> list[dict]:
    """What a delivery records for each report PDF it attaches, before anything is attached."""
    return [
        {"report_id": item["report_id"], "filename": item["filename"], "fingerprint": item["fingerprint"], "state": "pending", "block_id": None, "file_token": None, "error_code": None}
        for item in originals
    ]


def attach_report_pdfs(http, access_token: str, document_id: str, items: list[dict], read_pdf, persist, pause=time.sleep) -> list[dict]:
    """Each frozen report PDF as a file attachment at the end of the document (#359): an empty file block, the PDF
    uploaded into it, then bound to it. Only creating a block can duplicate an attachment, so that boundary is persisted
    before it is crossed, and a creation whose outcome is unknown is read back before another is made. Stops at the
    first PDF not attached; `persist(items)` False means another request holds
    the delivery now, so this one stops."""
    items = [dict(item) for item in items]
    for item in items:
        if item["state"] == "attached":
            continue
        try:
            if item.get("upload_pending"):
                # The upload API has no lookup by local request. An empty block cannot prove that no upload landed.
                raise FeishuWritebackError("feishu_report_upload_unknown")
            try:
                body = read_pdf(item["report_id"])
            except Exception as exc:
                # Only the very PDF the document names is attached; one that cannot be read is said so.
                raise FeishuWritebackError("report_pdf_unavailable") from exc
            if not item.get("block_id"):
                if item["state"] in ("writing", "unknown"):
                    item["block_id"] = _made_block(http, access_token, document_id, {str(other["block_id"]) for other in items if other.get("block_id")})
                if not item.get("block_id"):
                    item.update(state="writing", error_code=None)
                    if not persist(items):
                        return items
                    pause(EDIT_INTERVAL)
                    item["block_id"] = create_file_block(http, access_token, document_id, item["report_id"])
                if not persist(items):
                    return items
            if not item.get("file_token"):
                item.update(state="writing", upload_pending=True)
                if not persist(items):
                    return items
                item["file_token"] = upload_report_pdf(http, access_token, document_id, item["block_id"], item["filename"], body)
                item.pop("upload_pending")
            else:
                matches = [b["token"] for b in _file_blocks(http, access_token, document_id) if b["block_id"] == item["block_id"]]
                if matches == [item["file_token"]]:
                    item.update(state="attached", error_code=None)
                    if not persist(items):
                        return items
                    continue
                if matches != [""]:
                    raise FeishuWritebackError("feishu_report_attach_unknown:ambiguous")
            if not persist(items):
                return items
            pause(EDIT_INTERVAL)
            bind_file_block(http, access_token, document_id, item["block_id"], item["file_token"])
            item.update(state="attached", error_code=None)
            if not persist(items):
                return items
        except FeishuWritebackError as exc:
            code = str(exc)
            if not _unknown(code):
                item.pop("upload_pending", None)
            item.update(state="unknown" if _unknown(code) else "failed", error_code=code)
            persist(items)
            break
    return items


def docx_children_url(document_id: str) -> str:
    return OPEN_API + "/docx/v1/documents/" + document_id + "/blocks/" + document_id + "/children"


def drive_comments_url(file_token: str) -> str:
    return OPEN_API + "/drive/v1/files/" + file_token + "/comments?file_type=docx"


def round_return_url(web_url: str, round_body: dict) -> str:
    """The Round's own task page; a Round without a task opens through its Round link."""
    base = (web_url or "").rstrip("/")
    task_id = str(round_body.get("source_draft_id") or "")
    return base + ("/tasks/" + quote(task_id, safe="") if task_id else "/?round=" + quote(str(round_body["id"]), safe=""))


def report_page_url(web_url: str, round_body: dict, file_version_id: str) -> str:
    """The PPAP report page of one audited file, where its report PDF and fingerprint are shown (#359)."""
    task_id = str(round_body.get("source_draft_id") or "")
    if not task_id:
        return round_return_url(web_url, round_body)
    return round_return_url(web_url, round_body) + "?report=" + quote(file_version_id, safe="")


def _finding_version(finding: dict) -> str:
    locator_value = finding.get("locator")
    locator = locator_value if isinstance(locator_value, dict) else {}
    return str(locator.get("file_version_id") or "")


def _group_findings(round_body: dict) -> list[tuple[str, list[dict]]]:
    findings = [row for row in (round_body.get("findings") or []) if isinstance(row, dict)]
    groups: list[tuple[str, list[dict]]] = []
    for item in round_body.get("inputs") or []:
        if not isinstance(item, dict) or item.get("role") != TARGET:
            continue
        version = str(item.get("file_version_id") or "")
        rows = [row for row in findings if _finding_version(row) == version]
        groups.append((str(item.get("original_filename") or "未命名资料"), rows))
    return groups


def _semantic(finding: dict) -> dict:
    locator = finding.get("locator")
    semantic = locator.get("semantic") if isinstance(locator, dict) else None
    return semantic if isinstance(semantic, dict) else {}


def _scope(finding: dict) -> tuple[int, int, int] | None:
    semantic = _semantic(finding)
    scope = semantic.get("scope")
    if not isinstance(scope, dict):
        return None
    total = scope.get("total")
    checked = scope.get("checked")
    unknown = scope.get("unknown")
    if type(total) is int and total >= 0 and type(checked) is int and checked >= 0 and type(unknown) is int and unknown >= 0 and checked <= total:
        return total, checked, unknown
    return None


def _scope_text(rows: list[dict]) -> str:
    scopes = [scope for row in rows if (scope := _scope(row)) is not None]
    if not scopes:
        return ""
    total, checked, unknown = (sum(scope[index] for scope in scopes) for index in range(3))
    qualification = "" if len(scopes) == len(rows) else f"（仅 {len(scopes)}/{len(rows)} 项有结构化范围）"
    return f"条款核验记录{qualification}（按条款累计）：共 {total} 条，已判断 {checked} 条，无法判断 {unknown} 条"


def _status_text(rows: list[dict]) -> str:
    statuses = {row.get("status") for row in rows}
    return "、".join(status for status in (NG, UNABLE, NA, PASS) if status in statuses)


def _semantic_source_valid(source: dict, inputs: dict[str, dict]) -> bool:
    version = source.get("file_version_id")
    if not isinstance(version, str):
        return False
    item = inputs.get(version)
    if item is None or source.get("filename") != item.get("original_filename") or source.get("role") != item.get("role"):
        return False
    if public_locator(source.get("locator")) is None or not isinstance(source.get("excerpt"), str):
        return False
    return True


def writeback_state(round_body: dict) -> str:
    if not isinstance(round_body, dict) or round_body.get("execution") != EXEC_COMPLETED:
        return "round_incomplete"
    if round_body.get("failure") is not None:
        return "round_has_errors"
    findings = round_body.get("findings") or []
    if not findings or any(not isinstance(row, dict) for row in findings):
        return "round_incomplete"
    statuses = {str(row.get("status") or "") for row in findings}
    if not statuses.issubset(FINDING_STATUSES):
        return "round_incomplete"
    if ERR in statuses:
        return "round_has_errors"
    inputs = round_body.get("inputs") or []
    if not inputs or any(not isinstance(item, dict) for item in inputs):
        return "round_incomplete"
    input_versions = {str(item.get("file_version_id") or "") for item in inputs}
    if "" in input_versions or any(_finding_version(row) not in input_versions for row in findings):
        return "round_incomplete"
    by_version = {str(item["file_version_id"]): item for item in inputs}
    core_round = round_body.get("executor") == "ppap-checker-core"
    for row in findings:
        semantic = _semantic(row)
        if not semantic:
            if core_round:
                return "round_incomplete"
            continue
        checker_execution = semantic.get("verification_scope") == "checker_execution"
        if core_round and not checker_execution:
            return "round_incomplete"
        # Checker assertion counts are not scanned-row coverage. Keep historical
        # semantic scope validation, without fabricating a scope for Core output.
        if not checker_execution or "scope" in semantic:
            if _scope(row) is None:
                return "round_incomplete"
        if checker_execution:
            performed = semantic.get("checks_performed")
            basis = semantic.get("empty_scope_basis", "")
            if (performed is not None and (type(performed) is not int or performed < 0)) or not isinstance(basis, str):
                return "round_incomplete"
            if row["status"] == PASS and not basis.strip() and (performed is None or performed == 0):
                return "round_incomplete"
        target_input = by_version[_finding_version(row)]
        rule = target_input.get("rule") or {}
        if semantic.get("rule_version_id") != target_input.get("rule_version_id"):
            return "round_incomplete"
        body = rule.get("body") if isinstance(rule, dict) else None
        clauses = body.get("rules") if isinstance(body, dict) else None
        if checker_execution and not isinstance(clauses, list):
            return "round_incomplete"
        if isinstance(clauses, list):
            matches = [item for item in clauses if isinstance(item, dict) and item.get("id") == semantic.get("clause_id")]
            if len(matches) != 1 or matches[0].get("rule_to_check") != semantic.get("rule_text"):
                return "round_incomplete"
        sources = semantic.get("sources")
        if not isinstance(sources, list) or any(not isinstance(source, dict) or not _semantic_source_valid(source, by_version) for source in sources):
            return "round_incomplete"
        # A PASS whose checks ran but that names no place in the original is still delivered: the document says so and
        # asks for the original to be checked, as the PDF report does. Only a PASS nothing was checked for stays out (above).
    groups = _group_findings(round_body)
    if not groups or any(not rows for _, rows in groups):
        return "round_incomplete"
    return "ready"


def _audit_clock(round_body: dict, now: datetime | None = None) -> str:
    stamp = now or datetime.now(timezone.utc)
    raw = round_body.get("created_at")
    if isinstance(raw, datetime):
        stamp = raw
    elif isinstance(raw, str) and raw:
        try:
            stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            pass
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(timezone.utc)
    return stamp.strftime("%Y 年 %m 月 %d 日 %H:%M")


def history_text(round_body: dict, return_url: str = "", *, now: datetime | None = None) -> str:
    state = writeback_state(round_body)
    if state != "ready":
        raise FeishuWritebackError(state)
    lines = ["审核时间：" + _audit_clock(round_body, now), ""]
    index = 1
    for name, rows in _group_findings(round_body):
        lines.append("**审核内容" + str(index) + "：" + name + "**")
        lines.append("")
        lines.append("审核结果：" + _status_text(rows))
        scope = _scope_text(rows)
        if scope:
            lines.append(scope)
        unresolved = [row for row in rows if row.get("status") in {NG, UNABLE, NA}]
        if unresolved:
            lines.append("总结：")
            for row in unresolved:
                item = str(row.get("item") or "").strip()
                suggestions = str(row.get("suggestions") or "").strip()
                if row.get("status") == NG and suggestions:
                    lines.append((item or name) + " : " + suggestions)
                elif row.get("status") in {UNABLE, NA}:
                    explanation = suggestions or ("缺少足够依据" if row.get("status") == UNABLE else "本条款不适用")
                    lines.append((item or name) + "（" + str(row["status"]) + "）：" + explanation)
        lines.append("")
        index += 1
    url = (return_url or "").strip()
    if url:
        lines.append("回访：" + url)
        lines.append("")
    return "\n".join(lines)


def comment_text(round_body: dict) -> str:
    lines: list[str] = []
    for name, rows in _group_findings(round_body):
        for row in rows:
            if row.get("status") not in {NG, UNABLE, NA}:
                continue
            suggestions = str(row.get("suggestions") or "").strip()
            item = str(row.get("item") or "").strip()
            if row.get("status") == NG and not suggestions:
                continue
            if not lines:
                lines.append("总结：")
            if row.get("status") == NG:
                lines.append((item or name) + "：" + suggestions)
            else:
                explanation = suggestions or ("缺少足够依据" if row.get("status") == UNABLE else "本条款不适用")
                lines.append((item or name) + "（" + str(row["status"]) + "）：" + explanation)
    return "\n".join(lines) if lines else ""


def _text_run(content: str, **style: object) -> dict:
    run: dict[str, object] = {"content": content}
    if style:
        run["text_element_style"] = style
    return {"text_run": run}


def _link_run(label: str, url: str) -> dict:
    return _text_run(label, link={"url": quote(url, safe="")})


def _heading2(content: str) -> dict:
    return {"block_type": 4, "heading2": {"elements": [_text_run(content)]}}


def _heading3(content: str) -> dict:
    return {"block_type": 5, "heading3": {"elements": [_text_run(content)]}}


def _text(content: str, *, background: bool = False) -> dict:
    style = {"background_color": 3} if background else {}
    block = {"block_type": 2, "text": {"elements": [_text_run(content, **style)]}}
    return block


def _bullet(content: str) -> dict:
    return {"block_type": 12, "bullet": {"elements": [_text_run(content)]}}


def _finding_title(row: dict, number: int) -> str:
    locator_value = row.get("locator")
    locator = locator_value if isinstance(locator_value, dict) else {}
    clause = _semantic(row).get("clause_id") or locator.get("rule_item_id") or number
    return str(clause) + " · " + str(row.get("classification") or "条款")


MACHINE_FIRST = "机器初审结果，以人工确认和签发为准。"


def signoff_text(round_body: dict) -> str:
    """The round's signoff as it stands when the document is delivered (#357). A delivered document is never changed
    afterwards; its link leads to where the round stands now."""
    signoff = round_body.get("signoff") or {}
    if signoff.get("state") != "signed" or not signoff.get("signed_at"):
        return "交付时未签发。"
    return f"交付时已签发 · {signoff.get('signer') or '签发人'} · {_audit_clock({'created_at': signoff['signed_at']})}（UTC）"


def basis_text(round_body: dict, customer: str = "") -> str:
    """What the round stands on, as the result page says it (#361): the customer's rules, standard or deep, frozen rules."""
    mode = "深度模式" if round_body.get("deep_mode") else "标准模式"
    return " · ".join(part for part in (f"客户：{customer_name(customer)}" if customer else "", mode, "规则：受理时冻结的版本，每份文件的规则见下文") if part)


ORIGINALS_HEADING = "报告原件（PDF）"


def original_line(original: dict, *, named: bool) -> dict:
    """「以 PPAP 原件为准 · 查看原件 · 指纹 …」(#359): the link opens the file's PPAP report page, which shows the same
    fingerprint. `named` puts the report's name in when a round has more than one."""
    lead = "以 PPAP 原件为准 · " + (str(original["filename"]) + " · " if named else "")
    link = _link_run("查看原件", str(original["url"]))
    return {"block_type": 2, "text": {"elements": [_text_run(lead), link, _text_run(" · 指纹 " + str(original["fingerprint"]))]}}


def report_blocks(round_body: dict, return_url: str = "", customer: str = "", originals: list[dict] | None = None, *, package: dict) -> list[dict]:
    """Complete report, unlike the brief summary written into a source document. `customer`: the rules the task chose.
    `originals`: the frozen report PDFs (filename, fingerprint, url), in the round's order; the document names them at
    the top and attaches them at the end (#359). `package`: the round's frozen package report content: the body is its
    four chapters and the people's review records, in the words of its PDF."""
    state = writeback_state(round_body)
    if state != "ready":
        raise FeishuWritebackError(state)
    originals = originals or []
    blocks = [
        _heading2("PPAP 审核报告"),
        *(original_line(original, named=len(originals) > 1) for original in originals),
        _text(MACHINE_FIRST),
        _text(signoff_text(round_body)),
        _text(basis_text(round_body, customer)),
        _text("审核时间（UTC）：" + _audit_clock(round_body)),
        _text("机器结论与人工复核分别记录，人工判断不覆盖原始检查结果。"),
    ]
    blocks.extend(_package_blocks(round_body, package))
    if return_url:
        blocks.append({"block_type": 2, "text": {"elements": [_link_run("查看审核与原件", return_url)]}})
    if originals:
        # The PDFs themselves are attached under this heading once the document is written.
        blocks.append(_heading2(ORIGINALS_HEADING))
        blocks.append(_text("以下附件是 PPAP 中冻结的报告 PDF；指纹是 PDF 的 SHA-256 前 12 位，与文首和 PPAP 报告页一致。"))
    return blocks


def _package_blocks(round_body: dict, package: dict) -> list[dict]:
    """The package report's conclusion and what is missing, each file, the problem table and the checks, then every
    review a person recorded on the round. Only a round that ran to its end is delivered (``writeback_state``)."""
    blocks = [_heading2("整包结论与缺失"), _text(conclusion_line(package)), _text(scope_line(package) + "本报告不代表客户批准。")]
    if line := previous_line(package):
        blocks.append(_text(line))
    for title, lines, empty, note in missing_parts(package):
        blocks.append(_heading3(title))
        blocks.extend([_bullet(line) for line in lines] or [_text(empty)])
        if note:
            blocks.append(_text(note))
    rules = {item["file_version_id"]: (item.get("rule") or {}).get("title") for item in round_body["inputs"] if item.get("role") == TARGET}
    blocks.append(_heading2("逐文件结果"))
    for entry in package["files"]:
        name, _type, conclusion, rating, ng, pending, report = file_cells(entry)
        named = name + (f"（{entry['type']}）" if entry["type"] else "")
        if entry["role"] != TARGET:
            blocks.append(_bullet(f"{named}：{report}"))
            continue
        rule = rules.get(entry["file_version_id"])
        figures = f"结论 {conclusion}，总评 {rating}；不符合 {ng} 条，待审核 {pending} 项" + "".join(f"（{mark}）" for mark in marks(entry))
        blocks.append(_bullet(f"{named}：{figures}；单份报告 {report}" + (f"；规则：{rule}" if rule else "")))
    blocks.append(_text(files_note(package)))
    blocks.extend([_heading2("问题简表"), _text(counts_line(package))])
    for level, name, clause, problem, fixes, checks, who in finding_cells(package):
        # The supplier's items and the reviewer's checks are named apart, as the PDF's columns are.
        numbers = [f"{label} {value}" for label, value in (("整改项", fixes), ("待核对", checks)) if value != "—"]
        blocks.append(_bullet(f"{level} · {name} · {clause}：{problem}（{'，'.join([*numbers, f'谁处理：{who}'])}）"))
    blocks.append(_heading3(f"待核对项 · {len(package['checks'])} 项"))
    blocks.extend(_bullet(f"{number} · {name} · {place}：{check}") for number, name, place, check in check_cells(package))
    details = package.get("details") or ()
    blocks.append(_heading2("问题明细"))
    for table in package.get("comparisons", ()):
        blocks.append(_heading3(table["title"]))
        blocks.extend(_bullet(" · ".join(row)) for row in table["rows"])
        blocks.append(_text(table["note"]))
    if not details:
        blocks.append(_text("本轮没有需要整改的条款。"))
    for detail in details:
        blocks.append(_heading3(detail["file"] + (f"（{detail['type']}）" if detail.get("type") else "")))
        for clause in detail["clauses"]:
            heading = f"{clause['clause']} · {clause['title']}" if clause["clause"] else clause["title"]
            blocks.append(_text(f"{heading}（{level_word(clause['level'])}）"))
            if clause["fix"]:
                blocks.append(_text(f"怎么改：{clause['fix']}"))
            for row in clause["rows"]:
                place = f" · {row['location']}" if row["location"] else ""
                fix = "" if clause["fix"] else f" → {row['fix']}"
                blocks.append(_bullet(f"{row['number']}{place}：{row['problem']}{fix}"))
            if not clause["rows"]:
                blocks.append(_text("本条没有供应商整改项。"))
            if clause["checks"]:
                blocks.append(_text(f"另需审核员核对：{'、'.join(clause['checks'])}（见待核对项）。"))
            blocks.append(_text(f"复验依据：{clause['recheck']}。"))
    reviewed = [(name, number, row) for name, rows in _group_findings(round_body) for number, row in enumerate(rows, 1) if (row.get("review") or {}).get("judgment")]
    if reviewed:
        blocks.append(_heading2("人工复核记录"))
        for name, number, row in reviewed:
            review = row["review"]
            blocks.append(_bullet(f"{name} · {_finding_title(row, number)}：人工复核 {review['judgment']}"))
            blocks.extend(_text(label + "：" + str(review[field])) for field, label in (("rationale", "理由"), ("next_step", "下一步")) if review.get(field))
    return blocks


def structured_blocks(content: str) -> list[dict]:
    children: list[dict] = []
    lines = (content or "").split("\n")
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        if not line:
            index += 1
            continue
        if line.startswith("审核时间："):
            children.append(_heading2(line))
            index += 1
            continue
        if line.startswith("**审核内容") and line.endswith("**"):
            children.append(_heading3(line[2:-2]))
            index += 1
            continue
        if line == "总结：":
            children.append(_text(line, background=True))
            index += 1
            while index < len(lines):
                item = lines[index].strip()
                if not item:
                    index += 1
                    break
                children.append(_bullet(item))
                index += 1
            continue
        children.append(_text(line))
        index += 1
    return children


def _response_json(response) -> dict:
    parser = getattr(response, "json", None)
    if callable(parser):
        try:
            payload = parser()
        except Exception:
            payload = None
        if isinstance(payload, dict):
            return payload
    text = getattr(response, "text", None)
    if isinstance(text, str) and text.strip():
        try:
            payload = json.loads(text)
        except ValueError:
            return {}
        return payload if isinstance(payload, dict) else {}
    return {}


def _ok(response) -> bool:
    status = int(getattr(response, "status_code", 0) or 0)
    if status < 200 or status >= 300:
        return False
    body = _response_json(response)
    return body.get("code") in (0, None)


def insert_history(http, access_token: str, document_id: str, content: str) -> None:
    children = structured_blocks(content)
    if not children:
        raise FeishuWritebackError("feishu_writeback_failed")
    # Feishu accepts at most 50 children. Advance the insertion index so later
    # batches follow the earlier ones while the whole history precedes old text.
    # Any ambiguous batch stops the write; never replay an earlier batch.
    for offset in range(0, len(children), 50):
        try:
            response = http.post(
                docx_children_url(document_id),
                headers={
                    "Authorization": "Bearer " + access_token,
                    "Content-Type": "application/json; charset=utf-8",
                },
                json={"index": offset, "children": children[offset : offset + 50]},
                timeout=20,
            )
        except Exception as exc:
            raise FeishuWritebackError("feishu_writeback_failed") from exc
        if not _ok(response):
            raise FeishuWritebackError("feishu_writeback_failed")


def add_file_comment(http, access_token: str, file_token: str, content: str) -> bool:
    body = {
        "reply_list": {
            "replies": [
                {
                    "content": {
                        "elements": [{"type": "text_run", "text_run": {"text": content}}],
                    }
                }
            ]
        }
    }
    try:
        response = http.post(
            drive_comments_url(file_token),
            headers={
                "Authorization": "Bearer " + access_token,
                "Content-Type": "application/json; charset=utf-8",
            },
            json=body,
            timeout=20,
        )
    except Exception:
        return False
    return _ok(response)


def write_round_history(
    http,
    access_token: str,
    file_token: str,
    round_body: dict,
    return_url: str,
) -> dict[str, object]:
    token = (file_token or "").strip()
    if not token or "/" in token or ".." in token:
        raise FeishuWritebackError("invalid_file_token")
    state = writeback_state(round_body)
    if state != "ready":
        raise FeishuWritebackError(state)
    text = history_text(round_body, return_url)
    insert_history(http, access_token, token, text)
    comment = comment_text(round_body)
    commented = bool(comment) and add_file_comment(http, access_token, token, comment)
    return {"inserted": True, "commented": commented, "file_token": token}
