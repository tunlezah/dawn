"""The GPS dongle's LED (timesync/timepulse.py): UBX-CFG-TP5 to switch the receiver's time pulse off, and back on.

The receiver here is the simulator's model (dawn_sim/ublox.py, its own framing), so one implementation is checked
against another: through a session that feeds it directly, through the fake gpsd (?DEVICE hexdata, raw watch), and
through a fake serial port. Then when it is applied: once per receiver, again after a replug or reconnect, at once on a
config change (without restarting the GPS client), with a backoff after failures, and what reaches the UI and
diagnostics.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import struct
import threading
import time
from pathlib import Path

import pytest
from dawn_sim.gps import GpsSim
from dawn_sim.simstate import STATE
from dawn_sim.ublox import TP5_FMT, Receiver, frames

from dawn_core.app import create_app
from dawn_core.config import ConfigManager
from dawn_core.config.schema import GpsConfig
from dawn_core.diagnostics import gps as gps_diag
from dawn_core.timesync import gps as gps_mod
from dawn_core.timesync import timepulse, ubx
from dawn_core.timesync.gps import GpsdClient, GpsFix, SerialNmeaClient, UbxError, UbxSession
from dawn_core.timesync.service import TimeSourceService
from dawn_core.timesync.timepulse import OriginalStore, ReceiverId, TimepulseLed, apply_setting

U7, U8 = ReceiverId(7, 14.0, "test"), ReceiverId(8, 18.0, "test")


class ReceiverSession(UbxSession):
    """Bytes straight to the model receiver; its answers back as parsed frames. `mute` drops everything it says,
    `mute_sets` only its answers to a CFG-TP5 set, `ignore_sets` ACKs a set and keeps the old setting."""

    def __init__(self, rx: Receiver):
        super().__init__()
        self.rx = rx
        self.sent: list[bytes] = []
        self.mute = self.mute_sets = self.ignore_sets = False

    async def _write(self, data: bytes) -> None:
        self.sent.append(data)
        is_set = data[2:4] == b"\x06\x31" and len(data) == 8 + 32
        before = list(self.rx.tp5)
        reply = self.rx.feed(data)
        if self.ignore_sets and is_set:
            self.rx.tp5 = before
        if self.mute or (self.mute_sets and is_set):
            return
        for f in frames(reply):
            m = ubx.parse_frame(f)
            assert m is not None
            self._put(m)

    def sets(self) -> list[bytes]:
        return [d for d in self.sent if d[2:4] == b"\x06\x31" and len(d) == 40]


@pytest.fixture(autouse=True)
def _quick(monkeypatch):
    # a silent receiver costs the full timeouts; keep them short here
    monkeypatch.setattr(timepulse, "POLL_TIMEOUT_S", 0.2)
    monkeypatch.setattr(timepulse, "ACK_TIMEOUT_S", 0.2)
    monkeypatch.setattr(timepulse, "TRAILING_ACK_S", 0.05)


@pytest.fixture()
def store(tmp_path: Path) -> OriginalStore:
    return OriginalStore(tmp_path / "gps-timepulse.json")


# ---- one exchange with the receiver ----------------------------------------------------------------------------------
async def test_off_saves_the_original_once_and_darkens_the_led(store) -> None:
    rx = Receiver("u-blox 7")
    factory = list(rx.tp5)
    s = ReceiverSession(rx)
    out = await apply_setting(s, "off", store, U7)
    assert (out.result, out.led) == ("applied", "dark") and "version 0" in out.detail
    assert not rx.active and rx.led(fix=True) == "dark" and rx.led(fix=False) == "dark"
    sent = s.sets()
    assert len(sent) == 1 and sent[0][6:8] == bytes([0, 0])  # tpIdx 0, version 0 for a u-blox 7
    assert sent[0][-2:] == bytes(ubx.checksum(sent[0][2:-2]))
    # everything but `active` and the pulse lengths is the receiver's own
    assert rx.tp5[:7] == factory[:7] and rx.tp5[9] == factory[9] and rx.tp5[10] == factory[10] & ~0x01 and rx.tp5[7:9] == [0, 0]
    saved = json.loads(store.path.read_text())
    assert list(saved["receivers"]) == ["u-blox 7"]
    assert ubx.Tp5.unpack(bytes.fromhex(saved["receivers"]["u-blox 7"]["payload"])) == ubx.tp5_default(7)
    # again: already off, nothing sent, the saved original untouched
    s2 = ReceiverSession(rx)
    again = await apply_setting(s2, "off", store, U7)
    assert again.result == "applied" and s2.sets() == []
    assert json.loads(store.path.read_text()) == saved


async def test_u_blox_8_takes_version_1(store) -> None:
    rx = Receiver("u-blox 8")
    s = ReceiverSession(rx)
    out = await apply_setting(s, "off", store, U8)
    assert out.result == "applied" and "version 1" in out.detail and not rx.active
    assert [d[7] for d in s.sets()] == [1] and rx.naks == 0


async def test_a_setting_already_dark_is_never_saved_as_the_original(store) -> None:
    rx = Receiver("u-blox 7")
    rx.tp5[10] &= ~0x01  # darkened before Dawn kept anything (by hand, or by a Dawn that lost its data dir)
    out = await apply_setting(ReceiverSession(rx), "off", store, U7)
    assert out.result == "applied" and not store.path.exists()
    s = ReceiverSession(rx)
    on = await apply_setting(s, "on", store, U7)
    assert on.result == "no_original" and s.sets() == [] and not rx.active


async def test_nak_is_retried_once_with_the_other_version_byte(store) -> None:
    rx = Receiver("u-blox 8")
    rx.tp5[1] = 0  # reports version 0 in its poll answer, but takes only 1
    s = ReceiverSession(rx)
    out = await apply_setting(s, "off", store, U8)
    assert out.result == "applied" and [d[7] for d in s.sets()] == [0, 1] and rx.naks == 1 and not rx.active
    assert "version 1" in out.detail


async def test_nak_with_both_version_bytes_is_nak(store) -> None:
    rx = Receiver("u-blox 7")
    rx.nak_all = True
    s = ReceiverSession(rx)
    out = await apply_setting(s, "off", store, U7)
    assert out.result == "nak" and [d[7] for d in s.sets()] == [0, 1] and rx.naks == 2
    assert out.led == "blinking" and rx.active  # as it was


async def test_no_answer_to_the_set_is_failed(store) -> None:
    s = ReceiverSession(Receiver("u-blox 7"))
    s.mute_sets = True
    out = await apply_setting(s, "off", store, U7)
    assert out.result == "failed" and "did not acknowledge" in out.detail and len(s.sets()) == 1  # no retry without a NAK


async def test_acked_but_unchanged_is_failed(store) -> None:
    rx = Receiver("u-blox 7")
    s = ReceiverSession(rx)
    s.ignore_sets = True
    out = await apply_setting(s, "off", store, U7)
    assert out.result == "failed" and "still reports" in out.detail and out.led == "blinking"


async def test_silent_receiver_of_a_known_kind_gets_the_default_switched_off(store) -> None:
    rx = Receiver("u-blox 7")
    s = ReceiverSession(rx)
    s.mute = True
    out = await apply_setting(s, "off", store, U7)
    assert out.result == "failed" and not store.path.exists()  # nothing to save, and no ACK
    assert not rx.active  # it did take the setting: the default turned off with version 0
    assert ubx.Tp5.unpack(s.sets()[0][6:-2]) == ubx.tp5_default(7).turned_off(0)


async def test_unknown_silent_receiver_is_unsupported(store) -> None:
    s = ReceiverSession(Receiver("u-blox 7"))
    s.mute = True
    out = await apply_setting(s, "off", store, ReceiverId())
    assert out.result == "unsupported" and s.sets() == []


async def test_on_restores_exactly_what_was_saved(store) -> None:
    rx = Receiver("u-blox 7")
    rx.tp5[3] = 120  # a cable delay someone set: kept through off and back
    own = list(rx.tp5)
    await apply_setting(ReceiverSession(rx), "off", store, U7)
    assert not rx.active
    s = ReceiverSession(rx)
    out = await apply_setting(s, "on", store, U7)
    assert (out.result, out.led) == ("applied", "blinking") and rx.tp5 == own and rx.led(fix=True) == "blinking"
    assert s.sets()[0][6:-2] == struct.pack(TP5_FMT, *own)  # byte for byte what the receiver had
    s2 = ReceiverSession(rx)
    assert (await apply_setting(s2, "on", store, U7)).result == "applied" and s2.sets() == []  # already on


async def test_on_with_nothing_saved_sends_nothing(store, caplog) -> None:
    rx = Receiver("u-blox 7")
    s = ReceiverSession(rx)
    with caplog.at_level("INFO", logger="dawn.gps.led"):
        out = await apply_setting(s, "on", store, U7)
    assert out.result == "no_original" and "Unplugging" in out.detail and s.sets() == []
    assert "unplugging the GPS dongle restores its default" in caplog.text


async def test_the_original_is_kept_per_kind_of_receiver(store) -> None:
    await apply_setting(ReceiverSession(Receiver("u-blox 7")), "off", store, U7)
    rx8 = Receiver("u-blox 8")
    rx8.tp5[10] &= ~0x01  # a u-blox 8 Dawn already darkened (no original for it)
    s = ReceiverSession(rx8)
    assert (await apply_setting(s, "on", store, U8)).result == "no_original" and s.sets() == []  # never the u-blox 7's
    await apply_setting(ReceiverSession(Receiver("u-blox 8")), "off", store, U8)
    assert sorted(json.loads(store.path.read_text())["receivers"]) == ["u-blox 7", "u-blox 8"]
    assert store.load("u-blox 8") == ubx.tp5_default(8) and store.load("u-blox 7") == ubx.tp5_default(7)


def test_store_survives_damage(store) -> None:
    store.path.write_text("{not json")
    assert store.load("u-blox 7") is None
    store.path.write_text(json.dumps({"receivers": {"u-blox 7": {"payload": "zz"}}}))
    assert store.load("u-blox 7") is None
    assert store.save(ubx.tp5_default(7), "u-blox 7") and store.load("u-blox 7") == ubx.tp5_default(7)
    assert not store.path.with_suffix(".tmp").exists()


async def test_identify_by_usb_hw_or_mon_ver() -> None:
    s = ReceiverSession(Receiver("u-blox 8"))
    rid = await timepulse.identify(s, ("1546", "01a7"), {})
    assert rid.generation == 7 and s.sent == []  # the USB id is enough
    rid = await timepulse.identify(s, None, {"hw": "00080000", "protver": 18.0})
    assert (rid.generation, rid.protver) == (8, 18.0) and s.sent == []
    rid = await timepulse.identify(s, None, {})
    assert (rid.generation, rid.protver) == (8, 18.0) and "MON-VER" in rid.how and s.sent == [ubx.poll_mon_ver()]


# ---- through the fake gpsd -------------------------------------------------------------------------------------------
@pytest.fixture()
async def gpsd(monkeypatch):
    """The simulator's gpsd on a free port, a u-blox 7 plugged in; the shared sim state put back afterwards."""
    keep = {k: getattr(STATE, k) for k in ("gps_present", "gps_model", "gps_tp5_nak", "gpsd_readonly", "gps_fix", "units_down")}
    STATE.gps_present, STATE.gps_model, STATE.gps_tp5_nak, STATE.gpsd_readonly, STATE.gps_fix, STATE.units_down = True, "u-blox 7", False, False, True, []
    sim = GpsSim(gpsd_port=0)
    await sim.start()
    assert sim._server is not None
    sim.port = sim._server.sockets[0].getsockname()[1]
    yield sim
    await sim.stop()
    for k, v in keep.items():
        setattr(STATE, k, v)


