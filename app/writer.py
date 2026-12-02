"""Writes what the DJ says between tracks, using Claude."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field

import anthropic

from config import DJConfig, LLMConfig, StationConfig

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
# After the API rejects the key, wait this long before trying Claude again.
AUTH_RETRY_SECONDS = 3600
# Drafting left in the reply ("Count: that's 30 words. Trimming: ..."), which TTS would read out.
META_TEXT = re.compile(
    r"\b(?:\d+\s+words|word\s+(?:count|limit)|(?:over|under)\s+the\s+limit"
    r"|(?:count|trimm(?:ed|ing)|revised|revision|draft|shorter|final(?:\s+version)?)\s*:)",
    re.I,
)


@dataclass
class BreakRequest:
    """Everything the DJ needs to know to write one break."""

    kind: str  # normal | sign_on | deep_dive_start | deep_dive_track | deep_dive_end
    max_words: int = 60
    length: str = ""  # name of the rolled length tier, e.g. "short"
    just_played: list[dict] = field(default_factory=list)  # not yet named on air, oldest first
    up_next: dict | None = None  # only when this break introduces it
    include: list[str] = field(default_factory=list)
    air_time: str = ""  # only set when the break may mention the time (time check, sign-on, shift change)
    handoff_from: str | None = None  # previous DJ's name when a shift changes
    artist_notes: dict[str, str] = field(default_factory=dict)  # artist -> bio excerpt
    stats: dict | None = None
    deep_dive: dict | None = None  # artist, track_number, total_tracks
    recent_breaks: list[str] = field(default_factory=list)  # this station's, newest first
    already_said: dict[str, list[str]] = field(default_factory=dict)  # artist -> past breaks about them
    song_notes: dict[str, str] = field(default_factory=dict)  # "Title by Artist" -> web research notes


def song_brief(s: dict | None) -> dict | None:
    if not s:
        return None
    keys = ("title", "artist", "album", "year", "genre")
    return {k: s[k] for k in keys if s.get(k)}


INSTRUCTIONS = {
    "back_announce": (
        "Name the songs in already_played (title and artist), oldest first. They have finished playing, so "
        "talk about them in the past tense, and nobody has named them on air yet. With two or three, work them "
        "in naturally rather than as a list."
    ),
    "coming_up": "Introduce up_next (title and artist): it plays right after you finish talking.",
    "fun_fact": (
        "Share one short tidbit, best first: the story behind one of the songs (what it's about, how it "
        "was written or recorded) from song_notes; a connection between the song that just played and the "
        "next one; and only failing those, something from artist_notes. It must be new to listeners: "
        "nothing already in already_said_about_these_artists or recent_breaks. If you have nothing new, "
        "skip the tidbit."
    ),
    "stats": (
        "Mention something from the listening stats (top songs, heavy rotation, top artists, "
        "or songs never played yet). These are this household's own plays, not global charts."
    ),
    "time_check": (
        "Give a casual time check from approximate_air_time. It's an estimate of when this airs, so keep it "
        "loose (\"coming up on half past one\"), never exact to the minute."
    ),
    "station_id": "Say the station name.",
}

KIND_INSTRUCTIONS = {
    "sign_on": "The station is just starting up. Welcome listeners and introduce the first song.",
    "deep_dive_start": (
        "Announce that we're going to spend a while with this artist: a run of their songs from the "
        "library, in order, with you chiming in every few songs. Give a little background on the "
        "artist from the notes, then introduce the first track."
    ),
    "deep_dive_track": (
        "We're partway through a run of songs by this artist, and you're chiming in between a few of "
        "them. Share one interesting thing, never one already told, and keep the run going."
    ),
    "deep_dive_end": (
        "The artist deep dive just wrapped up. Close it out briefly, then go back to "
        "regular programming with the next song."
    ),
}


class Writer:
    def __init__(self, cfg: LLMConfig):
        self.cfg = cfg
        self.client: anthropic.AsyncAnthropic | None = None
        self.disabled_until = 0.0
        if os.environ.get("ANTHROPIC_API_KEY", "").strip():
            self.client = anthropic.AsyncAnthropic()
            log.info("DJ scripts: Claude (%s)", cfg.model)
        else:
            log.info("DJ scripts: no ANTHROPIC_API_KEY set, using template breaks")

    def active(self) -> bool:
        """True when breaks are being written by Claude rather than the template."""
        return self.client is not None and time.time() >= self.disabled_until

    def system_prompt(self, dj: DJConfig, station: StationConfig) -> str:
        return f"""You are {dj.name}, a radio DJ on "{station.name}", a private station that plays music from one household's personal music library. {station.description}

