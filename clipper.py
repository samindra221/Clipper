#!/usr/bin/env python3
"""
clipper - a small, local, lightweight video clipping tool.

Works on a YouTube link or a local video file.

  clip     cut clips from timestamps or chapter lists
  auto     "AI" highlight finder: picks the best moments automatically
           (YouTube "Most replayed" heatmap, or audio loudness as a fallback)
  doctor   check that ffmpeg and yt-dlp are installed and up to date

Needs: python 3.9+, ffmpeg, yt-dlp (pip install yt-dlp). Nothing else.
"""
__version__ = "1.1.0"

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

# --------------------------------------------------------------------------
# errors, logging, running programs
# --------------------------------------------------------------------------


class ClipperError(Exception):
    """Raised for any user-facing failure (CLI prints it, web UI shows it)."""


class Cancelled(ClipperError):
    """Raised when the user pressed Cancel."""


def die(msg):
    raise ClipperError(msg)


def log(msg):
    """Progress output. The web UI replaces this to capture messages."""
    print(msg)


_procs = set()                  # running ffmpeg / yt-dlp processes, so Cancel can stop them
_cancel = threading.Event()


def cancel_all():
    """Stop whatever is running and make the current job fail with Cancelled."""
    _cancel.set()
    for p in list(_procs):
        try:
            p.kill()
        except Exception:
            pass


def reset_cancel():
    _cancel.clear()


# Plain-language explanations for the failures people actually hit. First match wins.
HINTS = [
    (r"not a bot|sign in to confirm|confirm your age|login required|cookies.{0,40}(authenticat|required)",
     "YouTube is asking for a sign-in check. Pick your browser under \"Having sign-in or bot errors?\" "
     "(command line: --cookies-from-browser chrome), and update yt-dlp."),
    (r"private video",
     "This video is private, so it can't be downloaded."),
    (r"members.only|join this channel",
     "This video is for channel members only. Try \"Use my browser login\" with a browser that is signed in."),
    (r"not made this video available in your country|geo.?restrict",
     "This video is blocked in your country."),
    (r"video unavailable|this video is not available|has been removed|account.{0,30}terminated|no longer available",
     "This video is unavailable (removed, private or blocked)."),
    (r"premieres in|live event will begin|this live event",
     "This is an upcoming live stream or premiere. Try again after it starts."),
    (r"http error 403|403: forbidden",
     "YouTube refused the download (HTTP 403). Updating yt-dlp usually fixes this."),
    (r"requested format is not available|no video formats found",
     "That quality isn't available for this video. Try a different YouTube quality, and update yt-dlp."),
    (r"unsupported url",
     "That link isn't supported. Paste a normal video link."),
    (r"getaddrinfo|name resolution|timed out|connection (?:reset|refused|aborted)|network is unreachable|"
     r"unable to download (?:webpage|json)|urlopen error",
     "Can't reach the site. Check your internet connection and try again."),
    (r"externally.managed.environment",
     "Python won't let pip change this install. Use a virtual environment (start.sh does this for you)."),
    (r"invalid data found when processing input|moov atom not found",
     "That file doesn't look like a valid video, or it is damaged."),
    (r"no such file or directory",
     "A file could not be found. Check the path."),
]


def friendly_hint(text):
    """Return a one-line plain explanation for a program's error output, or None."""
    low = (text or "").lower()
    for pattern, hint in HINTS:
        if re.search(pattern, low):
            return hint
    return None


def run(cmd):
    """Run a program and return its stdout. Raises ClipperError with a readable message."""
    if _cancel.is_set():
        raise Cancelled("cancelled")
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")    # titles in any language
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             encoding="utf-8", errors="replace", env=env)
    except FileNotFoundError:
        die(f"'{cmd[0]}' not found. Install it and make sure it's on your PATH.")
    _procs.add(p)
    try:
        out, err = p.communicate()
    finally:
        _procs.discard(p)
    if _cancel.is_set():
        raise Cancelled("cancelled")
    if p.returncode != 0:
        tail = "\n".join((err or "").strip().splitlines()[-6:])
        hint = friendly_hint(err)
        die((hint + "\n\n" if hint else "") + f"Details ({os.path.basename(cmd[0])}):\n{tail}")
    return out


