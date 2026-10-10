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
import os, math, struct, time, json, signal, threading, subprocess, datetime, sqlite3
from http.server import HTTPServer, BaseHTTPRequestHandler
import numpy as np
import bobimxl   # migration MXL : vidéo (Reader) + audio (AudioReader) + ANC (data Reader) — Phases 1/3


def _mxl_lib_state():
    """Variante libmxl réellement chargée (baseline / x86-64-v3) — diagnostic seul, ne doit
    JAMAIS faire échouer /state."""
    try:
        return bobimxl.lib_info()
    except Exception:
        return None

_mxl_inst = bobimxl.Instance()   # domaine MXL ($MXL_DOMAIN ou /dev/shm/mxl)

CONFIG         = {config}
HOSTNAME       = "{hostname}"
PLUGIN_VERSION = "{plugin_version}"

# ─── Niveau de log ─────────────────────────────────────────────────────────
# `log_level` (config_schema du plugin, défaut « info ») filtre les impressions du script.
# Le critère n'est PAS « verbeux vs silencieux » mais ÉVÉNEMENT vs MÉTRIQUE :
#   debug   — le lance-flammes : par trame, par bande, décisions internes
#   info    — ÉVÉNEMENTS rares et signifiants  ← DÉFAUT (toujours visible) : démarrage/
#             arrêt, session ouverte/fermée, changement de format, reconnexion, repli sur
#             un chemin dégradé, entrée qui apparaît/disparaît, rebascule.
#   warning — anomalies et replis subis
#   error   — échecs
# RÈGLE 1 : après une panne, le journal PAR DÉFAUT doit permettre de RECONSTITUER
#   l'histoire. Élever le niveau après coup ne récupère RIEN : ce qui n'a pas été écrit
#   est perdu. On ne coupe donc pas l'information, on coupe la redondance.
# RÈGLE 2 : une MÉTRIQUE PÉRIODIQUE (fps, compteurs) ne se journalise PAS — elle est déjà
#   publiée sur :8080 et échantillonnée par l'orchestrateur. La journaliser duplique la
#   mesure ET consomme la fenêtre de rétention (journal Docker non roté : le bruit purge
#   les lignes utiles anciennes). Au mieux `debug`.
# RÈGLE 3 : un événement qui peut partir EN RAFALE s'AGRÈGE sur une fenêtre et sort en UNE
#   ligne périodique (« N frames lentes sur la dernière minute, pire … ») — le signal
#   reste, le spam disparaît.
# Réglable à chaud, sans redéployer, quand le plugin expose l'endpoint de contrôle :
# POST :8082/log_level {{"level": "debug"}} (exposé aux macros via param_tree/actions).
_LOG_ORDER = {{"debug": 10, "info": 20, "warning": 30, "error": 40}}
LOG_LEVEL = str(CONFIG.get("log_level") or "info").strip().lower()
if LOG_LEVEL not in _LOG_ORDER:
    LOG_LEVEL = "info"
_LOG_MIN = _LOG_ORDER[LOG_LEVEL]


def log(msg, niveau="info"):
    """Impression gatée par le niveau de log courant (défaut du message : « info »)."""
    if _LOG_ORDER.get(niveau, 20) >= _LOG_MIN:
        print(msg, flush=True)


def set_log_level(niveau):
    """Change le niveau à chaud. Renvoie True si le niveau est reconnu."""
    global LOG_LEVEL, _LOG_MIN
    lv = str(niveau or "").strip().lower()
    if lv not in _LOG_ORDER:
        return False
    LOG_LEVEL, _LOG_MIN = lv, _LOG_ORDER[lv]
    return True



MEDIA_ROOT = CONFIG.get("media_root") or "/mnt/media"

# FPS reste au niveau module : nécessaire pour les timecodes avant que le format
# de l'entrée soit connu. Mis à jour si le format injecté porte un fps différent.
_DEFAULT_FPS = int(round(float(CONFIG.get("fps") or 25))) or 25

