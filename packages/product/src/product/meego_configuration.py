"""Configure standard field definitions and the conclusion field's options, never instance values, layouts, or a PPAP activation record.

Also what the configuration page shows of a work item type's own fields (``catalog``) and which of them it proposes for
the space's two tables (``suggest``): a proposal is only shown, and nothing takes effect before a person saves it.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence

import httpx

from product.customers import type_aliases
from product.meego import TIMEOUT, MeegoClient, MeegoError, _safe_segment
from product.meego_fields import STANDARDS, StandardField, active_options, missing_options, own

# What an attachment field marked "only compared against" may hold, by the code stored as its type: drawings (bubble
# drawings among them), the purchased-part quality plan and the deviation approval list. Checkers look these up beside
# the files they audit; none is audited or charged on its own, and one kind may sit in several fields (ADR 0003).
REFERENCE_KINDS = {"图纸": "图纸", "E12": "采购件质量计划", "E11A": "偏差认可汇总清单"}
# Where a review's outcome is written, all optional: a step whose field is not chosen is not written.
REVIEW_FIELDS = ("approval_field_key", "approved_option", "conditional_option", "rejected_option", "category_field_key", "deadline_field_key", "list_field_key")
# The kinds of field the two tables choose from, by Feishu Project's field type (/b/helpcenter/1p8d7djs/1tj6ggll): a
# radio (单选按钮) reads and writes as a single select does.
_KINDS = {"multi_file": "attachment", "select": "select", "radio": "select", "date": "date", "text": "text"}
# A form numbers its fields (「17.4.1 样品阶段变更履历」) and adds remarks in brackets, half or full width, even mixed
# (「8. 测量系统分析(确认结果）」): neither says what the field holds.
_NUMBER = re.compile(r"^\s*\d+(?:[.．]\d+)*(?:[.．、]\s*|\s+)")
_BRACKETED = re.compile(r"[（(][^（()）]*[)）]")
_APPROVAL_OPTIONS = {"approved_option": "完全认可", "conditional_option": "条件认可", "rejected_option": "不认可"}


def catalog(fields: Sequence[Mapping]) -> list[dict]:
    """A work item type's field definitions (获取字段信息) as the configuration page chooses from them.

    Only fields in use that are not PPAP's own, of the kinds the two tables take: ``{"field_key", "name", "type":
    "attachment" | "select" | "date" | "text", "options": [{"label", "value"}]}``, options only for a select and only
    those in use that one label addresses.
    """
    return [
        {
            "field_key": str(field["field_key"]),
            "name": str(field.get("field_name") or ""),
            "type": _KINDS[field["field_type_key"]],
            "options": [{"label": label, "value": value} for label, value in active_options(dict(field)).items()] if _KINDS[field["field_type_key"]] == "select" else [],
        }
        for field in fields
        if field.get("field_type_key") in _KINDS and not field.get("is_obsoleted") and not own(dict(field))
    ]


def _plain(text: str) -> str:
    """Words as they are compared: without bracketed remarks and spaces, letters in one case."""
    while (shorter := _BRACKETED.sub("", text)) != text:
        text = shorter
    return "".join(text.split()).casefold()


def _keywords(name: str, aliases: Sequence[str]) -> set[str]:
    """What names a type in a field's name: the type's name, with and without its bracketed part, and the customer's own words for it."""
    return {word for word in ("".join(name.split()).casefold(), _plain(name), *(_plain(alias) for alias in aliases)) if word}


def _type_fields(attachments: Sequence[Mapping], customer: Mapping) -> list[dict]:
    """Which attachment field holds which of one customer's types, proposed by the fields' names.

    A field is hit by a type when its name, less its leading number and bracketed remarks, contains one of the type's
    keywords. Type names alone rarely match a customer's form, so the customer's aliases count too. Nothing is proposed
    where the names do not decide: a type hitting several fields, or a field hit by several types or kinds. A kind only
    compared against may sit in several fields.
    """
    aliases = type_aliases(customer["code"])
    subjects = {field["field_key"]: _plain(_NUMBER.sub("", field["name"])) for field in attachments}
    targets = [(str(kind["code"]), False, _keywords(str(kind["name"]), aliases.get(str(kind["code"]), ()))) for kind in customer["types"]]
    targets += [(code, True, _keywords(name, aliases.get(code, ()))) for code, name in REFERENCE_KINDS.items()]
    hits = {code: [key for key, subject in subjects.items() if any(word in subject for word in words)] for code, _reference, words in targets}
    claims: dict[str, int] = {}
    for keys in hits.values():
        for key in keys:
            claims[key] = claims.get(key, 0) + 1
    return [{"field_key": key, "type_code": code, "reference": reference} for code, reference, _words in targets if reference or len(hits[code]) == 1 for key in hits[code] if claims[key] == 1]


