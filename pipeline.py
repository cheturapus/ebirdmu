"""
Analysis pipeline and application state (no HTTP in here).

Flow: read photos -> check eBird login -> load checklists -> look up durations
(eBird API) -> match -> prepare review. Afterwards the user reviews, and the
upload job sends the chosen photos to eBird.
"""

import bisect
import hashlib
import json
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional

import fetcher
from fetcher import AuthError, load_api_key, covering_from, fetch_checklist_api
from matcher import match_photo, distance_m
from parsers import parse_api_checklist, ChecklistSummary, ChecklistDetail
from photos import PhotoInfo, read_photo, scan_folder
import ebird_media

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DECISIONS_FILE = os.path.join(APP_DIR, "decisions.json")
UPLOAD_LOG_FILE = os.path.join(APP_DIR, "upload_log.json")
SETTINGS_FILE = os.path.join(APP_DIR, "app_settings.json")
PROFILE_DIR = os.path.join(APP_DIR, "browser_profile")
CONVERTED_DIR = os.path.join(APP_DIR, "converted_for_upload")

KINDS = ("habitat", "experience")
MAX_CAPTION = 300          # eBird's limit; anything longer causes errors downstream


def utf16_len(s: str) -> int:
    """Length the way a web page counts it (an emoji can be 2). The stricter of the usual ways to count."""
    return len(s.encode("utf-16-le")) // 2


def clean_caption(text) -> str:
    """Single-line, trimmed, within eBird's 300-character limit - or ValueError."""
    if text is None:
        return ""
    if not isinstance(text, str):
        raise ValueError("caption must be text")
    t = re.sub(r"\s*[\r\n\t]+\s*", " ", text)
    t = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", t).strip()
    if utf16_len(t) > MAX_CAPTION:
        raise ValueError(f"The caption is {utf16_len(t)} characters; eBird allows at most {MAX_CAPTION}.")
    return t

# How the checklist list is read: through the app's logged-in Chrome window (no cookie).
LIST_BROWSER_FACTORY = lambda: ebird_media.PlaywrightListBrowser(PROFILE_DIR)
_UNSET = object()


class AppError(Exception):
    def __init__(self, msg, kind="other"):
        super().__init__(msg)
        self.kind = kind


# --- tiny JSON persistence ------------------------------------------------------

_file_lock = threading.Lock()


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, obj):
    with _file_lock:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=1)
        os.replace(tmp, path)


# --- records ----------------------------------------------------------------------

@dataclass
class PhotoRec:
    id: int
    info: PhotoInfo
    status: str                       # auto | flagged | unreadable | error | pending
    key: str = ""                     # path|size  (identifies the file for saved decisions / upload log)
    rule: str = ""
    criteria: List[str] = field(default_factory=list)
    auto_id: Optional[str] = None
    option_ids: List[str] = field(default_factory=list)   # [candidate, next, ...ties]
    nearby_ids: List[str] = field(default_factory=list)   # other nearby lists, for manual override
    choice: Optional[str] = None      # checklist id | "skip" | None (= not decided yet)
    kind: str = "habitat"
    caption: str = ""                 # optional; typed in the review window, added to the photo on eBird after upload
    prev_choice: Optional[str] = None # the list chosen before "remove from upload", so adding back restores it
    already: Optional[dict] = None    # set if this file was uploaded in an earlier session
    error: str = ""
    result: Optional[dict] = None     # upload outcome {"ok": bool, "msg": str}

    @property
    def readable(self) -> bool:
        return self.status in ("auto", "flagged")

    def default_choice(self) -> Optional[str]:
        if self.already:
            return "skip"
        return self.auto_id if self.status == "auto" else None

    def remove_from_upload(self):
        if self.choice not in (None, "skip"):
            self.prev_choice = self.choice
        self.choice = "skip"

    def add_back(self):
        """Undo 'remove from upload': the earlier choice if there was one, else the automatic match / unreviewed."""
        valid = set(self.option_ids) | set(self.nearby_ids)
        if self.prev_choice and self.prev_choice in valid:
            self.choice = self.prev_choice
        else:
            self.choice = self.auto_id if self.status == "auto" else None


STEP_DEFS = [
    ("read", "Reading photos"),
    ("login", "Checking your eBird login"),
    ("lists", "Loading your checklists"),
    ("details", "Looking up checklist durations (eBird API)"),
    ("match", "Matching photos to checklists"),
    ("prep", "Preparing the review"),
]


