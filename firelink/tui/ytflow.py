from pathlib import Path

from .. import ytqueue
from ..config import STATE_DIR

JOB_DIR = "yt"


def jobs_dir(state: Path | None = None) -> Path:
    return (state or STATE_DIR) / JOB_DIR


def spawn(job: dict, state: Path | None = None, cap: int = 0) -> bool:
    """Start this job, or leave it queued behind the ones already running.

    Returns whether it started. A cap of 0 means start it regardless, which is
    what a retry or a resume wants: you asked for that one, now.
    """
    return ytqueue.start(job, state=state, cap=cap)


def resume(job: dict, state: Path | None = None, cap: int = 0) -> bool:
    """Pick a paused job back up. Fragments live in the scratch directory, which
    a pause leaves alone, so yt-dlp continues rather than starting over."""
    from .. import ytjob

    if not ytjob.running(job.get("supervisor", 0)) and not ytjob.running(job.get("pid", 0)):
        ytqueue.release(jobs_dir(state), job["id"])
    job.update(status="queued", speed=0, error="")
    return spawn(job, state, cap)
