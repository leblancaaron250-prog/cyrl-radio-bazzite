#!/usr/bin/env python3
"""
CYRL Radio Listener — Multi-Platform Edition
Red Lake Airport (CYRL) — voice-to-board pipeline

Identical to the Raspberry Pi version in function, adapted for:
  • BazziteOS / Fedora (PipeWire / PulseAudio, user-mode systemd service)
  • Linux Mint / Debian / Ubuntu (same systemd service, apt-based install)
  • Windows (reads config.ini next to this script; run manually or via Task Scheduler)

Pipeline:
  Scanner (122.300 MHz) → USB audio adapter / combo jack
    → Silero VAD (detects transmissions)
    → Whisper small (aviation-biased transcription)
    → NLP parser (extracts registration, callsign, intent, distance, runway)
    → ADS-B cross-reference (optional, via local dump1090 if running)
    → POST to Cloudflare Worker /radio-report
    → Status board picks it up within one refresh cycle

Configuration:
  • Linux (Bazzite/Mint/Debian): /etc/cyrl-pi/config
  • Windows: config.ini in the same directory as this script
Both are key=value, bash/INI-compatible.

Required:
  WORKER_SECRET   — shared secret (set matching value in Admin → Pi Feeder)

Optional / tunable:
  AUDIO_DEVICE    — sounddevice index (default 1; run bazzite-test-audio.sh to find yours)
  WHISPER_MODEL   — base / small (default) / medium
  VAD_THRESHOLD   — 0.0–1.0 (default 0.35 — slightly more sensitive than Pi default)
  SILENCE_SECONDS — clip end detection (default 1.5s)
  LOG_DIR         — default ~/.local/share/cyrl-radio/logs
"""

import os
import sys
import re
import json
import time
import logging
import threading
import tempfile
import subprocess
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional

# ── Paths ─────────────────────────────────────────────────────────────────────
IS_WINDOWS = os.name == "nt"
HOME = Path.home()
SCRIPT_DIR = Path(__file__).resolve().parent

if IS_WINDOWS:
    # Windows: keep logs and cache under the user profile, not the script folder,
    # so re-cloning or moving the repo does not lose history.
    APP_DATA_DIR = HOME / "AppData" / "Local" / "cyrl-radio"
    DEFAULT_LOG_DIR = APP_DATA_DIR / "logs"
    CONFIG_FILE = SCRIPT_DIR / "config.ini"
else:
    DEFAULT_LOG_DIR = HOME / ".local" / "share" / "cyrl-radio" / "logs"
    CONFIG_FILE = Path("/etc/cyrl-pi/config")

# ── Config loader ─────────────────────────────────────────────────────────────
def load_config() -> dict:
    cfg = {
        "WORKER_URL":         "https://cyrl-fa-relay.cyrl-airport.workers.dev",
        "WORKER_SECRET":      "",
        "WHISPER_MODEL":      "small",
        "AUDIO_DEVICE":       "1",
        "FREQUENCY":          "122.300",
        "WHISPER_COMPUTE":    "int8",
        "VAD_THRESHOLD":      "0.35",
        "SILENCE_SECONDS":    "1.5",
        "MIN_SPEECH_SECONDS": "0.8",
        "DUMP1090_URL":       "http://127.0.0.1:8080/data/aircraft.json",
        "LOG_DIR":            str(DEFAULT_LOG_DIR),
        "SAMPLE_RATE":        "16000",
        # Pause between words that splits one clip into separate transmissions
        "SEGMENT_GAP_SECONDS": "0.7",
        # Bazzite-specific: PipeWire latency hint (ms)
        "PIPEWIRE_LATENCY":   "128",
    }
    if CONFIG_FILE.exists():
        for line in CONFIG_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith(";") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k in cfg:
                cfg[k] = v
    return cfg

CFG = load_config()

LOG_DIR = Path(CFG["LOG_DIR"])
LOG_DIR.mkdir(parents=True, exist_ok=True)

# ── Logging ───────────────────────────────────────────────────────────────────
class _SafeConsoleStream:
    """Wraps stdout so a non-encodable character (e.g. '←' on a cp1252 Windows
    console) can never crash the logger — it degrades to '?' instead."""
    def __init__(self, stream):
        self._stream = stream
    def write(self, msg):
        try:
            self._stream.write(msg)
        except UnicodeEncodeError:
            enc = getattr(self._stream, "encoding", "ascii") or "ascii"
            self._stream.write(msg.encode(enc, errors="replace").decode(enc, errors="replace"))
    def flush(self):
        self._stream.flush()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(_SafeConsoleStream(sys.stdout)),
        logging.FileHandler(LOG_DIR / "listener.log"),
    ],
)
log = logging.getLogger("cyrl-radio")

# ── Config values ─────────────────────────────────────────────────────────────
WORKER_URL         = CFG["WORKER_URL"].rstrip("/")
WORKER_SECRET      = CFG["WORKER_SECRET"]
WHISPER_MODEL_NAME = CFG["WHISPER_MODEL"]
AUDIO_DEVICE_IDX   = int(CFG["AUDIO_DEVICE"])
VAD_THRESHOLD      = float(CFG["VAD_THRESHOLD"])
SILENCE_SECS       = float(CFG["SILENCE_SECONDS"])
MIN_SPEECH_SECS    = float(CFG["MIN_SPEECH_SECONDS"])
SEGMENT_GAP_SECS   = float(CFG["SEGMENT_GAP_SECONDS"])
DUMP1090_URL       = CFG["DUMP1090_URL"]
SAMPLE_RATE        = int(CFG["SAMPLE_RATE"])
PIPEWIRE_LATENCY   = int(CFG["PIPEWIRE_LATENCY"])

