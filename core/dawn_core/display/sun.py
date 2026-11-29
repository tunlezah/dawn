"""Sunrise/sunset and the sun's height via astral for the current position."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from astral import LocationInfo
from astral.sun import elevation, sun

SUNSET_ELEVATION = -0.833  # degrees: the sun's centre at sunrise and sunset (refraction and its radius)
DAY_ELEVATION = 6.0  # ...and from here up, full day for the brightness


def sun_times(lat: float, lon: float, day: date, tz: ZoneInfo, elevation_m: float = 0.0) -> dict[str, datetime]:
    loc = LocationInfo(latitude=lat, longitude=lon)
    obs = loc.observer
    obs.elevation = elevation_m
    try:
        s = sun(obs, date=day, tzinfo=tz)
    except ValueError:  # polar day/night
        base = datetime.combine(day, datetime.min.time(), tzinfo=tz)
        return {"dawn": base + timedelta(hours=6), "sunrise": base + timedelta(hours=6), "sunset": base + timedelta(hours=18), "dusk": base + timedelta(hours=18)}
    return {"dawn": s["dawn"], "sunrise": s["sunrise"], "sunset": s["sunset"], "dusk": s["dusk"]}


def next_sunrise(lat: float, lon: float, now: datetime, tz: ZoneInfo, elevation_m: float = 0.0) -> datetime:
    today = sun_times(lat, lon, now.date(), tz, elevation_m)["sunrise"]
    if today > now:
        return today
    return sun_times(lat, lon, now.date() + timedelta(days=1), tz, elevation_m)["sunrise"]


def solar_elevation(lat: float, lon: float, when: datetime, elevation_m: float = 0.0) -> float:
    """The sun's geometric height above the horizon in degrees at `when` (aware): SUNSET_ELEVATION at sunset and
    sunrise exactly, as astral defines them (the refraction is in that -0.833°)."""
    obs = LocationInfo(latitude=lat, longitude=lon).observer
    obs.elevation = elevation_m
    try:
        return float(elevation(obs, when, with_refraction=False))
    except (ValueError, ArithmeticError):
        return 0.0


def twilight_level(sun_elevation: float, day: float, night: float) -> float:
    """Brightness without a light sensor: `day` with the sun DAY_ELEVATION or more up, easing (smoothstep) down to
    `night` at sunset, and `night` below it; the same in the morning."""
    x = (sun_elevation - SUNSET_ELEVATION) / (DAY_ELEVATION - SUNSET_ELEVATION)
    x = min(1.0, max(0.0, x))
    return night + (day - night) * x * x * (3 - 2 * x)
