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
import os, re, shutil, time, json, signal, threading, subprocess, datetime, sqlite3, collections, queue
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

# (ex-shm_video_ring/V_RING_SIZE/V_HEADER_SIZE : dimensionnaient un ancien shm maison vidéo —
# retiré 2026-08-09, constante morte, cf. _make_layout/_detect_fmt ci-dessous.)

A_SAMPLE_RATE = 48000
A_CHANNELS    = 8
# Audio : flux MXL float32 (bobimxl.AudioReader) → ffmpeg -f f32le, 8 canaux par piste.

# 0 = fichier SANS audio (avant 0.18.0, `or 1` changeait 0 en 1 : une piste de silence 8 canaux).
_ac = CONFIG.get("audio_count")
AUDIO_COUNT = max(0, min(8, int(_ac))) if _ac not in (None, "") else 1

# ─── DISPOSITION DES PISTES AUDIO ─────────────────────────────────────────────────────────────
# Chaque entrée audio est un flux MXL de 8 canaux. Jusqu'en 0.22, chacune devenait UNE piste de
# 8 canaux (ffmpeg) — ou 8 pistes mono (MXF par bmx) : deux dispositions selon le conteneur, aucune
# réglable. Désormais, pour tous les conteneurs : `audio_layout` = multi (une piste par entrée,
# défaut, comportement d'avant pour ffmpeg) | stereo (paires 1-2, 3-4… ; un canal seul en mono si
# le nombre est impair) | mono (une piste par canal), sur les `audio_channels` PREMIERS canaux de
# chaque entrée (1 à 8). Avid : toujours mono (l'OP-Atom d'Avid n'a que des pistes mono).
AUDIO_LAYOUTS = ("multi", "stereo", "mono")


def _norm_layout(v):
    v = str(v or "").strip().lower()
    return v if v in AUDIO_LAYOUTS else "multi"


def _norm_channels(v):
    try:
        return max(1, min(A_CHANNELS, int(v)))
    except (TypeError, ValueError):
        return A_CHANNELS


def _audio_tracks(layout, nch):
    """[(entrée 0-based, [canaux 0-based])] dans l'ordre des pistes du fichier."""
    out = []
    chs = list(range(nch))
    for i in range(AUDIO_COUNT):
        if layout == "mono":
            out += [(i, [c]) for c in chs]
        elif layout == "stereo":
            out += [(i, chs[k:k + 2]) for k in range(0, nch, 2)]
        else:
            out.append((i, chs))
    return out
def _fifo_paths(counter):
    """Tubes audio PROPRES à un fichier : à la segmentation, le fichier suivant démarre pendant
    que le précédent se finalise — des chemins partagés seraient recréés sous ses pieds."""
    return ["/tmp/recorder_audio_%d_%d.raw" % (counter, i) for i in range(AUDIO_COUNT)]

# Profils d'encodage. Chacun doit tenir le TEMPS RÉEL sur les cœurs du conteneur (profil 4 cœurs) :
# un profil qui n'y arrive pas fait déborder la file et jette des trames (`dropped_frames`).
# Mesuré au banc le 2026-10-11, dl360-1, 1080p50 4:2:2 8 bits, temps pour encoder 3 s de vidéo :
#   proxy x264 veryfast 8M 1,7 s · mezzanine x264 veryfast 50M 4:2:2 1,8 s (preset « slow » :
#   15 s pour 6 s, jamais tenu) · ProRes HQ encodeur `prores` 2,0 s (`prores_ks` : 12,7 s, jamais
#   tenu) · FFV1 en tranches 2,3 s · DNxHD 0,7 s. Les R620 (Sandy Bridge) sont plus lents : à mesurer.
# proxy        : H.264 veryfast 8 Mb/s yuv420p   — édition légère, stockage minimal
# mezzanine    : H.264 veryfast 50 Mb/s yuv422p  — masters post-prod
# archive      : FFV1 sans perte, yuv422p        — conservation long terme
# prores_*     : ProRes 422 Proxy / LT / 422 / HQ, et 4444 (encodeur `prores`, 10 bits)
# dnxhd_sq/hq : DNxHD 115 / 175 Mb/s À 25 i/s — 1920×1080 seulement ; le débit DOUBLE à 50 i/s
#   (ffmpeg prend le CID de la cadence : 654 Mo pour 20 s de « 115 » en 1080p50, mesuré)
# dnxhd_hqx    : DNxHR HQX 10 bits, toute résolution
_PRORES = lambda prof, pix="yuv422p10le": {{"codec": "prores", "preset": None, "bitrate": None, "pix_fmt": pix,
    "audio_codec": "pcm_s24le", "audio_bitrate": None, "ext": ".mov",
    "extra_args": ["-profile:v", str(prof), "-vendor", "apl0"]}}
PROFILES = {{
    "proxy":       {{"codec": "libx264",   "preset": "veryfast", "bitrate": "8M",   "pix_fmt": "yuv420p",     "audio_codec": "aac",       "audio_bitrate": "192k", "ext": ".mp4"}},
    "mezzanine":   {{"codec": "libx264",   "preset": "veryfast", "bitrate": "50M",  "pix_fmt": "yuv422p",     "audio_codec": "aac",       "audio_bitrate": "256k", "ext": ".mp4"}},
    "archive":     {{"codec": "ffv1",      "preset": None,       "bitrate": None,   "pix_fmt": "yuv422p",     "audio_codec": "pcm_s24le", "audio_bitrate": None,   "ext": ".mkv",
                     "extra_args": ["-level", "3", "-slices", "24", "-g", "1", "-threads", str(max(1, len(os.sched_getaffinity(0))))]}},
    "prores_proxy": _PRORES(0),
    "prores_lt":   _PRORES(1),
    "prores_422":  _PRORES(2),
    "prores_hq":   _PRORES(3),
    "prores_4444": _PRORES(4, "yuv444p10le"),
    "dnxhd_sq":    {{"codec": "dnxhd",     "preset": None,       "bitrate": "115M", "pix_fmt": "yuv422p",     "audio_codec": "pcm_s24le", "audio_bitrate": None,   "ext": ".mov"}},
    "dnxhd_hq":    {{"codec": "dnxhd",     "preset": None,       "bitrate": "175M", "pix_fmt": "yuv422p",     "audio_codec": "pcm_s24le", "audio_bitrate": None,   "ext": ".mov"}},
    # HQX = 10 bits : ffmpeg refuse le DNxHD 10 bits « 220x » en 1080p50 (encodeur non ouvert,
    # mesuré le 2026-10-11) → DNxHR HQX, défini à toute résolution et toute cadence.
    "dnxhd_hqx":   {{"codec": "dnxhd",     "preset": None,       "bitrate": None,   "pix_fmt": "yuv422p10le", "audio_codec": "pcm_s24le", "audio_bitrate": None,   "ext": ".mov",
                     "extra_args": ["-profile:v", "dnxhr_hqx"]}},
}}

# ─── FICHIER LISIBLE PENDANT L'ENREGISTREMENT (« growing file ») ─────────────────────────────
# Pour monter ou relire un fichier pendant qu'il s'écrit (Edit While Ingest ; relecture en
# différé par le player, élément bobigrowsrc). Un MP4/MOV classique n'a son index qu'à la fin :
# illisible tant qu'il n'est pas clos. Deux formats, au choix :
#   mov : MOV FRAGMENTÉ (moov vide en tête, un fragment par seconde) ;
#   mxf : MXF OP1a d'ffmpeg (partitions de corps avec index au fil de l'eau, en-tête clos à la fin).
# Codecs permis, mesurés le 2026-10-11 (lecture par GStreamer 1.26.2 pendant l'écriture, seek
# compris) : x264 → MOV seulement (le MXF n'admet pas l'AAC, et un seek dans un MXF H.264 en GOP
# long fait PLANTER mxfdemux, même sur un fichier clos) ; FFV1 → MXF seulement (avdec_ffv1 ne
# décode rien d'un FFV1 en MOV) ; ProRes et DNxHD/HR → les deux.
GROWING_EXT = {{"mov": ".mov", "mxf": ".mxf", "avid": "_v1.mxf"}}
_FRAG_US = 1_000_000                  # durée d'un fragment MOV : la latence de lecture en différé

# MXF par bmx (BBC, image média ≥ 0.23) : ffmpeg ENCODE la vidéo seule, le script écrit l'audio
# en PCM 24 bits, et raw2bmx emballe — une partition indexée par SECONDE (`--part`), là où le MXF
# d'ffmpeg n'en écrit qu'une toutes les 250 unités en débit variable et AUCUNE en DNxHD. Mesuré le
# 2026-10-11 (bmx 1.6, GStreamer 1.26.2) : relu pendant l'écriture et après un seek en DNxHD et
# ProRes, lecture en différé par le player comprise. H.264 GOP long : un MXF bmx CLOS supporte les
# seeks (36 de suite), mais un seek près du direct d'un MXF H.264 EN COURS fait planter mxfdemux
# (SIGSEGV du player, relancé par l'agent) — le H.264 reste donc en MOV pour un fichier lisible en
# cours, même avec bmx.
# `--index-follows` est INDISPENSABLE en DNxHD (débit constant) : sans lui, rien ne se relit avant
# la fermeture. bmx ne prend ni le DNxHR (son analyseur VC-3 le refuse) ni le FFV1 : ces deux-là
# restent sur le MXF d'ffmpeg. Sans raw2bmx dans l'image, repli sur ffmpeg, dit au journal et dans
# /status (`mxf_writer`).
_RAW2BMX = "/usr/local/bin/raw2bmx"
_BMX_PRORES = {{"0": "--rdd36_422_proxy", "1": "--rdd36_422_lt", "2": "--rdd36_422", "3": "--rdd36_422_hq",
               "4": "--rdd36_4444"}}


def _bmx_video_opt(profile_name):
    """Option d'entrée raw2bmx du codec du profil, ou None si bmx ne sait pas l'emballer."""
    p = PROFILES.get(profile_name) or {{}}
    codec, extra = p.get("codec"), list(p.get("extra_args") or [])
    if codec == "libx264":
        return "--avc"
    if codec == "dnxhd":
        return None if "dnxhr_hqx" in extra else "--vc3"
    if codec == "prores" and "-profile:v" in extra:
        return _BMX_PRORES.get(str(extra[extra.index("-profile:v") + 1]))
    return None


# AVID : OP-Atom « growing file » d'Avid (`raw2bmx -t avid --avid-gf`) — UN fichier par piste
# (<clip>_v1.mxf, <clip>_a1.mxf… une piste audio MONO par canal), rangés là où Media Composer les
# indexe de lui-même : <racine média>/Avid MediaFiles/MXF/<recorder>.1/ (la racine média doit être
# montée comme un volume sur le poste de montage). Media Composer affiche « Capture in Progress »
# pendant l'écriture. DNxHD SQ/HQ SEULEMENT, mesuré le 2026-10-11 avec bmx 1.6 : ProRes refusé en
# OP-Atom Avid, DNxHR refusé par l'analyseur VC-3, H.264 accepté mais « work-in-progress » chez bmx
# et hors des codecs d'Edit While Ingest d'Avid. Pas de repli ffmpeg : sans raw2bmx, refusé.
# Le player ne suit PAS ce format en cours d'écriture (GStreamer ne reconnaît pas l'en-tête
# « growing » d'Avid) ; la vidéo se relit une fois le clip clos.
_AVID_REL = os.path.join("Avid MediaFiles", "MXF")


