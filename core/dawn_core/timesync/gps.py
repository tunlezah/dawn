"""GPS position/time: gpsd JSON client (preferred) or direct NMEA over serial.

Besides the fix, both keep what diagnostics need: every satellite in view with its
signal (C/N0, dBHz) and whether it is used, the dilutions of precision and error
estimates, the device and driver gpsd found, and (gpsd only, TOFF) how far the GPS
serial time sits from the system clock when it arrives.

Both can also exchange UBX with the receiver (`ubx_session()`, used to switch its LED: timepulse.py). The gpsd client
never opens the tty gpsd owns: it writes through gpsd (`?DEVICE` with `hexdata`) and reads the answers on a second
connection watching with `"raw":1`. The serial reader writes on the port it already has open and picks the binary
answers out of the NMEA stream.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import time
from collections.abc import Callable, Hashable
from dataclasses import asdict, dataclass, field
from typing import Any

from . import ubx
from .ubx import UbxMsg

log = logging.getLogger("dawn.gps")

_UIDS = itertools.count(1)  # tells one client object from the one that replaced it (a config change, auto moving to gpsd)

# gpsd sets the receiver up itself when it appears (it asks MON-VER, then on identifying a u-blox configures its port
# and messages). Dawn writes only after that: once gpsd reports the u-blox driver and its MON-VER subtype and has
# then been quiet this long, or at the latest this long after the device appeared.
GPSD_SETTLE_S = 3.0
GPSD_MAX_WAIT_S = 15.0
SERIAL_SETTLE_S = 2.0  # serial: the port open and NMEA flowing for this long
NMEA_FRESH_S = 5.0


class UbxError(Exception):
    """The receiver could not be reached for UBX. `code`: readonly (gpsd -b), not_ready (gpsd has not identified the
    device yet), no_device, io, gpsd (any other refusal)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code

    @classmethod
    def from_gpsd(cls, message: str) -> UbxError:
        m = message.lower()
        if "read-only" in m:
            return cls("readonly", "gpsd is read-only (started with -b), so it will not write to the receiver: remove -b from GPSD_OPTIONS in "
                       "/etc/default/gpsd and restart gpsd.")
        if "unknown" in m:
            return cls("not_ready", f"gpsd has not identified the receiver yet ({message}).")
        if "can't open" in m or "no devices" in m or "not active" in m:
            return cls("no_device", f"gpsd has no receiver to write to ({message}).")
        return cls("gpsd", f"gpsd refused: {message}")


