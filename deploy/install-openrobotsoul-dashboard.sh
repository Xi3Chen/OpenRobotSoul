#!/usr/bin/env bash
# Install OpenRobotSoul Dashboard as a boot-time systemd service.
# Usage:
#   ./deploy/install-openrobotsoul-dashboard.sh           # system unit (needs sudo)
#   ./deploy/install-openrobotsoul-dashboard.sh --user    # user unit (no sudo; enable linger for boot)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SERVICE_NAME="openrobotsoul-dashboard.service"
MODE="system"

if [[ "${1:-}" == "--user" ]]; then
  MODE="user"
elif [[ -n "${1:-}" ]]; then
  echo "用法: $0 [--user]" >&2
  exit 2
fi

if [[ "$MODE" == "user" ]]; then
  UNIT_SRC="$ROOT/deploy/openrobotsoul-dashboard.user.service"
  UNIT_DST="$HOME/.config/systemd/user/$SERVICE_NAME"
  mkdir -p "$(dirname "$UNIT_DST")"
  install -m 0644 "$UNIT_SRC" "$UNIT_DST"
  systemctl --user daemon-reload
  systemctl --user enable "$SERVICE_NAME"
  # Linger keeps the user manager (and this unit) available after logout / on boot.
  if command -v loginctl >/dev/null; then
    if ! loginctl show-user "$USER" -p Linger 2>/dev/null | grep -q 'Linger=yes'; then
      if sudo -n loginctl enable-linger "$USER" 2>/dev/null; then
        echo "已启用 linger: $USER"
      else
        echo "提示: 开机自启需要 linger，请执行: sudo loginctl enable-linger $USER"
      fi
    fi
  fi
  systemctl --user restart "$SERVICE_NAME"
  systemctl --user --no-pager --full status "$SERVICE_NAME" || true
  echo "已安装用户服务: $UNIT_DST"
  echo "管理: systemctl --user start|stop|status $SERVICE_NAME"
  echo "或:   $ROOT/start-dashboard.sh / $ROOT/start-dashboard.sh -kill"
  exit 0
fi

UNIT_SRC="$ROOT/deploy/openrobotsoul-dashboard.service"
if [[ "$(id -u)" -ne 0 ]] && ! sudo -n true 2>/dev/null; then
  echo "安装系统服务需要 sudo。请在终端执行:"
  echo "  sudo $0"
  echo "若暂时不能 sudo，可改用用户服务:"
  echo "  $0 --user"
  exit 1
fi

run() {
  if [[ "$(id -u)" -eq 0 ]]; then
    "$@"
  else
    sudo "$@"
  fi
}

run install -m 0644 "$UNIT_SRC" "/etc/systemd/system/$SERVICE_NAME"
run systemctl daemon-reload
run systemctl enable "$SERVICE_NAME"
run systemctl restart "$SERVICE_NAME"
run systemctl --no-pager --full status "$SERVICE_NAME" || true
echo "已安装系统服务: /etc/systemd/system/$SERVICE_NAME"
echo "管理: sudo systemctl start|stop|status $SERVICE_NAME"
echo "或:   $ROOT/start-dashboard.sh / $ROOT/start-dashboard.sh -kill"
