"""
eBird Media Uploader - local app.

Run:   python3 app.py
It opens a page in your web browser (http://127.0.0.1:8765). Everything runs on
your own computer; the page is only reachable from your computer.

Options:  --port 8765   --no-browser
"""

import sys

# Friendly check first: say exactly what to install if the Python in use is missing a package
# (e.g. a brand-new virtual environment, which starts out empty).
_NEEDED = (("requests", "requests"), ("bs4", "beautifulsoup4"), ("PIL", "pillow"),
           ("pillow_heif", "pillow-heif"), ("playwright", "playwright"))
_missing = []
for _mod, _pip in _NEEDED:
    try:
        __import__(_mod)
    except ImportError:
        _missing.append(_pip)
if _missing:
    print("\nSome Python packages this app needs are not installed in the Python you're using:")
    print("    " + ", ".join(_missing))
    print("\nInstall everything in one go with:\n")
    print("    python3 -m pip install -r requirements.txt\n")
    print("(Run that in this same Terminal window, in the app's folder, then start the app again.)")
    sys.exit(1)

import argparse
import io
import json
import os
import secrets
import subprocess
import sys
import threading
import webbrowser
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from PIL import Image, ImageOps

import fetcher
import pipeline
from pipeline import AppState, AppError, _UNSET

APP_DIR = os.path.dirname(os.path.abspath(__file__))
UI_FILE = os.path.join(APP_DIR, "ui.html")

STATE = AppState()
TOKEN = secrets.token_urlsafe(18)
_SERVER = {"httpd": None}


# --- images ----------------------------------------------------------------------------------

_img_cache: "OrderedDict[tuple, bytes]" = OrderedDict()
_img_lock = threading.Lock()


def render_jpeg(path: str, max_side: int, quality: int) -> bytes:
    try:
        st = os.stat(path)
        key = (path, max_side, st.st_mtime_ns, st.st_size)      # changes if the file is edited
    except OSError:
        key = (path, max_side)
    with _img_lock:
        if key in _img_cache:
            _img_cache.move_to_end(key)
            return _img_cache[key]
    with Image.open(path) as im:
        try:
            im.draft("RGB", (max_side * 2, max_side * 2))   # fast decode for big JPEGs
        except Exception:
            pass
        im = ImageOps.exif_transpose(im)
        im.thumbnail((max_side, max_side))
        buf = io.BytesIO()
        im.convert("RGB").save(buf, "JPEG", quality=quality)
        data = buf.getvalue()
    with _img_lock:
        _img_cache[key] = data
        limit = 1500 if max_side <= 400 else 40
        same = [k for k in _img_cache if (k[1] <= 400) == (max_side <= 400)]
        while len(same) > limit:
            _img_cache.pop(same.pop(0), None)
    return data


# --- settings / helpers ---------------------------------------------------------------------------

def clean_path(s: str) -> str:
    s = (s or "").strip().strip('"').strip("'").replace("\\ ", " ")
    return os.path.expanduser(s)


def choose_folder_dialog():
    """macOS folder picker. Returns a path, or None if cancelled / unavailable."""
    if sys.platform != "darwin":
        return None
    try:
        out = subprocess.run(
            ["osascript", "-e", 'POSIX path of (choose folder with prompt "Choose the folder of photos")'],
            capture_output=True, text=True, timeout=900)
        if out.returncode == 0:
            return out.stdout.strip()
    except Exception:
        pass
    return None


def config_payload():
    settings = pipeline.load_json(pipeline.SETTINGS_FILE, {})
    return {
        "has_api_key": fetcher.have_saved(fetcher.API_KEY_FILE),
        "folder": settings.get("folder", ""),
        "recursive": bool(settings.get("recursive", False)),
        "can_browse": sys.platform == "darwin",
    }


def state_payload():
    with STATE.lock:
        photos = STATE.photos
        counts = {
            "total": len(photos),
            "auto": sum(1 for p in photos if p.status == "auto"),
            "flagged": sum(1 for p in photos if p.status == "flagged"),
            "unreadable": sum(1 for p in photos if p.status in ("unreadable", "error")),
        }
        return {
            "phase": STATE.phase, "steps": STATE.steps, "error": STATE.error,
            "error_kind": STATE.error_kind, "folder": STATE.folder, "counts": counts,
            "restored": STATE.restored, "login_needed": STATE.login_needed, "notice": STATE.notice,
            "timeless": [{"id": t.checklist_id, "date": t.date_str, "location": pipeline.place_name(t.location)}
                         for t in STATE.timeless],
            "upload": dict(STATE.upload, log=list(STATE.upload["log"][-60:])),
        }


