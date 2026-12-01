"""
Live fetcher for eBird's My Checklists pages.

Needs your eBird login cookie, read from a file called cookie.txt that sits
next to these scripts (see load_cookie()). The cookie is NOT typed or pasted
into the terminal, because macOS terminals cut off very long input lines.
"""

import os
import re
import threading
import time
from datetime import datetime
from typing import List, Tuple

import requests

from parsers import parse_list_page, ChecklistSummary, TimelessChecklist

LIST_URL = "https://ebird.org/mychecklists"

# rowsPerPage escalation ladder: starts at 1000 (fast on slow wifi, enough for
# recent photos), grows only if the oldest row on the page is still too recent.
ROWS_PER_PAGE_LADDER = [1000, 2000, 5000, 10000, 20000, 50000]

# (connect timeout, read timeout) in seconds. Read timeout is generous because
# a 1000+ row page is several MB and your wifi may be slow.
TIMEOUT = (15, 180)
MAX_ATTEMPTS = 3

COOKIE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookie.txt")


class AuthError(RuntimeError):
    """eBird did not treat us as logged in (cookie missing, wrong, or expired)."""


def clean_cookie_text(raw: str) -> str:
    """Tolerates a leading 'Cookie:' label, line breaks from copy/paste, quotes, whitespace."""
    cookie = "".join((raw or "").split("\n")).replace("\r", "").strip()
    cookie = re.sub(r"^\s*cookie\s*:\s*", "", cookie, flags=re.IGNORECASE)
    return cookie.strip().strip('"').strip("'").strip()


def load_cookie(path: str = COOKIE_FILE) -> str:
    """Read the Cookie header value from cookie.txt."""
    if not os.path.exists(path):
        raise FileNotFoundError(
            f"Could not find {path}\n"
            "Paste your eBird cookie into the app's setup page (or create cookie.txt)."
        )
    with open(path, "r", encoding="utf-8") as f:
        cookie = clean_cookie_text(f.read())
    if not cookie:
        raise ValueError(f"{path} is empty. Paste your eBird cookie into the app's setup page.")
    if "=" not in cookie:
        raise ValueError(
            "The saved cookie doesn't look like a cookie string (no 'name=value' pairs). "
            "It should look like: name1=value1; name2=value2; ..."
        )
    return cookie


def save_cookie(raw: str, path: str = COOKIE_FILE) -> str:
    cookie = clean_cookie_text(raw)
    if not cookie or "=" not in cookie:
        raise ValueError("That doesn't look like a cookie string (expected name=value; name=value; ...).")
    with open(path, "w", encoding="utf-8") as f:
        f.write(cookie)
    return cookie


def get_session(cookie_header: str) -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "Cookie": cookie_header,
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        ),
        # Force English so date strings in the page match what the parser expects
        "Accept-Language": "en-US,en;q=0.9",
    })
    return session


def _get_with_retries(session: requests.Session, url: str, params=None) -> requests.Response:
    last_err = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            resp = session.get(url, params=params, timeout=TIMEOUT)
            resp.raise_for_status()
            return resp
        except (requests.ConnectionError, requests.Timeout) as e:
            last_err = e
            if attempt < MAX_ATTEMPTS:
                wait = 3 * attempt
                print(f"    network problem ({type(e).__name__}); retrying in {wait}s "
                      f"(attempt {attempt}/{MAX_ATTEMPTS})...")
                time.sleep(wait)
    raise RuntimeError(f"Network failed after {MAX_ATTEMPTS} attempts: {last_err}")


def _looks_logged_out(resp: requests.Response) -> bool:
    """After redirects, a logged-out request ends up on a login page, not ebird.org/mychecklists."""
    final = resp.url.lower()
    if "ebird.org/mychecklists" not in final:
        return True
    return False


def fetch_list_page(session: requests.Session, rows_per_page: int) -> str:
    # Parameters mirror the expanded URL you use in the browser
    resp = _get_with_retries(
        session,
        LIST_URL,
        params={
            "year": "",
            "m": "",
            "d": "",
            "sharedFilter": "all",
            "currentRow": 1,
            "rowsPerPage": rows_per_page,
        },
    )
    if _looks_logged_out(resp):
        raise AuthError(
            f"eBird redirected to {resp.url}\n"
            "That means the cookie wasn't accepted (expired, incomplete, or copied from "
            "a logged-out page). Get a fresh cookie from a page where you're logged in "
            "and replace the contents of cookie.txt."
        )
    return resp.text


