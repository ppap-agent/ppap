"""Task recall cards and one bounded Feishu send. No automatic send retry."""

from __future__ import annotations

import json
import uuid
from urllib.parse import quote, urlencode

from documents.audit_pdf import deep_review_notice
from documents.diagnostic_actions import unfinished_reviews

from product.customers import customer_name
from product.feishu_drive import OPEN_API
from product.workflow import PACKAGE_STATES

_MARKDOWN_ESCAPES = {ord(char): f"&#{ord(char)};" for char in "&<>*_~[]()\\#!`+-|{}:'\""}
_NOTICE_TEXT = {
    "metadata_part_list_unconfirmed": "部分零件号或名称未能确认，请对照原表核实。",
    "scan_title_unconfirmed": "扫描件标题证据不足或与类型冲突，请对照原件选择文件类型。",
    "scanned_document": "含扫描页，请确认文件类型。",
    "matching_document_type_required": "尚未确定文件类型，请核对后选择。",
    "document_classification_failed": "文件类型识别未完成，请重新识别。",
    "metadata_extraction_failed": "业务信息识别失败，请人工核对。",
}


def _markdown(text: str) -> str:
    return text.replace("\r", " ").replace("\n", " ").translate(_MARKDOWN_ESCAPES)


def _notice(gap: str, metadata: dict | None) -> str:
    if gap == "scanned_document" and metadata is not None:
        missing = [label for key, label in (("part_number", "零件号"), ("part", "零件名称")) if not metadata.get(key)]
        scope = "未识别出" + "、".join(missing) if missing else "识别的零件号和名称可能不全"
        return f"含扫描页，{scope}。请对照原件核实，再确认文件类型。"
    return _NOTICE_TEXT.get(gap, gap)


def _counts_text(counts: dict) -> str:
    labels = {"pass_count": "符合", "ng_count": "不符合", "unknown_count": "无法判断", "not_covered_count": "未覆盖", "error_count": "执行异常"}
    return " · ".join(f"{label} {counts[key]} 项" for key, label in labels.items() if key in counts and (key in {"pass_count", "ng_count"} or counts[key]))


def _package_text(package: dict | None) -> str:
    """The round's package report as the completion card says it: made, failed, or none."""
    return PACKAGE_STATES.get((package or {}).get("state") or "", "没有整包审核报告")


def start_call(task: dict) -> dict:
    """The Web's own start-audit call, for a card button (#355, CR-06): the revision and quote the card shows are its
    preconditions, and they name the request, so a second click is the same request."""
    request_id = str(uuid.uuid5(uuid.UUID(task["id"]), f"card-start:{task['input_revision']}:{task['confirmation_basis_digest']}"))
    body = {"request_id": request_id, "expected_revision": task["input_revision"], "expected_confirmation_basis_digest": task["confirmation_basis_digest"]}
    return {"method": "POST", "path": f"/audit-tasks/{task['id']}/confirm", "body": body}


