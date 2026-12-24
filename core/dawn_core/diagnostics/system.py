"""Audio, AirPlay, Bluetooth, display, inputs, weather and the system itself (services, power, heat, disk, config)."""

from __future__ import annotations

import asyncio
import os
import shlex
import time
from datetime import datetime, timedelta
from typing import Any

from ..context import DawnContext
from ..logging_setup import RING
from ..system.datadir import disk_connected, fstab_source, is_mounted
from .checks import Check, ago
from .host import Host

UNITS = ["dawn-core", "dawn-dab", "dawn-timed", "dawn-face", "gpsd", "chrony", "shairport-sync", "nqptp", "bluetooth", "NetworkManager", "avahi-daemon"]


def _piezo(ctx: DawnContext, alarms: Any) -> dict[str, Any] | None:
    """The GPIO buzzer: its pin, whether it is held, and what went wrong taking it."""
    b = ctx.config.alarm_defaults.buzzer
    try:
        from ..alarms.buzzer import pin_also

        g = alarms.buzzer.gpio
        return {"pin": b.gpio_pin, "active_high": b.gpio_active_high, "claimed": bool(g.claimed), "beeping": bool(g.beeping),
                "problem": g.problem, "unanswered_min": b.unanswered_after_minutes, "also": pin_also(b.gpio_pin)}
    except Exception:  # noqa: BLE001
        return None


def _listen(alarms: Any) -> dict[str, Any] | None:
    try:
        return alarms.listener.status()
    except Exception:  # noqa: BLE001
        return None


def _svc(ctx: DawnContext, module: str, cls: str) -> Any:
    import importlib

    try:
        return ctx.svc(getattr(importlib.import_module(module), cls))
    except (KeyError, ImportError, AttributeError):
        return None


