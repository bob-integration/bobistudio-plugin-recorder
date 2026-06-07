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
import os, mmap, struct, time, json, signal, threading, subprocess, datetime, sqlite3
from http.server import HTTPServer, BaseHTTPRequestHandler

CONFIG         = {config}
HOSTNAME       = "{hostname}"
PLUGIN_VERSION = "{plugin_version}"

MEDIA_ROOT = CONFIG.get("media_root") or "/mnt/media"
WIDTH      = int(CONFIG.get("width") or 1280)
HEIGHT     = int(CONFIG.get("height") or 720)
FPS        = int(round(float(CONFIG.get("fps") or 25))) or 25
# Genlock broadcast : enregistrement FRAME-ACCURATE = 1 trame écrite par trame d'ENTRÉE (verrou 1:1
# sur l'index source) au lieu d'un échantillonnage horloge mur (qui peut doubler/sauter une trame vs
# la source). Plancher FPS : si l'entrée stalle, on tient la cadence en répétant la dernière trame
# (timeline fichier continue, pas de trou). off → échantillonnage horloge mur hérité.
_gl = CONFIG.get("genlock", True)
GENLOCK = _gl if isinstance(_gl, bool) else str(_gl).strip().lower() in ("1", "true", "yes", "on")

CHROMA  = str(CONFIG.get("chroma") or "422")
# Profondeur du shm d'ENTRÉE (8/10/12 bits). Le pix_fmt d'encodage de sortie (PROFILES) est
# indépendant : ffmpeg convertit la profondeur du shm vers celle du codec si besoin.
BIT_DEPTH = int(CONFIG.get("bit_depth") or 8)
_DEEP   = BIT_DEPTH >= 10
_BPS    = 2 if _DEEP else 1
_BLACK_B = (16 << (BIT_DEPTH - 8)).to_bytes(_BPS, "little")
_NEUT_B  = (1 << (BIT_DEPTH - 1)).to_bytes(_BPS, "little")
_CW     = {{"420": 2, "422": 2, "444": 1}}.get(CHROMA, 2)
_CH     = {{"420": 2, "422": 1, "444": 1}}.get(CHROMA, 1)
PIX_FMT = ({{"420": "yuv420p", "422": "yuv422p", "444": "yuv444p"}}.get(CHROMA, "yuv422p")
           + (("12le" if BIT_DEPTH >= 12 else "10le") if _DEEP else ""))
UV_W = WIDTH // _CW
UV_H = HEIGHT // _CH
V_HEADER_SIZE = 64
V_RING_SIZE   = CONFIG.get("shm_video_ring", 10)
Y_SIZE        = WIDTH * HEIGHT * _BPS
UV_SIZE       = UV_W * UV_H * _BPS
V_FRAME_SIZE  = Y_SIZE + 2 * UV_SIZE
V_TOTAL_SIZE  = V_HEADER_SIZE + V_RING_SIZE * V_FRAME_SIZE

