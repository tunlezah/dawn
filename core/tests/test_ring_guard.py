"""The ring's guard: what the ladder cannot know because it only asks the software, and what can only add sound.

- the GPIO buzzer joins a ring whose pinned output is missing, or that nobody has answered for the set minutes;
- on the backup tone, a GPIO buzzer whose pin could not be taken is tried again;
- a checked microphone that does not hear a ring the software calls audible has the GPIO buzzer join in; a ring it
  still does not hear (or one with no GPIO buzzer) goes to the backup tone. It is never able to stop, quieten or
  shorten a ring.

The guard's steps are driven by hand here, with a clock of their own, so a "minute" takes no time.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from dawn_core.alarms import ringing
from dawn_core.alarms.listener import KEY, Card, Listener
from dawn_core.alarms.ringing import RingRequest
from dawn_core.alarms.service import AlarmService
from dawn_core.app import create_app
from dawn_core.audio.service import AudioService
from dawn_core.config import ConfigManager

CARD = Card(2, "Device", "USB PnP Sound Device", True)


@pytest.fixture()
async def svc(tmp_config):
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        ctx = app.state.ctx
        a: AlarmService = ctx.svc(AlarmService)
        a._task.cancel()
        yield a, ctx


def _events(ctx, kind):
    return [e for e in ctx.db.recent_events(300) if e["kind"] == kind]


async def _until(pred, timeout: float = 6.0) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.05)


class FakeGpio:
    """The GPIO buzzer's pin, without GPIO."""

    def __init__(self) -> None:
        self.beeping = False
        self.claimed = True
        self.held: tuple[int, bool] | None = None
        self.problem: str | None = None
        self.fail = False
        self.starts = 0

    def claim(self, pin: int, active_high: bool) -> bool:
        return not self.fail

    def start(self, pin: int, active_high: bool) -> bool:
        self.starts += 1
        if self.fail:
            return False
        self.beeping = True
        return True

    def stop(self) -> None:
        self.beeping = False

    def close(self) -> None:
        self.stop()


def fit_piezo(a: AlarmService) -> FakeGpio:
    """A GPIO buzzer on pin 26 (the simulator has none)."""
    g = FakeGpio()
    a.buzzer.gpio = g  # type: ignore[assignment]
    a.buzzer.piezo_pin = lambda: (26, True)  # type: ignore[method-assign]
    return g


class FakeCapture:
    """arecord's place: whatever `level` says is what the microphone hears."""

    level: float | None = -30.0
    made = 0

    def __init__(self, device: str):
        self.device = device
        self.alive = False
        self.problem: str | None = None
        self.stopped = False
        type(self).made += 1

    async def start(self) -> None:
        self.alive = True

    def take(self) -> float | None:
        return type(self).level if self.alive else None

    async def stop(self) -> None:
        self.alive = False
        self.stopped = True


class CheckedListener(Listener):
    def usable(self) -> bool:  # the tests run in the simulator, where there is no microphone
        return bool(self.cfg.enabled)


def fit_mic(a: AlarmService, ctx, monkeypatch, *, checked: bool = True, quiet_db: float = -60.0, volume: int = 30) -> Listener:
    FakeCapture.level, FakeCapture.made = -30.0, 0
    monkeypatch.setattr(ctx.config.alarm_defaults.listen, "enabled", True)
    li = CheckedListener(ctx, capture=FakeCapture, cards=lambda: [CARD])
    if checked:
        li._save({"ok": True, "at": ctx.store.iso(), "card": CARD.key, "name": CARD.name, "volume": volume, "quiet_db": quiet_db,
                  "heard_db": -30.0, "rise_db": 30.0, "need_db": 12.0, "note": None,
                  "sink": ctx.svc(AudioService).output_name(), "ceiling": ctx.config.audio.output_ceiling_percent})
    a.listener = li
    return li


async def ring(a: AlarmService, **kw):
    """A ring whose guard is stepped by hand."""
    req = dict(kind="alarm", label="A", source="chime:birds", volume=60, ramp_seconds=0)
    req.update(kw)
    await a.start_ring(RingRequest(**req))  # type: ignore[arg-type]
    r = a.ring
    assert r is not None
    await r.settled()
    assert r._guard_task is not None and not r._guard_task.done()
    r._guard_task.cancel()
    return r


async def steps(r, t0: float, seconds: int) -> float:
    """Step the guard once a second for `seconds`; returns the clock after the last step."""
    for i in range(seconds):
        await r._guard_step(t0 + i + 1)
    return t0 + seconds


