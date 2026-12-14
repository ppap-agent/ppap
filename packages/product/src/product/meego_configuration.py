"""Read native form boundaries as the current administrator."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import httpx

from product.meego import TIMEOUT, MeegoClient, MeegoError, _safe_segment
from product.meego_fields import active_options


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
    """Read available fields and forms using the current Feishu admin's identity."""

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

    def prepare(self, type_key: str | None, *, scope: dict | None = None) -> dict:
        name, types = self.space()
        result: dict = {
            "project_key": self.project_key,
            "project_name": name,
            "types": types,
            "work_item_type_key": type_key,
            "templates": [],
            "nodes": [],
            "catalog": [],
            "output_catalog": [],
            "basis_catalog": [],
        }
        if type_key is None:
            if scope is not None:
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
        if scope and scope.get("node_id"):
            result["basis_catalog"] = [
                {"key": field["field_key"], "name": field.get("field_name") or field["field_key"], "type": field["field_type_key"]}
                for field in definitions
                if not field.get("is_obsoleted") and field.get("field_type_key") in ("text", "select", "number", "radio", "bool", "multi_select", "date")
            ]
        result["catalog"] = catalog(definitions, allowed)
        result["output_catalog"] = output_catalog(definitions)
        return result
