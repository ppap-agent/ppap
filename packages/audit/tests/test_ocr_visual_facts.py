"""Dedicated OCR responses require source scope, positions and full negatives."""

import asyncio
from contextlib import contextmanager
from copy import deepcopy
from unittest.mock import Mock

import pytest
from audit.engine.checkers.ocr_visual_facts import OcrImage, observe_ocr_images, request_ocr_visual_facts
from documents.ai import AIError
from documents.ocr.observation import current_ocr_observation


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setenv("PPAP_MODEL_VISION_MODEL", "controlled-ocr")
    monkeypatch.setenv("PPAP_MODEL_VISION_API_KEY", "controlled-noncredential")
    monkeypatch.setenv("PPAP_MODEL_VISION_BASE_URL", "https://ocr.invalid/v1")


def images():
    return [OcrImage(b"controlled-image", {"scope": "pdf:2", "page": 2, "bbox": [10, 20, 110, 220], "context": True}, 100, 200)]


def response(value=False, *, scope="pdf:2", index=0):
    return [{"scope": scope, "value": value, "sources": [{"image_index": index, "bbox": [0, 0, 1, 1]}], "covered_image_indices": [index], "coverage": "complete", "excerpt": "可见区域"}]


def install(monkeypatch, raw):
    calls = []

    async def read(image_paths, prompt, **kwargs):
        if current_ocr_observation() != 2:
            calls.append((image_paths, prompt, kwargs))
        return deepcopy(raw)

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.read_visual_facts", read)
    return calls


@contextmanager
def invalid_output(rule=""):
    """An answer outside the visual fact protocol is a failed model read with its code, never a verdict."""
    with pytest.raises(AIError) as failure:
        yield
    assert failure.value.code == "invalid_output" and rule in str(failure.value.__cause__)


def install_scoped(monkeypatch, values):
    async def read(data, prompt, *, response_schema, **kwargs):
        fields = response_schema["schema"]["properties"]
        (scope,) = next(iter(fields.values()))["items"]["properties"]["scope"]["enum"]
        return {field: response(values[scope], scope=scope) for field in fields}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.read_visual_facts", read)


def test_source_located_ocr_fact_uses_dedicated_responses(monkeypatch):
    calls = install(monkeypatch, {"checked": response(False)})
    witness = Mock()
    assert observe_ocr_images(images(), {"checked": "此区域实际勾选"}, witness) == {"checked": False}
    assert len(calls) == 1
    location = witness.call_args.args[0]
    assert location["page"] == 2 and location["bbox"] == [10, 20, 110, 220]
    assert location["engine"] == "ocr_llm"


def test_sync_transport_works_inside_an_existing_async_loop(monkeypatch):
    install(monkeypatch, {"field": []})

    async def caller():
        return request_ocr_visual_facts(images=[b"one"], prompt="facts", response_schema={})

    assert asyncio.run(caller()) == {"field": []}


@pytest.mark.parametrize("change", ["missing_position", "wrong_scope", "omitted_scope", "duplicate_scope", "out_of_bounds", "wrong_type", "unseen_image"])
def test_invalid_provenance_is_a_protocol_error(monkeypatch, change):
    raw = {"checked": response(False)}
    item = raw["checked"][0]
    if change == "missing_position":
        item["sources"] = []
    elif change == "wrong_scope":
        item["scope"] = "pdf:3"
    elif change == "omitted_scope":
        raw["checked"] = []
    elif change == "duplicate_scope":
        raw["checked"] *= 2
    elif change == "out_of_bounds":
        item["sources"][0]["bbox"] = [0, 0, 1.1, 1]
    elif change == "wrong_type":
        item["value"] = "false"
    else:
        item["sources"][0]["image_index"] = 3
    install(monkeypatch, raw)
    with invalid_output():
        observe_ocr_images(images(), {"checked": "实际勾选"}, Mock())


def test_false_without_complete_context_is_unknown(monkeypatch):
    raw = {"checked": response(False)}
    raw["checked"][0]["covered_image_indices"] = []
    install(monkeypatch, raw)
    assert observe_ocr_images(images(), {"checked": "实际勾选"}, Mock()) == {"checked": None}


