"""UBX, u-blox's binary protocol: just enough of it to switch the receiver's time pulse (and with it the LED) off and on.

A frame is 0xB5 0x62, class, id, payload length (U2, little-endian), payload, CK_A CK_B. The checksum is the 8-bit
Fletcher algorithm over class, id, length and payload (u-blox 8 / M8 Receiver Description UBX-13003221 §32.4; the
same in the u-blox 7 Receiver Description GPS.G7-SW-12001).

UBX-CFG-TP5 (0x06 0x31), 32 bytes, the same layout on both generations:

  0 U1 tpIdx       1 U1 version (u-blox 7: reserved0)   2 U2 reserved   4 I2 antCableDelay   6 I2 rfGroupDelay
  8 U4 freqPeriod  12 U4 freqPeriodLock  16 U4 pulseLenRatio  20 U4 pulseLenRatioLock  24 I4 userConfigDelay  28 X4 flags

flags bit 0 is `active`. Byte 1 is reserved (0) on u-blox 7 (protocol 14); on u-blox 8 it is the message version:
0x00 for protocol 15, 0x01 for protocol 16 to 23. Sending a payload with an empty length (or just tpIdx) polls the
setting; a set is answered with UBX-ACK-ACK (0x05 0x01) or UBX-ACK-NAK (0x05 0x00) carrying the class and id.

Nothing here does I/O: the receiver is reached through gpsd or the serial port (see gps.py and timepulse.py).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, replace

SYNC = b"\xb5\x62"
HEADER_LEN = 6  # sync, class, id, length
MAX_PAYLOAD = 1024  # longer than any message we exchange: a "length" above this is a false sync, not a frame
MAX_NMEA = 128  # NMEA 0183 allows 82 characters; anything this long without a line end is noise

CLS_ACK, ID_ACK_NAK, ID_ACK_ACK = 0x05, 0x00, 0x01
CLS_CFG, ID_CFG_TP5 = 0x06, 0x31
CLS_MON, ID_MON_VER = 0x0A, 0x04

TP5_FORMAT = "<BBHhhIIIIiI"
TP5_LEN = struct.calcsize(TP5_FORMAT)  # 32
TP5_ACTIVE = 0x01
TP5_LOCKED_OTHER_SET = 0x04

# USB product ids of u-blox's own USB interface (vendor 1546). 01a7 is the u-blox 7 (Dawn's udev rule); 01a8 is the
# u-blox 8 / M8 (the M8 description lists it as UBX-CFG-USB's default productID).
UBLOX_VID = "1546"
USB_GENERATION = {"01a7": 7, "01a8": 8}


def checksum(data: bytes) -> tuple[int, int]:
    """8-bit Fletcher over `data` (class, id, length and payload): (CK_A, CK_B)."""
    a = b = 0
    for byte in data:
        a = (a + byte) & 0xFF
        b = (b + a) & 0xFF
    return a, b


def frame(cls: int, id_: int, payload: bytes = b"") -> bytes:
    """A complete UBX frame, ready to write to the receiver."""
    if len(payload) > 0xFFFF:
        raise ValueError("UBX payload too long")
    body = bytes((cls, id_)) + struct.pack("<H", len(payload)) + payload
    return SYNC + body + bytes(checksum(body))


@dataclass(frozen=True)
class UbxMsg:
    cls: int
    id: int
    payload: bytes = b""

    def is_(self, cls: int, id_: int) -> bool:
        return self.cls == cls and self.id == id_

    @property
    def name(self) -> str:
        return NAMES.get((self.cls, self.id), f"UBX {self.cls:02x} {self.id:02x}")

    def __str__(self) -> str:
        return f"{self.name} ({len(self.payload)} bytes)"


NAMES = {(CLS_ACK, ID_ACK_ACK): "ACK-ACK", (CLS_ACK, ID_ACK_NAK): "ACK-NAK", (CLS_CFG, ID_CFG_TP5): "CFG-TP5", (CLS_MON, ID_MON_VER): "MON-VER"}


def parse_frame(data: bytes) -> UbxMsg | None:
    """Exactly one complete frame with a good checksum, or None."""
    if len(data) < HEADER_LEN + 2 or data[:2] != SYNC:
        return None
    (length,) = struct.unpack_from("<H", data, 4)
    if len(data) != HEADER_LEN + length + 2:
        return None
    if bytes(checksum(data[2:HEADER_LEN + length])) != data[HEADER_LEN + length:]:
        return None
    return UbxMsg(data[2], data[3], bytes(data[HEADER_LEN:HEADER_LEN + length]))


def from_hex(line: str) -> UbxMsg | None:
    """A UBX packet as gpsd hex-dumps it to a `"raw":1` watcher (the whole frame, sync bytes included), or None for
    anything else on that stream (NMEA sentences, JSON replies, a packet that is not UBX)."""
    s = line.strip()
    if len(s) < 16 or len(s) % 2:
        return None
    try:
        data = bytes.fromhex(s)
    except ValueError:
        return None
    return parse_frame(data)


class Splitter:
    """Separates one receiver byte stream into NMEA sentences (str) and UBX frames (UbxMsg).

    A serial port carries both once UBX has been sent: replies are binary frames between the text sentences. Bytes
    that fit neither (line noise, a frame with a bad checksum, the tail of a sentence cut short) are dropped, and it
    finds its footing again at the next `$` or sync."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[str | UbxMsg]:
        self._buf += data
        out: list[str | UbxMsg] = []
        buf = self._buf
        while buf:
            dollar, sync = buf.find(b"$"), buf.find(SYNC)
            starts = [i for i in (dollar, sync) if i >= 0]
            if not starts:
                # keep a trailing 0xB5: it may be the first half of a sync
                del buf[: len(buf) - 1 if buf[-1] == SYNC[0] else len(buf)]
                break
            start = min(starts)
            del buf[:start]
            if buf[:2] == SYNC:
                if len(buf) < HEADER_LEN:
                    break
                (length,) = struct.unpack_from("<H", buf, 4)
                if length > MAX_PAYLOAD:
                    del buf[:1]  # not a frame
                    continue
                end = HEADER_LEN + length + 2
                if len(buf) < end:
                    break
                msg = parse_frame(bytes(buf[:end]))
                if msg is None:
                    del buf[:1]  # bad checksum: a false sync, or a damaged frame
                    continue
                out.append(msg)
                del buf[:end]
                continue
            # an NMEA sentence: up to its line end, unless another sentence or a frame starts first (a cut-short line)
            nl = buf.find(b"\n")
            nxt = [i for i in (buf.find(b"$", 1), buf.find(SYNC, 1)) if i >= 0]
            cut = min(nxt) if nxt else -1
            if nl < 0:
                if cut >= 0:
                    del buf[:cut]
                    continue
                if len(buf) > MAX_NMEA:
                    del buf[:1]
                    continue
                break
            if 0 <= cut < nl:
                del buf[:cut]
                continue
            out.append(buf[: nl + 1].decode("ascii", errors="ignore").strip())
            del buf[: nl + 1]
        return out


