"""Each TTS provider gets only its own voice settings."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from config import RadioConfig  # noqa: E402
from tts import ElevenLabsTTS, OpenAICompatibleTTS  # noqa: E402

PROVIDERS = {
    "kokoro": {"type": "openai", "base_url": "http://kokoro/v1", "model": "kokoro"},
    "elevenlabs": {"type": "elevenlabs", "api_key_env": "X"},
}


def config(djs):
    return RadioConfig.model_validate({
        "tts": {"default_provider": "kokoro", "providers": PROVIDERS},
        "djs": djs,
        "stations": {"main": {"name": "S", "library": "main", "default_dj": next(iter(djs))}},
    })


def test_shorthand_voice_belongs_to_the_default_provider():
    cfg = config({"d": {"name": "D", "persona": "p", "voice": "af_heart", "speed": 1.2}})
    [(provider, voice)] = cfg.djs["d"].speakers(cfg.tts)
    assert (provider, voice.voice, voice.speed) == ("kokoro", "af_heart", 1.2)


def test_kokoro_voice_is_never_sent_to_elevenlabs():
    with pytest.raises(ValueError, match="no voices.elevenlabs"):
        config({"d": {"name": "D", "persona": "p", "tts": "elevenlabs", "voice": "af_heart", "speed": 1.2}})


BOTH = {"kokoro": {"voice": "af_heart"}, "elevenlabs": {"voice": "EL123"}}


def test_elevenlabs_first_only_with_a_key_and_a_voice(monkeypatch):
    cfg = config({"d": {"name": "D", "persona": "p", "voices": BOTH},
                  "k": {"name": "K", "persona": "p", "voice": "am_puck"}})
    cfg.tts.prefer = ["elevenlabs"]
    monkeypatch.delenv("X", raising=False)
    assert [n for n, _ in cfg.djs["d"].speakers(cfg.tts)] == ["kokoro"]  # no key
    monkeypatch.setenv("X", "key")
    assert [n for n, _ in cfg.djs["d"].speakers(cfg.tts)] == ["elevenlabs", "kokoro"]
    assert [n for n, _ in cfg.djs["k"].speakers(cfg.tts)] == ["kokoro"]  # no ElevenLabs voice


def test_failure_falls_back_to_kokoro_and_cools_down(monkeypatch, tmp_path):
    import station
    from station import Station

    monkeypatch.setenv("X", "key")
    monkeypatch.setattr(station, "TTS_DOWN_UNTIL", {})
    cfg = config({"d": {"name": "D", "persona": "p", "voices": BOTH}})
    cfg.tts.prefer = ["elevenlabs"]
    calls = []

    class Fake:
        def __init__(self, name, fails):
            self.name, self.fails = name, fails

        async def synthesize(self, text, voice, dest):
            calls.append((self.name, voice.voice))
            if self.fails:
                raise RuntimeError("quota_exceeded")

    st = object.__new__(Station)
    st.sid, st.cfg, st.voice_dir = "main", cfg, tmp_path
    st.pronouncer = SimpleNamespace(apply=lambda text, style: text)
    st.tts = {"elevenlabs": Fake("elevenlabs", True), "kokoro": Fake("kokoro", False)}
    asyncio.run(st.speak("hi", cfg.djs["d"]))
    asyncio.run(st.speak("hi again", cfg.djs["d"]))
    # One ElevenLabs try, then Kokoro; the next break skips ElevenLabs while it cools down.
    assert calls == [("elevenlabs", "EL123"), ("kokoro", "af_heart"), ("kokoro", "af_heart")]


class Capture:
    def __init__(self):
        self.calls = []

    async def post(self, url, **kw):
        self.calls.append((url, kw))
        raise RuntimeError("stop")


def sent(cls, cfg, dj):
    provider_name, voice = dj.speakers(cfg.tts)[0]
    p = cls(cfg.tts.providers[provider_name])
    p.http = Capture()
    with pytest.raises(RuntimeError):
        asyncio.run(p.synthesize("hi", voice, Path("x.mp3")))
    return p.http.calls[0]


def test_each_provider_gets_its_own_voice(monkeypatch):
    monkeypatch.setenv("X", "key")
    cfg = config({"d": {"name": "D", "persona": "p", "tts": "elevenlabs", "voices": {
        "kokoro": {"voice": "af_heart", "speed": 1.2},
        "elevenlabs": {"voice": "EL123", "settings": {"stability": 0.4}},
    }}})
    dj = cfg.djs["d"]
    url, kw = sent(ElevenLabsTTS, cfg, dj)
    assert url.endswith("/text-to-speech/EL123")
    assert kw["json"]["voice_settings"] == {"stability": 0.4}  # no Kokoro speed

    url, kw = sent(OpenAICompatibleTTS, cfg, dj.model_copy(update={"tts": "kokoro"}))
    assert kw["json"]["voice"] == "af_heart" and kw["json"]["speed"] == 1.2
