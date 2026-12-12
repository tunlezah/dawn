"""The backup tone: the last rung of an alarm's ladder (its source, then the chime, then this).

It needs neither mpv nor the alarm's source. The beeps are generated here (no file to lose) and played by the
first program that works: pw-play (PipeWire), paplay (PipeWire's PulseAudio side), aplay on ALSA's default
device, and then aplay straight on each sound card, which only succeeds when PipeWire is not holding the card,
that is when PipeWire is what broke. An optional GPIO buzzer (`alarm_defaults.buzzer.gpio_pin`) beeps with it,
independent of the whole audio stack. In the simulator nothing is played: the hub's "Audio flowing" toggle says
whether the tone is heard, so the face's own beep can be tried on a laptop.

The GPIO buzzer is the one sound here that needs no speaker, so it is looked after apart from the tone: its pin is
taken when dawn-core starts (a pin that cannot be used shows under Diagnostics then, not at the first alarm that
needs it), it can be tried from Diagnostics, a ring keeps trying to start it, and a ring can have it join in while
its own sound carries on (alarms/ringing.py: the pinned output missing, nobody answering).
"""

from __future__ import annotations

import array
import asyncio
import io
import logging
import math
import re
import shutil
import sys
import tempfile
import time
import wave
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from ..audio.sources import AudioSource
from ..context import DawnContext
from ..state.ui import NowPlaying

log = logging.getLogger("dawn.buzzer")

RATE = 48_000
TONE_HZ = 2_000.0
BEEP_S, GAP_S, BEEPS, PAUSE_S = 0.12, 0.08, 4, 0.52  # one cycle: four beeps, then a pause (1.32 s)
CYCLES = 4  # per file; the player is simply started again for the next one
FILE_S = CYCLES * (BEEPS * (BEEP_S + GAP_S) + PAUSE_S)  # 5.28 s of sound per file
PLAY_MAX_S = FILE_S + 10.0  # a player still running this long after it should have finished is hung (PipeWire wedged)
AVOID_HUNG_S = 120.0  # a player that hung is tried after the others for this long
SIM_CLIENT = "dawn-backup-tone"


def beep_wav(rate: int = RATE, cycles: int = CYCLES) -> bytes:
    """`cycles` times four 120 ms beeps 80 ms apart and 520 ms of quiet, as 16-bit mono WAV. A 2 kHz tone with some
    third harmonic: far above the speaker's 110 Hz high-pass, hard to sleep through, and nothing like the chimes."""
    frames = array.array("h")
    n = int(BEEP_S * rate)
    edge = int(0.005 * rate)  # 5 ms ramps: no clicks
    beep = array.array("h")
    for i in range(n):
        t = i / rate
        env = min(1.0, i / edge, (n - 1 - i) / edge)
        v = (math.sin(2 * math.pi * TONE_HZ * t) + 0.3 * math.sin(6 * math.pi * TONE_HZ * t)) / 1.3
        beep.append(int(0.55 * 32767 * env * v))
    gap = array.array("h", [0]) * int(GAP_S * rate)
    pause = array.array("h", [0]) * int(PAUSE_S * rate)
    for _ in range(cycles):
        for _ in range(BEEPS):
            frames.extend(beep)
            frames.extend(gap)
        frames.extend(pause)
    if sys.byteorder == "big":
        frames.byteswap()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames.tobytes())
    return buf.getvalue()


def alsa_cards(text: str | None = None) -> list[str]:
    """ALSA card ids from /proc/asound/cards: the I2S amp and USB first, HDMI last (a TV without speakers is a
    poor last resort)."""
    if text is None:
        try:
            text = Path("/proc/asound/cards").read_text()
        except OSError:
            return []
    # a card's own line only, laid out as the kernel prints it (` 2 [sndrpihifiberry]: HifiberryDac - ...`), with an
    # id of the characters ALSA gives one: the names on it and under it are what a USB device says about itself, and
    # the id goes onto aplay's command line
    cards = re.findall(r"^[ \d]\d \[(?=.{15}\])([A-Za-z0-9_-]{1,15}) *\]: (.*)$", text, re.M)

    def rank(card: tuple[str, str]) -> int:
        blob = " ".join(card).lower()
        return 2 if "hdmi" in blob else 0 if "hifiberry" in blob or "usb" in blob else 1

    return [cid for cid, _ in sorted(cards, key=rank)]