def need(binary):
    if not shutil.which(binary):
        die(f"'{binary}' not found. Install it and make sure it's on your PATH.")


# --------------------------------------------------------------------------
# time and range parsing
# --------------------------------------------------------------------------

def _time_or_none(s):
    """'90' | '1:30' | '01:02:03' | '1h2m3s' | '1m30s' -> seconds, or None if unreadable."""
    s = s.strip().lower()
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s?)?", s)
    if m and any(m.groups()) and re.search(r"[hms]", s):
        h, mi, se = m.groups()
        return int(h or 0) * 3600 + int(mi or 0) * 60 + float(se or 0)
    try:
        parts = [float(p) for p in s.split(":")]
    except ValueError:
        return None
    if not 1 <= len(parts) <= 3 or any(p < 0 or not math.isfinite(p) for p in parts):
        return None
    total = 0.0
    for p in parts:
        total = total * 60 + p
    return total


def parse_time(s):
    t = _time_or_none(s)
    if t is None:
        die(f"can't read time '{s.strip()}' (use 90, 1:30, 01:02:03 or 1m30s)")
    return t


def fmt_time(t, sep=":"):
    t = int(round(t))
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}{sep}{m:02d}{sep}{s:02d}"


RANGE_RE = re.compile(r"^(\S+?)\s*(?:-|–|—|to|\s)\s*(\S+?)(?:\s+(.*))?$")
CHAPTER_RE = re.compile(r"^\[?((?:\d{1,2}:)?\d{1,2}:\d{2}(?:\.\d+)?)\]?\s*(?:[-–—:|)]\s*)?(.*)$")


def parse_range(text):
    """'1:30-2:10 optional label' -> (start, end, label)."""
    text = text.strip()
    m = RANGE_RE.match(text)
    if not m:
        die(f"can't read range '{text}' (expected START-END, e.g. 1:30-2:10)")
    start, end = parse_time(m.group(1)), parse_time(m.group(2))
    if end <= start:
        die(f"range '{text}': end must be after start")
    return start, end, (m.group(3) or "").strip()


def _as_range(line):
    """(start, end, label) if the line is 'START-END label', else None."""
    m = RANGE_RE.match(line)
    if not m:
        return None
    a, b = _time_or_none(m.group(1)), _time_or_none(m.group(2))
    if a is None or b is None:
        return None
    # "0:00 - 3 reasons" is a chapter titled "3 reasons", not the range 0:00-0:03
    if ":" in m.group(1) and re.fullmatch(r"\d+(?:\.\d+)?", m.group(2)):
        return None
    return a, b, (m.group(3) or "").strip()


def parse_lines(lines, total=None):
    """Turn text lines into [(start, end, label)].

    A line is either a range ('1:30-2:10 label') or a chapter marker ('1:30 label', like a
    YouTube description). A chapter runs until the next chapter starts, and the last one runs
    to `total` (the video length). '#' starts a comment.
    """
    items = []
    for raw in lines:
        line = raw.split("#")[0].strip()
        if not line:
            continue
        r = _as_range(line)
        if r:
            if r[1] <= r[0]:
                die(f"range '{line}': end must be after start")
            items.append(["range", r[0], r[1], r[2]])
            continue
        m = CHAPTER_RE.match(line)
        if m:
            items.append(["chapter", parse_time(m.group(1)), None, m.group(2).strip()])
            continue
        die(f"can't read '{line}' (write START-END label, or a chapter like 1:30 Title)")
    chapters = [it for it in items if it[0] == "chapter"]
    for k, it in enumerate(chapters):
        if k + 1 < len(chapters):
            it[2] = chapters[k + 1][1]
        elif total is not None:
            it[2] = total
        else:
            die("the last chapter needs the video length, which isn't known here. "
                "Add an end time to it, e.g. 12:30-15:00 Finale")
        if it[2] <= it[1]:
            die(f"chapter '{it[3] or fmt_time(it[1])}' at {fmt_time(it[1])} must end after it starts "
                "(are the timestamps in order?)")
    return [(it[1], it[2], it[3]) for it in items]


