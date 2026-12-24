#!/usr/bin/env bash
# Dawn installer for Raspberry Pi OS Lite. Tested on Debian 13 "Trixie", 64-bit; Debian 12 "Bookworm" is best effort
# (its WirePlumber 0.4 does not read the rule files in deploy/wireplumber, and the run says so). Idempotent.
#
#   sudo ./deploy/install.sh                 full install (builds rtl-sdr-blog, welle.io, shairport-sync + nqptp)
#   sudo ./deploy/install.sh --update        after `git pull`: reinstall python/web/configs, skip finished builds
#   sudo ./deploy/install.sh --audio shim|usb|headphones|hdmi|auto   speaker output (default: shim):
#       shim (or hifiberry)  Pimoroni Audio Amp SHIM / HiFiBerry I2S amp: hifiberry-dac overlay, onboard audio off,
#                            mono EQ chain, output pinned to the amp
#       usb | headphones (or jack) | hdmi   onboard audio on, stereo EQ chain, output pinned to that kind
#       auto                 onboard audio on, no pin: audio.sink_priority picks at boot
#     The choice is remembered (/etc/dawn/audio-output), so a later run without --audio keeps it. Only a run with
#     --audio (or the first one) touches audio.pinned_sink: an output chosen in the web UI stays.
#   sudo ./deploy/install.sh --display waveshare_dsi|hyperpixel4|hdmi|none|auto   the panel (default: auto).
#     Remembered too (/etc/dawn/display-panel); display.panel in config.yaml, when it is not auto, counts before that.
#   sudo ./deploy/install.sh --data-device /dev/mmcblk0p3   mount /var/lib/dawn from an ext4 partition (data=journal).
#     An empty partition is formatted and what is in /var/lib/dawn is moved onto it; one that holds ext4 is used as
#     it is; one that holds anything else is refused...
#   sudo ./deploy/install.sh --data-device /dev/sda1 --format-data-device   ...unless this says to erase it
#   sudo ./deploy/install.sh --data-image-mb 1024          ...or from a loop-mounted ext4 image (data=journal)
#   sudo ./deploy/install.sh --readonly      enable the overlayfs read-only root (needs --data-device)
#   sudo ./deploy/install.sh --no-build      skip source builds (use whatever is installed)
#   sudo ./deploy/install.sh --rebuild       force rebuilding rtl-sdr / welle / shairport-sync
#   sudo ./deploy/install.sh --no-web        skip the web build (e.g. when `make deploy` ships web/dist)
#   sudo ./deploy/install.sh --no-restart    install everything but restart nothing (dawn-update restarts in order)
#   sudo ./deploy/install.sh --allow-login-user   install although `dawn` is somebody's login account (see below)
#
# Everything it writes is marked or in its own file, so running it again is safe, and running it again is also how
# to go on after a run that stopped: the work already done is found done. The last lines of a run say how it ended:
#   installed                  exit status 0
#   installed, with warnings   exit status 0; each warning says what does not work and how to put it right
#   FAILED                     exit status 1; what failed, why that usually happens, and the command to run again
# All of it is also in /var/log/dawn-install.log.
#
# Dawn runs as its own service account, `dawn`, which this creates. An account of that name that somebody logs in
# with (made in Raspberry Pi Imager, say) usually has full sudo rights, and the web server would run with them: the
# first install refuses that unless --allow-login-user is given.
set -Eeuo pipefail

DAWN_DIR=/opt/dawn
DAWN_USER=dawn
LOG=/var/log/dawn-install.log
SRC_DIR=/usr/local/src
DATA_MP=/var/lib/dawn
CONFIG=/etc/dawn/config.yaml
UPDATE=0 REBUILD=0 NO_BUILD=0 NO_WEB=0 READONLY=0 NO_RESTART=0 FORMAT_DATA=0 ALLOW_LOGIN_USER=0
DATA_DEVICE="" DATA_IMAGE_MB=0 AUDIO_ARG="" PANEL_ARG=""
RTLSDR_REPO=https://github.com/rtlsdrblog/rtl-sdr-blog.git
WELLE_REPO=https://github.com/AlbrechtL/welle.io.git
# known-good releases instead of a moving master (override in the environment to try another)
RTLSDR_REF="${RTLSDR_REF:-v1.3.6}"
WELLE_REF="${WELLE_REF:-v2.7}"
SPS_REPO=https://github.com/mikebrady/shairport-sync.git
NQPTP_REPO=https://github.com/mikebrady/nqptp.git
# shairport-sync and nqptp: the default branch as it is on the day of the build, unless a tag or commit is named here
SPS_REF="${SPS_REF:-}"
NQPTP_REF="${NQPTP_REF:-}"
LOCK_DIR=/run/dawn-install  # root's alone: see the lock below
SHARE=/usr/local/share/dawn
VERSIONS_JSON=$SHARE/versions.json  # what was built, shown under Diagnostics -> DAB radio
# Every file this script installs outside /opt/dawn, /etc/dawn and /var/lib/dawn: dawn-update copies them before an
# update and puts them back when it rolls back. And the ones the last run made that were not there before: a rollback
# removes those. Both lists are root's, in a directory only root writes.
MANIFEST=$SHARE/managed-files
CREATED_LIST=$SHARE/created-by-last-install
APT_STAMP=$SHARE/apt-pkgs.sha256
SDR_LIB_WARNING=$DATA_MP/sdr-lib-warning
DAWN_REPO="${DAWN_REPO:-https://github.com/tunlezah/dawn.git}"  # where Settings → Software update pulls from
# npm/pip caches: dawn's home is read-only during an update from the UI (dawn-core has ProtectHome=read-only)
NPM_CACHE=/var/cache/dawn/npm PIP_CACHE=/var/cache/dawn/pip
HEALTH_WAIT_S="${DAWN_HEALTH_WAIT_S:-120}"
FAILURE_NOTE=/run/dawn-install.failure  # one line on why the last run failed: dawn-update shows it in the web UI

SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
HERE="$(cd "$(dirname "$SELF")/.." && pwd)"
# shellcheck source=deploy/install-lib.sh
. "$HERE/deploy/install-lib.sh" || { echo "deploy/install-lib.sh is missing beside $SELF: copy the whole repository, not this one file" >&2; exit 1; }
# Out of the directory it was started from: the commands run as the dawn user (sudo -u keeps the working directory)
# would otherwise start in one that user may not enter (root's home, say), and some (find) then fail.
cd /
# A dropped SSH connection (SIGHUP) does not cut an install short: it goes on to its end, which is in its log
# (/var/log/dawn-install.log). Everything started from here inherits this, flock (which holds the lock) among them.
trap '' HUP

