"""Split streamed text into sentences so each can be spoken as soon as it's complete."""

from __future__ import annotations

import re

# End of sentence: . ! ? (optionally followed by quotes/brackets) then whitespace.
# Lookbehind skips common abbreviations and decimals like "3.5".
_BOUNDARY = re.compile(r'(?<!\bMr)(?<!\bMrs)(?<!\bDr)(?<!\be\.g)(?<!\bi\.e)[.!?]+["\')\]]*\s+')


class SentenceSplitter:
    def __init__(self, min_chars: int = 12):
        self.buffer = ""
        self.min_chars = min_chars

    def feed(self, text: str) -> list[str]:
        """Add streamed text; return any sentences now complete."""
        self.buffer += text
        out = []
        start = 0
        for m in _BOUNDARY.finditer(self.buffer):
            candidate = self.buffer[start:m.end()].strip()
            if len(candidate) >= self.min_chars:
                out.append(candidate)
                start = m.end()
        self.buffer = self.buffer[start:]
        return out

    def flush(self) -> list[str]:
        rest, self.buffer = self.buffer.strip(), ""
        return [rest] if rest else []


class CodeFence:
    """Splits streamed reply text into prose and ``` fenced code blocks.

    Code blocks are for the screen only: they go out with their fences so the screen can show
    them as copyable code, and they're never spoken or touched by the mood-tag stripper (code
    like list[str] would lose its brackets). feed() returns (is_code, text) pieces in order;
    a fence split across streamed pieces is held back until it's complete.
    """

    FENCE = "```"

    def __init__(self):
        self.in_code = False
        self.pending = ""

    def feed(self, piece: str) -> list[tuple[bool, str]]:
        text = self.pending + piece
        self.pending = ""
        out: list[tuple[bool, str]] = []
        while text:
            i = text.find(self.FENCE)
            if i == -1:
                # Hold back trailing backticks: they may be the start of a fence
                keep = len(text) - len(text.rstrip("`"))
                keep = min(keep, len(self.FENCE) - 1)
                body, self.pending = (text[:-keep], text[-keep:]) if keep else (text, "")
                if body:
                    out.append((self.in_code, body))
                break
            if self.in_code:
                out.append((True, text[:i + len(self.FENCE)]))     # code, closing fence and all
                self.in_code = False
            else:
                if text[:i]:
                    out.append((False, text[:i]))
                out.append((True, self.FENCE))                     # the opening fence
                self.in_code = True
            text = text[i + len(self.FENCE):]
        return out

    def flush(self) -> list[tuple[bool, str]]:
        rest, self.pending = self.pending, ""
        if self.in_code:
            self.in_code = False
            return [(True, rest + self.FENCE)]     # close an unfinished block on screen
        return [(False, rest)] if rest else []


def speakable(prose: str) -> str:
    """Prose as it should be spoken: inline `code` loses its backticks."""
    return prose.replace("`", "")
