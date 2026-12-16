"""Read-only readiness checks and an explicitly started, owned ingestion worker.

Navigation never starts a worker, creates a queue table, or changes job state.
Managed workers claim only jobs explicitly activated through a Builder submission.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from functools import lru_cache
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
from threading import Lock
import time
from urllib.request import urlopen
from uuid import uuid4

from dotenv import dotenv_values
import psycopg
from psycopg.conninfo import conninfo_to_dict

from src.builder.schemas import BuilderRuntimeStatus, RuntimeCheck
from src.classification.taxonomy import load_taxonomy
from src.config import Settings
from src.jobs.schemas import JobStatus
from src.jobs.store import JobStore, CANCEL_REQUEST, PAUSE_REQUEST
from src.jobs.timing import record_transition

CODE_ROOT = Path(__file__).resolve().parents[2]
WORKER_PROTOCOL = 1


class BuilderUnavailable(RuntimeError):
    """An actionable readiness/startup failure; never include credentials."""


def _darwin_executable_path():
    """Read this process's exact Mach-O executable, not a guessed Python path.

    CPython's macOS framework launcher replaces argv[0] with its app-bundle
    executable while keeping the launcher in sys.executable. Apple's dyld API
    reports the current process image and may return a symlink invocation path.
    """
    if sys.platform != "darwin":
        return None
    try:
        import ctypes
        get_path = ctypes.CDLL(None)._NSGetExecutablePath
        get_path.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        get_path.restype = ctypes.c_int
        size = ctypes.c_uint32(0)
        get_path(None, ctypes.byref(size))
        if not 0 < size.value <= 65536:
            return None
        buffer = ctypes.create_string_buffer(size.value)
        if get_path(buffer, ctypes.byref(size)) != 0:
            return None
        path = os.fsdecode(buffer.value)
        return path if path and Path(path).is_absolute() else None
    except (ImportError, AttributeError, OSError, ValueError, TypeError):
        # Failed native inspection does not permit an arbitrary Python process.
        return None


def interpreter_command_prefixes():
    """Only the launcher's identities and this exact process image are allowed."""
    paths = [sys.executable, str(Path(sys.executable).resolve())]
    native = _darwin_executable_path()
    if native:
        paths.extend((native, str(Path(native).resolve())))
    return tuple(path + " " for path in dict.fromkeys(paths))


def configured_environment(settings):
    """Resolve .env plus process overrides without mutating the API environment."""
    env = {key: value for key, value in dotenv_values(Path.cwd() / ".env").items()
           if value is not None}
    env.update(os.environ)
    env.update(DATA_ROOT=str(Path(settings.data_root).resolve()),
               JOB_DATABASE=str(Path(settings.job_database).resolve()),
               OCR_BACKEND=str(getattr(settings.ocr_backend, "value", settings.ocr_backend)))
    return env


def without_checkpoint_readonly(options):
    """Remove only the GUI checkpoint's inherited session-default setting."""
    words = shlex.split(options or "")
    kept = []
    index = 0
    while index < len(words):
        if words[index] == "-c" and index + 1 < len(words) and words[index + 1] == "default_transaction_read_only=on":
            index += 2
        elif words[index] == "-cdefault_transaction_read_only=on":
            index += 1
        else:
            kept.append(words[index])
            index += 1
    return shlex.join(kept)


def managed_enabled():
    configured = os.environ.get("BUILDER_EXECUTION_ENABLED")
    if configured is None:
        configured = dotenv_values(Path.cwd() / ".env").get("BUILDER_EXECUTION_ENABLED", "0")
    return configured == "1"


def pause_unstarted(store, job_id, message):
    """Keep a registered but unactivated job visible for explicit recovery."""
    with closing(store._connect()) as conn, conn:
        conn.execute("""UPDATE jobs SET status='paused',error=NULL,pause_reason=?,updated_at=?
            WHERE job_id=? AND status='queued'""",
            (message, datetime.now(timezone.utc).isoformat(), str(job_id)))