def test_two_business_pages_conflict_instead_of_selecting_one(monkeypatch):
    frames = images() + [OcrImage(b"other", {"scope": "pdf:3", "page": 3, "bbox": [0, 0, 100, 200], "context": True}, 100, 200)]
    install_scoped(monkeypatch, {"pdf:2": False, "pdf:3": True})
    assert observe_ocr_images(frames, {"checked": "实际勾选"}, Mock()) == {"checked": None}


def test_native_known_value_wins_over_ocr(monkeypatch):
    install(monkeypatch, {"checked": response(True)})
    assert observe_ocr_images(images(), {"checked": "实际勾选"}, Mock(), native_by_scope={"checked": {"pdf:2": False}}) == {"checked": False}


def test_global_existence_any_true_needs_no_false_override(monkeypatch):
    frames = images() + [OcrImage(b"other", {"scope": "pdf:3", "page": 3, "context": True}, 100, 200)]
    install_scoped(monkeypatch, {"pdf:2": False, "pdf:3": True})
    assert observe_ocr_images(frames, {"seal": "文件中存在实际印章"}, Mock(), any_fields=frozenset({"seal"})) == {"seal": True}


def test_missing_dedicated_config_does_not_borrow_text_credentials(monkeypatch):
    monkeypatch.setenv("PPAP_MODEL_VISION_MODEL", "")
    monkeypatch.setenv("PPAP_MODEL_TEXT_MODEL", "text-model")
    calls = install(monkeypatch, {})
    assert observe_ocr_images(images(), {"seal": "实际印章"}, Mock()) == {"seal": None}
    assert calls == []


def test_runtime_without_visual_capability_does_not_bypass_its_boundary(monkeypatch):
    from audit.engine.runtime import bind_runtime

    calls = install(monkeypatch, {})
    with bind_runtime(object()):
        assert observe_ocr_images(images(), {"seal": "实际印章"}, Mock()) == {"seal": None}
    assert calls == []


def test_pdf_context_and_crops_bound_actual_render_allocations(monkeypatch):
    from types import SimpleNamespace

    import fitz
    from audit.engine.checkers.visual_facts import _pdf_images

    allocations = []

    class Page:
        rect = fitz.Rect(0, 0, 1_000_000, 500_000)

        def set_rotation(self, value):
            pass

        def get_text(self):
            return ""

        def get_textbox(self, bounds):
            return ""

        def search_for(self, text):
            return []

        def get_image_info(self):
            return []

        def get_pixmap(self, *, matrix, clip, **kwargs):
            allocations.append((matrix.a * clip.width, matrix.d * clip.height))
            return SimpleNamespace(width=100, height=50, tobytes=lambda kind: b"controlled-png")

    class Document:
        needs_pass = False

        def __len__(self):
            return 1

        def __getitem__(self, key):
            return Page()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr("audit.engine.checkers.visual_facts.fitz.open", lambda path: Document())
    _pdf_images(SimpleNamespace(file_url="unallocated.pdf", audit_id="frozen"), [1], "a" * 64)
    assert allocations
    assert all(width * height <= 12_000_000 and max(width, height) <= 4096 for width, height in allocations)


def test_known_value_with_unreadable_coverage_remains_unknown(monkeypatch):
    raw = {"checked": response(True)}
    raw["checked"][0]["coverage"] = "unreadable"
    install(monkeypatch, raw)
    assert observe_ocr_images(images(), {"checked": "实际勾选"}, Mock()) == {"checked": None}


@pytest.mark.parametrize("oversize", ["excerpt", "sources"])
def test_oversized_summary_or_repeated_source_list_is_a_protocol_error(monkeypatch, oversize):
    raw = {"checked": response(False)}
    if oversize == "excerpt":
        raw["checked"][0]["excerpt"] = "x" * 161
    else:
        raw["checked"][0]["sources"] *= 5
    install(monkeypatch, raw)
    with invalid_output():
        observe_ocr_images(images(), {"checked": "实际勾选"}, Mock())


@pytest.mark.parametrize("field", ["fixture_numbered_cells_filled", "fixture_attachment_choices_readable"])
def test_universal_positive_fact_cannot_skip_original_context(monkeypatch, field):
    frames = images() + [OcrImage(b"crop", {"scope": "pdf:2", "bbox": [10, 20, 30, 40], "context": False}, 20, 20)]
    raw = {field: response(True, index=1)}
    install(monkeypatch, raw)
    assert observe_ocr_images(frames, {field: "所有适用区域均完整填入"}, Mock()) == {field: None}


