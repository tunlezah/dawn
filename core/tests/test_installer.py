"""The installer: deploy/install.sh's helpers (deploy/install-lib.sh), run one at a time with bash on files in a
temporary directory; the settings reader it asks (dawn_core.config.get); and what can be checked of install.sh and
the files it installs without being root on a Pi. The updater's rollback of system files is in test_update.py."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from dawn_core.api import router_system
from dawn_core.config import get as config_get
from dawn_core.system import hw, sysinfo

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
LIB = DEPLOY / "install-lib.sh"
INSTALL = DEPLOY / "install.sh"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def lib(*call: str, stdin: str | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run one function of install-lib.sh under the shell options install.sh runs with."""
    return subprocess.run(["bash", "-c", 'set -Eeuo pipefail; . "$0"; "$@"', str(LIB), *call],
                          input=stdin, capture_output=True, text=True, timeout=30, env={**os.environ, **(env or {})})


def out(*call: str, **kw) -> str:
    r = lib(*call, **kw)
    assert r.returncode == 0, r.stderr
    return r.stdout


# ---- flags and plain values --------------------------------------------------------
@pytest.mark.parametrize(("given", "want"), [("shim", "hifiberry"), ("amp-shim", "hifiberry"), ("hifiberry", "hifiberry"), ("jack", "headphones"),
                                             ("headphones", "headphones"), ("usb", "usb"), ("hdmi", "hdmi"), ("auto", "auto")])
def test_audio_names(given: str, want: str) -> None:
    assert out("norm_audio", given).strip() == want


@pytest.mark.parametrize("bad", ["", "speaker", "usb; rm -rf /", "--update", "USB"])
def test_an_unknown_audio_output_is_refused(bad: str) -> None:
    r = lib("norm_audio", bad)
    assert r.returncode == 1 and r.stdout == ""


def test_panels_and_ports() -> None:
    for ok in ("auto", "waveshare_dsi", "hyperpixel4", "hdmi", "none"):
        assert lib("valid_panel", ok).returncode == 0
    for bad in ("", "tv", "hdmi2", "none; reboot"):
        assert lib("valid_panel", bad).returncode == 1
    for ok in ("1", "80", "8080", "65535", "08080"):  # a leading zero is not octal
        assert lib("valid_port", ok).returncode == 0, ok
    for bad in ("", "0", "65536", "99999", "123456", "80a", "-1", "8080 ", "$(id)"):
        assert lib("valid_port", bad).returncode == 1, bad


def test_version_compare_and_touch_matrix() -> None:
    assert lib("version_ge", "4.6.1", "4.6").returncode == 0 and lib("version_ge", "4.6", "4.6").returncode == 0
    assert lib("version_ge", "4.10", "4.6").returncode == 0 and lib("version_ge", "4.5", "4.6").returncode == 1
    assert lib("version_ge", "0", "4.6").returncode == 1
    assert out("touch_matrix", "90").strip() == "0 -1 1 1 0 0" and out("touch_matrix", "0") == "" and out("touch_matrix", "45") == ""


# ---- apt ---------------------------------------------------------------------------
POLICY = """\
rsync:
  Installed: (none)
  Candidate: 3.2.7-1+deb12u2
  Version table:
     3.2.7-1+deb12u2 500
        500 http://deb.debian.org/debian bookworm/main arm64 Packages
libgcrypt-dev:
  Installed: (none)
  Candidate: (none)
  Version table:
mpv:
  Installed: 0.35.1-4
  Candidate: 0.35.1-4
  Version table:
 *** 0.35.1-4 500
        500 http://deb.debian.org/debian bookworm/main arm64 Packages
        100 /var/lib/dpkg/status
"""


def test_only_packages_apt_can_install_are_asked_for() -> None:
    """Bookworm has no systemd-dev: apt does not list it at all, and one unknown name used to fail the whole install
    command. A virtual package has no candidate either."""
    assert out("apt_installable", stdin=POLICY).split() == ["rsync", "mpv"]
    assert out("apt_installable", stdin="") == ""


def pkgs_of_install_sh() -> list[str]:
    block = re.search(r"^PKGS=\(\n(.*?)^\)", INSTALL.read_text(), re.S | re.M)
    assert block
    names = [w for line in block.group(1).splitlines() if not line.strip().startswith("#") for w in line.split()]
    return [*names, "nodejs", "npm", "chromium", "chromium-browser"]


def test_every_package_says_what_stops_working_without_it() -> None:
    """A package apt cannot install is not silently skipped: the run names what will not work (or stops, for the ones
    Dawn cannot run without). A package added to install.sh without a line in pkg_note would get the catch-all."""
    names = pkgs_of_install_sh()
    assert len(names) > 50 and "systemd-dev" in names and "libgcrypt20-dev" in names and "dnsmasq-base" in names
    for name in names:
        note = out("pkg_note", name).strip()
        assert note != "something Dawn uses is missing", name
        if name == "systemd-dev":
            assert note == ""  # Bookworm has none, and needs none
    for core in ("python3", "python3-venv", "mpv", "pipewire", "wireplumber", "chrony", "git", "curl", "rsync"):
        assert out("pkg_note", core).strip() == "CORE"
    assert "GPIO" in out("pkg_note", "liblgpio-dev") and "builds" in out("pkg_note", "libfaad-dev")
    assert "hotspot" in out("pkg_note", "dnsmasq-base")


# ---- the data partition --------------------------------------------------------------
@pytest.mark.parametrize(("fstype", "pttype", "mounted", "children", "allow", "want"), [
    ("ext4", "", "", "0", "0", "use"),                  # Dawn's own, or prepared by hand: never formatted
    ("ext4", "", "", "0", "1", "use"),                  # ...not even when formatting is allowed
    ("", "", "", "0", "0", "format"),                   # nothing on it
    ("vfat", "", "", "0", "0", "refuse"),               # somebody's files
    ("ext2", "", "", "0", "0", "refuse"),
    ("swap", "", "", "0", "0", "refuse"),
    ("crypto_LUKS", "", "", "0", "0", "refuse"),
    ("vfat", "", "", "0", "1", "format"),               # ...unless --format-data-device
    ("ext4", "", "/", "0", "1", "refuse"),              # the running system
    ("", "", "/mnt/usb", "0", "1", "refuse"),
    ("", "dos", "", "2", "1", "refuse"),                # a whole disk with partitions
    ("", "gpt", "", "0", "1", "refuse"),
    ("", "", "", "1", "1", "refuse"),
])
def test_what_is_done_to_the_data_device(fstype: str, pttype: str, mounted: str, children: str, allow: str, want: str) -> None:
    """`--data-device` used to run mkfs on anything that was not ext4, without a question: a USB stick with files on
    it, the wrong partition. Now only an empty one is formatted unless --format-data-device says so."""
    r = lib("data_device_plan", fstype, pttype, mounted, children, allow)
    assert r.stdout.split(":")[0].strip() == want
    assert (r.returncode == 0) == (want != "refuse")
    if want == "refuse" and fstype not in ("", "ext4") and not mounted:
        assert fstype in r.stdout and "--format-data-device" in r.stdout


def test_fstab_line_for_a_mount_point(tmp_path: Path) -> None:
    fstab = tmp_path / "fstab"
    fstab.write_text("# /dev/sda1 /var/lib/dawn ext4 defaults 0 2\nproc /proc proc defaults 0 0\nUUID=ab-cd\t/var/lib/dawn\text4\tdefaults,noatime 0 2\n"
                     "/dev/sdb1 /var/lib/dawn-old ext4 defaults 0 2\n")
    assert out("fstab_line_for", str(fstab), "/var/lib/dawn").strip() == "UUID=ab-cd\t/var/lib/dawn\text4\tdefaults,noatime 0 2"
    assert out("fstab_line_for", str(fstab), "/mnt") == "" and out("fstab_line_for", str(tmp_path / "none"), "/mnt") == ""
    # as systemd and mount read it: repeated slashes and one at the end do not count (a line written by hand)
    fstab.write_text("proc /proc proc defaults 0 0\nUUID=ab-cd //var//lib/dawn// ext4 defaults 0 2\n/dev/sdb1 /var/lib/dawn-old/ ext4 defaults 0 2\n")
    assert out("fstab_line_for", str(fstab), "/var/lib/dawn") == "UUID=ab-cd //var//lib/dawn// ext4 defaults 0 2\n"
    assert out("fstab_line_for", str(fstab), "/var/lib/dawn-old") == "/dev/sdb1 /var/lib/dawn-old/ ext4 defaults 0 2\n"
    for other in ("/var/lib", "/var/lib/dawn/logos", "/var/lib/daw", "/"):
        assert out("fstab_line_for", str(fstab), other) == "", other


FSTAB_GENERATOR = Path("/usr/lib/systemd/system-generators/systemd-fstab-generator")
DAWNS_PLACE = ["/var/lib/dawn", "/var/lib/dawn/", "//var//lib//dawn//", "/var/lib/dawn///", "/var/lib/./dawn", "/var/lib/dawn/.", "/./var/lib/dawn",
               "/var/lib/././dawn/./"]


@pytest.mark.parametrize("place", [*DAWNS_PLACE, "/var/lib/dawn-old", "/var/lib", "/var/lib/dawn/logos", "/var/lib/dawnx", "/var/lib/.dawn",
                                   "/var/lib/dawn.", "var/lib/dawn", "/var/lib/\\144awn"])
def test_the_installer_and_dawn_core_agree_on_the_line_for_dawns_data(tmp_path: Path, place: str) -> None:
    """The installer (fstab_line_for) and dawn-core (system/datadir.py, which does not open the SD card's copy while
    a line names a disk there) read /etc/fstab each on its own: were one to see a line where the other sees none,
    dawn-core would run without its data while the installer, finding no line, never mounted the disk, or the other
    way round. The same line is the same to both, however its mount point is written, and to systemd, which mounts
    it at boot: where its fstab generator is (a Pi), it is asked as well."""
    from dawn_core.system.datadir import fstab_source
    fstab = tmp_path / "fstab"
    fstab.write_text(f"proc /proc proc defaults 0 0\n# UUID=dead /var/lib/dawn ext4 defaults 0 2\nUUID=ab-cd {place} ext4 defaults,nofail 0 2\n")
    installer = out("fstab_line_for", str(fstab), "/var/lib/dawn") != ""
    core = fstab_source("/var/lib/dawn", fstab) is not None
    assert installer == core, (place, installer, core)
    assert installer is (place in DAWNS_PLACE), place
    if FSTAB_GENERATOR.is_file() and os.access(FSTAB_GENERATOR, os.X_OK):
        units = [tmp_path / d for d in ("normal", "early", "late")]
        for d in units:
            d.mkdir()
        subprocess.run([str(FSTAB_GENERATOR), *map(str, units)], capture_output=True, timeout=30,
                       env={**os.environ, "SYSTEMD_FSTAB": str(fstab), "SYSTEMD_PROC_CMDLINE": "", "SYSTEMD_LOG_LEVEL": "emerg"})
        assert (units[0] / "var-lib-dawn.mount").exists() is installer, (place, installer)


@pytest.mark.parametrize(("sep", "is_line"), [(" ", True), ("\t", True), ("\v", False), ("\f", False), ("\r", False), ("\x1c", False), ("\x1f", False),
                                             ("\x85", False), ("\xa0", False), ("\u2028", False)])
def test_the_installer_dawn_core_and_systemd_split_a_line_alike(tmp_path: Path, sep: str, is_line: bool) -> None:
    """libmount (systemd's generator, mount) and awk split an fstab line at spaces and tabs only; dawn-core's
    str.split() split at these others too, and saw a line for its data directory where neither of them did
    (security review, round O)."""
    from dawn_core.system.datadir import fstab_source
    fstab = tmp_path / "fstab"
    fstab.write_text(f"proc /proc proc defaults 0 0\nUUID=ab-cd{sep}/var/lib/dawn ext4 defaults,nofail 0 2\n")
    assert (out("fstab_line_for", str(fstab), "/var/lib/dawn") != "") is is_line
    assert (fstab_source("/var/lib/dawn", fstab) is not None) is is_line
    if FSTAB_GENERATOR.is_file() and os.access(FSTAB_GENERATOR, os.X_OK):
        units = [tmp_path / d for d in ("normal", "early", "late")]
        for d in units:
            d.mkdir()
        subprocess.run([str(FSTAB_GENERATOR), *map(str, units)], capture_output=True, timeout=30,
                       env={**os.environ, "SYSTEMD_FSTAB": str(fstab), "SYSTEMD_PROC_CMDLINE": "", "SYSTEMD_LOG_LEVEL": "emerg"})
        assert (units[0] / "var-lib-dawn.mount").exists() is is_line


def test_a_line_for_a_mount_point_takes_the_place_of_the_one_there(tmp_path: Path) -> None:
    fstab = tmp_path / "fstab"
    before = ("# /dev/sda1 /var/lib/dawn ext4 defaults 0 2\nproc /proc proc defaults 0 0\n/dev/sda1\t/var/lib/dawn\text4\tdefaults 0 2\n"
              "/dev/sdb1 /var/lib/dawn-old ext4 defaults 0 2\n/dev/sdc1 /var/lib/dawn ext4 defaults 0 2\n")
    fstab.write_text(before)
    new = "UUID=12-34 /var/lib/dawn ext4 defaults,nofail 0 2"
    assert out("fstab_with_line_for", str(fstab), "/var/lib/dawn", new) == before.replace("/dev/sda1\t/var/lib/dawn\text4\tdefaults 0 2", new)
    assert fstab.read_text() == before  # the file itself is not touched
    # none there: the line is added, after a last line without its newline too
    fstab.write_text("proc /proc proc defaults 0 0")
    assert out("fstab_with_line_for", str(fstab), "/var/lib/dawn", new) == f"proc /proc proc defaults 0 0\n{new}\n"
    # a line given with characters awk would take for escapes is written as it is
    odd = r"/dev/disk/by-label/a\x20b /var/lib/dawn ext4 defaults 0 2"
    assert out("fstab_with_line_for", str(fstab), "/var/lib/dawn", odd).splitlines()[-1] == odd
    # one written by hand as /var/lib/dawn/ is the line for /var/lib/dawn: replaced, not followed by a second
    fstab.write_text("proc /proc proc defaults 0 0\n/dev/sda1 /var/lib/dawn/ ext4 defaults 0 2\n")
    assert out("fstab_with_line_for", str(fstab), "/var/lib/dawn", new) == f"proc /proc proc defaults 0 0\n{new}\n"


SQLITE = b"SQLite format 3\x00" + bytes(84)


@pytest.mark.parametrize(("names", "dawns"), [
    (["dawn.db", "dawn.db-wal", "dawn.db-shm", "media/", "logos/", "run/", "weather.json", "update.env", "update-result.json",
      ".update-result.k3j2ab_9", "dab.env", "heat-poweroff.json", "heat-restart.json", "gps-timepulse.json", "gps-timepulse.tmp",
      "sdr-lib-warning", "apt-pkgs.sha256", "lost+found/", ".dawn-copy-complete"], True),  # what Dawn keeps, all of it
    (["dawn.db", "media/", "logos/", "lost+found/"], True),
    (["dawn.db", ".dawn-copy-unfinished"], True),  # (whether a copy is put to use is the mark's business, not this)
    # The sceptical review: without Dawn's database nothing is Dawn's data, however Dawn's the names look
    ([], False),
    (["lost+found/"], False),
    (["media/"], False),  # a USB stick with a folder called media
    (["media/", "logos/", "sdr-lib-warning", "apt-pkgs.sha256", "lost+found/", ".dawn-copy-unfinished"], False),
    (["dawn.db=empty"], False),  # an empty file is no database of anything
    (["dawn.db", "media/", "photos/"], False),  # Dawn's database, and somebody else's photos: not taken (all would be dawn's)
    (["dawn.db", "notes.txt"], False),
    (["photos/"], False),
    (["media/", "holiday.jpg"], False),
    (["dawn.db/"], False),  # a directory of that name is not the database
    (["dawn.db=text"], False),  # nor is a file that is not an SQLite database
    (["dawn.db=fifo"], False),  # nor a pipe (and asking does not wait on it)
    (["dawn.db->/etc/hostname"], False),  # nor a link, whatever it points to
    (["dawn.db->dawn.db-wal", "dawn.db-wal"], False),
    ([".hidden"], False),
    # The security review: a name of Dawn's is Dawn's only as what Dawn makes there, a file or a directory, and only the
    # very names (the copy's two marks, dawn-update's 8-character temporary name)
    (["dawn.db", "dawn.db-wal/"], False),
    (["dawn.db", "media"], False),
    (["dawn.db", "media->/home"], False),
    (["dawn.db", ".dawn-copy-whole-home/"], False),
    (["dawn.db", ".dawn-copy-complete/"], False),
    (["dawn.db", ".update-result.x/"], False),
    (["dawn.db", ".update-result.short"], False),
])
def test_what_counts_as_dawns_data_on_a_device(tmp_path: Path, names: list[str], dawns: bool) -> None:
    """A filesystem that holds files is used as Dawn's data as it is only when it holds Dawn's data and nothing else: once
    it is mounted at /var/lib/dawn, everything on it is handed to the dawn user, and dawn-core opens its dawn.db."""
    for name in names:
        if "->" in name:
            link, target = name.split("->")
            (tmp_path / link).symlink_to(target)
        elif name.endswith("/"):
            (tmp_path / name.rstrip("/")).mkdir()
        elif name == "dawn.db=empty":
            (tmp_path / "dawn.db").write_bytes(b"")
        elif name == "dawn.db=text":
            (tmp_path / "dawn.db").write_text("SQLite format 2, honestly\n")
        elif name == "dawn.db=fifo":
            os.mkfifo(tmp_path / "dawn.db")
        elif name.startswith("dawn.db"):
            (tmp_path / name).write_bytes(SQLITE)
        else:
            (tmp_path / name).write_text("x")
    assert (lib("holds_dawns_data", str(tmp_path)).returncode == 0) is dawns


def test_what_is_not_dawns_data_is_named(tmp_path: Path) -> None:
    for name in ("dawn.db", "a", "b", "c", "d", "e", "f"):
        (tmp_path / name).write_bytes(SQLITE)
    (tmp_path / "evil\x1b[2Jname").write_text("x")  # shown, but not as a terminal control sequence
    strangers = out("dawns_data_strangers", str(tmp_path)).splitlines()
    assert len(strangers) == 5 and "dawn.db" not in strangers and all(n in "abcdef" or n == "evil?[2Jname" for n in strangers)
    # a name of nothing but spaces, or newlines, is a line that is not empty: never taken for no name at all
    for odd, shown in ((" ", " "), ("\n", "?"), ("\n\n", "??"), ("two\nlines", "two?lines")):
        alone = tmp_path / "alone"
        alone.mkdir()
        (alone / "dawn.db").write_bytes(SQLITE)
        (alone / odd).write_text("x")
        assert out("dawns_data_strangers", str(alone)).split("\n")[:-1] == [shown], repr(odd)
        assert lib("holds_dawns_data", str(alone)).returncode != 0, repr(odd)
        shutil.rmtree(alone)
    # a top that cannot be read is never taken for one that holds nothing else
    assert out("dawns_data_strangers", str(tmp_path / "missing")).strip() == "(what is there cannot be read)"
    assert lib("holds_dawns_data", str(tmp_path / "missing")).returncode != 0


@pytest.mark.parametrize(("names", "empty", "why"), [
    ([], True, "no dawn.db, Dawn's database"),
    (["lost+found/", ".dawn-copy-unfinished", ".dawn-copy-complete"], True, "no dawn.db, Dawn's database"),
    (["media/", "logos/"], True, "no dawn.db, Dawn's database"),  # empty directories: nothing to keep
    (["media/song.mp3"], False, "no dawn.db, Dawn's database"),
    (["dawn.db=text"], False, "a dawn.db that is not Dawn's database (not an SQLite file, or a link)"),
    (["dawn.db->/etc/hostname"], False, "files that are not Dawn's data (dawn.db)"),  # a link of that name is none of Dawn's
    (["dawn.db", "media/"], False, ""),
    (["dawn.db", "tax-2025.pdf", "shared/"], False, "files that are not Dawn's data (shared, tax-2025.pdf)"),
    (["photos/"], True, "files that are not Dawn's data (photos)"),  # empty, yet somebody's: refused before it counts
])
def test_why_a_filesystem_is_not_dawns_data_and_whether_it_holds_anything(tmp_path: Path, names: list[str], empty: bool, why: str) -> None:
    """What the installer says of a disk that is not Dawn's data, and whether there is anything on it to keep (an empty
    one is what Dawn's data may be copied onto, and is handed to the dawn user)."""
    for name in names:
        if "->" in name:
            link, target = name.split("->")
            (tmp_path / link).symlink_to(target)
        elif name.endswith("/"):
            (tmp_path / name.rstrip("/")).mkdir()
        elif "/" in name:
            (tmp_path / name).parent.mkdir()
            (tmp_path / name).write_text("x")
        elif name == "dawn.db=text":
            (tmp_path / "dawn.db").write_text("not a database\n")
        elif name == "dawn.db":
            (tmp_path / name).write_bytes(SQLITE)
        else:
            (tmp_path / name).write_text("x")
    assert (lib("data_is_empty", str(tmp_path)).returncode == 0) is empty
    said = out("not_dawns_data", str(tmp_path)).strip()
    assert said == why or (why.startswith("files that are not") and said.startswith("files that are not")
                           and sorted(said[said.index("(") + 1:-1].split(", ")) == sorted(why[why.index("(") + 1:-1].split(", "))), said
    assert (lib("holds_dawns_data", str(tmp_path)).returncode == 0) is (why == "")
    # a top that cannot be read holds something, as far as anyone can tell
    assert lib("data_is_empty", str(tmp_path / "missing")).returncode != 0


@pytest.mark.parametrize(("case", "want"), [
    ("root's", True), ("a link to root's", True), ("a directory", False), ("missing", False),
    ("root's, in a directory of root's", True), ("writable by others", False), ("in a directory others write", False),
    ("in a directory with the sticky bit", True), ("somebody else's", False),
])
def test_root_looks_only_at_an_image_that_only_root_can_change(tmp_path: Path, case: str, want: bool) -> None:
    """The security review: an image that /etc/fstab names is mounted by root, to be looked at and then at
    /var/lib/dawn. One the dawn user, or anyone else, could have written, or put in its place, could be made to break
    the kernel's ext4. root_only_path: the file and every directory above it are root's, and writable by nobody else
    (but for a directory with the sticky bit, where nobody else can rename or remove root's names)."""
    if case == "root's":
        path = Path("/etc/passwd")
    elif case == "a link to root's":
        path = tmp_path / "img"
        path.symlink_to("/etc/passwd")  # what is mounted is what it points to, resolved first
    elif case == "a directory":
        path = tmp_path
    elif case == "missing":
        path = tmp_path / "nothing"
    else:
        if os.geteuid() != 0:
            pytest.skip("files of root's own: as root only")
        d = tmp_path / "images"
        d.mkdir()
        d.chmod(0o755)
        path = d / "data.img"
        path.write_bytes(b"x")
        path.chmod(0o644)
        if case == "writable by others":
            path.chmod(0o666)
        elif case == "in a directory others write":
            d.chmod(0o777)
        elif case == "in a directory with the sticky bit":
            d.chmod(0o1777)
        elif case == "somebody else's":
            os.chown(path, 65534, 65534)
    assert (lib("root_only_path", str(path)).returncode == 0) is want


def test_what_kind_a_data_device_is_and_which_disks_share_its_uuid(tmp_path: Path) -> None:
    """data_kind tells a disk from an image (bring_up_fstab_data looks at an image only when it is root's alone);
    spec_others names the other disks that carry the same UUID or label, which boot could mount in its place."""
    (tmp_path / "data.img").write_bytes(b"x")
    assert out("data_kind", str(tmp_path / "data.img")).strip() == "image"
    assert out("data_kind", "/dev/null").strip() == ""  # a character device
    assert out("data_kind", str(tmp_path)).strip() == ""
    block = next((str(p) for p in sorted(Path("/dev").glob("loop[0-9]*")) if p.is_block_device()), None)
    if block:
        assert out("data_kind", block).strip() == "disk"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "blkid").write_text('#!/bin/sh\necho "$*" >>"$BLKID_LOG"\nprintf "%s\\n" $BLKID_FINDS\n')
    (bin_dir / "blkid").chmod(0o755)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "BLKID_LOG": str(tmp_path / "blkid.log")}
    assert out("spec_others", "UUID=ab-12", "/dev/sda1", env={**env, "BLKID_FINDS": "/dev/sda1 /dev/sdb1"}).split() == ["/dev/sdb1"]
    assert out("spec_others", "LABEL=dawn-data", "/dev/sda1", env={**env, "BLKID_FINDS": "/dev/sda1"}).split() == []
    # every disk probed afresh (-c /dev/null): a cache could have missed one plugged in since
    assert (tmp_path / "blkid.log").read_text().splitlines() == ["-c /dev/null -o device -t UUID=ab-12", "-c /dev/null -o device -t LABEL=dawn-data"]


def test_a_uuid_on_two_disks_is_never_put_in_fstab() -> None:
    """--data-device on a disk whose UUID another disk carries as well (a copy made with dd): boot would mount whichever
    it found first. Refused once the UUID is known, before Dawn is stopped or anything is copied."""
    text = INSTALL.read_text()
    body = function_body(text, "data_device")
    # the sceptic's third review: a disk used as it is was looked for by the UUID in /etc/fstab (findfs) before the UUID
    # was found on two disks, and findfs could find the other one: the run stopped on a line "that is not this
    # filesystem". The UUID on two disks is said first now, and once more after a format.
    first = 'if [ -n "$uuid" ]; then uuid_alone "$uuid" "$real"; fi'
    assert body.index('uuid="$(blk UUID "$real")" || true') < body.index(first) < body.index('if [ -z "$from" ] && [ -n "$line" ]; then') \
        < body.index('[ -n "$uuid" ] || die') < body.index('  uuid_alone "$uuid" "$real"\n') < body.index('copy_data_onto "$real"')
    alone = function_body(text, "uuid_alone")
    assert 'die "the filesystem on $DATA_DEVICE has the same UUID ($1) as $others' in alone
    # the advice is for the device given, which is not mounted (the other one may be: the SD card's root, cloned)
    assert '"give $DATA_DEVICE a UUID of its own (it is not mounted): $(new_uuid_cmd "$DATA_DEVICE"), and run this again' in alone
    # every advice for a UUID of its own is new_uuid_cmd's (test_the_advice_for_a_uuid_of_its_own_...); e2fsck is
    # otherwise only boot's own check (boot_check) and the advice to mend what that finds
    # (6: bring-up's duplicate, uuid_alone's two (another disk; Dawn's own image in use: security review, round U), the
    # no-UUID refusal, and data_spec_alone's two, for a UUID= line and for a label or a partition's id)
    assert "tune2fs" not in text and "e2fsck -f -p" not in text and text.count("new_uuid_cmd") == 6
    assert {m.group(0) for m in re.finditer(r"e2fsck -\w+", text)} == {"e2fsck -p", "e2fsck -f"}
    assert "<it>" not in body


