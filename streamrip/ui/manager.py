"""Download queue manager for the web UI.

Runs download jobs sequentially on a dedicated worker thread with its
own asyncio event loop. This is necessary because the download
pipeline (streamrip.client.downloadable) uses blocking requests that
would otherwise freeze the FastAPI event loop.
"""

import asyncio
import itertools
import logging
import queue
import threading
import time
from dataclasses import dataclass, field

from .. import progress as progress_module
from ..config import Config
from ..rip.main import Main
from ..rip.parse_url import parse_url
from .progress import WebProgressManager

logger = logging.getLogger("streamrip")

QUEUED = "queued"
RUNNING = "running"
DONE = "done"
ERROR = "error"
CANCELLED = "cancelled"

FINISHED_STATES = (DONE, ERROR, CANCELLED)

SOURCES = ("qobuz", "tidal", "deezer", "soundcloud")

MEDIA_TYPES = ("track", "album", "playlist", "artist")


class NotAuthenticatedError(Exception):
    def __init__(self, source: str):
        self.source = source
        super().__init__(
            f"Not logged in to {source}. Add your credentials on the Settings page."
        )


def source_has_creds(config: Config, source: str) -> bool:
    """Mirror the CredentialPrompter.has_creds checks without prompting."""
    s = config.session
    if source == "qobuz":
        return bool(s.qobuz.email_or_userid and s.qobuz.password_or_token)
    if source == "tidal":
        return bool(s.tidal.access_token)
    if source == "deezer":
        return bool(s.deezer.arl)
    if source == "soundcloud":
        return True
    return False


@dataclass
class Job:
    id: int
    kind: str  # "url" or "id"
    label: str
    payload: list  # list[str] of urls, or list[tuple[str, str, str]] of (source, media_type, id)
    status: str = QUEUED
    error: str | None = None
    created_at: float = field(default_factory=time.time)


class DownloadManager:
    def __init__(self, config: Config):
        self.config = config
        self.progress = WebProgressManager()
        self._jobs: dict[int, Job] = {}
        self._job_ids = itertools.count(1)
        self._queue: queue.Queue[int] = queue.Queue()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._previous_progress_manager = None

    def start(self):
        """Swap in the web progress manager and start the worker thread."""
        self._previous_progress_manager = progress_module._p
        progress_module._p = self.progress  # type: ignore[attr-defined]
        # Ensure progress callbacks are actually requested by Track.download
        self.config.session.cli.progress_bars = True
        self._thread = threading.Thread(
            target=self._run,
            daemon=True,
            name="streamrip-ui-worker",
        )
        self._thread.start()

    def shutdown(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        if self._previous_progress_manager is not None:
            progress_module._p = self._previous_progress_manager  # type: ignore[attr-defined]

    def add_url_job(self, urls: list[str]) -> Job:
        urls = [u.strip() for u in urls if u.strip()]
        if not urls:
            raise ValueError("No URLs provided.")
        sources = set()
        for url in urls:
            parsed = parse_url(url)
            if parsed is None:
                raise ValueError(f"Unable to parse URL: {url}")
            sources.add(parsed.source)
        self._check_creds(sources)
        label = urls[0] if len(urls) == 1 else f"{urls[0]} (+{len(urls) - 1} more)"
        return self._enqueue(Job(next(self._job_ids), "url", label, urls))

    def add_id_job(self, items: list[tuple[str, str, str]], label: str = "") -> Job:
        if not items:
            raise ValueError("No items provided.")
        self._check_creds({source for source, _, _ in items})
        if not label:
            source, media_type, _ = items[0]
            label = f"{source} {media_type}"
            if len(items) > 1:
                label += f" (+{len(items) - 1} more)"
        return self._enqueue(Job(next(self._job_ids), "id", label, list(items)))

    def cancel(self, job_id: int) -> bool:
        """Cancel a job that has not started yet. Returns True if cancelled."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None and job.status == QUEUED:
                job.status = CANCELLED
                return True
            return False

    def clear_finished(self):
        with self._lock:
            self._jobs = {
                job_id: job
                for job_id, job in self._jobs.items()
                if job.status not in FINISHED_STATES
            }

    def snapshot(self) -> dict:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j.id, reverse=True)
            return {
                "jobs": [
                    {
                        "id": job.id,
                        "kind": job.kind,
                        "label": job.label,
                        "status": job.status,
                        "error": job.error,
                    }
                    for job in jobs
                ],
                "active_id": next(
                    (job.id for job in jobs if job.status == RUNNING), None
                ),
                "progress": self.progress.snapshot(),
            }

    def _check_creds(self, sources: set[str]):
        for source in sources:
            if not source_has_creds(self.config, source):
                raise NotAuthenticatedError(source)

    def _enqueue(self, job: Job) -> Job:
        with self._lock:
            self._jobs[job.id] = job
        self._queue.put(job.id)
        return job

    def _run(self):
        while not self._stop.is_set():
            try:
                job_id = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            with self._lock:
                job = self._jobs.get(job_id)
            if job is None or job.status != QUEUED:
                continue
            with self._lock:
                job.status = RUNNING
            try:
                asyncio.run(self._process(job))
            except Exception as e:
                logger.exception("Download job %s failed", job.id)
                with self._lock:
                    job.status = ERROR
                    job.error = str(e)
            else:
                with self._lock:
                    if job.status == RUNNING:
                        job.status = DONE
            finally:
                self.progress.cleanup()

    async def _process(self, job: Job):
        async with Main(self.config) as main:
            if job.kind == "url":
                await main.add_all(job.payload)
            else:
                await main.add_all_by_id([tuple(item) for item in job.payload])
            await main.resolve()
            await main.rip()