# ---- the GPIO buzzer joining in ---------------------------------------------------------------------------------------
async def test_pinned_output_missing_has_the_buzzer_join_while_the_ring_plays_on(svc, monkeypatch) -> None:
    a, ctx = svc
    audio: AudioService = ctx.svc(AudioService)
    g = fit_piezo(a)
    monkeypatch.setattr(ctx.config.audio, "pinned_sink", "hifiberry")
    missing = {"on": True}
    monkeypatch.setattr(audio, "pinned_missing", lambda: missing["on"])
    r = await ring(a)
    audio.missing_looks = 1  # a look found it missing
    t = await steps(r, 1000.0, int(ringing.OUTPUT_MISSING_S) + 8)  # one look could be a hiccup: not yet, however long
    assert not g.beeping and r.piezo_reason is None
    audio.missing_looks = 2  # the next look (2 s after the first, while it is missing) agrees
    t += 1
    await r._guard_step(t)
    assert g.beeping and r.piezo_reason == "the pinned output (hifiberry) is missing"
    assert r.tier == "source" and r.active and audio.arbiter.slot("alarm") is not None  # its own sound carries on
    assert ctx.store.state.alarms.ringing.piezo == r.piezo_reason
    assert [e["reason"] for e in _events(ctx, "ring_piezo")] == [r.piezo_reason]
    # the output coming back does not take the buzzer away again mid-ring
    missing["on"] = False
    await r._guard_step(t + 3)
    assert g.beeping
    # a snooze quietens it with the rest, and the reason is looked at afresh afterwards
    assert await r.snooze()
    assert not g.beeping
    await r._guard_step(t + 4)
    assert r.piezo_reason is None and ctx.store.state.alarms.ringing.piezo is None
    await r.wake_now("test")
    await r.settled()
    await steps(r, t + 10, 20)
    assert not g.beeping and r.piezo_reason is None  # the output is there now
    await r.stop()
    assert len(_events(ctx, "ring_piezo")) == 1


async def test_a_single_missed_look_at_the_outputs_does_not_start_the_buzzer(svc, monkeypatch) -> None:
    """One pw-dump that failed leaves no outputs until the next look, which can be more than 12 s away (the audio
    loop waits for other things between looks). That alone is not "no output": the look after it finds them."""
    a, ctx = svc
    audio: AudioService = ctx.svc(AudioService)
    g = fit_piezo(a)
    r = await ring(a)
    audio._sinks, audio.missing_looks = [], 1  # as one failed look leaves it
    assert not audio.has_output()
    t = await steps(r, 1000.0, 30)
    assert not g.beeping and r.piezo_reason is None  # however long the next look takes to come
    await audio.refresh_sinks()  # and it finds them
    assert audio.missing_looks == 0 and audio.has_output()
    await steps(r, t, 30)
    assert not g.beeping and r.piezo_reason is None
    await r.stop()


async def test_no_output_at_all_has_the_buzzer_join(svc, monkeypatch) -> None:
    a, ctx = svc
    audio: AudioService = ctx.svc(AudioService)
    g = fit_piezo(a)
    r = await ring(a)

    async def none():
        return []

    monkeypatch.setattr(audio.backend, "list_sinks", none)
    await audio.refresh_sinks()  # a look: nothing
    await audio.refresh_sinks()  # and the next one
    assert audio.missing_looks == 2 and not audio.has_output()
    t = await steps(r, 1000.0, int(ringing.OUTPUT_MISSING_S))
    assert not g.beeping  # 12 s in full as well
    await steps(r, t, 2)
    assert g.beeping and r.piezo_reason == "no audio output"
    await r.stop()
    assert not g.beeping


async def test_nobody_answering_has_the_buzzer_join_after_the_set_minutes(svc, monkeypatch) -> None:
    a, ctx = svc
    g = fit_piezo(a)
    monkeypatch.setattr(ctx.config.alarm_defaults.buzzer, "unanswered_after_minutes", 2)
    r = await ring(a)
    t = await steps(r, 1000.0, 119)
    assert not g.beeping
    t = await steps(r, t, 3)
    assert g.beeping and r.piezo_reason == "nobody answered for 2 min" and r.tier == "source"
    # a snooze is an answer: the minutes count again from when it rings on
    assert await r.snooze()
    await r._guard_step(t + 1)
    assert not g.beeping and r.piezo_reason is None
    await r.wake_now("test")
    await r.settled()
    t = await steps(r, t + 600, 100)
    assert not g.beeping
    await steps(r, t, 25)
    assert g.beeping
    await r.stop()


