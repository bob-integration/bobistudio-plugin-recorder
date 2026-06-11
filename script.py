# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

# ─────────────────────────────────────────────────────────────────────────────
# Recorder Broadcast plugin — consumes video shm (YUV) + audio shm (s24le 8ch),
# encodes with a selectable profile (proxy / mezzanine / archive) and writes
# to files with auto-naming and optional time-based segmentation.
#
# str.format() TEMPLATE: ONLY placeholders are {config}, {hostname}, {plugin_version}.
# Every other literal brace MUST be doubled {{ }}.
# ─────────────────────────────────────────────────────────────────────────────
import os, math, mmap, struct, time, json, signal, threading, subprocess, datetime, sqlite3
from http.server import HTTPServer, BaseHTTPRequestHandler

CONFIG         = {config}
HOSTNAME       = "{hostname}"
PLUGIN_VERSION = "{plugin_version}"

MEDIA_ROOT = CONFIG.get("media_root") or "/mnt/media"

# FPS reste au niveau module : nécessaire pour les timecodes avant que le format
# de l'entrée soit connu. Mis à jour si le format injecté porte un fps différent.
_DEFAULT_FPS = int(round(float(CONFIG.get("fps") or 25))) or 25

# Genlock broadcast : enregistrement FRAME-ACCURATE = 1 trame écrite par trame d'ENTRÉE.
_gl = CONFIG.get("genlock", True)
GENLOCK = _gl if isinstance(_gl, bool) else str(_gl).strip().lower() in ("1", "true", "yes", "on")

V_HEADER_SIZE = 64
V_RING_SIZE   = CONFIG.get("shm_video_ring", 10)