# Set PipeWire latency hint via environment before importing sounddevice
os.environ.setdefault("PIPEWIRE_LATENCY", f"{PIPEWIRE_LATENCY}/48000")

log.info(
    f"Config loaded — Worker: {WORKER_URL} | "
    f"Model: {WHISPER_MODEL_NAME} | Device: {AUDIO_DEVICE_IDX} | "
    f"Freq: {CFG['FREQUENCY']} MHz | VAD: {VAD_THRESHOLD}"
)

# ── Heavy imports ─────────────────────────────────────────────────────────────
import numpy as np
import sounddevice as sd
import scipy.io.wavfile as wav_io
import requests

log.info("Loading Silero VAD…")
VAD_AVAILABLE = False
try:
    import torch
    # Preferred: the pip 'silero-vad' package with its bundled ONNX model. Newer PyTorch
    # releases dropped torch.jit.load, which the older torch.hub download relied on.
    try:
        from silero_vad import load_silero_vad
        try:
            vad_model = load_silero_vad(onnx=True)
        except Exception:
            vad_model = load_silero_vad()
    except ImportError:
        vad_model, utils = torch.hub.load(
            repo_or_dir="snakers4/silero-vad",
            model="silero_vad",
            force_reload=False,
            onnx=False,
            verbose=False,
            trust_repo=True,
        )
    VAD_AVAILABLE = True
    log.info("Silero VAD ready")
except Exception as e:
    log.warning(f"Silero VAD unavailable ({e}) — using RMS energy fallback")
    VAD_AVAILABLE = False

log.info(f"Loading Whisper model '{WHISPER_MODEL_NAME}'…")
try:
    from faster_whisper import WhisperModel as _FWModel
    _whisper_model = _FWModel(
        WHISPER_MODEL_NAME, device="cpu",
        compute_type=CFG.get("WHISPER_COMPUTE", "int8"),
    )
    WHISPER_BACKEND = "faster-whisper"
except ImportError:
    log.warning("faster-whisper not installed — falling back to slower openai-whisper. "
                "Install with: python -m pip install faster-whisper")
    import whisper as _whisper
    _whisper_model = _whisper.load_model(WHISPER_MODEL_NAME)
    WHISPER_BACKEND = "openai-whisper"
log.info(f"Whisper backend: {WHISPER_BACKEND}")
log.info("Whisper ready — listening for transmissions")

# ── Aviation NLP tables ───────────────────────────────────────────────────────
NATO = {
    "alpha":"A","bravo":"B","charlie":"C","delta":"D","echo":"E",
    "foxtrot":"F","golf":"G","hotel":"H","india":"I","juliet":"J",
    "kilo":"K","lima":"L","mike":"M","november":"N","oscar":"O",
    "papa":"P","quebec":"Q","romeo":"R","sierra":"S","tango":"T",
    "uniform":"U","victor":"V","whiskey":"W","whisky":"W",
    "x-ray":"X","x ray":"X","yankee":"Y","zulu":"Z",
}

NUM_WORDS = {
    "zero":"0","one":"1","two":"2","three":"3","four":"4",
    "five":"5","six":"6","seven":"7","eight":"8","nine":"9","niner":"9",
}

def _levenshtein(a: str, b: str) -> int:
    """Tiny edit-distance helper for fuzzy phonetic-word matching."""
    if abs(len(a) - len(b)) > 2:
        return 3
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[-1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]

# English words that are within edit distance 1 of a NATO word — never fuzzy-
# match these (Whisper writes "like" far more often than it mishears "Mike").
_FUZZY_BLOCK = {"like", "rome", "tang", "hose", "tone", "mile", "nova", "nine"}

def _nato_letter(word: str) -> Optional[str]:
    """Exact NATO match, or a fuzzy match for Whisper's misspellings
    ("FoxRot" -> F, "wisky" -> W, "juliet" -> J)."""
    w = word.lower()
    if w in NATO:
        return NATO[w]
    if len(w) >= 4 and w not in _FUZZY_BLOCK:
        for name, letter in NATO.items():
            if abs(len(w) - len(name)) <= 2 and _levenshtein(w, name) <= 1:
                return letter
    return None

AIRCRAFT_HINTS = {
    "navajo":"Piper PA-31 Navajo","pa-31":"Piper PA-31 Navajo","pa31":"Piper PA-31 Navajo",
    "king air":"Beechcraft King Air","kingair":"Beechcraft King Air",
    "cessna":"Cessna","caravan":"Cessna 208 Caravan",
    "otter":"DHC-6 Twin Otter","twin otter":"DHC-6 Twin Otter","beaver":"DHC-2 Beaver",
    "dash 8":"Bombardier Dash 8","dash8":"Bombardier Dash 8","q400":"Bombardier Q400",
    "metroliner":"Fairchild Metro","metro":"Fairchild Metro",
    "helicopter":"Helicopter","chopper":"Helicopter",
    "medevac":"Medevac","ambulance":"Air Ambulance",
    "beech":"Beechcraft","piper":"Piper",
}

BEARING_WORDS = {
    "north":"N","south":"S","east":"E","west":"W",
    "northeast":"NE","northwest":"NW","southeast":"SE","southwest":"SW",
    "on final":"FINAL",
}

KNOWN_CALLSIGN_PREFIXES = {
    "BLS":"Perimeter Aviation","PAG":"Perimeter Aviation","BSK":"Perimeter Aviation",
    "WSG":"Wasaya Airways","WAS":"Wasaya Airways","MKU":"Wasaya Airways",
    "MCB":"Missinippi Airways",
    "NSA":"North Star Air","NSK":"North Star Air","BF":"North Star Air (Blackfly)",
    "SUP":"Superior Airways","SAL":"Superior Airways","NCB":"Superior Airways","SR":"Superior Airways",
    "PHX":"Skycare Air Ambulance",
    "LIF":"ORNGE","PUL":"ORNGE",
    "JV":"Bearskin Airlines",
}

