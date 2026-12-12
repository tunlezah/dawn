# Decisions

Short records of the choices made while building Dawn, newest at the bottom of
each section. Every entry says what was decided and why, so it can be revisited.

## Repository layout

- **Three Python packages, one web app.** `core/` (`dawn_core`), `dawn-timed/`
  (`dawn_timed`) and `sim/` (`dawn_sim`) are separate installable packages so the
  Pi only needs `core` + `dawn-timed`, and the laptop simulator never ships to the
  device. The web app builds both UI targets from one Vite project.
- **Default branch is `main`.** The repository was empty; `main` matches GitHub's
  default.

## Configuration

- **`/etc/dawn/config.yaml` is the single source of truth for every option.**
  The schema is a pydantic model (`dawn_core.config.schema`), exported as JSON
  Schema at `/api/config/schema`, so the control UI can render an editor for
  *any* section without a bespoke page. Volatile runtime state (current volume,
  current source, scan results, alarm fire history) lives in SQLite instead.
- **Hot reload by polling mtime every 2 s** rather than inotify: no extra
  dependency, works on every filesystem (including overlayfs), and 2 s latency
  is fine for a config file.
- **A config file that fails validation does not stop dawn-core.** It used to: a hand edit with one
  bad value, or a key from a newer version, crash-looped core at boot and left only the face's own
  backup alarm. `load_config_lenient` validates each top-level section on its own, keeps the ones that
  pass, takes the defaults for the rest (and for unknown keys) and reports what it dropped; the error
  shows under *Diagnostics → System → Configuration* and `dawn-core --check` exits 1 on it. A hot reload
  of a bad file still keeps the previous config, and now also reports the error there (it was only
  logged before).
- **Writing the file back from the UI drops comments.** We dump a clean YAML
  document; the example file in `config/` keeps the commented reference.

## Simulators

- **`DAWN_SIM=1` swaps hardware backends, not code paths.** Every hardware
  touchpoint (GPIO, I2C lux, backlight, PipeWire, welle-cli, gpsd, chrony,
  BlueZ, shairport) sits behind a small backend interface with a `real` and a
  `sim` implementation. Sim backends talk to a single "sim hub" process over
  HTTP so the laptop can poke lux, GPS fix, DAB sync, network state and inputs.
- **The fake welle-cli mirrors the real HTTP surface** (`/mux.json`,
  `/channel`, `/mp3/<sid>`, `/slide/<sid>`, `/fic`) so core and `dawn-timed`
  run unchanged against it.

## Audio

- **Priority levels are fixed integers** (alarm 100 > sleep 80 > user 60 >
  AirPlay 40 > Bluetooth 20) and one slot exists per level. A new source at a
  level replaces the previous one at that level; there is never a queue of user
  sources. Preemption ducks the lower source to 20 % for 2 s *per source gain*
  (mpv `volume`, stream mute for AirPlay/Bluetooth), not the master volume, so
  the alarm ramp and the duck never fight over the sink volume.
- **One mpv process per source family** (`dawn-chime`, `dawn-media`, `dawn-dab`),
  controlled over the JSON IPC socket. PipeWire then shows separately named
  streams, which is what the "audio flowing" detection keys on.
- **PipeWire is driven with the CLI tools** (`wpctl`, `pw-dump`, `pw-cli`,
  `pw-metadata`) instead of Python bindings: no compiled dependency, trivially
  replaceable, and the ALSA fallback (`amixer`) is the same shape.
- **"Mute and go to standby"** (big button while playing) stops the user source
  and pauses AirPlay/Bluetooth via their remote-control interface. It does not
  leave the sink muted, otherwise the next alarm would ring silently.
- **Chimes are synthesized** (`scripts/gen_chimes.py`) and committed as small
  OGG files, so the alarm works with no network and nothing to download.
- **EQ lives in a PipeWire filter-chain sink (`dawn_eq`).** When present it
  becomes the default sink and its output stream is re-targeted to the selected
  hardware sink; master volume still applies to the hardware sink. Without the
  filter chain everything works, just without tone control.
- **The reference build is one 5 V supply with an I2S amp** (Pimoroni Audio Amp
  SHIM, MAX98357A, mono ~2.5 W into a 2.5" 4 Ω driver) instead of a USB DAC, a
  class-D amp and a 12 V rail. It uses the stock `hifiberry-dac` overlay
  (`--audio hifiberry`), so it needs no new sink kind; `install.sh --update`
  keeps it by reading its own `config.txt` block.
- **Mono is mixed in software.** The SHIM's left/right/mix mode is unconfirmed,
  so the filter chain (`dawn-eq-mono.conf`) sums (L+R)/2 and sends it to both I2S
  channels: whichever the amp takes, it gets the whole programme. The stereo
  chain is kept for USB DACs.
- **Protect the driver in the graph, not with presets.** A 2nd-order 110 Hz
  high-pass sits ahead of the shelves (the PC68-4 is specified from 120 Hz) and
  stays in when the tone controls are off; bass can be cut but not boosted by
  default (`eq.bass_max_db = 0`) because each +6 dB costs 4× the power and the
  3 W amp clips first.
- **Volume ceiling as a scale, not a clamp.** The MAX98357A has a fixed gain, so
  `audio.output_ceiling_percent` maps volume 100 onto a calibrated sink level
  and every path (controls, alarm ramp, chimes, sleep fade) is scaled into it:
  the whole 0–100 range stays usable, and nothing can drive the amp into
  clipping. `audio.max_volume` remains the clamp on the user scale.
- **Pin the I2S amp by kind.** `audio.pinned_sink` also accepts a sink kind
  (`hifiberry`), because the node name differs between boards and OS releases;
  the installer sets it so a USB audio device plugged in later cannot take over
  despite `usb` ranking first in `sink_priority`.
- **No idle suspend on ALSA outputs.** The MAX98357A pops whenever the I2S clocks
  start or stop, so WirePlumber keeps the sink running when idle
  (`session.suspend-timeout-seconds = 0`, `node.pause-on-idle = false`).
- **An output is itself only under the same node (0.8.0).** PipeWire restarting by itself (a crash, an OOM kill,
  a package update) tells nobody, and every node comes back under the same name: comparing names found nothing to
  do, the backend kept aiming `wpctl` at the old id, and the `target.object` that points the EQ chain's output at
  the amp was gone with the old metadata. The chosen output is now compared by id, by `object.serial` (WirePlumber
  alone restarting can hand the same id out again) and by the core's cookie (a whole restart can hand out the same
  ids in the same order), and set up again when any differs.
- **A refused command starts a look beside it; one that hangs starts none.** `wpctl` failing at once means the
  node is gone or PipeWire is not there. The look that follows is a task of its own and no command waits for it:
  awaited in place it was quick when PipeWire answered, and with `wpctl` refusing while `pw-dump` hangs it held a
  ring's start for 8 s, twice (the unmute, then the volume), which with a short `buzzer_after_s` was longer than
  the backup tone is given to start. When the look ends it puts the volume and mute as they are by then on what is
  there, so nothing is lost by not waiting. One look at a time, the next no sooner than 5 s after the last ended
  (a ramp sets the volume twice a second). `wpctl` timing out means PipeWire answers nothing: no look, the
  periodic one will find it.

## Inputs

- **Short vs long press is decided on release**, with the shutdown countdown
  shown after 0.5 s of holding. Releasing while the countdown is visible cancels
  and does nothing else, so a 2 s press can never be mistaken for a tap.
- **Touch is routed through core** (`POST /api/face/touch`): the face never
  decides what a touch means. The controller applies the same rules to GPIO,
  the simulator and the API.
- **The encoder and big button are optional; touch is the baseline.** The menu
  sheet carries their jobs: a volume slider, and a Standby tile that sends the
  button's own `button_down` / `button_up` events, so a tap is the short press
  and a 3 s hold is the identical shutdown countdown (one controller, one set
  of semantics, whether or not the button is wired). Two exceptions live in the
  face because they are gestures, not semantics: hold 2 s while ringing = stop
  (tap = snooze, so the two stay on different gestures), and the sheet's
  keep-alive (`POST /api/face/menu/activity`) that re-arms the auto-close
  timer while a finger is on the slider or a tile. The GPIO inputs stay
  supported and auto-detected; nothing in core changed shape for them.
- **Bare encoder, internal pull-ups, no big button.** The Adafruit 377 has no
  pull-ups or + pin (a KY-040 module has both), so A, B and the switch rely on
  the SoC pull-ups; gpiozero's `RotaryEncoder` always enables them and the
  switch is a pulled-up `Button`. One full quadrature cycle is one step, which
  is one detent on this 24-detent part. The big button is not fitted, so it is
  off by default: GPIO23 is never claimed and a floating pin cannot produce
  phantom presses. The Standby tile on the face does its job.
- **The encoder is off by default too (0.8.0).** The reference build lost its knob; touch does everything. An
  encoder that is not there but still listened to is three inputs waiting for a stray wire, and the switch's job
  during a ring is snooze. Existing config files keep what they say (`enabled: true` is written in them): changing
  someone's fitted knob to off in an update would be worse than asking the owner of a removed one to switch it off.
- **Volume is on demand, not always on.** The control bar lost its − 🔊 + cell;
  the slider appears with the sheet (a tap anywhere) and the overlay is
  suppressed while the sheet is up so the two never show the same number
  twice. The ambient strip keeps its read-only level.

## DAB+

- **The stick is identified from its USB descriptors, and a swap restarts welle-cli** (0.3.0). `rtl_test -t`
  cannot open a stick that welle-cli already holds (dawn-dab starts first at boot), so it runs only when dawn-dab
  is not running (0.2.9) and the name otherwise comes from the EEPROM strings (`hw.sdr_name`, and welle-cli's own
  `receiver.hardware.name` once it has the stick open): "RTLSDRBlog" / "Blog V4" is the RTL-SDR Blog V4 (R828D),
  and the rtl-sdr-blog driver goes by the same strings to switch on its V4 handling, so a stick without them is
  treated as generic whatever its case says (`hw.is_blog_v4`, the same rule). sysinfo reads sysfs every heartbeat
  (never opening the stick); a new bus address or
  another stick restarts dawn-dab (`reason="replugged"`, not counted as a decoder failure). welle-cli left running
  when its stick goes away keeps answering on its web port with no samples, so neither the supervisor (which
  restarts only an unreachable decoder) nor the udev rule (which only starts a stopped unit) would recover it.
  A decoder that cool mode stopped is left stopped: it opens the new stick when it starts.
- **welle-cli runs as its own unit (`dawn-dab`)** and core talks to it over HTTP
  only. Core writes `/var/lib/dawn/dab.env` (`DAWN_DAB_CHANNEL`, `DAWN_WELLE_ARGS`)
  so a restart, by us or by systemd, comes back on the last-used channel. The
  exact welle-cli flags are config (`dab.welle_args`), because the carousel/PAD
  flags differ between welle.io versions.
