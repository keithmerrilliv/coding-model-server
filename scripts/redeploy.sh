#!/usr/bin/env bash
#
# redeploy.sh — sync the coding-model systemd units from this repo, reload, and restart
# the services so they pick up code or unit-file changes.
#
#   sudo bash scripts/redeploy.sh              # full: sync unit files + reload + restart (root)
#   bash scripts/redeploy.sh --restart-only    # code-only: restart the services (no sudo; polkit rule)
#   bash scripts/redeploy.sh --dry-run         # show the account, the folder and the unit changes; change nothing
#
# Full mode also takes, to move an installation (a first install needs neither):
#   --service-user USER    the account the units run as
#   --deploy-root PATH     the folder the units run from
#
# Safe to re-run (idempotent). No pip step: the venv is an editable install
# (.pth -> src/), so code changes are already importable — a restart is enough.
# (A `sudo pip install` would write root-owned files into your user venv.)
#
# What it does:
#   - Backs up the currently-installed unit files, then copies the repo's
#     systemd/*.service into /etc/systemd/system/ (only when changed).
#   - daemon-reload, then restarts server -> orchestrator -> dashboard in
#     dependency order.
#   - Polls /health until the server answers.
#
# coding-model-monitor is skipped by default: the repo version runs as the invoking
# user (not root), which needs an ACL on /sys/class/powercap/.../energy_uj for
# RAPL power reads. Pass SYNC_MONITOR=1 once that ACL is in place; the monitor
# is then restarted along with the rest.
#
# Who and where. Three things are kept apart, because they are three things on
# a host that runs the services under an account of their own:
#   - the operator: whoever runs this script (SUDO_USER under sudo). Owns this
#     checkout, builds the dashboard, and is the one the polkit rule lets
#     restart the units.
#   - the service account: the User= of the installed units.
#   - the deploy root: the WorkingDirectory= of the installed units.
# An installed unit decides the last two, so re-running this from any login or
# any checkout never moves the services to another account or folder by
# accident; --service-user and --deploy-root are the only way to move them.
# With nothing installed, both default to the operator and this checkout.
#
# When the deploy root is a separate copy marked as a deploy target
#   git -C <deploy root> config codingmodel.deployTarget true
# both modes first check out this checkout's HEAD commit there, and stop before
# restarting anything if that fails. Uncommitted work here is not deployed. See
# docs/SECURITY_MIGRATION.md, "Run the services under their own account".
#
# Exits non-zero when the deploy copy could not be updated (nothing is
# restarted), when any unit kept its old PID, when /health never answered OK,
# or when the dashboard build failed (the services are restarted anyway).
#
set -euo pipefail

# Repo root = parent of this script's dir (no hardcoded paths).
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "${SCRIPT_DIR}/.." && pwd)"
# The two directories are overridable so the tests can point them at a
# throwaway tree; nothing else should set them.
UNIT_DIR="${REDEPLOY_UNIT_DIR:-/etc/systemd/system}"
POLKIT_DIR="${REDEPLOY_POLKIT_DIR:-/etc/polkit-1/rules.d}"
TS="$(date +%Y%m%d_%H%M%S)"
BACKUP="/root/coding-model-unit-backup-${TS}"

# Mode: full redeploy (syncs unit files + daemon-reload -> needs root) vs
# restart-only (just bounce the services). Restart-only needs NO sudo thanks to
# the coding-model polkit rule — kept in this repo at polkit/49-coding-model.rules
# and installed to /etc/polkit-1/rules.d/ by a full redeploy. If restart-only
# starts timing out, that rule has most likely gone missing (DEV-293).
# Restart-only is enough for code changes since the venv is an editable install.
RESTART_ONLY=0
DRY_RUN=0
ARG_SVC_USER=""
ARG_DEPLOY_ROOT=""
usage() {
  echo "usage: [sudo] bash ${BASH_SOURCE[0]} [--restart-only] [--dry-run]" \
       "[--service-user USER] [--deploy-root PATH]" >&2
  exit 2
}
while (( $# > 0 )); do
  case "$1" in
    --restart-only|-r) RESTART_ONLY=1 ;;
    --dry-run|-n)      DRY_RUN=1 ;;
    --service-user)    [[ -n "${2:-}" ]] || usage; ARG_SVC_USER="$2"; shift ;;
    --deploy-root)     [[ -n "${2:-}" ]] || usage; ARG_DEPLOY_ROOT="$2"; shift ;;
    *)                 echo "unknown argument: $1" >&2; usage ;;
  esac
  shift