usage() { sed -n '2,/^set -/{s/^# \{0,1\}//p}' "$SELF"; }
bad_usage() { echo "$1 (see: $SELF --help)" >&2; exit 2; }
ORIG_ARGS="$(printf ' %q' "$@")"; [ $# -gt 0 ] || ORIG_ARGS=""
# a flag that takes a value has one, and it is not the next flag
value_of() { [ $# -ge 2 ] && [ "${2#--}" = "$2" ] && [ -n "$2" ] || bad_usage "$1 needs a value"; }
# in a function: its shifts are its own, and the script's "$@" stays whole for the run under the lock further down
parse_args() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --update) UPDATE=1;;
      --rebuild) REBUILD=1;;
      --no-build) NO_BUILD=1;;
      --no-web) NO_WEB=1;;
      --no-restart) NO_RESTART=1;;
      --readonly) READONLY=1;;
      --format-data-device) FORMAT_DATA=1;;
      --allow-login-user) ALLOW_LOGIN_USER=1;;
      --audio) value_of "$@"; AUDIO_ARG="$2"; shift;;
      --display) value_of "$@"; PANEL_ARG="$2"; shift;;
      --data-device) value_of "$@"; DATA_DEVICE="$2"; shift;;
      --data-image-mb) value_of "$@"; DATA_IMAGE_MB="$2"; shift;;
      -h|--help) usage; exit 0;;
      *) bad_usage "unknown option $1";;
    esac
    shift
  done
}
parse_args "$@"
# every value is checked before anything is touched
if [ -n "$AUDIO_ARG" ]; then norm_audio "$AUDIO_ARG" >/dev/null || bad_usage "unknown --audio $AUDIO_ARG: shim, usb, headphones, hdmi or auto"; fi
if [ -n "$PANEL_ARG" ]; then valid_panel "$PANEL_ARG" || bad_usage "unknown --display $PANEL_ARG: waveshare_dsi, hyperpixel4, hdmi, none or auto"; fi
is_uint "$DATA_IMAGE_MB" || bad_usage "--data-image-mb takes a size in megabytes (a whole number), not '$DATA_IMAGE_MB'"
if [ -n "$DATA_DEVICE" ]; then
  case "$DATA_DEVICE" in /dev/*) ;; *) bad_usage "--data-device takes a device such as /dev/mmcblk0p3, not '$DATA_DEVICE'";; esac
  [ "$DATA_IMAGE_MB" -eq 0 ] || bad_usage "--data-device and --data-image-mb are two ways to do the same thing: give one"
fi
if [ "$FORMAT_DATA" -eq 1 ] && [ -z "$DATA_DEVICE" ]; then bad_usage "--format-data-device goes with --data-device"; fi
is_uint "$HEALTH_WAIT_S" || HEALTH_WAIT_S=120
for r in RTLSDR_REF WELLE_REF SPS_REF NQPTP_REF; do
  [ -z "${!r}" ] || valid_git_ref "${!r}" || bad_usage "$r='${!r}' is not a tag, branch or commit name (letters, digits and . _ / -, starting with a letter or digit)"
done

[ "$(id -u)" -eq 0 ] || { echo "run as root: sudo $SELF$ORIG_ARGS" >&2; exit 1; }

# One install at a time: a second one (a Software update from the web page while this runs by hand, say) would write
# the same files. flock holds the lock around the whole script and does not hand it on (-o): held on a descriptor of
# this shell, it would be inherited by everything started from here, and a daemon started by a package's install
# script would then keep it, and block every later install, for as long as it ran. The lock file is in a directory
# only root can open: flock needs no write access, so a lock file anyone can open is one anyone can hold, and the
# dawn user could keep every install and update from running.
if [ "${DAWN_INSTALL_LOCK:-}" != held ]; then
  install -d -m 0700 -o root -g root "$LOCK_DIR" || { echo "$LOCK_DIR could not be made (is /run full or read-only?)" >&2; exit 1; }
  rc=0
  if env --default-signal=INT true 2>/dev/null; then
    # Ctrl-C (or TERM) reaches every process of the run, flock among them. flock does not end for either: it holds the
    # lock until the run has ended, and so does sudo, which shows the run's summary until then. The run itself gets
    # both back (from env), and ends with that summary.
    ( trap '' INT TERM; export DAWN_INSTALL_LOCK=held; exec flock -n -o -E 75 "$LOCK_DIR/lock" env --default-signal=INT,TERM "$BASH" "$SELF" "$@" ) || rc=$?
  else
    DAWN_INSTALL_LOCK=held flock -n -o -E 75 "$LOCK_DIR/lock" "$BASH" "$SELF" "$@" || rc=$?
  fi
  if [ "$rc" -eq 75 ]; then
    if systemctl is-active --quiet dawn-update.service 2>/dev/null; then
      echo "an update started from the web page is running (systemctl status dawn-update; tail -f /var/log/dawn-update.log). Wait for it to finish, then run this again:" >&2
      echo "  sudo $SELF$ORIG_ARGS" >&2
      echo "Should it not finish (it is stopped after 45 minutes), sudo systemctl stop dawn-update ends it at once; this, run then, installs over what it left." >&2
    else
      echo "another Dawn install is running. Wait for it to finish (tail -f $LOG), then run this again:" >&2
      echo "  sudo $SELF$ORIG_ARGS" >&2
    fi
    rc=1
  fi
  exit "$rc"
fi

# ---------------------------------------------------------------------------
# What a run reports: steps, warnings, failures, and how it ended
# ---------------------------------------------------------------------------
mkdir -p "$(dirname "$LOG")"
# The log is written by a tee that Ctrl-C (which reaches every process of the run) and a hang-up do not stop, and
# that goes on into the log when the terminal is gone (-p): the run's last lines, which say how it ended and what it
# left, reach the log and the screen.
exec > >(trap '' INT TERM; exec tee -p -a "$LOG") 2>&1
TEE_PID=$!
RUN_STAMP="$(date -Is)"
WARNINGS=() FAILURES=() REBOOT_WHY=() MANAGED=() CREATED_NOW=() CHANGED=()
STEP="starting" STEP_HINT="" FATAL="" FATAL_FIX="" TMP="" FIRST_INSTALL=0 INSTALLED_VERSION="" CFG_PORT=8080

# step <name> [<why this step usually fails and what to do>]: the hint is printed if a command in the step fails
step() { STEP="$1"; STEP_HINT="${2:-}"; echo; echo "--- $1 ---"; }
# warn <what does not work> [<how to put it right>]: said now and again in the summary; the install goes on
warn() {
  echo "WARNING: $1"
  if [ -n "${2:-}" ]; then echo "    fix: $2"; WARNINGS+=("$1"$'\n'"       fix: $2"); else WARNINGS+=("$1"); fi
}
# fail_later <what failed> <how to put it right>: the rest of the install is still worth doing (the long builds, the
# system files), but the run ends as FAILED
fail_later() {
  echo "ERROR: $1"
  echo "    fix: $2"
  FAILURES+=("$1"$'\n'"       fix: $2")
}
# die <what failed> [<how to put it right>]: nothing after this can work
die() { FATAL="$1"; FATAL_FIX="${2:-$STEP_HINT}"; exit 1; }
on_error() {
  local rc="$1" line="$2" cmd="$3"
  [ "$BASH_SUBSHELL" -eq 0 ] || return 0  # a subshell's failure is reported once, by the line that ran the subshell
  # Ctrl-C (or kill) reaches the command running now as well, and its end can be seen here before this shell's own
  # trap for the signal runs: that end is the interruption, not a failure of the command
  case "$rc" in 130|143) interrupted;; esac
  FATAL="the command \`$cmd\` ended with status $rc (deploy/install.sh line $line)"
  FATAL_FIX="$STEP_HINT"
  exit 1
}
interrupted() {
  FATAL="interrupted (Ctrl-C, or the run was told to stop)"
  FATAL_FIX="run it again when ready: what this run left unfinished is done again"
  exit 130
}
write_manifest() {  # the lists dawn-update's rollback works from; an entry stays once it is there
  [ "${#MANAGED[@]}" -gt 0 ] || return 0
  { cat "$MANIFEST" 2>/dev/null; printf '%s\n' "${MANAGED[@]}"; } | while IFS= read -r p; do if managed_path_ok "$p"; then printf '%s\n' "$p"; fi; done \
    | sort -u >"$MANIFEST.new" && mv -f "$MANIFEST.new" "$MANIFEST"
  if [ "${#CREATED_NOW[@]}" -gt 0 ]; then printf '%s\n' "${CREATED_NOW[@]}" | sort -u >"$CREATED_LIST"; fi
}
finish() {
  local rc=$? i host
  trap - EXIT ERR
  trap '' INT TERM  # this is the end: a second Ctrl-C does not cut the summary off
  set +e
  write_manifest
  [ -n "$TMP" ] && rm -rf "$TMP"
  [ -n "$SRC_COPY" ] && rm -rf "$SRC_COPY"
  # A run that ended while Dawn's data was being copied (see copy_data_onto): the copy's mount goes, and what was
  # stopped for the copy starts again, on the data it ran on before (the next run makes the copy again)
  if [ -n "$STAGE" ]; then
    if umount "$STAGE" 2>/dev/null; then rmdir "$STAGE" 2>/dev/null; else echo "note: $STAGE, where the copy was being made, is still mounted (sudo umount $STAGE)"; fi
  fi
  start_after_data
  if [ "$rc" -eq 0 ] && [ "${#FAILURES[@]}" -gt 0 ]; then rc=1; fi
  rm -f "$FAILURE_NOTE"
  if [ "$rc" -ne 0 ]; then printf '%s\n' "${FATAL:-${FAILURES[0]:-it stopped in the step \"$STEP\"}}" | head -n 1 | cut -c1-300 >"$FAILURE_NOTE"; fi
  echo
  if [ "$rc" -eq 0 ]; then
    host="$(hostname 2>/dev/null || echo dawn)"
    if [ "${#WARNINGS[@]}" -eq 0 ]; then echo "=== Dawn ${INSTALLED_VERSION:+$INSTALLED_VERSION }installed ==="
    else echo "=== Dawn ${INSTALLED_VERSION:+$INSTALLED_VERSION }installed, with ${#WARNINGS[@]} warning(s) ==="; fi
    echo "Face:        http://$host.local:$CFG_PORT/face"
    echo "Control UI:  http://$host.local:$CFG_PORT/"
    echo "Logs:        journalctl -u dawn-core -u dawn-dab -u dawn-timed -u dawn-face -f"
  else
    echo "=== Dawn install FAILED ==="
    if [ -n "$FATAL" ]; then
      echo "What failed, in the step \"$STEP\":"
      echo "  $FATAL"
      if [ -n "$FATAL_FIX" ]; then echo "How to put it right:"; echo "  $FATAL_FIX"; fi
    elif [ "${#FAILURES[@]}" -eq 0 ]; then
      echo "It stopped in the step \"$STEP\" (exit status $rc); the lines above say more."
    fi
    if [ "${#FAILURES[@]}" -gt 0 ]; then
      # (after a stop part way, "the rest" was not installed)
      if [ -n "$FATAL" ]; then echo "And:"; else echo "The rest was installed, but this was not and Dawn is not complete without it:"; fi
      for i in "${!FAILURES[@]}"; do echo "  $((i + 1)). ${FAILURES[$i]}"; done
    fi
  fi
  if [ "${#WARNINGS[@]}" -gt 0 ]; then
    echo "Warnings (none of them stopped the install; each says what does not work and how to put it right):"
    for i in "${!WARNINGS[@]}"; do echo "  $((i + 1)). ${WARNINGS[$i]}"; done
  fi
  if [ "$rc" -eq 0 ]; then
    if [ "${#REBOOT_WHY[@]}" -gt 0 ]; then echo "Reboot to finish (sudo reboot): $(printf '%s; ' "${REBOOT_WHY[@]}" | sed 's/; $//')."; fi
  else
    echo "When that is put right, run it again. That is safe, and it goes on from what is already done:"
    echo "  sudo $HERE/deploy/install.sh$ORIG_ARGS"
  fi
  echo "The whole output of this run is in $LOG, from the line \"=== Dawn install $RUN_STAMP\"."
  # The tee that writes the log has printed everything before the prompt comes back. It ends when the last writer
  # closes the pipe: this shell, normally. Something started from here and still running may hold it open too, so
  # it is waited for a few seconds and not for ever.
  exec 1>&- 2>&-
  for _ in $(seq 1 50); do kill -0 "$TEE_PID" 2>/dev/null || break; sleep 0.1; done
  exit "$rc"
}
# see copy_data_onto, the copy into $DAWN_DIR and start_after_data; finish() needs them from here on
STAGE="" STOPPED_FOR_DATA=() SRC_COPY="" DATA_WAS_ON="" DATA_AT_START="" DATA_AWAY_SAID=""
# hold_signals ... release_signals: around a change that must not stop half way (Dawn's data unmounted from one device
# and not yet mounted from the next), a Ctrl-C or a stop (SIGINT, SIGTERM) waits for its end, and only then stops the
# run. Each command in between runs through held, which keeps the signal from it: one cut off there would leave the
# change half made all the same. (SIGKILL cannot wait: what a run killed so leaves, the next run finds; see
# bring_up_fstab_data.)
SIG_HELD=""
sig_held() { SIG_HELD="$1"; echo "(SIG$1: the run stops as soon as Dawn's data is mounted again)"; }
hold_signals() { SIG_HELD=""; trap 'sig_held INT' INT; trap 'sig_held TERM' TERM; }
release_signals() { trap interrupted INT TERM; if [ -n "$SIG_HELD" ]; then interrupted; fi; }
held() { env --ignore-signal=INT,TERM "$@"; }
# sd_instead: how to run Dawn on the copy of its data on the SD card, under $DATA_MP, and change it, while the disk
# /etc/fstab names for it is not there (dawn-core only reads that copy while the line is in /etc/fstab: away_runs_on)
sd_instead() {
  echo "To run Dawn on the copy on the SD card and change it, with the alarms, presets, stations, volume, brightness and leave Dawn last left there (the settings in /etc/dawn are as they are now): sudo cp -p /etc/fstab /etc/fstab.dawn-keep, take the line for $DATA_MP out of /etc/fstab, then sudo systemctl daemon-reload && sudo systemctl restart dawn-core. What is changed then stays on the SD card, hidden under the disk once the line is back (sudo cp -p /etc/fstab.dawn-keep /etc/fstab) and the disk mounted"
}
# away_runs_on: what Dawn runs on while /etc/fstab names a disk for $DATA_MP that is not mounted. dawn-core works on a
# copy of the copy of its database on the SD card under it (with its write-ahead log), made in memory
# (core/dawn_core/db/engine.py): its alarms ring as they were, what is changed lasts until the disk is back or the Pi
# restarts, and nothing on the SD card is written. Without such a copy, nothing is known, and only the face rings, once,
# where there is a panel (the sceptic, round O: the texts said the face rang, and not that it is one alarm, nor that a
# clock without a panel then rings nothing). (dawn_db_ok looks at the file's start only: Diagnostics says what dawn-core
# made of it.)
away_runs_on() {
  local why
  if dawn_db_ok "$DATA_MP" && ! why="$(away_copy_too_large)"; then
    echo "Until Dawn starts with $DATA_MP mounted, it runs on a copy of its data on the SD card under $DATA_MP, made in memory: its alarms ring as Dawn last left them there, the day the data moved off the card or a run on the card since (one deleted on the disk since can ring: switch it off from the phone or the face; one added there since does not), alarms, presets and stations, the volume, the brightness and a leave changed meanwhile last until the disk is back or the Pi restarts (Dawn's database on the SD card is not written), and the face also rings the next alarm it remembers"
  else
    echo "Until Dawn starts with $DATA_MP mounted, it runs without its data (${why:-there is no copy of it on the SD card under $DATA_MP to use}): only the face rings, the next alarm it remembers, once, and only where there is a panel; a clock without one rings nothing"
  fi
}
# start_after_data: what stop_for_data stopped is started again, as soon as Dawn's data is in place or the run ends.
# When Dawn's data was on a device of its own (DATA_WAS_ON: as this run began, or since) and is not mounted now (a move
# cut off, or one whose mounts did not work), what /etc/fstab names is mounted first, as at boot. Should that not work,
# Dawn starts all the same, as it does at boot then: while /etc/fstab names a disk for $DATA_MP that is not mounted,
# dawn-core works on a copy of the copy on the SD card under it (as Dawn last left it there), made
# in memory, and writes nothing to the card (away_runs_on). With no line for $DATA_MP in /etc/fstab (a disk that was mounted there by hand, and a move off
# it whose mounts did not work: the file is put back as it was), dawn-core would run on that copy and change it, now
# and at the next boot: Dawn is left stopped then, and what a reboot does is said.
start_after_data() {
  local units
  if [ -n "$DATA_WAS_ON" ] && [ -z "$DATA_AWAY_SAID" ] && ! mountpoint -q "$DATA_MP"; then
    # With a line for it in /etc/fstab, Dawn runs again before what the line names is looked for, on a copy of the SD
    # card's copy (away_runs_on): blkid and boot's check can take minutes on a slow or failing disk, and
    # no alarm would ring meanwhile (security review, round Q). bring_up_fstab_data stops it again only to mount.
    if [ -n "$(fstab_line_for /etc/fstab "$DATA_MP")" ] && [ "${#STOPPED_FOR_DATA[@]}" -gt 0 ]; then
      units="${STOPPED_FOR_DATA[*]}"
      if systemctl start "${STOPPED_FOR_DATA[@]}"; then
        echo "$units started again, on a copy of Dawn's data on the SD card, while what /etc/fstab names for $DATA_MP is looked at"
        STOPPED_FOR_DATA=()
      fi
    fi
  fi
  if [ -n "$DATA_WAS_ON" ] && [ -z "$DATA_AWAY_SAID" ] && ! mountpoint -q "$DATA_MP" && ! bring_up_fstab_data; then
    DATA_AWAY_SAID=1
    if [ -z "$(fstab_line_for /etc/fstab "$DATA_MP")" ]; then
      units="${STOPPED_FOR_DATA[*]:-dawn-core dawn-timed dawn-dab}"
      STOPPED_FOR_DATA=()
      fail_later "Dawn's data was on $DATA_WAS_ON, and $DATA_MP is not mounted now, nor named in /etc/fstab: $units are left stopped, so no alarm rings until it is. Started, Dawn would run on the copy on the SD card, as Dawn last left it there (what was changed on $DATA_WAS_ON is not in it), and change it, and a reboot starts it so: with no line for $DATA_MP in /etc/fstab, that copy is Dawn's data" \
                 "before a reboot, give $DATA_MP a line in /etc/fstab again: the one in /etc/fstab.dawn-bak (the file before this run changed it), if it has one; otherwise (a disk that was mounted there by hand) one like UUID=... $DATA_MP ext4 ${DATA_OPTS:-defaults,nofail} 0 2, with the UUID that sudo blkid $DATA_WAS_ON shows. Then run this again: that mounts it and starts Dawn on it. (To run Dawn on the copy on the SD card instead, with the alarms, presets, stations, volume, brightness and leave Dawn last left there, the settings in /etc/dawn as they are now: sudo systemctl start $units)"
      return 0
    fi
    fail_later "Dawn's data was on $DATA_WAS_ON, and $DATA_MP is not mounted now: $DATA_NOT_UP. $(away_runs_on)" \
               "$DATA_NOT_UP_FIX: that mounts it and starts Dawn on it. ($(sd_instead))"
  fi
  [ "${#STOPPED_FOR_DATA[@]}" -gt 0 ] || return 0
  units="${STOPPED_FOR_DATA[*]}"
  if systemctl start "${STOPPED_FOR_DATA[@]}"; then echo "$units, stopped while Dawn's data was put in place, started again"
  else warn "$units, stopped while Dawn's data was put in place, did not start again: no alarm rings until dawn-core runs" "sudo systemctl start $units; journalctl -u dawn-core says why it does not"; fi
  STOPPED_FOR_DATA=()
}
trap finish EXIT
trap 'on_error "$?" "$LINENO" "$BASH_COMMAND"' ERR
trap interrupted INT TERM
echo "=== Dawn install $RUN_STAMP args:${ORIG_ARGS:- (none)} ==="

TMP="$(mktemp -d /run/dawn-install.XXXXXX)"
# what this run makes that was not there before: emptied now, so that a run that stops early never leaves an earlier
# run's list for dawn-update's rollback to act on
mkdir -p "$SHARE"
: >"$CREATED_LIST"

in_list() { local x="$1" y; shift; for y in "$@"; do [ "$x" = "$y" ] && return 0; done; return 1; }
# put <mode> <source> <destination>: install a file under a temporary name and move it into place, so a run that is
# cut short leaves the old file or the new one, never half of one. Remembers the destination for dawn-update's
# rollback, and whether the content changed (what uses the file is restarted only then).
put() {
  local mode="$1" src="$2" dst="$3"
  # only where the dawn user cannot write: there a link it put at "$dst.dawn-new" would be written through, as root
  managed_path_ok "$dst" || die "internal error: $dst is not a place this script installs files in, and nothing was written there" "report it (deploy/install.sh, put)"
  MANAGED+=("$dst")
  rm -f "$dst.dawn-new"
  # a file as it should be still gets its owner and mode back: no earlier change to either outlasts a run
  if [ -f "$dst" ] && cmp -s "$src" "$dst"; then chown root:root "$dst"; chmod "$mode" "$dst"; return 0; fi
  [ -e "$dst" ] || CREATED_NOW+=("$dst")
  install -D -m "$mode" "$src" "$dst.dawn-new"
  mv -f "$dst.dawn-new" "$dst"
  CHANGED+=("$dst")
}
# put_gen <mode> <destination> <command...>: the same, for what a command prints. Never at the end of a pipeline:
# that would run in a subshell, and what put remembers would be lost with it.
put_gen() { local mode="$1" dst="$2" t; shift 2; t="$(mktemp "$TMP/gen.XXXXXX")"; "$@" >"$t"; put "$mode" "$t" "$dst"; rm -f "$t"; }
# put_text <mode> <destination>: the same, for a here-document on stdin
put_text() { put_gen "$1" "$2" cat; }
reboot_for() { REBOOT_WHY+=("$1"); }
# changed_under <dir>...: did this run replace a file there?
changed_under() {
  local c p
  for c in "${CHANGED[@]}"; do for p in "$@"; do case "$c" in "$p"/*) return 0;; esac; done; done
  return 1
}
as_dawn() { sudo -u "$DAWN_USER" "$@"; }
# The small files Dawn keeps in the dawn user's own directories (/etc/dawn, /var/lib/dawn) are written and read as
# that user. Root opening a path there would follow a link the dawn user put at that name, and write (or read, or
# chown) whatever it points to; and a FIFO there would never end a read.
dawn_write() { printf '%s\n' "$2" | as_dawn tee -- "$1" >/dev/null; }  # dawn_write <file> <line>
dawn_read() { as_dawn timeout 10 head -c 256 -- "$1" 2>/dev/null | head -n 1 || true; }  # dawn_read <file>: line 1

# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------
MODEL="$(tr -d '\0' 2>/dev/null </proc/device-tree/model || echo generic)"
IS_PI=0; case "$MODEL" in *"Raspberry Pi"*) IS_PI=1;; esac
LOW_POWER=0; case "$MODEL" in *"Zero 2"*|*"Pi 3"*|*"Pi 2"*) LOW_POWER=1;; esac
ARCH="$(dpkg --print-architecture)"
BOOTCFG=/boot/firmware/config.txt; [ -f "$BOOTCFG" ] || BOOTCFG=/boot/config.txt
CODENAME="$(. /etc/os-release; echo "${VERSION_CODENAME:-unknown}")"
# not running under systemd (a chroot while an image is built): units are enabled, nothing is started or checked
SYSTEMD_UP=0; [ -d /run/systemd/system ] && SYSTEMD_UP=1
[ -f /etc/systemd/system/dawn-core.service ] || FIRST_INSTALL=1
echo "model: $MODEL ($ARCH, $CODENAME) low_power=$LOW_POWER first_install=$FIRST_INSTALL"
case "$CODENAME" in
  trixie) ;;
  bookworm) echo "note: Debian 12 (Bookworm) is best effort; Dawn is tested on Debian 13 (Trixie)";;
  *) warn "this is '$CODENAME', not a release Dawn has been tried on (Debian 13 Trixie is the tested one, 12 Bookworm best effort): packages may be missing or named differently" \
          "use Raspberry Pi OS Lite (64-bit) based on Debian 13";;
esac
FREE_MB="$(df --output=avail -m / 2>/dev/null | tail -n 1 | tr -d ' ' || true)"
if is_uint "${FREE_MB:-}" && [ "$FREE_MB" -lt 1500 ] && [ "$FIRST_INSTALL" -eq 1 ]; then
  warn "only $FREE_MB MB are free on /: a first install needs about 1500 MB (packages, pip, npm and the source builds) and may stop with 'No space left on device'" \
       "free some space or use a larger SD card (df -h / shows it)"
fi

# ---------------------------------------------------------------------------
# Packages
# ---------------------------------------------------------------------------
step "apt packages" "Its own messages are above. The usual causes: no network (ping -c1 deb.debian.org); another apt or an unattended upgrade holding the lock (wait a few minutes); a package install that was cut short (sudo dpkg --configure -a); a full SD card (df -h /)."
export DEBIAN_FRONTEND=noninteractive
APT=(apt-get -o DPkg::Lock::Timeout=300)
PKGS=(
  sudo git curl rsync build-essential cmake pkg-config autoconf automake libtool xxd
  python3 python3-venv python3-dev python3-pip python3-systemd python3-libgpiod
  libusb-1.0-0-dev libfaad-dev libmpg123-dev libmp3lame-dev libfftw3-dev libasound2-dev
  libpopt-dev libconfig-dev libavahi-client-dev libssl-dev libsoxr-dev libplist-dev libsodium-dev
  libavutil-dev libavcodec-dev libavformat-dev uuid-dev libgcrypt20-dev libpipewire-0.3-dev libglib2.0-dev libplist-utils libswresample-dev systemd-dev
  mpv pipewire pipewire-pulse pipewire-audio wireplumber libspa-0.2-bluetooth alsa-utils
  bluez gpsd gpsd-clients chrony avahi-daemon i2c-tools
  # --no-install-recommends leaves these out, and NetworkManager needs them: dnsmasq-base to share the setup hotspot's
  # connection, wpasupplicant for any Wi-Fi at all, polkitd to read Dawn's rule; rfkill unblocks the radios
  network-manager dnsmasq-base wpasupplicant polkitd rfkill iw
  cage fonts-dejavu-core logrotate
  # only in the Raspberry Pi archive
  python3-lgpio liblgpio-dev python3-gpiozero
)
[ "$NO_WEB" -eq 0 ] && PKGS+=(nodejs npm)
# An update skips apt when the package list is the one installed last time: apt needs the network, and failing there
# after dawn-update has moved the code would only end in a rollback for nothing
PKGS_HASH="$(printf '%s\n' "${PKGS[@]}" chromium | sha256sum | cut -d' ' -f1)"
core_pkgs_installed() {
  local p
  for p in "${PKGS[@]}"; do
    [ "$(pkg_note "$p")" = CORE ] || continue
    dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q 'install ok installed' || return 1
  done
  return 0
}
apt_step() {
  local have=() want=() missing=() core_missing=() p note refreshed=1 quiet_missing=0
  if ! "${APT[@]}" update -qq; then
    refreshed=0
    echo "apt-get update did not work (no network?): going on with the package lists already on this machine"
  fi
  mapfile -t have < <(LC_ALL=C apt-cache policy "${PKGS[@]}" chromium chromium-browser 2>/dev/null | apt_installable)
  for p in "${PKGS[@]}"; do if in_list "$p" "${have[@]}"; then want+=("$p"); else missing+=("$p"); fi; done
  # the browser has one of two names
  if in_list chromium "${have[@]}"; then want+=(chromium); elif in_list chromium-browser "${have[@]}"; then want+=(chromium-browser); else missing+=(chromium); fi
  for p in "${missing[@]}"; do
    note="$(pkg_note "$p")"
    case "$note" in
      CORE) core_missing+=("$p");;
      "") echo "not in this release, and not needed here: $p";;
      *) quiet_missing=1
         warn "the package $p cannot be installed (apt has no version of it for $CODENAME): $note" \
              "check that /etc/apt/sources.list.d lists the Debian and the Raspberry Pi archives, then: sudo apt-get update && sudo $HERE/deploy/install.sh$ORIG_ARGS";;
    esac
  done
  if [ "${#core_missing[@]}" -gt 0 ]; then
    if [ "$refreshed" -eq 0 ]; then
      die "apt cannot find ${core_missing[*]}, which Dawn cannot run without, and apt-get update failed" "get the Pi onto the network (ping -c1 deb.debian.org) and run this again"
    fi
    die "apt has no version of ${core_missing[*]}, which Dawn cannot run without" "check that /etc/apt/sources.list.d lists the Debian archive for $CODENAME; apt-cache policy ${core_missing[0]} shows what apt knows"
  fi
  if ! "${APT[@]}" install -y --no-install-recommends "${want[@]}"; then
    if core_pkgs_installed; then
      warn "apt could not install or upgrade every package (its messages are above); what Dawn cannot run without is already installed, so the install goes on" \
           "when the network is back: sudo $HERE/deploy/install.sh$ORIG_ARGS"
      return 0
    fi
    die "apt-get install failed before the packages Dawn cannot run without were all installed"
  fi
  # the stamp only when nothing is owed: a later --update then tries again
  if [ "$refreshed" -eq 1 ] && [ "$quiet_missing" -eq 0 ]; then mkdir -p "$SHARE"; echo "$PKGS_HASH" >"$APT_STAMP"; fi
}
if [ "$UPDATE" -eq 1 ] && [ "$(cat "$APT_STAMP" 2>/dev/null || true)" = "$PKGS_HASH" ] && core_pkgs_installed; then
  echo "apt packages unchanged since the last install; skipping apt"
else
  apt_step
fi
rm -f "$DATA_MP/apt-pkgs.sha256"  # where the stamp was kept before 0.9: in a directory the dawn user writes
WP_VERSION="$(dpkg-query -W -f='${Version}' wireplumber 2>/dev/null || true)"
if [ -n "$WP_VERSION" ] && dpkg --compare-versions "$WP_VERSION" lt 0.5; then
  warn "WirePlumber $WP_VERSION does not read /etc/wireplumber/wireplumber.conf.d (that came with 0.5): Dawn's Bluetooth rules (phones play to it, devices reconnect) and its ALSA rules are not in effect" \
       "install on Raspberry Pi OS based on Debian 13 (Trixie), which has WirePlumber 0.5"
fi

# ---------------------------------------------------------------------------
# User, directories, repository
# ---------------------------------------------------------------------------
step "user and directories" "useradd, rsync or mount failed: the message above names the file or device. A full SD card (df -h /) and a read-only root (mount | grep ' / ') are the usual causes."
if id "$DAWN_USER" >/dev/null 2>&1; then
  DAWN_UID="$(id -u "$DAWN_USER")"
  if [ "$DAWN_UID" -ge 1000 ] || id -nG "$DAWN_USER" | tr ' ' '\n' | grep -qx sudo; then
    LOGIN_USER_MSG="the account '$DAWN_USER' (uid $DAWN_UID, groups: $(id -nG "$DAWN_USER")) is somebody's login account, not a service account. Dawn's web server runs as '$DAWN_USER' and is reachable from the network: with this account's sudo rights, anything that got into the web server would be root"
    LOGIN_USER_FIX="log in as another user and remove it (sudo deluser --remove-home $DAWN_USER), or write the SD card again with another user name, then run this again: the installer makes its own '$DAWN_USER' account. To install as it is all the same: --allow-login-user"
    if [ "$FIRST_INSTALL" -eq 1 ] && [ "$ALLOW_LOGIN_USER" -eq 0 ]; then die "$LOGIN_USER_MSG" "$LOGIN_USER_FIX"; fi
    warn "$LOGIN_USER_MSG" "${LOGIN_USER_FIX%. To install as it is all the same: --allow-login-user}"
  fi
else
  useradd --system --create-home --home-dir "/home/$DAWN_USER" --shell /usr/sbin/nologin "$DAWN_USER"
  DAWN_UID="$(id -u "$DAWN_USER")"
fi
for g in audio video render input gpio i2c dialout plugdev bluetooth netdev spi; do
  if getent group "$g" >/dev/null; then usermod -aG "$g" "$DAWN_USER"; fi
done
loginctl enable-linger "$DAWN_USER" || warn "loginctl enable-linger $DAWN_USER failed: the dawn user's PipeWire does not start at boot, so there is no sound until it does" "sudo loginctl enable-linger $DAWN_USER"

install -d -o "$DAWN_USER" -g "$DAWN_USER" -m 0755 "$DAWN_DIR"
chown -R "$DAWN_USER:$DAWN_USER" "$DAWN_DIR"
if [ "$HERE" != "$DAWN_DIR" ]; then
  EXCL=(--exclude node_modules --exclude .venv --exclude var --exclude '__pycache__')
  # a source without .git (a copied folder) must not delete the git checkout already in $DAWN_DIR
  [ -d "$HERE/.git" ] || EXCL+=(--exclude .git)
  # ...and one without a built web UI (a fresh clone: web/dist is not in git) must not delete the one in use: were the
  # build then to fail, there would be no face at all
  [ -f "$HERE/web/dist/index.html" ] || EXCL+=(--exclude /web/dist --exclude /web/dist.old)
  # $DAWN_DIR is the dawn user's. Root writing and deleting in a tree that user can change while it is written could be
  # led, by a link swapped in for a directory, to write or delete elsewhere: the copy into it is made as the dawn user,
  # from a copy of this tree in a directory of root's (this tree may be in a home the dawn user cannot read). What a
  # run killed outright left of such a copy goes first.
  find /var/tmp -mindepth 1 -maxdepth 1 -name 'dawn-src.*' -type d -user root -exec rm -rf -- {} + 2>/dev/null || true
  SRC_COPY="$(mktemp -d /var/tmp/dawn-src.XXXXXX)"
  chmod 0755 "$SRC_COPY"
  rsync -a --chmod=a+rX "${EXCL[@]}" "$HERE"/ "$SRC_COPY"/
  as_dawn rsync -a --delete "${EXCL[@]}" "$SRC_COPY"/ "$DAWN_DIR"/
  rm -rf "$SRC_COPY"; SRC_COPY=""
fi
git config --system --get-all safe.directory 2>/dev/null | grep -qxF "$DAWN_DIR" || git config --system --add safe.directory "$DAWN_DIR" || true
# Software update (dawn-update) fetches from origin: make sure there is one
if [ -d "$DAWN_DIR/.git" ]; then
  as_dawn git -C "$DAWN_DIR" remote get-url origin >/dev/null 2>&1 || { as_dawn git -C "$DAWN_DIR" remote add origin "$DAWN_REPO"; echo "git remote origin -> $DAWN_REPO"; }
else
  warn "$DAWN_DIR is not a git checkout, so Settings → Software update cannot work" "install from a clone: sudo git clone $DAWN_REPO $DAWN_DIR && sudo $DAWN_DIR/deploy/install.sh"
fi
mkdir -p "$NPM_CACHE" "$PIP_CACHE"
chown -R "$DAWN_USER:$DAWN_USER" /var/cache/dawn
INSTALLED_VERSION="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$HERE/core/dawn_core/__init__.py" 2>/dev/null || true)"

# data dir (optionally on its own ext4 with data=journal)
# Something else where a directory goes (only root can put it there): mkdir would fail, and say less
for d in "$DATA_MP" /etc/dawn; do
  if { [ -e "$d" ] || [ -L "$d" ]; } && [ ! -d "$d" ]; then
    die "$d is there, but is not a directory (a file, or a link that does not lead to one): Dawn keeps its data and settings in one" \
        "see what it is (ls -ld $d); if it is not wanted there, move it aside (sudo mv $d $d.not-a-directory) and run this again: this makes the directory"
  fi
done
mkdir -p "$DATA_MP" /etc/dawn
# The directory on the SD card is the dawn user's before this run mounts anything over it (a first install that puts
# Dawn's data on a partition of its own, say, and the chown -R below then reaches the partition): with that partition
# missing at boot, Dawn starts on a copy of what is here (made in memory: away_runs_on), and with its line taken out
# of /etc/fstab, runs on it and changes it. Nothing is mounted there, so it is the SD card's, and Dawn's. It is
# changed from inside it, asked once more there: a mount that comes there meanwhile (a late disk at boot) is either
# seen by that, and nothing is changed, or comes after it, and covers the directory this is in, which is still the SD
# card's. A link there is left as it is.
if [ ! -L "$DATA_MP" ] && ! mountpoint -q "$DATA_MP"; then
  ( cd "$DATA_MP" && { mountpoint -q "$DATA_MP" || chown -h "$DAWN_USER:$DAWN_USER" .; } ) \
    || die "$DATA_MP on the SD card could not be made the $DAWN_USER user's" "ls -ld $DATA_MP and dmesg | tail say why; then run this again"
fi
# nosuid,nodev: nothing on Dawn's data needs either, and the dawn user writes all of it
DATA_OPTS="defaults,noatime,nosuid,nodev,data=journal,nofail,x-systemd.device-timeout=30s"
# While Dawn's data is copied onto a filesystem of its own, a marker at the top of that filesystem says how far the copy
# got: $UNFINISHED is put there before the first file is copied, and becomes $COPIED once the last one is on the disk.
# $COPIED goes once $DATA_MP is mounted from that filesystem for good (adopt_copy). Found by a later run on a filesystem
# not mounted there, either one says that the copy is not Dawn's data: it did not finish (too little space, Ctrl-C, the
# power), or it did and Dawn went on with the data it had, so the copy is older. Either way the copy is made again.
UNFINISHED=.dawn-copy-unfinished COPIED=.dawn-copy-complete
# left on the SD card, in $DATA_MP, by the move of Dawn's data off it: what is there is as Dawn last left it, that day
# or a run on the card since, however the line in /etc/fstab goes later (the sceptic, round Q: taken out, the run that copied it said nothing of its age)
MOVED_OFF=.dawn-moved-off MOVED_OFF_TOUCHED=0 MOVED_OFF_WAS=""  # (moved_off_note, card_ran_since_move: install-lib.sh)
blk() {  # blk <TYPE|PTTYPE|UUID> <device or image>: what blkid finds there ("" for nothing); status 1 when it cannot tell
  local out rc=0
  out="$(blkid -p -o value -s "$1" "$2" 2>/dev/null)" || rc=$?
  case "$rc" in 0|2) printf '%s' "$out";; *) return 1;; esac
}
# (src_name, mounted_from: install-lib.sh)
# boot_check <device>: boot's own check of it, run now. systemd-fsck runs e2fsck -p on a device that a line in
# /etc/fstab names with a pass number (not on an image), before it mounts it, and does not mount it when e2fsck leaves
# errors (status 4 and up): what boot would not mount, a run does not mount either, nor use for Dawn's data. What
# e2fsck says is printed (as printable shows it: a disk's label is anyone's). Status 0: boot would mount it
# (as it was, or mended); otherwise e2fsck's.
boot_check() {
  local rc=0 out
  command -v e2fsck >/dev/null 2>&1 || return 0
  # (read to its end, and at most 60 lines of it kept: a disk can make e2fsck say one for each of its files; security
  # review, rounds Q and S)
  out="$(e2fsck -p "$1" 2>&1 | { head -c 65536 | head -n 60; cat >/dev/null; }; exit "${PIPESTATUS[0]}")" || rc=$?
  if [ -n "$out" ]; then printf '%s\n' "$out" | printable | sed 's/^/  e2fsck: /'; fi
  if [ $((rc & ~3)) -ne 0 ]; then return "$rc"; fi
  if [ "$rc" -ne 0 ]; then echo "the check of $1 that boot makes (e2fsck -p) mended what it found"; fi
  return 0
}
# stage_mount <device or image> [<mount options>] / stage_unmount: a filesystem to be looked at, and perhaps copied
# onto, mounted at $STAGE (finish() unmounts it should the run end in between). That is in a directory of root's that
# nobody else can enter while what is on it is looked at; stage_open lets the dawn user through for the copy, once it is
# known to hold nothing that is not Dawn's. As ext4, which is all it may be, and with nosymfollow (where the kernel has
# it: 5.10 and later), so that nothing root asks of it follows a link it holds. stage_try_mount says by its status
# whether it mounted; stage_mount stops the run when it does not.
STAGE_ROOT=/run/dawn-stage
stage_try_mount() {
  { mkdir -p "$STAGE_ROOT" && chmod 0700 "$STAGE_ROOT" && STAGE="$(mktemp -d "$STAGE_ROOT/data.XXXXXX")"; } || { STAGE=""; return 1; }
  if mount -t ext4 -o "nosuid,nodev,nosymfollow${2:+,$2}" "$1" "$STAGE" 2>/dev/null || mount -t ext4 -o "nosuid,nodev${2:+,$2}" "$1" "$STAGE"; then return 0; fi
  rmdir "$STAGE"; STAGE=""; return 1
}
stage_mount() { stage_try_mount "$@" || die "the ext4 filesystem on $1 does not mount" "dmesg | tail shows why; sudo fsck $1 checks it"; }
stage_open() { chmod 0711 "$STAGE_ROOT"; }  # through to $STAGE, whose top is the dawn user's by then; nothing else in it
stage_unmount() {
  umount "$STAGE" || die "$STAGE, where the copy was made, could not be unmounted" "sudo fuser -vm $STAGE shows what uses it; stop that, and run this again"
  rmdir "$STAGE"; STAGE=""; chmod 0700 "$STAGE_ROOT"
}
# stop_for_data: nothing may write Dawn's data while it is copied, or while what holds it is mounted. What is running of
# dawn-core, dawn-timed and dawn-dab stops, and of dawn-face, whose restart would start dawn-core (it wants it);
# start_after_data starts them again, at the end of this step or of the run, whichever comes first. Status 1 when they
# do not all stop (the caller says what that leaves undone).
stop_for_data() {
  local u now=()
  [ "$SYSTEMD_UP" -eq 1 ] || return 0
  # (what runs is stopped, whatever is on the list already: one whose early start failed stays on it, to be started
  # and said at the end, while the others ran on; they were left running under the mount: security review, round S)
  for u in dawn-face dawn-core dawn-timed dawn-dab; do
    case "$(systemctl is-active "$u" 2>/dev/null || true)" in active|activating|reloading|refreshing) now+=("$u");; esac
  done
  [ "${#now[@]}" -gt 0 ] || return 0
  for u in "${now[@]}"; do case " ${STOPPED_FOR_DATA[*]} " in *" $u "*) ;; *) STOPPED_FOR_DATA+=("$u");; esac; done
  echo "stopping ${now[*]} while Dawn's data is put in place"
  systemctl stop "${now[@]}"
}
# sd_copy_fix <device>: how to see the alarms, presets and stations in $DATA_MP on the SD card, hidden under the mount
# of <device>, and keep what is to be kept of them. While /etc/fstab names a disk for $DATA_MP that is not mounted,
# dawn-core works on a copy of that copy, made in memory once in a boot (away_runs_on), so the line comes out for the
# while, and Dawn runs on the SD card's copy itself; starting Dawn's units mounts nothing (see dawn-core.service)
sd_copy_fix() {
  echo "they are still there, under it. To see them, run Dawn on them for a while: sudo systemctl stop dawn-face dawn-core dawn-timed dawn-dab && sudo umount $DATA_MP && sudo cp -p /etc/fstab /etc/fstab.dawn-keep; take the line for $DATA_MP out of /etc/fstab; sudo systemctl daemon-reload && sudo systemctl start dawn-core dawn-timed dawn-dab dawn-face. To keep all of them, save a backup in Settings now (it is downloaded). Then sudo cp -p /etc/fstab.dawn-keep /etc/fstab and reboot: Dawn runs on $1 again, and restoring that backup puts the SD card's alarms, presets and stations, and its volume, brightness and leave, in place of those on $1 (the settings in /etc/dawn are the same either way). (Or set again by hand what is to be kept of them)"
}
# copy_data_onto <device or image> <mount options> <1 for a move: the data in use is on another device> [<1: /etc/fstab
# names it already>]: what of Dawn's
# is in $DATA_MP now (alarms, presets, stations: the copy on the SD card, or, for a move, the device in use) is copied
# onto the filesystem there when that is empty, or holds a copy that was never put to use (see $UNFINISHED) and nothing
# else. One that holds Dawn's data already and nothing else (holds_dawns_data: kept from an earlier install of the
# system, say) is used as it is, but not for a move, which needs it empty. One that holds anything that is not Dawn's
# is left as it is, marks or no marks, before Dawn is stopped or anything on it is changed: mounted at $DATA_MP, all of
# it would be the dawn user's. And a whole copy on one that /etc/fstab names already is never made again from the SD
# card: a move cut off once /etc/fstab named its new device leaves one, and the data on it is newer than the card's
# (bring_up_fstab_data mounts it; when that did not work, this run stops).
copy_data_onto() {
  local dev="$1" moving="$3" in_fstab="${4:-0}" full=1 from="the SD card" marked=0 room what aged when moved erase again back fix uuid named
  if [ "$moving" = 1 ]; then from="$(src_name "$(findmnt -n -o SOURCE --mountpoint "$DATA_MP")")"; fi
  stage_mount "$dev" "$2"
  if data_is_empty "$STAGE"; then full=0; fi
  if [ -e "$STAGE/$UNFINISHED" ] || [ -e "$STAGE/$COPIED" ]; then marked=1; fi
  # (no apostrophe goes inside a ${what:-...} in double quotes: bash reads it as the start of a quoted string)
  what="$(dawns_data_strangers "$STAGE" | paste -sd , - | sed 's/,/, /g')"
  if [ -n "$what" ]; then
    die "$dev holds files that are not Dawn's data ($what), so it is left as it is" \
        "if it is Dawn's data from an earlier install, move those off the top of it (sudo mount $dev /mnt, move them, sudo umount /mnt) and run this again; if not, name an empty device, or erase this one (sudo wipefs -a $dev: everything on it is lost) and run this again"
  elif [ "$marked" -eq 0 ] && [ "$full" -eq 1 ] && [ "$moving" = 1 ]; then
    die "$dev already holds files ($(top_names "$STAGE" ! -name lost+found | paste -sd , - | sed 's/,/, /g')), so Dawn's data in use (on $from) is not moved onto it" "name an empty device, or erase this one (sudo wipefs -a $dev: everything on it is lost) and run this again"
  elif [ "$in_fstab" = 1 ] && [ "$moving" != 1 ] && [ -e "$STAGE/$COPIED" ] && [ ! -e "$STAGE/$UNFINISHED" ]; then
    die "$dev holds a whole copy of Dawn's data, and /etc/fstab mounts Dawn's data from it, but it is not mounted ($DATA_NOT_UP): it is not copied over from the SD card, whose copy may be older (a move cut off leaves this)" \
        "${DATA_NOT_UP_FIX:-run this again}: it is then mounted as it is. (Only if it is not Dawn's data: erase it, sudo wipefs -a $dev, and run this again)"
  elif [ "$marked" -eq 0 ] && [ "$full" -eq 1 ] && ! dawn_db_ok "$STAGE"; then
    if [ -e "$STAGE/dawn.db" ] || [ -L "$STAGE/dawn.db" ]; then what="its dawn.db is not a database: not an SQLite file, or a link"
    else what="it holds $(top_names "$STAGE" ! -name lost+found | paste -sd , - | sed 's/,/, /g') and no dawn.db, Dawn's database"; fi
    die "$dev is not Dawn's data from an earlier install ($what), so it is left as it is" \
        "name an empty device, or erase this one (sudo wipefs -a $dev: everything on it is lost) and run this again"
  fi
  if [ "$moving" = 1 ]; then
    what="$(dawns_data_strangers "$DATA_MP" | paste -sd , - | sed 's/,/, /g')"
    [ -z "$what" ] || die "Dawn's data in use, on $from, holds files that are not Dawn's ($what): they are not moved, and not made the $DAWN_USER user's" \
                          "move them off the top of it (they are in $DATA_MP), and run this again"
  fi
  # From here until $DATA_MP is mounted from $dev, nothing writes Dawn's data: written to what is there now, it would
  # be left out of the copy, or hidden under the mount
  stop_for_data || die "${STOPPED_FOR_DATA[*]} did not stop, so Dawn's data is not put in place while it can still be written" "systemctl status ${STOPPED_FOR_DATA[*]} says why; then run this again"
  if [ "$marked" -eq 1 ]; then
    echo "$dev holds a copy of Dawn's data that was never put to use (a run that did not get to its end made it): it is made again"
  elif [ "$full" -eq 1 ]; then
    if dawn_db_ok "$DATA_MP"; then
      warn "$dev holds Dawn's data already (from an earlier install) and is used as it is: the alarms, presets and stations (and the volume, brightness and leave) in $DATA_MP on the SD card are hidden under it, not copied onto it" \
           "$(sd_copy_fix "$dev")"
    else
      echo "note: $dev holds Dawn's data already (from an earlier install) and is used as it is"
    fi
    stage_unmount; return 0
  elif [ -z "$(top_names "$DATA_MP" "${DAWNS_DATA_FIND[@]}" ! -name lost+found ! -name "$UNFINISHED" ! -name "$COPIED")" ]; then
    stage_unmount; return 0  # nothing to copy yet (a first install)
  fi
  # an empty directory at its top (counted as nothing above) goes first: one of root's, the dawn user could not copy into
  find "$STAGE" -mindepth 1 -maxdepth 1 -type d -empty ! -name lost+found -delete
  chown "$DAWN_USER:$DAWN_USER" "$STAGE"
  stage_open
  # The dawn user makes the copy, of files that are its own (what in $DATA_MP is not yet becomes so here, as it does
  # further down in every run): root copying a tree the dawn user can change while it is copied could be led (a
  # directory swapped for a link) into copying root's own files, which would then be dawn's.
  chown -R "$DAWN_USER:$DAWN_USER" "$DATA_MP"
  # marked unfinished before a file of the copy is written, or of an earlier one removed
  { as_dawn touch -- "$STAGE/$UNFINISHED" && as_dawn rm -f -- "$STAGE/$COPIED" && sync -f "$STAGE"; } \
    || die "nothing can be written on $dev (the message above says why)" "sudo fsck $dev checks it"
  if [ "$marked" -eq 1 ]; then
    # what the earlier copy left: Dawn's, all of it (anything else was refused above)
    as_dawn find "$STAGE" -mindepth 1 -maxdepth 1 "${DAWNS_DATA_FIND[@]}" ! -name lost+found ! -name "$UNFINISHED" -exec rm -rf -- {} + \
      || die "the earlier copy on $dev could not be removed (the message above names the file)" "sudo fsck $dev checks it; or erase it (sudo wipefs -a $dev: everything on it is lost) and run this again"
  fi
  what="$(dawns_data_strangers "$DATA_MP" | paste -sd , - | sed 's/,/, /g')"
  if [ -n "$what" ]; then echo "note: $what, in $DATA_MP on the SD card, is not Dawn's and is not copied: it stays there, under the mount"; fi
  # The copy on the SD card is Dawn's data only until the data first moves off the card. Once it has (a line in
  # /etc/fstab names a disk for it, or did: taken out, and kept in /etc/fstab.dawn-keep, as the texts say, or in
  # .dawn-bak, which a run writes before it changes the file), it is as old as Dawn last left it there, and nothing in
  # it says so (the sceptic, round O: a lost disk's data was replaced by it without a word): dated by Dawn's last write
  # on the card (card_copy_date), what is said is so in any order of runs on the card and on a disk (rounds S and T)
  aged=0
  if [ "$moving" != 1 ] && { [ "$in_fstab" = 1 ] || moved_off_note || { [ -z "$(fstab_line_for /etc/fstab "$DATA_MP")" ] \
       && { [ -n "$(fstab_line_for /etc/fstab.dawn-keep "$DATA_MP")" ] || [ -n "$(fstab_line_for /etc/fstab.dawn-bak "$DATA_MP")" ]; }; }; }; then aged=1; fi
  if [ "$aged" = 1 ]; then
    # (two dates: Dawn's last write on the card, and the move off it, after which what was changed on a disk is never
    # in the card's copy, whatever ran on the card since: the sceptic, round U)
    when="$(card_copy_date)"
    moved=""; if moved_off_note; then moved="$(date -r "$DATA_MP/$MOVED_OFF" '+%Y-%m-%d %H:%M' 2>/dev/null || true)"; fi
    # (the fix as it can be followed once this run has put this copy on $dev, and its line in /etc/fstab: the sceptic,
    # round V, ran it as it was said before, and nothing moved, or $dev, holding this copy, was refused. Round W: what
    # is erased after the reboot is named by its filesystem's UUID, and the disk to name then by a name that stays its
    # own, as a kernel name can be another disk's once a second one is connected (security review); and Dawn's image
    # is not made again from a disk that is mounted (data_image), so for it the fix is the disk alone)
    # (and where that line is, if it was kept, or how to write it again: the sceptic, round X, followed the installer's
    # own way there and neither file was made)
    back="put that disk's line back in /etc/fstab, in place of the one for ${dev%.new} in it (a line taken out before is in /etc/fstab.dawn-keep if it was kept so, and the file before a run changed it in /etc/fstab.dawn-bak; otherwise write one like UUID=... $DATA_MP ext4 ${DATA_OPTS:-defaults,nofail} 0 2, with the UUID that sudo blkid shows for that disk), connect that disk and reboot"
    case "$dev" in
      /var/dawn-data.img|/var/dawn-data.img.new)
        fix="$back: Dawn runs on that disk's data again, and the image, which holds this copy, can be removed then (sudo rm /var/dawn-data.img)";;
      *)
        uuid="$(blkid -c /dev/null -o value -s UUID -- "$dev" 2>/dev/null | printable || true)"
        named="$(stable_name "$dev" | printable)"
        if [[ "$uuid" =~ ^[0-9A-Fa-f-]+$ ]]; then erase="sudo wipefs -a /dev/disk/by-uuid/$uuid: the filesystem on $dev now, which holds this copy, named by its UUID, as a disk's kernel name can change at a reboot; first see with lsblk -f that only one disk carries that UUID, and that it is not the one mounted at $DATA_MP"
        else erase="sudo wipefs -a $dev, once lsblk -f shows that $dev is still the disk this copy went onto"; fi
        if [ -n "$named" ]; then again="--data-device $(printf '%q' "$named")"; else again="--data-device and that disk's name then (lsblk -f)"; fi
        fix="$back; then erase what this run put on ${dev} ($erase), and run this again with $again: the data moves from that disk onto it";;
    esac
    warn "what goes onto ${dev%.new} is the copy of Dawn's data on the SD card under $DATA_MP, as Dawn last left it there (${when:-when the data moved off the card}): what was changed on a disk of its own since the data moved off the card${moved:+ ($moved)} is not in it, and an alarm deleted there since is back" \
         "should a disk that Dawn's data was on since then still be readable, and its data be wanted instead of this copy's: $fix. Otherwise a backup saved since then (Settings → Backup) can be restored once Dawn runs, and puts its data in place of this copy's"
  fi
  echo "copying Dawn's data (alarms, presets, stations) from $from onto $dev"
  # (what of Dawn's is there: the lost+found at the top of a device in use is no part of it)
  if ! as_dawn find "$DATA_MP" -mindepth 1 -maxdepth 1 "${DAWNS_DATA_FIND[@]}" ! -name lost+found ! -name "$UNFINISHED" ! -name "$COPIED" ! -name "$MOVED_OFF" -exec cp -a -t "$STAGE" -- {} +; then
    case "$dev" in
      *.new) room="ask for a larger image (--data-image-mb): it is made again, at that size";;
      /var/dawn-data.img) room="sudo rm $dev (it holds nothing but this copy), and ask for a larger image (--data-image-mb)";;
      *) room="name a larger device ($dev holds $(( ( $(lsblk -dnbo SIZE "$dev" 2>/dev/null | tr -dc 0-9) + 0 ) / 1048576 )) MB)";;
    esac
    die "copying Dawn's data onto $dev failed (cp's message above names the file); the data in use, on $from, is as it was" \
        "if there was no space left: Dawn's data is $(du -sm "$DATA_MP" 2>/dev/null | cut -f1) MB, so $room, or make room in $DATA_MP. Then run this again: the copy is made again"
  fi
  # marked complete once every file of the copy is on the disk
  { sync -f "$STAGE" && as_dawn mv -f -- "$STAGE/$UNFINISHED" "$STAGE/$COPIED" && sync -f "$STAGE"; } \
    || die "the copy on $dev could not be marked complete (the message above says why)" "sudo fsck $dev checks it; then run this again: the copy is made again"
  stage_unmount
  # (as the dawn user, whose directory it is; taken away again should the mount not be made: mount_data)
  if [ "$moving" != 1 ]; then
    MOVED_OFF_WAS=""; if moved_off_note; then MOVED_OFF_WAS="$(stat -c %.9Y -- "$DATA_MP/$MOVED_OFF" 2>/dev/null || true)"; fi
    MOVED_OFF_TOUCHED=1
    as_dawn touch -- "$DATA_MP/$MOVED_OFF" || true
  fi
  if [ "$moving" != 1 ]; then echo "the copy on the SD card stays where it was, under the mount: should ${dev%.new} ever be missing at boot, Dawn runs on a copy of it made in memory until ${dev%.new} is back: its alarms ring as they are now, alarms, presets and stations, the volume, the brightness and a leave changed meanwhile last until then (or a restart of the Pi), and the face also rings the next alarm it remembers"; fi
}
# adopt_copy: once $DATA_MP is mounted, for good, from a filesystem the data was copied onto, that copy is Dawn's data
# and its marker goes (as the dawn user: the top of that filesystem is its directory). It must: a run that found it
# there with $DATA_MP not mounted would replace the data on it. Mounted there with the copy unfinished (which only a
# mount, or a line in /etc/fstab, made by hand can do), Dawn runs without what the copy did not get to.
adopt_copy() {
  local src again
  mountpoint -q "$DATA_MP" || return 0
  if [ -e "$DATA_MP/$UNFINISHED" ]; then
    src="$(src_name "$(findmnt -n -o SOURCE --mountpoint "$DATA_MP")")"
    again="--data-device $src"
    if [ "$src" = /var/dawn-data.img ]; then again="--data-image-mb $(( $(stat -c %s "$src") / 1048576 ))"; fi
    fail_later "$DATA_MP is mounted from $src, which holds a copy of Dawn's data that did not finish: alarms, presets and stations may be missing (the whole of the data is still in $DATA_MP on the SD card, under the mount)" \
      "sudo systemctl stop dawn-face dawn-core dawn-timed dawn-dab && sudo umount $DATA_MP, then run this again with $again: the copy is made again"
  elif [ -e "$DATA_MP/$COPIED" ]; then
    { as_dawn rm -f -- "$DATA_MP/$COPIED" && sync -f "$DATA_MP"; } \
      || fail_later "$DATA_MP/$COPIED could not be removed: were $DATA_MP not mounted at a later run with --data-device or --data-image-mb, Dawn's data on that filesystem would be taken for an old copy and replaced" "sudo rm $DATA_MP/$COPIED (if it cannot be removed, sudo fsck the device $DATA_MP is mounted from)"
  fi
}
# unmark_copy <device or image> <its mount options>: the copy of Dawn's data on it, complete but not put to use, is
# marked unfinished again, so that nothing takes it for the data Dawn runs on (as far as that can be done: what did not
# mount may not mount here either)
unmark_copy() {
  local o=""
  case ",$2," in *,loop,*) o=loop;; esac
  stage_try_mount "$1" "$o" || return 0
  if [ -e "$STAGE/$COPIED" ]; then { mv -f -- "$STAGE/$COPIED" "$STAGE/$UNFINISHED" && sync -f "$STAGE"; } || true; fi
  if umount "$STAGE"; then rmdir "$STAGE" || true; STAGE=""; fi
}
# mount_data <device or image> <what /etc/fstab is to name> <options>: the line in /etc/fstab (one that is there is kept:
# see check_data_fstab_line) and the mount, the one never without the other however the run is stopped (see
# hold_signals). Should it not mount, a line added here goes again, and the copy just made on it is marked unfinished:
# Dawn goes on with the data it has, and the run that puts this right makes the copy again, from that data as it is then.
mount_data() {
  local dev="$1" spec="$2" opts="$3" line fix wrong why
  line="$(fstab_line_for /etc/fstab "$DATA_MP")"
  hold_signals
  if [ -z "$line" ]; then
    held cp -p /etc/fstab "$TMP/fstab.before"
    echo "$spec $DATA_MP ext4 $opts 0 2" >>/etc/fstab
  fi
  if [ "$SYSTEMD_UP" -eq 1 ]; then held systemctl daemon-reload || true; fi
  # with nofail, mount says nothing and succeeds when the device is not there: the mount point itself is asked
  held mount "$DATA_MP" || true
  # What the line found must be what was copied onto: a UUID that an image attached since carries too could find that
  # (security review, round S); it is taken off again. (Nothing here runs in a command substitution: a Ctrl-C would
  # end one, and the mount would look wrong.)
  wrong=0
  if held mountpoint -q "$DATA_MP" && ! held_mounted_from "$dev"; then
    wrong=1
    held findmnt -n -o SOURCE --mountpoint "$DATA_MP" >"$TMP/mounted-src" 2>/dev/null || true
    held umount "$DATA_MP" || held umount -l "$DATA_MP" || true
  fi
  if held mountpoint -q "$DATA_MP"; then DATA_WAS_ON="$dev"; release_signals; return 0; fi
  why="dmesg | tail shows why"
  if [ "$wrong" = 1 ]; then why="lsblk -f shows what carries the same UUID (an image attached with losetup is detached with sudo losetup -d <it>)"; fi
  if [ -n "$line" ]; then
    fix="$why; correct that line in /etc/fstab if it is wrong, and run this again"
  else
    line="$spec $DATA_MP ext4 $opts 0 2"
    fix="$why; then run this again (/etc/fstab is as it was)"
    if ! { held cp -p "$TMP/fstab.before" /etc/fstab.dawn-new && held mv -f /etc/fstab.dawn-new /etc/fstab; }; then
      fix="take the line '$line' out of /etc/fstab, which could not be put back as it was here; $why"
      if [ "$wrong" != 1 ]; then fix="$fix it does not mount"; fi
      fix="$fix. Then run this again"
    fi
    if [ "$SYSTEMD_UP" -eq 1 ]; then held systemctl daemon-reload || true; fi
  fi
  trap interrupted INT TERM  # (a Ctrl-C that came in the meantime is not acted on: the run ends here all the same)
  unmark_copy "$dev" "$opts"
  # the data did not move off the card: the note is as it was before this run (the sceptic, round S: one an earlier
  # move left was taken away)
  if [ "$MOVED_OFF_TOUCHED" = 1 ] && ! mountpoint -q "$DATA_MP"; then
    if [ -z "$MOVED_OFF_WAS" ]; then as_dawn rm -f -- "$DATA_MP/$MOVED_OFF" || true
    else as_dawn touch -m -d "@$MOVED_OFF_WAS" -- "$DATA_MP/$MOVED_OFF" || true; fi
  fi
  if [ "$wrong" = 1 ]; then
    die "the line '$line' in /etc/fstab mounted $(printable <"$TMP/mounted-src" 2>/dev/null | head -n 1 || true) at $DATA_MP, not $dev, onto which Dawn's data was copied: it was taken off again, so Dawn's data stays where it was" "$fix"
  fi
  die "$dev does not mount at $DATA_MP with the line '$line' in /etc/fstab, so Dawn's data stays where it was" "$fix"
}
# move_data_mount <the device in use> <its successor's fstab line>: once the copy is made, $DATA_MP is unmounted from
# the one and mounted from the other, whose line takes the place of the old one in /etc/fstab (the file before is kept
# as /etc/fstab.dawn-bak). Should that not work, the device in use is mounted again and /etc/fstab put back as it was.
# From the unmount until $DATA_MP is mounted again, from the one device or the other, nothing stops the run but SIGKILL
# (hold_signals): cut off in between, Dawn's data would be mounted from neither.
move_data_mount() {
  local from="$1" newline="$2" back="/etc/fstab is as it was" again="mounted there again" wrong=0
  if ! { fstab_with_line_for /etc/fstab "$DATA_MP" "$newline" >/etc/fstab.dawn-new && cp -p /etc/fstab /etc/fstab.dawn-bak; }; then
    rm -f /etc/fstab.dawn-new
    die "/etc/fstab could not be changed (is / full or read-only?)" "df -h /; nothing was changed, and Dawn's data is still on $from"
  fi
  hold_signals
  if ! held umount "$DATA_MP"; then
    held rm -f /etc/fstab.dawn-new
    trap interrupted INT TERM  # (as below)
    die "$DATA_MP could not be unmounted from $from: something still has files open there" "sudo fuser -vm $DATA_MP shows what; stop it, and run this again (the copy is made again then). Dawn's data is still on $from, and /etc/fstab is as it was"
  fi
  held mv -f /etc/fstab.dawn-new /etc/fstab
  if [ "$SYSTEMD_UP" -eq 1 ]; then held systemctl daemon-reload || true; fi
  held mount "$DATA_MP" || true
  # (what the line found must be what was copied onto: mount_data)
  if held mountpoint -q "$DATA_MP" && ! held_mounted_from "$DATA_DEVICE"; then
    wrong=1
    held findmnt -n -o SOURCE --mountpoint "$DATA_MP" >"$TMP/mounted-src" 2>/dev/null || true
    held umount "$DATA_MP" || held umount -l "$DATA_MP" || true
  fi
  if held mountpoint -q "$DATA_MP"; then
    DATA_WAS_ON="$DATA_DEVICE"
    echo "Dawn's data moved from $from onto $DATA_DEVICE: /etc/fstab mounts it from there now (the file before is /etc/fstab.dawn-bak); $from keeps its copy, as it was before the move"
    release_signals
    return 0
  fi
  { held cp -p /etc/fstab.dawn-bak /etc/fstab.dawn-new && held mv -f /etc/fstab.dawn-new /etc/fstab; } || back="/etc/fstab could not be put back as it was: sudo cp -p /etc/fstab.dawn-bak /etc/fstab"
  if [ "$SYSTEMD_UP" -eq 1 ]; then held systemctl daemon-reload || true; fi
  held mount "$DATA_MP" || true
  if held mountpoint -q "$DATA_MP" && ! held_mounted_from "$from"; then held umount "$DATA_MP" || held umount -l "$DATA_MP" || true; fi
  held mountpoint -q "$DATA_MP" || again="which did not mount again either: what that leaves is said below"
  trap interrupted INT TERM  # (a Ctrl-C that came in the meantime is not acted on: the run ends here all the same)
  if [ "$wrong" = 1 ]; then
    die "the line for $DATA_DEVICE in /etc/fstab mounted $(printable <"$TMP/mounted-src" 2>/dev/null | head -n 1 || true) at $DATA_MP, not $DATA_DEVICE, onto which Dawn's data was copied: it was taken off again, so Dawn's data stays on $from ($again; $back)" \
        "lsblk -f shows what carries the same UUID (an image attached with losetup is detached with sudo losetup -d <it>); then run this again"
  fi
  die "$DATA_DEVICE did not mount at $DATA_MP, so Dawn's data stays on $from ($again; $back)" "dmesg | tail shows why"
}
# bring_up_fstab_data: $DATA_MP has a line in /etc/fstab and is not mounted (what it names was missing at boot, say, or
# a run was cut off while it moved Dawn's data): what the line names is mounted there, as at boot, if it holds Dawn's
# data and nothing else. It is looked at first where nobody else can get at it (stage_try_mount), and nothing on it is
# changed but what boot's own check mends, as at boot (boot_check): a line that names a device as /dev/sdX finds
# whichever disk has that name today. What is looked at is what
# is mounted (not the line once more, nor with an option of the line that mounts something else than what was looked
# at), a UUID or a label in the line must be on one disk alone, and an image must be root's alone (root_only_path). A
# complete copy counts as Dawn's data here: a move cut off once /etc/fstab named its new device leaves one, and it is
# the data Dawn last ran on (what is on the SD card is older). Status 1 when $DATA_MP is not mounted, with why in
# DATA_NOT_UP and what to do in DATA_NOT_UP_FIX. It never ends the run: finish() calls it too (through
# start_after_data).
DATA_NOT_UP="" DATA_NOT_UP_FIX=""
bring_up_fstab_data() {
  local line spec dev lopts bad others opt="" why="" again ref src sd_newer=0 passno rc images found loops elsewhere mm
  line="$(fstab_line_for /etc/fstab "$DATA_MP")"
  spec="${line%%[[:space:]]*}"
  DATA_NOT_UP="" DATA_NOT_UP_FIX="run this again"
  if [ -z "$line" ]; then
    DATA_NOT_UP="/etc/fstab has no line for it"
    DATA_NOT_UP_FIX="put the line for $DATA_MP back in /etc/fstab (the file before this run changed it is /etc/fstab.dawn-bak, if there is one), then run this again"
    return 1
  fi
  lopts="$(printf '%s\n' "$line" | awk '{ print $4 }')"
  # Options with which mount would put something else there than the filesystem as it is looked at here (a part of the
  # disk further on, the filesystem as a backup copy of its superblock has it, a directory in it, other owners or modes
  # on it): the line is not used, and no disk looked at
  bad="$(printf '%s\n' "$lopts" | tr ',' '\n' | grep -i -E '^(offset|sizelimit|sb|x-mount\.(subdir|idmap|owner|group|mode))(=|$)' | paste -sd ',' - || true)"
  if [ -n "$bad" ]; then
    DATA_NOT_UP="its line in /etc/fstab has $bad, with which what is mounted there would not be the filesystem as this run looks at it (its top, with its owners), so this run does not mount it"
    DATA_NOT_UP_FIX="take $bad out of that line and run this again; or, if it is to stay, reboot (the Pi mounts it so at boot, and Dawn starts on it) and run this again then: what is mounted there is looked at as it is"
    # (the sceptic, round O: on Debian 12 that is not what boot does with these two)
    case "${bad,,}" in
      *x-mount.subdir*|*x-mount.idmap*) DATA_NOT_UP_FIX="$DATA_NOT_UP_FIX (X-mount.subdir= and X-mount.idmap= need util-linux 2.39 or later: Debian 12 has 2.38, whose mount does not apply them, so that what boot mounts there is the disk as it is)";;
    esac
    return 1
  fi
  case "$spec" in UUID=*|LABEL=*|PARTUUID=*|PARTLABEL=*) dev="$(spec_device "$spec" || true)";; *) dev="$spec";; esac
  if [ -z "$dev" ] || [ ! -e "$dev" ]; then
    DATA_NOT_UP="$spec, which /etc/fstab mounts there, is not there"
    DATA_NOT_UP_FIX="see that it is connected (lsblk -f lists the disks there are), then run this again"
    case "$spec" in
      UUID=*|LABEL=*|PARTUUID=*|PARTLABEL=*)
        found="$(spec_images "$spec")"
        if [ -n "$found" ]; then
          images="$(printf '%s\n' "$found" | paste -sd ' ' - | printable)"
          loops="$(loops_detach "$spec" | printable)"
          DATA_NOT_UP="$spec, which /etc/fstab mounts there, is on no disk, only on an image attached with losetup: $images (a copy of the disk, say), which boot does not mount for such a line"
          DATA_NOT_UP_FIX="connect the disk Dawn's data is on (an image attached with losetup is mounted for no such line, by a run or by boot: $loops detaches it; to run Dawn on an image, the line names its path), then run this again"
        fi;;
    esac
    return 1
  fi
  # (one name for it from here on, links resolved: what is looked at is what is mounted)
  dev="$(readlink -f -- "$dev")"
  case "$spec" in
    UUID=*|LABEL=*|PARTUUID=*|PARTLABEL=*)
      others="$(spec_others "$spec" "$dev" | paste -sd ' ' -)"
      if [ -n "$others" ]; then
        DATA_NOT_UP="$spec, which /etc/fstab mounts there, is on more than one disk ($dev $others): which of them boot mounts is chance"
        DATA_NOT_UP_FIX="give the disk Dawn's data is on a UUID of its own (while it is not mounted: $(new_uuid_cmd '<it>')) and put that in the line for $DATA_MP in /etc/fstab in place of $spec (sudo blkid <it> shows it), or take the other one out; then run this again"
        return 1
      fi;;
  esac
  case "$(data_kind "$dev")" in
    disk)
      # on an image attached with losetup (or what is built on one): boot attaches none, so mounts none for this line;
      # and udev points a /dev/disk/by-* link at whatever carries the name, an image a user attached too (security
      # review, round U: such a line was e2fsck'd and mounted from it). Its own path in the line is what an image is
      # named by (opt=loop, below)
      if on_image "$dev"; then
        found="$(loop_image "$(loop_under "$dev")" | printable)"
        # (one opened through /etc/crypttab, which boot does attach, is refused too: a desktop user can unlock an image
        # of theirs as well, and it is named alike; the sceptic, round V)
        DATA_NOT_UP="$spec, which /etc/fstab mounts there, is $dev, which is on an image attached with losetup (${found:-whose file cannot be read}), not a disk: boot does not attach it (an image opened through /etc/crypttab is not taken for Dawn's data disk either)"
        DATA_NOT_UP_FIX="connect the disk Dawn's data is on, name it in that line by its UUID (lsblk -f lists them), and run this again ($(loop_detach "$(loop_under "$dev")" | printable) detaches the image); or, for Dawn's data in an image file, use Dawn's own image (--data-image-mb)"
        return 1
      fi;;
    image)
      opt=loop
      if ! root_only_path "$dev"; then
        DATA_NOT_UP="$dev, which /etc/fstab mounts there, is an image that others than root could have written or put in its place (it, or a directory above it, is not root's alone), so it is not looked at"
        DATA_NOT_UP_FIX="if it is Dawn's data, move it where only root writes (Dawn's own image is /var/dawn-data.img), owned by root and writable by root alone, name it so in /etc/fstab, and run this again"
        return 1
      fi;;
    *)
      DATA_NOT_UP="$dev, which /etc/fstab mounts there, is neither a disk nor an image"
      DATA_NOT_UP_FIX="name the disk Dawn's data is on in that line, by its UUID (lsblk -f lists them), and run this again"
      return 1;;
  esac
  # Boot's check first, where boot makes it (a disk, with a pass number in the line): a disk it leaves errors on, boot
  # does not mount, and neither does this run (the sceptic, round O: it did, unchecked, and Dawn wrote on it until the
  # next boot left it unmounted again)
  # mounted somewhere else (by hand, say): said so (e2fsck stops at it, and the run said that boot would not mount it,
  # with an advice that cannot work: the sceptic, round Q)
  # (the very device, by its numbers: a FUSE mount names what source it likes; and the unmount names the device, not a
  # path that whoever named the disk, or mounted it, chose: a label with a space broke it, one with ; ran the rest as
  # a command, pasted after sudo; the security review and the sceptic, round S)
  if [ "$opt" != loop ]; then
    mm="$(stat -Lc '%t %T' -- "$dev" 2>/dev/null | { read -r a b && printf '%d:%d' "0x$a" "0x$b"; } || true)"
    elsewhere="$(findmnt -rn -o MAJ:MIN,TARGET --source "$dev" 2>/dev/null | awk -v mm="$mm" '$1 == mm { print $2; exit }' || true)"
    if [ -n "$mm" ] && [ -n "$elsewhere" ]; then
      # (findmnt -r writes a space as \x20, and other bytes so too: only the space is read back, so that no newline
      # from a label's mount point makes a line of its own in what this run says; security review, round T)
      elsewhere="$(printf '%s\n' "${elsewhere//\\x20/ }" | printable)"
      DATA_NOT_UP="$dev, which /etc/fstab mounts there, is mounted at $elsewhere already"
      DATA_NOT_UP_FIX="unmount it there (sudo umount --all-targets $dev), then run this again"
      return 1
    fi
  fi
  passno="$(printf '%s\n' "$line" | awk '{ print $6 }')"
  if [ "$opt" != loop ] && [ "${passno:-0}" != 0 ]; then
    boot_check "$dev" || {
      rc=$?
      if [ $((rc & 4)) -ne 0 ]; then DATA_NOT_UP="$dev, which /etc/fstab mounts there, has errors that the check at boot (e2fsck -p) does not mend, so boot does not mount it either"
      else DATA_NOT_UP="$dev, which /etc/fstab mounts there, could not be checked as boot checks it (e2fsck -p ended with status $rc; what it said is above), so boot does not mount it either"; fi
      DATA_NOT_UP_FIX="sudo e2fsck -f $dev mends what it can (it asks before each change; should the disk hold what is not backed up, save a copy of it first: sudo dd if=$dev of=<a file elsewhere>), then run this again"
      return 1
    }
  fi
  if ! stage_try_mount "$dev" "$opt"; then
    DATA_NOT_UP="$dev, which /etc/fstab mounts there, does not mount as ext4"
    DATA_NOT_UP_FIX="dmesg | tail shows why, and sudo fsck $dev checks it; then run this again"
    return 1
  fi
  if [ -n "$(dawns_data_strangers "$STAGE")" ]; then why="$(not_dawns_data "$STAGE")"
  elif [ -e "$STAGE/$UNFINISHED" ]; then why="a copy of Dawn's data that did not finish"
  elif data_is_empty "$STAGE"; then why="nothing"
  else why="$(not_dawns_data "$STAGE")"; fi
  if [ -z "$why" ] && dawn_db_ok "$DATA_MP"; then
    # Dawn's database on the SD card written after the one on the disk: Dawn ran on the copy on the card while the disk
    # was not mounted, and what it changed then is hidden from here on
    ref="$STAGE/dawn.db"; if [ "$STAGE/dawn.db-wal" -nt "$ref" ]; then ref="$STAGE/dawn.db-wal"; fi
    [ -z "$(find "$DATA_MP" -mindepth 1 -maxdepth 1 -type f '(' -name dawn.db -o -name dawn.db-wal ')' -newer "$ref" 2>/dev/null)" ] || sd_newer=1
  fi
  if umount "$STAGE"; then rmdir "$STAGE" || true; STAGE=""; fi
  if [ -n "$why" ]; then
    DATA_NOT_UP="$dev, which /etc/fstab mounts there, holds $why"
    again="--data-device $dev"; if [ "$opt" = loop ]; then again="--data-image-mb $(( $(stat -c %s "$dev" 2>/dev/null || echo 0) / 1048576 ))"; fi
    case "$why" in
      nothing) DATA_NOT_UP_FIX="run this again with $again, which copies Dawn's data onto it (the copy on the SD card under $DATA_MP: the run says how old it may be)";;
      "a copy of"*) DATA_NOT_UP_FIX="run this again with $again: the copy is made again";;
      *) DATA_NOT_UP_FIX="if that is not the disk Dawn's data is on, plug that one in, and name it in /etc/fstab by its UUID (lsblk -f lists them) in place of $spec; if it is, see what is at its top (sudo mount $dev /mnt; ls -la /mnt; sudo umount /mnt) and move what is not Dawn's off it. Then run this again";;
    esac
    return 1
  fi
  if ! stop_for_data; then
    DATA_NOT_UP="${STOPPED_FOR_DATA[*]} did not stop, so it was not mounted under them"
    DATA_NOT_UP_FIX="systemctl status ${STOPPED_FOR_DATA[*]} says why; then run this again"
    return 1
  fi
  # The very device that was looked at, not what the line finds once more (UUID= or LABEL= could find another disk by
  # now: a copy of this one, say), with the line's own options and nosuid,nodev whatever they say. With nofail, mount
  # says nothing and succeeds should the device have gone.
  mount -t ext4 -o "${lopts:+$lopts,}nosuid,nodev" "$dev" "$DATA_MP" || true
  src="$(findmnt -n -o SOURCE --mountpoint "$DATA_MP" 2>/dev/null || true)"
  if [ -z "$src" ]; then
    DATA_NOT_UP="$dev does not mount there with the options of its line in /etc/fstab ($line)"
    DATA_NOT_UP_FIX="dmesg | tail shows why (a mistake in that line, perhaps); then run this again"
    return 1
  fi
  # (an image is mounted through a loop device, which findmnt names in its place)
  if [ "$(readlink -f "$src")" != "$(readlink -f "$dev")" ] && [ "$(readlink -f "$(src_name "$src")")" != "$(readlink -f "$dev")" ]; then
    umount "$DATA_MP" 2>/dev/null || umount -l "$DATA_MP" 2>/dev/null || true
    DATA_NOT_UP="what mounted there ($src) is not $dev, which was looked at, so it was taken off again"
    return 1
  fi
  # A disk: on no image attached with losetup, now that the mount holds it (one detached and attached again as an
  # image between the look and the mount: security review, rounds T and U)
  if [ "$opt" != loop ] && on_image "$src"; then
    umount "$DATA_MP" 2>/dev/null || umount -l "$DATA_MP" 2>/dev/null || true
    DATA_NOT_UP="what mounted there ($src) is on an image attached with losetup, not a disk, so it was taken off again"
    DATA_NOT_UP_FIX="connect the disk Dawn's data is on, then run this again"
    return 1
  fi
  DATA_WAS_ON="$(src_name "$src")"
  echo "$DATA_MP was not mounted, although /etc/fstab mounts Dawn's data there: mounted now, from $dev"
  if [ "$sd_newer" -eq 1 ]; then
    warn "Dawn's database in $DATA_MP on the SD card was written after the one on $dev: Dawn ran on the copy on the SD card while $dev was not mounted (with the line for $DATA_MP taken out of /etc/fstab; or, before Dawn 0.9.0, whenever $dev was missing at boot). Any alarm, station or setting changed in that time was changed there, and is hidden under the mount now (Dawn writes its database when nothing is changed too, so there may be none)" \
         "$(sd_copy_fix "$dev")"
  fi
  return 0
}
# lost_disk_way <where the copy goes>: what taking out the line for a disk that is lost means. The copy on the SD card
# is as Dawn last left it there, and nothing in it says so: said here, where it is chosen.
lost_disk_way() {
  echo "If that disk is lost: take its line out of /etc/fstab, keeping the file as it was (sudo cp -p /etc/fstab /etc/fstab.dawn-keep first: should the disk turn up again, its line is there), and run this again. Dawn's data is then the copy on the SD card under $DATA_MP, as Dawn last left it there (what was changed on that disk is lost, and an alarm deleted there is back), and that is what goes onto $1; a backup saved since (Settings → Backup) can be restored once Dawn runs"
}
# uuid_alone <uuid> <device>: the run stops when another disk carries the same UUID (a copy made with dd, say)
uuid_alone() {
  local others images own
  others="$(spec_others "UUID=$1" "$2" | paste -sd ' ' -)"
  [ -z "$others" ] || die "the filesystem on $DATA_DEVICE has the same UUID ($1) as $others: whichever boot found first would be mounted as Dawn's data" \
                          "give $DATA_DEVICE a UUID of its own (it is not mounted): $(new_uuid_cmd "$DATA_DEVICE"), and run this again; or take the other one out, if it is not wanted"
  # Dawn's data in use, on its own image (mounted at $DATA_MP through a loop device), with that UUID: $DATA_DEVICE is a
  # copy of it (made with dd, say). A UUID of its own for it; never the detach below, which would take Dawn's data
  # away, and which boot attaches all the same, by its line (security review, round U)
  own="$(findmnt -n -o SOURCE --mountpoint "$DATA_MP" 2>/dev/null || true)"
  if [ -n "$own" ] && on_image "$own" && blkid -c /dev/null -o device -t "UUID=$1" 2>/dev/null | grep -qxF -- "$own"; then
    die "the filesystem on $DATA_DEVICE has the same UUID ($1) as Dawn's data in use, on $(src_name "$own" | printable) (a copy of it, made with dd, say): whichever were found first by that UUID would be mounted as Dawn's data" \
        "give $DATA_DEVICE a UUID of its own (it is not mounted): $(new_uuid_cmd "$DATA_DEVICE"), and run this again"
  fi
  # and no image attached with losetup carries it (a backup of it, looked at): boot attaches none, but this run mounts
  # $DATA_DEVICE by its line, whose UUID could find the image in its place (security review, round S)
  images="$(spec_images "UUID=$1" | paste -sd ' ' - | printable)"
  [ -z "$images" ] || die "the filesystem on $DATA_DEVICE has the same UUID ($1) as what is on an image attached with losetup: $images (a copy of it, say), which the mount by the line in /etc/fstab could find in its place" \
                          "detach it ($(loops_detach "UUID=$1" | printable)): boot does not attach it either; then run this again"
}
data_device() {
  local real cur fstype pttype mounted children plan uuid line spec named from=""
  # (the name resolved first, and what it names checked: a link could be pointed elsewhere in between; security
  # review, round T)
  real="$(readlink -f "$DATA_DEVICE")"
  [ -b "$real" ] || die "--data-device $DATA_DEVICE is not a block device" "lsblk -f lists the disks and partitions on this machine"
  # (boot does not attach an image with losetup, so Dawn's data on one would be missing at every boot: an image of
  # Dawn's own is made with --data-image-mb, and /etc/fstab mounts it by its path)
  if on_image "$real"; then
    die "--data-device $DATA_DEVICE is on an image attached with losetup ($(loop_image "$(loop_under "$real")" | printable)), which boot does not attach: Dawn's data would be missing at every boot" \
        "name a disk, or a partition on one (lsblk -f lists them); for Dawn's data on an image, --data-image-mb makes one, which /etc/fstab mounts by its path"
  fi
  cur="$(findmnt -n -o SOURCE --mountpoint "$DATA_MP" 2>/dev/null || true)"
  if [ -n "$cur" ]; then
    if [ "$(readlink -f "$cur")" = "$real" ]; then echo "$DATA_MP is already mounted from $DATA_DEVICE"; return 0; fi
    # Dawn's data is on another device: it moves, copied from that device as it is now. (The copy on the SD card under
    # it is as Dawn last left it on the card: copied instead, it would lose everything since.)
    from="$(src_name "$cur")"
    echo "Dawn's data is on $from now: it is copied onto $DATA_DEVICE, which $DATA_MP is then mounted from instead"
  fi
  line="$(fstab_line_for /etc/fstab "$DATA_MP")"
  fstype="$(blk TYPE "$real")" && pttype="$(blk PTTYPE "$real")" \
    || die "blkid cannot tell what is on $DATA_DEVICE (more than one filesystem signature, or it cannot be read), so it is left alone" "lsblk -f $DATA_DEVICE and sudo wipefs $DATA_DEVICE (which only lists them) show what is there"
  mounted="$(findmnt -n -o TARGET --source "$real" 2>/dev/null | head -n 1 || true)"
  children="$(lsblk -n -o NAME "$real" 2>/dev/null | tail -n +2 | wc -l || true)"
  plan="$(data_device_plan "$fstype" "$pttype" "$mounted" "${children:-0}" "$FORMAT_DATA")" \
    || die "--data-device $DATA_DEVICE: ${plan#refuse: }" "nothing on it was changed; lsblk -f $DATA_DEVICE shows what it holds"
  uuid=""
  if [ "$plan" = use ]; then
    uuid="$(blk UUID "$real")" || true
    echo "$DATA_DEVICE holds an ext4 filesystem: it is used, not formatted"
    # before the line in /etc/fstab is looked at, whose lookup could find the other disk with this UUID
    if [ -n "$uuid" ]; then uuid_alone "$uuid" "$real"; fi
  fi
  if [ -z "$from" ] && [ -n "$line" ]; then
    # a line from an earlier run is kept when it names this very filesystem; anything else is not this script's to edit
    # (for a move, the line is the device in use's, and the new device's takes its place)
    spec="${line%%[[:space:]]*}"
    case "$spec" in /dev/*) named="$spec";; *=*) named="$(spec_device "$spec" || true)";; *) named="";; esac
    if [ "$plan" != use ] || [ -z "$named" ] || [ "$(readlink -f "$named")" != "$real" ]; then
      die "/etc/fstab already has a line for $DATA_MP that is not this filesystem: $line" \
          "this run did not mount the disk that line names (${DATA_NOT_UP:-nothing is mounted there}). If that disk holds Dawn's data and can be connected: connect it and run this again as it is; it is mounted, and Dawn's data copied from it onto $DATA_DEVICE (a run without --data-device says what keeps it from being mounted, and what to do). $(lost_disk_way "$DATA_DEVICE")"
    fi
  fi
  # boot checks it (the line this run writes has a pass number) and does not mount it with errors left: nor is it used.
  # After the refusals above, as e2fsck -p mends what it safely can: a refused run changes nothing on it.
  if [ "$plan" = use ]; then
    boot_check "$real" || die "the filesystem on $DATA_DEVICE has errors that the check at boot (e2fsck -p) does not mend, or could not be checked so (what e2fsck said is above): boot would not mount it, so it is not used" \
                              "sudo e2fsck -f $DATA_DEVICE mends what it can (it asks before each change), then run this again; or, if nothing on it is wanted, sudo wipefs -a $DATA_DEVICE empties it, and the next run formats it"
  fi
  if [ "$plan" = format ]; then
    if [ -n "$fstype" ]; then echo "formatting $DATA_DEVICE as ext4: the $fstype filesystem on it is erased, as --format-data-device says"
    else echo "formatting $DATA_DEVICE as ext4 (nothing was found on it)"; fi
    mkfs.ext4 -q -F -L dawn-data "$real" || die "mkfs.ext4 could not format $DATA_DEVICE" "its message is above; a device in use (swap, part of a RAID or LVM) cannot be formatted"
    uuid="$(blk UUID "$real")" || true
  fi
  [ -n "$uuid" ] || die "the filesystem on $DATA_DEVICE has no UUID to put in /etc/fstab" "$(new_uuid_cmd "$DATA_DEVICE") gives it one; then run this again"
  uuid_alone "$uuid" "$real"
  if [ -n "$from" ]; then
    copy_data_onto "$real" "" 1
    move_data_mount "$from" "UUID=$uuid $DATA_MP ext4 $DATA_OPTS 0 2"
  else
    copy_data_onto "$real" "" 0 "$([ -n "$line" ] && echo 1 || echo 0)"
    mount_data "$real" "UUID=$uuid" "$DATA_OPTS"
  fi
}
data_image() {
  local img=/var/dawn-data.img free line size
  if mountpoint -q "$DATA_MP"; then echo "$DATA_MP is already a mount of its own ($(src_name "$(findmnt -n -o SOURCE --mountpoint "$DATA_MP")")): left as it is"; return 0; fi
  line="$(fstab_line_for /etc/fstab "$DATA_MP")"
  if [ -n "$line" ] && [ "${line%%[[:space:]]*}" != "$img" ]; then
    die "/etc/fstab already has a line for $DATA_MP that is not the image $img: $line" \
        "this run did not mount the disk that line names (${DATA_NOT_UP:-nothing is mounted there}). If that disk holds Dawn's data and can be connected: connect it and run this again without --data-image-mb; Dawn runs on it (a run without --data-image-mb says what keeps it from being mounted, and what to do). $(lost_disk_way "the image")"
  fi
  if [ -f "$img" ] && [ "$(blk TYPE "$img" || true)" != ext4 ]; then
    die "$img is there but holds no ext4 filesystem" "nothing uses it: sudo rm $img, and run this again"
  fi
  # A new image is made and filled under another name, and given its own only once the copy onto it is complete: what a
  # run that did not finish leaves is never taken for Dawn's data, and the next run makes it again, at the size asked for
  rm -f "$img.new"
  if [ ! -f "$img" ]; then
    free="$(df --output=avail -m /var | tail -n 1 | tr -d ' ')"
    [ "$free" -gt $((DATA_IMAGE_MB + 200)) ] || die "there are $free MB free in /var, not enough for a $DATA_IMAGE_MB MB image" "ask for a smaller one or free some space (df -h /var)"
    fallocate -l "${DATA_IMAGE_MB}M" "$img.new"
    mkfs.ext4 -q -F -L dawn-data "$img.new"
    copy_data_onto "$img.new" loop 0
    mv "$img.new" "$img"
  else
    size=$(( $(stat -c %s "$img") / 1048576 ))
    if [ "$size" -ne "$DATA_IMAGE_MB" ]; then echo "note: $img is already there ($size MB), and is used as it is: --data-image-mb $DATA_IMAGE_MB does not change its size"; fi
    copy_data_onto "$img" loop 0 "$([ -n "$line" ] && echo 1 || echo 0)"
  fi
  mount_data "$img" "$img" "loop,$DATA_OPTS"
}
# check_data_fstab_line: the /etc/fstab line for Dawn's data, mounted now or not, and whoever wrote it. Without nofail,
# a device missing or damaged at boot stops the Pi in emergency mode, and no alarm rings. A line that Dawn itself wrote
# before 0.9 is brought up to date here, naming what it named; any other is its owner's, and what to put in its place is
# said. A device named as /dev/sdX is the disk that has that name when the Pi starts, which need not be the one Dawn's
# data is on: naming it by its UUID is said, never done (which disk is Dawn's, the person who reads this knows; the
# UUID is given when the disk that name finds is mounted there now and holds Dawn's data).
check_data_fstab_line() {
  local line missing spec src uuid="" new byname=""
  line="$(fstab_line_for /etc/fstab "$DATA_MP")"
  [ -n "$line" ] || return 0
  missing="$(fstab_opts_missing "$line")"
  [ -n "$missing" ] || return 0
  spec="${line%%[[:space:]]*}"
  case "$spec" in
    /dev/*)
      src="$(findmnt -n -o SOURCE --mountpoint "$DATA_MP" 2>/dev/null || true)"
      if [ -n "$src" ] && [ "$(readlink -f "$src")" = "$(readlink -f "$spec")" ] && holds_dawns_data "$DATA_MP"; then uuid="$(blk UUID "$spec" || true)"; fi
      if [ -n "$uuid" ]; then uuid="UUID=$uuid (the disk mounted there now, which holds Dawn's data)"
      else uuid="UUID=<the UUID of the disk Dawn's data is on: lsblk -f lists them>"; fi
      byname=" (better still, with $uuid in place of $spec, which is whichever disk has that name when the Pi starts)"
      ;;
  esac
  if fstab_old_dawn_line "$line"; then
    if [ "$spec" = /var/dawn-data.img ]; then new="$spec $DATA_MP ext4 loop,$DATA_OPTS 0 2"; else new="$spec $DATA_MP ext4 $DATA_OPTS 0 2"; fi
    if fstab_with_line_for /etc/fstab "$DATA_MP" "$new" >/etc/fstab.dawn-new \
       && cp -p /etc/fstab /etc/fstab.dawn-bak && mv -f /etc/fstab.dawn-new /etc/fstab; then
      if [ "$SYSTEMD_UP" -eq 1 ]; then systemctl daemon-reload || true; fi
      echo "the /etc/fstab line an earlier Dawn wrote for $DATA_MP had no ${missing// /, }: from the next start it is '$new' (the file before is /etc/fstab.dawn-bak)"
      if [ -n "$byname" ]; then echo "note: $spec in it is whichever disk has that name when the Pi starts; $uuid in its place would name the disk itself"; fi
      return 0
    fi
    rm -f /etc/fstab.dawn-new
  else
    new="$(printf '%s\n' "$line" | awk -v add="${missing// /,}" '{ $4 = $4 "," add; print }')"
  fi
  case " $missing " in
    *" nofail "*) warn "the /etc/fstab line for $DATA_MP has no nofail: were that device missing or damaged at boot, the Pi would stop in emergency mode and no alarm would ring" \
                       "put this line in its place in /etc/fstab: $new$byname";;
    *) echo "note: the /etc/fstab line for $DATA_MP has no ${missing// /, }, which Dawn's data needs neither of; with them: $new$byname";;
  esac
}
# data_spec_alone: $DATA_MP is mounted by a line in /etc/fstab that names a UUID or a label, and another disk carries it
# too (a copy made with dd, say): which of them boot mounts is chance, and the one mounted now may be the older copy.
# Said at every run (bring_up_fstab_data and data_device refuse such a disk; here it is mounted already); nothing is
# changed: which one is Dawn's data, the person who reads this knows.
data_spec_alone() {
  local spec all src fix
  mountpoint -q "$DATA_MP" || return 0
  spec="$(fstab_line_for /etc/fstab "$DATA_MP")"
  spec="${spec%%[[:space:]]*}"
  case "$spec" in UUID=*|LABEL=*|PARTUUID=*|PARTLABEL=*) ;; *) return 0;; esac
  # Mounted from an image attached with losetup, for such a line (by hand, while the disk was away): boot attaches
  # none, and mounts the disk; what Dawn changes now is on the image (security review, round S)
  src="$(findmnt -n -o SOURCE --mountpoint "$DATA_MP" 2>/dev/null || true)"
  if [ -n "$src" ] && on_image "$src"; then
    warn "$DATA_MP is mounted from $src, which is on an image attached with losetup ($(loop_image "$(loop_under "$src")" | printable)), not from a disk, though /etc/fstab names it by $spec: boot does not attach the image, so it mounts the disk that carries $spec, and what Dawn changes now is on the image" \
         "sudo systemctl stop dawn-face dawn-core dawn-timed dawn-dab && $(loop_detach "$(loop_under "$src")"); connect the disk Dawn's data is on, and run this again: that mounts it and starts Dawn on it"
    return 0
  fi
  # (the disks: an image attached with losetup, to look at a backup, say, is none: spec_disks)
  all="$(spec_disks "$spec" | paste -sd ' ' - || true)"
  [ "$(printf '%s\n' "$all" | wc -w)" -gt 1 ] || return 0
  src="$(src_name "$src")"
  # A new UUID changes no label and no partition's id (the sceptic, round O: followed for a LABEL= line, the next run
  # found the label on both disks still, and mounted neither): such a line is made to name the disk by its UUID
  case "$spec" in
    UUID=*) fix="Give each one that is not Dawn's data a UUID of its own while it is not mounted ($(new_uuid_cmd '<it>')), or unplug it";;
    *) fix="A UUID of its own does not change a ${spec%%=*}: put the UUID of the one Dawn's data is on (sudo blkid -s UUID -o value <it> shows it) in the line for $DATA_MP in /etc/fstab, as UUID=<that> in place of $spec, and give each one that is not Dawn's data a UUID of its own while it is not mounted ($(new_uuid_cmd '<it>')), or unplug it";;
  esac
  warn "$spec, which /etc/fstab mounts at $DATA_MP, is on more than one disk ($all): which of them boot mounts is chance, and the one mounted now, $src, may be an old copy (one made with dd, say)" \
       "lsblk -f shows them. $fix; should that be $src, first sudo systemctl stop dawn-face dawn-core dawn-timed dawn-dab && sudo umount $DATA_MP. Then run this again"
}
# Where Dawn's data is as this run begins, when that is not the SD card: see start_after_data
if mountpoint -q "$DATA_MP"; then DATA_WAS_ON="$(src_name "$(findmnt -n -o SOURCE --mountpoint "$DATA_MP")")" DATA_AT_START="$DATA_WAS_ON"; fi
# A run killed outright (kill -9) while it looked at a filesystem, or copied onto one, leaves it mounted: this run holds
# the lock, so whatever is mounted where a run does that is such a leftover (/run/dawn-data.* is where 0.9.0 did)
for d in /run/dawn-data.* "$STAGE_ROOT"/data.*; do
  [ -d "$d" ] || continue
  if mountpoint -q "$d"; then umount "$d" 2>/dev/null || umount -l "$d" 2>/dev/null || true; fi
  rmdir "$d" 2>/dev/null || true
done
if [ -d "$STAGE_ROOT" ]; then chmod 0700 "$STAGE_ROOT"; fi
# Set up by an earlier run (or by hand) and not mounted now: what /etc/fstab names is mounted first, if it holds Dawn's
# data (bring_up_fstab_data), whatever else this run is to do with the data. Dawn runs on the older copy underneath
# meanwhile, on a copy of it made in memory (away_runs_on); and a run cut off in a move leaves the data that is to be moved, or
# the move made, on the disk named there.
if [ -n "$(fstab_line_for /etc/fstab "$DATA_MP")" ] && ! mountpoint -q "$DATA_MP" && ! bring_up_fstab_data; then
  if [ -n "$DATA_DEVICE" ] || [ "$DATA_IMAGE_MB" -gt 0 ]; then echo "note: $DATA_MP is not mounted, although /etc/fstab mounts Dawn's data there: $DATA_NOT_UP"
  else
    DATA_AWAY_SAID=1
    warn "$DATA_MP is not mounted, although /etc/fstab mounts Dawn's data there: $DATA_NOT_UP. $(away_runs_on)" \
         "$DATA_NOT_UP_FIX: that mounts it and starts Dawn on it. ($(sd_instead))"
  fi
fi
if [ -n "$DATA_DEVICE" ]; then data_device
elif [ "$DATA_IMAGE_MB" -gt 0 ]; then data_image
fi
adopt_copy
check_data_fstab_line
# Dawn runs again as soon as its data is in place, not only at the end of the run: the builds that follow can take an
# hour on a first install, and an alarm set for that hour still rings
start_after_data
# after Dawn is started again: blkid reads every disk, which a slow or failing one can make last minutes
data_spec_alone
# Everything in Dawn's data is the dawn user's, and is made so here at every run: what is on the SD card, and a disk
# mounted there that holds Dawn's data and nothing else, or nothing yet (holds_dawns_data, data_is_empty). Any other
# disk mounted there (at boot, say, by a line in /etc/fstab that names a device as /dev/sdX, which finds whichever disk
# has that name today) is left as it is, and so are the owners of what is on it: one with files Dawn does not keep and
# no Dawn's database is plainly not Dawn's data, and the install stops; one that may yet be (Dawn's database and
# something more, or no database and only what Dawn keeps) is said to be left so, and the install goes on.
DATA_OWNED="$DATA_MP"
if mountpoint -q "$DATA_MP" && ! holds_dawns_data "$DATA_MP" && ! data_is_empty "$DATA_MP"; then
  data_src="$(src_name "$(findmnt -n -o SOURCE --mountpoint "$DATA_MP")")"
  data_why="$(not_dawns_data "$DATA_MP")"
  data_fix="if that is not the disk Dawn's data is on: sudo systemctl stop dawn-face dawn-core dawn-timed dawn-dab && sudo umount $DATA_MP, name the right disk by its UUID in its line in /etc/fstab (lsblk -f lists them), and run this again"
  if [ -n "$(dawns_data_strangers "$DATA_MP")" ] && ! dawn_db_ok "$DATA_MP"; then
    die "$DATA_MP is mounted from $data_src, which holds $data_why and no dawn.db that is Dawn's database: it is not handed to the $DAWN_USER user, and the install stops here" \
        "$data_fix. If it is, move those files off the top of it and run this again"
  fi
  DATA_OWNED=""
  warn "$DATA_MP is mounted from $data_src, which holds $data_why: it is left as it is, and what is on it is not made the $DAWN_USER user's" \
       "$data_fix. If it is, see what is at its top (ls -la $DATA_MP), move what is not Dawn's off it, and run this again"
fi
# A disk that was mounted there as the run began (at boot, by its line in /etc/fstab) and holds nothing: Dawn's data is
# not on it, and Dawn starts afresh there. Right for a disk that is to hold Dawn's data from now on; for the wrong disk
# (a line that names a device as /dev/sdX finds whichever disk has that name at boot) this is the only sign. Said once:
# Dawn's database is on it by the next run.
if [ -n "$DATA_AT_START" ] && mountpoint -q "$DATA_MP" && [ "$(src_name "$(findmnt -n -o SOURCE --mountpoint "$DATA_MP")")" = "$DATA_AT_START" ] && data_is_empty "$DATA_MP"; then
  warn "$DATA_MP is mounted from $DATA_AT_START, which holds nothing: Dawn starts there afresh, with no alarms, stations or settings of its own (the copy on the SD card, under the mount, is not used)" \
       "if that is not the disk Dawn's data is on: sudo systemctl stop dawn-face dawn-core dawn-timed dawn-dab && sudo umount $DATA_MP, name the right disk by its UUID in its line in /etc/fstab (lsblk -f lists them), and run this again. If it is, nothing needs doing. Alarms, presets and stations Dawn had in $DATA_MP on the SD card, if any: $(sd_copy_fix "$DATA_AT_START")"
fi
# (chown -R changes links themselves, never what they point to)
chown -R "$DAWN_USER:$DAWN_USER" ${DATA_OWNED:+"$DATA_OWNED"} /etc/dawn
as_dawn mkdir -p "$DATA_MP/media" "$DATA_MP/logos" \
  || fail_later "$DATA_MP/media and $DATA_MP/logos could not be made by the $DAWN_USER user: the sounds and station logos added in the web UI cannot be kept" \
                "the message above says why; ls -ld $DATA_MP should show the $DAWN_USER user as its owner (if a warning above says $DATA_MP is left as it is, that comes first)"
# config.yaml is the dawn user's file in the dawn user's directory: it is made, and later edited, as that user
CONFIG_NEW=0
if [ -L "$CONFIG" ] || { [ -e "$CONFIG" ] && [ ! -f "$CONFIG" ]; }; then
  die "$CONFIG is not a plain file (a symbolic link, or something else): this script does not read or write through it" \
      "put Dawn's configuration file itself there (or remove it, to start again from the example), then run this again"
fi
if [ ! -e "$CONFIG" ]; then
  as_dawn tee -- "$CONFIG" <"$HERE/config/config.example.yaml" >/dev/null && as_dawn chmod 0644 "$CONFIG" \
    || die "$CONFIG could not be made from the example" "the message above says why; ls -ld /etc/dawn should show the $DAWN_USER user as its owner"
  CONFIG_NEW=1
fi

# ---------------------------------------------------------------------------
# Python environment
# ---------------------------------------------------------------------------
step "python venv" "pip needs the network (pypi.org, and piwheels.org on a Pi) and about 300 MB free in /opt (df -h /opt). Its own messages are above."
VENV="$DAWN_DIR/.venv"
PY="$VENV/bin/python"
# a venv made for another Python (the OS was upgraded under it) or cut short while it was made cannot be repaired by pip
venv_ok() {
  local want have
  [ -x "$PY" ] || return 1
  want="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')" || return 1
  have="$(as_dawn timeout 10 sed -n 's/^version *= *\([0-9]*\.[0-9]*\).*/\1/p' "$VENV/pyvenv.cfg" 2>/dev/null | head -n 1 || true)"
  [ "$want" = "$have" ] || return 1
  as_dawn "$PY" -m pip --version >/dev/null 2>&1
}
if [ ! -d "$VENV" ]; then
  as_dawn python3 -m venv --system-site-packages "$VENV"
