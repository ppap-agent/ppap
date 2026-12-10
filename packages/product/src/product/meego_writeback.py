"""What the server writes to a Feishu Project work item for one round, and how each write is settled (#389/#388).

Every round is written twice. When it is accepted ("open"), 「PPAP 审核结论」 is cleared and 「PPAP 审核意见」 and
「PPAP 核对项」 say the round is under way, so nobody moves the work item on with the previous round's result. When it
ends ("result"), in this order: 「PPAP 审核意见」 gets the round's record for the supplier and 「PPAP 核对项」 what the
SQE checks at approval; 「PPAP 审核结论」 gets the round's conclusion unless a person changed it while the round ran,
and none at all for a round that did not run to its end; and one comment of one line, mentioning the submitter, points
to the node control and the record. The comment comes last, so whoever it notifies finds the fields already showing
this round. Fields of earlier versions (「PPAP 意见表」, 「PPAP 轮次」) are left as they are.

Each step reads the work item first and is recorded once done, so a step is never sent twice; a write whose outcome is
unknown is read back, never sent again blindly. Feishu Project accepts a write only in a person's name and judges that
person's rights, so each step is tried as the round's writers in turn until one of them can. Only Feishu Project's
own answer that this person may not write moves on to the next one; a request Feishu Project refuses as such (its
parameters, a missing field, a limit) ends the writeback with the reason, as no one else's name would change that.

Only the work item's latest round speaks for its fields: a round that ends after a later one was accepted adds its
comment and nothing else. And a round's conclusion speaks only for the files it audited: when 「PPAP 资料」 no longer
holds exactly those, the conclusion is not written and the opinion opens by saying the materials changed
(``materials_text``).
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable, Sequence

from product.logs import emit
from product.meego import MeegoError, WorkItemRef
from product.meego_fields import CONCLUSION, LEGACY_UNKNOWN_OPTION, OPINION, StandardField, active_options
from product.opinion_sheet import CONCLUSION_LABELS, incomplete_title, inert

# Set only by an SQE in Feishu Project; PPAP never writes it.
RELEASE_LABEL = "人工放行"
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
    "checks": "写入「PPAP 核对项」",
    "checks_notice": "写入「PPAP 核对项」",
    "comment": "添加评论",
}


def legacy_mark(number: int) -> str:
    """What opinions and comments of round ``number`` written before 2026-12-10 ended with: still taken as written."""
    return f"PPAP 第 {number} 轮审核意见"


def open_mark(number: int) -> str:
    return f"PPAP 第 {number} 轮审核中"


def open_text(number: int) -> str:
    return f"**{open_mark(number)}**\n"


def opinion_marks(number: int) -> tuple[str, ...]:
    """What the round's opinion in 「PPAP 审核意见」 is known by, read back before it is written again: its title, which
    a round that did not run to its end words otherwise (``opinion_sheet``)."""
    return f"PPAP 第 {number} 轮意见", f"PPAP 第 {number} 轮没有审完", legacy_mark(number)


def checks_marks(number: int) -> tuple[str, ...]:
    """What round ``number``'s 「PPAP 核对项」 is known by (``opinion_sheet.render_checks``), or the line it shares with
    「PPAP 审核意见」 for a round that did not run to its end."""
    return f"第 {number} 轮有 ", f"第 {number} 轮没有要 SQE 核对的项", incomplete_title(number)


def materials_text(number: int) -> str:
    """The line 「PPAP 审核意见」 opens with once 「PPAP 资料」 changed after round ``number`` was submitted."""
    return f"资料在第 {number} 轮之后改过，需要重新提交预审"


def refused_reason(step: str, platform: int | None) -> str:
    """Why a step stopped because Feishu Project refused the request, in plain words without its codes."""
    why = next((text for codes, text in _REFUSED if platform in codes), "飞书项目没有收下这次写入")
    return f"{_TARGETS.get(step, '写入工作项')}时，{why}。"


def conclusion_option(options: dict[str, str], conclusion: str) -> tuple[str, str] | None:
    """The field option (label, id) for a conclusion, by label; until a space renames its older option, 待审核 finds it."""
    labels = [CONCLUSION_LABELS[conclusion], *([LEGACY_UNKNOWN_OPTION] if conclusion == "UNKNOWN" else [])]
    return next(((label, options[label]) for label in labels if options.get(label)), None)


def mention(user_key: str, name: str, email: str) -> str:
    """@ a person in Feishu Project Markdown: /b/helpcenter/1p8d7djs/i10jbjk4 (all five keys, no space before the note)."""
    # ">" is escaped inside the JSON so nothing in a name can end the note early.
    data = json.dumps({"id": user_key, "cn_name": name, "en_name": name, "email": email, "blockType": "AT_USER_BLOCK"}, ensure_ascii=False).replace(">", "\\u003e")
    return f"@{inert(name) or '提交人'}<!-- mention:{data} -->"


def comment_text(number: int, who: str, case: str, fixes: int = 0) -> str:
    """The round's one comment, one line by how it ended ("result", "changed", "incomplete" or "later"), mentioning the
    submitter (``who``) unless a later round speaks for the work item. Whatever it says, a comment of the round found
    on the work item is the one (``comment_marks``)."""
    if case == "later":
        return f"第 {number} 轮已结束，之后已有新的一轮，以「PPAP 审核意见」为准"
    if case == "changed":
        return f"{who} 第 {number} 轮：资料在审核期间改过，请重新提交预审"
    if case == "incomplete":
        return f"{who} 第 {number} 轮没有审完，请重新提交预审"
    if fixes:
        # The node control lists every item; the detail page's group of the same name holds only the record.
        return f"{who} 第 {number} 轮：需修改 {fixes} 处，逐条见交资料节点里的「PPAP 预审」，全文见「PPAP 审核意见」"
    return f"{who} 第 {number} 轮：无需修改，详见「PPAP 审核意见」"


def comment_marks(number: int) -> tuple[str, ...]:
    """What a comment of round ``number`` says in every case, and what older ones ended with."""
    return (
        f"第 {number} 轮：需修改",
        f"第 {number} 轮：无需修改",
        f"第 {number} 轮：资料在审核期间改过",
        f"第 {number} 轮没有审完",
        f"第 {number} 轮已结束，之后已有新的一轮",
        legacy_mark(number),
    )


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

    def text(self, user_key: str, markdown: str, marks: Sequence[str], standard: StandardField = OPINION, step: str = "opinion") -> dict:
        """Replace a rich-text field (「PPAP 审核意见」 unless ``standard`` says otherwise), unless it already carries one
        of this text's marks."""
        field = self.client.standard_field(user_key, self.item, standard)
        if field is None:
            return {"state": "not_configured"}
        key = str(field["field_key"])

        def landed() -> bool:
            text = self.client.field_text(user_key, self.item, key)
            return any(mark in text for mark in marks)

        if landed():
            return {"state": "unchanged"}
        return {"state": _settle(lambda: self.client.set_markdown(user_key, self.item, key, markdown, self._key(user_key, step)), landed)}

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
        """Result of a round whose materials changed since it was submitted, or that did not run to its end: no
        conclusion is written. A value the field held as the round began is cleared, so it is not taken for this round's;
        one a person set since stays."""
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

    def notice(self, user_key: str, number: int, seen: str, standard: StandardField = OPINION, step: str = "notice") -> dict:
        """The materials changed after round ``number``: the rich-text field (「PPAP 审核意见」 unless ``standard`` says
        otherwise) opens with a line saying so; all it said stays."""
        field = self.client.standard_field(user_key, self.item, standard)
        if field is None:
            return {"state": "not_configured"}
        key, line = str(field["field_key"]), materials_text(number)
        current = self.client.field_markdown(user_key, self.item, key)
        if line in current.partition("\n")[0]:
            return {"state": "unchanged"}
        markdown = f"**{line}**\n" + (f"\n{current}" if current.strip() else "")
        return {
            "state": _settle(
                lambda: self.client.set_markdown(user_key, self.item, key, markdown, self._key(user_key, step, seen)),
                lambda: line in self.client.field_markdown(user_key, self.item, key).partition("\n")[0],
            )
        }

    def comment(self, user_key: str, markdown: str, marks: Sequence[str]) -> dict:
        """The round's one comment; a comment carrying one of its marks already is the one."""

        def landed() -> bool:
            return any(mark in text for text in self.client.comment_texts(user_key, self.item) for mark in marks)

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