ARR_KEYWORDS = [
    "land","landing","inbound","arriving","arrival","final","approach",
    "looking to land","request landing","entering the circuit","circuit",
    "downwind","base leg","ten back","five back","miles back",
    # Canadian CTAF phraseology — post-landing reports and clearances
    "down and clear","down and cleared","clear of the runway","clear of runway",
    "full stop","clear the active","cleared to land","cleared for landing",
    # Informal northern phraseology — arrivals
    "straight in","joining the circuit","joining downwind","over the field",
    "overhead the field","ten back","zero back",
]
DEP_KEYWORDS = [
    "depart","departing","departure","taking off","take off","takeoff","rolling","lifting off",
    "backtrack","holding short","ready for departure","outbound","clearance",
    "leaving","departing the circuit","cleared for takeoff","cleared for departure",
    # Informal northern phraseology — "plan off 26 to the north"
    "plan off","planning off","plans off","planned off","departing off","rolling off",
    "lining up off","ready off","off the ground","off the active",
]

# ── NLP helpers ───────────────────────────────────────────────────────────────
def decode_phonetic_registration(text: str) -> Optional[str]:
    # Canadian civil registrations are exclusively C-Fxxx or C-Gxxx. Restricting
    # the direct pattern to those prefixes stops ordinary words from being read
    # as registrations (Whisper writing "clear" was decoded as C-LEAR).
    direct = re.search(r'\bC[-\s]?([FG][A-Z]{3})\b', text.upper())
    if direct:
        return f"C-{direct.group(1)}"
    # Pilots routinely drop the "Charlie" country designator ("Foxtrot Hotel
    # Whiskey Alpha"). Whisper often writes that as one bare uppercase token
    # ("FHWA"), so accept a standalone all-caps F/G + 3 letters as well.
    bare = re.search(r'\b([FG][A-Z]{3})\b', text)
    if bare:
        return f"C-{bare.group(1)}"
    # Phonetic-word path. Split on hyphens too — Whisper sometimes fuses the
    # words ("foxtrot-hotel-whiskey-alpha"). Whisper also misspells phonetic
    # words ("FoxRot" for Foxtrot), so match them fuzzily. The standalone word
    # "a" is treated as the article, not the letter A (it would otherwise
    # poison the letter run: "a Foxtrot Hotel Whiskey" -> C-AFHW).
    words = text.lower().replace("-", " ").replace("/", " ").split()
    raw_words = text.replace("-", " ").replace("/", " ").split()
    letters = []
    for w, raw in zip(words, raw_words):
        w = w.strip(".,;:!?")
        letter = _nato_letter(w)
        if letter:
            letters.append(letter)
        elif len(w) == 1 and w.isalpha():
            # The standalone word "a" is usually the article — treat it as the
            # letter A only when it looks spoken: capitalized or followed by
            # punctuation ("F H W A, ten miles back" vs "a Foxtrot Hotel...").
            if w in ("a", "i") and not (
                raw.rstrip(".,;:!?").isupper() or raw != raw.strip(".,;:!?")
            ):
                continue
            letters.append(w.upper())
    for start in range(len(letters)):
        seg5 = letters[start:start+5]
        if len(seg5) == 5 and seg5[0] == "C":
            return f"C-{''.join(seg5[1:])}"
        # 4-letter window: only valid as a registration when it starts with
        # F or G (dropped Charlie). Any 4 letters used to match, which decoded
        # repeated callsigns like "Hotel Whiskey Alpha Hotel Whiskey..." as
        # garbage registrations (C-HWAH).
        seg4 = letters[start:start+4]
        if len(seg4) == 4 and seg4[0] in ("F", "G"):
            return f"C-{''.join(seg4)}"
    return None

def decode_callsign(text: str) -> Optional[str]:
    # Exclude common English words that look like 2-3 letters + a number
    # ("plan OFF 26" was decoded as callsign OFF26).
    NOT_CALLSIGNS = {
        "OFF","THE","AND","FOR","TO","AT","ON","IN","OUT","UP","ONE","TWO",
        "NORTH","SOUTH","EAST","WEST","PLAN","TEN","BACK",
    }
    m = re.search(r'\b([A-Z]{2,3})\s?(\d{1,4})\b', text.upper())
    if m and m.group(1) not in NOT_CALLSIGNS:
        return f"{m.group(1)}{m.group(2)}"
    return None

def extract_distance(text: str) -> Optional[int]:
    patterns = [
        r'(\d+)\s*(?:nautical\s*)?miles?\s*(?:back|out|away|from)',
        r'(\d+)\s*(?:nm|nmi)',
        r'(\d+)\s*miles?\s*(?:north|south|east|west|inbound)',
        r'(\d+)\s*(?:nautical\s*)?miles',
    ]
    tl = text.lower()
    for pat in patterns:
        m = re.search(pat, tl)
        if m:
            v = int(m.group(1))
            if 1 <= v <= 200:
                return v
    for word, digit in NUM_WORDS.items():
        if re.search(rf'\b{word}\s*miles?\b', tl):
            return int(digit)
    return None

def extract_runway(text: str) -> Optional[str]:
    tu = text.upper()
    for pat in [r'RUNWAY\s+(\d{2}[LRC]?)', r'RWY\s+(\d{2}[LRC]?)', r'\b(0[1-9]|[12]\d|3[0-6])[LRC]?\b']:
        m = re.search(pat, tu)
        if m:
            r = m.group(1)
            for w, d in [("ZERO","0"),("ONE","1"),("TWO","2"),("THREE","3"),("FOUR","4"),
                          ("FIVE","5"),("SIX","6"),("SEVEN","7"),("EIGHT","8"),("NINER","9")]:
                r = r.replace(w, d)
            r = re.sub(r'\s+', '', r)
            if re.match(r'^\d{1,2}[LRC]?$', r):
                return r.zfill(2) if len(r) <= 2 else r
    return None

