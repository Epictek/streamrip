"""A progress manager that records download state for the web UI.

Drop-in replacement for the rich-based ProgressManager in
streamrip.progress. All methods are thread-safe: download callbacks
fire from the download worker thread while the FastAPI event loop
reads snapshots.
"""

import itertools
import threading
from dataclasses import dataclass

from ..progress import Handle


@dataclass
class TrackProgress:
    desc: str
    total: int
    downloaded: int = 0
    done: bool = False

    @property
    def percent(self) -> float:
        if self.total <= 0:
            return 0.0
        return min(100.0, 100.0 * self.downloaded / self.total)


class WebProgressManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._task_ids = itertools.count()
        self._tracks: dict[int, TrackProgress] = {}
        self._titles: list[str] = []

    def get_callback(self, total: int, desc: str) -> Handle:
        with self._lock:
            task_id = next(self._task_ids)
            self._tracks[task_id] = TrackProgress(desc=desc, total=total)

        def _update(x: int):
            with self._lock:
                track = self._tracks.get(task_id)
                if track is not None:
                    track.downloaded += x

        def _done():
            with self._lock:
                track = self._tracks.get(task_id)
                if track is not None:
                    track.done = True
                    if track.total > 0:
                        track.downloaded = track.total

        return Handle(_update, _done)

    def cleanup(self):
        with self._lock:
            self._tracks.clear()
            self._titles.clear()

    def add_title(self, title: str):
        with self._lock:
            self._titles.append(title.strip())

    def remove_title(self, title: str):
        with self._lock:
            try:
                self._titles.remove(title.strip())
            except ValueError:
                pass

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "titles": list(self._titles),
                "tracks": [
                    {
                        "desc": t.desc,
                        "downloaded": t.downloaded,
                        "total": t.total,
                        "done": t.done,
                        "percent": t.percent,
                    }
                    for t in self._tracks.values()
                ],
            }
