"""What the server writes to a Feishu Project work item for one round, and how each write is settled (#389/#388).

Every round is written twice. When it is accepted ("open"), 「PPAP 审核结论」 is cleared and 「PPAP 审核意见」 says the round
is under way, so nobody moves the work item on with the previous round's result. When it ends ("result"), in this
order: the round's workbook goes to 「PPAP 意见表」 and earlier PPAP workbooks there are removed; 「PPAP 审核意见」 gets the
opinion sheet; 「PPAP 审核结论」 gets the round's conclusion unless a person changed it while the round ran; and one
comment, mentioning the submitter, records the round for good. The comment comes last, so whoever it notifies finds
the fields already showing this round.

Each step reads the work item first and is recorded once done, so a step is never sent twice; a write whose outcome is
unknown is read back, never sent again blindly. Feishu Project accepts a write only in a person's name and judges that
person's rights, so each step is tried as the round's writers in turn until one of them can. Only Feishu Project's
own answer that this person may not write moves on to the next one; a request Feishu Project refuses as such (its
parameters, a missing field, a limit) ends the writeback with the reason, as no one else's name would change that.

Only the work item's latest round speaks for its fields: a round that ends after a later one was accepted adds its
comment and nothing else. And a round's conclusion speaks only for the files it audited: when 「PPAP 资料」 no longer
holds exactly those, the conclusion is not written and the work item says the materials changed (``materials_text``).
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Callable, Sequence

from product.logs import emit
from product.meego import MeegoError, WorkItemRef
from product.meego_fields import CONCLUSION, LEGACY_UNKNOWN_OPTION, OPINION, OPINION_SHEET, ROUND, active_options
from product.opinion_sheet import CONCLUSION_LABELS, inert

# Set only by an SQE in Feishu Project; PPAP never writes it.
RELEASE_LABEL = "人工放行"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
# Feishu Project documents no length limit for rich text or comments; a sheet longer than this keeps its summary and
# the first rows of each table, and points to the workbook for the rest.
MARKDOWN_LIMIT = 30_000
# A step in one of these states is not sent again.
DONE = frozenset({"written", "unchanged", "not_configured", "kept", "withheld"})
# Why Feishu Project refused a request, in words a space administrator can act on, by its error code
# (/b/helpcenter/1p8d7djs/5aueo3jr and each interface's own table).
_REFUSED = (
    ({50006, 1000053603}, "内容超过了飞书项目的长度上限"),
    ({20007}, "工作项已终止，飞书项目不再允许修改"),
    ({30005, 30014, 20014, 1000050244, 1000050255, 30016, 30001, 20003}, "飞书项目里找不到这个工作项，可能已被删除或移走"),
    ({30009, 1000050248, 20025}, "工作项上找不到要写的字段，请空间管理员在插件配置页重新检查字段"),
    ({20050}, "「PPAP 审核结论」的选项已被改动，请空间管理员在插件配置页重新检查字段"),
    ({20090}, "写入被空间的拦截规则挡下了"),
    ({1000050174, 20024}, "意见表文件超过了飞书项目的大小上限"),
    ({1000053856}, "这个工作项的评论数已到上限"),
    ({20004, 20006, 1000050156, 1000050190, 1000051280}, "飞书项目认为写入的内容格式不对"),
)
# What each step writes to, as people know it.
_TARGETS = {
    "materials": "读取「PPAP 资料」",
    "clear": "清空「PPAP 审核结论」",
    "conclusion": "写入「PPAP 审核结论」",
    "release": "清空「PPAP 审核结论」",
    "opinion": "写入「PPAP 审核意见」",
    "notice": "写入「PPAP 审核意见」",
    "sheet": "上传「PPAP 意见表」",
    "round": "写入「PPAP 轮次」",
    "comment": "添加评论",
}
_SHEET = re.compile(r"^PPAP意见表-第\d+轮\.xlsx$")


def sheet_name(number: int) -> str:
    return f"PPAP意见表-第{number}轮.xlsx"


def is_sheet(name: str) -> bool:
    """A workbook PPAP attached for some round; nothing else in the field is ever removed."""
    return bool(_SHEET.match(name or ""))


def round_mark(number: int) -> str:
    """Names the round's opinion in the field and in its comment; read back before anything is written again."""
    return f"PPAP 第 {number} 轮审核意见"