async def test_never_by_default_and_never_without_a_buzzer(svc, monkeypatch) -> None:
    a, ctx = svc
    audio: AudioService = ctx.svc(AudioService)
    assert ctx.config.alarm_defaults.buzzer.unanswered_after_minutes == 0
    g = fit_piezo(a)
    r = await ring(a)
    await steps(r, 1000.0, 3600)  # an hour unanswered, the default settings: nothing joins
    assert not g.beeping and r.piezo_reason is None
    await r.stop()
    # no GPIO buzzer fitted: a missing output changes nothing (and logs nothing)
    del a.buzzer.piezo_pin  # type: ignore[attr-defined]
    assert a.buzzer.piezo_pin() is None
    monkeypatch.setattr(audio, "pinned_missing", lambda: True)
    monkeypatch.setattr(ctx.config.alarm_defaults.buzzer, "unanswered_after_minutes", 1)
    r = await ring(a)
    audio.missing_looks = 5
    await steps(r, 5000.0, 120)
    assert g.starts == 0 and r.piezo_reason is None and not _events(ctx, "ring_piezo")
    assert r.tier == "source" and r.active
    await r.stop()


async def test_on_the_backup_tone_a_pin_that_could_not_be_taken_is_tried_again(svc) -> None:
    a, ctx = svc
    g = fit_piezo(a)
    g.fail = True
    r = await ring(a, start_tier="buzzer", start_reason="no audio output found")
    await _until(lambda: a.buzzer.active)
    assert g.starts == 1 and not g.beeping  # the tone's own start asked, and the pin was not to be had
    t = await steps(r, 1000.0, 11)
    assert g.starts == 4 and not g.beeping  # asked again every PIEZO_RETRY_S
    g.fail = False
    await steps(r, t, int(ringing.PIEZO_RETRY_S) + 1)
    assert g.beeping and r.piezo_reason is None  # it belongs to the rung: no join is noted
    await r.stop()
    assert not g.beeping


async def test_a_guard_that_fails_does_not_touch_the_ring(svc, monkeypatch) -> None:
    a, ctx = svc
    await a.start_ring(RingRequest(kind="alarm", label="A", source="chime:birds", volume=60, ramp_seconds=0))
    r = a.ring
    await r.settled()
    calls = {"n": 0}

    async def boom(now: float) -> None:
        calls["n"] += 1
        raise RuntimeError("guard broke")

    monkeypatch.setattr(r, "_guard_step", boom)
    await _until(lambda: calls["n"] >= 2, timeout=4.0)  # it failed, and was tried again
    assert r.active and r.tier == "source" and not r._guard_task.done() and ctx.store.state.alarms.ringing is not None
    assert await r.snooze()
    await r.stop()
    await asyncio.sleep(0)
    assert r._guard_task.done()  # and it ends with the ring


async def test_the_guard_runs_by_itself_once_a_second(svc, monkeypatch) -> None:
    a, ctx = svc
    audio: AudioService = ctx.svc(AudioService)
    g = fit_piezo(a)
    monkeypatch.setattr(ringing, "OUTPUT_MISSING_S", 0.5)
    monkeypatch.setattr(audio, "pinned_missing", lambda: True)
    monkeypatch.setattr(ctx.config.audio, "pinned_sink", "usb")
    audio.missing_looks = 2
    await a.start_ring(RingRequest(kind="alarm", label="A", source="chime:birds", volume=60, ramp_seconds=0))
    await _until(lambda: g.beeping, timeout=5.0)
    await a.stop_ringing()
    assert not g.beeping


async def test_the_buzzer_is_quiet_at_the_press_not_when_the_audio_has_let_go(svc, monkeypatch) -> None:
    """A snooze or the stop can wait on the audio (a DAB tune still under way): the GPIO buzzer does not beep on
    through that."""
    a, ctx = svc
    audio: AudioService = ctx.svc(AudioService)
    g = fit_piezo(a)
    monkeypatch.setattr(ctx.config.alarm_defaults.buzzer, "unanswered_after_minutes", 1)
    r = await ring(a)
    await steps(r, 1000.0, 62)
    assert g.beeping
    gate = asyncio.Event()
    pause, stop_level = audio.arbiter.pause_level, audio.stop_level

    async def slow_pause(level):
        await gate.wait()
        await pause(level)

    async def slow_stop(level):
        await gate.wait()
        await stop_level(level)

    monkeypatch.setattr(audio.arbiter, "pause_level", slow_pause)
    task = asyncio.create_task(r.snooze())
    await asyncio.sleep(0.05)
    assert not task.done() and not g.beeping  # still letting go, and already quiet
    gate.set()
    assert await task
    await r.wake_now("test")
    await r.settled()
    await steps(r, 2000.0, 62)
    assert g.beeping
    gate.clear()
    monkeypatch.setattr(audio, "stop_level", slow_stop)
    task = asyncio.create_task(r.stop())
    await asyncio.sleep(0.05)
    assert not task.done() and not g.beeping
    gate.set()
    await task


