"""Load, validate, watch and write config.yaml."""

from __future__ import annotations

import asyncio
import datetime
import logging
import os
import re
import secrets
import stat
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from ..texts import mend, short_loc, unsendable
from .schema import DabConfig, DawnConfig, branch_name_ok, clean_device_name, plain_welle_args

log = logging.getLogger("dawn.config")

DEFAULT_PATH = "/etc/dawn/config.yaml"
# what reading a config file can raise besides a validation error: not YAML, not text, a directory, nested a few
# thousand levels deep, `version: .inf`. None of them may keep dawn-core, and with it every alarm, from starting.
UNREADABLE = (ValueError, yaml.YAMLError, OSError, RecursionError, OverflowError)
CONFIG_VERSION = 2  # 2: alarms stop an hour after the first sound (the old default of 30 min becomes 60)


def config_path() -> Path:
    """Resolve the config file: $DAWN_CONFIG, then /etc/dawn/config.yaml."""
    env = os.environ.get("DAWN_CONFIG")
    if env:
        return Path(env).expanduser()
    return Path(DEFAULT_PATH)


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top level must be a mapping")
    migrate(data)
    tidy_names(data, str(path))
    tidy_pin(data, str(path), text)
    tidy_values(data, str(path))
    return data


def tidy_values(data: dict[str, Any], where: str) -> None:
    """What no answer could carry (texts.unsendable) made sendable, in a file or a backup kept from before the check (in
    place): each made the settings page, the state and the backup answer 500 (security review, round AA). (The city's
    name is cut to fit as it is validated: texts.Label.)"""
    said = unsendable(data)
    if said:
        mended = mend(data)
        data.clear()
        data.update(mended)
        log.warning("%s held %s: made one Dawn can send (a lone surrogate became ?, a NaN or an infinity its default)", where, said)



def tidy_names(data: dict[str, Any], where: str) -> None:
    """The names in a config file or a backup, with what a name may not hold taken out (in place).

    The API refuses such a name. A file is not refused over one: it may be older than the rule or edited by hand, and
    a section that fails validation at start-up runs on its defaults, which for `general` means the time zone too."""
    for section, fallback in (("general", "Dawn"), ("airplay", None), ("bluetooth", None)):
        sec = data.get(section)
        if not isinstance(sec, dict) or not isinstance(sec.get("name"), str):
            continue
        name = clean_device_name(sec["name"]) or fallback
        if name != sec["name"].strip():
            log.warning("%s: %s.name holds characters a name cannot (or is too long); using %r", where, section, name)
        sec["name"] = name


def _auth_of(data: dict[str, Any]) -> dict[str, Any] | None:
    web = data.get("web")
    auth = web.get("auth") if isinstance(web, dict) else None
    return auth if isinstance(auth, dict) else None


def _pin_nodes(text: str, every: bool = False) -> list[yaml.Node]:
    """Where the file writes web.auth.pin. A key written twice counts once for YAML, the last time: that one alone
    is returned, or with `every` each of them, in the order of the file."""
    try:
        nodes: list[yaml.Node] = [yaml.compose(text, Loader=yaml.SafeLoader)]
    except UNREADABLE:
        return []
    for key in ("web", "auth", "pin"):
        found: list[yaml.Node] = []
        for node in nodes:
            if isinstance(node, yaml.MappingNode):
                found += [v for k, v in node.value if isinstance(k, yaml.ScalarNode) and k.value == key]
        nodes = found if every else found[-1:]
    return nodes


def _sets_a_pin(node: yaml.Node) -> bool:
    if not isinstance(node, yaml.ScalarNode):
        return True  # a list, a mapping: not a PIN, and not "no PIN" either
    if node.tag == "tag:yaml.org,2002:null":
        return False
    if node.tag == "tag:yaml.org,2002:bool":
        return node.value.lower() in ("yes", "true", "on")
    return node.value != ""


