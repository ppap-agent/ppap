"""Business scope and quantifiers stay independent of missing required facts."""

import fitz
import pytest
from audit.checker_lib.psw import LI_PSW
from audit.checkers.li.L17.checker import clause_3, clause_5
from audit.contracts import AuditInput
from audit.engine.checkers import psw_scope
from documents.original import Original
from PIL import Image, ImageChops


def write_pdf(path, pages):
    with fitz.open() as document:
        for index, (role, signature, stamp) in enumerate(pages):
            page = document.new_page(width=600, height=850)
            page.insert_text((30, 20), "EXAMPLE" if role == "example" else f"DOCUMENT {index}", fontsize=10)
            page.insert_text((30, 50), "零件提交保证书", fontname="china-s", fontsize=12)
            if role == "unknown":
                page.insert_text((30, 85), "供应商名称填写为：", fontname="china-s", fontsize=10)
                page.insert_text((30, 100), "ROLE:UNKNOWN", fontsize=10)
            page.insert_text((400, 600), "公司名称（公司章）", fontname="china-s", fontsize=8)
            page.insert_text((40, 640), "经授权的供方代表签字", fontname="china-s", fontsize=8)
            page.insert_text((350, 640), "日期", fontname="china-s", fontsize=8)
            page.insert_text((40, 740), "认可情况", fontname="china-s", fontsize=8)
            if stamp:
                page.draw_rect(fitz.Rect(450, 625, 500, 665), color=(1, 0, 0), fill=(1, 0, 0))
            if signature:
                page.draw_rect(fitz.Rect(200, 632, 250, 640), color=(0, 1, 0), fill=(0, 1, 0))
        document.save(path)
    return path


@pytest.fixture(autouse=True)
def controlled_vision(monkeypatch):
    import io

    monkeypatch.setenv("PPAP_MODEL_VISION_MODEL", "controlled")
    monkeypatch.setenv("PPAP_MODEL_VISION_API_KEY", "controlled")
    monkeypatch.setenv("PPAP_MODEL_VISION_BASE_URL", "https://controlled.invalid")
    calls = []

    async def observe(images, prompt, *, response_schema, **kwargs):
        calls.append(tuple(response_schema["schema"]["properties"]))
        stamp = signature = False
        for data in images:
            with Image.open(io.BytesIO(data)) as image:
                rgb = image.convert("RGB")
                stamp |= ImageChops.subtract(rgb.getchannel("R"), rgb.getchannel("G")).getbbox() is not None
                signature |= ImageChops.subtract(rgb.getchannel("G"), rgb.getchannel("R")).getbbox() is not None
        values = {
            "psw_stamp_present": stamp,
            "psw_stamp_ending_text": "公司" if stamp else "",
            "psw_stamp_ends_with_company": {"value": stamp, "reason": "受控公司章标记可见" if stamp else "受控原图没有实际章"},
            "authorized_signature_present": signature,
            "authorization_table_present": "AUTH:BODY" in prompt,
            "authorization_company_stamp_present": stamp,
            "psw_reference_content": None if "ROLE:UNKNOWN" in prompt else "EXAMPLE" in prompt,
        }
        return {field: values.get(field) for field in response_schema["schema"]["properties"]}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.read_visual_facts", observe)
    return calls


def checker(path):
    doc = Original("frozen-scope", path)
    return lambda rule_no: {3: clause_3, 5: clause_5}[rule_no](doc)


def signature_result(path):
    return checker(path)(5)


@pytest.mark.parametrize("sample", [(False, False), (True, True)])
@pytest.mark.parametrize("reverse", [False, True])
def test_adding_or_moving_reference_forms_does_not_change_business_result(tmp_path, sample, reverse):
    actual = ("business", True, True)
    reference = ("example", *sample)
    pages = [reference, actual] if reverse else [actual, reference]
    assert signature_result(write_pdf(tmp_path / "actual.pdf", [actual])).status == "PASS"
    assert signature_result(write_pdf(tmp_path / "mixed.pdf", pages)).status == "PASS"


def test_good_example_cannot_repair_a_missing_business_seal(tmp_path):
    path = write_pdf(tmp_path / "missing.pdf", [("business", True, False), ("example", True, True)])
    assert signature_result(path).status == "NG"