async def until(pred, timeout: float = 10.0, step: float = 0.05):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        v = pred()
        if v:
            return v
        await asyncio.sleep(step)
    raise AssertionError(f"not met within {timeout} s")


async def test_gpsd_session_switches_the_led(gpsd, store) -> None:
    c = GpsdClient("127.0.0.1", gpsd.port, lambda f: None)
    await c.start()
    try:
        key = await until(c.device_key)
        now = time.monotonic()
        assert c.ubx_ready(now) == (False, "Waiting for gpsd to finish setting up the receiver.")  # gpsd's own set-up first
        assert c.ubx_ready(now + gps_mod.GPSD_SETTLE_S + 0.1)[0]
        info = c.receiver_info()
        assert (info["hw"], info["protver"], info["path"]) == ("00070000", 14.0, "/dev/gps0")
        async with c.ubx_session() as s:
            rid = await timepulse.identify(s, None, info)
            out = await apply_setting(s, "off", store, rid)
            assert s.accepted >= 3  # gpsd ACKed each ?DEVICE write (poll, set, read-back)
        assert out.result == "applied" and STATE.receiver.led(fix=True) == "dark" and rid.generation == 7
        # the client's own watch is untouched: still json with pps (TOFF keeps coming)
        assert c.device_key() == key and c.connected
    finally:
        await c.stop()