# Genlock broadcast : enregistrement FRAME-ACCURATE = 1 trame écrite par trame d'ENTRÉE.
_gl = CONFIG.get("genlock", True)
GENLOCK = _gl if isinstance(_gl, bool) else str(_gl).strip().lower() in ("1", "true", "yes", "on")

# ── MODE TRANCHE (chantier latence sous-trame, cf. patch mxl-planar-slices) ─────────────────
# slice_mode=true → CONSOMMATEUR progressif : la vidéo SUIT le grain de TÊTE par tranches
# (get_slice, réveil à chaque commit partiel — pattern pyramide _slice_src) et copie les
# bandes dans un tampon de trame AU FIL de l'arrivée ; la trame COMPLÈTE est livrée au muxer
# exactement comme aujourd'hui (l'écriture fichier reste par trame entière — le gain est de
# ne plus payer l'attente du commit final + la copie, quelques ms). Budget 1,5×période,
# repli grain complet précédent, watchdog stale avec GC close→reopen. ENTRELACÉ →
# chemin historique (appariement de champs whole-frame). AUCUN changement de format de
# fichier ni de timestamps. slice_mode absent/False → chemin historique octet-identique.
_slm = CONFIG.get("slice_mode", False)
SLICE_MODE  = _slm if isinstance(_slm, bool) else str(_slm).strip().lower() in ("1", "true", "yes", "on")
SLICE_LINES = max(1, int(CONFIG.get("slice_lines") or 36))   # réservé (granularité côté producteur)

# Watchdog Reader périmé (suivi de tête) : source qui n'avance plus depuis ce délai alors que
# le flux existe = shm probablement RECRÉÉ sous le même nom → rouvrir le Reader (cf. pyramide).
_STALE_REOPEN_NS = 500_000_000

def _copy_band(dst, src, a, b, lyt):
    """MODE TRANCHE — copie IDENTITÉ des lignes image [a, b) sur les 3 plans (Y|Cb|Cr) du
    payload planar, en OCTETS plats (pattern delay _copy_band). `b` est aligné chroma par
    l'appelant (sr -= sr % ch). Renvoie b (cumul de lignes copiées)."""
    if b <= a:
        return a
    yr = lyt["width"] * lyt["bps"]
    dst[a * yr:b * yr] = src[a * yr:b * yr]
    ca = a // lyt["ch"]; cb = b // lyt["ch"]
    if cb > ca:
        ur = lyt["uv_w"] * lyt["bps"]; o1 = lyt["y_sz"]; o2 = lyt["y_sz"] + lyt["uv_sz"]
        dst[o1 + ca * ur:o1 + cb * ur] = src[o1 + ca * ur:o1 + cb * ur]
        dst[o2 + ca * ur:o2 + cb * ur] = src[o2 + ca * ur:o2 + cb * ur]
    return b

# (ex-shm_video_ring/V_RING_SIZE/V_HEADER_SIZE : dimensionnaient un ancien shm maison vidéo —
# retiré 2026-08-09, constante morte, cf. _make_layout/_detect_fmt ci-dessous.)

A_SAMPLE_RATE = 48000
A_CHANNELS    = 8
# Migration MXL Phase 3 : audio = flux MXL float32 (bobimxl.AudioReader) → ffmpeg -f f32le.
A_BLOCK       = A_SAMPLE_RATE // 1000               # 48 samples = 1 ms (lecture gapless)
A_CHUNK_SIZE  = A_BLOCK * A_CHANNELS * 4            # 1 ms float32 8ch (silence/dimensionnement)
# (ex-shm_audio_ring/A_RING_SIZE/A_HEADER_SIZE/A_TOTAL_SIZE : dimensionnaient un ancien shm
# maison audio ; retiré 2026-08-09, constante morte — A_CHUNK_SIZE reste utile ailleurs.)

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
_audio_shms = {{"audio_shm_%d" % (i + 1):
    (CONFIG.get("audio_shm_%d" % (i + 1)) or (_compat_audio if i == 0 else "")).strip()
    for i in range(AUDIO_COUNT)}}
