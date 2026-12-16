"""Managed ingestion ownership, read-only readiness and crash recovery guards."""
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from src.builder import runtime as module
from src.builder.runtime import BuilderRuntime, BuilderUnavailable, ManagedJobStore
from src.config import Settings
from src.jobs.schemas import DocumentReference, JobCreate, JobStatus
from src.jobs.store import JobStore


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    for name in ("craft", "screenplays"):
        (tmp_path / name).mkdir()
    monkeypatch.setenv("BUILDER_EXECUTION_ENABLED", "1")
    return BuilderRuntime(Settings(data_root=tmp_path, job_database=tmp_path / "jobs.sqlite3"))


def request(name, sha):
    return JobCreate(document=DocumentReference(collection="craft", filename=name, sha256=sha * 64))


def ready_probes(runtime, monkeypatch):
    for name in ("_storage_check", "_database_check", "_embedding_check", "_frontier_check"):
        monkeypatch.setattr(runtime, name, lambda env: "available")


def test_runtime_readiness_is_cached_read_only_and_refreshable(runtime, monkeypatch):
    calls = []
    for name in ("_storage_check", "_database_check", "_embedding_check", "_frontier_check"):
        monkeypatch.setattr(runtime, name, lambda env, name=name: calls.append(name) or "available")
    before = sorted(p.relative_to(runtime.settings.data_root) for p in runtime.settings.data_root.rglob("*"))
    assert runtime.status().ready
    assert runtime.status().ready and len(calls) == 4
    assert runtime.status(force=True).ready and len(calls) == 8
    after = sorted(p.relative_to(runtime.settings.data_root) for p in runtime.settings.data_root.rglob("*"))
    assert before == after
    assert not runtime.database.exists() and not runtime.state_path.exists()


def test_disabled_runtime_does_not_probe_or_start(runtime, monkeypatch):
    monkeypatch.setenv("BUILDER_EXECUTION_ENABLED", "0")
    monkeypatch.setattr(runtime, "environment", lambda: pytest.fail("disabled runtime probed dependencies"))
    status = runtime.status()
    assert not status.ready and not status.execution_enabled
    assert not runtime.database.exists()
    with pytest.raises(BuilderUnavailable):
        with runtime.locked_submission():
            pytest.fail("disabled submission entered")


def test_environment_resolves_dotenv_and_preserves_api_readonly(runtime, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("CRAFT_DSN=dbname=craft_from_file\nSCREENPLAY_DSN=dbname=scripts_from_file\n")
    monkeypatch.setenv("CRAFT_DSN", "dbname=process_override")
    monkeypatch.delenv("SCREENPLAY_DSN", raising=False)
    options = "-c statement_timeout=5000 -c default_transaction_read_only=on"
    monkeypatch.setenv("PGOPTIONS", options)
    env = module.configured_environment(runtime.settings)
    assert env["CRAFT_DSN"] == "dbname=process_override"
    assert env["SCREENPLAY_DSN"] == "dbname=scripts_from_file"
    assert env["PGOPTIONS"] == options
    child = runtime.environment()
    assert child["PGOPTIONS"] == "-c statement_timeout=5000"
    assert os.environ["PGOPTIONS"] == options
    assert child["DATA_ROOT"] == str(runtime.settings.data_root)
    assert child["JOB_DATABASE"] == str(runtime.database)
    assert child["RUNNER_TRACKING_ID"] == ""
    assert module.without_checkpoint_readonly("-c default_transaction_read_only=off") == "-c default_transaction_read_only=off"


@pytest.mark.parametrize("writable,allowed", [(False, True), (True, False)])
def test_database_probe_respects_readonly_and_missing_write_privileges(runtime, monkeypatch, writable, allowed):
    statements = []
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *args): return None
        def execute(self, query, params=None):
            statements.append(query)
            if "pg_is_in_recovery" in query:
                return SimpleNamespace(fetchone=lambda: (writable, True, True))
            return SimpleNamespace(fetchone=lambda: (True, allowed))
    seen = []
    def connect(dsn, **kwargs):
        seen.append((dsn, kwargs))
        return Connection()
    monkeypatch.setattr(module.psycopg, "connect", connect)
    monkeypatch.setattr(module.shutil, "which", lambda *a, **k: "/bin/tool")
    env = {"CRAFT_DSN":"dbname=craft", "SCREENPLAY_DSN":"dbname=scripts", "PGOPTIONS":"-c statement_timeout=4000"}
    with pytest.raises(BuilderUnavailable):
        runtime._database_check(env)
    assert seen[0][1]["options"] == "-c statement_timeout=4000"
    assert all(not query.lstrip().startswith(("INSERT", "UPDATE", "DELETE", "CREATE", "ALTER")) for query in statements)
    if writable:
        acl = next(query for query in statements if "has_table_privilege" in query)
        assert "'SELECT') AND" in acl and "'INSERT') AND" in acl and "'UPDATE')" in acl


