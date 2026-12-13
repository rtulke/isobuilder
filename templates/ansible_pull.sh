#!/bin/bash
# templates/ansible_pull.sh
# First-boot script: install git and Ansible, then configure this machine with
# "ansible-pull" from a git repository. Works on Debian, Ubuntu, Devuan (apt) and
# Rocky Linux, AlmaLinux, Fedora (dnf).
#
# The script runs once on the first boot. If it fails (no network, repository not
# reachable, playbook error) it stays enabled and runs again on the next boot.
set -euo pipefail

# ============================================================
# Settings — change these
# ============================================================
# Repository that holds the playbook. For a private repository use an HTTPS URL with
# a read-only token (https://user:token@host/org/repo.git) or an SSH URL together
# with SSH_KEY below.
REPO_URL="https://github.com/example/ansible-config.git"
# Branch, tag or commit to check out
REPO_BRANCH="main"
# Playbook inside the repository. ansible-pull's own default is <hostname>.yml,
# then local.yml.
PLAYBOOK="local.yml"
# Optional: private key for an SSH repository URL (must already be on the machine)
SSH_KEY=""
# Optional: extra arguments for ansible-pull, e.g. (--tags base -e env=prod)
EXTRA_ARGS=()
# Repeat every N minutes through cron (below 60: every N minutes, from 60: every
# N/60 hours); 0 = only once on the first boot
PULL_INTERVAL=0
# How long to wait for the network, in seconds
NETWORK_TIMEOUT=180

# ============================================================
# Nothing to change below
# ============================================================
CHECKOUT_DIR="/var/lib/ansible-pull"
LOGFILE="/var/log/postinstall.log"
exec > >(tee -a "$LOGFILE") 2>&1
echo "=== ansible-pull first boot started: $(date) ==="

if [[ $EUID -ne 0 ]]; then
    echo "ERROR: must be run as root" >&2
    exit 1
fi
if [[ "$REPO_URL" == *"example/ansible-config"* ]]; then
    echo "ERROR: REPO_URL in $0 still has the example value — set your repository." >&2
    exit 1
fi

# ------------------------------------------------------------
# Wait until the repository host answers
# ------------------------------------------------------------
# https://user:token@host:port/path, ssh://git@host/path and git@host:path → host
repo_host=$(printf '%s\n' "$REPO_URL" | sed -E 's#^[a-z+]+://##; s#^[^@/]*@##; s#[:/].*$##')
if [[ "$REPO_URL" == file://* || "$REPO_URL" == /* ]]; then
    repo_host=""                                        # a repository on this machine
fi
[[ -n "$repo_host" ]] && echo "Waiting for the network (host: $repo_host) ..."
waited=0
# "ahosts" also accepts a plain IP address ("hosts" would try a reverse lookup)
until [[ -z "$repo_host" ]] || getent ahosts "$repo_host" >/dev/null 2>&1; do
    if (( waited >= NETWORK_TIMEOUT )); then
        echo "ERROR: $repo_host cannot be resolved after ${NETWORK_TIMEOUT}s — retry on next boot." >&2
        exit 1
    fi
    sleep 5
    waited=$(( waited + 5 ))
done

# ------------------------------------------------------------
# Install git and Ansible
# ------------------------------------------------------------
if ! command -v ansible-pull >/dev/null 2>&1 || ! command -v git >/dev/null 2>&1; then
    echo "Installing git and Ansible ..."
    if command -v apt-get >/dev/null 2>&1; then
        export DEBIAN_FRONTEND=noninteractive
        apt-get update
        # "ansible-core" is the small package; older releases only have "ansible"
        apt-get install -y git ansible-core || apt-get install -y git ansible
    elif command -v dnf >/dev/null 2>&1; then
        dnf install -y git ansible-core
    else
        echo "ERROR: neither apt-get nor dnf found — install git and ansible by hand." >&2
        exit 1
    fi
fi

# ------------------------------------------------------------
# Run ansible-pull
# ------------------------------------------------------------
pull_cmd=(ansible-pull --url "$REPO_URL" --checkout "$REPO_BRANCH" --directory "$CHECKOUT_DIR"
          --accept-host-key --inventory "localhost,")
if [[ -n "$SSH_KEY" ]]; then
    pull_cmd+=(--private-key "$SSH_KEY")
fi
pull_cmd+=("${EXTRA_ARGS[@]}" "$PLAYBOOK")

echo "Running: ${pull_cmd[*]//:\/\/*@/:\/\/***@}"      # do not log a token
export HOME="${HOME:-/root}"                            # a boot service may start without HOME
export ANSIBLE_NOCOLOR=1
"${pull_cmd[@]}"

# ------------------------------------------------------------
# Optional: repeat regularly
# ------------------------------------------------------------
if (( PULL_INTERVAL > 0 )); then
    printf -v quoted '%q ' "${pull_cmd[@]}"
    quoted=${quoted//%/\\%}                              # "%" is special in a crontab
    if (( PULL_INTERVAL < 60 )); then
        schedule="*/$PULL_INTERVAL * * * *"
    else
        schedule="0 */$(( PULL_INTERVAL / 60 < 24 ? PULL_INTERVAL / 60 : 24 )) * * *"
        [[ $schedule == "0 */24 * * *" ]] && schedule="0 3 * * *"      # once a day
    fi
    {
        echo "# Written by the first-boot script — remove this file to stop the regular runs"
        echo "SHELL=/bin/bash"
        echo "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        echo "HOME=/root"
        echo "ANSIBLE_NOCOLOR=1"
        # --only-if-changed: do nothing unless the repository has new commits
        echo "$schedule root ${quoted}--only-if-changed >> /var/log/ansible-pull.log 2>&1"
    } > /etc/cron.d/ansible-pull
    chmod 600 /etc/cron.d/ansible-pull                  # the command may contain a token
    echo "Regular runs ($schedule): /etc/cron.d/ansible-pull"
fi

# ============================================================
# Self-disable and finish
# ============================================================
# (systems without systemd, such as Devuan, start this script from /etc/rc.local)
if command -v systemctl >/dev/null 2>&1; then
    systemctl disable postinstall.service || true
fi
echo "=== ansible-pull first boot finished: $(date) ==="
