"""Station logos: the latest MOT slide per service, or a generated monogram."""

from __future__ import annotations

import colorsys
import hashlib
import html
import logging
import os
import re
from pathlib import Path

log = logging.getLogger("dawn.dab.logos")

_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/jpg": "jpg", "image/webp": "webp", "image/gif": "gif"}


def service_colour(sid: str) -> str:
    h = hashlib.sha1(sid.lower().encode()).digest()
    hue = h[0] / 255
    sat = 0.45 + (h[1] / 255) * 0.25
    val = 0.55 + (h[2] / 255) * 0.25
    r, g, b = colorsys.hsv_to_rgb(hue, sat, val)
    return f"#{int(r * 255):02x}{int(g * 255):02x}{int(b * 255):02x}"


def monogram_letters(label: str) -> str:
    words = [w for w in re.split(r"[\s\-_/.]+", label.strip()) if w]
    if not words:
        return "??"
    if len(words) == 1:
        w = words[0]
        return (w[:2]).upper() if len(w) >= 2 else (w + w).upper()
    return (words[0][0] + words[1][0]).upper()


def monogram_svg(sid: str, label: str, size: int = 256) -> str:
    colour = service_colour(sid)
    letters = html.escape(monogram_letters(label))
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 256 256">'
        f'<rect width="256" height="256" rx="40" fill="{colour}"/>'
        f'<text x="128" y="128" dy="0.36em" text-anchor="middle" font-family="Inter, system-ui, sans-serif" '
        f'font-weight="700" font-size="124" fill="rgba(255,255,255,0.92)" letter-spacing="-4">{letters}</text>'
        f"</svg>"
    )


_SID = re.compile(r"[0-9a-f]{1,8}")  # a service id as norm_sid() writes it
# A bound on what a transmitter in range can make Dawn keep (slides for ever new service ids, or large ones), on the SD
# card's root filesystem when there is no data disk (security review, round Q): far more services than any place
# receives, the oldest slide going first; and a slide as large as no DAB slideshow sends (50 kB at most: ETSI TS 101 499)
MAX_SLIDES = 300
MAX_SLIDE_BYTES = 512 * 1024


class LogoCache:
    """One image per service, named after the service id. The id comes from welle-cli (and from the URL of a logo
    request): only a real id becomes a file name, so nothing is written, listed or deleted outside the cache."""

    def __init__(self, data_dir: Path):
        """In the data directory; when dawn-core cannot write that (a data directory that is root's, or missing), no
        slide is kept: the web shows the station's monogram. Not in the runtime directory instead, which is in memory
        (/run, or /tmp) and which a transmitter in range, with slides for ever new service ids, would fill (security
        review, round O). A cache: never a reason for dawn-core not to start."""
        self.dir: Path | None = None
        d = data_dir / "logos"
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            log.error("cannot keep station slides in %s (%s): none are kept", d, e)
            return
        if os.access(d, os.W_OK | os.X_OK):
            self.dir = d
        else:
            log.error("cannot keep station slides in %s (not writable): none are kept", d)

    @staticmethod
    def valid(sid: str) -> bool:
        return isinstance(sid, str) and _SID.fullmatch(sid) is not None

    def path_for(self, sid: str) -> Path | None:
        if not self.valid(sid) or self.dir is None:
            return None
        for ext in ("png", "jpg", "webp", "gif"):
            p = self.dir / f"{sid}.{ext}"
            if p.exists():
                return p
        return None

    def store(self, sid: str, data: bytes, content_type: str) -> Path | None:
        if not self.valid(sid):
            log.warning("not storing a slide for %r: not a service id", sid[:40] if isinstance(sid, str) else sid)
            return None
        if self.dir is None:
            return None
        if len(data) > MAX_SLIDE_BYTES:
            log.warning("not storing a slide of %d bytes for %s: more than any DAB slideshow sends", len(data), sid)
            return None
        ext = _EXT.get(content_type.split(";")[0].strip().lower(), "jpg")
        mine = list(self.dir.glob(f"{sid}.*"))
        for old in mine:
            if old.suffix != f".{ext}":
                old.unlink(missing_ok=True)
        if not mine:
            self._make_room()
        p = self.dir / f"{sid}.{ext}"
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(p)
        return p

    def _make_room(self) -> None:
        """Room for one more service's slide: the oldest go while there are MAX_SLIDES."""
        try:
            slides = sorted((f for f in self.dir.iterdir() if f.is_file() and self.valid(f.stem)), key=lambda f: f.stat().st_mtime) if self.dir else []
        except OSError:
            return
        for old in slides[: max(0, len(slides) - MAX_SLIDES + 1)]:
            old.unlink(missing_ok=True)

    def version(self, sid: str) -> int:
        p = self.path_for(sid)
        return int(p.stat().st_mtime) if p else 0

    def url(self, sid: str) -> str:
        return f"/api/dab/logo/{sid}?v={self.version(sid)}"
