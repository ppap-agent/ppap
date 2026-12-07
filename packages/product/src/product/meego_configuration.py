"""Configure standard field definitions, never instance values, layouts, or a PPAP activation record."""

from __future__ import annotations

import httpx

from product.meego import TIMEOUT, MeegoClient, MeegoError, _safe_segment
from product.meego_fields import STANDARDS


class MeegoConfiguration:
    """Read and supplement one target using the current Feishu admin's identity."""

    def __init__(self, client: MeegoClient, user_key: str, project_key: str):
        self.client, self.user_key, self.project_key = client, user_key, project_key

    def space(self) -> tuple[str, list[dict]]:
        # The context supplied by the UI locates the target; the server asks Feishu who administers THAT target.
        p = self.project_key
        data = self.client._post("/open_api/projects/detail", {"project_keys": [p], "user_key": self.user_key}, self.user_key, "project").get("data")
        project = data.get(p) if isinstance(data, dict) else None
        if not isinstance(project, dict) or project.get("project_key") != p or not isinstance(project.get("administrators"), list) or self.user_key not in project["administrators"]:
            raise MeegoError("meego_access_denied")
        try:
            response = self.client.http.get(
                self.client.base + f"/open_api/{p}/work_item/all-types",
                headers={"X-Plugin-Token": self.client.plugin_token(), "X-User-Key": self.user_key},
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
        result: dict = {"project_key": self.project_key, "project_name": name, "types": types, "work_item_type_key": type_key, "fields": [], "layout_verified": False}
        if type_key is None:
            if apply:
                raise ValueError("missing_work_item_type")
            return result
        if type_key not in {t["key"] for t in types}:
            raise ValueError("invalid_work_item_type")
        catalog = self.client.field_catalog(self.user_key, self.project_key, type_key)
        # Two admins may click at the same time. Both send the SAME alias, unique per Feishu type:
        # one can create; the other re-reads it. Never change the alias or send a second write after an uncertain receipt.
        for standard in STANDARDS:
            row = standard.inspect(catalog)
            if apply and row["state"] == "missing":
                receipt, failure = None, None
                try:
                    receipt = self.client._post(f"/open_api/{self.project_key}/field/{type_key}/create", standard.creation(), self.user_key, "field_create").get("data")
                except MeegoError as exc:
                    if exc.code == "meego_access_denied":
                        raise
                    failure = exc
                # Even a success or a duplicate error is not proof that type, options and key are compatible.
                catalog = self.client.field_catalog(self.user_key, self.project_key, type_key)
                row = standard.inspect(catalog)
                if row["state"] == "ready" and receipt and receipt == row["field_key"]:
                    row.update(state="created", detail="已创建，并已从飞书读回核实。")
                elif row["state"] == "missing":
                    if failure and not failure.unknown:
                        row.update(state="failed", detail="飞书未受理创建，请检查插件权限和字段配置后重新检查。")
                    else:
                        row.update(state="unknown", detail="尚未读回该字段。请重新检查，不要另建同义字段。")
            result["fields"].append(row)
        return result
