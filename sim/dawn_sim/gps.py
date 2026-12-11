"""GPS simulator: 1 Hz NMEA to a pty (optional) and a fake gpsd JSON server.

The fake gpsd answers like gpsd 3.25 with a u-blox 7 (or 8, the hub's `gps_model`): VERSION on connect, DEVICES/WATCH
on ?WATCH, then TPV every second, SKY (satellites with C/N0, DOPs) every few seconds and TOFF (GPS serial time vs the
clock) when the watch asks for "pps". The hub's `gps_signal` sets the strongest satellite's C/N0; the rest fall off
from it.

Writing to the receiver works as in gpsd: `?DEVICE={"path":...,"hexdata":...}` sends the bytes to the receiver model
(ublox.py) and answers {"class":"ACK"}, or an ERROR when gpsd is read-only (-b, the hub's `gpsd_readonly`) or there is
no receiver. What the receiver sends back reaches watchers with "raw":1 as hex lines (and "raw":2 as bytes), with the
NMEA sentences passed through as text, which is how a client reads ACK-ACK / ACK-NAK. A replug powers the receiver up
from its factory setting (no flash, no battery) under a new `activated` time. With --pty, UBX written to the pty by
a real gpsd is answered there too.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import random
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from . import nmea
from .simstate import STATE
from .ublox import MODELS, frames

NMEA_LATENCY_S = 0.14  # u-blox 7 at 9600 baud: the sentences arrive ~0.1-0.2 s after the second
UBX_REPLY_S = 0.08  # a 40-byte UBX reply at 9600 baud, plus the receiver's own turnaround
DEVICE_PATH = "/dev/gps0"


@dataclass
class Watch:
    """A client's ?WATCH policy, with gpsd's defaults: "enable" true when not given, "json" and "raw" kept from the
    last ?WATCH, "pps" false when not given."""

    enable: bool = False
    json: bool = False
    raw: int = 0
    pps: bool = False

    def update(self, body: dict) -> None:
        self.enable = bool(body.get("enable", True))
        if "json" in body:
            self.json = bool(body["json"])
        if "raw" in body:
            self.raw = int(body["raw"] or 0)
        self.pps = bool(body.get("pps", False))


def satellites() -> list[dict]:
    """GPS PRNs plus two SBAS; C/N0 falls off from the strongest; four or more strong ones make a fix."""
    out = []
    n = max(STATE.gps_sats, 4) + 3
    for i in range(n):
        prn = [5, 12, 13, 15, 18, 20, 23, 24, 25, 26, 29, 31, 10, 2, 7, 16][i % 16]
        base = max(0.0, STATE.gps_signal - i * 2.2) if i < n - 2 else 0.0  # the last two are in view but not tracked
        used = STATE.gps_fix and base >= 24 and i < STATE.gps_sats
        ss = max(0.0, base + random.uniform(-1, 1)) if base else 0.0
        out.append({"PRN": prn, "gnssid": 0, "svid": prn, "el": 15 + (prn * 7) % 70, "az": (prn * 37) % 360, "ss": round(ss), "used": used, "health": 1})
    out += [{"PRN": 133, "gnssid": 1, "svid": 133, "el": 30, "az": 300, "ss": round(max(0.0, STATE.gps_signal - 8)), "used": False, "health": 1},
            {"PRN": 137, "gnssid": 1, "svid": 137, "el": 12, "az": 60, "ss": 0, "used": False, "health": 1}]
    return out


def fix_ok() -> bool:
    return STATE.gps_present and STATE.gps_fix and sum(1 for s in satellites() if s["used"]) >= 4


class GpsSim:
    def __init__(self, gpsd_port: int = 2947, pty: bool = False, host: str = "127.0.0.1"):
        self.gpsd_port = gpsd_port
        self.host = host
        self.pty = pty
        self.pty_path: str | None = None
        self._master_fd: int | None = None
        self._clients: dict[asyncio.StreamWriter, Watch] = {}
        self._server: asyncio.AbstractServer | None = None
        self.activated = _iso(ms=True)  # when the receiver was (last) plugged in, as gpsd reports it (to the millisecond)
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> None:
        if self.pty:
            m, s = os.openpty()
            self._master_fd = m
            self.pty_path = os.ttyname(s)
            os.set_blocking(m, False)
            asyncio.get_running_loop().add_reader(m, self._from_pty)
            STATE.note(f"GPS NMEA on pty {self.pty_path} (point gpsd at it with: gpsd -N {self.pty_path})")
        STATE.receiver.power_up(STATE.gps_model)
        self._server = await asyncio.start_server(self._client, self.host, self.gpsd_port)
        STATE.note(f"fake gpsd listening on {self.host}:{self.gpsd_port}")
        self._tick_task = asyncio.create_task(self._tick(), name="gps-tick")  # held: a bare task can be collected

    async def stop(self) -> None:
        self._tick_task.cancel()
        if self._master_fd is not None:
            asyncio.get_running_loop().remove_reader(self._master_fd)
        if self._server is not None:
            self._server.close()
        for w in list(self._clients):
            w.close()

    @staticmethod
    def _send(writer: asyncio.StreamWriter, obj: dict) -> None:
        writer.write(json.dumps(obj).encode() + b"\r\n")

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._send(writer, {"class": "VERSION", "release": "3.25-sim", "rev": "3.25", "proto_major": 3, "proto_minor": 15})
        await writer.drain()
        watch = Watch()
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                txt = line.decode(errors="ignore").strip()
                if txt.startswith("?WATCH"):
                    try:
                        body = json.loads(txt[7:].rstrip(";")) if txt[6:7] == "=" else {}
                    except json.JSONDecodeError:
                        self._send(writer, {"class": "ERROR", "message": "Invalid WATCH: JSON parse error"})
                        await writer.drain()
                        continue
                    watch.update(body)
                    self._send(writer, {"class": "DEVICES", "devices": [self._device()] if STATE.gps_present else []})
                    self._send(writer, {"class": "WATCH", "enable": watch.enable, "json": watch.json, "nmea": False, "raw": watch.raw, "scaled": False,
                                        "timing": False, "split24": False, "pps": watch.pps})
                    await writer.drain()
                    if watch.enable:
                        self._clients[writer] = watch
                    else:
                        self._clients.pop(writer, None)
                elif txt.startswith("?DEVICE"):
                    for reply in self._device_command(txt):
                        self._send(writer, reply)
                    await writer.drain()
                elif txt.startswith("?POLL"):
                    self._send(writer, {"class": "POLL", "time": _iso(), "active": 1, "tpv": [self.tpv()], "sky": [self.sky()]})
                    await writer.drain()
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            self._clients.pop(writer, None)
            writer.close()

    # ---- writing to the receiver -------------------------------------------------------------------------------
    def _device_command(self, txt: str) -> list[dict]:
        """?DEVICE as gpsd 3.25 answers it: an ACK for data written to the receiver, else an ERROR; then the device."""
        try:
            conf = json.loads(txt[8:].rstrip(";")) if txt[7:8] == "=" else {}
        except json.JSONDecodeError:
            return [{"class": "ERROR", "message": "Invalid DEVICE: JSON parse error"}]
        path = conf.get("path")
        if not STATE.gps_present:
            msg = f"Can't open {path}." if path else "Can't perform DEVICE configuration, no devices attached."
            return [{"class": "ERROR", "message": msg}]
        if path and path != DEVICE_PATH:
            return [{"class": "ERROR", "message": f"Can't open {path}."}]
        out: list[dict] = []
        hexdata = conf.get("hexdata")
        if hexdata:
            if STATE.gpsd_readonly:
                out.append({"class": "ERROR", "message": "Attempted to write to a read-only device"})
            else:
                try:
                    data = bytes.fromhex(hexdata)
                except ValueError:
                    data = b""
                if not data:
                    out.append({"class": "ERROR", "message": "invalid hex string"})
                else:
                    self._to_receiver(data)
                    out.append({"class": "ACK"})
        return [*out, self._device()]

    def _to_receiver(self, data: bytes) -> None:
        STATE.receiver.nak_all = STATE.gps_tp5_nak
        reply = STATE.receiver.feed(data)
        if reply:
            t = asyncio.create_task(self._deliver(reply), name="gps-ubx-reply")
            self._tasks.add(t)
            t.add_done_callback(self._tasks.discard)

    async def _deliver(self, reply: bytes) -> None:
        """The receiver's answer, as gpsd passes binary packets on: hex lines to "raw":1 watchers, verbatim to "raw":2."""
        await asyncio.sleep(UBX_REPLY_S)
        if not STATE.gps_present:
            return
        for w, watch in list(self._clients.items()):
            try:
                for f in frames(reply):
                    if watch.raw == 1:
                        w.write(f.hex().encode() + b"\r\n")
                    elif watch.raw >= 2:
                        w.write(f)
                await w.drain()
            except (ConnectionResetError, OSError):
                self._clients.pop(w, None)

    def _from_pty(self) -> None:
        """A real gpsd (or anything else) wrote to the pty: the receiver answers on it."""
        assert self._master_fd is not None
        try:
            data = os.read(self._master_fd, 4096)
        except (BlockingIOError, OSError):
            return
        if data and STATE.gps_present:
            STATE.receiver.nak_all = STATE.gps_tp5_nak
            reply = STATE.receiver.feed(data)
            if reply:
                with contextlib.suppress(OSError):
                    os.write(self._master_fd, reply)

    def tpv(self) -> dict:
        ok = fix_ok()
        d = {"class": "TPV", "device": "/dev/gps0", "mode": 3 if ok else 1, "time": _iso(), "ept": 0.005, "leapseconds": 18}
        if ok:
            d.update({"status": 1, "lat": STATE.gps_lat, "lon": STATE.gps_lon, "alt": 20.0, "altHAE": 39.6, "altMSL": 20.0,
                      "epx": 3.0, "epy": 3.4, "epv": 7.8, "eph": 4.6, "speed": 0.0})
        return d

    def sky(self) -> dict:
        sats = satellites()
        used = sum(1 for s in sats if s["used"])
        d = {"class": "SKY", "device": "/dev/gps0", "nSat": len(sats), "uSat": used, "satellites": sats}
        if used >= 4:
            d.update({"hdop": round(1.0 + 6 / used, 2), "vdop": round(1.4 + 8 / used, 2), "pdop": round(1.8 + 10 / used, 2), "tdop": round(0.9 + 4 / used, 2)})
        else:
            d.update({"hdop": 99.99, "pdop": 99.99})
        return d

    def toff(self) -> dict:
        now = time.time()
        sec = int(now)
        clock = sec + NMEA_LATENCY_S + random.uniform(-0.01, 0.01)
        return {"class": "TOFF", "device": "/dev/gps0", "real_sec": sec, "real_nsec": 0, "clock_sec": int(clock),
                "clock_nsec": int((clock % 1) * 1e9), "precision": -1, "shm": "NTP0", "qErr": 0}

    def _plugged(self, present: bool) -> None:
        """As gpsd does on a hot-plug: a DEVICE message, activated or (unplugged) with activated 0. Plugged in, the
        receiver starts from its factory setting (no flash, no battery), so its LED blinks again."""
        if present:
            STATE.receiver.power_up(STATE.gps_model)
            self.activated = _iso(ms=True)
        msg = self._device() if present else {"class": "DEVICE", "path": DEVICE_PATH, "activated": 0}
        for w, watch in list(self._clients.items()):
            if watch.json:
                try:
                    self._send(w, msg)
                except (ConnectionResetError, OSError):
                    pass

    async def _tick(self) -> None:
        plugged, model = STATE.gps_present, STATE.gps_model
        while True:
            now = datetime.now(UTC)
            if (STATE.gps_present, STATE.gps_model) != (plugged, model):
                if plugged:
                    self._plugged(False)  # a different dongle is an unplug first
                plugged, model = STATE.gps_present, STATE.gps_model
                if plugged:
                    self._plugged(True)
            if self._master_fd is not None:
                data = nmea.burst(now, STATE.gps_lat, STATE.gps_lon, STATE.gps_fix, STATE.gps_sats)
                try:
                    os.write(self._master_fd, data.encode())
                except OSError:
                    pass
            dead = []
            # receiver unplugged, or gpsd "failed" in the hub: nothing reaches the clients
            silent = not STATE.gps_present or "gpsd" in STATE.units_down
            burst = nmea.burst(now, STATE.gps_lat, STATE.gps_lon, STATE.gps_fix, STATE.gps_sats).encode()
            for w, watch in ([] if silent else list(self._clients.items())):
                try:
                    if watch.json:
                        self._send(w, self.tpv())
                        if now.second % 5 == 0:
                            self._send(w, self.sky())
                        if watch.pps and fix_ok():
                            self._send(w, self.toff())
                    if watch.raw:
                        w.write(burst)  # gpsd passes NMEA through as text to raw watchers
                    await w.drain()
                except (ConnectionResetError, OSError):
                    dead.append(w)
            for w in dead:
                self._clients.pop(w, None)
            await asyncio.sleep(1.0)

    def _device(self) -> dict:
        m = MODELS.get(STATE.gps_model, MODELS["u-blox 7"])
        return {"class": "DEVICE", "path": DEVICE_PATH, "driver": "u-blox", "subtype": m.gpsd_subtype, "subtype1": m.gpsd_subtype1,
                "activated": self.activated, "flags": 1, "native": 0, "bps": 9600, "parity": "N", "stopbits": 1, "cycle": 1.00}


def _iso(ms: bool = False) -> str:
    now = datetime.now(UTC)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + (f"{now.microsecond // 1000:03d}Z" if ms else "000Z")