def test_psw_stamp_presence_conflicts_across_business_pages_stay_unknown(monkeypatch):
    from audit.engine.checkers.visual_facts import _EXISTENCE_FIELDS

    frames = images() + [OcrImage(b"other", {"scope": "pdf:3", "page": 3, "context": True}, 100, 200)]
    install_scoped(monkeypatch, {"pdf:2": False, "pdf:3": True})
    assert observe_ocr_images(frames, {"psw_stamp_present": "保证书实际盖章"}, Mock(), any_fields=_EXISTENCE_FIELDS) == {"psw_stamp_present": None}


def test_psw_image_plan_only_magnifies_requested_regions(monkeypatch):
    from types import SimpleNamespace

    import fitz
    from audit.engine.checkers.visual_facts import _pdf_images

    labels = {"经授权的供方代表签字": (60, 610, 180, 622), "认可情况": (60, 700, 110, 712), "提交结果": (60, 420, 110, 432)}

    class Page:
        rect = fitz.Rect(0, 0, 595, 842)

        def set_rotation(self, value):
            pass

        def get_text(self):
            return ""

        def get_textbox(self, bounds):
            return ""

        def search_for(self, text):
            return [fitz.Rect(labels[text])] if text in labels else []

        def get_image_info(self):
            return [{"bbox": bounds} for bounds in [(60, 50, 130, 70), (150, 612, 200, 638), (430, 615, 490, 675)]]

        def get_pixmap(self, **kwargs):
            return SimpleNamespace(width=100, height=100, tobytes=lambda kind: b"controlled-png")

    class Document:
        needs_pass = False

        def __len__(self):
            return 1

        def __getitem__(self, key):
            return Page()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr("audit.engine.checkers.visual_facts.fitz.open", lambda path: Document())
    audit = SimpleNamespace(file_url="unallocated.pdf", audit_id="frozen")
    core, _ = _pdf_images(audit, [1], "a" * 64, {"psw_stamp_ending_text": "末端原字", "authorized_signature_present": "签字", "approved_checked": "批准"})
    assert len(core) == 4
    assert core[0].locator["context"] is True
    assert not any(image.locator["bbox"][1] < 500 for image in core[1:])
    submission, _ = _pdf_images(audit, [1], "a" * 64, {"dimensional_checked": "尺寸提交结果"})
    assert len(submission) == 1
    assert 400 < submission[0].locator["bbox"][1] < 450
    assert submission[0].locator["bbox"][3] < 610


@pytest.mark.parametrize("value", ["司", "示例有限公司部门专用章"])
def test_seal_ending_has_bounded_original_characters(monkeypatch, value):
    install(monkeypatch, {"psw_stamp_ending_text": response(value)})
    with invalid_output("two to six"):
        observe_ocr_images(images(), {"psw_stamp_ending_text": "末端原字"}, Mock())


def test_known_fact_schema_requires_sources_including_absence():
    """The provider must not be offered complete negatives the reader rejects."""
    from audit.engine.checkers.ocr_visual_facts import _schema

    fields = {"psw_stamp_present": "实际印章", "psw_stamp_ending_text": "末端原字"}
    schema = _schema(fields, dict.fromkeys(fields, ["pdf:3", "pdf:5"]))
    for name in fields:
        item = schema["schema"]["properties"][name]["items"]
        known, unknown = item["anyOf"]
        assert known["properties"]["sources"]["minItems"] == 1
        assert unknown["properties"]["sources"].get("minItems", 0) == 0


@pytest.mark.parametrize("extra_scope,reason", [(True, "does not match the request schema"), (False, "no original source")])
def test_negative_with_empty_sources_from_recorded_provider_response_remains_error(monkeypatch, extra_scope, reason):
    # Recorded failure shape: two complete original pages, no cited region.
    frames = images() + [OcrImage(b"second-page", {"scope": "pdf:5", "page": 5, "bbox": [0, 0, 100, 200], "context": True}, 100, 200)]
    raw = {"psw_stamp_present": response(False)}
    if extra_scope:
        raw["psw_stamp_present"] += response(False, scope="pdf:5", index=1)
    for observation in raw["psw_stamp_present"]:
        observation["sources"] = []
    install(monkeypatch, raw)
    with invalid_output(reason):
        observe_ocr_images(frames, {"psw_stamp_present": "实际印章"}, Mock())


