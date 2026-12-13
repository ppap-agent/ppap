"""Read native form boundaries as the current administrator and provision result fields on request."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence

import httpx

from product.meego import TIMEOUT, MeegoClient, MeegoError, _safe_segment
from product.meego_fields import CHECKS, CONCLUSION, OPINION, STANDARDS, StandardField, active_options, missing_options
from product.opinion_sheet import CONCLUSION_LABELS


def catalog(fields: Sequence[Mapping], allowed: set[str] | None = None) -> list[dict]:
    """Only native attachment fields on this form. An empty node form stays empty."""
    return [
        {"field_key": field["field_key"], "name": field.get("field_name") or field["field_key"], "type": "attachment"}
        for field in fields
        if field.get("field_type_key") == "multi_file" and not field.get("is_obsoleted") and (allowed is None or field["field_key"] in allowed)
    ]


def output_catalog(fields: Sequence[Mapping]) -> list[dict]:
    """Output readers are determined by Feishu field permissions, independent of the source form."""
    return [
        {
            "field_key": field["field_key"],
            "name": field.get("field_name") or field["field_key"],
            "type": field["field_type_key"],
            "options": [{"name": label, "key": value} for label, value in active_options(dict(field)).items()] if field["field_type_key"] == "select" else [],
        }
        for field in fields
        if field.get("field_type_key") in ("select", "multi_text") and not field.get("is_obsoleted")
    ]


class MeegoConfiguration:
    """Read and supplement one target using the current Feishu admin's identity."""

    def __init__(self, client: MeegoClient, user_key: str, project_key: str):
        self.client, self.user_key, self.project_key = client, user_key, project_key

    def _get(self, path: str):
        try:
            response = self.client.http.get(
                self.client.base + f"/open_api/{self.project_key}/{path}",
                headers=self.client.person_headers(self.user_key),
                timeout=TIMEOUT,
            )
        except httpx.HTTPError:
            raise MeegoError("meego_types_failed") from None
        return self.client._json(response, "types").get("data")

    def space(self) -> tuple[str, list[dict]]:
        project = self.client.administered_space(self.user_key, self.project_key)
        types = self._get("work_item/all-types")
        if not isinstance(types, list) or any(not isinstance(t, dict) or not isinstance(t.get("type_key"), str) or not _safe_segment(t["type_key"]) for t in types):
            raise MeegoError("meego_types_failed")
        available = [{"key": t["type_key"], "name": t.get("name") or t["type_key"]} for t in types if t.get("is_disable") == 2]
        return str(project.get("name") or self.project_key), available

    def _templates(self, type_key: str) -> list[dict]:
        data = self._get(f"template_list/{type_key}")
        if not isinstance(data, list) or any(not isinstance(t, dict) or not t.get("template_id") or not _safe_segment(str(t["template_id"])) for t in data):
            raise MeegoError("meego_types_failed")
        return [{"key": str(t["template_id"]), "name": t.get("template_name") or str(t["template_id"])} for t in data if t.get("is_disabled") != 1]

    def _nodes(self, type_key: str, template_id: str) -> list[dict]:
        detail = self._get(f"template_detail/{template_id}")
        if not isinstance(detail, dict) or str(detail.get("template_id")) != template_id or detail.get("work_item_type_key") != type_key or detail.get("is_disabled") == 1:
            raise MeegoError("meego_types_failed")
        nodes = detail.get("workflow_confs", [])
        if not isinstance(nodes, list) or any(not isinstance(n, dict) or not isinstance(n.get("state_key"), str) or not n["state_key"] for n in nodes):
            raise MeegoError("meego_types_failed")
        return nodes

    def prepare(self, type_key: str | None, *, apply: bool, scope: dict | None = None) -> dict:
        name, types = self.space()
        result: dict = {
            "project_key": self.project_key,
            "project_name": name,
            "types": types,
            "work_item_type_key": type_key,
            "templates": [],
            "nodes": [],
            "fields": [],
            "catalog": [],
            "output_catalog": [],
            "created_outputs": None,
        }
        if type_key is None:
            if apply or scope is not None:
                raise ValueError("missing_work_item_type")
            return result
        if type_key not in {t["key"] for t in types}:
            raise ValueError("invalid_work_item_type")

        # Until the administrator selects a source explicitly, no input fields are available.
        allowed: set[str] | None = set()
        if scope == {"kind": "work_item"}:
            allowed = None
        elif scope is not None:
            if not isinstance(scope, dict) or scope.get("kind") != "node" or set(scope) - {"kind", "template_id", "node_id"}:
                raise ValueError("invalid_scope")
            result["templates"] = self._templates(type_key)
            template, node = scope.get("template_id"), scope.get("node_id")
            if template:
                if template not in [t["key"] for t in result["templates"]]:
                    raise ValueError("invalid_scope")
                nodes = self._nodes(type_key, template)
                result["nodes"] = [{"key": n["state_key"], "name": n.get("name") or n["state_key"]} for n in nodes]
                if node:
                    matches = [n for n in nodes if n["state_key"] == node]
                    if len(matches) != 1:
                        raise ValueError("invalid_scope")
                    fields = matches[0].get("fields") or []
                    if not isinstance(fields, list) or any(not isinstance(f, dict) or not isinstance(f.get("field_key"), str) for f in fields):
                        raise MeegoError("meego_types_failed")
                    allowed = {f["field_key"] for f in fields}
            elif node:
                raise ValueError("invalid_scope")

        definitions = self.client.field_catalog(self.user_key, self.project_key, type_key)
        for standard in STANDARDS:
            row = standard.inspect(definitions)
            if apply and row["state"] in {"missing", "options_missing"}:
                definitions, row = self._apply(standard, type_key, definitions, row)
            result["fields"].append(row)
        result["catalog"] = catalog(definitions, allowed)
        result["output_catalog"] = output_catalog(definitions)
        if apply and all(row["state"] in {"ready", "created"} for row in result["fields"]):
            result["created_outputs"] = self._provisioned(definitions)
        return result

    @staticmethod
    def _provisioned(definitions: list[dict]) -> dict | None:
        """Return the read-back keys for the administrator to confirm, never a saved binding."""
        conclusion, opinion, checks = (standard.resolve(definitions)[0] for standard in (CONCLUSION, OPINION, CHECKS))
        if not conclusion or not opinion or not checks:
            return None
        options = active_options(conclusion)
        if not all(name in options for name in CONCLUSION_LABELS.values()):
            return None
        return {
            "conclusion": {"field_key": conclusion["field_key"], "options": {state: options[name] for state, name in CONCLUSION_LABELS.items()}},
            "opinion": opinion["field_key"],
            "checks": checks["field_key"],
            "feedback": {},
        }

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
        elif after["state"] == "ready" and field and receipt is not None:
            if receipt == field["field_key"]:
                after.update(state="created", detail="已创建，并已在飞书项目中核实。")
            else:
                after.update(state="conflict", detail="创建回执与读取的字段不一致，请手动核对字段。")
        elif after["state"] == row["state"]:
            if failure and not failure.unknown:
                after.update(state="failed", detail="飞书项目没有接受这次修改，请检查插件权限和字段配置。")
            else:
                after.update(state="unknown", detail="还没有确认这次修改是否生效，请稍后再看，不要另建同名字段或选项。")
        return definitions, after
