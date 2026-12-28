#!/usr/bin/env python3
"""ClipFromLinkBot: send an X, Instagram, or YouTube link.

Paste a public post link, tap a resolution (144/240/360/720/1080), and
the bot sends the post as is, media with its caption, ready to forward.
Media is downloaded to a temp folder and deleted after sending.
Public posts only.

Standalone build: the bot token comes from the BOT_TOKEN environment
variable (see .env.example). No Muse, no credits, no approval cards.
"""

import fcntl
import html
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import telegram  # noqa: E402

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BASE = os.environ.get("BOT_DATA_DIR") or SCRIPT_DIR
os.makedirs(BASE, exist_ok=True)
STATE_PATH = os.path.join(BASE, "state.json")
def _tool(env_name, name):
    beside_python = os.path.join(os.path.dirname(sys.executable), name)
    return (os.environ.get(env_name)
            or (beside_python if os.path.exists(beside_python) else None)
            or shutil.which(name)
            or os.path.join(SCRIPT_DIR, ".venv", "bin", name))


YT_DLP = _tool("YT_DLP", "yt-dlp")
GALLERY_DL = _tool("GALLERY_DL", "gallery-dl")
MAX_BYTES = 49 * 1024 * 1024  # Telegram bot upload limit is 50 MB
URL_RE = re.compile(r"https?://[^\s<>\"]+")
ALLOWED_HOSTS = (
    "x.com", "www.x.com", "twitter.com", "www.twitter.com",
    "mobile.twitter.com", "instagram.com", "www.instagram.com",
    "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be",
    "music.youtube.com", "www.youtube-nocookie.com",
)
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
AUDIO_EXTS = {".mp3", ".m4a", ".ogg", ".opus", ".wav"}
HELP = ("Send an X, Instagram, or YouTube link, or a "
        "product image to get it back resized with white space.")
RESOLUTIONS = [72, 144, 240, 360, 720, 1080]
PROBE_DIR = os.path.join(BASE, "probe-cache")
HEARTBEAT_PATH = os.path.join(BASE, "heartbeat")
STATE_LOCK = threading.RLock()
JOB_STARTED = {}
CLAIMED = {}          # job_id -> True while wake claim held
FAILED_JOBS = set()   # handler failed: never ack, redeliver
DELETED_PAIRS = set()  # (chat_id, first_id) Done already handled
DELETED_LOCK = threading.Lock()
BOOT_STATS = {"first_pull": None, "found_at_boot": None, "drained": 0, "max_gap": 0.0,
              "last_ack": None, "logged": False, "boot_t0": time.time(),
              "down_since": None, "wake_source": "unknown",
              "time_to_first_pull": None}
WAKE_ACK = [None]     # callable(ids) set by drain loop
WAKE_RELEASE = [None]  # callable(ids) release claims on shutdown
POLL_FAILURES = [0]
SHUTTING_DOWN = [False]
STATE_REF = [None]
CHAT_LOCKS = {}
CHAT_LOCKS_LOCK = threading.Lock()


def chat_lock(chat_id):
    with CHAT_LOCKS_LOCK:
        return CHAT_LOCKS.setdefault(chat_id, threading.Lock())


def disk_ok(min_free=500 * 1024 * 1024):
    """Disk budget: refuse new downloads when nearly full; temp
    dirs are TemporaryDirectory (finally-cleanup) everywhere."""
    try:
        return shutil.disk_usage(BASE).free > min_free
    except OSError:
        return True


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        state = {}
    state.setdefault("offset", 0)
    state.setdefault("owner_chat_id", None)
    state.setdefault("pending", {})
    state.setdefault("editing_chats", [])
    state.setdefault("pending_deletes", [])
    state.setdefault("jobs", [])
    state.setdefault("corrected_pairs", [])
    state.setdefault("done_jobs", [])
    return state


def save_state(state):
    with STATE_LOCK:
        tmp = STATE_PATH + f".{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
            handle.flush()
            os.fsync(handle.fileno())  # journal durable before /ack
        os.replace(tmp, STATE_PATH)


def reply(chat_id, text, reply_markup=None):
    params = {"chat_id": chat_id, "text": text[:4096],
              "link_preview_options": {"is_disabled": True}}
    if reply_markup:
        params["reply_markup"] = reply_markup
    try:
        return telegram.call("sendMessage", params)
    except Exception as exc:  # keep the loop alive
        print(f"sendMessage failed: {exc}", flush=True)
        return None


def progress_text(pct):
    filled = max(0, min(10, round(pct / 10)))
    return f"⬇️ {pct:.0f}%\n{'▰' * filled}{'▱' * (10 - filled)}"


