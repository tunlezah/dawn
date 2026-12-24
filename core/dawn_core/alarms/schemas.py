from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

from ..texts import Label, Short, Source

Repeat = Literal["once", "weekdays", "weekends", "daily", "custom"]


class AlarmIn(BaseModel):
    # (a label, a source and the days of no more than a clock shows: an alarm's are in every state sent, several times
    # a second, and days are read at every tick; security review, round Y: labels of 60 KB, and days of 1.9 MB, were
    # taken; round Z: sources had no bound, and 200 emoji were 2,400 bytes as sent: texts are bounded as sent, texts.py)
    label: Label = "Alarm"
    enabled: bool = True
    time: str = "06:30"
    repeat: Repeat = "weekdays"
    days: list[int] = Field(default_factory=list, max_length=7)
    skip_public_holidays: bool = False
    holiday_region: Short | None = None
    holiday_scope: Literal["statewide", "include_regional"] | None = None
    source: Source = "chime:gentle_bell"
    volume: int = Field(70, ge=1, le=100)
    ramp_seconds: int = Field(60, ge=0, le=600)
    snooze_minutes: int = Field(9, ge=1, le=60)
    fallback_after_s: int = Field(15, ge=3, le=120)
    max_ring_minutes: int = Field(60, ge=1, le=60, description="Stop this long after the first sound, snoozes included (an hour at most).")
    skip_next: bool = False
    light_wake: bool = False
    light_wake_minutes: int = Field(10, ge=1, le=60)

    @field_validator("time")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        h, m = v.split(":")
        if not (0 <= int(h) <= 23 and 0 <= int(m) <= 59):
            raise ValueError("time must be HH:MM")
        return f"{int(h):02d}:{int(m):02d}"

    @field_validator("max_ring_minutes", mode="before")
    @classmethod
    def _at_most_an_hour(cls, v: object) -> object:
        # an alarm saved before the hour's limit (up to 180) reads as what now rings: 60
        return 60 if isinstance(v, int) and not isinstance(v, bool) and v > 60 else v

    @field_validator("days")
    @classmethod
    def _days(cls, v: list[int]) -> list[int]:
        if any(d < 0 or d > 6 for d in v):
            raise ValueError("days must be 0..6 (Mon..Sun)")
        return sorted(set(v))


class AlarmOut(AlarmIn):
    # (what is shown of an alarm is what is kept, bounded or not: one kept from before the bounds is shown, and its
    # label shortened when it is next saved; the sceptic, round Z: shown as a problem, its next_at with it)
    label: str = "Alarm"
    source: str = "chime:gentle_bell"
    holiday_region: str | None = None
    id: int
    next_at: str | None = None
    last_fired_occurrence: str | None = None
    problem: str | None = None  # why the engine cannot evaluate this row (it will not ring until edited)
    # a fingerprint of the alarm's settings (everything in AlarmIn): a client that read this version sends it back as
    # If-Match on PUT or DELETE, and a change made meanwhile by someone else (the web page, the face, the engine
    # switching a one-off alarm off) is refused with 412 instead of being overwritten unseen
    version: str = ""


class TestRingIn(BaseModel):
    source: Source = "chime:gentle_bell"
    label: Label = "Test"
    volume: int = Field(60, ge=1, le=100)
    ramp_seconds: int = Field(0, ge=0, le=600)


class LeaveIn(BaseModel):
    until: str | None = None  # YYYY-MM-DD


class TimerIn(BaseModel):
    minutes: int = Field(ge=1, le=600)