class UbxSession:
    """Talks UBX with the receiver: `request()` sends a frame and waits for the message `want` picks.

    Messages that arrived before a send are dropped first, so an old answer is never taken for a new one; `data=None`
    only waits (for the ACK that follows a poll's answer, say)."""

    def __init__(self) -> None:
        self._q: asyncio.Queue[UbxMsg | UbxError] = asyncio.Queue()

    def _put(self, item: UbxMsg | UbxError) -> None:
        self._q.put_nowait(item)

    async def _write(self, data: bytes) -> None:
        raise NotImplementedError

    async def request(self, data: bytes | None, want: Callable[[UbxMsg], bool], timeout: float) -> UbxMsg | None:
        loop = asyncio.get_running_loop()
        if data is not None:
            while not self._q.empty():
                item = self._q.get_nowait()
                if isinstance(item, UbxError):
                    raise item
            await self._write(data)
        deadline = loop.time() + timeout
        while True:
            left = deadline - loop.time()
            if left <= 0:
                return None
            try:
                item = await asyncio.wait_for(self._q.get(), left)
            except TimeoutError:
                return None
            if isinstance(item, UbxError):
                raise item
            if want(item):
                return item

    async def __aenter__(self) -> UbxSession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class GpsdUbxSession(UbxSession):
    """UBX through gpsd: `?DEVICE={"path":...,"hexdata":...}` writes to the receiver (gpsd 3.22 and later refuse only
    with -b, or before they have identified the device); a second connection watching with `"raw":1` gets every UBX
    packet the receiver sends as a hex line, NMEA passed through as text. The client's own watch is left as it is."""

    def __init__(self, host: str, port: int, path: str | None):
        super().__init__()
        self.host, self.port, self.path = host, port, path
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self.accepted = 0  # {"class":"ACK"} replies: gpsd wrote our bytes (3.25; 3.22 sends none)

    async def __aenter__(self) -> GpsdUbxSession:
        try:
            reader, self._writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), 5)
        except (TimeoutError, OSError) as e:
            raise UbxError("io", f"cannot connect to gpsd: {e or type(e).__name__}") from e
        self._writer.write(b'?WATCH={"enable":true,"raw":1};\n')
        await self._writer.drain()
        # the raw watch must be on before anything is written, or a quick answer would be missed
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        while True:
            try:
                line = await asyncio.wait_for(reader.readline(), max(0.1, deadline - loop.time()))
            except TimeoutError as e:
                await self.__aexit__()
                raise UbxError("io", "gpsd did not answer ?WATCH") from e
            if not line:
                await self.__aexit__()
                raise UbxError("io", "gpsd closed the connection")
            if line.startswith(b"{") and b'"WATCH"' in line:
                break
        self._reader_task = asyncio.create_task(self._read(reader), name="gpsd-ubx-reader")
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
            self._reader_task = None
        if self._writer is not None:
            self._writer.close()
            self._writer = None

    async def _read(self, reader: asyncio.StreamReader) -> None:
        while True:
            line = await reader.readline()
            if not line:
                self._put(UbxError("io", "gpsd closed the connection"))
                return
            text = line.decode(errors="ignore").strip()
            if text.startswith("{"):
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if msg.get("class") == "ERROR":
                    self._put(UbxError.from_gpsd(str(msg.get("message") or "")))
                elif msg.get("class") == "ACK":
                    self.accepted += 1
                continue
            if text.startswith(("$", "!")):
                continue  # NMEA passed through
            m = ubx.from_hex(text)
            if m is not None:
                self._put(m)

    async def _write(self, data: bytes) -> None:
        if self._writer is None:
            raise UbxError("io", "not connected to gpsd")
        cmd: dict[str, str] = {"path": self.path} if self.path else {}
        cmd["hexdata"] = data.hex()
        self._writer.write(b"?DEVICE=" + json.dumps(cmd, separators=(",", ":")).encode() + b"\n")
        await self._writer.drain()

GNSS = {0: "GPS", 1: "SBAS", 2: "Galileo", 3: "BeiDou", 4: "IMES", 5: "QZSS", 6: "GLONASS", 7: "NavIC"}
# NMEA talker -> constellation, for the serial fallback
TALKER_GNSS = {"GP": "GPS", "GL": "GLONASS", "GA": "Galileo", "GB": "BeiDou", "BD": "BeiDou", "GQ": "QZSS", "GN": "GNSS"}


@dataclass
class Satellite:
    prn: int
    gnss: str = "GPS"
    el: float | None = None  # degrees above the horizon
    az: float | None = None  # degrees from north
    ss: float | None = None  # signal, C/N0 in dBHz (0 or None = not tracked)
    used: bool = False
    health: int | None = None  # gpsd: 0 unknown, 1 ok, 2 unhealthy


@dataclass
class GpsFix:
    mode: int = 0  # 0 unknown, 1 no fix, 2 2D, 3 3D
    lat: float | None = None
    lon: float | None = None
    alt: float | None = None
    time: str | None = None
    sats_used: int = 0
    sats_seen: int = 0
    device: str | None = None
    extra: dict = field(default_factory=dict)
    status: int | None = None  # gpsd fix status (2 = DGPS ...)
    ept: float | None = None  # estimated time error, s
    eph: float | None = None  # horizontal position error, m
    epv: float | None = None
    hdop: float | None = None
    vdop: float | None = None
    pdop: float | None = None
    tdop: float | None = None
    satellites: list[Satellite] = field(default_factory=list)
    toff_ms: float | None = None  # GPS serial time minus system clock at receipt (gpsd TOFF)
    toff_at: float | None = None
    last_msg_at: float | None = None  # wall clock of the last report, any kind
    last_tpv_at: float | None = None  # ... of the last position report
    driver: str | None = None
    subtype: str | None = None
    subtype1: str | None = None  # gpsd: more of MON-VER (u-blox: the protocol version, "PROTVER 14.00")
    bps: int | None = None
    activated: str | None = None
    gpsd_version: str | None = None
    error: str | None = None

    @property
    def has_fix(self) -> bool:
        return self.mode >= 2 and self.lat is not None and self.lon is not None

    def snr_summary(self) -> tuple[float | None, float | None]:
        """(mean C/N0 of the satellites in use, strongest C/N0 seen)."""
        used = [s.ss for s in self.satellites if s.used and s.ss]
        seen = [s.ss for s in self.satellites if s.ss]
        return (round(sum(used) / len(used), 1) if used else None, max(seen) if seen else None)

    def as_dict(self) -> dict:
        d = asdict(self)
        d.pop("extra", None)
        d["has_fix"] = self.has_fix
        d["snr_used_avg"], d["snr_max"] = self.snr_summary()
        return d


