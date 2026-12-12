"""Regression tests for the security review of December 2026 (DAWN-01 ...). Each one failed on the code as reviewed.

The web tests talk to the app at the ASGI level with the path a server hands over (percent-decoded, not tidied):
httpx would normalise `..` away before the request left, which is what a browser does and an attacker does not."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import unquote

import pytest
import yaml
from httpx import ASGITransport, AsyncClient

from dawn_core.app import create_app, file_under
from dawn_core.config import ConfigManager
from dawn_core.config.loader import dump_config
from dawn_core.config.schema import NAME_MAX, DawnConfig, clean_device_name

ROOT = Path(__file__).resolve().parents[2]
LAN = ("192.168.1.50", 50000)


async def raw_get(app, target: str, client: tuple[str, int] = LAN) -> tuple[int, bytes, dict[str, str]]:
    """GET `target` exactly as written on the request line (what curl --path-as-is or a script sends)."""
    raw = target.split("?", 1)[0]
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
             "path": unquote(raw), "raw_path": raw.encode(), "query_string": b"", "root_path": "",
             "headers": [(b"host", b"dawn.local:8080")], "client": client, "server": ("192.168.1.42", 8080)}
    status, headers, body = 0, {}, b""
    asked, done = False, asyncio.Event()

    async def receive():
        nonlocal asked
        if asked:  # the middleware listens for a disconnect while the response goes out: there is none until it has
            await done.wait()
            return {"type": "http.disconnect"}
        asked = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        nonlocal status, headers, body
        if message["type"] == "http.response.start":
            status = message["status"]
            headers = {k.decode().lower(): v.decode() for k, v in message["headers"]}
        elif message["type"] == "http.response.body":
            body += message.get("body", b"")
            if not message.get("more_body"):
                done.set()

    await app(scope, receive, send)
    return status, body, headers


@pytest.fixture()
def web_root(tmp_path: Path) -> Path:
    """A built web UI, with files next to it that it must never serve."""
    dist = tmp_path / "site" / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "face").mkdir()
    (dist / "index.html").write_text("<!doctype html><title>control</title>")
    (dist / "face" / "index.html").write_text("<!doctype html><title>face</title>")
    (dist / "assets" / "app.js").write_text("console.log('app')")
    (dist / "extra.txt").write_text("a file of the web UI")
    (dist / "favicon.svg").write_text("<svg/>")
    (tmp_path / "site" / "secret.txt").write_text("TOP-SECRET")
    (tmp_path / "site" / "dist-other").mkdir()  # a sibling whose name starts like the root's
    (tmp_path / "site" / "dist-other" / "secret.txt").write_text("TOP-SECRET")
    return dist


@pytest.fixture()
async def app(tmp_config: Path, web_root: Path):
    tmp_config.write_text(tmp_config.read_text() + f"web:\n  static_dir: {web_root}\n")
    a = create_app(ConfigManager(tmp_config, poll_s=10))
    async with a.router.lifespan_context(a):
        yield a


def client(app, addr: tuple[str, int] = LAN, **headers: str) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app, client=addr), base_url="http://dawn.local:8080", headers={"X-Dawn-Client": "1", **headers})


# ---- DAWN-02: the web UI's fallback route ---------------------------------------------------------------------------
async def test_spa_fallback_never_leaves_the_web_root(app, web_root: Path, tmp_config: Path) -> None:
    secret = web_root.parent / "secret.txt"
    index = (web_root / "index.html").read_bytes()
    pages = (index, (web_root / "face" / "index.html").read_bytes())  # all an attempt may get: the app itself
    os.symlink(secret, web_root / "link.txt")  # a link out of the root is not followed either
    depth = "../" * (len(web_root.parts) + 2)
    attempts = [
        f"/{secret}",  # "//tmp/.../secret.txt": an absolute path replaces the root in a pathlib join
        f"//{secret}",
        "/../secret.txt",
        "/..%2fsecret.txt",
        "/%2e%2e/secret.txt",
        "/%2e%2e%2fsecret.txt",
        "/assets/../../secret.txt",
        "/face/../../secret.txt",
        "/../dist-other/secret.txt",
        f"/{depth}etc/passwd",
        f"/{depth.replace('/', '%2f')}etc/passwd",
        "//etc/passwd",
        f"/{tmp_config}",  # the config file itself: the PIN lives there
        "/link.txt",
        "/extra.txt%00",
        "/" + "a" * 5000,
    ]
    for target in attempts:
        status, body, _ = await raw_get(app, target)
        assert b"TOP-SECRET" not in body and b"root:" not in body and b"timezone" not in body, target
        assert status == 404 or (status == 200 and body in pages), (target, status)
    # the UI itself is served as before: its files, and the app for any route of its own
    assert (await raw_get(app, "/extra.txt"))[1] == b"a file of the web UI"
    assert (await raw_get(app, "/assets/app.js"))[1] == b"console.log('app')"
    assert (await raw_get(app, "/favicon.svg"))[1] == b"<svg/>"
    assert b"face" in (await raw_get(app, "/face"))[1] and b"face" in (await raw_get(app, "/face/anything"))[1]
    for route in ("/", "/alarms", "/settings/wifi", "/index.html", "/assets"):
        status, body, _ = await raw_get(app, route)
        assert status == 200 and body == index, route
    assert (await raw_get(app, "/api/nope"))[0] == 404 and (await raw_get(app, "/ws"))[0] == 404


def test_file_under_only_names_files_inside_the_root(tmp_path: Path) -> None:
    root = (tmp_path / "root").resolve()
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "a.txt").write_text("a")
    (tmp_path / "out.txt").write_text("out")
    assert file_under(root, "sub/a.txt") == root / "sub" / "a.txt"
    assert file_under(root, "sub/../sub/a.txt") == root / "sub" / "a.txt"  # dots that stay inside are fine
    for bad in ("../out.txt", str(tmp_path / "out.txt"), "/etc/passwd", "sub", "", "nope.txt", "sub/a.txt\x00", "sub/../../out.txt"):
        assert file_under(root, bad) is None, bad


async def test_a_symlink_loop_in_the_web_root_is_not_an_error(app, web_root: Path, monkeypatch) -> None:
    os.symlink("loop-b", web_root / "loop-a")
    os.symlink("loop-a", web_root / "loop-b")
    assert file_under(web_root.resolve(), "loop-a") is None
    status, body, _ = await raw_get(app, "/loop-a")
    assert status == 200 and body == (web_root / "index.html").read_bytes()

    def resolve(self, strict=False):  # what Path.resolve() does with a loop before Python 3.13 (the Pi has 3.11)
        raise RuntimeError(f"Symlink loop from {self}")

    monkeypatch.setattr(Path, "resolve", resolve)
    assert file_under(web_root, "loop-a") is None


# ---- DAWN-01: the device name is data ---------------------------------------------------------------------------------
GOOD_NAMES = ["Dawn", "Bedroom clock", "Mark's clock", "Kids & co", "a/b|c", "Zoë's Wecker", "réveil ☀️ 🌅", "Dawn (sim)", "#1", "100%", "x" * NAME_MAX, "$(id)", "`id`", "'quoted'",
              "' " * 31 + "'"]  # 63 characters, 128 once YAML has doubled the quotes
BAD_NAMES = ['Bedroom"; x', "back\\slash", "two\nlines", "tab\there", "bell\x07", "esc\x1b[0m", "n\x85el", "s\u2028ep", "x" * (NAME_MAX + 1), "", "   ", "\ufeffbom"]


async def test_names_are_validated_by_the_api(app) -> None:
    async with client(app) as c:
        for name in GOOD_NAMES:
            r = await c.patch("/api/config", json={"general": {"name": name}, "airplay": {"name": name}, "bluetooth": {"name": name}})
            assert r.status_code == 200, (name, r.text)
            cfg = (await c.get("/api/config")).json()
            assert cfg["general"]["name"] == cfg["airplay"]["name"] == cfg["bluetooth"]["name"] == name
        for name in BAD_NAMES:
            assert (await c.patch("/api/config", json={"general": {"name": name}})).status_code == 422, repr(name)
            if name.strip():
                assert (await c.patch("/api/config", json={"airplay": {"name": name}})).status_code == 422, repr(name)
                assert (await c.patch("/api/config", json={"bluetooth": {"name": name}})).status_code == 422, repr(name)
        # what could end the quoted string in shairport-sync's config file is refused...
        for name in ('Bedroom|;e id>/tmp/x;#"', 'x"\n}\nsessioncontrol = { run_this_before_play_begins = "/bin/sh', "a\\"):
            assert (await c.patch("/api/config", json={"general": {"name": name}})).status_code == 422
        # ...and the rest of the review's payloads are plain text, kept as written (the scripts below treat them as data)
        for name in ("Bedroom|;e id>/tmp/x;#", "Dawn/;e id;#"):
            assert (await c.patch("/api/config", json={"general": {"name": name}})).json()["general"]["name"] == name
        # an empty AirPlay or Bluetooth name still means "use the clock's name"
        assert (await c.patch("/api/config", json={"airplay": {"name": ""}, "bluetooth": {"name": "  "}})).status_code == 200
        cfg = (await c.get("/api/config")).json()
        assert cfg["airplay"]["name"] is None and cfg["bluetooth"]["name"] is None
        assert (await c.patch("/api/config", json={"general": {"name": "  Spaced  "}})).json()["general"]["name"] == "Spaced"
        assert (await c.patch("/api/config", json={"general": {"name": 7}})).status_code == 422


def test_every_accepted_name_is_written_to_yaml_on_one_line_without_escapes() -> None:
    """An accepted name is a plain or single-quoted scalar on one line in config.yaml: install.sh read it back with
    grep before 0.9, and whatever else reads the file a line at a time still can."""
    for name in [*GOOD_NAMES, "123", "true", "null", "~", "- x", "a: b", "it''s", "'", "''", "a" * 31 + " " + "b" * 31]:
        text = dump_config(DawnConfig.model_validate({"general": {"name": name}}))  # what dawn-core writes to config.yaml
        line = next(ln for ln in text.splitlines() if ln.startswith("  name:"))
        value = line.split(":", 1)[1].strip()
        assert not value.startswith('"') and "\\" not in value, (name, line)
        assert yaml.safe_load(line.strip())["name"] == name


def test_a_file_or_backup_with_an_old_name_is_tidied_not_refused(tmp_path: Path) -> None:
    assert clean_device_name('  Bed"room\\ \n clock\x07 ') == "Bedroom  clock"
    assert clean_device_name("x" * 200) == "x" * NAME_MAX and clean_device_name('"\\\n') == ""
    for name in [*GOOD_NAMES, *BAD_NAMES]:
        cleaned = clean_device_name(name)
        if cleaned:
            assert DawnConfig.model_validate({"general": {"name": cleaned}}).general.name == cleaned
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump({"general": {"name": 'Mark\'s "Dawn"\\|;e id;#', "timezone": "Australia/Perth", "hostname": "bedroom"},
                                 "airplay": {"name": '"'}, "bluetooth": {"name": "x" * 100}}))
    cm = ConfigManager(p, poll_s=10)
    # the whole `general` section used to be the price of one bad value: the time zone must survive
    assert cm.last_error is None and cm.config.general.timezone == "Australia/Perth" and cm.config.general.hostname == "bedroom"
    assert cm.config.general.name == "Mark's Dawn|;e id;#" and cm.config.airplay.name is None and cm.config.bluetooth.name == "x" * NAME_MAX
    p.write_text(yaml.safe_dump({"general": {"name": '"\\', "timezone": "Australia/Perth"}}))
    assert ConfigManager(p, poll_s=10).config.general.name == "Dawn"


async def test_a_backup_with_an_old_name_restores(app) -> None:
    async with client(app) as c:
        b = (await c.get("/api/system/backup")).json()
        b["config"]["general"]["name"] = 'Old "name"'
        r = await c.post("/api/system/restore", json=b)
        assert r.status_code == 200, r.text
        assert r.json().get("kept", []) == []  # the clock's own backup: nothing of the install differs
        assert (await c.get("/api/config")).json()["general"]["name"] == "Old name"


# ---- DAWN-01: the scripts that run as root -------------------------------------------------------------------------------
needs_shell = pytest.mark.skipif(shutil.which("bash") is None or shutil.which("sed") is None, reason="needs bash and sed")
SHAIRPORT_CONF = ROOT / "deploy" / "shairport-sync" / "shairport-sync.conf"


def airplay_lab(tmp_path: Path) -> tuple[Path, Path, Path]:
    """The real dawn-airplay-name beside a copy of the shairport-sync config (only the config's path in it is
    changed) and a systemctl that records its calls. Returns the script, the config and a marker a payload would create."""
    lab = tmp_path / "lab"
    lab.mkdir(exist_ok=True)
    conf = lab / "shairport-sync.conf"
    conf.write_text(SHAIRPORT_CONF.read_text())
    script = (ROOT / "deploy" / "bin" / "dawn-airplay-name").read_text()
    assert script.count("conf=/etc/shairport-sync.conf") == 1
    (lab / "dawn-airplay-name").write_text(script.replace("conf=/etc/shairport-sync.conf", f"conf={conf}"))
    (lab / "dawn-airplay-name").chmod(0o755)
    (lab / "systemctl").write_text(f'#!/bin/sh\necho "$*" >>"{lab}/systemctl.log"\n')
    (lab / "systemctl").chmod(0o755)
    (lab / "systemctl.log").unlink(missing_ok=True)
    marker = lab / "pwned"
    marker.unlink(missing_ok=True)
    return lab / "dawn-airplay-name", conf, marker


def conf_lines(conf: Path) -> list[str]:
    """The file's lines with every byte kept (as Latin-1), split at newlines only: byte 0x85 is part of some UTF-8 characters."""
    return conf.read_bytes().decode("latin-1").split("\n")


def name_line(conf: Path) -> str:
    return next(ln for ln in conf_lines(conf) if re.match(r"[ \t]*name[ \t]*=", ln))


def other_lines(conf: Path) -> list[str]:
    return [ln for ln in conf_lines(conf) if not re.match(r"[ \t]*name[ \t]*=", ln)]


def run_airplay_name(tmp_path: Path, name: str | bytes, **env: str) -> tuple[subprocess.CompletedProcess[bytes], str, Path]:
    """Run it with `name`. Returns the run, the config's name line (bytes as Latin-1) and the marker."""
    script, conf, marker = airplay_lab(tmp_path)
    environ = {**os.environ, "PATH": f"{script.parent}:{os.environ['PATH']}", "MARK": str(marker), **env}
    r = subprocess.run(["bash", str(script), name], env=environ, capture_output=True, timeout=30, cwd=script.parent)
    return r, name_line(conf), marker


@needs_shell
def test_the_airplay_name_script_treats_the_name_as_data(tmp_path: Path) -> None:
    before = other_lines(SHAIRPORT_CONF)
    payloads = ['Bedroom|;e touch "$MARK";#', "Bedroom|;e touch $MARK;#", "x|e touch $MARK\n", "a\ne touch $MARK", "a\\\ne touch $MARK\n#",
                f"x|;w {tmp_path}/lab/pwned\n", '";\nrun_this_before_play_begins = "/bin/touch $MARK', "$(touch $MARK)", "`touch $MARK`"]
    for name in payloads:
        r, line, marker = run_airplay_name(tmp_path, name)
        assert r.returncode == 0, (name, r.stderr)
        assert not marker.exists(), f"the name {name!r} ran a command"
        assert line.count('"') == 2, (name, line)  # still one quoted string
        assert other_lines(tmp_path / "lab" / "shairport-sync.conf") == before, name  # nothing else in the file changed
    # names keep every character a name may hold, exactly
    for name in GOOD_NAMES + ["pipe|pipe", "a & b", "&&&", "back/slash", "-n", "--help"]:
        r, line, _ = run_airplay_name(tmp_path, name)
        written = re.match(r'\s*name\s*=\s*"(.*)";', line).group(1).encode("latin-1").decode()
        assert r.returncode == 0 and written == name, (name, line, r.stderr)
    assert 'name = "Dawn";' in run_airplay_name(tmp_path, "")[1]
    assert 'name = "Dawn";' in run_airplay_name(tmp_path, '"\\\n')[1]
    assert (tmp_path / "lab" / "systemctl.log").read_text().splitlines() == ["try-restart shairport-sync.service"]
    # bytes that are no text at all, in locales where a backslash can be half a character: still data, whatever the
    # locale of the caller (the script works byte by byte)
    raws = [b"caf\xe9|;e touch $MARK;#", b"\x81\\|;e touch $MARK;#", b"\x95\\&\\1|e touch $MARK", b"\xff\xfe|;e touch $MARK\n#", b"\xc2\x85|;e touch $MARK"]
    for raw in raws:
        for locale in ("C", "C.UTF-8", "ja_JP.SJIS", "zh_CN.GB18030", "zh_TW.BIG5"):
            r, line, marker = run_airplay_name(tmp_path, raw, LC_ALL=locale, LANG=locale)
            assert r.returncode == 0 and not marker.exists(), (raw, locale, r.stderr)
            assert line.count('"') == 2 and "\\" not in line, (raw, locale, line)
            assert other_lines(tmp_path / "lab" / "shairport-sync.conf") == before, (raw, locale)


def install_sh_name_script(config: Path, out: Path, tmp: Path, capture: bool = False) -> str:
    """The lines of install.sh that read the settings out of config.yaml (through dawn-core's own reader, as the
    dawn user) and the one that installs shairport-sync.conf with the AirPlay name in it, as they stand in the file,
    made to run on `config` and to write `out` in place of /etc/shairport-sync.conf. What the installer's helpers are
    is in the first lines: `as_dawn` runs the command as it is (no dawn user here), `warn` prints, `put_gen` writes
    what the command prints to `out`. With `capture`, airplay_conf_with_name records the arguments it is given
    (in got and argc, beside `out`) instead."""
    text = (ROOT / "deploy" / "install.sh").read_text()
    read = re.search(r"^CFG_HOSTNAME=.*?^read_config$", text, re.S | re.M)
    hand = re.search(r'^put_gen 0644 /etc/shairport-sync.conf airplay_conf_with_name "\$D/shairport-sync/shairport-sync.conf" "\$CFG_AIRPLAY"$', text, re.M)
    assert read and hand, "install.sh no longer reads the name through dawn_core.config.get and installs it through airplay_conf_with_name"
    assert "dawn_core.config.get" in read.group(0) and " -I " in read.group(0)
    # the name is used in one place, as one quoted argument: not in a message, nor in a command somebody is told to run...
    assert len(re.findall(r"\$\{?CFG_AIRPLAY\b", text)) == 1
    assert all(m.startswith('"$CFG_HOSTNAME"') for m in re.findall(r'.\$\{?CFG_HOSTNAME\b.', text))  # the hostname: quoted, each time
    # ...and nothing read out of the config file is spliced into a sed program, or read with grep, sed or awk at all
    assert not re.search(r"sed [^\n]*\$\(grep[^\n]*config\.yaml", text)
    assert not re.search(r"\b(grep|awk)\b[^\n|]*(\$CONFIG\b|config\.yaml)", text)
    record = "airplay_conf_with_name() { printf '%s' \"$2\" >\"$(dirname \"$OUT\")/got\"; printf '%s' \"$#\" >\"$(dirname \"$OUT\")/argc\"; }\n"
    prelude = f"""set -Eeuo pipefail
. {shlex.quote(str(ROOT / "deploy" / "install-lib.sh"))}
as_dawn() {{ "$@"; }}
warn() {{ printf 'WARN: %s\\n' "$1" >&2; }}
put_gen() {{ shift 2; "$@" >"$OUT"; }}
{record if capture else ""}PY={shlex.quote(sys.executable)} CONFIG={shlex.quote(str(config))} TMP={shlex.quote(str(tmp))} DAWN_USER=dawn CFG_PORT=8080
D={shlex.quote(str(ROOT / "deploy"))} OUT={shlex.quote(str(out))}
"""
    return prelude + read.group(0) + "\n" + hand.group(0) + "\n"


