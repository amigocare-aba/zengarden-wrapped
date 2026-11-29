# ops/ — the punctual trigger lane

**Problem (measured, November 2026):** GitHub's `schedule` events for this
repo fired **4–7 hours late every single day** and were dropped outright
twice (Nov 2, Nov 15). GitHub documents `schedule` as best-effort with no
SLA and the status page stays green through all of it. The "noon" leaderboard
tick actually ran at 5–7 PM all month. For the welcome send-time experiment,
whose whole point is *when* the card posts, that is fatal.

**Fix — two trigger lanes, one engine:**

| Lane | Source | Punctual? | Survives |
|---|---|---|---|
| Primary | launchd on Alex's always-on Mac mini → `gh workflow run` | to the minute, local ET time (DST-proof) | GitHub cron backlog/drops |
| Backup | GitHub's own cron ticks (unchanged, hours late) | no | the mini being off |

Both lanes invoke the **same** GitHub Actions workflows, so the CI test
gate, secrets, public audit trail, and state commits are identical. Overlap
is safe by design: the workflows share a queuing concurrency group and
every run re-reads `posted_state.json`, so whichever trigger lands first
posts and everything after it is a no-op. The Monday catch-up lane in
`zen_garden_weekly_auto.py` remains the deep backstop.

## Files

- `dispatch_tick.sh` — fires `workflow_dispatch` with 3 retries; `--auth-check` verifies without dispatching
- `com.zengarden.dispatch.daily.plist` — weekly-points.yml at 11:07 / 13:37 / 16:07 / 18:37 ET
- `com.zengarden.dispatch.welcome.plist` — welcome.yml at 9:31 / 10:01 / 13:07 / 13:52 / 19:07 / 19:52 ET
- `install_dispatch.sh` — copies plists to `~/Library/LaunchAgents` and loads them (idempotent)

## Operations

```bash
./install_dispatch.sh                                  # install or update after edits
tail -5 ~/Library/Logs/zengarden-dispatch-*.log        # did ticks fire?
launchctl list | grep zengarden                        # agents loaded?
./dispatch_tick.sh weekly-points.yml --auth-check      # gh auth still good?
```

Requirements on the mini: stays on (`pmset -g` → `sleep 0`), stays logged
in (launchd gui agents), `gh` authenticated via keychain. If the mini is
ever retired, GitHub's cron lane keeps everything limping (hours late)
until these agents move to the new machine.