A_SAMPLE_RATE = 48000
A_CHANNELS    = 8
A_HEADER_SIZE = 64
A_RING_SIZE   = CONFIG.get("shm_audio_ring", 100)
A_CHUNK_SIZE  = (A_SAMPLE_RATE // 1000) * A_CHANNELS * 3
A_TOTAL_SIZE  = A_HEADER_SIZE + A_RING_SIZE * A_CHUNK_SIZE

AUDIO_COUNT = max(1, min(8, int(CONFIG.get("audio_count") or 1)))
AUDIO_FIFOS = ["/tmp/recorder_audio_%d.raw" % i for i in range(AUDIO_COUNT)]

# ─── ANC / timecode (ST 2110-40, format identique au receiver MTL : mtl_rx.c) ────
# Slot = [u32 meta_num][u32 udw_fill] + meta_num × anc_meta_rec(8×u16) + udw octets.
ANC_HDR  = 64
ANC_RING = 8
ANC_SLOT = 8192
ANC_TOTAL = ANC_HDR + ANC_RING * ANC_SLOT

EMPTY_FRAME = _BLACK_B * (WIDTH * HEIGHT) + _NEUT_B * (2 * UV_W * UV_H)
SILENCE     = bytes(A_CHUNK_SIZE)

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
SEGMENT_DURATION    = int(CONFIG.get("segment_duration") or 0)   # seconds, 0 = disabled
NAME_TEMPLATE       = str(CONFIG.get("name_template") or "rec_%date%_%heure%")
# Source du timecode enregistré (piste tmcd, écrite par ffmpeg -timecode) :
#   zero = 00:00:00:00 ; anc = ATC décodé du shm ANC d'entrée ; ptp = heure du jour (horloge PTP).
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
    "_tc0_frames":      0,        # TC de départ de l'enregistrement (frames @FPS)
    "_tc0_time":        0.0,      # horloge de réf. du TC de départ (pour la continuité segments)
}}
rec = {{"proc": None}}
metrics_lock = threading.Lock()
metrics = {{"recording": False, "plugin_version": PLUGIN_VERSION, "fps": 0.0}}

_clips_db_lock = threading.Lock()
_CLIPS_DB = os.path.join(MEDIA_ROOT, ".clips.db")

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
def _tc_frames_to_str(total, df=0):
    """frames @FPS → 'HH:MM:SS:FF' (df → ';' avant les frames). Non-drop."""
    total = max(0, int(total))
    f = total % FPS
    secs = total // FPS
    return "%02d:%02d:%02d%c%02d" % ((secs // 3600) % 24, (secs // 60) % 60, secs % 60,
                                     ";" if df else ":", f)

def _read_anc_tc(name):
    """Lit le dernier slot du shm ANC `name` et décode l'ATC (DID/SDID 0x60). Renvoie
    (frames @FPS, df) ou None. Miroir EXACT de decode_atc()/_atc_slot (player ↔ mtl_rx.c)."""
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
            rec = m[base + 8 + mi * 16: base + 8 + mi * 16 + 16]
            did, sdid, line, hori, udw_size, udw_offset, c, s = struct.unpack("<8H", rec)
            if did != 0x60 or sdid != 0x60 or udw_size < 16:
                continue
            udw = m[udw_base + udw_offset: udw_base + udw_offset + 16]
            b = [(udw[i * 2] & 0x0f) | ((udw[i * 2 + 1] & 0x0f) << 4) for i in range(8)]
            frames  = (b[0] & 0x0f) + ((b[0] >> 4) & 0x03) * 10
            seconds = (b[2] & 0x0f) + ((b[2] >> 4) & 0x07) * 10
            minutes = (b[4] & 0x0f) + ((b[4] >> 4) & 0x07) * 10
            hours   = (b[6] & 0x0f) + ((b[6] >> 4) & 0x03) * 10
            df = (b[0] >> 6) & 0x01
            return (hours * 3600 + minutes * 60 + seconds) * FPS + frames, df
        return None
    except Exception:
        return None
    finally:
        for c in (m, f):
            try:
                if c: c.close()
            except Exception: pass

def _compute_start_tc_frames():
    """TC de départ (frames @FPS) selon tc_source. Appelé au (re)démarrage d'un enregistrement."""
    with state_lock:
        src = state.get("tc_source") or "zero"
        anc = state.get("anc_shm") or ""
    if src == "ptp":
        now = datetime.datetime.now()
        fr = int(now.microsecond * FPS / 1000000) % FPS
        return (now.hour * 3600 + now.minute * 60 + now.second) * FPS + fr
    if src == "anc":
        got = _read_anc_tc(anc)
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


def _build_ffmpeg_cmd(out, profile_name, start_tc=None):
    p = PROFILES.get(profile_name) or PROFILES["proxy"]
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-f", "rawvideo", "-pix_fmt", PIX_FMT,
           "-s", "%dx%d" % (WIDTH, HEIGHT),
           "-r", str(FPS), "-thread_queue_size", "512", "-i", "pipe:0"]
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
    # Piste timecode (tmcd) : ffmpeg écrit le TC de départ ; le conteneur l'incrémente par frame.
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

    # TC de départ du segment : 'ptp' suit l'heure du jour (frais à chaque segment) ; 'zero'/'anc'
    # ancrent au 1er segment puis continuent (base + frames écoulées) pour un TC continu.
    with state_lock:
        src = state.get("tc_source") or "zero"
        tc0f = int(state.get("_tc0_frames") or 0); tc0t = float(state.get("_tc0_time") or 0.0)
    if src == "ptp":
        start_frames = _compute_start_tc_frames()
    elif tc0t:
        start_frames = tc0f + int(round((time.time() - tc0t) * FPS))
    else:
        start_frames = _compute_start_tc_frames()
        with state_lock:
            state["_tc0_frames"] = start_frames; state["_tc0_time"] = time.time()
    start_tc = _tc_frames_to_str(start_frames)

    cmd = _build_ffmpeg_cmd(out, prof, start_tc=start_tc)
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    rec["proc"] = p
    with state_lock:
        state["recording"]     = True
        state["file"]          = out
        state["started"]       = time.time()
        state["last_start_tc"] = start_tc   # pour le sidecar XML à la finalisation
    with metrics_lock:
        metrics["recording"] = True
    print("recording [%s] -> %s" % (prof, out))
    return out