def test_no_unit_hands_dawns_data_to_dawn_or_needs_it_to_start() -> None:
    """The security review: dawn-core.service had StateDirectory=dawn. At every start, systemd gave the dawn user,
    recursively, all that was at /var/lib/dawn whenever its top was not dawn's: a disk the installer had left as it is,
    mounted at boot by a line that names /dev/sdX, became dawn's all the same. It also made dawn-core require that mount
    (Requires= and After=, as RequiresMountsFor= does): a data partition missing at boot kept Dawn from starting at all,
    and starting dawn-core mounted a disk the installer had refused to. Dawn's units wait for the mount at boot, no
    more."""
    for unit in sorted((DEPLOY / "systemd").glob("*.service")):
        lines = [ln.strip() for ln in unit.read_text().splitlines() if ln.strip() and not ln.strip().startswith(("#", ";"))]
        keys = [(ln.split("=", 1)[0], ln.split("=", 1)[-1]) for ln in lines]
        assert not [k for k, _ in keys if k in ("StateDirectory", "RequiresMountsFor", "WantsMountsFor")], unit.name
        assert not [k for k, v in keys if k in ("Requires", "BindsTo", "Requisite", "Wants", "PartOf") and "var-lib-dawn.mount" in v], unit.name
        assert not [v for k, v in keys if k == "WorkingDirectory" and v.startswith("/var/lib/dawn")], unit.name
    for name in ("dawn-core", "dawn-dab"):  # dawn-dab reads dab.env from Dawn's data
        text = (DEPLOY / f"systemd/{name}.service").read_text()
        assert "var-lib-dawn.mount" in " ".join(ln[len("After="):] for ln in text.splitlines() if ln.startswith("After=")).split(), name


def data_dir_names_in_the_code() -> set[str]:
    """Every name dawn-core, dawn-timed, dawn-update and the installer make at the top of the data directory, from the
    code itself: `data_dir / "name"`, `data_dir / CONSTANT` (and CONSTANT = "name" in that file), "/var/lib/dawn/name",
    and "$DATA_MP/name" (the installer)."""
    names: set[str] = set()
    for path in [*(ROOT / "core/dawn_core").rglob("*.py"), *(ROOT / "dawn-timed/dawn_timed").rglob("*.py"), *DEPLOY.rglob("*")]:
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        text = path.read_text(errors="replace")
        names |= set(re.findall(r'data_dir\s*/\s*"([^"/]+)"', text))
        for const in re.findall(r"data_dir\s*/\s*([A-Z_]+)\b", text):
            names |= set(re.findall(rf'^{const}\s*=\s*"([^"/]+)"', text, re.M))
        names |= set(re.findall(r"/var/lib/dawn/([A-Za-z0-9_.+-]+)", text))
        names |= set(re.findall(r'\$DATA_MP/([A-Za-z0-9_.+-]+)', text))
    return {n.rstrip(".") for n in names if not n.startswith("$")}  # (a path at the end of a sentence)


def dawns_data_lists() -> tuple[list[str], list[str]]:
    """DAWNS_DATA_FILES and DAWNS_DATA_DIRS, as install-lib.sh has them."""
    def array(name: str) -> list[str]:
        return re.findall(r'\[\d+\]="([^"]*)"', out("declare", "-p", name))
    return array("DAWNS_DATA_FILES"), array("DAWNS_DATA_DIRS")


def test_every_name_dawn_keeps_in_its_data_directory_counts_as_dawns_data(tmp_path: Path) -> None:
    """The installer refuses a disk that holds anything but Dawn's data, so a name the code starts keeping at the top
    of /var/lib/dawn must be added to DAWNS_DATA_FILES or DAWNS_DATA_DIRS (install-lib.sh) as well: or every later run
    would refuse Dawn's own data disk."""
    files, dirs = dawns_data_lists()
    names = data_dir_names_in_the_code()
    assert {"dawn.db", "media", "logos", "update.env", "update-result.json", "dab.env", "weather.json", "heat-poweroff.json",
            "gps-timepulse.json", "run", "sdr-lib-warning", "apt-pkgs.sha256"} <= names  # the scan finds them
    assert {"media", "logos", "run"} <= set(dirs)  # what the code makes as directories (mkdir) there
    for name in names:
        if name in dirs:
            (tmp_path / name).mkdir()
        else:
            assert any(fnmatch.fnmatchcase(name, pattern) for pattern in files), f"{name} is not in DAWNS_DATA_FILES"
            (tmp_path / name).write_text("x")
    (tmp_path / "gps-timepulse.tmp").write_text("x")  # the atomic write of gps-timepulse.json (with_suffix(".tmp"))
    fd, made = tempfile.mkstemp(prefix=".update-result.", dir=tmp_path)  # what dawn-update's write_result makes
    os.close(fd)
    assert len(Path(made).name) == len(".update-result.") + 8
    assert out("dawns_data_strangers", str(tmp_path)) == ""
    timepulse = (ROOT / "core/dawn_core/timesync/timepulse.py").read_text()
    assert 'with_suffix(".tmp")' in timepulse and 'ORIGINAL_FILE = "gps-timepulse.json"' in timepulse
    assert 'tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".update-result.")' in (DEPLOY / "bin/dawn-update").read_text()


@pytest.mark.parametrize(("line", "missing"), [
    ("UUID=1 /var/lib/dawn ext4 defaults,noatime,nosuid,nodev,data=journal,nofail,x-systemd.device-timeout=30s 0 2", ""),
    ("/dev/sda1 /var/lib/dawn ext4 defaults,noatime,data=journal 0 2", "nofail nosuid nodev"),
    ("/dev/sda1\t/var/lib/dawn\text4\tnofail,defaults 0 2", "nosuid nodev"),
    ("/dev/sda1 /var/lib/dawn ext4 defaults,nosuid,nodev,x-nofail 0 2", "nofail"),  # a part of a word is not the option
    ("/dev/sda1 /var/lib/dawn ext4 nodev,nosuid,nofail", ""),
])
def test_the_options_dawns_data_should_be_mounted_with(line: str, missing: str) -> None:
    assert out("fstab_opts_missing", line) == missing + "\n"


@pytest.mark.parametrize(("line", "old"), [
    ("/dev/sda1 /var/lib/dawn ext4 defaults,noatime,data=journal 0 2", True),
    ("/dev/disk/by-id/usb-X_Y-0:0-part1 /var/lib/dawn ext4 defaults,noatime,data=journal 0 2", True),
    ("/var/dawn-data.img /var/lib/dawn ext4 loop,defaults,noatime,data=journal 0 2", True),
    # anything else is not this script's to rewrite: changed by hand, or written by 0.9 and later
    ("/dev/sda1\t/var/lib/dawn\text4\tdefaults,noatime,data=journal 0 2", False),
    ("/dev/sda1 /var/lib/dawn ext4 defaults,noatime,data=journal 0 1", False),
    ("/dev/sda1 /var/lib/dawn ext4 defaults,noatime,data=journal,nofail 0 2", False),
    ("/srv/other.img /var/lib/dawn ext4 loop,defaults,noatime,data=journal 0 2", False),
    ("/dev/sda1 /var/lib/dawn ext4 defaults,noatime,data=journal 0 2 # mine", False),
    ("# /dev/sda1 /var/lib/dawn ext4 defaults,noatime,data=journal 0 2", False),
    ("/dev/sda1 /var/lib/dawn2 ext4 defaults,noatime,data=journal 0 2", False),
])
def test_a_line_an_earlier_dawn_wrote_is_known_word_for_word(line: str, old: bool) -> None:
    assert (lib("fstab_old_dawn_line", line).returncode == 0) is old


# ---- boot configuration ---------------------------------------------------------------
STOCK = "# For more options see http://rptl.io/configtxt\ndtparam=audio=on\ndtoverlay=vc4-kms-v3d\n\n[cm4]\notg_mode=1\n\n[all]\n"
BLOCK = "[all]\ndtparam=i2c_arm=on\ndtoverlay=vc4-kms-dsi-7inch"


def with_block(path: Path, block: str = BLOCK) -> str:
    return out("bootcfg_with_block", str(path), env={"BOOT_BLOCK": block})


def test_the_boot_block_is_added_once_and_the_same_every_time(tmp_path: Path) -> None:
    cfg = tmp_path / "config.txt"
    cfg.write_text(STOCK)
    first = with_block(cfg)
    assert first.startswith(STOCK.rstrip("\n") + "\n\n# >>> dawn >>>") and first.endswith(BLOCK + "\n# <<< dawn <<<\n")
    cfg.write_text(first)
    for _ in range(5):  # each run used to add one more blank line above the block
        again = with_block(cfg)
        assert again == first
        cfg.write_text(again)
    changed = with_block(cfg, BLOCK + "\ndtoverlay=i2c-rtc,ds3231")
    assert changed.count(">>> dawn >>>") == 1 and "ds3231" in changed and changed.startswith(STOCK.rstrip("\n") + "\n\n# >>>")
    cfg.write_text(changed)
    assert out("bootcfg_block", str(cfg)) == BLOCK + "\ndtoverlay=i2c-rtc,ds3231\n"


def test_blank_lines_left_by_earlier_versions_go_and_other_lines_stay(tmp_path: Path) -> None:
    marker = "# >>> dawn >>>  (managed by deploy/install.sh; edit /etc/dawn/config.yaml instead)\n"
    cfg = tmp_path / "config.txt"
    cfg.write_text(STOCK + "\n\n\n\n" + marker + "old=1\n# <<< dawn <<<\n")  # four runs of an earlier version
    got = with_block(cfg)
    assert got == STOCK.rstrip("\n") + "\n\n" + marker + BLOCK + "\n# <<< dawn <<<\n"
    # lines somebody added under the block stay, above the new one; blank lines that are not at the end are theirs
    cfg.write_text(STOCK + "\n\n" + marker + "old=1\n# <<< dawn <<<\nmine=after\n")
    got = with_block(cfg)
    assert "old=1" not in got and got.count("# >>> dawn >>>") == 1
    assert got == STOCK + "\n\nmine=after\n\n" + marker + BLOCK + "\n# <<< dawn <<<\n"
    cfg.write_text(got)
    assert with_block(cfg) == got


def test_a_block_without_its_end_marker_does_not_take_the_rest_of_the_file(tmp_path: Path) -> None:
    """sed's /start/,/end/d deleted to the end of the file when the end marker was missing (a hand edit)."""
    cfg = tmp_path / "config.txt"
    cfg.write_text("a=1\n# >>> dawn >>>\nold=1\nmine=kept\n")
    got = with_block(cfg)
    assert "mine=kept" in got and "old=1" in got and got.count("# >>> dawn >>>") == 1 and got.rstrip().endswith("# <<< dawn <<<")
    empty = tmp_path / "empty.txt"
    empty.write_text("")
    assert with_block(empty) == "# >>> dawn >>>  (managed by deploy/install.sh; edit /etc/dawn/config.yaml instead)\n" + BLOCK + "\n# <<< dawn <<<\n"


def test_the_rotation_on_the_kernel_command_line(tmp_path: Path) -> None:
    cmd = tmp_path / "cmdline.txt"
    base = "console=tty1 root=PARTUUID=ab-02 rootwait quiet"
    cmd.write_text(base + "\n")
    assert out("cmdline_with_video", str(cmd), "DSI-1", "0") == base + "\n"
    rotated = out("cmdline_with_video", str(cmd), "DSI-1", "90")
    assert rotated == base + " video=DSI-1:800x480M@60,rotate=90\n"
    cmd.write_text(rotated)
    assert out("cmdline_with_video", str(cmd), "DSI-1", "90") == rotated  # the same again: nothing to write
    assert out("cmdline_with_video", str(cmd), "DPI-1", "180") == base + " video=DPI-1:800x480M@60,rotate=180\n"
    assert out("cmdline_with_video", str(cmd), "", "90") == base + "\n"       # an HDMI screen: taken out
    assert out("cmdline_with_video", str(cmd), "DSI-1", "0") == base + "\n"
    # only a connector and a rotation it knows are ever written there
    assert out("cmdline_with_video", str(cmd), "DSI-1 init=/bin/sh", "90") == base + "\n"
    assert out("cmdline_with_video", str(cmd), "DSI-1", "90 init=/bin/sh") == base + "\n"


# ---- chrony ------------------------------------------------------------------------------
TEMPLATE = DEPLOY / "chrony" / "chrony.conf"


def test_the_gps_offset_measured_on_this_machine_is_kept(tmp_path: Path) -> None:
    """Diagnostics → Time tells the owner to set this offset in /etc/chrony/chrony.conf; every update used to put the
    template's 0.070 back."""
    cur = tmp_path / "chrony.conf"
    cur.write_text(TEMPLATE.read_text().replace("offset 0.070 delay", "offset 0.113 delay"))
    assert out("chrony_gps_offset", str(cur)).strip() == "0.113"
    new = out("chrony_render", str(TEMPLATE), "0.113", "leapseclist /usr/share/zoneinfo/leap-seconds.list")
    assert "refclock SHM 0 refid GPS offset 0.113 delay 0.2 poll 4 filter 3\n" in new
    assert "refclock SHM 2:perm=0666 refid DAB delay 1.0 poll 4 filter 3\n" in new  # the other refclock is untouched
    assert "@LEAP@" not in new and "\nleapseclist /usr/share/zoneinfo/leap-seconds.list\n" in new
    assert "\nconfdir /etc/chrony/conf.d\n" in new and "\nsourcedir /etc/chrony/sources.d\n" in new
    # nothing else differs from the template
    tmpl, got = TEMPLATE.read_text().splitlines(), new.splitlines()
    assert len(tmpl) == len(got)
    assert [a for a, b in zip(tmpl, got, strict=True) if a != b] == ["refclock SHM 0 refid GPS offset 0.070 delay 0.2 poll 4 filter 3", "@LEAP@"]


@pytest.mark.parametrize("text", ["", "refclock SHM 0 refid GPS delay 0.2\n", "refclock SHM 0 refid GPS offset $(reboot) delay 0.2\n",
                                  "refclock SHM 0 refid GPS offset 0.07;x delay 0.2\n", "refclock SHM 2 refid DAB offset 0.5\n", "#refclock SHM 0 offset 0.2 x\n"])
def test_an_offset_that_is_not_a_plain_number_is_not_carried_over(tmp_path: Path, text: str) -> None:
    cur = tmp_path / "chrony.conf"
    cur.write_text(text)
    assert out("chrony_gps_offset", str(cur)) == ""
    assert out("chrony_gps_offset", str(tmp_path / "missing")) == ""
    assert "offset 0.070 delay" in out("chrony_render", str(TEMPLATE), "", "")  # the template's own, then


def test_the_leap_second_source_is_one_this_system_has(tmp_path: Path) -> None:
    """`leapsectz right/UTC` needs tzdata's right/ zones, which Debian 13 moved to tzdata-legacy: chrony logged a
    warning at every start there and knew of no leap second."""
    zi = tmp_path / "zoneinfo"
    zi.mkdir()
    assert out("chrony_leap_directive", str(zi), "4.6.1") == ""
    (zi / "leap-seconds.list").write_text("#\n")
    assert out("chrony_leap_directive", str(zi), "4.6.1").strip() == f"leapseclist {zi}/leap-seconds.list"
    assert out("chrony_leap_directive", str(zi), "4.3") == "" and out("chrony_leap_directive", str(zi), "") == ""  # leapseclist came with 4.6
    (zi / "right").mkdir()
    (zi / "right" / "UTC").write_text("")
    assert out("chrony_leap_directive", str(zi), "4.3").strip() == "leapsectz right/UTC"
    assert "nothing on this system" in out("chrony_render", str(TEMPLATE), "", "")


@pytest.mark.skipif(shutil.which("chronyd") is None, reason="needs chronyd")
def test_chronyd_accepts_the_file_as_rendered(tmp_path: Path) -> None:
    for leap in ("leapsectz right/UTC", "leapseclist /usr/share/zoneinfo/leap-seconds.list", ""):
        conf = tmp_path / "chrony.conf"
        text = out("chrony_render", str(TEMPLATE), "0.081", leap)
        conf.write_text(re.sub(r"^(confdir|sourcedir) .*$", "", text, flags=re.M))  # this machine's own directories are not under test
        r = subprocess.run(["chronyd", "-p", "-f", str(conf)], capture_output=True, text=True, timeout=30)
        if "leapseclist" in leap and "Invalid directive" in r.stderr:
            continue  # a chronyd older than 4.6: install.sh does not write the directive there
        assert r.returncode == 0, r.stderr


# ---- web UI ---------------------------------------------------------------------------------
def make_web(tmp_path: Path, version: str = "0.8.0", dep: str = "1.5.4") -> Path:
    web = tmp_path / "web"
    if not (web / "src").exists():  # a later call is a release: it rewrites the two package files only
        (web / "src").mkdir(parents=True)
        (web / "src/main.tsx").write_text("x")
        (web / "index.html").write_text("<html>")
    (web / "package.json").write_text(f'{{\n  "name": "dawn-web",\n  "version": "{version}",\n  "dependencies": {{\n    "qrcode": "^{dep}"\n  }}\n}}\n')
    (web / "package-lock.json").write_text(
        f'{{\n  "name": "dawn-web",\n  "version": "{version}",\n  "lockfileVersion": 3,\n  "packages": {{\n    "": {{\n      "name": "dawn-web",\n'
        f'      "version": "{version}",\n      "dependencies": {{\n        "qrcode": "^{dep}"\n      }}\n    }},\n    "node_modules/qrcode": {{\n      "version": "{dep}"\n    }}\n  }}\n}}\n')
    return web


def build(web: Path, stamp: bool = True) -> None:
    (web / "dist/face").mkdir(parents=True, exist_ok=True)
    for f in ("dist/index.html", "dist/face/index.html"):
        (web / f).write_text("built")
    if stamp:
        (web / "dist/.dawn-deps").write_text(out("web_deps_hash", str(web)))
    old = os.stat(web / "src/main.tsx").st_mtime - 100
    for f in web.rglob("*"):
        if "dist" not in f.parts:
            os.utime(f, (old, old))


def test_when_the_web_ui_is_built_again(tmp_path: Path) -> None:
    web = make_web(tmp_path)
    assert lib("web_stale", str(web)).returncode == 0  # nothing built yet
    build(web)
    assert lib("web_stale", str(web)).returncode == 1
    (web / "dist/face/index.html").unlink()             # half a bundle
    assert lib("web_stale", str(web)).returncode == 0
    build(web)
    for changed in ("src/main.tsx", "index.html"):      # index.html, vite.config.ts and public/ were not looked at before
        os.utime(web / changed)
        assert lib("web_stale", str(web)).returncode == 0, changed
        build(web)


def test_a_release_that_only_changes_the_version_does_not_rebuild_the_web_ui(tmp_path: Path) -> None:
    """Every release writes its version into package.json and package-lock.json. Judged by their age, each update
    would build the web UI again on the Pi, for minutes, with nothing in it changed. Judged by the dependencies they
    name, only a release that changes those does."""
    web = make_web(tmp_path)
    build(web)
    before = out("web_deps_hash", str(web))
    make_web(tmp_path, version="0.9.0")
    assert out("web_deps_hash", str(web)) == before and lib("web_stale", str(web)).returncode == 1
    make_web(tmp_path, version="0.9.0", dep="1.5.5")     # a dependency moved: this bundle is not built from it
    assert out("web_deps_hash", str(web)) != before and lib("web_stale", str(web)).returncode == 0
    build(web, stamp=False)                              # a bundle built on a laptop (make deploy) records none
    (web / "dist/.dawn-deps").unlink(missing_ok=True)
    assert lib("web_stale", str(web)).returncode == 1


def web_needs_build(web: Path, as_dawn: str = '"$@"', dawn_dir: Path = ROOT) -> bool:
    """install.sh's web_needs_build, with as_dawn standing in for `sudo -u dawn`."""
    text = INSTALL.read_text()
    fn = re.search(r"^web_needs_build\(\) \{\n.*?^\}\n", text, re.S | re.M).group(0)
    script = f"as_dawn() {{ {as_dawn}; }}\n{fn}web_needs_build"
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60, env={**os.environ, "DAWN_DIR": str(dawn_dir), "WEB": str(web)})
    assert r.returncode in (0, 1), r.stderr
    return r.returncode == 0


def test_only_a_clear_up_to_date_keeps_the_web_ui_as_it_is(tmp_path: Path) -> None:
    """web_stale ran as the dawn user under sudo, and its "up to date" (1) was also sudo's own failure, so a bundle
    that needed building could be kept. Now only 11 means up to date; anything else builds."""
    web = make_web(tmp_path)
    assert web_needs_build(web)                                         # nothing built
    build(web)
    assert not web_needs_build(web)                                     # up to date
    assert web_needs_build(web, as_dawn="return 1")                     # sudo failed
    assert web_needs_build(web, as_dawn='timeout 0.01 sleep 5')         # timed out
    assert web_needs_build(web, dawn_dir=tmp_path / "nowhere")          # no install-lib.sh to judge with


def test_the_installer_leaves_the_directory_it_was_started_in() -> None:
    """Commands run as the dawn user keep the working directory: started from root's home, which dawn may not enter,
    find failed. The installer moves to / first, its own path made absolute so that --help, its messages and the
    run under the lock still find it."""
    r = subprocess.run(["bash", "deploy/install.sh", "--frobnicate"], cwd=ROOT, capture_output=True, text=True, timeout=30)
    shown = re.search(r"\(see: (\S+) --help\)", r.stderr)
    assert r.returncode == 2 and shown and Path(shown.group(1)).is_absolute() and Path(shown.group(1)).resolve() == INSTALL
    r = subprocess.run(["bash", "install.sh", "--help"], cwd=DEPLOY, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout.startswith("Dawn installer")
    text = INSTALL.read_text()
    assert text.index('. "$HERE/deploy/install-lib.sh"') < text.index("\ncd /\n") < text.index('parse_args "$@"\n') < text.index("flock -n -o")


def test_the_real_lock_file_hashes_the_same_whatever_the_version() -> None:
    web = ROOT / "web"
    a = out("web_deps_hash", str(web)).strip()
    assert re.fullmatch(r"[0-9a-f]{64}", a)
    lock = (web / "package-lock.json").read_text()
    v = re.search(r'^  "version": "([0-9.]+)"', lock, re.M).group(1)
    assert lock.count(f'"version": "{v}"') >= 2


# ---- what the updater may put back as root ---------------------------------------------------
PATHS_OK = ["/etc/systemd/system/dawn-core.service", "/usr/local/bin/dawn-update", "/etc/sudoers.d/dawn", "/boot/firmware/config.txt", "/etc/chrony/chrony.conf",
            "/boot/config.txt", "/boot/firmware/cmdline.txt", "/etc/udev/rules.d/99-dawn.rules"]
PATHS_BAD = ["", "etc/passwd", "/etc/../etc/shadow", "/etc/dawn/config.yaml", "/etc/dawn", "/var/lib/dawn/dawn.db", "/opt/dawn/deploy/install.sh",
             "/home/dawn/.bashrc", "/tmp/x", "/var/tmp/x", "/run/x", "/var/cache/dawn/pip/x",
             # the same places written another way (the security review of 0.9.0: the rule compares text)
             "/var/run/user/996/x", "/etc//dawn/config.yaml", "/etc/./dawn/audio-output", "/var/lib//dawn/update-result.json",
             "/etc/dawn/", "/etc/dawn/.", "/var/lib/dawn/.", "/", "/etc/", "/etc/x\nb", "/etc/x\tb", "/etc/x\x1b[0m",
             "/dev/shm/x", "/proc/self/environ", "/sys/kernel/x", "/root/.ssh/authorized_keys", "/home",
             # ...and places a list of places to keep out of had missed (its second review): only /etc, /usr/local/bin and /boot
             "/var/lock/x", "/var/spool/cron/crontabs/dawn", "/var/mail/dawn", "/var/lib/systemd/linger/dawn", "/usr/lib/systemd/system/x.service",
             "/usr/local/sbin/x", "/usr/local/share/dawn/managed-files", "/opt/x", "/srv/x", "/mnt/x/y", "/etc", "/boot", "/usr/local/bin"]


def test_only_root_owned_places_are_recorded_and_restored() -> None:
    """The lists of installed files are root's, and so is every place in them: nothing the dawn user can write to
    (its config, its data, the checkout) is ever copied back by root on a rollback. dawn-update has the same rule."""
    update = (DEPLOY / "bin/dawn-update").read_text()
    path_ok = re.search(r"^path_ok\(\) \{\n.*?^\}\n", update, re.S | re.M).group(0)
    for p in PATHS_OK:
        assert lib("managed_path_ok", p).returncode == 0, p
        assert subprocess.run(["bash", "-c", path_ok + 'path_ok "$1"', "_", p]).returncode == 0, p
    for p in PATHS_BAD:
        assert lib("managed_path_ok", p).returncode == 1, p
        assert subprocess.run(["bash", "-c", path_ok + 'path_ok "$1"', "_", p]).returncode == 1, p


@pytest.mark.parametrize("ref", ["v1.3.6", "v2.7", "master", "main", "4.3.5", "release/1.2", "0123456789abcdef0123456789abcdef01234567"])
def test_a_ref_that_is_a_name(ref: str) -> None:
    assert lib("valid_git_ref", ref).returncode == 0


@pytest.mark.parametrize("ref", ["", "-x", "--upload-pack=touch /tmp/x", ".hidden", "a..b", "a//b", "a/", "x.lock", "a b", "a;b", "$(id)", "a\nb",
                                 "@{-1}", "HEAD~1", "x" * 200])
def test_a_ref_that_could_be_read_as_something_else_is_refused(ref: str) -> None:
    """RTLSDR_REF and the others reach `git fetch origin <ref>` and `git checkout <ref>` as root: one starting with
    "-" is an option to git (--upload-pack runs a program)."""
    assert lib("valid_git_ref", ref).returncode == 1


@pytest.mark.parametrize("var", ["RTLSDR_REF", "WELLE_REF", "SPS_REF", "NQPTP_REF"])
def test_a_bad_ref_stops_the_install_before_anything_is_touched(var: str) -> None:
    r = subprocess.run(["bash", str(INSTALL), "--update"], capture_output=True, text=True, timeout=30, env={**os.environ, var: "--upload-pack=x"})
    assert r.returncode == 2 and var in r.stderr and r.stdout == ""


# ---- install.sh itself, as far as it goes without root ---------------------------------------
SCRIPTS = [INSTALL, LIB, DEPLOY / "build-web.sh", *sorted((DEPLOY / "bin").iterdir())]


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_shell_scripts_parse(script: Path) -> None:
    assert subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True).returncode == 0


