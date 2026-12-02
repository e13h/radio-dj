"""Station configuration (stations.yaml) models.

NOTE: every file in this directory is rendered through Ansible's Jinja
templating on deploy, so avoid double curly braces and brace-hash pairs.
"""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


class ResearchConfig(BaseModel):
    """Web research for fun-fact breaks: stories behind songs, saved per song."""

    enabled: bool = True
    # Sonnet: Haiku's notes mixed in source quotes and fan claims. Each song is
    # researched once per keep_days, so this costs little. None = llm.model.
    model: str | None = "claude-sonnet-5-5"
    max_searches: int = Field(default=2, ge=1)  # per song
    keep_days: float = 90  # reuse a song's notes (or "nothing found") this long
    tool: str = "web_search_20250305"  # Anthropic web search tool version


class LLMConfig(BaseModel):
    model: str = "claude-haiku-5-5"
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"
    # Server-side refusal fallback. Only some models support it (not Haiku).
    fallbacks: bool = False
    research: ResearchConfig = Field(default_factory=ResearchConfig)


class TTSProviderConfig(BaseModel):
    # "openai" = any OpenAI-compatible /v1/audio/speech endpoint
    # (Kokoro-FastAPI locally, OpenAI in the cloud, ...).
    type: Literal["openai", "elevenlabs"]
    base_url: str | None = None
    model: str | None = None
    # Name of the environment variable holding the API key (never the key itself).
    api_key_env: str | None = None
    speed: float | None = None
    # How this provider takes pronunciation fixes: "kokoro" understands exact
    # phonemes ([word](/phonemes/)); "text" only gets sound-alike spellings.
    pronunciation: Literal["kokoro", "text"] = "text"

    def has_key(self) -> bool:
        """False when the provider needs an API key and its env var is empty."""
        return not self.api_key_env or bool(os.environ.get(self.api_key_env))


class TTSConfig(BaseModel):
    # Every DJ needs a voice here; it's also the fallback when a preferred
    # provider fails.
    default_provider: str
    # Providers tried first, in order, for DJs without their own `tts`. One
    # is skipped when its API key isn't set or the DJ has no voice for it.
    prefer: list[str] = Field(default_factory=list)
    providers: dict[str, TTSProviderConfig]


class Voice(BaseModel):
    """A DJ's voice on one TTS provider."""

    voice: str  # provider-specific: a Kokoro voice or blend, an ElevenLabs voice ID, ...
    speed: float | None = None  # speaking rate, 1.0 = normal (overrides the provider's speed)
    # ElevenLabs only: voice_settings sent as-is, e.g. stability, similarity_boost,
    # style, use_speaker_boost. Ignored by other providers.
    settings: dict = Field(default_factory=dict)


class DJConfig(BaseModel):
    name: str
    persona: str
    # Provider tried first for this DJ instead of tts.prefer. tts.default_provider
    # still takes over when it fails.
    tts: str | None = None
    # This DJ's voice on each provider it may use, by provider name. Settings
    # for one provider are never sent to another.
    voices: dict[str, Voice] = Field(default_factory=dict)
    # Shorthand for voices.<tts.default_provider>, as older configs have it.
    voice: str | None = None
    speed: float | None = None
    # Loudness nudge applied by Liquidsoap to this DJ's voice, e.g. "-2 dB".
    gain: str | None = None

    def speakers(self, tts: TTSConfig) -> list[tuple[str, Voice]]:
        """(provider name, voice) to try, in order: preferred ones it has a voice and key for, then the default."""
        order = [self.tts] if self.tts else list(tts.prefer)
        names = [n for n in order if n in self.voices and tts.providers[n].has_key()]
        if tts.default_provider in self.voices:
            names.append(tts.default_provider)
        return [(n, self.voices[n]) for n in dict.fromkeys(names)]

    def with_voice(self, provider: str, voice: str | None = None, speed: float | None = None) -> "DJConfig":
        """A copy with this provider's voice or speed changed (DJ booth)."""
        current = self.voices[provider]
        changed = current.model_copy(update={"voice": voice or current.voice, "speed": speed or current.speed})
        return self.model_copy(update={"voices": {**self.voices, provider: changed}})


class Shift(BaseModel):
    dj: str
    days: list[str] = Field(default_factory=lambda: list(DAYS))
    start: dt.time = dt.time(0, 0)
    end: dt.time = dt.time(0, 0)  # end <= start means the shift wraps past midnight

    @model_validator(mode="after")
    def _check_days(self) -> "Shift":
        bad = [d for d in self.days if d not in DAYS]
        if bad:
            raise ValueError(f"unknown day(s) {bad}; use {DAYS}")
        return self

    def covers(self, when: dt.datetime) -> bool:
        t = when.time()
        today = DAYS[when.weekday()]
        if self.start < self.end:
            return today in self.days and self.start <= t < self.end
        # Wrapping shift (or 24h when start == end): the part after midnight
        # belongs to the day the shift started.
        if t >= self.start:
            return today in self.days
        yesterday = DAYS[(when.weekday() - 1) % 7]
        return t < self.end and yesterday in self.days


class Segments(BaseModel):
    """Probability (0-1) that each optional element is included in a break."""

    coming_up: float = 0.5
    fun_fact: float = 0.35
    stats: float = 0.08
    time_check: float = 0.15
    station_id: float = 0.15


class BreakLength(BaseModel):
    words: int = Field(gt=0)  # word limit given to the writer
    weight: float = Field(default=1.0, ge=0)  # relative odds of this length
    # Most optional extras (coming up, fun fact, stats, ...) a break of this
    # length may include. None = no cap.
    extras: int | None = Field(default=None, ge=0)


