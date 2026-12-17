"""Pi must prove terminal success and keep file receipts; usage is observed, never a budget."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from agent.execution.guest_model import InvalidModelArtifact, ModelProtocolError, PiRunner
from pydantic import BaseModel

GRANT = {"base_url": "http://127.0.0.1:12345/v1", "token": "x" * 48, "model": "test-model", "coding_effort": "medium", "wall_seconds": 10}


class Receipt(BaseModel):
    verdict: str


def terminal(**changes):
    return {
        "type": "result",
        "subtype": "success",
        "stop_reason": "end_turn",
        "is_error": False,
        "result": '{"completed":true,"artifact":"execution.json"}',
        "num_turns": 2,
        "usage": {"input_tokens": 13, "output_tokens": 5},
        "tool_calls": 2,
        "completed_tool_calls": 1,
        "compactions": 1,
        **changes,
    }


@pytest.fixture
def guest():
    with patch.dict(os.environ, {"PPAP_GUEST_ISOLATION": "container-only", "PPAP_GUEST_SANDBOX": "off", "UNRELATED_SECRET": "private", "PYTHONPATH": "/trusted/packages"}, clear=True):
        with patch("agent.execution.guest_model.os.getuid", return_value=10001):
            yield


def launch(events, *, returncode=0, write_output=False):
    def start(command, **kwargs):
        if write_output:
            (kwargs["cwd"] / "execution.json").write_text('{"verdict": "PASS"}')
        for event in events:
            kwargs["stdout"].write((json.dumps(event) + "\n").encode())
        kwargs["stdout"].flush()
        return SimpleNamespace(returncode=returncode, poll=lambda: returncode, wait=lambda: returncode)

    return start


def test_pi_uses_scoped_grant_and_accounts_for_completed_work(tmp_path, guest):
    runner = PiRunner(GRANT)
    runner.activity = tmp_path / "activity.jsonl"
    read = {"type": "tool_execution_start", "toolName": "read", "args": {"path": "rules.json"}}
    with patch("agent.execution.guest_model.subprocess.Popen", side_effect=launch([read, terminal()], write_output=True)) as process:
        output = runner.run(tmp_path, "review", Receipt, 10**12)
    assert output == Receipt(verdict="PASS")
    assert json.loads(runner.activity.read_text())["action"] == "load_rules"
    assert (runner.input_tokens, runner.output_tokens, runner.usage_known) == (13, 5, True)
    assert (runner.tool_calls, runner.completed_tool_calls, runner.compactions) == (2, 1, 1)
    command = process.call_args.args[0]
    config = json.loads((tmp_path / "pi-home/request.json").read_text())
    assert command == ["/usr/local/bin/ppap-pi", str(tmp_path / "pi-home/request.json")]
    assert GRANT["token"] not in command
    assert config["token"] == GRANT["token"]
    # Pi writes its own request: the real model name and the review effort from the grant.
    assert (config["model"], config["reasoning_effort"]) == ("test-model", "medium")
    assert (tmp_path / "pi-home/request.json").stat().st_mode & 0o777 == 0o600
    env = process.call_args.kwargs["env"]
    assert "UNRELATED_SECRET" not in env and env["PYTHONPATH"] == "/trusted/packages"
    assert env["MALLOC_ARENA_MAX"] == "2"
    assert env["PI_OFFLINE"] == "1" and env["PI_TELEMETRY"] == "0"
    # Pi inspects originals with the checker's own Python; the image has no system python3.
    assert env["PATH"].split(":")[0] == str(Path(sys.executable).parent)
    assert process.call_args.kwargs["start_new_session"] is False


@pytest.mark.parametrize(
    "events,returncode,detail",
    [
        ([terminal(), terminal()], 0, "ModelProtocolError"),
        ([terminal()], 1, "ModelProtocolError"),
        ([terminal(is_error=True)], 0, "ModelProtocolError"),
        ([terminal(stop_reason="private provider text")], 0, "ModelProtocolError"),
        *(([terminal(stop_reason=reason)], 0, f"pi_{reason}") for reason in ("length", "aborted", "error", "missing_final", "sdk_exception")),
    ],
)
def test_pi_rejects_failed_or_invalid_completion(tmp_path, guest, events, returncode, detail):
    with patch("agent.execution.guest_model.subprocess.Popen", side_effect=launch(events, returncode=returncode)):
        with pytest.raises(ModelProtocolError) as failure:
            PiRunner(GRANT)._run(tmp_path, "review", 10**12, reasoning_effort="low")
    assert failure.value.detail == detail


@pytest.mark.parametrize("returncode", [0, 7, -9])
def test_pi_missing_terminal_keeps_process_status_and_observed_usage(tmp_path, guest, returncode):
    event = {"type": "message_end", "message": {"role": "assistant", "usage": {"input": 10, "output": 5, "cacheRead": 3}}}
    runner = PiRunner(GRANT)
    with patch("agent.execution.guest_model.subprocess.Popen", side_effect=launch([event], returncode=returncode, write_output=True)):
        with pytest.raises(ModelProtocolError) as failure:
            runner.run(tmp_path, "review", Receipt, 10**12)
    assert (failure.value.detail, failure.value.returncode) == ("pi_missing_terminal", returncode)
    assert (runner.input_tokens, runner.output_tokens, runner.usage_known) == (13, 5, False)


@pytest.mark.parametrize(("stream", "limit"), [("stdout", 16 * 1024 * 1024), ("stderr", 1024 * 1024)])
def test_pi_checks_both_log_limits_even_when_the_child_has_already_exited(tmp_path, guest, stream, limit):
    def finished(command, **kwargs):
        process = launch([terminal()], write_output=True)(command, **kwargs)
        log = kwargs[stream]
        log.seek(limit)
        log.write(b"\n")
        log.flush()
        return process

    with patch("agent.execution.guest_model.subprocess.Popen", side_effect=finished):
        with pytest.raises(ModelProtocolError) as failure:
            PiRunner(GRANT).run(tmp_path, "review", Receipt, 10**12)
    assert failure.value.detail == "pi_log_limit"


def test_failed_pi_output_is_not_accepted_even_when_written(tmp_path, guest):
    failure = {"type": "message_end", "message": {"stopReason": "error", "errorMessage": "private provider response"}}
    with patch("agent.execution.guest_model.subprocess.Popen", side_effect=launch([failure, terminal(is_error=True)], write_output=True)):
        with pytest.raises(ModelProtocolError) as rejected:
            PiRunner(GRANT).run(tmp_path, "review", Receipt, 10**12)
    assert not isinstance(rejected.value, InvalidModelArtifact)
    assert "private provider response" not in str(rejected.value)


@pytest.mark.parametrize("result,write_output", [(terminal(result="invalid receipt"), True), (terminal(), False)])
def test_a_successful_pi_run_can_correct_its_receipt_or_missing_file(tmp_path, guest, result, write_output):
    with patch("agent.execution.guest_model.subprocess.Popen", side_effect=launch([result], write_output=write_output)):
        with pytest.raises(InvalidModelArtifact):
            PiRunner(GRANT).run(tmp_path, "review", Receipt, 10**12)


@pytest.mark.parametrize("usage", [None, {"input_tokens": True, "output_tokens": 2}, {"input_tokens": 3}])
def test_missing_or_invalid_usage_does_not_reject_a_completed_stage(tmp_path, guest, usage):
    runner = PiRunner(GRANT)
    with patch("agent.execution.guest_model.subprocess.Popen", side_effect=launch([terminal(usage=usage, tool_calls=-1)], write_output=True)):
        output = runner.run(tmp_path, "review", Receipt, 10**12)
    assert output == Receipt(verdict="PASS")
    assert (runner.input_tokens, runner.output_tokens, runner.usage_known) == (0, 0, False)


def test_each_run_gets_the_shipped_agents_file_and_skills_read_only(tmp_path):
    from agent.execution.guest_model import DEEP_AGENT, install_deep_agent

    home = tmp_path / "pi-home"
    home.mkdir()
    install_deep_agent(home)
    assert (home / "AGENTS.md").read_bytes() == (DEEP_AGENT / "AGENTS.md").read_bytes()
    shipped = sorted(path.relative_to(DEEP_AGENT / "skills") for path in (DEEP_AGENT / "skills").rglob("*.md"))
    assert sorted(path.relative_to(home / "skills") for path in (home / "skills").rglob("*.md")) == shipped
    assert {"ppap-semantic-audit/SKILL.md", "ppap-semantic-audit/references/cross-file.md"} <= {str(path) for path in shipped}
    assert all(not path.stat().st_mode & 0o222 for path in [home / "AGENTS.md", *(home / "skills").rglob("*.md")])


def test_pi_timeout_preserves_streamed_turn_and_compaction_usage(tmp_path, guest):
    import time as time_mod

    events = [
        {"type": "message_end", "message": {"role": "assistant", "usage": {"input": 10, "output": 5, "cacheRead": 3, "cacheWrite": 0}}},
        {"type": "tool_execution_start", "toolName": "read", "args": {"path": "rules.json"}},
        {"type": "compaction_end", "usage": {"input": 4, "output": 1, "cacheRead": 0, "cacheWrite": 2}},
    ]
    runner = PiRunner(GRANT)
    runner.target_id = "file-v1"

    def hanging_start(command, **kwargs):
        for event in events:
            kwargs["stdout"].write((json.dumps(event) + "\n").encode())
        kwargs["stdout"].flush()
        state = {"alive": True}
        return SimpleNamespace(
            returncode=1,
            poll=lambda: None if state["alive"] else 1,
            terminate=lambda: state.__setitem__("alive", False),
            kill=lambda: state.__setitem__("alive", False),
            wait=lambda timeout=None: 1,
        )

    now = time_mod.monotonic()
    with patch("agent.execution.guest_model.subprocess.Popen", side_effect=hanging_start):
        with pytest.raises(TimeoutError):
            runner._run(tmp_path, "review", now + 0.02, reasoning_effort="low")
    config = json.loads((tmp_path / "pi-home/request.json").read_text())
    assert config["base_url"] == "http://127.0.0.1:12345/v1/targets/file-v1"
    assert (runner.input_tokens, runner.output_tokens, runner.tool_calls, runner.compactions, runner.usage_known) == (19, 6, 1, 1, False)