def test_help_is_the_header_and_nothing_else() -> None:
    r = subprocess.run(["bash", str(INSTALL), "--help"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout.startswith("Dawn installer")
    assert "--format-data-device" in r.stdout and "FAILED" in r.stdout
    assert "set -" not in r.stdout and "DAWN_DIR=" not in r.stdout  # it used to print the first lines of code too


@pytest.mark.parametrize("args", [["--audio"], ["--audio", "--update"], ["--audio", "loud"], ["--display", "tv"], ["--data-image-mb", "abc"],
                                  ["--data-device", "sda1"], ["--format-data-device"], ["--data-device", "/dev/sda1", "--data-image-mb", "64"], ["--frobnicate"]])
def test_a_wrong_flag_stops_before_anything_is_touched(args: list[str]) -> None:
    """`--audio` with no value used to end in bash's "unbound variable"; `--audio --update` took --update as the
    output; `--data-image-mb abc` printed an error and went on. All are refused before the root check, the log or
    any file."""
    r = subprocess.run(["bash", str(INSTALL), *args], capture_output=True, text=True, timeout=30)
    assert r.returncode == 2 and "--help" in r.stderr and r.stdout == ""
    assert "unbound variable" not in r.stderr and "integer expression" not in r.stderr


def test_the_flags_reach_the_run_under_the_lock() -> None:
    """install.sh runs itself again under flock with "$@". Parsing the flags at the top level shifted them away
    first, and `--update --no-build` became a full install: the parsing is in a function, whose shifts are its own."""
    text = INSTALL.read_text()
    head = text[: text.index("flock -n -o")]
    assert 'parse_args "$@"\n' in head
    assert not re.search(r"^(shift|while \[ \$# -gt 0 \])", head, re.M)  # nothing at the top level consumes them
    assert re.search(r'flock -n -o -E 75 "\$LOCK_DIR/lock" "\$BASH" "\$SELF" "\$@"', text)


def test_the_lock_is_in_a_directory_only_root_can_open() -> None:
    """flock needs no write access to a file: a lock file the dawn user could open (flock makes it 0644) is one it
    could hold for ever, and every install and update would say another one is running."""
    text = INSTALL.read_text()
    assert "LOCK_DIR=/run/dawn-install " in text
    head = text[: text.index("flock -n -o")]
    assert 'install -d -m 0700 -o root -g root "$LOCK_DIR"' in head
    assert 'INSTALL_LOCK="${DAWN_INSTALL_LOCK_FILE:-/run/dawn-install/lock}"' in (DEPLOY / "bin/dawn-update").read_text()


# The dawn user owns these places, so it can put a link (or a FIFO) at any name in them. Root must not open a path
# there: not to write (> or >>), not to chown it (chown follows links unless -R), not to copy into or out of it.
DAWN_PLACES = r'(\$(CONFIG|AUDIO_FILE|PANEL_FILE|SDR_LIB_WARNING|DATA_MP|DAWN_DIR|WEB|VENV)\b|/etc/dawn|/var/lib/dawn|/opt/dawn)'


def code_lines(text: str) -> list[tuple[int, str]]:
    return [(n, ln) for n, ln in enumerate(text.splitlines(), 1) if ln.strip() and not ln.lstrip().startswith("#")]


def test_root_does_not_write_into_the_dawn_users_places() -> None:
    for n, line in code_lines(INSTALL.read_text()):
        assert not re.search(r">>?\s*\"?" + DAWN_PLACES, line), f"install.sh line {n} writes as root where dawn can put a link: {line.strip()}"


def test_root_chowns_dawns_places_only_recursively() -> None:
    """chown -R changes a link itself and never follows it, and so does chown -h; a plain chown follows. The one plain
    chown is of the top of the filesystem Dawn's data is copied onto, mounted by this run at a mount point under /run
    only root can reach; chown -h, of the directory on the SD card that Dawn's data is mounted over, from inside it
    when nothing is."""
    plain = [(n, ln.strip()) for n, ln in code_lines(INSTALL.read_text()) if re.search(r"\bchown (?!-R)", ln)]
    assert [ln for _, ln in plain] == ['if [ -f "$dst" ] && cmp -s "$src" "$dst"; then chown root:root "$dst"; chmod "$mode" "$dst"; return 0; fi',
                                       '( cd "$DATA_MP" && { mountpoint -q "$DATA_MP" || chown -h "$DAWN_USER:$DAWN_USER" .; } ) \\',
                                       'chown "$DAWN_USER:$DAWN_USER" "$STAGE"'], plain
    text = INSTALL.read_text()
    assert "STAGE_ROOT=/run/dawn-stage\n" in text
    try_mount = function_body(text, "stage_try_mount")
    assert try_mount.index('chmod 0700 "$STAGE_ROOT"') < try_mount.index('STAGE="$(mktemp -d "$STAGE_ROOT/data.XXXXXX")"') < try_mount.index("mount -t ext4")
    # the dawn user gets through to it only for the copy, after the checks, and is kept out again once it is unmounted
    copy = function_body(text, "copy_data_onto")
    assert copy.index("dawns_data_strangers \"$STAGE\"") < copy.index("stage_open") < copy.index("as_dawn touch")
    assert 'chmod 0700 "$STAGE_ROOT"' in function_body(text, "stage_unmount")


def function_body(text: str, name: str) -> str:
    return re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, re.S | re.M).group(0)


def test_a_copy_of_dawns_data_is_marked_until_it_is_in_use() -> None:
    """A copy that a run did not finish, or that Dawn never used (it went on with the data it had), must never be taken
    for Dawn's data: it is marked unfinished before its first file is written, complete once its last one is on the
    disk, and the mark goes only once Dawn's data is mounted from it."""
    text = INSTALL.read_text()
    body = function_body(text, "copy_data_onto")
    order = ['stage_mount "$dev" "$2"', "stop_for_data", 'as_dawn touch -- "$STAGE/$UNFINISHED"', 'as_dawn rm -f -- "$STAGE/$COPIED"',
             "-exec rm -rf -- {} +", "-exec cp -a -t \"$STAGE\" -- {} +", 'as_dawn mv -f -- "$STAGE/$UNFINISHED" "$STAGE/$COPIED"', "stage_unmount\n"]
    at = [body.index(s) for s in order]
    assert at == sorted(at), order
    assert 'if [ -e "$STAGE/$UNFINISHED" ] || [ -e "$STAGE/$COPIED" ]; then' in body  # either mark: the copy is made again
    assert '! -name "$UNFINISHED" ! -name "$COPIED" ! -name "$MOVED_OFF" -exec cp' in body  # a mark is never copied along
    adopt = function_body(text, "adopt_copy")
    assert adopt.index('mountpoint -q "$DATA_MP" || return 0') < adopt.index('as_dawn rm -f -- "$DATA_MP/$COPIED"')
    assert 'fail_later "$DATA_MP is mounted from $src, which holds a copy of Dawn\'s data that did not finish' in adopt
    # a new image gets its name only once the copy onto it is complete
    image = function_body(text, "data_image")
    assert image.index('copy_data_onto "$img.new" loop 0') < image.index('mv "$img.new" "$img"') < image.index('mount_data "$img"')
    # a device or an image that /etc/fstab names already is said to be so: a whole copy on it is not made again
    named = '"$([ -n "$line" ] && echo 1 || echo 0)"'
    assert f'copy_data_onto "$img" loop 0 {named}' in image
    assert f'copy_data_onto "$real" "" 0 {named}' in function_body(text, "data_device")
    # and the step ends with the mark taken away and Dawn started again
    chain = text[text.index('if [ -n "$DATA_DEVICE" ]; then data_device'):]
    assert chain.index("adopt_copy\n") < chain.index("check_data_fstab_line\n") < chain.index("start_after_data\n")


def test_a_move_puts_the_old_mount_back_when_the_new_one_does_not_mount() -> None:
    body = function_body(INSTALL.read_text(), "move_data_mount")
    order = ['>/etc/fstab.dawn-new && cp -p /etc/fstab /etc/fstab.dawn-bak', "hold_signals\n", 'if ! held umount "$DATA_MP"; then',
             "held mv -f /etc/fstab.dawn-new /etc/fstab", 'held mount "$DATA_MP" || true', 'if held mountpoint -q "$DATA_MP"; then',
             "release_signals\n", "held cp -p /etc/fstab.dawn-bak /etc/fstab.dawn-new && held mv -f /etc/fstab.dawn-new /etc/fstab",
             'held mountpoint -q "$DATA_MP" || again=', 'die "$DATA_DEVICE did not mount at $DATA_MP']
    at = [body.index(s) for s in order]
    assert at == sorted(at), order


def test_dawn_is_stopped_for_its_data_and_started_again_however_the_run_ends() -> None:
    text = INSTALL.read_text()
    stop = function_body(text, "stop_for_data")
    assert "for u in dawn-face dawn-core dawn-timed dawn-dab; do" in stop  # dawn-face too: it wants dawn-core
    assert 'STOPPED_FOR_DATA+=("$u")' in stop  # only what was running is started again
    assert 'start_after_data\n' in function_body(text, "finish")
    assert text.index('STAGE="" STOPPED_FOR_DATA=() SRC_COPY="" DATA_WAS_ON="" DATA_AT_START="" DATA_AWAY_SAID=""') < text.index("trap finish EXIT")


@pytest.mark.skipif(shutil.which("flock") is None or subprocess.run(["env", "--default-signal=INT", "true"], capture_output=True).returncode != 0,
                    reason="needs flock and an env with --default-signal")
def test_ctrl_c_ends_the_run_with_its_summary_while_the_lock_is_still_held(tmp_path: Path) -> None:
    """The line of install.sh that runs the install under the lock, run as it is: Ctrl-C reaches every process of the
    run, flock among them. flock must not end then (the lock would go, and so would sudo, and the summary with it):
    the run gets the signal, says how it ended, and only then does flock end, with the run's status."""
    line = re.search(r"^\s*(\( trap '' INT TERM; .*\) \|\| rc=\$\?)$", INSTALL.read_text(), re.M).group(1)
    report = tmp_path / "report"
    run = tmp_path / "run.sh"
    run.write_text(f"""trap 'echo "interrupted, summary follows" >>"{report}"; sleep 1; flock -n "{tmp_path}/lock" true; echo "lock while the summary is written: $?" >>"{report}"; exit 130' INT
echo started >>"{report}"; while :; do sleep 0.05; done
""")
    script = f'LOCK_DIR="{tmp_path}"; SELF="{run}"; rc=0; {line}; echo "the outer shell carries on: rc=$rc" >>"{report}"'
    p = subprocess.Popen(["bash", "-c", script], start_new_session=True)
    try:
        for _ in range(100):
            if report.exists() and "started" in report.read_text():
                break
            subprocess.run(["sleep", "0.05"])
        os.killpg(p.pid, 2)  # Ctrl-C: the terminal sends it to the whole group
        p.wait(timeout=15)
    finally:
        if p.poll() is None:
            os.killpg(p.pid, 9)
    assert report.read_text().splitlines() == ["started", "interrupted, summary follows", "lock while the summary is written: 1", "the outer shell carries on: rc=130"]
    assert p.returncode == 0


def test_a_hang_up_and_ctrl_c_do_not_stop_the_log() -> None:
    text = INSTALL.read_text()
    # a dropped connection does not end the run, and that is so before the run under the lock starts (it inherits it)
    assert text.index("\ntrap '' HUP\n") < text.index('if [ "${DAWN_INSTALL_LOCK:-}" != held ]; then')
    # the log is written by a tee that Ctrl-C does not end and that goes on when the terminal is gone
    assert """exec > >(trap '' INT TERM; exec tee -p -a "$LOG") 2>&1""" in text
    assert "trap interrupted INT TERM" in text and "case \"$rc\" in 130|143) interrupted;; esac" in text


def test_a_disk_is_looked_at_as_ext4_without_following_its_links() -> None:
    """What root asks of a disk handed to --data-device (is there a dawn.db, what is it) must not follow a link on it:
    the disk is mounted for that nosymfollow (where the kernel has it), and holds_dawns_data takes no link for dawn.db."""
    body = function_body(INSTALL.read_text(), "stage_try_mount")
    assert 'mount -t ext4 -o "nosuid,nodev,nosymfollow${2:+,$2}" "$1" "$STAGE" 2>/dev/null' in body
    assert '|| mount -t ext4 -o "nosuid,nodev${2:+,$2}" "$1" "$STAGE"; then return 0; fi' in body  # a kernel before 5.10


# ---- install.sh's data step, run in part: its functions as they are, with stand-ins for what needs root -------------
def lib_fns(*names: str) -> str:
    """The text of these functions of install-lib.sh, to be changed for a test (the script sources it whole first)."""
    text = LIB.read_text()
    parts = []
    for n in names:
        m = re.search(rf"^{n}\(\) \{{ .*\}}\n", text, re.M) or re.search(rf"^{n}\(\) \{{.*?^\}}\n", text, re.S | re.M)
        assert m, n
        parts.append(m.group(0))
    return "".join(parts)


def install_fns(*names: str) -> str:
    """The text of these functions of install.sh, one-line ones too."""
    text = INSTALL.read_text()
    parts = []
    for n in names:
        m = re.search(rf"^{n}\(\) \{{ .*\}}\n", text, re.M) or re.search(rf"^{n}\(\) \{{.*?^\}}\n", text, re.S | re.M)
        assert m, n
        parts.append(m.group(0))
    return "".join(parts)


# A stand-in command: it notes how it was run, and whether SIGINT and SIGTERM are ignored in it (as held makes them)
STAND_IN = 'ign=""; while read -r k v; do [ "$k" = SigIgn: ] && ign="$v"; done </proc/$$/status\nprintf \'%s %s ign=%s\\n\' "${0##*/}" "$*" "$ign" >>"$STUBLOG"\n'


def stand_ins(tmp_path: Path, **bodies: str) -> dict[str, str]:
    """An environment whose PATH finds these commands first: each notes its run, then does what its body says."""
    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    for name, body in bodies.items():
        (d / name).write_text("#!/bin/bash\n" + STAND_IN + body + "\n")
        (d / name).chmod(0o755)
    return {**os.environ, "PATH": f"{d}:{os.environ['PATH']}", "STUBLOG": str(tmp_path / "ran")}


def ran(tmp_path: Path) -> list[tuple[str, str, bool]]:
    """What the stand-ins were run with: (command, arguments, whether SIGINT and SIGTERM were kept from it)."""
    out = []
    for line in (tmp_path / "ran").read_text().splitlines() if (tmp_path / "ran").exists() else []:
        head, ign = line.rsplit(" ign=", 1)
        cmd, _, args = head.partition(" ")
        mask = int(ign or "0", 16)
        out.append((cmd, args, bool(mask & (1 << 1)) and bool(mask & (1 << 14))))
    return out


def run_part(script: str, env: dict[str, str], ctrl_c_when: Path | None = None, fstab: Path | None = None) -> subprocess.CompletedProcess[str]:
    """bash -c script, in a session of its own; Ctrl-C to it all (as the terminal sends it) once ctrl_c_when exists.
    `fstab`: the file that stands in for /etc/fstab, called that again in what the script says."""
    p = subprocess.Popen(["bash", "-c", script], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    try:
        if ctrl_c_when is not None:
            for _ in range(300):
                if ctrl_c_when.exists():
                    break
                time.sleep(0.02)
            assert ctrl_c_when.exists()
            os.killpg(p.pid, signal.SIGINT)
        out, _ = p.communicate(timeout=30)
    finally:
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
    if fstab is not None:
        out = out.replace(str(fstab), "/etc/fstab")
    return subprocess.CompletedProcess(p.args, p.returncode, out, "")


PART_HEAD = 'set -Eeuo pipefail\n. "{lib}"\nMOVED_OFF=.dawn-moved-off MOVED_OFF_TOUCHED=0 MOVED_OFF_WAS="" DATA_MP="{mp}" SYSTEMD_UP=1 SIG_HELD="" STEP_HINT="" FATAL="" FATAL_FIX="" WARNINGS=() FAILURES=() STOPPED_FOR_DATA=()\n'
PART_TAIL = 'trap \'echo "FATAL=$FATAL"; echo "FIX=$FATAL_FIX"\' EXIT\ntrap interrupted INT TERM\n'
MOUNT_STAND_INS = dict(umount='/bin/rm -f "$STATE"', mount='echo "${NEWSRC:-new}" >"$STATE"', mountpoint='[ -e "$STATE" ]',
                       findmnt='[ -e "$STATE" ] && echo "/dev/$(cat "$STATE")"',
                       mv='exec /bin/mv "$@"', cp='exec /bin/cp "$@"', rm='exec /bin/rm "$@"')


def test_ctrl_c_in_the_middle_of_a_move_waits_until_the_data_is_mounted_again(tmp_path: Path) -> None:
    """The sceptical review: Ctrl-C (or a stop) after the old mount went and before the new one came left Dawn's data
    mounted from nothing, and the end of the run started Dawn on the old copy on the SD card; the run that put that
    right then copied the old copy over the new device. Here Ctrl-C comes while systemd reloads /etc/fstab: the move
    goes on to the new mount, every command of it with SIGINT and SIGTERM kept from it, and only then does the run end
    as interrupted."""
    fstab = tmp_path / "fstab"
    fstab.write_text("proc /proc proc defaults 0 0\n/dev/old /var/lib/dawn ext4 defaults,nofail 0 2\n")
    state = tmp_path / "mounted"
    state.write_text("old")
    reloading = tmp_path / "reloading"
    env = stand_ins(tmp_path, **MOUNT_STAND_INS, systemctl=f'touch "{reloading}"; sleep 1')
    env["STATE"] = str(state)
    funcs = install_fns("die", "interrupted", "sig_held", "hold_signals", "release_signals", "held", "move_data_mount").replace("/etc/fstab", str(fstab))
    script = (PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + 'DATA_DEVICE=/dev/new DATA_WAS_ON=/dev/old\n' + funcs + PART_TAIL
              + 'move_data_mount /dev/old "UUID=new /var/lib/dawn ext4 defaults,nofail 0 2"\necho "the run went on"\n')
    r = run_part(script, env, ctrl_c_when=reloading, fstab=fstab)
    assert r.returncode == 130 and "the run went on" not in r.stdout, r.stdout
    assert "(SIGINT: the run stops as soon as Dawn's data is mounted again)" in r.stdout and "FATAL=interrupted" in r.stdout, r.stdout
    after = [c for c in ran(tmp_path)][[c[0] for c in ran(tmp_path)].index("umount"):]
    assert [c[0] for c in after] == ["umount", "mv", "systemctl", "mount", "mountpoint", "findmnt", "mountpoint"], after
    assert all(shielded for _, _, shielded in after), after
    assert state.read_text().strip() == "new" and "UUID=new /var/lib/dawn" in fstab.read_text() and "/dev/old" not in fstab.read_text()


def test_ctrl_c_while_the_data_is_first_mounted_waits_for_the_mount(tmp_path: Path) -> None:
    """The same for the first move off the SD card: the line in /etc/fstab and the mount, never the one without the
    other."""
    fstab = tmp_path / "fstab"
    fstab.write_text("proc /proc proc defaults 0 0\n")
    state = tmp_path / "mounted"
    reloading = tmp_path / "reloading"
    env = stand_ins(tmp_path, **MOUNT_STAND_INS, systemctl=f'touch "{reloading}"; sleep 1')
    env["STATE"] = str(state)
    (tmp_path / "run").mkdir()
    funcs = install_fns("die", "interrupted", "sig_held", "hold_signals", "release_signals", "held", "mount_data").replace("/etc/fstab", str(fstab))
    script = (PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + f'TMP="{tmp_path / "run"}" DATA_WAS_ON=""\n' + funcs + PART_TAIL
              + 'mount_data /dev/new UUID=new "defaults,nofail"\necho "the run went on"\n')
    r = run_part(script, env, ctrl_c_when=reloading, fstab=fstab)
    assert r.returncode == 130 and "the run went on" not in r.stdout and "FATAL=interrupted" in r.stdout, r.stdout
    after = ran(tmp_path)
    assert [c[0] for c in after] == ["cp", "systemctl", "mount", "mountpoint", "findmnt", "mountpoint"] and all(s for _, _, s in after), after
    assert fstab.read_text().endswith("UUID=new /var/lib/dawn ext4 defaults,nofail 0 2\n") and state.exists()


def test_data_that_does_not_mount_leaves_fstab_as_it_was_and_the_copy_unused(tmp_path: Path) -> None:
    """A first mount that does not work: the line added for it goes again, and the copy on the device is marked as one
    Dawn never used (a later run copies again, from the data Dawn goes on with), and the run stops saying so."""
    fstab = tmp_path / "fstab"
    before = "proc /proc proc defaults 0 0\n"
    fstab.write_text(before)
    env = stand_ins(tmp_path, **{**MOUNT_STAND_INS, "mountpoint": "exit 1"}, systemctl="true")
    env["STATE"] = str(tmp_path / "mounted")
    (tmp_path / "run").mkdir()
    funcs = install_fns("die", "interrupted", "sig_held", "hold_signals", "release_signals", "held", "mount_data").replace("/etc/fstab", str(fstab))
    script = (PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + f'TMP="{tmp_path / "run"}" DATA_WAS_ON=""\n' + funcs
              + 'unmark_copy() { echo "unmark_copy $*"; }\n' + PART_TAIL + 'mount_data /dev/new UUID=new "defaults,nofail"\n')
    r = run_part(script, env, fstab=fstab)
    assert r.returncode == 1 and fstab.read_text() == before, (r.stdout, fstab.read_text())
    assert "unmark_copy /dev/new defaults,nofail" in r.stdout
    assert "FATAL=/dev/new does not mount at /var/lib/dawn with the line 'UUID=new /var/lib/dawn ext4 defaults,nofail 0 2' in /etc/fstab" in r.stdout
    assert "FIX=dmesg | tail shows why; then run this again (/etc/fstab is as it was)" in r.stdout


@pytest.mark.parametrize("step", ["first mount", "move", "move, the old line wrong too"])
def test_what_the_line_mounts_must_be_what_dawns_data_was_copied_onto(tmp_path: Path, step: str) -> None:
    """Security review, round S: the first mount and a move mount by the line in /etc/fstab, whose UUID can find an
    image attached with losetup that carries it too (a backup of the disk), and nothing looked at what was mounted:
    Dawn ran on the image until the next boot. What is mounted is asked (held: a Ctrl-C cannot make it look wrong); not
    what was copied onto, it is taken off again and the run stops, as when nothing mounts."""
    fstab = tmp_path / "fstab"
    before = "proc /proc proc defaults 0 0\n" + ("/dev/old /var/lib/dawn ext4 defaults,nofail 0 2\n" if step == "move" else "")
    fstab.write_text(before)
    state = tmp_path / "mounted"
    if step == "move":
        state.write_text("old")
    once = tmp_path / "once"
    # the line finds /dev/other the first time; the old line, put back, finds /dev/old
    env = stand_ins(tmp_path, **{**MOUNT_STAND_INS, "mount": 'echo other >"$STATE"' if step == "move, the old line wrong too" else
                                 f'if [ -e "{once}" ]; then echo old >"$STATE"; else touch "{once}"; echo other >"$STATE"; fi'},
                    systemctl="true")
    env["STATE"] = str(state)
    (tmp_path / "run").mkdir()
    name = "mount_data" if step == "first mount" else "move_data_mount"
    funcs = install_fns("die", "interrupted", "sig_held", "hold_signals", "release_signals", "held", name).replace("/etc/fstab", str(fstab))
    call = ('mount_data /dev/new UUID=new "defaults,nofail"\n' if step == "first mount" else
            'move_data_mount /dev/old "UUID=new /var/lib/dawn ext4 defaults,nofail 0 2"\n')
    script = (PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + f'TMP="{tmp_path / "run"}" DATA_DEVICE=/dev/new DATA_WAS_ON=""\n' + funcs
              + 'unmark_copy() { echo "unmark_copy $*"; }\n' + PART_TAIL + call + 'echo "the run went on"\n')
    r = run_part(script, env, fstab=fstab)
    assert r.returncode == 1 and "the run went on" not in r.stdout and fstab.read_text() == before, (r.stdout, fstab.read_text())
    if step == "first mount":
        assert not state.exists() and "unmark_copy /dev/new defaults,nofail" in r.stdout, r.stdout
        assert ("FATAL=the line 'UUID=new /var/lib/dawn ext4 defaults,nofail 0 2' in /etc/fstab mounted /dev/other at /var/lib/dawn, not /dev/new, "
                "onto which Dawn's data was copied: it was taken off again, so Dawn's data stays where it was") in r.stdout, r.stdout
    elif step == "move":
        assert state.read_text().strip() == "old", r.stdout  # the old line, put back, mounted the old disk again
        assert ("FATAL=the line for /dev/new in /etc/fstab mounted /dev/other at /var/lib/dawn, not /dev/new, onto which Dawn's data was copied: "
                "it was taken off again, so Dawn's data stays on /dev/old (mounted there again; /etc/fstab is as it was)") in r.stdout, r.stdout
    else:
        # the old line, put back, finds something else too: that is taken off as well, and said
        assert not state.exists() and ("so Dawn's data stays on /dev/old (which did not mount again either: what that leaves is said below; "
                                       "/etc/fstab is as it was)") in r.stdout, r.stdout
    assert "FIX=lsblk -f shows what carries the same UUID (an image attached with losetup is detached with sudo losetup -d <it>)" in r.stdout, r.stdout
    asked = [(c, s) for c, a, s in ran(tmp_path) if c == "findmnt"]
    assert asked and all(s for _, s in asked), asked


def test_mounted_from_knows_an_image_mounted_through_a_loop_device(tmp_path: Path) -> None:
    """The sceptic, round T (MI6): with mounted_from comparing the device alone, every --data-image-mb install failed
    end to end ("mounted /dev/loop0 ... not /var/dawn-data.img ... taken off again"), and every test passed. An image
    is mounted through a loop device, whose file is the image."""
    img = tmp_path / "dawn-data.img"
    img.write_text("")
    env = stand_ins(tmp_path, findmnt="echo /dev/loop0", losetup=f'[ "$4" = /dev/loop0 ] && echo "{img}"')
    r = run_part(PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + f'mounted_from "{img}" && echo IMAGE\nmounted_from /dev/sdb1 || echo "NOT sdb1"\n'
                 + f'held_mounted_from "{img}" && echo HELD\n', env)
    assert "IMAGE" in r.stdout and "NOT sdb1" in r.stdout and "HELD" in r.stdout, r.stdout + r.stderr


def test_the_detach_advice_unmounts_what_holds_the_loop_device_first(tmp_path: Path) -> None:
    """The sceptic, round T: with the backup's partition mounted (to look at it, or by a desktop), sudo losetup -d, as
    printed, changed nothing and said nothing; the next run said the same. What of it is mounted is unmounted first,
    and what is built on it named."""
    # (the sceptic, round U: an image unlocked on it, mounted: unmounted, and its mapping removed, before the detach)
    env = stand_ins(tmp_path, lsblk='printf "/dev/loop7\\n/dev/loop7p1\\n/dev/mapper/backup\\n"',
                    findmnt='[ "$5" = /dev/mapper/backup ] && echo /media/pi/backup')
    r = run_part(PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + 'loop_detach /dev/loop7\n', env)
    assert r.stdout.strip() == "sudo umount --all-targets /dev/mapper/backup && sudo dmsetup remove backup && sudo losetup -d /dev/loop7", r.stdout
    env = stand_ins(tmp_path, lsblk='printf "/dev/loop3\\n"', findmnt="exit 1")
    assert run_part(PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + 'loop_detach /dev/loop3\n', env).stdout.strip() == "sudo losetup -d /dev/loop3"


@pytest.mark.parametrize("case", ["made by this run", "an earlier move's", "not touched by this run"])
def test_a_first_mount_that_fails_leaves_the_note_on_the_card_as_it_was(tmp_path: Path, case: str) -> None:
    """The sceptic, round S: a first mount that did not work took away the note an earlier move off the card had left,
    and the next run said nothing of the copy's age. The note is as it was before the run: gone if the run made it,
    as old as it was if the run touched it, and left alone otherwise."""
    fstab = tmp_path / "fstab"
    fstab.write_text("proc /proc proc defaults 0 0\n")
    sd = tmp_path / "sd"
    sd.mkdir()
    note = sd / ".dawn-moved-off"
    if case != "made by this run":
        note.write_text("")
        os.utime(note, (1_700_000_000.5, 1_700_000_000.5))
    env = stand_ins(tmp_path, **{**MOUNT_STAND_INS, "mountpoint": "exit 1"}, systemctl="true")
    env["STATE"] = str(tmp_path / "mounted")
    (tmp_path / "run").mkdir()
    touched = {"made by this run": 'MOVED_OFF_TOUCHED=1 MOVED_OFF_WAS=""', "an earlier move's": 'MOVED_OFF_TOUCHED=1 MOVED_OFF_WAS=1600000000.250000000',
               "not touched by this run": "MOVED_OFF_TOUCHED=0"}[case]
    if case != "not touched by this run":
        note.write_text("")  # (the run touched it: now)
    funcs = install_fns("die", "interrupted", "sig_held", "hold_signals", "release_signals", "held", "mount_data").replace("/etc/fstab", str(fstab))
    script = (PART_HEAD.format(lib=LIB, mp=sd) + f'TMP="{tmp_path / "run"}" DATA_WAS_ON="" {touched}\n' + funcs
              + 'unmark_copy() { :; }\nas_dawn() { "$@"; }\n' + PART_TAIL + 'mount_data /dev/new UUID=new "defaults,nofail"\n')
    r = run_part(script, env, fstab=fstab)
    assert r.returncode == 1 and "FATAL=/dev/new does not mount at" in r.stdout, r.stdout
    if case == "made by this run":
        assert not note.exists(), r.stdout
    else:
        assert note.exists() and note.stat().st_mtime == {"an earlier move's": 1_600_000_000.25, "not touched by this run": 1_700_000_000.5}[case], note.stat()


def test_what_runs_is_stopped_for_the_data_whatever_is_on_the_list(tmp_path: Path) -> None:
    """Security review, round S: when the early start of Dawn's units (start_after_data) failed for one of them, the
    list of the stopped kept them all, and stop_for_data, seeing a list, stopped nothing: the disk was mounted under
    the units that had started, and dawn-core ran on the SD card's copy until it restarted."""
    env = stand_ins(tmp_path, systemctl='case "$1 $2" in "is-active dawn-core"|"is-active dawn-face") echo active;; is-active*) echo inactive; exit 3;; esac')
    script = (PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + install_fns("stop_for_data")
              + 'STOPPED_FOR_DATA=(dawn-timed dawn-core)\nstop_for_data\necho "LIST ${STOPPED_FOR_DATA[*]}"\n')
    r = run_part(script, env)
    assert r.returncode == 0 and "LIST dawn-timed dawn-core dawn-face" in r.stdout, r.stdout
    assert [a for c, a, _ in ran(tmp_path) if c == "systemctl" and a.startswith("stop")] == ["stop dawn-face dawn-core"], r.stdout


def test_boot_check_keeps_64_kib_of_one_long_line(tmp_path: Path) -> None:
    """...and of a line with no end, 64 KiB at most (the sceptic, round T: MI4, its cap taken out, passed)."""
    env = stand_ins(tmp_path, e2fsck='head -c 300000 /dev/zero | tr "\\0" x; exit 4')
    r = run_part(PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + install_fns("boot_check") + 'rc=0; boot_check /dev/sdz1 || rc=$?\necho "RC $rc"\n', env)
    said = [ln for ln in r.stdout.splitlines() if ln.startswith("  e2fsck: ")]
    assert "RC 4" in r.stdout and len(said) == 1 and len(said[0]) <= len("  e2fsck: ") + 65536, (len(r.stdout), r.stdout[-200:])


@pytest.mark.parametrize("status", [4, 1])
def test_boot_check_reads_e2fsck_to_its_end_and_keeps_60_lines(tmp_path: Path, status: int) -> None:
    """Security review, round S: the cap was on what was printed, not on what was kept of e2fsck's words; and a pipe
    cut short must not end e2fsck early, nor take its status."""
    done = tmp_path / "e2fsck-done"
    env = stand_ins(tmp_path, e2fsck=f'for i in $(seq 1 5000); do echo "line $i"; done; touch "{done}"; exit {status}')
    script = PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + install_fns("boot_check") + 'rc=0; boot_check /dev/sdz1 || rc=$?\necho "RC $rc"\n'
    r = run_part(script, env)
    said = [ln for ln in r.stdout.splitlines() if ln.startswith("  e2fsck: ")]
    assert len(said) == 60 and said[0] == "  e2fsck: line 1" and said[-1] == "  e2fsck: line 60", r.stdout[-400:]
    assert done.exists() and f"RC {4 if status == 4 else 0}" in r.stdout, r.stdout[-400:]
    assert ("mended what it found" in r.stdout) is (status == 1)


def test_what_a_device_is_built_on_is_walked_in_sysfs(tmp_path: Path) -> None:
    """Security review, round U: a device-mapper device on a loop device (an image unlocked, kpartx) was a disk when
    lsblk did not answer. What a device is built on is walked in sysfs: a partition's disk, a device-mapper device's
    slaves, down to a loop device; lsblk is asked last."""
    sysfs, dev = tmp_path / "sys", tmp_path / "dev"
    for d in ("loop3/loop", "dm-0/slaves/loop3", "dm-1/slaves/loop7p1", "dm-2/slaves/sdb2", "sdb2", "dm-3/slaves/dm-0",
              "loop5/loop", "md0/slaves/loop5", "md0/md0p1", "sdc/sdc1"):
        (sysfs / d).mkdir(parents=True, exist_ok=True)
    # a partition, as the kernel has one: its own name a link to its place under its disk, with a "partition" file (the
    # sceptic, round V: that step taken out passed every test): one of an md device on a loop device, one of a disk
    for disk, part in (("md0", "md0p1"), ("sdc", "sdc1")):
        (sysfs / disk / part / "partition").write_text("1\n")
        (sysfs / part).symlink_to(sysfs / disk / part)
    dev.mkdir()
    names = ("dm-0", "dm-1", "dm-2", "dm-3", "sdb2", "md0p1", "sdc1")
    for n in names:
        (dev / n).write_text("")
    env = stand_ins(tmp_path, lsblk="exit 1")
    r = run_part(PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + f'SYSFS_BLOCK="{sysfs}"\n'
                 + "".join(f'echo "{n} [$(loop_under {dev / n})]"\n' for n in names), env)
    assert r.stdout.splitlines() == ["dm-0 [/dev/loop3]", "dm-1 [/dev/loop7]", "dm-2 []", "dm-3 [/dev/loop3]", "sdb2 []",
                                     "md0p1 [/dev/loop5]", "sdc1 []"], r.stdout


def test_a_loop_device_by_its_name_is_on_an_image_should_lsblk_not_answer(tmp_path: Path) -> None:
    """Security review, round T: lsblk not answering (the device gone between blkid's look and lsblk's), a partition
    of an attached image was a disk. A loop device, or a partition of one, is on an image by its kernel name too."""
    (tmp_path / "loop7p1").write_text("")
    (tmp_path / "by-label-x").symlink_to(tmp_path / "loop7p1")
    env = stand_ins(tmp_path, lsblk="exit 1")
    r = run_part(PART_HEAD.format(lib=LIB, mp="/var/lib/dawn")
                 + f'echo "[$(loop_under {tmp_path / "by-label-x"})] [$(loop_under {tmp_path / "loop12"})] [$(loop_under {tmp_path / "sdb1"})]"\n'
                 + f'on_image {tmp_path / "by-label-x"} && echo "ON IMAGE"\n', env)
    assert "[/dev/loop7] [/dev/loop12] []" in r.stdout and "ON IMAGE" in r.stdout, r.stdout


def test_a_data_device_on_an_image_attached_with_losetup_is_refused(tmp_path: Path) -> None:
    """Boot attaches no image with losetup: Dawn's data on one (a partition of it, say) would be missing at every boot,
    and a UUID line for it finds nothing then."""
    block = next((str(d) for d in sorted(Path("/dev").iterdir()) if d.is_block_device()), None)
    if block is None:
        pytest.skip("no block device here to stand for it")
    funcs = install_fns("die", "interrupted", "data_device")
    # (named through a link: what it names is looked at, as it is then; security review, round T: the name was, and
    # resolved after)
    link = tmp_path / "by-label-dawn"
    link.symlink_to(block)
    script = (PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + f'DATA_DEVICE="{link}"\n' + funcs + PART_TAIL
              + f'loop_under() {{ if [ "$1" = "{block}" ]; then echo /dev/loop9; fi; }}\nloop_image() {{ echo "/home/someone/disk backup.img"; }}\n'
              + 'data_device\necho "the run went on"\n')
    r = run_part(script, stand_ins(tmp_path))
    assert r.returncode == 1 and "the run went on" not in r.stdout, r.stdout
    assert (f"FATAL=--data-device {link} is on an image attached with losetup (/home/someone/disk backup.img), which boot does not attach: "
            "Dawn's data would be missing at every boot") in r.stdout, r.stdout
    assert "FIX=name a disk, or a partition on one (lsblk -f lists them); for Dawn's data on an image, --data-image-mb makes one" in r.stdout, r.stdout


def test_a_move_whose_mounts_both_fail_puts_fstab_back(tmp_path: Path) -> None:
    fstab = tmp_path / "fstab"
    before = "/dev/old /var/lib/dawn ext4 defaults,nofail 0 2\n"
    fstab.write_text(before)
    state = tmp_path / "mounted"
    state.write_text("old")
    env = stand_ins(tmp_path, **{**MOUNT_STAND_INS, "mount": "exit 32"}, systemctl="true")
    env["STATE"] = str(state)
    funcs = install_fns("die", "interrupted", "sig_held", "hold_signals", "release_signals", "held", "move_data_mount").replace("/etc/fstab", str(fstab))
    script = (PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + 'DATA_DEVICE=/dev/new DATA_WAS_ON=/dev/old\n' + funcs + PART_TAIL
              + 'move_data_mount /dev/old "UUID=new /var/lib/dawn ext4 defaults,nofail 0 2"\n')
    r = run_part(script, env, fstab=fstab)
    assert r.returncode == 1 and fstab.read_text() == before and not state.exists(), r.stdout
    assert "FATAL=/dev/new did not mount at /var/lib/dawn, so Dawn's data stays on /dev/old (which did not mount again either: what that leaves is said below; /etc/fstab is as it was)" in r.stdout


@pytest.mark.parametrize("case", ["brought up", "away", "away, no copy", "no line"])
def test_dawn_is_started_when_its_data_is_away_and_says_what_rings(tmp_path: Path, case: str) -> None:
    """One rule for a run and for boot: what /etc/fstab names is mounted first; failing that, Dawn starts, and
    dawn-core reads the copy on the SD card under it, as old as the day the data moved off the card, and writes nothing
    to it (the owner's choice after the sceptic's round-O review: its alarms ring, rather than none but the face's one
    remembered alarm, once, and on a clock without a panel, none). What rings is said, the copy there or not. Only
    with no line in /etc/fstab, when dawn-core would run on that copy and change it, is Dawn left stopped."""
    sd = tmp_path / "sd"
    sd.mkdir()
    if case != "away, no copy":
        (sd / "dawn.db").write_bytes(SQLITE)
    fstab = tmp_path / "fstab"
    fstab.write_text("proc /proc proc defaults 0 0\n" + ("" if case == "no line" else f"UUID=abcd {sd} ext4 defaults,nofail 0 2\n"))
    env = stand_ins(tmp_path, systemctl="true", mountpoint='[ -e "$STATE" ]')
    env["STATE"] = str(tmp_path / "mounted")
    up = ('touch "$STATE"; return 0' if case == "brought up" else
          'DATA_NOT_UP="/dev/sdb1, which /etc/fstab mounts there, is not there"; DATA_NOT_UP_FIX="plug it in, then run this again"; return 1')
    funcs = install_fns("warn", "fail_later", "sd_instead", "away_runs_on", "start_after_data").replace("/etc/fstab", str(fstab))
    script = (PART_HEAD.format(lib=LIB, mp=sd) + 'DATA_WAS_ON=/dev/sdb1 DATA_AWAY_SAID=""\nSTOPPED_FOR_DATA=(dawn-core dawn-timed)\n' + funcs
              + f'bring_up_fstab_data() {{ echo bring-up; printf "bring_up_fstab_data  ign=\\n" >>"$STUBLOG"; {up}; }}\nstart_after_data\nstart_after_data\necho "failures: ${{#FAILURES[@]}}"\n')
    r = run_part(script, env, fstab=fstab)
    assert r.returncode == 0 and r.stdout.count("bring-up") == 1, r.stdout  # (finish() calls it again: said once)
    starts = [a for c, a, _ in ran(tmp_path) if c == "systemctl"]
    # with a line, Dawn runs again (on the SD card's copy, read only) before the disk is looked for: blkid and boot's
    # check can take minutes (security review, round Q); with none, it is left stopped
    order = [c for c, _, _ in ran(tmp_path) if c in ("systemctl", "bring_up_fstab_data")]
    assert order == (["bring_up_fstab_data"] if case == "no line" else ["systemctl", "bring_up_fstab_data"]), order
    if case == "brought up":
        assert starts == ["start dawn-core dawn-timed"] and "failures: 0" in r.stdout, r.stdout
    elif case.startswith("away"):
        assert starts == ["start dawn-core dawn-timed"] and "failures: 1" in r.stdout, r.stdout
        said = f"ERROR: Dawn's data was on /dev/sdb1, and {sd} is not mounted now: /dev/sdb1, which /etc/fstab mounts there, is not there. Until Dawn starts with {sd} mounted, "
        if case == "away":
            # (the owner's choices after the sceptic's rounds O and Q: the old copy's alarms ring, and what is changed lasts
            # until the disk is back)
            # (as Dawn last left them there: the sceptic, round W, a run on the card since made the copy newer than the move)
            assert (said + f"it runs on a copy of its data on the SD card under {sd}, made in memory: its alarms ring as Dawn last left them "
                    "there, the day the data moved off the card or a run on the card since (one deleted on the disk since can ring: switch it off "
                    "from the phone or the face; one added there since does not), "
                    "alarms, presets and stations, the volume, the brightness and a leave changed meanwhile last until the disk is back or the Pi restarts (Dawn's database on the SD card is not written), and "
                    "the face also rings the next alarm it remembers") in r.stdout, r.stdout
        else:
            assert (said + f"it runs without its data (there is no copy of it on the SD card under {sd} to use): only the face rings, the next "
                    "alarm it remembers, once, and only where there is a panel; a clock without one rings nothing") in r.stdout, r.stdout
        assert "fix: plug it in, then run this again: that mounts it and starts Dawn on it. (To run Dawn on the copy on the SD card and change it" in r.stdout
        assert (f"sudo cp -p /etc/fstab /etc/fstab.dawn-keep, take the line for {sd} out of /etc/fstab, then sudo systemctl daemon-reload && "
                "sudo systemctl restart dawn-core") in r.stdout
    else:
        assert starts == [] and "failures: 1" in r.stdout, r.stdout
        assert (f"ERROR: Dawn's data was on /dev/sdb1, and {sd} is not mounted now, nor named in /etc/fstab: dawn-core dawn-timed are left "
                "stopped, so no alarm rings until it is. Started, Dawn would run on the copy on the SD card, as Dawn last left it there (what was "
                f"changed on /dev/sdb1 is not in it), and change it, and a reboot starts it so: with no line for {sd} in /etc/fstab, that copy is "
                "Dawn's data") in r.stdout
        # (a disk mounted there by hand had no line: a move off it whose mounts did not work puts back a file with none)
        assert (f"fix: before a reboot, give {sd} a line in /etc/fstab again: the one in /etc/fstab.dawn-bak (the file before this run changed "
                f"it), if it has one; otherwise (a disk that was mounted there by hand) one like UUID=... {sd} ext4 defaults,nofail 0 2, "
                "with the UUID that sudo blkid /dev/sdb1 shows. Then run this again: that mounts it and starts Dawn on it.") in r.stdout


@pytest.mark.parametrize(("status", "new_uuid"), [(0, True), (1, True), (2, True), (4, False), (8, False)])
def test_the_advice_for_a_uuid_of_its_own_gives_one_only_after_a_check(tmp_path: Path, status: int, new_uuid: bool) -> None:
    """The sceptic's third review: the advice was e2fsck -f X && tune2fs -U random X, and e2fsck says by its status 1
    that it mended something (a journal replayed, say), which && took for a failure: no new UUID, and no word of it.
    Now e2fsck -p mends what it safely can, and tune2fs runs after 0, 1 and 2, not after 4 and up (left as it is)."""
    out = subprocess.run(["bash", "-c", f'. "{LIB}"; new_uuid_cmd /dev/sdz1'], capture_output=True, text=True, timeout=30).stdout.strip()
    cmd, _, aside = out.partition(" (should e2fsck say RUN fsck MANUALLY")
    assert cmd == "sudo e2fsck -f -p /dev/sdz1; [ $? -lt 4 ] && sudo tune2fs -U random /dev/sdz1" and aside, out
    env = stand_ins(tmp_path, sudo='exec "$@"', e2fsck=f"exit {status}", tune2fs="exit 0")
    subprocess.run(["bash", "-c", cmd], env=env, capture_output=True, text=True, timeout=30)
    assert [c for c, _, _ in ran(tmp_path) if c != "sudo"] == (["e2fsck", "tune2fs"] if new_uuid else ["e2fsck"])


@pytest.mark.parametrize(("case", "spec", "devices", "said"), [
    ("a uuid on two disks", "UUID=abcd-1234", "/dev/sdb1 /dev/sdc1", True),
    ("a label on two disks", "LABEL=dawn-data", "/dev/sdb1 /dev/sdc1", True),
    ("a partuuid on two disks", "PARTUUID=0a1b2c3d-01", "/dev/sdb1 /dev/sdc1", True),
    ("a partlabel on two disks", "PARTLABEL=dawn", "/dev/sdb1 /dev/sdc1", True),
    ("one disk", "UUID=abcd-1234", "/dev/sdb1", False),
    ("a name", "/dev/sdb1", "/dev/sdb1 /dev/sdc1", False),
    ("the image", "/var/dawn-data.img", "", False),
    ("not mounted", "UUID=abcd-1234", "/dev/sdb1 /dev/sdc1", False),
    ("a disk and an image attached", "UUID=abcd-1234", "/dev/sdb1 /dev/loop7", False),
    ("two disks and an image attached", "UUID=abcd-1234", "/dev/sdb1 /dev/loop7 /dev/sdc1", True),
    # mounted from such an image (by hand, while the disk was away): boot mounts the disk (security review, round S)
    ("mounted from an image", "UUID=abcd-1234", "/dev/sdb1 /dev/loop7", True),
])
def test_a_uuid_on_two_disks_is_said_at_every_run_while_one_is_mounted(tmp_path: Path, case: str, spec: str, devices: str, said: bool) -> None:
    """The sceptic's third review: a copy of the data disk made with dd (an older one) plugged in beside it, and boot
    mounted either, by chance; the run that found one mounted said nothing, and Dawn ran on the older copy. Now it is
    said at every run, and which disk is mounted now; nothing is changed (which one is Dawn's, the person knows). An
    image attached with losetup (a backup of the disk, looked at) is no disk: boot does not attach it (round S)."""
    fstab = tmp_path / "fstab"
    opts = "loop,defaults,nofail" if spec.startswith("/var") else "defaults,nofail"
    fstab.write_text(f"proc /proc proc defaults 0 0\n{spec} /var/lib/dawn ext4 {opts} 0 2\n")
    env = stand_ins(tmp_path, mountpoint="exit 32" if case == "not mounted" else "exit 0",
                    blkid=f'for d in {devices}; do echo "$d"; done', findmnt=f"echo {'/dev/loop7' if case == 'mounted from an image' else '/dev/sdb1'}",
                    losetup="exit 1", lsblk='[ "${@: -1}" = /dev/loop7 ] && echo /dev/loop7')
    funcs = install_fns("warn", "data_spec_alone").replace("/etc/fstab", str(fstab))
    looped = ('loop_under() { if [ "$1" = /dev/loop7 ]; then echo /dev/loop7; fi; }\nloop_image() { if [ "$1" = /dev/loop7 ]; then echo /srv/backup.img; fi; }\n'
              if "image" in case else "")
    script = PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + looped + funcs + 'data_spec_alone\necho "warnings: ${#WARNINGS[@]}"\n'
    r = run_part(script, env, fstab=fstab)
    assert r.returncode == 0 and (f"warnings: {int(said)}" in r.stdout), r.stdout
    if case == "mounted from an image":
        assert ("/var/lib/dawn is mounted from /dev/loop7, which is on an image attached with losetup (/srv/backup.img), not from a disk, though "
                "/etc/fstab names it by UUID=abcd-1234: boot does not attach the image, so it mounts the disk that carries UUID=abcd-1234, and "
                "what Dawn changes now is on the image") in r.stdout, r.stdout
        # (what is mounted from the loop device is unmounted, and what is built on it closed, before it is detached:
        # loop_detach; the sceptic, round V: a plain umount and losetup -d only marked it, with a mapping on it)
        assert ("sudo systemctl stop dawn-face dawn-core dawn-timed dawn-dab && sudo umount --all-targets /dev/loop7 && sudo losetup -d "
                "/dev/loop7; connect the disk Dawn's data is on, and run this again") in r.stdout, r.stdout
        assert not [a for c, a, _ in ran(tmp_path) if c == "blkid"], r.stdout  # said, and nothing more looked for
        return
    assert "loop7" not in r.stdout, r.stdout
    asked = [a for c, a, _ in ran(tmp_path) if c == "blkid"]
    assert asked == ([f"-c /dev/null -o device -t {spec}"] if spec.split("=")[0] in ("UUID", "LABEL", "PARTUUID", "PARTLABEL") and case != "not mounted" else [])
    if said:
        assert (f"{spec}, which /etc/fstab mounts at /var/lib/dawn, is on more than one disk (/dev/sdb1 /dev/sdc1): which of them boot mounts is "
                "chance, and the one mounted now, /dev/sdb1, may be an old copy (one made with dd, say)") in r.stdout
        assert ("ive each one that is not Dawn's data a UUID of its own while it is not mounted (sudo e2fsck -f -p <it>; [ $? -lt 4 ] && "
                "sudo tune2fs -U random <it>") in r.stdout
        assert "should that be /dev/sdb1, first sudo systemctl stop dawn-face dawn-core dawn-timed dawn-dab && sudo umount /var/lib/dawn" in r.stdout
        # a new UUID changes no label and no partition's id (the sceptic, round O: followed for a LABEL= line, the next
        # run mounted neither disk): such a line is made to name the disk Dawn's data is on by its UUID
        kind = spec.split("=")[0]
        assert (f"A UUID of its own does not change a {kind}: put the UUID of the one Dawn's data is on (sudo blkid -s UUID -o value <it> "
                f"shows it) in the line for /var/lib/dawn in /etc/fstab, as UUID=<that> in place of {spec}, and g") in r.stdout or kind == "UUID", r.stdout
        assert ("A UUID of its own does not change" in r.stdout) is (kind != "UUID")


@pytest.mark.parametrize(("database", "said_already", "line", "warned"), [
    ("rw", "", "running, version 0.9.0, alarm engine alive\n", None),
    (None, "", "running, version 0.9.0, alarm engine alive\n", None),  # a dawn-core that does not say
    ("memory", "", "alarm engine alive, but with no database: no alarm is known (memory)", "it could not be read: no alarms are known"),
    ("ro", "", "alarm engine alive, but on its database read-only: nothing can be saved (ro)", "it could only be read: the alarms are read from it"),
    ("memory", "1", "alarm engine alive, but with no database: no alarm is known (memory)", None),  # Dawn's data away: said already
    ("away", "", "alarm engine alive, but on a copy of its data in memory, not on its database (away)", "it runs on a copy of the SD card's copy, as with Dawn's data disk away"),
    ("away", "1", "alarm engine alive, but on a copy of its data in memory, not on its database (away)", None),
    # the sceptic, round U: the copy said to be run on (it is there, and fits), but dawn-core runs with none: said
    ("memory", "1, a copy there", "alarm engine alive, but with no database: no alarm is known (memory)", "COPY NOT USED"),
    # ... and not when that copy was said to be too large for memory, before (the sceptic, round V: said all the same,
    # no test noticed)
    ("memory", "1, a copy too large", "alarm engine alive, but with no database: no alarm is known (memory)", None),
    # the dawn user's process saying anything else, terminal escapes say (security review, round O): not printed
    ("\x1b]52;c;ZXZpbA==\x07\x1b[1A\x1b[2Kmemory", "", "alarm engine alive, but not on its database (unknown)", "it could not be read: no alarms are known"),
])
def test_the_end_of_the_run_says_when_dawn_core_runs_without_its_database(tmp_path: Path, database: str | None, said_already: str, line: str, warned: str | None) -> None:
    """dawn-core answering, with its alarm engine alive, is healthy; but one without its database (unreadable, or its
    directory not the dawn user's: it runs on an empty one in memory, or read-only) said so nowhere in the run."""
    health = {"ok": True, "version": "0.9.0", "alarms_alive": True, **({"database": database} if database else {})}
    free = 1048576 if said_already.endswith("too large") else 1024 * 1048576  # (what is free in /run)
    env = stand_ins(tmp_path, curl=f"echo '{json.dumps(health)}'", hostname="echo dawn", df=f'printf "Avail\\n%s\\n" {free}')
    funcs = install_fns("warn", "fail_later", "health", "verify")
    data = tmp_path / "data"
    data.mkdir()
    if said_already.endswith(("a copy there", "a copy too large")):
        (data / "dawn.db").write_bytes(b"SQLite format 3\0" + b"\0" * 4080)
    script = (PART_HEAD.format(lib=LIB, mp=data) + f'CFG_PORT=8080 HEALTH_WAIT_S=2 INSTALLED_VERSION=0.9.0 PANEL=none DATA_AWAY_SAID="{said_already[:1]}"\n'
              + "step() { :; }\ncheck_unit() { :; }\nshow_unit() { :; }\n" + funcs + 'verify\necho "warnings: ${#WARNINGS[@]} failures: ${#FAILURES[@]}"\n')
    r = run_part(script, env)
    assert r.returncode == 0 and line in r.stdout, r.stdout
    assert f"warnings: {int(warned is not None)} failures: 0" in r.stdout, r.stdout
    assert "\x1b" not in r.stdout and "\x07" not in r.stdout
    if warned == "COPY NOT USED":
        assert (f"dawn-core runs without its data: it could not use the copy of it on the SD card under {data}, said above to be run on: no alarm "
                "is known, and only the face rings, the next alarm it remembers, once") in r.stdout, r.stdout
    elif warned:
        assert f"dawn-core runs, but not on its database in {data} as it should: {warned}" in r.stdout
        assert "Settings → Diagnostics → System → Database says why, and what to do" in r.stdout


def seed_disk(d: Path, names: list[str]) -> None:
    d.mkdir(parents=True, exist_ok=True)
    for name in names:
        if name.endswith("/"):
            (d / name.rstrip("/")).mkdir()
        elif "/" in name:
            (d / name).parent.mkdir(exist_ok=True)
            (d / name).write_text("x")
        elif name == "dawn.db=text":
            (d / "dawn.db").write_text("not a database")
        elif name.startswith("dawn.db"):
            (d / name).write_bytes(SQLITE)
        else:
            (d / name).write_text("x")


@pytest.mark.parametrize(("case", "disk", "want"), [
    ("no line", None, "1 /etc/fstab has no line for it"),
    ("missing", None, "1 SPEC, which /etc/fstab mounts there, is not there"),
    ("no ext4", ["dawn.db"], "1 DEV, which /etc/fstab mounts there, does not mount as ext4"),
    ("unfinished", ["dawn.db", ".dawn-copy-unfinished"], "1 DEV, which /etc/fstab mounts there, holds a copy of Dawn's data that did not finish"),
    ("empty", ["lost+found/", "media/"], "1 DEV, which /etc/fstab mounts there, holds nothing"),
    ("strangers", ["dawn.db", "tax-2025.pdf"], "1 DEV, which /etc/fstab mounts there, holds files that are not Dawn's data (tax-2025.pdf)"),
    ("no database", ["dawn.db=text", "media/"], "1 DEV, which /etc/fstab mounts there, holds a dawn.db that is not Dawn's database"),
    ("an empty folder", ["media/", "logos/", "x/"], "1 DEV, which /etc/fstab mounts there, holds files that are not Dawn's data (x)"),
    ("media only", ["media/song.mp3", "logos/"], "1 DEV, which /etc/fstab mounts there, holds no dawn.db, Dawn's database"),
    ("strangers and unfinished", [".dawn-copy-unfinished", "notes.txt"], "1 DEV, which /etc/fstab mounts there, holds files that are not Dawn's data (notes.txt)"),
    ("dawn's", ["dawn.db", "dawn.db-wal", "media/", "lost+found/"], "0 mounted now, from DEV"),
    ("a whole copy", ["dawn.db", ".dawn-copy-complete"], "0 mounted now, from DEV"),  # what a move cut off leaves
    ("something else mounted", ["dawn.db"], "1 what mounted there (OTHER) is not DEV, which was looked at"),
    ("dawn does not stop", ["dawn.db"], "1 dawn-core did not stop"),
    ("sd card newer", ["dawn.db"], "0 mounted now, from DEV"),
    ("the image", ["dawn.db", "media/"], "0 mounted now, from DEV"),  # mounted through a loop device, which findmnt names
    # /etc/fstab names a loop device itself, which findmnt names too, and DATA_WAS_ON the image behind it: the check
    # took the image for something else mounted there (found end to end), and the data on it was made again from the SD
    # (security review, round U: an image attached with losetup is no disk, whatever names it in the line; boot does
    # not attach it, and a /dev/disk/by-* link can point at one a user attached)
    ("a loop device by name", ["dawn.db"], "1 SPEC, which /etc/fstab mounts there, is DEV, which is on an image attached with losetup (whose file cannot be read), not a disk: boot does not attach it"),
    ("a by-uuid link to an image", ["dawn.db"], "1 SPEC, which /etc/fstab mounts there, is DEV, which is on an image attached with losetup (/srv/someones.img), not a disk: boot does not attach it"),
    # The security review: what was looked at is what is mounted, not what the line finds once more (a UUID or a label
    # on a second disk, a copy of this one, say); a UUID or label on two disks is not mounted at all; and an image
    # others than root could have written (or put in its place) is not even looked at
    ("by uuid", ["dawn.db"], "0 mounted now, from DEV"),
    ("a uuid on two disks", ["dawn.db"], "1 UUID=abcd-1234, which /etc/fstab mounts there, is on more than one disk (DEV /dev/sdz9)"),
    ("a partuuid on two disks", ["dawn.db"], "1 PARTUUID=0a1b2c3d-01, which /etc/fstab mounts there, is on more than one disk (DEV /dev/sdz9)"),
    ("a link to the disk", ["dawn.db"], "0 mounted now, from DEV"),
    ("an image others can change", ["dawn.db"], "1 DEV, which /etc/fstab mounts there, is an image that others than root could have written"),
    ("neither", ["dawn.db"], "1 DEV, which /etc/fstab mounts there, is neither a disk nor an image"),
    # The security review of round N: options of the line with which mount puts something else there than what was
    # looked at (a part of the disk further on, a directory in it, other owners or modes) are refused before any disk
    # is looked at; the options Dawn's own line has, and others like them, are not
    ("a directory in it", ["dawn.db"], "1 its line in /etc/fstab has X-mount.subdir=dawn, with which what is mounted there would not be the filesystem as this run looks at it"),
    ("further on the disk", ["dawn.db"], "1 its line in /etc/fstab has offset=1048576,sizelimit=8388608, with which"),
    # ext4 then reads the root directory through a backup superblock's group descriptors (security review, round O)
    ("a backup superblock", ["dawn.db"], "1 its line in /etc/fstab has sb=32768, with which"),
    ("other owners", ["dawn.db"], "1 its line in /etc/fstab has x-mount.Owner=dawn,X-mount.group=dawn,X-mount.mode=0777, with which"),
    ("an idmapped mount", ["dawn.db"], "1 its line in /etc/fstab has X-mount.idmap=/proc/1/ns/user, with which"),
    ("harmless options", ["dawn.db"], "0 mounted now, from DEV"),
    # The sceptic, round O: a disk with errors that boot's check (systemd-fsck: e2fsck -p) does not mend is not mounted
    # at boot; the run mounted it unchecked, and Dawn wrote on it. Boot's check is made first, where boot makes it (a
    # disk, with a pass number in its line): what boot would not mount is not mounted
    ("errors left", ["dawn.db"], "1 DEV, which /etc/fstab mounts there, has errors that the check at boot (e2fsck -p) does not mend, so boot does not mount it either"),
    ("could not be checked", ["dawn.db"], "1 DEV, which /etc/fstab mounts there, could not be checked as boot checks it (e2fsck -p ended with status 8"),
    ("mended", ["dawn.db"], "0 mounted now, from DEV"),
    ("no pass number", ["dawn.db"], "0 mounted now, from DEV"),  # boot does not check it: nor does the run
    # The sceptic, round Q: a backup image of the disk attached with losetup was mounted for the disk's UUID (F4); and a
    # sound disk mounted elsewhere was said to fail boot's check, with an advice that could not work (F5)
    ("an image attached", None, "1 UUID=abcd-1234, which /etc/fstab mounts there, is on no disk, only on an image attached with losetup: /dev/loop7 (/srv/backup.img)"),
    ("mounted elsewhere", ["dawn.db"], "1 DEV, which /etc/fstab mounts there, is mounted at /mnt/by hand\\x0aWARNING: forged already"),
    # the security review and the sceptic, round S: the unmount pasted the path (a label's space broke it, and a ;
    # ran the rest after sudo), and a FUSE mount of anyone's that names the disk as its source was taken for it
    ("a FUSE mount names it", ["dawn.db"], "0 mounted now, from DEV"),
    # security review, round T: a disk detached and attached again as an image between the look and the mount: what the
    # mount holds is looked at again, and taken off
    ("on an image once mounted", ["dawn.db"], "1 what mounted there (DEV) is on an image attached with losetup, not a disk, so it was taken off again"),
    ("a path line on an image once mounted", ["dawn.db"], "1 what mounted there (DEV) is on an image attached with losetup, not a disk, so it was taken off again"),
])
def test_what_fstab_names_is_mounted_first_only_when_it_is_dawns_data(tmp_path: Path, case: str, disk: list[str] | None, want: str) -> None:
    """bring_up_fstab_data, which runs before anything else is done with Dawn's data, and at the end of a run that
    unmounted it: it mounts what /etc/fstab names, as boot would, but only once it is known (looked at where nobody else
    can get at it) to hold Dawn's data and nothing else. The sceptical review: the installer mounted, at /var/lib/dawn,
    a disk found by a line that names it as /dev/sdX (whichever disk has that name today), and handed it to Dawn."""
    tmp_path = tmp_path.resolve()  # (the device is named with its links resolved)
    dev = tmp_path / ("loop7" if case == "a loop device by name" else "sdb1")
    other = tmp_path / "sdc1"
    sd = tmp_path / "sd"
    seed_disk(sd, ["dawn.db"])
    os.utime(sd / "dawn.db", (1_000_000, 1_000_000))
    if case != "missing":
        dev.write_text("")
    fstab = tmp_path / "fstab"
    image = case in ("the image", "an image others can change")
    two = ("a uuid on two disks", "a partuuid on two disks")
    refused = ("a directory in it", "further on the disk", "a backup superblock", "other owners", "an idmapped mount")
    spec = {"by uuid": "UUID=abcd-1234", "on an image once mounted": "UUID=abcd-1234", "a uuid on two disks": "UUID=abcd-1234", "a partuuid on two disks": "PARTUUID=0a1b2c3d-01", "an image attached": "UUID=abcd-1234",
            "a link to the disk": str(tmp_path / "by-id-usb-disk"), "a by-uuid link to an image": str(tmp_path / "by-uuid-abcd"),
            "a directory in it": "UUID=abcd-1234"}.get(case, str(dev))
    if case == "a link to the disk":
        (tmp_path / "by-id-usb-disk").symlink_to(dev)
    if case == "a by-uuid link to an image":
        (tmp_path / "by-uuid-abcd").symlink_to(dev)
    opts = {"a directory in it": "defaults,X-mount.subdir=dawn,nofail", "further on the disk": "offset=1048576,sizelimit=8388608,nofail",
            "a backup superblock": "defaults,sb=32768,nofail",
            "other owners": "defaults,x-mount.Owner=dawn,X-mount.group=dawn,X-mount.mode=0777", "an idmapped mount": "X-mount.idmap=/proc/1/ns/user,nofail",
            "harmless options": "defaults,noatime,data=journal,nofail,x-systemd.device-timeout=30s,X-mount.mkdir,loop=/dev/loop5"}.get(
        case, f"{'loop,' if image else ''}defaults,nofail")
    fstab.write_text("" if case == "no line" else f"{spec} {sd} ext4 {opts} 0 {0 if case == 'no pass number' else 2}\n")
    staged = tmp_path / "staged"
    if disk is not None:
        seed_disk(staged, disk)
    if case == "sd card newer":
        os.utime(staged / "dawn.db", (500_000, 500_000))
    state = tmp_path / "mounted"
    env = stand_ins(tmp_path, umount='/bin/rm -f "$STATE"', mount='echo "$NEWSRC" >"$STATE"',
                    findmnt='case "$*" in *--source*) [ -z "$ELSEWHERE" ] || echo "$ELSEWHERE";; *) [ -e "$STATE" ] && cat "$STATE";; esac', mountpoint='[ -e "$STATE" ]',
                    losetup='if [ "$4" = /dev/loop5 ]; then echo "$IMG"; elif [ "$4" = "$IMG" ]; then echo /srv/backing.img; else exit 1; fi')
    env.update(STATE=str(state), NEWSRC=str(other if case == "something else mounted" else "/dev/loop5" if case == "the image" else dev), IMG=str(dev),
               # (security review, round T: a newline in a label's mount point, read back, made a line of its own)
               ELSEWHERE={"mounted elsewhere": "0:0 /mnt/by\\x20hand\\x0aWARNING:\\x20forged", "a FUSE mount names it": "0:57 /home/someone/fuse"}.get(case, ""))
    # boot's check: what e2fsck -p says (with a terminal escape, as a disk's label can hold one) and its status
    (tmp_path / "bin" / "e2fsck").write_text("#!/bin/bash\n" + STAND_IN + 'printf "dawn-data: clean\\033[2K\\n"; exit "$FSCK_RC"\n')
    (tmp_path / "bin" / "e2fsck").chmod(0o755)
    env.update(FSCK_RC={"errors left": "4", "could not be checked": "8", "mended": "1", "no pass number": "12"}.get(case, "0"))
    stage = "return 1" if case == "no ext4" else f'STAGE="{staged}"; echo "staged $*"'
    stop = 'STOPPED_FOR_DATA=(dawn-core); return 1' if case == "dawn does not stop" else 'echo "stop_for_data"'
    funcs = install_fns("warn", "sd_copy_fix", "boot_check", "bring_up_fstab_data").replace("/etc/fstab", str(fstab))
    if case == "a loop device by name":
        funcs += lib_fns("src_name").replace("/dev/loop*)", f"{tmp_path}/loop*)")
    script = (PART_HEAD.format(lib=LIB, mp=sd) + 'UNFINISHED=.dawn-copy-unfinished COPIED=.dawn-copy-complete MOVED_OFF=.dawn-moved-off DATA_WAS_ON=""\n' + funcs
              + f'stage_try_mount() {{ {stage}; }}\nstop_for_data() {{ {stop}; }}\n'
              + (f'loop_under() {{ if [ -e "$STATE" ] && [ "$1" = "{dev}" ]; then echo /dev/loop7; fi; }}\n' if "on an image once mounted" in case else '')
              + (f'loop_under() {{ if [ "$1" = "{dev}" ]; then echo /dev/loop7; fi; }}\nloop_image() {{ echo /srv/someones.img; }}\n'
                 if case == "a by-uuid link to an image" else '')
              # (the disks here are plain files: what kind each stands for, whether it is root's alone, and which
              # other disks carry its UUID, are said for it)
              + f'data_kind() {{ echo "{"image" if image else "" if case == "neither" else "disk"}"; }}\n'
              + f'root_only_path() {{ {"return 1" if case == "an image others can change" else "return 0"}; }}\n'
              + f'spec_others() {{ echo "others asked for $1 beside $2" >&2; {"echo /dev/sdz9" if case in two else ":"}; }}\n'
              + ('spec_device() { return 1; }\nspec_images() { echo "/dev/loop7 (/srv/backup.img)"; }\nspec_loops() { echo /dev/loop7; }\n' if case == "an image attached" else
                 'spec_device() { case "$1" in UUID=abcd-1234|PARTUUID=0a1b2c3d-01) echo "$IMG";; *) return 1;; esac; }\nspec_images() { :; }\n')
              + 'rc=0; bring_up_fstab_data || rc=$?\necho "RESULT $rc ${DATA_NOT_UP:-mounted now, from $DATA_WAS_ON}"\necho "FIX $DATA_NOT_UP_FIX"\n')
    r = run_part(script, env, fstab=fstab)
    assert r.returncode == 0, r.stdout
    result = next(ln for ln in r.stdout.splitlines() if ln.startswith("RESULT "))[len("RESULT "):]
    assert not any(ln.startswith("WARNING: forged") for ln in r.stdout.splitlines()), r.stdout
    assert result.startswith(want.replace("SPEC", spec).replace("DEV", str(dev)).replace("OTHER", str(other))), (result, r.stdout)
    mounted_at = [a for c, a, _ in ran(tmp_path) if c == "mount"]
    if want.startswith("0") or case in ("something else mounted", "on an image once mounted", "a path line on an image once mounted"):
        # the device itself, as it was looked at, with the line's options and nosuid,nodev
        assert "stop_for_data" in r.stdout and mounted_at == [f"-t ext4 -o {opts},nosuid,nodev {dev} {sd}"], r.stdout
    else:
        assert mounted_at == [] and ("stop_for_data" not in r.stdout or case == "dawn does not stop"), r.stdout
    checked = case not in ("no line", "missing", *two, "an image others can change", "neither", *refused, "the image", "no pass number",
                           "an image attached", "mounted elsewhere", "a loop device by name", "a by-uuid link to an image")
    assert [a for c, a, _ in ran(tmp_path) if c == "e2fsck"] == ([f"-p {dev}"] if checked else []), r.stdout
    if checked:
        assert "  e2fsck: dawn-data: clean?[2K" in r.stdout and "\x1b" not in r.stdout, r.stdout
    if case in ("errors left", "could not be checked"):
        assert f"FIX sudo e2fsck -f {dev} mends what it can (it asks before each change;" in r.stdout
    if case in ("an image attached", "mounted elsewhere"):
        assert {"an image attached": "FIX connect the disk Dawn's data is on (an image attached with losetup is mounted for no such line, by a run "
                                     "or by boot: sudo losetup -d /dev/loop7 detaches it; to run Dawn on an image, the line names its path), then run this again",
                "mounted elsewhere": f"FIX unmount it there (sudo umount --all-targets {dev}), then run this again"}[case] in r.stdout, r.stdout
    if case == "a by-uuid link to an image":
        assert "FIX connect the disk Dawn's data is on, name it in that line by its UUID (lsblk -f lists them), and run this again (" in r.stdout, r.stdout
    # (and taken off indeed, not only said so: the sceptic, round U, MU1)
    if "on an image once mounted" in case:
        assert not state.exists(), r.stdout
    if case in (*two, "an image others can change", "neither", *refused, "errors left", "could not be checked", "an image attached", "mounted elsewhere",
                "a loop device by name", "a by-uuid link to an image"):
        assert "staged" not in r.stdout, r.stdout  # not looked at either
    if case in refused:
        # no disk is even looked for, and what to do is said
        assert ran(tmp_path) == [], r.stdout
        bad = opts.replace("defaults,", "").replace(",nofail", "")
        assert f"FIX take {bad} out of that line and run this again; or, if it is to stay, reboot (the Pi mounts it so at boot, and Dawn starts on it)" in r.stdout
    # which other disks carry the UUID or label is asked for every line that names one, of the device itself
    assert (f"others asked for {spec} beside {dev}" in r.stdout) is (spec.split("=")[0] in ("UUID", "PARTUUID") and case not in ("missing", *refused, "an image attached")), r.stdout
    if case in two:
        # the advice names the disk Dawn's data is on, which is not mounted, not the other (the SD card's root, say)
        # (tune2fs -U refuses a filesystem mounted since its last check, as Dawn's has been: e2fsck -f first, -p
        # mending what it safely can: test_the_advice_for_a_uuid_of_its_own_gives_one_only_after_a_check)
        assert (f"FIX give the disk Dawn's data is on a UUID of its own (while it is not mounted: sudo e2fsck -f -p <it>; [ $? -lt 4 ] && "
                f"sudo tune2fs -U random <it> (should e2fsck say RUN fsck MANUALLY, sudo e2fsck -f <it> asks what to mend; then the same again)) "
                f"and put that in the line for {sd} in /etc/fstab in place of {spec}") in r.stdout
    if case in ("empty", "unfinished"):
        assert f"FIX run this again with --data-device {dev}" in r.stdout
    assert (f"staged {dev} loop" in r.stdout) is (case == "the image") or case in ("no line", "missing", "no ext4"), r.stdout
    if case == "something else mounted":
        assert not state.exists()  # taken off again
    assert ("ran on the copy on the SD card while" in r.stdout) is (case == "sd card newer"), r.stdout
    if case == "sd card newer":
        # the sceptic's second review: dawn-core writes its database with nothing changed (events, metrics), and the
        # warning said that alarms, settings and stations had been changed
        assert "Any alarm, station or setting changed in that time was changed there" in r.stdout
        assert "(Dawn writes its database when nothing is changed too, so there may be none)" in r.stdout


def tree(d: Path) -> list[str]:
    return sorted(str(f.relative_to(d)) + ("/" if f.is_dir() else "") for f in d.rglob("*")) if d.exists() else []


@pytest.mark.parametrize(("case", "disk", "sd", "moving", "want"), [
    # The sceptical review: a copy's mark alone let a disk through both refusals, and its top was handed to the dawn
    # user and cleared (somebody's tax-2025.pdf and shared/ went)
    ("a mark does not excuse the rest", [".dawn-copy-complete", "dawn.db", "tax-2025.pdf", "shared/x"], ["dawn.db"], 0, "die holds files that are not Dawn's data"),
    ("an unfinished copy and a stranger", [".dawn-copy-unfinished", "notes.txt"], ["dawn.db"], 0, "die holds files that are not Dawn's data"),
    ("strangers", ["dawn.db", "photos/a.jpg"], ["dawn.db"], 0, "die holds files that are not Dawn's data"),
    # ...and a disk with a folder called media counted as Dawn's data
    ("media and no database", ["media/song.mp3"], ["dawn.db"], 0, "die is not Dawn's data from an earlier install (it holds media and no dawn.db"),
    ("a dawn.db that is no database", ["dawn.db=text"], ["dawn.db"], 0, "die is not Dawn's data from an earlier install (its dawn.db is not a database"),
    ("Dawn's data", ["dawn.db", "media/a.mp3"], ["dawn.db"], 0, "used"),
    ("Dawn's data, the card empty", ["dawn.db", "media/a.mp3"], [], 0, "used"),
    ("a whole copy, made again", [".dawn-copy-complete", "dawn.db", "media/old.mp3"], ["dawn.db", "media/new.mp3"], 0, "copied"),
    ("empty but for empty folders", ["lost+found/", "media/"], ["dawn.db", "media/new.mp3"], 0, "copied"),
    ("empty, the card empty too", [], [], 0, "nothing"),
    ("a move onto a disk that holds files", ["dawn.db"], ["dawn.db"], 1, "die already holds files"),
    ("a move from data with strangers", [], ["dawn.db", "notes.txt"], 1, "die Dawn's data in use, on /dev/old, holds files that are not Dawn's"),
    ("a move onto an empty disk", [], ["dawn.db", "media/new.mp3"], 1, "copied"),
    # M-B, run end to end: a move cut off by kill -9 once /etc/fstab named the new device, the new device then not
    # mounted by the next run: its whole copy (the newest data) was made again from the SD card's, months older
    ("a whole copy that /etc/fstab names", [".dawn-copy-complete", "dawn.db", "media/a.mp3"], ["dawn.db"], "0 1", "die it is not copied over from the SD card"),
    ("an unfinished copy that /etc/fstab names", [".dawn-copy-unfinished", "dawn.db"], ["dawn.db", "media/new.mp3"], "0 1", "copied"),
    ("a whole copy for a move", [".dawn-copy-complete", "dawn.db"], ["dawn.db", "media/new.mp3"], 1, "copied"),
])
def test_what_is_copied_onto_a_data_device_and_what_is_refused(tmp_path: Path, case: str, disk: list[str], sd: list[str], moving: int | str, want: str) -> None:
    """copy_data_onto, run with the disk's filesystem as a directory: a disk that holds anything that is not Dawn's is
    refused before Dawn is stopped or anything on it changes, marks or no marks; one with no Dawn's database is not
    taken for Dawn's data; a copy is made again from what Dawn runs on, marked unfinished until it is whole."""
    staged, card = tmp_path / "disk", tmp_path / "card"
    seed_disk(staged, disk)
    seed_disk(card, sd)
    before = tree(staged)
    env = stand_ins(tmp_path, chown="true", findmnt="echo /dev/old", losetup="exit 1")
    funcs = install_fns("die", "warn", "sd_copy_fix", "copy_data_onto")
    script = (PART_HEAD.format(lib=LIB, mp=card) + 'DAWN_USER=dawn UNFINISHED=.dawn-copy-unfinished COPIED=.dawn-copy-complete MOVED_OFF=.dawn-moved-off\n' + funcs
              + f'stage_mount() {{ STAGE="{staged}"; echo "staged"; }}\nstage_unmount() {{ echo "unstaged"; STAGE=""; }}\nstage_open() {{ echo "opened"; }}\n'
              + 'stop_for_data() { echo "stop_for_data"; }\nas_dawn() { "$@"; }\nDATA_NOT_UP="it does not mount" DATA_NOT_UP_FIX="see why"\n'
              + PART_TAIL + f'copy_data_onto /dev/new "" {moving}\necho "NOTE TOUCHED $MOVED_OFF_TOUCHED WAS [$MOVED_OFF_WAS]"\n')
    r = run_part(script, env)
    if want.startswith("die "):
        assert r.returncode == 1 and want[4:] in r.stdout, r.stdout
        assert "stop_for_data" not in r.stdout and tree(staged) == before, (r.stdout, tree(staged))  # refused before anything
        assert [a for c, a, _ in ran(tmp_path) if c == "chown"] == []
        return
    assert r.returncode == 0 and "unstaged" in r.stdout and "stop_for_data" in r.stdout, r.stdout
    if want in ("used", "nothing"):
        assert tree(staged) == before, tree(staged)
        assert ("are hidden under it, not copied onto it" in r.stdout) is ("dawn.db" in sd and want == "used"), r.stdout
    else:
        assert r.stdout.index("stop_for_data") < r.stdout.index("opened") < r.stdout.index("copying Dawn's data")
        assert tree(staged) == sorted({*(n for n in tree(card) if n != ".dawn-moved-off"), ".dawn-copy-complete", *(["lost+found/"] if "lost+found/" in disk else [])}), tree(staged)
        # the note the move off the card leaves there, on the card alone (the sceptic, round Q), and not for a move off a disk
        assert (".dawn-moved-off" in tree(card)) is (str(moving).split()[0] != "1") and ".dawn-moved-off" not in tree(staged)
        # (and that this run touched it, with what it was before: none here; mount_data puts it back so: the sceptic,
        # round T, found the tests set this by hand)
        assert f"NOTE TOUCHED {0 if str(moving).split()[0] == '1' else 1} WAS []" in r.stdout, r.stdout
        assert not (staged / ".dawn-copy-unfinished").exists() and not (staged / "media/old.mp3").exists()


def test_the_way_to_the_sd_cards_copy_says_what_a_restore_does() -> None:
    """The sceptic's second review: the advice for keeping what Dawn wrote on the SD card while its data partition was
    away said that only "what it changed then" would be kept, but a restore puts a backup's alarms, stations and DAB
    lists in place of all of those there are (system/backup.py). It now says so, and starts all of Dawn's units on the
    SD card's copy (which mounts nothing: see test_no_unit_hands_dawns_data_to_dawn_or_needs_it_to_start). dawn-core
    does not open that copy while /etc/fstab names a disk for it (system/datadir.py): the line comes out first, a copy
    of the file kept to put it back, and systemd reads the file without it before Dawn starts."""
    r = subprocess.run(["bash", "-c", "set -Eeuo pipefail\nDATA_MP=/var/lib/dawn\n" + install_fns("sd_copy_fix") + "sd_copy_fix /dev/sdb1\n"],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert ("sudo systemctl stop dawn-face dawn-core dawn-timed dawn-dab && sudo umount /var/lib/dawn && sudo cp -p /etc/fstab /etc/fstab.dawn-keep; "
            "take the line for /var/lib/dawn out of /etc/fstab; sudo systemctl daemon-reload && sudo systemctl start dawn-core dawn-timed dawn-dab dawn-face") in r.stdout
    assert "save a backup in Settings now (it is downloaded). Then sudo cp -p /etc/fstab.dawn-keep /etc/fstab and reboot: Dawn runs on /dev/sdb1 again" in r.stdout
    assert ("restoring that backup puts the SD card's alarms, presets and stations, and its volume, brightness and leave, in place of those on "
            "/dev/sdb1 (the settings in /etc/dawn are the same either way)") in r.stdout, r.stdout
    backup = (ROOT / "core/dawn_core/system/backup.py").read_text()
    assert "s.exec(delete(model))" in backup and 'TABLES = {"alarms": AlarmRow, "presets": PresetRow' in backup  # what that is
    router = (ROOT / "core/dawn_core/api/router_system.py").read_text()
    assert '@router.get("/backup")' in router and "dawn-backup-" in router  # downloaded: it is not under the disk's mount
    # the way to go on with the SD card's copy instead, when the data partition is not mounted
    assert ("take the line for $DATA_MP out of /etc/fstab, then sudo systemctl daemon-reload && sudo systemctl restart dawn-core"
            in function_body(INSTALL.read_text(), "sd_instead"))


def test_the_directory_on_the_sd_card_is_dawns_before_a_partition_is_mounted_over_it() -> None:
    """A first install with --data-device made /var/lib/dawn as root, mounted the partition over it, and made only the
    partition the dawn user's: with that partition missing at boot (nofail), dawn-core ran on a directory it could not
    write. The directory itself is made the dawn user's first, when nothing is mounted there (it is the SD card's
    then)."""
    text = INSTALL.read_text()
    chown = '( cd "$DATA_MP" && { mountpoint -q "$DATA_MP" || chown -h "$DAWN_USER:$DAWN_USER" .; } )'
    order = ['useradd --system', 'mkdir -p "$DATA_MP" /etc/dawn', chown,
             'if [ -n "$(fstab_line_for /etc/fstab "$DATA_MP")" ] && ! mountpoint -q "$DATA_MP" && ! bring_up_fstab_data; then',
             'if [ -n "$DATA_DEVICE" ]; then data_device', 'chown -R "$DAWN_USER:$DAWN_USER" ${DATA_OWNED:+"$DATA_OWNED"} /etc/dawn']
    at = [text.index(s) for s in order]
    assert at == sorted(at) and text.count(chown) == 1, order


@pytest.mark.parametrize(("case", "answers"), [
    ("nothing mounted", "32 32"),
    ("mounted", "0"),
    ("mounted after the first look", "32 0"),
    ("a link", ""),
    ("chown fails", "32 32"),
])
def test_the_directory_on_the_sd_card_is_changed_from_inside_it(tmp_path: Path, case: str, answers: str) -> None:
    """The security review of round N: whether anything was mounted there was asked, and then the directory changed by
    its name, so that a mount at boot (a late disk) that came between the two had the top of that disk handed to the
    dawn user. Now, when nothing is mounted there at the first look, the shell goes into the directory, asks once more
    there, and changes ".": a mount that comes before that question is seen, and one after it covers the directory the
    shell is in, which is the SD card's (as the kernel keeps it: checked end to end, as root). A disk mounted there is
    never gone into. A link there is left as it is, as chown -h left what it points to. `answers`: what mountpoint
    says, one call after the other (32: not a mount point)."""
    tmp_path = tmp_path.resolve()
    text = INSTALL.read_text()
    start = text.index("# The directory on the SD card is the dawn user's before this run mounts anything over it")
    block = text[start:text.index("\nfi\n", start) + 4]
    data = tmp_path / "data"
    if case == "a link":
        (tmp_path / "elsewhere").mkdir()
        data.symlink_to(tmp_path / "elsewhere")
    else:
        data.mkdir()
    said, count = tmp_path / "said", tmp_path / "count"
    env = stand_ins(tmp_path, mountpoint=f'n=$(( $(cat "{count}" 2>/dev/null || echo 0) + 1 )); echo "$n" >"{count}"\n'
                                         f'echo "mountpoint $* in $(pwd -P)" >>"{said}"; a=({answers}); exit "${{a[$((n - 1))]:-99}}"',
                    chown=f'echo "chown $* in $(pwd -P)" >>"{said}"; exit {1 if case == "chown fails" else 0}')
    script = f'set -Eeuo pipefail\nDATA_MP="{data}" DAWN_USER=dawn\ndie() {{ echo "DIE $1 | $2"; exit 1; }}\n{block}echo "went on"\n'
    r = subprocess.run(["bash", "-c", script], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=30)
    asked = said.read_text().splitlines() if said.exists() else []
    first, again, chown = f"mountpoint -q {data} in {tmp_path}", f"mountpoint -q {data} in {data}", f"chown -h dawn:dawn . in {data}"
    want = {"nothing mounted": [first, again, chown], "mounted": [first], "mounted after the first look": [first, again], "a link": [],
            "chown fails": [first, again, chown]}[case]
    assert asked == want, (asked, r.stdout, r.stderr)
    if case == "chown fails":
        assert r.returncode == 1 and "went on" not in r.stdout, r.stdout
        assert f"DIE {data} on the SD card could not be made the dawn user's | ls -ld {data} and dmesg | tail say why; then run this again" in r.stdout
    else:
        assert r.returncode == 0 and "went on" in r.stdout, (r.stdout, r.stderr)


def test_the_main_flow_brings_up_what_fstab_names_before_anything_else() -> None:
    text = INSTALL.read_text()
    flow = text[text.index("# Where Dawn's data is as this run begins"):text.index("\nadopt_copy\n")]
    order = ['if mountpoint -q "$DATA_MP"; then DATA_WAS_ON="$(src_name', 'for d in /run/dawn-data.* "$STAGE_ROOT"/data.*; do',
             'chmod 0700 "$STAGE_ROOT"', '! mountpoint -q "$DATA_MP" && ! bring_up_fstab_data; then',
             'if [ -n "$DATA_DEVICE" ]; then data_device', 'elif [ "$DATA_IMAGE_MB" -gt 0 ]; then data_image']
    at = [flow.index(s) for s in order]
    assert at == sorted(at), order
    # what was mounted as the run began is kept apart from where the data is later (the empty disk's warning asks it)
    assert 'if mountpoint -q "$DATA_MP"; then DATA_WAS_ON="$(src_name "$(findmnt -n -o SOURCE --mountpoint "$DATA_MP")")" DATA_AT_START="$DATA_WAS_ON"; fi' in flow
    assert text.count("DATA_AT_START=") == 2  # that, and empty before it
    # and once mounted, where the data is is known to start_after_data
    for fn in ("mount_data", "move_data_mount", "bring_up_fstab_data"):
        assert "DATA_WAS_ON=" in function_body(text, fn), fn
    # it never ends the run: finish() runs it, through start_after_data
    assert "die " not in function_body(text, "bring_up_fstab_data") and "stage_mount " not in function_body(text, "bring_up_fstab_data")


def test_the_main_flow_says_what_rings_while_dawns_disk_is_away() -> None:
    """The main flow's warning says what Dawn runs on while /etc/fstab names a disk for its data that is not mounted
    (away_runs_on: the SD card's copy, read and not written, or nothing but the face's one alarm), and that it was said
    (the end of the run says it once: test_the_end_of_the_run_says_when_dawn_core_runs_without_its_database)."""
    text = INSTALL.read_text()
    flow = text[text.index("# Where Dawn's data is as this run begins"):text.index("\nadopt_copy\n")]
    assert ('    DATA_AWAY_SAID=1\n    warn "$DATA_MP is not mounted, although /etc/fstab mounts Dawn\'s data there: $DATA_NOT_UP. $(away_runs_on)" \\\n'
            '         "$DATA_NOT_UP_FIX: that mounts it and starts Dawn on it. ($(sd_instead))"') in flow
    # nothing says any more that only the face rings while there is a copy to read, nor that the copy is not opened
    assert "is not opened while /etc/fstab names a disk there" not in text and "Dawn starts from it should" not in text
    # a UUID or a label on two disks is said at every run, once the data step has done what it does, and once Dawn runs
    # again (blkid reads every disk: a slow or failing one would keep Dawn stopped meanwhile; security review, round O)
    assert text.count("\ndata_spec_alone\n") == 1
    chain = text[text.index("\nadopt_copy\ncheck_data_fstab_line\n"):]
    assert chain.index("\nstart_after_data\n") < chain.index("\ndata_spec_alone\n") < chain.index("\nDATA_OWNED=")


@pytest.mark.parametrize("charmap", ["UTF-8", "ASCII"])
def test_what_dawns_units_wrote_reaches_root_without_terminal_escapes(tmp_path: Path, charmap: str) -> None:
    """The sceptic, rounds O and P: the end of a run that found dawn-core unhealthy printed its journal with
    journalctl -o cat, which prints what the unit wrote as it is: OSC 52, cursor up, erase line, from a process of the
    dawn user's, into root's terminal and the install log. In a UTF-8 locale it is decoded strictly, and controls (C0
    but tab and newline, DEL, C1), format characters (a bidi override), and what is not UTF-8 (bytes above U+10FFFF and
    5-byte forms, which iconv -c let through: security review, round Q) are "?"; UTF-8 text stays. Otherwise, ASCII."""
    raw = "ok \u25cf dawn-core.service \u2514\u2500 1234\tx\n\x1b]52;c;ZXZpbA==\x07\x1b[1A\x1b[2Kgone \u009b2K \x7f \u202erev end \u2192\n"
    env = stand_ins(tmp_path, systemctl=f"printf '%s' {shlex.quote(raw)}", journalctl=f"printf '%s' {shlex.quote(raw)}")
    env["LC_ALL"] = "C.UTF-8" if charmap == "UTF-8" else "C"
    (tmp_path / "raw").write_bytes(raw.encode() + b"lone \x9b, \x00, \xff, \xf4\x9b\x80\x80, \xf8\x9b\x80\x80\x80, "
                                   + "\ue000 \u0378 \U000e0041 \u2028.\n".encode())
    script = PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + install_fns("show_unit") + f'printable < "{tmp_path / "raw"}"\necho ---\nshow_unit dawn-core 40\n'
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, timeout=30)
    out = r.stdout.decode("utf-8")  # (UTF-8, or ASCII, throughout)
    assert r.returncode == 0, out
    for bad in ("\x1b", "\x07", "\u009b", "\x7f", "\x00", "\ufffd", "\u202e", "\ue000", "\u0378", "\U000e0041", "\u2028"):
        assert bad not in out, (bad, out)
    first, shown = out.split("---\n")
    if charmap == "UTF-8":
        assert first == ("ok \u25cf dawn-core.service \u2514\u2500 1234\tx\n?]52;c;ZXZpbA==??[1A?[2Kgone ?2K ? ?rev end \u2192\n"
                         "lone ?, ?, ?, ????, ?????, ? ? ? ?.\n"), first
        assert "    | ?]52;c;ZXZpbA==??[1A?[2Kgone ?2K ? ?rev end \u2192" in shown and "\u25cf dawn-core.service" in shown, shown
    else:
        assert out.isascii() and first.startswith("ok ??? dawn-core.service ?????? 1234\tx\n?]52;c;ZXZpbA==??[1A?[2Kgone "), first


@pytest.mark.parametrize(("status", "boot_mounts"), [(0, True), (1, True), (2, True), (3, True), (4, False), (8, False), (12, False), (32, False)])
def test_boot_check_is_what_boot_makes_of_a_disk(tmp_path: Path, status: int, boot_mounts: bool) -> None:
    """systemd-fsck runs e2fsck -p on a data disk with a pass number before it mounts it, and does not mount it when
    e2fsck leaves errors or cannot check (any status but 0-3): boot_check makes that check now, and says so alike
    (the sceptic, round O: the run mounted such a disk unchecked)."""
    env = stand_ins(tmp_path, e2fsck=f'echo "dawn-data: some words"; exit {status}')
    script = PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + install_fns("boot_check") + 'rc=0; boot_check /dev/sdb1 || rc=$?; echo "RC $rc"\n'
    r = run_part(script, env)
    assert [a for c, a, _ in ran(tmp_path) if c == "e2fsck"] == ["-p /dev/sdb1"]
    assert ("RC 0" in r.stdout) is boot_mounts and (boot_mounts or f"RC {status}" in r.stdout), r.stdout
    assert "  e2fsck: dawn-data: some words" in r.stdout
    assert ("mended what it found" in r.stdout) is (status in (1, 2, 3))
    # and --data-device checks so a filesystem it is to use (the line it writes has a pass number), before anything
    body = function_body(INSTALL.read_text(), "data_device")
    use = body[body.index('echo "$DATA_DEVICE holds an ext4 filesystem: it is used, not formatted"'):]
    assert use.index('boot_check "$real" || die "the filesystem on $DATA_DEVICE has errors that the check at boot (e2fsck -p) does not mend') < use.index("copy_data_onto")
    # after the refusals, as e2fsck -p mends what it safely can: a refused run changes nothing on the disk (security
    # review, round Q)
    assert body.index('die "/etc/fstab already has a line for $DATA_MP that is not this filesystem') < body.index('boot_check "$real"')
    assert body.index("uuid_alone \"$uuid\" \"$real\"; fi") < body.index('boot_check "$real"')


@pytest.mark.parametrize("what", ["a directory", "a link to a directory", "missing", "a file", "a link to nothing", "a link to a file"])
def test_something_else_where_a_directory_goes_stops_the_run_with_what_to_do(tmp_path: Path, what: str) -> None:
    """The sceptic, round O (S2): /var/lib/dawn a file. Diagnostics said to run the installer, and the installer stopped
    at mkdir, with the text for a full SD card or a read-only root. It says what is there, and what to do."""
    text = INSTALL.read_text()
    start = text.index("# Something else where a directory goes")
    block = text[start:text.index("\ndone\n", start) + 6]
    data, etc = tmp_path / "var-lib-dawn", tmp_path / "etc-dawn"
    etc.mkdir()
    (tmp_path / "a-dir").mkdir()
    (tmp_path / "a-file").write_text("x")
    if what == "a directory":
        data.mkdir()
    elif what == "a link to a directory":
        data.symlink_to(tmp_path / "a-dir")
    elif what == "a file":
        data.write_text("x")
    elif what == "a link to nothing":
        data.symlink_to(tmp_path / "nothing")
    elif what == "a link to a file":
        data.symlink_to(tmp_path / "a-file")
    block = block.replace("/etc/dawn", str(etc))
    script = f'set -Eeuo pipefail\nDATA_MP="{data}"\ndie() {{ echo "DIE $1 | $2"; exit 1; }}\n{block}echo "went on"\n'
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    if what in ("a directory", "a link to a directory", "missing"):
        assert r.returncode == 0 and "went on" in r.stdout, r.stdout + r.stderr
    else:
        assert r.returncode == 1 and "went on" not in r.stdout, r.stdout
        assert (f"DIE {data} is there, but is not a directory (a file, or a link that does not lead to one): Dawn keeps its data and settings in one | "
                f"see what it is (ls -ld {data}); if it is not wanted there, move it aside (sudo mv {data} {data}.not-a-directory) and run this again: "
                "this makes the directory") in r.stdout
    assert text.index("# Something else where a directory goes") < text.index('\nmkdir -p "$DATA_MP" /etc/dawn\n')


def test_a_disk_named_by_uuid_or_label_is_only_ever_a_block_device(tmp_path: Path) -> None:
    """The sceptic, round O (F7): findfs answered UUID=<the data disk's> from blkid's cache with an image file, a backup
    of the disk that root had once looked at with blkid; the run mounted that backup as Dawn's data, and Dawn wrote on
    it. Boot mounts /dev/disk/by-*, which udev makes for block devices alone: so does the run (spec_device)."""
    block = next((str(d) for d in sorted(Path("/dev").iterdir()) if d.is_block_device() and not d.name.startswith("loop")), None)
    if block is None:
        pytest.skip("no block device here to stand for the disk")
    backup = tmp_path / "backup.img"
    backup.write_bytes(b"\0" * 4096)
    env = stand_ins(tmp_path, blkid=f'echo "{backup}"; echo "{block}"')
    script = PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + 'echo "FOUND $(spec_device UUID=abcd-1234 || true)"\n'
    r = run_part(script, env)
    assert f"FOUND {block}\n" in r.stdout, r.stdout
    assert [a for c, a, _ in ran(tmp_path) if c == "blkid"] == ["-c /dev/null -o device -t UUID=abcd-1234"]  # never the cache
    env = stand_ins(tmp_path, blkid=f'echo "{backup}"')
    assert "FOUND \n" in run_part(script, env).stdout  # an image only: no disk
    text = INSTALL.read_text()
    assert "findfs " not in text and text.count("spec_device \"$spec\"") == 2
    # nor an image attached with losetup (a loop device: a backup of the disk, say), which boot mounts for no such line
    # (the sceptic, round Q); it is named instead
    env = stand_ins(tmp_path, blkid=f'echo "{block}"')
    looped = (PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + f'loop_under() {{ if [ "$1" = "{block}" ]; then echo /dev/loop7; fi; }}\n'
              'loop_image() { if [ "$1" = /dev/loop7 ]; then echo /srv/backup.img; fi; }\n')
    r = run_part(looped + 'echo "FOUND $(spec_device UUID=abcd-1234 || true)"\necho "IMAGES $(spec_images UUID=abcd-1234)"\n'
                 'echo "LOOPS $(spec_loops UUID=abcd-1234)"\n', env)
    assert "FOUND \n" in r.stdout and f"IMAGES {block} (/srv/backup.img)\n" in r.stdout and "LOOPS /dev/loop7\n" in r.stdout, r.stdout
    # and one attached beside the disk is no second disk (round S: it made a run refuse the disk, "on more than one
    # disk ... which of them boot mounts is chance", and advise a new UUID for it): the disk is found, and no other
    env = stand_ins(tmp_path, blkid=f'echo /dev/loop7; echo "{block}"')
    beside = (PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + 'loop_under() { if [ "$1" = /dev/loop7 ]; then echo /dev/loop7; fi; }\n'
              'loop_image() { if [ "$1" = /dev/loop7 ]; then echo /srv/backup.img; fi; }\n')
    r = run_part(beside + f'echo "FOUND $(spec_device UUID=abcd-1234)"\necho "OTHERS $(spec_others UUID=abcd-1234 {block})"\n'
                 'echo "DISKS $(spec_disks UUID=abcd-1234)"\necho "IMAGES $(spec_images UUID=abcd-1234)"\n', env)
    assert r.stdout.splitlines()[-4:] == [f"FOUND {block}", "OTHERS ", f"DISKS {block}", "IMAGES /dev/loop7 (/srv/backup.img)"], r.stdout
    # nothing found: no status that stops a run (set -e, pipefail)
    env = stand_ins(tmp_path, blkid="exit 2")
    r = run_part(PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + 'a="$(spec_disks UUID=x)"; b="$(spec_device UUID=x)"; c="$(spec_others UUID=x /dev/sda1)"\n'
                 'echo "STILL HERE [$a$b$c]"\n', env)
    assert "STILL HERE []" in r.stdout, r.stdout + r.stderr


def test_the_away_text_says_when_the_cards_copy_is_too_large_for_memory(tmp_path: Path) -> None:
    """The sceptic, round U: a copy larger than dawn-core copies into memory was said to ring its alarms, and dawn-core
    ran with none. Said before: Dawn runs without its data then, and why. The rule is db/engine.py's (security review,
    rounds V and W: the copy, what it may grow by and its journal in three quarters of what is free in /run): dawn.db and its -wal
    counted, what is free in /run (not /), 128 MiB at most; and what dawn-core's own copy takes in /run now counts as
    free (the sceptic, round V: every run while dawn-core ran on its copy called that copy too large)."""
    data = tmp_path / "data"
    data.mkdir()
    (data / "dawn.db").write_bytes(b"SQLite format 3\0" + b"\0" * (3 * 1048576))
    away = tmp_path / "away"

    def said(free: int, root: int | None = None, held: int = 0, wal: int = 0, db: int | None = None) -> str:
        away.mkdir(exist_ok=True)
        for f in away.iterdir():
            f.unlink()
        if held:
            (away / "dawn.db").write_bytes(b"\1" * held)  # (written, so that it takes its blocks)
        (data / "dawn.db-wal").unlink(missing_ok=True)
        if wal:
            (data / "dawn.db-wal").write_bytes(b"\0" * wal)
        if db is not None:
            with (data / "dawn.db").open("r+b") as f:
                f.truncate(db)
        df = f'case "$*" in *" /run") printf "Avail\\n%s\\n" {free};; *) printf "Avail\\n%s\\n" {root if root is not None else free};; esac'
        env = stand_ins(tmp_path, df=df)
        r = run_part(PART_HEAD.format(lib=LIB, mp=data) + f"AWAY_DIR={away}\n" + install_fns("away_runs_on") + "away_runs_on\n", env)
        return r.stdout

    assert "it runs on a copy of its data on the SD card" in said(100 * 1048576)
    out = said(4 * 1048576)
    assert (f"it runs without its data (the copy on the SD card under {data} is 3.0 MiB, more than is copied into memory: 0.3 MiB at most "
            "here, as the copy, what it may grow by and its journal take no more than three quarters of what is free in /run): only the face "
            "rings") in out, out
    # what is free in /run, not on /
    assert "it runs without its data" in said(4 * 1048576, root=1000 * 1048576)
    # the -wal is part of the copy: 3 MiB and 9 MiB, with 32 MiB free (10.75 MiB at most)
    assert "is 12.0 MiB, more than is copied into memory: 10.8 MiB at most" in said(32 * 1048576, wal=9 * 1048576)
    # a copy of 12 MiB with 30 MiB free in /run is too large (10 MiB at most); dawn-core's own copy of it there now, 9 MiB,
    # is free as the copy is made (at a boot): 39 MiB, 13.4 MiB at most
    assert "is 12.0 MiB, more than is copied into memory: 10.0 MiB at most" in said(30 * 1048576, wal=9 * 1048576)
    assert "it runs on a copy of its data on the SD card" in said(30 * 1048576, held=9 * 1048576, wal=9 * 1048576)
    # what else the dawn user puts there is not counted: a file of 1 MiB given 20 names, nor one not of the copy
    # (security review, round W: each name of a file was counted, and the answer was the dawn user's to choose)
    away.mkdir(exist_ok=True)
    for f in away.iterdir():
        f.unlink()
    (away / "dawn.db").write_bytes(b"\1" * 1048576)
    for i in range(20):
        os.link(away / "dawn.db", away / f"dawn.db-x{i}")
    (away / "other").write_bytes(b"\1" * 9 * 1048576)
    env = stand_ins(tmp_path, df='printf "Avail\\n%s\\n" 31457280')
    (data / "dawn.db-wal").write_bytes(b"\0" * 9 * 1048576)
    r = run_part(PART_HEAD.format(lib=LIB, mp=data) + f"AWAY_DIR={away}\n" + install_fns("away_runs_on") + "away_runs_on\n", env)
    assert "is 12.0 MiB, more than is copied into memory: 10.0 MiB at most" in r.stdout, r.stdout
    # 128 MiB at most, however much is free
    assert "is 129.0 MiB, more than is copied into memory: 128.0 MiB at most" in said(4096 * 1048576, db=129 * 1048576)
    assert "it runs on a copy of its data on the SD card" in said(4096 * 1048576, db=127 * 1048576)


@pytest.mark.skipif(os.geteuid() != 0 or not all(shutil.which(c) for c in ("losetup", "partx", "mkfs.ext4", "blkid", "lsblk")),
                    reason="needs root, losetup, partx, mkfs.ext4, blkid and lsblk")
def test_a_partition_of_an_attached_image_is_on_an_image(tmp_path: Path) -> None:
    """The security review and the sceptic, round S: loop_image read the image's name from sysfs, which the kernel keeps
    for the whole loop device alone: a partition of a whole-disk backup attached with losetup -P (as udisksctl
    loop-setup does) was taken for a disk, and mounted as Dawn's data. Every test of it stood in for loop_image, so a
    loop_image that found nothing passed them all. Here a real one: a partition table, losetup -P, ext4 on part 1."""
    img = tmp_path / "whole disk backup.img"
    with img.open("wb") as f:
        f.truncate(16 * 1024 * 1024)
        mbr = bytearray(512)
        mbr[446:462] = struct.pack("<B3sB3sII", 0, b"\0\0\0", 0x83, b"\0\0\0", 2048, 16384)
        mbr[510:512] = b"\x55\xaa"
        f.write(mbr)
    loop = subprocess.run(["losetup", "-f", "--show", "-P", str(img)], capture_output=True, text=True, timeout=30).stdout.strip()
    if not loop:
        pytest.skip("no loop device could be attached here")
    try:
        part = f"{loop}p1"
        if not Path(part).exists():
            subprocess.run(["partx", "-a", loop], capture_output=True, timeout=30)
        if not Path(part).is_block_device():
            pytest.skip("no device node for the partition here")
        subprocess.run(["mkfs.ext4", "-q", part], check=True, capture_output=True, timeout=60)
        uuid = subprocess.run(["blkid", "-c", "/dev/null", "-o", "value", "-s", "UUID", part], capture_output=True, text=True, timeout=30).stdout.strip()
        script = (f'. "{LIB}"\necho "UNDER [$(loop_under {part})] [$(loop_under {loop})]"\n'
                  f'on_image {part} && echo "ON IMAGE"\n'
                  f'echo "DISKS [$(spec_disks UUID={uuid})] DEVICE [$(spec_device UUID={uuid})]"\n'
                  f'echo "IMAGES [$(spec_images UUID={uuid})] LOOPS [$(spec_loops UUID={uuid})]"\n')
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60)
        assert f"UNDER [{loop}] [{loop}]" in r.stdout and "ON IMAGE" in r.stdout, r.stdout + r.stderr
        assert "DISKS [] DEVICE []" in r.stdout, r.stdout
        assert f"IMAGES [{part} ({img})] LOOPS [{loop}]" in r.stdout, r.stdout
    finally:
        subprocess.run(["losetup", "-d", loop], capture_output=True, timeout=30)


@pytest.mark.parametrize(("case", "said"), [("a first move", False), ("the line names it", True), ("the line taken out and kept", True),
                                           ("the line taken out, the run's own copy", True), ("a move off a disk", False),
                                           ("the line taken out, the first move's note", True), ("the note a link", False),
                                           ("the note, the card's database older", True),
                                           # the sceptic, rounds S and T: Dawn ran on the card since (the line taken out,
                                           # as the texts say for a lost disk), and a disk may have been used after that
                                           # too: the copy is dated by Dawn's last write on the card, the -wal's too
                                           ("the note, Dawn ran on the card since", True), ("the line kept, Dawn ran on the card since", True),
                                           ("the note, its -wal newer", True)])
def test_copying_the_sd_cards_copy_after_a_move_says_how_old_it_is(tmp_path: Path, case: str, said: bool) -> None:
    """The sceptic, round O (S1): once Dawn's data had moved off the card, a run that copied the SD card's copy onto a
    disk (the line's disk lost, and taken out as the refusal said; or the disk found empty) did so without a word that
    it is as old as that day. Said whenever a line names a disk for it, or did."""
    text = INSTALL.read_text()
    start = text.index("  # The copy on the SD card is Dawn's data only until the data first moves off the card.")
    block = text[start:text.index("\n  fi\n", start) + 6]
    etc = tmp_path / "etc"
    etc.mkdir()
    sd = tmp_path / "sd"
    sd.mkdir()
    line = f"UUID=abcd {sd} ext4 defaults,nofail 0 2\n"
    (etc / "fstab").write_text("proc /proc proc defaults 0 0\n" + (line if case in ("the line names it", "a move off a disk") else ""))
    if case == "the line taken out and kept":
        (etc / "fstab.dawn-keep").write_text(line)
    if case == "the line taken out, the run's own copy":
        (etc / "fstab.dawn-bak").write_text(line)
    # the note the first move off the card leaves there (the sceptic, round Q: the line taken out as the refusal said,
    # with neither .dawn-keep nor .dawn-bak, the copy went on without a word); a link there is not taken for it
    if case == "the line taken out, the first move's note":
        (sd / ".dawn-moved-off").write_text("")
    if case.startswith(("the note,", "the line kept,")):
        (sd / ".dawn-moved-off").write_text("")
        os.utime(sd / ".dawn-moved-off", (1_700_000_000, 1_700_000_000))
        (sd / "dawn.db").write_text("")
        when = 1_600_000_000 if case == "the note, the card's database older" else 1_800_000_000
        os.utime(sd / "dawn.db", (when, when))
        if case == "the note, its -wal newer":
            (sd / "dawn.db-wal").write_text("")
            os.utime(sd / "dawn.db-wal", (1_900_000_000, 1_900_000_000))
    if case == "the line kept, Dawn ran on the card since":
        (etc / "fstab.dawn-keep").write_text(line)
    if case == "the note a link":
        (tmp_path / "elsewhere").write_text("")
        (sd / ".dawn-moved-off").symlink_to(tmp_path / "elsewhere")
    moving, in_fstab = ("1" if case == "a move off a disk" else "0"), ("1" if case == "the line names it" else "0")
    # (the disk by a name that stays its own: a link in by-id; security review, round W)
    (tmp_path / "disk" / "by-id").mkdir(parents=True)
    (tmp_path / "disk" / "by-id" / "usb-Some_Disk_0123-0:0-part1").symlink_to("/dev/sdc1")
    script = (PART_HEAD.format(lib=LIB, mp=sd) + install_fns("warn") + f'dev=/dev/sdc1 moving={moving} in_fstab={in_fstab} MOVED_OFF=.dawn-moved-off\n'
              + f'DISK_BY="{tmp_path / "disk"}"\n' + block.replace("/etc/fstab", str(etc / "fstab")) + 'echo "warnings: ${#WARNINGS[@]}"\n')
    r = run_part(script, stand_ins(tmp_path, blkid='[ "${*: -1}" = /dev/sdc1 ] && echo 0a1b2c3d-4e5f-6789-abcd-ef0123456789'))
    assert r.returncode == 0 and f"warnings: {int(said)}" in r.stdout, r.stdout
    if said:
        newest = [f for f in (sd / "dawn.db-wal", sd / "dawn.db") if f.exists()]
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(max(f.stat().st_mtime for f in newest))) if newest else "when the data moved off the card"
        # (and since when what was changed on a disk is not in it: the move, by its note, whatever ran on the card since;
        # the sceptic, round U)
        note = sd / ".dawn-moved-off"
        moved = f" ({time.strftime('%Y-%m-%d %H:%M', time.localtime(note.stat().st_mtime))})" if note.is_file() and not note.is_symlink() else ""
        assert (f"what goes onto /dev/sdc1 is the copy of Dawn's data on the SD card under {sd}, as Dawn last left it there ({when}): what was "
                f"changed on a disk of its own since the data moved off the card{moved} is not in it, and an alarm deleted there since is back") in r.stdout, r.stdout
        # the fix as it can be followed once this run has put the copy on the disk, and its line in /etc/fstab (the
        # sceptic, round V: followed as it was said before, nothing moved, or the disk, holding the copy, was refused)
        # ... and what is erased after the reboot by its filesystem's UUID, the disk named then by a name that stays its
        # own (security review, round W: kernel names can swap once a second disk is connected, and the disk with the
        # newer data would have been erased)
        assert ("should a disk that Dawn's data was on since then still be readable, and its data be wanted instead of this copy's: put that "
                f"disk's line back in {etc / 'fstab'}, in place of the one for /dev/sdc1 in it (a line taken out before is in "
                f"{etc / 'fstab.dawn-keep'} if it was kept so, and the file before a run changed it in {etc / 'fstab.dawn-bak'}; otherwise write "
                f"one like UUID=... {sd} ext4 defaults,nofail 0 2, with the UUID that sudo blkid shows for that disk), connect that disk and "
                "reboot; then erase "
                "what this run put on /dev/sdc1 (sudo wipefs -a /dev/disk/by-uuid/0a1b2c3d-4e5f-6789-abcd-ef0123456789: the filesystem on "
                "/dev/sdc1 now, which holds this copy, named by its UUID, as a disk's kernel name can change at a reboot; first see with lsblk -f "
                f"that only one disk carries that UUID, and that it is not the one mounted at {sd}), and run this again "
                f"with --data-device {tmp_path / 'disk' / 'by-id' / 'usb-Some_Disk_0123-0:0-part1'}: the data moves from that disk onto it. "
                "Otherwise a backup saved since then (Settings → Backup) can be restored once Dawn runs, and puts its data in place of this "
                "copy's") in r.stdout, r.stdout
    assert "note: what goes onto" not in r.stdout, r.stdout


