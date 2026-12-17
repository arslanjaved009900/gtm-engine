#!/usr/bin/env bash
# Install or update the Layveo server worker on Ubuntu 24.04 (run as root).
#
#   curl -fsSL https://raw.githubusercontent.com/arslanjaved009900/gtm-engine/main/deploy/server/install.sh | sudo bash
#
# It asks for the server token made on app.layveo.com → Admin → Server workers (the answer is not shown on
# screen and never printed). It can also come from the LAYVEO_WORKER_TOKEN environment variable or --token.
# Running it again updates the code and keeps the saved token unless a new one is given.
set -euo pipefail

REPO="https://github.com/arslanjaved009900/gtm-engine"
APP_DIR=/opt/layveo-worker
STATE_DIR=/var/lib/layveo-worker
ENV_FILE=/etc/layveo-worker.env
DEFAULT_URL="https://eitfwtnsuvuxqivvgvou.supabase.co/functions/v1/gtm-engine-worker"
TOKEN="${LAYVEO_WORKER_TOKEN:-}"
URL="${GTM_WORKER_URL:-$DEFAULT_URL}"

while [ $# -gt 0 ]; do
  case "$1" in
    --token) TOKEN="$2"; shift 2 ;;
    --url) URL="$2"; shift 2 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

[ "$(id -u)" -eq 0 ] || { echo "Run this as root (sudo)." >&2; exit 1; }

if [ -z "$TOKEN" ] && [ -f "$ENV_FILE" ] && grep -q '^GTM_WORKER_TOKEN=' "$ENV_FILE"; then
  echo "Keeping the server token already saved in $ENV_FILE."
elif [ -z "$TOKEN" ]; then
  [ -r /dev/tty ] || { echo "No terminal to ask for the token: set LAYVEO_WORKER_TOKEN." >&2; exit 1; }
  printf "Paste the server token from Admin → Server workers (it won't show): " > /dev/tty
  IFS= read -rs TOKEN < /dev/tty
  printf "\n" > /dev/tty
fi
if [ -n "$TOKEN" ] && [[ ! "$TOKEN" =~ ^lvw_[A-Za-z0-9_-]{20,}$ ]]; then
  echo "That doesn't look like a Layveo server token (it starts with lvw_)." >&2; exit 1
fi

echo "Installing packages..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq git python3 python3-venv python3-pip ca-certificates >/dev/null

id layveo >/dev/null 2>&1 || useradd --system --home "$STATE_DIR" --shell /usr/sbin/nologin layveo
install -d -o layveo -g layveo -m 750 "$STATE_DIR"

echo "Getting the code..."
if [ -d "$APP_DIR/.git" ]; then
  git -C "$APP_DIR" fetch -q origin main
  git -C "$APP_DIR" reset -q --hard origin/main
else
  git clone -q --depth 50 "$REPO" "$APP_DIR"
fi
[ -x "$APP_DIR/venv/bin/pip" ] || python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q --upgrade pip
"$APP_DIR/venv/bin/pip" install -q "$APP_DIR"

if [ -n "$TOKEN" ] || [ ! -f "$ENV_FILE" ]; then
  umask 077
  {
    printf 'GTM_WORKER_TOKEN=%s\n' "$TOKEN"
    printf 'GTM_WORKER_URL=%s\n' "$URL"
    printf 'LAYVEO_WORKER_STATE=%s\n' "$STATE_DIR"
  } > "$ENV_FILE"
  chown root:layveo "$ENV_FILE"
  chmod 640 "$ENV_FILE"
fi
unset TOKEN

install -m 755 "$APP_DIR/deploy/server/layveo-worker-update" /usr/local/sbin/layveo-worker-update
install -m 644 "$APP_DIR/deploy/server/layveo-worker.service" /etc/systemd/system/layveo-worker.service
install -m 644 "$APP_DIR/deploy/server/layveo-worker-update.service" /etc/systemd/system/layveo-worker-update.service
install -m 644 "$APP_DIR/deploy/server/layveo-worker-update.timer" /etc/systemd/system/layveo-worker-update.timer
printf 'LAYVEO_WORKER_VERSION=%s\n' "$(git -C "$APP_DIR" rev-parse --short HEAD)" > /etc/layveo-worker.version

systemctl daemon-reload
systemctl enable --now layveo-worker-update.timer >/dev/null
systemctl enable layveo-worker >/dev/null
systemctl restart layveo-worker

sleep 5
if systemctl is-active --quiet layveo-worker; then
  echo "The Layveo worker is running. Within a minute, Admin → Server workers shows it online."
  echo "Logs: journalctl -u layveo-worker -f"
else
  echo "The worker did not start. Recent logs:" >&2
  journalctl -u layveo-worker -n 30 --no-pager >&2
  exit 1
fi