def test_multiple_business_pages_have_independent_requests_and_shared_aggregation(monkeypatch):
    frames = images() + [OcrImage(b"second", {"scope": "pdf:3", "context": True}, 100, 200)]
    calls = []

    async def read(data, prompt, *, response_schema, **kwargs):
        fields = response_schema["schema"]["properties"]
        scopes = fields["checked"]["items"]["properties"]["scope"]["enum"]
        assert len(data) == 1 and len(scopes) == 1
        scope = scopes[0]
        if current_ocr_observation() != 2:
            calls.append(scope)
        assert ("PAGE_TWO" in prompt) == (scope == "pdf:2")
        assert ("PAGE_THREE" in prompt) == (scope == "pdf:3")
        item = fields["checked"]["items"]["properties"]
        assert item["sources"]["items"]["properties"]["image_index"]["enum"] == [0]
        assert item["covered_image_indices"]["items"]["enum"] == [0]
        return {field: response(scope == "pdf:3", scope=scope) for field in fields}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.read_visual_facts", read)
    result = observe_ocr_images(frames, {"checked": "实际勾选", "seal": "实际印章"}, Mock(), any_fields=frozenset({"seal"}), context_by_scope={"pdf:2": "PAGE_TWO", "pdf:3": "PAGE_THREE"})
    assert result == {"checked": None, "seal": True}
    assert calls == ["pdf:2", "pdf:3"]


def test_successful_page_and_failed_page_are_not_requested_again(monkeypatch):
    frames = images() + [OcrImage(b"second", {"scope": "pdf:3", "context": True}, 100, 200)]
    calls = []

    async def read(data, prompt, *, response_schema, **kwargs):
        (scope,) = response_schema["schema"]["properties"]["checked"]["items"]["properties"]["scope"]["enum"]
        if current_ocr_observation() != 2:
            calls.append(scope)
        if scope == "pdf:3":
            raise ValueError("OCR visual coverage is invalid")
        return {"checked": response(False, scope=scope)}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.read_visual_facts", read)
    cache = {}
    for _ in range(2):
        with pytest.raises(ValueError, match="coverage is invalid"):
            observe_ocr_images(frames, {"checked": "实际勾选"}, Mock(), request_cache=cache)
    assert calls == ["pdf:2", "pdf:3"]


def test_recorded_foreign_page_coverage_is_not_dropped_or_accepted(monkeypatch):
    raw = {"checked": response(False)}
    raw["checked"][0]["covered_image_indices"] = [0, 5]
    install(monkeypatch, raw)
    with invalid_output("coverage is invalid"):
        observe_ocr_images(images(), {"checked": "实际勾选"}, Mock())


def test_valid_unreadable_page_retains_unknown_after_another_page_is_known(monkeypatch):
    frames = images() + [OcrImage(b"second", {"scope": "pdf:5", "context": True}, 100, 200)]
    calls = []

    async def read(data, prompt, *, response_schema, **kwargs):
        (scope,) = response_schema["schema"]["properties"]["checked"]["items"]["properties"]["scope"]["enum"]
        if current_ocr_observation() != 2:
            calls.append(scope)
        if scope == "pdf:5":
            return {"checked": [{"scope": scope, "value": None, "sources": [], "covered_image_indices": [], "coverage": "unreadable", "excerpt": ""}]}
        return {"checked": response(False, scope=scope)}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.read_visual_facts", read)
    assert observe_ocr_images(frames, {"checked": "实际勾选"}, Mock()) == {"checked": None}
    assert calls == ["pdf:2", "pdf:5"]


@pytest.mark.parametrize("value", [True, False, None])
def test_located_field_uses_application_coordinates_and_preserves_unknown(monkeypatch, value):
    frames = images()
    frames[0].locator["located_region"] = True
    calls = install(monkeypatch, {"checked": value})
    witness = Mock()
    assert observe_ocr_images(frames, {"checked": "此区域实际勾选"}, witness) == {"checked": value}
    assert calls[0][2]["response_schema"]["schema"]["properties"]["checked"] == {"type": ["boolean", "null"]}
    if value is None:
        witness.assert_not_called()
    else:
        assert witness.call_args.args[0]["bbox"] == [10, 20, 110, 220]
        assert witness.call_args.args[0]["observed_value"] is value