class AppState:
    def __init__(self):
        self.lock = threading.RLock()
        self.login_event = threading.Event()
        self.reset()

    def reset(self):
        with self.lock:
            self.phase = "setup"          # setup | analyzing | failed | ready | uploading | done
            self.steps = [{"key": k, "label": l, "status": "pending", "detail": ""} for k, l in STEP_DEFS]
            self.error = ""
            self.error_kind = ""
            self.folder = ""
            self.photos: List[PhotoRec] = []
            self.checklists: List[ChecklistSummary] = []
            self.by_id: Dict[str, ChecklistSummary] = {}
            self.details: Dict[str, ChecklistDetail] = {}
            self.timeless = []
            self.api_key = ""
            self.restored = 0
            self.upload = self._blank_upload()
            self.notice = ""               # e.g. "eBird asked us to slow down; waiting 10s..."
            self.login_needed = False      # analysis is waiting for you to log in in the Chrome window
            self.cancelled = False
            self.login_event.clear()

    @staticmethod
    def _blank_upload():
        return {"total": 0, "done": 0, "failed": 0, "groups_total": 0, "group_index": 0,
                "current": "", "log": [], "need_login": False, "fatal": "", "finished": False}

    def set_step(self, key, status=None, detail=None):
        with self.lock:
            for s in self.steps:
                if s["key"] == key:
                    if status is not None:
                        s["status"] = status
                    if detail is not None:
                        s["detail"] = detail


# --- details (eBird API) ------------------------------------------------------------

def get_detail(state: AppState, summary: ChecklistSummary) -> ChecklistDetail:
    cid = summary.checklist_id
    with state.lock:
        cached = state.details.get(cid)
    if cached is not None:
        return cached
    data = fetch_checklist_api(state.api_key, cid)
    d = parse_api_checklist(data, cid, summary.start_dt)
    with state.lock:
        state.details[cid] = d
    return d


def prefetch_details(state: AppState, summaries, step_key: Optional[str] = None, workers: int = 2):
    todo = {}
    for s in summaries:
        if s is not None and s.checklist_id not in state.details:
            todo[s.checklist_id] = s
    items = list(todo.values())
    if not items:
        return
    auth_err = None

    def work(s):
        try:
            get_detail(state, s)
            return None
        except AuthError as e:
            return e
        except Exception:
            return None      # will be retried (and reported) if this checklist is actually needed

    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = [ex.submit(work, s) for s in items]
        for f in as_completed(futures):
            done += 1
            r = f.result()
            if isinstance(r, AuthError) and auth_err is None:
                auth_err = r
            if step_key:
                state.set_step(step_key, detail=f"{done} of {len(items)} checklists")
    if auth_err:
        raise AppError(str(auth_err), kind="api")


# --- analysis -----------------------------------------------------------------------------

def _neighbours(checklists: List[ChecklistSummary], starts, taken: datetime):
    idx = bisect.bisect_right(starts, taken)
    cand = checklists[idx - 1] if idx > 0 else None
    nxt = checklists[idx] if idx < len(checklists) else None
    return idx, cand, nxt


def _set_notice(state: AppState, msg: str):
    with state.lock:
        state.notice = msg


def run_analysis(state: AppState, folder: str, recursive: bool):
    fetcher.RATE_HOOK = lambda msg: _set_notice(state, msg)
    try:
        _analyze(state, folder, recursive)
        with state.lock:
            state.phase = "ready"
    except AppError as e:
        _fail(state, str(e), e.kind)
    except AuthError as e:
        _fail(state, str(e), "cookie")
    except Exception as e:
        _fail(state, f"Unexpected problem: {e}", "other")
    finally:
        fetcher.RATE_HOOK = None
        _set_notice(state, "")


def _fail(state: AppState, msg: str, kind: str):
    with state.lock:
        state.error, state.error_kind = msg, kind
        for s in state.steps:
            if s["status"] == "running":
                s["status"] = "error"
        state.phase = "failed"


