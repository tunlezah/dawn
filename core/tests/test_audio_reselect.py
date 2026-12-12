"""The output is set up again when it comes back as a new node: PipeWire restarted by itself (nobody tells core),
or a DAC was replugged. Before, only the sink's name was compared, so the alarm's unmute and volume went to a node id
that no longer existed, and the EQ chain's output was never pointed at the amp again.

The real PipeWireBackend and AudioService are driven here; a fake `run` plays wpctl, pw-dump and pw-metadata.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

from dawn_core.app import create_app
from dawn_core.audio import backend as be
from dawn_core.audio import service as svc
from dawn_core.audio.service import AudioService
from dawn_core.config import ConfigManager

AMP = "alsa_output.platform-soc_sound.stereo-fallback"
HDMI = "alsa_output.platform-fef00700.hdmi.hdmi-stereo"


class FakePipeWire:
    """Just enough of PipeWire: the amp, an HDMI sink and the dawn_eq filter chain, with ids that can change."""

    def __init__(self, eq: bool = True):
        self.calls: list[tuple[str, ...]] = []
        self.up = True
        self.hang = False
        self.eq = eq
        self.eq_out = True
        self.amp = True
        self.slow_dump: asyncio.Event | None = None  # set: pw-dump waits for it (a PipeWire that takes its time)
        self.cookie = 1111
        self.ids = {"hw": 45, "hdmi": 46, "eq": 50, "eq_out": 51}
        self.serials = {"hw": 100, "hdmi": 101}

    def dump(self) -> str:
        def node(i, name, cls, desc="", serial=None):
            props = {"node.name": name, "media.class": cls, "node.description": desc or name}
            if serial is not None:
                props["object.serial"] = serial
            return {"id": i, "type": "PipeWire:Interface:Node", "info": {"state": "running", "props": props}}

        nodes = [
            {"id": 0, "type": "PipeWire:Interface:Core", "info": {"cookie": self.cookie, "props": {}}},
            node(self.ids["hdmi"], HDMI, "Audio/Sink", "vc4-hdmi", self.serials["hdmi"]),
        ]
        if self.amp:
            nodes.insert(1, node(self.ids["hw"], AMP, "Audio/Sink", "snd_rpi_hifiberry_dac", self.serials["hw"]))
        if self.eq:
            nodes.append(node(self.ids["eq"], "dawn_eq", "Audio/Sink"))
            if self.eq_out:
                nodes.append(node(self.ids["eq_out"], "output.dawn_eq", "Stream/Output/Audio"))
        return json.dumps(nodes)

    async def run(self, *cmd: str, timeout: float = 5.0):
        self.calls.append(cmd)
        if cmd[0] == "pw-dump" and self.slow_dump is not None:
            await self.slow_dump.wait()
        if self.hang:
            return 124, "timeout"
        if not self.up:
            return 1, "Could not connect to PipeWire: Host is down"
        if cmd[0] == "pw-dump":
            return 0, self.dump()
        if cmd[0] == "wpctl" and cmd[1] in ("set-volume", "set-mute", "set-default"):
            target = cmd[4] if cmd[1] == "set-volume" else cmd[2]
            live = {str(v) for k, v in self.ids.items() if self.amp or k != "hw"}
            return (0, "") if target in live else (1, f"Object '{target}' not found")
        return 0, ""

    def restart(self, ids: dict[str, int] | None = None) -> None:
        """PipeWire comes back: a new cookie, new serials, and (usually) new ids."""
        self.cookie += 1
        self.serials = {k: v + 50 for k, v in self.serials.items()}
        if ids:
            self.ids = ids

    def targets(self, what: str) -> list[str]:
        return [c[4] if what == "set-volume" else c[2] for c in self.calls if c[0] == "wpctl" and c[1] == what]

    def routed(self) -> list[str]:
        return [c[-1] for c in self.calls if c[0] == "pw-metadata"]


@asynccontextmanager
async def rig(tmp_config, monkeypatch, pw: FakePipeWire):
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        audio: AudioService = app.state.ctx.svc(AudioService)
        if audio._task:
            audio._task.cancel()  # the refreshes are driven by hand here
        monkeypatch.setattr(be, "run", pw.run)
        monkeypatch.setattr(audio.ctx.config.audio, "pinned_sink", "hifiberry")
        backend = be.PipeWireBackend()
        await backend.start()
        audio.backend = backend
        audio._sink = None
        await audio.refresh_sinks(select_now=True)
        assert backend._hw_sink is not None and backend._hw_sink.id == "45"
        pw.calls.clear()
        yield audio, backend


async def test_pipewire_restarting_by_itself_has_the_output_set_up_again(tmp_config, monkeypatch) -> None:
    pw = FakePipeWire()
    async with rig(tmp_config, monkeypatch, pw) as (audio, backend):
        audio.volume = 40
        # it crashes and systemd restarts it: one poll finds nothing, then every node has a new id
        pw.up = False
        await audio.refresh_sinks()
        assert not audio.has_output()
        pw.up = True
        pw.restart({"hw": 61, "hdmi": 58, "eq": 33, "eq_out": 34})
        pw.calls.clear()
        await audio.refresh_sinks()  # the periodic refresh, ten seconds later
        assert backend._hw_sink.id == "61"
        assert pw.routed() == [AMP]  # the EQ chain's output points at the amp again
        assert ("wpctl", "set-default", "33") in pw.calls
        assert pw.targets("set-volume") == ["61"] and pw.targets("set-mute") == ["61"]
        assert any(c[0] == "pw-cli" and c[1] == "set-param" and c[2] == "33" for c in pw.calls)  # the EQ's values too
        # and the alarm's own commands land on the amp
        pw.calls.clear()
        await audio.ensure_unmuted()
        await audio.set_volume(70, persist=False, overlay=False)
        assert pw.targets("set-mute") == ["61"] and pw.targets("set-volume") == ["61"]
        assert not [c for c in pw.calls if c[0] == "pw-dump"]  # nothing was refused: no second look


async def test_a_restart_that_hands_out_the_same_ids_is_still_noticed(tmp_config, monkeypatch) -> None:
    """A restarted PipeWire builds its graph in the same order, so the amp can get its old id back: the volume
    would land, but the EQ chain's output would not point at the amp. The instance cookie and the serial tell."""
    pw = FakePipeWire()
    async with rig(tmp_config, monkeypatch, pw) as (audio, backend):
        pw.restart()  # the same ids
        await audio.refresh_sinks()
        assert pw.routed() == [AMP] and pw.targets("set-volume") == ["45"]
        pw.calls.clear()
        # the node alone was made again (WirePlumber restarted, a DAC replugged): the same cookie, a new serial
        pw.serials["hw"] += 7
        await audio.refresh_sinks()
        assert pw.routed() == [AMP] and pw.targets("set-mute") == ["45"]