class Progress:
    """One message showing percent with a bar below it, edited in place."""

    def __init__(self, chat_id):
        self.chat_id = chat_id
        self.message_id = None
        self.last_pct = 0
        result = reply(chat_id, progress_text(0))
        if result:
            self.message_id = result.get("result", {}).get("message_id")

    def update(self, pct):
        # Edit at most once per 10% step: few API calls, no flicker.
        if self.message_id is None:
            return
        step = min(int(pct) // 10, 10)
        if step == self.last_pct:
            return
        self.last_pct = step
        threading.Thread(target=self._edit, args=(pct,),
                         daemon=True).start()

    def _edit(self, pct):
        try:
            telegram.call("editMessageText", {
                "chat_id": self.chat_id,
                "message_id": self.message_id,
                "text": progress_text(pct),
            })
        except Exception:
            pass

    def done(self, error=None):
        if self.message_id is None:
            if error:
                reply(self.chat_id, error)
            return
        try:
            if error:
                # Keep the progress message and turn it into the error,
                # so the user sees the attempt and its outcome together.
                telegram.call("editMessageText", {
                    "chat_id": self.chat_id,
                    "message_id": self.message_id,
                    "text": error,
                    "link_preview_options": {"is_disabled": True},
                })
            else:
                telegram.call("deleteMessage", {
                    "chat_id": self.chat_id,
                    "message_id": self.message_id,
                })
        except Exception:
            if error:
                reply(self.chat_id, error)
        self.message_id = None


def tool_env():
    # gallery-dl/requests must trust the same CA bundle as everything else
    # here, or TLS through the egress proxy fails verification.
    env = dict(os.environ)
    ca_bundle = env.get("SSL_CERT_FILE")
    if ca_bundle:
        env.setdefault("REQUESTS_CA_BUNDLE", ca_bundle)
    return env


def run_yt_dlp(args, timeout=600):
    proc = subprocess.run(
        [YT_DLP, "--no-playlist", "--no-warnings"] + args,
        capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise RuntimeError(tail[-1] if tail else "download failed")
    return proc


def fetch_info(url):
    try:
        proc = run_yt_dlp(["--dump-single-json", "--skip-download", url],
                          timeout=180)
        return json.loads(proc.stdout)
    except Exception:
        # Image-only posts fail in yt-dlp. gallery-dl still knows them.
        proc = subprocess.run(
            [GALLERY_DL, "--dump-json", url],
            capture_output=True, text=True, timeout=180, env=tool_env())
        if proc.returncode != 0:
            raise
        for entry in json.loads(proc.stdout):
            if len(entry) >= 2 and isinstance(entry[1], dict):
                meta = entry[1]
                author = (meta.get("author") or {}).get("name")
                body = (meta.get("content") or meta.get("description")
                        or meta.get("caption") or "")
                return {"uploader": author, "description": body}
        return {}


def post_text(info, url):
    parts = []
    uploader = info.get("uploader") or info.get("channel")
    if uploader:
        parts.append(uploader)
    if "youtube" in url or "youtu.be" in url:
        # YouTube descriptions are huge; caption is title + channel + link.
        body = (info.get("title") or "").strip()
    else:
        body = (info.get("description") or info.get("title") or "").strip()
    if body:
        parts.append(body)
    parts.append(url)
    return "\n\n".join(parts)



def ig_embed_download(url, workdir):
    """Fallback for IG image posts: gallery-dl gets 401 without login,
    but the public embed page carries the full-size media."""
    match = re.search(r"instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)", url)
    if not match:
        return [], {}
    embed = f"https://www.instagram.com/p/{match.group(1)}/embed/"
    request = urllib.request.Request(
        embed, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=30) as response:
        page = response.read().decode("utf-8", "ignore")
    urls = []
    for found in re.findall(
            r"https://[^\s\"'<>]+?\.(?:jpg|mp4)[^\s\"'<>]*", page):
        found = html.unescape(found)
        if "t51.2885-19" in found:  # profile picture, not the post
            continue
        name = found.split("?")[0].rsplit("/", 1)[-1]
        if name not in [u.split("?")[0].rsplit("/", 1)[-1] for u in urls]:
            urls.append(found)
    files = []
    for index, media_url in enumerate(urls[:10]):
        ext = ".mp4" if ".mp4" in media_url.split("?")[0] else ".jpg"
        path = os.path.join(workdir, f"ig-{index}{ext}")
        subprocess.run(
            ["curl", "-sL", "--retry", "3", "--retry-delay", "2",
             "-A", "Mozilla/5.0", "-o", path, media_url],
            check=True, capture_output=True, timeout=120)
        if os.path.getsize(path) > 50000:
            files.append(path)
    user = re.search(r'UsernameText">([^<]+)<', page)
    info = {"uploader": user.group(1)} if user else {}
    return files, info


def download_all(url, workdir, max_height=None, on_progress=None,
                 audio_only=False, info_json=None, _retry=False):
    """Download every media file in the post. Returns sorted file paths.

    max_height is the chosen resolution (144/240/360/720/1080): the
    format whose smaller dimension is closest to it wins, so portrait
    and landscape videos both honour the choice.
    """
    out = os.path.join(workdir, "%(id)s-%(playlist_index)s.%(ext)s")
    if audio_only:
        args = [
            "--restrict-filenames", "--write-info-json",
            "-f", "bestaudio/best",
            "--extract-audio", "--audio-format", "mp3",
            "--audio-quality", "0",
            "-o", out, url,
        ]
    else:
        fmt = "best[ext=mp4]/bestvideo[ext=mp4]+bestaudio[ext=m4a]/best"
        args = [
            "--restrict-filenames", "--write-info-json",
            "-f", fmt,
            "--merge-output-format", "mp4",
            "-o", out, url,
        ]
    if max_height and not audio_only:
        args = ["-S", f"res:{max_height}"] + args
    fast = ["--concurrent-fragments", "8", "--retries", "3",
            "--fragment-retries", "3", "--socket-timeout", "15"]
    if info_json and os.path.exists(info_json):
        # Reuse the probe extraction instead of extracting twice.
        args = [a for a in args if a != url]
        args += ["--load-info-json", info_json]
    try:
        proc = subprocess.Popen(
            [YT_DLP, "--no-playlist", "--no-warnings", "--newline"]
            + fast + args,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        tail = []
        try:
            for line in proc.stdout:
                tail = (tail + [line.rstrip()])[-5:]
                match = re.search(r"\[download\]\s+([0-9.]+)%", line)
                if match and on_progress:
                    on_progress(float(match.group(1)))
            proc.wait(timeout=600)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise
        if proc.returncode != 0:
            raise RuntimeError(tail[-1] if tail else "download failed")
    except Exception as first_error:
        if info_json and os.path.exists(info_json):
            return download_all(url, workdir, max_height=max_height,
                                on_progress=on_progress,
                                audio_only=audio_only, _retry=_retry)
        if not _retry:
            # Transient site/proxy failures are common; one clean retry
            # before falling back.
            time.sleep(2)
            return download_all(url, workdir, max_height=max_height,
                                on_progress=on_progress,
                                audio_only=audio_only, _retry=True)
        if audio_only:
            raise
        # Image-only posts and carousels go through gallery-dl instead.
        proc = subprocess.run(
            [GALLERY_DL, "-D", workdir, "--no-mtime", url],
            capture_output=True, text=True, timeout=600, env=tool_env())
        if proc.returncode != 0:
            if "instagram.com" in url:
                files, info = ig_embed_download(url, workdir)
                if files:
                    return files, info
            # Never surface raw tool spam; keep only login/private hints.
            detail = (proc.stderr or proc.stdout or "").lower()
            if "login" in detail or "private" in detail:
                raise RuntimeError("login/private post")
            raise first_error
    files, info = [], {}
    for name in sorted(os.listdir(workdir)):
        path = os.path.join(workdir, name)
        if name.endswith(".info.json") and not info:
            try:
                with open(path, encoding="utf-8") as handle:
                    info = json.load(handle)
            except (OSError, ValueError):
                pass
            continue
        ext = os.path.splitext(name)[1].lower()
        if os.path.isfile(path) and ext in VIDEO_EXTS | IMAGE_EXTS | AUDIO_EXTS:
            files.append(path)
    return files, info


def probe_media(path):
    """One ffprobe: codecs, dimensions, duration."""
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_type,codec_name,width,height:format=duration",
         "-of", "json", path],
        capture_output=True, text=True, timeout=60)
    try:
        data = json.loads(probe.stdout)
    except ValueError:
        data = {}
    streams = data.get("streams", [])
    video = next((x for x in streams if x.get("codec_type") == "video"), {})
    audio = next((x for x in streams if x.get("codec_type") == "audio"), {})
    try:
        duration = float(data.get("format", {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    return {"vcodec": video.get("codec_name"), "acodec": audio.get("codec_name"),
            "width": video.get("width"), "height": video.get("height"),
            "duration": duration}


def shrink(path, workdir):
    """Re-encode an oversized video down under Telegram's limit."""
    out = os.path.join(workdir, "shrunk-" + uuid.uuid4().hex[:8] + ".mp4")
    duration = probe_media(path)["duration"]
    if duration <= 0:
        raise RuntimeError("video is over 50 MB and could not be shrunk")
    bitrate = int((MAX_BYTES * 8 * 0.92) / duration)
    cmd = [
        "ffmpeg", "-y", "-v", "error", "-i", path,
        "-vf", "scale='min(720,iw)':-2",
        "-c:v", "libx264", "-preset", "veryfast", "-b:v", str(max(bitrate - 128000, 200000)),
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out,
    ]
    subprocess.run(cmd, check=True, capture_output=True, timeout=900)
    return out


def to_jpg(path, workdir):
    out = os.path.join(workdir, "img-" + uuid.uuid4().hex[:8] + ".jpg")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", path, out],
                   check=True, capture_output=True, timeout=120)
    return out



def make_streamable(path, workdir):
    """Return a Telegram-streamable mp4: H.264 + AAC, moov up front.

    Instagram files are often HEVC or otherwise not streamable in
    Telegram, which then downloads the whole file before playing.
    Remux when possible (fast), transcode only when needed.
    """
    meta = probe_media(path)
    vcodec, acodec = meta["vcodec"], meta["acodec"]
    out = os.path.join(workdir, "stream-" + uuid.uuid4().hex[:8] + ".mp4")
    if vcodec == "h264" and acodec in (None, "aac"):
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", path,
               "-c", "copy", "-movflags", "+faststart", out]
    else:
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", path,
               "-vf", "scale='min(1080,iw)':-2",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
               "-c:a", "aac", "-b:a", "128k",
               "-movflags", "+faststart", out]
    made = subprocess.run(cmd, capture_output=True, timeout=900)
    if made.returncode == 0 and os.path.exists(out) and \
            os.path.getsize(out) > 0:
        return out
    return path


def send_media(chat_id, path, workdir, caption=None):
    ext = os.path.splitext(path)[1].lower()
    extra = {}
    if caption:
        extra["caption"] = caption[:1024]
    if ext in VIDEO_EXTS:
        if os.path.getsize(path) > MAX_BYTES:
            # One encode straight to target; shrink output is
            # already H.264+AAC faststart. No double transcode.
            path = shrink(path, workdir)
        else:
            path = make_streamable(path, workdir)
            if os.path.getsize(path) > MAX_BYTES:
                path = shrink(path, workdir)
        if os.path.getsize(path) > MAX_BYTES:
            reply(chat_id, "That video is too large for Telegram "
                           "(over 50 MB) even after shrinking.")
            return False
        extra["supports_streaming"] = "true"
        thumb = None
        meta = probe_media(path)
        if meta["width"]:
            extra["width"] = str(meta["width"])
        if meta["height"]:
            extra["height"] = str(meta["height"])
        if meta["duration"]:
            extra["duration"] = str(int(meta["duration"]))
        thumb = os.path.join(workdir, "thumb-" + uuid.uuid4().hex[:8] + ".jpg")
        made = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", "1", "-i", path,
             "-frames:v", "1", "-vf", "scale=320:-2", thumb],
            capture_output=True, timeout=120)
        if made.returncode != 0 or not os.path.exists(thumb):
            thumb = None
        telegram.send_file("sendVideo", chat_id, "video", path, extra=extra,
                           thumb_path=thumb)
        return True
    if ext in AUDIO_EXTS:
        duration = probe_media(path)["duration"]
        if duration:
            extra["duration"] = str(int(duration))
        telegram.send_file("sendAudio", chat_id, "audio", path, extra=extra)
        return True
    if ext in IMAGE_EXTS:
        if ext not in (".jpg", ".jpeg", ".png"):
            path = to_jpg(path, workdir)
        telegram.send_file("sendPhoto", chat_id, "photo", path, extra=extra)
        return True
    return False


def handle_choice(chat_id, url, max_height=None, audio_only=False,
                  info_json=None):
    """Send the post as is: its media, with its caption on the first file."""
    progress = Progress(chat_id)
    error = None
    try:
        try:
            with tempfile.TemporaryDirectory(prefix="clipbot-") as workdir:
                files, info = download_all(
                    url, workdir, max_height=max_height,
                    on_progress=progress.update, audio_only=audio_only,
                    info_json=info_json)
                progress.update(100)
                if not info:
                    info = fetch_info(url)
                text = post_text(info, url)
                if not files:
                    reply(chat_id, "No media found in that post.")
                    return
                sent = 0
                sent_bytes = 0
                for index, path in enumerate(files):
                    caption = text if index == 0 else None
                    size = os.path.getsize(path)
                    if send_media(chat_id, path, workdir, caption=caption):
                        sent += 1
                        sent_bytes += size
                total = record_usage(sent_bytes) if sent else None
                if sent and len(text) > 1024:
                    reply(chat_id, text)
                print(f"sent {sent} file(s) {sent_bytes/1e6:.1f}MB to chat "
                      f"{chat_id} (total relayed "
                      f"{(total or 0)/1e9:.2f}GB)", flush=True)
        except subprocess.TimeoutExpired:
            error = "❌ That download timed out. Try again."
        except Exception as exc:
            message = str(exc)
            if "login" in message.lower() or "private" in message.lower():
                error = ("❌ That post needs a login or is private, "
                         "so I cannot fetch it. Public posts only.")
            else:
                error = "❌ Could not fetch that post. Try again."
            print(f"link failed for chat {chat_id} {url}: "
                  f"{message[:200]}", flush=True)
        finally:
            progress.done(error=error)
            if info_json:
                try:
                    os.remove(info_json)
                except OSError:
                    pass
    except Exception as exc:
        print(f"handle_choice failed for chat {chat_id} {url}: {exc}",
              flush=True)
        reply(chat_id, "❌ Could not fetch that post. Try again.")



