#!/usr/bin/env bash
# Deploy code to the VPS and restart the bot.
# Needs DEPLOY_HOST (e.g. ubuntu@your-server) and optionally DEPLOY_KEY in the environment or .env.
# Usage: ./deploy.sh            deploy code + restart
#        ./deploy.sh backup     pull state.json from the server into backups/
set -euo pipefail

cd "$(dirname "$0")"
if [[ -f .env ]]; then
  DEPLOY_HOST="${DEPLOY_HOST:-$(grep -E '^DEPLOY_HOST=' .env | cut -d= -f2- || true)}"
  DEPLOY_KEY="${DEPLOY_KEY:-$(grep -E '^DEPLOY_KEY=' .env | cut -d= -f2- || true)}"
fi
HOST="${DEPLOY_HOST:?Set DEPLOY_HOST, e.g. ubuntu@your-server}"
KEY="${DEPLOY_KEY:-$HOME/.ssh/id_ed25519}"
KEY="${KEY/#\~/$HOME}"
REMOTE_DIR="UQMCDiscordBot"
SSH="ssh -i $KEY"

cd "$(dirname "$0")"

if [[ "${1:-}" == "backup" ]]; then
  mkdir -p backups
  out="backups/state-$(date +%Y%m%d-%H%M%S).json"
  scp -i "$KEY" "$HOST:$REMOTE_DIR/state.json" "$out"
  echo "Saved $out"
  exit 0
fi

# Never overwrite the server's live state or secrets.
rsync -av \
  --exclude .venv --exclude __pycache__ --exclude .git --exclude .vscode \
  --exclude backups --exclude state.json --exclude calendar.json --exclude google-sa.json --exclude .env \
  -e "$SSH" ./ "$HOST:$REMOTE_DIR/"

$SSH "$HOST" "cd $REMOTE_DIR && .venv/bin/pip install -q -r requirements.txt && sudo systemctl restart uqmc-bot && sleep 5 && systemctl is-active uqmc-bot && sudo journalctl -u uqmc-bot -n 5 --no-pager"
