#!/usr/bin/env bash
set -euo pipefail
dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
if [[ ${1:-} == --stop ]]; then
  systemctl --user disable --now adaptive-project.timer
  systemctl --user stop adaptive-project.service
  exit 0
fi
[[ -x "$HOME/.local/bin/adaptive-project" ]] || { echo "Install launchers first" >&2; exit 1; }
mkdir -p "$dir"
umask 077
cat >"$dir/adaptive-project.service" <<'UNIT'
[Unit]
Description=Adaptive project registry and verified Git checkpoints
[Service]
Type=oneshot
UMask=0077
ExecStart="%h/.local/bin/adaptive-project" tick
TimeoutStartSec=15min
NoNewPrivileges=yes
UNIT
cat >"$dir/adaptive-project.timer" <<'UNIT'
[Unit]
Description=Refresh Adaptive projects
[Timer]
OnStartupSec=15s
OnUnitInactiveSec=60s
AccuracySec=5s
[Install]
WantedBy=timers.target
UNIT
if [[ ${1:-} != --write-only ]]; then
  systemctl --user daemon-reload
  systemctl --user enable --now adaptive-project.timer
  systemctl --user start adaptive-project.service
fi