def tidy_pin(data: dict[str, Any], where: str, text: str = "") -> None:
    """The PIN as the file means it (in place).

    Written without quotes it is a number to YAML (or a date, or a time), and that is not a valid PIN: validation
    refused it, and at start-up that put the whole `web` section back to its defaults, PIN included, so the clock
    came up with none. The PIN is the characters as the file (`text`) has them: not YAML's reading of them, which is
    83 for `0123` and 750 for `12:30`. `pin: no` (false to YAML) is no PIN.

    `web:`, `auth:` or `pin:` written twice is not an error to YAML: the last one counts, and when that one has no
    PIN the clock was open although the file sets one. A PIN set anywhere in the file is not undone that way.

    The value is never logged."""
    auth = _auth_of(data)
    pin = auth.get("pin") if auth is not None else None
    if auth is not None and pin is False:
        pin = auth["pin"] = None
    if pin in (None, ""):
        if "pin" not in text:
            return
        written = [n for n in _pin_nodes(text, every=True) if _sets_a_pin(n)]
        if not written:
            return
        node = written[-1]
        value = yaml.safe_load(yaml.serialize(node))  # as the loader reads it: `yes` is still not a PIN
        if isinstance(node, yaml.ScalarNode) and not isinstance(value, bool):
            value = str(node.value)  # the characters written, quoted or not
        web = data.get("web") if isinstance(data.get("web"), dict) else {}
        data["web"] = {**web, "auth": {**(auth or {}), "pin": value}}
        log.warning("%s: web.auth.pin is written more than once and the last of them sets no PIN; the PIN that is set there counts. Leave one of them.", where)
    elif auth is not None and isinstance(pin, int | float | datetime.date) and not isinstance(pin, bool):
        node = next(iter(_pin_nodes(text)), None)
        if isinstance(node, yaml.ScalarNode) and node.style is None and node.value:
            # else it stays what it is, which validation refuses: no PIN is accepted until it is corrected
            auth["pin"] = str(node.value)
            log.warning("%s: web.auth.pin is written without quotes; the PIN is the characters as they are written there. Put it in quotes.", where)


_AUTH_LINE = re.compile(r"(?:^|[\s{,])auth[ \t]*:(.*)$")
_PIN_LINE = re.compile(r"^[ \t]*pin[ \t]*:(.*)$")
_PIN_INLINE = re.compile(r"\bpin[ \t]*:([^,}#]*)")
_NO_PIN = ("", "null", "~", "no", "false", "off", "''", '""')


def looks_closed(path: Path) -> bool:
    """For a file YAML cannot read at all: does it look as if it sets a PIN (an `auth:` line with a `pin:` under or
    in it that has a value)? Then the clock must not start open because of a slip elsewhere in the file. (Other
    settings are called `pin` too, the GPIO ones: only the one under `auth:` is meant.)"""
    try:
        lines = path.read_bytes().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return False

    def is_set(value: str) -> bool:
        return value.split(" #")[0].strip().lower() not in _NO_PIN

    def indent(line: str) -> int:
        return len(line.expandtabs()) - len(line.expandtabs().lstrip())

    for i, line in enumerate(lines):
        m = _AUTH_LINE.search(line.split("#")[0])
        if m is None:
            continue
        inline = _PIN_INLINE.search(m.group(1))  # auth: {pin: "1234"}
        if inline is not None and is_set(inline.group(1)):
            return True
        for under in lines[i + 1:]:
            if not under.strip() or under.lstrip().startswith("#"):
                continue
            if indent(under) <= indent(line):
                break
            pin = _PIN_LINE.match(under)
            if pin is not None and is_set(pin.group(1)):
                return True
    return False


