"""Shared mutable state for all simulators (one process)."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from .ublox import Receiver


@dataclass
class SimState:
    lux: float = 120.0
    backlight: int = 60
    gps_fix: bool = True
    gps_lat: float = -33.8688
    gps_lon: float = 151.2093
    gps_sats: int = 9
    gps_signal: float = 38.0  # dBHz of the strongest satellite; the rest fall off from it
    gps_present: bool = True  # the USB receiver is plugged in
    gps_model: str = "u-blox 7"  # or "u-blox 8": changing it is swapping the dongle (a replug)
    gps_tp5_nak: bool = False  # the receiver refuses every CFG-TP5 set (ACK-NAK)
    gpsd_readonly: bool = False  # gpsd started with -b: it refuses to write to the receiver
    receiver: Receiver = field(default_factory=Receiver)  # CFG-TP5 (its LED) and MON-VER, see ublox.py
    wifi_dbm: float = -58.0
    units_down: list[str] = field(default_factory=list)  # systemd units the sim reports as failed
    dab_sync: bool = True  # decoder has sync on a tuned channel
    dab_snr: float = 14.5  # dB; below ~8 errors start, below ~3 the ensemble is lost
    sdr_present: bool = True  # fake welle up at all
    dab_zombie: bool = False  # welle answers but no samples arrive (no sync, FIG 0/0 stale)
    dab_stopped: bool = False  # dawn-dab stopped on purpose (cool mode): welle does not answer, the unit is inactive
    network_online: bool = True
    wifi_configured: bool = True  # a Wi-Fi network is saved (False = a box never set up)
    hotspot_client: bool = False  # a phone is connected to the setup hotspot
    audio_flowing: bool = True  # fake PipeWire stream activity
    chrony_active: str = "NTP"  # which fake source chrony prefers (falls back NTP -> GPS -> DAB)
    channel: str = "9A"
    tuned_at: float = field(default_factory=time.time)
    input_queue: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)
    airplay_queue: asyncio.Queue[bytes] = field(default_factory=asyncio.Queue)
    airplay_session: bool = False
    airplay_playing: bool = False
    bt_discoverable: bool = False
    bt_alias: str = "Dawn"
    bt_devices: list[dict[str, Any]] = field(default_factory=lambda: [
        {"address": "AA:BB:CC:DD:EE:01", "name": "Pixel 8", "paired": True, "connected": False, "trusted": True, "icon": "phone", "rssi": None},
    ])
    bt_connected: str | None = None
    bt_player_status: str | None = None
    bt_track: dict[str, Any] = field(default_factory=dict)
    log: list[str] = field(default_factory=list)

    def note(self, msg: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        self.log.append(line)
        del self.log[:-200]
        print(f"[sim] {msg}", flush=True)

    def as_dict(self) -> dict[str, Any]:
        return {
            "lux": self.lux,
            "backlight": self.backlight,
            "gps_fix": self.gps_fix,
            "gps_lat": self.gps_lat,
            "gps_lon": self.gps_lon,
            "gps_sats": self.gps_sats,
            "dab_sync": self.dab_sync,
            "dab_snr": self.dab_snr,
            "gps_signal": self.gps_signal,
            "gps_present": self.gps_present,
            "gps_model": self.gps_model,
            "gps_tp5_nak": self.gps_tp5_nak,
            "gpsd_readonly": self.gpsd_readonly,
            "gps_led": self.gps_led(),
            "gps_tp5": self.receiver.describe(),
            "wifi_dbm": self.wifi_dbm,
            "units_down": self.units_down,
            "sdr_present": self.sdr_present,
            "dab_zombie": self.dab_zombie,
            "dab_stopped": self.dab_stopped,
            "network_online": self.network_online,
            "wifi_configured": self.wifi_configured,
            "hotspot_client": self.hotspot_client,
            "audio_flowing": self.audio_flowing,
            "chrony_active": self.chrony_active,
            "channel": self.channel,
        }

    def gps_led(self) -> str:
        """The receiver's LED as someone in the room would see it: blinking, dark, or unplugged."""
        if not self.gps_present:
            return "unplugged"
        return self.receiver.led(fix=self.gps_fix)


STATE = SimState()