# --- HTTP ------------------------------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "EbirdPhotoApp/1.0"

    def log_message(self, fmt, *args):      # keep the terminal quiet
        pass

    # -- plumbing
    def _send(self, status, body: bytes, ctype: str, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, status=200):
        self._send(status, json.dumps(obj).encode("utf-8"), "application/json",
                   {"Cache-Control": "no-store"})

    def _fail(self, status, msg):
        self._json({"error": msg}, status)

    def _allowed(self, query) -> bool:
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if host not in ("127.0.0.1", "localhost"):
            return False
        return self.headers.get("X-Token") == TOKEN or (query.get("t") or [None])[0] == TOKEN

    # -- GET
    def do_GET(self):
        u = urlparse(self.path)
        query = parse_qs(u.query)
        path = u.path
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if host not in ("127.0.0.1", "localhost"):
            return self._fail(403, "forbidden")

        if path in ("/", "/index.html"):
            try:
                with open(UI_FILE, "r", encoding="utf-8") as f:
                    html = f.read().replace("__TOKEN__", TOKEN)
            except OSError:
                return self._fail(500, "ui.html is missing")
            return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8",
                              {"Cache-Control": "no-store"})

        if not self._allowed(query):
            return self._fail(403, "forbidden")

        try:
            if path == "/api/config":
                return self._json(config_payload())
            if path == "/api/state":
                return self._json(state_payload())
            if path == "/api/photos":
                with STATE.lock:
                    return self._json([pipeline.photo_view(STATE, r) for r in STATE.photos])
            if path.startswith("/api/photo/"):
                pid = int(path.rsplit("/", 1)[1])
                with STATE.lock:
                    rec = STATE.photos[pid]
                pipeline.ensure_details(STATE, rec)
                with STATE.lock:
                    return self._json(pipeline.photo_view(STATE, rec, full=True))
            if path == "/api/summary":
                return self._json(pipeline.build_summary(STATE))
            if path.startswith("/thumb/") or path.startswith("/image/"):
                pid = int(path.rsplit("/", 1)[1])
                with STATE.lock:
                    rec = STATE.photos[pid]
                if rec.info.problem:
                    return self._fail(404, "unreadable photo")
                big = path.startswith("/image/")
                data = render_jpeg(rec.info.path, 1400 if big else 360, 85 if big else 78)
                return self._send(200, data, "image/jpeg", {"Cache-Control": "max-age=3600"})
        except (ValueError, IndexError):
            return self._fail(404, "not found")
        except Exception as e:
            return self._fail(500, f"{type(e).__name__}: {e}")
        return self._fail(404, "not found")

    # -- POST
    def do_POST(self):
        u = urlparse(self.path)
        query = parse_qs(u.query)
        if not self._allowed(query):
            return self._fail(403, "forbidden")
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}") if length else {}
        except ValueError:
            return self._fail(400, "bad request")
        path = u.path

        try:
            if path == "/api/choose_folder":
                p = choose_folder_dialog()
                return self._json({"path": p})

            if path == "/api/start":
                folder = clean_path(body.get("folder", ""))
                if not os.path.isdir(folder):
                    return self._fail(400, f"That isn't a folder: {folder or '(empty)'}")
                if body.get("api_key"):
                    fetcher.save_api_key(body["api_key"])
                pipeline.save_json(pipeline.SETTINGS_FILE,
                                   {"folder": folder, "recursive": bool(body.get("recursive"))})
                pipeline.start_analysis(STATE, folder, bool(body.get("recursive")))
                return self._json({"ok": True})

            if path == "/api/decide":
                kwargs = {}
                if "choice" in body:
                    kwargs["choice"] = body["choice"]
                if body.get("kind"):
                    kwargs["kind"] = body["kind"]
                if "caption" in body:
                    kwargs["caption"] = body["caption"]
                rec = pipeline.decide(STATE, int(body["id"]), **kwargs)
                with STATE.lock:
                    return self._json(pipeline.photo_view(STATE, rec, full=True))

            if path == "/api/decide_many":
                ids = body.get("ids")
                if not isinstance(ids, list):
                    return self._fail(400, "ids must be a list")
                skip = body.get("skip")
                if skip is not None and not isinstance(skip, bool):
                    return self._fail(400, "skip must be true or false")
                touched = pipeline.decide_many(STATE, ids, kind=body.get("kind") or None, skip=skip)
                with STATE.lock:
                    return self._json({"photos": [pipeline.photo_view(STATE, r) for r in touched]})

            if path == "/api/upload":
                pipeline.start_upload(STATE)
                return self._json({"ok": True})

            if path == "/api/cancel_login":
                with STATE.lock:
                    STATE.cancelled = True
                STATE.login_event.set()
                return self._json({"ok": True})

            if path == "/api/continue_login":
                STATE.login_event.set()
                with STATE.lock:
                    STATE.upload["need_login"] = False
                return self._json({"ok": True})

            if path == "/api/back":
                with STATE.lock:
                    if STATE.phase in ("analyzing", "uploading"):
                        return self._fail(409, "Still working - wait for it to finish.")
                STATE.reset()
                return self._json({"ok": True})

            if path == "/api/quit":
                self._json({"ok": True})
                threading.Thread(target=_SERVER["httpd"].shutdown, daemon=True).start()
                return
        except AppError as e:
            return self._fail(409, str(e))
        except (ValueError, KeyError, TypeError) as e:
            return self._fail(400, str(e) or "bad request")
        except Exception as e:
            return self._fail(500, f"{type(e).__name__}: {e}")
        return self._fail(404, "not found")


def make_server(port: int):
    for p in range(port, port + 20):
        try:
            return ThreadingHTTPServer(("127.0.0.1", p), Handler), p
        except OSError:
            continue
    raise SystemExit("Couldn't find a free port to listen on.")


def main():
    ap = argparse.ArgumentParser(description="eBird Media Uploader (local app)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    httpd, port = make_server(args.port)
    _SERVER["httpd"] = httpd
    url = f"http://127.0.0.1:{port}/"
    print(f"\neBird Media Uploader is running at {url}")
    print("Leave this window open while you use it. Press Ctrl+C here (or use Quit in the page) to stop.\n")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        print("Stopped.")


if __name__ == "__main__":
    main()
