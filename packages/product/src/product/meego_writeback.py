"""Write audit progress, decisions and corrective actions to a Feishu Project work item.

An accepted round clears the earlier conclusion and marks the audit in progress. A completed round writes
its opinion, checks and conclusion. A change to the standard, attachments or their assigned roles invalidates
the conclusion. Only the latest round can write to the work item.

Feishu Project checks each reader's and writer's permissions. Each write is recorded and an unknown outcome
is read back before retrying.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Callable, Mapping, Sequence

from product.logs import emit
from product.meego import MeegoError, WorkItemRef, sources_visible
from product.meego_feedback import text_digest
from product.meego_fields import active_options
from product.opinion_sheet import incomplete_title

# A step in one of these states is not sent again.
DONE = frozenset({"written", "unchanged", "kept", "withheld"})
_TOO_LONG = {50006, 1000053603}
# A PPAP transport budget, not a platform limit. Very large requests can fail without a size error.
_NATIVE_BYTES = 128 * 1024
# Why Feishu Project refused a request, in words a space administrator can act on, by its error code
# (/b/helpcenter/1p8d7djs/5aueo3jr and each interface's own table).
_REFUSED = (
    (_TOO_LONG, "内容超过了飞书项目的长度上限"),
    ({20007}, "工作项已终止，飞书项目不再允许修改"),
    ({30005, 30014, 20014, 1000050244, 1000050255, 30016, 30001, 20003}, "飞书项目里找不到这个工作项，可能已被删除或移走"),
    ({30009, 1000050248, 20025}, "工作项上找不到要写的字段，请空间管理员在插件配置页重新检查字段"),
    ({20050}, "「PPAP 审核结论」的选项已被改动，请空间管理员在插件配置页重新检查字段"),
    ({20090}, "写入被空间的拦截规则挡下了"),
    ({20004, 20006, 1000050156, 1000050190, 1000051280}, "飞书项目认为写入的内容格式不对"),
)
# What each step writes to, as people know it.
_TARGETS = {
    "materials": "读取工作项里的文件",
    "retire": "撤回原字段中的本轮结果",
    "clear": "清空「PPAP 审核结论」",
    "conclusion": "写入「PPAP 审核结论」",
    "clear_conclusion": "清空「PPAP 审核结论」",
    "opinion": "写入「PPAP 审核意见」",
    "notice": "写入「PPAP 审核意见」",
    "checks": "写入「PPAP 核对项」",
    "checks_notice": "写入「PPAP 核对项」",
}


def open_mark(number: int) -> str:
    return f"PPAP 第 {number} 轮审核中"


def open_text(number: int) -> str:
    return f"**{open_mark(number)}**\n"


def opinion_marks(number: int) -> tuple[str, ...]:
    """What the round's opinion in 「PPAP 审核意见」 is known by, read back before it is written again: its title, which
    a round that did not run to its end words otherwise (``opinion_sheet``)."""
    return f"PPAP 第 {number} 轮意见", f"PPAP 第 {number} 轮没有审完"


def checks_marks(number: int) -> tuple[str, ...]:
    """What round ``number``'s 「PPAP 核对项」 is known by (``opinion_sheet.render_checks``), or the line it shares with
    「PPAP 审核意见」 for a round that did not run to its end."""
    return f"第 {number} 轮有 ", f"第 {number} 轮没有待核对项", incomplete_title(number)


def material_selection(files: Sequence[Mapping]) -> list[tuple[str, str, str, bool]]:
    """File identities, their bound fields and their role, independent of listing order."""
    return sorted((file["field_key"], file["uid"], file["type_code"], file["reference"]) for file in files)


def basis_key(customer: str | None, files: Sequence[Mapping], scope: Mapping | None = None) -> str:
    """The standard and full input selection of an audit."""
    return hashlib.sha256(json.dumps([customer, scope, material_selection(files)], sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:32]


def void_text(number: int) -> str:
    """The heading in the opinion and checks after the audit basis changes."""
    return f"审核依据在第 {number} 轮之后改过，需要重新提交"


def refused_reason(step: str, platform: int | None) -> str:
    """Why a step stopped because Feishu Project refused the request, in plain words without its codes."""
    why = next((text for codes, text in _REFUSED if platform in codes), "飞书项目没有收下这次写入")
    return f"{_TARGETS.get(step, '写入工作项')}时，{why}。"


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


def _body(text: str) -> str:
    """Ignore rich-text paragraph spacing, but keep every word, number and symbol."""
    return " ".join(text.split())


def _delivery(text: str, notices: tuple[str, ...]) -> tuple[str, ...]:
    """Keep the richest usable representation first and always retain the smallest one."""
    choices = (text, *notices)
    return tuple(value for value in choices[:-1] if len(value.encode()) <= _NATIVE_BYTES) + choices[-1:]


def _plain(value: object) -> str:
    if isinstance(value, Mapping):
        value = value.get("doc_text")
    return _body(value) if isinstance(value, str) else ""


def _later_round(current: str, number: int) -> bool:
    """Only PPAP headings identify a newer record. A reference inside an instruction is not a heading."""
    header = re.match(r"(?:PPAP |审核依据在)?第 ([0-9]{1,19}) 轮", current.lstrip().removeprefix("**"))
    return bool(header and int(header[1]) > number)


class Steps:
    """The writes of one round to one work item, each as one person (``user_key``) through the plugin's client."""

    def __init__(self, client, item: WorkItemRef, round_id: str, phase: str, contract: Mapping, delivery: Mapping | None = None):
        self.contract = contract
        self.review_revision = 0
        self.previous_steps: dict = {}
        self.delivery = delivery
        self.outputs = delivery["outputs"] if delivery else contract["outputs"]
        self._catalogs: dict[str, list[dict]] = {}
        self.client, self.item, self.round_id, self.phase = client, item, round_id, phase

    def _key(self, user_key: str, step: str, detail: str = "") -> str:
        if self.delivery:
            detail = f"{self.delivery['revision']}:{detail}"
        if self.review_revision:
            detail = f"review-{self.review_revision}:{detail}"
        return step_id(self.round_id, self.phase, step, user_key, detail)

    def materials(self, kept: Sequence[Mapping], current: Mapping | None, listed: Mapping) -> dict:
        """Compare genuine changes to the submission separately from changes to its delivery targets."""
        if current is None:
            return {"state": "checked", "changed": True, "basis": basis_key(None, [])}
        bound = {row["field_key"] for row in current["type_fields"]}
        omitted = bound.difference(listed["bound_field_keys"])
        if not listed["audit_fields_available"] or any(file["field_key"] in omitted for file in kept):
            # A writer's limited view cannot invalidate the round.
            raise MeegoError("meego_audit_fields_unavailable", refusal="permission")
        basis = basis_key(current["customer"], listed["files"], current["scope"])
        return {
            "state": "checked",
            "changed": basis != basis_key(self.contract["customer"], kept, self.contract["scope"]),
            "basis": basis,
            "paused": self.outputs != current["outputs"],
        }

    def _field(self, user_key: str, key: str, kind: str) -> dict:
        if user_key not in self._catalogs:
            self._catalogs[user_key] = self.client.field_catalog(user_key, self.item.project_key, self.item.work_item_type_key)
        matches = [field for field in self._catalogs[user_key] if field["field_key"] == key]
        if not matches:
            raise MeegoError("meego_output_unavailable", refusal="permission")
        if len(matches) != 1 or matches[0].get("is_obsoleted") or matches[0]["field_type_key"] != kind:
            raise MeegoError("meego_output_invalid", refusal="request", platform=30009)
        return matches[0]

    def _result_field(self, user_key: str) -> dict:
        return self._field(user_key, self.outputs["conclusion"]["field_key"], "select")

    def _text_key(self, user_key: str, role: str) -> str:
        key = self.outputs[role]
        self._field(user_key, key, "multi_text")
        return key

    def _reader_sees(self, reader_key: str, materials: Sequence[Mapping] | None, expected: Mapping[str, str]) -> bool:
        """Check the submitter, never the writer, against the original field/file pairs and visible text."""
        if not reader_key or not materials:
            return False
        bound = {row["field_key"]: row for row in self.contract["type_fields"]}
        try:
            listed = self.client.work_item_files(reader_key, self.item, bound, scope=self.contract["scope"])
            if not sources_visible(materials, listed["visible_sources"]):
                return False
            held = self.client.field_values(reader_key, self.item, list(expected))
        except MeegoError:
            # A different writer cannot grant the submitter access.
            return False
        return all(_plain(held.get(key)) == text for key, text in expected.items())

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
        notices: tuple[str, ...] = (),
        note_notices: Mapping[str, tuple[str, ...]] | None = None,
        reader_key: str | None = None,
        materials: Sequence[Mapping] | None = None,
    ) -> dict:
        def pending() -> dict[str, str]:
            held = self.client.field_values(user_key, self.item, list(adjacent))
            for target, choices in (note_notices or {}).items():
                actual = _plain(held.get(target))
                full = adjacent[target]
                if actual != _body(full.replace("**", "")):
                    adjacent[target] = next((short for short in choices if actual == _body(short)), _delivery(full, choices)[0])
            return {target: text for target, text in adjacent.items() if _plain(held.get(target)) != _body(text.replace("**", ""))}

        def send_notes(updates: dict[str, str]) -> None:
            detail = hashlib.sha256(json.dumps([seen, updates], sort_keys=True).encode()).hexdigest()
            self.client.set_rich_fields(user_key, self.item, updates, self._key(user_key, "attachments", detail))

        def send_individually(updates: dict[str, str]) -> None:
            for target, value in updates.items():
                choices = (note_notices or {}).get(target, ())
                options = choices[choices.index(value) :] if value in choices else _delivery(value, choices)
                for index, content in enumerate(options):
                    try:
                        send_notes({target: content})
                        break
                    except MeegoError as exc:
                        if exc.unknown:
                            return
                        if index + 1 == len(options) or exc.refusal != "request" or exc.platform not in _TOO_LONG:
                            raise

        state = "unchanged"
        expected = _body(markdown.replace("**", ""))
        if reader_key is not None and not self._reader_sees(reader_key, materials, {key: _body(current)}):
            return {"state": "unknown"}
        if _body(current) != expected:
            candidates = _delivery(markdown, notices)
            for index, content in enumerate(candidates):
                expected = _body(content.replace("**", ""))
                detail = seen if content == markdown else hashlib.sha256(content.encode()).hexdigest()
                try:
                    self.client.set_markdown(user_key, self.item, key, content, self._key(user_key, step, detail))
                    break
                except MeegoError as exc:
                    if exc.unknown:
                        break
                    if index + 1 == len(candidates) or exc.refusal != "request" or exc.platform not in _TOO_LONG:
                        raise
                    if _body(self.client.field_text(user_key, self.item, key)) != _body(current):
                        return {"state": "unknown"}
            if _body(self.client.field_text(user_key, self.item, key)) != expected:
                return {"state": "unknown"}
            state = "written"
        receipt: dict = {"state": state, "digest": text_digest(expected)}
        if any(expected == _body(notice) for notice in notices):
            receipt["notice_field"] = key
        if adjacent:
            updates = pending()
            if updates:
                if len(updates) == 1 or sum(len(value.encode()) for value in updates.values()) > _NATIVE_BYTES:
                    send_individually(updates)
                else:
                    try:
                        send_notes(updates)
                    except MeegoError as exc:
                        if not exc.unknown:
                            if exc.refusal != "request" or exc.platform not in _TOO_LONG:
                                raise
                            # A batch refusal does not identify which field was too large.
                            send_individually(pending())
                if pending():
                    return {"state": "unknown", "attachments": "unknown"}
            receipt["attachments"] = "written" if updates else "unchanged"
            receipt["feedback"] = {target: text_digest(text.replace("**", "")) for target, text in adjacent.items() if text}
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
        step: str = "opinion",
        *,
        notes: Mapping[str, str] | None = None,
        notices: tuple[str, ...] = (),
        note_notices: Mapping[str, tuple[str, ...]] | None = None,
        reader_key: str | None = None,
        materials: Sequence[Mapping] | None = None,
    ) -> dict:
        """Verify the complete record. Never replace a later decision or invalidation on a retry."""
        key = self._text_key(user_key, step)
        adjacent: dict[str, str] = {}
        if step == "opinion":
            destinations = self.outputs["feedback"]
            for source, target in destinations.items():
                self._field(user_key, target, "multi_text")
                adjacent[target] = (notes or {}).get(source, "")
            note_notices = {target: note_notices[source] for source, target in destinations.items() if note_notices and source in note_notices}

        current = self.client.field_text(user_key, self.item, key)
        if _later_round(current, number):
            return {"state": "unknown"}
        markdown = next((notice for notice in notices if _body(current) == _body(notice)), markdown)
        expected = markdown.replace("**", "")
        if _body(current) != _body(expected):
            heading = current.lstrip().partition("\n")[0]
            invalid = void_text(number)
            result = (*opinion_marks(number), *checks_marks(number))
            if heading.startswith(invalid) and not expected.startswith(invalid):
                return {"state": "kept"}
            if self.phase == "open" and heading.startswith(result):
                return {"state": "kept"}
            # Same stage with different content: wait for a complete read, never overwrite a different record.
            previous = self.previous_steps.get(step, {}).get("digest")
            if previous and text_digest(current) != previous:
                return {"state": "unknown"}
            if not previous and any(heading.startswith(mark) and expected.startswith(mark) for mark in (invalid, *result, open_mark(number))):
                return {"state": "unknown"}
        return self._write_text(user_key, key, markdown, step, current, adjacent, reader_key=reader_key, materials=materials, notices=notices, note_notices=note_notices)

    def clear(self, user_key: str, before: Callable[[str | None], str | None]) -> dict:
        """Open: clear 「PPAP 审核结论」, after recording what it held, so the round's result can tell a person's change from it.

        ``before``, told what the field holds now, records that as the round's start when nothing was recorded yet, and
        gives what was recorded. Tried again later, a value other than that was set by a person since the round was
        accepted (PPAP writes nothing else there meanwhile): it stays, as the round's result will leave it too.
        """
        field = self._result_field(user_key)
        key = str(field["field_key"])
        current = self.client.field_option(user_key, self.item, key)
        start = before(current)
        if current is None:
            return {"state": "unchanged"}
        if current != start or current not in self.outputs["conclusion"]["options"].values():
            return {"state": "kept", "label": next((label for label, option in active_options(field).items() if option == current), None)}
        return {"state": _settle(lambda: self.client.set_field(user_key, self.item, key, None, self._key(user_key, "conclusion")), lambda: self.client.field_option(user_key, self.item, key) is None)}

    def conclusion(self, user_key: str, conclusion: str, baseline: Callable[[str | None], str | None]) -> dict:
        """Result: write the round's conclusion, unless the field holds a value a person set while the round ran.

        ``baseline`` gives what the field held when this round began as PPAP saw it (None once cleared); told what the
        field holds now, it records that as the baseline when nothing was known yet.
        """
        field = self._result_field(user_key)
        key = field["field_key"]
        labels = {value: label for label, value in active_options(field).items()}
        option = self.outputs["conclusion"]["options"][conclusion]
        if option not in labels:
            raise MeegoError("meego_option_unavailable", refusal="request", platform=20050)
        target = (labels[option], option)
        current = self.client.field_option(user_key, self.item, key)
        if current == target[1]:
            return {"state": "unchanged", "label": target[0]}
        before = baseline(current)
        if current is not None and (current != before or current not in self.outputs["conclusion"]["options"].values()):
            return {"state": "kept", "label": labels.get(current)}
        state = _settle(lambda: self.client.set_field(user_key, self.item, key, target, self._key(user_key, "conclusion")), lambda: self.client.field_option(user_key, self.item, key) == target[1])
        return {"state": state, "label": target[0]}

    def withhold(self, user_key: str, baseline: Callable[[str | None], str | None]) -> dict:
        """Result of a round whose materials changed since it was submitted, or that did not run to its end: no
        conclusion is written. A value the field held as the round began is cleared, so it is not taken for this round's;
        one a person set since stays."""
        field = self._result_field(user_key)
        key = str(field["field_key"])
        current = self.client.field_option(user_key, self.item, key)
        if current is None:
            return {"state": "withheld"}
        if current != baseline(current) or current not in self.outputs["conclusion"]["options"].values():
            return {"state": "kept", "label": next((label for label, option in active_options(field).items() if option == current), None)}
        state = _settle(lambda: self.client.set_field(user_key, self.item, key, None, self._key(user_key, "withhold")), lambda: self.client.field_option(user_key, self.item, key) is None)
        return {"state": "withheld" if state == "written" else state}

    def clear_conclusion(self, user_key: str, seen: str, expected: str | None) -> dict:
        """Clear a stale conclusion with an idempotency key for the changed basis."""
        if expected is None:
            return {"state": "kept"}
        key = self._result_field(user_key)["field_key"]
        current = self.client.field_option(user_key, self.item, key)
        if current is None:
            return {"state": "unchanged"}
        if current != expected:
            return {"state": "kept"}
        return {
            "state": _settle(
                lambda: self.client.set_field(user_key, self.item, key, None, self._key(user_key, "clear_conclusion", seen)),
                lambda: self.client.field_option(user_key, self.item, key) is None,
            )
        }

    def rebind_receipts(self, receipts: Mapping, target: Mapping) -> dict:
        keep = {"materials": {**receipts["materials"], "paused": False}}
        for role in ("opinion", "checks", "conclusion"):
            if role == "opinion" and self.outputs["feedback"] != target["feedback"]:
                continue
            if role in receipts and self.outputs[role] == target[role]:
                keep[role] = receipts[role]
        return keep

    def retire(self, user_key: str, delivered: Mapping, confirmation: Mapping) -> dict:
        """Only withdraw exact receipts from fields no longer used for the same purpose."""
        target = confirmation["outputs"]
        revision = str(confirmation["revision"])
        if self.outputs["conclusion"] != target["conclusion"] and delivered.get("conclusion"):
            key = self.outputs["conclusion"]["field_key"]
            if self.client.field_option(user_key, self.item, key) == delivered["conclusion"]:
                result = self.clear_conclusion(user_key, revision, delivered["conclusion"])
                if result["state"] == "unknown":
                    return result
        obsolete = {}
        for role in ("opinion", "checks"):
            if self.outputs[role] != target[role] and (digest := delivered.get(role, {}).get("digest")):
                obsolete[self.outputs[role]] = digest
        feedback = delivered.get("opinion", {}).get("feedback", {})
        for source, key in self.outputs["feedback"].items():
            if key != target["feedback"].get(source) and key in feedback:
                obsolete[key] = feedback[key]
        if not obsolete:
            return {"state": "unchanged"}
        held = self.client.field_values(user_key, self.item, list(obsolete))
        remove = {key: "" for key, digest in obsolete.items() if text_digest(_plain(held.get(key))) == digest}
        if not remove:
            return {"state": "kept"}
        detail = revision + ":" + ",".join(sorted(remove))
        state = _settle(
            lambda: self.client.set_rich_fields(user_key, self.item, remove, self._key(user_key, "retire", detail)),
            lambda: not any(_plain(value) for value in self.client.field_values(user_key, self.item, list(remove)).values()),
        )
        return {"state": state}

    def notice(
        self,
        user_key: str,
        number: int,
        seen: str,
        step: str = "notice",
        *,
        delivered: Mapping,
        remember: Callable[[str, str], str],
    ) -> dict:
        """Mark the written opinion or checks as stale while preserving the original text."""
        if not delivered.get("digest"):
            return {"state": "kept"}
        key = self._text_key(user_key, "opinion" if step == "notice" else "checks")
        line = void_text(number)
        current = self.client.field_markdown(user_key, self.item, key)
        plain = current.replace("**", "")
        adjacent: dict[str, str] = {}
        if feedback := delivered.get("feedback"):
            held = self.client.field_values(user_key, self.item, list(feedback))
            adjacent = {target: "" for target, digest in feedback.items() if text_digest(_plain(held.get(target))) == digest}
        if text_digest(plain) != delivered["digest"] and not _body(plain).startswith(line):
            # A manual edit is not ours to relabel. Independently withdraw our unmodified attachment notes.
            if not adjacent:
                return {"state": "kept"}
            return self._write_text(user_key, key, current, step, plain, adjacent, seen=seen)
        # A progress marker has no evidence to retain. Never strip a phrase inside a real opinion.
        prior = "" if _body(current.replace("**", "")) == open_mark(number) else current
        markdown = prior if line in prior.partition("\n")[0] else f"**{line}**\n" + (f"\n{prior}" if prior.strip() else "")
        # Preserve evidence across lost replies. A truncated notice cannot become its own baseline.
        digest = text_digest(markdown.replace("**", ""))
        if remember(step, digest) != digest:
            return {"state": "unknown"}
        return self._write_text(user_key, key, markdown, step, current.replace("**", ""), adjacent, seen=seen)


def run(steps: Sequence[tuple[str, Callable[[str], dict]]], writers: Sequence[str], receipts: dict, save: Callable[[dict], None]) -> dict:
    """Each step in order, as the first writer Feishu Project lets write it; a step already done is not sent again.

    Feishu Project answering that this person may not moves on to the next writer. Feishu Project refusing the request
    itself ends the writeback as failed, with the reason in plain words: someone else's name would not change it. An
    unknown outcome, or Feishu Project not answering at all or not as documented, stops here: that says nothing about
    anyone's rights, the job is taken up again later and every step reads the work item first. When every writer is refused, the later steps wait.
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
