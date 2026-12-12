"""The microphone check (alarms/listener.py): loudness from samples, which card is listened on, the capture process,
the check against the speaker, the room's own noise, and what is kept (figures of the last check, never audio)."""

from __future__ import annotations

import array
import asyncio
import math
import stat
import sys
import time
from types import SimpleNamespace

import pytest

from dawn_core.alarms import listener as ls
from dawn_core.alarms.listener import KEY, Card, Listener, capture_cards, level_db, pick_card
from dawn_core.alarms.ringing import RingRequest
from dawn_core.alarms.service import AlarmService
from dawn_core.app import create_app
from dawn_core.audio.service import AudioService
from dawn_core.config import ConfigManager
from dawn_core.config.schema import DawnConfig
from dawn_core.diagnostics import actions
from dawn_core.state.ui import NextAlarm

CARDS = """ 0 [vc4hdmi0       ]: vc4-hdmi - vc4-hdmi-0
                      vc4-hdmi-0
 1 [sndrpihifiberry]: HifiberryDac - snd_rpi_hifiberry_dac
                      snd_rpi_hifiberry_dac
 2 [Device         ]: USB-Audio - USB PnP Sound Device
                      C-Media Electronics Inc. USB PnP Sound Device at usb-0000:01:00.0-1.3, full speed
 3 [C920           ]: USB-Audio - HD Pro Webcam C920
                      HD Pro Webcam C920 at usb-0000:01:00.0-1.4, high speed
 4 [seeed2micvoicec]: seeed2micvoicec - seeed-2mic-voicecard
                      seeed-2mic-voicecard
"""
PCM = """00-00: MAI PCM i2s-hifi-0 : MAI PCM i2s-hifi-0 : playback 1
01-00: HifiBerry DAC HiFi pcm5102a-hifi-0 : HifiBerry DAC HiFi pcm5102a-hifi-0 : playback 1
02-00: USB Audio : USB Audio : capture 1
03-00: USB Audio : USB Audio : capture 1
04-00: bcm2835-i2s-wm8960-hifi wm8960-hifi-0 : bcm2835-i2s-wm8960-hifi wm8960-hifi-0 : playback 1 : capture 1
"""
MIC = Card(2, "Device", "USB PnP Sound Device", True)


def pcm(samples: list[int]) -> bytes:
    a = array.array("h", samples)
    if sys.byteorder == "big":
        a.byteswap()
    return a.tobytes()


def sine(amplitude: float, n: int = ls.BLOCK, hz: float = 1000.0, dc: int = 0) -> bytes:
    return pcm([int(dc + amplitude * 32767 * math.sin(2 * math.pi * hz * i / ls.RATE)) for i in range(n)])


# ---- loudness ---------------------------------------------------------------------------------------------------------
def test_level_of_silence_and_of_sound() -> None:
    assert level_db(pcm([0] * 1600)) == ls.LOW_DB
    assert level_db(b"") == ls.LOW_DB
    assert level_db(sine(1.0)) == pytest.approx(-3.0, abs=0.1)  # a full-scale sine is 3 dB under full scale
    assert level_db(sine(0.1)) == pytest.approx(-23.0, abs=0.1)
    assert level_db(sine(0.001)) == pytest.approx(-63.0, abs=1.0)
    assert level_db(sine(0.1) + b"\x01") == pytest.approx(-23.0, abs=0.1)  # an odd byte at the end is dropped


def test_a_dc_offset_is_not_sound() -> None:
    """A cheap USB microphone sits a few thousand counts off zero: without taking that off, every block would read
    about -16 dB and nothing quieter could ever be told from silence."""
    assert level_db(pcm([5000] * 1600)) == ls.LOW_DB
    assert level_db(sine(0.01, dc=5000)) == pytest.approx(level_db(sine(0.01)), abs=0.2)


# ---- which card -------------------------------------------------------------------------------------------------------
def test_cards_that_can_record_usb_first() -> None:
    cards = capture_cards(CARDS, PCM)
    assert [(c.index, c.id, c.usb) for c in cards] == [(2, "Device", True), (3, "C920", True), (4, "seeed2micvoicec", False)]
    assert cards[0].name == "USB PnP Sound Device" and cards[0].alsa == "plughw:2,0"
    assert capture_cards("", "") == [] and capture_cards(CARDS, "") == []


def test_a_usb_device_cannot_write_itself_a_card() -> None:
    """The indented line under a card is the device's own description of itself (its USB strings). Only the card's
    own line is read, and only an id of the characters ALSA gives one."""
    cards_text = (" 1 [Device         ]: USB-Audio - USB PnP Sound Device\n"
                  "                      7 [Evil           ]: USB-Audio - not a card at usb-0000:01:00.0-1.3, full speed\n"
                  " 3 [x;reboot       ]: USB-Audio - Odd Id\n"
                  " 5 [Mic-2          ]: USB-Audio - Second Mic\n"
                  "                      Second Mic at usb-0000:01:00.0-1.4, full speed\n")
    pcm_text = ("01-00: USB Audio : USB Audio : capture 1\n"
                "03-00: USB Audio : USB Audio : capture 1\n"
                "05-00: USB Audio : USB Audio : playback 1 : capture 1\n"
                "07-00: USB Audio : USB Audio : capture 1\n"
                "09-00: capture card : a name with capture in it : playback 1\n")
    assert [(c.index, c.id) for c in capture_cards(cards_text, pcm_text)] == [(1, "Device"), (5, "Mic-2")]
    # a name with a line break in it, so that its second half starts a line (the review's own example)
    broken = (" 1 [Device         ]: USB-Audio - USB PnP Sound Device\n"
              " 2 [x              ]: USB-Audio - 2 [Device ]: USB-Audio -\n"
              "2 [Device ]: USB-Audio - USB PnP Sound Device at usb-0000:01:00.0-1.4, full speed\n"
              "7 [Short]: USB-Audio - not laid out as a card\n"
              "12 [Twelve         ]: USB-Audio - Card Twelve\n")
    got = capture_cards(broken, "01-00: USB Audio : USB Audio : capture 1\n02-00: USB Audio : USB Audio : capture 1\n"
                                "07-00: USB Audio : USB Audio : capture 1\n12-00: USB Audio : USB Audio : capture 1\n")
    assert [(c.index, c.id) for c in got] == [(1, "Device"), (2, "x"), (12, "Twelve")]
    assert pick_card(got, "Device").index == 1 and pick_card(got, None).index == 1  # the microphone that was checked, not its namesake
    # a playback device whose name says "capture" cannot record
    assert capture_cards(" 9 [Player         ]: USB-Audio - Player\n", pcm_text) == []
    assert DawnConfig.model_validate({"alarm_defaults": {"listen": {"device": "Mic-2"}}}).alarm_defaults.listen.device == "Mic-2"