def open_mark(number: int) -> str:
    return f"第 {number} 轮审核中"


def open_text(number: int, files: int) -> str:
    return f"{open_mark(number)}（共 {files} 份文件），审核结束后这里会换成本轮的审核意见。\n"


def materials_text(number: int) -> str:
    """The first line of 「PPAP 审核意见」 once 「PPAP 资料」 changed after round ``number`` was submitted."""
    return f"资料已在第 {number} 轮之后更改，需重新提交预审"


# A round's result whose materials changed after it was submitted: said in its opinion and its comment.
STALE_RESULT = "本轮结论只对应提交时的文件，资料已改动，请重新提交预审。"
# A round's result written after a later round was accepted: only its comment, as the record.
LATER_ROUND = "本轮之后已有新的一轮受理，工作项上的字段显示的是最新一轮。"


def refused_reason(step: str, platform: int | None) -> str:
    """Why a step stopped because Feishu Project refused the request, in plain words without its codes."""
    why = next((text for codes, text in _REFUSED if platform in codes), "飞书项目没有收下这次写入")
    return f"{_TARGETS.get(step, '写回')}时，{why}。"


def conclusion_option(options: dict[str, str], conclusion: str) -> tuple[str, str] | None:
    """The field option (label, id) for a conclusion, by label; until a space renames its older option, 待审核 finds it."""
    labels = [CONCLUSION_LABELS[conclusion], *([LEGACY_UNKNOWN_OPTION] if conclusion == "UNKNOWN" else [])]
    return next(((label, options[label]) for label in labels if options.get(label)), None)


def fit(markdown: str, attachment: str | None, limit: int = MARKDOWN_LIMIT) -> str:
    """The sheet as it fits: whole, else the summary and the first rows of each table, pointing to the workbook."""
    if len(markdown) <= limit:
        return markdown
    pointer = f"完整的表格见附件「{attachment}」。" if attachment else "表格过长，这里只列出前几行。"
    lines = markdown.rstrip("\n").split("\n")
    for keep in (50, 20, 10, 5, 0):
        out: list[str] = []
        index = 0
        while index < len(lines):
            line = lines[index]
            if line.startswith("| ") and index + 1 < len(lines) and lines[index + 1].startswith("|---"):
                end = index + 2
                while end < len(lines) and lines[end].startswith("| "):
                    end += 1
                rows = lines[index + 2 : end]
                if keep:
                    out += [line, lines[index + 1], *rows[:keep]]
                if len(rows) > keep:
                    out.append(f"（另有 {len(rows) - keep} 行未列出）" if keep else f"（共 {len(rows)} 行，未列出）")
                index = end
                continue
            out.append(line)
            index += 1
        text = "\n".join([*out, "", pointer]) + "\n"
        if len(text) <= limit:
            return text
    return "\n".join([lines[0], "", pointer]) + "\n"


def mention(user_key: str, name: str, email: str) -> str:
    """@ a person in Feishu Project Markdown: /b/helpcenter/1p8d7djs/i10jbjk4 (all five keys, no space before the note)."""
    # ">" is escaped inside the JSON so nothing in a name can end the note early.
    data = json.dumps({"id": user_key, "cn_name": name, "en_name": name, "email": email, "blockType": "AT_USER_BLOCK"}, ensure_ascii=False).replace(">", "\\u003e")
    return f"@{inert(name) or '提交人'}<!-- mention:{data} -->"


def written_by(submitter: str | None, approver: str | None) -> str:
    """The comment's last line: PPAP wrote it, for whom and under whose approval. Names are each person's to choose."""
    return f"由 PPAP 写回。提交人：{inert(submitter) or '（未显示姓名）'}；批准人：{inert(approver) or '（未显示姓名）'}。"