def safe_name(s, maxlen=60):
    s = re.sub(r"[^\w\-. ]+", "", s).strip().replace(" ", "_")
    return s[:maxlen] or "clip"


def unique_path(path):
    """Return `path`, or path_2, path_3... if it already exists. Never overwrite a clip."""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(f"{stem}_{n}{ext}"):
        n += 1
    return f"{stem}_{n}{ext}"


# --------------------------------------------------------------------------
# yt-dlp, source info, health check
# --------------------------------------------------------------------------

BROWSERS = ("chrome", "edge", "firefox", "brave", "opera", "vivaldi", "chromium", "safari")
_cookies = None                 # browser whose login yt-dlp should borrow (or None)
_info_cache = {}                # (url, cookies) -> (time, info)


def set_cookies_browser(name):
    """Let yt-dlp use the sign-in of a browser installed on this computer (read locally)."""
    global _cookies
    name = (name or "").strip().lower() or None
    if name and name not in BROWSERS:
        die(f"unknown browser '{name}' (choose one of: {', '.join(BROWSERS)})")
    _cookies = name


def ytdlp_cmd():
    if shutil.which("yt-dlp"):
        base = ["yt-dlp"]
    else:
        try:
            import yt_dlp  # noqa: F401
            base = [sys.executable, "-m", "yt_dlp"]
        except ImportError:
            die("yt-dlp not found. Install it with: pip install yt-dlp")
    return base + (["--cookies-from-browser", _cookies] if _cookies else [])


def youtube_info(url):
    """Title, duration and so on for a link (any site yt-dlp supports). Cached for 10 minutes."""
    key = (url, _cookies)
    hit = _info_cache.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    info = json.loads(run(ytdlp_cmd() + ["-J", "--no-playlist", "--no-warnings", url]))
    _info_cache[key] = (time.time(), info)
    return info


def local_duration(path):
    need("ffprobe")
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "default=nw=1:nk=1", path])
    return float(out.strip())


def source_info(src):
    """(title, duration in seconds) for a link or a local file."""
    if is_url(src):
        info = youtube_info(src)
        return info.get("title", ""), info.get("duration") or None
    return os.path.splitext(os.path.basename(src))[0], local_duration(src)


def is_url(s):
    return bool(re.match(r"^https?://", s.strip(), re.I))


def ytdlp_version():
    try:
        import yt_dlp
        return yt_dlp.version.__version__
    except Exception:
        pass
    try:
        return run(["yt-dlp", "--version"]).strip() or None
    except ClipperError:
        return None


