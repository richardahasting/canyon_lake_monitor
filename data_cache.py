"""Hourly cache for slow upstream calls (issue #28).

USGS can take 8+ seconds per call, so page views never wait on it: a
background thread refetches each series once an hour and requests get the
saved copy. A request only fetches for itself when there is nothing usable
saved yet, i.e. right after a restart.
"""
import logging
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 60 * 60
RETRY_SECONDS = 5 * 60          # after a failed fetch
MAX_AGE_SECONDS = 6 * 60 * 60   # older than this is "unavailable", not "current"


class _Entry:
    def __init__(self, loader: Callable[[], Any]):
        self.loader = loader
        self.lock = threading.Lock()
        self.good: Optional[Tuple[Any, float]] = None  # (value, fetched_at)
        self.due = 0.0


class DataCache:
    """Loaders return the data, or None/empty on failure."""

    def __init__(self, loaders: Dict[Any, Callable[[], Any]], clock=time.time):
        self._entries = {key: _Entry(loader) for key, loader in loaders.items()}
        self._clock = clock

    def get(self, key) -> Tuple[Any, Optional[float]]:
        """(value, fetched_at), or (None, None) when there is no usable data."""
        entry = self._entries[key]
        if not self._usable(entry.good):
            self._refresh_if_due(key, entry)
        good = entry.good
        return good if self._usable(good) else (None, None)

    def refresh_due(self) -> None:
        """Refetch every entry whose time has come."""
        for key, entry in self._entries.items():
            self._refresh_if_due(key, entry)

    def start(self) -> None:
        """Keep entries fresh from a daemon thread."""
        def run():
            while True:
                self.refresh_due()
                time.sleep(30)
        threading.Thread(target=run, name='usgs-refresh', daemon=True).start()

    def _usable(self, good) -> bool:
        return good is not None and self._clock() - good[1] <= MAX_AGE_SECONDS

    def _refresh_if_due(self, key, entry: _Entry) -> None:
        # The lock makes simultaneous callers share one fetch: whoever waited
        # finds the entry no longer due. That holds after a failure too, so an
        # outage costs one slow request per retry window, not one per visitor.
        with entry.lock:
            if self._clock() < entry.due:
                return
            try:
                value = entry.loader()
            except Exception:
                logger.exception("Refreshing %s raised", key)
                value = None
            now = self._clock()
            if value:
                entry.good = (value, now)
                entry.due = now + REFRESH_SECONDS
            else:
                entry.due = now + RETRY_SECONDS
                logger.warning("No data for %s; keeping the last good copy, retry in %ds",
                               key, RETRY_SECONDS)
