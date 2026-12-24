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

from pydantic import AfterValidator, BeforeValidator, Field

LABEL_BYTES = 600  # (200 letters of ASCII, 100 with accents, 50 emoji)
SOURCE_BYTES = 2048  # (a stream's address, the longest a source is: some hundreds)
SHORT_BYTES = 128  # (a station's or an ensemble's name: DAB's are 16 characters)
TINY_BYTES = 16  # (a service's or an ensemble's id, a channel)
ALARMS_TEXT = 64 * 1024  # the labels and sources of all the alarms together
PRESETS_TEXT = 128 * 1024  # ... and of all the presets
STATIONS_TEXT = 96 * 1024  # ... and the texts of all the stations a restore brings (a scan finds some hundreds)
STATION_FIELDS = ("sid", "channel", "ensemble_eid", "ensemble_label", "label", "short_label", "codec", "pty")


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


def _fitted(v: Any) -> Any:
    return fit(v) if isinstance(v, str) else v


# a label is cut to fit, from a page, a restore or a file alike: one kept from before these bounds is saved cut, not
# refused (the sceptic, round AA: an alarm's label of 729 bytes as sent, taken by round Z, could not be saved again)
Label = Annotated[str, BeforeValidator(_fitted), Field(max_length=200), AfterValidator(_within(LABEL_BYTES))]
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


def unsendable(doc: Any) -> str | None:
    """What in `doc` (as Python's json reads it) no answer of Dawn's could carry, or None: NaN or an infinity (JSON has
    neither: every answer with one in fails), or a text that is not UTF-8 (a lone surrogate, which JSON lets a request
    escape: every answer with it fails); names included. A setting saved with one made the settings page, the state
    and the backup answer 500 until the file was mended by hand (security review, round AA)."""
    stack = [doc]
    while stack:
        v = stack.pop()
        if isinstance(v, dict):
            stack.extend(v.keys())
            stack.extend(v.values())
        elif isinstance(v, list | tuple):
            stack.extend(v)
        elif isinstance(v, float) and v != v or isinstance(v, float) and v in (float("inf"), float("-inf")):
            return "a number that is not one (NaN or infinity)"
        elif isinstance(v, str):
            try:
                v.encode("utf-8")
            except UnicodeEncodeError:
                return "a text that is not UTF-8"
    return None


def mend(doc: Any) -> Any:
    """`doc` with what `unsendable` names made sendable: a lone surrogate becomes "?", a NaN or an infinity is left out
    (its default then stands). For a file or a backup kept from before the check, not refused whole."""
    if isinstance(doc, dict):
        return {mend(k): mend(v) for k, v in doc.items() if not (isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))))}
    if isinstance(doc, list):
        return [mend(v) for v in doc if not (isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))))]
    if isinstance(doc, str):
        try:
            doc.encode("utf-8")
        except UnicodeEncodeError:
            return doc.encode("utf-8", "replace").decode("utf-8")
    return doc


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


def too_much(what: str, total: int, most: int, before: int | None = None) -> str | None:
    """What to say when `total` bytes of `what` is past `most`, or None; with `before` (what they take now), a change
    that does not make them larger is never refused (the sceptic, round AA: a clock past the bound from before it, its
    presets kept, could not rename one shorter)."""
    if total <= most or (before is not None and total <= before):
        return None
    return (f"the labels and sources of Dawn's {what} would take {total // 1024} KiB as Dawn sends them, {most // 1024} "
            f"KiB at most: shorten one, or delete one first")
