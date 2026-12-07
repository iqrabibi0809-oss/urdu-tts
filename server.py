#!/usr/bin/env python3
"""
Urdu + English Text to Speech - local website server (v2).

Standard library only, plus edge-tts (see requirements.txt), which uses
Microsoft's free neural voices:
    ur-PK-UzmaNeural (female, Urdu)   ur-PK-AsadNeural (male, Urdu)
    en-US-AriaNeural (female, English)  en-US-GuyNeural (male, English)

Run:  python server.py   then open http://localhost:8000
Render free edition: when the PORT environment variable is set (Render
sets it automatically), the server listens on 0.0.0.0 at that port
instead, so Render can route visitor traffic to it.

How generation works:
  POST /api/tts  {text, voice: "uzma"|"asad"|"aria"|"guy", rate: -20..+50}
  -> the text is split into sentence-safe chunks, each chunk is generated
     with edge-tts, the MP3 parts are joined into ONE MP3, and the reply
     gives playback/download URLs:
       {"id": ..., "mp3_url": "/api/audio/<id>.mp3",
        "srt_url": "/api/audio/<id>.srt", "chunks": n}
  Generated files are kept in memory/temp storage for 10 minutes, then
  deleted automatically.

  POST /api/translate  {text}   (English, up to 5,000 characters)
  -> translates English to Urdu using free translation services
     (Google Translate's free endpoint first, MyMemory as fallback),
     using ONLY the Python standard library (urllib) - no extra
     dependencies. Returns {"translated": "..."}.
     These are free, unofficial machine-translation services: they can
     change, rate-limit or go offline, and the result should be checked
     before professional use.

Blogger edition: this backend also answers CORS preflight requests
and sends Access-Control-Allow-Origin headers on every /api/* reply,
so the tool can be embedded in a Blogger (blogspot) page and call this
server cross-origin. Set nothing here - the Blogger page carries the
single BACKEND_URL setting.

Honest note: edge-tts is an UNOFFICIAL route to Microsoft's voices.
Microsoft can change or block it at any time, and some networks/proxies
block the voice service (speech.platform.bing.com). When that happens
this API returns a clean error and the web page offers a browser-voice
preview fallback instead.
"""
import asyncio
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlparse

BASE = os.path.dirname(os.path.abspath(__file__))

# If a vendor/ folder sits next to this file (the Windows NO-INSTALL
# edition), use it FIRST so the bundled python finds edge-tts with no
# pip install. On a Linux cloud server there is no vendor/ folder -
# this block is then skipped and edge-tts comes from the virtual
# environment created by pip (see setup.sh). Either way the import
# below either works or produces the helpful error messages.
_VENDOR = os.path.join(BASE, "vendor")
if os.path.isdir(_VENDOR) and _VENDOR not in sys.path:
    sys.path.insert(0, _VENDOR)

PORT = int(os.environ.get("PORT", "8000"))

# Render (and most cloud hosts) tell the app which port to listen on
# through the PORT environment variable, and route outside traffic to
# it - so when PORT is set we must listen on all interfaces (0.0.0.0).
# When PORT is not set (running on a home PC) we keep the original
# behaviour: localhost only, port 8000.
_ON_CLOUD = "PORT" in os.environ
HOST = "0.0.0.0" if _ON_CLOUD else "127.0.0.1"
MAX_TEXT = 10000
MAX_CHUNK = 700           # characters per edge-tts request
RESULT_TTL = 600          # seconds to keep a generated MP3/SRT
CHUNK_TIMEOUT = 45        # seconds per chunk
TOTAL_TIMEOUT = 240       # seconds per whole request

VOICES = {
    "uzma": "ur-PK-UzmaNeural",
    "asad": "ur-PK-AsadNeural",
    "aria": "en-US-AriaNeural",
    "guy": "en-US-GuyNeural",
}

MAX_TRANSLATE = 5000        # characters accepted by /api/translate
TRANSLATE_CHUNK = 450       # characters per translation request
TRANSLATE_TIMEOUT = 20      # seconds per translation request

