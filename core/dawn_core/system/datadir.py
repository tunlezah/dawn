"""Whether Dawn's data is where dawn-core finds it.

The installer can put Dawn's data on a disk of its own (`--data-device`, `--data-image-mb`), mounted over the data
directory by a line in /etc/fstab with `nofail`: a disk missing at boot (or slower than its 30 s, or failing its check
at boot) does not stop the Pi. What is in the directory then is the copy on the SD card, as Dawn last left it there
(the day the data moved off it, or a run on the card since). dawn-core works on a copy of the database in it, with its
write-ahead log, made in memory (db/engine.py): its alarms ring as they were then (one deleted on the disk since can
ring, and can be switched off; one added there since does not),
what is changed lasts until the disk is back or the Pi restarts, and nothing on the SD card is written (what was
changed there would be hidden, without a word, once the disk is mounted again). Without such a copy, it runs on an
empty in-memory database. Either way the face also rings the next alarm it remembers, and the face, the web app and
Diagnostics say why.
It looks once, at start: the installer, or the next boot, mounts the disk and starts it again; taking the line out
of /etc/fstab puts Dawn back on the SD card, written.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

FSTAB = Path("/etc/fstab")
MOUNTINFO = Path("/proc/self/mountinfo")
# fstab and mountinfo write a space as \040, a tab as \011, a newline as \012, a backslash as \134: those four only are
# read, as systemd's fstab generator reads them, which makes the mount boot does: a line for /var/lib/\144awn is no
# line for /var/lib/dawn at boot (the sceptic, round O). (mount(8) itself reads any \ooo: security review, round Q.)
_OCTAL = re.compile(r"\\(040|011|012|134)")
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


_BY = {"UUID": "by-uuid", "LABEL": "by-label", "PARTUUID": "by-partuuid", "PARTLABEL": "by-partlabel"}
_UDEV_KEEP = set("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz#+-.:=@_")


def _udev_name(value: str) -> str:
    """A label or id as udev names its link in /dev/disk/by-*: anything but [0-9A-Za-z#+-.:=@_] and UTF-8 as \\xNN."""
    return "".join(c if c in _UDEV_KEEP or ord(c) > 127 else f"\\x{ord(c):02x}" for c in value)


def _is_block(path: str) -> bool:
    try:
        return stat.S_ISBLK(os.stat(path).st_mode)
    except OSError:
        return False


def disk_connected(src: str, is_block=None) -> str | None:
    """The path of the disk an fstab line's first field names (UUID=, LABEL=, PARTUUID=, PARTLABEL=: udev's links in
    /dev/disk; or /dev/...), when it is connected now; None when it is not, or the line names no disk (an image)."""
    is_block = is_block or _is_block  # (looked up when called: Diagnostics' own call, as a test stands one in)
    key, sep, value = src.partition("=")
    if sep and key in _BY:
        names = [_udev_name(value)] + ([value.lower()] if key == "UUID" and value.lower() != value else [])
        paths = [f"/dev/disk/{_BY[key]}/{n}" for n in names]
    elif src.startswith("/dev/"):
        paths = [src]
    else:
        return None
    return next((p for p in paths if is_block(p)), None)


def data_away(path: str | Path, fstab: Path | None = None, mountinfo: Path | None = None) -> str | None:
    """Why the data directory `path` does not hold Dawn's data, or None when it does: /etc/fstab mounts a disk there,
    and nothing is mounted. Looked at when dawn-core starts, and said on the face and in Diagnostics (with what is made
    of the copy on the SD card: db/engine.py), so short."""
    src = fstab_source(path, fstab)
    if src is None or is_mounted(path, mountinfo):
        return None
    return f"its data disk, {src}, was not mounted at {path} when dawn-core started"