async def test_gpsd_read_only_is_reported(gpsd, store) -> None:
    STATE.gpsd_readonly = True
    c = GpsdClient("127.0.0.1", gpsd.port, lambda f: None)
    await c.start()
    try:
        await until(c.device_key)
        async with c.ubx_session() as s:
            with pytest.raises(UbxError) as e:
                await apply_setting(s, "off", store, U7)
        assert e.value.code == "readonly" and "GPSD_OPTIONS" in str(e.value) and STATE.receiver.active
    finally:
        await c.stop()


async def test_gpsd_replug_and_reconnect_are_new_devices(gpsd) -> None:
    c = GpsdClient("127.0.0.1", gpsd.port, lambda f: None)
    changed = []
    c.on_device = lambda: changed.append(c.device_key())
    await c.start()
    try:
        first = await until(c.device_key)
        STATE.gps_present = False
        await until(lambda: c.device_key() is None, 5)
        STATE.gps_present = True
        second = await until(c.device_key, 5)
        assert second != first and second[1] == first[1] + 1
        # gpsd restarted (the connection dropped): the receiver may have been reset, so it is new again
        for w in list(gpsd._clients):
            w.close()
        third = await until(lambda: (k := c.device_key()) not in (None, second) and k, 10)
        assert third[1] > second[1]
        assert None in changed
    finally:
        await c.stop()


