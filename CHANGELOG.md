# Changelog

All notable changes to Dawn are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.9.0] - 2026-12-12

After a review of the installer against what Dawn uses at run time: what it installs, what it leaves alone on a
machine that already has it, what it sets, and what it says when a step does not work. `deploy/install.sh` is
rewritten around three rules. A run ends in one of three ways and says which. Every failure and warning says what
does not work and what to do, and running the installer again is always the way on. A second run over a finished
install writes none of the system files again, and restarts PipeWire only when its configuration changed; at its
end it still restarts Dawn's services and the ones around them, as every run did, so what is playing stops then.

### Added
- **The end of a run says how it went**: `installed` (exit status 0), `installed, with N warning(s)` (0; each
  warning says what does not work and how to put it right), or `FAILED` (1; what failed, in which step, the usual
  causes, and the command to run again with the same options). A command that fails unexpectedly prints the
  command, its line and exit status, and the step's hint. The whole run is in `/var/log/dawn-install.log`; the
  reason for a failure is also one line in `/run/dawn-install.failure`, which `dawn-update` quotes when it rolls back.
- **The installer checks that Dawn came up** (unless `--no-restart`, or where systemd is not running): it waits up
  to two minutes for dawn-core to answer `/api/health` with the alarm engine alive and the version just installed,
  on the port in `web.port`, and for dawn-timed, dawn-dab, dawn-face, chrony, NetworkManager, avahi, bluetooth,
  nqptp and shairport-sync to be running. dawn-core not coming up so is a failure; any of the others not running is
  a warning, saying what does not work without it. Either way the unit's status and last log lines are shown.
- **One install at a time** (`/run/dawn-install/lock`, in a directory only root can open): a second `install.sh`
  says another is running and stops. `dawn-update` (*Update now*) holds the same lock from before it changes
  anything until its restarts, or its rollback, are done, so an install started by hand meanwhile changes nothing.
  An install that finds an update holding it says so, and how to follow it, wait for it or end it.
- **An update stopped part way says so**: stopped by `sudo systemctl stop dawn-update`, by its 45-minute limit or
  by a shutdown, `dawn-update` is not rolled back (that would not finish in the time a stop has), and its log and
  result say whether it had changed anything and, if it had, the command that finishes it
  (`sudo /opt/dawn/deploy/install.sh --update`). It holds the install lock until that is written, so no install
  starts on what it was changing meanwhile. Its `git fetch` is given 5 minutes (`DAWN_FETCH_TIMEOUT_S`).
- **A run goes on without its terminal, and Ctrl-C ends it with its summary.** A dropped SSH connection no longer
  stops a run part way: it goes on to its end, all of it in `/var/log/dawn-install.log`. Ctrl-C (or a TERM) ends it
  as `FAILED`, "interrupted", with the summary and the command to run again (exit status 130); the lock is held until
  that is written, and the next run does again what this one left unfinished. While the mount of Dawn's data is
  being changed (its line in `/etc/fstab` and the mount itself, a second or so), Ctrl-C waits until the data is
  mounted again, then ends the run. A run killed outright (`kill -9`, the power) says nothing and puts nothing back:
  Dawn's services that it stopped stay stopped until the next run or a reboot, and the next run takes up what it
  left (below).
- **`--format-data-device`**. `--data-device` formats a partition only when it is empty. One that holds ext4 is used
  as it is; one that holds another filesystem, a partition table, or is mounted is refused with the reason, unless
  `--format-data-device` says to erase it (a mounted one and a whole disk with partitions are refused even then). The
  fstab line names the filesystem by UUID and has `nofail`, so a clock whose data partition has gone still boots, and
  Dawn starts (dawn-core and the DAB decoder wait for the partition at boot, up to 30 s, but do not need it) on a
  copy of the old copy on the SD card under the mount point, made in memory, while `/etc/fstab` names a partition
  there: its alarms ring as Dawn last left them there, the day the data moved off the card or a run on the card since
  (one deleted on the partition since can ring, and can be switched off; one added there since does not), alarms, presets and stations, the volume, the brightness and a leave changed
  meanwhile last until the partition is back or the Pi restarts (the copy is bounded, and goes once Dawn runs on the
  partition again), and Dawn's database on the SD card is not changed, which would be hidden once the partition is
  back; the face also rings the next alarm it remembers, but not one switched off, skipped, moved or deleted meanwhile
  (a leave set meanwhile does not quiet it, as the leave setting says then), and the face, the web app and *Diagnostics
  → System → Database* say why and what to do. A PIN changed meanwhile ends the sessions made before, once the
  partition is back too. The copy, what it may grow by and its journal take three quarters of what is free in memory
  at most: it keeps a rollback journal, which holds what one change changes and is emptied as it commits, and a
  change waits for a reader (with a write-ahead log, reads kept in flight let every change be appended to it). With no copy there (a first install straight onto
  the partition), or one too large for that (more than a week of *Diagnostics* history on a Pi Zero 2 W), nothing is
  known, only the face rings its one remembered alarm, and a clock without a panel rings nothing: said so too, with
  why. A restore of a backup keeps when each alarm was made, by which the face knows it. Taking the line out of `/etc/fstab` puts Dawn on the
  SD card's copy, written. A second line for `/var/lib/dawn` is never added: one written by hand as `/var/lib/dawn/`
  (or with doubled slashes) is the same line, as it is for systemd, and the installer and dawn-core read it alike. A
  partition whose UUID another disk carries as well (a copy made with `dd`) is refused, before its line in
  `/etc/fstab` is looked at: boot would mount whichever it found first. The advice for a UUID of its own is
  `e2fsck -f -p`, then `tune2fs -U random` unless `e2fsck` stopped at what needs a person (it said `e2fsck -f && tune2fs`,
  and `e2fsck` saying that it had mended something ended it there); for a line that names a label or a partition's
  id, which a new UUID does not change, it is to name the disk by its UUID as well (followed for a `LABEL=` line, the
  old advice left both disks with the label, and the next run mounted neither). A UUID or a label is looked for among
  block devices only, as boot does, never in blkid's cache, which can name an image file (a backup of the disk) that
  root once looked at, nor on an image attached with `losetup`, or on what is built on one (a partition of a
  whole-disk backup attached with `losetup -P` or `udisksctl loop-setup`, a device-mapper device), known by what the
  kernel says the device is built on, which is named instead: a run mounted such a backup as Dawn's data; nor is one
  attached beside the disk taken for a second disk (a run refused the disk so, and advised it a new UUID).
  `--data-device` refuses a device on an image, and one whose UUID an image attached carries too; what a first mount
  or a move mounts by the line in `/etc/fstab` is checked to be what was copied onto, and taken off again if it is
  not. A disk mounted somewhere else (the very device, not a FUSE mount that names it) is said to be so, with the
  `umount --all-targets` of the device that lets the run go on (e2fsck stopped at it, and the run said boot would not
  mount it). When a run copies the SD card's copy onto a disk after the data had moved off the card (a line names a
  disk for it, or did, or the note the first move leaves on the card says so), it says that copy is as Dawn last left
  it there (dated), what is not in it, and how to put the newer data in its place: the old disk's line back, a
  reboot, the new disk erased (named by its UUID), and the run again; or a backup saved since. The directory on the SD card is the `dawn` user's before the partition is
  mounted over it.
- **Dawn's data comes along onto a partition or an image of its own**: what is in `/var/lib/dawn` (alarms, settings,
  stations) is copied onto it before `/var/lib/dawn` is mounted from it, with Dawn's services stopped meanwhile and
  started again as soon as the data is in place, however the run ends (unless it is killed outright). Should what
  `/etc/fstab` names not mount again, they start on a copy of the SD card's copy, made in memory, as at boot (above),
  with a failure that says why and how to mount it; only when `/etc/fstab` has no line for `/var/lib/dawn` any more,
  with which dawn-core would run on the copy on the SD card and change it, are they left stopped, and the failure
  says that a reboot starts them on that copy, and which line to put back before one. A copy that did not finish (too
  little room, Ctrl-C, the power) is marked so on that filesystem and made again by the next run; it is never mounted
  as Dawn's data, and a mount of it made by hand is a failure that says what to do. A mark never lets through a
  partition that holds anything else. A partition that holds Dawn's data already and nothing else (kept from an
  earlier install: a `dawn.db` at its top that is an SQLite database, and beside it only names Dawn keeps there) is
  used as it is, with a warning when the SD card holds Dawn's database too (it is hidden under the mount; the warning
  says how to keep it instead); one that holds anything else is refused, with the first names on it that are not
  Dawn's, before Dawn is stopped or anything on it is changed. `--data-image-mb` makes the image under another name
  and gives it its own only once the copy is complete.
- **Moving Dawn's data to another partition**: `--data-device` naming another partition than the one in use copies
  the data from the one in use (the copy on the SD card under it is as Dawn last left it there), then puts the new
  partition's line in the place of the old one in `/etc/fstab`, the file before kept as `/etc/fstab.dawn-bak`.
  Should the new one not mount, the old one is mounted again and `/etc/fstab` put back. A move cut off in between
  (`kill -9`, the power) leaves `/etc/fstab` naming the old one or the new one, and each holds a whole copy: a boot
  or the next run mounts the one it names, and a whole copy on a partition that `/etc/fstab` names is never made
  again from the SD card's older one. A partition that already holds files is not moved onto.