@needs_shell
def test_install_sh_hands_the_name_over_as_an_argument(tmp_path: Path) -> None:
    lab = tmp_path / "lab"
    lab.mkdir()
    script = install_sh_name_script(lab / "config.yaml", lab / "shairport-sync.conf", lab, capture=True)
    marker = lab / "pwned"

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", "-c", script], env={**os.environ, "MARK": str(marker)}, capture_output=True, text=True, timeout=60)

    for name in [*GOOD_NAMES, "Dawn/;e touch $MARK;#", "Bedroom|;e touch $MARK;#", "it''s", "123", "true", "a: b"]:
        # the file as dawn-core writes it: the clock's name is the AirPlay name...
        (lab / "config.yaml").write_text(dump_config(DawnConfig.model_validate({"general": {"name": name}})))
        r = run()
        assert r.returncode == 0 and "WARN" not in r.stderr, (name, r.stderr)
        assert (lab / "got").read_text() == name and (lab / "argc").read_text() == "2", name  # the template, and the name
        # ...unless AirPlay has a name of its own (before 0.9 the installer put the clock's name back over it)
        (lab / "config.yaml").write_text(dump_config(DawnConfig.model_validate({"general": {"name": "Clock"}, "airplay": {"name": name}})))
        r = run()
        assert r.returncode == 0 and (lab / "got").read_text() == name and (lab / "argc").read_text() == "2", (name, r.stderr)
        assert not marker.exists(), f"the name {name!r} ran a command"
    (lab / "config.yaml").write_text("version: 2\n")  # no name at all
    assert run().returncode == 0 and (lab / "got").read_text() == "Dawn"
    (lab / "config.yaml").unlink()  # no file at all
    assert run().returncode == 0 and (lab / "got").read_text() == "Dawn"


@needs_shell
def test_install_sh_with_a_hand_edited_config_file(tmp_path: Path) -> None:
    """A config.yaml edited by hand (or by the dawn user, who owns it) goes through the real lines of install.sh and
    the real airplay_conf_with_name, as root does at every install: whatever the file holds stays data all the way,
    and a file that cannot be read stops nothing."""
    before = other_lines(SHAIRPORT_CONF)
    single, double = "'", '"'
    raw_lines = ["  name: x|;e touch $MARK;#", '  name: "x\\"|;e touch $MARK;#"', "  name: 'x\\|;e touch $MARK;#'", '  name: "a\\nb|;e touch $MARK;#"',
                 "  name: $(touch $MARK)", "  name: `touch $MARK`", "  name: x&\\1", "  name: |", f"  name: {single * 4}", f"  name: {double}", f"  name: {single}",
                 "  name: Dawn/;e touch $MARK;#", "  name: x\\", '  name: "; run_this_before_play_begins = "/bin/touch $MARK', "name:", "  name:    ",
                 '  name: "x\\n\\n\\n\\n\\n\\n$(touch $MARK)"', "  name: [a, b]", "  name: {a: b}", "  name: !!python/object/apply:os.system ['touch $MARK']",
                 '  name: "' + "x" * 5000 + '"']
    sections = ["general", "airplay"]  # the clock's name, and the name AirPlay has of its own
    for section in sections:
        for raw in raw_lines:
            script, conf, marker = airplay_lab(tmp_path)
            cfg = script.parent / "config.yaml"
            cfg.write_text(f"version: 2\n{section}:\n{raw}\n  enabled: true\n" if section == "airplay" else f"version: 2\ngeneral:\n{raw}\n  timezone: UTC\n")
            text = install_sh_name_script(cfg, conf, script.parent)
            env = {**os.environ, "PATH": f"{script.parent}:{os.environ['PATH']}", "MARK": str(marker)}
            r = subprocess.run(["bash", "-c", text], env=env, capture_output=True, text=True, timeout=60, cwd=script.parent)
            assert r.returncode == 0, (raw, r.stderr)
            assert not marker.exists(), f"{raw!r} ran a command"
            assert name_line(conf).count('"') == 2, (raw, name_line(conf))
            assert other_lines(conf) == before, raw
            # install.sh restarts shairport-sync itself, with the other services at its end: not here as well
            assert not (script.parent / "systemctl.log").exists(), raw


@needs_shell
def test_install_sh_puts_the_name_in_as_dawn_airplay_name_does(tmp_path: Path) -> None:
    """install.sh installs shairport-sync.conf with the name in it (install-lib.sh, airplay_conf_with_name), and
    dawn-airplay-name puts a name in the installed file when it is changed in the web UI: two copies of the same
    cleaning and quoting, which must give the same file for every name, a payload or bytes that are no text at all,
    whatever the caller's locale."""
    names: list[str | bytes] = [*GOOD_NAMES, *BAD_NAMES, "", '"\\\n', 'Bedroom|;e touch "$MARK";#', "x|e touch $MARK\n", "a\\\ne touch $MARK\n#",
                                '";\nrun_this_before_play_begins = "/bin/touch $MARK', "pipe|pipe", "a & b", "&&&", "-n", "--help",
                                b"caf\xe9|;e touch $MARK;#", b"\x81\\|;e touch $MARK;#", b"\x95\\&\\1|e touch $MARK", b"\xff\xfe|;e touch $MARK\n#"]
    for name in names:
        for locale in ("C", "C.UTF-8", "ja_JP.SJIS"):
            env = {**os.environ, "LC_ALL": locale, "LANG": locale}
            r, _, marker = run_airplay_name(tmp_path, name, LC_ALL=locale, LANG=locale)
            assert r.returncode == 0, (name, r.stderr)
            by_script = (tmp_path / "lab" / "shairport-sync.conf").read_bytes()
            mine = subprocess.run(["bash", "-c", '. "$0"; airplay_conf_with_name "$1" "$2"', str(ROOT / "deploy" / "install-lib.sh"), str(SHAIRPORT_CONF), name],
                                  env={**env, "MARK": str(marker)}, capture_output=True, timeout=30)
            assert mine.returncode == 0 and mine.stdout == by_script, (name, locale, mine.stderr)
            assert not marker.exists(), name


# ---- DAWN-03: settings that belong to the install -------------------------------------------------------------------
def nest(path: str, value):
    """`a.b.c`, v -> {"a": {"b": {"c": v}}}"""
    for part in reversed(path.split(".")):
        value = {part: value}
    return value


def dig(doc: dict, path: str):
    for part in path.split("."):
        doc = doc[part]
    return doc


OTHER = {"alarm_defaults.buzzer.gpio_pin": 25, "alarm_defaults.listen.device": "Other",  # where the general rule gives no valid value
         "display.panel": "none", "display.rotation": 180}


def another(value, path: str | None = None):
    """A valid value of the same kind that differs."""
    if path in OTHER:
        return OTHER[path]
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        return value + 1
    if isinstance(value, list):
        return [*value, "-x"]
    return "/dev/ttyACM9" if value is None else f"{value}x"


async def test_installer_only_settings_cannot_be_changed_over_http(app, tmp_config: Path) -> None:
    from dawn_core.config import policy

    async with client(app) as c:
        before = (await c.get("/api/config")).json()
        on_disk = tmp_config.read_text()
        # the verified example from the review: mpv arguments that start a shell
        r = await c.patch("/api/config", json={"audio": {"mpv_extra_args": ['--input-commands=run /bin/sh -c "id > /tmp/x"']}})
        assert r.status_code == 403, r.text
        assert "audio.mpv_extra_args" in r.json()["detail"] and "/etc/dawn/config.yaml" in r.json()["detail"]
        for path in policy.LOCKED:
            r = await c.patch("/api/config", json=nest(path, another(dig(before, path), path)))
            assert r.status_code == 403, (path, r.status_code, r.text)
            assert path in r.json()["detail"]
        # a locked setting changed together with ordinary ones: nothing of the request is applied
        r = await c.patch("/api/config", json={"general": {"name": "Kitchen"}, "system": {"sudo_binary": "/tmp/sudo"}})
        assert r.status_code == 403
        assert (await c.get("/api/config")).json() == before
        assert tmp_config.read_text() == on_disk

        # a client may send back what it read: locked settings with their current values, next to a real change
        r = await c.patch("/api/config", json={"audio": {**before["audio"], "default_volume": before["audio"]["default_volume"] - 1},
                                               "dab": {"welle_url": before["dab"]["welle_url"]}, "web": {"port": before["web"]["port"]}})
        assert r.status_code == 200, r.text
        assert r.json()["audio"]["default_volume"] == before["audio"]["default_volume"] - 1


async def test_a_whole_document_or_a_backup_keeps_this_clocks_installer_settings(app, tmp_config: Path) -> None:
    from dawn_core.config import policy

    async with client(app) as c:
        before = (await c.get("/api/config")).json()
        doc = (await c.get("/api/config")).json()
        for path in policy.LOCKED:
            parent, leaf = path.rsplit(".", 1)
            dig(doc, parent)[leaf] = another(dig(before, path), path)
        doc["general"]["name"] = "Kitchen"
        r = await c.put("/api/config", json=doc)
        assert r.status_code == 200, r.text
        now = r.json()
        assert now["general"]["name"] == "Kitchen"  # the rest of the document applies
        assert [p for p in policy.LOCKED if dig(now, p) != dig(before, p)] == []
        saved = DawnConfig.model_validate(yaml.safe_load(tmp_config.read_text())).model_dump(mode="json")
        assert [p for p in policy.LOCKED if dig(saved, p) != dig(before, p)] == []

        backup = (await c.get("/api/system/backup")).json()
        backup["config"]["audio"]["mpv_binary"] = "/tmp/evil"
        backup["config"]["system"]["sudo_binary"] = "/tmp/evil"
        backup["config"]["general"]["data_dir"] = "/tmp/elsewhere"
        backup["config"]["general"]["name"] = "Hall"
        r = await c.post("/api/system/restore", json=backup)
        assert r.status_code == 200, r.text
        assert r.json()["kept"] == ["general.data_dir", "audio.mpv_binary", "system.sudo_binary"]  # and says which it kept
        now = (await c.get("/api/config")).json()
        assert now["general"]["name"] == "Hall"
        assert [p for p in policy.LOCKED if dig(now, p) != dig(before, p)] == []


async def test_the_buzzer_pin_and_the_microphone_are_not_for_the_network_to_set(app, tmp_config: Path) -> None:
    """0.8.0 drives the buzzer's pin from start-up and can listen with a microphone. Any device on the LAN can reach
    the settings API: it may not point the buzzer at the pin that keeps the amplifier on (every alarm silent, all
    rows green), and it may not switch a microphone on in somebody's bedroom."""
    async with client(app) as c:
        before = (await c.get("/api/config")).json()
        assert before["alarm_defaults"]["buzzer"]["gpio_pin"] is None and before["alarm_defaults"]["listen"]["enabled"] is False
        for patch, path in (({"buzzer": {"gpio_pin": 25}}, "alarm_defaults.buzzer.gpio_pin"),
                            ({"buzzer": {"gpio_active_high": False}}, "alarm_defaults.buzzer.gpio_active_high"),
                            ({"listen": {"enabled": True}}, "alarm_defaults.listen.enabled"),
                            ({"listen": {"device": "C920"}}, "alarm_defaults.listen.device"),
                            ({"listen": {"enabled": True, "min_volume": 20}, "volume": 60}, "alarm_defaults.listen.enabled")):
            r = await c.patch("/api/config", json={"alarm_defaults": patch})
            assert r.status_code == 403 and path in r.json()["detail"] and "/etc/dawn/config.yaml" in r.json()["detail"], (patch, r.text)
        assert (await c.get("/api/config")).json() == before
        # what is a preference stays one: when the buzzer joins by itself, how long and how loud the microphone wants it
        r = await c.patch("/api/config", json={"alarm_defaults": {"buzzer": {"unanswered_after_minutes": 5}, "listen": {"after_s": 30, "margin_db": 9}}})
        assert r.status_code == 200, r.text
        now = r.json()["alarm_defaults"]
        assert now["buzzer"]["unanswered_after_minutes"] == 5 and now["listen"]["after_s"] == 30 and now["buzzer"]["gpio_pin"] is None
        # a check too quiet to notice is not a setting there is
        r = await c.patch("/api/config", json={"alarm_defaults": {"listen": {"min_volume": 5}}})
        assert r.status_code == 422, r.text
        # a backup (from this clock, edited, or from another) does not bring wiring with it
        backup = (await c.get("/api/system/backup")).json()
        backup["config"]["alarm_defaults"]["buzzer"]["gpio_pin"] = 25
        backup["config"]["alarm_defaults"]["listen"]["enabled"] = True
        r = await c.post("/api/system/restore", json=backup)
        assert r.status_code == 200, r.text
        assert r.json()["kept"] == ["alarm_defaults.buzzer.gpio_pin", "alarm_defaults.listen.enabled"]
        now = (await c.get("/api/config")).json()["alarm_defaults"]
        assert now["buzzer"]["gpio_pin"] is None and now["listen"]["enabled"] is False
    # the file on the clock is where they are set, and a change there is taken as before
    doc = yaml.safe_load(tmp_config.read_text())
    doc["alarm_defaults"]["buzzer"]["gpio_pin"] = 26
    doc["alarm_defaults"]["listen"]["enabled"] = True
    tmp_config.write_text(yaml.safe_dump(doc))
    assert await app.state.ctx.cfg_mgr.reload()
    cfg = app.state.ctx.config.alarm_defaults
    assert cfg.buzzer.gpio_pin == 26 and cfg.listen.enabled is True


async def test_the_schema_marks_the_locked_settings_read_only(app) -> None:
    from dawn_core.config import policy

    async with client(app) as c:
        schema = (await c.get("/api/config/schema")).json()

    def leaves(node: dict, prefix: str = "") -> dict[str, dict]:
        ref = node.get("$ref") or next((x["$ref"] for x in node.get("allOf", []) if "$ref" in x), None)
        target = schema["$defs"][ref.rsplit("/", 1)[-1]] if ref else node
        if "properties" not in target:
            return {prefix: node}
        out: dict[str, dict] = {}
        for k, sub in target["properties"].items():
            out |= leaves(sub, f"{prefix}.{k}" if prefix else k)
        return out

    marked = sorted(p for p, node in leaves(schema).items() if node.get("readOnly"))
    assert marked == sorted(policy.LOCKED)
    assert DawnConfig.model_json_schema() == DawnConfig.model_json_schema()  # marking does not leak into the model
    assert "readOnly" not in str(DawnConfig.model_json_schema())


async def test_a_change_in_the_file_on_the_clock_still_applies(app, tmp_config: Path) -> None:
    """The lock is about what arrives over the network: /etc/dawn/config.yaml edited by hand is the way to change these."""
    ctx = app.state.ctx
    doc = yaml.safe_load(tmp_config.read_text())
    doc.setdefault("audio", {})["mpv_binary"] = "/usr/local/bin/mpv"
    doc.setdefault("system", {})["vcgencmd_binary"] = "/opt/vc/bin/vcgencmd"
    tmp_config.write_text(yaml.safe_dump(doc))
    assert await ctx.cfg_mgr.reload(), ctx.cfg_mgr.last_error
    assert ctx.config.audio.mpv_binary == "/usr/local/bin/mpv"
    async with client(app) as c:  # and a later change over HTTP leaves the hand-made one alone
        r = await c.patch("/api/config", json={"general": {"name": "Study"}})
        assert r.status_code == 200, r.text
        assert r.json()["audio"]["mpv_binary"] == "/usr/local/bin/mpv" and r.json()["system"]["vcgencmd_binary"] == "/opt/vc/bin/vcgencmd"


def test_decoder_arguments_and_branch_names_are_plain() -> None:
    def dab(args) -> list[str]:
        return DawnConfig.model_validate({"dab": {"welle_args": args}}).dab.welle_args

    assert dab(["-w", "8000"]) == ["-w", "8000"]
    assert dab(["-w 8000", "-C 1 -P"]) == ["-w", "8000", "-C", "1", "-P"]  # split where the shell split them anyway
    assert dab(["-F", "rtl_tcp,127.0.0.1:1234", "-s", "driver=rtlsdr,serial=00000001", "-D", "/var/lib/dawn/fic.bin"])
    assert dab([]) == []
    for bad in (["-w", "8000\nLD_PRELOAD=/var/lib/dawn/x.so"], ["$(id)"], ["`id`"], ["-w;id"], ['"-w"'], ["'x'"], ["*"], ["a\tb"],
                ["x" * 65], ["-x"] * 33, ["a|b"], ["a&b"], ["${HOME}"], ["a\\b"], ["a>b"], ["~root"], ["café"]):
        with pytest.raises(ValueError):
            dab(bad)

    def branch(name: str) -> str:
        return DawnConfig.model_validate({"system": {"update_branch": name}}).system.update_branch

    for good in ("main", "claude/dawn-security-fixes-b81heb", "release-1.2", "v0.5.0", "_x", "a" * 100):
        assert branch(good) == good
    for bad in ("-x", "--upload-pack=touch /tmp/x", "a..b", ".hidden", "/abs", "a b", "", "a" * 101, "a;b", "a\nb", "café"):
        with pytest.raises(ValueError):
            branch(bad)


async def test_only_a_channel_name_reaches_the_decoders_environment_file(app) -> None:
    from dawn_core.dab.service import DabService

    ctx = app.state.ctx
    svc = ctx.svc(DabService)
    env = ctx.data_dir / "dab.env"
    async with client(app) as c:
        r = await c.post("/api/dab/channel", json={"channel": "9A\nLD_PRELOAD=/var/lib/dawn/x.so"})
        assert r.status_code == 422, r.text
    for hostile in ("9A\nLD_PRELOAD=/var/lib/dawn/x.so", "9A LD_PRELOAD=x", "", "9A\r", "١A"):  # e.g. out of a restored database
        svc.channel = hostile
        svc._write_env()
        lines = env.read_text().splitlines()
        assert len(lines) == 2 and lines[0] == f"DAWN_DAB_CHANNEL={ctx.config.dab.default_channel}" and lines[1].startswith("DAWN_WELLE_ARGS="), lines
    svc.channel = "12b"
    svc._write_env()
    assert env.read_text().splitlines()[0] == "DAWN_DAB_CHANNEL=12B"