elif ! venv_ok; then
  echo "the Python environment in $VENV is not usable (made for another Python version, or incomplete): making it again"
  as_dawn python3 -m venv --clear --system-site-packages "$VENV"
fi
PIP=(sudo -u "$DAWN_USER" env PIP_CACHE_DIR="$PIP_CACHE" "$PY" -m pip)
"${PIP[@]}" install -q --upgrade pip || echo "note: pip itself was not upgraded (no network?); the one in the venv is used"
if ! "${PIP[@]}" install -q -e "$DAWN_DIR/core[pi]" -e "$DAWN_DIR/dawn-timed"; then
  echo "installing with the Raspberry Pi extras failed; installing Dawn without them, then the extras one at a time"
  "${PIP[@]}" install -q -e "$DAWN_DIR/core" -e "$DAWN_DIR/dawn-timed" \
    || die "pip could not install Dawn's Python packages (its messages are above)"
  mapfile -t PI_EXTRAS < <(python3 -c 'import sys, tomllib; print("\n".join(tomllib.load(open(sys.argv[1], "rb"))["project"]["optional-dependencies"]["pi"]))' "$HERE/core/pyproject.toml" 2>/dev/null || true)
  for req in "${PI_EXTRAS[@]}"; do
    case "$req" in
      gpiozero*|lgpio*) USES="the GPIO buttons, the encoder and the GPIO buzzer";;
      smbus2*) USES="the light sensor";;
      dbus*) USES="Bluetooth";;
      pyserial*) USES="a GPS receiver read over a serial port";;
      *) USES="what uses it";;
    esac
    "${PIP[@]}" install -q "$req" || warn "the Python package '$req' could not be installed: $USES will not work" \
      "pip's message is above (no network, or it has to be compiled and a -dev package is missing); when that is put right, run this again"
  done