def extract_aircraft_type(text: str) -> Optional[str]:
    tl = text.lower()
    for kw, name in AIRCRAFT_HINTS.items():
        if kw in tl:
            return name
    return None

def classify_intent(text: str) -> str:
    tl = text.lower()
    a = sum(1 for kw in ARR_KEYWORDS if kw in tl)
    d = sum(1 for kw in DEP_KEYWORDS if kw in tl)
    if a > d: return "arrival"
    if d > a: return "departure"
    return "unknown"

# ── Tunable scoring (edited in Admin → Radio Listener; polled from the Worker) ─
SCORING = {
    "registration": 0.35, "callsign": 0.20, "intent": 0.20, "distance": 0.15,
    "runway": 0.10, "aircraft_type": 0.05, "bearing": 0.05, "known_prefix": 0.10,
    "adsb_boost": 0.25, "min_post": 0.30,
}

# ── Voice vocabulary (editable in Admin) ──────────────────────────────────────
VOCAB_EXTRA = ""          # extra words appended to the Whisper prompt
VOCAB_REPLACE = []        # [(compiled regex, replacement)]
CLIPS_DIR = Path(__file__).resolve().parent / "clips"
SAVE_CLIPS = str(CFG.get("SAVE_CLIPS", "true")).lower() in ("1", "true", "yes", "on")
MAX_CLIPS = int(CFG.get("MAX_CLIPS", 1500))

def refresh_vocab():
    """Fetch extra prompt words and replacement rules from the Worker."""
    global VOCAB_EXTRA, VOCAB_REPLACE
    try:
        r = requests.get(f"{WORKER_URL}/radio-vocab", timeout=8)
        if r.status_code != 200:
            return
        d = r.json()
        words = (d.get("prompt_words") or "").strip()
        auto = ", ".join(d.get("auto_words") or [])[:200]   # registrations: capped so they don't crowd out the rest
        extra = ", ".join(x for x in (auto, words) if x)   # your own words last, so they are never trimmed
        rules = []
        for item in d.get("replacements") or []:
            src, dst = (item.get("from") or "").strip(), (item.get("to") or "").strip()
            if src and dst:
                rules.append((re.compile(r"\b" + re.escape(src) + r"\b", re.IGNORECASE), dst))
        if extra != VOCAB_EXTRA or len(rules) != len(VOCAB_REPLACE):
            log.info(f"Vocabulary updated from Admin: {len(extra)} chars of prompt words, {len(rules)} replacement rules")
        VOCAB_EXTRA, VOCAB_REPLACE = extra, rules
    except Exception as e:
        log.debug(f"vocab refresh failed: {e}")

def apply_replacements(text: str) -> str:
    for rx, dst in VOCAB_REPLACE:
        text = rx.sub(dst, text)
    return text

def current_prompt() -> str:
    """Base prompt plus Admin vocabulary. Whisper only reads roughly the last 224 tokens, so keep the tail."""
    full = WHISPER_PROMPT + (", " + VOCAB_EXTRA if VOCAB_EXTRA else "")
    return full[-700:]

def save_clip(wav_path: str, ts_utc: str, transcripts: list):
    """Keep the audio and what was heard, so corrected clips can later be used to fine-tune the model."""
    if not SAVE_CLIPS:
        return
    try:
        CLIPS_DIR.mkdir(exist_ok=True)
        stem = re.sub(r"[^0-9A-Za-z]", "", ts_utc)[:20]
        import shutil
        shutil.copyfile(wav_path, CLIPS_DIR / f"{stem}.wav")
        (CLIPS_DIR / f"{stem}.json").write_text(json.dumps({"ts": ts_utc, "heard": transcripts}, indent=1))
        old = sorted(CLIPS_DIR.glob("*.wav"))
        for f in old[:-MAX_CLIPS]:
            f.unlink(missing_ok=True)
            f.with_suffix(".json").unlink(missing_ok=True)
    except Exception as e:
        log.debug(f"clip save failed: {e}")

_seen_corrections = set()
def sync_corrections():
    """Pull Admin corrections and write them next to the saved clips (clips/<stem>.json -> 'corrected')."""
    if not SAVE_CLIPS or not WORKER_SECRET:
        return
    try:
        r = requests.get(f"{WORKER_URL}/radio-correction", headers={"X-Radio-Secret": WORKER_SECRET}, timeout=10)
        if r.status_code != 200:
            return
        for c in r.json():
            ident = (c.get("ts"), c.get("heard"), c.get("corrected"))
            if ident in _seen_corrections or not c.get("ts"):
                continue
            _seen_corrections.add(ident)
            stem = re.sub(r"[^0-9A-Za-z]", "", c["ts"])[:20]
            meta = CLIPS_DIR / f"{stem}.json"
            if meta.exists():
                d = json.loads(meta.read_text())
                d.setdefault("corrected", []).append({"heard": c.get("heard"), "text": c.get("corrected")})
                meta.write_text(json.dumps(d, indent=1))
    except Exception as e:
        log.debug(f"correction sync failed: {e}")

def refresh_scoring():
    """Fetch scoring weights from the Worker. Keeps current values on any failure."""
    try:
        r = requests.get(f"{WORKER_URL}/radio-scoring", timeout=8)
        if r.status_code != 200:
            return
        data = r.json()
        changed = {k: float(data[k]) for k in SCORING if k in data and float(data[k]) != SCORING[k]}
        if changed:
            SCORING.update(changed)
            log.info(f"Scoring weights updated from Admin: {changed}")
    except Exception as e:
        log.debug(f"scoring refresh failed: {e}")

