"""Breaks every few songs, and every song named on air exactly once."""

import asyncio
import random
import sys
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from config import RadioConfig  # noqa: E402
from station import Item, Station  # noqa: E402

CFG = {
    "tts": {"default_provider": "k", "providers": {"k": {"type": "openai", "base_url": "http://x/v1"}}},
    "djs": {"d": {"name": "D", "persona": "p", "voice": "af_heart"}},
    "stations": {"main": {"name": "S", "library": "main", "default_dj": "d", "talk": {"every_n_tracks": 2}}},
}


def fake_station(phases, listening=True, introduce_odds=0.5):
    st = object.__new__(Station)
    st.sid, st.cfg = "main", RadioConfig.model_validate(CFG)
    st.st = st.cfg.stations["main"]
    st.songs, st._unnamed, st._first, st.tracks_since_talk = [1], [], True, 0
    st.upcoming, st.pending, st.on_air_dj, st.now_playing = [], deque(), "d", None
    st.tz = ZoneInfo("UTC")
    st.breaks = []
    rng = random.Random(1)
    songs = iter(enumerate(phases))

    def next_song():
        i, phase = next(songs)
        return {"id": str(i), "title": f"song{i}", "artist": "a"}, phase

    async def prepare_song(song):
        return Item(kind="song", path=Path("x"), title=song["title"], artist="a", duration=200, song=song)

    async def prepare_break(played, nxt, phase):
        include = ["coming_up"] if phase != "normal" or rng.random() < introduce_odds else []
        named = [s["title"] for s in played] + ([nxt["title"]] if include else [])
        st.breaks.append((phase, named))
        return Item(kind="voice", path=Path("v"), title="", artist="", duration=5), SimpleNamespace(include=include)

    async def anyone(played):
        return listening

    st._next_song, st._prepare_song, st._prepare_break, st._anyone_listening = (
        next_song, prepare_song, prepare_break, anyone
    )
    return st


def run(st, n):
    for _ in range(n):
        asyncio.run(st._prepare_next())


def test_every_song_named_once_with_a_break_every_two():
    st = fake_station(["normal"] * 12)
    run(st, 12)
    named = [t for _, names in st.breaks for t in names]
    assert len(named) == len(set(named))  # never named twice
    assert set(named) | {s["title"] for s in st._unnamed} == {f"song{i}" for i in range(12)}  # or still to come
    assert st.breaks[0] == ("sign_on", ["song0"])
    assert 5 <= len(st.breaks) <= 7  # about one break per two songs


def test_deep_dive_chimes_in_every_three_tracks():
    phases = ["normal", "normal", "deep_dive_start"] + ["deep_dive_track"] * 8 + ["deep_dive_end"]
    st = fake_station(phases)
    run(st, len(phases))
    dive = [p for p, _ in st.breaks if p.startswith("deep_dive")]
    assert dive == ["deep_dive_start", "deep_dive_track", "deep_dive_track", "deep_dive_end"]


def test_songs_nobody_heard_are_not_named_later():
    st = fake_station(["normal"] * 6, listening=False)
    run(st, 6)
    assert st.breaks == [] and len(st._unnamed) == 1  # only the song a newcomer could catch