FixCb = Callable[[GpsFix], None]
STALE_FIX_S = 10  # u-blox 7 reports every second; this many seconds of silence and the fix is gone


def _num(v: object) -> float | None:
    return float(v) if isinstance(v, int | float) else None


class GpsdClient:
    kind = "gpsd"

    def __init__(self, host: str, port: int, on_fix: FixCb):
        self.host, self.port, self.on_fix = host, port, on_fix
        self.fix = GpsFix()
        self._task: asyncio.Task[None] | None = None
        self.connected = False
        self.connect_error: str | None = None
        self.on_device: Callable[[], None] | None = None  # told when gpsd reports a device change
        self.uid = next(_UIDS)
        self.device_epoch = 0  # +1 each time gpsd has a receiver anew: plugged in, reset, gpsd restarted, reconnected
        self.device_since: float | None = None  # monotonic: when this epoch began
        self.device_msg_at: float | None = None  # monotonic: the last DEVICE/DEVICES report
        self._fresh = True  # a new connection: the next activated device starts an epoch
        self._activated_seen: str | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="gpsd-client")

    # ---- UBX (see timepulse.py) ----------------------------------------------------------------------------------
    def device_key(self) -> Hashable | None:
        """Changes whenever the receiver (re)appears; None while there is none."""
        if not (self.connected and self.fix.activated):
            return None
        return ("gpsd", self.device_epoch, self.fix.device)

    def ubx_ready(self, now: float | None = None) -> tuple[bool, str]:
        """Has gpsd finished its own set-up of the receiver, so a write will not cross it?"""
        now = time.monotonic() if now is None else now
        f = self.fix
        if not (self.connected and f.activated):
            return False, "gpsd has no receiver open."
        since = now - (self.device_since if self.device_since is not None else now)
        quiet = now - (self.device_msg_at if self.device_msg_at is not None else now)
        identified = "u-blox" in (f.driver or "").lower() and bool(f.subtype)
        if (identified and quiet >= GPSD_SETTLE_S) or since >= GPSD_MAX_WAIT_S:
            return True, ""
        return False, "Waiting for gpsd to finish setting up the receiver."

    def receiver_info(self) -> dict[str, Any]:
        sw, hw = ubx.parse_gpsd_subtype(self.fix.subtype)
        return {"sw": sw, "hw": hw, "protver": ubx.protocol_version(self.fix.subtype1), "driver": self.fix.driver, "path": self.fix.device}

    def ubx_session(self) -> GpsdUbxSession:
        return GpsdUbxSession(self.host, self.port, self.fix.device)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    async def _run(self) -> None:
        delay = 2
        while True:
            try:
                reader, writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), 5)
                self.connected = True
                self.connect_error = None
                self._fresh = True
                delay = 2
                # pps: also send TOFF (GPS serial time vs the system clock) every cycle
                writer.write(b'?WATCH={"enable":true,"json":true,"pps":true};\n')
                await writer.drain()
                idle = 0.0
                while True:
                    try:
                        line = await asyncio.wait_for(reader.readline(), 5)
                    except TimeoutError:
                        self._expire()
                        idle += 5
                        if idle >= 30:
                            break  # gpsd itself went quiet: reconnect
                        continue
                    if not line:
                        break
                    idle = 0.0
                    self._handle(line)
                    self._expire()
            except (TimeoutError, OSError) as e:
                self.connect_error = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                log.debug("gpsd connection problem: %s", e)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("gpsd client error")
            self.connected = False
            if self.fix.mode != 0 or self.fix.activated:
                self.fix = GpsFix(gpsd_version=self.fix.gpsd_version)
                self.on_fix(self.fix)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    def _device_changed(self) -> None:
        if self.on_device is not None:
            try:
                self.on_device()
            except Exception:  # noqa: BLE001
                log.debug("gps device callback failed", exc_info=True)

    def _expire(self) -> None:
        """A fix is only as current as the last position report: an unplugged receiver just goes quiet."""
        f = self.fix
        if f.mode and (f.last_tpv_at is None or time.time() - f.last_tpv_at > STALE_FIX_S):
            f.mode, f.lat, f.lon, f.alt, f.sats_used = 0, None, None, None, 0
            f.satellites = []
            self.on_fix(f)

    def _handle(self, line: bytes) -> None:
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            return
        cls = msg.get("class")
        f = self.fix
        f.last_msg_at = time.time()
        if cls == "TPV":
            f.last_tpv_at = f.last_msg_at
            f.mode = int(msg.get("mode", 0) or 0)
            f.lat = msg.get("lat") if f.mode >= 2 else None
            f.lon = msg.get("lon") if f.mode >= 2 else None
            f.alt = msg.get("altHAE", msg.get("alt")) if f.mode >= 3 else None
            f.time = msg.get("time")
            f.device = msg.get("device", f.device)
            f.status = msg.get("status")
            f.ept, f.eph, f.epv = _num(msg.get("ept")), _num(msg.get("eph")), _num(msg.get("epv"))
            self.on_fix(f)
        elif cls == "SKY":
            sats = msg.get("satellites")
            if isinstance(sats, list):  # some SKY reports carry only DOPs
                f.satellites = [
                    Satellite(prn=int(s.get("PRN", 0)), gnss=GNSS.get(s.get("gnssid", 0), "GNSS"), el=_num(s.get("el")), az=_num(s.get("az")),
                              ss=_num(s.get("ss")), used=bool(s.get("used")), health=s.get("health"))
                    for s in sats if isinstance(s, dict)
                ]
                f.sats_seen = len(f.satellites)
                f.sats_used = sum(1 for s in f.satellites if s.used)
            if "uSat" in msg:
                f.sats_used = int(msg["uSat"])
            if "nSat" in msg:
                f.sats_seen = int(msg["nSat"])
            for k in ("hdop", "vdop", "pdop", "tdop"):
                if k in msg:
                    setattr(f, k, _num(msg[k]))
            self.on_fix(f)
        elif cls == "TOFF":
            try:
                real = int(msg["real_sec"]) + int(msg["real_nsec"]) / 1e9
                clock = int(msg["clock_sec"]) + int(msg["clock_nsec"]) / 1e9
                f.toff_ms, f.toff_at = round((real - clock) * 1000, 1), time.time()
            except (KeyError, TypeError, ValueError):
                pass
        elif cls in ("DEVICES", "DEVICE"):
            self.device_msg_at = time.monotonic()
            devs = msg.get("devices") if cls == "DEVICES" else [msg]
            if cls == "DEVICE" and msg.get("path") and not msg.get("activated"):  # gpsd lost the receiver
                f.driver = f.subtype = f.subtype1 = f.bps = f.activated = None
                f.last_tpv_at = None
                self._activated_seen = None
                self._expire()
                self._device_changed()
                return
            if cls == "DEVICES" and not devs:
                f.driver = f.subtype = f.subtype1 = f.bps = f.activated = None
                self._activated_seen = None
            for d in devs or []:
                if isinstance(d, dict) and d.get("path"):
                    f.device = d.get("path")
                    f.driver = d.get("driver", f.driver)
                    f.subtype = d.get("subtype", f.subtype)
                    f.subtype1 = d.get("subtype1", f.subtype1)
                    f.bps = d.get("bps", f.bps)
                    f.activated = d.get("activated", f.activated)
            if f.activated and (self._fresh or f.activated != self._activated_seen):
                # the receiver is new to us: plugged in, reset, gpsd restarted, or this is a new connection
                self.device_epoch += 1
                self.device_since = self.device_msg_at
                self._activated_seen = f.activated
                self._fresh = False
            self._device_changed()
        elif cls == "VERSION":
            f.gpsd_version = msg.get("release")
        elif cls == "ERROR":
            f.error = str(msg.get("message") or "")


