#!/usr/bin/env python3
"""
Local web UI for clipper.   python webui.py   ->  http://127.0.0.1:8765

Standard library only (plus clipper.py, ffmpeg and yt-dlp). Runs on your own
machine and only listens on 127.0.0.1.
"""
import argparse
import hashlib
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import unquote, urlparse

import clipper

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.abspath("clips")
LOGO_DIR = os.path.join(HERE, "logos")          # saved watermark images live here
UPLOAD_DIR = os.path.join(tempfile.gettempdir(), "clipper_uploads")
MEDIA = {}                      # media id -> file path (uploads / logos / local files shown in the player)
WATERMARKS = {}                 # logo id -> {"path": ...} for the saved logos
JOBS = {}                       # job id -> state dict
JOB_LOCK = threading.Lock()     # one ffmpeg/yt-dlp job at a time keeps the machine responsive
PORT = 8765
TERMINAL = ("done", "error", "cancelled")


# --------------------------------------------------------------------------
# jobs
# --------------------------------------------------------------------------

def new_job():
    for old in [k for k, v in JOBS.items() if v["status"] in TERMINAL][:-30]:      # keep the last 30 finished
        JOBS.pop(old, None)
    jid = uuid.uuid4().hex[:10]
    JOBS[jid] = {"id": jid, "status": "queued", "log": [], "outputs": [], "ranges": [], "error": None,
                 "total": 0, "done": 0, "current": 0, "stage": "", "cancelled": False}
    return JOBS[jid]


def run_job(job, fn):
    def work():
        with JOB_LOCK:
            if job["cancelled"]:
                job["status"] = "cancelled"
                return
            job["status"] = "running"
            clipper.reset_cancel()
            old = clipper.log
            clipper.log = lambda m: job["log"].append(str(m))
            try:
                fn(job)
                job["status"] = "cancelled" if job["cancelled"] else "done"
            except clipper.Cancelled:
                job["status"] = "cancelled"
            except clipper.ClipperError as e:
                job["error"], job["status"] = str(e), "error"
            except Exception as e:                       # never let a thread die silently
                job["error"], job["status"] = f"{type(e).__name__}: {e}", "error"
            finally:
                clipper.log = old
    threading.Thread(target=work, daemon=True).start()


def make_args(opts):
    wm = opts.get("watermark") or None
    wm_path = None
    if wm:
        scan_logos()
        meta = WATERMARKS.get(str(wm.get("id")))
        if not meta or not os.path.isfile(meta["path"]):
            raise clipper.ClipperError("the watermark image is no longer available, please choose it again")
        wm_path = meta["path"]
    return SimpleNamespace(
        out=OUT_DIR,
        reframe=opts.get("reframe") or None,
        aspect=opts.get("aspect") or "9:16",
        crop_x=opts.get("cropX"),
        quality=min(4320, max(144, int(opts.get("quality") or 720))),
        crf=int(opts.get("crf") or 20),
        fast=bool(opts.get("fast")),
        join=bool(opts.get("join")),
        watermark=wm_path,
        wm_size=(wm or {}).get("size"),
        wm_opacity=(wm or {}).get("opacity"),
        wm_pos=(wm or {}).get("pos"),
        cookies_from_browser=opts.get("cookies") or None)


def resolve_source(src):
    src = (src or "").strip().strip('"')
    if not src:
        raise clipper.ClipperError("enter a YouTube link or a file path")
    if clipper.is_url(src):
        return src
    path = os.path.abspath(os.path.expanduser(src))
    if not os.path.isfile(path):
        raise clipper.ClipperError(f"file not found: {path}")
    return path


def media_id_for(path):
    for k, v in MEDIA.items():
        if v == path:
            return k
    k = uuid.uuid4().hex[:10]
    MEDIA[k] = path
    return k


YT_ID = re.compile(r"(?:v=|youtu\.be/|shorts/|embed/|live/)([\w-]{11})")


def api_load(body):
    clipper.set_cookies_browser(body.get("cookies"))
    src = resolve_source(body.get("source"))
    if clipper.is_url(src):
        info = clipper.youtube_info(src)
        m = YT_ID.search(src) or YT_ID.search(info.get("webpage_url", ""))
        chapters = [{"start": c.get("start_time", 0), "end": c.get("end_time"), "title": c.get("title", "")}
                    for c in (info.get("chapters") or []) if c.get("end_time")]
        return {"kind": "youtube", "source": src, "title": info.get("title", ""),
                "duration": info.get("duration") or 0, "videoId": m.group(1) if m else None,
                "hasHeatmap": bool(info.get("heatmap")), "chapters": chapters}
    clipper.need("ffprobe")
    title = os.path.basename(src)
    if os.path.dirname(src) == UPLOAD_DIR:
        title = re.sub(r"^[0-9a-f]{8}_", "", title)      # drop the random upload prefix
    return {"kind": "file", "source": src, "title": title, "chapters": [],
            "duration": clipper.local_duration(src), "mediaUrl": f"/media/{media_id_for(src)}"}


def api_clip(body):
    src = resolve_source(body.get("source"))
    args = make_args(body)
    ranges = []
    for r in body.get("ranges", []):
        s, e = clipper.parse_time(str(r.get("start", ""))), clipper.parse_time(str(r.get("end", "")))
        if e <= s:
            raise clipper.ClipperError(f"clip '{r.get('label') or r.get('start')}': end must be after start")
        ranges.append((s, e, str(r.get("label", "")).strip()))
    if not ranges:
        raise clipper.ClipperError("add at least one clip")
    job = new_job()

    def progress(stage, i, n, path):
        job["stage"], job["current"], job["total"] = stage, i, n
        if stage == "done":
            job["done"] = i
        if stage in ("done", "joined") and path:
            job["outputs"].append({"name": os.path.basename(path), "url": "/clips/" + os.path.basename(path),
                                   "joined": stage == "joined"})

    def fn(j):
        clipper.prepare_args(args)          # inside the job so its notes show up in the log
        title = clipper.source_info(src)[0]
        j["total"] = len(ranges)
        j["log"].append(f"Cutting {len(ranges)} clip(s)...")
        clipper.cut_all(src, ranges, args, title, progress)
    run_job(job, fn)
    return {"job": job["id"]}


