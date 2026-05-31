# ─────────────────────────────────────────────────────────────────────────────
# Recorder plugin — CONSUMES a video shm (YUV420p) + audio shm (s24le 8ch) from the
# MXL pipeline and muxes them to a file with ffmpeg, on demand (start/stop).
#
# str.format() TEMPLATE: ONLY placeholders are config, hostname, plugin_version
# (single braces). EVERY other literal brace MUST be doubled.
# ─────────────────────────────────────────────────────────────────────────────
import os, mmap, struct, time, json, signal, threading, subprocess
from http.server import HTTPServer, BaseHTTPRequestHandler

CONFIG         = {config}
HOSTNAME       = "{hostname}"
PLUGIN_VERSION = "{plugin_version}"

MEDIA_ROOT = CONFIG.get("media_root") or "/mnt/media"
WIDTH      = int(CONFIG.get("width") or 1280)
HEIGHT     = int(CONFIG.get("height") or 720)
FPS        = int(round(float(CONFIG.get("fps") or 25))) or 25

CHROMA = str(CONFIG.get("chroma") or "422")
_CW = {{"420": 2, "422": 2, "444": 1}}.get(CHROMA, 2)   # diviseur largeur chroma
_CH = {{"420": 2, "422": 1, "444": 1}}.get(CHROMA, 1)   # diviseur hauteur chroma
PIX_FMT = {{"420": "yuv420p", "422": "yuv422p", "444": "yuv444p"}}.get(CHROMA, "yuv422p")
UV_W = WIDTH // _CW
UV_H = HEIGHT // _CH
V_HEADER_SIZE = 64
V_RING_SIZE   = 10
Y_SIZE        = WIDTH * HEIGHT
UV_SIZE       = UV_W * UV_H
V_FRAME_SIZE  = Y_SIZE + 2 * UV_SIZE
V_TOTAL_SIZE  = V_HEADER_SIZE + V_RING_SIZE * V_FRAME_SIZE

