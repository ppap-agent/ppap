"""Downloads for one authorized work item and its current frozen result."""

from __future__ import annotations

import re
from dataclasses import dataclass
from tempfile import SpooledTemporaryFile
from zipfile import ZipFile

from fastapi.responses import Response, StreamingResponse
from product.files import attachment_content_disposition
from product.meego_feedback import file_results
from starlette.background import BackgroundTask


@dataclass(frozen=True)
class Pdf:
    reference: dict
    artifact_id: str
    filename: str


@dataclass(frozen=True)
class Reports:
    package: Pdf | None
    files: dict[str, Pdf]
    per_version: dict[str, dict]
    pending: bool
    bundle_available: bool


def _filename(index: int, name: str) -> str:
    """Keep the submission label and a unique prefix even when an extractor limits names to 255 bytes."""
    prefix, suffix = f"{index:03d}-", "-审核报告.pdf"
    label = re.sub(r'[\\/:*?"<>|]', "_", "".join(ch for ch in name if ch.isprintable()))
    return prefix + label.encode()[: 255 - len((prefix + suffix).encode())].decode("utf-8", "ignore") + suffix


def reports_for(latest: dict, materials: list[dict], package: dict, jobs: list[dict]) -> Reports:
    """A missing or failed job must not shrink the list of PDFs named by the frozen package."""
    targets = {m["file_version_id"] for m in materials if not m["reference"] and m.get("file_version_id")}
    listed = [file for file in package["files"] if file["role"] == "target"]
    per_version = file_results(file for file in listed if file["file_version_id"] in targets)
    for version in targets:
        per_version.setdefault(version, {})["report_state"] = "unavailable"
    if latest["outcome"] != "complete":
        return Reports(None, {}, per_version, False, False)

    base = {"task_id": package["task_id"], "round_id": latest["id"], "result_attempt": package["result_attempt"]}

    def ready(job: dict, filename: str, **scope) -> Pdf | None:
        if job["status"] != "succeeded" or not job["artifact_id"]:
            return None
        return Pdf({**base, "report_id": job["report_id"], **scope}, job["artifact_id"], filename)

    package_pdf = ready(package, f"PPAP-{latest['number']}.pdf", scope="package")
    pending = package["status"] in ("queued", "leased")
    expected = {file["file_version_id"]: file for file in listed if file["report"].get("filename")}
    by_version = {job["version"]: job for job in jobs if job["kind"] == "report_pdf"}
    files = {}
    for index, (version, file) in enumerate(expected.items(), 1):
        job = by_version.get(version)
        if not job or version not in targets:
            continue
        entry = per_version[version]
        if pdf := ready(job, _filename(index, file["name"]), file_version_id=version):
            files[job["report_id"]] = pdf
            entry.pop("report_state")
            entry["report_id"] = job["report_id"]
        elif job["status"] in ("queued", "leased"):
            pending = True
            entry["report_state"] = "pending"
        else:
            entry["report_state"] = "failed"
    complete = bool(package_pdf and files) and expected.keys() == by_version.keys() and len(files) == len(expected)
    return Reports(package_pdf, files, per_version, pending, complete)


def download(store, principal, reports: Reports, report_id: str | None) -> Response | None:
    def headers(name: str) -> dict:
        return {"Cache-Control": "private, no-store", "Content-Disposition": attachment_content_disposition(name)}

    def read(pdf: Pdf) -> bytes:
        return store.audit_report_pdf(principal, pdf.reference, pdf.artifact_id)[1]

    if report_id != "bundle":
        selected = reports.package if report_id is None else reports.files.get(report_id)
        return Response(read(selected), media_type="application/pdf", headers=headers(selected.filename)) if selected else None
    if not reports.bundle_available or not reports.package:
        return None

    # Validate every object before sending the first byte. Keep large archives off the API heap.
    spool = SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    try:
        with ZipFile(spool, "w") as archive:
            for pdf in (reports.package, *reports.files.values()):
                archive.writestr(pdf.filename, read(pdf))
        size = spool.tell()
        spool.seek(0)
        return StreamingResponse(
            iter(lambda: spool.read(256 * 1024), b""),
            media_type="application/zip",
            headers={**headers(reports.package.filename.removesuffix(".pdf") + "-报告集.zip"), "Content-Length": str(size)},
            background=BackgroundTask(spool.close),
        )
    except Exception:
        spool.close()
        raise
