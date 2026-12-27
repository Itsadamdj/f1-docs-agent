#!/usr/bin/env python3
"""
F1 document scraper.

Polls the FIA Formula 1 decision-documents page, downloads any newly published
PDFs to a folder on the Desktop (organized per event), and sends a phone push
notification (via ntfy.sh) whenever an *important* document appears — where
"important" means a penalty or a steward decision.

Standard library only — no pip installs required.

Usage:
    python3 f1_docs_scraper.py            # do a single check (used by launchd)
    python3 f1_docs_scraper.py --watch    # loop forever, checking every INTERVAL
    python3 f1_docs_scraper.py --watch 60 # loop, checking every 60 seconds
    python3 f1_docs_scraper.py --test-notify   # send a test push and exit
    python3 f1_docs_scraper.py --notify-only [MINUTES]
                                          # cloud notifier: no downloads; keeps
                                          # polling for MINUTES on race weekends
    python3 f1_docs_scraper.py --report [YEAR] # season penalty table (Markdown)
"""

import json
import os
import re
import subprocess
import sys
import time
import html
import base64
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# FIA Formula 1 World Championship decision-documents page. The page defaults to
# the most recent event, so this URL always reflects the current Grand Prix.
FIA_URL = "https://www.fia.com/documents/championships/fia-formula-one-world-championship-14"
FIA_BASE = "https://www.fia.com"

# Where downloaded PDFs are saved (one subfolder per event).
DOWNLOAD_DIR = Path.home() / "Desktop" / "F1 Documents"

# State + log live next to this script. F1_STATE_FILE lets the GitHub Action use
# its own separate state file (notify_state.json) so cloud and laptop don't clash.
SCRIPT_DIR = Path(__file__).resolve().parent
STATE_FILE = Path(os.environ.get("F1_STATE_FILE") or (SCRIPT_DIR / "state.json"))

# --- ntfy push configuration ----------------------------------------------
# ntfy.sh is a free, no-account push service. The topic is intentionally NOT
# stored in this (public) repo — it comes from the F1_NTFY_TOPIC env var:
#   * GitHub Action: from the F1_NTFY_TOPIC repository secret.
#   * Laptop agent:  from EnvironmentVariables in the launchd plist (local).
# If unset, NTFY_TOPIC stays "CHANGE_ME" and send_push() does nothing.
NTFY_TOPIC = os.environ.get("F1_NTFY_TOPIC") or "CHANGE_ME"
NTFY_SERVER = os.environ.get("F1_NTFY_SERVER") or "https://ntfy.sh"

# Set F1_NOTIFY=0 to download silently (the laptop agent uses this so that the
# cloud GitHub Action is the single source of phone notifications).
NOTIFY_ENABLED = os.environ.get("F1_NOTIFY", "1") != "0"

# How often --watch mode checks (seconds).
DEFAULT_INTERVAL = 120

# Downloaded PDFs older than this many days are deleted on each run.
RETENTION_DAYS = 30

# --- Race-weekend polling (cloud notifier) ----------------------------------
# Seconds between checks while a race weekend is on.
POLL_INTERVAL = 90
# "Race weekend" is inferred from document activity, so no calendar is needed:
# any new document in the last ACTIVE_DAYS, or a Thu-Sun within SEASON_DAYS of one.
ACTIVE_DAYS = 3
SEASON_DAYS = 21
# Warn once when the FIA page has been unreadable for this long.
OUTAGE_WARN_MINUTES = 20
# Undelivered pushes are retried on every check until they are this old.
PENDING_MAX_HOURS = 72
# Shell command run after state changes, so a long run saves progress as it goes.
STATE_HOOK = os.environ.get("F1_STATE_HOOK", "")

# Optional: comma-separated car numbers, e.g. "4,81". Penalties for these cars
# stay high priority; penalties for everyone else arrive at normal priority.
FAVOURITES = {int(n) for n in re.findall(r"\d+", os.environ.get("F1_FAVOURITES", ""))}

# --- Alert levels -----------------------------------------------------------
# Every document gets a category, which decides how loudly it is announced:
#   high -> its own push;  low -> silent, bundled into one push per check.
LEVELS = {
    "penalty": "high",
    "summons": "low",
    "no_action": "low",
    "lap_deleted": "low",
    "repeat_listing": "low",
    "routine": "none",
}

