from flask import Flask, render_template, request, jsonify, send_from_directory, redirect, url_for
import os
import json
import uuid
import hashlib
import hmac
import math
import unicodedata
import asyncio
import threading as _threading
import time as _time
from contextvars import ContextVar
from datetime import datetime, timezone, timedelta
import base64
import logging
import tempfile
import requests
from urllib.parse import urlsplit
from dotenv import load_dotenv

load_dotenv()
load_dotenv('.env.local', override=False)

_EDGE_TTS_STYLE = ContextVar('edge_tts_style', default='general')
try:
    _analytics_offset_minutes = int(os.getenv('ANALYTICS_UTC_OFFSET_MINUTES', '330'))
    if not -840 <= _analytics_offset_minutes <= 840:
        _analytics_offset_minutes = 330
except ValueError:
    _analytics_offset_minutes = 330
ANALYTICS_TZ = timezone(timedelta(minutes=_analytics_offset_minutes))


def analytics_now():
    return datetime.now(ANALYTICS_TZ)

# ─────────────────────────────────────────────
#  TTS Libraries
# ─────────────────────────────────────────────
try:
    import edge_tts
    import edge_tts.communicate

    # 🌟 MONKEY PATCH: Enable Smart Locale & Pure Raw Neural Audio (Zero Robotic Prosody Distortion)
    def _clean_mkssml(tc, escaped_text):
        if isinstance(escaped_text, bytes):
            escaped_text = escaped_text.decode("utf-8")
        parts = tc.voice.split('-')
        voice_lang = f"{parts[0]}-{parts[1]}" if len(parts) >= 2 else "en-US"
        style = _EDGE_TTS_STYLE.get()
        style_name = STYLE_MAP.get(style) if tc.voice in STYLE_CAPABLE_VOICES else None
        body = escaped_text
        if tc.pitch != "+0Hz" or tc.rate != "+0%" or tc.volume != "+0%":
            body = f"<prosody pitch='{tc.pitch}' rate='{tc.rate}' volume='{tc.volume}'>{body}</prosody>"
        if style_name:
            body = f"<mstts:express-as style='{style_name}'>{body}</mstts:express-as>"
        return (
            f"<speak version='1.0' xmlns='http://www.w3.org/2001/10/synthesis' "
            f"xmlns:mstts='https://www.w3.org/2001/mstts' xml:lang='{voice_lang}'>"
            f"<voice name='{tc.voice}'>{body}</voice></speak>"
        )

    edge_tts.communicate.mkssml = _clean_mkssml
    EDGE_AVAILABLE = True
    print("[OK] edge-tts available (Pure Neural Prosody Enabled)")
except ImportError:
    EDGE_AVAILABLE = False
    print("[FAIL] edge-tts not available -> pip install edge-tts")

try:
    from gtts import gTTS
    GTTS_AVAILABLE = True
    print("[OK] gTTS available")
except ImportError:
    GTTS_AVAILABLE = False
    print("[FAIL] gTTS not available")

try:
    import pyttsx3
    PYTTSX3_AVAILABLE = True
except ImportError:
    PYTTSX3_AVAILABLE = False

# ─────────────────────────────────────────────
#  Redis (optional)
# ─────────────────────────────────────────────
try:
    from upstash_redis import Redis
    _redis_url = os.getenv("KV_REST_API_URL")
    _redis_token = os.getenv("KV_REST_API_TOKEN")
    if _redis_url and _redis_token:
        redis = Redis(url=_redis_url, token=_redis_token)
        REDIS_AVAILABLE = True
        print("[OK] Upstash Redis initialized")
    else:
        redis = None
        REDIS_AVAILABLE = False
        print("[INFO] Redis credentials not set, using fast in-memory stats")
except Exception as e:
    redis = None
    REDIS_AVAILABLE = False
    print(f"[WARN] Redis not available: {e}")

# ─────────────────────────────────────────────
#  Flask
# ─────────────────────────────────────────────
app = Flask(__name__)
IS_VERCEL = os.getenv('VERCEL', '').lower() == '1'
MAX_REQUEST_BYTES = 4_200_000 if IS_VERCEL else 12 * 1024 * 1024
MAX_REFERENCE_AUDIO_BYTES = 4_000_000 if IS_VERCEL else 10 * 1024 * 1024
MAX_AUDIO_RESPONSE_BYTES = 3_200_000 if IS_VERCEL else 50 * 1024 * 1024
app.config['MAX_CONTENT_LENGTH'] = MAX_REQUEST_BYTES
logging.basicConfig(level=logging.INFO)
TEMP_FOLDER = tempfile.gettempdir()
os.makedirs(TEMP_FOLDER, exist_ok=True)

@app.after_request
def add_security_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    # SEO: Cache HTML pages 10 min for faster Googlebot crawl
    if response.content_type and 'text/html' in response.content_type:
        if response.status_code == 200 and not response.cache_control.no_store:
            response.headers['Cache-Control'] = 'public, max-age=600, stale-while-revalidate=3600'
    return response


@app.before_request
def reject_cross_origin_mutations():
    """Block browser cross-site form submissions to public generation endpoints."""
    protected_paths = {
        '/generate', '/convert', '/preview-voice',
        '/api/clone-voice', '/clone-voice', '/analytics/visit',
    }
    if request.method != 'POST' or request.path not in protected_paths:
        return None

    origin = request.headers.get('Origin')
    fetch_site = request.headers.get('Sec-Fetch-Site', '').lower()
    if not origin:
        if fetch_site == 'cross-site':
            return jsonify({'error': 'Cross-site requests are not accepted.'}), 403
        return None

    try:
        origin_host = urlsplit(origin).netloc.casefold()
    except ValueError:
        origin_host = ''
    if not origin_host or origin_host != request.host.casefold():
        return jsonify({'error': 'Cross-site requests are not accepted.'}), 403
    return None


try:
    TTS_RATE_LIMIT_PER_MINUTE = int(os.getenv('TTS_RATE_LIMIT_PER_MINUTE', '20'))
except ValueError:
    TTS_RATE_LIMIT_PER_MINUTE = 20
TTS_RATE_LIMIT_PER_MINUTE = max(1, min(TTS_RATE_LIMIT_PER_MINUTE, 1000))
_API_RATE_LIMIT_PATHS = {'/generate', '/convert', '/preview-voice', '/api/clone-voice', '/clone-voice'}
_LOCAL_RATE_BUCKETS = {}
_LOCAL_RATE_LOCK = _threading.Lock()


def _local_rate_count(client_digest, minute_bucket):
    with _LOCAL_RATE_LOCK:
        stale = [key for key in _LOCAL_RATE_BUCKETS if key[1] < minute_bucket - 1]
        for key in stale:
            _LOCAL_RATE_BUCKETS.pop(key, None)
        key = (client_digest, minute_bucket)
        _LOCAL_RATE_BUCKETS[key] = _LOCAL_RATE_BUCKETS.get(key, 0) + 1
        return _LOCAL_RATE_BUCKETS[key]


