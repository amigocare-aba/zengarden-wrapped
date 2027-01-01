"""
Zen Garden Monthly Wrapped — Automated Extractor
==================================================
Pulls a full month of #zengarden data and produces zen_garden_wrapped_data.json
which powers the index_wrapped.html page.

What it computes per person:
  - top_words, top_emojis, top_reactions, reactions_given
  - photos_shared, active_hour, active_label, bestie, most_hyped
  - pts, wk1, wk2, wk3, wk4 (read from zen_garden_weekly.json)
  - bonus tier ($50 / $25 / $15 / $0)
  - style (Pure Engager, Engager, Balanced, Broadcaster, Heavy Broadcaster)
  - trend (Up / Down)
  - streak (weeks active)
  - encourage (reactions given)
  - conn (thread connections)
  - dim (biggest wellness dimension, from local keyword classifier)
  - wellness, stress (post counts)
  - sentiment (lexicon-based)

Plus aggregates: total, active, participation_rate, total_pts, wk_totals,
dim_counts, avg_sentiment, positive_pct, stress_flags, styles, word_counts.
And awards: longest_streak, most_improved, most_loved, hype_machine, etc.

Usage:
  python zen_garden_wrapped_auto.py                   # auto-detect from wrapped_post_date
  python zen_garden_wrapped_auto.py --month "April 2026"
  python zen_garden_wrapped_auto.py --dry-run
"""

import os
import re
import sys
import json
import csv
import time
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

# All scoring windows and timestamps are Eastern Time — the team's timezone.
# GitHub runners are UTC: naive datetimes shifted every window 5h (the Dec
# 2026 wrapped counted a Nov 30 7:13 PM post as December).
ET = ZoneInfo("America/New_York")

# ── PATHS ───────────────────────────────────────────────────────────
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(SCRIPT_DIR, "weekly_config.json")
WEEKLY_JSON = os.path.join(SCRIPT_DIR, "zen_garden_weekly.json")
WRAPPED_JSON = os.path.join(SCRIPT_DIR, "zen_garden_wrapped_data.json")
MONTHLY_REPORTS_DIR = os.path.join(SCRIPT_DIR, "monthly_reports")
GDRIVE_MONTHLY_DIR = os.path.join(
    os.path.expanduser("~"),
    "Library/CloudStorage",
    "GoogleDrive-alex.arevalo@amigocareaba.com",
    "Shared drives/10 OBM/x. Zen Garden/Data - Monthly CSV"
)

# ── SECRETS ─────────────────────────────────────────────────────────
BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
USER_TOKEN = os.environ.get("SLACK_USER_TOKEN", "")

if not BOT_TOKEN or not USER_TOKEN:
    env_path = os.path.join(SCRIPT_DIR, ".env")
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())
        BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
        USER_TOKEN = os.environ.get("SLACK_USER_TOKEN", "")

    if not BOT_TOKEN or not USER_TOKEN:
        print("❌ Missing Slack tokens. Set SLACK_BOT_TOKEN and SLACK_USER_TOKEN.")
        sys.exit(1)


# ── STOPWORDS ─────────────────────────────────────────────────────
STOPWORDS = {
    'the', 'a', 'an', 'is', 'are', 'was', 'were', 'be', 'been', 'being',
    'have', 'has', 'had', 'do', 'does', 'did', 'will', 'would', 'shall',
    'should', 'may', 'might', 'must', 'can', 'could', 'i', 'you', 'he',
    'she', 'it', 'we', 'they', 'me', 'him', 'her', 'us', 'them', 'my',
    'your', 'his', 'its', 'our', 'their', 'this', 'that', 'these', 'those',
    'am', 'im', 'to', 'of', 'in', 'for', 'on', 'with', 'at', 'by', 'from',
    'up', 'about', 'into', 'through', 'and', 'but', 'or', 'if', 'so', 'as',
    'than', 'just', 'because', 'while', 'when', 'where', 'why', 'how',
    'all', 'both', 'each', 'few', 'more', 'most', 'other', 'some', 'such',
    'no', 'nor', 'not', 'only', 'own', 'same', 'too', 'very', 'lol', 'omg',
    'yeah', 'yes', 'ok', 'okay', 'haha', 'lmao', 'like', 'well', 'right',
    'oh', 'hey', 'one', 'two', 'really', 'much', 'still', 'even', 'way',
    'thing', 'things', 'know', 'think', 'want', 'see', 'look', 'make',
    'take', 'go', 'going', 'get', 'got', 'come', 'came', 'back', 'also',
    'amp', 'gt', 'lt', 'll', 've', 're', 's', 't', 'd', 'm',
    'de', 'en', 'la', 'el', 'y', 'que', 'es', 'un', 'una', 'por', 'con',
    'para', 'se', 'del', 'al', 'lo', 'los', 'las', 'como', 'pero', 'su',
    'le', 'ya', 'todo', 'mi', 'te', 'si', 'yo', 'tu', 'nos', 'fue', 'hay',
    'bien', 'tambien', 'muy', 'solo', 'hoy', 'dia', 'hace', 'mas', 'sin',
}


# ── DIMENSION KEYWORDS (local classifier — no API) ────────────────
DIMENSION_KEYWORDS = {
    'social': [
        'friend', 'family', 'team', 'community', 'together', 'hang', 'gather',
        'party', 'brunch', 'lunch', 'dinner', 'drinks', 'group', 'coworker',
        'colleague', 'meet', 'celebrate', 'birthday', 'wedding', 'date night',
        'love you', 'kids', 'son', 'daughter', 'mom', 'dad', 'husband', 'wife',
        'fianc', 'partner', 'baby', 'reunion', 'people'
    ],
    'physical': [
        'gym', 'workout', 'run ', 'running', 'yoga', 'pilates', 'hike', 'hiking',
        'walk', 'walking', 'swim', 'bike', 'cycl', 'stretch', 'lift', 'squat',
        'cardio', 'soccer', 'basketball', 'baseball', 'tennis', 'golf', 'sport',
        'fit', 'health', 'protein', 'salad', 'smoothie', 'meal', 'eat',
        'breakfast', 'cook', 'sleep', 'rest', 'energy', 'strong', 'muscle',
        'rowing', 'row', 'class', 'spin', 'lift', 'pickleball', 'dance'
    ],
    'emotional': [
        'feel', 'happy', 'sad', 'anxious', 'stress', 'calm', 'peace', 'mood',
        'mental', 'therapy', 'journal', 'meditate', 'breathe', 'gratitude',
        'grateful', 'thankful', 'joy', 'cry', 'smile', 'self-care', 'selfcare',
        'self care', 'healing', 'relax', 'overwhelm', 'tired', 'exhausted',
        'proud'
    ],
    'intellectual': [
        'book', 'read', 'learn', 'study', 'research', 'podcast', 'course',
        'class', 'knowledge', 'curious', 'discover', 'science', 'history',
        'art', 'music', 'write', 'paint', 'creative', 'project', 'puzzle',
        'documentary', 'lecture', 'language', 'recipe'
    ],
    'spiritual': [
        'meditate', 'mindful', 'pray', 'prayer', 'faith', 'soul', 'spirit',
        'church', 'temple', 'mass', 'reflect', 'purpose', 'meaning', 'sacred',
        'retreat', 'silence', 'devotion', 'belief', 'god', 'blessed'
    ],
    'occupational': [
        'work', 'job', 'career', 'profession', 'meeting', 'achievement',
        'promotion', 'certification', 'license', 'rbt', 'bcba', 'training',
        'workshop', 'conference', 'office', 'client', 'session', 'task',
        'goal', 'success', 'pass', 'passed', 'exam', 'interview', 'team',
        'amigo', 'aba'
    ],
    'environmental': [
        'nature', 'outdoor', 'park', 'beach', 'mountain', 'forest', 'ocean',
        'lake', 'river', 'garden', 'plant', 'flower', 'tree', 'bird', 'dog',
        'cat', 'pet', 'sky', 'sunset', 'sunrise', 'weather', 'sun', 'rain',
        'snow', 'camping', 'fresh air', 'view', 'environment', 'recycl',
        'puppy', 'kitten', 'animal'
    ],
    'financial': [
        'money', 'budget', 'save', 'saving', 'invest', 'stock', 'bond',
        'retirement', 'paycheck', 'salary', 'bonus', 'raise', 'expense',
        'debt', 'loan', 'mortgage', 'financial', 'finance', 'wealth',
        'tax', '401k', 'roth',
        # added: more everyday money talk
        'cash', 'paid', 'pay ', 'price', 'cheap', 'expensive', 'afford',
        'venmo', 'zelle', 'cashapp', 'paypal', 'tip', 'tipping',
        'rent', 'apartment', 'credit', 'insurance', 'income', 'discount',
        'coupon', 'sale', 'dollar', 'free', 'splurge', 'spend', 'cost',
        # spanish
        'dinero', 'plata', 'pagar', 'comprar', 'ahorrar', 'gastar'
    ]
}


# ── SIMPLE SENTIMENT LEXICON ──────────────────────────────────────
POSITIVE_WORDS = {
    'love', 'amazing', 'great', 'awesome', 'beautiful', 'wonderful', 'happy',
    'fun', 'cute', 'good', 'nice', 'best', 'excellent', 'perfect', 'fantastic',
    'incredible', 'delicious', 'yummy', 'cozy', 'sweet', 'lovely', 'adorable',
    'fabulous', 'gorgeous', 'glad', 'excited', 'proud', 'thanks', 'thank',
    'grateful', 'blessed', 'enjoyed', 'enjoy', 'thrilled', 'celebrate', 'won',
    'success', 'congrats', 'hooray', 'yay'
}
NEGATIVE_WORDS = {
    'sad', 'tired', 'exhausted', 'stressed', 'stressful', 'awful', 'terrible',
    'bad', 'hate', 'horrible', 'sick', 'sore', 'hurt', 'pain', 'angry', 'mad',
    'frustrated', 'anxious', 'worried', 'worry', 'sorry', 'cry', 'crying',
    'overwhelmed', 'broken', 'lost', 'hard', 'difficult', 'tough', 'rough'
}


# ── EMOJI HELPERS ─────────────────────────────────────────────────
try:
    import emoji
    HAS_EMOJI_LIB = True
except ImportError:
    HAS_EMOJI_LIB = False

EMOJI_RE = re.compile(
    "[\U0001F600-\U0001F64F"
    "\U0001F300-\U0001F5FF"
    "\U0001F680-\U0001F6FF"
    "\U0001F1E0-\U0001F1FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\U00002702-\U000027B0"
    "\U00002600-\U000026FF"
    "\U00002764"
    "]+", flags=re.UNICODE
)

def extract_emojis(text):
    if HAS_EMOJI_LIB:
        return [e['emoji'] for e in emoji.emoji_list(text)]
    return EMOJI_RE.findall(text)


def extract_mentions(text):
    """Extract user IDs from Slack @mentions like <@U12345>."""
    return re.findall(r'<@(U[A-Z0-9]+)>', text or '')


def extract_words(text):
    text = re.sub(r'https?://\S+', '', text)
    text = re.sub(r'<[@#!][^>]+>', '', text)
    text = re.sub(r':[a-z0-9_+\-]+:', '', text)
    text = text.lower()
    words = re.findall(r'[a-záéíóúñüàèìòùâêîôû]{2,}', text)
    return [w for w in words if w not in STOPWORDS and len(w) >= 3]


