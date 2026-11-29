#!/bin/bash
# Install (or update) the launchd agents that dispatch Zen Garden
# workflows on time from the Mac mini. Idempotent — safe to re-run after
# editing a plist or moving the repo. Uninstall with:
#   launchctl bootout gui/$(id -u)/com.zengarden.dispatch.daily
#   launchctl bootout gui/$(id -u)/com.zengarden.dispatch.welcome
#   rm ~/Library/LaunchAgents/com.zengarden.dispatch.*.plist
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
chmod +x dispatch_tick.sh

for plist in com.zengarden.dispatch.*.plist; do
  label="${plist%.plist}"
  cp "$plist" "$HOME/Library/LaunchAgents/$plist"
  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/$plist"
  echo "loaded $label"
done

echo "--- loaded zengarden agents ---"
launchctl list | grep zengarden || { echo "NOT LOADED"; exit 1; }
