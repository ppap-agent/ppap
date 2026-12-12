"""Model observations are scoped to a single full cell, including the last batch."""

import json
from types import SimpleNamespace

import documents.ai as ai
import pytest
from audit.checker_lib.uaes.msa import Report, read_statements
from audit.checker_lib.uaes.score_descriptions import EFFECT, _read_descriptions
from audit.checkers.uaes.U05.checker import _GRR_MAX, _GRR_WITHOUT_APPROVAL, _NDC_MIN
from audit.engine.runtime import bind_runtime


def _studies(texts):
    return read_statements([Report("GRR", None, "study", conclusions=texts)], approved_grr=_GRR_WITHOUT_APPROVAL, reject_grr=_GRR_MAX, minimum_ndc=_NDC_MIN)


@pytest.mark.parametrize("role,number", [("conclusion", 25), (EFFECT, 33)])
def test_each_independent_text_is_read_even_past_the_first_batch(monkeypatch, role, number):
    texts = [f"第{i}项的原文" for i in range(number)]
    sent = []

    def respond(task, *, prompt, **kwargs):
        fields = json.loads(prompt)
        sent.extend(fields.values())
        return SimpleNamespace(output={k: dict(quote=v, state="accept" if role == "conclusion" else "other") for k, v in fields.items()})

    monkeypatch.setattr(ai, "run_json", respond)
    with bind_runtime(SimpleNamespace(allow_model_tools=True)):
        if role == EFFECT:
            result = dict.fromkeys((role, text) for text in texts)
            _read_descriptions(result)
        else:
            result = _studies(texts)
    assert sent == texts
    assert len(result) == number and all(result.values())


@pytest.mark.parametrize("bad", ["omitted", "wrong_role", "partial", "conclusion", "unknown"])
def test_a_cell_must_have_a_complete_quote_and_a_state_for_its_role(monkeypatch, bad):
    def respond(task, *, prompt, **kwargs):
        ((key, source),) = json.loads(prompt).items()
        cell = {"quote": source, "state": "safety"}
        if bad == "partial":
            cell["quote"] = source[2:]
        elif bad == "conclusion":
            cell["verdict"] = "PASS"
        elif bad == "wrong_role":
            cell["state"] = "physical"
        elif bad == "unknown":
            cell["state"] = "unknown"
        return SimpleNamespace(output={} if bad == "omitted" else {key: cell})

    monkeypatch.setattr(ai, "run_json", respond)
    texts = {(EFFECT, "并非安全风险"): None}
    with bind_runtime(SimpleNamespace(allow_model_tools=True)):
        _read_descriptions(texts)
    assert list(texts.values()) == [None]


def test_an_oversized_cell_does_not_hide_the_next_field(monkeypatch):
    def respond(task, *, prompt, **kwargs):
        assert len(prompt) <= 6000
        return SimpleNamespace(output={key: dict(quote=v, state="accept") for key, v in json.loads(prompt).items()})

    monkeypatch.setattr(ai, "run_json", respond)
    with bind_runtime(SimpleNamespace(allow_model_tools=True)):
        assert _studies(["长" * 6001, "已审核通过"]) == {("conclusion", "已审核通过"): "accept"}
