"""What the server writes to a Feishu Project work item for one round, and how each write is settled (ADR 0003).

Every round is written twice. When it is accepted ("open"), 「PPAP 审核结论」 is cleared and 「PPAP 审核意见」 and
「PPAP 核对项」 say the round is under way, so nobody moves the work item on with the previous round's result. When it
ends ("result"), in this order: 「PPAP 审核意见」 gets the round's record for the supplier and 「PPAP 核对项」 what the
SQE takes a stance on; 「PPAP 审核结论」 gets the round's conclusion unless a person changed it while the round ran,
and none at all for a round that did not run to its end; a round that passed has its node completed in the
submitter's name (``Steps.node``); and one comment of one line, mentioning the submitter, points to the node control
and the record. The comment comes last, so whoever it notifies finds the fields already showing this round. Fields of
earlier versions (「PPAP 意见表」, 「PPAP 轮次」) are left as they are.

Each step reads the work item first and is recorded once done, so a step is never sent twice; a write whose outcome is
unknown is read back, never sent again blindly. Feishu Project accepts a write only in a person's name and judges that
person's rights, so each step is tried as the round's writers in turn until one of them can. Only Feishu Project's
own answer that this person may not write moves on to the next one; a request Feishu Project refuses as such (its
parameters, a missing field, a limit) ends the writeback with the reason, as no one else's name would change that.
A node is different: it is completed or rolled back in one person's name only (the submitter's, the reviewer's), so a
refusal there is an outcome to tell people about (``node_refusal_text``), never a reason to try someone else.

Only the work item's latest round speaks for its fields: a round that ends after a later one was accepted adds its
comment and nothing else. And a round's conclusion speaks only for the files it audited, each in the field it was read
from (``changed_since``; a file only compared against may change): when those fields no longer hold exactly those, or
the node it was handed in from is under way again, the conclusion no longer stands: it is cleared and the opinion
opens by saying why (``void_text``). Nothing of this touches a round whose review was carried to its end.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime

from product.logs import emit
from product.meego import MeegoError, WorkItemRef, personal_signature, review_target, same_node_visit, sources_visible
from product.meego import node as flow_node
from product.meego_feedback import note_fields
from product.meego_fields import CONCLUSION, LEGACY_UNKNOWN_OPTION, OPINION, StandardField, active_options
from product.meego_review import review_marks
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
    "materials": "读取工作项里的文件",
    "clear": "清空「PPAP 审核结论」",
    "conclusion": "写入「PPAP 审核结论」",
    "release": "清空「PPAP 审核结论」",
    "opinion": "写入「PPAP 审核意见」",
    "notice": "写入「PPAP 审核意见」",
    "checks": "写入「PPAP 核对项」",
    "checks_notice": "写入「PPAP 核对项」",
    "comment": "添加评论",
    "fields": "写入评审结果",
    "upload": "上传条件认可清单",
}
# How Feishu Project turns a node operation down (``MeegoClient.operate_node``): each is an answer that it did not
# move the node.
NODE_REFUSALS = frozenset({"conditions", "permission", "required", "node_state", "intercepted", "other"})
# What a node operation is for, and where the node stands once it is done.
_NODE_ACTIONS = {"confirm": ("完成", "done", "finished_at"), "rollback": ("退回", "ongoing", "began_at")}
# Why a round's conclusion stops standing other than by its reviewer returning it, as the fields and the comment say it.
_VOID_TEXTS = {"materials": "文件在第 {number} 轮之后改过，需要重新提交", "reopened": "节点在第 {number} 轮之后被退回，需要重新提交"}
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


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


def pairs(files: Iterable[Mapping]) -> frozenset[tuple[str, str]]:
    """What a set of files is compared by: each file with the field it sits in. A file moved to another field is
    another file, since the field says what it is audited as."""
    return frozenset((str(file["field_key"]), str(file["uid"])) for file in files)


def audited_pairs(materials: Iterable[Mapping], fields: Iterable[str] | None = None) -> frozenset[tuple[str, str]]:
    """The files a round's conclusion speaks for, out of what its submission kept (``meego_submissions.materials``):
    those it audited, each with its field. A file only compared against is none of them. ``fields`` keeps to the
    files in those fields (the ones a later reading covered)."""
    covered = None if fields is None else set(fields)
    return pairs(file for file in materials if not file["reference"] and (covered is None or str(file["field_key"]) in covered))


def current_pairs(files: Iterable[Mapping], materials: Iterable[Mapping] | None) -> frozenset[tuple[str, str]]:
    """The files a work item holds now (``MeegoClient.work_item_files``'s ``files``) that count against a round's kept
    ``materials``: those in the fields the round audited. What a field is for is what the round kept for it, whatever
    the space binds it to now; a field the round read nothing from counts as the space binds it now, so a file put
    into an audited field that was empty is a change. Files in a field only compared against never count."""
    roles = {str(file["field_key"]): bool(file["reference"]) for file in materials or ()}
    return pairs(file for file in files if not roles.get(str(file["field_key"]), bool(file["reference"])))


def changed_since(materials: Sequence[Mapping] | None, files: Iterable[Mapping], fields: Iterable[str] | None = None) -> bool:
    """The audited files are no longer those the round read (``materials``, as kept): one was added, removed, replaced
    or moved to another field. ``files`` is a reading of the work item now and ``fields`` the bound fields that reading
    covered (its ``bound_field_keys``): a field it did not cover says nothing. Never changed when what the round read
    is not known (None)."""
    return materials is not None and audited_pairs(materials, fields) != current_pairs(files, materials)


def seen_key(files: Iterable[Sequence[str]]) -> str:
    """One short name for a set of files (``Steps.materials``'s ``files``): what was cleared for these is not cleared
    for them again."""
    return hashlib.sha256("\n".join(sorted("\t".join(pair) for pair in files)).encode()).hexdigest()[:32]


def void_text(number: int, cause: str) -> str:
    """The line 「PPAP 审核意见」 and 「PPAP 核对项」 open with, and the comment says, once round ``number``'s conclusion
    no longer stands: its files changed after it was submitted ("materials"), or the node it was handed in from is
    under way again by other means than its reviewer's rejection ("reopened")."""
    return _VOID_TEXTS[cause].format(number=number)


def void_marks(number: int) -> tuple[str, ...]:
    """What the one comment about round ``number``'s conclusion no longer standing is known by, whichever the cause."""
    return f"在第 {number} 轮之后改过", f"在第 {number} 轮之后被退回"


def void_comment(number: int, who: str, cause: str) -> str:
    """That comment, mentioning the round's submitter (``who``), who has to submit again."""
    return " ".join(part for part in (who, void_text(number, cause)) if part)


def refused_reason(step: str, platform: int | None) -> str:
    """Why a step stopped because Feishu Project refused the request, in plain words without its codes."""
    why = next((text for codes, text in _REFUSED if platform in codes), "飞书项目没有收下这次写入")
    return f"{_TARGETS.get(step, '写入工作项')}时，{why}。"


def refusal_of(receipt: Mapping) -> dict | None:
    """Why a node was not moved, from ``Steps.node``'s receipt, as it is kept and told: ``{"code", "fields"}`` with the
    names of the fields Feishu Project named (a field without a name by its key). None unless it was refused."""
    if receipt.get("state") != "refused":
        return None
    return {"code": str(receipt.get("reason") or "other"), "fields": [str(field.get("name") or field.get("field_key") or "") for field in receipt.get("fields") or ()]}


def node_refusal_text(code: str | None, fields: Sequence[str] = (), action: str = "confirm") -> str:
    """Why Feishu Project did not complete (or roll back) a node, in words for whoever asked, without a full stop.

    ``code`` is ``Steps.node``'s ``reason``; ``fields`` the names of the fields Feishu Project named: the required
    ones left empty, or the one this person may not edit."""
    verb = _NODE_ACTIONS[action][0]
    named = "".join(f"「{inert(name)}」" for name in fields if name)
    if code == "required":
        return f"必填栏{named}还没填" if named else "有必填的栏还没填"
    if code == "permission":
        return f"{named}不能修改，节点没有{verb}" if named else f"没有{verb}这个节点的权限"
    if code == "conditions":
        return "节点的流转条件还没满足"
    if code == "node_state":
        return f"节点现在的状态不能{verb}"
    if code == "intercepted":
        return "被空间的拦截规则挡下了"
    if code == "unknown":
        return f"还没有确认节点是否已{verb}"
    return f"飞书项目没有{verb}这个节点"


def conclusion_option(options: dict[str, str], conclusion: str) -> tuple[str, str] | None:
    """The field option (label, id) for a conclusion, by label; until a space renames its older option, 待审核 finds it."""
    labels = [CONCLUSION_LABELS[conclusion], *([LEGACY_UNKNOWN_OPTION] if conclusion == "UNKNOWN" else [])]
    return next(((label, options[label]) for label in labels if options.get(label)), None)


def mention(user_key: str, name: str, email: str, fallback: str = "提交人") -> str:
    """@ a person in Feishu Project Markdown: /b/helpcenter/1p8d7djs/i10jbjk4 (all five keys, no space before the note).
    ``fallback`` is what a person without a name reads as."""
    # ">" is escaped inside the JSON so nothing in a name can end the note early.
    data = json.dumps({"id": user_key, "cn_name": name, "en_name": name, "email": email, "blockType": "AT_USER_BLOCK"}, ensure_ascii=False).replace(">", "\\u003e")
    return f"@{inert(name) or fallback}<!-- mention:{data} -->"


def comment_text(number: int, who: str, case: str, fixes: int = 0, *, native: bool = True) -> str:
    """The round's one comment, one line by how it ended ("result", "changed", "incomplete" or "later"), mentioning the
    submitter (``who``) unless a later round speaks for the work item. Whatever it says, a comment of the round found
    on the work item is the one (``comment_marks``)."""
    if case == "later":
        return f"第 {number} 轮已结束，之后已有新的一轮，以「PPAP 审核意见」为准"
    if case == "changed":
        return f"{who} 第 {number} 轮：文件在审核期间改过，请重新提交"
    if case == "incomplete":
        return f"{who} 第 {number} 轮没有审完，请重新提交"
    where = "「PPAP 审核意见」" if native else "递交节点"
    result = f"需修改 {fixes} 处" if fixes else "无需修改"
    return f"{who} 第 {number} 轮：{result}，详见{where}"


def comment_marks(number: int) -> tuple[str, ...]:
    """What a comment of round ``number`` says in every case, and what older ones ended with."""
    return (
        f"第 {number} 轮：需修改",
        f"第 {number} 轮：无需修改",
        f"第 {number} 轮：文件在审核期间改过",
        f"第 {number} 轮：资料在审核期间改过",
        f"第 {number} 轮没有审完",
        f"第 {number} 轮已结束，之后已有新的一轮",
        legacy_mark(number),
    )


def handed_text(number: int, who: str, pending: int) -> str:
    """The comment once round ``number`` is handed in, mentioning the owners of the node that follows (``who``, empty
    when they cannot be told): how many items wait for their stance, and where they give it."""
    left = f"有 {pending} 项待 SQE 判断" if pending else "没有待 SQE 判断的项"
    return " ".join(part for part in (who, f"第 {number} 轮资料已递交，{left}，请在评审节点的「PPAP 预审」控件里确认") if part)


def handed_marks(number: int) -> tuple[str, ...]:
    return (f"第 {number} 轮资料已递交",)


def held_text(number: int, who: str, code: str | None, fields: Sequence[str] = ()) -> str:
    """The comment once round ``number`` passed and its node could not be completed, mentioning the submitter: which
    required field is empty, or that they may not complete the node, and what to do. Submitting again then only
    completes the node."""
    then = "请有权限的人在飞书节点点「完成」" if code == "permission" else "处理好后可完成递交，不会重新审核"
    return " ".join(part for part in (who, f"第 {number} 轮预审已通过，节点还没完成：{node_refusal_text(code, fields)}。{then}") if part)


def held_marks(number: int) -> tuple[str, ...]:
    return (f"第 {number} 轮预审已通过，节点还没完成",)


def returned_text(number: int, who: str, count: int, *, native: bool) -> str:
    """The comment once the reviewer returned round ``number``, mentioning that round's submitter: how many items came
    back, and where to read them."""
    where = "「PPAP 审核意见」" if native else "递交节点"
    return " ".join(part for part in (who, f"第 {number} 轮资料被退回，{count} 项整改意见见{where}，改好后重新提交") if part)


def returned_marks(number: int) -> tuple[str, ...]:
    return (f"第 {number} 轮资料被退回",)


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


def _holds(held: object, wanted: object) -> bool:
    """Whether a field read back (``MeegoClient.field_values``) holds what was to be written (``set_fields``'s formats):
    a single select by its option's value, a date by its timestamp, text as it is; None wants it empty."""
    if wanted is None:
        return held in (None, "", [], {})
    if isinstance(wanted, Mapping):
        value = held.get("value") if isinstance(held, Mapping) else held
        return value not in (None, "") and str(value) == str(wanted.get("value"))
    if isinstance(wanted, (int, float)) and not isinstance(wanted, bool):
        try:
            return held is not None and not isinstance(held, bool) and int(str(held)) == int(wanted)
        except ValueError:
            return False
    return held == wanted


def _body(text: str) -> str:
    """Ignore rich-text paragraph spacing, but keep every word, number and symbol."""
    return " ".join(text.split())


def _plain(value: object) -> str:
    if isinstance(value, Mapping):
        value = value.get("doc_text")
    return _body(value) if isinstance(value, str) else ""


def _later_round(current: str, number: int) -> bool:
    """Only PPAP headings identify a newer record. A reference inside an instruction is not a heading."""
    header = re.match(r"(?:PPAP |文件在|节点在)?第 ([0-9]{1,19}) 轮", current.lstrip().removeprefix("**"))
    return bool(header and int(header[1]) > number)


class Steps:
    """The writes of one round to one work item, each as one person (``user_key``) through the plugin's client."""

    def __init__(self, client, item: WorkItemRef, round_id: str, phase: str):
        self.client, self.item, self.round_id, self.phase = client, item, round_id, phase

    def _key(self, user_key: str, step: str, detail: str = "") -> str:
        return step_id(self.round_id, self.phase, step, user_key, detail)

    def materials(self, user_key: str, kept: Sequence[Mapping] | None, bound: Mapping[str, Mapping]) -> dict:
        """Read the work item now, as this person: do the fields the round audited still hold exactly the files it
        read, each in its field (``changed_since``)? ``kept`` is what the round's submission kept
        (``meego_submissions.materials``); None (a round kept before that was) is never taken for changed. The fields
        the round read are read whatever the space binds now (``bound``, as ``MeegoClient.work_item_files`` takes it),
        and files only compared against are not looked at. Never kept as done: each attempt reads again, so a later
        write never speaks for files that changed meanwhile. ``files`` are the (field key, uid) pairs found, sorted."""
        asked = {str(file["field_key"]): {"type_code": file["type_code"], "reference": bool(file["reference"])} for file in kept or ()}
        listed = self.client.work_item_files(user_key, self.item, {**asked, **bound})
        current = sorted(current_pairs(listed["files"], kept))
        return {"state": "checked", "changed": changed_since(kept, listed["files"], listed["bound_field_keys"]), "files": [list(pair) for pair in current]}

    def node(
        self,
        user_key: str,
        node_key: str,
        action: str,
        *,
        reason: str | None = None,
        fields: Sequence[Mapping] | None = None,
        attempt: str | None = "",
        handin_visit: datetime | None = None,
        review_visit: tuple[str | None, datetime] | None = None,
        review_from: str | None = None,
        expected_binding: Sequence | None = None,
        rollback_from: tuple[str, str | None] | None = None,
        withdraw_visit: tuple[str, datetime] | None = None,
        signature: Mapping | None = None,
        before_send: Callable[[], None] | None = None,
    ) -> dict:
        """Complete ("confirm") or roll back ("rollback") the node ``node_key`` (its state key) as this one person.

        The workflow is read first: a node already where the action leaves it (done, or under way again) is not asked
        again ("unchanged"). Otherwise the operation is sent once. Its receipt's ``state``:

        - "written" or "unchanged": the node is there; ``at`` is when Feishu Project says it finished (a rollback:
          began again), as an ISO time, None when that could not be read.
        - "refused": Feishu Project answered that it did not move the node; ``reason`` is how (``NODE_REFUSALS``),
          ``platform`` its code and ``fields`` the fields it named. Nothing is sent again for it, and nobody else is
          tried. A refusal that does not say where the node stands ("other", "node_state") is settled by reading the
          workflow once more: a node found where the action leaves it counts as there.
        - "unknown": nothing tells whether it happened; read back, it was not there yet. So is an operation Feishu
          Project answered for while the workflow, read back, does not show the node there. Asked again later, the
          workflow is read first and the same request goes out under the same key.

        Feishu Project not answering at all is raised, as for any step. ``reason`` is a rollback's (required);
        ``fields`` are written in the same call (``MeegoClient.operate_node``). ``attempt`` names a new try a person
        asks for after a refusal (their request's id), so it is not taken for the refused request again; the same
        attempt always sends the same key.

        For an approval, ``review_visit`` binds completion to the node start and decision time kept by PPAP.
        If the visit cannot be verified before sending, no command is sent. Its completion is checked again afterward.
        """
        _verb, target, moment = _NODE_ACTIONS[action]

        def matches(flow: Mapping | None) -> bool:
            if expected_binding is None:
                return True
            if not flow or flow.get("review_binding") != expected_binding:
                return False
            target_node = review_target(flow, review_from if review_visit else node_key, active=False)
            return bool(target_node and target_node["key"] == expected_binding[-1])

        def observed(row: dict | None, state: str, *, sent: bool) -> dict | None:
            # A release writes the field before requesting completion. Rollback can reuse this key in between.
            if handin_visit is not None:
                if not row or not row.get("began_at") or row.get("state") not in {"ongoing", "done"}:
                    return {"state": "unknown"}
                if row["began_at"] != handin_visit:
                    return {"state": "reopened"}
            signed = None
            if review_visit:
                began = (row or {}).get("began_at")
                finished = (row or {}).get("finished_at")
                native_state = (row or {}).get("state")
                if (
                    not same_node_visit(row, review_visit[0])
                    or native_state not in {"ongoing", "done"}
                    or (native_state == "done" and (not finished or not began or finished < max(began, review_visit[1])))
                ):
                    return {"state": "unverified", "command_sent": sent, "observed_state": native_state, "observed_begin": began.isoformat() if began else None}
                if row is not None:
                    signed = personal_signature(row, user_key, review_visit[1], signature)
                    if signed and (signed["state"] == "unverified" or (native_state == "done" and signed["state"] != "observed")):
                        return {"state": "completion_unverified" if native_state == "done" else "signature_unverified"}
                    if signed and signed["state"] == "observed" and native_state == "ongoing":
                        return {"state": "awaiting_node", "signature": signed}
            if row is None or row["state"] != target:
                return None
            at = row.get(moment)
            return {"state": state, "at": at.isoformat() if isinstance(at, datetime) else None, **({"signature": signed} if signed else {})}

        flow = self.client.workflow(user_key, self.item)
        before = flow_node(flow, node_key)
        if review_visit and before and "sub_status" in before and signature is None:
            signature = {"state": "pending"}
        if not matches(flow):
            if review_visit or rollback_from or withdraw_visit:
                return {"state": "command_unverified"}
            raise MeegoError("meego_unreadable")
        if found := observed(before, "unchanged", sent=False):
            return found
        if action == "confirm" and not review_visit:
            target_node = review_target(flow, node_key, active=False)
            if not target_node or not flow or flow["review_path"].precheck or not before or before["state"] != "ongoing":
                raise MeegoError("meego_unreadable")
        if review_visit:
            assigned = review_target(flow, review_from)
            if not assigned or assigned["key"] != node_key:
                return {"state": "command_unverified"}
        if withdraw_visit:
            # A material change withdraws the original submission, never a later visit or a co-signature.
            review = review_target(flow, node_key)
            if (
                action != "rollback"
                or not flow
                or not review
                or flow["review_path"].precheck
                or "sub_status" in review
                or not before
                or not same_node_visit(before, withdraw_visit[0])
                or before["finished_at"] != withdraw_visit[1]
            ):
                return {"state": "command_unverified"}
        if rollback_from:
            review = review_target(flow, node_key)
            if not review or review["key"] != rollback_from[0]:
                return {"state": "command_unverified"}
            if before is None or before["state"] != "done" or not same_node_visit(review, rollback_from[1]):
                return {"state": "command_unverified"}
        if attempt is None:
            # An older ambiguous receipt did not keep the command id. Only a native read can settle it.
            return {"state": "command_unverified"}
        key = self._key(user_key, action, f"{node_key}:{attempt}")
        state = "written"
        refusal = None
        if before_send:
            before_send()
        try:
            self.client.operate_node(user_key, self.item, node_key, action, reason=reason, fields=fields, idempotency=key)
        except MeegoError as exc:
            if not exc.unknown:
                if exc.refusal not in NODE_REFUSALS:
                    raise
                refusal = {"state": "refused", "reason": exc.refusal, "platform": exc.platform, "fields": [dict(field) for field in exc.fields]}
                if exc.refusal not in {"other", "node_state"}:
                    return refusal
            # Only the node was observed. A missing acknowledgement cannot identify who completed it.
            if review_visit or refusal:
                state = "unchanged"
        try:
            after = self.client.workflow(user_key, self.item)
            if not matches(after):
                return {"state": "unverified", "command_sent": True} if review_visit else {"state": "unknown"}
            found = observed(flow_node(after, node_key), state, sent=True)
        except MeegoError:
            if refusal:
                raise
            found = None
        return found or refusal or {"state": "unknown"}

    def fields(self, user_key: str, wanted: Sequence[Mapping], step: str = "fields") -> dict:
        """Write several of the work item's fields in one call (``MeegoClient.set_fields``'s values), each only when it
        does not hold that value yet: they are read back first, and what already holds its value is not written.
        What Feishu Project answered as written and reads back otherwise was not taken: raised as a refused request."""
        keys = [str(value["field_key"]) for value in wanted]

        def left() -> list[dict]:
            held = self.client.field_values(user_key, self.item, keys)
            return [{"field_key": value["field_key"], "field_value": value["field_value"]} for value in wanted if not _holds(held.get(value["field_key"]), value["field_value"])]

        todo = left()
        if not todo:
            return {"state": "unchanged"}
        detail = hashlib.sha256(json.dumps(todo, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:32]
        state = _settle(lambda: self.client.set_fields(user_key, self.item, todo, self._key(user_key, step, detail)), lambda: not left())
        if state == "written":
            try:
                missing = left()
            except MeegoError:
                # An acknowledgement alone cannot authorize the subsequent node operation.
                return {"state": "unknown"}
            if missing:
                raise MeegoError("meego_field_update_failed", refusal="request")
        return {"state": state}

    def upload(self, user_key: str, field_key: str, name: str, data: bytes, content_type: str = XLSX) -> dict:
        """Put one file into an attachment field, unless the field already holds a file of this name. Feishu Project
        takes no idempotency key for an upload: one whose outcome is unknown is settled by the same read."""

        def landed() -> bool:
            held = self.client.field_values(user_key, self.item, [field_key]).get(field_key)
            return isinstance(held, list) and any(isinstance(file, Mapping) and file.get("name") == name for file in held)

        if landed():
            return {"state": "unchanged"}
        return {"state": _settle(lambda: self.client.upload_file(user_key, self.item, field_key, name, data, content_type), landed)}

    def _supplier_fields(self, user_key: str, notes: Mapping[str, str]) -> tuple[dict | None, dict[str, str]]:
        catalog = self.client.field_catalog(user_key, self.item.project_key, self.item.work_item_type_key)
        field, _ = OPINION.resolve(catalog)
        fields = note_fields(catalog)
        return field, {target: notes.get(source, "") for source, target in fields.items()}

    def _reader_sees(self, reader_key: str, materials: Sequence[Mapping] | None, expected: Mapping[str, str]) -> bool:
        """Check the submitter, never the writer, against the original field/file pairs and visible text."""
        if not reader_key or not materials:
            return False
        fields = {file["field_key"] for file in materials}
        try:
            held = self.client.field_values(reader_key, self.item, [*fields, *expected])
        except MeegoError:
            # A different writer cannot grant the submitter access.
            return False
        visible = {(key, str(file["uid"])) for key in fields if isinstance(held.get(key), list) for file in held[key] if isinstance(file, Mapping) and file.get("uid") and file.get("name")}
        return sources_visible(materials, visible) and all(_plain(held.get(key)) == text for key, text in expected.items())

    def _write_text(
        self,
        user_key: str,
        key: str,
        markdown: str,
        step: str,
        current: str,
        adjacent: dict[str, str],
        *,
        seen: str = "",
        reader_key: str | None = None,
        materials: Sequence[Mapping] | None = None,
    ) -> dict:
        def pending() -> dict[str, str]:
            held = self.client.field_values(user_key, self.item, list(adjacent))
            return {target: text for target, text in adjacent.items() if _plain(held.get(target)) != _body(text.replace("**", ""))}

        state = "unchanged"
        expected = _body(markdown.replace("**", ""))
        if reader_key is not None and not self._reader_sees(reader_key, materials, {key: _body(current)}):
            return {"state": "unknown"}
        if _body(current) != expected:
            try:
                self.client.set_markdown(user_key, self.item, key, markdown, self._key(user_key, step, seen))
            except MeegoError as exc:
                if not exc.unknown:
                    raise
            if _body(self.client.field_text(user_key, self.item, key)) != expected:
                return {"state": "unknown"}
            state = "written"
        receipt = {"state": state}
        if adjacent:
            updates = pending()
            if updates:
                detail = hashlib.sha256(json.dumps([seen, updates], sort_keys=True).encode()).hexdigest()
                result = _settle(lambda: self.client.set_rich_fields(user_key, self.item, updates, self._key(user_key, "attachments", detail)), lambda: not pending())
                if result == "unknown" or pending():
                    return {"state": "unknown", "attachments": "unknown"}
            receipt["attachments"] = "written" if updates else "unchanged"
        if reader_key is not None and (state == "written" or adjacent):
            delivered = {target: _body(text.replace("**", "")) for target, text in adjacent.items() if text}
            if not self._reader_sees(reader_key, materials, {key: expected, **delivered}):
                return {"state": "unknown"}
        return receipt

    def text(
        self,
        user_key: str,
        markdown: str,
        number: int,
        standard: StandardField = OPINION,
        step: str = "opinion",
        *,
        rejecting: bool = False,
        notes: Mapping[str, str] | None = None,
        reader_key: str | None = None,
        materials: Sequence[Mapping] | None = None,
    ) -> dict:
        """Verify the complete record. Never replace a later decision or invalidation on a retry."""
        adjacent: dict[str, str] = {}
        if standard is OPINION:
            field, adjacent = self._supplier_fields(user_key, notes or {})
        else:
            field = self.client.standard_field(user_key, self.item, standard)
        if field is None:
            return {"state": "not_configured"}
        key = str(field["field_key"])

        current = self.client.field_text(user_key, self.item, key)
        if _later_round(current, number):
            return {"state": "unknown"}
        expected = markdown.replace("**", "")
        if _body(current) != _body(expected):
            heading = current.lstrip().partition("\n")[0]
            invalid = (void_text(number, "materials"), void_text(number, "reopened"))
            final = (*returned_marks(number), *review_marks(number))
            result = (*opinion_marks(number), *checks_marks(number))
            if heading.startswith(invalid) and not expected.startswith(invalid) and not rejecting:
                return {"state": "kept"}
            if heading.startswith(final) and not expected.startswith(final):
                return {"state": "kept"}
            if self.phase == "open" and heading.startswith(result):
                return {"state": "kept"}
            # Same stage with different content: wait for a complete read, never overwrite a signed record.
            if any(heading.startswith(mark) and expected.startswith(mark) for mark in (*invalid, *final, *result, open_mark(number))):
                return {"state": "unknown"}
        return self._write_text(user_key, key, markdown, step, current, adjacent, reader_key=reader_key, materials=materials)

    def returned_opinion(
        self,
        user_key: str,
        number: int,
        markdown: str,
        *,
        notes: Mapping[str, str] | None = None,
        reader_key: str | None = None,
        materials: Sequence[Mapping] | None = None,
    ) -> dict:
        """Replace only this round's supplier record after a confirmed rollback. Keep foreign or edited headers."""
        field, adjacent = self._supplier_fields(user_key, notes or {})
        if field is None:
            return {"state": "not_configured"}
        key = str(field["field_key"])

        current = self.client.field_text(user_key, self.item, key)
        mark = returned_marks(number)[0]
        if not current.lstrip().startswith((mark, *opinion_marks(number)[:2], void_text(number, "materials"), void_text(number, "reopened"))):
            return {"state": "kept"}
        if current.lstrip().startswith(mark) and _body(current) != _body(markdown.replace("**", "")):
            return {"state": "unknown"}
        return self._write_text(user_key, key, markdown, "opinion", current, adjacent, reader_key=reader_key, materials=materials)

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
        """The round's conclusion no longer stands (its files changed, or its node is under way again): clear
        「PPAP 审核结论」 whatever it holds, 人工放行 too, since a release speaks only for the files and the hand-in it was
        given for. ``seen`` names what it is cleared for (``seen_key`` of the files, or the cause): clearing again for
        something else is another write."""
        field = self.client.standard_field(user_key, self.item, CONCLUSION)
        if field is None:
            return {"state": "not_configured"}
        key = str(field["field_key"])
        if self.client.field_option(user_key, self.item, key) is None:
            return {"state": "unchanged"}
        return {
            "state": _settle(lambda: self.client.set_field(user_key, self.item, key, None, self._key(user_key, "release", seen)), lambda: self.client.field_option(user_key, self.item, key) is None)
        }

    def notice(self, user_key: str, number: int, seen: str, standard: StandardField = OPINION, step: str = "notice", cause: str = "materials", *, remember: Callable[[str, str], str]) -> dict:
        """Round ``number``'s conclusion no longer stands, for ``cause`` (``void_text``): the rich-text field
        (「PPAP 审核意见」 unless ``standard`` says otherwise) opens with a line saying so; all it said stays."""
        adjacent: dict[str, str] = {}
        if standard is OPINION:
            field, adjacent = self._supplier_fields(user_key, {})
        else:
            field = self.client.standard_field(user_key, self.item, standard)
        if field is None:
            return {"state": "not_configured"}
        key, line = str(field["field_key"]), void_text(number, cause)
        current = self.client.field_markdown(user_key, self.item, key)
        if _later_round(current, number):
            return {"state": "unknown"}
        markdown = current if line in current.partition("\n")[0] else f"**{line}**\n" + (f"\n{current}" if current.strip() else "")
        # Preserve evidence across lost replies. A truncated notice cannot become its own baseline.
        digest = hashlib.sha256(_body(markdown.replace("**", "")).encode()).hexdigest()
        if remember(step, digest) != digest:
            return {"state": "unknown"}
        return self._write_text(user_key, key, markdown, step, current.replace("**", ""), adjacent, seen=seen)

    def comment(self, user_key: str, markdown: str, marks: Sequence[str], kind: str = "") -> dict:
        """One comment of the round; a comment carrying one of its marks already is the one. ``kind`` names which of
        the round's comments it is (the round's own result needs none), so two comments one person writes in one
        phase are two requests to Feishu Project, never one taken for the other."""

        def landed() -> bool:
            return any(mark in text for text in self.client.comment_texts(user_key, self.item) for mark in marks)

        if landed():
            return {"state": "unchanged"}
        return {"state": _settle(lambda: self.client.add_comment(user_key, self.item, markdown, self._key(user_key, "comment", kind)), landed)}


def run(steps: Sequence[tuple[str, Callable[[str], dict]]], writers: Sequence[str], receipts: dict, save: Callable[[dict], None]) -> dict:
    """Each step in order, as the first writer Feishu Project lets write it; a step already done is not sent again.

    Feishu Project answering that this person may not moves on to the next writer. Feishu Project refusing the request
    itself ends the writeback as failed, with the reason in plain words: someone else's name would not change it. An
    unknown outcome, or Feishu Project not answering at all or not as documented, stops here: that says nothing about
    anyone's rights, the job is taken up again later and every step reads the work item first. When every writer is
    refused a step, the later ones wait with it. A step that answers "refused" itself (``Steps.node``: one person's
    node, not moved) is recorded and stops here too, as ``{"state": "refused", "reason", "step"}``: what follows a node
    is not done while the node stands where it was.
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
            if receipt["state"] == "refused":
                return {"state": "refused", "reason": receipt.get("reason"), "step": name}
            break
        else:
            done = any((receipts.get(other) or {}).get("state") in DONE for other, _ in steps)
            return {"state": "waiting_writer", "reason": "no_writer", "step": name, **({"partial": True} if done else {})}
    return {"state": "written", "reason": None}