def ytdlp_age_days(version):
    """yt-dlp versions look like 2026.10.05, so the age in days can be worked out."""
    m = re.match(r"(\d{4})\.(\d{2})\.(\d{2})", version or "")
    if not m:
        return None
    try:
        released = time.mktime((int(m.group(1)), int(m.group(2)), int(m.group(3)), 0, 0, 0, 0, 0, -1))
    except (ValueError, OverflowError):
        return None
    return max(0, int((time.time() - released) // 86400))


def diagnose():
    """What is installed, for the `doctor` command and the web page's health banner."""
    d = {"clipper": __version__, "python": sys.version.split()[0],
         "ffmpeg": None, "ffprobe": bool(shutil.which("ffprobe")), "ytdlp": None, "ytdlp_age_days": None}
    if shutil.which("ffmpeg"):
        try:
            d["ffmpeg"] = run(["ffmpeg", "-version"]).splitlines()[0].replace("ffmpeg version ", "").split(" ")[0]
        except ClipperError:
            pass
    d["ytdlp"] = ytdlp_version()
    d["ytdlp_age_days"] = ytdlp_age_days(d["ytdlp"])
    return d


def update_ytdlp():
    """pip install -U yt-dlp, then return the new version."""
    run([sys.executable, "-m", "pip", "install", "--upgrade", "yt-dlp"])
    return ytdlp_version()


# --------------------------------------------------------------------------
# watermark and frame geometry
# --------------------------------------------------------------------------

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
WM_SIZE_DEFAULT = 12        # logo width as % of video width
WM_MAX_HEIGHT = 0.25        # a tall logo never covers more than this share of the video height
WM_MARGIN = 0.03            # gap from the edges, as a share of video width
WM_CORNERS = {              # corner -> (x, y) overlay expressions; {m} is the margin in pixels
    "bl": ("{m}", "H-h-{m}"),
    "br": ("W-w-{m}", "H-h-{m}"),
    "tl": ("{m}", "{m}"),
    "tr": ("W-w-{m}", "{m}"),
}
ASPECTS = {"9:16": (1080, 1920), "4:5": (1080, 1350), "1:1": (1080, 1080)}


def probe_size(path):
    """(width, height) as displayed, taking phone-rotation metadata into account."""
    need("ffprobe")
    out = run(["ffprobe", "-v", "error", "-select_streams", "v:0",
               "-show_entries", "stream=width,height:stream_tags=rotate:stream_side_data=rotation",
               "-of", "json", path])
    streams = json.loads(out).get("streams") or []
    if not streams:
        die(f"no picture found in {os.path.basename(path)}")
    st = streams[0]
    w, h = int(st.get("width") or 0), int(st.get("height") or 0)
    if w <= 0 or h <= 0:                # ffprobe reports 0x0 for a corrupt or fake file
        die(f"can't read {os.path.basename(path)} (is it a valid image or video?)")
    rot = (st.get("tags") or {}).get("rotate")
    for sd in st.get("side_data_list") or []:
        if "rotation" in sd:
            rot = sd["rotation"]
    try:
        if rot is not None and int(float(rot)) % 180 != 0:      # 90 / 270 degrees
            w, h = h, w
    except (TypeError, ValueError):
        pass
    return w, h


def check_watermark(path):
    """Validate the watermark image path. Returns an absolute path or None."""
    if not path:
        return None
    path = os.path.abspath(os.path.expanduser(str(path).strip().strip('"')))
    if not os.path.isfile(path):
        die(f"watermark image not found: {path}")
    if not path.lower().endswith(IMAGE_EXTS):
        die("watermark must be an image file (png, jpg, webp or bmp)")
    probe_size(path)                    # fails with a clear message if it can't be read
    return path


def watermark_geometry(out_w, out_h, img_w, img_h, pct):
    """Logo width and edge margin in pixels, from the OUTPUT video resolution."""
    w = out_w * pct / 100.0
    h = w * img_h / img_w
    cap = out_h * WM_MAX_HEIGHT
    if h > cap:
        w *= cap / h
    return max(16, int(round(w))), max(6, int(round(out_w * WM_MARGIN)))


def prepare_args(args):
    """Validate and normalise the options shared by the CLI and the web UI."""
    args.reframe = getattr(args, "reframe", None) or None
    if args.reframe not in (None, "crop", "blur"):
        die("reframe must be 'crop' or 'blur'")
    args.aspect = getattr(args, "aspect", None) or "9:16"
    if args.aspect not in ASPECTS:
        die(f"aspect must be one of: {', '.join(ASPECTS)}")
    cx = getattr(args, "crop_x", None)
    args.crop_x = min(100.0, max(0.0, float(50 if cx is None else cx)))
    args.watermark = check_watermark(getattr(args, "watermark", None))
    args.wm_size = min(40.0, max(3.0, float(getattr(args, "wm_size", None) or WM_SIZE_DEFAULT)))
    op = getattr(args, "wm_opacity", None)
    args.wm_opacity = min(100.0, max(10.0, float(100 if op is None else op)))
    args.wm_pos = getattr(args, "wm_pos", None) or "bl"
    if args.wm_pos not in WM_CORNERS:
        die(f"watermark corner must be one of: {', '.join(WM_CORNERS)}")
    args.crf = min(32, max(14, int(getattr(args, "crf", None) or 20)))
    args.join = bool(getattr(args, "join", False))
    args.fast = bool(getattr(args, "fast", False))
    set_cookies_browser(getattr(args, "cookies_from_browser", None))
    why = [w for w, on in (("a watermark", args.watermark), ("reframing", args.reframe),
                           ("joining", args.join)) if on]
    if args.fast and why:
        log(f"note: fast cut is skipped because {' and '.join(why)} needs the clips re-encoded.")
    return args


# --------------------------------------------------------------------------
# cutting
# --------------------------------------------------------------------------

def filter_graph(reframe, wm_w=None, margin=0, opacity=100.0, aspect="9:16", crop_x=50.0, corner="bl"):
    """ffmpeg filter_complex: [0:v] (+ [1:v] watermark) -> [out]."""
    last = "[base]" if wm_w else "[out]"
    if reframe:
        W, H = ASPECTS[aspect]
        aw, ah = aspect.split(":")
    if reframe == "crop":           # cut a frame-shaped window out of the picture (crop_x moves it sideways)
        g = (f"[0:v]crop=w='min(iw,ih*{aw}/{ah})':h='min(ih,iw*{ah}/{aw})':"
             f"x='(iw-ow)*{crop_x / 100.0:.4f}':y='(ih-oh)/2',"
             f"scale={W}:{H}:flags=lanczos,setsar=1{last}")
    elif reframe == "blur":         # whole video centred over a blurred copy of itself
        g = (f"[0:v]split[a][b];[a]scale={W}:{H}:force_original_aspect_ratio=increase,"
             f"crop={W}:{H},boxblur=25:5[bg];"
             f"[b]scale={W}:{H}:force_original_aspect_ratio=decrease[fg];"
             f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1{last}")
    else:
        g = f"[0:v]null{last}"
    if wm_w:
        x, y = (e.format(m=margin) for e in WM_CORNERS[corner])
        wm = f"[1:v]format=rgba,scale={wm_w}:-1:flags=lanczos"
        if opacity < 99.5:
            wm += f",colorchannelmixer=aa={opacity / 100:.3f}"
        g += f";{wm}[wm];[base][wm]overlay=x={x}:y={y}:format=auto,format=yuv420p[out]"
    return g


def reencode(path, out, args, start=None, end=None):
    """Re-encode `path` (optionally only [start, end]) with reframing / watermark applied."""
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}", "-to", f"{end:.3f}"]
    cmd += ["-i", path]
    reframe = getattr(args, "reframe", None)
    wm = getattr(args, "watermark", None)
    if reframe or wm:
        aspect = getattr(args, "aspect", "9:16")
        out_w, out_h = ASPECTS[aspect] if reframe else probe_size(path)
        wm_w = margin = None
        if wm:
            img_w, img_h = probe_size(wm)
            wm_w, margin = watermark_geometry(out_w, out_h, img_w, img_h,
                                              getattr(args, "wm_size", WM_SIZE_DEFAULT))
            cmd += ["-i", wm]
        cmd += ["-filter_complex",
                filter_graph(reframe, wm_w, margin or 0, getattr(args, "wm_opacity", 100.0), aspect,
                             getattr(args, "crop_x", 50.0), getattr(args, "wm_pos", "bl")),
                "-map", "[out]", "-map", "0:a?"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(args.crf),
            "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out]
    run(cmd)


def needs_reencode(args):
    return bool(getattr(args, "reframe", None) or getattr(args, "watermark", None) or getattr(args, "join", False))


def cut_local(src, start, end, out, args):
    """Cut [start,end] from a local file with ffmpeg."""
    if args.fast and not needs_reencode(args):
        run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", src,
             "-c", "copy", "-avoid_negative_ts", "make_zero", out])      # instant, keyframe-accurate
    else:
        reencode(src, out, args, start, end)


def cut_youtube(url, start, end, out, args):
    """Download ONLY the requested section from the link, then post-process."""
    tmpdir = tempfile.mkdtemp(prefix="clipper_")
    try:
        fmt = f"bv*[height<={args.quality}]+ba/b[height<={args.quality}]/b"
        tmpl = os.path.join(tmpdir, "part.%(ext)s")
        run(ytdlp_cmd() + [
            "--no-playlist", "--no-warnings", "-q",
            "--download-sections", f"*{start:.2f}-{end:.2f}",
            "--force-keyframes-at-cuts",
            "-f", fmt, "--merge-output-format", "mp4", "-o", tmpl, url])
        parts = [f for f in os.listdir(tmpdir) if f.startswith("part.")]
        if not parts:
            die("download produced no file")
        part = os.path.join(tmpdir, parts[0])
        if needs_reencode(args):
            reencode(part, out, args)
        else:
            shutil.move(part, out)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def make_clip(src, start, end, label, idx, title, args):
    os.makedirs(args.out, exist_ok=True)
    base = safe_name(label or title or "clip")
    name = f"{idx:02d}_{base}_{fmt_time(start, '')}-{fmt_time(end, '')}.mp4"
    out = unique_path(os.path.join(args.out, name))
    log(f"  [{idx}] {fmt_time(start)} -> {fmt_time(end)}  ({end - start:.0f}s)  {label}")
    try:
        if is_url(src):
            cut_youtube(src, start, end, out, args)
        else:
            cut_local(src, start, end, out, args)
    except ClipperError:
        if os.path.exists(out):                 # don't leave half-written files behind
            try:
                os.remove(out)
            except OSError:
                pass
        raise
    log(f"      saved: {out}")
    return out


def join_clips(paths, args, title=""):
    """Join finished clips into one file. They share the same settings, so no re-encode is needed."""
    if len(paths) < 2:
        log("Only one clip, so there is nothing to join.")
        return None
    log(f"Joining {len(paths)} clips into one video...")
    out = unique_path(os.path.join(args.out, f"joined_{safe_name(title or 'clips')}_{len(paths)}clips.mp4"))
    fd, lst = tempfile.mkstemp(suffix=".txt", prefix="clipper_join_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for p in paths:
                f.write("file '" + os.path.abspath(p).replace("\\", "/").replace("'", "'\\''") + "'\n")
        run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst,
             "-c", "copy", "-movflags", "+faststart", out])
    except ClipperError:
        if os.path.exists(out):
            try:
                os.remove(out)
            except OSError:
                pass
        raise
    finally:
        try:
            os.remove(lst)
        except OSError:
            pass
    log(f"      saved: {out}")
    return out


