"""The settings and photo page (DESIGN.md §6.7).

A stdlib HTTP server in a thread of the service: no extra dependencies, a few MB of RAM.
It never touches app state itself. Anything that changes what is shown goes through the
main loop's event queue (`app.events`), like a button press.

Uploads are stored as they are: the gallery's shared pipeline (imaging.py) crops and tunes
unprepared photos when they're shown. Only thumbnails are decoded here, one at a time.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from inkydash.providers.gallery.folder import EXTENSIONS
from inkydash.state import atomic_write

if TYPE_CHECKING:
    from inkydash.app import App
    from inkydash.config import WebConfig

log = logging.getLogger(__name__)

COOKIE = "inkydash"
CSRF_HEADER = "X-Requested-With"      # a cross-site form can't set it, and we answer no CORS preflight
MAX_JSON_BYTES = 1 << 20
MAX_DISCARD_BYTES = 256 << 20     # a refused body up to this size is read and dropped, not cut off
THUMB_SIZE = 320
MAX_THUMBS = 500
KEEP_BACKUPS = 10
WEB_ACTIONS = {"refresh", "resume_schedule", "status", "pause_toggle", "clean", "next_screen", "prev_screen"}
STATIC = {"/settings.js": "text/javascript; charset=utf-8"}    # files next to index.html, by URL
FORMAT_EXT = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "HEIF": ".heic"}


class LogBuffer(logging.Handler):
    """The last few hundred log lines, for the page's log panel."""

    def __init__(self, size: int = 300):
        super().__init__(logging.INFO)
        self.lines: deque[str] = deque(maxlen=size)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(self.format(record))
        except Exception:
            pass


def _dur(td) -> str:
    from inkydash.util import format_duration

    return format_duration(td)


def _skipped(rel: Path) -> bool:
    """Hidden files and folders (in-progress uploads) and `prepare` preview folders."""
    return any(part.startswith(".") or part == "_preview" for part in rel.parts)


class HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def safe_name(name: str) -> str:
    """A file stem that is safe on any file system, from an uploaded file's name."""
    stem = Path(name.replace("\\", "/").rsplit("/", 1)[-1]).stem
    stem = re.sub(r"[^A-Za-z0-9._ -]+", "_", stem).strip(" ._-")[:80]
    return stem or "photo"


def unique_path(folder: Path, stem: str, ext: str) -> Path:
    p = folder / f"{stem}{ext}"
    i = 1
    while p.exists():
        p = folder / f"{stem}-{i}{ext}"
        i += 1
    return p


