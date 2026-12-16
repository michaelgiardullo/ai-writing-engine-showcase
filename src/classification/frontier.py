"""Local, usage-guarded Codex provider with durable response recovery."""
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
from pathlib import Path

from src.classification.budget import Budget


def write_json(path: Path, value: dict) -> None:
    """Publish a complete JSON checkpoint atomically."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _read_json_bounded(path, max_bytes=2*1024*1024):
    with path.open("rb") as source:
        body=source.read(max_bytes+1)
    if len(body)>max_bytes:
        raise ValueError("Frontier response exceeds the configured byte limit")
    return json.loads(body)


def _bounded_lines(path, max_characters=1024*1024):
    """Stream logs; discard oversized records without keeping a second full log."""
    with path.open(encoding="utf-8",errors="replace") as source:
        while True:
            line=source.readline(max_characters+1)
            if not line:
                return
            if len(line)>max_characters:
                while line and not line.endswith("\n"):
                    line=source.readline(max_characters+1)
                continue
            yield line


def _run_frontier(command, *, cwd, prompt, stdout, stderr, timeout=1200):
    """Own and reap the one CLI process group, including timeout descendants."""
    with subprocess.Popen(command,cwd=cwd,stdin=subprocess.PIPE,text=True,
                          stdout=stdout,stderr=stderr,start_new_session=True) as proc:
        try:
            proc.communicate(input=prompt,timeout=timeout)
        finally:
            # --ephemeral executions must not leave helper processes behind.
            # This group was created only for this call; never target the user's
            # already-running Codex CLI or their separate local model server.
            try:
                os.killpg(proc.pid,signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=5)
        return subprocess.CompletedProcess(command,proc.returncode)


def call_identity(model, effort, prompt, schema):
    return hashlib.sha256(json.dumps(
        [model, effort, prompt, schema], sort_keys=True, ensure_ascii=False
    ).encode()).hexdigest()


def cached_call(root, model, effort, prompt, schema):
    """Read an exact completed call without invoking the CLI or creating files."""
    return _read_json_bounded(root / call_identity(model, effort, prompt, schema) / "completed.json")


class CodexFrontier:
    """Execute a named frontier model; cache successful responses before telemetry checks."""

    def __init__(self, root: Path, model: str, effort: str, budget: Budget, *,
                 context_limit_tokens=None, output_reserve_tokens=4096,
                 reasoning_reserve_tokens=4096) -> None:
        """Require an explicit model, reasoning setting and usage guard."""
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", model) or effort not in ("none", "low", "medium", "high", "xhigh", "max", "ultra", "minimal"):
            raise ValueError("Invalid explicit frontier configuration")
        self.root = root
        self.model = model
        self.effort = effort
        self.budget = budget
        self.context_limit_tokens=context_limit_tokens
        self.output_reserve_tokens=output_reserve_tokens
        self.reasoning_reserve_tokens=reasoning_reserve_tokens
        self.last_context_usage=None

    def __call__(self, prompt: str, schema: dict) -> dict:
        """Reuse identical successful calls or invoke the CLI with structured output."""
        folder = self.root / call_identity(self.model,self.effort,prompt,schema)
        folder.mkdir(parents=True, exist_ok=True)
        cached = folder / "completed.json"
        if cached.exists():
            recovered=_read_json_bounded(cached)
            self.last_context_usage=recovered.get("context_usage")
            return recovered["answer"]

        if self.context_limit_tokens is not None:
            from src.writer.context_budget import context_plan
            self.last_context_usage=context_plan(prompt,schema=schema,
                context_tokens=self.context_limit_tokens,output_tokens=self.output_reserve_tokens,
                reasoning_reserve_tokens=self.reasoning_reserve_tokens)
            write_json(folder / "context-budget.json",self.last_context_usage)

        cli = shutil.which("codex")
        if not cli:
            raise RuntimeError("Signed-in Codex CLI unavailable")
        self.budget.before_call()
        write_json(folder / "schema.json", schema)
        (folder / "prompt.txt").write_text(prompt, encoding="utf-8")
        answer_file = folder / "answer.json"
        answer_file.unlink(missing_ok=True)
        command = [cli, "exec", "--ephemeral", "--skip-git-repo-check", "-s", "read-only",
                   "-c", f'model_reasoning_effort="{self.effort}"', "-m", self.model,
                   "--json", "--output-schema", "schema.json", "-o", "answer.json", "-"]
        with (folder / "events.jsonl").open("w") as stdout, (folder / "stderr.log").open("w") as stderr:
            result = _run_frontier(command,cwd=folder,prompt=prompt,
                                   stdout=stdout,stderr=stderr,timeout=1200)
        observed = {}
        quota_exhausted=False
        for line in _bounded_lines(folder / "stderr.log",max_characters=65536):
            quota_exhausted=quota_exhausted or bool(re.search(
                r"usage.limit|rate.limit|quota.exceeded|usageLimitExceeded|insufficient.quota|out.of.credits",line,re.I))
            for field in ("model","reasoning effort"):
                match=re.search(r"(?i)^"+field+r":\s*([A-Za-z0-9_.:-]+)\s*$",line)
                if match:
                    observed[field]=match.group(1)
        if result.returncode:
            if quota_exhausted:
                self.budget.pause("Codex reported quota exhaustion")
            raise RuntimeError("Frontier call failed; diagnostic logs retained locally")
        # JSON-mode CLI may omit human-readable model headers. Explicitly request the
        # discovered model; distinguish requested settings from observed telemetry.
        if (observed.get("model") not in (None, self.model)
                or observed.get("reasoning effort") not in (None, self.effort)):
            raise RuntimeError("CLI reported a different model or reasoning effort")
        answer = _read_json_bounded(answer_file)
        usage = {}
        for line in _bounded_lines(folder / "events.jsonl"):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event,dict) and event.get("type") == "turn.completed":
                usage = event.get("usage", {})
        if self.last_context_usage is not None:
            from src.writer.context_budget import observed_usage
            self.last_context_usage=observed_usage(self.last_context_usage,{"usage":usage})
            write_json(folder / "context-budget.json",self.last_context_usage)
        write_json(cached, {"answer": answer, "observed": observed, "usage": usage,
                            "requested_model": self.model, "requested_reasoning_effort": self.effort,
                            "context_usage":self.last_context_usage})
        print("FRONTIER_CALL_COMPLETE", json.dumps({
            "requested_model": self.model, "requested_reasoning_effort": self.effort,
            "observed": observed, "usage": usage
        }), flush=True)
        self.budget.after_call()
        return answer