def test_database_probe_preserves_explicit_dsn_readonly_options(runtime, monkeypatch):
    seen = []
    def connect(dsn, **kwargs):
        seen.append(kwargs["options"])
        raise BuilderUnavailable("Database remains read only")
    monkeypatch.setattr(module.psycopg, "connect", connect)
    with pytest.raises(BuilderUnavailable):
        runtime._database_check({"CRAFT_DSN":"dbname=craft options='-c default_transaction_read_only=on'", "PGOPTIONS":""})
    assert seen == ["-c default_transaction_read_only=on"]


def test_active_unmanaged_worker_blocks_start(runtime, monkeypatch):
    ready_probes(runtime, monkeypatch)
    with runtime.worker_lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        status = runtime.status()
        assert not status.ready and "another ingestion worker" in status.message.lower()
        monkeypatch.setattr(module.subprocess, "Popen", lambda *a, **k: pytest.fail("started a competing worker"))
        with pytest.raises(BuilderUnavailable):
            runtime.ensure_worker()


def test_previous_release_worker_is_not_reported_ready(runtime, monkeypatch):
    ready_probes(runtime, monkeypatch)
    monkeypatch.setattr(runtime, "owned_worker", lambda: {"code_root":"/previous/release"})
    monkeypatch.setattr(runtime, "_lock_busy", lambda: True)
    status = runtime.status()
    assert not status.ready and not status.worker_running
    assert "previous app version" in status.message


def test_stale_pid_cannot_impersonate_managed_worker(runtime, monkeypatch):
    token = "b" * 32
    runtime.state_path.write_text(json.dumps({"protocol": module.WORKER_PROTOCOL,
        "pid":12345, "token":token, "database":str(runtime.database),
        "data_root":str(runtime.settings.data_root), "code_root":str(module.CODE_ROOT),
        "interpreter":str(Path(sys.executable).resolve())}))
    monkeypatch.setattr(module.os, "kill", lambda *a: None)
    monkeypatch.setattr(runtime, "_lock_busy", lambda: True)
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="unrelated-process"))
    assert runtime.owned_worker() is None


def test_worker_identity_accepts_canonical_interpreter_but_still_requires_token(runtime, monkeypatch, tmp_path):
    canonical = tmp_path / "python-runtime"
    canonical.write_text("synthetic executable identity")
    alias = tmp_path / "venv-python"
    alias.symlink_to(canonical)
    monkeypatch.setattr(sys, "executable", str(alias))
    token = "d" * 32
    runtime.state_path.write_text(json.dumps({"protocol": module.WORKER_PROTOCOL,
        "pid":12345, "token":token, "database":str(runtime.database),
        "data_root":str(runtime.settings.data_root), "code_root":str(module.CODE_ROOT),
        "interpreter":str(canonical)}))
    monkeypatch.setattr(module.os, "kill", lambda *a: None)
    monkeypatch.setattr(runtime, "_lock_busy", lambda: True)
    command = f"{canonical} -u -m src.jobs.worker --managed --database {runtime.database} --token {token}"
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=command))
    assert runtime.owned_worker()["token"] == token
    command = command.replace(token, "e" * 32)
    assert runtime.owned_worker() is None


