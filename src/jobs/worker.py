"""Single durable processing worker, independent of browser connections."""
import fcntl
import argparse
import json
import os
import subprocess
import shutil
import time
from pathlib import Path
import sys

from src.config import Settings
from src.jobs.store import JobStore, JobStopRequested, CANCEL_RETRY
from src.jobs.schemas import JobStatus
from src.ingestion import IngestionPipeline
from src.classification.budget import Budget, BudgetPause, PRODUCTION_WEEKLY_RESERVE
from src.classification.classifier import Classifier
from src.classification.frontier import CodexFrontier
from src.classification.taxonomy import TAXONOMY_PATH, load_taxonomy
from src.extraction.scanner import DocumentScanner
from src.extraction.ocr import OCRProcessor
from src.embedding.ollama import OllamaEmbedder
from src.knowledge.craft import CraftDatabase
from src.knowledge.screenplay import ScreenplayDatabase
from src.knowledge.incremental import IncrementalIngestor

MANAGED_IDLE_SECONDS = 60


class Worker:
    def __init__(self, store, pipeline, cleanup=None):
        self.store = store
        self.pipeline = pipeline
        self.cleanup = cleanup

    def run_once(self):
        if self.cleanup is not None:
            pending = self.store.next_cancellation()
            if pending is not None:
                try:
                    self.cleanup(pending)
                except Exception:
                    self.store.mark_removal(pending.job_id, CANCEL_RETRY)
                return True
        job = self.store.claim_next()
        if job is None:
            return False
        try:
            self.pipeline.process(job, lambda stage,done,total:
                                  self.store.update_progress(job.job_id,stage,done,total))
            self.store.finish(job.job_id,JobStatus.COMPLETE)
        except JobStopRequested as error:
            self.store.finish(job.job_id,JobStatus.PAUSED,str(error))
        except BudgetPause as error:
            self.store.finish(job.job_id,JobStatus.PAUSED,str(error))
        except Exception as error:
            self.store.finish(job.job_id,JobStatus.FAILED,str(error) or type(error).__name__)
        return True


def build_pipeline(settings):
    path = TAXONOMY_PATH
    labels = load_taxonomy(path)
    raw = json.loads(path.read_text())
    taxonomy = [(c["id"],c["label"],f"{c['id']}.{i:02}",s)
                for c in raw["categories"] for i,s in enumerate(c["subcategories"],1)]
    dsns = {"craft":os.environ["CRAFT_DSN"],"screenplays":os.environ["SCREENPLAY_DSN"]}
    def classifier(root):
        budget = Budget(root/"budget",max_increase=100,max_calls=2000,weekly_reserve=PRODUCTION_WEEKLY_RESERVE)
        frontier = CodexFrontier(root/"calls","gpt-6.2-astra","high",budget)
        from uuid import UUID
        control = JobStore(settings.job_database)
        def checked_frontier(prompt, schema):
            control.check_stop(UUID(root.name))
            return frontier(prompt, schema)
        return Classifier(labels,checked_frontier)
    def ingestor(collection):
        db = (CraftDatabase if collection=="craft" else ScreenplayDatabase)(dsns[collection])
        db.initialize()
        return IncrementalIngestor(db,OllamaEmbedder(),taxonomy)
    def export_local_database(collection):
        """Maintain one current local database export; never synchronize it."""
        folder=settings.data_root / "databases"
        folder.mkdir(parents=True,exist_ok=True)
        target=folder/(collection+".dump")
        temporary=folder/(collection+".dump.tmp")
        subprocess.run(["pg_dump","-Fc","-f",str(temporary),dsns[collection]],check=True)
        subprocess.run(["pg_restore","-l",str(temporary)],check=True,stdout=subprocess.DEVNULL)
        temporary.replace(target)
    return IngestionPipeline(settings,DocumentScanner(OCRProcessor(settings.ocr_backend)),classifier,ingestor,export_local_database)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--managed", action="store_true")
    parser.add_argument("--database")
    parser.add_argument("--token")
    args = parser.parse_args()
    settings=Settings()
    if args.managed:
        from src.builder.runtime import ManagedJobStore, CODE_ROOT, WORKER_PROTOCOL
        if (not args.database or not args.token or len(args.token) != 32
                or Path(args.database).resolve() != Path(settings.job_database).resolve()):
            raise ValueError("Managed worker storage identity is invalid")
        store=ManagedJobStore(settings.job_database)
    else:
        store=JobStore(settings.job_database)
    idle_gate = None
    wake = None
    try:
        with settings.job_database.with_suffix(".worker.lock").open("a") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            worker=Worker(store,build_pipeline(settings))
            if args.managed:
                from src.builder.removal import remove_document
                from src.builder.runtime import BuilderRuntime
                runtime = BuilderRuntime(settings)
                def cleanup(job):
                    with runtime.locked_submission():
                        remove_document(runtime, store, job.document, job)
                worker.cleanup = cleanup
            state_path = None
            if args.managed:
                store.pause_interrupted()
                state_path = settings.job_database.with_suffix(".builder-worker.json")
                temporary = state_path.with_name(state_path.name + "." + args.token + ".tmp")
                temporary.write_text(json.dumps({"protocol": WORKER_PROTOCOL, "pid": os.getpid(), "token": args.token,
                    "database": str(Path(settings.job_database).resolve()), "data_root": str(Path(settings.data_root).resolve()),
                    "code_root": str(CODE_ROOT), "interpreter": str(Path(sys.executable).resolve())}))
                temporary.chmod(0o600)
                temporary.replace(state_path)
                if sys.platform == "darwin" and shutil.which("caffeinate"):
                    wake = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                store.recover_interrupted()
            last_work = time.monotonic()
            while True:
                if worker.run_once():
                    last_work = time.monotonic()
                else:
                    if args.managed and time.monotonic() - last_work >= MANAGED_IDLE_SECONDS:
                        # A submission may have checked readiness just before
                        # adding its job. Hold its gate through lock release so
                        # the worker cannot disappear between start and activate.
                        candidate = settings.job_database.with_suffix(".builder-submit.lock").open("a")
                        try:
                            fcntl.flock(candidate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            candidate.close()
                        else:
                            if store.has_pending():
                                candidate.close()
                                last_work = time.monotonic()
                            else:
                                idle_gate = candidate
                                break
                    time.sleep(2)
            if state_path and state_path.exists():
                state = json.loads(state_path.read_text())
                if state.get("token") == args.token:
                    state_path.unlink()
    finally:
        if idle_gate is not None:
            idle_gate.close()
        if wake is not None and wake.poll() is None:
            wake.terminate()
            try:
                wake.wait(timeout=3)
            except subprocess.TimeoutExpired:
                wake.kill()
                wake.wait(timeout=3)

if __name__=="__main__":
    main()
