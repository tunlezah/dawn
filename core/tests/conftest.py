from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ["DAWN_SIM"] = "1"


@pytest.fixture()
def tmp_config(tmp_path: Path) -> Path:
    p = tmp_path / "config.yaml"
    p.write_text(
        "general:\n  timezone: Australia/Sydney\n  data_dir: %s\n  runtime_dir: %s\n"
        "audio:\n  backend: sim\ndisplay:\n  backlight:\n    driver: sim\n  lux_sensor:\n    driver: sim\n"
        "  sleep:\n    enabled: false\n"  # on by default; off here so face-mode tests do not depend on the hour
        "inputs:\n  pin_factory: mock\ntime_sources:\n  gps:\n    source: sim\nsystem:\n  watchdog: false\n"
        "power:\n  cool_mode: \"off\"\n  dab_standby: false\n"  # auto depends on the month; tests turn them on themselves
        # nothing here may reach a simulator left running by `make sim` (its long polls outlive a test's event loop)
        "sim:\n  hub_url: http://127.0.0.1:9\ndab:\n  welle_url: http://127.0.0.1:9\n"
        # nor a dawn-timed running on the machine (on the clock itself, its status file is real and the supervisor
        # would judge it stale against a test's jumping clock)
        "diagnostics:\n  timed_status_file: %s\n"
        # nor the weather service on the internet: it fetched as each test's dawn-core started (the sceptic, round Z:
        # "429 Too Many Requests" from api.open-meteo.com in a run of the suite); tests of the weather set it themselves
        "weather:\n  provider: none\n"
        % (tmp_path / "data", tmp_path / "run", tmp_path / "run" / "dawn-timed-status.json")
    )
    os.environ["DAWN_DATA_DIR"] = str(tmp_path / "data")
    os.environ["DAWN_RUNTIME_DIR"] = str(tmp_path / "run")
    return p


@pytest.fixture(autouse=True)
def _no_weather_service_on_the_internet(monkeypatch):
    """No test reaches the weather service on the internet (api.open-meteo.com), whatever settings its dawn-core ends
    up with: the weather service finds itself offline (the sceptic, round AA: a test restoring empty settings put
    the default provider back, and its dawn-core fetched the weather; the tests' config alone could not stop that)."""
    from dawn_core.weather import service

    async def offline(self) -> bool:
        return False
    monkeypatch.setattr(service.WeatherService, "_online", offline)


@pytest.fixture(autouse=True)
def _loops_driven_by_hand(request, monkeypatch):
    """Many tests cancel a service's loop and drive it by hand; the heartbeat's liveness repair would start it again
    under them. Off here, except for tests marked `liveness`, which exercise it."""
    if request.node.get_closest_marker("liveness"):
        return
    from dawn_core.liveness import Liveness

    async def no_repair(self, now=None):
        return []

    monkeypatch.setattr(Liveness, "repair", no_repair)


def pytest_configure(config):
    config.addinivalue_line("markers", "liveness: the heartbeat restarts dead loops (dawn_core.liveness) in this test")