class WebServer:
    def __init__(self, app: App, cfg: WebConfig):
        self.app = app
        self.cfg = cfg
        assert cfg.token
        self.session = hmac.new(cfg.token.encode(), b"inky-dash web session", hashlib.sha256).hexdigest()
        self.logs = LogBuffer()
        self.thumb_lock = threading.Lock()    # decode one image at a time: the Pi has 512 MB
        self._screen_cache: tuple[int, bytes] | None = None
        self._schedule_cache: tuple[Any, list[dict[str, Any]], list[dict[str, Any]]] | None = None
        self.httpd = ThreadingHTTPServer((cfg.host, cfg.port), _handler(self))
        self.httpd.daemon_threads = True
        self.thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self.httpd.server_address[1]

    def start(self) -> None:
        logging.getLogger().addHandler(self.logs)
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="web", daemon=True)
        self.thread.start()
        log.info("web page on http://%s:%d/", self.cfg.host, self.port)

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        logging.getLogger().removeHandler(self.logs)
        log.info("web page stopped")

    # ------------------------------------------------------------ paths
    @property
    def config_path(self) -> Path | None:
        return Path(self.app.config_path) if self.app.config_path else None

    def gallery_folders(self) -> list[tuple[str, Path]]:
        """(screen name, resolved folder) for every folder of every gallery screen, in config order."""
        out = []
        for name, opts in self.app.config.screens.items():
            if opts.type == "gallery":
                out.extend((name, Path(spec.path).expanduser().resolve()) for spec in opts.specs())
        return out

    def photo_folder(self) -> Path | None:
        """The page's photo root: `web.photos`, else the deepest folder that holds every
        gallery folder (photos/nature + photos/family → photos), as long as that is one of
        them or sits below the config file's folder; else the first gallery folder."""
        config = self.app.config
        if config.web.photos:
            return Path(config.web.photos).expanduser()
        folders = [f for _, f in self.gallery_folders()]
        if not folders:
            return None
        try:
            common = Path(os.path.commonpath(folders))
        except ValueError:                  # different drives
            return folders[0]
        base = self.config_path.resolve().parent if self.config_path else None
        if common in folders or (base is not None and common.is_relative_to(base) and common != base):
            return common
        return folders[0]

    def subfolder(self, rel: str, create: bool = False) -> Path:
        """A folder inside the photo root, from a relative path typed on the page."""
        root = self.photo_folder()
        if root is None:
            raise HttpError(404, "no photo folder: add a gallery screen or set web.photos")
        parts = [part.strip() for part in rel.replace("\\", "/").split("/") if part.strip()]
        if any(part.startswith(".") or part != safe_name(part + ".x") for part in parts):
            raise HttpError(400, "folder names may use letters, digits, spaces, '.', '_' and '-'")
        folder = root.joinpath(*parts)
        if create:
            folder.mkdir(parents=True, exist_ok=True)
        elif not folder.is_dir():
            raise HttpError(404, f"no folder {rel!r}")
        return folder

    def folders(self) -> list[dict[str, Any]]:
        """The photo root and its subfolders, with their photo counts and the gallery screens
        that show them (a screen shows its folder and everything below it)."""
        root = self.photo_folder()
        if root is None or not root.is_dir():
            return []
        galleries = self.gallery_folders()
        albums = [(n, Path(a.path).expanduser().resolve()) for n, a in self.app.config.albums.items()]
        dirs = [root, *sorted(d for d in root.rglob("*") if d.is_dir() and not _skipped(d.relative_to(root)))]
        out = []
        for d in dirs:
            r = d.resolve()
            count = sum(1 for f in d.iterdir() if f.is_file() and f.suffix.lower() in EXTENSIONS
                        and not f.name.startswith("."))
            screens = list(dict.fromkeys(n for n, g in galleries if r.is_relative_to(g)))
            rel = d.relative_to(root).as_posix()
            out.append({"path": "" if rel == "." else rel, "count": count, "screens": screens,
                        "albums": [n for n, a in albums if a == r]})
        return out

    def photo_file(self, rel: str) -> Path:
        """`rel` inside the photo folder, refusing anything that escapes it."""
        folder = self.photo_folder()
        if folder is None:
            raise HttpError(404, "no photo folder: add a gallery screen or set web.photos")
        p = (folder / rel).resolve()
        if not p.is_relative_to(folder.resolve()) or p.suffix.lower() not in EXTENSIONS or not p.is_file():
            raise HttpError(404, "no such photo")
        return p

    # ------------------------------------------------------------ API
    def status(self) -> dict[str, Any]:
        a = self.app
        config = a.config
        folder = self.photo_folder()
        return {
            "screen": a.shown.screen,
            "override": a.override.screen if a.override else None,
            "paused": a.paused,
            "errors": list(a.errors),
            "screens": [{"name": n, "type": s.type} for n, s in config.screens.items()],
            "actions": sorted(WEB_ACTIONS),
            "photos": str(folder) if folder else None,
            "config": str(self.config_path) if self.config_path else None,
            "max_upload_mb": self.cfg.max_upload_mb,
            "shown": self.shown_info(),
        }

    def shown_info(self) -> dict[str, Any] | None:
        """What the panel last showed: label, time, and a version for the image URL."""
        root = self.app.store.root
        try:
            meta = json.loads((root / "current.json").read_text(encoding="utf-8"))
            version = (root / "current.png").stat().st_mtime_ns
        except (OSError, ValueError):
            return None
        return {"label": meta.get("label"), "at": meta.get("at"), "version": str(version)}

    def screen_png(self) -> bytes:
        """The last panel image in the panel's measured colours (like the -preview.png files)."""
        import io

        from PIL import Image

        from inkydash.display.pipeline import preview

        path = self.app.store.root / "current.png"
        try:
            version = path.stat().st_mtime_ns
        except OSError:
            raise HttpError(404, "nothing shown yet") from None
        cached = self._screen_cache
        if cached and cached[0] == version:
            return cached[1]
        with self.thumb_lock, Image.open(path) as im:
            im.load()
            buf = io.BytesIO()
            preview(im).save(buf, "PNG")
        self._screen_cache = (version, buf.getvalue())
        return self._screen_cache[1]

    def schedule(self, days: int = 1) -> dict[str, Any]:
        """What the schedule shows from local midnight today, one row per rule activation:
        refreshes and rotation steps of the same trigger are one row. Cached per config and day."""
        from datetime import UTC, datetime, timedelta
        from datetime import time as dtime

        a = self.app
        config, sched, fmt = a.config, a.scheduler, a.renderer.fmt
        days = max(1, min(int(days), 7))
        today = datetime.now(sched.tz).date()
        key = (id(config), today, days)
        if self._schedule_cache and self._schedule_cache[0] == key:
            day_list, rows = self._schedule_cache[1], self._schedule_cache[2]
        else:
            start = datetime.combine(today, dtime.min, tzinfo=sched.tz)
            end = start + timedelta(days=days)
            rules = {r.name: r for r in config.schedule}
            rows = []
            for t, d in sched.timeline(start, end):
                if rows and rows[-1]["_key"] == (d.rule, d.trigger):
                    continue                                   # a refresh or rotation step
                rule = rules.get(d.rule) if d.rule else None
                detail = []
                if rule is None:
                    detail.append("default screen")
                else:
                    if rule.screens:
                        detail.append(f"rotates every {_dur(rule.rotate_every)}")
                    if rule.when.refresh:
                        detail.append(f"refresh every {_dur(rule.when.refresh)}")
                rows.append({"_key": (d.rule, d.trigger), "start": t.timestamp(),
                             "day": fmt.local(t).date().isoformat(), "time": fmt.time(t), "rule": d.rule,
                             "screens": rule.targets if rule else [d.screen], "detail": ", ".join(detail)})
            for i, r in enumerate(rows):
                nxt = rows[i + 1]["start"] if i + 1 < len(rows) else end.timestamp()
                r["end"] = nxt
                r["end_time"] = fmt.time(datetime.fromtimestamp(nxt, UTC))
                del r["_key"]
            day_list = []
            for i in range(days):
                d = today + timedelta(days=i)
                day_list.append({"date": d.isoformat(), "label": fmt.date_long(d), "kinds": sorted(sched.cal.kinds(d))})
            self._schedule_cache = (key, day_list, rows)
        override = None
        if a.override:
            override = {"screen": a.override.screen, "reason": a.override.reason,
                        "until": fmt.time(a.override.until) if a.override.until else None}
        alert = next((n for n, s in a.alerts.items() if s.active and not s.dismissed), None)
        return {"days": day_list, "rows": rows, "override": override, "alert": alert, "paused": a.paused,
                "now": time.time()}

    def photos(self) -> list[dict[str, Any]]:
        folder = self.photo_folder()
        if folder is None or not folder.is_dir():
            return []
        out = []
        for p in folder.rglob("*"):
            rel = p.relative_to(folder)
            if p.suffix.lower() not in EXTENSIONS or _skipped(rel) or not p.is_file():
                continue
            st = p.stat()
            parent = rel.parent.as_posix()
            out.append({"path": rel.as_posix(), "folder": "" if parent == "." else parent,
                        "size": st.st_size, "mtime": int(st.st_mtime),
                        "prepared": p.stem.endswith(("-landscape", "-portrait"))})
        out.sort(key=lambda d: (d["folder"], -d["mtime"], d["path"]))
        return out

    def thumbnail(self, rel: str) -> bytes:
        from inkydash import imaging

        p = self.photo_file(rel)
        st = p.stat()
        cache = self.app.store.root / "thumbs"
        key = hashlib.sha1(f"{p}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:24]
        cached = cache / f"{key}.jpg"
        if cached.is_file():
            return cached.read_bytes()
        with self.thumb_lock:
            if cached.is_file():
                return cached.read_bytes()
            try:
                img = imaging.load(str(p), (THUMB_SIZE, THUMB_SIZE))
                img.thumbnail((THUMB_SIZE, THUMB_SIZE))
            except Exception as e:
                raise HttpError(415, f"can't read {p.name}: {e}") from None
            import io

            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=80)
            data = buf.getvalue()
            atomic_write(cached, data)
            thumbs = sorted(cache.glob("*.jpg"), key=lambda q: q.stat().st_mtime)
            for old in thumbs[:-MAX_THUMBS]:
                old.unlink(missing_ok=True)
            return data

    def upload(self, name: str, body, length: int, subfolder: str = "") -> dict[str, Any]:
        from PIL import Image

        from inkydash import imaging  # noqa: F401  (registers the HEIC opener when pillow-heif is there)

        root = self.photo_folder()
        if root is None:
            raise HttpError(404, "no photo folder: add a gallery screen or set web.photos")
        folder = root
        if length <= 0:
            raise HttpError(411, "empty upload")
        if length > self.cfg.max_upload_mb << 20:
            raise HttpError(413, f"larger than {self.cfg.max_upload_mb} MB (web.max_upload_mb)")
        if subfolder:
            folder = self.subfolder(subfolder, create=True)
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / f".upload-{secrets.token_hex(6)}.part"    # dot file: the gallery skips it
        try:
            with open(tmp, "wb") as f:
                left = length
                while left:
                    chunk = body.read(min(left, 1 << 16))
                    if not chunk:
                        raise HttpError(400, "upload cut short")
                    f.write(chunk)
                    left -= len(chunk)
            try:
                with Image.open(tmp) as im:
                    fmt = im.format
                    im.verify()
            except Exception:
                heic = Path(name).suffix.lower() in (".heic", ".heif")
                raise HttpError(415, "HEIC needs pillow-heif on the Pi (pip install -e \".[heic]\")" if heic
                                else "not an image this page can read") from None
            ext = FORMAT_EXT.get(fmt or "")
            if ext is None:
                raise HttpError(415, f"{fmt} images aren't supported (use JPEG, PNG, WebP or HEIC)")
            dest = unique_path(folder, safe_name(name), ext)
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
        log.info("web: uploaded %s (%.1f MB)", dest.name, length / 1e6)
        self.app.events.put(self.app.rescan_galleries)
        return {"path": dest.relative_to(root).as_posix()}

    def delete(self, rel: str) -> None:
        p = self.photo_file(rel)
        p.unlink()
        for ext in (".json", ".txt"):                       # its caption sidecar, if any
            p.with_suffix(ext).unlink(missing_ok=True)
        log.info("web: deleted %s", rel)
        self.app.events.put(self.app.rescan_galleries)

    def show(self, rel: str) -> None:
        p = self.photo_file(rel)
        self.app.events.put(lambda: self.app.show_photo(p))

    def action(self, action: str) -> None:
        screens = self.app.config.screens
        if action not in WEB_ACTIONS and not (action.startswith("goto:") and action[5:] in screens):
            raise HttpError(400, f"unknown action {action!r}")
        self.app.events.put(f"action:{action}")

    # config
    def read_config(self) -> dict[str, Any]:
        p = self.config_path
        if p is None or not p.is_file():
            raise HttpError(404, "no config file")
        # a string: nanoseconds don't fit in a JavaScript number, and a rounded value would
        # look like a change on disk at save time
        return {"path": str(p), "text": p.read_text(encoding="utf-8"), "mtime": str(p.stat().st_mtime_ns)}

    def check_config(self, text: str) -> list[str]:
        from inkydash import jsonc
        from inkydash.config import ConfigError, parse_config

        try:
            data = jsonc.loads(text)
        except ValueError as e:
            return [f"not valid JSON: {e}"]
        try:
            parse_config(data, self.config_path or Path("<config>"))
        except ConfigError as e:
            return e.errors
        return []

    def schema(self) -> dict[str, Any]:
        """The config schema, built from the running code, plus suggestions for free-text fields."""
        from zoneinfo import available_timezones

        from inkydash.config import json_schema

        langs = sorted(p.stem for p in resources.files("inkydash.i18n").iterdir() if p.name.endswith(".json"))
        return {"schema": json_schema(), "timezones": sorted(available_timezones()), "languages": langs}

    @staticmethod
    def parse_config(text: str) -> dict[str, Any]:
        """JSONC text → data for the form view; `comments` says whether saving it as JSON drops some."""
        from inkydash import jsonc

        try:
            data = jsonc.loads(text)
        except ValueError as e:
            return {"errors": [f"not valid JSON: {e}"]}
        if not isinstance(data, dict):
            return {"errors": ["the config must be a JSON object"]}
        # strip_jsonc also drops trailing commas, which the JSON written from the form loses harmlessly
        has_comments = jsonc.strip_jsonc(text).strip() != jsonc._strip_trailing_commas(text).strip()
        return {"data": data, "comments": has_comments}

    def write_config(self, text: str, mtime: str | None) -> dict[str, Any]:
        p = self.config_path
        if p is None or not p.is_file():
            raise HttpError(404, "no config file")
        if mtime is not None and str(p.stat().st_mtime_ns) != mtime:
            raise HttpError(409, "the config file changed since you loaded it: reload, then edit again")
        errors = self.check_config(text)
        if errors:
            return {"ok": False, "errors": errors}
        if text == p.read_text(encoding="utf-8"):
            return {"ok": True, "mtime": str(p.stat().st_mtime_ns), "unchanged": True}
        backup = p.with_name(f"{p.name}.web-{time.strftime('%Y%m%d-%H%M%S')}.bak")
        backup.write_bytes(p.read_bytes())
        for old in sorted(p.parent.glob(f"{p.name}.web-*.bak"))[:-KEEP_BACKUPS]:
            old.unlink(missing_ok=True)
        mode = p.stat().st_mode
        atomic_write(p, text.encode("utf-8"))
        p.chmod(mode)
        log.info("web: config saved (backup %s)", backup.name)
        self.app.events.put("config-changed")
        return {"ok": True, "mtime": str(p.stat().st_mtime_ns), "backup": backup.name}