def install_readings(monkeypatch, first, second):
    prompts = []

    async def read(data, prompt, *, response_schema, **kwargs):
        prompts.append((current_ocr_observation(), prompt))
        values = second if (current_ocr_observation() == 2) else first
        return {field: response(values[field]) for field in response_schema["schema"]["properties"]}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.read_visual_facts", read)
    return prompts


def test_model_only_fact_needs_an_agreeing_independent_reading(monkeypatch):
    prompts = install_readings(monkeypatch, {"signed": True}, {"signed": True})
    witness = Mock()
    assert observe_ocr_images(images(), {"signed": "实际签字"}, witness) == {"signed": True}
    assert [number for number, prompt in prompts] == [1, 2]
    assert witness.call_count == 1


def test_disagreeing_readings_leave_the_fact_unknown_without_evidence(monkeypatch):
    install_readings(monkeypatch, {"signed": True, "stamped": True}, {"signed": False, "stamped": True})
    witness = Mock()
    assert observe_ocr_images(images(), {"signed": "实际签字", "stamped": "实际印章"}, witness) == {"signed": None, "stamped": True}
    assert [call.args[0]["fact"] for call in witness.call_args_list] == ["stamped"]


def test_both_observations_keep_unknown_and_native_facts(monkeypatch):
    prompts = install_readings(monkeypatch, {"signed": None, "stamped": None}, {"signed": True, "stamped": True})
    result = observe_ocr_images(images(), {"signed": "实际签字", "stamped": "实际印章"}, Mock(), native_by_scope={"stamped": {"pdf:2": True}})
    assert result == {"signed": None, "stamped": True}
    assert len(prompts) == 2


def unreadable():
    return [{"scope": "pdf:2", "value": None, "sources": [], "covered_image_indices": [0], "coverage": "unreadable", "excerpt": ""}]


def test_a_fact_both_observations_cannot_make_out_is_reported_unreadable(monkeypatch):
    from audit.engine.checkers.ocr_visual_facts import unreadable_facts

    install(monkeypatch, {"checked": unreadable()})
    with unreadable_facts() as seen:
        assert observe_ocr_images(images(), {"checked": "实际勾选"}, Mock()) == {"checked": None}
    assert seen == {"checked"}


@pytest.mark.parametrize("case", ["no_model", "disputed", "incomplete_context"])
def test_an_unknown_the_model_did_not_report_unreadable_is_not_the_original(monkeypatch, case):
    # Only the model looking and saying it cannot make the fact out is the original's; every other unknown is the program's.
    from audit.engine.checkers.ocr_visual_facts import unreadable_facts

    if case == "no_model":
        monkeypatch.delenv("PPAP_MODEL_VISION_MODEL")
        install(monkeypatch, {"checked": unreadable()})
    elif case == "disputed":

        async def read(data, prompt, **kwargs):
            return {"checked": unreadable() if current_ocr_observation() == 1 else response(True)}

        monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.read_visual_facts", read)
    else:
        raw = {"checked": response(False)}
        raw["checked"][0]["covered_image_indices"] = []
        install(monkeypatch, raw)
    with unreadable_facts() as seen:
        assert observe_ocr_images(images(), {"checked": "实际勾选"}, Mock()) == {"checked": None}
    assert seen == set()


def located():
    frames = images()
    frames[0].locator["located_region"] = True
    return frames