# ---- NMEA (serial fallback) -------------------------------------------------
def nmea_checksum_ok(line: str) -> bool:
    if not line.startswith("$") or "*" not in line:
        return False
    body, _, cs = line[1:].partition("*")
    c = 0
    for ch in body:
        c ^= ord(ch)
    try:
        return c == int(cs[:2], 16)
    except ValueError:
        return False


def _coord(v: str, hemi: str, deg_digits: int) -> float | None:
    if not v or len(v) <= deg_digits:
        return None
    try:
        deg = int(v[:deg_digits])
        minutes = float(v[deg_digits:])
    except ValueError:
        return None
    val = deg + minutes / 60
    return -val if hemi in ("S", "W") else val


def _fnum(v: str) -> float | None:
    try:
        return float(v) if v else None
    except ValueError:
        return None


def parse_nmea(line: str, fix: GpsFix, gsv: dict[str, Any] | None = None) -> bool:
    """Update `fix` from one NMEA sentence; returns True when something changed.

    `gsv` is the parser's memory between sentences; pass the same dict every call. It collects a GSV cycle per
    talker (satellites arrive over several sentences) for per-satellite signal in `fix.satellites`, and the
    satellites used across a run of GSA sentences ("_gsa"; multi-GNSS receivers send one GNGSA per system)."""
    line = line.strip()
    if not nmea_checksum_ok(line):
        return False
    body = line[1:].split("*")[0]
    f = body.split(",")
    talker = f[0][:2]
    talker_type = f[0][2:] if len(f[0]) >= 5 else f[0]
    prev = gsv.get("_last") if gsv is not None else None
    if gsv is not None:
        gsv["_last"] = talker_type
    fix.last_msg_at = time.time()
    if talker_type == "GGA" and len(f) >= 10:
        quality = int(f[6] or 0)
        fix.sats_used = int(f[7] or 0)
        fix.hdop = _fnum(f[8])
        if quality > 0:
            fix.lat = _coord(f[2], f[3], 2)
            fix.lon = _coord(f[4], f[5], 3)
            fix.alt = float(f[9]) if f[9] else None
            if fix.mode < 2:
                fix.mode = 2
        else:
            fix.mode = 1
            fix.lat = fix.lon = None
        return True
    if talker_type == "RMC" and len(f) >= 10:
        if f[2] == "A":
            fix.lat = _coord(f[3], f[4], 2)
            fix.lon = _coord(f[5], f[6], 3)
            if fix.mode < 2:
                fix.mode = 2
        else:
            fix.mode = 1
        if f[1] and f[9] and len(f[9]) == 6:
            t, d = f[1], f[9]
            fix.time = f"20{d[4:6]}-{d[2:4]}-{d[0:2]}T{t[0:2]}:{t[2:4]}:{t[4:6]}Z"
        return True
    if talker_type == "GSA" and len(f) >= 3:
        try:
            m = int(f[2] or 1)
        except ValueError:
            return False
        fix.mode = m if m >= 2 else min(fix.mode, 1) if fix.mode else 1
        if len(f) >= 18:
            used = {int(p) for p in f[3:15] if p.isdigit()}
            if gsv is not None:
                if prev == "GSA":
                    used |= gsv.get("_gsa", set())  # the next system's GSA in the same burst adds to the last
                gsv["_gsa"] = used
            for s in fix.satellites:
                s.used = s.prn in used
            fix.pdop, fix.hdop, fix.vdop = _fnum(f[15]), _fnum(f[16]), _fnum(f[17])
        return True
    if talker_type == "GSV" and len(f) >= 4:
        try:
            total, num = int(f[1] or 1), int(f[2] or 1)
            fix.sats_seen = int(f[3] or 0)
        except ValueError:
            return False
        if gsv is not None:
            if num == 1:
                gsv[talker] = []
            cycle = gsv.setdefault(talker, [])
            used = {s.prn for s in fix.satellites if s.used}
            for i in range(4, len(f) - 3, 4):
                if f[i].isdigit():
                    prn = int(f[i])
                    cycle.append(Satellite(prn=prn, gnss=TALKER_GNSS.get(talker, "GNSS"), el=_fnum(f[i + 1]), az=_fnum(f[i + 2]),
                                           ss=_fnum(f[i + 3]), used=prn in used))
            if num == total:
                fix.satellites = [s for t, c in gsv.items() if t != talker and not t.startswith("_") for s in c] + cycle
        return True
    return False


