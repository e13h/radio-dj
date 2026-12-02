"""SQLite history: what aired, what the DJs said (and about whom), deep dives, song research."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS plays (
    station TEXT NOT NULL,
    song_id TEXT NOT NULL,
    artist_id TEXT,
    artist TEXT,
    title TEXT,
    aired_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS plays_station_time ON plays (station, aired_at);
CREATE TABLE IF NOT EXISTS breaks (
    station TEXT NOT NULL,
    dj TEXT NOT NULL,
    text TEXT NOT NULL,
    aired_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS breaks_station_time ON breaks (station, aired_at);
-- One row per artist a break was about, so the DJ can be told what it already said.
CREATE TABLE IF NOT EXISTS said (
    station TEXT NOT NULL,
    artist TEXT NOT NULL,  -- casefolded name
    text TEXT NOT NULL,
    said_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS said_artist_time ON said (station, artist, said_at);
-- Web research notes per song, shared by all stations. Empty notes = nothing found.
CREATE TABLE IF NOT EXISTS song_notes (
    song TEXT PRIMARY KEY,  -- casefolded "artist|title"
    notes TEXT NOT NULL,
    researched_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS deep_dives (
    station TEXT NOT NULL,
    artist_id TEXT NOT NULL,
    artist TEXT NOT NULL,
    started_at REAL NOT NULL
);
"""


class Store:
    def __init__(self, path: str | Path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def record_play(self, station: str, song: dict) -> None:
        self.db.execute(
            "INSERT INTO plays VALUES (?, ?, ?, ?, ?, ?)",
            (station, song["id"], song.get("artistId"), song.get("artist"), song.get("title"), time.time()),
        )
        self.db.commit()

    def record_break(self, station: str, dj: str, text: str, about: list[str] = ()) -> None:
        """Record a break that aired, and the artists it was about."""
        now = time.time()
        self.db.execute("INSERT INTO breaks VALUES (?, ?, ?, ?)", (station, dj, text, now))
        self.db.executemany(
            "INSERT INTO said VALUES (?, ?, ?, ?)",
            [(station, a.casefold(), text, now) for a in dict.fromkeys(about) if a],
        )
        self.db.commit()

    def said_about(self, station: str, artists: list[str], since: float, limit: int = 10) -> dict[str, list[str]]:
        """artist -> what this station's DJs said about them since `since`, newest first."""
        out = {}
        for artist in dict.fromkeys(a for a in artists if a):
            rows = self.db.execute(
                "SELECT text FROM said WHERE station = ? AND artist = ? AND said_at >= ? ORDER BY said_at DESC LIMIT ?",
                (station, artist.casefold(), since, limit),
            )
            if texts := [r["text"] for r in rows]:
                out[artist] = texts
        return out

    @staticmethod
    def _song_key(artist: str, title: str) -> str:
        return f"{artist.casefold()}|{title.casefold()}"

    def song_notes(self, artist: str, title: str, since: float) -> str | None:
        """Research notes newer than `since`: "" if research found nothing, None if not researched."""
        row = self.db.execute(
            "SELECT notes FROM song_notes WHERE song = ? AND researched_at >= ?", (self._song_key(artist, title), since)
        ).fetchone()
        return None if row is None else row["notes"]

    def save_song_notes(self, artist: str, title: str, notes: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO song_notes VALUES (?, ?, ?)", (self._song_key(artist, title), notes, time.time())
        )
        self.db.commit()

    def record_deep_dive(self, station: str, artist_id: str, artist: str) -> None:
        self.db.execute(
            "INSERT INTO deep_dives VALUES (?, ?, ?, ?)", (station, artist_id, artist, time.time())
        )
        self.db.commit()

    def recent_song_ids(self, station: str, limit: int) -> list[str]:
        rows = self.db.execute(
            "SELECT song_id FROM plays WHERE station = ? ORDER BY aired_at DESC LIMIT ?",
            (station, limit),
        )
        return [r["song_id"] for r in rows]

    def recent_artist_ids(self, station: str, limit: int) -> list[str]:
        rows = self.db.execute(
            "SELECT artist_id FROM plays WHERE station = ? ORDER BY aired_at DESC LIMIT ?",
            (station, limit),
        )
        return [r["artist_id"] for r in rows if r["artist_id"]]

    def last_aired(self, station: str) -> dict[str, float]:
        """song_id -> last time this station played it."""
        rows = self.db.execute(
            "SELECT song_id, MAX(aired_at) AS t FROM plays WHERE station = ? GROUP BY song_id",
            (station,),
        )
        return {r["song_id"]: r["t"] for r in rows}

    def station_top(self, station: str, since: float, limit: int = 5) -> list[dict]:
        rows = self.db.execute(
            """SELECT title, artist, COUNT(*) AS n FROM plays
               WHERE station = ? AND aired_at >= ?
               GROUP BY song_id ORDER BY n DESC LIMIT ?""",
            (station, since, limit),
        )
        return [dict(r) for r in rows]

    def recent_breaks(self, station: str, limit: int = 4) -> list[dict]:
        rows = self.db.execute(
            "SELECT dj, text, aired_at FROM breaks WHERE station = ? ORDER BY aired_at DESC LIMIT ?",
            (station, limit),
        )
        return [dict(r) for r in rows]

    def recent_plays(self, station: str, limit: int = 10) -> list[dict]:
        rows = self.db.execute(
            "SELECT title, artist, aired_at FROM plays WHERE station = ? ORDER BY aired_at DESC LIMIT ?",
            (station, limit),
        )
        return [dict(r) for r in rows]

    def last_deep_dive(self, station: str) -> float | None:
        row = self.db.execute(
            "SELECT MAX(started_at) AS t FROM deep_dives WHERE station = ?", (station,)
        ).fetchone()
        return row["t"]

    def recent_deep_dive_artists(self, station: str, since: float) -> set[str]:
        rows = self.db.execute(
            "SELECT artist_id FROM deep_dives WHERE station = ? AND started_at >= ?", (station, since)
        )
        return {r["artist_id"] for r in rows}