# ---- acknowledgements --------------------------------------------------------------------------------------------
def ack_for(msg: UbxMsg, cls: int, id_: int) -> bool | None:
    """True for an ACK-ACK of (cls, id), False for an ACK-NAK of it, None for any other message."""
    if msg.cls != CLS_ACK or len(msg.payload) < 2 or msg.payload[0] != cls or msg.payload[1] != id_:
        return None
    if msg.id == ID_ACK_ACK:
        return True
    if msg.id == ID_ACK_NAK:
        return False
    return None


def is_tp5_ack(msg: UbxMsg) -> bool:
    return ack_for(msg, CLS_CFG, ID_CFG_TP5) is not None


def is_tp5_reply(msg: UbxMsg) -> bool:
    """The answer to a CFG-TP5 poll (the setting itself), or a NAK refusing the poll."""
    return (msg.is_(CLS_CFG, ID_CFG_TP5) and len(msg.payload) == TP5_LEN) or ack_for(msg, CLS_CFG, ID_CFG_TP5) is False


# ---- CFG-TP5 -----------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Tp5:
    tp_idx: int = 0
    version: int = 0
    reserved: int = 0
    ant_cable_delay: int = 50
    rf_group_delay: int = 0
    freq_period: int = 1_000_000
    freq_period_lock: int = 1_000_000
    pulse_len: int = 0
    pulse_len_lock: int = 100_000
    user_delay: int = 0
    flags: int = 0xF7

    @classmethod
    def unpack(cls, payload: bytes) -> Tp5 | None:
        if len(payload) != TP5_LEN:
            return None
        return cls(*struct.unpack(TP5_FORMAT, payload))

    def pack(self) -> bytes:
        return struct.pack(TP5_FORMAT, self.tp_idx, self.version, self.reserved, self.ant_cable_delay, self.rf_group_delay, self.freq_period,
                           self.freq_period_lock, self.pulse_len, self.pulse_len_lock, self.user_delay, self.flags)

    @property
    def active(self) -> bool:
        return bool(self.flags & TP5_ACTIVE)

    def pulses(self, locked: bool = True) -> bool:
        """Does it put out a pulse (light the LED) with GPS time `locked` or not?"""
        if not self.active:
            return False
        use_lock = locked and bool(self.flags & TP5_LOCKED_OTHER_SET)
        return (self.pulse_len_lock if use_lock else self.pulse_len) > 0

    def settings(self) -> tuple[int, ...]:
        """Everything but the version/reserved bytes, to tell whether two settings are the same."""
        return (self.tp_idx, self.ant_cable_delay, self.rf_group_delay, self.freq_period, self.freq_period_lock, self.pulse_len,
                self.pulse_len_lock, self.user_delay, self.flags)

    def with_version(self, version: int) -> Tp5:
        return replace(self, version=version & 0xFF, reserved=0)

    def turned_off(self, version: int) -> Tp5:
        """This setting with the time pulse disabled: timepulse 0, `active` cleared and both pulse lengths 0 (so no
        pulse even if a receiver ignored the flag). The rest is kept, so restoring "on" changes nothing else."""
        return replace(self, tp_idx=0, version=version & 0xFF, reserved=0, pulse_len=0, pulse_len_lock=0, flags=self.flags & ~TP5_ACTIVE)

    def describe(self) -> str:
        return (f"{'active' if self.active else 'inactive'}, pulse {self.pulse_len} us ({self.pulse_len_lock} us locked) every "
                f"{self.freq_period} us, flags 0x{self.flags:x}, version {self.version}")


