"""Pause / resume for the voice data collection behind the Debug tab.

One flag covers both captures (wake clips, ``app/voice/wake_candidates.py``, and
voice turns, ``app/voice/debug_capture.py``): they are one feedback loop, joined
by candidate id, so pausing only one would leave half-records. Persisted to a
small JSON file so a restart keeps it. Privacy mode still overrides it — nothing
is written while locked, paused or not.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)


class CollectionStore:
    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self._path = Path(path) if path else None
        self._lock = threading.Lock()
        self.paused = False
        self.changed_at: datetime | None = None
        self._load()

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            if paused == self.paused:
                return
            self.paused = paused
            self.changed_at = datetime.now()
            self._save()

    def _load(self) -> None:
        if self._path is None or not self._path.is_file():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            self.paused = bool(data.get("paused"))
            at = data.get("changed_at")
            self.changed_at = datetime.fromisoformat(at) if at else None
        except (OSError, ValueError, AttributeError) as exc:
            logger.warning("collection state %s unreadable (%s); collecting", self._path, exc)

    def _save(self) -> None:
        if self._path is None:
            return
        at = self.changed_at.isoformat(timespec="seconds") if self.changed_at else None
        payload = json.dumps({"paused": self.paused, "changed_at": at})
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self._path.parent, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(payload)
            os.replace(tmp, self._path)
        except OSError as exc:
            logger.warning("could not save collection state to %s: %s", self._path, exc)


_store: CollectionStore | None = None


def get_collection_store() -> CollectionStore:
    global _store
    if _store is None:
        from app.config import get_settings

        _store = CollectionStore(get_settings().collection_state_file or None)
    return _store


def reset_collection_store() -> None:
    """Drop the singleton (tests / a fresh process)."""
    global _store
    _store = None


def collecting(*, privacy_locked: bool) -> bool:
    """Whether a capture may be written right now."""
    return not privacy_locked and not get_collection_store().paused