def hour_label(h):
    if 5 <= h < 9: return "Early Bird 🐦"
    if 9 <= h < 12: return "Morning Person ☀️"
    if 12 <= h < 14: return "Lunch Poster 🍽️"
    if 14 <= h < 17: return "Afternoon Vibes 🌤️"
    if 17 <= h < 20: return "Evening Energy 🌆"
    if 20 <= h < 23: return "Night Owl 🦉"
    return "After Hours 🌙"


# ── DIMENSION CLASSIFIER (LOCAL, NO API) ─────────────────────────
def classify_post(text):
    """Return ('dimension', score) or ('none', 0). Higher score = stronger match."""
    if not text or len(text) < 10:
        return ('none', 0)
    text_lower = text.lower()
    scores = {}
    for dim, kws in DIMENSION_KEYWORDS.items():
        count = sum(1 for kw in kws if kw in text_lower)
        if count > 0:
            scores[dim] = count
    if not scores:
        return ('none', 0)
    best = max(scores.items(), key=lambda x: x[1])
    return best


def sentiment_score(text):
    if not text:
        return 0.0
    text_lower = text.lower()
    words = re.findall(r'[a-z]+', text_lower)
    if not words:
        return 0.0
    pos = sum(1 for w in words if w in POSITIVE_WORDS)
    neg = sum(1 for w in words if w in NEGATIVE_WORDS)
    if pos == 0 and neg == 0:
        return 0.0
    return (pos - neg) / max(pos + neg, 1)


# ── REACTION NAME → EMOJI ─────────────────────────────────────────
REACTION_TO_EMOJI = {
    'heart': '❤️', 'red_heart': '❤️', 'sparkling_heart': '💖',
    'fire': '🔥', 'clap': '👏', '+1': '👍', 'thumbsup': '👍',
    'thumbsdown': '👎', 'joy': '😂', 'sob': '😭',
    'heart_eyes': '😍', 'raised_hands': '🙌', 'pray': '🙏',
    'muscle': '💪', 'tada': '🎉', '100': '💯',
    'eyes': '👀', 'wave': '👋', 'star': '⭐', 'star2': '🌟',
    'rocket': '🚀', 'white_check_mark': '✅', 'x': '❌',
    'laughing': '😆', 'smile': '😄', 'grinning': '😀',
    'kissing_heart': '😘', 'blush': '😊', 'wink': '😉',
    'sunglasses': '😎', 'cry': '😢', 'scream': '😱', 'sweat_smile': '😅',
    'rolling_on_the_floor_laughing': '🤣', 'hugging_face': '🤗',
    'thinking_face': '🤔', 'face_with_hand_over_mouth': '🤭',
    'saluting_face': '🫡', 'melting_face': '🫠',
    'face_with_peeking_eye': '🫣', 'seedling': '🌱', 'herb': '🌿',
    'four_leaf_clover': '🍀', 'cherry_blossom': '🌸', 'sunflower': '🌻',
    'rose': '🌹', 'dog': '🐶', 'cat': '🐱', 'bear': '🧸',
    'yum': '😋', 'yellow_heart': '💛', 'purple_heart': '💜',
    'heart_hands': '🫶',
    # added — common Slack reactions we were missing
    'star-struck': '🤩', 'star_struck': '🤩',
    'face_holding_back_tears': '🥹',
    'bangbang': '‼️', 'exclamation': '❗', 'question': '❓',
    'panda_face': '🐼', 'turtle': '🐢',
    'jigsaw': '🧩',
    'shushing_face': '🤫',
    'cup_with_straw': '🥤',
    'nail_care': '💅',
    'drooling_face': '🤤',
    'cold_sweat': '😰',
    'partying_face': '🥳',
    'flushed': '😳',
    'sleeping': '😴',
    'sneezing_face': '🤧',
    'face_with_thermometer': '🤒',
    'crown': '👑', 'medal': '🏅', 'trophy': '🏆',
    'birthday': '🎂', 'gift': '🎁', 'balloon': '🎈',
    'flag-gt': '🇬🇹', 'flag-us': '🇺🇸', 'flag-mx': '🇲🇽', 'flag-ve': '🇻🇪',
    'sunny': '☀️', 'cloud': '☁️', 'umbrella': '☂️',
    'boat': '🚤', 'airplane': '✈️',
    'thumbs-up-peach': '👍', 'thumbs-up': '👍',
    'check': '✓', 'heavy_check_mark': '✔️',
    'pinched_fingers': '🤌',
    'mending_heart': '❤️‍🩹',
    'smiling_face_with_tear': '🥲',
    'smiling_face_with_3_hearts': '🥰',
    'sparkles': '✨',
    'palms_up_together': '🤲',
    'pleading_face': '🥺',
    'kissing': '😗', 'kissing_smiling_eyes': '😙',
    'face_with_monocle': '🧐',
    'zany_face': '🤪',
    'smirk': '😏',
    'yawning_face': '🥱',
}

def reaction_to_display(name):
    """Convert Slack reaction name to display emoji.

    Strips skin-tone modifiers like ::skin-tone-3 and tries the base name.
    Falls back to a plain sparkle for custom workspace emojis we can't render.
    """
    if not name:
        return '✨'
    # Strip skin tone modifier
    base = name.split('::')[0]
    if base in REACTION_TO_EMOJI:
        return REACTION_TO_EMOJI[base]
    # Custom workspace emoji or unknown — use a placeholder that renders
    return '✨'


# ── BONUS GRANTS ──────────────────────────────────────────────────
# Same rules as zen_garden_weekly_auto.py: Leadership/Admin post
# "🎁 +15 @person @person — reason" (or "bonus +15 ..."). Everyone
# mentioned gets the amount; the grant message earns no post points.

BONUS_MAX_PER_GRANT = 25
BONUS_GRANTER_ROLES = ("Leadership", "Admin")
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


# ── SLACK API ─────────────────────────────────────────────────────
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
            wait = min(max(retry_after, delay), 60)
            print(f"⏳ {what} {err} (attempt {attempt}/{max_retries}), retrying in {wait:.0f}s")
            time.sleep(wait)
            delay *= 2