# Only a couple of generations at a time - the voice service is a shared
# free route and long texts already take a while.
_gen_slots = threading.Semaphore(2)
_translate_slots = threading.Semaphore(2)

# id -> {"mp3": path, "srt": path, "created": float, "voice": str}
_results = {}
_results_lock = threading.Lock()
_tmpdir = tempfile.mkdtemp(prefix="urdu-tts-")


# ---------------------------------------------------------------- chunking
SENTENCE_END = "۔؟?!.\n"
# Split keeping the punctuation attached to the sentence it ends.
_SENT_SPLIT_RE = re.compile(r"[^۔؟?!.\n]+[۔؟?!.\n]*")


def split_sentences(text):
    """Split text into sentences on Urdu and Latin sentence punctuation."""
    parts = [m.group(0) for m in _SENT_SPLIT_RE.finditer(text or "")]
    return [p for p in parts if p.strip()]


def _hard_split(piece, max_chars):
    """Split an over-long sentence on commas / spaces, losing nothing."""
    out = []
    rest = piece
    while len(rest) > max_chars:
        cut = -1
        for sep in ("،", ",", "؛", ";", " "):
            idx = rest.rfind(sep, 0, max_chars)
            if idx > max_chars // 3:
                cut = idx + 1
                break
        if cut <= 0:
            cut = max_chars
        out.append(rest[:cut])
        rest = rest[cut:]
    if rest:
        out.append(rest)
    return out


def split_text(text, max_chars=MAX_CHUNK):
    """Split long text into chunks of at most max_chars, on sentence
    boundaries where possible. Joining the chunks returns the input
    (apart from whitespace normalisation between chunks)."""
    text = (text or "").strip()
    if not text:
        return []
    chunks, current = [], ""
    for sentence in split_sentences(text):
        sentence = sentence.strip()
        if not sentence:
            continue
        pieces = [sentence] if len(sentence) <= max_chars else _hard_split(sentence, max_chars)
        for piece in pieces:
            piece = piece.strip()
            if not piece:
                continue
            if current and len(current) + 1 + len(piece) > max_chars:
                chunks.append(current)
                current = piece
            elif current:
                current = current + " " + piece
            else:
                current = piece
    if current:
        chunks.append(current)
    return chunks


# ---------------------------------------------------------------- SRT
def _srt_time(seconds):
    seconds = max(0.0, float(seconds))
    ms = int(round((seconds - int(seconds)) * 1000))
    total = int(seconds)
    if ms == 1000:
        total += 1
        ms = 0
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return "%02d:%02d:%02d,%03d" % (h, m, s, ms)


