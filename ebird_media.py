"""
Uploads photos to eBird's media pages using your installed Google Chrome.

Two layers:
  * upload_groups(...)   the loop: for each checklist, open its media page and add that
                         checklist's photos to the Habitat/Soundscape and/or Experience
                         section. It talks to a "driver", so it can be tested without a browser.
  * PlaywrightDriver     the real driver that controls Chrome.

Safety rules built in:
  * A photo is only ever given to the "Add Media" button of the ONE section it's meant for.
    If that section can't be pinned down with certainty, nothing is uploaded for it.
  * "Done" is never clicked.
"""

import os
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional
from urllib.parse import urlparse

from photos import prepare_for_upload

try:
    from playwright.sync_api import TimeoutError as PWTimeout
except ImportError:  # Playwright not installed yet (only needed when actually uploading)
    class PWTimeout(Exception):
        pass

HEADINGS = {"habitat": "Habitat/Soundscape", "experience": "Experience"}
ALL_HEADINGS = ["Habitat/Soundscape", "Experience", "Other animals"]
ADD_MEDIA = "Add Media"
KIND_LABELS = {"habitat": "Habitat/Soundscape", "experience": "Experience"}


class BlockedError(RuntimeError):
    """eBird's bot check did not clear."""


class SectionError(RuntimeError):
    """The target section of the media page couldn't be pinned down safely."""


@dataclass
class Item:
    pid: int
    path: str
    name: str
    kind: str          # "habitat" | "experience"
    caption: str = ""  # optional text for eBird's Caption box (max 300 characters)


@dataclass
class Group:
    checklist_id: str
    label: str
    items: List[Item] = field(default_factory=list)


# --- page helpers (real browser) -------------------------------------------------

def is_challenge(page) -> bool:
    try:
        return "not a bot" in (page.title() or "").lower()
    except Exception:
        return True


def goto_checked(page, url: str, challenge_wait_sec: int = 60) -> bool:
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    if is_challenge(page):
        waited = 0
        while waited < challenge_wait_sec and is_challenge(page):
            page.wait_for_timeout(1000)
            waited += 1
        if is_challenge(page):
            return False
    return True


def _count_file_inputs(page) -> int:
    total = 0
    for fr in page.frames:
        try:
            total += fr.locator("input[type=file]").count()
        except Exception:
            pass
    return total


def wait_for_uploader(page, max_sec: int = 25) -> bool:
    """Return as soon as the page has built its uploader (no fixed pauses)."""
    try:
        page.wait_for_selector("input[type=file]", state="attached", timeout=int(max_sec * 1000))
        return True
    except PWTimeout:
        return _count_file_inputs(page) > 0      # maybe it lives inside an iframe


def find_section(page, kind: str):
    """
    Locate the section for `kind` and nothing else. Returns (locator, "") or (None, reason).
    Checks: exactly ONE 'Add Media' button inside it, and none of the OTHER category
    headings inside it, so a photo can't end up in the wrong section or on a species.
    """
    own = HEADINGS[kind]
    heads = page.get_by_text(own, exact=True)
    if heads.count() == 0:
        return None, f"no '{own}' heading found on the page"
    section = heads.first.locator(
        f"xpath=ancestor::*[.//button[contains(normalize-space(.), '{ADD_MEDIA}')]][1]")
    if section.count() == 0:
        return None, f"found the '{own}' heading but no enclosing section with an 'Add Media' button"
    n = section.locator("button", has_text=ADD_MEDIA).count()
    if n != 1:
        return None, f"the '{own}' section holds {n} 'Add Media' buttons (expected exactly 1)"
    for other in ALL_HEADINGS:
        if other != own and section.get_by_text(other, exact=True).count() > 0:
            return None, f"the section found for '{own}' also contains '{other}', so it's too broad"
    return section, ""


def find_section_wait(page, kind: str, max_sec: float = 8.0):
    waited = 0.0
    while True:
        section, why = find_section(page, kind)
        if section is not None or waited >= max_sec:
            return section, why
        page.wait_for_timeout(200)
        waited += 0.2