def test_the_card_listened_on() -> None:
    cards = capture_cards(CARDS, PCM)
    assert pick_card(cards, None).id == "Device"  # the first USB one
    assert pick_card(cards, "C920").index == 3 and pick_card(cards, "3").id == "C920"
    assert pick_card(cards, "seeed2micvoicec").usb is False  # one that is not USB only when named
    assert pick_card(cards, "nope") is None
    assert pick_card([c for c in cards if not c.usb], None) is None  # never a non-USB card by itself


def test_the_device_setting_takes_a_card_name_or_number_only() -> None:
    """It ends up after `arecord -D`: an ALSA device string can name plugins and files, a card id cannot."""
    ok = DawnConfig.model_validate({"alarm_defaults": {"listen": {"device": "Device"}}})
    assert ok.alarm_defaults.listen.device == "Device"
    for bad in ("plughw:CARD=x", "file:/etc/passwd", "-D", "a b", "../x", "", "x" * 33, "{type file}"):
        with pytest.raises(ValueError):
            DawnConfig.model_validate({"alarm_defaults": {"listen": {"device": bad}}})
    d = DawnConfig().alarm_defaults.listen
    assert d.enabled is False and d.device is None  # off unless switched on


def test_the_command_line_has_only_numbers_from_the_card() -> None:
    evil = Card(7, "x;rm -rf /", "$(reboot)", True, 3)
    assert evil.alsa == "plughw:7,3"


# ---- the capture process ----------------------------------------------------------------------------------------------
def fake_arecord(tmp_path, body: str) -> str:
    p = tmp_path / "arecord"
    p.write_text(f"#!{sys.executable}\nimport sys, time, math, array\nargs = sys.argv[1:]\n{body}\n")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return str(p)


async def test_capture_turns_samples_into_levels_and_keeps_none(tmp_path) -> None:
    binary = fake_arecord(tmp_path, f"""
open({str(tmp_path / 'args')!r}, 'w').write(' '.join(args))
n = {ls.BLOCK}
loud = array.array('h', [int(3276 * math.sin(2 * math.pi * 1000 * i / {ls.RATE})) for i in range(n)]).tobytes()
while True:
    sys.stdout.buffer.write(loud); sys.stdout.buffer.flush(); time.sleep(0.02)
""")
    cap = ls.Capture("plughw:2,0", binary)
    await cap.start()
    for _ in range(100):
        if cap._peak is not None:
            break
        await asyncio.sleep(0.05)
    assert cap.alive and cap.take() == pytest.approx(-23.0, abs=0.2)
    assert (tmp_path / "args").read_text() == f"-q -D plughw:2,0 -f S16_LE -r {ls.RATE} -c 1 -t raw"  # raw to a pipe: no file
    proc = cap._proc
    await cap.stop()
    assert proc.returncode is not None and not cap.alive and cap.take() is None
    # all that is left of the audio is one number at a time
    assert not [k for k, v in vars(cap).items() if isinstance(v, (bytes, bytearray, list, array.array)) and len(v) > 0]


async def test_capture_that_ends_says_what_arecord_said(tmp_path) -> None:
    binary = fake_arecord(tmp_path, f"""
sys.stdout.buffer.write(bytes({ls.BLOCK * 2} * 3)); sys.stdout.buffer.flush()
sys.stderr.write("arecord: main:831: audio open error: Device or resource busy\\n"); sys.exit(1)
""")
    cap = ls.Capture("plughw:2,0", binary)
    await cap.start()
    for _ in range(100):
        if not cap.alive:
            break
        await asyncio.sleep(0.05)
    assert not cap.alive and cap.problem == "arecord: main:831: audio open error: Device or resource busy"
    assert cap.take() == ls.LOW_DB  # what did arrive was silence
    await cap.stop()


async def test_capture_that_does_nothing_but_complain_is_stopped(tmp_path) -> None:
    binary = fake_arecord(tmp_path, """
line = ("arecord: xrun!!! (at least 12.3 ms long)\\n" * 400).encode()
while True:
    sys.stderr.buffer.write(line); sys.stderr.buffer.flush()
""")
    cap = ls.Capture("plughw:2,0", binary)
    await cap.start()
    proc = cap._proc
    for _ in range(200):
        if not cap.alive:
            break
        await asyncio.sleep(0.05)
    assert not cap.alive and proc.returncode is not None and cap.problem == "arecord wrote nothing but errors"
    assert len(cap._err) <= 1024  # and what it said was not collected
    await cap.stop()