def build_srt(chunk_texts, chunk_boundaries, chunk_audio_seconds):
    """Build an SRT subtitle file.

    Best-effort, honestly: when edge-tts returns word boundaries for a
    chunk we use those REAL timings, grouped into short captions. When a
    chunk has no boundaries we fall back to one caption per chunk using
    an ESTIMATED duration (about 13 characters per second of Urdu speech)
    - those timings are approximate, not measured.
    Returns the SRT text, or "" if nothing usable was produced.
    """
    entries = []
    clock = 0.0
    for i, text in enumerate(chunk_texts):
        bounds = chunk_boundaries[i] if i < len(chunk_boundaries) else []
        audio_secs = chunk_audio_seconds[i] if i < len(chunk_audio_seconds) else 0.0
        if bounds:
            # group words into captions of up to ~10 words
            group, g_start = [], None
            for word, start, dur in bounds:
                if g_start is None:
                    g_start = start
                group.append(word)
                if len(group) >= 10:
                    entries.append((clock + g_start, clock + start + dur, " ".join(group)))
                    group, g_start = [], None
            if group:
                last_start, last_dur = bounds[-1][1], bounds[-1][2]
                entries.append((clock + g_start, clock + last_start + last_dur,
                                " ".join(group)))
            clock += audio_secs if audio_secs > 0 else (bounds[-1][1] + bounds[-1][2])
        else:
            est = max(1.5, len(text) / 13.0)
            entries.append((clock, clock + est, text))
            clock += audio_secs if audio_secs > 0 else est
    if not entries:
        return ""
    lines = []
    for n, (start, end, text) in enumerate(entries, 1):
        if end <= start:
            end = start + 0.5
        lines.append(str(n))
        lines.append("%s --> %s" % (_srt_time(start), _srt_time(end)))
        lines.append(text)
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- TTS engine
async def _generate_chunk(text, voice_name, rate_str):
    """Generate one chunk. Returns (mp3_bytes, [(word, start_s, dur_s)], approx_seconds)."""
    import edge_tts  # imported lazily so the site still serves without it

    communicate = edge_tts.Communicate(text, voice_name, rate=rate_str)
    audio = bytearray()
    bounds = []
    async for part in communicate.stream():
        if part["type"] == "audio":
            audio.extend(part["data"])
        elif part["type"] == "WordBoundary":
            # offset/duration arrive in 100-nanosecond units
            bounds.append((part.get("text", ""),
                           part["offset"] / 10_000_000.0,
                           part["duration"] / 10_000_000.0))
    if not audio:
        raise RuntimeError("The voice service returned no audio for a part of the text.")
    approx = bounds[-1][1] + bounds[-1][2] if bounds else max(1.5, len(text) / 13.0)
    return bytes(audio), bounds, approx


async def _generate_all(chunks, voice_name, rate_str):
    mp3_parts, all_bounds, all_secs = [], [], []
    for chunk in chunks:
        data, bounds, secs = await asyncio.wait_for(
            _generate_chunk(chunk, voice_name, rate_str), timeout=CHUNK_TIMEOUT)
        mp3_parts.append(data)
        all_bounds.append(bounds)
        all_secs.append(secs)
    # MP3 frames can be joined by simple concatenation and players read
    # the result as one continuous file.
    return b"".join(mp3_parts), all_bounds, all_secs


def generate_tts(text, voice_key, rate_percent):
    """Synchronous wrapper used by the HTTP handler."""
    chunks = split_text(text)
    rate_str = "%+d%%" % int(rate_percent)
    mp3, bounds, secs = asyncio.run(asyncio.wait_for(
        _generate_all(chunks, VOICES[voice_key], rate_str), timeout=TOTAL_TIMEOUT))
    srt = ""
    try:
        srt = build_srt(chunks, bounds, secs)
    except Exception:
        srt = ""  # subtitles are best-effort; never block the MP3
    return mp3, srt, len(chunks)


# ---------------------------------------------------------------- translation
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def split_translate_chunks(text, max_chars=TRANSLATE_CHUNK):
    """Split English text into chunks of at most max_chars on sentence
    boundaries where possible, losing nothing."""
    return split_text(text, max_chars=max_chars)


def _fetch_json(url, timeout=TRANSLATE_TIMEOUT):
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _translate_google(chunk):
    """Google Translate free (gtx) endpoint. Returns translated text or
    raises on any failure / empty result."""
    qs = urllib.parse.urlencode({
        "client": "gtx", "sl": "en", "tl": "ur", "dt": "t", "q": chunk,
    })
    data = _fetch_json("https://translate.googleapis.com/translate_a/single?" + qs)
    parts = []
    for seg in (data[0] if data and data[0] else []):
        if seg and seg[0]:
            parts.append(seg[0])
    out = "".join(parts).strip()
    if not out:
        raise RuntimeError("Google Translate returned an empty result.")
    return out


def _translate_mymemory(chunk):
    """MyMemory fallback. Returns translated text or raises.
    Note: when its free daily quota is used up, MyMemory still answers
    but with responseStatus 429 and a warning sentence in place of the
    translation - that warning must never be shown as a 'translation',
    so anything but a clean 200 counts as a failure here."""
    qs = urllib.parse.urlencode({"q": chunk, "langpair": "en|ur"})
    data = _fetch_json("https://api.mymemory.translated.net/get?" + qs)
    out = ((data.get("responseData") or {}).get("translatedText") or "").strip()
    if str(data.get("responseStatus")) != "200" or not out \
            or out.upper().startswith(("MYMEMORY WARNING", "INVALID", "NO QUERY")):
        raise RuntimeError("MyMemory could not translate this chunk "
                           "(status %s - free quota may be used up)."
                           % data.get("responseStatus"))
    return out