def add_files(page, section, paths: List[str]) -> Optional[str]:
    try:
        with page.expect_file_chooser(timeout=8000) as chooser:
            section.locator("button", has_text=ADD_MEDIA).first.click()
        chooser.value.set_files(paths)
        return "file chooser"
    except PWTimeout:
        pass
    inputs = section.locator("input[type=file]")
    if inputs.count() == 1:
        inputs.first.set_input_files(paths)
        return "file input"
    return None


_ERROR_RE = re.compile(r"(upload failed|failed to upload|failed|error|unsupported|too large|try again)", re.I)


def error_hits(page) -> int:
    try:
        text = page.evaluate("() => ((document.body && document.body.innerText) || '')")
    except Exception:
        return 0
    return len(_ERROR_RE.findall(text or ""))


# --- watching the page's network traffic -----------------------------------------------
#
# eBird's media page handles an upload in two steps (seen in a real debug log):
#   1. the file is POSTed to an Amazon S3 "transcode inbox"                         (kind "s3")
#   2. about 2 seconds LATER the page POSTs .../add-checklist-media/<id> and PATCHes
#      .../media-metadata/patch/<id> to actually attach it to the checklist         (kinds "reg", "meta")
# A photo only counts as uploaded once step 2 has finished. Only these media requests are
# tracked: ads, analytics and conversion gateways (which can hang or fail from some
# countries) are ignored completely.

_MEDIA_URL_KINDS = (
    ("add-checklist-media", "reg"),
    ("media-metadata", "meta"),
    ("ml-media", "s3"),
    ("amazonaws.com", "s3"),
    ("media-assets", "media"),
    ("macaulaylibrary", "media"),
)


class UploadTracker:
    """Counts eBird media requests (and keeps a short diagnostic trail of them)."""

    def __init__(self):
        self.t0 = time.time()
        self.inflight = {}      # request -> kind
        self.n = {}             # counters such as "start:s3", "ok:reg", "fail:s3", "bad:reg"
        self.lines: List[str] = []

    def _now(self) -> float:
        return time.time() - self.t0

    @staticmethod
    def kind_of(req):
        try:
            method, rtype, url = req.method, req.resource_type, req.url.lower()
        except Exception:
            return None
        if method not in ("POST", "PUT", "PATCH") or rtype not in ("xhr", "fetch", "other"):
            return None
        for hint, kind in _MEDIA_URL_KINDS:
            if hint in url:
                return kind
        return None

    def _bump(self, key: str):
        self.n[key] = self.n.get(key, 0) + 1

    def count(self, what: str, kind: Optional[str] = None) -> int:
        if kind:
            return self.n.get(f"{what}:{kind}", 0)
        return sum(v for k, v in self.n.items() if k.startswith(what + ":"))

    def snapshot(self) -> dict:
        return dict(self.n)

    def delta(self, before: dict, what: str, kind: Optional[str] = None) -> int:
        if kind:
            return self.n.get(f"{what}:{kind}", 0) - before.get(f"{what}:{kind}", 0)
        return (sum(v for k, v in self.n.items() if k.startswith(what + ":"))
                - sum(v for k, v in before.items() if k.startswith(what + ":")))

    def busy(self, kinds) -> bool:
        return any(k in kinds for k in self.inflight.values())

    def _describe(self, req) -> str:
        try:
            u = urlparse(req.url)
            return f"{req.method} {u.hostname}{u.path[:70]}"
        except Exception:
            return "?"

    def _log(self, what: str, req, extra: str = ""):
        if len(self.lines) < 3000:
            self.lines.append(f"{self._now():8.1f}s  {what:9s} {self._describe(req)} {extra}".rstrip())

    def on_request(self, req):
        kind = self.kind_of(req)
        if kind:
            self.inflight[req] = kind
            self._bump(f"start:{kind}")
            self._log("START", req, f"[{kind}]")

    def on_finished(self, req):
        kind = self.inflight.pop(req, None)
        if kind is None:
            return
        status = None
        try:
            resp = req.response()
            status = resp.status if resp else None
        except Exception:
            pass
        if status is not None and status >= 400:
            self._bump(f"bad:{kind}")
        else:
            self._bump(f"ok:{kind}")
        self._log("FINISHED", req, f"[{kind}] -> {status}")

    def on_failed(self, req):
        kind = self.inflight.pop(req, None)
        if kind is None:
            return
        self._bump(f"fail:{kind}")
        self._log("FAILED", req, f"[{kind}]")

    def note(self, text: str):
        if len(self.lines) < 3000:
            self.lines.append(f"{self._now():8.1f}s  {text}")

    def dump(self, path: str):
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(self.lines) + "\n")
        except OSError:
            pass