def _avid_dir():
    return os.path.join(_AVID_REL, "%s.1" % (HOSTNAME or "recorder"))


def _mxf_writer(profile_name):
    """« bmx » ou « ffmpeg » : qui écrit le MXF lisible en cours pour ce profil."""
    return "bmx" if (_bmx_video_opt(profile_name) and os.access(_RAW2BMX, os.X_OK)) else "ffmpeg"


def _growing_allowed(profile_name):
    codec = (PROFILES.get(profile_name) or {{}}).get("codec")
    if codec == "libx264":
        # Pas de MXF : seek d'un MXF H.264 en cours → plantage de mxfdemux (cf. plus haut), quel que
        # soit l'emballeur ; et le MXF d'ffmpeg n'admet pas l'AAC.
        return ("mov",)
    if codec == "ffv1":
        return ("mxf",)
    if codec == "dnxhd" and _mxf_writer(profile_name) == "bmx":
        return ("mov", "mxf", "avid")
    return ("mov", "mxf")


def _f32_to_s24(b):
    """Audio float32 entrelacé → PCM 24 bits petit-boutiste (ce que lit raw2bmx `-q 24`)."""
    a = np.frombuffer(b, dtype=np.float32)
    i = np.clip(np.rint(a * 8388607.0), -8388608, 8388607).astype("<i4")
    return i.view(np.uint8).reshape(-1, 4)[:, :3].tobytes()


def _norm_growing(v):
    v = str(v or "").strip().lower()
    return v if v in GROWING_EXT else ""


def _norm_folder(v):
    """Sous-dossier de MEDIA_ROOT où poser les enregistrements : segments propres, sans `..`,
    sans séparateur de tête (la sortie de MEDIA_ROOT est refusée ici ET par _make_filename)."""
    parts = [x for x in str(v or "").replace("\\", "/").split("/") if x not in ("", ".", "..")]
    return "/".join(parts)


# EMPLACEMENT GÉRÉ PAR LE SYSTÈME (décision du 2026-10-29) : en local, l'exploitant n'a pas de notion
# de dossier — ses clips sont dans la base des médias et se rangent dans des BINS. Le recorder écrit
# dans un sous-dossier à son nom (sa boucle n'y nettoie que ses fichiers ; le disque reste lisible
# en intervention). Le dossier ne reviendra que pour une destination distante ou externe.
REC_DIR = _norm_folder(HOSTNAME) or "recorder"


def _effective_tpl(tpl, growing=""):
    """Modèle de nom réellement passé à la session : dossier du recorder + nom du prochain
    enregistrement, APLATI (un « / » du nom n'ouvre plus de sous-dossier). En Avid, pas de dossier :
    l'arborescence est imposée par Media Composer (cf. _make_filename), et le préfixe aplati
    finirait dans le nom du clip."""
    name = _norm_folder(tpl).replace("/", "_") or "rec"
    return name if growing == "avid" else REC_DIR + "/" + name


def _norm_bin(v):
    """Bin de la base des médias où ranger les clips : identifiant entier > 0, ou None (aucun)."""
    try:
        b = int(v)
    except (TypeError, ValueError):
        return None
    return b if b > 0 else None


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
    "loop_minutes":     float(CONFIG.get("loop_minutes") or 0),   # 0 = pas de boucle
    "growing":          _norm_growing(CONFIG.get("growing")),       # "" | mov | mxf | avid
    "audio_layout":     _norm_layout(CONFIG.get("audio_layout")),   # multi | stereo | mono
    "audio_channels":   _norm_channels(CONFIG.get("audio_channels") or A_CHANNELS),
    "anc_shm":          (CONFIG.get("anc_shm") or "").strip(),
    "bin":              _norm_bin(CONFIG.get("bin")),               # bin de la base des médias (None = aucun)
    "preset":           str(CONFIG.get("preset") or ""),            # préréglage appliqué en dernier (nom)
    "fmt":              None,   # format injecté via POST /input{{format:...}} par l'orchestrateur
}}
rec = {{"proc": None}}

# ─── Réglages d'enregistrement : application commune (/start, /config) + persistance ──────────
# Un « préréglage » est exactement cet ensemble de clés (SETTING_KEYS, hors `name_template` qui est
# le NOM du prochain enregistrement, propre à chaque recorder, et hors `preset`, simple étiquette).
SETTING_KEYS = ("profile", "segment_duration", "loop_minutes", "growing", "audio_layout",
                "audio_channels", "tc_source")


def _apply_settings(body):
    """Applique à `state` les réglages présents dans `body` (les absents ne bougent pas), normalisés.
    Appelée sous state_lock. Retourne la liste des clés effectivement CHANGÉES."""
    before = dict(state)
    if body.get("profile") in PROFILES:
        state["profile"] = body["profile"]
    if body.get("segment_duration") is not None:
        state["segment_duration"] = max(0, int(body["segment_duration"]))
    if body.get("loop_minutes") is not None:
        state["loop_minutes"] = max(0.0, float(body["loop_minutes"]))
    if body.get("growing") is not None:
        state["growing"] = _norm_growing(body["growing"])
    if body.get("audio_layout") is not None:
        state["audio_layout"] = _norm_layout(body["audio_layout"])
    if body.get("audio_channels") is not None:
        state["audio_channels"] = _norm_channels(body["audio_channels"])
    if body.get("name_template"):
        state["name_template"] = str(body["name_template"])
    if body.get("tc_source") in ("zero", "anc", "ptp"):
        state["tc_source"] = body["tc_source"]
    # Le BIN est propre à chaque recorder (comme son nom), pas au préréglage : un préréglage
    # s'exporte d'un serveur à l'autre et s'applique à des recorders de projets différents.
    # `"bin": null` / 0 = aucun. Un ancien `folder` (macro, préréglage) est ignoré.
    if "bin" in body:
        state["bin"] = _norm_bin(body.get("bin"))
    if body.get("preset") is not None:
        state["preset"] = str(body["preset"])[:60]
    return [k for k in SETTING_KEYS + ("name_template", "preset", "bin") if state.get(k) != before.get(k)]


def _settings_path():
    # /var/lib/bobi = volume d'état persistant (manifeste state_volume) : le rootfs est recréé à
    # chaque déploiement. Absent (conteneur plus ancien) → pas de persistance locale, la
    # configuration déployée (deploy_config) reste la référence.
    d = "/var/lib/bobi"
    try:
        if os.path.isdir(d) and os.access(d, os.W_OK):
            return os.path.join(d, "recorder_settings.json")
    except Exception:
        pass
    return None


def _save_settings():
    p = _settings_path()
    if not p:
        return
    try:
        with state_lock:
            doc = {{k: state.get(k) for k in SETTING_KEYS + ("name_template", "preset")}}
        tmp = p + ".tmp"
        with open(tmp, "w") as f:
            json.dump(doc, f)
        os.replace(tmp, p)
    except Exception as e:
        log("réglages non persistés : %s" % e, "warning")


def _load_settings():
    p = _settings_path()
    if not p or not os.path.isfile(p):
        return
    try:
        with open(p) as f:
            doc = json.load(f)
        with state_lock:
            _apply_settings(doc if isinstance(doc, dict) else {{}})
        log("réglages rechargés depuis %s" % p, "info")
    except Exception as e:
        log("réglages illisibles (%s) : défauts du déploiement" % e, "warning")

metrics_lock = threading.Lock()
metrics = {{"recording": False, "plugin_version": PLUGIN_VERSION, "fps": 0.0,
            "record_error": "",     # dernier arrêt ANORMAL d'ffmpeg (vide = aucun)
            "ffmpeg_log": []}}      # dernières lignes d'erreur d'ffmpeg

# ── Journal d'ffmpeg : il tournait en `stderr=DEVNULL`. Un ffmpeg qui refusait un profil (DNxHD
# hors 1080, résolution non supportée…) ou mourait en cours de route ne laissait AUCUNE trace, et
# l'état restait « enregistre » sur un fichier vide. Ses erreurs sont désormais lues, journalisées
# et publiées ; sa mort arrête la session et se lit dans `record_error` (cf. _writer).
_FF_TAIL = 30

