"""What the terminal clients of Ask share: an answer that they show while the model writes it."""

from __future__ import annotations

import json
import unicodedata
from typing import Any

MEDIA_TYPE = "text/event-stream"
CUT = "The answer was cut because it reached its maximum length."


def literal(value: str) -> str:
    # Curses is a terminal, so never send source/model escape, OSC, bidi or
    # control characters to it. Newlines are layout, not terminal commands.
    # Each character counts alone, so a sequence that is split over two pieces of text is harmless too.
    return "".join(_literal(c) for c in value)


def _literal(c: str) -> str:
    if c in "\n\x85\u2028\u2029":
        return "\n"
    if c == "\t":
        return "    "
    if unicodedata.category(c) == "Zs":  # Any space, as in "10\u202f000 km". Without it, two words or numbers are one.
        return " "
    return c if c.isprintable() and unicodedata.category(c) != "Cf" else ""


def was_cut(receipt: dict[str, Any]) -> bool:
    usage = receipt.get("usage")
    return isinstance(usage, dict) and usage.get("finish_reason") == "length"


class AnswerEvents:
    """The events of one answer, from the bytes of the reply as they come."""

    def __init__(self) -> None:
        self._pending = b""
        self._end: tuple[bool, dict[str, Any]] | None = None

    def feed(self, data: bytes) -> str:
        """The text that is new. ValueError if this is not such a stream."""
        *events, self._pending = (self._pending + data).split(b"\n\n")
        text = ""
        for event in events:
            name, _, content = event.partition(b"\ndata: ")
            if name not in (b"event: text", b"event: answer", b"event: error"):
                continue
            body = json.loads(content)
            if self._end is not None or not isinstance(body, dict):
                raise ValueError("answer_stream_invalid")
            if name != b"event: text":
                self._end = name == b"event: answer", body
            elif isinstance(body.get("text"), str):
                text += body["text"]
            else:
                raise ValueError("answer_stream_invalid")
        return text

    def end(self) -> tuple[bool, dict[str, Any]]:
        """Whether it is an answer and not an error, and its content. ValueError if the stream broke off before."""
        if self._end is None:
            raise ValueError("answer_stream_incomplete")
        return self._end