def test_gpsd_error_mapping() -> None:
    assert UbxError.from_gpsd("Attempted to write to a read-only device").code == "readonly"
    assert UbxError.from_gpsd("Type of /dev/gps0 is unknown.").code == "not_ready"
    assert UbxError.from_gpsd("Can't open /dev/gps0.").code == "no_device"
    assert UbxError.from_gpsd("Can't perform DEVICE configuration, no devices attached.").code == "no_device"
    assert UbxError.from_gpsd("something else").code == "gpsd"


# ---- through the serial port Dawn already has open -------------------------------------------------------------------
def _nmea(body: str) -> bytes:
    c = 0
    for ch in body:
        c ^= ord(ch)
    return f"${body}*{c:02X}\r\n".encode()


class FakePort:
    """A tty with the model receiver behind it: NMEA every 0.1 s, its UBX answers in between."""

    def __init__(self, rx: Receiver):
        self.rx = rx
        self.out = bytearray()
        self.lock = threading.Lock()
        self.closed = False
        self.written: list[bytes] = []
        self._next_nmea = 0.0

    @property
    def in_waiting(self) -> int:
        with self.lock:
            return len(self.out)

    def write(self, data: bytes) -> int:
        self.written.append(data)
        with self.lock:
            self.out += self.rx.feed(data)
        return len(data)

    def read(self, n: int = 1) -> bytes:
        if self.closed:
            raise OSError("port closed")
        now = time.monotonic()
        with self.lock:
            if now >= self._next_nmea:
                self._next_nmea = now + 0.1
                self.out += _nmea("GPGGA,092725.00,4717.11399,N,00833.91590,E,1,08,1.01,499.6,M,48.0,M,,")
            if self.out:
                data = bytes(self.out)
                self.out.clear()
                return data
        time.sleep(0.02)
        return b""

    def close(self) -> None:
        self.closed = True