def translate_text(text):
    """Translate English text to Urdu, chunk by chunk. Tries Google
    Translate first for each chunk, falls back to MyMemory for that
    chunk. Raises RuntimeError if a chunk fails on both services."""
    chunks = split_translate_chunks(text)
    out = []
    for chunk in chunks:
        try:
            out.append(_translate_google(chunk))
        except Exception:
            out.append(_translate_mymemory(chunk))  # raises if this fails too
    return " ".join(out)


def _cleanup_old():
    now = time.time()
    with _results_lock:
        stale = [k for k, v in _results.items() if now - v["created"] > RESULT_TTL]
        for k in stale:
            item = _results.pop(k)
            for key in ("mp3", "srt"):
                try:
                    if item.get(key):
                        os.remove(item[key])
                except OSError:
                    pass


# ---------------------------------------------------------------- HTTP
class Handler(SimpleHTTPRequestHandler):
    server_version = "UrduTTS/2.1-cloud"

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=BASE, **kw)

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path, ctype, download_name=None):
        if not path or not os.path.isfile(path):
            self.send_json({"error": "That file has expired. Please generate it again."}, 404)
            return
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        if download_name:
            self.send_header("Content-Disposition",
                             'attachment; filename="%s"' % download_name)
        self.end_headers()
        with open(path, "rb") as fh:
            while True:
                block = fh.read(1024 * 256)
                if not block:
                    break
                self.wfile.write(block)

    def do_OPTIONS(self):
        # CORS preflight for the Blogger front-end: Blogger pages live on
        # a different origin (blogspot.com) and the browser checks this
        # route before it will send a POST with a JSON body.
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Max-Age", "86400")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_json({"error": "Not found"}, 404)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/audio/"):
            _cleanup_old()
            name = parsed.path.rsplit("/", 1)[-1]
            m = re.match(r"^([A-Za-z0-9_-]+)\.(mp3|srt)$", name)
            if not m:
                self.send_json({"error": "Not found"}, 404)
                return
            with _results_lock:
                item = _results.get(m.group(1))
            if not item:
                self.send_json({"error": "That file has expired. Please generate it again."}, 404)
                return
            if m.group(2) == "mp3":
                self._send_file(item["mp3"], "audio/mpeg")
            else:
                self._send_file(item["srt"], "application/x-subrip; charset=utf-8",
                                download_name="urdu-voice.srt")
            return
        if parsed.path == "/":
            self.path = "/index.html"
        super().do_GET()

    def _handle_translate(self, data):
        text = (data.get("text") or "").strip()
        if not text:
            self.send_json({"error": "Please type or paste some English text first."}, 400)
            return
        if len(text) > MAX_TRANSLATE:
            self.send_json({"error": "Text is too long for translation. The limit is "
                                     "%d characters (yours has %d)."
                                     % (MAX_TRANSLATE, len(text))}, 400)
            return
        if not _translate_slots.acquire(blocking=False):
            self.send_json({"error": "The translator is busy with other visitors "
                                     "right now. Please wait a few seconds and try "
                                     "again."}, 429)
            return
        try:
            translated = translate_text(text)
        except Exception:
            self.send_json({"error": "The translation service could not be reached "
                                     "right now. Please check your internet "
                                     "connection and try again in a moment."}, 502)
            return
        finally:
            _translate_slots.release()
        self.send_json({"translated": translated, "characters": len(text)})

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path not in ("/api/tts", "/api/translate"):
            self.send_json({"error": "Not found"}, 404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 200_000:
                self.send_json({"error": "Bad request."}, 400)
                return
            data = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            self.send_json({"error": "Bad request - the message was not valid JSON."}, 400)
            return

        if parsed.path == "/api/translate":
            self._handle_translate(data)
            return

        text = (data.get("text") or "").strip()
        voice = (data.get("voice") or "").strip().lower()
        rate = data.get("rate", 0)

        if not text:
            self.send_json({"error": "Please paste or type some text first."}, 400)
            return
        if len(text) > MAX_TEXT:
            self.send_json({"error": "Text is too long. The limit is %d characters "
                                     "(yours has %d)." % (MAX_TEXT, len(text))}, 400)
            return
        if voice not in VOICES:
            self.send_json({"error": "Please choose a voice: 'uzma' or 'asad' (Urdu), "
                                     "or 'aria' or 'guy' (English)."}, 400)
            return
        try:
            rate = int(rate)
        except (TypeError, ValueError):
            self.send_json({"error": "Speed must be a number between -20 and +50."}, 400)
            return
        if rate < -20 or rate > 50:
            self.send_json({"error": "Speed must be between -20 and +50 percent."}, 400)
            return

        try:
            import edge_tts  # noqa: F401
        except ImportError as ie:
            self.send_json({"error": "The voice engine (edge-tts) could not be loaded "
                                     "on this server (%s). The site owner needs to "
                                     "check the server installation (pip install -r "
                                     "requirements.txt, or the vendor folder in the "
                                     "NO-INSTALL edition)." % ie}, 503)
            return

        if not _gen_slots.acquire(blocking=False):
            self.send_json({"error": "The tool is busy with other visitors right now. "
                                     "Please wait a few seconds and try again."}, 429)
            return
        try:
            mp3, srt, n_chunks = generate_tts(text, voice, rate)
        except asyncio.TimeoutError:
            self.send_json({"error": "The voice service took too long to answer. "
                                     "Please try again, or try a shorter text."}, 504)
            return
        except Exception as e:
            # Most common real-world cause: the network or Microsoft blocks
            # the unofficial voice route. Say so plainly, no fake details.
            self.send_json({"error": "The voice service could not be reached from this "
                                     "server right now (%s). Please try again later, "
                                     "or use the free Preview button, which uses your "
                                     "browser's own voice." % type(e).__name__}, 502)
            return
        finally:
            _gen_slots.release()

        _cleanup_old()
        rid = secrets.token_urlsafe(9)
        mp3_path = os.path.join(_tmpdir, rid + ".mp3")
        with open(mp3_path, "wb") as fh:
            fh.write(mp3)
        srt_path = None
        if srt:
            srt_path = os.path.join(_tmpdir, rid + ".srt")
            with open(srt_path, "w", encoding="utf-8") as fh:
                fh.write(srt)
        with _results_lock:
            _results[rid] = {"mp3": mp3_path, "srt": srt_path,
                             "created": time.time(), "voice": voice}
        self.send_json({
            "id": rid,
            "mp3_url": "/api/audio/%s.mp3" % rid,
            "srt_url": ("/api/audio/%s.srt" % rid) if srt_path else None,
            "chunks": n_chunks,
            "characters": len(text),
        })


def main():
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    if _ON_CLOUD:
        print("Urdu + English Text to Speech is running on %s:%d (cloud mode, PORT from environment)." % (HOST, PORT))
    else:
        print("Urdu + English Text to Speech is running:  http://localhost:%d" % PORT)
    try:
        import edge_tts  # noqa: F401
        print("Voice engine: edge-tts found (Uzma + Asad for Urdu, Aria + Guy for English).")
    except ImportError as ie:
        print("WARNING: the voice engine (edge-tts) could not be loaded: %s" % ie)
        print("On a cloud server: activate the venv and run")
        print("  pip install -r requirements.txt")
        print("In the Windows NO-INSTALL edition it lives in the vendor folder")
        print("next to server.py - a missing vendor folder means the zip was")
        print("not extracted fully.")
    print("Keep this window open while you use the site. Press Ctrl+C to stop.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
