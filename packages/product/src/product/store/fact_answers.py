"""Review-authorized original facts and in-round, model-free recomputation."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from uuid import UUID

from audit.checker_core import ProofChecker, verify_fact_answer_proof
from audit.fact_questions import BooleanFactEvaluation, FactQuestion, fingerprint, shares_batch_answer
from audit.proofs import ClauseProof, Violated
from documents.location import location_label
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from product.identity import can_read, can_review


def _uuid(value):
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError):
        raise ValueError("invalid_fact_answer_request") from None


def _authorize(store, conn, principal, round_id, *, write=False):
    membership = "SELECT 1 FROM product.memberships WHERE tenant_id=%s AND user_id=%s AND role='member'"
    if not conn.execute(membership + (" FOR KEY SHARE" if write else ""), (principal.tenant_id, principal.user_id)).fetchone():
        raise KeyError("missing")
    versions = [str(row[0]) for row in conn.execute("SELECT file_version_id FROM product.round_inputs WHERE round_id=%s", (round_id,)).fetchall()]
    resource = store._resource(conn, round_id)
    if not resource or resource.kind != "audit_round" or not can_read(principal, resource):
        raise KeyError("missing")
    if write and not can_review(principal, resource, from_work_item=store._round_from_work_item(conn, round_id)):
        raise KeyError("missing")
    store._prepared_items(conn, principal, [{"file_version_id": version, "role": "reference"} for version in versions])


def _machine(conn, round_id):
    rows = conn.execute("SELECT item_key,status,suggestions,locator FROM product.findings WHERE round_id=%s ORDER BY item_key", (round_id,)).fetchall()
    return [{"item_key": row[0], "status": row[1], "suggestions": row[2], "locator": row[3] or {}} for row in rows]


_ANSWER_FIELDS = ("file_version_id", "field", "prompt", "answer_type", "locator")
_QUESTION_PUBLIC_KEYS = (*_ANSWER_FIELDS, "merge_scope")


def _same_fact(left, right):
    return all(left.get(key) == right.get(key) for key in _ANSWER_FIELDS)


def _frozen_facts(finding):
    semantic = finding["locator"].get("semantic") or {}
    if finding["status"] in {"NG", "UNABLE"} and semantic.get("diagnostic_schema_version") == "2":
        return semantic.get("clause_proof")
    if finding["status"] == "UNABLE" and semantic.get("diagnostic_schema_version") in (None, "1") and semantic.get("fact_questions"):
        return semantic
    return None


def _questions(findings, versions, *, results=None, answers=()):
    recorded = {(answer["file_version_id"], answer["field"]): answer for answer in answers}
    questions = {}
    ambiguous = set()
    for finding in findings:
        if not (saved := _frozen_facts(finding)):
            continue
        location = finding["locator"]
        version, clause = location.get("file_version_id"), location.get("rule_item_id")
        if version not in versions or not clause:
            continue
        result = results.get(finding["item_key"]) if results else None
        pending = (result.get("clause_proof") or {}).get("fact_questions", ()) if result is not None else None
        legacy = saved is location.get("semantic")
        if legacy and result and result["status"] == "UNABLE":
            pending = None
        for raw in saved.get("fact_questions", []):
            if legacy and isinstance(raw, dict) and "merge_scope" not in raw and str(raw.get("field", "")).startswith("batch:"):
                raw = {**raw, "merge_scope": "batch"}
            try:
                dumped = FactQuestion.model_validate(raw).model_dump(mode="json")
            except ValidationError:
                continue
            question = {name: dumped[name] for name in _QUESTION_PUBLIC_KEYS if name in dumped}
            if question["file_version_id"] != version:
                continue
            key = version, question["field"]
            answer = recorded.get(key)
            if answer is not None:
                if not _same_fact(question, answer):
                    continue
            elif pending is not None and not any(_same_fact(question, item) for item in pending):
                continue
            if key in questions and any(questions[key].get(name) != question.get(name) for name in _QUESTION_PUBLIC_KEYS):
                ambiguous.add(key)
                continue
            entry = questions.setdefault(key, {**question, "clause_ids": [], "item_keys": []})
            if clause not in entry["clause_ids"]:
                entry["clause_ids"].append(clause)
            entry["item_keys"].append(finding["item_key"])
    visible = []
    batches = {}
    for key, entry in questions.items():
        if key in ambiguous:
            continue
        if shares_batch_answer(entry):
            identity = entry["field"], entry["prompt"], frozenset(entry["clause_ids"])
            batches.setdefault(identity, []).append(entry)
        else:
            visible.append(entry)
    for group in batches.values():
        answered = [q for q in group if (q["file_version_id"], q["field"]) in recorded]
        if len(answered) > 1:
            # An older round may already have distinct receipts on several originals. Keep each one.
            visible.extend(answered)
            continue
        owner = answered[0] if answered else min(group, key=lambda q: q["file_version_id"])
        visible.append({**owner, "item_keys": sorted(key for q in group for key in q["item_keys"])})
    return [{**entry, "fingerprint": fingerprint(entry)} for entry in visible]


def _records(conn, round_id):
    return [row[0] for row in conn.execute("SELECT receipt FROM product.original_fact_answers WHERE round_id=%s ORDER BY revision", (round_id,)).fetchall()]


def _results(records):
    latest = {}
    for record in records:
        latest.update((item["item_key"], item) for item in record["results"])
    return list(latest.values())


def confirmed_results(conn, round_id, *, answers: int | None = None) -> dict:
    """The round's latest result per clause recomputed from confirmed original facts, by item key. With ``answers``,
    from the first that many answers only: as they stood when something was computed from them once."""
    if answers == 0:
        return {}
    records = _records(conn, round_id)
    return {result["item_key"]: result for result in _results(records if answers is None else records[:answers])}


def answer_count(conn, round_id) -> int:
    """How many fact answers the round has had so far."""
    row = conn.execute("SELECT COUNT(*) FROM product.original_fact_answers WHERE round_id=%s", (round_id,)).fetchone()
    return int(row[0]) if row else 0


def _view(conn, round_id):
    versions = {str(row[0]) for row in conn.execute("SELECT file_version_id FROM product.round_inputs WHERE round_id=%s", (round_id,)).fetchall()}
    return fact_view(round_id, _machine(conn, round_id), versions, _records(conn, round_id))


def fact_view(round_id, findings, versions, records):
    """Project only questions and proofs backed by the supplied, authorized answers."""
    answers = [record["answer"] for record in records]
    answered = {(answer["file_version_id"], answer["field"]) for answer in answers}
    current_results = {result["item_key"]: result for result in _results(records)}
    questions = [
        {**q, "label": location_label(q["locator"]), "answered": (q["file_version_id"], q["field"]) in answered} for q in _questions(findings, versions, results=current_results, answers=answers)
    ]
    questions.sort(key=lambda question: (question["file_version_id"], question["answered"], -len(question["clause_ids"]), question["field"]))
    return {"round_id": round_id, "revision": len(records), "questions": questions, "answers": answers, "results": list(current_results.values()), "model_calls": 0}


def read_answers(store, principal, round_id):
    round_id = _uuid(round_id)
    with store._conn() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        _authorize(store, conn, principal, round_id)
        return _view(conn, round_id)


def read_operation(store, principal, round_id, operation_id):
    round_id, operation_id = _uuid(round_id), _uuid(operation_id)
    with store._conn() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        _authorize(store, conn, principal, round_id)
        row = conn.execute("SELECT receipt FROM product.original_fact_answers WHERE operation_id=%s AND round_id=%s AND tenant_id=%s", (operation_id, round_id, principal.tenant_id)).fetchone()
        return row[0] if row else None


def _recompute(findings, question, answers, *, allowed_versions: set[str] | None = None):
    if not answers or not isinstance(answers[-1]["value"], bool):
        return []
    results = []
    version = question["file_version_id"]
    for finding in findings:
        if finding["item_key"] not in question["item_keys"] or not (saved := _frozen_facts(finding)):
            continue
        semantic = finding["locator"]["semantic"]
        if saved is semantic:
            # An in-flight v1 round froze an all-true formula, before clause proofs existed.
            raw = saved.get("fact_evaluation")
            try:
                frozen = [FactQuestion.model_validate(q) for q in saved["fact_questions"] if q.get("file_version_id") == version]
                evaluation = BooleanFactEvaluation.model_validate(raw) if raw else None
            except ValidationError:
                continue
            if evaluation and evaluation.file_version_id != version:
                continue
            shown = [q.model_dump(mode="json") for q in frozen]
            used = [a for a in answers if isinstance(a["value"], bool) and any(_same_fact(a, q) for q in shown)]
            if answers[-1] not in used:
                continue
            values = dict(evaluation.facts) if evaluation else {}
            applied = {a["field"]: a["value"] for a in used if a["field"] in values and values[a["field"]] is None}
            values.update(applied)
            false = {a["field"] for a in used if a["value"] is False and (a["field"] not in values or a["field"] in applied)}
            defects = [q.when_false for q in frozen if q.field in false and q.when_false]
            if evaluation:
                defects.extend(d for field, d in evaluation.when_false.items() if field in false)
            proof = None
            if defects:
                checked = ProofChecker.check_evidence(
                    ClauseProof(outcomes=tuple(Violated(defect=d) for d in dict.fromkeys(defects))),
                    target_version=version,
                    allowed_versions=allowed_versions or {version},
                    rule_text=str(semantic.get("rule_text") or ""),
                )
                proof = checked.proof
                status, message = (proof.status, proof.derive_reason()) if proof else ("ERR", "人工确认后的证明未通过宿主核验。")
            elif evaluation and answers[-1]["field"] in applied:
                status = "NG" if False in values.values() else "PASS" if all(v is True for v in values.values()) else "UNABLE"
                message = f"根据本轮已确认的原件事实复算：{evaluation.description}（{status}）。"
                used = [a for a in used if a["field"] in applied]
            else:
                continue
        else:
            baseline = ClauseProof.model_validate(saved)
            shown = [q.model_dump(mode="json") for q in baseline.fact_questions if q.file_version_id == version]
            used = [answer for answer in answers if isinstance(answer["value"], bool) and any(_same_fact(answer, fact) for fact in shown)]
            if not used:
                continue
            verified = verify_fact_answer_proof(
                baseline,
                {a["field"]: a["value"] for a in used},
                target_version=version,
                allowed_versions=allowed_versions or {version, *(s.file_version_id for s in baseline.cited_sources())},
                rule_text=str(semantic.get("rule_text") or ""),
            )
            proof = verified.proof
            if proof is not None:
                pending = {q.field for q in proof.fact_questions if q.file_version_id == version}
                used = [answer for answer in used if answer["field"] not in pending]
                if answers[-1] not in used:
                    continue
            status, message = (proof.status, proof.derive_reason()) if proof is not None else ("ERR", "人工确认后的证明未通过宿主核验。")
        entry: dict = {
            "item_key": finding["item_key"],
            "status": status,
            "suggestions": message,
            "answer_ids": [answer["operation_id"] for answer in used],
            "confirmed_by": list(dict.fromkeys(answer["answered_by"] for answer in used)),
            "confirmed_at": max(answer["answered_at"] for answer in used),
            "sources": [{key: answer[key] for key in ("file_version_id", "field", "locator", "answered_by", "answered_at", "value")} for answer in used],
        }
        if proof is not None:
            entry["clause_proof"] = proof.model_dump(mode="json")
        results.append(entry)
    return results


def fact_request(payload):
    required = {"operation_id", "expected_revision", "file_version_id", "field", "expected_question_fingerprint", "value"}
    if not isinstance(payload, dict) or set(payload) != required:
        raise ValueError("invalid_fact_answer_request")
    request = deepcopy(payload)
    request["operation_id"], request["file_version_id"] = _uuid(request["operation_id"]), _uuid(request["file_version_id"])
    if type(request["expected_revision"]) is not int or request["expected_revision"] < 0 or not isinstance(request["field"], str) or not 1 <= len(request["field"]) <= 256:
        raise ValueError("invalid_fact_answer_request")
    return request


def answer_question(view, request, *, result_attempt, principal, findings, versions):
    """Validate an explicit question and recompute its proofs without changing the original findings."""
    round_id = view["round_id"]
    if request["expected_revision"] != view["revision"]:
        raise ValueError("fact_revision_conflict")
    question = next((item for item in view["questions"] if item["file_version_id"] == request["file_version_id"] and item["field"] == request["field"]), None)
    if question is None:
        raise ValueError("fact_question_expired")
    if question["answered"]:
        raise ValueError("fact_answer_conflict")
    if question["fingerprint"] != request["expected_question_fingerprint"]:
        raise ValueError("fact_question_changed")
    value = request["value"]
    if value is not None and (
        (question["answer_type"] == "boolean" and type(value) is not bool) or (question["answer_type"] == "text" and (not isinstance(value, str) or not value.strip() or len(value) > 2000))
    ):
        raise ValueError("invalid_fact_answer_request")
    answer = {key: question[key] for key in _ANSWER_FIELDS}
    answer.update(
        operation_id=request["operation_id"], round_id=round_id, result_attempt=result_attempt, value=value, answered_by=principal.user_id, answered_at=datetime.now(timezone.utc).isoformat()
    )
    results = _recompute(findings, question, [*view["answers"], answer], allowed_versions=versions)
    return {"operation_id": request["operation_id"], "round_id": round_id, "revision": view["revision"] + 1, "answer": answer, "results": results, "model_calls": 0}


def apply_answer(store, principal, round_id, payload):
    round_id = _uuid(round_id)
    request = fact_request(payload)
    with store._conn() as conn, conn.transaction():
        _authorize(store, conn, principal, round_id, write=True)
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("fact-answer:" + request["operation_id"],))
        # One revision boundary for answers and all affected results. No Worker,
        # queue, usage-event, new Round, rule appendix or model call is involved.
        row = conn.execute("SELECT execution,result_attempt,signed_at FROM product.audit_rounds WHERE id=%s FOR UPDATE", (round_id,)).fetchone()
        old = conn.execute("SELECT request,receipt,answered_by,round_id FROM product.original_fact_answers WHERE operation_id=%s", (request["operation_id"],)).fetchone()
        if old:
            if old[0] != request or str(old[2]) != principal.user_id or str(old[3]) != round_id:
                raise ValueError("idempotency_conflict")
            return old[1]
        if not row or row[0] != "completed":
            raise ValueError("fact_answers_requires_completed")
        # A signed round's facts stand as signed (#357): its signer withdraws the signoff first.
        if row[2] is not None:
            raise ValueError("round_signed")
        view = _view(conn, round_id)
        versions = {str(item[0]) for item in conn.execute("SELECT file_version_id FROM product.round_inputs WHERE round_id=%s", (round_id,)).fetchall()}
        receipt = answer_question(view, request, result_attempt=row[1], principal=principal, findings=_machine(conn, round_id), versions=versions)
        conn.execute(
            """INSERT INTO product.original_fact_answers(operation_id,tenant_id,round_id,file_version_id,field,revision,request,answer,receipt,answered_by)
                        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                request["operation_id"],
                principal.tenant_id,
                round_id,
                request["file_version_id"],
                request["field"],
                receipt["revision"],
                Jsonb(request),
                Jsonb(receipt["answer"]),
                Jsonb(receipt),
                principal.user_id,
            ),
        )
        return receipt


def export_answers(store, principal, round_id):
    round_id = _uuid(round_id)
    with store._conn() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        _authorize(store, conn, principal, round_id)
        view = _view(conn, round_id)
        # The report names files and answering members as the user knows them, never by identifier.
        names = conn.execute("SELECT i.file_version_id, f.original_filename FROM product.round_inputs i JOIN product.file_versions f ON f.id = i.file_version_id WHERE i.round_id=%s", (round_id,))
        originals = {str(row[0]): row[1] for row in names.fetchall()}
        answerers = {user: store._display_name(conn, principal.tenant_id, user) for user in {answer["answered_by"] for answer in view["answers"]}}
        return {"schema": "original-fact-confirmations-v1", "training_eligible": False, "machine_findings": _machine(conn, round_id), "originals": originals, "answerers": answerers, **view}