# What the section looks like on the page (seen in screenshots):
#   uploading : the new photo's tile has a green progress bar (and sometimes a "Cancel" link)
#   finished  : the bar is gone and the tile shows "Add a caption..." under the file name

_PROBE_JS = r"""(el, names) => {
  const box = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  let cancel = 0;
  for (const e of el.querySelectorAll('button, a, [role=button], span, div, label')) {
    if (e.children.length === 0 && box(e) && (e.innerText || '').trim().toLowerCase() === 'cancel') cancel++;
  }
  let bars = 0;
  for (const e of el.querySelectorAll('progress, [role=progressbar], [class*="progress" i]')) { if (box(e)) bars++; }
  const text = (el.innerText || '').toLowerCase();
  const counts = {};
  for (const n of names) counts[n] = n ? text.split(n.toLowerCase()).length - 1 : 0;
  return { cancel: cancel, bars: bars, counts: counts,
           imgs: el.querySelectorAll('img').length,
           captions: (text.match(/add a caption/g) || []).length };
}"""


def empty_probe(names):
    return {"cancel": 0, "bars": 0, "counts": {n: 0 for n in names}, "imgs": 0, "captions": 0}


def wait_for_tiles(page, probe, names: List[str], base: dict, n_files: int, total_mb: float,
                   notify: Callable[[str], None], tracker: Optional[UploadTracker] = None,
                   before: Optional[dict] = None):
    """
    Wait until the n_files photos just handed to a section are uploaded AND attached to the
    checklist. `probe()` reads the section on the page (None if unreadable just now), `base` is
    its state before the upload, `before` is tracker.snapshot() from before the upload.
    Returns (finished, warning, failed).

    Normal path (eBird's real sequence): the file reaches S3, then the page registers it on the
    checklist (add-checklist-media). Done once that registration has finished and the page shows
    nothing uploading. If the registration never comes, or is refused, that's a failure.
    If no S3/registration traffic is recognised at all (eBird changed something), the page's own
    content decides: the "Add a caption..." box, or the tile with nothing uploading for 6 s.
    Never waits forever.
    """
    before = before or {}
    soft = 45 + 12 * total_mb
    hard = 2 * soft + 60
    no_change_limit = 25 + 4 * total_mb
    reg_wait = 30.0                       # how long to wait for the registration after the S3 upload
    step = 0.25
    t, next_note = 0.0, 10.0
    seen_busy = names_work = False
    idle_since = cap_since = stable_since = s3_done_at = s3_err_since = None
    last_state = None
    probe_fail = 0

    def log(msg):
        if tracker is not None:
            tracker.note(msg)

    def d(what, kind=None):
        return tracker.delta(before, what, kind) if tracker is not None else 0

    while t < hard:
        page.wait_for_timeout(int(step * 1000))
        t += step
        cur = probe()
        if cur is None:
            probe_fail += 1
            if probe_fail >= 40:
                log("section could not be read repeatedly; giving up the check")
                return False, "couldn't read the page to confirm the upload finished - please check this checklist", False
            continue
        probe_fail = 0
        busy = cur["cancel"] > 0 or cur["bars"] > 0
        tiles_new = sum(max(0, cur["counts"].get(n, 0) - base["counts"].get(n, 0)) for n in names)
        imgs_new = cur["imgs"] - base["imgs"]
        caps_new = cur["captions"] - base["captions"]
        seen_busy = seen_busy or busy
        names_work = names_work or tiles_new > 0
        idle_since = None if busy else (t if idle_since is None else idle_since)
        cap_since = (t if cap_since is None else cap_since) if caps_new >= n_files else None

        s3_ok, reg_ok = d("ok", "s3"), d("ok", "reg")
        net_busy = tracker is not None and tracker.busy(("reg", "meta"))
        errs = d("bad") + d("fail")
        if s3_ok >= 1 and s3_done_at is None:
            s3_done_at = t

        state = (busy, cur["cancel"], cur["bars"], tiles_new, imgs_new, caps_new, s3_ok, reg_ok, net_busy)
        if state != last_state:
            log(f"page: busy={busy} bars={cur['bars']} cancel={cur['cancel']} new_tiles={tiles_new} "
                f"new_captions={caps_new} | s3_done={s3_ok} registered={reg_ok} registering={net_busy}")
            last_state = state

        done = False
        if tracker is not None and s3_ok >= 1:
            # --- eBird's normal path: file is on S3; now it must be registered on the checklist
            if reg_ok == 0 and (d("bad", "reg") + d("fail", "reg")) >= 1 and not net_busy:
                log("eBird refused the registration request")
                return False, "eBird refused to add the photo to the checklist - please check this checklist", True
            settled = reg_ok >= 1 and not net_busy and (caps_new >= n_files or reg_ok >= n_files)   # a stuck progress bar can't outvote this
            stable_since = (t if stable_since is None else stable_since) if settled else None
            if stable_since is not None and t - stable_since >= 1.0:
                done = True
            elif reg_ok >= 1 and not net_busy and not busy and idle_since is not None and t - idle_since >= 4.0:
                done = True                  # registered, but no caption box to see (different wording)
            elif reg_ok == 0 and t - s3_done_at >= reg_wait:
                log(f"no registration request {reg_wait:.0f}s after the file reached eBird")
                return False, "eBird received the photo but never added it to the checklist - please check this checklist", True
        else:
            # --- no recognised upload traffic: judge by what the page shows
            if tracker is not None and (d("bad", "s3") + d("fail", "s3")) >= 1 and s3_ok == 0 and not tracker.busy(("s3",)):
                s3_err_since = t if s3_err_since is None else s3_err_since
                if t - s3_err_since >= 3.0:
                    log("the S3 upload request failed")
                    return False, "the upload to eBird failed - please check this checklist", True
            if cap_since is not None and t - cap_since >= 3.0:
                done = True
            elif idle_since is not None and t - idle_since >= 6.0:
                done = (tiles_new >= n_files) if names_work else (seen_busy or imgs_new >= n_files)
        if done:
            warn = f"{errs} upload request(s) reported a problem - please check this checklist" if errs else ""
            page.wait_for_timeout(500)
            log(f"upload considered finished after {t:.0f}s")
            return True, warn, False

        changed = tiles_new > 0 or imgs_new > 0 or caps_new > 0 or seen_busy or d("start") > 0
        if not changed and t >= no_change_limit:
            log(f"nothing appeared in the section after {t:.0f}s")
            return False, "the photo never appeared on the page", True
        if t >= next_note:
            notify(f"  still uploading... ({t:.0f}s)")
            next_note += 10.0

    log(f"gave up waiting after {t:.0f}s")
    return False, f"still not confirmed after {t:.0f}s, so I moved on - please check this checklist", False


