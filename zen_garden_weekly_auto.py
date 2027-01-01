"""
Zen Garden Weekly Points — Automated Extractor
================================================
Reads weekly_config.json, pulls Slack data, calculates points, and outputs:
  - zen_garden_weekly.json  (cumulative, powers the webpage)
  - weekly_reports/weekN.csv (permanent record)
  - weekly_summary.txt      (Slack-ready text)
  - run_status.json         (audit artifact for admin page)

Points rules:
  1 pt  — Post a top-level message (not a group activity)
  2 pts — Comment on someone's post (once per thread, first reply only)
          Cannot earn comment points on group activity threads.
  5 pts — Group activity photo: post has image + @mentions.
          Poster AND each tagged person receive 5 pts.

Usage:
  python zen_garden_weekly_auto.py              # auto-detect current week
  python zen_garden_weekly_auto.py --week 2     # process specific week
  python zen_garden_weekly_auto.py --dry-run    # test without writing files
  python zen_garden_weekly_auto.py --week 2 --dry-run
"""

import os
import re
import sys
import json
import csv
import hashlib
import argparse
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

# All "what day is it?" decisions happen in Eastern time, NOT the runner's
# clock (GitHub runners are UTC). This is what makes a run that fires late
# in the evening still count as "today" — UTC flips to tomorrow at 7pm ET.
ET = ZoneInfo("America/New_York")

# ── PATHS ───────────────────────────────────────────────────────────
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(SCRIPT_DIR, "weekly_config.json")
JSON_FILE = os.path.join(SCRIPT_DIR, "zen_garden_weekly.json")
STATUS_FILE = os.path.join(SCRIPT_DIR, "run_status.json")
STATE_FILE = os.path.join(SCRIPT_DIR, "posted_state.json")
SUMMARY_FILE = os.path.join(SCRIPT_DIR, "weekly_summary.txt")
REPORTS_DIR = os.path.join(SCRIPT_DIR, "weekly_reports")

# Google Drive CSV path (only works locally, not in GitHub Actions)
GDRIVE_CSV_DIR = os.path.join(
    os.path.expanduser("~"),
    "Library/CloudStorage",
    "GoogleDrive-alex.arevalo@amigocareaba.com",
    "Shared drives/10 OBM/x. Zen Garden/Data - Weekly CSV"
)

# ── SECRETS ─────────────────────────────────────────────────────────
# Tokens must be set as environment variables (or GitHub Actions secrets).
# For local use: export SLACK_BOT_TOKEN=xoxb-... && export SLACK_USER_TOKEN=xoxp-...
# Or create a .env file and source it: source .env
BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
USER_TOKEN = os.environ.get("SLACK_USER_TOKEN", "")

if not BOT_TOKEN or not USER_TOKEN:
    # Try loading from .env file — but DO NOT override env vars that are already set
    # (even to empty string). This lets `SLACK_WEBHOOK_URL= python script.py` actually
    # disable the webhook for safe testing.
    env_path = os.path.join(SCRIPT_DIR, ".env")
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, val = line.split("=", 1)
                    os.environ.setdefault(key.strip(), val.strip())
        BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
        USER_TOKEN = os.environ.get("SLACK_USER_TOKEN", "")

    if not BOT_TOKEN or not USER_TOKEN:
        print("❌ Missing Slack tokens. Set SLACK_BOT_TOKEN and SLACK_USER_TOKEN as environment variables.")
        print("   Or create a .env file with:")
        print("     SLACK_BOT_TOKEN=xoxb-...")
        print("     SLACK_USER_TOKEN=xoxp-...")
        sys.exit(1)

SLACK_WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL", "")