def test_the_copy_age_fix_for_an_image_goes_back_to_the_disk(tmp_path: Path) -> None:
    """The sceptic, round V: the fix said to run again with --data-device. Round W: for Dawn's image it said to remove
    the image and ask for one again, which does nothing while a disk is mounted there (data_image): Dawn runs on the
    disk again, and the image can go. And with no UUID and no lasting name for a disk, what to check first."""
    text = INSTALL.read_text()
    start = text.index("  # The copy on the SD card is Dawn's data only until the data first moves off the card.")
    block = text[start:text.index("\n  fi\n", start) + 6]
    sd = tmp_path / "sd"
    sd.mkdir()
    (sd / ".dawn-moved-off").write_text("")
    script = (PART_HEAD.format(lib=LIB, mp=sd) + install_fns("warn") + 'dev=/var/dawn-data.img.new moving=0 in_fstab=0 MOVED_OFF=.dawn-moved-off\n'
              + 'stat() { [ "$*" = "-c %s -- /var/dawn-data.img.new" ] && echo 67108864; }\n' + block + 'echo "warnings: ${#WARNINGS[@]}"\n')
    r = run_part(script, stand_ins(tmp_path))
    assert r.returncode == 0 and "warnings: 1" in r.stdout, r.stdout
    assert "what goes onto /var/dawn-data.img is the copy" in r.stdout and ("put that disk's line back in /etc/fstab, in place of the one for "
                                                                         "/var/dawn-data.img in it (a line taken out before is in "
                                                                         "/etc/fstab.dawn-keep if it was kept so, and the file before a run changed "
                                                                         f"it in /etc/fstab.dawn-bak; otherwise write one like UUID=... {sd} ext4 "
                                                                         "defaults,nofail 0 2, with the UUID that sudo blkid shows for that disk), "
                                                                         "connect that disk and reboot: Dawn runs on that disk's data again, and "
                                                                         "the image, which holds this copy, can be removed then (sudo rm "
                                                                         "/var/dawn-data.img). Otherwise") in r.stdout, r.stdout
    assert "--data-image-mb" not in r.stdout
    # a disk with no UUID said and no lasting name: what to check before erasing, and to name it as it is then
    script = (PART_HEAD.format(lib=LIB, mp=sd) + install_fns("warn") + 'dev=/dev/sdq1 moving=0 in_fstab=0 MOVED_OFF=.dawn-moved-off\n'
              + f'DISK_BY="{tmp_path / "nothing"}"\n' + block + 'echo "warnings: ${#WARNINGS[@]}"\n')
    r = run_part(script, stand_ins(tmp_path, blkid="exit 2"))
    assert ("then erase what this run put on /dev/sdq1 (sudo wipefs -a /dev/sdq1, once lsblk -f shows that /dev/sdq1 is still the disk this copy "
            "went onto), and run this again with --data-device and that disk's name then (lsblk -f)") in r.stdout, r.stdout