def comment_text(opinion_markdown: str, summary: str, *, number: int, who: str, note: str, kept: str | None, attachment: str | None, notes: Sequence[str] = ()) -> str:
    """The round's comment: the submitter and the summary first, then what the reader must know before the sheet
    (``notes``), then the sheet, then who wrote it and why."""
    body = fit(opinion_markdown, attachment).split("\n")
    # The sheet opens with its summary in bold; the comment's first line already says it.
    rest = body[1:] if body and summary in body[0] else body
    lines = [f"{who} {summary}".strip(), *(f"**{text}**" for text in notes), *rest]
    if kept:
        lines += [kept, ""]
    lines.append(f"{note}（{round_mark(number)}）")
    return "\n".join(lines) + "\n"


def kept_text(label: str | None) -> str:
    shown = f"「{label}」" if label else "其他值"
    return f"「PPAP 审核结论」在本轮审核期间已被改为{shown}，PPAP 没有覆盖。"


def step_id(round_id: str, phase: str, step: str, writer: str, detail: str = "") -> str:
    """The idempotency key of one write: the same write of the same round by the same person always sends the same key.

    The writer is part of it, so a write refused to one person and then sent in another's name is a new request."""
    return str(uuid.uuid5(uuid.UUID(round_id), f"meego_writeback:{phase}:{step}:{writer}:{detail}"))


def _settle(write: Callable[[], object], landed: Callable[[], bool]) -> str:
    """Send once. An unknown outcome is read back, never resent; a read that fails too leaves it unknown."""
    try:
        write()
    except MeegoError as exc:
        if not exc.unknown:
            raise
        try:
            return "written" if landed() else "unknown"
        except MeegoError:
            return "unknown"
    return "written"