# ---- the microphone -------------------------------------------------------------------------------------------------
async def test_a_ring_the_microphone_hears_is_left_alone(svc, monkeypatch) -> None:
    a, ctx = svc
    li = fit_mic(a, ctx, monkeypatch)
    r = await ring(a)
    await _until(lambda: r.audible is True)
    await steps(r, 1000.0, 120)
    assert r.tier == "source" and r._mic_heard and li._owners == {"ring"}
    assert not _events(ctx, "ring_fallback")
    await r.stop()
    assert not li._owners and li._cap is None  # the microphone is closed with the ring


async def test_a_ring_the_microphone_cannot_hear_has_the_gpio_buzzer_join_and_keeps_its_sound(svc, monkeypatch) -> None:
    """The first step takes nothing away: if it is the microphone that is wrong (a quiet passage on the radio), the
    alarm's own sound plays on with the buzzer beside it."""
    a, ctx = svc
    audio: AudioService = ctx.svc(AudioService)
    g = fit_piezo(a)
    li = fit_mic(a, ctx, monkeypatch)
    after = ctx.config.alarm_defaults.listen.after_s
    r = await ring(a)
    await _until(lambda: r.audible is True)
    slot = audio.arbiter.slot("alarm")
    t = await steps(r, 1000.0, 5)  # heard
    FakeCapture.level = -58.0  # the amp loses power: the software still says it plays
    t = await steps(r, t, after - 2)
    assert r.piezo_reason is None and not g.beeping  # not yet: heard in two of the last twenty seconds
    await r._guard_step(t + 1)
    assert r.piezo_reason == f"the microphone heard almost nothing for {after} s" and g.beeping
    assert r.tier == "source" and r.active and r.fallback_reason is None and not _events(ctx, "ring_fallback")
    assert audio.arbiter.slot("alarm") is slot and slot.source.ref == "chime:birds" and audio.volume == 60  # nothing taken away
    assert [e["reason"] for e in _events(ctx, "ring_piezo")] == [r.piezo_reason]
    assert ctx.store.state.alarms.ringing.piezo == r.piezo_reason
    # it hears the buzzer: that is the end of it, and it stays believed
    FakeCapture.level = -20.0
    await steps(r, t + 2, 300)
    assert r.tier == "source" and li.trusted() and not _events(ctx, "ring_fallback") and not _events(ctx, "listen_distrust")
    assert r._mic_heard and r._piezo_heard
    # a snooze quietens the buzzer. This ring was heard before it was lost (a soft passage, perhaps): it is judged
    # afresh when it rings again, and the buzzer does not come back by itself
    assert await r.snooze()
    assert not g.beeping
    await r._guard_step(t + 400)
    assert r.piezo_reason is None and ctx.store.state.alarms.ringing.piezo is None
    await r.wake_now("test")
    await r.settled()
    await steps(r, t + 1000, 60)
    assert not g.beeping and r.piezo_reason is None and len(_events(ctx, "ring_piezo")) == 1
    await r.stop()
    assert not g.beeping


async def test_a_ring_never_heard_has_the_buzzer_back_at_once_after_a_snooze(svc, monkeypatch) -> None:
    """A dead amp: the ring was not heard once. After a snooze the buzzer is there with the ring, not after another
    silent minute (the ramp up to the checked volume, then `after_s`); and a speaker that dies during a ring is in
    the same place from its second verdict on."""
    a, ctx = svc
    g = fit_piezo(a)
    fit_mic(a, ctx, monkeypatch)
    after = ctx.config.alarm_defaults.listen.after_s
    r = await ring(a)
    await _until(lambda: r.audible is True)
    FakeCapture.level = -58.0
    t = await steps(r, 1000.0, after + 2)
    reason = f"the microphone heard nothing for {after} s"
    assert g.beeping and r.piezo_reason == reason and r.tier == "source" and r._mic_verdict == reason
    FakeCapture.level = -20.0  # the buzzer
    t = await steps(r, t, 30)
    assert r.tier == "source" and r._piezo_heard and not r._mic_heard  # what it hears is the buzzer, not the alarm
    for n in (2, 3):
        assert await r.snooze()
        assert not g.beeping
        await r._guard_step(t + 1)
        assert r.piezo_reason is None
        await r.wake_now("test")
        await r.settled()
        t += 600
        await r._guard_step(t)
        assert g.beeping and r.piezo_reason == reason and r.tier == "source"
        assert len(_events(ctx, "ring_piezo")) == n
    await r.stop()
    assert not g.beeping


