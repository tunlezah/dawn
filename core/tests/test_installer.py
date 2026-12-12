"""The installer: deploy/install.sh's helpers (deploy/install-lib.sh), run one at a time with bash on files in a
temporary directory; the settings reader it asks (dawn_core.config.get); and what can be checked of install.sh and
the files it installs without being root on a Pi. The updater's rollback of system files is in test_update.py."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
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
    """chown -R changes a link itself and never follows it; a plain chown follows. The one plain chown is of the
    root of a filesystem this run made, at a mount point under /run that only root can reach."""
    plain = [(n, ln.strip()) for n, ln in code_lines(INSTALL.read_text()) if re.search(r"\bchown (?!-R)", ln)]
    assert [ln for _, ln in plain] == ['if [ -f "$dst" ] && cmp -s "$src" "$dst"; then chown root:root "$dst"; chmod "$mode" "$dst"; return 0; fi',
                                       'chown "$DAWN_USER:$DAWN_USER" "$stage"'], plain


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
def test_a_ublox_receiver_on_usb_is_seen(tmp_path: Path) -> None:
    """diagnostics/host.py imports hw.gps_on_usb for the GPS's presence; the function was gone and the ImportError
    swallowed, so the answer was always no."""
    for name, vid in (("1-1", "0bda"), ("1-2", "1546"), ("usb1", "1d6b")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "idVendor").write_text(vid + "\n")
    assert hw.gps_on_usb(str(tmp_path)) is True
    (tmp_path / "1-2" / "idVendor").write_text("0403\n")
    assert hw.gps_on_usb(str(tmp_path)) is False and hw.gps_on_usb(str(tmp_path / "missing")) is False
    from dawn_core.diagnostics import host

    assert "gps_on_usb" in host.__dict__.get("RealHost", host).__dict__ or hasattr(hw, "gps_on_usb")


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