class Steps:
    """The writes of one round to one work item, each as one person (``user_key``) through the plugin's client."""

    def __init__(self, client, item: WorkItemRef, round_id: str, phase: str):
        self.client, self.item, self.round_id, self.phase = client, item, round_id, phase

    def _key(self, user_key: str, step: str, detail: str = "") -> str:
        return step_id(self.round_id, self.phase, step, user_key, detail)

    def materials(self, user_key: str, audited: frozenset[str] | None) -> dict:
        """Read 「PPAP 资料」 now: does it still hold exactly the files the round audited? Never kept as done: each attempt
        reads it again, so a later write never speaks for files that changed meanwhile."""
        current = sorted(file["uid"] for file in self.client.work_item_files(user_key, self.item)["files"])
        return {"state": "checked", "changed": audited is not None and frozenset(current) != audited, "uids": current}

    def sheet(self, user_key: str, number: int, content: bytes) -> dict:
        """Attach the round's workbook, then remove the workbooks PPAP attached for earlier rounds, and only those."""
        field = self.client.standard_field(user_key, self.item, OPINION_SHEET)
        if field is None:
            return {"state": "not_configured"}
        key, name = str(field["field_key"]), sheet_name(number)

        def present() -> list[dict]:
            return self.client.field_files(user_key, self.item, key)

        files = present()
        state = "unchanged"
        if not any(file["name"] == name for file in files):
            state = _settle(lambda: self.client.upload_file(user_key, self.item, key, name, content, XLSX, self._key(user_key, "sheet")), lambda: any(file["name"] == name for file in present()))
            if state == "unknown":
                return {"state": "unknown", "name": name}
            files = present()
        stale = sorted(file["uid"] for file in files if is_sheet(file["name"]) and file["name"] != name)
        earlier = "none"
        if stale:
            try:
                earlier = _settle(
                    lambda: self.client.delete_files(user_key, self.item, key, stale, self._key(user_key, "sheet_delete", ",".join(stale))), lambda: not {f["uid"] for f in present()} & set(stale)
                )
            except MeegoError as exc:
                # The new workbook stands; an older one left behind is removed with the next round.
                emit("meego_sheet_delete_refused", level=logging.WARNING, code=exc.code)
                earlier = "failed"
        return {"state": state, "name": name, "earlier": earlier}

    def text(self, user_key: str, markdown: str, mark: str) -> dict:
        """Replace 「PPAP 审核意见」, unless it already carries this text's mark."""
        field = self.client.standard_field(user_key, self.item, OPINION)
        if field is None:
            return {"state": "not_configured"}
        key = str(field["field_key"])
        if mark in self.client.field_text(user_key, self.item, key):
            return {"state": "unchanged"}
        return {
            "state": _settle(lambda: self.client.set_markdown(user_key, self.item, key, markdown, self._key(user_key, "opinion")), lambda: mark in self.client.field_text(user_key, self.item, key))
        }

    def clear(self, user_key: str, before: Callable[[str | None], str | None]) -> dict:
        """Open: clear 「PPAP 审核结论」, after recording what it held, so the round's result can tell a person's change from it.

        ``before``, told what the field holds now, records that as the round's start when nothing was recorded yet, and
        gives what was recorded. Tried again later, a value other than that was set by a person since the round was
        accepted (PPAP writes nothing else there meanwhile): it stays, as the round's result will leave it too.
        """
        field = self.client.standard_field(user_key, self.item, CONCLUSION)
        if field is None:
            return {"state": "not_configured"}
        key = str(field["field_key"])
        current = self.client.field_option(user_key, self.item, key)
        start = before(current)
        if current is None:
            return {"state": "unchanged"}
        if current != start:
            return {"state": "kept", "label": next((label for label, option in active_options(field).items() if option == current), None)}
        return {"state": _settle(lambda: self.client.set_field(user_key, self.item, key, None, self._key(user_key, "conclusion")), lambda: self.client.field_option(user_key, self.item, key) is None)}

    def conclusion(self, user_key: str, conclusion: str, baseline: Callable[[str | None], str | None]) -> dict:
        """Result: write the round's conclusion, unless the field holds a value a person set while the round ran.

        ``baseline`` gives what the field held when this round began as PPAP saw it (None once cleared); told what the
        field holds now, it records that as the baseline when nothing was known yet.
        """
        field = self.client.standard_field(user_key, self.item, CONCLUSION)
        if field is None:
            return {"state": "not_configured"}
        key, options = str(field["field_key"]), active_options(field)
        target = conclusion_option(options, conclusion)
        if target is None:
            return {"state": "not_configured", "reason": "option_missing"}
        current = self.client.field_option(user_key, self.item, key)
        if current == target[1]:
            return {"state": "unchanged", "label": target[0]}
        before = baseline(current)
        if current is not None and current != before:
            return {"state": "kept", "label": next((label for label, option in options.items() if option == current), None)}
        state = _settle(lambda: self.client.set_field(user_key, self.item, key, target, self._key(user_key, "conclusion")), lambda: self.client.field_option(user_key, self.item, key) == target[1])
        return {"state": state, "label": target[0]}

    def withhold(self, user_key: str, baseline: Callable[[str | None], str | None]) -> dict:
        """Result, the materials having changed since the round was submitted: no conclusion is written. A value the field
        held as the round began is cleared, so it is not taken for this round's; one a person set since stays."""
        field = self.client.standard_field(user_key, self.item, CONCLUSION)
        if field is None:
            return {"state": "not_configured"}
        key = str(field["field_key"])
        current = self.client.field_option(user_key, self.item, key)
        if current is None:
            return {"state": "withheld"}
        if current != baseline(current):
            return {"state": "kept", "label": next((label for label, option in active_options(field).items() if option == current), None)}
        state = _settle(lambda: self.client.set_field(user_key, self.item, key, None, self._key(user_key, "withhold")), lambda: self.client.field_option(user_key, self.item, key) is None)
        return {"state": "withheld" if state == "written" else state}

    def release(self, user_key: str, seen: str) -> dict:
        """The materials changed after the round: clear 「PPAP 审核结论」 whatever it holds, 人工放行 too, since a release
        speaks only for the files it was given for. ``seen`` names the attachments it is cleared for: clearing again
        for other ones is another write."""
        field = self.client.standard_field(user_key, self.item, CONCLUSION)
        if field is None:
            return {"state": "not_configured"}
        key = str(field["field_key"])
        if self.client.field_option(user_key, self.item, key) is None:
            return {"state": "unchanged"}
        return {
            "state": _settle(lambda: self.client.set_field(user_key, self.item, key, None, self._key(user_key, "release", seen)), lambda: self.client.field_option(user_key, self.item, key) is None)
        }

    def notice(self, user_key: str, number: int, seen: str) -> dict:
        """The materials changed after round ``number``: the first line of 「PPAP 审核意见」 says so; the rest stays."""
        field = self.client.standard_field(user_key, self.item, OPINION)
        if field is None:
            return {"state": "not_configured"}
        key, line = str(field["field_key"]), materials_text(number)
        current = self.client.field_markdown(user_key, self.item, key)
        first, _, rest = current.partition("\n")
        if line in first:
            return {"state": "unchanged"}
        markdown = f"**{line}**\n" + (rest if rest.strip() else "")
        return {
            "state": _settle(
                lambda: self.client.set_markdown(user_key, self.item, key, markdown, self._key(user_key, "notice", seen)),
                lambda: line in self.client.field_markdown(user_key, self.item, key).partition("\n")[0],
            )
        }

    def round(self, user_key: str, number: int) -> dict:
        """「PPAP 轮次」 holds which round of the work item the fields speak for."""
        field = self.client.standard_field(user_key, self.item, ROUND)
        if field is None:
            return {"state": "not_configured"}
        key = str(field["field_key"])
        if self.client.field_number(user_key, self.item, key) == number:
            return {"state": "unchanged"}
        return {"state": _settle(lambda: self.client.set_number(user_key, self.item, key, number, self._key(user_key, "round")), lambda: self.client.field_number(user_key, self.item, key) == number)}

    def comment(self, user_key: str, markdown: str, mark: str) -> dict:
        """The round's one comment; a comment carrying its mark already is the one."""

        def landed() -> bool:
            return any(mark in text for text in self.client.comment_texts(user_key, self.item))

        if landed():
            return {"state": "unchanged"}
        return {"state": _settle(lambda: self.client.add_comment(user_key, self.item, markdown, self._key(user_key, "comment")), landed)}