async def test_a_gpio_buzzer_that_cannot_beep_is_not_waited_for(svc, monkeypatch) -> None:
    """Its pin is set but cannot be taken: there is nothing to listen for a second `after_s`. The backup tone at once,
    as on a clock with no GPIO buzzer."""
    a, ctx = svc
    g = fit_piezo(a)
    g.fail = True
    fit_mic(a, ctx, monkeypatch)
    after = ctx.config.alarm_defaults.listen.after_s
    r = await ring(a)
    await _until(lambda: r.audible is True)
    FakeCapture.level = -58.0
    await steps(r, 1000.0, after + 2)
    assert r.tier == "buzzer" and not g.beeping and _events(ctx, "ring_fallback")[0]["by"] == "microphone"
    await r.stop()


async def test_a_door_or_a_cough_is_not_the_alarm(svc, monkeypatch) -> None:
    """A dead speaker in a room that is not perfectly still: one loud second every quarter of a minute. Heard in 2
    of the last 20 seconds is not a ring that is heard."""
    a, ctx = svc
    g = fit_piezo(a)
    fit_mic(a, ctx, monkeypatch)
    after = ctx.config.alarm_defaults.listen.after_s
    assert ringing.heard_enough(after) == 2 and ringing.heard_enough(10) == 2 and ringing.heard_enough(120) == 12
    r = await ring(a)
    await _until(lambda: r.audible is True)
    t = 1000.0
    for i in range(2):
        FakeCapture.level = -58.0
        t = await steps(r, t, 14)
        FakeCapture.level = -40.0
        t = await steps(r, t, 1)
    assert g.beeping and r.piezo_reason == f"the microphone heard almost nothing for {after} s"
    assert len(_events(ctx, "ring_piezo")) == 1
    await r.stop()


async def test_a_ring_still_unheard_with_the_gpio_buzzer_goes_to_the_backup_tone(svc, monkeypatch) -> None:
    a, ctx = svc
    audio: AudioService = ctx.svc(AudioService)
    g = fit_piezo(a)
    li = fit_mic(a, ctx, monkeypatch)
    after = ctx.config.alarm_defaults.listen.after_s
    r = await ring(a)
    await _until(lambda: r.audible is True)
    FakeCapture.level = -58.0
    t = await steps(r, 1000.0, after + 2)
    assert g.beeping and r.tier == "source"  # the first step
    t = await steps(r, t, after - 2)
    assert r.tier == "source"  # `after_s` in full once more
    await steps(r, t, 2)
    assert r.tier == "buzzer" and r.active
    assert r.fallback_reason == f"the microphone heard nothing for {after} s"
    ev = _events(ctx, "ring_fallback")
    assert len(ev) == 1 and ev[0]["by"] == "microphone" and ev[0]["tier"] == "buzzer" and ev[0]["from_tier"] == "source"
    await r.settled()
    await _until(lambda: a.buzzer.active and g.beeping)  # the tone, and the GPIO buzzer still
    assert ctx.store.state.alarms.ringing.face_beep and audio.volume == 60  # nothing was turned down
    # it hears the tone: it was right, and stays believed
    FakeCapture.level = -20.0
    await steps(r, t + 2, after + 5)
    assert li.trusted() and r._tone_heard and not _events(ctx, "listen_distrust")
    await r.stop()


async def test_without_a_gpio_buzzer_an_unheard_ring_goes_straight_to_the_backup_tone(svc, monkeypatch) -> None:
    a, ctx = svc
    fit_mic(a, ctx, monkeypatch)
    after = ctx.config.alarm_defaults.listen.after_s
    r = await ring(a)
    await _until(lambda: r.audible is True)
    FakeCapture.level = -58.0
    t = await steps(r, 1000.0, after)
    assert r.tier == "source"
    await steps(r, t, 2)
    assert r.tier == "buzzer" and r.piezo_reason is None and _events(ctx, "ring_fallback")[0]["by"] == "microphone"
    await r.stop()