class ManagedJobStore(JobStore):
    """A worker view restricted to explicitly activated Builder jobs."""

    def activate(self, job_id):
        with closing(self._connect()) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS builder_requests (
                job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
                requested_at TEXT NOT NULL
            )""")
            row = conn.execute("SELECT status FROM jobs WHERE job_id=?", (str(job_id),)).fetchone()
            requested = conn.execute("SELECT 1 FROM builder_requests WHERE job_id=?", (str(job_id),)).fetchone()
            if row is not None and requested and row["status"] != "queued":
                # A worker may claim/finish the job between a retry's read and
                # activation. Existing activation never resets its state.
                return
            if row is None or row["status"] != "queued":
                raise ValueError("Only a queued job can be activated")
            conn.execute("INSERT OR IGNORE INTO builder_requests VALUES (?,?)",
                         (str(job_id), datetime.now(timezone.utc).isoformat()))

    def claim_next(self):
        with closing(self._connect()) as conn, conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='builder_requests'").fetchone() is None:
                return None
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("""SELECT j.* FROM jobs j JOIN builder_requests b USING(job_id)
                WHERE j.status='queued' ORDER BY b.requested_at,j.created_at,j.job_id LIMIT 1""").fetchone()
            if row is None:
                return None
            now = datetime.now(timezone.utc).isoformat()
            record_transition(conn,"builder",row["job_id"],"queued","running",now)
            conn.execute("UPDATE jobs SET status='running',updated_at=?,pause_reason=NULL WHERE job_id=?",
                         (now, row["job_id"]))
            return self._from_row(conn.execute("SELECT * FROM jobs WHERE job_id=?", (row["job_id"],)).fetchone())

    def pause_interrupted(self):
        """An explicit startup pauses owned interruptions, never requeues old work."""
        with closing(self._connect()) as conn, conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='builder_requests'").fetchone():
                conn.execute("""UPDATE jobs SET status='paused',error=NULL,pause_reason=CASE WHEN pause_reason IN (?,?) THEN pause_reason ELSE ? END,updated_at=?
                    WHERE status='running' AND job_id IN (SELECT job_id FROM builder_requests)""",
                    (CANCEL_REQUEST, PAUSE_REQUEST, "Builder worker was interrupted. Resume this document to continue from its saved checkpoints.",
                     datetime.now(timezone.utc).isoformat()))

    def has_pending(self):
        with closing(self._connect()) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='builder_requests'").fetchone() is None:
                return False
            return conn.execute("""SELECT 1 FROM jobs JOIN builder_requests USING(job_id)
                WHERE status='queued' OR (status='paused' AND pause_reason=?) LIMIT 1""", (CANCEL_REQUEST,)).fetchone() is not None


class BuilderRuntime:
    def __init__(self, settings):
        self.settings = settings.model_copy(update={
            "data_root": Path(settings.data_root).resolve(),
            "job_database": Path(settings.job_database).resolve(),
        })
        self.database = self.settings.job_database
        self.state_path = self.database.with_suffix(".builder-worker.json")
        self.worker_lock_path = self.database.with_suffix(".worker.lock")
        self._cache = None
        self._cache_lock = Lock()

    def environment(self):
        env = configured_environment(self.settings)
        env["PGOPTIONS"] = without_checkpoint_readonly(env.get("PGOPTIONS", ""))
        env["PYTHONPATH"] = str(CODE_ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["RUNNER_TRACKING_ID"] = ""
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        # An installed app must not inherit snapshot-only Writer activation.
        # Ingestion never starts or enables a Writer worker.
        return env

    def require_enabled(self):
        if not managed_enabled():
            raise BuilderUnavailable("Document processing is disabled for this test workspace.")

    def _lock_busy(self):
        """Observe an existing worker lock without creating a file."""
        if not self.worker_lock_path.is_file():
            return False
        try:
            lock = self.worker_lock_path.open("r")
        except FileNotFoundError:
            return False
        with lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(lock, fcntl.LOCK_UN)
        return False

    def owned_worker(self):
        """Verify PID, nonce, queue, data and command; never trust a PID alone."""
        try:
            if self.state_path.is_symlink() or self.state_path.stat().st_size > 8192:
                return None
            state = json.loads(self.state_path.read_text())
            if (state.get("protocol") != WORKER_PROTOCOL or state.get("database") != str(self.database)
                    or state.get("data_root") != str(self.settings.data_root)
                    or state.get("interpreter") != str(Path(sys.executable).resolve())):
                return None
            pid, token = state.get("pid"), state.get("token")
            if type(pid) is not int or pid <= 1 or not isinstance(token, str) or len(token) != 32:
                return None
            os.kill(pid, 0)
            command = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                                     capture_output=True, text=True, timeout=2, check=False)
            expected = "-m src.jobs.worker --managed --database " + str(self.database)
            interpreters = interpreter_command_prefixes()
            if (command.returncode or not command.stdout.strip().startswith(interpreters)
                    or expected not in command.stdout or "--token " + token not in command.stdout):
                return None
            if not self._lock_busy():
                return None
            return state
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            return None

    def worker_running(self):
        state = self.owned_worker()
        return bool(state and state.get("code_root") == str(CODE_ROOT))

    def interrupted_job_ids(self):
        """Identify recoverable managed work without changing its saved status."""
        if self._lock_busy() or not self.database.is_file():
            return set()
        uri = self.database.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='builder_requests'").fetchone() is None:
                return set()
            return {row[0] for row in conn.execute("""SELECT j.job_id FROM jobs j
                JOIN builder_requests b USING(job_id) WHERE j.status IN ('queued','running')""")}

    @contextmanager
    def locked_submission(self):
        """Serialize explicit submissions across threads and API processes."""
        self.require_enabled()
        self.database.parent.mkdir(parents=True, exist_ok=True)
        path = self.database.with_suffix(".builder-submit.lock")
        with path.open("a") as lock:
            deadline = time.monotonic() + 20
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise BuilderUnavailable("Another document submission is starting. Retry in a moment.")
                    time.sleep(0.05)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _storage_check(self, env):
        for collection in ("craft", "screenplays"):
            path = self.settings.get_collection_path(collection)
            if not os.access(path, os.R_OK | os.W_OK | os.X_OK):
                raise BuilderUnavailable("The source collection is not writable.")
        parent = self.database.parent
        existing = next((p for p in (parent, *parent.parents) if p.exists()), None)
        if existing is None or not os.access(existing, os.W_OK | os.X_OK):
            raise BuilderUnavailable("The job storage directory is not writable.")
        if self.database.exists() and not os.access(self.database, os.R_OK | os.W_OK):
            raise BuilderUnavailable("The job database is not writable.")
        load_taxonomy()
        return "Source storage and approved taxonomy are available."

    def _database_check(self, env):
        for variable, prefix in (("CRAFT_DSN", "craft"), ("SCREENPLAY_DSN", "screenplay")):
            dsn = env.get(variable)
            if not dsn:
                raise BuilderUnavailable("Both knowledge database connections must be configured.")
            # Explicit options model the worker connection while the API retains
            # its read-only PGOPTIONS. Preserve any options in the actual DSN.
            configured = conninfo_to_dict(dsn)
            options = configured.get("options", env.get("PGOPTIONS", ""))
            with psycopg.connect(dsn, connect_timeout=3, options=options) as conn:
                conn.execute("SET LOCAL statement_timeout='3000ms'")
                writable, schema_create, vector = conn.execute("""SELECT
                    current_setting('transaction_read_only')='off' AND NOT pg_is_in_recovery(),
                    has_schema_privilege(current_schema(),'CREATE'),
                    EXISTS(SELECT 1 FROM pg_extension WHERE extname='vector')""").fetchone()
                if not writable or not schema_create or not vector:
                    raise BuilderUnavailable("Knowledge databases need write permission and the vector extension.")
                for table in ("taxonomy", prefix + "_documents", prefix + "_knowledge", prefix + "_passage_vectors"):
                    exists, allowed = conn.execute("""SELECT to_regclass(%s) IS NOT NULL,
                        CASE WHEN to_regclass(%s) IS NULL THEN true ELSE
                        has_table_privilege(to_regclass(%s),'SELECT') AND
                        has_table_privilege(to_regclass(%s),'INSERT') AND
                        has_table_privilege(to_regclass(%s),'UPDATE') END""",
                        (table, table, table, table, table)).fetchone()
                    if exists and not allowed:
                        raise BuilderUnavailable("The ingestion account cannot update its knowledge tables.")
        if not all(shutil.which(name, path=env.get("PATH")) for name in ("pg_dump", "pg_restore")):
            raise BuilderUnavailable("PostgreSQL export tools are unavailable to the app.")
        return "Both knowledge databases and local export tools are available."

    def _embedding_check(self, env):
        # This is a read-only model inventory call, not an embedding/model load.
        with urlopen("http://127.0.0.1:11434/api/tags", timeout=3) as response:
            raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise BuilderUnavailable("The local model inventory response was too large.")
        data = json.loads(raw)
        names = {row.get("name") for row in data.get("models", []) if isinstance(row, dict)}
        if "qwen3-embedding:0.6b" not in names:
            raise BuilderUnavailable("Install qwen3-embedding:0.6b in the local Ollama service.")
        return "Ollama and the required embedding model are available."

    def _frontier_check(self, env):
        cli = shutil.which("codex", path=env.get("PATH"))
        if not cli:
            raise BuilderUnavailable("The signed-in Codex CLI is unavailable to the app.")
        result = subprocess.run([cli, "login", "status"], env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=6, check=False)
        if result.returncode:
            raise BuilderUnavailable("Sign in to Codex on this computer before processing documents.")
        return "Codex sign-in is available; no model request was made."

    def _probe(self, name, probe, env):
        try:
            return RuntimeCheck(name=name, ok=True, message=probe(env))
        except BuilderUnavailable as error:
            return RuntimeCheck(name=name, ok=False, message=str(error))
        except Exception:
            # Driver errors may contain DSNs, paths or account output. The UI
            # receives an actionable dependency name, never that raw exception.
            return RuntimeCheck(name=name, ok=False, message=name + " is unavailable. Check the service and its configuration.")

    def status(self, force=False):
        enabled = managed_enabled()
        owned = self.owned_worker()
        running = bool(owned and owned.get("code_root") == str(CODE_ROOT))
        if not enabled:
            return BuilderRuntimeStatus(execution_enabled=False, ready=False, worker_running=running,
                message="Document processing is disabled for this test workspace.", checks=[])
        try:
            env = self.environment()
        except (OSError, ValueError):
            check = RuntimeCheck(name="Runtime configuration", ok=False,
                message="Builder configuration is invalid. Check the local environment settings.")
            return BuilderRuntimeStatus(execution_enabled=True, ready=False, worker_running=running,
                message=check.message, checks=[check])
        identity = hashlib.sha256(json.dumps(env, sort_keys=True).encode()).hexdigest()
        with self._cache_lock:
            cached = self._cache
            if not force and cached and cached[0] == identity and time.monotonic() - cached[1] < 20:
                checks = cached[2]
            else:
                probes = (("Source storage and taxonomy", self._storage_check),
                          ("Knowledge databases", self._database_check),
                          ("Local embeddings", self._embedding_check),
                          ("Frontier sign-in", self._frontier_check))
                with ThreadPoolExecutor(max_workers=4) as pool:
                    futures = [pool.submit(self._probe, name, probe, env) for name, probe in probes]
                    checks = [future.result() for future in futures]
                self._cache = (identity, time.monotonic(), checks)
        if self._lock_busy() and not owned:
            checks = [*checks, RuntimeCheck(name="Ingestion worker", ok=False,
                message="Another ingestion worker is already using this queue. Builder will not start a second worker.")]
        elif owned and not running:
            checks = [*checks, RuntimeCheck(name="Ingestion worker", ok=False,
                message="A worker from the previous app version is finishing its queue. Check again after it becomes idle.")]
        ready = all(check.ok for check in checks)
        message = ("Ready to build knowledge. Processing starts when you submit a document." if ready and not running else
                   "Document processing is available in Builder." if ready else
                   " ".join(check.message for check in checks if not check.ok))
        return BuilderRuntimeStatus(execution_enabled=True, ready=ready, worker_running=running,
                                    message=message, checks=checks)

    def require_ready(self):
        self.require_enabled()
        status = self.status()
        if not status.ready:
            raise BuilderUnavailable(status.message)

    def ensure_worker(self):
        """Start only the exact configured worker and wait for its ready handshake."""
        self.require_enabled()
        state = self.owned_worker()
        if state and state.get("code_root") == str(CODE_ROOT):
            return
        if self._lock_busy():
            raise BuilderUnavailable("An ingestion worker from another app version is using this queue. Let its current work finish before restarting Builder.")
        self.database.parent.mkdir(parents=True, exist_ok=True)
        token = uuid4().hex
        command = [sys.executable, "-u", "-m", "src.jobs.worker", "--managed", "--database", str(self.database), "--token", token]
        log_path = self.database.with_suffix(".builder-worker.log")
        with log_path.open("ab", buffering=0) as log:
            process = subprocess.Popen(command, cwd=CODE_ROOT, env=self.environment(), stdin=subprocess.DEVNULL,
                                       stdout=log, stderr=log, start_new_session=True, close_fds=True)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise BuilderUnavailable("The document worker could not start. Its startup details were saved in the local Builder log.")
            current = self.owned_worker()
            if current and current.get("token") == token and current.get("code_root") == str(CODE_ROOT):
                return
            time.sleep(0.1)
        # Terminate only this exact child, which we created and have not reaped.
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
        raise BuilderUnavailable("The document worker did not become ready. Retry after checking the local Builder log.")

    def activate(self, job_id, store):
        if Path(store.database).resolve() != self.database:
            raise BuilderUnavailable("Builder and its worker are connected to different job storage.")
        ManagedJobStore(self.database).activate(job_id)


@lru_cache(maxsize=8)
def _runtime(data_root, database, ocr_backend):
    return BuilderRuntime(Settings(data_root=data_root, job_database=database, ocr_backend=ocr_backend))


def runtime_for(settings, database=None):
    return _runtime(str(Path(settings.data_root).resolve()),
                    str(Path(database or settings.job_database).resolve()), settings.ocr_backend)
