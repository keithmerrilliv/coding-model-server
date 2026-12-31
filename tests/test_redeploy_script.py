"""scripts/redeploy.sh: who the units run as, where from, and what gets deployed.

The script used to fill the unit templates from whoever ran it and whichever
checkout it sat in. On a host whose services run under an account of their own,
from a copy outside the operator's home, the next full redeploy from the
operator's login would have moved them back to the operator's account, and a
restart-only would have restarted code nobody had updated; both reported
success. The installed units now decide the account and the folder, and a
separate copy marked as a deploy target is brought to this checkout's commit
before anything restarts.

Each test builds a throwaway checkout holding the real script, unit templates
and polkit rule, points the script at empty unit and polkit directories, and
puts stub ``systemctl`` and ``curl`` first on PATH. Writing units needs root,
so the full mode is exercised through ``--dry-run``; restart-only runs for
real against the stubs.
"""
import grp
import os
import pwd
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("getent") is None,
    reason="redeploy.sh manages systemd units: Linux only")

ME = pwd.getpwuid(os.getuid()).pw_name
try:
    OTHER = pwd.getpwnam("nobody")
except KeyError:  # pragma: no cover - every Linux has it
    OTHER = None

# A unit's MainPID is 100 plus the restarts logged for it, so the script's "did
# the PID change" check sees a new process after each restart and only then.
STUB_SYSTEMCTL = r"""#!/usr/bin/env bash
echo "$*" >> "$REDEPLOY_STUB_LOG"
case "$1" in
  show)
    unit="${*: -1}"
    echo $(( 100 + $(grep -cx "restart --no-block ${unit}" "$REDEPLOY_STUB_LOG") )) ;;
  is-active) echo active ;;
esac
exit 0
"""


class Host:
    """A checkout with the script in it, plus stand-ins for /etc and systemd."""

    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.repo = tmp_path / "checkout"
        self.units = tmp_path / "etc-systemd"
        self.polkit = tmp_path / "etc-polkit"
        self.stub_log = tmp_path / "systemctl.log"
        stubs = tmp_path / "stubs"
        for d in (self.repo / "scripts", self.units, self.polkit, stubs, tmp_path / "home"):
            d.mkdir(parents=True)
        self.stub_log.touch()
        shutil.copy(ROOT / "scripts" / "redeploy.sh", self.repo / "scripts")
        shutil.copytree(ROOT / "systemd", self.repo / "systemd")
        shutil.copytree(ROOT / "polkit", self.repo / "polkit")
        (stubs / "systemctl").write_text(STUB_SYSTEMCTL)
        (stubs / "curl").write_text("#!/usr/bin/env bash\nexit 0\n")
        for stub in stubs.iterdir():
            stub.chmod(0o755)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("GIT_") and k != "SUDO_USER"}
        env.update(
            PATH=f"{stubs}:{env['PATH']}", HOME=str(tmp_path / "home"),
            REDEPLOY_UNIT_DIR=str(self.units), REDEPLOY_POLKIT_DIR=str(self.polkit),
            REDEPLOY_STUB_LOG=str(self.stub_log),
            GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
            GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.env = env
        self.git("init", "-q", "-b", "main")
        (self.repo / "pyproject.toml").write_text("[project]\nname = 'x'\n")
        self.commit("first")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        done = subprocess.run(["git", *args], cwd=cwd or self.repo, env=self.env,
                              capture_output=True, text=True)
        assert done.returncode == 0, f"git {args}: {done.stderr}"
        return done.stdout.strip()

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(self.repo / "scripts" / "redeploy.sh"), *args],
            cwd=self.tmp, env=self.env, capture_output=True, text=True, timeout=120)

    def install_unit(self, user: str, root: Path) -> None:
        """What an earlier redeploy left behind, as far as this script reads it."""
        (self.units / "coding-model-server.service").write_text(
            f"[Service]\nUser={user}\nGroup={user}\nWorkingDirectory={root}\n")

    def deploy_copy(self, *, marked: bool = True) -> Path:
        copy = self.tmp / "deploy"
        self.git("clone", "-q", str(self.repo), str(copy), cwd=self.tmp)
        if marked:
            self.git("config", "codingmodel.deployTarget", "true", cwd=copy)
        self.install_unit(ME, copy)
        return copy

    def restarted(self) -> list[str]:
        return [line.split()[-1] for line in self.stub_log.read_text().splitlines()
                if line.startswith("restart ")]


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


def _added(out: str) -> list[str]:
    """Lines a dry run's unit diffs would add, without the diff marker."""
    return [line.strip()[1:] for line in out.splitlines() if line.strip().startswith("+")]


# --- who and where -----------------------------------------------------------