The audience is {station.audience}. Keep everything appropriate for them.

Your persona:
{dj.persona.strip()}

How you talk:
- Write exactly the words you will say on air. They go straight to text-to-speech, so no stage directions, sound effects, emoji, markdown, or lists.
- Reply with only the final script, once. Don't count words, show a draft, or revise in your reply: everything you write is read out.
- Write things the way they are spoken: "featuring" rather than "ft.", and spell out symbols.
- Each song is named on air exactly once. Name only the songs in already_played, plus up_next when it's given; never name a song from recent_breaks again. If there's no up_next, don't tease or describe what's coming.
- Don't fall into a formula like "That was X. Up next, Y." Vary how you open and where the song names go.
- Stay under the word limit you're given. Short and punchy beats long.
- Only state facts that appear in the provided notes, or that you are certain are true and widely known. If you're not sure, skip the fact and talk about the music instead. Never invent dates, chart positions, awards, or quotes.
- Listeners have heard recent_breaks and already_said_about_these_artists. Never retell a fact from them, even reworded, and don't reuse their jokes, catchphrases, sign-offs or sentence shapes. Chart, sales and award stats are fine now and then, but not in two breaks running.
- Don't mention the time, day or time of day unless you're asked for a time check, signing on, or starting a shift.
- Tell tidbits as things you know. Never name websites, critics or other sources, and skip credits, studios and running times.
- Play counts and stats come from this household's own listening, never from global charts; describe them that way."""

    def user_prompt(self, req: BreakRequest, station: StationConfig) -> str:
        tasks = []
        if req.kind in KIND_INSTRUCTIONS:
            tasks.append(KIND_INSTRUCTIONS[req.kind])
        if req.handoff_from:
            tasks.append(f"You're just starting your shift, taking over from {req.handoff_from}. Say hello.")
        tasks += [INSTRUCTIONS[i] for i in req.include if i in INSTRUCTIONS]

        context = {
            "approximate_air_time": req.air_time,
            "already_played": [song_brief(s) for s in req.just_played],
            "up_next": song_brief(req.up_next),
            "deep_dive": req.deep_dive,
            "song_notes": req.song_notes or None,
            "artist_notes": req.artist_notes or None,
            "listening_stats": req.stats,
            "recent_breaks": req.recent_breaks or None,
            "already_said_about_these_artists": req.already_said or None,
        }
        context = {k: v for k, v in context.items() if v}
        task_lines = "\n".join(f"- {t}" for t in tasks)
        return (
            f"Write your next break between songs.\n\n"
            f"Do this:\n{task_lines}\n\n"
            f"Word limit: {req.max_words} words"
            f"{' (a deep dive intro may use up to double)' if req.kind == 'deep_dive_start' else ''}. "
            f"Treat it as a ceiling, not a target: a short break should feel quick.\n\n"
            f"Context:\n{json.dumps(context, indent=2, ensure_ascii=False)}"
        )

    async def write(self, req: BreakRequest, dj: DJConfig, station: StationConfig) -> str:
        if not self.active():
            return template_break(req, station)
        try:
            system, prompt = self.system_prompt(dj, station), self.user_prompt(req, station)
            for attempt in (1, 2):
                text = await self._ask(system, prompt)
                if not text:
                    break
                text = clean_for_speech(text)
                if not META_TEXT.search(text):
                    return text
                log.warning("Break had drafting notes in it (attempt %d), discarding: %s", attempt, text)
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
            self.disabled_until = time.time() + AUTH_RETRY_SECONDS
            log.warning(
                "Anthropic API key rejected (%s); using template breaks for the next %d minutes",
                e.message,
                AUTH_RETRY_SECONDS // 60,
            )
        except Exception as e:  # never let a script failure take the station off air
            log.warning("Claude request failed (%s); using template break", e)
        return template_break(req, station)

    async def _ask(self, system: str, prompt: str) -> str | None:
        assert self.client is not None
        kwargs = dict(
            model=self.cfg.model,
            max_tokens=4000,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            output_config={"effort": self.cfg.effort},
        )
        if self.cfg.fallbacks:
            try:
                resp = await self.client.beta.messages.create(
                    betas=[FALLBACK_BETA], fallbacks="default", **kwargs
                )
            except anthropic.BadRequestError as e:
                # e.g. a model without server-side fallback support
                log.warning("Request with fallbacks rejected (%s); retrying without", e.message)
                resp = await self.client.messages.create(**kwargs)
        else:
            resp = await self.client.messages.create(**kwargs)

        if resp.stop_reason == "refusal":
            log.warning("Claude declined the break (request %s)", resp._request_id)
            return None
        text = "".join(b.text for b in resp.content if b.type == "text").strip()
        return text or None

    async def research(self, song: dict) -> str | None:
        """Look a song up on the web: short notes for the DJ (never read out as-is).

        Returns "" when nothing reliable turned up, None when research is off or failed.
        """
        rc = self.cfg.research
        if not (rc.enabled and self.active() and song.get("title") and song.get("artist")):
            return None
        about = f'"{song["title"]}" by {song["artist"]}' + "".join(
            f", {k} {song[k]}" for k in ("album", "year") if song.get(k)
        )
        messages: list = [{"role": "user", "content": RESEARCH_PROMPT.format(song=about)}]
        try:
            for _ in range(3):  # a long search turn can pause; send it back to continue
                resp = await self.client.messages.create(
                    model=rc.model or self.cfg.model,
                    max_tokens=2000,
                    system=RESEARCH_SYSTEM,
                    messages=messages,
                    tools=[{"type": rc.tool, "name": "web_search", "max_uses": rc.max_searches}],
                )
                if resp.stop_reason != "pause_turn":
                    break
                messages = [messages[0], {"role": "assistant", "content": resp.content}]
        except Exception as e:
            log.warning("Song research failed for %s (%s)", about, e)
            return None
        if resp.stop_reason == "refusal":
            return ""
        return research_notes(resp.content)


