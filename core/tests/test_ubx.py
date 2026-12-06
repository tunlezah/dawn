"""UBX framing (timesync/ubx.py): frame bytes and Fletcher checksums, the stream splitter, CFG-TP5, MON-VER."""

from __future__ import annotations

import struct

import pytest

from dawn_core.timesync import ubx
from dawn_core.timesync.ubx import Splitter, Tp5, UbxMsg


def fletcher(data: bytes) -> bytes:
    """The algorithm as the receiver descriptions print it (§32.4 of UBX-13003221), written out separately."""
    ck_a = ck_b = 0
    for x in data:
        ck_a = (ck_a + x) % 256
        ck_b = (ck_b + ck_a) % 256
    return bytes([ck_a, ck_b])


# ---- frames and checksums --------------------------------------------------------------------------------------------
def test_poll_frames_are_the_documented_bytes() -> None:
    # CFG-TP5 poll for timepulse 0: no payload. MON-VER poll: the well-known b5 62 0a 04 00 00 0e 34.
    assert ubx.poll_tp5() == bytes.fromhex("b562 0631 0000 37ab")
    assert ubx.poll_mon_ver() == bytes.fromhex("b562 0a04 0000 0e34")


def test_set_frames_for_both_generations() -> None:
    off7 = ubx.tp5_default(7).turned_off(0)
    off8 = ubx.tp5_default(8).turned_off(1)
    f7, f8 = ubx.set_tp5(off7), ubx.set_tp5(off8)
    assert len(f7) == len(f8) == 8 + 32
    assert f7[:6] == bytes.fromhex("b562 0631 2000")  # class 0x06, id 0x31, length 32 little-endian
    # tpIdx 0, version 0 (u-blox 7: reserved), cable delay 50 ns, 1 s periods, both pulse lengths 0, flags 0xF7 & ~active
    assert f7 == bytes.fromhex(
        "b562 0631 2000"
        "00 00 0000 3200 0000 40420f00 40420f00 00000000 00000000 00000000 f6000000"
        "a147"
    )
    assert f8[6:8] == bytes([0, 1])  # u-blox 8 (protocol 16+): version 0x01
    assert f8[-2:] == bytes.fromhex("2266")
    for f in (f7, f8, ubx.poll_tp5(), ubx.poll_mon_ver()):
        assert f[-2:] == fletcher(f[2:-2])
        assert ubx.parse_frame(f) is not None


def test_ack_and_nak_frames() -> None:
    ack = ubx.frame(ubx.CLS_ACK, ubx.ID_ACK_ACK, bytes([0x06, 0x31]))
    nak = ubx.frame(ubx.CLS_ACK, ubx.ID_ACK_NAK, bytes([0x06, 0x31]))
    assert ack == bytes.fromhex("b562 0501 0200 0631 3f68")
    assert nak == bytes.fromhex("b562 0500 0200 0631 3e63")
    a, n = ubx.parse_frame(ack), ubx.parse_frame(nak)
    assert a is not None and n is not None
    assert ubx.ack_for(a, 0x06, 0x31) is True and ubx.ack_for(n, 0x06, 0x31) is False
    assert ubx.ack_for(a, 0x06, 0x01) is None  # an ACK for another message is not ours
    assert ubx.is_tp5_ack(a) and ubx.is_tp5_ack(n) and not ubx.is_tp5_reply(a) and ubx.is_tp5_reply(n)


def test_parse_frame_rejects_bad_checksum_length_and_sync() -> None:
    good = ubx.poll_tp5()
    assert ubx.parse_frame(good) == UbxMsg(0x06, 0x31, b"")
    assert ubx.parse_frame(good[:-1] + bytes([good[-1] ^ 1])) is None
    assert ubx.parse_frame(good + b"\0") is None
    assert ubx.parse_frame(b"\xb5\x63" + good[2:]) is None
    assert ubx.parse_frame(b"") is None


def test_gpsd_hex_lines() -> None:
    ack = ubx.frame(ubx.CLS_ACK, ubx.ID_ACK_ACK, bytes([0x06, 0x31]))
    assert ubx.from_hex(ack.hex() + "\r\n") == UbxMsg(0x05, 0x01, b"\x06\x31")
    assert ubx.from_hex(ack.hex().upper()) is not None
    assert ubx.from_hex("$GPRMC,083559.00,A,4717.11437,N,00833.91522,E,0.004,77.52,091202,,,A*57") is None
    assert ubx.from_hex('{"class":"ACK"}') is None
    assert ubx.from_hex("b5620501") is None


# ---- the stream splitter ---------------------------------------------------------------------------------------------
GGA = b"$GPGGA,092725.00,4717.11399,N,00833.91590,E,1,08,1.01,499.6,M,48.0,M,,*5B\r\n"
RMC = b"$GPRMC,083559.00,A,4717.11437,N,00833.91522,E,0.004,77.52,091202,,,A*57\r\n"


def test_splitter_separates_sentences_and_frames_in_any_chunking() -> None:
    ack = ubx.frame(ubx.CLS_ACK, ubx.ID_ACK_ACK, bytes([0x06, 0x31]))
    tp5 = ubx.frame(ubx.CLS_CFG, ubx.ID_CFG_TP5, ubx.tp5_default(7).pack())
    stream = GGA + tp5 + ack + RMC
    want = [GGA.decode().strip(), UbxMsg(6, 0x31, ubx.tp5_default(7).pack()), UbxMsg(5, 1, b"\x06\x31"), RMC.decode().strip()]
    assert Splitter().feed(stream) == want
    for size in (1, 2, 3, 7, 13):
        s, got = Splitter(), []
        for i in range(0, len(stream), size):
            got += s.feed(stream[i:i + size])
        assert got == want, size


