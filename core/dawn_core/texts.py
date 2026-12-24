"""How long a text Dawn keeps may be, measured as Dawn sends it.

Every alarm, preset and station is in the state each page is sent several times a second, as JSON with what is not
ASCII escaped (a letter with an accent takes 6 bytes, an emoji 12); and in a backup, which a restore takes 2 MiB of at
most. Characters alone let 500 presets of 200 emoji make a state of 13 MiB, sent three times a second, and a backup of
the clock its own restore refused (security review, round Z). So a text is bounded in bytes as sent, and the texts of
all the alarms, and of all the presets, are bounded together.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from typing import Annotated, Any

from pydantic import AfterValidator, Field

LABEL_BYTES = 600  # (200 letters of ASCII, 100 with accents, 50 emoji)
SOURCE_BYTES = 2048  # (a stream's address, the longest a source is: some hundreds)
SHORT_BYTES = 128  # (a station's or an ensemble's name: DAB's are 16 characters)
TINY_BYTES = 16  # (a service's or an ensemble's id, a channel)
ALARMS_TEXT = 64 * 1024  # the labels and sources of all the alarms together
PRESETS_TEXT = 128 * 1024  # ... and of all the presets


def sent_bytes(s: str) -> int:
    """The bytes `s` takes in a state as Dawn sends it (JSON, what is not ASCII escaped), quotes left out."""
    return len(json.dumps(s)) - 2


def _within(most: int) -> Callable[[str], str]:
    def check(v: str) -> str:
        n = sent_bytes(v)
        if n > most:
            raise ValueError(f"this text takes {n} bytes as Dawn sends it, {most} at most (a character that is not "
                             "ASCII takes 6, an emoji 12)")
        return v
    return check


Label = Annotated[str, Field(max_length=200), AfterValidator(_within(LABEL_BYTES))]
Source = Annotated[str, Field(max_length=SOURCE_BYTES), AfterValidator(_within(SOURCE_BYTES))]
Short = Annotated[str, Field(max_length=SHORT_BYTES), AfterValidator(_within(SHORT_BYTES))]
Tiny = Annotated[str, Field(max_length=TINY_BYTES), AfterValidator(_within(TINY_BYTES))]


def fit(s: str, most_bytes: int = LABEL_BYTES, most_chars: int = 200) -> str:
    """`s` cut to fit: what a clock kept before these bounds (an alarm's label of 250 characters, as round Y took it) is
    restored cut, not refused whole (the sceptic, round Z)."""
    s = s[:most_chars]
    while s and sent_bytes(s) > most_bytes:
        s = s[:-1]
    return s


def short_loc(loc: Iterable[Any]) -> list[Any]:
    """Where a validation error is, each part of it 60 characters at most: a part is a name the request gave, and twenty
    errors under one name of 64 KiB made an answer of 1.3 MB from a request of 64 KiB (round Z)."""
    return [x if not isinstance(x, str) or len(x) <= 60 else x[:57] + "..." for x in loc]


def text_of(rows: Iterable[Any], fields: tuple[str, ...] = ("label", "source")) -> int:
    """The bytes the given fields of these rows (objects or dicts) take together, as sent."""
    total = 0
    for r in rows:
        for f in fields:
            v = r.get(f) if isinstance(r, dict) else getattr(r, f, None)
            if isinstance(v, str):
                total += sent_bytes(v)
    return total


def too_much(what: str, total: int, most: int) -> str | None:
    """What to say when `total` bytes of `what` is past `most`, or None."""
    if total <= most:
        return None
    return (f"the labels and sources of Dawn's {what} would take {total // 1024} KiB as Dawn sends them, {most // 1024} "
            f"KiB at most: shorten one, or delete one first")
