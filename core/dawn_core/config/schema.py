"""The complete, validated schema for /etc/dawn/config.yaml.

Every tunable in Dawn lives here. The JSON Schema of this model is exposed at
/api/config/schema so the control UI can render an editor for any section.
Keep field descriptions short and user-facing: they are shown in the UI.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..texts import Label

AUState = Literal["ACT", "NSW", "NT", "QLD", "SA", "TAS", "VIC", "WA"]


class StrictModel(BaseModel):
    # (no NaN nor infinity: JSON has neither, and a setting with one made every answer carrying it fail; round AA)
    model_config = ConfigDict(extra="forbid", validate_assignment=True, allow_inf_nan=False)


# --------------------------------------------------------------------------- #
# Device names
# --------------------------------------------------------------------------- #
# The clock's name ends up in shairport-sync's config file (inside a quoted string, written by a root script), in
# BlueZ and in mDNS. It is free text (accents, emoji, punctuation), minus what those cannot carry: the quote and the
# backslash that end or escape that string, anything that breaks a line, and anything longer than one DNS label.
NAME_MAX = 63
_NAME_BAD_CHARS = frozenset('"\\\ufeff\ufffe\uffff')
_NAME_BAD_CATEGORIES = frozenset({"Cc", "Cs", "Zl", "Zp"})  # control characters, lone surrogates, line and paragraph separators


def _name_char_ok(c: str) -> bool:
    return c not in _NAME_BAD_CHARS and unicodedata.category(c) not in _NAME_BAD_CATEGORIES


def clean_device_name(v: str) -> str:
    """`v` with everything a name may not hold taken out (for a file or a backup; see config/loader.py tidy_names)."""
    return "".join(c for c in v if _name_char_ok(c)).strip()[:NAME_MAX].strip()


def _device_name(v: object) -> object:
    if not isinstance(v, str):
        return v  # not a string: left for pydantic to refuse
    v = v.strip()
    if not v:
        raise ValueError("a name cannot be empty")
    if len(v) > NAME_MAX:
        raise ValueError(f"a name is at most {NAME_MAX} characters")
    if not all(_name_char_ok(c) for c in v):
        raise ValueError('a name cannot contain ", \\ or control characters')
    return v


def _optional_device_name(v: object) -> object:
    if isinstance(v, str) and not v.strip():
        return None  # an empty name has always meant "use general.name"
    return _device_name(v)


# --------------------------------------------------------------------------- #
# General
# --------------------------------------------------------------------------- #
class GeneralConfig(StrictModel):
    name: str = Field("Dawn", description="Device name, used for AirPlay, Bluetooth and mDNS.")
    timezone: str = Field("Australia/Sydney", description="IANA time zone, e.g. Australia/Melbourne.")
    hostname: str = Field("dawn", description="Linux hostname; advertised as <hostname>.local.")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    data_dir: str = Field("/var/lib/dawn", description="Writable state directory (SQLite, caches, media).")
    runtime_dir: str = Field("/run/dawn", description="Runtime directory for sockets and the heartbeat file.")

    @field_validator("name", mode="before")
    @classmethod
    def _name_ok(cls, v: object) -> object:
        return _device_name(v)

    @field_validator("timezone")
    @classmethod
    def _tz_exists(cls, v: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(v)
        except ZoneInfoNotFoundError as e:  # pragma: no cover - depends on tzdata
            raise ValueError(f"unknown time zone {v!r}") from e
        return v


class LocationConfig(StrictModel):
    latitude: float = Field(-33.8688, ge=-90, le=90, description="Fallback latitude when there is no GPS fix.")
    longitude: float = Field(151.2093, ge=-180, le=180, description="Fallback longitude when there is no GPS fix.")
    elevation_m: float = Field(0.0, description="Elevation in metres (for sunrise/sunset).")
    prefer_gps: bool = Field(True, description="Use the GPS position when a fix is available.")
    # (in every state sent: bounded as sent, texts.py; security review, round AA, a city of 16,000 emoji)
    city_label: Label = Field("Sydney", description="Label shown on the face next to the weather.")


class HolidayConfig(StrictModel):
    region: AUState = Field("NSW", description="Default Australian state for public holidays.")
    scope: Literal["statewide", "include_regional"] = Field(
        "statewide", description="Whether regional-only holidays (e.g. Royal Queensland Show) count."
    )
    extra_dates: list[str] = Field(
        default_factory=list, description="Additional holiday dates (YYYY-MM-DD) that alarms should skip."
    )
    exclude_names: list[str] = Field(
        default_factory=list, description="Holiday names (substring match) that should NOT count as holidays."
    )


# --------------------------------------------------------------------------- #
# Hardware: GPIO inputs
# --------------------------------------------------------------------------- #
class EncoderConfig(StrictModel):
    enabled: bool = Field(
        False,
        description="Not fitted on the reference build (touch only); enable only with a rotary encoder wired to the pins below. With no encoder, leave it off: a loose wire on the switch pin reads as a push, and a push snoozes a ringing alarm.",
    )
    clk_pin: int = Field(17, ge=0, le=27, description="Encoder A (CLK) BCM pin; the encoder's middle pin goes to GND.")
    dt_pin: int = Field(27, ge=0, le=27, description="Encoder B (DT) BCM pin.")
    sw_pin: int = Field(22, ge=0, le=27, description="Encoder push-switch BCM pin (other side to GND).")
    volume_step: int = Field(2, ge=1, le=20, description="Volume change per detent.")
    long_press_s: float = Field(1.0, ge=0.3, le=5, description="Hold time for the nap-timer picker.")
    invert: bool = Field(False, description="Swap rotation direction (instead of swapping the A/B wires).")
    bounce_time_s: float = Field(0.005, ge=0, le=0.1)


class BigButtonConfig(StrictModel):
    enabled: bool = Field(False, description="Not fitted on the reference build; enable only with a button wired to the pin.")
    pin: int = Field(23, ge=0, le=27, description="Arcade button BCM pin (to GND, internal pull-up).")
    long_press_s: float = Field(3.0, ge=1, le=10, description="Hold time for safe shutdown.")
    bounce_time_s: float = Field(0.02, ge=0, le=0.2)


class InputsConfig(StrictModel):
    pin_factory: Literal["lgpio", "rpigpio", "pigpio", "native", "mock"] = Field(
        "lgpio", description="gpiozero pin factory. lgpio works on Pi 3/4/5/Zero 2 W."
    )
    encoder: EncoderConfig = EncoderConfig()
    big_button: BigButtonConfig = BigButtonConfig()
    standby_wake_s: int = Field(20, ge=3, le=120, description="Seconds the face stays bright after a wake tap.")
    touch_menu_timeout_s: int = Field(15, ge=3, le=60, description="Face menu auto-close delay.")
    alarms_timeout_s: int = Field(
        180, ge=30, le=1800,
        description="Alarm management on the face closes after this long without a touch or the encoder (an alarm that rings holds it).",
    )


# --------------------------------------------------------------------------- #
# Display and brightness
# --------------------------------------------------------------------------- #
class CurvePoint(StrictModel):
    lux: float = Field(ge=0)
    brightness: int = Field(ge=1, le=100)


class BacklightConfig(StrictModel):
    driver: Literal["auto", "sysfs", "hyperpixel_pwm", "overlay", "sim", "none"] = Field(
        "auto", description="auto picks sysfs (DSI) > HyperPixel PWM > software overlay (HDMI)."
    )
    sysfs_path: str | None = Field(None, description="Override /sys/class/backlight/<name> directory.")
    pwm_pin: int = Field(19, ge=0, le=27, description="HyperPixel backlight PWM BCM pin.")
    pwm_frequency_hz: int = Field(1000, ge=100, le=20000)
    min_percent: int = Field(1, ge=0, le=100, description="Never drive the backlight below this.")
    max_percent: int = Field(100, ge=1, le=100)
    invert: bool = False


class LuxSensorConfig(StrictModel):
    driver: Literal["auto", "veml6030", "veml7700", "bh1750", "sim", "none"] = "auto"
    i2c_bus: int = Field(1, ge=0, le=20)
    address: int | None = Field(None, description="Override I2C address (VEML: 0x10 or 0x48, BH1750: 0x23/0x5C).")
    sample_hz: float = Field(10.0, ge=1, le=20, description="Lux sampling and brightness loop rate.")
    smoothing: float = Field(0.3, ge=0.0, le=1.0, description="EMA factor for lux (1 = no smoothing).")


class BrightnessConfig(StrictModel):
    mode: Literal["auto", "manual"] = "auto"
    manual_percent: int = Field(60, ge=1, le=100)
    curve: list[CurvePoint] = Field(
        default_factory=lambda: [
            CurvePoint(lux=0, brightness=1),
            CurvePoint(lux=3, brightness=6),
            CurvePoint(lux=20, brightness=20),
            CurvePoint(lux=100, brightness=45),
            CurvePoint(lux=400, brightness=80),
            CurvePoint(lux=1000, brightness=100),
        ],
        description="Piecewise-linear lux -> backlight % curve (sorted by lux).",
    )
    hysteresis_percent: int = Field(4, ge=0, le=30, description="Ignore target changes smaller than this.")
    slew_s: float = Field(2.0, ge=0, le=20, description="Seconds to glide from the current to the target level.")
    night_lux_threshold: float = Field(5.0, ge=0, description="Below this lux the face uses the night palette.")
    night_hysteresis_lux: float = Field(2.0, ge=0)
    post_sunset_cap_percent: int = Field(40, ge=1, le=100, description="Brightness cap in the hour after sunset.")
    post_sunset_cap_minutes: int = Field(60, ge=0, le=240)
    sunset_night_palette: bool = Field(True, description="Without a light sensor, use the night palette from sunset (or night_palette_from, if later) to sunrise.")
    night_palette_from: str | None = Field(
        "21:45",
        description="The night palette waits for this time (HH:MM) every evening, sensor or not: from sunset until then the face "
        "keeps its normal colours and background, at the night brightness. null = no wait (from sunset, or whenever the room is dark).",
    )
    manual_override_until: Literal["sunrise", "forever"] = Field(
        "sunrise", description="Manual slider override lasts until the next sunrise, or forever."
    )
    standby_wake_percent: int = Field(100, ge=1, le=100)
    sun_fallback: bool = Field(
        True,
        description="Without a light sensor, follow the sun's height: manual_percent with the sun 6° or more up, easing down to the curve's "
        "minimum at sunset (and up again after sunrise). Off: manual_percent by day, a step down at sunset.",
    )
    overcast_dim_percent: int = Field(25, ge=0, le=80, description="...and this much dimmer by day under full cloud (from the weather; none below half cover).")

    @field_validator("curve")
    @classmethod
    def _sorted(cls, v: list[CurvePoint]) -> list[CurvePoint]:
        if len(v) < 2:
            raise ValueError("curve needs at least two points")
        lux = [p.lux for p in v]
        if lux != sorted(lux):
            raise ValueError("curve points must be sorted by lux")
        return v

    @field_validator("night_palette_from", mode="before")
    @classmethod
    def _night_from(cls, v: object) -> str | None:
        return None if v is None else _time_of_day(v)


def _hhmm(v: str) -> str:
    try:
        h, m = (int(x) for x in v.strip().split(":"))
    except ValueError as e:
        raise ValueError(f"expected HH:MM, got {v!r}") from e
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(f"expected HH:MM, got {v!r}")
    return f"{h:02d}:{m:02d}"


def _time_of_day(v: object) -> str:
    if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 24 * 60:
        v = f"{v // 60}:{v % 60}"  # YAML 1.1 reads an unquoted 22:30 as the number 1350 (base 60)
    if not isinstance(v, str):
        raise ValueError(f"expected HH:MM, got {v!r}")
    return _hhmm(v)


class SleepConfig(StrictModel):
    """Sleep mode: the clock alone, small and dim, moving every couple of minutes. Shown in Standby only."""

    enabled: bool = Field(True, description="Use sleep mode at all.")
    start_at_time: bool = Field(True, description="Go to sleep at the bedtime every night (even with the lights on).")
    start: str = Field("22:30", description="Bedtime (HH:MM).")
    start_when_dark: bool = Field(True, description="Also go to sleep whenever the room goes dark (light sensor).")
    end_at_time: bool = Field(True, description="Wake the face at the morning time every day.")
    end: str = Field("06:30", description="Morning time (HH:MM).")
    end_before_alarm: bool = Field(True, description="Wake the face this many minutes before the next alarm (or its light-wake).")
    alarm_lead_minutes: int = Field(10, ge=0, le=120)
    end_when_bright: bool = Field(True, description="Wake the face when the room gets bright (light sensor).")
    dark_lux: float = Field(3.0, ge=0, description="Below this the room is dark.")
    dark_after_s: int = Field(60, ge=0, le=3600, description="... for this many seconds before the dark trigger counts.")
    bright_lux: float = Field(30.0, ge=0, description="Above this the room is bright.")
    bright_after_s: int = Field(20, ge=0, le=3600, description="... for this many seconds (car headlights do not count).")
    jump_every_s: int = Field(120, ge=10, le=3600, description="The sleep clock moves to a new place this often.")
    level_percent: int = Field(72, ge=10, le=100, description="Brightness of the sleep clock's amber, in the pixels (on top of the backlight).")
    backlight_percent: int | None = Field(None, ge=0, le=100, description="Backlight while asleep (null = the backlight minimum).")
    screen_off: bool = Field(False, description="Backlight fully off on a black screen while asleep; a tap shows the sleep clock for 10 s, a second tap the full face.")
    wake_percent: int = Field(15, ge=1, le=100, description="Brightness of a tap-to-wake (and of a ring) while asleep or at night: a dark room, or after sunset without a light sensor.")

    @field_validator("start", "end", mode="before")
    @classmethod
    def _time(cls, v: object) -> str:
        return _time_of_day(v)

    @model_validator(mode="after")
    def _distinct(self) -> SleepConfig:
        if self.start == self.end:
            raise ValueError("sleep.start and sleep.end must differ")
        return self


class BurnInConfig(StrictModel):
    """Image-retention protection for the IPS panel (see docs/research/standby-display.md on the research branch)."""

    pixel_orbit: bool = Field(True, description="Drift the face's text a few pixels over time (±8 × 6 px, 1 px a minute): invisible, but no edge stays put.")
    strip_autohide_s: int = Field(120, ge=0, le=3600, description="In Standby, fade the bottom status strip after this many seconds without a touch (0 = never).")
    scene_daily: bool = Field(True, description="Redraw the background's hills and trees from the date, so their outline changes every day.")


class DisplayConfig(StrictModel):
    panel: Literal["auto", "waveshare_dsi", "hyperpixel4", "hdmi", "none"] = "auto"
    width: int = Field(800, ge=240, le=4096)
    height: int = Field(480, ge=240, le=4096)
    rotation: Literal[0, 90, 180, 270] = 0
    layout: Literal["rect", "round"] = Field("rect", description="Face layout variant.")
    theme: Literal["dark", "light"] = Field("dark", description="Theme for the control UI and daytime face.")
    low_cpu: Literal["auto", "on", "off"] = Field("auto", description="Reduce face animations (Zero 2 W / 3B+).")
    show_seconds: bool = False
    clock_24h: bool = True
    ambient_after_s: int = Field(20, ge=0, le=600, description="While playing, show the ambient clock after this many seconds without a touch (0 = never).")
    scene: bool = Field(True, description="Background image behind the clock in Standby and the ambient clock: sky for the time of day, weather and season (off in the night palette and in sleep mode).")
    sleep: SleepConfig = SleepConfig()
    burn_in: BurnInConfig = BurnInConfig()
    backlight: BacklightConfig = BacklightConfig()
    lux_sensor: LuxSensorConfig = LuxSensorConfig()
    brightness: BrightnessConfig = BrightnessConfig()
    kiosk_url: str = Field("http://127.0.0.1:8080/face", description="URL the dawn-face kiosk opens.")


# --------------------------------------------------------------------------- #
# Audio
# --------------------------------------------------------------------------- #
class EqConfig(StrictModel):
    enabled: bool = True
    bass_db: float = Field(0.0, ge=-12, le=12)
    treble_db: float = Field(0.0, ge=-12, le=12)
    bass_hz: float = Field(120.0, ge=40, le=400)
    treble_hz: float = Field(6000.0, ge=2000, le=12000)
    bass_max_db: float = Field(
        0.0, ge=0, le=12,
        description="Most bass boost allowed. Every +6 dB needs 4x the amplifier power; keep 0 for the 3 W I2S amp.",
    )
    highpass_hz: float | None = Field(
        110.0, ge=20, le=300,
        description="2nd-order high-pass ahead of the tone controls, protecting a small driver (null = off).",
    )


class AudioConfig(StrictModel):
    backend: Literal["auto", "pipewire", "alsa", "sim"] = "auto"
    sink_priority: list[Literal["usb", "hifiberry", "headphones", "hdmi"]] = Field(
        default_factory=lambda: ["usb", "hifiberry", "headphones", "hdmi"],
        description="Boot-time sink selection order.",
    )
    pinned_sink: str | None = Field(
        None, description="Sink to always use: a PipeWire node.name, or a kind (usb, hifiberry, headphones, hdmi). null = auto.",
    )
    default_volume: int = Field(35, ge=0, le=100)
    max_volume: int = Field(100, ge=1, le=100, description="Highest volume any control, alarm ramp or chime may set.")
    output_ceiling_percent: int = Field(
        100, ge=1, le=100,
        description="Hardware sink level at volume 100. Calibrate on the device so 100 sits just below audible clipping.",
    )
    duck_percent: int = Field(20, ge=0, le=100, description="Duck level before pausing a lower-priority source.")
    duck_seconds: float = Field(2.0, ge=0, le=10)
    volume_overlay_s: float = Field(1.5, ge=0.2, le=10)
    eq: EqConfig = EqConfig()
    mpv_binary: str = "mpv"
    mpv_extra_args: list[str] = Field(default_factory=list)
    media_dir: str = Field("/var/lib/dawn/media", description="Local playlist files.")
    chime_dir: str | None = Field(None, description="Override bundled chime directory.")
    default_chime: Literal["gentle_bell", "rising_synth", "birds"] = "gentle_bell"


class AirPlayConfig(StrictModel):
    enabled: bool = True
    name: str | None = Field(None, description="Advertised name (null = general.name).")
    metadata_pipe: str = "/tmp/shairport-sync-metadata"
    dbus: bool = Field(True, description="Use the shairport-sync D-Bus interface for pause/resume.")

    @field_validator("name", mode="before")
    @classmethod
    def _name_ok(cls, v: object) -> object:
        return _optional_device_name(v)


class BluetoothConfig(StrictModel):
    enabled: bool = True
    name: str | None = Field(None, description="Advertised name (null = general.name).")
    auto_reconnect: bool = True
    discoverable_timeout_s: int = Field(180, ge=30, le=600)
    adapter: str = "hci0"

    @field_validator("name", mode="before")
    @classmethod
    def _name_ok(cls, v: object) -> object:
        return _optional_device_name(v)


# --------------------------------------------------------------------------- #
# DAB+
# --------------------------------------------------------------------------- #
WELLE_ARGS_MAX = 32
_WELLE_ARG = re.compile(r"[A-Za-z0-9_.,:+=/@-]{1,64}")
BRANCH_PATTERN = r"^[A-Za-z0-9_][A-Za-z0-9._/-]{0,99}$"
_BRANCH = re.compile(BRANCH_PATTERN)


def plain_welle_args(v: list[str]) -> list[str]:
    """welle-cli arguments as they are kept: each item split at spaces (the shell did that anyway), every argument a
    plain token. ValueError otherwise. They reach welle-cli through a systemd EnvironmentFile and an unquoted shell
    expansion (dab.env, dawn-dab.service): a line break there adds a variable to the unit's environment, and quotes,
    `$` or `*` mean something to systemd or the shell."""
    args = [tok for a in v for tok in a.split(" ") if tok]
    if len(args) > WELLE_ARGS_MAX:
        raise ValueError(f"at most {WELLE_ARGS_MAX} welle-cli arguments")
    for a in args:
        if not _WELLE_ARG.fullmatch(a):
            raise ValueError(f"welle-cli argument {a!r}: only letters, digits and _ . , : + = / @ - are allowed (at most 64 characters)")
    return args


def branch_name_ok(v: str) -> bool:
    """A git branch name as dawn-core and (as root) dawn-update hand it to git: it never starts like an option and
    holds no `..`. deploy/bin/dawn-update applies the same rule to what it reads."""
    return _BRANCH.fullmatch(v) is not None and ".." not in v


class DabConfig(StrictModel):
    enabled: bool = True
    welle_url: str = Field("http://127.0.0.1:8000", description="welle-cli web interface base URL.")
    welle_binary: str = "welle-cli"
    welle_args: list[str] = Field(
        default_factory=lambda: ["-w", "8000"],
        description="Extra welle-cli args (channel and gain are added by the service). Add -C 1 -P to collect logos for every station in the background (one more programme decoded and MP3-encoded all the time).",
    )
    service_name: str = Field("dawn-dab", description="systemd unit that runs welle-cli.")
    default_channel: str = Field("9A", description="Channel to tune at boot if nothing was played before.")
    scan_priority: list[str] = Field(
        default_factory=lambda: ["9A", "9B", "9C", "8A", "8B", "8C", "8D"],
        description="Channels scanned first (Australian capitals).",
    )
    scan_channels: list[str] = Field(
        default_factory=lambda: [
            f"{n}{letter}" for n in range(5, 14) for letter in "ABCD"
        ] + ["13E", "13F"],
        description="All Band III channels considered by a scan.",
    )
    scan_dwell_s: float = Field(6.0, ge=2, le=30, description="Seconds to wait for sync on each channel.")
    scan_signal_wait_s: float = Field(
        40.0, ge=0, le=120, description="Seconds to keep waiting on a channel that shows a DAB signal but has not decoded yet (weak ensembles can take 20 s or more to lock)."
    )
    sync_timeout_s: float = Field(
        45.0, ge=3, le=120, description="Seconds to wait for sync after tuning to a station on another ensemble (a weak ensemble can take 30 s to lock)."
    )
    audio_timeout_s: float = Field(15.0, ge=3, le=120, description="No audio flowing for this long = failure.")
    gain: float | None = Field(None, description="Fixed tuner gain in dB, rounded to the nearest R820T/R828D step (null or negative = AGC).")
    poll_interval_s: float = Field(1.0, ge=0.2, le=10, description="How often /mux.json is read for DLS/MOT.")
    no_sync_restart_s: int = Field(
        180, ge=10, le=3600,
        description="Restart the decoder when it answers but has had no sync for this long on a channel a scan found good (a stick that stopped delivering samples). After three such restarts the stick is re-enumerated on USB.",
    )

    @field_validator("scan_channels", "scan_priority")
    @classmethod
    def _channels_upper(cls, v: list[str]) -> list[str]:
        return [c.upper() for c in v]

    @field_validator("welle_args", mode="before")
    @classmethod
    def _plain_args(cls, v: object) -> object:
        if not isinstance(v, list) or not all(isinstance(a, str) for a in v):
            return v  # left for pydantic to refuse
        return plain_welle_args(v)


# --------------------------------------------------------------------------- #
# Alarms and timers
# --------------------------------------------------------------------------- #
class BuzzerConfig(StrictModel):
    """The backup tone: the alarm's last resort when neither its source nor the chime can be heard."""

    gpio_pin: int | None = Field(
        None, ge=0, le=27,
        description="BCM pin of an active piezo buzzer (e.g. 26 = header pin 37, its − to pin 39 GND); null = none fitted. "
        "It sounds with the backup tone, and joins a ring whose pinned output is missing or that the microphone cannot hear. "
        "The pin is taken and driven when dawn-core starts, so not a pin something else uses (2 and 3 are I2C, 18 to 21 an I2S amp, "
        "25 keeps that amp switched on). Diagnostics → Audio shows it and can beep it. Changed only in this file on the clock, not from the control UI.",
    )
    gpio_active_high: bool = Field(
        True, description="False for buzzer modules that sound when the pin is pulled low (with the wrong value the buzzer sounds as soon as dawn-core starts). "
        "Changed only in this file on the clock.",
    )
    unanswered_after_minutes: int = Field(
        0, ge=0, le=60,
        description="The GPIO buzzer joins a ring that has sounded this many minutes with no snooze and no stop, whatever the software "
        "believes about the speaker (0 = never). It stops with the snooze or the stop, like the rest.",
    )


