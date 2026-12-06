"""A u-blox 7 or 8 USB receiver, as far as Dawn's LED switch goes: CFG-TP5 poll and set, MON-VER, ACK-ACK / ACK-NAK.

The LED on these dongles shows the TIMEPULSE output: by default no pulse until the receiver is locked to GPS time,
then 100 ms every second. They have no flash and no backup battery, so every power-up (a replug, a USB reset) starts
from the factory setting and the LED blinks again until Dawn switches it off.

The model is strict about CFG-TP5's byte 1: a u-blox 7 (protocol 14, where it is reserved) takes only 0, the u-blox 8
modelled here (protocol 18) only its version 0x01, and anything else is NAKed, so Dawn's retry with the other value is
exercised. `nak_all` makes it refuse every set. The framing is written out here on purpose rather than taken from
dawn_core, so the tests check one implementation against another.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

TP5 = (0x06, 0x31)
MON_VER = (0x0A, 0x04)
ACK, NAK = (0x05, 0x01), (0x05, 0x00)
TP5_FMT = "<BBHhhIIIIiI"


@dataclass(frozen=True)
class Model:
    name: str
    pid: str
    product: str
    sw: str
    hw: str
    extensions: tuple[str, ...]
    tp5_version: int  # the CFG-TP5 byte 1 it reports and accepts
    flags: int  # factory TIMEPULSE flags (u-blox 7: GPS time grid; u-blox 8: UTC)

    @property
    def gpsd_subtype(self) -> str:
        return f"SW {self.sw},HW {self.hw}"

    @property
    def gpsd_subtype1(self) -> str:
        return ",".join(self.extensions)


MODELS = {
    "u-blox 7": Model("u-blox 7", "01a7", "u-blox 7 - GPS/GNSS Receiver", "1.00 (59842)", "00070000", ("PROTVER 14.00", "GPS;SBAS;GLO;QZSS"), 0, 0xF7),
    "u-blox 8": Model("u-blox 8", "01a8", "u-blox GNSS receiver", "ROM CORE 3.01 (107888)", "00080000",
                      ("FWVER=SPG 3.01", "PROTVER=18.00", "GPS;GLO;GAL;BDS", "SBAS;IMES;QZSS"), 1, 0x77),
}


def frame(cls: int, id_: int, payload: bytes = b"") -> bytes:
    body = struct.pack("<BBH", cls, id_, len(payload)) + payload
    a = b = 0
    for x in body:
        a = (a + x) % 256
        b = (b + a) % 256
    return b"\xb5\x62" + body + bytes((a, b))


def frames(data: bytes) -> list[bytes]:
    """Split back-to-back UBX frames (what the receiver sends in one go)."""
    out, i = [], 0
    while i + 8 <= len(data) and data[i:i + 2] == b"\xb5\x62":
        n = 8 + struct.unpack_from("<H", data, i + 4)[0]
        out.append(data[i:i + n])
        i += n
    return out


class Receiver:
    def __init__(self, model: str = "u-blox 7"):
        self.model = MODELS.get(model, MODELS["u-blox 7"])
        self.nak_all = False
        self.tp5 = self._factory()
        self.sets = 0  # CFG-TP5 sets taken since power-up
        self.naks = 0
        self.polls = 0
        self._buf = bytearray()

    def _factory(self) -> list[int]:
        # tpIdx, version, reserved, antCableDelay, rfGroupDelay, freqPeriod, freqPeriodLock, pulseLen, pulseLenLock, userDelay, flags
        return [0, self.model.tp5_version, 0, 50, 0, 1_000_000, 1_000_000, 0, 100_000, 0, self.model.flags]

    def power_up(self, model: str | None = None) -> None:
        """Plugged in (again): the factory setting, nothing remembered."""
        if model is not None:
            self.model = MODELS.get(model, self.model)
        self.tp5 = self._factory()
        self.sets = self.naks = self.polls = 0
        self._buf = bytearray()

    # ---- what the LED does ---------------------------------------------------------------------------------------
    @property
    def active(self) -> bool:
        return bool(self.tp5[10] & 0x01)

    def led(self, fix: bool) -> str:
        """"blinking" or "dark": a pulse needs `active`, and a length above 0 for the state it is in."""
        if not self.active:
            return "dark"
        locked = fix and bool(self.tp5[10] & 0x04)  # lockedOtherSet: the locked length applies once locked to GPS time
        return "blinking" if (self.tp5[8] if locked else self.tp5[7]) > 0 else "dark"

    def describe(self) -> dict:
        return {"model": self.model.name, "active": self.active, "pulse_len_us": self.tp5[7], "pulse_len_lock_us": self.tp5[8],
                "flags": f"0x{self.tp5[10]:02x}", "version": self.tp5[1], "sets": self.sets, "naks": self.naks}

    # ---- the serial line -----------------------------------------------------------------------------------------
    def feed(self, data: bytes) -> bytes:
        """Bytes written to the receiver; returns what it answers. Anything that is not a whole UBX frame with a good
        checksum is ignored, as the receiver does."""
        self._buf += data
        out = b""
        buf = self._buf
        while True:
            i = buf.find(b"\xb5\x62")
            if i < 0:
                del buf[: max(0, len(buf) - 1)]
                break
            del buf[:i]
            if len(buf) < 6:
                break
            n = struct.unpack_from("<H", buf, 4)[0]
            if n > 1024:
                del buf[:1]
                continue
            if len(buf) < 8 + n:
                break
            f = bytes(buf[: 8 + n])
            if frame(f[2], f[3], f[6:6 + n]) != f:
                del buf[:1]
                continue
            del buf[: 8 + n]
            out += self._handle((f[2], f[3]), f[6:6 + n])
        return out

    def _handle(self, msg: tuple[int, int], payload: bytes) -> bytes:
        ack = frame(*ACK, bytes(msg))
        nak = frame(*NAK, bytes(msg))
        if msg == TP5:
            if len(payload) in (0, 1):
                if payload and payload[0] != 0:
                    return nak  # one TIMEPULSE pin on these dongles
                self.polls += 1
                # a poll is answered with the setting, then acknowledged
                return frame(*TP5, struct.pack(TP5_FMT, *self.tp5)) + ack
            if len(payload) != 32:
                self.naks += 1
                return nak
            fields = list(struct.unpack(TP5_FMT, payload))
            if self.nak_all or fields[0] != 0 or fields[1] != self.model.tp5_version:
                self.naks += 1
                return nak
            fields[2] = 0
            self.tp5 = fields
            self.sets += 1
            return ack
        if msg == MON_VER and not payload:
            m = self.model
            body = m.sw.encode().ljust(30, b"\0") + m.hw.encode().ljust(10, b"\0") + b"".join(e.encode().ljust(30, b"\0") for e in m.extensions)
            return frame(*MON_VER, body)
        if msg[0] == 0x06:
            return ack  # other configuration (gpsd's own port and message set-up): taken
        return b""
