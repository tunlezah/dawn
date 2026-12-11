"""The GPS dongle's LED: off by default, because Dawn sits next to a bed.

The u-blox 7 / 8 USB dongles (VK-162, VK-172) light their LED from the receiver's TIMEPULSE output: by default no pulse
until locked to GPS time, then 100 ms every second, a bright blink all night. Dawn uses none of it (no PPS over USB;
time comes from NMEA through gpsd into chrony's SHM 0), so `time_sources.gps.timepulse_led` switches it:

  off    UBX-CFG-TP5 for timepulse 0 with `active` cleared and both pulse lengths 0 (the default)
  on     the receiver's own setting back, exactly as it was read before Dawn first changed it
  leave  Dawn never sends the receiver anything

The dongles have no flash and no backup battery, so they forget it whenever their power drops. It is applied when the
receiver is first seen, again whenever it reappears (a replug, a USB reset, gpsd restarting) and on a config change.
Each time: read the setting (a CFG-TP5 poll), keep the original once per receiver generation
(`/var/lib/dawn/gps-timepulse.json`, only from a setting with the pulse on, so a dongle Dawn already darkened is never
saved as its original, and a u-blox 8 swapped in later never gets a u-blox 7's setting back), send the new one and
wait for ACK-ACK or ACK-NAK. A NAK is tried once more with the other version byte (0x00 on u-blox 7 and early u-blox 8
firmware, 0x01 from protocol 16); the receiver's own answer to the poll says which it uses. The setting is read back
to confirm. Failures are logged and retried with a backoff and are never fatal; none of it blocks startup, the alarm
engine or the face: it is one background task, and the receiver is only written to once gpsd has finished setting it
up itself.

Nothing here touches NMEA, the message set, the rate, chrony or SHM 0: the time pulse is a separate output.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..state.ui import GpsLedInfo
from ..tasks import spawn
from . import ubx
from .gps import GpsdClient, SerialNmeaClient, UbxError, UbxSession
from .ubx import Tp5

if TYPE_CHECKING:
    from ..context import DawnContext
    from .service import TimeSourceService

log = logging.getLogger("dawn.gps.led")

ORIGINAL_FILE = "gps-timepulse.json"
POLL_TIMEOUT_S = 1.5  # u-blox answers "as soon as possible but at least within one second"
ACK_TIMEOUT_S = 1.5
TRAILING_ACK_S = 0.6  # a poll's answer is followed by an ACK-ACK: let it pass before sending a set
APPLY_TIMEOUT_S = 60.0
TICK_S = 5.0
BACKOFF_S = (10.0, 30.0, 60.0, 120.0, 300.0, 600.0)


@dataclass(frozen=True)
class ReceiverId:
    generation: int | None = None
    protver: float | None = None
    how: str = ""  # what told us: "USB 1546:01a7", "MON-VER HW 00070000"...

    @property
    def name(self) -> str:
        return ubx.generation_name(self.generation)


@dataclass
class Outcome:
    result: str  # GpsLedInfo.result
    detail: str
    led: str = "unknown"  # dark | blinking | unknown


class OriginalStore:
    """The receiver's own CFG-TP5 payload, read before Dawn first changed it, so "on" can put it back exactly. One per
    receiver generation ("u-blox 7", "u-blox 8"): the dongles keep nothing, so every one of a kind starts from the
    same factory setting, but a u-blox 7's is not a u-blox 8's."""

    NOTE = ("UBX-CFG-TP5 payloads (timepulse 0) as each kind of receiver reported them before Dawn first changed them; "
            "time_sources.gps.timepulse_led: on sends the matching one back.")

    def __init__(self, path: Path):
        self.path = path

    def _read(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("receivers"), dict):
                return raw["receivers"]
            log.warning("%s is not a saved time pulse file; ignoring it", self.path)
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            log.warning("cannot read %s; treating it as no saved setting", self.path, exc_info=True)
        return {}

    def load(self, receiver: str) -> Tp5 | None:
        entry = self._read().get(receiver)
        try:
            return Tp5.unpack(bytes.fromhex(entry["payload"])) if isinstance(entry, dict) else None
        except (KeyError, TypeError, ValueError):
            log.warning("the saved time pulse setting for the %s in %s is damaged; ignoring it", receiver, self.path)
            return None

    def save(self, tp5: Tp5, receiver: str) -> bool:
        receivers = self._read()
        receivers[receiver] = {"payload": tp5.pack().hex(), "saved_at": datetime.now().astimezone().isoformat(timespec="seconds")}
        body = {"note": self.NOTE, "receivers": receivers}
        tmp = self.path.with_suffix(".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)
            return True
        except OSError:
            log.warning("cannot save the receiver's original time pulse setting to %s", self.path, exc_info=True)
            with contextlib.suppress(OSError):
                tmp.unlink()
            return False


# ---- one exchange with the receiver ----------------------------------------------------------------------------------
async def poll_tp5(session: UbxSession) -> Tp5 | None:
    """The receiver's current setting for timepulse 0, or None if it does not answer (twice) or refuses the poll."""
    for _ in range(2):
        m = await session.request(ubx.poll_tp5(), ubx.is_tp5_reply, POLL_TIMEOUT_S)
        if m is None:
            continue
        if m.cls == ubx.CLS_ACK:
            return None  # ACK-NAK: no CFG-TP5 on this receiver
        await session.request(None, ubx.is_tp5_ack, TRAILING_ACK_S)  # the poll's own ACK, so it is not read as a set's
        return Tp5.unpack(m.payload)
    return None


