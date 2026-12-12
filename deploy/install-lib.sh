# shellcheck shell=bash
# Helpers for deploy/install.sh (and deploy/build-web.sh) that decide or compute something and change nothing on the
# machine: each takes what it needs as arguments or on stdin and prints its answer, so core/tests/test_installer.py
# can run them one at a time on any Linux box. This file is sourced; nothing in it runs on its own.

# ---------------------------------------------------------------------------
# Flags and plain values
# ---------------------------------------------------------------------------
# norm_audio <value>: the speaker output as install.sh names it; status 1 when it is not one
norm_audio() {
  case "$1" in
    shim|amp-shim|hifiberry) echo hifiberry;;
    jack|headphones) echo headphones;;
    usb|hdmi|auto) echo "$1";;
    *) return 1;;
  esac
}
valid_panel() { case "$1" in auto|waveshare_dsi|hyperpixel4|hdmi|none) return 0;; *) return 1;; esac; }
# is_uint <value>: digits only
is_uint() { case "$1" in ''|*[!0-9]*) return 1;; *) return 0;; esac; }
# valid_port <value>: 1..65535 (10#: a leading zero is not octal)
valid_port() { is_uint "$1" && [ "${#1}" -le 5 ] && [ "$((10#$1))" -ge 1 ] && [ "$((10#$1))" -le 65535 ]; }
# version_ge <a> <b>: a >= b for dotted numbers ("4.6.1" >= "4.6")
version_ge() { [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | head -n 1)" = "$2" ]; }
# touch_matrix <rotation>: the libinput calibration matrix that turns touch with the picture ("" for 0)
touch_matrix() {
  case "$1" in
    90)  echo "0 -1 1 1 0 0";;
    180) echo "-1 0 1 0 -1 1";;
    270) echo "0 1 0 -1 0 1";;
  esac
}

# ---------------------------------------------------------------------------
# apt
# ---------------------------------------------------------------------------
# apt_installable: `LC_ALL=C apt-cache policy <names...>` on stdin; prints the names apt has a version to install for.
# A name apt has never heard of is not in that output at all, and one it knows only as a virtual package or from a
# release that is not in sources.list has "Candidate: (none)".
apt_installable() {
  awk '/^[^ \t].*:$/ { name = substr($0, 1, length($0) - 1) }
       /^[ \t]+Candidate:/ { if ($2 != "(none)" && name != "") print name; name = "" }'
}
# pkg_note <package>: what does not work without it. CORE: Dawn cannot run, the install stops. Nothing printed: it
# is only there on some releases and nothing is lost where it is not.
pkg_note() {
  case "$1" in
    sudo|git|curl|rsync|python3|python3-venv|python3-dev|python3-pip) echo CORE;;
    mpv|pipewire|pipewire-pulse|pipewire-audio|wireplumber|alsa-utils|chrony) echo CORE;;
    # systemd.pc moved here in Trixie (shairport-sync's and nqptp's configure ask it where units go); in Bookworm it
    # is in the systemd package itself and this one does not exist
    systemd-dev) ;;
    python3-libgpiod|python3-lgpio|liblgpio-dev|python3-gpiozero) echo "GPIO (the buttons, the encoder, the GPIO buzzer) may not work";;
    build-essential|cmake|pkg-config|autoconf|automake|libtool|xxd|lib*-dev|uuid-dev|libplist-utils)
      echo "the builds of the DAB decoder (welle-cli) and AirPlay (shairport-sync) need it and may fail";;
    libspa-0.2-bluetooth|bluez) echo "Bluetooth (playing from a phone) will not work";;
    gpsd|gpsd-clients) echo "a GPS receiver cannot be used as a time source";;
    avahi-daemon) echo "the clock is not found as <hostname>.local and AirPlay does not see it";;
    network-manager|wpasupplicant|iw) echo "Wi-Fi cannot be set up from the web page";;
    dnsmasq-base) echo "the setup hotspot cannot start (NetworkManager shares its connection through dnsmasq)";;
    rfkill) echo "Bluetooth and Wi-Fi cannot be switched on when Raspberry Pi OS ships them blocked";;
    polkitd) echo "the web page cannot change Wi-Fi, Bluetooth or the hostname (Dawn's polkit rule is not read)";;
    i2c-tools) echo "a DS3231 real-time clock is not looked for";;
    cage|chromium|chromium-browser|fonts-dejavu-core) echo "the clock face cannot be shown on the panel";;
    logrotate) echo "/var/log/dawn-install.log and dawn-update.log grow without limit";;
    python3-systemd) echo "log lines reach the journal without their level";;
    nodejs|npm) echo "the web UI cannot be built on this machine (ship it built: 'make deploy' from a laptop)";;
    *) echo "something Dawn uses is missing";;
  esac
}

