"""What the HTTP API may do to the configuration.

Every option lives in config.yaml and the control UI can edit the file's values. A few of them are not preferences
but the install itself: the programs dawn-core runs and their arguments, the files and directories it reads, writes
and serves, the addresses it listens on and fetches from. Anyone who could change those over HTTP could make
dawn-core run a program of their choosing or read any file it can, and the API has no login by default. So those
settings are *locked*: they are read and shown like the rest, and changed only in /etc/dawn/config.yaml on the clock
(over SSH), which is where the installer and a hand edit put them.

Two pieces of wiring are locked for the same reason, since 0.8.0. The GPIO buzzer's pin is driven as an output from
the moment dawn-core starts: pointed at a pin something else uses (GPIO25 holds the I2S amplifier switched on) it
silences every alarm while everything reads healthy. And the microphone: whether one is listened to at all is for
whoever has the clock in their hands to say, not for any device on the network.

And since 0.9.0 the display panel and its rotation: the installer reads them and writes the boot configuration
(overlays, the kernel command line) and decides whether the kiosk runs, so a change over HTTP would be carried out
as root at the next Software update.

  PATCH /api/config    a locked setting that would change is refused (LockedSetting -> 403). Sending one with the
                       value it already has is fine, so a client can send back a whole section it read.
  PUT /api/config,     the locked settings keep the values the clock has now; the rest of the document applies
  restoring a backup   (a backup from another clock does not bring that clock's paths and programs with it).

A change made in the file itself is never checked here: this is about what arrives over the network.

The PIN is the other thing the API handles differently: it is never sent back. Where a configuration leaves the
clock (GET /api/config and /api/config/yaml, the answers to PATCH and PUT, a backup) a PIN that is set reads
`********`, and `********` coming in means "the PIN as it is", so a client can send back what it read.
"""

from __future__ import annotations

import copy
import logging
from typing import Any

from .schema import PIN_MASK, DawnConfig

log = logging.getLogger("dawn.config")

WHERE = "/etc/dawn/config.yaml on the clock"
MASK = PIN_MASK  # what a set PIN reads as outside the clock

# Dotted paths of leaf settings. Each is here because of what dawn-core does with it:
LOCKED: tuple[str, ...] = (
    # where dawn-core keeps its database, sockets and caches
    "general.data_dir",
    "general.runtime_dir",
    # a file it writes to (the backlight) and the page the kiosk opens
    "display.backlight.sysfs_path",
    "display.kiosk_url",
    # the panel and its rotation: the installer turns them into the boot configuration (config.txt overlays,
    # cmdline.txt), the touch calibration, and whether the kiosk runs at all (panel none). Changed over HTTP, the
    # next Software update would act on them: a dark screen after a reboot, or no face and so no face backup alarm
    "display.panel",
    "display.rotation",
    # a program it runs, that program's arguments, and directories whose files it plays
    "audio.mpv_binary",
    "audio.mpv_extra_args",
    "audio.media_dir",
    "audio.chime_dir",
    # a pipe it reads
    "airplay.metadata_pipe",
    # the decoder: its program and arguments (through dab.env), the unit it restarts, and the URL whose answers it trusts
    "dab.welle_url",
    "dab.welle_binary",
    "dab.welle_args",
    "dab.service_name",
    # a program it runs, and the device and server it reads GPS from
    "time_sources.chronyc_binary",
    "time_sources.gps.gpsd_host",
    "time_sources.gps.gpsd_port",
    "time_sources.gps.serial_device",
    # URLs it fetches
    "weather.base_url",
    "sim.hub_url",
    # where it listens and which directory it serves
    "web.host",
    "web.port",
    "web.static_dir",
    # programs it runs (sudo among them), a git checkout it runs git in, files it reads
    "system.cpu_temp_path",
    "system.vcgencmd_binary",
    "system.update_repo_dir",
    "system.sudo_binary",
    "diagnostics.timed_status_file",
    # wiring: a pin it drives as an output from start-up, and whether (and on which card) it opens a microphone
    "alarm_defaults.buzzer.gpio_pin",
    "alarm_defaults.buzzer.gpio_active_high",
    "alarm_defaults.listen.enabled",
    "alarm_defaults.listen.device",
)


class LockedSetting(Exception):
    """A change over HTTP to settings that are only changed on the clock."""

    def __init__(self, paths: list[str]):
        self.paths = paths
        what = ", ".join(paths)
        super().__init__(f"{what} can only be changed in {WHERE}.")


