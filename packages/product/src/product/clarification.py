"""Clarifying one version of a customer's rulebook, as a state machine. No I/O happens here.

    apply(state, event)            -> state   what a prepared piece of work changes
    issues(task_id, state, facts)  -> issues  what is open, each with the only actions it accepts
    project(task_id, state, facts) -> view    what a client sees: the phase, progress, issues and the next action

The loop: review every clause of the current revision; put the questions found before the customer; turn their answers
into clearer wording; confirm that as the next revision; repeat until nothing is open. A card stays before the customer
across revisions until it is answered or withdrawn on a recorded decision (#375); a card whose clause was reworded is
checked again first. `state` holds only what people prepared here and nobody else owns yet (reviews, proposed wording,
withdrawals waiting for confirmation). Everything confirmed is read from its owner as `facts`: the revisions, the
questionnaires and their answers. So the task never runs ahead of what was approved, and a new answer or a new revision
shows by itself.

Clauses do not depend on each other: each ends reviewed or as an issue, and one rejected review holds back no other
clause. Rounds do depend on each other: the next revision starts from the confirmed one before it.
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from copy import deepcopy
from functools import cache
from pathlib import Path
from typing import Any

from product import rulebooks
from product.workflow import Rejected, _act, _issue

NAMESPACE = uuid.UUID("5d0c6f0e-3b0a-4d55-9a0e-6c6d2f1f0a11")
REVIEW_SCHEMA = "clause-check-review-v1"
WAIT_FOR_ANSWERS_MS = 3_600_000


def task_id_for(tenant_id: str, customer: str, version: str) -> str:
    """One clarification per enterprise, customer and version: whoever opens it finds the same task."""
    return str(uuid.uuid5(NAMESPACE, f"{tenant_id}:{customer}:{version}"))


def new_state(customer: str, version: str) -> dict:
    return {
        "kind": "clarification",
        "source": {"kind": "rulebook", "token": f"rulebook:{customer}:{version}"},
        "customer": customer,
        "version": version,
        "draft": None,  # the clauses of a version that has no revision yet
        "reviews": {},  # clause -> {digest, revision, review, findings, by}
        "added": {},  # clause -> [{digest, revision, finding, reason, by}]: a finding added to a frozen revision's review
        "settled": {},  # card key -> {how, by, ...}: an answered card that has been dealt with
        "follow_ups": {},  # card key -> card: a further question on an answered card
        "proposals": {},  # clause -> {revision, digest, text, kind, note, sources, by}
        "rechecked": {},  # card key -> {texts, reason, by}: a card on reworded clauses that still stands on these texts
        "withdrawals": {},  # card key -> {reason, by}: a sent card to withdraw in the next confirmation
        "decisions": {},  # request_id -> [issue_id, action_id]
    }


# ---- events ------------------------------------------------------------------------------------------


def apply(state: dict, event: dict) -> dict:
    state = deepcopy(state)
    kind = event["type"]
    if kind == "drafted":
        state["draft"] = {"documents": event["documents"], "by": event["by"]}
    elif kind == "reviewed":
        state["reviews"][event["clause"]] = {key: event[key] for key in ("digest", "revision", "review", "findings", "by")}
    elif kind == "finding_added":
        state.setdefault("added", {}).setdefault(event["clause"], []).append({key: event[key] for key in ("digest", "revision", "finding", "reason", "by")})
    elif kind == "proposed":
        state["proposals"][event["clause"]] = {key: event[key] for key in ("revision", "digest", "text", "kind", "note", "sources", "by")}
        for key in event["cards"]:
            state["settled"][key] = {"how": "proposed", "by": event["by"]}
    elif kind == "kept":
        state["proposals"].pop(event["clause"], None)
        for key in event["cards"]:
            state["settled"][key] = {"how": "kept", "reason": event["reason"], "by": event["by"]}
    elif kind == "asked_further":
        state["follow_ups"][event["card"]["key"]] = event["card"]
        state["settled"][event["card"]["follows"]] = {"how": "asked_further", "by": event["by"]}
    elif kind == "card_kept":
        state.setdefault("rechecked", {})[event["card"]] = {key: event[key] for key in ("texts", "reason", "by")}
    elif kind == "card_withdrawn":
        state.setdefault("withdrawals", {})[event["card"]] = {key: event[key] for key in ("reason", "by")}
    else:
        raise Rejected("unknown_event")
    if event.get("request_id"):
        state["decisions"][event["request_id"]] = [event["issue_id"], event["action_id"]]
    return state


# A submitted review is checked, and its findings become cards, by the audit-context skill's clause-check scripts: never a
# second copy of their rules. `clause-check` is a link to those scripts: an installed wheel carries the files, the
# editable image follows the link.
SCRIPTS = Path(__file__).with_name("clause-check")


@cache
def _script(name: str):
    """One of the skill's scripts as a module; `questionnaire` imports `check` by its plain name, so check loads first."""
    if name != "check":
        _script("check")
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("clause_check_unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


def _check_review():
    return _script("check").check_review


class Invalid(Rejected):
    """Prepared work that cannot be taken as it is; `problems` says everything wrong with it at once."""

    def __init__(self, code: str, problems: list[str]):
        super().__init__(code)
        self.problems = problems


CONFIRM = {"confirm_plan"}
PREPARE = {"submit_clauses", "submit_review", "propose_text", "keep_text", "ask_further", "add_finding", "keep_card", "withdraw_card"}


def _words(value: Any, limit: int) -> str:
    if not isinstance(value, str) or not 0 < len(value.strip()) <= limit:
        raise Invalid("invalid_input", ["缺少文字，或文字太长"])
    return value.strip()


def decide(state: dict, facts: dict, issue: dict, action_id: str, value: Any, by: str) -> dict:
    """The event a prepare action stands for, or why its input cannot be taken. Nothing is confirmed by it."""
    value = value if isinstance(value, dict) else {}
    revision = current(state, facts)
    if action_id == "submit_clauses":
        documents = value.get("documents")
        problems = rulebooks.revision_problems(documents, {}, None)
        if problems:
            raise Invalid("clauses_rejected", problems)
        return {
            "type": "drafted",
            "documents": [{"key": d["key"], "title": d["title"].strip(), "clauses": [{"id": c["id"], "category": c["category"], "text": c["text"]} for c in d["clauses"]]} for d in documents],
            "by": by,
        }
    if action_id == "submit_review":
        # Reviews are prepared on the wording the next confirmation freezes, before it is frozen (#351).
        goal = target(state, facts)
        assert goal is not None
        clause = next(row for row in clauses(goal) if row["id"] == issue["subject"]["key"])
        review = {**value, "schema": value.get("schema", REVIEW_SCHEMA)}
        errors, findings = _check_review()(Path("."), review, {"id": clause["id"], "text": clause["text"]})
        if errors:
            raise Invalid("review_rejected", errors)
        return {"type": "reviewed", "clause": clause["id"], "digest": clause["digest"], "revision": goal["revision"], "review": review, "findings": findings, "by": by}
    if action_id == "add_finding":
        return _added_finding(state, facts, value, by)
    if action_id in {"keep_card", "withdraw_card"}:
        return _card_decision(state, facts, issue, action_id, value, by)
    assert revision is not None
    key = issue["subject"]["key"] if issue["subject"]["kind"] == "clause" else value.get("clause")
    found = [row for row in clauses(revision) if row["id"] == key]
    if not found:
        raise Invalid("proposal_rejected", ["clause 要是当前修订里的一条条款"])
    clause = found[0]
    answered = {card["key"]: card for card in _standing(state, facts, revision)["answered"] if card["items"][0].split("#", 1)[0] == clause["id"]}
    if action_id == "keep_text":
        return {"type": "kept", "clause": clause["id"], "cards": sorted(answered), "reason": _words(value.get("reason"), 2000), "by": by}
    if action_id == "propose_text":
        cited, rulings = value.get("cards") or [], value.get("rulings") or []
        text, kind = _words(value.get("text"), rulebooks.MAX_CLAUSE), value.get("kind")
        problems = []
        if not isinstance(cited, list) or not set(cited) <= set(answered):
            problems.append("cards 只能列出这条条款已答复的卡片")
        if not isinstance(rulings, list) or not all(isinstance(r, str) and 0 < len(r.strip()) <= 2000 for r in rulings):
            problems.append("rulings 的每一项要是一段平台裁定的原文")
        elif not cited and not rulings:
            problems.append("新写法要有依据：已答复的卡片，或平台裁定的原文")
        if kind not in {"same", "changed"}:
            problems.append("kind 只能是 same 或 changed")
        if text == clause["text"]:
            problems.append("新写法与原文相同；不需要改时用 keep_text")
        if problems:
            raise Invalid("proposal_rejected", problems)
        sources = [{"question_key": answered[key]["asked_as"], "answerers": sorted({answer["answerer"] for answer in answered[key]["answers"]})} for key in sorted(set(cited))]
        sources += [{"ruling": ruling.strip()} for ruling in rulings]
        return {
            "type": "proposed",
            "clause": clause["id"],
            "revision": revision["revision"],
            "digest": clause["digest"],
            "text": text,
            "kind": kind,
            "note": _words(value.get("note"), 2000),
            "sources": sources,
            "cards": sorted(answered),
            "by": by,
        }
    if action_id == "ask_further":
        follows = value.get("follows")
        if follows not in answered:
            raise Invalid("follow_up_rejected", ["follows 要是这条条款一张已答复的卡片"])
        number = 1 + sum(1 for key in state["follow_ups"] if key.startswith(follows + ".f"))
        options = value.get("options") or []
        if not isinstance(options, list) or not all(isinstance(option, dict) and isinstance(option.get("label"), str) and option["label"].strip() for option in options):
            raise Invalid("follow_up_rejected", ["options 的每一项要有 label"])
        key = f"{follows}.f{number}"
        card = {
            "key": key,
            "group": "clause",
            "clauses": answered[follows]["clauses"],
            "question": _words(value.get("question"), 1000),
            "why": _words(value.get("why"), 4000),
            "options": [{**lettered, "detail": str(option.get("detail") or "")} for lettered, option in zip(_script("questionnaire").lettered([o["label"].strip() for o in options]), options)],
            "expect": "" if options else "请给出明确的标准、数值，或是与否。",
            "sources": answered[follows].get("sources", []),
            "items": [key],
            "follows": follows,
        }
        return {"type": "asked_further", "card": card, "by": by}
    raise Rejected("action_not_allowed")


def _added_finding(state: dict, facts: dict, value: dict, by: str) -> dict:
    """One more finding on a clause of the frozen revision being asked, checked as part of the clause's review: its quotes
    from the frozen text, its ID new to the review. The review as submitted stays as it was."""
    goal = target(state, facts)
    if goal is None or not goal["frozen"] or goal["clarified"]:
        raise Invalid("finding_rejected", ["只能给已冻结、还没澄清的修订补发现"])
    found = [row for row in clauses(goal) if row["id"] == value.get("clause")]
    review = reviewed(state, found[0]) if found else None
    if review is None:
        raise Invalid("finding_rejected", ["clause 要是这一修订里已经审查过的一条条款"])
    clause, finding = found[0], value.get("finding")
    if not isinstance(finding, dict):
        raise Invalid("finding_rejected", ["finding 要是一条条款检查的发现"])
    earlier = [row["finding"] for row in _added(state, clause)]
    known = {str(item.get("id")) for item in review["review"].get("findings", [])} | {row["id"].split("#", 1)[1] for row in earlier}
    if str(finding.get("id")) in known:
        raise Invalid("finding_rejected", [f"发现编号 {finding.get('id')} 在这条条款的审查里已经用过"])
    combined = {**review["review"], "findings": [*review["review"].get("findings", []), finding]}
    errors, findings = _check_review()(Path("."), combined, {"id": clause["id"], "text": clause["text"]})
    if errors:
        raise Invalid("finding_rejected", errors)
    return {"type": "finding_added", "clause": clause["id"], "digest": clause["digest"], "revision": goal["revision"], "finding": findings[-1], "reason": _words(value.get("reason"), 2000), "by": by}


def _added(state: dict, clause: dict) -> list[dict]:
    """The findings added to this clause's review, on its wording as it reads now."""
    return [row for row in state.get("added", {}).get(clause["id"], []) if row["digest"] == clause["digest"]]


def _card_decision(state: dict, facts: dict, issue: dict, action_id: str, value: dict, by: str) -> dict:
    """A card on reworded clauses kept as still standing on the new wording, or a sent, unanswered card withdrawn on a
    recorded decision (#375). Withdrawing takes effect only in the next confirmation."""
    revision = current(state, facts)
    assert revision is not None
    rechecking = issue["code"] == "CARD_RECHECK"
    key = str(issue["subject"]["key"] if rechecking else value.get("card") or "")
    reason = _words(value.get("reason"), 2000)
    if action_id == "keep_card":
        if not rechecking:
            raise Rejected("action_not_allowed")
        return {"type": "card_kept", "card": key, "texts": _texts(sent_cards(facts)[key]["card"], revision), "reason": reason, "by": by}
    if key not in withdrawable(state, facts):
        raise Invalid("withdrawal_rejected", ["card 要是已发给客户、还没有答复、也没有结掉的一张卡片"])
    return {"type": "card_withdrawn", "card": key, "reason": reason, "by": by}


# ---- what the facts say ------------------------------------------------------------------------------


def current(state: dict, facts: dict) -> dict | None:
    """The revision being clarified: the latest one of the task's version."""
    return facts.get("revision")


def clauses(revision: dict) -> list[dict]:
    return [{**clause, "document": document["title"]} for document in revision["documents"] for clause in document["clauses"]]


def reviewed(state: dict, clause: dict) -> dict | None:
    """The review of this clause as it reads now; a review of earlier wording no longer counts."""
    review = state["reviews"].get(clause["id"])
    return review if review and review["digest"] == clause["digest"] else None


def _card(clause: dict, revision: int, finding: dict) -> dict:
    """A finding as the question card the customer answers: the same card the offline questionnaire build makes."""
    questionnaire = _script("questionnaire")
    return questionnaire.clause_card(finding, questionnaire.clause_name(clause["document"], clause["id"]), clause["text"], revision)


def candidate_cards(state: dict, revision: dict) -> list[dict]:
    """Every question the valid reviews raise on the current wording, and the further questions asked on answers."""
    cards = []
    for clause in clauses(revision):
        review = reviewed(state, clause)
        if review is not None:
            cards += [_card(clause, review["revision"], finding) for finding in review["findings"]]
            cards += [_card(clause, row["revision"], row["finding"]) for row in _added(state, clause)]
    by_clause = {clause["id"] for clause in clauses(revision)}
    cards += [card for card in state["follow_ups"].values() if card["items"][0].split("#", 1)[0] in by_clause]
    return cards


def asked(facts: dict) -> dict[str, dict]:
    """Each question put before the customer on this version, as last asked, by the finding it asks about: its
    questionnaire's revision, whether that questionnaire is closed, and every answerer's answer. A clause card asks
    about its own finding; a common card asks one question about several clauses' findings, so each of them is asked
    by it. A card about no finding (one on the general notes) is answered on the rules page and decides no clause."""
    return {item: row for row in sorted(facts.get("cards", []), key=lambda row: row["revision"]) for item in row["card"].get("items") or []}


def sent_cards(facts: dict) -> dict[str, dict]:
    """Each card put before the customer on this version, as last sent, by its key."""
    return {row["card"]["key"]: row for row in sorted(facts.get("cards", []), key=lambda row: row["revision"])}


def _open(row: dict) -> bool:
    """Still before the customer and unanswered: its questionnaire open, the card not withdrawn."""
    return not row["answers"] and not row.get("withdrawn") and not row["closed"]


def _card_clauses(card: dict) -> list[str]:
    return sorted({item.split("#", 1)[0] for item in card.get("items") or []})


def _texts(card: dict, revision: dict) -> dict[str, str]:
    """The wording, as it reads now, of the clauses a card asks about."""
    rows = rulebooks.clauses_of(revision["documents"])
    return {clause: rows[clause]["text"] for clause in _card_clauses(card) if clause in rows}


def _reworded(card: dict, revision: dict) -> bool:
    """A clause the card asks about reads differently now than the wording the card quotes."""
    asked_on = {source["text"] for source in card.get("sources") or [] if source.get("text")}
    return bool(asked_on) and any(text not in asked_on for text in _texts(card, revision).values())


def kept_cards(state: dict, facts: dict, revision: dict) -> list[dict]:
    """Cards on reworded clauses, checked again and kept, on the clauses as they read now."""
    sent = sent_cards(facts)
    return [sent[key]["card"] for key, row in state.get("rechecked", {}).items() if key in sent and row["texts"] == _texts(sent[key]["card"], revision)]


def rechecks(state: dict, facts: dict, revision: dict) -> list[dict]:
    """Sent cards on reworded clauses still before the customer, not checked again on this wording: each either still
    stands (kept, its key unchanged) or is answered by the new wording (withdrawn)."""
    skip = {card["key"] for card in candidate_cards(state, revision)} | {card["key"] for card in kept_cards(state, facts, revision)}
    sent = sent_cards(facts)
    skip |= {key for key in state.get("withdrawals", {}) if key in sent and _open(sent[key])} | set(state["settled"])
    return [row for key, row in sent.items() if key not in skip and not row.get("withdrawn") and not row["closed"] and _reworded(row["card"], revision)]


def withdrawable(state: dict, facts: dict) -> list[str]:
    """Sent cards a recorded decision can still withdraw: unanswered, before the customer, not already to be withdrawn."""
    return [key for key, row in sent_cards(facts).items() if _open(row) and key not in state.get("withdrawals", {})]


def _standing(state: dict, facts: dict, revision: dict) -> dict[str, list[dict]]:
    """The cards by where they stand: to send, waiting for an answer, answered and still to deal with, done. The cards are
    the candidates of the current reviews and the cards kept on reworded clauses; a card waits until it is answered or
    withdrawn, whichever revision asked it (#375)."""
    by_item, by_key = asked(facts), sent_cards(facts)
    pending = state.get("withdrawals", {})
    out: dict[str, list[dict]] = {"unsent": [], "waiting": [], "answered": [], "settled": []}
    candidates = candidate_cards(state, revision)
    known = {card["key"] for card in candidates}
    rows = [(card, by_item.get(card["key"])) for card in candidates]
    rows += [(card, by_key.get(card["key"])) for card in kept_cards(state, facts, revision) if card["key"] not in known]
    for card, row in rows:
        if card["key"] in state["settled"] or row is not None and (row.get("withdrawn") or row["card"]["key"] in pending and not row["answers"]):
            out["settled"].append(card)
        elif row is None or (not row["answers"] and row["closed"]):
            out["unsent"].append(card)  # never asked, or asked on a questionnaire closed before it was answered
        elif not row["answers"]:
            out["waiting"].append(card)
        else:
            # `asked_as`: the card the customer answered, which a common card's findings share.
            out["answered"].append({**card, "answers": row["answers"], "asked_as": row["card"]["key"]})
    return out


def proposals(state: dict, revision: dict) -> dict[str, dict]:
    """Proposed wording for the current revision's clauses as they read now."""
    digests = {clause["id"]: clause["digest"] for clause in clauses(revision)}
    return {clause: row for clause, row in state["proposals"].items() if row["revision"] == revision["revision"] and digests.get(clause) == row["digest"]}


def next_revision(state: dict, revision: dict) -> dict:
    """The request that writes the next revision: the current clauses with the proposed wording in place."""
    changed = proposals(state, revision)
    documents = [
        {
            "key": document["key"],
            "title": document["title"],
            "clauses": [{"id": c["id"], "category": c["category"], "text": changed[c["id"]]["text"] if c["id"] in changed else c["text"]} for c in document["clauses"]],
        }
        for document in revision["documents"]
    ]
    changes = {clause: {"kind": row["kind"], "note": row["note"], "sources": row["sources"]} for clause, row in changed.items()}
    return {
        "version": revision["version"],
        "revision": revision["revision"] + 1,
        "base": {"version": revision["version"], "revision": revision["revision"]},
        "documents": documents,
        "changes": changes,
        "origin": "clarification",
    }


def _as_revision(version: str, number: int, documents: list[dict], changes: dict | None = None) -> dict:
    """Clauses not frozen yet, shaped as the revision they will become."""
    rows = [
        {
            "key": document["key"],
            "title": document["title"],
            "clauses": [{**clause, "digest": rulebooks.clause_digest(clause["text"]), "change": (changes or {}).get(clause["id"])} for clause in document["clauses"]],
        }
        for document in documents
    ]
    return {"version": version, "revision": number, "clarified": False, "frozen": False, "documents": rows}


def _open_answers(state: dict, facts: dict, revision: dict) -> dict[str, list[dict]]:
    """Answered cards still to deal with, by clause: they decide the next wording, so they come before anything else."""
    by_clause: dict[str, list[dict]] = {}
    for card in _standing(state, facts, revision)["answered"]:
        by_clause.setdefault(card["items"][0].split("#", 1)[0], []).append(card)
    return by_clause


def target(state: dict, facts: dict) -> dict | None:
    """What the next confirmation freezes or acts on: the submitted draft as revision 0, the current revision with its
    proposed wording as the next one, or the current revision itself. Reviews are prepared on it."""
    revision = current(state, facts)
    if revision is None:
        return None if state["draft"] is None else _as_revision(state["version"], 0, state["draft"]["documents"])
    if proposals(state, revision) and not _open_answers(state, facts, revision):
        body = next_revision(state, revision)
        return _as_revision(body["version"], body["revision"], body["documents"], body["changes"])
    return {**revision, "frozen": True}


def plan(state: dict, facts: dict) -> list[dict]:
    """The steps from what is confirmed now up to the next point only the customer can move (#351), in the order they
    take effect. Each says what it writes, whether the customer sees it, and which steps it needs first."""
    goal = target(state, facts)
    if goal is None or any(reviewed(state, clause) is None for clause in clauses(goal)) and not goal["clarified"]:
        return []
    steps: list[dict] = []
    version, number = goal["version"], goal["revision"]
    if not goal["frozen"]:
        revision = current(state, facts)
        body = (
            {"version": version, "revision": 0, "base": None, "documents": state["draft"]["documents"], "changes": {}, "origin": "clarification"}
            if revision is None
            else next_revision(state, revision)
        )
        steps.append({"id": "revision", "external": False, "depends_on": [], "body": body})
    first = ["revision"] if steps else []
    sent = sent_cards(facts)
    withdrawing = sorted(key for key in state.get("withdrawals", {}) if key in sent and _open(sent[key]))
    if withdrawing:
        cards = [{"key": key, "reason": state["withdrawals"][key]["reason"]} for key in withdrawing]
        steps.append({"id": "withdraw", "external": True, "depends_on": [], "body": {"version": version, "cards": cards}})
    standing = _standing(state, facts, goal)
    still_open = [key for key, row in sent.items() if _open(row) and key not in withdrawing]
    now = current(state, facts)
    still_open += [row["card"]["key"] for row in rechecks(state, facts, now)] if now is not None else []
    if standing["unsent"]:
        body = {"customer_id": state["customer"], "rulebook": {"version": version, "revision": number}, "cards": standing["unsent"]}
        steps.append({"id": "cards", "external": True, "depends_on": first, "body": body})
    elif not goal["clarified"] and not standing["waiting"] and not still_open:
        needs = first + (["withdraw"] if withdrawing else [])
        steps.append({"id": "clarified", "external": False, "depends_on": needs, "body": {"version": version, "revision": number}})
    return steps


STEP_NAMES = {"revision": "冻结修订", "withdraw": "结掉卡片", "cards": "发问题卡片给客户", "clarified": "标记已澄清"}


# ---- issues ------------------------------------------------------------------------------------------

REVIEW_INPUT = {
    "type": "object",
    "description": "A clause-check-review-v1 record for this one clause, without `source` (PPAP binds it to the clause shown). "
    "requirements: every requirement of the text, each {quote, role, scope, meaning} with quote verbatim from the clause. "
    "findings: [] when nothing is unclear; otherwise each {id, kind: ambiguity|undefined|gap|conflict, quotes, title, question, example, challenge} "
    "and, for an ambiguity, readings: [{label, meaning, basis, verdict: 通过|不通过|原文未定}] whose verdicts differ on the example.",
    "required": ["schema", "requirements", "findings"],
}
PROPOSAL_INPUT: dict[str, Any] = {
    "type": "object",
    "description": "The clause's new wording and what it rests on.",
    "properties": {
        "text": {"type": "string", "description": "The whole clause as it should read."},
        "kind": {"enum": ["same", "changed"], "description": "same: the verdict on no document changes; changed: it does."},
        "note": {"type": "string", "description": "What changed, in one or two sentences."},
        "cards": {"type": "array", "items": {"type": "string"}, "description": "Keys of this clause's answered cards the wording rests on."},
        "rulings": {"type": "array", "items": {"type": "string"}, "description": "Platform rulings the wording rests on, each in its original words."},
    },
    "required": ["text", "kind", "note"],
}
# A clause reworded on a platform ruling rather than on an answer: which clause it is, and at least one ruling.
REWORD_INPUT = {
    **PROPOSAL_INPUT,
    "description": "A clause's new wording resting on platform rulings already confirmed, not on a customer's answer.",
    "properties": {"clause": {"type": "string", "description": "The clause, e.g. MSA:1."}, **PROPOSAL_INPUT["properties"]},
    "required": ["clause", "text", "kind", "note", "rulings"],
}
ADD_FINDING_INPUT = {
    "type": "object",
    "description": "One more finding on a clause already reviewed on the frozen revision being asked, as a clause-check finding "
    "{id, kind: ambiguity|undefined|gap|conflict, quotes, title, question, example, challenge, readings}; its quotes are verbatim "
    "from that revision's text and its id is new to the clause's review. It becomes a card the next confirmation sends.",
    "properties": {
        "clause": {"type": "string", "description": "The clause, e.g. SCL:3."},
        "finding": {"type": "object", "description": "The finding, in the same form as in submit_review."},
        "reason": {"type": "string", "description": "Why it is added now, in one or two sentences."},
    },
    "required": ["clause", "finding", "reason"],
}
KEEP_INPUT = {"type": "object", "properties": {"reason": {"type": "string", "description": "Why the answers need no change to the clause."}}, "required": ["reason"]}
FOLLOW_UP_INPUT = {
    "type": "object",
    "description": "A further question on one answered card whose answers left something open.",
    "properties": {
        "follows": {"type": "string", "description": "The answered card's key."},
        "question": {"type": "string"},
        "why": {"type": "string", "description": "What the answers left open, with a concrete case."},
        "options": {"type": "array", "items": {"type": "object", "properties": {"label": {"type": "string"}, "detail": {"type": "string"}}, "required": ["label"]}},
    },
    "required": ["follows", "question", "why"],
}
KEEP_CARD_INPUT = {"type": "object", "properties": {"reason": {"type": "string", "description": "Why the new wording still leaves the card's question open."}}, "required": ["reason"]}
RECHECK_WITHDRAW_INPUT = {
    "type": "object",
    "properties": {"reason": {"type": "string", "description": "Which words of the new wording answer the card's question."}},
    "required": ["reason"],
}
WITHDRAW_INPUT = {
    "type": "object",
    "description": "Withdraw one card already before the customer and not answered, because a recorded decision settles what it asks "
    "(docs/rules.md「规则主线」). It leaves the questionnaire in the next confirmation; answers already given stay.",
    "properties": {
        "card": {"type": "string", "description": "The card's key, e.g. CP:13#r6.1."},
        "reason": {"type": "string", "description": "The decision in its own words, with who decided and when."},
    },
    "required": ["card", "reason"],
}
PLAN_INPUT = {
    "type": "object",
    "description": "Which steps of the plan take effect now, as the platform operator chose. Without steps, every step does; "
    "a step needs the steps it depends on. The rest stay for the next plan, with the reason.",
    "properties": {
        "steps": {"type": "array", "items": {"type": "string", "enum": sorted(STEP_NAMES)}},
        "reason": {"type": "string", "description": "Why the unchosen steps wait, in the operator's words."},
    },
}
DRAFT_INPUT = {
    "type": "object",
    "description": "The customer's rules split into clauses, by document type, exactly as the customer wrote them.",
    "properties": {
        "documents": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "description": "The document type's abbreviation in the customer's rulebook, e.g. CP."},
                    "title": {"type": "string"},
                    "clauses": {
                        "type": "array",
                        "items": {"type": "object", "properties": {"id": {"type": "string", "description": "<key>:<number>"}, "category": {"type": "string"}, "text": {"type": "string"}}},
                    },
                },
            },
        }
    },
    "required": ["documents"],
}