def _name_on_page(path: str, page_text: str) -> bool:
    """Is a photo with this file name (ignoring .jpg/.jpeg/.JPG differences) already on the page?"""
    base = os.path.splitext(os.path.basename(path))[0].lower().strip()
    if not base:
        return False
    return re.search(r"(?<![a-z0-9_])" + re.escape(base) + r"(?![a-z0-9])", (page_text or "").lower()) is not None


# --- adding a caption to an uploaded photo ---------------------------------------------------

def add_caption(ops, filename: str, caption: str) -> str:
    """Set the caption on one photo and return any problem as a short message."""
    stage = "selecting the photo"
    try:
        tile = ops.find_tile(filename)
        if tile is None:
            return "couldn't find exactly one uploaded tile with this filename"
        stage = "selecting only the matching tile"
        ops.select_tile(tile)
        stage = "waiting for the Caption box"
        box = ops.caption_box()
        stage = "confirming that only the matching tile is selected"
        if not ops.is_only_selected(tile):
            return "eBird did not confirm that only this photo was selected"

        stage = "checking the caption field and media ID"
        asset_id = ops.asset_id(tile)
        if asset_id is None:
            return "couldn't verify which eBird media item would receive the caption"
        if ops.caption_value(box) == caption:
            return ""

        stage = "waiting for eBird to acknowledge the caption save"
        return ops.save_caption(box, asset_id, caption)
    except PWTimeout:
        return f"timed out while {stage}"
    except Exception as e:
        return f"{type(e).__name__} while {stage}"