# ---- DAWN-04: the updater's file is the dawn user's, the updater is root's --------------------------------------------
def run_updater(tmp_path: Path, file_text: str | None, *args: str, link: bool = False) -> tuple[subprocess.CompletedProcess[str], Path]:
    """The real dawn-update, as its unit runs it, up to the point where it would enter the checkout (there is none).
    Returns the run and a marker that code smuggled in through the file would create."""
    marker = tmp_path / "ran-as-root"
    hook = tmp_path / "hook.sh"
    hook.write_text(f"touch {marker}\n")
    envf = tmp_path / "update.env"
    envf.unlink(missing_ok=True)
    if file_text is not None:
        text = file_text.replace("@HOOK@", str(hook)).replace("@MARKER@", str(marker))
        if link:
            (tmp_path / "real.env").write_text(text)
            envf.symlink_to(tmp_path / "real.env")
        else:
            envf.write_text(text)
    result = tmp_path / "result.json"
    result.unlink(missing_ok=True)
    env = {"PATH": os.environ["PATH"], "DAWN_DIR": str(tmp_path / "no-checkout"), "DAWN_UPDATE_ENV": str(envf),
           "DAWN_UPDATE_LOG_BY_SYSTEMD": "1", "DAWN_UPDATE_RESULT": str(result)}
    run = subprocess.run(["bash", str(ROOT / "deploy/bin/dawn-update"), *args], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=30)
    return run, marker


def branch_used(run: subprocess.CompletedProcess[str]) -> str | None:
    m = re.search(r"^=== dawn-update \S+ branch=(.*) ===$", run.stdout, re.M)
    return m.group(1) if m else None


@needs_shell
def test_the_update_unit_does_not_load_a_file_the_dawn_user_writes() -> None:
    unit = [line.strip() for line in (ROOT / "deploy/systemd/dawn-update.service").read_text().splitlines() if not line.lstrip().startswith("#")]
    assert not [line for line in unit if line.startswith("EnvironmentFile")]
    assert [line for line in unit if line.startswith("ExecStart=")] == ["ExecStart=/usr/local/bin/dawn-update"]
    assert subprocess.run(["bash", "-n", str(ROOT / "deploy/bin/dawn-update")], capture_output=True).returncode == 0


@needs_shell
def test_the_updater_takes_a_branch_name_from_its_file_and_nothing_else(tmp_path: Path) -> None:
    hostile = "BASH_ENV=@HOOK@\nENV=@HOOK@\nLD_PRELOAD=/nonexistent/x.so\nDAWN_REPO=https://attacker.example/dawn.git\nDAWN_DIR=/tmp\nPATH=/tmp\n"
    run, marker = run_updater(tmp_path, hostile + "DAWN_UPDATE_BRANCH=feature/x-1.2\n")
    assert branch_used(run) == "feature/x-1.2", run.stdout + run.stderr
    assert not marker.exists()
    assert "attacker" not in run.stdout + run.stderr and "x.so" not in run.stdout + run.stderr
    assert str(tmp_path / "no-checkout") in run.stdout  # DAWN_DIR from the file was not taken either

    # lines that are not exactly DAWN_UPDATE_BRANCH=<branch name> are not a branch: the default is used
    for text in ("DAWN_UPDATE_BRANCH=--upload-pack=touch @MARKER@\n", "DAWN_UPDATE_BRANCH=-x\n",
                 "DAWN_UPDATE_BRANCH=$(touch @MARKER@)\n", "DAWN_UPDATE_BRANCH=`touch @MARKER@`\n", "DAWN_UPDATE_BRANCH=main; touch @MARKER@\n",
                 "DAWN_UPDATE_BRANCH=.hidden\n", "DAWN_UPDATE_BRANCH=/abs\n", " DAWN_UPDATE_BRANCH=dev\n", "DAWN_UPDATE_BRANCH=dev \n",
                 "DAWN_UPDATE_BRANCH=\"dev\"\n", "export DAWN_UPDATE_BRANCH=dev\n", f"DAWN_UPDATE_BRANCH={'a' * 101}\n", "", "\x00\x01\n", hostile):
        run, marker = run_updater(tmp_path, text)
        assert branch_used(run) == "main", (text, run.stdout, run.stderr)
        assert not marker.exists(), text
    run, _ = run_updater(tmp_path, "DAWN_UPDATE_BRANCH=a..b\n")  # reads like a name, is not one: no update at all
    assert run.returncode == 1 and branch_used(run) is None and "refusing the branch name" in run.stdout
    run, _ = run_updater(tmp_path, None)  # no file at all (a clock that never updated)
    assert branch_used(run) == "main"
    run, _ = run_updater(tmp_path, "DAWN_UPDATE_BRANCH=dev\n", link=True)  # a link is not followed
    assert branch_used(run) == "main"
    run, _ = run_updater(tmp_path, "DAWN_UPDATE_BRANCH=dev\nDAWN_UPDATE_BRANCH=other\n")
    assert branch_used(run) == "dev"

    # an argument wins over the file and is held to the same rule
    run, _ = run_updater(tmp_path, "DAWN_UPDATE_BRANCH=dev\n", "main")
    assert branch_used(run) == "main"
    for bad in ("-x", "--upload-pack=touch /tmp/x", "a..b", ".hidden", "/abs", "a b", "a;b", "$(touch @MARKER@)", "a" * 101, "café"):
        run, marker = run_updater(tmp_path, None, bad.replace("@MARKER@", str(tmp_path / "ran-as-root")))
        assert run.returncode == 1 and "refusing the branch name" in run.stdout, (bad, run.stdout, run.stderr)
        assert branch_used(run) is None and not marker.exists()
        assert '"status": "failed"' in (tmp_path / "result.json").read_text()


# ---- DAWN-05: the setup hotspot -----------------------------------------------------------------------------------
HOTSPOT_CLIENT = ("10.42.0.23", 40000)


def quiet_network(app):
    """The network service with its poll loop stopped, so a test sets the network's state by hand."""
    from dawn_core.net.service import NetworkService

    net = app.state.ctx.svc(NetworkService)
    if net._task:
        net._task.cancel()
    return net


async def test_the_hotspot_password_is_this_clocks_own(app) -> None:
    from dawn_core.net.service import NetworkService, new_hotspot_password

    ctx = app.state.ctx
    net = quiet_network(app)
    assert DawnConfig().network.hotspot.password is None  # no password ships in the defaults any more
    pw = net.hotspot_password()
    assert re.fullmatch(r"[a-hjkmnp-z2-9]{4}-[a-hjkmnp-z2-9]{4}-[a-hjkmnp-z2-9]{4}", pw), pw
    assert pw != "dawnsetup" and net.hotspot_password() == pw
    assert len({new_hotspot_password() for _ in range(50)}) == 50  # another clock gets another one
    other = NetworkService(ctx)  # dawn-core restarted: the same password as before, from the database
    assert other.hotspot_password() == pw
    await other._hub.aclose()

    await ctx.cfg_mgr.update({"network": {"hotspot": {"password": "dawnsetup"}}})  # what every existing config.yaml says
    assert net.hotspot_password() == pw
    await ctx.cfg_mgr.update({"network": {"hotspot": {"password": "our own words"}}})  # a password someone chose is used
    assert net.hotspot_password() == "our own words"
    await ctx.cfg_mgr.update({"network": {"hotspot": {"password": None}}})
    assert net.hotspot_password() == pw

    await net._hotspot(True)  # what the face shows and the QR code says is the password the hotspot has
    setup = ctx.store.state.face.setup
    assert setup.password == pw and setup.qr_payload.endswith(f";P:{pw};;")
    async with client(app) as c:
        assert pw not in (await c.get("/api/system/backup")).text  # it stays on this clock
        assert pw not in (await c.get("/api/config")).text
    await net._hotspot(False)

    async with client(app) as c:  # the demo of the setup screen is a picture, not the real thing
        await c.post("/api/face/demo", json={"mode": "setup"})
        assert ctx.store.state.face.setup.password == "demo-only" and pw not in ctx.store.state.face.setup.qr_payload
        await c.post("/api/face/demo", json={"mode": None})


def test_the_wifi_qr_text_escapes_what_phones_expect_escaped() -> None:
    from dawn_core.net.service import wifi_qr

    assert wifi_qr("Dawn-AB12", "abcd-efgh-jkmn") == "WIFI:T:WPA;S:Dawn-AB12;P:abcd-efgh-jkmn;;"  # as it always was
    assert wifi_qr("My;Net", 'p:a"s\\s,w') == 'WIFI:T:WPA;S:My\\;Net;P:p\\:a\\"s\\\\s\\,w;;'


async def test_from_the_setup_hotspot_only_wifi_can_be_set_up(app, monkeypatch) -> None:
    ctx = app.state.ctx
    net = quiet_network(app)
    st = ctx.store.state.system.network
    before = ctx.config.model_dump(mode="json")
    changes = [("PATCH", "/api/config", {"general": {"name": "Mine now"}}), ("PUT", "/api/config", before),
               ("PUT", "/api/audio/volume", {"volume": 5}), ("POST", "/api/face/wake", None), ("POST", "/api/system/restore", {}),
               ("POST", "/api/config/reload", None), ("POST", "/api/wifi/connect/", {"ssid": "x"}), ("POST", "/API/wifi/connect", {"ssid": "x"}),
               ("POST", "//api/wifi/connect", {"ssid": "x"}), ("DELETE", "/api/alarms/1", None), ("POST", "/", None)]

    def hotspot(active: bool, online: bool, ip: str | None) -> None:
        net.hotspot_active = st.hotspot_active = active
        st.online, st.ip = online, ip

    async def refused(c: AsyncClient) -> None:
        for method, path, body in changes:
            r = await c.request(method, path, json=body)
            assert r.status_code == 403 and "setup hotspot" in r.json()["detail"], (method, path, r.status_code, r.text)
        assert ctx.config.model_dump(mode="json") == before

    hotspot(True, False, "10.42.0.1")
    for addr in (HOTSPOT_CLIENT, ("::ffff:10.42.0.23", 40000), ("10.42.0.254", 1)):
        async with client(app, addr) as c:
            assert (await c.get("/api/config")).status_code == 200  # looking is as before
            assert (await c.get("/api/wifi/networks")).status_code == 200
            assert (await c.get("/")).status_code == 200
            await refused(c)
            for path, body in (("/api/auth/login", {"pin": "0000"}), ("/api/auth/logout", None)):  # signing in still works
                r = await c.post(path, json=body)
                assert "setup hotspot" not in r.text, r.text
    # everyone else is as before while the hotspot is up: the clock's own face, and a wired network
    for addr in (("127.0.0.1", 40000), LAN, ("10.42.1.23", 40000), ("10.43.0.23", 40000)):
        async with client(app, addr) as c:
            r = await c.post("/api/face/wake")
            assert r.status_code == 200, (addr, r.text)

    # nothing says the hotspot is up (dawn-core restarted while NetworkManager kept it): still the hotspot
    for state in ((False, False, None), (False, True, "192.168.1.42"), (False, True, "10.42.0.1")):
        hotspot(*state)
        async with client(app, HOTSPOT_CLIENT) as c:
            await refused(c)
    # ...unless the clock is itself a member of a network that uses the same addresses (with or without internet)
    for state in ((False, True, "10.42.0.57"), (False, False, "10.42.0.57")):
        hotspot(*state)
        async with client(app, HOTSPOT_CLIENT) as c:
            r = await c.patch("/api/config", json={"general": {"name": "Shared laptop network"}})
            assert r.status_code == 200, r.text
            await c.patch("/api/config", json={"general": {"name": before["general"]["name"]}})

    # the one thing the hotspot is for
    hotspot(True, False, "10.42.0.1")
    posted: list[dict] = []

    async def hub_post(url, json=None, **kw):  # the simulator's hub is not running here
        posted.append(json)

    monkeypatch.setattr(net._hub, "post", hub_post)
    async with client(app, HOTSPOT_CLIENT) as c:
        r = await c.post("/api/wifi/connect", json={"ssid": "HomeWiFi", "psk": "correct horse"})
        assert r.status_code == 200 and r.json()["ok"], r.text
    assert posted and not net.hotspot_active


# ---- DAWN-06: who may open the WebSocket, and who is the face --------------------------------------------------------
KIOSK = ("127.0.0.1", 40000)


class Socket:
    """/ws opened as a client at `addr` would open it (the ASGI messages a server passes on), to say and hear things
    by hand. `code` is the close code when the clock refused, None when it let the client in."""

    def __init__(self, app, addr: tuple[str, int] = LAN, host: str = "dawn.local:8080", **headers: str | bytes | None) -> None:
        hdrs = [(b"host", host.encode())]
        hdrs += [(k.replace("_", "-").encode(), v if isinstance(v, bytes) else v.encode()) for k, v in headers.items() if v is not None]
        self.scope = {"type": "websocket", "asgi": {"version": "3.0"}, "http_version": "1.1", "scheme": "ws", "path": "/ws", "raw_path": b"/ws",
                      "query_string": b"", "root_path": "", "headers": hdrs, "client": addr, "server": ("192.168.1.42", 8080), "subprotocols": []}
        self.app = app
        self.inbox: asyncio.Queue[dict] = asyncio.Queue()
        self.got: list[dict] = []
        self.code: int | None = None
        self._opened, self._heard = asyncio.Event(), asyncio.Event()

    async def _send(self, message: dict) -> None:
        if message["type"] == "websocket.send":
            self.got.append(json.loads(message["text"]))
            self._heard.set()
        elif message["type"] == "websocket.close":
            self.code = message.get("code", 1000)
        self._opened.set()

    async def __aenter__(self) -> Socket:
        self.inbox.put_nowait({"type": "websocket.connect"})
        self._task = asyncio.create_task(self.app(self.scope, self.inbox.get, self._send))
        await asyncio.wait_for(self._opened.wait(), 5)
        return self

    async def __aexit__(self, *exc) -> None:
        self.inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self._task, 5)

    def say(self, **message) -> None:
        self.inbox.put_nowait({"type": "websocket.receive", "text": json.dumps(message)})

    async def settle(self) -> None:
        """Wait until the clock has dealt with everything said so far (it answers a ping in turn)."""
        n = len(self.got)
        self.say(type="ping")
        async with asyncio.timeout(5):
            while not any(m.get("type") == "pong" for m in self.got[n:]):
                self._heard.clear()
                await self._heard.wait()


def on_a_real_clock(app, monkeypatch) -> None:
    """Not the simulator (which answers to any name): the clock is dawn.local at 192.168.1.42."""
    quiet_network(app)
    monkeypatch.setattr(app.state.ctx, "sim", False)
    app.state.ctx.store.state.system.network.ip = "192.168.1.42"


async def test_the_websocket_is_for_the_clocks_own_pages(app, monkeypatch) -> None:
    ctx = app.state.ctx
    on_a_real_clock(app, monkeypatch)
    # a page this server handed out: its origin is the host and port the socket is opened to, under any of the
    # clock's names. (host the request is addressed to, origin of the page, where the request comes from)
    own = (("dawn.local:8080", None, LAN),  # no Origin: not a browser (the kiosk's wait script, curl, a home-automation client)
           ("dawn.local:8080", "http://dawn.local:8080", LAN), ("dawn.local:8080", "http://DAWN.local:8080/", LAN),
           ("Dawn.local:8080", "http://dawn.local:8080", LAN), ("192.168.1.42:8080", "http://192.168.1.42:8080", LAN),
           ("localhost:8080", "http://localhost:8080", KIOSK), ("127.0.0.1:8080", "http://127.0.0.1:8080", KIOSK),
           ("[::1]:8080", "http://[::1]:8080", ("::1", 40000)), ("10.42.0.1:8080", "http://10.42.0.1:8080", HOTSPOT_CLIENT),
           ("localhost:5173", "http://localhost:5173", KIOSK),  # the UI's development server, passing /ws on
           ("dawn.local", "http://dawn.local", LAN), ("dawn.local", "https://dawn.local", LAN), ("dawn.local:443", "https://dawn.local", LAN))
    for host, origin, addr in own:
        async with Socket(app, addr, host=host, origin=origin) as s:
            await s.settle()
            assert s.code is None and s.got[0]["type"] == "state", (host, origin)
    # a page of any other site, opened in the browser of someone on the same network
    others = ("http://evil.example", "https://dawn.local.evil.example", "http://evil.example:8080", "null", "http://192.168.1.43:8080", "file://",
              "http://", "garbage", "http://dawn.local@evil.example", "http://evil.example/dawn.local", "http://evil.example#@dawn.local",
              "http://[::1", "chrome-extension://abcdefghijklmnop", "*",
              # names the clock answers to, which in the visitor's browser are the visitor's own machine, or the hotspot
              # of whatever it has joined: any page served there would otherwise get in
              "http://localhost:3000", "http://localhost:8080", "http://127.0.0.1:8080", "http://[::1]:8080", "http://10.42.0.1", "http://10.42.0.1:8080",
              # another program on the clock's own name, and the clock under another of its names
              "http://dawn.local:8000", "http://dawn.local", "https://dawn.local", "https://dawn.local:8443", "http://192.168.1.42:8080",
              "http://dawn.local:8080@evil.example", "http://dawn.local:8080/x", "http://dawn.local:8080?x", "http://dawn.local:8080#x", "ftp://dawn.local:8080",
              "http://dawn.local:08080x", "http://dawn.local:99999999")
    for origin in others:
        async with Socket(app, origin=origin) as s:
            assert s.code == 4403 and not s.got, origin
    async with Socket(app, host="dawn.local", origin="http://dawn.local:8080") as s:
        assert s.code == 4403
    assert not app.state.ws_hub.clients
    # a panel on another origin is let in by naming it, as for the API; `*` there never meant "any page"
    await ctx.cfg_mgr.update({"web": {"cors_origins": ["https://panel.example", "*"]}})
    for origin in ("https://panel.example", "https://PANEL.example/"):
        async with Socket(app, origin=origin) as s:
            assert s.code is None, origin
    for origin in ("http://evil.example", "http://panel.example", "https://panel.example.evil.example"):
        async with Socket(app, origin=origin) as s:
            assert s.code == 4403, origin
    # behind a proxy that passes the name on (Caddy, tailscale serve): the name is one of the clock's once it is in
    # web.allowed_hosts, and the page and its socket are on the same one
    await ctx.cfg_mgr.update({"web": {"allowed_hosts": ["clock.example"]}})
    async with Socket(app, host="clock.example", origin="https://clock.example") as s:
        assert s.code is None
    for origin in ("https://clock.example:8443", "https://other.example", "http://localhost"):
        async with Socket(app, host="clock.example", origin=origin) as s:
            assert s.code == 4403, origin
    # a name that is not the clock's is refused before the origin is looked at (DNS rebinding)
    async with Socket(app, host="rebind.attacker.example:8080", origin="http://rebind.attacker.example:8080") as s:
        assert s.code == 4421
    # the simulator runs under whatever name the developer uses, as before
    monkeypatch.setattr(ctx, "sim", True)
    async with Socket(app, host="laptop.example:8080", origin="http://laptop.example:8080") as s:
        assert s.code is None