@app.before_request
def rate_limit_tts_endpoints():
    """Apply a modest per-client cap to provider-backed endpoints."""
    if request.method != 'POST' or request.path not in _API_RATE_LIMIT_PATHS:
        return None

    client_ip = request.remote_addr or 'unknown'
    if IS_VERCEL:
        forwarded_for = request.headers.get('X-Forwarded-For', '')
        if forwarded_for:
            client_ip = forwarded_for.split(',', 1)[0].strip() or client_ip
    client_digest = hashlib.sha256(client_ip.encode('utf-8')).hexdigest()[:24]
    minute_bucket = int(_time.time() // 60)

    if redis:
        key = f"api_rate:{client_digest}:{minute_bucket}"
        try:
            request_count = int(redis.incr(key) or 0)
            if request_count == 1:
                redis.expire(key, 120)
        except Exception as error:
            logging.warning("Redis API rate limit fallback: %s", error)
            request_count = _local_rate_count(client_digest, minute_bucket)
    else:
        request_count = _local_rate_count(client_digest, minute_bucket)

    if request_count > TTS_RATE_LIMIT_PER_MINUTE:
        response = jsonify({'error': 'Too many requests. Please wait a minute and try again.'})
        response.headers['Retry-After'] = str(max(1, 60 - int(_time.time() % 60)))
        return response, 429
    return None

# ─────────────────────────────────────────────
#  Voice Mapping
# ─────────────────────────────────────────────
VOICE_MAPPING = {
    ('en-US','female-1'): 'en-US-AriaNeural',
    ('en-US','female-2'): 'en-US-JennyNeural',
    ('en-US','female-3'): 'en-US-EmmaNeural',
    ('en-US','female-4'): 'en-US-AvaNeural',
    ('en-US','female-5'): 'en-US-MichelleNeural',
    ('en-US','male-1'):   'en-US-GuyNeural',
    ('en-US','male-2'):   'en-US-BrianNeural',
    ('en-US','male-3'):   'en-US-AndrewNeural',
    ('en-US','male-4'):   'en-US-ChristopherNeural',
    ('en-US','male-5'):   'en-US-EricNeural',
    ('en-US','young'):    'en-US-AvaNeural',
    ('en-US','old'):      'en-US-BrianNeural',
    ('en-US','kid-f1'):   'en-US-AnaNeural',
    ('en-US','kid-f2'):   'en-US-JennyNeural',
    ('en-US','kid-m1'):   'en-US-ChristopherNeural',
    ('en-US','kid-m2'):   'en-US-BrianNeural',
    ('en-US','teen-f1'):  'en-US-JennyNeural',
    ('en-US','teen-f2'):  'en-US-AriaNeural',
    ('en-US','teen-m1'):  'en-US-ChristopherNeural',
    ('en-US','teen-m2'):  'en-US-SteffanNeural',
    ('en-US','young-f1'): 'en-US-AriaNeural',
    ('en-US','young-f2'): 'en-US-JennyNeural',
    ('en-US','young-f3'): 'en-US-EmmaNeural',
    ('en-US','young-m1'): 'en-US-GuyNeural',
    ('en-US','young-m2'): 'en-US-RogerNeural',
    ('en-US','young-m3'): 'en-US-SteffanNeural',
    ('en-US','mid-f1'):   'en-US-MichelleNeural',
    ('en-US','mid-f2'):   'en-US-MichelleNeural',
    ('en-US','mid-m1'):   'en-US-EricNeural',
    ('en-US','mid-m2'):   'en-US-BrianNeural',
    ('en-US','senior-f1'):'en-US-MichelleNeural',
    ('en-US','senior-f2'):'en-US-MichelleNeural',
    ('en-US','senior-m1'):'en-US-BrianNeural',
    ('en-US','senior-m2'):'en-US-BrianNeural',
    # ── Expanded 100+ Sound Types (en-US) ──
    ('en-US','normal-f1'):       'en-US-JennyNeural',
    ('en-US','normal-m1'):       'en-US-ChristopherNeural',
    ('en-US','normal-f2'):       'en-US-SaraNeural',
    ('en-US','normal-m2'):       'en-US-EricNeural',
    ('en-US','normal-studio-f1'):'en-US-SoniaNeural',
    ('en-US','normal-studio-m1'):'en-US-RyanNeural',
    ('en-US','normal-casual-f'): 'en-US-AvaNeural',
    ('en-US','normal-casual-m'): 'en-US-AndrewNeural',
    ('en-US','normal-podcast-f'):'en-US-MichelleNeural',
    ('en-US','normal-podcast-m'):'en-US-BrianNeural',
    ('en-US','soft-f1'):         'en-US-AriaNeural',
    ('en-US','soft-m1'):         'en-US-GuyNeural',
    ('en-US','soft-asmr-f1'):    'en-US-JennyNeural',
    ('en-US','soft-asmr-m1'):    'en-US-RogerNeural',
    ('en-US','soft-meditation-f'):'en-US-MichelleNeural',
    ('en-US','soft-meditation-m'):'en-US-BrianNeural',
    ('en-US','soft-lullaby-f'):  'en-US-SoniaNeural',
    ('en-US','soft-counselor-f'):'en-US-EmmaNeural',
    ('en-US','soft-counselor-m'):'en-US-EricNeural',
    ('en-US','soft-silk-f'):     'en-US-SaraNeural',
    ('en-US','soft-velvet-m'):   'en-US-SteffanNeural',
    ('en-US','soft-quiet-f'):    'en-US-AnaNeural',
    ('en-US','soft-quiet-m'):    'en-US-ChristopherNeural',
    ('en-US','hard-trailer-m1'): 'en-US-GuyNeural',
    ('en-US','hard-trailer-f1'): 'en-US-AriaNeural',
    ('en-US','hard-action-m'):   'en-US-ChristopherNeural',
    ('en-US','hard-action-f'):   'en-US-SaraNeural',
    ('en-US','hard-hype-m'):     'en-US-RogerNeural',
    ('en-US','hard-sports-m'):   'en-US-GuyNeural',
    ('en-US','hard-gamer-m'):    'en-US-EricNeural',
    ('en-US','hard-gamer-f'):    'en-US-EmmaNeural',
    ('en-US','hard-commander-m'):'en-US-SteffanNeural',
    ('en-US','hard-heavy-bass'): 'en-US-BrianNeural',
    ('en-US','hard-breaking-f'): 'en-US-JennyNeural',
    ('en-US','hard-breaking-m'): 'en-US-GuyNeural',
    ('en-US','hard-power-orator'):'en-US-RyanNeural',
    ('en-US','emo-cheerful-f'):  'en-US-AriaNeural',
    ('en-US','emo-cheerful-m'):  'en-US-GuyNeural',
    ('en-US','emo-sad-f'):       'en-US-JennyNeural',
    ('en-US','emo-sad-m'):       'en-US-GuyNeural',
    ('en-US','emo-angry-f'):     'en-US-AriaNeural',
    ('en-US','emo-angry-m'):     'en-US-GuyNeural',
    ('en-US','emo-excited-f'):   'en-US-SaraNeural',
    ('en-US','emo-excited-m'):   'en-US-RogerNeural',
    ('en-US','emo-friendly-f'):  'en-US-JennyNeural',
    ('en-US','emo-friendly-m'):  'en-US-GuyNeural',
    ('en-US','emo-empathetic-f'):'en-US-MichelleNeural',
    ('en-US','emo-suspense-f'):  'en-US-EmmaNeural',
    ('en-US','emo-suspense-m'):  'en-US-SteffanNeural',
    ('en-US','emo-hopeful-f'):   'en-US-SoniaNeural',
    ('en-US','news-anchor-f'):   'en-US-AriaNeural',
    ('en-US','news-anchor-m'):   'en-US-GuyNeural',
    ('en-US','news-casual-f'):   'en-US-JennyNeural',
    ('en-US','news-casual-m'):   'en-US-RogerNeural',
    ('en-US','news-formal-f'):   'en-US-AriaNeural',
    ('en-US','news-formal-m'):   'en-US-GuyNeural',
    ('en-US','story-docu-f'):    'en-US-AriaNeural',
    ('en-US','story-docu-m'):    'en-US-GuyNeural',
    ('en-US','story-relaxed-f'): 'en-US-JennyNeural',
    ('en-US','story-relaxed-m'): 'en-US-GuyNeural',
    ('en-US','story-poetry-f'):  'en-US-AriaNeural',
    ('en-US','story-mythic-m'):  'en-US-BrianNeural',
    ('en-US','pro-elearning-f'): 'en-US-EmmaNeural',
    ('en-US','pro-elearning-m'): 'en-US-EricNeural',
    ('en-US','pro-audiobook-f'): 'en-US-SoniaNeural',
    ('en-US','pro-audiobook-m'): 'en-US-RyanNeural',
    ('en-US','pro-commercial-f'):'en-US-SaraNeural',
    ('en-US','pro-commercial-m'):'en-US-RogerNeural',
    ('en-US','pro-assistant-f'): 'en-US-AriaNeural',
    ('en-US','pro-assistant-m'): 'en-US-GuyNeural',
    ('en-US','pro-support-f'):   'en-US-JennyNeural',
    ('en-US','pro-ivr-f'):       'en-US-MichelleNeural',
    ('en-US','pro-presentation'):'en-US-ChristopherNeural',
    ('en-US','pro-motivation-m'):'en-US-SteffanNeural',
    ('en-US','char-anime-f'):    'en-US-AvaNeural',
    ('en-US','char-anime-hero'): 'en-US-ChristopherNeural',
    ('en-US','char-robot-ai'):   'en-US-EmmaNeural',
    ('en-US','char-cyborg-m'):   'en-US-SteffanNeural',
    ('en-US','char-chipmunk'):   'en-US-AnaNeural',
    ('en-US','char-giant-deep'): 'en-US-BrianNeural',
    ('en-US','char-pirate-m'):   'en-US-GuyNeural',
    ('en-US','char-wizard-m'):   'en-US-BrianNeural',
    ('en-US','char-villain-m'):  'en-US-SteffanNeural',
    ('en-US','char-fairy-f'):    'en-US-AnaNeural',
    ('en-US','char-detective'):  'en-US-EricNeural',
    ('en-US','char-royal-f'):    'en-US-MichelleNeural',
    ('en-US','kid-toddler-f'):   'en-US-AnaNeural',
    ('en-US','kid-toddler-m'):   'en-US-ChristopherNeural',
    ('en-US','teen-gamer-f'):    'en-US-SaraNeural',
    ('en-US','senior-wise-f'):   'en-US-JennyNeural',
    ('en-US','senior-wise-m'):   'en-US-GuyNeural',
    ('en-US','senior-professor'):'en-US-SteffanNeural',
    ('en-GB','female-1'): 'en-GB-SoniaNeural',
    ('en-GB','female-2'): 'en-GB-LibbyNeural',
    ('en-GB','female-3'): 'en-GB-MaisieNeural',
    ('en-GB','female-4'): 'en-US-AvaMultilingualNeural',
    ('en-GB','female-5'): 'en-US-EmmaMultilingualNeural',
    ('en-GB','male-1'):   'en-GB-RyanNeural',
    ('en-GB','male-2'):   'en-GB-ThomasNeural',
    ('en-GB','male-3'):   'en-AU-WilliamMultilingualNeural',
    ('en-GB','male-4'):   'en-US-AndrewMultilingualNeural',
    ('en-GB','male-5'):   'en-US-BrianMultilingualNeural',
    ('en-AU','female-1'): 'en-AU-NatashaNeural',
    ('en-AU','male-1'):   'en-AU-WilliamMultilingualNeural',
    ('en-IN','female-1'): 'en-IN-NeerjaExpressiveNeural',
    ('en-IN','female-2'): 'en-IN-NeerjaNeural',
    ('en-IN','female-3'): 'en-US-AvaMultilingualNeural',
    ('en-IN','female-4'): 'en-US-EmmaMultilingualNeural',
    ('en-IN','female-5'): 'hi-IN-SwaraNeural',
    ('en-IN','male-1'):   'en-IN-PrabhatNeural',
    ('en-IN','male-2'):   'en-US-AndrewMultilingualNeural',
    ('en-IN','male-3'):   'en-US-BrianMultilingualNeural',
    ('en-IN','male-4'):   'en-AU-WilliamMultilingualNeural',
    ('en-IN','male-5'):   'hi-IN-MadhurNeural',
    ('en-CA','female-1'): 'en-CA-ClaraNeural',
    ('en-CA','male-1'):   'en-CA-LiamNeural',
    ('en-NG','female-1'): 'en-NG-EzinneNeural',
    ('en-NG','male-1'):   'en-NG-AbeoNeural',
    ('en-ZA','female-1'): 'en-ZA-LeahNeural',
    ('en-ZA','male-1'):   'en-ZA-LukeNeural',
    ('hi-IN','female-1'): 'hi-IN-SwaraNeural',
    ('hi-IN','female-2'): 'en-US-AvaMultilingualNeural',
    ('hi-IN','female-3'): 'en-US-EmmaMultilingualNeural',
    ('hi-IN','female-4'): 'mr-IN-AarohiNeural',
    ('hi-IN','female-5'): 'fr-FR-VivienneMultilingualNeural',
    ('hi-IN','male-1'):   'hi-IN-MadhurNeural',
    ('hi-IN','male-2'):   'en-US-AndrewMultilingualNeural',
    ('hi-IN','male-3'):   'en-US-BrianMultilingualNeural',
    ('hi-IN','male-4'):   'mr-IN-ManoharNeural',
    ('hi-IN','male-5'):   'en-AU-WilliamMultilingualNeural',
    ('hi-IN','young'):    'hi-IN-SwaraNeural',
    ('hi-IN','old'):      'hi-IN-MadhurNeural',
    ('hi-IN','kid-f1'):   'hi-IN-SwaraNeural',
    ('hi-IN','kid-f2'):   'hi-IN-SwaraNeural',
    ('hi-IN','kid-m1'):   'hi-IN-MadhurNeural',
    ('hi-IN','kid-m2'):   'hi-IN-MadhurNeural',
    ('hi-IN','teen-f1'):  'hi-IN-SwaraNeural',
    ('hi-IN','teen-f2'):  'hi-IN-SwaraNeural',
    ('hi-IN','teen-m1'):  'hi-IN-MadhurNeural',
    ('hi-IN','teen-m2'):  'hi-IN-MadhurNeural',
    ('hi-IN','young-f1'): 'hi-IN-SwaraNeural',
    ('hi-IN','young-f2'): 'hi-IN-SwaraNeural',
    ('hi-IN','young-f3'): 'hi-IN-SwaraNeural',
    ('hi-IN','young-m1'): 'hi-IN-MadhurNeural',
    ('hi-IN','young-m2'): 'hi-IN-MadhurNeural',
    ('hi-IN','young-m3'): 'hi-IN-MadhurNeural',
    ('hi-IN','mid-f1'):   'hi-IN-SwaraNeural',
    ('hi-IN','mid-f2'):   'hi-IN-SwaraNeural',
    ('hi-IN','mid-m1'):   'hi-IN-MadhurNeural',
    ('hi-IN','mid-m2'):   'hi-IN-MadhurNeural',
    ('hi-IN','senior-f1'):'hi-IN-SwaraNeural',
    ('hi-IN','senior-f2'):'hi-IN-SwaraNeural',
    ('hi-IN','senior-m1'):'hi-IN-MadhurNeural',
    ('hi-IN','senior-m2'):'hi-IN-MadhurNeural',
    # ── Expanded 100+ Sound Types (hi-IN) ──
    ('hi-IN','normal-f1'):       'hi-IN-SwaraNeural',
    ('hi-IN','normal-m1'):       'hi-IN-MadhurNeural',
    ('hi-IN','normal-f2'):       'hi-IN-SwaraNeural',
    ('hi-IN','normal-m2'):       'hi-IN-MadhurNeural',
    ('hi-IN','normal-studio-f1'):'hi-IN-SwaraNeural',
    ('hi-IN','normal-studio-m1'):'hi-IN-MadhurNeural',
    ('hi-IN','normal-casual-f'): 'hi-IN-SwaraNeural',
    ('hi-IN','normal-casual-m'): 'hi-IN-MadhurNeural',
    ('hi-IN','normal-podcast-f'):'hi-IN-SwaraNeural',
    ('hi-IN','normal-podcast-m'):'hi-IN-MadhurNeural',
    ('hi-IN','soft-f1'):         'hi-IN-SwaraNeural',
    ('hi-IN','soft-m1'):         'hi-IN-MadhurNeural',
    ('hi-IN','soft-asmr-f1'):    'hi-IN-SwaraNeural',
    ('hi-IN','soft-asmr-m1'):    'hi-IN-MadhurNeural',
    ('hi-IN','soft-meditation-f'):'hi-IN-SwaraNeural',
    ('hi-IN','soft-meditation-m'):'hi-IN-MadhurNeural',
    ('hi-IN','soft-lullaby-f'):  'hi-IN-SwaraNeural',
    ('hi-IN','soft-counselor-f'):'hi-IN-SwaraNeural',
    ('hi-IN','soft-counselor-m'):'hi-IN-MadhurNeural',
    ('hi-IN','soft-silk-f'):     'hi-IN-SwaraNeural',
    ('hi-IN','soft-velvet-m'):   'hi-IN-MadhurNeural',
    ('hi-IN','soft-quiet-f'):    'hi-IN-SwaraNeural',
    ('hi-IN','soft-quiet-m'):    'hi-IN-MadhurNeural',
    ('hi-IN','hard-trailer-m1'): 'hi-IN-MadhurNeural',
    ('hi-IN','hard-trailer-f1'): 'hi-IN-SwaraNeural',
    ('hi-IN','hard-action-m'):   'hi-IN-MadhurNeural',
    ('hi-IN','hard-action-f'):   'hi-IN-SwaraNeural',
    ('hi-IN','hard-hype-m'):     'hi-IN-MadhurNeural',
    ('hi-IN','hard-sports-m'):   'hi-IN-MadhurNeural',
    ('hi-IN','hard-gamer-m'):    'hi-IN-MadhurNeural',
    ('hi-IN','hard-gamer-f'):    'hi-IN-SwaraNeural',
    ('hi-IN','hard-commander-m'):'hi-IN-MadhurNeural',
    ('hi-IN','hard-heavy-bass'): 'hi-IN-MadhurNeural',
    ('hi-IN','hard-breaking-f'): 'hi-IN-SwaraNeural',
    ('hi-IN','hard-breaking-m'): 'hi-IN-MadhurNeural',
    ('hi-IN','hard-power-orator'):'hi-IN-MadhurNeural',
    ('hi-IN','emo-cheerful-f'):  'hi-IN-SwaraNeural',
    ('hi-IN','emo-cheerful-m'):  'hi-IN-MadhurNeural',
    ('hi-IN','emo-sad-f'):       'hi-IN-SwaraNeural',
    ('hi-IN','emo-sad-m'):       'hi-IN-MadhurNeural',
    ('hi-IN','emo-angry-f'):     'hi-IN-SwaraNeural',
    ('hi-IN','emo-angry-m'):     'hi-IN-MadhurNeural',
    ('hi-IN','emo-excited-f'):   'hi-IN-SwaraNeural',
    ('hi-IN','emo-excited-m'):   'hi-IN-MadhurNeural',
    ('hi-IN','emo-friendly-f'):  'hi-IN-SwaraNeural',
    ('hi-IN','emo-friendly-m'):  'hi-IN-MadhurNeural',
    ('hi-IN','emo-empathetic-f'):'hi-IN-SwaraNeural',
    ('hi-IN','emo-suspense-f'):  'hi-IN-SwaraNeural',
    ('hi-IN','emo-suspense-m'):  'hi-IN-MadhurNeural',
    ('hi-IN','emo-hopeful-f'):   'hi-IN-SwaraNeural',
    ('hi-IN','news-anchor-f'):   'hi-IN-SwaraNeural',
    ('hi-IN','news-anchor-m'):   'hi-IN-MadhurNeural',
    ('hi-IN','news-casual-f'):   'hi-IN-SwaraNeural',
    ('hi-IN','news-casual-m'):   'hi-IN-MadhurNeural',
    ('hi-IN','news-formal-f'):   'hi-IN-SwaraNeural',
    ('hi-IN','news-formal-m'):   'hi-IN-MadhurNeural',
    ('hi-IN','story-docu-f'):    'hi-IN-SwaraNeural',
    ('hi-IN','story-docu-m'):    'hi-IN-MadhurNeural',
    ('hi-IN','story-relaxed-f'): 'hi-IN-SwaraNeural',
    ('hi-IN','story-relaxed-m'): 'hi-IN-MadhurNeural',
    ('hi-IN','story-poetry-f'):  'hi-IN-SwaraNeural',
    ('hi-IN','story-mythic-m'):  'hi-IN-MadhurNeural',
    ('hi-IN','pro-elearning-f'): 'hi-IN-SwaraNeural',
    ('hi-IN','pro-elearning-m'): 'hi-IN-MadhurNeural',
    ('hi-IN','pro-audiobook-f'): 'hi-IN-SwaraNeural',
    ('hi-IN','pro-audiobook-m'): 'hi-IN-MadhurNeural',
    ('hi-IN','pro-commercial-f'):'hi-IN-SwaraNeural',
    ('hi-IN','pro-commercial-m'):'hi-IN-MadhurNeural',
    ('hi-IN','pro-assistant-f'): 'hi-IN-SwaraNeural',
    ('hi-IN','pro-assistant-m'): 'hi-IN-MadhurNeural',
    ('hi-IN','pro-support-f'):   'hi-IN-SwaraNeural',
    ('hi-IN','pro-ivr-f'):       'hi-IN-SwaraNeural',
    ('hi-IN','pro-presentation'):'hi-IN-MadhurNeural',
    ('hi-IN','pro-motivation-m'):'hi-IN-MadhurNeural',
    ('hi-IN','char-anime-f'):    'hi-IN-SwaraNeural',
    ('hi-IN','char-anime-hero'): 'hi-IN-MadhurNeural',
    ('hi-IN','char-robot-ai'):   'hi-IN-SwaraNeural',
    ('hi-IN','char-cyborg-m'):   'hi-IN-MadhurNeural',
    ('hi-IN','char-chipmunk'):   'hi-IN-SwaraNeural',
    ('hi-IN','char-giant-deep'): 'hi-IN-MadhurNeural',
    ('hi-IN','char-pirate-m'):   'hi-IN-MadhurNeural',
    ('hi-IN','char-wizard-m'):   'hi-IN-MadhurNeural',
    ('hi-IN','char-villain-m'):  'hi-IN-MadhurNeural',
    ('hi-IN','char-fairy-f'):    'hi-IN-SwaraNeural',
    ('hi-IN','char-detective'):  'hi-IN-MadhurNeural',
    ('hi-IN','char-royal-f'):    'hi-IN-SwaraNeural',
    ('hi-IN','kid-toddler-f'):   'hi-IN-SwaraNeural',
    ('hi-IN','kid-toddler-m'):   'hi-IN-MadhurNeural',
    ('hi-IN','teen-gamer-f'):    'hi-IN-SwaraNeural',
    ('hi-IN','senior-wise-f'):   'hi-IN-SwaraNeural',
    ('hi-IN','senior-wise-m'):   'hi-IN-MadhurNeural',
    ('hi-IN','senior-professor'):'hi-IN-MadhurNeural',
    ('mr-IN','female-1'): 'mr-IN-AarohiNeural',
    ('mr-IN','female-2'): 'hi-IN-SwaraNeural',
    ('mr-IN','female-3'): 'en-US-AvaMultilingualNeural',
    ('mr-IN','female-4'): 'en-US-EmmaMultilingualNeural',
    ('mr-IN','female-5'): 'fr-FR-VivienneMultilingualNeural',
    ('mr-IN','male-1'):   'mr-IN-ManoharNeural',
    ('mr-IN','male-2'):   'hi-IN-MadhurNeural',
    ('mr-IN','male-3'):   'en-US-AndrewMultilingualNeural',
    ('mr-IN','male-4'):   'en-US-BrianMultilingualNeural',
    ('mr-IN','male-5'):   'en-AU-WilliamMultilingualNeural',
    ('mr-IN','young'):    'mr-IN-AarohiNeural',
    ('mr-IN','old'):      'mr-IN-ManoharNeural',
    ('mr-IN','kid-f1'):   'mr-IN-AarohiNeural',
    ('mr-IN','kid-f2'):   'mr-IN-AarohiNeural',
    ('mr-IN','kid-m1'):   'mr-IN-ManoharNeural',
    ('mr-IN','kid-m2'):   'mr-IN-ManoharNeural',
    ('mr-IN','teen-f1'):  'mr-IN-AarohiNeural',
    ('mr-IN','teen-f2'):  'mr-IN-AarohiNeural',
    ('mr-IN','teen-m1'):  'mr-IN-ManoharNeural',
    ('mr-IN','teen-m2'):  'mr-IN-ManoharNeural',
    ('mr-IN','young-f1'): 'mr-IN-AarohiNeural',
    ('mr-IN','young-f2'): 'mr-IN-AarohiNeural',
    ('mr-IN','young-f3'): 'mr-IN-AarohiNeural',
    ('mr-IN','young-m1'): 'mr-IN-ManoharNeural',
    ('mr-IN','young-m2'): 'mr-IN-ManoharNeural',
    ('mr-IN','young-m3'): 'mr-IN-ManoharNeural',
    ('mr-IN','mid-f1'):   'mr-IN-AarohiNeural',
    ('mr-IN','mid-f2'):   'mr-IN-AarohiNeural',
    ('mr-IN','mid-m1'):   'mr-IN-ManoharNeural',
    ('mr-IN','mid-m2'):   'mr-IN-ManoharNeural',
    ('mr-IN','senior-f1'):'mr-IN-AarohiNeural',
    ('mr-IN','senior-f2'):'mr-IN-AarohiNeural',
    ('mr-IN','senior-m1'):'mr-IN-ManoharNeural',
    ('mr-IN','senior-m2'):'mr-IN-ManoharNeural',
    ('gu-IN','female-1'): 'gu-IN-DhwaniNeural',
    ('gu-IN','male-1'):   'gu-IN-NiranjanNeural',
    ('bn-IN','female-1'): 'bn-IN-TanishaaNeural',
    ('bn-IN','male-1'):   'bn-IN-BashkarNeural',
    ('bn-BD','female-1'): 'bn-BD-NabanitaNeural',
    ('bn-BD','male-1'):   'bn-BD-PradeepNeural',
    ('ta-IN','female-1'): 'ta-IN-PallaviNeural',
    ('ta-IN','male-1'):   'ta-IN-ValluvarNeural',
    ('te-IN','female-1'): 'te-IN-ShrutiNeural',
    ('te-IN','male-1'):   'te-IN-MohanNeural',
    ('kn-IN','female-1'): 'kn-IN-SapnaNeural',
    ('kn-IN','male-1'):   'kn-IN-GaganNeural',
    ('ml-IN','female-1'): 'ml-IN-SobhanaNeural',
    ('ml-IN','male-1'):   'ml-IN-MidhunNeural',
    ('pa-IN','female-1'): 'hi-IN-SwaraNeural',
    ('pa-IN','male-1'):   'hi-IN-MadhurNeural',
    ('or-IN','female-1'): 'hi-IN-SwaraNeural',
    ('or-IN','male-1'):   'hi-IN-MadhurNeural',
    ('ur-PK','female-1'): 'ur-PK-UzmaNeural',
    ('ur-PK','male-1'):   'ur-PK-AsadNeural',
    ('si-LK','female-1'): 'si-LK-ThiliniNeural',
    ('si-LK','male-1'):   'si-LK-SameeraNeural',
    ('ne-NP','female-1'): 'ne-NP-HemkalaNeural',
    ('ne-NP','male-1'):   'ne-NP-SagarNeural',
    ('es-ES','female-1'): 'es-ES-ElviraNeural',
    ('es-ES','male-1'):   'es-ES-AlvaroNeural',
    ('es-MX','female-1'): 'es-MX-DaliaNeural',
    ('es-MX','male-1'):   'es-MX-JorgeNeural',
    ('es-AR','female-1'): 'es-AR-ElenaNeural',
    ('es-AR','male-1'):   'es-AR-TomasNeural',
    ('es-CO','female-1'): 'es-CO-SalomeNeural',
    ('es-CO','male-1'):   'es-CO-GonzaloNeural',
    ('es-US','female-1'): 'es-US-PalomaNeural',
    ('es-US','male-1'):   'es-US-AlonsoNeural',
    ('fr-FR','female-1'): 'fr-FR-DeniseNeural',
    ('fr-FR','male-1'):   'fr-FR-HenriNeural',
    ('fr-CA','female-1'): 'fr-CA-SylvieNeural',
    ('fr-CA','male-1'):   'fr-CA-JeanNeural',
    ('de-DE','female-1'): 'de-DE-KatjaNeural',
    ('de-DE','male-1'):   'de-DE-ConradNeural',
    ('de-AT','female-1'): 'de-AT-IngridNeural',
    ('de-AT','male-1'):   'de-AT-JonasNeural',
    ('it-IT','female-1'): 'it-IT-ElsaNeural',
    ('it-IT','male-1'):   'it-IT-DiegoNeural',
    ('pt-BR','female-1'): 'pt-BR-FranciscaNeural',
    ('pt-BR','male-1'):   'pt-BR-AntonioNeural',
    ('pt-PT','female-1'): 'pt-PT-RaquelNeural',
    ('pt-PT','male-1'):   'pt-PT-DuarteNeural',
    ('nl-NL','female-1'): 'nl-NL-ColetteNeural',
    ('nl-NL','male-1'):   'nl-NL-MaartenNeural',
    ('sv-SE','female-1'): 'sv-SE-SofieNeural',
    ('sv-SE','male-1'):   'sv-SE-MattiasNeural',
    ('nb-NO','female-1'): 'nb-NO-PernilleNeural',
    ('nb-NO','male-1'):   'nb-NO-FinnNeural',
    ('da-DK','female-1'): 'da-DK-ChristelNeural',
    ('da-DK','male-1'):   'da-DK-JeppeNeural',
    ('fi-FI','female-1'): 'fi-FI-NooraNeural',
    ('fi-FI','male-1'):   'fi-FI-HarriNeural',
    ('pl-PL','female-1'): 'pl-PL-ZofiaNeural',
    ('pl-PL','male-1'):   'pl-PL-MarekNeural',
    ('cs-CZ','female-1'): 'cs-CZ-VlastaNeural',
    ('cs-CZ','male-1'):   'cs-CZ-AntoninNeural',
    ('sk-SK','female-1'): 'sk-SK-ViktoriaNeural',
    ('sk-SK','male-1'):   'sk-SK-LukasNeural',
    ('hu-HU','female-1'): 'hu-HU-NoemiNeural',
    ('hu-HU','male-1'):   'hu-HU-TamasNeural',
    ('ro-RO','female-1'): 'ro-RO-AlinaNeural',
    ('ro-RO','male-1'):   'ro-RO-EmilNeural',
    ('ru-RU','female-1'): 'ru-RU-SvetlanaNeural',
    ('ru-RU','male-1'):   'ru-RU-DmitryNeural',
    ('uk-UA','female-1'): 'uk-UA-PolinaNeural',
    ('uk-UA','male-1'):   'uk-UA-OstapNeural',
    ('el-GR','female-1'): 'el-GR-AthinaNeural',
    ('el-GR','male-1'):   'el-GR-NestorasNeural',
    ('bg-BG','female-1'): 'bg-BG-KalinaNeural',
    ('bg-BG','male-1'):   'bg-BG-BorislavNeural',
    ('hr-HR','female-1'): 'hr-HR-GabrijelaNeural',
    ('hr-HR','male-1'):   'hr-HR-SreckoNeural',
    ('tr-TR','female-1'): 'tr-TR-EmelNeural',
    ('tr-TR','male-1'):   'tr-TR-AhmetNeural',
    ('ja-JP','female-1'): 'ja-JP-NanamiNeural',
    ('ja-JP','male-1'):   'ja-JP-KeitaNeural',
    ('ja-JP','young'):    'ja-JP-NanamiNeural',
    ('zh-CN','female-1'): 'zh-CN-XiaoxiaoNeural',
    ('zh-CN','male-1'):   'zh-CN-YunxiNeural',
    ('zh-CN','young'):    'zh-CN-XiaoyiNeural',
    ('zh-TW','female-1'): 'zh-TW-HsiaoChenNeural',
    ('zh-TW','male-1'):   'zh-TW-YunJheNeural',
    ('zh-HK','female-1'): 'zh-HK-HiuMaanNeural',
    ('zh-HK','male-1'):   'zh-HK-WanLungNeural',
    ('ko-KR','female-1'): 'ko-KR-SunHiNeural',
    ('ko-KR','male-1'):   'ko-KR-InJoonNeural',
    ('vi-VN','female-1'): 'vi-VN-HoaiMyNeural',
    ('vi-VN','male-1'):   'vi-VN-NamMinhNeural',
    ('th-TH','female-1'): 'th-TH-PremwadeeNeural',
    ('th-TH','male-1'):   'th-TH-NiwatNeural',
    ('id-ID','female-1'): 'id-ID-GadisNeural',
    ('id-ID','male-1'):   'id-ID-ArdiNeural',
    ('ms-MY','female-1'): 'ms-MY-YasminNeural',
    ('ms-MY','male-1'):   'ms-MY-OsmanNeural',
    ('ar-SA','female-1'): 'ar-SA-ZariyahNeural',
    ('ar-SA','male-1'):   'ar-SA-HamedNeural',
    ('ar-EG','female-1'): 'ar-EG-SalmaNeural',
    ('ar-EG','male-1'):   'ar-EG-ShakirNeural',
    ('fa-IR','female-1'): 'fa-IR-DilaraNeural',
    ('fa-IR','male-1'):   'fa-IR-FaridNeural',
    ('he-IL','female-1'): 'he-IL-HilaNeural',
    ('he-IL','male-1'):   'he-IL-AvriNeural',
    ('ka-GE','female-1'): 'ka-GE-EkaNeural',
    ('ka-GE','male-1'):   'ka-GE-GiorgiNeural',
    ('sw-KE','female-1'): 'sw-KE-ZuriNeural',
    ('sw-KE','male-1'):   'sw-KE-RafikiNeural',
    ('am-ET','female-1'): 'am-ET-MekdesNeural',
    ('am-ET','male-1'):   'am-ET-AmehaNeural',
    ('zu-ZA','female-1'): 'zu-ZA-ThandoNeural',
    ('zu-ZA','male-1'):   'zu-ZA-ThembaNeural',
    ('af-ZA','female-1'): 'af-ZA-AdriNeural',
    ('af-ZA','male-1'):   'af-ZA-WillemNeural',
    ('fil-PH','female-1'):'fil-PH-BlessicaNeural',
    ('fil-PH','male-1'):  'fil-PH-AngeloNeural',
}

# ============================================================
#  COMPLETE 104-LANGUAGE NEURAL VOICE CATALOG (Edge-TTS Certified)
#  Guarantees 100% correct native Male and Female neural voices for all 104 languages
# ============================================================
COMPLETE_VOICE_CATALOG = {
    'hi-IN': {'name': 'Hindi', 'primary_female': 'hi-IN-SwaraNeural', 'primary_male': 'hi-IN-MadhurNeural', 'females': ["hi-IN-SwaraNeural", "en-US-AvaMultilingualNeural", "en-US-EmmaMultilingualNeural", "mr-IN-AarohiNeural", "fr-FR-VivienneMultilingualNeural"], 'males': ["hi-IN-MadhurNeural", "en-US-AndrewMultilingualNeural", "en-US-BrianMultilingualNeural", "mr-IN-ManoharNeural", "en-AU-WilliamMultilingualNeural"]},
    'mr-IN': {'name': 'Marathi', 'primary_female': 'mr-IN-AarohiNeural', 'primary_male': 'mr-IN-ManoharNeural', 'females': ["mr-IN-AarohiNeural"], 'males': ["mr-IN-ManoharNeural"]},
    'gu-IN': {'name': 'Gujarati', 'primary_female': 'gu-IN-DhwaniNeural', 'primary_male': 'gu-IN-NiranjanNeural', 'females': ["gu-IN-DhwaniNeural"], 'males': ["gu-IN-NiranjanNeural"]},
    'ta-IN': {'name': 'Tamil', 'primary_female': 'ta-IN-PallaviNeural', 'primary_male': 'ta-IN-ValluvarNeural', 'females': ["ta-IN-PallaviNeural"], 'males': ["ta-IN-ValluvarNeural"]},
    'te-IN': {'name': 'Telugu', 'primary_female': 'te-IN-ShrutiNeural', 'primary_male': 'te-IN-MohanNeural', 'females': ["te-IN-ShrutiNeural"], 'males': ["te-IN-MohanNeural"]},
    'kn-IN': {'name': 'Kannada', 'primary_female': 'kn-IN-SapnaNeural', 'primary_male': 'kn-IN-GaganNeural', 'females': ["kn-IN-SapnaNeural"], 'males': ["kn-IN-GaganNeural"]},
    'ml-IN': {'name': 'Malayalam', 'primary_female': 'ml-IN-SobhanaNeural', 'primary_male': 'ml-IN-MidhunNeural', 'females': ["ml-IN-SobhanaNeural"], 'males': ["ml-IN-MidhunNeural"]},
    'bn-IN': {'name': 'Bengali', 'primary_female': 'bn-IN-TanishaaNeural', 'primary_male': 'bn-IN-BashkarNeural', 'females': ["bn-IN-TanishaaNeural"], 'males': ["bn-IN-BashkarNeural"]},
    'pa-IN': {'name': 'Punjabi', 'primary_female': 'hi-IN-SwaraNeural', 'primary_male': 'hi-IN-MadhurNeural', 'females': ["hi-IN-SwaraNeural"], 'males': ["hi-IN-MadhurNeural"], 'gtts': 'pa'},
    'or-IN': {'name': 'Odia', 'primary_female': 'hi-IN-SwaraNeural', 'primary_male': 'hi-IN-MadhurNeural', 'females': ["hi-IN-SwaraNeural"], 'males': ["hi-IN-MadhurNeural"], 'gtts': 'hi'},
    'bn-BD': {'name': 'Bengali', 'primary_female': 'bn-BD-NabanitaNeural', 'primary_male': 'bn-BD-PradeepNeural', 'females': ["bn-BD-NabanitaNeural"], 'males': ["bn-BD-PradeepNeural"]},
    'ur-PK': {'name': 'Urdu', 'primary_female': 'ur-PK-UzmaNeural', 'primary_male': 'ur-PK-AsadNeural', 'females': ["ur-PK-UzmaNeural"], 'males': ["ur-PK-AsadNeural"]},
    'ne-NP': {'name': 'Nepali', 'primary_female': 'ne-NP-HemkalaNeural', 'primary_male': 'ne-NP-SagarNeural', 'females': ["ne-NP-HemkalaNeural"], 'males': ["ne-NP-SagarNeural"]},
    'si-LK': {'name': 'Sinhala', 'primary_female': 'si-LK-ThiliniNeural', 'primary_male': 'si-LK-SameeraNeural', 'females': ["si-LK-ThiliniNeural"], 'males': ["si-LK-SameeraNeural"]},
    'en-US': {'name': 'English', 'primary_female': 'en-US-AriaNeural', 'primary_male': 'en-US-GuyNeural', 'females': ["en-US-AriaNeural", "en-US-JennyNeural", "en-US-EmmaNeural", "en-US-AvaNeural", "en-US-MichelleNeural"], 'males': ["en-US-GuyNeural", "en-US-BrianNeural", "en-US-AndrewNeural", "en-US-ChristopherNeural", "en-US-EricNeural"]},
    'en-GB': {'name': 'English', 'primary_female': 'en-GB-LibbyNeural', 'primary_male': 'en-GB-RyanNeural', 'females': ["en-GB-LibbyNeural", "en-GB-MaisieNeural", "en-GB-SoniaNeural"], 'males': ["en-GB-RyanNeural", "en-GB-ThomasNeural"]},
    'en-AU': {'name': 'English', 'primary_female': 'en-AU-NatashaNeural', 'primary_male': 'en-AU-WilliamMultilingualNeural', 'females': ["en-AU-NatashaNeural"], 'males': ["en-AU-WilliamMultilingualNeural"]},
    'en-IN': {'name': 'English', 'primary_female': 'en-IN-NeerjaExpressiveNeural', 'primary_male': 'en-IN-PrabhatNeural', 'females': ["en-IN-NeerjaExpressiveNeural", "en-IN-NeerjaNeural"], 'males': ["en-IN-PrabhatNeural"]},
    'en-CA': {'name': 'English', 'primary_female': 'en-CA-ClaraNeural', 'primary_male': 'en-CA-LiamNeural', 'females': ["en-CA-ClaraNeural"], 'males': ["en-CA-LiamNeural"]},
    'en-ZA': {'name': 'English', 'primary_female': 'en-ZA-LeahNeural', 'primary_male': 'en-ZA-LukeNeural', 'females': ["en-ZA-LeahNeural"], 'males': ["en-ZA-LukeNeural"]},
    'en-NG': {'name': 'English', 'primary_female': 'en-NG-EzinneNeural', 'primary_male': 'en-NG-AbeoNeural', 'females': ["en-NG-EzinneNeural"], 'males': ["en-NG-AbeoNeural"]},
    'es-ES': {'name': 'Spanish', 'primary_female': 'es-ES-XimenaNeural', 'primary_male': 'es-ES-AlvaroNeural', 'females': ["es-ES-XimenaNeural", "es-ES-ElviraNeural"], 'males': ["es-ES-AlvaroNeural"]},
    'es-MX': {'name': 'Spanish', 'primary_female': 'es-MX-DaliaNeural', 'primary_male': 'es-MX-JorgeNeural', 'females': ["es-MX-DaliaNeural"], 'males': ["es-MX-JorgeNeural"]},
    'es-AR': {'name': 'Spanish', 'primary_female': 'es-AR-ElenaNeural', 'primary_male': 'es-AR-TomasNeural', 'females': ["es-AR-ElenaNeural"], 'males': ["es-AR-TomasNeural"]},
    'es-CO': {'name': 'Spanish', 'primary_female': 'es-CO-SalomeNeural', 'primary_male': 'es-CO-GonzaloNeural', 'females': ["es-CO-SalomeNeural"], 'males': ["es-CO-GonzaloNeural"]},
    'es-US': {'name': 'Spanish', 'primary_female': 'es-US-PalomaNeural', 'primary_male': 'es-US-AlonsoNeural', 'females': ["es-US-PalomaNeural"], 'males': ["es-US-AlonsoNeural"]},
    'fr-FR': {'name': 'French', 'primary_female': 'fr-FR-VivienneMultilingualNeural', 'primary_male': 'fr-FR-RemyMultilingualNeural', 'females': ["fr-FR-VivienneMultilingualNeural", "fr-FR-DeniseNeural", "fr-FR-EloiseNeural"], 'males': ["fr-FR-RemyMultilingualNeural", "fr-FR-HenriNeural"]},
    'fr-CA': {'name': 'French', 'primary_female': 'fr-CA-SylvieNeural', 'primary_male': 'fr-CA-ThierryNeural', 'females': ["fr-CA-SylvieNeural"], 'males': ["fr-CA-ThierryNeural", "fr-CA-AntoineNeural", "fr-CA-JeanNeural"]},
    'de-DE': {'name': 'German', 'primary_female': 'de-DE-SeraphinaMultilingualNeural', 'primary_male': 'de-DE-FlorianMultilingualNeural', 'females': ["de-DE-SeraphinaMultilingualNeural", "de-DE-AmalaNeural", "de-DE-KatjaNeural"], 'males': ["de-DE-FlorianMultilingualNeural", "de-DE-ConradNeural", "de-DE-KillianNeural"]},
    'de-AT': {'name': 'German', 'primary_female': 'de-AT-IngridNeural', 'primary_male': 'de-AT-JonasNeural', 'females': ["de-AT-IngridNeural"], 'males': ["de-AT-JonasNeural"]},
    'it-IT': {'name': 'Italian', 'primary_female': 'it-IT-ElsaNeural', 'primary_male': 'it-IT-GiuseppeMultilingualNeural', 'females': ["it-IT-ElsaNeural", "it-IT-IsabellaNeural"], 'males': ["it-IT-GiuseppeMultilingualNeural", "it-IT-DiegoNeural"]},
    'pt-BR': {'name': 'Portuguese', 'primary_female': 'pt-BR-ThalitaMultilingualNeural', 'primary_male': 'pt-BR-AntonioNeural', 'females': ["pt-BR-ThalitaMultilingualNeural", "pt-BR-FranciscaNeural"], 'males': ["pt-BR-AntonioNeural"]},
    'pt-PT': {'name': 'Portuguese', 'primary_female': 'pt-PT-RaquelNeural', 'primary_male': 'pt-PT-DuarteNeural', 'females': ["pt-PT-RaquelNeural"], 'males': ["pt-PT-DuarteNeural"]},
    'nl-NL': {'name': 'Dutch', 'primary_female': 'nl-NL-ColetteNeural', 'primary_male': 'nl-NL-MaartenNeural', 'females': ["nl-NL-ColetteNeural", "nl-NL-FennaNeural"], 'males': ["nl-NL-MaartenNeural"]},
    'sv-SE': {'name': 'Swedish', 'primary_female': 'sv-SE-SofieNeural', 'primary_male': 'sv-SE-MattiasNeural', 'females': ["sv-SE-SofieNeural"], 'males': ["sv-SE-MattiasNeural"]},
    'nb-NO': {'name': 'Norwegian', 'primary_female': 'nb-NO-PernilleNeural', 'primary_male': 'nb-NO-FinnNeural', 'females': ["nb-NO-PernilleNeural"], 'males': ["nb-NO-FinnNeural"]},
    'da-DK': {'name': 'Danish', 'primary_female': 'da-DK-ChristelNeural', 'primary_male': 'da-DK-JeppeNeural', 'females': ["da-DK-ChristelNeural"], 'males': ["da-DK-JeppeNeural"]},
    'fi-FI': {'name': 'Finnish', 'primary_female': 'fi-FI-NooraNeural', 'primary_male': 'fi-FI-HarriNeural', 'females': ["fi-FI-NooraNeural"], 'males': ["fi-FI-HarriNeural"]},
    'pl-PL': {'name': 'Polish', 'primary_female': 'pl-PL-ZofiaNeural', 'primary_male': 'pl-PL-MarekNeural', 'females': ["pl-PL-ZofiaNeural"], 'males': ["pl-PL-MarekNeural"]},
    'cs-CZ': {'name': 'Czech', 'primary_female': 'cs-CZ-VlastaNeural', 'primary_male': 'cs-CZ-AntoninNeural', 'females': ["cs-CZ-VlastaNeural"], 'males': ["cs-CZ-AntoninNeural"]},
    'sk-SK': {'name': 'Slovak', 'primary_female': 'sk-SK-ViktoriaNeural', 'primary_male': 'sk-SK-LukasNeural', 'females': ["sk-SK-ViktoriaNeural"], 'males': ["sk-SK-LukasNeural"]},
    'hu-HU': {'name': 'Hungarian', 'primary_female': 'hu-HU-NoemiNeural', 'primary_male': 'hu-HU-TamasNeural', 'females': ["hu-HU-NoemiNeural"], 'males': ["hu-HU-TamasNeural"]},
    'ro-RO': {'name': 'Romanian', 'primary_female': 'ro-RO-AlinaNeural', 'primary_male': 'ro-RO-EmilNeural', 'females': ["ro-RO-AlinaNeural"], 'males': ["ro-RO-EmilNeural"]},
    'bg-BG': {'name': 'Bulgarian', 'primary_female': 'bg-BG-KalinaNeural', 'primary_male': 'bg-BG-BorislavNeural', 'females': ["bg-BG-KalinaNeural"], 'males': ["bg-BG-BorislavNeural"]},
    'hr-HR': {'name': 'Croatian', 'primary_female': 'hr-HR-GabrijelaNeural', 'primary_male': 'hr-HR-SreckoNeural', 'females': ["hr-HR-GabrijelaNeural"], 'males': ["hr-HR-SreckoNeural"]},
    'uk-UA': {'name': 'Ukrainian', 'primary_female': 'uk-UA-PolinaNeural', 'primary_male': 'uk-UA-OstapNeural', 'females': ["uk-UA-PolinaNeural"], 'males': ["uk-UA-OstapNeural"]},
    'ru-RU': {'name': 'Russian', 'primary_female': 'ru-RU-SvetlanaNeural', 'primary_male': 'ru-RU-DmitryNeural', 'females': ["ru-RU-SvetlanaNeural"], 'males': ["ru-RU-DmitryNeural"]},
    'el-GR': {'name': 'Greek', 'primary_female': 'el-GR-AthinaNeural', 'primary_male': 'el-GR-NestorasNeural', 'females': ["el-GR-AthinaNeural"], 'males': ["el-GR-NestorasNeural"]},
    'tr-TR': {'name': 'Turkish', 'primary_female': 'tr-TR-EmelNeural', 'primary_male': 'tr-TR-AhmetNeural', 'females': ["tr-TR-EmelNeural"], 'males': ["tr-TR-AhmetNeural"]},
    'ja-JP': {'name': 'Japanese', 'primary_female': 'ja-JP-NanamiNeural', 'primary_male': 'ja-JP-KeitaNeural', 'females': ["ja-JP-NanamiNeural"], 'males': ["ja-JP-KeitaNeural"]},
    'zh-CN': {'name': 'Chinese', 'primary_female': 'zh-CN-XiaoxiaoNeural', 'primary_male': 'zh-CN-YunjianNeural', 'females': ["zh-CN-XiaoxiaoNeural", "zh-CN-XiaoyiNeural"], 'males': ["zh-CN-YunjianNeural", "zh-CN-YunxiNeural", "zh-CN-YunxiaNeural", "zh-CN-YunyangNeural"]},
    'zh-TW': {'name': 'Chinese', 'primary_female': 'zh-TW-HsiaoChenNeural', 'primary_male': 'zh-TW-YunJheNeural', 'females': ["zh-TW-HsiaoChenNeural", "zh-TW-HsiaoYuNeural"], 'males': ["zh-TW-YunJheNeural"]},
    'zh-HK': {'name': 'Cantonese', 'primary_female': 'zh-HK-HiuGaaiNeural', 'primary_male': 'zh-HK-WanLungNeural', 'females': ["zh-HK-HiuGaaiNeural", "zh-HK-HiuMaanNeural"], 'males': ["zh-HK-WanLungNeural"]},
    'ko-KR': {'name': 'Korean', 'primary_female': 'ko-KR-SunHiNeural', 'primary_male': 'ko-KR-HyunsuMultilingualNeural', 'females': ["ko-KR-SunHiNeural"], 'males': ["ko-KR-HyunsuMultilingualNeural", "ko-KR-InJoonNeural"]},
    'vi-VN': {'name': 'Vietnamese', 'primary_female': 'vi-VN-HoaiMyNeural', 'primary_male': 'vi-VN-NamMinhNeural', 'females': ["vi-VN-HoaiMyNeural"], 'males': ["vi-VN-NamMinhNeural"]},
    'th-TH': {'name': 'Thai', 'primary_female': 'th-TH-PremwadeeNeural', 'primary_male': 'th-TH-NiwatNeural', 'females': ["th-TH-PremwadeeNeural"], 'males': ["th-TH-NiwatNeural"]},
    'id-ID': {'name': 'Indonesian', 'primary_female': 'id-ID-GadisNeural', 'primary_male': 'id-ID-ArdiNeural', 'females': ["id-ID-GadisNeural"], 'males': ["id-ID-ArdiNeural"]},
    'ms-MY': {'name': 'Malay', 'primary_female': 'ms-MY-YasminNeural', 'primary_male': 'ms-MY-OsmanNeural', 'females': ["ms-MY-YasminNeural"], 'males': ["ms-MY-OsmanNeural"]},
    'fil-PH': {'name': 'Filipino', 'primary_female': 'fil-PH-BlessicaNeural', 'primary_male': 'fil-PH-AngeloNeural', 'females': ["fil-PH-BlessicaNeural"], 'males': ["fil-PH-AngeloNeural"]},
    'ar-SA': {'name': 'Arabic', 'primary_female': 'ar-SA-ZariyahNeural', 'primary_male': 'ar-SA-HamedNeural', 'females': ["ar-SA-ZariyahNeural"], 'males': ["ar-SA-HamedNeural"]},
    'ar-EG': {'name': 'Arabic', 'primary_female': 'ar-EG-SalmaNeural', 'primary_male': 'ar-EG-ShakirNeural', 'females': ["ar-EG-SalmaNeural"], 'males': ["ar-EG-ShakirNeural"]},
    'fa-IR': {'name': 'Persian', 'primary_female': 'fa-IR-DilaraNeural', 'primary_male': 'fa-IR-FaridNeural', 'females': ["fa-IR-DilaraNeural"], 'males': ["fa-IR-FaridNeural"]},
    'he-IL': {'name': 'Hebrew', 'primary_female': 'he-IL-HilaNeural', 'primary_male': 'he-IL-AvriNeural', 'females': ["he-IL-HilaNeural"], 'males': ["he-IL-AvriNeural"]},
    'ka-GE': {'name': 'Georgian', 'primary_female': 'ka-GE-EkaNeural', 'primary_male': 'ka-GE-GiorgiNeural', 'females': ["ka-GE-EkaNeural"], 'males': ["ka-GE-GiorgiNeural"]},
    'sw-KE': {'name': 'Swahili', 'primary_female': 'sw-KE-ZuriNeural', 'primary_male': 'sw-KE-RafikiNeural', 'females': ["sw-KE-ZuriNeural"], 'males': ["sw-KE-RafikiNeural"]},
    'am-ET': {'name': 'Amharic', 'primary_female': 'am-ET-MekdesNeural', 'primary_male': 'am-ET-AmehaNeural', 'females': ["am-ET-MekdesNeural"], 'males': ["am-ET-AmehaNeural"]},
    'zu-ZA': {'name': 'Zulu', 'primary_female': 'zu-ZA-ThandoNeural', 'primary_male': 'zu-ZA-ThembaNeural', 'females': ["zu-ZA-ThandoNeural"], 'males': ["zu-ZA-ThembaNeural"]},
    'af-ZA': {'name': 'Afrikaans', 'primary_female': 'af-ZA-AdriNeural', 'primary_male': 'af-ZA-WillemNeural', 'females': ["af-ZA-AdriNeural"], 'males': ["af-ZA-WillemNeural"]},
    'lv-LV': {'name': 'Latvian', 'primary_female': 'lv-LV-EveritaNeural', 'primary_male': 'lv-LV-NilsNeural', 'females': ["lv-LV-EveritaNeural"], 'males': ["lv-LV-NilsNeural"]},
    'lt-LT': {'name': 'Lithuanian', 'primary_female': 'lt-LT-OnaNeural', 'primary_male': 'lt-LT-LeonasNeural', 'females': ["lt-LT-OnaNeural"], 'males': ["lt-LT-LeonasNeural"]},
    'et-EE': {'name': 'Estonian', 'primary_female': 'et-EE-AnuNeural', 'primary_male': 'et-EE-KertNeural', 'females': ["et-EE-AnuNeural"], 'males': ["et-EE-KertNeural"]},
    'az-AZ': {'name': 'Azerbaijani', 'primary_female': 'az-AZ-BanuNeural', 'primary_male': 'az-AZ-BabekNeural', 'females': ["az-AZ-BanuNeural"], 'males': ["az-AZ-BabekNeural"]},
    'kk-KZ': {'name': 'Kazakh', 'primary_female': 'kk-KZ-AigulNeural', 'primary_male': 'kk-KZ-DauletNeural', 'females': ["kk-KZ-AigulNeural"], 'males': ["kk-KZ-DauletNeural"]},
    'uz-UZ': {'name': 'Uzbek', 'primary_female': 'uz-UZ-MadinaNeural', 'primary_male': 'uz-UZ-SardorNeural', 'females': ["uz-UZ-MadinaNeural"], 'males': ["uz-UZ-SardorNeural"]},
    'sq-AL': {'name': 'Albanian', 'primary_female': 'sq-AL-AnilaNeural', 'primary_male': 'sq-AL-IlirNeural', 'females': ["sq-AL-AnilaNeural"], 'males': ["sq-AL-IlirNeural"]},
    'mk-MK': {'name': 'Macedonian', 'primary_female': 'mk-MK-MarijaNeural', 'primary_male': 'mk-MK-AleksandarNeural', 'females': ["mk-MK-MarijaNeural"], 'males': ["mk-MK-AleksandarNeural"]},
    'bs-BA': {'name': 'Bosnian', 'primary_female': 'bs-BA-VesnaNeural', 'primary_male': 'bs-BA-GoranNeural', 'females': ["bs-BA-VesnaNeural"], 'males': ["bs-BA-GoranNeural"]},
    'sr-RS': {'name': 'Serbian', 'primary_female': 'sr-RS-SophieNeural', 'primary_male': 'sr-RS-NicholasNeural', 'females': ["sr-RS-SophieNeural"], 'males': ["sr-RS-NicholasNeural"]},
    'sl-SI': {'name': 'Slovenian', 'primary_female': 'sl-SI-PetraNeural', 'primary_male': 'sl-SI-RokNeural', 'females': ["sl-SI-PetraNeural"], 'males': ["sl-SI-RokNeural"]},
    'mt-MT': {'name': 'Maltese', 'primary_female': 'mt-MT-GraceNeural', 'primary_male': 'mt-MT-JosephNeural', 'females': ["mt-MT-GraceNeural"], 'males': ["mt-MT-JosephNeural"]},
    'cy-GB': {'name': 'Welsh', 'primary_female': 'cy-GB-NiaNeural', 'primary_male': 'cy-GB-AledNeural', 'females': ["cy-GB-NiaNeural"], 'males': ["cy-GB-AledNeural"]},
    'ga-IE': {'name': 'Irish', 'primary_female': 'ga-IE-OrlaNeural', 'primary_male': 'ga-IE-ColmNeural', 'females': ["ga-IE-OrlaNeural"], 'males': ["ga-IE-ColmNeural"]},
    'ca-ES': {'name': 'Catalan', 'primary_female': 'ca-ES-JoanaNeural', 'primary_male': 'ca-ES-EnricNeural', 'females': ["ca-ES-JoanaNeural"], 'males': ["ca-ES-EnricNeural"]},
    'is-IS': {'name': 'Icelandic', 'primary_female': 'is-IS-GudrunNeural', 'primary_male': 'is-IS-GunnarNeural', 'females': ["is-IS-GudrunNeural"], 'males': ["is-IS-GunnarNeural"]},
    'mn-MN': {'name': 'Mongolian', 'primary_female': 'mn-MN-YesuiNeural', 'primary_male': 'mn-MN-BataaNeural', 'females': ["mn-MN-YesuiNeural"], 'males': ["mn-MN-BataaNeural"]},
    'km-KH': {'name': 'Khmer', 'primary_female': 'km-KH-SreymomNeural', 'primary_male': 'km-KH-PisethNeural', 'females': ["km-KH-SreymomNeural"], 'males': ["km-KH-PisethNeural"]},
    'lo-LA': {'name': 'Lao', 'primary_female': 'lo-LA-KeomanyNeural', 'primary_male': 'lo-LA-ChanthavongNeural', 'females': ["lo-LA-KeomanyNeural"], 'males': ["lo-LA-ChanthavongNeural"]},
    'my-MM': {'name': 'Burmese', 'primary_female': 'my-MM-NilarNeural', 'primary_male': 'my-MM-ThihaNeural', 'females': ["my-MM-NilarNeural"], 'males': ["my-MM-ThihaNeural"]},
    'ps-AF': {'name': 'Pashto', 'primary_female': 'ps-AF-LatifaNeural', 'primary_male': 'ps-AF-GulNawazNeural', 'females': ["ps-AF-LatifaNeural"], 'males': ["ps-AF-GulNawazNeural"]},
    'yo-NG': {'name': 'Yoruba', 'primary_female': 'en-NG-EzinneNeural', 'primary_male': 'en-NG-AbeoNeural', 'females': ["en-NG-EzinneNeural"], 'males': ["en-NG-AbeoNeural"], 'gtts': 'en'},
    'ha-NG': {'name': 'Hausa', 'primary_female': 'en-NG-EzinneNeural', 'primary_male': 'en-NG-AbeoNeural', 'females': ["en-NG-EzinneNeural"], 'males': ["en-NG-AbeoNeural"], 'gtts': 'ha'},
    'so-SO': {'name': 'Somali', 'primary_female': 'so-SO-UbaxNeural', 'primary_male': 'so-SO-MuuseNeural', 'females': ["so-SO-UbaxNeural"], 'males': ["so-SO-MuuseNeural"]},
    'jv-ID': {'name': 'Javanese', 'primary_female': 'jv-ID-SitiNeural', 'primary_male': 'jv-ID-DimasNeural', 'females': ["jv-ID-SitiNeural"], 'males': ["jv-ID-DimasNeural"]},
    'gl-ES': {'name': 'Galician', 'primary_female': 'gl-ES-SabelaNeural', 'primary_male': 'gl-ES-RoiNeural', 'females': ["gl-ES-SabelaNeural"], 'males': ["gl-ES-RoiNeural"]},
    'eu-ES': {'name': 'Basque', 'primary_female': 'es-ES-ElviraNeural', 'primary_male': 'es-ES-AlvaroNeural', 'females': ["es-ES-ElviraNeural"], 'males': ["es-ES-AlvaroNeural"], 'gtts': 'eu'},
    'hy-AM': {'name': 'Armenian', 'primary_female': 'ru-RU-SvetlanaNeural', 'primary_male': 'ru-RU-DmitryNeural', 'females': ["ru-RU-SvetlanaNeural"], 'males': ["ru-RU-DmitryNeural"], 'gtts': 'ru'},
    'tk-TM': {'name': 'Turkmen', 'primary_female': 'uz-UZ-MadinaNeural', 'primary_male': 'uz-UZ-SardorNeural', 'females': ["uz-UZ-MadinaNeural"], 'males': ["uz-UZ-SardorNeural"], 'gtts': 'tr'},
    'ky-KG': {'name': 'Kyrgyz', 'primary_female': 'kk-KZ-AigulNeural', 'primary_male': 'kk-KZ-DauletNeural', 'females': ["kk-KZ-AigulNeural"], 'males': ["kk-KZ-DauletNeural"], 'gtts': 'ru'},
    'nl-BE': {'name': 'Dutch', 'primary_female': 'nl-BE-DenaNeural', 'primary_male': 'nl-BE-ArnaudNeural', 'females': ["nl-BE-DenaNeural"], 'males': ["nl-BE-ArnaudNeural"]},
    'fr-BE': {'name': 'French', 'primary_female': 'fr-BE-CharlineNeural', 'primary_male': 'fr-BE-GerardNeural', 'females': ["fr-BE-CharlineNeural"], 'males': ["fr-BE-GerardNeural"]},
    'de-CH': {'name': 'German', 'primary_female': 'de-CH-LeniNeural', 'primary_male': 'de-CH-JanNeural', 'females': ["de-CH-LeniNeural"], 'males': ["de-CH-JanNeural"]},
    'fr-CH': {'name': 'French', 'primary_female': 'fr-CH-ArianeNeural', 'primary_male': 'fr-CH-FabriceNeural', 'females': ["fr-CH-ArianeNeural"], 'males': ["fr-CH-FabriceNeural"]},
    'ar-AE': {'name': 'Arabic', 'primary_female': 'ar-AE-FatimaNeural', 'primary_male': 'ar-AE-HamdanNeural', 'females': ["ar-AE-FatimaNeural"], 'males': ["ar-AE-HamdanNeural"]},
    'ar-MA': {'name': 'Arabic', 'primary_female': 'ar-MA-MounaNeural', 'primary_male': 'ar-MA-JamalNeural', 'females': ["ar-MA-MounaNeural"], 'males': ["ar-MA-JamalNeural"]},
}


GTTS_LANG_MAP = {
    'hi-IN': 'hi', 'mr-IN': 'mr', 'gu-IN': 'gu', 'bn-IN': 'bn', 'ta-IN': 'ta',
    'te-IN': 'te', 'kn-IN': 'kn', 'ml-IN': 'ml', 'pa-IN': 'pa', 'or-IN': 'hi',
    'bn-BD': 'bn', 'ur-PK': 'ur', 'ne-NP': 'ne', 'si-LK': 'si',
    'en-US': 'en', 'en-GB': 'en', 'en-AU': 'en', 'en-IN': 'en', 'en-CA': 'en',
    'en-ZA': 'en', 'en-NG': 'en', 'es-ES': 'es', 'es-MX': 'es', 'es-AR': 'es',
    'es-CO': 'es', 'es-US': 'es', 'fr-FR': 'fr', 'fr-CA': 'fr-CA', 'de-DE': 'de',
    'de-AT': 'de', 'it-IT': 'it', 'pt-BR': 'pt', 'pt-PT': 'pt-PT', 'nl-NL': 'nl',
    'sv-SE': 'sv', 'nb-NO': 'no', 'da-DK': 'da', 'fi-FI': 'fi', 'pl-PL': 'pl',
    'cs-CZ': 'cs', 'sk-SK': 'sk', 'hu-HU': 'hu', 'ro-RO': 'ro', 'bg-BG': 'bg',
    'hr-HR': 'hr', 'uk-UA': 'uk', 'ru-RU': 'ru', 'el-GR': 'el', 'tr-TR': 'tr',
    'ja-JP': 'ja', 'zh-CN': 'zh-CN', 'zh-TW': 'zh-TW', 'zh-HK': 'yue', 'ko-KR': 'ko',
    'vi-VN': 'vi', 'th-TH': 'th', 'id-ID': 'id', 'ms-MY': 'ms', 'fil-PH': 'tl',
    'ar-SA': 'ar', 'ar-EG': 'ar', 'fa-IR': 'fa', 'he-IL': 'iw', 'ka-GE': 'ka',
    'sw-KE': 'sw', 'am-ET': 'am', 'zu-ZA': 'zu', 'af-ZA': 'af', 'lv-LV': 'lv',
    'lt-LT': 'lt', 'et-EE': 'et', 'az-AZ': 'az', 'kk-KZ': 'kk', 'uz-UZ': 'uz',
    'sq-AL': 'sq', 'mk-MK': 'mk', 'bs-BA': 'bs', 'sr-RS': 'sr', 'sl-SI': 'sl',
    'mt-MT': 'mt', 'cy-GB': 'cy', 'ga-IE': 'ga', 'ca-ES': 'ca', 'is-IS': 'is',
    'mn-MN': 'mn', 'km-KH': 'km', 'lo-LA': 'lo', 'my-MM': 'my', 'ps-AF': 'ps',
    'yo-NG': 'en', 'ha-NG': 'ha', 'so-SO': 'so', 'jv-ID': 'jw', 'gl-ES': 'gl',
    'eu-ES': 'eu', 'hy-AM': 'ru', 'tk-TM': 'tr', 'ky-KG': 'ru', 'nl-BE': 'nl',
    'fr-BE': 'fr', 'de-CH': 'de', 'fr-CH': 'fr', 'ar-AE': 'ar', 'ar-MA': 'ar'
}

SAMPLE_TEXTS = {
    'en': "Hello! Welcome to our realistic AI voice generator.",
    'hi': "नमस्ते! यह एक प्राकृतिक और स्पष्ट आवाज़ का प्रीव्यू है।",
    'mr': "नमस्कार! हे एक नैसर्गिक आणि स्पष्ट आवाज प्रिव्ह्यू आहे.",
    'gu': "નમસ્તે! આ એક સ્પષ્ટ અને કુદરતી અવાજનું પ્રિવ્યુ છે.",
    'ta': "வணக்கம்! இது இயற்கையான மற்றும் தெளிவான குரல் முன்னோட்டம்.",
    'te': "నమస్కారం! ఇది ఒక సహజమైన మరియు స్పష్టమైన వాయిస్ ప్రివ్యూ.",
    'kn': "ನಮಸ್ಕಾರ! ಇದು ನೈಸರ್ಗಿಕ ಮತ್ತು ಸ್ಪಷ್ಟ ಧ್ವನಿ ಮುನ್ನೋಟ.",
    'ml': "നമസ്കാരം! ഇത് സ്വാഭാവികവും വ്യക്തവുമായ ശബ്ദ പ്രിവ്യൂ ആണ്.",
    'bn': "নমস্কার! এটি একটি স্বাভাবিক ও স্পষ্ট কণ্ঠস্বরের প্রিভিউ।",
    'pa': "ਸਤਿ ਸ਼੍ਰੀ ਅਕਾਲ! ਇਹ ਇੱਕ ਕੁਦਰਤੀ ਅਤੇ ਸਪੱਸ਼ਟ ਅਵਾਜ਼ ਦਾ ਪ੍ਰੀਵਿਊ ਹੈ।",
    'ur': "السلام علیکم! یہ ایک قدرتی اور واضح آواز کا پیش نظارہ ہے۔",
    'ne': "नमस्ते! यो एक प्राकृतिक र स्पष्ट आवाज पूर्वावलोकन हो।",
    'si': "ආයුබෝවන්! මෙය ස්වාභාවික හඬ පෙරදසුනකි.",
    'es': "¡Hola! Bienvenido a nuestro generador de voz realista con inteligencia artificial.",
    'fr': "Bonjour ! Bienvenue sur notre générateur de voix ultra-réaliste.",
    'de': "Hallo! Willkommen bei unserem realistischen Sprachgenerator.",
    'it': "Ciao! Benvenuto nel nostro generatore di voce realistica.",
    'pt': "Olá! Bem-vindo ao nosso gerador de voz realista.",
    'nl': "Hallo! Welkom bij onze natuurlijke stemgenerator.",
    'ru': "Здравствуйте! Это пример естественного звучания нашего искусственного интеллекта.",
    'ja': "こんにちは！リアルなAI音声プレビューへようこそ。",
    'zh': "你好！欢迎使用我们逼真自然的人工智能语音生成器。",
    'ko': "안녕하세요! 자연스러운 AI 음성 미리보기에 오신 것을 환영합니다.",
    'ar': "مرحباً بكم في مولد الصوت الواقعي والذكي بالذكاء الاصطناعي.",
    'tr': "Merhaba! Doğal ve gerçekçi ses önizlemesine hoş geldiniz.",
    'vi': "Xin chào! Chào mừng bạn đến với trình tạo giọng nói tự nhiên.",
    'th': "สวัสดีครับ! ยินดีต้อนรับสู่ระบบสร้างเสียงพากย์เสมือนจริง",
    'id': "Halo! Selamat datang di generator suara AI alami kami.",
    'ms': "Halo! Selamat datang ke penjana suara AI semula jadi kami.",
    'fil': "Kumusta! Maligayang pagdating sa aming natural na voice generator.",
    'pl': "Cześć! Witamy w naszym generatorze naturalnego głosu AI.",
    'uk': "Привіт! Ласкаво просимо до нашого генератора природного голосу.",
    'el': "Γεια σας! Καλώς ήρθατε στη γεννήτρια φυσικής φωνής μας.",
    'sv': "Hej! Välkommen till vår naturliga AI-röstgenerator.",
    'da': "Hej! Velkommen til vores naturlige stemmegenerator.",
    'fi': "Hei! Tervetuloa luonnollisen tekoälyäänen esikatseluun.",
    'nb': "Hei! Velkommen til vår naturlige AI-stemmegenerator.",
    'cs': "Dobrý den! Vítejte u našeho generátoru přirozeného hlasu.",
    'sk': "Dobrý deň! Vitajte v našom generátore prirodzeného hlasu.",
    'hu': "Üdvözöljük a természetes mesterséges intelligencia hanggenerátorban!",
    'ro': "Bună ziua! Bine ați venit la generatorul nostru de voce naturală.",
    'bg': "Здравейте! Добре дошли в нашия генератор на естествен глас.",
    'hr': "Pozdrav! Dobrodošli u naš generator prirodnog glasa.",
    'he': "שלום! ברוכים הבאים למחולל הקול הטבעي שלנו.",
    'fa': "سلام! به تولیدکننده صدای طبیعی هوش مصنوعی ما خوش آمدید.",
    'sw': "Habari! Karibu kwenye jenereta yetu ya sauti asilia.",
    'af': "Hallo! Welkom by ons natuurlike stemopwekker.",
    'am': "ሰላም! ይህ የድምፅ ናሙና ነው።",
    'az': "Salam! Bu səs nümunəsinə qulaq asın.",
    'bs': "Zdravo! Poslušajte ovaj primjer glasa.",
    'ca': "Hola! Escolta aquesta mostra de veu.",
    'cy': "Helo! Dyma enghraifft o'r llais.",
    'et': "Tere! Kuula seda häälenäidist.",
    'eu': "Kaixo! Entzun ahots lagin hau.",
    'ga': "Dia duit! Seo sampla den ghuth.",
    'gl': "Ola! Escoita esta mostra de voz.",
    'ha': "Sannu! Saurari wannan samfurin murya.",
    'hy': "Բարև։ Լսեք այս ձայնի օրինակը։",
    'is': "Halló! Hlustaðu á þetta raddsýnishorn.",
    'jv': "Sugeng enjing. Menika tuladha swanten.",
    'ka': "გამარჯობა! მოუსმინეთ ხმის ნიმუშს.",
    'kk': "Сәлеметсіз бе! Бұл дауыс үлгісін тыңдаңыз.",
    'km': "សួស្តី! នេះជាគំរូសំឡេង។",
    'ky': "Саламатсызбы! Бул үндүн үлгүсүн угуңуз.",
    'lo': "ສະບາຍດີ! ນີ້ແມ່ນຕົວຢ່າງສຽງ.",
    'lt': "Sveiki! Paklausykite šio balso pavyzdžio.",
    'lv': "Labdien! Noklausieties šo balss paraugu.",
    'mk': "Здраво! Слушнете го овој пример на глас.",
    'mn': "Сайн байна уу? Энэ дуу хоолойн жишээг сонсоорой.",
    'mt': "Bonġu! Isma’ dan il-kampjun tal-vuċi.",
    'my': "မင်္ဂလာပါ။ ဒါက အသံနမူနာပါ။",
    'or': "ନମସ୍କାର! ଏହା ଏକ ସ୍ୱରର ନମୁନା।",
    'ps': "سلام! دا د غږ یوه بېلګه ده.",
    'sl': "Pozdravljeni! Poslušajte ta vzorec glasu.",
    'so': "Salaan! Dhegeyso tusaalahan codka.",
    'sq': "Përshëndetje! Dëgjoni këtë shembull zëri.",
    'sr': "Здраво! Послушајте овај пример гласа.",
    'tk': "Salam! Bu ses nusgasyny diňläň.",
    'uz': "Salom! Ushbu ovoz namunasini tinglang.",
    'yo': "Ẹ káàbọ̀! Ẹ tẹ́tí sí àpẹẹrẹ ohùn yìí.",
    'zu': "Sawubona! Lalela lesi sibonelo sezwi.",
}
DEFAULT_SAMPLE = "Hello! This is a voice preview. Enjoy!"


def _pitch_shift_audio_file(file_path: str, semitones: float):
    """
    Shifts pitch of an audio file in-place if librosa and soundfile are available.
    Used for gTTS fallback to guarantee Male requests sound authentically male.
    """
    try:
        import librosa
        import soundfile as sf
        y, sr = librosa.load(file_path, sr=None)
        y_shifted = librosa.effects.pitch_shift(y, sr=sr, n_steps=semitones)
        tmp_out = file_path + ".shifted.wav"
        sf.write(tmp_out, y_shifted, sr)
        if os.path.exists(tmp_out) and os.path.getsize(tmp_out) > 500:
            import shutil
            shutil.move(tmp_out, file_path)
            logging.info(f"✅ Audio pitch-shifted by {semitones} semitones.")
    except Exception as e:
        logging.warning(f"Audio pitch shift fallback skipped: {e}")


def determine_voice_gender(voice_type: str) -> str:
    """
    Returns 'male' or 'female' based on the voice_type identifier.
    Guarantees 100% correct gender classification with zero ambiguity.
    """
    vt = str(voice_type or '').strip().lower()
    
    male_exact = {
        'male-1', 'male-2', 'male-3', 'male-4', 'male-5', 'male', 'man', 'old',
        'kid-m1', 'kid-m2', 'kid-toddler-m', 'teen-m1', 'teen-m2',
        'young-m1', 'young-m2', 'young-m3', 'mid-m1', 'mid-m2',
        'senior-m1', 'senior-m2', 'senior-wise-m', 'senior-professor',
        'normal-m1', 'normal-m2', 'normal-studio-m1', 'normal-casual-m', 'normal-podcast-m',
        'soft-m1', 'soft-asmr-m1', 'soft-meditation-m', 'soft-counselor-m', 'soft-velvet-m', 'soft-quiet-m',
        'hard-trailer-m1', 'hard-action-m', 'hard-hype-m', 'hard-sports-m', 'hard-gamer-m',
        'hard-commander-m', 'hard-heavy-bass', 'hard-breaking-m', 'hard-power-orator',
        'emo-cheerful-m', 'emo-sad-m', 'emo-angry-m', 'emo-excited-m', 'emo-friendly-m',
        'emo-suspense-m', 'news-anchor-m', 'news-casual-m', 'news-formal-m',
        'story-docu-m', 'story-relaxed-m', 'story-mythic-m',
        'pro-elearning-m', 'pro-audiobook-m', 'pro-commercial-m', 'pro-assistant-m',
        'pro-motivation-m', 'char-anime-hero', 'char-cyborg-m', 'char-giant-deep',
        'char-pirate-m', 'char-wizard-m', 'char-villain-m', 'char-detective'
    }
    if vt in male_exact:
        return 'male'

    import re
    if re.search(r'[-_]m(?:[0-9]+)?$', vt):
        return 'male'
    if re.search(r'[-_]f(?:[0-9]+)?$', vt):
        return 'female'
        
    if any(k in vt for k in ['female', 'woman', 'girl', 'mom', 'lady', 'queen', 'fairy', 'mother']):
        return 'female'
    if any(k in vt for k in ['male', 'man', 'boy', 'guy', 'dad', 'bass', 'commander', 'orator', 'baritone', 'father', 'wizard', 'villain', 'hero', 'sports']):
        return 'male'

    return 'female'


# =============================================================================
# 🔒 CRITICAL SYSTEM RULE: ZERO COLLISION ON ALL 104 LANGUAGES
# female-1..5 and male-1..5 MUST resolve to 5 unique models in EVERY language!
# Run 'python test_voice_rules.py' to verify integrity before making changes.
# =============================================================================
def get_voice(lang: str, voice_type: str) -> str:
    lang_clean = (lang or 'en-US').strip()
    vt_clean = (voice_type or 'female-1').strip()
    gender = determine_voice_gender(vt_clean)

    # 1. Direct match in VOICE_MAPPING (for tuned languages and character voices)
    tuned_languages = {'en-US', 'en-GB', 'en-IN', 'hi-IN', 'mr-IN'}
    is_top10 = any(vt_clean == f'female-{i}' or vt_clean == f'male-{i}' for i in range(1, 6))
    if not is_top10 or lang_clean in tuned_languages:
        voice = VOICE_MAPPING.get((lang_clean, vt_clean))
        if voice:
            return voice
    
    # Direct case-insensitive match in VOICE_MAPPING (for tuned languages and character voices)
    if not is_top10 or lang_clean in tuned_languages:
        lang_lower = lang_clean.lower()
        vt_lower = vt_clean.lower()
        for (l_code, vt_code), v in VOICE_MAPPING.items():
            if l_code.lower() == lang_lower and vt_code.lower() == vt_lower:
                return v

    # 2. Comprehensive 104-Language Catalog with Strict Gender Enforcement
    catalog_entry = COMPLETE_VOICE_CATALOG.get(lang_clean)
    if not catalog_entry:
        for k, v in COMPLETE_VOICE_CATALOG.items():
            if k.lower() == lang_lower:
                catalog_entry = v
                break

    if catalog_entry:
        if gender == 'male':
            males = list(dict.fromkeys(catalog_entry.get('males', [])))
            if males:
                import re
                m_num = re.search(r'(\d+)', vt_clean)
                idx = (int(m_num.group(1)) - 1) if m_num else 0
                if idx < len(males):
                    return males[idx]
                multilingual_males = [
                    'en-US-AndrewMultilingualNeural',
                    'en-US-BrianMultilingualNeural',
                    'en-AU-WilliamMultilingualNeural',
                    'de-DE-FlorianMultilingualNeural',
                    'fr-FR-RemyMultilingualNeural'
                ]
                extra = [v for v in multilingual_males if v not in males]
                return extra[(idx - len(males)) % len(extra)]
            return catalog_entry.get('primary_male', 'en-US-GuyNeural')
        else:
            females = list(dict.fromkeys(catalog_entry.get('females', [])))
            if females:
                import re
                f_num = re.search(r'(\d+)', vt_clean)
                idx = (int(f_num.group(1)) - 1) if f_num else 0
                if idx < len(females):
                    return females[idx]
                multilingual_females = [
                    'en-US-AvaMultilingualNeural',
                    'en-US-EmmaMultilingualNeural',
                    'fr-FR-VivienneMultilingualNeural',
                    'de-DE-SeraphinaMultilingualNeural',
                    'pt-BR-ThalitaMultilingualNeural'
                ]
                extra = [v for v in multilingual_females if v not in females]
                return extra[(idx - len(females)) % len(extra)]
            return catalog_entry.get('primary_female', 'en-US-AriaNeural')

    # 3. Fallback by language prefix (e.g. es-CO -> es)
    lang_prefix = lang_lower.split('-')[0]
    for k, v in COMPLETE_VOICE_CATALOG.items():
        if k.lower().startswith(lang_prefix):
            if gender == 'male' and v.get('primary_male'):
                return v['primary_male']
            elif gender == 'female' and v.get('primary_female'):
                return v['primary_female']

    # 4. Global fallback matching strictly by gender (NEVER CROSS GENDERS)
    return 'en-US-GuyNeural' if gender == 'male' else 'en-US-AriaNeural'


# The editor and API share these hints. Avoid common Hindi words such as होता.
MARATHI_HINTS = (
    "आहे आहेत नाही नाहीत झाला झाली झाले केला केली केले म्हणून आणि काय कसा कशी कसे "
    "करणे मराठी माझे माझा माझी आम्ही तुम्ही तुमचे खूप चांगला चांगली चांगले "
    "आहोत आहेस मला आम्हाला वाजता सकाळी बुधवारी शुक्रवारी उद्या"
).split()


def detect_text_language(text: str) -> str:
    """
    Intelligently detects language from input text using unicode ranges and vocabulary patterns.
    Supports 100+ languages across Indic, Asian, Semitic, Cyrillic, and European families.
    """
    import re
    if not text:
        return 'en-US'
    
    # 1. Indic scripts
    # Devanagari (Hindi / Marathi / Nepali)
    if re.search(r'[\u0900-\u097F]', text):
        tokens = re.findall(r'[\u0900-\u0963\u0970-\u097F]+', text)
        if 'ळ' in text or any(word in MARATHI_HINTS for word in tokens):
            return 'mr-IN'
        return 'hi-IN'
    # Bengali / Assamese
    if re.search(r'[\u0980-\u09FF]', text):
        return 'bn-IN'
    # Gurmukhi (Punjabi)
    if re.search(r'[\u0A00-\u0A7F]', text):
        return 'pa-IN'
    # Gujarati
    if re.search(r'[\u0A80-\u0AFF]', text):
        return 'gu-IN'
    # Oriya
    if re.search(r'[\u0B00-\u0B7F]', text):
        return 'or-IN'
    # Tamil
    if re.search(r'[\u0B80-\u0BFF]', text):
        return 'ta-IN'
    # Telugu
    if re.search(r'[\u0C00-\u0C7F]', text):
        return 'te-IN'
    # Kannada
    if re.search(r'[\u0C80-\u0CFF]', text):
        return 'kn-IN'
    # Malayalam
    if re.search(r'[\u0D00-\u0D7F]', text):
        return 'ml-IN'
    # Sinhala
    if re.search(r'[\u0D80-\u0DFF]', text):
        return 'si-LK'

    # 2. East Asian scripts
    # Japanese (Hiragana, Katakana)
    if re.search(r'[\u3040-\u309F\u30A0-\u30FF]', text):
        return 'ja-JP'
    # Korean (Hangul)
    if re.search(r'[\uAC00-\uD7AF\u1100-\u11FF]', text):
        return 'ko-KR'
    # Chinese (Hanzi without Kana)
    if re.search(r'[\u4E00-\u9FFF]', text):
        return 'zh-CN'

    # 3. Middle East / Semitic / Cyrillic / Greek
    # Arabic / Urdu / Persian
    if re.search(r'[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]', text):
        if re.search(r'[\u0679\u0686\u0688\u0698\u0691\u06BA\u06BE\u06C1\u06D2]', text):
            return 'ur-PK'
        return 'ar-SA'
    # Cyrillic (Russian, Ukrainian)
    if re.search(r'[\u0400-\u04FF]', text):
        if re.search(r'[іїєґІЇЄҐ]', text):
            return 'uk-UA'
        return 'ru-RU'
    # Greek
    if re.search(r'[\u0370-\u03FF]', text):
        return 'el-GR'
    # Thai
    if re.search(r'[\u0E00-\u0E7F]', text):
        return 'th-TH'
    # Hebrew
    if re.search(r'[\u0590-\u05FF]', text):
        return 'he-IL'
    # Georgian
    if re.search(r'[\u10A0-\u10FF]', text):
        return 'ka-GE'

    # 4. Hinglish / Conversational Romanized Hindi
    lower_text = text.lower()
    hinglish_matches = len(re.findall(r'\b(hai|hain|kya|kyun|kaise|karo|karna|raha|rahi|rahe|mujhe|tumhe|hoga|hogi|hoge|aaj|kal|bhai|yaar|acha|accha|bohot|bahut|chahiye|shukriya|namaste|karta|karti|karte|apna|apni|apne|kripya|mera|meri|mere|tera|teri|tere|humara|aapka|dost|dosto|kuch|nahi|suno|dekho|baat)\b', lower_text))
    if hinglish_matches >= 2:
        return 'hi-IN'

    # 5. European & Latin script languages (Scoring-based to prevent cross-language overlap)
    en_score = len(re.findall(r'\b(the|this|that|with|from|have|you|are|they|will|what|when|where|how|and|for|sample|audio|voice|text|speech|hello|world)\b', lower_text))
    es_score = len(re.findall(r'\b(el|la|los|las|un|una|unos|unas|pero|por|para|con|este|esta|esto|que|como|hola|gracias|buenos|días|amigo)\b', lower_text)) + (3 if any(c in lower_text for c in ['¿', '¡', 'ñ', 'á', 'í', 'ó', 'ú']) else 0)
    fr_score = len(re.findall(r'\b(le|la|les|des|mais|donc|ce|cette|ces|dans|sur|avec|pour|qui|que|bonjour|merci|monde)\b', lower_text)) + (3 if any(c in lower_text for c in ['œ', 'æ', 'ç', 'à', 'è', 'ê', 'ë', 'î', 'ï', 'ô', 'ù', 'û']) else 0)
    de_score = len(re.findall(r'\b(der|die|das|dem|den|des|ein|eine|einer|und|oder|aber|mit|von|zu|für|auf|ist|sind|nicht|hallo|danke)\b', lower_text)) + (3 if any(c in lower_text for c in ['ä', 'ö', 'ü', 'ß']) else 0)
    it_score = len(re.findall(r'\b(il|lo|la|gli|uno|una|ma|con|su|per|tra|fra|chi|cosa|ciao|grazie)\b', lower_text))
    pt_score = len(re.findall(r'\b(os|as|uns|umas|mas|com|para|por|não|olá|obrigado|bom|dia)\b', lower_text)) + (3 if any(c in lower_text for c in ['ã', 'õ']) else 0)
    tr_score = len(re.findall(r'\b(veya|bir|bu|şu|için|ile|çok|daha|merhaba|teşekkürler)\b', lower_text)) + (3 if any(c in lower_text for c in ['ğ', 'ı', 'ş']) else 0)
    nl_score = len(re.findall(r'\b(het|een|maar|voor|zijn|hallo|bedankt|alsjeblieft|nederlands)\b', lower_text))

    scores = [
        ('en-US', en_score),
        ('es-ES', es_score),
        ('fr-FR', fr_score),
        ('de-DE', de_score),
        ('it-IT', it_score),
        ('pt-BR', pt_score),
        ('tr-TR', tr_score),
        ('nl-NL', nl_score)
    ]
    best_lang, max_score = max(scores, key=lambda x: x[1])
    if max_score > 0:
        return best_lang

    return 'en-US'


# ─────────────────────────────────────────────
#  ✅ FIXED: Rate/Pitch/Volume builders
#  edge-tts expects: rate="+10%" pitch="+5Hz" volume="+0%"
#  rate range: -50% to +100%  (0.5x = -50%, 2.0x = +100%)
#  pitch range: -200Hz to +200Hz  (semitone offset * 10Hz)
#  volume range: -100% to +100%
# ─────────────────────────────────────────────
def build_rate(val):
    """
    Frontend sends float like 0.85, 1.0, 1.2
    edge-tts rate = percentage relative to 1.0
    1.0 → +0%,  0.85 → -15%,  1.2 → +20%,  0.5 → -50%
    """
    try:
        r = float(val)
        r = max(0.5, min(2.0, r))          # clamp to safe range
        pct = round((r - 1.0) * 100)
        return f"+{pct}%" if pct >= 0 else f"{pct}%"
    except Exception:
        return "+0%"


def build_pitch(val):
    """
    Frontend sends int like -5, 0, +5
    edge-tts pitch = Hz offset (semitone * 10Hz works well)
    -5 → -50Hz,  0 → +0Hz,  +5 → +50Hz
    """
    try:
        p = int(float(val))
        p = max(-10, min(10, p))           # clamp
        hz = p * 10
        return f"+{hz}Hz" if hz >= 0 else f"{hz}Hz"
    except Exception:
        return "+0Hz"


def build_volume(val):
    """
    Frontend sends 0-100 integer
    edge-tts volume = relative %: 100 → +0%, 50 → -50%, 0 → -100%
    """
    try:
        v = int(float(val))
        v = max(0, min(100, v))
        diff = v - 100                     # 100→0, 80→-20, 50→-50
        return f"+{diff}%" if diff >= 0 else f"{diff}%"
    except Exception:
        return "+0%"


# ─────────────────────────────────────────────
#  Speaking Style → edge-tts SSML style name
# ─────────────────────────────────────────────
STYLE_MAP = {
    'general':                None,          # no SSML needed
    'cheerful':               'cheerful',
    'sad':                    'sad',
    'angry':                  'angry',
    'excited':                'excited',
    'friendly':               'friendly',
    'newscast':               'newscast',
    'newscast-casual':        'newscast-casual',
    'newscast-formal':        'newscast-formal',
    'assistant':              'assistant',
    'customerservice':        'customerservice',
    'narration-professional': 'narration-professional',
    'narration-relaxed':      'narration-relaxed',
    'poetry-reading':         'poetry-reading',
    'sports-commentary':      'sports-commentary',
    'documentary-narration':  'documentary-narration',
}

# Only these voices support express-as SSML in edge-tts
STYLE_CAPABLE_VOICES = {
    'zh-CN-XiaoxiaoNeural','zh-CN-XiaoyiNeural','zh-CN-YunyangNeural',
    'zh-CN-YunxiNeural','zh-CN-XiaohanNeural',
    'en-US-AriaNeural','en-US-GuyNeural','en-US-JennyNeural','en-US-SaraNeural',
    'en-US-DavisNeural','en-US-TonyNeural','en-US-NancyNeural',
    'en-GB-SoniaNeural','en-GB-RyanNeural',
    'de-DE-KatjaNeural','de-DE-ConradNeural',
    'fr-FR-DeniseNeural','fr-FR-HenriNeural',
    'it-IT-ElsaNeural','it-IT-DiegoNeural',
    'pt-BR-FranciscaNeural',
    'es-ES-ElviraNeural','es-ES-AlvaroNeural',
    'es-MX-DaliaNeural','es-MX-JorgeNeural',
    'ja-JP-NanamiNeural',
    'ko-KR-SunHiNeural','ko-KR-InJoonNeural',
}


# ─────────────────────────────────────────────
#  ✅ Smart Natural Text Preprocessor
#  Makes voice output sound conversational by
#  enhancing text for Neural TTS voices:
#  - Proper sentence spacing for natural pauses
#  - Ellipsis for dramatic pauses
#  - Punctuation normalization
#  - Works with ALL languages & ALL voices
#  - NO SSML — Neural voices handle prosody natively
# ─────────────────────────────────────────────
import re as _re


def _split_sentences(text):
    """Split text into sentences using universal punctuation."""
    parts = _re.split(
        r'(?<=[.!?\u0964\u0965\u3002\uff01\uff1f])\s*', text
    )
    return [p.strip() for p in parts if p.strip()]


def _detect_sentence_type(sentence):
    """Detect sentence type for text enhancement."""
    s = sentence.strip()
    if not s:
        return 'normal'
    last_char = s.rstrip()[-1] if s.rstrip() else ''
    if last_char in ('?', '\uff1f'):
        return 'question'
    elif last_char in ('!', '\uff01'):
        return 'exclamation'
    elif s.endswith('...') or s.endswith('\u2026'):
        return 'ellipsis'
    else:
        return 'normal'


def build_natural_text(text):
    """
    Minimal text cleanup for Neural TTS voices.

    Key insight: Microsoft Neural voices (AriaNeural, SwaraNeural, etc.) are
    trained on natural speech data — they already produce perfect prosody from
    clean original text. We should NOT add punctuation or modify content.

    What we DO:
    - Remove extra whitespace/tabs
    - Normalize 3+ newlines to 2 (paragraph pause)
    - Strip leading/trailing whitespace

    What we DON'T do (was causing robotic sound):
    - Adding periods to sentences (broke Hindi, Arabic, Chinese prosody)
    - Adding extra spaces between sentences (confused voice model)

    Works with ALL languages. Returns clean text ready for edge-tts.
    """
    if not text or not text.strip():
        return text

    # Normalize tabs and multiple spaces to single space (preserve newlines)
    processed = _re.sub(r'[^\S\n]+', ' ', text)

    # Normalize 3+ consecutive newlines → 2 (paragraph pause)
    processed = _re.sub(r'\n{3,}', '\n\n', processed)

    # Ensure natural pause after full stop, purna viram (।), exclamation, and question mark
    processed = _re.sub(r'([.!?।॥])\s*', r'\1 ', processed)

    return processed.strip()



async def _generate_edge(text, voice, rate_str, pitch_str, volume_str, style, filepath, natural_mode=True):
    """
    ✅ FIXED: Three-tier generation with Natural Mode:
    1. Natural text preprocessing + plain edge-tts (enhanced prosody) — NEW
    2. Plain text fallback (always works)
    Falls back gracefully on any error. Zero breaking changes.
    """
    import html

    # --- attempt 0: Natural text preprocessing ---
    if natural_mode:
        try:
            natural_text = build_natural_text(text)
            if natural_text:
                communicate = edge_tts.Communicate(
                    natural_text, voice=voice,
                    rate=rate_str, pitch=pitch_str, volume=volume_str
                )
                style_token = _EDGE_TTS_STYLE.set(style if style in STYLE_MAP else 'general')
                try:
                    await communicate.save(filepath)
                finally:
                    _EDGE_TTS_STYLE.reset(style_token)
                if os.path.exists(filepath) and os.path.getsize(filepath) > 500:
                    logging.info(f"✅ edge-tts NATURAL: voice={voice} rate={rate_str} pitch={pitch_str}")
                    return style if style in STYLE_MAP and voice in STYLE_CAPABLE_VOICES else 'general'
        except Exception as e:
            logging.warning(f"edge-tts Natural text failed ({e}), trying plain…")



    # --- attempt 2: plain text (always works, applies rate/pitch/volume) ---
    try:
        communicate = edge_tts.Communicate(
            text, voice=voice,
            rate=rate_str, pitch=pitch_str, volume=volume_str
        )
        style_token = _EDGE_TTS_STYLE.set(style if style in STYLE_MAP else 'general')
        try:
            await communicate.save(filepath)
        finally:
            _EDGE_TTS_STYLE.reset(style_token)
        if os.path.exists(filepath) and os.path.getsize(filepath) > 500:
            logging.info(f"✅ edge-tts plain: voice={voice} rate={rate_str} pitch={pitch_str}")
            return style if style in STYLE_MAP and voice in STYLE_CAPABLE_VOICES else 'general'
    except Exception as e:
        logging.error(f"edge-tts plain error: {e}")

    if style != 'general':
        try:
            communicate = edge_tts.Communicate(
                text, voice=voice,
                rate=rate_str, pitch=pitch_str, volume=volume_str
            )
            style_token = _EDGE_TTS_STYLE.set('general')
            try:
                await communicate.save(filepath)
            finally:
                _EDGE_TTS_STYLE.reset(style_token)
            if os.path.exists(filepath) and os.path.getsize(filepath) > 500:
                logging.warning("edge-tts style unsupported for voice=%s; generated neutral speech", voice)
                return 'general'
        except Exception as e:
            logging.error(f"edge-tts neutral-style fallback error: {e}")

    return False


class AudioResponseTooLarge(Exception):
    """Raised when the encoded audio would exceed the host payload limit."""


def convert_audio_to_wav(filepath):
    """Convert generated audio to compact, browser-friendly mono PCM WAV."""
    import miniaudio

    decoded = miniaudio.decode_file(
        filepath,
        output_format=miniaudio.SampleFormat.SIGNED16,
        nchannels=1,
        sample_rate=22050,
    )
    wav_path = f'{filepath}.wav'
    try:
        miniaudio.wav_write_file(wav_path, decoded)
        os.replace(wav_path, filepath)
    finally:
        if os.path.exists(wav_path):
            os.remove(wav_path)


def audio_to_base64(filepath, fmt='mp3'):
    if os.path.getsize(filepath) > MAX_AUDIO_RESPONSE_BYTES:
        raise AudioResponseTooLarge
    with open(filepath, 'rb') as f:
        data = base64.b64encode(f.read()).decode('utf-8')
    mime = 'audio/wav' if fmt == 'wav' else 'audio/mpeg'
    return f"data:{mime};base64,{data}"


# ─────────────────────────────────────────────
#  Routes & Performance Optimized Cache
# ─────────────────────────────────────────────
_STATS_CACHE = {
    "total": 0,
    "today": 0,
    "today_date": analytics_now().strftime('%Y-%m-%d'),
    "last_updated": 0,
}
_STATS_LOCK = _threading.Lock()
_STATS_REFRESH_LOCK = _threading.Lock()
_LOCAL_ANALYTICS = {"generations": {}, "visitors": {}, "seen_visitors": set(), "unique_visitors": set(), "seen_day": None, "last_pruned_day": None, "popular": {}}


def _prune_local_counters(today_date):
    """Keep the no-Redis fallback bounded to the same 400-day dashboard window."""
    if _LOCAL_ANALYTICS.get("last_pruned_day") == today_date:
        return
    cutoff = datetime.strptime(today_date, '%Y-%m-%d').date() - timedelta(days=399)
    for metric in ("generations", "visitors"):
        stale_days = [day for day in _LOCAL_ANALYTICS[metric] if datetime.strptime(day, '%Y-%m-%d').date() < cutoff]
        for day in stale_days:
            _LOCAL_ANALYTICS[metric].pop(day, None)
    _LOCAL_ANALYTICS["last_pruned_day"] = today_date

def get_live_site_stats():
    """Return public generation counters without reading private visitor totals."""
    now = _time.time()
    today_date = analytics_now().strftime('%Y-%m-%d')
    with _STATS_LOCK:
        if _STATS_CACHE.get("today_date") != today_date:
            _STATS_CACHE["today_date"] = today_date
            _STATS_CACHE["today"] = _LOCAL_ANALYTICS["generations"].get(today_date, 0)
            _STATS_CACHE["last_updated"] = 0
        cached = _STATS_CACHE.copy()

    # Read the shared store synchronously on cold/serverless instances. Warm
    # instances cache the result briefly to keep the public counter inexpensive.
    if redis and now - cached.get("last_updated", 0) >= 15 and _STATS_REFRESH_LOCK.acquire(False):
        try:
            total_generations = int(redis.get("total_translations") or 0)
            today_generations = int(redis.get(f"count_{today_date}") or 0)
            with _STATS_LOCK:
                _STATS_CACHE.update({
                    "total": total_generations,
                    "today": today_generations,
                    "today_date": today_date,
                    "last_updated": _time.time(),
                })
        except Exception as exc:
            logging.warning("Live statistics refresh unavailable (%s)", type(exc).__name__)
            with _STATS_LOCK:
                _STATS_CACHE["last_updated"] = _time.time()
        finally:
            _STATS_REFRESH_LOCK.release()
        with _STATS_LOCK:
            cached = _STATS_CACHE.copy()

    return cached


def get_live_stats():
    """Keep existing generation-counter callers compatible."""
    stats = get_live_site_stats()
    return stats.get("total", 0), stats.get("today", 0)


def _record_generation_locally(today_date, lang):
    with _STATS_LOCK:
        _prune_local_counters(today_date)
        _LOCAL_ANALYTICS['generations'][today_date] = _LOCAL_ANALYTICS['generations'].get(today_date, 0) + 1
        _LOCAL_ANALYTICS['popular'][lang] = _LOCAL_ANALYTICS['popular'].get(lang, 0) + 1
        if _STATS_CACHE.get('today_date') != today_date:
            _STATS_CACHE['today'] = 0
            _STATS_CACHE['today_date'] = today_date
        _STATS_CACHE['total'] = _STATS_CACHE.get('total', 0) + 1
        _STATS_CACHE['today'] = _STATS_CACHE.get('today', 0) + 1
        _STATS_CACHE['last_updated'] = _time.time()


def _record_generation(lang):
    """Persist completed generations before returning from serverless requests."""
    today_date = analytics_now().strftime('%Y-%m-%d')
    if not redis:
        _record_generation_locally(today_date, lang)
        return
    try:
        total = int(redis.incr("total_translations") or 0)
        today_key = f"count_{today_date}"
        today = int(redis.incr(today_key) or 0)
        redis.expire(today_key, 400 * 24 * 60 * 60)
        redis.zincrby("popular_languages", 1, lang)
        with _STATS_LOCK:
            _STATS_CACHE["total"] = total
            _STATS_CACHE["today"] = today
            _STATS_CACHE["today_date"] = today_date
            _STATS_CACHE["last_updated"] = _time.time()
    except Exception as e:
        logging.error(f"Redis generation analytics error: {e}")
        _record_generation_locally(today_date, lang)


# Source the display names from the same resolver as preview and generation.
STUDIO_MODELS = {
    code: [get_voice(code, f'{gender}-{slot}')
           for gender in ('female', 'male') for slot in range(1, 6)]
    for code in COMPLETE_VOICE_CATALOG
}


@app.route('/')
def home():
    stats = get_live_site_stats()
    return render_template('index.html', total=stats['total'], today=stats['today'],
                           studio_models=STUDIO_MODELS, marathi_hints=MARATHI_HINTS,
                           library_view=request.args.get('view') == 'voices')


@app.route('/stats')
def stats():
    stats = get_live_site_stats()
    response = jsonify({
        "total": stats['total'],
        "today": stats['today'],
    })
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    return response


def _record_visitor(visitor_id):
    """Count opted-in daily visits and add a hashed browser ID to an aggregate estimate."""
    today_date = analytics_now().strftime('%Y-%m-%d')
    visitor_digest = hashlib.sha256(visitor_id.encode('utf-8')).hexdigest()
    marker_key = f"visitor_seen:{today_date}:{visitor_digest}"
    counter_key = f"visitors_{today_date}"

    if redis:
        try:
            # Redis HyperLogLog retains only a compact aggregate estimate, not IDs.
            redis.pfadd("unique_visitors_hll", visitor_digest)
            first_visit_today = redis.set(marker_key, "1", nx=True, ex=2 * 24 * 60 * 60)
            if first_visit_today:
                redis.incr(counter_key)
                redis.expire(counter_key, 400 * 24 * 60 * 60)
            return
        except Exception as exc:
            logging.warning("Redis visitor analytics unavailable (%s)", type(exc).__name__)

    with _STATS_LOCK:
        _prune_local_counters(today_date)
        if _LOCAL_ANALYTICS.get("seen_day") != today_date:
            _LOCAL_ANALYTICS["seen_visitors"].clear()
            _LOCAL_ANALYTICS["seen_day"] = today_date
        seen_key = (today_date, visitor_digest)
        if seen_key in _LOCAL_ANALYTICS["seen_visitors"]:
            first_visit_today = False
        else:
            first_visit_today = True
            _LOCAL_ANALYTICS["seen_visitors"].add(seen_key)
            _LOCAL_ANALYTICS["visitors"][today_date] = _LOCAL_ANALYTICS["visitors"].get(today_date, 0) + 1
        _LOCAL_ANALYTICS["unique_visitors"].add(visitor_digest)


@app.route('/analytics/visit', methods=['POST'])
def record_analytics_visit():
    """Receive an explicitly opted-in, anonymous browser ID for daily de-duplication."""
    if request.content_length and request.content_length > 256:
        return '', 413
    payload = request.get_json(silent=True)
    raw_id = payload.get('visitor_id', '') if isinstance(payload, dict) else ''
    if not isinstance(payload, dict) or payload.get('consent') != 'accepted':
        return '', 403
    if not isinstance(raw_id, str) or len(raw_id) > 64:
        return '', 400
    try:
        visitor_id = str(uuid.UUID(raw_id))
    except (ValueError, AttributeError, TypeError):
        return '', 400
    _record_visitor(visitor_id)
    response = app.response_class('', status=204)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    return response


def _admin_dashboard_metrics():
    """Read persisted Redis counters where available; otherwise show this process only."""
    today = analytics_now().date()
    days = [(today - timedelta(days=offset)).strftime('%Y-%m-%d') for offset in range(6, -1, -1)]
    source = None

    if redis:
        try:
            generation_keys = [f"count_{day}" for day in days]
            visitor_keys = [f"visitors_{day}" for day in days]
            pipeline = redis.pipeline()
            pipeline.mget("total_translations", *generation_keys, *visitor_keys)
            pipeline.pfcount("unique_visitors_hll")
            counts, unique_visitors = pipeline.exec()
            total_generations, *daily_counts = [int(count or 0) for count in counts]
            total_users = int(unique_visitors or 0)
            generations = daily_counts[:len(days)]
            visitors = daily_counts[len(days):]
            source = "Redis (persistent counters)"
        except Exception as exc:
            logging.warning("Dashboard Redis read unavailable (%s)", type(exc).__name__)

    if source is None:
        source = "In-memory counters (reset when the app restarts)"
        with _STATS_LOCK:
            total_generations = _STATS_CACHE.get("total", 0)
            total_users = len(_LOCAL_ANALYTICS["unique_visitors"])
            generations = [_LOCAL_ANALYTICS["generations"].get(day, 0) for day in days]
            visitors = [_LOCAL_ANALYTICS["visitors"].get(day, 0) for day in days]

    return {
        "total_generations": total_generations,
        "total_users": total_users,
        "today_generations": generations[-1],
        "week_generations": sum(generations),
        "today_visitors": visitors[-1],
        "week_visitors": sum(visitors),
        "days": [
            {"date": day, "label": datetime.strptime(day, '%Y-%m-%d').strftime('%b %d'),
             "generations": generation_count, "visitors": visitor_count}
            for day, generation_count, visitor_count in zip(days, generations, visitors)
        ],
        "chart_max": max([1] + generations + visitors),
        "source": source,
    }


def _admin_auth_failure_response():
    admin_token = os.getenv('ADMIN_DASHBOARD_TOKEN', '')
    if not admin_token:
        return render_template('404.html'), 404
    auth = request.authorization
    username = auth.username if auth else ''
    supplied_token = auth.password if auth else ''
    username_ok = hmac.compare_digest((username or '').encode('utf-8'), b'admin')
    token_ok = hmac.compare_digest((supplied_token or '').encode('utf-8'), admin_token.encode('utf-8'))
    if username_ok and token_ok:
        return None
    response = app.response_class('Authentication required', status=401)
    response.headers['WWW-Authenticate'] = 'Basic realm="VoicePro Admin", charset="UTF-8"'
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    return response


@app.route('/admin/dashboard')
@app.route('/admin_dashboard')
def admin_dashboard():
    auth_failure = _admin_auth_failure_response()
    if auth_failure is not None:
        return auth_failure
    response = app.make_response(render_template('admin_dashboard.html', **_admin_dashboard_metrics()))
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    response.headers['Vary'] = 'Authorization'
    return response


@app.route('/admin/dashboard/stats')
def admin_dashboard_stats():
    auth_failure = _admin_auth_failure_response()
    if auth_failure is not None:
        return auth_failure
    response = jsonify(_admin_dashboard_metrics())
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    response.headers['Vary'] = 'Authorization'
    return response


# =============================================================================
# 🔒 CRITICAL SYSTEM RULE: DO NOT MODIFY CORE TOP 10 VOICES (Zero Distortion)
# female-1..5 and male-1..5 MUST ALWAYS HAVE rate_mult: 1.00 and pitch_add: 0!
# Run 'python test_voice_rules.py' to verify integrity before making changes.
# =============================================================================
VOICE_TYPE_MODIFIERS = {
    # ── Core Top 10 Voices (5 Female, 5 Male) - 100% Original Natural Speech (Zero Distortion) ──
    'female-1':         {'rate_mult': 1.00, 'pitch_add': 0},    # Female 1 - Original Natural
    'female-2':         {'rate_mult': 1.00, 'pitch_add': 0},    # Female 2 - Original Expressive
    'female-3':         {'rate_mult': 1.00, 'pitch_add': 0},    # Female 3 - Original Warm
    'female-4':         {'rate_mult': 1.00, 'pitch_add': 0},    # Female 4 - Original Friendly
    'female-5':         {'rate_mult': 1.00, 'pitch_add': 0},    # Female 5 - Original Confident
    'male-1':           {'rate_mult': 1.00, 'pitch_add': 0},    # Male 1 - Original Natural
    'male-2':           {'rate_mult': 1.00, 'pitch_add': 0},    # Male 2 - Original Storyteller
    'male-3':           {'rate_mult': 1.00, 'pitch_add': 0},    # Male 3 - Original Dynamic
    'male-4':           {'rate_mult': 1.00, 'pitch_add': 0},    # Male 4 - Original Daily
    'male-5':           {'rate_mult': 1.00, 'pitch_add': 0},    # Male 5 - Original Executive

    # ── Age & Generations ──
    'kid-f1':           {'rate_mult': 1.15, 'pitch_add': 7},
    'kid-f2':           {'rate_mult': 1.12, 'pitch_add': 6},
    'kid-m1':           {'rate_mult': 1.15, 'pitch_add': 6},
    'kid-m2':           {'rate_mult': 1.10, 'pitch_add': 5},
    'kid-toddler-f':    {'rate_mult': 1.20, 'pitch_add': 8},
    'kid-toddler-m':    {'rate_mult': 1.20, 'pitch_add': 7},
    'teen-f1':          {'rate_mult': 1.08, 'pitch_add': 3},
    'teen-f2':          {'rate_mult': 1.05, 'pitch_add': 2},
    'teen-m1':          {'rate_mult': 1.08, 'pitch_add': 2},
    'teen-m2':          {'rate_mult': 1.04, 'pitch_add': 1},
    'teen-gamer-f':     {'rate_mult': 1.12, 'pitch_add': 3},
    'young-f1':         {'rate_mult': 1.00, 'pitch_add': 0},
    'young-f2':         {'rate_mult': 1.02, 'pitch_add': 2},
    'young-f3':         {'rate_mult': 1.05, 'pitch_add': -1},
    'young-m1':         {'rate_mult': 1.00, 'pitch_add': 0},
    'young-m2':         {'rate_mult': 1.04, 'pitch_add': 1},
    'young-m3':         {'rate_mult': 0.98, 'pitch_add': -3},
    'mid-f1':           {'rate_mult': 0.95, 'pitch_add': -1},
    'mid-f2':           {'rate_mult': 0.92, 'pitch_add': 0},
    'mid-m1':           {'rate_mult': 0.95, 'pitch_add': -3},
    'mid-m2':           {'rate_mult': 0.92, 'pitch_add': -4},
    'senior-f1':        {'rate_mult': 0.82, 'pitch_add': -2},
    'senior-f2':        {'rate_mult': 0.76, 'pitch_add': -3},
    'senior-m1':        {'rate_mult': 0.80, 'pitch_add': -5},
    'senior-m2':        {'rate_mult': 0.72, 'pitch_add': -7},
    'senior-wise-f':    {'rate_mult': 0.85, 'pitch_add': -1},
    'senior-wise-m':    {'rate_mult': 0.82, 'pitch_add': -4},
    'senior-professor': {'rate_mult': 0.90, 'pitch_add': -3},
    'old':              {'rate_mult': 0.80, 'pitch_add': -5},
    'young':            {'rate_mult': 1.05, 'pitch_add': 2},

    # ── Normal & Studio ──
    'normal-f1':        {'rate_mult': 1.00, 'pitch_add': 0},
    'normal-m1':        {'rate_mult': 1.00, 'pitch_add': -1},
    'normal-f2':        {'rate_mult': 1.05, 'pitch_add': 1},
    'normal-m2':        {'rate_mult': 1.05, 'pitch_add': 0},
    'normal-studio-f1': {'rate_mult': 1.00, 'pitch_add': 0},
    'normal-studio-m1': {'rate_mult': 1.00, 'pitch_add': -2},
    'normal-casual-f':  {'rate_mult': 1.10, 'pitch_add': 2},
    'normal-casual-m':  {'rate_mult': 1.10, 'pitch_add': 0},
    'normal-podcast-f': {'rate_mult': 0.95, 'pitch_add': -1},
    'normal-podcast-m': {'rate_mult': 0.95, 'pitch_add': -3},

    # ── Soft & Whisper ──
    'soft-f1':          {'rate_mult': 0.78, 'pitch_add': 3},
    'soft-m1':          {'rate_mult': 0.80, 'pitch_add': -3},
    'soft-asmr-f1':     {'rate_mult': 0.72, 'pitch_add': 4},
    'soft-asmr-m1':     {'rate_mult': 0.74, 'pitch_add': -2},
    'soft-meditation-f':{'rate_mult': 0.78, 'pitch_add': 1},
    'soft-meditation-m':{'rate_mult': 0.78, 'pitch_add': -4},
    'soft-lullaby-f':   {'rate_mult': 0.75, 'pitch_add': 2},
    'soft-counselor-f': {'rate_mult': 0.86, 'pitch_add': 1},
    'soft-counselor-m': {'rate_mult': 0.85, 'pitch_add': -2},
    'soft-silk-f':      {'rate_mult': 0.82, 'pitch_add': 2},
    'soft-velvet-m':    {'rate_mult': 0.80, 'pitch_add': -5},
    'soft-quiet-f':     {'rate_mult': 0.80, 'pitch_add': 3},
    'soft-quiet-m':     {'rate_mult': 0.80, 'pitch_add': -3},

    # ── Hard & Action ──
    'hard-trailer-m1':  {'rate_mult': 0.84, 'pitch_add': -7},
    'hard-trailer-f1':  {'rate_mult': 0.88, 'pitch_add': -3},
    'hard-action-m':    {'rate_mult': 1.15, 'pitch_add': -4},
    'hard-action-f':    {'rate_mult': 1.15, 'pitch_add': -1},
    'hard-hype-m':      {'rate_mult': 1.25, 'pitch_add': 3},
    'hard-sports-m':    {'rate_mult': 1.28, 'pitch_add': 2},
    'hard-gamer-m':     {'rate_mult': 1.22, 'pitch_add': 2},
    'hard-gamer-f':     {'rate_mult': 1.22, 'pitch_add': 3},
    'hard-commander-m': {'rate_mult': 0.88, 'pitch_add': -6},
    'hard-heavy-bass':  {'rate_mult': 0.78, 'pitch_add': -8},
    'hard-breaking-f':  {'rate_mult': 1.16, 'pitch_add': 2},
    'hard-breaking-m':  {'rate_mult': 1.16, 'pitch_add': -2},
    'hard-power-orator':{'rate_mult': 0.94, 'pitch_add': -5},

    # ── Expressive & Emo ──
    'emo-cheerful-f':   {'rate_mult': 1.10, 'pitch_add': 3},
    'emo-cheerful-m':   {'rate_mult': 1.12, 'pitch_add': 2},
    'emo-sad-f':        {'rate_mult': 0.80, 'pitch_add': -2},
    'emo-sad-m':        {'rate_mult': 0.80, 'pitch_add': -4},
    'emo-angry-f':      {'rate_mult': 1.14, 'pitch_add': 2},
    'emo-angry-m':      {'rate_mult': 1.14, 'pitch_add': -3},
    'emo-excited-f':    {'rate_mult': 1.24, 'pitch_add': 5},
    'emo-excited-m':    {'rate_mult': 1.24, 'pitch_add': 4},
    'emo-friendly-f':   {'rate_mult': 1.04, 'pitch_add': 2},
    'emo-friendly-m':   {'rate_mult': 1.04, 'pitch_add': 1},
    'emo-empathetic-f': {'rate_mult': 0.90, 'pitch_add': 1},
    'emo-suspense-f':   {'rate_mult': 0.86, 'pitch_add': -2},
    'emo-suspense-m':   {'rate_mult': 0.84, 'pitch_add': -6},
    'emo-hopeful-f':    {'rate_mult': 1.04, 'pitch_add': 2},

    # ── News & Story ──
    'news-anchor-f':    {'rate_mult': 1.06, 'pitch_add': 0},
    'news-anchor-m':    {'rate_mult': 1.06, 'pitch_add': -2},
    'news-casual-f':    {'rate_mult': 1.08, 'pitch_add': 1},
    'news-casual-m':    {'rate_mult': 1.08, 'pitch_add': 0},
    'news-formal-f':    {'rate_mult': 0.98, 'pitch_add': -1},
    'news-formal-m':    {'rate_mult': 0.98, 'pitch_add': -4},
    'story-docu-f':     {'rate_mult': 0.92, 'pitch_add': -1},
    'story-docu-m':     {'rate_mult': 0.90, 'pitch_add': -5},
    'story-relaxed-f':  {'rate_mult': 0.90, 'pitch_add': 1},
    'story-relaxed-m':  {'rate_mult': 0.90, 'pitch_add': -3},
    'story-poetry-f':   {'rate_mult': 0.88, 'pitch_add': 2},
    'story-mythic-m':   {'rate_mult': 0.82, 'pitch_add': -6},

    # ── Professional & Commercial ──
    'pro-elearning-f':  {'rate_mult': 0.96, 'pitch_add': 1},
    'pro-elearning-m':  {'rate_mult': 0.96, 'pitch_add': -2},
    'pro-audiobook-f':  {'rate_mult': 0.94, 'pitch_add': 0},
    'pro-audiobook-m':  {'rate_mult': 0.92, 'pitch_add': -3},
    'pro-commercial-f': {'rate_mult': 1.14, 'pitch_add': 3},
    'pro-commercial-m': {'rate_mult': 1.14, 'pitch_add': 2},
    'pro-assistant-f':  {'rate_mult': 1.05, 'pitch_add': 1},
    'pro-assistant-m':  {'rate_mult': 1.05, 'pitch_add': -1},
    'pro-support-f':    {'rate_mult': 0.98, 'pitch_add': 2},
    'pro-ivr-f':        {'rate_mult': 0.92, 'pitch_add': 0},
    'pro-presentation': {'rate_mult': 1.02, 'pitch_add': -2},
    'pro-motivation-m': {'rate_mult': 1.08, 'pitch_add': -3},

    # ── Characters ──
    'char-anime-f':     {'rate_mult': 1.25, 'pitch_add': 6},
    'char-anime-hero':  {'rate_mult': 1.22, 'pitch_add': 3},
    'char-robot-ai':    {'rate_mult': 1.08, 'pitch_add': -2},
    'char-cyborg-m':    {'rate_mult': 0.90, 'pitch_add': -7},
    'char-chipmunk':    {'rate_mult': 1.25, 'pitch_add': 8},
    'char-giant-deep':  {'rate_mult': 0.78, 'pitch_add': -8},
    'char-pirate-m':    {'rate_mult': 0.95, 'pitch_add': -4},
    'char-wizard-m':    {'rate_mult': 0.84, 'pitch_add': -6},
    'char-villain-m':   {'rate_mult': 0.90, 'pitch_add': -6},
    'char-fairy-f':     {'rate_mult': 1.18, 'pitch_add': 6},
    'char-detective':   {'rate_mult': 0.95, 'pitch_add': -3},
    'char-royal-f':     {'rate_mult': 0.95, 'pitch_add': 0},
}


def apply_voice_type_modifiers(voice_type, base_rate, base_pitch):
    """Apply pitch and rate offsets to simulate distinct voices from a single model without double-distortion."""
    try:
        r = float(base_rate)
    except Exception:
        r = 1.0
    try:
        p = int(float(base_pitch))
    except Exception:
        p = 0
        
    vt = str(voice_type or '').strip().lower()

    # The top 5 female and top 5 male voices are 100% original natural voices - NEVER alter rate/pitch!
    if vt in ('female-1', 'female-2', 'female-3', 'female-4', 'female-5',
              'male-1', 'male-2', 'male-3', 'male-4', 'male-5'):
        return str(r), str(p)

    # Prevent double-modification:
    # If base_rate == 1.0 and base_pitch == 0 (caller sent default values), apply the character modifier.
    # If frontend already sent specific slider values (e.g. rate != 1.0 or pitch != 0), do NOT compound/double-apply!
    if vt in VOICE_TYPE_MODIFIERS:
        mod = VOICE_TYPE_MODIFIERS[vt]
        if r == 1.0 and p == 0:
            r = round(mod['rate_mult'], 2)
            p = mod['pitch_add']
    else:
        # Fallback heuristic for other stylistic/character voices only when at default
        if r == 1.0 and p == 0:
            if 'kid' in vt or 'toddler' in vt or 'chipmunk' in vt:
                r = 1.12
                p = 4
            elif 'teen' in vt:
                r = 1.04
                p = 2
            elif 'senior' in vt or 'old' in vt or 'wise' in vt or 'grandfather' in vt or 'grandmother' in vt:
                r = 0.88
                p = -3
            elif 'giant' in vt or 'villain' in vt or 'bass' in vt:
                r = 0.85
                p = -4
            elif 'anime' in vt or 'fairy' in vt:
                r = 1.10
                p = 3
            elif 'news' in vt or 'commentary' in vt:
                r = 1.06
                p = 0
        
    return str(r), str(p)


SUPPORTED_TTS_LANGUAGES = frozenset(COMPLETE_VOICE_CATALOG) | frozenset(
    language_code for language_code, _voice_id in VOICE_MAPPING
)
SUPPORTED_TTS_VOICES = frozenset(VOICE_TYPE_MODIFIERS) | frozenset(
    voice_id for _language_code, voice_id in VOICE_MAPPING
)


def validate_tts_options(language, voice_type, rate, pitch, volume, style, fmt=None):
    if not isinstance(language, str) or language not in SUPPORTED_TTS_LANGUAGES:
        raise ValueError('Choose a supported language and locale.')
    if not isinstance(voice_type, str) or voice_type not in SUPPORTED_TTS_VOICES:
        raise ValueError('Choose one of the available voice profiles.')
    if not isinstance(style, str) or style not in STYLE_MAP:
        raise ValueError('Choose one of the available speaking styles.')
    if fmt is not None and fmt not in {'mp3', 'wav'}:
        raise ValueError('Choose MP3 or WAV audio format.')

    try:
        parsed = {
            'rate': float(rate),
            'pitch': float(pitch),
            'volume': float(volume),
        }
    except (TypeError, ValueError):
        raise ValueError('Rate, pitch, and volume must be numeric.')
    if not all(math.isfinite(value) for value in parsed.values()):
        raise ValueError('Rate, pitch, and volume must be finite numbers.')
    if not 0.5 <= parsed['rate'] <= 2.0:
        raise ValueError('Speech rate must be between 0.5x and 2.0x.')
    if not -10 <= parsed['pitch'] <= 10:
        raise ValueError('Pitch must be between -10 and +10.')
    if not 0 <= parsed['volume'] <= 100:
        raise ValueError('Volume must be between 0 and 100.')
    return parsed



@app.route('/generate', methods=['POST'])
def generate():
    if not any([EDGE_AVAILABLE, GTTS_AVAILABLE, PYTTSX3_AVAILABLE]):
        return jsonify({'error': 'Speech generation is temporarily unavailable. Please try again later.'}), 503

    try:
        text       = request.form.get('text', '').strip()
        lang       = request.form.get('language', 'en-US')
        voice_type = request.form.get('voice_type', 'female-1')
        rate       = request.form.get('rate', '1.0')
        pitch      = request.form.get('pitch', '0')
        volume     = request.form.get('volume', '100')
        style      = request.form.get('style', 'general')
        fmt        = request.form.get('format', 'mp3')
        natural_mode = request.form.get('natural_mode', 'true').lower() in ('true', '1', 'yes', 'on')

        if not text:
            return jsonify({'error': 'Please enter text to convert'}), 400
        if len(text) > 5000:
            return jsonify({'error': 'Text too long. Max 5000 characters.'}), 400
        lang = lang.strip()
        voice_type = voice_type.strip()
        style = style.strip()
        fmt = fmt.strip().lower()
        try:
            controls = validate_tts_options(lang, voice_type, rate, pitch, volume, style, fmt)
        except ValueError as validation_error:
            return jsonify({'error': str(validation_error)}), 400
        rate = str(controls['rate'])
        pitch = str(controls['pitch'])
        volume = str(controls['volume'])

        # Smart language auto-alignment: ONLY if the user left the dropdown at default 'en-US'
        # and entered non-Latin script (Devanagari, Arabic, Cyrillic, CJK, etc.)
        # NEVER override a user's intentional language choice (e.g. hi-IN, mr-IN, es-ES, fr-FR)
        if lang == 'en-US' and request.form.get('language_selected') != 'true':
            detected_lang = detect_text_language(text)
            if detected_lang and detected_lang != 'en-US':
                is_non_latin = any(ord(c) > 0x0600 for c in text if c.isalpha())
                if is_non_latin:
                    logging.info(f"Auto-aligned TTS language from default 'en-US' to '{detected_lang}' for non-Latin text")
                    lang = detected_lang

        # Apply voice modifiers so characters sound unique even if mapping to the same base neural voice
        rate, pitch = apply_voice_type_modifiers(voice_type, rate, pitch)

        voice = get_voice(lang, voice_type)

        # ✅ Build correct edge-tts parameter strings
        rate_str   = build_rate(rate)
        pitch_str  = build_pitch(pitch)
        volume_str = build_volume(volume)

        logging.info(
            f"TTS request → lang={lang} voice={voice} "
            f"rate={rate}→{rate_str} pitch={pitch}→{pitch_str} "
            f"vol={volume}→{volume_str} style={style}"
        )

        filename = f"vp_{uuid.uuid4().hex}.mp3"
        filepath = os.path.join(TEMP_FOLDER, filename)
        success  = False
        method   = "none"
        edge_applied_style = 'general'

        # ── 1. edge-tts ──────────────────────────────────────
        if EDGE_AVAILABLE:
            ok = asyncio.run(_generate_edge(
                text, voice, rate_str, pitch_str, volume_str, style, filepath,
                natural_mode=natural_mode
            ))
            if not ok:
                # Retry with primary native neural voice before falling back to gTTS
                primary = COMPLETE_VOICE_CATALOG.get(lang, {}).get(
                    'primary_male' if determine_voice_gender(voice_type) == 'male' else 'primary_female'
                )
                if primary and primary != voice:
                    logging.info(f"Retrying edge-tts with primary voice {primary}...")
                    ok = asyncio.run(_generate_edge(
                        text, primary, "+0%", "+0Hz", "+0%", "general", filepath,
                        natural_mode=False
                    ))
            if ok:
                success = True
                method  = "Edge TTS"
                edge_applied_style = ok
            else:
                logging.warning("Edge TTS failed, trying gTTS fallback")

        # ── 2. gTTS fallback ─────────────────────────────────
        if not success and GTTS_AVAILABLE:
            try:
                gtts_lang = GTTS_LANG_MAP.get(lang, lang.split('-')[0])
                slow = float(rate) < 0.85
                gTTS(text=text, lang=gtts_lang, slow=slow).save(filepath)
                if os.path.exists(filepath) and os.path.getsize(filepath) > 500:
                    gender = determine_voice_gender(voice_type)
                    is_top10 = voice_type in ('female-1','female-2','female-3','female-4','female-5',
                                              'male-1','male-2','male-3','male-4','male-5')
                    if not is_top10:
                        if gender == 'male':
                            shift = -6.0 if any(k in voice_type for k in ['senior', 'deep', 'bass', 'authority']) else -4.0
                            _pitch_shift_audio_file(filepath, shift)
                        elif 'kid' in voice_type:
                            _pitch_shift_audio_file(filepath, +3.5)
                    success = True
                    method  = "Google TTS"
                    logging.info("gTTS fallback OK (Gender-adapted)")
            except Exception as e:
                logging.error(f"gTTS error: {e}")

        # ── 3. pyttsx3 fallback ──────────────────────────────
        if not success and PYTTSX3_AVAILABLE:
            try:
                engine = pyttsx3.init()
                # pyttsx3 rate: default ~200 wpm. Scale by user rate.
                engine.setProperty('rate', int(float(rate) * 175))
                engine.save_to_file(text, filepath)
                engine.runAndWait()
                if os.path.exists(filepath) and os.path.getsize(filepath) > 500:
                    success = True
                    method  = "System TTS"
            except Exception as e:
                logging.error(f"pyttsx3 error: {e}")

        if not success:
            return jsonify({'error': 'Audio generation failed. Please try again.'}), 500

        if fmt == 'wav':
            convert_audio_to_wav(filepath)
        audio_data = audio_to_base64(filepath, fmt)
        _record_generation(lang)
        try:
            os.remove(filepath)
        except Exception:
            pass

        return jsonify({
            "success":    True,
            "audio_data": audio_data,
            "filename":   f"voicepro_{lang}_{voice_type}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.{fmt}",
            "method":     method,
            "voice_used": voice,
            "language":   lang,
            "voice_type": voice_type,
            # echo back applied values for debugging
            "applied_rate":  rate_str,
            "applied_pitch": pitch_str,
            "applied_vol":   volume_str,
            "applied_style": edge_applied_style if method == 'Edge TTS' else 'general',
            "format": fmt,
        })

    except AudioResponseTooLarge:
        filepath = locals().get('filepath')
        if filepath and os.path.exists(filepath):
            os.remove(filepath)
        return jsonify({'error': 'This audio is too large to return from the current hosting plan. Try MP3 or use a shorter script.'}), 413
    except Exception as e:
        filepath = locals().get('filepath')
        if filepath and os.path.exists(filepath):
            try:
                os.remove(filepath)
            except OSError:
                pass
        logging.error(f"Generate error: {e}", exc_info=True)
        return jsonify({'error': 'Audio generation failed. Please try again in a moment.'}), 500


@app.route('/convert', methods=['POST'])
def convert():
    return generate()


@app.route('/preview-voice', methods=['POST'])
def preview_voice():
    try:
        data       = request.get_json() or {}
        lang       = data.get('language', 'en-US')
        voice_type = data.get('voice_type', 'female-1')
        raw_rate   = data.get('rate', 1.0)
        raw_pitch  = data.get('pitch', 0)
        style      = data.get('style', 'general')
        try:
            controls = validate_tts_options(lang, voice_type, raw_rate, raw_pitch, 100, style)
        except ValueError as validation_error:
            return jsonify({"success": False, "error": str(validation_error)}), 400
        if not EDGE_AVAILABLE and not GTTS_AVAILABLE:
            return jsonify({"success": False, "error": "Voice previews are temporarily unavailable."}), 503
        text       = SAMPLE_TEXTS.get(lang) or SAMPLE_TEXTS.get(lang.split('-')[0]) or DEFAULT_SAMPLE

        # Apply voice modifiers so preview matches the specific voice variant!
        rate, pitch = apply_voice_type_modifiers(voice_type, controls['rate'], controls['pitch'])
        voice = get_voice(lang, voice_type)

        filepath  = os.path.join(TEMP_FOLDER, f"prev_{uuid.uuid4().hex}.mp3")
        rate_str  = build_rate(rate)
        pitch_str = build_pitch(pitch)
        edge_applied_style = 'general'
        ok = False
        if EDGE_AVAILABLE:
            ok = asyncio.run(_generate_edge(text, voice, rate_str, pitch_str, "+0%", style, filepath))
            if ok:
                edge_applied_style = ok
            else:
                # Fallback retry with default rate/pitch
                ok = asyncio.run(_generate_edge(text, voice, "+0%", "+0Hz", "+0%", style, filepath))
                if ok:
                    edge_applied_style = ok

        if not ok and GTTS_AVAILABLE:
            try:
                gtts_lang = GTTS_LANG_MAP.get(lang, lang.split('-')[0])
                gTTS(text=text, lang=gtts_lang).save(filepath)
                if os.path.exists(filepath) and os.path.getsize(filepath) > 500:
                    gender = determine_voice_gender(voice_type)
                    if gender == 'male':
                        shift = -6.0 if any(k in voice_type for k in ['senior', 'deep', 'bass', 'authority']) else -4.0
                        _pitch_shift_audio_file(filepath, shift)
                    elif 'kid' in voice_type:
                        _pitch_shift_audio_file(filepath, +3.5)
                    ok = True
            except Exception as ge:
                logging.warning(f"Preview gTTS fallback error: {ge}")

        if not ok:
            return jsonify({"success": False, "error": "Preview generation failed"})

        audio_data = audio_to_base64(filepath)
        try:
            os.remove(filepath)
        except Exception:
            pass

        return jsonify({
            "success": True,
            "audio_data": audio_data,
            "voice": voice,
            "language": lang,
            "voice_type": voice_type,
            "applied_style": edge_applied_style,
        })

    except AudioResponseTooLarge:
        return jsonify({"success": False, "error": "Preview audio is unavailable right now."}), 413
    except Exception as e:
        logging.error(f"Preview error: {e}")
        return jsonify({"success": False, "error": "Preview generation failed. Please try again."}), 500


# ─────────────────────────────────────────────
#  Open-Source Voice Cloning (Coqui XTTS-v2)
# ─────────────────────────────────────────────
XTTS_MODEL = None
XTTS_INITIALIZING = False

def get_xtts_model():
    global XTTS_MODEL, XTTS_INITIALIZING
    if XTTS_MODEL is not None:
        return XTTS_MODEL
    try:
        # Only initialize if explicitly enabled or if local model weights are present on disk
        xtts_cache_dir = os.path.expanduser(r'~\AppData\Local\tts\tts_models--multilingual--multi-dataset--xtts_v2')
        weights_exist = os.path.exists(os.path.join(xtts_cache_dir, 'model.pth'))
        if not weights_exist and os.getenv("ENABLE_LOCAL_XTTS") != "1":
            return None

        os.environ["COQUI_TOS_AGREED"] = "1"
        import torch
        import transformers.utils.import_utils
        import transformers.pytorch_utils
        
        # Apply compatibility monkeypatches for PyTorch 2.x & Transformers
        transformers.utils.import_utils.is_torchcodec_available = lambda: True
        if not hasattr(transformers.pytorch_utils, 'isin_mps_friendly'):
            transformers.pytorch_utils.isin_mps_friendly = getattr(torch, 'isin', lambda elements, test_elements: elements)
            
        from TTS.api import TTS
        device = "cuda" if torch.cuda.is_available() else "cpu"
        logging.info(f"Loading Coqui XTTS-v2 Voice Cloning Model on {device}...")
        XTTS_MODEL = TTS(model_name="tts_models/multilingual/multi-dataset/xtts_v2", progress_bar=False).to(device)
        logging.info("[OK] XTTS-v2 Voice Cloning model loaded successfully!")
        return XTTS_MODEL
    except Exception as e:
        logging.info(f"[INFO] Coqui TTS model initialization info: {e}")
        return None


def analyze_voice_sample(audio_path):
    """
    Extract multi-dimensional vocal characteristics:
    1. Fundamental Pitch F0 (autocorrelation, median F0, pitch variance)
    2. Speaking Tempo / Cadence (speech burst rate / syllables per second)
    3. Vocal Timbre / Brightness (spectral centroid via FFT)
    4. Gender classification (Male / Female)
    """
    default_profile = {
        'median_f0': 125.0,
        'gender': 'male',
        'is_male': True,
        'voice_type': 'male-1',
        'pitch_str': '+0Hz',
        'rate_str': '+0%',
        'timbre': 'balanced',
        'tempo_rate_str': '+0%',
        'syllables_per_sec': 3.8,
        'spectral_centroid': 1800.0,
    }
    
    try:
        import numpy as np

        samples = None
        sample_rate = 16000

        # Method 1: miniaudio (handles MP3, WAV, FLAC, OGG without external ffmpeg)
        try:
            import miniaudio
            decoded = miniaudio.decode_file(
                audio_path,
                output_format=miniaudio.SampleFormat.SIGNED16,
                nchannels=1,
                sample_rate=16000
            )
            samples = np.frombuffer(decoded.samples, dtype=np.int16)
            sample_rate = 16000
        except Exception as e:
            logging.info(f"miniaudio decode fallback: {e}")

        # Method 2: scipy wav reader
        if samples is None:
            try:
                import scipy.io.wavfile as wav
                sr, y = wav.read(audio_path)
                if y.ndim > 1:
                    y = y.mean(axis=1)
                samples = y.astype(np.int16)
                sample_rate = sr
            except Exception:
                pass

        if samples is None or len(samples) < 800:
            return default_profile

        # 1. Pitch extraction via vectorized autocorrelation
        window_size = int(sample_rate * 0.030)
        hop_size = int(sample_rate * 0.015)
        min_lag = max(1, int(sample_rate / 350))
        max_lag = min(window_size - 1, int(sample_rate / 75))

        f0_estimates = []
        for start in range(0, len(samples) - window_size, hop_size):
            window = samples[start:start + window_size].astype(np.float32)
            rms = np.sqrt(np.mean(window ** 2))
            if rms < 250:
                continue

            corr = np.correlate(window, window, mode='full')
            corr = corr[len(window) - 1:]

            lag_slice = corr[min_lag:max_lag]
            if len(lag_slice) == 0:
                continue

            best_idx = int(np.argmax(lag_slice))
            best_lag = min_lag + best_idx

            if corr[0] > 0 and corr[best_lag] > (0.35 * corr[0]):
                f0 = sample_rate / best_lag
                if 75 <= f0 <= 350:
                    f0_estimates.append(f0)

        median_f0 = float(np.median(f0_estimates)) if f0_estimates else 125.0
        is_male = median_f0 < 165.0
        gender = 'male' if is_male else 'female'
        voice_type = 'male-1' if is_male else 'female-1'

        # 2. Speaking Tempo / Cadence analysis (syllables / energy peaks per second)
        frame_len = int(sample_rate * 0.040)
        frame_hop = int(sample_rate * 0.020)
        energies = []
        for i in range(0, len(samples) - frame_len, frame_hop):
            win = samples[i:i + frame_len].astype(np.float32)
            energies.append(np.sqrt(np.mean(win ** 2)))
        
        energies = np.array(energies) if energies else np.array([300.0])
        mean_energy = float(np.mean(energies))
        thresh = max(150.0, mean_energy * 0.65)
        
        peaks = 0
        in_peak = False
        for e in energies:
            if e > thresh and not in_peak:
                peaks += 1
                in_peak = True
            elif e < thresh * 0.5:
                in_peak = False
                
        duration_sec = max(0.5, len(samples) / float(sample_rate))
        syllables_per_sec = float(peaks / duration_sec)
        
        # Human average speech rate ~ 3.6 to 4.2 bursts/sec
        if syllables_per_sec > 4.6:
            tempo_pct = min(22, int((syllables_per_sec - 4.0) * 12))
            tempo_rate_str = f"+{tempo_pct}%"
        elif syllables_per_sec < 3.0:
            tempo_pct = min(20, int((3.8 - syllables_per_sec) * 12))
            tempo_rate_str = f"-{tempo_pct}%"
        else:
            tempo_rate_str = "+0%"

        # 3. Timbre / Spectral Centroid analysis (warmth vs brightness)
        sample_slice = samples[:min(len(samples), sample_rate * 4)].astype(np.float32)
        fft_vals = np.abs(np.fft.rfft(sample_slice))
        freqs = np.fft.rfftfreq(len(sample_slice), 1.0 / sample_rate)
        sum_fft = np.sum(fft_vals) + 1e-9
        spectral_centroid = float(np.sum(freqs * fft_vals) / sum_fft)

        if spectral_centroid < 1500.0:
            timbre = 'deep'
        elif spectral_centroid > 2350.0:
            timbre = 'bright'
        else:
            timbre = 'balanced'

        return {
            'median_f0': median_f0,
            'gender': gender,
            'is_male': is_male,
            'voice_type': voice_type,
            'rate_str': tempo_rate_str,
            'tempo_rate_str': tempo_rate_str,
            'syllables_per_sec': round(syllables_per_sec, 2),
            'timbre': timbre,
            'spectral_centroid': round(spectral_centroid, 1)
        }
    except Exception as e:
        logging.warning(f"Voice analysis fallback: {e}")
        return default_profile


@app.route('/api/clone-voice', methods=['POST'])
@app.route('/clone-voice', methods=['POST'])
def clone_voice():
    try:
        import numpy as np
        import re

        text = request.form.get('text', '').strip()
        raw_lang = request.form.get('language', 'auto').strip()
        gender_override = request.form.get('gender', 'auto').strip().lower()
        voice_name = request.form.get('voice_name', 'My Custom Voice').strip()
        pitch_param = request.form.get('pitch', '0').strip()
        rate_param = request.form.get('rate', '0').strip()
        
        if not text:
            return jsonify({"success": False, "error": "Please enter the target text to speak."}), 400
        if len(text) > 5000:
            return jsonify({"success": False, "error": "Text too long. Max 5000 characters."}), 400
            
        if 'reference_audio' not in request.files:
            return jsonify({"success": False, "error": "Please record or upload a voice sample (5-15s)."}), 400
            
        audio_file = request.files['reference_audio']
        if audio_file.filename == '':
            return jsonify({"success": False, "error": "Reference audio file is empty."}), 400

        try:
            audio_file.stream.seek(0, os.SEEK_END)
            audio_size = audio_file.stream.tell()
            audio_file.stream.seek(0)
        except (OSError, AttributeError):
            return jsonify({"success": False, "error": "Could not read the uploaded audio file."}), 400
        if audio_size <= 0:
            return jsonify({"success": False, "error": "Reference audio file is empty."}), 400
        if audio_size > MAX_REFERENCE_AUDIO_BYTES:
            return jsonify({"success": False, "error": "Voice sample exceeds the 10 MiB upload limit."}), 413

        ext = os.path.splitext(audio_file.filename)[1].lower()
        if ext not in {'.wav', '.mp3', '.m4a', '.ogg', '.flac', '.webm', '.aac'}:
            return jsonify({"success": False, "error": "Unsupported audio file type."}), 400
        ref_temp_path = os.path.join(TEMP_FOLDER, f"ref_{uuid.uuid4().hex}{ext}")
        audio_file.save(ref_temp_path)
        
        # Analyze user voice profile from the recorded audio sample
        profile = analyze_voice_sample(ref_temp_path)
        
        # Apply gender override if user explicitly specified
        if gender_override == 'male':
            profile['is_male'] = True
            profile['gender'] = 'male'
            profile['voice_type'] = 'male-1'
        elif gender_override == 'female':
            profile['is_male'] = False
            profile['gender'] = 'female'
            profile['voice_type'] = 'female-1'

        # Auto-detect language from text if requested or empty
        detected_lang = detect_text_language(text)
        if not raw_lang or raw_lang.lower() in ('auto', 'auto-detect', 'detect', ''):
            language = detected_lang
        else:
            language = raw_lang
            
        logging.info(f"[CLONE] Profile: Gender={profile['gender']}, F0={profile['median_f0']:.1f}Hz, Lang={language} (Detected: {detected_lang}), Override={gender_override}")
        
        output_file_path = os.path.join(TEMP_FOLDER, f"cloned_{uuid.uuid4().hex}.mp3")
        generated_method = None
        
        # 0. Try Custom Dedicated FastAPI Voice Clone Server if configured
        custom_api_url = os.getenv("CUSTOM_HF_API_URL", "").strip().rstrip("/")
        if custom_api_url:
            try:
                logging.info(f"[CLONE] Calling Custom FastAPI Voice Clone Server at {custom_api_url}...")
                with open(ref_temp_path, "rb") as rf:
                    files = {"ref_audio": (os.path.basename(ref_temp_path), rf, "audio/wav")}
                    payload = {"gen_text": text, "speed": "1.0", "return_base64": "true"}
                    resp = requests.post(f"{custom_api_url}/clone", files=files, data=payload, timeout=25)
                if resp.status_code == 200:
                    rjson = resp.json()
                    if rjson.get("success") and rjson.get("audio_base64"):
                        raw_bytes = base64.b64decode(rjson["audio_base64"])
                        with open(output_file_path, "wb") as out_f:
                            out_f.write(raw_bytes)
                        generated_method = f"Dedicated FastAPI AI Voice Clone ({profile['gender'].capitalize()})"
                        logging.info("[CLONE] Custom FastAPI Voice Clone succeeded!")
            except Exception as cust_err:
                logging.warning(f"[CLONE] Custom FastAPI engine failed, falling back: {cust_err}")

        f5_space = os.getenv("F5_TTS_SPACE", "").strip()
        if not generated_method and f5_space:
            f5_job = None
            try:
                from gradio_client import Client, handle_file

                hf_token = os.getenv("HF_TOKEN") or os.getenv("HUGGINGFACE_TOKEN") or None
                f5_client = Client(
                    f5_space, token=hf_token, verbose=False, max_workers=2,
                    httpx_kwargs={"timeout": 8.0}, analytics_enabled=False,
                )
                f5_job = f5_client.submit(
                    ref_audio=handle_file(ref_temp_path), ref_text="", gen_text=text,
                    remove_silence=True, api_name="/predict",
                )
                result = f5_job.result(timeout=15.0)
                res_path = result[0] if isinstance(result, (tuple, list)) and result else result
                if isinstance(res_path, str) and os.path.isfile(res_path) and os.path.getsize(res_path) > 1000:
                    import shutil
                    shutil.copyfile(res_path, output_file_path)
                    generated_method = f"F5-TTS Zero-Shot AI Voice Clone ({profile['gender'].capitalize()})"
                    logging.info(f"[CLONE] F5-TTS Neural Cloning successful -> {output_file_path}")
            except TimeoutError:
                if f5_job is not None:
                    try:
                        f5_job.cancel()
                    except Exception:
                        logging.info("[CLONE] Could not cancel the timed-out F5-TTS job.")
                logging.warning("[CLONE] F5-TTS response timed out. Trying local or neural voice matching.")
            except Exception as f5_err:
                logging.warning(f"[CLONE] F5-TTS Neural Cloning fallback: {f5_err}")


        # 2. Try local XTTS model if available
        if not generated_method and not IS_VERCEL:
            try:
                model = get_xtts_model()
                if model is not None:
                    lang_map = {
                        'en-us': 'en', 'en-gb': 'en', 'en-au': 'en', 'en-in': 'en', 'en': 'en',
                        'hi-in': 'hi', 'hi': 'hi',
                        'es-es': 'es', 'es-mx': 'es', 'es': 'es',
                        'fr-fr': 'fr', 'fr-ca': 'fr', 'fr': 'fr',
                        'de-de': 'de', 'de': 'de',
                        'it-it': 'it', 'it': 'it',
                        'pt-br': 'pt', 'pt-pt': 'pt', 'pt': 'pt',
                        'pl-pl': 'pl', 'pl': 'pl',
                        'tr-tr': 'tr', 'tr': 'tr',
                        'ru-ru': 'ru', 'ru': 'ru',
                        'nl-nl': 'nl', 'nl': 'nl',
                        'cs-cz': 'cs', 'cs': 'cs',
                        'ar-sa': 'ar', 'ar-ae': 'ar', 'ar': 'ar',
                        'zh-cn': 'zh-cn', 'zh': 'zh-cn',
                        'hu-hu': 'hu', 'hu': 'hu',
                        'ko-kr': 'ko', 'ko': 'ko',
                        'ja-jp': 'ja', 'ja': 'ja'
                    }
                    xtts_lang = lang_map.get(language.lower(), language.split('-')[0] if '-' in language else language)
                    if xtts_lang not in ['en', 'es', 'fr', 'de', 'it', 'pt', 'pl', 'tr', 'ru', 'nl', 'cs', 'ar', 'zh-cn', 'hu', 'ko', 'ja', 'hi']:
                        xtts_lang = 'en'
                    model.tts_to_file(
                        text=text,
                        speaker_wav=ref_temp_path,
                        language=xtts_lang,
                        file_path=output_file_path
                    )
                    if os.path.exists(output_file_path) and os.path.getsize(output_file_path) > 1000:
                        generated_method = f"Coqui XTTS-v2 Neural Voice Clone ({profile['gender'].capitalize()})"
            except Exception as xtts_err:
                logging.warning(f"[CLONE] XTTS synthesis deferred/fallback: {xtts_err}")
                generated_method = None

        if not generated_method or not os.path.exists(output_file_path) or os.path.getsize(output_file_path) < 1000:
            # 3. High-Precision Neural Voice Matching with Multi-Attribute Adaptation
            if EDGE_AVAILABLE:
                # Rich catalog of neural voices with base F0 and tonal profile across global languages
                VOICE_CATALOG_CLONE = {
                    ('en-us', 'male'): [
                        ('en-US-BrianNeural', 105.0, 'deep'),
                        ('en-US-TonyNeural', 110.0, 'deep'),
                        ('en-US-ChristopherNeural', 115.0, 'balanced'),
                        ('en-US-EricNeural', 118.0, 'bright'),
                        ('en-US-GuyNeural', 122.0, 'balanced'),
                        ('en-US-DavisNeural', 130.0, 'bright'),
                    ],
                    ('en-us', 'female'): [
                        ('en-US-MichelleNeural', 185.0, 'deep'),
                        ('en-US-SaraNeural', 192.0, 'balanced'),
                        ('en-US-JennyNeural', 198.0, 'balanced'),
                        ('en-US-AriaNeural', 208.0, 'bright'),
                        ('en-US-EmmaNeural', 215.0, 'bright'),
                        ('en-US-AnaNeural', 245.0, 'bright'),
                    ],
                    ('en-gb', 'male'): [
                        ('en-GB-RyanNeural', 114.0, 'deep'),
                        ('en-GB-ThomasNeural', 122.0, 'balanced'),
                    ],
                    ('en-gb', 'female'): [
                        ('en-GB-SoniaNeural', 195.0, 'balanced'),
                        ('en-GB-LibbyNeural', 210.0, 'bright'),
                    ],
                    ('en-in', 'male'): [
                        ('en-IN-PrabhatNeural', 118.0, 'balanced'),
                    ],
                    ('en-in', 'female'): [
                        ('en-IN-NeerjaNeural', 200.0, 'balanced'),
                    ],
                    ('hi-in', 'male'): [
                        ('hi-IN-MadhurNeural', 120.0, 'balanced'),
                    ],
                    ('hi-in', 'female'): [
                        ('hi-IN-SwaraNeural', 202.0, 'balanced'),
                    ],
                    ('mr-in', 'male'): [('mr-IN-ManoharNeural', 120.0, 'balanced')],
                    ('mr-in', 'female'): [('mr-IN-AarohiNeural', 200.0, 'balanced')],
                    ('gu-in', 'male'): [('gu-IN-NiranjanNeural', 120.0, 'balanced')],
                    ('gu-in', 'female'): [('gu-IN-DhwaniNeural', 200.0, 'balanced')],
                    ('bn-in', 'male'): [('bn-IN-BashkarNeural', 120.0, 'balanced')],
                    ('bn-in', 'female'): [('bn-IN-TanishaaNeural', 200.0, 'balanced')],
                    ('ta-in', 'male'): [('ta-IN-ValluvarNeural', 120.0, 'balanced')],
                    ('ta-in', 'female'): [('ta-IN-PallaviNeural', 200.0, 'balanced')],
                    ('te-in', 'male'): [('te-IN-MohanNeural', 120.0, 'balanced')],
                    ('te-in', 'female'): [('te-IN-ShrutiNeural', 200.0, 'balanced')],
                    ('kn-in', 'male'): [('kn-IN-GaganNeural', 120.0, 'balanced')],
                    ('kn-in', 'female'): [('kn-IN-SapnaNeural', 200.0, 'balanced')],
                    ('ml-in', 'male'): [('ml-IN-MidhunNeural', 120.0, 'balanced')],
                    ('ml-in', 'female'): [('ml-IN-SobhanaNeural', 200.0, 'balanced')],
                    ('pa-in', 'male'): [('hi-IN-MadhurNeural', 120.0, 'balanced')],
                    ('pa-in', 'female'): [('hi-IN-SwaraNeural', 200.0, 'balanced')],
                    ('ur-pk', 'male'): [('ur-PK-AsadNeural', 120.0, 'balanced')],
                    ('ur-pk', 'female'): [('ur-PK-UzmaNeural', 200.0, 'balanced')],
                    ('es-es', 'male'): [('es-ES-AlvaroNeural', 120.0, 'balanced')],
                    ('es-es', 'female'): [('es-ES-ElviraNeural', 200.0, 'balanced')],
                    ('fr-fr', 'male'): [('fr-FR-HenriNeural', 120.0, 'balanced')],
                    ('fr-fr', 'female'): [('fr-FR-DeniseNeural', 200.0, 'balanced')],
                    ('de-de', 'male'): [('de-DE-ConradNeural', 118.0, 'balanced')],
                    ('de-de', 'female'): [('de-DE-KatjaNeural', 198.0, 'balanced')],
                    ('it-it', 'male'): [('it-IT-DiegoNeural', 120.0, 'balanced')],
                    ('it-it', 'female'): [('it-IT-ElsaNeural', 200.0, 'balanced')],
                    ('pt-br', 'male'): [('pt-BR-AntonioNeural', 120.0, 'balanced')],
                    ('pt-br', 'female'): [('pt-BR-FranciscaNeural', 200.0, 'balanced')],
                    ('ru-ru', 'male'): [('ru-RU-DmitryNeural', 120.0, 'balanced')],
                    ('ru-ru', 'female'): [('ru-RU-SvetlanaNeural', 200.0, 'balanced')],
                    ('ja-jp', 'male'): [('ja-JP-KeitaNeural', 120.0, 'balanced')],
                    ('ja-jp', 'female'): [('ja-JP-NanamiNeural', 200.0, 'balanced')],
                    ('zh-cn', 'male'): [('zh-CN-YunxiNeural', 120.0, 'balanced')],
                    ('zh-cn', 'female'): [('zh-CN-XiaoxiaoNeural', 200.0, 'balanced')],
                    ('ko-kr', 'male'): [('ko-KR-InJoonNeural', 120.0, 'balanced')],
                    ('ko-kr', 'female'): [('ko-KR-SunHiNeural', 200.0, 'balanced')],
                    ('ar-sa', 'male'): [('ar-SA-HamedNeural', 120.0, 'balanced')],
                    ('ar-sa', 'female'): [('ar-SA-ZariyahNeural', 200.0, 'balanced')],
                    ('tr-tr', 'male'): [('tr-TR-AhmetNeural', 120.0, 'balanced')],
                    ('tr-tr', 'female'): [('tr-TR-EmelNeural', 200.0, 'balanced')],
                    ('nl-nl', 'male'): [('nl-NL-MaartenNeural', 120.0, 'balanced')],
                    ('nl-nl', 'female'): [('nl-NL-ColetteNeural', 200.0, 'balanced')],
                }

                lang_key = language.lower()
                gender_key = profile['gender']
                candidates = VOICE_CATALOG_CLONE.get((lang_key, gender_key))
                if not candidates and lang_key.startswith('en'):
                    candidates = VOICE_CATALOG_CLONE.get(('en-us', gender_key))

                selected_voice = None
                base_f0 = 120.0 if profile['is_male'] else 200.0

                if candidates:
                    # Select best voice candidate minimizing pitch distance and penalizing timbre mismatch
                    best_score = float('inf')
                    for c_voice, c_f0, c_timbre in candidates:
                        f0_dist = abs(c_f0 - profile['median_f0'])
                        timbre_penalty = 0.0 if c_timbre == profile['timbre'] else 6.0
                        score = f0_dist + timbre_penalty
                        if score < best_score:
                            best_score = score
                            selected_voice = c_voice
                            base_f0 = c_f0
                else:
                    selected_voice = get_voice(language, profile['voice_type'])
                    if not selected_voice:
                        selected_voice = get_voice(language, 'male-1' if profile['is_male'] else 'female-1')

                ref_f0 = profile['median_f0']
                f0_diff = ref_f0 - base_f0
                try:
                    user_pitch_hz = int(float(pitch_param))
                except Exception:
                    user_pitch_hz = 0
                f0_offset = int(max(-40, min(40, round(f0_diff)))) + user_pitch_hz
                pitch_str = f"{f0_offset:+d}Hz"

                try:
                    user_rate_pct = int(float(rate_param))
                except Exception:
                    user_rate_pct = 0
                base_rate_str = profile.get('tempo_rate_str', '+0%').replace('%', '')
                try:
                    combined_rate = int(base_rate_str) + user_rate_pct
                except Exception:
                    combined_rate = user_rate_pct
                rate_str = f"{combined_rate:+d}%" if combined_rate != 0 else "+0%"

                logging.info(f"[CLONE] Selected Neural Voice: {selected_voice} (BaseF0={base_f0}Hz, TargetF0={ref_f0:.1f}Hz, Pitch={pitch_str}, Tempo={rate_str}, Timbre={profile['timbre']})")

                ok = asyncio.run(_generate_edge(
                    text, selected_voice, rate_str=rate_str, pitch_str=pitch_str, volume_str="+0%",
                    style="general", filepath=output_file_path, natural_mode=True
                ))

                if not ok or not os.path.exists(output_file_path) or os.path.getsize(output_file_path) < 500:
                    asyncio.run(_generate_edge(
                        text, selected_voice, rate_str="+0%", pitch_str="+0Hz", volume_str="+0%",
                        style="general", filepath=output_file_path, natural_mode=False
                    ))

                if (not os.path.exists(output_file_path) or os.path.getsize(output_file_path) < 500) and GTTS_AVAILABLE:
                    try:
                        gtts_lang = GTTS_LANG_MAP.get(language, 'en')
                        gTTS(text=text, lang=gtts_lang).save(output_file_path)
                    except Exception as ge:
                        logging.warning(f"[CLONE] gTTS fallback error: {ge}")

                generated_method = "Experimental voice sample result · Provider output varies"
            else:
                return jsonify({
                    "success": False,
                    "error": "Voice sample synthesis is temporarily unavailable. Please try again later."
                }), 503

        audio_data = audio_to_base64(output_file_path, fmt='mp3')
        filename = f"voicepro_cloned_{datetime.now().strftime('%Y%m%d_%H%M%S')}.mp3"
        
        for p in [ref_temp_path, output_file_path]:
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
                
        return jsonify({
            "success": True,
            "audio_data": audio_data,
            "filename": filename,
            "method": generated_method,
            "gender": profile['gender'],
            "f0": round(profile['median_f0'], 1),
            "voice_name": voice_name,
            "language": language,
            "detected_language": detected_lang
        })
        
    except AudioResponseTooLarge:
        return jsonify({"success": False, "error": "The generated file is too large for this hosting plan. Shorten the script and retry."}), 413
    except Exception as e:
        logging.error(f"Voice Cloning Error: {e}", exc_info=True)
        return jsonify({"success": False, "error": "Voice sample processing failed. Please try again."}), 500
    finally:
        for temp_path in (locals().get('ref_temp_path'), locals().get('output_file_path')):
            try:
                if temp_path and os.path.exists(temp_path):
                    os.remove(temp_path)
            except OSError:
                logging.warning("Temporary voice processing file could not be removed")


@app.route('/api/voices/<lang>')
def voices_for_lang(lang):
    result = []
    for key, voice_name in VOICE_MAPPING.items():
        if key[0] == lang:
            result.append({"voice_type": key[1], "edge_voice": voice_name})
    return jsonify(result)


@app.route('/healthz')
def health_check():
    response = jsonify({"status": "ok"})
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    return response


@app.route('/robots.txt')
def robots_txt():
    from flask import Response
    content = "User-agent: *\nAllow: /\nSitemap: https://www.texttoaudiomp3.site/sitemap.xml\n"
    resp = Response(content, mimetype='text/plain')
    resp.headers['Cache-Control'] = 'public, max-age=86400'  # 1 day
    return resp


@app.route('/ads.txt')
def ads_txt():
    from flask import Response
    content = "google.com, pub-9707682105347147, DIRECT, f08c47fec0942fa0\n"
    return Response(content, mimetype='text/plain')


# SEO: Serve og-image.png for social sharing (Google Discover, Twitter, WhatsApp)
@app.route('/og-image.png')
def og_image():
    og_path = os.path.join(app.root_path, 'static', 'og-image.png')
    if os.path.exists(og_path):
        resp = send_from_directory(os.path.join(app.root_path, 'static'), 'og-image.png', mimetype='image/png')
        resp.headers['Cache-Control'] = 'public, max-age=2592000'  # 30 days
        return resp
    return '', 404


@app.route('/favicon.png')
@app.route('/favicon.ico')
def favicon():
    import os
    if os.path.exists(os.path.join(app.root_path, 'favicon.png')):
        return send_from_directory(app.root_path, 'favicon.png', mimetype='image/png')
    return send_from_directory(os.path.join(app.root_path, 'static'), 'favicon.png', mimetype='image/png')



# ── PWA Routes ──────────────────────────────────────
@app.route('/manifest.json')
def manifest():
    return send_from_directory(
        os.path.join(app.root_path, 'static'), 'manifest.json',
        mimetype='application/manifest+json'
    )


@app.route('/service-worker.js')
def service_worker():
    resp = send_from_directory(
        os.path.join(app.root_path, 'static'), 'service-worker.js',
        mimetype='application/javascript'
    )
    resp.headers['Service-Worker-Allowed'] = '/'
    resp.headers['Cache-Control'] = 'no-cache'
    return resp



@app.route('/audio-editor')
def audio_editor():
    return render_template('audio-editor.html')


@app.get('/samples/<filename>')
def speech_sample(filename):
    return send_from_directory(os.path.join(app.root_path, 'public', 'samples'), filename)


@app.route('/audio-editor.html')
@app.route('/editor')
def legacy_audio_editor():
    return redirect('/audio-editor', code=301)


@app.route('/voice-cloning')
def voice_cloning():
    response = app.make_response(render_template(
        'voice-cloning.html',
        max_reference_audio_bytes=MAX_REFERENCE_AUDIO_BYTES,
    ))
    response.headers['X-Robots-Tag'] = 'noindex, follow'
    return response


@app.route('/voice-cloning.html')
@app.route('/ai-voice-cloning')
def legacy_voice_cloning():
    return redirect('/voice-cloning', code=301)


@app.route('/about')
def about():
    return render_template('about.html')


@app.route('/about.html')
def legacy_about():
    return redirect('/about', code=301)


@app.route('/contact')
def contact():
    return render_template('contact.html')


@app.route('/contact.html')
def legacy_contact():
    return redirect('/contact', code=301)


@app.route('/privacy')
def privacy():
    return render_template('privacy.html')


@app.route('/privacy.html')
def legacy_privacy():
    return redirect('/privacy', code=301)


@app.route('/terms')
def terms():
    return render_template('terms.html')


@app.route('/terms.html')
def legacy_terms():
    return redirect('/terms', code=301)


@app.route('/disclaimer')
def disclaimer():
    return render_template('disclaimer.html')


@app.route('/disclaimer.html')
def legacy_disclaimer():
    return redirect('/disclaimer', code=301)


@app.route('/cookies')
def cookies():
    return render_template('cookies.html')


@app.route('/cookies.html')
def legacy_cookies():
    return redirect('/cookies', code=301)


_BLOG_ARTICLES_PATH = os.path.join(os.path.dirname(__file__), 'templates', 'blog_articles.json')
try:
    with open(_BLOG_ARTICLES_PATH, encoding='utf-8') as _blog_file:
        _BLOG_ARTICLES = json.load(_blog_file)
except (OSError, ValueError) as _blog_error:
    logging.error('Unable to load blog article catalog: %s', _blog_error)
    _BLOG_ARTICLES = []

_BLOG_BY_SLUG = {article['slug']: article for article in _BLOG_ARTICLES if article.get('slug')}


@app.route('/blog.html')
def legacy_blog_index():
    return redirect('/blog', code=301)


@app.route('/blog')
def blog():
    return render_template('blog.html', articles=_BLOG_ARTICLES)


@app.route('/blog/<slug>')
def blog_article(slug):
    article = _BLOG_BY_SLUG.get(slug)
    if not article:
        return render_template('404.html'), 404
    canonical = f"https://www.texttoaudiomp3.site/blog/{slug}"
    updated_article = {'updated': '19 November 2026', **article}
    related_articles = [
        _BLOG_BY_SLUG[related_slug]
        for related_slug in article.get('related', [])
        if related_slug in _BLOG_BY_SLUG
    ]
    breadcrumb_schema = {
        '@context': 'https://schema.org',
        '@type': 'BreadcrumbList',
        'itemListElement': [
            {'@type': 'ListItem', 'position': 1, 'name': 'Home', 'item': 'https://www.texttoaudiomp3.site/'},
            {'@type': 'ListItem', 'position': 2, 'name': 'Guides', 'item': 'https://www.texttoaudiomp3.site/blog'},
            {'@type': 'ListItem', 'position': 3, 'name': article['title'], 'item': canonical},
        ],
    }
    return render_template(
        'blog_article.html', article=updated_article, canonical=canonical,
        related_articles=related_articles, breadcrumb_schema=breadcrumb_schema,
    )


# ─── Error Handlers (AdSense Compliance) ───────────────────
@app.errorhandler(413)
def payload_too_large(error):
    sample_limit_mb = round(MAX_REFERENCE_AUDIO_BYTES / (1024 * 1024), 1)
    message = f'Request is too large. Voice samples must be {sample_limit_mb:g} MiB or smaller.'
    if request.path in ('/api/clone-voice', '/clone-voice'):
        return jsonify({'success': False, 'error': message}), 413
    if request.path in ('/generate', '/convert', '/preview-voice'):
        return jsonify({'error': 'Request is too large. Shorten the text and retry.'}), 413
    return message, 413


@app.errorhandler(404)
def page_not_found(e):
    return render_template('404.html'), 404


@app.errorhandler(500)
def server_error(e):
    return render_template('500.html'), 500


# ─── pSEO: Load manifest once at startup ───────────────────
import json as _json

_PSEO_MANIFEST = []
_manifest_path = os.path.join(os.path.dirname(__file__), 'templates', 'tts_manifest.json')
if os.path.exists(_manifest_path):
    with open(_manifest_path, encoding='utf-8') as _f:
        _PSEO_MANIFEST = _json.load(_f)
    print(f"[OK] pSEO: {len(_PSEO_MANIFEST)} language pages loaded")

_PSEO_LANGUAGE_DATA = {}
_language_data_path = os.path.join(os.path.dirname(__file__), 'templates', 'tts_language_data.json')
if os.path.exists(_language_data_path):
    with open(_language_data_path, encoding='utf-8') as _f:
        _PSEO_LANGUAGE_DATA = _json.load(_f)


# Render each language landing page from the canonical manifest. The studio remains one click away.
_PSEO_BY_SLUG = {
    entry.get('slug'): entry
    for entry in _PSEO_MANIFEST
    if isinstance(entry, dict) and entry.get('slug') and entry.get('code')
}


@app.route('/tts/<slug>')
def tts_lang_page(slug):
    entry = _PSEO_BY_SLUG.get(slug)
    if not entry:
        return render_template('404.html'), 404
    language_data = _PSEO_LANGUAGE_DATA.get(entry['code'], {})
    locale = entry['code']
    example = language_data.get('example')
    studio_url = url_for('home', language=locale, _anchor='app')
    if not example:
        return redirect(studio_url, code=301)

    voice_names = sorted({
        voice_name for (language_code, _voice_type), voice_name in VOICE_MAPPING.items()
        if language_code == locale
    })
    native_name = language_data.get('native_name') or entry['lang']
    language_part = locale.split('-')[0].lower()
    rtl_languages = {'ar', 'fa', 'he', 'ps', 'ur'}
    if language_part == 'ja':
        writing_system = 'Kanji, Hiragana, and Katakana'
    elif language_part == 'zh':
        writing_system = 'Han characters'
    elif language_part == 'ko':
        writing_system = 'Hangul'
    else:
        script_names = (
            'ARABIC', 'HEBREW', 'DEVANAGARI', 'BENGALI', 'GUJARATI', 'GURMUKHI',
            'ORIYA', 'TAMIL', 'TELUGU', 'KANNADA', 'MALAYALAM', 'THAI', 'LAO',
            'MYANMAR', 'KHMER', 'ETHIOPIC', 'GEORGIAN', 'CYRILLIC', 'GREEK', 'LATIN',
        )
        codepoint_names = [unicodedata.name(char, '') for char in native_name]
        matched_script = next((script for script in script_names if any(script in name for name in codepoint_names)), 'Unicode')
        writing_system = matched_script.title()
    text_direction = 'right to left' if language_part in rtl_languages else 'left to right'
    writing_tip = (
        f"This locale uses right-to-left text. Keep the script in its normal reading order and listen for how punctuation and numbers are spoken."
        if language_part in rtl_languages else
        f"For a clear pronunciation check, enter text in the native {writing_system} writing system and review names, abbreviations, numbers, and punctuation in the audio."
    )
    canonical = f"https://www.texttoaudiomp3.site{entry['url']}"
    description = example['intro']
    related = [
        item for item in _PSEO_MANIFEST
        if item['code'] != locale and _PSEO_LANGUAGE_DATA.get(item['code'], {}).get('example')
    ]
    schema = {
        "@context": "https://schema.org",
        "@type": "SoftwareApplication",
        "name": f"VoicePro {entry['lang']} Text to Speech Studio",
        "applicationCategory": "MultimediaApplication",
        "operatingSystem": "Any",
        "inLanguage": "en",
        "url": canonical,
        "description": description,
        "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
        "browserRequirements": "Requires JavaScript",
        "featureList": [
            f"Text to speech for the {locale} locale",
            "Configured locale voice profile selection",
            "MP3 audio generation",
        ],
    }
    breadcrumb_schema = {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Home", "item": "https://www.texttoaudiomp3.site/"},
            {"@type": "ListItem", "position": 2, "name": "Languages", "item": "https://www.texttoaudiomp3.site/languages"},
            {"@type": "ListItem", "position": 3, "name": f"{entry['lang']} ({locale})", "item": canonical},
        ],
    }
    return render_template(
        'tts_language_page.html', entry=entry, native_name=native_name,
        flag=language_data.get('flag', '🌐'), sample=language_data.get('sample'),
        example=example, studio_url=studio_url,
        writing_system=writing_system, text_direction=text_direction, writing_tip=writing_tip,
        voice_names=voice_names, related=related[:6],
        canonical=canonical, page_title=f"{entry['lang']} Text to Speech for {entry['country']} | VoicePro",
        meta_description=description, schema=schema, breadcrumb_schema=breadcrumb_schema,
    )


