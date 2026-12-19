"""Pure Audit must use the same configured model for the entire benchmark."""

import json
import runpy
from pathlib import Path

import pytest
from auditor.coding import CODING_KEYS, coding_settings
from auditor.run import prepare_pi

BENCH = Path(__file__).resolve().parents[2] / "bench/pure-audit/eval.py"


def test_coding_selection_follows_environment_through_pi_and_resume(tmp_path, monkeypatch):
    bench = runpy.run_path(str(BENCH))
    for key in CODING_KEYS:
        monkeypatch.delenv(key, raising=False)
    (tmp_path / ".env").write_text(
        "PPAP_MODEL_CODING_MODEL=first\nPPAP_MODEL_CODING_REASONING_EFFORT=medium\nPPAP_MODEL_CODING_BASE_URL=https://example.invalid/v1\nPPAP_MODEL_CODING_API_KEY=test-only-key\n"
    )
    assert coding_settings(bench["_environment"](tmp_path)) == ("local/first", "medium")
    monkeypatch.setenv("PPAP_MODEL_CODING_MODEL", "second")
    monkeypatch.setenv("PPAP_MODEL_CODING_REASONING_EFFORT", "xhigh")
    monkeypatch.setenv("PPAP_MODEL_VISION_REASONING_EFFORT", "high")
    env = bench["_environment"](tmp_path)
    assert env["PPAP_MODEL_VISION_REASONING_EFFORT"] == "high"
    model, effort = coding_settings(env)
    assert (model, effort) == ("local/second", "xhigh")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    prepare_pi(tmp_path)
    config = (tmp_path / "models.json").read_text()
    assert "test-only-key" not in config
    assert json.loads(config)["providers"]["local"]["apiKey"] == "$PPAP_MODEL_CODING_API_KEY"
    (registered,) = json.loads(config)["providers"]["local"]["models"]
    assert registered["id"] == "second" and registered["thinkingLevelMap"][effort] == effort
    # The outer tools already produce bounded PNG views. Pi must not resize them again as JPEG.
    assert json.loads((tmp_path / "settings.json").read_text())["images"]["autoResize"] is False

    check = bench["_check_settings"]
    previous = {"model": model, "thinking": effort}
    check(previous, model, effort)
    for changed in ({"model": "local/first"}, {"thinking": "low"}, {"hard_thinking": "high"}):
        with pytest.raises(SystemExit):
            check({**previous, **changed}, model, effort)
    vision = {"model": "vision", "thinking": "high"}
    check({**previous, "vision": vision}, model, effort, vision)
    for changed in (None, {**vision, "thinking": "low"}, {**vision, "model": "different"}):
        with pytest.raises(SystemExit, match="视觉"):
            check({**previous, "vision": changed}, model, effort, vision)


@pytest.mark.parametrize("missing", ["PPAP_MODEL_CODING_MODEL", "PPAP_MODEL_CODING_REASONING_EFFORT"])
def test_missing_coding_selection_cannot_start_with_a_default(missing):
    env = dict.fromkeys(CODING_KEYS, "test")
    env["PPAP_MODEL_CODING_REASONING_EFFORT"] = "high"
    del env[missing]
    with pytest.raises(SystemExit, match=missing):
        coding_settings(env)
