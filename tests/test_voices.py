"""Each TTS provider gets only its own voice settings."""

import asyncio
import sys
from pathlib import Path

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
    dj = config({"d": {"name": "D", "persona": "p", "voice": "af_heart", "speed": 1.2}}).djs["d"]
    provider, voice = dj.speaker("kokoro")
    assert (provider, voice.voice, voice.speed) == ("kokoro", "af_heart", 1.2)


def test_kokoro_voice_is_never_sent_to_elevenlabs():
    with pytest.raises(ValueError, match="no voices.elevenlabs"):
        config({"d": {"name": "D", "persona": "p", "tts": "elevenlabs", "voice": "af_heart", "speed": 1.2}})


class Capture:
    def __init__(self):
        self.calls = []

    async def post(self, url, **kw):
        self.calls.append((url, kw))
        raise RuntimeError("stop")


def sent(cls, cfg, dj):
    provider_name, voice = dj.speaker(cfg.tts.default_provider)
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