class TalkConfig(BaseModel):
    # A break every N songs. Each song is named on air once, so with 2 a break
    # names the song or two since the last one (or introduces the next).
    every_n_tracks: int = 2
    # Used when `lengths` is empty: every break gets this word limit.
    max_words: int = 60
    # Each break rolls one length by weight, e.g. short/medium/long.
    lengths: dict[str, BreakLength] = Field(default_factory=dict)
    # Seconds the DJ's voice overlaps the music on either side of a break.
    # 0 = back to back (the DJ never talks over a song); up to 3 = DJ talks
    # over the end of the outgoing song and the intro of the next one.
    overlap_seconds: float = Field(default=0.0, ge=0.0, le=3.0)
    segments: Segments = Field(default_factory=Segments)
    # The DJ sees this station's last N breaks (any DJ), to avoid reusing phrases...
    recent_breaks: int = Field(default=10, ge=0)
    # ...and everything said about this break's artists in the last N days, to
    # avoid retelling facts.
    memory_days: float = Field(default=3, ge=0)


class RotationConfig(BaseModel):
    # Share of picks drawn from your most-played songs ("heavy rotation"),
    # so favourites still come around even though rotation favours the unplayed.
    favorites_share: float = 0.15
    favorites_pool: float = 0.1  # top fraction of the library by play count
    # Don't repeat an artist within this many tracks (when the library allows).
    artist_separation: int = 4
    # Fraction of the library that must play before a track may repeat.
    repeat_window: float = 0.5


class DeepDiveConfig(BaseModel):
    enabled: bool = True
    chance_per_track: float = 0.02
    min_hours_between: float = 4
    min_tracks: int = 5
    max_tracks: int = 15
    # Don't revisit the same artist for this many days.
    artist_cooldown_days: float = 30
    # During a deep dive the DJ chimes in every N tracks (with a fact about the artist).
    talk_every_n_tracks: int = 3


class StationConfig(BaseModel):
    name: str
    description: str = ""
    library: str  # Navidrome library name
    audience: str = "a general adult audience"
    shuffle: Literal["random", "rotation"] = "rotation"
    default_dj: str
    schedule: list[Shift] = Field(default_factory=list)
    talk: TalkConfig = Field(default_factory=TalkConfig)
    rotation: RotationConfig = Field(default_factory=RotationConfig)
    deep_dive: DeepDiveConfig = Field(default_factory=DeepDiveConfig)
    scrobble: bool = False

    def dj_at(self, when: dt.datetime) -> str:
        for shift in self.schedule:
            if shift.covers(when):
                return shift.dj
        return self.default_dj


class Pronunciation(BaseModel):
    phonemes: str | None = None  # Kokoro phonemes, without the slashes
    say: str | None = None  # sound-alike spelling, for any voice

    @model_validator(mode="after")
    def _need_one(self) -> "Pronunciation":
        if not (self.phonemes or self.say):
            raise ValueError("a pronunciation needs phonemes or say")
        if self.phonemes:
            self.phonemes = self.phonemes.strip().strip("/")
        return self


class RadioConfig(BaseModel):
    timezone: str = "UTC"
    public_url: str = ""
    stream_url: str = ""
    library_refresh_minutes: int = 30
    llm: LLMConfig = Field(default_factory=LLMConfig)
    tts: TTSConfig
    djs: dict[str, DJConfig]
    stations: dict[str, StationConfig]
    # Name -> fix. "/phonemes/" (Kokoro), a sound-alike spelling, or both:
    # {phonemes: "...", say: "..."}. Matched as whole words, ignoring case.
    pronunciations: dict[str, Pronunciation] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _expand_pronunciations(cls, data: dict) -> dict:
        prons = (data or {}).get("pronunciations") or {}
        out = {}
        for name, fix in prons.items():
            if isinstance(fix, str):
                fix = fix.strip()
                is_phonemes = len(fix) > 2 and fix.startswith("/") and fix.endswith("/")
                fix = {"phonemes": fix[1:-1]} if is_phonemes else {"say": fix}
            out[str(name)] = fix
        return {**data, "pronunciations": out}

    @model_validator(mode="after")
    def _check_refs(self) -> "RadioConfig":
        for sid, st in self.stations.items():
            for dj_id in [st.default_dj] + [s.dj for s in st.schedule]:
                if dj_id not in self.djs:
                    raise ValueError(f"station {sid!r} references unknown dj {dj_id!r}")
        default = self.tts.default_provider
        for name in [default, *self.tts.prefer]:
            if name not in self.tts.providers:
                raise ValueError(f"tts names unknown provider {name!r}")
        for dj_id, dj in self.djs.items():
            if dj.voice and default not in dj.voices:
                dj.voices[default] = Voice(voice=dj.voice, speed=dj.speed)
            dj.voice = dj.speed = None
            if dj.tts and dj.tts not in self.tts.providers:
                raise ValueError(f"dj {dj_id!r} uses unknown tts provider {dj.tts!r}")
            if dj.tts and dj.tts not in dj.voices:
                raise ValueError(f"dj {dj_id!r} speaks with {dj.tts!r} but has no voices.{dj.tts} (voice and speed)")
            if default not in dj.voices:
                raise ValueError(f"dj {dj_id!r} needs voices.{default}, the fallback voice")
            unknown = set(dj.voices) - set(self.tts.providers)
            if unknown:
                raise ValueError(f"dj {dj_id!r} has voices for unknown tts provider(s) {sorted(unknown)}")
        return self


def load_config(path: str | Path) -> RadioConfig:
    with open(path) as f:
        return RadioConfig.model_validate(yaml.safe_load(f))
