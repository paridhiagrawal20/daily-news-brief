#!/usr/bin/env python3
"""
Times of India - Morning News Brief (8 India + 2 World)
=======================================================
Builds a daily brief of 10 headlines from the last 24 hours:
  - 8 India stories   (TOI India feed)
  - 2 World stories   (TOI World feed)

Outputs (saved in a "digests" folder next to this script):
  - toi_brief_YYYY-MM-DD.txt   plain-text version (also attached to the email)
  - toi_brief_YYYY-MM-DD.html  styled version with clickable links

With --send, the email contains the styled HTML version (clickable headlines
and "Read full story" buttons) with the plain-text version as a fallback, plus
the .txt file attached.

No third-party packages needed - Python 3.9+ standard library only.

USAGE
-----
  python toi_daily_digest.py           # build the files only
  python toi_daily_digest.py --send    # build the files AND email them

EMAIL SETTINGS (environment variables, only needed with --send)
---------------------------------------------------------------
  EMAIL_SENDER      e.g. yourname@gmail.com
  EMAIL_PASSWORD    Gmail app password (16 letters, no spaces)
  EMAIL_RECIPIENTS  comma-separated, e.g. a@x.com,b@y.com
  SMTP_HOST         optional, default smtp.gmail.com
  SMTP_PORT         optional, default 465 (SSL)

Automation examples (cron / Task Scheduler / GitHub Actions) are at the bottom.
"""

import argparse
import html
import logging
import os
import re
import smtplib
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # very old Python
    ZoneInfo = None

# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------
# Each list is tried in order; the first feed that works is used.
INDIA_FEEDS = [
    "https://timesofindia.indiatimes.com/rssfeeds/-2128936835.cms",  # India news
    "https://timesofindia.indiatimes.com/rssfeedstopstories.cms",    # fallback
]
WORLD_FEEDS = [
    "https://timesofindia.indiatimes.com/rssfeeds/296589292.cms",    # World news
    "https://timesofindia.indiatimes.com/rssfeeds/671314.cms",       # fallback
]
NUM_INDIA = 8
NUM_WORLD = 2
MAX_AGE_HOURS = 24
OUTPUT_DIR = Path(__file__).resolve().parent / "digests"
try:
    TIMEZONE = ZoneInfo("Asia/Kolkata")
except Exception:
    # Windows has no timezone database unless `pip install tzdata` is run.
    # India has no daylight saving, so a fixed UTC+05:30 offset is identical.
    TIMEZONE = timezone(timedelta(hours=5, minutes=30), "IST")
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
FETCH_RETRIES = 3
FETCH_TIMEOUT = 20  # seconds

# Colours used in the HTML email
NAVY, ORANGE, BLUE = "#1a2a44", "#e8590c", "#1c7ed6"

log = logging.getLogger("toi_digest")


# --------------------------------------------------------------------------
# Fetching & parsing
# --------------------------------------------------------------------------
def fetch_feed(source: str) -> bytes:
    """Download an RSS feed (or read a local XML file, handy for testing)."""
    if os.path.isfile(source):
        return Path(source).read_bytes()

    last_error = None
    for attempt in range(1, FETCH_RETRIES + 1):
        try:
            req = urllib.request.Request(source, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
                return resp.read()
        except Exception as exc:
            last_error = exc
            log.warning("Fetch attempt %d/%d failed for %s: %s", attempt, FETCH_RETRIES, source, exc)
            time.sleep(2 * attempt)
    raise RuntimeError(f"Could not fetch {source}: {last_error}")


def clean_summary(raw: str, title: str, limit: int = 170) -> str:
    """Turn an RSS description (often HTML) into a short plain-text summary."""
    text = html.unescape(re.sub(r"<[^>]+>", " ", raw or ""))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) < 25 or text.lower().startswith(title.lower()[:30]):
        return ""  # empty, image-only, or just repeats the headline
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(".,;: ") + "..."
    return text


def parse_feed(xml_bytes: bytes) -> list[dict]:
    """Return [{title, link, published, summary}, ...] in feed order."""
    root = ET.fromstring(xml_bytes)
    stories, seen = [], set()

    for item in root.iter("item"):
        title = html.unescape((item.findtext("title") or "").strip())
        link = (item.findtext("link") or item.findtext("guid") or "").strip()
        if not title or not link or link in seen:
            continue
        seen.add(link)

        published = None
        pub_raw = item.findtext("pubDate")
        if pub_raw:
            try:
                published = parsedate_to_datetime(pub_raw.strip())
                if published.tzinfo is None:
                    published = published.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                published = None

        stories.append({
            "title": title,
            "link": link,
            "published": published,
            "summary": clean_summary(item.findtext("description"), title),
        })
    return stories