def _analyze(state: AppState, folder: str, recursive: bool):
    # ---- 1. photos --------------------------------------------------------------
    state.set_step("read", "running", "looking for photos...")
    paths = scan_folder(folder, recursive=recursive)
    if not paths:
        state.set_step("read", "error", "no photos found")
        raise AppError("No .jpg / .jpeg / .heic / .heif photos were found in that folder.", kind="folder")
    infos = []
    for n, p in enumerate(paths, 1):
        infos.append(read_photo(p))
        if n % 5 == 0 or n == len(paths):
            state.set_step("read", detail=f"{n} of {len(paths)}")
    infos.sort(key=lambda i: (i.taken or datetime.max, i.name))
    readable = [i for i in infos if not i.problem]
    with_gps = sum(1 for i in readable if i.gps)

    photos = []
    for k, info in enumerate(infos):
        try:
            key = f"{os.path.abspath(info.path)}|{os.path.getsize(info.path)}"
        except OSError:
            key = os.path.abspath(info.path)
        photos.append(PhotoRec(id=k, info=info, key=key,
                               status="unreadable" if info.problem else "pending"))
    with state.lock:
        state.photos = photos
        state.folder = folder
    state.set_step("read", "done",
                   f"{len(paths)} photos: {len(readable)} readable ({with_gps} with GPS), "
                   f"{len(infos) - len(readable)} unreadable")
    if not readable:
        for s in ("login", "lists", "details", "match", "prep"):
            state.set_step(s, "done", "skipped (no readable photos)")
        return

    # ---- 2. API key, then your eBird login through the Chrome window --------------------
    try:
        api_key = load_api_key()
    except (FileNotFoundError, ValueError) as e:
        raise AppError(str(e), kind="api")
    state.api_key = api_key

    state.set_step("login", "running", "opening Chrome...")
    earliest = min(i.taken for i in readable)
    first_photo_day = earliest.replace(hour=0, minute=0, second=0, microsecond=0)
    browser = LIST_BROWSER_FACTORY()
    try:
        try:
            browser.start()
        except Exception as e:
            state.set_step("login", "error", "couldn't start Chrome")
            raise AppError(f"Couldn't start Google Chrome: {e}. If another Chrome window from this app is still "
                           f"open, close it and try again. If Chrome isn't found, run: "
                           f"python3 -m playwright install chrome", kind="other")
        try:
            logged_in = browser.is_logged_in()
        except ebird_media.BlockedError:
            state.set_step("login", "error", "blocked by eBird's bot check")
            raise AppError("eBird's bot check blocked the Chrome window. Try again in a moment.", kind="other")
        if not logged_in:
            _wait_for_login(state)
            try:
                logged_in = browser.is_logged_in()
            except ebird_media.BlockedError:
                logged_in = False
            if not logged_in:
                state.set_step("login", "error", "not logged in")
                raise AppError("Still not logged in to eBird. Press Start again and log in in the Chrome window.",
                               kind="login")
        state.set_step("login", "done", "logged in")

        # ---- 3. checklists --------------------------------------------------------------
        state.set_step("lists", "running", "loading...")
        try:
            checklists, timeless = covering_from(
                browser.get_html, first_photo_day, log=lambda m: state.set_step("lists", detail=m.strip()))
        except (AuthError, PermissionError) as e:
            state.set_step("lists", "error", "not logged in")
            raise AppError(f"eBird didn't accept the login: {e}", kind="login")
        except ebird_media.BlockedError:
            state.set_step("lists", "error", "blocked by eBird's bot check")
            raise AppError("eBird's bot check blocked the Chrome window. Try again in a moment.", kind="other")
        except Exception as e:
            state.set_step("lists", "error", "failed")
            raise AppError(f"Loading your checklists failed: {e}", kind="other")
    finally:
        try:
            browser.close()
        except Exception:
            pass
    starts = [c.start_dt for c in checklists]
    with state.lock:
        state.checklists = checklists
        state.by_id = {c.checklist_id: c for c in checklists}
        state.timeless = timeless
    state.set_step("lists", "done", f"{len(checklists)} checklists loaded"
                   + (f" ({len(timeless)} without a start time ignored)" if timeless else ""))

    # ---- 4. durations via the API (parallel) ----------------------------------------
    state.set_step("details", "running", "starting...")
    cands, nexts = {}, {}
    for r in photos:
        if r.status == "pending":
            _, cand, nxt = _neighbours(checklists, starts, r.info.taken)
            if cand:
                cands[cand.checklist_id] = (cand, nxt)
    prefetch_details(state, [c for c, _ in cands.values()], "details")
    # the matcher also needs the NEXT checklist when the candidate is incidental
    prefetch_details(state, [n for c, n in cands.values()
                             if n and c.checklist_id in state.details and state.details[c.checklist_id].is_incidental],
                     "details")
    state.set_step("details", "done", f"{len(state.details)} checklists looked up")

    # ---- 5. matching -------------------------------------------------------------------------
    state.set_step("match", "running", "0 of %d" % len(readable))
    decisions = load_json(DECISIONS_FILE, {})
    upload_log = load_json(UPLOAD_LOG_FILE, {})
    restored = 0
    done = 0
    for r in photos:
        if r.status != "pending":
            continue
        info = r.info
        try:
            res = match_photo(info.taken, checklists, lambda s: get_detail(state, s), info.gps, info.accuracy_m)
        except AuthError as e:
            raise AppError(str(e), kind="api")
        except Exception as e:
            r.status, r.error = "error", str(e)
            done += 1
            continue

        idx, cand, nxt = _neighbours(checklists, starts, info.taken)
        if res.status == "auto":
            r.status, r.auto_id, r.rule = "auto", res.matched_checklist_id, res.rule
            r.criteria = [res.rule]
            ties = [c for c in checklists if cand and c.start_dt == cand.start_dt and c.checklist_id != cand.checklist_id]
            r.option_ids = [c.checklist_id for c in (cand, nxt) if c] + [t.checklist_id for t in ties]
            if r.auto_id not in r.option_ids:
                r.option_ids.insert(0, r.auto_id)
        else:
            r.status = "flagged"
            r.criteria = [c for c in (res.note or "").split("; ") if c]
            r.option_ids = [c.checklist_id for c in (res.default_checklist, *res.alternative_checklists) if c]
        lo = max(0, idx - 4)
        hi = min(len(checklists), idx + 3)
        r.nearby_ids = [c.checklist_id for c in checklists[lo:hi] if c.checklist_id not in r.option_ids]

        # starting choice, then saved decisions from an earlier session, then "uploaded before"
        r.choice = r.default_choice() if not r.already else "skip"
        d = decisions.get(r.key)
        if d:
            valid = set(r.option_ids) | set(r.nearby_ids)
            if d.get("choice") in valid or d.get("choice") == "skip" or d.get("choice") is None:
                r.choice = d.get("choice")
            if d.get("kind") in KINDS:
                r.kind = d["kind"]
            cap = d.get("caption")
            if isinstance(cap, str) and utf16_len(cap) <= MAX_CAPTION:
                r.caption = cap
            restored += 1
        if r.key in upload_log:
            r.already = upload_log[r.key]
            if not d or d.get("choice") is None:
                r.choice = "skip"
        done += 1
        if done % 5 == 0 or done == len(readable):
            state.set_step("match", detail=f"{done} of {len(readable)}")
    state.restored = restored
    n_auto = sum(1 for r in photos if r.status == "auto")
    n_flag = sum(1 for r in photos if r.status == "flagged")
    state.set_step("match", "done", f"{n_auto} auto-matched, {n_flag} flagged")

    # ---- 6. details for every option of flagged photos, so the review shows protocols -----
    state.set_step("prep", "running", "looking up the lists you'll choose between...")
    need = []
    for r in photos:
        if r.status == "flagged":
            need += [state.by_id[c] for c in r.option_ids if c in state.by_id]
    prefetch_details(state, need, "prep")
    state.set_step("prep", "done", "ready")