fi
as_dawn "$PY" -I -c 'import dawn_core, dawn_timed' \
  || die "Dawn's Python packages are installed but do not import (the error is above)" "sudo rm -rf $VENV and run this again: the environment is made afresh"

# The settings this script needs, as dawn-core itself reads them (defaults filled in; a section that does not
# validate on its defaults). They are values, never code: each is checked before it is used.
CFG_HOSTNAME="" CFG_AIRPLAY=Dawn CFG_PANEL=auto CFG_ROT=0 CFG_HOTSPOT=true
read_config() {
  local out vals=() rc=0
  out="$(as_dawn timeout 30 env DAWN_CONFIG="$CONFIG" "$PY" -I -m dawn_core.config.get general.hostname airplay.effective_name \
          display.panel display.rotation network.hotspot.enabled web.port 2>"$TMP/config.err")" || rc=$?  # web.port last: never empty
  mapfile -t vals <<<"$out"
  if [ "$rc" -ne 0 ] || [ "${#vals[@]}" -ne 6 ]; then
    local why; why="$(tail -n 1 "$TMP/config.err" 2>/dev/null)"; [ "$rc" -ne 124 ] || why="no answer within 30 s"
    warn "$CONFIG could not be read through dawn-core (${why:-no message}): the defaults are used for the name, the panel, the rotation and the port" \
         "see that the file is readable by '$DAWN_USER' (ls -l $CONFIG) and run this again"
    return 0
  fi
  if [ -s "$TMP/config.err" ]; then
    warn "$CONFIG has a mistake in it: $(head -n 1 "$TMP/config.err")" "dawn-core runs on the defaults for the part named until it is corrected (sudoedit $CONFIG); Diagnostics shows the same message"
  fi
  CFG_HOSTNAME="${vals[0]}" CFG_AIRPLAY="${vals[1]:-Dawn}" CFG_HOTSPOT="${vals[4]}"
  if valid_panel "${vals[2]}"; then CFG_PANEL="${vals[2]}"; fi
  case "${vals[3]}" in 90|180|270) CFG_ROT="${vals[3]}";; esac
  if valid_port "${vals[5]}"; then CFG_PORT="${vals[5]}"; fi
}
read_config