- **welle-cli decodes on demand by default (`-w 8000`).** Upstream `-C` needs a
  programme count (`-C 1 -P` cycles one programme at a time for slides and DLS on
  every station); the old default `-C -P` silently disabled the carousel and the
  unit's fallback `-w 8000 -C` made welle-cli exit. The carousel costs CPU and
  heat on a Pi in a closed case, and the station playing already decodes its
  slides and DLS, so it stays an option (documented in the schema) rather than
  the default. Invalid `-C`/`-P` combinations are dropped when `dab.env` is
  written, existing configs included, with a log line saying so.
- **`dab.gain` is in dB; welle-cli's `-g` is an index** into the R820T/R828D
  gain table, so the nearest step is sent. Null or negative = AGC.
- **Service ids are normalised to lowercase hex without `0x`** (`1002`), whatever
  welle-cli emits, and that form is used in `dab:<sid>` references, presets and
  logo URLs. Requests *to* welle-cli (`/mp3/…`, `/slide/…`) use `0x1002`: welle
  parses a bare number as decimal and throws on one starting with a letter.
- **"Sync" means the ensemble is being decoded right now**: upstream welle-cli has
  no sync flag, so it is read from `time_last_fct0_frame` (FIG 0/0 arrives about
  every 12 s in mode I; older than 30 s = no sync). The channel comes from
  `GET /channel` because mux.json does not carry it. SNR is mapped 0–20 dB to a
  0–100 signal figure.
- **The latest MOT slide per service is the station logo** (`/var/lib/dawn/logos/`),
  served from `/api/dab/logo/<sid>`; with no slide the same URL returns an SVG
  monogram tile (two letters, colour hashed from the SID). One URL, no client logic.
- **The stick is named from sysfs, never by opening it at boot.** `rtl_test -t` opens the stick to read the tuner,
  and at boot it raced welle-cli starting at the same moment. The USB strings in sysfs (manufacturer `RTLSDRBlog`,
  product `Blog V4`) already say what it is; welle-cli's own name (`receiver.hardware.name`) replaces it once it
  answers, and `rtl_test` runs only while dawn-dab is not active.
- **A decoder that answers but does not sync is a fault of the decoder only on a channel known to be good.** welle-cli
  exits when the USB transfer fails (systemd restarts it), but when samples simply stop arriving it keeps answering
  and never syncs. No sync on a channel a scan found at 6 dB or better, with no scan running, is that case; on a
  channel never scanned (or weak) it is reception, and restarting would not help. The supervisor restarts after
  `no_sync_restart_s` (180 s) with its usual backoff, and never while an alarm on the radio rings or is snoozed (the
  ring restarts once by itself after 20 s). Three restarts in a row escalate to re-enumerating the stick
  (`dawn-usb-reset`: de-authorise and re-authorise only 0bda:2838/2832, no arguments); whole-hub power cycling
  (`uhubctl`) is ruled out because it drops the GPS and the rest of the bus. Still nothing after three minutes is a
  Diagnostics failure asking for a replug, with the under-voltage history, since a weak supply is the usual cause.
- **An alarm's own decoder restart is a step under way, not a failure.** Preparation counts two failed checks as "start
  on the chime"; a restart it asked for itself (no sync on a good channel, seen on two checks 30 s apart, once per
  alarm) reports `tuning` for the minute it takes to come back, so the five-minute window is used to recover.
- **Build pinned releases and check the link.** `RTLSDR_REF`/`WELLE_REF` default to tags, recorded in
  `/usr/local/share/dawn/versions.json`; an install from before refs were recorded is not rebuilt just for that. After
  building, `ldd welle-cli` must show librtlsdr from `/usr/local/lib`: welle built before the blog library links the
  distro one and silently lacks V4 support, so it is rebuilt once, and a warning file shows in Diagnostics if it still
  does. The DVB blacklist is written on every run.
- **Dropouts are logged with heat and power.** A stick leaving the bus or sync lost for a minute after it was there is a
  `dab_drop` event carrying the SoC temperature and `get_throttled` flags, so a night of dropouts can be matched with
  under-voltage or heat.
- **Scans stop DAB playback** (retuning kills the stream) and refuse to run while
  a DAB alarm is ringing; afterwards welle is retuned to the channel it was on.

## Alarms and timers

- **Scheduling is a pure function** (`alarms/scheduler.py`) over an `AlarmSpec`,
  a time zone and a holiday predicate, so DST, leap days, holidays, skip-next and
  leave can be unit-tested without a clock. Non-existent local times
  (spring-forward gap) are normalised through UTC and ring an hour later on the
  wall clock; ambiguous times (fall-back) use the first occurrence. Either way an
  alarm rings exactly once per scheduled day.
- **No double fire, no skip, on clock steps.** Each alarm remembers the last
  occurrence it handled (`last_fired_occurrence`); the 1 Hz tick only fires an
  occurrence that is newer than that. A backwards step (chrony `makestep`)
  therefore cannot re-fire; a forward step fires if within the 10-minute grace
  window and logs a miss otherwise.
- **An alarm answers only for occurrences after it was created, edited or switched
  on**: those moments are stored as handled. Without this a one-off alarm set in
  the evening for 06:30 found that morning's 06:30 in the 26-hour look-back,
  logged it as missed and disabled itself. The grace window for a clock that was
  off at alarm time is unchanged. If that stamp is later found more than 10 minutes in
  the future (the clock was fast when the alarm was set, and chrony has stepped it back),
  it is pulled back to the present so the real occurrence still rings.
- **Regional-only holidays are a name table** (`holidays.REGIONAL_ONLY`) layered
  on the `holidays` package, because the package does not flag which entries
  are partial-state (e.g. the Royal Queensland Show). `holiday_scope =
  include_regional` turns them on. Extra dates and name exclusions come from
  config.
- **One ring session at a time, and a real alarm keeps it.** A new alarm replaces whatever rings; a nap that
  runs out while an alarm rings is folded into it (and ends its snooze, if snoozed), and a test ring is refused
  with 409, because stopping either would have stopped the alarm too. Snooze pauses the alarm slot (so the
  previous source does not resume) and re-rings with the ramp again on the same rung; the max-ring clock counts
  ringing time only. The big button stops a snoozed session too.
- **Fallback is a watched ladder inside the ring session, not the arbiter.** Source → chime → backup tone. Every
  rung is watched each second through the alarm level's own slot (not whatever happens to be on top): no audio
  `fallback_after_s` (15 s) after the ring, or 5 s after a slow start (a retune), moves to the chime; the chime
  gets `buzzer_after_s` (8 s); audio that stops for 10 s (5 s for the chime) counts as failed, so a brief DAB
  dropout does not drop the station. A check that fails (PipeWire not answering) counts as silence, so a broken
  audio stack climbs the ladder instead of stalling on it. A DAB source whose welle-cli is unreachable gets one
  restart attempt after 3 s, in the background, so a slow restart cannot hold up the watch; with no SDR the chime
  starts at once. A chime alarm goes straight from its chime to the tone, and a tone that stops is started again.
  The ramp
  counts from the ring, so it carries on across rungs; the tone goes straight to the alarm's volume. A volume
  change by hand while ringing ends the ramp (the knob wins).
- **The backup tone needs neither mpv nor the source.** Core generates the beeps (four 120 ms beeps at 2 kHz, a
  pause, as a WAV in /run/dawn) and plays them with the first program that works: `pw-play`, `paplay`, `aplay`
  on ALSA's default device, then `aplay` straight on each card (I2S/USB first, HDMI last). The raw-card path
  only succeeds when PipeWire is not holding the card, which is exactly when PipeWire is what broke. Success is
  "the process played the file through"; a failure moves on to the next program. It is an arbiter source at the
  alarm level, so everything below stays paused, and it starts directly if even the arbiter fails. An optional
  GPIO piezo (`alarm_defaults.buzzer.gpio_pin`) beeps the same pattern: the only sound left when the amp or the
  I2S link is what broke, so it is offered rather than required.
- **The face beeps too, and rings alone when core is down.** On the backup tone core sets `ringing.face_beep`
  and the face plays the pattern through Web Audio (Chromium runs with autoplay allowed): a second process and a
  second audio client. If core does not answer at alarm time (no state over the socket and no `/api/health` for
  20 s; the probe keeps a stuck socket from ringing over a healthy core) the face rings by itself 45 s after the
  alarm, or 45 s after a ring or snooze it heard of, from what it last heard (kept in localStorage). Tap snoozes
  and a hold stops, on the face; it hands back as soon as core rings again, and otherwise rings until stopped or
  for 30 minutes. It cannot change the volume or the backlight, which belong to core.
- **The alarm level has its own mpv players** (`dawn-alarm-dab`, `-media`, `-chime`). An alarm loaded into the
  player of the source it preempts was paused by that source's duck two seconds later (a DAB alarm while
  listening to DAB). They are started in the preparation window, not at the alarm. A paused stream whose player
  was used for something else, or that ended while paused, is loaded again on resume; DAB retunes first (in the
  background, outside the arbiter's lock) when the alarm moved welle to another channel.
- **The sound starts in the background; the ring shows at once.** The tick used to await the whole start (a DAB
  tune can take 12 s or more), and a snooze or stop landing in that window was overtaken by the start that came
  after it: the chime rang through a snooze, or rang on with no session left to stop it. Every start now carries
  an epoch: snooze and stop bump it, and an overtaken start pauses or releases what it started instead of
  carrying on. Stop clears the face before tearing the audio down (which can wait on a tune), and a stopped ring
  never publishes again. A second stop (the button and the web at once) waits for the first to finish, so the
  caller never goes on to start the next ring while the old one is still being torn down.
- **Bookkeeping can fail, the alarm cannot.** An occurrence is marked handled after its ring has started (if the
  start raised, the next tick tries again within the grace window). The engine's own changes (handled
  occurrence, spent skip, a once-alarm switching itself off) take effect in memory and are saved best-effort, so a
  read-only SD card or a full disk neither silences an alarm nor makes it ring every second; the event log never
  raises; a damaged row is logged once and skipped while the others ring; when the table cannot be read the last
  copy is used; out-of-range values in a row ring with the defaults. Nothing on the way to the sound needs the
  database: the last source is kept in memory, a DAB retune that cannot save the channel tunes anyway, and a
  station row that cannot be read is skipped. Switching an alarm off and on again does not forget that today's
  occurrence has rung. Backups must contain valid alarms.