def _get(doc: dict[str, Any], path: str) -> Any:
    node: Any = doc
    for part in path.split("."):
        node = node[part]
    return node


def _set(doc: dict[str, Any], path: str, value: Any) -> None:
    *parents, leaf = path.split(".")
    node = doc
    for part in parents:
        node = node[part]
    node[leaf] = value


def changed_locked(current: DawnConfig, new: DawnConfig) -> list[str]:
    """The locked settings whose value differs between two (validated) configurations."""
    a, b = current.model_dump(mode="json"), new.model_dump(mode="json")
    return [p for p in LOCKED if _get(a, p) != _get(b, p)]


def refuse_locked(current: DawnConfig, new: DawnConfig) -> DawnConfig:
    """For a partial update: `new` as it is, unless it changes a locked setting."""
    changed = changed_locked(current, new)
    if changed:
        raise LockedSetting(changed)
    return new


def keep_locked(current: DawnConfig, new: DawnConfig) -> DawnConfig:
    """For a whole document (PUT, a backup): `new`, with the locked settings as the clock has them now."""
    changed = changed_locked(current, new)
    if not changed:
        return new
    a, b = current.model_dump(mode="json"), new.model_dump(mode="json")
    for p in changed:
        _set(b, p, _get(a, p))
    log.warning("kept this clock's own value for: %s (changed only in %s)", ", ".join(changed), WHERE)
    return DawnConfig.model_validate(b)


def mark_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Mark the locked settings `readOnly` in the JSON Schema of the configuration (in place), so an editor drawn
    from the schema shows them without offering to change them."""
    defs = schema.get("$defs", {})

    def resolve(node: dict[str, Any]) -> dict[str, Any]:
        ref = node.get("$ref") or next((x["$ref"] for x in node.get("allOf", []) if "$ref" in x), None)
        return defs[ref.rsplit("/", 1)[-1]] if ref else node

    for path in LOCKED:
        node = schema
        for part in path.split("."):
            node = resolve(node)["properties"][part]
        node["readOnly"] = True
    return schema


def _auth(doc: Any) -> dict[str, Any] | None:
    web = doc.get("web") if isinstance(doc, dict) else None
    auth = web.get("auth") if isinstance(web, dict) else None
    return auth if isinstance(auth, dict) else None


def redact(doc: dict[str, Any]) -> dict[str, Any]:
    """A configuration document as it may leave the clock: a copy in which a PIN that is set reads MASK."""
    out = copy.deepcopy(doc)
    auth = _auth(out)
    if auth and auth.get("pin"):
        auth["pin"] = MASK
    return out


def unmask(current: DawnConfig, doc: dict[str, Any]) -> dict[str, Any]:
    """A configuration document (or part of one) that came in: MASK where the PIN goes stands for the PIN the clock
    has, which may be none. Returns `doc` itself when there is nothing to put back."""
    auth = _auth(doc)
    if not auth or auth.get("pin") != MASK:
        return doc
    out = copy.deepcopy(doc)
    _auth(out)["pin"] = current.web.auth.pin  # type: ignore[index]
    return out


def absent_pin(current: DawnConfig, doc: dict[str, Any]) -> dict[str, Any]:
    """A whole configuration document that came in (PUT), with this clock's PIN where the document does not mention
    one: leaving `web` or `web.auth` out is not a request to open the clock. `pin: null` is. Returns `doc` itself when
    there is nothing to put in."""
    web = doc.get("web", {})
    auth = web.get("auth", {}) if isinstance(web, dict) else None
    if not isinstance(auth, dict) or "pin" in auth or current.web.auth.pin is None:
        return doc
    out = copy.deepcopy(doc)
    out.setdefault("web", {}).setdefault("auth", {})["pin"] = current.web.auth.pin
    return out


def own_pin(current: DawnConfig, doc: dict[str, Any]) -> dict[str, Any]:
    """A configuration from a backup, with this clock's PIN where the backup has none to give: a PIN that reads MASK,
    no PIN, or no `web` section at all. A backup made before PINs were left out still brings the one it holds. So
    restoring never opens a clock its owner had closed. Returns `doc` itself when there is nothing to put in."""
    web = doc.get("web", {})
    auth = web.get("auth", {}) if isinstance(web, dict) else None
    if not isinstance(auth, dict) or auth.get("pin") not in (None, "", MASK):
        return doc  # a PIN of the backup's own, or something validation will refuse
    out = copy.deepcopy(doc)
    out.setdefault("web", {}).setdefault("auth", {})["pin"] = current.web.auth.pin
    return out