- **The fstab line an earlier Dawn wrote** (by device name and without `nofail`: a data partition missing at boot
  stopped the Pi in emergency mode) is rewritten with `nofail`, `nosuid` and `nodev`, the file before kept as
  `/etc/fstab.dawn-bak`. It goes on naming what it named: the run says that `/dev/sda1` is whichever disk has that
  name when the Pi starts, and that the disk's UUID in its place would name the disk itself (which disk is Dawn's,
  the run cannot know, so it does not choose one). A line somebody else wrote is left as it is, with a warning and
  the line to put in its place when it has no `nofail`. A line for `/var/lib/dawn` that is there but not mounted
  (the disk was missing at boot, say) is seen to first, before anything else is done with Dawn's data: what it
  finds is mounted where nobody else can reach it and looked at, and mounted at `/var/lib/dawn` (`nosuid,nodev`,
  with Dawn's services stopped meanwhile and started again on it) only when it holds Dawn's data and nothing else:
  the very device that was looked at, not what the line finds once more. A UUID or a label (`UUID=`, `LABEL=`,
  `PARTUUID=`, `PARTLABEL=`) that more than one disk carries is not mounted at all, and an image only when nobody but
  root could have written it; nor is anything, when the line has an option with which mount would put something
  other there than what was looked at (`offset=`, `sizelimit=`, `sb=`, `X-mount.subdir=`, `X-mount.idmap=`,
  `X-mount.owner=`, `X-mount.group=`, `X-mount.mode=`): the warning says to take it out, or, to keep it, to reboot,
  after which what is mounted there is looked at as it is. A disk is first checked as boot checks it (`e2fsck -p`,
  for a line with a pass number, as Dawn's has): one with errors that check does not mend, boot does not mount at any
  boot, and the installer does not mount it either (it did, unchecked, and Dawn wrote on it until the next boot left
  it unmounted again); the warning, and *Diagnostics* once it sees the disk connected, say to mend it with
  `sudo e2fsck -f`. `--data-device` checks a filesystem it is to use so too.
  If Dawn ran on the copy on the SD card while the disk was away (its line taken out of `/etc/fstab`, or, before
  this release, whenever the disk was missing at boot: its database there was written later), the run warns that
  anything changed then is hidden under the mount now, and how to see it and keep it (with the line out of
  `/etc/fstab` for a while; a restore of a backup made of it puts its alarms, presets and stations, and its volume,
  brightness and leave, in place of the disk's). A UUID or a label that more than one disk carries is said at every run while one of them is
  mounted there too (boot chose it by chance, and it may be the older copy), with which one is mounted. Anything else is left
  unmounted, with a warning that says what is on it and what to do. A disk mounted there as the run begins that
  holds nothing at all is used (there is nothing on it to lose), with a warning that Dawn starts afresh on it: the
  one sign, should it be the wrong disk.
- **`--allow-login-user`**. A first install refuses an account called `dawn` that somebody logs in with (uid 1000
  or above, or in the `sudo` group: Raspberry Pi Imager makes one when asked to): the web server would run with
  that account's rights. The flag installs anyway; later runs warn.
- **`--display none` and `--display auto`**. The panel named with `--display` is remembered
  (`/etc/dawn/display-panel`) the way `--audio` is; `display.panel` in `config.yaml`, when it is not `auto`, counts
  before it. With `none` the kiosk (`dawn-face`) is installed but not enabled, and an update does not start it.
- **A rolled-back update puts the system files back**. The installer records every file it installs outside
  `/opt/dawn`, `/etc/dawn` and `/var/lib/dawn` (`/usr/local/share/dawn/managed-files`); `dawn-update` copies them
  before an update (`/var/backups/dawn-update`, root only) and, on a rollback, restores them and removes the ones
  the failed update added: units, sudoers, udev rules, PipeWire and chrony configuration, `config.txt` and
  `cmdline.txt`. Before, a rollback went back to the old code with the new version's units and sudoers rules.
- **nqptp is built by the installer** like the other three, and it and shairport-sync are recorded in
  `versions.json`; both are skipped when already built unless `--rebuild`. `NQPTP_REF` and `SPS_REF` name a tag or
  commit to build in place of the default branch.
- `python -m dawn_core.config.get KEY...` prints settings as dawn-core reads them (defaults filled in, one per
  line), from a fixed list of keys that holds no secret. The installer, `dawn-update` and `dawn-face` use it.
- `deploy/install-lib.sh`: the installer's decisions as functions with no side effects (which packages apt knows,
  what to do with a data device, the `config.txt` block, the chrony file, whether the web UI needs building), each
  tested in `core/tests/test_installer.py`.

### Changed
- **Settings are read the way dawn-core reads them**, not with `grep` over `config.yaml`: the hostname, the AirPlay
  name, the panel, the rotation, the hotspot switch and the port. A value the file writes in another valid way (a
  comment after it, quotes, another section with a key of the same name) is read correctly; a file with a mistake
  in it gives a warning that quotes dawn-core's own message and the defaults for the part named.
- **The AirPlay name is `airplay.name`**, else `general.name`. Every install used to set it back to `general.name`.
- **A run without `--audio` no longer touches `audio.pinned_sink`**, so an output chosen in the web UI stays; a
  run with `--audio`, and the first one, sets it. A first install on a Pi without `--audio` says that the Audio Amp
  SHIM is assumed and what that switches off.
- **The web port follows `web.port`** everywhere it was fixed at 8080: the mDNS advertisement, the kiosk's page and
  its wait for dawn-core (`dawn-face`), and the health checks of the installer and `dawn-update`. `dawn-face` passes
  only `http` and `https` addresses to Chromium.
- **Files are written only when their content changes**, each under a temporary name and moved into place. The
  run ends with `system files: N written, M already as they should be`. `config.txt` and `cmdline.txt` are
  rewritten only on a change, with the previous file kept beside them as `.dawn-bak`, and the run says a reboot
  is needed and for what. PipeWire and WirePlumber are restarted only when one of their files changed, journald
  only when its drop-in did. (Dawn's own services, shairport-sync and the time and network services are still
  restarted at the end of every run and every update.) `/etc/shairport-sync.conf` is written with the AirPlay name
  in it, so it too is written only when that changes: it used to be written twice on every run.
- **Packages**. `apt-get update` failing is not the end of a run when the packages are there. Each package apt does
  not know is named with what will not work without it; only one Dawn cannot run without stops the install. Added:
  `sudo`, `dnsmasq-base` (the setup hotspot), `wpasupplicant`, `polkitd`, `rfkill`, `python3-lgpio`, `liblgpio-dev`
  and `python3-gpiozero` (the buzzer, the encoder, the button), and `nodejs` and `npm` unless `--no-web`.
  `libgcrypt-dev`, a virtual package, is `libgcrypt20-dev`. apt waits up to five minutes for its lock.
- **The Python environment** is made afresh when it belongs to another Python than the system's (after a release
  upgrade) or its pip does not run. When the Pi extras do not install together, the base is installed and each
  extra on its own, with a warning naming what does not work without the one that failed.
- **The web UI** is rebuilt when its sources or dependencies are newer than the bundle, not only when the bundle
  is missing. A build that fails is a failure of the run, not a line in the log; with `--update` it stops the run,
  so `dawn-update` rolls back. Where it cannot be built (no npm, too little memory), the run says how to build it on
  another computer and put it in place.
- **chrony**: the file is checked with `chronyd -p` before it replaces the one in use; a GPS offset measured on
  this clock and written into the old file is carried over; the leap-second line is the one this chrony knows;
  `/etc/chrony/conf.d` and `sources.d` are read, so a local addition survives an update.
- **The RTC overlay** is written when the RTC answers on the I²C bus, removed when the bus can be asked and it does
  not, and left as it was when the bus cannot be asked (first boot before the reboot that switches I²C on).
- `sudoers` is checked with `visudo` before it is installed, not after. `systemctl daemon-reload` and the check
  that Dawn came up run only where systemd is running; a unit that cannot be enabled is a warning that names it.
- **Bluetooth audio does not depend on the kiosk**: WirePlumber 0.5 starts its Bluetooth monitor only for a login
  session that is the active one on a seat, and the only such session the `dawn` user has is the kiosk's on tty1.
  The check is switched off (`monitor.bluez.seat-monitoring = disabled` in `51-dawn-bluetooth.conf`).
- With `--no-build`, a program that is not there is named with what will not work, and *Diagnostics → DAB radio*
  says so for the SDR library and welle-cli.
- **The watchdog keepalive follows systemd, not only the setting**: dawn-core sends it whenever the unit has a
  watchdog armed (`WATCHDOG_USEC`), also with `system.watchdog: false`, and logs once that the setting is off.
  With the setting off and the unit's `WatchdogSec=60`, systemd used to restart dawn-core every minute. The log line
  says how to switch the unit's watchdog off in a drop-in (`systemctl edit dawn-core`), which an update leaves alone.
- *Diagnostics → System → Logs* reads the journal through one fixed `sudo` rule (`journalctl` for the three Dawn
  units, 2000 lines): units of a system account log to the system journal, which the `dawn` user cannot read, so
  the page was empty.
- `dawn-update` asks for `safe.directory` once, not at every run.

### Fixed
- The lock wrapper, the log and the summary survive a service started from the installer: nothing the installer
  starts keeps its lock or its log pipe open.
- With `nofail` in fstab, `mount` succeeds without mounting when the device is missing: the installer checks that
  `/var/lib/dawn` is a mount of its own and says so when it is not.
- dawn-core no longer exits when its data directory is missing (removed by hand, under `/var/lib`, which only root
  writes) or not the `dawn` user's (the top of a fresh disk, or the SD card's directory an earlier install left
  root's): systemd started it again every 2 s, with no face. It runs on an empty database, the face rings the next
  alarm it remembers, and the face and *Diagnostics → System → Database* say what is wrong with the directory and to
  run the installer again (something that is not a directory there: to move it aside first, at which the installer
  stops too, saying so, where it failed with a text for a full SD card; storage gone read-only: to check it and
  reboot, which no installer run mends; a directory of its own without write permission: the `chmod` that mends it).
  No station slides are kept meanwhile (the station's monogram stands in: not in the runtime directory, which is in
  memory), and the runtime directory is a private temporary one when neither the configured one nor `run/` in the
  data directory can be used. Database errors are shown in the driver's own words, without SQLAlchemy's link.
- The empty in-memory database that stands in for one that cannot be read was a different one, empty and without
  tables, in every thread but the first: Diagnostics' DAB and system checks failed ("no such table"), and its
  history was written into nothing. It is one connection now, used by one thread at a time (shared without that,
  writes were lost, and sqlite3 said "bad parameter or other API misuse").
- The installer's end says when dawn-core runs, but not on its database as it should (in memory, or read-only), with
  where to see why.
- The web app (the phone) says on every page when Dawn cannot save to its storage, and why (its database could not
  be opened, or its data disk is not mounted): alarms, presets and stations changed then are not kept, and are gone
  when Dawn restarts. It said nothing, and what was set from the phone then was lost without a word. A backup is not
  restored then: its settings would have stayed, and its alarms, presets and stations been lost at the next start.
  The Alarms page says when the alarms themselves cannot be read, as the face does.
- While Dawn runs without its own data (its data disk away), the face no longer rings again an alarm that Dawn rang
  and that was stopped, and a restart of dawn-core does not ring it again either.
- A test of the evening check failed when the tests ran between 21:30 and 23:30 Sydney time.
- *Diagnostics → DAB radio → Built from* lists the SDR library and welle-cli only.
- The installer starts its work from `/`, with its own path made absolute: commands it runs as the `dawn` user keep
  the working directory, and started from root's home (which `dawn` may not enter) some of them failed.
- Only a clear "up to date" keeps the web UI as it is: `sudo` failing was taken for "up to date" too.
- `make deploy` copied the tree straight into `/opt/dawn` as the deploy user, who cannot write there (it is the
  `dawn` user's). It copies it to `~/dawn-deploy` on the Pi and runs the installer from there (with a terminal, for
  `sudo`'s password), which puts it in `/opt/dawn`, keeps its `.git` and restarts what it should (not the kiosk of a
  clock without a panel).

### Security
A review of this release looked at what the `dawn` user (the web server's account), a device on the network, or a
value in `config.yaml` could make the root-run installer and updater do. What it found is fixed here:
- **A request to dawn-core may send 64 KiB at most** (a backup to restore, 2 MiB, read only once it can be
  restored), and must say its length: a larger one is refused (413) before anything reads it, one sent in chunks too
  (411, and nothing after its head is read, nor after a body its answer did not wait for); a request's head may hold
  100 headers and 16 KiB, refused as it comes,
  before it is parsed (431; 150 sign-ins with 3,969 headers each, held, took 237 MiB); a request sent before the one
  before it is answered (pipelined, which no browser does) is not read, and the connection ends with that answer; a
  WebSocket message may hold 64 KiB (not compressed). Connections: 32 at once from one address, of them 24 WebSockets
  (so that a browser's tabs always leave its requests room: 16 tabs once left the stop button no way through), and 512
  from all others together; none from the clock itself (the face, dawn-update) is ever counted or refused. A request
  must arrive within 30 s; what is sent to a connection must be taken (what is not yet taken, in dawn-core or the
  kernel, must move within 30 s, or the connection is cut, with a reset that lets the kernel's buffers go; a close,
  one a client asks for with a FIN too, waits for it, the connection keeping its place; a device's connections also
  end after 60 s of taking nothing, TCP_USER_TIMEOUT); dawn-core stopping cuts what is pending and waits 10 s at most
  (systemd kills it at 45); what is
  refused or cut is said in the journal once a minute, uvicorn's own warnings too, each kind apart (one line for each
  was 55,121 lines in 10 s). The state is sent to each page on its own, never waited for: a page still taking one is
  sent the latest after it (one phone reading at 1 MB/s cut the face's states from 40 to 13 in 15 s). With no limit on all of them at once, 31 connections held by another device had the face's stop button,
  its page and every phone answered 503; with none at all, a thousand took all of dawn-core's files, and the watchdog
  killed it. Backups are read two at a time (300 uploads held open, one byte short, made dawn-core hold 760 MiB);
  dawn-core may hold 16,384 files, and its watchdog's keepalives need none of their own. On a uvicorn whose protocol is
  not the one these limits were made for, dawn-core is served without them and says so; `pyproject.toml` asks for
  uvicorn 0.54 to 0.59 and h11 0.16 or later.
- **What Dawn keeps is bounded as it sends it**: every alarm, preset and station is in the state each page is sent
  several times a second, with what is not ASCII escaped (an emoji takes 12 bytes). An alarm's or a preset's label
  takes 600 bytes at most (200 letters, 50 emoji; a longer one, a city's name too, is cut to fit, one kept from before
  as well when it is next saved), its source 2,048, an alarm's days 7; the labels and sources of all
  the alarms together 64 KiB, of all the presets 128 KiB, of all the stations a restore brings 96 KiB; the city's name
  and a source played as an alarm's are; a change that makes none of them larger is never refused, and a restore takes
  twice the totals (a clock that held more before these bounds has a backup its restore takes); the state a page is
  sent stays under some 700 KiB with every table at what a restore takes; Dawn keeps 100 alarms and 500 presets (500
  presets of 200
  emoji made a state of 13 MiB, sent three times a second, and a backup its own restore refused). A WebSocket client too
  slow to take the state is closed. A restore stores only rows it checked, as Dawn's own pages make them (a preset's
  position "first" made `GET /api/presets` answer 500 for good): 100 alarms, 500 presets, 1,000 DAB services, 500
  ensembles and 1,000 settings at most (one of 172 KiB with 10,000 alarms kept dawn-core busy for minutes); no list
  in it longer than 1,000, no text longer than 64 KiB, no more than 100,000 values in all, no NaN and no text that is
  not UTF-8 (each would have made every answer with it in a 500), and the settings page takes neither either (a city
  with a lone surrogate, saved, made the settings page, the state and the backup answer 500 until the file was
  mended by hand; a file that holds one is mended as it is read); a label, or a city's name, kept from before these
  bounds is cut to fit, not refused; the settings the clock keeps for itself (a volume, the last source) that are not
  text or too long are left out of a backup and a restore alike, not a reason to refuse the rest. An answer to a request that was not right, from the settings, a restore or the display's curve,
  names the first 20 things wrong, each name in where it is cut to 60 characters (64 KiB of empty objects made 21,841,
  an answer of 2 MiB). One alarm with a label of 20 MiB was one change to the database: with Dawn's data disk away, its
  log took what was left of `/run`, which `sudo`, logind and the installer need, for the rest of the boot; and a
  body, a header or a WebSocket message was held in memory whole as it was read, and parsed (hundreds of MiB for one
  of 16 MiB, with a PIN set too, for a header).
- **Root no longer opens a path in the `dawn` user's directories** (`/etc/dawn`, `/var/lib/dawn`, `/opt/dawn`):
  a link the `dawn` user put at such a name would have been followed. `config.yaml` is made and edited as the `dawn`
  user (one that is a link, or not a file, stops the install with what to do), and so are the remembered output and
  panel and the SDR library note; the installer's new single-file `chown`s, which would have handed the target of
  such a link to `dawn`, are gone. The web UI is judged stale and built entirely as the `dawn` user. Moving the data
  onto `--data-device` copies it as the `dawn` user, and the data filesystem is mounted `nosuid,nodev`.
- `dawn-update` writes `/var/lib/dawn/update-result.json` under a new name and renames it into place: it used to
  open that name as root and write through a link there, with a version string from the checkout in it (this was so
  before 0.9.0).
- The install lock is in a directory only root can open: a lock file anyone can open is one anyone can hold, and
  the `dawn` user could have kept every install and update from running.
- **`display.panel` and `display.rotation` cannot be changed over HTTP** any more, like the other settings that
  belong to the install (greyed out in *All options*; `/etc/dawn/config.yaml` on the clock as before): the
  installer turns them into `config.txt`, `cmdline.txt` and whether the kiosk runs, so a device on the network could
  have left the next update with a dark screen or no face.
- Nothing read from `config.yaml` is part of a command or of a command somebody is told to run: values are checked
  against what they may be (a panel name, a port, a rotation) or passed as one argument. The reader runs as the
  `dawn` user with `python -I`, and is given 30 s (a file built to take for ever to read no longer stops an install).
- The system files root installs are read from the tree the installer runs from, not from the `dawn` user's copy
  of it, and `put` refuses any destination the `dawn` user can write to; a file that is as it should be still gets
  its owner and mode back on every run.
- The files a rollback restores are listed in a directory only root writes, and a path in the list is used only
  if it is in `/etc` (not `/etc/dawn`), `/usr/local/bin` or `/boot`, where only root writes, and written the one
  plain way (no `..`, `.`, `//`, control characters); boot files are kept under their whole path. The installer's
  `put` takes the same three places only. `RTLSDR_REF` and the other refs must be plain names (one starting with `-`
  would reach git as an option).
- The new `sudo` rule for the journal is one exact command with no argument the caller chooses, and dawn-core runs
  it at most once in 5 s however often the Logs page is asked. A run that takes longer than dawn-core waits is read
  to its end, and no other starts beside it: dawn cannot stop sudo's `journalctl` (it is root's), and left unread
  it stopped on a full pipe for good, one more every few seconds on a journal slow to read.
- **A disk is taken for Dawn's data only when it holds Dawn's data and nothing else.** Any `dawn.db` at the top of a
  partition was enough for it to be used as it was, and all of it was then handed to the `dawn` user (it is mounted
  at `/var/lib/dawn`, which is `dawn`'s). Now `dawn.db` must be a plain file that starts with SQLite's header, not a
  link, and beside it may be only the names Dawn keeps there (a test checks that list against every name Dawn's code
  writes there). The partition is looked at mounted `nosuid,nodev,nosymfollow` (`nosymfollow` where the kernel has
  it: 5.10 and later), so no link on it is followed, in a directory of root's under `/run` that nobody else can
  enter; `dawn` is let through only for the copy, once nothing on it is found that is not Dawn's. A disk mounted at
  `/var/lib/dawn` at boot (by an fstab line that names `/dev/sdX`, say) that holds anything more than Dawn's data is
  not handed to `dawn` either: with files Dawn does not keep and no database of Dawn's the install stops there;
  otherwise it warns, and the disk and the owners of what is on it are left as they are. No fstab line is pinned to
  a UUID by the run: which disk is Dawn's is said, not guessed. Root looks at, and mounts, no image that anyone
  else could have written or put in its place: one made to break the kernel's ext4 would do it as root. Nor does
  it mount a disk with options that put something else at `/var/lib/dawn` than what it looked at. The directory on
  the SD card is made the `dawn` user's from inside it, once nothing is seen mounted there: a disk that boot mounts
  there meanwhile is not handed over.
- **systemd no longer hands whatever is at `/var/lib/dawn` to `dawn`.** `dawn-core.service` had
  `StateDirectory=dawn`: at every start of dawn-core, systemd made all of `/var/lib/dawn` the `dawn` user's,
  recursively, whenever the top of it was not, a disk mounted there at boot by a line that names `/dev/sdX` included,
  whatever was on it. It also made dawn-core need that mount: a data partition missing at boot kept Dawn from
  starting at all (not what `nofail` is there for), and starting dawn-core mounted what the line found, a disk the
  installer had just refused included. dawn-core and dawn-dab are ordered after the mount instead (waited for at
  boot, not required), and the installer makes `/var/lib/dawn`.
- **Root no longer writes into `/opt/dawn` when it installs from another tree** (`make deploy`): it copied the tree
  in with `rsync --delete`, inside a directory `dawn` owns, where a link `dawn` put in place of a directory would
  have had root write, or delete, wherever it pointed. The tree is copied to a directory of root's under `/var/tmp`
  (readable by all), and from there into `/opt/dawn` as the `dawn` user.
- **`dawn-update`'s `git fetch` is given 5 minutes.** The `dawn` user owns the checkout's `.git/config` and could
  make the fetch wait for ever (`core.sshCommand`) while the update holds the install lock, so that no install could
  run until the unit's 45-minute limit.
- The advice for a web UI that cannot be built on the Pi named a fixed path in `/tmp`, where another user could have
  put a directory of their own first; it is `make deploy` from another computer now.
- The end of a run prints, of dawn-core's answer (dawn-core runs as `dawn`), only the words it may say there, and
  anything else, as the status and journal lines of a Dawn service that is not running (they run as `dawn` too), with
  its control characters as `?` and what is not UTF-8 left out: no terminal escapes reach root's terminal or the
  install log (`journalctl -o cat` printed them as they were).
  dawn-core splits `/etc/fstab` and its mount table only where libmount and the kernel do, so that no mount anyone
  may make (with FUSE) reads as one at `/var/lib/dawn`; and it keeps no station slides in memory (`/run`) when its
  data directory cannot be written: a transmitter in range, with slides for ever new services, would fill it.
- While Dawn runs on the SD card's old copy (its data disk away), sessions of the web app are signed with a secret of
  dawn-core's own, kept in memory: the copy's is as old as the copy, and would have let a session ended on the disk
  since sign in again (and a copy with none made every login fail). A copy that is not Dawn's database (an empty
  file, another program's) is not taken for it. Station slides are kept for 300 services at most, none larger than a
  DAB slideshow sends: a transmitter in range could have filled the SD card. What the installer shows of Dawn's units
  is decoded strictly as UTF-8, with controls, format characters (bidi overrides) and what is not UTF-8 as `?` (ASCII
  only outside a UTF-8 locale).

Not changed, and the largest risk that remains: root runs `/opt/dawn/deploy/install.sh` (by hand and from *Update
now*), and the `dawn` user owns `/opt/dawn`, as it always has. Code running as `dawn` can therefore change what root
runs at the next update. Closing that means a checkout owned by root; it is a change of design for a later release.
For the same reason, code running as `dawn` can keep an update running to its 45-minute limit (in a build, say), and
installs wait that long: an install says so, and `sudo systemctl stop dawn-update` ends it.

### Not tested on a clock
Run in a container against the real `install.sh` with stand-ins for apt and systemd, real builds of the web UI and
nqptp, a real dawn-core and real loop devices for the data-partition cases (a copy that runs out of room, one cut
off by Ctrl-C, a move, a move whose old mount is busy, a move cut off by Ctrl-C and by `kill -9` between its
unmount and its mount, old fstab lines, disks that are somebody else's mounted at boot or found by an old line, a
disk missing at boot while Dawn wrote to the SD card, two disks with one UUID), and a real terminal and `sudo` for
Ctrl-C and a dropped connection. Not run on a Pi: the RTC and I²C path, the effect of the WirePlumber seat setting,
the restart of the dawn user's PipeWire, the journal through `sudo`, the restore of files on the FAT boot partition,
a USB disk that is slow to appear at boot or missing (what systemd makes of the units and the data partition's line
was checked with its own test mode, which starts nothing: a start of dawn-core pulls in nothing else, and at boot
both units are ordered after the mount, which is not required), and apt on Trixie and Bookworm themselves.

## [0.8.0] - 2026-12-12

After a review of the alarm path for failures nothing noticed. Nothing new that acts during a ring can stop,
quieten, shorten or delay one; all of it adds sound, with one exception that swaps a sound for a louder one (the
microphone's last step, to the backup tone). The three new behaviours are off until switched on (see *To switch
on*); what changes without a setting is listed under *Changed* and *Fixed*.

### Added
- **The microphone check** (`alarm_defaults.listen`, off by default; `alarms/listener.py`). A USB microphone near
  the speaker hears whether a ringing alarm is in the room. While the software calls a rung audible, at the volume
  the microphone was checked at or above, it has to hear something `margin_db` (6 dB) above the room's own noise
  (measured in the minutes before the alarm, else at the check; a ring keeps the measure it began with). Heard in
  fewer than two of the last `after_s` (20) seconds, and the GPIO buzzer joins in beside the alarm's own sound; a
  ring still not heard for as long again (or at once, where no GPIO buzzer is set or it cannot beep) goes to the
  backup tone and the face's beep, and stays there through its snoozes. A ring that was never heard has the buzzer
  back at once after a snooze; one that was heard and then lost is listened to afresh.
  *Diagnostics → Audio → Alarms → Microphone check* shows the microphone found and has *Check the microphone*: the
  chime at `min_volume` (30) has to come out 12 dB above the room, and only a microphone that passed is listened
  to, on the output it was checked on and with that ceiling on the volume or a higher one. One that is missing,
  busy, unplugged, unchecked, another one than was checked, or muted at its capture changes nothing in a ring; one that sent a ring
  to the backup tone and did not hear that either is not believed until checked again. A ring that starts during
  the check ends it, and gets the volume and mute from before the check to put back when it stops. The check's
  record is not in a backup and not taken from one. Only loudness is measured: a tenth of a second of sound becomes
  one number and is dropped; no audio is recorded, kept or sent and no running level leaves dawn-core. The result
  of the last check (when, card, output, volume, how far above the room the chime was heard) is kept, and shown
  under *Diagnostics* and in the event log. The microphone is
  open only while a ring sounds (closed within a second or two of the snooze or the stop), three seconds at a time while an alarm is prepared, and during the check. Read
  with `arecord` straight from the card (`plughw:<n>,<n>`), not through PipeWire; `listen.device` takes a card id
  or number only.
- **The GPIO buzzer is looked after apart from the backup tone.** Its pin is taken when dawn-core starts, so a
  pin that cannot be used shows under *Diagnostics → Audio → Alarms → GPIO buzzer* that day and not at the first
  alarm that needs it; *Beep the GPIO buzzer* there sounds one round of beeps (refused while an alarm rings);
  while the backup tone sounds, a pin that could not be taken is tried again every 5 s; a pin lost while beeping is
  let go of and taken afresh.
- **The GPIO buzzer joins a ring** while its own sound carries on: when the pinned output is missing or there is
  no output at all (two looks at the outputs in a row and at least 12 s; one failed `pw-dump` is neither, and
  while there is no output, or not the pinned one, they are looked at every 2 s for half a minute), when a
  checked microphone does not hear the ring, and when nobody has snoozed or stopped it for
  `alarm_defaults.buzzer.unanswered_after_minutes` (0 = never, the default). A snooze or the stop quietens it at
  the press, before the audio has let go; the output and the minutes are looked at afresh after a snooze.
  `ringing.piezo` in the state says why it joined; a `ring_piezo` event is logged. A pin or polarity changed while
  it beeps is taken up when the beeping ends, and a pin the inputs are about to let go of (the encoder switched
  off and the buzzer put on its pin in one change) is taken a second later.
- A ring has a guard beside its ladder (`RingSession._guard`), once a second, for all of the above. A step of it
  that fails is logged and tried again; the ladder, the snooze and the hour's limit do not depend on it.

### Security
From the security review of this release. The control UI and its API have no login unless `web.auth.pin` is set,
so what follows is about any device on the same network.
- **The GPIO buzzer's pin and polarity, and the microphone's switch and card, are set on the clock only**
  (`alarm_defaults.buzzer.gpio_pin`, `gpio_active_high`, `alarm_defaults.listen.enabled`, `listen.device`): in
  `/etc/dawn/config.yaml`, like the programs and paths locked in 0.6. *All options* shows them greyed out, the
  API answers 403, and restoring a backup keeps this clock's values. With the pin driven from start-up, a request
  from the network could otherwise have put the buzzer on GPIO25 (which keeps the Amp SHIM switched on) and
  silenced every alarm while Diagnostics read "ready"; and could have switched a microphone on. **A clock whose
  buzzer pin was set from the UI before keeps it**: only changes are refused.
- The microphone check is harder to make inaudible and cannot be run in a loop: `listen.min_volume` is at least
  20, a check is refused while `audio.max_volume` is below `min_volume` (it used to play as loud as that allowed),
  and the next check is refused for 20 s. Diagnostics and the API are given the result of the check (the rise above
  the room, the volume), not the two levels it was worked out from.
- *Diagnostics → Audio → Alarms → GPIO buzzer* warns about a pin the reference build uses for something else
  (2 and 3: I²C; 18 to 21: the I²S amp; 25: the amp's enable line).
- `/proc/asound/cards` is read by its card lines only (the microphone's and the backup tone's readers both): the
  line under each card is what a USB device says about itself and could be written to look like a card.
- A record of the microphone check that the check did not write (a level that is no finite number, a volume out
  of range) counts as no check instead of being worked with.

Left as it is, and worth knowing: an output is chosen by its kind or name, so with physical access another USB
sound card can take the alarm's place where none is pinned by node name, and the microphone, checked on the old
output, then judges nothing. And every other setting is still open to the network without a PIN: the alarms
themselves, the volume, `audio.output_ceiling_percent` (which decides how loud any volume is, the check's
included), and the check, which anyone can run and whose failing result replaces a passing one. On a network
that is not trusted, set `web.auth.pin`.

### Changed
- **`inputs.encoder.enabled` is `false` by default**: the reference build has no encoder, and a wire left on the
  switch pin that touches ground reads as a push, which snoozes a ringing alarm. An existing
  `/etc/dawn/config.yaml` has `enabled: true` written in it and is not rewritten by an update: with the encoder
  taken out, switch it off there or under *Settings → All options*. With an encoder fitted, nothing changes.
  A disabled encoder no longer holds its three pins against the rule that GPIO pins must be unique.
- The GPIO buzzer's pin is driven (at its quiet level) from the start of dawn-core, not from the first backup
  tone. With `gpio_active_high` the wrong way round for the module, it therefore sounds at once instead of after
  its first use.
- *Diagnostics → Audio → Alarms* has two more rows (GPIO buzzer, Microphone check); neither is a warning while
  the part is simply not set up.
- `alarm_defaults.buzzer.gpio_pin` and `gpio_active_high` can no longer be changed under *Settings → All options*
  or over the API, only in `/etc/dawn/config.yaml` on the clock (see *Security*).

### Fixed
- **After PipeWire restarted by itself, the alarm's unmute and volume went to a node that no longer existed**, and
  the EQ chain's output was not pointed at the amp again: the output was only compared by name, and only a restart
  made by Dawn's own supervisor set it up again. The output is now told by its node id, its serial and PipeWire's
  instance as well, and set up again (default, route, volume, mute, EQ values) at the next look, at most 10 s
  later (a minute in cool mode); an EQ chain that is not up yet is tried again for two minutes, and its values are
  set again also where the amp shows up a look after the restart was seen. A volume or mute command that `wpctl`
  refuses at once starts a look at the outputs beside it (one at a time, the next no sooner than 5 s after the
  last ended); the command itself returns at once, and when the look ends the volume and the mute as they are by
  then are on the amp. So an alarm that rings right after the restart is at its volume within that look, and its
  start never waits for it, whether `pw-dump` answers or not. A `wpctl` that does not answer in time starts no
  look at all.
- Heat protection restarting a PipeWire unit left the output as it was; it is set up again like after the
  supervisor's own restarts.
- A DAC replugged while the list of outputs kept its names kept the old node id for volume and mute.
- **Regional holidays with newer releases of the `holidays` package**: the Royal Queensland Show moved from QLD's
  own list to a "Brisbane" list, so `holidays.scope: include_regional` no longer skipped it. Both layouts are
  read. (The package no longer lists the NT show days and the Tasmanian regional days at all; add those under
  `holidays.extra_dates`.)

### To switch on
In `/etc/dawn/config.yaml` on the clock (over SSH; dawn-core takes the change within seconds), under
`alarm_defaults:`. These two are wiring and cannot be set from the control UI or the API (see *Security*):
- `buzzer:` `gpio_pin: 26` (the piezo's pin), then *Diagnostics → Audio → Alarms → Beep the GPIO buzzer*;
- `listen:` `enabled: true`, then *Check the microphone* in the same place.

In the file or under *Settings → All options*:
- `alarm_defaults.buzzer.unanswered_after_minutes`, for instance `5`;
- `inputs.encoder.enabled: false` where the encoder has been taken out.

### Not verified on hardware
Written and tested against fakes of GPIO, `arecord`, `wpctl` and `pw-dump`: the microphone's levels in a real room
(the 6 dB and 20 s defaults), a real piezo on GPIO26, and a real PipeWire restarting. `pw-dump` is taken to list
the core's `cookie`; without it the node id and serial still tell a restart.

### Known limits
- The microphone measures loudness only. Noise in the room that comes and goes by more than `margin_db` counts as
  "heard" and can hide a silent speaker; a programme much quieter than the chime was at the check can count as
  "not heard" and bring the buzzer in. `unanswered_after_minutes` depends on neither.
- One `pw-dump` that fails still shows "no output" until the next look (as before 0.8.0); an alarm that starts in
  that window starts on the backup tone.
- dawn-core drives the buzzer and reads the microphone: with dawn-core down, the face's backup alarm rings through
  the speaker alone. A dawn-core that restarts during a ring carries the ring on, but not what the guard had
  found: the minutes nobody answered count again, and the microphone listens afresh.
- After PipeWire restarted, an alarm can play into the next output for the seconds until the amp's node is back
  (the outputs are then looked at every 2 s).

## [0.7.0] - 2026-12-11

### Added
- **The GPS dongle's LED is dark.** The u-blox 7 / 8 USB receivers (VK-162, VK-172) blink their LED once a second
  once they have a fix: it is the receiver's time pulse, which Dawn does not use. New option
  `time_sources.gps.timepulse_led`: `off` (the default) switches the time pulse off with UBX-CFG-TP5 whenever the
  receiver appears (at startup, after a replug, a USB reset or a gpsd restart, and on a config change, without a
  restart); `on` puts back the receiver's own setting, saved under `/var/lib/dawn/gps-timepulse.json` before Dawn
  first changed it (with nothing saved, unplugging the dongle restores its default); `leave` sends the receiver
  nothing. It goes through gpsd (`?DEVICE` hexdata) or the serial port Dawn already has open, waits for gpsd to
  finish its own set-up, picks the version byte from the receiver's answer (0x00 u-blox 7, 0x01 u-blox 8, the
  other once on ACK-NAK), reads the setting back, retries with a backoff and is never fatal. Time sync is
  untouched: NMEA, the message set, the rate, chrony and SHM 0 stay as they were.
- *Status → GPS → Receiver LED* and a `gps.led` check under *Diagnostics → GPS* (applied, refused (NAK), not
  supported, GPS absent, waiting); `time_sources.gps.led` in the state; a `gps_led` event when the result changes.
- The generation of the receiver (u-blox 7 or 8, from the USB id, gpsd's MON-VER subtype or a MON-VER poll) is logged.
- A small UBX helper in core (`timesync/ubx.py`: framing, Fletcher checksum, a NMEA/UBX stream splitter, CFG-TP5,
  MON-VER), with no new dependency.
- Simulator: the fake gpsd takes `?DEVICE` hexdata like gpsd 3.25 and passes the receiver's UBX answers to
  `"raw":1` watchers; a u-blox 7 / 8 receiver model answers CFG-TP5 and MON-VER and powers up from its factory
  setting on every replug; the hub shows the *GPS LED* and has *GPS receiver* (u-blox 7 / 8), *GPS refuses CFG-TP5 (NAK)* and
  *gpsd read-only (-b)* controls.

### Changed
- A change to `time_sources.gps.timepulse_led` alone no longer restarts the GPS client.

## [0.6.0] - 2026-12-10

A security release, after a review of Dawn at 0.5.0 (the findings are numbered DAWN-01 to DAWN-22). Nothing here needs
a change to `config.yaml`; what behaves differently is listed under *Changed*, and what the release does not cover
under *Known limits* and *Not in this release*.

### Security
- **No file outside the web UI is served** (DAWN-02). The fallback route that serves `index.html` for the app's own
  addresses joined the request path to the web root as it came: `GET //etc/passwd`, or `/..%2f..%2f...`, returned any
  file the `dawn` user can read, the database and the configuration (with the PIN) included. The path is now resolved
  and must lie inside the web root.
- **Names are data** (DAWN-01). `general.name`, `airplay.name` and `bluetooth.name` are 1 to 63 characters without
  `"`, `\` or control characters. A name used to reach `sed` and `shairport-sync.conf` as written, in a script root
  runs: a name with a line break and `e` ran a command as root. `dawn-airplay-name` now rewrites the line without
  handing the name to `sed`, and `install.sh` passes it as an argument.
- **Settings that belong to the install can only be changed on the clock** (DAWN-03): programs, their arguments, unit
  names, directories, the address and port, GPS and kiosk addresses (27 settings, `core/dawn_core/config/policy.py`).
  Over the network they could be pointed anywhere: `audio.mpv_binary: /tmp/x` ran `/tmp/x` at the next sound.
  `PATCH /api/config` answers 403 for them, `PUT` and a restored backup keep the clock's values. Decoder arguments
  (`dab.welle_args`) must be plain words, the DAB channel written for the decoder's unit is a channel name, and
  `system.update_branch` is a branch name.
- **The updater reads its branch file as text** (DAWN-04). `dawn-update.service` (root) loaded
  `/var/lib/dawn/update.env`, a file the `dawn` user writes, as its environment: `BASH_ENV=` or `LD_PRELOAD=` there
  ran that user's code as root. The unit loads no file; the script reads at most one branch name from the first 512
  bytes of it.
- **The setup hotspot has a password of this clock's own** (DAWN-05), made at first use and kept in its database,
  never in a backup. The published default `dawnsetup` is no longer used (a `config.yaml` that still says so gets the
  generated one). From the hotspot only Wi-Fi can be set up: a device there may read, sign in and call
  `/api/wifi/connect`; other changes answer 403. Wrong PINs from the hotspot share one allowance of five a minute.
- **The WebSocket is for the pages this clock served** (DAWN-06). Browsers apply neither CORS nor the same-origin
  rule to a WebSocket, so any web page open on a device in the house could read the clock's state. `/ws` now checks
  `Origin`: it must be the host and port the socket itself is opened to, or be listed in `web.cors_origins`. (Not
  "any name of the clock": `localhost` and `10.42.0.1` are among those, and in a visitor's browser they are the
  visitor's own machine.) Clients that are not browsers send no `Origin` and are unaffected. A refused page is logged
  once in ten minutes, and no more than twenty such lines are written in ten minutes. Only the kiosk on the box
  counts as *the face* for the supervisor; a face page open elsewhere is `face-remote`.
- **The PIN is never sent back** (DAWN-07, DAWN-11). A PIN that is set reads `********` in `GET /api/config`, the YAML
  view, the answers to `PATCH` and `PUT`, and in backups; `********` coming in means "as it is", and is not accepted
  as a PIN itself. The reason a hand edit or a restore was refused no longer quotes the values it refused (the PIN
  could be among them). A new PIN signs every session out, and going back to an earlier PIN does not bring that PIN's
  sessions back. A wrong PIN or session cookie that is not ASCII is a wrong one (401), not an error (500).
- **A mistake in the file does not open the clock.** A section of `config.yaml` that fails validation at start-up
  runs on its defaults; for `web` that included the PIN, so one slip under `web:` (or a PIN written without quotes,
  which YAML reads as a number) started the clock with no PIN. The sign-in settings are now kept when the rest of the
  section is not, an unquoted PIN is the characters as they are written (`0123` is 0123, not the 83 YAML reads in
  it), and a PIN that cannot be read at all closes the control page until the file is corrected; the file keeps what
  its owner wrote until then, whatever else is saved. A PIN is not undone by `web:`, `auth:` or `pin:` being
  written a second time without one (YAML takes the last and says nothing). A file YAML cannot read at all (a tab, a
  quote left open) still runs on the defaults, but when it can be seen to set a PIN the control page is closed and
  nothing is saved over the file until it is corrected. Restoring a backup, or a `PUT` that does not mention the
  PIN, never removes it. `config.yaml` keeps the permissions it has when dawn-core rewrites it, the copy being
  written is closed to other accounts and is never a file left there by anyone else, and text holding one of the
  three characters YAML takes for line breaks (U+0085, U+2028, U+2029) is read back as it was written.
- **Every file starts the clock.** Reading `config.yaml` raised for a few files (`version: .inf`, a key that is a
  number, a few thousand levels of nesting, a directory in its place) and dawn-core did not start, and with it no
  alarm. They are reported like any other mistake in the file.
- **A reverse proxy on the box is not the kiosk** (DAWN-08). The kiosk needs no PIN because it connects from
  127.0.0.1; so does everything `tailscale serve`, Caddy or nginx on the clock passes on, for anyone. A request from
  127.0.0.1 that carries a proxy's headers (`X-Forwarded-*`, `Forwarded`, `X-Real-IP`, `Via`, `Tailscale-*`,
  `CF-Connecting-IP` and the like) now needs the PIN. See *Known limits*.
- **Streams are network streams, playlists stay in the media directory** (DAWN-13). A `url:` source must be
  `http`, `https`, `rtsp`, `rtmp(s)` or `mms`: mpv was handed anything, `file:///...` and plain paths included. A
  playlist name that is absolute or holds `..` finds nothing. An alarm with a refused source rings its backup chime,
  and Diagnostics says so beforehand (*Next alarm*).
- **The decoder's own web page is for the clock** (DAWN-09): `dawn-dab.service` allows only loopback traffic
  (`IPAddressDeny=any`, `IPAddressAllow=localhost`). welle-cli listens on every interface and has no login.
- **No framing** (DAWN-12): every answer, a 500 included, carries `X-Frame-Options: DENY`,
  `Content-Security-Policy: frame-ancestors 'none'`, `X-Content-Type-Options: nosniff` and
  `Referrer-Policy: same-origin`. Origins listed in `web.cors_origins` may frame (`frame-ancestors 'self' <origins>`).
- The station logo cache names its files after service ids only (DAWN-14); `GET /api/events` returns at most 1000
  rows (DAWN-21); `sudoers` no longer lists `systemctl is-active *`, which nothing used (DAWN-20).

### Changed
- *All options* shows the installer-only settings greyed out, with where to change them
  (`/etc/dawn/config.yaml` on the clock; dawn-core picks the change up by itself). Restoring a backup says which of
  them it left alone.
- The hotspot's password is on the clock's face and in its QR code, as before, but is no longer `dawnsetup`. To choose
  one, set `network.hotspot.password`.
- Everyone signed in with the PIN signs in once more after this update. A backup carries no PIN and restoring one
  never changes the PIN of the clock it is restored to (a backup made before 0.6.0 still brings the PIN it holds).
- A `config.yaml` or backup with a name, decoder arguments or an update branch the new rules refuse is still read, at
  start-up and when the file is edited while dawn-core runs: the name is cleaned, the other two go back to their
  defaults, and the log and Diagnostics say so until the file is corrected or a setting is saved.
- Requests that were accepted and are now refused. Through the API: a name with `"`, `\`, a control character or more
  than 63 characters, decoder arguments that are not plain words, an update branch that is not a plain branch name
  (`.hidden`, `a..b`), a DAB channel that is not a channel name (422); an installer-only setting (403); any change
  but Wi-Fi setup from the hotspot (403). Playing or saving a `url:` that is not `http`, `https`, `rtsp`, `rtmp(s)`
  or `mms` (400 when played, 422 when saved): that leaves out `udp://` and `rtp://`, which are network streams too.
- A web page on another origin that opens the WebSocket or shows the clock in a frame (a dashboard of your own) must
  be listed in `web.cors_origins`, as it already had to be to call the API. So must the clock's own address behind a
  proxy that changes the `Host` header (nginx, unless told `proxy_set_header Host $host;`).
- A new alarm or preset with a `url:` that is not a network stream is refused when it is saved (422, with the
  reason, which the alarm editor and the Radio page now show, keeping what was typed). One that is already stored
  can still be edited; to play a local file, put it in `audio.media_dir` and choose it as a playlist.
- Next and previous preset pass over a preset that cannot be played (a refused address, a playlist that is gone)
  instead of failing on it at every press. The sleep timer answers 400 with the reason, not 500, when what played
  last cannot be played.
- An SDR reached over the network (`rtl_tcp` in `dab.welle_args`) needs `IPAddressAllow=<its address>` added to
  `dawn-dab.service` (a drop-in under `/etc/systemd/system/dawn-dab.service.d/`).

### Known limits
- A forwarder on the clock that adds no header of its own (nginx with a bare `proxy_pass`, `socat`, `ssh -L`,
  `tailscale serve --tcp`) is still taken for the kiosk, and its visitors are not asked for the PIN. For nginx add
  `proxy_set_header X-Forwarded-For $remote_addr;`. Telling such a forwarder from the kiosk needs the kiosk to prove
  itself, which is a change to how the kiosk starts and is not in this release.
- Whoever has the hotspot's password can still move the clock to a Wi-Fi network of their own (that is what the
  hotspot is for); the password does not change by itself.
- The firewall on welle-cli's page relies on systemd's cgroup filter. On a kernel without it systemd only warns:
  `systemctl show dawn-dab -p IPAddressDeny` and a request to port 7979 from another machine tell.
- `config.yaml` and the database are still created readable by every account on the clock.
- Whoever may change settings (anyone on the network when no PIN is set, anyone signed in when one is) can set a new
  PIN without knowing the current one, and can read and set a hotspot password chosen in `network.hotspot.password`
  (the one the clock makes for itself is not in the configuration).
- A `config.yaml` that cannot be read at all, and in which no PIN can be seen, runs on the defaults as before.

### Not in this release
Reported, and left for later because they need the hardware or a design decision: who owns `/opt/dawn` and the
updater's files while root installs from them (DAWN-04b), Bluetooth pairing without a window (DAWN-10), the Wi-Fi
password on `nmcli`'s command line (DAWN-15), pinned build downloads (DAWN-16), chrony's SHM segment (DAWN-17), the
AirPlay metadata pipe (DAWN-18), systemd sandboxing for dawn-core (DAWN-19), the polkit rule (DAWN-20), a PIN asked
for at install time (DAWN-21), the vite advisory (DAWN-22).

## [0.5.0] - 2026-11-30

### Added
- **Alarms are managed on the clock itself.** A new **Alarms** tile, first in the menu sheet (with how many are on),
  opens alarm management over the face, from standby or while anything plays; Back returns to the clock exactly as
  it was. The list shows every alarm with its time (12- or 24-hour, as the clock), label, days, sound and volume;
  the next one is outlined and badged with when it rings; an alarm that is off stays listed, dimmed. Each row has a
  big on/off switch and a delete button that asks first. An empty clock offers *Add alarm*. The editor sets the time
  (arrows that run when held, am/pm), the days (*Every day*, *Weekdays*, *Weekends*, *Once* and each day), and,
  behind **Sound**, **Label** and **More**: a chime, a DAB+ station (presets first), a stream or playlist from the
  presets or the media folder, or *Last played*, with the volume, the fade-in and a **Test** ring; the label on an
  on-screen keyboard; snooze, skip next, light wake, public holidays, and under *Advanced* when it stops and when
  the chime takes over. Save says so only once dawn-core has written it; Cancel asks before dropping changes. A ring
  takes over (snooze and stop as ever) and leaves the edit as it was. It closes by itself after
  `inputs.alarms_timeout_s` (3 min) untouched.
- **The encoder works throughout it**: turn to move a highlight, push to select; on a value (hour, minute, volume,
  snooze...) push to set it by turning and push again to keep it and move on, hold to put it back; elsewhere a hold
  is Back. dawn-core forwards the knob to the face while alarm management is open (a `nav` message on the
  WebSocket) and takes it back for the volume, the next preset and the nap picker when it closes, when no face is
  connected, and whenever an alarm rings (push and hold snooze, the big button stops).
- **No edit overwrites another unseen.** Alarms carry a `version` (a fingerprint of their settings, in
  `GET /api/alarms`, the state's `alarms.items` and an `ETag`); `PUT` and `DELETE /api/alarms/{id}` honour
  `If-Match` and answer 412 with the alarm as it is now when someone else changed it meanwhile. The face shows a
  change made elsewhere as it happens and asks *Use theirs* or *Keep mine* on Save; an alarm deleted elsewhere can
  be saved as new. The control UI's alarm editor sends `If-Match` too and asks before replacing a change made on the
  clock. Requests without `If-Match` behave as before.
- `POST /api/face/alarms` (`{"open": bool}`) and `POST /api/face/alarms/activity`; `face.alarms_open` in the state.

### Changed
- The menu sheet has six tiles (Alarms first); on round panels they sit in two rows of three.
- While alarm management is open the face stays out of sleep mode and heat protection's dark screen, cool mode
  waits, and the screen is lit as after a tap.

## [0.4.1] - 2026-11-29

### Changed
- **AirPlay: no control bar; the player fills the space.** The ◀◀ ❚❚ ▶▶ buttons never reached the phone:
  shairport-sync in AirPlay 2 mode has no remote control and drops the commands silently. The bar is gone for
  AirPlay (Bluetooth and radio keep theirs), and the artwork, title, artist, device and progress are bigger, the
  title on up to two lines. Control AirPlay from the phone.

## [0.4.0] - 2026-11-29

### Added
- **Radio standby, all year** (`power.dab_standby`, Display → Cool mode → Radio standby): the DAB decoder stops after
  five minutes in which nothing uses the radio (no touch, controls or open control UI; no station, scan or DAB
  diagnostics page; AirPlay or Bluetooth playing does not count), whatever the weather. It runs again 15 minutes
  before any alarm on DAB or its light wake (`dab_standby_lead_minutes`), never stops while an alarm rings, is
  snoozed or light-waking, and still wakes for DAB time without NTP or GPS. *Radio on* from standby takes a few
  seconds. The bedtime readiness check now starts a decoder in standby (up to three minutes), tunes it to the
  alarm's station and checks it is on air, instead of skipping the check.
- **Heat protection** (`power.heat_protect`, on whatever cool mode says): after 30 s at 80 °C the screen goes black
  with the backlight off (a tap shows the sleep clock, a second tap the face; the backup alarm stays armed), the
  CPU is capped at 600 MHz, the radio stops unless a station is playing, and AirPlay and Bluetooth are stopped
  unless they stream. Alarms ring as usual, lit and uncapped. It ends after 10 minutes below 70 °C and the
  services start again. **The last resort, at 90 °C**: a warning on the face at once; after a minute, the busy
  services Dawn may restart are restarted (a stuck process can be the heat: the radio decoder, the face kiosk,
  dawn-timed, dawn-core itself, AirPlay, Bluetooth, GPS, chrony, PipeWire; found from `/proc`, by cgroup). **Dawn
  powers off, even during an alarm,** if it is still 90 °C 30 s later, if nothing restartable was busy, or if a
  restart failed (`poweroff_restart`, `poweroff_restart_wait_s`; one restart per half hour). The next start says
  when, how hot and why. Shown under Diagnostics → System → Heat protection (with the last
  seven days) and Display → Cool mode. New sudo rules let dawn-core stop and start shairport-sync and bluetooth.
- Without a light sensor the brightness follows the sun's height (`display.brightness.sun_fallback`): the day level
  with the sun 6° up, easing to the dimmest exactly at sunset (no step), up to a quarter dimmer by day under full
  cloud (`overcast_dim_percent`).

### Changed
- **Every alarm and nap stops an hour after it first sounds, snoozes included** (`max_ring_minutes`, now counted
  from the first sound, default and maximum 60; an alarm can stop sooner). A snooze no longer carries a ring past
  it, a ring carried on after a restart keeps its end, and the face's own backup alarm stops at the same time.
  Alarms on the old default of 30 minutes move to 60 once; config files move to version 2 (30 → 60).

### Fixed
- A light sensor that stops answering no longer leaves the brightness stuck at its last reading: after 5 s
  without a reading it is let go, and a missing sensor is looked for every minute, so one wired up later is
  found without a restart.
- install.sh flushes the journal into `/var/log/journal` at once, so the persistent journal works before the
  next reboot.
- Simulator: one unanswered poll of the fake decoder no longer counts as the stick unplugged (two in a row do).
  A single slow poll could leave the stick "missing" for a whole cool-mode pause, or keep resetting the stuck-decoder
  timer, and fail the browser tests now and then.
- Tests: the supervisor tests no longer hang on a Raspberry Pi (a `sudo systemctl start` still starting when the
  test's event loop closed).

## [0.3.1] - 2026-11-29

### Changed
- The night palette now waits for 21:45 every evening (`display.brightness.night_palette_from`, Display → Night
  palette → "Not before"). From sunset until then the face keeps its normal colours and background picture, but
  at the night brightness: the dimmest level without a light sensor, the room's level with one. A tap or a ring
  in that time is dim too (`sleep.wake_percent`), as at night. With a sensor, a dark room no longer brings the
  night palette by day either; it comes between 21:45 and sunrise when the room is dark. Switch "Not before"
  off for the old behaviour (from sunset, or whenever the room is dark).

## [0.3.0] - 2026-11-28

### Changed
- Time: NTP is now the primary source, GPS the fallback and DAB the last resort (GPS was `prefer trust`).
  Measured on the device, four NTP servers agreed to within a few ms while the u-blox 7 (NMEA, no PPS) read
  69–73 ms late, so the clock ran ~70 ms slow and chrony rejected the servers that were right. The pool
  carries `prefer` and `maxpoll 7`, so a dead network hands over to GPS within minutes. GPS SHM 0 gets
  `offset 0.070` (NMEA's lateness, measured against NTP) so the handover does not move the clock.
  **Takes effect after `install.sh` (it installs `deploy/chrony/chrony.conf`) and a chrony restart.**
- The simulator's fake chrony follows the same order (NTP, then GPS, then DAB).

### Added
- Diagnostics → Time: "GPS agrees with NTP" shows how far GPS reads from NTP with the configured `offset`
  applied, and spells out the `offset` to set when it is more than 20 ms out.
- Diagnostics → DAB radio:
  - "Interfering carrier": a single carrier inside the ensemble's block (≥ 30 dB above it) from welle's
    spectrum. A generic R820T stick was found putting one 64–100 dB high at 199.888 MHz on 8D (Canberra),
    where welle-cli could not find the frame and decoded nothing.
  - "Stick model": a generic RTL2832U TV stick is named as such (Dawn is built around the RTL-SDR Blog V4).
  - "Tuner frequency offset" also reports ppm and warns above 10 ppm (no TCXO; it drifts as the stick warms).
  - "Stick model" warns about an R828D stick whose EEPROM does not say RTLSDRBlog / Blog V4 (a clone): the
    rtl-sdr-blog driver only switches on its V4 handling for those strings.
- RTL-SDR Blog V4 support checked end to end (driver: the rtl-sdr-blog fork already installed; same USB id and
  gain table as before). Merged with 0.2.9's naming: the stick is named from its USB descriptors ("RTL-SDR Blog
  V4 (R828D)"), and the "Stick model" note uses the same rule (`hw.is_blog_v4`) as the name.
- Swapping or replugging the SDR stick restarts welle-cli within one heartbeat. Before, a welle-cli left running
  when its stick went away kept answering with no samples and DAB stayed dead until a reboot; presence was also
  only re-checked once a minute and the old stick's name stayed on show. A decoder that cool mode has stopped is
  left stopped (it opens the new stick when it starts).

### Fixed
- The core tests no longer read the status file of a dawn-timed running on the machine: on the clock itself the
  supervisor tests judged the real `/run/dawn-timed/status.json` stale against their jumping clock and failed.
- CI was red on main since 0.2.12: a dawn-timed test fed a 2026-10-05 sample that the new gross-error guard
  rejected against the CI runner's own RTC (set to today), and Playwright has no Chromium for `ubuntu-latest`
  (now 26.04), so the e2e job runs on `ubuntu-24.04`.

## [0.2.12] - 2026-11-22

Other hardening (robustness plan WP-H, H1 to H8). Each part stands alone.

### Fixed
- **Shutting down with an alarm pending** (H1). The hold-to-shutdown countdown on the face says "The 06:30 alarm will
  not ring while Dawn is off" when an alarm or nap is due within a day; `POST /api/system/shutdown` answers 409 naming
  the alarm unless the body is `{"confirm": true}` (Settings asks), and is refused while an alarm rings. On a Pi 5 the
  RTC is set to switch the clock on 10 minutes before that alarm ("Dawn will switch itself on at 06:20").
- **LAN security** (H5). Any web page opened on the Wi-Fi could shut the clock down or stop an alarm with a plain form
  post. Every non-GET `/api/*` request now needs `X-Dawn-Client: 1` (Dawn's pages send it; a cross-site form cannot,
  and a cross-site fetch with it is refused by CORS: `web.cors_origins` no longer honours `*`, now also ignored in
  older config files). Only Host names of the clock itself are served (localhost, its addresses, `<hostname>.local`,
  10.42.0.1 and the new `web.allowed_hosts`): anything else is 421, which stops DNS rebinding. At most 5 wrong PINs a
  minute from one address, then 60 s of 429. With a PIN set, the WebSocket needs the session cookie (except from the
  box itself). After joining a Wi-Fi network from Settings, Dawn offers to set a PIN.
- **The WebSocket fan-out** (H8) sends to every client at once, each with its own 2 s budget: one slow phone held the
  face's copy of a ring back by 2 s per broadcast.

### Added
- **Real-time clock** (H2): the installer looks for a DS3231 on I2C bus 1 (0x68), adds `dtoverlay=i2c-rtc,ds3231` and
  disables `fake-hwclock` (the package stays); *Diagnostics → Time sync* reports the RTC, or that after a power cut the
  time is unknown until DAB, GPS or the internet answers.
- **A gross-error guard on DAB time** (H3): dawn-timed rejects a sample more than a minute before the time
  `fake-hwclock` saved (or the RTC holds) or more than two years after it (a week rollover, a broken ensemble), counts
  them in its status and *Diagnostics → Time sync* shows them.
- **Logs that survive a reboot** (H4): a journald drop-in keeps the journal on the card (`Storage=persistent`, 64 MB,
  14 days), so `journalctl -b -1` shows the night that ended in a reboot; chrony logs `tracking` only (it wrote its
  measurements and statistics to the card all the time).
- **The evening readiness check** (H6): half an hour before bedtime (21:30 with sleep mode off) the next alarm due within
  14 hours is checked without disturbing anything (an output, PipeWire answering, its players, and for DAB the station
  on air, only when nobody is listening and never by retuning). The sleep clock, the standby strip and Home show
  "06:30 ✓" or "06:30 · will start on the chime: no DAB signal on 9A", so there is time to fix it before sleeping.
- **An optional outside heartbeat** (H7): `system.heartbeat_url` (off; nothing is sent unless set) is called every 5
  minutes with `?status=ok|fail&msg=…` (alarms alive, the next alarm, the count of problems), for a Healthchecks or
  Uptime Kuma push monitor that alerts a phone when the clock is unhealthy or dead.
- README: hardware recommendations (a GPIO piezo, a DS3231, the SDR outside the case, ventilation, the supply, a UPS).

## [0.2.11] - 2026-11-22

Cool mode (robustness plan WP-G).

### Added
- **Cool mode** (`power`, default `auto`): on hot days, while nothing much is happening, the Pi runs cooler. With the
  box idle for `idle_after_s` (5 minutes: no touch, controls, playback, ring, timer, open menu or open control UI),
  and in `auto` when it is summer (by hemisphere), a hot day is forecast (`hot_day_c`, 30 °C) or the SoC has been hot
  (`enter_temp_c` 65 °C for 5 minutes, back below 55 °C for 15), it:
  - stops the DAB decoder (`pause_dab`): the stick streams and welle-cli demodulates around the clock otherwise.
    It is running again `dab_wake_lead_minutes` (3) before any alarm on DAB starts its preparation (`last-played`
    resolving to DAB counts), whenever a station plays, a scan runs or the DAB diagnostics page is open, and, with no
    live NTP or GPS time, for a time-sync window every `dab_time_sync_every_h`;
  - caps the CPU at `cpu_max_mhz` (1000; 0 leaves it alone), lifted as soon as any alarm's preparation starts;
  - freezes the face's moving background and its marquees (`freeze_animations`, without changing the low-CPU
    setting), and drops the strip's backdrop blur;
  - reads the light sensor at `lux_sample_hz` (2 Hz), refreshes the audio sinks once a minute, and halves the
    supervisor's checks outside an alarm's preparation window; and caps the backlight if `max_backlight_percent` is set.
  Any activity ends it at once. *Display → Cool mode* sets Off / Auto / On and says what it is doing and why;
  *Diagnostics → System* has a cool-mode history next to the CPU temperature and the minutes in cool mode today.
- The interlocks: the alarm's preparation treats a paused decoder as "waking the radio" (a step under way, not a
  failure); "Radio on", a preset, a scan, a retune and the DAB diagnostics wake the decoder first; the supervisor leaves
  a decoder stopped on purpose alone while the cool-mode loop is alive (and restarts it as usual if that loop has died);
  Diagnostics reports a paused decoder as *off* ("Paused by cool mode") in the DAB tab and the time chain; the face's
  DAB dot says "paused (cool mode)". At dawn-core's start the plan is "not cool" and the decoder is started if it is
  not running. Nothing in cool mode touches the alarm engine, the ring, the face's backup alarm, the buzzer or the
  watchdog.
- `deploy/tmpfiles.d/dawn-cpufreq.conf` lets dawn-core write the CPU cap without sudo; `dawn-core.service` puts the
  full frequency back when it stops. New sudo rules: `systemctl stop dawn-dab` and `systemctl start dawn-dab`.

### Changed
- The throttling flags are read from `/sys/devices/platform/soc/soc:firmware/get_throttled` when it exists, instead
  of running `vcgencmd` every 5 s (every 30 s in cool mode when it has to).

## [0.2.10] - 2026-11-22

Safe software updates (robustness plan WP-F).

### Fixed
- **An update from the UI no longer kills itself part way through.** `dawn-update` ran as a child of dawn-core, in its
  cgroup, so `install.sh` restarting dawn-core killed the update too: the kiosk was never restarted onto the new
  bundle and the log never said "done". It now runs as its own unit, `dawn-update.service`; dawn-core writes the
  branch to `/var/lib/dawn/update.env`, starts it with `systemctl start --no-block dawn-update.service` (the one sudo
  rule for it; the direct `dawn-update` rule is gone) and follows `/var/log/dawn-update.log`, picking it up again
  after the update restarts it.
- **A web build that fails no longer leaves the face blank.** Vite emptied `web/dist` before writing, so a failed or
  OOM-killed build (likely on a Zero 2 W) left no face at the next kiosk restart, and no face backup alarm with it.
  The build goes to `web/dist.new` (`deploy/build-web.sh`) and is swapped in only when both pages are there; the old
  bundle is kept as `web/dist.old`.
- **A bad update is rolled back.** After restarting dawn-core, `dawn-update` waits up to 120 s for `/api/health` to
  report the new version with its alarm engine alive; if it does not, or anything fails after the merge, it puts back
  the old commit, the old web bundle and the old Python packages, restarts dawn-core and the face, logs
  "ROLLED BACK" and writes `/var/lib/dawn/update-result.json`. dawn-core shows the result at its next start (a face
  toast, *Settings → Software update*, *Diagnostics → System → Software update*).

### Changed
- Restart order: `dawn-timed` and `dawn-dab`, then `dawn-core` (healthy first), then `dawn-face` last so the kiosk
  loads the new bundle. `install.sh --no-restart` installs without restarting anything.
- **No updates near an alarm**: `POST /api/system/update` answers 409 while a ring, snooze or nap is on, or when the
  next alarm (or its light wake) is within `system.update_quiet_minutes` (60); Settings says why.
- `install.sh --update` skips apt when the package list is the one installed last time
  (`/var/lib/dawn/apt-pkgs.sha256`), so a network-dependent step cannot fail an update after the code has moved.

## [0.2.9] - 2026-11-22

DAB and the RTL-SDR Blog V4 (robustness plan WP-E).

### Fixed
- **A decoder that answers but decodes nothing is recovered.** When the stick stops delivering samples, welle-cli
  keeps answering HTTP but never syncs (and its OFDM thread busy-waits, costing CPU and heat); the supervisor only
  restarted a welle-cli that stopped answering. Now, with no sync for `dab.no_sync_restart_s` (180 s) on a channel a
  scan found at 6 dB or better, no scan running and no DAB alarm ringing or snoozed, the decoder is restarted
  (reason "no sync", with the usual backoff). After three such restarts in a row with the stick still on the bus, the
  stick is re-enumerated on USB by a new root helper, `dawn-usb-reset` (no arguments, RTL2832U ids only, one exact
  sudoers line); if that does not bring sync back within three minutes, *Diagnostics → DAB radio* says to replug the
  stick and check the supply, with the under-voltage history when the Pi has seen any.
- An alarm's preparation restarts a decoder that answers on the right channel but has no sync (on a channel scanned
  good) once, after two checks 30 s apart, and treats it as a step under way ("restarting the decoder") rather than a
  failure, so the preparation window can bring the station back before the ring would start on the chime. A ring
  restarts the decoder once when it is unreachable, or when it answers but has had no sync for 20 s on such a channel.
- The boot-time `rtl_test -t` raced welle-cli for the stick. The stick is now named from sysfs alone ("RTL-SDR Blog V4
  (R828D)" from its USB strings), welle-cli's own name for it is preferred once it answers, and `rtl_test` only runs
  when the decoder is not.
- An alarm-time decoder restart could take 90 s (the unit's default stop timeout). `dawn-dab.service` stops in 10 s
  (`TimeoutStopSec=10`) and dawn-core gives a restart 30 s.
- The installer wrote the DVB driver blacklist only when it built librtlsdr, so an install that found the library
  already there never got it; it is written on every run and the modules are unloaded. A welle-cli that links the
  distro librtlsdr instead of the RTL-SDR Blog one (built before it, so no V4 support) is rebuilt once, and a warning
  is written for *Diagnostics → DAB radio* if it still does; welle is also rebuilt whenever the library is. A failed
  `cmake`, `make` or `install` inside the build functions now stops that build (they run under `|| echo WARNING`, which
  turns `set -e` off inside them).

### Changed
- rtl-sdr-blog and welle.io are built from pinned releases (`RTLSDR_REF=v1.3.6`, `WELLE_REF=v2.7`, overridable)
  instead of a moving master; what was built is in `/usr/local/share/dawn/versions.json` and under *Diagnostics → DAB
  radio → Built from*.
- `dawn-dab.service`: `RestartSec=2` with `RestartSteps=6`/`RestartMaxDelaySec=60` (backs off to a minute on systemd
  254+, ignored on Bookworm), `MemoryMax=400M` (measure on the device and adjust), `OOMScoreAdjust=300`.
- dawn-timed backs off from 2 s to 30 s while welle-cli does not answer, and starts over when it does.
- The udev hot-plug restart covers `0bda:2832` sticks too.

### Added
- `dab_drop` events when the stick leaves the bus or sync is lost for more than a minute after it was there, with the
  SoC temperature, the throttling flags and the channel; *Diagnostics → DAB radio → Last 24 hours* lists them.
- `dab.no_sync_restart_s`. Simulator: an *SDR zombie* toggle (welle answers, no samples).

## [0.2.8] - 2026-11-22

Watchdog coverage (robustness plan WP-D).

### Added
- **Every loop inside dawn-core is watched** (`dawn_core/liveness.py`), not only the alarm engine: the state pump, the
  display loop, the face and timer ticks, audio, DAB, the supervisor, the chrony poll, network, weather, Diagnostics
  and the input pump. A loop that died or stopped making passes is restarted on the next heartbeat, then 5 s, 30 s and
  120 s apart, each a `supervisor_repair` ("dawn-core: display-loop") under *Diagnostics → System → Self-repair*. If
  one that the alarms or the face depend on (alarm engine, state pump, display loop, face tick, timers tick) is still
  dead after that, the systemd watchdog is held back, as it was for the engine alone, so systemd restarts dawn-core
  and the saved ring carries on. `alarms.engine_alive` (and `alarms_alive` in `/api/health`) now means every one of
  those loops is alive, so the face's own backup alarm trusts it too. `/api/health` lists `loops_dead`, and
  *Diagnostics → System → Background loops* names any loop that is down. With `system.supervisor.enabled: false`
  nothing is restarted and a dead gating loop starves the watchdog at once.
- dawn-timed tells systemd it is up and alive (`Type=notify`, `WatchdogSec=60`): a dawn-timed hung on a socket is
  restarted by systemd itself.
- The face's 15 s ping carries how long ago the page last drew a frame; a kiosk whose page still runs JavaScript but
  draws nothing for a minute (a stuck compositor or GPU: a frozen screen) is restarted after `face_absent_s`.
- **The kiosk is refreshed once a day** (`system.supervisor.face_recycle_at`, 03:30) at the first quiet moment: on
  Standby or the sleep clock, nothing playing, ringing or counting down, no alarm or light wake in the next hour, and
  the kiosk up for six hours. A day without a quiet moment in the two hours after is skipped.
- A chronyd that no longer answers `chronyc` (four polls in a row) is restarted, and so is a gpsd that is connected but
  has sent no position report for two minutes while a receiver is fitted.
- `system.supervisor.wifi_driver_recovery` (off by default): with a saved Wi-Fi network and wlan0 missing or
  `unavailable` for 10 minutes, NetworkManager is restarted, twice at most; then *Diagnostics → Network* suggests a
  reboot. It never reboots by itself.
- `POST /api/debug/cancel/<loop>` cancels a watched loop, for the on-device check; it exists only with `DAWN_DEBUG=1`.

### Changed
- `dawn-core.service`: `OOMScoreAdjust=-800`, `LimitCORE=0`, `TimeoutStopSec=45`; dawn-core stops its services
  within 35 s overall (10 s each at most) instead of 10 s per service. `dawn-face.service`: `OOMScoreAdjust=500`.
- chrony and gpsd get drop-ins with `Restart=always` and `StartLimitIntervalSec=0`: their stock units left them down
  after a clean exit.
- The kiosk runs Chromium with its own profile (`~/.config/dawn-face`, taken over from Chromium's default profile on
  the first run so the face's backup-alarm memory is kept) and clears a stale single-instance lock before starting:
  after a hostname change Chromium could refuse its profile and the face stayed black.

## [0.2.7] - 2026-11-22

Timers and background tasks (robustness plan WP-C).

### Fixed
- A nap timer could vanish: it cleared its saved state before asking for the ring, so a ring that would not start
  lost the nap without a trace. The nap stays saved until the ring has started, a failure is retried every 5 s up to
  three times (`nap_ring_failed` events), and after that the backup tone is sounded directly with the face beeping
  along, as a ring does when the audio arbiter fails it; stop and snooze end it.
- A sleep-timer fade step that failed (a hung PipeWire) ended the fade before the sleep source was stopped, so the
  radio played all night. Each fade step is on its own, and stopping the source and putting the volume back always
  happen, each bounded to 10 s.
- Nap, snooze and sleep countdowns ran on the monotonic clock but were shown and saved in wall time, so a clock step
  (chrony at boot) showed the wrong countdown. They are kept as monotonic deadlines and what is shown or saved is
  derived from them. A new clock watch notices the wall clock jumping against the monotonic one (more than 2 s), logs
  a `clock_step` event with the step and puts the right countdowns on the face at once.
- dawn-timed's status and the face's heartbeat were judged against the wall clock, so a clock step could restart a
  healthy dawn-timed or kiosk. The supervisor now measures how long dawn-timed's `updated_at` has stayed the same on
  its own monotonic clock, and the WebSocket hub's `last_seen` is monotonic.
- Fire-and-forget tasks (weather refresh, the update, the test tone, Bluetooth discoverable, two change callbacks) were
  held by nobody, so Python could collect them part way through, and their exceptions were never logged.
- A snooze stuck behind volume steps: the input pump handled every encoder detent in turn, so twenty detents queued
  behind a hung `wpctl` held up a push for minutes. Consecutive detents are added up into one volume change on a
  worker of its own, and every input is given 10 s.

### Changed
- The alarm engine keeps the alarm table and the leave date in memory instead of reading them several times a second
  on the event loop (the leave date was read once per alarm per pass): every write re-reads at once, otherwise they
  are read again every 30 s, so an edit to `dawn.db` from outside is seen within 30 s. Measured on a laptop with 12
  alarms: 6.0 ms of event-loop time per second down to 0.5 ms.

### Added
- `dawn_core.tasks.spawn()`: holds a task until it ends and logs its failure with its name; the last 20 failures are
  `system.task_failures` and a *Diagnostics → System → Background tasks* row. ruff's RUF006 now fails new dangling
  tasks.

## [0.2.6] - 2026-11-22

GPS is optional now: a box without a module never shows GPS as a problem.

### Changed
- GPS presence is tracked as `time_sources.gps.presence`: **present** (a u-blox receiver on USB, `/dev/gps0`, a
  device gpsd has activated, or NMEA the serial reader parsed in the last 30 s), **missing** (seen within
  `time_sources.gps.forget_after_days`, 14, and gone now), **absent** (none fitted, or forgotten) or **off**. A bare
  `/dev/ttyACM0` is not evidence, and neither is a connection to gpsd (it is socket-activated, so it answers with no
  receiver). It is looked at every 30 s and at once when gpsd reports a device change; a change is a `gps_presence`
  event.
- Without a module, Diagnostics shows one *GPS receiver* check with the new status **not fitted** (a hollow yellow
  ring and the word, its own colour well clear of the warning amber) instead of a red ✕, the Time sync tab shows
  "Not in use: no GPS module" instead of "No GPS fix" and a shared-memory warning, and nothing about GPS reaches the
  Home card or *Needs attention*. The face's GPS dot is a hollow yellow ring (`title="no GPS module"`); with GPS
  switched off it is hidden. A receiver that was there and has gone is **missing**: an amber warning with *Restart
  gpsd* and the new *Forget the GPS module* fix (`gps.forget`). `time_sources.gps.required: true` makes either a
  fault.
- Settings → Location shows the GPS state; its switches (*Use GPS for time and location*, *Prefer GPS position*)
  appear once a module has been seen. Status reads "No GPS module", "Missing", "No fix", "2D fix" or "3D fix".
- chrony: the GPS refclock is `prefer` without `trust`, so a NMEA-only receiver with a bad week or date cannot override
  NTP and DAB. Re-run the installer (or `dawn-update`) to install the new `chrony.conf`.
- `time_sources.gps.source: auto` is re-checked every 5 minutes while on the serial reader, and moves to gpsd when it
  answers, so two readers never share one tty.

### Added
- `time_sources.gps.required`, `time_sources.gps.forget_after_days`; `presence` and `last_seen_at` in the GPS state.
- Simulator: the fake gpsd sends gpsd's hot-plug `DEVICE` messages when the receiver is plugged in or pulled out.

## [0.2.5] - 2026-11-22

The first of the robustness work packages planned from the review of 0.2.4: a Wi-Fi drop no longer latches the
setup hotspot.

### Fixed
- A Wi-Fi drop of 45 s (a router rebooting at 3 am) started the setup hotspot, and while wlan0 was the access point
  the clock could never see its network again: it stayed off the home Wi-Fi (no NTP, weather, AirPlay or control UI)
  until someone stepped in, and the bedside face showed a full-screen "Connect to set up" page with a white QR code
  all night. A box with a saved Wi-Fi network now waits `network.hotspot.configured_wait_s` (15 minutes) before
  starting the hotspot, and while it is up looks for the saved network every `network.hotspot.retry_every_s`
  (3 minutes): it drops the hotspot, rescans, joins the network if it is in view and puts the hotspot back if not,
  never while a phone is connected to the hotspot. Each look is a `hotspot_retry` event. A box that was never set up
  behaves as before (hotspot after 45 s, full Setup screen).
- On a box with a saved network the hotspot is a notice, not a takeover: the face keeps Standby or the sleep clock
  and shows a small "No Wi-Fi · setup: Dawn-XXXX" chip in the standby strip and under the sleep clock. Tapping the
  chip opens the Setup screen for `inputs.touch_menu_timeout_s`; at night its QR code is drawn on a dim amber card
  instead of white.
- A wired network with its cable plugged in counts as a network, so it never starts the hotspot.

### Added
- `network.hotspot.configured_wait_s` and `network.hotspot.retry_every_s`; `system.network.wifi_configured` and
  `face.setup_open` in the state; `POST /api/face/setup`.
- The installer adds `iw` (to see whether a phone is on the hotspot).
- Simulator: *Wi-Fi saved* and *Phone on hotspot* toggles; while the simulated hotspot is up the network reads as
  offline, as it does on the Pi.

## [0.2.4] - 2026-10-25

Fixes from the second reliability assessment in `docs/RELIABILITY-ASSESSMENT.md`; the tests and soak tools behind it
are in `docs/reliability/`.

### Fixed
- An alarm whose `last_fired_occurrence` had no time-zone offset (a hand edit of the database, an edited backup)
  was listed as armed with a next time on the face and in the UI but skipped by the engine on every tick, with one
  log line as the only sign. A stamp without a zone now counts as the clock's local time, and a row the engine cannot
  evaluate at all is shown as broken (`problem` on the alarm, a red note under Alarms, a failing Diagnostics row)
  instead of as scheduled, and is never the next alarm.
- A sleep timer whose fade overlapped an alarm's ring made the ramp stop at the bedtime listening volume: the fade's
  own steps looked like the knob. Only a change by hand (the knob, the face, the web) ends the ramp now; a fade ends
  as soon as an alarm rings and hands the ring the volume from before the fade to put back afterwards.
- A preparation that hung (a `systemctl restart dawn-dab` that never returned) blocked every later preparation for
  the life of the process. A check is given up on after 150 s, and the decoder restart itself after 90 s.
- `missed_grace_minutes: 0` made every alarm a miss, since the tick always lands a second or more past the minute.
  The window counts whole minutes now: 0 means within the alarm's own minute, 10 up to ten minutes and 59 seconds.
- The last-resort read-only open of the database (`immutable`) does not read SQLite's write-ahead log; with one
  present beside the file, dawn-core now says that changes since the last checkpoint are missing (*Diagnostics →
  System → Database*) and treats its alarms as unreliable, so the face rings from what it last heard.
- `dawn-airplay-name` and `dawn-set-hostname` are given 60 s instead of being waited on for ever.
- CI: three supervisor tests added in 0.2.3 imported a helper as `tests.test_supervisor`, which only resolves under
  `python -m pytest`; the tests directory is on pytest's path now, so the plain `pytest` that CI runs passes too.

## [0.2.3] - 2026-10-24

Fixes from the reliability assessment in `docs/RELIABILITY-ASSESSMENT.md` (what could keep an alarm from
ringing on a clock that runs for months).

### Fixed
- An mpv that died mid-ring was still reported as "audio flowing" when PipeWire was not the audio backend (the
  ALSA fallback, used exactly when PipeWire is what broke), so the alarm's ladder never climbed and the alarm
  stayed silent. A player whose process is gone or whose IPC socket closed now counts as not playing, what it
  last reported is forgotten, and the arbiter is told; the ring's watchdog then hears silence and moves on to the
  chime or the backup tone.
- Every play, preset change and ring added a listener to its mpv player that was never removed, so each mpv
  event re-published the whole state once per past play; on a clock that runs for months this grew into
  thousands of publishes on the event loop. A source that stops lets go of its player.
- A backup-tone player that hung (a PipeWire that is running but answers no client) was counted as sounding for
  ever, and the chain never reached `aplay` on the raw sound card. A player still running 10 s past the end of
  its 5 s file is killed, goes last for two minutes, and the next player is tried.
- Helper commands that timed out (`pw-dump` once a second during a ring, `wpctl`, `chronyc`, `nmcli`,
  `systemctl`, `journalctl`, `git`) were left running. They are killed.
- An alarm engine whose tick raised every time still fed the systemd watchdog and `/api/health` still said ok,
  so neither systemd nor the face's backup alarm stepped in. A tick that fails is no longer a tick: the watchdog
  is held back, `alarms.engine_alive` in the state and `alarms_alive` in `/api/health` go false, and the face
  treats such a core as down and rings by itself ("backup alarm · Dawn is not keeping time").
- The event log (`alarm_fire`, `alarm_missed`, self-repairs, scans...) grew for ever. It is pruned to
  `diagnostics.events_days` (90) at start and once an hour, with the Diagnostics history.
- A station or preset picked while an alarm rang (queued behind it) came back silent once the alarm stopped:
  its player was un-paused with nothing loaded. A source that was never started is started when its turn comes.

### Added
- Self-repair restarts the dawn user's `pipewire` when `wpctl status` has timed out on three checks in a row
  (45 s): a PipeWire that systemd sees as healthy but that answers nothing, so no sound and no way to tell.

## [0.2.2] - 2026-10-10

### Added
- **Self-repair** (`system.supervisor`, on by default): dawn-core checks the programs it depends on every 15 s
  and restarts what systemd cannot see is broken: the face kiosk when no face has connected or its page has
  stopped sending its heartbeat for 150 s (a blank, "can't reach" or frozen Chromium), the DAB decoder when it
  runs but has not answered for 45 s with the stick in (never while an alarm rings on the radio), the PipeWire
  session services when failed (then the sink, volume and filter chain are set again), dawn-timed when its
  status file is 5 minutes stale, any enabled unit left `failed` and Dawn's own units seen stopped for 30 s.
  Parts of dawn-core that could not start at boot (PipeWire tools not answering in time, bluetoothd or a GPIO
  chip late) are started again after 1, 2, 4… minutes. Restarts wait for the problem to be seen for a while,
  back off (60 s doubling to 30 min) while the same thing keeps breaking, are logged as `supervisor_repair`
  events and listed under *Diagnostics → System → Self-repair*; *Status → Hardware → Services* shows every
  unit's state. The sudoers allow-list gains `systemctl restart` for bluetooth, nqptp, avahi-daemon and
  NetworkManager; `dawn-timed.service` gets `StartLimitIntervalSec=0`.
- The face sends a ping over its WebSocket every 15 s, so core can tell a live kiosk from a frozen one.

### Fixed
- A database that could not be opened at boot (an SD card gone read-only before the restart, or a corrupt
  file) crash-looped dawn-core and left only the face's own backup alarm. It now opens the file read-only
  (alarms ring as saved; nothing can be kept) and, failing that, runs on an empty in-memory database and says
  so (`alarms.degraded`, *Diagnostics → System → Database*); the face then keeps the last alarm it heard of
  and rings by itself at its time ("backup alarm · Dawn cannot read its alarms").
- A `config.yaml` that fails validation (a hand edit, a key from another version) crash-looped dawn-core at
  boot. The sections that validate are used, the rest fall back to their defaults, and the error shows under
  *Diagnostics → System → Configuration* (a rejected hot reload shows there too; it was only logged before).
  `dawn-core --check` exits 1 on an invalid file.
- Diagnostics no longer counts the supervisor's decoder restarts as "an alarm found DAB not working".

## [0.2.1] - 2026-10-10

### Fixed
- Control UI: selected buttons now look selected. The alarm editor's repeat and day chips highlight (tinted
  fill and accent outline) as you tap them, and the Light wake row keeps its minutes box small instead of
  stretching across the row and squashing the toggle. The theme's own styles (`.chip`, `.btn`, `.card`,
  `.switch`, form inputs) now sit in Tailwind's `base` / `components` layers; unlayered, they had beaten
  every utility class put on the same element, so per-use colours and widths were silently ignored. The
  same fix brings back the coloured status chips (time sync, night/sleep), the ringing card's accent
  border, the red Delete button and the set widths of inputs and selects.

## [0.2.0] - 2026-10-10

From this release every PR raises the version (`python scripts/version.py bump X.Y.Z`) and adds a section
here; CI fails a PR whose version is not higher than `main`'s or whose version files disagree.

### Changed
- DAB: a station on another ensemble tunes in the background (never under the audio arbiter's lock). Now
  playing shows "Tuning to 9C…" until welle syncs, then it plays, or fails with "No DAB signal on 9C after
  45 s". `dab.sync_timeout_s` defaults to 45 s (was 12 s; weak ensembles took 5–32 s to lock). A station
  pressed again while it tunes no longer retunes welle, which restarted its sync search.
- Software update: `install.sh` and `dawn-update` give `/opt/dawn` the GitHub remote when it has none
  (`DAWN_REPO`, default `https://github.com/tunlezah/dawn.git`); npm and pip caches move to
  `/var/cache/dawn`, since dawn's home is read-only under dawn-core (`ProtectHome=read-only`) where updates run.
- `dawn-update` logs the version it updated to; `DAWN_UPDATE_LOG` overrides its log file (tests).
- The standby scene follows the forecast for the hour coming up instead of the last reading,
  and changes on the hour by itself. Core asks Open-Meteo for two days of hourly weather, cloud,
  rain, wind and visibility and publishes the next 24 hours as `weather.hours`. New looks:
  mostly cloudy, drizzle, heavy rain, thunderstorms with lightning, hail, wind, frost, heat haze
  and smoke, a moon in its real phase crossing the night sky, and Australian seasons south of
  the equator. Clouds drift with the wind and rain or snow falls at its slant, on composited layers
  (cheap on the Pi; frozen in low-CPU mode); the hills shift a few pixels over the day against
  burn-in. The simulator's forecast changes every hour. Demo URLs take `wind`, `cloud`, `rain` and `vis`.
- Alarms: new options `alarm_defaults.buzzer_after_s`, `prepare_minutes` and `buzzer.gpio_pin` /
  `gpio_active_high`; the installer adds `alsa-utils` (`aplay` for the backup tone);
  `dawn-core.service` sets `StartLimitIntervalSec=0` and keeps `/run/dawn` across restarts
  (`RuntimeDirectoryPreserve=yes`); the systemd watchdog is fed only while the alarm engine ticks. While ringing, any press of the big button stops (no shutdown countdown) and the
  encoder hold snoozes; the screen lights as for a tap. A test ring while an alarm rings answers 409, and
  so do scans into a DAB alarm and retunes or decoder restarts while one rings. Unit tests no longer
  reach a simulator left running.
- `dab.welle_args` defaults to `-w 8000` (decode on demand); bad `-C`/`-P` combinations are
  dropped from existing configs too, and `dab.gain` is sent to welle-cli as the R820T/R828D
  gain-table index it expects.
- The *Display* background switch now says it covers Standby and the ambient clock (never sleep
  mode or the night palette).
- New sudo rules, exact command lines only: restart gpsd and chrony, `chronyc -n -c
  selectdata`/`ntpdata`, `chronyc burst 4/4`.
- README and setup screen give the control UI's real address, `http://dawn.local:8080/`
  (setup hotspot: `http://10.42.0.1:8080/`): nothing listens on port 80.
- Reference hardware is final: Pimoroni Audio Amp SHIM (MAX98357A I2S, mono) driving a
  Dayton PC68-4 2.5" 4 Ω driver replaces the USB DAC, MAX9744 amp and 12 V supply, so the
  clock runs from one 5 V USB-C supply; Adafruit 377 bare encoder instead of a KY-040;
  no big button. README hardware table and pin map, the *About* wiring list and the
  *Audio* page are updated.
- `install.sh --audio hifiberry` now writes `dtparam=audio=off`, `dtoverlay=hifiberry-dac`
  and `gpio=25=op,dh`, installs the mono filter chain, adds a WirePlumber rule that keeps
  ALSA sinks running when idle (no MAX98357A pop) and pins the I2S amp
  (`audio.pinned_sink: hifiberry`). `--update` keeps an existing I2S set-up. The managed
  `config.txt` block starts with `[all]`.
- The Waveshare DSI panel overlay is `vc4-kms-dsi-7inch` (the 43H 4.3" panel presents as
  the official 7" display) instead of `vc4-kms-dsi-waveshare-panel,4_3_inch`.
- `inputs.big_button.enabled` defaults to `false`.
- `audio.pinned_sink` also accepts a sink kind (`hifiberry`, `usb`, …); a missing pinned
  sink is logged once instead of every refresh.
- Touch-only operation: the encoder and big button are now optional. The face
  menu is a bottom sheet over the player (the clock and what is playing stay
  visible) with Presets · Nap · Sleep · Brightness · Standby and a volume
  slider; from standby the Standby tile reads *Radio on* and plays the first
  preset. The Standby tile sends the button's own down/up events, so a tap is
  the short press and a 3 s hold is the same shutdown countdown. While ringing,
  hold the screen 2 s to stop (a tap still snoozes). A tap outside the sheet
  closes it; a finger on the slider or a tile holds it open past the auto-close
  timeout (`POST /api/face/menu/activity`). The control bar no longer carries
  − 🔊 +: volume pops up with the sheet instead of being always on, and the
  volume overlay is suppressed while the sheet is open.
- Face redesign as one coherent design system (800×480 first, vmin-scaled):
  a fixed header slot (mode + live dot + DAB signal bars left, clock right), a
  40/60 artwork/identity layout, three explicit levels of type (primary near-
  white, secondary muted blue-grey, tertiary faint), barely-raised cards with a
  ~20 px radius and hairline dividers, and a persistent bottom control bar.
  AirPlay/Bluetooth get ◀◀ ❚❚ ▶▶, radio gets previous preset / ☆ star / next
  preset; both get − volume +. The DAB screen shows ensemble, programme type,
  codec/bitrate, DLS and a technical line (channel, Band III frequency,
  ensemble). Standby is an ambient clock with date, place + weather, next alarm
  and a status strip (time sources or now playing · alarm · volume). Menu tiles
  use SVG icons instead of emoji. Round layout restyled to match.
- Face screenshots are rendered at full brightness (the sim's HDMI software
  dimmer no longer greys the docs renders); new renders for AirPlay, ambient,
  presets and the round player, plus a 2×2 board for the README.

### Added
- **Alarms that always ring.** A third rung after the chime, the **backup tone**: beeps generated by core
  and played without mpv by `pw-play`, `paplay`, `aplay` or `aplay` straight on a sound card, whichever
  works (`alarm_defaults.buzzer_after_s`, 8 s after the chime goes unheard). The face beeps along through
  Chromium, and an optional active piezo on a GPIO pin (`alarm_defaults.buzzer.gpio_pin`, e.g. GPIO26)
  sounds with it. Every rung is watched for audio, including the chime, and audio that stops mid-ring
  (10 s) moves on too.
- **Alarm preparation** (`alarm_defaults.prepare_minutes`, 5): minutes before each alarm its players are
  started, a DAB station is tuned and checked for sync and on air, a running scan is stopped and new
  scans are refused; what will not play is known in advance and the ring starts on the chime at once.
  Shown on the next-alarm card and under *Diagnostics → Audio → Alarms*.
- **The face rings by itself** when dawn-core does not answer at alarm time (no state and no
  `/api/health`), from the last alarm and ring it heard: tap snoozes, a 2 s hold stops, on the face.
- Rings and snoozes in progress, and nap timers, carry on after a restart of dawn-core (crash, watchdog,
  update).
- Diagnostics: the next alarm's preparation, rings that needed the backup tone, missed alarms and rings
  carried over a restart (*Audio → Alarms*); failed database writes (*System*).
- **Diagnostics** page (`/diagnostics`; under *More* on a phone, with a badge, and a banner on
  *Home* when something fails). Every place a fault can sit is checked and explained, problems
  first, each with what to do and a one-tap fix where one exists. Tabs:
  - *DAB radio*: live SNR (meter and a two-minute trace, once a second), FIC CRC errors per
    minute, frequency correction, tuner gain, the frame counter's age; the spectrum, the
    null-symbol spectrum (interference), the impulse response and the symbol-phase histogram
    from welle-cli; per-station frame/Reed-Solomon/AAC error rates; transmitters heard (TII);
    tune a channel, fixed gain or AGC, rescan, restart the decoder; welle-cli's arguments and
    messages.
  - *GPS*: fix, satellites used and strong, HDOP, a sky plot and the signal per satellite,
    receiver/gpsd facts, how late the time report arrives (TOFF); restart gpsd.
  - *Time sync*: chrony's tracking; the GPS → chrony, DAB → chrony and Network → chrony chains
    followed step by step with chrony's own reason when a source is not used; sources with
    state, reach, spread and options; dawn-timed's status; the NTP shared-memory segments;
    poll all sources, restart chrony or dawn-timed.
  - *Network*, *Audio & devices* (audio, AirPlay, Bluetooth, display, knob, weather) and
    *System* (services, power and throttling, temperature, disk, recent errors, logs).
  - A week of history per area (one SQLite row a minute: average, minimum and maximum) with
    the events that matter to it (decoder restarts, scans, fixes, alarms, sleep mode).
  - API: `GET /api/diag`, `POST /api/diag/run`, `GET /api/diag/live/{dab,gps}`,
    `GET /api/diag/dab/plot/{spectrum,nullspectrum,impulseresponse,constellation}`,
    `GET /api/diag/history`, `GET /api/diag/events`, `POST /api/diag/action/{id}`.
    Config: `diagnostics.history_days`, `check_interval_s`, `timed_status_file`.
  - dawn-timed writes `/run/dawn-timed/status.json`.
- **Sleep mode** (`display.sleep`): in Standby the face becomes the clock alone, small and deep
  amber on black at the backlight floor, with the next alarm and a weather icon underneath; it
  fades to a new place every `jump_every_s` (120 s). It starts at the bedtime (`start`, 22:30)
  or when the room goes dark (below `dark_lux` for `dark_after_s`), each on its own switch, and
  ends at the morning time (`end`, 06:30), `alarm_lead_minutes` before the next alarm or its
  light wake, or when the room gets bright, whichever comes first; anything ringing ends it.
  Playing audio stays on screen until it stops. A tap shows the full face for
  `inputs.standby_wake_s` at `wake_percent` (15 %, also used for a tap in the night palette
  instead of 100 %). `screen_off` turns the backlight off on a black screen; a tap then shows
  the sleep clock for 10 s. *Display → Sleep mode* sets all of it and has Sleep now / Wake now
  (`POST /api/display/sleep`). Transitions are logged as `sleep_mode` events.
- **Burn-in protection** (`display.burn_in`): the face's foreground drifts within ±8 × 6 px
  (pixel orbit), the Standby status strip fades after `strip_autohide_s` without a touch and
  comes back on a tap or a change worth seeing, and the background's hills, trees and stars
  are drawn from the date (`scene_daily`).
- Simulator: DAB SNR, GPS signal, Wi-Fi level, GPS plugged and failed-service controls on the
  hub; a fake welle-cli that follows upstream (nested labels, on-demand decoding, error
  counters driven by the SNR, plot endpoints, TII).
- Mono filter chain (`deploy/pipewire/dawn-eq-mono.conf`): (L+R)/2 to both I2S channels.
  Both chains gain a 2nd-order high-pass, `audio.eq.highpass_hz` (default 110 Hz, null =
  off), which stays in when the tone controls are off.
- `audio.eq.bass_max_db` (default 0): bass can be cut, not boosted, unless raised.
- `audio.output_ceiling_percent`: the hardware sink level at volume 100, applied to every
  volume path (controls, alarm ramps, chimes, sleep fade). Lowering `audio.max_volume`
  below the current volume now clamps it straight away.
- `display.rotation` is applied by the installer (kernel `video=…,rotate=` and a libinput
  touch calibration matrix).
- *Status → Hardware → Power and throttling*: `vcgencmd get_throttled` flags (state
  `system.throttled`, `system.throttle_flags`); changes are logged.
- Tests for the hardware profile: volume ceiling, alarm limits, EQ limits, pinning by kind,
  throttle parsing, and the encoder on gpiozero mock pins (pull-ups, one step per detent,
  invert, switch, no phantom button). `gpiozero` joins the dev dependencies.
- Scenic standby background (`display.scene`, default on): a procedural SVG
  scene behind the ambient clock, composed from the time of day relative to the
  weather feed's sunrise/sunset (night, dawn, day, dusk sky), the weather icon
  (sun or moon and stars, soft clouds, fog, rain or snow) and the season for the
  hemisphere (summer greens, autumn ochres, snowy winter with pines, spring
  blossoms). A scrim keeps the clock legible; the status strip becomes glass.
  Off in the night palette; precipitation animation and blur filters are
  dropped in low-CPU mode. The face accepts `?at=…&weather=…&temp=…` demo
  parameters so any moment can be rendered; the screenshot script uses them
  for a 12-scene board.
- `display.ambient_after_s` (default 20, 0 = never): while playing, the face
  becomes the ambient clock with a now-playing strip after this many seconds
  without a touch; a touch or a new track brings the player back. Editable in
  *Display → Face*.
- AirPlay track progress: the shairport-sync `prgr` (RTP start/current/end)
  and `astm` (duration) metadata items are parsed into `now_playing.position_s`
  / `duration_s` / `position_at`; the face extrapolates while playing and
  freezes on pause. The sim phone emits them too.
- `POST /api/presets/prev` (previous preset) alongside `/next`; the face's star
  button adds/removes the current station as a preset.
- Playwright coverage for the control bar (star, next preset, volume), AirPlay
  progress/transport and the ambient idle switch.

### Fixed
- Software update never worked on an install made from a copied folder: no `origin` (`git fetch failed`),
  and a locally committed history could never fast-forward. *Check for updates* now adds the remote and
  reports an unrelated history; `dawn-update` explains it and prints the one-time repair. Installing from a
  folder without `.git` no longer deletes `/opt/dawn/.git` (rsync `--delete`).
- DAB channel frequencies shown in Diagnostics and the UI were wrong from 8A up (8D showed 202.064 MHz,
  is 201.072); the table now matches ETSI EN 300 401 and welle-cli. Tuning was unaffected.
- A DAB scan that was stopped early (cancelled, or a station picked mid-scan) replaced the whole station
  list with the channels it had reached; it now replaces only the ensembles it found.
- Pi 4 install fixes (see `UPSTREAM-FIXES.md`): face starts at boot, shairport-sync build/config/D-Bus,
  Bluetooth agent and rfkill, `i2c-dev`, installer URLs, face cursor, DAB scan on weak ensembles, Amp SHIM
  audio default, 12-hour clock pickers, AM/PM letter spacing.
- Alarms (found in an audit of the alarm path; covered by tests in `test_alarm_robustness.py`,
  `test_alarm_support.py` and `test_buzzer.py`, except the systemd unit and the `rtl_test`/`vcgencmd`
  changes, which need the device):
  - A DAB alarm while DAB was playing (or a stream alarm over a stream, a chime over a chime) went silent
    after 2 s and fell back to the chime: both shared one mpv, and the preempted source's duck paused it.
    The alarm level now has its own players.
  - Stopping an alarm while its source was still starting (a DAB tune) left the chime ringing with no
    way to stop it and the face stuck on the ringing screen; snoozing then rang the chime through the
    snooze.
  - A database that could not be written (an SD card gone read-only, a full disk) stopped every alarm
    from ringing; so did one malformed alarm row, which also made adding alarms fail; a failing state
    update right after an alarm was marked handled lost that alarm for good.
  - When mpv could not start or the chime did not play, the alarm showed "chime fallback" in silence.
  - A nap running out while an alarm rang (or was snoozed) replaced the alarm; a test ring did too.
  - Holding the big button 3 s while ringing powered the clock off, and a half-second press did nothing.
  - A crash or restart of dawn-core during a ring or a snooze dropped it, and the nap timer with it.
  - A scan could run into a DAB alarm (and retune under it when it ended); retunes and decoder restarts
    from the web were allowed while one rang.
  - The alarm tick waited for the sound to start (12 s and more for DAB), and the DAB sync wait ate into
    the 15 s before the chime; the systemd watchdog was fed even with the alarm engine stuck, and systemd
    gave up restarting dawn-core after five quick failures.
  - The ringing screen stayed at the backlight minimum in a dark room; the ramp fought the volume knob;
    a sink muted behind core's back stayed muted; the encoder hold opened the nap picker behind the ring.
  - After an alarm, a radio station it had preempted on another channel resumed on a dead stream.
  - The once-a-minute SDR check ran `rtl_test` (blocking the event loop and opening the stick welle-cli
    needs); `vcgencmd` blocked it every 5 s. PipeWire not answering at start left the ALSA fallback in
    place for the whole run.
  - Found by an independent review of the changes above, each reproduced first: with the database
    unreadable a DAB alarm lost its station (the source lookup and the retune both needed it); a sound
    check that raised stopped the ladder where it was; a backup tone that died stayed silent; a slow
    decoder restart held up the watch; a stop still finishing could mute or silence the next ring; a ring
    carried over a restart started its max-ring clock again, and one stopped while the card was read-only
    came back; an alarm that rang while the card was read-only rang again when switched on from the web
    (it already was); with no audio output the ring still began on its source; the face could hand its own
    ring back on stale state, and waited 45 s before beeping for a core that had gone away mid-tone.
- DAB with upstream welle-cli (the version the installer builds): ensemble and station labels
  are objects and showed as `{'label': …}`; sync was read from a field that does not exist
  (now the FIG 0/0 frame counter); the channel was never read back (now `GET /channel`);
  slides and logos asked for the wrong station (`/slide/1002` is decimal to welle-cli; ids are
  now `0x…`); the unit's fallback `-w 8000 -C` made welle-cli exit at first boot.
- An alarm created, edited or switched on after its time counted that morning's occurrence:
  a one-off alarm set in the evening for the next morning was logged as missed and disabled at
  once, and a repeating one set a few minutes after its time rang straight away. (An alarm set
  while the clock was fast still rings at the real time once chrony corrects the clock.)
- The face's Standby tile could shut the clock down: its button-down and button-up requests
  raced, and an up that arrived first left the hold timer running into the shutdown countdown.
- A GPS fix lingered after the receiver was unplugged; it now expires 10 s after the last report.
- dawn-timed no longer restart-loops when chrony's SHM 2 segment cannot be attached; the reason
  shows in its status and in *Diagnostics → Time sync*.

## [0.1.0] - 2026-10-02

First complete build: all ten phases of the Dawn specification.

### Added
- Phase 10: Playwright smoke tests for the face and the control UI against the
  simulator, GitHub Actions CI (pytest, ruff, web build, e2e), full README with
  wiring table, first-boot steps and troubleshooting, acceptance checklist with
  verification steps, `scripts/simctl.sh`.
- Phase 9: `deploy/install.sh` (board/panel detection, apt packages, rtl-sdr-blog
  + welle.io + shairport-sync/nqptp builds, config.txt overlays, user/groups,
  venv, web build, data partition/image with data=journal, optional read-only
  root), systemd units with watchdogs, cage/Chromium kiosk, sudoers/polkit/
  udev/logrotate/avahi, setup hotspot with QR, Wi-Fi management, hostname,
  backup/restore JSON, git-based software update.
- Phase 8: AirPlay 2 (shairport-sync metadata pipe parser, title/artist/artwork
  on the face, sender pause/resume over D-Bus, stream mute) and Bluetooth (BlueZ
  D-Bus backend with just-works agent, pairing/unpairing from the web UI,
  auto-reconnect, AVRCP metadata, A2DP playback into the arbiter), sim-hub
  phone simulation, PipeWire EQ filter chain, WirePlumber Bluetooth policy and
  shairport-sync configs.
- Phase 7: weather (Open-Meteo, WMO icon mapping, cache with stale marker),
  Settings page (device, location, holidays, Wi-Fi, backup/restore, update,
  schema-driven editor for every option, power), About page, face polish
  (light-wake screen, DLS marquee, round display variant), canned weather in the
  simulator.
- Phase 6: time sources. chrony status parsing (sources/tracking, live flags,
  active reference), gpsd JSON client with serial NMEA fallback, GPS position
  feeding sunrise/weather, dawn-timed daemon (edge-detected utctime, FIC FIG 0/10
  fallback, SHM 2 writer), chrony/gpsd/udev deploy configs, Status page with
  per-source offsets and a logs tail, time-source dots on the face.
- Phase 5: brightness controller (10 Hz, piecewise-linear curve, hysteresis,
  2 s slew), VEML6030/VEML7700/BH1750 drivers with auto-detect, sysfs/HyperPixel
  PWM/overlay backlight drivers, sunrise/sunset via astral, night palette with
  lux and schedule modes, post-sunset cap, manual override until sunrise,
  standby wake and light-wake levels, Display page with curve editor.
- Phase 4: alarm engine (pure scheduler with DST/leap/holiday/skip-next/leave
  handling, 1 Hz tick with grace window and missed-alarm log, once-alarms
  self-disable), AU public holidays with regional scope, ring sessions (ramp,
  chime fallback with DAB restart-once, snooze, max ring, volume restore),
  light-wake, nap and sleep timers, alarm/timer API, Alarms and Timers pages.
- Phase 3: DAB+ via welle-cli (HTTP client, SID normalisation, sync detection),
  Band III scan with Australian-capital priority and progress, stored ensembles
  and services, playback through mpv, DLS and MOT slides on the face, slide-based
  logos with SVG monogram fallback, presets with drag-to-order, Radio page.
- Phase 2: audio arbiter with strict priorities (alarm > sleep > user > AirPlay >
  Bluetooth), duck-then-pause and resume-previous; PipeWire/ALSA/sim backends;
  mpv player wrapper; bundled chimes (gentle bell, rising synth, birds); master
  volume with encoder steps and 1.5 s face overlay; two-band EQ; sink priority
  and pinning; KY-040 encoder + big button via gpiozero/lgpio with the full
  control semantics; face state machine (standby/playing/menu/wake/message/
  shutdown countdown); Home quick actions and Audio page.
- Phase 1: repository scaffold, validated `config.yaml` schema with hot reload,
  simulators (GPS/NMEA + fake gpsd, fake welle-cli with canned ensemble, DLS and
  MOT slides, lux sensor, encoder/button keyboard, backlight printer), core API
  skeleton with full-state WebSocket, face UI showing the time.
