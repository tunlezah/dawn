from __future__ import annotations

from datetime import date

from dawn_core.alarms.holidays import HolidayCalendar


def test_nsw_public_holidays_2026() -> None:
    cal = HolidayCalendar("NSW")
    assert cal.is_holiday(date(2026, 1, 26))  # Australia Day
    assert cal.is_holiday(date(2026, 10, 5))  # Labour Day
    assert cal.is_holiday(date(2026, 6, 8))  # King's Birthday
    assert not cal.is_holiday(date(2026, 10, 6))
    assert cal.name(date(2026, 4, 25)) == "ANZAC Day"


def test_regional_only_requires_scope() -> None:
    statewide = HolidayCalendar("QLD", "statewide")
    regional = HolidayCalendar("QLD", "include_regional")
    ekka = date(2026, 8, 12)  # Royal Queensland Show (Brisbane)
    assert not statewide.is_holiday(ekka)
    assert regional.is_holiday(ekka)
    assert any(r for _, _, r in regional.holidays_in(2026))
    assert statewide.is_holiday(date(2026, 5, 4))  # Labour Day QLD is statewide


def test_extra_and_exclusions() -> None:
    cal = HolidayCalendar("VIC", extra_dates=["2026-07-01"], exclude_names=["Grand Final"])
    assert cal.is_holiday(date(2026, 7, 1))
    assert not cal.is_holiday(date(2026, 9, 25))  # Friday before the AFL Grand Final excluded
    assert cal.is_holiday(date(2026, 11, 3))  # Melbourne Cup


def test_year_boundary_and_leap() -> None:
    cal = HolidayCalendar("ACT")
    assert cal.is_holiday(date(2028, 1, 26))
    assert not cal.is_holiday(date(2028, 2, 29))


def test_regional_days_come_from_the_regional_lists_of_newer_packages(monkeypatch) -> None:
    """Newer releases of `holidays` list the Ekka under "Brisbane", not under QLD; older ones under QLD by name.
    Either way it is a holiday only with include_regional, it is marked regional, and exclusions still apply."""
    from dawn_core.alarms import holidays as h

    ekka, labour = date(2026, 8, 12), date(2026, 5, 4)

    class NewAU(dict):
        subdivisions = ("QLD", "Brisbane")

        def __init__(self, subdiv: str, years: int):
            super().__init__({labour: "Labour Day"})
            if subdiv == "Brisbane":
                self[ekka] = "The Royal Queensland Show"

    class OldAU(dict):
        subdivisions = ("QLD",)

        def __init__(self, subdiv: str, years: int):
            super().__init__({labour: "Labour Day"})
            if subdiv == "QLD":
                self[ekka] = "The Royal Queensland Show"

    for fake in (NewAU, OldAU):
        monkeypatch.setattr(h._holidays, "AU", fake)
        h._calendar.cache_clear()
        h._regional.cache_clear()
        assert not h.HolidayCalendar("QLD", "statewide").is_holiday(ekka), fake.__name__
        regional = h.HolidayCalendar("QLD", "include_regional")
        assert regional.is_holiday(ekka) and regional.is_holiday(labour), fake.__name__
        assert [(d, r) for d, _, r in regional.holidays_in(2026)] == [(labour, False), (ekka, True)], fake.__name__
        assert not h.HolidayCalendar("QLD", "include_regional", exclude_names=["queensland show"]).is_holiday(ekka)
        assert not h.HolidayCalendar("NSW", "include_regional").is_holiday(ekka)  # another state's regional day
    h._calendar.cache_clear()
    h._regional.cache_clear()
