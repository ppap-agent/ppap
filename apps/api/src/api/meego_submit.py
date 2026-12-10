"""The server's side of 提交预审 (#389): each submission is prepared as its submitter and confirmed through the space's approvals.

The API process holds the plugin's credentials, so it does this work: it reads the work item's PPAP 资料 as the
submitter, imports and checks each file, prepares the work item's task with the space's customer (a later round
re-audits the previous one), waits for recognition, applies the precheck and confirms. What it waits for (file checks
and recognition) is the Worker's; the preparation is taken up again until it can go on. Every step is idempotent, so a
preparation whose process was lost is simply taken up again.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Callable, Collection
from datetime import timedelta
from typing import NoReturn

from product.customers import find
from product.files import READY
from product.logs import emit
from product.meego import MeegoClient, MeegoError, WorkItemRef
from product.store import meego_submissions as submissions
from product.store.meego_approvals import MeegoApprovals, SubmissionGate, close_other_drafts
from product.writeback_targets import MeegoFirstTaskExists

# A Feishu Project failure that is not about the person's access is tried again this many times before the submission ends.
RETRIES = 5
NO_ACCESS = {"meego_access_denied", "meego_user_inactive", "meego_work_item_not_found", "meego_auth_failed"}
WAIT = timedelta(seconds=3)


class _Ended(Exception):
    """The submission ended without being accepted; the reason is recorded."""


def materials_unchanged(client: MeegoClient, user_key: str, material_uids: Collection[str] | None) -> Callable[[str, set[str]], None]:
    """Before acceptance: the work item has not ended (a submission left waiting meanwhile is not charged for it), and
    its PPAP 资料, read as this person, are still exactly the attachments preparing read (``material_uids``), the files
    the round's conclusion will speak for; an added or removed attachment, audited or not, is a change, as when the
    round's result is written. Every file to be audited is one of them. A submission prepared before those were kept
    (None) only checks the files to be audited.

    Feishu Project not answering is raised as it is: nothing is decided, and the acceptance is tried again later."""

    def check(target: str, source_refs: set[str]) -> None:
        try:
            listed = client.work_item_files(user_key, WorkItemRef.parse(target))
        except MeegoError as exc:
            if exc.unknown or exc.code not in NO_ACCESS:
                raise
            raise ValueError("meego_material_unavailable") from None
        except ValueError:
            raise ValueError("meego_material_unavailable") from None
        if listed["ended"]:
            raise ValueError("work_item_ended")
        current = {str(file["uid"]) for file in listed["files"]}
        if not source_refs <= {f"{target}/{uid}" for uid in current} or (material_uids is not None and current != set(material_uids)):
            raise ValueError("meego_material_changed")

    return check


def precheck_reason(holds: list[str]) -> str:
    """One sentence for the control's line: the first two files held and how many in all."""
    named = "；".join(holds[:2])
    named = named if len(named) <= 80 else named[:79] + "…"
    more = f"等 {len(holds)} 项" if len(holds) > 2 else ""
    return f"预检没有通过：{named}{more}。请修改后重新提交预审。"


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
            if who is None:
                self._end(sid, "meego_access_denied")
            payload = self._advance(row, who, claimed)
        except _Ended:
            submissions.release(self.store, claimed, done=True)
            return
        except MeegoError as exc:
            if exc.code in NO_ACCESS:
                submissions.block(self.store, sid, "meego_access_denied")
                submissions.release(self.store, claimed, done=True)
                return
            self._retry(claimed, sid, exc.code)
            return
        except Exception as exc:  # noqa: BLE001 - one preparation never stops the others
            emit("meego_submission_step_failed", level=logging.WARNING, code=type(exc).__name__)
            self._retry(claimed, sid, "meego_unavailable")
            return
        if payload is None:
            submissions.release(self.store, claimed, done=True)
        else:
            # A step that went through clears the run of failures before it.
            submissions.release(self.store, claimed, delay=WAIT, payload={**payload, "failures": 0})

    def _retry(self, claimed: dict, sid: str, code: str) -> None:
        failures = int(claimed.get("failures") or 0) + 1
        if failures > RETRIES:
            submissions.block(self.store, sid, "meego_unavailable")
            submissions.release(self.store, claimed, done=True)
            return
        submissions.release(self.store, claimed, delay=timedelta(seconds=min(300, 5 * 2**failures)), payload={"failures": failures})
        emit("meego_submission_retry", level=logging.WARNING, code=code, failures=failures)

    def _end(self, sid: str, code: str, reason: str | None = None) -> NoReturn:
        submissions.block(self.store, sid, code, reason)
        raise _Ended()

    def _advance(self, row: dict, who, claimed: dict) -> dict | None:
        """Go as far as the submission can now. None when it ended (waiting, accepted or blocked); else what to keep for next time."""
        sid, object_ref, user_key = str(row["id"]), row["object_ref"], row["user_key"]
        item = WorkItemRef.parse(object_ref)
        client = self.client_of(row["plugin_id"])
        files = claimed.get("files")
        if files is None:
            # The PPAP 资料 as they are when preparing starts are what this submission audits.
            listed = client.work_item_files(user_key, item)
            if not listed["attachment_field_keys"]:
                self._end(sid, "material_field_missing")
            if not listed["files"]:
                self._end(sid, "materials_empty")
            # Every attachment read, audited or not: the round's conclusion speaks for exactly these (#388).
            submissions.record(self.store, sid, work_item_name=str(listed.get("name") or "")[:500], material_uids=sorted(file["uid"] for file in listed["files"]))
            files = [{"uid": file["uid"], "name": file["name"], "content_type": file["content_type"]} for file in listed["files"]]
        keep = {"files": files}

        versions = {}
        for file in files:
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
                if exc.code != "file_too_large":
                    raise
                self._end(sid, "attachment_unreadable", f"附件《{file['name']}》超过大小上限，这次没有开始审核，请处理后重新提交预审。")
            except ValueError:
                self._end(sid, "attachment_unreadable", f"附件《{file['name']}》读不到，这次没有开始审核，请检查附件后重新提交预审。")
            if version.status != READY:
                return keep  # another process is importing it
            versions[file["uid"]] = version

        checks = {file["uid"]: self.store.accept_file_validation(who, _id(sid, "validate", file["uid"]), versions[file["uid"]].file_id, versions[file["uid"]].id) for file in files}
        if any(check["status"] in {"queued", "leased", "unknown"} for check in checks.values()):
            return keep
        rows: list[dict] = []
        seen: dict[str, str] = {}
        for file in files:
            check, version = checks[file["uid"]], versions[file["uid"]]
            result = check.get("result") or {}
            reasons = "、".join(str(text) for text in result.get("reasons") or [] if text)
            entry = {"file_version_id": version.id, "validation_id": check["id"], "selection": "selected", "removal_reason": None}
            if check["status"] != "succeeded" or result.get("state") not in {"valid", "invalid"}:
                self._end(sid, "attachment_unreadable", f"附件《{file['name']}》暂时无法检查{('：' + reasons) if reasons else ''}，这次没有开始审核，请稍后重新提交预审。")
            if result["state"] == "invalid":
                entry.update(selection="removed", removal_reason=(reasons or "文件无法读取") + "，未审核")
            elif version.sha256 in seen:
                # The same content twice would be audited and charged twice for one result.
                entry.update(selection="removed", removal_reason=f"与《{seen[version.sha256]}》内容相同，未重复审核")
            else:
                seen[version.sha256] = file["name"]
            rows.append(entry)
        if not any(entry["selection"] == "selected" for entry in rows):
            self._end(sid, "no_auditable_files")

        task_id = _id(sid, "task")
        customer = find(str(row["customer"] or ""))
        if customer is None:
            self._end(sid, "meego_space_not_configured")
        with self.store._conn() as conn:
            previous = submissions.latest_round(conn, who.tenant_id, object_ref, finished=True)
        body = {"request_id": task_id, "customer_preference": customer.key, "files": rows}
        if previous:
            # A later round of the work item re-audits the previous one.
            body["predecessor_id"] = str(previous["id"])
        with self.store._conn() as conn, conn.transaction():
            close_other_drafts(conn, who.tenant_id, object_ref, task_id)
        try:
            task = self.store.create_audit_task(who, body, meego_first_target=None if previous else object_ref)
        except MeegoFirstTaskExists:
            # A task of a submission replaced meanwhile; it is closed and this one is prepared next time.
            return keep
        except KeyError:
            self._end(sid, "meego_access_denied")
        except ValueError as exc:
            self._end(sid, str(exc) or "no_auditable_files")
        if not submissions.record(self.store, sid, draft_id=task_id):
            # Replaced while preparing: what it prepared is closed with it.
            with self.store._conn() as conn, conn.transaction():
                submissions.close_draft(conn, who.tenant_id, task_id)
            return None

        task = self.store.get_audit_task(who, task_id)
        if task["state"] == "matching":
            return keep
        targets = set(((task.get("confirmation_scope") or {}).get("target_file_version_ids")) or [])
        if task["state"] != "pending_confirm" or not targets:
            self._end(sid, "no_auditable_files")
        if not task.get("confirmation_basis_digest"):
            self._end(sid, "recognition_failed")
        if holds := self._precheck_holds(who, task, targets):
            self._end(sid, "precheck_blocked", precheck_reason(holds))

        try:
            self._confirm(row, who, task_id, task["input_revision"], task["confirmation_basis_digest"], [file["uid"] for file in files])
        except KeyError:
            self._end(sid, "meego_access_denied")
        except ValueError as exc:
            if str(exc) != "submission_closed":
                self._end(sid, str(exc))
        return None

    def _confirm(self, row: dict, who, task_id: str, revision: int, digest: str, material_uids: Collection[str] | None) -> None:
        """Confirm the submission's task as its submitter, through the space's approvals: accepted, or left waiting.
        ``material_uids``: the attachments preparing read (``materials_unchanged``)."""
        self.store.confirm_audit_task(
            who,
            task_id,
            str(row["id"]),
            revision,
            expected_confirmation_basis_digest=digest,
            require_confirmation_basis=True,
            check_meego_materials=materials_unchanged(self.client_of(row["plugin_id"]), row["user_key"], material_uids),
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
            if who is None:
                raise KeyError("missing")
            self._confirm(row, who, str(row["draft_id"]), row["input_revision"], row["confirmation_basis_digest"], row["material_uids"])
        except KeyError:
            submissions.block(self.store, sid, "meego_access_denied", states=("waiting",))
        except ValueError as exc:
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


def run_meego_submissions(preparer: SubmissionPreparer, stop: threading.Event) -> None:
    worker_ident = "api-submission-" + str(uuid.uuid4())
    while not stop.is_set():
        worked = False
        try:
            worked = preparer.run_once(worker_ident)
        except Exception:
            emit("meego_submission_unavailable", level=logging.WARNING)
        stop.wait(0.05 if worked else 1)