def _drain_ffmpeg_stderr(proc, tag="ffmpeg"):
    try:
        for raw in iter(proc.stderr.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            if tag != "ffmpeg":                  # raw2bmx : ses lignes, préfixées, dans le même journal
                line = "%s : %s" % (tag, line)
                log(line, "warning")
            else:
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


_MEDIA_EXTS = (".mp4", ".mkv", ".mov", ".mxf")


def _free_bytes():
    """Espace libre du volume média (None si illisible) — affiché pour ne pas découvrir un disque
    plein au milieu d'un enregistrement."""
    try:
        return shutil.disk_usage(MEDIA_ROOT).free
    except Exception:
        return None


def _make_filename(tpl, counter, profile_name, growing=""):
    now = datetime.datetime.now()
    name = (tpl
        .replace("%date%",  now.strftime("%Y%m%d"))
        .replace("%heure%", now.strftime("%H%M%S"))
        .replace("%n%",     "%03d" % counter))
    # Sous-dossiers permis (« projet/rec_%date% »), sortie de la racine média interdite : `..`,
    # `.` et les séparateurs de tête sont retirés. Le modèle vient de l'API (/start), donc d'un
    # appelant — il ne doit pas pouvoir écrire ailleurs que sous MEDIA_ROOT.
    name = "/".join(x for x in name.replace("\\", "/").split("/") if x not in ("", ".", "..")) or "rec"
    if growing:
        # Le conteneur est imposé par le format lisible en cours d'écriture : une extension du
        # modèle qui le contredirait est remplacée.
        if name.lower().endswith(_MEDIA_EXTS):
            name = name[:name.rfind(".")]
        if growing == "avid":
            # Media Composer n'indexe que les fichiers posés DIRECTEMENT dans un dossier de
            # « Avid MediaFiles/MXF » : les sous-dossiers du modèle sont aplatis dans le nom.
            name = os.path.join(_avid_dir(), name.replace("/", "_"))
        return name + GROWING_EXT[growing]
    if not name.lower().endswith(_MEDIA_EXTS):
        p = PROFILES.get(profile_name) or {{}}
        name += p.get("ext") or ".mp4"
    return name


# Identité de chaque fichier pour la BASE DES MÉDIAS (orchestrateur) : tirée à la première écriture
# du sidecar, gardée pour toutes ses réécritures (une par seconde pendant l'enregistrement). C'est
# le recorder qui l'écrit, avec `origin="recorder"` : la base importe alors le clip d'elle-même ;
# une identité qu'elle y tamponnerait serait effacée à la réécriture suivante.
_media_ids = {{}}


def _media_id(out):
    mid = _media_ids.get(out)
    if mid is None:
        import uuid as _uuid
        mid = _media_ids[out] = str(_uuid.uuid4())
    return mid


def _write_sidecar(out, prof, started, start_tc, tc_src, lyt, dur, status="closed", growing="", audio="",
                   loop_s=0, bin_id=None):
    """Écrit un sidecar <fichier>.xml portant les métadonnées du média. `dur` = durée du FICHIER
    (trames écrites / cadence), pas le temps écoulé : un arrêt qui se finalise lentement ne
    l'allonge pas.

    `status` : « recording » tant qu'un fichier lisible en cours d'écriture grossit (sidecar
    réécrit chaque seconde avec la durée atteinte), « closed » une fois finalisé. C'est ce que lit
    le player pour savoir qu'un fichier se suit en différé, et quand il est fini. Écriture
    ATOMIQUE (fichier temporaire + rename) : un lecteur ne voit jamais un sidecar à moitié écrit."""
    try:
        import xml.sax.saxutils as _sx
        esc = _sx.escape
        p = PROFILES.get(prof) or {{}}
        created = datetime.datetime.fromtimestamp(float(started or time.time())).isoformat(timespec="seconds")
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<media id="%s" origin="recorder"%s>\n'
            '  <file>%s</file>\n'
            '  <container>%s</container>\n'
            '  <created_at>%s</created_at>\n'
            '  <duration>%.3f</duration>\n'
            '  <status>%s</status>\n'
            '  <growing>%s</growing>\n'
            '  <profile>%s</profile>\n'
            '  <format width="%d" height="%d" fps="%d" rate="%d/%d" scan="%s" chroma="%s" bit_depth="%d" codec="%s"/>\n'
            '  <timecode source="%s" present="true" start="%s"/>\n'
            '%s%s'
            '</media>\n'
            % (_media_id(out), (' bin="%d"' % bin_id) if bin_id else "", esc(os.path.basename(out)), esc(HOSTNAME), esc(created), dur, esc(status), esc(growing),
               esc(str(prof)),
               lyt["width"], lyt["frame_height"], lyt["frame_fps"], lyt["frame_rate"][0], lyt["frame_rate"][1],
               ("interlaced_" + lyt["field_order"]) if lyt["interlaced"] else "progressive",
               esc(lyt["chroma"]), lyt["bit_depth"],
               esc(str(p.get("codec") or "")),
               esc(str(tc_src or "zero")), esc(str(start_tc or "")), audio,
               ('  <loop window="%d" recorder="%s"/>\n' % (loop_s, esc(HOSTNAME))) if loop_s else ""))
        tmp = out + ".xml.tmp"
        with open(tmp, "w", encoding="utf-8") as xf:
            xf.write(xml)
        os.replace(tmp, out + ".xml")
    except Exception as e:
        log("sidecar error: %s" % e, "warning")


# Arrêt PROPRE d'ffmpeg : fin de flux sur chaque entrée (stdin et fifos fermés par leurs
# écrivains, cf. _PipeWriter), puis attente de la finalisation —
# vidage de l'encodeur et écriture de l'index du conteneur. Le SIGINT seul ne suffisait pas : le
# fil de lecture d'ffmpeg restait bloqué sur le tube vidéo jamais fermé, ffmpeg l'attendait, et
# il était tué au bout de 5 s AVANT d'écrire l'index — tout MP4/MOV arrêté par /stop était
# illisible (« moov atom not found », mesuré au banc le 2026-10-11).
_FFMPEG_FINISH_S = 30


def _finish_ffmpeg(p):
    try:
        p.stdin.close()
    except Exception:
        pass
    try:
        p.wait(timeout=_FFMPEG_FINISH_S)
        return
    except Exception:
        pass
    log("ffmpeg ne s'est pas terminé en %d s après la fin de flux : SIGINT" % _FFMPEG_FINISH_S, "warning")
    try:
        p.send_signal(signal.SIGINT)
        p.wait(timeout=10)
        return
    except Exception:
        pass
    log("ffmpeg tué : le fichier en cours est probablement illisible", "error")
    try: p.kill()
    except Exception: pass


def _build_ffmpeg_cmd(out, profile_name, lyt, fifos, start_tc=None, growing="", video_only=False, tracks=None):
    """`video_only` : chemin bmx — ffmpeg n'encode que la vidéo, en flux BRUT vers le tube `out`
    (pas de conteneur, pas d'audio) ; raw2bmx emballe."""
    p = PROFILES.get(profile_name) or PROFILES["proxy"]
    il = lyt.get("interlaced")
    in_h = lyt["frame_height"] if il else lyt["height"]
    # Entrées BRUTES décrites entièrement → rien à sonder. Sans `-probesize/-analyzeduration`,
    # ffmpeg lisait ~3 s de CHAQUE tube audio avant d'ouvrir le suivant (5 Mo à 1,5 Mo/s) : avec
    # deux pistes, 6,5 s perdues au début de chaque fichier (mesuré au banc le 2026-10-11).
    nop = ["-probesize", "32", "-analyzeduration", "0"]
    # File d'entrée AUDIO large : le muxer n'écrit rien tant que l'encodeur vidéo n'a pas sorti sa
    # première image, et x264 en retient plusieurs dizaines (anticipation, fils). À 25 i/s ce délai
    # couvre deux fois plus de temps qu'à 50 : les 64 paquets par défaut (~1,4 s d'audio) se
    # remplissaient avant, ffmpeg cessait de lire l'audio, notre écrivain bloquait sur ce tube et
    # cessait de nourrir la vidéo — interblocage (1080i25 en proxy, mesuré le 2026-10-11).
    # Un paquet vidéo pèse une trame (4 à 16 Mo) : sa file reste courte.
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-f", "rawvideo", "-pix_fmt", lyt["pix_fmt"],
           "-s", "%dx%d" % (lyt["width"], in_h),
           "-r", "%d/%d" % (lyt["frame_rate"][0], lyt["frame_rate"][1])] + nop + [
           "-thread_queue_size", "16", "-i", "pipe:0"]
    for fifo in ([] if video_only else fifos):
        cmd += ["-f", "f32le", "-ar", str(A_SAMPLE_RATE), "-ac", str(A_CHANNELS)] + nop + [
                "-thread_queue_size", "4096", "-i", fifo]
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
    if video_only:
        if p["codec"] == "libx264":
            cmd += ["-g", str(max(1, lyt["frame_fps"]))]      # GOP d'une seconde = une partition
        return cmd + ["-map", "0:v", "-f", "h264" if p["codec"] == "libx264" else "rawvideo", out]
    if growing == "mov" and p["codec"] == "libx264":
        # GOP d'une seconde, un fragment par GOP : chaque fragment commence par une image clé,
        # donc un seek en cours d'écriture tombe sur une image décodable.
        cmd += ["-g", str(max(1, lyt["frame_fps"]))]
    cmd += ["-map", "0:v"]
    if tracks is None:
        tracks = _audio_tracks("multi", A_CHANNELS)
    if all(len(c) == A_CHANNELS for _i, c in tracks):
        for i, _c in tracks:                       # entrée entière : pas de filtre
            cmd += ["-map", "%d:a" % (i + 1)]
    elif tracks:
        # Une branche `pan` par piste ; une entrée qui sert plusieurs pistes passe par asplit (une
        # étiquette de filtre ne se consomme qu'une fois).
        per_in = collections.Counter(i for i, _c in tracks)
        used = collections.Counter()
        graph = []
        for i, n in sorted(per_in.items()):
            if n > 1:
                graph.append("[%d:a]asplit=%d%s" % (i + 1, n, "".join("[s%d_%d]" % (i, k) for k in range(n))))
        for t, (i, chs) in enumerate(tracks):
            src = ("[s%d_%d]" % (i, used[i])) if per_in[i] > 1 else ("[%d:a]" % (i + 1))
            used[i] += 1
            # Agencements STANDARD : avec « 3c », l'AAC sortait l'audio 20,7 ms en retard (amorce non
            # compensée, mesuré le 2026-10-11) ; ceux-ci sont ceux que connaissent AAC et les lecteurs.
            lay = {{1: "mono", 2: "stereo", 3: "3.0", 4: "4.0", 5: "5.0", 6: "5.1", 7: "6.1",
                   8: "7.1"}}.get(len(chs), "%dc" % len(chs))
            graph.append("%span=%s|%s[a%d]" % (src, lay, "|".join("c%d=c%d" % (o, c) for o, c in enumerate(chs)), t))
        cmd += ["-filter_complex", ";".join(graph)]
        for t in range(len(tracks)):
            cmd += ["-map", "[a%d]" % t]
    if tracks:
        cmd += ["-c:a", p["audio_codec"]]
        if p["audio_bitrate"]:
            cmd += ["-b:a", p["audio_bitrate"]]
    if start_tc:
        cmd += ["-timecode", start_tc]
    if growing == "mov":
        flags = "+empty_moov+default_base_moof"
        if p["codec"] == "libx264":
            # `delay_moov` et non `empty_moov` : l'en-tête attend le premier fragment, et porte
            # alors les listes d'édition qui compensent le retard des images B et l'amorce AAC.
            # Avec un en-tête vide, ces deux retards restaient dans le fichier : bip 18 ms AVANT
            # le flash en proxy (mesuré au banc le 2026-10-11 ; 0,0 ms en MP4 classique).
            cmd += ["-movflags", "+delay_moov+default_base_moof+frag_keyframe"]
        else:
            # Codec intra : chaque image est une image clé — fragmenter « à l'image clé » ferait
            # un fragment par trame. On fragmente à la durée.
            cmd += ["-movflags", flags, "-frag_duration", str(_FRAG_US)]
        cmd += ["-f", "mov"]
    elif growing == "mxf":
        cmd += ["-f", "mxf"]
    cmd.append(out)
    return cmd


def _build_raw2bmx_cmd(out, profile_name, lyt, vfifo, afifos, start_tc, clip, avid=False, tracks=None):
    """`out` : le fichier (OP1a) ou, en Avid, le PRÉFIXE des fichiers OP-Atom."""
    num, den = lyt["frame_rate"]
    if avid:
        cmd = [_RAW2BMX, "--log-level", "2", "-t", "avid", "--avid-gf", "--tape", HOSTNAME or "recorder"]
    else:
        cmd = [_RAW2BMX, "--log-level", "2", "-t", "op1a", "--index-follows",
               "--part", str(max(1, lyt["frame_fps"]))]       # une partition indexée par seconde
    cmd += ["-f", "%d/%d" % (num, den), "--clip", clip, "-o", out]
    if start_tc:
        cmd += ["-y", start_tc]
    if afifos and tracks:
        # Option GÉNÉRALE : avant les entrées (après, raw2bmx la refuse et ne démarre pas).
        # Canaux numérotés à la suite sur toutes les entrées ; un canal non cité est écarté
        # (vérifié avec bmx 1.6).
        cmd += ["--track-map", ";".join(",".join(str(i * A_CHANNELS + c) for c in chs) for i, chs in tracks)]
    cmd += [_bmx_video_opt(profile_name), vfifo]
    for f in afifos:
        cmd += ["-q", "24", "--audio-chan", str(A_CHANNELS), "--pcm", f]
    return cmd