def load_stories(sources: list[str]) -> list[dict]:
    """Try each source in turn; return stories from the first that works."""
    for src in sources:
        try:
            stories = parse_feed(fetch_feed(src))
            if stories:
                log.info("Loaded %d stories from %s", len(stories), src)
                return stories
        except Exception as exc:
            log.warning("Skipping feed %s (%s)", src, exc)
    return []


def pick_top_stories(stories: list[dict], n: int, max_age_hours: int, exclude: set) -> list[dict]:
    """
    Keep feed order (the feed is ordered by importance), prefer stories from the
    last `max_age_hours`, and pad with the newest older ones if too few qualify.
    """
    pool = [s for s in stories if s["link"] not in exclude]
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    recent = [s for s in pool if s["published"] is None or s["published"] >= cutoff]

    if len(recent) < n:
        log.info("Only %d stories in the last %dh; padding with older ones.", len(recent), max_age_hours)
        older = [s for s in pool if s not in recent]
        older.sort(key=lambda s: s["published"], reverse=True)
        recent += older
    return recent[:n]


# --------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------
def when(story: dict) -> str:
    """e.g. '08:09 AM IST, 14 Dec  |  3 hrs ago'"""
    p = story["published"]
    if not p:
        return ""
    ist = p.astimezone(TIMEZONE)
    hours = int((datetime.now(timezone.utc) - p).total_seconds() // 3600)
    if hours < 1:
        ago = "just now"
    elif hours == 1:
        ago = "1 hr ago"
    else:
        ago = f"{hours} hrs ago"
    return f"{ist.strftime('%I:%M %p').lstrip('0')} IST, {ist.strftime('%d %b')}  |  {ago}"


def build_text(sections: list[tuple], today: datetime) -> str:
    """sections = [(icon, heading, [stories]), ...]"""
    width = 56
    lines = [
        "=" * width,
        "  📰  YOUR MORNING NEWS BRIEF",
        f"  {today.strftime('%A, %d %B %Y')}",
        "=" * width,
        "",
    ]
    n = 0
    for icon, heading, stories in sections:
        if not stories:
            continue
        lines += [f"{icon}  {heading}", "-" * width, ""]
        for s in stories:
            n += 1
            lines.append(f"{n}. {s['title']}")
            meta = when(s)
            if meta:
                lines.append(f"   🕒 {meta}")
            if s["summary"]:
                lines.append(f"   {s['summary']}")
            lines.append("   🔗 Read full story:")
            lines.append(f"   {s['link']}")
            lines.append("")
    lines += [
        "=" * width,
        "Source: The Times of India. Tap a link above to read the full story.",
    ]
    return "\n".join(lines)


def _card(n: int, s: dict, accent: str) -> str:
    summary = ""
    if s["summary"]:
        summary = ('<div style="font-size:14px;line-height:1.5;color:#495057;margin-top:8px;">'
                   + html.escape(s["summary"]) + "</div>")
    meta = ""
    if when(s):
        meta = ('<div style="font-size:12px;color:#868e96;margin-top:8px;">&#128339; '
                + html.escape(when(s)) + "</div>")
    return (
        '<tr><td style="padding:0 0 14px 0;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="background:#ffffff;border-radius:10px;border-left:5px solid {accent};">'
        '<tr><td style="padding:16px 18px;">'
        '<div style="font-size:12px;font-weight:700;color:{accent};letter-spacing:1px;">STORY {n}</div>'
        '<a href="{link}" style="display:block;margin-top:4px;font-size:18px;line-height:1.35;'
        'font-weight:700;color:{navy};text-decoration:none;">{title}</a>'
        '{summary}{meta}'
        '<div style="margin-top:12px;"><a href="{link}" style="display:inline-block;background:{accent};'
        'color:#ffffff;padding:8px 16px;border-radius:6px;font-size:13px;font-weight:600;'
        'text-decoration:none;">Read full story &rarr;</a></div>'
        '</td></tr></table></td></tr>'
    ).format(
        accent=accent, n=n, navy=NAVY,
        link=html.escape(s["link"], quote=True),
        title=html.escape(s["title"]),
        summary=summary, meta=meta,
    )


def build_html(sections: list[tuple], today: datetime) -> str:
    accents = [ORANGE, BLUE]
    body = []
    n = 0
    for idx, (icon, heading, stories) in enumerate(sections):
        if not stories:
            continue
        accent = accents[idx % len(accents)]
        body.append(
            '<tr><td style="padding:10px 0 12px 0;font-size:15px;font-weight:800;'
            'letter-spacing:1.5px;color:{a};">{h}</td></tr>'.format(a=accent, h=html.escape(heading))
        )
        for s in stories:
            n += 1
            body.append(_card(n, s, accent))

    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        '<body style="margin:0;padding:0;background:#f1f3f5;'
        'font-family:Segoe UI,Helvetica,Arial,sans-serif;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f1f3f5;">'
        '<tr><td align="center" style="padding:20px 10px;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:640px;">'
        # header banner
        '<tr><td style="background:{navy};border-radius:12px;padding:26px 24px;margin-bottom:16px;">'
        '<div style="font-size:12px;letter-spacing:2px;color:#ffa94d;font-weight:700;">THE TIMES OF INDIA</div>'
        '<div style="font-size:26px;font-weight:800;color:#ffffff;margin-top:6px;">Your Morning News Brief</div>'
        '<div style="font-size:14px;color:#ced4da;margin-top:6px;">{date}</div>'
        '</td></tr>'
        '<tr><td style="height:18px;line-height:18px;">&nbsp;</td></tr>'
        '{body}'
        '<tr><td style="padding:14px 0;text-align:center;font-size:12px;color:#868e96;">'
        'Headlines from The Times of India (RSS). Tap any headline or button to read the full story.'
        '</td></tr>'
        '</table></td></tr></table></body></html>'
    ).format(navy=NAVY, date=html.escape(today.strftime("%A, %d %B %Y")), body="".join(body))