def test_a_line_for_a_disk_that_is_not_mounted_says_what_taking_it_out_means(tmp_path: Path) -> None:
    """The sceptic, round O (S1): Dawn's data on P, P lost; --data-device Q was refused for P's line, with the fix "take
    that line out". Done so, the next run copied the SD card's copy, as old as the day the data moved onto P, onto Q,
    and no word said it was old: an alarm deleted since was back. The refusal says why P was not mounted, that
    connecting P moves its data onto Q, and what taking the line out means."""
    text = INSTALL.read_text()
    device, image = function_body(text, "data_device"), function_body(text, "data_image")
    assert ('this run did not mount the disk that line names (${DATA_NOT_UP:-nothing is mounted there}). If that disk holds Dawn\'s data '
            'and can be connected: connect it and run this again as it is; it is mounted, and Dawn\'s data copied from it onto $DATA_DEVICE') in device
    assert '$(lost_disk_way "$DATA_DEVICE")"' in device and "take that line out of /etc/fstab (nothing is mounted there now)" not in device
    assert "connect it and run this again without --data-image-mb; Dawn runs on it" in image and '$(lost_disk_way "the image")"' in image
    script = PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + install_fns("lost_disk_way") + "lost_disk_way /dev/sdc1\n"
    r = run_part(script, stand_ins(tmp_path))
    assert r.returncode == 0 and r.stdout.strip() == (
        "If that disk is lost: take its line out of /etc/fstab, keeping the file as it was (sudo cp -p /etc/fstab /etc/fstab.dawn-keep "
        "first: should the disk turn up again, its line is there), and run this again. Dawn's data is then the copy on the SD card under "
        "/var/lib/dawn, as Dawn last left it there (what was changed on that disk is lost, and an alarm deleted there is back), and that is "
        "what goes onto /dev/sdc1; a backup saved since (Settings → Backup) can be restored once Dawn runs"), r.stdout