async def test_serial_session_switches_the_led_on_the_open_port(store) -> None:
    rx = Receiver("u-blox 7")
    ports: list[FakePort] = []

    def opener(device: str, baud: int) -> FakePort:
        ports.append(FakePort(rx))
        return ports[-1]

    c = SerialNmeaClient("/dev/ttyACM0", 9600, lambda f: None, opener=opener)
    await c.start()
    try:
        key = await until(c.device_key)
        await until(lambda: c._nmea_at)
        assert not c.ubx_ready()[0]  # just opened: let the receiver settle
        assert c.opened_at is not None and c.ubx_ready(c.opened_at + gps_mod.SERIAL_SETTLE_S + 0.01)[0]
        assert not c.ubx_ready(time.monotonic() + gps_mod.NMEA_FRESH_S + 1)[0]  # no NMEA lately: not talking
        async with c.ubx_session() as s:
            out = await apply_setting(s, "off", store, U7)
        assert out.result == "applied" and not rx.active and len(ports) == 1  # written on the port Dawn had open
        assert any(w[2:4] == b"\x06\x31" for w in ports[0].written)
        assert c.fix.sats_used == 8  # NMEA kept flowing to the fix around the UBX answers
        # reopened (replugged): a new device
        await c.stop()
        await c.start()
        assert (await until(c.device_key)) != key and len(ports) == 2
    finally:
        await c.stop()


async def test_serial_port_gone_mid_exchange_is_an_error() -> None:
    c = SerialNmeaClient("/dev/ttyACM0", 9600, lambda f: None)
    with pytest.raises(UbxError):
        async with c.ubx_session():
            pass
    c._ser = FakePort(Receiver())
    async with c.ubx_session() as s:
        c._close()
        with pytest.raises(UbxError) as e:
            await s.request(None, lambda m: True, 0.2)
    assert e.value.code == "no_device"


# ---- when it is applied: the controller ------------------------------------------------------------------------------
class FakePort2:
    """What the controller needs from a GPS client, with the model receiver behind a ReceiverSession."""

    kind = "gpsd"

    def __init__(self, rx: Receiver):
        self.rx = rx
        self.uid = 1
        self.key: object = ("gpsd", 1, "/dev/gps0")
        self.ready = (True, "")
        self.sessions: list[ReceiverSession] = []
        self.error: UbxError | None = None

    def device_key(self):
        return self.key

    def ubx_ready(self, now=None):
        return self.ready

    def receiver_info(self):
        return {"hw": "00070000", "protver": 14.0, "path": "/dev/gps0"}

    @contextlib.asynccontextmanager
    async def ubx_session(self):
        if self.error:
            raise self.error
        s = ReceiverSession(self.rx)
        self.sessions.append(s)
        yield s

    def sets(self) -> int:
        return sum(len(s.sets()) for s in self.sessions)


class FakeSvc:
    def __init__(self, port):
        self.gps = port
        self.presence = "present"

    def _host_for_presence(self):
        raise RuntimeError("no host in this test")


@pytest.fixture()
async def app_ctx(tmp_config):
    # gpsd on a port nobody listens on: never a simulator left running on 2947
    tmp_config.write_text(tmp_config.read_text().replace("  gps:\n    source: sim\n", "  gps:\n    source: sim\n    gpsd_port: 9\n"))
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        ctx = app.state.ctx
        t: TimeSourceService = ctx.svc(TimeSourceService)
        await t.led.stop()  # driven by hand below
        yield ctx


def _led(ctx):
    return ctx.store.state.time_sources.gps.led


