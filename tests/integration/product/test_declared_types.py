"""A caller that already knows what each file is declares it; recognition reads the cover facts and infers no type."""

import hashlib
import io
import json
import uuid

import fitz
import pytest
from documents.ai import AIResult
from openpyxl import Workbook
from PIL import Image
from product import build_product_store
from product.feishu_usage import audit_usage_points
from product.precheck_snapshot import current_precheck
from product.settings import Settings
from product.store.suites import SuiteStore
from worker import process_claimed

UNREADABLE = "COVER-FACTS-UNREADABLE"


class CoverFacts:
    """The model as recognition may use it here: cover facts only. A type question is answered wrongly on purpose."""

    def __init__(self):
        self.operations = []

    def __call__(self, operation, *, prompt="", **_request):
        self.operations.append(operation)
        if operation == "document_classification":
            return AIResult({"document_type": "过程流程图"})
        if UNREADABLE in prompt:
            raise TimeoutError("model unavailable for this file")
        return AIResult({"customer": "联合汽车电子", "part_number": "P-204", "part": "外壳"})


@pytest.fixture
def system(auth_store_factory, core_system, claim_job_exactly):
    settings = Settings(usage_charge_enabled=False, feishu_app_id="declared-types", git_sha="a" * 40)
    store = auth_store_factory(settings)
    principal = store.upsert_feishu_identity("declared-types", "owner")
    core_system.install(store)
    # The rule of every type a test declares, and the one recognition would pick from the file's own name.
    core_system.adopt_standard(store, principal, "UAES:U17", "UAES:U08")
    worker = build_product_store(settings, objects=store.objects, role="worker")
    model = CoverFacts()

    def run(job_id):
        return process_claimed(worker, claim_job_exactly(worker, job_id, "declared-types"), "declared-types", rule_ai=model)

    return store, principal, run, model


def checked(system, name, body, *, reference=False, scope=None, state="valid"):
    """One checked file of the task, as a task request names it."""
    store, principal, run, _model = system
    version = store.create_staging(principal, name, "application/octet-stream", len(body))
    version = store.finalize_version(store.put_blob(version, body))
    validation = store.accept_file_validation(principal, str(uuid.uuid4()), version.file_id, version.id, scope=scope)["id"]
    assert run(validation)["state"] == state
    return {"file_version_id": version.id, "validation_id": validation, "selection": "selected", "removal_reason": None, **({"reference_only": True} if reference else {})}


def upload(system, name, *rows, reference=False):
    book = Workbook()
    for row in rows or [("零件号", "P-204")]:
        book.active.append(row)
    # Every upload is its own content: two selected files with the same bytes are refused.
    book.properties.identifier = str(uuid.uuid4())
    stream = io.BytesIO()
    book.save(stream)
    book.close()
    return checked(system, name, stream.getvalue(), reference=reference)


def scan(shade, *, numbered=False):
    """A scan with optional native page numbering. Each shade gives the document distinct content."""
    picture = io.BytesIO()
    image = Image.new("RGB", (40, 30), (255, 255, shade))
    image.paste("black", (0, 0, 12, 12))
    image.save(picture, format="PNG")
    with fitz.open() as document:
        page = document.new_page()
        if numbered:
            page.insert_text((72, 810), "Page 1")
        page.insert_image(fitz.Rect(90, 126, 507, 715) if numbered else page.rect, stream=picture.getvalue(), keep_proportion=not numbered)
        return document.tobytes()


def recognize(system, files, declared=None, *, request_id=None):
    store, principal, run, _model = system
    body = {"request_id": request_id or str(uuid.uuid4()), "customer_preference": "UAES", "files": files}
    task = store.create_audit_task(principal, body, declared_types=declared) if declared is not None else store.create_audit_task(principal, body)
    with store._conn() as conn:
        jobs = [row[0] for row in conn.execute("SELECT analysis_job_id::text FROM product.draft_items WHERE draft_id = %s ORDER BY position", (task["id"],))]
    for job in jobs:
        run(job)
    task = store.get_audit_task(principal, task["id"])
    return task, {row["file"]["id"]: row["match"] for row in task["files"]}


