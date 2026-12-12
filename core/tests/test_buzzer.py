"""The backup tone: generated beeps, the order players are tried in, moving on when one fails, the GPIO buzzer."""

from __future__ import annotations

import asyncio
import io
import wave
from types import SimpleNamespace

import pytest

from dawn_core.alarms import buzzer as bz
from dawn_core.config.schema import DawnConfig

CARDS = """ 0 [vc4hdmi0       ]: vc4-hdmi - vc4-hdmi-0
                      vc4-hdmi-0
 1 [Headphones     ]: bcm2835_headpho - bcm2835 Headphones
                      bcm2835 Headphones
 2 [sndrpihifiberry]: HifiberryDac - snd_rpi_hifiberry_dac
                      snd_rpi_hifiberry_dac
"""


def test_beep_wav_is_a_short_mono_pattern() -> None:
    data = bz.beep_wav()
    with wave.open(io.BytesIO(data)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, bz.RATE)
        seconds = w.getnframes() / w.getframerate()
        frames = w.readframes(w.getnframes())
    assert seconds == pytest.approx(bz.CYCLES * (bz.BEEPS * (bz.BEEP_S + bz.GAP_S) + bz.PAUSE_S), abs=0.01)
    peak = max(abs(int.from_bytes(frames[i:i + 2], "little", signed=True)) for i in range(0, 40_000, 2))
    assert 10_000 < peak < 32_767  # loud, but not clipping into the filter chain


def test_cards_put_the_amp_first_and_hdmi_last() -> None:
    assert bz.alsa_cards(CARDS) == ["sndrpihifiberry", "Headphones", "vc4hdmi0"]
    assert bz.alsa_cards("") == []
    # the indented line under a card is what the device says about itself, and an id goes onto aplay's command line:
    # neither a line a USB device wrote nor an id with anything but ALSA's own characters makes a card
    hostile = (" 1 [Device         ]: USB-Audio - USB PnP Sound Device\n"
               "                      3 [x,DEV=0;reboot ]: USB-Audio - not a card at usb-0000:01:00.0-1.3\n"
               " 4 [a,b            ]: USB-Audio - Odd Id\n"
               " 5 [Mic-2          ]: USB-Audio - Second\n")
    assert bz.alsa_cards(hostile) == ["Device", "Mic-2"]
    assert bz.alsa_cards("2 [Device ]: USB-Audio - a second half of a name with a line break in it\n"
                         "12 [Twelve         ]: USB-Audio - Card Twelve\n") == ["Twelve"]
    assert bz.pin_also(25) and bz.pin_also(18) and bz.pin_also(2) and bz.pin_also(26) is None and bz.pin_also(None) is None


def test_player_commands_try_pipewire_then_alsa_then_each_card() -> None:
    have = {"pw-play", "aplay"}
    cmds = bz.player_commands("/run/t.wav", which=lambda n: f"/usr/bin/{n}" if n in have else None, cards=["sndrpihifiberry", "vc4hdmi0"])
    assert cmds == [
        ["pw-play", "/run/t.wav"],
        ["aplay", "-q", "/run/t.wav"],
        ["aplay", "-q", "-D", "plughw:CARD=sndrpihifiberry,DEV=0", "/run/t.wav"],
        ["aplay", "-q", "-D", "plughw:CARD=vc4hdmi0,DEV=0", "/run/t.wav"],
    ]
    assert bz.player_commands("/run/t.wav", which=lambda n: None, cards=[]) == []


def _ctx(tmp_path, sim: bool = False):
    return SimpleNamespace(config=DawnConfig(), sim=sim, runtime_dir=tmp_path)