def test_multiple_forms_on_a_confirmed_reference_page_do_not_poison_business_scope(tmp_path):
    path = write_pdf(tmp_path / "reference-multiple-forms.pdf", [("business", True, True), ("example", False, False)])
    with fitz.open(path) as document:
        page = document[1]
        page.insert_text((40, 780), "经授权的供方代表签字", fontname="china-s", fontsize=8)
        page.insert_text((40, 810), "认可情况", fontname="china-s", fontsize=8)
        document.saveIncr()
    assert signature_result(path).status == "PASS"


@pytest.mark.parametrize("reverse", [False, True])
def test_signature_and_seal_from_different_business_forms_cannot_be_spliced(tmp_path, reverse):
    pages = [("business", True, False), ("business", False, True)]
    path = write_pdf(tmp_path / "two-objects.pdf", pages[::-1] if reverse else pages)
    assert signature_result(path).status == "NG"


@pytest.mark.parametrize("second,expected", [("business", "NG"), ("example", "PASS")])
def test_each_business_warrant_must_give_a_submission_reason(tmp_path, monkeypatch, second, expected):
    path = write_pdf(tmp_path / "two-warrants.pdf", [("business", True, True), (second, True, True)])

    def observe(images, fields, witness, *, field_scopes, **kwargs):
        output = {}
        for field, scopes in field_scopes.items():
            for scope in scopes:
                page = int(scope.split(":")[-1])
                value = field == "submission_any_checked" and page == 1
                loc = next(img.locator for img in images if img.locator.get("page") == page)
                witness({**loc, "fact": field, "observed_value": value, "coverage": "complete"}, f"{field}={value}", visual=True)
                output.setdefault(scope, {})[field] = value
        return output

    monkeypatch.setattr(psw_scope, "observe_ocr_scopes", observe)
    proof = psw_scope.prove_psw_pdf_rule(AuditInput(audit_id="original", file_url=str(path)), 7, rule_text="每份保证书须填写提交原因", cache={}, policy=LI_PSW)
    assert proof.status == expected


def test_blank_business_form_stays_in_scope(tmp_path):
    path = write_pdf(tmp_path / "blank-business.pdf", [("business", True, True), ("business", False, False)])
    assert signature_result(path).status == "NG"


def test_only_filled_examples_cannot_create_a_business_pass(tmp_path):
    path = write_pdf(tmp_path / "only-example.pdf", [("example", True, True)])
    result = signature_result(path)
    assert result.status == "NG"
    assert any(source.excerpt == "EXAMPLE" for source in result.proof.cited_sources())


def test_reference_plus_an_unlocated_page_does_not_prove_an_empty_business_scope(tmp_path):
    path = write_pdf(tmp_path / "unlocated-page.pdf", [("example", True, True)])
    with fitz.open(path) as document:
        page = document.new_page(width=600, height=850)
        page.insert_text((30, 40), "UNLOCATED CONTENT", fontsize=12)
        document.saveIncr()
    assert signature_result(path).status == "UNABLE"


def test_unresolved_role_cannot_be_silently_excluded(tmp_path):
    path = write_pdf(tmp_path / "unknown-role.pdf", [("business", True, True), ("unknown", True, False)])
    assert signature_result(path).status == "UNABLE"


def test_an_unresolved_member_that_satisfies_the_predicate_cannot_change_all(tmp_path):
    path = write_pdf(tmp_path / "nondecisive-role.pdf", [("business", True, True), ("unknown", True, True)])
    assert signature_result(path).status == "PASS"


def test_only_unresolved_members_cannot_prove_a_required_business_object_exists(tmp_path):
    path = write_pdf(tmp_path / "no-established-business.pdf", [("unknown", True, True)])
    assert signature_result(path).status == "UNABLE"


def test_a_guides_reference_role_is_independent_of_its_blank_business_fields(tmp_path, monkeypatch, controlled_vision):
    from audit.engine.checkers import ocr_visual_facts as client

    original = client.read_visual_facts

    async def guide_role(*args, **kwargs):
        facts = await original(*args, **kwargs)
        if "psw_reference_content" in facts:
            facts["psw_reference_content"] = True
        return facts

    monkeypatch.setattr(client, "read_visual_facts", guide_role)
    path = write_pdf(tmp_path / "guided-form.pdf", [("business", True, True), ("unknown", False, False)])
    assert signature_result(path).status == "PASS"
    assert sum("psw_reference_content" in fields for fields in controlled_vision) == 2