- **A ring survives a restart of dawn-core.** The session is saved (`alarms.ring`: request, rung, snooze, the
  volume from before, the time rung so far; again every 30 s while ringing) and carried on at the next start,
  ringing again or still snoozed, if it would still be going and is under 4 hours old. The time core was down
  counts as ringing time (the alarm was meant to be sounding), so a ring that crashes in a loop still ends at its
  max-ring time; a snooze carries on if it ended at most `missed_grace_minutes` ago. A shutdown keeps it, a stop
  or the max ring drops it. When dropping it cannot be saved (a read-only card), a marker in `/run/dawn` keeps
  that stopped ring from coming back at the next start: the unit sets `RuntimeDirectoryPreserve=yes`, since
  systemd otherwise deletes the directory whenever the service stops, and it is a tmpfs, so the marker never
  outlives a reboot. The nap timer is saved the same way.
- **The watchdog is fed only while the alarm engine ticks** (within 30 s): the tick is quick now, so a stuck one
  is a reason for systemd to restart dawn-core, after which the saved ring carries on. `dawn-core.service` has
  `StartLimitIntervalSec=0`: systemd's default gave up after five fast restarts, leaving no alarms at all.
- **Opening the database never fails** (`db/engine.py`). The runtime path already survived a card gone
  read-only, but a card that was read-only *at boot* (ext4 remounted after errors, the usual way an SD
  card dies) could not create SQLite's WAL files, so `create_all` raised and core crash-looped with no
  alarms at all; a corrupt file did the same. Now the file is opened for writing, then read-only with
  `immutable=1` (no locks, no -shm/-wal: the alarms and settings are read, every write fails and is
  counted as before), then an empty in-memory database stands in. In that last case the alarms are
  unknown, so `alarms.degraded` is published and the face treats core as absent for alarm purposes: it
  keeps the last next-alarm it heard instead of overwriting it with nothing, and rings by itself 45 s
  after it (`backup alarm · Dawn cannot read its alarms`). `/api/health` reports the database mode.
- **Each alarm is prepared minutes ahead** (`alarm_defaults.prepare_minutes`, 5; every 20 s, every 5 s while
  something is not ready). Its players are started; for DAB a running scan is stopped, an unreachable decoder
  restarted, the tuner moved to the station's channel and checked for sync and the station on air. Someone
  listening on another channel keeps listening ("busy": it retunes when the alarm rings). A failure seen on two
  checks in a row (or no SDR, or an unknown station) starts the ring on the chime at once, since waiting 15 s in
  silence would not bring the station back; with no audio output at all it starts on the backup tone, whose last
  players go to the sound card directly. A check older than 60 s decides nothing. Steps under way (a retune)
  are `pending`, not problems. Scans are refused into a DAB alarm's window plus the scan's own length; retunes,
  decoder restarts and gain changes by hand wait while one rings or is snoozed; the alarm's own restart is always
  allowed.
- **While ringing the big button only stops.** A press of any length stops (no shutdown countdown); a sleepy
  half-second press used to show the countdown and then do nothing, and a 3 s one powered the clock off. A
  shutdown hold that an alarm interrupts does not power off. The encoder hold snoozes like a push instead of
  opening the nap picker behind the ringing screen.
- **Ringing lights the screen as a tap does**: `sleep.wake_percent` (15 %) in the night palette, the standby wake
  level otherwise, so the time and the hint can be read; the room's level again while snoozed.
- **SDR presence is re-checked from USB ids only.** The minute check ran `rtl_test -t` on the event loop, and it
  opens the stick: a welle-cli starting at that moment (an alarm restarting it) could find it taken. The tuner
  type is still read at boot. `vcgencmd` runs in a thread.
- **PipeWire not answering at start is retried.** The ALSA fallback (or no backend) used to stay for the whole
  run, leaving the alarm's volume ramp and the speaker filter out of reach; every 30 s core tries PipeWire again
  and switches when it answers.
- **Durations run on the monotonic clock, alarms on the wall clock.** A nap, a snooze and the sleep timer are "in N
  minutes", so they are monotonic deadlines; `ends_at` and `snoozed_until` are derived from them (wall now + time
  left) whenever they are shown or saved. An alarm is "at 06:30" and stays a wall-clock time. Across a restart the
  monotonic clock is gone, so restoring a saved nap still uses the saved wall-clock end. A clock watch on the
  timers' 1 s tick compares how far each clock moved; a jump of more than 2 s is a `clock_step` event (it also
  explains "the alarm rang late" from the event log) and republishes the timers and the ring, and the saved nap is
  re-saved with its new wall-clock end (not on every publish: that would be a database write a second).
- **A nap is not forgotten until it rings.** It used to clear its saved state before asking for the ring. Now it
  stays saved until `ring_nap()` returns a session; a failure is retried every 5 s, three times, and then the backup
  tone is started directly with `face_beep`, the same last resort as a ring whose arbiter fails. Stop and snooze end
  that tone, and it ends by itself after `max_ring_minutes`.
- **A sleep fade always ends with the source stopped.** Each volume step is its own `try` (logged once), and stopping
  the sleep source and restoring the volume are in a `finally`, each best effort and bounded to 10 s. A cancel
  (the user ended the timer) is left to `cancel_sleep`, which keeps the music playing.
- **Encoder detents are coalesced and never hold up a press.** The input pump adds up consecutive detents and hands the
  net change to a volume worker of its own; other events are handled in order straight away, each bounded to 10 s.
  A snooze must not wait for twenty volume steps on a hung `wpctl`, and volume and snooze do not depend on each
  other's order.
- **The alarm table and the leave date are read from memory.** Measured first, as planned: with 12 alarms the engine
  spent 6 ms of event-loop time per second on SQLite (most of it the leave date, read once per alarm per pass). Every
  write path bumps a generation, so an edit is seen by the very next pass; otherwise both are re-read every 30 s, so
  an edit to `dawn.db` from outside is still seen. The reads stay on the event loop: in `memory` mode the connection
  pool would give another thread a different, empty database.
- **Sleep timer promotes the playing slot** from `user` to `sleep` (arbiter
  `move`) instead of restarting the stream; cancelling demotes it back and keeps
  playing. Nothing playing: the last-played source starts at the sleep level.
- **A guard beside the ladder, for what the ladder cannot know (0.8.0).** The ladder asks the software whether a
  rung plays; a dead amp, a loose speaker lead or an output routed to nowhere all answer yes. What answers that is
  kept out of the ladder's own watch, in a task of its own (`RingSession._guard`) that can only add sound and may
  fail without consequence: the ladder, snooze, stop and the hour's limit are the code that has been ringing
  alarms, and none of it was rewritten for this. Three things live there: the GPIO buzzer joining in, its retry on
  the backup tone, and the microphone's verdict.