def confirm(system, task):
    store, principal, _run, _model = system
    accepted = store.confirm_audit_task(
        principal, task["id"], str(uuid.uuid4()), task["input_revision"], expected_confirmation_basis_digest=task["confirmation_basis_digest"], require_confirmation_basis=True
    )
    snapshot = SuiteStore(store.settings, store.objects, role="worker").read_snapshot(accepted["round_id"], principal.tenant_id)
    return {source.file_version_id: (source.role, source.document_type) for source in snapshot.inputs}, [target.file_version_id for target in snapshot.targets]


def test_a_declared_file_is_audited_under_the_declared_type_and_keeps_its_cover_facts(system):
    _store, _principal, _run, model = system
    # Named and written as a control plan, in a column bound to the warrant.
    file = upload(system, "控制计划.xlsx", ("文件类型", "控制计划"), ("零件号", "P-204"))
    task, matches = recognize(system, [file], {file["file_version_id"]: "T17"})
    match = matches[file["file_version_id"]]

    assert "document_classification" not in model.operations and "document_metadata_extraction" in model.operations
    assert (match["state"], match["document_type"], match["rule"]["body"]["suite_key"], match["gaps"]) == ("matched", "零件提交保证书", "UAES:U17", [])
    assert (match["metadata"]["part_number"], match["metadata"]["part"], match["metadata"]["customer"]) == ("P-204", "外壳", "联合汽车电子")
    assert task["confirmation_scope"]["target_file_version_ids"] == [file["file_version_id"]]
    inputs, targets = confirm(system, task)
    assert inputs == {file["file_version_id"]: ("target", "零件提交保证书")} and targets == [file["file_version_id"]]


def test_without_a_declaration_the_same_file_is_recognized_and_identified_as_before(system):
    store, principal, _run, model = system
    file = upload(system, "控制计划.xlsx", ("文件类型", "控制计划"), ("零件号", "P-204"))
    request_id = str(uuid.uuid4())
    _task, matches = recognize(system, [file], request_id=request_id)

    assert matches[file["file_version_id"]]["rule"]["body"]["suite_key"] == "UAES:U08"
    with store._conn() as conn:
        fingerprint = conn.execute("SELECT task_fingerprint FROM product.audit_drafts WHERE id = %s", (request_id,)).fetchone()[0]
        payload = conn.execute("SELECT payload FROM engine.jobs WHERE kind = 'file_analysis' AND payload->>'task_id' = %s", (request_id,)).fetchone()[0]
    # The identity of a request that declares nothing is the one it always had.
    inputs = {"files": [{key: file[key] for key in ("file_version_id", "validation_id", "selection", "removal_reason")}], "customer_preference": "UAES"}
    assert fingerprint == hashlib.sha256(json.dumps({**inputs, "analysis_mode": "standard"}, sort_keys=True).encode()).hexdigest()
    assert "declared_type" not in payload and len(payload["candidate_rules"]) > 1
    # An empty declaration is no declaration: the same request is the same task.
    assert store.create_audit_task(principal, {"request_id": request_id, "customer_preference": "UAES", "files": [file]}, declared_types={})["id"] == request_id


def test_declared_comparison_files_enter_the_round_under_their_kind_and_are_not_audited_or_charged(system):
    target = upload(system, "保证书.xlsx")
    drawing = upload(system, "A40-rev3.xlsx", reference=True)
    plan = upload(system, "附件2.xlsx", reference=True)
    # A comparison file whose cover facts the model could not read.
    unread = upload(system, "扫描图.xlsx", ("零件号", UNREADABLE), reference=True)
    declared = {target["file_version_id"]: "T17", drawing["file_version_id"]: "图纸", plan["file_version_id"]: "E12", unread["file_version_id"]: "图纸"}
    task, matches = recognize(system, [target, drawing, plan, unread], declared)

    assert {key: (matches[row["file_version_id"]]["state"], matches[row["file_version_id"]]["document_type"]) for key, row in (("drawing", drawing), ("plan", plan), ("unread", unread))} == {
        "drawing": ("reference", "图纸"),
        "plan": ("reference", "E12"),
        "unread": ("reference", "图纸"),
    }
    assert matches[unread["file_version_id"]]["gaps"] == ["metadata_extraction_failed"] and matches[drawing["file_version_id"]]["gaps"] == []
    # The unread comparison file does not stand between the task and its confirmation.
    assert task["state"] == "pending_confirm" and task["confirmation_basis_digest"]
    assert task["confirmation_scope"] == {
        "target_file_version_ids": [target["file_version_id"]],
        "reference_file_version_ids": sorted(row["file_version_id"] for row in (drawing, plan, unread)),
        "excluded_files": [],
    }
    assert task["estimated_points"] == audit_usage_points(1)
    inputs, targets = confirm(system, task)
    assert targets == [target["file_version_id"]]
    assert inputs == {
        target["file_version_id"]: ("target", "零件提交保证书"),
        drawing["file_version_id"]: ("reference", "图纸"),
        plan["file_version_id"]: ("reference", "E12"),
        unread["file_version_id"]: ("reference", "图纸"),
    }