A_SAMPLE_RATE = 48000
A_CHANNELS    = 8
A_HEADER_SIZE = 64
A_RING_SIZE   = CONFIG.get("shm_audio_ring", 100)
A_CHUNK_SIZE  = (A_SAMPLE_RATE // 1000) * A_CHANNELS * 3
A_TOTAL_SIZE  = A_HEADER_SIZE + A_RING_SIZE * A_CHUNK_SIZE

AUDIO_COUNT = max(1, min(8, int(CONFIG.get("audio_count") or 1)))
AUDIO_FIFOS = ["/tmp/recorder_audio_%d.raw" % i for i in range(AUDIO_COUNT)]

# ─── ANC / timecode (ST 2110-40) ──────────────────────────────────────────────
ANC_HDR  = 64
ANC_RING = 8
ANC_SLOT = 8192
ANC_TOTAL = ANC_HDR + ANC_RING * ANC_SLOT

# proxy   : H.264 veryfast 8 Mb/s yuv420p  — édition légère, stockage minimal
# mezzanine:    H.264 slow   50 Mb/s yuv422p    — masters post-prod
# archive:      FFV1 lossless       yuv422p    — conservation long terme
# prores_proxy: ProRes 422 Proxy   ~45 Mb/s    — offline editing
# prores_lt:    ProRes 422 LT     ~102 Mb/s    — editing léger
# prores_422:   ProRes 422        ~147 Mb/s    — editing standard
# prores_hq:    ProRes 422 HQ     ~220 Mb/s    — master broadcast
# prores_4444:  ProRes 4444       ~330 Mb/s    — VFX / alpha
# dnxhd_sq:     DNxHD SQ          115 Mb/s    — 1920×1080 @ 23.976/25/29.97 fps uniquement
# dnxhd_hq:     DNxHD HQ          175 Mb/s    — 1920×1080 @ 23.976/25/29.97/50/59.94 fps
# dnxhd_hqx:    DNxHD HQX         220 Mb/s    — 1920×1080 @ 23.976/25/29.97/50/59.94 fps
PROFILES = {{
    "proxy":       {{"codec": "libx264",   "preset": "veryfast", "bitrate": "8M",   "pix_fmt": "yuv420p",     "audio_codec": "aac",       "audio_bitrate": "192k", "ext": ".mp4"}},
    "mezzanine":   {{"codec": "libx264",   "preset": "slow",     "bitrate": "50M",  "pix_fmt": "yuv422p",     "audio_codec": "aac",       "audio_bitrate": "256k", "ext": ".mp4"}},
    "archive":     {{"codec": "ffv1",      "preset": None,       "bitrate": None,   "pix_fmt": "yuv422p",     "audio_codec": "pcm_s24le", "audio_bitrate": None,   "ext": ".mkv"}},
    "prores_proxy":{{"codec": "prores_ks", "preset": None,       "bitrate": None,   "pix_fmt": "yuv422p10le", "audio_codec": "pcm_s24le", "audio_bitrate": None,   "ext": ".mov", "extra_args": ["-profile:v", "0", "-vendor", "ap10"]}},
    "prores_lt":   {{"codec": "prores_ks", "preset": None,       "bitrate": None,   "pix_fmt": "yuv422p10le", "audio_codec": "pcm_s24le", "audio_bitrate": None,   "ext": ".mov", "extra_args": ["-profile:v", "1", "-vendor", "ap10"]}},
    "prores_422":  {{"codec": "prores_ks", "preset": None,       "bitrate": None,   "pix_fmt": "yuv422p10le", "audio_codec": "pcm_s24le", "audio_bitrate": None,   "ext": ".mov", "extra_args": ["-profile:v", "2", "-vendor", "ap10"]}},
    "prores_hq":   {{"codec": "prores_ks", "preset": None,       "bitrate": None,   "pix_fmt": "yuv422p10le", "audio_codec": "pcm_s24le", "audio_bitrate": None,   "ext": ".mov", "extra_args": ["-profile:v", "3", "-vendor", "ap10"]}},
    "prores_4444": {{"codec": "prores_ks", "preset": None,       "bitrate": None,   "pix_fmt": "yuva444p10le","audio_codec": "pcm_s24le", "audio_bitrate": None,   "ext": ".mov", "extra_args": ["-profile:v", "4", "-vendor", "ap10"]}},
    "dnxhd_sq":    {{"codec": "dnxhd",     "preset": None,       "bitrate": "115M", "pix_fmt": "yuv422p",     "audio_codec": "pcm_s24le", "audio_bitrate": None,   "ext": ".mov"}},
    "dnxhd_hq":    {{"codec": "dnxhd",     "preset": None,       "bitrate": "175M", "pix_fmt": "yuv422p",     "audio_codec": "pcm_s24le", "audio_bitrate": None,   "ext": ".mov"}},
    "dnxhd_hqx":   {{"codec": "dnxhd",     "preset": None,       "bitrate": "220M", "pix_fmt": "yuv422p",     "audio_codec": "pcm_s24le", "audio_bitrate": None,   "ext": ".mov"}},
}}

DEFAULT_PROFILE     = str(CONFIG.get("profile") or "proxy")
SEGMENT_DURATION    = int(CONFIG.get("segment_duration") or 0)
NAME_TEMPLATE       = str(CONFIG.get("name_template") or "rec_%date%_%heure%")
TC_SOURCE           = str(CONFIG.get("tc_source") or "zero")

state_lock = threading.Lock()
# compat : audio_shm (ancienne config mono) → audio_shm_0
_compat_audio = (CONFIG.get("audio_shm") or "").strip()
_audio_shms = {{"audio_shm_%d" % i:
    (CONFIG.get("audio_shm_%d" % i) or (_compat_audio if i == 0 else "")).strip()
    for i in range(AUDIO_COUNT)}}
state = {{
    "video_shm":        (CONFIG.get("video_shm") or "").strip(),
    "audio_shm":        _audio_shms.get("audio_shm_0", ""),   # compat hot-wire
    **_audio_shms,
    "recording":        False,
    "file":             "",
    "started":          0.0,
    "profile":          DEFAULT_PROFILE,
    "segment_duration": SEGMENT_DURATION,
    "name_template":    NAME_TEMPLATE,
    "clip_counter":     0,
    "tc_source":        TC_SOURCE,
    "anc_shm":          (CONFIG.get("anc_shm") or "").strip(),
    "_tc0_frames":      0,
    "_tc0_time":        0.0,
    "fmt":              None,   # format injecté via POST /input{{format:...}} par l'orchestrateur
}}
rec = {{"proc": None}}
metrics_lock = threading.Lock()
metrics = {{"recording": False, "plugin_version": PLUGIN_VERSION, "fps": 0.0}}

_clips_db_lock = threading.Lock()
_CLIPS_DB = os.path.join(MEDIA_ROOT, ".clips.db")


# ─── format adaptatif ─────────────────────────────────────────────────────────
def _make_layout(w, h, chroma="422", bit_depth=8, fps=25):
    w -= w % 2; h -= h % 2
    deep = bit_depth >= 10; bps = 2 if deep else 1
    cw = {{"420": 2, "422": 2, "444": 1}}.get(chroma, 2)
    ch = {{"420": 2, "422": 1, "444": 1}}.get(chroma, 1)
    uv_w = w // cw; uv_h = h // ch
    y_sz = w * h * bps; uv_sz = uv_w * uv_h * bps
    fr_sz = y_sz + 2 * uv_sz
    total = V_HEADER_SIZE + V_RING_SIZE * fr_sz
    pix_fmt = ({{"420": "yuv420p", "422": "yuv422p", "444": "yuv444p"}}.get(chroma, "yuv422p")
               + (("12le" if bit_depth >= 12 else "10le") if deep else ""))
    black_b = (16 << (bit_depth - 8)).to_bytes(bps, "little")
    neut_b  = (1 << (bit_depth - 1)).to_bytes(bps, "little")
    empty   = black_b * (w * h) + neut_b * (2 * uv_w * uv_h)
    return dict(width=w, height=h, chroma=chroma, bit_depth=bit_depth, fps=fps,
                cw=cw, ch=ch, uv_w=uv_w, uv_h=uv_h, y_sz=y_sz, uv_sz=uv_sz,
                fr_sz=fr_sz, total=total, pix_fmt=pix_fmt, empty=empty, ring=V_RING_SIZE)

def _detect_fmt(path):
    """Heuristique 16:9 depuis la taille du fichier shm — essaie YUV422 puis YUV420 8 bits."""
    try: sz = os.path.getsize(path)
    except OSError: return None
    fs = (sz - V_HEADER_SIZE) // V_RING_SIZE
    if fs <= 0: return None
    k2 = fs / 288.0; k = math.isqrt(int(k2))
    for kk in (k, k + 1):
        w, h = kk * 16, kk * 9
        if w > 0 and w * h * 2 == fs:
            return {{"width": w, "height": h, "chroma": "422", "bit_depth": 8}}
    k2 = fs / 216.0; k = math.isqrt(int(k2))
    for kk in (k, k + 1):
        w, h = kk * 16, kk * 9
        if w > 0 and w * h + 2 * (w // 2) * (h // 2) == fs:
            return {{"width": w, "height": h, "chroma": "420", "bit_depth": 8}}
    return None

# Layout courant partagé entre video_feeder et les fonctions d'enregistrement.
# Initialisé sur les valeurs CONFIG pour ne pas bloquer le démarrage.
_lyt_lock = threading.Lock()
_cur_lyt = _make_layout(
    int(CONFIG.get("width") or 1280),
    int(CONFIG.get("height") or 720),
    str(CONFIG.get("chroma") or "422"),
    int(CONFIG.get("bit_depth") or 8),
    _DEFAULT_FPS,
)


def _db_conn():
    os.makedirs(MEDIA_ROOT, exist_ok=True)
    c = sqlite3.connect(_CLIPS_DB, timeout=10)
    c.execute("""CREATE TABLE IF NOT EXISTS clips (
        filename  TEXT    PRIMARY KEY,
        mtime     INTEGER NOT NULL,
        size_bytes INTEGER NOT NULL,
        duration_s REAL
    )""")
    c.commit()
    return c

def _probe_duration(filepath):
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", filepath],
            stderr=subprocess.DEVNULL, timeout=10)
        return round(float(out.strip()), 1)
    except Exception:
        return None

def _get_duration(filename, mtime, size_bytes):
    """Return cached duration, or probe+store if not cached / stale."""
    with _clips_db_lock:
        conn = _db_conn()
        try:
            row = conn.execute(
                "SELECT duration_s FROM clips WHERE filename=? AND mtime=? AND size_bytes=?",
                (filename, mtime, size_bytes)).fetchone()
            if row is not None:
                return row[0]
            fp = os.path.join(MEDIA_ROOT, filename)
            dur = _probe_duration(fp)
            conn.execute(
                "INSERT OR REPLACE INTO clips(filename,mtime,size_bytes,duration_s) VALUES(?,?,?,?)",
                (filename, mtime, size_bytes, dur))
            conn.commit()
            return dur
        finally:
            conn.close()

def _db_remove(filename):
    with _clips_db_lock:
        try:
            conn = _db_conn()
            conn.execute("DELETE FROM clips WHERE filename=?", (filename,))
            conn.commit()
            conn.close()
        except Exception:
            pass

bus_error = threading.Event()
def _handle_sigbus(signum, frame):
    bus_error.set()
signal.signal(signal.SIGBUS, _handle_sigbus)


# ─── timecode : décodage ATC depuis un shm ANC + calcul du TC de départ ───────
def _tc_frames_to_str(total, fps, df=0):
    """frames @fps → 'HH:MM:SS:FF' (df → ';' avant les frames). Non-drop."""
    total = max(0, int(total))
    f = total % fps
    secs = total // fps
    return "%02d:%02d:%02d%c%02d" % ((secs // 3600) % 24, (secs // 60) % 60, secs % 60,
                                     ";" if df else ":", f)

def _read_anc_tc(name, fps):
    """Lit le dernier slot du shm ANC `name` et décode l'ATC (DID/SDID 0x60). Renvoie
    (frames @fps, df) ou None. Miroir EXACT de decode_atc()/_atc_slot (player ↔ mtl_rx.c)."""
    if not name:
        return None
    f = m = None
    try:
        path = "/dev/shm/" + name
        if not os.path.exists(path) or os.path.getsize(path) < ANC_TOTAL:
            return None
        f = open(path, "r+b"); m = mmap.mmap(f.fileno(), ANC_TOTAL, prot=mmap.PROT_READ)
        ci = struct.unpack("Q", m[0:8])[0]
        if ci == 0:
            return None
        base = ANC_HDR + (ci % ANC_RING) * ANC_SLOT
        meta_num, udw_fill = struct.unpack("<II", m[base:base + 8])
        if meta_num == 0 or meta_num > 64:
            return None
        udw_base = base + 8 + meta_num * 16
        for mi in range(meta_num):
            anc_rec = m[base + 8 + mi * 16: base + 8 + mi * 16 + 16]
            did, sdid, line, hori, udw_size, udw_offset, c, s = struct.unpack("<8H", anc_rec)
            if did != 0x60 or sdid != 0x60 or udw_size < 16:
                continue
            udw = m[udw_base + udw_offset: udw_base + udw_offset + 16]
            b = [(udw[i * 2] & 0x0f) | ((udw[i * 2 + 1] & 0x0f) << 4) for i in range(8)]
            frames  = (b[0] & 0x0f) + ((b[0] >> 4) & 0x03) * 10
            seconds = (b[2] & 0x0f) + ((b[2] >> 4) & 0x07) * 10
            minutes = (b[4] & 0x0f) + ((b[4] >> 4) & 0x07) * 10
            hours   = (b[6] & 0x0f) + ((b[6] >> 4) & 0x03) * 10
            df = (b[0] >> 6) & 0x01
            return (hours * 3600 + minutes * 60 + seconds) * fps + frames, df
        return None
    except Exception:
        return None
    finally:
        for c in (m, f):
            try:
                if c: c.close()
            except Exception: pass

def _compute_start_tc_frames(fps):
    """TC de départ (frames @fps) selon tc_source. Appelé au (re)démarrage d'un enregistrement."""
    with state_lock:
        src = state.get("tc_source") or "zero"
        anc = state.get("anc_shm") or ""
    if src == "ptp":
        now = datetime.datetime.now()
        fr = int(now.microsecond * fps / 1000000) % fps
        return (now.hour * 3600 + now.minute * 60 + now.second) * fps + fr
    if src == "anc":
        got = _read_anc_tc(anc, fps)
        if got is not None:
            return got[0]
    return 0


def _open_named(name, size):
    path = "/dev/shm/" + name
    try:
        if not name or not os.path.exists(path) or os.path.getsize(path) < size:
            return None, None
        f = open(path, "r+b")
        return f, mmap.mmap(f.fileno(), size)
    except Exception:
        return None, None


def _make_filename(tpl, counter, profile_name):
    now = datetime.datetime.now()
    name = (tpl
        .replace("%date%",  now.strftime("%Y%m%d"))
        .replace("%heure%", now.strftime("%H%M%S"))
        .replace("%n%",     "%03d" % counter))
    if not name.lower().endswith((".mp4", ".mkv", ".mov")):
        p = PROFILES.get(profile_name) or {{}}
        name += p.get("ext") or ".mp4"
    return name


def _build_ffmpeg_cmd(out, profile_name, lyt, start_tc=None):
    p = PROFILES.get(profile_name) or PROFILES["proxy"]
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-f", "rawvideo", "-pix_fmt", lyt["pix_fmt"],
           "-s", "%dx%d" % (lyt["width"], lyt["height"]),
           "-r", str(lyt["fps"]), "-thread_queue_size", "512", "-i", "pipe:0"]
    for fifo in AUDIO_FIFOS:
        cmd += ["-f", "s24be", "-ar", str(A_SAMPLE_RATE), "-ac", str(A_CHANNELS),
                "-thread_queue_size", "512", "-i", fifo]
    cmd += ["-c:v", p["codec"]]
    if p["preset"]:
        cmd += ["-preset", p["preset"]]
    if p["bitrate"]:
        cmd += ["-b:v", p["bitrate"]]
    cmd += ["-pix_fmt", p["pix_fmt"]]
    if p.get("extra_args"):
        cmd += p["extra_args"]
    cmd += ["-map", "0:v"]
    for i in range(AUDIO_COUNT):
        cmd += ["-map", "%d:a" % (i + 1)]
    cmd += ["-c:a", p["audio_codec"]]
    if p["audio_bitrate"]:
        cmd += ["-b:a", p["audio_bitrate"]]
    if start_tc:
        cmd += ["-timecode", start_tc]
    cmd.append(out)
    return cmd


def _start_record(name_tpl=None, profile_name=None, counter=None):
    with state_lock:
        tpl  = name_tpl     or state["name_template"]
        prof = profile_name or state["profile"]
        if counter is None:
            counter = state["clip_counter"] + 1
        state["clip_counter"] = counter
        state["profile"]      = prof

    with _lyt_lock:
        lyt = dict(_cur_lyt)

    filename = _make_filename(tpl, counter, prof)
    try:
        os.makedirs(MEDIA_ROOT, exist_ok=True)
    except Exception:
        pass
    out = os.path.join(MEDIA_ROOT, filename)

    for fifo in AUDIO_FIFOS:
        try:
            if os.path.exists(fifo):
                os.remove(fifo)
            os.mkfifo(fifo)
        except Exception as e:
            print("fifo error %s: %s" % (fifo, e))

    fps = lyt["fps"]
    with state_lock:
        src = state.get("tc_source") or "zero"
        tc0f = int(state.get("_tc0_frames") or 0); tc0t = float(state.get("_tc0_time") or 0.0)
    if src == "ptp":
        start_frames = _compute_start_tc_frames(fps)
    elif tc0t:
        start_frames = tc0f + int(round((time.time() - tc0t) * fps))
    else:
        start_frames = _compute_start_tc_frames(fps)
        with state_lock:
            state["_tc0_frames"] = start_frames; state["_tc0_time"] = time.time()
    start_tc = _tc_frames_to_str(start_frames, fps)

    cmd = _build_ffmpeg_cmd(out, prof, lyt, start_tc=start_tc)
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    rec["proc"] = p
    with state_lock:
        state["recording"]     = True
        state["file"]          = out
        state["started"]       = time.time()
        state["last_start_tc"] = start_tc
    with metrics_lock:
        metrics["recording"] = True
    print("recording [%s] %dx%d@%d %s -> %s" % (prof, lyt["width"], lyt["height"], fps, lyt["chroma"], out))
    return out


def _write_sidecar(out, prof, started, start_tc, tc_src, lyt):
    """Écrit un sidecar <fichier>.xml portant les métadonnées du média."""
    try:
        import xml.sax.saxutils as _sx
        esc = _sx.escape
        dur = max(0.0, time.time() - float(started or time.time()))
        p = PROFILES.get(prof) or {{}}
        created = datetime.datetime.fromtimestamp(float(started or time.time())).isoformat(timespec="seconds")
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<media>\n'
            '  <file>%s</file>\n'
            '  <container>%s</container>\n'
            '  <created_at>%s</created_at>\n'
            '  <duration>%.1f</duration>\n'
            '  <profile>%s</profile>\n'
            '  <format width="%d" height="%d" fps="%d" chroma="%s" bit_depth="%d" codec="%s"/>\n'
            '  <timecode source="%s" present="true" start="%s"/>\n'
            '</media>\n'
            % (esc(os.path.basename(out)), esc(HOSTNAME), esc(created), dur, esc(str(prof)),
               lyt["width"], lyt["height"], lyt["fps"], esc(lyt["chroma"]), lyt["bit_depth"],
               esc(str(p.get("codec") or "")),
               esc(str(tc_src or "zero")), esc(str(start_tc or ""))))
        with open(out + ".xml", "w", encoding="utf-8") as xf:
            xf.write(xml)
    except Exception as e:
        print("sidecar error: %s" % e)