async def test_nothing_is_set_again_while_nothing_changed(tmp_config, monkeypatch) -> None:
    pw = FakePipeWire()
    async with rig(tmp_config, monkeypatch, pw) as (audio, _):
        for _ in range(5):
            await audio.refresh_sinks()
        assert {c[0] for c in pw.calls} == {"pw-dump"} and len(pw.calls) == 5  # one look each, nothing written


async def test_an_alarm_right_after_the_restart_reaches_the_new_node(tmp_config, monkeypatch) -> None:
    """No periodic refresh has run yet: the unmute is refused (the id is gone), the outputs are looked at once, and
    the volume that follows goes to the amp."""
    pw = FakePipeWire()
    async with rig(tmp_config, monkeypatch, pw) as (audio, backend):
        pw.restart({"hw": 61, "hdmi": 58, "eq": 33, "eq_out": 34})
        await audio.ensure_unmuted()
        await audio._look_task  # the second look runs beside the caller
        assert pw.targets("set-mute") == ["45", "61"]  # refused, then set on the amp by the second look
        assert backend._hw_sink.id == "61" and pw.routed() == [AMP]
        pw.calls.clear()
        await audio.set_volume(70, persist=False, overlay=False)
        assert pw.targets("set-volume") == ["61"] and audio.volume == 70