def test_an_undeclared_comparison_file_that_cannot_be_read_still_holds_the_task(system):
    # The existing paths keep their rule: nothing was declared, so a failed recognition is a failed file.
    target = upload(system, "零件提交保证书.xlsx")
    unread = upload(system, "图纸.xlsx", ("零件号", UNREADABLE), reference=True)
    task, matches = recognize(system, [target, unread])

    assert matches[unread["file_version_id"]]["state"] == "failed"
    assert task["confirmation_scope"] is None and task["confirmation_basis_digest"] is None


def test_a_declaration_the_customer_has_no_single_rule_for_is_refused(system):
    store, principal, _run, _model = system
    file = upload(system, "保证书.xlsx")
    vid = file["file_version_id"]

    def create(declared, row=file):
        return store.create_audit_task(principal, {"request_id": str(uuid.uuid4()), "customer_preference": "UAES", "files": [row]}, declared_types=declared)

    # T01 is not a type of this customer; a comparison kind is no type to audit; E12 is audited for no customer.
    for code in ("T01", "图纸", "E12", "零件提交保证书"):
        with pytest.raises(ValueError, match="declared_type_unavailable"):
            create({vid: code})
    for declared in ({str(uuid.uuid4()): "T17"}, {vid: ""}, {vid: 17}):
        with pytest.raises(ValueError, match="invalid_task_request"):
            create(declared)
    with store._conn() as conn:
        assert conn.execute("SELECT count(*) FROM product.audit_drafts").fetchone()[0] == 0


def test_the_declaration_is_part_of_the_request_identity(system):
    store, principal, _run, _model = system
    file = upload(system, "保证书.xlsx")
    body = {"request_id": str(uuid.uuid4()), "customer_preference": "UAES", "files": [file]}
    task = store.create_audit_task(principal, body, declared_types={file["file_version_id"]: "T17"})

    assert store.create_audit_task(principal, body, declared_types={file["file_version_id"]: "T17"})["id"] == task["id"]
    for other in (None, {file["file_version_id"]: "T11"}):
        with pytest.raises(ValueError, match="idempotency_conflict"):
            store.create_audit_task(principal, body, declared_types=other)


def test_a_scan_checked_under_its_declared_type_is_audited_and_a_scanned_comparison_file_is_compared(system):
    store, principal, _run, _model = system
    target = checked(system, "保证书.pdf", scan(1), scope={"declared_type": "T17"})
    drawing = checked(system, "图纸.pdf", scan(2), scope={"declared_type": "图纸"}, reference=True)
    task, matches = recognize(system, [target, drawing], {target["file_version_id"]: "T17", drawing["file_version_id"]: "图纸"})

    match = matches[target["file_version_id"]]
    assert (match["state"], match["rule"]["body"]["suite_key"], match["gaps"]) == ("matched", "UAES:U17", ["empty_document_text"])
    assert (matches[drawing["file_version_id"]]["state"], matches[drawing["file_version_id"]]["document_type"]) == ("reference", "图纸")
    # The scope is this intake's own; the task a person reads on the web names none.
    assert not any("validation_scope" in row for row in task["files"])
    assert task["confirmation_basis_digest"] and task["estimated_points"] == audit_usage_points(1)
    # Nothing at file level holds the scan back before the audit reads it.
    blocks = current_precheck(store, principal, task)["precheck"]["blocks"]
    assert [block for block in blocks if block.get("scope") == "file"] == []
    inputs, targets = confirm(system, task)
    assert targets == [target["file_version_id"]]
    assert inputs == {target["file_version_id"]: ("target", "零件提交保证书"), drawing["file_version_id"]: ("reference", "图纸")}


