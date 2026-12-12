"""Software update: the check in dawn-core and the dawn-update script, against real git repositories on disk
(a bare "GitHub" and an install cloned or copied from it). Nothing touches the network."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from dawn_core.system import update

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(shutil.which("git") is None or shutil.which("bash") is None, reason="needs git and bash")

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, env={**os.environ, **GIT_ENV}).stdout.strip()


def commit(repo: Path, name: str, version: str = "0.1.0") -> None:
    (repo / "core/dawn_core").mkdir(parents=True, exist_ok=True)
    (repo / "core/dawn_core/__init__.py").write_text(f'__version__ = "{version}"\n')
    (repo / name).write_text(name)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", name)


@pytest.fixture()
def github(tmp_path: Path, monkeypatch) -> Path:
    for k, v in GIT_ENV.items():
        monkeypatch.setenv(k, v)
    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    (work / "deploy").mkdir()
    (work / "deploy/install.sh").write_text("#!/bin/sh\necho \"install.sh $*\"\n")
    (work / "deploy/install.sh").chmod(0o755)
    commit(work, "first")
    bare = tmp_path / "github.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True)
    git(work, "remote", "add", "origin", str(bare))
    return work


def push_new_version(work: Path, version: str) -> None:
    commit(work, f"release-{version}", version)
    git(work, "push", "-q", "origin", "main")


def ctx_for(repo: Path):
    system = SimpleNamespace(update_available=False)
    return SimpleNamespace(
        config=SimpleNamespace(system=SimpleNamespace(update_repo_dir=str(repo), update_branch="main")),
        store=SimpleNamespace(state=SimpleNamespace(system=system), touch=lambda: None),
    )


async def test_check_finds_new_commits(github: Path, tmp_path: Path) -> None:
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)  # noqa: ASYNC221 - test setup
    ctx = ctx_for(install)
    assert (await update.check(ctx))["available"] is False
    push_new_version(github, "0.2.0")
    r = await update.check(ctx)
    assert r["ok"] and r["available"] and r["commits_behind"] == 1 and ctx.store.state.system.update_available


async def test_check_reports_unrelated_history(github: Path, tmp_path: Path, monkeypatch) -> None:
    install = tmp_path / "opt-dawn"  # installed from a copy, then committed locally: no remote, its own history
    install.mkdir()
    git(install, "init", "-q", "-b", "master")
    commit(install, "baseline")
    monkeypatch.setattr(update, "DEFAULT_REPO", str(tmp_path / "github.git"))
    r = await update.check(ctx_for(install))
    assert git(install, "remote", "get-url", "origin") == str(tmp_path / "github.git")  # the missing remote was added
    assert not r["ok"] and not r["available"] and "unrelated" in r["error"]


# ---- the dawn-update script ------------------------------------------------------
def run_dawn_update(install: Path, tmp_path: Path, repo_url: Path, *, health: str = "follow", face: str = "enabled", lock: str = "",
                    env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dawn_update_env(install, tmp_path, repo_url, health=health, face=face, lock=lock, env_extra=env_extra)
    return subprocess.run(["bash", str(ROOT / "deploy/bin/dawn-update"), "main"], env=env, capture_output=True, text=True, timeout=60)


def dawn_update_env(install: Path, tmp_path: Path, repo_url: Path, *, health: str = "follow", face: str = "enabled", lock: str = "",
                    env_extra: dict[str, str] | None = None) -> dict[str, str]:
    """dawn-update with sudo, systemctl and curl stubbed: systemctl records each call that does something (in order)
    in calls.log and answers `is-enabled` with `face`, and curl answers /api/health with the version in the checkout
    ("follow"), an old version ("stale") or nothing ("down")."""
    stubs = tmp_path / "stubs"
    stubs.mkdir(exist_ok=True)
    calls = tmp_path / "calls.log"
    (stubs / "sudo").write_text('#!/bin/sh\n[ "$1" = "-u" ] && shift 2\nexec "$@"\n')  # run as ourselves
    (stubs / "systemctl").write_text(f'#!/bin/sh\nif [ "$1" = is-enabled ]; then echo "{face}"; exit 0; fi\necho "systemctl $*"\necho "$*" >>"{calls}"\n')
    (stubs / "curl").write_text(
        "#!/bin/sh\n"
        f'case "{health}" in down) exit 7;; stale) echo \'{{"alarms_alive": true, "version": "0.0.1"}}\'; exit 0;; esac\n'
        'v="$(sed -n \'s/^__version__ = "\\(.*\\)"/\\1/p\' "$DAWN_DIR/core/dawn_core/__init__.py")"\n'
        'echo "{\\"alarms_alive\\": true, \\"version\\": \\"$v\\"}"\n'
    )
    for f in ("sudo", "systemctl", "curl"):
        (stubs / f).chmod(0o755)
    # every path the script touches outside the checkout is under tmp_path: run as root, its defaults are the real
    # /usr/local/share/dawn, /var/backups and / itself
    (tmp_path / "root").mkdir(exist_ok=True)
    env = {**os.environ, **GIT_ENV, "PATH": f"{stubs}:{os.environ['PATH']}", "DAWN_DIR": str(install), "DAWN_REPO": str(repo_url),
           "DAWN_UPDATE_LOG": str(tmp_path / "update.log"), "DAWN_HEALTH_WAIT_S": "2", "DAWN_UPDATE_RESULT": str(tmp_path / "result.json"),
           "DAWN_SHARE": str(tmp_path / "share"), "DAWN_UPDATE_SNAPSHOT_DIR": str(tmp_path / "snapshot"), "DAWN_FS_ROOT": str(tmp_path / "root"),
           "DAWN_INSTALL_FAILURE": str(tmp_path / "install.failure"), "DAWN_UPDATE_ENV": str(tmp_path / "update.env"),
           "DAWN_INSTALL_LOCK_FILE": lock or str(tmp_path / "install.lock"), **(env_extra or {})}
    return env


def systemctl_calls(tmp_path: Path) -> list[str]:
    p = tmp_path / "calls.log"
    return p.read_text().splitlines() if p.exists() else []


def test_dawn_update_fast_forwards_and_reinstalls(github: Path, tmp_path: Path) -> None:
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    push_new_version(github, "0.2.0")
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git")
    assert r.returncode == 0, r.stdout
    assert "(version 0.2.0)" in r.stdout and "install.sh --update --no-build --no-restart" in r.stdout and "=== done" in r.stdout
    assert git(install, "rev-parse", "HEAD") == git(github, "rev-parse", "HEAD")
    assert "=== done" in (tmp_path / "update.log").read_text()
    # in order: the decoder and dawn-timed, dawn-core (then healthy on 0.2.0), the face last for the new bundle
    assert systemctl_calls(tmp_path) == ["restart dawn-timed dawn-dab", "restart dawn-core", "restart dawn-face"]
    res = json.loads((tmp_path / "result.json").read_text())
    assert res["status"] == "ok" and res["version"] == "0.2.0"


def test_the_result_is_never_written_through_a_link(github: Path, tmp_path: Path) -> None:
    """The result file is in the dawn user's directory and dawn-update runs as root: a link the dawn user put at its
    name (to /etc/ld.so.preload, say, with a version of its choosing in the checkout) must be replaced, not followed."""
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    target = tmp_path / "root-only-file"
    target.write_text("root's\n")
    target.chmod(0o600)
    (tmp_path / "result.json").symlink_to(target)
    push_new_version(github, "0.2.0")
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git")
    assert r.returncode == 0, r.stdout
    assert target.read_text() == "root's\n" and (target.stat().st_mode & 0o777) == 0o600  # neither written nor chmodded
    assert not (tmp_path / "result.json").is_symlink() and json.loads((tmp_path / "result.json").read_text())["status"] == "ok"
    assert ((tmp_path / "result.json").stat().st_mode & 0o777) == 0o644  # dawn-core reads it
    assert not list(tmp_path.glob(".update-result.*"))  # nothing left beside it


def test_dawn_update_adds_a_missing_remote(github: Path, tmp_path: Path) -> None:
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    git(install, "remote", "remove", "origin")
    push_new_version(github, "0.2.0")
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git")
    assert r.returncode == 0, r.stdout
    assert "added git remote origin" in r.stdout and "(version 0.2.0)" in r.stdout


def test_dawn_update_explains_unrelated_history_and_changes_nothing(github: Path, tmp_path: Path) -> None:
    install = tmp_path / "opt-dawn"
    install.mkdir()
    git(install, "init", "-q", "-b", "master")
    commit(install, "baseline")
    before = git(install, "rev-parse", "HEAD")
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git")
    assert r.returncode != 0
    assert "unrelated to origin/main" in r.stdout and "reset --hard origin/main" in r.stdout and "install.sh" not in r.stdout
    assert git(install, "rev-parse", "HEAD") == before
    # the repair it prints, then the next update works
    git(install, "reset", "-q", "--hard", "origin/main")
    push_new_version(github, "0.2.0")
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git")
    assert r.returncode == 0 and "(version 0.2.0)" in r.stdout, r.stdout


def test_version_files_agree() -> None:
    r = subprocess.run(["python3", str(ROOT / "scripts/version.py"), "check"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout
    from dawn_core import __version__
    assert r.stdout.strip() == f"version {__version__}"


def test_dawn_update_rolls_back_when_core_does_not_come_up_healthy(github: Path, tmp_path: Path) -> None:
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    before = git(install, "rev-parse", "HEAD")
    (install / "web/dist").mkdir(parents=True)
    (install / "web/dist/index.html").write_text("old bundle")
    # the new release's install builds a new bundle (as build-web.sh does: the old one goes to dist.old)
    (github / "deploy/install.sh").write_text(
        '#!/bin/sh\necho "install.sh $*"\ncd "$(dirname "$0")/../web" && mv dist dist.old && mkdir dist && echo new >dist/index.html\n')
    push_new_version(github, "0.2.0")
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git", health="stale")  # core still reports the old version
    assert r.returncode != 0
    assert "did not report healthy with version 0.2.0" in r.stdout and "ROLLED BACK" in r.stdout
    assert git(install, "rev-parse", "HEAD") == before
    assert (install / "web/dist/index.html").read_text() == "old bundle" and not (install / "web/dist.old").exists()
    assert systemctl_calls(tmp_path)[-2:] == ["restart dawn-core", "restart dawn-face"]  # back on the old code, the face too
    res = json.loads((tmp_path / "result.json").read_text())
    assert res["status"] == "rolled_back" and res["from"] == git(install, "rev-parse", "--short", "HEAD")


def test_dawn_update_rolls_back_when_the_install_fails(github: Path, tmp_path: Path) -> None:
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    before = git(install, "rev-parse", "HEAD")
    (github / "deploy/install.sh").write_text('#!/bin/sh\necho "install.sh $*"\necho "web build failed" && exit 1\n')
    push_new_version(github, "0.2.0")
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git")
    assert r.returncode != 0 and "install.sh failed" in r.stdout and "ROLLED BACK" in r.stdout
    assert git(install, "rev-parse", "HEAD") == before
    assert "restart dawn-timed dawn-dab" in systemctl_calls(tmp_path)  # what was running is restarted on the old code


# ---- a rollback puts the system files back ----------------------------------------
UNIT, FACE, BOOT, EXTRA, CONFIG = ("etc/systemd/system/dawn-core.service", "usr/local/bin/dawn-face", "boot/firmware/config.txt",
                                   "etc/systemd/system/dawn-extra.service", "etc/dawn/config.yaml")
# what a new release's install.sh does to the machine before it fails: replaces files, adds one, and says which
NEW_INSTALL = """#!/bin/sh
echo "install.sh $*"
R="$DAWN_FS_ROOT"
for f in %s %s %s %s; do echo "new" >"$R/$f"; done
echo "new unit" >"$R/%s"
printf '/%s\\n' >"$DAWN_SHARE/created-by-last-install"
%s
""" % (UNIT, FACE, BOOT, CONFIG, EXTRA, EXTRA, "{end}")


def machine(tmp_path: Path, manifest: list[str] | None = None) -> Path:
    """A root directory standing in for /, with the files an earlier install put there and the list of them."""
    root = tmp_path / "root"
    for f, text in ((UNIT, "old unit"), (FACE, "old face"), (BOOT, "old boot"), (CONFIG, "old config")):
        (root / f).parent.mkdir(parents=True, exist_ok=True)
        (root / f).write_text(text + "\n")
    (root / FACE).chmod(0o755)
    (tmp_path / "share").mkdir(exist_ok=True)
    if manifest is not None:
        (tmp_path / "share/managed-files").write_text("".join(f"{m}\n" for m in manifest))
    return root


def test_a_rollback_puts_back_the_system_files_the_failed_install_replaced(github: Path, tmp_path: Path) -> None:
    """Before, a rollback restored the code, the web UI and the Python packages, and left the new release's units,
    sudoers and /usr/local/bin scripts in place under the old code."""
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    root = machine(tmp_path, [f"/{UNIT}", f"/{FACE}", f"/{BOOT}", f"/{CONFIG}", "/etc/gone.conf", "relative/path", "/etc/../etc/passwd"])
    (github / "deploy/install.sh").write_text(NEW_INSTALL.format(end='echo "the web UI did not build" >"$DAWN_INSTALL_FAILURE"; exit 1'))
    push_new_version(github, "0.2.0")
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git")
    assert r.returncode != 0 and "ROLLED BACK" in r.stdout, r.stdout
    assert "kept a copy of 3 system files" in r.stdout and "restored the system files" in r.stdout and f"restored /{BOOT}" in r.stdout
    assert (root / UNIT).read_text() == "old unit\n" and (root / FACE).read_text() == "old face\n" and (root / BOOT).read_text() == "old boot\n"
    assert os.stat(root / FACE).st_mode & 0o777 == 0o755
    assert not (root / EXTRA).exists()  # what the failed install added is gone
    # the dawn user's own file is in nobody's copy: root never writes it back
    assert (root / CONFIG).read_text() == "new\n"
    assert "daemon-reload" in systemctl_calls(tmp_path)
    res = json.loads((tmp_path / "result.json").read_text())
    assert res["status"] == "rolled_back" and res["message"] == "install.sh failed: the web UI did not build"  # why, where the owner sees it


def test_a_rollback_after_an_unhealthy_start_restores_them_too(github: Path, tmp_path: Path) -> None:
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    root = machine(tmp_path, [f"/{UNIT}", f"/{FACE}", f"/{BOOT}"])
    (github / "deploy/install.sh").write_text(NEW_INSTALL.format(end="exit 0"))
    push_new_version(github, "0.2.0")
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git", health="down")
    assert r.returncode != 0 and "did not report healthy" in r.stdout and "ROLLED BACK" in r.stdout
    assert (root / UNIT).read_text() == "old unit\n" and (root / BOOT).read_text() == "old boot\n" and not (root / EXTRA).exists()
    calls = systemctl_calls(tmp_path)
    assert calls.index("daemon-reload") < len(calls) - 1 - calls[::-1].index("restart dawn-core")  # the old units are loaded before the restart


def test_an_update_that_works_keeps_what_it_installed(github: Path, tmp_path: Path) -> None:
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    root = machine(tmp_path, [f"/{UNIT}", f"/{FACE}", f"/{BOOT}"])
    (github / "deploy/install.sh").write_text(NEW_INSTALL.format(end="exit 0"))
    push_new_version(github, "0.2.0")
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git")
    assert r.returncode == 0 and "ROLLED BACK" not in r.stdout, r.stdout
    assert (root / UNIT).read_text() == "new\n" and (root / EXTRA).read_text() == "new unit\n"


def test_a_list_of_new_files_from_an_earlier_run_is_never_acted_on(github: Path, tmp_path: Path) -> None:
    """created-by-last-install names what one run added. Were an older list still there when a later install failed
    early, the rollback would delete the files of an install that had worked."""
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    root = machine(tmp_path, [f"/{UNIT}", f"/{FACE}"])
    (tmp_path / "share/created-by-last-install").write_text(f"/{UNIT}\n/{FACE}\n")  # left by the first install: it made them
    (github / "deploy/install.sh").write_text('#!/bin/sh\necho "install.sh $*"\nexit 1\n')  # fails before it writes anything
    push_new_version(github, "0.2.0")
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git")
    assert r.returncode != 0 and "ROLLED BACK" in r.stdout
    assert (root / UNIT).read_text() == "old unit\n" and (root / FACE).read_text() == "old face\n"


def test_without_a_list_of_installed_files_the_rollback_is_the_one_from_before(github: Path, tmp_path: Path) -> None:
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    root = machine(tmp_path, None)
    before = git(install, "rev-parse", "HEAD")
    (github / "deploy/install.sh").write_text(NEW_INSTALL.format(end="exit 1"))
    push_new_version(github, "0.2.0")
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git")
    assert r.returncode != 0 and "no list of installed system files yet" in r.stdout and "ROLLED BACK" in r.stdout
    assert git(install, "rev-parse", "HEAD") == before and "restored the system files" not in r.stdout
    assert (root / UNIT).read_text() == "new\n" and (root / EXTRA).exists()  # nothing is deleted on a guess


@pytest.mark.skipif(shutil.which("flock") is None, reason="needs flock")
def test_dawn_update_waits_its_turn_behind_an_install_run_by_hand(github: Path, tmp_path: Path) -> None:
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    before = git(install, "rev-parse", "HEAD")
    push_new_version(github, "0.2.0")
    # an install.sh, as far as the lock goes (in a group of its own: the sleep holds the lock as well as flock)
    holder = subprocess.Popen(["flock", str(tmp_path / "install.lock"), "sleep", "30"], start_new_session=True)
    try:
        for _ in range(50):
            if (tmp_path / "install.lock").exists():
                break
            time.sleep(0.1)
        r = run_dawn_update(install, tmp_path, tmp_path / "github.git")
    finally:
        os.killpg(holder.pid, signal.SIGKILL)
        holder.wait()
    assert r.returncode != 0 and "an install is running" in r.stdout and "install.sh --update" not in r.stdout
    assert git(install, "rev-parse", "HEAD") == before and systemctl_calls(tmp_path) == []  # nothing was moved, nothing restarted
    assert json.loads((tmp_path / "result.json").read_text())["message"] == "an install is already running"
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git")  # and when it has finished
    assert r.returncode == 0 and "(version 0.2.0)" in r.stdout, r.stdout


def test_dawn_update_holds_the_install_lock_until_it_is_done(github: Path, tmp_path: Path) -> None:
    """The sceptical review of 0.9.0: dawn-update only looked at the lock once, so an install.sh started by hand during
    the fetch ran beside the update, which then rolled the code, the system files and the venv back under it. Now the
    update holds the lock from the start to its end, and the install.sh it runs is the holder (it does not wait)."""
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    seen = tmp_path / "seen-by-install"
    (github / "deploy/install.sh").write_text(
        '#!/bin/sh\necho "install.sh $*"\n'
        f'flock -n -E 75 "$DAWN_INSTALL_LOCK_FILE" true; echo "lock=$? holder=$DAWN_INSTALL_LOCK" >"{seen}"\n')
    push_new_version(github, "0.2.0")
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git")
    assert r.returncode == 0, r.stdout
    assert seen.read_text().strip() == "lock=75 holder=held"  # held by the update while its install.sh ran
    assert subprocess.run(["flock", "-n", "-E", "75", str(tmp_path / "install.lock"), "true"]).returncode == 0  # and let go


def test_an_update_that_cannot_take_the_lock_changes_nothing_and_says_so(github: Path, tmp_path: Path) -> None:
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    before = git(install, "rev-parse", "HEAD")
    push_new_version(github, "0.2.0")
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git", lock="/proc/nonexistent/install.lock")
    assert r.returncode == 1 and "could not be taken (flock ended with status 66): nothing was changed" in r.stdout, r.stdout
    assert git(install, "rev-parse", "HEAD") == before and systemctl_calls(tmp_path) == []
    assert json.loads((tmp_path / "result.json").read_text())["message"] == "the install lock could not be taken"


def test_a_fetch_that_hangs_ends_and_lets_go_of_the_lock(github: Path, tmp_path: Path) -> None:
    """The security review of the lock: the update holds the install lock from before its fetch, and the dawn user,
    whose .git/config it is, can make the fetch hang (core.sshCommand). The fetch is given a time limit: the update
    then says so, changes nothing, and lets go of the lock."""
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    before = git(install, "rev-parse", "HEAD")
    git(install, "remote", "set-url", "origin", "ssh://nowhere.invalid/dawn.git")
    git(install, "config", "core.sshCommand", "sleep 30;")
    started = time.monotonic()
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git", env_extra={"DAWN_FETCH_TIMEOUT_S": "1"})
    assert time.monotonic() - started < 20
    assert r.returncode == 1 and "git fetch did not finish in 1 s" in r.stdout and "nothing was changed" in r.stdout, r.stdout
    assert git(install, "rev-parse", "HEAD") == before and systemctl_calls(tmp_path) == []
    assert json.loads((tmp_path / "result.json").read_text())["message"] == "git fetch failed"
    assert subprocess.run(["flock", "-n", "-E", "75", str(tmp_path / "install.lock"), "true"]).returncode == 0


def signal_session(sid: int, sig: int) -> None:
    """`sig` to every process of the session `sid`, as systemd sends TERM to every process of a unit it stops: a
    signal to the process group would miss `timeout`'s command, which it starts in a group of its own."""
    for stat in Path("/proc").glob("[0-9]*/stat"):
        with contextlib.suppress(OSError, ValueError, IndexError):
            if int(stat.read_text().rsplit(")", 1)[1].split()[3]) == sid:
                os.kill(int(stat.parent.name), sig)


