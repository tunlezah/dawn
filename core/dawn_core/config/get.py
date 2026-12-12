"""The few settings the installer, the updater and the kiosk launcher need, as dawn-core itself reads them.

    python -m dawn_core.config.get general.name web.port

One line per key, in the order asked. The file is read the way dawn-core reads it at start (`load_at_start`): defaults
filled in, a section that does not validate on its defaults. deploy/install.sh used to take these values out of
config.yaml with grep, sed and awk, a line at a time: the first `name:` in the file, whatever section it was in; a
port that was never looked at. Here they are the values dawn-core will use.

Only the keys in READABLE are answered, so nothing that calls this can be made to print the PIN or a password. A
value is one line: control characters in it become spaces. None is an empty line; true and false are written so.
What is wrong with the file, when something is, goes to stderr as one line (it holds no values); the exit status
is 0 all the same, because the values printed are the ones in use. 2: a key that is not answered."""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from pathlib import Path

from .loader import load_at_start
from .schema import DawnConfig

READABLE: dict[str, Callable[[DawnConfig], object]] = {
    "general.name": lambda c: c.general.name,
    "general.hostname": lambda c: c.general.hostname,
    # the name AirPlay announces: airplay.name, else general.name
    "airplay.effective_name": lambda c: c.airplay_name(),
    "display.panel": lambda c: c.display.panel,
    "display.rotation": lambda c: c.display.rotation,
    "display.kiosk_url": lambda c: c.display.kiosk_url,
    "audio.pinned_sink": lambda c: c.audio.pinned_sink,
    "network.hotspot.enabled": lambda c: c.network.hotspot.enabled,
    "web.port": lambda c: c.web.port,
}


def as_line(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return "".join(ch if ch.isprintable() else " " for ch in str(value)).strip()


def main(argv: list[str], path: Path | None = None) -> int:
    unknown = [k for k in argv if k not in READABLE]
    if unknown or not argv:
        print(f"usage: python -m dawn_core.config.get KEY...   (not answered: {', '.join(unknown) or 'no key given'}; "
              f"answered: {', '.join(READABLE)})", file=sys.stderr)
        return 2
    logging.disable(logging.CRITICAL)  # the loader logs what it reports here; stdout holds the values and nothing else
    cfg, error, _unread = load_at_start(path)
    if error:
        print(as_line(error), file=sys.stderr)
    for key in argv:
        print(as_line(READABLE[key](cfg)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