async def collect(ctx: DawnContext, host: Host) -> dict[str, Any]:
    st = ctx.store.state
    cfg = ctx.config
    units = await host.units(UNITS)
    audio = _svc(ctx, "dawn_core.audio.service", "AudioService")
    inputs = _svc(ctx, "dawn_core.inputs.service", "InputService")
    weather = _svc(ctx, "dawn_core.weather.service", "WeatherService")
    sysinfo = _svc(ctx, "dawn_core.system.sysinfo", "SysInfoService")
    data = await host.disk(str(ctx.data_dir))
    root = await host.disk("/")
    hb = st.system.heartbeat_at
    hb_age = time.time() - datetime.fromisoformat(hb).timestamp() if hb else None
    recent = [r for r in RING.records if r["level"] in ("ERROR", "CRITICAL")]
    bl = cfg.display.backlight.sysfs_path or (sysinfo.hw.backlight_sysfs if sysinfo else None)
    conns = ctx.ws_hub.connections() if ctx.ws_hub else []
    last_input = inputs.last_event if inputs else None
    alarms = _svc(ctx, "dawn_core.alarms.service", "AlarmService")
    supervisor = _svc(ctx, "dawn_core.system.supervisor", "SupervisorService")
    events = await asyncio.to_thread(ctx.db.events_since, ctx.store.now() - timedelta(hours=24), ["ring_fallback", "alarm_missed", "ring_restored"])
    heat_events = await asyncio.to_thread(ctx.db.events_since, ctx.store.now() - timedelta(days=7), ["heat_protect", "heat_poweroff", "heat_poweroff_reported"])
    for e in heat_events:  # local times, as everything else on the page
        try:
            e["at"] = datetime.fromisoformat(e["at"]).astimezone(ctx.store.tz).isoformat(timespec="seconds")
        except (KeyError, TypeError, ValueError):
            pass
    return {
        "heat_events": heat_events,
        "heat_cfg": {"enter_c": cfg.power.heat_enter_c, "protect": cfg.power.heat_protect, "poweroff_c": cfg.power.poweroff_c},
        "units": units,
        "task_failures": list(st.system.task_failures),
        "update_result": st.system.update_result,
        "power": st.power.model_dump(),
        "loops": {"dead": {n: ctx.liveness.why(n) for n in ctx.liveness.check()}, "watched": len(ctx.liveness.names())},
        "supervisor": {
            "enabled": cfg.system.supervisor.enabled, "checked_at": supervisor.checked_at if supervisor else None,
            "repairs_24h": supervisor.recent(24) if supervisor else [], "user_units": supervisor.user_states if supervisor else None,
            "face_seen": ctx.ws_hub.face_seen() if ctx.ws_hub else False, "face_absent_s": cfg.system.supervisor.face_absent_s,
            "recovered": dict(ctx.registry.recovered),
            "wifi_driver_tries": getattr(supervisor, "wifi_driver_tries", 0) if supervisor else 0,
            "wifi_driver_recovery": cfg.system.supervisor.wifi_driver_recovery,
        },
        "audio": {
            "backend": st.audio.backend, "sink": st.audio.sink.model_dump() if st.audio.sink else None, "sinks": [s.model_dump() for s in st.audio.sinks],
            "pinned": cfg.audio.pinned_sink, "volume": st.audio.volume, "muted": st.audio.muted, "active_source": st.audio.active_source,
            "flowing": st.audio.audio_flowing, "eq_present": bool(audio and audio.backend.eq_present), "ceiling": cfg.audio.output_ceiling_percent,
            "max_volume": cfg.audio.max_volume, "sources": [s.model_dump() for s in st.audio.sources],
        },
        "alarms": {
            "engine_alive": alarms.alive() if alarms else None, "prepare": st.alarms.prepare.model_dump() if st.alarms.prepare else None,
            "broken": [{"id": i.id, "label": i.label, "problem": i.problem} for i in st.alarms.items if i.problem],
            "ringing": st.alarms.ringing.model_dump() if st.alarms.ringing else None,
            "backup_tone_24h": [e for e in events if e["kind"] == "ring_fallback" and e.get("tier") == "buzzer"],
            "missed_24h": [e for e in events if e["kind"] == "alarm_missed"],
            "restored_24h": [e for e in events if e["kind"] == "ring_restored"],
            "backup_tone_problem": alarms.buzzer.problem if alarms else None, "gpio_buzzer": cfg.alarm_defaults.buzzer.gpio_pin,
            "piezo": _piezo(ctx, alarms) if alarms else None, "listen": _listen(alarms) if alarms else None,
        },
        "airplay": {"enabled": cfg.airplay.enabled, "available": st.airplay.available, "name": st.airplay.name, "active": st.airplay.active,
                    "pipe": await host.exists(cfg.airplay.metadata_pipe)},
        "bluetooth": {"enabled": cfg.bluetooth.enabled, "available": st.bluetooth.available, "powered": st.bluetooth.powered,
                      "paired": sum(1 for d in st.bluetooth.devices if d.paired), "connected": st.bluetooth.connected},
        "display": {
            "panel": st.system.panel, "backlight": st.display.backlight_driver, "brightness": st.display.brightness, "sysfs": bl,
            "sysfs_writable": bool(bl and os.access(os.path.join(bl, "brightness"), os.W_OK)), "sensor": st.display.sensor,
            "sensor_found": st.display.sensor_found, "lux": st.display.lux, "mode": st.display.mode, "night": st.display.night,
            "face_clients": [c for c in conns if c.get("role") == "face"], "clients": conns, "face_mode": st.face.mode,
        },
        "inputs": {"encoder": cfg.inputs.encoder.enabled, "button": cfg.inputs.big_button.enabled,
                   "backend": inputs.backend.name if inputs and inputs.backend else None,
                   "last": {"event": last_input[0], "age_s": round(time.time() - last_input[1], 1), "via": last_input[2]} if last_input else None},
        "weather": {"enabled": cfg.weather.enabled and cfg.weather.provider != "none", "available": st.weather.available, "stale": st.weather.stale,
                    "fetched_at": st.weather.fetched_at, "error": weather.last_error if weather else None,
                    "last_attempt": weather.last_attempt if weather else None},
        "system": {
            "model": st.system.model, "version": st.system.version, "git_rev": st.system.git_rev, "uptime_s": st.system.uptime_s,
            "load1": st.system.load1, "mem_used_percent": st.system.mem_used_percent, "cpu_temp_c": st.system.cpu_temp_c,
            "throttled": st.system.throttled, "throttle_flags": st.system.throttle_flags, "heartbeat_age_s": round(hb_age, 1) if hb_age is not None else None,
            "config_error": st.system.config_error, "failed_services": dict(ctx.registry.failed), "sim": ctx.sim,
            "disk_data": {"path": str(ctx.data_dir), "total": data[0], "free": data[1]} if data else None,
            "disk_root": {"total": root[0], "free": root[1]} if root else None,
            "errors": recent[-8:], "error_count": len(recent), "update_running": st.system.update_running,
            "db_write_errors": ctx.db.write_errors, "db_last_write_error": ctx.db.last_write_error,
            "db_mode": ctx.db.mode, "db_open_error": ctx.db.open_error, "db_path": str(ctx.db.path), "db_stale": ctx.db.stale,
            "db_dir_problem": getattr(ctx.db, "dir_problem", None), "db_dir_kind": getattr(ctx.db, "dir_kind", None),
            "data_away": getattr(ctx, "data_away", None), "data_dir": str(ctx.data_dir),
            # looked at once more, as dawn-core would at its next start: the disk mounted since (by hand, or late) is used
            # then; with the line taken out of /etc/fstab since, and nothing mounted, the SD card's copy is
            "data_back": bool(getattr(ctx, "data_away", None)) and is_mounted(ctx.data_dir),
            "data_line_gone": bool(getattr(ctx, "data_away", None)) and fstab_source(ctx.data_dir) is None,
            # away, and its disk connected now: boot did not mount it although it is there (its check at boot failed,
            # most likely): "connect the disk" is no advice then
            "data_disk_here": disk_connected(src) if getattr(ctx, "data_away", None) and (src := fstab_source(ctx.data_dir)) else None,
        },
    }