def save_files(text: str, html_body: str, today: datetime) -> tuple[Path, Path]:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    stem = f"toi_brief_{today.strftime('%Y-%m-%d')}"
    txt_path = OUTPUT_DIR / f"{stem}.txt"
    html_path = OUTPUT_DIR / f"{stem}.html"
    txt_path.write_text(text, encoding="utf-8")
    html_path.write_text(html_body, encoding="utf-8")
    return txt_path, html_path


# --------------------------------------------------------------------------
# Email
# --------------------------------------------------------------------------
def send_email(text: str, html_body: str, txt_path: Path, today: datetime) -> None:
    sender = os.environ.get("EMAIL_SENDER")
    password = os.environ.get("EMAIL_PASSWORD")
    recipients = [r.strip() for r in os.environ.get("EMAIL_RECIPIENTS", "").split(",") if r.strip()]
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "465"))

    missing = [k for k, v in {"EMAIL_SENDER": sender, "EMAIL_PASSWORD": password,
                              "EMAIL_RECIPIENTS": recipients}.items() if not v]
    if missing:
        raise RuntimeError(f"Missing environment variable(s): {', '.join(missing)}")

    msg = EmailMessage()
    msg["Subject"] = f"📰 Your Morning News Brief - {today.strftime('%d %b %Y')}"
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg.set_content(text)                         # plain-text fallback
    msg.add_alternative(html_body, subtype="html")  # styled version with clickable links
    msg.add_attachment(txt_path.read_text(encoding="utf-8"), subtype="plain", filename=txt_path.name)

    with smtplib.SMTP_SSL(host, port, timeout=30) as server:
        server.login(sender, password)
        server.send_message(msg)
    log.info("Email sent to %d recipient(s).", len(recipients))


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def wait_until(hhmm: str, max_wait_minutes: int = 60) -> None:
    """
    Sleep until HH:MM India time, so the email goes out at a fixed time even
    when GitHub starts the job early or late. If that time has already passed
    (GitHub was late) it returns at once and the email is sent immediately.
    Waits are capped so a manual run at some random hour never hangs.
    """
    hour, minute = (int(x) for x in hhmm.split(":"))
    now = datetime.now(TIMEZONE)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    wait = (target - now).total_seconds()
    if wait <= 0:
        log.info("Target time %s IST already passed; sending now.", hhmm)
    elif wait > max_wait_minutes * 60:
        log.info("Target %s IST is more than %d min away; not waiting.", hhmm, max_wait_minutes)
    else:
        log.info("Waiting %d min %d s until %s IST...", wait // 60, wait % 60, hhmm)
        time.sleep(wait)


def main() -> int:
    parser = argparse.ArgumentParser(description="TOI morning brief: 8 India + 2 World headlines")
    parser.add_argument("--send-at", metavar="HH:MM",
                        help="wait until this India time (24h, e.g. 07:00) before fetching and sending")
    parser.add_argument("--send", action="store_true", help="email the brief after creating it")
    parser.add_argument("--india", type=int, default=NUM_INDIA, help="India stories (default 8)")
    parser.add_argument("--world", type=int, default=NUM_WORLD, help="World stories (default 2)")
    parser.add_argument("--india-feed", help="override India feed (URL or local XML file)")
    parser.add_argument("--world-feed", help="override World feed (URL or local XML file)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.send_at:
        wait_until(args.send_at)  # fetch news AFTER the wait so it is fresh at send time

    try:
        india_pool = load_stories([args.india_feed] if args.india_feed else INDIA_FEEDS)
        world_pool = load_stories([args.world_feed] if args.world_feed else WORLD_FEEDS)
        if not india_pool and not world_pool:
            raise RuntimeError("Could not load any news feed.")

        india = pick_top_stories(india_pool, args.india, MAX_AGE_HOURS, set())
        used = {s["link"] for s in india}
        world = pick_top_stories(world_pool, args.world, MAX_AGE_HOURS, used)
        used |= {s["link"] for s in world}

        # If one section came up short, top up with more India stories to keep the total.
        short = args.india + args.world - len(india) - len(world)
        if short > 0:
            india += pick_top_stories(india_pool, short, MAX_AGE_HOURS, used)

        sections = [("📍", "TOP INDIA NEWS", india), ("🌍", "WORLD HEADLINES", world)]
        today = datetime.now(TIMEZONE)
        text = build_text(sections, today)
        html_body = build_html(sections, today)
        txt_path, html_path = save_files(text, html_body, today)
        log.info("Saved %d India + %d World stories to %s", len(india), len(world), OUTPUT_DIR)

        if args.send:
            send_email(text, html_body, txt_path, today)
        return 0
    except Exception as exc:
        log.error("Brief failed: %s", exc)
        return 1  # non-zero exit lets cron / GitHub Actions flag the failure


if __name__ == "__main__":
    sys.exit(main())


# ==========================================================================
# AUTOMATION: run every morning at 7:00 AM IST
# ==========================================================================
#
# Option A - Windows Task Scheduler (PC must be on at that time):
#   Create Basic Task > Daily 7:00 AM > Start a program:
#     Program:   python
#     Arguments: "C:\path\to\toi_daily_digest.py" --send
#   (set EMAIL_SENDER / EMAIL_PASSWORD / EMAIL_RECIPIENTS as user
#    environment variables first)
#
# Option B - Linux/macOS cron:
#   0 7 * * * EMAIL_SENDER="you@gmail.com" EMAIL_PASSWORD="app-password" \
#     EMAIL_RECIPIENTS="a@x.com" /usr/bin/python3 /path/to/toi_daily_digest.py --send
#
# Option C - GitHub Actions (free, runs even when your PC is off).
#   Save as .github/workflows/daily-news.yml and add the three EMAIL_* values
#   as repository secrets. 7:00 AM IST = 01:30 UTC.
#
#   name: Daily TOI Brief
#   on:
#     schedule:
#       - cron: "30 1 * * *"
#     workflow_dispatch:
#   jobs:
#     send:
#       runs-on: ubuntu-latest
#       steps:
#         - uses: actions/checkout@v4
#         - uses: actions/setup-python@v5
#           with: { python-version: "3.12" }
#         - run: python toi_daily_digest.py --send
#           env:
#             EMAIL_SENDER: ${{ secrets.EMAIL_SENDER }}
#             EMAIL_PASSWORD: ${{ secrets.EMAIL_PASSWORD }}
#             EMAIL_RECIPIENTS: ${{ secrets.EMAIL_RECIPIENTS }}
# ==========================================================================