def keep_pin(web: Any) -> tuple[dict[str, Any] | None, str, str | None]:
    """For a `web` section that did not validate: what of its sign-in settings can be kept, a few words on it, and
    the PIN made up to stand in for the file's when there is one.

    The rest of the section goes back to its defaults; the PIN must not go with it, or a slip anywhere under `web:`
    would open a clock its owner had closed. When the PIN itself cannot be read (it is set, and is not text), a PIN
    nobody knows stands in for it: the control page stays closed until the file is corrected."""
    auth = web.get("auth") if isinstance(web, dict) else None
    if not isinstance(auth, dict) or auth.get("pin") in (None, ""):
        return None, "", None

    def valid(section: dict[str, Any]) -> bool:
        try:
            DawnConfig.model_validate({"web": section})
            return True
        except ValidationError:
            return False

    for part in (auth, {"pin": auth["pin"]}):
        if valid({"auth": part}):
            return {"auth": part}, "web (web.auth is kept)", None
    stand_in = secrets.token_urlsafe(18)
    whole = {**web, "auth": {**auth, "pin": stand_in}}
    if valid(whole):  # the PIN was all that was wrong with the section
        return whole, "web.auth.pin (it cannot be read, so no PIN is accepted until it is corrected)", stand_in
    return {"auth": {"pin": stand_in}}, "web (web.auth.pin cannot be read, so no PIN is accepted until it is corrected)", stand_in


def explain(e: Exception) -> str:
    """What is wrong with a configuration, without the values in it: pydantic quotes the input it refused, and a PIN
    or a password can be that input. The text goes to the journal, Diagnostics and every open page."""
    if isinstance(e, ValidationError):
        # (the first 20, and how many more: the sceptic, round Y, a restore with a million wrong values made an answer
        # of 61 MB naming each)
        errors = e.errors(include_url=False, include_context=False, include_input=False)
        said = "; ".join(f"{'.'.join(str(x) for x in short_loc(err['loc'])) or 'config'}: {err['msg']}" for err in errors[:20])
        return said + (f"; and {len(errors) - 20} more" if len(errors) > 20 else "")
    return str(e)


def tidy_plain(data: dict[str, Any], where: str) -> list[str]:
    """The decoder's arguments and the update branch in a config file or a backup, put back to their defaults when
    they are not the plain values these two settings now have to be (in place). Returns the names of those it put
    back.

    The API refuses such a value. A file read at start-up and a backup are not refused over one: they may be older
    than the rule, and a section that fails validation at start-up runs on its defaults as a whole, which for `dab`
    and `system` means the tuned channel, the unit names and the watchdog too. A value of the wrong type is left for
    validation to report."""
    changed: list[str] = []
    dab = data.get("dab")
    if isinstance(dab, dict) and isinstance(dab.get("welle_args"), list) and all(isinstance(a, str) for a in dab["welle_args"]):
        try:
            plain_welle_args(dab["welle_args"])
        except ValueError as e:
            default = list(DabConfig().welle_args)
            log.warning("%s: dab.welle_args is not usable (%s); using the default %s", where, e, default)
            dab["welle_args"] = default
            changed.append("dab.welle_args")
    system = data.get("system")
    if isinstance(system, dict) and isinstance(system.get("update_branch"), str) and not branch_name_ok(system["update_branch"]):
        log.warning("%s: system.update_branch %r is not a branch name Dawn hands to git; using main", where, system["update_branch"][:120])
        system["update_branch"] = "main"
        changed.append("system.update_branch")
    return changed


def migrate(data: dict[str, Any]) -> bool:
    """Bring a file written by an older version up to CONFIG_VERSION, in place. True when anything changed."""
    if not data:
        return False
    try:
        version = int(data.get("version", 1))
    except (TypeError, ValueError, OverflowError):
        return False  # left for validation to report
    if version >= CONFIG_VERSION:
        return False
    if version < 2:
        # every config file written so far holds all the defaults: 30 here is the old default, not a choice
        ad = data.get("alarm_defaults")
        if isinstance(ad, dict) and ad.get("max_ring_minutes") == 30:
            ad["max_ring_minutes"] = 60
    data["version"] = CONFIG_VERSION
    return True


def _file_version(path: Path) -> int | None:
    try:
        with path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        return int(data.get("version", 1)) if isinstance(data, dict) and data else None
    except (*UNREADABLE, TypeError):
        return None


def load_config(path: Path | None = None) -> DawnConfig:
    """Load and validate. A missing file yields the defaults."""
    p = path or config_path()
    data = _read_yaml(p)
    return DawnConfig.model_validate(data)