async def test_capture_without_arecord(tmp_path) -> None:
    ctx = SimpleNamespace(config=DawnConfig.model_validate({"alarm_defaults": {"listen": {"enabled": True}}}), sim=False)
    li = Listener(ctx, capture=lambda dev: ls.Capture(dev, str(tmp_path / "no-such-arecord")), cards=lambda: [MIC])  # type: ignore[arg-type]
    assert not await li.open("ring")
    assert "arecord could not be started" in (li.problem or "") and li._cap is None
    await li.close("ring")


# ---- the listener -----------------------------------------------------------------------------------------------------
class FakeCapture:
    level: float | None = -55.0
    made = 0

    def __init__(self, device: str):
        self.device = device
        self.alive = False
        self.problem: str | None = None
        type(self).made += 1

    async def start(self) -> None:
        self.alive = True

    def take(self) -> float | None:
        lvl = type(self).level
        return lvl() if callable(lvl) else lvl

    async def stop(self) -> None:
        self.alive = False


class RealListener(Listener):
    def usable(self) -> bool:  # the tests run in the simulator
        return bool(self.cfg.enabled)


@pytest.fixture()
async def rig(tmp_config, monkeypatch):
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        ctx = app.state.ctx
        a: AlarmService = ctx.svc(AlarmService)
        a._task.cancel()
        FakeCapture.level, FakeCapture.made = -55.0, 0
        monkeypatch.setattr(ctx.config.alarm_defaults.listen, "enabled", True)
        monkeypatch.setattr(ctx, "sim", False)  # the check refuses in the simulator; the audio stays simulated
        for name, v in (("SETTLE_S", 0.05), ("CHECK_QUIET_S", 0.3), ("CHECK_START_S", 0.05), ("CHECK_PLAY_S", 0.5), ("AMBIENT_S", 1.0),
                        ("CHECK_EVERY_S", 0.0)):
            monkeypatch.setattr(ls, name, v)
        li = RealListener(ctx, capture=FakeCapture, cards=lambda: [MIC])
        a.listener = li
        yield a, ctx, li


def hears(audio: AudioService, loud: float, quiet: float = -55.0):
    """A microphone that hears `loud` while something plays and `quiet` otherwise."""
    return lambda: loud if audio.arbiter.active is not None else quiet


async def test_a_listener_several_can_hold_open(rig) -> None:
    a, ctx, li = rig
    assert await li.open("ring") and await li.open("ambient") and FakeCapture.made == 1
    cap = li._cap
    await li.close("ambient")
    assert li._cap is cap and cap.alive  # the ring still listens
    await li.close("ring")
    assert li._cap is None and not cap.alive
    await li.close("ring")  # closing twice is nothing


async def test_the_check_passes_when_the_chime_is_heard_well_above_the_room(rig) -> None:
    a, ctx, li = rig
    audio: AudioService = ctx.svc(AudioService)
    await audio.set_volume(45, overlay=False)
    FakeCapture.level = hears(audio, -28.0)
    assert not li.trusted()
    ok, msg = await li.check()
    assert ok and "27 dB above the room at volume 30" in msg, msg
    rec = ctx.db.get(KEY)
    assert rec["ok"] and rec["card"] == MIC.key and rec["volume"] == 30 and rec["quiet_db"] == -55.0 and rec["rise_db"] == 27.0
    assert rec["sink"] == audio.output_name() and rec["ceiling"] == ctx.config.audio.output_ceiling_percent  # what it holds for
    assert li.trusted() and li.judge_volume() == 30 and li.floor_db() == -55.0
    # everything is as it was: the volume, nothing playing, the microphone closed
    assert audio.volume == 45 and not audio.muted and audio.arbiter.active is None and not li._owners and not li.busy
    assert int(ctx.db.get("audio.volume")) == 45  # the check's own volume was never saved
    assert [e["ok"] for e in ctx.db.recent_events(50) if e["kind"] == "listen_check"] == [True]
    # what is kept is figures, not sound
    assert all(isinstance(v, (bool, int, float, str, type(None))) for v in rec.values())


async def test_the_check_fails_when_the_chime_barely_shows(rig) -> None:
    a, ctx, li = rig
    audio: AudioService = ctx.svc(AudioService)
    FakeCapture.level = hears(audio, -47.0)  # 8 dB: under margin_db (6) plus the headroom (6)
    ok, msg = await li.check()
    assert not ok and "only 8 dB" in msg and "needs 12 dB" in msg, msg
    assert not li.trusted() and ctx.db.get(KEY)["ok"] is False
    # a muted sink is unmuted for the check and muted again
    await audio.set_mute(True, overlay=False)
    FakeCapture.level = hears(audio, -20.0)
    ok, _ = await li.check()
    assert ok and audio.muted and li.trusted()