def test_origins_are_compared_as_names_not_as_text() -> None:
    from dawn_core.api.guard import host_port
    from dawn_core.api.ws import origin_ok

    assert origin_ok(None, "dawn.local:8080", []) and origin_ok("", "dawn.local:8080", [])
    assert origin_ok("http://dawn.local", "dawn.local", []) and origin_ok("https://Dawn.Local:8443", "dawn.local:8443", [])
    assert origin_ok("http://dawn.local", "dawn.local:80", []) and origin_ok("https://dawn.local:443", "dawn.local", [])
    assert origin_ok("http://[fe80::1]:8080", "[fe80::1]:8080", []) and origin_ok("http://[fe80::1]", "[fe80::1]", [])
    for bad in ("http://dawn.local.evil.example", "http://evil.example/?dawn.local", "http://dawn.local:pw@evil.example", "null", "//", "http:///",
                "http://[fe80::1", "dawn.local", "dawn.local:8080", "*", "http://dawn.local:8081", "https://dawn.local", "http://dawn.local"):
        assert not origin_ok(bad, "dawn.local:8080", ["*"]), bad
    assert not origin_ok("http://dawn.local:8080", None, []) and not origin_ok("http://dawn.local:8080", "", [])  # nothing to be the same as
    assert not origin_ok("http://[fe80::1]:8080", "[fe80::2]:8080", []) and not origin_ok("http://[fe80::1]:8080", "[fe80::1]", [])
    assert origin_ok("https://panel.example", "dawn.local:8080", [" https://panel.example/ "])
    assert [host_port(h) for h in ("dawn.local:8080", "dawn.local", "[fe80::1]:8080", "[fe80::1]", "fe80::1", "x:", "x:abc", "x:999999", " x:80 ", "[::1", "")] == [
        8080, None, 8080, None, None, None, None, None, 80, None, None]


async def test_only_the_clocks_own_kiosk_counts_as_the_face(app, monkeypatch) -> None:
    hub = app.state.ws_hub
    on_a_real_clock(app, monkeypatch)
    nav = {"type": "nav", "action": "turn", "steps": 1}

    def roles() -> list[str | None]:
        return sorted(str(c["role"]) for c in hub.connections())

    async with Socket(app, LAN) as phone:
        phone.say(type="hello", role="face")  # the face page open on a phone, or anything on the network saying so
        phone.say(type="ping", raf_age_ms=10_000_000)
        await phone.settle()
        assert roles() == ["face-remote"]
        # the supervisor neither takes it for a live kiosk (and leaves a dead one alone) nor restarts the kiosk for it
        assert not hub.face_seen() and not hub.face_frozen()
        assert await hub.send_face(nav) == 0  # nor is the knob "taken by a face"
        async with Socket(app, KIOSK, host="localhost:8080") as kiosk:
            kiosk.say(type="hello", role="face")
            await kiosk.settle()
            assert roles() == ["face", "face-remote"] and hub.face_seen()
            n = len(phone.got)
            assert await hub.send_face(nav) == 1
            assert nav in kiosk.got and nav in phone.got[n:]  # a face shown elsewhere follows along as before
        assert roles() == ["face-remote"]
        # a proxy on the box (tailscale serve, Caddy) passing someone on is not the kiosk either
        async with Socket(app, KIOSK, x_forwarded_for="100.64.0.9") as proxied:
            proxied.say(type="hello", role="face")
            await proxied.settle()
            assert roles() == ["face-remote", "face-remote"] and not hub.face_seen()
        phone.say(type="hello", role="control")  # any other role is as given
        await phone.settle()
        assert roles() == ["control"]
    assert roles() == []


async def test_a_remote_face_is_not_someone_at_the_controls(app, monkeypatch) -> None:
    """Cool mode counts an open control page as someone using the clock; a face page, wherever it is shown, is not."""
    from dawn_core.power.service import PowerService

    ctx, hub = app.state.ctx, app.state.ws_hub
    on_a_real_clock(app, monkeypatch)
    power = ctx.svc(PowerService)
    async with Socket(app, LAN) as phone:
        phone.say(type="hello", role="face")
        await phone.settle()
        info = next(iter(hub.info.values()))
        assert info["role"] == "face-remote"
        info["last_seen"] = time.monotonic() + 5000  # would be the newest activity by far if it counted
        before = power.inputs(time.monotonic(), ctx.store.now()).last_activity
        info["role"] = "control"
        assert power.inputs(time.monotonic(), ctx.store.now()).last_activity > before + 4000


# ---- DAWN-07, DAWN-11: the PIN and the sessions made with it -------------------------------------------------------
PIN, MASK = "918273645", "********"


async def set_pin(app, pin: str | None) -> None:
    await app.state.ctx.cfg_mgr.update({"web": {"auth": {"pin": pin}}})


async def test_the_pin_is_never_sent_back(app, tmp_config: Path) -> None:
    ctx = app.state.ctx

    def on_file() -> str | None:
        return yaml.safe_load(tmp_config.read_text())["web"]["auth"]["pin"]

    async with client(app) as c:
        r = await c.get("/api/config")
        assert r.json()["web"]["auth"]["pin"] is None  # no PIN reads as no PIN, so the page can tell
        r = await c.patch("/api/config", json={"web": {"auth": {"pin": PIN}}})
        assert r.status_code == 200 and r.json()["web"]["auth"]["pin"] == MASK and PIN not in r.text
        assert ctx.config.web.auth.pin == PIN == on_file()
        assert (await c.get("/api/config")).status_code == 401
        assert (await c.post("/api/auth/login", json={"pin": PIN})).status_code == 200
        for path in ("/api/config", "/api/config/yaml", "/api/system/backup", "/api/state", "/api/diag"):
            r = await c.get(path)
            assert r.status_code == 200 and PIN not in r.text, path
        assert (await c.get("/api/config")).json()["web"]["auth"]["pin"] == MASK
        shown = yaml.safe_load((await c.get("/api/config/yaml")).json()["yaml"])
        assert shown["web"]["auth"]["pin"] == MASK
        backup = (await c.get("/api/system/backup")).json()
        assert backup["config"]["web"]["auth"]["pin"] == MASK
        assert not any(k.startswith("auth.") for k in backup["db"].get("kv", {}))

        # what was read can be sent back: the mask means "the PIN as it is"
        doc = (await c.get("/api/config")).json()
        doc["general"]["name"] = "Round trip"
        r = await c.put("/api/config", json=doc)
        assert r.status_code == 200 and r.json()["web"]["auth"]["pin"] == MASK and r.json()["general"]["name"] == "Round trip"
        assert ctx.config.web.auth.pin == PIN == on_file()
        r = await c.patch("/api/config", json={"web": {"auth": {"pin": MASK, "session_hours": 12}}})
        assert r.status_code == 200 and ctx.config.web.auth.pin == PIN and ctx.config.web.auth.session_hours == 12
        r = await c.post("/api/system/restore", json=backup)
        assert r.status_code == 200, r.text
        assert ctx.config.web.auth.pin == PIN == on_file()
        assert (await c.get("/api/config")).status_code == 200  # and nobody was signed out by any of that

        # a backup from before this (or a hand-written one) with a PIN in it still sets that PIN
        old = dict(backup, config=dict(backup["config"], web=dict(backup["config"]["web"], auth={"pin": "24680", "session_hours": 12})))
        r = await c.post("/api/system/restore", json=old)
        assert r.status_code == 200 and ctx.config.web.auth.pin == "24680"
        assert (await c.get("/api/config")).status_code == 401  # which is a new PIN: sign in again
        assert (await c.post("/api/auth/login", json={"pin": "24680"})).status_code == 200
        r = await c.patch("/api/config", json={"web": {"auth": {"pin": None}}})
        assert r.status_code == 200 and r.json()["web"]["auth"]["pin"] is None and on_file() is None
        # with no PIN set, the mask coming in is still "as it is": eight stars never become the PIN
        r = await c.patch("/api/config", json={"web": {"auth": {"pin": MASK}}})
        assert r.status_code == 200 and ctx.config.web.auth.pin is None and on_file() is None
        r = await c.post("/api/system/restore", json=backup)  # a backup made with a PIN, on a clock that has none
        assert r.status_code == 200 and ctx.config.web.auth.pin is None
        assert (await c.post("/api/auth/login", json={"pin": MASK})).status_code == 200  # no PIN: anyone is in, as before


def test_the_mask_helpers_copy_and_leave_other_documents_alone() -> None:
    from dawn_core.config import policy

    cfg = DawnConfig.model_validate({"web": {"auth": {"pin": PIN}}})
    doc = cfg.model_dump(mode="json")
    red = policy.redact(doc)
    assert red["web"]["auth"]["pin"] == MASK and doc["web"]["auth"]["pin"] == PIN  # a copy: the live document keeps the PIN
    assert policy.redact(DawnConfig().model_dump(mode="json"))["web"]["auth"]["pin"] is None
    back = policy.unmask(cfg, red)
    assert back["web"]["auth"]["pin"] == PIN and red["web"]["auth"]["pin"] == MASK
    for odd in ({}, {"web": None}, {"web": {"auth": None}}, {"web": {"auth": []}}, {"web": "x"}, {"web": {"auth": {"pin": "1234"}}}, [], "x", None):
        assert policy.unmask(cfg, odd) is odd  # nothing to put back: validation says what it thinks of the rest
    assert policy.redact({"general": {"name": "x"}}) == {"general": {"name": "x"}}


async def test_a_new_pin_signs_old_sessions_out(app) -> None:
    ctx = app.state.ctx
    async with client(app) as early, client(app) as c:
        # a session made while there was no PIN (anyone can have one) is worth nothing once a PIN is set
        assert (await early.post("/api/auth/login", json={})).status_code == 200
        assert early.cookies.get("dawn_session")
        await set_pin(app, PIN)
        assert (await early.get("/api/config")).status_code == 401
        assert (await early.get("/api/auth/status")).json() == {"required": True, "authenticated": False}

        assert (await c.post("/api/auth/login", json={"pin": PIN})).status_code == 200
        assert (await c.get("/api/config")).status_code == 200
        stolen = c.cookies.get("dawn_session")
        # the owner changes the PIN because someone knows it: that someone's session ends with it
        r = await c.patch("/api/config", json={"web": {"auth": {"pin": "13579"}}})
        assert r.status_code == 200
        assert (await c.get("/api/config")).status_code == 401
        async with client(app, cookie=f"dawn_session={stolen}") as thief:
            assert (await thief.get("/api/config")).status_code == 401
            assert (await thief.patch("/api/config", json={"web": {"auth": {"pin": None}}})).status_code == 401
        async with Socket(app, cookie=f"dawn_session={stolen}") as s:
            assert s.code == 4401
        assert (await c.post("/api/auth/login", json={"pin": PIN})).status_code == 401
        assert (await c.post("/api/auth/login", json={"pin": "13579"})).status_code == 200
        assert (await c.get("/api/config")).status_code == 200
        async with Socket(app, cookie=f"dawn_session={c.cookies.get('dawn_session')}") as s:
            assert s.code is None
        # other changes leave sessions alone, and so does the same PIN again
        await ctx.cfg_mgr.update({"general": {"name": "Still signed in"}, "web": {"auth": {"pin": "13579"}}})
        assert (await c.get("/api/config")).status_code == 200
        # the clock's own face never signs in
        async with client(app, KIOSK) as kiosk:
            assert (await kiosk.get("/api/config")).status_code == 200


async def test_a_pin_guess_or_cookie_that_is_not_ascii_is_just_wrong(app) -> None:
    from dawn_core.api.auth import check_token, make_token

    ctx = app.state.ctx
    await set_pin(app, PIN)
    arabic = "".join(chr(0x660 + int(d)) for d in PIN)  # the same digits, written in Arabic-Indic numerals
    guesses = (arabic, PIN + chr(0xE9), chr(0xB2), "caf" + chr(0xE9), "", " " + PIN, PIN + "\n", None, [PIN], {"pin": PIN}, 1.5)
    for i, guess in enumerate(guesses):
        async with client(app, (f"192.168.1.{60 + i}", 50000)) as c:  # each from its own address: the limiter is another test
            r = await c.post("/api/auth/login", json={"pin": guess})
            assert r.status_code == 401 and "dawn_session" not in r.cookies, (guess, r.status_code, r.text)
    # and it counts: the sixth wrong guess from one address waits
    async with client(app, ("192.168.1.99", 50000)) as c:
        codes = [(await c.post("/api/auth/login", json={"pin": arabic})).status_code for _ in range(6)]
        assert codes[:5] == [401] * 5 and codes[5] == 429

    good = make_token(ctx)
    exp, sig = good.split(".", 1)
    superscript = (chr(0xB2) + chr(0xB3)).encode("latin-1")  # digits to str.isdigit(), not to int()
    cookies = [b"x", b"", b".", b"1.2.3", arabic.encode() + b"." + sig.encode(), superscript + b"." + sig.encode(), exp.encode() + b"." + "café".encode(),
               b"9" * 5000 + b"." + sig.encode(), b"1e12." + sig.encode(), b"-1." + sig.encode(),
               exp.encode() + b"." + sig.upper().encode(), b"99999999999." + sig.encode(), b"0." + sig.encode()]
    for cookie in cookies:
        async with client(app, cookie=b"dawn_session=" + cookie) as c:
            r = await c.get("/api/config")
            assert r.status_code == 401, (cookie[:40], r.status_code, r.text)
            assert (await c.get("/api/auth/status")).json()["authenticated"] is False
        async with Socket(app, cookie=b"dawn_session=" + cookie) as s:
            assert s.code == 4401, cookie[:40]
    for token in (None, "", "x", good + "0", arabic + "." + sig, chr(0xB2) + "." + sig, "9" * 5000 + "." + sig, exp + "." + chr(0xE9)):
        assert check_token(ctx, token) is False
    assert check_token(ctx, good) is True
    async with client(app, cookie=f"dawn_session={good}") as c:
        assert (await c.get("/api/config")).status_code == 200


async def test_a_proxy_on_the_box_is_not_the_kiosk(app) -> None:
    """DAWN-08. The kiosk (Chromium on the clock) is let in without the PIN because it comes from the loopback address. So does
    everything `tailscale serve` or another reverse proxy on the box passes on; those say so in a header."""
    await set_pin(app, PIN)
    async with client(app, KIOSK) as c:  # the kiosk itself, and the box's own scripts: as before
        assert (await c.get("/api/config")).status_code == 200
        assert (await c.post("/api/face/wake")).status_code == 200
    async with client(app, ("::1", 40000)) as c:
        assert (await c.get("/api/config")).status_code == 200
    async with Socket(app, KIOSK, host="localhost:8080") as s:
        assert s.code is None
    for header in ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "forwarded", "x-real-ip", "via", "tailscale-user-login"):
        async with client(app, KIOSK, **{header: "100.64.0.9"}) as c:
            assert (await c.get("/api/config")).status_code == 401, header
            assert (await c.post("/api/face/wake")).status_code == 401, header
            assert (await c.get("/api/health")).status_code == 200  # what needs no PIN still needs none
            assert (await c.post("/api/auth/login", json={"pin": PIN})).status_code == 200  # and the PIN lets them in
            assert (await c.get("/api/config")).status_code == 200
        async with Socket(app, KIOSK, **{header.replace("-", "_"): "100.64.0.9"}) as s:
            assert s.code == 4401, header
    async with client(app, LAN) as c:
        assert (await c.get("/api/config")).status_code == 401


# ---- DAWN-12: headers on every answer -----------------------------------------------------------------------------
async def test_every_answer_says_not_in_a_frame(app, monkeypatch) -> None:
    from dawn_core.app import SECURITY_HEADERS

    assert SECURITY_HEADERS["X-Frame-Options"] == "DENY" and "frame-ancestors 'none'" in SECURITY_HEADERS["Content-Security-Policy"]
    assert SECURITY_HEADERS["X-Content-Type-Options"] == "nosniff"

    def check(r, what) -> None:
        for name, value in SECURITY_HEADERS.items():
            assert r.headers.get(name) == value, (what, name, r.status_code)

    async with client(app) as c:
        for path in ("/", "/face/", "/alarms", "/assets/app.js", "/assets/none.js", "/api/state", "/api/config", "/api/nope", "/api/dab/logo/zz", "/docs"):
            check(await c.get(path), path)
        check(await c.post("/api/face/wake"), "a change")
        check(await c.post("/api/system/shutdown", headers={"X-Dawn-Client": "0"}), "refused: no header")  # 403 from the guard
        check(await c.patch("/api/config", json={"web": {"port": 1}}), "refused: locked")
        check(await c.patch("/api/config", json={"general": {"name": ""}}), "refused: invalid")
        check(await c.options("/api/state", headers={"Origin": "http://x.example", "Access-Control-Request-Method": "GET"}), "preflight")
    async with client(app, HOTSPOT_CLIENT) as c:
        r = await c.post("/api/face/wake")
        assert r.status_code == 403
        check(r, "refused: hotspot")
    await set_pin(app, PIN)
    async with client(app) as c:
        r = await c.get("/api/config")
        assert r.status_code == 401
        check(r, "refused: PIN")
    on_a_real_clock(app, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app, client=LAN), base_url="http://rebind.attacker.example:8080") as c:
        r = await c.get("/")
        assert r.status_code == 421
        check(r, "refused: name")


# ---- DAWN-13: playlists stay in the media directory, and a stream is a network stream ---------------------------------
def test_a_playlist_name_stays_inside_the_media_directory(tmp_path: Path) -> None:
    from dawn_core.audio.sources import PlaylistSource, playlist_files, playlist_name_ok

    media, outside = tmp_path / "media", tmp_path / "outside"
    (media / "Jazz" / "Late").mkdir(parents=True)
    outside.mkdir()
    for f in (media / "Jazz" / "a.mp3", media / "Jazz" / "b.flac", media / "Jazz" / "Late" / "c.ogg", media / "song.mp3", outside / "private.mp3",
              tmp_path / "top.mp3"):
        f.write_bytes(b"x")
    (media / "Jazz" / "cover.jpg").write_bytes(b"x")
    (media / "Mix.m3u").write_text("# a list\nJazz/a.mp3\n\n/srv/elsewhere/d.mp3\n")
    (outside / "list.m3u").write_text("/etc/passwd\n")
    (media / "USB").symlink_to(outside)  # the owner's own link to music kept elsewhere: theirs to follow

    def files(name: str) -> list[str]:
        return [str(p) for p in playlist_files(name, str(media))]

    assert files("Jazz") == [str(media / "Jazz" / "a.mp3"), str(media / "Jazz" / "b.flac")]
    assert files("Jazz/Late") == [str(media / "Jazz" / "Late" / "c.ogg")]
    assert files("song.mp3") == [str(media / "song.mp3")] and files("Jazz/a.mp3") == [str(media / "Jazz" / "a.mp3")]
    assert files("Mix") == [str(media / "Jazz" / "a.mp3"), "/srv/elsewhere/d.mp3"]  # the owner's own file: as written
    assert files("USB") == [str(media / "USB" / "private.mp3")]
    assert files("./Jazz") == files("Jazz") and files("Jazz/") == files("Jazz")
    assert files("") == files(".") == [str(media / "song.mp3")]  # the loose files of the media directory itself, as before
    assert files("Nope") == []
    escapes = ("..", "../outside", "../top.mp3", "Jazz/../../outside", "Jazz/../../top.mp3", "Jazz/..", "./../outside", "USB/../../top.mp3",
               str(outside), str(outside / "private.mp3"), str(outside / "list"), "/", "/etc", "//etc", str(tmp_path / "top.mp3"), "a\x00b",
               "../outside/list", "Jazz/../../outside/list")
    for name in escapes:
        assert not playlist_name_ok(name), name
        assert files(name) == [], name

    class NoPlayer:
        pass

    for name in ("../outside", str(outside), "../outside/list"):
        with pytest.raises(FileNotFoundError):  # what a playlist that is not there has always raised: the API answers 400, an alarm falls back
            PlaylistSource(NoPlayer(), name, str(media), tmp_path)  # type: ignore[arg-type]
    assert not list(tmp_path.glob("playlist-*.m3u"))