async def send_tp5(session: UbxSession, target: Tp5) -> tuple[bool | None, int]:
    """Set `target`: (True, version) on ACK-ACK; on ACK-NAK once more with the other version byte, (False, last version
    tried) when both are refused; (None, version) when the receiver does not answer at all."""
    first = target.version
    for version in (first, 1 if first == 0 else 0):
        m = await session.request(ubx.set_tp5(target.with_version(version)), ubx.is_tp5_ack, ACK_TIMEOUT_S)
        if m is None:
            log.info("no ACK for CFG-TP5 (version %d) within %.1f s", version, ACK_TIMEOUT_S)
            return None, version
        if ubx.ack_for(m, ubx.CLS_CFG, ubx.ID_CFG_TP5):
            return True, version
        log.info("the receiver refused CFG-TP5 with version byte %d (ACK-NAK)%s", version, "; trying the other" if version == first else "")
    return False, (1 if first == 0 else 0)


async def identify(session: UbxSession, usb: tuple[str, str] | None, info: dict[str, Any]) -> ReceiverId:
    """Which u-blox: the USB product id (1546:01a7 u-blox 7, 01a8 u-blox 8), else MON-VER's hardware version (from
    gpsd's subtype, or asked for here)."""
    gen = ubx.generation_from_usb(*usb) if usb else None
    how = [f"USB {usb[0]}:{usb[1]}"] if usb else []
    hw, protver = info.get("hw"), info.get("protver")
    if hw is None and gen is None:
        m = await session.request(ubx.poll_mon_ver(), lambda x: x.is_(ubx.CLS_MON, ubx.ID_MON_VER), POLL_TIMEOUT_S)
        v = ubx.parse_mon_ver(m.payload) if m else None
        if v is not None:
            hw, protver = v.hw, ubx.protocol_version(",".join(v.extensions))
            how.append(f"MON-VER SW {v.sw}")
    if hw:
        how.append(f"HW {hw}")
        gen = gen or ubx.generation_from_hw(hw)
    if protver is not None:
        how.append(f"PROTVER {protver:.2f}")
    return ReceiverId(gen, protver, ", ".join(how))