- **The microphone adds the piezo first, and only then takes anything away.** A ring it does not hear for
  `after_s` gets the GPIO buzzer beside its own sound: for a dead amp the piezo is the only thing that helps
  anyway (the backup tone's players go through the same speaker unless one of them fails outright), and when it
  is the microphone that is wrong (a soft passage, a programme quieter than the chime it was checked with), the
  radio plays on under some beeps. Only a ring that is still not heard for as long again, piezo included, or one
  on a clock with no piezo, goes to the backup tone: not to the chime, which comes out of the speaker the
  microphone cannot hear. That last step is the one place the guard swaps one sound for another, louder one. It
  never stops, quietens, shortens or delays a ring, and every way the microphone can be wrong on its own side
  (unplugged, busy, muted, another microphone, never checked, checked on another output, the database not
  answering) ends in "no judging", which is the clock as it was without one. The one way it can be wrong and
  still act (it stopped hearing after it was checked) costs one alarm with the buzzer and then the backup tone,
  after which it did not hear that either and is no longer believed. Louder than needed once, never quieter.
  A buzzer whose pin is set but cannot be taken is not waited for: the backup tone at once.
- **Heard in two of twenty seconds, not in one.** "Not one loud second in `after_s`" made any door, cough or
  passing car the alarm, and a dead speaker was never noticed in a room that is not perfectly still. Two is as far
  as it goes: four (a fifth of the seconds) was tried and would also have caught a programme that pauses for ten
  seconds after a quiet stretch. Noise that keeps coming (birds, snoring) still reads as heard; see below.
- **Its verdict is not taken back within a ring.** A ring it sent to the backup tone comes back on the backup
  tone after a snooze: going back to the alarm's own source and judging afresh would be kinder when the verdict
  was wrong and, with a microphone that has gone deaf meanwhile, could take away the one thing that sounded. The
  buzzer it called for is back at once after a snooze when the ring had never been heard at all (a dead amp is
  not given another silent minute, the ramp and then `after_s`, after every snooze); a ring that was heard and
  then lost may have been a soft passage, and is listened to afresh.
- **Loudness is all it knows, and that has an edge on both sides.** Noise in the room that comes and goes by more
  than the margin (traffic, birds, snoring) reads as "heard" and can hide a silent speaker; the floor is the
  room's quietest moment, so anything above it counts. No threshold fixes that without knowing the signal, and
  comparing with the signal means keeping audio, which this does not do. What does not depend on it is
  `unanswered_after_minutes`.
- **It has to earn belief, and only at the volume it earned it.** A check plays the chime at `listen.min_volume`
  and wants `margin_db` plus 6 dB over the room; rings are judged from that volume up, so the quiet start of a
  ramp and an alarm set quieter than the check are never judged. The record is tied to the card's id and name.
- **The room is measured shortly before the alarm, not once.** Against the check's quiet room, a fan running at
  night would count as "heard" for ever and hide a dead speaker. The quietest moment of three seconds, taken while
  the alarm is prepared and nothing plays, is the measure; the check's own figure is the fallback (naps, tests).
  A ring keeps the measure it began with: the measurement going stale a quarter of an hour and two snoozes later
  must not swap the night's room for the afternoon's in the middle of it.
- **A check holds for the output it was made on.** Its record names the output and the ceiling on the volume;
  another output, or a lower ceiling, and it is not believed until made again (a higher ceiling only makes the
  alarm louder than what was heard). It stays out of backups: restored onto another clock it would be believed
  in a room it never heard. Digital silence from a microphone that had a hiss of its own at the check means its
  capture was muted since, and is "no data", not "nothing heard"; from one that was silent at the check (a noise
  gate) it is what "nothing heard" looks like.
  A noisy room can therefore send an alarm that barely rises above it to the backup tone: that is the direction
  to be wrong in.
- **Loudness only, read from the card.** `arecord` on `plughw:<card>,<device>` (numbers from `/proc/asound`, never
  a name on a command line), 16 kHz so a piezo's 2 to 4 kHz is in band, the mean taken off each block (a cheap
  microphone's DC offset is not sound). Not a PipeWire source: PipeWire may be what broke, and its default source
  can be a phone. Samples become one figure per tenth of a second and are dropped; no running level leaves the
  process. What is shown (Diagnostics, the event log) is the result of the last check: `rise_db` against
  `need_db`, the volume, the card. The two absolute levels behind it stay in the database for the comparison
  during a ring and are held back from Diagnostics and from backups: how loud a bedroom was is not for the
  network. Off by default: a clock should not open a microphone because one happens to be plugged in.
- **The buzzer's pin and the microphone's switch are wiring, set on the clock (0.8.0).**
  `alarm_defaults.buzzer.gpio_pin`, `gpio_active_high`, `alarm_defaults.listen.enabled` and `listen.device` joined
  the locked settings (`config/policy.py`): shown in *All options*, changed only in `/etc/dawn/config.yaml`, kept
  when a backup is restored. Found by the security review of 0.8.0: the API has no login unless a PIN is set, the
  pin is now driven from start-up, and a PATCH from any device on the LAN could point it at GPIO25, which holds
  the amplifier on: every alarm silent, every Diagnostics row green, written to the file so it survives a
  reboot. The same request could switch a microphone on in a bedroom and, with `audio.max_volume` at 1, run
  inaudible checks in a loop and read the room's level out of the answers. So: those four are for whoever can
  log in to the clock; the check refuses to play below `min_volume` (20 at the least) instead of playing as
  loud as the ceiling allows, runs at most every 20 s, and answers with the rise above the room, not the room's
  level. Diagnostics warns about a buzzer pin the reference build uses for something else (2, 3, 18 to 21, 25)
  and does not refuse it: a clock with a USB sound card has those pins free. The cost is a trip to SSH for two
  settings that are set once per clock. What stays reachable from the LAN without a PIN, as before 0.8.0: every
  other setting, alarms included. A clock on a network that is not trusted needs `web.auth.pin`.
- **What dawn-core reads back is checked before it is believed (0.8.0).** The record of the microphone check comes
  from the database and decides whether a ring is judged: one holding what the check never writes (a level that
  is not a finite number, a volume of a thousand) is no record, and the microphone is unchecked. `/proc/asound/cards`
  carries, on the indented line under each card, what a USB device says about itself: both readers of it (the
  microphone's and the backup tone's) take a card's own line only, with an id of ALSA's own characters. Only
  numbers reach `arecord`; the backup tone's `aplay` gets the id, hence the characters.
- **The piezo's pin is taken at start, and can be beeped.** A pin that cannot be used was found out by the first
  alarm that needed it; now Diagnostics shows it the day it is set. It is taken after the inputs have chosen the
  pin factory, so it sits on the same one as before. The price: a module configured with the wrong polarity sounds
  at start instead of after its first use, which is the sooner the better.
- **"Nobody answered" is the check that believes nothing.** `buzzer.unanswered_after_minutes` has the piezo join
  a ring that has sounded that long with no snooze and no stop: no microphone, no software's word. Off by default
  because some people lie listening to the radio for ten minutes; a snooze counts as an answer.
- **The pinned output missing does not move the ring, it adds the piezo.** The sound is going somewhere (the next
  output in the order), which may be a socket with nothing on it or may be fine; the ladder stays where it is and
  the buzzer joins once two looks at the outputs in a row agree and 12 s have passed. Seconds alone were not
  enough: the looks can be more than 12 s apart, so one failed `pw-dump` would have looked like twelve seconds
  without an output. While there is no output, or not the pinned one, the audio service looks every 2 s for half
  a minute instead of every 10 s (a minute, under heat protection): the second look is never far, and after a
  PipeWire restart an alarm is not left on the next output until the periodic look comes round. The guard asks
  for no look of its own: it would stand still for as long as a hung `pw-dump` takes.

## Face design system

- **One header slot on every screen.** The clock is always top-right at the same
  size; the top-left status line answers "which mode, is audio flowing, how good
  is the signal" (`● DAB ▂▅▇ 72%`, `● AIRPLAY`). Fixed positions across states
  are what make the face read as an appliance rather than a media player.
- **Three levels of information, not more graphics.** Primary (clock, track or
  station name) is bold near-white; secondary (artist, ensemble, device) is the
  muted blue-grey; tertiary (frequency, bitrate, elapsed time) is faint and
  small. Components only ever pick from these three (`.f-title/.f-clock`,
  `.f-sub/.f-eyebrow`, `.f-meta/.f-tiny` in `face.css`).
- **Cards are derived, not painted.** Card, border and divider colours are
  `color-mix()` of the palette foreground over the background, so the night
  (amber-on-black) and light palettes get matching surfaces for free.
- **The bottom of the screen is the control surface.** A persistent 72 px bar
  with large targets: transport for Bluetooth (BlueZ `MediaPlayer1`), preset
  prev / star / next for radio, − volume + for both.
  Buttons stop pointer propagation; a touch anywhere else still opens the menu
  via core, so the input semantics table is unchanged.
- **No control bar for AirPlay.** shairport-sync in AirPlay 2 mode has no remote
  control ("Remote control facilities are not implemented", its `AIRPLAY2.md`):
  its D-Bus `RemoteControl` stays `Available = false` and quietly drops
  Play/Pause/Next/Previous, so buttons there would do nothing. The bar is left
  out and the player body is `roomy` instead (bigger artwork and type, the
  title on up to two lines). The phone is the remote. An alarm over AirPlay
  still works because the stream is muted; the phone just keeps playing silently.
- **Idle while playing = ambient clock.** After `display.ambient_after_s`
  without a touch the face shows the standby clock with a now-playing strip.
  This is purely a face-side timer (a touch or a new track resets it); core's
  face mode stays `playing`, so alarms, timers and the arbiter are unaffected.
- **AirPlay progress comes from the metadata pipe**, not from guessing: `prgr`
  carries start/current/end RTP timestamps at 44.1 kHz, `astm` the duration.
  Core stores the sample and its wall-clock time; the face extrapolates while
  `airplay.playing` and freezes on pause, so no polling is needed.
- **DAB slides are shown whole** (`object-fit: contain` on the card) because
  MOT slides are 320×240 and cropping loses the text broadcasters put on them.
- **The standby scene is procedural, not photographic.** Photographs would need
  licensing, storage on the Pi and one per time/weather/season combination;
  an SVG composed from a few parameters (dayness and twilight from sunrise/
  sunset, a weather kind from the icon, a season from month and hemisphere)
  covers every combination for a few kilobytes, stays soft rather than busy,
  and respects the low-CPU and night-palette modes. Colours are mixed in code
  from four sky palettes and four hill palettes so the look stays coherent.
- **The scene draws the forecast hour coming up, not the last reading.** Core
  publishes the next 24 Open-Meteo hours (`weather.hours`: code, cloud, rain,
  wind, gusts, visibility); the face picks the hour nearest half an hour ahead,
  so the picture turns over on the hour by itself, between fetches and offline,
  and falls back to the current conditions when no hour fits. Ten kinds
  (clear, partly, mostly cloudy, overcast, fog, drizzle, rain, storm, hail,
  snow) plus wind, frost (<= 1 °C, nothing falling), heat (>= 32 °C) and haze
  or smoke (visibility under 12 km without fog or rain) cover what Canberra
  and most of Australia get. South of the equator the hills use Australian
  seasons: cured grass in summer, green in winter, wattle in spring.
- **What moves in the scene is a composited layer.** Clouds sit on a strip
  two screens wide that slides sideways; rain, snow and hail on a tile that
  falls and is tilted by the wind; a storm flashes by opacity. The SVGs are
  rasterised once and the GPU moves them, so the Pi does not repaint at 60 Hz,
  and the clouds never stopping helps against image retention. Low-CPU mode
  freezes all of it.
- **Demo parameters live in the URL, not in core.** `?at=`, `?weather=` and
  `?temp=` shift the face's clock and weather purely client-side, so design
  review and screenshots never put fake state into the real store.
- **Docs screenshots are taken at 100 % brightness.** The sim's HDMI overlay
  dimmer is part of the product, but a greyed render misrepresents the design.

## Alarm management on the face

- **One alarm system, two windows on it.** The face's alarm management (`web/src/face/alarms/`) uses the
  same endpoints as the control UI (`/api/alarms`, `/{id}`, `/{id}/enabled`, `/test`); no new storage,
  scheduling or rules. The list is core's own published state (`alarms.items`, `alarms.next`), so it is
  never a copy that can drift: a change on the web page shows on the clock in the same WebSocket push,
  and after a reconnect the full state replaces whatever the face had. When an alarm next rings is
  always core's `next_at`, never worked out in JavaScript (holidays, leave and skips live in core).
- **Optimistic concurrency by content, not a counter.** Each alarm carries `version`, a hash of its
  settings (the AlarmIn fields as stored). PUT and DELETE honour `If-Match`: a stale edit gets 412 with
  the alarm as it is now, and the check and the write are one synchronous step on the event loop. A
  hash needs no schema migration, counts every change whoever made it (the web page, the face, the
  engine switching a one-off alarm off or using up a skip), ignores the engine's bookkeeping
  (`last_fired_occurrence`), and also catches SQLite handing a deleted alarm's id to a new one. Without
  `If-Match` the last write wins as before, so other clients keep working; the control UI now sends it
  too and asks before overwriting. On/off is a single-field POST and needs no precondition: it cannot
  overwrite anything else.
- **The face asks; it never silently merges.** A conflict shows what changed ("switched off", "time now
  06:15") and offers *Use theirs* or *Keep mine* (a save against the version it now knows). An alarm
  deleted elsewhere can be saved as new. "Saved" is only said after core's answer; with the database in
  its in-memory fallback the face says the alarm will be forgotten on a restart instead.
- **Alarm management is face state in core (`face.alarms_open`), not only a React screen**, because the
  encoder is read by core: core has to know where the knob's turns belong. It is opened from the menu
  (which it closes), closed by Back or after `inputs.alarms_timeout_s` untouched, keeps sleep mode, heat
  protection and cool mode away while open, and lights the screen as a tap does. The face's mode
  underneath never changes, so closing it restores whatever was there.
- **The encoder is forwarded, not interpreted, by core.** While it is open and nothing rings, the
  controller sends `{"type": "nav", "action": "turn" | "press" | "back"}` to the face pages over the
  WebSocket; the face moves a highlight through controls marked `data-nav`, and a value marked
  `data-nav-adjust` is set by turning (push to start, push to keep and move on, hold to put it back).
  Ringing is checked first, every time: a ring takes the knob back (push and hold snooze, rotate is the
  volume) and the big button still stops. With no face connected (the kiosk restarting) the knob keeps
  its own jobs instead of turning into nothing. While navigating, GPIO turns are handled in the input
  pump in order with pushes, instead of being summed for the volume worker, so a push never selects
  what was highlighted before the turn that came first.
- **A ring hides alarm management but does not close it.** The manager stays mounted (hidden) under the
  ring and its timeout is held, so an edit interrupted by an alarm, or by the Sound page's Test, is still
  there afterwards. It cannot be opened over a ring (touch is snooze then anyway).
- **Touch first, and nothing a finger needs under 12vmin** (about 7 mm on the 4.3" panel). The editor
  answers "when" on its first page (time with hold-to-run arrows, day shortcuts, seven days) and puts
  "what" behind three summary buttons (Sound, Label, More, with *Advanced* folded inside More). Values
  step along lists (snooze 1–10 then 12, 15, 20...); a value saved elsewhere that is not on a list is
  kept as it is until it is changed. The kiosk has no on-screen keyboard, so the label page has one.
  A new stream URL is the one thing left to the web page: presets and playlists are offered instead.

## Display and brightness

- **The brightness maths is pure** (`display/curve.py`): piecewise-linear
  interpolation in lux, a percentage hysteresis on the *target*, and a timed
  glide (slew) of the *applied* value. The 10 Hz loop in `DisplayService` just
  feeds it lux and time, so cover/uncover timing is unit-tested.
- **Night palette has its own lux hysteresis** (enter below `night_lux_threshold`,
  leave above threshold + `night_hysteresis_lux`), independent of the brightness
  hysteresis, so the palette never flickers at the threshold.
- **Manual override is runtime state, not config.** The slider sets
  `display.mode = manual` in SQLite with `manual_until = next sunrise`
  (astral, from the GPS or configured position); the config only holds the
  default mode/level and whether overrides end at sunrise or never.
- **Forced levels bypass the curve but keep the slew**: light-wake forces 100 %,
  a standby wake tap forces `standby_wake_percent` while `face.wake_until` is in
  the future, except in the night palette or sleep mode, where it is
  `display.sleep.wake_percent` (15 %) so a tap at 2 am is not a torch. The sleep
  clock holds the backlight at `sleep.backlight_percent` (default: the backlight
  minimum) or 0 with `screen_off`. The post-sunset cap applies only in auto mode.
- **No sensor = schedule mode**: the configured manual level by day and the
  curve's lowest point after sunset; the face shows a "sensor not found" chip.
- **HDMI panels dim with a software overlay** (`display.overlay_dim`, drawn by
  the face). The sim backlight also dims the face a little so the effect is
  visible on a laptop while the hub prints the level.
- **The Waveshare 43H 4.3" DSI panel uses the official 7" overlay**
  (`vc4-kms-dsi-7inch`); it presents itself as that display, and the overlay
  for Waveshare's older PCB-backed 4.3" LCD leaves it dark. Rotation is a boot
  setting (`video=DSI-1:…,rotate=` plus a libinput calibration matrix written
  by the installer from `display.rotation`), not something the face does.
- **Under-voltage and throttling are diagnostics, not guesses.** With one 5 V
  supply and a passive heatsink by the bed, `vcgencmd get_throttled` is read on
  every heartbeat and shown in *Status → Hardware*; bit 0x10000 (under-voltage
  since boot) is the one to look for.
- **VEML6030/VEML7700 run at gain 1/8, 100 ms integration** (0.46 lx/count,
  ~30 klx range) so one setting covers a dark bedroom and daylight at the 10 Hz
  sample rate; the datasheet polynomial corrects readings above 1000 lx.

## Time sources

- **chrony owns the clock; core only reports.** `TimeSourceService` runs
  `chronyc -c sources` / `tracking` every 30 s and publishes which reference is
  selected (`*`), each source's offset, reach and liveness (reach ≠ 0, not `?`/`x`,
  last sample within `stale_after_s`). Alarm evaluation never looks at this.
- **gpsd is the primary GPS path**, read over its JSON protocol on 2947 (no
  python-gps dependency); the simulator speaks the same protocol. A direct
  NMEA-over-serial reader is the fallback when gpsd is not running, and the same
  NMEA parser is unit-tested.
- **dawn-timed uses edge detection on `utctime`**: welle-cli's mux.json carries
  whole seconds, so a sample is emitted only when the value ticks over, which
  places it within one poll period (200 ms at 5 Hz) of the true second. If
  `utctime` is missing or lacks seconds, the daemon switches to parsing FIG 0/10
  from the `/fic` stream (CRC-checked; the long form has milliseconds). Samples
  are written only while the decoder reports sync.
- **SHM 2 is created with perm 0666** (`refclock SHM 2:perm=0666`) so dawn-timed
  can run unprivileged as user `dawn`; the segment layout follows ntpd's
  `struct shmTime`, with the `time_t` width chosen for the platform (64-bit, or
  32-bit builds older than Debian 13) and overridable with `--time-t-bytes`.
- **NTP is the primary source, GPS the fallback, DAB the last resort** (0.3.0;
  GPS was `prefer trust` before, then `prefer` in 0.2.6). The pool carries
  `prefer`; GPS SHM 0 has neither `prefer` nor `trust`. Measured on the device:
  four NTP servers agreed with each other to within a few ms while GPS (u-blox 7,
  NMEA only, no PPS) read 69-73 ms late, so with GPS trusted the clock itself ran
  ~70 ms slow and chrony rejected the servers that were right. NTP over home
  broadband is good to a few ms. When NTP's samples go stale or unreachable
  chrony falls back to GPS; `maxpoll 7` (128 s) makes that minutes, not the
  default ~17 min per poll. No `trust` anywhere: a receiver reporting a bad week
  or date (week-number rollover, a cold start) must be outvoted, not believed.
  The `refclock SHM 0` line stays, harmless without a receiver.
- **GPS SHM 0 carries `offset 0.070` and `delay 0.2`**: the offset is NMEA's
  fixed lateness for this receiver, measured against NTP, so GPS takes over
  without the clock moving by 70 ms. It depends on the receiver and its message
  set; Diagnostics → Time → "GPS agrees with NTP" shows GPS against NTP (with the
  configured offset applied) and spells out the new value when it is off by more
  than 20 ms. chrony still steps the clock with `makestep 1 3` on boot.
- **GPS is optional, and "not fitted" is a state, not a fault.** `presence` is present / missing / absent / off,
  worked out by a pure function (`timesync/presence.py`) from a u-blox vendor id on USB, `/dev/gps0`, a device gpsd
  has activated, or NMEA the serial reader parsed in the last 30 s. A bare `/dev/ttyACM0` is not counted (any CDC
  device makes one), and neither is `GpsInfo.available`, which means "connected to gpsd" and is true with no receiver
  because gpsd is socket-activated. A receiver seen within `forget_after_days` (14) and gone is *missing*, an amber
  warning (it was there, so its loss is news); after that, or after *Forget the GPS module*, it is *absent*. The last
  sighting is a KV row written at most once a minute. `required: true` turns both into faults for builds that need
  GPS.
- **"Not fitted" has its own status, colour and shape.** Diagnostics gains `absent`, ranked between `warn` and
  `info`; `summarise` still counts only `fail` and `warn` as problems, so it never reaches the Home card. It is a
  hollow ring in a yellow (`--absent`: `#eadb5a` dark, `#8a7300` light, `#a8952e` night) chosen at least 3:1 against
  the backgrounds and at least 19 CIEDE2000 from each palette's amber `--warn`, so it is never read as a warning, and
  never colour alone (the ring shape, the ○ icon and the words "Not fitted"). The time chain collapses to one quiet
  `off` row ("Not in use: no GPS module"), so only the GPS tab shows the yellow.
- **The GPS dongle's LED is switched off with UBX-CFG-TP5 (0.7.0).** On the u-blox 7 / 8 USB dongles (VK-162,
  VK-172) the LED is the receiver's TIMEPULSE output: nothing until locked to GPS time, then 100 ms every second, all
  night, next to a bed. Dawn uses none of it (no PPS over USB; time is NMEA through gpsd into SHM 0), so
  `time_sources.gps.timepulse_led: off` (the default) sends CFG-TP5 for timepulse 0 with `active` cleared and both
  pulse lengths 0, keeping every other field as the receiver reported it. The time pulse is a separate output: NMEA,
  the message set, the rate, chrony and SHM 0 are untouched. `on` sends back the setting read before Dawn first
  changed it; `leave` sends nothing.
- **Through gpsd, never around it.** With gpsd running, the bytes go through its `?DEVICE={"path":..,"hexdata":..}`
  command (gpsd 3.22 and later; refused only with `-b`, which the shipped `/etc/default/gpsd` does not use, and the
  refusal says to remove it) and the answers come back on a second, short-lived connection watching with `"raw":1`
  (UBX packets as hex lines). The client's own watch is left alone: a fresh `?WATCH` would reset `pps` to false and
  stop TOFF. Dawn never opens the tty gpsd owns. With the serial reader, the bytes go out on the port Dawn already
  has open and the answers are picked out between the NMEA sentences. No privilege is involved either way (gpsd
  does not check who sends hexdata; the dawn user is in `dialout`), so no sudoers, polkit or installer change.
- **Applied after gpsd's own set-up, and again whenever the receiver reappears.** gpsd writes its own UBX
  configuration when it identifies a u-blox, so Dawn waits until the device is identified and gpsd has been quiet
  for 3 s (at most 15 s after activation). The dongles have no flash and no backup battery, so they forget the
  setting at every power-up: a new `activated` time from gpsd (replug, USB reset), a new connection to gpsd (gpsd
  restarted) or a reopened serial port starts a new "device" and the setting is applied again. A config change is
  applied at once without restarting the GPS client. One background task does it all (with a liveness beat), so
  startup, the alarm engine and the face never wait on it.
- **The version byte comes from the receiver.** CFG-TP5's byte 1 is `version` 0x01 on protocol 16 and later
  (u-blox 8 / M8), 0x00 on protocol 15, and reserved (0) on the u-blox 7 (protocol 14). Dawn reuses the value in
  the receiver's own answer to a CFG-TP5 poll; without one, 0x01 from protocol 16, else 0x00; on ACK-NAK it tries
  the other value once. The generation comes from the USB id (1546:01a7 u-blox 7, 01a8 u-blox 8), else gpsd's
  `subtype` (MON-VER's hardware version, 00070000 / 00080000), else Dawn's own MON-VER poll, and is logged.
- **The original is kept per kind of receiver, and only a lit one.** Before the first change the poll answer is
  saved to `/var/lib/dawn/gps-timepulse.json`, keyed "u-blox 7" / "u-blox 8" (every dongle of a kind starts from
  the same factory setting, but a u-blox 7's is not a u-blox 8's), and only if its time pulse is active, so a
  receiver Dawn darkened before (with its data directory lost) is never saved as its own original. `on` with
  nothing saved logs that unplugging restores the default and sends nothing.
- **Checked, retried, never fatal.** After an ACK the setting is read back and compared; a NAK, no answer or a
  mismatch is retried after 10 s, 30 s, 1, 2, 5, then every 10 minutes. ACK-NAK on both version bytes is "nak", a
  receiver that answers no CFG-TP5 and is not a known u-blox is "not supported" (nothing sent). What happened is in
  the state (`time_sources.gps.led`: setting, result, detail, LED dark / blinking, receiver), on *Status → GPS*
  and as the `gps.led` check under *Diagnostics → GPS*, as a side issue: a refusal is a warning, never part of the
  time chain, and the face shows nothing new.

## Weather and control UI

- **Open-Meteo is fetched every 15 min and cached to `weather.json`**, two days
  of hourly forecast included so a long outage still has hours to draw; the face
  shows the cached forecast with a "stale" marker once it is older than 2 h.
  Sunrise/sunset for brightness come from astral, not from the forecast, so the
  display schedule works offline.
- **The simulator serves a canned Open-Meteo response** from the hub, so `make
  sim` needs no internet and the "network offline" toggle exercises the stale
  path.
- **Settings has a schema-driven "All options" editor.** It renders the pydantic
  JSON Schema of `config.yaml` and PATCHes single values, so every option in the
  project is changeable from the web UI without a bespoke form; the curated
  sections above it cover the common ones.
- **Round display variant is a CSS mode** (`display.layout = round`): a circular
  canvas of `100vmin` centred on the panel, with the face content re-flowed to
  the centre. No separate component tree, so new face features work on both.

## AirPlay and Bluetooth

- **Both are "external" arbiter sources**: audio reaches PipeWire on its own, so
  the source objects only (a) pause/resume the sender and (b) mute/unmute the
  stream node. Ducking an external stream means muting it; the 2 s duck before
  pause still applies so the sender sees a clean pause. The arbiter therefore
  needs no special cases for them.
- **AirPlay state comes from the shairport-sync metadata pipe**, parsed as a
  small state machine (`pbeg`/`pend`/`pfls`/`prsm`, `minm`/`asar`/`asal`,
  `PICT`, `snam`). Pause/resume of the sender uses shairport-sync's D-Bus
  `RemoteControl` interface via `busctl`, so no Python D-Bus dependency is
  needed for AirPlay.
- **Bluetooth uses BlueZ over D-Bus with dbus-fast**, low-level `Message` calls
  (no introspection) plus `AddMatch` for property/ObjectManager signals, so a
  missing interface never raises at import time. A just-works agent
  (`NoInputNoOutput`) is registered so phones can pair while Dawn is
  discoverable from the web UI; paired devices are marked trusted and
  reconnected automatically every 30 s while nothing is connected.
- **Playback detection uses MediaTransport1 `State == active`** (audio really
  flowing) with MediaPlayer1 `Status`/`Track` for metadata. A paused phone keeps
  its slot (paused) so it resumes correctly after an alarm; a disconnect
  releases it.
- **The AirPlay name lives in shairport-sync's config file**, so a tiny sudo
  helper (`deploy/bin/dawn-airplay-name`) rewrites it and restarts the service
  when `airplay.name` changes. The Bluetooth alias is set directly on the adapter.
- **The simulator emits real metadata-pipe bytes** for AirPlay and a fake BlueZ
  snapshot for Bluetooth, so the parser and the priority behaviour (alarm > user
  > AirPlay > Bluetooth, resume after stop) are exercised on a laptop.

## Deployment

- **One installer, idempotent, marked edits.** `deploy/install.sh` detects the
  board and panel, writes a `# >>> dawn >>>` block into `config.txt`, installs
  its own files under `/etc/.../*.d/` or `/etc/dawn`, and builds rtl-sdr-blog,
  welle.io and shairport-sync (+ nqptp) only when their binaries are missing or
  `--rebuild` is given. `--update` is what `dawn-update` runs after `git pull`.
- **Everything runs as the unprivileged `dawn` user**, including welle-cli,
  shairport-sync (via a drop-in) and the kiosk. Privileged actions go through a
  short sudoers allow-list (`deploy/sudoers/dawn`) and a polkit rule for
  NetworkManager/BlueZ/hostname, so the service never needs root.
- **PipeWire runs in dawn's user session** (`loginctl enable-linger dawn`), and
  the system units point `XDG_RUNTIME_DIR` at it. mpv, shairport-sync and the
  Bluetooth A2DP sink all meet in that one session, which is what the arbiter
  controls.
- **The kiosk is cage + Chromium on tty1** (`dawn-face.service`,
  `Conflicts=getty@tty1`), launched by `dawn-face`, which waits for the core
  health endpoint and applies low-CPU Chromium flags on Zero 2 W / Pi 3.
- **Watchdogs at two levels**: systemd pets the bcm2835 hardware watchdog
  (`RuntimeWatchdogSec=15s`), and `dawn-core.service` has `WatchdogSec=60` fed by
  `sd_notify(WATCHDOG=1)` from the heartbeat loop that also writes
  `/run/dawn/heartbeat`.
- **dawn-core supervises the programs it depends on** (`system/supervisor.py`, `system.supervisor`).
  systemd only restarts what exits; what broke in practice stayed up: a Chromium on an error page or
  frozen after a GPU hiccup (the unit is `active`, nobody looks at the screen until morning), a welle-cli
  that stopped answering HTTP, wireplumber failed so no sink was ever linked, a dawn-timed hung on a
  socket, a unit that hit the start limit. Diagnostics could see all of it but only offered buttons.
  The supervisor runs the same checks every 15 s and does the restart itself, with three guards so it
  cannot make things worse: a problem has to be seen for a while first (150 s without a face, 45 s
  without a decoder answer, 30 s of a stopped unit), the same thing is not restarted again before a
  backoff that doubles up to 30 min (and heals after ten good minutes), and alarms are never touched (a
  ring restarts what it needs itself, and welle is left alone while an alarm rings on the radio). The
  face is judged by its page's own 15 s ping over the WebSocket, not by the socket being open: the
  browser answers protocol pings for a frozen page. Restarting a unit only when it is *enabled* keeps a
  box without AirPlay or Bluetooth from restarting what was never meant to run; `is-enabled` is read
  without sudo and cached an hour. The PipeWire session is restarted with `systemctl --user` (same
  user, no sudo), after which the sink, volume and filter chain are applied again. Every repair is a
  `supervisor_repair` event and a *Diagnostics → System → Self-repair* line, so a clock that keeps
  healing itself is still seen to be unwell.
- **Every fire-and-forget task goes through `tasks.spawn`.** `asyncio.create_task` keeps only a weak reference, so a
  task nobody holds can be garbage-collected mid-flight, and its exception is never logged. `spawn` holds it until it
  ends, logs a failure with the task's name, and keeps the last 20 for *Diagnostics → System*. The long-lived service
  loops use it too; ruff's RUF006 fails a new dangling task in CI.
- **Staleness is measured on the monotonic clock.** dawn-timed's status was "old" when `now - updated_at` was large,
  and the face's heartbeat when `time.time() - last_seen` was; a clock step (chrony at boot, an hour after a power
  cut) made a healthy daemon or kiosk look hung. The supervisor now times how long dawn-timed's `updated_at` value
  has stayed the same, and the WebSocket hub stamps the face's messages with `time.monotonic()`.
- **Every loop inside dawn-core has a liveness entry, and five of them gate the watchdog.** The watchdog used to see
  only the alarm engine; a state pump, display loop or timers tick that died was noticed by nobody (the face froze,
  the backlight stopped following the room, a nap never counted down). Loops call `beat()` each pass, or register
  their task when they block on a queue; the heartbeat restarts a dead or stale one through the service's
  `restart_loop()` (which re-creates only that task, as `start()` already could), 5 s, 30 s and 120 s apart, and logs a
  self-repair. The engine, state pump, display loop, face tick and timers tick gate the watchdog: still dead after
  those restarts, `WATCHDOG=1` is held back and systemd restarts dawn-core. This restarts a broken engine in place
  before the process, so systemd steps in a few minutes later than before; meanwhile `engine_alive` is false from the
  first missed pass, so the face's backup alarm covers the gap. The other loops are retried every 120 s for ever and
  never touch the watchdog. Tests that drive a loop by hand turn the repair off (the `liveness` marker turns it on).
- **dawn-timed is a `Type=notify` service with its own watchdog.** The supervisor's 5-minute status check stays, but a
  daemon hung on a socket is now restarted by systemd within a minute. READY=1 comes after the first pass;
  WATCHDOG=1 at most every 5 s from the main loop and from inside a long FIC stream (each read times out after 10 s).
- **A frozen screen is told apart by its frames, not its pings.** A page whose JavaScript runs but whose compositor
  or GPU is stuck still pings; the ping now carries the age of the last `requestAnimationFrame` callback (asked for
  every 5 s), and an age over a minute counts like a missing face (`face_absent_s`, then a restart).
- **The kiosk is replaced once a day while nobody looks** (round one's recommendation): at the first check after
  `face_recycle_at` (03:30) that finds Standby or the sleep clock, nothing playing or ringing, no nap or light wake,
  no alarm or light wake within the hour, and a kiosk up for six hours. Not quiet within two hours: skipped that day.
  The profile stays on the card (not tmpfs), because the face's backup alarm keeps its memory in localStorage there;
  a stale `Singleton*` lock (a hostname change, a crash) is removed before Chromium starts.
- **Hung chronyd and gpsd are restarted; the Wi-Fi driver only on request.** Four chronyc polls in a row that time out,
  or a connected gpsd with a receiver fitted and no position report for two minutes, are restarted like any unit. A
  missing or `unavailable` wlan0 is more often a power problem than a software one, so its recovery
  (`wifi_driver_recovery`) is off by default, restarts NetworkManager twice at most and then asks for a reboot in
  Diagnostics; software never reboots the clock.
- **Memory pressure takes the face first.** `OOMScoreAdjust=-800` on dawn-core (the alarms), `500` on the kiosk, and
  welle-cli in between (WP-E), so the kernel's OOM killer picks Chromium before anything that rings. No core dumps on
  the card. dawn-core's stop is budgeted to 35 s overall under a 45 s `TimeoutStopSec`.
- **A service inside dawn-core that fails to start is started again** (`ServiceRegistry.retry_failed`,
  asked by the supervisor): PipeWire's tools not answering within the 30 s start timeout left the audio
  service without its loop (no sink refresh, no PipeWire retry) until the next restart of dawn-core;
  bluetoothd or a GPIO chip late at boot did the same to their services. Attempts are 1, 2, 4… minutes
  apart (15 at most), and `start()` is written to be safe to call again (the loops are only created
  when they are not running).
- **Data on ext4 with `data=journal`** is offered two ways: a dedicated partition
  (`--data-device`) or a loop-mounted image (`--data-image-mb`), because
  repartitioning a running SD card in an installer is not something to do
  automatically. The read-only root (`--readonly`, raspi-config overlayfs) is
  only enabled together with `--data-device`.
- **Setup hotspot via NetworkManager** (`nmcli dev wifi hotspot`) after
  `wait_for_network_s` without a network; the face shows the SSID, password and
  a Wi-Fi QR code, and the control UI at `http://10.42.0.1:8080/` can join a network.
  The hotspot stops by itself when connectivity returns.
- **The setup hotspot tells "never set up" from "set up but out of reach".** While wlan0 is the access point there is
  no upstream, so a hotspot started because the router rebooted for a minute could never notice the router was back:
  the clock latched off its own network, and the face put a white QR code on the bedside all night. A box with a saved
  Wi-Fi profile (`nmcli con show`, any 802-11-wireless profile but `dawn-hotspot`; the SSID read from the profile,
  since Raspberry Pi Imager names its profile "preconfigured") waits 15 minutes before starting the hotspot, and then
  every 3 minutes drops it, rescans and joins the saved network if it is in view, putting the hotspot back otherwise.
  It never drops the hotspot while `iw station dump` lists a client (someone is setting the clock up); if `iw` cannot
  answer, no client is assumed, because a clock that never looks for its network again is the worse failure. A box
  with no saved network behaves as before: 45 s, then the full Setup screen.
- **On a box with a saved network the hotspot is a chip, not a screen.** `face.mode` stays Standby or sleep, and a
  small "No Wi-Fi · setup: Dawn-XXXX" notice sits in the standby strip and under the sleep clock. Tapping it opens the
  Setup screen for the menu timeout; at night its QR code is dark on a dim amber card rather than black on white
  (phone cameras read it at that contrast).
- **The updater is a unit of its own, and it checks what it installed.** Started from dawn-core it shared dawn-core's
  cgroup, and restarting dawn-core killed it. `dawn-update.service` (oneshot) is started with
  `systemctl start --no-block`, the only sudo rule the update needs, with the branch passed through a file dawn-core
  writes (nothing from the browser reaches the command line). It restarts in a fixed order: the decoder side, then
  dawn-core, which must answer `/api/health` with the new version and `alarms_alive` within 120 s, then the face, so
  the kiosk only loads a bundle from a dawn-core known to be healthy. Any failure after the merge rolls back the
  commit, the web bundle (only when this run swapped one in: `dist.old` is cleared first) and the Python packages,
  and leaves `update-result.json` for dawn-core to report.
- **The web bundle is built beside the one in use.** `vite build --outDir dist.new`, swapped in only when
  `index.html` and `face/index.html` both exist: a failed build leaves the face (and its backup alarm) as it was.
- **No update into an alarm.** An update restarts dawn-core and the radio; it is refused (409) during a ring, a snooze
  or a nap and within `update_quiet_minutes` (60) of the next alarm or its light wake.
- **apt only when the package list changed.** `install.sh --update` hashes the list and skips `apt-get update/install`
  when it matches the last install: the step needs the network, and failing there after the code moved would only
  cost a rollback.
- **Backups are one JSON document** (config + alarms, presets, DAB scan results,
  KV settings, minus auth secrets). Restore replaces the tables and the config
  atomically enough for a bedside clock and republishes state.

## Sleep mode and burn-in

- **What was asked, and the answers it was built from.** Sleep starts at a set time
  *or* when the room is dark, each selectable on its own; it ends at a set morning
  time, shortly before the next alarm or when the room gets bright, whichever comes
  first; audio playing at bedtime keeps the player up until it stops; the look is a
  small amber clock that moves every 2 minutes with the alarm time and a simple
  weather icon; burn-in measures are the pixel orbit, the strip auto-hide, the
  daily scene and an optional screen-off sleep; the existing background switch
  stays and covers Standby and the ambient clock (sleep never shows a background).
- **The planner is a pure, event-driven function** (`display/sleep.py`), tested
  minute by minute over whole nights like the brightness curve. It reacts to
  *crossings* (bedtime passes, morning passes) and *changes* of the room (dark or
  bright held for `dark_after_s` / `bright_after_s`), not to levels, so a manual
  Sleep now / Wake now holds until the next real event.
- **Interplay rules chosen where the answers left room** (all in the planner's
  docstring and tests):
  - Bedtime fires even with the lights on (the triggers are OR-ed, as asked).
  - The bright end is an edge: the room *becoming* bright wakes the clock; a room
    that is already lit at bedtime does not undo the bedtime.
  - A lamp switched on in the night wakes the face; while still inside the bedtime
    window it goes back to sleep once the room has been dark again for
    `dark_after_s`, even with the dark trigger off.
  - After a morning, alarm or ring wake the dark trigger waits until the room has
    been bright once, so a dark winter morning does not put it straight back.
  - Anything ringing (an alarm, a nap, light wake) ends sleep mode. A bedtime that passes
    while something rings still applies once it stops.
  - Inside the alarm lead window (`alarm_lead_minutes` before the alarm until 5 minutes
    after it) nothing puts the face back to sleep, not even a restart or a clock step.
  - Each light state is entered *and left* only after its dwell time, so a hand over the
    sensor or someone walking past is not "the room got bright" again.
  - All of its timing is in real (UTC) seconds: Python subtracts two times in the same
    zone as wall-clock times, which made each DST change look like a one-hour clock step.
  - At boot, or when the clock steps by more than 10 minutes (chrony at boot), it
    takes the state the schedule says it should be in; the room's first reading
    after boot settles to dark (which counts) or bright (which does not count as
    the room becoming bright).
  - `alarm_lead_minutes` counts back from the alarm's light wake when it has one.
- **Defaults**: on, 22:30 to 06:30, dark below 3 lx for 60 s, bright above 30 lx
  for 20 s, 10 minutes before an alarm, move every 120 s, amber at 72 % of the
  night foreground, tap brightness 15 %. The 3 lx/30 lx pair sits between the
  night-palette threshold (5 lx) and a lit room so headlights or a phone screen
  do not count. The simulator config and the tests ship with sleep mode *off* so
  results do not depend on the hour.
- **Core decides, the face draws.** Core publishes `display.sleep` and owns the
  backlight; `FaceService` shows `sleep` only where Standby would be, so ringing,
  light wake, a nap countdown, setup and messages keep their precedence. The
  first tap wakes the full face (no menu), the second opens the menu, as in
  Standby. With `screen_off` the first tap shows the sleep clock for 10 s.
- **Sleep clock placement follows the research branch** (`docs/research/
  standby-display.md` on `claude/screen-burnin-standby-research-toz3de`): a
  Halton sequence (bases 2 and 3) inside a safe box (15–85 % × 15–87 %, or the
  inscribed circle on the round layout), indexed by the time of day, so a reload
  keeps the place and no state is needed; 0.75 s fades instead of a jump.
- **Burn-in**: the pixel orbit is a slow Lissajous path (±8 × 6 px, about a pixel
  a minute) applied to text and controls only; backgrounds stay put. The strip
  hides after 120 s in Standby (not while playing) and returns on a touch or a
  change of what it shows (a time source, the network, the next alarm). The
  daily scene offsets every random seed by the local date.

## Hardening

- **A shutdown names the alarm it would silence.** A Pi 4 cannot switch itself on, so powering off at night means no
  alarm. The face's countdown says which; the API wants `confirm` when an alarm or nap is due within a day (409
  otherwise), and refuses outright while one rings. On a Pi 5 the RTC wake alarm (writable by group dawn through a
  tmpfiles rule) is set 10 minutes before it.
- **Changes need Dawn's own header; names need to be the clock's.** With no login by default, CSRF (a form post from
  any page) and DNS rebinding (a page on an attacker's name resolving to the clock) were both open. `X-Dawn-Client: 1`
  on every non-GET `/api/*` request is the cheapest defence that a browser enforces: a form cannot set it and a
  cross-origin fetch with it needs a CORS preflight, so `*` is no longer honoured as an origin. The Host header must
  be localhost, one of the box's addresses, `<hostname>.local`, the hotspot's 10.42.0.1 or a configured name (421
  otherwise); `/api/health` from the box itself is always answered. The simulator skips the Host check (a laptop has
  any name). The kiosk is held to nothing beyond the header.
- **The RTC is set up when it is there.** A DS3231 answering on I2C 0x68 (or held by its driver) gets the overlay and
  `fake-hwclock` is disabled, since restoring a saved time would only set a correct clock back. Without one, DAB time
  is checked against what `fake-hwclock` saved: earlier than that (or two years later) cannot be right. An ensemble an
  hour off is not caught; the RTC is the fix for that.
- **The evening check reuses the alarm's preparation, without its side effects.** `prepare_for(may_retune=False)`
  with its own occurrence key, only when nobody listens to DAB, and not at all while cool mode has the radio paused:
  it tells the owner tonight what the preparation would find tomorrow, and changes nothing.
- **An outside heartbeat is opt-in.** A dead clock cannot report itself, so a push monitor that notices the silence is
  the only alarm for "the alarm clock is down"; nothing leaves the box unless `system.heartbeat_url` is set.

## Cool mode

- **A pure planner and a thin service, like sleep mode.** `power/cool.py` takes what PowerService saw (SoC
  temperature, month and latitude, the forecast maximum, the last activity, what is busy, the next alarm and the next
  alarm on DAB, scans, a DAB source in any slot, the DAB page, live time sources, dawn-timed's last sample) and returns
  a plan; the service applies it every 5 s as desired state, so a crash or a restart converges, and the planner is
  walked minute by minute in the tests.
- **Idle first, then a reason.** `on` cools whenever idle; `auto` when idle and summer (December to February south of
  the equator), a hot forecast or a hot SoC (with hysteresis: 65 °C for 5 minutes in, below 55 °C for 15 out). Idle
  means no touch, controls or write to the API for `idle_after_s`, and nothing going on: playback (AirPlay and
  Bluetooth too), a ring or snooze, a light wake, a timer, the menu, a woken face or an open control UI (its page
  pings). Any of them ends cool mode at once.
- **The decoder is the big lever, so it carries the interlocks.** Stopping dawn-dab closes the stick (librtlsdr puts
  the tuner in standby) and ends the decoding that runs around the clock. It is wanted back
  `prepare_minutes + dab_wake_lead_minutes + 1` before an alarm on DAB (or its light wake), for any DAB source in the
  arbiter, a scan, the DAB diagnostics page, and a DAB time-sync window when neither NTP nor GPS is live. Waking is
  a step under way for the alarm's preparation ("waking the radio", `tuning`), never a failure that would start the
  ring on the chime. The supervisor leaves an intentionally stopped decoder alone only while the cool-mode loop is
  alive by liveness, so a dead controller cannot leave the radio off. `pause()` refuses while an alarm on the radio
  rings or is snoozed; any restart of the decoder clears the pause.
- **The CPU cap is a file, not a privilege.** A tmpfiles `z` rule gives group `dawn` write access to policy0's
  `scaling_max_freq`; the cap never goes below `cpuinfo_min_freq`, comes off when any alarm's preparation starts (not
  only DAB ones), and `ExecStopPost` puts the full frequency back whatever happened. If it measures as no gain on the
  device, `cpu_max_mhz: 0` turns it off.
- **The face freezes, it does not change settings.** `display.cool` makes the face treat its animations as low-CPU
  (the scene's drift and fall, marquees, the strip's backdrop blur) without touching the user's `low_cpu` choice.
- **Polling slows, the alarm path does not.** The light sensor at 2 Hz, sinks once a minute, `get_throttled` from
  sysfs (no process) and the supervisor at half rate outside an alarm's preparation window. Nothing in cool mode
  touches the alarm engine, the ring, the face's backup alarm, the buzzer or the watchdog.

## Diagnostics

- **One service, three speeds.** Checks run every `check_interval_s` (60 s) and
  on demand; `live/dab` and `live/gps` answer once a second for the antenna and
  sky pages; history is sampled every 10 s from what the services already hold
  (no extra hardware access) and written as one SQLite row a minute
  (average/min/max per metric), kept `history_days` (7) and left out of backups.
- **Checks follow chains.** Each area is checked from the hardware up (stick →
  driver → decoder → sync → signal → station list; receiver → gpsd → reports →
  signal → fix; source → shared memory → chrony's choice). Where an early failure
  already explains the rest (no decoder answering, no GPS receiver or reports,
  offline), the later steps are left out instead of repeating the cause, so the
  first failure in a chain is the thing to fix.
- **The OS sits behind a `Host` seam.** systemctl, chronyc, /proc, /sys and USB
  are read through one object that the simulator replaces with the hub, so every
  check runs on a laptop and in tests.
- **Fixes are narrow.** Each action is a fixed operation with at most a validated
  value (a channel name, a gain); the privileged ones are exact command lines in
  `deploy/sudoers/dawn` (restart gpsd/chrony, `chronyc -n -c selectdata|ntpdata`,
  `chronyc burst 4/4`). Nothing typed in the browser reaches a shell.
- **Manual decoder restarts are not problems**: restarts tagged `manual` are left
  out of the 24-hour DAB check; an alarm's restart of a silent decoder is counted.
- **Charts follow the data-viz method**: one y-axis per chart (different units get
  their own chart), solid hairline grid, two validated series colours per theme,
  a legend whenever there are two series, tooltips on hover and keyboard, and a
  table view behind every chart.

## Testing

- **Unit tests target the pure cores** (scheduler, arbiter, brightness maths,
  parsers) and the engine with injected time, so they run in seconds without
  hardware or a clock. Everything hardware-facing is behind a backend interface
  with a sim implementation driven by the hub.
- **Playwright smoke tests run against the simulator stack**, not against mocks,
  and drive the same hub toggles a developer uses (lux, GPS, SDR). They check the
  behaviours a bedside user sees: time on the face, snooze by tapping, stop by
  button, night palette, DAB now-playing, alarm/timer/radio/settings pages.
- **Screenshots are generated, not hand-made** (`web/scripts/screenshots.mjs`)
  so the renders in `docs/screenshots/` stay in step with the UI.

## Security review (0.6.0)

Decisions taken while fixing the findings of the December 2026 review (DAWN-01 to DAWN-22; `CHANGELOG.md` lists what
changed).

- **Settings that reach a program, a path or an address are the installer's, not the API's.** The config API is how
  the UI edits everything, and with no login by default "everything" included `audio.mpv_binary` and
  `system.sudo_binary`. Validating each value (is this path an mpv?) cannot be done well; the list of such settings
  is short and they are set once, at install time. So they are *locked* (`config/policy.py`): shown, greyed out, and
  changed only in `/etc/dawn/config.yaml`, which needs a shell on the clock. `PATCH` refuses a change to one (403, and
  nothing of the request is applied: half a change is worse than none); `PUT` and restore keep the clock's values and
  say which, because a backup from another clock is the normal case there, not an attack. A change in the file is
  never checked: the file is the trusted side.
- **What reaches a shell or root is plain by rule, not by quoting.** Device names (no `"`, `\`, control characters),
  decoder arguments (plain tokens), the DAB channel and the update branch are validated where they enter, and the
  scripts that use them (`dawn-airplay-name`, `dawn-update`) check again and treat them as data (no `sed` program
  built from a name, no `EnvironmentFile` or `source` of a file the `dawn` user writes). Both ends, because the
  scripts run as root and must not depend on dawn-core having been honest.
- **An old file is read, not refused.** A name, decoder arguments or a branch from before these rules would fail
  validation, and a section that fails at start-up runs on its defaults (for `general` the time zone, for `dab` the
  channel). Names are cleaned when the file is read; the other two go back to their defaults at start-up and on
  restore, and Diagnostics says so. A hand edit that breaks them while dawn-core runs is refused like any other.
- **The hotspot's password is per clock, and the hotspot is for Wi-Fi only.** The published default let anyone in
  radio range in (and a clock can be pushed into setup by jamming its Wi-Fi). The password is now random (12 of 31
  unambiguous characters, about 59 bits), made at first use, kept in the database under `auth.` (so never in a
  backup) and shown where it always was: on the face. `dawnsetup` in an existing file counts as "not chosen". The
  second half is defence in depth: a hotspot client may read, sign in and set the Wi-Fi network; nothing else. It is
  told by address (NetworkManager's 10.42.0.0/24) together with where the request arrived (the hotspot's own
  10.42.0.1) and whether the hotspot is up, so that a clock which is an ordinary member of such a network (a laptop
  sharing its connection) is not locked. Whoever has the password can still move the clock to a network of theirs:
  the password is the control, the guard only limits what a few minutes on the hotspot are good for.
- **The WebSocket checks `Origin` against the request's own `Host`; no `Origin` is let in.** A browser sends it on
  every WebSocket handshake and a page cannot forge it, so checking it closes cross-site reading of the state. The
  first version accepted any of the clock's names; those include `localhost` and the hotspot's 10.42.0.1, which in a
  visitor's browser are the visitor's own machine and whatever hotspot it has joined, and another port on the clock's
  name is another program. Same host and port as the request (already checked to be a name of the clock) is what
  "a page this clock served" means; a proxy that changes `Host` therefore needs its public origin in
  `web.cors_origins`, and the refusal is logged so its owner finds out. Clients that are not browsers (Home
  Assistant, a script) send no `Origin`: refusing them would break integrations and stop no attacker, who can use
  such a client anyway from the network.
- **"Local" is the loopback address without a proxy's headers, and that is known to be incomplete.** The kiosk needs
  no PIN because it is on the box. A reverse proxy on the box also connects from 127.0.0.1, for everyone it serves.
  Proxies that announce themselves (`X-Forwarded-*`, `Forwarded`, `X-Real-IP`, `Via`, `Tailscale-*`...) are told
  apart; Chromium sends none of those. A forwarder that adds nothing (nginx with a bare `proxy_pass`, a TCP forward)
  is not, and cannot be by looking at the request. The complete fix is for the kiosk to prove itself (a token handed
  to Chromium, or a listener of its own); it changes how the kiosk starts and wants testing on a clock, so it is
  documented as a limit (README, Troubleshooting) and left as a decision.
- **The PIN is masked, not hashed.** Where the configuration leaves the clock a set PIN reads `********`, and
  `********` coming back means "unchanged", so the UI round-trips without knowing it; the mask itself is refused as
  a PIN, because the YAML view shows it and it would be pasted into the file from there. The file still holds the PIN
  in plain text: hashing needs a migration and a different Settings flow. Sessions are signed with a secret and the
  PIN, and the secret is replaced when the PIN changes: "change the PIN" is the way to sign everyone out without a
  session table, and it has to stay true when the old PIN is set again.
- **A broken file fails closed for the PIN, and only for the PIN.** A section that fails validation at start-up runs
  on its defaults so that one typo cannot keep the alarms from starting. The default for the PIN is "none", which
  turned a typo under `web:` into an open clock. The sign-in settings are salvaged first; a PIN that is set but
  cannot be read (a list, `yes`) is replaced for that run by one nobody knows, and the journal says so: the owner
  edited the file over SSH and can correct it there, and the clock's own screen never needs the PIN. That stand-in
  is never written to the file: a save of anything else would have replaced the owner's PIN with it for good, so the
  file keeps what it has. A PIN written without quotes is the characters in the file, not YAML's number for them
  (`0123` is 83 to YAML). A PIN set in a section that is written twice counts even when the last copy has none. A
  file that cannot be parsed at all still gives the defaults; when a line under `auth:` in it sets a `pin:` (other
  settings are called `pin` too, the GPIO ones), the control page is closed with a stand-in and no save touches the
  file, because there is no PIN of the owner's to write back. With no such line the clock is as open as it was: the
  owner of a clock without a PIN must not be shut out of the web UI by a typo.
- **Restore and `PUT` do not remove a PIN by leaving it out.** A backup carries no PIN, so "no PIN in the document"
  cannot mean "remove it" there; for `PUT` an explicit `pin: null` does, a missing key does not.
- **Streams by scheme, playlists by name, neither by resolving.** `url:` sources are limited to network schemes
  because mpv opens anything. Playlist names are checked lexically (not absolute, no `..`) and not resolved: a link
  inside the media directory to music kept elsewhere is the owner's doing and keeps working. An `.m3u` in the media
  directory is the owner's file too, and its entries are played as written. Addresses on the clock itself or the
  home network are not refused: a stream from a server in the house is the common case. A refused address is told
  when it is saved, in Diagnostics before the alarm is due, and by the chime when it rings; stored rows are never
  rewritten or refused wholesale, because an alarm that still rings on the chime beats a restore that fails.
- **Anti-framing by default, with the list the owner already has.** Nothing of Dawn's is meant to be framed by
  another site, but a dashboard with the clock in it is a real use. `web.cors_origins` already names the origins
  trusted to call the API; they may frame as well. No new setting.
- **welle-cli's page is fenced by systemd, not by welle-cli.** It has no option to listen on loopback only;
  `IPAddressDeny=any` + `IPAddressAllow=localhost` on its unit does that from outside. An SDR reached over `rtl_tcp`
  needs its address allowed in a drop-in.
- **Left for later, on purpose.** The checkout root installs from is owned by `dawn` (DAWN-04b), so code execution as
  `dawn` is still root at the next update; fixing that changes who owns `/opt/dawn` and how the web bundle is built,
  and wants testing on a clock. The same goes for the Bluetooth pairing window (DAWN-10), `nmcli` reading the Wi-Fi
  password from stdin (DAWN-15), pinned downloads (DAWN-16), chrony's SHM permissions (DAWN-17), the AirPlay pipe
  (DAWN-18), sandboxing dawn-core (DAWN-19), the polkit rule (DAWN-20) and a PIN asked for at install (DAWN-21).