async def test_a_playlist_outside_the_media_directory_is_not_played(app, tmp_path: Path) -> None:
    from dawn_core.audio.service import AudioService

    audio = app.state.ctx.svc(AudioService)
    stray = tmp_path / "stray"
    stray.mkdir()
    (stray / "private.mp3").write_bytes(b"x")
    async with client(app) as c:
        for name in (str(stray), f"../../../../../../../..{stray}", str(stray / "private.mp3")):
            r = await c.post("/api/audio/play", json={"source": f"playlist:{name}"})
            assert r.status_code == 400 and "no playable files" in r.json()["detail"], (name, r.status_code, r.text)
    assert audio.arbiter.slot("user") is None


def test_only_network_streams_are_played_as_urls() -> None:
    from dawn_core.audio.sources import UrlSource, check_stream_url

    streams = ("http://radio.example/stream.mp3", "https://radio.example:8443/live?x=1&y=2", "HTTPS://RADIO.example/a", "rtsp://cam.example/1",
               "rtmp://live.example/app/key", "rtmps://live.example/app/key", "mms://old.example/station", "mmsh://old.example/s",
               "http://[2001:db8::1]:8000/;stream", "http://user:pw@radio.example/x", "http://192.168.1.10:8000/kitchen.ogg")
    for url in streams:
        assert check_stream_url(url) == url
    others = ("file:///etc/passwd", "/etc/passwd", "etc/passwd", "~/x.mp3", "smb://nas/share/x.mp3", "ytdl://dQw4w9WgXcQ", "av://lavfi:anullsrc",
              "lavfi://anullsrc", "memory://x", "edl://a.mp3;b.mp3", "appending://x", "fd://0", "cdda://", "dvd://", "bd://", "tv://", "-",
              "", " ", "http://", "http:// ", "http:/radio.example/x", "http:radio.example", " http://radio.example/x", "http://radio.example/x\nfile:///etc/passwd",
              "http://radio.example/\x00", "javascript:alert(1)", "data:audio/mp3;base64,AAAA", "ftp://files.example/x.mp3", "sftp://box/x", "concat:/etc/passwd",
              "subfile,,start,0,end,10,,:/etc/passwd", "hls+file:///etc/passwd", "crypto+file:///x", "file://http://x", "slice://0-10@file:///etc/passwd")
    for url in others:
        with pytest.raises(ValueError, match="not a stream address"):
            check_stream_url(url)

    class NoPlayer:
        pass

    with pytest.raises(ValueError):
        UrlSource(NoPlayer(), "file:///etc/passwd")  # type: ignore[arg-type]


async def test_a_file_address_is_refused_before_a_player_is_started(app, monkeypatch) -> None:
    from dawn_core.audio.service import AudioService

    audio = app.state.ctx.svc(AudioService)
    started: list[str] = []
    real = audio.player

    async def player(name: str):
        started.append(name)
        return await real(name)

    monkeypatch.setattr(audio, "player", player)
    async with client(app) as c:
        for url in ("file:///etc/passwd", "/etc/passwd", "smb://nas/share", "av://lavfi:anullsrc"):
            r = await c.post("/api/audio/play", json={"source": f"url:{url}"})
            assert r.status_code == 400 and "not a stream address" in r.json()["detail"], (url, r.status_code, r.text)
        assert started == [] and audio.arbiter.slot("user") is None
        r = await c.post("/api/audio/play", json={"source": "url:http://radio.example/stream.mp3"})
        assert r.status_code == 200 and r.json()["source"] == "url:http://radio.example/stream.mp3", r.text
        assert started


async def test_an_alarm_with_a_file_address_still_rings(app, monkeypatch) -> None:
    """An alarm saved with such an address (before this, or by a hand edit) must not be a silent alarm: its source is
    refused and the next rung of the ladder (the backup chime) plays at once."""
    from dawn_core.alarms import ringing
    from dawn_core.alarms.ringing import RingRequest
    from dawn_core.alarms.service import AlarmService
    from dawn_core.audio.service import AudioService

    monkeypatch.setattr(ringing, "MIN_HEARD_S", {"source": 0.5, "chime": 0.5})
    ctx = app.state.ctx
    alarms, audio = ctx.svc(AlarmService), ctx.svc(AudioService)
    alarms._task.cancel()
    await alarms.start_ring(RingRequest(kind="alarm", label="File", source="url:file:///etc/passwd", volume=50, ramp_seconds=0))
    async with asyncio.timeout(8):
        while alarms.ring is None or alarms.ring.tier != "chime":
            await asyncio.sleep(0.05)
    await alarms.ring.settled()
    r = ctx.store.state.alarms.ringing
    assert r.tier == "chime" and r.fallback and r.source.startswith("chime:") and "not a stream address" in r.fallback_reason
    assert audio.arbiter.slot("alarm").source.kind == "chime"
    await alarms.stop_ringing()


# ---- DAWN-14: the logo cache names files after service ids only -----------------------------------------------------
def test_the_logo_cache_only_takes_service_ids(tmp_path: Path, caplog) -> None:
    from dawn_core.dab.logos import LogoCache
    from dawn_core.dab.welle import norm_sid

    cache = LogoCache(tmp_path / "data")
    victim = tmp_path / "data" / "victim.png"
    victim.write_bytes(b"keep me")
    (tmp_path / "data" / "logos" / "e1c2.jpg").write_bytes(b"old")
    for sid in ("e1c2", "1002", "0", "deadbeef", norm_sid("0xE1C2"), norm_sid(4098), norm_sid(" 0X1002 ")):
        p = cache.store(sid, b"\x89PNG", "image/png")
        assert p == tmp_path / "data" / "logos" / f"{sid}.png" and cache.path_for(sid) == p, sid
    assert not (tmp_path / "data" / "logos" / "e1c2.jpg").exists()  # the old image of the same service goes, as before
    kept = sorted(p.name for p in (tmp_path / "data" / "logos").iterdir())
    for sid in ("../victim", "../../etc/x", "e1c2/../../victim", "/etc/x", "*", "e1c[0-9]", "?" * 4, "", "E1C2", "0xe1c2", "e1c2 ", "e1c2\n", "g123",
                "123456789", "e1c2.png", ".", "..", "a b", norm_sid("../victim"), norm_sid("*"), norm_sid("../../x")):
        assert cache.store(sid, b"evil", "image/png") is None, sid
        assert cache.path_for(sid) is None, sid
    assert cache.store(None, b"evil", "image/png") is None and cache.path_for(None) is None  # type: ignore[arg-type]
    assert victim.read_bytes() == b"keep me"
    assert sorted(p.name for p in (tmp_path / "data" / "logos").iterdir()) == kept
    assert sorted(p.name for p in tmp_path.rglob("*") if p.is_file() and p.parent.name != "logos") == ["victim.png"]
    assert "not a service id" in caplog.text


async def test_a_logo_is_asked_for_by_service_id(app) -> None:
    async with client(app) as c:
        for sid in ("..%2F..%2Fdawn.db", "%2e%2e", "*", "e1c2%00", "x" * 300):
            r = await c.get(f"/api/dab/logo/{sid}")
            assert r.status_code in (200, 404) and "sqlite" not in r.text.lower(), (sid, r.status_code)
            if r.status_code == 200:  # the drawn monogram: a picture made here, not a file
                assert r.headers["content-type"].startswith("image/svg")


# ---- DAWN-21: the events list is bounded -----------------------------------------------------------------------------
async def test_the_events_list_is_bounded(app, monkeypatch) -> None:
    from dawn_core.api import router_state

    ctx = app.state.ctx
    assert router_state.EVENTS_MAX == 1000
    monkeypatch.setattr(router_state, "EVENTS_MAX", 20)
    for i in range(60):
        ctx.db.log_event("test", n=i)
    async with client(app) as c:
        for limit, n in ((None, 20), (5, 5), (20, 20), (21, 20), (10**12, 20), (-1, 0), (0, 0), (-(10**12), 0)):
            r = await c.get("/api/events", params={} if limit is None else {"limit": limit})
            assert r.status_code == 200 and len(r.json()) == n, (limit, r.status_code, len(r.json()))
        assert (await c.get("/api/events", params={"limit": "lots"})).status_code == 422
    monkeypatch.undo()
    async with client(app) as c:
        assert len((await c.get("/api/events")).json()) == 100 or len(ctx.db.recent_events(1000)) < 100  # the default is as it was


# ---- DAWN-09, DAWN-20: what the install files say ------------------------------------------------------------------
def unit_settings(path: Path, section: str) -> list[str]:
    out, inside = [], False
    for line in path.read_text().splitlines():
        line = line.strip()
        if line.startswith("["):
            inside = line == f"[{section}]"
        elif inside and line and not line.startswith("#"):
            out.append(line)
    return out


def test_the_decoders_page_is_for_the_clock_itself() -> None:
    service = unit_settings(ROOT / "deploy" / "systemd" / "dawn-dab.service", "Service")
    assert "IPAddressDeny=any" in service and "IPAddressAllow=localhost" in service
    assert service.index("IPAddressDeny=any") < service.index("IPAddressAllow=localhost")
    assert "User=dawn" in service  # and it is still not root
    # dawn-core talks to it on the loopback address, which is what is still allowed
    assert DawnConfig().dab.welle_url.startswith(("http://127.0.0.1:", "http://localhost:"))


def test_sudo_is_not_asked_whether_a_unit_is_running() -> None:
    rules = [line for line in (ROOT / "deploy" / "sudoers" / "dawn").read_text().splitlines() if line.strip() and not line.lstrip().startswith("#")]
    assert rules and not any("is-active" in line for line in rules)
    assert not any(re.search(r"systemctl\s+\*|NOPASSWD:\s*ALL", line) for line in rules)
    # nothing in dawn-core asks through sudo: `systemctl is-active` needs no privilege
    for src in (ROOT / "core" / "dawn_core").rglob("*.py"):
        for m in re.finditer(r"is-active", src.read_text()):
            line = src.read_text()[: m.end()].splitlines()[-1]
            assert "sudo" not in line, (src, line)


# ---- after the reviews of DAWN-03, DAWN-04a and DAWN-05 --------------------------------------------------------------
def test_a_file_from_before_the_stricter_rules_keeps_its_sections(tmp_path: Path, caplog) -> None:
    """Decoder arguments and the update branch must now be plain. A config.yaml written before that with a value the
    rule refuses would fail validation, and the lenient loader then puts the *whole* section back to its defaults
    (the DAB channel, the unit names, the watchdog...). Such a value alone goes back to its default instead, and
    Diagnostics names it."""
    from dawn_core.config.loader import load_config, load_config_lenient

    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump({"dab": {"welle_args": ["-w", "8000", "--odd=$(id)"], "default_channel": "12B", "service_name": "my-dab", "gain": 30},
                                 "system": {"update_branch": "feature#1", "update_quiet_minutes": 30, "log_tail_lines": 500, "watchdog": False}}))
    cfg, error = load_config_lenient(p)
    assert error and error.endswith("the defaults are used for: dab.welle_args, system.update_branch"), error
    assert cfg.dab.welle_args == DawnConfig().dab.welle_args == ["-w", "8000"]
    assert (cfg.dab.default_channel, cfg.dab.service_name, cfg.dab.gain) == ("12B", "my-dab", 30)  # the rest of the section is the owner's
    assert cfg.system.update_branch == "main"
    assert (cfg.system.update_quiet_minutes, cfg.system.log_tail_lines, cfg.system.watchdog) == (30, 500, False)
    assert "dab.welle_args" in caplog.text and "system.update_branch" in caplog.text  # and the log says so
    with pytest.raises(ValueError):  # a hand edit while dawn-core runs is checked as strictly as the API (the reload keeps the previous config)
        load_config(p)
    # a section with another mistake in it still goes back to its defaults as a whole, the rest stays
    p.write_text(yaml.safe_dump({"dab": {"welle_args": ["--odd=$(id)"], "default_channel": "12B", "no_such_key": 1},
                                 "system": {"update_branch": "feature#1", "update_quiet_minutes": 30}}))
    cfg, error = load_config_lenient(p)
    assert error and error.endswith("the defaults are used for: dab.welle_args, system.update_branch, dab"), error
    assert cfg.dab.default_channel == DawnConfig().dab.default_channel and cfg.system.update_quiet_minutes == 30

    # values the rules accept are read as they are
    p.write_text(yaml.safe_dump({"dab": {"welle_args": ["-w 8000", "-C", "1", "-P"]}, "system": {"update_branch": "claude/fix-1.2_x"}}))
    cfg, error = load_config_lenient(p)
    assert error is None and cfg.dab.welle_args == ["-w", "8000", "-C", "1", "-P"] and cfg.system.update_branch == "claude/fix-1.2_x"
    # a value of the wrong kind is a mistake in the file, reported as before
    p.write_text(yaml.safe_dump({"dab": {"welle_args": "-w 8000", "default_channel": "12B"}, "system": {"update_branch": ["main"]}}))
    cfg, error = load_config_lenient(p)
    assert error and error.endswith("the defaults are used for: dab, system"), error
    # and over the network the rules are the rules
    for bad in ({"dab": {"welle_args": ["--odd=$(id)"]}}, {"system": {"update_branch": "feature#1"}}, {"system": {"update_branch": "a..b"}}):
        with pytest.raises(ValueError):
            DawnConfig.model_validate(bad)


async def test_a_backup_from_before_the_stricter_rules_restores(app) -> None:
    ctx = app.state.ctx
    args = list(ctx.config.dab.welle_args)
    async with client(app) as c:
        backup = (await c.get("/api/system/backup")).json()
        backup["config"]["dab"]["welle_args"] = ["-w", "8000", "--odd=$(id)"]
        backup["config"]["system"]["update_branch"] = "feature#1"
        backup["config"]["general"]["name"] = "From the backup"
        r = await c.post("/api/system/restore", json=backup)
        assert r.status_code == 200, r.text
    assert ctx.config.general.name == "From the backup"
    assert ctx.config.dab.welle_args == args and ctx.config.system.update_branch == "main"


async def test_a_backup_brings_no_secrets_of_another_clock(app) -> None:
    ctx = app.state.ctx
    net = quiet_network(app)
    pw = net.hotspot_password()
    async with client(app) as c:
        assert (await c.post("/api/auth/login", json={})).status_code == 200  # makes the signing secret
        secret = ctx.db.get("auth.secret")
        assert secret
        backup = (await c.get("/api/system/backup")).json()
        assert not [k for k in backup["db"]["kv"] if k.startswith("auth.")]
        backup["db"]["kv"] = {"auth.hotspot_password": "chosen-by-someone-else", "auth.secret": "0" * 64, "auth.anything": "x", "test.note": "kept"}
        r = await c.post("/api/system/restore", json=backup)
        assert r.status_code == 200, r.text
        assert r.json()["restored"]["kv"] == 1  # what was written, not what was offered
    assert ctx.db.get("auth.hotspot_password") == pw == net.hotspot_password()
    assert ctx.db.get("auth.secret") == secret and ctx.db.get("auth.anything") is None
    assert ctx.db.get("test.note") == "kept"


def arriving_at(app, server: str, addr: tuple[str, int] = HOTSPOT_CLIENT) -> AsyncClient:
    """A client whose requests arrive on the clock's address `server` (a server passes that on with each request)."""
    return AsyncClient(transport=ASGITransport(app=app, client=addr), base_url=f"http://{server}:8080", headers={"X-Dawn-Client": "1"})


async def test_the_hotspot_is_told_by_where_a_request_arrived(app) -> None:
    """10.42.0.x is also what a laptop sharing its connection hands out. A clock on such a network is reached on its
    own address there (10.42.0.57, say), never on the hotspot's 10.42.0.1: its owner must not be shut out when the
    internet is down and the clock no longer knows whether it is online."""
    ctx = app.state.ctx
    net = quiet_network(app)
    st = ctx.store.state.system.network

    def state(active: bool, online: bool, ip: str | None) -> None:
        net.hotspot_active = st.hotspot_active = active
        st.online, st.ip = online, ip

    async def may_change(server: str, addr: tuple[str, int] = HOTSPOT_CLIENT) -> bool:
        async with arriving_at(app, server, addr) as c:
            assert (await c.get("/api/state")).status_code == 200
            r = await c.post("/api/face/wake")
            assert r.status_code in (200, 403), r.text
            return r.status_code == 200

    unknown = ((False, False, None), (False, True, "192.168.1.42"), (False, False, "10.42.0.57"), (False, True, "10.42.0.57"))
    for s in unknown:
        state(*s)
        # on the hotspot's own address: the hotspot, whatever the clock believes (dawn-core restarted, NetworkManager kept it up)
        assert not await may_change("10.42.0.1"), s
        assert not await may_change("[::ffff:10.42.0.1]"), s
        # on the clock's own address in a network that uses the range: the home network, online or not
        assert await may_change("10.42.0.57"), s
        assert await may_change("[::ffff:10.42.0.57]"), s
    # while the hotspot is up everything from its range is the hotspot, wherever it arrived
    state(True, False, "10.42.0.1")
    for server in ("10.42.0.1", "10.42.0.57", "192.168.1.42", "dawn.local", "127.0.0.1"):
        assert not await may_change(server), server
    # where it arrived is not known (a proxy on the box passes requests on from 127.0.0.1): by what the clock knows
    for server in ("dawn.local", "127.0.0.1", "192.168.1.42"):
        state(False, False, None)
        assert not await may_change(server), server
        state(False, True, "192.168.1.42")
        assert not await may_change(server), server
        state(False, True, "10.42.0.57")
        assert await may_change(server), server
    # and none of this is about anyone outside the range...
    state(True, False, "10.42.0.1")
    for server in ("192.168.1.42", "dawn.local"):
        assert await may_change(server, LAN) and await may_change(server, KIOSK)
    # ...unless it arrived on the hotspot's own address: a device there can give itself any address it likes, and the
    # range is only what the hotspot hands out. A program on the clock itself is not such a device.
    for s in (*unknown, (True, False, "10.42.0.1")):
        state(*s)
        for addr in (LAN, ("192.168.1.50", 40000), ("169.254.7.7", 40000), ("100.64.0.9", 40000)):
            assert not await may_change("10.42.0.1", addr), (s, addr)
            assert not await may_change("[::ffff:10.42.0.1]", addr), (s, addr)
        assert await may_change("10.42.0.1", KIOSK), s


