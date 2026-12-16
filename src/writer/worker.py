"""Dedicated Writer worker; the existing FastAPI server only queues jobs."""
import fcntl
import os
import signal
import time

from src.config import Settings
from src.classification.budget import Budget, BudgetPause, PRODUCTION_WEEKLY_RESERVE
from src.classification.frontier import CodexFrontier
from src.writer.assessments import AssessmentStore, AssessmentPhase
from src.writer.prescreen import prescreen
from src.writer.director import assess
from src.writer.store import ProjectStore
from src.writer.context_budget import ContextBudgetExceeded,frontier_context_tokens
from src.writer.compose_jobs import ComposeJobs, ComposeWorker
from src.writer.manual_reviews import ManualReviewStore
from src.writer.review_worker import ManualReviewWorker


class WriterWorker:
    def __init__(self, store, provider_factory):
        self.store = store
        self.provider_factory = provider_factory

    def run_once(self):
        work = self.store.claim()
        if work is None:
            return False
        record, context = work
        try:
            provider = self.provider_factory(record)
            if record.phase == AssessmentPhase.PRESCREEN:
                self.store.finish(record.id, screening=prescreen(provider, context))
            else:
                self.store.finish(record.id, assess(provider, context, record.rounds))
        except (BudgetPause,ContextBudgetExceeded) as error:
            self.store.finish(record.id, failure=str(error), paused=True)
        except Exception as error:
            # Avoid leaking story text or full validation input to the GUI.
            self.store.finish(record.id, failure="Director assessment failed: " + type(error).__name__)
            print("DIRECTOR_ERROR", record.id, type(error).__name__, flush=True)
        return True


def _graceful_shutdown(_signum, _frame):
    """Let normal service termination unwind owned subprocesses and file locks."""
    raise SystemExit(0)


def assessment_provider(root, record):
    if os.environ.get("WRITER_FRONTIER_ENABLED") != "1":
        raise BudgetPause("Live Director calls disabled. Explicitly enable the Writer worker.")
    # Apply the configured production weekly reserve.
    # Recheck the reported allowance before each new call. A single call's
    # exact charge cannot be predicted or guaranteed.
    folder = root / str(record.id)
    budget = Budget(folder / (record.phase.value + "-round-" + str(len(record.rounds))),
                    max_calls=1, max_increase=100, weekly_reserve=PRODUCTION_WEEKLY_RESERVE)
    model = "gpt-6.2-astra"
    effort = "low" if record.phase == AssessmentPhase.PRESCREEN else record.assignment_effort
    print("DIRECTOR_PHASE", record.phase.value, model, effort, flush=True)
    return CodexFrontier(folder / "calls", model, effort, budget,
        context_limit_tokens=frontier_context_tokens(),
        output_reserve_tokens=2048 if record.phase==AssessmentPhase.PRESCREEN else 8192,
        reasoning_reserve_tokens=4096)


def main():
    # Python's default SIGTERM action skips finally blocks. Raising SystemExit
    # releases this worker's frontier process group and lock; SIGKILL cannot be
    # handled. Interrupted jobs are paused by recover_interrupted on restart.
    signal.signal(signal.SIGTERM, _graceful_shutdown)
    settings = Settings()
    root = settings.data_root / "writer-assessments"
    root.mkdir(parents=True, exist_ok=True)
    projects = ProjectStore(settings.data_root / "writer.sqlite3")
    with (root / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        jobs = ComposeJobs(projects)
        jobs.recover_interrupted()
        worker = ComposeWorker(jobs)
        reviews = ManualReviewStore(projects)
        reviews.recover_interrupted(studio_only=True)
        review_worker = ManualReviewWorker(reviews,studio_only=True)
        print("ChatGPT studio worker ready; local embeddings for search, ChatGPT for writing and coaching.", flush=True)
        while True:
            if not worker.run_once() and not review_worker.run_once():
                time.sleep(2)


if __name__ == "__main__":
    main()
