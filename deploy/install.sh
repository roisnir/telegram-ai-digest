#!/usr/bin/env bash
# Installs the deploy timer: a deploy-only clone in ~/.telegram-ai-digest/repo and the systemd user units.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
state="$HOME/.telegram-ai-digest"
mkdir -p "$state" "$HOME/.config/systemd/user"
[ -d "$state/repo" ] || git clone -q "$(git -C "$here" remote get-url origin)" "$state/repo"
cp "$here"/telegram-ai-digest-deploy.{service,timer} "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now telegram-ai-digest-deploy.timer
loginctl enable-linger "$USER" || true
systemctl --user list-timers 'telegram-ai-digest-*' --no-pager