class ListenConfig(StrictModel):
    """The microphone check (alarms/listener.py): a USB microphone hears whether a ringing alarm is in the room."""

    enabled: bool = Field(
        False,
        description="Listen with a USB microphone while an alarm rings. When the software says sound is playing and the microphone "
        "hears none, the GPIO buzzer joins in; a ring it still cannot hear after that (or with no GPIO buzzer set) goes to the "
        "backup tone. It never stops, shortens or quietens a ring. Only loudness is measured: nothing is recorded, kept or sent. "
        "Run Diagnostics → Audio → Check the microphone once; until then nothing is judged. "
        "Changed only in this file on the clock, not from the control UI.",
    )
    device: str | None = Field(
        None, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,31}$",
        description="The ALSA card to listen on: its id or number from /proc/asound/cards (e.g. Device, or 2). null = the first USB card that can record. "
        "Changed only in this file on the clock.",
    )
    after_s: int = Field(20, ge=10, le=120, description="Seconds of an audible ring (by the software's account) in which the microphone hears it for less than a tenth of the time "
                         "(one second of 20) before the GPIO buzzer joins in; as long again, still unheard, before the backup tone takes over "
                         "(at once where no GPIO buzzer is set).")
    margin_db: float = Field(6.0, ge=3, le=30, description="How far above the room's own noise the microphone has to hear the alarm (dB).")
    min_volume: int = Field(
        30, ge=20, le=100,
        description="The volume the microphone check plays its chime at; a ring is not judged below it (the start of a ramp is too quiet to hear). "
        "No lower than 20, and not above audio.max_volume: the check is meant to be heard by whoever is in the room.",
    )