def run(steps: Sequence[tuple[str, Callable[[str], dict]]], writers: Sequence[str], receipts: dict, save: Callable[[dict], None]) -> dict:
    """Each step in order, as the first writer Feishu Project lets write it; a step already done is not sent again.

    Feishu Project answering that this person may not moves on to the next writer. Feishu Project refusing the request
    itself ends the writeback as failed, with the reason in plain words: someone else's name would not change it. An
    unknown outcome, or Feishu Project not answering at all or not as documented, stops here: that says nothing about
    anyone's rights, the job is taken up again later and every step reads the work item first. When every writer is
    refused a step, the later ones wait with it.
    """
    for name, step in steps:
        if (receipts.get(name) or {}).get("state") in DONE:
            continue
        for user_key in writers:
            try:
                receipt = step(user_key)
            except MeegoError as exc:
                if exc.unknown:
                    return {"state": "unknown", "reason": exc.code, "step": name}
                if exc.refusal == "request":
                    emit("meego_server_writeback_rejected", level=logging.WARNING, code=exc.code, platform=exc.platform, step=name)
                    return {"state": "failed", "reason": exc.code, "step": name, "message": refused_reason(name, exc.platform)}
                if exc.refusal != "permission":
                    return {"state": "unavailable", "reason": exc.code, "step": name}
                # This person may not write here; Feishu Project decides that, and the next one is tried.
                emit("meego_server_writeback_refused", level=logging.WARNING, code=exc.code, platform=exc.platform, step=name)
                continue
            receipts[name] = {**receipt, "by": user_key}
            save(receipts)
            if receipt["state"] == "unknown":
                return {"state": "unknown", "reason": "meego_writeback_unknown", "step": name}
            break
        else:
            done = any((receipts.get(other) or {}).get("state") in DONE for other, _ in steps)
            return {"state": "waiting_writer", "reason": "no_writer", "step": name, **({"partial": True} if done else {})}
    return {"state": "written", "reason": None}
