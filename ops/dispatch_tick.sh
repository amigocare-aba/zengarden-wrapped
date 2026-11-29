#!/bin/bash
# Zen Garden tick dispatcher — the Mac mini is the clock, GitHub is the engine.
#
# Measured November 2026: GitHub's `schedule` events for this repo fired
# 4–7 HOURS late every single day (and dropped outright on Nov 2 and
# Nov 15). That's documented best-effort behavior with no SLA, so the
# punctual trigger lives here instead: launchd runs this script at the
# real send times and it fires workflow_dispatch over the API. GitHub's
# own crons stay enabled as the backup lane for when this machine is off.
# Both lanes are safe to overlap: the workflows share a queuing
# concurrency group and every run is a state-driven no-op when nothing
# is due.
set -u
PATH="/opt/homebrew/bin:/usr/bin:/bin"
GH="/opt/homebrew/bin/gh"
REPO="amigocare-aba/zengarden-wrapped"
WF="${1:?usage: dispatch_tick.sh <workflow-file.yml> [--auth-check]}"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S %Z') [$WF] $*"; }

if [ "${2:-}" = "--auth-check" ]; then
  if "$GH" auth status >/dev/null 2>&1 && "$GH" workflow view "$WF" --repo "$REPO" >/dev/null 2>&1; then
    log "auth-check ok"
    exit 0
  fi
  log "auth-check FAILED — gh not authenticated or workflow not visible"
  exit 1
fi

for attempt in 1 2 3; do
  if OUT=$("$GH" workflow run "$WF" --repo "$REPO" 2>&1); then
    log "dispatched (attempt $attempt)"
    exit 0
  fi
  log "attempt $attempt failed: $OUT"
  sleep $((attempt * 30))
done
log "giving up after 3 attempts — GitHub's own cron remains the backup"
exit 1