class AlarmDefaults(StrictModel):
    volume: int = Field(70, ge=1, le=100)
    ramp_seconds: int = Field(60, ge=0, le=600)
    ramp_start_percent: int = Field(10, ge=1, le=100)
    snooze_minutes: int = Field(9, ge=1, le=60)
    fallback_after_s: int = Field(15, ge=3, le=120, description="Switch to the chime after this long without audio.")
    buzzer_after_s: int = Field(
        8, ge=3, le=60,
        description="Switch from the chime to the backup tone (a beep played without mpv, plus the face and an optional GPIO buzzer) after this long without audio.",
    )
    prepare_minutes: int = Field(
        5, ge=0, le=30,
        description="Get each alarm's sound ready this many minutes ahead: the players are started, the DAB radio is tuned and in sync, and scans wait until it has rung (0 = off).",
    )
    max_ring_minutes: int = Field(
        60, ge=1, le=60,
        description="Every alarm and nap stops this long after it first sounds, snoozes included (an hour at most; an alarm's own limit can be shorter).",
    )
    missed_grace_minutes: int = Field(
        10, ge=0, le=60,
        description="An alarm found this many whole minutes late (after a boot or a clock step) still rings; later than that it is logged as missed. 0 = only within the alarm's own minute.",
    )
    light_wake_minutes: int = Field(10, ge=1, le=60)
    chime: Literal["gentle_bell", "rising_synth", "birds"] = "gentle_bell"
    buzzer: BuzzerConfig = BuzzerConfig()
    listen: ListenConfig = ListenConfig()

    @field_validator("max_ring_minutes", mode="before")
    @classmethod
    def _at_most_an_hour(cls, v: object) -> object:
        # a file from before the hour's limit (up to 180) is read as 60, not refused (that would reset the section)
        return 60 if isinstance(v, int) and not isinstance(v, bool) and v > 60 else v


