"""Per-photo kiosk overrides: photos the household hid from the slideshow.

A preference layer over the OneDrive mirror, never a change to it. Kept in its
own JSON file (not the cache manifest) so wiping/rebuilding the cache keeps it.
Keyed by the provider's item id, which survives renames and moves.

Robust to the source changing under it: an override whose photo is absent just
does nothing; it lingers ``ORPHAN_GRACE`` past when its photo was last seen (a
folder reshuffle or a temporary cap-skip shouldn't lose it), and if a new item
appears with the same name and taken-at time — a delete and re-upload — the
override moves to it. Only exceptions are stored: unhiding deletes the entry.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.models import PhotoItem

logger = logging.getLogger(__name__)

ORPHAN_GRACE = timedelta(days=30)


def _fingerprint(name: str | None, taken_at: str | None) -> tuple[str, str] | None:
    # An undated name alone (IMG_0001.jpg) is too weak to re-attach on.
    return (name, taken_at) if name and taken_at else None


class PhotoOverrides:
    def __init__(
        self, path: str | os.PathLike[str], *, today: Callable[[], date] = date.today
    ) -> None:
        self._path = Path(path)
        self._today = today
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = self._load()

    def hidden_ids(self) -> set[str]:
        with self._lock:
            return {k for k, v in self._entries.items() if v.get("hidden")}

    def set_hidden(self, item: PhotoItem, hidden: bool) -> None:
        with self._lock:
            if hidden:
                self._entries[item.id] = {
                    "hidden": True,
                    "set_at": datetime.now().isoformat(timespec="seconds"),
                    "name": item.name,
                    "taken_at": item.taken_at.isoformat() if item.taken_at else None,
                    "last_seen": self._today().isoformat(),
                }
            elif self._entries.pop(item.id, None) is None:
                return
            self._persist_locked()

    def reconcile(self, present: Iterable[PhotoItem]) -> bool:
        """Fold in the photos currently cached: refresh ``last_seen``, move
        orphans onto a re-uploaded twin, drop orphans past the grace period.
        Returns whether the hidden set changed."""
        items = {p.id: p for p in present}
        today = self._today()
        with self._lock:
            before = {k for k, v in self._entries.items() if v.get("hidden")}
            dirty = False
            orphans = [k for k in self._entries if k not in items]
            if orphans:
                twins: dict[tuple[str, str], str] = {}
                for item in items.values():
                    key = _fingerprint(
                        item.name, item.taken_at.isoformat() if item.taken_at else None
                    )
                    if key and item.id not in self._entries:
                        twins[key] = item.id
                for old in orphans:
                    entry = self._entries[old]
                    new = twins.pop(
                        _fingerprint(entry.get("name"), entry.get("taken_at")) or ("", ""), None
                    )
                    if new is not None:
                        self._entries[new] = self._entries.pop(old)
                        dirty = True
                    elif self._expired(entry, today):
                        del self._entries[old]
                        dirty = True
            for key, entry in self._entries.items():
                if key in items and entry.get("last_seen") != today.isoformat():
                    entry["last_seen"] = today.isoformat()
                    dirty = True
            if dirty:
                self._persist_locked()
            return before != {k for k, v in self._entries.items() if v.get("hidden")}

    @staticmethod
    def _expired(entry: dict[str, Any], today: date) -> bool:
        try:
            seen = date.fromisoformat(str(entry.get("last_seen")))
        except ValueError:
            return True
        return today - seen > ORPHAN_GRACE

    # -- io --------------------------------------------------------------------

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            entries = raw.get("overrides", {})
            return {str(k): v for k, v in entries.items() if isinstance(v, dict)}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, AttributeError) as exc:
            logger.warning("photo overrides: unreadable %s, starting empty: %s", self._path, exc)
            return {}

    def _persist_locked(self) -> None:
        payload = {"version": 1, "overrides": self._entries}
        try:
            directory = self._path.parent
            directory.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, indent=2))
            os.replace(tmp, self._path)
        except OSError as exc:  # best-effort, like the cache
            logger.warning("photo overrides: could not write %s: %s", self._path, exc)