def _differ(answers: list[dict]) -> bool:
    return len({(answer.get("choice"), answer.get("text")) for answer in answers}) > 1


def issues(task_id: str, state: dict, facts: dict) -> list[dict]:
    """What is open; and, when only a confirmation or the customer's answers wait, the reword a platform ruling grounds, a
    finding added to the frozen revision, and a card withdrawn on a recorded decision. They are not blocking and move no
    phase: they are there for whoever prepares the next confirmation, one at a time."""
    found = _issues(task_id, state, facts)
    revision = current(state, facts)
    roles = facts.get("roles") or {}
    if revision is not None and not revision["clarified"] and roles.get("prepare") and all(issue["code"] in {"PLAN_READY"} for issue in found):
        found.append(
            _issue(
                task_id,
                "CLAUSE_REWORD",
                "review",
                "info",
                "revise",
                "可以按平台已确认的裁定改写条款的写法。",
                "把条款依赖、但原文没有写进去的口径写进条文；依据写平台裁定的原文。改写后的条款要重新审查。",
                [_act("propose_text", "按平台裁定改写一条", input_schema=REWORD_INPUT)],
            )
        )
    goal = target(state, facts)
    if goal is not None and goal["frozen"] and not goal["clarified"] and roles.get("prepare") and all(issue["code"] in {"PLAN_READY", "CLAUSE_REWORD"} for issue in found):
        found.append(
            _issue(
                task_id,
                "CLAUSE_FINDING",
                "review",
                "info",
                "review",
                f"可以给 {goal['version']} 修订 {goal['revision']} 已审查的条款补一条发现。",
                "补的发现和审查记录一样校验：引用逐字出自这一修订的条文。它成为一张待发卡片，在下一次确认里由平台负责人勾选发出。",
                [_act("add_finding", "给一条条款补一条发现", input_schema=ADD_FINDING_INPUT)],
            )
        )
    open_cards = withdrawable(state, facts) if revision is not None else []
    if open_cards and roles.get("prepare") and all(issue["code"] in {"PLAN_READY", "CLAUSE_REWORD", "CLAUSE_FINDING"} for issue in found):
        found.append(
            _issue(
                task_id,
                "CARD_WITHDRAW",
                "review",
                "info",
                "revise",
                f"可以结掉已发出、还没答复的卡片（{len(open_cards)} 张）。",
                "卡片问的事，规则主线已有决定能回答时，写明决定原话结掉；它在下一次确认里由平台负责人勾选后从客户问卷撤下，已有答复不受影响。",
                [_act("withdraw_card", "用一条决定结掉一张卡片", input_schema=WITHDRAW_INPUT)],
            )
        )
    return found