async def test_the_check_is_heard_and_not_played_in_a_loop(rig, monkeypatch) -> None:
    """The check can be started from the network. It may not be made a way to listen to a room unnoticed: its chime
    is never played more quietly than the setting says, and not again and again."""
    a, ctx, li = rig
    audio: AudioService = ctx.svc(AudioService)
    FakeCapture.level = hears(audio, -28.0)
    await audio.set_volume(25, overlay=False)
    # a ceiling on the volume below what the check plays at: refused, not played quietly instead
    monkeypatch.setattr(ctx.config.audio, "max_volume", 25)
    ok, msg = await li.check()
    assert not ok and "audio.max_volume (25)" in msg and "min_volume (30)" in msg, msg
    assert FakeCapture.made == 0 and audio.volume == 25 and ctx.db.get(KEY) is None  # nothing opened, played or kept
    monkeypatch.setattr(ctx.config.audio, "max_volume", 100)
    with pytest.raises(ValueError):
        DawnConfig.model_validate({"alarm_defaults": {"listen": {"min_volume": 19}}})
    # one check, and then not another straight away
    monkeypatch.setattr(ls, "CHECK_EVERY_S", 20.0)
    assert (await li.check())[0] and FakeCapture.made == 1
    ok, msg = await li.check()
    assert not ok and "a moment ago" in msg and FakeCapture.made == 1, msg
    assert li.trusted()  # the result of the one that ran stands
    li._checked_at = time.monotonic() - 19.0
    ok, msg = await li.check()
    assert not ok and "in 1 s" in msg, msg
    # a check that was refused or that failed part-way counts too (it opened the microphone)
    li._checked_at = time.monotonic() - 21.0
    assert (await li.check())[0] and FakeCapture.made == 2
    # a ring is never held up by this: it has nothing to do with the check's clock
    li._checked_at = time.monotonic()
    assert await li.open("ring")
    await li.close("ring")


async def test_diagnostics_gets_the_result_of_the_check_not_the_levels_of_the_room(rig) -> None:
    a, ctx, li = rig
    audio: AudioService = ctx.svc(AudioService)
    FakeCapture.level = hears(audio, -28.0)
    assert (await li.check())[0]
    stored = ctx.db.get(KEY)
    assert stored["quiet_db"] == -55.0 and stored["heard_db"] == -28.0  # kept on the clock: a ring is compared with them
    shown = li.status()["record"]
    assert shown["ok"] and shown["rise_db"] == 27.0 and shown["need_db"] == 12.0 and shown["volume"] == 30
    assert "quiet_db" not in shown and "heard_db" not in shown
    assert "quiet_db" in li.record()  # the listener's own copy is whole

    from dawn_core.diagnostics.service import DiagnosticsService

    report = await ctx.svc(DiagnosticsService).run(fresh=True)
    assert "quiet_db" not in str(report) and "heard_db" not in str(report) and "-55.0" not in str(report)
    events = [e for e in ctx.db.recent_events(50) if e["kind"] == "listen_check"]
    assert events and "quiet_db" not in str(events) and "heard_db" not in str(events)


@pytest.mark.parametrize("field,value", [("quiet_db", float("inf")), ("quiet_db", float("nan")), ("quiet_db", "loud"), ("quiet_db", -1e9),
                                         ("heard_db", float("-inf")), ("rise_db", float("nan")), ("volume", float("inf")), ("volume", 1e400),
                                         ("volume", -5), ("volume", 1000), ("volume", True), ("ceiling", "high"), ("card", 7), ("sink", ["x"]),
                                         ("name", "x" * 5000), ("note", {"a": 1})])
async def test_a_record_the_check_did_not_write_is_no_check(rig, field, value) -> None:
    """The record comes back from the database. One that holds something the check never writes (a level that is
    no number, a volume of a thousand) is not reasoned with: the microphone is not believed until it is checked."""
    a, ctx, li = rig
    audio: AudioService = ctx.svc(AudioService)
    good = {"ok": True, "at": ctx.store.iso(), "card": MIC.key, "name": MIC.name, "volume": 30, "sink": audio.output_name(),
            "ceiling": int(ctx.config.audio.output_ceiling_percent), "quiet_db": -55.0, "heard_db": -28.0, "rise_db": 27.0, "need_db": 12.0, "note": None}
    assert ls.sane_record(good) is good and ls.sane_record({**good, "ok": False, "dropped_at": ctx.store.iso(), "note": "x"}) is not None
    assert ls.sane_record(None) is None and ls.sane_record([good]) is None and ls.sane_record("x") is None
    ctx.db.set(KEY, good)
    assert li.trusted() and li.floor_db() == -55.0 and li.judge_volume() == 30
    ctx.db.set(KEY, {**good, field: value})
    li._record_read = False  # dawn-core started again and reads what is there
    assert li.record() is None and not li.trusted()
    assert li.floor_db() is None and li.judge_volume() == 30 and li.silent(-50.0) is False  # and nothing raises
    st = li.status()
    assert st["record"] is None and st["trusted"] is False
    # checking it again puts a good one in its place
    FakeCapture.level = hears(audio, -28.0)
    assert (await li.check())[0] and li.trusted()


def test_numbers_that_slipped_through_still_do_not_raise() -> None:
    """Belt and braces under sane_record(): the three places that turn the record into numbers."""
    li = Listener.__new__(Listener)
    li.ctx = SimpleNamespace(config=SimpleNamespace(alarm_defaults=SimpleNamespace(listen=SimpleNamespace(min_volume=30))))
    li.ambient_db, li._ambient_at, li.problem = None, 0.0, None
    for rec in ({"volume": float("inf"), "quiet_db": float("inf")}, {"volume": float("nan"), "quiet_db": float("nan")}, {"volume": 10**400, "quiet_db": 10**400}):
        li._record, li._record_read = rec, True
        assert li.judge_volume() in (30, 100) and li.floor_db() is None
        assert li.silent(-120.0) in (True, False)