def test_framework_worker_identity_accepts_only_current_native_executable(runtime, monkeypatch, tmp_path):
    native = str(tmp_path / "Python.framework/Versions/3.12/Resources/Python.app/Contents/MacOS/Python")
    token = "f" * 32
    runtime.state_path.write_text(json.dumps({"protocol": module.WORKER_PROTOCOL,
        "pid":12345, "token":token, "database":str(runtime.database),
        "data_root":str(runtime.settings.data_root), "code_root":str(module.CODE_ROOT),
        "interpreter":str(Path(sys.executable).resolve())}))
    monkeypatch.setattr(module, "_darwin_executable_path", lambda: native)
    monkeypatch.setattr(module.os, "kill", lambda *a: None)
    monkeypatch.setattr(runtime, "_lock_busy", lambda: True)
    command = f"{native} -u -m src.jobs.worker --managed --database {runtime.database} --token {token}"
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=command))
    assert runtime.owned_worker()["token"] == token
    # A different installation with the same Python basename is still rejected.
    command = command.replace(native, "/other/Python.framework/Versions/3.12/Resources/Python.app/Contents/MacOS/Python")
    assert runtime.owned_worker() is None


def test_darwin_executable_uses_bounded_native_image_query(monkeypatch, tmp_path):
    import ctypes
    native = str(tmp_path / "Python.app/Contents/MacOS/Python")
    encoded = os.fsencode(native) + b"\0"
    calls = []
    class NativeQuery:
        def __call__(self, buffer, size_pointer):
            calls.append(buffer is None)
            size_pointer._obj.value = len(encoded)
            if buffer is None:
                return -1
            ctypes.memmove(buffer, encoded, len(encoded))
            return 0
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(ctypes, "CDLL", lambda _: SimpleNamespace(_NSGetExecutablePath=NativeQuery()))
    assert module._darwin_executable_path() == native
    assert calls == [True, False]


def test_invalid_native_image_query_does_not_broaden_interpreter_identity(monkeypatch):
    import ctypes
    class OversizedQuery:
        def __call__(self, buffer, size_pointer):
            assert buffer is None
            size_pointer._obj.value = 65537
            return -1
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(ctypes, "CDLL", lambda _: SimpleNamespace(_NSGetExecutablePath=OversizedQuery()))
    assert module._darwin_executable_path() is None
    assert set(module.interpreter_command_prefixes()) == {sys.executable + " ", str(Path(sys.executable).resolve()) + " "}


def test_worker_start_is_detached_pins_paths_and_waits_for_ready(runtime, monkeypatch):
    captured = {}
    monkeypatch.setattr(runtime, "_lock_busy", lambda: False)
    def popen(command, **kwargs):
        captured.update(command=command, **kwargs)
        return SimpleNamespace(poll=lambda: None)
    monkeypatch.setattr(module.subprocess, "Popen", popen)
    monkeypatch.setattr(runtime, "owned_worker", lambda: None if not captured else {
        "token":captured["command"][-1], "code_root":str(module.CODE_ROOT)})
    runtime.ensure_worker()
    assert captured["start_new_session"] and captured["close_fds"]
    assert captured["stdin"] == module.subprocess.DEVNULL
    assert captured["command"][:5] == [sys.executable, "-u", "-m", "src.jobs.worker", "--managed"]
    assert captured["env"]["JOB_DATABASE"] == str(runtime.database)
    assert captured["cwd"] == module.CODE_ROOT


def test_early_worker_failure_is_reported_before_activation(runtime, monkeypatch):
    monkeypatch.setattr(runtime, "owned_worker", lambda: None)
    monkeypatch.setattr(runtime, "_lock_busy", lambda: False)
    monkeypatch.setattr(module.subprocess, "Popen", lambda *a, **k: SimpleNamespace(poll=lambda: 1))
    with pytest.raises(BuilderUnavailable, match="could not start"):
        runtime.ensure_worker()
    assert not runtime.database.exists()


def test_managed_worker_ignores_old_queued_jobs(runtime):
    store = JobStore(runtime.database)
    old = store.create(request("old.pdf", "a"))
    new = store.create(request("new.pdf", "b"))
    managed = ManagedJobStore(runtime.database)
    managed.activate(new.job_id)
    assert managed.claim_next().job_id == new.job_id
    assert store.get(old.job_id).status == JobStatus.QUEUED
    assert managed.claim_next() is None