def _data_away(s: dict[str, Any], add: Any) -> None:
    """Dawn's data on a disk that was not mounted when dawn-core started. A copy of the SD card's copy under it is worked
    on (db/engine.py: the owner's choices after the sceptic's rounds O and Q), so its alarms ring as they were the day
    the data moved off the card, and what is changed lasts until the disk is back or the Pi restarts; or, with none to
    use, nothing is known. Then: mounted since, the line taken out since, or neither, the disk connected or not (the
    sceptic, round O: one that fails its check at boot is)."""
    d, copy = s.get("data_dir"), s.get("db_mode") == "away"
    # (as Dawn last left that copy: the day the data moved off the card, or a run on the card since; the sceptic, round W:
    # "as old as the day the data moved off the card" was not so after a run on the card)
    runs_on = ("a copy of the copy of its database on the SD card under it, as Dawn last left it there (the day the data moved off the card, or "
               "a run on the card since), made in memory: its alarms ring as they were then (one deleted on the disk since can ring: switch it off, "
               "skip it or delete it, here or on the face; one added there since does not), and alarms, presets and stations, the volume, the brightness and a leave changed now last until the disk is back or the Pi restarts (its database on the SD card is not written)"
               if copy else
               # (and why: the copy too large for memory, not Dawn's, unreadable; the sceptic, round U)
               f"an empty in-memory database, with no copy on the SD card under it that it can use ({_away_why(s.get('db_open_error'))}): no alarms, "
               "presets or stations are known")
    face = ("The face also rings the next alarm it remembers, where there is a panel. " if copy else
            "Only the face rings, the next alarm it remembers, once, and only where there is a panel: a clock without one rings nothing. ")
    if s.get("data_back"):
        add("system", "database", "Database", "fail", f"Dawn's data is on a disk of its own, which /etc/fstab mounts at {d}. It was not mounted when "
            f"dawn-core started, and is now; dawn-core still runs on {runs_on}.",
            face + "Start dawn-core again to use the disk: sudo systemctl restart dawn-core (or reboot).")
    elif s.get("data_line_gone"):
        add("system", "database", "Database", "fail", f"Dawn's data is on a disk of its own, which was not mounted at {d} when dawn-core started, and "
            f"/etc/fstab no longer names it; dawn-core still runs on {runs_on}.",
            face + "To run Dawn on the copy on the SD card, and change it (its alarms, presets, stations, volume, brightness and leave as Dawn last "
            "left them there; the settings in /etc/dawn are as they are now): sudo systemctl restart dawn-core (or reboot); what is "
            "changed then stays on the SD card, under the disk, once the line is back. "
            "To use the disk instead: put its line back in /etc/fstab, connect it, and reboot.")
    else:
        here = s.get("data_disk_here")
        add("system", "database", "Database", "fail", f"Dawn's data is on a disk of its own, which /etc/fstab mounts at {d}, and it was not mounted when "
            f"dawn-core started{f', although it is connected ({here})' if here else ''}. Until dawn-core starts with it mounted, it runs on {runs_on}.",
            face + (
                # the sceptic, round O: a disk with errors that boot's check does not mend is not mounted at any boot
                "A disk that is connected and not mounted at boot has, most likely, errors that the check at boot does not mend (journalctl -b -u "
                f"'systemd-fsck@*' says): sudo e2fsck -f {shlex.quote(here)} mends what it can (it asks before each change), then reboot; or run the installer "
                "(sudo /opt/dawn/deploy/install.sh --update), which checks it as boot does, says what it finds, and mounts it once it is sound. "
                if here else
                "Connect the disk and reboot, or run the installer (sudo /opt/dawn/deploy/install.sh --update): it mounts the disk once it is sure "
                "it holds Dawn's data, and starts Dawn on it. ") +
            # (what that copy holds, as the other branch says: the sceptic, round V)
            "To run Dawn on the copy on the SD card and change it (its alarms, presets, stations, volume, brightness and leave as Dawn last left "
            f"them there; the settings in /etc/dawn are as they are now), take the line for {d} out of /etc/fstab (keep it, to put "
            "it back) and reboot: what is changed then stays on the SD card, under the disk, once the line is back.")


def _away_why(err: object) -> str:
    """Why the SD card's copy was not used, from the database's open_error ("<away>; <why>"), or "none there"."""
    text = str(err or "")
    return text.split("; ", 1)[1] if "; " in text else "there is none"


def _dir_hint(s: dict[str, Any], installer: str, storage: str) -> str:
    """What to do about a data directory dawn-core could not write: by what is wrong with it (db/engine.py's
    dir_kind). The installer puts right a directory that is missing or another user's; not storage gone read-only
    (the sceptic, round O: that was said to be dawn's, with the installer as the advice), nor a mode of dawn's own."""
    kind, d = s.get("db_dir_kind"), s.get("data_dir")
    if kind == "not_dir":
        return _not_a_directory(d)
    if kind == "read_only":
        return ("The storage it is on has gone read-only (a failing SD card or disk, or errors that ext4 met: dmesg says which); the installer "
                "cannot change that. Check it (fsck) and reboot once it is sound; restore a backup if what was on it is lost.")
    if kind == "mode":
        return f"sudo chmod u+rwx {d} lets dawn-core write there again (ls -ld {d} shows it now); then sudo systemctl restart dawn-core."
    return installer if s.get("db_dir_problem") else storage


def _not_a_directory(d: str | None) -> str:
    """Something that is not a directory where the data directory goes: the installer stops at it (only root can have
    put it there, and what it is, the installer cannot tell), so it is moved aside first."""
    return (f"Something that is not a directory is at {d} (ls -ld {d} shows what): move it aside (sudo mv {d} {d}.not-a-directory), then run the "
            "installer (sudo /opt/dawn/deploy/install.sh --update): it makes the data directory and starts Dawn again.")