def check_login(session: requests.Session) -> int:
    """
    Cheap sanity check before the big downloads: fetch just 10 rows.
    Returns how many timed rows were parsed. Raises AuthError if not logged in.
    """
    html = fetch_list_page(session, 10)
    rows, timeless = parse_list_page(html)
    if not rows and not timeless:
        raise AuthError(
            "Page loaded but no checklists were found in it. Either the cookie isn't "
            "logged in as you, or eBird changed its page layout."
        )
    return len(rows)


def covering_from(fetch_html, earliest_needed_dt: datetime, log=print):
    """
    Fetch enough checklist history to cover earliest_needed_dt, escalating rowsPerPage as
    needed. `fetch_html(rows_per_page)` returns the My Checklists page HTML from any source
    (a cookie-based request, or a logged-in Chrome window).
    Returns (timed_rows sorted oldest->newest, timeless_rows).
    """
    for rows_per_page in ROWS_PER_PAGE_LADDER:
        log(f"  fetching {rows_per_page} checklists...")
        html = fetch_html(rows_per_page)
        rows, timeless = parse_list_page(html)

        if not rows:
            raise AuthError("No checklist rows were found on the page -- not logged in to eBird, "
                            "or eBird changed its page layout.")

        oldest_on_page = min(r.start_dt for r in rows)
        log(f"    got {len(rows)} timed rows, {len(timeless)} timeless rows; "
            f"oldest on page = {oldest_on_page}")

        # If the page returned fewer rows than requested, we've reached the end
        # of your history -- escalating further can't help.
        reached_end = (len(rows) + len(timeless)) < rows_per_page

        if oldest_on_page <= earliest_needed_dt or reached_end:
            if oldest_on_page > earliest_needed_dt:
                log(f"    NOTE: your full history only goes back to {oldest_on_page}, "
                    f"which is later than {earliest_needed_dt}.")
            rows.sort(key=lambda r: r.start_dt)
            return rows, timeless

        log(f"    doesn't reach back to {earliest_needed_dt}; escalating...")

    raise RuntimeError(
        f"Could not cover {earliest_needed_dt} even at rowsPerPage={ROWS_PER_PAGE_LADDER[-1]}."
    )


def fetch_checklists_covering(
    session: requests.Session,
    earliest_needed_dt: datetime,
    verbose: bool = True,
    log=print,
) -> Tuple[List[ChecklistSummary], List[TimelessChecklist]]:
    """Cookie-based version (used by the older command-line tools)."""
    return covering_from(lambda n: fetch_list_page(session, n), earliest_needed_dt,
                         log if verbose else (lambda m: None))


# --- eBird API (official, key-based) --------------------------------------

API_BASE = "https://api.ebird.org/v2"
API_KEY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "api_key.txt")


def load_api_key(path: str = API_KEY_FILE) -> str:
    """
    API key from api_key.txt (next to these scripts), or from the
    EBIRD_API_KEY environment variable if the file doesn't exist.
    """
    key = ""
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            key = f.read()
    elif os.environ.get("EBIRD_API_KEY"):
        key = os.environ["EBIRD_API_KEY"]
    else:
        raise FileNotFoundError(
            f"Could not find {path}\n"
            "Create a text file named api_key.txt in the same folder as these scripts, "
            "paste your eBird API key into it, and save."
        )
    key = "".join(key.split()).strip('"').strip("'")
    if not key:
        raise ValueError(f"{path} is empty. Paste your eBird API key into it and save.")
    return key