def _issues(task_id: str, state: dict, facts: dict) -> list[dict]:
    """What is open, prepared work first. Everything that needs no person is prepared on the target before one
    confirmation covers it all (#351): reviews, and the cards whose clauses were reworded checked again (#375)."""
    roles = facts.get("roles") or {}
    prepare, confirm = bool(roles.get("prepare")), bool(roles.get("confirm"))
    found: list[dict] = []

    def add(code, category, severity, stage, message, impact, actions, *, clause: dict | None = None, key: str = ""):
        subject = {"kind": "clause", "key": clause["id"], "document": clause["document"]} if clause else None
        found.append(_issue(task_id, code, category, severity, stage, message, impact, actions, subject=subject, key=key or (clause["id"] if clause else "")))

    revision = current(state, facts)
    if revision is None and state["draft"] is None:
        add(
            "CLAUSES_REQUIRED",
            "missing_evidence",
            "blocking",
            "import",
            f"{state['version']} 还没有条款。",
            "按客户原件逐条拆好提交后，才能开始审查。",
            [_act("submit_clauses", "提交拆好的条款", input_schema=DRAFT_INPUT)] if prepare else [],
        )
        return found
    # Before revision 0 the draft can still be submitted again; what was prepared on unchanged clauses stays.
    redraft = [_act("submit_clauses", "重新提交条款", input_schema=DRAFT_INPUT)] if revision is None and prepare else []

    if revision is not None:
        for clause in clauses(revision):
            cards = _open_answers(state, facts, revision).get(clause["id"])
            if not cards:
                continue
            split = sum(1 for card in cards if _differ(card["answers"]))
            actions = [
                _act("propose_text", "按答复改写这条", input_schema=PROPOSAL_INPUT),
                _act("keep_text", "答复不需要改这条", input_schema=KEEP_INPUT),
                _act("ask_further", "答复没说清，追问", input_schema=FOLLOW_UP_INPUT),
            ]
            add(
                "CLAUSE_ANSWERED",
                "review",
                "blocking",
                "revise",
                f"{clause['document']} {clause['id']} 有 {len(cards)} 张卡片已答复" + (f"，其中 {split} 张的答复不一致" if split else "") + "。",
                "按答复改写条款、说明不需要改，或追问。答复不一致时由平台负责人取舍。",
                actions if prepare else [],
                clause=clause,
            )
        # A questionnaire loaded offline was answered before this task reviewed every clause of the revision. The rest are
        # reviewed alongside the answers, on this revision, so their findings keep the keys the questionnaire asked under.
        if found and all(reviewed(state, clause) is not None for clause in clauses(revision)):
            return found

    goal = target(state, facts)
    assert goal is not None
    rows = clauses(goal)
    name = f"{goal['version']} 修订 {goal['revision']}"
    if not goal["clarified"]:
        for clause in rows:
            if reviewed(state, clause) is None:
                add(
                    "CLAUSE_REVIEW",
                    "review",
                    "blocking",
                    "review",
                    f"{clause['document']} {clause['id']} 还没有审查。",
                    "按 clause-check 审查这条原文：没有问题也要提交，记为已审。" + ("" if goal["frozen"] else f"审查的是将成为 {name} 的写法。"),
                    ([_act("submit_review", "提交这条的审查记录", input_schema=REVIEW_INPUT)] if prepare else []) + redraft,
                    clause=clause,
                )
        if found:
            return found
    if revision is not None:
        for row in rechecks(state, facts, revision):
            card, unanswered = row["card"], not row["answers"]
            actions = [_act("keep_card", "新写法仍有这个问题，留着", input_schema=KEEP_CARD_INPUT)]
            actions += [_act("withdraw_card", "新写法已经回答了，结掉", input_schema=RECHECK_WITHDRAW_INPUT)] if unanswered else []
            found.append(
                _issue(
                    task_id,
                    "CARD_RECHECK",
                    "review",
                    "blocking",
                    "review",
                    f"卡片 {card['key']} 问的是 {'、'.join(_card_clauses(card))} 改写前的写法" + ("，客户还没答。" if unanswered else "，客户已经答了。"),
                    "新写法仍有这个问题就留着：编号不变，客户接着答。新写法已经回答了就结掉，写明是哪句回答的。",
                    actions if prepare else [],
                    subject={"kind": "card", "key": card["key"]},
                    key=card["key"],
                )
            )
        if found:
            return found
    steps = plan(state, facts)
    if steps:
        add(
            "PLAN_READY",
            "review",
            "blocking",
            "confirm",
            "可以一次确认：" + "、".join(STEP_NAMES[step["id"]] for step in steps) + f"（{name}）。",
            "平台负责人确认后，选中的步骤在一个事务里一起生效；发给客户的步骤（结卡、发卡）只在平台负责人明确要求时选，没选的步骤留到下一次。",
            ([_act("confirm_plan", "确认这些步骤", input_schema=PLAN_INPUT)] if confirm else []) + redraft,
        )
    return found