def test_removing_a_required_mark_never_removes_the_business_object(tmp_path):
    good = write_pdf(tmp_path / "before.pdf", [("business", True, True), ("example", True, True)])
    missing = write_pdf(tmp_path / "after.pdf", [("business", True, False), ("example", True, True)])
    assert signature_result(good).status == "PASS"
    assert signature_result(missing).status == "NG"


def test_known_business_counterexample_is_not_rescued_by_an_unresolved_role(tmp_path):
    path = write_pdf(tmp_path / "counterexample.pdf", [("business", True, False), ("unknown", True, True)])
    assert signature_result(path).status == "NG"


@pytest.mark.parametrize(
    ("first_role", "second_role", "has_valid", "expected"),
    [
        ("business", "business", False, "NG"),
        ("business", "business", True, "PASS"),
        ("business", "unknown", True, "PASS"),
        ("example", "business", False, "NG"),
        ("unknown", "business", False, "UNABLE"),
    ],
)
def test_authorization_body_and_company_stamp_belong_to_one_confirmed_object(tmp_path, monkeypatch, first_role, second_role, has_valid, expected):
    force_department_stamp(monkeypatch)
    path = write_pdf(tmp_path / "authorization-role.pdf", [("business", True, True)])
    with fitz.open(path) as pdf:
        for role, body, stamp in ((first_role, True, first_role != "business" or has_valid), (second_role, False, True)):
            page = pdf.new_page(width=600, height=850)
            page.insert_text((30, 40), "部门章授权声明", fontname="china-s", fontsize=12)
            page.insert_text((30, 80), "AUTH:BODY" if body else "AUTH:LIST")
            if role == "example":
                page.insert_text((30, 110), "EXAMPLE")
            if role == "unknown":
                page.insert_text((30, 110), "供应商名称填写为：", fontname="china-s")
                page.insert_text((30, 140), "ROLE:UNKNOWN")
            if stamp:
                page.draw_rect(fitz.Rect(450, 625, 500, 665), color=(1, 0, 0), fill=(1, 0, 0))
        pdf.saveIncr()
    assert checker(path)(3).status == expected


def test_unknown_company_fact_is_not_asked_again_under_another_protocol(tmp_path, monkeypatch, controlled_vision):
    from audit.engine.checkers import ocr_visual_facts as client

    original = client.read_visual_facts

    async def unknown_company(*args, **kwargs):
        facts = await original(*args, **kwargs)
        if "psw_stamp_ends_with_company" in facts:
            facts["psw_stamp_ends_with_company"] = {"value": None, "reason": "受控原图无法确认印章最终文字"}
        return facts

    monkeypatch.setattr(client, "read_visual_facts", unknown_company)
    agent = checker(write_pdf(tmp_path / "unknown-ending.pdf", [("business", True, True)] * 2))
    assert agent(3).status == "UNABLE"
    assert all("psw_stamp_ending_text" not in fields for fields in controlled_vision)
    assert sum("psw_stamp_ends_with_company" in fields for fields in controlled_vision) == 4
    count = len(controlled_vision)
    assert agent(3).status == "UNABLE"
    assert len(controlled_vision) == count


def test_disagreed_role_stays_unknown_without_a_third_observation(tmp_path, monkeypatch, controlled_vision):
    from audit.engine.checkers import ocr_visual_facts as client

    original = client.read_visual_facts

    async def disagreed_role(*args, **kwargs):
        facts = await original(*args, **kwargs)
        if "psw_reference_content" in facts:
            facts["psw_reference_content"] = client.current_ocr_observation() == 1
        return facts

    monkeypatch.setattr(client, "read_visual_facts", disagreed_role)
    agent = checker(write_pdf(tmp_path / "role-disagreement.pdf", [("business", True, True), ("unknown", True, False)]))
    assert agent(5).status == "UNABLE"
    assert sum("psw_reference_content" in fields for fields in controlled_vision) == 2
    count = len(controlled_vision)
    assert agent(5).status == "UNABLE"
    assert len(controlled_vision) == count