def load_tidied(path: Path | None = None) -> tuple[DawnConfig, list[str]]:
    """Load and validate as `load_config` does, but for the decoder's arguments and the update branch: when they are
    not the plain values they now have to be, they are put back to their defaults, and named in the second value.

    For a file edited while dawn-core runs. Start-up reads such a file this way (it may be older than the rule);
    were a later edit of the same file refused over the same two values, its owner could change nothing by hand
    until they had found them."""
    p = path or config_path()
    data = _read_yaml(p)
    put_back = tidy_plain(data, str(p))
    return DawnConfig.model_validate(data), put_back


PIN_UNREAD = "web.auth.pin cannot be read, so no PIN is accepted until it is corrected in the file"
FILE_UNREAD = "config.yaml sets a PIN that cannot be used as the file is: no PIN is accepted, and nothing is saved to the file, until it is corrected"
UNPARSED = object()  # stands where the file's own PIN would, when the file as a whole could not be read


def load_config_lenient(path: Path | None = None) -> tuple[DawnConfig, str | None]:
    """The config, or as much of it as validates, and what was wrong with it (see `load_at_start`)."""
    cfg, error, _unread = load_at_start(path)
    return cfg, error


def load_at_start(path: Path | None = None) -> tuple[DawnConfig, str | None, tuple[str, Any] | None]:
    """The config, or as much of it as validates, what was wrong with it, and the PIN that could not be read.

    A file with one bad value (a hand edit, a key an older version does not know) must not keep dawn-core, and
    with it every alarm, from starting: each top-level section is validated on its own, the ones that fail (and
    unknown keys) are replaced by their defaults, and the error is kept for Diagnostics. A file that cannot be
    read at all gives the defaults.

    The third value is None unless the file sets a PIN that cannot be read: then it is the PIN nobody knows that
    stands in for it and the value the file has (`UNPARSED` when the file as a whole cannot be read, but looks as
    if it sets a PIN). The stand-in is for this run only and is never written to the file (`ConfigManager._write`)."""
    p = path or config_path()
    try:
        return load_config(p), None, None
    except (ValidationError, *UNREADABLE) as e:
        error = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
    try:
        data = _read_yaml(p)
    except UNREADABLE:
        if looks_closed(p):  # a clock its owner had closed does not open over a slip in the file
            stand_in = secrets.token_urlsafe(18)
            log.error("%s cannot be read (%s); running with the default configuration. It sets a PIN: no PIN is accepted until it is corrected", p, error)
            return DawnConfig.model_validate({"web": {"auth": {"pin": stand_in}}}), f"{error}; the whole file is replaced by the defaults. {FILE_UNREAD}", (stand_in, UNPARSED)
        log.error("%s cannot be read (%s); running with the default configuration", p, error)
        return DawnConfig(), f"{error}; the whole file is replaced by the defaults", None
    good: dict[str, Any] = {}
    # two values that had to become plain are put back alone, not with their whole section
    dropped: list[str] = tidy_plain(data, str(p))
    pin: dict[str, Any] | None = None  # the sign-in settings, when they are all that is kept of `web`
    note = ""
    stand_in: str | None = None
    for key, value in data.items():
        if key not in DawnConfig.model_fields:
            dropped.append(str(key))  # `1: 2` is a key too
            continue
        try:
            DawnConfig.model_validate({key: value})
            good[key] = value
        except ValidationError:
            dropped.append(key)
            if key == "web":
                pin, note, stand_in = keep_pin(value)
                if pin is not None:
                    good[key] = pin
    try:
        cfg = DawnConfig.model_validate(good)
    except ValidationError:  # a rule across sections (GPIO pins unique...): the defaults, then
        if pin is None and "web" in good:
            pin, note, stand_in = keep_pin(good["web"])
        cfg = DawnConfig.model_validate({"web": pin}) if pin is not None else DawnConfig()  # ...but never without the PIN
        dropped = sorted(set(dropped) | set(good))
    if pin is not None:
        dropped[dropped.index("web")] = note
    what = ", ".join(dropped) or "nothing"
    log.error("%s is invalid (%s); running with the defaults for: %s", p, error, what)
    if stand_in is not None:
        return cfg, f"{error}; the defaults are used for: {what}", (stand_in, (_auth_of(data) or {}).get("pin"))
    if not cfg.web.auth.pin and looks_closed(p):
        # the file sets a PIN, but not where it is read as one (`auth:` moved out of `web:` by a slip in the
        # indentation, `web:` gone): as for a file that cannot be read at all
        stand_in = secrets.token_urlsafe(18)
        doc = cfg.model_dump(mode="json")
        doc["web"]["auth"]["pin"] = stand_in
        log.error("%s sets a PIN where it is not read as one: no PIN is accepted until it is corrected", p)
        return DawnConfig.model_validate(doc), f"{error}; the defaults are used for: {what}. {FILE_UNREAD}", (stand_in, UNPARSED)
    return cfg, f"{error}; the defaults are used for: {what}", None