async def test_the_second_look_is_never_in_the_way_of_a_ring_that_is_starting(tmp_config, monkeypatch) -> None:
    """The double fault: wpctl refuses at once (the node is gone) and pw-dump takes its time. The unmute and the
    volume return at once all the same (the ring gets on to its sound), one look runs, and when it ends the mute and
    the volume as they are by then are on the amp."""
    pw = FakePipeWire()
    async with rig(tmp_config, monkeypatch, pw) as (audio, backend):
        audio.muted = True
        pw.restart({"hw": 61, "hdmi": 58, "eq": 33, "eq_out": 34})
        pw.slow_dump = asyncio.Event()
        await asyncio.wait_for(audio.ensure_unmuted(), 0.5)
        await asyncio.wait_for(audio.set_volume(30, persist=False, overlay=False), 0.5)
        await asyncio.wait_for(audio.set_volume(70, persist=False, overlay=False), 0.5)  # the ramp goes on
        await asyncio.sleep(0)
        assert len([c for c in pw.calls if c[0] == "pw-dump"]) == 1 and not audio._look_task.done()
        assert set(pw.targets("set-volume")) == {"45"}  # all refused so far
        pw.slow_dump.set()
        await audio._look_task
        assert backend._hw_sink.id == "61"
        assert pw.targets("set-volume")[-1] == "61" and pw.targets("set-mute")[-1] == "61"
        assert [c for c in pw.calls if c[:2] == ("wpctl", "set-volume")][-1][-1] == f"{audio.hw_volume(70) / 100:.3f}"
        assert [c for c in pw.calls if c[:2] == ("wpctl", "set-mute")][-1][-1] == "0"