def test_interruption_detection_is_read_only_and_recovery_only_pauses_owned_work(runtime):
    store = JobStore(runtime.database)
    old = store.create(request("old.pdf", "a"))
    assert store.claim_next().job_id == old.job_id
    new = store.create(request("new.pdf", "b"))
    managed = ManagedJobStore(runtime.database)
    managed.activate(new.job_id)
    assert managed.claim_next().job_id == new.job_id
    before = runtime.database.read_bytes()
    assert runtime.interrupted_job_ids() == {str(new.job_id)}
    assert runtime.database.read_bytes() == before
    managed.pause_interrupted()
    assert store.get(new.job_id).status == JobStatus.PAUSED
    assert store.get(old.job_id).status == JobStatus.RUNNING
    assert managed.claim_next() is None


def test_activated_queued_job_is_recoverable_but_active_worker_is_not(runtime):
    managed = ManagedJobStore(runtime.database)
    job = managed.create(request("new.pdf", "b"))
    managed.activate(job.job_id)
    assert runtime.interrupted_job_ids() == {str(job.job_id)}
    with runtime.worker_lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert runtime.interrupted_job_ids() == set()


def test_duplicate_activation_after_claim_never_resets_job(runtime):
    managed = ManagedJobStore(runtime.database)
    job = managed.create(request("new.pdf", "b"))
    managed.activate(job.job_id)
    managed.claim_next()
    managed.activate(job.job_id)
    assert managed.get(job.job_id).status == JobStatus.RUNNING
    managed.finish(job.job_id, JobStatus.FAILED, "synthetic error")
    managed.activate(job.job_id)
    assert managed.get(job.job_id).status == JobStatus.FAILED


def test_production_weekly_cutoff_is_point_one_and_unknown_limits_still_pause(tmp_path):
    from src.classification.budget import Budget, BudgetPause, PRODUCTION_WEEKLY_RESERVE
    assert PRODUCTION_WEEKLY_RESERVE == 0.1
    snapshot = lambda used: {"primary":{"used":0.0,"duration":300,"resets_at":1},
                             "secondary":{"used":used,"duration":10080,"resets_at":2}}
    budget = Budget(tmp_path / "budget", max_increase=100, max_calls=3,
                    weekly_reserve=PRODUCTION_WEEKLY_RESERVE, read=lambda: snapshot(99.8))
    budget.before_call()
    budget.read = lambda: snapshot(99.9)
    with pytest.raises(BudgetPause, match="Weekly allowance"):
        budget.before_call()
    unknown = Budget(tmp_path / "unknown", max_increase=100, max_calls=3,
                     weekly_reserve=PRODUCTION_WEEKLY_RESERVE, read=lambda: {"primary":snapshot(0)["primary"]})
    with pytest.raises(BudgetPause, match="Weekly allowance unavailable"):
        unknown.before_call()
    short = Budget(tmp_path / "short", max_increase=100, max_calls=3,
                   weekly_reserve=PRODUCTION_WEEKLY_RESERVE, read=lambda: {
                       "primary":{"used":99.0,"duration":300,"resets_at":1}, "secondary":snapshot(0)["secondary"]})
    with pytest.raises(BudgetPause, match="Allowance reserve"):
        short.before_call()


def test_managed_worker_idle_exit_waits_for_submission_gate(runtime, monkeypatch):
    from src.jobs import worker as worker_module
    store = ManagedJobStore(runtime.database)
    gate = runtime.database.with_suffix(".builder-submit.lock").open("a")
    fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
    monkeypatch.setattr(worker_module, "Settings", lambda: runtime.settings)
    monkeypatch.setattr(worker_module, "build_pipeline", lambda settings: object())
    monkeypatch.setattr(sys, "argv", ["worker", "--managed", "--database", str(runtime.database), "--token", "c"*32])
    calls = []
    class IdleWorker:
        def __init__(self, *args): pass
        def run_once(self):
            calls.append("poll")
            return False
    monkeypatch.setattr(worker_module, "Worker", IdleWorker)
    ticks = iter([0, 61, 62])
    monkeypatch.setattr(worker_module.time, "monotonic", lambda: next(ticks))
    def release_gate(seconds):
        assert not gate.closed
        gate.close()
    monkeypatch.setattr(worker_module.time, "sleep", release_gate)
    monkeypatch.setattr(worker_module.shutil, "which", lambda name: None)
    try:
        worker_module.main()
    finally:
        if not gate.closed:
            gate.close()
    assert calls == ["poll", "poll"]
    assert not runtime.state_path.exists()
    assert not runtime._lock_busy()
