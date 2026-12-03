"""Runs a rulebook clarification task. Every decision is `product.clarification`'s.

Prepared work (a review, proposed wording, a further question, a card kept or to be withdrawn) is saved on the task and
changes nothing else. What takes effect (clauses becoming a revision, cards leaving or reaching the customer, a revision
marked clarified) is one plan, applied here in one Product API call when a platform operator confirms it; it is not a
signing moment, and the route checks the operator's role as for any call.
"""

from __future__ import annotations

import asyncio
from typing import Any

from product import clarification, workflow
from product.customers import by_key
from product.mcp import Delegation, McpError

from api.mcp_gateway import Reply

READ, WRITE = "rulebooks:read", "rulebooks:write"
# What takes effect: one plan, applied in one call (#351); everything else a task takes is prepared work.
STEPS = frozenset(clarification.CONFIRM)


class ClarificationRuntime:
    def __init__(self, tasks):
        self.tasks, self.gateway, self.store = tasks, tasks.gateway, tasks.store

    def roles(self, actor: Delegation) -> dict:
        settings, principal = self.gateway.store.settings, actor.session.principal
        confirm = settings.platform_operator(principal.tenant_key, principal.subject)
        return {"confirm": confirm, "prepare": confirm or settings.clause_reviewer(principal.tenant_key, principal.subject)}

    async def open(self, actor: Delegation, customer: str, version: str) -> str:
        actor.require(READ)
        registered = by_key(customer)
        if registered is None:
            raise workflow.Rejected("customer_required")
        if not clarification.rulebooks._VERSION.fullmatch(version):
            raise workflow.Rejected("rulebook_version_required")
        principal = actor.session.principal
        task_id = clarification.task_id_for(principal.tenant_id, registered.id, version)
        existing = await asyncio.to_thread(self.store.load, principal, task_id)
        if existing is None:
            listed = await self.gateway.get(actor, READ, f"/rulebooks/{registered.id}")
            if not any(row["version"] == version for row in listed["revisions"]) and not self.roles(actor)["prepare"]:
                raise workflow.Rejected("rulebook_version_not_found")
            await asyncio.to_thread(self.store.open_shared, principal, task_id, clarification.new_state(registered.id, version))
        return task_id

    async def facts(self, actor: Delegation, state: dict) -> dict:
        customer, version = state["customer"], state["version"]
        facts: dict[str, Any] = {"roles": self.roles(actor), "cards": []}
        listed = await self.gateway.get(actor, READ, f"/rulebooks/{customer}")
        numbers = [row["revision"] for row in listed["revisions"] if row["version"] == version]
        if numbers:
            facts["revision"] = await self.gateway.get(actor, READ, f"/rulebooks/{customer}/{version}/{max(numbers)}")
        asked = await self.gateway.get(actor, READ, "/rule-questionnaires")
        mine = [row for row in asked["questionnaires"] if row["customer_id"] == customer and row["rulebook"]["version"] == version]
        for head, found in zip(mine, await asyncio.gather(*(self.gateway.get(actor, READ, f"/rule-questionnaires/{row['id']}") for row in mine))):
            for question in found["questions"]:
                labels = {option["key"]: option["label"] for option in question.get("options", [])}
                answers = [
                    {"answerer": a["answerer"], "choice": a["choice"], "choice_label": labels.get(a["choice"]), "text": a["text"], "note": a["note"], "answered_at": a["answered_at"]}
                    for a in question["answers"]
                ]
                card = {k: v for k, v in question.items() if k not in {"answers", "withdrawn"}}
                facts["cards"].append({"card": card, "revision": head["rulebook"]["revision"], "closed": head["closed"], "withdrawn": question.get("withdrawn"), "answers": answers})
        return facts

    async def view(self, actor: Delegation, row: dict) -> tuple[dict, dict]:
        actor.require(READ)
        facts = await self.facts(actor, row["state"])
        return facts, clarification.project(row["id"], row["state"], facts)

    async def resolve(self, actor: Delegation, row: dict, issue_id: str, action_id: str, expected_revision: int, request_id: str, value: Any) -> Reply | None:
        """Apply one action of an open issue. None: the task took prepared work; a Reply: the receipt of the plan applied."""
        actor.require(WRITE)
        task_id, state = row["id"], row["state"]
        if request_id in state["decisions"]:
            if state["decisions"][request_id] != [issue_id, action_id]:
                raise workflow.Rejected("request_conflict")
            return None
        path = f"/rulebooks/{state['customer']}/plan"
        prior = await self.tasks.recorded(actor, request_id)
        if prior is not None:
            # The plan was applied under this request_id already: read what came of it, never apply it twice.
            if prior["tool"] != "resolve_issue" or prior["arguments"].get("path") != path:
                raise McpError("request_conflict", 409)
            return left_for_later(await self.gateway.operation_reply(actor, prior), value)
        if expected_revision != row["revision"]:
            raise workflow.Rejected("stale_revision")
        facts = await self.facts(actor, state)
        issue, _ = workflow.find_issue(clarification.issues(task_id, state, facts), issue_id, action_id)
        principal = actor.session.principal
        if action_id in clarification.PREPARE:
            event = clarification.decide(state, facts, issue, action_id, value, principal.display_name or "未署名成员")
            event.update(request_id=request_id, issue_id=issue_id, action_id=action_id)
            if not await asyncio.to_thread(self.store.save_shared, principal, task_id, row["revision"], clarification.apply(state, event)):
                raise workflow.Rejected("stale_revision")
            return None
        if action_id not in STEPS:
            raise McpError("unknown_action", 500)
        steps = clarification.plan(state, facts)
        chosen, reason = chosen_steps(value, [step["id"] for step in steps])
        body = {
            "steps": [{"step": step["id"], "body": step["body"]} for step in steps if step["id"] in chosen],
            "unselected": [step["id"] for step in steps if step["id"] not in chosen],
            **({"reason": reason} if reason else {}),
        }
        listing = f"/rulebooks/{state['customer']}"
        reply = await self.gateway.write(actor, WRITE, "resolve_issue", request_id, "POST", path, body, probes=[listing])
        return left_for_later(reply, value)