class _Dumper(yaml.SafeDumper):
    pass


def _represent_str(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    # U+0085, U+2028 and U+2029 are line breaks to YAML. PyYAML writes them as they are inside single quotes and
    # reads them back as a space or a newline: a PIN or a password holding one was another after the next restart.
    # In double quotes they are written as escapes.
    style = '"' if any(c in value for c in "\x85\u2028\u2029") else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _represent_str)


def dump_doc(doc: dict[str, Any]) -> str:
    # width: no value is folded onto a second line. install.sh reads general.name with grep, one line at a time,
    # and a name full of quotes is longer in YAML than its 63 characters.
    return yaml.dump(doc, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=4096)


def dump_config(cfg: DawnConfig) -> str:
    return dump_doc(cfg.model_dump(mode="json"))


def write_config(cfg: DawnConfig, path: Path | None = None, *, unread_pin: Any = None) -> Path:
    """Write the config file. `unread_pin`: what the file has for web.auth.pin when that could not be read and
    `cfg` holds a stand-in for it; the file keeps it."""
    p = path or config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    doc = cfg.model_dump(mode="json")
    if unread_pin is not None:
        doc["web"]["auth"]["pin"] = unread_pin
    text = dump_doc(doc)
    try:
        mode: int | None = stat.S_IMODE(p.stat().st_mode)
    except OSError:
        mode = None  # a new file: the usual permissions
    if mode is None:
        tmp.write_text(text, encoding="utf-8")
    else:
        # the file keeps the permissions it has (it holds the PIN: an owner who closed it to other accounts on the box
        # keeps it closed), and the copy being written is never more open than that
        # ...nor one left by a write that was cut short, or put there by another account: with the file's own
        # permissions (read-only, say) it could not be opened again, and no later save would go through
        with suppress(FileNotFoundError):
            tmp.unlink()
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(fd, mode)
            f.write(text)
    os.replace(tmp, p)
    return p


Listener = Callable[[DawnConfig, DawnConfig], Awaitable[None] | None]
# (current, new) -> the configuration to apply, or an exception: what a caller on the network may change (policy.py)
Policy = Callable[[DawnConfig, DawnConfig], DawnConfig]