async def test_controller_applies_once_per_receiver_and_again_after_a_replug(app_ctx) -> None:
    ctx = app_ctx
    rx = Receiver("u-blox 7")
    port = FakePort2(rx)
    led = TimepulseLed(ctx, FakeSvc(port))
    await led.step(now=100.0)
    st = _led(ctx)
    assert (st.result, st.led, st.setting, st.receiver) == ("applied", "dark", "off", "u-blox 7") and st.at
    assert port.sets() == 1 and not rx.active
    await led.step(now=105.0)
    assert len(port.sessions) == 1  # the same receiver: not talked to again
    # replugged: powered up from its factory setting, a new device key
    rx.power_up()
    port.key = ("gpsd", 2, "/dev/gps0")
    assert rx.led(fix=True) == "blinking"
    await led.step(now=110.0)
    assert not rx.active and port.sets() == 2 and _led(ctx).result == "applied"
    events = [e for e in ctx.db.recent_events(50) if e["kind"] == "gps_led"]
    assert events and events[0]["result"] == "applied"


async def test_controller_waits_for_the_receiver_and_reports_absent(app_ctx) -> None:
    ctx = app_ctx
    port = FakePort2(Receiver())
    svc = FakeSvc(port)
    led = TimepulseLed(ctx, svc)
    port.key, svc.presence = None, "absent"
    await led.step(now=1.0)
    assert _led(ctx).result == "absent" and port.sessions == []
    svc.presence = "present"
    await led.step(now=2.0)
    assert _led(ctx).result == "pending" and "Waiting for the receiver" in _led(ctx).detail
    port.key, port.ready = ("gpsd", 1, "/dev/gps0"), (False, "Waiting for gpsd to finish setting up the receiver.")
    await led.step(now=3.0)
    assert (_led(ctx).result, _led(ctx).detail) == ("pending", "Waiting for gpsd to finish setting up the receiver.") and port.sessions == []
    port.ready = (True, "")
    await led.step(now=4.0)
    assert _led(ctx).result == "applied"


async def test_controller_backs_off_after_a_nak_and_a_new_setting_goes_at_once(app_ctx) -> None:
    ctx = app_ctx
    rx = Receiver("u-blox 7")
    rx.nak_all = True
    port = FakePort2(rx)
    led = TimepulseLed(ctx, FakeSvc(port))
    await led.step(now=0.0)
    assert _led(ctx).result == "nak" and "Trying again in 10 s" in _led(ctx).detail and rx.naks == 2
    await led.step(now=5.0)
    assert rx.naks == 2  # not before the backoff
    await led.step(now=10.5)
    assert rx.naks == 4 and "Trying again in 30 s" in _led(ctx).detail
    await led.step(now=30.0)
    assert rx.naks == 4
    rx.nak_all = False
    await led.step(now=41.0)
    assert _led(ctx).result == "applied" and not rx.active
    # a config change is a new job: applied now, whatever the backoff was
    rx.nak_all = True
    await ctx.cfg_mgr.update({"time_sources": {"gps": {"timepulse_led": "on"}}})
    rx.nak_all = False
    await led.step(now=42.0)
    assert (_led(ctx).setting, _led(ctx).result) == ("on", "applied") and rx.active


async def test_controller_failures_are_never_fatal(app_ctx) -> None:
    ctx = app_ctx
    port = FakePort2(Receiver())
    port.error = UbxError("readonly", "gpsd is read-only (started with -b) ...")
    led = TimepulseLed(ctx, FakeSvc(port))
    await led.step(now=0.0)
    assert _led(ctx).result == "failed" and "read-only" in _led(ctx).detail and "Trying again" in _led(ctx).detail
    port.error = None
    port.ubx_session = _silent_session(port)  # type: ignore[method-assign]
    await led.step(now=11.0)
    assert _led(ctx).result == "failed"


def _silent_session(port: FakePort2):
    @contextlib.asynccontextmanager
    async def session():
        s = ReceiverSession(port.rx)
        s.mute_sets = True
        port.sessions.append(s)
        yield s
    return session