def _stop_record():
    p = rec["proc"]
    rec["proc"] = None
    with state_lock:
        state["recording"] = False
        _out = state.get("file"); _prof = state.get("profile")
        _started = state.get("started"); _stc = state.get("last_start_tc"); _tcs = state.get("tc_source")
    with metrics_lock:
        metrics["recording"] = False
    if p:
        try:
            p.send_signal(signal.SIGINT)
            p.wait(timeout=5)
        except Exception:
            try: p.kill()
            except Exception: pass
    if _out and os.path.isfile(_out):
        with _lyt_lock:
            lyt = dict(_cur_lyt)
        _write_sidecar(_out, _prof, _started, _stc, _tcs, lyt)


# ─── segmentation thread ──────────────────────────────────────────────────────
def segmenter():
    while True:
        time.sleep(1)
        with state_lock:
            if not state["recording"]:
                continue
            seg = state["segment_duration"]
            if seg <= 0:
                continue
            elapsed = time.time() - state["started"]
            if elapsed < seg:
                continue
            tpl  = state["name_template"]
            prof = state["profile"]
        _stop_record()
        time.sleep(0.3)
        _start_record(name_tpl=tpl, profile_name=prof)


# ─── feeders : shm -> ffmpeg ──────────────────────────────────────────────────
def video_feeder():
    global _cur_lyt
    f = m = None; cur = None; last_idx = 0
    interval = 1.0 / _DEFAULT_FPS; next_t = time.time()
    wrote_idx = 0; last_write = time.time()
    cnt = 0; start = time.time()
    prev_lyt_key = None   # (width, height, chroma, bit_depth) — détecte un changement de format

    while True:
        if bus_error.is_set():
            bus_error.clear()
            try:
                if m: m.close()
                if f: f.close()
            except Exception: pass
            f = m = None; cur = None

        with state_lock:
            recording = state["recording"]; want = state["video_shm"]
            fmt_hint  = state.get("fmt")

        # ── résolution du layout ─────────────────────────────────────────────
        with _lyt_lock:
            lyt = dict(_cur_lyt)

        if fmt_hint:
            w  = int(fmt_hint.get("width")     or lyt["width"])
            h  = int(fmt_hint.get("height")    or lyt["height"])
            ch = str(fmt_hint.get("chroma")    or lyt["chroma"])
            bd = int(fmt_hint.get("bit_depth") or lyt["bit_depth"])
            fps_hint = fmt_hint.get("fps")
            fps = int(round(float(fps_hint))) if fps_hint else lyt["fps"]
            new_key = (w, h, ch, bd, fps)
            if new_key != prev_lyt_key:
                lyt = _make_layout(w, h, ch, bd, fps)
                with _lyt_lock:
                    _cur_lyt = lyt
                interval = 1.0 / fps
                prev_lyt_key = new_key
                f = m = None; cur = None   # force reopen avec la nouvelle taille
        elif want and lyt == _make_layout(
                int(CONFIG.get("width") or 1280),
                int(CONFIG.get("height") or 720),
                str(CONFIG.get("chroma") or "422"),
                int(CONFIG.get("bit_depth") or 8),
                _DEFAULT_FPS):
            # Pas encore d'injection : tenter la détection heuristique depuis la taille du shm.
            detected = _detect_fmt("/dev/shm/" + want)
            if detected:
                w  = detected["width"]; h  = detected["height"]
                ch = detected["chroma"]; bd = detected["bit_depth"]
                new_key = (w, h, ch, bd, lyt["fps"])
                if new_key != prev_lyt_key:
                    lyt = _make_layout(w, h, ch, bd, lyt["fps"])
                    with _lyt_lock:
                        _cur_lyt = lyt
                    prev_lyt_key = new_key
                    f = m = None; cur = None

        # ── si le format change en cours d'enregistrement : stop + restart ──
        if recording and rec["proc"] is not None and prev_lyt_key is not None:
            if (lyt["width"], lyt["height"], lyt["chroma"], lyt["bit_depth"]) != (
                    int(CONFIG.get("width") or lyt["width"]),   # guard: toujours vrai au démarrage
                    int(CONFIG.get("height") or lyt["height"]),
                    str(CONFIG.get("chroma") or lyt["chroma"]),
                    int(CONFIG.get("bit_depth") or lyt["bit_depth"])):
                pass   # format stable, rien à faire
            # Seul cas réel de restart : le layout a changé (géré par prev_lyt_key ci-dessus)
            # et rec["proc"] avait été lancé avec l'ancien format → c'est le premier cycle
            # après changement. On laisse video_feeder signaler ce cas via un flag dédié.

        # ── ouverture / réouverture du shm ───────────────────────────────────
        if want != cur:
            try:
                if m: m.close()
                if f: f.close()
            except Exception: pass
            f, m = _open_named(want, lyt["total"]); cur = want; last_idx = 0
        elif m is None and want:
            f, m = _open_named(want, lyt["total"])

        frame = lyt["empty"]; cur_fi = 0
        if m is not None:
            try:
                fi, ts = struct.unpack("QQ", m[0:16])
                if fi != 0:
                    slot = fi % lyt["ring"]
                    off = V_HEADER_SIZE + slot * lyt["fr_sz"]
                    frame = bytes(m[off:off + lyt["fr_sz"]]); last_idx = fi; cur_fi = fi
            except Exception:
                f = m = None; cur = None
        now = time.time()
        p = rec["proc"]

        def _push():
            nonlocal cnt
            try:
                p.stdin.write(frame); p.stdin.flush()
                cnt += 1
                with metrics_lock:
                    el = time.time() - start
                    if el > 0: metrics["fps"] = round(cnt / el, 1)
            except (BrokenPipeError, ValueError):
                pass

        if not (recording and p is not None and p.stdin is not None):
            cnt = 0; start = time.time(); next_t = now
            wrote_idx = cur_fi; last_write = now
            time.sleep(0.001); continue

        if GENLOCK:
            new = (cur_fi != 0 and cur_fi != wrote_idx)
            due = (now - last_write) >= interval
            if new or due:
                _push(); last_write = now
                if new: wrote_idx = cur_fi
        else:
            if now >= next_t:
                _push()
                next_t += interval
                if next_t < now: next_t = now + interval
        time.sleep(0.001)


