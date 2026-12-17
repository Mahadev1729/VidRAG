"""
backend/jobs.py
===============
Thread-safe in-memory job registry for asynchronous video ingestion and progress streaming.
"""

import threading
import time
import uuid
from typing import Any, Dict, Optional


MAX_STORED_JOBS = 200
_JOBS: Dict[str, Dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()


def _prune_finished_jobs_locked() -> None:
    """Keep memory bounded by removing oldest finished jobs when above MAX_STORED_JOBS."""
    if len(_JOBS) <= MAX_STORED_JOBS:
        return
    finished = [
        (jid, job.get("updated_at", 0.0))
        for jid, job in _JOBS.items()
        if job.get("status") in ("completed", "failed")
    ]
    finished.sort(key=lambda item: item[1])
    for jid, _ in finished[: len(_JOBS) - MAX_STORED_JOBS]:
        _JOBS.pop(jid, None)


def find_active_job(video_id: str) -> Optional[Dict[str, Any]]:
    """Return an existing queued/processing job for `video_id` to prevent duplicate runs."""
    with _JOBS_LOCK:
        for job in _JOBS.values():
            if job.get("video_id") == video_id and job.get("status") in ("queued", "processing"):
                return dict(job)
    return None


def create_job(video_id: str) -> str:
    """Create and register a new queued ingestion job."""
    job_id = str(uuid.uuid4())
    now = time.time()
    with _JOBS_LOCK:
        _prune_finished_jobs_locked()
        _JOBS[job_id] = {
            "job_id": job_id,
            "video_id": video_id,
            "status": "queued",
            "step": "Queued for processing...",
            "progress": 5,
            "chunks_count": 0,
            "source": None,
            "error": None,
            "updated_at": now,
        }
    return job_id


def update_job(job_id: str, **fields: Any) -> None:
    """Update fields on an existing job safely."""
    with _JOBS_LOCK:
        if job_id in _JOBS:
            _JOBS[job_id].update(fields)
            _JOBS[job_id]["updated_at"] = time.time()


def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    """Return a snapshot copy of job state, or None if not found."""
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        return dict(job) if job else None