def parse_transmission(transcript: str) -> dict:
    result = {
        "registration": None, "callsign": None, "intent": "unknown",
        "distance_nm": None, "runway": None, "aircraft_type": None,
        "bearing": None, "confidence": 0.0, "transcript": transcript,
    }
    t = transcript.strip()
    if not t:
        return result

    result["registration"]   = decode_phonetic_registration(t)
    result["callsign"]       = decode_callsign(t)
    result["intent"]         = classify_intent(t)
    result["distance_nm"]    = extract_distance(t)
    result["runway"]         = extract_runway(t)
    result["aircraft_type"]  = extract_aircraft_type(t)

    tl = t.lower()
    for word, bearing in BEARING_WORDS.items():
        if word in tl:
            result["bearing"] = bearing
            break

    W = SCORING
    score = 0.0
    if result["registration"]: score += W["registration"]
    elif result["callsign"]:   score += W["callsign"]
    if result["intent"] != "unknown": score += W["intent"]
    if result["distance_nm"] is not None: score += W["distance"]
    if result["runway"]:   score += W["runway"]
    if result["aircraft_type"]: score += W["aircraft_type"]
    if result["bearing"]:  score += W["bearing"]
    if result["callsign"]:
        p3, p2 = result["callsign"][:3], result["callsign"][:2]
        if p3 in KNOWN_CALLSIGN_PREFIXES or p2 in KNOWN_CALLSIGN_PREFIXES:
            score += W["known_prefix"]

    result["confidence"] = min(round(score, 3), 1.0)
    return result

# ── ADS-B cross-reference ─────────────────────────────────────────────────────
def fetch_adsb_aircraft() -> list:
    try:
        resp = requests.get(DUMP1090_URL, timeout=3)
        return resp.json().get("aircraft", [])
    except Exception:
        return []

def adsb_crossref(parsed: dict) -> dict:
    parsed["adsb_confirmed"] = False
    aircraft = fetch_adsb_aircraft()
    if not aircraft:
        return parsed
    reg      = parsed.get("registration", "")
    callsign = parsed.get("callsign", "")
    for ac in aircraft:
        ac_flight = (ac.get("flight") or "").strip().upper()
        ac_reg    = (ac.get("registration") or "").strip().upper()
        if (reg and ac_reg == reg.replace("-","").upper()) or \
           (callsign and ac_flight.startswith(callsign[:4].upper())):
            parsed["adsb_confirmed"] = True
            parsed["confidence"] = min(parsed["confidence"] + SCORING["adsb_boost"], 1.0)
            if ac.get("alt_baro") is not None:
                parsed["adsb_altitude_ft"] = ac["alt_baro"]
            if ac.get("gs") is not None:
                parsed["adsb_groundspeed_kts"] = int(ac["gs"])
            break
    return parsed

# ── Worker POST ───────────────────────────────────────────────────────────────
def post_to_worker(parsed: dict, timestamp_utc: str) -> bool:
    if not WORKER_SECRET:
        log.warning(f"WORKER_SECRET not set — skipping POST. Set it in {CONFIG_FILE}")
        return False
    try:
        resp = requests.post(
            f"{WORKER_URL}/radio-report",
            json={**parsed, "ts": timestamp_utc, "source": "cyrl-bazzite"},
            headers={"Content-Type": "application/json", "X-Radio-Secret": WORKER_SECRET},
            timeout=10,
        )
        if resp.status_code == 200:
            log.info(
                f"✓ POST OK — {parsed.get('registration') or parsed.get('callsign')} "
                f"intent={parsed['intent']} conf={parsed['confidence']:.2f}"
            )
            return True
        log.warning(f"POST failed: HTTP {resp.status_code} — {resp.text[:200]}")
    except Exception as e:
        log.warning(f"POST error: {e}")
    return False

def log_transmission(parsed: dict, ts: str):
    try:
        log_file = LOG_DIR / "transmissions.jsonl"
        with log_file.open("a") as f:
            f.write(json.dumps({**parsed, "ts": ts}) + "\n")
    except Exception as e:
        log.warning(f"Log write failed: {e}")

# ── Whisper transcription ─────────────────────────────────────────────────────
WHISPER_PROMPT = (
    "Kenora radio, this is aircraft C-FXYZ, Piper Navajo, "
    "10 miles back from the field, inbound runway 08, "
    "Cessna Caravan, King Air, Twin Otter, Dash 8, "
    "Perimeter BLS, Wasaya WSG, North Star NSA, "
    "Superior SUP, Skycare PHX, ORNGE, medevac, "
    "landing, departing, circuit, final, downwind, "
    "down and clear, clear of the runway, full stop, "
    "Red Lake, CYRL, Kenora, 122.300"
)