# Speaker output: --audio, else what an earlier run chose, else the Audio Amp SHIM (the reference build)
AUDIO_FILE=/etc/dawn/audio-output
if [ -n "$AUDIO_ARG" ]; then
  AUDIO="$(norm_audio "$AUDIO_ARG")"; AUDIO_WHY="--audio"
elif AUDIO="$(norm_audio "$(dawn_read "$AUDIO_FILE")")"; then
  AUDIO_WHY="chosen on an earlier run"
else
  AUDIO=hifiberry; AUDIO_WHY="the default"
  if [ "$IS_PI" -eq 1 ] && [ "$FIRST_INSTALL" -eq 1 ]; then
    warn "no --audio was given, so the Audio Amp SHIM (an I2S amplifier) is assumed: its overlay goes into $BOOTCFG and the Pi's own audio (headphone jack, HDMI) is switched off" \
         "nothing to do when that is the speaker. Otherwise: sudo $HERE/deploy/install.sh --update --audio usb|headphones|hdmi|auto"
  fi
fi
# The panel: --display, else display.panel in config.yaml, else what an earlier --display chose, else what is found
PANEL_FILE=/etc/dawn/display-panel
detect_panel() {
  local c
  for c in /sys/class/drm/card*-DSI-*; do if [ -e "$c/status" ] && grep -q '^connected' "$c/status"; then PANEL=waveshare_dsi; PANEL_WHY="a DSI display is connected"; return 0; fi; done
  for c in /sys/class/drm/card*-DPI-*; do if [ -e "$c/status" ] && grep -q '^connected' "$c/status"; then PANEL=hyperpixel4; PANEL_WHY="a DPI display is connected"; return 0; fi; done
  if grep -qs 'hyperpixel4' "$BOOTCFG"; then PANEL=hyperpixel4; PANEL_WHY="its overlay is in $BOOTCFG"; return 0; fi
  if grep -qsE 'waveshare-panel|vc4-kms-dsi-7inch' "$BOOTCFG"; then PANEL=waveshare_dsi; PANEL_WHY="its overlay is in $BOOTCFG"; return 0; fi
  for c in /sys/class/drm/card*-HDMI-*; do if [ -e "$c/status" ] && grep -q '^connected' "$c/status"; then PANEL=hdmi; PANEL_WHY="an HDMI display is connected"; return 0; fi; done
  case "$MODEL" in
    *"Zero 2"*) PANEL=hdmi; PANEL_WHY="no display was found, and a Zero 2 W has no DSI connector";;
    *) PANEL=waveshare_dsi; PANEL_WHY="assumed";;
  esac
}
PANEL_REMEMBERED="$(dawn_read "$PANEL_FILE")"
if [ -n "$PANEL_ARG" ] && [ "$PANEL_ARG" != auto ]; then
  PANEL="$PANEL_ARG"; PANEL_WHY="--display"
  dawn_write "$PANEL_FILE" "$PANEL" || warn "the panel could not be remembered in $PANEL_FILE: a later run without --display finds it again by itself" "ls -l $PANEL_FILE"