async def test_buzzer_moves_on_from_a_failing_player_and_keeps_the_good_one(tmp_path, monkeypatch) -> None:
    # "false" fails at once (PipeWire down); the sh line plays the "file" for 1.2 s and succeeds
    good = ["sh", "-c", "sleep 1.2", "player"]
    monkeypatch.setattr(bz, "player_commands", lambda wav, **kw: [["false", wav], [*good[:-1], wav]])
    b = bz.Buzzer(_ctx(tmp_path))  # type: ignore[arg-type]
    await b.start()
    for _ in range(100):
        if b.sounding:
            break
        await asyncio.sleep(0.05)
    assert b.sounding and b.player and b.player.startswith("sh")
    assert (tmp_path / "dawn-backup-tone.wav").exists()
    await asyncio.sleep(1.5)  # the first round played through: the good player goes first now
    assert b._good and b._good[0] == "sh"
    await b.stop()
    assert not b.active and not b.sounding and b._proc is None


async def test_buzzer_with_no_working_player_says_so_and_keeps_trying(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(bz, "player_commands", lambda wav, **kw: [["false", wav]])
    b = bz.Buzzer(_ctx(tmp_path))  # type: ignore[arg-type]
    await b.start()
    await asyncio.sleep(0.5)
    assert b.active and not b.sounding and "no program could play" in (b.problem or "")
    await b.stop()


async def test_buzzer_without_any_player_program(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(bz, "player_commands", lambda wav, **kw: [])
    b = bz.Buzzer(_ctx(tmp_path))  # type: ignore[arg-type]
    await b.start()
    await asyncio.sleep(0.2)
    assert "none of pw-play" in (b.problem or "")
    await b.stop()


async def test_gpio_buzzer_beeps_the_pattern_and_goes_quiet() -> None:
    from gpiozero import Device
    from gpiozero.pins.mock import MockFactory

    Device.pin_factory = MockFactory()
    try:
        g = bz.GpioBuzzer()
        g.start(26, True)
        pin = Device.pin_factory.pin(26)
        seen = set()
        for _ in range(30):
            seen.add(pin.state)
            await asyncio.sleep(0.02)
        assert seen == {0, 1} and g.beeping  # on and off: beeping
        g.stop()
        await asyncio.sleep(0.05)
        assert pin.state == 0 and not g.beeping
        g.close()
    finally:
        Device.pin_factory.reset()
        Device.pin_factory = None


def test_buzzer_pin_counts_towards_the_unique_pins() -> None:
    with pytest.raises(ValueError, match="unique"):  # the encoder switch, when an encoder is fitted
        DawnConfig.model_validate({"inputs": {"encoder": {"enabled": True}}, "alarm_defaults": {"buzzer": {"gpio_pin": 22}}})
    # with no encoder (the default) its pins are free
    assert DawnConfig.model_validate({"alarm_defaults": {"buzzer": {"gpio_pin": 22}}}).alarm_defaults.buzzer.gpio_pin == 22
    assert DawnConfig.model_validate({"alarm_defaults": {"buzzer": {"gpio_pin": 26}}}).alarm_defaults.buzzer.gpio_pin == 26


# ---- the GPIO buzzer on its own: taken at start, tried from Diagnostics, tried again when it fails -----------------
@pytest.fixture()
def mock_pins():
    from gpiozero import Device
    from gpiozero.pins.mock import MockFactory

    Device.pin_factory = MockFactory()
    try:
        yield Device.pin_factory
    finally:
        Device.pin_factory.reset()
        Device.pin_factory = None


def _piezo_ctx(tmp_path, pin: int | None = 26, active_high: bool = True, sim: bool = False):
    cfg = DawnConfig.model_validate({"alarm_defaults": {"buzzer": {"gpio_pin": pin, "gpio_active_high": active_high}}})
    return SimpleNamespace(config=cfg, sim=sim, runtime_dir=tmp_path)


async def test_gpio_pin_is_taken_at_its_quiet_level_without_beeping(mock_pins) -> None:
    g = bz.GpioBuzzer()
    assert not g.claimed and g.problem is None
    assert g.claim(26, True) and g.claimed and not g.beeping
    assert mock_pins.pin(26).state == 0
    g.close()
    assert not g.claimed
    low = bz.GpioBuzzer()  # a module that sounds when the pin is low rests high
    assert low.claim(26, False) and mock_pins.pin(26).state == 1
    low.close()


async def test_gpio_pin_that_cannot_be_taken_says_why_and_is_tried_again(mock_pins, monkeypatch) -> None:
    import gpiozero

    real, broken = gpiozero.Buzzer, {"on": True}

    def make(pin, **kw):
        if broken["on"]:
            raise RuntimeError("GPIO busy")
        return real(pin, **kw)

    monkeypatch.setattr(gpiozero, "Buzzer", make)
    g = bz.GpioBuzzer()
    assert not g.start(26, True) and not g.beeping and not g.claimed
    assert g.problem == "RuntimeError: GPIO busy"
    assert not g.start(26, True)  # asked again: still not
    broken["on"] = False
    assert g.start(26, True) and g.beeping and g.problem is None  # and now it beeps
    g.close()


async def test_gpio_pin_lost_while_beeping_is_let_go_and_taken_afresh(mock_pins) -> None:
    g = bz.GpioBuzzer()
    assert g.claim(26, True)

    class Lost:
        def on(self):
            raise OSError("bad handle")

        def off(self):
            raise OSError("bad handle")

        def close(self):
            pass

    real = g._dev
    g._dev = Lost()
    assert g.start(26, True)  # the pin is "held": the pattern starts and finds out
    await asyncio.sleep(0.05)
    assert not g.beeping and not g.claimed and "bad handle" in (g.problem or "")
    real.close()
    assert g.start(26, True) and g.beeping  # the next start takes the pin again
    await asyncio.sleep(0.05)
    g.close()


async def test_piezo_joins_without_the_tone_and_stops_with_it(tmp_path, mock_pins) -> None:
    b = bz.Buzzer(_piezo_ctx(tmp_path))  # type: ignore[arg-type]
    assert b.piezo_pin() == (26, True)
    assert b.piezo_claim() and b.gpio.claimed and not b.gpio.beeping
    assert b.piezo_on() and b.gpio.beeping and b.piezo_wanted and not b.active  # it beeps; the tone does not play
    await b.stop()
    assert not b.gpio.beeping and not b.piezo_wanted and b.gpio.claimed  # quiet, the pin still held
    b.close()
    assert not b.gpio.claimed


async def test_piezo_is_nothing_without_a_pin_and_in_the_simulator(tmp_path, mock_pins) -> None:
    none = bz.Buzzer(_piezo_ctx(tmp_path, pin=None))  # type: ignore[arg-type]
    assert none.piezo_pin() is None and not none.piezo_claim() and not none.piezo_on() and not none.gpio.claimed
    ok, msg = await none.piezo_test()
    assert not ok and "alarm_defaults.buzzer.gpio_pin" in msg
    sim = bz.Buzzer(_piezo_ctx(tmp_path, sim=True))  # type: ignore[arg-type]
    assert sim.piezo_pin() is None and not sim.piezo_on() and not sim.gpio.claimed
    ok, msg = await sim.piezo_test()
    assert not ok and "simulator" in msg


async def test_piezo_setting_removed_lets_go_of_the_pin(tmp_path, mock_pins) -> None:
    ctx = _piezo_ctx(tmp_path)
    b = bz.Buzzer(ctx)  # type: ignore[arg-type]
    assert b.piezo_claim() and b.gpio.claimed
    ctx.config = DawnConfig()
    assert not b.piezo_claim() and not b.gpio.claimed and b.gpio.problem is None


async def test_piezo_test_beeps_once_and_leaves_a_ring_its_buzzer(tmp_path, mock_pins) -> None:
    b = bz.Buzzer(_piezo_ctx(tmp_path))  # type: ignore[arg-type]
    pin = mock_pins.pin(26)
    seen: set[int] = set()

    async def watch() -> None:
        while True:
            seen.add(pin.state)
            await asyncio.sleep(0.01)

    w = asyncio.create_task(watch())
    ok, msg = await b.piezo_test(0.4)
    assert ok and "GPIO26" in msg and seen == {0, 1}
    assert not b.gpio.beeping and pin.state == 0  # quiet again
    # a ring that takes the buzzer during the test keeps it
    t = asyncio.create_task(b.piezo_test(0.3))
    await asyncio.sleep(0.1)
    assert b.piezo_on()
    assert (await t)[0] and b.gpio.beeping
    ok, msg = await b.piezo_test(0.1)
    assert not ok and "already" in msg
    await b.stop()
    w.cancel()
    b.close()


async def test_piezo_test_says_when_the_pin_cannot_be_used(tmp_path, mock_pins, monkeypatch) -> None:
    import gpiozero

    def make(pin, **kw):
        raise RuntimeError("no GPIO here")

    monkeypatch.setattr(gpiozero, "Buzzer", make)
    b = bz.Buzzer(_piezo_ctx(tmp_path))  # type: ignore[arg-type]
    assert not b.piezo_claim() and "no GPIO here" in (b.gpio.problem or "")
    ok, msg = await b.piezo_test(0.1)
    assert not ok and "GPIO26 cannot be used" in msg and "no GPIO here" in msg


def test_unanswered_minutes_default_to_never() -> None:
    assert DawnConfig().alarm_defaults.buzzer.unanswered_after_minutes == 0
    with pytest.raises(ValueError):
        DawnConfig.model_validate({"alarm_defaults": {"buzzer": {"unanswered_after_minutes": 61}}})


# ---- settings changed while it beeps, and the service's own part (start-up, settings) --------------------------------
async def test_polarity_changed_while_it_beeps_is_taken_up_when_the_beeping_ends(tmp_path, mock_pins) -> None:
    """Setting it up: "Beep the GPIO buzzer" sounds the wrong way round, gpio_active_high is flipped while it runs.
    The claim is left alone while it beeps; when the beeps end the pin is held the new way, at ITS quiet level (held
    the old way, "off" would be the level that sounds)."""
    ctx = _piezo_ctx(tmp_path, active_high=True)
    b = bz.Buzzer(ctx)  # type: ignore[arg-type]
    t = asyncio.create_task(b.piezo_test(seconds=0.2))
    await asyncio.sleep(0.05)
    assert b.gpio.beeping and b.gpio.held == (26, True)
    ctx.config = DawnConfig.model_validate({"alarm_defaults": {"buzzer": {"gpio_pin": 26, "gpio_active_high": False}}})
    assert b.piezo_claim() and b.gpio.held == (26, True)  # left alone for now
    assert (await t)[0]
    assert not b.gpio.beeping and b.gpio.held == (26, False) and mock_pins.pin(26).state == 1  # quiet for an active-low module
    b.close()


async def test_polarity_changed_during_a_ring_is_right_from_the_press(tmp_path, mock_pins) -> None:
    """The snooze or the stop quietens the GPIO buzzer before the audio has let go (piezo_off): held the old way
    round, that "off" would be the level that sounds, for as long as the audio takes."""
    ctx = _piezo_ctx(tmp_path, active_high=False)
    b = bz.Buzzer(ctx)  # type: ignore[arg-type]
    assert b.piezo_on() and b.gpio.held == (26, False)
    ctx.config = DawnConfig.model_validate({"alarm_defaults": {"buzzer": {"gpio_pin": 26, "gpio_active_high": True}}})
    b.piezo_claim()
    b.piezo_off()
    assert not b.gpio.beeping and not b.piezo_wanted and b.gpio.held == (26, True) and mock_pins.pin(26).state == 0
    await b.stop()
    b.close()


async def test_pin_changed_or_removed_during_a_ring_is_taken_up_when_it_stops(tmp_path, mock_pins) -> None:
    ctx = _piezo_ctx(tmp_path)
    b = bz.Buzzer(ctx)  # type: ignore[arg-type]
    assert b.piezo_on() and b.gpio.held == (26, True)
    ctx.config = DawnConfig.model_validate({"alarm_defaults": {"buzzer": {"gpio_pin": 19}}})
    assert b.piezo_claim() and b.gpio.held == (26, True) and b.gpio.beeping  # a ring keeps the buzzer it has
    await b.stop()
    assert b.gpio.held == (19, True) and mock_pins.pin(19).state == 0 and not b.gpio.beeping
    assert b.piezo_on()
    ctx.config = DawnConfig()
    b.piezo_claim()
    await b.stop()
    assert b.gpio.held is None and not b.gpio.claimed
    b.close()


@pytest.fixture()
async def alarms(tmp_config, mock_pins, monkeypatch):
    from dawn_core.alarms.service import AlarmService
    from dawn_core.app import create_app
    from dawn_core.config import ConfigManager

    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        ctx = app.state.ctx
        a: AlarmService = ctx.svc(AlarmService)
        a._task.cancel()
        monkeypatch.setattr(a.buzzer, "piezo_pin", lambda: (
            None if ctx.config.alarm_defaults.buzzer.gpio_pin is None
            else (ctx.config.alarm_defaults.buzzer.gpio_pin, ctx.config.alarm_defaults.buzzer.gpio_active_high)))  # as outside the simulator
        yield a, ctx, mock_pins
        a.buzzer.close()


def _set_buzzer(ctx, monkeypatch, **buzzer):
    """Change the buzzer's settings in place; returns the configuration as it was (for on_config)."""
    old = ctx.config.model_copy(deep=True)
    for k, v in buzzer.items():
        monkeypatch.setattr(ctx.config.alarm_defaults.buzzer, k, v)
    return old


async def test_the_pin_is_taken_when_the_service_starts(alarms, monkeypatch) -> None:
    a, ctx, pins = alarms
    assert not a.buzzer.gpio.claimed  # none set: nothing taken
    a._claim_piezo()
    assert not a.buzzer.gpio.claimed and a.buzzer.gpio.problem is None
    _set_buzzer(ctx, monkeypatch, gpio_pin=26)
    await asyncio.wait_for(a._claim_piezo_at_start(), 3.0)  # the inputs are up: no waiting
    assert a.buzzer.gpio.held == (26, True) and pins.pin(26).state == 0 and not a.buzzer.gpio.beeping


async def test_the_start_does_not_fail_on_a_pin_that_cannot_be_taken(alarms, monkeypatch) -> None:
    import gpiozero

    a, ctx, pins = alarms
    _set_buzzer(ctx, monkeypatch, gpio_pin=26)
    other = gpiozero.Button(26)  # something else holds it
    await asyncio.wait_for(a._claim_piezo_at_start(), 3.0)
    assert not a.buzzer.gpio.claimed and "GPIOPinInUse" in (a.buzzer.gpio.problem or "")
    other.close()
    assert a.buzzer.piezo_on() and a.buzzer.gpio.beeping  # and an alarm that needs it takes it then
    await a.buzzer.stop()


async def test_a_changed_buzzer_setting_is_taken_in_at_once(alarms, monkeypatch) -> None:
    a, ctx, pins = alarms
    old = _set_buzzer(ctx, monkeypatch, gpio_pin=26)
    await a.on_config(old, ctx.config)
    assert a.buzzer.gpio.held == (26, True)
    old = _set_buzzer(ctx, monkeypatch, gpio_pin=19, gpio_active_high=False)
    await a.on_config(old, ctx.config)
    assert a.buzzer.gpio.held == (19, False) and pins.pin(19).state == 1
    old = _set_buzzer(ctx, monkeypatch, gpio_pin=None)
    await a.on_config(old, ctx.config)
    assert not a.buzzer.gpio.claimed and a.buzzer.gpio.problem is None


async def test_a_pin_the_inputs_are_about_to_let_go_of_is_taken_a_moment_later(alarms, monkeypatch) -> None:
    """One change of settings switches the encoder off and puts the buzzer on one of its pins. The alarms hear of it
    before the inputs do: the pin is still the encoder's then, and free a moment later."""
    import gpiozero

    a, ctx, pins = alarms
    encoder = gpiozero.Button(17)
    old = _set_buzzer(ctx, monkeypatch, gpio_pin=17)
    await a.on_config(old, ctx.config)
    assert not a.buzzer.gpio.claimed and a.buzzer.gpio.problem
    encoder.close()  # the inputs take the change in
    for _ in range(40):
        if a.buzzer.gpio.claimed:
            break
        await asyncio.sleep(0.05)
    assert a.buzzer.gpio.held == (17, True) and a.buzzer.gpio.problem is None