# ---------------------------------------------------------------------------
# The data partition
# ---------------------------------------------------------------------------
# data_device_plan <fstype> <partition table type> <mounted at> <partitions on it> <format allowed 0|1>
#   use      it holds an ext4 filesystem: mounted as it is, nothing on it is touched
#   format   nothing recognisable is on it, or --format-data-device said so: mkfs.ext4 (everything on it is lost)
#   refuse: <why>   (status 1) nothing is done to it
data_device_plan() {
  local fstype="$1" pttype="$2" mounted="$3" children="$4" allow="$5"
  if [ -n "$mounted" ]; then echo "refuse: it is in use, mounted at $mounted"; return 1; fi
  if [ -n "$pttype" ] || [ "${children:-0}" -gt 0 ]; then
    echo "refuse: it is a whole disk with partitions on it; name the one partition Dawn's data should go on (lsblk shows them)"; return 1
  fi
  case "$fstype" in
    ext4) echo use;;
    "") echo format;;
    *) if [ "$allow" = 1 ]; then echo format; else
         echo "refuse: it holds a $fstype filesystem, which formatting would destroy. If that is what you want, add --format-data-device"; return 1
       fi;;
  esac
}
# valid_git_ref <ref>: a tag, branch or commit name that git can only read as one (RTLSDR_REF and the others reach
# git as root; one that started with "-" would be an option)
valid_git_ref() {
  case "$1" in *..*|*//*|*/|*.lock) return 1;; esac
  [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$ ]]
}
# fstab_line_for <fstab> <mount point>: the line that mounts there, comments left out ("" when none)
fstab_line_for() { awk -v mp="$2" '$1 !~ /^#/ && $2 == mp { print; exit }' "$1" 2>/dev/null || true; }

# ---------------------------------------------------------------------------
# Boot configuration
# ---------------------------------------------------------------------------
# bootcfg_with_block <config.txt>: the file with Dawn's marked block replaced by the lines in $BOOT_BLOCK, at the end,
# after exactly one blank line. An earlier block goes, and so do the blank lines before it (earlier versions added one
# more on every run). Start marker without an end marker: only the marker goes, the lines after it are not Dawn's to
# drop. The same input always gives the same output, so a file that needs no change can be left unwritten.
bootcfg_with_block() {
  awk '
    /^# >>> dawn >>>/ { for (i = 1; i <= h; i++) lines[++n] = held[i]; h = 0; skip = 1; next }
    /^# <<< dawn <<</ { h = 0; skip = 0; next }
    skip { held[++h] = $0; next }
    { lines[++n] = $0 }
    END {
      for (i = 1; i <= h; i++) lines[++n] = held[i]
      while (n > 0 && lines[n] ~ /^[ \t\r]*$/) n--
      for (i = 1; i <= n; i++) print lines[i]
      if (n > 0) print ""
      print "# >>> dawn >>>  (managed by deploy/install.sh; edit /etc/dawn/config.yaml instead)"
      print ENVIRON["BOOT_BLOCK"]
      print "# <<< dawn <<<"
    }' "$1"
}
# bootcfg_block <config.txt>: the lines of the block that is there now
bootcfg_block() { sed -n '/^# >>> dawn >>>/,/^# <<< dawn <<</{/^# >>> dawn >>>/d;/^# <<< dawn <<</d;p}' "$1" 2>/dev/null || true; }
# cmdline_with_video <cmdline.txt> <connector or ""> <rotation>: the kernel command line with Dawn's video= argument
# for the DSI or DPI panel put on its first line (a connector and a rotation of 90, 180 or 270) or taken out
cmdline_with_video() {
  local conn="$2" rot="$3"
  case "$conn" in DSI-1|DPI-1) ;; *) conn="";; esac
  case "$rot" in 90|180|270) ;; *) rot=0;; esac
  if [ -n "$conn" ] && [ "$rot" != 0 ]; then
    sed -E -e 's/ ?video=(DSI|DPI)-1:[^ ]*//g' -e "1s/[[:space:]]*\$/ video=$conn:800x480M@60,rotate=$rot/" "$1"
  else
    sed -E 's/ ?video=(DSI|DPI)-1:[^ ]*//g' "$1"
  fi
}