A_SAMPLE_RATE = 48000
A_CHANNELS    = 8
A_HEADER_SIZE = 64
A_RING_SIZE   = 100
A_CHUNK_SIZE  = (A_SAMPLE_RATE // 1000) * A_CHANNELS * 3
A_TOTAL_SIZE  = A_HEADER_SIZE + A_RING_SIZE * A_CHUNK_SIZE
AUDIO_FIFO    = "/tmp/recorder_audio.raw"

EMPTY_FRAME = b"\x10" * Y_SIZE + b"\x80" * (2 * UV_SIZE)
SILENCE     = bytes(A_CHUNK_SIZE)

state_lock = threading.Lock()
state = {{
    "video_shm": (CONFIG.get("video_shm") or "").strip(),
    "audio_shm": (CONFIG.get("audio_shm") or "").strip(),
    "recording": False,
    "file":      "",
    "started":   0.0,
}}
rec = {{"proc": None}}
metrics_lock = threading.Lock()
metrics = {{"recording": False, "plugin_version": PLUGIN_VERSION, "fps": 0.0}}

bus_error = threading.Event()
def _handle_sigbus(signum, frame):
    bus_error.set()
signal.signal(signal.SIGBUS, _handle_sigbus)


def _open_named(name, size):
    path = "/dev/shm/" + name
    try:
        if not name or not os.path.exists(path) or os.path.getsize(path) < size:
            return None, None
        f = open(path, "r+b")
        return f, mmap.mmap(f.fileno(), size)
    except Exception:
        return None, None


# ─── ffmpeg lifecycle ─────────────────────────────────────────────────────────
def _start_record(filename):
    if not filename:
        filename = "rec_%d.mp4" % int(time.time())
    if not filename.lower().endswith((".mp4", ".mkv", ".mov")):
        filename += ".mp4"
    try:
        os.makedirs(MEDIA_ROOT, exist_ok=True)
    except Exception:
        pass
    out = os.path.join(MEDIA_ROOT, filename)
    try:
        if os.path.exists(AUDIO_FIFO):
            os.remove(AUDIO_FIFO)
        os.mkfifo(AUDIO_FIFO)
    except Exception as e:
        print("fifo error: %s" % e)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-f", "rawvideo", "-pix_fmt", PIX_FMT, "-s", "%dx%d" % (WIDTH, HEIGHT),
           "-r", str(FPS), "-thread_queue_size", "512", "-i", "pipe:0",
           "-f", "s24le", "-ar", str(A_SAMPLE_RATE), "-ac", str(A_CHANNELS),
           "-thread_queue_size", "512", "-i", AUDIO_FIFO,
           # Encode mp4 : yuv420p volontaire (compat lecteurs), indépendant du chroma du shm
           "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "192k", out]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    rec["proc"] = p
    with state_lock:
        state["recording"] = True
        state["file"] = out
        state["started"] = time.time()
    with metrics_lock:
        metrics["recording"] = True
    print("recording -> %s" % out)
    return out

def _stop_record():
    p = rec["proc"]
    rec["proc"] = None
    with state_lock:
        state["recording"] = False
    with metrics_lock:
        metrics["recording"] = False
    if p:
        try:
            p.send_signal(signal.SIGINT)   # let ffmpeg flush the trailer (mp4 moov)
            p.wait(timeout=5)
        except Exception:
            try: p.kill()
            except Exception: pass


# ─── feeders : shm -> ffmpeg ──────────────────────────────────────────────────
def video_feeder():
    f = m = None; cur = None; last_idx = 0
    interval = 1.0 / FPS; next_t = time.time()
    cnt = 0; start = time.time()
    while True:
        if bus_error.is_set():
            bus_error.clear()
            try:
                if m: m.close()
                if f: f.close()
            except Exception: pass
            f = m = None; cur = None
        p = rec["proc"]
        with state_lock:
            recording = state["recording"]; want = state["video_shm"]
        if want != cur:
            try:
                if m: m.close()
                if f: f.close()
            except Exception: pass
            f, m = _open_named(want, V_TOTAL_SIZE); cur = want; last_idx = 0
        elif m is None and want:
            f, m = _open_named(want, V_TOTAL_SIZE)
        frame = EMPTY_FRAME
        if m is not None:
            try:
                fi, ts = struct.unpack("QQ", m[0:16])
                if fi != 0:
                    slot = fi % V_RING_SIZE
                    off = V_HEADER_SIZE + slot * V_FRAME_SIZE
                    frame = bytes(m[off:off + V_FRAME_SIZE]); last_idx = fi
            except Exception:
                f = m = None; cur = None
        now = time.time()
        if now >= next_t:
            if recording and p is not None and p.stdin is not None:
                try:
                    p.stdin.write(frame); p.stdin.flush()
                    cnt += 1
                    with metrics_lock:
                        el = time.time() - start
                        if el > 0: metrics["fps"] = round(cnt / el, 1)
                except (BrokenPipeError, ValueError):
                    pass
            else:
                cnt = 0; start = time.time()
            next_t += interval
            if next_t < now: next_t = now + interval
        time.sleep(0.001)

def audio_feeder():
    while True:
        p = rec["proc"]
        with state_lock:
            recording = state["recording"]; want = state["audio_shm"]
        if not recording or p is None:
            time.sleep(0.05); continue
        try:
            fifo = open(AUDIO_FIFO, "wb")   # rendezvous : unblocks when ffmpeg opens read
        except Exception:
            time.sleep(0.2); continue
        af = shm = None; last_index = 0; last_try = 0.0
        sil_start = time.monotonic(); sil_written = 0
        try:
            while True:
                with state_lock:
                    recording = state["recording"]; want = state["audio_shm"]
                if not recording or rec["proc"] is None:
                    break
                if shm is None and (time.monotonic() - last_try) > 1.0:
                    last_try = time.monotonic()
                    af, shm = _open_named(want, A_TOTAL_SIZE); last_index = 0
                if shm is not None:
                    try:
                        ci, _ = struct.unpack("QQ", shm[0:16])
                    except Exception:
                        shm = None; continue
                    if ci > last_index:
                        n = ci - last_index
                        if n > A_RING_SIZE: n = 1
                        buf = bytearray()
                        for j in range(ci - n + 1, ci + 1):
                            off = A_HEADER_SIZE + (j % A_RING_SIZE) * A_CHUNK_SIZE
                            buf += memoryview(shm)[off:off + A_CHUNK_SIZE]
                        last_index = ci
                        fifo.write(buf); fifo.flush()
                        sil_start = time.monotonic(); sil_written = 0
                    time.sleep(0.0005)
                else:
                    due = int((time.monotonic() - sil_start) * 1000)
                    guard = 0
                    while sil_written < due and guard < 1000:
                        fifo.write(SILENCE); sil_written += 1; guard += 1
                    fifo.flush(); time.sleep(0.004)
        except (BrokenPipeError, ValueError):
            pass
        finally:
            for c in (fifo, shm, af):
                try:
                    if c: c.close()
                except Exception: pass


# ─── HTTP : :8080 metrics + :8082 control ─────────────────────────────────────
class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        with metrics_lock: payload = dict(metrics)
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.end_headers(); self.wfile.write(json.dumps(payload).encode())
    def log_message(self, *a): pass

class ControlHandler(BaseHTTPRequestHandler):
    def _read(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n: return {{}}
        try: return json.loads(self.rfile.read(n).decode())
        except Exception: return {{}}
    def _reply(self, code, payload):
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.end_headers(); self.wfile.write(json.dumps(payload).encode())

    def do_GET(self):
        if self.path == "/status":
            with state_lock: s = dict(state)
            dur = (time.time() - s["started"]) if s["recording"] and s["started"] else 0.0
            size = 0
            try:
                if s["file"] and os.path.exists(s["file"]): size = os.path.getsize(s["file"])
            except Exception: pass
            self._reply(200, {{"recording": s["recording"], "file": s["file"],
                              "duration_s": round(dur, 1), "size_bytes": size,
                              "video_shm": s["video_shm"], "audio_shm": s["audio_shm"],
                              "media_root": MEDIA_ROOT, "plugin_version": PLUGIN_VERSION}})
        else:
            self._reply(404, {{"error": "not found"}})

    def do_POST(self):
        body = self._read()
        if self.path == "/input":
            essence = body.get("essence")
            shm = (body.get("shm") or "").strip()
            with state_lock:
                if essence == "audio": state["audio_shm"] = shm
                else:                  state["video_shm"] = shm
            self._reply(200, {{"ok": True}})
        elif self.path == "/start":
            if rec["proc"] is not None:
                self._reply(200, {{"ok": True, "already": True}}); return
            out = _start_record((body.get("filename") or "").strip())
            self._reply(200, {{"ok": True, "file": out}})
        elif self.path == "/stop":
            _stop_record()
            self._reply(200, {{"ok": True}})
        else:
            self._reply(404, {{"error": "not found"}})
    def log_message(self, *a): pass


try: os.makedirs(MEDIA_ROOT, exist_ok=True)
except Exception: pass

threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8080), MetricsHandler).serve_forever(), daemon=True).start()
threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8082), ControlHandler).serve_forever(), daemon=True).start()
threading.Thread(target=video_feeder, daemon=True).start()
threading.Thread(target=audio_feeder, daemon=True).start()

while True:
    time.sleep(1)