def test_a_data_device_with_the_uuid_of_dawns_own_image_is_given_a_uuid_of_its_own(tmp_path: Path) -> None:
    """Security review, round U: Dawn's data on its own image (/var/dawn-data.img, mounted at /var/lib/dawn through
    /dev/loop0), and --data-device a copy of it made with dd: the advice was to unmount /dev/loop0 and detach it, which
    takes Dawn's data away (and boot attaches it all the same, by its line). A UUID of its own for the new disk."""
    env = stand_ins(tmp_path, blkid='echo /dev/sdb1; echo /dev/loop0', findmnt="echo /dev/loop0", losetup='echo /var/dawn-data.img')
    funcs = install_fns("die", "interrupted", "uuid_alone")
    looped = 'loop_under() { if [ "$1" = /dev/loop0 ]; then echo /dev/loop0; fi; }\n'
    script = PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + looped + "DATA_DEVICE=/dev/sdb1\n" + funcs + PART_TAIL + 'uuid_alone abcd-1234 /dev/sdb1\necho went on\n'
    r = run_part(script, env)
    assert r.returncode == 1 and "went on" not in r.stdout, r.stdout
    assert ("FATAL=the filesystem on /dev/sdb1 has the same UUID (abcd-1234) as Dawn's data in use, on /var/dawn-data.img (a copy of it, made "
            "with dd, say)") in r.stdout, r.stdout
    assert "FIX=give /dev/sdb1 a UUID of its own (it is not mounted): sudo e2fsck -f -p /dev/sdb1;" in r.stdout and "losetup -d" not in r.stdout, r.stdout
    # and a disk with a UUID of its own goes on, Dawn's data on its image or not (the sceptic, round V: refusing every
    # --data-device then passed every test)
    env = stand_ins(tmp_path, blkid='echo /dev/sdb1', findmnt="echo /dev/loop0", losetup='echo /var/dawn-data.img')
    r = run_part(script, env)
    assert r.returncode == 0 and "went on\nFATAL=\n" in r.stdout, r.stdout