@pytest.mark.parametrize("case", ["sim", "off", "ringing", "near_alarm", "playing", "no_card", "no_samples", "busy"])
async def test_the_check_refuses_when_it_could_not_be_trusted_or_would_be_in_the_way(rig, monkeypatch, case) -> None:
    a, ctx, li = rig
    audio: AudioService = ctx.svc(AudioService)
    before = audio.volume
    want = ""
    if case == "sim":
        monkeypatch.setattr(ctx, "sim", True)
        want = "simulator"
    elif case == "off":
        monkeypatch.setattr(ctx.config.alarm_defaults.listen, "enabled", False)
        want = "alarm_defaults.listen.enabled"
    elif case == "ringing":
        await a.start_ring(RingRequest(kind="alarm", label="A", source="chime:birds", volume=60, ramp_seconds=0))
        before = audio.volume
        want = "ringing"
    elif case == "near_alarm":
        soon = (ctx.store.now().replace(microsecond=0)).isoformat()
        ctx.store.state.alarms.next = NextAlarm(id=1, label="A", at=soon, in_seconds=0)
        want = "within two minutes"
    elif case == "playing":
        await audio.play("chime:birds", remember=False)
        want = "Something is playing"
    elif case == "no_card":
        li._cards = lambda: []
        want = "No USB microphone found"
    elif case == "no_samples":
        FakeCapture.level = None
        want = "gave no sound"
    elif case == "busy":
        li.busy = True
        want = "already"
    ok, msg = await li.check()
    assert not ok and want in msg, msg
    assert ctx.db.get(KEY) is None and not li.trusted()  # nothing was learnt
    assert audio.volume == before
    if case != "busy":
        assert not li.busy and not li._owners
    if case == "ringing":
        assert a.ring is not None and a.ring.active  # and the ring was not touched
        await a.stop_ringing()


@pytest.mark.parametrize("kind", ["alarm", "nap"])
async def test_a_ring_that_starts_during_the_check_gets_the_volume_from_before_it(rig, monkeypatch, kind) -> None:
    """The check has the volume at its own 30 and the mute off when a nap runs out. The ring plays at its own volume,
    and when it ends what comes back is what the user had (45, muted), not what the check had set. The check keeps
    no result: what it heard was the alarm."""
    a, ctx, li = rig
    audio: AudioService = ctx.svc(AudioService)
    await audio.set_volume(45, overlay=False)
    await audio.set_mute(True, overlay=False)
    monkeypatch.setattr(ls, "CHECK_PLAY_S", 1.5)
    FakeCapture.level = hears(audio, -28.0)
    t = asyncio.create_task(li.check())
    await asyncio.sleep(0.9)  # the chime is playing at the check's volume
    assert audio.volume == 30 and not audio.muted and li._held == (45, True)
    await a.start_ring(RingRequest(kind=kind, label="A", source="chime:birds", volume=70, ramp_seconds=0))  # type: ignore[arg-type]
    await a.ring.settled()
    ok, msg = await t
    assert not ok and "An alarm started during the check" in msg
    assert ctx.db.get(KEY) is None and not li.trusted() and not li.busy and li._held is None
    assert a.ring.active and audio.volume == 70 and audio.arbiter.slot("alarm") is not None  # the alarm, at its own volume
    assert (a.ring.prev_volume, a.ring.prev_muted) == (45, True)
    await a.stop_ringing()
    assert audio.volume == 45 and audio.muted
    assert int(ctx.db.get("audio.volume")) == 45


async def test_a_ring_that_starts_before_the_check_changed_anything_ends_it(rig, monkeypatch) -> None:
    a, ctx, li = rig
    audio: AudioService = ctx.svc(AudioService)
    await audio.set_volume(45, overlay=False)
    monkeypatch.setattr(ls, "CHECK_QUIET_S", 1.0)
    t = asyncio.create_task(li.check())
    await asyncio.sleep(0.3)  # listening to the quiet room
    assert li.busy and li._held is None and audio.volume == 45
    await a.start_ring(RingRequest(kind="alarm", label="A", source="chime:birds", volume=70, ramp_seconds=0))
    await a.ring.settled()
    ok, _ = await t
    assert not ok and ctx.db.get(KEY) is None and a.ring.prev_volume == 45
    await a.stop_ringing()
    assert audio.volume == 45


async def test_after_a_check_a_ring_cut_short_the_room_is_still_measured(rig, monkeypatch) -> None:
    """The overrun is the check's own business: left set, no measurement of the room would ever be taken again and
    every alarm would be compared with the old check's room."""
    a, ctx, li = rig
    audio: AudioService = ctx.svc(AudioService)
    FakeCapture.level = hears(audio, -28.0)
    assert (await li.check())[0]  # an earlier check passed
    monkeypatch.setattr(ls, "CHECK_PLAY_S", 1.5)
    t = asyncio.create_task(li.check())
    await asyncio.sleep(0.9)
    await a.start_ring(RingRequest(kind="nap", label="N", source="chime:birds", volume=70, ramp_seconds=0))
    await a.ring.settled()
    assert not (await t)[0] and li.trusted() and not li._overrun  # the old check stands
    await a.stop_ringing()
    FakeCapture.level = -61.0
    assert await li.sample_ambient() == -61.0 and li.floor_db() == -61.0


async def test_a_dropout_is_not_how_quiet_the_room_is(rig, monkeypatch) -> None:
    """One block of digital silence in the capture (a USB hiccup) among the room's -60 dB: not the floor, and not
    what a chime that was never heard is measured against."""
    a, ctx, li = rig
    audio: AudioService = ctx.svc(AudioService)
    monkeypatch.setattr(ls, "CHECK_QUIET_S", 1.0)  # four readings of the quiet room
    seq = iter([-60.0, ls.LOW_DB, -60.0, -60.0])

    def deaf() -> float:  # hears the room, a dropout, and nothing of the chime
        return next(seq, -60.0)

    FakeCapture.level = deaf
    ok, msg = await li.check()
    assert not ok and "only 0 dB above the room" in msg, msg
    FakeCapture.level = hears(audio, -28.0)
    assert (await li.check())[0]
    seq = iter([-70.0, -59.0, ls.LOW_DB, -60.0, -58.0, -59.5])
    FakeCapture.level = lambda: next(seq, -59.0)
    assert await li.sample_ambient() == -60.0