def stop_dawn_update_once(install: Path, tmp_path: Path, mark: Path, while_stopping=None) -> str:
    """Run dawn-update as its unit does (its output appended to the log), and when `mark` appears stop it the way
    systemd stops the unit (`systemctl stop`, its time limit, a shutdown): TERM to every process of it. What it
    logged, once it has ended; `while_stopping` is called just after the signal. The update ends with its own status
    for a stop (3), passed on by the process that took the lock: what it wrote stands."""
    log = tmp_path / "update.log"
    env = dawn_update_env(install, tmp_path, tmp_path / "github.git", env_extra={"DAWN_UPDATE_LOG_BY_SYSTEMD": "1"})
    with log.open("ab") as out:
        p = subprocess.Popen(["bash", str(ROOT / "deploy/bin/dawn-update"), "main"], env=env, stdout=out, stderr=subprocess.STDOUT,
                             start_new_session=True)
    try:
        for _ in range(200):
            if mark.exists():
                break
            time.sleep(0.1)
        assert mark.exists(), log.read_text()
        signal_session(p.pid, signal.SIGTERM)
        if while_stopping:
            while_stopping()
        assert p.wait(timeout=20) == 3, log.read_text()
        assert "=== STOPPED" in log.read_text() and "without saying how" not in log.read_text(), log.read_text()
    finally:
        signal_session(p.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            p.wait(timeout=5)
    return log.read_text()


def test_an_update_stopped_part_way_says_how_to_finish_it(github: Path, tmp_path: Path) -> None:
    """A stop during the install (sudo systemctl stop dawn-update, the unit's 45 minutes, a shutdown): no rollback in
    the time a stop has, so the log and the result say what is left and the command that finishes it; the lock is
    let go."""
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    mark = tmp_path / "installing"
    (github / "deploy/install.sh").write_text(f'#!/bin/sh\necho "install.sh $*"\ntouch "{mark}"\nsleep 30\n')
    push_new_version(github, "0.2.0")
    text = stop_dawn_update_once(install, tmp_path, mark)
    assert "stopped part way (SIGTERM), and not rolled back" in text and f"To finish it: sudo {install}/deploy/install.sh --update" in text, text
    assert "ROLLED BACK" not in text and systemctl_calls(tmp_path) == []
    res = json.loads((tmp_path / "result.json").read_text())
    assert res["status"] == "failed" and res["message"].startswith("stopped part way: sudo ") and res["from"] != res["to"], res
    assert git(install, "rev-parse", "HEAD") == git(github, "rev-parse", "HEAD")  # the code had moved: it stays so
    assert subprocess.run(["flock", "-n", "-E", "75", str(tmp_path / "install.lock"), "true"]).returncode == 0


def test_a_stopped_update_holds_the_lock_until_it_has_ended(github: Path, tmp_path: Path) -> None:
    """The security review: TERM to every process of the unit ended flock, which holds the lock, at once, while the
    update went on to its end (here: an install.sh that takes two seconds more to stop), and an install started by hand
    meanwhile could take the lock. flock and the shell that started it ignore the stop and wait."""
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    mark = tmp_path / "installing"
    (github / "deploy/install.sh").write_text(f'#!/bin/sh\ntrap "sleep 2; exit 130" TERM\ntouch "{mark}"\nwhile :; do sleep 0.1; done\n')
    push_new_version(github, "0.2.0")
    seen = []

    def lock_while_stopping() -> None:
        for _ in range(10):
            seen.append(subprocess.run(["flock", "-n", "-E", "75", str(tmp_path / "install.lock"), "true"]).returncode)
            time.sleep(0.1)

    text = stop_dawn_update_once(install, tmp_path, mark, while_stopping=lock_while_stopping)
    assert seen == [75] * 10, (seen, text)  # held all the while
    assert "stopped part way (SIGTERM)" in text, text
    assert subprocess.run(["flock", "-n", "-E", "75", str(tmp_path / "install.lock"), "true"]).returncode == 0  # and let go at the end


def test_an_update_stopped_before_it_changed_anything_says_so(github: Path, tmp_path: Path) -> None:
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    before = git(install, "rev-parse", "HEAD")
    mark = tmp_path / "fetching"
    git(install, "remote", "set-url", "origin", "ssh://nowhere.invalid/dawn.git")
    git(install, "config", "core.sshCommand", f'touch "{mark}"; sleep 30;')
    text = stop_dawn_update_once(install, tmp_path, mark)
    assert "the update was stopped (SIGTERM) before it changed anything" in text and "=== STOPPED" in text, text
    assert json.loads((tmp_path / "result.json").read_text())["message"] == "the update was stopped before it changed anything"
    assert git(install, "rev-parse", "HEAD") == before and systemctl_calls(tmp_path) == []


def test_dawn_update_does_not_start_the_kiosk_of_a_clock_without_a_panel(github: Path, tmp_path: Path) -> None:
    """install.sh --display none leaves dawn-face installed but not enabled: neither an update nor a rollback starts it."""
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    push_new_version(github, "0.2.0")
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git", face="disabled")
    assert r.returncode == 0 and "dawn-face is not enabled" in r.stdout, r.stdout
    assert systemctl_calls(tmp_path) == ["restart dawn-timed dawn-dab", "restart dawn-core"]
    (tmp_path / "calls.log").unlink()
    push_new_version(github, "0.3.0")
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git", health="stale", face="disabled")  # ...and rolled back
    assert r.returncode != 0 and "ROLLED BACK" in r.stdout and not any("dawn-face" in c for c in systemctl_calls(tmp_path))
    (tmp_path / "calls.log").unlink()
    # a unit systemd says anything else about (enabled, static, an error) is restarted as it always was
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git", face="enabled-runtime")
    assert r.returncode == 0 and systemctl_calls(tmp_path)[-1] == "restart dawn-face", r.stdout


def test_dawn_update_when_already_up_to_date_restarts_nothing(github: Path, tmp_path: Path) -> None:
    install = tmp_path / "opt-dawn"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "github.git"), str(install)], check=True)
    r = run_dawn_update(install, tmp_path, tmp_path / "github.git")
    assert r.returncode == 0 and "already up to date" in r.stdout and systemctl_calls(tmp_path) == []