class TimersConfig(StrictModel):
    sleep_choices_min: list[int] = Field(default_factory=lambda: [15, 30, 45, 60, 90])
    sleep_fade_s: int = Field(30, ge=0, le=300)
    nap_choices_min: list[int] = Field(default_factory=lambda: [20, 30, 45, 60])
    nap_default_min: int = Field(20, ge=1, le=240)
    nap_volume: int = Field(60, ge=1, le=100)
    nap_chime: Literal["gentle_bell", "rising_synth", "birds"] = "rising_synth"


# --------------------------------------------------------------------------- #
# Time sources, GPS, weather, network, system, web
# --------------------------------------------------------------------------- #
class GpsConfig(StrictModel):
    enabled: bool = Field(True, description="Use a GPS receiver for time and location when one is fitted (it is optional).")
    source: Literal["auto", "gpsd", "serial", "sim", "none"] = "auto"
    gpsd_host: str = "127.0.0.1"
    gpsd_port: int = Field(2947, ge=1, le=65535)
    serial_device: str = "/dev/ttyACM0"
    serial_baud: int = 9600
    required: bool = Field(False, description="This build must have a GPS receiver: a missing one is a fault (red) instead of 'not fitted'.")
    forget_after_days: int = Field(
        14, ge=1, le=3650,
        description="A receiver seen within this many days and now gone is 'missing' (a warning); after that it is 'not fitted'.",
    )
    timepulse_led: Literal["off", "on", "leave"] = Field(
        "off",
        description="The u-blox USB receiver's LED, which blinks every second once it has a fix. It shows the receiver's time pulse, which "
        "Dawn does not use (time comes from NMEA). off: switch the time pulse off whenever the receiver appears; on: put back the "
        "receiver's own setting; leave: never send the receiver anything.",
    )

    @field_validator("timepulse_led", mode="before")
    @classmethod
    def _yaml_on_off(cls, v: object) -> object:
        # YAML 1.1 (PyYAML) reads a bare off / on as false / true
        if v is False:
            return "off"
        if v is True:
            return "on"
        return v