async def test_a_muted_capture_is_not_a_quiet_room(rig) -> None:
    a, ctx, li = rig
    audio: AudioService = ctx.svc(AudioService)
    FakeCapture.level = hears(audio, -28.0)
    assert (await li.check())[0]
    FakeCapture.level = ls.LOW_DB  # muted in alsamixer since
    assert await li.sample_ambient() is None and li.ambient_db is None and li.problem == ls.SILENT
    assert li.floor_db() == -55.0  # the check's own
    li._ambient_at = 0.0
    assert await li.open("x") and li.problem == ls.SILENT  # arecord starting says nothing about that
    await li.close("x")
    FakeCapture.level = -57.0
    assert await li.sample_ambient() == -57.0 and li.problem is None


async def test_no_check_while_a_nap_is_about_to_run_out(rig) -> None:
    from datetime import timedelta

    from dawn_core.state.ui import TimerInfo

    a, ctx, li = rig
    ctx.store.state.timers.nap = TimerInfo(kind="nap", ends_at=(ctx.store.now() + timedelta(seconds=60)).isoformat(), total_s=1200, remaining_s=60)
    ok, msg = await li.check()
    assert not ok and "within two minutes" in msg and FakeCapture.made == 0
    ctx.store.state.timers.nap = TimerInfo(kind="nap", ends_at=(ctx.store.now() + timedelta(seconds=900)).isoformat(), total_s=1200, remaining_s=900)
    assert not li._near_alarm()


async def test_a_muted_microphone_fails_the_check_and_says_so(rig) -> None:
    a, ctx, li = rig
    audio: AudioService = ctx.svc(AudioService)
    FakeCapture.level = ls.LOW_DB  # digital silence, whatever plays
    ok, msg = await li.check()
    assert not ok and "only silence" in msg and "muted" in msg
    assert ctx.db.get(KEY) is None and audio.arbiter.active is None


async def test_a_problem_is_logged_once_not_at_every_attempt(rig, caplog) -> None:
    a, ctx, li = rig

    class Broken(FakeCapture):
        async def start(self) -> None:
            raise OSError("no such device")

    li._make = Broken
    with caplog.at_level("WARNING", logger="dawn.listen"):
        for _ in range(5):
            li._retry_at = 0.0
            assert not await li.open("ring")
    assert len([r for r in caplog.records if "arecord could not be started" in r.getMessage()]) == 1
    await li.close("ring")


async def test_a_close_that_is_cancelled_has_still_let_go(rig) -> None:
    a, ctx, li = rig
    assert await li.open("ring")
    await li._lock.acquire()  # something else is opening or closing
    t = asyncio.create_task(li.close("ring"))
    await asyncio.sleep(0.01)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    li._lock.release()
    assert "ring" not in li._owners
    await li.open("x")
    await li.close("x")
    assert li._cap is None  # and the next close stops the capture


async def test_the_check_stays_with_this_clock(rig) -> None:
    """A backup has no record of the check, and a restore brings none: what a microphone heard of a speaker in one
    room says nothing on another clock."""
    from dawn_core.system.backup import make_backup, restore_backup

    a, ctx, li = rig
    audio: AudioService = ctx.svc(AudioService)
    FakeCapture.level = hears(audio, -28.0)
    await audio.set_volume(44, overlay=False)  # something a backup does carry
    assert (await li.check())[0] and ctx.db.get(KEY)["ok"]
    doc = make_backup(ctx)
    assert KEY not in doc["db"]["kv"] and "audio.volume" in doc["db"]["kv"]
    li.drop_trust("test")
    doc["db"]["kv"][KEY] = '{"ok": true, "card": "Device|USB PnP Sound Device", "volume": 5, "quiet_db": -80}'
    await restore_backup(ctx, doc)
    assert ctx.db.get(KEY)["ok"] is False and not li.trusted()


async def test_the_room_is_measured_only_while_nothing_plays(rig) -> None:
    a, ctx, li = rig
    audio: AudioService = ctx.svc(AudioService)
    FakeCapture.level = hears(audio, -28.0)
    assert await li.sample_ambient() is None and FakeCapture.made == 0  # not checked yet: the microphone stays closed
    assert (await li.check())[0]
    FakeCapture.made = 0
    quiet = iter([-70.0, -41.0, -44.0, -30.0, -43.5, -42.0, -44.0, -43.0])  # the first is thrown away (settling); a cough at -30

    def room() -> float:
        return next(quiet, -43.0)

    FakeCapture.level = room
    assert await li.sample_ambient() == -44.0  # its quietest moment
    assert li.floor_db() == -44.0 and not li._owners and li._cap is None
    assert await li.sample_ambient() is None and FakeCapture.made == 1  # not again within AMBIENT_EVERY_S
    li._ambient_at -= ls.AMBIENT_EVERY_S + 1
    await audio.play("chime:birds", remember=False)
    assert await li.sample_ambient() is None and FakeCapture.made == 1  # the radio is on: that is not the room
    await audio.stop_level("user")
    li._ambient_at = time.monotonic() - ls.AMBIENT_FRESH_S - 1
    assert li.floor_db() == -55.0  # too old: the check's own quiet room again