# ---- the web build never leaves the face without a UI ------------------------------------------------------------
def _build_web(tmp_path: Path, vite_ok: bool, pages: tuple[str, ...] = ("index.html", "face/index.html")) -> subprocess.CompletedProcess[str]:
    web = tmp_path / "web"
    (web / "dist").mkdir(parents=True, exist_ok=True)
    (web / "dist/index.html").write_text("old")
    stubs = tmp_path / "npmstub"
    stubs.mkdir(exist_ok=True)
    make = " && ".join(f'mkdir -p "$(dirname dist.new/{p})" && echo new > dist.new/{p}' for p in pages)
    (stubs / "npm").write_text(
        "#!/bin/sh\n"
        'case "$1" in ci|run) exit 0;; esac\n'
        + (f"rm -rf dist.new && mkdir dist.new && {make}\nexit 0\n" if vite_ok else "rm -rf dist.new && mkdir dist.new && exit 137\n")
    )
    (stubs / "npm").chmod(0o755)
    return subprocess.run(["bash", str(ROOT / "deploy/build-web.sh"), str(web), str(stubs / "npm")], capture_output=True, text=True, timeout=30)


def test_a_failed_web_build_leaves_the_bundle_in_use(tmp_path: Path) -> None:
    r = _build_web(tmp_path, vite_ok=False)  # killed (137: the OOM killer on a Zero 2 W)
    assert r.returncode != 0 and "left as it was" in r.stdout
    assert (tmp_path / "web/dist/index.html").read_text() == "old" and not (tmp_path / "web/dist.new").exists()