def _wait_for_login(state: AppState):
    """Pause the analysis until the user says they've logged in (or cancels)."""
    with state.lock:
        state.login_needed = True
        state.login_event.clear()
    state.set_step("login", "running", "log in to eBird in the Chrome window that opened, then press Continue")
    state.login_event.wait(timeout=1800)
    with state.lock:
        state.login_needed = False
        cancelled = state.cancelled
    if cancelled:
        state.set_step("login", "error", "cancelled")
        raise AppError("Cancelled.", kind="other")
    state.set_step("login", "running", "checking...")


def start_analysis(state: AppState, folder: str, recursive: bool):
    with state.lock:
        if state.phase in ("analyzing", "uploading"):
            raise AppError("Already working - wait for the current step to finish.")
        state.reset()
        state.phase = "analyzing"
        state.folder = folder
    t = threading.Thread(target=run_analysis, args=(state, folder, recursive), daemon=True)
    t.start()
    return t


# --- views for the UI -----------------------------------------------------------------------------

_COORD_TAIL = re.compile(r"\s*\(\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*\)\s*$")


def place_name(location: str) -> str:
    return _COORD_TAIL.sub("", location or "").strip()


def fmt_span(seconds: float) -> str:
    s = int(round(abs(seconds)))
    if s < 90:
        return f"{s} s"
    m = round(s / 60)
    if m < 120:
        return f"{m} min"
    return f"{m // 60} h {m % 60} min"