def available_options(url):
    """Probe the post: (resolutions that really exist, has_audio).

    A standard resolution is offered only when a format's smaller
    dimension is within 20% of it and that format is closest to it,
    so e.g. an X video with 320/480/720/1080 formats offers
    360/720/1080, never 72/144. Returns None if probing fails.
    """
    try:
        proc = subprocess.run(
            [YT_DLP, "--no-playlist", "--no-warnings", "-J", url],
            capture_output=True, text=True, timeout=45)
        if proc.returncode != 0:
            if "no video" in (proc.stderr or "").lower():
                return [], False, {}  # image post: send as is
            return None
        info = json.loads(proc.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    entries = info.get("entries") or [info]
    dims, has_audio = set(), False
    for entry in entries:
        if not entry:
            continue
        for fmt in entry.get("formats") or []:
            if fmt.get("acodec") not in (None, "none"):
                has_audio = True
            width, height = fmt.get("width"), fmt.get("height")
            if width and height and fmt.get("vcodec") not in (None, "none"):
                dims.add(min(width, height))
            elif width and height and "youtube" not in url and \
                    "youtu.be" not in url:
                # X/IG combined formats may not label codecs.
                dims.add(min(width, height))
                has_audio = True
    offered = []
    for res in RESOLUTIONS:
        for dim in dims:
            nearest = min(RESOLUTIONS, key=lambda r: abs(r - dim))
            if nearest == res and abs(dim - res) <= 0.2 * res:
                offered.append(res)
                break
    return offered, has_audio, info



def show_keyboard(chat_id, fetching_id, keyboard):
    """Turn the Fetching message into the Resolution keyboard."""
    if fetching_id:
        try:
            telegram.call("editMessageText", {
                "chat_id": chat_id, "message_id": fetching_id,
                "text": "Resolution:", "reply_markup": keyboard})
            return
        except Exception:
            pass
    reply(chat_id, "Resolution:", reply_markup=keyboard)


def offer_resolutions(state, chat_id, url):
    token = uuid.uuid4().hex[:12]
    now = time.time()
    state["pending"] = {
        key: value for key, value in state["pending"].items()
        if now - value.get("ts", 0) < 86400
    }
    state["pending"][token] = {
        "chat_id": chat_id, "url": url, "ts": time.time(),
    }
    save_state(state)
    # Immediate sign of life while the post is being checked.
    fetching = reply(chat_id, "⏳ Fetching…")
    fetching_id = (fetching or {}).get("result", {}).get("message_id")

    def still_working():
        try:
            telegram.call("editMessageText", {
                "chat_id": chat_id, "message_id": fetching_id,
                "text": "⏳ Fetching… still working"})
        except Exception:
            pass

    timer = threading.Timer(10, still_working) if fetching_id else None
    if timer:
        timer.daemon = True
        timer.start()
    try:
        options = available_options(url)
    finally:
        if timer:
            timer.cancel()
    if options is None:
        # Could not verify what exists: offer no fake resolutions,
        # just a plain download plus audio.
        rows = [[{"text": "Download",
                  "callback_data": f"{token}:best"}]]
        if "instagram.com" not in url:
            rows.append([{"text": "Audio only",
                          "callback_data": f"{token}:audio"}])
        keyboard = {"inline_keyboard": rows}
        show_keyboard(chat_id, fetching_id, keyboard)
        return
    offered, has_audio, info = options
    try:
        os.makedirs(PROBE_DIR, exist_ok=True)
        probe_path = os.path.join(PROBE_DIR, token + ".json")
        with open(probe_path, "w", encoding="utf-8") as handle:
            json.dump(info, handle)
        state["pending"][token]["info_json"] = probe_path
        save_state(state)
        for name in os.listdir(PROBE_DIR):
            path = os.path.join(PROBE_DIR, name)
            if time.time() - os.path.getmtime(path) > 86400:
                os.remove(path)
    except OSError:
        pass
    if not offered and not has_audio:
        # Image-only post: nothing to choose, send it as is.
        state["pending"].pop(token, None)
        save_state(state)
        if fetching_id:
            try:
                telegram.call("deleteMessage", {
                    "chat_id": chat_id, "message_id": fetching_id})
            except Exception:
                pass
        handle_choice(chat_id, url)
        return
    rows = []
    for start in range(0, len(offered), 3):
        rows.append(
            [{"text": f"{height}p",
              "callback_data": f"{token}:res{height}"}
             for height in offered[start:start + 3]])
    if has_audio:
        rows.append([{"text": "Audio only",
                      "callback_data": f"{token}:audio"}])
    show_keyboard(chat_id, fetching_id, {"inline_keyboard": rows})



def resize_product_image(src, dest):
    """Square white canvas with the product in the middle half,
    matching the user's example proportions -- but at 1000x1000 so
    the product keeps its original clarity instead of being shrunk
    to 200px tall on a 400px canvas."""
    from PIL import Image, ImageFilter
    image = Image.open(src).convert("RGB")
    mask = image.convert("L").point(lambda v: 245 if v < 245 else 0)
    bbox = mask.getbbox()
    if bbox:
        image = image.crop(bbox)
    image.thumbnail((500, 500), Image.LANCZOS)
    if max(image.size) < 500:
        scale = 500 / max(image.size)
        image = image.resize(
            (round(image.width * scale), round(image.height * scale)),
            Image.LANCZOS)
    image = image.filter(ImageFilter.UnsharpMask(radius=2, percent=60,
                                                 threshold=2))
    canvas = Image.new("RGB", (1000, 1000), "white")
    canvas.paste(image, ((1000 - image.width) // 2,
                         (1000 - image.height) // 2))
    canvas.save(dest, "JPEG", quality=96)
    return dest


_KNOWN_FLAGS = (r"(?:lowest ever|price drop|lowest price|price error|"
                r"hot deal|deal alert|back in stock|clearance|"
                r"limited time|today only|flash sale)")


def _bold_flag_line(text):
    """Flag first lines are ALWAYS bold (user, 2026-12-21), even
    when the input caption carries no formatting on them. A flag
    is a short first line ending in '!' (same definition the
    blank-line rule uses), or a known flag phrase. The WhatsApp
    version derives from this HTML, so it gets *asterisk-bold*
    automatically. Leading 🔥/🚩 stays outside the bold."""
    first, sep, rest = text.partition("\n")
    idx = first.find("!")
    if idx == -1:
        # Known flag without '!': bold the phrase itself.
        plain = re.sub(r"</?[a-z]+>", "", first)
        match = re.match(r"^(\s*(?:🔥|🚩)[ \t]*)?(" + _KNOWN_FLAGS +
                         r")([ \t]*)$", plain, flags=re.IGNORECASE)
        if not match or "<" in first:
            return text
        prefix = match.group(1) or ""
        return (f"{prefix}<b>{match.group(2)}</b>{match.group(3)}"
                f"{sep}{rest}")
    flag_part, after = first[:idx + 1], first[idx + 1:]
    # Closing tags right after the '!' belong to the flag.
    match = re.match(r"((?:[ \t]*</[a-z]+>)+)(.*)$", after)
    if match:
        flag_part += match.group(1)
        after = match.group(2)
    plain = re.sub(r"</?[a-z]+>", "", flag_part)
    plain_core = re.sub(r"^\s*(?:🔥|🚩)[ \t]*", "", plain).strip()
    if (len(plain_core) > 60 or "$" in plain_core
            or "http" in plain_core.lower()):
        return text
    match = re.match(r"^(\s*(?:(?:🔥|🚩)[ \t]*)?)(.*)$", flag_part)
    prefix, core = match.group(1), match.group(2)
    core = core.strip()
    if core.startswith("<b>") and core.endswith("</b>") \
            and core.count("<b>") == 1:
        return text  # already fully bold
    # Drop partial bold tags, then wrap the whole flag once.
    core = re.sub(r"</?b>", "", core).strip()
    # Literal markdown asterisks typed by the sender are not
    # formatting in Telegram; don't show them inside the bold.
    if "<" not in core and core.startswith("*") \
            and after.startswith("*"):
        core = core[1:].strip()
        after = after[1:]
    return f"{prefix}<b>{core}</b>{after}{sep}{rest}"


def caption_html(caption, entities=None):
    """Caption as HTML: list price removed, original formatting
    (bold sale price etc.) kept. No formatting in the original ->
    'ONLY $x' is bolded, the way these posts are normally sent."""
    if not caption:
        return None
    # Find the list-price span to remove (second price, own line first).
    prices = list(re.finditer(r"\$[\d,]+(?:\.\d{2})?", caption))
    remove = None
    if len(prices) >= 2:
        for match in prices[1:]:
            line_start = caption.rfind("\n", 0, match.start()) + 1
            line_end = caption.find("\n", match.end())
            if line_end == -1:
                line_end = len(caption)
            if caption[line_start:line_end].strip() == match.group(0):
                remove = (line_start, min(line_end + 1, len(caption)))
                break
        if remove is None:
            match = prices[1]
            start = match.start()
            while start > 0 and caption[start - 1] == " ":
                start -= 1
            remove = (start, match.end())
    # Formatting ranges in codepoint offsets (Telegram uses UTF-16).
    def to_codepoint(utf16_offset):
        pos = 0
        for index, char in enumerate(caption):
            if pos >= utf16_offset:
                return index
            pos += 2 if ord(char) > 0xFFFF else 1
        return len(caption)
    tags = {"bold": "b", "italic": "i", "underline": "u",
            "strikethrough": "s", "code": "code"}
    ranges = []
    for entity in entities or []:
        tag = tags.get(entity.get("type"))
        if not tag:
            continue
        begin = to_codepoint(entity["offset"])
        finish = to_codepoint(entity["offset"] + entity["length"])
        ranges.append((begin, finish, tag))
    if remove:
        # Drop/clip formatting that belonged to the removed list price.
        clipped = []
        for begin, finish, tag in ranges:
            if finish <= remove[0] or begin >= remove[1]:
                clipped.append((begin, finish, tag))
            elif begin < remove[0]:
                clipped.append((begin, remove[0], tag))
        ranges = clipped
    if not ranges:
        match = re.search(r"ONLY\s*\$[\d,]+(?:\.\d{2})?", caption)
        if match:
            ranges.append((match.start(), match.end(), "b"))
    out = []
    for index, char in enumerate(caption):
        for begin, finish, tag in ranges:
            if index == finish:
                out.append(f"</{tag}>")
        if remove and remove[0] <= index < remove[1]:
            continue
        for begin, finish, tag in ranges:
            if index == begin:
                out.append(f"<{tag}>")
        out.append(html.escape(char))
    for begin, finish, tag in ranges:
        if finish >= len(caption):
            out.append(f"</{tag}>")
    text = "".join(out).strip()
    has_fire = "🔥" in text or getattr(_FIRE_LOCAL, "apply", False)
    # Normalize line endings and invisible blank-line filler
    # (nbsp / zero-width) that defeats blank-line collapsing and
    # left 2 blank lines after the flag (user, 2026-12-20).
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\u200b", "").replace("\ufeff", "")
    text = text.replace("\xa0", " ")
    # Bold entity can swallow the newlines after the flag
    # ("<b>Lowest Ever!\n\n</b>\n\nRowenta..."): move closing
    # tags before the whitespace so collapsing can see the run.
    text = re.sub(r"([ \t\n]+)(</[a-z]+>)", r"\2\1", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    # Price Drop posts always get a ! (user, 2026-12-15).
    text = re.sub(r"(price drop)(</[a-z]+>)?(?!!)",
                  lambda m: m.group(1) + "!" + (m.group(2) or ""),
                  text, flags=re.IGNORECASE)
    # Flags always bold, formatted input or not (2026-12-21).
    text = _bold_flag_line(text)
    # Blank line between the flag line and the product message
    # (user, 2026-12-16: "Didn't put space between flag and msg").
    # Flag line (e.g. "Lowest Ever!", "Price Drop!") always gets a
    # blank line after it, both versions (user, 2026-12-17).
    # Collapse any run of blank/space-only lines to one blank line
    # everywhere (list-price removal can leave stacked blanks).
    text = re.sub(r"\n(?:[ \t]*\n)+", "\n\n", text)
    text = re.sub(r"^([^\n]{1,60}!(?:[ \t]*</[a-z]+>)*)[ \t]*\n[ \t\n]*(?=\S)",
                  r"\1\n\n", text, count=1)
    text = re.sub(r"^([^\n]{1,60}![ \t]*(?:</[a-z]+>)*) +(?=[A-Z0-9])",
                  r"\1\n\n", text, count=1)
    if has_fire:
        # Fire sent with the product moves to the very beginning:
        # "🔥 <b>Lowest Ever!</b>" (user, 2026-12-20). WhatsApp
        # version tightens it to "🔥*Lowest Ever!*".
        text = text.replace("🔥", "")
        text = re.sub(r"(<[a-z]+>)[ \t]+", r"\1", text)
        text = re.sub(r"[ \t]+(</[a-z]+>)", r"\1", text)
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n(?:[ \t]*\n)+", "\n\n", text)
        text = text.strip()
        # Removing a fire that sat between flag and product can
        # leave the flag spacing short; re-assert exactly one
        # blank line after the flag line.
        text = re.sub(r"^([^\n]{1,60}!(?:[ \t]*</[a-z]+>)*)[ \t]*\n[ \t\n]*(?=\S)",
                      r"\1\n\n", text, count=1)
        text = re.sub(r"^([^\n]{1,60}![ \t]*(?:</[a-z]+>)*) +(?=[A-Z0-9])",
                      r"\1\n\n", text, count=1)
        text = "🔥 " + text
        # Fire on its own line hid the flag from the first pass.
        text = _bold_flag_line(text)
    if getattr(_BOLD_LOCAL, "apply", False):
        text = _bold_all_html(text)
    price = getattr(_PRICE_LOCAL, "value", None)
    if price:
        text = _set_price_html(text, price)
    if getattr(_OR_LESS_LOCAL, "apply", False):
        text = _add_or_less_html(text)
    return text or None



def caption_whatsapp(caption, entities=None):
    """Same corrected caption in WhatsApp formatting: *bold* with
    asterisks, so it stays bold when forwarded/copied to WhatsApp."""
    text = caption_html(caption, entities)
    if not text:
        return None
    text = text.replace("<b>", "*").replace("</b>", "*")
    text = re.sub(r"</?[a-z]+>", "", text)
    text = html.unescape(text)
    # WhatsApp bold breaks with a space inside the stars:
    # "*ONLY $39.50 *" -> "*ONLY $39.50*".
    def _tight(match):
        inner = match.group(1)
        lead = " " if inner[:1].isspace() else ""
        trail = " " if inner[-1:].isspace() else ""
        core = inner.strip()
        return f"{lead}*{core}*{trail}" if core else inner
    text = re.sub(r"\*([^*]+)\*", _tight, text)
    # Exactly one blank line after the flag line, same as Telegram
    # version (user, 2026-12-17: regular had 2, WhatsApp had 0).
    text = re.sub(r"\n(?:[ \t]*\n)+", "\n\n", text)
    text = re.sub(r"^([^\n]{1,60}!\*?)[ \t]*\n[ \t\n]*(?=\S)",
                  r"\1\n\n", text, count=1)
    # Fire tight against the WhatsApp flag: "🔥*Lowest Ever!*"
    # (Telegram version keeps the space: "🔥 Lowest Ever!").
    text = re.sub(r"^🔥 (\*[^\n]{1,60}!\*)", r"🔥\1", text, count=1)
    # Flag spacing must survive the fire tightening too.
    text = re.sub(r"^(🔥[^\n]{1,60}!\*?)[ \t]*\n[ \t\n]*(?=\S)",
                  r"\1\n\n", text, count=1)
    if getattr(_BOLD_LOCAL, "apply", False):
        text = _bold_all_whatsapp(text)
    return text


LAST_PAIR = {}
OR_LESS_PENDING = {}
FIRE_PENDING = {}
BOLD_PENDING = {}
PRICE_PENDING = {}
WAIT_PENDING = {}
EDITED_CAPTIONS = {}
_OR_LESS_LOCAL = threading.local()
_FIRE_LOCAL = threading.local()
_BOLD_LOCAL = threading.local()
_PRICE_LOCAL = threading.local()


def _add_or_less_html(text):
    if not text or "- or Less" in text:
        return text
    new = re.sub(r"(ONLY\s*\$[\d,]+(?:\.\d{2})?)</b>",
                 r"\1 - or Less</b>", text, count=1)
    if new == text:
        new = re.sub(r"(ONLY\s*\$[\d,]+(?:\.\d{2})?)",
                     r"\1 - or Less", text, count=1)
    return new


def _add_or_less_whatsapp(text):
    if not text or "- or Less" in text:
        return text
    new = re.sub(r"(\*ONLY\s*\$[\d,]+(?:\.\d{2})?)\*",
                 r"\1 - or Less*", text, count=1)
    if new == text:
        new = re.sub(r"(ONLY\s*\$[\d,]+(?:\.\d{2})?)",
                     r"\1 - or Less", text, count=1)
    return new


def _add_fire_html(text):
    if not text or "🔥" in text:
        return text
    return "🔥 " + text.lstrip()


def _add_fire_whatsapp(text):
    if not text or "🔥" in text:
        return text
    if text.startswith("*"):
        return "🔥" + text
    return "🔥 " + text.lstrip()


def _bold_all_html(text):
    if not text:
        return text
    core = text.replace("<b>", "").replace("</b>", "").strip()
    return f"<b>{core}</b>"


def _bold_all_whatsapp(text):
    if not text:
        return text
    lines = []
    for line in text.split("\n"):
        core = line.replace("*", "").strip()
        lines.append(f"*{core}*" if core else "")
    return "\n".join(lines)


def _set_price_html(text, price):
    if not text:
        return text
    new = re.sub(r"(ONLY\s*)\$[\d,]+(?:\.\d{2})?",
                 r"\g<1>" + price, text, count=1)
    if new == text:
        new = re.sub(r"\$[\d,]+(?:\.\d{2})?", price, text, count=1)
    return new


def _set_price_whatsapp(text, price):
    return _set_price_html(text, price)


def handle_product_image(chat_id, file_id, caption=None,
                         entities=None):
    with tempfile.TemporaryDirectory() as workdir:
        src = os.path.join(workdir, "in")
        telegram.download_file(file_id, src)
        dest = os.path.join(workdir, "product.jpg")
        resize_product_image(src, dest)
        extra = {}
        caption_html_text = caption_html(caption, entities)
        if caption_html_text:
            extra["caption"] = caption_html_text[:1024]
            extra["parse_mode"] = "HTML"
        sent = telegram.send_file("sendPhoto", chat_id, "photo", dest,
                                  extra=extra)
        whatsapp = caption_whatsapp(caption, entities)
        if whatsapp:
            first_id = ((sent or {}).get("result") or {}).get("message_id")
            params = {"chat_id": chat_id,
                      "text": f"<code>{html.escape(whatsapp)}</code>",
                      "parse_mode": "HTML",
                      "link_preview_options": {"is_disabled": True}}
            if first_id:
                params["reply_parameters"] = {"message_id": first_id}
            text_sent = telegram.call("sendMessage", params)
            LAST_PAIR[chat_id] = {
                "ids": [first_id,
                        (text_sent.get("result") or {}).get("message_id")],
                "caption": caption_html_text,
                "whatsapp": whatsapp,
                "ts": time.time()}


def handle_message(state, message):
    chat_id = message.get("chat", {}).get("id")
    print(f"[{time.strftime('%H:%M:%S')}] msg chat={chat_id} "
          f"type={message.get('chat', {}).get('type')} "
          f"id={message.get('message_id')} "
          f"photo={bool(message.get('photo'))} "
          f"fwd={message.get('forward_origin')} "
          f"fwd_chat={message.get('forward_from_chat')}",
          flush=True)
    text = message.get("text") or ""
    if chat_id is None:
        return
    # Stale backlog skip (user, 2026-12-28): after downtime only
    # address messages from the last 30 minutes, not all the way back.
    msg_date = message.get("date") or 0
    if msg_date and time.time() - msg_date > 1800:
        print(f"stale backlog skip chat={chat_id} "
              f"id={message.get('message_id')} age={int(time.time()-msg_date)}s",
              flush=True)
        return
    migrate = message.get("migrate_to_chat_id")
    if migrate:
        # Group became supergroup: move editing-chat registration
        # and pairs to the new id so nothing wedges on the old one.
        if chat_id in state.get("editing_chats", []):
            state["editing_chats"] = [
                migrate if c == chat_id else c
                for c in state["editing_chats"]]
        for pair in state.get("corrected_pairs", []):
            if pair.get("chat_id") == chat_id:
                pair["chat_id"] = migrate
        save_state(state)
        print(f"chat migrated {chat_id} -> {migrate}", flush=True)
        return
    if text.strip().lower() == "w":
        # "w" right before a product: wait 10 seconds before
        # replying so the price can be edited (user, 2026-12-16).
        WAIT_PENDING[chat_id] = {"ts": time.time(),
                                 "date": message.get("date")}
        try:
            telegram.call("deleteMessage", {
                "chat_id": chat_id,
                "message_id": message.get("message_id")})
        except Exception:
            pass
        return
    if text.strip() == "🔥":
        # Standalone 🔥 right before/after a product (user,
        # 2026-12-24): goes before the flag in both versions,
        # deletes itself, never triggers the help reply.
        with chat_lock(chat_id):
            pair = LAST_PAIR.get(chat_id)
            within = False
            if pair:
                within = time.time() - pair["ts"] <= 60
                if not within and pair.get("msg_date") and message.get("date"):
                    within = message["date"] - pair["msg_date"] <= 60
            if pair and within:
                caption = _add_fire_html(pair.get("caption"))
                whatsapp = _add_fire_whatsapp(pair.get("whatsapp"))
                ids = [i for i in pair["ids"] if i]
                try:
                    if caption and ids:
                        telegram.call("editMessageCaption", {
                            "chat_id": chat_id, "message_id": ids[0],
                            "caption": caption[:1024],
                            "parse_mode": "HTML"})
                except Exception as exc:
                    print(f"fire caption edit failed: {exc}", flush=True)
                try:
                    if whatsapp and len(ids) > 1:
                        telegram.call("editMessageText", {
                            "chat_id": chat_id, "message_id": ids[1],
                            "text": f"<code>{html.escape(whatsapp)}</code>",
                            "parse_mode": "HTML",
                            "link_preview_options": {"is_disabled": True},
                            "reply_markup": {"inline_keyboard": [[
                                {"text": "✓ Done — delete both",
                                 "callback_data": f"delpair:{ids[0]}"}]]}})
                except Exception as exc:
                    print(f"fire text edit failed: {exc}", flush=True)
                pair["caption"] = caption
                pair["whatsapp"] = whatsapp
                print(f"fire added chat={chat_id} ids={ids}", flush=True)
            else:
                FIRE_PENDING[chat_id] = {
                    "ts": time.time(), "date": message.get("date")}
        try:
            telegram.call("deleteMessage", {
                "chat_id": chat_id,
                "message_id": message.get("message_id")})
        except Exception:
            pass
        return
    if text.strip().lower() == "b":
        # Standalone "b" before/after a product (user, 2026-12-25):
        # full message bold in both versions, deletes itself.
        with chat_lock(chat_id):
            pair = LAST_PAIR.get(chat_id)
            within = False
            if pair:
                within = time.time() - pair["ts"] <= 60
                if not within and pair.get("msg_date") and message.get("date"):
                    within = message["date"] - pair["msg_date"] <= 60
            if pair and within:
                caption = _bold_all_html(pair.get("caption"))
                whatsapp = _bold_all_whatsapp(pair.get("whatsapp"))
                ids = [i for i in pair["ids"] if i]
                try:
                    if caption and ids:
                        telegram.call("editMessageCaption", {
                            "chat_id": chat_id, "message_id": ids[0],
                            "caption": caption[:1024],
                            "parse_mode": "HTML"})
                except Exception as exc:
                    print(f"bold caption edit failed: {exc}", flush=True)
                try:
                    if whatsapp and len(ids) > 1:
                        telegram.call("editMessageText", {
                            "chat_id": chat_id, "message_id": ids[1],
                            "text": f"<code>{html.escape(whatsapp)}</code>",
                            "parse_mode": "HTML",
                            "link_preview_options": {"is_disabled": True},
                            "reply_markup": {"inline_keyboard": [[
                                {"text": "✓ Done — delete both",
                                 "callback_data": f"delpair:{ids[0]}"}]]}})
                except Exception as exc:
                    print(f"bold text edit failed: {exc}", flush=True)
                pair["caption"] = caption
                pair["whatsapp"] = whatsapp
                print(f"bold-all added chat={chat_id} ids={ids}", flush=True)
            else:
                BOLD_PENDING[chat_id] = {
                    "ts": time.time(), "date": message.get("date")}
        try:
            telegram.call("deleteMessage", {
                "chat_id": chat_id,
                "message_id": message.get("message_id")})
        except Exception:
            pass
        return
    if re.fullmatch(r"\$\d+(?:\.\d{2})?", text.strip()):
        # Standalone price e.g. "$11.37" before/after a product
        # (user, 2026-12-27): edits the sale price in both
        # versions, deletes itself.
        price = text.strip()
        with chat_lock(chat_id):
            pair = LAST_PAIR.get(chat_id)
            within = False
            if pair:
                within = time.time() - pair["ts"] <= 60
                if not within and pair.get("msg_date") and message.get("date"):
                    within = message["date"] - pair["msg_date"] <= 60
            if pair and within:
                caption = _set_price_html(pair.get("caption"), price)
                whatsapp = _set_price_whatsapp(pair.get("whatsapp"), price)
                ids = [i for i in pair["ids"] if i]
                try:
                    if caption and ids:
                        telegram.call("editMessageCaption", {
                            "chat_id": chat_id, "message_id": ids[0],
                            "caption": caption[:1024],
                            "parse_mode": "HTML"})
                except Exception as exc:
                    print(f"price caption edit failed: {exc}", flush=True)
                try:
                    if whatsapp and len(ids) > 1:
                        telegram.call("editMessageText", {
                            "chat_id": chat_id, "message_id": ids[1],
                            "text": f"<code>{html.escape(whatsapp)}</code>",
                            "parse_mode": "HTML",
                            "link_preview_options": {"is_disabled": True},
                            "reply_markup": {"inline_keyboard": [[
                                {"text": "✓ Done — delete both",
                                 "callback_data": f"delpair:{ids[0]}"}]]}})
                except Exception as exc:
                    print(f"price text edit failed: {exc}", flush=True)
                pair["caption"] = caption
                pair["whatsapp"] = whatsapp
                print(f"price set {price} chat={chat_id} ids={ids}",
                      flush=True)
            else:
                PRICE_PENDING[chat_id] = {
                    "ts": time.time(), "date": message.get("date"),
                    "price": price}
        try:
            telegram.call("deleteMessage", {
                "chat_id": chat_id,
                "message_id": message.get("message_id")})
        except Exception:
            pass
        return
    if text.strip().lower() == "o":
        # "o" within 60 seconds of a product post (before or after, like 🔥) means the price
        # needs "- or Less" (user, 2026-12-16). Wait for any
        # in-flight product in this chat, then edit both versions.
        with chat_lock(chat_id):
            pair = LAST_PAIR.get(chat_id)
            if pair:
                within = time.time() - pair["ts"] <= 60
                if not within and pair.get("msg_date") and message.get("date"):
                    within = message["date"] - pair["msg_date"] <= 60
                if within:
                    caption = _add_or_less_html(pair.get("caption"))
                    whatsapp = _add_or_less_whatsapp(pair.get("whatsapp"))
                    ids = [i for i in pair["ids"] if i]
                    try:
                        if caption and ids:
                            telegram.call("editMessageCaption", {
                                "chat_id": chat_id,
                                "message_id": ids[0],
                                "caption": caption[:1024],
                                "parse_mode": "HTML"})
                    except Exception as exc:
                        print(f"or-less caption edit failed: {exc}",
                              flush=True)
                    try:
                        if whatsapp and len(ids) > 1:
                            telegram.call("editMessageText", {
                                "chat_id": chat_id,
                                "message_id": ids[1],
                                "text": f"<code>{html.escape(whatsapp)}</code>",
                                "parse_mode": "HTML",
                                "link_preview_options":
                                    {"is_disabled": True},
                                "reply_markup": {"inline_keyboard": [[
                                    {"text": "✓ Done — delete both",
                                     "callback_data":
                                         f"delpair:{ids[0]}"}]]}})
                    except Exception as exc:
                        print(f"or-less text edit failed: {exc}",
                              flush=True)
                    pair["caption"] = caption
                    pair["whatsapp"] = whatsapp
                    print(f"or-less added chat={chat_id} ids={ids}",
                          flush=True)
                else:
                    OR_LESS_PENDING[chat_id] = {
                        "ts": time.time(), "date": message.get("date")}
            else:
                OR_LESS_PENDING[chat_id] = {
                    "ts": time.time(), "date": message.get("date")}
        try:
            telegram.call("deleteMessage", {
                "chat_id": chat_id,
                "message_id": message.get("message_id")})
        except Exception:
            pass
        return
    origin = message.get("forward_origin") or {}
    origin_chat = (origin.get("sender_chat") or {}).get("id")
    origin_msg = origin.get("message_id")
    if origin_chat is None and message.get("forward_from_chat"):
        origin_chat = message["forward_from_chat"].get("id")
        origin_msg = message.get("forward_from_message_id")
    if (origin_chat in state.get("editing_chats", [])
            and origin_chat != chat_id and origin_msg):
        # Forwarded out of the editing group (photo OR text
        # version): delete both bot messages 5 minutes later.
        ids = [origin_msg]
        for pair in state.get("corrected_pairs", []):
            if (pair["chat_id"] == origin_chat
                    and origin_msg in pair["ids"]):
                ids = pair["ids"]
                break
        for message_id in ids:
            state["pending_deletes"].append({
                "chat_id": origin_chat, "message_id": message_id,
                "due": time.time() + 300})
        save_state(state)
        print(f"forward detected, editing copy {origin_msg} "
              f"deletes in 5m", flush=True)
        return
    photos = message.get("photo") or []
    document = message.get("document") or {}
    file_id = None
    if photos:
        file_id = photos[-1]["file_id"]
    elif (document.get("mime_type") or "").startswith("image/"):
        file_id = document["file_id"]
    if file_id:
        if not disk_ok():
            reply(chat_id, "Storage full, try again shortly.")
            return
        with chat_lock(chat_id):
            return handle_product_message(state, message, chat_id, file_id)


    urls = [u.rstrip(").,") for u in URL_RE.findall(text)]
    urls = [u for u in urls
            if urllib.parse.urlparse(u).hostname in ALLOWED_HOSTS]
    if text.startswith(("/start", "/help")) or not urls:
        reply(chat_id, HELP)
        return
    for url in urls:
        offer_resolutions(state, chat_id, url)


def handle_product_message(state, message, chat_id, file_id):
    wait = WAIT_PENDING.pop(chat_id, None)
    if wait:
        within = time.time() - wait["ts"] <= 5
        if not within and wait.get("date") and message.get("date"):
            within = message["date"] - wait["date"] <= 5
        if within:
            print(f"w wait 10s chat={chat_id}", flush=True)
            time.sleep(10)
            edited = EDITED_CAPTIONS.pop(
                (chat_id, message.get("message_id")), None)
            if edited:
                message = dict(message)
                message["caption"], message["caption_entities"] = edited
                print(f"w edited caption used chat={chat_id}",
                      flush=True)
    pending = OR_LESS_PENDING.pop(chat_id, None)
    _OR_LESS_LOCAL.apply = False
    if pending:
        within = time.time() - pending["ts"] <= 60
        if not within and pending.get("date") and message.get("date"):
            within = message["date"] - pending["date"] <= 60
        _OR_LESS_LOCAL.apply = bool(within)
        if within:
            print(f"or-less pending applied chat={chat_id}", flush=True)
    fire_pending = FIRE_PENDING.pop(chat_id, None)
    _FIRE_LOCAL.apply = False
    if fire_pending:
        within = time.time() - fire_pending["ts"] <= 60
        if not within and fire_pending.get("date") and message.get("date"):
            within = message["date"] - fire_pending["date"] <= 60
        _FIRE_LOCAL.apply = bool(within)
        if within:
            print(f"fire pending applied chat={chat_id}", flush=True)
    bold_pending = BOLD_PENDING.pop(chat_id, None)
    _BOLD_LOCAL.apply = False
    if bold_pending:
        within = time.time() - bold_pending["ts"] <= 60
        if not within and bold_pending.get("date") and message.get("date"):
            within = message["date"] - bold_pending["date"] <= 60
        _BOLD_LOCAL.apply = bool(within)
        if within:
            print(f"bold pending applied chat={chat_id}", flush=True)
    price_pending = PRICE_PENDING.pop(chat_id, None)
    _PRICE_LOCAL.value = None
    if price_pending:
        within = time.time() - price_pending["ts"] <= 60
        if not within and price_pending.get("date") and message.get("date"):
            within = message["date"] - price_pending["date"] <= 60
        if within:
            _PRICE_LOCAL.value = price_pending["price"]
            print(f"price pending applied chat={chat_id}", flush=True)
    if message.get("chat", {}).get("type") in ("group", "supergroup"):
        # Group (Stun Deals Editing): resize like direct posts
        # (1000x1000, product in middle half) and fix the title
        # -- delete list price, keep bold sale price -- then
        # delete the original (bots cannot edit others' msgs).
        caption = message.get("caption") or ""
        if chat_id not in state["editing_chats"]:
            state["editing_chats"].append(chat_id)
            save_state(state)
        # Always send back both versions, even if the list
        # price was already deleted by hand (2026-12-14).
        if caption.strip():
            with tempfile.TemporaryDirectory() as workdir:
                src = os.path.join(workdir, "in")
                telegram.download_file(file_id, src)
                dest = os.path.join(workdir, "product.jpg")
                resize_product_image(src, dest)
                sent = telegram.send_file(
                    "sendPhoto", chat_id, "photo", dest,
                    extra={"caption": caption_html(
                        caption, message.get("caption_entities")),
                        "parse_mode": "HTML"})
            pair_ids = [(sent.get("result") or {}).get("message_id")]
            whatsapp = caption_whatsapp(
                caption, message.get("caption_entities"))
            if whatsapp:
                # Second version: text only, WhatsApp *bold*,
                # attached as a reply to the first message so
                # multiple products never mix up.
                first_id = (sent.get("result") or {}).get("message_id")
                params = {"chat_id": chat_id,
                          "text": f"<code>{html.escape(whatsapp)}</code>",
                          "parse_mode": "HTML",
                          "link_preview_options": {"is_disabled": True}}
                if first_id:
                    params["reply_parameters"] = {
                        "message_id": first_id}
                    params["reply_markup"] = {"inline_keyboard": [[
                        {"text": "✓ Done — delete both",
                         "callback_data": f"delpair:{first_id}"}]]}
                text_sent = telegram.call("sendMessage", params)
                pair_ids.append(
                    (text_sent.get("result") or {}).get("message_id"))
            pair_ids = [i for i in pair_ids if i]
            LAST_PAIR[chat_id] = {
                "ids": pair_ids,
                "caption": caption_html(
                    caption, message.get("caption_entities")),
                "whatsapp": whatsapp,
                "ts": time.time(),
                "msg_date": message.get("date")}
            if pair_ids:
                state["corrected_pairs"] = (
                    state.get("corrected_pairs", [])[-199:]
                    + [{"chat_id": chat_id, "ids": pair_ids}])
                save_state(state)
            # Delete the user's original 30 seconds after the
            # corrected versions are sent (user, 2026-12-15).
            if message.get("message_id"):
                state["pending_deletes"].append({
                    "chat_id": chat_id,
                    "message_id": message["message_id"],
                    "due": time.time() + 30})
                save_state(state)
        return
    handle_product_image(chat_id, file_id,
                         message.get("caption"),
                         message.get("caption_entities"))
    return


def handle_callback(state, callback):
    chat_id = callback.get("message", {}).get("chat", {}).get("id")
    data = callback.get("data") or ""
    if chat_id is None:
        return
    if not data.startswith("delpair:"):
        try:
            telegram.call("answerCallbackQuery",
                          {"callback_query_id": callback.get("id")})
        except Exception:
            pass
    if data.startswith("delpair:"):
        # User copied/forwarded and tapped Done: delete both bot
        # messages (photo + this text) from the editing group.
        try:
            first_id = int(data.split(":", 1)[1])
        except ValueError:
            return
        ids = [first_id, callback.get("message", {}).get("message_id")]
        for pair in state.get("corrected_pairs", []):
            if pair["chat_id"] == chat_id and first_id in pair["ids"]:
                ids = pair["ids"]
                break
        ids = [i for i in ids if i]
        tap_t = time.time()
        # Duplicate taps are idempotent: claim the pair once,
        # later taps toast "Already deleted" and never re-delete.
        key = (chat_id, first_id)
        with DELETED_LOCK:
            already = key in DELETED_PAIRS or any(
                list(x) == [chat_id, first_id]
                for x in state.get("deleted_pairs", []))
            if not already:
                DELETED_PAIRS.add(key)
        if already:
            print(f"done button duplicate chat={chat_id} ids={ids} "
                  f"t={tap_t:.3f}", flush=True)
            try:
                telegram.call("answerCallbackQuery", {
                    "callback_query_id": callback.get("id"),
                    "text": "Already deleted ✓"}, timeout=10, retries=1)
            except Exception:
                pass
            return
        # Delete IMMEDIATELY, never behind the per-chat product
        # lock: ids are explicit, so a product still processing
        # in this chat cannot be overtaken or harmed. The old
        # 2s lock wait made every tap during a burst feel dead
        # and invited repeat taps (2026-12-19).
        print(f"done button chat={chat_id} ids={ids} t={tap_t:.3f}",
              flush=True)
        results = {}
        def _delete(message_id):
            try:
                telegram.call("deleteMessage", {
                    "chat_id": chat_id, "message_id": message_id},
                    timeout=10, retries=2)
                results[message_id] = True
            except Exception as exc:
                # not-found = already gone = success (idempotent)
                results[message_id] = (
                    True if "not found" in str(exc).lower()
                    else str(exc))
        threads = [threading.Thread(target=_delete, args=(i,))
                   for i in ids]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        ok = all(v is True for v in results.values())
        elapsed = time.time() - tap_t
        print(f"done button results={results} "
              f"elapsed={elapsed:.3f}s", flush=True)
        if ok:
            with STATE_LOCK:
                pairs = state.setdefault("deleted_pairs", [])
                if [chat_id, first_id] not in pairs:
                    pairs.append([chat_id, first_id])
                state["deleted_pairs"] = pairs[-200:]
                save_state(state)
        else:
            with DELETED_LOCK:
                DELETED_PAIRS.discard(key)  # allow a real retry tap
        try:
            telegram.call("answerCallbackQuery", {
                "callback_query_id": callback.get("id"),
                "text": "Deleted ✓" if ok else "Delete failed — tap again"},
                timeout=10, retries=1)
        except Exception:
            pass  # worker webhook toast already answered it
        return
    token, _, choice = data.partition(":")
    pending = state["pending"].get(token)
    if not pending or pending.get("chat_id") != chat_id:
        reply(chat_id, "That link expired. Send it again.")
        return
    info_json = pending.get("info_json")
    if choice == "best":
        handle_choice(chat_id, pending["url"], info_json=info_json)
    elif choice == "audio":
        handle_choice(chat_id, pending["url"], audio_only=True,
                      info_json=info_json)
    elif choice.startswith("res") and choice[3:].isdigit():
        handle_choice(chat_id, pending["url"],
                      max_height=int(choice[3:]), info_json=info_json)
    else:
        reply(chat_id, "That link expired. Send it again.")


def safe(fn, state, payload, job_id=None):
    if job_id is not None:
        JOB_STARTED[job_id] = time.time()
    ok = False
    try:
        fn(state, payload)
        ok = True
    except Exception as exc:
        print(f"[{time.strftime('%H:%M:%S')}] handler failed: {exc}",
              flush=True)
        if re.search(r"not modified|not found|bot was kicked|"
                     r"chat not found|forbidden", str(exc), re.I):
            ok = True  # permanent: goal reached/unfixable, ack ok
            return
        chat_id = (payload.get("chat", {}).get("id")
                   or payload.get("message", {}).get("chat", {}).get("id"))
        if chat_id:
            reply(chat_id, "Something went wrong. Send the link again.")
    finally:
        if job_id is not None:
            JOB_STARTED.pop(job_id, None)
            CLAIMED.pop(job_id, None)  # stop /extend either way
            if ok:
                FAILED_JOBS.discard(job_id)
                with STATE_LOCK:
                    state["jobs"] = [j for j in state["jobs"]
                                     if j["id"] != job_id]
                    done = state.setdefault("done_jobs", [])
                    if job_id not in done:
                        done.append(job_id)
                    state["done_jobs"] = done[-200:]
                    save_state(state)
                BOOT_STATS["drained"] += 1
                BOOT_STATS["last_ack"] = time.time()
                if WAKE_ACK[0]:
                    try:
                        WAKE_ACK[0]([job_id])
                    except Exception as exc:
                        print(f"wake ack error: {exc}", flush=True)
            else:
                # Failed/interrupted: NEVER /ack, never done_jobs.
                # Job stays journaled; visibility expiry redelivers,
                # worker dead-letters after N attempts.
                FAILED_JOBS.add(job_id)
                print(f"job {job_id} failed: not acked, "
                      f"awaiting redelivery", flush=True)


USAGE_PATH = os.path.join(BASE, "usage.json")


def record_usage(nbytes):
    """Track total media bytes relayed, so bandwidth use is visible."""
    try:
        with STATE_LOCK:
            try:
                with open(USAGE_PATH) as handle:
                    usage = json.load(handle)
            except (OSError, ValueError):
                usage = {"bytes": 0, "files": 0}
            usage["bytes"] += nbytes
            usage["files"] += 1
            with open(USAGE_PATH, "w") as handle:
                json.dump(usage, handle)
        return usage["bytes"]
    except OSError:
        return None


def heartbeat():
    try:
        with open(HEARTBEAT_PATH, "w") as handle:
            handle.write(str(time.time()))
    except OSError:
        pass


def dispatch(state, kind, payload, job_id=None):
    if SHUTTING_DOWN[0]:
        print(f"shutdown: not dispatching job {job_id}", flush=True)
        return
    fn = handle_message if kind == "message" else handle_callback
    threading.Thread(target=safe, args=(fn, state, payload, job_id),
                     daemon=True).start()


def ingest_update(state, update):
    """Journal + dispatch one Telegram update (polling or wake queue)."""
    if update.get("edited_message"):
        em = update["edited_message"]
        EDITED_CAPTIONS[(em.get("chat", {}).get("id"),
                         em.get("message_id"))] = (
            em.get("caption") or em.get("text") or "",
            em.get("caption_entities") or em.get("entities"))
        state["offset"] = max(state["offset"], update["update_id"] + 1)
        save_state(state)
        return "ack"
    if update.get("message") or update.get("channel_post"):
        kind, payload = "message", (
            update.get("message") or update["channel_post"])
    elif update.get("callback_query"):
        kind, payload = "callback", update["callback_query"]
    else:
        state["offset"] = max(state["offset"], update["update_id"] + 1)
        save_state(state)
        return "ack"
    # Dedupe done AND in-flight: a repeated delivery while the
    # handler is still running must not fire again (2026-12-17).
    if update["update_id"] in state.get("done_jobs", []):
        return "ack"
    if any(j["id"] == update["update_id"] for j in state["jobs"]):
        if update["update_id"] in FAILED_JOBS:
            FAILED_JOBS.discard(update["update_id"])
            dispatch(state, kind, payload, update["update_id"])
            return True  # redelivery of failed job: reprocess
        return "wait"  # running: do NOT ack
    if update["update_id"] < state["offset"] - 1000:
        return "ack"  # stale redelivery, already confirmed past it
    job = {"id": update["update_id"], "kind": kind, "payload": payload}
    with STATE_LOCK:
        state["jobs"] = [j for j in state["jobs"]
                         if j["id"] != job["id"]] + [job]
        state["jobs"] = state["jobs"][-50:]
        state["offset"] = max(state["offset"], update["update_id"] + 1)
        save_state(state)
    dispatch(state, kind, payload, job["id"])
    return True


_WAKE_CFG = {"mtime": None, "cfg": None}
def wake_config():
    if os.environ.get("QUEUE_SECRET"):
        return {"worker_url": os.environ.get(
                    "WORKER_URL",
                    "https://clipfromlinkbot-wake.yoseftgandl.workers.dev"),
                "queue_secret": os.environ["QUEUE_SECRET"]}
    path = os.path.join(BASE, "wake.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        _WAKE_CFG.update(mtime=None, cfg=None)
        return None
    if _WAKE_CFG["mtime"] == mtime:
        return _WAKE_CFG["cfg"]
    try:
        with open(path) as handle:
            cfg = json.load(handle)
    except (OSError, ValueError):
        cfg = None
    _WAKE_CFG.update(mtime=mtime, cfg=cfg)
    return cfg


def wake_drain_loop(state, webhook_mode=False):
    """DO inbox consumer (webhook mode only; polling touches the
    worker zero times). Long-poll GET /pull?wait=25, client
    timeout 30s; silent pull death reconnects immediately.
    Ack ONLY after ingest journaled+fsynced. Un-acked jobs
    re-serve after 60s visibility timeout; ingest dedupes on
    update_id (done + in-flight)."""
    if not webhook_mode:
        print("wake drain: idle (polling mode, worker untouched)",
              flush=True)
        return
    import http.client
    import urllib.error
    import urllib.request
    def _req(cfg, path, body=None):
        return urllib.request.Request(
            cfg["worker_url"].rstrip("/") + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {cfg['queue_secret']}",
                     "User-Agent": "ClipFromLinkBot/1.0",
                     "Accept-Encoding": "gzip",
                     "Content-Type": "application/json"},
            method="POST" if body is not None else "GET")
    def _open(cfg, path, body=None, timeout=30):
        """Fresh connection per attempt; immediate short-backoff
        retry (0.5/1/2s) on proxy network drops -- RemoteDisconnected,
        IncompleteRead, reset/timeout, worker 5xx. A hung/dead pull
        must never stall the queue behind a 30-60s backoff
        (2026-12-18: 8 queued posts waited on IncompleteRead).
        Ack retries are idempotent (same ids re-acked)."""
        last = None
        for attempt, delay in enumerate((0.5, 1, 2, 0)):
            start = time.time()
            try:
                with urllib.request.urlopen(
                        _req(cfg, path, body), timeout=timeout) as resp:
                    raw = resp.read()
                    status = resp.status
                    if resp.headers.get("Content-Encoding") == "gzip":
                        import gzip as _gzip
                        raw = _gzip.decompress(raw)
                    if path.startswith("/pull"):
                        end = time.time()
                        print(f"pull_req start={start:.3f} end={end:.3f} "
                              f"status={status} duration={end-start:.3f} "
                              f"attempt={attempt} bytes={len(raw)}",
                              flush=True)
                    return raw
            except urllib.error.HTTPError as exc:
                if path.startswith("/pull"):
                    end = time.time()
                    print(f"pull_req start={start:.3f} end={end:.3f} "
                          f"status={exc.code} duration={end-start:.3f} "
                          f"attempt={attempt} error=HTTPError",
                          flush=True)
                if exc.code < 500:
                    raise
                last = exc
            except (http.client.RemoteDisconnected,
                    http.client.IncompleteRead,
                    ConnectionError, TimeoutError, OSError) as exc:
                if path.startswith("/pull"):
                    end = time.time()
                    print(f"pull_req start={start:.3f} end={end:.3f} "
                          f"status=error duration={end-start:.3f} "
                          f"attempt={attempt} "
                          f"error={type(exc).__name__}: {exc}",
                          flush=True)
                last = exc
            if delay:
                time.sleep(delay)
        raise last
    session = uuid.uuid4().hex
    epoch = int(time.time() * 1000)
    print(f"wake consumer {session[:8]} epoch={epoch}", flush=True)
    def _ack(ids):
        cfg = wake_config()
        if cfg:
            _open(cfg, "/ack", {"ids": ids}, timeout=10)
    WAKE_ACK[0] = _ack
    def _release(ids):
        cfg = wake_config()
        if cfg and ids:
            _open(cfg, "/extend", {"ids": ids, "session": session,
                                   "release": True}, timeout=5)
    WAKE_RELEASE[0] = _release
    def _extend_loop():
        while True:
            time.sleep(5)
            ids = list(CLAIMED)
            if not ids:
                continue
            cfg = wake_config()
            if not cfg:
                continue
            try:
                _open(cfg, "/extend",
                      {"ids": ids, "session": session}, timeout=10)
            except Exception as exc:
                print(f"wake extend error: {exc}", flush=True)
    threading.Thread(target=_extend_loop, daemon=True).start()
    last_ping = 0
    errors = 0
    while True:
        cfg = wake_config()
        if not cfg:
            time.sleep(30)
            continue
        if time.time() - last_ping >= 30:
            last_ping = time.time()
            try:
                _open(cfg, "/heartbeat", {"session": session, "epoch": epoch}, timeout=10)
            except Exception as exc:
                print(f"wake heartbeat error: {exc}", flush=True)
        try:
            if BOOT_STATS["found_at_boot"] is None:
                try:
                    health = json.loads(_open(cfg, "/health", timeout=5))
                    BOOT_STATS["found_at_boot"] = health.get("queue_depth", 0)
                except Exception:
                    BOOT_STATS["found_at_boot"] = -1
            pull_id = uuid.uuid4().hex
            payload = json.loads(
                _open(cfg, f"/pull?wait=10&limit=2&session={session}&epoch={epoch}&pull_id={pull_id}", timeout=13))
            updates = payload.get("updates", [])
            expired = payload.get("expired", [])
            if updates or expired:
                print(f"wake queue: draining {len(updates)} update(s), "
                      f"{len(expired)} expired", flush=True)
            ack_ids = []
            for update in sorted(updates,
                                 key=lambda u: u.get("_seq", 0)):
                update.pop("_attempts", None)
                update.pop("_seq", None)
                update.pop("_enqueued_at", None)
                # Claim held while job runs: /extend every 5s,
                # ack on completion (safe finally). Dedupe/no-op
                # ingests ack immediately.
                if BOOT_STATS["last_ack"]:
                    BOOT_STATS["max_gap"] = max(
                        BOOT_STATS["max_gap"],
                        time.time() - BOOT_STATS["last_ack"])
                CLAIMED[update["update_id"]] = True
                result = ingest_update(state, update)
                if result == "ack":
                    CLAIMED.pop(update["update_id"], None)
                    ack_ids.append(update["update_id"])
                elif result == "wait":
                    CLAIMED.pop(update["update_id"], None)
            for update in expired:
                # >2h: one honest failure reply, never a late post.
                msg = (update.get("message")
                       or update.get("channel_post") or {})
                chat_id = (msg.get("chat") or {}).get("id")
                if chat_id:
                    reply(chat_id, "That was queued too long while "
                          "the bot was down — please resend.")
                ack_ids.append(update["update_id"])
            if BOOT_STATS["first_pull"] is None:
                BOOT_STATS["first_pull"] = len(updates) + len(expired)
                BOOT_STATS["time_to_first_pull"] = (
                    time.time() - BOOT_STATS["boot_t0"])
            if ack_ids:
                _open(cfg, "/ack", {"ids": ack_ids}, timeout=10)
                BOOT_STATS["last_ack"] = time.time()
            if (not updates and not expired
                    and not BOOT_STATS["logged"]):
                BOOT_STATS["logged"] = True
                _ttfp = BOOT_STATS["time_to_first_pull"]
                print(f"boot, first_pull {BOOT_STATS['first_pull'] or 0}, "
                      f"found_at_boot {BOOT_STATS['found_at_boot']}, "
                      f"drained {BOOT_STATS['drained']}, "
                      f"max_gap {BOOT_STATS['max_gap']:.2f}, "
                      f"lost 0, "
                      f"down_since {BOOT_STATS['down_since']}, "
                      f"wake_source {BOOT_STATS['wake_source']}, "
                      f"time_to_first_pull "
                      f"{_ttfp:.2f}" if _ttfp is not None else
                      f"boot, first_pull {BOOT_STATS['first_pull'] or 0}, "
                      f"found_at_boot {BOOT_STATS['found_at_boot']}, "
                      f"drained {BOOT_STATS['drained']}, "
                      f"max_gap {BOOT_STATS['max_gap']:.2f}, lost 0, "
                      f"down_since {BOOT_STATS['down_since']}, "
                      f"wake_source {BOOT_STATS['wake_source']}, "
                      f"time_to_first_pull None", flush=True)
            errors = 0
            # Empty pull = wait elapsed or silent death: reconnect
            # immediately, no sleep.
        except Exception as exc:
            errors += 1
            if errors == 1 or errors % 30 == 0:
                print(f"wake drain error x{errors}: {exc}", flush=True)
            # Cap ~5s: queue must drain seconds after recovery,
            # never sit behind a long backoff.
            time.sleep(min(5, 0.5 * 2 ** min(errors - 1, 3)))


def startup_self_check(state):
    """Log-only self-check: never refuse jobs on non-critical
    failure, but make boot health visible in one line."""
    checks = {}
    try:
        me = telegram.call("getMe", timeout=10, retries=1)
        checks["getMe"] = bool(me.get("ok"))
    except Exception as exc:
        checks["getMe"] = f"fail:{exc}"
    try:
        info = telegram.call("getWebhookInfo", timeout=10, retries=1)
        checks["webhook"] = bool((info.get("result") or {}).get("url"))
    except Exception:
        checks["webhook"] = "unknown"
    try:
        checks["disk_free_mb"] = shutil.disk_usage(BASE).free // 1048576
    except OSError:
        checks["disk_free_mb"] = "unknown"
    for name, path in (("yt-dlp", YT_DLP), ("gallery-dl", GALLERY_DL)):
        try:
            out = subprocess.run([path, "--version"], capture_output=True,
                                 text=True, timeout=15)
            checks[name] = out.stdout.strip().splitlines()[0][:40]
        except Exception:
            checks[name] = "missing"
    try:
        out = subprocess.run(["ffmpeg", "-version"], capture_output=True,
                             text=True, timeout=15)
        checks["ffmpeg"] = out.stdout.strip().splitlines()[0][:40]
    except Exception:
        checks["ffmpeg"] = "missing"
    checks["journal_jobs"] = len(state.get("jobs", []))
    checks["offset"] = state.get("offset")
    print(f"startup self-check: {checks}", flush=True)
    return checks


def main():
    state = load_state()
    STATE_REF[0] = state
    def _sigterm(signum, frame):
        # Graceful shutdown: stop new dispatch, flush journal.
        # In-flight jobs stay journaled and replay on restart.
        SHUTTING_DOWN[0] = True
        try:
            if WAKE_RELEASE[0] and CLAIMED:
                WAKE_RELEASE[0](list(CLAIMED))
        except Exception:
            pass
        try:
            with STATE_LOCK:
                save_state(state)
        except Exception:
            pass
        print("SIGTERM: state flushed, exiting", flush=True)
        os._exit(0)
    signal.signal(signal.SIGTERM, _sigterm)
    # Durable boot/gap log: VM replacement count + gap durations
    # for the 2026-12-25 standby decision (>3/day, gap >5min).
    try:
        _gap = None
        if os.path.exists(HEARTBEAT_PATH):
            _mt = os.path.getmtime(HEARTBEAT_PATH)
            _gap = int(time.time() - _mt)
            # down_since = last heartbeat before this boot, not boot
            BOOT_STATS["down_since"] = time.strftime(
                "%Y-%m-%dT%H:%M:%S%z", time.localtime(_mt))
        BOOT_STATS["wake_source"] = os.environ.get(
            "WAKE_SOURCE", "unknown")
        with open(os.path.join(BASE, "boot-log.txt"), "a") as _fh:
            _fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} "
                      f"boot gap_seconds={_gap} "
                      f"down_since={BOOT_STATS['down_since']} "
                      f"wake_source={BOOT_STATS['wake_source']}\n")
    except OSError:
        pass
    heartbeat()
    print(f"boot: state loaded {time.strftime('%H:%M:%S')}", flush=True)
    _t0 = time.time()
    startup_self_check(state)
    print(f"boot: self-check {time.time()-_t0:.1f}s", flush=True)
    print(f"[{time.strftime('%H:%M:%S')}] ClipFromLinkBot polling",
          flush=True)
    # Replay anything that was mid-flight when the process/VM died:
    # offset was already advanced, so Telegram will not resend it.
    for job in list(state["jobs"]):
        if job["id"] in state.get("done_jobs", []):
            continue
        print(f"replaying unfinished job {job['id']}", flush=True)
        dispatch(state, job["kind"], job["payload"], job["id"])
    def heartbeat_loop():
        checks = 0
        while True:
            heartbeat()
            checks += 1
            if checks % 60 == 0:  # ~5 min: prove Telegram reachable
                try:
                    telegram.call("getMe", timeout=10, retries=1)
                    POLL_FAILURES[0] = 0
                except Exception as exc:
                    print(f"self-check failed: {exc}", flush=True)
            time.sleep(5)
    threading.Thread(target=heartbeat_loop, daemon=True).start()
    # Webhook mode: Telegram rejects getUpdates while a webhook is
    # set, so detect it and rely on the wake-worker queue instead.
    # Detect BEFORE starting the drain thread: in polling mode the
    # drain must not touch the worker at all (KV quota, see
    # wake_drain_loop).
    webhook_mode = False
    if os.environ.get("BOT_FORCE_POLLING"):
        # Standalone polling (e.g. GitHub Actions): take over from any
        # webhook front door so Telegram delivers updates to us.
        try:
            telegram.call("deleteWebhook",
                          {"drop_pending_updates": False},
                          timeout=10, retries=2)
            print("webhook removed, polling takeover", flush=True)
        except Exception as exc:
            print(f"deleteWebhook failed: {exc}", flush=True)
    else:
        try:
            info = telegram.call("getWebhookInfo", timeout=10, retries=1)
            webhook_mode = bool((info.get("result") or {}).get("url"))
        except Exception:
            webhook_mode = False
    print(f"mode: {'webhook+wake-queue' if webhook_mode else 'polling'}",
          flush=True)
    threading.Thread(target=wake_drain_loop,
                     args=(state, webhook_mode), daemon=True).start()
    while True:
        heartbeat()
        try:
            if webhook_mode:
                result = {"result": []}
                time.sleep(0.5)
            else:
                result = telegram.call(
                    "getUpdates",
                    {"offset": state["offset"], "timeout": 0,
                     "allowed_updates": ["message", "edited_message",
                                         "channel_post",
                                         "callback_query"]},
                    timeout=15, retries=2)
            for update in result.get("result", []):
                ingest_update(state, update)
            heartbeat()
            due = [d for d in state["pending_deletes"]
                   if d["due"] <= time.time()]
            if due:
                state["pending_deletes"] = [
                    d for d in state["pending_deletes"]
                    if d["due"] > time.time()]
                save_state(state)
                for item in due:
                    try:
                        telegram.call("deleteMessage", {
                            "chat_id": item["chat_id"],
                            "message_id": item["message_id"]})
                    except Exception:
                        pass
            POLL_FAILURES[0] = 0
            # Hung handler (>3 min) -> exit, wrapper restarts clean;
            # journal replays unfinished work, done_jobs dedupes.
            hung = [j for j, t in JOB_STARTED.items()
                    if time.time() - t > 180]
            if hung:
                print(f"hung jobs {hung}, restarting", flush=True)
                os._exit(1)
            if not result.get("result"):
                time.sleep(0.1)
        except Exception as exc:
            # A dropped Telegram/proxy connection is not a dead bot:
            # keep polling instead of letting the watchdog kill us.
            heartbeat()
            print(f"[{time.strftime('%H:%M:%S')}] poll error: {exc}",
                  flush=True)
            POLL_FAILURES[0] += 1
            if POLL_FAILURES[0] >= 30:
                print("30 poll failures, restarting", flush=True)
                os._exit(1)
            time.sleep(0.5)


if __name__ == "__main__":
    # Single instance only: duplicates exit instead of double-replying.
    _lock = open(os.path.join(BASE, "bot.lock"), "w")
    try:
        fcntl.flock(_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another bot instance is running, exiting", flush=True)
        sys.exit(3)
    main()