def post_to_slack(text, must_succeed=True):
    """Post a message to Slack via incoming webhook.

    Verifies HTTP status is 200 and body is "ok". Raises RuntimeError if
    must_succeed=True (default) and delivery fails — this makes the GitHub
    Action fail loudly so the failure alert fires.
    """
    if not SLACK_WEBHOOK_URL:
        print("⚠️  No SLACK_WEBHOOK_URL set — skipping Slack post")
        return False
    payload = json.dumps({"text": text}).encode("utf-8")
    req = urllib.request.Request(
        SLACK_WEBHOOK_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            body = resp.read().decode("utf-8", errors="replace").strip()
        if status == 200 and body.lower() == "ok":
            print(f"📣 Posted to Slack (HTTP {status}, body={body!r})")
            return True
        msg = f"Slack post returned unexpected response: HTTP {status}, body={body!r}"
        print(f"⚠️  {msg}")
        if must_succeed:
            raise RuntimeError(msg)
        return False
    except Exception as e:
        print(f"⚠️  Slack post failed: {e}")
        if must_succeed:
            raise
        return False


def validate_json_written(path, required_keys=None):
    """Load a JSON file we just wrote to confirm it parses and has expected keys.

    Prevents downstream consumers (weekly.html, wrapped page) from seeing
    a corrupted file. Raises RuntimeError on failure so the CI job fails.
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        raise RuntimeError(f"Invalid JSON at {path}: {e}")
    if required_keys:
        missing = [k for k in required_keys if k not in data]
        if missing:
            raise RuntimeError(f"{path} missing required keys: {missing}")
    return data


# ── CONFIG VALIDATION ───────────────────────────────────────────────

def load_and_validate_config():
    """Load weekly_config.json and validate all fields."""
    if not os.path.exists(CONFIG_FILE):
        print(f"❌ Config file not found: {CONFIG_FILE}")
        sys.exit(1)

    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        try:
            config = json.load(f)
        except json.JSONDecodeError as e:
            print(f"❌ Invalid JSON in config: {e}")
            sys.exit(1)

    errors = []

    # Required top-level fields
    for field in ["year", "weeks", "roles"]:
        if field not in config:
            errors.append(f"Missing required field: '{field}'")

    # Validate weeks array
    weeks = config.get("weeks", [])
    if not isinstance(weeks, list) or len(weeks) == 0:
        errors.append("'weeks' must be a non-empty array")
    else:
        seen_pairs = set()
        for i, week in enumerate(weeks):
            prefix = f"weeks[{i}]"

            for field in ["week_number", "start", "end", "skip"]:
                if field not in week:
                    errors.append(f"{prefix}: missing '{field}'")

            wn = week.get("week_number")
            month = week.get("month", "")
            if not isinstance(wn, int) or wn < 1:
                errors.append(f"{prefix}: 'week_number' must be a positive integer")
            else:
                pair = (month, wn)
                if pair in seen_pairs:
                    errors.append(f"{prefix}: duplicate (month={month}, week_number={wn})")
                else:
                    seen_pairs.add(pair)

            try:
                start = datetime.strptime(week.get("start", ""), "%Y-%m-%d")
                end = datetime.strptime(week.get("end", ""), "%Y-%m-%d")
                if start >= end:
                    errors.append(f"{prefix}: 'start' must be before 'end'")
            except ValueError:
                errors.append(f"{prefix}: dates must be YYYY-MM-DD format")

            if not isinstance(week.get("skip"), bool):
                errors.append(f"{prefix}: 'skip' must be true or false")

    # Validate roles
    roles = config.get("roles", {})
    if not isinstance(roles, dict) or len(roles) == 0:
        errors.append("'roles' must be a non-empty object")

    if errors:
        print("❌ Config validation failed:")
        for e in errors:
            print(f"   • {e}")
        sys.exit(1)

    return config


def config_hash(config):
    """Generate a short hash of the config for audit purposes."""
    raw = json.dumps(config, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


# ── SLACK API HELPERS ──────────────────────────────────────────────

def make_clients():
    return WebClient(token=BOT_TOKEN), WebClient(token=USER_TOKEN)


def get_channel_id(bot_client, name):
    cursor = None
    while True:
        result = _slack_retry(
            lambda c=cursor: bot_client.conversations_list(
                types="public_channel", limit=200, cursor=c
            ),
            "conversations.list",
        )
        for ch in result["channels"]:
            if ch["name"] == name:
                return ch["id"]
        cursor = result.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    raise Exception(f"Channel '#{name}' not found.")


# Transient Slack errors worth retrying alongside rate limits — a single 5xx
# must not cost anyone their points.
_RETRYABLE_ERRS = ("ratelimited", "internal_error", "service_unavailable", "fatal_error")


def _slack_retry(fn, what, max_retries=4):
    """Run a Slack API call; retry rate limits (honoring Retry-After, bounded)
    and transient server errors. Anything else raises immediately; persistent
    failures raise after max_retries so they are loud, never silent."""
    delay = 5.0
    for attempt in range(1, max_retries + 1):
        try:
            return fn()
        except SlackApiError as e:
            err = e.response.get("error") if getattr(e, "response", None) else ""
            if err not in _RETRYABLE_ERRS or attempt == max_retries:
                raise
            retry_after = 0
            try:
                retry_after = float(e.response.headers.get("Retry-After", 0))
            except (AttributeError, TypeError, ValueError):
                pass
            wait = min(max(retry_after, delay), 60)  # cap so we don't stall CI
            print(f"⏳ {what} {err} (attempt {attempt}/{max_retries}), retrying in {wait:.0f}s")
            time.sleep(wait)
            delay *= 2


def _board_excluded_usernames():
    """Shared non-person logins (e.g. the brand 'socials' account) that must
    never appear on a wellness board, listed in weekly_config.json."""
    try:
        with open(CONFIG_FILE) as f:
            return set(json.load(f).get("board_exclude_usernames", []))
    except (OSError, json.JSONDecodeError):
        return set()


def _member_display_name(u):
    """Deactivated members often lose the top-level real_name field but keep
    their profile — fall back through it before settling for the username."""
    profile = u.get("profile") or {}
    return (u.get("real_name") or profile.get("real_name")
            or profile.get("display_name") or u.get("name"))


def get_users(user_client):
    """Fetch workspace users (rate-limit safe) — deactivated accounts INCLUDED,
    so a person who leaves mid-month keeps the points they earned on this
    month's boards (Dec 2026: two departed teammates were erased, and the
    wrapped also dropped every reply credit in the threads they had started)."""
    excluded = _board_excluded_usernames()
    result = _slack_retry(user_client.users_list, "users.list")
    users = {}
    for u in result["members"]:
        if not u["is_bot"] and u["id"] != "USLACKBOT" and u.get("name") not in excluded:
            users[u["id"]] = _member_display_name(u)
    return users


def get_all_messages(bot_client, channel_id, oldest_ts, latest_ts):
    """Fetch ALL messages where start <= ts < end (rate-limit safe)."""
    messages = []
    cursor = None
    while True:
        result = _slack_retry(
            lambda c=cursor: bot_client.conversations_history(
                channel=channel_id,
                oldest=str(oldest_ts),
                latest=str(latest_ts),
                limit=200,
                cursor=c,
            ),
            "conversations.history",
        )
        messages.extend(result["messages"])
        cursor = result.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    return messages


def get_replies(bot_client, channel_id, thread_ts, oldest_ts, latest_ts):
    """Fetch all replies in a thread within the date window.

    Rate limits RETRY (and raise if persistent) — silently returning []
    here would undercount comment points with no visible error. Only a
    genuinely missing/inaccessible thread returns [].
    """
    try:
        result = _slack_retry(
            lambda: bot_client.conversations_replies(
                channel=channel_id,
                ts=thread_ts,
                oldest=str(oldest_ts),
                latest=str(latest_ts),
                limit=200,
            ),
            "conversations.replies",
        )
        return result["messages"][1:]  # skip parent
    except SlackApiError as e:
        err = e.response.get("error") if getattr(e, "response", None) else ""
        if err in ("thread_not_found", "message_not_found", "channel_not_found"):
            return []  # thread genuinely gone — nothing to count
        raise  # anything else must fail the run, never silently drop replies


# ── BONUS GRANTS ───────────────────────────────────────────────────
# Leadership/Admin can award bonus points by posting in the channel:
#   🎁 +15 @person @person — feedback poll
#   bonus +15 @person — reason
# The keyword (🎁 / :gift: / "bonus") is REQUIRED so casual "+1 @name"
# messages never trigger a grant. Everyone @-mentioned gets the amount.
# The grant message itself earns no post/group points.

BONUS_MAX_PER_GRANT = 25
BONUS_GRANTER_ROLES = {"Leadership", "Admin"}
_BONUS_RE = re.compile(
    r"^\s*(?:(?:🎁|:gift:)\s*(?:bonus\b)?|bonus\b)[\s:,\-–—]*\+?\s*(\d{1,3})\b",
    re.IGNORECASE,
)


def _parse_bonus_amount(text):
    """Return the bonus amount if `text` is a grant command, else None."""
    m = _BONUS_RE.match(text or "")
    if not m:
        return None
    amt = int(m.group(1))
    return amt if amt > 0 else None


# ── HELPERS ────────────────────────────────────────────────────────

def extract_mentions(text):
    """Extract user IDs from Slack @mentions like <@U12345>."""
    return re.findall(r'<@(U[A-Z0-9]+)>', text or '')


def has_image(msg):
    """Check if a message has an image attachment."""
    for f in msg.get("files", []):
        if f.get("mimetype", "").startswith("image/"):
            return True
    return False


def build_role_map(users, roles_config):
    """Build uid->role mapping from config roles and Slack user list."""
    role_map = {}
    for role_name, names in roles_config.items():
        for rname in names:
            for uid, uname in users.items():
                if uname.lower() == rname.lower():
                    role_map[uid] = role_name
    return role_map


def get_role(uid, role_map):
    return role_map.get(uid, "RBT")


# ── WRITE STATUS ──────────────────────────────────────────────────

def write_status(status_data):
    """Write run_status.json (powers admin.html).

    Persists `last_error` across runs so a Sunday failure stays visible on
    the admin page even after Monday's no_op overwrites `status`. The banner
    clears only when a run of the SAME action later succeeds.
    """
    prev_error = None
    try:
        with open(STATUS_FILE, "r", encoding="utf-8") as f:
            prev_error = json.load(f).get("last_error")
    except (OSError, ValueError):
        pass

    if status_data.get("status") == "error":
        status_data["last_error"] = {
            "at": status_data.get("last_run"),
            "action": status_data.get("action"),
            "month": status_data.get("month"),
            "errors": status_data.get("errors", []),
            "run_url": os.environ.get("GITHUB_RUN_URL", ""),
        }
    elif prev_error:
        recovered = (
            status_data.get("status") in ("success", "no_post")
            and status_data.get("action") == prev_error.get("action")
        )
        if not recovered:
            status_data["last_error"] = prev_error

    with open(STATUS_FILE, "w", encoding="utf-8") as f:
        json.dump(status_data, f, indent=2, ensure_ascii=False)


# ── MAIN ───────────────────────────────────────────────────────────

# ── MAIN ───────────────────────────────────────────────────────────

def load_posted_state():
    """What has actually been posted to Slack, surviving across runs.

    GitHub's scheduler can fire us late, twice, or not at all (their docs:
    schedule events are delayed under load and can be dropped entirely).
    So every run decides from THIS state — "what's missing?" — instead of
    trusting that it was woken up exactly once, on time, on the right day.
    """
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_posted_state(**updates):
    state = load_posted_state()
    state.update(updates)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
        f.write("\n")


def most_recent_sunday(today):
    """The Sunday of the current week (today itself when today is Sunday)."""
    return today - timedelta(days=(today.weekday() + 1) % 7)


def decide_action(today, state, config):
    """Pure decision from date + posted state: (action, target_month, reason).

    Rules, in priority order:
      1. Monthly recap — due on the 1st; healed through day 3 if a run
         never landed on the 1st.
      2. Weekly leaderboard — due on Sunday; healed on Monday if no run
         landed all Sunday. (Beyond Monday the data window would bleed
         into the new week, so we stop chasing.)
      3. Otherwise nothing is due (the exchange reminder is decided
         separately — it is day-of-month based, not backlog based).

    Extra ticks on a day something was already posted fall through to
    "nothing due", which is what makes multiple daily cron slots safe.
    """
    if today.day <= 3:
        prev_day = today.replace(day=1) - timedelta(days=1)
        prev_label = _current_month_label(prev_day, config)
        if prev_label and state.get("last_monthly") != prev_label:
            reason = "scheduled" if today.day == 1 else "catch-up — no run landed on the 1st"
            return "monthly", prev_label, reason

    sunday = most_recent_sunday(today)
    if (today - sunday).days <= 1:
        label = _current_month_label(sunday, config)
        if label:
            if str(state.get("last_weekly_sunday", "")) >= sunday.isoformat():
                return None, None, f"weekly_already_posted_{sunday.isoformat()}"
            reason = "scheduled" if today == sunday else "catch-up — no run landed on Sunday"
            return "weekly", label, reason

    return None, None, "nothing_due"


def _current_month_label(today, config):
    """Find the month whose start/end date range includes `today`."""
    for label, info in config.get("months", {}).items():
        try:
            start = datetime.strptime(info["start"], "%Y-%m-%d").date()
            end = datetime.strptime(info["end"], "%Y-%m-%d").date()
        except (KeyError, ValueError):
            continue
        if start <= today <= end:
            return label
    return None


def _cap_name(nm):
    return " ".join(w.capitalize() if w[0].islower() else w for w in nm.split())


def _process_messages_for_points(bot_client, user_client, channel_name, oldest_ts, latest_ts, role_map, week_start_ts=None, users=None):
    """Fetch messages in [oldest_ts, latest_ts) and compute per-user points (1/2/5 rules).
    Returns dict of scores list + aggregate counts.

    If week_start_ts is set, also tallies a per-user "week_points" for events whose
    timestamp is >= week_start_ts, so callers can render a "+X this week" delta
    without a second Slack round-trip.

    Pass `users` (dict from get_users) to skip the users.list API call — the
    caller already fetched it. Avoids double-hitting Slack's Tier 2 rate limit.
    """
    channel_id = get_channel_id(bot_client, channel_name)
    if users is None:
        users = get_users(user_client)

    points = defaultdict(int)
    week_points = defaultdict(int)
    breakdown = defaultdict(lambda: {"posts": 0, "comments": 0, "group_activities": 0, "bonus_pts": 0})
    group_activity_threads = set()

    def _in_week(ts_str):
        if week_start_ts is None or not ts_str:
            return False
        try:
            return float(ts_str) >= week_start_ts
        except (TypeError, ValueError):
            return False

    messages = get_all_messages(bot_client, channel_id, oldest_ts, latest_ts)

    # Pass 1: top-level messages
    for msg in messages:
        if msg.get("subtype") in ("channel_join", "channel_leave", "bot_message"):
            continue
        uid = msg.get("user")
        if not uid or uid not in users:
            continue
        text = msg.get("text", "")
        mentions = extract_mentions(text)
        photo = has_image(msg)
        valid_mentions = [m for m in mentions if m in users and m != uid]
        in_week = _in_week(msg.get("ts"))

        # BONUS GRANT: authorized granter + keyword + amount + mentions
        bonus_amt = _parse_bonus_amount(text)
        if bonus_amt and valid_mentions and get_role(uid, role_map) in BONUS_GRANTER_ROLES:
            if bonus_amt > BONUS_MAX_PER_GRANT:
                print(f"⚠️  Bonus grant of {bonus_amt} exceeds cap — clamping to {BONUS_MAX_PER_GRANT}")
                bonus_amt = BONUS_MAX_PER_GRANT
            for m_uid in valid_mentions:
                points[m_uid] += bonus_amt
                breakdown[m_uid]["bonus_pts"] += bonus_amt
                if in_week:
                    week_points[m_uid] += bonus_amt
            print(f"🎁 Bonus: +{bonus_amt} each to {len(valid_mentions)} people (granted by {users[uid]})")
            continue  # grant message itself earns no post/group points

        if photo and len(valid_mentions) > 0:
            group_activity_threads.add(msg.get("ts"))
            points[uid] += 5
            breakdown[uid]["group_activities"] += 1
            if in_week:
                week_points[uid] += 5
            for m_uid in valid_mentions:
                points[m_uid] += 5
                breakdown[m_uid]["group_activities"] += 1
                if in_week:
                    week_points[m_uid] += 5
        else:
            points[uid] += 1
            breakdown[uid]["posts"] += 1
            if in_week:
                week_points[uid] += 1

    # Pass 2: thread replies (unique per thread per replier, skip group threads)
    for msg in messages:
        if msg.get("subtype") in ("channel_join", "channel_leave", "bot_message"):
            continue
        thread_ts = msg.get("ts")
        if thread_ts in group_activity_threads:
            continue
        if msg.get("reply_count", 0) == 0:
            continue
        parent_uid = msg.get("user")
        replies = get_replies(bot_client, channel_id, thread_ts, oldest_ts, latest_ts)
        credited = set()
        for reply in replies:
            ruid = reply.get("user")
            if not ruid or ruid not in users:
                continue
            if ruid == parent_uid or ruid in credited:
                continue
            points[ruid] += 2
            breakdown[ruid]["comments"] += 1
            credited.add(ruid)
            # Week credit follows the first (chronologically earliest) qualifying reply
            if _in_week(reply.get("ts")):
                week_points[ruid] += 2

    # Build scores list
    scores = []
    for uid, total in sorted(points.items(), key=lambda x: -x[1]):
        nm = users[uid]
        scores.append({
            "name": nm,
            "points": total,
            "week_points": week_points.get(uid, 0),
            "role": get_role(uid, role_map),
            "posts": breakdown[uid]["posts"],
            "comments": breakdown[uid]["comments"],
            "group_activities": breakdown[uid]["group_activities"],
            "bonus_pts": breakdown[uid]["bonus_pts"],
        })

    return {
        "scores": scores,
        "total_points": sum(points.values()),
        "people_scored": len(scores),
        "group_activities_found": len(group_activity_threads),
        "message_count": len(messages),
    }


def run_weekly_leaderboard(args, config, target_month, today, posting_enabled):
    """Post the running-total leaderboard for `target_month` (from month start through yesterday)."""
    month_info = config["months"][target_month]
    month_start = datetime.strptime(month_info["start"], "%Y-%m-%d").replace(tzinfo=ET)
    yesterday = today - timedelta(days=1)
    # End is end-of-day yesterday (start-of-day today, exclusive).
    # Windows are pinned to ET: naive datetimes on the UTC runner shifted
    # every boundary 5h (Dec 2026: a Dec 26 9 PM post fell out of the board).
    end_exclusive = datetime.combine(today, datetime.min.time(), tzinfo=ET)

    # "This week" delta = points earned since last Sunday, clamped to month start
    # so early-in-month posts don't count days from the previous month.
    week_start_dt = max(
        datetime.combine(today - timedelta(days=7), datetime.min.time(), tzinfo=ET),
        month_start,
    )
    week_start_ts = week_start_dt.timestamp()

    date_range_str = f"{month_start.strftime('%b %-d')} – {yesterday.strftime('%b %-d')}"
    print(f"📅 Weekly leaderboard — {target_month} · {date_range_str}")
    print(f"   Week delta window: {week_start_dt.strftime('%b %-d')} onward\n")

    bot_client, user_client = make_clients()
    print("🔍 Fetching channel & users...")
    users_all = get_users(user_client)
    role_map = build_role_map(users_all, config.get("roles", {}))
    print(f"   Found {len(users_all)} users\n")

    print("📨 Fetching messages...")
    result = _process_messages_for_points(
        bot_client, user_client, config.get("channel", "zengarden"),
        month_start.timestamp(), end_exclusive.timestamp(), role_map,
        week_start_ts=week_start_ts,
        users=users_all,  # reuse the dict we already fetched — no second users.list call
    )
    print(f"   Processed {result['message_count']} top-level messages\n")

    scores = result["scores"]
    total_pts = result["total_points"]
    people = result["people_scored"]

    print(f"📊 Top 10 for {target_month}:")
    for i, s in enumerate(scores[:10], 1):
        first = s["name"].split(" ")[0]
        print(f"   {i:>2}. {first:<20} {s['points']:>3} pts")

    month_short = target_month.split()[0]
    top3 = scores[:3]
    medals = ["🥇", "🥈", "🥉"]
    lines = [f"{medals[i]} {_cap_name(p['name'])} — {p['points']} pts" for i, p in enumerate(top3)]
    page_url = "https://amigocare-aba.github.io/zengarden-wrapped/weekly.html"

    slack_msg = (
        f"*{month_short} Progress — through {yesterday.strftime('%b %-d')}* 🌱\n\n"
        + "\n".join(lines)
        + f"\n\n{people} people · {total_pts} pts so far this month"
        + f"\n\n📊 <{page_url}|View full scoreboard>"
    )
    print("\n" + "─" * 60)
    print(slack_msg)
    print("─" * 60)

    if args.dry_run:
        print("\n🧪 DRY RUN — no files written, no post sent")
        write_status({
            "last_run": datetime.now(ET).isoformat(timespec="seconds"),
            "status": "dry_run",
            "action": "weekly",
            "month": target_month,
            "date_range": date_range_str,
            "people_scored": people,
            "total_points": total_pts,
        })
        return

    # Update weekly.json — reflect current month's cumulative
    weekly_out = {
        "month": target_month,
        "current_week": None,
        "date_range": date_range_str,
        "updated_at": today.isoformat(),
        "weeks": [],
        "cumulative": [
            {
                "name": s["name"],
                "points": s["points"],
                "role": s["role"],
                "this_week": s.get("week_points", 0),
                "bonus_pts": s.get("bonus_pts", 0),
            }
            for s in scores
        ],
    }
    with open(JSON_FILE, "w", encoding="utf-8") as f:
        json.dump(weekly_out, f, indent=2, ensure_ascii=False)
    # Verify file parses and has the keys the frontend expects
    validate_json_written(JSON_FILE, required_keys=["month", "cumulative", "updated_at"])
    print(f"\n✅ JSON → {JSON_FILE}")

    # Save weekly CSV
    os.makedirs(REPORTS_DIR, exist_ok=True)
    slug = target_month.lower().replace(" ", "_")
    csv_name = f"{slug}_through_{yesterday.strftime('%b%-d').lower()}.csv"
    csv_path = os.path.join(REPORTS_DIR, csv_name)
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["name", "role", "points", "posts", "comments", "group_activities", "bonus_pts"])
        for s in scores:
            w.writerow([s["name"], s["role"], s["points"],
                        s["posts"], s["comments"], s["group_activities"],
                        s.get("bonus_pts", 0)])
    print(f"📋 CSV → {csv_path}")

    # Also save to Google Drive if accessible (local Mac only)
    if os.path.isdir(GDRIVE_CSV_DIR):
        gdrive_csv = os.path.join(GDRIVE_CSV_DIR, csv_name)
        with open(gdrive_csv, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["name", "role", "points", "posts", "comments", "group_activities", "bonus_pts"])
            for s in scores:
                w.writerow([s["name"], s["role"], s["points"],
                            s["posts"], s["comments"], s["group_activities"],
                            s.get("bonus_pts", 0)])
        print(f"📋 Google Drive CSV → {gdrive_csv}")

    # Post to Slack
    if posting_enabled:
        post_to_slack(slack_msg)
    else:
        print("\n🔇 Slack post SUPPRESSED (--no-post or --simulate-date)")

    write_status({
        "last_run": datetime.now(ET).isoformat(timespec="seconds"),
        "status": "success" if posting_enabled else "no_post",
        "action": "weekly",
        "month": target_month,
        "date_range": date_range_str,
        "people_scored": people,
        "total_points": total_pts,
        "group_activities_found": result.get("group_activities_found", 0),
    })
    print(f"\n✅ Done — {people} people, {total_pts} pts through {yesterday.strftime('%b %-d')}")


def run_monthly_recap(args, config, target_month, today, posting_enabled):
    """Run wrapped extractor for target_month, then post monthly Slack recap."""
    print(f"🌱 Monthly recap — {target_month}\n")
    print("   Running wrapped extraction...")
    import subprocess
    # Snapshot the live-scored cumulative BEFORE the extractor runs (the
    # wrapped re-derives the month from scratch; this is our cross-check).
    pre_cumulative = {}
    try:
        with open(JSON_FILE) as f:
            weekly_snapshot = json.load(f)
        if weekly_snapshot.get("month") == target_month:
            pre_cumulative = {
                p["name"]: p.get("points", 0)
                for p in weekly_snapshot.get("cumulative", [])
            }
    except (OSError, json.JSONDecodeError):
        pass

    result = subprocess.run(
        ["python3", os.path.join(SCRIPT_DIR, "zen_garden_wrapped_auto.py"),
         "--month", target_month],
        capture_output=True, text=True
    )
    if result.stdout:
        print(result.stdout)  # always surface the extractor's log in CI
    if result.returncode != 0:
        print("⚠️  Wrapped extraction failed:")
        print(result.stderr)
        write_status({
            "last_run": datetime.now(ET).isoformat(timespec="seconds"),
            "status": "error",
            "action": "monthly",
            "month": target_month,
            "errors": [f"Wrapped extraction failed: {result.stderr[:500]}"],
        })
        sys.exit(1)
    print("   ✓ Wrapped data generated")

    wrapped_json_path = os.path.join(SCRIPT_DIR, "zen_garden_wrapped_data.json")
    if not os.path.exists(wrapped_json_path):
        print("⚠️  No wrapped JSON found after extraction.")
        sys.exit(1)
    with open(wrapped_json_path) as f:
        wrapped = json.load(f)

    # ── REGRESSION GUARD ─────────────────────────────────────────────
    # The monthly re-score can only ADD the final partial week on top of what
    # the Sunday boards already showed. If anyone's month-end total comes out
    # LOWER than their last posted cumulative, the re-score lost data (Dec
    # 2026: two departed teammates were erased and replies in their threads
    # dropped — 7 people shorted 20 pts). Fail BEFORE posting rather than
    # publish wrong finals.
    month_board = {p["name"]: p.get("pts", 0) for p in wrapped.get("all_active", [])}
    print("\n📋 Final board (re-scored):")
    for p in wrapped.get("all_active", []):
        print(f"   {p.get('pts', 0):>4}  {p['name']}")
    if pre_cumulative:
        regressions = [
            f"{name}: {month_board.get(name, 0)} < {pts} (last weekly board)"
            for name, pts in pre_cumulative.items()
            if month_board.get(name, 0) < pts
        ]
        if regressions:
            print("\n❌ REGRESSION GUARD: month-end totals BELOW the live-scored boards:")
            for r in regressions:
                print(f"   ::error::{r}")
            write_status({
                "last_run": datetime.now(ET).isoformat(timespec="seconds"),
                "status": "error",
                "action": "monthly",
                "month": target_month,
                "errors": ["Regression guard: " + "; ".join(regressions)[:800]],
            })
            sys.exit(1)
        print(f"\n🛡️  Regression guard passed ({len(pre_cumulative)} people ≥ last board)")
    else:
        print("\n🛡️  Regression guard skipped — no live cumulative for this month "
              "(re-run after rollover, or first month)")

    top3 = wrapped.get("all_active", [])[:3]
    medals = ["🥇", "🥈", "🥉"]
    lines = [f"{medals[i]} {_cap_name(p['name'])} — {p['pts']} pts" for i, p in enumerate(top3)]

    wrapped_url = "https://amigocare-aba.github.io/zengarden-wrapped/index_wrapped.html"
    form_url = config.get("exchange_form_url", "")
    month_short = target_month.split()[0]
    # Advertise the same close date the deadline-day reminder (and the Apps
    # Script that actually closes the form) are driven by.
    close_dt = today.replace(day=_exchange_deadline_day(config))
    close_str = close_dt.strftime("%A %B %-d")

    monthly_msg = (
        f"*{month_short} Wrapped — final monthly totals* 🌱\n\n"
        + "\n".join(lines)
        + f"\n\nSee your full {month_short} recap → <{wrapped_url}|wrapped page>"
        + "\nDon't forget to tap your name to share your results on social! 📸"
        + f"\n\n🎁 Redeem your points → <{form_url}|form>"
        + f"\nForm closes {close_str}"
    )
    print("\n" + "─" * 60)
    print(monthly_msg)
    print("─" * 60)

    if args.dry_run:
        print("\n🧪 DRY RUN — no post sent")
        write_status({
            "last_run": datetime.now(ET).isoformat(timespec="seconds"),
            "status": "dry_run",
            "action": "monthly",
            "month": target_month,
        })
        return

    if posting_enabled:
        post_to_slack(monthly_msg)
    else:
        print("\n🔇 Slack post SUPPRESSED (--no-post or --simulate-date)")

    # Reset weekly.json for the new month — populated with the NEW month's
    # label + date range so weekly.html shows a proper header even before the
    # first Sunday leaderboard runs. Cumulative stays empty; the frontend
    # renders an "awaiting first week" empty state until Sunday.
    new_month_label = _current_month_label(today, config)
    new_month_start_str = ""
    if new_month_label and new_month_label in config.get("months", {}):
        try:
            nm_start = datetime.strptime(config["months"][new_month_label]["start"], "%Y-%m-%d").date()
            new_month_start_str = f"{nm_start.strftime('%b %-d')} – {today.strftime('%b %-d')}"
        except (KeyError, ValueError):
            new_month_start_str = today.strftime("%b %-d")
    reset_json = {
        "month": new_month_label,
        "current_week": None,
        "date_range": new_month_start_str,
        "updated_at": today.isoformat(),
        "weeks": [],
        "cumulative": [],
    }
    with open(JSON_FILE, "w", encoding="utf-8") as f:
        json.dump(reset_json, f, indent=2, ensure_ascii=False)
    validate_json_written(JSON_FILE, required_keys=["month", "cumulative", "updated_at"])
    print(f"\n♻️  Reset {JSON_FILE} for new month")

    write_status({
        "last_run": datetime.now(ET).isoformat(timespec="seconds"),
        "status": "success" if posting_enabled else "no_post",
        "action": "monthly",
        "month": target_month,
        "form_url": form_url,
        "wrapped_url": wrapped_url,
    })
    print(f"\n✅ Done — {target_month} recap posted")


def _exchange_deadline_day(config):
    """Day-of-month the exchange form closes (clamped 2–28 so it exists in every month)."""
    try:
        day = int(config.get("exchange_deadline_day", 8))
    except (TypeError, ValueError):
        day = 8
    return max(2, min(28, day))


def maybe_post_exchange_reminder(args, config, today, posting_enabled):
    """On the exchange deadline day, post a last-call reminder for the form.

    Runs in addition to whatever else the day does — the deadline day can
    land on a Sunday (e.g. Nov 8, 2026), in which case the weekly leaderboard
    posts first and this follows it. The form itself is closed at end of day
    by the Apps Script attached to the Google Form (see
    exchange_form_apps_script.gs), which also emails HR.

    Returns True if today is the deadline day.
    """
    if today.day != _exchange_deadline_day(config):
        return False
    # With several cron slots a day, only the first tick posts the reminder.
    if load_posted_state().get("last_reminder_date") == today.isoformat():
        print("⏭️  Exchange reminder already posted today — skipping")
        return False
    form_url = config.get("exchange_form_url", "")
    if not form_url:
        print("⚠️  exchange_form_url missing from config — skipping exchange reminder")
        return False
    # The month being redeemed is the one that just wrapped (Nov 8 → October points).
    prev_month = _current_month_label(today.replace(day=1) - timedelta(days=1), config)
    label = f"{prev_month.split()[0]} " if prev_month else ""
    reminder_msg = (
        f"⏰ *Last call — the {label}point exchange form closes tonight!* 🎁\n\n"
        f"Haven't cashed in your {label}points yet? Submit before midnight → <{form_url}|Exchange Form>\n"
        f"Bonuses land on the following paycheck 💸"
    )
    print("\n" + "─" * 60)
    print(reminder_msg)
    print("─" * 60)
    if args.dry_run:
        print("🧪 DRY RUN — exchange reminder not sent")
        return True
    if posting_enabled:
        post_to_slack(reminder_msg)
        save_posted_state(last_reminder_date=today.isoformat())
        print("✅ Exchange-form last-call reminder posted")
    else:
        print("🔇 Exchange reminder SUPPRESSED (--no-post or --simulate-date)")
    return True


def main():
    parser = argparse.ArgumentParser(description="Zen Garden — daily runner (weekly leaderboards + monthly recaps)")
    parser.add_argument("--dry-run", action="store_true", help="Preview without writing files or posting")
    parser.add_argument("--simulate-date", help="Simulate today's date as YYYY-MM-DD (auto-suppresses Slack posting)")
    parser.add_argument("--no-post", action="store_true", help="Do everything except post to Slack")
    parser.add_argument("--force-weekly", action="store_true", help="Force weekly leaderboard post (ignore day-of-week check)")
    parser.add_argument("--force-monthly", type=str, help='Force monthly recap for given month, e.g. "July 2026"')
    args = parser.parse_args()

    # Load & validate config
    config = load_and_validate_config()

    # "Today" is decided in Eastern time — a run that GitHub fires hours late
    # (even at 11pm ET) still sees the right day. UTC would flip at 7pm ET.
    today_str = args.simulate_date if args.simulate_date else datetime.now(ET).date().isoformat()
    today = datetime.strptime(today_str, "%Y-%m-%d").date()
    posting_enabled = not (args.no_post or args.simulate_date)

    if args.simulate_date:
        print(f"🎭 SIMULATING TODAY = {today_str}\n")

    # Determine action — forced flags bypass the state check (explicit human
    # intent), everything else asks "what hasn't been posted yet?"
    state = load_posted_state()
    decide_reason = "forced"
    if args.force_monthly:
        action = "monthly"
        target_month = args.force_monthly
    elif args.force_weekly:
        action = "weekly"
        target_month = _current_month_label(today, config)
    else:
        action, target_month, decide_reason = decide_action(today, state, config)

    if action is None:
        # Not a posting day — but the exchange-form deadline may still fall here.
        try:
            reminded = maybe_post_exchange_reminder(args, config, today, posting_enabled)
        except Exception as e:
            print(f"\n❌ exchange reminder failed: {e}")
            write_status({
                "last_run": datetime.now(ET).isoformat(timespec="seconds"),
                "status": "error",
                "action": "exchange_reminder",
                "date": today_str,
                "errors": [f"{type(e).__name__}: {e}"],
            })
            sys.exit(1)
        if reminded:
            write_status({
                "last_run": datetime.now(ET).isoformat(timespec="seconds"),
                "status": "success" if posting_enabled else ("dry_run" if args.dry_run else "no_post"),
                "action": "exchange_reminder",
                "date": today_str,
            })
            return
        print(f"📅 {today_str}: nothing due ({decide_reason}) — no post this run.")
        write_status({
            "last_run": datetime.now(ET).isoformat(timespec="seconds"),
            "status": "no_op",
            "reason": decide_reason,
            "date": today_str,
        })
        return

    if not target_month:
        print(f"❌ Could not resolve target month for {today_str}. Check weekly_config.json.")
        write_status({
            "last_run": datetime.now(ET).isoformat(timespec="seconds"),
            "status": "error",
            "action": action,
            "date": today_str,
            "errors": [f"No month in weekly_config.json covers {today_str}"],
        })
        sys.exit(1)

    print(f"📅 {today_str} → {action.upper()} for {target_month} ({decide_reason})\n")

    try:
        if action == "monthly":
            run_monthly_recap(args, config, target_month, today, posting_enabled)
        else:
            run_weekly_leaderboard(args, config, target_month, today, posting_enabled)
        # Record what just went out so extra cron ticks (and tomorrow's
        # catch-up check) know there's nothing left to do.
        if posting_enabled and not args.dry_run:
            sunday_iso = most_recent_sunday(today).isoformat()
            if action == "monthly":
                # The Wrapped covers the whole month, so a missed Sunday from
                # that month is satisfied by it too.
                prev = str(load_posted_state().get("last_weekly_sunday", ""))
                save_posted_state(last_monthly=target_month,
                                  last_weekly_sunday=max(prev, sunday_iso))
            else:
                save_posted_state(last_weekly_sunday=sunday_iso)
        # Deadline day can coincide with a Sunday — leaderboard first, then last call.
        maybe_post_exchange_reminder(args, config, today, posting_enabled)
    except SystemExit:
        raise
    except Exception as e:
        # Record the failure so admin.html surfaces it (workflow commits
        # run_status.json even when this script exits non-zero).
        print(f"\n❌ {action} run failed: {e}")
        write_status({
            "last_run": datetime.now(ET).isoformat(timespec="seconds"),
            "status": "error",
            "action": action,
            "month": target_month,
            "date": today_str,
            "errors": [f"{type(e).__name__}: {e}"],
        })
        sys.exit(1)


if __name__ == "__main__":
    main()