# ─── CAPTURE PAR INDEX ────────────────────────────────────────────────────────
# Une UNITÉ = UNE trame du fichier (index de trame k ; en entrelacé, les grains-champs 2k et 2k+1)
# + l'audio de CHAQUE piste pour exactement la même tranche de temps TAI : les échantillons
# [S(k), S(k+1)) avec S(k) = instant de la trame k × 48 kHz. Les bornes se recouvrent d'une trame à
# la suivante : rien n'est compté deux fois ni sauté, et la vidéo et l'audio d'un fichier sont
# CALÉS PAR CONSTRUCTION — même si une source manque, même si l'encodeur décroche.
#
# Jusqu'en 0.17.0 la vidéo était cadencée à l'horloge murale (une trame neuve OU un délai écoulé :
# des doublons), l'audio partait de la tête de son propre flux, et chacun bouchait les trous à sa
# façon. Mesuré au banc le 2026-10-11 sur 20 s : 673 trames au lieu de 1000, audio de 13,2 s, et le
# bip 236 à 277 ms AVANT le flash — 68 ms d'écart entre deux pistes portant la MÊME source.
#
# Ce qui manque est REMPLACÉ, jamais sauté : trame absente → la précédente (compteur
# `video_repeated`) ; audio absent → silence (`audio_silence_ms`). Un encodeur trop lent fait
# déborder la file (bornée en octets) : on jette alors des unités ENTIÈRES (`dropped_frames`) — le
# fichier raccourcit, mais l'image et le son restent calés.
#
# Pas de suivi par tranches (exception à la règle des plugins, assumée) : le fichier s'écrit par
# trame entière et rien n'est en aval ; lire les bandes au fil de l'eau ne gagnerait rien.
_UNIT_QUEUE_BYTES = 512 << 20
_PIPE_QUEUE = 8                       # unités d'avance par tube vers ffmpeg
# Tubes AUDIO bien plus profonds (~10 s ; 30 à 60 Ko par trame) : l'ordonnanceur d'ffmpeg 7 cesse
# de lire une entrée trop en avance sur les autres. Tant que x264 n'a pas sorti ses premières
# images (des dizaines de trames d'anticipation), c'est l'audio qui est en avance : ffmpeg ne le lit
# plus, et un tube audio court bloquait l'écrivain AVANT qu'il ne serve la vidéo qu'ffmpeg
# attendait — interblocage en x264 à 25 i/s (1080i25 proxy/mezzanine, mesuré le 2026-10-11 ; les
# codecs intra n'ont pas ce délai). La vidéo ne doit jamais attendre l'audio.
_AUDIO_PIPE_QUEUE = 512
_WAIT_FRAMES = 4                      # attente d'une source en retard avant de remplacer (trames)
# A capture thread woken up AFTER the deadline still reads the grain if the ring holds it: the real
# margin is the ring (`mxl_history_ms`, 200 ms by default), not `_WAIT_FRAMES`. Until 0.27.4 a late
# thread repeated the previous image while the right one was still there (2026-11-07). One short,
# bounded try per late grain: present → read, overwritten or never written → replaced.
_LATE_TRY_NS = 1_000_000
_STALL_S = 10                         # ffmpeg qui n'accepte plus rien : déclaré en échec

def _frame_sample(k, lyt):
    """Premier échantillon audio (48 kHz, index TAI) de la trame k."""
    num, den = lyt["frame_rate"]
    return (k * den * A_SAMPLE_RATE) // num


def _frame_time_ns(k, lyt):
    num, den = lyt["frame_rate"]
    return (k * den * 1_000_000_000) // num


class _PipeWriter:
    """Un tube vers ffmpeg, servi par SON fil : un fifo qu'ffmpeg n'a pas encore ouvert bloque
    son seul écrivain, jamais les autres (l'ancien schéma attendait l'ouverture en série)."""

    def __init__(self, opener, label, depth=_PIPE_QUEUE):
        self.q = queue.Queue(maxsize=depth)
        self.opener = opener; self.label = label; self.broken = False
        self.t = threading.Thread(target=self._run, daemon=True, name="pipe-" + label)
        self.t.start()

    def _run(self):
        f = None
        try:
            f = self.opener()
            while True:
                b = self.q.get()
                if b is None:
                    break
                f.write(b)
        except (BrokenPipeError, ValueError, OSError) as e:
            log("tube %s fermé côté ffmpeg : %s" % (self.label, e), "warning")
            self.broken = True
            while self.q.get() is not None:   # vider jusqu'à la fin pour ne bloquer personne
                pass
        finally:
            try:
                if f: f.close()
            except Exception:
                pass


# CODE DU MÉDIA dans le nom de fichier (règle du 2026-10-12, docs/chantiers/MEDIAS_REGISTRE.md) :
# tout fichier créé par le système sur le volume d'un NŒUD s'appelle `<base>__<code>.<ext>`, code =
# les 6 premiers caractères hexadécimaux de l'identité du média (8 si un AUTRE média occupe déjà ce
# nom dans le dossier). Avid OP-Atom : le code va sur la base du clip, avant `_v1`/`_aN`. L'identité
# est tirée AVANT le nom (elle est dans le nom). Pas de code sur un STOCKAGE RÉSEAU (montage pendant
# l'enregistrement : le monteur ne doit pas le voir). MÊME règle que app/media_naming.py, vérifiée
# par tests/verif_code_media_nom.py — changer les deux ensemble.
# Après le code : piste Avid / `_proxy` (gardés), ou la clé d'une VERSION du média (retirée avec le
# code — `clip__a1b2c3_h264.mp4` → `clip.mp4`, règle du 2026-10-16).
_CODE_RE = re.compile(r"^(.+?)__([0-9a-f]{{8}}|[0-9a-f]{{6}})(?:(_[va]\d{{1,3}}|_proxy)|_[a-z][a-z0-9]{{0,15}})?(\.[^./]{{1,8}})?$")
_SIDECAR_ID_RE = re.compile(r'<media\b[^>]*?\bid="([^"]+)"')
# Systèmes de fichiers RÉSEAU (vus dans /proc/mounts du conteneur : un partage monté sur l'hôte puis
# passé au conteneur garde son type).
_NETWORK_FS = ("nfs", "nfs4", "cifs", "smb3", "smbfs", "fuse.sshfs", "ceph", "glusterfs", "fuse.glusterfs",
               "9p", "afs", "lustre", "beegfs", "fuse.s3fs", "fuse.rclone")
_MOUNTS = "/proc/mounts"


def _strip_code(name):
    m = _CODE_RE.match(name)
    return (m.group(1) + (m.group(3) or "") + (m.group(4) or "")) if m else name


def _coded(rel, mid, n=6, avid=False):
    d, b = os.path.split(rel)
    b = _strip_code(b)
    stem, ext = os.path.splitext(b)
    tail = ""
    if avid and b.endswith(GROWING_EXT["avid"]):
        stem, tail, ext = b[:-len(GROWING_EXT["avid"])], "_v1", ".mxf"
    out = "%s__%s%s%s" % (stem, mid.replace("-", "").lower()[:n], tail, ext)
    return os.path.join(d, out) if d else out


def _owner(rel):
    """Identité du média qui porte déjà ce nom (sidecar), "" si inconnue, None si le nom est libre."""
    full = os.path.join(MEDIA_ROOT, rel)
    if not os.path.exists(full):
        return None
    try:
        with open(full + ".xml", "r", encoding="utf-8", errors="replace") as f:
            m = _SIDECAR_ID_RE.search(f.read(65536))
        return m.group(1) if m else ""
    except OSError:
        return ""


def _network_fs(path):
    """True si `path` (ou son plus proche parent existant) est sur un système de fichiers réseau."""
    p = os.path.realpath(path)
    while p and not os.path.exists(p):
        p = os.path.dirname(p)
    best, fs = "", ""
    try:
        with open(_MOUNTS, "r") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mp = parts[1].replace("\\040", " ")
                if (p == mp or p.startswith(mp.rstrip("/") + "/")) and len(mp) >= len(best):
                    best, fs = mp, parts[2]
    except OSError:
        return False
    return fs in _NETWORK_FS


def _coded_free(name, mid, avid=False):
    """Nom codé libre pour le média `mid` (6, puis 8 caractères si un autre média l'occupe)."""
    for n in (6, 8):
        cand = _coded(name, mid, n, avid)
        if _owner(cand) is None:
            return cand
    return _unique_name(_coded(name, mid, 8, avid))


def _unique_name(name):
    """Nom libre sous MEDIA_ROOT : un modèle sans `%n%` ni `%heure%` donnait le MÊME nom à chaque
    segment, et `ffmpeg -y` écrasait le précédent sans un mot. Suffixe _2, _3… si besoin."""
    base, ext = os.path.splitext(name)
    if name.endswith(GROWING_EXT["avid"]):
        # Avid : le suffixe de piste reste en fin de nom (<clip>_2_v1.mxf, pas <clip>_v1_2.mxf).
        base, ext = name[:-len(GROWING_EXT["avid"])], GROWING_EXT["avid"]
    cand, i = name, 1
    while os.path.exists(os.path.join(MEDIA_ROOT, cand)):
        i += 1
        cand = "%s_%d%s" % (base, i, ext)
    return cand