class TimeSourcesConfig(StrictModel):
    chrony_poll_s: int = Field(30, ge=5, le=600)
    chronyc_binary: str = "chronyc"
    stale_after_s: int = Field(600, ge=30, le=86400, description="Source considered stale after this long without samples.")
    gps: GpsConfig = GpsConfig()


class WeatherConfig(StrictModel):
    enabled: bool = True
    provider: Literal["open-meteo", "none"] = "open-meteo"
    base_url: str = "https://api.open-meteo.com/v1/forecast"
    interval_minutes: int = Field(15, ge=5, le=180)
    stale_after_hours: float = Field(2.0, ge=0.25, le=48)
    units: Literal["celsius", "fahrenheit"] = "celsius"


class HotspotConfig(StrictModel):
    enabled: bool = True
    ssid: str | None = Field(None, description="Hotspot SSID (null = <name>-<serial4>).")
    password: str | None = Field(
        None, min_length=8, max_length=63,
        description="Hotspot password. null = one made up for this clock, shown on the face with the QR code (as is 'dawnsetup', the password every clock used to share).",
    )
    wait_for_network_s: int = Field(45, ge=5, le=600, description="Seconds without a network before the hotspot starts, on a box with no saved Wi-Fi network.")
    configured_wait_s: int = Field(
        900, ge=10, le=86400,
        description="Seconds without a network before the hotspot starts when a Wi-Fi network is saved (a router rebooting at night is not a reason to go into setup).",
    )
    retry_every_s: int = Field(
        180, ge=10, le=3600,
        description="With a saved Wi-Fi network and the hotspot up: how often to drop the hotspot briefly and look for that network (never while a phone is connected to the hotspot).",
    )
    interface: str = "wlan0"