def task_notification_card(task: dict, stage: str, web_url: str, report_package: dict | None = None, *, buttons: bool = False) -> dict:
    """`buttons`: card callbacks reach PPAP, so a card that lists everything may start the audit itself."""
    files = task["files"]
    references = [row for row in files if row["selection"] == "selected" and (row.get("match") or {}).get("state") == "reference"]
    targets = [row for row in files if row["selection"] == "selected" and (row.get("match") or {}).get("state") != "reference"]
    reports = [(row.get("audit") or {}).get("report", {}).get("state") for row in targets]
    package_ready = (task.get("package_report") or {}).get("state") == "ready"
    title = {"confirmation": "规则匹配结果待确认", "started": "审核已开始", "completed": "审核已结束", "zip_ready": "报告 ZIP 已就绪"}[stage]
    archive_package = bool(stage == "zip_ready" and report_package and any(reference.get("task_id", task["id"]) != task["id"] for reference in report_package["reports"]))
    blocks: list[str] = []
    review_notices: dict[str, str] = {}
    if stage == "confirmation":
        scope = task.get("confirmation_scope")
        excluded = {row["file_version_id"]: row["reason"] for row in scope["excluded_files"]} if scope else {}
        matched = len(scope["target_file_version_ids"]) if scope else sum((row.get("match") or {}).get("state") == "matched" for row in targets)
        blocks.append(f"已匹配 **{matched} 份**，共 {len(targets)} 份。<br>请核对匹配结果，再决定是否开始审核。")
        for row in files:
            match = row.get("match") or {}
            if row["selection"] == "selected" and match.get("state") == "reference":
                continue
            rule = match.get("rule") or {}
            included = row["selection"] == "selected" and match.get("state") == "matched" and rule and row["file"]["id"] not in excluded
            excluded_reason = excluded.get(row["file"]["id"]) or row.get("removal_reason") or ("未选择此文件" if row["selection"] == "unselected" else "未匹配到生效规则")
            detail = "规则：" + rule["title"] if included else "不纳入审核；" + excluded_reason
            if row["selection"] == "selected" and not included and match.get("state") != "unmatched" and row["file"]["id"] not in excluded:
                detail = "匹配尚未确认，请打开页面核对"
            notices = [_notice(gap, match.get("metadata")) for gap in match.get("gaps") or [] if gap != "metadata_uses_excerpt" and not gap.startswith("metadata_blank_")]
            blocks.append("**" + _markdown(row["file"]["original_filename"]) + "**<br>" + "<br>".join(_markdown(value) for value in [detail, *notices]))
        blocks.append(f"**预计点数：{task.get('estimated_points') if task.get('estimated_points') is not None else '待核对'}**")
    elif stage == "started":
        blocks.append(f"本次审核 **{len(targets)} 份文件**。<br>可离开页面，稍后打开审核查看进度。")
        for row in targets:
            blocks.append("**" + _markdown(row["file"]["original_filename"]) + "**")
        for row in files:
            if row["selection"] == "removed":
                blocks.append("**已移除** · " + _markdown(row["file"]["original_filename"]) + "<br>" + _markdown(row["removal_reason"] or "未纳入审核"))
    elif stage == "zip_ready":
        if not report_package or report_package["state"] != "ready":
            raise ValueError("notification_zip_not_ready")
        blocks.append(f"已打包 **{len(report_package['reports'])} 份报告**。<br>请打开本次 ZIP 核对并下载。")
        names = {row["file"]["id"]: row["file"]["original_filename"] for row in files}
        for reference in report_package["reports"]:
            outcome: dict = next((item for item in report_package.get("outcomes", []) if item["reference"] == reference), {})
            # A package report (#385) names no file; its prepared outcome names its PDF.
            blocks.append("**" + _markdown(outcome.get("filename") or names.get(reference.get("file_version_id", ""), "整包审核报告")) + "**")
    elif task.get("completion_reason") == "no_matching_rules":
        # Message 4 for a task with nothing to submit: it completed on the confirm page, with no audit, charge or report.
        title = "本次任务无送审文件"
        selected = [row for row in files if row.get("selection") == "selected"]
        reason = (
            "本次未勾选送审文件"
            if not selected
            else "只有比对资料，比对资料不单独送审"
            if all((row.get("match") or {}).get("state") == "reference" for row in selected)
            else "上传的文件都没有匹配到审核规则"
        )
        blocks.append(reason + "。未开始审核，未扣费，也没有生成审核报告。")
    else:
        ready, failed = reports.count("ready"), reports.count("failed")
        errors = sum((row.get("audit") or {}).get("execution") == "review_failed" or state == "not_eligible" for row, state in zip(targets, reports, strict=True))
        title = "审核报告已就绪" if ready or package_ready else "审核已结束，未生成正式报告"
        # The round's package report on its own line, then the files' reports (#385).
        summary = f"**{_package_text(task.get('package_report'))}；逐文件报告已就绪 {ready} 份**"
        blocks.append(summary + (f"<br>报告生成失败 {failed} 份 · 审核异常 {errors} 份" if failed or errors else ""))
        counts = [(row.get("audit") or {})["counts"] for row in targets if isinstance((row.get("audit") or {}).get("counts"), dict)]
        if counts and len(counts) == len(targets):
            blocks.append(_counts_text({key: sum(value[key] for value in counts) for key in counts[0]}))
        for row in targets:
            audit = row.get("audit") or {}
            conclusion = {"PASS": "符合", "NG": "不符合"}.get(audit.get("conclusion") or "", "无正式结论")
            color = {"PASS": "green", "NG": "red"}.get(audit.get("conclusion") or "", "neutral")
            detail = f"<text_tag color='{color}'>{conclusion}</text_tag>"
            # The file label aggregates the reviewed clauses; the 待审核 ones are named beside it (PRD IL-12.08).
            pending = sum((audit.get("counts") or {}).get(key, 0) for key in ("unknown_count", "not_covered_count"))
            if audit.get("conclusion") in {"PASS", "NG"} and pending:
                detail += f" 另 {pending} 项待审核"
            if audit.get("counts"):
                detail += " " + _counts_text(audit["counts"])
            block = "**" + _markdown(row["file"]["original_filename"]) + "**<br>" + detail
            review = row.get("deep_review") or {}
            if notice := deep_review_notice({**review, "unfinished": unfinished_reviews(audit)}):
                block += "<br>" + notice
                review_notices[block] = notice
            blocks.append(block)
    # The card body names the chosen rule set by its registered name; automatic mode names none.
    if stage != "zip_ready" and task.get("customer_preference"):
        blocks.insert(1, "审核客户：" + _markdown(customer_name(task["customer_preference"])))
    if stage != "zip_ready" and references:
        blocks.append("**比对资料**<br>" + "<br>".join(_markdown(row["file"]["original_filename"]) for row in references) + "<br><font color='grey'>已固定版本，不单独审核。</font>")
    params = {"view": "archive"} if archive_package else {"task": task["id"]}
    if not archive_package and (stage == "completed" and ("ready" in reports or package_ready) or stage == "zip_ready"):
        # The report page opens on the package report once it is made.
        params["report"] = "package" if stage == "completed" and package_ready else "1"
    if stage == "zip_ready" and report_package:
        params["packageRequest"] = report_package["receipt"]["request_id"]
    target = web_url.rstrip("/") + "/audit?" + urlencode(params)
    link = web_url.rstrip("/") + "/enter-current?" + urlencode({"return_to": target})
    body = {"tag": "markdown", "content": "\n\n".join(blocks)}
    opened = {
        "tag": "button",
        "text": {
            "tag": "plain_text",
            "content": {
                "confirmation": "查看并核对规则",
                "started": "查看审核进度",
                "completed": "查看审核报告" if "ready" in reports or package_ready else "查看审核结果",
                "zip_ready": "打开本次 ZIP",
            }[stage],
        },
        "type": "primary_filled",
        "size": "large",
        "width": "fill",
        "behaviors": [{"type": "open_url", "default_url": link}],
    }
    subtitle = "文件档案" if archive_package else task["number"]
    card: dict = {
        "schema": "2.0",
        "config": {"update_multi": True, "summary": {"content": f"{subtitle} · {title}"}},
        "header": {
            "template": "blue",
            "title": {"tag": "plain_text", "content": title},
            "subtitle": {"tag": "plain_text", "content": subtitle},
            "padding": "12px 16px 12px 16px",
        },
        "body": {"direction": "vertical", "padding": "16px", "vertical_spacing": "12px", "elements": [body, opened]},
    }
    elements = card["body"]["elements"]
    if (
        buttons
        and stage == "confirmation"
        and matched
        and type(task.get("estimated_points")) is int
        and task.get("confirmation_basis_digest")
        and all((row.get("match") or {}).get("state") == "unmatched" or (row.get("match") or {}).get("state") == "matched" and (row.get("match") or {}).get("rule") for row in targets)
    ):
        # Only a card that lists every file, rule, exclusion and the price may start the audit; the click is the person's own,
        # through the same signing route as the Web (#355).
        elements.insert(
            1,
            {
                "tag": "button",
                "type": "primary_filled",
                "size": "large",
                "width": "fill",
                "text": {"tag": "plain_text", "content": "确认规则并开始审核"},
                "behaviors": [{"type": "callback", "value": {"call": start_call(task)}}],
                "confirm": {
                    "title": {"tag": "plain_text", "content": "开始本次审核？"},
                    "text": {
                        "tag": "plain_text",
                        "content": f"按卡片所列规则{'以深度模式' if task.get('deep_mode') else ''}审核 {matched} 份文件。未匹配文件不纳入审核。预计点数：{task['estimated_points']}。",
                    },
                },
            },
        )
        opened["type"] = "default"
    omitted_reviews = 0
    omitted_notice = ""
    while blocks and len(json.dumps(card, ensure_ascii=False).encode()) > 26000:
        elements[1:] = [opened]
        opened["type"] = "primary_filled"
        if omitted := review_notices.get(blocks.pop()):
            omitted_reviews += 1
            omitted_notice = f"未列出的文件中有 {omitted_reviews} 份{omitted}。"
        body["content"] = "\n\n".join([*blocks, omitted_notice + "完整文件与原因请打开审核查看。"])
    if len(json.dumps(card, ensure_ascii=False).encode()) > 26000:
        raise ValueError("notification_card_too_large")
    return card


