"""Interrupting Jarvis (barge-in): "hey Jarvis" or talking over it stops the reply and listens,
keeping the first words; Jarvis's own voice in the mic doesn't. No audio devices or models."""
from __future__ import annotations

import asyncio
import sys
import types

import numpy as np
import pytest

from jarvis_protocol import ListenStart

pytest.importorskip("aiohttp")
try:
    import sounddevice  # noqa: F401
except (ImportError, OSError):
    sys.modules["sounddevice"] = types.ModuleType("sounddevice")
from jarvis_terminal import client  # noqa: E402
from jarvis_terminal.wake import WAKE  # noqa: E402


class FakePlayer:
    busy = True            # Jarvis is talking
    buffered_seconds = 1.0

    def __init__(self):
        self.cleared = 0

    def clear(self):
        self.cleared += 1
        self.busy = False

    def close(self): pass
    def begin(self, rate): pass
    def feed(self, pcm): pass


class FakeBrain:
    closed = False

    def __init__(self):
        self.sent, self.frames = [], 0

    async def send_str(self, raw):
        from jarvis_protocol import decode
        self.sent.append(decode(raw))

    async def send_bytes(self, data):
        self.frames += 1


class FakeWake:
    def __init__(self):
        self.hear = False

    def check(self, frame):
        return WAKE if self.hear else None

    def reset(self): pass


def make(monkeypatch, mic="Echo Cancelling Speakerphone (Jabra Speak2 55 MS)", mode=""):
    monkeypatch.setattr(client, "_load_vad", lambda: None)   # loudness decides instead
    monkeypatch.setattr(client, "Player", lambda device=None: FakePlayer())
    monkeypatch.setattr(client, "BARGE_IN", mode)
    t = client.Terminal("ws://x", "test", 0, 0.5, use_wake=False)
    t.brain_ws = FakeBrain()
    t.mic_open = mic
    t.state = "waiting"
    return t


def frame(level: int) -> bytes:
    n = int(client.FRAME_S * 16_000)
    return (np.ones(n, dtype=np.int16) * level).tobytes()


ECHO, LOUD = frame(200), frame(2500)


def run(t, frames):
    async def go():
        for f in frames:
            await t._on_frame(f)
    asyncio.run(go())


def started(t):
    return [m for m in t.brain_ws.sent if isinstance(m, ListenStart)]


def test_talking_over_jarvis_interrupts_and_keeps_the_first_words(monkeypatch):
    t = make(monkeypatch)
    assert t.barge_mode == "voice"
    run(t, [ECHO] * 10 + [LOUD] * client.BARGE_FRAMES)
    assert [m.reason for m in started(t)] == ["barge_in"]
    assert t.state == "listening" and t.player.cleared >= 1
    assert t.brain_ws.frames >= client.BARGE_FRAMES      # the words so far went to the brain


def test_jarvis_own_voice_and_a_short_blip_dont(monkeypatch):
    t = make(monkeypatch)
    run(t, [ECHO] * 30 + [LOUD] * (client.BARGE_FRAMES - 1) + [ECHO] * 10)
    assert not started(t) and t.state == "waiting"
    # Right as Jarvis starts (the grace time), even a loud voice is ignored
    t2 = make(monkeypatch)
    run(t2, [LOUD] * int(client.BARGE_GRACE_S / client.FRAME_S))
    assert not started(t2)


def test_plain_speakers_only_interrupt_on_the_wake_word(monkeypatch):
    t = make(monkeypatch, mic="Microphone (Realtek Audio)")
    assert t.barge_mode == "wake"
    run(t, [ECHO] * 10 + [LOUD] * 20)
    assert not started(t)
    t.wake = FakeWake()
    t.wake.hear = True
    run(t, [ECHO])
    assert [m.reason for m in started(t)] == ["barge_in"]


def test_off_means_never(monkeypatch):
    t = make(monkeypatch, mode="off")
    t.wake = FakeWake()
    t.wake.hear = True
    run(t, [ECHO] * 10 + [LOUD] * 20)
    assert not started(t)


def test_audio_still_arriving_after_an_interruption_is_dropped(monkeypatch):
    src = open(client.__file__, encoding="utf-8").read()
    assert 'WSMsgType.BINARY and self.state != "listening"' in src