def transcribe_wav_segments(wav_path: str) -> list:
    """Transcribe a clip and split it into separate transmissions.

    CTAF/FSS radio is conversational: a pilot report and the reply often land
    in the same audio clip when the pause between them is shorter than
    SILENCE_SECONDS (e.g. "Superior 609 down and clear" ... "Superior 609,
    roger"). Word-level timestamps let us split the transcript at any
    inter-word pause >= SEGMENT_GAP_SECS, so each side of the exchange is
    parsed, scored and reported as its own transmission."""
    words = []
    try:
        if WHISPER_BACKEND == "faster-whisper":
            # Pass samples directly: faster-whisper would otherwise decode the WAV with
            # PyAV, which fails on some installs ("open() got an unexpected keyword
            # argument 'metadata_errors'"). Our clip is already 16 kHz mono.
            sr, pcm = wav_io.read(wav_path)
            if pcm.ndim > 1:
                pcm = pcm.mean(axis=1)
            samples = pcm.astype(np.float32) / (32768.0 if pcm.dtype == np.int16 else 1.0)
            seg_iter, _info = _whisper_model.transcribe(
                samples, language="en",
                initial_prompt=current_prompt(),
                temperature=0.0,
                condition_on_previous_text=False,
                word_timestamps=True,
                beam_size=5,
            )
            full_text = []
            for seg in seg_iter:
                # Drop looping/hallucinated output (repeated phrases) and likely non-speech
                if seg.compression_ratio > 2.4 or (seg.no_speech_prob > 0.8 and seg.avg_logprob < -1.0):
                    continue
                full_text.append(seg.text)
                for w in (seg.words or []):
                    txt = (w.word or "").strip()
                    if txt:
                        words.append((float(w.start), float(w.end), txt))
            text = " ".join(t.strip() for t in full_text).strip()
        else:
            result = _whisper_model.transcribe(
                wav_path, language="en",
                initial_prompt=current_prompt(),
                temperature=0.0,
                condition_on_previous_text=False,
                fp16=False,
                word_timestamps=True,
            )
            for seg in result.get("segments", []):
                for w in seg.get("words", []):
                    txt = (w.get("word") or "").strip()
                    if txt:
                        words.append((float(w.get("start", 0.0)), float(w.get("end", 0.0)), txt))
            text = result.get("text", "").strip()
    except Exception as e:
        log.error(f"Whisper error: {e}")
        return []
    if not words:
        # No word timings available — fall back to the whole-clip text
        return [apply_replacements(text)] if text else []
    groups = [[words[0]]]
    for prev, cur in zip(words, words[1:]):
        if cur[0] - prev[1] >= SEGMENT_GAP_SECS:
            groups.append([cur])
        else:
            groups[-1].append(cur)
    segments = []
    for g in groups:
        txt = apply_replacements(re.sub(r"\s+", " ", " ".join(w[2] for w in g)).strip(" ,.-"))
        if txt:
            segments.append(txt)
    return segments

# ── VAD + recording loop ──────────────────────────────────────────────────────
# RMS fallback threshold — tuned for laptop soundcards (slightly higher noise floor)
ENERGY_THRESHOLD = 600

def rms_energy(chunk: np.ndarray) -> float:
    return float(np.sqrt(np.mean(chunk.astype(np.float64) ** 2)))

def _hostapi_name(dev: dict) -> str:
    try:
        return sd.query_hostapis(dev["hostapi"])["name"]
    except Exception:
        return "?"

def resolve_windows_device(idx: int) -> int:
    """Windows audio sanity checks:
    1. The WDM-KS host API cannot do blocking reads
       (PaErrorCode -9999 'Blocking API not supported yet'). If the configured
       device is a WDM-KS entry, find the same physical device under WASAPI
       (best), DirectSound, or MME and use that index instead.
    2. If the configured index is not a usable input at all (an output
       device, or a device with no input channels), fall back to the system
       default input so the listener still runs, with a loud warning."""
    if not IS_WINDOWS:
        return idx

    def _usable_input(i) -> Optional[dict]:
        try:
            d = sd.query_devices(i, kind="input")
        except Exception:
            return None
        if d.get("max_input_channels", 0) <= 0:
            return None
        return d

    dev = _usable_input(idx)
    if dev is None:
        # Configured index is not an input — fall back to system default input
        try:
            default_idx = sd.default.device[0]
            ddev = _usable_input(default_idx)
        except Exception:
            ddev = None
        if ddev is not None and "WDM-KS" not in _hostapi_name(ddev):
            log.error(
                f"Configured AUDIO_DEVICE {idx} is not a usable input device. "
                f"Falling back to the system default input (index {default_idx}: "
                f"{ddev['name']}, {_hostapi_name(ddev)}). Fix AUDIO_DEVICE in "
                f"{CONFIG_FILE} to make this permanent."
            )
            return default_idx
        log.error(
            f"Configured AUDIO_DEVICE {idx} is not a usable input device, and no "
            "valid default input was found. Run 'python list-devices.py' and "
            "set AUDIO_DEVICE to an entry with input channels."
        )
        return idx

    host = _hostapi_name(dev)
    if "WDM-KS" not in host:
        return idx
    rank = {"WASAPI": 0, "DirectSound": 1, "MME": 2}
    candidates = []
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] <= 0 or d["name"] != dev["name"]:
            continue
        h = _hostapi_name(d)
        if h in rank:
            candidates.append((rank[h], i, h))
    if candidates:
        candidates.sort()
        _, new_idx, new_host = candidates[0]
        log.warning(
            f"Audio device {idx} is a WDM-KS entry, which Windows cannot read "
            f"in blocking mode. Switching to the same device under {new_host} "
            f"(index {new_idx})."
        )
        return new_idx
    log.error(
        f"Audio device {idx} ({dev['name']}) is only available via WDM-KS, "
        "which does not support this read mode. Run 'python list-devices.py' "
        "and set AUDIO_DEVICE to the MME or WASAPI entry for your adapter."
    )
    return idx