async def test_a_buzzer_that_joined_for_another_reason_is_not_asked_twice(svc, monkeypatch) -> None:
    """Nobody answered, so the GPIO buzzer beeps already; the microphone hears nothing at all (so not that either):
    the next step is the backup tone."""
    a, ctx = svc
    g = fit_piezo(a)
    fit_mic(a, ctx, monkeypatch)
    monkeypatch.setattr(ctx.config.alarm_defaults.buzzer, "unanswered_after_minutes", 1)
    after = ctx.config.alarm_defaults.listen.after_s
    r = await ring(a)
    await _until(lambda: r.audible is True)
    t = await steps(r, 1000.0, 62)
    assert g.beeping and r.piezo_reason == "nobody answered for 1 min" and r.tier == "source"
    FakeCapture.level = -58.0
    await steps(r, t, after + 2)
    assert r.tier == "buzzer" and len(_events(ctx, "ring_piezo")) == 1
    await r.stop()


async def test_the_room_a_ring_is_compared_with_is_the_one_it_began_in(svc, monkeypatch) -> None:
    """The room was measured at -60 dB before the alarm; a quarter of an hour and two snoozes later that measurement
    is stale and the listener would answer with the check's own (a noisier afternoon, -45 dB). The ring keeps what it
    began with: an alarm 12 dB above the real room is still heard."""
    from dawn_core.alarms import listener as ls

    a, ctx = svc
    li = fit_mic(a, ctx, monkeypatch, quiet_db=-45.0)
    li.ambient_db, li._ambient_at = -60.0, time.monotonic()
    r = await ring(a)
    await _until(lambda: r.audible is True)
    FakeCapture.level = -48.0
    t = await steps(r, 1000.0, 5)
    assert r._floor == -60.0
    li._ambient_at -= ls.AMBIENT_FRESH_S + 5
    assert li.floor_db() == -45.0
    await steps(r, t, 300)
    assert r.tier == "source" and r._mic_heard and not _events(ctx, "ring_fallback")
    await r.stop()


async def test_a_muted_microphone_is_no_judge(svc, monkeypatch) -> None:
    """Digital silence from a microphone that had a hiss of its own when it was checked: its capture was muted or
    switched off since. Nothing is judged by that (and Diagnostics says why)."""
    from dawn_core.alarms import listener as ls

    a, ctx = svc
    g = fit_piezo(a)
    li = fit_mic(a, ctx, monkeypatch)
    r = await ring(a)
    await _until(lambda: r.audible is True)
    FakeCapture.level = ls.LOW_DB
    t = await steps(r, 1000.0, 300)
    assert r.tier == "source" and r.piezo_reason is None and not g.beeping and li.problem == ls.SILENT
    assert li.status()["problem"] == ls.SILENT
    FakeCapture.level = -30.0  # switched on again
    await steps(r, t, 2)
    assert li.problem is None and r._mic_heard
    await r.stop()


async def test_a_microphone_that_was_silent_when_checked_is_judged_by_silence(svc, monkeypatch) -> None:
    """One with a noise gate gives digital silence in a quiet room, and did at its check: for that one, silence is
    what "nothing heard" looks like."""
    from dawn_core.alarms import listener as ls

    a, ctx = svc
    g = fit_piezo(a)
    fit_mic(a, ctx, monkeypatch, quiet_db=ls.LOW_DB)
    after = ctx.config.alarm_defaults.listen.after_s
    r = await ring(a)
    await _until(lambda: r.audible is True)
    FakeCapture.level = ls.LOW_DB
    await steps(r, 1000.0, after + 3)
    assert g.beeping and r.piezo_reason is not None
    await r.stop()


async def test_an_alarm_with_pauses_is_heard(svc, monkeypatch) -> None:
    """A chime with gaps between its strokes, speech with pauses, a soft passage with a few louder seconds in it:
    heard in two of any twenty seconds is heard."""
    a, ctx = svc
    g = fit_piezo(a)
    fit_mic(a, ctx, monkeypatch)
    r = await ring(a)
    await _until(lambda: r.audible is True)
    t = 1000.0
    for quiet, loud, times in ((4, 1, 30), (9, 1, 20), (2, 1, 10), (12, 8, 10), (15, 5, 10)):
        for _ in range(times):
            FakeCapture.level = -58.0
            t = await steps(r, t, quiet)
            FakeCapture.level = -40.0
            t = await steps(r, t, loud)
    assert r.tier == "source" and r.piezo_reason is None and not g.beeping
    await r.stop()