async def apply_setting(session: UbxSession, setting: str, store: OriginalStore, rid: ReceiverId) -> Outcome:
    """Bring the receiver's time pulse to `setting` ("off" or "on")."""
    name = rid.name
    cur = await poll_tp5(session)
    before = "unknown" if cur is None else _led(cur)
    note = ""
    if setting == "on":
        orig = store.load(name)
        if orig is None:
            log.info("timepulse_led is on, but no original time pulse setting was saved for the %s (Dawn has not changed it): "
                     "nothing sent; unplugging the GPS dongle restores its default", name)
            return Outcome("no_original", "No original setting saved (Dawn has not switched it off), so nothing was sent. Unplugging the dongle "
                           "restores its factory setting.", before)
        target = orig.with_version(cur.version if cur is not None else orig.version)
        if cur is not None and cur.settings() == target.settings():
            return Outcome("applied", f"On: the {name} has its own time pulse setting.", _led(target))
    else:
        if cur is None and rid.generation is None:
            return Outcome("unsupported", "The receiver does not answer UBX-CFG-TP5 and is not a u-blox 7 or 8: its LED cannot be switched "
                           "by Dawn. Nothing was changed.")
        version = cur.version if cur is not None else ubx.version_byte(rid.generation, rid.protver)
        if cur is not None and cur.active and store.load(name) is None:
            if store.save(cur, name):
                log.info("saved the %s's original time pulse setting (%s) to %s", name, cur.describe(), store.path)
            else:
                note = " (Its original setting could not be saved.)"
        elif cur is None:
            note = " (It did not report its setting, so none was saved.)"
        target = (cur if cur is not None else ubx.tp5_default(rid.generation)).turned_off(version)
        if cur is not None and cur.settings() == target.settings():
            return Outcome("applied", f"Off: the {name}'s time pulse is disabled.", "dark")
    ok, version = await send_tp5(session, target)
    if ok is None:
        return Outcome("failed", f"The {name} did not acknowledge UBX-CFG-TP5.", "unknown")
    if ok is False:
        return Outcome("nak", f"The {name} refused UBX-CFG-TP5 (ACK-NAK with version byte 0 and 1); the LED is as it was.", before)
    after = await poll_tp5(session)
    if after is not None and after.settings() != target.settings():
        return Outcome("failed", f"The {name} acknowledged UBX-CFG-TP5 but still reports {after.describe()}.", _led(after))
    want_led = _led(target)
    if setting == "on":
        return Outcome("applied", f"On: the {name}'s own time pulse setting is back (CFG-TP5 version {version}).", want_led)
    return Outcome("applied", f"Off: time pulse disabled on the {name} (CFG-TP5 version {version}).{note}", want_led)