class NetworkConfig(StrictModel):
    hotspot: HotspotConfig = HotspotConfig()
    online_check_host: str = "1.1.1.1"
    online_check_interval_s: int = Field(30, ge=5, le=600)


PIN_MASK = "********"  # what a set PIN reads as outside the clock (config/policy.py)


class AuthConfig(StrictModel):
    pin: str | None = Field(
        None,
        description="Optional PIN for the control UI (null = open on the LAN); in this file, write it in quotes. The web UI and backups never show it: a PIN that is set reads ********. Setting another signs everyone out.",
    )
    session_hours: int = Field(24 * 30, ge=1)

    @field_validator("pin")
    @classmethod
    def _not_the_mask(cls, v: str | None) -> str | None:
        # the YAML view shows a set PIN as the mask; pasted into the file from there it would be the PIN, and one
        # anybody can guess
        if v == PIN_MASK:
            raise ValueError("this is what a PIN that is set is shown as, not a PIN: write the PIN itself")
        return v


class WebConfig(StrictModel):
    host: str = "0.0.0.0"
    port: int = Field(8080, ge=1, le=65535)
    static_dir: str | None = Field(None, description="Built web assets (null = bundled web/dist).")
    cors_origins: list[str] = Field(
        default_factory=list,
        description="Other web origins allowed to call the API, open the live connection and show the clock's pages in a frame, from a browser (e.g. http://laptop.local:5173 for UI development, or a dashboard of your own). '*' is ignored: it would let any page on the network change the clock.",
    )
    allowed_hosts: list[str] = Field(
        default_factory=list,
        description="Extra names the clock may be reached by (a DNS name of your own). localhost, its addresses, <hostname>.local and the setup hotspot's 10.42.0.1 always work; anything else is refused (DNS rebinding).",
    )
    auth: AuthConfig = AuthConfig()


