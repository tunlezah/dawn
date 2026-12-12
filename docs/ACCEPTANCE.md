# Acceptance checklist

Each item lists how it is covered in the simulator (automated or scripted) and
the on-device procedure. "sim" steps use `scripts/simctl.sh start` and the hub at
http://localhost:8099/.

- [x] **Weekday alarm set to a DAB+ station rings at 06:30, ramps 10%→70% over 60 s,
  skips a NSW public holiday, snoozes on screen tap, stops on a 2 s hold (or the big button).**
  - sim/tests: `core/tests/test_scheduler.py` (weekday/holiday/DST), `test_alarm_engine.py`
    (`test_holiday_skipped_in_engine`: Labour Day NSW 2026-10-05 is skipped, Tuesday fires),
    `test_snooze_and_stop_restore_volume`; ramp verified live (volume 10 → 36 → 60 over a 4 s test ramp);
    Playwright `face.spec.ts` "ringing: a tap snoozes, the button stops" and "ringing: holding the
    screen for 2 s stops without snoozing".
  - device: create the alarm in *Alarms* with source = station, volume 70, ramp 60, *Skip public
    holidays* (NSW). Use *Test ring* to hear the ramp; tap the screen (snooze), hold it 2 s (stop).

- [x] **Unplug the SDR: the same alarm rings the chime within 15 s of the trigger.**
  - sim: hub *SDR plugged → off*, then *Alarms → test ring* on the DAB alarm: the chime starts
    immediately (`ring_fallback reason="no SDR"`). With the SDR present but no audio flowing
    (hub *Audio flowing → off*) the chime takes over at `fallback_after_s` (15 s default; 4 s in the
    scripted check). welle-cli gets one restart attempt after 3 s when it is unreachable. A DAB alarm
    whose preparation (5 minutes ahead) already found no SDR or no signal starts on the chime at once:
    `test_alarm_robustness.py::test_a_dab_alarm_that_will_not_play_starts_on_the_chime`.
  - device: pull the stick, trigger the alarm, expect the chime ≤ 15 s; `journalctl -u dawn-core`
    shows `ring_fallback` and `dab_restart`.

