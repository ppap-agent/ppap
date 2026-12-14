"""The server's side of 「提交」 in a Feishu Project space (ADR 0003): each submission is prepared as its submitter
and confirmed through the space's approvals.

The API process holds the plugin's credentials, so it does this work: as the submitter it reads the attachment fields
the space bound, imports and checks each file, prepares the work item's task with the space's customer (a later round
re-audits the previous one), waits for the files to be read, applies the precheck and confirms. The field a file sits
in says what it is: a file in a field bound to a document type is audited as that type, one in a field only compared
against goes along as that kind and is neither audited nor charged, and no type is ever inferred. A file to compare
against that cannot be read or does not pass the file check is left out and the rest goes on. A file to audit that
cannot be read, or that does not pass the file check, ends the submission with the reason, naming the file: the rest
is never audited without it. So does the same file put into two fields: nothing says which of them it belongs to.
What the bound fields held when preparing started is kept with the submission, read or not: the round's conclusion
speaks for the files of it that were audited.

What it waits for (file checks and reading) is the Worker's; the preparation is taken up again until it can go on.
Every step is idempotent, so a preparation whose process was lost is simply taken up again.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from typing import NoReturn

from documents.input_formats import DOCUMENT_SUFFIXES, PHOTO_SUFFIXES, archive_filename, supports_filename
from product.customers import declared_validation_scope, find
from product.files import READY
from product.logs import emit
from product.meego import MeegoClient, MeegoError, WorkItemRef
from product.meego_writeback import material_selection
from product.store import meego_submissions as submissions
from product.store.meego_approvals import MeegoApprovals, Space, SubmissionGate, close_other_drafts
from product.writeback_targets import MeegoFirstTaskExists

# A Feishu Project failure that is not about the person's access is tried again this many times before the submission ends.
RETRIES = 5
NO_ACCESS = {"meego_access_denied", "meego_user_inactive", "meego_work_item_not_found", "meego_auth_failed"}
WAIT = timedelta(seconds=3)
# While the back office pauses intake to switch models, a submission is taken up again this often.
PAUSED = timedelta(seconds=60)


class _Ended(Exception):
    """The submission ended without being accepted; the reason is recorded."""


def _checked_materials(client: MeegoClient, user_key: str, item: WorkItemRef, contract: dict) -> dict:
    current, listed = submissions.read_bound(client, user_key, item, submissions.bindings(contract))
    if listed.get("basis_unavailable"):
        raise ValueError("basis_unavailable")
    if listed.get("required_unknown"):
        raise ValueError("node_input_unknown")
    if listed.get("required_missing"):
        raise ValueError("node_input_missing")
    if current["scope"] != contract["scope"]:
        raise ValueError("meego_material_changed")
    return listed


def materials_unchanged(client: MeegoClient, user_key: str, materials: Sequence[Mapping], settings: Callable[[], dict]) -> Callable[[str, set[str]], None]:
    """Re-read all source identities, types and roles under the submitting person's rights before charging."""

    def check(target: str, source_refs: set[str]) -> None:
        chosen = settings()
        try:
            item = WorkItemRef.parse(target)
        except ValueError:
            raise ValueError("meego_material_unavailable") from None
        try:
            listed = _checked_materials(client, user_key, item, chosen)
        except MeegoError as exc:
            if exc.unknown or exc.code not in NO_ACCESS:
                raise
            raise ValueError("meego_material_unavailable") from None
        if listed["ended"]:
            raise ValueError("work_item_ended")
        if not listed["audit_fields_available"]:
            raise ValueError("audit_fields_unavailable")
        customer = find(chosen["customer"])
        if not customer or unsupported_attachments(customer.key, listed["files"]):
            raise ValueError("meego_material_changed")
        held = {f"{target}/{file['uid']}" for file in listed["files"]}
        if not source_refs <= held or material_selection(materials) != material_selection(listed["files"]):
            raise ValueError("meego_material_changed")

    return check


def precheck_reason(holds: list[str]) -> str:
    """One sentence for the control's line: the first two files held and how many in all."""
    named = "；".join(holds[:2])
    named = named if len(named) <= 80 else named[:79] + "…"
    more = f"等 {len(holds)} 项" if len(holds) > 2 else ""
    return f"预检没有通过：{named}{more}。请修改后重新提交。"