state = {{
    "video_shm":        (CONFIG.get("video_shm") or "").strip(),
    "audio_shm":        _audio_shms.get("audio_shm_1", ""),   # compat hot-wire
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
metrics = {{"recording": False, "plugin_version": PLUGIN_VERSION, "fps": 0.0,
            "slice_mode": False,    # vrai dès qu'une source TRANCHÉE est effectivement suivie
            "record_error": "",     # dernier arrêt ANORMAL d'ffmpeg (vide = aucun)
            "ffmpeg_log": []}}      # dernières lignes d'erreur d'ffmpeg

# ── Journal d'ffmpeg : il tournait en `stderr=DEVNULL`. Un ffmpeg qui refusait un profil (DNxHD
# hors 1080, résolution non supportée…) ou mourait en cours de route ne laissait AUCUNE trace, et
# l'état restait « enregistre » sur un fichier vide. Ses erreurs sont désormais lues, journalisées
# et publiées ; sa mort est détectée par le segmenteur (cf. _watch_ffmpeg).
_FF_TAIL = 30

def _drain_ffmpeg_stderr(proc):
    try:
        for raw in iter(proc.stderr.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            log("ffmpeg : %s" % line, "warning")
            with metrics_lock:
                metrics["ffmpeg_log"] = (metrics["ffmpeg_log"] + [line])[-_FF_TAIL:]
    except Exception:
        pass

_clips_db_lock = threading.Lock()
_CLIPS_DB = os.path.join(MEDIA_ROOT, ".clips.db")


# ─── format adaptatif ─────────────────────────────────────────────────────────
def _make_layout(w, h, chroma="422", bit_depth=8, fps=25,
                 interlace_mode="progressive", field_order="", frame_fps=None):
    # ENTRELACÉ NATIF (modèle SDK MXL) : un GRAIN = 1 CHAMP (½ hauteur), cadence champ.
    # `h`/`fps` reçus de reader.format() sont les dims/cadence de GRAIN (= champ si entrelacé).
    # On enregistre TEL QUEL (« record as-is ») : on entrelace les 2 grains-champs dans une
    # TRAME fichier (top→lignes paires, bottom→impaires) — AUCUN désentrelacement (zéro perte).
    interlaced = str(interlace_mode).startswith("interlaced")
    w -= w % 2; h -= h % 2
    deep = bit_depth >= 10; bps = 2 if deep else 1
    cw = {{"420": 2, "422": 2, "444": 1}}.get(chroma, 2)
    ch = {{"420": 2, "422": 1, "444": 1}}.get(chroma, 1)
    uv_w = w // cw; uv_h = h // ch
    y_sz = w * h * bps; uv_sz = uv_w * uv_h * bps
    fr_sz = y_sz + 2 * uv_sz                       # taille d'un GRAIN (= champ si entrelacé)
    # plans du grain (champ) : (taille_octets, octets_par_ligne) pour l'entrelacement ligne à ligne
    planes = [(y_sz, w * bps), (uv_sz, uv_w * bps), (uv_sz, uv_w * bps)]
    # dims/cadence de TRAME (= ce que ffmpeg encode dans le fichier)
    frame_h  = h * 2 if interlaced else h
    frame_sz = fr_sz * 2 if interlaced else fr_sz
    f_fps    = int(round(frame_fps)) if (interlaced and frame_fps) else fps
    pix_fmt = ({{"420": "yuv420p", "422": "yuv422p", "444": "yuv444p"}}.get(chroma, "yuv422p")
               + (("12le" if bit_depth >= 12 else "10le") if deep else ""))
    black_b = (16 << (bit_depth - 8)).to_bytes(bps, "little")
    neut_b  = (1 << (bit_depth - 1)).to_bytes(bps, "little")
    empty   = black_b * (w * frame_h) + neut_b * (2 * uv_w * (frame_h // ch))
    return dict(width=w, height=h, chroma=chroma, bit_depth=bit_depth, fps=fps, bps=bps,
                cw=cw, ch=ch, uv_w=uv_w, uv_h=uv_h, y_sz=y_sz, uv_sz=uv_sz, planes=planes,
                fr_sz=fr_sz, frame_sz=frame_sz, pix_fmt=pix_fmt, empty=empty,
                interlaced=interlaced, field_order=(field_order or "tff"),
                frame_height=frame_h, frame_fps=f_fps)


def _weave_fields(first_b, second_b, lyt):
    """Entrelace 2 grains-champs en une TRAME fichier (record as-is, sans désentrelacement).
    `first_b` = grain d'index PAIR (1er champ) ; `second_b` = index impair (2e champ).
    field_order=tff → 1er champ = lignes paires ; bff → 1er champ = lignes impaires."""
    bff = lyt["field_order"] == "bff"
    out = bytearray(); off = 0
    for (psz, rb) in lyt["planes"]:
        a = np.frombuffer(first_b,  dtype=np.uint8, count=psz, offset=off).reshape(-1, rb)
        b = np.frombuffer(second_b, dtype=np.uint8, count=psz, offset=off).reshape(-1, rb)
        fr = np.empty((a.shape[0] * 2, rb), dtype=np.uint8)
        if bff:
            fr[1::2] = a; fr[0::2] = b
        else:
            fr[0::2] = a; fr[1::2] = b
        out += fr.tobytes(); off += psz
    return bytes(out)

# (ex-_detect_fmt : heuristique 16:9 depuis la taille d'un ancien shm maison — jamais appelée,
# reposait sur V_HEADER_SIZE/V_RING_SIZE ci-dessus. Retirée 2026-08-09, code mort.)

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
    """Lit le dernier grain du FLUX ANC MXL `name` (data, video/smpte291) et décode l'ATC
    (DID/SDID 0x60). Renvoie (frames @fps, df) ou None. Appelé ponctuellement (début d'enreg.)
    → Reader ouvert/fermé à la volée.

    Le codage du grain est celui ANNONCÉ par le producteur (`bobi_anc_format` du flowDef) :
    RFC 8331 (normatif, interopérable) ou l'ancien format maison. `bobimxl.anc_unpack` aiguille
    → un producteur pas encore migré reste lisible (flotte MIXTE)."""
    if not name:
        return None
    rd = None
    try:
        rd = bobimxl.Reader(_mxl_inst, name)   # flux ANC data MXL (lève si absent)
        got = rd.get_latest()
        if got is None:
            return None
        fd = _mxl_inst.flow_def(name)          # → codage annoncé par le producteur
        tc = bobimxl.anc_atc_decode(bobimxl.anc_unpack(bytes(got[2]), fd))
        if tc is None:
            return None
        hours, minutes, seconds, frames, df = tc
        return (hours * 3600 + minutes * 60 + seconds) * fps + frames, (1 if df else 0)
    except Exception:
        return None
    finally:
        if rd is not None:
            try: rd.close()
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
    il = lyt.get("interlaced")
    in_h = lyt["frame_height"] if il else lyt["height"]
    in_r = lyt["frame_fps"]    if il else lyt["fps"]
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-f", "rawvideo", "-pix_fmt", lyt["pix_fmt"],
           "-s", "%dx%d" % (lyt["width"], in_h),
           "-r", str(in_r), "-thread_queue_size", "512", "-i", "pipe:0"]
    for fifo in AUDIO_FIFOS:
        cmd += ["-f", "f32le", "-ar", str(A_SAMPLE_RATE), "-ac", str(A_CHANNELS),
                "-thread_queue_size", "512", "-i", fifo]
    cmd += ["-c:v", p["codec"]]
    if p["preset"]:
        cmd += ["-preset", p["preset"]]
    if p["bitrate"]:
        cmd += ["-b:v", p["bitrate"]]
    cmd += ["-pix_fmt", p["pix_fmt"]]
    if il:
        # encode ENTRELACÉ (record as-is) : marque l'interlace + DCT/ME entrelacés + ordre de champ
        cmd += ["-flags", "+ilme+ildct",
                "-top", "0" if lyt["field_order"] == "bff" else "1",
                "-field_order", "bb" if lyt["field_order"] == "bff" else "tt"]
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
            log("fifo error %s: %s" % (fifo, e), "warning")

    fps = lyt["frame_fps"]   # timecode = cadence TRAME (25 en entrelacé, pas la cadence champ 50)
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
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    threading.Thread(target=_drain_ffmpeg_stderr, args=(p,), daemon=True).start()
    with metrics_lock:
        metrics["record_error"] = ""; metrics["ffmpeg_log"] = []
    rec["proc"] = p
    with state_lock:
        state["recording"]     = True
        state["file"]          = out
        state["started"]       = time.time()
        state["last_start_tc"] = start_tc
    with metrics_lock:
        metrics["recording"] = True
    log("recording [%s] %dx%d@%d%s %s -> %s" % (prof, lyt["width"], lyt["frame_height"],
        lyt["frame_fps"], "i" if lyt["interlaced"] else "p", lyt["chroma"], out), "info")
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
            '  <format width="%d" height="%d" fps="%d" scan="%s" chroma="%s" bit_depth="%d" codec="%s"/>\n'
            '  <timecode source="%s" present="true" start="%s"/>\n'
            '</media>\n'
            % (esc(os.path.basename(out)), esc(HOSTNAME), esc(created), dur, esc(str(prof)),
               lyt["width"], lyt["frame_height"], lyt["frame_fps"],
               ("interlaced_" + lyt["field_order"]) if lyt["interlaced"] else "progressive",
               esc(lyt["chroma"]), lyt["bit_depth"],
               esc(str(p.get("codec") or "")),
               esc(str(tc_src or "zero")), esc(str(start_tc or ""))))
        with open(out + ".xml", "w", encoding="utf-8") as xf:
            xf.write(xml)
    except Exception as e:
        log("sidecar error: %s" % e, "warning")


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
def _watch_ffmpeg():
    """ffmpeg mort alors qu'on enregistre → on le DIT (journal + `record_error`) et l'état repasse à
    « arrêté », au lieu d'afficher un enregistrement qui n'écrit plus rien."""
    p = rec["proc"]
    with state_lock:
        recording = state["recording"]; out = state.get("file")
    if not (recording and p is not None):
        return
    rc = p.poll()
    if rc is None:
        return
    with metrics_lock:
        tail = list(metrics.get("ffmpeg_log") or [])[-3:]
    msg = "ffmpeg s'est arrêté (code %s) pendant l'enregistrement de %s%s" % (
        rc, os.path.basename(out or "?"), (" — " + " | ".join(tail)) if tail else "")
    log(msg, "error")
    with metrics_lock:
        metrics["record_error"] = msg
    _stop_record()


def segmenter():
    while True:
        time.sleep(1)
        try:
            _watch_ffmpeg()
        except Exception as e:
            log("surveillance ffmpeg : %s" % e, "warning")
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
    reader = None; cur = None; last_idx = 0
    interval = 1.0 / _DEFAULT_FPS; next_t = time.time()
    wrote_idx = 0; last_write = time.time()
    cnt = 0; start = time.time()
    prev_lyt_key = None   # (width, height, chroma, bit_depth, fps) — détecte un changement de format
    # MODE TRANCHE : tampon de trame persistant (assemblage par bandes) + suivi du grain de tête.
    sl_buf = None; sl_view = None   # bytearray fr_sz + vue numpy ÉCRIVABLE dessus
    sl_last = -1                    # dernier grain de tête ASSEMBLÉ (complet ou replié)
    last_fresh_ns = time.time_ns()  # dernier grain frais (watchdog stale du suivi de tête)

    while True:
        if bus_error.is_set():
            bus_error.clear()
            try: reader and reader.close()
            except Exception: pass
            reader = None; cur = None

        with state_lock:
            recording = state["recording"]; want = state["video_shm"]

        with _lyt_lock:
            lyt = dict(_cur_lyt)

        # ── (ré)ouverture du flux MXL d'entrée ───────────────────────────────
        if want != cur:
            try: reader and reader.close()
            except Exception: pass
            reader = None; cur = want; last_idx = 0
            sl_last = -1; last_fresh_ns = time.time_ns()
        if want and reader is None:
            try: reader = bobimxl.Reader(_mxl_inst, want)
            except Exception: reader = None

        # ── format LU DU flow_def (source de vérité côté donnée) ─────────────
        if reader is not None:
            _f = reader.format()
            if _f:
                _fps = max(1, round(_f["fps_num"] / _f["fps_den"]))   # cadence de GRAIN (champ)
                _im = _f.get("interlace_mode", "progressive")
                _ffps = round((_f.get("frame_fps_num") or _f["fps_num"]) /
                              (_f.get("frame_fps_den") or _f["fps_den"]))
                new_key = (_f["width"], _f["height"], _f["chroma"], _f["bit_depth"], _fps, _im)
                if new_key != prev_lyt_key:
                    lyt = _make_layout(_f["width"], _f["height"], _f["chroma"], _f["bit_depth"], _fps,
                                       interlace_mode=_im, field_order=_f.get("field_order", ""),
                                       frame_fps=_ffps)
                    with _lyt_lock:
                        _cur_lyt = lyt
                    # pacing à la cadence TRAME en entrelacé (1 trame fichier = 2 grains-champs)
                    interval = 1.0 / (lyt["frame_fps"] if lyt["interlaced"] else _fps)
                    prev_lyt_key = new_key

        # ── lecture de la trame ──────────────────────────────────────────────
        frame = lyt["empty"]; cur_fi = 0
        if reader is not None and SLICE_MODE and not lyt["interlaced"]:
            # ─── MODE TRANCHE : SUIVRE le grain de TÊTE par tranches (pattern pyramide) ───
            # Les bandes sont copiées dans sl_buf au fil de leur arrivée ; à la fin le tampon
            # porte une trame COMPLÈTE, livrée au muxer comme aujourd'hui (aucun changement
            # de format ni de timestamps — le pacing/push en aval est inchangé).
            if sl_buf is None or len(sl_buf) != lyt["fr_sz"]:
                sl_buf = bytearray(lyt["empty"][:lyt["fr_sz"]])
                sl_view = np.frombuffer(sl_buf, dtype=np.uint8)   # vue écrivable (bytearray)
                sl_last = -1
            try:
                h = reader.head_index()
                if h != bobimxl.MXL_UNDEFINED_INDEX and h > 0:
                    if h < sl_last:            # producteur recréé (index reparti en arrière)
                        sl_last = -1
                    if h != sl_last:
                        # 1ʳᵉ tranche du grain de tête ; pas encore là ou flux sans le patch
                        # slices → repli get_latest (grain complet, boucle dégénérée).
                        got = reader.get_slice(h, 1, timeout_ns=2_000_000)
                        if got is None:
                            got = reader.get_latest()
                        if (got is not None and got[0] != sl_last
                                and got[2].size >= lyt["fr_sz"]):
                            gidx, gi_s, sview = got   # vue ZÉRO-COPIE (jamais lue au-delà du valide)
                            total = max(1, int(gi_s.totalSlices or 1))
                            islh  = max(1, lyt["height"] // total)   # lignes source par tranche
                            valid = max(1, int(gi_s.validSlices or 1))
                            if total > 1:
                                with metrics_lock: metrics["slice_mode"] = True
                            # Budget d'attente TOTAL ≈ 1,5 période : une source en retard ne
                            # bloque jamais le pacing au-delà d'une demi-trame après le nominal.
                            deadl = time.monotonic_ns() + int(1.5e9 * interval)
                            written = 0
                            for j in range(1, total + 1):
                                if j > valid:
                                    left = deadl - time.monotonic_ns()
                                    g = (reader.get_slice(gidx, j, timeout_ns=max(1, left))
                                         if left > 0 else None)
                                    if g is not None:
                                        valid = max(j, int(g[1].validSlices or j))
                                    else:
                                        # Budget épuisé / producteur en retard → REPLI : compléter
                                        # depuis le grain COMPLET précédent (léger tearing d'UNE
                                        # image) ; sinon le bas du tampon garde la trame précédente.
                                        gp = (reader.get(gidx - 1, timeout_ns=2_000_000)
                                              if gidx > 0 else None)
                                        if gp is not None and gp[2].size >= lyt["fr_sz"]:
                                            written = _copy_band(sl_view, gp[2], written,
                                                                 lyt["height"], lyt)
                                        break
                                # Tranche source j dispo : lignes [0, sr) valides sur les 3 plans
                                # → copie IDENTITÉ du delta, bornée au multiple de lignes chroma.
                                sr = min(lyt["height"], j * islh); sr -= sr % lyt["ch"]
                                written = _copy_band(sl_view, sview, written, sr, lyt)
                            sl_last = gidx; last_idx = gidx
                            last_fresh_ns = time.time_ns()
                    elif (time.time_ns() - last_fresh_ns) > _STALE_REOPEN_NS:
                        # Watchdog : source figée trop longtemps → rouvrir le Reader (shm recréé
                        # sous le même nom). GC ENTRE close et reopen (parade générique du piège
                        # des générations, motif pyramide) : sans GC le flux périmé reste
                        # résolvable par nom et le reopen retombe sur L'ORPHELIN → gel permanent.
                        try: reader.close()
                        except Exception: pass
                        try: _mxl_inst.garbage_collect()
                        except Exception: pass
                        try: reader = bobimxl.Reader(_mxl_inst, want)
                        except Exception: reader = None; cur = None
                        last_fresh_ns = time.time_ns()
            except Exception:
                try: reader and reader.close()
                except Exception: pass
                reader = None; cur = None
            if sl_last > 0:
                # trame assemblée courante (le pacing en aval répète la dernière trame si figé)
                frame = sl_buf; cur_fi = sl_last
        elif reader is not None:
            try:
                got = reader.get_latest()
                if got is not None and len(got[2]) == lyt["fr_sz"]:
                    if lyt["interlaced"]:
                        # record as-is : apparier les 2 grains-champs de la DERNIÈRE trame complète
                        # (index pair = 1er champ). fi = (L-1)//2 garantit les 2 champs écrits.
                        L = got[0]; fi = (L - 1) // 2
                        if fi >= 0:
                            g0 = reader.get(2 * fi); g1 = reader.get(2 * fi + 1)
                            if (g0 is not None and g1 is not None
                                    and len(g0[2]) == lyt["fr_sz"] and len(g1[2]) == lyt["fr_sz"]):
                                frame = _weave_fields(bytes(g0[2]), bytes(g1[2]), lyt)
                                last_idx = L; cur_fi = fi
                    else:
                        frame = bytes(got[2]); last_idx = got[0]; cur_fi = got[0]
            except Exception:
                try: reader.close()
                except Exception: pass
                reader = None; cur = None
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
    shm_key = "audio_shm_%d" % (fifo_idx + 1)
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
        # Entrée audio = FLUX MXL float32 (bobimxl.AudioReader), lu GAPLESS (cf. streamer) : suivi de
        # position `pos` par blocs de 1 ms, resync sur head au décrochage, SILENCE cadencé sinon.
        ar = None; pos = None; last_try = 0.0
        sil_start = time.monotonic(); sil_written = 0
        try:
            while True:
                with state_lock:
                    recording = state["recording"]; want = state.get(shm_key, "")
                if not recording or rec["proc"] is None:
                    break
                if (ar is None or ar.name != want) and (time.monotonic() - last_try) > 1.0:
                    last_try = time.monotonic()
                    if ar is not None:
                        try: ar.close()
                        except Exception: pass
                    try: ar = bobimxl.AudioReader(_mxl_inst, want) if want else None
                    except Exception: ar = None
                    pos = None
                wrote_real = False
                if ar is not None:
                    try:
                        head = ar.head_index()
                    except Exception:
                        try: ar.close()
                        except Exception: pass
                        ar = None; head = bobimxl.MXL_UNDEFINED_INDEX
                    if ar is not None and head != bobimxl.MXL_UNDEFINED_INDEX:
                        if pos is None:
                            pos = head
                        guard = 0
                        while pos <= head and guard < 512:
                            r = ar.read_from(pos, A_BLOCK)
                            if r is None:
                                if pos < head:
                                    pos = head; continue
                                break
                            fifo.write(r.tobytes())   # (n,8) float32 contigu = f32le entrelacé
                            pos += A_BLOCK; wrote_real = True; guard += 1
                        if wrote_real:
                            fifo.flush()
                            sil_start = time.monotonic(); sil_written = 0
                if wrote_real:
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
            for c in (fifo, ar):
                try:
                    if c: c.close()
                except Exception: pass


# ─── HTTP : :8080 metrics + :8082 control ─────────────────────────────────────
class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        with metrics_lock: payload = dict(metrics)
        # Bouches-trous amont ÉCARTÉS (cf. bobimxl.MXL_GRAIN_FLAG_INVALID) : seul témoin du
        # comblement d'un trou par le producteur — cadence, index et statut de lecture restent
        # tous parfaits pendant l'épisode. Calculé à la requête : aucun coût par trame.
        payload["invalid_grains"] = bobimxl.invalid_grains_report()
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
        # /state = alias de /status (nom canonique des plugins, lu par les macros).
        if self.path in ("/status", "/state"):
            with state_lock: s = dict(state)
            with _lyt_lock: lyt = dict(_cur_lyt)
            dur  = (time.time() - s["started"]) if s["recording"] and s["started"] else 0.0
            size = 0
            try:
                if s["file"] and os.path.exists(s["file"]): size = os.path.getsize(s["file"])
            except Exception: pass
            self._reply(200, {{
                "mxl_lib":          _mxl_lib_state(),
                "recording":        s["recording"],
                "record_error":     metrics.get("record_error", ""),   # arrêt anormal d'ffmpeg
                "ffmpeg_log":       list(metrics.get("ffmpeg_log") or [])[-10:],
                "file":             s["file"],
                "duration_s":       round(dur, 1),
                "size_bytes":       size,
                "video_shm":        s["video_shm"],
                "audio_shm":        s.get("audio_shm_1", s.get("audio_shm", "")),
                "source_video": {{
                    "shm":       s["video_shm"],
                    "width":     lyt["width"],  "height":    lyt["frame_height"],
                    "fps":       lyt["frame_fps"],     "chroma":    lyt["chroma"],
                    "bit_depth": lyt["bit_depth"],
                    "scan":      ("interlaced_" + lyt["field_order"]) if lyt["interlaced"] else "progressive",
                }} if s["video_shm"] else None,
                "source_audios": [
                    {{"shm": s.get("audio_shm_%d" % (i + 1), ""), "channels": A_CHANNELS,
                      "sample_rate": A_SAMPLE_RATE, "track": i + 1}}
                    for i in range(AUDIO_COUNT)
                ],
                "source_audio": {{
                    "shm":        s.get("audio_shm_1", s.get("audio_shm", "")),
                    "channels":   A_CHANNELS,
                    "sample_rate": A_SAMPLE_RATE,
                    "track": 1,
                }} if s.get("audio_shm_1") or s.get("audio_shm") else None,
                "profile":          s["profile"],
                "segment_duration": s["segment_duration"],
                "name_template":    s["name_template"],
                "clip_counter":     s["clip_counter"],
                "tc_source":        s.get("tc_source", "zero"),
                "anc_shm":          s.get("anc_shm", ""),
                "media_root":       MEDIA_ROOT,
                "log_level":        LOG_LEVEL,   # lisible en condition de macro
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
                    key = "audio_shm_%d" % (slot + 1)
                    if key in state:
                        state[key] = shm
                    state["audio_shm"] = state.get("audio_shm_1", shm)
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
        elif self.path == "/log_level":
            # Verbosité À CHAUD (pas de redéploiement) : instruction d'incident. Le niveau
            # PERSISTANT reste le champ `log_level` du config_schema ; celui-ci est volatil.
            ok = set_log_level(body.get("level") or body.get("log_level"))
            self._reply(200 if ok else 400, {{"ok": ok, "log_level": LOG_LEVEL}})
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
