"""Whether Dawn's data is where dawn-core finds it.

The installer can put Dawn's data on a disk of its own (`--data-device`, `--data-image-mb`), mounted over the data
directory by a line in /etc/fstab with `nofail`: a disk missing at boot (or slower than its 30 s) does not stop the
Pi. What is in the directory then is the copy on the SD card from the day the data moved off it. dawn-core does not
open the database in it: its alarms are as old as that day (an alarm deleted since would ring), and what was changed
in it would be hidden, without a word, once the disk is mounted again. It runs without its data instead, on an empty
in-memory database (the face rings the next alarm it remembers, as for an unreadable database), and says why.
It looks once, at start: the installer, or the next boot, mounts the disk and starts it again; taking the line out
of /etc/fstab puts Dawn back on the SD card.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

FSTAB = Path("/etc/fstab")
MOUNTINFO = Path("/proc/self/mountinfo")
_OCTAL = re.compile(r"\\([0-7]{3})")  # fstab and mountinfo write a space as \040, a tab as \011, a backslash as \134
# Fields are split where the kernel (mountinfo: at single spaces, lines at newlines) and libmount (fstab: at spaces and
# tabs) split them, and nowhere else: str.split() also splits at characters the kernel writes as they are (\x1c-\x1f,
# \v, \f, \r, U+0085, U+00A0, U+2028), with which a mount anyone may make (FUSE) could read as one at the data
# directory (security review, round O)
_FSTAB_FIELDS = re.compile(r"[ \t]+")


def _unescape(s: str) -> str:
    return _OCTAL.sub(lambda m: chr(int(m.group(1), 8)), s)


def _place(s: str) -> str:
    """A mount point as /etc/fstab names it, compared as systemd's fstab generator reads it: repeated slashes, a "."
    between two, and a slash at the end do not count ("..", which systemd resolves on the disk, is left as it is). The
    installer reads the line so too (deploy/install-lib.sh, FSTAB_PLACE): the two must agree on whether there is one."""
    s = re.sub(r"/+", "/", s)
    while "/./" in s:
        s = s.replace("/./", "/")
    if s.endswith("/."):
        s = s[:-2] or "/"
    return s.rstrip("/") or s


def fstab_source(path: str | Path, fstab: Path | None = None) -> str | None:
    """What /etc/fstab mounts at `path` (the first field of its line, as written), or None: no line, or no file."""
    try:
        lines = (fstab or FSTAB).read_text(errors="replace").split("\n")
    except OSError:
        return None
    want = _place(str(path))
    for raw in lines:
        fields = _FSTAB_FIELDS.split(raw.strip(" \t"))
        if len(fields) < 2 or fields[0].startswith("#"):
            continue
        if _place(_unescape(fields[1])) == want:
            return _unescape(fields[0])
    return None


def is_mounted(path: str | Path, mountinfo: Path | None = None) -> bool:
    """Something is mounted at `path`: a bind mount of a directory of the same filesystem too, which a comparison of
    device numbers (os.path.ismount) misses. Without /proc, os.path.ismount is all there is."""
    real = os.path.realpath(path)
    try:
        lines = (mountinfo or MOUNTINFO).read_text(errors="replace").split("\n")
    except OSError:
        return os.path.ismount(real)
    for line in lines:
        fields = line.split(" ")
        if len(fields) > 4 and _unescape(fields[4]) == real:
            return True
    return False


def data_away(path: str | Path, fstab: Path | None = None, mountinfo: Path | None = None) -> str | None:
    """Why the data directory `path` does not hold Dawn's data, or None when it does: /etc/fstab mounts a disk there,
    and nothing is mounted. Looked at when dawn-core starts, and said on the face and in Diagnostics, so short."""
    src = fstab_source(path, fstab)
    if src is None or is_mounted(path, mountinfo):
        return None
    return f"its data disk, {src}, was not mounted at {path} when dawn-core started, and the old copy on the SD card under it is not opened"