- [x] **Nothing can be heard (no mpv, no chime): the alarm climbs to the backup tone and the face beeps
  along.**
  - sim: hub *Audio flowing → off*, then a test ring: chime, then the backup tone after 8 s; the face
    says "backup tone" and beeps (Playwright "ringing: when nothing can be heard it climbs to the backup
    tone…"). Tests: `test_silent_source_then_silent_chime_reach_the_backup_tone`,
    `test_everything_broken_still_reaches_the_backup_tone`, `test_buzzer.py` (player cascade, GPIO).
  - device: `sudo mv /usr/bin/mpv /usr/bin/mpv.off`, ring a test alarm: the backup tone within ~10 s and
    `journalctl -u dawn-core | grep "backup tone"` names the player; then `sudo systemctl --user -M
    dawn@ stop pipewire pipewire.socket` (or kill PipeWire) and ring again: it plays via `aplay` on the
    card. Put mpv back.

- [x] **A DAB alarm is ready minutes ahead: tuned, in sync, scans refused.**
  - sim: an alarm on a station of another channel 2 minutes out: the tuner moves within seconds,
    *Home → Next alarm* says "Ready to ring", `POST /api/dab/scan` answers 409; it rings on the radio at
    the minute (checked live; tests `test_a_dab_alarm_is_tuned_and_checked_minutes_ahead`,
    `test_scans_wait_for_a_dab_alarm_and_retunes_wait_while_it_rings`).
  - device: the same with a real station; `journalctl -u dawn-core | grep prepar`.

- [x] **dawn-core crashing during a ring or a snooze does not drop it.**
  - sim: `kill -9` the core process while an alarm rings: the launcher restarts it and the same ring
    carries on within seconds (checked live: back in 3.5 s, `ring_restored`). Tests
    `test_a_ringing_alarm_carries_on_after_a_restart`, `test_a_snoozed_alarm_stays_snoozed_across_a_restart`.
  - device: `sudo systemctl kill -s KILL dawn-core` during a ring; it rings again after the restart.

- [x] **dawn-core down at alarm time: the face rings by itself.**
  - Playwright "core not answering at alarm time: the face rings by itself, snoozes and stops locally".
  - device: `sudo systemctl stop dawn-core` a minute before an alarm; ~45 s after the alarm the face shows
    "backup alarm · Dawn is not responding" and beeps; tap snoozes, hold stops. Start dawn-core again.

- [x] **Supporting programs that fail are restarted by dawn-core itself; what it did is visible.**
  - tests: `core/tests/test_supervisor.py` (a failed unit restarted once, then only after the backoff, never when
    not enabled; Dawn's own unit stopped for 30 s; the kiosk with no face for 150 s, not while Chromium is still
    starting, a frozen page by its missing pings; welle-cli not answering, left alone while an alarm rings;
    wireplumber failed and the audio set up again; a stale dawn-timed status; the backoff healing; a service
    inside dawn-core started again). `test_api_smoke.py` (the face's pings), `test_diagnostics.py` (the
    Self-repair and Database checks).
  - sim: on the hub, list `gpsd` under *Failed services*: within 15 s *Diagnostics → System → Self-repair* shows
    "gpsd, failed: restarted gpsd" and the unit is active again; list it again at once and nothing happens until
    the minute's backoff has passed.
  - device: `sudo pkill -STOP chromium` (the kiosk freezes; the unit stays active): about 2.5 minutes later
    `journalctl -u dawn-core | grep supervisor` shows "dawn-face: no face connected for 150 s; restarted dawn-face"
    and the face is back. `sudo pkill -STOP welle-cli`: the decoder is restarted after 45 s. `systemctl --user -M
    dawn@ kill -s KILL wireplumber` three times quickly (start limit): it is started again within 15 s and
    audio plays. `sudo systemctl kill -s STOP dawn-timed`: restarted once its status file is 5 minutes old.
- [x] **A database or config file that cannot be read at boot does not stop dawn-core or its alarms.**
  - tests: `core/tests/test_db_engine.py` (read-only, unreadable and corrupt files), `test_config.py` (one bad
    section, unreadable YAML, `--check`), `test_alarm_support.py` (`alarms.degraded`), `web/e2e/backup.unit.spec.ts`
    (the face keeps the alarm it heard when core has lost its own).
  - device: `sudo mount -o remount,ro /var/lib/dawn` (own partition) or `sudo chattr +i /var/lib/dawn/dawn.db`, then
    `sudo systemctl restart dawn-core`: it comes up, *Diagnostics → System → Database* says read-only, the alarms
    are listed and ring. Put `rotation: 45` under `display:` in `/etc/dawn/config.yaml` and restart: it comes up
    with the default rotation and *Configuration* names the section.
- [x] **A read-only or full SD card, or a damaged alarm row, does not stop alarms.**
  - tests: `test_alarm_rings_once_with_a_read_only_database`, `test_event_log_failure_does_not_stop_an_alarm`,
    `test_one_malformed_alarm_does_not_stop_the_others`, `test_a_failing_publish_does_not_lose_the_alarm`.
    *Diagnostics → System → Saving to storage* reports failed writes.

- [x] **Cover the lux sensor: face dims to night palette within 3 s; uncover: returns within 3 s;
  slider override holds until sunrise.**
  - sim/tests: `test_brightness.py::test_night_threshold_scenario_within_three_seconds`; live check:
    lux 150 → 0.5 gives palette `night` within 1 s and brightness 6 % by 3.2 s; back to 150 restores
    within 3.2 s. Manual slider → `mode=manual`, `manual_until=<next sunrise>`. Playwright
    "night palette follows the light sensor". Since 0.3.1 the palette waits for "Not before" (21:45)
    between sunrise and that time; the dimming does not (`test_night_palette.py`).
  - device: cover the VEML6030 after 21:45, or with *Display → Night palette → Not before* off; use the slider in *Display* or the face menu; *Display* shows
    "until sunrise".

- [x] **Pull the GPS: status shows DAB as active source within 2 min, then NTP if the SDR is also
  removed.**
  - sim: hub *GPS fix → off*: `time_sources.active` = DAB within one chrony poll; *SDR plugged → off*:
    active = NTP. `test_timesync.py` covers the chrony parsing and selection logic.
  - device: unplug the GPS; chrony reselects within its poll interval (≤ 2 min with `poll 4`);
    *Status → Time* shows the selected source and offsets.

- [x] **Play from an iPhone via AirPlay and from Android via Bluetooth; metadata appears on the face;
  an alarm interrupts both and playback resumes after stop.**
  - sim: hub *iPhone: AirPlay start* (title/artist/artwork on the face), *Android: Bluetooth play*
    (queued behind AirPlay), *Alarms → test ring* (both paused, Pause sent to the phone), stop →
    AirPlay resumes; AirPlay stop → Bluetooth resumes. `test_arbiter.py` and `test_airplay_meta.py`.
  - device: pair the Android phone from *Audio → Bluetooth → Pair new device*; choose "Dawn" in the
    iPhone AirPlay menu.
- [x] **The face control bar works by touch: ◀◀ ❚❚ ▶▶ control a Bluetooth phone (AirPlay has no bar:
  shairport-sync cannot remote-control the sender in AirPlay 2 mode), ◀ ☆ ▶ cycle and star
  presets; a tap opens the menu sheet with the volume slider and the Standby tile (hold 3 s to
  shut down); left alone for `display.ambient_after_s` the player gives way to the ambient
  clock and a tap brings it back.**
  - sim: Playwright `face.spec.ts` "playing: the control bar stars the station…", "menu sheet:
    the slider sets the volume and the Standby tile is the big button", "menu sheet: holding
    Standby shows the shutdown countdown…" and "AirPlay: artwork, device, progress and
    transport; idle switches to the ambient clock".
  - device: tap the star while a station plays → it appears under *Radio → Presets*; pause from
    the bar → the phone pauses; wait 20 s → ambient clock with the track in the strip.

- [x] **Face reaches standby within 40 s of power-on with no network.**
  - design: `dawn-core` starts every service independently (failures are logged, not fatal), the
    weather/hotspot/chrony paths are non-blocking, `dawn-face` waits only for `/api/health`; the
    setup hotspot appears after `wait_for_network_s` (45 s) without blocking standby.
  - device: boot with Wi-Fi disabled; the clock shows within ~40 s on a Pi 4 (Chromium start
    dominates); measure with `systemd-analyze blame`.

- [x] **Same image boots on a Pi 3B+ with the HyperPixel fallback and on a Pi 5 with the DSI panel.**
  - design: `install.sh` detects the board and panel (DRM connectors, config.txt), writes
    `vc4-kms-dpi-hyperpixel4` or `vc4-kms-dsi-7inch` (Waveshare 43H); the backlight driver is
    chosen at runtime (sysfs / PWM / overlay); low-power boards get the low-CPU face. The code uses
    `lgpio` so GPIO works on Pi 3/4/5/Zero 2 W.
  - device: run `sudo ./deploy/install.sh` on each board (`--display hyperpixel4` if the panel is not
    yet attached at install time) and check *Status → Hardware*.

- [x] **Sleep mode: at bedtime or when the room goes dark the face shows the small amber clock
  with the next alarm and a weather icon; it moves every 2 minutes; a tap wakes the full face
  dimly; an alarm wakes it; it ends at the morning time, before the alarm or when it is light.**
  - tests: `core/tests/test_sleep.py` (whole nights minute by minute: bedtime OR dark, each
    trigger alone, dark winter morning stays awake, wake before the alarm or its light wake,
    lamp in the night and back to sleep, bright morning, ringing, boot and clock steps, no
    sensor, manual, the face/backlight/tap/peek path through the API); Playwright
    "sleep mode: the clock alone; it moves, a tap wakes the full face, ringing wins",
    "sleep mode with the screen off" and "display: sleep mode can be turned on…".
  - device: *Display → Sleep mode* on, *Sleep now*: the backlight drops to its minimum and the
    amber clock appears; tap → full face at 15 %; tap again → menu. Cover the light sensor for
    a minute in the evening → sleep; switch a lamp on → awake after 20 s.

- [x] **Diagnostics finds and explains a fault in each chain, and the fix buttons work.**
  - tests: `core/tests/test_diagnostics.py` (every check against canned facts, chains, API
    isolation, actions); Playwright "diagnostics: from More…" and "an unplugged GPS shows as a
    problem with its fix, and clears".
  - sim: on the hub, unplug the SDR, the GPS, set DAB SNR to 6 or GPS signal to 27, take the
    network down or list `gpsd` as failed: *Diagnostics* names the failing step, and the fix
    buttons (restart gpsd, poll sources, retune, gain, test tone) report what they did.
  - device: unplug the GPS and the SDR in turn; *Diagnostics* names them within a minute
    (*Check again* for at once); *Time sync* shows chrony moving to the next source.

- [x] **Alarms are managed on the clock itself: listed (on, off, the next one), added, edited, switched on and
  off, deleted after a confirmation; by touch, and with the encoder.**
  - sim/tests: Playwright `web/e2e/alarms.face.spec.ts` (the Alarms tile and Back; the empty list; adding an alarm
    by touch with its time, days, sound, volume, label and snooze, checked in core; editing keeps the alarm's id
    and every setting not changed; on/off and the next alarm following; delete with Cancel and with Delete, from
    the list and from the editor; Cancel asking before dropping changes; an alarm with no day refused; the encoder
    adding an alarm, setting its time, putting a value back, saving, switching one off and deleting one through
    the dialog; 12-hour am / pm), `web/e2e/alarms.unit.spec.ts` (days and repeat modes, time stepping, value
    steps, validation, what goes back to core); `core/tests/test_face_alarms.py` (opening, closing, the
    timeout, sleep and heat, the knob routed to the face and back to the volume when no face is there).
  - device: tap the screen, *Alarms*; add an alarm two minutes ahead with the arrows, on today's day, a DAB station
    at 30 %; it is listed and outlined as next, and rings. Then, with the knob only: turn to the alarm's switch,
    push (off; the next alarm moves on), turn to its delete button, push, turn to *Delete*, push. A hold goes back
    to the clock.

- [x] **The clock and the web page edit the same alarms; neither overwrites the other unseen.**
  - sim/tests: Playwright "the web page and the face edit the same alarms…" (made on the face, shown on the web
    page; edited on the web page, followed by the face; switched off on the face, followed by the web page) and
    "changed elsewhere while open on the face…" (shown at once; Save asks *Use theirs* / *Keep mine*, nothing
    overwritten until asked; deleted meanwhile and saved as new); `test_face_alarms.py`
    (`test_a_stale_edit_is_refused…`, `test_a_stale_delete_is_refused`, versions that follow settings only).
  - device: open an alarm on the clock, change its time on the phone and save; the clock says it changed, and its
    Save asks.

- [x] **Alarm changes made on the clock persist, ring, and leave a ringing alarm alone; the ring keeps priority.**
  - tests: `test_an_alarm_made_on_the_face_is_there_after_a_restart`, `test_editing_another_alarm_or_the_ringing_one_does_not_disturb_the_ring`,
    `test_a_switched_off_alarm_does_not_ring_and_on_again_it_counts_from_then`, `test_the_next_alarm_follows_every_change`,
    `test_the_face_gets_the_knob_over_its_websocket_and_a_ring_takes_it_back` (push snoozes, the button stops, the knob
    returns to alarm management after); Playwright "a ring takes over alarm management…" (the Sound page's Test
    rings; snooze and stop as ever; the unsaved edit is still there) and "core goes quiet…" (says so, nothing can
    be changed, the list catches up after *Retry*).
  - device: edit an alarm and, without saving, ring a test; snooze with the knob, stop with a 2 s hold: the edit is
    still open. `sudo systemctl restart dawn-core`: the alarms are as saved.

- [x] **The GPS dongle's LED is dark: switched off when the receiver is first seen, again after a replug, back on
  with `timepulse_led: on`, and time sync is untouched.**
  - sim/tests: `core/tests/test_ubx.py` (frame bytes and Fletcher checksums for the CFG-TP5 set and poll, MON-VER,
    ACK/NAK), `core/tests/test_gps_led.py` (against the simulator's receiver model: off, the original saved once
    and only from a lit receiver, per kind; NAK and the retry with the other version byte; no answer; ACKed but
    unchanged; on restoring it byte for byte; on with nothing saved; through the fake gpsd's `?DEVICE` hexdata and
    raw watch, gpsd `-b`, waiting for gpsd's own set-up, replug and reconnect; on the serial port Dawn has open;
    the sim / none / serial / auto routes; backoff; hot reload without a new GPS client; the state and the
    `gps.led` check; the whole loop at startup, after a replug and on a config change), Playwright
    "status: the GPS receiver LED…". On the hub: *GPS LED* reads dark; *GPS plugged → off*, then *on*: blinking,
    then dark within seconds; *GPS refuses CFG-TP5 (NAK)* or *gpsd read-only (-b)* show on *Status → GPS →
    Receiver LED*; *GPS receiver* switches between the u-blox 7 and 8 models (a replug).
  - device: see the reference hardware list below.

## On-device checks: reference hardware

For the final build (Pi 4, Waveshare 43H DSI, Audio Amp SHIM + PC68-4, VEML6030, a piezo
buzzer on GPIO26, a USB microphone, no encoder, no big button, one 5 V 3 A supply), after
`sudo ./deploy/install.sh --audio hifiberry` and a reboot. The sim covers the logic (`core/tests/test_hardware_profile.py`);
these need the hardware.

- [ ] **DAB, AirPlay, Bluetooth and the chime fallback all play through the SHIM.**
  - *Audio → Output* shows the I2S amp as active and pinned; play each source in turn, then
    pull the SDR and trigger a test ring on a DAB alarm to hear the chime.
- [ ] **No pop when a stream starts or stops, or when the alarm hands over to the chime.**
  - start/stop a station, pause AirPlay, and run a DAB test ring with the SDR unplugged.
    `wpctl inspect <hardware sink id>` shows `session.suspend-timeout-seconds = 0`.
- [ ] **Mono downmix works: a left-only and a right-only test tone are both audible.**
  - `speaker-test -D pipewire -c 2 -t sine -s 1` then `-s 2` (as user dawn, with
    `XDG_RUNTIME_DIR=/run/user/$(id -u dawn)`); both channels sound from the one speaker.
- [ ] **At maximum volume loud content doesn't audibly clip, and the alarm is clearly loud
  enough at 1 m.**
  - calibrate `audio.output_ceiling_percent` as in the README, then play bass-heavy music at
    100 and run a test ring at volume 100 with the case closed.
- [ ] **Alarm management is comfortable on the panel and with the knob.**
  - every control in *Alarms* (list rows, switches, the time arrows, day buttons, keyboard keys) is hit first time
    with a finger at arm's length; text is readable from the pillow at night (night palette) and by day; with the
    knob, one detent moves the highlight by one control and a press acts on the highlighted one.
- [ ] **The GPIO buzzer is ready, beeps on demand and with the backup tone.**
  - `alarm_defaults.buzzer.gpio_pin: 26` in `/etc/dawn/config.yaml` (it is greyed out under *All options*);
    within seconds *Diagnostics → Audio → Alarms → GPIO buzzer* reads "Ready on GPIO26";
    *Beep the GPIO buzzer* gives four beeps. With the SHIM's speaker lead off, a test ring on a chime climbs
    nowhere (the software sees it playing): see the next two checks.
- [ ] **The microphone hears the speaker, and a ring it cannot hear gets the buzzer.**
  - `alarm_defaults.listen.enabled: true` in `/etc/dawn/config.yaml`; *Check the microphone* is heard in the room
    and passes with the figure it gives (note it); pressed again at once it is refused for 20 s. Ring
    a test alarm at volume 60: it stays on its source (journal: "the microphone hears it"), no beeps. Pull the
    speaker lead and ring again: within about 25 s of reaching volume 30 the piezo beeps (journal: "the microphone
    heard nothing for 20 s; the GPIO buzzer joins in") and the ring stays on its source; snooze, and the piezo is
    back as soon as it rings again (it was never heard). With the piezo's lead off as well, 20 s after that the face shows the backup
    tone. Unplug the microphone and ring once more: the ring plays as without one. Mute its capture in alsamixer
    and ring: no beeps, and *Diagnostics* says the microphone gives no signal.
- [ ] **The buzzer's pin and the microphone are not for the network to set.**
  - from another machine on the LAN, with no PIN set:
    `curl -X PATCH -H 'X-Dawn-Client: 1' -H 'Content-Type: application/json' -d '{"alarm_defaults":{"buzzer":{"gpio_pin":25}}}' http://dawn.local:8080/api/config`
    answers 403 and names `/etc/dawn/config.yaml`; the same with `{"alarm_defaults":{"listen":{"enabled":false}}}`.
    The speaker still plays, and `GET /api/diag` holds no `quiet_db`.
- [ ] **A ring nobody answers ends up on the buzzer.**
  - `alarm_defaults.buzzer.unanswered_after_minutes: 1`; a test ring left alone has the piezo join after a minute
    while the chime plays on; a snooze quietens both. Set it back to what is wanted.
- [ ] **PipeWire restarting by itself does not lose the alarm's volume or the EQ route.**
  - `sudo -u dawn XDG_RUNTIME_DIR=/run/user/$(id -u dawn) systemctl --user restart pipewire`; within 10 s the
    journal has "came back as a new node"; a test ring right after is at its volume, through the amp. Then the
    same restart with a test ring started in the same second: it sounds without delay, at its volume within a
    few seconds.
- [ ] **No encoder: its pins are left alone.**
  - `inputs.encoder.enabled: false` (an install older than 0.8.0 has it on); *Diagnostics → Audio & devices* shows
    the knob as disabled, and `gpioinfo` lists GPIO17, 27 and 22 as unused.
- [ ] **Encoder, if one is fitted: exactly one step per detent in each direction; a press registers on GPIO22.**
  - turn one detent at a time and watch the volume overlay change by `volume_step` (2); a
    full turn is 24 steps. Wrong direction: set `inputs.encoder.invert`. Push = next preset.
- [ ] **Backlight covers the full 0–255 range, and auto-dimming follows the VEML6030.**
  - `cat /sys/class/backlight/*/max_brightness` is 255; *Display* slider at 1 % and 100 %
    reads 3 and 255 in `brightness`; cover the sensor window and the face dims.
    *Status → Hardware → Light sensor* shows veml6030 at 0x10.
- [ ] **Touch lines up with the display after any rotation.**
  - with `display.rotation` set and the installer re-run, tap the four corner tiles of the
    menu sheet.
- [ ] **No phantom button events with nothing connected to GPIO23.**
  - leave it for an hour with `journalctl -u dawn-core -f`: no `button_down`/`button_up`,
    no shutdown countdown.
- [ ] **Load test: DAB playing, the face running and an alarm at maximum volume give
  `vcgencmd get_throttled` = `0x0`.**
  - run it for 10 minutes; *Status → Hardware → Power and throttling* stays green. Check the
    CPU temperature there too (passive heatsink).

- [ ] **DAB reception readings make sense on the real antenna.**
  - *Diagnostics → DAB radio*: SNR above 12 dB on the local multiplex, the spectrum a flat
    block about 1.5 MHz wide, one main peak in the impulse response, four clean peaks in the
    symbol phases. Move the antenna next to the Pi or the panel and watch SNR and FIC errors
    react; try *Tuner gain* a few steps below the AGC's choice.
- [ ] **dawn-timed reaches chrony.**
  - *Diagnostics → Time sync → DAB → chrony*: FIG 0/10 received, shared memory 2 attached
    (not a dry run), and chrony lists DAB as a source (`chronyc sources`).
- [ ] **The GPS dongle's LED stays dark, and GPS still keeps time.**
  - boot with the receiver plugged in and wait for a fix (*Status → GPS* shows 3D fix): the LED stays dark. *Status
    → GPS → Receiver LED* reads "Off · LED dark"; `journalctl -u dawn-core | grep dawn.gps.led` shows the receiver
    (u-blox 7 or 8, how it was identified) and "time pulse disabled … (CFG-TP5 version 0)" (1 on a u-blox 8).
  - `chronyc sources` still lists `#? GPS` / `#- GPS` / `#+ GPS` with a non-zero reach (SHM 0 usable, not `x` or
    `?`), and the face's GPS dot still shows.
  - optional, read the receiver itself: `ubxtool -P 14 -p CFG-TP5` (`-P 18` for a u-blox 8; ubxtool is in
    gpsd-clients and goes through gpsd): the `flags` value has bit 0 (active) clear, e.g. `0xf6`, and both pulse
    lengths are 0. `/var/lib/dawn/gps-timepulse.json` holds the receiver's own setting.
  - unplug the dongle, wait 5 s, plug it back in: it blinks again from its factory setting once it has a fix, and is
    dark again within 30 s (*Status → GPS → Receiver LED* back to "Off").
  - set `time_sources.gps.timepulse_led: on` (*Settings → All options*, or `config.yaml`): within a few seconds the
    LED blinks again once a second, with no restart; set it back to `off` and it goes dark.
- [ ] **Sleep mode is dim enough in a dark bedroom, and the burn-in measures are invisible.**
  - lights off at night: the sleep clock is readable but does not light the room; the backlight
    floor is the panel's real minimum (measure once). In the day, the pixel orbit is not
    noticeable and the status strip fades after two minutes in Standby.

## Automated test inventory

| Area | Tests |
|---|---|
| Config schema, hot reload, API | `test_config.py`, `test_api_smoke.py` |
| Scheduling: DST gap/overlap, leap day, skip-next, holidays, leave, grace | `test_scheduler.py`, `test_holidays.py`, `test_alarm_engine.py` |
| Alarm robustness: the ladder to the backup tone, own players, snooze/stop during a start, storage failures, bad rows, restarts, preparation, tuner holds, inputs and backlight while ringing | `test_alarm_robustness.py`, `test_alarm_support.py`, `test_buzzer.py`, `web/e2e/backup.unit.spec.ts` |
| The ring's guard: the GPIO buzzer joining (output missing, nobody answering), its retry, the microphone's verdict and every way it is no judge; the GPIO buzzer's pin, test and recovery | `test_ring_guard.py`, `test_buzzer.py` |
| The microphone check: loudness, the card, the capture process, the check (heard, not in a loop), the room's noise, what is kept and what is shown, a record it did not write; the Diagnostics rows and actions | `test_listener.py` |
| The buzzer's pin and the microphone's switch are set on the clock only (PATCH, PUT, restore); card listings a USB device cannot write into | `test_security_fixes.py`, `test_listener.py`, `test_buzzer.py` |
| The output after a PipeWire restart: new ids, the same ids, a late EQ chain, refused and hung commands, heat protection | `test_audio_reselect.py` |
| Self-repair: units, the kiosk, welle-cli, PipeWire, dawn-timed, services inside core, the backoff; the database and config fallbacks at boot | `test_supervisor.py`, `test_db_engine.py`, `test_config.py` |
| Arbiter priority, duck/pause/resume | `test_arbiter.py` |
| Input semantics (button/encoder/touch, hold countdown; nothing powers off while ringing) | `test_input_controller.py`, `test_alarm_robustness.py` |
| Reference hardware: volume ceiling, EQ limits, sink pinning, throttle flags, encoder on mock GPIO | `test_hardware_profile.py` |
| Brightness curve, hysteresis, slew, 3 s scenario | `test_brightness.py` |
| Time sources: chrony parsing, NMEA | `test_timesync.py` |
| DAB: mux parsing, SID normalisation, scan order, monograms | `test_dab.py` |
| dawn-timed: FIC/FIG 0/10 round trip, SHM layout, utctime | `dawn-timed/tests/test_fic_shm.py` |
| Weather WMO mapping, forecast hours; the scene's hour, kinds, seasons and moon | `test_weather.py`, `web/e2e/forecast.unit.spec.ts`, `web/e2e/face.spec.ts` |
| AirPlay metadata pipe | `test_airplay_meta.py` |
| Wi-Fi parsing, backup/restore | `test_net_backup.py` |
| Sleep mode planner (bedtime/dark/morning/alarm/bright, DST, boot, steps) and its face path | `test_sleep.py` |
| Diagnostics: every check, the time chains, history, actions, API | `test_diagnostics.py` |
| Time sources: chrony selectdata/ntpdata/sourcestats/activity, gpsd SKY/TOFF, NMEA GSV/GSA | `test_timesync.py` |
| DAB: upstream mux.json (labels, fct0 sync, errors, TII), welle args, gain index | `test_dab.py` |
| GPS receiver LED: UBX framing and checksums, CFG-TP5 poll and set, ACK/NAK and the version retry, the saved original, gpsd and serial routes, waiting for gpsd, replug and reconnect, hot reload, status and diagnostics | `test_ubx.py`, `test_gps_led.py`, Playwright "status: the GPS receiver LED…" |
| Alarm management on the face: alarm versions and If-Match, `face.alarms_open`, the encoder routed to the face, persistence, edits during a ring | `test_face_alarms.py` |
| Alarm management on the face: the editor's logic; touch, encoder, sync with the web page, conflicts, a ring on top, core away | `web/e2e/alarms.unit.spec.ts`, `web/e2e/alarms.face.spec.ts` |
| UI smoke (face + control) against the simulator | `web/e2e/*.spec.ts` |