@pytest.mark.parametrize("located_region", [True, False], ids=["located", "page"])
def test_the_psw_company_instruction_is_sent_only_with_that_fact(monkeypatch, located_region):
    # A model told how to answer a field returns it (TRACE:1 got psw_stamp_ends_with_company for a signature read).
    prompts = []

    async def read(data, prompt, *, response_schema, **kwargs):
        prompts.append(prompt)
        fields = response_schema["schema"]["properties"]
        if located_region:
            return {field: {"value": None, "reason": "看不清"} if field == "psw_stamp_ends_with_company" else None for field in fields}
        company = {key: value for key, value in unreadable()[0].items() if key != "excerpt"} | {"reason": "看不清"}
        return {field: [company if field == "psw_stamp_ends_with_company" else unreadable()[0]] for field in fields}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.read_visual_facts", read)
    frames = located() if located_region else images()
    observe_ocr_images(frames, {"any_imprint": "任何印章"}, Mock())
    observe_ocr_images(frames, {"psw_stamp_ends_with_company": "印章最后的文字是公司"}, Mock())
    asked_seal, asked_company = prompts[0], prompts[-1]
    assert "psw_stamp_ends_with_company" not in asked_seal and "公司结尾" not in asked_seal and "『公司』" not in asked_seal
    assert "『公司』结束" in asked_company


@pytest.mark.parametrize("extra", [{"psw_stamp_ends_with_company": {"value": None, "reason": "无印章"}}, {"verdict": "NG"}])
def test_an_unrequested_key_is_dropped_without_a_correction(monkeypatch, extra):
    calls = install(monkeypatch, {"checked": True, **extra})
    assert observe_ocr_images(located(), {"checked": "此区域实际勾选"}, Mock()) == {"checked": True}
    assert len(calls) == 1


@pytest.mark.parametrize(
    "first", [{"type": "object", "properties": {}, "required": ["checked"]}, {}, "checked", {"checked": "20261214"}], ids=["schema-echo", "missing", "not-object", "text-for-flag"]
)
def test_an_answer_outside_the_schema_gets_one_correction(monkeypatch, first):
    prompts = []

    async def read(data, prompt, **kwargs):
        prompts.append((current_ocr_observation(), prompt))
        return deepcopy(first) if "上一次回答不符合" not in prompt else {"checked": False}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.read_visual_facts", read)
    assert observe_ocr_images(located(), {"checked": "此区域实际勾选"}, Mock()) == {"checked": False}
    assert [number for number, _ in prompts] == [1, 1, 2, 2]
    assert prompts[1][1].startswith(prompts[0][1]) and prompts[1][1].endswith("对象只含这些字段：checked。")


def test_a_second_answer_outside_the_schema_is_a_coded_failure(monkeypatch):
    prompts = []

    async def read(data, prompt, **kwargs):
        prompts.append(prompt)
        return {"type": "object", "properties": {}, "required": [], "additionalProperties": False}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.read_visual_facts", read)
    with invalid_output("does not match the request schema"):
        observe_ocr_images(located(), {"any_handwriting": "手写签字", "any_imprint": "印章"}, Mock())
    assert len(prompts) == 2


def test_a_nested_object_outside_the_schema_gets_the_correction(monkeypatch):
    install(monkeypatch, {"checked": [{**response(False)[0], "verdict": "PASS"}]})
    with invalid_output("does not match the request schema"):
        observe_ocr_images(images(), {"checked": "实际勾选"}, Mock())


@pytest.mark.parametrize("located", [False, True])
@pytest.mark.parametrize("original", ["2026-12-12", "待定", "2026-12-129", ""])
def test_approval_date_preserves_whatever_is_written_in_the_located_field(monkeypatch, located, original):
    frames = images()
    if located:
        frames[0].locator["located_region"] = True
    calls = install(monkeypatch, {"approval_date": original if located else response(original)})
    witness = Mock()
    result = observe_ocr_images(frames, {"approval_date": "认可情况日期栏原文"}, witness)
    assert result["approval_date"] == original
    assert witness.call_args.args[0]["page"] == 2
    assert "照录认可情况日期栏中的原文" in calls[0][1]


@pytest.mark.parametrize("located", [True, False])
@pytest.mark.parametrize("mark", ["square", "checked", "empty", True])
def test_checkbox_shape_retains_the_observed_mark_or_rejects_an_unspecified_boolean(monkeypatch, located, mark):
    field = "approved_checked_mark"
    frames = images()
    if located:
        frames[0].locator["located_region"] = True
    install(monkeypatch, {field: mark if located else response(mark)})
    if mark is True:
        with invalid_output():
            observe_ocr_images(frames, {field: "批准标记的原件形状"}, Mock())
    else:
        witness = Mock()
        assert observe_ocr_images(frames, {field: "批准标记的原件形状"}, witness) == {field: mark}
        assert witness.call_args.args[0]["observed_value"] == mark