# ---------------------------------------------------------------------------
# chrony
# ---------------------------------------------------------------------------
# chrony_gps_offset <chrony.conf>: the `offset` on its `refclock SHM 0` line when that is a plain number, else nothing.
# It is a calibration measured on this receiver (Diagnostics -> Time shows the figure), not something to reset.
chrony_gps_offset() {
  [ -r "$1" ] || return 0
  awk '$1 == "refclock" && $2 == "SHM" && $3 ~ /^0(:|$)/ { for (i = 4; i < NF; i++) if ($i == "offset") { print $(i + 1); exit } }' "$1" \
    | grep -E '^-?[0-9]{1,3}(\.[0-9]{1,9})?$' || true
}
# chrony_leap_directive <zoneinfo dir> <chrony version>: how this system can tell chrony about leap seconds.
# `leapsectz right/UTC` needs the right/ time zones (Bookworm's tzdata; in Trixie they are in tzdata-legacy, which is
# not installed by default, and chrony then logs a warning at every start); `leapseclist` needs chrony 4.6.
chrony_leap_directive() {
  if [ -e "$1/right/UTC" ]; then echo "leapsectz right/UTC"
  elif [ -r "$1/leap-seconds.list" ] && version_ge "${2:-0}" 4.6; then echo "leapseclist $1/leap-seconds.list"
  fi
}
# chrony_render <template> <gps offset or ""> <leap directive or "">: the chrony.conf to install
chrony_render() {
  awk -v off="$2" -v leap="$3" '
    $1 == "refclock" && $2 == "SHM" && $3 ~ /^0(:|$)/ && off != "" { for (i = 4; i < NF; i++) if ($i == "offset") $(i + 1) = off; print; next }
    $0 == "@LEAP@" { if (leap != "") print leap; else print "# (nothing on this system to read leap seconds from)"; next }
    { print }' "$1"
}

# ---------------------------------------------------------------------------
# Web UI
# ---------------------------------------------------------------------------
# web_deps_hash <web dir>: a hash of the dependencies the bundle is built from: package.json and package-lock.json
# without Dawn's own version number, which every release changes (in the lock file that is its first two "version"
# lines: the top level and the root package)
web_deps_hash() {
  { sed -E 's/^(  "version": ")[0-9]+\.[0-9]+\.[0-9]+"/\1-"/' "$1/package.json"
    awk 'n < 2 && /^ +"version": "[0-9.]+",?$/ { sub(/"[0-9.]+"/, "\"-\""); n++ } { print }' "$1/package-lock.json"
  } 2>/dev/null | sha256sum | cut -d' ' -f1
}
# web_stale <web dir>: status 0 when the bundle in dist/ has to be built: it is missing or incomplete, something it is
# built from is newer, or its dependencies are not the ones it records (dist/.dawn-deps, written by build-web.sh; a
# bundle built somewhere else has none and is not judged on that).
web_stale() {
  local web="$1" inputs=() p
  [ -f "$web/dist/index.html" ] && [ -f "$web/dist/face/index.html" ] || return 0
  for p in src face public index.html vite.config.ts tsconfig.json; do [ -e "$web/$p" ] && inputs+=("$web/$p"); done
  if [ "${#inputs[@]}" -gt 0 ] && [ -n "$(find "${inputs[@]}" -newer "$web/dist/index.html" -print -quit 2>/dev/null)" ]; then return 0; fi
  if [ -f "$web/dist/.dawn-deps" ] && [ "$(cat "$web/dist/.dawn-deps" 2>/dev/null)" != "$(web_deps_hash "$web")" ]; then return 0; fi
  return 1
}

# ---------------------------------------------------------------------------
# Files Dawn installs
# ---------------------------------------------------------------------------
# managed_path_ok <path>: a path the installer may write as root, record, and the updater may put back or remove as
# root on a rollback: an absolute one written the one plain way (no "..", ".", "//", trailing "/" or control
# characters: the deny list below compares text), outside everything the dawn user can write to and the kernel's own
# trees. /var/run is /run. deploy/bin/dawn-update has the same rule (path_ok): the tests hold them to each other.
managed_path_ok() {
  case "$1" in
    /*) ;;
    *) return 1;;
  esac
  case "$1" in
    *..*|*//*|*/./*|*/.|*/|*[[:cntrl:]]*) return 1;;
    /etc/dawn|/etc/dawn/*|/var/lib/dawn|/var/lib/dawn/*|/opt/dawn|/opt/dawn/*|/var/cache/dawn|/var/cache/dawn/*) return 1;;
    /home|/home/*|/root|/root/*|/tmp|/tmp/*|/var/tmp|/var/tmp/*|/run|/run/*|/var/run|/var/run/*) return 1;;
    /dev|/dev/*|/proc|/proc/*|/sys|/sys/*) return 1;;
  esac
  return 0
}
