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
    nodejs|npm) echo "the web UI cannot be built on this machine (one built on another computer can be put in place: the web UI step says how)";;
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
# A mount point as /etc/fstab's second field names it, compared as systemd's fstab generator reads it: repeated
# slashes, a "." between two, and a slash at the end do not count (/var/lib//./dawn/ is /var/lib/dawn: it mounts
# var-lib-dawn.mount). dawn-core reads the line so too (core/dawn_core/system/datadir.py), and the two must agree on
# whether there is one. Not read: "..", which systemd resolves on the disk, and octal escapes (\040 for a space), as
# /var/lib/dawn has nothing to escape.
FSTAB_PLACE='function place(p) { gsub(/\/+/, "/", p); while (sub(/\/\.\//, "/", p)) { } if (p ~ /\/\.$/) p = substr(p, 1, length(p) - 2); if (p == "") p = "/"; while (length(p) > 1 && substr(p, length(p)) == "/") p = substr(p, 1, length(p) - 1); return p }'
# fstab_line_for <fstab> <mount point>: the line that mounts there, comments left out ("" when none)
fstab_line_for() { MP="$2" awk "$FSTAB_PLACE"' $1 !~ /^#/ && place($2) == place(ENVIRON["MP"]) { print; exit }' "$1" 2>/dev/null || true; }
# fstab_with_line_for <fstab> <mount point> <line>: the file with its (first) line for that mount point replaced by the
# line given, or with that line added at the end when there is none; every other line, comments too, as it was
fstab_with_line_for() {
  MP="$2" NEW="$3" awk "$FSTAB_PLACE"'
    !done && $1 !~ /^#/ && place($2) == place(ENVIRON["MP"]) { print ENVIRON["NEW"]; done = 1; next }
    { print }
    END { if (!done) print ENVIRON["NEW"] }
  ' "$1"
}
# fstab_opts_missing <fstab line>: which of nofail, nosuid and nodev its options (the fourth field) lack, on one line
fstab_opts_missing() {
  local opts o missing=""
  opts=",$(printf '%s\n' "$1" | awk '{ print $4 }'),"
  for o in nofail nosuid nodev; do
    case "$opts" in *",$o,"*) ;; *) missing="$missing $o";; esac
  done
  printf '%s\n' "${missing# }"
}
# airplay_conf_with_name <shairport-sync.conf> <name>: that file with the AirPlay name in it, as deploy/bin/dawn-airplay-name
# writes it there: the same cleaning and quoting, byte by byte (a test holds the two to the same answer for every
# name). The name comes from the config file, which the dawn user writes, and install.sh runs as root: nothing in it
# may become sed program text or end the quoted string (dawn-airplay-name says how each step sees to that).
airplay_conf_with_name() (
  export LC_ALL=C
  name="$(printf '%s' "$2" | tr -d '"\\' | tr -d '\000-\037\177')"
  [ -n "$name" ] || name=Dawn
  esc="$(printf '%s' "$name" | sed -e 's/[|&\\]/\\&/g')"
  sed -E "s|^(\s*name\s*=\s*)\"[^\"]*\"|\1\"${esc}\"|" "$1"
)
# What is at the top of Dawn's data directory (/var/lib/dawn), file by file and directory by directory: dawn-core's
# database and what SQLite keeps beside it, the files dawn-core, dawn-timed, dawn-update and the installer keep there
# (and kept there before 0.9: heat-restart.json, apt-pkgs.sha256), the temporary file of dawn-update's result
# (mkstemp: 8 characters), the two marks of a copy; the media, the station logos, dawn-core's run directory and a
# filesystem's lost+found. A test holds these lists to every name the code makes there.
DAWNS_DATA_FILES=(dawn.db dawn.db-wal dawn.db-shm dawn.db-journal weather.json update.env update-result.json '.update-result.????????'
  dab.env heat-poweroff.json heat-restart.json gps-timepulse.json gps-timepulse.tmp sdr-lib-warning apt-pkgs.sha256
  .dawn-copy-unfinished .dawn-copy-complete .dawn-moved-off)