async def test_the_room_is_listened_to_while_an_alarm_is_prepared(rig) -> None:
    a, ctx, li = rig
    audio: AudioService = ctx.svc(AudioService)
    FakeCapture.level = hears(audio, -28.0, quiet=-50.0)
    assert (await li.check())[0]
    from dawn_core.alarms.schemas import AlarmIn

    row = a.create(AlarmIn(label="Work", time="06:30", repeat="daily", source="chime:birds"))
    at = ctx.store.now()
    a._prep_key = (row.id or 0, at.isoformat())
    await a._prepare(row, at, a._prep_key)
    assert a._prep is not None and a._prep.ready  # the alarm's own preparation is as it was
    assert li.ambient_db == -50.0 and not li._owners
    # a microphone that hangs cannot hold the preparation up for long
    from dawn_core.alarms import service as asvc

    async def stuck():
        await asyncio.sleep(60)

    li.sample_ambient = stuck  # type: ignore[method-assign]
    asvc.AMBIENT_TIMEOUT_S, keep = 0.2, asvc.AMBIENT_TIMEOUT_S
    try:
        t0 = time.monotonic()
        await a._prepare(row, at, a._prep_key)
        assert time.monotonic() - t0 < 3 and a._prep.ready
    finally:
        asvc.AMBIENT_TIMEOUT_S = keep


async def test_a_dropped_microphone_is_remembered_and_checked_afresh(rig) -> None:
    a, ctx, li = rig
    audio: AudioService = ctx.svc(AudioService)
    FakeCapture.level = hears(audio, -28.0)
    assert (await li.check())[0] and li.trusted()
    li.drop_trust("it sent an alarm to the backup tone and did not hear that either")
    li.drop_trust("again")  # once is enough
    assert not li.trusted() and ctx.db.get(KEY)["dropped_at"] and len([e for e in ctx.db.recent_events(50) if e["kind"] == "listen_distrust"]) == 1
    fresh = RealListener(ctx, capture=FakeCapture, cards=lambda: [MIC])  # after a restart of dawn-core
    assert not fresh.trusted()
    assert (await fresh.check())[0] and fresh.trusted() and "dropped_at" not in ctx.db.get(KEY)
    # another microphone in its place has to be checked itself
    fresh._cards = lambda: [Card(2, "Device", "Some Other Mic", True)]
    assert not fresh.trusted() and fresh.status()["other_card"]


async def test_a_database_that_cannot_answer_means_not_trusted_not_a_crash(rig, monkeypatch) -> None:
    a, ctx, li = rig

    def broken(key, default=None):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(ctx.db, "get", broken)
    assert li.record() is None and not li.trusted() and li.floor_db() is None and li.judge_volume() == 30
    assert li.status()["trusted"] is False


# ---- Diagnostics ------------------------------------------------------------------------------------------------------
async def test_the_actions_refuse_during_a_ring(rig) -> None:
    a, ctx, li = rig
    assert {"audio.test_buzzer", "audio.test_microphone"} <= set(actions.ACTIONS)
    await a.start_ring(RingRequest(kind="alarm", label="A", source="chime:birds", volume=60, ramp_seconds=0))
    for name in ("audio.test_buzzer", "audio.test_microphone"):
        ok, msg = await actions.run(ctx, None, name)  # type: ignore[arg-type]
        assert not ok and "ringing" in msg
    await a.stop_ringing()
    ok, msg = await actions.run(ctx, None, "audio.test_buzzer")  # type: ignore[arg-type]
    assert not ok and "alarm_defaults.buzzer.gpio_pin" in msg  # none is set here
    audio: AudioService = ctx.svc(AudioService)
    FakeCapture.level = hears(audio, -28.0)
    ok, msg = await actions.run(ctx, None, "audio.test_microphone")  # type: ignore[arg-type]
    assert ok and li.trusted()


def _facts(alarms: dict, sim: bool = False) -> dict:
    return {
        "units": {}, "audio": {"backend": "pipewire", "sink": {"description": "amp", "kind": "hifiberry"}, "sinks": [{"name": "a", "id": "1", "description": "amp", "kind": "hifiberry"}],
                               "pinned": None, "volume": 40, "muted": False, "active_source": "none", "flowing": False, "eq_present": True, "ceiling": 100, "max_volume": 100},
        "alarms": {"engine_alive": True, "prepare": None, "ringing": None, "backup_tone_24h": [], "missed_24h": [], "restored_24h": [],
                   "backup_tone_problem": None, "gpio_buzzer": None, **alarms},
        "airplay": {"enabled": False}, "bluetooth": {"enabled": False},
        "display": {"face_clients": [{"connected_at": "2026-10-06T22:00:00"}], "face_mode": "clock", "backlight": "sysfs", "sysfs": "x", "sysfs_writable": True,
                    "brightness": 15, "mode": "auto", "sensor_found": True, "sensor": "veml6030", "lux": 0.4, "night": True},
        "inputs": {"encoder": False, "button": False, "backend": None, "last": None}, "weather": {"enabled": False},
        "system": {"config_error": None, "failed_services": {}, "throttled": None, "throttle_flags": [], "cpu_temp_c": None, "mem_used_percent": None,
                   "disk_data": None, "disk_root": None, "heartbeat_age_s": 1, "error_count": 0, "errors": [], "version": "0.8.0", "git_rev": None,
                   "model": "Raspberry Pi 4", "uptime_s": 60, "sim": sim},
    }