class ConfigManager:
    """Holds the live config and hot-reloads it when the file changes.

    Reload is by polling mtime (every `poll_s`), which needs no extra dependency
    and works on every filesystem. Listeners get (old, new) after a successful
    reload; a file that fails validation is logged and ignored, the previous
    config stays active.
    """

    def __init__(self, path: Path | None = None, poll_s: float = 2.0):
        self.path = path or config_path()
        self.poll_s = poll_s
        # a file that fails validation does not stop dawn-core: the sections that validate are used, the others
        # fall back to their defaults, and `last_error` says so until the file is fixed
        # `_unread_pin`: the file sets a PIN that cannot be read; (the PIN standing in for it, what the file has)
        self.config, self.last_error, self._unread_pin = load_at_start(self.path)
        self._save_migrated()
        self._mtime = self._stat()
        self._listeners: list[Listener] = []
        self._error_listeners: list[Callable[[str | None], None]] = []
        self._task: asyncio.Task[None] | None = None

    def _stat(self) -> float:
        try:
            return self.path.stat().st_mtime
        except FileNotFoundError:
            return 0.0

    def _save_migrated(self) -> None:
        """A file from an older version was migrated as it was read: write it back once, so it says what is used.
        Only a file that validated whole (one with errors keeps its own text for the user to fix)."""
        v = _file_version(self.path)
        if v is None or v >= CONFIG_VERSION or self.last_error is not None:
            return
        try:
            write_config(self.config, self.path)
            log.info("%s migrated from version %d to %d", self.path, v, CONFIG_VERSION)
        except OSError as e:
            log.warning("%s could not be rewritten after its migration (%s); it is migrated each time it is read", self.path, e)

    def on_change(self, fn: Listener) -> None:
        self._listeners.append(fn)

    def on_error(self, fn: Callable[[str | None], None]) -> None:
        """Called with the error when a reload is rejected, and with None when the file validates again."""
        self._error_listeners.append(fn)

    def _report(self, error: str | None) -> None:
        for fn in list(self._error_listeners):
            try:
                fn(error)
            except Exception:  # noqa: BLE001
                log.exception("config error listener failed")

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._watch(), name="config-watch")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(self.poll_s)
            m = self._stat()
            if m != self._mtime:
                self._mtime = m
                await self.reload()

    async def reload(self) -> bool:
        try:
            new, put_back = load_tidied(self.path)
        except (ValidationError, *UNREADABLE) as e:
            self.last_error = explain(e)
            log.error("config reload failed, keeping previous config: %s", self.last_error)
            self._report(self.last_error)
            return False
        # as at start-up: the file is used, and says which of its values are not
        self.last_error = f"not usable as written; the defaults are used for: {', '.join(put_back)}" if put_back else None
        self._unread_pin = None
        old, self.config = self.config, new
        log.info("config reloaded from %s", self.path)
        self._report(self.last_error)
        await self._notify(old, new)
        return True

    def _write(self, new: DawnConfig) -> str | None:
        """Write `new` to the file. Returns what is still wrong with the file after that (None: nothing).

        A PIN that stands in for one the file has but that cannot be read is never written: it would replace the
        owner's PIN, for good, with one nobody knows, on the first unrelated save (the equaliser, the screen
        brightness). The file keeps what it has until a PIN is set or the file is corrected."""
        held = self._unread_pin
        if held is not None and new.web.auth.pin == held[0]:
            if held[1] is UNPARSED:
                # the file cannot be read, or sets its PIN where it is not read as one: there is no PIN of its
                # owner's to write back, so it is left as it is, for its owner to correct. The change is in use until
                # dawn-core restarts.
                return FILE_UNREAD
            write_config(new, self.path, unread_pin=held[1])
            return PIN_UNREAD
        self._unread_pin = None
        write_config(new, self.path)
        return None

    async def _notify(self, old: DawnConfig, new: DawnConfig) -> None:
        for fn in list(self._listeners):
            try:
                r = fn(old, new)
                if asyncio.iscoroutine(r):
                    await r
            except Exception:  # noqa: BLE001
                log.exception("config listener failed")

    async def update(self, patch: dict[str, Any], *, policy: Policy | None = None) -> DawnConfig:
        """Deep-merge `patch` into the current config, validate, write, notify. `policy` sees the result before it
        is written and may refuse or adjust it (requests from the network; dawn-core's own updates pass none)."""
        merged = _deep_merge(self.config.model_dump(mode="json"), patch)
        new = DawnConfig.model_validate(merged)
        if policy is not None:
            new = policy(self.config, new)
        error = self._write(new)
        self._mtime = self._stat()
        old, self.config = self.config, new
        self.last_error = error  # written from the validated config: whatever else was wrong in the file is gone
        self._report(error)
        await self._notify(old, new)
        return new

    async def replace(self, data: dict[str, Any], *, policy: Policy | None = None) -> DawnConfig:
        new = DawnConfig.model_validate(data)
        if policy is not None:
            new = policy(self.config, new)
        error = self._write(new)
        self._mtime = self._stat()
        old, self.config = self.config, new
        self.last_error = error
        self._report(error)
        await self._notify(old, new)
        return new


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out