DAWNS_DATA_DIRS=(media logos run lost+found)
# DAWNS_DATA_FIND: the find(1) test for one of those, each of its own type (a link is neither)
DAWNS_DATA_FIND=('(' -false)
for _n in "${DAWNS_DATA_FILES[@]}"; do DAWNS_DATA_FIND+=(-o '(' -type f -name "$_n" ')'); done
for _n in "${DAWNS_DATA_DIRS[@]}"; do DAWNS_DATA_FIND+=(-o '(' -type d -name "$_n" ')'); done
DAWNS_DATA_FIND+=(')'); unset _n
# top_names <directory> [<find tests>...]: what at its top passes the tests, at most five, each on a line of its own
# (control characters, a newline too, shown as ?: a name of nothing but newlines or spaces is still a line that is not
# empty). A top that cannot be read is said to be, so it is never taken for one that holds nothing.
top_names() {
  local dir="$1" out; shift
  out="$(set -o pipefail; find "$dir" -mindepth 1 -maxdepth 1 "$@" -printf '%f\0' 2>/dev/null \
         | LC_ALL=C tr -c '[:print:]\000' '?' | tr '\000' '\n')" || { echo "(what is there cannot be read)"; return 0; }
  [ -z "$out" ] || printf '%s\n' "$out" | awk 'NR <= 5'
}
# printable: what a process of the dawn user's wrote (a unit's journal and status), or a disk's label, as it is shown to
# root, so that no terminal escape reaches root's terminal or a log (journalctl -o cat prints them as they are). In a
# UTF-8 locale, it is decoded strictly (what is not UTF-8, as iconv -c let through bytes above U+10FFFF and 5- and
# 6-byte forms: security review, round Q), and controls (C0 but tab and newline, DEL, C1), format characters (bidi
# overrides, zero widths), line and paragraph separators, unassigned and private code points are "?"; UTF-8 text
# stays (systemctl's ● and tree lines). Otherwise ASCII only: in an 8-bit charset, a UTF-8 byte can be a C1 control.
printable() {
  if [ "$(locale charmap 2>/dev/null)" = UTF-8 ] && command -v python3 >/dev/null 2>&1; then
    python3 -I -c '
import sys, unicodedata
bad = {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}
for line in sys.stdin.buffer:
    text = line.decode("utf-8", "replace")
    sys.stdout.buffer.write("".join(c if c in "\t\n" or (c != "�" and unicodedata.category(c) not in bad) else "?" for c in text).encode())
' 2>/dev/null || true
  else
    LC_ALL=C tr -c '[:print:]\t\n' '?'
  fi
}
# dawns_data_strangers <directory>: what at its top is none of Dawn's (top_names)
dawns_data_strangers() { top_names "$1" ! "${DAWNS_DATA_FIND[@]}"; }
# dawn_db_ok <directory>: status 0 when its dawn.db is a database, as far as can be told without opening it as one: a
# plain file, not empty, that starts as an SQLite database does. It is read without following a link, and without
# waiting on a pipe: the directory may be one the dawn user can change meanwhile.
dawn_db_ok() {
  local db="$1/dawn.db"
  [ -f "$db" ] && [ ! -L "$db" ] && [ -s "$db" ] || return 1
  [ "$(timeout 5 dd if="$db" iflag=nofollow,nonblock bs=15 count=1 status=none 2>/dev/null | tr -d '\000')" = "SQLite format 3" ]
}
# holds_dawns_data <directory>: status 0 when what is at its top is Dawn's data and nothing else: Dawn's database
# (dawn_db_ok), and beside it nothing but what Dawn keeps there. Without a dawn.db no filesystem is Dawn's data, whatever
# else it holds (a folder called media is not proof of anything); with anything beside it that is not Dawn's, it is
# somebody's (mounted at /var/lib/dawn, all of it would become the dawn user's).
holds_dawns_data() { dawn_db_ok "$1" && [ -z "$(dawns_data_strangers "$1")" ]; }
# not_dawns_data <directory>: why what is at its top is not Dawn's data, in a few words; nothing when it is
# (holds_dawns_data)
not_dawns_data() {
  local what
  what="$(dawns_data_strangers "$1" | paste -sd , - | sed 's/,/, /g')"
  if [ -n "$what" ]; then echo "files that are not Dawn's data ($what)"
  elif [ -e "$1/dawn.db" ] || [ -L "$1/dawn.db" ]; then dawn_db_ok "$1" || echo "a dawn.db that is not Dawn's database (not an SQLite file, or a link)"
  else echo "no dawn.db, Dawn's database"; fi
}
# data_is_empty <directory>: status 0 when nothing is at its top but a filesystem's lost+found, the marks of a copy
# and directories with nothing in them: a filesystem Dawn's data can be copied onto
data_is_empty() { [ -z "$(top_names "$1" ! -name lost+found ! -name .dawn-copy-unfinished ! -name .dawn-copy-complete ! '(' -type d -empty ')')" ]; }
# data_kind <path>: "disk" for a block device, "image" for a plain file (mounted through a loop device), else nothing
data_kind() { if [ -b "$1" ]; then echo disk; elif [ -f "$1" ]; then echo image; fi; }
# new_uuid_cmd <device>: the commands that give the ext4 filesystem on <device>, not mounted, a UUID of its own.
# tune2fs wants it checked first. e2fsck -p mends what it safely can and says so by its status (1, or 2), which is no
# reason to stop; at what needs a person it stops with 4 or more, and tune2fs does not run.
new_uuid_cmd() {
  echo "sudo e2fsck -f -p $1; [ \$? -lt 4 ] && sudo tune2fs -U random $1 (should e2fsck say RUN fsck MANUALLY, sudo e2fsck -f $1 asks what to mend; then the same again)"
}
src_name() {  # src_name <what findmnt names>: a loop device by the image behind it
  case "$1" in /dev/loop*) losetup -n -O BACK-FILE "$1" 2>/dev/null | head -n 1 | grep . || echo "$1";; *) echo "$1";; esac
}
# mounted_from <device or image>: status 0 when what is mounted at $DATA_MP is <device> itself (links resolved), or a
# loop device with <image> behind it (as bring_up_fstab_data compares)
mounted_from() {
  local src
  src="$(findmnt -n -o SOURCE --mountpoint "$DATA_MP" 2>/dev/null)" && [ -n "$src" ] || return 1
  [ "$(readlink -f -- "$src")" = "$(readlink -f -- "$1")" ] || [ "$(readlink -f -- "$(src_name "$src")")" = "$(readlink -f -- "$1")" ]
}
# held_mounted_from <device or image>: mounted_from, for a step that no Ctrl-C may cut off (hold_signals in install.sh):
# all of it in a shell of its own with SIGINT and SIGTERM ignored, and none of it in a command substitution of the
# caller's, which a Ctrl-C would end, making the mount look wrong, to be taken off again. Not so: status 1.
held_mounted_from() {
  env --ignore-signal=INT,TERM DATA_MP="$DATA_MP" bash -c "$MOUNTED_FROM_SH"$'\n''mounted_from "$1"' held_mounted_from "$1"
}
MOUNTED_FROM_SH="$(declare -f src_name mounted_from)"
# moved_off_note: the note the first move of Dawn's data off the SD card leaves in $DATA_MP there ($MOVED_OFF): a plain
# file of the dawn user's, not a link
moved_off_note() { [ -f "$DATA_MP/$MOVED_OFF" ] && [ ! -L "$DATA_MP/$MOVED_OFF" ]; }
# away_copy_too_large: status 0, and why, when the SD card's copy under $DATA_MP is more than dawn-core copies into
# memory while Dawn's data disk is away, so it runs with no alarm known then (the sceptic, round U: said to ring the
# copy's alarms, it rang none). The rule is db/engine.py's: the copy and what it may grow by (1 MiB at least) take no
# more than three eighths of what is free in /run, less 256 KiB for its journal's own (a journal as large again:
# security review, rounds V and W); the copy 128 MiB at most. What dawn-core's own copy takes there now ($AWAY_DIR) counts as free: it is made
# afresh at a boot, into what is free then, and kept until then (the sceptic, round V: every run while dawn-core ran
# on its copy called that copy too large, as it took a third of /run).
AWAY_DIR=/run/dawn/away
away_copy_too_large() {
  local size=0 f free held most
  for f in "$DATA_MP/dawn.db" "$DATA_MP/dawn.db-wal"; do
    if [ -f "$f" ] && [ ! -L "$f" ]; then size=$((size + $(stat -c %s -- "$f" 2>/dev/null || echo 0))); fi
  done
  free="$(df -B1 --output=avail /run 2>/dev/null | tail -n 1 | tr -dc 0-9)"
  [ -n "$free" ] || return 1
  # (its files alone, each with no other name: a file linked many times there was counted as often; security review,
  # round W)
  held="$(find "$AWAY_DIR" -maxdepth 1 -type f -name 'dawn.db*' -links 1 -printf '%b\n' 2>/dev/null | awk '{ n += $1 } END { printf "%d", n * 512 }')" || held=0
  free=$((free + ${held:-0}))
  most=$((free * 3 / 8 - 262144 - 1048576)); if [ "$most" -gt $((128 * 1048576)) ]; then most=$((128 * 1048576)); fi
  if [ "$most" -lt 0 ]; then most=0; fi
  [ "$size" -gt "$most" ] || return 1
  echo "the copy on the SD card under $DATA_MP is $(mib "$size") MiB, more than is copied into memory: $(mib "$most") MiB at most here, as the copy, what it may grow by and its journal take no more than three quarters of what is free in /run"
}
# stable_name <device>: a name of <device> that stays its own across a reboot (a link to it in $DISK_BY/by-id, or in
# $DISK_BY/by-path), or nothing: a kernel name (/dev/sdb1) can be another disk's once a second one is connected (security
# review, round W)
DISK_BY=/dev/disk
stable_name() {
  local d l
  d="$(readlink -f -- "$1" 2>/dev/null)" || return 0
  for l in "$DISK_BY"/by-id/* "$DISK_BY"/by-path/*; do
    if [ -L "$l" ] && [ "$(readlink -f -- "$l" 2>/dev/null)" = "$d" ]; then printf '%s\n' "$l"; return 0; fi
  done
}
# mib: a size in bytes as MiB, to the nearest tenth
mib() { local t=$((($1 * 10 + 524288) / 1048576)); echo "$((t / 10)).$((t % 10))"; }
# card_copy_date: when Dawn last wrote its database on the SD card under $DATA_MP (dawn.db or its -wal, whichever is
# the newer: a run on the card writes the log), as YYYY-MM-DD HH:MM, or nothing. The copy there is as Dawn left it
# then: a move off the card (Dawn stopped for it), or a run on the card since, with the line taken out (the sceptic,
# rounds S and T: dated by the move, the copy was said older than it was; dated by the run, newer than a disk used
# after it)
card_copy_date() {
  local f newest=""
  for f in "$DATA_MP/dawn.db" "$DATA_MP/dawn.db-wal"; do
    if [ -f "$f" ] && [ ! -L "$f" ] && { [ -z "$newest" ] || [ "$f" -nt "$newest" ]; }; then newest="$f"; fi
  done
  if [ -n "$newest" ]; then date -r "$newest" '+%Y-%m-%d %H:%M' 2>/dev/null || true; fi
}
# spec_disks <UUID=, LABEL=, PARTUUID= or PARTLABEL=...>: the disks that carry it, as boot finds them: probed afresh
# (blkid -c /dev/null), never from blkid's cache, which names any file that root once looked at with blkid (an image
# of the disk kept as a backup, say: the sceptic, round O, had a run mount such a backup as Dawn's data, where findfs
# had answered from that cache; boot mounts /dev/disk/by-*, which udev makes for block devices alone); and nothing on
# an image attached with losetup (on_image), which boot does not attach, so mounts for no such line (the sceptic,
# round Q: a run mounted a backup of the disk so, as Dawn's data; spec_images names them)
spec_disks() {
  local d
  blkid -c /dev/null -o device -t "$1" 2>/dev/null | while read -r d; do
    if [ -n "$d" ] && ! on_image "$d"; then echo "$d"; fi
  done || true
}
# spec_others <UUID=... or LABEL=...> <device>: the disks other than <device> that carry the same UUID or label (a
# copy of a disk made with dd, say): boot would mount whichever it finds first
spec_others() {
  local d
  spec_disks "$1" | while read -r d; do
    [ "$(readlink -f -- "$d")" = "$(readlink -f -- "$2")" ] || echo "$d"
  done
}
# spec_device <UUID=, LABEL=, PARTUUID= or PARTLABEL=...>: the disk that carries it (spec_disks), a block device; the
# first, when more than one carries it (spec_others says which others)
spec_device() {
  local d
  spec_disks "$1" | while read -r d; do
    if [ -b "$d" ]; then echo "$d"; break; fi
  done || true
}
# loop_image <loop device>: the image file behind a loop device that losetup attached, or nothing (the kernel keeps it
# for the whole loop device alone)
loop_image() { head -n 1 "/sys/class/block/${1##*/}/loop/backing_file" 2>/dev/null || true; }
# loop_under <device>: the loop device that <device> is, or is built on, as /dev/loopN: a partition of an image attached
# with losetup -P or udisksctl loop-setup (a whole-disk backup made with dd, say), a device-mapper device over one (an
# image unlocked, kpartx); or nothing. Known by what the kernel says the device is (the loop directory only a loop
# device has in sysfs; lsblk's TYPE for what it is built on), never by an image's name, which a partition does not
# have and a long one cannot be read (the security review and the sceptic, round S: a partition of a backup was
# mounted as Dawn's data)
SYSFS_BLOCK=/sys/class/block
loop_under() {
  local n s seen=" " todo=()
  n="$(readlink -f -- "$1")"; n="${n##*/}"
  [ -n "$n" ] || return 0
  # (a loop device, or a partition of one, by its kernel name: never a disk; security review, round T)
  if [[ "$n" =~ ^(loop[0-9]+)(p[0-9]+)?$ ]]; then echo "/dev/${BASH_REMATCH[1]}"; return 0; fi
  # what it is built on, walked in sysfs, as the kernel has it now: a partition's disk, a device-mapper (or md)
  # device's slaves, all the way down (security review, round U: lsblk not answering, one on a loop device was a disk)
  todo=("$n")
  while [ "${#todo[@]}" -gt 0 ]; do
    n="${todo[0]}"; todo=("${todo[@]:1}")
    case "$seen" in *" $n "*) continue;; esac
    seen="$seen$n "
    if [[ "$n" =~ ^(loop[0-9]+)(p[0-9]+)?$ ]]; then echo "/dev/${BASH_REMATCH[1]}"; return 0; fi
    if [ -d "$SYSFS_BLOCK/$n/loop" ]; then echo "/dev/$n"; return 0; fi
    if [ -e "$SYSFS_BLOCK/$n/partition" ]; then s="$(readlink -f -- "$SYSFS_BLOCK/$n/..")"; todo+=("${s##*/}"); fi
    for s in "$SYSFS_BLOCK/$n/slaves/"*; do if [ -e "$s" ]; then todo+=("${s##*/}"); fi; done
  done
  n="$(lsblk -nrso NAME,TYPE -- "$1" 2>/dev/null | awk '$2 == "loop" { print $1; exit }' || true)"
  if [ -n "$n" ]; then echo "/dev/$n"; fi
}
# on_image <device>: status 0 when <device> is on an image attached with losetup (loop_under)
on_image() { [ -n "$(loop_under "$1")" ]; }
# spec_images <UUID=...|LABEL=...|...>: what carries it on an image attached with losetup, as "<device> (<image>)"
spec_images() {
  local d l f
  blkid -c /dev/null -o device -t "$1" 2>/dev/null | while read -r d; do
    l="$(loop_under "$d")"
    if [ -n "$l" ]; then f="$(loop_image "$l")"; echo "$d (${f:-on $l})"; fi
  done || true
}
# loop_detach <loop device>: the commands that detach it. What on it is mounted, of any kind, is unmounted first, then
# what is built on it is closed (dmsetup remove: an image unlocked, kpartx's partitions), the nearest last; losetup -d
# only marks a loop device that is in use, to go once it is no longer (the sceptic, rounds T and U: followed with the
# backup's partition mounted, or a mapping on it, it changed nothing, and said nothing). A name that is not a loop
# device's own is quoted (security review, round U)
loop_detach() {
  local d q cmd="" close=""
  while read -r d; do
    [ -n "$d" ] || continue
    q="$(printf '%q' "$d")"
    if [ -n "$(findmnt -rn -o TARGET --source "$d" 2>/dev/null | head -n 1)" ]; then cmd="${cmd}sudo umount --all-targets $q && "; fi
    if [[ ! "$d" =~ ^/dev/loop[0-9]+(p[0-9]+)?$ ]]; then close="sudo dmsetup remove $(printf '%q' "${d##*/}") && $close"; fi
  done < <(lsblk -nrpo NAME -- "$1" 2>/dev/null || true)
  printf '%s\n' "${cmd}${close}sudo losetup -d $1"
}
# loops_detach <UUID=...|LABEL=...|...>: loop_detach for each loop device under what spec_images names, one after another
loops_detach() { spec_loops "$1" | while read -r l; do loop_detach "$l"; done | paste -sd ';' - | sed 's/;/; /g' || true; }
# spec_loops <UUID=...|LABEL=...|...>: the loop devices under what spec_images names (what sudo losetup -d detaches)
spec_loops() {
  local d
  blkid -c /dev/null -o device -t "$1" 2>/dev/null | while read -r d; do loop_under "$d"; done | sort -u || true
}
# root_only_path <file>: status 0 when only root can change <file> (links resolved), or put another in its place: it
# and every directory above it are root's, and no group or other user can write to them (but for a directory with
# the sticky bit, such as /tmp, where nobody else can rename or remove root's names). Root looks at, and mounts, no
# image that anyone else could have written: a filesystem made to break the kernel's ext4 would do it as root.
root_only_path() {
  local p mode
  p="$(readlink -f -- "$1")" && [ -f "$p" ] || return 1
  while :; do
    [ "$(stat -c %u -- "$p")" = 0 ] || return 1
    mode="$(stat -c %A -- "$p")"
    case "$mode" in
      d????????[tT]) ;;
      ?????w*|????????w?) return 1;;
    esac
    [ "$p" != / ] || return 0
    p="$(dirname -- "$p")"
  done
}
# fstab_old_dawn_line <fstab line>: status 0 when it is, word for word, a line that Dawn before 0.9 wrote for its data
# (a device, by the name it was given, or the image), and so one the installer may bring up to date itself
fstab_old_dawn_line() {
  [[ "$1" =~ ^[^[:space:]#]+\ /var/lib/dawn\ ext4\ defaults,noatime,data=journal\ 0\ 2$ ]] \
    || [ "$1" = "/var/dawn-data.img /var/lib/dawn ext4 loop,defaults,noatime,data=journal 0 2" ]
}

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
# root on a rollback: one in /etc (but not /etc/dawn, the dawn user's), /usr/local/bin or /boot, where only root
# writes, and written the one plain way (no "..", ".", "//", trailing "/" or control characters: the rule compares
# text). Every file install.sh installs is in one of the three; anywhere else is refused, rather than a list of places
# to keep out of, which could never be whole (/var/lock, a crontab, a mail spool...). deploy/bin/dawn-update has the
# same rule (path_ok): the tests hold them to each other, and to every file install.sh installs.
managed_path_ok() {
  case "$1" in
    *..*|*//*|*/./*|*/.|*/|*[[:cntrl:]]*) return 1;;
    /etc/dawn|/etc/dawn/*) return 1;;
    /etc/?*|/usr/local/bin/?*|/boot/?*) return 0;;
  esac
  return 1
}