def cut_all(src, ranges, args, title="", progress=None):
    """Cut every (start, end, label) in `ranges`, then join if asked. Returns (clip paths, joined path).

    `progress(stage, i, n, path)` is called with stage 'clip' before and 'done' (with the file) after each
    clip, then 'join' and 'joined' (with the file) when joining.
    """
    paths = []
    n = len(ranges)
    for i, (s, e, label) in enumerate(ranges, 1):
        if progress:
            progress("clip", i, n, None)
        out = make_clip(src, s, e, label, i, title, args)
        paths.append(out)
        if progress:
            progress("done", i, n, out)
    joined = None
    if getattr(args, "join", False):
        if progress:
            progress("join", n, n, None)
        joined = join_clips(paths, args, title)
        if joined and progress:
            progress("joined", n, n, joined)
    return paths, joined


# --------------------------------------------------------------------------
# "AI" highlight detection
# --------------------------------------------------------------------------

def heatmap_scores(info, duration):
    """YouTube 'Most replayed' graph -> one score per second (or None)."""
    hm = info.get("heatmap")
    if not hm:
        return None
    n = int(duration) + 1
    scores = [0.0] * n
    for seg in hm:
        for s in range(int(seg["start_time"]), min(n, int(seg["end_time"]) + 1)):
            scores[s] = seg["value"]
    return scores