class _Segment:
    """Un fichier : un ffmpeg + ses tubes. Commence à la trame `k_start`."""

    def __init__(self, sess, k_start, counter):
        self.sess = sess; self.k_start = k_start; self.frames = 0
        lyt = sess.lyt
        # Identité du média AVANT le nom de fichier : elle y figure (code), puis dans le sidecar.
        import uuid as _uuid
        self.media_id = str(_uuid.uuid4())
        name0 = _make_filename(sess.tpl, counter, sess.profile, sess.growing)
        self.coded = not _network_fs(os.path.join(MEDIA_ROOT, name0))
        self.name = (_coded_free(name0, self.media_id, avid=sess.growing == "avid") if self.coded
                     else _unique_name(name0))
        self.path = os.path.join(MEDIA_ROOT, self.name)
        _media_ids[self.path] = self.media_id
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
        except OSError as e:
            log("dossier de %s : %s" % (self.name, e), "warning")
        self.tc = _tc_frames_to_str(sess.tc_at(k_start), lyt["frame_fps"])
        self.fifos = _fifo_paths(counter)
        for fifo in self.fifos:
            try:
                if os.path.exists(fifo):
                    os.remove(fifo)
                os.mkfifo(fifo)
            except Exception as e:
                log("fifo %s : %s" % (fifo, e), "warning")
        # MXF lisible en cours : bmx quand il sait emballer ce codec (cf. _mxf_writer).
        self.wrap = None
        self.avid = sess.growing == "avid"
        self.tracks = _audio_tracks("mono" if self.avid else sess.audio_layout, sess.audio_channels)
        self.bmx = self.avid or (sess.growing == "mxf" and _mxf_writer(sess.profile) == "bmx")
        if self.bmx:
            self.vfifo = "/tmp/recorder_video_%d.raw" % counter
            try:
                if os.path.exists(self.vfifo):
                    os.remove(self.vfifo)
                os.mkfifo(self.vfifo)
            except Exception as e:
                log("fifo %s : %s" % (self.vfifo, e), "warning")
            out = self.path[:-len(GROWING_EXT["avid"])] if self.avid else self.path
            self.wrap = subprocess.Popen(
                _build_raw2bmx_cmd(out, sess.profile, lyt, self.vfifo, self.fifos, self.tc,
                                   # Nom du CLIP (vu dans le logiciel de montage) : sans le code.
                                   _strip_code(os.path.basename(out) if self.avid
                                               else os.path.splitext(os.path.basename(self.name))[0]),
                                   avid=self.avid, tracks=self.tracks),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            threading.Thread(target=_drain_ffmpeg_stderr, args=(self.wrap, "raw2bmx"), daemon=True).start()
            self.proc = subprocess.Popen(_build_ffmpeg_cmd(self.vfifo, sess.profile, lyt, [], video_only=True),
                                         stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        else:
            if sess.growing == "mxf" and _bmx_video_opt(sess.profile):
                log("raw2bmx absent de l'image (bobi-media < 0.23) : MXF écrit par ffmpeg (index moins fréquent)", "warning")
            self.proc = subprocess.Popen(_build_ffmpeg_cmd(self.path, sess.profile, lyt, self.fifos, start_tc=self.tc,
                                                           growing=sess.growing, tracks=self.tracks),
                                         stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        threading.Thread(target=_drain_ffmpeg_stderr, args=(self.proc,), daemon=True).start()
        self.pipes = [_PipeWriter(lambda: self.proc.stdin, "vidéo")]
        for i, fifo in enumerate(self.fifos):
            self.pipes.append(_PipeWriter(lambda f=fifo: self._open_fifo(f), "audio %d" % (i + 1),
                                          depth=_AUDIO_PIPE_QUEUE))
        self.started = time.time()
        self.sidecar_at = 0
        if sess.growing:
            self._sidecar("recording")
        log("enregistrement [%s%s] %dx%d@%s%s %s TC %s → %s" % (
            sess.profile, (" lisible en cours, %s%s" % (sess.growing, " par bmx" if self.bmx and not self.avid else ""))
            if sess.growing else "", lyt["width"], lyt["frame_height"], "%d/%d" % lyt["frame_rate"],
            "i" if lyt["interlaced"] else "p", lyt["chroma"], self.tc, self.path), "info")

    def _sidecar(self, status):
        aud = ""
        if self.tracks:
            aud = '  <audio layout="%s" channels="%d" tracks="%s"/>\n' % (
                "mono" if self.avid else self.sess.audio_layout, self.sess.audio_channels,
                " ".join("+".join("%d.%d" % (i + 1, c + 1) for c in chs) for i, chs in self.tracks))
        _write_sidecar(self.path, self.sess.profile, self.started, self.tc, self.sess.tc_source,
                       self.sess.lyt, self.frames / self.sess.lyt["frame_fps_f"], status=status,
                       growing=self.sess.growing, audio=aud, loop_s=self.sess.loop_s, bin_id=self.sess.bin)

    def _open_fifo(self, path):
        """Ouvre un fifo en écriture dès qu'ffmpeg l'a ouvert en lecture — et ABANDONNE s'il meurt
        avant. Un `open()` bloquant attendait pour toujours un ffmpeg mort au démarrage (profil
        refusé) : la file du tube se remplissait, l'écrivain se bloquait, `/stop` ne répondait
        plus, et l'état restait « enregistre » (mesuré au banc le 2026-10-11)."""
        while True:
            try:
                fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
                os.set_blocking(fd, True)
                return os.fdopen(fd, "wb")
            except OSError as e:
                if e.errno != 6:              # ENXIO : pas encore de lecteur
                    raise
            if self.dead():
                raise BrokenPipeError("ffmpeg terminé avant d'ouvrir %s" % path)
            time.sleep(0.01)

    def write(self, unit):
        """False si ffmpeg est mort — ou BLOQUÉ : s'il n'accepte plus rien pendant _STALL_S, il est
        tué, et la session s'arrête sur une erreur au lieu de se figer (un interblocage restait
        sinon invisible : état « enregistre », trames jetées, /stop sans réponse)."""
        _k, vb, abs_ = unit
        if self.bmx:                              # audio direct vers raw2bmx : PCM 24 bits
            abs_ = [_f32_to_s24(b) for b in abs_]
        for pw, b in zip(self.pipes, [vb] + list(abs_)):
            t_wait = time.monotonic()
            while True:
                try:
                    pw.q.put(b, timeout=0.2); break
                except queue.Full:
                    if self.dead():
                        return False
                    if time.monotonic() - t_wait > _STALL_S:
                        log("ffmpeg n'accepte plus rien sur le tube %s depuis %d s : arrêt forcé" % (
                            pw.label, _STALL_S), "error")
                        with metrics_lock:
                            metrics["ffmpeg_log"] = (metrics["ffmpeg_log"] + [
                                "bloqué %d s sur le tube %s" % (_STALL_S, pw.label)])[-_FF_TAIL:]
                        for pr in (self.proc, self.wrap):
                            try:
                                if pr: pr.kill()
                            except Exception: pass
                        return False
        self.frames += 1
        # Fichier lisible en cours : durée atteinte republiée chaque seconde (sidecar).
        if self.sess.growing and self.frames - self.sidecar_at >= self.sess.lyt["frame_fps"]:
            self.sidecar_at = self.frames
            self._sidecar("recording")
        return True

    def files(self):
        """Tous les fichiers du segment, sidecar compris : en Avid, un fichier OP-Atom par piste."""
        if self.avid:
            pre = self.path[:-len(GROWING_EXT["avid"])]
            d = os.path.dirname(pre)
            try:
                out = [os.path.join(d, f) for f in os.listdir(d)
                       if f.startswith(os.path.basename(pre) + "_") and f.endswith(".mxf")]
            except OSError:
                out = [self.path]
        else:
            out = [self.path]
        return out + [self.path + ".xml"]

    def dead(self):
        return self.proc.poll() is not None or (self.wrap is not None and self.wrap.poll() is not None)

    def finish(self):
        """Fin de flux sur chaque tube, attente de la finalisation d'ffmpeg, puis sidecar."""
        for pw in self.pipes:
            pw.q.put(None)
        for pw in self.pipes:
            pw.t.join(timeout=_FFMPEG_FINISH_S)
        _finish_ffmpeg(self.proc)
        rc = self.proc.returncode
        if self.wrap is not None:
            # ffmpeg fini → fin de flux sur le tube vidéo ; les tubes audio sont déjà clos par leurs
            # écrivains. raw2bmx termine alors le fichier (pied, en-tête clos).
            try:
                self.wrap.wait(timeout=_FFMPEG_FINISH_S)
            except Exception:
                log("raw2bmx ne s'est pas terminé en %d s : tué, fichier probablement incomplet" % _FFMPEG_FINISH_S, "error")
                try: self.wrap.kill(); self.wrap.wait(timeout=5)
                except Exception: pass
            if self.wrap.returncode:
                log("raw2bmx code %s" % self.wrap.returncode, "error")
            rc = rc or self.wrap.returncode
            try: os.remove(self.vfifo)
            except OSError: pass
        for fifo in self.fifos:
            try: os.remove(fifo)
            except OSError: pass
        if os.path.isfile(self.path):
            # « closed » même si ffmpeg a échoué : rien ne s'écrira plus dans ce fichier, et un
            # lecteur en différé doit cesser de l'attendre.
            self._sidecar("closed")
        log("fichier clos : %s — %d trames, ffmpeg code %s" % (self.name, self.frames, rc),
            "info" if rc == 0 else "error")
        if rc and not self.sess.err:
            # Z8 bench 2026-11-08: an encoder far behind was killed at the end, leaving a file
            # without an index (unreadable) and an EMPTY record_error. The operator believed the
            # file was good. A file not closed cleanly is an error, said at once.
            self.sess.err = "fichier mal clos (code %s) : %s — probablement illisible" % (rc, self.name)
            with metrics_lock:
                metrics["record_error"] = self.sess.err
        with self.sess.loop_lock:
            self.sess.closed.append({{"path": self.path, "end": time.time(), "frames": self.frames,
                                      "files": self.files()}})
        if self.sess.loop_s:
            _loop_retention(self.sess)
        return rc


class _Session:
    """Un enregistrement : capture (fil 1) → file bornée → écriture/segmentation (fil 2)."""

    def __init__(self, profile, tpl, seg_s, tc_source, loop_s=0, growing="", audio_layout="multi",
                 audio_channels=A_CHANNELS, bin_id=None):
        self.profile = profile; self.tpl = tpl; self.tc_source = tc_source
        self.bin = bin_id                # bin choisi AU DÉPART : écrit dans le sidecar de chaque fichier
        self.growing = growing
        self.audio_layout = _norm_layout(audio_layout); self.audio_channels = _norm_channels(audio_channels)
        # BOUCLE : fenêtre glissante des `loop_s` dernières secondes, faite de segments (un
        # dixième de la fenêtre, entre 10 s et 5 min) dont les plus anciens sont supprimés.
        self.loop_s = max(0, int(loop_s or 0))
        if self.loop_s and seg_s <= 0:
            seg_s = max(10, min(300, self.loop_s // 10))
        self.seg_s = seg_s
        self.closed = []; self.loop_lock = threading.Lock(); self.last_close = None
        self.saved = []
        self.stop_evt = threading.Event(); self.done = threading.Event()
        self.q = collections.deque(); self.q_bytes = 0; self.cv = threading.Condition()
        self.seg = None; self.counter = 0
        self.cut_req = False             # /cut : le fichier suivant s'ouvre à la prochaine trame
        self.lyt = None; self.k0 = None; self.tc0 = 0
        self.err = ""

    # TC de la trame k : celui du départ + trames écoulées ; « ptp » = heure du jour de la trame.
    def tc_at(self, k):
        if self.tc_source == "ptp":
            return _tod_frames(_frame_time_ns(k, self.lyt), self.lyt["frame_fps"])
        return self.tc0 + (k - self.k0)

    def push(self, unit, nbytes):
        with self.cv:
            if self.q_bytes + nbytes > _UNIT_QUEUE_BYTES:
                _count("dropped_frames")
                if _DW is not None:
                    _DW.skipped(1)           # a frame that never reaches the file
                return
            self.q.append((unit, nbytes)); self.q_bytes += nbytes
            self.cv.notify()


def _count(key, n=1):
    with metrics_lock:
        metrics[key] = metrics.get(key, 0) + n


def _tod_frames(t_tai_ns, fps):
    """Heure du jour (fuseau du conteneur ou `tz`) de l'instant TAI → trames @fps."""
    utc = t_tai_ns / 1e9 - float(CONFIG.get("tai_utc_offset_s") or 37)
    try:
        from zoneinfo import ZoneInfo
        dt = datetime.datetime.fromtimestamp(utc, ZoneInfo(CONFIG.get("tz"))) if CONFIG.get("tz") \
            else datetime.datetime.fromtimestamp(utc)
    except Exception:
        dt = datetime.datetime.fromtimestamp(utc)
    return (dt.hour * 3600 + dt.minute * 60 + dt.second) * fps + int(dt.microsecond * fps / 1_000_000)


def _open_inputs():
    with state_lock:
        vname = state["video_shm"]
        anames = [state.get("audio_shm_%d" % (i + 1), "") for i in range(AUDIO_COUNT)]
    vr = None
    try:
        vr = bobimxl.Reader(_mxl_inst, vname) if vname else None
    except Exception as e:
        log("entrée vidéo %r indisponible : %s" % (vname, e), "warning")
    ars = []
    for a in anames:
        try:
            ar = bobimxl.AudioReader(_mxl_inst, a) if a else None
        except Exception as e:
            log("entrée audio %r indisponible : %s" % (a, e), "warning"); ar = None
        if ar is not None:
            ar.offset = _audio_index_offset(ar)
        ars.append(ar)
    return vname, vr, anames, ars


# Index audio NORMATIF = instant TAI × 48 kHz. Un producteur qui compte librement (avsync en mode
# « bip » jusqu'en 0.24.1 : millisecondes depuis SON démarrage — 3,4 jours d'écart mesurés le
# 2026-10-11) ne peut pas être lu à l'instant de la trame : on mesure une fois l'écart entre sa tête
# et l'horloge, et on le DIT. Le calage devient alors celui de l'écriture du producteur, pas celui
# du temps de la trame — approximatif, à quelques ms près.
_AUDIO_TAI_TOLERANCE = 2 * A_SAMPLE_RATE


def _audio_index_offset(ar):
    try:
        head = int(ar.head_index())
    except Exception:
        return 0
    if head == bobimxl.MXL_UNDEFINED_INDEX:
        return 0
    off = head - (bobimxl.now_tai() * A_SAMPLE_RATE) // 1_000_000_000
    if abs(off) <= _AUDIO_TAI_TOLERANCE:
        return 0
    log("entrée audio %r : index NON dérivé du temps TAI (écart %.1f s) — calage sur sa tête, "
        "approximatif" % (ar.name, off / A_SAMPLE_RATE), "warning")
    with metrics_lock:
        metrics.setdefault("audio_free_index", [])
        if ar.name not in metrics["audio_free_index"]:
            metrics["audio_free_index"].append(ar.name)
    return off


def _layout_from(vr):
    f = vr.format() if vr is not None else None
    if not f:
        return None
    im = f.get("interlace_mode", "progressive")
    fnum = int(f.get("frame_fps_num") or f["fps_num"]); fden = int(f.get("frame_fps_den") or f["fps_den"])
    lyt = _make_layout(f["width"], f["height"], f["chroma"], f["bit_depth"],
                       max(1, round(f["fps_num"] / f["fps_den"])), interlace_mode=im,
                       field_order=f.get("field_order", ""), frame_fps=fnum / fden)
    lyt["frame_rate"] = (fnum, fden)
    lyt["frame_fps_f"] = fnum / fden
    return lyt


def _wait_until(deadline_ns):
    """Une lecture en échec attend quand même l'échéance de sa trame. Sans cela, un lecteur sans
    flux (source en cours de redémarrage) rendait la main AUSSITÔT : la capture tournait à vide,
    loin devant le temps réel, et ne retrouvait jamais la source revenue — 35 130 trames répétées
    et 34 672 jetées en 35 s (mesuré le 2026-10-11). La capture ne devance jamais l'horloge."""
    left = deadline_ns - bobimxl.now_tai()
    if left > 0:
        time.sleep(left / 1e9)


def _get_grain(vr, idx, deadline_ns, size):
    """Grain `idx` complet, en attendant jusqu'à l'échéance TAI. None si absent/trop tard."""
    if deadline_ns - bobimxl.now_tai() <= 0:
        # Late: still in the ring? (see `_LATE_TRY_NS`)
        try:
            g = vr.get(idx, timeout_ns=_LATE_TRY_NS)
        except Exception:
            return None
        if g is None or g[2].size < size:
            return None
        _count("late_reads")
        return bytes(g[2][:size])
    while True:
        left = deadline_ns - bobimxl.now_tai()
        if left <= 0:
            return None
        try:
            g = vr.get(idx, timeout_ns=min(left, 50_000_000))
        except Exception:
            _wait_until(deadline_ns)
            return None
        if g is not None:
            return bytes(g[2][:size]) if g[2].size >= size else None
        try:
            if vr.head_index() > idx + 1:     # dépassé sans être lisible : écrasé ou bouche-trou
                return None
        except Exception:
            _wait_until(deadline_ns)
            return None


# The core setting mxl_audio_grain_us (bobimxl.audio_grain) does not apply here: `n` is the span of
# audio belonging to ONE file frame (A/V lock, frame boundaries), not a bus unit. read_from() takes
# any sample count on the continuous ring, so one read per frame is already independent of the grain.
def _get_audio(ar, s0, n, deadline_ns):
    """Échantillons [s0, s0+n) (n, 8) float32, en attendant jusqu'à l'échéance. None sinon."""
    while True:
        try:
            r = ar.read_from(s0, n)
        except Exception:
            _wait_until(deadline_ns)
            return None
        if r is not None:
            if r.shape[1] != A_CHANNELS:      # flux à moins (ou plus) de 8 canaux → 8 exactement
                o = np.zeros((n, A_CHANNELS), dtype=np.float32)
                c = min(A_CHANNELS, r.shape[1]); o[:, :c] = r[:, :c]; r = o
            return r
        try:
            if ar.head_index() >= s0 + n + A_SAMPLE_RATE:   # passé depuis longtemps : perdu
                return None
        except Exception:
            _wait_until(deadline_ns)
            return None
        if bobimxl.now_tai() >= deadline_ns:
            return None
        time.sleep(0.001)


# Reprise après redémarrage d'une source : le producteur recrée son flux, et un lecteur resté sur
# l'ancien ne voit plus rien. La garde générique de bobimxl rouvre après 5 s sans écriture et ne
# passe sur une Instance dédiée qu'au 2e essai — reprise mesurée ~6 s en vidéo, ~12 s en audio
# (2026-10-11). Le recorder, qui sait quand une donnée MANQUE (trame ou échantillons absents à
# l'échéance), rouvre lui-même au bout de `_REOPEN_S`, directement sur une Instance dédiée, et
# réessaie à ce rythme tant que la source n'est pas revenue. Rouvrir un lecteur sain coûte une
# reconnexion, rien de plus.
_REOPEN_S = 1.0


class _Reopener:
    def __init__(self):
        self.since = {{}}; self.tried = {{}}

    def check(self, key, reader, missing, label):
        """`missing` : la donnée attendue de ce lecteur manque à cette trame. True si rouvert."""
        if reader is None or not missing:
            if self.since.pop(key, None) is not None and key in self.tried:
                log("%s : source revenue" % label, "info")
                self.tried.pop(key, None)
            return False
        t = time.monotonic()
        t0 = self.since.setdefault(key, t)
        if t - t0 < _REOPEN_S or t - self.tried.get(key, 0.0) < _REOPEN_S:
            return False
        first = key not in self.tried
        self.tried[key] = t
        try:
            reader.reopen(dedicated=True)
        except Exception as e:
            if first:
                log("%s : rien depuis %.1f s, réouverture impossible pour l'instant (%s) — nouvel essai "
                    "chaque seconde" % (label, t - t0, e), "warning")
            return False
        log("%s : rien depuis %.1f s — lecteur rouvert" % (label, t - t0), "warning" if first else "info")
        return True


# REAL-TIME PRIORITY (0.27.9): the capture thread, and it alone, in SCHED_FIFO at the number the
# orchestrator gives for the role `resources.realtime: program` (app/realtime.py). A capture woken late
# finds its grain overwritten by the ring and repeats the previous image (cf. _LATE_TRY_NS). The writer,
# the pipe feeders and ffmpeg stay at normal priority: they are paced by queues, not by the clock, and
# ffmpeg is spawned by the writer thread, so it does not inherit the policy.
RT_PRIORITY = bobimxl.rt_priority(CONFIG) if hasattr(bobimxl, "rt_promote") else 0

# DEADLINE WITNESS (P1, 2026-11-23): the common block read by the orchestrator. One cycle = one
# captured frame, due at its read deadline (TAI, `deadline` in _capture); a frame dropped from the
# queue is missed too. A frame repeated because the SOURCE is absent is not counted: not our miss.
_DW = None


def _dw_for(period_ns):
    """The witness, rebuilt only when the frame period changes."""
    global _DW
    if not hasattr(bobimxl, "DeadlineWitness"):
        return None
    if _DW is None or abs(_DW.period_ms - period_ns / 1e6) > 1e-6:
        _DW = bobimxl.DeadlineWitness(period_ns / 1e9)
    return _DW


# Published from the start, at the configured rate: an idle recorder holds no deadline but is
# watched — without the block a Dedicated recorder would read « not guaranteed » between takes.
_dw_for(1_000_000_000 // _DEFAULT_FPS)


def _capture(sess):
    """Fil 1 : lit la trame k et son audio dans le bus MXL, dans l'ordre des index, sans jamais
    en sauter un ; remplace ce qui manque. S'arrête sur `stop_evt` entre deux trames."""
    if hasattr(bobimxl, "rt_promote"):
        bobimxl.rt_promote(RT_PRIORITY)
        rt = bobimxl.rt_state()
    else:
        rt = dict(rt_priority=0, rt_priority_error="orchestrator too old: no bobimxl.rt_promote")
    with metrics_lock:
        metrics.update(rt)                   # published from the first recording on
    vname, vr, anames, ars = _open_inputs()
    reo = _Reopener()
    lyt = sess.lyt
    il = lyt["interlaced"]
    k = sess.k0
    last = lyt["empty"]
    period = _frame_time_ns(1, lyt)
    dw = _dw_for(period)                     # cf. DEADLINE WITNESS
    win_t = time.time(); win_n = 0
    while not sess.stop_evt.is_set():
        # Recâblage à chaud : les index étant des instants TAI, la nouvelle source se lit à la
        # même trame k (producteurs genlockés).
        with state_lock:
            want_v = state["video_shm"]
            want_a = [state.get("audio_shm_%d" % (i + 1), "") for i in range(AUDIO_COUNT)]
        if bus_error.is_set() or want_v != vname or want_a != anames:
            bus_error.clear()
            for r in [vr] + ars:
                try: r and r.close()
                except Exception: pass
            vname, vr, anames, ars = _open_inputs()
        deadline = _frame_time_ns(k + 1, lyt) + _WAIT_FRAMES * period
        # ── vidéo ──
        vb = None
        if vr is not None:
            if il:
                a = _get_grain(vr, 2 * k, deadline, lyt["fr_sz"])
                b = _get_grain(vr, 2 * k + 1, deadline, lyt["fr_sz"]) if a is not None else None
                vb = _weave_fields(a, b, lyt) if (a is not None and b is not None) else None
            else:
                vb = _get_grain(vr, k, deadline, lyt["fr_sz"])
            if vb is not None and dw is not None:
                dw.done(deadline)            # read, on time or late (late_reads)
        reo.check("v", vr, vb is None, "entrée vidéo %r" % vname)
        if vb is None:
            vb = last
            if vr is not None:
                _count("video_repeated")
        last = vb
        # ── audio : la même tranche de temps, sur chaque piste ──
        s0 = _frame_sample(k, lyt); n = _frame_sample(k + 1, lyt) - s0
        abs_ = []
        for i, ar in enumerate(ars):
            r = _get_audio(ar, s0 + ar.offset, n, deadline) if ar is not None else None
            if reo.check("a%d" % i, ar, r is None, "entrée audio %d %r" % (i + 1, anames[i])):
                ar.offset = _audio_index_offset(ar)
            if r is None:
                r = np.zeros((n, A_CHANNELS), dtype=np.float32)
                if ar is not None:
                    with metrics_lock:
                        sil = metrics.setdefault("audio_silence_ms", [0] * AUDIO_COUNT)
                        sil[i] += n * 1000 // A_SAMPLE_RATE
            abs_.append(r.tobytes())
        sess.push((k, vb, abs_), len(vb) + sum(len(x) for x in abs_))
        win_n += 1
        lat = (bobimxl.now_tai() - _frame_time_ns(k + 1, lyt)) / 1e6
        if time.time() - win_t >= 1.0:
            with metrics_lock:
                metrics["fps"] = round(win_n / (time.time() - win_t), 1)
                metrics["capture_latency_ms"] = round(lat, 1)
                metrics["queue_frames"] = len(sess.q)
            win_t = time.time(); win_n = 0
        k += 1
    for r in [vr] + ars:
        try: r and r.close()
        except Exception: pass
    with sess.cv:
        sess.q.append((None, 0)); sess.cv.notify()


def _writer(sess):
    """Fil 2 : file → fichier courant ; change de fichier sur une frontière de trame exacte
    (segmentation sans trou : la trame K ouvre le fichier suivant, l'audio suit la même borne)."""
    seg_frames = int(round(sess.seg_s * sess.lyt["frame_fps_f"])) if sess.seg_s > 0 else 0
    closing = []
    try:
        while True:
            with sess.cv:
                while not sess.q:
                    sess.cv.wait(0.5)
                unit, nb = sess.q.popleft(); sess.q_bytes -= nb
            if unit is None:
                break
            k = unit[0]
            if sess.seg is not None and sess.seg.dead():
                rc = sess.seg.proc.returncode
                with metrics_lock:
                    tail = list(metrics.get("ffmpeg_log") or [])[-3:]
                sess.err = "ffmpeg s'est arrêté (code %s) pendant %s%s" % (
                    rc, sess.seg.name, (" — " + " | ".join(tail)) if tail else "")
                log(sess.err, "error")
                sess.stop_evt.set()
                break
            cut = sess.cut_req
            if sess.seg is None or cut or (seg_frames and k - sess.seg.k_start >= seg_frames):
                sess.cut_req = False
                if sess.seg is not None:
                    old = sess.seg
                    t = threading.Thread(target=old.finish, daemon=True); t.start(); closing.append(t)
                    sess.last_close = t
                sess.counter += 1
                sess.seg = _Segment(sess, k, sess.counter)
                with state_lock:
                    state["file"] = sess.seg.path; state["clip_counter"] = sess.counter
                    state["last_start_tc"] = sess.seg.tc
            if not sess.seg.write(unit):
                continue                      # ffmpeg mort : constaté au tour suivant (dead())
    finally:
        if sess.seg is not None:
            sess.seg.finish()
        for t in closing:
            t.join(timeout=_FFMPEG_FINISH_S + 15)
        with metrics_lock:
            metrics["record_error"] = sess.err
        sess.done.set()


rec = {{"sess": None}}


def _segment_files(path):
    """Fichiers d'un segment à partir de son fichier principal (Avid : un par piste) + sidecar."""
    if path.endswith(GROWING_EXT["avid"]):
        pre = path[:-len(GROWING_EXT["avid"])]
        d = os.path.dirname(pre)
        try:
            out = [os.path.join(d, f) for f in os.listdir(d)
                   if f.startswith(os.path.basename(pre) + "_") and f.endswith(".mxf")]
        except OSError:
            out = [path]
    else:
        out = [path]
    return out + [path + ".xml"]


def _loop_orphans(dirs, keep=()):
    """Segments de boucle d'une session PRÉCÉDENTE de ce recorder, sortis de leur fenêtre : supprimés.
    La rétention ne connaissait que la session en cours — après un redémarrage, l'ancienne boucle
    restait sur le disque pour toujours. Un segment est reconnu à son sidecar (`<loop window=…
    recorder=<ce recorder>>`), sa fin à la date de ce sidecar (réécrit à la fermeture). Seuls les
    dossiers où la boucle écrit sont parcourus, SANS descendre : une boucle sauvegardée (dossier
    `boucle_…`) n'est jamais touchée. Un segment resté « recording » (recorder tué) compte aussi."""
    import re as _re
    now = time.time()
    removed = 0
    for d in set(dirs):
        full = os.path.join(MEDIA_ROOT, d)
        try:
            names = os.listdir(full)
        except OSError:
            continue
        for fn in names:
            if not fn.endswith(".xml"):
                continue
            x = os.path.join(full, fn)
            media = x[:-4]
            if media in keep:
                continue
            try:
                with open(x, "r", encoding="utf-8") as f:
                    txt = f.read(4096)
                end = os.path.getmtime(x)
            except OSError:
                continue
            m = _re.search(r'<loop window="(\d+)" recorder="([^"]*)"', txt)
            if not m or m.group(2) != HOSTNAME or end >= now - int(m.group(1)):
                continue
            for f in _segment_files(media):
                try: os.remove(f)
                except OSError: pass
            removed += 1
            log("boucle : %s supprimé (session précédente, hors fenêtre de %s s)" % (fn[:-4], m.group(1)), "info")
    return removed


def _loop_dirs(sess):
    """Dossiers (relatifs à MEDIA_ROOT) où cette session écrit ses segments."""
    return [os.path.dirname(_make_filename(sess.tpl, 0, sess.profile, sess.growing))]


def _loop_retention(sess):
    """Supprime les segments CLOS sortis de la fenêtre de boucle (fin plus ancienne que la
    fenêtre). Seuls les fichiers de CETTE session sont concernés ; ceux qu'une sauvegarde a
    déplacés n'y sont plus."""
    limit = time.time() - sess.loop_s
    with sess.loop_lock:
        keep = []
        for c in sess.closed:
            if c["end"] < limit:
                for f in c.get("files") or (c["path"], c["path"] + ".xml"):
                    try: os.remove(f)
                    except OSError: pass
                log("boucle : %s supprimé (hors fenêtre de %d s)" % (
                    os.path.basename(c["path"]), sess.loop_s), "debug")
            else:
                keep.append(c)
        sess.closed = keep
    cur = sess.seg.path if sess.seg is not None else ""
    _loop_orphans(_loop_dirs(sess), keep=set(c["path"] for c in sess.closed) | set([cur]))


def _loop_save(sess, minutes):
    """Met à l'abri les segments des `minutes` dernières minutes (fenêtre entière si 0) : coupe sans
    trou pour clore le fichier en cours, puis déplacement dans un dossier daté que la rétention ne
    touche plus. Rend (dossier relatif, [fichiers])."""
    sess.cut_req = True
    t_end = time.time() + 3.0
    while sess.cut_req and not sess.done.is_set() and time.time() < t_end:
        time.sleep(0.01)
    t = sess.last_close
    if t is not None:
        t.join(timeout=_FFMPEG_FINISH_S + 5)
    span = (minutes * 60) if minutes else (sess.loop_s or 10 ** 9)
    since = time.time() - span
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    if sess.growing == "avid":
        # Dossier FRÈRE sous « Avid MediaFiles/MXF » : Media Composer continue de voir les clips.
        folder = os.path.join(_AVID_REL, "%s.boucle_%s" % (HOSTNAME or "recorder", stamp))
    else:
        sub = os.path.dirname(_make_filename(sess.tpl, 0, sess.profile))
        folder = os.path.join(sub, "boucle_%s" % stamp)
    os.makedirs(os.path.join(MEDIA_ROOT, folder), exist_ok=True)
    moved = []
    with sess.loop_lock:
        keep = []
        for c in sess.closed:
            if c["end"] >= since:
                for f in c.get("files") or (c["path"], c["path"] + ".xml"):
                    if os.path.exists(f):
                        os.replace(f, os.path.join(MEDIA_ROOT, folder, os.path.basename(f)))
                moved.append(os.path.basename(c["path"]))
            else:
                keep.append(c)
        sess.closed = keep
    sess.saved.append(folder)
    log("boucle sauvegardée : %d fichier(s) → %s" % (len(moved), folder), "info")
    return folder, moved


def _start_record(profile_name=None, name_tpl=None, seg_s=None, tc_source=None):
    with state_lock:
        sess = _Session(profile_name or state["profile"],
                        _effective_tpl(name_tpl or state["name_template"], state.get("growing") or ""),
                        state["segment_duration"] if seg_s is None else seg_s,
                        tc_source or state.get("tc_source") or "zero",
                        loop_s=int(float(state.get("loop_minutes") or 0) * 60),
                        growing=state.get("growing") or "",
                        audio_layout=state.get("audio_layout"), audio_channels=state.get("audio_channels"),
                        bin_id=state.get("bin"))
        vname = state["video_shm"]
    if sess.growing and sess.growing not in _growing_allowed(sess.profile):
        # Refus EXPLICITE plutôt qu'un fichier dans un autre format que celui demandé.
        return None, "le profil %s ne s'écrit pas en %s lisible en cours d'écriture (possible : %s)" % (
            sess.profile, sess.growing.upper(), ", ".join(x.upper() for x in _growing_allowed(sess.profile)))
    if not vname:
        return None, "aucune entrée vidéo câblée"
    try:
        vr = bobimxl.Reader(_mxl_inst, vname)
    except Exception as e:
        return None, "entrée vidéo %r indisponible (%s)" % (vname, e)
    try:
        lyt = _layout_from(vr)
        h = vr.head_index()
    finally:
        vr.close()
    if lyt is None or h == bobimxl.MXL_UNDEFINED_INDEX:
        return None, "entrée vidéo %r sans format ou sans trame" % vname
    sess.lyt = lyt
    # 1re trame : la prochaine COMPLÈTE après la tête (en entrelacé, la prochaine paire 2k, 2k+1).
    sess.k0 = (h // 2 + 1) if lyt["interlaced"] else (h + 1)
    if sess.tc_source == "anc":
        with state_lock:
            anc = state.get("anc_shm") or ""
        got = _read_anc_tc(anc, lyt["frame_fps"])
        sess.tc0 = got[0] if got else 0
    with _lyt_lock:
        global _cur_lyt
        _cur_lyt = lyt
    with metrics_lock:
        for key in ("video_repeated", "dropped_frames", "late_reads"):
            metrics[key] = 0
        metrics["audio_free_index"] = []
        metrics["audio_silence_ms"] = [0] * AUDIO_COUNT
        metrics["record_error"] = ""; metrics["ffmpeg_log"] = []; metrics["recording"] = True
        metrics["rec_started"] = time.time()   # session identity, read by the orchestrator's loss alert
    with state_lock:
        state["recording"] = True; state["started"] = time.time(); state["profile"] = sess.profile
    rec["sess"] = sess
    threading.Thread(target=_capture, args=(sess,), daemon=True, name="capture").start()
    threading.Thread(target=_writer, args=(sess,), daemon=True, name="writer").start()
    threading.Thread(target=_watch_session, args=(sess,), daemon=True).start()
    return sess, ""


def _watch_session(sess):
    """Fin de session (arrêt demandé OU ffmpeg mort) → l'état repasse à « arrêté »."""
    sess.done.wait()
    if rec["sess"] is sess:
        rec["sess"] = None
        with state_lock:
            state["recording"] = False
        with metrics_lock:
            metrics["recording"] = False; metrics["fps"] = 0.0


def _stop_record():
    sess = rec["sess"]
    if sess is None:
        return
    sess.stop_evt.set()
    sess.done.wait(timeout=_FFMPEG_FINISH_S + 20)


# ─── HTTP : :8080 metrics + :8082 control ─────────────────────────────────────
class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        with metrics_lock: payload = dict(metrics)
        # Bouches-trous amont ÉCARTÉS (cf. bobimxl.MXL_GRAIN_FLAG_INVALID) : seul témoin du
        # comblement d'un trou par le producteur — cadence, index et statut de lecture restent
        # tous parfaits pendant l'épisode. Calculé à la requête : aucun coût par trame.
        payload["invalid_grains"] = bobimxl.invalid_grains_report()
        if _DW is not None:
            payload["deadline"] = _DW.report()       # cf. DEADLINE WITNESS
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
                # Ce que la capture a dû REMPLACER — rien de tout cela ne casse le calage A/V, mais
                # le fichier ne contient pas ce qui manquait (cf. « CAPTURE PAR INDEX »).
                "fps":              metrics.get("fps", 0.0),
                "video_repeated":   metrics.get("video_repeated", 0),
                "dropped_frames":   metrics.get("dropped_frames", 0),
                # Grains read AFTER their deadline, still in the ring (recovered, not repeated).
                "late_reads":       metrics.get("late_reads", 0),
                "audio_silence_ms": list(metrics.get("audio_silence_ms") or []),
                "audio_free_index": list(metrics.get("audio_free_index") or []),
                "capture_latency_ms": metrics.get("capture_latency_ms"),
                "ffmpeg_log":       list(metrics.get("ffmpeg_log") or [])[-10:],
                "file":             s["file"],
                # Nom AFFICHÉ (le nom du média) : sans le code du média, qui reste dans `file`.
                "file_name":        _strip_code(os.path.basename(s["file"] or "")),
                "duration_s":       round(dur, 1),
                "size_bytes":       size,
                "video_shm":        s["video_shm"],
                "audio_shm":        s.get("audio_shm_1", s.get("audio_shm", "")),
                # Une clé PAR ENTRÉE audio, celle que déclare le manifeste (`state_field: audio_shm_{{i1}}`) :
                # la page Câbles et l'accueil lisent l'entrée réelle là — sans elle, l'audio câblé
                # s'affichait « (vide) » alors qu'il était enregistré (recette Z8, 29/10).
                **{{"audio_shm_%d" % (i + 1): s.get("audio_shm_%d" % (i + 1), "") for i in range(AUDIO_COUNT)}},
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
                "loop_minutes":     s.get("loop_minutes", 0),
                "growing":          s.get("growing", ""),
                "audio_layout":     s.get("audio_layout", "multi"),
                "audio_channels":   s.get("audio_channels", A_CHANNELS),
                "audio_tracks":     ["+".join("%d.%d" % (i + 1, c + 1) for c in chs)
                                     for i, chs in _audio_tracks(s.get("audio_layout", "multi"),
                                                                 s.get("audio_channels", A_CHANNELS))],
                "growing_allowed":  {{k: list(_growing_allowed(k)) for k in PROFILES}},
                "mxf_writer":       {{k: _mxf_writer(k) for k in PROFILES if "mxf" in _growing_allowed(k)}},
                "loop_files":       len(rec["sess"].closed) if rec["sess"] is not None else 0,
                "loop_saved":       list(rec["sess"].saved) if rec["sess"] is not None else [],
                "name_template":    s["name_template"],
                "clip_counter":     s["clip_counter"],
                "tc_source":        s.get("tc_source", "zero"),
                "anc_shm":          s.get("anc_shm", ""),
                "media_root":       MEDIA_ROOT,
                "bin":              s.get("bin"),
                "rec_dir":          REC_DIR,
                "preset":           s.get("preset", ""),
                "free_bytes":       _free_bytes(),
                "log_level":        LOG_LEVEL,   # lisible en condition de macro
                "plugin_version":   PLUGIN_VERSION,
            }})
        elif self.path == "/clips":
            clips = []
            with state_lock:
                live_file = state["file"]
                is_recording = state["recording"]
            try:
                # La racine (clips d'avant le 2026-10-29) et le dossier du recorder.
                names = [fn for fn in os.listdir(MEDIA_ROOT)]
                if os.path.isdir(os.path.join(MEDIA_ROOT, REC_DIR)):
                    names += [REC_DIR + "/" + fn for fn in os.listdir(os.path.join(MEDIA_ROOT, REC_DIR))]
                for fn in sorted(names, key=os.path.basename, reverse=True):
                    if not fn.lower().endswith(_MEDIA_EXTS):
                        continue
                    fp = os.path.join(MEDIA_ROOT, fn)
                    try:
                        st = os.stat(fp)
                        live = is_recording and os.path.abspath(fp) == os.path.abspath(live_file)
                        if live:
                            dur = None
                        else:
                            dur = _get_duration(fn, int(st.st_mtime), st.st_size)
                        clips.append({{"name": fn, "label": _strip_code(os.path.basename(fn)), "size_bytes": st.st_size,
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
            # {{toggle: true}} = BASCULE REC (une touche de pupitre n'a qu'un geste ; demande de la
            # recette du 29/10, sur le modèle de « Boucle (bascule) » du player) : en cours → arrêt.
            if rec["sess"] is not None:
                if body.get("toggle"):
                    _stop_record()
                    self._reply(200, {{"ok": True, "recording": False}}); return
                self._reply(200, {{"ok": True, "already": True}}); return
            with state_lock:
                _apply_settings(body)
                state["clip_counter"] = 0
            sess, err = _start_record()
            if sess is None:
                log("enregistrement refusé : %s" % err, "warning")
                self._reply(409, {{"ok": False, "error": err}}); return
            # Le 1er fichier s'ouvre à la 1re trame capturée (une période) : on l'attend pour le nommer.
            t_end = time.time() + 2.0
            while sess.seg is None and not sess.done.is_set() and time.time() < t_end:
                time.sleep(0.01)
            self._reply(200, {{"ok": True, "recording": True, "file": sess.seg.path if sess.seg else "",
                               "error": sess.err}})
        elif self.path == "/config":
            # Réglages SANS lancer d'enregistrement (préréglage, bin, nom du prochain fichier).
            # Pris en compte au prochain /start ; un enregistrement en cours garde les siens.
            try:
                with state_lock:
                    changed = _apply_settings(body)
                    out = {{k: state.get(k) for k in SETTING_KEYS + ("name_template", "preset")}}
            except (TypeError, ValueError) as e:
                self._reply(400, {{"ok": False, "error": "réglage invalide : %s" % e}}); return
            _save_settings()
            if changed:
                log("réglages modifiés : %s" % ", ".join(changed), "info")
            self._reply(200, {{"ok": True, "changed": changed, "settings": out,
                               "pending": bool(rec["sess"] is not None)}})
        elif self.path == "/stop":
            _stop_record()
            self._reply(200, {{"ok": True}})
        elif self.path == "/loop_save":
            sess = rec["sess"]
            if sess is None or not sess.loop_s:
                self._reply(409, {{"ok": False, "error": "pas d'enregistrement en boucle en cours"}}); return
            try:
                folder, moved = _loop_save(sess, max(0.0, float(body.get("minutes") or 0)))
            except Exception as e:
                self._reply(500, {{"ok": False, "error": str(e)}}); return
            self._reply(200, {{"ok": True, "folder": folder, "files": moved}})
        elif self.path == "/cut":
            # Nouveau fichier SANS TROU : le fichier en cours se clôt sur une frontière de trame et
            # le suivant reprend à la trame d'après (même mécanisme que la segmentation). L'ancien
            # « nouveau clip » de l'interface faisait /stop puis /start : un trou de ~0,5 s.
            sess = rec["sess"]
            if sess is None:
                self._reply(409, {{"ok": False, "error": "pas d'enregistrement en cours"}}); return
            prev = sess.seg.path if sess.seg else ""
            sess.cut_req = True
            t_end = time.time() + 2.0
            while sess.cut_req and not sess.done.is_set() and time.time() < t_end:
                time.sleep(0.01)
            time.sleep(0.05)
            self._reply(200, {{"ok": True, "closed": prev, "file": sess.seg.path if sess.seg else ""}})
        elif self.path == "/clips/delete":
            name = (body.get("name") or "").strip()
            base = name[len(REC_DIR) + 1:] if name.startswith(REC_DIR + "/") else name
            if not base or os.sep in base or base.startswith("."):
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
_load_settings()

# Au démarrage : segments de boucle d'une session précédente sortis de leur fenêtre (cf. _loop_orphans).
# Dossiers connus d'ici : la racine, celui du modèle de nom configuré, celui des clips Avid.
threading.Thread(target=lambda: _loop_orphans(["", REC_DIR,
                                                _avid_dir()]), daemon=True, name="loop-orphans").start()
threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8080), MetricsHandler).serve_forever(), daemon=True).start()
threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8082), ControlHandler).serve_forever(), daemon=True).start()

while True:
    time.sleep(1)