class PlaywrightCaptionOps:
    def __init__(self, page, section):
        self.page, self.section = page, section

    @staticmethod
    def _filename(tile):
        return tile.locator(".MediaUpload-mediaFileName--truncate")

    def find_tile(self, filename: str):
        exact_name = re.compile(r"^\s*" + re.escape(filename) + r"\s*$", re.IGNORECASE)
        tile = self.section.locator(".MediaUpload-figure").filter(
            has=self.page.locator(".MediaUpload-mediaFileName--truncate").filter(has_text=exact_name)
        )
        return tile if tile.count() == 1 else None

    def select_tile(self, tile):
        # A plain click on the filename selects this tile alone. Clicking the image opens the viewer.
        self._filename(tile).click(timeout=3500)

    def caption_box(self):
        box = self.page.locator('textarea#caption[name="caption"]')
        box.wait_for(state="visible", timeout=3500)
        return box

    def is_only_selected(self, tile) -> bool:
        count = self.page.locator(".Toolbar.selectedBackground strong").filter(
            has_text=re.compile(r"^\s*1\s+selected\s*$", re.IGNORECASE)
        )
        badge = tile.locator(".MediaUpload-select").filter(
            has_text=re.compile(r"^\s*Selected\s*$", re.IGNORECASE)
        )
        return count.count() == 1 and count.is_visible() and badge.count() == 1 and badge.is_visible()

    def asset_id(self, tile):
        label = tile.get_attribute("aria-labelledby", timeout=2500) or ""
        match = re.fullmatch(r"caption-(\d+)", label)
        return int(match[1]) if match else None

    def caption_value(self, box):
        return box.input_value(timeout=2500)

    def save_caption(self, box, asset_id: int, caption: str) -> str:
        def is_caption_response(response):
            request = response.request
            url = urlparse(response.url)
            if (request.method != "PATCH" or url.hostname != "ebird.org"
                    or not url.path.startswith("/media-metadata/patch/")):
                return False
            try:
                payload = request.post_data_json
            except (ValueError, TypeError):
                return False
            return (isinstance(payload, list) and len(payload) == 1
                    and isinstance(payload[0], dict)
                    and payload[0].get("assetId") == asset_id
                    and "caption" in payload[0])

        # eBird starts a debounced save from the input event. Listen before filling the field.
        with self.page.expect_response(is_caption_response, timeout=8000) as saved:
            box.fill(caption, timeout=2500)
        response = saved.value
        if not response.ok:
            return f"eBird rejected the caption save (HTTP {response.status})"
        if response.request.post_data_json[0]["caption"] != caption:
            return "eBird changed the caption text before saving it"
        return ""


# --- starting Chrome (shared by the list reader and the uploader) ---------------------------