@app.route('/languages')
def language_directory():
    languages = []
    for entry in _PSEO_MANIFEST:
        code = entry['code']
        data = _PSEO_LANGUAGE_DATA.get(code, {})
        has_example = bool(data.get('example'))
        languages.append({
            **entry,
            'native_name': data.get('native_name', entry['lang']),
            'flag': data.get('flag', '🌐'),
            'has_example': has_example,
            'href': entry['url'] if has_example else url_for('home', language=code, _anchor='app'),
        })
    return render_template('languages.html', languages=languages)


@app.route('/tts/')
@app.route('/tts')
def tts_index():
    return redirect('/languages', code=301)


@app.route('/sitemap.xml')
def sitemap_xml():
    from flask import Response
    from xml.sax.saxutils import escape

    base = 'https://www.texttoaudiomp3.site'
    static_urls = [
        ('/', '1.0'),
        ('/languages', '0.8'),
        ('/blog', '0.7'),
        ('/audio-editor', '0.7'),
        ('/about', '0.5'),
        ('/contact', '0.4'),
        ('/privacy', '0.3'),
        ('/terms', '0.3'),
        ('/disclaimer', '0.3'),
        ('/cookies', '0.3'),
    ]
    urls_xml = [
        f"  <url><loc>{escape(base + path)}</loc><priority>{priority}</priority></url>"
        for path, priority in static_urls
    ]
    urls_xml.extend(
        f"  <url><loc>{escape(base + '/blog/' + article['slug'])}</loc><priority>0.6</priority></url>"
        for article in _BLOG_ARTICLES
    )
    urls_xml.extend(
        f"  <url><loc>{escape(base + entry['url'])}</loc><priority>0.6</priority></url>"
        for entry in _PSEO_MANIFEST
        if _PSEO_LANGUAGE_DATA.get(entry.get('code'), {}).get('example')
    )
    newline = chr(10)
    xml = '<?xml version="1.0" encoding="UTF-8"?>' + newline
    xml += '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + newline
    xml += newline.join(urls_xml)
    xml += newline + '</urlset>'
    return Response(xml, mimetype='application/xml')


if __name__ == '__main__':
    app.run(debug=os.getenv('FLASK_DEBUG') == '1', port=5000)