def audio_scores(src, args=None):
    """Loudness per second using ffmpeg's astats. No numpy needed."""
    need("ffmpeg")
    path, tmp = src, None
    if is_url(src):
        log("  downloading audio for analysis...")
        tmp = tempfile.mkdtemp(prefix="clipper_")
        run(ytdlp_cmd() + ["--no-playlist", "--no-warnings", "-q", "-f", "ba",
                           "-o", os.path.join(tmp, "a.%(ext)s"), src])
        path = os.path.join(tmp, os.listdir(tmp)[0])
    try:
        cmd = ["ffmpeg", "-v", "error", "-i", path, "-vn",
               "-af", "aresample=8000,aformat=channel_layouts=mono,"
                      "asetnsamples=n=8000:p=0,astats=metadata=1:reset=1,"
                      "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-",
               "-f", "null", "-"]
        out = run(cmd)
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    scores = []
    for line in out.splitlines():
        if "RMS_level=" in line:
            v = line.split("=", 1)[1]
            scores.append(-90.0 if v in ("-inf", "inf", "nan") else max(-90.0, float(v)))
    if not scores:
        die("couldn't analyse audio (does the video have sound?)")
    lo = min(scores)
    return [s - lo for s in scores]          # shift so quiet = 0


def pick_windows(scores, length, count, min_gap):
    """Best non-overlapping windows by average score."""
    n = len(scores)
    length = min(length, n)
    pre = [0.0]
    for s in scores:
        pre.append(pre[-1] + s)
    cands = sorted(((pre[i + length] - pre[i]) / length, i) for i in range(n - length + 1))[::-1]
    chosen = []
    for _, i in cands:
        if all(i + length + min_gap <= c or c + length + min_gap <= i for c in chosen):
            chosen.append(i)
            if len(chosen) == count:
                break
    return sorted(chosen)


