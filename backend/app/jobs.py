"""Multi-retailer jobs: run every retailer concurrently, at most N TinyFish runs at a time.

The concurrency limit is per TinyFish ACCOUNT, so one semaphore is shared by
every job in the process (not one per job). A retailer holds one slot for both
of its runs (FIND then EXTRACT run one after the other), so at most N runs are
ever live. Retailers beyond the limit wait in
state "queued". Each retailer's outcome is independent: a failure, timeout or
block in one never affects the others.
"""
import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from .catalog import canonical_name, canonical_spec
from .config import get_settings
from .pricing import analyse_query, price_job
from .schemas import (
    Job, JobState, ProductSpec, ProgressState, RetailerProgress, RetailerResult, Status, UserCard,
)
from .tinyfish_client import RETAILERS, check_retailer

log = logging.getLogger(__name__)

ALL_RETAILERS: List[str] = list(RETAILERS)  # amazon, flipkart, croma, reliance_digital
RUNS_DIR = Path(__file__).resolve().parent.parent / "runs"  # backend/runs

CheckFn = Callable[..., Awaitable[RetailerResult]]

_slots: Dict[int, asyncio.Semaphore] = {}  # one per event loop


def _run_slots(limit: Optional[int] = None) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _slots.get(id(loop))
    if sem is None:
        if limit is None:
            try:
                limit = get_settings().max_concurrent_runs
            except RuntimeError:  # no .env: runs will fail fast anyway
                limit = 2
        sem = _slots[id(loop)] = asyncio.Semaphore(limit)
    return sem


def _now() -> datetime:
    return datetime.now(timezone.utc)


def new_job(query: str, pincode: Optional[str] = None,
            retailers: Sequence[str] = ALL_RETAILERS,
            cards: Optional[Sequence[UserCard]] = None, budget: Optional[float] = None,
            spec: Optional[ProductSpec] = None) -> Job:
    """spec given: the query is its canonical name. Free text: flagged as ambiguous up front if vague."""
    now = _now()
    if spec is not None:
        spec = canonical_spec(spec)
        query, ambiguous, missing = canonical_name(spec), False, []
    else:
        ambiguous, missing = analyse_query(query)
    return Job(
        job_id=uuid.uuid4().hex,
        query=query,
        spec=spec,
        query_ambiguous=ambiguous,
        missing_fields=missing,
        pincode=pincode,
        cards=list(cards) if cards else None,
        budget=budget,
        created_at=now,
        retailers=[RetailerProgress(retailer=r, queued_at=now) for r in retailers],
    )


# ---- Saved runs (backend/runs/*.json) ------------------------------------------

def save_job(job: Job, runs_dir: Path = RUNS_DIR) -> Path:
    runs_dir.mkdir(parents=True, exist_ok=True)
    path = runs_dir / f"all_{datetime.now():%Y%m%d_%H%M%S}_{job.job_id[:6]}.json"
    path.write_text(json.dumps(job.model_dump(mode="json"), indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def load_latest_job(runs_dir: Path = RUNS_DIR) -> Optional[Tuple[Path, Job]]:
    """Newest saved job, re-priced with the current pricing engine. None if there are no saved runs."""
    files = sorted(runs_dir.glob("*.json"), key=lambda p: p.stat().st_mtime) if runs_dir.is_dir() else []
    if not files:
        return None
    path = files[-1]
    job = Job.model_validate_json(path.read_text(encoding="utf-8"))
    return path, price_job(job)


async def _run_one(job: Job, p: RetailerProgress, sem: asyncio.Semaphore, check_fn: CheckFn) -> None:
    try:
        async with sem:
            p.state = ProgressState.running
            p.started_at = _now()

            def on_started(run_id: str, phase: str) -> None:
                p.run_id = run_id
                p.phase = phase
                p.tinyfish_status = None
                p.streaming_url = None

            def on_status(run: dict) -> None:
                p.tinyfish_status = run.get("status")
                p.streaming_url = run.get("streaming_url") or p.streaming_url

            extra = {"spec": job.spec} if job.spec is not None else {}
            result = await check_fn(
                p.retailer, job.query, job.pincode, on_started=on_started, on_status=on_status, **extra
            )
    except Exception as e:  # noqa: BLE001 - check_fn should not raise, but never let it escape
        log.exception("%s crashed", p.retailer)
        result = RetailerResult(
            retailer=p.retailer, retrieved_at=_now(), pincode=job.pincode,
            status=Status.failed, status_reason=f"{type(e).__name__}: {e}",
        )
    p.finished_at = _now()
    p.phase = None
    if p.started_at:
        p.duration_seconds = round((p.finished_at - p.started_at).total_seconds(), 1)
    p.result = result
    p.state = (
        ProgressState.done if result.status in (Status.ok, Status.out_of_stock) else ProgressState.failed
    )
    _reprice(job)  # UI sees effective prices + a partial recommendation as each retailer lands


def _reprice(job: Job) -> None:
    try:
        price_job(job)
    except Exception:  # noqa: BLE001 - pricing must never break a job
        log.exception("pricing failed for job %s", job.job_id)


async def run_job(job: Job, check_fn: CheckFn = check_retailer,
                  max_concurrent: Optional[int] = None, save: bool = False) -> Job:
    sem = _run_slots(max_concurrent)
    await asyncio.gather(
        *(_run_one(job, p, sem, check_fn) for p in job.retailers), return_exceptions=True
    )
    _reprice(job)
    job.state = JobState.finished
    job.finished_at = _now()
    if save:
        try:
            log.info("saved job %s to %s", job.job_id, save_job(job))
        except OSError:
            log.exception("could not save job %s", job.job_id)
    return job


class JobStore:
    """In-memory job registry (lost on restart; fine for the hackathon)."""

    def __init__(self) -> None:
        self._jobs: Dict[str, Job] = {}
        self._tasks: Dict[str, asyncio.Task] = {}  # keep references so tasks aren't GC'd

    def start(self, query: str, pincode: Optional[str] = None,
              cards: Optional[Sequence[UserCard]] = None, budget: Optional[float] = None,
              check_fn: CheckFn = check_retailer, save: bool = True,
              spec: Optional[ProductSpec] = None) -> Job:
        job = new_job(query, pincode, cards=cards, budget=budget, spec=spec)
        self._jobs[job.job_id] = job
        # Finished API jobs are saved to backend/runs/ so /api/runs/latest can serve them.
        task = asyncio.create_task(run_job(job, check_fn, save=save))
        self._tasks[job.job_id] = task
        task.add_done_callback(lambda _t, jid=job.job_id: self._tasks.pop(jid, None))
        return job

    def get(self, job_id: str) -> Optional[Job]:
        return self._jobs.get(job_id)


store = JobStore()