async def test_leave_and_gps_off_send_nothing(app_ctx) -> None:
    ctx = app_ctx
    rx = Receiver()
    port = FakePort2(rx)
    svc = FakeSvc(port)
    led = TimepulseLed(ctx, svc)
    await ctx.cfg_mgr.update({"time_sources": {"gps": {"timepulse_led": "leave"}}})
    await led.step(now=0.0)
    assert _led(ctx).result == "leave" and port.sessions == [] and rx.active
    await ctx.cfg_mgr.update({"time_sources": {"gps": {"timepulse_led": "off", "source": "none"}}})
    await led.step(now=1.0)
    assert _led(ctx).result == "off" and port.sessions == []
    await ctx.cfg_mgr.update({"time_sources": {"gps": {"source": "sim", "enabled": False}}})
    await led.step(now=2.0)
    assert _led(ctx).result == "off" and port.sessions == []
    svc.gps = None
    await ctx.cfg_mgr.update({"time_sources": {"gps": {"enabled": True}}})
    await led.step(now=3.0)
    assert _led(ctx).result == "off"


# ---- the service: source modes, hot reload, status ------------------------------------------------------------------
async def test_led_setting_changes_without_restarting_the_gps_client(app_ctx) -> None:
    ctx = app_ctx
    t: TimeSourceService = ctx.svc(TimeSourceService)
    client = t.gps
    assert isinstance(client, GpsdClient)  # source: sim speaks the gpsd protocol
    t.led._wake.clear()
    await ctx.cfg_mgr.update({"time_sources": {"gps": {"timepulse_led": "on"}}})
    assert t.gps is client and t.led._wake.is_set()  # same client, the controller told
    assert ctx.config.time_sources.gps.timepulse_led == "on"
    t.led._wake.clear()
    await ctx.cfg_mgr.update({"time_sources": {"gps": {"gpsd_port": 10}}})
    assert t.gps is not client and t.led._wake.is_set()  # anything else about the GPS: a new client, the LED looked at again


async def test_source_modes_route_to_the_client_auto_chose(app_ctx, monkeypatch) -> None:
    ctx = app_ctx
    t: TimeSourceService = ctx.svc(TimeSourceService)
    # auto on a real box with no gpsd: the serial reader, and the LED goes through it (its port uid, its key)
    monkeypatch.setattr(ctx, "sim", False)
    await ctx.cfg_mgr.update({"time_sources": {"gps": {"source": "auto", "gpsd_port": 9}}})
    assert isinstance(t.gps, SerialNmeaClient)
    assert t.gps.on_device is not None  # a reopened port kicks the LED
    port = t.gps
    await port.stop()
    rx = Receiver("u-blox 8")
    port._opener = lambda device, baud: FakePort(rx)  # the tty, with a receiver behind it
    await port.start()
    await until(lambda: port._nmea_at)
    led = TimepulseLed(ctx, t)

    async def no_usb() -> None:
        return None

    led._usb_ublox = no_usb  # type: ignore[method-assign]
    await led.step(now=time.monotonic() + gps_mod.SERIAL_SETTLE_S)
    assert _led(ctx).result == "applied" and _led(ctx).receiver == "u-blox 8" and not rx.active  # identified by MON-VER on the port
    await port.stop()
    # serial named outright: the same
    await ctx.cfg_mgr.update({"time_sources": {"gps": {"source": "serial"}}})
    assert isinstance(t.gps, SerialNmeaClient)
    # none: no client, nothing sent
    await ctx.cfg_mgr.update({"time_sources": {"gps": {"source": "none"}}})
    assert t.gps is None
    await led.step()
    assert _led(ctx).result == "off"
    # gpsd: the gpsd client
    await ctx.cfg_mgr.update({"time_sources": {"gps": {"source": "gpsd"}}})
    assert isinstance(t.gps, GpsdClient)


