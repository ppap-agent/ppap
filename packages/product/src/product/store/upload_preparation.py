"""Native upload intent stored inside the existing private Draft context.

This is not an upload receipt. File transfer and validation keep their existing
authorities; the Draft only retains the original identities and user choices.
"""

from __future__ import annotations

import json
import re
import uuid
from copy import deepcopy

from product.customers import by_key
from product.files import MAX_UPLOAD_BYTES

PREPARATION_KEY = "_native_upload_preparation"
PENDING_UPLOAD_KEY = "_pending_task_upload"
EXTRA_EXCLUSIONS_KEY = "_additional_transfer_exclusions"
PRIVATE_UPLOAD_KEYS = {PREPARATION_KEY, PENDING_UPLOAD_KEY, EXTRA_EXCLUSIONS_KEY}


def _uuid(value) -> str:
    try:
        if not isinstance(value, str):
            raise ValueError()
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("invalid_upload_preparation") from None


def _text(value, maximum=500) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError("invalid_upload_preparation")
    return value


def normalize_preparation(value) -> dict:
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1:
        raise ValueError("invalid_upload_preparation")
    # A preparation may not have its rule set chosen yet; once chosen it is a registered key.
    customer = value.get("customer_preference")
    if customer is not None and by_key(customer) is None:
        raise ValueError("invalid_upload_preparation")
    predecessor = value.get("predecessor_id")
    if predecessor is not None:
        predecessor = _uuid(predecessor)
    uploads, files = value.get("uploads"), value.get("files")
    if not isinstance(uploads, list) or not isinstance(files, list):
        raise ValueError("invalid_upload_preparation")
    normalized_uploads, normalized_files = [], []
    for raw in uploads:
        if not isinstance(raw, dict) or raw.get("kind") not in ("local", "feishu") or type(raw.get("removed")) is not bool:
            raise ValueError("invalid_upload_preparation")
        row = {"request_id": _uuid(raw.get("request_id")), "kind": raw["kind"], "name": _text(raw.get("name")), "removed": raw["removed"]}
        stage = raw.get("failure_stage")
        if stage is not None:
            if stage not in ("selection", "transfer", "receipt", "duplicate"):
                raise ValueError("invalid_upload_preparation")
            row.update(failure_stage=stage, reason=_text(raw.get("reason")))
        if raw["kind"] == "local":
            size, digest = raw.get("byte_size"), raw.get("sha256")
            if type(size) is not int or not 0 <= size <= 2**53 - 1:
                raise ValueError("invalid_upload_preparation")
            row.update(byte_size=size)
            if stage != "selection" or digest is not None:
                if size > MAX_UPLOAD_BYTES or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                    raise ValueError("invalid_upload_preparation")
                row.update(sha256=digest)
            if raw.get("content_type") is not None:
                row["content_type"] = _text(raw["content_type"], 255)
            if raw.get("folder") is not None:
                folder = raw["folder"]
                if not isinstance(folder, dict):
                    raise ValueError("invalid_upload_preparation")
                row["folder"] = {"token": _text(folder.get("token")), "name": _text(folder.get("name"))}
        else:
            source = raw.get("drive_file")
            if not isinstance(source, dict):
                raise ValueError("invalid_upload_preparation")
            row["drive_file"] = {key: _text(source.get(key)) for key in ("token", "name", "type")}
        normalized_uploads.append(row)
    for raw in files:
        if not isinstance(raw, dict) or raw.get("selection") not in ("selected", "unselected", "removed"):
            raise ValueError("invalid_upload_preparation")
        reason = raw.get("removal_reason")
        if raw["selection"] == "removed":
            reason = _text(reason).strip()
        elif reason is not None:
            raise ValueError("invalid_upload_preparation")
        row = {
            "file_version_id": _uuid(raw.get("file_version_id")),
            "validation_id": _uuid(raw["validation_id"]) if raw.get("validation_id") is not None else None,
            "selection": raw["selection"],
            "removal_reason": reason,
        }
        for key in ("preferred_rule_version_id", "replacement_of_file_version_id"):
            if raw.get(key) is not None:
                row[key] = _uuid(raw[key])
        if raw.get("reference_only") is not None:
            if type(raw["reference_only"]) is not bool:
                raise ValueError("invalid_upload_preparation")
            if raw["reference_only"]:
                row["reference_only"] = True
        if raw.get("photo") is True:
            if customer != "UAES":
                raise ValueError("invalid_upload_preparation")
            row["photo"] = True
        normalized_files.append(row)
    if len({row["request_id"] for row in normalized_uploads}) != len(normalized_uploads) or len({row["file_version_id"] for row in normalized_files}) != len(normalized_files):
        raise ValueError("invalid_upload_preparation")
    result = {"version": 1, "customer_preference": customer, "predecessor_id": predecessor, "uploads": normalized_uploads, "files": normalized_files}
    if len(json.dumps(result, ensure_ascii=False).encode()) > 262144:
        raise ValueError("invalid_upload_preparation")
    return result


def validate_preparation_update(previous: dict, current: dict) -> None:
    """A lost response must not erase the identity needed for its readback."""
    uploads = {row["request_id"]: row for row in current["uploads"]}

    def identity(row):
        return {key: value for key, value in row.items() if key not in {"removed", "failure_stage", "reason"}}

    for old in previous["uploads"]:
        new = uploads.get(old["request_id"])
        if new is None or identity(old) != identity(new):
            raise ValueError("upload_preparation_identity_conflict")
    if not {row["file_version_id"] for row in previous["files"]}.issubset({row["file_version_id"] for row in current["files"]}):
        raise ValueError("upload_preparation_identity_conflict")


def preparation_inputs(preparation: dict) -> dict:
    result = {key: deepcopy(preparation[key]) for key in ("files", "customer_preference")}
    for row in result["files"]:
        row.pop("photo", None)
    if preparation["predecessor_id"]:
        result["predecessor_id"] = preparation["predecessor_id"]
    return result


def transfer_exclusions(preparation: dict) -> list[dict]:
    versions = {row["file_version_id"] for row in preparation.get("files", [])}
    return [
        {"request_id": row["request_id"], "name": row["name"], "stage": row.get("failure_stage", "receipt"), "reason": row.get("reason", "传输期间已排除")}
        for row in preparation.get("uploads", [])
        if row["removed"] and row["request_id"] not in versions and row.get("failure_stage") != "duplicate"
    ]


def check_transfers(preparation: dict, read_upload) -> None:
    """The request id is also the received file version id. A ready object alone need not mean a finished cloud write."""
    versions = {row["file_version_id"]: row for row in preparation.get("files", [])}
    for row in preparation.get("uploads", []):
        version = versions.get(row["request_id"])
        if row["removed"]:
            if version and version["selection"] == "selected":
                raise ValueError("upload_preparation_input_conflict")
            continue
        if not version or row.get("failure_stage") or read_upload(row["request_id"])["state"] != "ready":
            raise ValueError("upload_preparation_input_conflict")
