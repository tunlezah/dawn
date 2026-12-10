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
    """install.sh reads general.name back with grep: an accepted name is a plain or single-quoted scalar on one line."""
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
    # install.sh asks for the name only: it restarts shairport-sync itself, once, at its end
    r, line, _ = run_airplay_name(tmp_path, "Quiet", DAWN_AIRPLAY_NO_RESTART="1")
    assert r.returncode == 0 and 'name = "Quiet";' in line and not (tmp_path / "lab" / "systemctl.log").exists()
    # bytes that are no text at all, in locales where a backslash can be half a character: still data, whatever the
    # locale of the caller (the script works byte by byte)
    raws = [b"caf\xe9|;e touch $MARK;#", b"\x81\\|;e touch $MARK;#", b"\x95\\&\\1|e touch $MARK", b"\xff\xfe|;e touch $MARK\n#", b"\xc2\x85|;e touch $MARK"]
    for raw in raws:
        for locale in ("C", "C.UTF-8", "ja_JP.SJIS", "zh_CN.GB18030", "zh_TW.BIG5"):
            r, line, marker = run_airplay_name(tmp_path, raw, LC_ALL=locale, LANG=locale)
            assert r.returncode == 0 and not marker.exists(), (raw, locale, r.stderr)
            assert line.count('"') == 2 and "\\" not in line, (raw, locale, line)
            assert other_lines(tmp_path / "lab" / "shairport-sync.conf") == before, (raw, locale)


def install_sh_name_block() -> str:
    """The lines of install.sh that read the name out of config.yaml and hand it to dawn-airplay-name."""
    text = (ROOT / "deploy" / "install.sh").read_text()
    m = re.search(r"^AIRPLAY_NAME=.*?^[^#\n]*/usr/local/bin/dawn-airplay-name [^\n]*$", text, re.S | re.M)
    assert m, "install.sh no longer sets the AirPlay name through dawn-airplay-name"
    # nothing read from the config file is spliced into a sed program any more
    assert not re.search(r"sed [^\n]*\$\(grep[^\n]*config\.yaml", text)
    return m.group(0)


@needs_shell
def test_install_sh_hands_the_name_over_as_an_argument(tmp_path: Path) -> None:
    lab = tmp_path / "lab"
    lab.mkdir()
    (lab / "capture").write_text('#!/bin/sh\nprintf "%s" "$1" >"$(dirname "$0")/got"\n')
    (lab / "capture").chmod(0o755)
    block = install_sh_name_block().replace("/etc/dawn/config.yaml", str(lab / "config.yaml")).replace("/usr/local/bin/dawn-airplay-name", str(lab / "capture"))
    marker = lab / "pwned"
    for name in [*GOOD_NAMES, "Dawn/;e touch $MARK;#", "Bedroom|;e touch $MARK;#", "it''s", "123", "true", "a: b"]:
        # the file as dawn-core writes it
        (lab / "config.yaml").write_text(dump_config(DawnConfig.model_validate({"general": {"name": name}, "airplay": {"name": "other"}})))
        r = subprocess.run(["bash", "-c", "set -euo pipefail\n" + block], env={**os.environ, "MARK": str(marker)}, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, (name, r.stderr)
        assert (lab / "got").read_text() == name, name
        assert not marker.exists(), f"the name {name!r} ran a command"
    (lab / "config.yaml").write_text("version: 2\n")  # no name at all
    subprocess.run(["bash", "-c", "set -euo pipefail\n" + block], check=True, timeout=30)
    assert (lab / "got").read_text() == "Dawn"


@needs_shell
def test_install_sh_with_a_hand_edited_config_file(tmp_path: Path) -> None:
    """install.sh greps the file itself, so neither the schema nor the tidy-up has seen what it reads: a config.yaml
    edited by hand (or by the dawn user) goes through the real script, and must stay data all the way."""
    before = other_lines(SHAIRPORT_CONF)
    single, double = "'", '"'
    raw_lines = ["  name: x|;e touch $MARK;#", '  name: "x\\"|;e touch $MARK;#"', "  name: 'x\\|;e touch $MARK;#'", '  name: "a\\nb|;e touch $MARK;#"',
                 "  name: $(touch $MARK)", "  name: `touch $MARK`", "  name: x&\\1", "  name: |", f"  name: {single * 4}", f"  name: {double}", f"  name: {single}",
                 "  name: Dawn/;e touch $MARK;#", "  name: x\\", '  name: "; run_this_before_play_begins = "/bin/touch $MARK', "name:", "  name:    "]
    for raw in raw_lines:
        script, conf, marker = airplay_lab(tmp_path)
        cfg = script.parent / "config.yaml"
        cfg.write_text(f"version: 2\ngeneral:\n{raw}\n  timezone: UTC\n")
        block = install_sh_name_block().replace("/etc/dawn/config.yaml", str(cfg)).replace("/usr/local/bin/dawn-airplay-name", str(script))
        env = {**os.environ, "PATH": f"{script.parent}:{os.environ['PATH']}", "MARK": str(marker)}
        r = subprocess.run(["bash", "-c", "set -euo pipefail\n" + block], env=env, capture_output=True, text=True, timeout=30, cwd=script.parent)
        assert r.returncode == 0, (raw, r.stderr)
        assert not marker.exists(), f"{raw!r} ran a command"
        assert name_line(conf).count('"') == 2, (raw, name_line(conf))
        assert other_lines(conf) == before, raw
        # install.sh restarts shairport-sync itself, with the other services at its end: not here as well
        assert not (script.parent / "systemctl.log").exists(), raw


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


def another(value):
    """A valid value of the same kind that differs."""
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
            r = await c.patch("/api/config", json=nest(path, another(dig(before, path))))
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
            dig(doc, parent)[leaf] = another(dig(before, path))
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
    for state in ((False, False, None), (False, True, "192.168.1.42"), (False, False, "10.42.0.57"), (False, True, "10.42.0.1")):
        hotspot(*state)
        async with client(app, HOTSPOT_CLIENT) as c:
            await refused(c)
    # ...unless the clock is itself an online member of a network that uses the same addresses
    hotspot(False, True, "10.42.0.57")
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