done
if [[ "${RESTART_ONLY}" == "1" && -n "${ARG_SVC_USER}${ARG_DEPLOY_ROOT}" ]]; then
  echo "--service-user and --deploy-root rewrite the installed units, which" >&2
  echo "restart-only never touches. Run the full redeploy with them:" >&2
  echo "  sudo bash ${BASH_SOURCE[0]} --service-user USER --deploy-root PATH" >&2
  exit 2
fi

# The last value of a key in the installed server unit, or nothing. The other
# units are rendered from the same account and folder, so one unit answers for
# all of them.
installed_value() {  # installed_value <Key>
  local unit="${UNIT_DIR}/coding-model-server.service"
  [[ -f "${unit}" ]] || return 0
  sed -n "s|^$1=||p" "${unit}" | tail -1
}

# The operator. Under sudo $USER and $HOME are root's, so SUDO_USER is the only
# trace of who is at the keyboard. A real root login leaves no trace at all:
# then the user the installed polkit rule names is the best record of who
# operates this box.
OPERATOR=""
if [[ $EUID -ne 0 ]]; then
  OPERATOR="$(id -un)"
elif [[ -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then
  OPERATOR="${SUDO_USER}"
elif [[ -f "${POLKIT_DIR}/49-coding-model.rules" ]]; then
  OPERATOR="$(sed -n 's|.*subject\.user !== "\([^"]*\)".*|\1|p' \
              "${POLKIT_DIR}/49-coding-model.rules" | head -1)"
  [[ "${OPERATOR}" == "youruser" ]] && OPERATOR=""
fi

# The service account and the deploy root: an explicit flag, else what is
# installed, else the operator and this checkout. Installed comes before the
# operator because the units ship `youruser` placeholders this script fills in,
# and filling them from whoever happens to run it would hand services that run
# under their own account back to the operator's, with every restart reporting
# success. A placeholder or root in an installed unit is not an answer.
INSTALLED_USER="$(installed_value User)"
INSTALLED_ROOT="$(installed_value WorkingDirectory)"
if [[ "${INSTALLED_USER}" == "youruser" || "${INSTALLED_USER}" == "root" ]]; then INSTALLED_USER=""; fi
if [[ "${INSTALLED_ROOT}" == /home/youruser* ]]; then INSTALLED_ROOT=""; fi
SVC_USER="${ARG_SVC_USER:-${INSTALLED_USER:-${OPERATOR}}}"
if [[ -z "${SVC_USER}" || "${SVC_USER}" == "root" ]]; then
  echo "!! Could not determine the service account for the units (no installed" >&2
  echo "   unit names one, and this is a root login with no SUDO_USER). Run via" >&2
  echo "   sudo from the operator's login, or name the account:" >&2
  echo "     sudo bash ${BASH_SOURCE[0]} --service-user USER" >&2
  exit 1
fi
if ! SVC_PASSWD="$(getent passwd "${SVC_USER}")"; then
  echo "!! The service account '${SVC_USER}' does not exist on this host." >&2
  exit 1
fi
SVC_HOME="$(cut -d: -f6 <<<"${SVC_PASSWD}")"
SVC_GROUP="$(id -gn "${SVC_USER}")"
OPERATOR="${OPERATOR:-${SVC_USER}}"

MISSING_ROOT=""
if [[ -n "${ARG_DEPLOY_ROOT}" ]]; then
  DEPLOY_ROOT="${ARG_DEPLOY_ROOT%/}"
elif [[ -n "${INSTALLED_ROOT}" && -d "${INSTALLED_ROOT}" ]]; then
  DEPLOY_ROOT="${INSTALLED_ROOT}"
else
  # A checkout that was moved leaves the units pointing at a folder that is
  # gone; nothing can run from there, so this checkout is the only candidate.
  if [[ -n "${INSTALLED_ROOT}" ]]; then MISSING_ROOT="${INSTALLED_ROOT}"; fi
  DEPLOY_ROOT="${REPO}"
fi
if [[ "${DEPLOY_ROOT}" != /* || ! -d "${DEPLOY_ROOT}" ]]; then
  echo "!! The deploy root '${DEPLOY_ROOT}' is not an existing absolute path." >&2
  exit 1
fi
# -ef compares the folders themselves, so a symlinked path to this checkout is
# still this checkout. The units keep the spelling they already carry.
SEPARATE_ROOT=1
if [[ "${DEPLOY_ROOT}" -ef "${REPO}" ]]; then SEPARATE_ROOT=0; fi

# Commands that touch this checkout or the deploy copy run as the operator in
# both modes: root would leave root-owned files in a tree the operator and the
# service account must keep writing, and the service account has no login
# shell, no Node and no right to read the operator's checkout.
as_operator() {
  if [[ $EUID -eq 0 && "${OPERATOR}" != "root" ]]; then
    sudo -u "${OPERATOR}" -H "$@"
  else
    "$@"
  fi
}
# git in the deploy copy. The copy belongs to the service account, so git
# would refuse it as someone else's repository; safe.directory on the command
# line vouches for this one path without editing anyone's git config.
dgit() {
  as_operator git -c "safe.directory=${DEPLOY_ROOT}" -C "${DEPLOY_ROOT}" "$@"
}

# A separate deploy root is deployed to only when it says it is a deploy
# target. Without the marker it may be a working checkout (this script run from
# a second clone or a linked worktree), and checking a commit out over
# someone's work in progress is not a deploy.
DEPLOY_TARGET=0
if [[ "${SEPARATE_ROOT}" == "1" ]] \
   && [[ "$(dgit config --type=bool --get codingmodel.deployTarget 2>/dev/null || true)" == "true" ]]; then
  DEPLOY_TARGET=1
fi

echo "==> Checkout:    ${REPO}"
echo "==> Deploy root: ${DEPLOY_ROOT}"
echo "==> Account:     User=${SVC_USER} Group=${SVC_GROUP} Home=${SVC_HOME}"
echo "==> Operator:    ${OPERATOR}"
if [[ -n "${MISSING_ROOT}" ]]; then
  echo "    ! the installed units run from ${MISSING_ROOT}, which no longer exists."
  if [[ "${RESTART_ONLY}" == "1" ]]; then
    echo "      Restart-only cannot repoint them: run  sudo bash ${BASH_SOURCE[0]}"
  else
    echo "      Repointing them to this checkout."
  fi
fi
if [[ "${SEPARATE_ROOT}" == "1" && "${DEPLOY_TARGET}" == "0" ]]; then
  echo "    ! the services run from ${DEPLOY_ROOT}, not from this checkout, and that"
  echo "      folder is not marked as a deploy target, so NOTHING from this checkout"
  echo "      is deployed: the services are only restarted."
  if [[ -z "${ARG_DEPLOY_ROOT}" ]]; then
    echo "      To run them from here:"
    echo "        sudo bash ${BASH_SOURCE[0]} --deploy-root '${REPO}'"
  fi
  echo "      To deploy to that folder from here, mark it once:"
  echo "        git -C '${DEPLOY_ROOT}' config codingmodel.deployTarget true"
fi

# Check this checkout's HEAD commit out in the deploy copy. Runs before any
# restart and is fatal: restarting services whose code did not change would
# report new PIDs and a healthy server while the old code is still what runs,
# the half-applied deploy this script exists to make loud (DEV-293).
# A spec for this repository that names `main` as its base has its files read
# from `main` in the deploy copy, while its tests run on the commit checked out
# there. So the name has to follow the checkout: left behind, the models are
# shown old files and write changes that undo what was merged since (DEV-1223).
move_deployed_main() {
  # Checked out itself, main is already where HEAD is, and git refuses to move it.
  if [[ "$(dgit symbolic-ref --quiet HEAD || true)" == "refs/heads/main" ]]; then
    return 0
  fi
  if ! dgit branch --quiet --force main "$1"; then
    echo "!! ${DEPLOY_ROOT}: could not move its branch main to ${1:0:12}. Specs for this" >&2
    echo "   repository would be shown older files. Nothing was restarted." >&2
    exit 1
  fi
}

sync_deploy_root() {
  [[ "${DEPLOY_TARGET}" == "1" ]] || return 0
  local want have
  want="$(as_operator git -C "${REPO}" rev-parse HEAD)" \
    || { echo "!! Could not read HEAD of ${REPO}" >&2; exit 1; }
  have="$(dgit rev-parse HEAD)" \
    || { echo "!! ${DEPLOY_ROOT} is not a git checkout ${OPERATOR} can read" >&2; exit 1; }
  echo "==> Deploying ${want:0:12} to ${DEPLOY_ROOT} (now at ${have:0:12})"
  if ! as_operator git -C "${REPO}" diff --quiet HEAD --; then
    echo "    ! this checkout has uncommitted changes to tracked files; they are NOT deployed"
  fi
  if ! dgit diff --quiet HEAD --; then
    echo "!! ${DEPLOY_ROOT} has local changes to tracked files. A deploy copy is" >&2
    echo "   never edited in place; look at them, then discard or commit them:" >&2
    echo "     git -C '${DEPLOY_ROOT}' status --short" >&2
    exit 1
  fi
  if [[ "${want}" == "${have}" ]]; then
    echo "    = already at ${want:0:12}"
    [[ "${DRY_RUN}" == "1" ]] || move_deployed_main "${want}"
    return 0
  fi
  if [[ "${DRY_RUN}" == "1" ]]; then
    echo "    (dry run: would check out ${want:0:12})"
    return 0
  fi
  # Detached, so the copy can follow this checkout to any commit, forwards or
  # back, with no branch of its own to keep in step. Plain checkout: it refuses
  # to overwrite an untracked file in the copy rather than clobber it.
  if ! { dgit fetch --quiet "${REPO}" HEAD && dgit checkout --quiet --detach "${want}"; }; then
    echo "!! Could not update ${DEPLOY_ROOT} to ${want:0:12}. Nothing was restarted;" >&2
    echo "   the services still run ${have:0:12}. ${OPERATOR} needs write access to" >&2
    echo "   the deploy copy (see docs/SECURITY_MIGRATION.md)." >&2
    exit 1
  fi
  echo "    + checked out ${want:0:12}"
  move_deployed_main "${want}"
  # The copy has a venv of its own, and this script installs nothing.
  if ! dgit diff --quiet "${have}" "${want}" -- pyproject.toml; then
    echo "    ! pyproject.toml changed between the two commits. If dependencies moved,"
    echo "      install them in the copy's venv as ${SVC_USER} before trusting this deploy:"
    echo "        sudo -u ${SVC_USER} '${DEPLOY_ROOT}/venv/bin/pip' install -e '${DEPLOY_ROOT}'"
  fi
}

# Rebuild the dashboard's static bundle so serve_dashboard.py serves current
# code. serve_dashboard ONLY serves dashboard/dist/, and nothing else rebuilds
# it — so a dashboard source change never reaches the browser without this. A
# stale bundle is exactly how the HealthCard clock-skew fix sat undeployed and
# kept rendering "-1s" long after it was committed. Non-fatal by design: a
# dashboard build failure must not block the server/orchestrator restart, so it
# warns loudly and leaves the last good dist in place — and the run still exits
# non-zero at the end, because a stale bundle is a deploy that did not land.
DASHBOARD_BUILD_FAILED=0
build_dashboard() {
  # Built where it is served from: serve_dashboard.py serves the deploy root's
  # dashboard/dist, from the commit just checked out there.
  local dir="${DEPLOY_ROOT}/dashboard"
  [[ -d "${dir}" ]] || return 0
  # Run as the operator (not root) so dist/ and node_modules/ are not left
  # root-owned, and via a login shell so a user-managed Node (nvm) is on PATH.
  local run=(as_operator bash -lc)
  echo "==> Building dashboard bundle (${dir}/dist)"
  if ! "${run[@]}" "command -v npm >/dev/null 2>&1"; then
    echo "    ! npm not on ${OPERATOR}'s PATH: skipping (install Node, or build dashboard/ by hand)"
    return 0
  fi
  # Install only when node_modules is absent, then build. `npm install` (not
  # `npm ci`) because the committed lockfile's root name is stale and `npm ci`
  # refuses on the mismatch; install reconciles it.
  if "${run[@]}" "cd '${dir}' && { [ -d node_modules ] || npm install --no-audit --no-fund; } && npm run build"; then
    echo "    + dashboard rebuilt"
  else
    echo "    !! dashboard build FAILED — serving the previous dist; fix the build and re-run"
    DASHBOARD_BUILD_FAILED=1
  fi
  return 0
}

if [[ "${RESTART_ONLY}" == "1" ]]; then
  echo "==> restart-only mode (no unit sync / daemon-reload; sudo-free via polkit)"
  if [[ "${DRY_RUN}" == "1" ]]; then
    sync_deploy_root
    echo "==> Dry run: nothing built, no service restarted"
    exit 0
  fi
  sync_deploy_root
else
  if [[ $EUID -ne 0 && "${DRY_RUN}" != "1" ]]; then
    echo "Full redeploy syncs unit files + daemon-reload, which need root:" >&2
    echo "  sudo bash ${BASH_SOURCE[0]}" >&2
    echo "Code-only change? No sudo needed:  bash ${BASH_SOURCE[0]} --restart-only" >&2
    echo "To see what a full redeploy would change:  bash ${BASH_SOURCE[0]} --dry-run" >&2
    exit 1
  fi

  # App services to sync/restart. Add coding-model-monitor only on explicit opt-in.
  SERVICES=(coding-model-server coding-model-orchestrator coding-model-dashboard)
  if [[ "${SYNC_MONITOR:-0}" == "1" ]]; then
    echo "SYNC_MONITOR=1 -> including coding-model-monitor (ensure the RAPL ACL is set first)."
    SERVICES+=(coding-model-monitor)
  fi

  # The systemd + polkit templates ship `youruser` / `/home/youruser`
  # placeholders (each unit header documents the sed recipe). Installing a raw
  # template would point ExecStart at /home/youruser/... and key the polkit
  # rule to user "youruser", neither of which exists, so every service would
  # fail on the next restart and restart-only would silently regress to
  # interactive polkit auth (DEV-293). Substitute before installing, with the
  # account and folder resolved above.
  #
  # Render a template to $2. The repo path becomes the deploy root, not
  # $HOME/Dev/coding-model-server, so a deploy root anywhere gets correct
  # WorkingDirectory/ExecStart/EnvironmentFile paths. Order matters: rewrite
  # the repo prefix first, then any remaining home prefix.
  render_template() {  # render_template <src> <dst>
    sed -e "s|/home/youruser/Dev/coding-model-server|${DEPLOY_ROOT}|g" \
        -e "s|/home/youruser|${SVC_HOME}|g" \
        -e "s|^User=youruser|User=${SVC_USER}|" \
        -e "s|^Group=youruser|Group=${SVC_GROUP}|" \
        "$1" > "$2"
  }
  # The rule gates on subject.user === "youruser"; substitute the operator or
  # it matches nobody and restart-only silently falls back to interactive auth
  # (DEV-293, the exact failure this rule exists to fix). The operator, not the
  # service account: the rule is for the person who restarts the units, and an
  # account that runs model-written code has no business restarting them.
  render_polkit() {  # render_polkit <src> <dst>
    sed -e "s|\"youruser\"|\"${OPERATOR}\"|g" "$1" > "$2"
  }

  # A move is legitimate only when asked for, and then it must be impossible
  # to miss in the output.
  if [[ -n "${INSTALLED_USER}" && "${INSTALLED_USER}" != "${SVC_USER}" ]]; then
    echo "==> MOVING the services from account ${INSTALLED_USER} to ${SVC_USER} (--service-user)"
  fi
  if [[ -n "${INSTALLED_ROOT}" && "${INSTALLED_ROOT}" != "${DEPLOY_ROOT}" ]]; then
    echo "==> MOVING the services from ${INSTALLED_ROOT} to ${DEPLOY_ROOT}"
  fi

  if [[ "${DRY_RUN}" == "1" ]]; then
    echo "==> Dry run: what a full redeploy would change (nothing is written)"
    for s in "${SERVICES[@]}"; do
      src="${REPO}/systemd/${s}.service"
      [[ -f "${src}" ]] || { echo "    ! repo unit missing: ${src}"; continue; }
      rendered="$(mktemp)"
      render_template "${src}" "${rendered}"
      if [[ ! -f "${UNIT_DIR}/${s}.service" ]]; then
        echo "    + ${s}: would be installed"
        { diff -u /dev/null "${rendered}" || true; } | sed -e '1,2d' -e 's/^/      /'
      elif cmp -s "${rendered}" "${UNIT_DIR}/${s}.service"; then
        echo "    = ${s}: already up to date"
      else
        echo "    + ${s}: would be updated"
        { diff -u "${UNIT_DIR}/${s}.service" "${rendered}" || true; } | sed -e '1,2d' -e 's/^/      /'
      fi
      rm -f "${rendered}"
    done
    if [[ -f "${REPO}/polkit/49-coding-model.rules" ]]; then
      rendered="$(mktemp)"
      render_polkit "${REPO}/polkit/49-coding-model.rules" "${rendered}"
      if cmp -s "${rendered}" "${POLKIT_DIR}/49-coding-model.rules" 2>/dev/null; then
        echo "    = polkit rule: already up to date"
      elif [[ -d "${POLKIT_DIR}" && ! -x "${POLKIT_DIR}" ]]; then
        echo "    ? polkit rule: ${POLKIT_DIR} cannot be read without root;" \
             "a full redeploy makes it let ${OPERATOR} restart the units without sudo"
      else
        echo "    + polkit rule: would let ${OPERATOR} restart the units without sudo"
      fi
      rm -f "${rendered}"
    fi
    sync_deploy_root
    echo "==> Dry run: no unit written, nothing built, no service restarted"
    exit 0
  fi

  # The code goes first: if the copy cannot take the commit, the run ends here
  # with the installed units still matching the code that is running.
  sync_deploy_root

  echo "==> Backing up current unit files to ${BACKUP}"
  mkdir -p "${BACKUP}"
  for s in "${SERVICES[@]}"; do
    [[ -f "${UNIT_DIR}/${s}.service" ]] && cp -a "${UNIT_DIR}/${s}.service" "${BACKUP}/"
  done

  echo "==> Syncing unit files from repo (substituted; only when changed)"
  for s in "${SERVICES[@]}"; do
    src="${REPO}/systemd/${s}.service"
    dst="${UNIT_DIR}/${s}.service"
    if [[ ! -f "${src}" ]]; then
      echo "    ! repo unit missing: ${src} (skipping)"
      continue
    fi
    # Compare the SUBSTITUTED output against what's installed, not the raw
    # template — the installed unit is always substituted, so a raw compare
    # would report "changed" forever and reinstall placeholder units every run.
    rendered="$(mktemp)"
    render_template "${src}" "${rendered}"
    if cmp -s "${rendered}" "${dst}" 2>/dev/null; then
      echo "    = ${s}: already up to date"
    else
      install -m 0644 "${rendered}" "${dst}"
      echo "    + ${s}: updated"
    fi
    rm -f "${rendered}"
  done

  # The polkit rule is what makes --restart-only sudo-free. It used to exist
  # only as a hand-made file on the box, and when it went missing nothing
  # noticed: polkit silently fell back to interactive auth and restart-only
  # started half-applying (DEV-293). Sync it from the repo like a unit file.
  echo "==> Syncing polkit rule (grants sudo-free restart of these units)"
  polkit_src="${REPO}/polkit/49-coding-model.rules"
  polkit_dst="${POLKIT_DIR}/49-coding-model.rules"
  if [[ ! -f "${polkit_src}" ]]; then
    echo "    ! repo rule missing: ${polkit_src} (skipping)"
  else
    rendered="$(mktemp)"
    render_polkit "${polkit_src}" "${rendered}"
    if cmp -s "${rendered}" "${polkit_dst}" 2>/dev/null; then
      echo "    = polkit rule: already up to date"
    else
      [[ -f "${polkit_dst}" ]] && cp -a "${polkit_dst}" "${BACKUP}/"
      install -m 0644 -o root -g root "${rendered}" "${polkit_dst}"
      echo "    + polkit rule: installed (polkitd picks it up automatically)"
    fi
    rm -f "${rendered}"
  fi

  echo "==> systemctl daemon-reload"
  systemctl daemon-reload
fi

# Rebuild the dashboard bundle before restarting it, in BOTH modes (a
# dashboard-only change ships via `--restart-only` too). serve_dashboard reads
# dist/ per request, so a fresh build is picked up on the next page load.
build_dashboard

# Restart in dependency order: server (owns the GPU + inference) -> orchestrator
# (calls the server) -> dashboard (polls it). Only restart what we manage. A
# monitor unit synced above is restarted too, or its new unit file would only
# take effect at the next reboot.
RESTART_UNITS=(coding-model-server coding-model-orchestrator coding-model-dashboard)
if [[ "${RESTART_ONLY}" != "1" && "${SYNC_MONITOR:-0}" == "1" ]]; then
  RESTART_UNITS+=(coding-model-monitor)
fi
# Capture every unit's PID first: it lets the /health poll tell a freshly
# started server from a still-draining old one (which keeps answering /health),
# and it is how the status block proves each restart actually happened.
declare -A OLD_PIDS
for s in "${RESTART_UNITS[@]}"; do
  OLD_PIDS["${s}"]="$(systemctl show -p MainPID --value "${s}" 2>/dev/null || echo 0)"
done
OLD_SERVER_PID="${OLD_PIDS[coding-model-server]}"
echo "==> Restarting services (non-blocking; readiness confirmed by the /health poll below)"
for s in "${RESTART_UNITS[@]}"; do
  printf '    restarting %s ...\n' "${s}"
  # --no-block skips waiting for the graceful SIGTERM drain (up to the unit's
  # TimeoutStopSec) to COMPLETE. The enqueue itself is still a D-Bus round-trip
  # to systemd, authorized by polkit, and it can fail with "Connection timed
  # out". Under `set -e` a single failure would abort the whole redeploy,
  # skipping the remaining services AND the /health poll — so retry a few times
  # and never let it kill the run. The PID comparison in the status block below
  # is the real gate and will catch a restart that didn't take.
  #
  # On the cause of that timeout: this comment used to blame D-Bus load (PID 1
  # tearing down the server's ~180 GB cgroup). That was a GUESS, and it was
  # wrong — it cost real debugging time in DEV-293. What actually happened is
  # that the polkit rule granting this user manage-units had gone missing, so
  # polkit fell back to INTERACTIVE authentication and each non-interactive
  # call blocked until the auth timeout. A missing rule looks exactly like a
  # busy bus from here. If these timeouts return, check polkit FIRST:
  #   ls -l /etc/polkit-1/rules.d/49-coding-model.rules   # repo: polkit/
  #   journalctl -b | grep -i 'polkitd.*manage-units' | tail
  # A "FAILED to authenticate" line confirms it; reinstall with a full
  # `sudo bash scripts/redeploy.sh`. Load may still be a real cause, which is
  # why the retry stays — but it is the second thing to suspect, not the first.
  enqueued=0
  for attempt in 1 2 3; do
    if systemctl restart --no-block "${s}"; then enqueued=1; break; fi
    echo "    (enqueue attempt ${attempt}/3 failed — check the polkit rule first," \
         "see the comment above; retrying in 3s)"
    sleep 3
  done
  [[ "${enqueued}" == "1" ]] \
    || echo "    !! ${s}: could not enqueue restart after 3 tries — see /health + status below"
done

# Health host/port from .env (HOST/PORT are what the server binds), with
# sensible fallbacks — never a hardcoded LAN IP.
HOST="127.0.0.1"; PORT="5000"; SERVER_IP=""
ENV_FILE=""
# The services' own .env first. With a service account of its own the operator
# may not be allowed to read it, so take the first one that is readable.
for candidate in "${SVC_HOME}/.config/coding-model-server/.env" "${DEPLOY_ROOT}/.env" \
                 "${HOME}/.config/coding-model-server/.env" "${REPO}/.env"; do
  [[ -r "${candidate}" ]] && ENV_FILE="${candidate}" && break
done
if [[ -n "${ENV_FILE}" ]]; then
  HOST="$(grep -E '^HOST=' "${ENV_FILE}" | tail -1 | cut -d= -f2- | tr -d '"' || true)"; HOST="${HOST:-127.0.0.1}"
  PORT="$(grep -E '^PORT=' "${ENV_FILE}" | tail -1 | cut -d= -f2- | tr -d '"' || true)"; PORT="${PORT:-5000}"
  SERVER_IP="$(grep -E '^CODING_MODEL_SERVER_IP=' "${ENV_FILE}" | tail -1 | cut -d= -f2- | tr -d '"' || true)"
fi
# 0.0.0.0 isn't dialable; probe loopback instead.
[[ "${HOST}" == "0.0.0.0" ]] && HOST="127.0.0.1"

echo "==> Waiting for /health (up to 120s) on ${HOST}:${PORT}${SERVER_IP:+ / ${SERVER_IP}:${PORT}}"
ok=0
for _ in $(seq 1 60); do
  cur_pid="$(systemctl show -p MainPID --value coding-model-server 2>/dev/null || echo 0)"
  # Ready only when a NEW process (PID changed) is answering /health — so a
  # slow-draining old process can't produce a false "ready".
  if [[ "${cur_pid}" != "0" && "${cur_pid}" != "${OLD_SERVER_PID}" ]] \
     && { curl -fsS --max-time 3 "http://${HOST}:${PORT}/health" >/dev/null 2>&1 \
          || { [[ -n "${SERVER_IP}" ]] && curl -fsS --max-time 3 "http://${SERVER_IP}:${PORT}/health" >/dev/null 2>&1; }; }; then
    ok=1; break
  fi
  sleep 2
done
if [[ "${ok}" == "1" ]]; then
  echo "    /health OK"
else
  echo "    !! /health did not respond — check: journalctl -u coding-model-server -n 50"
fi

# Report by MainPID, not `is-active`. A restart that never happened leaves the
# OLD process running and perfectly healthy, so is-active says "active" and the
# deploy looks fine while the new code is nowhere near production — which is
# exactly how DEV-152 shipped to a half-applied box (DEV-293). A unit whose PID
# did not change is a FAILED deploy and must be loud, and fatal.
echo "==> Status (by MainPID — a restart that didn't take keeps the old PID)"
FAILED_UNITS=()
for s in "${RESTART_UNITS[@]}"; do
  old="${OLD_PIDS[${s}]:-0}"
  new=""
  # --no-block means the restart may still be in flight; give it a grace window.
  for _ in $(seq 1 15); do
    new="$(systemctl show -p MainPID --value "${s}" 2>/dev/null || echo 0)"
    [[ "${new}" != "0" && "${new}" != "${old}" ]] && break
    sleep 2
  done
  # is-active exits non-zero for activating/failed units but still prints the
  # state; under set -e that would abort before the NOT RESTARTED report.
  state="$(systemctl is-active "${s}" || true)"
  if [[ "${new}" != "0" && "${new}" != "${old}" ]]; then
    printf "    %-26s %-10s restarted (PID %s -> %s)\n" "${s}" "${state}" "${old}" "${new}"
  else
    printf "    %-26s %-10s !! NOT RESTARTED (still PID %s)\n" "${s}" "${state}" "${old}"
    FAILED_UNITS+=("${s}")
  fi
done

if (( ${#FAILED_UNITS[@]} > 0 )); then
  echo
  echo "!! ${#FAILED_UNITS[@]} unit(s) did not restart: ${FAILED_UNITS[*]}"
  echo "   They are still running the OLD code. This deploy did NOT take."
  if [[ "${RESTART_ONLY}" == "1" ]]; then
    echo "   Most likely the polkit rule is missing, so systemctl fell back to"
    echo "   interactive auth and the enqueue timed out. Check:"
    echo "     ls -l /etc/polkit-1/rules.d/49-coding-model.rules   # must name ${OPERATOR}"
    echo "     journalctl -b | grep -i 'polkitd.*manage-units' | tail"
    echo "   Reinstall it (and the units) with:  sudo bash ${BASH_SOURCE[0]}"
  fi
  exit 1
fi

if [[ "${RESTART_ONLY}" != "1" ]]; then
  echo
  echo "Backups in ${BACKUP}"
  echo "  restore: cp ${BACKUP}/<unit> ${UNIT_DIR}/ && systemctl daemon-reload"
fi

# A new PID that never answered /health is a server that restarted into a
# crash loop or a hang; that is not a successful deploy either.
RC=0
if [[ "${ok}" != "1" ]]; then
  echo
  echo "!! The server restarted but /health never answered OK — this deploy did NOT take."
  echo "   Check: journalctl -u coding-model-server -n 50"
  RC=1
fi

if [[ "${DASHBOARD_BUILD_FAILED}" == "1" ]]; then
  echo
  echo "!! Services restarted, but the dashboard build FAILED: the browser is still"
  echo "   served the previous dashboard/dist. Fix the build and re-run."
  RC=1
fi
exit "${RC}"