def test_splitter_payload_with_newline_and_dollar_is_still_one_frame() -> None:
    payload = b"\n$\n\xb5b$GP"
    f = ubx.frame(0x0A, 0x04, payload + b"\0" * (40 - len(payload)))
    assert Splitter().feed(RMC + f + GGA) == [RMC.decode().strip(), UbxMsg(0x0A, 0x04, payload + b"\0" * (40 - len(payload))), GGA.decode().strip()]


def test_splitter_recovers_from_noise_cut_lines_and_bad_frames() -> None:
    ack = ubx.frame(ubx.CLS_ACK, ubx.ID_ACK_ACK, bytes([0x06, 0x31]))
    bad = ack[:-1] + bytes([ack[-1] ^ 0xFF])
    stream = b"\x00\xffgarbage" + b"$GPGGA,0927" + ack + bad + b"\xb5\x62\xff\xff" + RMC
    assert Splitter().feed(stream) == [UbxMsg(5, 1, b"\x06\x31"), RMC.decode().strip()]


def test_splitter_waits_for_the_rest_of_a_frame() -> None:
    ack = ubx.frame(ubx.CLS_ACK, ubx.ID_ACK_NAK, bytes([0x06, 0x31]))
    s = Splitter()
    assert s.feed(ack[:1]) == []
    assert s.feed(ack[1:5]) == []
    assert s.feed(ack[5:]) == [UbxMsg(5, 0, b"\x06\x31")]


# ---- CFG-TP5 ---------------------------------------------------------------------------------------------------------
def test_tp5_round_trip_and_layout() -> None:
    t = Tp5(tp_idx=0, version=1, ant_cable_delay=-3, rf_group_delay=7, freq_period=500_000, freq_period_lock=1_000_000, pulse_len=1,
            pulse_len_lock=100_000, user_delay=-20, flags=0x77)
    raw = t.pack()
    assert len(raw) == 32 and Tp5.unpack(raw) == t
    assert struct.unpack_from("<I", raw, 28)[0] == 0x77 and raw[1] == 1
    assert Tp5.unpack(raw[:31]) is None


def test_turned_off_clears_active_and_pulse_lengths_and_keeps_the_rest() -> None:
    on = ubx.tp5_default(7)
    assert on.active and on.pulses(locked=True) and not on.pulses(locked=False)  # the LED blinks only with a fix
    off = on.turned_off(0)
    assert not off.active and off.pulse_len == 0 and off.pulse_len_lock == 0 and off.tp_idx == 0
    assert not off.pulses(locked=True) and not off.pulses(locked=False)
    assert (off.freq_period, off.ant_cable_delay, off.flags | ubx.TP5_ACTIVE) == (on.freq_period, on.ant_cable_delay, on.flags)
    assert off.turned_off(0) == off
    assert on.with_version(1).settings() == on.settings() and on.with_version(1) != on


def test_defaults_per_generation() -> None:
    assert ubx.tp5_default(7).flags == 0xF7 and ubx.tp5_default(7).version == 0  # u-blox 7: GPS time grid
    assert ubx.tp5_default(8).flags == 0x77 and ubx.tp5_default(8).version == 1  # u-blox 8: UTC grid
    assert ubx.tp5_default(None) == ubx.tp5_default(7)


# ---- which receiver --------------------------------------------------------------------------------------------------
def mon_ver(sw: str, hw: str, *ext: str) -> bytes:
    return sw.encode().ljust(30, b"\0") + hw.encode().ljust(10, b"\0") + b"".join(e.encode().ljust(30, b"\0") for e in ext)


def test_mon_ver_and_generation() -> None:
    v = ubx.parse_mon_ver(mon_ver("1.00 (59842)", "00070000", "PROTVER 14.00", "GPS;SBAS;GLO;QZSS"))
    assert v == ubx.MonVer("1.00 (59842)", "00070000", ("PROTVER 14.00", "GPS;SBAS;GLO;QZSS"))
    assert ubx.generation_from_hw(v.hw) == 7 and ubx.protocol_version(",".join(v.extensions)) == 14.0
    assert ubx.generation_from_hw("00080000") == 8 and ubx.generation_from_hw("00040007") is None
    assert ubx.parse_mon_ver(b"\0" * 39) is None and ubx.parse_mon_ver(b"\0" * 41) is None
    assert ubx.protocol_version("FWVER=SPG 3.01,PROTVER=18.00,GPS;GLO") == 18.0 and ubx.protocol_version("GPS") is None


@pytest.mark.parametrize(("vid", "pid", "gen"), [("1546", "01a7", 7), ("1546", "01A8", 8), ("1546", "01a9", None), ("0bda", "01a7", None), (None, None, None)])
def test_generation_from_usb(vid, pid, gen) -> None:
    assert ubx.generation_from_usb(vid, pid) == gen


def test_gpsd_subtype() -> None:
    assert ubx.parse_gpsd_subtype("SW 1.00 (59842),HW 00070000") == ("1.00 (59842)", "00070000")
    assert ubx.parse_gpsd_subtype("SW ROM CORE 3.01 (107888),HW 00080000") == ("ROM CORE 3.01 (107888)", "00080000")
    assert ubx.parse_gpsd_subtype(None) == (None, None)


@pytest.mark.parametrize(("gen", "protver", "byte"), [(7, None, 0), (7, 14.0, 0), (8, None, 1), (8, 15.0, 0), (8, 18.0, 1), (None, None, 0)])
def test_version_byte(gen, protver, byte) -> None:
    assert ubx.version_byte(gen, protver) == byte