else
  if [ "$PANEL_ARG" = auto ]; then rm -f "$PANEL_FILE"; PANEL_REMEMBERED=""; fi
  if [ "$CFG_PANEL" != auto ]; then PANEL="$CFG_PANEL"; PANEL_WHY="display.panel in config.yaml"
  elif [ -n "$PANEL_REMEMBERED" ] && [ "$PANEL_REMEMBERED" != auto ] && valid_panel "$PANEL_REMEMBERED"; then PANEL="$PANEL_REMEMBERED"; PANEL_WHY="--display on an earlier run"
  else
    detect_panel
    if [ "$PANEL_WHY" = assumed ] && [ "$IS_PI" -eq 1 ]; then
      warn "no display was found, so the reference build's panel (Waveshare 4.3\" DSI) is assumed and its overlay goes into $BOOTCFG" \
           "nothing to do when that is the panel (see that its ribbon cable is seated). Otherwise: sudo $HERE/deploy/install.sh --update --display hdmi|hyperpixel4|none"
    fi
  fi
fi
echo "speaker output: $AUDIO ($AUDIO_WHY)   panel: $PANEL ($PANEL_WHY)   rotation: $CFG_ROT   web port: $CFG_PORT"

# ---------------------------------------------------------------------------
# Web UI
# ---------------------------------------------------------------------------
step "web ui" "The web build's own messages are above."
WEB="$DAWN_DIR/web"
# web/ is the dawn user's: whether it needs building is judged, and the build done, as that user (root reading or
# moving files there would follow links the dawn user put there). Anything but a clear "up to date" builds.
web_needs_build() {
  local rc=0
  # 11, and only 11, is "up to date": sudo, timeout and a missing install-lib.sh fail with codes of their own (1 among them)
  as_dawn timeout 120 bash -c '. "$1" || exit 3; if web_stale "$2"; then exit 10; fi; exit 11' web_stale "$DAWN_DIR/deploy/install-lib.sh" "$WEB" || rc=$?
  [ "$rc" -ne 11 ]
}
# A web UI built elsewhere does here (web/dist is not in git): make deploy builds it, copies the tree to the deploy
# user's home on the Pi, and runs this installer from there, which puts it in place as the dawn user
WEB_ELSEWHERE="on a computer with make, rsync, ssh and npm, from a checkout of the same version of Dawn: make deploy HOST=$(hostname 2>/dev/null || echo '<this Pi>').local DEPLOY_USER=<your user on this Pi> (it builds the web UI there, copies it here with the rest, and runs this installer with --update --no-web)"
WEB_FIX="put right what the build complained about above (no network for npm: ping -c1 registry.npmjs.org; killed for lack of memory on a small board: dmesg | grep -i 'out of memory') and run this again; or $WEB_ELSEWHERE"
if [ "$NO_WEB" -eq 1 ]; then
  echo "--no-web: the web UI in $WEB/dist is used as it is"
elif ! web_needs_build; then
  echo "web/dist is up to date"
elif ! command -v npm >/dev/null 2>&1; then
  echo "npm is not installed: the web UI cannot be built here"
else
  # into web/dist.new, swapped in only when complete: a failed build never leaves the face without a UI
  if ! as_dawn env npm_config_cache="$NPM_CACHE" "$DAWN_DIR/deploy/build-web.sh" "$WEB"; then
    # an update stops here, before anything else is changed, and dawn-update puts the old version back; a first install
    # goes on (the builds take an hour on a small board and need not wait for this) and ends as FAILED
    if [ "$UPDATE" -eq 1 ]; then die "the web UI did not build; the one in use is untouched" "$WEB_FIX"; fi
    fail_later "the web UI did not build$( [ -f "$WEB/dist/index.html" ] && echo "; the previous one is still in place and may not match this version" )" "$WEB_FIX"
    WEB_REPORTED=1
  fi
