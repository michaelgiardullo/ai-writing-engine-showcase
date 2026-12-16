"""Verify frontier settings metadata without using real allowance."""
import json
import subprocess
import sys
from unittest.mock import Mock, patch

import pytest

from src.classification.frontier import CodexFrontier, _run_frontier
from src.writer.context_budget import ContextBudgetExceeded


def test_explicit_model_and_missing_observed_metadata(tmp_path):
    """An explicitly requested available model can return no CLI header."""
    budget = Mock()
    provider = CodexFrontier(tmp_path, "gpt-6.2-astra", "high", budget)

    def run(command, cwd, **kwargs):
        assert command[command.index("-m") + 1] == "gpt-6.2-astra"
        assert 'model_reasoning_effort="high"' in command
        (cwd / "answer.json").write_text(json.dumps({"ok": True}))
        return Mock(returncode=0)

    with patch("shutil.which", return_value="/bin/codex"), patch("src.classification.frontier._run_frontier", side_effect=run) as invoke:
        assert provider("Test", {}) == {"ok": True}
        assert provider("Test", {}) == {"ok": True}
        invoke.assert_called_once()
    metadata = json.loads(next(tmp_path.glob("*/completed.json")).read_text())
    assert metadata["requested_model"] == "gpt-6.2-astra"
    assert metadata["requested_reasoning_effort"] == "high"
    assert metadata["observed"] == {}
    budget.before_call.assert_called_once()
    budget.after_call.assert_called_once()


def test_frontier_context_guard_precedes_cli_and_allowance_calls(tmp_path):
    budget=Mock()
    provider=CodexFrontier(tmp_path,"test-model","low",budget,
        context_limit_tokens=4096,output_reserve_tokens=2048,reasoning_reserve_tokens=1024)
    with patch("src.classification.frontier._run_frontier") as invoke:
        with pytest.raises(ContextBudgetExceeded):
            provider("scene "*10000,{"type":"object"})
    invoke.assert_not_called()
    budget.before_call.assert_not_called()


def test_frontier_streams_logs_and_preserves_measured_usage_on_resume(tmp_path):
    provider=CodexFrontier(tmp_path,"test-model","low",Mock(),
        context_limit_tokens=65536,output_reserve_tokens=8192,reasoning_reserve_tokens=4096)
    def run(command,cwd,**kwargs):
        (cwd/"answer.json").write_text('{"screenplay":"Saved scene"}')
        with (cwd/"events.jsonl").open("w") as events:
            events.write("x"*(1024*1024+100)+"\n")
            events.write(json.dumps({"type":"turn.completed","usage":{
                "input_tokens":123,"output_tokens":456}})+"\n")
        return Mock(returncode=0)
    with patch("shutil.which",return_value="/fake/codex"),patch(
        "src.classification.frontier._run_frontier",side_effect=run) as invoke:
        assert provider("prompt",{})=={"screenplay":"Saved scene"}
        assert provider.last_context_usage["actual_input_tokens"]==123
        assert provider.last_context_usage["actual_output_tokens"]==456
        assert provider.last_context_usage["is_estimate"] is True
        recovered=CodexFrontier(tmp_path,"test-model","low",Mock())
        assert recovered("prompt",{})=={"screenplay":"Saved scene"}
        assert recovered.last_context_usage==provider.last_context_usage
        invoke.assert_called_once()


def test_frontier_timeout_reaps_process_and_closes_input(tmp_path):
    process=None
    real_popen=subprocess.Popen
    def track(*args,**kwargs):
        nonlocal process
        process=real_popen(*args,**kwargs)
        return process
    with (tmp_path/"stdout").open("w") as stdout,(tmp_path/"stderr").open("w") as stderr:
        with patch("src.classification.frontier.subprocess.Popen",side_effect=track):
            with pytest.raises(subprocess.TimeoutExpired):
                _run_frontier([sys.executable,"-c","import time; time.sleep(30)"],
                    cwd=tmp_path,prompt="private prompt",stdout=stdout,stderr=stderr,timeout=0.1)
    assert process.poll() is not None
    assert process.stdin.closed