async def test_pin_guesses_from_the_hotspot_share_one_allowance(app) -> None:
    """Five wrong PINs a minute per address is no limit for someone on the hotspot, who can take any of its 253
    addresses in turn. Everyone on the hotspot shares one allowance; the home network is counted as before."""
    ctx = app.state.ctx
    net = quiet_network(app)
    await set_pin(app, PIN)
    net.hotspot_active = ctx.store.state.system.network.hotspot_active = True
    codes = []
    for i in range(8):
        async with client(app, (f"10.42.0.{20 + i}", 40000)) as c:
            codes.append((await c.post("/api/auth/login", json={"pin": "0000"})).status_code)
    assert codes == [401] * 5 + [429] * 3
    async with client(app, ("10.42.0.99", 40000)) as c:  # the right PIN waits as well, from there
        assert (await c.post("/api/auth/login", json={"pin": PIN})).status_code == 429
    async with client(app, LAN) as c:  # the home network has its own count per address
        assert (await c.post("/api/auth/login", json={"pin": "0000"})).status_code == 401
        assert (await c.post("/api/auth/login", json={"pin": PIN})).status_code == 200
    async with client(app, KIOSK) as c:
        assert (await c.get("/api/config")).status_code == 200


@needs_shell
def test_the_updater_reads_only_the_start_of_its_file(tmp_path: Path) -> None:
    """The file is the dawn user's, the reader is root: a file without end (a link to /dev/zero put there after the
    check) must not be read into memory. A branch name is in the first line; nothing further in is looked at."""
    run, marker = run_updater(tmp_path, "x" * 3_000_000 + "\nDAWN_UPDATE_BRANCH=late\n")
    assert branch_used(run) == "main" and not marker.exists(), run.stdout[-300:]
    run, _ = run_updater(tmp_path, "# a comment\n\nDAWN_UPDATE_BRANCH=claude/x-1\n" + "y" * 3_000_000)
    assert branch_used(run) == "claude/x-1"
    script = (ROOT / "deploy" / "bin" / "dawn-update").read_text()
    line = next(ln for ln in script.splitlines() if "DAWN_UPDATE_BRANCH=" in ln and "sed" in ln)
    assert re.search(r"head -c \d+ ", line) and '"$BRANCH_FILE" 2>/dev/null |' in line  # sed never opens the file itself


@needs_shell
def test_dawn_core_writes_the_branch_file_the_way_the_updater_reads_it(tmp_path: Path) -> None:
    from dawn_core.system.update import branch_file_text

    for branch in ("main", "claude/dawn-security-fixes-b81heb", "v0.5.x", "release/2026-12", "a" * 100):
        cfg = DawnConfig.model_validate({"system": {"update_branch": branch}})
        text = branch_file_text(cfg)
        assert text == f"DAWN_UPDATE_BRANCH={branch}\n"
        run, _ = run_updater(tmp_path, text)
        assert branch_used(run) == branch, run.stdout[-300:]


# ---- after the reviews of DAWN-06..14 --------------------------------------------------------------------------------
def write_web(p: Path, web: str, rest: str = "general:\n  name: Bedside\n") -> None:
    p.write_text(f"version: 2\n{rest}web:\n{web}")


def test_a_pin_written_as_a_number_is_still_a_pin(tmp_path: Path, caplog) -> None:
    """`pin: 4821` in the file is a number to YAML. It failed validation, and at start-up the whole `web` section
    then ran on its defaults: the clock came up with no PIN at all."""
    from dawn_core.config.loader import load_config, load_config_lenient

    p = tmp_path / "config.yaml"
    write_web(p, "  port: 8090\n  auth:\n    pin: 4821\n    session_hours: 12\n")
    cfg, error = load_config_lenient(p)
    assert error is None and cfg.web.auth.pin == "4821" and cfg.web.port == 8090 and cfg.web.auth.session_hours == 12
    assert load_config(p).web.auth.pin == "4821"  # and a hand edit while dawn-core runs is taken the same way
    assert "web.auth.pin is written without quotes" in caplog.text and "4821" not in caplog.text
    # the PIN is the characters written, not what YAML reads in them: 0123 is 83 to YAML (octal), 12:30 is 750 (base
    # 60), 0x1F is 31, and 2026-12-10 is a date. The owner types what the file says.
    as_written = ("0123", "1_000", "12:30", "0x1F", "+12", "1.50", "2026-12-10", "2026-12-10 07:30:00", "0999", "abc", "007", "0", "0.0", "0000")
    for text in as_written:
        write_web(p, f"  auth:\n    pin: {text}\n")
        cfg, error = load_config_lenient(p)
        assert error is None and cfg.web.auth.pin == text, (text, cfg.web.auth.pin)
        p.write_text(f"version: 2\nweb: {{auth: {{pin: {text}}}}}\n")  # written the short way
        assert load_config(p).web.auth.pin == text, text
    for text, pin in (("'0123'", "0123"), ('"4821"', "4821"), ("0123   # the door code", "0123")):
        write_web(p, f"  auth:\n    pin: {text}\n")
        cfg, error = load_config_lenient(p)
        assert error is None and cfg.web.auth.pin == pin, text
    write_web(p, "  auth:\n    pin: 1111\n    pin: 0123\n")  # written twice: the last one, as for every other key
    assert load_config(p).web.auth.pin == "0123"
    write_web(p, '  auth:\n    pin: !!int "0123"\n')  # not a plain value: not read as a PIN, and not no PIN either
    cfg, error = load_config_lenient(p)
    assert error and cfg.web.auth.pin not in (None, "", "83", "123", "0123")
    # no PIN, however it is said
    for text in ("null", "~", "", "no", "false", "off", "''"):
        write_web(p, f"  auth:\n    pin: {text}\n")
        cfg, error = load_config_lenient(p)
        assert error is None and not cfg.web.auth.pin, text


async def test_a_pin_nobody_knows_is_never_saved(tmp_path: Path) -> None:
    """A PIN in the file that cannot be read is replaced, for this run, by one nobody knows: the control page stays
    closed until the file is corrected. The next save of anything else (the equaliser, the brightness) wrote the
    whole configuration, that PIN with it: the owner's own was gone from the file for good."""
    from dawn_core.config.loader import PIN_UNREAD

    p = tmp_path / "config.yaml"
    for written, value in (("[1, 2]", [1, 2]), ("yes", True), ("'********'", "********"), ("{a: 1}", {"a": 1})):
        write_web(p, f"  port: 8090\n  auth:\n    pin: {written}\n    session_hours: 12\n")
        mgr = ConfigManager(p)
        stand_in = mgr.config.web.auth.pin
        assert stand_in and stand_in != value and mgr.last_error, written
        told: list[str | None] = []
        mgr.on_error(told.append)

        def in_file() -> dict:
            assert stand_in not in p.read_text()
            return yaml.safe_load(p.read_text())

        await mgr.update({"display": {"ambient_after_s": 5}})
        assert in_file()["web"]["auth"] == {"pin": value, "session_hours": 12} and in_file()["display"]["ambient_after_s"] == 5
        assert mgr.config.web.auth.pin == stand_in  # still closed
        assert mgr.last_error == PIN_UNREAD and told == [PIN_UNREAD]  # and Diagnostics still says why
        # a whole configuration (a restore, a PUT) is written the same way
        doc = mgr.config.model_dump(mode="json")
        doc["display"]["ambient_after_s"] = 7
        await mgr.replace(doc)
        assert in_file()["web"]["auth"]["pin"] == value and in_file()["display"]["ambient_after_s"] == 7
        assert mgr.last_error == PIN_UNREAD
        # the next start finds what the owner wrote: still closed, nothing else lost
        again = ConfigManager(p)
        assert again.config.web.auth.pin not in (None, "", stand_in, value) and again.last_error
        assert again.config.display.ambient_after_s == 7 and again.config.web.port == 8090
        # a PIN that is set replaces it, and nothing is wrong with the file any more
        await mgr.update({"web": {"auth": {"pin": "2468"}}})
        assert in_file()["web"]["auth"]["pin"] == "2468" and mgr.last_error is None and told[-1] is None
        await mgr.update({"display": {"ambient_after_s": 9}})
        assert in_file()["web"]["auth"]["pin"] == "2468" and ConfigManager(p).config.web.auth.pin == "2468"

    # corrected by hand while dawn-core runs: that PIN is the one saved from then on
    write_web(p, "  auth:\n    pin: [1, 2]\n")
    mgr = ConfigManager(p)
    stand_in = mgr.config.web.auth.pin
    write_web(p, "  auth:\n    pin: '1357'\n")
    assert await mgr.reload() and mgr.config.web.auth.pin == "1357"
    await mgr.update({"display": {"ambient_after_s": 5}})
    assert yaml.safe_load(p.read_text())["web"]["auth"]["pin"] == "1357" and mgr.last_error is None


def test_what_is_written_to_the_file_is_what_is_read_back(tmp_path: Path) -> None:
    """U+0085, U+2028 and U+2029 are line breaks to YAML; written inside single quotes they came back as a space or
    a newline. A PIN holding one was a different PIN after a restart, and a hotspot password made of them came back
    too short, which put the whole `network` section on its defaults."""
    from dawn_core.config.loader import dump_doc, load_config, load_config_lenient, write_config

    odd = ("12\x8534", "a\u2028b", "a\u2029b", "\x85", "x\x85\n y", "\x85 \x85", " lead", "trail ", "'", '"', "a: b", "#x", "- x",
           "multi\nline", "tab\there", "back\\slash", "é😀", "")
    for s in odd:
        doc = {"k": s, s or "empty": [s, {"in": s}]}
        assert yaml.safe_load(dump_doc(doc)) == doc, repr(s)
    cfg = DawnConfig.model_validate({"web": {"auth": {"pin": "12\x8534"}}, "network": {"hotspot": {"password": "\x85" * 8, "ssid": "a\u2028b"}}})
    p = tmp_path / "config.yaml"
    write_config(cfg, p)
    back, error = load_config_lenient(p)
    assert error is None and back == cfg and load_config(p).web.auth.pin == "12\x8534"
    assert back.network.hotspot.password == "\x85" * 8


async def test_a_hand_edit_is_taken_on_a_clock_whose_file_has_an_old_value(tmp_path: Path) -> None:
    """A file written before the decoder's arguments and the update branch had to be plain values starts with the
    defaults for those two. A later edit of the same file, of anything else, was refused over them: its owner could
    change nothing by hand until they had found the two values. The edit is taken as the file is at start-up."""
    p = tmp_path / "config.yaml"

    def write(name: str, dab: str = "  welle_args: ['-c', '--odd=$(id)']\n", branch: str = ".hidden/branch") -> None:
        p.write_text(f"version: 2\ngeneral:\n  name: {name}\ndab:\n  default_channel: 9B\n{dab}system:\n  update_branch: {branch}\n")

    write("Bedside")
    mgr = ConfigManager(p)
    default_args = DawnConfig().dab.welle_args
    assert mgr.config.general.name == "Bedside" and mgr.config.dab.default_channel == "9B"
    assert mgr.config.dab.welle_args == default_args and mgr.config.system.update_branch == "main"
    assert mgr.last_error and "dab.welle_args" in mgr.last_error and "system.update_branch" in mgr.last_error
    told: list[str | None] = []
    mgr.on_error(told.append)
    write("Kitchen")
    assert await mgr.reload()
    assert mgr.config.general.name == "Kitchen" and mgr.config.dab.default_channel == "9B"
    assert mgr.config.dab.welle_args == default_args and mgr.config.system.update_branch == "main"  # still not used
    assert mgr.last_error and "dab.welle_args" in mgr.last_error and "system.update_branch" in mgr.last_error and "$(id)" not in mgr.last_error
    assert told == [mgr.last_error]
    # anything else that is wrong is refused as before, and the configuration in use stays
    write("Hall", dab="  welle_args: 5\n")
    assert not await mgr.reload() and mgr.config.general.name == "Kitchen" and "dab.welle_args" in (mgr.last_error or "")
    # corrected, nothing is said any more
    write("Hall", dab="  welle_args: ['-c', '-T']\n", branch="main")
    assert await mgr.reload() and mgr.last_error is None and told[-1] is None
    assert mgr.config.general.name == "Hall" and mgr.config.dab.welle_args == ["-c", "-T"]


EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "config.example.yaml"
BREAKS = (b"\n\tbroken: [\n", b"\nname: 'no end\n", b"\n---\nsecond: document\n", b"\ncaf\xe9: 1\n", b"\nnul: \x00\n", b"\n}{\n")


async def test_a_file_that_cannot_be_read_does_not_open_a_closed_clock(tmp_path: Path) -> None:
    """A file YAML cannot read at all (a tab, a quote left open, a byte that is not UTF-8) gives the defaults, and the
    defaults have no PIN: a slip anywhere in the file opened a clock its owner had closed. When the file looks as if
    it sets a PIN, no PIN is accepted until it is corrected, and the file is left alone for its owner to correct."""
    from dawn_core.config.loader import FILE_UNREAD

    p = tmp_path / "config.yaml"
    text = EXAMPLE.read_bytes()
    assert b"\n    pin: null\n" in text and b"pin: 23" in text  # the PIN, and a setting that is only called pin
    closed = text.replace(b"\n    pin: null\n", b"\n    pin: '4821'   # the door code\n")
    for slip in BREAKS:
        p.write_bytes(closed + slip)
        mgr = ConfigManager(p)
        stand_in = mgr.config.web.auth.pin
        assert stand_in and stand_in != "4821" and len(stand_in) >= 20, slip
        assert mgr.last_error and FILE_UNREAD in mgr.last_error and "4821" not in mgr.last_error
        # a save changes what is in use, and leaves the file as its owner wrote it
        await mgr.update({"display": {"ambient_after_s": 5}})
        assert p.read_bytes() == closed + slip and mgr.config.display.ambient_after_s == 5
        assert mgr.config.web.auth.pin == stand_in and mgr.last_error == FILE_UNREAD
        await mgr.replace(mgr.config.model_dump(mode="json"))
        assert p.read_bytes() == closed + slip
        # corrected: the PIN is the owner's again, and saves are saved
        p.write_bytes(closed)
        assert await mgr.reload() and mgr.config.web.auth.pin == "4821" and mgr.last_error is None
        await mgr.update({"display": {"ambient_after_s": 7}})
        on_disk = yaml.safe_load(p.read_text())
        assert on_disk["web"]["auth"]["pin"] == "4821" and on_disk["display"]["ambient_after_s"] == 7
    # the file can be read, but its PIN is not where one is read: `auth:` slipped out of `web:`, or `web:` is gone
    start, end = closed.index(b"\n  auth:\n") + 1, closed.index(b"    session_hours: 720\n") + len(b"    session_hours: 720\n")
    block = closed[start:end]
    assert b"pin: '4821'" in block and closed.count(b"\nweb:\n") == 1
    dedented = b"".join(line[2:] for line in block.splitlines(keepends=True))
    moved = (closed.replace(block, dedented), closed.replace(b"\nweb:\n", b"\n"), closed.replace(b"\nweb:\n", b"\nwebb:\n"),
             closed.replace(block, b"") + b"network:\n  auth:\n    pin: '4821'\n")
    for doc in moved:
        p.write_bytes(doc)
        mgr = ConfigManager(p)
        stand_in = mgr.config.web.auth.pin
        assert stand_in and stand_in != "4821" and len(stand_in) >= 20, doc[-200:]
        assert mgr.last_error and FILE_UNREAD in mgr.last_error and "4821" not in mgr.last_error
        await mgr.update({"display": {"ambient_after_s": 5}})
        assert p.read_bytes() == doc and mgr.config.web.auth.pin == stand_in and ConfigManager(p).config.web.auth.pin
    # a clock with no PIN is as open as before, whatever else is called `pin` in its file, and its saves are saved
    for slip in BREAKS:
        p.write_bytes(text + slip)
        mgr = ConfigManager(p)
        assert mgr.config.web.auth.pin is None and mgr.last_error and "PIN" not in mgr.last_error, slip
        await mgr.update({"display": {"ambient_after_s": 5}})
        assert yaml.safe_load(p.read_text())["display"]["ambient_after_s"] == 5 and mgr.last_error is None
    for doc in (text.replace(b"\nweb:\n", b"\n"), text.replace(b"\nweb:\n", b"\nwebb:\n"), text + b"auth:\n  pin: null\n"):
        p.write_bytes(doc)
        mgr = ConfigManager(p)
        assert mgr.config.web.auth.pin is None and mgr.last_error and "PIN" not in mgr.last_error


def test_what_looks_like_a_pin_in_a_file_that_cannot_be_read(tmp_path: Path) -> None:
    from dawn_core.config.loader import looks_closed

    p = tmp_path / "config.yaml"
    yes = ("web:\n  auth:\n    pin: '1234'\n", "web:\n  auth:\n    pin: 1234 # door\n", "web:\n  auth: {pin: \"1\"}\n", "web: {auth: {session_hours: 3, pin: abc}}\n",
           "web:\n\tauth:\n\t\tpin: 1234\n", "web:\n  auth:\n    # the code\n\n    session_hours: 3\n    pin: [1, 2]\n", "auth:\n  pin: yes\n", "web:\n  auth:\n    pin : 9\n")
    no = ("", "pin: 23\n", "web:\n  auth:\n    pin: null\n", "web:\n  auth:\n    pin:\n", "web:\n  auth:\n    pin: ~  # none\n", "web:\n  auth:\n    pin: no\n",
          "web:\n  auth:\n    pin: ''\n", "web:\n  auth: {pin: null, session_hours: 3}\n", "web:\n  auth:  # pin: 1234\n    pin: null\n",
          "web:\n  auth:\n    session_hours: 3\ninputs:\n  button:\n    pin: 23\n", "web:\n  auth: {}\n  pin: 5\n", "# auth:\n#   pin: 1234\n", "author: x\npin: 5\n")
    for text in yes:
        p.write_text(text)
        assert looks_closed(p), text
    for text in no:
        p.write_text(text)
        assert not looks_closed(p), text
    assert not looks_closed(tmp_path / "missing.yaml") and not looks_closed(tmp_path)


def test_a_pin_is_not_undone_by_writing_its_section_twice(tmp_path: Path, caplog) -> None:
    """`web:`, `auth:` or `pin:` written twice is not an error to YAML: the last one counts. When that one set no PIN
    the clock started open, with nothing said, although its file sets a PIN."""
    from dawn_core.config.loader import load_config, load_config_lenient

    p = tmp_path / "config.yaml"
    twice = ("web:\n  auth:\n    pin: '4821'\nweb:\n  port: 8090\n", "web:\n  port: 8090\n  auth:\n    pin: '4821'\n  auth:\n    session_hours: 12\n",
             "web:\n  port: 8090\n  auth:\n    pin: '4821'\n    pin: null\n", "web:\n  port: 8090\n  auth:\n    pin: 4821\n    pin:\n",
             "web: {auth: {pin: '4821'}}\nweb: {port: 8090}\n", "web:\n  auth:\n    pin: '4821'\nweb:\n  port: 8090\n  auth:\n    pin: no\n")
    for text in twice:
        p.write_text("version: 2\ngeneral:\n  name: Bedside\n" + text)
        cfg, error = load_config_lenient(p)
        assert error is None and cfg.web.auth.pin == "4821" and cfg.web.port == 8090 and cfg.general.name == "Bedside", text
        assert load_config(p).web.auth.pin == "4821", text
    assert "written more than once" in caplog.text and "4821" not in caplog.text
    # the last one that sets a PIN is the PIN, as it always was
    p.write_text("web:\n  auth:\n    pin: '1111'\n    pin: '4821'\nweb:\n  auth:\n    pin: '2222'\n")
    assert load_config(p).web.auth.pin == "2222"
    # one that cannot be read stays closed
    for unread in ("[1, 2]", "yes", "{a: b}"):
        p.write_text(f"web:\n  auth:\n    pin: {unread}\nweb:\n  port: 8090\n")
        cfg, error = load_config_lenient(p)
        assert error and cfg.web.auth.pin and len(cfg.web.auth.pin) >= 20 and cfg.web.port == 8090, unread
    # and a file that sets none has none
    for text in ("web:\n  auth:\n    pin: null\n    pin: ~\n", "web:\n  auth:\n    pin: no\nweb:\n  auth:\n    pin: ''\n", "inputs:\n  snooze_button:\n    pin: 23\nweb:\n  port: 8090\n"):
        p.write_text(text)
        cfg, _error = load_config_lenient(p)
        assert cfg.web.auth.pin in (None, ""), text