def test_first_install_uses_the_operator_and_this_checkout(host: Host):
    done = host.run("--dry-run")
    assert done.returncode == 0, done.stderr
    added = _added(done.stdout)
    assert f"User={ME}" in added
    assert f"WorkingDirectory={host.repo}" in added
    assert f"ExecStart={host.repo}/venv/bin/python -m coding_model_server.server" in added
    assert f"would let {ME} restart the units" in done.stdout
    assert list(host.units.iterdir()) == [], "a dry run writes nothing"
    assert host.restarted() == []


@pytest.mark.skipif(OTHER is None, reason="no 'nobody' account")
def test_installed_units_keep_their_account_and_folder(host: Host):
    """The regression this file exists for: the operator re-running the script
    must not hand the services back to the operator's account and checkout."""
    elsewhere = host.tmp / "opt-app"
    elsewhere.mkdir()
    host.install_unit("nobody", elsewhere)
    done = host.run("--dry-run")
    assert done.returncode == 0, done.stderr
    assert f"User=nobody Group={_group(OTHER)} Home={OTHER.pw_dir}" in done.stdout
    assert f"==> Deploy root: {elsewhere}" in done.stdout
    assert f"==> Operator:    {ME}" in done.stdout
    assert "MOVING" not in done.stdout
    added = _added(done.stdout)
    assert f"User={ME}" not in added
    assert f"WorkingDirectory={host.repo}" not in added
    assert f"ExecStart={elsewhere}/venv/bin/python -m coding_model_server.server" in added
    assert f"EnvironmentFile=-{OTHER.pw_dir}/.config/coding-model-server/.env" in added


@pytest.mark.skipif(OTHER is None, reason="no 'nobody' account")
def test_flags_move_an_installation_and_say_so(host: Host):
    host.install_unit(ME, host.repo)
    target = host.tmp / "opt-app"
    target.mkdir()
    done = host.run("--dry-run", "--service-user", "nobody", "--deploy-root", str(target))
    assert done.returncode == 0, done.stderr
    assert f"MOVING the services from account {ME} to nobody" in done.stdout
    assert f"MOVING the services from {host.repo} to {target}" in done.stdout
    added = _added(done.stdout)
    assert "User=nobody" in added
    assert f"Group={_group(OTHER)}" in added
    assert f"WorkingDirectory={target}" in added
    # The restart grant follows the person, not the account the code runs as.
    assert f"would let {ME} restart the units" in done.stdout


def test_a_moved_checkout_is_repointed_with_a_note(host: Host):
    gone = host.tmp / "old-checkout"
    host.install_unit(ME, gone)
    done = host.run("--dry-run")
    assert done.returncode == 0, done.stderr
    assert f"run from {gone}, which no longer exists" in done.stdout
    assert f"WorkingDirectory={host.repo}" in _added(done.stdout)


def test_placeholders_in_an_installed_unit_are_not_an_answer(host: Host):
    host.install_unit("youruser", Path("/home/youruser/Dev/coding-model-server"))
    done = host.run("--dry-run")
    assert done.returncode == 0, done.stderr
    assert f"==> Account:     User={ME} " in done.stdout
    assert f"==> Deploy root: {host.repo}" in done.stdout


def test_an_unknown_service_account_is_refused(host: Host):
    done = host.run("--dry-run", "--service-user", "no-such-account-here")
    assert done.returncode == 1
    assert "does not exist on this host" in done.stderr


def test_restart_only_refuses_the_flags_that_rewrite_units(host: Host):
    done = host.run("--restart-only", "--service-user", ME)
    assert done.returncode == 2
    assert host.restarted() == []


def test_an_unknown_argument_is_refused(host: Host):
    done = host.run("--restart-olny")
    assert done.returncode == 2
    assert host.restarted() == []


def test_full_mode_still_needs_root(host: Host):
    if os.geteuid() == 0:  # pragma: no cover
        pytest.skip("running as root")
    done = host.run()
    assert done.returncode == 1
    assert "need root" in done.stderr
    assert host.restarted() == []


# --- what gets deployed ------------------------------------------------------

SERVICES = ["coding-model-server", "coding-model-orchestrator", "coding-model-dashboard"]


def test_restart_only_from_the_live_checkout_just_restarts(host: Host):
    host.install_unit(ME, host.repo)
    done = host.run("--restart-only")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Deploying" not in done.stdout
    assert host.restarted() == SERVICES


def test_a_deploy_target_gets_this_checkouts_commit_before_the_restart(host: Host):
    copy = host.deploy_copy()
    (host.repo / "new_module.py").write_text("x = 1\n")
    head = host.commit("second")
    done = host.run("--restart-only")
    assert done.returncode == 0, done.stdout + done.stderr
    assert host.git("rev-parse", "HEAD", cwd=copy) == head
    assert (copy / "new_module.py").read_text() == "x = 1\n"
    assert f"checked out {head[:12]}" in done.stdout
    assert host.restarted() == SERVICES
    # In step already: said, and still restarted.
    again = host.run("--restart-only")
    assert again.returncode == 0, again.stdout + again.stderr
    assert f"already at {head[:12]}" in again.stdout
    assert host.restarted() == SERVICES * 2