class ApiPacer:
    """
    One shared pace for every eBird API request, whichever thread makes it.
      * requests are spaced out (`interval` seconds apart)
      * when eBird says "slow down" (HTTP 429), ALL requests pause together, honouring
        its Retry-After if it sends one, and the spacing is doubled for the rest of the session
      * after a run of successes the spacing gradually shrinks back
    """

    def __init__(self, floor: float = 0.35, ceiling: float = 4.0, backoff_base: float = 5.0, backoff_max: float = 60.0):
        self.lock = threading.Lock()
        self.floor, self.ceiling = floor, ceiling
        self.backoff_base, self.backoff_max = backoff_base, backoff_max
        self.interval = floor
        self.next_ok = 0.0
        self.blocked_until = 0.0
        self.strikes = 0
        self.streak = 0

    def configure(self, floor: float, backoff_base: float = 5.0, backoff_max: float = 60.0):
        with self.lock:
            self.floor, self.interval = floor, floor
            self.backoff_base, self.backoff_max = backoff_base, backoff_max

    def wait_turn(self, hook=None):
        announced = False
        while True:
            with self.lock:
                now = time.monotonic()
                start_at = max(self.next_ok, self.blocked_until)
                if now >= start_at:
                    self.next_ok = now + self.interval
                    break
                delay = start_at - now
                blocked = self.blocked_until > now
            if blocked and hook:
                hook(f"eBird asked us to slow down; waiting {delay:.0f}s...")
                announced = True
            time.sleep(min(delay, 1.0))
        if announced and hook:
            hook("")

    def on_rate_limited(self, retry_after=None) -> float:
        with self.lock:
            self.interval = min(self.interval * 2 if self.interval > 0 else 0.5, self.ceiling)
            wait = retry_after if retry_after else min(self.backoff_base * (2 ** self.strikes), self.backoff_max)
            self.strikes += 1
            self.streak = 0
            self.blocked_until = max(self.blocked_until, time.monotonic() + wait)
            return wait

    def on_success(self):
        with self.lock:
            self.streak += 1
            if self.streak >= 10:
                self.streak = 0
                self.strikes = 0
                self.interval = max(self.floor, self.interval * 0.8)


API_PACER = ApiPacer()
RATE_HOOK = None          # set by the app: called with a message while waiting on eBird, "" when done
MAX_RATE_LIMIT_RETRIES = 8


def _retry_after_seconds(resp):
    try:
        v = (getattr(resp, "headers", None) or {}).get("Retry-After")
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def fetch_checklist_api(api_key: str, checklist_id: str) -> dict:
    """
    GET /v2/product/checklist/view/<id>  -> parsed JSON dict.
    Paced through API_PACER so many lookups never hit eBird's rate limit all at once.
    """
    url = f"{API_BASE}/product/checklist/view/{checklist_id}"
    headers = {"X-eBirdApiToken": api_key, "Accept": "application/json"}

    net_attempts = rate_attempts = 0
    while True:
        API_PACER.wait_turn(RATE_HOOK)
        try:
            resp = requests.get(url, headers=headers, timeout=TIMEOUT)
        except (requests.ConnectionError, requests.Timeout) as e:
            net_attempts += 1
            if net_attempts >= MAX_ATTEMPTS:
                raise RuntimeError(f"Network problem reaching the eBird API for {checklist_id}: {e}")
            time.sleep(3 * net_attempts)
            continue

        if resp.status_code in (401, 403):
            raise AuthError(
                f"eBird API rejected the key (HTTP {resp.status_code}). "
                "Check that api_key.txt contains only your API key, with no extra text."
            )
        if resp.status_code == 429:
            rate_attempts += 1
            wait = API_PACER.on_rate_limited(_retry_after_seconds(resp))
            print(f"    eBird API rate limit hit; slowing down (pausing {wait:.0f}s)")
            if rate_attempts >= MAX_RATE_LIMIT_RETRIES:
                raise RuntimeError("eBird's API is limiting requests right now. Wait a few minutes and try again.")
            continue                        # wait_turn() holds this request until the pause is over
        if resp.status_code in (400, 404):
            raise RuntimeError(f"eBird API doesn't recognise checklist {checklist_id} (HTTP {resp.status_code}).")
        resp.raise_for_status()
        try:
            data = resp.json()
        except ValueError:
            raise RuntimeError(f"API returned something that isn't JSON for {checklist_id}: {resp.text[:200]!r}")
        API_PACER.on_success()
        return data


def save_api_key(raw: str, path: str = API_KEY_FILE) -> str:
    key = "".join((raw or "").split()).strip('"').strip("'")
    if not key:
        raise ValueError("The API key is empty.")
    with open(path, "w", encoding="utf-8") as f:
        f.write(key)
    return key


def have_saved(path: str) -> bool:
    try:
        return os.path.exists(path) and os.path.getsize(path) > 0
    except OSError:
        return False