def option_view(state: AppState, rec: PhotoRec, cid: str, with_detail: bool = True) -> dict:
    c = state.by_id.get(cid)
    if c is None:
        return {"id": cid, "name": cid, "time": "", "date": "", "protocol": "", "rel": "", "dist_m": None}
    d = state.details.get(cid)
    taken = rec.info.taken
    v = {
        "id": cid,
        "name": place_name(c.location),
        "date": c.start_dt.strftime("%a %d %b %Y"),
        "time": c.start_dt.strftime("%H:%M"),
        "start": c.start_dt.strftime("%Y-%m-%d %H:%M"),
        "protocol": "", "end": None, "rel": "", "dist_m": None,
        "url": f"https://ebird.org/checklist/{cid}",
    }
    if d is not None:
        pname = d.protocol.split(" (")[0] if d.protocol else ""
        if d.duration_minutes is not None:
            v["protocol"] = f"{pname}, {d.duration_minutes} min"
            v["end"] = (c.start_dt + timedelta(minutes=d.duration_minutes)).strftime("%H:%M")
        else:
            v["protocol"] = pname or "Incidental"
    elif with_detail:
        v["protocol"] = "(protocol not loaded)"
    if taken:
        delta = (taken - c.start_dt).total_seconds()
        if abs(delta) < 1:
            rel = "checklist started at the same moment the photo was taken"
        elif delta > 0:
            rel = f"checklist started {fmt_span(delta)} before the photo was taken"
        else:
            rel = f"checklist started {fmt_span(delta)} after the photo was taken"
        if d is not None and d.duration_minutes is not None:
            end_dt = c.start_dt + timedelta(minutes=d.duration_minutes)
            if taken > end_dt:
                rel += f"; ended {fmt_span((taken - end_dt).total_seconds())} before the photo was taken"
            elif taken >= c.start_dt:
                rel += "; the photo was taken during the checklist"
        v["rel"] = rel
    if rec.info.gps and c.lat is not None:
        v["dist_m"] = round(distance_m(rec.info.gps[0], rec.info.gps[1], c.lat, c.lon))
    return v


def photo_view(state: AppState, rec: PhotoRec, full: bool = False) -> dict:
    info = rec.info
    chosen = None
    if rec.choice and rec.choice != "skip":
        cv = option_view(state, rec, rec.choice, with_detail=False)
        chosen = {"id": cv["id"], "name": cv["name"], "time": cv["time"], "date": cv["date"], "start": cv["start"]}
    v = {
        "id": rec.id, "name": info.name, "status": rec.status,
        "ver": hashlib.sha1(rec.key.encode("utf-8", "replace")).hexdigest()[:10],
        "taken": info.taken.strftime("%Y-%m-%d %H:%M:%S") if info.taken else "",
        "choice": rec.choice, "kind": rec.kind, "caption": rec.caption, "auto_id": rec.auto_id,
        "chosen": chosen, "already": bool(rec.already),
        "problem": info.problem or rec.error,
        "gps": (f"{info.gps[0]:.5f}, {info.gps[1]:.5f}" if info.gps else ""),
        "accuracy": info.accuracy_m,
        "result": rec.result,
    }
    if full:
        v["criteria"] = rec.criteria
        v["options"] = [option_view(state, rec, c) for c in rec.option_ids]
        v["nearby"] = [option_view(state, rec, c, with_detail=False) for c in rec.nearby_ids]
        if rec.already:
            v["already_info"] = rec.already
    return v


def ensure_details(state: AppState, rec: PhotoRec):
    """Make sure protocol details exist for this photo's options (used when the review opens it)."""
    for cid in rec.option_ids:
        c = state.by_id.get(cid)
        if c is not None and cid not in state.details:
            try:
                get_detail(state, c)
            except Exception:
                pass


# --- decisions ------------------------------------------------------------------------------------------

