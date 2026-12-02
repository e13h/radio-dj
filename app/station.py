"""One station: picks tracks, schedules DJ breaks and deep dives, prepares audio."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import random
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

import selection
from config import DJConfig, RadioConfig, StationConfig, Voice
from listeners import Listeners
from pronounce import Pronouncer
from store import Store
from subsonic import Subsonic
from tts import TTSProvider
from writer import BreakRequest, Writer

log = logging.getLogger(__name__)

BIO_CHARS = 1500
WORDS_PER_SECOND = 2.6
# Songs a break may name that played since the last one. More than this (e.g.
# breaks skipped for a while) and only the latest are named.
MAX_UNNAMED = 4
TTS_ATTEMPTS = 3
# After a preferred TTS provider fails (e.g. its monthly quota ran out), use
# the fallback for this long before trying it again.
TTS_COOLDOWN_SECONDS = 15 * 60
# Provider name -> when to try it again. Shared by all stations: a quota is per account.
TTS_DOWN_UNTIL: dict[str, float] = {}
RETRY_SECONDS = 15  # after a failure preparing the next item


def _annotate_value(v: object) -> str:
    # Liquidsoap annotate values are double-quoted; keep them simple and single-line.
    return str(v).replace('"', "”").replace("\n", " ")


@dataclass
class Item:
    kind: str  # "song" | "voice"
    path: Path
    title: str
    artist: str
    duration: float
    song: dict | None = None
    dj: str | None = None
    text: str | None = None
    gain: str | None = None
    cue_out: float | None = None  # stop playback after this many seconds
    overlap: float = 0.0  # voice only: seconds of overlap with the music around it
    about: list[str] = field(default_factory=list)  # voice only: artists the break talks about
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started_at: float | None = None

    def uri(self) -> str:
        meta = {"title": self.title, "artist": self.artist, "radio_kind": self.kind, "radio_item": self.id}
        if self.song and self.song.get("album"):
            meta["album"] = self.song["album"]
        if self.gain:
            meta["liq_amplify"] = self.gain
        if self.cue_out:
            meta["liq_cue_out"] = f"{self.cue_out:.1f}"
        if self.kind == "voice":
            meta["radio_overlap"] = f"{self.overlap:.1f}"
        inner = ",".join(f'{k}="{_annotate_value(v)}"' for k, v in meta.items())
        return f"annotate:{inner}:{self.path}"

    def public(self) -> dict:
        d = {"kind": self.kind, "title": self.title, "artist": self.artist, "started_at": self.started_at}
        if self.song:
            d["album"] = self.song.get("album")
            d["year"] = self.song.get("year")
        if self.kind == "voice":
            d["dj"] = self.dj
            d["text"] = self.text
        return d


def break_subjects(played: list[dict], nxt: dict | None) -> list[str]:
    """The artists a break naming these songs is about."""
    return list(dict.fromkeys(s["artist"] for s in [*played, nxt] if s and s.get("artist")))


class Station:
    def __init__(
        self,
        sid: str,
        cfg: RadioConfig,
        radio: Subsonic,
        library_client: Subsonic,
        store: Store,
        writer: Writer,
        tts: dict[str, TTSProvider],
        media_dir: Path,
        preview_seconds: float | None = None,
        listeners: Listeners | None = None,
    ):
        self.sid = sid
        self.cfg = cfg
        self.st: StationConfig = cfg.stations[sid]
        self.radio = radio  # bot account: downloads
        self.library_client = library_client  # whose play counts/stats the station uses
        self.store = store
        self.writer = writer
        self.tts = tts
        self.tz = ZoneInfo(cfg.timezone)
        self.rng = random.Random()  # song picks
        # Talk decisions (segments, lengths) use their own generator, so a dry
        # run with a fixed seed keeps the same songs while talk knobs change.
        self.talk_rng = random.Random()
        self.pronouncer = Pronouncer(cfg.pronunciations)
        # Debug: play only the first N seconds of each song.
        self.preview_seconds = preview_seconds
        # None: always talk. Otherwise breaks are only written while someone is tuned in.
        self.listeners = listeners
        self.audience = True  # last answer, to log only when it changes

        self.track_dir = media_dir / "tracks"
        self.voice_dir = media_dir / "voice"
        self.track_dir.mkdir(parents=True, exist_ok=True)
        self.voice_dir.mkdir(parents=True, exist_ok=True)

        self.folder_id: str | None = None
        self.songs: list[dict] = []
        self.library_loaded_at = 0.0
        self.bios: dict[str, str] = {}

        # Prepared but not yet handed to Liquidsoap: a break's song waits here
        # while the break plays. Nothing is prepared further ahead than that, so
        # breaks are written about one song before they air.
        self.pending: deque[Item] = deque()
        self._preparing: asyncio.Task | None = None
        # Songs prepared since the last break and not yet named on air, oldest
        # first. Every song is named once: by the break after it, or by the
        # break before it if that one introduces it.
        self._unnamed: list[dict] = []
        self._first = True
        # Items prepared or handed to Liquidsoap but not yet on air, in play order.
        self.upcoming: list[Item] = []
        self.queued_song_ids: set[str] = set()
        self.now_playing: Item | None = None
        self.on_air_dj: str | None = None
        self.last_eta: dt.datetime | None = None  # when the last break written was expected to air
        self.tracks_since_talk = 0

        self.dive_tracks: list[dict] = []
        self.dive_info: dict | None = None
        self.dive_requested: str | None = None
        self.dive_just_ended = False
        self._tasks: list[asyncio.Task] = []

    # ---- lifecycle -------------------------------------------------------

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._refresh_loop(), name=f"{self.sid}-refresh")]
        self._preparation()  # have the first item ready when Liquidsoap first asks

    async def stop(self) -> None:
        for t in [*self._tasks, self._preparing]:
            if t:
                t.cancel()

    async def _resolve_folder(self) -> str:
        folders = await self.library_client.music_folders()
        for f in folders:
            if str(f.get("name", "")).casefold() == self.st.library.casefold():
                return str(f["id"])
        names = [f.get("name") for f in folders]
        raise RuntimeError(f"library {self.st.library!r} not visible to the Navidrome user; found {names}")

    async def refresh_library(self) -> None:
        if self.folder_id is None:
            self.folder_id = await self._resolve_folder()
        songs = await self.library_client.all_songs(self.folder_id)
        if not songs:
            raise RuntimeError(f"library {self.st.library!r} returned no songs")
        self.songs = songs
        self.library_loaded_at = time.time()
        log.info("[%s] loaded %d songs from library %r", self.sid, len(songs), self.st.library)

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.library_refresh_minutes * 60)
            try:
                await self.refresh_library()
            except Exception:
                log.exception("[%s] library refresh failed; keeping previous copy", self.sid)

    # ---- liquidsoap-facing -----------------------------------------------

    async def next_item(self, timeout: float) -> Item | None:
        """The next item to play, prepared now if need be.

        Liquidsoap asks as each item starts, so there's a whole item's length to
        download the song and write and voice the break before it.
        """
        deadline = time.monotonic() + timeout
        while not self.pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                # shield: if Liquidsoap gives up on this request, keep preparing for its retry.
                await asyncio.wait_for(asyncio.shield(self._preparation()), remaining)
            except TimeoutError:
                return None
            except Exception:  # logged by _preparation
                await asyncio.sleep(min(RETRY_SECONDS, max(0.0, deadline - time.monotonic())))
        return self.pending.popleft()

    def _preparation(self) -> asyncio.Task:
        """The running preparation, or a new one. Only one runs at a time."""
        if self._preparing is None or self._preparing.done():
            self._preparing = asyncio.create_task(self._prepare_next(), name=f"{self.sid}-prepare")
            self._preparing.add_done_callback(self._log_failure)
        return self._preparing

    def _log_failure(self, task: asyncio.Task) -> None:
        if not task.cancelled() and (e := task.exception()):
            log.error("[%s] preparing the next item failed; retrying shortly", self.sid, exc_info=e)

    async def aired(self, item_id: str) -> None:
        idx = next((i for i, it in enumerate(self.upcoming) if it.id == item_id), None)
        if idx is None:
            return
        item = self.upcoming[idx]
        # Liquidsoap plays in order: anything before this one was dropped (e.g. a restart).
        del self.upcoming[: idx + 1]
        item.started_at = time.time()
        self.now_playing = item
        if item.kind == "voice":
            log.info("[%s] ON AIR %s: %s", self.sid, item.dj, item.text)
            self.store.record_break(self.sid, item.dj or "", item.text or "", item.about)
            return
        log.info("[%s] ON AIR %s - %s", self.sid, item.artist, item.title)
        assert item.song
        self.queued_song_ids.discard(item.song["id"])
        self.store.record_play(self.sid, item.song)
        if self.st.scrobble:
            try:
                await self.library_client.scrobble(item.song["id"], item.started_at)
            except Exception as e:
                log.warning("[%s] scrobble failed: %s", self.sid, e)

    def request_deep_dive(self, artist: str | None) -> dict | None:
        """Start a deep dive after the current track. Returns the plan, or None if no match."""
        if not self.songs:
            return None
        if artist:
            found = selection.pick_deep_dive(self.songs, self.st.deep_dive, set(), self.rng, artist_name=artist)
            if not found:
                return None
        self.dive_requested = artist or ""
        return {"artist": artist or "(station's choice)"}

    def status(self) -> dict:
        now = dt.datetime.now(self.tz)
        dj_id = self.st.dj_at(now)
        return {
            "id": self.sid,
            "name": self.st.name,
            "description": self.st.description,
            "library": self.st.library,
            "library_size": len(self.songs),
            "dj": self.cfg.djs[dj_id].name,
            "now_playing": self.now_playing.public() if self.now_playing else None,
            "deep_dive": self.dive_info,
            "recent": self.store.recent_plays(self.sid, 10),
        }

    # ---- programming -----------------------------------------------------

    async def _prepare_next(self) -> None:
        """Prepare the next song, and the break before it if it's time to talk."""
        if not self.songs:
            await self.refresh_library()
        played, first = list(self._unnamed), self._first
        song, phase = self._next_song()
        song_item = await self._prepare_song(song)
        items, named_next = [song_item], False
        if self._should_talk(played, phase, first):
            if await self._anyone_listening(played):
                voice, req = await self._prepare_break(played, song, "sign_on" if first else phase)
                if voice:
                    items.insert(0, voice)
                    self.tracks_since_talk = 0
                    self._unnamed = []
                    named_next = "coming_up" in req.include
            else:
                self._unnamed = []  # nobody heard them; don't name them later
        if not named_next:
            self._unnamed = (self._unnamed + [song])[-MAX_UNNAMED:]
        self.upcoming += items
        self.pending += items
        self.tracks_since_talk += 1
        self._first = False

    def _next_song(self) -> tuple[dict, str]:
        """Pick the next song. The phase describes the break that precedes it."""
        if self.dive_tracks:
            song = self.dive_tracks.pop(0)
            self.dive_info["track_number"] += 1
            return song, "deep_dive_track"
        if self.dive_info:
            self.dive_info = None
            self.dive_just_ended = True
        if self._start_deep_dive():
            song = self.dive_tracks.pop(0)
            self.dive_info["track_number"] = 1
            return song, "deep_dive_start"

        phase = "deep_dive_end" if self.dive_just_ended else "normal"
        self.dive_just_ended = False
        now = time.time()
        song = selection.pick_song(
            self.songs,
            mode=self.st.shuffle,
            radio_last_aired=self.store.last_aired(self.sid),
            recent_ids=self.store.recent_song_ids(self.sid, len(self.songs)),
            recent_artist_ids=self.store.recent_artist_ids(self.sid, self.st.rotation.artist_separation),
            queued_ids=self.queued_song_ids,
            cfg=self.st.rotation,
            now=now,
            rng=self.rng,
        )
        return song, phase

    def _start_deep_dive(self) -> bool:
        dd = self.st.deep_dive
        requested, self.dive_requested = self.dive_requested, None
        if requested is None:
            if not dd.enabled or self.rng.random() >= dd.chance_per_track:
                return False
            last = self.store.last_deep_dive(self.sid)
            if last and time.time() - last < dd.min_hours_between * 3600:
                return False
        recent = self.store.recent_deep_dive_artists(self.sid, time.time() - dd.artist_cooldown_days * 86400)
        found = selection.pick_deep_dive(self.songs, dd, recent, self.rng, artist_name=requested or None)
        if not found:
            return False
        artist_id, artist, tracks = found
        # Skip what just played or is lined up, so the dive doesn't repeat it.
        recent = set(self.store.recent_song_ids(self.sid, 20)) | self.queued_song_ids
        tracks = [t for t in tracks if t["id"] not in recent] or list(tracks)
        self.store.record_deep_dive(self.sid, artist_id, artist)
        self.dive_tracks = list(tracks)
        self.dive_info = {"artist": artist, "artist_id": artist_id, "track_number": 0, "total_tracks": len(tracks)}
        log.info("[%s] deep dive: %s (%d tracks)", self.sid, artist, len(tracks))
        return True

    def _should_talk(self, played: list[dict], phase: str, first: bool) -> bool:
        if first or phase in ("deep_dive_start", "deep_dive_end"):
            return True
        if phase == "deep_dive_track":
            n = self.st.deep_dive.talk_every_n_tracks
        else:
            if self.on_air_dj and self.on_air_dj != self.st.dj_at(self._eta(played)):
                return True  # shift change
            n = self.st.talk.every_n_tracks
        return n > 0 and self.tracks_since_talk >= n

    async def _anyone_listening(self, played: list[dict]) -> bool:
        """Skip breaks (no Claude, no TTS) while nobody is tuned in, or Icecast can't say."""
        if self.listeners is None:
            return True
        audience = await self.listeners.count(self.sid) > 0
        if audience != self.audience:
            log.info("[%s] %s", self.sid, "listeners tuned in: DJ breaks on" if audience else "no listeners: DJ breaks off")
            self.audience = audience
        if not audience:
            # Whoever tunes in later hears the DJ on shift then, without a stale handoff.
            self.on_air_dj = self.st.dj_at(self._eta(played))
        return audience

    def _eta(self, played: list[dict]) -> dt.datetime:
        """When the next break would air: after what's playing and everything lined up behind it.

        `played` is already in `upcoming`; the parameter is kept so dry runs can fake the clock.
        """
        now = time.time()
        seconds = sum(it.duration for it in self.upcoming)
        np = self.now_playing
        if np and np.started_at:
            seconds += max(0.0, np.started_at + np.duration - now)
        return dt.datetime.fromtimestamp(now + seconds, self.tz)

    async def _prepare_song(self, song: dict) -> Item:
        duration = float(song.get("duration") or 0)
        cue_out = None
        if self.preview_seconds and (not duration or duration > self.preview_seconds):
            cue_out = self.preview_seconds
            duration = self.preview_seconds
        item = Item(
            kind="song",
            path=self.track_dir / f"{uuid.uuid4().hex}.{song.get('suffix') or 'mp3'}",
            title=song.get("title") or "Unknown",
            artist=song.get("artist") or "Unknown",
            duration=duration,
            song=song,
            cue_out=cue_out,
        )
        await self.radio.download(song["id"], item.path)
        self.queued_song_ids.add(song["id"])
        return item

    async def _bio(self, song: dict | None) -> tuple[str, str] | None:
        if not song or not song.get("artistId"):
            return None
        aid = song["artistId"]
        if aid not in self.bios:
            self.bios[aid] = (await self.radio.artist_bio(aid))[:BIO_CHARS]
        return (song.get("artist", ""), self.bios[aid]) if self.bios[aid] else None

    def pick_length(self) -> tuple[str, int, int | None]:
        """Roll this break's length: (name, word limit, cap on extras)."""
        lengths = self.st.talk.lengths
        if not lengths:
            return "", self.st.talk.max_words, None
        names = list(lengths)
        name = self.talk_rng.choices(names, weights=[lengths[n].weight for n in names])[0]
        return name, lengths[name].words, lengths[name].extras

    def pick_segments(self, played: list[dict], phase: str, max_extras: int | None = None) -> list[str]:
        seg = self.st.talk.segments
        include = ["back_announce"] if played else []
        required = []
        if phase in ("sign_on", "deep_dive_start", "deep_dive_end"):
            required.append("coming_up")
        if phase.startswith("deep_dive"):
            required.append("fun_fact")
        rolled = [
            name
            for name in ("coming_up", "fun_fact", "stats", "time_check", "station_id")
            if self.talk_rng.random() < getattr(seg, name) and name not in required
        ]
        if max_extras is not None:
            self.talk_rng.shuffle(rolled)
            rolled = rolled[: max(0, max_extras - len(required))]
        order = ["back_announce", "coming_up", "fun_fact", "stats", "time_check", "station_id"]
        return [n for n in order if n in include + required + rolled]

    async def build_break_request(
        self,
        played: list[dict],
        nxt: dict,
        phase: str,
        dj_id: str,
        include: list[str],
        when: dt.datetime,
        handoff_from: str | None = None,
        max_words: int | None = None,
        length: str = "",
    ) -> BreakRequest:
        req = BreakRequest(
            kind=phase,
            max_words=max_words or self.st.talk.max_words,
            length=length,
            just_played=list(played),
            # The next song is only named when the break introduces it.
            up_next=nxt if "coming_up" in include else None,
            include=include,
            handoff_from=handoff_from,
        )
        # The time only goes in when the DJ may say it, so it doesn't creep into every break.
        if "time_check" in include or phase == "sign_on" or handoff_from:
            req.air_time = when.strftime("%A %-I:%M %p")
        talk = self.st.talk
        req.recent_breaks = [b["text"] for b in self.store.recent_breaks(self.sid, talk.recent_breaks)]
        named = [*played, req.up_next]
        said = self.store.said_about(self.sid, break_subjects(played, req.up_next), time.time() - talk.memory_days * 86400)
        recent = set(req.recent_breaks)
        req.already_said = {a: kept for a, texts in said.items() if (kept := [t for t in texts if t not in recent])}
        if "fun_fact" in include:
            for song in named:
                if bio := await self._bio(song):
                    req.artist_notes[bio[0]] = bio[1]
                if notes := await self._song_notes(song):
                    req.song_notes[f'{song["title"]} by {song["artist"]}'] = notes
        if "stats" in include:
            req.stats = selection.library_stats(self.songs, time.time())
            req.stats["this_station_last_7_days"] = self.store.station_top(self.sid, time.time() - 7 * 86400)
        if self.dive_info and phase.startswith("deep_dive"):
            req.deep_dive = {k: v for k, v in self.dive_info.items() if k != "artist_id"}
        return req

    async def _song_notes(self, song: dict | None) -> str:
        """Web research notes for a song, looked up once and kept for research.keep_days."""
        if not song or not song.get("title") or not song.get("artist"):
            return ""
        artist, title = song["artist"], song["title"]
        since = time.time() - self.cfg.llm.research.keep_days * 86400
        notes = self.store.song_notes(artist, title, since)
        if notes is None:
            notes = await self.writer.research(song)
            if notes is None:  # research off or failed: try again another time
                return ""
            self.store.save_song_notes(artist, title, notes)
            log.info("[%s] researched %s - %s: %s", self.sid, artist, title, notes.replace("\n", " | ") or "nothing found")
        return notes

    def _speakers(self, dj: DJConfig) -> list[tuple[str, Voice]]:
        """The DJ's providers in order, minus preferred ones cooling down after a failure."""
        speakers = dj.speakers(self.cfg.tts)
        now = time.time()
        return [s for s in speakers[:-1] if TTS_DOWN_UNTIL.get(s[0], 0) <= now] + speakers[-1:]

    def spoken_text(self, text: str, dj: DJConfig, provider: str | None = None) -> str:
        """The text as sent to TTS, with pronunciation fixes applied."""
        provider = provider or self._speakers(dj)[0][0]
        return self.pronouncer.apply(text, self.cfg.tts.providers[provider].pronunciation)

    async def speak(self, text: str, dj: DJConfig) -> Path:
        """Render text in the DJ's voice. A preferred provider gets one try, then
        the fallback (tts.default_provider) takes over, retrying a flaky server."""
        path = self.voice_dir / f"{uuid.uuid4().hex}.mp3"
        speakers = self._speakers(dj)
        for i, (name, voice) in enumerate(speakers):
            fallback = i == len(speakers) - 1
            spoken = self.spoken_text(text, dj, name)
            for attempt in range(1, (TTS_ATTEMPTS if fallback else 1) + 1):
                try:
                    await self.tts[name].synthesize(spoken, voice, path)
                    if i:
                        log.info("[%s] spoke with %s instead", self.sid, name)
                    return path
                except Exception as e:
                    if not fallback:
                        TTS_DOWN_UNTIL[name] = time.time() + TTS_COOLDOWN_SECONDS
                        log.warning(
                            "[%s] TTS %s failed (%s); falling back for %d min",
                            self.sid, name, e, TTS_COOLDOWN_SECONDS // 60,
                        )
                        break
                    if attempt == TTS_ATTEMPTS:
                        raise
                    log.warning("[%s] TTS %s attempt %d failed (%s); retrying", self.sid, name, attempt, e)
                    await asyncio.sleep(10)
        raise AssertionError("unreachable")

    async def audition(self, dj_id: str, dj: DJConfig, phase: str, include: list[str] | None) -> dict:
        """DJ booth: write and voice a break about two random songs, off air.

        `dj` may be an edited copy of the configured DJ (persona, voice, speed),
        so changes can be tried before they go into stations.yaml.
        """
        if not self.songs:
            await self.refresh_library()
        *played, nxt = self.rng.sample(self.songs, min(3, len(self.songs)))
        if phase == "sign_on":
            played = []
        length, words, max_extras = self.pick_length()
        if include is None:
            include = self.pick_segments(played, phase, max_extras)
        req = await self.build_break_request(
            played, nxt, phase, dj_id, include, dt.datetime.now(self.tz), max_words=words, length=length
        )
        if phase.startswith("deep_dive"):
            req.deep_dive = {"artist": nxt.get("artist"), "track_number": 1 if phase == "deep_dive_start" else 3,
                             "total_tracks": 8}
        started = time.monotonic()
        text = await self.writer.write(req, dj, self.st)
        wrote = time.monotonic() - started
        path = await self.speak(text, dj)
        return {
            "text": text,
            "words": len(text.split()),
            "length": f"{length} (max {words} words)" if length else f"max {words} words",
            "spoken_as": self.spoken_text(text, dj),
            "include": include,
            "just_played": ", ".join(f"{s['title']} by {s.get('artist')}" for s in played) or None,
            "up_next": f"{nxt['title']} by {nxt.get('artist')}",
            "audio": f"/api/booth/audio/{self.sid}/{path.name}",
            "source": "claude" if self.writer.active() else "template",
            "seconds": {"write": round(wrote, 1), "speak": round(time.monotonic() - started - wrote, 1)},
        }

    async def write_break(self, played: list[dict], nxt: dict, phase: str) -> tuple[str, BreakRequest, str]:
        """Decide who talks, what about and for how long, and write it: (dj_id, request, text).

        `played` are the songs since the last break that haven't been named yet.
        """
        eta = self.last_eta = self._eta(played)
        dj_id = self.st.dj_at(eta)
        handoff = self.cfg.djs[self.on_air_dj].name if self.on_air_dj and self.on_air_dj != dj_id else None
        length, words, max_extras = self.pick_length()
        include = self.pick_segments(played, phase, max_extras)
        req = await self.build_break_request(played, nxt, phase, dj_id, include, eta, handoff, words, length)
        text = await self.writer.write(req, self.cfg.djs[dj_id], self.st)
        return dj_id, req, text

    async def _prepare_break(self, played: list[dict], nxt: dict, phase: str) -> tuple[Item | None, BreakRequest]:
        dj_id, req, text = await self.write_break(played, nxt, phase)
        dj = self.cfg.djs[dj_id]
        try:
            path = await self.speak(text, dj)
        except Exception as e:
            log.error("[%s] TTS failed %d times (%s); skipping this break", self.sid, TTS_ATTEMPTS, e)
            return None, req
        self.on_air_dj = dj_id
        eta = self.last_eta.strftime("%-I:%M:%S %p") if self.last_eta else "?"
        log.info("[%s] prepared break (expected on air ~%s) %s: %s", self.sid, eta, dj.name, text)
        return Item(
            kind="voice",
            path=path,
            title=f"{dj.name} on the mic",
            artist=self.st.name,
            duration=len(text.split()) / WORDS_PER_SECOND,
            dj=dj.name,
            text=text,
            gain=dj.gain,
            overlap=self.st.talk.overlap_seconds,
            about=break_subjects(played, req.up_next),
        ), req