def test_the_detach_command_quotes_a_name_that_is_not_a_loop_devices_own(tmp_path: Path) -> None:
    """Security review, round U: a partition kpartx made has a device-mapper name, which root would paste unquoted; the
    sceptic, round U: and it is unmounted and its mapping removed, or the loop device stays."""
    env = stand_ins(tmp_path, lsblk='printf "/dev/loop4\\n/dev/mapper/loop4p1\\n/dev/mapper/odd;name\\n"',
                    findmnt='case "$5" in /dev/mapper/*) echo /mnt/x;; esac')
    r = run_part(PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + 'loop_detach /dev/loop4\n', env)
    assert r.stdout.strip() == ("sudo umount --all-targets /dev/mapper/loop4p1 && sudo umount --all-targets /dev/mapper/odd\\;name && "
                                "sudo dmsetup remove odd\\;name && sudo dmsetup remove loop4p1 && sudo losetup -d /dev/loop4"), r.stdout


@pytest.mark.parametrize("others", ["", "/dev/sdc1", "/dev/loop7"])
def test_a_data_device_whose_uuid_another_disk_carries_is_refused(tmp_path: Path, others: str) -> None:
    """...and one on an image attached with losetup (a backup of it, looked at): boot does not attach it, but the run
    mounts the disk by its line, whose UUID could find the image (security review, round S: round S let it by)."""
    env = stand_ins(tmp_path, blkid=f'echo /dev/sdb1; for d in {others}; do echo "$d"; done')
    funcs = install_fns("die", "interrupted", "uuid_alone")
    looped = 'loop_under() { if [ "$1" = /dev/loop7 ]; then echo /dev/loop7; fi; }\nloop_image() { echo /srv/backup.img; }\n'
    script = PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + looped + "DATA_DEVICE=/dev/sdb1\n" + funcs + PART_TAIL + 'uuid_alone abcd-1234 /dev/sdb1\necho went on\n'
    r = run_part(script, env)
    asked = [a for c, a, _ in ran(tmp_path) if c == "blkid"]
    assert set(asked) == {"-c /dev/null -o device -t UUID=abcd-1234"} and len(asked) == {"": 2, "/dev/sdc1": 1, "/dev/loop7": 3}[others], asked
    if others == "/dev/loop7":
        assert r.returncode == 1 and "went on" not in r.stdout, r.stdout
        assert ("FATAL=the filesystem on /dev/sdb1 has the same UUID (abcd-1234) as what is on an image attached with losetup: /dev/loop7 "
                "(/srv/backup.img) (a copy of it, say), which the mount by the line in /etc/fstab could find in its place") in r.stdout, r.stdout
        assert "FIX=detach it (sudo losetup -d /dev/loop7): boot does not attach it either; then run this again" in r.stdout, r.stdout
    elif not others:
        assert r.returncode == 0 and "went on" in r.stdout, r.stdout
    else:
        assert r.returncode == 1 and "went on" not in r.stdout, r.stdout
        assert ("FATAL=the filesystem on /dev/sdb1 has the same UUID (abcd-1234) as /dev/sdc1: whichever boot found first would be mounted "
                "as Dawn's data") in r.stdout
        assert "FIX=give /dev/sdb1 a UUID of its own (it is not mounted): sudo e2fsck -f -p /dev/sdb1; [ $? -lt 4 ] && sudo tune2fs -U random /dev/sdb1" in r.stdout


@pytest.mark.parametrize(("line", "mounted", "dawns", "want_line", "want_note"), [
    # a line Dawn wrote before 0.9: brought up to date, naming what it named; its UUID only said
    ("/dev/sda1 /var/lib/dawn ext4 defaults,noatime,data=journal 0 2", True, True,
     "/dev/sda1 /var/lib/dawn ext4 DATA_OPTS 0 2", "UUID=1234-abcd (the disk mounted there now, which holds Dawn's data) in its place"),
    ("/dev/sda1 /var/lib/dawn ext4 defaults,noatime,data=journal 0 2", True, False,
     "/dev/sda1 /var/lib/dawn ext4 DATA_OPTS 0 2", "UUID=<the UUID of the disk Dawn's data is on: lsblk -f lists them> in its place"),
    ("/dev/sda1 /var/lib/dawn ext4 defaults,noatime,data=journal 0 2", False, True,
     "/dev/sda1 /var/lib/dawn ext4 DATA_OPTS 0 2", "UUID=<the UUID of the disk Dawn's data is on: lsblk -f lists them> in its place"),
    ("/var/dawn-data.img /var/lib/dawn ext4 loop,defaults,noatime,data=journal 0 2", True, True,
     "/var/dawn-data.img /var/lib/dawn ext4 loop,DATA_OPTS 0 2", None),
    # anyone else's: left as it is, and what to put in its place said
    ("/dev/sda1 /var/lib/dawn ext4 defaults 0 2", True, True, None, "put this line in its place in /etc/fstab: /dev/sda1 /var/lib/dawn ext4 defaults,nofail,nosuid,nodev 0 2 (better still, with UUID=1234-abcd"),
])
def test_an_old_data_line_is_brought_up_to_date_without_choosing_a_disk(tmp_path: Path, line: str, mounted: bool, dawns: bool,
                                                                         want_line: str | None, want_note: str | None) -> None:
    """The sceptical review: the installer put in /etc/fstab the UUID of whatever disk an old line's /dev/sdX found, and
    it could be the wrong one. A line keeps naming what it named; the UUID is said, never written."""
    fstab = tmp_path / "fstab"
    fstab.write_text(f"proc /proc proc defaults 0 0\n{line}\n")
    data = tmp_path / "data"
    seed_disk(data, ["dawn.db"] if dawns else ["dawn.db", "photos/"])
    env = stand_ins(tmp_path, findmnt="echo /dev/sda1" if mounted else "exit 1", blkid="echo 1234-abcd", systemctl="true")
    funcs = install_fns("warn", "blk", "check_data_fstab_line").replace("/etc/fstab", str(fstab))
    text = INSTALL.read_text()
    opts = re.search(r'^DATA_OPTS="([^"]+)"$', text, re.M).group(1)
    script = PART_HEAD.format(lib=LIB, mp="/var/lib/dawn") + f'DATA_OPTS="{opts}"\n' + funcs.replace('holds_dawns_data "$DATA_MP"', f'holds_dawns_data "{data}"') + "check_data_fstab_line\n"
    r = run_part(script, env, fstab=fstab)
    assert r.returncode == 0, r.stdout
    now = fstab.read_text().splitlines()[1]
    if want_line:
        assert now == want_line.replace("DATA_OPTS", opts), now
        assert (tmp_path / "fstab.dawn-bak").read_text().splitlines()[1] == line
    else:
        assert now == line
    if want_note:
        assert want_note in r.stdout, r.stdout
    assert "UUID=1234-abcd /var/lib/dawn" not in fstab.read_text()