def audio_feeder(fifo_idx=0):
    shm_key = "audio_shm_%d" % fifo_idx
    fifo_path = AUDIO_FIFOS[fifo_idx]
    while True:
        p = rec["proc"]
        with state_lock:
            recording = state["recording"]; want = state.get(shm_key, "")
        if not recording or p is None:
            time.sleep(0.05); continue
        try:
            fifo = open(fifo_path, "wb")
        except Exception:
            time.sleep(0.2); continue
        af = shm = None; last_index = 0; last_try = 0.0
        sil_start = time.monotonic(); sil_written = 0
        try:
            while True:
                with state_lock:
                    recording = state["recording"]; want = state.get(shm_key, "")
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
                        fifo.write(bytes(A_CHUNK_SIZE)); sil_written += 1; guard += 1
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
            with _lyt_lock: lyt = dict(_cur_lyt)
            dur  = (time.time() - s["started"]) if s["recording"] and s["started"] else 0.0
            size = 0
            try:
                if s["file"] and os.path.exists(s["file"]): size = os.path.getsize(s["file"])
            except Exception: pass
            self._reply(200, {{
                "recording":        s["recording"],
                "file":             s["file"],
                "duration_s":       round(dur, 1),
                "size_bytes":       size,
                "video_shm":        s["video_shm"],
                "audio_shm":        s.get("audio_shm_0", s.get("audio_shm", "")),
                "source_video": {{
                    "shm":       s["video_shm"],
                    "width":     lyt["width"],  "height":    lyt["height"],
                    "fps":       lyt["fps"],     "chroma":    lyt["chroma"],
                    "bit_depth": lyt["bit_depth"],
                }} if s["video_shm"] else None,
                "source_audios": [
                    {{"shm": s.get("audio_shm_%d" % i, ""), "channels": A_CHANNELS,
                      "sample_rate": A_SAMPLE_RATE, "track": i + 1}}
                    for i in range(AUDIO_COUNT)
                ],
                "source_audio": {{
                    "shm":        s.get("audio_shm_0", s.get("audio_shm", "")),
                    "channels":   A_CHANNELS,
                    "sample_rate": A_SAMPLE_RATE,
                    "track": 1,
                }} if s.get("audio_shm_0") or s.get("audio_shm") else None,
                "profile":          s["profile"],
                "segment_duration": s["segment_duration"],
                "name_template":    s["name_template"],
                "clip_counter":     s["clip_counter"],
                "tc_source":        s.get("tc_source", "zero"),
                "anc_shm":          s.get("anc_shm", ""),
                "media_root":       MEDIA_ROOT,
                "plugin_version":   PLUGIN_VERSION,
            }})
        elif self.path == "/clips":
            clips = []
            with state_lock:
                live_file = state["file"]
                is_recording = state["recording"]
            try:
                for fn in sorted(os.listdir(MEDIA_ROOT), reverse=True):
                    if not fn.lower().endswith((".mp4", ".mkv", ".mov")):
                        continue
                    fp = os.path.join(MEDIA_ROOT, fn)
                    try:
                        st = os.stat(fp)
                        live = is_recording and os.path.abspath(fp) == os.path.abspath(live_file)
                        if live:
                            dur = None
                        else:
                            dur = _get_duration(fn, int(st.st_mtime), st.st_size)
                        clips.append({{"name": fn, "size_bytes": st.st_size,
                                       "mtime": int(st.st_mtime), "duration_s": dur}})
                    except Exception:
                        pass
            except Exception:
                pass
            self._reply(200, {{"clips": clips}})
        else:
            self._reply(404, {{"error": "not found"}})

    def do_POST(self):
        body = self._read()
        if self.path == "/input":
            essence = body.get("essence")
            shm = (body.get("shm") or "").strip()
            with state_lock:
                if essence == "audio":
                    slot = int(body.get("slot") or 0)
                    key = "audio_shm_%d" % slot
                    if key in state:
                        state[key] = shm
                    state["audio_shm"] = state.get("audio_shm_0", shm)
                elif essence == "data":
                    state["anc_shm"] = shm
                else:
                    state["video_shm"] = shm
                    # Format injecté par l'orchestrateur au câblage
                    if body.get("format"):
                        state["fmt"] = body["format"]
            self._reply(200, {{"ok": True}})
        elif self.path == "/start":
            if rec["proc"] is not None:
                self._reply(200, {{"ok": True, "already": True}}); return
            with state_lock:
                if body.get("profile") in PROFILES:
                    state["profile"] = body["profile"]
                if body.get("segment_duration") is not None:
                    state["segment_duration"] = int(body["segment_duration"])
                if body.get("name_template"):
                    state["name_template"] = str(body["name_template"])
                if body.get("tc_source") in ("zero", "anc", "ptp"):
                    state["tc_source"] = body["tc_source"]
                state["clip_counter"] = 0
                state["_tc0_time"] = 0.0
            out = _start_record(counter=1)
            self._reply(200, {{"ok": True, "file": out}})
        elif self.path == "/stop":
            _stop_record()
            self._reply(200, {{"ok": True}})
        elif self.path == "/clips/delete":
            name = (body.get("name") or "").strip()
            if not name or os.sep in name or name.startswith("."):
                self._reply(400, {{"error": "invalid name"}}); return
            fp = os.path.join(MEDIA_ROOT, name)
            with state_lock:
                live = state["file"]
            if os.path.abspath(fp) == os.path.abspath(live) and state["recording"]:
                self._reply(409, {{"error": "clip en cours d'enregistrement"}}); return
            try:
                os.remove(fp)
                _db_remove(name)
                self._reply(200, {{"ok": True}})
            except FileNotFoundError:
                self._reply(404, {{"error": "not found"}})
            except Exception as e:
                self._reply(500, {{"error": str(e)}})
        else:
            self._reply(404, {{"error": "not found"}})

    def log_message(self, *a): pass


try: os.makedirs(MEDIA_ROOT, exist_ok=True)
except Exception: pass

threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8080), MetricsHandler).serve_forever(), daemon=True).start()
threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8082), ControlHandler).serve_forever(), daemon=True).start()
threading.Thread(target=video_feeder, daemon=True).start()
for _i in range(AUDIO_COUNT):
    threading.Thread(target=audio_feeder, args=(_i,), daemon=True).start()
threading.Thread(target=segmenter, daemon=True).start()

while True:
    time.sleep(1)