def in_field(file: Mapping) -> str:
    """A file as its submitter finds it: the field it sits in, then its name."""
    return f"「{file['field_name']}」里的《{file['name']}》" if file.get("field_name") else f"《{file['name']}》"


def unsupported_attachments(customer_key: str, files: Sequence[Mapping]) -> str:
    """Only visible targets block the submission. A supported name still needs byte validation."""
    problems: dict[str, list[str]] = {}
    for file in files:
        if file["reference"]:
            continue
        photo = "preset_key" in declared_validation_scope(customer_key, file["type_code"], reference=False)
        if supports_filename(file["name"], photo=photo):
            continue
        if archive_filename(file["name"]):
            action = "不支持压缩包。请先解压，再将原件分放到对应附件栏，移除压缩包。"
        else:
            formats = "、".join(sorted(PHOTO_SUFFIXES if photo else DOCUMENT_SUFFIXES))
            action = f"格式不支持。请换成该栏支持的原件（{formats}）。"
        problems.setdefault(action, []).append(in_field(file))
    return "".join(f"{'、'.join(names)}{action}" for action, names in problems.items())


def not_auditable_reason(file: Mapping, reasons: str) -> str:
    detail = reasons.rstrip("。") if reasons else "暂时无法确认文件内容，请核对原件"
    return f"{in_field(file)}不能审核：{detail}。这次没有开始审核，也没有计点。"


def two_fields_reason(first: Mapping, second: Mapping) -> str:
    return f"同一份文件放进了两个栏：{in_field(first)}和{in_field(second)}。这次没有开始审核，也没有计点，请只在对的那个栏里留一份后重新提交。"


def _id(submission_id: str, *parts: str) -> str:
    return str(uuid.uuid5(uuid.UUID(submission_id), ":".join(parts)))