def issue_detail(issue: dict, state: dict, facts: dict) -> dict:
    """Everything needed to act on one issue: the clause as it reads, what was asked about it and what was answered."""
    revision, goal = current(state, facts), target(state, facts)
    if goal is None:
        return {**issue, "detail": {}}
    detail: dict[str, Any] = {"revision": {"version": goal["version"], "revision": goal["revision"], "frozen": goal["frozen"]}}
    if revision is None:
        detail["draft"] = state["draft"]
    if issue["subject"]["kind"] == "clause":
        # Answers are on the frozen revision; reviews on the wording the next confirmation freezes.
        source = revision if issue["code"] == "CLAUSE_ANSWERED" and revision is not None else goal
        clause = next(row for row in clauses(source) if row["id"] == issue["subject"]["key"])
        # A common card is about this clause when one of its findings is.
        cards = [(row, mine) for row in facts.get("cards", []) if (mine := [item for item in row["card"].get("items") or [] if item.split("#", 1)[0] == clause["id"]])]
        detail["clause"] = {key: clause.get(key) for key in ("id", "document", "category", "text", "digest", "change")}
        detail["cards"] = [
            {
                "key": row["card"]["key"],
                "asked_on_revision": row["revision"],
                "question": row["card"]["question"],
                "why": row["card"].get("why"),
                "options": row["card"].get("options"),
                "answers": row["answers"],
                "settled": state["settled"].get(mine[0]),
            }
            for row, mine in cards
        ]
        detail["proposal"] = proposals(state, revision).get(clause["id"]) if revision is not None else None
    elif issue["subject"]["kind"] == "card" and revision is not None:
        row = sent_cards(facts)[issue["subject"]["key"]]
        detail["card"] = {**row["card"], "asked_on_revision": row["revision"], "answers": row["answers"]}
        detail["clauses"] = [{"id": clause, "text": text} for clause, text in _texts(row["card"], revision).items()]
    elif issue["code"] == "CARD_WITHDRAW":
        sent = sent_cards(facts)
        detail["cards"] = [
            {"key": key, "asked_on_revision": sent[key]["revision"], "question": sent[key]["card"]["question"], "clauses": _card_clauses(sent[key]["card"])} for key in withdrawable(state, facts)
        ]
    elif issue["code"] == "PLAN_READY":
        detail["plan"] = plan(state, facts)
    return {**issue, "detail": detail}