def send_task_notification(http, tenant_token: str, notification_id: str, receive_id: str, card: dict) -> dict:
    try:
        response = http.post(
            OPEN_API + "/im/v1/messages",
            params={"receive_id_type": "open_id"},
            headers={"Authorization": "Bearer " + tenant_token},
            json={"receive_id": receive_id, "msg_type": "interactive", "content": json.dumps(card, ensure_ascii=False), "uuid": notification_id},
            timeout=20,
        )
        body = response.json()
        if isinstance(body, dict):
            message_id = (body.get("data") or {}).get("message_id")
            if 200 <= response.status_code < 300 and type(body.get("code")) is int and body["code"] == 0 and isinstance(message_id, str) and message_id.strip():
                return {"state": "sent", "message_id": message_id.strip(), "reason": None}
            if (200 <= response.status_code < 300 or 400 <= response.status_code < 500) and type(body.get("code")) is int and body["code"] != 0:
                return {"state": "failed", "message_id": None, "reason": "feishu_send_rejected"}
    except Exception:
        pass
    return {"state": "unknown", "message_id": None, "reason": "send_receipt_unknown"}


def rule_answers_card(customer: str, claimed: dict, web_url: str) -> dict:
    """Answers arrived on a rulebook version being clarified (#354), for whoever prepares it. It opens the first answered
    card on the rules page; turning these off is on that page (a card button waits for the new card callback, #218)."""
    rulebook = claimed["rulebook"]
    revision = f"{rulebook['version']} 修订 {rulebook['revision']}"
    names = claimed["answerers"]
    who = "、".join(names[:3]) + (f" 等 {len(names)} 人" if len(names) > 3 else "")
    target = web_url.rstrip("/") + "/requirements?" + urlencode({"template": claimed["customer_id"], "ruleQuestions": claimed["questionnaire_id"]}) + "#" + quote(claimed["first_card"], safe="")
    link = web_url.rstrip("/") + "/enter-current?" + urlencode({"return_to": target})
    summary = f"{revision} 有 {claimed['cards']} 张卡片收到答复（{who}）"
    return {
        "schema": "2.0",
        "config": {"summary": {"content": summary}},
        "header": {
            "template": "blue",
            "title": {"tag": "plain_text", "content": "规则澄清收到答复"},
            "subtitle": {"tag": "plain_text", "content": f"{customer} 规则库 {revision}"},
            "padding": "12px 16px 12px 16px",
        },
        "body": {
            "direction": "vertical",
            "padding": "16px",
            "vertical_spacing": "12px",
            "elements": [
                {"tag": "markdown", "content": _markdown(summary) + "。<br>看过答复后，让 AI 继续澄清即可。"},
                {"tag": "markdown", "content": "<font color='grey'>不想再收到这个版本的提醒，可在规则页点「这个版本不再提醒」。</font>"},
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "查看答复"},
                    "type": "primary_filled",
                    "size": "large",
                    "width": "fill",
                    "behaviors": [{"type": "open_url", "default_url": link}],
                },
            ],
        },
    }
