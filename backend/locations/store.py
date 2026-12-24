"""The locations and which camera looks at which one, in a small database file of their own.

A file of its own because the alert database is large, busy and cleaned by age; this list is
small, changes rarely and must never be cleaned. Every call opens the file, does one thing in
one transaction and closes it, so the web server's worker threads need no lock.
"""
from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

from backend.locations.match import match
from backend.locations.sheet import Location

_BUSY_TIMEOUT_SEC = 10.0
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS locations (
        location_id TEXT PRIMARY KEY COLLATE NOCASE,
        name        TEXT NOT NULL,
        type        TEXT NOT NULL DEFAULT '',
        description TEXT NOT NULL DEFAULT '',
        added_at    REAL NOT NULL,
        updated_at  REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS camera_locations (
        camera      TEXT PRIMARY KEY,
        location_id TEXT NOT NULL COLLATE NOCASE
                    REFERENCES locations(location_id) ON UPDATE CASCADE ON DELETE RESTRICT,
        set_at      REAL NOT NULL)""",
)


class LocationError(ValueError):
    """A request that cannot be done. The text is a plain sentence for the person who asked."""


class LocationStore:
    def __init__(self, path: Path):
        self.path = Path(path)                       # the file is made at the first use, not here

    @contextmanager
    def _open(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(str(self.path), timeout=_BUSY_TIMEOUT_SEC, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            for statement in _SCHEMA:
                db.execute(statement)
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        finally:
            db.close()

    # ── reading ──────────────────────────────────────────────────

    def overview(self) -> Dict[str, Any]:
        """{"locations": [...by name], "cameras": {camera: location_id}}"""
        with self._open() as db:
            locations = [dict(row) for row in db.execute(
                "SELECT location_id, name, type, description FROM locations ORDER BY name COLLATE NOCASE, location_id")]
            cameras = {row["camera"]: row["location_id"] for row in db.execute(
                "SELECT c.camera, l.location_id FROM camera_locations c JOIN locations l USING (location_id)")}
        return {"locations": locations, "cameras": cameras}

    # ── an uploaded list ─────────────────────────────────────────

    def merge(self, rows: Sequence[Location], apply: bool) -> Dict[str, Any]:
        """What the uploaded rows change; done when `apply`, otherwise only worked out.

        A location is known by its ID. New ones are added, known ones take the text of the file,
        one that is not in the file stays, and a column the file does not have leaves what is stored:
        an upload never removes anything.
        """
        now = time.time()
        added: List[Dict[str, str]] = []
        changed: List[Dict[str, Any]] = []
        with self._open(write=apply) as db:
            known = {row["location_id"].casefold(): row for row in db.execute(
                "SELECT location_id, name, type, description FROM locations")}
            names = {row["name"].casefold(): row["location_id"] for row in known.values()}
            for row in rows:
                old = known.get(row.location_id.casefold())
                entry = {"location_id": row.location_id, "name": row.name}
                kind = row.type if row.type is not None else (old["type"] if old else "")
                description = row.description if row.description is not None else (old["description"] if old else "")
                if old is None:
                    added.append(entry)
                    if apply:
                        db.execute("INSERT INTO locations VALUES (?, ?, ?, ?, ?, ?)",
                                   (row.location_id, row.name, kind, description, now, now))
                elif (old["location_id"], old["name"], old["type"], old["description"]) != (
                        row.location_id, row.name, kind, description):
                    changed.append({**entry, "old_name": old["name"]})
                    if apply:
                        db.execute("UPDATE locations SET location_id=?, name=?, type=?, description=?, updated_at=? "
                                   "WHERE location_id=?",
                                   (row.location_id, row.name, kind, description, now, old["location_id"]))
        in_file = {row.location_id.casefold() for row in rows}
        same_name = [row for row in rows if names.get(row.name.casefold(), row.location_id).casefold() not in in_file]
        return {
            "added": added, "changed": changed, "unchanged": len(rows) - len(added) - len(changed),
            "not_in_file": sum(1 for location_id in known if location_id not in in_file),
            "warnings": [f"{row.name} ({row.location_id}) has the same name as the stored location "
                         f"{names[row.name.casefold()]}." for row in same_name[:20]],
        }

    # ── cameras ──────────────────────────────────────────────────

    def assign(self, cameras: Mapping[str, Optional[str]]) -> None:
        """Give each camera its location; None takes it away. All of them, or none when an ID is unknown."""
        with self._open(write=True) as db:
            for camera, location_id in cameras.items():
                if location_id is None:
                    db.execute("DELETE FROM camera_locations WHERE camera=?", (camera,))
                    continue
                if db.execute("SELECT 1 FROM locations WHERE location_id=?", (location_id,)).fetchone() is None:
                    raise LocationError(f"There is no location with the ID {location_id}.")
                db.execute("INSERT INTO camera_locations VALUES (?, ?, ?) ON CONFLICT(camera) DO UPDATE SET "
                           "location_id=excluded.location_id, set_at=excluded.set_at",
                           (camera, location_id, time.time()))

    def fill(self, cameras: Iterable[str]) -> Dict[str, str]:
        """Give each of these cameras that has no location the one its name belongs to, when that is beyond
        doubt (match.py). Returns {camera: location name}. A location that was picked is never changed."""
        with self._open(write=True) as db:
            taken = {row["camera"] for row in db.execute("SELECT camera FROM camera_locations")}
            names = {row["location_id"]: row["name"] for row in db.execute("SELECT location_id, name FROM locations")}
            found = match([camera for camera in cameras if camera not in taken],
                          [{"location_id": key, "name": name} for key, name in names.items()])
            db.executemany("INSERT INTO camera_locations VALUES (?, ?, ?)",
                           [(camera, location_id, time.time()) for camera, location_id in found.items()])
        return {camera: names[location_id] for camera, location_id in found.items()}

    def remove(self, location_id: str) -> None:
        """Take one location off the list. Refused while a camera uses it."""
        with self._open(write=True) as db:
            users = [row["camera"] for row in db.execute(
                "SELECT camera FROM camera_locations WHERE location_id=? ORDER BY camera", (location_id,))]
            if users:
                raise LocationError(f"This location is used by {', '.join(users[:5])}"
                                    f"{' and others' if len(users) > 5 else ''}. Give the camera another location first.")
            if db.execute("DELETE FROM locations WHERE location_id=?", (location_id,)).rowcount == 0:
                raise LocationError(f"There is no location with the ID {location_id}.")