def api_auto(body):
    clipper.set_cookies_browser(body.get("cookies"))
    src = resolve_source(body.get("source"))
    count = max(1, min(20, int(body.get("count") or 3)))
    length = max(3, min(600, int(body.get("length") or 30)))
    job = new_job()

    def fn(j):
        j["log"].append("Looking for highlights...")
        _, method, spans = clipper.find_highlights(src, length, count, 10)
        j["log"].append(f"Found {len(spans)} using {method}.")
        j["ranges"] = [{"start": s, "end": e, "label": f"highlight {i}"} for i, (s, e) in enumerate(spans, 1)]
    run_job(job, fn)
    return {"job": job["id"]}


def api_update_ytdlp(body):
    job = new_job()

    def fn(j):
        j["log"].append("Updating yt-dlp (this can take a minute)...")
        v = clipper.update_ytdlp()
        j["log"].append(f"yt-dlp is now {v}.")
    run_job(job, fn)
    return {"job": job["id"]}


def api_cancel(job_id):
    job = JOBS.get(job_id)
    if not job:
        raise clipper.ClipperError("no such job")
    job["cancelled"] = True
    if job["status"] == "running":
        clipper.cancel_all()
    return {"ok": True}


def api_open_folder(body):
    os.makedirs(OUT_DIR, exist_ok=True)
    try:
        if sys.platform.startswith("win"):
            os.startfile(OUT_DIR)                       # noqa: B606 (Windows only)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", OUT_DIR])
        else:
            subprocess.Popen(["xdg-open", OUT_DIR])
    except Exception:
        raise clipper.ClipperError(f"couldn't open the folder from here. It is at: {OUT_DIR}")
    return {"path": OUT_DIR}


# --------------------------------------------------------------------------
# saved logos
# --------------------------------------------------------------------------

_logo_dims = {}                 # (path, mtime) -> (w, h)


def logo_id(name):
    return hashlib.sha1(name.encode("utf-8")).hexdigest()[:10]


def scan_logos():
    """List the images in the logos folder (newest first) and register them for the page."""
    items = []
    if os.path.isdir(LOGO_DIR):
        names = [n for n in os.listdir(LOGO_DIR) if n.lower().endswith(clipper.IMAGE_EXTS)]
        names.sort(key=lambda n: -os.path.getmtime(os.path.join(LOGO_DIR, n)))
        for name in names:
            path = os.path.join(LOGO_DIR, name)
            key = (path, os.path.getmtime(path))
            if key not in _logo_dims:
                try:
                    _logo_dims[key] = clipper.probe_size(path)
                except clipper.ClipperError:
                    continue                            # not a readable image, ignore it
            w, h = _logo_dims[key]
            lid = logo_id(name)
            WATERMARKS[lid] = {"path": path}
            MEDIA[lid] = path
            items.append({"id": lid, "name": name, "width": w, "height": h, "url": f"/media/{lid}"})
    return items


def file_hash(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def save_logo(tmp_path, name):
    """Copy a validated upload into the logos folder (or reuse an identical file already there)."""
    os.makedirs(LOGO_DIR, exist_ok=True)
    digest = file_hash(tmp_path)
    for existing in os.listdir(LOGO_DIR):
        p = os.path.join(LOGO_DIR, existing)
        if existing.lower().endswith(clipper.IMAGE_EXTS) and os.path.getsize(p) == os.path.getsize(tmp_path) \
                and file_hash(p) == digest:
            os.utime(p, None)                           # most recently used goes first
            return existing
    dest = clipper.unique_path(os.path.join(LOGO_DIR, name))
    shutil.copyfile(tmp_path, dest)
    return os.path.basename(dest)


def api_delete_logo(body):
    scan_logos()
    meta = WATERMARKS.get(str(body.get("id")))
    if not meta:
        raise clipper.ClipperError("that logo is already gone")
    path = os.path.realpath(meta["path"])
    if os.path.dirname(path) != os.path.realpath(LOGO_DIR):
        raise clipper.ClipperError("not a saved logo")
    os.remove(path)
    WATERMARKS.pop(str(body.get("id")), None)
    MEDIA.pop(str(body.get("id")), None)
    return {"ok": True}


# --------------------------------------------------------------------------
# http
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "clipper"

    def log_message(self, *a):
        pass

    # --- safety: only answer requests that came from this page on this machine
    def _allowed(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost"):
            return False
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).hostname not in ("127.0.0.1", "localhost"):
            return False
        return True

    def _send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path, download=False):
        if not os.path.isfile(path):
            return self._send(404, {"error": "not found"})
        size = os.path.getsize(path)
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                elif m.group(2):
                    start = max(0, size - int(m.group(2)))
                end, code = min(end, size - 1), 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("X-Content-Type-Options", "nosniff")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{os.path.basename(path)}"')
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if not self._allowed():
            return self._send(403, {"error": "forbidden"})
        path = unquote(urlparse(self.path).path)
        if path == "/":
            return self._send(200, PAGE.replace("{{VERSION}}", clipper.__version__), "text/html; charset=utf-8")
        if path == "/api/health":
            d = clipper.diagnose()
            d["outDir"] = OUT_DIR
            return self._send(200, d)
        if path == "/api/logos":
            return self._send(200, scan_logos())
        if path.startswith("/api/jobs/"):
            job = JOBS.get(path.rsplit("/", 1)[1])
            return self._send(200, job) if job else self._send(404, {"error": "no such job"})
        if path.startswith("/media/"):
            p = MEDIA.get(path.rsplit("/", 1)[1])
            return self._file(p) if p else self._send(404, {"error": "not found"})
        if path.startswith("/clips/"):
            name = os.path.basename(path)
            return self._file(os.path.join(OUT_DIR, name), download="dl=1" in self.path)
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._allowed():
            return self._send(403, {"error": "forbidden"})
        path = urlparse(self.path).path
        try:
            if path == "/api/upload":
                return self._upload()
            if path == "/api/upload-watermark":
                return self._upload_watermark()
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            m = re.fullmatch(r"/api/jobs/([0-9a-f]+)/cancel", path)
            if m:
                return self._send(200, api_cancel(m.group(1)))
            fn = {"/api/load": api_load, "/api/clip": api_clip, "/api/auto": api_auto,
                  "/api/logos/delete": api_delete_logo, "/api/update-ytdlp": api_update_ytdlp,
                  "/api/open-folder": api_open_folder}.get(path)
            if not fn:
                return self._send(404, {"error": "not found"})
            self._send(200, fn(body))
        except clipper.ClipperError as e:
            self._send(400, {"error": str(e)})
        except Exception as e:
            self._send(500, {"error": f"{type(e).__name__}: {e}"})

    def _save_body(self, dest, size):
        with open(dest, "wb") as f:
            left = size
            while left > 0:
                chunk = self.rfile.read(min(1 << 20, left))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)

    def _upload(self):
        name = os.path.basename(unquote(self.headers.get("X-Filename") or "upload.mp4"))
        name = re.sub(r"[^\w\-. ]+", "_", name) or "upload.mp4"
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        dest = os.path.join(UPLOAD_DIR, uuid.uuid4().hex[:8] + "_" + name)
        self._save_body(dest, int(self.headers.get("Content-Length") or 0))
        self._send(200, api_load({"source": dest, "cookies": None}))

    def _upload_watermark(self):
        name = os.path.basename(unquote(self.headers.get("X-Filename") or "logo.png"))
        name = re.sub(r"[^\w\-. ]+", "_", name) or "logo.png"
        size = int(self.headers.get("Content-Length") or 0)
        if not name.lower().endswith(clipper.IMAGE_EXTS):
            raise clipper.ClipperError("choose an image file (png, jpg, webp or bmp)")
        if size > 20 * 1024 * 1024:
            raise clipper.ClipperError("that image is over 20 MB, please use a smaller logo")
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        tmp = os.path.join(UPLOAD_DIR, "wm_" + uuid.uuid4().hex[:8] + "_" + name)
        self._save_body(tmp, size)
        try:
            clipper.check_watermark(tmp)
        except clipper.ClipperError:
            os.remove(tmp)
            raise clipper.ClipperError(f"can't read {name} (is it a valid image?)")
        try:
            saved = save_logo(tmp, name)                # keep it in the logos folder for next time
        finally:
            os.remove(tmp)
        item = next(i for i in scan_logos() if i["name"] == saved)
        self._send(200, item)