def _heat(f: dict[str, Any], add: Any) -> None:
    """Heat protection: on now, a power-off for heat, or spells in the last 7 days."""
    pw = f.get("power") or {}
    hc = f.get("heat_cfg") or {}
    ev = f.get("heat_events") or []
    hint = "Give it air: out of direct sun, the case vents clear, nothing stacked on it. Heat protection darkens the screen, caps the CPU and stops idle AirPlay and Bluetooth; alarms ring as usual."
    if pw.get("poweroff_in_s") is not None:
        step, left = pw.get("poweroff_step") or "waiting", pw["poweroff_in_s"]
        now = (f"{step[0].upper()}{step[1:]}; Dawn switches itself off in {left} s unless it cools" if step.startswith("restarted")
               else "Restarting what uses the CPU" if step == "restarting"
               else "Powering off" if step == "powering off"
               else f"In {left} s Dawn restarts what uses the CPU, and switches itself off if that does not cool it")
        add("system", "heat", "Heat protection", "fail", f"The SoC is at the power-off temperature. {now}.", hint)
        return
    if pw.get("heat"):
        stopped = pw.get("heat_stopped") or []
        add("system", "heat", "Heat protection", "warn",
            f"On since {str(pw.get('heat_since') or '')[11:16]}: the screen dark, the CPU capped, the radio stopped unless playing"
            + (f", {' and '.join(stopped)} stopped" if stopped else "") + ". Alarms ring as usual.", hint)
        return
    offs = [e for e in ev if e["kind"] in ("heat_poweroff", "heat_poweroff_reported")]
    spells = [e for e in ev if e["kind"] == "heat_protect" and e.get("on")]
    if offs:
        last = offs[0]
        add("system", "heat", "Heat protection", "fail", f"Dawn powered itself off for heat in the last 7 days ({str(last.get('at', ''))[:16].replace('T', ' ')}"
            + (f", {last['temp_c']} °C" if last.get("temp_c") is not None else "") + ").", hint)
    elif spells:
        last = spells[0]
        add("system", "heat", "Heat protection", "warn", f"Needed {len(spells)} time{'s' if len(spells) > 1 else ''} in the last 7 days; last at "
            f"{str(last.get('at', ''))[:16].replace('T', ' ')}" + (f" ({last['temp_c']} °C)" if last.get("temp_c") is not None else "") + ".", hint)
    elif hc.get("protect", True):
        add("system", "heat", "Heat protection", "ok", f"Not needed in the last 7 days (it starts at {hc.get('enter_c', 80):.0f} °C).")
    else:
        add("system", "heat", "Heat protection", "info", "Off (power.heat_protect)" + (f"; Dawn still powers off at {hc['poweroff_c']:.0f} °C." if hc.get("poweroff_c") else "."))