# ---- when to apply it ------------------------------------------------------------------------------------------------
class TimepulseLed:
    """One background task: whenever the receiver is (re)seen or the setting changes, bring the LED to the setting."""

    def __init__(self, ctx: DawnContext, svc: TimeSourceService):
        self.ctx, self.svc = ctx, svc
        self.store = OriginalStore(ctx.data_dir / ORIGINAL_FILE)
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._done: tuple | None = None  # (client, device, setting) finished: applied, or nothing to do on this receiver
        self._fail: tuple | None = None
        self._attempts = 0
        self._retry_at = 0.0
        self._identified: tuple | None = None

    def start(self) -> None:
        self._task = spawn(self._loop(), name="gps-led")
        self.ctx.liveness.register("gps-led", max_age_s=APPLY_TIMEOUT_S + 4 * TICK_S, restart=self.restart_loop)

    async def restart_loop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = spawn(self._loop(), name="gps-led")
        self.ctx.liveness.register("gps-led", max_age_s=APPLY_TIMEOUT_S + 4 * TICK_S, restart=self.restart_loop)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    def kick(self) -> None:
        """Look again now (the receiver appeared or went, the config changed)."""
        self._wake.set()

    async def _loop(self) -> None:
        while True:
            self.ctx.liveness.beat("gps-led")
            try:
                await self.step()
            except Exception:  # noqa: BLE001
                log.exception("gps LED step failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), TICK_S)
            self._wake.clear()

    async def step(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        g = self.ctx.config.time_sources.gps
        setting = g.timepulse_led
        port = self.svc.gps
        if not g.enabled or g.source == "none" or port is None:
            self._done = self._fail = None
            self._publish("off", "GPS is switched off (time_sources.gps).", setting)
            return
        if setting == "leave":
            self._publish("leave", "Left as it is: Dawn sends the receiver nothing (time_sources.gps.timepulse_led: leave).", setting)
            return
        key = port.device_key()
        if key is None:
            if self.svc.presence == "present":
                self._publish("pending", "Waiting for the receiver to be opened" + (" by gpsd." if isinstance(port, GpsdClient) else "."), setting)
            else:
                self._publish("absent", "No GPS receiver.", setting)
            return
        job = (port.uid, key, setting)
        if job == self._done:
            return
        if job == self._fail and now < self._retry_at:
            return
        ready, why = port.ubx_ready(now)
        if not ready:
            self._publish("pending", why, setting)
            return
        try:
            outcome, rid = await asyncio.wait_for(self._apply(port, setting, job), APPLY_TIMEOUT_S)
        except UbxError as e:
            outcome, rid = Outcome("failed", str(e)), None
        except (TimeoutError, OSError) as e:
            outcome, rid = Outcome("failed", f"Talking to the receiver failed: {e or type(e).__name__}."), None
        if outcome.result in ("applied", "no_original", "unsupported"):
            self._done, self._fail, self._attempts = job, None, 0
            log.info("gps LED %s: %s", setting, outcome.detail)
        else:
            if job != self._fail:
                self._attempts = 0
            delay = BACKOFF_S[min(self._attempts, len(BACKOFF_S) - 1)]
            self._fail, self._attempts, self._retry_at = job, self._attempts + 1, now + delay
            log.warning("gps LED %s: %s (attempt %d; trying again in %.0f s)", setting, outcome.detail, self._attempts, delay)
            outcome.detail += f" Trying again in {_span(delay)}."
        self._publish(outcome.result, outcome.detail, setting, outcome.led, rid.name if rid and rid.generation else None)

    async def _apply(self, port: GpsdClient | SerialNmeaClient, setting: str, job: tuple) -> tuple[Outcome, ReceiverId]:
        usb = await self._usb_ublox()
        async with port.ubx_session() as session:
            rid = await identify(session, usb, port.receiver_info())
            if self._identified != job[:2]:
                self._identified = job[:2]
                log.info("GPS receiver: %s (%s), via %s", rid.name, rid.how or "not identified", port.kind)
            return await apply_setting(session, setting, self.store, rid), rid

    async def _usb_ublox(self) -> tuple[str, str] | None:
        try:
            devs = await self.svc._host_for_presence().usb_devices()
        except Exception:  # noqa: BLE001
            return None
        for d in devs:
            if str(d.get("vid", "")).lower() == ubx.UBLOX_VID:
                return ubx.UBLOX_VID, str(d.get("pid", "")).lower()
        return None

    def _publish(self, result: str, detail: str, setting: str, led: str = "unknown", receiver: str | None = None) -> None:
        st = self.ctx.store.state.time_sources.gps
        old = st.led
        if receiver is None and result not in ("absent", "off"):
            receiver = old.receiver
        if result == "pending":
            led = old.led  # still as last seen, until the receiver is talked to
        new = GpsLedInfo(setting=setting, result=result, detail=detail, led=led, receiver=receiver, at=old.at)  # type: ignore[arg-type]
        if new.model_dump(exclude={"at"}) == old.model_dump(exclude={"at"}):
            return
        new.at = self.ctx.store.iso()
        st.led = new
        self.ctx.store.touch()
        if result != "pending" and (result, setting) != (old.result, old.setting):
            try:
                self.ctx.db.log_event("gps_led", result=result, setting=setting, detail=detail)
            except Exception:  # noqa: BLE001
                log.debug("could not log gps_led", exc_info=True)


def _led(tp5: Tp5) -> str:
    """What the LED does with a fix (when it is on all night): the receiver's pulse once locked to GPS time."""
    return "blinking" if tp5.pulses(locked=True) else "dark"


def _span(seconds: float) -> str:
    return f"{seconds:.0f} s" if seconds < 90 else f"{seconds / 60:.0f} min"