class SerialUbxSession(UbxSession):
    """UBX on the serial port the reader already has open: written there, answers picked out of the NMEA stream."""

    def __init__(self, client: SerialNmeaClient):
        super().__init__()
        self.client = client

    async def __aenter__(self) -> SerialUbxSession:
        if self.client._ser is None:
            raise UbxError("no_device", f"{self.client.device} is not open.")
        self.client._session = self
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self.client._session is self:
            self.client._session = None

    async def _write(self, data: bytes) -> None:
        ser = self.client._ser
        if ser is None:
            raise UbxError("no_device", f"{self.client.device} is not open.")
        try:
            await asyncio.get_running_loop().run_in_executor(None, ser.write, data)
        except Exception as e:  # noqa: BLE001 (pyserial raises its own SerialException)
            raise UbxError("io", f"writing to {self.client.device} failed: {e}") from e


Opener = Callable[[str, int], Any]


def _pyserial_opener() -> Opener | None:
    try:
        import serial  # type: ignore
    except ImportError:
        return None
    return lambda device, baud: serial.Serial(device, baud, timeout=2)


def _read_some(ser: Any) -> bytes:
    """What has arrived, or wait (up to the port's timeout) for at least one byte."""
    return bytes(ser.read(getattr(ser, "in_waiting", 0) or 1))