def checks(f: dict[str, Any]) -> list[Check]:
    c: list[Check] = []

    def add(area: str, id_: str, title: str, status: str, detail: str, hint: str | None = None, actions: list[str] | None = None) -> None:
        c.append(Check(f"{area}.{id_}", area, title, status, detail, hint, actions or []))  # type: ignore[arg-type]

    u = f["units"]
    # ---- audio
    a = f["audio"]
    if not a["sinks"]:
        add("audio", "sinks", "Audio outputs", "fail", f"No audio outputs found ({a['backend']} backend).",
            "With the Amp SHIM, config.txt needs dtoverlay=hifiberry-dac and gpio=25=op,dh; `aplay -l` should list snd_rpi_hifiberry_dac.")
    else:
        sink = a["sink"]
        add("audio", "sinks", "Audio output", "ok" if sink else "warn",
            f"{sink['description']} ({sink['kind']}) of {len(a['sinks'])} outputs, {a['backend']}." if sink else "Outputs found but none selected.")
        if a["pinned"] and not any(a["pinned"] in (s["name"], s["id"], s["description"], s["kind"]) for s in a["sinks"]):
            add("audio", "pinned", "Pinned output", "warn", f"audio.pinned_sink is {a['pinned']!r} but no such output is present; using the priority order.",
                "Plug the device in, or change the pin on the Audio page.")
    if a["backend"] == "pipewire" and not a["eq_present"]:
        add("audio", "eq", "Speaker protection filter", "warn", "The dawn_eq filter chain (mono mix, 110 Hz high-pass, tone controls) is not loaded.",
            "Re-run install.sh (--audio hifiberry for the SHIM); it installs /etc/pipewire/pipewire.conf.d/dawn-eq.conf.")
    if a["muted"] or a["volume"] == 0:
        add("audio", "volume", "Volume", "warn", "Muted." if a["muted"] else "Volume is 0.", "Alarms unmute and ramp up on their own; user playback stays silent.")
    else:
        add("audio", "volume", "Volume", "ok", f"{a['volume']} of {a['max_volume']}; volume 100 drives the output at {a['ceiling']}%.")
    if a["active_source"] != "none":
        add("audio", "flowing", "Audio flowing", "ok" if a["flowing"] else "fail",
            f"{a['active_source']} is playing and audio is reaching the output." if a["flowing"] else f"{a['active_source']} is selected but no audio is flowing.",
            None if a["flowing"] else "For DAB see DAB radio; otherwise check the output and play a test tone.", None if a["flowing"] else ["audio.test_tone"])
    else:
        add("audio", "test", "Speaker test", "info", "Nothing is playing.", "Play a short test tone to check the speaker.", ["audio.test_tone"])
    # ---- alarms (in the audio area: what they need is sound)
    al = f.get("alarms") or {}

    def alarm(id_: str, title: str, status: str, detail: str, hint: str | None = None, actions: list[str] | None = None) -> None:
        c.append(Check(f"audio.alarm.{id_}", "audio", title, status, detail, hint, actions or [], group="Alarms"))  # type: ignore[arg-type]

    tier_name = {"source": "its own source", "chime": "the chime", "buzzer": "the backup tone"}
    if al.get("engine_alive") is False:
        alarm("engine", "Alarm engine", "fail", "The alarm engine has stopped ticking.", "systemd restarts dawn-core within about a minute; see System → Logs.")
    if al.get("broken"):
        alarm("broken", "Alarms that cannot ring", "fail", "; ".join(f"{b['label']}: {b['problem']}" for b in al["broken"]) + ".",
              "The row is damaged (a hand edit of the database, an edited backup). Edit the alarm under Alarms, or delete it and set it again.")
    r = al.get("ringing")
    if r and r["tier"] != "source":
        alarm("ringing", "Ringing now", "warn" if r["tier"] == "chime" else "fail", f"{r['label']} is ringing on {tier_name[r['tier']]}: {r.get('fallback_reason') or 'its source gave no audio'}.")
    if r and r.get("piezo"):
        alarm("piezo", "GPIO buzzer joined in", "warn", f"{r['label']} is ringing and the GPIO buzzer beeps with it: {r['piezo']}.")
    p = al.get("prepare")
    if p:
        when = p["at"][11:16]
        if p["ready"]:
            alarm("next", "Next alarm", "ok", f"{p['label']} at {when} is ready to ring ({p['source']}).")
        elif p.get("pending"):
            alarm("next", "Next alarm", "info", f"{p['label']} at {when} is getting ready: " + "; ".join(p["problems"]) + ".")
        else:
            alarm("next", "Next alarm", "warn" if p["start_tier"] == "source" else "fail",
                  f"{p['label']} at {when}: " + "; ".join(p["problems"]) + f". It will start on {tier_name[p['start_tier']]}.",
                  "For a DAB alarm see DAB radio; otherwise check the output and play a test tone.", ["audio.test_tone"])
    if al.get("backup_tone_24h"):
        n = len(al["backup_tone_24h"])
        alarm("backup", "Alarm sound", "fail", f"{n} alarm{'s' if n > 1 else ''} in the last 24 hours fell back to the backup tone: neither the alarm's source nor the chime could be heard."
              + (f" Backup tone: {al['backup_tone_problem']}." if al["backup_tone_problem"] else ""),
              "Check the output and Audio flowing above, and play a test tone. "
              + ("The GPIO buzzer beeps with the backup tone, speaker or no speaker." if al.get("gpio_buzzer") is not None
                 else "A piezo buzzer on a GPIO pin (alarm_defaults.buzzer.gpio_pin) would sound even when the speaker cannot."),
              ["audio.test_tone"])
    if al.get("missed_24h"):
        n = len(al["missed_24h"])
        alarm("missed", "Missed alarms", "warn", f"{n} alarm{'s were' if n > 1 else ' was'} missed in the last 24 hours: dawn-core was not running, or the clock was wrong, until after its grace time.",
              "See System → Logs around that time, and Time sync for the clock.")
    if al.get("restored_24h"):
        alarm("restored", "Rings carried over a restart", "warn", f"dawn-core restarted during a ring {len(al['restored_24h'])} time(s) in the last 24 hours; the ring carried on.",
              "See System → Logs for why it restarted.")
    sim = bool((f.get("system") or {}).get("sim"))
    pz = al.get("piezo")
    if pz and not sim:
        pin = pz.get("pin")
        if pin is None:
            alarm("buzzer", "GPIO buzzer", "info", "None is set: the backup tone has only the speaker, so nothing can sound when the speaker cannot.",
                  "With an active piezo buzzer on a pin (26 is header pin 37, its − to pin 39), set alarm_defaults.buzzer.gpio_pin in /etc/dawn/config.yaml on the clock.")
        elif pz.get("also"):
            alarm("buzzer", "GPIO buzzer", "warn", f"Set to GPIO{pin}, which on the reference build is {pz['also']}: driving a buzzer there gets in its way"
                  + (" and can leave the speaker silent." if pin in (18, 19, 20, 21, 25) else "."),
                  "Move the buzzer to a free pin (26 is header pin 37) and set alarm_defaults.buzzer.gpio_pin in /etc/dawn/config.yaml on the clock to match. "
                  "If this clock has nothing on that pin (another sound card, no I2C parts), this can be left as it is.",
                  ["audio.test_buzzer"])
        elif pz.get("problem") and not pz.get("claimed"):
            alarm("buzzer", "GPIO buzzer", "fail", f"GPIO{pin} cannot be used: {pz['problem']}.",
                  "Check the pin number and that nothing else is on it (the encoder, the big button, the display's backlight). It is tried again whenever an alarm needs it.",
                  ["audio.test_buzzer"])
        elif pz.get("claimed"):
            after = pz.get("unanswered_min") or 0
            alarm("buzzer", "GPIO buzzer", "ok", f"Ready on GPIO{pin} ({'active high' if pz.get('active_high') else 'active low'})"
                  + (", beeping now" if pz.get("beeping") else "") + ". It beeps with the backup tone, and joins a ring whose pinned output is missing"
                  + (f" or that nobody has answered for {after} min." if after else "."),
                  "Beep it once to know that it is heard.", ["audio.test_buzzer"])
        else:
            alarm("buzzer", "GPIO buzzer", "info", f"Set to GPIO{pin}; its pin is taken a few seconds after dawn-core starts.", None, ["audio.test_buzzer"])
    li = al.get("listen")
    if li and not sim:
        rec = li.get("record") or {}
        when = str(rec.get("at") or "")[:16].replace("T", " ")
        check = ["audio.test_microphone"]
        if not li.get("enabled"):
            alarm("microphone", "Microphone check", "off", "Off: nothing listens to the room, so an alarm playing into an amplifier without power or a loose speaker wire is not noticed.",
                  "With a USB microphone near the speaker, set alarm_defaults.listen.enabled to true in /etc/dawn/config.yaml on the clock, then check the microphone here.")
        elif not li.get("card"):
            alarm("microphone", "Microphone check", "warn", "No USB microphone found: rings are not listened to." if not li.get("device")
                  else f"No sound card {li['device']!r} that can record: rings are not listened to.",
                  "Plug it in (it shows in /proc/asound/cards), or name the card in alarm_defaults.listen.device (in /etc/dawn/config.yaml on the clock).")
        elif li.get("trusted"):
            alarm("microphone", "Microphone check", "warn" if li.get("problem") else "ok",
                  f"{li['card']} heard the chime {rec.get('rise_db')} dB above the room at volume {rec.get('volume')} ({when}). "
                  f"A ring at volume {li.get('judge_volume')} or above that it cannot hear for {li.get('after_s')} s has the GPIO buzzer join in; "
                  "one it still cannot hear after that, or with no GPIO buzzer set, goes to the backup tone."
                  + (f" Last trouble: {li['problem']}." if li.get("problem") else ""),
                  "Only loudness is measured, while a ring sounds and for a few seconds before an alarm; nothing is recorded.", check)
        elif rec.get("dropped_at"):
            alarm("microphone", "Microphone check", "warn",
                  f"{li['card']} is not believed since {str(rec['dropped_at'])[:16].replace('T', ' ')}: {rec.get('note') or 'it did not hear the backup tone'}. Rings are not judged by it.",
                  "See that it is plugged in, not muted (alsamixer, F4) and near the speaker, then check it again.", check)
        elif rec and li.get("other_card"):
            alarm("microphone", "Microphone check", "warn", f"{li['card']} is not the microphone that was checked ({rec.get('name')}): rings are not judged by it.", "Check this one.", check)
        elif li.get("other_output"):
            alarm("microphone", "Microphone check", "warn",
                  f"The output, or the ceiling on its volume, is not what it was when {li['card']} was checked ({when}): rings are not judged by it.",
                  "Check it again with the output as it is now. (While PipeWire is restarting this shows for a moment and goes by itself.)", check)
        elif rec:
            alarm("microphone", "Microphone check", "warn",
                  f"{li['card']} heard the chime only {rec.get('rise_db')} dB above the room at volume {rec.get('volume')} ({when}); it needs {rec.get('need_db')} dB. Rings are not judged by it.",
                  "Move it nearer the speaker, or raise alarm_defaults.listen.min_volume, and check again.", check)
        else:
            alarm("microphone", "Microphone check", "warn", f"{li['card']} has not been checked against the speaker yet: rings are not judged by it.",
                  "The check plays the chime for a few seconds at alarm_defaults.listen.min_volume and listens for it.", check)
    # ---- airplay
    ap = f["airplay"]
    if not ap["enabled"]:
        add("airplay", "enabled", "AirPlay", "off", "Disabled in the configuration.")
    else:
        for unit in ("shairport-sync", "nqptp"):
            if u.get(unit) not in ("active", "unknown"):
                add("airplay", unit, unit, "fail", f"{unit} is {u.get(unit)}.",
                    "AirPlay 2 needs both shairport-sync and nqptp (timing)." + (" Restart shairport-sync." if unit == "shairport-sync" else ""),
                    ["airplay.restart"] if unit == "shairport-sync" else [])
        if ap["available"]:
            add("airplay", "service", "AirPlay", "ok", f"Advertised as \"{ap['name']}\"" + (", a phone is connected." if ap["active"] else "."))
        else:
            add("airplay", "service", "AirPlay", "warn", "No metadata from shairport-sync yet.", f"The metadata pipe is {'present' if ap['pipe'] else 'missing'}.",
                ["airplay.restart"])
    # ---- bluetooth
    bt = f["bluetooth"]
    if not bt["enabled"]:
        add("bluetooth", "enabled", "Bluetooth", "off", "Disabled in the configuration.")
    elif u.get("bluetooth") not in ("active", "unknown"):
        add("bluetooth", "unit", "Bluetooth", "fail", f"bluetooth.service is {u.get('bluetooth')}.")
    elif not bt["available"] or not bt["powered"]:
        add("bluetooth", "adapter", "Bluetooth", "warn", "No powered adapter.", "Check `bluetoothctl show`; the Pi's adapter is hci0.")
    else:
        add("bluetooth", "adapter", "Bluetooth", "ok", f"Adapter on; {bt['paired']} paired device(s)" + (", one connected." if bt["connected"] else "."))
    # ---- display
    d = f["display"]
    if d["face_clients"]:
        add("display", "face", "Face", "ok", f"The face is connected (since {d['face_clients'][0]['connected_at'][11:16]}), showing {d['face_mode']}.")
    elif not f["system"]["sim"]:
        sup = f.get("supervisor") or {}
        add("display", "face", "Face", "fail" if u.get("dawn-face") not in ("active", "unknown") else "warn",
            f"dawn-face is {u.get('dawn-face')} and the face is not connected.",
            "Restart the kiosk." + (f" Dawn restarts it by itself after {sup['face_absent_s']} s without a face." if sup.get("enabled") else ""),
            ["display.restart_face"])
    if d["backlight"] in ("none",):
        add("display", "backlight", "Backlight", "warn", "No backlight control: brightness cannot follow the room.",
            "DSI panels expose /sys/class/backlight; HDMI panels use the software dimmer (display.backlight.driver: overlay).")
    elif d["backlight"] == "sysfs" and not d["sysfs_writable"]:
        add("display", "backlight", "Backlight", "fail", f"{d['sysfs']}/brightness is not writable by the dawn user.",
            "The udev rule in deploy/udev/99-dawn.rules grants the video group write access; replug or reboot after installing it.")
    else:
        add("display", "backlight", "Backlight", "ok", f"{d['backlight']} at {d['brightness']}% ({d['mode']}).")
    if d["sensor_found"]:
        add("display", "sensor", "Light sensor", "ok", f"{d['sensor']}: {d['lux']} lx" + (", night palette" if d["night"] else "") + ".")
    else:
        add("display", "sensor", "Light sensor", "info", "Not found: brightness and the night palette follow sunrise and sunset.",
            "The VEML6030 sits on I2C bus 1 at 0x10; check `i2cdetect -y 1`. Sleep mode's dark and bright triggers need it.")
    # ---- inputs
    i = f["inputs"]
    if i["encoder"] or i["button"]:
        last = i["last"]
        add("inputs", "gpio", "Encoder and button", "ok" if i["backend"] else "warn",
            f"{i['backend'] or 'no'} backend; " + ("encoder" if i["encoder"] else "") + (" and " if i["encoder"] and i["button"] else "")
            + ("big button" if i["button"] else "") + " enabled" + (f"; last input {last['event']} {ago(last['age_s'])}." if last else "."))
    # ---- weather
    w = f["weather"]
    if not w["enabled"]:
        add("weather", "enabled", "Weather", "off", "Disabled in the configuration.")
    elif w["error"] and (not w["available"] or w["stale"]):
        add("weather", "fetch", "Weather", "fail" if not w["available"] else "warn", f"Last fetch failed: {w['error']}",
            "Needs the internet (see Network); the face keeps showing the cached forecast, marked stale.")
    elif w["available"]:
        add("weather", "fetch", "Weather", "warn" if w["stale"] else "ok", f"Forecast from {w['fetched_at'][11:16] if w['fetched_at'] else '?'}" + (" (stale)." if w["stale"] else "."))
    else:
        add("weather", "fetch", "Weather", "warn", "No forecast yet.")
    # ---- system
    s = f["system"]
    if s["config_error"]:
        add("system", "config", "Configuration", "fail", f"config.yaml was rejected: {s['config_error']}", "Fix the value under Settings → All options; the last good config is in use.")
    if s.get("data_away"):
        _data_away(s, add)
    elif s.get("db_mode") == "memory":
        add("system", "database", "Database", "fail", f"{s.get('db_path')} could not be opened or read at start ({s.get('db_open_error')}); dawn-core runs on an empty in-memory database: "
            "no alarms, presets or stations are known.",
            "The face rings by itself at the time of the last alarm it heard of. " + _dir_hint(
                s, f"Run the installer (sudo /opt/dawn/deploy/install.sh --update): it makes the data directory the dawn user's (or mounts Dawn's disk there, once it is "
                   f"sure it holds Dawn's data) and starts Dawn again; ls -ld {s.get('data_dir')} shows what is there now.",
                "Check the SD card (dmesg, fsck); restore a backup once the storage is sound; a reboot may be enough after a card remount."))
    elif s.get("db_mode") == "ro":
        stale = " Its write-ahead log could not be read, so alarms changed since the last checkpoint are missing here; the face rings from what it last heard." if s.get("db_stale") else ""
        add("system", "database", "Database", "fail", f"{s.get('db_path')} could only be opened read-only at start ({s.get('db_open_error')}): the alarms and settings are read from it, nothing can be saved.{stale}",
            "Alarms ring as saved; changes made now are lost at the next restart. " + _dir_hint(
                s, "Run the installer (sudo /opt/dawn/deploy/install.sh --update): it makes the data directory the dawn user's and starts Dawn again.",
                "The storage has probably gone read-only (a failing SD card, or ext4 errors at boot). Check dmesg and reboot once the card is sound."))
    if s.get("db_write_errors"):
        add("system", "db_writes", "Saving to storage", "fail", f"{s['db_write_errors']} write(s) to the database failed since start; last: {s['db_last_write_error']}.",
            "The storage may have gone read-only (a failing SD card) or be full; see Data storage. Alarms keep working from memory, but changes made now are lost at the next restart.")
    sup = f.get("supervisor")
    if sup is not None:
        if not sup.get("enabled"):
            add("system", "supervisor", "Self-repair", "info", "Off (system.supervisor.enabled): nothing that fails is restarted by dawn-core; systemd alone restarts what exits.")
        else:
            reps = sup.get("repairs_24h") or []
            rec = sup.get("recovered") or {}
            if reps:
                failed = [r for r in reps if not r.get("ok")]
                what = sorted({r["what"] for r in reps})
                last = reps[-1]
                add("system", "supervisor", "Self-repair", "fail" if failed else "warn",
                    f"{len(reps)} restart{'s' if len(reps) > 1 else ''} in the last 24 hours ({', '.join(what)}); last at {last['at'][11:16]}: {last['what']}, {last['reason']}: {last['message']}."
                    + (f" {len(failed)} could not be done." if failed else ""),
                    "Something keeps breaking; the journal around those times says why (System → Logs). Repairs of the same thing wait longer each time it comes back.")
            else:
                add("system", "supervisor", "Self-repair", "ok", "Nothing needed restarting in the last 24 hours." + (f" Started late: {', '.join(sorted(rec))}." if rec else ""))
            if sup.get("wifi_driver_recovery") and (sup.get("wifi_driver_tries") or 0) >= 2:
                add("network", "wifi_driver", "Wi-Fi adapter", "fail",
                    "The Wi-Fi adapter stayed missing or unavailable after NetworkManager was restarted twice.",
                    "Reboot the clock (Settings → Reboot). If it keeps happening, check the power supply: under-voltage can drop the Wi-Fi chip.")
    pw = f.get("power")
    if pw and pw.get("mode") != "off":
        mins = (pw.get("cool_today_s") or 0) // 60
        state = "cool now" if pw.get("cool") else "normal"
        extra = ", the radio paused" if pw.get("dab_paused") else ""
        extra += f", the CPU capped at {pw['cpu_cap_mhz']} MHz" if pw.get("cpu_cap_mhz") else ""
        add("system", "cool", "Cool mode", "info", f"{pw.get('mode', '?').capitalize()}: {state} ({pw.get('reason', '')}{extra}); {mins} min in cool mode today.")
    _heat(f, add)
    ur = f.get("update_result")
    if ur and ur.get("status") == "rolled_back":
        add("system", "update", "Software update", "warn",
            f"The update at {str(ur.get('at', ''))[:16].replace('T', ' ')} was rolled back to {ur.get('from', '?')}: {ur.get('message', '?')}.",
            "Dawn runs the version it had before. /var/log/dawn-update.log says what went wrong; try again later or report it.")
    elif ur and ur.get("status") == "ok" and ur.get("version"):
        add("system", "update", "Software update", "ok", f"Updated to {ur['version']} ({ur.get('to', '?')}) at {str(ur.get('at', ''))[:16].replace('T', ' ')}.")
    lp = f.get("loops")
    if lp is not None:
        if lp["dead"]:
            add("system", "loops", "Background loops", "fail",
                "Not running: " + "; ".join(f"{n} ({why})" for n, why in lp["dead"].items()) + ".",
                "dawn-core restarts them by itself (5 s, 30 s, then 120 s apart); if one that drives the alarms or the face stays down, "
                "systemd restarts dawn-core. The journal says why (System → Logs).")
        else:
            add("system", "loops", "Background loops", "ok", f"All {lp['watched']} loops inside dawn-core are running.")
    tf = [t for t in f.get("task_failures") or [] if time.time() - float(t.get("at") or 0) < 24 * 3600]
    if tf:
        names = sorted({t["name"] for t in tf})
        add("system", "tasks", "Background tasks", "warn",
            f"{len(tf)} background task{'s' if len(tf) > 1 else ''} failed in the last 24 hours ({', '.join(names)}); last: {tf[-1]['error']}.",
            "Each was logged with its traceback (System → Logs). Alarms are not affected by these.")
    for name, err in s["failed_services"].items():
        add("system", f"svc.{name}", f"Service {name}", "fail", f"Failed to start: {err}", "See System → Logs.")
    th = s["throttled"]
    if th:
        now_bits = th & 0xF
        add("system", "power", "Power and throttling", "fail" if th & 0x1 else "warn", ", ".join(s["throttle_flags"]) + f" (0x{th:x}).",
            "Under-voltage: use the 5 V 3 A supply directly, no hub or long thin cable." if th & 0x10001 else
            "Throttling from heat: give the heatsink air." if now_bits or th & 0xE0000 else None)
    elif th == 0:
        add("system", "power", "Power and throttling", "ok", "No under-voltage or throttling since boot.")
    t = s["cpu_temp_c"]
    if t is not None:
        add("system", "temp", "CPU temperature", "ok" if t < 75 else "warn" if t < 82 else "fail", f"{t:.1f} °C.",
            None if t < 75 else "The Pi slows itself down from 80 °C; give the case ventilation.")
    if s["mem_used_percent"] is not None and s["mem_used_percent"] > 90:
        add("system", "memory", "Memory", "warn", f"{s['mem_used_percent']:.0f}% in use.")
    for key, label in (("disk_data", "Data storage"), ("disk_root", "System storage")):
        dk = s[key]
        if dk and dk["total"]:
            free_pct = dk["free"] / dk["total"] * 100
            status = "ok" if free_pct >= 10 and dk["free"] > 200e6 else "warn" if dk["free"] > 50e6 else "fail"
            add("system", key, label, status, f"{dk['free'] / 1e9:.1f} GB free of {dk['total'] / 1e9:.1f} GB ({free_pct:.0f}%).",
                None if status == "ok" else "Free space: old journal logs (`journalctl --vacuum-size=50M`) or files under /var/lib/dawn/media.")
    hb = s["heartbeat_age_s"]
    if hb is not None and hb > 30:
        add("system", "heartbeat", "Watchdog heartbeat", "fail", f"Last heartbeat {ago(hb)}.", "dawn-core is stalling; systemd restarts it after 60 s.")
    down = [n for n, v in f["units"].items() if v in ("failed",)]
    if down:
        add("system", "units", "Services", "fail", "Failed: " + ", ".join(down) + ".", "See each area above, and System → Logs.")
    if s["error_count"]:
        last = s["errors"][-1]
        add("system", "errors", "Recent errors in the log", "warn", f"{s['error_count']} error(s) in the recent log; last at {last['ts'][11:]}: {last['logger']}: {last['msg'][:160]}",
            "The full log is under System → Logs.")
    add("system", "version", "Software", "info", f"dawn-core {s['version']}" + (f" ({s['git_rev']})" if s["git_rev"] else "") + f" on {s['model']}, up {ago(s['uptime_s']).replace(' ago', '')}.")
    return c