async def test_a_look_that_took_long_is_not_followed_by_another_at_once(tmp_config, monkeypatch) -> None:
    """LOOK_AGAIN_EVERY_S counts from the end of a look: a pw-dump that needs 8 s to fail must not be started again
    by the very next refused command."""
    pw = FakePipeWire()
    async with rig(tmp_config, monkeypatch, pw) as (audio, _):
        pw.up = False
        clock = [1000.0]
        monkeypatch.setattr(svc, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        pw.slow_dump = asyncio.Event()
        await audio.set_volume(41, persist=False, overlay=False)
        await asyncio.sleep(0)
        clock[0] += 8.0  # the look is still waiting
        await audio.set_volume(42, persist=False, overlay=False)
        pw.slow_dump.set()
        await audio._look_task
        await audio.set_volume(43, persist=False, overlay=False)  # right after it ended
        await asyncio.sleep(0)
        assert len([c for c in pw.calls if c[0] == "pw-dump"]) == 1
        clock[0] += svc.LOOK_AGAIN_EVERY_S
        await audio.set_volume(44, persist=False, overlay=False)
        await audio._look_task
        assert len([c for c in pw.calls if c[0] == "pw-dump"]) == 2


async def test_one_look_that_finds_nothing_is_not_two(tmp_config, monkeypatch) -> None:
    """A ring's guard has the GPIO buzzer join after two looks in a row without the output: one failed pw-dump
    between two good ones never counts as that."""
    pw = FakePipeWire()
    async with rig(tmp_config, monkeypatch, pw) as (audio, _):
        assert audio.missing_looks == 0
        pw.up = False
        await audio.refresh_sinks()
        assert audio.missing_looks == 1 and not audio.has_output()
        pw.up = True
        await audio.refresh_sinks()
        assert audio.missing_looks == 0 and audio.has_output()
        pw.amp = False  # the pinned output is gone, the HDMI one is there
        await audio.refresh_sinks()
        await audio.refresh_sinks()
        assert audio.missing_looks == 2 and audio.pinned_missing() and audio.has_output()
        pw.amp = True
        await audio.refresh_sinks()
        assert audio.missing_looks == 0


async def test_the_eq_is_set_again_when_the_amp_shows_up_a_look_after_the_restart(tmp_config, monkeypatch) -> None:
    """The first look after the restart sees the HDMI output only (the amp's driver is slower), and the chain is not
    up either; the amp then comes as another output's successor, not as "the same one, moved". The chain's values
    are set again all the same."""
    pw = FakePipeWire()
    async with rig(tmp_config, monkeypatch, pw) as (audio, backend):
        pw.restart({"hw": 61, "hdmi": 58, "eq": 33, "eq_out": 34})
        pw.amp, pw.eq = False, False
        await audio.refresh_sinks()
        assert audio.output_name() == HDMI and audio._eq_stale
        pw.amp, pw.eq = True, True
        pw.calls.clear()
        await audio.refresh_sinks()
        assert audio.output_name() == AMP and pw.routed() == [AMP]
        assert any(c[0] == "pw-cli" and c[1] == "set-param" and c[2] == "33" for c in pw.calls)
        assert not audio._eq_stale
        pw.calls.clear()
        await audio.refresh_sinks()
        assert {c[0] for c in pw.calls} == {"pw-dump"}  # and only once


async def test_a_pipewire_that_is_down_is_not_asked_over_and_over(tmp_config, monkeypatch) -> None:
    """A ramp sets the volume twice a second: with PipeWire gone each one is refused, but the outputs are looked at
    again at most every LOOK_AGAIN_EVERY_S, and nothing raises."""
    pw = FakePipeWire()
    async with rig(tmp_config, monkeypatch, pw) as (audio, _):
        pw.up = False
        clock = [1000.0]
        # the service's clock alone (time.monotonic itself is the event loop's too)
        monkeypatch.setattr(svc, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        for _ in range(6):
            await audio.set_volume(audio.volume + 1, persist=False, overlay=False)
            await audio._look_task
            clock[0] += 0.5
        assert len([c for c in pw.calls if c[0] == "pw-dump"]) == 1
        clock[0] += svc.LOOK_AGAIN_EVERY_S
        await audio.set_volume(50, persist=False, overlay=False)
        await audio._look_task
        assert len([c for c in pw.calls if c[0] == "pw-dump"]) == 2
        assert audio.volume == 50  # the volume core means to have is kept for when the output is back


async def test_a_hung_pipewire_gets_no_second_look(tmp_config, monkeypatch) -> None:
    """wpctl timing out means PipeWire answers nothing: a look at the outputs would wait on the same thing, and the
    ring's start may not be held up for it (the backup tone has to start within its own time)."""
    pw = FakePipeWire()
    async with rig(tmp_config, monkeypatch, pw) as (audio, _):
        pw.hang = True
        await audio.ensure_unmuted()
        await audio.set_volume(70, persist=False, overlay=False)
        await asyncio.sleep(0)
        assert [c[0] for c in pw.calls] == ["wpctl", "wpctl"] and audio._look_task is None


async def test_the_eq_chain_coming_up_late_is_routed_when_it_is_there(tmp_config, monkeypatch) -> None:
    pw = FakePipeWire()
    async with rig(tmp_config, monkeypatch, pw) as (audio, _):
        pw.restart({"hw": 61, "hdmi": 58, "eq": 33, "eq_out": 34})
        pw.eq_out = False  # the chain's output stream is not in the graph yet
        await audio.refresh_sinks()
        assert pw.routed() == [] and audio._route_retry == svc.ROUTE_RETRIES
        await audio.refresh_sinks()
        assert pw.routed() == [] and audio._route_retry == svc.ROUTE_RETRIES - 1
        pw.eq_out = True
        await audio.refresh_sinks()
        assert pw.routed() == [AMP] and audio._route_retry == 0
        pw.calls.clear()
        await audio.refresh_sinks()
        assert {c[0] for c in pw.calls} == {"pw-dump"}  # done: nothing more is written


async def test_a_chain_that_never_comes_back_is_given_up_on(tmp_config, monkeypatch) -> None:
    pw = FakePipeWire()
    async with rig(tmp_config, monkeypatch, pw) as (audio, _):
        pw.restart({"hw": 61, "hdmi": 58, "eq": 33, "eq_out": 34})
        pw.eq_out = False
        for _ in range(svc.ROUTE_RETRIES + 1):
            await audio.refresh_sinks()
        assert audio._route_retry == 0
        pw.calls.clear()
        await audio.refresh_sinks()
        assert {c[0] for c in pw.calls} == {"pw-dump"}


async def test_without_the_eq_chain_the_new_id_becomes_the_default(tmp_config, monkeypatch) -> None:
    pw = FakePipeWire(eq=False)
    async with rig(tmp_config, monkeypatch, pw) as (audio, backend):
        pw.restart({"hw": 61, "hdmi": 58, "eq": 0, "eq_out": 0})
        await audio.refresh_sinks()
        assert ("wpctl", "set-default", "61") in pw.calls and pw.targets("set-volume") == ["61"]


async def test_pinned_missing(tmp_config, monkeypatch) -> None:
    pw = FakePipeWire()
    async with rig(tmp_config, monkeypatch, pw) as (audio, _):
        assert not audio.pinned_missing()
        monkeypatch.setattr(audio.ctx.config.audio, "pinned_sink", "usb")
        await audio.refresh_sinks()
        assert audio.pinned_missing() and audio._sink is not None and audio._sink.kind == "hifiberry"  # the next in the order plays
        monkeypatch.setattr(audio.ctx.config.audio, "pinned_sink", AMP)
        assert not audio.pinned_missing()
        monkeypatch.setattr(audio.ctx.config.audio, "pinned_sink", None)
        assert not audio.pinned_missing()
        monkeypatch.setattr(audio.ctx.config.audio, "pinned_sink", "usb")
        pw.up = False
        await audio.refresh_sinks()
        assert not audio.pinned_missing() and not audio.has_output()  # no outputs at all is another matter


async def test_heat_protection_restarting_pipewire_has_the_output_set_up_again(tmp_config) -> None:
    from dawn_core.power.service import PowerService
    from dawn_core.system.supervisor import SupervisorService

    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        ctx = app.state.ctx
        sup = ctx.svc(SupervisorService)
        done: list[str] = []

        async def user_restart(unit: str):
            done.append(f"restart {unit}")
            return True, f"restarted {unit}"

        async def system_restart(unit: str):
            done.append(f"restart {unit}")
            return True, f"restarted {unit}"

        async def reselect() -> None:
            done.append("reselect")

        sup._restart_user_unit = user_restart  # type: ignore[method-assign]
        sup._restart_unit = system_restart  # type: ignore[method-assign]
        sup._reselect_audio = reselect  # type: ignore[method-assign]
        power = ctx.svc(PowerService)
        assert await power._restart("user", "pipewire") == (True, "restarted pipewire")
        assert done == ["restart pipewire", "reselect"]
        done.clear()
        assert (await power._restart("system", "dawn-dab"))[0]
        assert done == ["restart dawn-dab"]  # only PipeWire's own units need it

        async def failing(unit: str):
            return False, "could not restart"

        sup._restart_user_unit = failing  # type: ignore[method-assign]
        done.clear()
        assert not (await power._restart("user", "wireplumber"))[0] and done == []


async def test_a_missing_output_is_looked_for_every_two_seconds_for_a_while(tmp_config, monkeypatch) -> None:
    """After PipeWire restarted the amp's node is back seconds later; a look that fell before that left the alarm on
    the next output until the periodic look, a minute away in cool mode. And a ring's guard wants its second look."""
    pw = FakePipeWire()
    async with rig(tmp_config, monkeypatch, pw) as (audio, _):
        cool = {"on": False}
        monkeypatch.setattr(audio, "_cool", lambda: cool["on"])
        assert [n for n in range(1, 31) if audio._look_due(n)] == [5, 10, 15, 20, 25, 30]
        cool["on"] = True
        assert [n for n in range(1, 61) if audio._look_due(n)] == [30, 60]
        audio.missing_looks = 1
        assert all(audio._look_due(n) for n in range(1, 31))  # every turn of the loop, cool mode or not
        audio.missing_looks = svc.FAST_LOOKS + 1  # it stays missing: back to the usual pace
        assert [n for n in range(1, 61) if audio._look_due(n)] == [30, 60]