# --------------------------------------------------------------------------
# page
# --------------------------------------------------------------------------

PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Clipper</title>
<style>
:root{--bg:#0f1115;--card:#171a21;--line:#262b36;--text:#e8eaf0;--mute:#8b93a7;--acc:#6ee7b7;--acc2:#38bdf8;--bad:#f87171;--warn:#fbbf24}
@media (prefers-color-scheme:light){:root{--bg:#f4f5f8;--card:#fff;--line:#dfe2ea;--text:#171a21;--mute:#5d667a;--acc:#059669;--acc2:#0284c7;--bad:#dc2626;--warn:#b45309}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:1100px;margin:0 auto;padding:20px 16px 60px}
h1{font-size:20px;margin:0 0 4px}.sub{color:var(--mute);margin:0 0 18px}.ver{color:var(--mute);font-size:12px;font-weight:400;margin-left:6px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin-bottom:16px}
.card h2{font-size:13px;letter-spacing:.06em;text-transform:uppercase;color:var(--mute);margin:0 0 12px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.row+.row{margin-top:12px}
input,select,textarea{background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:9px 10px;font:inherit;min-width:0}
input:focus,select:focus,textarea:focus{outline:2px solid var(--acc2);outline-offset:0}
button{background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:9px 13px;font:inherit;cursor:pointer}
button:hover{border-color:var(--acc2)}button:disabled{opacity:.5;cursor:default}
button.pri{background:var(--acc);color:#04130c;border-color:var(--acc);font-weight:600}
button.sm{padding:6px 9px;font-size:13px}
.grow{flex:1;min-width:200px}
.drop{border:2px dashed var(--line);border-radius:10px;padding:14px;text-align:center;color:var(--mute);margin-top:10px}
.drop.over{border-color:var(--acc);color:var(--text)}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}@media(max-width:860px){.grid{grid-template-columns:1fr}}
.player{background:#000;border-radius:10px;overflow:hidden;aspect-ratio:16/9;position:relative}
.player video,.player iframe,.player #yt{width:100%;height:100%;border:0;display:block}
.nov{display:flex;align-items:center;justify-content:center;height:100%;color:#777;font-size:14px;text-align:center;padding:12px}
.clip{display:grid;grid-template-columns:auto 72px 72px minmax(60px,1fr) auto;gap:6px;align-items:center;margin-bottom:8px}
.clip input{width:100%}.clip .n{color:var(--mute);width:18px;text-align:right}
.clip .acts{display:flex;gap:4px}
.msg{margin:8px 0 0;font-size:13px;color:var(--mute);white-space:pre-line}.err{color:var(--bad)}
pre{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:10px;margin:10px 0 0;max-height:150px;overflow:auto;font-size:12.5px;white-space:pre-wrap}
.results{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:12px;margin-top:12px}
.res{border:1px solid var(--line);border-radius:10px;overflow:hidden;background:var(--bg)}
.res.joined{border-color:var(--acc)}
.res video{width:100%;display:block;background:#000;max-height:300px}
.res div{padding:8px 10px;font-size:12.5px;display:flex;justify-content:space-between;gap:8px;align-items:center}
.res a{color:var(--acc2);text-decoration:none;white-space:nowrap}.res span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.title{margin:10px 0 0;font-weight:600}
label.k,.k{color:var(--mute);font-size:13px}
kbd{border:1px solid var(--line);border-bottom-width:2px;border-radius:5px;padding:0 5px;font-size:12px}
[hidden]{display:none!important}
input[type=range]{padding:0;width:110px;vertical-align:middle;accent-color:var(--acc);border:0;background:none}
output{color:var(--text);font-size:13px;display:inline-block;min-width:36px}
#wmprev{position:absolute;pointer-events:none;object-fit:contain;z-index:3}
#cropprev{position:absolute;pointer-events:none;border:2px dashed rgba(255,255,255,.8);box-shadow:0 0 0 9999px rgba(0,0,0,.5);z-index:2}
.banner{border:1px solid var(--warn);background:color-mix(in srgb,var(--warn) 14%,transparent);border-radius:10px;padding:10px 12px;margin-bottom:16px;font-size:14px}
.banner .row{margin-top:8px}
details.adv{margin-top:10px}details.adv summary{cursor:pointer;color:var(--mute);font-size:13px}
details.adv .row{margin-top:8px}
.logos{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.lg{position:relative}
.lgpick{padding:3px;width:68px;height:40px;display:flex;align-items:center;justify-content:center;background:repeating-conic-gradient(#8884 0 25%,transparent 0 50%) 50%/10px 10px}
.lgpick img{max-width:100%;max-height:100%;object-fit:contain}
.lgpick.on{border-color:var(--acc);box-shadow:0 0 0 2px var(--acc)}
.lgdel{position:absolute;top:-7px;right:-7px;width:20px;height:20px;border-radius:50%;padding:0;font-size:12px;line-height:1;display:none}
.lg:hover .lgdel,.lg:focus-within .lgdel{display:block}
.bar{height:8px;border-radius:99px;background:var(--line);overflow:hidden;margin-top:12px}
.bar i{display:block;height:100%;width:0;background:var(--acc);transition:width .4s}
dialog{background:var(--card);color:var(--text);border:1px solid var(--line);border-radius:12px;padding:16px;width:min(560px,92vw)}
dialog::backdrop{background:rgba(0,0,0,.55)}
dialog textarea{width:100%;height:210px;font:13px/1.45 ui-monospace,Menlo,Consolas,monospace;resize:vertical}
dialog h3{margin:0 0 6px;font-size:16px}
footer{color:var(--mute);font-size:12px;text-align:center;margin-top:8px}
footer button{font-size:12px;padding:3px 8px}
</style></head><body><main>
<h1>Clipper <span class="ver">v{{VERSION}}</span></h1><p class="sub">Local clipping tool. Everything runs on this computer.</p>

<div class="banner" id="banner" hidden><span id="bannertxt"></span>
  <div class="row"><button class="sm" id="bannerupd" hidden>Update yt-dlp</button><span class="msg" id="bannermsg" style="margin:0"></span></div></div>

<div class="card"><h2>1 · Source</h2>
  <div class="row"><input id="src" class="grow" placeholder="YouTube link, or full path of a video file on this computer" autocomplete="off">
  <button class="pri" id="load">Load</button></div>
  <div class="drop" id="drop">…or drop a video file here / <a href="#" id="pick">choose a file</a><input type="file" id="file" accept="video/*,audio/*" hidden></div>
  <details class="adv"><summary>Having sign-in or bot errors with YouTube?</summary>
    <div class="row"><label class="k">Use my browser's login
      <select id="cookies"><option value="">No</option><option>chrome</option><option>edge</option><option>firefox</option><option>brave</option><option>opera</option><option>vivaldi</option><option>safari</option></select></label>
      <button class="sm" id="upd">Update yt-dlp</button><span class="msg" id="updmsg" style="margin:0"></span></div>
    <div class="msg">yt-dlp reads the YouTube login of that browser, on this computer only. Close the browser first if it complains the cookies are locked.</div></details>
  <div class="msg" id="loadmsg"></div><div class="title" id="vtitle"></div>
</div>

<div class="grid">
  <div class="card"><h2>2 · Preview &amp; mark</h2>
    <div class="player" id="player"><div class="nov">Load a video to preview it here</div></div>
    <div class="row" style="margin-top:10px">
      <button id="markin" disabled>Mark start <kbd>I</kbd></button>
      <button id="markout" disabled>Mark end <kbd>O</kbd></button>
      <span class="msg" id="now" style="margin:0"></span>
    </div>
  </div>

  <div class="card"><h2>3 · Clips</h2>
    <div id="clips"></div>
    <div class="row"><button class="sm" id="addrow">+ Add clip</button><button class="sm" id="paste">Paste timestamps / chapters</button><button class="sm" id="chapters" hidden>Use video chapters</button><button class="sm" id="clear">Clear</button></div>
    <div class="row" style="margin-top:12px;padding-top:12px;border-top:1px solid var(--line)">
      <button class="sm" id="auto" disabled>✨ Auto-find highlights</button>
      <label class="k">count <input id="acount" type="number" value="3" min="1" max="20" style="width:56px"></label>
      <label class="k">secs <input id="alen" type="number" value="30" min="3" max="600" style="width:64px"></label>
    </div>
    <div class="msg" id="automsg"></div>
  </div>
</div>

<div class="card" id="export"><h2>4 · Export</h2>
  <div class="row">
    <label class="k">Format <select id="vert"><option value="">Original</option><option value="crop">Reframe: crop to fit</option><option value="blur">Reframe: blurred background</option></select></label>
    <label class="k" id="aspwrap">Shape <select id="aspect"><option value="9:16">9:16 · Reels, Shorts, TikTok</option><option value="4:5">4:5 · Facebook / Instagram feed</option><option value="1:1">1:1 · Square</option></select></label>
    <label class="k" id="cropwrap">Crop position <input type="range" id="cropx" min="0" max="100" value="50"> <output id="cropxv">centre</output></label>
  </div>
  <div class="row">
    <label class="k">Quality <select id="crf"><option value="18">High (bigger files)</option><option value="20" selected>Balanced</option><option value="24">Smaller files</option></select></label>
    <label class="k" id="qwrap">YouTube resolution <select id="qual"><option>480</option><option selected>720</option><option>1080</option><option>1440</option><option>2160</option></select></label>
    <label class="k" id="fastwrap"><input type="checkbox" id="fast"> fast cut (instant, snaps to keyframes)</label>
    <label class="k"><input type="checkbox" id="join"> also join all clips into one video</label>
  </div>
  <div class="row">
    <span class="k">Watermark</span>
    <button class="sm" id="wmpick">Choose image…</button>
    <input type="file" id="wmfile" accept="image/png,image/jpeg,image/webp,image/bmp,.png,.jpg,.jpeg,.webp,.bmp" hidden>
    <span class="logos" id="logos"></span>
    <button class="sm" id="wmclear" hidden>No watermark</button>
  </div>
  <div class="row" id="wmopts" hidden>
    <label class="k">Corner <select id="wmpos"><option value="bl">Bottom left</option><option value="br">Bottom right</option><option value="tl">Top left</option><option value="tr">Top right</option></select></label>
    <label class="k">Size <input type="range" id="wmsize" min="5" max="30" value="12"> <output id="wmsizev">12%</output></label>
    <label class="k">Opacity <input type="range" id="wmop" min="10" max="100" value="100"> <output id="wmopv">100%</output></label>
  </div>
  <div class="msg" id="wmmsg"></div>
  <div class="row" style="margin-top:14px"><button class="pri" id="cut" disabled>Cut clips</button><button id="cancel" hidden>Cancel</button><span class="msg" id="cutmsg" style="margin:0"></span></div>
  <div class="bar" id="bar" hidden><i id="barfill"></i></div>
  <pre id="log" hidden></pre>
  <div class="results" id="results"></div>
  <div class="row" id="afterrow" hidden><button class="sm" id="openfolder">Open clips folder</button></div>
</div>
<footer>Clipper v{{VERSION}} · runs only on this computer · saved logos are kept in the "logos" folder next to the tool</footer>
</main>

<dialog id="pastedlg">
  <h3>Paste timestamps or chapters</h3>
  <div class="msg" style="margin:0 0 8px">One per line. Use ranges like <code>1:30-2:10 funny moment</code>, or chapters copied from a YouTube description like <code>0:00 Intro</code>. A chapter runs until the next one starts.</div>
  <textarea id="pastetxt" placeholder="0:00 Intro&#10;1:23 The setup&#10;5:00 Big reveal&#10;&#10;or&#10;&#10;1:30-2:10 funny moment"></textarea>
  <div class="msg err" id="pastemsg"></div>
  <div class="row" style="margin-top:10px;justify-content:flex-end"><button id="pastecancel">Cancel</button><button class="pri" id="pasteok">Add clips</button></div>
</dialog>

<script>
const $=id=>document.getElementById(id);
const el=(tag,props,...kids)=>{const e=document.createElement(tag);Object.assign(e,props||{});kids.forEach(k=>e.append(k));return e;};
let S={kind:null,source:null,duration:0,yt:null,vid:null,chapters:[]};
let rows=[],WM=null,LOGOS=[],JOB=null,shown=0;

const store={
  get(){try{return JSON.parse(localStorage.getItem('clipper.v1')||'{}');}catch(e){return {};}},
  set(o){try{localStorage.setItem('clipper.v1',JSON.stringify(Object.assign(store.get(),o)));}catch(e){}}
};
const fmt=t=>{t=Math.max(0,t);const h=Math.floor(t/3600),m=Math.floor(t%3600/60);let s=t%60;
  s=(Math.abs(s-Math.round(s))<0.05)?String(Math.round(s)):s.toFixed(1);if(s.split('.')[0].length<2)s='0'+s;
  return (h?h+':'+String(m).padStart(2,'0'):m)+':'+s;};
const api=async(url,body)=>{const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});
  const j=await r.json();if(!r.ok)throw new Error(j.error||'request failed');return j;};
const getj=async url=>{const r=await fetch(url);const j=await r.json();if(!r.ok)throw new Error(j.error||'request failed');return j;};
const setMsg=(id,text,bad)=>{const e=$(id);e.className='msg'+(bad?' err':'');e.textContent=text;};

/* ---------- time + line parsing (same rules as clipper.py) ---------- */
function parseT(s){s=String(s).trim().toLowerCase();let m=s.match(/^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s?)?$/);
  if(m&&/[hms]/.test(s))return (+m[1]||0)*3600+(+m[2]||0)*60+(+m[3]||0);
  const p=s.split(':').map(x=>x.trim()===''?NaN:Number(x));if(!p.length||p.length>3||p.some(x=>isNaN(x)||x<0))return NaN;return p.reduce((t,x)=>t*60+x,0);}
const RANGE_RE=/^(\S+?)\s*(?:-|–|—|to|\s)\s*(\S+?)(?:\s+(.*))?$/;
const CHAPTER_RE=/^\[?((?:\d{1,2}:)?\d{1,2}:\d{2}(?:\.\d+)?)\]?\s*(?:[-–—:|)]\s*)?(.*)$/;
function asRange(line){const m=line.match(RANGE_RE);if(!m)return null;const a=parseT(m[1]),b=parseT(m[2]);
  if(isNaN(a)||isNaN(b))return null;if(m[1].includes(':')&&/^\d+(\.\d+)?$/.test(m[2]))return null;
  return {sa:m[1],sb:m[2],a,b,label:(m[3]||'').trim()};}
function parseLines(text,total){
  const items=[],errors=[];
  text.split('\n').forEach(raw=>{const line=raw.split('#')[0].trim();if(!line)return;
    const r=asRange(line);
    if(r){if(r.b<=r.a)errors.push('"'+line+'": end must be after start');else items.push({kind:'range',r});return;}
    const m=line.match(CHAPTER_RE);
    if(m){items.push({kind:'chapter',start:parseT(m[1]),label:m[2].trim()});return;}
    errors.push('can\'t read "'+line+'"');});
  const chs=items.filter(i=>i.kind==='chapter'),out=[];
  chs.forEach((c,k)=>{c.end=k+1<chs.length?chs[k+1].start:(total||null);});
  items.forEach(it=>{
    if(it.kind==='range'){out.push({start:it.r.sa,end:it.r.sb,label:it.r.label});return;}
    if(it.end==null){errors.push('the last chapter "'+it.label+'" needs an end time (the video length isn\'t known). Write it like 12:30-15:00 '+it.label);return;}
    if(it.end<=it.start){errors.push('chapter "'+(it.label||fmt(it.start))+'" at '+fmt(it.start)+' must end after it starts (are they in order?)');return;}
    out.push({start:fmt(it.start),end:fmt(it.end),label:it.label});});
  return {rows:out,errors};
}

/* ---------- clip rows ---------- */
function render(){
  const box=$('clips');box.replaceChildren();
  if(!rows.length)box.append(el('div',{className:'msg',textContent:'No clips yet. Use Mark start / Mark end while the video plays, paste timestamps, or add one by hand.'}));
  rows.forEach((r,i)=>{
    const a=el('input',{placeholder:'start',value:r.start,oninput:()=>{r.start=a.value;}});
    const b=el('input',{placeholder:'end',value:r.end,oninput:()=>{r.end=b.value;}});
    const c=el('input',{placeholder:'label',value:r.label,oninput:()=>{r.label=c.value;}});
    const play=el('button',{className:'sm',title:'Play from start',textContent:'▶',onclick:()=>seek(parseT(r.start))});
    const del=el('button',{className:'sm',title:'Remove',textContent:'✕',onclick:()=>{rows.splice(i,1);render();}});
    box.append(el('div',{className:'clip'},el('span',{className:'n',textContent:String(i+1)}),a,b,c,el('div',{className:'acts'},play,del)));
  });
  $('cut').disabled=!(S.source&&rows.length)||!!JOB;
  $('chapters').hidden=!(S.chapters&&S.chapters.length);
  if(!$('chapters').hidden)$('chapters').textContent='Use video chapters ('+S.chapters.length+')';
}
const addRow=(start='',end='',label='')=>{rows.push({start:String(start),end:String(end),label});render();};
$('addrow').onclick=()=>addRow();
$('clear').onclick=()=>{rows=[];render();};
$('chapters').onclick=()=>{S.chapters.forEach(c=>rows.push({start:fmt(c.start),end:fmt(c.end),label:c.title||''}));render();};
$('paste').onclick=()=>{$('pastemsg').textContent='';$('pastedlg').showModal();$('pastetxt').focus();};
$('pastecancel').onclick=()=>$('pastedlg').close();
$('pasteok').onclick=()=>{
  const {rows:got,errors}=parseLines($('pastetxt').value,S.duration||null);
  got.forEach(r=>rows.push({start:r.start,end:r.end,label:r.label}));render();
  if(errors.length){$('pastemsg').textContent=(got.length?got.length+' clip(s) added. ':'')+'Skipped:\n'+errors.join('\n');
    if(got.length)$('pastetxt').value='';return;}
  $('pastetxt').value='';$('pastedlg').close();
};

/* ---------- player ---------- */
const now=()=>S.kind==='file'&&S.vid?S.vid.currentTime:(S.yt&&S.yt.getCurrentTime?S.yt.getCurrentTime():0);
function seek(t){if(isNaN(t))return;if(S.kind==='file'&&S.vid){S.vid.currentTime=t;S.vid.play();}else if(S.yt&&S.yt.seekTo){S.yt.seekTo(t,true);S.yt.playVideo();}}
function markIn(){if(!S.source)return;addRow(fmt(now()),'','');}
function markOut(){if(!S.source)return;if(!rows.length)return;
  let r=[...rows].reverse().find(x=>!x.end)||rows[rows.length-1];r.end=fmt(now());render();}
$('markin').onclick=markIn;$('markout').onclick=markOut;
document.addEventListener('keydown',e=>{if(/INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName)||$('pastedlg').open)return;
  if(e.key==='i'||e.key==='I')markIn();if(e.key==='o'||e.key==='O')markOut();});
setInterval(()=>{if(S.source&&!(document.hidden))$('now').textContent='at '+fmt(now());},300);

let ytReady=null;
function loadYT(){if(ytReady)return ytReady;ytReady=new Promise((res,rej)=>{
  window.onYouTubeIframeAPIReady=()=>res();const s=document.createElement('script');
  s.src='https://www.youtube.com/iframe_api';s.onerror=()=>rej();document.head.appendChild(s);
  setTimeout(()=>rej(),8000);});return ytReady;}

async function showPlayer(info){
  const p=$('player');p.innerHTML='';S.yt=null;S.vid=null;
  if(info.kind==='file'){
    const v=document.createElement('video');v.controls=true;v.src=info.mediaUrl;v.preload='metadata';v.onloadedmetadata=layoutPreview;p.appendChild(v);S.vid=v;
  }else if(info.videoId){
    p.innerHTML='<div id="yt"></div>';
    try{await loadYT();S.yt=new YT.Player('yt',{videoId:info.videoId,playerVars:{rel:0,modestbranding:1},events:{onReady:layoutPreview}});}
    catch(e){p.innerHTML='<div class="nov">Could not load the YouTube preview (offline?).<br>You can still type timestamps and cut clips.</div>';}
  }else p.innerHTML='<div class="nov">No preview for this link. You can still type timestamps.</div>';
  layoutPreview();
}

/* ---------- load ---------- */
async function afterLoad(info){
  S.kind=info.kind;S.source=info.source;S.duration=info.duration;S.chapters=info.chapters||[];
  $('vtitle').textContent=(info.title||'')+(info.duration?'  ·  '+fmt(info.duration):'');
  setMsg('loadmsg',info.kind==='youtube'&&info.hasHeatmap?'This video has a "Most replayed" graph, so auto-highlights will be quick.':'');
  $('markin').disabled=$('markout').disabled=$('auto').disabled=false;
  $('qwrap').style.opacity=info.kind==='youtube'?1:.4;
  await showPlayer(info);syncControls();render();
}
async function doLoad(){
  const v=$('src').value.trim();if(!v)return;
  $('load').disabled=true;setMsg('loadmsg','Loading…');
  try{await afterLoad(await api('/api/load',{source:v,cookies:$('cookies').value}));}
  catch(e){setMsg('loadmsg',e.message,true);}
  $('load').disabled=false;
}
$('load').onclick=doLoad;$('src').onkeydown=e=>{if(e.key==='Enter')doLoad();};
async function upload(f){
  setMsg('loadmsg','Uploading '+f.name+'… (stays on this computer)');
  try{const r=await fetch('/api/upload',{method:'POST',headers:{'X-Filename':encodeURIComponent(f.name)},body:f});
    const j=await r.json();if(!r.ok)throw new Error(j.error);$('src').value=j.source;await afterLoad(j);setMsg('loadmsg','');}
  catch(e){setMsg('loadmsg',e.message,true);}
}
$('pick').onclick=e=>{e.preventDefault();$('file').click();};
$('file').onchange=e=>{if(e.target.files[0])upload(e.target.files[0]);};
['dragenter','dragover'].forEach(n=>$('drop').addEventListener(n,e=>{e.preventDefault();$('drop').classList.add('over');}));
['dragleave','drop'].forEach(n=>$('drop').addEventListener(n,e=>{e.preventDefault();$('drop').classList.remove('over');}));
$('drop').addEventListener('drop',e=>{if(e.dataTransfer.files[0])upload(e.dataTransfer.files[0]);});

/* ---------- jobs ---------- */
async function poll(id,onTick){
  while(true){
    const j=await getj('/api/jobs/'+id);onTick(j);
    if(j.status==='done'||j.status==='error'||j.status==='cancelled')return j;
    await new Promise(r=>setTimeout(r,700));
  }
}
$('auto').onclick=async()=>{
  $('auto').disabled=true;setMsg('automsg','Analysing…');
  try{
    const {job}=await api('/api/auto',{source:S.source,count:$('acount').value,length:$('alen').value,cookies:$('cookies').value});
    const j=await poll(job,j=>{if(j.log.length)$('automsg').textContent=j.log[j.log.length-1];});
    if(j.status==='error')throw new Error(j.error);
    j.ranges.forEach(r=>addRow(fmt(r.start),fmt(r.end),r.label));
    setMsg('automsg',j.log[j.log.length-1]+' Added to the list. Adjust, then cut.');
  }catch(e){setMsg('automsg',e.message,true);}
  $('auto').disabled=false;
};

function setBusy(b){
  $('cut').disabled=b||!(S.source&&rows.length);$('cancel').hidden=!b;$('cancel').disabled=false;
  $('bar').hidden=!b&&$('bar').hidden;
}
function tick(j){
  $('log').textContent=j.log.join('\n');$('log').scrollTop=1e9;
  const total=j.total||rows.length||1;
  let frac=(j.done+(j.stage==='clip'?0.5:0))/total;if(j.stage==='join')frac=0.97;
  $('barfill').style.width=Math.min(100,Math.round(frac*100))+'%';
  if(j.stage==='clip')setMsg('cutmsg','Cutting clip '+j.current+' of '+total+'…');
  else if(j.stage==='join')setMsg('cutmsg','Joining clips…');
  const box=$('results');
  while(shown<j.outputs.length){const o=j.outputs[shown++];
    box.append(el('div',{className:'res'+(o.joined?' joined':'')},
      el('video',{controls:true,preload:'metadata',src:o.url}),
      el('div',{},el('span',{title:o.name,textContent:(o.joined?'★ Joined · ':'')+o.name}),el('a',{href:o.url+'?dl=1',textContent:'Download'}))));}
}
$('cut').onclick=async()=>{
  const bad=rows.findIndex(r=>isNaN(parseT(r.start))||isNaN(parseT(r.end))||parseT(r.end)<=parseT(r.start));
  if(bad>=0){setMsg('cutmsg','Clip '+(bad+1)+': check the start/end times (end must be after start).',true);return;}
  $('results').replaceChildren();shown=0;$('afterrow').hidden=true;$('log').hidden=false;$('log').textContent='';
  $('bar').hidden=false;$('barfill').style.width='0%';JOB='pending';setBusy(true);setMsg('cutmsg','Starting…');
  const body={source:S.source,ranges:rows,reframe:$('vert').value,aspect:$('aspect').value,cropX:+$('cropx').value,
    quality:$('qual').value,crf:$('crf').value,fast:$('fast').checked&&!$('fast').disabled,join:$('join').checked,cookies:$('cookies').value,
    watermark:WM?{id:WM.id,size:+$('wmsize').value,opacity:+$('wmop').value,pos:$('wmpos').value}:null};
  try{
    const {job}=await api('/api/clip',body);JOB=job;
    const j=await poll(job,tick);
    if(j.status==='error')throw new Error(j.error);
    const n=j.outputs.filter(o=>!o.joined).length;
    setMsg('cutmsg',j.status==='cancelled'?'Cancelled. '+n+' clip(s) were finished before you stopped.':'Done. '+n+' clip(s) saved in the clips folder.');
    $('barfill').style.width=j.status==='cancelled'?$('barfill').style.width:'100%';
    $('afterrow').hidden=!j.outputs.length;
  }catch(e){setMsg('cutmsg',e.message,true);$('afterrow').hidden=!shown;}
  JOB=null;setBusy(false);$('bar').hidden=false;
};
$('cancel').onclick=async()=>{if(!JOB||JOB==='pending')return;$('cancel').disabled=true;setMsg('cutmsg','Cancelling…');try{await api('/api/jobs/'+JOB+'/cancel');}catch(e){}};
$('openfolder').onclick=async()=>{try{await api('/api/open-folder');}catch(e){setMsg('cutmsg',e.message,true);}};

/* ---------- export controls, saved settings ---------- */
function syncControls(){
  const mode=$('vert').value;
  $('aspwrap').hidden=!mode;$('cropwrap').hidden=mode!=='crop';
  const x=+$('cropx').value;$('cropxv').textContent=x===50?'centre':(x<50?(50-x)*2+'% left':(x-50)*2+'% right');
  const forced=!!(mode||WM||$('join').checked);
  $('fast').disabled=forced;$('fastwrap').style.opacity=(forced||S.kind==='youtube')?.4:1;
  $('fastwrap').title=forced?'Not available: reframing, watermark and joining need the clips re-encoded':'';
  $('wmopts').hidden=!WM;$('wmclear').hidden=!WM;
  $('wmsizev').textContent=$('wmsize').value+'%';$('wmopv').textContent=$('wmop').value+'%';
  wmNote();layoutPreview();
}
const SETTING_IDS=['vert','aspect','cropx','crf','qual','join','wmpos','wmsize','wmop','cookies'];
function saveSettings(){const o={};SETTING_IDS.forEach(id=>{const e=$(id);o[id]=e.type==='checkbox'?e.checked:e.value;});o.logo=WM?WM.name:null;store.set({s:o});}
function loadSettings(){const o=store.get().s||{};SETTING_IDS.forEach(id=>{if(!(id in o))return;const e=$(id);if(e.type==='checkbox')e.checked=!!o[id];else e.value=o[id];});return o;}
$('export').addEventListener('input',()=>{syncControls();saveSettings();});
$('cookies').addEventListener('input',saveSettings);

function wmNote(){
  const m=$('vert').value;
  $('wmmsg').className='msg';
  $('wmmsg').textContent=!WM?'Optional. Choose a logo from your computer; it is saved here so you can pick it again next time. A PNG with a transparent background looks best.'
    :m==='blur'?'In blurred-background mode the logo sits in the corner of the whole frame (over the blur), so there is no live preview.'
    :m==='crop'?'The dashed box is the part of the video that is kept. The logo is placed inside it.'
    :'Live preview on the player. The real size is worked out from each video\'s own resolution when you cut.';
}

/* ---------- live preview over the player: crop window + logo (same rules as clipper.py) ---------- */
function layoutPreview(){
  const p=$('player');let e=$('wmprev'),f=$('cropprev');
  const hide=()=>{if(e)e.hidden=true;if(f)f.hidden=true;};
  const mode=$('vert').value;
  if(!S.source||mode==='blur'||!p.querySelector('video,iframe'))return hide();
  if(!e){e=document.createElement('img');e.id='wmprev';e.alt='';p.appendChild(e);}
  if(!f){f=document.createElement('div');f.id='cropprev';p.appendChild(f);}
  const cw=p.clientWidth,ch=p.clientHeight;
  let ar=16/9;if(S.kind==='file'&&S.vid&&S.vid.videoWidth)ar=S.vid.videoWidth/S.vid.videoHeight;
  let vw=cw,vh=cw/ar;if(vh>ch){vh=ch;vw=ch*ar;}              // where the picture sits inside the player
  const x0=(cw-vw)/2,y0=(ch-vh)/2;
  let rx=x0,ry=y0,rw=vw,rh=vh;                                // the part of the picture that is exported
  if(mode==='crop'){
    const [aw,ah]=$('aspect').value.split(':').map(Number),A=aw/ah;
    rw=Math.min(vw,vh*A);rh=Math.min(vh,vw/A);
    rx=x0+(vw-rw)*(+$('cropx').value)/100;ry=y0+(vh-rh)/2;
    f.style.cssText='left:'+rx+'px;top:'+ry+'px;width:'+rw+'px;height:'+rh+'px';f.hidden=false;
  }else f.hidden=true;
  if(!WM){e.hidden=true;return;}
  if(e.getAttribute('src')!==WM.url)e.src=WM.url;
  let w=rw*(+$('wmsize').value)/100,h=w*WM.height/WM.width;
  const cap=rh*0.25;if(h>cap){w*=cap/h;h=cap;}
  const m=rw*0.03,pos=$('wmpos').value;
  const left=pos[1]==='l'?rx+m:rx+rw-m-w,top=pos[0]==='t'?ry+m:ry+rh-m-h;
  e.style.cssText='left:'+left+'px;top:'+top+'px;width:'+w+'px;height:'+h+'px;opacity:'+($('wmop').value/100)+';object-position:'+(pos[1]==='l'?'left':'right')+' '+(pos[0]==='t'?'top':'bottom');
  e.hidden=false;
}
new ResizeObserver(layoutPreview).observe($('player'));

/* ---------- saved logos ---------- */
function renderLogos(){
  const box=$('logos');box.replaceChildren();
  LOGOS.forEach(L=>{
    const on=WM&&WM.id===L.id;
    box.append(el('span',{className:'lg'},
      el('button',{className:'lgpick'+(on?' on':''),title:L.name+' · '+L.width+'×'+L.height,onclick:()=>selectLogo(on?null:L)},el('img',{src:L.url,alt:L.name})),
      el('button',{className:'lgdel',title:'Delete this saved logo',textContent:'×',onclick:async()=>{
        if(!confirm('Delete the saved logo "'+L.name+'"?'))return;
        try{await api('/api/logos/delete',{id:L.id});if(WM&&WM.id===L.id)WM=null;await refreshLogos();syncControls();saveSettings();}catch(e){setMsg('wmmsg',e.message,true);}}})));
  });
}
async function refreshLogos(){try{LOGOS=await getj('/api/logos');}catch(e){LOGOS=[];}renderLogos();}
function selectLogo(L){WM=L;renderLogos();syncControls();saveSettings();}
$('wmclear').onclick=()=>selectLogo(null);
$('wmpick').onclick=()=>$('wmfile').click();
$('wmfile').onchange=async e=>{
  const f=e.target.files[0];e.target.value='';if(!f)return;
  setMsg('wmmsg','Loading '+f.name+'…');
  try{
    const r=await fetch('/api/upload-watermark',{method:'POST',headers:{'X-Filename':encodeURIComponent(f.name)},body:f});
    const j=await r.json();if(!r.ok)throw new Error(j.error||'could not use that image');
    await refreshLogos();selectLogo(LOGOS.find(l=>l.id===j.id)||j);
  }catch(err){setMsg('wmmsg',err.message,true);}
};

/* ---------- health + yt-dlp update ---------- */
async function health(){
  try{
    const h=await getj('/api/health');const msgs=[];let upd=false;
    if(!h.ffmpeg||!h.ffprobe)msgs.push('ffmpeg was not found, so nothing can be cut. Install it (see the README), then restart Clipper.');
    if(!h.ytdlp){msgs.push('yt-dlp is not installed, so YouTube links will not work (local files still do).');upd=true;}
    else if(h.ytdlp_age_days!=null&&h.ytdlp_age_days>45){msgs.push('yt-dlp is '+h.ytdlp_age_days+' days old. YouTube changes often, and updating fixes most download errors.');upd=true;}
    $('banner').hidden=!msgs.length;$('bannertxt').textContent=msgs.join(' ');$('bannerupd').hidden=!upd;
  }catch(e){}
}
async function updateYtdlp(msgId,btns){
  btns.forEach(b=>b.disabled=true);setMsg(msgId,'Updating… this can take a minute.');
  try{const {job}=await api('/api/update-ytdlp');const j=await poll(job,()=>{});
    if(j.status==='error')throw new Error(j.error);setMsg(msgId,j.log[j.log.length-1]||'Updated.');await health();}
  catch(e){setMsg(msgId,e.message,true);}
  btns.forEach(b=>b.disabled=false);
}
$('upd').onclick=()=>updateYtdlp('updmsg',[$('upd'),$('bannerupd')]);
$('bannerupd').onclick=()=>updateYtdlp('bannermsg',[$('upd'),$('bannerupd')]);

/* ---------- start ---------- */
(async function init(){
  const s=loadSettings();syncControls();render();
  await refreshLogos();
  if(s.logo){const L=LOGOS.find(l=>l.name===s.logo);if(L)selectLogo(L);}
  health();
})();
</script></body></html>
"""


def main():
    global PORT, OUT_DIR, LOGO_DIR
    p = argparse.ArgumentParser(description="Clipper web UI (local)")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("-o", "--out", default="clips", help="folder for finished clips (default: clips)")
    p.add_argument("--logos", default=LOGO_DIR, help="folder for saved watermark images (default: logos)")
    p.add_argument("--no-browser", action="store_true", help="don't open the browser automatically")
    p.add_argument("--version", action="version", version=f"clipper {clipper.__version__}")
    a = p.parse_args()
    PORT, OUT_DIR, LOGO_DIR = a.port, os.path.abspath(a.out), os.path.abspath(a.logos)
    os.makedirs(OUT_DIR, exist_ok=True)
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        sys.exit(f"port {PORT} is busy. Try: python webui.py --port 8800")
    url = f"http://127.0.0.1:{PORT}"
    print(f"Clipper {clipper.__version__} is running at {url}   (Ctrl+C to stop)\nClips are saved in: {OUT_DIR}")
    if not a.no_browser:
        import webbrowser
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
    finally:
        shutil.rmtree(UPLOAD_DIR, ignore_errors=True)


if __name__ == "__main__":
    main()