def test_resolving_a_business_role_keeps_the_plan_and_cached_facts(tmp_path, monkeypatch, controlled_vision):
    from audit.engine.checkers import ocr_visual_facts as client

    original = client.read_visual_facts

    async def business_role(*args, **kwargs):
        facts = await original(*args, **kwargs)
        if "psw_reference_content" in facts:
            facts["psw_reference_content"] = False
        return facts

    monkeypatch.setattr(client, "read_visual_facts", business_role)
    path = write_pdf(tmp_path / "business-with-guidance.pdf", [("unknown", True, True)])
    original_bytes = path.read_bytes()
    agent = checker(path)
    assert agent(5).status == "PASS"
    count = len(controlled_vision)
    assert agent(5).status == "PASS"
    assert len(controlled_vision) == count
    assert all("psw_stamp_ends_with_company" not in fields for fields in controlled_vision)
    result = agent(3)
    assert result.status == "PASS"
    assert controlled_vision[count:] == [("psw_stamp_ends_with_company",)] * 2
    assert agent(3).status == "PASS"
    assert len(controlled_vision) == count + 2
    assert result.evidence and result.evidence.sources
    locations = [{**source.locator.model_dump(mode="json"), "file_version_id": source.file_version_id} for source in result.evidence.sources]
    assert all(location["file_version_id"] == "frozen-scope" and location["page"] == 1 for location in locations)
    assert path.read_bytes() == original_bytes


@pytest.mark.parametrize("repeated_header", [False, True])
def test_reference_exclusion_does_not_make_section_fragments_independent_objects(tmp_path, repeated_header):
    path = write_pdf(tmp_path / "section-fragments.pdf", [("business", True, False), ("business", False, True), ("example", True, True)])
    with fitz.open(path) as document:
        for index, page in enumerate(list(document)[:2]):
            label = ("认可情况" if index == 0 else "经授权的供方代表签字") if repeated_header else "零件提交保证书"
            for bounds in page.search_for(label):
                page.add_redact_annot(bounds)
            page.apply_redactions()
        document.saveIncr()
    assert signature_result(path).status == "UNABLE"


def force_department_stamp(monkeypatch):
    from audit.engine.checkers import ocr_visual_facts as client

    original = client.read_visual_facts

    async def department_stamp(*args, **kwargs):
        facts = await original(*args, **kwargs)
        if "psw_stamp_ends_with_company" in facts:
            facts["psw_stamp_ends_with_company"] = {"value": False, "reason": "受控原图显示部门专用章"}
        return facts

    monkeypatch.setattr(client, "read_visual_facts", department_stamp)


@pytest.mark.parametrize("witness", [False, True])
def test_authorization_exists_is_composed_per_object_through_psw(tmp_path, monkeypatch, witness):
    path = write_pdf(tmp_path / "authorization.pdf", [("business", True, True)])
    with fitz.open(path) as document:
        objects = [(True, False), (False, True)]
        if witness:
            objects.append((True, True))
        for body, seal in objects:
            page = document.new_page(width=600, height=850)
            page.insert_text((30, 40), "部门章授权声明", fontname="china-s", fontsize=12)
            page.insert_text((30, 80), "AUTH:BODY" if body else "AUTH:LIST", fontsize=10)
            if seal:
                page.draw_rect(fitz.Rect(450, 625, 500, 665), color=(1, 0, 0), fill=(1, 0, 0))
        document.saveIncr()
    force_department_stamp(monkeypatch)
    # Adding the sealed statement leaves two actual authorization forms. Both frozen customer rules require review.
    assert checker(path)(3).status == ("UNABLE" if witness else "NG")


def test_separate_authorizations_on_one_page_are_not_a_composite_witness(tmp_path, monkeypatch):
    path = write_pdf(tmp_path / "two-authorizations-one-page.pdf", [("business", True, True)])
    with fitz.open(path) as document:
        page = document.new_page(width=600, height=850)
        page.insert_text((30, 40), "部门章授权声明", fontname="china-s", fontsize=12)
        page.insert_text((30, 80), "AUTH:BODY", fontsize=10)
        page.insert_text((30, 400), "部门章授权声明", fontname="china-s", fontsize=12)
        page.insert_text((30, 440), "AUTH:LIST", fontsize=10)
        page.draw_rect(fitz.Rect(450, 625, 500, 665), color=(1, 0, 0), fill=(1, 0, 0))
        document.saveIncr()
    force_department_stamp(monkeypatch)
    assert checker(path)(3).status == "UNABLE"


def test_seal_rule_cannot_take_a_company_seal_from_an_example(tmp_path):
    path = write_pdf(tmp_path / "example-company-seal.pdf", [("business", True, False), ("example", True, True)])
    assert checker(path)(3).status == "NG"