@pytest.mark.parametrize("case", ["unchecked", "disabled", "failed_check", "other_card", "no_card", "quiet_alarm", "no_samples", "busy",
                                  "other_output", "lower_ceiling", "old_record"])
async def test_a_microphone_that_is_no_judge_changes_nothing(svc, monkeypatch, case) -> None:
    """Not checked, switched off, a failed check, another microphone, none plugged in, an alarm quieter than the
    check, a capture that gives nothing, the check running, a check made on another output or with a higher ceiling
    on the volume: the ring is exactly what it is without a microphone."""
    a, ctx = svc
    li = fit_mic(a, ctx, monkeypatch, checked=case != "unchecked")
    g = fit_piezo(a)
    kw = {}
    if case == "disabled":
        monkeypatch.setattr(ctx.config.alarm_defaults.listen, "enabled", False)
    elif case == "failed_check":
        li._save({**li.record(), "ok": False})
    elif case == "other_card":
        li._save({**li.record(), "card": "Webcam|C920"})
    elif case == "no_card":
        li._cards = lambda: []
    elif case == "quiet_alarm":
        kw["volume"] = 20  # the check was at 30
    elif case == "busy":
        li.busy = True
    elif case == "other_output":
        li._save({**li.record(), "sink": "alsa_output.usb-dongle"})
    elif case == "lower_ceiling":
        monkeypatch.setattr(ctx.config.audio, "output_ceiling_percent", ctx.config.audio.output_ceiling_percent - 20)
    elif case == "old_record":
        li._save({k: v for k, v in li.record().items() if k not in ("sink", "ceiling")})
    r = await ring(a, **kw)
    await _until(lambda: r.audible is True)
    FakeCapture.level = None if case == "no_samples" else -90.0  # it hears nothing at all
    await steps(r, 1000.0, 300)
    assert r.tier == "source" and r.active and r.fallback_reason is None and not _events(ctx, "ring_fallback")
    assert r.piezo_reason is None and not g.beeping and not _events(ctx, "ring_piezo")
    if case not in ("no_samples",):
        assert FakeCapture.made == 0 and not li._owners  # and the microphone was not even opened
    await r.stop()


async def test_a_check_on_this_output_with_this_ceiling_holds(svc, monkeypatch) -> None:
    a, ctx = svc
    li = fit_mic(a, ctx, monkeypatch)
    ceiling = ctx.config.audio.output_ceiling_percent
    assert li.trusted() and not li.status()["other_output"]
    monkeypatch.setattr(ctx.config.audio, "output_ceiling_percent", ceiling - 20)
    assert not li.trusted() and li.status()["other_output"]  # quieter than it was checked at
    monkeypatch.setattr(ctx.config.audio, "output_ceiling_percent", min(100, ceiling + 5))
    assert li.trusted()  # louder than it was checked at: it heard the quieter one


async def test_only_what_the_software_calls_audible_is_judged(svc, monkeypatch) -> None:
    a, ctx = svc
    audio: AudioService = ctx.svc(AudioService)
    fit_mic(a, ctx, monkeypatch)
    r = await ring(a)
    await _until(lambda: r.audible is True)
    FakeCapture.level = -58.0
    t = 1000.0
    # the start of a ramp, a volume turned down by hand, a mute: too quiet to expect the microphone to hear
    await audio.set_volume(10, persist=False, overlay=False)
    t = await steps(r, t, 60)
    assert r.tier == "source"
    await audio.set_volume(60, persist=False, overlay=False)
    audio.muted = True
    t = await steps(r, t, 60)
    assert r.tier == "source"
    audio.muted = False
    # not (yet) audible by the software's own account: the ladder's business, not the microphone's
    r.audible = None
    t = await steps(r, t, 60)
    assert r.tier == "source"
    r.audible = True
    await steps(r, t, ctx.config.alarm_defaults.listen.after_s + 2)
    assert r.tier == "buzzer"
    await r.stop()


async def test_a_microphone_unplugged_in_the_ring_changes_nothing(svc, monkeypatch) -> None:
    a, ctx = svc
    li = fit_mic(a, ctx, monkeypatch)
    r = await ring(a)
    await _until(lambda: r.audible is True)
    t = await steps(r, 1000.0, 3)
    assert li._cap is not None
    li._cap.alive = False  # arecord ended, and the card is gone from the list
    li._cards = lambda: []
    FakeCapture.level = -90.0
    await steps(r, t, 300)
    assert r.tier == "source" and r.active and not _events(ctx, "ring_fallback")
    assert not li._owners and li._cap is None  # nothing is left open
    await r.stop()