def record_transmission() -> Optional[np.ndarray]:
    CHUNK_FRAMES  = int(SAMPLE_RATE * 0.1)   # 100 ms
    PRE_BUFFER_N  = 8                          # ~800ms pre-buffer (laptop mic has more latency)
    MAX_SECS      = 60
    silence_limit = int(SILENCE_SECS / 0.1)

    pre_buffer = []
    speech_buf = []
    in_speech  = False
    silence_cnt = 0
    vad_buffer = torch.FloatTensor([])   # VAD window carry-over (needs 512-sample windows)

    log.debug("Opening audio stream...")

    # PipeWire-friendly: use 'default' if device is PipeWire virtual node
    # Windows: avoid WDM-KS (no blocking-read support)
    device = resolve_windows_device(AUDIO_DEVICE_IDX)

    capture_rate = SAMPLE_RATE

    def _open(dev, channels: int, rate: int, latency):
        kw = dict(samplerate=rate, channels=channels, dtype="int16",
                  device=dev, blocksize=int(rate * 0.1))
        if latency is not None:
            kw["latency"] = latency
        return sd.InputStream(**kw)

    # Raw ALSA devices can be picky. PortAudio often reports "Invalid sample rate"
    # (-9997) when the real problem is the requested buffer/latency, or a channel
    # count the hardware lacks. Try combinations of rate, channels and latency, then
    # fall back to the system default input. Audio is mixed to mono and resampled to
    # 16 kHz afterwards so all downstream code is unchanged.
    stream_channels = 1
    stream_ctx = None
    last_err = None
    try:
        native = int(sd.query_devices(device, kind="input")["default_samplerate"])
    except Exception:
        native = 48000
    rates = list(dict.fromkeys([SAMPLE_RATE, native, 48000, 44100]))
    for dev in ([device] + ([None] if device is not None else [])):
        for rate in rates:
            for ch in (1, 2):
                for lat in (None, "low", "high"):
                    try:
                        stream_ctx = _open(dev, ch, rate, lat)
                        device, stream_channels, capture_rate = dev, ch, rate
                        break
                    except sd.PortAudioError as e:
                        last_err = e
                if stream_ctx is not None:
                    break
            if stream_ctx is not None:
                break
        if stream_ctx is not None:
            break
        log.warning(f"Could not open audio device {dev}: {last_err}")
    if stream_ctx is None:
        raise last_err
    if device is None:
        log.warning("Configured AUDIO_DEVICE failed - using the system default input instead")
    if capture_rate != SAMPLE_RATE:
        log.warning(f"Device does not support {SAMPLE_RATE} Hz - capturing at {capture_rate} Hz and resampling")
    from math import gcd
    from scipy.signal import resample_poly
    _g = gcd(SAMPLE_RATE, capture_rate)
    _up, _down = SAMPLE_RATE // _g, capture_rate // _g

    with stream_ctx as stream:
        log.info(
            f"Listening for transmissions on device {device} "
            f"({stream_channels}ch, {capture_rate} Hz) — waiting for speech..."
        )
        while True:
            chunk, _ = stream.read(int(capture_rate * 0.1))
            if stream_channels == 2:
                chunk = chunk.astype(np.float32).mean(axis=1)
            else:
                chunk = chunk.flatten().astype(np.float32)
            if capture_rate != SAMPLE_RATE:
                chunk = resample_poly(chunk, _up, _down)
            chunk = np.clip(chunk, -32768, 32767).astype(np.int16)

            if VAD_AVAILABLE:
                # Silero VAD only accepts exactly 512-sample windows at 16 kHz
                # (256 at 8 kHz). Our read chunks are 100 ms (1600 samples), so
                # buffer audio and feed consecutive 512-sample windows, taking
                # the max speech probability across the windows in this chunk.
                vad_buffer = torch.cat(
                    [vad_buffer, torch.FloatTensor(chunk.astype(np.float32) / 32768.0)]
                )
                window_probs = []
                try:
                    while vad_buffer.shape[-1] >= 512:
                        window_probs.append(
                            vad_model(vad_buffer[:512], SAMPLE_RATE).item()
                        )
                        vad_buffer = vad_buffer[512:]
                except Exception as e:
                    log.warning(f"VAD call failed ({e}) — using RMS energy for this chunk")
                if window_probs:
                    is_speech = max(window_probs) >= VAD_THRESHOLD
                else:
                    is_speech = rms_energy(chunk) >= ENERGY_THRESHOLD
            else:
                is_speech = rms_energy(chunk) >= ENERGY_THRESHOLD

            if not in_speech:
                pre_buffer.append(chunk)
                if len(pre_buffer) > PRE_BUFFER_N:
                    pre_buffer.pop(0)
                if is_speech:
                    in_speech = True
                    speech_buf = list(pre_buffer) + [chunk]
                    log.debug("Transmission start")
            else:
                speech_buf.append(chunk)
                if not is_speech:
                    silence_cnt += 1
                    if silence_cnt >= silence_limit:
                        break
                else:
                    silence_cnt = 0
                if len(speech_buf) * 0.1 >= MAX_SECS:
                    log.warning("Max clip duration reached — truncating")
                    break

    if not speech_buf:
        return None

    audio = np.concatenate(speech_buf)
    duration = len(audio) / SAMPLE_RATE

    if duration < MIN_SPEECH_SECS:
        log.debug(f"Clip too short ({duration:.2f}s) — skipping")
        return None

    log.info(f"Recorded {duration:.1f}s clip")
    return audio

def process_clip(audio: np.ndarray):
    ts_utc = datetime.now(timezone.utc).isoformat()
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        wav_path = f.name
    try:
        wav_io.write(wav_path, SAMPLE_RATE, audio)
        segments = transcribe_wav_segments(wav_path)
        if not segments:
            log.info("Empty transcript — skipping")
            return
        save_clip(wav_path, ts_utc, segments)
        if len(segments) > 1:
            log.info(f"Exchange detected — {len(segments)} separate transmissions in this clip")
        for i, transcript in enumerate(segments, 1):
            log.info(f"Transcript [{i}/{len(segments)}]: {transcript!r}")
            parsed = parse_transmission(transcript)
            parsed = adsb_crossref(parsed)
            log.info(
                f"Parsed — reg={parsed['registration']} cs={parsed['callsign']} "
                f"intent={parsed['intent']} dist={parsed['distance_nm']}nm "
                f"rwy={parsed['runway']} conf={parsed['confidence']:.2f} "
                f"adsb={parsed['adsb_confirmed']}"
            )
            log_transmission(parsed, ts_utc)
            if parsed["confidence"] >= SCORING["min_post"]:
                post_to_worker(parsed, ts_utc)
            else:
                log.info(f"Confidence {parsed['confidence']:.2f} < {SCORING['min_post']:.2f} — not posting")
    finally:
        try:
            os.unlink(wav_path)
        except (OSError, PermissionError):
            pass

