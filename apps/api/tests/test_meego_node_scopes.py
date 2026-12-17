"""Scope ownership and independent intake on a single native work item."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from product.meego import MeegoClient, WorkItemRef
from product.store import meego_submissions as submissions

from apps.api.tests.test_meego import ITEM as ITEM_PATH
from apps.api.tests.test_meego import PLUGIN, NativeSpace, output_bindings, settings_for

ITEM = WorkItemRef("A", "story", "42")
SUPPLIER = {"kind": "node", "template_id": "10", "node_id": "supplier"}
TRIAL = {**SUPPLIER, "node_id": "trial"}
PSW = {"field_key": "psw", "type_code": "T17", "reference": False}
ASSEMBLY = {"field_key": "assembly", "type_code": "E09", "reference": False}
REFERENCE = {**PSW, "reference": True}


@pytest.fixture
def configured(auth_store_factory):
    store = auth_store_factory(settings_for(), role="api", reset=False)
    admin = store.upsert_meego_member(str(uuid4()), PLUGIN, "admin")
    space = submissions.Space(admin.tenant_id, PLUGIN, "company", ITEM.project_key)
    attachments = [{"field_key": f, "type": "attachment"} for f in ("psw", "assembly", "other")]
    results = []
    for suffix in ("", "_trial"):
        results.append({"field_key": "field_ppap" + suffix, "type": "select", "options": [{"key": k} for k in ("701", "702", "703")]})
        results.extend({"field_key": f + suffix, "type": "multi_text"} for f in ("field_checks", "field_opinion"))

    def save(scope, inputs, revision=0, **changes):
        outputs = output_bindings()
        if scope == TRIAL:
            outputs = output_bindings(opinion="field_opinion_trial", checks="field_checks_trial")
            outputs["conclusion"]["field_key"] = "field_ppap_trial"
        settings = {"customer": "uaes", "type_fields": inputs, "outputs": {**outputs, **changes}} if inputs else None
        return submissions.save_space_settings(store, admin, space, "story", settings, attachments, results, scope=scope, expected_revision=revision)

    supplier = save(SUPPLIER, [PSW])
    trial = save(TRIAL, [ASSEMBLY, REFERENCE])
    return store, admin, space, supplier, trial, save


def test_one_auditor_per_field_and_one_writer_per_result(configured):
    store, _, space, supplier, trial, save = configured
    revision = trial["revision"]
    with pytest.raises(submissions.SettingsRefused, match="reference_required") as missing:
        save(TRIAL, [ASSEMBLY], revision)
    assert "PSW" in missing.value.message
    with pytest.raises(submissions.SettingsRefused, match="unused_reference"):
        save(TRIAL, [{**ASSEMBLY, "type_code": "E02"}, REFERENCE], revision)
    with pytest.raises(submissions.SettingsRefused, match="duplicate_reference"):
        save(TRIAL, [ASSEMBLY, REFERENCE, {**PSW, "field_key": "other"}], revision)
    with pytest.raises(submissions.SettingsRefused, match="field_bound_twice"):
        save(TRIAL, [ASSEMBLY, PSW], revision)
    with pytest.raises(submissions.SettingsRefused, match="field_bound_twice"):
        save(TRIAL, [ASSEMBLY, REFERENCE], revision, feedback={"assembly": "field_opinion"})
    assert submissions.space_settings(store, space, "story", "10", "trial") == trial
    assert submissions.space_settings(store, space, "story", "10", "supplier") == supplier

    # Disabling the supplier node releases the original for a single combined audit.
    save(SUPPLIER, None, supplier["revision"])
    assert submissions.space_settings(store, space, "story", "10", "supplier") is None
    assert submissions.space_settings(store, space, "story", "10", "trial") == trial
    assert save(TRIAL, [ASSEMBLY, PSW], revision)["type_fields"] == [PSW, ASSEMBLY]


def test_native_template_and_node_isolate_concurrent_submissions_and_receipts(configured, monkeypatch):
    store, admin, space, supplier, trial, save = configured
    psw, assembly = [{"field_key": key, "field_value": [{"uid": key, "name": key + ".pdf"}]} for key in ("psw", "assembly")]
    nodes = [{"id": "supplier", "name": "递交", "fields": [psw]}, {"id": "trial", "name": "试装", "fields": [assembly, psw]}]
    row = {"template_id": 10, "fields": [], "workflow_infos": {"workflow_nodes": nodes}}
    client = MeegoClient(None, store.settings)
    monkeypatch.setattr(client, "work_item_row", lambda *args, **kwargs: row)
    monkeypatch.setattr(client, "field_catalog", lambda *args: [{"field_key": f, "field_type_key": "multi_file"} for f in ("psw", "assembly", "other")])

    def view(node_id):
        return submissions.read_current(store, space, ITEM, client, admin.subject, node_id=node_id)

    with pytest.raises(ValueError, match="meego_node_required"):
        view(None)
    chosen, listed = view("")
    assert chosen == supplier and [n["name"] for n in listed["nodes"]] == ["递交", "试装"]
    assert view("trial")[0] == trial
    assert view("other")[0] is None
    nodes[1]["fields"] = [psw]
    assert view("")[1]["nodes"] == [{"node_id": "supplier", "name": "递交"}]
    nodes[0]["fields"] = []
    assert view("")[0] is None and not view("")[1]["nodes"]
    nodes[1]["fields"] = [assembly, psw]
    assert view("")[0] == trial
    nodes[0]["fields"] = [psw]
    ref = ITEM.object_ref()
    together = Barrier(4)

    def send(scope, request_id, *, race=False, basis="confirmed"):
        chosen, listed = view(scope["node_id"])
        name = next(node["name"] for node in listed["nodes"] if node["node_id"] == scope["node_id"])
        if race:
            together.wait(timeout=10)
        return submissions.submit(store, admin, space, admin.subject, ref, request_id, chosen, listed["files"], None, listed["visible_sources"], expected_basis=basis, node_name=name)

    # One supplier click delivered twice, alongside two distinct clicks on the other node.
    supplier_request = str(uuid4())
    with ThreadPoolExecutor(max_workers=4) as pool:
        supplier_attempts = [pool.submit(send, SUPPLIER, supplier_request, race=True) for _ in range(2)]
        trial_attempts = [pool.submit(send, TRIAL, str(uuid4()), race=True) for _ in range(2)]
    (submitted, created), (replayed, replay_created) = [a.result() for a in supplier_attempts]
    assert submitted == replayed and created != replay_created
    assert [str(a.exception()) for a in trial_attempts if a.exception()] == ["submission_preparing"]
    trial_receipt, trial_created = next(a.result() for a in trial_attempts if not a.exception())
    assert trial_created
    for node in nodes:
        node["name"] += "（改名）"
    for own, other, receipt, name in ((SUPPLIER, TRIAL, submitted, "递交"), (TRIAL, SUPPLIER, trial_receipt, "试装")):
        sid = receipt["request_id"]
        assert send(own, sid) == (receipt, False)
        assert submissions.load(store, sid)["node_name"] == name
        with pytest.raises(ValueError, match="idempotency_conflict"):
            send(other, sid)
        with pytest.raises(ValueError, match="idempotency_conflict"):
            send(own, sid, basis="changed")
        visible = view(own["node_id"])[1]["visible_sources"]
        assert submissions.read(store, space, ref, sid, visible, scope=other) is None
        with store._conn() as conn:
            assert submissions.latest(conn, space, ref, visible, scope=own) == receipt
    save(TRIAL, None, trial["revision"])
    assert view("trial")[0] is None and view(None)[0] == supplier
    row["template_id"] = 20
    assert view("supplier")[0] is None


def test_required_psw_archive_blocks_trial_submission_before_download(auth_store_factory, monkeypatch):
    with NativeSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        host.definitions.append({"field_key": "psw", "field_type_key": "multi_file", "field_name": "零件提交保证书"})
        host.files[0]["name"] = "试装单.xlsx"
        host.attachments["psw"] = [{**host.files[0], "uid": "psw", "name": "PSW.zip"}]
        space.configure([{**ASSEMBLY, "field_key": "field_files"}, REFERENCE])
        supplier = space.enter(space.supplier_key)
        shown = space.client.get(ITEM_PATH + "/summary", headers=supplier).raise_for_status().json()
        assert not shown["can_submit"] and shown["block"]["code"] == "unsupported_attachment_format"
        assert "PSW.zip" in shown["block"]["message"]
        request = str(uuid4())
        assert space.submit(supplier, request).status_code == 409
        assert space.submission(request) is None and not space.downloaded and space.charged() == (0, [])


def test_receipt_without_original_basis_can_be_read_but_not_replayed(auth_store_factory, monkeypatch):
    with NativeSpace(auth_store_factory, monkeypatch) as space:
        space.configure()
        supplier = space.enter(space.supplier_key)
        path = ITEM_PATH + "/submissions"
        command = space.submit_command(supplier)
        sid = command["request_id"]
        assert space.client.post(path, headers=supplier, json=command).status_code == 202
        submissions.block(space.api, sid, "submission_changed")
        with space.seed._conn() as conn:
            conn.execute("UPDATE product.meego_submissions SET contract=contract-'expected_basis'-'expected_round_id' WHERE id=%s", (sid,))
        receipt = space.client.get(f"{path}/{sid}", headers=supplier).raise_for_status().json()["submission"]
        assert receipt["state"] == "blocked"
        denied = space.client.post(path, headers=supplier, json=command)
        assert (denied.status_code, denied.json()["error"]) == (409, "idempotency_conflict")


def test_work_item_form_ignores_node_context(configured, monkeypatch):
    store, admin, space, supplier, trial, save = configured
    for form in (supplier, trial):
        save(form["scope"], None, form["revision"])
    whole = save({"kind": "work_item"}, [PSW])
    client = MeegoClient(None, store.settings)
    monkeypatch.setattr(client, "work_item_row", lambda *args, **kwargs: {"fields": [{"field_key": "psw"}]})
    monkeypatch.setattr(client, "field_catalog", lambda *args: [{"field_key": "psw", "field_type_key": "multi_file"}])
    chosen, listed = submissions.read_current(store, space, ITEM, client, admin.subject, node_id="host-node")
    assert chosen == whole and listed["audit_fields_available"] and not listed["nodes"]