# Keyword fallback, used when Gemini is off or failing. A title/filename with
# none of these is routine.
IMPORTANT_KEYWORDS = [
    "decision",
    "penalty",
    "infringement",
    "offence",
    "offense",
    "summons",
    "reprimand",
    "disqualif",
    "protest",
    "right of review",
    "stewards",
]

# --- Gemini (optional) ------------------------------------------------------
# If GEMINI_API_KEY is set (free tier from https://aistudio.google.com/apikey),
# the notifier reads each new PDF with Gemini to categorize it and write a
# one-line summary for the push. If the key is absent or the API keeps failing,
# it falls back to keyword matching.
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
# Override with GEMINI_MODEL; otherwise these are tried in order until one works.
GEMINI_MODEL_CANDIDATES = (
    [os.environ["GEMINI_MODEL"]] if os.environ.get("GEMINI_MODEL") else
    ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-flash-latest"]
)
GEMINI_ATTEMPTS = 2        # tries per model on overload/timeout
GEMINI_RETRY_DELAY = 5     # seconds before a retry
GEMINI_DOC_BUDGET = 90     # stop starting new tries for a document after this
GEMINI_MIN_GAP = 10        # seconds between documents (free-tier rate limit)
GEMINI_MAX_FAILURES = 3    # consecutive failed documents before giving up for a check
_gemini_model_ok = None    # last model that worked in this process

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def log(msg: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {msg}", flush=True)


def http_get(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


# Matches each document anchor pointing at a decision-document PDF.
LINK_RE = re.compile(
    r'<a[^>]+href="(?P<href>/system/files/decision-document/[^"]+\.pdf)"[^>]*>'
    r'(?P<title>.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
TAG_RE = re.compile(r"<[^>]+>")
PUBLISHED_RE = re.compile(
    r"Published on\s*([0-9]{2}\.[0-9]{2}\.[0-9]{2}\s+[0-9]{2}:[0-9]{2}\s*\w+)",
    re.IGNORECASE,
)


def clean_text(raw: str) -> str:
    text = TAG_RE.sub("", raw)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_documents(page_html: str):
    """Yield dicts of {href, url, title, published, filename} for each doc."""
    docs = []
    for m in LINK_RE.finditer(page_html):
        href = m.group("href")
        title = clean_text(m.group("title"))
        # The "Published on ..." stamp is rendered inside the link text; pull it
        # out and strip it from the title.
        published = ""
        pub_match = PUBLISHED_RE.search(title)
        if pub_match:
            published = pub_match.group(1).strip()
            title = title[: pub_match.start()].replace("Published on", "").strip()
        filename = href.rsplit("/", 1)[-1]
        docs.append({
            "href": href,
            "url": FIA_BASE + href,
            "title": title or filename,
            "published": published,
            "filename": filename,
        })
    return docs


def event_folder_for(filename: str) -> str:
    """e.g. 2026_canadian_grand_prix_-_decision_....pdf -> '2026 Canadian Grand Prix'"""
    slug = filename.split("_-_", 1)[0]
    slug = slug.rsplit(".pdf", 1)[0]
    return slug.replace("_", " ").strip().title() or "Misc"


def title_cars(title: str) -> list:
    """The car a title is about. Later numbers ("collision with Car 41") are not."""
    m = re.search(r"\bcar (\d+)", title, re.IGNORECASE)
    return [int(m.group(1))] if m else []


def keyword_category(doc: dict) -> str:
    """Categorize from the title/filename alone."""
    text = f"{doc['title']} {doc['filename'].replace('_', ' ')}".lower()
    if not any(kw in text for kw in IMPORTANT_KEYWORDS):
        return "routine"
    if "summons" in text:
        return "summons"
    if "deleted lap" in text:
        return "lap_deleted"
    # "Decision - Car 6 - Alleged ..." is how the FIA titles cleared incidents;
    # actual breaches are titled "Infringement" (or a plain "Decision - Car 4").
    if "decision" in text and "alleged" in text:
        return "no_action"
    return "penalty"


GEMINI_PROMPT = (
    "You are monitoring official FIA Formula 1 documents. Categorize THIS document:\n"
    "- penalty: it announces a sanction on a driver or team: time or grid "
    "penalty, drive-through, pit lane start, fine, reprimand, warning, "
    "disqualification; or it rules on a protest or right of review.\n"
    "- no_action: a stewards' decision that imposes no sanction.\n"
    "- lap_deleted: the only consequence is deleted lap times.\n"
    "- summons: a driver or team is called to the stewards; no outcome yet.\n"
    "- repeat_listing: a classification, starting grid or component list that "
    "mentions penalties or breaches as part of a wider listing.\n"
    "- routine: anything else (timetables, entry lists, clean classifications, "
    "scrutineering, event notes, championship points).\n\n"
    "summary: one concise sentence with the driver and car number, the offence "
    "and the outcome, including any penalty points; empty for routine.\n"
    "cars: numbers of the cars sanctioned or summoned, not other cars involved.\n"
    "penalty_points: super licence points imposed by this document, else 0.\n"
)
GEMINI_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "category": {"type": "STRING", "enum": list(LEVELS)},
        "summary": {"type": "STRING"},
        "cars": {"type": "ARRAY", "items": {"type": "INTEGER"}},
        "penalty_points": {"type": "INTEGER"},
    },
    "required": ["category", "summary", "cars", "penalty_points"],
}


def parse_gemini(payload: dict) -> dict:
    """Extract the assessment; raises ValueError if it is cut off or malformed."""
    try:
        candidate = payload["candidates"][0]
        if candidate.get("finishReason", "STOP") != "STOP":
            raise ValueError(f"incomplete answer ({candidate['finishReason']})")
        text = "".join(part.get("text", "") for part in candidate["content"]["parts"])
        data = json.loads(text)
        if data["category"] not in LEVELS:
            raise ValueError(f"unknown category {data['category']!r}")
        return {
            "category": data["category"],
            "summary": " ".join(str(data.get("summary") or "").split()),
            "cars": [int(c) for c in data.get("cars") or []],
            "penalty_points": int(data.get("penalty_points") or 0),
        }
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        raise ValueError(f"unexpected answer format ({e!r})")


def gemini_assess(pdf_bytes: bytes, title: str):
    """Categorize + summarize a PDF with Gemini.

    Returns a dict (see parse_gemini), or None if every attempt failed —
    signalling the caller to fall back to keywords.
    """
    global _gemini_model_ok
    if not GEMINI_API_KEY:
        return None
    body = json.dumps({
        "contents": [{"parts": [
            {"inline_data": {
                "mime_type": "application/pdf",
                "data": base64.b64encode(pdf_bytes).decode(),
            }},
            {"text": GEMINI_PROMPT + f"\nDocument title: {title}"},
        ]}],
        # "Thinking" tokens also come out of this budget, so keep it generous
        # or the answer gets truncated.
        "generationConfig": {
            "temperature": 0,
            "maxOutputTokens": 8192,
            "responseMimeType": "application/json",
            "responseSchema": GEMINI_SCHEMA,
        },
    }).encode()

    deadline = time.monotonic() + GEMINI_DOC_BUDGET
    # Start with the model that last worked, but keep the others as backup.
    models = sorted(GEMINI_MODEL_CANDIDATES, key=lambda m: m != _gemini_model_ok)
    for model in models:
        for attempt in range(GEMINI_ATTEMPTS):
            if time.monotonic() > deadline:
                log("Gemini is taking too long; falling back to keywords.")
                return None
            if attempt:
                time.sleep(GEMINI_RETRY_DELAY)
            req = urllib.request.Request(
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:generateContent",
                data=body, method="POST",
                headers={"Content-Type": "application/json",
                         "x-goog-api-key": GEMINI_API_KEY},
            )
            try:
                with urllib.request.urlopen(req, timeout=45) as resp:
                    result = parse_gemini(json.loads(resp.read()))
                _gemini_model_ok = model
                return result
            except urllib.error.HTTPError as e:
                log(f"Gemini model '{model}': HTTP {e.code}.")
                if e.code < 500:     # rejected or rate-limited: try next model
                    break
            except Exception as e:
                log(f"Gemini model '{model}' failed: {e}")
    log("No Gemini model answered; falling back to keywords.")
    return None


def assess(doc: dict, use_gemini: bool) -> tuple:
    """Return (assessment dict, gemini_failed)."""
    category = keyword_category(doc)
    result = {"category": category, "cars": title_cars(doc["title"])}
    if not use_gemini:
        return result, False
    try:
        answer = gemini_assess(http_get(doc["url"]), doc["title"])
    except Exception as e:
        log(f"Could not read {doc['filename']}: {e}")
        return result, False
    if answer is None:
        return result, True
    if answer["category"] == "routine" and category != "routine":
        # Never let the model drop a document whose title says it matters.
        answer["category"] = category if LEVELS[category] == "low" else "no_action"
    if not answer["cars"]:
        answer["cars"] = result["cars"]
    return answer, False


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            log("State file unreadable; starting fresh.")
    return {}


def save_state(state: dict) -> None:
    write_json(STATE_FILE, state)


def write_json(path: Path, data: dict) -> None:
    """Write via a temp file so an interrupted run can't leave half a file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


def download_pdf(doc: dict) -> Path:
    folder = DOWNLOAD_DIR / event_folder_for(doc["filename"])
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / doc["filename"]
    if dest.exists():
        return dest
    data = http_get(doc["url"])
    dest.write_bytes(data)
    return dest


def cleanup_old(days: int = RETENTION_DAYS) -> None:
    """Delete downloaded PDFs older than `days`, then remove empty event folders.

    State entries are kept so deleted-but-old documents are never re-downloaded.
    """
    if not DOWNLOAD_DIR.exists():
        return
    cutoff = time.time() - days * 86400
    removed = 0
    for pdf in DOWNLOAD_DIR.rglob("*.pdf"):
        try:
            if pdf.stat().st_mtime < cutoff:
                pdf.unlink()
                removed += 1
        except OSError as e:
            log(f"Could not delete {pdf}: {e}")
    # Prune now-empty event folders.
    for folder in sorted(DOWNLOAD_DIR.glob("*"), reverse=True):
        if folder.is_dir() and not any(folder.iterdir()):
            try:
                folder.rmdir()
            except OSError:
                pass
    if removed:
        log(f"Cleanup: deleted {removed} PDF(s) older than {days} days.")


def send_push(title: str, message: str, click_url: str = "",
              priority: str = "high", tags: str = "checkered_flag,rotating_light") -> bool:
    """Send a push. Returns False if it should be retried later."""
    if not NOTIFY_ENABLED:
        log(f"Notifications disabled (F1_NOTIFY=0); would have pushed: {title}")
        return True
    if not NTFY_TOPIC or NTFY_TOPIC.startswith("CHANGE"):
        log("ntfy topic not configured; cannot push.")
        return False
    url = f"{NTFY_SERVER}/{NTFY_TOPIC}"
    headers = {
        "Title": title.replace("—", "-").encode("ascii", "ignore").decode(),
        "Priority": priority,
        "Tags": tags,
        "User-Agent": USER_AGENT,
    }
    if click_url:
        headers["Click"] = click_url
    req = urllib.request.Request(
        url, data=message.encode("utf-8"), headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
    except Exception as e:
        log(f"Push failed: {e}")
        return False
    log(f"Push sent: {title}")
    return True


def push_priority(cars: list) -> str:
    if FAVOURITES and cars and not FAVOURITES.intersection(cars):
        return "default"
    return "high"


def flush_pending(state: dict, high_only: bool = False) -> bool:
    """Send every alert still marked "pending"; True if none are left unsent.

    The mark is cleared (and saved) only once ntfy accepts the push, so a failed
    push is retried on the next check rather than lost.
    """
    now = datetime.now(timezone.utc)
    low = []
    for href, entry in state.items():
        if not entry.get("pending"):
            continue
        if now - datetime.fromisoformat(entry["seen_at"]) > timedelta(hours=PENDING_MAX_HOURS):
            log(f"Giving up on undelivered alert: {entry['title']}")
            del entry["pending"]
            save_state(state)
            continue
        if entry["level"] == "low":
            low.append((href, entry))
            continue
        event = event_folder_for(href.rsplit("/", 1)[-1])
        stamp = f"{event} · {entry['published']}".strip(" ·")
        if not send_push(
            title=f"F1 — {entry['title']}",
            message=f"{entry.get('summary', '')}\n{stamp}".strip(),
            click_url=FIA_BASE + href,
            priority=push_priority(entry.get("cars", [])),
        ):
            return False
        del entry["pending"]
        save_state(state)
    if high_only:
        return True

    # ntfy turns messages over 4096 bytes into attachments, so send in batches.
    while low:
        batch, lines, size = [], [], 0
        while low:
            href, entry = low[0]
            line = f"• {entry.get('summary') or entry['title']}"
            size += len(line.encode()) + 1
            if batch and size > 3800:
                break
            batch.append(low.pop(0))
            lines.append(line)
        one = len(batch) == 1
        if not send_push(
            title=f"F1 — {batch[0][1]['title']}" if one
            else f"F1 — {len(batch)} minor stewards' updates",
            message=lines[0][2:] if one else "\n".join(lines),
            click_url=FIA_BASE + batch[0][0] if one else FIA_URL,
            priority="low",
            tags="checkered_flag",
        ):
            return False
        for _, entry in batch:
            del entry["pending"]
        save_state(state)
    return True


# ---------------------------------------------------------------------------
# Core check
# ---------------------------------------------------------------------------

def check_once(notify_only: bool = False) -> tuple:
    """One pass over the FIA page. Returns (page_ok, pushes_ok).

    notify_only=True (used by the cloud GitHub Action) skips downloads and
    retention cleanup — it only detects new important docs and pushes.
    """
    state = load_state()
    first_run = len(state) == 0
    pushes_ok = flush_pending(state)       # anything a previous check couldn't send

    try:
        page = http_get(FIA_URL).decode("utf-8", "replace")
    except Exception as e:
        log(f"Failed to fetch FIA page: {e}")
        return False, pushes_ok

    docs = parse_documents(page)
    if not docs:
        log("No documents parsed — FIA page layout may have changed.")
        return False, pushes_ok

    new_docs = [d for d in docs if d["href"] not in state]
    log(f"{len(docs)} docs on page, {len(new_docs)} new. (notify_only={notify_only})")
    # Oldest first (the page lists newest first), with likely-routine docs last
    # so they never hold up an alert.
    new_docs.reverse()
    new_docs.sort(key=lambda d: keyword_category(d) == "routine")

    # Only the cloud notifier uses Gemini, and not while seeding (first run).
    use_gemini = notify_only and not first_run and bool(GEMINI_API_KEY)
    gemini_failures = 0
    last_call = None
    for doc in new_docs:
        if use_gemini and last_call is not None:
            time.sleep(max(0, last_call + GEMINI_MIN_GAP - time.monotonic()))
        last_call = time.monotonic()
        result, failed = assess(doc, use_gemini)
        gemini_failures = gemini_failures + 1 if failed else 0
        if gemini_failures >= GEMINI_MAX_FAILURES:
            log("Gemini looks down; using keywords for the rest of this check.")
            use_gemini = False

        level = LEVELS[result["category"]]
        entry = {
            "title": doc["title"],
            "published": doc["published"],
            "important": level != "none",
            "seen_at": datetime.now(timezone.utc).isoformat(),
            "level": level,
            **{k: v for k, v in result.items() if v},
        }
        if level != "none" and not first_run:
            entry["pending"] = True
        if not notify_only:
            try:
                entry["saved_to"] = str(download_pdf(doc))
            except Exception as e:
                log(f"Download failed for {doc['filename']}: {e}")
                continue
        state[doc["href"]] = entry
        summary = entry.get("summary", "")
        log(f"  [{result['category']}] {doc['title']}" + (f" — {summary}" if summary else ""))
        if not first_run:
            save_state(state)
            if level == "high":
                pushes_ok = flush_pending(state, high_only=True)

    if first_run:
        save_state(state)
        log(f"First run: seeded {len(new_docs)} existing docs (no push sent).")
    else:
        pushes_ok = flush_pending(state)
    if not notify_only:
        cleanup_old()
    return True, pushes_ok


# ---------------------------------------------------------------------------
# Cloud notifier loop
# ---------------------------------------------------------------------------

def is_race_weekend(state: dict, now: datetime) -> bool:
    if not state:
        return False
    age = now - max(datetime.fromisoformat(e["seen_at"]) for e in state.values())
    return (age < timedelta(days=ACTIVE_DAYS)
            or (age < timedelta(days=SEASON_DAYS) and now.weekday() >= 3))


def track_health(page_ok: bool, now: datetime) -> bool:
    """Push one warning per FIA-page outage, and one note when it recovers.

    The outage is remembered in a file so it also spans separate runs.
    Returns False if the warning could not be delivered.
    """
    path = STATE_FILE.with_name(STATE_FILE.stem + "_health.json")
    try:
        health = json.loads(path.read_text())
    except (OSError, ValueError):
        health = {}
    if page_ok:
        if health.get("warned") and not send_push(
                "F1 notifier recovered", "The FIA documents page is readable again.",
                click_url=FIA_URL, priority="low", tags="white_check_mark"):
            return False
        if health:
            path.unlink()
        return True
    if not health:
        health = {"failing_since": now.isoformat(), "warned": False}
        write_json(path, health)
    since = datetime.fromisoformat(health["failing_since"])
    if health["warned"] or now - since < timedelta(minutes=OUTAGE_WARN_MINUTES):
        return True
    if not send_push(
            "F1 notifier can't read the FIA page",
            f"No documents readable since {since:%d %b %H:%M} UTC, so alerts may be "
            "missing. The site may be down or its layout changed (an empty page is "
            "normal between seasons).",
            click_url=FIA_URL, priority="default", tags="warning"):
        return False
    health["warned"] = True
    write_json(path, health)
    return True


def run_state_hook() -> bool:
    """Save progress outside this machine. Returns False if it should be retried."""
    if not STATE_HOOK:
        return True
    result = subprocess.run(STATE_HOOK, shell=True)
    if result.returncode:
        log(f"State hook failed (exit {result.returncode}); will retry next check.")
    return result.returncode == 0


def notify_loop(minutes: float) -> int:
    """Check once, then keep checking for `minutes` while a race weekend is on.

    Returns a process exit code: 1 if alerts are still undelivered, so the
    failed GitHub run is an alarm that doesn't depend on ntfy.
    """
    deadline = time.monotonic() + minutes * 60
    saved = None
    while True:
        page_ok = pushes_ok = False
        try:
            page_ok, pushes_ok = check_once(notify_only=True)
        except Exception as e:
            log(f"Unexpected error: {e!r}")
        now = datetime.now(timezone.utc)
        pushes_ok = track_health(page_ok, now) and pushes_ok
        if not page_ok:
            print("::warning::Could not read documents from the FIA page.", flush=True)
        state = load_state()
        if state != saved and run_state_hook():
            saved = state
        active = is_race_weekend(state, now)
        if not active or time.monotonic() + POLL_INTERVAL >= deadline:
            break
        time.sleep(POLL_INTERVAL)

    # Tells the workflow whether to queue the next run straight away. Never for a
    # single check: that would restart itself endlessly without a pause.
    active = active and minutes > 0
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"active={'true' if active else 'false'}\n")
    return 0 if pushes_ok else 1


# ---------------------------------------------------------------------------
# Season report
# ---------------------------------------------------------------------------

POINTS_RE = re.compile(r"\b(\d+|one|two|three|four|five|six) penalty points?\b", re.IGNORECASE)
NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}
NO_ACTION_RE = re.compile(
    r"no further action|no (?:\w+ )?penalty|not to penali[sz]e|no action", re.IGNORECASE)
LAPS_ONLY_RE = re.compile(r"lap times?\b.*\bdeleted", re.IGNORECASE)
NAME = r"((?:[^\W\d_][\w'’-]*\.? ){1,3}?[^\W\d_][\w'’-]*)"


def report_category(href: str, entry: dict) -> str:
    """Category of an entry, inferring it for ones saved before categories existed."""
    if "category" in entry:
        return entry["category"]
    category = keyword_category({"title": entry["title"],
                                 "filename": href.rsplit("/", 1)[-1]})
    summary = entry.get("summary", "")
    if category in ("penalty", "no_action") and summary:
        if NO_ACTION_RE.search(summary):
            return "no_action"
        if LAPS_ONLY_RE.search(summary) and not re.search(
                r"penalty|grid|fined|reprimand|warning", summary, re.IGNORECASE):
            return "lap_deleted"
        return "penalty"
    return category


def season_report(state: dict, year: str = "") -> str:
    """Markdown table of penalties per car for one season (default: latest)."""
    def season(href):
        return href.rsplit("/", 1)[-1][:4]
    year = year or max((season(h) for h in state if season(h).isdigit()), default="")
    cars, names, unread = {}, {}, 0
    for href, entry in state.items():
        if season(href) != year:
            continue
        summary = entry.get("summary", "")
        for pattern, name_first in ((NAME + r" \(Car (\d+)\)", True),
                                    (r"Car (\d+) \(" + NAME + r"\)", False)):
            for a, b in re.findall(pattern, summary):
                name, car = (a, b) if name_first else (b, a)
                name = re.sub(r"^(?:Drivers?|and) ", "", name)
                votes = names.setdefault(int(car), {})
                votes[name] = votes.get(name, 0) + 1
        if report_category(href, entry) != "penalty":
            continue
        affected = entry.get("cars") or title_cars(entry["title"])
        points = entry.get("penalty_points", 0)
        if "category" not in entry:
            m = POINTS_RE.search(summary)
            points = (NUMBER_WORDS.get(m.group(1).lower()) or int(m.group(1))) if m else 0
        if not points and ("category" not in entry or not summary):
            unread += 1        # nobody asked about, or could read, the points
        for car in set(affected):
            row = cars.setdefault(car, {"count": 0, "points": 0, "items": []})
            row["count"] += 1
            row["points"] += points
            row["items"].append(
                (event_folder_for(href.rsplit("/", 1)[-1]), summary or entry["title"]))
    if not cars:
        return f"No penalties recorded for {year or 'any season'}."

    def label(car):
        votes = names.get(car)
        return f"{max(votes, key=votes.get)} ({car})" if votes else f"Car {car}"
    order = sorted(cars, key=lambda c: (-cars[c]["points"], -cars[c]["count"], c))
    out = [f"## F1 {year} penalties", "",
           "| Driver (car) | Penalties | Penalty points |", "|---|--:|--:|"]
    out += [f"| {label(c)} | {cars[c]['count']} | {cars[c]['points']} |" for c in order]
    out += ["", "Unofficial: built from document titles and AI summaries. Includes fines, "
            "reprimands and warnings, and team breaches filed under a car."]
    if unread:
        out += ["", f"**Penalty points are a minimum:** {unread} of these documents were "
                "saved without recording whether points were given."]
    for c in order:
        out += ["", f"### {label(c)}"]
        out += [f"- **{event}:** {text}" for event, text in cars[c]["items"]]
    return "\n".join(out)


def send_demo() -> None:
    """Send notifications formatted exactly like real penalty alerts.

    Reproduces the two McLaren disqualifications from the 2025 Las Vegas Grand
    Prix (both cars excluded for the rear skid block / plank being below the
    minimum permitted thickness). Useful for seeing what genuine alerts look
    like on your phone.
    """
    global NOTIFY_ENABLED
    NOTIFY_ENABLED = True  # force send even if F1_NOTIFY=0 in the environment
    event = "2025 Las Vegas Grand Prix"
    stamp = "23.11.25 04:18 CET"
    alerts = [
        ("F1 — Doc 58 - Decision - Car 04",
         "Lando Norris (Car 4) disqualified from the race results — the "
         "rearmost skid block was found below the minimum permitted thickness, "
         "in breach of Technical Regulations Art. 3.5.9 e)."),
        ("F1 — Doc 59 - Decision - Car 81",
         "Oscar Piastri (Car 81) disqualified from the race results — excessive "
         "skid block wear below the 9 mm minimum, in breach of Technical "
         "Regulations Art. 3.5.9 e)."),
    ]
    for title, summary in alerts:
        send_push(title=title, message=f"{summary}\n{event} · {stamp}",
                  click_url=FIA_URL)
        time.sleep(2)


def watch(interval: int) -> None:
    log(f"Watching FIA F1 documents every {interval}s. Ctrl-C to stop.")
    while True:
        try:
            check_once()
        except Exception as e:
            log(f"Unexpected error: {e}")
        time.sleep(interval)


def main() -> None:
    args = sys.argv[1:]
    if args and args[0] == "--test-notify":
        if not send_push("F1 docs scraper test", "If you see this, push works ✅",
                         click_url=FIA_URL):
            sys.exit(1)
        return
    if args and args[0] == "--demo":
        send_demo()
        return
    if args and args[0] == "--notify-only":
        sys.exit(notify_loop(float(args[1]) if len(args) > 1 else 0))
    if args and args[0] == "--report":
        print(season_report(load_state(), args[1] if len(args) > 1 else ""))
        return
    if args and args[0] == "--watch":
        interval = int(args[1]) if len(args) > 1 else DEFAULT_INTERVAL
        watch(interval)
        return
    check_once()


if __name__ == "__main__":
    main()