def test_diagnostics_rows_for_the_buzzer_and_the_microphone() -> None:
    from dawn_core.diagnostics import system

    def rows(alarms: dict, sim: bool = False) -> dict:
        return {x.id: x for x in system.checks(_facts(alarms, sim))}

    # facts from before these rows existed (or a service that is not there): no rows, no error
    assert not {"audio.alarm.buzzer", "audio.alarm.microphone"} & set(rows({}))
    assert not {"audio.alarm.buzzer", "audio.alarm.microphone"} & set(rows({"piezo": None, "listen": None}))
    pz = {"pin": None, "active_high": True, "claimed": False, "beeping": False, "problem": None, "unanswered_min": 0}
    off = {"enabled": False, "sim": False, "device": None, "card": None, "trusted": False, "record": None, "other_card": False,
           "problem": None, "after_s": 20, "judge_volume": 30, "listening": False}
    # nothing fitted, nothing switched on: said, but neither a warning nor a failure
    c = rows({"piezo": pz, "listen": off})
    assert c["audio.alarm.buzzer"].status == "info" and c["audio.alarm.microphone"].status == "off"
    assert c["audio.alarm.buzzer"].group == "Alarms" and not c["audio.alarm.buzzer"].actions
    assert not {"audio.alarm.buzzer", "audio.alarm.microphone"} & set(rows({"piezo": pz, "listen": off}, sim=True))  # not in the simulator
    # the buzzer: ready (with its test), and a pin that cannot be used
    c = rows({"piezo": {**pz, "pin": 26, "claimed": True, "unanswered_min": 5}})
    b = c["audio.alarm.buzzer"]
    assert b.status == "ok" and "GPIO26 (active high)" in b.detail and "5 min" in b.detail and b.actions == ["audio.test_buzzer"]
    c = rows({"piezo": {**pz, "pin": 26, "problem": "RuntimeError: GPIO busy"}})
    assert c["audio.alarm.buzzer"].status == "fail" and "GPIO busy" in c["audio.alarm.buzzer"].detail
    c = rows({"piezo": {**pz, "pin": 26}})
    assert c["audio.alarm.buzzer"].status == "info"  # set, its pin not taken yet
    # a pin the reference build has something else on: said, even though the pin could be taken
    from dawn_core.alarms.buzzer import pin_also

    b = rows({"piezo": {**pz, "pin": 25, "claimed": True, "also": pin_also(25)}})["audio.alarm.buzzer"]
    assert b.status == "warn" and "GPIO25" in b.detail and "amplifier" in b.detail and "silent" in b.detail and "/etc/dawn/config.yaml" in (b.hint or "")
    b = rows({"piezo": {**pz, "pin": 2, "claimed": True, "also": pin_also(2)}})["audio.alarm.buzzer"]
    assert b.status == "warn" and "I2C" in b.detail and "silent" not in b.detail
    assert rows({"piezo": {**pz, "pin": 26, "claimed": True, "also": pin_also(26)}})["audio.alarm.buzzer"].status == "ok"
    # the microphone, from not found to believed
    on = {**off, "enabled": True}
    assert rows({"listen": on})["audio.alarm.microphone"].status == "warn" and "No USB microphone" in rows({"listen": on})["audio.alarm.microphone"].detail
    found = {**on, "card": "USB PnP Sound Device"}
    m = rows({"listen": found})["audio.alarm.microphone"]
    assert m.status == "warn" and "not been checked" in m.detail and m.actions == ["audio.test_microphone"]
    rec = {"ok": True, "at": "2026-12-11T07:31:00+11:00", "card": "Device|USB PnP Sound Device", "name": "USB PnP Sound Device", "volume": 30,
           "quiet_db": -55.0, "heard_db": -28.0, "rise_db": 27.0, "need_db": 12.0, "note": None}
    m = rows({"listen": {**found, "trusted": True, "record": rec}})["audio.alarm.microphone"]
    assert m.status == "ok" and "27.0 dB above the room at volume 30" in m.detail and "20 s" in m.detail and "nothing is recorded" in (m.hint or "")
    m = rows({"listen": {**found, "record": {**rec, "ok": False, "rise_db": 8.0}}})["audio.alarm.microphone"]
    assert m.status == "warn" and "only 8.0 dB" in m.detail
    m = rows({"listen": {**found, "record": {**rec, "ok": False, "dropped_at": "2026-12-12T06:31:00+11:00", "note": "it did not hear that either"}}})["audio.alarm.microphone"]
    assert m.status == "warn" and "not believed since 2026-12-12 06:31" in m.detail
    m = rows({"listen": {**found, "card": "Other Mic", "other_card": True, "record": rec}})["audio.alarm.microphone"]
    assert m.status == "warn" and "not the microphone that was checked" in m.detail
    m = rows({"listen": {**found, "other_output": True, "record": rec}})["audio.alarm.microphone"]
    assert m.status == "warn" and "ceiling" in m.detail and "not judged" in m.detail and m.actions == ["audio.test_microphone"]
    m = rows({"listen": {**found, "trusted": True, "record": rec, "problem": ls.SILENT}})["audio.alarm.microphone"]
    assert m.status == "warn" and "muted" in m.detail
    # a ring the buzzer has joined
    c = rows({"ringing": {"label": "Work", "tier": "source", "piezo": "the pinned output (hifiberry) is missing"}})
    assert c["audio.alarm.piezo"].status == "warn" and "pinned output" in c["audio.alarm.piezo"].detail


async def test_diagnostics_collects_the_new_facts(rig) -> None:
    a, ctx, li = rig
    from dawn_core.diagnostics.service import DiagnosticsService

    report = await ctx.svc(DiagnosticsService).run(fresh=True)
    al = report["facts"]["system"]["alarms"] if "alarms" not in report["facts"] else report["facts"]["alarms"]
    assert al["piezo"] == {"pin": None, "active_high": True, "claimed": False, "beeping": False, "problem": None, "unanswered_min": 0, "also": None}
    assert al["listen"]["enabled"] is True and al["listen"]["card"] == MIC.name and al["listen"]["trusted"] is False
    ids = {c["id"] for c in report["checks"]}
    assert {"audio.alarm.buzzer", "audio.alarm.microphone"} <= ids