def test_main_in_the_copy_moves_with_the_checkout(host: Host):
    """DEV-1223: specs that name `main` read their files from it there. It stood
    still for 92 commits while the code beside it moved on."""
    copy = host.deploy_copy()
    host.git("checkout", "-q", "--detach", cwd=copy)
    (host.repo / "new_module.py").write_text("x = 1\n")
    head = host.commit("second")
    assert host.git("rev-parse", "main", cwd=copy) != head
    assert host.run("--restart-only").returncode == 0
    assert host.git("rev-parse", "main", cwd=copy) == head
    # In step already, but main left behind by hand or by an older script.
    host.git("branch", "-f", "main", "HEAD~1", cwd=copy)
    again = host.run("--restart-only")
    assert again.returncode == 0, again.stdout + again.stderr
    assert host.git("rev-parse", "main", cwd=copy) == head


def test_the_copy_follows_the_checkout_backwards(host: Host):
    first = host.git("rev-parse", "HEAD")
    (host.repo / "new_module.py").write_text("x = 1\n")
    host.commit("second")
    copy = host.deploy_copy()
    host.git("checkout", "-q", "--detach", first)
    done = host.run("--restart-only")
    assert done.returncode == 0, done.stdout + done.stderr
    assert host.git("rev-parse", "HEAD", cwd=copy) == first
    assert not (copy / "new_module.py").exists()


def test_uncommitted_work_is_not_deployed_and_that_is_said(host: Host):
    copy = host.deploy_copy()
    (host.repo / "pyproject.toml").write_text("[project]\nname = 'edited'\n")
    done = host.run("--restart-only")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "uncommitted changes to tracked files; they are NOT deployed" in done.stdout
    assert "edited" not in (copy / "pyproject.toml").read_text()


def test_an_edited_copy_stops_the_deploy_before_any_restart(host: Host):
    copy = host.deploy_copy()
    before = host.git("rev-parse", "HEAD", cwd=copy)
    (copy / "pyproject.toml").write_text("[project]\nname = 'hot-fix'\n")
    (host.repo / "new_module.py").write_text("x = 1\n")
    host.commit("second")
    done = host.run("--restart-only")
    assert done.returncode == 1
    assert "has local changes to tracked files" in done.stderr
    assert host.git("rev-parse", "HEAD", cwd=copy) == before
    assert host.restarted() == [], "stale code must not be restarted as if deployed"


def test_a_copy_that_cannot_take_the_commit_stops_the_deploy(host: Host):
    """An untracked file in the way: checkout refuses rather than overwrite it."""
    copy = host.deploy_copy()
    (copy / "new_module.py").write_text("someone's file\n")
    (host.repo / "new_module.py").write_text("x = 1\n")
    host.commit("second")
    done = host.run("--restart-only")
    assert done.returncode == 1
    assert "Nothing was restarted" in done.stderr
    assert (copy / "new_module.py").read_text() == "someone's file\n"
    assert host.restarted() == []


def test_an_unmarked_folder_is_never_checked_out_over(host: Host):
    """A second clone or a worktree is someone's working checkout, not a target."""
    copy = host.deploy_copy(marked=False)
    before = host.git("rev-parse", "HEAD", cwd=copy)
    (host.repo / "new_module.py").write_text("x = 1\n")
    host.commit("second")
    done = host.run("--restart-only")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "NOTHING from this checkout" in done.stdout
    assert host.git("rev-parse", "HEAD", cwd=copy) == before
    assert host.git("symbolic-ref", "--short", "HEAD", cwd=copy) == "main"
    assert host.restarted() == SERVICES


def test_a_dependency_change_is_called_out(host: Host):
    host.deploy_copy()
    (host.repo / "pyproject.toml").write_text("[project]\nname = 'x'\ndependencies = ['y']\n")
    host.commit("deps")
    done = host.run("--restart-only")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "pyproject.toml changed between the two commits" in done.stdout


def test_a_dry_run_of_a_deploy_changes_nothing(host: Host):
    copy = host.deploy_copy()
    before = host.git("rev-parse", "HEAD", cwd=copy)
    (host.repo / "new_module.py").write_text("x = 1\n")
    head = host.commit("second")
    done = host.run("--restart-only", "--dry-run")
    assert done.returncode == 0, done.stdout + done.stderr
    assert f"would check out {head[:12]}" in done.stdout
    assert host.git("rev-parse", "HEAD", cwd=copy) == before
    assert host.restarted() == []


def _group(entry: pwd.struct_passwd) -> str:
    return grp.getgrgid(entry.pw_gid).gr_name