class SupervisorConfig(StrictModel):
    """Self-repair: dawn-core checks the programs it depends on and restarts what has failed, stopped answering or
    hit systemd's start limit, with a backoff. Diagnostics -> System shows what it did."""

    enabled: bool = Field(
        True,
        description="Restart supporting programs that have failed or stopped answering (the DAB decoder, the face kiosk, PipeWire, dawn-timed, AirPlay, gpsd, chrony, Bluetooth), and start again the parts of dawn-core that could not start at boot.",
    )
    check_interval_s: int = Field(15, ge=5, le=300, description="How often everything is checked.")
    face_absent_s: int = Field(150, ge=30, le=3600, description="Restart the face kiosk when no face has been connected, or its page has stopped talking, for this long.")
    welle_dead_s: int = Field(45, ge=10, le=600, description="Restart the DAB decoder when it has not answered for this long with the stick plugged in (an alarm ringing on the radio does this itself).")
    timed_stale_s: int = Field(300, ge=30, le=3600, description="Restart dawn-timed when its status file is older than this.")
    min_backoff_s: int = Field(60, ge=10, le=3600, description="Shortest wait between two restarts of the same thing; it doubles while the problem keeps coming back.")
    max_backoff_s: int = Field(1800, ge=60, le=86400, description="Longest wait between two restarts of the same thing.")
    face_recycle_at: str | None = Field(
        "03:30",
        description="Restart the face kiosk once a day at the first quiet moment after this time (null = never): Chromium grows over months. Only on Standby or the sleep clock, with nothing playing or ringing and no alarm in the next hour; skipped that day if it is not quiet within two hours.",
    )
    wifi_driver_recovery: bool = Field(
        False,
        description="With a saved Wi-Fi network: restart NetworkManager when wlan0 has been missing or 'unavailable' for 10 minutes (twice at most; then Diagnostics suggests a reboot). Never reboots.",
    )

    @field_validator("face_recycle_at", mode="before")
    @classmethod
    def _recycle_time(cls, v: object) -> str | None:
        if v is None:
            return None
        if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 24 * 60:
            v = f"{v // 60}:{v % 60}"  # YAML 1.1 reads an unquoted 13:30 as the number 810 (base 60)
        if not isinstance(v, str):
            raise ValueError(f"expected HH:MM, got {v!r}")
        return _hhmm(v)

    @model_validator(mode="after")
    def _backoff(self) -> SupervisorConfig:
        if self.max_backoff_s < self.min_backoff_s:
            raise ValueError("max_backoff_s must be at least min_backoff_s")
        return self


class SystemConfig(StrictModel):
    heartbeat_interval_s: int = Field(5, ge=1, le=60)
    heartbeat_url: str | None = Field(
        None, pattern=r"^https?://",
        description="Optional outside check-in (Healthchecks, Uptime Kuma push): GET every 5 minutes with ?status=ok|fail&msg=... so you are told when the clock is unhealthy or dead. Nothing is sent unless this is set.",
    )
    watchdog: bool = Field(True, description="Send systemd watchdog keepalives. Where systemd expects them (the installed dawn-core.service has WatchdogSec) they are sent even when this is off: without them systemd would restart dawn-core every minute.")
    supervisor: SupervisorConfig = SupervisorConfig()
    cpu_temp_path: str = "/sys/class/thermal/thermal_zone0/temp"
    vcgencmd_binary: str = Field("vcgencmd", description="Reads under-voltage / throttling flags on a Pi.")
    update_repo_dir: str = Field("/opt/dawn", description="Git checkout used by the software updater.")
    # a git branch name: it is passed to git (by dawn-core and, as root, by dawn-update), so it never starts like an
    # option and holds no `..`
    update_branch: str = Field("main", pattern=BRANCH_PATTERN)
    update_quiet_minutes: int = Field(
        60, ge=0, le=720,
        description="No software update while an alarm, a snooze or a nap is on, or when the next alarm (or its light wake) is due within this many minutes.",
    )
    sudo_binary: str = "sudo"
    allow_shutdown: bool = True
    log_tail_lines: int = Field(200, ge=20, le=2000)

    @field_validator("update_branch")
    @classmethod
    def _no_dotdot(cls, v: str) -> str:
        if not branch_name_ok(v):
            raise ValueError("a branch name cannot contain '..'")
        return v


class DiagnosticsConfig(StrictModel):
    history_days: int = Field(7, ge=1, le=31, description="Days of signal and timing history kept for the Diagnostics graphs (one row a minute).")
    events_days: int = Field(90, ge=7, le=3650, description="Days the event log (alarms fired, missed, snoozed; self-repairs; scans) is kept.")
    check_interval_s: int = Field(60, ge=15, le=3600, description="How often the checks behind the Diagnostics page run in the background.")
    timed_status_file: str = Field("/run/dawn-timed/status.json", description="Status file written by dawn-timed (DAB time to chrony).")


class SimConfig(StrictModel):
    hub_url: str = Field("http://127.0.0.1:8099", description="Sim hub base URL (used when DAWN_SIM=1).")