fi
if [ ! -f "$WEB/dist/index.html" ] || [ ! -f "$WEB/dist/face/index.html" ]; then
  if [ "$NO_WEB" -eq 1 ]; then WEB_FIX="run this again without --no-web to build it here (needs nodejs and npm); or $WEB_ELSEWHERE"
  elif ! command -v npm >/dev/null 2>&1; then WEB_FIX="install nodejs and npm (sudo apt-get install nodejs npm) and run this again; or $WEB_ELSEWHERE"; fi
  [ "${WEB_REPORTED:-0}" -eq 1 ] || fail_later "there is no built web UI in $WEB/dist: the clock face and the control page have nothing to show" "$WEB_FIX"
fi

# ---------------------------------------------------------------------------
# Source builds
# ---------------------------------------------------------------------------
# checkout <dir> <repo> <ref>: a shallow clone of exactly that tag or commit
checkout() {
  local dir="$1" repo="$2" ref="$3"
  if [ ! -d "$dir/.git" ]; then
    rm -rf "$dir"
    git clone --depth 1 --branch "$ref" "$repo" "$dir" 2>/dev/null || git clone "$repo" "$dir" || return 1
  fi
  ( cd "$dir" && { git fetch --depth 1 origin "$ref" 2>/dev/null && git checkout -q --detach FETCH_HEAD; } || git checkout -q --detach "$ref" ) || return 1
}
# fetch_src <dir> <repo> <ref or "">: that tag or commit; with none, the default branch as it is today (and what is
# already there when the network is not)
fetch_src() {
  if [ -n "$3" ]; then checkout "$1" "$2" "$3"; return; fi
  if [ -d "$1/.git" ]; then
    git -C "$1" pull -q --ff-only || echo "note: $1 could not be brought up to date (no network?); building what is there"
  else
    rm -rf "$1"
    git clone -q --depth 1 "$2" "$1" || return 1
  fi
}
built_ref() {  # built_ref <name>: the ref recorded at the last build ("" when unknown)
  python3 - "$VERSIONS_JSON" "$1" <<'PY' 2>/dev/null || true
import json, sys
try:
    print(json.load(open(sys.argv[1])).get(sys.argv[2], {}).get("ref", ""))
except Exception:
    print("")
PY
}
record_build() {  # record_build <name> <ref> <src dir>
  mkdir -p "$(dirname "$VERSIONS_JSON")"
  python3 - "$VERSIONS_JSON" "$1" "$2" "$(git -C "$3" rev-parse --short HEAD 2>/dev/null || echo '?')" <<'PY' || true
import json, sys, time
path, name, ref, commit = sys.argv[1:5]
try:
    data = json.load(open(path))
except Exception:
    data = {}
data[name] = {"ref": ref, "commit": commit, "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
json.dump(data, open(path, "w"), indent=1)
PY
}
# a rebuild is due with --rebuild, when the binary is missing, or when a different ref than the one built is wanted
# (an install from before refs were recorded keeps what it has; the link check below still runs)
want_build() {  # want_build <name> <ref> <present?>
  [ "$REBUILD" -eq 1 ] && return 0
  [ "$3" -eq 0 ] && return 0
  local was; was="$(built_ref "$1")"
  [ -n "$was" ] && [ "$was" != "$2" ]
}
RTLSDR_BUILT=0
build_rtlsdr() {
  local present=0
  command -v rtl_test >/dev/null 2>&1 && [ -f /usr/local/lib/librtlsdr.so ] && present=1
  if ! want_build rtlsdr "$RTLSDR_REF" "$present"; then echo "rtl-sdr-blog present"; return 0; fi
  step "building rtl-sdr-blog $RTLSDR_REF (V4 support)"
  mkdir -p "$SRC_DIR" && cd "$SRC_DIR" || return 1
  checkout rtl-sdr-blog "$RTLSDR_REPO" "$RTLSDR_REF" || return 1
  mkdir -p rtl-sdr-blog/build && cd rtl-sdr-blog/build || return 1
  # each step returns on failure: called as `build_rtlsdr || warn`, set -e does not apply inside it
  cmake .. -DINSTALL_UDEV_RULES=ON -DDETACH_KERNEL_DRIVER=ON -DCMAKE_INSTALL_PREFIX=/usr/local >/dev/null || return 1
  make -j"$(nproc)" >/dev/null || return 1
  make install >/dev/null || return 1
  ldconfig
  record_build rtlsdr "$RTLSDR_REF" "$SRC_DIR/rtl-sdr-blog"
  RTLSDR_BUILT=1
  echo "rtl-sdr-blog $RTLSDR_REF installed"
}
build_welle() {
  local present=0 force="${1:-0}"
  command -v welle-cli >/dev/null 2>&1 && present=1
  # a welle-cli built before the blog library was installed links the distro librtlsdr and never gets V4 support
  if [ "$force" -eq 0 ] && [ "$RTLSDR_BUILT" -eq 0 ] && ! want_build welle "$WELLE_REF" "$present"; then echo "welle-cli present"; return 0; fi
  step "building welle.io $WELLE_REF (welle-cli)"
  mkdir -p "$SRC_DIR" && cd "$SRC_DIR" || return 1
  checkout welle.io "$WELLE_REPO" "$WELLE_REF" || return 1
  rm -rf welle.io/build && mkdir -p welle.io/build && cd welle.io/build || return 1
  cmake .. -DBUILD_WELLE_IO=OFF -DBUILD_WELLE_CLI=ON -DRTLSDR=ON -DAIRSPY=OFF -DSOAPYSDR=OFF -DPROFILING=OFF -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_PREFIX_PATH=/usr/local >/dev/null || return 1
  make -j"$( [ "$LOW_POWER" -eq 1 ] && echo 2 || nproc )" welle-cli >/dev/null || return 1
  install -m 0755 welle-cli /usr/local/bin/welle-cli || return 1
  record_build welle "$WELLE_REF" "$SRC_DIR/welle.io"
  echo "welle-cli installed: $(welle-cli --help 2>&1 | head -1 || true)"
}
welle_links_blog_lib() { ldd /usr/local/bin/welle-cli 2>/dev/null | grep -q 'librtlsdr.* => /usr/local/lib/'; }
check_welle_link() {
  command -v welle-cli >/dev/null 2>&1 || return 0
  [ -f /usr/local/lib/librtlsdr.so ] || return 0
  if welle_links_blog_lib; then rm -f "$SDR_LIB_WARNING"; return 0; fi
  echo "welle-cli does not use /usr/local/lib/librtlsdr (the RTL-SDR Blog library with V4 support); rebuilding it once"
  build_welle 1 || true
  if welle_links_blog_lib; then rm -f "$SDR_LIB_WARNING"; return 0; fi
  local got; got="$(ldd /usr/local/bin/welle-cli 2>/dev/null | grep librtlsdr | xargs || true)"
  warn "welle-cli still links '${got:-no librtlsdr}', not the RTL-SDR Blog library in /usr/local/lib: an RTL-SDR Blog V4 will not tune" "sudo $DAWN_DIR/deploy/install.sh --rebuild"
  dawn_write "$SDR_LIB_WARNING" "welle-cli links ${got:-no librtlsdr} instead of the RTL-SDR Blog library in /usr/local/lib" || true
}
build_nqptp() {
  if [ "$REBUILD" -eq 0 ] && command -v nqptp >/dev/null 2>&1; then echo "nqptp present"; return 0; fi
  step "building nqptp (the clock AirPlay 2 needs)"
  mkdir -p "$SRC_DIR" && cd "$SRC_DIR" || return 1
  fetch_src nqptp "$NQPTP_REPO" "$NQPTP_REF" || return 1
  cd nqptp || return 1
  autoreconf -fi >/dev/null || return 1
  ./configure --with-systemd-startup >/dev/null || return 1
  make -j"$(nproc)" >/dev/null || return 1
  make install >/dev/null || return 1
  record_build nqptp "${NQPTP_REF:-default branch}" "$SRC_DIR/nqptp"
  echo "nqptp installed"
}
build_shairport() {
  if [ "$REBUILD" -eq 0 ] && command -v shairport-sync >/dev/null 2>&1 && shairport-sync -V 2>/dev/null | grep -q AirPlay2; then echo "shairport-sync (AirPlay 2) present"; return 0; fi
  step "building shairport-sync (AirPlay 2, PipeWire, metadata, D-Bus)"
  mkdir -p "$SRC_DIR" && cd "$SRC_DIR" || return 1
  fetch_src shairport-sync "$SPS_REPO" "$SPS_REF" || return 1
  cd shairport-sync || return 1
  autoreconf -fi >/dev/null || return 1
  ./configure --sysconfdir=/etc --with-alsa --with-pipewire --with-avahi --with-ssl=openssl --with-soxr --with-metadata --with-dbus-interface --with-airplay-2 --with-systemd-startup >/dev/null || return 1
  make -j"$(nproc)" >/dev/null || return 1
  make install >/dev/null || return 1
  record_build shairport-sync "${SPS_REF:-default branch}" "$SRC_DIR/shairport-sync"
  echo "shairport-sync installed: $(shairport-sync -V | head -1 || true)"
}
# --no-build (how a Software update from the web page runs) builds nothing: say so when something is owed
note_unbuilt() {  # note_unbuilt <name> <ref wanted> <binary> <what it is for>
  local was
  if ! command -v "$3" >/dev/null 2>&1; then
    warn "$3 is not installed and --no-build does not build it: $4 will not work" "sudo $DAWN_DIR/deploy/install.sh --update"
    return 0
  fi
  was="$(built_ref "$1")"
  if [ -n "$2" ] && [ -n "$was" ] && [ "$was" != "$2" ]; then
    warn "$3 was built from $was and this version of Dawn expects $2; --no-build (how a Software update runs) does not rebuild it" "sudo $DAWN_DIR/deploy/install.sh --update   (takes a while: it compiles)"
    # Diagnostics → DAB radio shows this file's text ("The installer found that ...") until a full run clears it
    case "$1" in rtlsdr|welle) [ -e "$SDR_LIB_WARNING" ] || dawn_write "$SDR_LIB_WARNING" "$3 was built from $was and this version of Dawn expects $2" || true;; esac
  fi
}
BUILD_FIX="the compiler's or git's messages are above (a clone needs github.com: ping -c1 github.com; a build needs the -dev packages: see any apt warning). Then: sudo $DAWN_DIR/deploy/install.sh --update"
# The DVB-T kernel driver must not claim the stick: written on every run (it used to be written only when the library
# was built, so an install that found librtlsdr already there never got it), and unloaded now if it is loaded
put_text 0644 /etc/modprobe.d/blacklist-rtlsdr.conf <<'BL'
# Dawn: keep the DVB kernel driver off the RTL-SDR stick
blacklist dvb_usb_rtl28xxu
blacklist rtl2832
blacklist rtl2830
blacklist rtl2832_sdr
blacklist r820t
BL
modprobe -r dvb_usb_rtl28xxu rtl2832_sdr rtl2832 r820t 2>/dev/null || true

if [ "$NO_BUILD" -eq 0 ]; then
  build_rtlsdr || warn "the rtl-sdr-blog library did not build: DAB radio will not work until it does" "$BUILD_FIX"
  build_welle || warn "welle-cli (the DAB decoder) did not build: DAB radio, and the time it carries, will not work until it does" "$BUILD_FIX"
  check_welle_link
  build_nqptp || warn "nqptp did not build: AirPlay 2 will not work until it does" "$BUILD_FIX"
  build_shairport || warn "shairport-sync did not build: AirPlay will not work until it does" "$BUILD_FIX"
else
  note_unbuilt rtlsdr "$RTLSDR_REF" rtl_test "DAB radio"
  note_unbuilt welle "$WELLE_REF" welle-cli "DAB radio"
  note_unbuilt nqptp "" nqptp "AirPlay 2"
  note_unbuilt shairport-sync "" shairport-sync "AirPlay"
fi
cd /

# ---------------------------------------------------------------------------
# Boot config overlays (Pi only), marked block
# ---------------------------------------------------------------------------
# write_boot_file <file> <new content>: replace it only when it differs, keeping the one before as <file>.dawn-bak.
# Should the Pi ever not start after an install: put the SD card in another computer and copy that file back.
write_boot_file() {
  local f="$1" new="$2"
  MANAGED+=("$f")
  cmp -s "$new" "$f" && return 0
  [ -s "$new" ] || { warn "the new $f came out empty, so the one in use is kept" "run this again; if it says so again, report it"; return 0; }
  cp -f "$f" "$f.dawn-bak"
  cp -f "$new" "$f.dawn-new"
  mv -f "$f.dawn-new" "$f"
  sync
  reboot_for "$(basename "$f") changed"
}
if [ "$IS_PI" -eq 1 ] && [ -f "$BOOTCFG" ]; then
  step "boot config ($BOOTCFG)" "$BOOTCFG could not be written: see that /boot/firmware is mounted read-write (mount | grep boot) and not full (df -h /boot/firmware)."
  # [all] first: the block is appended, so it must not land inside a [pi4]/[cm4] section
  OVERLAYS=$'[all]\ndtparam=i2c_arm=on\ndtparam=watchdog=on'
  case "$AUDIO" in
    # Pimoroni Audio Amp SHIM (MAX98357A): I2S on GPIO 18/19/21, GPIO25 driven high at boot.
    # Onboard audio off so the I2S card is the only audio device. Later lines win, so
    # this overrides the stock dtparam=audio=on further up the file.
    hifiberry) OVERLAYS+=$'\ndtparam=audio=off\ndtoverlay=hifiberry-dac\ngpio=25=op,dh';;
    *)         OVERLAYS+=$'\ndtparam=audio=on';;
  esac
  case "$PANEL" in
    # Waveshare 4.3" DSI 43H-800480-IPS-CT (thin panel, Goodix touch over the ribbon) presents
    # itself as the official 7" display. The older PCB-backed 4.3" LCD's overlay
    # (vc4-kms-dsi-waveshare-panel,4_3_inch) leaves this panel dark.
    waveshare_dsi) OVERLAYS+=$'\ndtoverlay=vc4-kms-dsi-7inch';;
    hyperpixel4)   OVERLAYS+=$'\ndtoverlay=vc4-kms-dpi-hyperpixel4';;
  esac
  [ "$LOW_POWER" -eq 1 ] && OVERLAYS+=$'\n# low-power board: smaller GPU split is fine for the kiosk\ngpu_mem=96'
  # A DS3231 real-time clock on I2C bus 1 (0x68; the light sensor at 0x10 does not clash): the right time from the first
  # second after a power cut, GPS or network or not. Answering on 0x68 (or already held by its driver, "UU", from an
  # earlier run's overlay) keeps the overlay; fake-hwclock would only set the clock back to its saved time.
  # On a first install the bus is not on yet (dtparam=i2c_arm=on above takes a reboot): it is switched on for now the
  # way raspi-config does it. Where it cannot be asked at all, an overlay an earlier run put there stays.
  RTC=unknown
  if [ ! -e /dev/i2c-1 ]; then
    if command -v dtparam >/dev/null 2>&1; then dtparam i2c_arm=on >/dev/null 2>&1 || true; fi
    modprobe i2c-dev 2>/dev/null || true
    for _ in 1 2 3; do [ -e /dev/i2c-1 ] && break; sleep 1; done
  fi
  if command -v i2cdetect >/dev/null 2>&1 && [ -e /dev/i2c-1 ]; then
    if i2cdetect -y 1 0x68 0x68 2>/dev/null | grep -Eq '^60:.*(68|UU)'; then RTC=yes; else RTC=no; fi
  elif bootcfg_block "$BOOTCFG" | grep -q '^dtoverlay=i2c-rtc,ds3231'; then
    RTC=yes
    echo "I2C bus 1 cannot be asked right now: the DS3231 overlay an earlier run put in $BOOTCFG stays"
  fi
  if [ "$RTC" = yes ]; then
    OVERLAYS+=$'\n# DS3231 real-time clock on I2C bus 1 (0x68)\ndtoverlay=i2c-rtc,ds3231'
    systemctl disable --now fake-hwclock >/dev/null 2>&1 || true
    echo "DS3231 real-time clock found: overlay added, fake-hwclock disabled (the package stays)"
  elif [ "$RTC" = unknown ]; then
    echo "note: I2C bus 1 is not up yet, so a DS3231 real-time clock could not be looked for; one that is fitted is found by the first run after a reboot (sudo $DAWN_DIR/deploy/install.sh --update, or any Software update)"
  fi
  BOOT_BLOCK="$OVERLAYS" bootcfg_with_block "$BOOTCFG" >"$TMP/config.txt"
  write_boot_file "$BOOTCFG" "$TMP/config.txt"
  case "$PANEL" in
    waveshare_dsi|hyperpixel4)
      grep -q '^dtoverlay=vc4-kms-v3d' "$BOOTCFG" || warn "there is no dtoverlay=vc4-kms-v3d line in $BOOTCFG, and the DSI or DPI panel shows nothing without it" "add the line dtoverlay=vc4-kms-v3d to $BOOTCFG above Dawn's block (Raspberry Pi OS has it by default) and reboot";;
  esac

  # Panel rotation (display.rotation in config.yaml): rotate the console/KMS output on the kernel
  # command line, and rotate touch to match with a libinput calibration matrix.
  CMDLINE=/boot/firmware/cmdline.txt; [ -f "$CMDLINE" ] || CMDLINE=/boot/cmdline.txt
  case "$PANEL" in waveshare_dsi) CONN=DSI-1;; hyperpixel4) CONN=DPI-1;; *) CONN="";; esac
  if [ -f "$CMDLINE" ]; then
    cmdline_with_video "$CMDLINE" "$CONN" "$CFG_ROT" >"$TMP/cmdline.txt"
    write_boot_file "$CMDLINE" "$TMP/cmdline.txt"
  fi
  MATRIX="$(touch_matrix "$CFG_ROT")"
  if [ -n "$MATRIX" ]; then
    put_gen 0644 /etc/udev/rules.d/98-dawn-touch.rules printf '# Dawn: touch follows display.rotation=%s (written by deploy/install.sh)\nENV{ID_INPUT_TOUCHSCREEN}=="1", ENV{LIBINPUT_CALIBRATION_MATRIX}="%s"\n' "$CFG_ROT" "$MATRIX"
  else
    MANAGED+=(/etc/udev/rules.d/98-dawn-touch.rules)
    rm -f /etc/udev/rules.d/98-dawn-touch.rules
  fi
  if [ "$CFG_ROT" != 0 ] && [ -z "$CONN" ]; then
    warn "display.rotation is $CFG_ROT, but the installer only turns the picture of a DSI or DPI panel; on this one ($PANEL) touch is turned and the picture is not" \
         "set the rotation in the display itself, or set display.rotation back to 0 in $CONFIG and run this again"
  fi
  echo "panel rotation: $CFG_ROT"
fi