def get_channel_id(client, name):
    cursor = None
    while True:
        result = _slack_retry(
            lambda c=cursor: client.conversations_list(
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
    raise Exception(f"Channel '{name}' not found")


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


def get_users(client):
    """Every human in the workspace — deactivated accounts INCLUDED. The
    month-end re-score must see people who left mid-month: Dec 2026 erased
    two departed teammates AND every reply credit earned in threads they
    started (the scorer skips messages whose author isn't in this dict),
    shorting 5 more people. Returns (users, active_ids); team-size stats
    use active_ids only."""
    excluded = _board_excluded_usernames()
    result = _slack_retry(client.users_list, "users.list")
    users, active_ids = {}, set()
    for u in result["members"]:
        if u["is_bot"] or u["id"] == "USLACKBOT" or u.get("name") in excluded:
            continue
        users[u["id"]] = _member_display_name(u)
        if not u["deleted"]:
            active_ids.add(u["id"])
    return users, active_ids


def get_all_messages(client, channel_id, oldest, latest):
    messages = []
    cursor = None
    while True:
        result = _slack_retry(
            lambda c=cursor: client.conversations_history(
                channel=channel_id, oldest=str(oldest), latest=str(latest),
                limit=200, cursor=c
            ),
            "conversations.history",
        )
        messages.extend(result["messages"])
        cursor = result.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    return messages


def get_replies(client, channel_id, ts, oldest, latest):
    """Transient errors and rate limits RETRY (and raise if persistent) —
    silently returning [] would undercount comment points with no visible
    error. Only a thread that is genuinely gone returns []."""
    try:
        result = _slack_retry(
            lambda: client.conversations_replies(
                channel=channel_id, ts=ts, oldest=str(oldest), latest=str(latest),
                limit=200
            ),
            "conversations.replies",
        )
        return result["messages"][1:]
    except SlackApiError as e:
        err = e.response.get("error") if getattr(e, "response", None) else ""
        if err in ("thread_not_found", "message_not_found", "channel_not_found"):
            return []
        raise


# ── CONFIG LOADER ─────────────────────────────────────────────────
def load_config():
    with open(CONFIG_FILE) as f:
        return json.load(f)


# ── MAIN ──────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--month", help='Month label like "April 2026" (auto-detect if blank)')
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true", help='Run even if the month is not yet complete (safety override)')
    args = parser.parse_args()

    config = load_config()
    today = datetime.now(ET).date()

    # Determine which month to wrap
    if args.month:
        month_label = args.month
    else:
        # Find month whose wrapped_post_date is today (or most recent past)
        month_label = None
        for label, info in config["months"].items():
            wpd = datetime.strptime(info["wrapped_post_date"], "%Y-%m-%d").date()
            if wpd == today:
                month_label = label
                break
        if not month_label:
            # Fallback: most recent month whose wrapped_post_date is in the past
            past_months = [
                (label, datetime.strptime(info["wrapped_post_date"], "%Y-%m-%d").date())
                for label, info in config["months"].items()
                if datetime.strptime(info["wrapped_post_date"], "%Y-%m-%d").date() <= today
            ]
            if past_months:
                month_label = max(past_months, key=lambda x: x[1])[0]
            else:
                print("❌ No completed month found. Use --month to specify.")
                sys.exit(1)

    if month_label not in config["months"]:
        print(f"❌ Month '{month_label}' not found in config")
        sys.exit(1)

    month_info = config["months"][month_label]
    start_date = datetime.strptime(month_info["start"], "%Y-%m-%d").replace(tzinfo=ET)
    end_date = datetime.strptime(month_info["end"], "%Y-%m-%d").replace(tzinfo=ET)
    end_exclusive = end_date + timedelta(days=1)

    # SAFETY: refuse to run if the month isn't complete yet (override with --force)
    if not args.force and datetime.now(ET).date() <= end_date.date():
        print(f"❌ REFUSING to run wrapped extraction for '{month_label}'.")
        print(f"   The month ends {end_date.date()} (today is {datetime.now(ET).date()}).")
        print(f"   Wrapped should only run AFTER the month is complete.")
        print(f"   To override (testing only): pass --force")
        sys.exit(2)

    print(f"🌱 Wrapped: {month_label} ({start_date.strftime('%b %-d')} – {end_date.strftime('%b %-d')})")
    if args.dry_run:
        print("🧪 DRY RUN")
    print()

    bot_client = WebClient(token=BOT_TOKEN)
    user_client = WebClient(token=USER_TOKEN)
    channel_name = config.get("channel", "zengarden")

    print("🔍 Fetching channel & users...")
    channel_id = get_channel_id(bot_client, channel_name)
    users, active_ids = get_users(user_client)
    print(f"   Found {len(users)} users ({len(active_ids)} active)")

    oldest = start_date.timestamp()
    latest = end_exclusive.timestamp()

    # ── Per-user trackers ────────────────────────────────────────
    word_counts = defaultdict(Counter)
    emoji_typed = defaultdict(Counter)
    reactions_recv = defaultdict(Counter)
    reactions_given = defaultdict(Counter)
    photos_shared = defaultdict(int)
    post_hours = defaultdict(Counter)
    thread_pairs = defaultdict(Counter)
    max_reactions = defaultdict(int)
    message_count = defaultdict(int)
    post_count = defaultdict(int)  # top-level only
    reply_count = defaultdict(int)
    sentiment_sum = defaultdict(float)
    sentiment_n = defaultdict(int)
    dim_counts = defaultdict(Counter)  # uid -> Counter of dimensions

    # ── Aggregate trackers for Spotify-style insights ────────────
    posts_by_day = Counter()              # YYYY-MM-DD -> count
    posts_by_dow = Counter()              # 0=Mon..6=Sun -> count
    posts_by_hour_global = Counter()      # 0..23 -> count
    weekend_posts = 0                     # Sat+Sun
    weekday_posts = 0
    late_night_posters = set()            # uids who posted after 22h
    early_bird_posters = set()            # uids who posted before 7h
    bilingual_posts = 0                   # posts mixing en+es
    food_keywords = ['cook', 'meal', 'eat', 'breakfast', 'lunch', 'dinner', 'food', 'recipe', 'salad', 'protein']
    pet_keywords = ['dog', 'cat', 'pet', 'puppy', 'kitten', 'doggo']
    weather_keywords = ['sunny', 'rain', 'snow', 'cold', 'hot', 'warm', 'cloudy', 'storm', 'beach', 'spring', 'summer', 'fall', 'winter', 'sun ', 'weather']
    specific_foods = ['pasta', 'pizza', 'salad', 'smoothie', 'coffee', 'cake', 'burger', 'taco', 'sushi', 'bread', 'cookies', 'soup', 'curry', 'ramen', 'sandwich']
    food_posts = 0
    pet_posts = 0
    weather_posts = 0
    food_specifics = Counter()            # specific food name -> count
    top_post = {"reactions": 0, "ts": None, "user": None, "text": None}  # post with most reactions
    SPANISH_MARKERS = {'que', 'pero', 'como', 'esta', 'muy', 'porque', 'gracias', 'amor', 'hoy', 'dia', 'noche'}

    # ── New trackers for novel Spotify-style data ────────────────
    total_chars = 0                       # total characters typed (for reading/typing time)
    total_words_chan = 0                  # total words across all messages
    total_messages = 0                    # total messages processed
    question_marks_total = 0              # total ? count
    caps_messages = 0                     # messages with >50% caps (and >=10 chars)
    emoji_only_posts = 0                  # posts containing only emojis (no real words)
    convo_replies_per_thread = []         # list of reply_counts (>0) for averaging
    posts_with_reactions = 0              # posts that received any reactions
    first_reply_lags = []                 # seconds between parent post and first reply
    posts_per_minute = []                 # all post timestamps for power-hour calc
    first_post_per_day = {}               # date -> (uid, ts) for earliest message
    last_post_per_day = {}                # date -> (uid, ts) for latest message
    sentiment_by_week = defaultdict(list) # week_idx (0..3) -> list of sentiment scores
    posts_by_week = Counter()             # week_idx -> post count

    # Helper: which week (0..3) does a date fall into?
    def week_idx_for_date(dt):
        days_in = (dt.date() - start_date.date()).days
        return max(0, min(3, days_in // 7))

    # ── Inline point tracking (self-contained, no weekly JSON needed) ──
    points_inline = defaultdict(int)                       # uid -> total pts
    wk_points_inline = defaultdict(lambda: [0, 0, 0, 0])   # uid -> [wk1, wk2, wk3, wk4]
    posts_score_inline = defaultdict(int)                  # uid -> post count for 1pt
    comments_score_inline = defaultdict(int)               # uid -> unique comment count for 2pt
    groups_score_inline = defaultdict(int)                 # uid -> group activity count for 5pt
    bonus_pts_inline = defaultdict(int)                    # uid -> bonus points from 🎁 grants
    group_activity_threads_inline = set()                  # thread ts values

    # Authorized bonus granters, matched by real name from config roles
    granter_names = set()
    for _role in BONUS_GRANTER_ROLES:
        for _n in config.get("roles", {}).get(_role, []):
            granter_names.add(_n.lower())

    def is_bonus_granter(uid):
        return users.get(uid, "").lower() in granter_names

    def award_pts(uid, pts, dt):
        points_inline[uid] += pts
        wk_points_inline[uid][week_idx_for_date(dt)] += pts

    print("📨 Fetching messages...")
    messages = get_all_messages(bot_client, channel_id, oldest, latest)
    print(f"   {len(messages)} top-level messages\n")

    print("⚙️  Processing...")
    thread_count = 0
    for msg in messages:
        if msg.get("subtype") in ("channel_join", "channel_leave", "bot_message"):
            continue
        uid = msg.get("user")
        if not uid or uid not in users:
            continue

        text = msg.get("text", "")
        post_count[uid] += 1
        message_count[uid] += 1

        # ── Inline point calc: detect group activity or regular post ──
        ts = float(msg.get("ts", 0))
        dt = datetime.fromtimestamp(ts, ET)
        mentions = extract_mentions(text)
        photo = any(f.get("mimetype", "").startswith("image/")
                    for f in msg.get("files", []))
        valid_mentions = [m for m in mentions if m in users and m != uid]

        bonus_amt = _parse_bonus_amount(text)
        if bonus_amt and valid_mentions and is_bonus_granter(uid):
            # BONUS GRANT: N pts to each mentioned person, none to granter
            bonus_amt = min(bonus_amt, BONUS_MAX_PER_GRANT)
            for m_uid in valid_mentions:
                award_pts(m_uid, bonus_amt, dt)
                bonus_pts_inline[m_uid] += bonus_amt
        elif photo and len(valid_mentions) > 0:
            # GROUP ACTIVITY: 5 pts to poster + each tagged person
            group_activity_threads_inline.add(msg.get("ts"))
            award_pts(uid, 5, dt)
            groups_score_inline[uid] += 1
            for m_uid in valid_mentions:
                award_pts(m_uid, 5, dt)
                groups_score_inline[m_uid] += 1
        else:
            # REGULAR POST: 1 pt to poster
            award_pts(uid, 1, dt)
            posts_score_inline[uid] += 1

        # Words
        for w in extract_words(text):
            word_counts[uid][w] += 1

        # Emojis typed
        for e in extract_emojis(text):
            emoji_typed[uid][e] += 1

        # Photos
        for f in msg.get("files", []):
            if f.get("mimetype", "").startswith("image/"):
                photos_shared[uid] += 1

        # Hour
        ts = float(msg.get("ts", 0))
        dt = datetime.fromtimestamp(ts, ET)
        post_hours[uid][dt.hour] += 1

        # Aggregate trackers for insights
        posts_by_day[dt.strftime("%Y-%m-%d")] += 1
        posts_by_dow[dt.weekday()] += 1
        posts_by_hour_global[dt.hour] += 1
        if dt.weekday() >= 5:
            weekend_posts += 1
        else:
            weekday_posts += 1
        if dt.hour >= 22:
            late_night_posters.add(uid)
        if dt.hour < 7:
            early_bird_posters.add(uid)

        # Theme markers
        text_lower = text.lower()
        if any(k in text_lower for k in food_keywords):
            food_posts += 1
        if any(k in text_lower for k in pet_keywords):
            pet_posts += 1
        if any(k in text_lower for k in weather_keywords):
            weather_posts += 1
        for sf in specific_foods:
            if sf in text_lower:
                food_specifics[sf] += 1
        words_set = set(extract_words(text))
        if words_set & SPANISH_MARKERS:
            bilingual_posts += 1

        # New trackers — text/typing patterns
        clean_text = re.sub(r'<[@#!][^>]+>', '', text)  # strip mentions
        clean_text = re.sub(r'https?://\S+', '', clean_text)  # strip URLs
        clean_text = re.sub(r':[a-z0-9_+\-]+:', '', clean_text)  # strip slack emoji
        chars_in_msg = len(clean_text)
        words_in_msg = len(re.findall(r'\b[a-zA-Z]+\b', clean_text))
        total_chars += chars_in_msg
        total_words_chan += words_in_msg
        total_messages += 1
        question_marks_total += clean_text.count('?')
        # Caps detection: ≥10 letters, ≥60% are caps
        letters = [c for c in clean_text if c.isalpha()]
        if len(letters) >= 10:
            caps_ratio = sum(1 for c in letters if c.isupper()) / len(letters)
            if caps_ratio >= 0.6:
                caps_messages += 1
        # Emoji-only posts (no actual words but has emoji or slack emoji shortcode)
        if words_in_msg == 0 and (extract_emojis(text) or re.search(r':[a-z0-9_+\-]+:', text)):
            emoji_only_posts += 1
        # First/last poster of each day
        date_str = dt.strftime("%Y-%m-%d")
        if date_str not in first_post_per_day or ts < first_post_per_day[date_str][1]:
            first_post_per_day[date_str] = (users[uid], ts)
        if date_str not in last_post_per_day or ts > last_post_per_day[date_str][1]:
            last_post_per_day[date_str] = (users[uid], ts)
        # Power hour collection
        posts_per_minute.append(ts)
        # Per-week trackers
        widx = week_idx_for_date(dt)
        posts_by_week[widx] += 1

        # Sentiment + dimension
        s = sentiment_score(text)
        sentiment_sum[uid] += s
        sentiment_n[uid] += 1
        sentiment_by_week[widx].append(s)
        dim, _ = classify_post(text)
        if dim != "none":
            dim_counts[uid][dim] += 1

        # Reactions on this post
        post_reaction_total = 0
        for reaction in msg.get("reactions", []):
            cnt = reaction["count"]
            reactions_recv[uid][reaction["name"]] += cnt
            post_reaction_total += cnt
            for ruid in reaction.get("users", []):
                if ruid in users:
                    reactions_given[ruid][reaction["name"]] += 1
        max_reactions[uid] = max(max_reactions[uid], post_reaction_total)
        if post_reaction_total > 0:
            posts_with_reactions += 1

        # Track the single most-reacted post for "Garden Receipts" insights
        if post_reaction_total > top_post["reactions"]:
            top_post = {
                "reactions": post_reaction_total,
                "ts": ts,
                "user": users[uid],
                "text": text[:120],
                "datetime": dt.strftime("%B %-d at %-I:%M %p"),
            }

        # Threads
        if msg.get("reply_count", 0) > 0:
            thread_count += 1
            convo_replies_per_thread.append(msg.get("reply_count", 0))
            replies = get_replies(bot_client, channel_id, msg["ts"], oldest, latest)
            # Capture first reply lag (in seconds) for reaction-velocity proxy
            if replies:
                first_reply_ts = float(replies[0].get("ts", ts))
                first_reply_lags.append(first_reply_ts - ts)
            participants = {uid}
            # Track which repliers have been credited 2pts in this thread already
            is_group_thread = msg.get("ts") in group_activity_threads_inline
            credited_this_thread = set()
            parent_uid = uid
            for reply in replies:
                ruid = reply.get("user")
                if not ruid or ruid not in users:
                    continue
                rtext = reply.get("text", "")
                reply_count[ruid] += 1
                message_count[ruid] += 1
                participants.add(ruid)

                # ── Inline point calc: 2pts per unique commenter per thread ──
                if (not is_group_thread) and (ruid != parent_uid) and (ruid not in credited_this_thread):
                    r_ts = float(reply.get("ts", 0))
                    r_dt = datetime.fromtimestamp(r_ts, ET)
                    award_pts(ruid, 2, r_dt)
                    comments_score_inline[ruid] += 1
                    credited_this_thread.add(ruid)

                # Track chars in replies too
                rclean = re.sub(r'<[@#!][^>]+>', '', rtext)
                rclean = re.sub(r'https?://\S+', '', rclean)
                rclean = re.sub(r':[a-z0-9_+\-]+:', '', rclean)
                total_chars += len(rclean)
                total_words_chan += len(re.findall(r'\b[a-zA-Z]+\b', rclean))
                total_messages += 1

                for w in extract_words(rtext):
                    word_counts[ruid][w] += 1
                for e in extract_emojis(rtext):
                    emoji_typed[ruid][e] += 1
                for f in reply.get("files", []):
                    if f.get("mimetype", "").startswith("image/"):
                        photos_shared[ruid] += 1

                rdt = datetime.fromtimestamp(float(reply.get("ts", 0)), ET)
                post_hours[ruid][rdt.hour] += 1

                s = sentiment_score(rtext)
                sentiment_sum[ruid] += s
                sentiment_n[ruid] += 1

                for reaction in reply.get("reactions", []):
                    reactions_recv[ruid][reaction["name"]] += reaction["count"]
                    for r2 in reaction.get("users", []):
                        if r2 in users:
                            reactions_given[r2][reaction["name"]] += 1

            # Buddy pairs
            plist = list(participants)
            for i, p1 in enumerate(plist):
                for p2 in plist[i+1:]:
                    thread_pairs[p1][p2] += 1
                    thread_pairs[p2][p1] += 1

    print(f"   Processed {thread_count} threads\n")

    # ── Build points per person ──────────────────────────────────
    # Prefer INLINE points (computed from Slack messages directly).
    # Fall back to weekly JSON if inline computation somehow yielded nothing.
    points_by_name = defaultdict(lambda: {"wk1": 0, "wk2": 0, "wk3": 0, "wk4": 0, "pts": 0})

    if points_inline:
        print(f"💰 Using inline points ({len(points_inline)} people scored)")
        for uid, pts in points_inline.items():
            nm = users.get(uid)
            if not nm:
                continue
            wks = wk_points_inline[uid]
            points_by_name[nm] = {
                "wk1": wks[0], "wk2": wks[1], "wk3": wks[2], "wk4": wks[3],
                "pts": pts,
            }
        month_weeks = []  # not used when inline
    else:
        print("💰 Loading weekly points from JSON (inline was empty)...")
        weekly_data = {}
        if os.path.exists(WEEKLY_JSON):
            with open(WEEKLY_JSON) as f:
                weekly_data = json.load(f)
        month_weeks = [w for w in weekly_data.get("weeks", []) if w.get("month") == month_label]
        month_weeks.sort(key=lambda w: w["week_number"])
        for week in month_weeks:
            wn = week["week_number"]
            for s in week["scores"]:
                points_by_name[s["name"]][f"wk{wn}"] = s["points"]
                points_by_name[s["name"]]["pts"] += s["points"]
        print(f"   {len(month_weeks)} weeks loaded, {len(points_by_name)} people scored")

    # Role map from config
    role_map_by_name = {}
    for role_name, names in config.get("roles", {}).items():
        for n in names:
            role_map_by_name[n.lower()] = role_name

    def get_role(name):
        return role_map_by_name.get(name.lower(), "RBT")

    # ── Bonus tier logic ──────────────────────────────────────────
    def bonus_tier(pts):
        if pts >= 80: return "$50"
        if pts >= 50: return "$25"
        if pts >= 25: return "$15"
        return "$0"

    # ── Style classifier (Pure Engager / Engager / Balanced / Broadcaster / Heavy Broadcaster)
    def classify_style(posts, replies):
        total = posts + replies
        if total == 0:
            return "Balanced"
        post_ratio = posts / total
        if post_ratio >= 0.7:
            return "Heavy Broadcaster"
        if post_ratio >= 0.5:
            return "Broadcaster"
        if post_ratio >= 0.3:
            return "Balanced"
        if post_ratio >= 0.15:
            return "Engager"
        return "Pure Engager"

    # ── BUILD all_active ─────────────────────────────────────────
    print("\n📊 Building wrapped data...\n")
    all_active = []

    for uid, name in users.items():
        # Include anyone who earned points (even via group-activity tagging
        # without posting themselves) OR sent messages themselves.
        pts_from_tags = points_inline.get(uid, 0)
        if message_count[uid] == 0 and pts_from_tags == 0 and name not in points_by_name:
            continue

        pts_data = points_by_name.get(name, {"wk1": 0, "wk2": 0, "wk3": 0, "wk4": 0, "pts": 0})
        wk1, wk2, wk3, wk4 = pts_data["wk1"], pts_data["wk2"], pts_data["wk3"], pts_data["wk4"]
        pts = pts_data["pts"]

        # Streak: count weeks > 0
        streak = sum(1 for x in (wk1, wk2, wk3, wk4) if x > 0)

        # Trend: compare wk1 to wk4
        if wk4 > wk1:
            trend = "Up"
        elif wk4 < wk1:
            trend = "Down"
        else:
            trend = "Steady"

        # Style
        style = classify_style(post_count[uid], reply_count[uid])

        # Top words/emojis/reactions
        tw = word_counts[uid].most_common(5)
        te = [e[0] for e in emoji_typed[uid].most_common(3)]
        tr = [reaction_to_display(r[0]) for r in reactions_recv[uid].most_common(3)]
        tg = [reaction_to_display(r[0]) for r in reactions_given[uid].most_common(3)]

        # Hour
        hours = post_hours[uid]
        if hours:
            top_hour = hours.most_common(1)[0][0]
            active_lbl = hour_label(top_hour)
        else:
            top_hour = -1
            active_lbl = ""

        # Bestie
        buddy = thread_pairs[uid]
        bestie_uid = buddy.most_common(1)[0][0] if buddy else None
        bestie = ""
        if bestie_uid:
            full = users.get(bestie_uid, "")
            bestie = full.split(" ")[0] if full else ""

        # Dimension
        my_dims = dim_counts[uid]
        big_dim = my_dims.most_common(1)[0][0].title() if my_dims else "Social"
        wellness_total = sum(my_dims.values())

        # Sentiment
        avg_sent = sentiment_sum[uid] / sentiment_n[uid] if sentiment_n[uid] else 0.0

        # Encourage = total reactions given to OTHERS
        encourage = sum(reactions_given[uid].values())

        # Conn = number of unique thread co-participants weighted by frequency
        conn = sum(buddy.values())

        # Stress = posts with negative sentiment
        # (rough: count from sentiment_n where text leaned negative)
        # Simpler: stress flag if avg_sentiment < -0.1
        stress = 1 if avg_sent < -0.1 else 0

        all_active.append({
            "name": name,
            "role": get_role(name),
            "pts": pts,
            "bonus": bonus_tier(pts),
            "bonus_pts": bonus_pts_inline.get(uid, 0),
            "streak": streak,
            "ci": 100,
            "dim": big_dim,
            "wellness": wellness_total,
            "stress": stress,
            "encourage": encourage,
            "conn": conn,
            "style": style,
            "trend": trend,
            "wk1": wk1, "wk2": wk2, "wk3": wk3, "wk4": wk4,
            "sentiment": round(avg_sent, 2),
            "top_words": tw,
            "top_emojis": te,
            "top_reactions": tr,
            "reactions_given": tg,
            "photos_shared": photos_shared[uid],
            "active_hour": top_hour,
            "active_label": active_lbl,
            "bestie": bestie,
            "most_hyped": max_reactions[uid],
        })

    # Sort by points desc
    all_active.sort(key=lambda x: -x["pts"])

    # ── AGGREGATES ────────────────────────────────────────────────
    # Team size = people currently on the team; scoring above still includes
    # anyone who left mid-month (they stay on the board they earned).
    total_users = len(active_ids)
    active = len(all_active)
    participation_rate = round((active / total_users * 100), 1) if total_users else 0
    total_pts = sum(p["pts"] for p in all_active)
    total_payout = sum({"$50": 50, "$25": 25, "$15": 15, "$0": 0}[p["bonus"]] for p in all_active)
    total_posts_overall = sum(post_count[uid] for uid in post_count)
    total_comments_overall = sum(reply_count[uid] for uid in reply_count)

    # Role averages
    role_buckets = defaultdict(list)
    for p in all_active:
        role_buckets[p["role"]].append(p["pts"])
    bcba_avg = round(sum(role_buckets["BCBA"]) / len(role_buckets["BCBA"]), 2) if role_buckets["BCBA"] else 0
    rbt_avg = round(sum(role_buckets["RBT"]) / len(role_buckets["RBT"]), 2) if role_buckets["RBT"] else 0
    lead_avg = round(sum(role_buckets["Leadership"]) / len(role_buckets["Leadership"]), 2) if role_buckets["Leadership"] else 0

    # Weekly totals
    wk_totals = [
        sum(p["wk1"] for p in all_active),
        sum(p["wk2"] for p in all_active),
        sum(p["wk3"] for p in all_active),
        sum(p["wk4"] for p in all_active),
    ]

    # Dimension counts (global)
    global_dims = Counter()
    for p in all_active:
        for u_dim, c in dim_counts[next(uid for uid, n in users.items() if n == p["name"])].items():
            global_dims[u_dim.title()] += c

    # Sentiment aggregate
    all_sentiments = [p["sentiment"] for p in all_active if p["sentiment"] != 0]
    avg_sentiment = round(sum(all_sentiments) / len(all_sentiments), 2) if all_sentiments else 0
    positive_pct = round(sum(1 for s in all_sentiments if s > 0) / len(all_sentiments) * 100, 1) if all_sentiments else 0
    stress_flags = sum(1 for p in all_active if p["stress"])

    # Style counts
    style_counts = Counter(p["style"] for p in all_active)

    # Global word counts — save top 50 so the page can filter perennial
    # praise words (love/cute/good/nice) and surface month-specific vocab
    global_words = Counter()
    for uid, c in word_counts.items():
        global_words.update(c)
    top_global_words = global_words.most_common(50)

    # Distinctive words — filter out common praise so what's shown feels
    # different each month (June's "congrats" surfaces instead of "love"
    # being #1 every single month like last month and the month before).
    PERENNIAL_PRAISE = {
        'love', 'cute', 'good', 'nice', 'looks', 'beautiful', 'great', 'amazing',
        'wow', 'cool', 'pretty', 'day', 'best', 'perfect', 'fun', 'yum', 'yay',
        'yummy', 'omg', 'today', 'hey', 'hi', 'thanks', 'thank', 'sweet',
        'awesome', 'gorgeous', 'lovely', 'adorable', 'delicious',
    }
    distinctive_words = [(w, c) for w, c in top_global_words if w not in PERENNIAL_PRAISE][:13]

    # Signature word — highest-count non-praise word (feels like "the moment")
    signature_word = distinctive_words[0] if distinctive_words else None

    # ── AWARDS ────────────────────────────────────────────────────
    awards = {}

    if all_active:
        streaker = max(all_active, key=lambda p: (p["streak"], p["pts"]))
        awards["longest_streak"] = {"name": streaker["name"], "value": streaker["streak"]}

        improved = max(all_active, key=lambda p: p["wk4"] - p["wk1"])
        awards["most_improved"] = {
            "name": improved["name"],
            "delta": improved["wk4"] - improved["wk1"],
            "wk1": improved["wk1"], "wk4": improved["wk4"],
        }

        loved = max(all_active, key=lambda p: p["conn"])
        awards["most_loved"] = {"name": loved["name"], "value": loved["conn"]}

        hype = max(all_active, key=lambda p: p["encourage"])
        awards["hype_machine"] = {"name": hype["name"], "value": hype["encourage"]}

        motiv = max(all_active, key=lambda p: p["wellness"])
        awards["most_motivating"] = {"name": motiv["name"], "value": motiv["wellness"]}

        unsung_candidates = [p for p in all_active if p["pts"] < 80 and p["conn"] > 15]
        if unsung_candidates:
            unsung = max(unsung_candidates, key=lambda p: p["conn"])
        else:
            unsung = all_active[min(8, len(all_active)-1)]
        awards["silent_mvp"] = {"name": unsung["name"], "value": unsung["conn"]}

        photo = max(all_active, key=lambda p: p["photos_shared"])
        awards["photo_energy"] = {"name": photo["name"], "value": photo["photos_shared"]}

        support_candidates = [p for p in all_active if p["pts"] >= 50]
        if support_candidates:
            support = max(support_candidates, key=lambda p: p["conn"])
        else:
            support = all_active[0]
        awards["most_supportive"] = {"name": support["name"], "value": support["conn"]}

        # Best Duo: top 2 in conn
        duos = sorted(all_active, key=lambda p: -p["conn"])[:2]
        if len(duos) >= 2:
            awards["best_duo"] = {"name1": duos[0]["name"], "name2": duos[1]["name"]}

    # ── Insights ──────────────────────────────────────────────────
    word_counts_global = top_global_words

    # ── SPOTIFY-STYLE THEMED INSIGHTS ─────────────────────────────
    DOW_NAMES = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
    THEMES = ['receipts', 'numbers', 'only_you', 'plot_twists', 'officials']

    def _hour_to_label(h):
        if h == 0: return "midnight"
        if h == 12: return "noon"
        if h < 12: return f"{h}am"
        return f"{h-12}pm"

    def _format_first_name(name):
        return name.split(' ')[0] if name else ''

    def _capitalize_first(name):
        if not name:
            return ''
        parts = name.split(' ')
        return ' '.join(p.capitalize() if p[0].islower() else p for p in parts)

    # Pre-compute commonly used values
    busiest_day_str = ""
    busiest_day_count = 0
    if posts_by_day:
        busy = posts_by_day.most_common(1)[0]
        busiest_day_count = busy[1]
        busy_dt = datetime.strptime(busy[0], "%Y-%m-%d")
        busiest_day_str = busy_dt.strftime("%B %-d")

    busiest_dow_name = ""
    busiest_dow_pct = 0
    if posts_by_dow:
        busy_dow = posts_by_dow.most_common(1)[0]
        busiest_dow_name = DOW_NAMES[busy_dow[0]]
        total_dow = sum(posts_by_dow.values())
        busiest_dow_pct = round(busy_dow[1] / total_dow * 100) if total_dow else 0

    peak_hour = posts_by_hour_global.most_common(1)[0][0] if posts_by_hour_global else 19
    weekend_pct = round(weekend_posts / max(weekend_posts + weekday_posts, 1) * 100)

    streak_4_count = sum(1 for p in all_active if p["streak"] == 4)
    total_reactions = sum(sum(reactions_recv[uid].values()) for uid in reactions_recv)
    total_words = sum(sum(word_counts[uid].values()) for uid in word_counts)
    top_word_data = top_global_words[0] if top_global_words else ("love", 0)
    top_emoji_total = 0
    global_emoji_counter = Counter()
    for uid in reactions_recv:
        global_emoji_counter.update(reactions_recv[uid])
    top_emoji_data = global_emoji_counter.most_common(1)[0] if global_emoji_counter else ('heart', 0)
    top_emoji_display = reaction_to_display(top_emoji_data[0])

    # Top 6 emojis with counts (for the emoji bar chart) — display form, filter :codes:
    top_emojis_display = []
    for name, count in global_emoji_counter.most_common(20):
        disp = reaction_to_display(name)
        # Skip anything that came back as a Slack-code placeholder or empty
        if disp and not disp.startswith(':') and disp != '✨':
            top_emojis_display.append([disp, count])
        if len(top_emojis_display) >= 6:
            break

    # Top by category
    top_photographer = max(all_active, key=lambda p: p["photos_shared"]) if all_active else None
    top_commenter = max(all_active, key=lambda p: p["encourage"]) if all_active else None
    top_connector = max(all_active, key=lambda p: p["conn"]) if all_active else None
    top_threadmaster = max(all_active, key=lambda p: p["conn"]) if all_active else None
    top_improver = max(all_active, key=lambda p: p["wk4"] - p["wk1"]) if all_active else None

    # Cross-role engagement (very rough approximation: BCBA-RBT thread pairs)
    role_by_name = {p["name"]: p["role"] for p in all_active}

    # ── NEW: Communication patterns ────────────────────────────────
    avg_post_length_words = round(total_words_chan / max(total_messages, 1), 1)
    avg_post_length_chars = round(total_chars / max(total_messages, 1))

    # Reading time (avg reader: 250 wpm)
    reading_time_min = round(total_words_chan / 250)

    # Typing time (avg typist: 40 wpm)
    typing_time_min = round(total_words_chan / 40)

    # Conversation depth
    avg_thread_depth = round(sum(convo_replies_per_thread) / max(len(convo_replies_per_thread), 1), 1) if convo_replies_per_thread else 0

    # Reaction reach (% of posts that got reactions)
    reaction_reach_pct = round(posts_with_reactions / max(total_posts_overall, 1) * 100)

    # Reaction velocity (avg minutes to first reply, as proxy)
    if first_reply_lags:
        avg_first_reply_min = round(sum(first_reply_lags) / len(first_reply_lags) / 60)
    else:
        avg_first_reply_min = 0

    # ── Power hour: 60-min sliding window ──────────────────────────
    power_hour_str = ""
    power_hour_count = 0
    if posts_per_minute:
        timestamps = sorted(posts_per_minute)
        max_count = 0
        max_start = timestamps[0]
        # 1-hour window scan
        j = 0
        for i in range(len(timestamps)):
            while j < len(timestamps) and timestamps[j] - timestamps[i] <= 3600:
                j += 1
            count = j - i
            if count > max_count:
                max_count = count
                max_start = timestamps[i]
        if max_count >= 3:
            power_dt = datetime.fromtimestamp(max_start, ET)
            power_hour_str = power_dt.strftime("%B %-d at %-I:%M %p")
            power_hour_count = max_count

    # ── Mood arc (sentiment per week) ──────────────────────────────
    mood_arc = []
    for w in range(4):
        scores = sentiment_by_week.get(w, [])
        if scores:
            mood_arc.append(round(sum(scores) / len(scores), 2))
        else:
            mood_arc.append(0.0)

    # ── Audio aura (sentiment + top dimension as a "vibe" label) ───
    aura_label = ""
    avg_sent_for_aura = sum(mood_arc) / max(len([x for x in mood_arc if x != 0]), 1) if any(mood_arc) else 0
    top_global_dim = global_dims.most_common(1)[0][0] if global_dims else "Social"
    DIM_TO_AURA = {
        "Social": "Connected", "Physical": "Energized", "Emotional": "Grounded",
        "Intellectual": "Curious", "Spiritual": "Centered", "Occupational": "Focused",
        "Environmental": "Present", "Financial": "Steady",
    }
    sent_aura = "Cozy" if avg_sent_for_aura > 0.3 else ("Warm" if avg_sent_for_aura > 0 else "Real")
    aura_label = f"{sent_aura} + {DIM_TO_AURA.get(top_global_dim, 'Connected')}"

    # ── Color palette (top 5 reaction emojis as display strip) ─────
    palette_top5 = []
    for name, _ in global_emoji_counter.most_common(5):
        palette_top5.append(reaction_to_display(name))

    # ── First/last poster ranking ──────────────────────────────────
    first_poster_counts = Counter(v[0] for v in first_post_per_day.values())
    last_poster_counts = Counter(v[0] for v in last_post_per_day.values())
    top_opener = first_poster_counts.most_common(1)[0] if first_poster_counts else None
    top_closer = last_poster_counts.most_common(1)[0] if last_poster_counts else None

    # ── Cross-role thread engagement count ─────────────────────────
    cross_role_count = 0
    name_to_role = {p["name"]: p["role"] for p in all_active}
    uid_to_role = {uid: name_to_role.get(name, "RBT") for uid, name in users.items()}
    for u1, partners in thread_pairs.items():
        for u2, count in partners.items():
            if uid_to_role.get(u1) != uid_to_role.get(u2) and uid_to_role.get(u1) and uid_to_role.get(u2):
                cross_role_count += count
    cross_role_count = cross_role_count // 2  # each pair counted twice

    # Top food specifics
    top_food_specifics = food_specifics.most_common(3)

    # Theme generators ────────────────────────────────────────────
    # MOMENTS — specific timestamps + collective peaks (no person spotlight)
    def theme_moments():
        out = []
        if top_post.get("text"):
            out.append({
                "emoji": "💥",
                "color": "green",
                "text": f"<b>{top_post['datetime']}</b> — one post got <b>{top_post['reactions']} reactions</b>. The garden's loudest moment.",
            })
        if power_hour_str and power_hour_count >= 5:
            out.append({
                "emoji": "⚡️",
                "color": "amber",
                "text": f"<b>The Power Hour</b> — {power_hour_str}. <b>{power_hour_count} messages</b> in 60 minutes.",
            })
        if busiest_day_str and busiest_day_count >= 5:
            out.append({
                "emoji": "🔥",
                "color": "coral",
                "text": f"On <b>{busiest_day_str}</b>, the channel went OFF. <b>{busiest_day_count} messages</b> in one day.",
            })
        if busiest_dow_name:
            out.append({
                "emoji": "📅",
                "color": "blue",
                "text": f"<b>{busiest_dow_name}</b> is your busiest day — <b>{busiest_dow_pct}%</b> of all activity. And you knew it.",
            })
        return out[:4]

    # NUMBERS — pure collective stats
    def theme_numbers():
        out = []
        out.append({
            "emoji": "💬",
            "color": "green",
            "text": f"Your top word: <b>{top_word_data[0]}</b>. Said <b>{top_word_data[1]} times</b>.",
        })
        out.append({
            "emoji": "⏰",
            "color": "blue",
            "text": f"Your peak hour: <b>{_hour_to_label(peak_hour)}</b> sharp. The channel hits its stride.",
        })
        if total_reactions > 0:
            mins_per_reaction = round(30 * 24 * 60 / total_reactions)
            out.append({
                "emoji": "❤️",
                "color": "coral",
                "text": f"<b>{total_reactions:,} reactions</b> this month. One every <b>{mins_per_reaction} minutes</b>, all month long.",
            })
        out.append({
            "emoji": "✍️",
            "color": "amber",
            "text": f"Combined, you typed <b>{total_words_chan:,} words</b>. A novella of love.",
        })
        return out[:4]

    # ONLY_YOU — tribal identity (collective, no person spotlight)
    def theme_only_you():
        out = []
        if top_word_data[1] >= 10:
            out.append({
                "emoji": "💚",
                "color": "green",
                "text": f"Most teams never say <b>'{top_word_data[0]}'</b> at work. You said it <b>{top_word_data[1]} times</b>.",
            })
        if total_reactions >= 500:
            out.append({
                "emoji": "🌿",
                "color": "blue",
                "text": f"Only Amigo Care could turn a wellness channel into <b>{total_reactions:,} reactions</b> in 30 days.",
            })
        if streak_4_count >= 5:
            out.append({
                "emoji": "🔥",
                "color": "coral",
                "text": f"<b>{streak_4_count} of you</b> showed up every single week. No fall-off, no exception. That's a culture.",
            })
        if active >= 30:
            out.append({
                "emoji": "🤝",
                "color": "amber",
                "text": f"<b>{active} different people</b> contributed this month. Most workplaces can't say that about anything.",
            })
        return out[:4]

    # PLOT TWISTS — surprises (no person spotlight; behavioral patterns)
    def theme_plot_twists():
        out = []
        if weekend_pct >= 15:
            out.append({
                "emoji": "🛋️",
                "color": "amber",
                "text": f"Plot twist: <b>{weekend_pct}%</b> of posts came on weekends. Wellness doesn't clock out.",
            })
        if late_night_posters and len(late_night_posters) >= 3:
            out.append({
                "emoji": "🦉",
                "color": "blue",
                "text": f"Plot twist: <b>{len(late_night_posters)} of you</b> only post past 10pm. The night shift owns this channel.",
            })
        if early_bird_posters and len(early_bird_posters) >= 2:
            out.append({
                "emoji": "🐦",
                "color": "green",
                "text": f"Plot twist: <b>{len(early_bird_posters)} of you</b> post before 7am. The garden's already alive at sunrise.",
            })
        if cross_role_count >= 50:
            out.append({
                "emoji": "🪢",
                "color": "coral",
                "text": f"Plot twist: BCBAs, RBTs, and Admin replied to each other <b>{cross_role_count:,} times</b>. No walls in here.",
            })
        return out[:4]

    # PATTERNS — communication style + rhythm (NEW)
    def theme_patterns():
        out = []
        if avg_post_length_words >= 1:
            out.append({
                "emoji": "📝",
                "color": "blue",
                "text": f"Average post: <b>{avg_post_length_words} words</b>. Short and sweet.",
            })
        if avg_thread_depth >= 1:
            out.append({
                "emoji": "🧵",
                "color": "green",
                "text": f"Average thread: <b>{avg_thread_depth} replies</b>. People stay in conversations.",
            })
        if reaction_reach_pct >= 50:
            out.append({
                "emoji": "👋",
                "color": "amber",
                "text": f"<b>{reaction_reach_pct}% of posts</b> got at least one reaction. Nobody posts into the void here.",
            })
        if avg_first_reply_min >= 1:
            out.append({
                "emoji": "⚡️",
                "color": "coral",
                "text": f"First reply usually arrives in <b>{avg_first_reply_min} minutes</b>. The garden shows up fast.",
            })
        if question_marks_total >= 10:
            out.append({
                "emoji": "❓",
                "color": "blue",
                "text": f"<b>{question_marks_total} questions</b> asked this month. Curiosity is alive.",
            })
        if caps_messages >= 3:
            out.append({
                "emoji": "📣",
                "color": "amber",
                "text": f"<b>{caps_messages} ALL-CAPS</b> moments. Pure enthusiasm in raw form.",
            })
        if emoji_only_posts >= 3:
            out.append({
                "emoji": "🎭",
                "color": "coral",
                "text": f"<b>{emoji_only_posts} emoji-only posts</b>. Some moments need no words.",
            })
        return out[:4]

    # VIBES — mood + themes (NEW)
    def theme_vibes():
        out = []
        if aura_label:
            month_short = month_label.split()[0]
            out.append({
                "emoji": "🌌",
                "color": "blue",
                "text": f"<b>The Garden's {month_short} Aura:</b> {aura_label}",
            })
        if positive_pct >= 60:
            out.append({
                "emoji": "🌞",
                "color": "amber",
                "text": f"<b>{positive_pct}% positive vibes</b>. Most teams don't even post.",
            })
        if weather_posts >= 8:
            out.append({
                "emoji": "🌤️",
                "color": "blue",
                "text": f"<b>{weather_posts} weather mentions</b>. The seasons live in the channel.",
            })
        if top_food_specifics:
            food_str = ", ".join([f"<b>{fs[0]}</b>" for fs in top_food_specifics[:3]])
            out.append({
                "emoji": "🍽️",
                "color": "coral",
                "text": f"Most-mentioned foods: {food_str}. The garden eats well.",
            })
        if bilingual_posts >= 5:
            out.append({
                "emoji": "🌐",
                "color": "green",
                "text": f"<b>{bilingual_posts} posts</b> mixed Spanish and English. Love is bilingual.",
            })
        if pet_posts >= 5:
            out.append({
                "emoji": "🐾",
                "color": "amber",
                "text": f"<b>{pet_posts} pet appearances</b> this month. The garden's a zoo.",
            })
        return out[:4]

    # COMPARISONS — Spotify-style "if every X was Y" (NEW)
    def theme_comparisons():
        out = []
        if reading_time_min >= 5:
            out.append({
                "emoji": "📖",
                "color": "blue",
                "text": f"If you read every message back-to-back, it'd take <b>{reading_time_min} minutes</b>.",
            })
        if typing_time_min >= 30:
            hours = typing_time_min // 60
            mins = typing_time_min % 60
            time_str = f"{hours}h {mins}m" if hours else f"{typing_time_min} minutes"
            out.append({
                "emoji": "⌨️",
                "color": "green",
                "text": f"Combined, you spent <b>{time_str}</b> typing this month. A part-time job of love.",
            })
        if total_reactions >= 100:
            hugs_per_day = round(total_reactions / 30)
            out.append({
                "emoji": "🤗",
                "color": "coral",
                "text": f"If every reaction was a hug, that's <b>{hugs_per_day} hugs a day</b>, every day.",
            })
        if active and total_messages:
            msgs_per_person = round(total_messages / active)
            out.append({
                "emoji": "📬",
                "color": "amber",
                "text": f"On average, each active person sent <b>{msgs_per_person} messages</b>. The garden talks.",
            })
        return out[:4]

    THEME_FN = {
        'moments': theme_moments,
        'numbers': theme_numbers,
        'only_you': theme_only_you,
        'plot_twists': theme_plot_twists,
        'patterns': theme_patterns,
        'vibes': theme_vibes,
        'comparisons': theme_comparisons,
    }

    # ── COMBINED INSIGHTS — pick 1 from each of 4 themes ───────────
    # Eyebrows rotate monthly to keep umbrella feel fresh
    EYEBROWS = [
        "wait, really?",
        "fun facts",
        "behind the scenes",
        "the receipts",
        "by the numbers",
        "garden intel",
    ]
    HEADINGS = [
        "DID YOU\nKNOW?",
        "INSIDE THE\nGARDEN.",
        "WAIT,\nREALLY?",
        "THE\nDETAILS.",
        "GARDEN\nINTEL.",
        "FUN\nFACTS.",
    ]

    try:
        month_num = datetime.strptime(month_label, "%B %Y").month
    except Exception:
        month_num = 1

    # Rotate combo of categories used each month so insights feel different.
    # Each month uses 4 of the 7 themes in different combinations so the
    # "Did You Know" panel always has variety even with similar data.
    THEME_COMBOS = [
        ['moments', 'numbers', 'plot_twists', 'patterns'],     # April (month 4)
        ['numbers', 'only_you', 'patterns', 'comparisons'],    # May
        ['moments', 'vibes', 'numbers', 'only_you'],           # June
        ['plot_twists', 'comparisons', 'patterns', 'vibes'],   # July
        ['vibes', 'plot_twists', 'moments', 'numbers'],        # August
        ['only_you', 'patterns', 'comparisons', 'moments'],    # September
        ['comparisons', 'vibes', 'numbers', 'only_you'],       # October
        ['plot_twists', 'patterns', 'moments', 'vibes'],       # November
        ['numbers', 'comparisons', 'plot_twists', 'patterns'], # December
    ]
    combo = THEME_COMBOS[(month_num - 1) % len(THEME_COMBOS)]

    # Pick top insight from each theme in the combo
    did_you_know = []
    used_text = set()
    for theme in combo:
        if len(did_you_know) >= 4:
            break
        for ins in THEME_FN[theme]():
            if ins["text"] in used_text:
                continue
            did_you_know.append(ins)
            used_text.add(ins["text"])
            break  # one per theme

    # Top up from any theme if we still don't have 4
    if len(did_you_know) < 4:
        for theme in THEME_FN:
            for ins in THEME_FN[theme]():
                if len(did_you_know) >= 4:
                    break
                if ins["text"] in used_text:
                    continue
                did_you_know.append(ins)
                used_text.add(ins["text"])
            if len(did_you_know) >= 4:
                break

    theme_eyebrow = EYEBROWS[(month_num - 1) % len(EYEBROWS)]
    theme_heading = HEADINGS[(month_num - 1) % len(HEADINGS)]
    theme_key = "combined"

    # ── REAL STORY (data-driven, multiple narrative types) ─────────
    # Score each story type by signal strength, pick the strongest one.
    delta = wk_totals[3] - wk_totals[0] if len(wk_totals) >= 4 else 0
    delta_pct = (delta / wk_totals[0] * 100) if (len(wk_totals) >= 4 and wk_totals[0] > 0) else 0
    peak_week_idx = wk_totals.index(max(wk_totals)) if wk_totals else 0
    quiet_week_idx = wk_totals.index(min(wk_totals)) if wk_totals else 0

    # Find big improver
    biggest_improver = max(all_active, key=lambda p: p["wk4"] - p["wk1"]) if all_active else None
    improver_delta = (biggest_improver["wk4"] - biggest_improver["wk1"]) if biggest_improver else 0

    # Find someone who came back from a quiet week
    comeback = None
    for p in all_active:
        weeks = [p["wk1"], p["wk2"], p["wk3"], p["wk4"]]
        # Look for pattern: had a 0 week, then came back strong
        for i in range(len(weeks) - 1):
            if weeks[i] == 0 and weeks[i+1] >= 10:
                if not comeback or weeks[i+1] > comeback[1]:
                    comeback = (p["name"], weeks[i+1], i+1)

    # Story candidates with scores AND categories
    # Categories rotate monthly so the Real Story angle varies even when
    # the underlying data patterns are similar (avoids "always heart count").
    stories = []

    # 1) Streak story — high score if many people had 4-week streak
    if streak_4_count >= 5:
        stories.append({
            "category": "people",
            "score": streak_4_count * 10,
            "story": {
                "eyebrow": "the quiet ones who kept going",
                "heading": "SHOW UP.<br>SHOW UP.",
                "body": f"While the channel rose and fell, a core group kept the rhythm steady. Same energy, week after week.",
                "highlight_big": f"{streak_4_count} of you posted<br>every single week.",
                "highlight_body": "That's not a streak — that's a habit. The kind of habit that turns a channel into a community.",
            },
        })

    # 2) Comeback story — someone bounced back
    if comeback and comeback[1] >= 15:
        first = comeback[0].split(" ")[0].capitalize()
        stories.append({
            "category": "people",
            "score": comeback[1] * 5,
            "story": {
                "eyebrow": "the comeback",
                "heading": f"{first.upper()}<br>CAME BACK.",
                "body": f"After a quiet week, {first} showed up with {comeback[1]} points in week {comeback[2]+1}. Sometimes the best story isn't who's loudest — it's who returns.",
                "highlight_big": f"That's what<br>this place is for.",
                "highlight_body": "Bad weeks happen. Quiet stretches happen. The garden is here for the days you come back, not just the days you're on.",
            },
        })

    # 3) Big improver story (the "Most Improved" award winner)
    # Boosted score so it wins over comeback when overall growth is significant —
    # keeps Real Story aligned with the Awards section.
    if biggest_improver and improver_delta >= 15:
        first = biggest_improver["name"].split(" ")[0].capitalize()
        # If the biggest jump was wk3→wk4, lean into that drama
        wk3, wk4 = biggest_improver["wk3"], biggest_improver["wk4"]
        wk1 = biggest_improver["wk1"]
        if wk4 - wk3 >= 20 and wk4 > wk1:
            body = f"Started at {wk1} in week 1. Climbed quietly through the month. Then in week 4 — {wk4} points. The biggest leap of the month."
            heading = f"{first.upper()}<br>MADE THE LEAP."
        else:
            body = f"Started week 1 with {wk1} points. Ended week 4 with {wk4}. Quietly, week by week, the energy compounded."
            heading = f"{first.upper()}<br>JUST KEPT GOING."

        stories.append({
            "category": "people",
            "score": improver_delta * 8 + 50,  # boosted to win over comeback for true improvers
            "story": {
                "eyebrow": "the most improved",
                "heading": heading,
                "body": body,
                "highlight_big": f"+{improver_delta} pts<br>across the month.",
                "highlight_body": "Most growth doesn't look dramatic in the moment. It looks like showing up — and showing up a little more next time.",
            },
        })

    # 4) Big day story — one day really popped
    if busiest_day_str and busiest_day_count >= 8:
        stories.append({
            "category": "moment",
            "score": busiest_day_count * 3,
            "story": {
                "eyebrow": "the day it all happened",
                "heading": f"ON {busiest_day_str.upper()},<br>EVERYONE SHOWED UP.",
                "body": f"{busiest_day_count} messages in 24 hours. Photos, comments, reactions — the channel was alive.",
                "highlight_big": "Every channel<br>has a moment.",
                "highlight_body": "Some are planned. Some just happen. This one was the kind that you only notice in retrospect — and it's worth noticing.",
            },
        })

    # 5) Peak week story
    if wk_totals and max(wk_totals) >= 1.4 * (sum(wk_totals)/len(wk_totals) if wk_totals else 1):
        peak_pts = wk_totals[peak_week_idx]
        stories.append({
            "category": "moment",
            "score": peak_pts * 2,
            "story": {
                "eyebrow": "the wave",
                "heading": f"WEEK {peak_week_idx+1}<br>WAS A WAVE.",
                "body": f"{peak_pts} points in a single week — well above the month's average. Whatever was in the air, it caught.",
                "highlight_big": "That energy<br>is the goal.",
                "highlight_body": "When a week peaks like this, it's usually because someone leaned in and the rest followed. Notice it. Repeat it.",
            },
        })

    # 6) Diversity story — many different people contributed
    if active >= 30:
        stories.append({
            "category": "people",
            "score": active * 1.5,
            "story": {
                "eyebrow": "the chorus",
                "heading": f"{active} VOICES.<br>ONE GARDEN.",
                "body": f"Out of {total_users} possible, {active} different people posted, commented, or reacted this month.",
                "highlight_big": f"{participation_rate}%<br>of the team showed up.",
                "highlight_body": "It's not about the loudest voice. It's about how many voices feel safe enough to speak. That's the real win.",
            },
        })

    # 7) Connection story — lots of cross-team threading (capped score so it doesn't always win)
    if all_active and all_active[0].get("conn", 0) >= 100:
        top_conn = all_active[0]
        first = top_conn["name"].split(" ")[0].capitalize()
        stories.append({
            "category": "people",
            "score": min(top_conn["conn"], 200),  # capped
            "story": {
                "eyebrow": "the connector",
                "heading": f"{first.upper()}<br>HELD IT TOGETHER.",
                "body": f"Showed up in {top_conn['conn']} different threads. Reacted, replied, started conversations. The kind of person who makes a channel feel like a place.",
                "highlight_big": "Every team<br>has a glue.",
                "highlight_body": "It's rarely the person posting the most. It's the person showing up everywhere — quietly making sure no post goes unanswered.",
            },
        })

    # 8) MOOD ARC — sentiment shifted across weeks (NEW)
    if mood_arc and any(mood_arc):
        non_zero = [m for m in mood_arc if m != 0]
        if len(non_zero) >= 2:
            shift = mood_arc[-1] - mood_arc[0]
            if abs(shift) >= 0.15:
                if shift > 0:
                    stories.append({
                        "category": "mood",
                        "score": 280,
                        "story": {
                            "eyebrow": "the mood shift",
                            "heading": "THE GARDEN<br>WARMED UP.",
                            "body": f"Sentiment started at {mood_arc[0]:.2f} in week 1. Ended at {mood_arc[-1]:.2f} in week 4. Something good happened along the way.",
                            "highlight_big": "Vibes followed<br>the team.",
                            "highlight_body": "Mood doesn't shift by accident. It shifts because people kept showing up for each other. Small acts compound into a different feeling by month-end.",
                        },
                    })
                else:
                    stories.append({
                        "category": "mood",
                        "score": 240,
                        "story": {
                            "eyebrow": "the cool down",
                            "heading": "QUIETER WEEKS,<br>STILL HERE.",
                            "body": f"The garden's tone softened — from {mood_arc[0]:.2f} in week 1 to {mood_arc[-1]:.2f} in week 4. That's not bad. That's real.",
                            "highlight_big": "Real life<br>has seasons.",
                            "highlight_body": "Some weeks are wired. Some are tender. The garden is here for both — and the fact that posts kept coming is what makes this work.",
                        },
                    })

    # 9) POWER HOUR — one specific 60-min window stood out (NEW)
    if power_hour_str and power_hour_count >= 8:
        stories.append({
            "category": "moment",
            "score": power_hour_count * 8,
            "story": {
                "eyebrow": "the power hour",
                "heading": "SIXTY MINUTES.<br>ONE WAVE.",
                "body": f"On {power_hour_str}, the garden caught fire. {power_hour_count} messages in a single hour. Whatever was in the air, it caught.",
                "highlight_big": "Chemistry<br>can't be planned.",
                "highlight_body": "When this many people show up at the same time, it's not a coincidence — it's a pulse. Notice it. Repeat it.",
            },
        })

    # 10) READING TIME / TYPING TIME — collective effort (NEW)
    if reading_time_min >= 8 and typing_time_min >= 30:
        stories.append({
            "category": "volume",
            "score": 220,
            "story": {
                "eyebrow": "the collective output",
                "heading": "THIS MONTH,<br>YOU WROTE A BOOK.",
                "body": f"Combined, you typed {total_words_chan:,} words across {total_messages} messages. Reading time: {reading_time_min} minutes. Typing time: about {typing_time_min} minutes — a part-time job of love.",
                "highlight_big": "Words this team typed:<br>{}.".format(f"{total_words_chan:,}"),
                "highlight_body": "That's not chatter. That's care, transcribed. Every word is someone showing up — even if it was a quick 'love this!' thrown into a thread.",
            },
        })

    # 11) FAST RESPONSE — the team replies fast (NEW)
    if avg_first_reply_min and avg_first_reply_min <= 30 and len(first_reply_lags) >= 10:
        stories.append({
            "category": "behavior",
            "score": 200,
            "story": {
                "eyebrow": "the response time",
                "heading": "NOBODY POSTS<br>INTO THE VOID.",
                "body": f"On average, your first reply arrived in {avg_first_reply_min} minutes. {reaction_reach_pct}% of posts got at least one reaction.",
                "highlight_big": "Showing up<br>is showing up fast.",
                "highlight_body": "It's easy to like a post. It's harder to reply within the hour. The garden does both. That's how a channel becomes a real conversation.",
            },
        })

    # 12) WEATHER / SEASONAL — channel reflects the month
    if weather_posts >= 10:
        stories.append({
            "category": "theme",
            "score": weather_posts * 12,
            "story": {
                "eyebrow": "the season",
                "heading": "THE CHANNEL<br>FELT SEASONAL.",
                "body": f"{weather_posts} posts mentioned weather, sun, rain, or season. The garden notices — even when nobody's looking.",
                "highlight_big": "Wellness lives<br>outside the office.",
                "highlight_body": "When a wellness channel reflects the world outside — sunsets, walks, weekend weather — that means people are bringing real life into work, not pretending it's separate.",
            },
        })

    # 13) REACTION DOMINANCE — team cheers more than it speaks (NEW)
    if total_reactions >= 200 and total_messages > 0:
        ratio = total_reactions / max(total_messages, 1)
        if ratio >= 1.5:
            stories.append({
                "category": "engagement",
                "score": int(total_reactions * 1.2),
                "story": {
                    "eyebrow": "the chorus",
                    "heading": "MORE CHEERS<br>THAN WORDS.",
                    "body": f"You sent {total_reactions:,} reactions across {total_messages:,} messages. That's {round(ratio,1)} reactions per message — the team cheers more than it speaks.",
                    "highlight_big": "Quiet support<br>is loud here.",
                    "highlight_body": "Reacting takes a second. Replying takes longer. Both count. The garden does both, but the volume of pure cheering is what makes this place feel safe to post in the first place.",
                },
            })

    # 14) HEART COUNT — ❤️ specifically dominates (NEW)
    heart_count = global_emoji_counter.get('heart', 0) + global_emoji_counter.get('red_heart', 0)
    if heart_count >= 50:
        mins_per_heart = round(30 * 24 * 60 / max(heart_count, 1))
        stories.append({
            "category": "engagement",
            "score": heart_count * 5,
            "story": {
                "eyebrow": "the heart count",
                "heading": "{} HEARTS.<br>ONE MONTH.".format(heart_count),
                "body": f"❤️ was given {heart_count} times this month. That's one heart every {mins_per_heart} minutes. For 30 days straight.",
                "highlight_big": "Most teams<br>don't say it once.",
                "highlight_body": "A workplace giving each other hearts at this rate isn't normal — and it's not by accident. It happens because someone, somewhere, posted first. And then someone else replied. And it kept going.",
            },
        })

    # 15) PALETTE DIVERSITY — variety in reactions used (NEW)
    unique_reactions = len([n for n, c in global_emoji_counter.most_common(50) if c >= 2])
    if unique_reactions >= 12:
        top5_str = " ".join(palette_top5[:5]) if palette_top5 else ""
        stories.append({
            "category": "engagement",
            "score": unique_reactions * 22,
            "story": {
                "eyebrow": "the palette",
                "heading": "{} WAYS<br>TO SHOW UP.".format(unique_reactions),
                "body": f"You used {unique_reactions} different reaction emojis this month. {top5_str} led the way.",
                "highlight_big": "Range matters.",
                "highlight_body": "A team that reacts with the same emoji every time is operating on autopilot. Yours has range — different emojis for different moments. That's emotional vocabulary, not just engagement.",
            },
        })

    # 16) ENGAGEMENT MIX — posts vs comments vs reactions split (NEW)
    if total_messages and total_reactions:
        post_share = round(total_posts_overall / total_messages * 100)
        comment_share = round(total_comments_overall / total_messages * 100)
        if comment_share >= 60:
            stories.append({
                "category": "behavior",
                "score": comment_share * 8,
                "story": {
                    "eyebrow": "the engagement",
                    "heading": "MOSTLY<br>REPLIES.",
                    "body": f"This month, {comment_share}% of activity was replies and {post_share}% was new posts. The garden talks back more than it announces.",
                    "highlight_big": "Conversations,<br>not broadcasts.",
                    "highlight_body": "A channel where most messages are replies is a channel where people are actually listening. New posts spark something. Replies keep it alive. The ratio matters.",
                },
            })

    # 18) POST LENGTH — terse vs verbose team identity (NEW)
    if avg_post_length_words and total_messages >= 50:
        if avg_post_length_words <= 8:
            stories.append({
                "category": "behavior",
                "score": 230,
                "story": {
                    "eyebrow": "the rhythm",
                    "heading": "SHORT.<br>SWEET.<br>OFTEN.",
                    "body": f"Average post: {avg_post_length_words} words. {total_messages:,} messages combined. The garden talks in bursts, not essays.",
                    "highlight_big": "Brevity isn't<br>laziness.",
                    "highlight_body": "Quick check-ins, photo dumps, two-word reactions — that's the texture of how this team shows up. It's lower-pressure than essays, and it adds up to a real conversation.",
                },
            })
        elif avg_post_length_words >= 18:
            stories.append({
                "category": "behavior",
                "score": 230,
                "story": {
                    "eyebrow": "the depth",
                    "heading": "PEOPLE<br>WROTE WITH WEIGHT.",
                    "body": f"Average post: {avg_post_length_words} words. People aren't dropping one-liners — they're sharing real moments.",
                    "highlight_big": "Long posts<br>say something.",
                    "highlight_body": "It takes intention to write more than a sentence. The garden's average post length says people felt safe enough to take up space, share context, tell a small story.",
                },
            })

    # 19) CONVERSATION DEPTH — average thread length (NEW)
    if avg_thread_depth >= 3:
        stories.append({
            "category": "behavior",
            "score": int(avg_thread_depth * 50),
            "story": {
                "eyebrow": "the conversations",
                "heading": "PEOPLE<br>STAYED IN IT.",
                "body": f"Average thread had {avg_thread_depth} replies. Posts didn't just get hearts — they sparked actual back-and-forth.",
                "highlight_big": "A reply<br>is a relationship.",
                "highlight_body": "Reactions are quick. Replies take effort. Long threads happen when something feels worth lingering on. The garden lingers.",
            },
        })

    # 17) GROUP ACTIVITIES — when in-person events are documented (NEW)
    # Prefer inline count if available, else fall back to weekly JSON breakdown
    if groups_score_inline:
        total_groups = sum(groups_score_inline.values())
    else:
        total_groups = 0
        for week in month_weeks:
            for s in week["scores"]:
                total_groups += s.get("group_activities", 0)
    # Each group activity counts the poster + tagged people; we want unique events
    # Using tagged-photo posts from message processing instead would be cleaner;
    # for now use a rough cap.
    if total_groups >= 10:
        stories.append({
            "category": "theme",
            "score": total_groups * 18,
            "story": {
                "eyebrow": "the gatherings",
                "heading": "THIS MONTH,<br>YOU SHOWED UP IRL.",
                "body": f"{total_groups} tagged group activities documented this month. Coffee dates, gym sessions, lunches, walks. The garden left the channel.",
                "highlight_big": "Real wellness<br>lives in person.",
                "highlight_body": "Posting about a workout is healthy. Going on a hike with a coworker is healthier. The fact that this team kept tagging each other in real-life moments is the whole point.",
            },
        })

    # ── PICK STORY: rotate preferred CATEGORY by month ─────────────
    # Each month prefers a different category so the Real Story angle
    # naturally varies even if the underlying data patterns repeat.
    # Within the preferred category, pick highest score.
    # Fall back to overall highest if preferred category has no story.
    CATEGORY_ROTATION = [
        'behavior',    # April (month 4): post length, threads, mostly-replies
        'engagement',  # May (5): hearts, palette, cheers ratio
        'mood',        # June (6): mood arc shifts
        'people',      # July (7): comeback, most improved, connector
        'moment',      # August (8): power hour, big day, peak week
        'theme',       # September (9): weather, gatherings
        'volume',      # October (10): collective output, reading time
        'engagement',  # November
        'people',      # December
    ]
    # April = first wrapped month → index 0 of rotation
    preferred = CATEGORY_ROTATION[(month_num - 4) % len(CATEGORY_ROTATION)]

    real_story = None
    if stories:
        # Default tag for any legacy story that didn't get categorized
        for s in stories:
            s.setdefault("category", "people")
        stories.sort(key=lambda x: -x["score"])

        # Try preferred category first (require minimum score so weak ones don't win)
        preferred_pool = [s for s in stories if s["category"] == preferred and s["score"] >= 100]
        if preferred_pool:
            real_story = preferred_pool[0]["story"]
        else:
            # Fall back to overall highest
            real_story = stories[0]["story"]

    if not real_story:
        real_story = {
            "eyebrow": "the real story",
            "heading": "EVERY WEEK.<br>SAME ENERGY.",
            "body": "No big spikes. No big drops. Just consistent presence — week after week.",
            "highlight_big": f"{max(streak_4_count, 1)} of you showed up<br>every single week.",
            "highlight_body": "No fall-off. No fade-out. Just rhythm. That's how a culture is built — quietly, repeatedly, by people who keep showing up.",
        }

    output = {
        "month": month_label,
        "date_range": f"{start_date.strftime('%b %-d')} – {end_date.strftime('%b %-d')}",
        "total": total_users,
        "active": active,
        "participation_rate": participation_rate,
        "total_pts": total_pts,
        "total_payout": total_payout,
        "total_posts": total_posts_overall,
        "total_comments": total_comments_overall,
        "bcba_avg": bcba_avg,
        "rbt_avg": rbt_avg,
        "lead_avg": lead_avg,
        "wk_totals": wk_totals,
        "dim_counts": dict(global_dims),
        "avg_sentiment": avg_sentiment,
        "positive_pct": positive_pct,
        "stress_flags": stress_flags,
        "styles": dict(style_counts),
        "word_counts": word_counts_global,
        "distinctive_words": distinctive_words,
        "signature_word": {"word": signature_word[0], "count": signature_word[1]} if signature_word else None,
        "top_emojis_month": top_emojis_display,
        "all_active": all_active,
        "awards": awards,
        "did_you_know": did_you_know,
        "insight_theme": {
            "key": theme_key,
            "eyebrow": theme_eyebrow,
            "heading": theme_heading,
        },
        "real_story": real_story,
        # New aggregates (Spotify-style data)
        "communication": {
            "avg_post_length_words": avg_post_length_words,
            "avg_post_length_chars": avg_post_length_chars,
            "reading_time_min": reading_time_min,
            "typing_time_min": typing_time_min,
            "avg_thread_depth": avg_thread_depth,
            "reaction_reach_pct": reaction_reach_pct,
            "avg_first_reply_min": avg_first_reply_min,
            "question_marks_total": question_marks_total,
            "caps_messages": caps_messages,
            "emoji_only_posts": emoji_only_posts,
            "total_messages": total_messages,
            "total_words_chan": total_words_chan,
            "total_chars": total_chars,
        },
        "patterns": {
            "power_hour": {"datetime": power_hour_str, "count": power_hour_count},
            "mood_arc": mood_arc,
            "weather_posts": weather_posts,
            "food_posts": food_posts,
            "pet_posts": pet_posts,
            "bilingual_posts": bilingual_posts,
            "food_specifics": top_food_specifics,
            "cross_role_count": cross_role_count,
            "weekend_pct": weekend_pct,
            "late_night_count": len(late_night_posters),
            "early_bird_count": len(early_bird_posters),
            "top_opener": list(top_opener) if top_opener else None,
            "top_closer": list(top_closer) if top_closer else None,
        },
        "aura": aura_label,
        "color_palette": palette_top5,
        "updated_at": datetime.now(ET).strftime("%Y-%m-%d %H:%M"),
    }

    # Print summary
    print(f"\n  Active: {active}/{total_users} ({participation_rate}%)")
    print(f"  Total points: {total_pts}")
    print(f"  Total payout: ${total_payout}")
    print(f"  Avg sentiment: {avg_sentiment}")
    print(f"  Top dimension: {global_dims.most_common(1)[0][0] if global_dims else '-'}")
    print(f"\n  Top 3 by points:")
    for i, p in enumerate(all_active[:3], 1):
        print(f"    {i}. {p['name']} — {p['pts']} pts ({p['style']})")
    print(f"\n  Awards:")
    for a, info in awards.items():
        print(f"    {a}: {info}")

    if args.dry_run:
        print("\n🧪 DRY RUN — not saving")
        return

    with open(WRAPPED_JSON, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2, ensure_ascii=False)

    print(f"\n✅ Saved → {WRAPPED_JSON}")

    # ── MONTHLY CSV (in repo + Google Drive) ──────────────────────
    csv_filename = month_label.lower().replace(" ", "_") + "_wrapped.csv"
    os.makedirs(MONTHLY_REPORTS_DIR, exist_ok=True)
    repo_csv = os.path.join(MONTHLY_REPORTS_DIR, csv_filename)

    csv_columns = [
        "name", "role", "monthly_pts", "bonus_tier", "bonus_pts",
        "wk1", "wk2", "wk3", "wk4",
        "streak", "trend", "style",
        "biggest_dimension", "wellness_posts",
        "encourage_given", "connections", "photos_shared", "most_hyped_post",
        "active_hour", "active_label", "bestie", "sentiment",
    ]

    def _write_csv(path, rows):
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(csv_columns)
            for p in rows:
                w.writerow([
                    p["name"], p["role"], p["pts"], p["bonus"], p.get("bonus_pts", 0),
                    p["wk1"], p["wk2"], p["wk3"], p["wk4"],
                    p["streak"], p["trend"], p["style"],
                    p["dim"], p["wellness"],
                    p["encourage"], p["conn"], p["photos_shared"], p["most_hyped"],
                    p["active_hour"], p["active_label"], p["bestie"], p["sentiment"],
                ])

    _write_csv(repo_csv, all_active)
    print(f"📋 Monthly CSV → {repo_csv}")

    # Also write to Google Drive if accessible (local Mac only)
    if os.path.isdir(GDRIVE_MONTHLY_DIR):
        gdrive_csv = os.path.join(GDRIVE_MONTHLY_DIR, csv_filename)
        _write_csv(gdrive_csv, all_active)
        print(f"📋 Google Drive CSV → {gdrive_csv}")


if __name__ == "__main__":
    main()