@pytest.mark.parametrize(("mounted", "names", "owned", "ends", "start"), [
    (False, ["dawn.db", "photos/"], True, None, ""),  # the SD card: Dawn's directory, whatever is in it
    (True, [], True, None, ""),  # a new disk, mounted by this run: nothing on it yet
    (True, ["lost+found/", "media/"], True, None, ""),
    (True, ["dawn.db", "media/", "logos/"], True, None, "/dev/sda1"),
    (True, ["dawn.db", "backups/"], False, "warn", "/dev/sda1"),  # Dawn's database and somebody's backups: Dawn's kept, nothing handed over
    (True, ["media/", "song.mp3"], False, "die", "/dev/sda1"),  # somebody's music and no database: plainly not Dawn's
    (True, ["dawn.db=text", "notes.txt"], False, "die", "/dev/sda1"),
    (True, ["media/", "logos/", "weather.json"], False, "warn", "/dev/sda1"),  # Dawn's names only, but no database: may be, may not
    # The sceptic's second review: an empty disk mounted at boot (the wrong one, found by /dev/sdX) was handed over and
    # Dawn started afresh on it with no sign at all. Handed over still (nothing on it to lose), and said, once
    (True, [], True, "empty", "/dev/sda1"),
    (True, ["lost+found/", "media/"], True, "empty", "/dev/sda1"),
    (True, ["lost+found/"], True, None, "/dev/sdb1"),  # what was mounted as the run began is not what is now (a move)
])
def test_a_disk_that_may_not_be_dawns_is_not_handed_to_dawn(tmp_path: Path, mounted: bool, names: list[str], owned: bool, ends: str | None, start: str) -> None:
    """The sceptical review and the security review: a disk mounted at /var/lib/dawn by a line that names it as /dev/sdX
    (whichever disk has that name today) was handed to the dawn user (chown -R) unless it held no dawn.db and files Dawn
    does not keep; a disk of somebody's music in a folder called media was. Only Dawn's data, or a disk with nothing on
    it yet, is made the dawn user's; one that holds nothing and was mounted as the run began is said to."""
    data = tmp_path / "data"
    seed_disk(data, names)
    if (data / "media").is_dir() and "song.mp3" in names:
        (data / "song.mp3").rename(data / "media" / "song.mp3")
        (data / "notes").write_text("x")
    text = INSTALL.read_text()
    block = text[text.index('DATA_OWNED="$DATA_MP"\n'):text.index("# config.yaml is the dawn user's file")]
    env = stand_ins(tmp_path, mountpoint="exit 0" if mounted else "exit 1", findmnt="echo /dev/sda1", losetup="exit 1", chown="true")
    script = (PART_HEAD.format(lib=LIB, mp=data) + f'DAWN_USER=dawn DATA_AT_START="{start}"\n' + install_fns("die", "warn", "fail_later", "sd_copy_fix")
              + 'as_dawn() { "$@"; }\n' + PART_TAIL.replace("trap interrupted INT TERM\n", "") + block + 'echo "went on"\n')
    r = run_part(script, env)
    chowns = [a for c, a, _ in ran(tmp_path) if c == "chown"]
    if ends == "die":
        assert r.returncode == 1 and "it is not handed to the dawn user, and the install stops here" in r.stdout and chowns == [], r.stdout
        return
    assert r.returncode == 0 and "went on" in r.stdout, r.stdout
    assert chowns == ([f"-R dawn:dawn {data} /etc/dawn"] if owned else ["-R dawn:dawn /etc/dawn"]), chowns
    assert ("it is left as it is, and what is on it is not made the dawn user's" in r.stdout) is (ends == "warn"), r.stdout
    assert ("which holds nothing: Dawn starts there afresh" in r.stdout) is (ends == "empty"), r.stdout
    assert "command not found" not in r.stdout, r.stdout
    if ends == "empty":
        out = r.stdout.replace(str(data), "/var/lib/dawn")
        assert "/var/lib/dawn is mounted from /dev/sda1, which holds nothing" in out, r.stdout
        # the sceptic's third review: "a backup saved in Settings and restored brings alarms, stations and settings over"
        # was a backup of the empty disk; what Dawn had on the SD card, under it, comes over so
        assert ("If it is, nothing needs doing. Alarms, presets and stations Dawn had in /var/lib/dawn on the SD card, if any: they are still "
                "there, under it. To see them, run Dawn on them for a while") in out, r.stdout
        assert "Dawn runs on /dev/sda1 again, and restoring that backup puts the SD card's alarms" in out


@pytest.mark.parametrize("owned", ["unset", "/var/lib/dawn", ""])
def test_a_dawn_core_that_does_not_come_up_points_at_a_disk_left_as_it_is(owned: str) -> None:
    """dawn-core cannot keep its data on a disk that was left as it is (not handed to the dawn user: DATA_OWNED set and
    empty): when it does not come up, what to put right says that first, before the usual causes. The end-of-run check
    from install.sh, run with dawn-core not answering."""
    text = INSTALL.read_text()
    funcs = "".join(function_body(text, f) for f in ("health", "check_unit", "verify"))
    funcs += re.search(r"^show_unit\(\) .*\n", text, re.M).group(0)
    owned_line = "" if owned == "unset" else f'DATA_OWNED="{owned}" DATA_MP=/var/lib/dawn DAWN_USER=dawn\n'
    script = f"""set -Eeuo pipefail
step() {{ :; }}; sleep() {{ :; }}; unit_known() {{ return 0; }}; curl() {{ return 7; }}; journalctl() {{ :; }}
warn() {{ :; }}; fail_later() {{ echo "FAIL $1"; echo "FIX $2"; }}
systemctl() {{ if [ "$1" = is-active ]; then echo active; else echo "status of $2"; fi; }}
{funcs}
CFG_PORT=8080 INSTALLED_VERSION=0.9.0 HEALTH_WAIT_S=1 PANEL=none CONFIG=/etc/dawn/config.yaml
{owned_line}verify
"""
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    fix = next(line for line in r.stdout.splitlines() if line.startswith("FIX "))
    first = "FIX first the warning that /var/lib/dawn is left as it is: dawn-core cannot keep its data on a disk that is not the dawn user's. Otherwise read those lines"
    assert fix.startswith(first if owned == "" else "FIX read those lines for the cause"), fix


def test_the_tree_is_copied_into_dawns_directory_as_dawn() -> None:
    """The security review: root's rsync --delete into /opt/dawn (the dawn user's) could be led, by a directory swapped
    for a link while it ran, to write or delete elsewhere. Root copies the tree it runs from into a directory of its own;
    the dawn user copies that into /opt/dawn."""
    text = INSTALL.read_text()
    start = text.index('if [ "$HERE" != "$DAWN_DIR" ]; then')
    block = text[start:text.index("\nfi\n", start)]
    order = ['SRC_COPY="$(mktemp -d /var/tmp/dawn-src.XXXXXX)"', 'chmod 0755 "$SRC_COPY"', 'rsync -a --chmod=a+rX "${EXCL[@]}" "$HERE"/ "$SRC_COPY"/',
             'as_dawn rsync -a --delete "${EXCL[@]}" "$SRC_COPY"/ "$DAWN_DIR"/', 'rm -rf "$SRC_COPY"; SRC_COPY=""']
    at = [block.index(s) for s in order]
    assert at == sorted(at), order
    assert [line for line in block.splitlines()[1:] if '"$DAWN_DIR"' in line and "as_dawn" not in line] == []  # root writes nothing there
    # everything in it is the dawn user's before it copies (a file root made there earlier could not be replaced)
    assert text.index('chown -R "$DAWN_USER:$DAWN_USER" "$DAWN_DIR"') < start
    assert '[ -n "$SRC_COPY" ] && rm -rf "$SRC_COPY"' in function_body(text, "finish")
    assert text.index('SRC_COPY="" DATA_WAS_ON') < text.index("trap finish EXIT")


def test_the_lock_message_says_how_to_end_an_update_that_holds_it() -> None:
    text = INSTALL.read_text()
    held = text[text.index('if [ "$rc" -eq 75 ]; then'):text.index('exit "$rc"')]
    assert "systemctl is-active --quiet dawn-update.service" in held and "sudo systemctl stop dawn-update" in held
    assert "timeout \"$FETCH_TIMEOUT_S\" sudo -u dawn git fetch" in (DEPLOY / "bin/dawn-update").read_text()


@pytest.mark.parametrize(("health", "inactive", "want"), [
    ("ok", "dawn-timed", ["WARN dawn-timed is not running (failed): the time from DAB radio does not reach chrony"]),
    ("ok", "dawn-face", ["WARN dawn-face is not running (failed): the panel shows no clock"]),
    ("ok", "", []),
    ("old", "", ["FAIL dawn-core did not come up healthy on http://127.0.0.1:8080/api/health within 2 s: no alarm will ring until it does (its state and last log lines are above)"]),
    ("down", "dawn-dab", ["FAIL dawn-core did not come up healthy on http://127.0.0.1:8080/api/health within 2 s: no alarm will ring until it does (its state and last log lines are above)",
                          "WARN dawn-dab is not running (failed): there is no DAB radio. That is as it should be while no RTL-SDR stick is plugged in, or if welle-cli did not build"]),
    # an answer with terminal escapes in it (the dawn user's process writes it): printed with them as "?"
    ("escapes", "", ["FAIL dawn-core did not come up healthy on http://127.0.0.1:8080/api/health within 2 s: no alarm will ring until it does (its state and last log lines are above)"]),
])
def test_only_dawn_core_not_coming_up_fails_the_run(health: str, inactive: str, want: list[str]) -> None:
    """The check at the end of a run, as install.sh has it, with curl, systemctl and journalctl stood in for: dawn-core
    not answering as the version just installed with its alarm engine alive fails the run (no alarm rings); any other
    unit that is not running is a warning, which the run ends "installed, with warnings" on (the CHANGELOG says so)."""
    text = INSTALL.read_text()
    funcs = "".join(function_body(text, f) for f in ("health", "check_unit", "verify"))
    funcs += re.search(r"^show_unit\(\) .*\n", text, re.M).group(0)
    bodies = {"ok": '{"alarms_alive": true, "version": "0.9.0"}', "old": '{"alarms_alive": true, "version": "0.8.0"}',
              "escapes": '{"alarms_alive": true, "version": "0.8.0"}\x1b]52;c;ZXZpbA==\x07\x1b[1A\x1b[2K'}
    script = f"""set -Eeuo pipefail
step() {{ :; }}; sleep() {{ :; }}; unit_known() {{ return 0; }}
warn() {{ echo "WARN $1"; }}; fail_later() {{ echo "FAIL $1"; }}
curl() {{ [ -n "$BODY" ] && printf '%s' "$BODY"; }}
systemctl() {{ if [ "$1" = is-active ]; then if [ "$2" = "$INACTIVE" ]; then echo failed; return 3; fi; echo active; else echo "status of $2"; fi; }}
journalctl() {{ :; }}
command() {{ if [ "$1 $2" = "-v shairport-sync" ]; then return 1; fi; builtin command "$@"; }}
{funcs}
CFG_PORT=8080 INSTALLED_VERSION=0.9.0 HEALTH_WAIT_S=2 PANEL=hdmi CONFIG=/etc/dawn/config.yaml
verify
"""
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30,
                       env={**os.environ, "BODY": bodies.get(health, ""), "INACTIVE": inactive})
    assert r.returncode == 0, r.stderr
    assert [line for line in r.stdout.splitlines() if line.startswith(("WARN ", "FAIL "))] == want, r.stdout
    assert ("NOT HEALTHY" in r.stdout) == (health != "ok")
    assert "\x1b" not in r.stdout and "\x07" not in r.stdout
    if health == "escapes":
        assert 'it answers, but not as version 0.9.0 with its alarm engine alive: {"alarms_alive": true, "version": "0.8.0"}?]52;c;ZXZpbA==??[1A?[2K' in r.stdout


def test_what_root_installs_comes_from_the_tree_it_runs() -> None:
    """Root installs sudoers, units and polkit rules from the repository. Read from the dawn user's copy (/opt/dawn),
    a file could be swapped between visudo's check and the install, or after the copy from a tree root trusts."""
    text = INSTALL.read_text()
    assert 'D="$HERE/deploy"' in text and 'D="$DAWN_DIR/deploy"' not in text
    assert '"$HERE/config/config.example.yaml"' in text and '"$HERE/core/pyproject.toml"' in text
    assert '"$DAWN_DIR/deploy/build-web.sh" "$WEB"' in text and "as_dawn env npm_config_cache" in text  # the build: as dawn


def test_put_writes_only_where_dawn_cannot() -> None:
    text = INSTALL.read_text()
    body = re.search(r"^put\(\) \{\n.*?^\}\n", text, re.S | re.M).group(0)
    assert body.index('managed_path_ok "$dst" || die') < body.index("MANAGED+=") < body.index("install -D")
    assert 'chown root:root "$dst"' in body


def test_every_file_install_sh_installs_is_one_the_updater_may_put_back() -> None:
    """managed_path_ok takes /etc (not /etc/dawn), /usr/local/bin and /boot only. Every place put, put_gen, put_text
    and write_boot_file install to, and every one added to MANAGED by hand, is in them: one elsewhere would stop the
    install (put refuses it), and is caught here first."""
    text = INSTALL.read_text()
    assert "local cur=/etc/chrony/chrony.conf " in text
    assert 'BOOTCFG=/boot/firmware/config.txt; [ -f "$BOOTCFG" ] || BOOTCFG=/boot/config.txt' in text
    assert 'CMDLINE=/boot/firmware/cmdline.txt; [ -f "$CMDLINE" ] || CMDLINE=/boot/cmdline.txt' in text
    values = {"$cur": ["/etc/chrony/chrony.conf"], "$BOOTCFG": ["/boot/firmware/config.txt", "/boot/config.txt"],
              "$CMDLINE": ["/boot/firmware/cmdline.txt", "/boot/cmdline.txt"], "$b": ["dawn-update"], "$u": ["dawn-core"]}
    found: list[str] = []
    for _, line in code_lines(text):
        for pattern in (r"^\s*put\s+\S+\s+\S+\s+(\S+)", r"^\s*put_(?:gen|text)\s+\S+\s+(\S+)", r"\bwrite_boot_file\s+(\S+)", r"\bMANAGED\+=\((\S+)\)"):
            if m := re.search(pattern, line):
                found.append(m.group(1).strip('"'))
    found = [d for d in found if d not in ("$dst", "$f")]  # put's and write_boot_file's own
    assert len(found) >= 25, found
    for dst in found:
        paths = [dst]
        for var, vals in values.items():
            paths = [p.replace(var, v) for p in paths for v in vals] if any(var in p for p in paths) else paths
        for p in paths:
            assert "$" not in p, f"{dst}: a destination with a variable this test does not know"
            assert lib("managed_path_ok", p).returncode == 0, p


def test_the_small_files_in_dawns_places_are_read_and_written_as_dawn(tmp_path: Path) -> None:
    """dawn_write and dawn_read, as install.sh defines them, with `sudo -u dawn` standing in as ourselves."""
    text = INSTALL.read_text()
    helpers = "\n".join(re.search(rf"^{f}\(\) \{{.*?\}}(?=  #|$)", text, re.M).group(0) for f in ("dawn_write", "dawn_read"))
    stub = tmp_path / "bin"
    stub.mkdir()
    (stub / "sudo").write_text('#!/bin/sh\n[ "$1" = "-u" ] && shift 2\nexec "$@"\n')
    (stub / "sudo").chmod(0o755)
    script = f"set -Eeuo pipefail\nDAWN_USER=dawn\nas_dawn() {{ sudo -u \"$DAWN_USER\" \"$@\"; }}\n{helpers}\n" + '"$@"'
    env = {**os.environ, "PATH": f"{stub}:{os.environ['PATH']}"}

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", "-c", script, "_", *args], capture_output=True, text=True, timeout=30, env=env)

    f = tmp_path / "audio-output"
    assert run("dawn_write", str(f), "usb").returncode == 0 and f.read_text() == "usb\n"
    assert run("dawn_read", str(f)).stdout == "usb\n"
    assert run("dawn_read", str(tmp_path / "missing")).stdout == "" and run("dawn_read", str(tmp_path / "missing")).returncode == 0
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    r = run("dawn_read", str(fifo))  # a FIFO with no writer: given up after 10 s, not waited on for ever
    assert r.returncode == 0 and r.stdout == ""
    (tmp_path / "long").write_text("x" * 100000 + "\n")
    assert len(run("dawn_read", str(tmp_path / "long")).stdout) <= 257


def test_nothing_is_piped_into_put() -> None:
    """put remembers what it installed (for the updater's rollback) and whether it changed. At the end of a pipeline
    it would run in a subshell and remember nothing."""
    for n, line in enumerate(INSTALL.read_text().splitlines(), 1):
        assert not re.search(r"\|\s*put(_text|_gen)?\b", line), f"line {n}: {line.strip()}"


@pytest.mark.skipif(shutil.which("visudo") is None, reason="needs visudo")
def test_sudoers_parses() -> None:
    r = subprocess.run(["visudo", "-cf", str(DEPLOY / "sudoers/dawn")], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_the_journal_rule_is_the_command_dawn_core_runs() -> None:
    """sudo matches the argument list exactly: one word of difference and the Logs page is back to memory only."""
    sudoers = (DEPLOY / "sudoers/dawn").read_text()
    rule = re.search(r"^Cmnd_Alias DAWN_LOGS = (.+)$", sudoers, re.M).group(1).split()
    assert rule[0] == "/usr/bin/journalctl" and rule[1:] == list(router_system.JOURNAL_CMD[1:])
    assert "DAWN_LOGS" in re.search(r"^dawn ALL=\(root\) NOPASSWD: (.+)$", sudoers, re.M).group(1)
    assert "systemd-journal" not in INSTALL.read_text().split("for g in ")[1].split(";")[0]  # not by reading every program's log


def test_the_kiosk_takes_its_page_and_port_from_the_configuration() -> None:
    unit = (DEPLOY / "systemd/dawn-face.service").read_text()
    face = (DEPLOY / "bin/dawn-face").read_text()
    assert "DAWN_FACE_URL=" not in unit and ":8080" not in unit
    assert "dawn_core.config.get display.kiosk_url web.port" in face


# ---- the settings reader ---------------------------------------------------------------------
def get(tmp_path: Path, text: str | None, *keys: str) -> subprocess.CompletedProcess[str]:
    cfg = tmp_path / "config.yaml"
    if text is not None:
        cfg.write_text(text)
    import sys

    return subprocess.run([sys.executable, "-I", "-m", "dawn_core.config.get", *keys], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "DAWN_CONFIG": str(cfg)})


def test_settings_are_read_as_dawn_core_reads_them(tmp_path: Path) -> None:
    """install.sh took the AirPlay name from the first `name:` line in the file and never looked at web.port."""
    text = ("bluetooth:\n  name: Speaker\ngeneral:\n  name: 'Kitchen #1: clock'\n  hostname: kitchen\nairplay:\n  name: null\n"
            "display:\n  panel: hdmi\n  rotation: 90\naudio:\n  pinned_sink: null\nweb:\n  port: 8090\n")
    r = get(tmp_path, text, "general.name", "general.hostname", "airplay.effective_name", "display.panel", "display.rotation", "audio.pinned_sink",
            "network.hotspot.enabled", "web.port")
    assert r.returncode == 0 and r.stderr == ""
    assert r.stdout.splitlines() == ["Kitchen #1: clock", "kitchen", "Kitchen #1: clock", "hdmi", "90", "", "true", "8090"]
    r = get(tmp_path, text.replace("airplay:\n  name: null", "airplay:\n  name: Bedroom"), "airplay.effective_name")
    assert r.stdout == "Bedroom\n"
    assert get(tmp_path / "nowhere", None, "web.port", "display.kiosk_url").stdout == "8080\nhttp://127.0.0.1:8080/face\n"  # no file: the defaults


def test_a_file_with_a_mistake_gives_the_values_in_use_and_says_so(tmp_path: Path) -> None:
    r = get(tmp_path, "general:\n  name: Dawn\nweb:\n  port: 99999\n  auth:\n    pin: '4321'\n", "general.name", "web.port")
    assert r.returncode == 0 and r.stdout == "Dawn\n8080\n"
    assert "web" in r.stderr and "4321" not in r.stderr and "4321" not in r.stdout and len(r.stderr.splitlines()) == 1


@pytest.mark.parametrize("key", ["web.auth.pin", "network.hotspot.password", "web", "general", "__class__", "", "web.port; id"])
def test_only_the_named_settings_are_answered(tmp_path: Path, key: str) -> None:
    r = get(tmp_path, "web:\n  auth:\n    pin: '4321'\nnetwork:\n  hotspot:\n    password: hunter2hunter2\n", "web.port", key)
    assert r.returncode == 2 and r.stdout == "" and "4321" not in r.stderr and "hunter2" not in r.stderr


def test_a_value_is_one_line() -> None:
    assert config_get.as_line("a\nb\r\x1b[31mc") == "a b  [31mc" and config_get.as_line(None) == "" and config_get.as_line(True) == "true"
    assert config_get.as_line(False) == "false" and config_get.as_line(8080) == "8080" and config_get.as_line("  x ") == "x"


# ---- app-side fixes that came out of the same review -------------------------------------------
async def test_a_ublox_receiver_on_usb_is_seen(tmp_path: Path, monkeypatch) -> None:
    """diagnostics/host.py imports hw.gps_on_usb for the GPS's presence; the function was gone and the ImportError
    swallowed (by timesync), so the answer was always no. Asked here as timesync asks it: through the host."""
    from dawn_core.diagnostics.host import Host

    for name, vid in (("1-1", "0bda"), ("1-2", "1546"), ("usb1", "1d6b")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "idVendor").write_text(vid + "\n")
    monkeypatch.setattr(hw.gps_on_usb, "__defaults__", (str(tmp_path),))  # the sysfs it reads
    host = Host(None)  # type: ignore[arg-type]  # (gps_on_usb needs no context)
    assert await host.gps_on_usb() is True
    (tmp_path / "1-2" / "idVendor").write_text("0403\n")
    assert await host.gps_on_usb() is False
    assert hw.gps_on_usb(str(tmp_path / "missing")) is False


@pytest.mark.parametrize(("env", "armed"), [({}, False), ({"WATCHDOG_USEC": "60000000"}, True), ({"WATCHDOG_USEC": "0"}, False),
                                            ({"WATCHDOG_USEC": "x"}, False), ({"WATCHDOG_USEC": "60000000", "WATCHDOG_PID": "1"}, False)])
def test_when_systemd_expects_keepalives(monkeypatch, env: dict[str, str], armed: bool) -> None:
    for k in ("WATCHDOG_USEC", "WATCHDOG_PID"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert sysinfo.watchdog_armed() is armed
    monkeypatch.setenv("WATCHDOG_USEC", "60000000")
    monkeypatch.setenv("WATCHDOG_PID", str(os.getpid()))
    assert sysinfo.watchdog_armed() is True


async def test_the_journal_is_asked_once_in_a_while_and_by_one_request_at_a_time(monkeypatch) -> None:
    """Each ask starts sudo and journalctl as root, and sudo logs a few lines of its own into dawn-core's journal: a
    page that polls, or a client that keeps asking, must not start one for every request."""
    import asyncio

    calls: list[list[str]] = []

    async def fake(cmd: list[str]) -> list[str]:
        calls.append(cmd)
        await asyncio.sleep(0.05)
        return [f"line {len(calls)}"]

    monkeypatch.setattr(router_system, "_journal", fake)
    monkeypatch.setattr(router_system, "_journal_last", (float("-inf"), []))
    got = await asyncio.gather(*(router_system._journal_cached("sudo") for _ in range(20)))
    assert got == [["line 1"]] * 20 and calls == [["sudo", "-n", *router_system.JOURNAL_CMD]]
    assert await router_system._journal_cached("sudo") == ["line 1"] and len(calls) == 1  # within the 5 s
    monkeypatch.setattr(router_system, "_journal_last", (float("-inf"), []))  # ...and once they have passed
    assert await router_system._journal_cached("sudo") == ["line 2"] and len(calls) == 2


async def test_a_journalctl_that_takes_too_long_is_read_to_its_end_and_not_left_stuck(monkeypatch) -> None:
    """The security review of 0.9.0: on a timeout dawn-core cannot kill sudo's journalctl (it is root's), and when
    nothing read its output any more it stopped on the full pipe for good. Here a child that cannot be killed (as
    sudo's) answers late with more than the pipe and asyncio's buffer hold: it must still end."""
    import asyncio
    import signal

    started: list[asyncio.subprocess.Process] = []
    real_exec = asyncio.create_subprocess_exec

    async def exec_(*args, **kw):
        started.append(await real_exec(*args, **kw))
        return started[-1]

    def no_kill(self) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", exec_)
    monkeypatch.setattr(asyncio.subprocess.Process, "kill", no_kill)
    monkeypatch.setattr(router_system, "JOURNAL_WAIT_S", 0.3)
    monkeypatch.setattr(router_system, "_journal_late", set())
    late = [sys.executable, "-c", "import sys, time; time.sleep(1); sys.stdout.write('x' * 1_000_000); sys.stdout.flush()"]
    try:
        assert await router_system._journal(late) == []
        assert len(started) == 1 and len(router_system._journal_late) == 1
        assert await asyncio.wait_for(started[0].wait(), 15) == 0  # it ends: it used to stay blocked on the pipe for ever
        await asyncio.wait_for(asyncio.gather(*router_system._journal_late), 5)
        # gather() finishes at once for a task that is done already (Python 3.12 and later), before that task's own
        # done callbacks (the discard) have run: they run at the loop's next turn
        await asyncio.sleep(0)
        assert not router_system._journal_late
    finally:
        for p in started:
            if p.returncode is None:
                os.kill(p.pid, signal.SIGKILL)


async def test_no_journalctl_is_started_beside_one_that_has_not_ended(monkeypatch) -> None:
    """...and while such a run is still going, none is started beside it: the last answer is given again."""
    import asyncio

    calls: list[list[str]] = []

    async def fake(cmd: list[str]) -> list[str]:
        calls.append(cmd)
        return ["new"]

    going = asyncio.create_task(asyncio.sleep(30))
    monkeypatch.setattr(router_system, "_journal", fake)
    monkeypatch.setattr(router_system, "_journal_late", {going})
    monkeypatch.setattr(router_system, "_journal_last", (float("-inf"), ["old"]))
    assert await router_system._journal_cached("sudo") == ["old"] and calls == []
    going.cancel()
    router_system._journal_late.clear()
    assert await router_system._journal_cached("sudo") == ["new"] and len(calls) == 1


async def test_without_the_sudo_rule_journalctl_is_asked_directly(monkeypatch) -> None:
    calls: list[list[str]] = []

    async def fake(cmd: list[str]) -> list[str]:
        calls.append(cmd)
        return [] if cmd[0] == "sudo" else ["direct"]

    monkeypatch.setattr(router_system, "_journal", fake)
    monkeypatch.setattr(router_system, "_journal_last", (float("-inf"), []))
    assert await router_system._journal_cached("sudo") == ["direct"] and calls[1] == list(router_system.JOURNAL_CMD)


async def test_journal_lines_or_none() -> None:
    assert await router_system._journal(["sh", "-c", "echo one; echo two"]) == ["one", "two"]
    assert await router_system._journal(["sh", "-c", "echo denied >&2; exit 1"]) == []
    assert await router_system._journal(["sh", "-c", "exit 0"]) == []
    assert await router_system._journal(["/nonexistent/journalctl"]) == []
    assert router_system.JOURNAL_CMD == ("journalctl", "-u", "dawn-core", "-u", "dawn-dab", "-u", "dawn-timed", "-n", "2000", "--no-pager", "-o", "short-iso")