def test_a_drawing_handed_in_as_a_picture_is_compared_and_no_other_picture_is_taken(system):
    picture = io.BytesIO()
    Image.new("RGB", (40, 30), "white").save(picture, format="JPEG")
    target = upload(system, "零件提交保证书.xlsx")
    drawing = checked(system, "图纸.jpg", picture.getvalue(), scope={"declared_type": "图纸"}, reference=True)
    # Not a drawing, or not declared: a picture is no document of an audit.
    for scope in ({"declared_type": "E12"}, {"declared_type": "T17"}, None):
        checked(system, "图纸.jpg", picture.getvalue(), scope=scope, state="invalid")

    task, matches = recognize(system, [target, drawing], {target["file_version_id"]: "T17", drawing["file_version_id"]: "图纸"})

    match = matches[drawing["file_version_id"]]
    assert (match["state"], match["document_type"], match["gaps"]) == ("reference", "图纸", ["empty_document_text"])
    assert task["confirmation_basis_digest"] and task["estimated_points"] == audit_usage_points(1)
    inputs, targets = confirm(system, task)
    assert targets == [target["file_version_id"]]
    assert inputs[drawing["file_version_id"]] == ("reference", "图纸")


def test_a_check_made_for_a_declared_type_stands_for_that_declaration_only(system):
    store, principal, _run, _model = system
    file = checked(system, "保证书.pdf", scan(3), scope={"declared_type": "T17"})
    vid = file["file_version_id"]

    def create(declared):
        body = {"request_id": str(uuid.uuid4()), "customer_preference": "UAES", "files": [file]}
        return store.create_audit_task(principal, body, declared_types=declared) if declared is not None else store.create_audit_task(principal, body)

    # No declaration (the web, MCP and Feishu delivery paths), another type, or another customer's same-named scope.
    for declared in (None, {}, {vid: "T11"}):
        with pytest.raises(ValueError, match="validation_scope_mismatch"):
            create(declared)
    for scope in ({"declared_type": ""}, {"declared_type": " T17"}, {"declared_type": "T17", "customer_preference": "UAES"}, {"declared_type": 17}):
        with pytest.raises(ValueError, match="invalid_validation_scope"):
            store.accept_file_validation(principal, str(uuid.uuid4()), str(uuid.uuid4()), vid, scope=scope)
    task, matches = recognize(system, [file], {vid: "T17"})
    assert matches[vid]["state"] == "matched" and task["confirmation_basis_digest"]
    # Read again at every look, independently of the guard at creation.
    with store._conn() as conn:
        conn.execute("UPDATE engine.jobs SET payload = payload || '{\"declared_type\": \"T11\"}' WHERE kind = 'file_analysis' AND payload->>'task_id' = %s", (task["id"],))
    changed = store.get_audit_task(principal, task["id"])
    assert (changed["files"][0]["match"]["state"], changed["files"][0]["match"]["gaps"][-1]) == ("failed", "validation_scope_mismatch")
    assert changed["confirmation_basis_digest"] is None
    with pytest.raises(ValueError, match="task_not_ready"):
        store.confirm_audit_task(principal, task["id"], str(uuid.uuid4()), 0, expected_confirmation_basis_digest=task["confirmation_basis_digest"], require_confirmation_basis=True)


@pytest.mark.parametrize("numbered", [False, True])
def test_an_ordinary_scan_can_be_corrected_without_changing_the_upload_or_validation(system, numbered):
    store, principal, run, model = system
    file = checked(system, "保证书.PDF", scan(0, numbered=numbered))
    vid = file["file_version_id"]
    task, matches = recognize(system, [file])
    assert "document_classification" in model.operations
    assert matches[vid]["document_type"] == "过程流程图"
    assert "scanned_document" in matches[vid]["gaps"]
    doc_type = "控制计划" if numbered else "零件提交保证书"
    chosen = next(rule for rule in store.audit_rule_choices(principal.tenant_id) if rule["customers"] == ["UAES"] and rule["type"] == doc_type)
    request = str(uuid.uuid4())
    store.create_audit_task(
        principal,
        {
            "request_id": request,
            "task_id": task["id"],
            "expected_revision": task["input_revision"],
            "customer_preference": "UAES",
            "files": [{**file, "preferred_rule_version_id": chosen["id"]}],
        },
    )
    run(request)
    corrected = store.get_audit_task(principal, task["id"])
    assert corrected["files"][0]["match"]["rule"]["id"] == chosen["id"]
    assert model.operations.count("document_classification") == 1
    inputs, targets = confirm(system, corrected)
    assert inputs == {vid: ("target", doc_type)} and targets == [vid]