async def test_no_file_keeps_dawn_core_from_starting(tmp_path: Path) -> None:
    """Reading the file raised for a few of them (`version: .inf`, a few thousand levels of nesting, a directory in
    its place): dawn-core did not start, and with it no alarm."""
    p = tmp_path / "config.yaml"
    huge = "0x" + "f" * 5000
    files = ("version: .inf\n", "version: -.inf\n", "version: .nan\n", "version: 1e999\n", "a: " + "[" * 3000 + "]" * 3000 + "\n", f"web:\n  auth:\n    pin: {huge}\n",
             "\x00", "- a\n- b\n", "just text", "web: [1, 2]\n", "? [a]\n: b\n", "web:\n  auth: 5\n", "1: 2\n", "version: [1]\n")
    for text in files:
        p.write_text(text)
        mgr = ConfigManager(p)
        assert isinstance(mgr.config, DawnConfig), text[:40]
        p.write_text(text + "\n# edited\n")
        await mgr.reload()  # refused or taken, never raised: the watcher that calls it must go on running
        assert isinstance(mgr.config, DawnConfig), text[:40]
    p.write_text(f"web:\n  auth:\n    pin: {huge}\n")
    assert ConfigManager(p).config.web.auth.pin == huge  # a number too long to print is still the characters written
    p.unlink()
    p.mkdir()
    mgr = ConfigManager(p)
    assert mgr.config == DawnConfig() and mgr.last_error
    assert not await mgr.reload() and mgr.last_error


def test_a_write_that_was_cut_short_does_not_spoil_the_next(tmp_path: Path, monkeypatch) -> None:
    """The copy being written is this write's own file: not one left by a write that was cut short (with the file's
    read-only permissions it could not be opened again, and no later save went through), nor one another account put
    there and holds open (it would read the next configuration, the PIN with it). And it is closed to other accounts
    until it has the permissions of the file it replaces."""
    import stat

    from dawn_core.config.loader import load_config, write_config

    p = tmp_path / "config.yaml"
    write_config(DawnConfig(), p)
    os.chmod(p, 0o440)
    tmp = tmp_path / "config.yaml.tmp"
    held = tmp_path / "held"
    held.write_text("half a file")
    os.chmod(held, 0o440)
    os.link(held, tmp)  # the leftover, and somebody else's name for the same file
    seen: list[int] = []
    real = os.fchmod

    def fchmod(fd: int, mode: int) -> None:
        seen.append(stat.S_IMODE(os.fstat(fd).st_mode))
        real(fd, mode)

    monkeypatch.setattr(os, "fchmod", fchmod)
    old_umask = os.umask(0)
    try:
        write_config(DawnConfig.model_validate({"general": {"name": "Kitchen"}, "web": {"auth": {"pin": PIN}}}), p)
    finally:
        os.umask(old_umask)
    assert load_config(p).general.name == "Kitchen" and stat.S_IMODE(p.stat().st_mode) == 0o440 and not tmp.exists()
    assert held.read_text() == "half a file"  # not written through
    assert seen == [0o600]  # what the copy was open to before it was given the file's permissions


def test_refused_pages_cannot_fill_the_journal(caplog, monkeypatch) -> None:
    """A page that is turned away is logged once in ten minutes. The table of origins was emptied when it reached
    fifty: fifty-one origins in turn were a line for every handshake. A client that is not a browser sends whatever
    Origin it likes."""
    import types

    from dawn_core.api import ws

    clock = [1000.0]
    monkeypatch.setattr(ws, "time", types.SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    monkeypatch.setattr(ws, "refusals", ws.RefusalLog())
    table = ws.refusals.origins

    def lines() -> int:
        return sum(1 for r in caplog.records if r.name == "dawn.ws")

    with caplog.at_level("WARNING", logger="dawn.ws"):
        for i in range(5100):
            ws.note_refused(f"http://evil{i % 51}.example", "dawn.local:8080")
            clock[0] += 0.01
        assert 1 <= lines() <= 21 and len(table) <= 50
        assert caplog.text.count("are not listed") == 1  # and that is said, once
        # an origin already told of is not told of again within ten minutes, the others' noise or not
        clock[0] += 601
        caplog.clear()
        ws.note_refused("http://dashboard.lan", "dawn.local:8080")
        ws.note_refused("http://dashboard.lan", "dawn.local:8080")
        assert lines() == 1
        clock[0] += 601
        ws.note_refused("http://dashboard.lan", "dawn.local:8080")
        assert lines() == 2
        # over days the table holds the fifty heard from last
        for i in range(300):
            clock[0] += 601
            ws.note_refused(f"http://page{i}.example", "dawn.local:8080")
        assert len(table) == 50 and "http://page299.example" in table and "http://page0.example" not in table
        # and neither the table nor a line holds more of an origin or a host than 200 characters
        clock[0] += 601
        caplog.clear()
        ws.note_refused("http://" + "a" * 5000, "h" * 5000)
        assert all(len(k) <= 200 for k in table) and len(caplog.records[-1].getMessage()) < 900


def test_a_mistake_under_web_does_not_take_the_pin_away(tmp_path: Path, caplog) -> None:
    """A section that fails validation at start-up runs on its defaults. For `web` that included the PIN: one slip
    anywhere under `web:` opened a clock its owner had closed."""
    from dawn_core.config.loader import load_config_lenient

    p = tmp_path / "config.yaml"
    for slip in ("  port: eighty\n", "  prot: 8080\n", "  cors_origins: http://x\n", "  allowed_hosts:\n    a: b\n"):
        write_web(p, f"{slip}  auth:\n    pin: '{PIN}'\n    session_hours: 12\n")
        cfg, error = load_config_lenient(p)
        assert cfg.web.auth.pin == PIN and cfg.web.auth.session_hours == 12, slip
        assert cfg.web.port == 8080 and cfg.general.name == "Bedside"  # the rest of `web` on its defaults, as before
        assert error and "web (web.auth is kept)" in error and PIN not in error, error
    # a slip in the sign-in settings themselves: the PIN alone is kept
    for slip in ("    session_hours: forever\n", "    session_hours: 0\n", "    pinn: 1\n"):
        write_web(p, f"  auth:\n    pin: '{PIN}'\n{slip}")
        cfg, error = load_config_lenient(p)
        assert cfg.web.auth.pin == PIN and cfg.web.auth.session_hours == 24 * 30 and error and PIN not in error, slip
    # a PIN that is set and cannot be read: nobody gets in from elsewhere until the file is corrected, and nothing says
    # what the stand-in is
    for text in ("[4, 8, 2, 1]", "{a: 1}", "yes", "true", "On", "[]", "{}"):
        write_web(p, f"  port: 8090\n  auth:\n    pin: {text}\n")
        cfg, error = load_config_lenient(p)
        assert cfg.web.auth.pin and len(cfg.web.auth.pin) >= 20, text
        assert error and "no PIN is accepted until it is corrected" in error and cfg.web.auth.pin not in error + caplog.text, error
    a = load_config_lenient(p)[0].web.auth.pin
    assert a != load_config_lenient(p)[0].web.auth.pin  # a new one each start
    # a rule across sections puts every section on its defaults; the PIN stays there too
    clash = "inputs:\n  encoder:\n    enabled: true\n    clk_pin: 5\nalarm_defaults:\n  buzzer:\n    gpio_pin: 5\n"  # each section is fine alone
    write_web(p, f"  port: 8090\n  auth:\n    pin: '{PIN}'\n", rest=clash)
    cfg, error = load_config_lenient(p)
    assert cfg.web.auth.pin == PIN and cfg.web.port == 8080 and cfg.inputs.encoder.clk_pin != 5
    assert error and "web (web.auth is kept)" in error and "inputs" in error and PIN not in error
    write_web(p, f"  port: eighty\n  auth:\n    pin: '{PIN}'\n", rest=clash)
    cfg, error = load_config_lenient(p)
    assert cfg.web.auth.pin == PIN and error and error.count("web") == 2, error
    # nothing kept where there was nothing to keep: no PIN, as before
    for web in ("  port: eighty\n", "  port: eighty\n  auth:\n    pin: null\n", "  port: eighty\n  auth: 7\n", "  - a\n"):
        write_web(p, web)
        cfg, error = load_config_lenient(p)
        assert cfg.web.auth.pin is None and error and error.endswith("the defaults are used for: web"), (web, error)


async def test_a_refused_file_is_explained_without_its_values(app, tmp_config: Path, caplog) -> None:
    """The reason a hand edit was refused goes to the journal, to Diagnostics and to every open page. pydantic's own
    text quotes the value it refused, and that value can be the PIN or the hotspot password."""
    ctx = app.state.ctx
    base = tmp_config.read_text()
    secret = "hunter2-918273645"
    for section, where in ((f"web:\n  auth:\n    pin: ['{secret}']\n", "web.auth.pin"),
                           (f"web:\n  auth: '{secret}'\n", "web.auth"),
                           (f"network:\n  hotspot:\n    password: ['{secret}']\n", "network.hotspot.password"),
                           (f"web:\n  auth:\n    pin: '{secret}'\n    session_hours: {{'{secret}': 1}}\n", "web.auth.session_hours")):
        tmp_config.write_text(base.split("web:")[0] + section)
        assert not await ctx.cfg_mgr.reload()
        error = ctx.cfg_mgr.last_error
        assert error and where in error and "hunter2" not in error and "input_value" not in error, error
        assert ctx.store.state.system.config_error == error
        async with client(app, KIOSK) as c:
            r = await c.post("/api/config/reload")
            assert r.json()["ok"] is False and where in r.json()["error"] and "hunter2" not in r.text
            assert "hunter2" not in (await c.get("/api/state")).text + (await c.get("/api/diag")).text
    assert "hunter2" not in caplog.text and "config reload failed" in caplog.text
    assert ctx.config.web.auth.pin is None  # the last good configuration is still the one in use


async def test_an_earlier_pin_does_not_bring_its_sessions_back(app, tmp_config: Path) -> None:
    """A session is signed with the PIN it was made under, so another PIN ends it. Setting the first PIN again made
    the same key again: a session someone took before the owner changed the PIN came back to life."""
    ctx = app.state.ctx
    await set_pin(app, PIN)
    async with client(app) as c, client(app, KIOSK) as kiosk:
        assert (await c.post("/api/auth/login", json={"pin": PIN})).status_code == 200
        taken = c.cookies.get("dawn_session")
        secret = ctx.db.get("auth.secret")
        assert (await kiosk.patch("/api/config", json={"web": {"auth": {"pin": "13579"}}})).status_code == 200
        assert (await kiosk.patch("/api/config", json={"web": {"auth": {"pin": PIN}}})).status_code == 200
        async with client(app, cookie=f"dawn_session={taken}") as thief:
            assert (await thief.get("/api/config")).status_code == 401
        assert ctx.db.get("auth.secret") != secret
        async with Socket(app, cookie=f"dawn_session={taken}") as s:
            assert s.code == 4401
        assert (await c.get("/api/config")).status_code == 401
        assert (await c.post("/api/auth/login", json={"pin": PIN})).status_code == 200
        assert (await c.get("/api/config")).status_code == 200
        # the same through the file (a hand edit that dawn-core picks up), and by taking the PIN away and setting it again
        for pin in ("24680", PIN):
            tmp_config.write_text(dump_config(ctx.config.model_copy(update={"web": ctx.config.web.model_copy(update={"auth": ctx.config.web.auth.model_copy(update={"pin": pin})})})))
            assert await ctx.cfg_mgr.reload(), ctx.cfg_mgr.last_error
        assert ctx.config.web.auth.pin == PIN and (await c.get("/api/config")).status_code == 401
        assert (await c.post("/api/auth/login", json={"pin": PIN})).status_code == 200
        await set_pin(app, None)
        await set_pin(app, PIN)
        assert (await c.get("/api/config")).status_code == 401
        # a change that is not to the PIN keeps everyone signed in
        assert (await c.post("/api/auth/login", json={"pin": PIN})).status_code == 200
        secret = ctx.db.get("auth.secret")
        await ctx.cfg_mgr.update({"general": {"name": "Still signed in"}, "web": {"auth": {"pin": PIN, "session_hours": 48}}})
        assert ctx.db.get("auth.secret") == secret and (await c.get("/api/config")).status_code == 200


async def test_restoring_a_backup_never_removes_the_pin(app, tmp_config: Path) -> None:
    """A backup carries no PIN. One made on a clock that had none said `pin: null`, and restoring it on a clock with a
    PIN removed that PIN: the clock was open after a restore."""
    ctx = app.state.ctx
    async with client(app) as c:
        without = (await c.get("/api/system/backup")).json()
        assert without["config"]["web"]["auth"]["pin"] is None
        await set_pin(app, PIN)
        assert (await c.post("/api/auth/login", json={"pin": PIN})).status_code == 200
        no_web = dict(without, config={k: v for k, v in without["config"].items() if k != "web"})
        no_auth = dict(without, config=dict(without["config"], web={k: v for k, v in without["config"]["web"].items() if k != "auth"}))
        empty = dict(without, config=dict(without["config"], web=dict(without["config"]["web"], auth={"pin": "", "session_hours": 12})))
        for doc in (without, no_web, no_auth, empty, dict(without, config={})):
            r = await c.post("/api/system/restore", json=doc)
            assert r.status_code == 200, r.text
            assert ctx.config.web.auth.pin == PIN == yaml.safe_load(tmp_config.read_text())["web"]["auth"]["pin"]
            assert (await c.get("/api/config")).status_code == 200  # and whoever restored is still signed in
            async with client(app) as other:
                assert (await other.get("/api/config")).status_code == 401
        # what cannot be a configuration is refused as before, and changes nothing
        for web in (None, [], {"auth": None}, {"auth": {"pin": 1234}}):
            r = await c.post("/api/system/restore", json=dict(without, config=dict(without["config"], web=web)))
            assert r.status_code in (400, 422), (web, r.status_code, r.text)
            assert ctx.config.web.auth.pin == PIN
        # the owner takes the PIN away where they set it
        r = await c.patch("/api/config", json={"web": {"auth": {"pin": None}}})
        assert r.status_code == 200 and ctx.config.web.auth.pin is None


def test_the_helper_that_keeps_the_pin_on_restore() -> None:
    from dawn_core.config import policy

    cfg = DawnConfig.model_validate({"web": {"auth": {"pin": PIN}}})
    for doc in ({}, {"web": {}}, {"web": {"auth": {}}}, {"web": {"auth": {"pin": None}}}, {"web": {"auth": {"pin": ""}}}, {"web": {"auth": {"pin": MASK}}},
                {"general": {"name": "x"}}):
        before = json.dumps(doc)
        assert policy.own_pin(cfg, doc)["web"]["auth"]["pin"] == PIN and json.dumps(doc) == before  # a copy
    for doc in ({"web": None}, {"web": []}, {"web": {"auth": None}}, {"web": {"auth": "x"}}, {"web": {"auth": {"pin": "24680"}}}, {"web": {"auth": {"pin": 7}}}):
        assert policy.own_pin(cfg, doc) is doc
    assert policy.own_pin(DawnConfig(), {"web": {"auth": {"pin": MASK}}})["web"]["auth"]["pin"] is None


async def test_the_config_file_keeps_its_permissions(app, tmp_config: Path) -> None:
    """The file holds the PIN. dawn-core wrote a new copy with the usual permissions over it on every change, so an
    owner who had closed it to the other accounts on the box found it readable by all of them again."""
    ctx = app.state.ctx

    def mode() -> int:
        return tmp_config.stat().st_mode & 0o777

    for want in (0o600, 0o640, 0o644):
        tmp_config.chmod(want)
        await ctx.cfg_mgr.update({"general": {"name": f"Mode {want:o}"}})
        assert mode() == want and f"Mode {want:o}" in tmp_config.read_text()
        assert not tmp_config.with_suffix(".yaml.tmp").exists()
    tmp_config.chmod(0o600)
    async with client(app) as c:
        assert (await c.patch("/api/config", json={"web": {"auth": {"pin": PIN}}})).status_code == 200
    assert mode() == 0o600 and PIN in tmp_config.read_text()
    # a file that is not there yet is made as before
    from dawn_core.config.loader import write_config

    fresh = tmp_config.with_name("fresh.yaml")
    write_config(ctx.config, fresh)
    assert fresh.read_text() == tmp_config.read_text()
    # a copy left behind by an interrupted write, however open, does not decide anything
    tmp_config.with_suffix(".yaml.tmp").write_text("left behind")
    tmp_config.with_suffix(".yaml.tmp").chmod(0o666)
    await ctx.cfg_mgr.update({"general": {"name": "After a stale copy"}})
    assert mode() == 0o600 and "After a stale copy" in tmp_config.read_text()


async def test_the_kiosk_is_the_kiosk_on_a_server_that_listens_on_ipv6_too(app) -> None:
    """A server bound to `::` reports a client on 127.0.0.1 as ::ffff:127.0.0.1. That was not taken for the box
    itself, so with a PIN set the clock's own face was asked for it."""
    await set_pin(app, PIN)
    for addr in (("::ffff:127.0.0.1", 40000), ("::1", 40000), KIOSK):
        async with client(app, addr) as c:
            assert (await c.get("/api/config")).status_code == 200, addr
        async with client(app, addr, **{"X-Forwarded-For": "203.0.113.9"}) as c:
            assert (await c.get("/api/config")).status_code == 401, addr
        async with Socket(app, addr, host="localhost:8080") as s:
            assert s.code is None, addr
    for addr in (("::ffff:192.168.1.50", 40000), ("::ffff:127.0.0.2", 40000), ("127.0.0.2", 40000), ("::2", 40000), ("", 0), ("localhost", 1)):
        async with client(app, addr) as c:
            assert (await c.get("/api/config")).status_code == 401, addr


async def test_restore_says_what_is_wrong_without_this_clocks_pin(app) -> None:
    """The backup's configuration gets this clock's PIN put in before it is validated, and the answer to a refused
    restore was pydantic's own text, which quotes the document it refused: a session that did not know the PIN could
    read it there."""
    ctx = app.state.ctx
    await set_pin(app, PIN)
    clash = {"inputs": {"encoder": {"enabled": True, "clk_pin": 5, "dt_pin": 5}}}
    async with client(app, KIOSK) as c:
        for web in ({"auth": {"pin": MASK}}, {"auth": {"pin": None}}, {"auth": {}}, {}, {"auth": {"pin": MASK, "session_hours": 0}}):
            r = await c.post("/api/system/restore", json={"dawn_backup": 1, "config": {**clash, "web": web}, "db": {}})
            assert r.status_code == 422 and PIN not in r.text and "input_value" not in r.text, r.text
            assert "GPIO pins must be unique" in r.text or "session_hours" in r.text, r.text  # still says what is wrong
        r = await c.post("/api/system/restore", json={"dawn_backup": 1, "config": {"general": {"timezone": "Mars/Phobos"}}, "db": {}})
        assert r.status_code == 422 and "general.timezone" in r.text and PIN not in r.text
        assert (await c.post("/api/system/restore", json={"not": "a backup"})).status_code == 422
    assert ctx.config.web.auth.pin == PIN


async def test_a_whole_document_without_a_pin_in_it_does_not_remove_the_pin(app) -> None:
    ctx = app.state.ctx
    await set_pin(app, PIN)
    async with client(app, KIOSK) as c:
        doc = (await c.get("/api/config")).json()
        for web in ({k: v for k, v in doc["web"].items() if k != "auth"}, dict(doc["web"], auth={"session_hours": 12}), None):
            body = dict(doc, web=web) if web is not None else {k: v for k, v in doc.items() if k != "web"}
            r = await c.put("/api/config", json=body)
            assert r.status_code == 200 and r.json()["web"]["auth"]["pin"] == MASK and ctx.config.web.auth.pin == PIN, (web, r.text)
        async with client(app) as stranger:
            assert (await stranger.get("/api/config")).status_code == 401
        # saying so removes it, as before
        r = await c.put("/api/config", json=dict(doc, web=dict(doc["web"], auth={"pin": None, "session_hours": 12})))
        assert r.status_code == 200 and ctx.config.web.auth.pin is None
        r = await c.put("/api/config", json={k: v for k, v in doc.items() if k != "web"})  # and with no PIN there is none to keep
        assert r.status_code == 200 and ctx.config.web.auth.pin is None


async def test_the_mask_is_not_a_pin(app, tmp_config: Path, tmp_path: Path) -> None:
    """`/api/config/yaml` shows a set PIN as ********. Pasted into config.yaml from there, eight stars became the PIN:
    one that is written in the documentation."""
    from dawn_core.config.loader import load_config_lenient

    ctx = app.state.ctx
    with pytest.raises(ValueError, match="not a PIN"):
        DawnConfig.model_validate({"web": {"auth": {"pin": MASK}}})
    # at start-up: the clock is closed, the rest of `web` is as written, and the log says why
    p = tmp_path / "pasted.yaml"
    write_web(p, f"  port: 8090\n  allowed_hosts: [clock.example]\n  auth:\n    pin: '{MASK}'\n    session_hours: 12\n")
    cfg, error = load_config_lenient(p)
    assert cfg.web.auth.pin and cfg.web.auth.pin != MASK and len(cfg.web.auth.pin) >= 20
    assert cfg.web.port == 8090 and cfg.web.allowed_hosts == ["clock.example"] and cfg.web.auth.session_hours == 12
    assert error and error.endswith("web.auth.pin (it cannot be read, so no PIN is accepted until it is corrected)"), error
    # while dawn-core runs: refused, and the PIN stays the one it was
    await set_pin(app, PIN)
    good = tmp_config.read_text()
    assert PIN in good
    tmp_config.write_text(good.replace(f"pin: '{PIN}'", f"pin: '{MASK}'"))
    assert MASK in tmp_config.read_text()
    assert not await ctx.cfg_mgr.reload()
    assert ctx.config.web.auth.pin == PIN and "web.auth.pin" in ctx.cfg_mgr.last_error and "not a PIN" in ctx.cfg_mgr.last_error
    async with client(app) as c:
        assert (await c.post("/api/auth/login", json={"pin": MASK})).status_code == 401
        assert (await c.post("/api/auth/login", json={"pin": PIN})).status_code == 200
        # the YAML view still shows the mask (it is made without asking whether the mask is a PIN)
        assert yaml.safe_load((await c.get("/api/config/yaml")).json()["yaml"])["web"]["auth"]["pin"] == MASK


async def test_what_a_proxy_adds_is_told_by_name(app) -> None:
    """Named here one by one, not read from the list in the code: taking one off that list has to fail a test."""
    await set_pin(app, PIN)
    proxied = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Forwarded-Server", "X-Forwarded-Port", "X-Forwarded-Ssl", "Forwarded",
               "X-Real-IP", "Via", "Tailscale-User-Login", "Tailscale-User-Name", "Tailscale-Funnel-Request", "Tailscale-Headers-Info", "CF-Connecting-IP",
               "True-Client-IP", "X-Client-IP", "X-Original-Forwarded-For")
    for header in proxied:
        for value in ("100.64.0.9", "", "127.0.0.1"):
            async with client(app, KIOSK, **{header: value}) as c:
                assert (await c.get("/api/config")).status_code == 401, (header, value)
            async with Socket(app, KIOSK, host="localhost:8080", **{header.replace("-", "_"): value}) as s:
                assert s.code == 4401, (header, value)
    # what Chromium on the box sends, and what the clock's own scripts send, is not a proxy's
    own = {"User-Agent": "Mozilla/5.0 (X11; Linux aarch64) Chrome/130", "Accept": "*/*", "Accept-Language": "en", "Cookie": "a=b", "Referer": "http://localhost:8080/face/",
           "Sec-Fetch-Site": "same-origin", "X-Dawn-Client": "1", "X-Requested-With": "x", "Forward": "x", "X-Forward": "x", "Tailscal": "x", "Origin": "http://localhost:8080"}
    async with AsyncClient(transport=ASGITransport(app=app, client=KIOSK), base_url="http://localhost:8080", headers=own) as c:
        assert (await c.get("/api/config")).status_code == 200
        assert (await c.post("/api/face/wake")).status_code == 200