def test_a_build_missing_the_face_page_is_not_swapped_in(tmp_path: Path) -> None:
    r = _build_web(tmp_path, vite_ok=True, pages=("index.html",))
    assert r.returncode != 0 and (tmp_path / "web/dist/index.html").read_text() == "old"


def test_a_complete_web_build_is_swapped_in_and_the_old_one_kept(tmp_path: Path) -> None:
    r = _build_web(tmp_path, vite_ok=True)
    assert r.returncode == 0, r.stdout
    assert (tmp_path / "web/dist/index.html").read_text().strip() == "new"
    assert (tmp_path / "web/dist/face/index.html").exists() and (tmp_path / "web/dist.old/index.html").read_text() == "old"


# ---- no update into an alarm --------------------------------------------------------------------------------------
async def test_an_update_is_refused_near_an_alarm(tmp_config) -> None:
    from datetime import timedelta

    from httpx import ASGITransport, AsyncClient

    from dawn_core.app import create_app
    from dawn_core.config import ConfigManager
    from dawn_core.state.ui import NextAlarm, RingingInfo, TimerInfo

    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://t", headers={"X-Dawn-Client": "1"}) as c:
        ctx = app.state.ctx
        st = ctx.store.state
        now = ctx.store.now()

        def quiet() -> None:
            st.alarms.ringing, st.timers.nap = None, None
            st.alarms.next = NextAlarm(id=1, label="Work", at=(now + timedelta(hours=5)).isoformat(), in_seconds=5 * 3600)

        quiet()
        st.alarms.ringing = RingingInfo(kind="alarm", label="Work", started_at=now.isoformat(), source="chime:birds")
        r = await c.post("/api/system/update")
        assert r.status_code == 409 and "ringing" in r.json()["detail"]
        quiet()
        st.timers.nap = TimerInfo(kind="nap", ends_at=now.isoformat(), total_s=1200, remaining_s=600)
        assert (await c.post("/api/system/update")).status_code == 409
        quiet()
        st.alarms.next = NextAlarm(id=1, label="Work", at=(now + timedelta(minutes=90)).isoformat(), in_seconds=5400,
                                   light_wake_at=(now + timedelta(minutes=50)).isoformat())
        r = await c.post("/api/system/update")
        assert r.status_code == 409 and "Work" in r.json()["detail"]  # its light wake is within the hour
        quiet()
        r = await c.post("/api/system/update")
        assert r.status_code == 200 and r.json()["started"]