# --------------------------------------------------------------------------- #
# Root
# --------------------------------------------------------------------------- #
class PowerConfig(StrictModel):
    """Cool mode: on hot days, while nothing much is happening, the Pi runs cooler (the DAB decoder paused, the CPU
    capped, the face's animations frozen, less polling). The alarms are never affected: the radio is back minutes
    before an alarm on DAB, and any activity ends cool mode at once."""

    cool_mode: Literal["off", "auto", "on"] = Field(
        "auto", description="off: never; on: whenever idle; auto: when idle and it is summer, a hot day is forecast, or the SoC is hot.",
    )
    enter_temp_c: float = Field(65.0, ge=40, le=90, description="auto: the SoC at or above this for hold_s counts as hot.")
    exit_temp_c: float = Field(55.0, ge=30, le=85, description="...and below this for exit_hold_s counts as cool again (hysteresis).")
    hold_s: int = Field(300, ge=0, le=7200)
    exit_hold_s: int = Field(900, ge=0, le=7200)
    summer: Literal["auto"] | list[int] = Field(
        "auto", description="auto: December to February south of the equator, June to August north (from location.latitude); or a list of months (1-12).",
    )
    hot_day_c: float = Field(30.0, ge=10, le=50, description="auto: today's forecast maximum at or above this means cool mode for the day.")
    idle_after_s: int = Field(300, ge=30, le=7200, description="No activity (touch, controls, playing, the web UI) for this long before cool mode starts.")
    pause_dab: bool = Field(True, description="Stop the DAB decoder while cool (the stick and its decoding are the largest load); it is back before any alarm on DAB.")
    dab_standby: bool = Field(
        True,
        description="Radio standby, all year: stop the DAB decoder whenever nothing uses the radio (no touch, controls or web UI for idle_after_s); "
        "it starts again for a station, a scan or the DAB diagnostics page (a few seconds), and dab_standby_lead_minutes before an alarm on DAB.",
    )
    dab_standby_lead_minutes: int = Field(15, ge=1, le=60, description="In standby, the decoder is running again this long before an alarm on DAB (or its light wake).")
    dab_wake_lead_minutes: int = Field(3, ge=1, le=30, description="The decoder is running again this long before an alarm's preparation (alarm_defaults.prepare_minutes) starts.")
    dab_time_sync_every_h: float = Field(6.0, ge=0.5, le=48, description="With no live NTP or GPS time, run the decoder this often for DAB time.")
    dab_time_sync_minutes: int = Field(10, ge=1, le=120, description="...for this long, or until dawn-timed has written samples.")
    cpu_max_mhz: int = Field(1000, ge=0, le=4000, description="CPU frequency cap while cool (0 = leave it alone).")
    freeze_animations: bool = Field(True, description="Stop the face's moving background while cool (it does not change your low-CPU setting).")
    lux_sample_hz: float = Field(2.0, ge=0.5, le=20, description="Light sensor reads per second while cool.")
    max_backlight_percent: int | None = Field(None, ge=1, le=100, description="Cap the backlight while cool (null = no cap).")
    # heat protection: whatever cool_mode says
    heat_protect: bool = Field(
        True,
        description="Heat protection, whatever cool_mode says: at heat_enter_c for heat_hold_s the screen goes dark (a tap shows it), the CPU is "
        "capped at heat_cpu_mhz, the radio stops unless it is playing, and AirPlay and Bluetooth stop unless they are streaming; alarms still ring "
        "normally. It ends after heat_exit_hold_s below heat_exit_c.",
    )
    heat_enter_c: float = Field(80.0, ge=60, le=95)
    heat_hold_s: int = Field(30, ge=0, le=600)
    heat_exit_c: float = Field(70.0, ge=40, le=90)
    heat_exit_hold_s: int = Field(600, ge=0, le=7200)
    heat_cpu_mhz: int = Field(600, ge=0, le=4000, description="CPU frequency cap while heat protection is on (0 = leave it alone).")
    heat_stop_streaming: bool = Field(True, description="Stop shairport-sync (AirPlay) and Bluetooth while heat protection is on, unless they are streaming.")
    poweroff_c: float | None = Field(
        90.0, ge=80, le=110,
        description="Last resort: at this SoC temperature for poweroff_hold_s, Dawn powers off (even while an alarm rings), after a warning on the face "
        "and, with poweroff_restart, a try at restarting what is using the CPU; the next boot says why. null = never.",
    )
    poweroff_hold_s: int = Field(60, ge=10, le=600)
    poweroff_restart: bool = Field(
        True,
        description="Before powering off, restart the services using the CPU (a stuck process can be the heat) and power off only if the SoC is still "
        "at poweroff_c poweroff_restart_wait_s later, or if nothing Dawn may restart is busy, or a restart fails. Once per 30 minutes.",
    )
    poweroff_restart_wait_s: int = Field(30, ge=10, le=300)

    @field_validator("summer")
    @classmethod
    def _months(cls, v: object) -> object:
        if isinstance(v, list) and not all(isinstance(m, int) and 1 <= m <= 12 for m in v):
            raise ValueError("summer months must be 1-12")
        return v

    @model_validator(mode="after")
    def _hysteresis(self) -> PowerConfig:
        if self.exit_temp_c >= self.enter_temp_c:
            raise ValueError("power.exit_temp_c must be below power.enter_temp_c")
        if self.heat_exit_c >= self.heat_enter_c:
            raise ValueError("power.heat_exit_c must be below power.heat_enter_c")
        if self.poweroff_c is not None and self.poweroff_c <= self.heat_enter_c:
            raise ValueError("power.poweroff_c must be above power.heat_enter_c")
        return self


class DawnConfig(StrictModel):
    """Root of config.yaml."""

    version: Annotated[int, Field(ge=1)] = 2  # config/loader.py CONFIG_VERSION; older files are migrated on reading
    general: GeneralConfig = GeneralConfig()
    location: LocationConfig = LocationConfig()
    holidays: HolidayConfig = HolidayConfig()
    inputs: InputsConfig = InputsConfig()
    display: DisplayConfig = DisplayConfig()
    audio: AudioConfig = AudioConfig()
    airplay: AirPlayConfig = AirPlayConfig()
    bluetooth: BluetoothConfig = BluetoothConfig()
    dab: DabConfig = DabConfig()
    alarm_defaults: AlarmDefaults = AlarmDefaults()
    timers: TimersConfig = TimersConfig()
    time_sources: TimeSourcesConfig = TimeSourcesConfig()
    weather: WeatherConfig = WeatherConfig()
    network: NetworkConfig = NetworkConfig()
    web: WebConfig = WebConfig()
    system: SystemConfig = SystemConfig()
    diagnostics: DiagnosticsConfig = DiagnosticsConfig()
    power: PowerConfig = PowerConfig()
    sim: SimConfig = SimConfig()

    @model_validator(mode="after")
    def _pins_unique(self) -> DawnConfig:
        pins = []
        if self.inputs.encoder.enabled:
            pins += [self.inputs.encoder.clk_pin, self.inputs.encoder.dt_pin, self.inputs.encoder.sw_pin]
        if self.inputs.big_button.enabled:
            pins.append(self.inputs.big_button.pin)
        if self.display.backlight.driver == "hyperpixel_pwm":
            pins.append(self.display.backlight.pwm_pin)
        if self.alarm_defaults.buzzer.gpio_pin is not None:
            pins.append(self.alarm_defaults.buzzer.gpio_pin)
        if len(pins) != len(set(pins)):
            raise ValueError(f"GPIO pins must be unique, got {pins}")
        return self

    def airplay_name(self) -> str:
        return self.airplay.name or self.general.name

    def bluetooth_name(self) -> str:
        return self.bluetooth.name or self.general.name