def _save_decision(decisions: dict, rec: PhotoRec):
    if rec.choice != rec.default_choice() or rec.kind != "habitat" or rec.caption:
        decisions[rec.key] = {"choice": rec.choice, "kind": rec.kind, "caption": rec.caption}
    else:
        decisions.pop(rec.key, None)


def decide(state: AppState, pid: int, choice=_UNSET, kind: Optional[str] = None, caption=_UNSET):
    with state.lock:
        if not (0 <= pid < len(state.photos)):
            raise ValueError("no such photo")
        rec = state.photos[pid]
        if not rec.readable:
            raise ValueError("this photo can't be uploaded (unreadable)")
        if choice is not _UNSET:
            valid = set(rec.option_ids) | set(rec.nearby_ids)
            if choice == "skip":
                rec.remove_from_upload()
            elif choice == "restore":
                rec.add_back()
            elif choice is None or choice in valid:
                rec.choice = choice
            else:
                raise ValueError("that checklist isn't one of this photo's options")
        if kind is not None:
            if kind not in KINDS:
                raise ValueError("kind must be 'habitat' or 'experience'")
            rec.kind = kind
        if caption is not _UNSET:
            rec.caption = clean_caption(caption)          # raises ValueError if over 300 characters
        decisions = load_json(DECISIONS_FILE, {})
        _save_decision(decisions, rec)
        save_json(DECISIONS_FILE, decisions)
        return rec


def decide_many(state: AppState, ids, kind: Optional[str] = None, skip: Optional[bool] = None):
    """
    Apply one change to many photos at once (used by multi-select in the gallery).
      kind="experience" | "habitat"   set the upload type
      skip=True                       remove from upload
      skip=False                      add back (auto-matched -> its match; flagged -> unreviewed)
    Unreadable photos and unknown ids are ignored. Returns the photos that were considered.
    """
    if kind is not None and kind not in KINDS:
        raise ValueError("kind must be 'habitat' or 'experience'")
    with state.lock:
        decisions = load_json(DECISIONS_FILE, {})
        touched = []
        for pid in ids:
            if not isinstance(pid, int) or not (0 <= pid < len(state.photos)):
                continue
            rec = state.photos[pid]
            if not rec.readable:
                continue
            if kind is not None:
                rec.kind = kind
            if skip is True:
                rec.remove_from_upload()
            elif skip is False and rec.choice == "skip":
                rec.add_back()
            _save_decision(decisions, rec)
            touched.append(rec)
        save_json(DECISIONS_FILE, decisions)
        return touched


# --- summary + upload -----------------------------------------------------------------------------------

def will_upload(rec: PhotoRec) -> bool:
    return rec.readable and rec.choice not in (None, "skip")


def build_summary(state: AppState) -> dict:
    with state.lock:
        photos = state.photos
        groups: Dict[str, dict] = {}
        for r in photos:
            if will_upload(r):
                g = groups.setdefault(r.choice, {"id": r.choice, "habitat": 0, "experience": 0})
                g[r.kind] += 1
        glist = []
        for cid, g in groups.items():
            c = state.by_id.get(cid)
            g["label"] = (f"{c.start_dt:%a %d %b %Y %H:%M}  {place_name(c.location)}" if c else cid)
            g["_t"] = c.start_dt if c else datetime.min
            glist.append(g)
        glist.sort(key=lambda g: g["_t"])
        for g in glist:
            g.pop("_t")
        return {
            "total": len(photos),
            "to_upload": sum(1 for r in photos if will_upload(r)),
            "habitat": sum(1 for r in photos if will_upload(r) and r.kind == "habitat"),
            "experience": sum(1 for r in photos if will_upload(r) and r.kind == "experience"),
            "checklists": len(glist),
            "captions": sum(1 for r in photos if will_upload(r) and r.caption),
            "cancelled": sum(1 for r in photos if r.readable and r.choice == "skip" and not r.already),
            "already": sum(1 for r in photos if r.readable and r.choice == "skip" and r.already),
            "unreviewed": sum(1 for r in photos if r.status == "flagged" and r.choice is None),
            "unreadable": sum(1 for r in photos if r.status in ("unreadable", "error")),
            "overrides": sum(1 for r in photos if r.status == "auto" and r.choice not in (None, "skip", r.auto_id)),
            "groups": glist,
        }