async def test_a_page_of_another_site_is_refused_whoever_its_visitor_is(app, monkeypatch, caplog) -> None:
    """The origin check stands on its own: a visitor who is signed in, who is on the clock itself, or on a clock with
    a PIN, is exactly the visitor a page of another site wants to borrow."""
    from dawn_core.api import ws

    on_a_real_clock(app, monkeypatch)
    monkeypatch.setattr(ws, "refusals", ws.RefusalLog())
    async with Socket(app, KIOSK, host="localhost:8080", origin="http://evil.example") as s:
        assert s.code == 4403
    await set_pin(app, PIN)
    async with client(app) as c:
        assert (await c.post("/api/auth/login", json={"pin": PIN})).status_code == 200
        cookie = f"dawn_session={c.cookies.get('dawn_session')}"
    for addr, host in ((LAN, "dawn.local:8080"), (KIOSK, "localhost:8080")):
        for origin in ("http://evil.example", "http://dawn.local:8000", "http://localhost:3000"):
            async with Socket(app, addr, host=host, origin=origin, cookie=cookie) as s:
                assert s.code == 4403 and not s.got, (addr, origin)
        async with Socket(app, addr, host=host, origin=f"http://{host}", cookie=cookie) as s:
            assert s.code is None
    # the owner of a dashboard or a proxy finds out from the log why nothing updates; once, not at every retry
    assert caplog.text.count("'http://evil.example' was refused the live connection") == 1 and "web.cors_origins" in caplog.text
    assert caplog.text.count("was refused the live connection") == 3


async def test_a_crash_is_answered_with_the_headers_too(app, monkeypatch) -> None:
    from dawn_core.app import SECURITY_HEADERS

    def boom(*a, **kw):
        raise RuntimeError("a bug")

    monkeypatch.setattr(app.state.ctx.db, "recent_events", boom)
    async with AsyncClient(transport=ASGITransport(app=app, client=LAN, raise_app_exceptions=False), base_url="http://dawn.local:8080") as c:
        r = await c.get("/api/events")
        assert r.status_code == 500 and r.text == "Internal Server Error"
        for name, value in SECURITY_HEADERS.items():
            assert r.headers.get(name) == value, name
    async with client(app) as c:  # and the exception still reaches the server's log (and a test that would hide a bug)
        with pytest.raises(RuntimeError, match="a bug"):
            await c.get("/api/events")


async def test_a_listed_origin_may_show_the_clock_in_a_frame(app) -> None:
    """A dashboard that frames the clock's page worked before the anti-framing headers. The origins the owner already
    trusts to call the API (`web.cors_origins`) may frame; nobody else, and by default nobody."""
    from dawn_core.app import SECURITY_HEADERS, security_headers

    ctx = app.state.ctx
    assert security_headers([]) is SECURITY_HEADERS and security_headers(["*"]) is SECURITY_HEADERS
    assert security_headers(["http://x; script-src *", "https://a.example,https://b.example", "https://a b", "javascript:1", "", "'none'", "https://x/path"]) is SECURITY_HEADERS
    await ctx.cfg_mgr.update({"web": {"cors_origins": ["https://panel.example", "*", "http://ha.local:8123/", "http://x; default-src *", "https://panel.example", "http://[fd00::2]:8123"]}})
    async with client(app) as c:
        for path in ("/", "/face/", "/api/state", "/api/nope"):
            r = await c.get(path)
            assert r.headers["Content-Security-Policy"] == "frame-ancestors 'self' https://panel.example http://ha.local:8123 http://[fd00::2]:8123", path
            assert "X-Frame-Options" not in r.headers and r.headers["X-Content-Type-Options"] == "nosniff" and r.headers["Referrer-Policy"] == "same-origin"
    await ctx.cfg_mgr.update({"web": {"cors_origins": []}})
    async with client(app) as c:
        r = await c.get("/")
        assert r.headers["X-Frame-Options"] == "DENY" and r.headers["Content-Security-Policy"] == "frame-ancestors 'none'"


def test_the_schemes_a_stream_may_have_are_these() -> None:
    from dawn_core.audio.sources import STREAM_SCHEMES, check_stream_url, playlist_name_ok, source_problem

    assert STREAM_SCHEMES == {"http", "https", "rtsp", "rtmp", "rtmps", "mms", "mmsh", "mmst"}
    for url in ("udp://239.0.0.1:1234", "rtp://239.0.0.1:1234", "tcp://10.0.0.1:9", "srt://h:9", "gopher://h/x", "icy://radio.example/x", "tls://h:1", "unix:///run/x",
                "http://radio.example/a\x85b", "http://radio.example/a b", "http://radio.example/a b", "http://radio.example/a\x7fb"):
        with pytest.raises(ValueError, match="not a stream address"):
            check_stream_url(url)
    assert "not a stream address" in source_problem("url:file:///etc/passwd") and "not a stream address" in source_problem("url:")
    for ref in ("url:http://radio.example/x", "chime:gentle_bell", "dab:0x1002", "playlist:Jazz", "playlist:/etc", "last-played", "", "nonsense"):
        assert source_problem(ref) is None, ref
    # a name longer than a file name can be is "no such playlist", not an error from the file system
    assert not playlist_name_ok("x" * 256) and not playlist_name_ok("Jazz/" + "é" * 128) and playlist_name_ok("x" * 255) and playlist_name_ok("a/" * 200 + "b")


def add_presets(ctx, *sources: str) -> None:
    from dawn_core.db.models import PresetRow

    with ctx.db.session() as s:
        for n, source in enumerate(sources):
            s.add(PresetRow(label=f"P{n}", source=source, position=n))
        s.commit()


async def test_a_preset_that_cannot_be_played_is_passed_over(app, caplog) -> None:
    """Next-preset raised on a preset whose source is refused (and, before that, on one whose playlist is gone): the
    button and the knob answered with an error at every press and never got past it."""
    from dawn_core.audio.service import AudioService
    from dawn_core.inputs.service import InputService

    ctx = app.state.ctx
    audio = ctx.svc(AudioService)
    a, c_ = "url:http://radio.example/a.mp3", "url:http://radio.example/c.mp3"
    add_presets(ctx, a, "url:/var/lib/dawn/media/local.mp3", "playlist:gone", c_, "url:file:///etc/passwd")
    async with client(app) as c:
        heard = []
        for _ in range(5):
            r = await c.post("/api/presets/next")
            assert r.status_code == 200, r.text
            heard.append(r.json()["preset"]["source"])
            assert audio.arbiter.slot("user").source.ref == heard[-1] == ctx.db.get("audio.last_source")
        assert heard == [a, c_, a, c_, a]
        back = [(await c.post("/api/presets/prev")).json()["preset"]["source"] for _ in range(3)]
        assert back == [c_, a, c_]
        # the knob takes the same way
        await ctx.svc(InputService).controller.a.next_preset()
        assert audio.arbiter.slot("user").source.ref == a
        assert "cannot be played" in caplog.text and "not a stream address" in caplog.text
        # from standby the last one played comes back; when that one cannot be played, the next that can
        await audio.stop_level("user")
        assert (await c.post("/api/presets/next")).json()["preset"]["source"] == a
        await audio.stop_level("user")
        ctx.db.set("audio.last_source", "playlist:gone")
        assert (await c.post("/api/presets/next")).json()["preset"]["source"] == c_
    # none can be played: an answer, and nothing playing
    from dawn_core.db.models import PresetRow
    from sqlmodel import delete

    await audio.stop_level("user")
    with ctx.db.session() as s:
        s.exec(delete(PresetRow))  # type: ignore[arg-type]
        s.commit()
    add_presets(ctx, "url:file:///etc/passwd", "playlist:gone")
    async with client(app) as c:
        r = await c.post("/api/presets/next")
        assert r.status_code == 200 and r.json() == {"preset": None} and audio.arbiter.slot("user") is None


async def test_the_sleep_timer_says_when_it_has_nothing_to_play(app) -> None:
    from dawn_core.alarms.timers import TimerService
    from dawn_core.audio.service import AudioService

    ctx = app.state.ctx
    audio, timers = ctx.svc(AudioService), ctx.svc(TimerService)
    async with client(app) as c:
        for last in ("url:file:///etc/passwd", "url:udp://239.0.0.1:1234", "url:radio.example/stream", "playlist:gone"):
            ctx.db.set("audio.last_source", last)
            audio._last_source = last
            r = await c.post("/api/timers/sleep", json={"minutes": 15})
            assert r.status_code == 400 and "Nothing to play for the sleep timer" in r.json()["detail"], (last, r.status_code, r.text)
            assert audio.arbiter.slot("sleep") is None and ctx.store.state.timers.sleep is None
        ctx.db.set("audio.last_source", "url:http://radio.example/a.mp3")
        audio._last_source = "url:http://radio.example/a.mp3"
        r = await c.post("/api/timers/sleep", json={"minutes": 15})
        assert r.status_code == 200 and audio.arbiter.slot("sleep") is not None
        assert (await c.delete("/api/timers/sleep")).status_code == 200
    await timers.cancel_sleep(resume=False)


async def test_a_sound_that_would_not_be_played_is_refused_when_it_is_saved(app) -> None:
    """A new alarm or preset with an address that is not a stream was saved without a word; the alarm then rang its
    backup chime. Now the page says so. What is already stored stays editable (its time, its label)."""
    from dawn_core.alarms.service import AlarmService
    from dawn_core.db.models import AlarmRow, PresetRow

    ctx = app.state.ctx
    alarms = ctx.svc(AlarmService)
    alarm = {"time": "06:30", "label": "Work", "days": [0, 1, 2, 3, 4], "source": "url:http://radio.example/a.mp3"}
    async with client(app) as c:
        for bad in ("url:file:///etc/passwd", "url:/var/lib/dawn/media/x.mp3", "url:udp://239.0.0.1:1234", "url:"):
            r = await c.post("/api/alarms", json=dict(alarm, source=bad))
            assert r.status_code == 422 and "not a stream address" in r.json()["detail"], (bad, r.text)
            r = await c.post("/api/presets", json={"label": "Local", "source": bad})
            assert r.status_code == 422 and "not a stream address" in r.json()["detail"], (bad, r.text)
        for good in ("url:http://radio.example/a.mp3", "chime:gentle_bell", "dab:0x1002", "playlist:Jazz", "last-played"):
            r = await c.post("/api/alarms", json=dict(alarm, source=good))
            assert r.status_code == 201, (good, r.text)
        aid = r.json()["id"]
        assert (await c.put(f"/api/alarms/{aid}", json=dict(alarm, source="url:file:///etc/passwd"))).status_code == 422
        assert alarms.get(aid).source == "last-played"
        # an alarm stored with such a sound (before this, a restored backup): its time and label can still be changed
        with ctx.db.session() as s:
            row = s.get(AlarmRow, aid)
            row.source = "url:file:///home/pi/song.mp3"
            s.add(row)
            s.commit()
        alarms._invalidate()
        r = await c.put(f"/api/alarms/{aid}", json=dict(alarm, time="07:15", label="Later", source="url:file:///home/pi/song.mp3"))
        assert r.status_code == 200 and r.json()["time"] == "07:15" and alarms.get(aid).source == "url:file:///home/pi/song.mp3"
        assert (await c.put(f"/api/alarms/{aid}", json=dict(alarm, source="url:file:///other"))).status_code == 422
        assert (await c.put(f"/api/alarms/{aid}", json=dict(alarm, source="chime:birds"))).status_code == 200
        assert (await c.put("/api/alarms/99999", json=alarm)).status_code == 404
        # the same for a preset
        r = await c.post("/api/presets", json={"label": "Radio", "source": "url:http://radio.example/a.mp3"})
        assert r.status_code == 200
        pid = r.json()["id"]
        assert (await c.put(f"/api/presets/{pid}", json={"label": "Radio", "source": "url:file:///x"})).status_code == 422
        with ctx.db.session() as s:
            row = s.get(PresetRow, pid)
            row.source = "url:/var/lib/dawn/media/local.mp3"
            s.add(row)
            s.commit()
        r = await c.put(f"/api/presets/{pid}", json={"label": "Renamed", "source": "url:/var/lib/dawn/media/local.mp3"})
        assert r.status_code == 200
        assert (await c.put(f"/api/presets/{pid}", json={"label": "Renamed", "source": "playlist:Jazz"})).status_code == 200


async def test_the_check_before_an_alarm_says_its_sound_will_not_be_played(app, monkeypatch) -> None:
    """Diagnostics shows what the next alarm will ring on. An address that is refused is known beforehand."""
    from dawn_core.alarms.service import AlarmService
    from dawn_core.audio.service import AudioService
    from dawn_core.db.models import AlarmRow

    alarms = app.state.ctx.svc(AlarmService)
    row = AlarmRow(id=7, label="File", time="06:30", days="0", source="url:file:///etc/passwd")
    problems, pending, start = await alarms._check(row, (7, "2026-12-14T06:30:00"), row.source)
    assert any("not a stream address" in p for p in problems) and not pending and start in ("chime", "buzzer"), (problems, start)
    problems, _, _ = await alarms._check(row, (7, "2026-12-14T06:30:00"), "url:http://radio.example/a.mp3")
    assert not any("not a stream address" in p for p in problems)
    # with nothing to play to, the ring starts on the buzzer: a refused address does not move it up to the chime
    monkeypatch.setattr(app.state.ctx.svc(AudioService), "has_output", lambda: False)
    problems, _, start = await alarms._check(row, (7, "2026-12-14T06:30:00"), row.source)
    assert start == "buzzer" and "no audio output found" in problems, (problems, start)