async def test_led_status_survives_fix_updates_and_reaches_diagnostics(app_ctx) -> None:
    ctx = app_ctx
    t: TimeSourceService = ctx.svc(TimeSourceService)
    led = TimepulseLed(ctx, FakeSvc(FakePort2(Receiver())))
    await led.step(now=0.0)
    assert _led(ctx).result == "applied"
    t._on_fix(GpsFix(mode=3, lat=-33.8, lon=151.2, sats_used=7))
    assert _led(ctx).result == "applied"  # a new fix does not wipe the LED status
    c = gps_diag.led_check(_led(ctx).model_dump())
    assert c is not None and (c.id, c.status) == ("gps.led", "ok")
    statuses = {r: gps_diag.led_check({"result": r, "detail": "x"}) for r in ("nak", "failed", "unsupported", "no_original", "pending", "leave", "absent", "off")}
    assert {r: (c.status if c else None) for r, c in statuses.items()} == {
        "nak": "warn", "failed": "warn", "unsupported": "info", "no_original": "info", "pending": "info", "leave": "info", "absent": None, "off": None}
    assert "tape" in (statuses["nak"].hint or "")


def test_the_check_sits_in_the_gps_chain() -> None:
    from test_diagnostics import by_id, gps_facts

    f = gps_facts(led={"setting": "off", "result": "nak", "detail": "refused", "led": "blinking", "receiver": "u-blox 7"})
    c = by_id(gps_diag.checks(f))
    assert c["gps.led"].status == "warn" and "u-blox 7" in c["gps.led"].detail
    assert list(c).index("gps.led") < list(c).index("gps.data")
    assert "gps.led" not in by_id(gps_diag.checks(gps_facts(presence="absent")))


# ---- config ----------------------------------------------------------------------------------------------------------
def test_config_default_and_yaml_on_off() -> None:
    import yaml

    assert GpsConfig().timepulse_led == "off"
    for text, want in (("off", "off"), ("on", "on"), ("leave", "leave"), ('"off"', "off"), ("no", "off"), ("yes", "on")):
        assert GpsConfig(**yaml.safe_load(f"timepulse_led: {text}")).timepulse_led == want
    with pytest.raises(ValueError):
        GpsConfig(timepulse_led="dim")


def test_config_example_has_the_option() -> None:
    text = (Path(__file__).resolve().parents[2] / "config" / "config.example.yaml").read_text()
    assert "timepulse_led: \"off\"" in text or "timepulse_led: 'off'" in text or "timepulse_led: off" in text


# ---- the whole thing against the fake gpsd ---------------------------------------------------------------------------
async def test_end_to_end_startup_replug_and_hot_reload(gpsd, tmp_config, monkeypatch) -> None:
    monkeypatch.setattr(timepulse, "TICK_S", 0.3)
    monkeypatch.setattr(gps_mod, "GPSD_SETTLE_S", 0.3)
    text = tmp_config.read_text().replace("  gps:\n    source: sim\n", f"  gps:\n    source: gpsd\n    gpsd_port: {gpsd.port}\n")
    tmp_config.write_text(text)
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        ctx = app.state.ctx
        t: TimeSourceService = ctx.svc(TimeSourceService)
        client = t.gps
        assert isinstance(client, GpsdClient)
        await until(lambda: _led(ctx).result == "applied", 15)
        assert STATE.receiver.led(fix=True) == "dark" and _led(ctx).led == "dark"
        assert (ctx.data_dir / timepulse.ORIGINAL_FILE).exists()
        # replugged: factory setting, blinking, and dark again by itself
        STATE.gps_present = False
        await until(lambda: client.device_key() is None, 10)
        await until(lambda: _led(ctx).result in ("absent", "pending"), 10)
        STATE.gps_present = True
        await until(lambda: STATE.receiver.sets == 0 and STATE.receiver.led(fix=True) == "blinking", 5)
        t0 = time.monotonic()
        await until(lambda: STATE.receiver.sets >= 1 and STATE.receiver.led(fix=True) == "dark", 30)
        assert time.monotonic() - t0 < 30
        # hot reload: on, then off, with the same GPS client throughout
        await ctx.cfg_mgr.update({"time_sources": {"gps": {"timepulse_led": "on"}}})
        await until(lambda: STATE.receiver.led(fix=True) == "blinking" and _led(ctx).setting == "on", 10)
        await ctx.cfg_mgr.update({"time_sources": {"gps": {"timepulse_led": "off"}}})
        await until(lambda: STATE.receiver.led(fix=True) == "dark" and _led(ctx).result == "applied", 10)
        assert t.gps is client
