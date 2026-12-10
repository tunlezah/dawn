"""Regression tests for the security review of December 2026 (DAWN-01 ...). Each one failed on the code as reviewed.

The web tests talk to the app at the ASGI level with the path a server hands over (percent-decoded, not tidied):
httpx would normalise `..` away before the request left, which is what a browser does and an attacker does not."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import unquote

import pytest
import yaml
from httpx import ASGITransport, AsyncClient

from dawn_core.app import create_app, file_under
from dawn_core.config import ConfigManager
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


# ---- DAWN-01: the device name is data ---------------------------------------------------------------------------------
GOOD_NAMES = ["Dawn", "Bedroom clock", "Mark's clock", "Kids & co", "a/b|c", "Zoë's Wecker", "réveil ☀️ 🌅", "Dawn (sim)", "#1", "100%", "x" * NAME_MAX, "$(id)", "`id`", "'quoted'"]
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
    """install.sh reads general.name back with grep: an accepted name is a plain or single-quoted scalar on one line."""
    for name in [*GOOD_NAMES, "123", "true", "null", "~", "- x", "a: b", "it''s", "'", "''", "a" * 31 + " " + "b" * 31]:
        cfg = DawnConfig.model_validate({"general": {"name": name}})
        text = yaml.safe_dump(cfg.model_dump(mode="json"), sort_keys=False, allow_unicode=True)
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
        assert (await c.get("/api/config")).json()["general"]["name"] == "Old name"


# ---- DAWN-01: the scripts that run as root -------------------------------------------------------------------------------
needs_shell = pytest.mark.skipif(shutil.which("bash") is None or shutil.which("sed") is None, reason="needs bash and sed")
SHAIRPORT_CONF = ROOT / "deploy" / "shairport-sync" / "shairport-sync.conf"


def run_airplay_name(tmp_path: Path, name: str) -> tuple[subprocess.CompletedProcess[str], str, Path]:
    """The real dawn-airplay-name on a copy of the shairport-sync config (only the config's path is changed), with
    systemctl stubbed. Returns the run, the config's name line and a marker that a payload would create."""
    lab = tmp_path / "lab"
    lab.mkdir(exist_ok=True)
    conf = lab / "shairport-sync.conf"
    conf.write_text(SHAIRPORT_CONF.read_text())
    script = (ROOT / "deploy" / "bin" / "dawn-airplay-name").read_text()
    assert script.count("conf=/etc/shairport-sync.conf") == 1
    (lab / "dawn-airplay-name").write_text(script.replace("conf=/etc/shairport-sync.conf", f"conf={conf}"))
    (lab / "systemctl").write_text(f'#!/bin/sh\necho "$*" >>"{lab}/systemctl.log"\n')
    (lab / "systemctl").chmod(0o755)
    marker = lab / "pwned"
    marker.unlink(missing_ok=True)
    env = {**os.environ, "PATH": f"{lab}:{os.environ['PATH']}", "MARK": str(marker)}
    r = subprocess.run(["bash", str(lab / "dawn-airplay-name"), name], env=env, capture_output=True, text=True, timeout=30, cwd=lab)
    line = next(ln for ln in conf.read_text().splitlines() if re.match(r"\s*name\s*=", ln))
    return r, line, marker


@needs_shell
def test_the_airplay_name_script_treats_the_name_as_data(tmp_path: Path) -> None:
    before = [ln for ln in SHAIRPORT_CONF.read_text().splitlines() if not re.match(r"\s*name\s*=", ln)]
    payloads = ['Bedroom|;e touch "$MARK";#', "Bedroom|;e touch $MARK;#", "x|e touch $MARK\n", "a\ne touch $MARK", "a\\\ne touch $MARK\n#",
                f"x|;w {tmp_path}/lab/pwned\n", '";\nrun_this_before_play_begins = "/bin/touch $MARK', "$(touch $MARK)", "`touch $MARK`"]
    for name in payloads:
        r, line, marker = run_airplay_name(tmp_path, name)
        assert r.returncode == 0, (name, r.stderr)
        assert not marker.exists(), f"the name {name!r} ran a command"
        assert line.count('"') == 2, (name, line)  # still one quoted string
        conf = (tmp_path / "lab" / "shairport-sync.conf").read_text().splitlines()
        assert [ln for ln in conf if not re.match(r"\s*name\s*=", ln)] == before, name  # nothing else in the file changed
    # names keep every character a name may hold, exactly
    for name in GOOD_NAMES + ["pipe|pipe", "a & b", "&&&", "back/slash", "-n", "--help"]:
        r, line, _ = run_airplay_name(tmp_path, name)
        assert r.returncode == 0 and re.match(r'\s*name\s*=\s*"(.*)";', line).group(1) == name, (name, line, r.stderr)
    assert 'name = "Dawn";' in run_airplay_name(tmp_path, "")[1]
    assert 'name = "Dawn";' in run_airplay_name(tmp_path, '"\\\n')[1]
    assert (tmp_path / "lab" / "systemctl.log").read_text().splitlines()[-1] == "try-restart shairport-sync.service"


@needs_shell
def test_install_sh_hands_the_name_over_as_an_argument(tmp_path: Path) -> None:
    text = (ROOT / "deploy" / "install.sh").read_text()
    m = re.search(r"^AIRPLAY_NAME=.*?^/usr/local/bin/dawn-airplay-name [^\n]*$", text, re.S | re.M)
    assert m, "install.sh no longer sets the AirPlay name through dawn-airplay-name"
    # nothing read from the config file is spliced into a sed program any more
    assert not re.search(r"sed [^\n]*\$\(grep[^\n]*config\.yaml", text)
    lab = tmp_path / "lab"
    lab.mkdir()
    (lab / "capture").write_text('#!/bin/sh\nprintf "%s" "$1" >"$(dirname "$0")/got"\n')
    (lab / "capture").chmod(0o755)
    block = m.group(0).replace("/etc/dawn/config.yaml", str(lab / "config.yaml")).replace("/usr/local/bin/dawn-airplay-name", str(lab / "capture"))
    marker = lab / "pwned"
    for name in [*GOOD_NAMES, "Dawn/;e touch $MARK;#", "Bedroom|;e touch $MARK;#", "it''s", "123", "true", "a: b"]:
        (lab / "config.yaml").write_text(yaml.safe_dump({"version": 2, "general": {"name": name, "timezone": "UTC"}, "airplay": {"name": "other"}},
                                                        sort_keys=False, allow_unicode=True))
        r = subprocess.run(["bash", "-c", "set -euo pipefail\n" + block], env={**os.environ, "MARK": str(marker)}, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, (name, r.stderr)
        assert (lab / "got").read_text() == name, name
        assert not marker.exists(), f"the name {name!r} ran a command"
    (lab / "config.yaml").write_text("version: 2\n")  # no name at all
    subprocess.run(["bash", "-c", "set -euo pipefail\n" + block], check=True, timeout=30)
    assert (lab / "got").read_text() == "Dawn"
