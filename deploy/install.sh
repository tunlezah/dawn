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
  DAWN_INSTALL_LOCK=held flock -n -o -E 75 "$LOCK_DIR/lock" "$BASH" "$SELF" "$@" || rc=$?
  if [ "$rc" -eq 75 ]; then
    echo "another Dawn install or update is running. Wait for it to finish (tail -f $LOG, or /var/log/dawn-update.log for an update from the web page), then run this again:" >&2
    echo "  sudo $SELF$ORIG_ARGS" >&2
    rc=1
  fi
  exit "$rc"
fi

# ---------------------------------------------------------------------------
# What a run reports: steps, warnings, failures, and how it ended
# ---------------------------------------------------------------------------
mkdir -p "$(dirname "$LOG")"
exec > >(tee -a "$LOG") 2>&1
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
  FATAL="the command \`$cmd\` ended with status $rc (deploy/install.sh line $line)"
  FATAL_FIX="$STEP_HINT"
  exit 1
}
write_manifest() {  # the lists dawn-update's rollback works from; an entry stays once it is there
  [ "${#MANAGED[@]}" -gt 0 ] || return 0
  { cat "$MANIFEST" 2>/dev/null; printf '%s\n' "${MANAGED[@]}"; } | while IFS= read -r p; do if managed_path_ok "$p"; then printf '%s\n' "$p"; fi; done \
    | sort -u >"$MANIFEST.new" && mv -f "$MANIFEST.new" "$MANIFEST"
  if [ "${#CREATED_NOW[@]}" -gt 0 ]; then printf '%s\n' "${CREATED_NOW[@]}" | sort -u >"$CREATED_LIST"; fi
}
finish() {
  local rc=$? i host
  trap - EXIT ERR INT TERM HUP
  set +e
  write_manifest
  [ -n "$TMP" ] && rm -rf "$TMP"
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
      echo "The rest was installed, but this was not and Dawn is not complete without it:"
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
trap finish EXIT
trap 'on_error "$?" "$LINENO" "$BASH_COMMAND"' ERR
trap 'FATAL="interrupted"; FATAL_FIX="nothing is left half-written: run it again when ready"; exit 130' INT TERM HUP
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

if [ "$HERE" != "$DAWN_DIR" ]; then
  mkdir -p "$DAWN_DIR"
  EXCL=(--exclude node_modules --exclude .venv --exclude var --exclude '__pycache__')
  # a source without .git (a copied folder) must not delete the git checkout already in $DAWN_DIR
  [ -d "$HERE/.git" ] || EXCL+=(--exclude .git)
  # ...and one without a built web UI (a fresh clone: web/dist is not in git) must not delete the one in use: were the
  # build then to fail, there would be no face at all
  [ -f "$HERE/web/dist/index.html" ] || EXCL+=(--exclude /web/dist --exclude /web/dist.old)
  rsync -a --delete "${EXCL[@]}" "$HERE"/ "$DAWN_DIR"/
fi
chown -R "$DAWN_USER:$DAWN_USER" "$DAWN_DIR"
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
mkdir -p "$DATA_MP" /etc/dawn
# nosuid,nodev: nothing on Dawn's data needs either, and the dawn user writes all of it
DATA_OPTS="defaults,noatime,nosuid,nodev,data=journal,nofail,x-systemd.device-timeout=30s"
STOPPED_FOR_DATA=0
blk() {  # blk <TYPE|PTTYPE|UUID> <device or image>: what blkid finds there ("" for nothing); status 1 when it cannot tell
  local out rc=0
  out="$(blkid -p -o value -s "$1" "$2" 2>/dev/null)" || rc=$?
  case "$rc" in 0|2) printf '%s' "$out";; *) return 1;; esac
}
# copy_data_onto <device or image> [<mount options>]: when the filesystem there is empty, what is in $DATA_MP now
# (alarms, settings, stations: on the SD card) is copied onto it. One that already holds files is used as it is.
copy_data_onto() {
  local dev="$1" stage n
  [ -n "$(ls -A "$DATA_MP" 2>/dev/null)" ] || return 0
  stage="$(mktemp -d /run/dawn-data.XXXXXX)"
  if ! mount -o "nosuid,nodev${2:+,$2}" "$dev" "$stage"; then rmdir "$stage"; die "the filesystem on $dev does not mount" "dmesg | tail shows why; sudo fsck $dev checks it"; fi
  n="$(find "$stage" -mindepth 1 -maxdepth 1 ! -name lost+found | wc -l)"
  if [ "$n" -eq 0 ]; then
    echo "copying Dawn's data (alarms, settings, stations) from the SD card onto $dev"
    if [ "$SYSTEMD_UP" -eq 1 ]; then systemctl stop dawn-core dawn-timed dawn-dab 2>/dev/null || true; STOPPED_FOR_DATA=1; fi
    # copied by the dawn user, whose files these are: root copying a tree the dawn user can change while it is being
    # copied could be led (a directory swapped for a link) into copying root's own files, which are then dawn's
    chown "$DAWN_USER:$DAWN_USER" "$stage"
    if ! as_dawn cp -a "$DATA_MP"/. "$stage"/; then umount "$stage"; rmdir "$stage"; die "copying $DATA_MP onto $dev failed (cp's message above names the file); $DATA_MP itself is as it was" "df -h shows whether $dev is large enough; a file in $DATA_MP that the $DAWN_USER user cannot read is the other cause (sudo chown -R $DAWN_USER: $DATA_MP)"; fi
    sync
    echo "the copy on the SD card stays where it was, under the mount: Dawn starts from it should $dev ever be missing at boot"
  else
    echo "note: $dev already holds files ($n entries) and is used as it is; what is in $DATA_MP on the SD card now is hidden under it, not copied"
  fi
  umount "$stage"; rmdir "$stage"
}
# mount_data <what /etc/fstab should name> <options>: the fstab line (one that is there is not rewritten) and the mount
mount_data() {
  local spec="$1" opts="$2" line
  line="$(fstab_line_for /etc/fstab "$DATA_MP")"
  if [ -z "$line" ]; then
    echo "$spec $DATA_MP ext4 $opts 0 2" >>/etc/fstab
  else
    case "$line" in
      *nofail*) ;;
      *) warn "the /etc/fstab line for $DATA_MP has no 'nofail': were that device missing or damaged at boot, the Pi would stop in emergency mode and no alarm would ring" \
              "replace that line in /etc/fstab with: $spec $DATA_MP ext4 $opts 0 2";;
    esac
  fi
  if [ "$SYSTEMD_UP" -eq 1 ]; then systemctl daemon-reload || true; fi
  # with nofail, mount says nothing and succeeds when the device is not there: the mount point itself is asked
  mount "$DATA_MP" || true
  mountpoint -q "$DATA_MP" || die "$DATA_MP does not mount with its line in /etc/fstab ($(fstab_line_for /etc/fstab "$DATA_MP"))" "dmesg | tail shows why; correct or remove that line in /etc/fstab and run this again"
}
data_device() {
  local real cur fstype pttype mounted children plan uuid line spec named
  [ -b "$DATA_DEVICE" ] || die "--data-device $DATA_DEVICE is not a block device" "lsblk -f lists the disks and partitions on this machine"
  real="$(readlink -f "$DATA_DEVICE")"
  cur="$(findmnt -n -o SOURCE --mountpoint "$DATA_MP" 2>/dev/null || true)"
  if [ -n "$cur" ]; then
    if [ "$(readlink -f "$cur")" = "$real" ]; then echo "$DATA_MP is already mounted from $DATA_DEVICE"; return 0; fi
    die "$DATA_MP is already mounted from $cur, not from $DATA_DEVICE" "to move Dawn's data to another device: stop Dawn (sudo systemctl stop dawn-core dawn-timed dawn-dab), sudo umount $DATA_MP, take its line out of /etc/fstab, and run this again"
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
    echo "$DATA_DEVICE holds an ext4 filesystem: it is used as it is and nothing on it is erased"
  fi
  if [ -n "$line" ]; then
    # a line from an earlier run is kept when it names this very filesystem; anything else is not this script's to edit
    spec="${line%%[[:space:]]*}"
    case "$spec" in /dev/*) named="$spec";; *=*) named="$(findfs "$spec" 2>/dev/null || true)";; *) named="";; esac
    if [ "$plan" != use ] || [ -z "$named" ] || [ "$(readlink -f "$named")" != "$real" ]; then
      die "/etc/fstab already has a line for $DATA_MP that is not this filesystem: $line" "take that line out of /etc/fstab (nothing is mounted there now) and run this again"
    fi
  fi
  if [ "$plan" = format ]; then
    if [ -n "$fstype" ]; then echo "formatting $DATA_DEVICE as ext4: the $fstype filesystem on it is erased, as --format-data-device says"
    else echo "formatting $DATA_DEVICE as ext4 (nothing was found on it)"; fi
    mkfs.ext4 -q -F -L dawn-data "$real" || die "mkfs.ext4 could not format $DATA_DEVICE" "its message is above; a device in use (swap, part of a RAID or LVM) cannot be formatted"
    uuid="$(blk UUID "$real")" || true
  fi
  [ -n "$uuid" ] || die "the filesystem on $DATA_DEVICE has no UUID to put in /etc/fstab" "sudo tune2fs -U random $DATA_DEVICE gives it one"
  copy_data_onto "$real"
  mount_data "UUID=$uuid" "$DATA_OPTS"
}
data_image() {
  local img=/var/dawn-data.img free line
  if mountpoint -q "$DATA_MP"; then echo "$DATA_MP is already a mount of its own ($(findmnt -n -o SOURCE --mountpoint "$DATA_MP")): left as it is"; return 0; fi
  line="$(fstab_line_for /etc/fstab "$DATA_MP")"
  if [ -n "$line" ] && [ "${line%%[[:space:]]*}" != "$img" ]; then
    die "/etc/fstab already has a line for $DATA_MP that is not the image $img: $line" "take that line out of /etc/fstab (nothing is mounted there now) and run this again"
  fi
  if [ -f "$img" ] && [ "$(blk TYPE "$img" || true)" != ext4 ]; then
    die "$img is there but holds no ext4 filesystem (a run that was cut short while making it?)" "it holds no data: sudo rm $img, and run this again"
  fi
  if [ ! -f "$img" ]; then
    free="$(df --output=avail -m /var | tail -n 1 | tr -d ' ')"
    [ "$free" -gt $((DATA_IMAGE_MB + 200)) ] || die "there are $free MB free in /var, not enough for a $DATA_IMAGE_MB MB image" "ask for a smaller one or free some space (df -h /var)"
    rm -f "$img.new"
    fallocate -l "${DATA_IMAGE_MB}M" "$img.new"
    mkfs.ext4 -q -F -L dawn-data "$img.new"
    mv "$img.new" "$img"  # there under its name only once it is a filesystem
  fi
  copy_data_onto "$img" loop
  mount_data "$img" "loop,$DATA_OPTS"
}
if [ -n "$DATA_DEVICE" ]; then data_device
elif [ "$DATA_IMAGE_MB" -gt 0 ]; then data_image
elif [ -n "$(fstab_line_for /etc/fstab "$DATA_MP")" ] && ! mountpoint -q "$DATA_MP"; then
  # set up by an earlier run and not mounted now: Dawn would be running on the older copy underneath
  # (with nofail, mount succeeds without a word when the device is not there: the mount point itself is asked)
  mount "$DATA_MP" 2>/dev/null || true
  if mountpoint -q "$DATA_MP"; then
    echo "$DATA_MP was not mounted, although /etc/fstab mounts it: mounted now"
  else
    warn "/etc/fstab mounts Dawn's data at $DATA_MP (from $(fstab_line_for /etc/fstab "$DATA_MP" | awk '{print $1}')), but it is not mounted and does not mount: Dawn is running on the copy on the SD card, which is as old as the day the data was moved there" \
      "see that the device is connected (lsblk -f) and sound (sudo fsck <device>), then: sudo mount $DATA_MP && sudo systemctl restart dawn-core"
  fi
fi
if [ "$STOPPED_FOR_DATA" -eq 1 ] && [ "$NO_RESTART" -eq 1 ]; then systemctl start dawn-timed dawn-dab dawn-core 2>/dev/null || true; fi
# (chown -R changes links themselves, never what they point to)
chown -R "$DAWN_USER:$DAWN_USER" "$DATA_MP" /etc/dawn
as_dawn mkdir -p "$DATA_MP/media" "$DATA_MP/logos"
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
WEB_FIX="build it on another computer and send it over (make deploy HOST=<this Pi>), or put right what the build complained about above (no network for npm: ping -c1 registry.npmjs.org; killed for lack of memory on a small board: dmesg | grep -i 'out of memory') and run this again"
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
  if [ "$NO_WEB" -eq 1 ]; then WEB_FIX="run this again without --no-web to build it here (needs nodejs and npm), or build it on another computer and send it over (make deploy HOST=<this Pi>)"
  elif ! command -v npm >/dev/null 2>&1; then WEB_FIX="install nodejs and npm (sudo apt-get install nodejs npm) and run this again, or build it on another computer and send it over (make deploy HOST=<this Pi>)"; fi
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
# (dawn-airplay-name writes the configured name into it just below)
put 0644 "$D/shairport-sync/shairport-sync.conf" /etc/shairport-sync.conf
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
# The AirPlay name is airplay.name, or general.name when that is not set, as dawn-core reads them. It is handed to
# dawn-airplay-name as an argument: text from the config file never becomes part of a sed program here.
# the name only: shairport-sync is restarted with the other services at the end, as it always was
DAWN_AIRPLAY_NO_RESTART=1 /usr/local/bin/dawn-airplay-name "$CFG_AIRPLAY" >/dev/null 2>&1 \
  || warn "the AirPlay name could not be written to /etc/shairport-sync.conf: AirPlay keeps the name it had" \
          "the name is airplay.name, else general.name, in $CONFIG; 'sudo bash -x /usr/local/bin/dawn-airplay-name NAME' (with that name) shows the step that fails"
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
show_unit() { systemctl status "$1" --no-pager -l 2>&1 | head -n 12 || true; journalctl -u "$1" -n "${2:-25}" --no-pager -o cat 2>&1 | sed 's/^/    | /' || true; }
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
  local url="http://127.0.0.1:$CFG_PORT/api/health" body="" ok=0
  step "checking that Dawn came up"
  echo "waiting up to $HEALTH_WAIT_S s for dawn-core $INSTALLED_VERSION to answer on $url"
  for _ in $(seq 1 "$HEALTH_WAIT_S"); do
    if body="$(curl -sf --max-time 3 "$url" 2>/dev/null)" && health "$body" "$INSTALLED_VERSION"; then ok=1; break; fi
    sleep 1
  done
  if [ "$ok" -eq 1 ]; then
    printf '  %-18s running, version %s, alarm engine alive\n' dawn-core "$INSTALLED_VERSION"
  else
    printf '  %-18s NOT HEALTHY\n' dawn-core
    if [ -n "$body" ]; then echo "    it answers, but not as version $INSTALLED_VERSION with its alarm engine alive: $(printf '%s' "$body" | head -c 300)"; fi
    show_unit dawn-core 40
    fail_later "dawn-core did not come up healthy on $url within $HEALTH_WAIT_S s: no alarm will ring until it does (its state and last log lines are above)" \
               "read those lines for the cause (a mistake in $CONFIG and a port already in use are the usual ones); then sudo systemctl restart dawn-core, and journalctl -u dawn-core -f to watch it"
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