# ── Heartbeat ─────────────────────────────────────────────────────────────────
HEARTBEAT_INTERVAL = 60  # seconds between liveness pings to the Worker

def _heartbeat_loop():
    """Posts a heartbeat to the Worker every HEARTBEAT_INTERVAL seconds.

    Transmission reports alone are too sparse at CYRL (quiet periods of
    hours), so the Admin panel can't tell a running listener from a dead one
    using reports. The heartbeat gives it ground truth."""
    import socket
    hostname = socket.gethostname()
    warned_401 = False
    while True:
        try:
            r = requests.post(
                f"{WORKER_URL}/radio-heartbeat",
                json={
                    "platform": "windows" if IS_WINDOWS else "linux",
                    "hostname": hostname,
                    "model":    f"{WHISPER_MODEL_NAME} ({WHISPER_BACKEND})",
                },
                headers={"X-Radio-Secret": WORKER_SECRET},
                timeout=10,
            )
            if r.status_code == 401 and not warned_401:
                log.warning("Heartbeat rejected (401) — WORKER_SECRET does not match the Admin panel secret. Status board will show this listener as offline.")
                warned_401 = True
        except requests.RequestException as e:
            log.debug(f"heartbeat post failed: {e}")
        refresh_scoring()
        refresh_vocab()
        sync_corrections()
        time.sleep(HEARTBEAT_INTERVAL)

def start_heartbeat_thread():
    if not WORKER_SECRET:
        log.warning("No WORKER_SECRET — heartbeat disabled; the Admin panel cannot confirm this listener is running.")
        return
    t = threading.Thread(target=_heartbeat_loop, daemon=True, name="heartbeat")
    t.start()
    log.info(f"Heartbeat started — pinging {WORKER_URL} every {HEARTBEAT_INTERVAL}s")

# ── Main loop ─────────────────────────────────────────────────────────────────
def main():
    # List available devices on startup
    try:
        log.info("Available audio devices (inputs marked IN):")
        for i, d in enumerate(sd.query_devices()):
            role = "IN" if d["max_input_channels"] > 0 else "out"
            chans = f"in:{d['max_input_channels']} out:{d['max_output_channels']}"
            default = " <-- SELECTED" if i == AUDIO_DEVICE_IDX else ""
            log.info(f"  [{i}] ({role}) {d['name']} [{chans}] ({_hostapi_name(d)}){default}")
    except Exception as e:
        log.warning(f"Could not enumerate audio devices: {e}")

    if not WORKER_SECRET:
        log.warning("="*60)
        log.warning(f"WORKER_SECRET is not set in {CONFIG_FILE}")
        log.warning("Transmissions will be logged locally but NOT sent to the board.")
        log.warning("Set WORKER_SECRET and restart to enable board integration.")
        log.warning("="*60)

    log.info(
        f"\n{'='*55}\n"
        f"  CYRL Radio Listener\n"
        f"  Platform     : {'Windows' if IS_WINDOWS else 'Linux'}\n"
        f"  Config file  : {CONFIG_FILE}\n"
        f"  Audio device : {AUDIO_DEVICE_IDX}\n"
        f"  Sample rate  : {SAMPLE_RATE} Hz\n"
        f"  Frequency    : {CFG['FREQUENCY']} MHz\n"
        f"  Whisper model: {WHISPER_MODEL_NAME}\n"
        f"  VAD backend  : {'Silero' if VAD_AVAILABLE else 'RMS energy fallback'}\n"
        f"  VAD threshold: {VAD_THRESHOLD}\n"
        f"  Worker       : {WORKER_URL}\n"
        f"  Log dir      : {LOG_DIR}\n"
        f"{'='*55}"
    )

    refresh_scoring()
    refresh_vocab()
    start_heartbeat_thread()

    consecutive_errors = 0

    while True:
        try:
            audio = record_transmission()
            if audio is not None:
                t = threading.Thread(target=process_clip, args=(audio,), daemon=True)
                t.start()
            consecutive_errors = 0

        except KeyboardInterrupt:
            log.info("Interrupted — shutting down")
            break
        except sd.PortAudioError as e:
            consecutive_errors += 1
            log.error(f"Audio device error ({consecutive_errors}): {e}")
            if not IS_WINDOWS and ("PipeWire" in str(e) or "ALSA" in str(e)):
                log.warning("PipeWire/ALSA error — try: systemctl --user restart pipewire pipewire-pulse")
            if IS_WINDOWS and ("WDM-KS" in str(e) or "Blocking API" in str(e)):
                log.warning("WDM-KS devices cannot be read this way — the listener should auto-switch to WASAPI/MME. If this repeats, set AUDIO_DEVICE to a non-WDM-KS entry.")
            if IS_WINDOWS and ("MME" in str(e) or "WASAPI" in str(e) or "DirectSound" in str(e)):
                log.warning("Windows audio backend error — check the device is not in use, then restart the listener.")
            if consecutive_errors >= 5:
                log.error("Too many errors — sleeping 60s")
                time.sleep(60)
                consecutive_errors = 0
            else:
                time.sleep(5)
        except Exception as e:
            consecutive_errors += 1
            log.error(f"Unexpected error: {e}", exc_info=True)
            time.sleep(5)

if __name__ == "__main__":
    main()