def player_commands(wav: str, which: Callable[[str], str | None] = shutil.which, cards: list[str] | None = None) -> list[list[str]]:
    """Every way there is here to play `wav`, most likely to work first."""
    cmds: list[list[str]] = []
    if which("pw-play"):
        cmds.append(["pw-play", wav])
    if which("paplay"):
        cmds.append(["paplay", wav])
    if which("aplay"):
        cmds.append(["aplay", "-q", wav])
        for card in alsa_cards() if cards is None else cards:
            cmds.append(["aplay", "-q", "-D", f"plughw:CARD={card},DEV=0", wav])
    return cmds


# Pins of the reference build that something outside dawn-core's own settings uses (the settings' own pins, the
# encoder's and the big button's, are refused as duplicates when the configuration is read). A buzzer set to one of
# these is driven over what is there: on GPIO25 that switches the amplifier off.
_I2C = "the I2C bus (light sensor, real-time clock)"
_I2S = "the I2S amplifier's audio"
PIN_ALSO: dict[int, str] = {2: _I2C, 3: _I2C, 18: _I2S, 19: _I2S, 20: _I2S, 21: _I2S, 25: "the line that keeps the I2S amplifier switched on"}


def pin_also(pin: int | None) -> str | None:
    """What else the reference build has on a pin (None: nothing known)."""
    return PIN_ALSO.get(pin) if pin is not None else None


class GpioBuzzer:
    """An active piezo buzzer on a GPIO pin, beeping the same pattern as the tone."""

    def __init__(self) -> None:
        self._dev: Any = None
        self._pin: tuple[int, bool] | None = None
        self._task: asyncio.Task[None] | None = None
        self.problem: str | None = None  # why the pin cannot be used (None: it is held, or was never asked for)

    def claim(self, pin: int, active_high: bool) -> bool:
        """Take the pin as an output at its quiet level. True when it is held (it stays held until close())."""
        try:
            if self._dev is None or self._pin != (pin, active_high):
                self.close()
                from gpiozero import Buzzer as _Buzzer  # type: ignore

                self._dev = _Buzzer(pin, active_high=active_high, initial_value=False)
                self._pin = (pin, active_high)
        except Exception as e:  # noqa: BLE001
            msg = f"{type(e).__name__}: {e}"
            if msg != self.problem:
                log.error("GPIO buzzer on GPIO%s unavailable: %s", pin, e)
            self.problem = msg
            self._dev = None
            self._pin = None
            return False
        self.problem = None
        return True

    @property
    def claimed(self) -> bool:
        return self._dev is not None

    @property
    def held(self) -> tuple[int, bool] | None:
        """The pin and polarity it is held with (None: not held)."""
        return self._pin if self._dev is not None else None

    def start(self, pin: int, active_high: bool) -> bool:
        """Beep the pattern until stop(). True when it is beeping (a pin that could not be taken is tried again by
        whoever calls this again)."""
        if self._task and not self._task.done():
            return True
        if not self.claim(pin, active_high):
            return False
        self._task = asyncio.create_task(self._pattern(), name="gpio-buzzer")
        return True

    async def _pattern(self) -> None:
        dev = self._dev
        try:
            while True:
                for _ in range(BEEPS):
                    dev.on()
                    await asyncio.sleep(BEEP_S)
                    dev.off()
                    await asyncio.sleep(GAP_S)
                await asyncio.sleep(PAUSE_S)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            # the pin was lost under it: let go of it, so the next start takes it afresh
            self.problem = f"{type(e).__name__}: {e}"
            log.error("GPIO buzzer stopped: %s", self.problem)
            with suppress(Exception):
                dev.off()
            if self._dev is dev:
                self._drop()
        finally:
            with suppress(Exception):
                dev.off()

    @property
    def beeping(self) -> bool:
        return self._task is not None and not self._task.done()

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None
        if self._dev is not None:
            with suppress(Exception):
                self._dev.off()

    def _drop(self) -> None:
        if self._dev is not None:
            with suppress(Exception):
                self._dev.close()
        self._dev = None
        self._pin = None

    def close(self) -> None:
        self.stop()
        self._drop()