def find_highlights(source, length, count, gap, args=None):
    """Return (title, method, [(start, end), ...]) for the best moments."""
    need("ffmpeg")
    title = ""
    if is_url(source):
        info = youtube_info(source)
        title, duration = info.get("title", ""), info.get("duration") or 0
        scores = heatmap_scores(info, duration)
        method = "YouTube 'Most replayed' heatmap"
        if scores is None:
            scores, method = audio_scores(source, args), "audio loudness"
    else:
        title = os.path.splitext(os.path.basename(source))[0]
        scores, method = audio_scores(source, args), "audio loudness"
    starts = pick_windows(scores, length, count, gap)
    return title, method, [(s, min(s + length, len(scores))) for s in starts]


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------

def cmd_clip(args):
    need("ffmpeg")
    prepare_args(args)
    ranges = [parse_range(r) for r in (args.ts or [])]
    title, total = source_info(args.source)
    if args.file:
        with open(args.file, encoding="utf-8-sig") as f:        # utf-8-sig: Notepad adds a BOM
            ranges += parse_lines(f.read().splitlines(), total)
    if not ranges:
        die("give at least one range, e.g.  -t 1:30-2:10   or   --file timestamps.txt")
    log(f"Cutting {len(ranges)} clip(s)...")
    cut_all(args.source, ranges, args, title)
    log("Done.")


def cmd_auto(args):
    prepare_args(args)
    title, method, spans = find_highlights(args.source, args.length, args.count, args.gap, args)
    log(f"Found {len(spans)} highlight(s) using {method}.")
    if args.dry_run:
        for i, (s, e) in enumerate(spans, 1):
            log(f"  [{i}] {fmt_time(s)} -> {fmt_time(e)}")
        log("(dry run - nothing cut. Edit and use `clip` if you like.)")
        return
    cut_all(args.source, [(s, e, f"highlight{i}") for i, (s, e) in enumerate(spans, 1)], args, title)
    log("Done.")


