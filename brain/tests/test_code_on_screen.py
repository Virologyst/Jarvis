"""Code snippets: ``` blocks go to the screen untouched and are never spoken."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jarvis_brain.persona import SYSTEM_PROMPT  # noqa: E402
from jarvis_brain.sentences import CodeFence, speakable  # noqa: E402

REPLY = ("[happy] Here's the snippet, it's on screen.\n```python\ndef first(xs: list[str]) -> str:\n"
         "    return xs[0]\n```\nCall it with your list.")


def split_all(pieces):
    fence, out = CodeFence(), []
    for p in pieces:
        out += fence.feed(p)
    out += fence.flush()
    code = "".join(t for c, t in out if c)
    prose = "".join(t for c, t in out if not c)
    return prose, code


@pytest.mark.parametrize("size", [1, 2, 3, 5, 200])
def test_code_blocks_are_split_out_however_the_text_streams(size):
    pieces = [REPLY[i:i + size] for i in range(0, len(REPLY), size)]
    prose, code = split_all(pieces)
    assert code == "```python\ndef first(xs: list[str]) -> str:\n    return xs[0]\n```"
    assert prose == "[happy] Here's the snippet, it's on screen.\n\nCall it with your list."


def test_unfinished_block_is_closed_and_inline_code_spoken_plainly():
    prose, code = split_all(["Run this:\n```bash\npip install x"])
    assert prose == "Run this:\n" and code == "```bash\npip install x```"
    assert split_all(["just `two` ticks``"]) == ("just `two` ticks``", "")
    assert speakable("Open `tools.py` now.") == "Open tools.py now."


def test_session_shows_code_but_never_speaks_it():
    server = pytest.importorskip("jarvis_brain.server")
    from jarvis_protocol import ReplyText, decode

    class FakeWS:
        closed = False

        def __init__(self):
            self.sent = []

        async def send_str(self, raw):
            self.sent.append(decode(raw))

        async def send_bytes(self, data):
            pass

    spoken = []
    tts = NS(sample_rate=16000,
             synthesize=lambda text, voice, speed: spoken.append(text) or b"\0" * 320)
    brain = NS(settings=NS(model="m", effort="low", idle_reset_minutes=10), client=None,
               upgrades=None, tasks=None, tts=tts, stt=None, approvals=NS(pending=lambda: []))

    async def go():
        ws = FakeWS()
        session = server.TerminalSession(brain, ws)

        async def pieces():
            for i in range(0, len(REPLY), 7):
                yield REPLY[i:i + 7]
        await session._speak_stream(pieces())
        shown = "".join(m.text for m in ws.sent if isinstance(m, ReplyText) and m.text)
        assert "list[str]" in shown and "xs[0]" in shown and "```python" in shown
        assert "[happy]" not in shown
        said = " ".join(spoken)
        assert "def " not in said and "return" not in said and "```" not in said
        assert "Here's the snippet" in said and "Call it with your list." in said

    asyncio.run(go())


def test_prompt_allows_code_on_screen():
    prompt = " ".join(SYSTEM_PROMPT.split())
    assert "put it in a fenced code block" in prompt and "never read code out" in prompt
    assert "code blocks, emoji" not in prompt