class SerialNmeaClient:
    kind = "serial"

    def __init__(self, device: str, baud: int, on_fix: FixCb, opener: Opener | None = None):
        self.device, self.baud, self.on_fix = device, baud, on_fix
        self.fix = GpsFix(device=device, bps=baud, driver="NMEA0183 (direct)")
        self._task: asyncio.Task[None] | None = None
        self._gsv: dict[str, Any] = {}
        self.connected = False
        self.connect_error: str | None = None
        self.on_device: Callable[[], None] | None = None  # told when the port is (re)opened
        self.uid = next(_UIDS)
        self._opener = opener
        self._ser: Any = None
        self._session: SerialUbxSession | None = None
        self.opened = 0  # times the port has been opened: a reopen is the receiver back (replugged, reset)
        self.opened_at: float | None = None
        self._nmea_at: float | None = None  # monotonic: the last good sentence

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="nmea-serial")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        self._close()

    # ---- UBX (see timepulse.py) ----------------------------------------------------------------------------------
    def device_key(self) -> Hashable | None:
        return ("serial", self.opened, self.device) if self._ser is not None else None

    def ubx_ready(self, now: float | None = None) -> tuple[bool, str]:
        now = time.monotonic() if now is None else now
        if self._ser is None:
            return False, f"{self.device} is not open."
        if self.opened_at is not None and now - self.opened_at < SERIAL_SETTLE_S:
            return False, "The serial port has just been opened."
        if self._nmea_at is None or now - self._nmea_at > NMEA_FRESH_S:
            return False, f"No NMEA from {self.device} yet."
        return True, ""

    def receiver_info(self) -> dict[str, Any]:
        return {"path": self.device}

    def ubx_session(self) -> SerialUbxSession:
        return SerialUbxSession(self)

    # ---- reading -------------------------------------------------------------------------------------------------
    def _close(self) -> None:
        ser, self._ser = self._ser, None
        if ser is not None:
            try:
                ser.close()
            except Exception:  # noqa: BLE001
                log.debug("closing %s failed", self.device, exc_info=True)
        if self._session is not None:
            self._session._put(UbxError("no_device", f"{self.device} went away."))

    def _feed(self, splitter: ubx.Splitter, raw: bytes) -> None:
        for item in splitter.feed(raw):
            if isinstance(item, UbxMsg):
                if self._session is not None:
                    self._session._put(item)
            elif parse_nmea(item, self.fix, self._gsv):
                self._nmea_at = time.monotonic()
                self.on_fix(self.fix)

    async def _run(self) -> None:
        opener = self._opener or _pyserial_opener()
        if opener is None:
            log.warning("pyserial not installed; serial GPS disabled")
            self.connect_error = "pyserial is not installed"
            return
        loop = asyncio.get_running_loop()
        while True:
            try:
                ser = await loop.run_in_executor(None, opener, self.device, self.baud)
                self._ser = ser
                self.connected = True
                self.connect_error = None
                self.opened += 1
                self.opened_at = time.monotonic()
                log.info("reading NMEA from %s @ %d", self.device, self.baud)
                if self.on_device is not None:
                    try:
                        self.on_device()
                    except Exception:  # noqa: BLE001
                        log.debug("gps device callback failed", exc_info=True)
                splitter = ubx.Splitter()  # NMEA sentences and, once UBX has been sent, binary answers between them
                while True:
                    raw = await loop.run_in_executor(None, _read_some, ser)
                    if raw:
                        self._feed(splitter, raw)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.debug("serial gps: %s", e)
                self.connect_error = str(e)
                self.connected = False
                self._close()
                await asyncio.sleep(5)