def cmd_doctor(args):
    d = diagnose()
    problems = []
    print(f"Clipper {d['clipper']}  (Python {d['python']})")
    print(f"  ffmpeg   {d['ffmpeg'] or 'NOT FOUND'}")
    print(f"  ffprobe  {'ok' if d['ffprobe'] else 'NOT FOUND'}")
    age = d["ytdlp_age_days"]
    print(f"  yt-dlp   {d['ytdlp'] or 'NOT FOUND'}" + (f"  ({age} days old)" if age is not None else ""))
    if not d["ffmpeg"] or not d["ffprobe"]:
        problems.append("Install ffmpeg (Windows: winget install ffmpeg | macOS: brew install ffmpeg | "
                        "Linux: sudo apt install ffmpeg).")
    if not d["ytdlp"]:
        problems.append("Install yt-dlp: pip install yt-dlp")
    elif age is not None and age > 45:
        problems.append("yt-dlp is getting old and YouTube changes often. Update it: pip install -U yt-dlp")
    if problems:
        print("\nTo fix:")
        for p in problems:
            print(f"  - {p}")
        sys.exit(1)
    print("\nEverything looks good.")


def main():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("source", help="YouTube link (or any link yt-dlp supports) or path to a local video")
    common.add_argument("-o", "--out", default="clips", help="output folder (default: clips)")
    common.add_argument("--reframe", "--vertical", dest="reframe", nargs="?", const="crop",
                        choices=["crop", "blur"],
                        help="reframe for Reels/Shorts/feed: 'crop' (default) or 'blur' background")
    common.add_argument("--aspect", choices=list(ASPECTS), default="9:16",
                        help="shape used by --reframe: 9:16 (default), 4:5 or 1:1")
    common.add_argument("--crop-x", type=float, default=50, metavar="PCT",
                        help="with --reframe crop: where the crop sits, 0 = far left, 50 = centre, 100 = far right")
    common.add_argument("-q", "--quality", type=int, default=720, help="max YouTube height (default 720)")
    common.add_argument("--crf", type=int, default=20, help="x264 quality 14-32, lower = better (default 20)")
    common.add_argument("--fast", action="store_true",
                        help="local files only: stream-copy, instant, but cuts snap to keyframes")
    common.add_argument("--join", action="store_true", help="also join all the clips into one video")
    common.add_argument("--watermark", metavar="IMAGE",
                        help="stamp this image (png with transparency works best) on the video")
    common.add_argument("--wm-size", type=float, default=WM_SIZE_DEFAULT, metavar="PCT",
                        help=f"watermark width as %% of the video width (default {WM_SIZE_DEFAULT})")
    common.add_argument("--wm-opacity", type=float, default=100, metavar="PCT",
                        help="watermark opacity, 10-100 (default 100)")
    common.add_argument("--wm-pos", choices=list(WM_CORNERS), default="bl",
                        help="watermark corner: bl (default), br, tl or tr")
    common.add_argument("--cookies-from-browser", choices=list(BROWSERS), metavar="BROWSER",
                        help="use the YouTube login of this browser (fixes sign-in / bot checks)")

    p = argparse.ArgumentParser(prog="clipper", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"clipper {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("clip", parents=[common], help="cut clips from timestamps or chapters")
    c.add_argument("-t", "--ts", action="append", metavar="START-END[ label]",
                   help="range like 1:30-2:10 (repeatable). Label optional: \"1:30-2:10 funny moment\"")
    c.add_argument("-f", "--file", help="text file: one range per line, or YouTube-style chapters "
                                        "(0:00 Intro). # for comments")
    c.set_defaults(func=cmd_clip)

    a = sub.add_parser("auto", parents=[common], help="find the best moments automatically")
    a.add_argument("-n", "--count", type=int, default=3, help="how many clips (default 3)")
    a.add_argument("-l", "--length", type=int, default=30, help="clip length in seconds (default 30)")
    a.add_argument("--gap", type=int, default=10, help="min seconds between clips (default 10)")
    a.add_argument("--dry-run", action="store_true", help="only print the timestamps found")
    a.set_defaults(func=cmd_auto)

    d = sub.add_parser("doctor", help="check ffmpeg and yt-dlp")
    d.set_defaults(func=cmd_doctor)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    try:
        main()
    except ClipperError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
