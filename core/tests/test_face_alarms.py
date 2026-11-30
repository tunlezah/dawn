"""Alarm management on the face (web/src/face/alarms/): what core does for it.

- An alarm carries a `version` (a fingerprint of its settings); PUT and DELETE with If-Match refuse a change made
  meanwhile by someone else (412, with the alarm as it is now) instead of overwriting it; without If-Match nothing
  changed for the control UI.
- `face.alarms_open`: opened from the menu, closed by Back or after inputs.alarms_timeout_s untouched, never opened
  over a ring, held open (not timed out) while a ring is on top of it; sleep mode and heat protection leave it alone.
- The encoder: while it is open and nothing rings, its turns, push and hold go to the face as `nav` messages instead
  of the volume, the next preset and the nap picker; a ring takes the knob back at once; with no face to take them the
  knob keeps its own jobs.
- Alarms made this way are core's own: saved before the answer, there after a restart, rung by the engine; an edit to
  one alarm does not disturb another that rings.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from dawn_core.alarms.schemas import AlarmIn
from dawn_core.alarms.service import AlarmService, alarm_version
from dawn_core.app import create_app
from dawn_core.config import ConfigManager
from dawn_core.face.service import FaceService
from dawn_core.inputs.controller import InputController
from dawn_core.inputs.service import InputService
from tests.test_input_controller import Rec

SYD = ZoneInfo("Australia/Sydney")
BEFORE = datetime(2026, 10, 1, 12, 0, tzinfo=SYD)
WORK = {"label": "Work", "time": "06:30", "repeat": "weekdays", "source": "chime:birds", "volume": 55, "ramp_seconds": 0}


@pytest.fixture()
async def client(tmp_config):
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"}) as c:
            yield c, app.state.ctx


# ---- versions and If-Match ---------------------------------------------------------------------------------------------
async def test_an_alarm_has_a_version_that_follows_its_settings_only(client) -> None:
    c, ctx = client
    a = (await c.post("/api/alarms", json=WORK)).json()
    assert len(a["version"]) == 16
    r = await c.get(f"/api/alarms/{a['id']}")
    assert r.json()["version"] == a["version"] and r.headers["etag"] == f'"{a["version"]}"'
    # the state the face lists the alarms from carries the same version
    await asyncio.sleep(0.1)
    item = next(i for i in (await c.get("/api/state")).json()["alarms"]["items"] if i["id"] == a["id"])
    assert item["version"] == a["version"]
    svc: AlarmService = ctx.svc(AlarmService)
    # the engine's bookkeeping is not an edit...
    svc.patch(a["id"], last_fired_occurrence="2026-10-02T06:30:00+10:00")
    assert alarm_version(svc.get(a["id"])) == a["version"]
    # ...a setting is, wherever it was changed
    assert (await c.post(f"/api/alarms/{a['id']}/enabled", json={"enabled": False})).status_code == 200
    assert (await c.get(f"/api/alarms/{a['id']}")).json()["version"] != a["version"]


async def test_a_stale_edit_is_refused_and_the_current_alarm_comes_back(client) -> None:
    c, _ = client
    a = (await c.post("/api/alarms", json=WORK)).json()
    v1 = a["version"]
    # the web page changes it while the face has it open
    web = (await c.put(f"/api/alarms/{a['id']}", json={**WORK, "time": "07:00"})).json()
    assert web["version"] != v1
    # the face saves its own edit, made against v1: refused, nothing overwritten
    r = await c.put(f"/api/alarms/{a['id']}", json={**WORK, "label": "From the face"}, headers={"If-Match": f'"{v1}"'})
    assert r.status_code == 412
    detail = r.json()["detail"]
    assert detail["alarm"]["time"] == "07:00" and detail["alarm"]["version"] == web["version"]
    now = (await c.get(f"/api/alarms/{a['id']}")).json()
    assert now["label"] == "Work" and now["time"] == "07:00"
    # asked and answered "keep mine": saved against the version it now knows
    r = await c.put(f"/api/alarms/{a['id']}", json={**WORK, "label": "From the face"}, headers={"If-Match": f'"{web["version"]}"'})
    assert r.status_code == 200 and r.json()["label"] == "From the face" and r.json()["id"] == a["id"]
    # a weak or unquoted tag works too, and "*" means any version
    v = r.json()["version"]
    assert (await c.put(f"/api/alarms/{a['id']}", json={**WORK, "volume": 60}, headers={"If-Match": f'W/"{v}"'})).status_code == 200
    assert (await c.put(f"/api/alarms/{a['id']}", json={**WORK, "volume": 61}, headers={"If-Match": "*"})).status_code == 200
    # no If-Match (the control UI as it was): the last write wins, as it always has
    assert (await c.put(f"/api/alarms/{a['id']}", json={**WORK, "volume": 62})).status_code == 200
    # one alarm, not two
    assert len((await c.get("/api/alarms")).json()) == 1


async def test_an_edit_keeps_the_alarms_identity_and_what_was_not_changed(client) -> None:
    c, _ = client
    full = {**WORK, "skip_public_holidays": True, "holiday_region": "VIC", "holiday_scope": "include_regional", "light_wake": True,
            "light_wake_minutes": 20, "snooze_minutes": 12, "fallback_after_s": 30, "max_ring_minutes": 45}
    a = (await c.post("/api/alarms", json=full)).json()
    # the face sends back everything it read, with the one change
    body = {k: v for k, v in a.items() if k not in ("id", "next_at", "last_fired_occurrence", "problem", "version")}
    r = await c.put(f"/api/alarms/{a['id']}", json={**body, "time": "06:45"}, headers={"If-Match": a["version"]})
    b = r.json()
    assert b["id"] == a["id"] and b["time"] == "06:45"
    for k in ("holiday_region", "holiday_scope", "light_wake_minutes", "snooze_minutes", "fallback_after_s", "max_ring_minutes", "volume", "label"):
        assert b[k] == a[k], k


async def test_a_stale_delete_is_refused(client) -> None:
    c, _ = client
    a = (await c.post("/api/alarms", json=WORK)).json()
    await c.put(f"/api/alarms/{a['id']}", json={**WORK, "time": "05:00"})
    r = await c.delete(f"/api/alarms/{a['id']}", headers={"If-Match": a["version"]})
    assert r.status_code == 412 and r.json()["detail"]["alarm"]["time"] == "05:00"
    assert (await c.get(f"/api/alarms/{a['id']}")).status_code == 200
    cur = (await c.get(f"/api/alarms/{a['id']}")).json()["version"]
    assert (await c.delete(f"/api/alarms/{a['id']}", headers={"If-Match": cur})).status_code == 200
    assert (await c.delete(f"/api/alarms/{a['id']}", headers={"If-Match": cur})).status_code == 404


async def test_invalid_settings_are_refused(client) -> None:
    c, _ = client
    for bad in ({"time": "25:00"}, {"time": "6.30"}, {"days": [7], "repeat": "custom"}, {"volume": 0}, {"snooze_minutes": 0},
                {"ramp_seconds": 601}, {"fallback_after_s": 2}, {"light_wake_minutes": 61}, {"repeat": "fortnightly"}):
        r = await c.post("/api/alarms", json={**WORK, **bad})
        assert r.status_code == 422, bad
    assert (await c.get("/api/alarms")).json() == []


# ---- face.alarms_open ------------------------------------------------------------------------------------------------------
async def test_alarm_management_opens_from_the_menu_and_closes_to_the_face_as_it_was(client) -> None:
    c, ctx = client
    face: FaceService = ctx.svc(FaceService)
    await c.post("/api/face/menu", json={"open": True})
    r = (await c.post("/api/face/alarms", json={"open": True})).json()
    assert r == {"ok": True, "open": True}
    f = ctx.store.state.face
    assert f.alarms_open and not f.menu_open and f.wake_until is not None and f.mode == "standby"
    assert (await c.post("/api/face/alarms/activity")).json()["open"] is True
    # a tap that reaches core while it is open only keeps it open (the face handles its own touches)
    face.touch()
    assert f.alarms_open and not f.menu_open
    r = (await c.post("/api/face/alarms", json={"open": False})).json()
    assert r == {"ok": True, "open": False}
    assert not f.alarms_open and f.mode == "standby"
    assert (await c.post("/api/face/alarms/activity")).json()["open"] is False


async def test_it_closes_by_itself_when_forgotten_but_never_under_a_ring(client) -> None:
    c, ctx = client
    face: FaceService = ctx.svc(FaceService)
    f = ctx.store.state.face
    await c.post("/api/face/alarms", json={"open": True})
    timeout = ctx.config.inputs.alarms_timeout_s
    face._alarms_seen_at = ctx.store.now() - timedelta(seconds=timeout - 5)
    face._expire()
    assert f.alarms_open  # not yet
    # an alarm rings on top of it (here: a test ring from the Sound page): it waits under the ring, however long
    assert (await c.post("/api/alarms/test", json={"source": "chime:birds", "volume": 20})).status_code == 200
    face.recompute()  # (the state pump does this a moment later)
    assert ctx.store.state.alarms.ringing is not None and f.mode == "ringing"
    face._alarms_seen_at = ctx.store.now() - timedelta(seconds=timeout * 3)
    face._expire()
    assert f.alarms_open
    await c.post("/api/alarms/stop")
    face._expire()
    assert f.alarms_open  # its time started again when the ring ended
    face._alarms_seen_at = ctx.store.now() - timedelta(seconds=timeout + 1)
    face._expire()
    assert not f.alarms_open and f.mode == "standby"


async def test_it_does_not_open_over_a_ring(client) -> None:
    c, ctx = client
    await c.post("/api/alarms/test", json={"source": "chime:birds", "volume": 20})
    assert (await c.post("/api/face/alarms", json={"open": True})).json() == {"ok": False, "open": False}
    await c.post("/api/alarms/stop")


async def test_sleep_mode_and_heat_do_not_darken_it(client) -> None:
    c, ctx = client
    face: FaceService = ctx.svc(FaceService)
    st = ctx.store.state
    await c.post("/api/face/alarms", json={"open": True})
    st.face.wake_until = None
    st.display.sleep = True
    face.recompute()
    assert st.face.mode == "standby"  # the sleep clock waits until alarm management is closed
    st.power.heat = True
    face.recompute()
    assert st.face.mode == "standby"
    await c.post("/api/face/alarms", json={"open": False})
    assert st.face.mode == "sleep"
    st.power.heat = False
    st.display.sleep = False


# ---- the encoder -------------------------------------------------------------------------------------------------------------
class NavRec(Rec):
    def __init__(self, ringing: bool = False, nav: bool = True):
        super().__init__(ringing=ringing)
        self.nav = nav

    async def face_nav(self, action: str, steps: int = 0) -> bool:
        if self.nav:
            self.calls.append(f"nav:{action}{steps:+d}" if action == "turn" else f"nav:{action}")
        return self.nav


async def test_the_knob_moves_through_alarm_management_when_it_is_open() -> None:
    r = NavRec()
    c = InputController(r)
    for ev in ("encoder_cw", "encoder_ccw", "encoder_push", "encoder_long"):
        await c.handle(ev)
    await c.turn(3)
    assert r.calls == ["nav:turn+1", "nav:turn-1", "nav:press", "nav:back", "nav:turn+3"]


async def test_a_ring_takes_the_knob_back() -> None:
    r = NavRec(ringing=True)
    c = InputController(r)
    for ev in ("encoder_cw", "encoder_push", "encoder_long"):
        await c.handle(ev)
    assert r.calls == ["vol+1", "snooze", "snooze"]  # volume, snooze, snooze: as ever while ringing


async def test_with_nothing_to_navigate_the_knob_keeps_its_jobs() -> None:
    r = NavRec(nav=False)
    c = InputController(r)
    for ev in ("encoder_cw", "encoder_push", "encoder_long", "touch", "button_short"):
        await c.handle(ev)
    await c.turn(-2)
    assert r.calls == ["vol+1", "preset", "nap", "touch", "wake", "vol-2"]


async def test_turns_and_pushes_reach_the_face_in_the_order_they_came(client) -> None:
    """GPIO turns are added up for the volume worker; while alarm management is open they are handled in the pump
    instead, so a push right after a turn never selects what was highlighted before the turn."""
    _, ctx = client
    inp: InputService = ctx.svc(InputService)
    got: list[str] = []

    class Actions:
        async def is_ringing(self) -> bool:
            return False

        async def face_nav(self, action: str, steps: int = 0) -> bool:
            got.append(f"{action}{steps:+d}" if action == "turn" else action)
            return True

        async def volume_step(self, direction: int) -> None:
            got.append(f"vol{direction:+d}")

    inp.controller.a = Actions()  # type: ignore[assignment]
    ctx.store.state.face.alarms_open = True
    for ev in ("encoder_cw", "encoder_cw", "encoder_push", "encoder_ccw", "encoder_long"):
        inp.emit(ev)
    for _ in range(100):
        if len(got) >= 4:
            break
        await asyncio.sleep(0.01)
    assert got == ["turn+2", "press", "turn-1", "back"]
    ctx.store.state.face.alarms_open = False


def _next(ws, kind: str) -> dict:
    """The next message of a kind (state pushes come in between)."""
    for _ in range(200):
        m = ws.receive_json()
        if m.get("type") == kind:
            return m
    raise AssertionError(f"no {kind} message")


def test_the_face_gets_the_knob_over_its_websocket_and_a_ring_takes_it_back(tmp_config) -> None:
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    with TestClient(app, headers={"X-Dawn-Client": "1"}) as c:
        ctx = app.state.ctx
        with c.websocket_connect("/ws") as ws:
            assert ws.receive_json()["type"] == "state"
            ws.send_json({"type": "hello", "role": "face"})
            ws.send_json({"type": "ping"})
            _next(ws, "pong")
            vol = c.get("/api/state").json()["audio"]["volume"]
            assert c.post("/api/face/alarms", json={"open": True}).json()["open"] is True
            c.post("/api/input", json={"event": "encoder_cw"})
            assert _next(ws, "nav") == {"type": "nav", "action": "turn", "steps": 1}
            c.post("/api/input", json={"event": "encoder_push"})
            assert _next(ws, "nav")["action"] == "press"
            c.post("/api/input", json={"event": "encoder_long"})
            assert _next(ws, "nav")["action"] == "back"
            s = c.get("/api/state").json()
            assert s["audio"]["volume"] == vol and not s["face"]["menu_open"] and s["face"]["alarms_open"]
            # a ring on top: the push snoozes it and the turn is the volume, with alarm management still open under it
            assert c.post("/api/alarms/test", json={"source": "chime:birds", "volume": 20}).status_code == 200
            c.post("/api/input", json={"event": "encoder_push"})
            s = c.get("/api/state").json()
            assert s["alarms"]["ringing"]["snoozed_until"] is not None and s["face"]["alarms_open"]
            c.post("/api/input", json={"event": "button_short"})  # the stop control is untouched
            assert c.get("/api/state").json()["alarms"]["ringing"] is None
            c.post("/api/input", json={"event": "encoder_cw"})
            assert _next(ws, "nav")["action"] == "turn"  # the knob is the face's again
        # the face has gone (the kiosk restarting): the knob is the volume again, not a turn into nothing
        deadline = time.monotonic() + 2
        while ctx.ws_hub.face_seen() and time.monotonic() < deadline:
            time.sleep(0.02)
        vol = c.get("/api/state").json()["audio"]["volume"]
        c.post("/api/input", json={"event": "encoder_cw"})
        assert c.get("/api/state").json()["audio"]["volume"] > vol


# ---- the alarms themselves -------------------------------------------------------------------------------------------------
def test_an_alarm_made_on_the_face_is_there_after_a_restart(tmp_config) -> None:
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    with TestClient(app, headers={"X-Dawn-Client": "1"}) as c:
        a = c.post("/api/alarms", json={**WORK, "label": "Kept", "repeat": "custom", "days": [0, 2, 4]}).json()
        c.post(f"/api/alarms/{a['id']}/enabled", json={"enabled": False})
        before = c.get(f"/api/alarms/{a['id']}").json()
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    with TestClient(app, headers={"X-Dawn-Client": "1"}) as c:
        after = c.get(f"/api/alarms/{a['id']}").json()
        assert after["label"] == "Kept" and after["days"] == [0, 2, 4] and after["enabled"] is False
        assert after["version"] == before["version"]
        assert [i["id"] for i in c.get("/api/state").json()["alarms"]["items"]] == [a["id"]]


@pytest.fixture()
async def engine(tmp_config):
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        ctx = app.state.ctx
        a: AlarmService = ctx.svc(AlarmService)
        a._task.cancel()  # ticks by hand
        yield a, ctx


async def test_editing_another_alarm_or_the_ringing_one_does_not_disturb_the_ring(engine) -> None:
    a, ctx = engine
    ringing = a.create(AlarmIn(label="Now", time="06:30", repeat="daily", source="chime:birds", ramp_seconds=0), now=BEFORE)
    other = a.create(AlarmIn(label="Other", time="07:30", repeat="daily", source="chime:birds"), now=BEFORE)
    t = datetime(2026, 10, 2, 6, 30, 2, tzinfo=SYD)
    await a.tick(now=t)
    session = a.ring
    assert session is not None and ctx.store.state.alarms.ringing.label == "Now"
    a.update(other.id, AlarmIn(label="Other", time="07:45", repeat="daily", source="chime:birds"), now=t, expect=alarm_version(a.get(other.id)))
    a.set_enabled(other.id, False, now=t)
    a.delete(other.id)
    # the ringing alarm itself, edited from the web page meanwhile: the ring carries on as it began
    a.update(ringing.id, AlarmIn(label="Now (edited)", time="06:40", repeat="daily", source="chime:gentle_bell"), now=t)
    await a.tick(now=t + timedelta(seconds=1))
    assert a.ring is session and ctx.store.state.alarms.ringing is not None and ctx.store.state.alarms.ringing.label == "Now"
    assert await a.snooze()
    assert ctx.store.state.alarms.ringing.snoozed_until is not None
    await a.stop_ringing()
    assert ctx.store.state.alarms.ringing is None
    # the edit is armed from the moment it was made: its new time, later today, rings as edited
    await a.tick(now=datetime(2026, 10, 2, 6, 40, 2, tzinfo=SYD))
    assert a.ring is not None and a.ring.req.label == "Now (edited)"
    await a.stop_ringing()


async def test_a_switched_off_alarm_does_not_ring_and_on_again_it_counts_from_then(engine) -> None:
    a, ctx = engine
    row = a.create(AlarmIn(label="Off", time="06:30", repeat="daily", source="chime:birds"), now=BEFORE)
    a.set_enabled(row.id, False, now=BEFORE)
    a.publish(force=True)
    assert ctx.store.state.alarms.next is None
    assert next(i for i in ctx.store.state.alarms.items if i.id == row.id).next_at is None
    await a.tick(now=datetime(2026, 10, 2, 6, 30, 2, tzinfo=SYD))
    assert a.ring is None
    on = datetime(2026, 10, 2, 9, 0, tzinfo=SYD)
    a.set_enabled(row.id, True, now=on)
    a.publish(force=True)
    nxt = ctx.store.state.alarms.next
    assert nxt is not None and nxt.id == row.id
    assert datetime.fromisoformat(a.to_out(a.get(row.id)).next_at or "") > on  # tomorrow, not the missed 06:30
    await a.tick(now=datetime(2026, 10, 3, 6, 30, 2, tzinfo=SYD))
    assert a.ring is not None
    await a.stop_ringing()


async def test_the_next_alarm_follows_every_change(engine) -> None:
    a, ctx = engine
    now = ctx.store.now()
    at = lambda h: (now + timedelta(hours=h)).strftime("%H:%M")  # noqa: E731  (published against the real clock)
    early = a.create(AlarmIn(label="Early", time=at(2), repeat="daily", source="chime:birds"))
    late = a.create(AlarmIn(label="Late", time=at(5), repeat="daily", source="chime:birds"))
    st = ctx.store.state.alarms
    assert st.next is not None and st.next.id == early.id
    a.set_enabled(early.id, False)
    assert st.next.id == late.id
    a.update(late.id, AlarmIn(label="Late", time=at(1), repeat="daily", source="chime:birds"))
    assert st.next.id == late.id and st.next.at[11:16] == at(1)
    a.set_enabled(early.id, True)
    assert st.next.id == late.id  # still the sooner one
    a.delete(late.id)
    assert st.next.id == early.id
    a.delete(early.id)
    assert st.next is None