def _write_sidecar(out, prof, started, start_tc, tc_src):
    """Écrit un sidecar <fichier>.xml portant les métadonnées du média (portable avec le fichier).
    `project` n'est PAS connu du recorder → l'orchestrateur l'enrichit à l'ingestion."""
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
               WIDTH, HEIGHT, FPS, esc(CHROMA), BIT_DEPTH, esc(str(p.get("codec") or "")),
               esc(str(tc_src or "zero")), esc(str(start_tc or ""))))
        with open(out + ".xml", "w", encoding="utf-8") as f:
            f.write(xml)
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
    # Fichier finalisé → écrit le sidecar de métadonnées à côté.
    if _out and os.path.isfile(_out):
        _write_sidecar(_out, _prof, _started, _stc, _tcs)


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
    f = m = None; cur = None; last_idx = 0
    interval = 1.0 / FPS; next_t = time.time()
    wrote_idx = 0; last_write = time.time()    # genlock : verrou 1:1 + plancher FPS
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
        frame = EMPTY_FRAME; cur_fi = 0
        if m is not None:
            try:
                fi, ts = struct.unpack("QQ", m[0:16])
                if fi != 0:
                    slot = fi % V_RING_SIZE
                    off = V_HEADER_SIZE + slot * V_FRAME_SIZE
                    frame = bytes(m[off:off + V_FRAME_SIZE]); last_idx = fi; cur_fi = fi
            except Exception:
                f = m = None; cur = None
        now = time.time()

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
            # 1 écriture par NOUVELLE trame source (frame-accurate) ; plancher FPS : si l'entrée
            # stalle plus d'une période, on répète la dernière trame pour tenir la cadence fichier.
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
                    "shm":    s["video_shm"],
                    "width":  WIDTH, "height": HEIGHT,
                    "fps":    FPS,   "chroma": CHROMA,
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
                            dur = None   # en cours : durée dans /status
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
                    state["anc_shm"] = shm        # source timecode ST 2110-40 (mode tc_source=anc)
                else:
                    state["video_shm"] = shm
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
                state["_tc0_time"] = 0.0      # nouvelle prise → ré-ancre le TC de départ
            out = _start_record(counter=1)
            self._reply(200, {{"ok": True, "file": out}})
        elif self.path == "/stop":
            _stop_record()
            self._reply(200, {{"ok": True}})
        elif self.path == "/clips/delete":
            name = (body.get("name") or "").strip()
            # reject any path traversal attempt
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