# ---------------------------------------------------------------- HTTP plumbing
def _handler(web: WebServer) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "inky-dash"
        timeout = 60                       # per socket read: drops stalled clients

        def log_message(self, format: str, *args: Any) -> None:
            log.debug("%s " + format, self.address_string(), *args)

        # -------------------------------------------------- helpers
        def _send(self, status: int, body: bytes, ctype: str, headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, data: Any, status: int = 200, headers: dict[str, str] | None = None) -> None:
            self._send(status, json.dumps(data).encode(), "application/json",
                       {"Cache-Control": "no-store", **(headers or {})})

        def _authed(self) -> bool:
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].encode(), web.cfg.token.encode()):
                return True
            for part in self.headers.get("Cookie", "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == COOKIE and hmac.compare_digest(v.encode(), web.session.encode()):
                    return True
            return False

        def _discard_body(self) -> None:
            """Read and drop a body we refused, so the client sees our error instead of a reset."""
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_DISCARD_BYTES:
                self.close_connection = True
                return
            while n > 0:
                chunk = self.rfile.read(min(n, 1 << 16))
                if not chunk:
                    break
                n -= len(chunk)

        def _body_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_JSON_BYTES:
                raise HttpError(413, "request too large")
            self.body_read = True
            try:
                data = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                raise HttpError(400, "bad JSON") from None
            if not isinstance(data, dict):
                raise HttpError(400, "expected a JSON object")
            return data

        def _route(self, method: str) -> None:
            url = urlsplit(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            path = url.path
            if method in ("GET", "HEAD") and path in ("/", "/index.html"):
                page = resources.files("inkydash.web").joinpath("index.html").read_bytes()
                self._send(200, page, "text/html; charset=utf-8",
                           {"Cache-Control": "no-cache",
                            "Content-Security-Policy": "default-src 'self'; img-src 'self' blob: data:; "
                                                       "style-src 'self' 'unsafe-inline'; "
                                                       "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'"})
                return
            if method in ("GET", "HEAD") and path in STATIC:
                body = resources.files("inkydash.web").joinpath(path[1:]).read_bytes()
                self._send(200, body, STATIC[path], {"Cache-Control": "no-cache"})
                return
            if not path.startswith("/api/"):
                raise HttpError(404, "not found")
            if method != "GET" and self.headers.get(CSRF_HEADER) != "inky-dash":
                raise HttpError(403, f"missing {CSRF_HEADER} header")
            if path == "/api/login" and method == "POST":
                token = str(self._body_json().get("token", ""))
                if not hmac.compare_digest(token.encode(), web.cfg.token.encode()):
                    time.sleep(1)          # slows down guessing
                    log.warning("web: wrong token from %s", self.client_address[0])
                    raise HttpError(401, "wrong token")
                self._json({"ok": True}, headers={
                    "Set-Cookie": f"{COOKIE}={web.session}; HttpOnly; SameSite=Strict; Path=/; Max-Age=31536000"})
                return
            if path == "/api/logout" and method == "POST":
                self._json({"ok": True}, headers={"Set-Cookie": f"{COOKIE}=; HttpOnly; SameSite=Strict; Path=/; "
                                                                f"Max-Age=0"})
                return
            if not self._authed():
                raise HttpError(401, "log in first")

            route = (method, path)
            if route == ("GET", "/api/status"):
                self._json(web.status())
            elif route == ("GET", "/api/folders"):
                self._json({"folders": web.folders()})
            elif route == ("GET", "/api/schedule"):
                try:
                    days = int(q.get("days", "1"))
                except ValueError:
                    raise HttpError(400, "days must be a number") from None
                self._json(web.schedule(days))
            elif route == ("GET", "/api/photos"):
                self._json({"photos": web.photos(), "folder": str(web.photo_folder() or "")})
            elif route == ("POST", "/api/photos"):
                n = int(self.headers.get("Content-Length") or 0)
                self.body_read = n <= web.cfg.max_upload_mb << 20      # upload() reads it unless refused
                self._json(web.upload(q.get("name", "photo"), self.rfile, n, q.get("folder", "")), 201)
            elif route == ("DELETE", "/api/photos"):
                web.delete(q.get("f", ""))
                self._json({"ok": True})
            elif route == ("GET", "/api/thumb"):
                self._send(200, web.thumbnail(q.get("f", "")), "image/jpeg",
                           {"Cache-Control": "private, max-age=86400"})
            elif route == ("GET", "/api/screen.png"):
                self._send(200, web.screen_png(), "image/png", {"Cache-Control": "no-cache"})
            elif route == ("POST", "/api/show"):
                web.show(str(self._body_json().get("f", "")))
                self._json({"ok": True}, 202)
            elif route == ("POST", "/api/action"):
                web.action(str(self._body_json().get("action", "")))
                self._json({"ok": True}, 202)
            elif route == ("GET", "/api/schema"):
                self._json(web.schema())
            elif route == ("POST", "/api/config/parse"):
                self._json(web.parse_config(str(self._body_json().get("text", ""))))
            elif route == ("GET", "/api/config"):
                self._json(web.read_config())
            elif route == ("POST", "/api/config/check"):
                errors = web.check_config(str(self._body_json().get("text", "")))
                self._json({"ok": not errors, "errors": errors})
            elif route == ("PUT", "/api/config"):
                body = self._body_json()
                mtime = body.get("mtime")
                self._json(web.write_config(str(body.get("text", "")), str(mtime) if mtime is not None else None))
            elif route == ("GET", "/api/log"):
                self._json({"lines": list(web.logs.lines)})
            else:
                raise HttpError(404, "not found")

        def _dispatch(self, method: str) -> None:
            self.body_read = False
            try:
                self._route(method)
            except HttpError as e:
                if not self.body_read:
                    self._discard_body()
                self._json({"error": str(e)}, e.status)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                self.close_connection = True
            except Exception as e:
                log.exception("web: %s %s failed", method, self.path)
                self._json({"error": f"{type(e).__name__}: {e}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_HEAD(self) -> None:
            self._dispatch("HEAD")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def do_PUT(self) -> None:
            self._dispatch("PUT")

        def do_DELETE(self) -> None:
            self._dispatch("DELETE")

    return Handler