def tp5_default(generation: int | None) -> Tp5:
    """The factory TIMEPULSE setting: u-blox 7 (receiver description B.17) has GPS time as its grid (flags 0xF7); u-blox 8
    (C.20, SPG 2.xx and 3.xx) UTC (0x77). Both: 1 s period, no pulse until locked to GPS time, then 100 ms."""
    if generation is not None and generation >= 8:
        return Tp5(version=1, flags=0x77)
    return Tp5(version=0, flags=0xF7)


def poll_tp5() -> bytes:
    """Poll the setting of timepulse 0 (an empty payload)."""
    return frame(CLS_CFG, ID_CFG_TP5)


def set_tp5(tp5: Tp5) -> bytes:
    return frame(CLS_CFG, ID_CFG_TP5, tp5.pack())


def poll_mon_ver() -> bytes:
    return frame(CLS_MON, ID_MON_VER)


# ---- which receiver ------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class MonVer:
    sw: str
    hw: str
    extensions: tuple[str, ...] = ()


def _cstr(b: bytes) -> str:
    return b.split(b"\0", 1)[0].decode("ascii", errors="ignore").strip()


def parse_mon_ver(payload: bytes) -> MonVer | None:
    """UBX-MON-VER: 30 bytes of software version, 10 of hardware version, then 30 bytes per extension."""
    if len(payload) < 40 or (len(payload) - 40) % 30:
        return None
    ext = tuple(e for e in (_cstr(payload[i:i + 30]) for i in range(40, len(payload), 30)) if e)
    return MonVer(_cstr(payload[:30]), _cstr(payload[30:40]), ext)


def generation_from_usb(vid: str | None, pid: str | None) -> int | None:
    if (vid or "").lower() != UBLOX_VID:
        return None
    return USB_GENERATION.get((pid or "").lower())


def generation_from_hw(hw: str | None) -> int | None:
    """MON-VER's hardware version: 00070000 is a u-blox 7, 00080000 a u-blox 8 / M8."""
    hw = (hw or "").strip()
    if hw.startswith("0007"):
        return 7
    if hw.startswith("0008"):
        return 8
    return None


def protocol_version(text: str | None) -> float | None:
    """"PROTVER 14.00" or "PROTVER=18.00", as MON-VER's extensions (and gpsd's subtype1) carry it."""
    if not text:
        return None
    for part in text.replace(";", ",").split(","):
        p = part.strip().upper()
        if p.startswith("PROTVER"):
            try:
                return float(p[7:].strip(" =:"))
            except ValueError:
                return None
    return None


def parse_gpsd_subtype(subtype: str | None) -> tuple[str | None, str | None]:
    """gpsd's DEVICE `subtype` for a u-blox is MON-VER: "SW 1.00 (59842),HW 00070000" -> ("1.00 (59842)", "00070000")."""
    sw = hw = None
    for part in (subtype or "").split(","):
        p = part.strip()
        if p.startswith("SW "):
            sw = p[3:].strip()
        elif p.startswith("HW "):
            hw = p[3:].strip()
    return sw, hw


def version_byte(generation: int | None, protver: float | None) -> int:
    """The CFG-TP5 version byte to send when the receiver has not told us (a poll answered with its own setting does):
    0x01 from protocol 16 on, 0x00 before (u-blox 7 is protocol 14 and has a reserved 0 there; early u-blox 8 firmware
    is protocol 15). Without a protocol version, by generation."""
    if protver is not None:
        return 1 if protver >= 16 else 0
    return 1 if generation is not None and generation >= 8 else 0


def generation_name(generation: int | None) -> str:
    return f"u-blox {generation}" if generation else "u-blox receiver"