# ---- projection --------------------------------------------------------------------------------------

_PHASE = {
    "CLAUSES_REQUIRED": "importing",
    "CLAUSE_ANSWERED": "revising",
    "CLAUSE_REVIEW": "reviewing",
    "CARD_RECHECK": "reviewing",
    "PLAN_READY": "ready_to_confirm",
}
_ORDER = ["CLAUSES_REQUIRED", "CLAUSE_ANSWERED", "CLAUSE_REVIEW", "CARD_RECHECK", "PLAN_READY"]
_ASK = {"PLAN_READY"}


def project(task_id: str, state: dict, facts: dict) -> dict:
    found = issues(task_id, state, facts)
    revision, goal = current(state, facts), target(state, facts)
    result: dict[str, Any] = {"kind": "rule_clarification", "customer": state["customer"], "version": state["version"]}
    lines: list[dict] = []
    waiting = 0
    if revision is not None:
        result["revision"] = {"version": revision["version"], "revision": revision["revision"], "clarified": revision["clarified"]}
    if goal is not None:
        rows = clauses(goal)
        standing = _standing(state, facts, goal)
        waiting = len(standing["waiting"])
        changed = proposals(state, revision) if revision is not None else {}
        valid = [reviewed(state, clause) for clause in rows]
        if not goal["frozen"]:
            # What is prepared ahead of the next confirmation, not frozen yet.
            result["next_revision"] = {"version": goal["version"], "revision": goal["revision"]}
        result["progress"] = {
            "clauses": len(rows),
            "reviewed": sum(1 for review in valid if review),
            "reviewed_without_findings": sum(1 for review in valid if review and not review["findings"]),
            "cards": {name: len(cards) for name, cards in standing.items()},
            "proposed_changes": len(changed),
            "rechecks": len(rechecks(state, facts, revision)) if revision is not None else 0,
            "withdrawals_waiting_for_confirmation": sum(1 for step in plan(state, facts) if step["id"] == "withdraw" for _ in step["body"]["cards"]),
        }
        open_by_clause = {issue["subject"]["key"]: issue for issue in found if issue["subject"]["kind"] == "clause"}
        for clause, review in zip(rows, valid):
            issue = open_by_clause.get(clause["id"])
            lines.append(
                {
                    "clause": clause["id"],
                    "document": clause["document"],
                    "reviewed": bool(review),
                    "findings": len(review["findings"]) if review else None,
                    "proposed": clause["id"] in changed,
                    "issue_id": issue["id"] if issue else None,
                }
            )
    first = next((issue for code in _ORDER for issue in found if issue["code"] == code), None)
    if first is None:
        phase = "awaiting_answers" if waiting else "completed"
    else:
        phase = _PHASE[first["code"]]
    result["phase"] = phase
    result["summary"] = summary(phase, result, first)
    result["clauses"] = lines
    return {"phase": phase, "result": result, "issues": found, "next": next_action(task_id, phase, first, waiting), "available_actions": []}