class SubmissionPreparer:
    def __init__(self, store, client_of: Callable[[str], MeegoClient]):
        self.store, self.client_of = store, client_of

    def run_once(self, worker_ident: str) -> bool:
        """Take up one due preparation. False when none is due."""
        claimed = submissions.claim(self.store, worker_ident)
        if claimed is None:
            return False
        self.step(claimed)
        return True

    def step(self, claimed: dict) -> None:
        row = submissions.load(self.store, claimed["submission_id"])
        if row is None or row["state"] not in {"preparing", "waiting"}:
            submissions.release(self.store, claimed, done=True)
            return
        sid = str(row["id"])
        try:
            if row["state"] == "waiting":
                # Taken up again after an approval: accepted if one covers it now, else it simply keeps waiting.
                self.accept_waiting(row)
                submissions.release(self.store, claimed, done=True)
                return
            if submissions.overdue(row):
                self._end(sid, "preparation_timeout")
            with self.store._conn() as conn:
                who = submissions.submitter_of(conn, row)
            if who is None or not self._registered(row, who):
                self._end(sid, "meego_access_denied")
            payload = self._advance(row, who, claimed)
        except _Ended:
            submissions.release(self.store, claimed, done=True)
            return
        except MeegoError as exc:
            if exc.code in NO_ACCESS:
                submissions.block(self.store, sid, "meego_access_denied", states=(row["state"],))
                submissions.release(self.store, claimed, done=True)
                return
            self._retry(claimed, sid, row["state"], exc.code)
            return
        except Exception as exc:  # noqa: BLE001 - one preparation never stops the others
            if isinstance(exc, ValueError) and str(exc) == "intake_paused":
                # The platform is switching models: the submission waits for intake to resume, not counted as a failure.
                submissions.release(self.store, claimed, delay=PAUSED, payload={"failures": int(claimed.get("failures") or 0)})
                emit("meego_submission_deferred", code="intake_paused")
                return
            emit("meego_submission_step_failed", level=logging.WARNING, code=type(exc).__name__)
            self._retry(claimed, sid, row["state"], "meego_unavailable")
            return
        if payload is None:
            submissions.release(self.store, claimed, done=True)
        else:
            # A step that went through clears the run of failures before it.
            submissions.release(self.store, claimed, delay=WAIT, payload={**payload, "failures": 0})

    def _retry(self, claimed: dict, sid: str, state: str, code: str) -> None:
        failures = int(claimed.get("failures") or 0) + 1
        if failures > RETRIES:
            submissions.block(self.store, sid, "meego_unavailable", states=(state,))
            submissions.release(self.store, claimed, done=True)
            return
        submissions.release(self.store, claimed, delay=timedelta(seconds=min(300, 5 * 2**failures)), payload={"failures": failures})
        emit("meego_submission_retry", level=logging.WARNING, code=code, failures=failures)

    def _end(self, sid: str, code: str, reason: str | None = None) -> NoReturn:
        submissions.block(self.store, sid, code, reason)
        raise _Ended()

    def _registered(self, row: dict, who) -> bool:
        return self.client_of(row["plugin_id"]).registered_for(WorkItemRef.parse(row["object_ref"]), row["meego_tenant_key"], who.tenant_key, row["created_at"])

    def _settings(self, row: dict) -> dict:
        """The fields the submission's space binds now for its work item type."""
        item = WorkItemRef.parse(row["object_ref"])
        space = Space(str(row["tenant_id"]), row["plugin_id"], row["meego_tenant_key"], item.project_key)
        contract = row["contract"]
        if not contract:
            raise ValueError("submission_changed")
        chosen = submissions.space_settings(self.store, space, item.work_item_type_key, contract["scope"].get("template_id", ""))
        if not chosen or chosen != submissions.bindings(contract):
            raise ValueError("submission_changed")
        return contract

    def _advance(self, row: dict, who, claimed: dict) -> dict | None:
        """Go as far as the submission can now. None when it ended (waiting, accepted or blocked); else what to keep for next time."""
        sid, object_ref, user_key = str(row["id"]), row["object_ref"], row["user_key"]
        item = WorkItemRef.parse(object_ref)
        client = self.client_of(row["plugin_id"])
        customer = find(str(row["customer"] or ""))
        if customer is None:
            self._end(sid, "meego_space_not_configured")
        files = claimed.get("files")
        if files is None:
            try:
                chosen = self._settings(row)
                bound = submissions.bound_fields(chosen)
            except ValueError as exc:
                self._end(sid, str(exc))
            if not bound:
                self._end(sid, "no_bound_fields")
            try:
                listed = _checked_materials(client, user_key, item, chosen)
            except ValueError as exc:
                self._end(sid, str(exc))
            if not listed["audit_fields_available"]:
                self._end(sid, "audit_fields_unavailable")
            if not listed["bound_field_keys"]:
                self._end(sid, "no_bound_fields")
            files = [{key: file[key] for key in (*submissions.MATERIAL_KEYS, "content_type")} for file in listed["files"]]
            if row["materials"] is None or material_selection(row["materials"]) != material_selection(files):
                self._end(sid, "meego_material_changed")
            if all(file["reference"] for file in files):
                self._end(sid, "materials_empty")
            if problem := unsupported_attachments(customer.key, files):
                self._end(sid, "file_not_auditable", problem)
            # Every file read, audited or only compared against: the round's conclusion speaks for exactly these.
            submissions.record(self.store, sid, work_item_name=str(listed.get("name") or "")[:500], materials=files)
        keep = {"files": files}
        # A file to compare against that could not be fetched stays out for good, so every attempt prepares the same task.
        left_out = set(claimed.get("left_out") or [])
        # One attachment is one file. Listed in two fields, nothing says which of them it belongs to: the submission
        # ends, naming both, rather than audit it as either.
        entries: list[dict] = []
        for file in files:
            listed_as = next((taken for taken in entries if taken["uid"] == file["uid"]), None)
            if listed_as is not None and listed_as["field_key"] != file["field_key"]:
                self._end(sid, "file_in_two_fields", two_fields_reason(listed_as, file))
            if listed_as is None and file["uid"] not in left_out:
                entries.append(file)

        def leave_out(file: dict) -> None:
            left_out.add(file["uid"])
            submissions.note(self.store, claimed, {"left_out": sorted(left_out)})

        versions = {}
        for file in entries:
            try:
                version = self.store.receive_meego_upload(
                    who,
                    _id(sid, "import", file["uid"]),
                    object_ref,
                    file["uid"],
                    file["name"],
                    lambda file=file: (client.download(user_key, item, file["uid"]), file["content_type"] or "application/octet-stream"),
                )
            except MeegoError as exc:
                # What is only compared against never fails the submission: too large it is left out at once, not
                # fetched it is left out once trying again has not helped.
                gave_up = exc.code not in NO_ACCESS and int(claimed.get("failures") or 0) >= RETRIES
                if file["reference"] and (exc.code == "file_too_large" or gave_up):
                    leave_out(file)
                    continue
                if exc.code != "file_too_large":
                    raise
                self._end(sid, "attachment_unreadable", f"{in_field(file)}超过大小上限，这次没有开始审核，请处理后重新提交。")
            except ValueError:
                if file["reference"]:
                    leave_out(file)
                    continue
                self._end(sid, "attachment_unreadable", f"{in_field(file)}暂时读不到，这次没有开始审核，请检查附件后重新提交。")
            if version.status != READY:
                return keep  # another process is importing it
            versions[file["uid"]] = version
        entries = [file for file in entries if file["uid"] in versions]

        # One submission checks an attachment once, as what its field says it is: the check's id needs no more than
        # the submission and the attachment.
        checks = {
            file["uid"]: self.store.accept_file_validation(
                who, _id(sid, "validate", file["uid"]), versions[file["uid"]].file_id, versions[file["uid"]].id, declared_validation_scope(customer.key, file["type_code"], reference=file["reference"])
            )
            for file in entries
        }
        if any(check["status"] in {"queued", "leased", "unknown"} for check in checks.values()):
            return keep
        rows: list[dict] = []
        declared: dict[str, str] = {}
        seen: dict[str, dict] = {}
        for file in entries:
            check, version = checks[file["uid"]], versions[file["uid"]]
            result = check.get("result") or {}
            reasons = "、".join(str(text) for text in result.get("reasons") or [] if text)
            entry = {"file_version_id": version.id, "validation_id": check["id"], "selection": "selected", "removal_reason": None}
            checked = check["status"] == "succeeded" and result.get("state") in {"valid", "invalid"}
            if file["reference"] and (not checked or result["state"] == "invalid"):
                # What is only compared against and cannot be checked or read is left out, and the rest goes on.
                continue
            if not checked:
                self._end(sid, "attachment_unreadable", f"{in_field(file)}暂时无法检查{('：' + reasons) if reasons else ''}，这次没有开始审核，请稍后重新提交。")
            if result["state"] == "invalid":
                # A file to audit that nobody can read (encrypted, damaged, a format not taken): the round is not
                # started without it, since its conclusion would then pass over a file selected for audit.
                self._end(sid, "file_not_auditable", not_auditable_reason(file, reasons))
            same = seen.get(version.sha256)
            if same is not None and same["field_key"] != file["field_key"] and not (same["reference"] and file["reference"]):
                # The same content in two fields, at least one of them audited (the other may only be compared
                # against): the submitter must correct the attachment field.
                self._end(sid, "file_in_two_fields", two_fields_reason(same, file))
            if file["reference"]:
                if same is not None:
                    continue
                entry["reference_only"] = True
            elif same is not None:
                # The same content twice in one field would be audited and charged twice for one result.
                entry.update(selection="removed", removal_reason=f"与《{same['name']}》内容相同，未重复审核")
            if entry["selection"] == "selected":
                seen[version.sha256] = file
            # The field says what the file is: its document type, or the kind it is compared against as.
            declared[version.id] = file["type_code"]
            rows.append(entry)
        if not any(entry["selection"] == "selected" and not entry.get("reference_only") for entry in rows):
            self._end(sid, "no_auditable_files")

        task_id = _id(sid, "task")
        with self.store._conn() as conn:
            previous = submissions.latest_round(conn, who.tenant_id, object_ref, finished=True)
        body = {"request_id": task_id, "customer_preference": customer.key, "files": rows}
        if previous:
            # A later round of the work item re-audits the previous one.
            body["predecessor_id"] = str(previous["id"])
        with self.store._conn() as conn, conn.transaction():
            close_other_drafts(conn, who.tenant_id, object_ref, task_id)
        try:
            task = self.store.create_audit_task(who, body, meego_first_target=None if previous else object_ref, declared_types=declared)
        except MeegoFirstTaskExists:
            # A task of a submission replaced meanwhile; it is closed and this one is prepared next time.
            return keep
        except KeyError:
            self._end(sid, "meego_access_denied")
        except ValueError as exc:
            if str(exc) == "intake_paused":
                raise
            self._end(sid, str(exc) or "no_auditable_files")
        if not submissions.record(self.store, sid, draft_id=task_id, materials=files, versions=versions):
            # Replaced while preparing: what it prepared is closed with it.
            with self.store._conn() as conn, conn.transaction():
                submissions.close_draft(conn, who.tenant_id, task_id)
            return None

        task = self.store.get_audit_task(who, task_id)
        if task["state"] == "matching":
            return keep
        targets = set(((task.get("confirmation_scope") or {}).get("target_file_version_ids")) or [])
        # Selection already contains an audit target. A failed read must not look like a missing attachment.
        failed = any(f["selection"] == "selected" and (f.get("match") or {}).get("state") == "failed" for f in task["files"])
        if failed or task["state"] != "pending_confirm" or not targets or not task.get("confirmation_basis_digest"):
            self._end(sid, "recognition_failed")
        if holds := self._precheck_holds(who, task, targets):
            self._end(sid, "precheck_blocked", precheck_reason(holds))

        try:
            self._confirm(row, who, task_id, task["input_revision"], task["confirmation_basis_digest"], files)
        except KeyError:
            self._end(sid, "meego_access_denied")
        except ValueError as exc:
            if str(exc) == "intake_paused":
                raise
            if str(exc) != "submission_closed":
                self._end(sid, str(exc))
        return None

    def _confirm(self, row: dict, who, task_id: str, revision: int, digest: str, materials: Sequence[Mapping]) -> None:
        """Confirm the submission's task as its submitter, through the space's approvals: accepted, or left waiting.
        ``materials``: the files preparing read in the bound fields (``materials_unchanged``)."""
        self.store.confirm_audit_task(
            who,
            task_id,
            str(row["id"]),
            revision,
            expected_confirmation_basis_digest=digest,
            require_confirmation_basis=True,
            check_meego_materials=materials_unchanged(self.client_of(row["plugin_id"]), row["user_key"], materials, lambda: self._settings(row)),
            approval=SubmissionGate(row["plugin_id"], row["meego_tenant_key"], row["user_key"], row["object_ref"]),
        )

    def accept_waiting(self, row: dict) -> None:
        """Accept a waiting submission as its submitter left it, if an approval covers it now; it keeps waiting otherwise.

        The submitter is not present: their files are checked against the work item as that person, through the
        plugin. One that can no longer be accepted as submitted, or that the PPAP points do not cover, ends blocked with
        the reason; the person submits again. A fault on the way (the database, the network) is raised and the
        submission keeps waiting, for its preparation job to take up again.
        """
        if not MeegoApprovals(self.store).covers(row):
            return
        sid = str(row["id"])
        with self.store._conn() as conn:
            who = submissions.submitter_of(conn, row)
        try:
            if who is None or not self._registered(row, who):
                raise KeyError("missing")
            self._confirm(row, who, str(row["draft_id"]), row["input_revision"], row["confirmation_basis_digest"], row["materials"])
        except KeyError:
            submissions.block(self.store, sid, "meego_access_denied", states=("waiting",))
        except ValueError as exc:
            if str(exc) == "intake_paused":
                raise
            if str(exc) != "submission_closed":
                submissions.block(self.store, sid, str(exc), states=("waiting",))

    def _precheck_holds(self, who, task: dict, targets: set[str]) -> list[str]:
        """A file-level precheck block on a file to be audited holds the submission; content-level ones go to the audit."""
        from product.precheck_snapshot import current_precheck

        try:
            report = current_precheck(self.store, who, task)
        except Exception:  # noqa: BLE001 - the free precheck never decides by failing
            return []
        return [
            f"《{block.get('filename') or '文件'}》{block.get('problem') or block.get('title') or ''}".strip()
            for block in (report.get("precheck") or {}).get("blocks") or []
            if block.get("scope") == "file" and block.get("file_version_id") in targets
        ]


def run_meego_submissions(preparer: SubmissionPreparer, stop: threading.Event, settings=None) -> None:
    worker_ident = "api-submission-" + str(uuid.uuid4())
    while not stop.is_set():
        worked = False
        try:
            worked = (settings is None or settings.meego_enabled()) and preparer.run_once(worker_ident)
        except Exception:
            emit("meego_submission_unavailable", level=logging.WARNING)
        stop.wait(0.05 if worked else 1)