def build_groups(state: AppState) -> List[ebird_media.Group]:
    with state.lock:
        by_cid: Dict[str, ebird_media.Group] = {}
        for r in state.photos:
            if will_upload(r):
                c = state.by_id.get(r.choice)
                label = f"{c.start_dt:%d %b %H:%M} {place_name(c.location)}" if c else r.choice
                g = by_cid.setdefault(r.choice, ebird_media.Group(r.choice, label, []))
                g.items.append(ebird_media.Item(r.id, r.info.path, r.info.name, r.kind, r.caption))
        groups = list(by_cid.values())
        groups.sort(key=lambda g: (state.by_id[g.checklist_id].start_dt if g.checklist_id in state.by_id else datetime.min))
        return groups


def _log(state: AppState, line: str):
    with state.lock:
        state.upload["log"].append(line)
        if len(state.upload["log"]) > 400:
            del state.upload["log"][:100]


def handle_upload_event(state: AppState, ev: dict):
    t = ev.get("type")
    with state.lock:
        up = state.upload
        if t == "login_needed":
            up["need_login"] = True
            up["log"].append("Not logged in to eBird in the automated Chrome window - log in there, then press Continue.")
        elif t == "note":
            up["log"].append(ev["msg"])
        elif t == "group_start":
            up["group_index"] = ev["index"] + 1
            up["current"] = ev["label"]
            up["log"].append(f"Checklist {ev['index'] + 1} of {ev['total']}: {ev['label']}")
        elif t == "photo":
            rec = state.photos[ev["pid"]]
            rec.result = {"ok": ev["ok"], "msg": ev.get("msg", ""), "checklist": ev.get("checklist_id"),
                          "skipped": bool(ev.get("skipped"))}
            if ev["ok"] and ev.get("skipped"):
                up["done"] += 1
                up["log"].append(f"  skipped {ev['name']}: already on the checklist")
            elif ev["ok"]:
                up["done"] += 1
                note = f"  (note: {ev['msg']})" if ev.get("msg") else ""
                up["log"].append(f"  uploaded {ev['name']} -> {ev['kind']}{note}")
                log = load_json(UPLOAD_LOG_FILE, {})
                log[rec.key] = {"checklist": ev["checklist_id"], "kind": ev["kind"],
                                "when": datetime.now().strftime("%Y-%m-%d %H:%M")}
                save_json(UPLOAD_LOG_FILE, log)
                decisions = load_json(DECISIONS_FILE, {})
                if decisions.pop(rec.key, None) is not None:
                    save_json(DECISIONS_FILE, decisions)
            else:
                up["failed"] += 1
                up["log"].append(f"  FAILED {ev['name']}: {ev.get('msg', '')}")
        elif t == "fatal":
            up["fatal"] = ev["msg"]
            up["log"].append("STOPPED: " + ev["msg"])
        elif t == "finished":
            up["log"].append("Finished.")


def start_upload(state: AppState, driver_factory: Optional[Callable] = None, pause_sec: float = 0.5):
    with state.lock:
        if state.phase != "ready":
            raise AppError("Nothing to upload right now.")
        groups = build_groups(state)
        if not groups:
            raise AppError("No photos are selected for upload.")
        state.upload = state._blank_upload()
        state.upload["total"] = sum(len(g.items) for g in groups)
        state.upload["groups_total"] = len(groups)
        state.phase = "uploading"
        state.login_event.clear()
        for r in state.photos:
            r.result = None
    factory = driver_factory or (lambda: ebird_media.PlaywrightDriver(PROFILE_DIR))

    def job():
        try:
            ebird_media.upload_groups(
                groups, factory(), lambda ev: handle_upload_event(state, ev),
                wait_for_login=lambda: state.login_event.wait(timeout=1800),
                convert_dir=CONVERTED_DIR, pause_sec=pause_sec)
        except Exception as e:      # last-resort guard: never leave the UI hanging
            handle_upload_event(state, {"type": "fatal", "msg": f"Unexpected problem: {e}"})
        finally:
            with state.lock:
                state.upload["finished"] = True
                state.upload["need_login"] = False
                # anything with no result yet was not uploaded
                for g in groups:
                    for it in g.items:
                        r = state.photos[it.pid]
                        if r.result is None:
                            r.result = {"ok": False, "msg": "not attempted"}
                            state.upload["failed"] += 1
                state.phase = "done"

    t = threading.Thread(target=job, daemon=True)
    t.start()
    return t