def summary(phase: str, result: dict, first: dict | None) -> str:
    shown = result.get("next_revision") or result.get("revision")
    name = f"{result['version']}" + (f" 修订 {shown['revision']}" if shown else "")
    progress = result.get("progress") or {}
    if phase == "awaiting_answers":
        return f"{name}：{progress['cards']['waiting']} 张卡片等客户答复。"
    if phase == "completed":
        return f"{name} 已澄清。"
    if phase == "reviewing":
        return f"{name}：已审 {progress['reviewed']} / {progress['clauses']} 条。"
    return f"{name}：{first['message']}" if first else name


def next_action(task_id: str, phase: str, first: dict | None, waiting: int) -> dict:
    if first is None:
        if waiting:
            # A client does not wake up by itself an hour later: the answers reach the people preparing it on Feishu (#354).
            return {
                "kind": "wait",
                "observe_with": "get_task",
                "arguments": {"task_id": task_id},
                "check_after_ms": WAIT_FOR_ANSWERS_MS,
                "reason": "waiting_for_customer_answers",
                "message": "客户答复到达时，平台负责人和这个澄清任务的准备人会收到飞书通知；收到后让 AI 继续即可，不必反复查看。",
            }
        return {"kind": "done", "goal_status": "achieved"}
    offered = {action["id"] for action in first["allowed_actions"]}
    if first["code"] in _ASK and not offered & CONFIRM:
        return {"kind": "blocked", "error_code": "role_required", "message": f"{first['message']}这一步要由平台负责人确认。"}
    if not offered:
        return {"kind": "blocked", "error_code": "role_required", "message": f"{first['message']}这一步要由平台负责人或受委托的审查方来做。"}
    if first["code"] in _ASK:
        return {"kind": "user_action", "issue_id": first["id"], "prompt": first["message"] + first["impact"], "resolve_with": "resolve_issue"}
    return {"kind": "call_tool", "tool": "get_issue", "arguments": {"task_id": task_id, "issue_id": first["id"]}, "reason": phase}