# ---------------------------------------------------------------------------
# System configuration files
# ---------------------------------------------------------------------------
step "system configuration" "A file under /etc or /usr/local could not be written: the message above names it. A full SD card (df -h /) and a read-only root are the usual causes."
D="$HERE/deploy"  # (what root installs is read from the tree it runs, not from the dawn user's copy of it)
put 0644 "$D/udev/99-dawn.rules" /etc/udev/rules.d/99-dawn.rules
# chrony.conf is Dawn's, written again by every run; what is measured on this machine (the GPS offset) is carried
# over, and directives of your own go in /etc/chrony/conf.d or sources.d, which it reads
install_chrony_conf() {
  local cur=/etc/chrony/chrony.conf new="$TMP/chrony.conf" off ver leap
  [ -d /etc/chrony ] || { warn "there is no /etc/chrony (is chrony installed?): the time sources are not set up" "sudo apt-get install chrony, then run this again"; return 0; }
  if [ -f "$cur" ] && [ ! -f "$cur.dawn-orig" ]; then cp "$cur" "$cur.dawn-orig"; fi
  off="$(chrony_gps_offset "$cur")"
  ver="$(chronyd --version 2>/dev/null | sed -n 's/.*version \([0-9][0-9.]*\).*/\1/p' | head -n 1 || true)"
  leap="$(chrony_leap_directive /usr/share/zoneinfo "$ver")"
  chrony_render "$D/chrony/chrony.conf" "$off" "$leap" >"$new"
  mkdir -p /etc/chrony/conf.d /etc/chrony/sources.d
  # chronyd reads the new file before it replaces the one in use (-p: print the configuration and exit; a chronyd
  # too old to know -p fails on the one-line file too, and then nothing is checked)
  echo 'port 0' >"$TMP/chrony.probe"
  if chronyd -p -f "$TMP/chrony.probe" >/dev/null 2>&1 && ! chronyd -p -f "$new" >/dev/null 2>"$TMP/chrony.err"; then
    warn "chronyd does not accept the new chrony.conf ($(head -n 1 "$TMP/chrony.err")); the one in use is kept" \
         "a file of your own in /etc/chrony/conf.d or sources.d may be what it refuses: correct it and run this again"
    return 0
  fi
  put 0644 "$new" "$cur"
  if [ -n "$off" ]; then echo "chrony: the GPS offset in use ($off s) is kept"; fi
}
install_chrony_conf
put 0644 "$D/gpsd/gpsd" /etc/default/gpsd
if [ "$AUDIO" = hifiberry ]; then EQ_CONF=dawn-eq-mono.conf; else EQ_CONF=dawn-eq.conf; fi
put 0644 "$D/pipewire/$EQ_CONF" /etc/pipewire/pipewire.conf.d/dawn-eq.conf
put 0644 "$D/wireplumber/51-dawn-bluetooth.conf" /etc/wireplumber/wireplumber.conf.d/51-dawn-bluetooth.conf
put 0644 "$D/wireplumber/52-dawn-alsa.conf" /etc/wireplumber/wireplumber.conf.d/52-dawn-alsa.conf
# Pin the chosen output so a USB audio device plugged in later (usb ranks first in audio.sink_priority)
# cannot take over the speaker; auto unpins. Only when --audio says so, or in a config file this run made: on any
# other run the pin is the owner's (the web UI's "Automatic" sets it to null, and that used to be pinned again by the
# next update). Only an unset pin or a sink kind is replaced: a specific PipeWire node picked in the web UI stays.
if [ -n "$AUDIO_ARG" ] || [ "$CONFIG_NEW" -eq 1 ]; then
  [ "$AUDIO" = auto ] && PIN=null || PIN="$AUDIO"
  as_dawn sed -i -E 's/^(\s*pinned_sink:\s*)(null|usb|hifiberry|headphones|hdmi)?\s*$/\1'"$PIN"'/' "$CONFIG" || true
  NOW_PINNED="$(as_dawn timeout 30 env DAWN_CONFIG="$CONFIG" "$PY" -I -m dawn_core.config.get audio.pinned_sink 2>/dev/null || true)"
  [ "$AUDIO" = auto ] && WANT_PINNED="" || WANT_PINNED="$AUDIO"
  if [ "$NOW_PINNED" != "$WANT_PINNED" ]; then
    warn "audio.pinned_sink in $CONFIG is '${NOW_PINNED:-null}', not '${WANT_PINNED:-null}' as --audio $AUDIO would have it: it names one output chosen in the web UI (or is written in a way this script does not edit), and it was left as it is" \
         "choose the output under Settings → Audio in the web UI, or set audio.pinned_sink: ${WANT_PINNED:-null} in $CONFIG"
  fi
fi
dawn_write "$AUDIO_FILE" "$AUDIO" || warn "the speaker output could not be remembered in $AUDIO_FILE: a later run without --audio takes the default (the Audio Amp SHIM)" "ls -l $AUDIO_FILE; then run this again"
if [ -f /etc/shairport-sync.conf ] && [ ! -f /etc/shairport-sync.conf.dawn-orig ]; then cp /etc/shairport-sync.conf /etc/shairport-sync.conf.dawn-orig; fi
# With the AirPlay name in it already, so that a run that changes nothing does not rewrite it: airplay.name, or
# general.name when that is not set, as dawn-core reads them. The name is handed over as an argument: text from the
# config file never becomes part of a sed program here. (shairport-sync is restarted with the other services at the end.)
put_gen 0644 /etc/shairport-sync.conf airplay_conf_with_name "$D/shairport-sync/shairport-sync.conf" "$CFG_AIRPLAY"
put 0644 "$D/dbus/dawn-shairport-sync.conf" /etc/dbus-1/system.d/dawn-shairport-sync.conf
put 0644 "$D/logrotate/dawn" /etc/logrotate.d/dawn
put 0644 "$D/polkit/50-dawn.rules" /etc/polkit-1/rules.d/50-dawn.rules
# the control page is advertised on the port dawn-core listens on (web.port)
put_gen 0644 /etc/avahi/services/dawn.service sed "s|<port>[0-9]*</port>|<port>$CFG_PORT</port>|" "$D/avahi/dawn.service"
put 0644 "$D/systemd/system.conf.d/dawn-watchdog.conf" /etc/systemd/system.conf.d/dawn-watchdog.conf
for b in dawn-face dawn-update dawn-airplay-name dawn-set-hostname dawn-usb-reset; do
  put 0755 "$D/bin/$b" "/usr/local/bin/$b"
done
# the update log: written by dawn-update.service (root), read by dawn-core for the UI
[ -f /var/log/dawn-update.log ] || install -m 0644 /dev/null /var/log/dawn-update.log
# sudoers: checked before it is put in place. A file sudo cannot parse there breaks sudo for every account.
if command -v visudo >/dev/null 2>&1; then
  visudo -cf "$D/sudoers/dawn" >/dev/null || die "deploy/sudoers/dawn does not pass visudo's check, so it was not installed; the rules in use are unchanged" "this is a fault in the repository, not on this machine: report it, or go back to the previous version (git -C $DAWN_DIR log --oneline -3)"
fi
put 0440 "$D/sudoers/dawn" /etc/sudoers.d/dawn
udevadm control --reload-rules && udevadm trigger || true

# chrony SHM units: gpsd creates 0 and 1; make sure unit 2 (dawn-timed) can be created unprivileged
put_gen 0644 /etc/sysctl.d/90-dawn.conf echo 'kernel.shmmax = 268435456'; sysctl -q --system || true

# dtparam=i2c_arm=on only enables the bus; the light sensor is read through /dev/i2c-1, which needs i2c-dev
put_gen 0644 /etc/modules-load.d/dawn-i2c.conf echo i2c-dev; modprobe i2c-dev 2>/dev/null || true

# ---------------------------------------------------------------------------
# systemd units (uid substituted)
# ---------------------------------------------------------------------------
step "systemd units" "systemctl refused a unit: its message is above; systemd-analyze verify /etc/systemd/system/dawn-core.service names the line."
for u in dawn-core dawn-dab dawn-timed dawn-face dawn-update; do
  put_gen 0644 "/etc/systemd/system/$u.service" sed "s|@UID@|$DAWN_UID|g; s|@DAWN_DIR@|$DAWN_DIR|g" "$D/systemd/$u.service"
done
put_gen 0644 /etc/systemd/system/shairport-sync.service.d/dawn.conf sed "s|@UID@|$DAWN_UID|g" "$D/systemd/shairport-sync.service.d/dawn.conf"
for u in chrony gpsd; do
  put 0644 "$D/systemd/$u.service.d/dawn.conf" "/etc/systemd/system/$u.service.d/dawn.conf"
done
# a journal that survives a reboot, small enough for the SD card
put 0644 "$D/journald/dawn.conf" /etc/systemd/journald.conf.d/dawn.conf
mkdir -p /var/log/journal && systemd-tmpfiles --create --prefix /var/log/journal 2>/dev/null || true
if changed_under /etc/systemd/journald.conf.d; then systemctl restart systemd-journald 2>/dev/null || true; fi
journalctl --flush 2>/dev/null || true  # into /var/log/journal now, not at the next boot
# cool mode: dawn-core may write the CPU frequency cap (group dawn)
put 0644 "$D/tmpfiles.d/dawn-cpufreq.conf" /etc/tmpfiles.d/dawn-cpufreq.conf
put 0644 "$D/tmpfiles.d/dawn-rtc.conf" /etc/tmpfiles.d/dawn-rtc.conf
systemd-tmpfiles --create /etc/tmpfiles.d/dawn-cpufreq.conf /etc/tmpfiles.d/dawn-rtc.conf 2>/dev/null || true
systemctl --global enable pipewire.socket pipewire-pulse.socket wireplumber.service >/dev/null 2>&1 \
  || warn "PipeWire could not be enabled for user sessions (systemctl --global enable pipewire.socket pipewire-pulse.socket wireplumber.service): there is no sound until it is" "run that command with sudo; its message says what is missing"
if [ "$SYSTEMD_UP" -eq 1 ]; then systemctl daemon-reload; fi
systemctl disable --now getty@tty1.service >/dev/null 2>&1 || true
unit_known() {  # by its file: systemctl cannot be asked where systemd is not running
  local d
  for d in /etc/systemd/system /run/systemd/system /usr/local/lib/systemd/system /usr/lib/systemd/system /lib/systemd/system; do
    [ -e "$d/$1.service" ] && return 0
  done
  return 1
}
for u in NetworkManager avahi-daemon bluetooth chrony gpsd; do
  if unit_known "$u"; then systemctl enable "$u" >/dev/null 2>&1 || warn "systemd could not enable $u" "sudo systemctl enable $u shows why"; fi
done
# Raspberry Pi OS ships with Bluetooth rfkill soft-blocked; systemd-rfkill keeps the unblock across reboots
rfkill unblock bluetooth 2>/dev/null || true
if command -v nqptp >/dev/null 2>&1; then systemctl enable nqptp >/dev/null 2>&1 || true; fi
if command -v shairport-sync >/dev/null 2>&1; then systemctl enable shairport-sync >/dev/null 2>&1 || true; fi
systemctl enable dawn-core dawn-dab dawn-timed >/dev/null
if [ "$PANEL" = none ]; then
  # no panel, no kiosk: cage has nothing to draw on and would only be started again every few seconds. dawn-core's
  # supervisor and dawn-update leave a dawn-face that is not enabled alone.
  systemctl disable dawn-face >/dev/null 2>&1 || true
  if [ "$SYSTEMD_UP" -eq 1 ]; then systemctl stop dawn-face >/dev/null 2>&1 || true; fi
  echo "no panel ($PANEL_WHY): the kiosk, dawn-face, is installed but not enabled; --display auto (or a panel's name) on a later run enables it"
else
  # reenable: moves an older install's graphical.target symlink to multi-user.target
  systemctl reenable dawn-face >/dev/null 2>&1 || warn "systemd could not enable dawn-face: the panel shows no clock after a reboot" "sudo systemctl reenable dawn-face shows why"
fi

# The dawn user's PipeWire and WirePlumber read their configuration when they start: only when this run changed it
# are they started again (a second or two without sound; dawn-core picks its output up again by itself)
if changed_under /etc/pipewire /etc/wireplumber && [ "$SYSTEMD_UP" -eq 1 ]; then
  RT="/run/user/$DAWN_UID"
  if [ -S "$RT/bus" ]; then
    echo "PipeWire's configuration changed: restarting it for the dawn user"
    as_dawn env XDG_RUNTIME_DIR="$RT" DBUS_SESSION_BUS_ADDRESS="unix:path=$RT/bus" systemctl --user try-restart pipewire.service pipewire-pulse.service wireplumber.service \
      || warn "the dawn user's PipeWire could not be restarted, so its new configuration (the equaliser chain, the Bluetooth rules) is not in use yet" "sudo reboot"
  else
    reboot_for "the dawn user's PipeWire was not running, so its new configuration is read at the next boot"
  fi
fi

echo "system files: ${#CHANGED[@]} written, $(( ${#MANAGED[@]} - ${#CHANGED[@]} )) already as they should be"
if [ "$NO_RESTART" -eq 0 ]; then
  systemctl restart chrony gpsd avahi-daemon >/dev/null 2>&1 || true
  systemctl restart dawn-core dawn-dab dawn-timed || true
  if [ "$PANEL" != none ]; then systemctl restart dawn-face >/dev/null 2>&1 || true; fi
  command -v shairport-sync >/dev/null 2>&1 && systemctl restart nqptp shairport-sync >/dev/null 2>&1 || true
else
  # dawn-update restarts dawn-timed and dawn-dab, then dawn-core (checking it is healthy), then the face; the
  # supporting daemons pick up their new config here (none of them carries the alarms)
  systemctl try-restart chrony gpsd avahi-daemon >/dev/null 2>&1 || true
  command -v shairport-sync >/dev/null 2>&1 && systemctl try-restart nqptp shairport-sync >/dev/null 2>&1 || true
fi

# hostname from config
if [ -n "$CFG_HOSTNAME" ] && [ "$CFG_HOSTNAME" != "$(hostname)" ]; then
  /usr/local/bin/dawn-set-hostname "$CFG_HOSTNAME" \
    || warn "the hostname could not be set to general.hostname from $CONFIG: this machine keeps the name '$(hostname)'" \
            "its message is above; 'sudo /usr/local/bin/dawn-set-hostname NAME' (with that name) sets it by hand"
fi
# Wi-Fi switched off by rfkill (no Wi-Fi country set is the usual reason on Raspberry Pi OS): the setup hotspot,
# which is how a Dawn without a network is reached, cannot start
if [ "$CFG_HOTSPOT" = true ] && command -v rfkill >/dev/null 2>&1 && LC_ALL=C rfkill list wifi 2>/dev/null | grep -q 'Soft blocked: yes'; then
  warn "Wi-Fi is switched off (rfkill), usually because no Wi-Fi country has been set: neither Wi-Fi nor the setup hotspot can start" \
       "sudo raspi-config nonint do_wifi_country AU   (your own country's two letters), or: sudo rfkill unblock wifi"
fi

# ---------------------------------------------------------------------------
# Optional read-only root
# ---------------------------------------------------------------------------
if [ "$READONLY" -eq 1 ]; then
  step "read-only root (overlayfs)" "raspi-config could not enable the overlay: its message is above."
  DATA_SRC="$(findmnt -n -o SOURCE --mountpoint "$DATA_MP" 2>/dev/null || true)"
  case "$DATA_SRC" in
    /dev/loop*|"") warn "--readonly was not applied: $DATA_MP is not on a partition of its own, so with a read-only root every alarm and setting would be lost at each reboot" \
                        "give Dawn's data a partition first: sudo $HERE/deploy/install.sh --update --data-device /dev/<partition> --readonly";;
    *) if command -v raspi-config >/dev/null 2>&1 && raspi-config nonint enable_overlayfs; then
         echo "overlayfs enabled (disable with 'sudo raspi-config nonint disable_overlayfs')"; reboot_for "the read-only root starts at the next boot"
       else
         warn "the read-only root could not be enabled (raspi-config is missing or refused)" "sudo raspi-config nonint enable_overlayfs shows why"
       fi;;
  esac
fi

# ---------------------------------------------------------------------------
# Did it come up?
# ---------------------------------------------------------------------------
# health <body> <version>: dawn-core's /api/health says its alarm engine is alive, and that it is this version
health() {
  python3 -c 'import json,sys
try:
    h = json.loads(sys.argv[1])
except ValueError:
    sys.exit(1)
sys.exit(0 if h.get("alarms_alive") is True and (not sys.argv[2] or h.get("version") == sys.argv[2]) else 1)' "$1" "$2"
}
# (what Dawn's units wrote, which run as the dawn user, with no terminal escapes: printable)
show_unit() { systemctl status "$1" --no-pager -l 2>&1 | head -n 12 | printable || true; journalctl -u "$1" -n "${2:-25}" --no-pager -o cat 2>&1 | printable | sed 's/^/    | /' || true; }
# check_unit <unit> <what does not work without it> <how to put it right>
check_unit() {
  local state
  unit_known "$1" || return 0
  state="$(systemctl is-active "$1" 2>/dev/null || true)"
  if [ "$state" = active ]; then printf '  %-18s running\n' "$1"; return 0; fi
  printf '  %-18s NOT RUNNING (%s)\n' "$1" "${state:-unknown}"
  show_unit "$1" 8
  warn "$1 is not running (${state:-unknown}): $2" "$3"
}
verify() {
  local url="http://127.0.0.1:$CFG_PORT/api/health" body="" ok=0 first="" db what
  step "checking that Dawn came up"
  echo "waiting up to $HEALTH_WAIT_S s for dawn-core $INSTALLED_VERSION to answer on $url"
  for _ in $(seq 1 "$HEALTH_WAIT_S"); do
    if body="$(curl -sf --max-time 3 "$url" 2>/dev/null)" && health "$body" "$INSTALLED_VERSION"; then ok=1; break; fi
    sleep 1
  done
  if [ "$ok" -eq 1 ]; then
    db="$(printf '%s' "$body" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("database") or "")' 2>/dev/null || true)"
    # what the dawn user's process says is printed only when it is one of the words it may say (no terminal escapes)
    case "$db" in ''|rw|ro|memory|away) ;; *) db=unknown;; esac
    if [ -z "$db" ] || [ "$db" = rw ]; then
      printf '  %-18s running, version %s, alarm engine alive\n' dawn-core "$INSTALLED_VERSION"
    else
      # said in so many words: "without its database as it should be" read as all being well (round V)
      case "$db" in
        away) what="but on a copy of its data in memory, not on its database";;
        ro) what="but on its database read-only: nothing can be saved";;
        memory) what="but with no database: no alarm is known";;
        *) what="but not on its database";;
      esac
      printf '  %-18s running, version %s, alarm engine alive, %s (%s)\n' dawn-core "$INSTALLED_VERSION" "$what" "$db"
      # (said already when Dawn's data is on a disk that is not mounted; but not that it runs with no alarm known, when the
      # copy said to be used was not: the sceptic, round U)
      if [ -n "$DATA_AWAY_SAID" ] && [ "$db" = memory ] && dawn_db_ok "$DATA_MP" && ! away_copy_too_large >/dev/null; then
        warn "dawn-core runs without its data: it could not use the copy of it on the SD card under $DATA_MP, said above to be run on: no alarm is known, and only the face rings, the next alarm it remembers, once" \
             "Settings → Diagnostics → System → Database says why, and what to do; journalctl -u dawn-core -n 50 too"
      elif [ -z "$DATA_AWAY_SAID" ]; then
        if [ "$db" = away ]; then db="it runs on a copy of the SD card's copy, as with Dawn's data disk away"
        elif [ "$db" = ro ]; then db="it could only be read: the alarms are read from it, and nothing can be saved"
        else db="it could not be read: no alarms are known, and the face rings the next one it remembers"; fi
        warn "dawn-core runs, but not on its database in $DATA_MP as it should: $db" \
             "Settings → Diagnostics → System → Database says why, and what to do; journalctl -u dawn-core -n 50 too"
      fi
    fi
  else
    printf '  %-18s NOT HEALTHY\n' dawn-core
    if [ -n "$body" ]; then echo "    it answers, but not as version $INSTALLED_VERSION with its alarm engine alive: $(printf '%s' "$body" | head -c 300 | LC_ALL=C tr -c '[:print:]' '?')"; fi
    show_unit dawn-core 40
    # (a disk at Dawn's data that was left as it is, not handed to the dawn user, is the likeliest cause of all;
    # DATA_OWNED is set, empty, only then)
    if [ -z "${DATA_OWNED-x}" ]; then first="first the warning that $DATA_MP is left as it is: dawn-core cannot keep its data on a disk that is not the $DAWN_USER user's. Otherwise "; fi
    fail_later "dawn-core did not come up healthy on $url within $HEALTH_WAIT_S s: no alarm will ring until it does (its state and last log lines are above)" \
               "${first}read those lines for the cause (a mistake in $CONFIG and a port already in use are the usual ones); then sudo systemctl restart dawn-core, and journalctl -u dawn-core -f to watch it"
  fi
  check_unit dawn-timed "the time from DAB radio does not reach chrony" "journalctl -u dawn-timed -n 30"
  check_unit dawn-dab "there is no DAB radio. That is as it should be while no RTL-SDR stick is plugged in, or if welle-cli did not build" "plug the stick in; otherwise journalctl -u dawn-dab -n 30"
  if [ "$PANEL" != none ]; then check_unit dawn-face "the panel shows no clock" "journalctl -u dawn-face -n 30 (after a first install a reboot is needed before the panel works)"; fi
  check_unit chrony "the clock is not kept right by NTP, GPS or DAB" "journalctl -u chrony -n 30"
  check_unit NetworkManager "Wi-Fi and the setup hotspot do not work" "journalctl -u NetworkManager -n 30"
  check_unit avahi-daemon "the clock is not found as $(hostname).local, and AirPlay does not see it" "journalctl -u avahi-daemon -n 30"
  check_unit bluetooth "Bluetooth does not work" "journalctl -u bluetooth -n 30"
  if command -v shairport-sync >/dev/null 2>&1; then
    check_unit nqptp "AirPlay 2 does not work" "journalctl -u nqptp -n 30"
    check_unit shairport-sync "AirPlay does not work" "journalctl -u shairport-sync -n 30"
  fi
}
if [ "$SYSTEMD_UP" -eq 0 ]; then
  echo
  echo "note: systemd is not running here (a chroot or a container): the units are enabled, nothing was started and nothing was checked"
elif [ "$NO_RESTART" -eq 0 ]; then
  verify
fi

if [ "$FIRST_INSTALL" -eq 1 ] && [ "$IS_PI" -eq 1 ]; then reboot_for "a first install needs one for the overlays, the dawn user's groups and the watchdog"; fi
[ "${#FAILURES[@]}" -eq 0 ] || exit 1
exit 0