async def test_a_capture_that_ends_is_started_again_and_judges_nothing_meanwhile(svc, monkeypatch) -> None:
    """The card is still there but arecord ended (the card busy, a USB hiccup): no judging without samples, and a new
    capture at most every RESTART_S."""
    from dawn_core.alarms import listener as ls

    a, ctx = svc
    li = fit_mic(a, ctx, monkeypatch)
    clock = [5000.0]
    # the listener's clock alone (time.monotonic itself is the event loop's too)
    monkeypatch.setattr(ls, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    li.ambient_db = None
    r = await ring(a)
    await _until(lambda: r.audible is True)
    t = await steps(r, 1000.0, 3)
    first = li._cap
    assert first is not None and FakeCapture.made == 1
    first.alive, first.problem = False, "arecord: pcm_read:2221: read error: Device or resource busy"
    FakeCapture.level = -90.0
    # the capture was started at 5000: a new one is not due before 5000 + RESTART_S
    for i in range(int(ls.RESTART_S) - 2):
        clock[0] += 1
        await r._guard_step(t + i + 1)
    assert FakeCapture.made == 1 and li._cap is None  # the ended one was let go of, nothing new opened yet
    assert "Device or resource busy" in (li.problem or "") and r.tier == "source"
    clock[0] += 5
    await r._guard_step(t + 50)
    assert FakeCapture.made == 2 and li._cap is not None and li._cap is not first and li._cap.alive  # a new capture
    assert li.problem is None
    assert r.tier == "source" and not _events(ctx, "ring_fallback")
    await r.stop()


async def test_a_microphone_that_does_not_hear_the_backup_tone_either_is_no_longer_believed(svc, monkeypatch) -> None:
    a, ctx = svc
    g = fit_piezo(a)
    li = fit_mic(a, ctx, monkeypatch)
    after = ctx.config.alarm_defaults.listen.after_s
    r = await ring(a)
    await _until(lambda: r.audible is True)
    FakeCapture.level = -58.0  # fallen behind the bed: it hears nothing, whatever sounds
    t = await steps(r, 1000.0, after + 2)
    assert r.tier == "source" and g.beeping  # the GPIO buzzer first
    t = await steps(r, t, after + 2)
    assert r.tier == "buzzer"
    await r.settled()
    await _until(lambda: a.buzzer.active and g.beeping)
    t = await steps(r, t, after + 3)
    assert not li.trusted() and li.record()["ok"] is False and "did not hear that either" in li.record()["note"]
    assert ctx.db.get(KEY)["ok"] is False  # kept across a restart
    assert len(_events(ctx, "listen_distrust")) == 1
    assert r.tier == "buzzer" and r.active and g.beeping  # the ring itself carries on, as loud as it was
    await steps(r, t, 5)
    assert not li._owners  # and it is no longer listened to
    await r.stop()
    # the next alarm is not judged by it
    FakeCapture.made = 0
    r = await ring(a)
    await _until(lambda: r.audible is True)
    await steps(r, 5000.0, 200)
    assert r.tier == "source" and FakeCapture.made == 0
    await r.stop()


async def test_the_microphone_is_closed_during_a_snooze(svc, monkeypatch) -> None:
    a, ctx = svc
    li = fit_mic(a, ctx, monkeypatch)
    r = await ring(a)
    await _until(lambda: r.audible is True)
    t = await steps(r, 1000.0, 3)
    assert li._owners == {"ring"} and li._cap is not None
    assert await r.snooze()
    await r._guard_step(t + 1)
    assert not li._owners and li._cap is None
    await r.wake_now("test")
    await r.settled()
    await _until(lambda: r.audible is True)
    await steps(r, t + 600, 3)
    assert li._owners == {"ring"}
    await r.stop()
    assert not li._owners


async def test_the_room_measured_before_the_alarm_is_what_the_ring_is_compared_with(svc, monkeypatch) -> None:
    """A fan running through the night: the check's quiet room (-60) would call its hum (-42) "heard". The room as
    it was a minute before the alarm is the measure, so a dead speaker is still found."""
    a, ctx = svc
    li = fit_mic(a, ctx, monkeypatch)
    FakeCapture.level = -42.0
    li.ambient_db, li._ambient_at = -42.0, time.monotonic()
    r = await ring(a)
    await _until(lambda: r.audible is True)
    await steps(r, 1000.0, ctx.config.alarm_defaults.listen.after_s + 2)
    assert r.tier == "buzzer"
    await r.stop()