def launch_chrome(pw, profile_dir: str):
    """
    Start your installed Google Chrome with the app's own profile (it remembers your eBird login).
    English is forced so eBird's dates read the way the parser expects.
    """
    opts = dict(channel="chrome", headless=False, viewport=None, locale="en-US", args=["--start-maximized"])
    try:
        # sandbox on: avoids Chrome's "unsupported command-line flag: --no-sandbox" warning bar
        return pw.chromium.launch_persistent_context(profile_dir, chromium_sandbox=True, **opts)
    except Exception:
        return pw.chromium.launch_persistent_context(profile_dir, **opts)


def first_page_only(ctx):
    """Chrome may restore tabs from an earlier session; close them so only one page is alive."""
    pages = list(ctx.pages)
    page = pages[0] if pages else ctx.new_page()
    for extra in pages[1:]:
        try:
            extra.close()
        except Exception:
            pass
    return page


LIST_PAGE_URL = "https://ebird.org/mychecklists?year=&m=&d=&sharedFilter=all&currentRow=1&rowsPerPage={n}"


class PlaywrightListBrowser:
    """Reads your My Checklists pages through the logged-in Chrome window (no cookie needed)."""

    def __init__(self, profile_dir: str):
        self.profile_dir = profile_dir
        self._pw = None
        self._ctx = None
        self.page = None

    def start(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self._ctx = launch_chrome(self._pw, self.profile_dir)
        self.page = first_page_only(self._ctx)

    def is_logged_in(self) -> bool:
        if not goto_checked(self.page, LIST_PAGE_URL.format(n=10)):
            raise BlockedError("eBird's bot check did not clear")
        return "ebird.org/mychecklists" in self.page.url

    def get_html(self, rows_per_page: int) -> str:
        if not goto_checked(self.page, LIST_PAGE_URL.format(n=rows_per_page)):
            raise BlockedError("eBird's bot check did not clear")
        if "ebird.org/mychecklists" not in self.page.url:
            raise PermissionError("eBird sent the Chrome window to its login page")
        try:
            self.page.wait_for_selector("li.ResultsStats", state="attached", timeout=60000)
        except PWTimeout:
            pass                      # an empty list, or a layout change: the parser decides
        return self.page.content()

    def close(self):
        try:
            if self._ctx:
                self._ctx.close()
        finally:
            if self._pw:
                self._pw.stop()


# --- the real driver ------------------------------------------------------------------

class PlaywrightDriver:
    def __init__(self, profile_dir: str, debug_path: Optional[str] = None):
        self.profile_dir = profile_dir
        self.debug_path = debug_path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "upload_debug.log")
        self._pw = None
        self._ctx = None
        self.page = None
        self.tracker = UploadTracker()
        self.notify: Callable[[str], None] = lambda m: None     # set by upload_groups

    def _attach(self, page):
        self.page = page
        page.on("request", self.tracker.on_request)
        page.on("requestfinished", self.tracker.on_finished)
        page.on("requestfailed", self.tracker.on_failed)

    def start(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self._ctx = launch_chrome(self._pw, self.profile_dir)
        self._attach(first_page_only(self._ctx))

    def is_logged_in(self) -> bool:
        if not goto_checked(self.page, "https://ebird.org/mychecklists?currentRow=1&rowsPerPage=10"):
            raise BlockedError("eBird's bot check did not clear")
        return "ebird.org/mychecklists" in self.page.url

    def open_media_page(self, checklist_id: str):
        url = f"https://ebird.org/checklist/{checklist_id}/media"
        self.tracker.note(f"--- opening {url}")
        if not goto_checked(self.page, url):
            raise BlockedError("eBird's bot check did not clear")
        if not wait_for_uploader(self.page):
            raise SectionError("the media page's uploader never finished loading")

    @staticmethod
    def _probe(section, names):
        try:
            return section.evaluate(_PROBE_JS, names, timeout=3000)
        except Exception:
            return None

    def _page_text(self) -> str:
        try:
            return self.page.evaluate("() => (document.body && document.body.innerText) || ''") or ""
        except Exception:
            return ""

    def add_photos(self, kind: str, paths: List[str], captions: Optional[dict] = None):
        """
        Add photos to one section. Returns (warning, skipped_paths, caption_issues):
          * photos whose file name is already on this checklist are NOT uploaded again (skipped_paths)
          * captions = {path: text}; each is added once its photo has finished uploading.
            caption_issues = {path: reason} for any that could not be added.
        """
        section, why = find_section_wait(self.page, kind)
        if section is None:
            raise SectionError(why)

        text = self._page_text()
        skipped = {p for p in paths if _name_on_page(p, text)}
        to_send = [p for p in paths if p not in skipped]
        for p in skipped:
            self.tracker.note(f"skipping {os.path.basename(p)}: a photo with that name is already on this checklist")
        if not to_send:
            return "", skipped, {}

        names = [os.path.basename(p) for p in to_send]
        total_mb = sum(os.path.getsize(p) for p in to_send) / 1e6
        base = self._probe(section, names) or empty_probe(names)
        before = self.tracker.snapshot()
        before_errs = error_hits(self.page)
        how = add_files(self.page, section, to_send)
        if how is None:
            raise SectionError("couldn't hand the photos to the uploader")
        self.tracker.note(f"handed {len(to_send)} photo(s), {total_mb:.1f} MB, to the {kind} section via {how}")
        self.notify(f"  sent {len(to_send)} photo(s) ({total_mb:.1f} MB) to {KIND_LABELS[kind]}; "
                    f"waiting for eBird to finish...")
        finished, warn, failed = wait_for_tiles(
            self.page, lambda: self._probe(section, names), names, base, len(to_send), total_mb,
            self.notify, self.tracker, before)
        self.tracker.dump(self.debug_path)
        if failed:
            raise SectionError(warn)
        warnings = [warn] if warn else []
        if error_hits(self.page) > before_errs:
            warnings.append("the page mentions an error after uploading - please check this checklist")

        caption_issues = {}
        wanted = [p for p in to_send if captions and captions.get(p)]
        if wanted:
            self.notify(f"  adding {len(wanted)} caption(s)...")
            ops = PlaywrightCaptionOps(self.page, section)
            for p in wanted:
                if not finished:
                    caption_issues[p] = "the upload wasn't confirmed, so the caption was not added"
                    continue
                self.tracker.note(f"starting caption for {os.path.basename(p)}")
                self.tracker.dump(self.debug_path)
                issue = add_caption(ops, os.path.basename(p), captions[p])
                self.tracker.note(f"caption for {os.path.basename(p)}: {issue or 'added'}")
                if issue:
                    caption_issues[p] = issue
                self.tracker.dump(self.debug_path)
        return "; ".join(warnings), skipped, caption_issues

    def close(self):
        try:
            self.tracker.dump(self.debug_path)
            if self._ctx:
                self._ctx.close()
        finally:
            if self._pw:
                self._pw.stop()


# --- the upload loop (driver-agnostic) -----------------------------------------------

def upload_groups(groups: List[Group], driver, emit: Callable[[dict], None],
                  wait_for_login: Callable[[], None], convert_dir: str, pause_sec: float = 0.5):
    """
    Upload every group, straight through with no prompts. Never raises: problems are
    reported through emit(). Events:
      {"type": "login_needed"}
      {"type": "group_start", "index", "total", "label", "checklist_id"}
      {"type": "photo", "pid", "name", "ok", "msg", "checklist_id", "kind"}
      {"type": "group_done", "index"}
      {"type": "note", "msg"}              (progress text, e.g. "still uploading...")
      {"type": "fatal", "msg"}            (everything not yet reported is NOT uploaded)
      {"type": "finished"}
    """
    def fail_rest(from_group: int, from_items: Optional[List[Item]], msg: str):
        for gi in range(from_group, len(groups)):
            for it in groups[gi].items:
                if gi == from_group and from_items is not None and it not in from_items:
                    continue
                emit({"type": "photo", "pid": it.pid, "name": it.name, "ok": False, "msg": msg,
                      "checklist_id": groups[gi].checklist_id, "kind": it.kind})

    if hasattr(driver, "notify"):
        driver.notify = lambda m: emit({"type": "note", "msg": m})
    try:
        driver.start()
    except Exception as e:
        emit({"type": "fatal", "msg": f"Couldn't start Google Chrome: {e}. "
                                      f"If Chrome isn't found, run: python3 -m playwright install chrome"})
        fail_rest(0, None, "not attempted")
        return

    try:
        try:
            logged_in = driver.is_logged_in()
        except BlockedError as e:
            emit({"type": "fatal", "msg": f"eBird blocked the automated browser ({e}). Nothing was uploaded."})
            fail_rest(0, None, "not attempted")
            return
        if not logged_in:
            emit({"type": "login_needed"})
            wait_for_login()
            try:
                logged_in = driver.is_logged_in()
            except BlockedError:
                logged_in = False
            if not logged_in:
                emit({"type": "fatal", "msg": "Still not logged in to eBird. Nothing was uploaded."})
                fail_rest(0, None, "not attempted")
                return

        for gi, g in enumerate(groups):
            emit({"type": "group_start", "index": gi, "total": len(groups),
                  "label": g.label, "checklist_id": g.checklist_id})
            try:
                driver.open_media_page(g.checklist_id)
            except BlockedError as e:
                emit({"type": "fatal", "msg": f"eBird's bot check blocked the browser at {g.checklist_id}. "
                                              f"Stopping; nothing further was uploaded."})
                fail_rest(gi, None, "not attempted (blocked)")
                return
            except Exception as e:
                for it in g.items:
                    emit({"type": "photo", "pid": it.pid, "name": it.name, "ok": False,
                          "msg": f"couldn't open the media page: {e}",
                          "checklist_id": g.checklist_id, "kind": it.kind})
                emit({"type": "group_done", "index": gi})
                continue

            for kind in ("habitat", "experience"):
                items = [i for i in g.items if i.kind == kind]
                if not items:
                    continue
                ready = []
                for it in items:
                    try:
                        path, _note = prepare_for_upload(it.path, convert_dir)
                        ready.append((it, path))
                    except Exception as e:
                        emit({"type": "photo", "pid": it.pid, "name": it.name, "ok": False,
                              "msg": f"couldn't prepare the file: {e}",
                              "checklist_id": g.checklist_id, "kind": kind})
                if not ready:
                    continue
                try:
                    captions = {p: it.caption for it, p in ready if it.caption}
                    pths = [p for _, p in ready]
                    res = driver.add_photos(kind, pths, captions=captions) if captions else driver.add_photos(kind, pths)
                    if isinstance(res, tuple):
                        warn = res[0]
                        skipped = res[1] if len(res) > 1 else set()
                        cap_issues = res[2] if len(res) > 2 else {}
                    else:
                        warn, skipped, cap_issues = res, set(), {}
                    for it, p in ready:
                        if p in skipped:
                            emit({"type": "photo", "pid": it.pid, "name": it.name, "ok": True, "skipped": True,
                                  "msg": "already on this checklist (same file name) - not uploaded again",
                                  "checklist_id": g.checklist_id, "kind": kind})
                        else:
                            msg = "; ".join(x for x in (warn, f"uploaded, but the caption was not added ({cap_issues[p]}) - "
                                                               f"please add it on eBird" if p in cap_issues else "") if x)
                            emit({"type": "photo", "pid": it.pid, "name": it.name, "ok": True, "msg": msg,
                                  "checklist_id": g.checklist_id, "kind": kind})
                except Exception as e:
                    for it, _ in ready:
                        emit({"type": "photo", "pid": it.pid, "name": it.name, "ok": False, "msg": str(e),
                              "checklist_id": g.checklist_id, "kind": kind})
            emit({"type": "group_done", "index": gi})
            if gi < len(groups) - 1 and pause_sec:
                time.sleep(pause_sec)
        emit({"type": "finished"})
    finally:
        try:
            driver.close()
        except Exception:
            pass