def chosen_steps(value: Any, offered: list[str]) -> tuple[set[str], str | None]:
    """The steps the operator chose (all of them without a choice) and why the rest wait."""
    if value is None:
        return set(offered), None
    problems = []
    if not isinstance(value, dict) or set(value) - {"steps", "reason"}:
        raise clarification.Invalid("plan_choice_invalid", ["只能给 steps 与 reason。"])
    steps, reason = value.get("steps"), value.get("reason")
    if steps is not None and (not isinstance(steps, list) or not all(isinstance(step, str) for step in steps)):
        problems.append("steps 是步骤 id 的列表。")
    elif steps is not None and set(steps) - set(offered):
        problems.append("这一次没有这些步骤：" + "、".join(sorted(set(steps) - set(offered))) + "。")
    if reason is not None and (not isinstance(reason, str) or len(reason) > 500):
        problems.append("reason 是不超过 500 字的一句话。")
    if problems:
        raise clarification.Invalid("plan_choice_invalid", problems)
    return (set(offered) if steps is None else set(steps)), (" ".join(reason.split()) or None) if reason else None


def left_for_later(reply: Reply, value: Any) -> Reply:
    """The applied plan's receipt says which steps were left out; with the operator's reason they come back as the next plan."""
    if reply.status != "ok" or not isinstance(reply.data, dict):
        return reply
    unselected = reply.data.get("unselected") or []
    reason = value.get("reason") if isinstance(value, dict) and isinstance(value.get("reason"), str) else None
    return reply.model_copy(update={"data": {"unselected": unselected, "reason": (" ".join(reason.split()) or None) if reason else None} if unselected else None})
