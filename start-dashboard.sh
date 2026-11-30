#!/usr/bin/env bash
# Dashboard launcher / systemd helper.
# Usage:
#   ./start-dashboard.sh                 # start systemd service (or foreground fallback)
#   ./start-dashboard.sh --host <IP>     # same; default host is 192.168.99.201
#   ./start-dashboard.sh -kill           # stop systemd service / leftover processes
# Under systemd (INVOCATION_ID set), runs the dashboard in the foreground.
set -euo pipefail
cd "$(dirname "$0")"

SERVICE_NAME="openrobotsoul-dashboard.service"
DEFAULT_HOST="192.168.99.201"
HOST="$DEFAULT_HOST"
KILL=0
FOREGROUND=0

usage() {
  echo "用法: $0 [--host <IP>] [-kill|--kill] [--foreground]" >&2
  echo "  默认 --host ${DEFAULT_HOST}" >&2
  echo "  -kill        停止 systemd 服务并清理残留进程" >&2
  echo "  --foreground 前台运行（不经过 systemd）" >&2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host|-host)
      HOST="${2:-}"
      if [[ -z "$HOST" ]]; then
        echo "缺少 --host 参数值" >&2
        usage
        exit 2
      fi
      shift 2
      ;;
    --kill|-kill)
      KILL=1
      shift
      ;;
    --foreground|-foreground)
      FOREGROUND=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "未知参数: $1" >&2
      usage
      exit 2
      ;;
  esac
done

if [[ "$HOST" == "0.0.0.0" || "$HOST" == "::" ]]; then
  echo "不能绑定通配地址，请传入具体 IP，例如 ${DEFAULT_HOST}" >&2
  exit 2
fi

load_runtime_env() {
  if [[ -f "$HOME/.openrobotsoul-go2.env" ]]; then
    set -a
    # shellcheck disable=SC1090
    . "$HOME/.openrobotsoul-go2.env"
    set +a
  fi
  # 方案 A：唤醒后按 KWS 时间戳裁剪 ASR 音频（默认关闭，这里显式打开）
  # 已在环境或 ~/.openrobotsoul-go2.env 中设置时保留原值。
  export ROBOTSOUL_VOICE_WAKE_CROP="${ROBOTSOUL_VOICE_WAKE_CROP:-1}"
  export ROBOTSOUL_VOICE_WAKE_GUARD_MS="${ROBOTSOUL_VOICE_WAKE_GUARD_MS:-80}"
  export ROBOTSOUL_VOICE_COMMAND_PREROLL_MS="${ROBOTSOUL_VOICE_COMMAND_PREROLL_MS:-120}"
}

run_dashboard() {
  load_runtime_env
  exec .venv/bin/python -m robotsoul dashboard \
    --host "$HOST" \
    --port 8765 \
    --tls-cert certs/dashboard.crt \
    --tls-key certs/dashboard.key
}

# Started by systemd: stay in foreground as the service main process.
if [[ -n "${INVOCATION_ID:-}" ]]; then
  run_dashboard
fi

# Prints "system" or "user" if the unit is installed; empty otherwise.
service_scope() {
  if systemctl cat "$SERVICE_NAME" &>/dev/null; then
    echo system
  elif systemctl --user cat "$SERVICE_NAME" &>/dev/null; then
    echo user
  fi
}

ctl() {
  local scope="$1"
  shift
  if [[ "$scope" == "system" ]]; then
    if [[ "$(id -u)" -eq 0 ]]; then
      systemctl "$@"
    elif sudo -n true 2>/dev/null; then
      sudo -n systemctl "$@"
    else
      sudo systemctl "$@"
    fi
  else
    systemctl --user "$@"
  fi
}

kill_leftover_processes() {
  local pids
  pids="$(pgrep -f '[p]ython -m robotsoul dashboard' || true)"
  if [[ -n "$pids" ]]; then
    # shellcheck disable=SC2086
    kill $pids 2>/dev/null || true
    sleep 1
    pids="$(pgrep -f '[p]ython -m robotsoul dashboard' || true)"
    if [[ -n "$pids" ]]; then
      # shellcheck disable=SC2086
      kill -9 $pids 2>/dev/null || true
    fi
  fi
}

SCOPE="$(service_scope)"

if [[ "$KILL" -eq 1 ]]; then
  if [[ -n "$SCOPE" ]]; then
    ctl "$SCOPE" stop "$SERVICE_NAME" || true
    echo "已停止 ${SERVICE_NAME} (${SCOPE})"
  else
    echo "未安装 ${SERVICE_NAME}，改为结束本机 dashboard 进程"
  fi
  kill_leftover_processes
  exit 0
fi

# Prefer the installed unit unless the caller asked for a foreground debug run.
if [[ "$FOREGROUND" -eq 0 ]] && [[ -n "$SCOPE" ]]; then
  if [[ "$HOST" != "$DEFAULT_HOST" ]]; then
    echo "警告: 服务默认绑定 ${DEFAULT_HOST}；当前 --host ${HOST} 仅在 --foreground 时生效" >&2
  fi
  ctl "$SCOPE" start "$SERVICE_NAME"
  if [[ "$SCOPE" == "system" ]]; then
    systemctl --no-pager --full status "$SERVICE_NAME" || true
  else
    systemctl --user --no-pager --full status "$SERVICE_NAME" || true
  fi
  exit 0
fi

run_dashboard