def _review_fields(fields: Sequence[Mapping]) -> dict:
    """Where a review's outcome goes, proposed by the names 联电's form uses; a name several fields of the kind share decides nothing."""

    def named(name: str, *kinds: str) -> Mapping | None:
        found = [field for field in fields if field["name"].strip() == name and field["type"] in kinds]
        return found[0] if len(found) == 1 else None

    proposed: dict = dict.fromkeys(REVIEW_FIELDS)
    if approval := named("认可状态", "select"):
        options = {option["label"]: option["value"] for option in approval["options"]}
        proposed.update(approval_field_key=approval["field_key"], **{key: options.get(label) for key, label in _APPROVAL_OPTIONS.items()})
    for key, name, kinds in (("category_field_key", "条件认可分类", ("select", "text")), ("deadline_field_key", "条件认可截止日期", ("date",)), ("list_field_key", "条件认可清单", ("attachment",))):
        if field := named(name, *kinds):
            proposed[key] = field["field_key"]
    return proposed


def suggest(catalog: Sequence[Mapping], customers: Sequence[Mapping]) -> dict:
    """What the configuration page pre-fills, from the fields' names alone: ``{"type_fields": {customer code: [{"field_key",
    "type_code", "reference"}]}, "review_fields": {...}}``.

    ``catalog`` is ``catalog()``'s; ``customers`` are the offered ones, each ``{"code", "types": [{"code", "name"}]}``.
    """
    attachments = [field for field in catalog if field["type"] == "attachment"]
    return {"type_fields": {str(customer["code"]): _type_fields(attachments, customer) for customer in customers}, "review_fields": _review_fields(catalog)}


class MeegoConfiguration:
    """Read and supplement one target using the current Feishu admin's identity."""

    def __init__(self, client: MeegoClient, user_key: str, project_key: str):
        self.client, self.user_key, self.project_key = client, user_key, project_key

    def space(self) -> tuple[str, list[dict]]:
        # The context supplied by the UI locates the target; the server asks Feishu who administers THAT target.
        p = self.project_key
        project = self.client.administered_space(self.user_key, p)
        try:
            response = self.client.http.get(
                self.client.base + f"/open_api/{p}/work_item/all-types",
                headers=self.client.person_headers(self.user_key),
                timeout=TIMEOUT,
            )
        except httpx.HTTPError:
            raise MeegoError("meego_types_failed") from None
        types = self.client._json(response, "types").get("data")
        if not isinstance(types, list) or any(not isinstance(t, dict) or not isinstance(t.get("type_key"), str) or not _safe_segment(t["type_key"]) for t in types):
            raise MeegoError("meego_types_failed")
        available = [{"key": t["type_key"], "name": t.get("name") or t["type_key"]} for t in types if t.get("is_disable") == 2]
        return str(project.get("name") or p), available

    def prepare(self, type_key: str | None, *, apply: bool) -> dict:
        name, types = self.space()
        result: dict = {"project_key": self.project_key, "project_name": name, "types": types, "work_item_type_key": type_key, "fields": [], "catalog": [], "layout_verified": False}
        if type_key is None:
            if apply:
                raise ValueError("missing_work_item_type")
            return result
        if type_key not in {t["key"] for t in types}:
            raise ValueError("invalid_work_item_type")
        definitions = self.client.field_catalog(self.user_key, self.project_key, type_key)
        for standard in STANDARDS:
            row = standard.inspect(definitions)
            if apply and row["state"] in {"missing", "options_missing"}:
                definitions, row = self._apply(standard, type_key, definitions, row)
            result["fields"].append(row)
        # The type's own fields as last read, for the page's two tables and what it pre-fills in them.
        result["catalog"] = catalog(definitions)
        return result

    def _apply(self, standard: StandardField, type_key: str, definitions: list[dict], row: dict) -> tuple[list[dict], dict]:
        """Create the field or add its missing options once, then judge only by what Feishu reads back.

        Two admins may click at the same time. Both send the SAME alias, unique per Feishu type: one can create; the
        other re-reads it. Never change the alias or send a second write after an uncertain receipt.
        """
        creating = row["state"] == "missing"
        receipt, failure = None, None
        try:
            if creating:
                receipt = self.client._post(f"/open_api/{self.project_key}/field/{type_key}/create", standard.creation(), self.user_key, "field_create").get("data")
            else:
                field, _ = standard.resolve(definitions)
                assert field is not None
                changes = missing_options(field)
                # The same change to the same field sends the same key, so a repeated click is not a second write.
                key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"meego-field-options:{self.project_key}/{type_key}/{field['field_key']}:{changes}"))
                self.client.update_field_options(self.user_key, self.project_key, type_key, str(field["field_key"]), changes, key)
        except MeegoError as exc:
            if exc.code == "meego_access_denied":
                raise
            failure = exc
        # Even a success or a duplicate error is not proof that type, options and key are compatible.
        definitions = self.client.field_catalog(self.user_key, self.project_key, type_key)
        after = standard.inspect(definitions)
        field, _ = standard.resolve(definitions)
        if after["state"] == "ready" and not creating:
            after.update(detail="已补齐选项，并已在飞书项目中核实。")
        elif after["state"] == "ready" and field and receipt == field["field_key"]:
            after.update(state="created", detail="已创建，并已在飞书项目中核实。")
        elif after["state"] == row["state"]:
            if failure and not failure.unknown:
                after.update(state="failed", detail="飞书项目没有接受这次修改，请检查插件权限和字段配置。")
            else:
                after.update(state="unknown", detail="还没有确认这次修改是否生效，请稍后再看，不要另建同名字段或选项。")
        return definitions, after