class Buzzer:
    """Plays the backup tone until stopped, moving on to the next player whenever one fails."""

    def __init__(self, ctx: DawnContext):
        self.ctx = ctx
        self.gpio = GpioBuzzer()
        self.piezo_wanted = False  # a ring wants the GPIO buzzer beeping (the tone's own start, or a join)
        self.sounding = False  # a player is playing the tone right now, as far as can be told
        self.player: str | None = None  # the command doing it
        self.problem: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._good: list[str] | None = None  # the command that worked last time
        self._hung: dict[str, float] = {}  # command -> monotonic time until which it goes last
        self._wav: Path | None = None
        self._logged: str | None = None

    @property
    def active(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.active:
            return
        self._task = asyncio.create_task(self._run(), name="backup-tone")
        self.piezo_on()

    async def stop(self) -> None:
        self.piezo_wanted = False
        task, self._task = self._task, None
        if task and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self._kill()
        self.gpio.stop()
        self.sounding = False
        self._settle_piezo()

    # ---- the GPIO buzzer ---------------------------------------------------
    def _settle_piezo(self) -> None:
        """The pin or its polarity was changed while it beeped (it was left alone then): take it as it is set now.
        Held with the old polarity, "off" would be the level that sounds."""
        with suppress(Exception):
            if self.gpio.held is not None and not self.gpio.beeping and self.gpio.held != self.piezo_pin():
                self.piezo_claim()

    def piezo_pin(self) -> tuple[int, bool] | None:
        """The GPIO buzzer's pin and polarity; None when none is set, and in the simulator."""
        b = self.ctx.config.alarm_defaults.buzzer
        return None if b.gpio_pin is None or self.ctx.sim else (b.gpio_pin, b.gpio_active_high)

    def piezo_claim(self) -> bool:
        """Take the pin now (dawn-core starting, the setting changed), so that a pin that cannot be used is known
        before an alarm needs it. A buzzer that is beeping is left alone."""
        pin = self.piezo_pin()
        if pin is None:
            self.gpio.close()
            self.gpio.problem = None
            return False
        return True if self.gpio.beeping else self.gpio.claim(*pin)

    def piezo_off(self) -> None:
        """The GPIO buzzer quiet at once (a snooze, the stop): the tone, if it plays, ends with stop()."""
        self.piezo_wanted = False
        self.gpio.stop()
        self._settle_piezo()

    def piezo_on(self) -> bool:
        """The GPIO buzzer beeps, with or without the tone, until stop(). True when it is beeping; False when there
        is none or its pin cannot be taken (a ring asks again every few seconds)."""
        pin = self.piezo_pin()
        if pin is None:
            return False
        self.piezo_wanted = True
        return self.gpio.start(*pin)

    async def piezo_test(self, seconds: float = BEEPS * (BEEP_S + GAP_S) + 0.6) -> tuple[bool, str]:
        """One round of beeps, for Diagnostics. Never takes the buzzer away from a ring that started meanwhile."""
        b = self.ctx.config.alarm_defaults.buzzer
        pin = self.piezo_pin()
        if pin is None:
            return False, ("The simulator has no GPIO buzzer." if b.gpio_pin is not None
                           else "No GPIO buzzer is set: put its pin in alarm_defaults.buzzer.gpio_pin (26 for header pin 37).")
        if self.gpio.beeping:
            return False, "The buzzer is sounding already."
        if not self.gpio.start(*pin):
            return False, f"GPIO{pin[0]} cannot be used: {self.gpio.problem}."
        try:
            await asyncio.sleep(seconds)
        finally:
            if not self.piezo_wanted:
                self.gpio.stop()
                self._settle_piezo()
        return True, f"Beeped on GPIO{pin[0]} ({'active high' if pin[1] else 'active low'}). No beeps heard: check the wiring and alarm_defaults.buzzer.gpio_active_high."

    def close(self) -> None:
        self._kill()
        self.gpio.close()

    # ---- playing -----------------------------------------------------------
    def wav_path(self) -> Path:
        if self._wav and self._wav.exists():
            return self._wav
        data = beep_wav()
        for d in (self.ctx.runtime_dir, Path(tempfile.gettempdir())):
            try:
                p = d / "dawn-backup-tone.wav"
                p.write_bytes(data)
                self._wav = p
                return p
            except OSError:
                continue
        raise RuntimeError("nowhere to write the backup tone")

    async def _run(self) -> None:
        while True:
            try:
                await (self._run_sim() if self.ctx.sim else self._cycle())
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("backup tone loop failed; starting it again")
                self.sounding = False
                await asyncio.sleep(1.0)

    async def _cycle(self) -> None:
        while True:
            try:
                cmds = player_commands(str(self.wav_path()))
                problem = None if cmds else "none of pw-play, paplay or aplay is installed"
            except Exception as e:  # noqa: BLE001
                cmds, problem = [], f"backup tone file: {e}"
            if self._good in cmds:
                cmds.remove(self._good)  # type: ignore[arg-type]
                cmds.insert(0, self._good)  # type: ignore[arg-type]
            now = time.monotonic()
            self._hung = {k: t for k, t in self._hung.items() if t > now}
            cmds.sort(key=lambda c: " ".join(c) in self._hung)  # the ones that hung lately go last (a stable sort)
            played = False
            for cmd in cmds:
                if await self._play(cmd):
                    self._good, played = cmd, True
                    break
            if played:
                continue
            self.sounding = False
            self.problem = problem or f"no program could play the backup tone (last: {self.problem})"
            if self._logged != self.problem:
                self._logged = self.problem
                log.error("backup tone: %s", self.problem)
            await asyncio.sleep(3)

    async def _play(self, cmd: list[str]) -> bool:
        """Play the file once with `cmd`: True when it played it through."""
        t0 = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        except OSError as e:
            self.problem = f"{cmd[0]}: {e}"
            return False
        self._proc = proc
        out = asyncio.ensure_future(proc.communicate())
        try:
            done, _ = await asyncio.wait({out}, timeout=0.4)
            if not done:
                self.sounding = True  # still going: it is playing
                name = " ".join(cmd[:-1])
                if self.player != name:
                    self.player = name
                    log.warning("backup tone playing with %s", name)
            try:
                _, err = await asyncio.wait_for(out, PLAY_MAX_S)
            except TimeoutError:
                # the file is 5 s long: a player still at it is stuck in a PipeWire that answers nothing, and would
                # otherwise count as sounding for ever; the next player (aplay straight on the card) gets its turn
                hung, err = True, b""
            else:
                hung = False
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
            if not out.done():
                out.cancel()
            self._proc = None
        if hung:
            self.sounding = False
            self._hung[" ".join(cmd)] = time.monotonic() + AVOID_HUNG_S
            if self._good == cmd:
                self._good = None
            self.problem = f"{cmd[0]} hung for {PLAY_MAX_S:.0f} s"
            log.error("backup tone: %s; trying the next player", self.problem)
            return False
        if proc.returncode == 0 and time.monotonic() - t0 >= 1.0:
            self.problem = None
            return True  # `sounding` stays set: the next file follows at once
        self.sounding = False
        msg = (err or b"").decode(errors="ignore").strip().splitlines()
        self.problem = f"{cmd[0]} failed: {msg[0] if msg else f'exit {proc.returncode}'}"
        return False

    def _kill(self) -> None:
        p = self._proc
        if p is not None and p.returncode is None:
            with suppress(ProcessLookupError):
                p.kill()
        self._proc = None

    async def _run_sim(self) -> None:
        from ..audio.service import AudioService

        self.player = "sim"
        log.warning("sim: the backup tone is beeping")
        backend = self.ctx.svc(AudioService).backend
        while True:
            self.sounding = await backend.stream_running(SIM_CLIENT) is not False
            await asyncio.sleep(1.0)


class BuzzerSource(AudioSource):
    """The backup tone as an arbiter source at the alarm level, so everything below it stays paused while it sounds."""

    kind = "buzzer"  # type: ignore[assignment]
    label = "Backup tone"
    ref = "buzzer:"

    def __init__(self, buzzer: Buzzer):
        super().__init__()
        self.buzzer = buzzer
        self._on = False

    async def start(self) -> None:
        self._on = True
        await self.buzzer.start()

    async def stop(self) -> None:
        self._on = False
        await self.buzzer.stop()

    async def pause(self) -> None:
        self._on = False
        await self.buzzer.stop()

    async def resume(self) -> None:
        self._on = True
        await self.buzzer.start()

    @property
    def playing(self) -> bool:
        return self._on and self.buzzer.active

    @property
    def flowing(self) -> bool:
        return self.playing and self.buzzer.sounding

    def now_playing(self) -> NowPlaying:
        return NowPlaying(source="buzzer", title=self.label, station="Alarm")