RESEARCH_SYSTEM = (
    "You research songs for a radio DJ. You find the story behind a song that a listener would enjoy "
    "hearing about in one or two sentences, and you only report what your search results support."
)
RESEARCH_PROMPT = """Search the web for {song}.

Write 1 to 3 notes a listener would enjoy hearing about this song: what it's about, the story of how or why it was written or recorded, a song it borrows from or answers, a famous cover, or a memorable place it was used.

Leave out: chart positions, sales and certifications (unless truly remarkable), the artist's general biography, songwriter and producer credit lists, studios, running times, track numbers, critics' opinions, fan interpretations, and anything the sources disagree on. Better one good note than three dull ones.

Write each note as one plain sentence in your own words: no quotes from the sources, no website or publication names. Only include what the search results support. Reply with just the notes, one per line. If nothing about this specific song is worth telling, reply with exactly NONE."""


def research_notes(content: list) -> str:
    """The notes from a research reply: text after the last search result, or "" for NONE."""
    last_result = max((i for i, b in enumerate(content) if b.type == "web_search_tool_result"), default=-1)
    text = "".join(b.text for b in content[last_result + 1 :] if b.type == "text").strip()
    if not text or re.fullmatch(r"\W*NONE\W*", text):
        return ""
    return text


def clean_for_speech(text: str) -> str:
    text = re.sub(r"[*_#`]+", "", text)  # markdown
    text = re.sub(r"\[[^\]]*\]|\([^)]*(?:music|laughs?|pause|sfx)[^)]*\)", "", text, flags=re.I)
    return re.sub(r"\s+", " ", text).strip().strip('"')


def template_break(req: BreakRequest, station: StationConfig) -> str:
    """Used when Claude is unavailable, so the station keeps talking."""
    parts = []
    if req.just_played:
        names = " and ".join(f"{s.get('title')} by {s.get('artist')}" for s in req.just_played)
        parts.append(f"You heard {names}.")
    if req.up_next:
        parts.append(f"Here's {req.up_next.get('title')} by {req.up_next.get('artist')}.")
    parts.append(f"You're listening to {station.name}.")
    return " ".join(parts)