def test_one_business_fact_disagreement_is_not_a_quantifier_counterexample(tmp_path, monkeypatch):
    from audit.engine.checkers import ocr_visual_facts as client

    original = client.read_visual_facts

    async def disagreed_seal(*args, **kwargs):
        facts = await original(*args, **kwargs)
        if "psw_stamp_present" in facts:
            facts["psw_stamp_present"] = client.current_ocr_observation() == 1
        return facts

    monkeypatch.setattr(client, "read_visual_facts", disagreed_seal)
    path = write_pdf(tmp_path / "one-fact.pdf", [("business", True, True), ("example", True, True)])
    assert signature_result(path).status == "UNABLE"


def test_scope_diagnostics_do_not_log_page_text_or_file_name(tmp_path, caplog):
    path = write_pdf(tmp_path / "sensitive-customer.pdf", [("business", True, True), ("unknown", True, False)])
    result = signature_result(path)
    assert result.status == "UNABLE"
    assert any(point.kind == "unread_gap" and "范围" in point.reason for point in result.proof.proof_points())
    assert '"pages":[2]' in caplog.text
    assert "psw_reference_content" in caplog.text
    assert path.name not in caplog.text
    assert "ROLE:UNKNOWN" not in caplog.text
    assert "供应商名称填写为" not in caplog.text


@pytest.mark.parametrize("signature_witness", [None, {}, {"observed_value": False}])
def test_seal_witness_cannot_stand_in_for_signature_and_known_failure_keeps_the_other_pages_gap(tmp_path, monkeypatch, signature_witness):
    path = write_pdf(tmp_path / "field-sources.pdf", [("business", True, True), ("business", True, True)])

    def located_field_evidence(images, fields, witness, *, field_scopes, **kwargs):
        result = {}
        for field, scopes in field_scopes.items():
            for scope in scopes:
                page = int(scope.split(":")[-1])
                value = True if page == 1 else (None if field == "authorized_signature_present" else False)
                image = next(i for i in images if i.locator.get("page") == page)
                if field == "psw_stamp_present":
                    witness({**image.locator, "fact": field, "coverage": "complete", "observed_value": value, "bbox": [450, 625, 500, 665]}, str(value), visual=True)
                elif field == "authorized_signature_present" and signature_witness is not None:
                    witness({**image.locator, "fact": field, **signature_witness}, "", visual=True)
                result.setdefault(scope, {})[field] = value
        return result

    monkeypatch.setattr(psw_scope, "observe_ocr_scopes", located_field_evidence)
    result = signature_result(path)
    assert result.status == "NG"
    defects = [o.defect for o in result.proof.outcomes if o.kind == "violated"]
    gaps = [o.gap for o in result.proof.outcomes if o.kind == "undetermined"]
    assert defects and any(src.locator.page == 2 for src in defects[0].sources)
    assert gaps
    first = write_pdf(tmp_path / "only-a-seal-position.pdf", [("business", True, True)])
    one = signature_result(first)
    assert one.status == "UNABLE"


@pytest.mark.parametrize("clause", [clause_3, clause_5])
def test_host_uses_only_warrant_fields_from_the_selected_business_page(tmp_path, controlled_vision, clause):
    from audit.checker_core import ProofChecker, proof_text_reader
    from audit.contracts import GroupContextInput
    from audit.presets import preset_clause_text

    path = write_pdf(tmp_path / "warrant.pdf", [("business", True, True), ("example", True, True)])
    version = "frozen-scope"
    batch = GroupContextInput(by_audit_id={version: AuditInput(audit_id=version, file_url=str(path))})
    proof = clause(Original(version, path), batch).proof
    assert proof and proof.status == "PASS"
    count = len(controlled_vision)
    reader = proof_text_reader({version: path}, group=batch)

    def accepts(fields):
        return ProofChecker.verify_clause_proof(
            proof.model_copy(update={"optical_fields": fields}),
            target_version=version,
            allowed_versions={version},
            rule_text=preset_clause_text("理想", clause.identifier),
            text_reader=reader,
            field_criteria=clause.criteria_at(batch.audit_at),
        ).ok

    first, *rest = proof.optical_fields
    assert accepts(proof.optical_fields)
    assert not accepts(tuple(rest))
    assert not accepts((*proof.optical_fields, first))
    wrong_page = first.source.locator.model_copy(update={"page": 2})
    for change in (
        {"name": "comments_present"},
        {"value": "true"},
        {"value": False},
        {"source": first.source.model_copy(update={"locator": wrong_page})},
        {"source": first.source.model_copy(update={"kind": "structure"})},
    ):
        assert not accepts((first.model_copy(update=change), *rest))
    assert len(controlled_vision) == count
