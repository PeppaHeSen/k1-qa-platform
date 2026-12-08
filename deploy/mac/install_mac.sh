#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
PYTHON_BIN="$(command -v python3)"
PLIST_DST="$HOME/Library/LaunchAgents/com.k1.qa-platform.plist"

if [ ! -f "$REPO_DIR/config.json" ]; then
  cp "$REPO_DIR/config.example.json" "$REPO_DIR/config.json"
  echo "Created $REPO_DIR/config.json from config.example.json (please review paths)."
fi

mkdir -p "$REPO_DIR/data" "$HOME/Library/LaunchAgents"

sed \
  -e "s|__PYTHON_BIN__|$PYTHON_BIN|g" \
  -e "s|__REPO_DIR__|$REPO_DIR|g" \
  -e "s|__USER_LOCAL_BIN__|$HOME/.local/bin|g" \
  "$REPO_DIR/deploy/mac/com.k1.qa-platform.plist.template" > "$PLIST_DST"

launchctl unload "$PLIST_DST" 2>/dev/null || true
launchctl load -w "$PLIST_DST"

sleep 1
curl -fsS http://127.0.0.1:8765/api/health && echo ""
echo "K1 QA Platform installed & running via launchd ($PLIST_DST)"
