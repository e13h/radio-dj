"""What the DJ remembers saying, song research, and when it may mention the time."""

import asyncio
import datetime as dt
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from config import RadioConfig  # noqa: E402
from station import Station, break_subjects  # noqa: E402
from store import Store  # noqa: E402
from writer import research_notes  # noqa: E402

CFG = {
    "tts": {"default_provider": "k", "providers": {"k": {"type": "openai", "base_url": "http://x/v1"}}},
    "djs": {"d": {"name": "D", "persona": "p", "voice": "af_heart"}},
    "stations": {"main": {"name": "S", "library": "main", "default_dj": "d"}},
}
THUNDER = {"title": "Thunder", "artist": "Imagine Dragons", "artistId": "a1"}
PEOPLE = {"title": "People", "artist": "Jon McLaughlin", "artistId": "a2"}


def test_said_about_remembers_by_artist(tmp_path):
    store = Store(tmp_path / "r.db")
    store.record_break("main", "d", "Four Diamond singles!", ["Imagine Dragons", "Jon McLaughlin"])
    store.record_break("main", "d", "Rick Rubin produced Mercury.", ["Imagine Dragons"])
    store.record_break("kids", "c", "Other station.", ["Imagine Dragons"])
    said = store.said_about("main", ["imagine dragons", "Nobody"], since=0)
    assert said == {"imagine dragons": ["Rick Rubin produced Mercury.", "Four Diamond singles!"]}
    assert store.said_about("main", ["Imagine Dragons"], since=time.time() + 1) == {}


def test_song_notes_cache(tmp_path):
    store = Store(tmp_path / "r.db")
    assert store.song_notes("Imagine Dragons", "Thunder", since=0) is None
    store.save_song_notes("Imagine Dragons", "Thunder", "")  # searched, found nothing
    assert store.song_notes("imagine dragons", "THUNDER", since=0) == ""
    assert store.song_notes("Imagine Dragons", "Thunder", since=time.time() + 1) is None  # expired


def block(type_, text=""):
    return SimpleNamespace(type=type_, text=text)


def test_research_notes_skip_search_chatter():
    content = [
        block("text", "I'll search for that song."),
        block("server_tool_use"),
        block("web_search_tool_result"),
        block("text", "Written about the band's frustration with critics.\n"),
        block("text", "Produced with Alex da Kid."),
    ]
    assert research_notes(content) == "Written about the band's frustration with critics.\nProduced with Alex da Kid."
    assert research_notes([block("server_tool_use"), block("web_search_tool_result"), block("text", "NONE")]) == ""
    assert research_notes([block("text", "NONE.")]) == ""


class FakeWriter:
    def __init__(self):
        self.researched = []

    async def research(self, song):
        self.researched.append(song["title"])
        return f"notes on {song['title']}"


def station(tmp_path):
    st = object.__new__(Station)
    st.sid, st.cfg = "main", RadioConfig.model_validate(CFG)
    st.st = st.cfg.stations["main"]
    st.store, st.writer, st.dive_info, st.bios = Store(tmp_path / "r.db"), FakeWriter(), None, {}
    st.radio = SimpleNamespace(artist_bio=lambda aid: asyncio.sleep(0, ""))
    return st


def request(st, include, phase="normal", handoff=None):
    when = dt.datetime(2026, 12, 1, 13, 24)
    return asyncio.run(st.build_break_request([PEOPLE], THUNDER, phase, "d", include, when, handoff))


def test_time_only_when_it_may_be_said(tmp_path):
    st = station(tmp_path)
    assert request(st, ["back_announce"]).air_time == ""
    assert request(st, ["back_announce", "time_check"]).air_time == "Tuesday 1:24 PM"
    assert request(st, [], phase="sign_on").air_time
    assert request(st, ["back_announce"], handoff="Sunny").air_time


def test_memory_and_research_go_into_the_request(tmp_path):
    st = station(tmp_path)
    st.store.record_break("main", "d", "Thunder has gone Diamond.", break_subjects([], THUNDER))
    for i in range(12):
        st.store.record_break("main", "d", f"filler {i}", ["Someone Else"])
    st.store.record_break("main", "d", "Rick Rubin produced Mercury.", ["Imagine Dragons"])

    req = request(st, ["back_announce", "coming_up"])
    assert len(req.recent_breaks) == 10 and req.recent_breaks[0] == "Rick Rubin produced Mercury."
    # Out of the recent window but still remembered; what's in the window isn't sent twice.
    assert req.already_said == {"Imagine Dragons": ["Thunder has gone Diamond."]}
    assert req.song_notes == {} and st.writer.researched == []  # no fun fact, no research

    # Only songs this break names are researched: the next song only when it's introduced.
    req = request(st, ["back_announce", "fun_fact"])
    assert req.song_notes == {"People by Jon McLaughlin": "notes on People"}
    req = request(st, ["back_announce", "coming_up", "fun_fact"])
    assert set(req.song_notes) == {"People by Jon McLaughlin", "Thunder by Imagine Dragons"}
    request(st, ["coming_up", "fun_fact"])
    assert st.writer.researched == ["People", "Thunder"]  # cached after the first lookup
