import os
import sys
from pathlib import Path
import counterexamples
from task_storage import debug_root
from read_api import register_read_api, submission_rows, invalidate_submissions
import json
import math
import secrets
import subprocess
import tempfile
import re
import shutil
import zipfile
import threading
from collections import deque
from flask import Flask, request, jsonify, send_file, abort, g
from flask_cors import CORS
import time
import urllib.parse
import urllib.request
import urllib.error
import hmac
import html
import traceback
import hashlib

try:
    import redis
except Exception:
    redis = None

import firebase_admin
from line_diff import count_changed_chars, count_changed_lines
from reference_match import matches_reference
from firebase_admin import credentials, db
from firebase_admin import auth as admin_auth
from polygon_importer import PolygonImportError, parse_polygon_package
from sandbox import SandboxError, run_in_sandbox
from statement_compiler import compile_latex_statement
from telegram_admin_bot import (
    TelegramAdminBot,
    TelegramBotConfig,
    TelegramMonitor,
    configure_telegram_webhook,
)

app = Flask(__name__)

@app.before_request
def _start_request_timing():
    g.request_started_at = time.perf_counter()


def _cors_origins():
    raw = os.getenv(
        "CORS_ALLOWED_ORIGINS",
        "https://codebug.onrender.com,https://codebug.online,https://www.codebug.online,http://localhost:7777,http://127.0.0.1:7777"
    )
    return [origin.strip() for origin in raw.split(",") if origin.strip()]

CORS(app, resources={r"/*": {"origins": _cors_origins()}}, supports_credentials=False)

# Flask buffers the whole body before any handler runs, so per-field size checks are
# not a substitute for this. The Polygon importer takes the largest legitimate upload.
MAX_REQUEST_BYTES = int(os.getenv("MAX_REQUEST_BYTES", str(24 * 1024 * 1024)))
app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES

JUDGE_SCRIPT = "judge.py"
TASKS_REPO_URL = os.getenv("TASKS_REPO_URL", "git@github.com:afanasiy228/taskscodebug.git")
TASKS_REPO_DIR = os.getenv("TASKS_REPO_DIR", ".tasks_repo")
TASKS_REPO_KEY_FILE = os.getenv("TASKS_REPO_KEY_FILE", "/etc/secrets/codebug_tasks_deploy")
TASKS_SYNC_TTL = int(os.getenv("TASKS_SYNC_TTL", "300"))
TASKS_REPO_KNOWN_HOSTS = os.getenv("TASKS_REPO_KNOWN_HOSTS", os.path.expanduser("~/.ssh/known_hosts"))
TASKS_REPO_HOST_KEY_POLICY = os.getenv("TASKS_REPO_HOST_KEY_POLICY", "accept-new")
TASKS_COMMIT_NAME = os.getenv("TASKS_COMMIT_NAME", "CodeBug Admin")
TASKS_COMMIT_EMAIL = os.getenv("TASKS_COMMIT_EMAIL", "admin@codebug.local")
LAST_TASKS_SYNC = 0.0
MAX_GENERATED_TESTS = int(os.getenv("MAX_GENERATED_TESTS", "200"))
# Compressed size is not a bound on extracted size, so cap the decompressed total.
MAX_ZIP_ENTRIES = int(os.getenv("MAX_ZIP_ENTRIES", "5000"))
MAX_ZIP_ENTRY_BYTES = int(os.getenv("MAX_ZIP_ENTRY_BYTES", str(64 * 1024 * 1024)))
MAX_ZIP_TOTAL_BYTES = int(os.getenv("MAX_ZIP_TOTAL_BYTES", str(512 * 1024 * 1024)))
JUDGE_PROCESS_TIMEOUT = int(os.getenv("JUDGE_PROCESS_TIMEOUT", "120"))
SUPPORTED_LANGUAGES = {"cpp", "python"}
PROFILE_LITE_CACHE_TTL = int(os.getenv("PROFILE_LITE_CACHE_TTL", "30"))
RECOMMENDATIONS_CACHE_TTL = int(os.getenv("RECOMMENDATIONS_CACHE_TTL", "120"))
PROFILE_RUNTIME_CACHE = {}
PROFILE_RUNTIME_CACHE_LOCK = threading.Lock()
PROCESS_STARTED_AT = time.time()
RUNTIME_EVENTS = deque(maxlen=200)
RUNTIME_EVENTS_LOCK = threading.Lock()


def _cache_get(key):
    now = time.time()
    with PROFILE_RUNTIME_CACHE_LOCK:
        item = PROFILE_RUNTIME_CACHE.get(key)
        if not item:
            return None
        expires_at, value = item
        if expires_at <= now:
            PROFILE_RUNTIME_CACHE.pop(key, None)
            return None
        return value


def _cache_set(key, value, ttl):
    if ttl <= 0:
        return value
    with PROFILE_RUNTIME_CACHE_LOCK:
        PROFILE_RUNTIME_CACHE[key] = (time.time() + ttl, value)
    return value


def _cache_delete(key):
    with PROFILE_RUNTIME_CACHE_LOCK:
        PROFILE_RUNTIME_CACHE.pop(key, None)

FIREBASE_DB_URL = os.getenv("FIREBASE_DB_URL")
FIREBASE_SERVICE_ACCOUNT = os.getenv("FIREBASE_SERVICE_ACCOUNT")
FIREBASE_SERVICE_ACCOUNT_FILE = os.getenv("FIREBASE_SERVICE_ACCOUNT_FILE", "/etc/secrets/serviceAccountKey.json")
RECAPTCHA_SECRET_KEY = os.getenv("RECAPTCHA_SECRET_KEY", "")
RECAPTCHA_VERIFY_URL = os.getenv("RECAPTCHA_VERIFY_URL", "https://www.google.com/recaptcha/api/siteverify")
RECAPTCHA_SITE_KEY = os.getenv("RECAPTCHA_SITE_KEY", "")
AI_COMPLETION_API_KEY = (
    os.getenv("MISTRAL_API_KEY")
    or os.getenv("CODESTRAL_API_KEY")
    or os.getenv("AI_COMPLETION_API_KEY")
    or ""
)
AI_COMPLETION_API_URL = os.getenv("AI_COMPLETION_API_URL", "https://api.mistral.ai/v1/fim/completions")
AI_COMPLETION_MODEL = os.getenv("AI_COMPLETION_MODEL", "codestral-latest")
AI_COMPLETION_TIMEOUT = int(os.getenv("AI_COMPLETION_TIMEOUT", "12"))
PUBLIC_FIREBASE_WEB_API_KEY = os.getenv("PUBLIC_FIREBASE_WEB_API_KEY", "")
PUBLIC_FIREBASE_WEB_AUTH_DOMAIN = os.getenv("PUBLIC_FIREBASE_WEB_AUTH_DOMAIN", "")
PUBLIC_FIREBASE_WEB_DATABASE_URL = os.getenv("PUBLIC_FIREBASE_WEB_DATABASE_URL", "")
PUBLIC_FIREBASE_WEB_PROJECT_ID = os.getenv("PUBLIC_FIREBASE_WEB_PROJECT_ID", "")
PUBLIC_FIREBASE_WEB_STORAGE_BUCKET = os.getenv("PUBLIC_FIREBASE_WEB_STORAGE_BUCKET", "")
PUBLIC_FIREBASE_WEB_MESSAGING_SENDER_ID = os.getenv("PUBLIC_FIREBASE_WEB_MESSAGING_SENDER_ID", "")
PUBLIC_FIREBASE_WEB_APP_ID = os.getenv("PUBLIC_FIREBASE_WEB_APP_ID", "")
PUBLIC_CLOUDINARY_CLOUD_NAME = os.getenv("PUBLIC_CLOUDINARY_CLOUD_NAME", "dez5af9sr")
PUBLIC_CLOUDINARY_UPLOAD_PRESET = os.getenv("PUBLIC_CLOUDINARY_UPLOAD_PRESET", "codebug_uploads")
PUBLIC_SITE_URL = os.getenv("PUBLIC_SITE_URL", "https://codebug.online").rstrip("/")
PUBLIC_API_BASE = os.getenv("PUBLIC_API_BASE", "https://codebug.onrender.com").rstrip("/")
PLATEGA_API_BASE = os.getenv("PLATEGA_API_BASE", "https://app.platega.io").rstrip("/")
PLATEGA_CREATE_PATH = os.getenv("PLATEGA_CREATE_PATH", "/v2/transaction/process")
PLATEGA_MERCHANT_ID = os.getenv("PLATEGA_MERCHANT_ID", "")
PLATEGA_SECRET = os.getenv("PLATEGA_SECRET", "")
PLATEGA_PAYMENT_METHOD = os.getenv("PLATEGA_PAYMENT_METHOD", "").strip()
PLATEGA_CURRENCY = os.getenv("PLATEGA_CURRENCY", "RUB")
PLATEGA_CALLBACK_URL = os.getenv("PLATEGA_CALLBACK_URL", f"{PUBLIC_API_BASE}/payments/platega/callback")
PLATEGA_SUCCESS_URL = os.getenv("PLATEGA_SUCCESS_URL", f"{PUBLIC_SITE_URL}/donate.html?payment=success")
PLATEGA_FAILED_URL = os.getenv("PLATEGA_FAILED_URL", f"{PUBLIC_SITE_URL}/donate.html?payment=failed")
SUBSCRIPTION_PRICE_PRO_RUB = float(os.getenv("SUBSCRIPTION_PRICE_PRO_RUB", "1"))
SUBSCRIPTION_PRICE_PRO_PLUS_RUB = float(os.getenv("SUBSCRIPTION_PRICE_PRO_PLUS_RUB", "2"))
PLATEGA_AMOUNT_MULTIPLIER = float(os.getenv("PLATEGA_AMOUNT_MULTIPLIER", "1.14"))
RUNTIME_WORK_DIR = os.getenv("CODEBUG_WORK_DIR", os.path.abspath(".codebug_work"))
BUILTIN_ADMIN_LOGINS = {"afanasy", "klinyks", "grospor", "foxserg"}
SEED_ADMIN_LOGINS = sorted(BUILTIN_ADMIN_LOGINS | {
    login.strip()
    for login in os.getenv("SEED_ADMIN_LOGINS", "").split(",")
    if login.strip()
})


def init_firebase():
    if firebase_admin._apps:
        return True
    if not FIREBASE_DB_URL:
        print("FIREBASE_DB_URL не задан")
        return False

    cred_data = None
    if FIREBASE_SERVICE_ACCOUNT:
        try:
            cred_data = json.loads(FIREBASE_SERVICE_ACCOUNT)
        except json.JSONDecodeError:
            print("FIREBASE_SERVICE_ACCOUNT невалидный JSON")
            return False
    elif os.path.exists(FIREBASE_SERVICE_ACCOUNT_FILE):
        with open(FIREBASE_SERVICE_ACCOUNT_FILE, "r") as f:
            cred_data = json.load(f)
    else:
        print("Ключ Firebase не найден")
        return False

    cred = credentials.Certificate(cred_data)
    firebase_admin.initialize_app(cred, {
        "databaseURL": FIREBASE_DB_URL
    })
    if SEED_ADMIN_LOGINS:
        try:
            for login in SEED_ADMIN_LOGINS:
                db.reference(f"admins/{login}").set(True)
            print("Seed admins applied:", ", ".join(SEED_ADMIN_LOGINS))
        except Exception as e:
            print("Seed admins apply failed:", e)
    print("Firebase Admin init OK")
    return True


FIREBASE_READY = init_firebase()
SUBMIT_QUEUE = deque()
SUBMIT_QUEUE_PRO = deque()
SUBMIT_QUEUE_LOCK = threading.Lock()
SUBMIT_QUEUE_COND = threading.Condition(SUBMIT_QUEUE_LOCK)
SUBMIT_WORKER_STARTED = False
ACTIVE_SUBMISSIONS = 0
ACTIVE_SUBMISSION_STARTED_AT = None
QUEUE_WAIT_SAMPLES = deque(maxlen=200)
TASKS_SYNC_WORKER_STARTED = False
REQUEST_RATE_STATE = {}
RATE_LOCK = threading.Lock()
RATE_LIMIT_BACKEND = (os.getenv("RATE_LIMIT_BACKEND", "memory") or "memory").strip().lower()
REDIS_URL = os.getenv("REDIS_URL", "").strip()
RATE_LIMIT_PREFIX = (os.getenv("RATE_LIMIT_PREFIX", "codebug:rl") or "codebug:rl").strip()
REDIS_RATE_CLIENT = None


def _ensure_firebase_ready():
    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    return FIREBASE_READY

MAX_CODE_SIZE_BYTES = int(os.getenv("MAX_CODE_SIZE_BYTES", str(512 * 1024)))
MAX_INPUT_SIZE_BYTES = int(os.getenv("MAX_INPUT_SIZE_BYTES", str(512 * 1024)))
MAX_EDITOR_PREFIX_BYTES = int(os.getenv("MAX_EDITOR_PREFIX_BYTES", str(512 * 1024)))
MAX_EDITOR_SUFFIX_BYTES = int(os.getenv("MAX_EDITOR_SUFFIX_BYTES", str(512 * 1024)))
MAX_TASK_TITLE_LEN = int(os.getenv("MAX_TASK_TITLE_LEN", "200"))
MAX_TAGS_COUNT = int(os.getenv("MAX_TAGS_COUNT", "16"))
MAX_TAG_LEN = int(os.getenv("MAX_TAG_LEN", "32"))
MAX_STATEMENT_LEN = int(os.getenv("MAX_STATEMENT_LEN", str(2 * 1024 * 1024)))
MAX_SUBMIT_QUEUE_SIZE = int(os.getenv("MAX_SUBMIT_QUEUE_SIZE", "300"))
SUBMIT_GLOBAL_RATE_LIMIT = int(os.getenv("SUBMIT_GLOBAL_RATE_LIMIT", "120"))
SUBMIT_GLOBAL_RATE_WINDOW = int(os.getenv("SUBMIT_GLOBAL_RATE_WINDOW", "60"))
RUN_SINGLE_TIMEOUT_FREE = float(os.getenv("RUN_SINGLE_TIMEOUT_FREE", "5"))
RUN_SINGLE_TIMEOUT_PRO = float(os.getenv("RUN_SINGLE_TIMEOUT_PRO", "10"))
RUN_SINGLE_INPUT_LIMIT_FREE = int(os.getenv("RUN_SINGLE_INPUT_LIMIT_FREE", str(512 * 1024)))
RUN_SINGLE_INPUT_LIMIT_PRO = int(os.getenv("RUN_SINGLE_INPUT_LIMIT_PRO", str(1024 * 1024)))
RUN_SINGLE_CODE_LIMIT_FREE = int(os.getenv("RUN_SINGLE_CODE_LIMIT_FREE", str(512 * 1024)))
RUN_SINGLE_CODE_LIMIT_PRO = int(os.getenv("RUN_SINGLE_CODE_LIMIT_PRO", str(1024 * 1024)))
RUN_SINGLE_RATE_FREE = int(os.getenv("RUN_SINGLE_RATE_FREE", "12"))
RUN_SINGLE_RATE_PRO = int(os.getenv("RUN_SINGLE_RATE_PRO", "24"))
DIRECT_EXEC_GLOBAL_RATE_LIMIT = int(os.getenv("DIRECT_EXEC_GLOBAL_RATE_LIMIT", "90"))
DIRECT_EXEC_CONCURRENCY = max(1, int(os.getenv("DIRECT_EXEC_CONCURRENCY", "2")))
DIRECT_EXEC_SEMAPHORE = threading.BoundedSemaphore(DIRECT_EXEC_CONCURRENCY)
NICKNAME_CHANGE_COOLDOWN_SECONDS = int(os.getenv("NICKNAME_CHANGE_COOLDOWN_SECONDS", str(14 * 24 * 60 * 60)))
SUBMIT_RATE_FREE = int(os.getenv("SUBMIT_RATE_FREE", "20"))
SUBMIT_RATE_PRO = int(os.getenv("SUBMIT_RATE_PRO", "35"))
EDITOR_RATE_FREE = int(os.getenv("EDITOR_RATE_FREE", "40"))
EDITOR_RATE_PRO = int(os.getenv("EDITOR_RATE_PRO", "55"))
PRO_NICK_COLORS = {
    "#60a5fa", "#38bdf8", "#a78bfa", "#22d3ee", "#34d399",
    "#f472b6", "#f59e0b", "#ef4444", "#14b8a6", "#8b5cf6",
}
PRO_PLUS_NICK_THEMES = {"grad_ocean", "grad_sunset", "grad_candy", "grad_aurora", "nutella", "rainbow", "fire_ice", "matrix", "blood_ink"}
# Same ids as profile-covers.js; shimmering ("flow_") and live ("live_") covers are a PRO+ perk.
PROFILE_COVER_PRO_PLUS = {
    "flow_prism", "flow_aurora", "flow_magma", "flow_neon", "flow_hologram",
    "live_sky", "live_honeycomb", "live_terminal", "live_synthwave", "live_fireflies",
}
PROFILE_COVER_PRESETS = {
    "color_amber", "color_red", "color_orange", "color_green", "color_teal",
    "color_blue", "color_indigo", "color_purple", "color_pink", "color_graphite",
    "grad_sunset", "grad_northern", "grad_lavender", "grad_deep_sea", "grad_sakura",
    "fractal_mandelbrot", "fractal_julia", "fractal_ship", "fractal_newton", "fractal_fern",
} | PROFILE_COVER_PRO_PLUS
PROFILE_COVER_FREE = sorted(PROFILE_COVER_PRESETS - PROFILE_COVER_PRO_PLUS)


def _random_free_cover():
    return secrets.choice(PROFILE_COVER_FREE)
MAX_PROFILE_COVER_IMAGE_BYTES = int(os.getenv("MAX_PROFILE_COVER_IMAGE_BYTES", str(2 * 1024 * 1024)))
SUBSCRIPTION_PERIOD_DAYS = int(os.getenv("SUBSCRIPTION_PERIOD_DAYS", "30"))
SUBSCRIPTION_GRACE_DAYS = int(os.getenv("SUBSCRIPTION_GRACE_DAYS", "10"))
# Every subscription the server grants carries a "source". A paid tier that has no
# source and was last touched after this cutoff was written by a client - which the
# Realtime Database rules currently still permit, because a .write granted on
# users/$login cascades over the admin-only rule on users/$login/subscription.
# Set SUBSCRIPTION_SOURCE_CUTOFF_MS to the deploy time so pre-existing grants (which
# predate the marker) are never flagged. Enforcement is opt-in: turn it on only once
# the audit log is clean, or admin grants made from admin.html will stop counting.
SUBSCRIPTION_SOURCE_CUTOFF_MS = int(os.getenv("SUBSCRIPTION_SOURCE_CUTOFF_MS", "0"))
SUBSCRIPTION_REQUIRE_SOURCE = os.getenv("SUBSCRIPTION_REQUIRE_SOURCE", "0") == "1"
SUBSCRIPTION_TRUSTED_SOURCES = {"payment", "contest", "admin"}
PAID_TIERS = {"pro", "pro_plus", "creator_dev"}


def _api_error(error, status=400, code=None):
    payload = {"error": str(error)}
    payload["code"] = str(code or error)
    return jsonify(payload), status


def _server_error(error, code, exc=None, status=500):
    _record_runtime_event("backend", code, error, severity="critical" if status >= 500 else "warning")
    print(f"[server-error] {error} code={code}")
    if exc is not None:
        print(exc)
        print(traceback.format_exc())
    return _api_error(error, status=status, code=code)


def _record_runtime_event(kind, code, message, severity="error"):
    """Keep a short, secret-free error history for the Telegram admin bot."""
    event = {
        "id": f"{int(time.time() * 1000)}-{len(RUNTIME_EVENTS)}",
        "time": time.strftime("%H:%M:%S", time.localtime()),
        "kind": str(kind or "backend")[:32],
        "code": str(code or "error")[:80],
        "message": re.sub(r"[\r\n\t]+", " ", str(message or ""))[:180],
        "severity": str(severity or "error")[:16],
    }
    with RUNTIME_EVENTS_LOCK:
        RUNTIME_EVENTS.append(event)
    return event


# How many proxies sit in front of this app (Render adds one). Only the hops the
# proxies appended can be trusted; everything to the left is client-supplied.
TRUST_PROXY_HOPS = int(os.getenv("TRUST_PROXY_HOPS", "1"))


def _request_ip():
    """Client IP, taking only the hop our own proxy appended.

    Reading the leftmost X-Forwarded-For entry let any caller spoof their address
    with a single header and defeat every IP-keyed rate limit.
    """
    forwarded_for = request.headers.get("X-Forwarded-For", "")
    if forwarded_for and TRUST_PROXY_HOPS > 0:
        hops = [part.strip() for part in forwarded_for.split(",") if part.strip()]
        if hops:
            index = max(0, len(hops) - TRUST_PROXY_HOPS)
            return hops[index] or request.remote_addr or "unknown"
    return request.remote_addr or "unknown"


def _allowed_origins():
    return set(_cors_origins())


def _origin_in_allowed(origin):
    return bool(origin and origin in _allowed_origins())


def _soft_check_request_origin(user_login=None):
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return
    path = request.path or ""
    if path in {"/ping", "/", "/telegram/webhook"}:
        return
    origin = (request.headers.get("Origin") or "").strip()
    referer = (request.headers.get("Referer") or "").strip()
    origin_ok = _origin_in_allowed(origin)
    referer_ok = any(referer.startswith(allowed) for allowed in _allowed_origins()) if referer else False
    if not origin_ok and not referer_ok:
        print(
            f"[security][origin-soft-fail] method={request.method} path={path} ip={_request_ip()} "
            f"user={user_login or '-'} origin={origin or '-'} referer={referer or '-'}"
        )


@app.before_request
def _before_write_request_soft_checks():
    _soft_check_request_origin()


@app.errorhandler(413)
def _handle_payload_too_large(_error):
    return _api_error("payload_too_large", 413, "PAYLOAD_TOO_LARGE")


# Responses that carry per-user data must never be stored by a shared cache. The
# public, cacheable endpoints set their own Cache-Control and are left alone.
_PUBLIC_CACHEABLE_PATHS = ("/ping", "/public-config", "/tasks/")


@app.after_request
def _apply_security_headers(response):
    started = getattr(g, "request_started_at", None)
    if started is not None:
        response.headers["Server-Timing"] = f"app;dur={(time.perf_counter() - started) * 1000:.1f}"

    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    # This is a JSON API; nothing here should ever be framed.
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
    response.headers.setdefault(
        "Permissions-Policy",
        "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    )
    if request.is_secure or request.headers.get("X-Forwarded-Proto") == "https":
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    path = request.path or ""
    is_public = path in {"/", "/ping", "/public-config"} or path.startswith("/tasks/")
    if path.startswith("/tasks/"):
        vary = {
            item.strip()
            for item in response.headers.get("Vary", "").split(",")
            if item.strip()
        }
        vary.add("Authorization")
        response.headers["Vary"] = ", ".join(sorted(vary))
        if request.headers.get("Authorization"):
            response.headers["Cache-Control"] = "private, no-store"
    if not is_public and "Cache-Control" not in response.headers:
        response.headers["Cache-Control"] = "private, no-store"
    return response


def _is_admin_request():
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return False
    token = auth_header.removeprefix("Bearer ").strip()
    if not token:
        return False
    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not FIREBASE_READY:
        return False
    try:
        decoded = admin_auth.verify_id_token(token)
        uid = decoded.get("uid")
        if not uid:
            return False
        login = db.reference(f"userAuthMap/{uid}").get()
        if not login:
            return False
        return bool(db.reference(f"admins/{login}").get())
    except Exception as e:
        print("Admin auth failed:", e)
        return False


def _require_task_manager():
    if _is_admin_request():
        return "admin", None
    login, auth_error = _require_user_login()
    if auth_error:
        return None, auth_error
    if not _is_dev_active(login):
        return None, _api_error("forbidden", 403, "FORBIDDEN")
    return login, None

def _resolve_login_from_token(token):
    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not FIREBASE_READY:
        return None
    try:
        decoded = admin_auth.verify_id_token(token)
        uid = decoded.get("uid")
        if not uid:
            return None
        login = str(db.reference(f"userAuthMap/{uid}").get() or "").strip()
        if login:
            return login

        # Legacy accounts may predate userAuthMap but still have the server-owned
        # emailToLogin entry. The email comes from the verified Firebase token,
        # never from the request body. Restore the missing UID mapping once.
        email = _normalize_auth_email(decoded.get("email"))
        if not email:
            return None
        login = str(db.reference(f"emailToLogin/{email.replace('.', ',')}").get() or "").strip()
        if not login:
            return None
        user = db.reference(f"users/{login}").get() or {}
        if not isinstance(user, dict):
            return None
        stored_uid = str(user.get("id") or "").strip()
        stored_email = _normalize_auth_email(user.get("email"))
        if stored_uid and stored_uid != uid:
            return None
        if stored_email and stored_email != email:
            return None
        try:
            db.reference(f"userAuthMap/{uid}").set(login)
        except Exception as exc:
            print("Legacy userAuthMap repair failed:", type(exc).__name__)
        return login
    except Exception:
        return None


def _require_user_login():
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None, _api_error("auth_required", status=401, code="AUTH_REQUIRED")
    token = auth_header.removeprefix("Bearer ").strip()
    if not token:
        return None, _api_error("auth_required", status=401, code="AUTH_REQUIRED")
    login = _resolve_login_from_token(token)
    if not login:
        return None, _api_error("invalid_token", status=401, code="INVALID_TOKEN")
    return login, None


def _verified_identity_from_request(require_verified_email=False):
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None, _api_error("auth_required", status=401, code="AUTH_REQUIRED")
    token = auth_header.removeprefix("Bearer ").strip()
    if not token:
        return None, _api_error("auth_required", status=401, code="AUTH_REQUIRED")
    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not FIREBASE_READY:
        return None, _api_error("firebase_not_ready", 503, "FIREBASE_NOT_READY")
    try:
        decoded = admin_auth.verify_id_token(token)
    except Exception:
        return None, _api_error("invalid_token", status=401, code="INVALID_TOKEN")
    uid = str(decoded.get("uid") or "").strip()
    if not uid:
        return None, _api_error("invalid_token", status=401, code="INVALID_TOKEN")
    if require_verified_email and decoded.get("email_verified") is not True:
        return None, _api_error("email_not_verified", status=403, code="EMAIL_NOT_VERIFIED")
    return decoded, None


def _now_ms():
    return int(time.time() * 1000)


def _to_int(value, default=0):
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except Exception:
        return default


def _subscription_features_for_tier(tier):
    tier = str(tier or "").strip().lower()
    return {
        "earlyAccess": tier in {"pro_plus", "creator_dev"}
    }


def _subscription_price_for_tier(tier):
    tier = str(tier or "").strip().lower()
    if tier == "pro":
        return SUBSCRIPTION_PRICE_PRO_RUB
    if tier == "pro_plus":
        return SUBSCRIPTION_PRICE_PRO_PLUS_RUB
    return None


def _platega_amount_for_price(price):
    try:
        price = float(price)
        multiplier = float(PLATEGA_AMOUNT_MULTIPLIER or 1)
        if multiplier <= 0:
            multiplier = 1
        return round(price / multiplier, 2)
    except Exception:
        return price


def _subscription_is_server_backed(raw):
    """True when this subscription carries evidence the server itself granted it."""
    if not isinstance(raw, dict):
        return True
    tier = str(raw.get("tier") or "").strip().lower()
    if tier not in PAID_TIERS:
        return True
    if str(raw.get("source") or "").strip().lower() in SUBSCRIPTION_TRUSTED_SOURCES:
        return True
    # Paid subscriptions created before the source marker existed are legitimate.
    if _to_int(raw.get("updatedAt")) <= SUBSCRIPTION_SOURCE_CUTOFF_MS:
        return True
    # A payment record is equally good evidence.
    return bool(raw.get("lastPaymentTransactionId"))


def _audit_subscription_source(login, raw):
    """Log (and optionally reject) a paid tier the server never granted."""
    if _subscription_is_server_backed(raw):
        return True
    cache_key = ("sub-audit", login)
    if _cache_get(cache_key) is None:
        _cache_set(cache_key, True, 300)
        print(
            f"[security][subscription] unbacked paid tier login={login} "
            f"tier={raw.get('tier')} status={raw.get('status')} "
            f"updatedAt={raw.get('updatedAt')} enforced={SUBSCRIPTION_REQUIRE_SOURCE}"
        )
    return not SUBSCRIPTION_REQUIRE_SOURCE


def _normalize_subscription(login, raw, write_back=False):
    if not isinstance(raw, dict):
        raw = {}
    now = _now_ms()
    status = str(raw.get("status") or "").strip().lower()
    tier = str(raw.get("tier") or "").strip().lower()
    expires_at = _to_int(raw.get("expiresAt"))
    grace_until = _to_int(raw.get("graceUntil") or raw.get("paymentGraceUntil"))
    changed = {}

    if status == "active" and expires_at and expires_at < now:
        if grace_until and grace_until >= now:
            status = "grace"
            changed["status"] = "grace"
        else:
            status = "disabled"
            changed.update({"status": "disabled", "disabledAt": now})
    elif status == "grace" and grace_until and grace_until < now:
        status = "disabled"
        changed.update({"status": "disabled", "disabledAt": now})

    days_left = None
    if status == "active" and expires_at:
        days_left = max(0, int((expires_at - now + 86_399_999) // 86_400_000))
    grace_days_left = None
    if status == "grace" and grace_until:
        grace_days_left = max(0, int((grace_until - now + 86_399_999) // 86_400_000))

    if changed and write_back and login and FIREBASE_READY:
        try:
            changed["updatedAt"] = now
            db.reference(f"users/{login}/subscription").update(changed)
        except Exception as e:
            print("subscription normalize write failed:", e)

    visuals = raw.get("visuals") if isinstance(raw.get("visuals"), dict) else {}
    features = raw.get("features") if isinstance(raw.get("features"), dict) else _subscription_features_for_tier(tier)
    return {
        "tier": tier,
        "status": status,
        "updatedAt": raw.get("updatedAt"),
        "activatedAt": raw.get("activatedAt"),
        "expiresAt": expires_at or raw.get("expiresAt"),
        "graceUntil": grace_until or raw.get("graceUntil"),
        "daysLeft": days_left,
        "graceDaysLeft": grace_days_left,
        "paymentWarning": raw.get("paymentWarning"),
        "failedPaymentAt": raw.get("failedPaymentAt"),
        "lastPaymentAt": raw.get("lastPaymentAt"),
        "nicknameChangedAt": raw.get("nicknameChangedAt"),
        "visuals": visuals,
        "features": features
    }


def _get_user_subscription(login):
    if not FIREBASE_READY or not login:
        return {}
    try:
        raw = db.reference(f"users/{login}/subscription").get() or {}
        if not isinstance(raw, dict):
            return {}
        if not _audit_subscription_source(login, raw):
            # Enforcing: a client-written paid tier does not grant server-side rights.
            return _normalize_subscription(login, {}, write_back=False)
        return _normalize_subscription(login, raw, write_back=True)
    except Exception as e:
        print("subscription read failed:", e)
        return {}


def _admin_subscription_payload(current, tier, action, days=0):
    """Build a server-backed subscription value for an authenticated admin action."""
    current = dict(current) if isinstance(current, dict) else {}
    now = _now_ms()
    tier = str(tier or current.get("tier") or "pro").strip().lower()
    if tier not in PAID_TIERS:
        raise ValueError("invalid_tier")

    visuals = current.get("visuals")
    if not isinstance(visuals, dict):
        visuals = {"seasonalEnabled": True}

    if action == "disable":
        return {
            **current,
            "tier": tier,
            "status": "disabled",
            "updatedAt": now,
            "disabledAt": now,
            "expiresAt": 0,
            "infinite": False,
            "graceUntil": None,
            "paymentWarning": None,
            "source": "admin",
            "visuals": visuals,
            "features": {"earlyAccess": False},
        }

    if action == "infinite":
        expires_at = None
    elif action == "activate":
        expires_at = now + SUBSCRIPTION_PERIOD_DAYS * 86_400_000
    elif action == "add_days":
        base = _to_int(current.get("expiresAt"))
        if current.get("infinite") is True or base < now:
            base = now
        expires_at = max(0, base + int(days) * 86_400_000)
        if expires_at <= now:
            return _admin_subscription_payload(current, tier, "disable")
    else:
        raise ValueError("invalid_action")

    return {
        **current,
        "tier": tier,
        "status": "active",
        "activatedAt": current.get("activatedAt") or now,
        "updatedAt": now,
        "expiresAt": expires_at,
        "infinite": expires_at is None,
        "graceUntil": None,
        "paymentWarning": None,
        "failedPaymentAt": None,
        "disabledAt": None,
        "source": "admin",
        "visuals": visuals,
        "features": _subscription_features_for_tier(tier),
    }


def _public_subscription_value(login, raw):
    """Return the non-sensitive subscription projection used by public profiles."""
    normalized = _normalize_subscription(login, raw, write_back=False)
    return {
        key: normalized.get(key)
        for key in (
            "tier", "status", "updatedAt", "activatedAt", "expiresAt",
            "graceUntil", "daysLeft", "graceDaysLeft", "nicknameChangedAt",
            "visuals", "features",
        )
    }


def _is_pro_active(login):
    return _is_active_tier(login, "pro")


def _is_active_tier(login, tier):
    sub = _get_user_subscription(login)
    if sub.get("status") not in {"active", "grace"}:
        return False
    user_tier = sub.get("tier")
    rank = {"pro": 1, "pro_plus": 2, "creator_dev": 2}
    return rank.get(user_tier, 0) >= rank.get(str(tier or "").strip().lower(), 10)


def _is_pro_plus_active(login):
    return _is_active_tier(login, "pro_plus")


def _is_dev_active(login):
    return _is_active_tier(login, "pro_plus")


def _subscription_tier_label(login):
    sub = _get_user_subscription(login)
    tier = sub.get("tier", "")
    if sub.get("status") not in {"active", "grace"}:
        return "free"
    if tier == "creator_dev":
        return "pro_plus"
    if tier == "pro_plus":
        return "pro_plus"
    if tier == "pro":
        return "pro"
    return "free"


def _apply_contest_reward(login, contest_id, place, reward):
    """Apply a contest prize once, even if finalization is retried."""
    now = _now_ms()
    exp_reward = max(0, _to_int((reward or {}).get("exp")))
    subscription_reward = (reward or {}).get("subscription")
    if not isinstance(subscription_reward, dict):
        subscription_reward = {}
    reward_tier = str(subscription_reward.get("tier") or "").strip().lower()
    if reward_tier not in {"pro", "pro_plus"}:
        reward_tier = ""
    reward_days = max(0, _to_int(subscription_reward.get("days")))
    ledger_key = str(contest_id)

    def update_user(current):
        current = dict(current) if isinstance(current, dict) else {}
        contest_rewards = current.get("contestRewards")
        contest_rewards = dict(contest_rewards) if isinstance(contest_rewards, dict) else {}
        if ledger_key in contest_rewards:
            return current

        stats = current.get("stats")
        stats = dict(stats) if isinstance(stats, dict) else {}
        stats["contestExp"] = max(0, _to_int(stats.get("contestExp"))) + exp_reward
        stats["exp"] = max(0, _to_int(stats.get("exp"))) + exp_reward
        if int(place) == 1:
            stats["contestWins"] = max(0, _to_int(stats.get("contestWins"))) + 1
        current["stats"] = stats

        if reward_tier and reward_days:
            subscription = current.get("subscription")
            subscription = dict(subscription) if isinstance(subscription, dict) else {}
            tier_rank = {"pro": 1, "pro_plus": 2, "creator_dev": 2}
            current_tier = str(subscription.get("tier") or "").strip().lower()
            next_tier = reward_tier if tier_rank.get(reward_tier, 0) > tier_rank.get(current_tier, 0) else current_tier
            if next_tier == "creator_dev":
                next_tier = "pro_plus"
            is_infinite = subscription.get("infinite") is True or subscription.get("expiresAt") is None and subscription.get("status") == "active"
            if is_infinite:
                expires_at = None
            else:
                current_expiry = _to_int(subscription.get("expiresAt"))
                base = current_expiry if current_expiry > now else now
                expires_at = base + reward_days * 86_400_000
            subscription.update({
                "tier": next_tier or reward_tier,
                "status": "active",
                "activatedAt": subscription.get("activatedAt") or now,
                "updatedAt": now,
                "expiresAt": expires_at,
                "source": "contest",
                "infinite": is_infinite,
                "graceUntil": None,
                "paymentWarning": None,
                "features": _subscription_features_for_tier(next_tier or reward_tier)
            })
            visuals = subscription.get("visuals")
            visuals = dict(visuals) if isinstance(visuals, dict) else {}
            visuals["seasonalEnabled"] = True
            subscription["visuals"] = visuals
            current["subscription"] = subscription

        contest_rewards[ledger_key] = {
            "place": int(place),
            "exp": exp_reward,
            "subscription": subscription_reward if reward_tier and reward_days else None,
            "awardedAt": now
        }
        current["contestRewards"] = contest_rewards
        current["updatedAt"] = now
        return current

    updated_user = db.reference(f"users/{login}").transaction(update_user)
    if not isinstance(updated_user, dict):
        return None
    stats = updated_user.get("stats") if isinstance(updated_user.get("stats"), dict) else {}
    subscription = updated_user.get("subscription") if isinstance(updated_user.get("subscription"), dict) else {}
    db.reference("/").update({
        f"publicProfiles/{login}/stats": stats,
        f"publicProfiles/{login}/subscription": subscription,
        f"publicProfiles/{login}/updatedAt": now,
        f"ratingLeaderboard/{login}/exp": max(0, _to_int(stats.get("exp"))),
        f"ratingLeaderboard/{login}/subscription": subscription,
        f"ratingLeaderboard/{login}/updatedAt": now
    })
    _cache_delete(("profile-lite", login))
    return updated_user


def _submission_rate_limit_for_tier(tier):
    if tier in {"pro", "pro_plus"}:
        return SUBMIT_RATE_PRO
    return SUBMIT_RATE_FREE


def _editor_rate_limit_for_tier(tier):
    if tier in {"pro", "pro_plus"}:
        return EDITOR_RATE_PRO
    return EDITOR_RATE_FREE


def _append_activity(login, kind, payload=None):
    if not FIREBASE_READY:
        return
    login = str(login or "").strip()
    if not login:
        return
    try:
        item = {
            "type": str(kind or "event"),
            "ts": int(time.time() * 1000),
        }
        if isinstance(payload, dict):
            item.update(payload)
        feed_ref = db.reference(f"users/{login}/activityFeed")
        feed_ref.push(item)
        raw = feed_ref.get() or {}
        if isinstance(raw, dict) and len(raw) > 100:
            keys = sorted(raw.keys(), key=lambda k: int((raw.get(k) or {}).get("ts") or 0))
            for key in keys[:-100]:
                feed_ref.child(key).delete()
    except Exception as e:
        print("activity append failed:", e)


def _rate_limit_key(route_key, user_login):
    ip = _request_ip()
    who = user_login or ip
    return f"{route_key}:{who}"


def _redis_rate_client():
    global REDIS_RATE_CLIENT
    if REDIS_RATE_CLIENT is not None:
        return REDIS_RATE_CLIENT
    if redis is None or not REDIS_URL:
        return None
    try:
        REDIS_RATE_CLIENT = redis.Redis.from_url(REDIS_URL, socket_timeout=1, socket_connect_timeout=1)
        REDIS_RATE_CLIENT.ping()
        return REDIS_RATE_CLIENT
    except Exception as e:
        print("Redis rate limit unavailable:", e)
        REDIS_RATE_CLIENT = None
        return None


def _rate_limit_memory(route_key, user_login, limit, per_seconds):
    now = time.time()
    key = _rate_limit_key(route_key, user_login)
    with RATE_LOCK:
        bucket = REQUEST_RATE_STATE.get(key, [])
        bucket = [ts for ts in bucket if now - ts < per_seconds]
        if len(bucket) >= limit:
            REQUEST_RATE_STATE[key] = bucket
            return False
        bucket.append(now)
        REQUEST_RATE_STATE[key] = bucket
    return True


def _rate_limit_redis(route_key, user_login, limit, per_seconds):
    client = _redis_rate_client()
    if client is None:
        return None
    key = f"{RATE_LIMIT_PREFIX}:{_rate_limit_key(route_key, user_login)}:{int(time.time() // per_seconds)}"
    try:
        count = client.incr(key)
        if count == 1:
            client.expire(key, per_seconds + 1)
        return count <= int(limit)
    except Exception as e:
        print("Redis rate limit failed, falling back to memory:", e)
        return None


def _rate_limit(route_key, user_login, limit, per_seconds):
    backend = RATE_LIMIT_BACKEND
    if backend == "redis":
        redis_allowed = _rate_limit_redis(route_key, user_login, limit, per_seconds)
        if redis_allowed is not None:
            return redis_allowed
    return _rate_limit_memory(route_key, user_login, limit, per_seconds)


def _rate_limit_global(route_key, limit, per_seconds):
    return _rate_limit(route_key, "__global__", limit, per_seconds)


_SECRET_ENV_PATTERN = re.compile(
    r"SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE_KEY|SERVICE_ACCOUNT|_TOKEN|API_KEY|ADMIN_KEY",
    re.IGNORECASE,
)
_SECRET_ENV_NAMES = {
    "FIREBASE_SERVICE_ACCOUNT",
    "FIREBASE_SERVICE_ACCOUNT_FILE",
    "ADMIN_API_KEY",
    "RECAPTCHA_SECRET_KEY",
    "PLATEGA_MERCHANT_ID",
    "PLATEGA_SECRET",
    "TASKS_REPO_KEY_FILE",
    "REDIS_URL",
}


def _scrubbed_env():
    """os.environ with secret-bearing variables removed.

    judge.py runs untrusted submissions. In Docker mode the container gets no `-e`
    at all, so this is defence in depth - but with ALLOW_UNSAFE_RUNNER=1 the child
    inherits this environment directly, and it would otherwise contain the Firebase
    service-account JSON and the payment credentials.
    """
    return {
        key: value
        for key, value in os.environ.items()
        if key not in _SECRET_ENV_NAMES and not _SECRET_ENV_PATTERN.search(key)
    }


def _git_env():
    return {
        **os.environ,
        # accept-new pins the host key on first use instead of accepting a
        # different key silently on every connection (StrictHostKeyChecking=no).
        # Set TASKS_REPO_KNOWN_HOSTS to a pinned file to make this strict.
        "GIT_SSH_COMMAND": (
            f"ssh -i {TASKS_REPO_KEY_FILE} "
            "-o IdentitiesOnly=yes "
            f"-o StrictHostKeyChecking={TASKS_REPO_HOST_KEY_POLICY} "
            f"-o UserKnownHostsFile={TASKS_REPO_KNOWN_HOSTS}"
        )
    }


def _verify_captcha_token(token, remote_ip=None):
    if not RECAPTCHA_SECRET_KEY:
        return False, "captcha_not_configured"
    if not token:
        return False, "captcha_token_required"

    payload = {
        "secret": RECAPTCHA_SECRET_KEY,
        "response": token
    }
    if remote_ip:
        payload["remoteip"] = remote_ip

    body = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(
        RECAPTCHA_VERIFY_URL,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            result = json.loads(raw)
    except Exception as e:
        print("Captcha verify request failed:", e)
        return False, "captcha_verify_unavailable"

    if result.get("success"):
        return True, None
    codes = result.get("error-codes") or []
    if isinstance(codes, list) and codes:
        return False, "captcha_" + str(codes[0]).replace("-", "_")
    return False, "captcha_invalid"


def _strip_code_fences(text):
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[A-Za-z0-9_+-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text


def _trim_ai_completion(completion):
    completion = _strip_code_fences(completion)
    completion = completion.replace("\r\n", "\n").replace("\r", "\n")
    lines = completion.split("\n")
    completion = ""
    for line in lines:
        if line.strip():
            completion = line
            break
    if len(completion) > 240:
        completion = completion[:240]
    return completion


def _is_nonempty_string(value):
    return isinstance(value, str) and bool(value.strip())


def _validate_language(value):
    lang = normalize_language(value)
    if lang not in SUPPORTED_LANGUAGES:
        return None
    return lang


def _validate_submit_payload(data):
    if not isinstance(data, dict):
        return None, _api_error("invalid_payload", 400, "INVALID_PAYLOAD")
    task_raw = data.get("task")
    code = data.get("code")
    lang = _validate_language(data.get("language"))
    if not _is_nonempty_string(code):
        return None, _api_error("code_required", 400, "CODE_REQUIRED")
    if len(code.encode("utf-8", errors="replace")) > MAX_CODE_SIZE_BYTES:
        return None, _api_error("code_too_large", 400, "CODE_TOO_LARGE")
    try:
        task_id = int(str(task_raw).strip())
    except (TypeError, ValueError):
        return None, _api_error("invalid_task", 400, "INVALID_TASK")
    if lang is None:
        lang = "cpp"
    # data["user"] is still accepted from older clients but deliberately ignored:
    # the submitter is resolved server-side from the verified Firebase ID token.
    return {
        "task_id": task_id,
        "code": code,
        "language": lang,
        "contest_id": data.get("contestId")
    }, None


def _validate_run_payload(data, *, tier="free"):
    if not isinstance(data, dict):
        return None, _api_error("invalid_payload", 400, "INVALID_PAYLOAD")
    code = data.get("code", "")
    input_data = data.get("input", "")
    if not _is_nonempty_string(code):
        return None, _api_error("code_required", 400, "CODE_REQUIRED")
    if not isinstance(input_data, str):
        return None, _api_error("invalid_input", 400, "INVALID_INPUT")
    if tier in {"pro", "pro_plus"}:
        code_limit = RUN_SINGLE_CODE_LIMIT_PRO
        input_limit = RUN_SINGLE_INPUT_LIMIT_PRO
    else:
        code_limit = RUN_SINGLE_CODE_LIMIT_FREE
        input_limit = RUN_SINGLE_INPUT_LIMIT_FREE
    if len(code.encode("utf-8", errors="replace")) > code_limit:
        return None, _api_error("code_too_large", 400, "CODE_TOO_LARGE")
    if len(input_data.encode("utf-8", errors="replace")) > input_limit:
        return None, _api_error("input_too_large", 400, "INPUT_TOO_LARGE")
    lang = _validate_language(data.get("language"))
    if lang is None:
        lang = "cpp"
    return {"code": code, "input": input_data, "language": lang}, None


def _acquire_direct_exec_slot():
    if not _rate_limit_global("direct_exec_global", DIRECT_EXEC_GLOBAL_RATE_LIMIT, 60):
        return _api_error("service_busy", 429, "GLOBAL_RATE_LIMIT_EXCEEDED")
    if not DIRECT_EXEC_SEMAPHORE.acquire(blocking=False):
        return _api_error("runner_busy", 503, "RUNNER_BUSY")
    return None


def _request_ai_code_completion(language, prefix, suffix):
    if not AI_COMPLETION_API_KEY or not AI_COMPLETION_MODEL:
        return None, "ai_completion_not_configured"

    lang = normalize_language(language)
    language_hint = "# Python 3\n" if lang == "python" else "// C++17\n"
    prefix_lines = (prefix or "").splitlines(keepends=True)
    prefix = "".join(prefix_lines[-8:])
    suffix_lines = (suffix or "").splitlines(keepends=True)
    suffix = "".join(suffix_lines[:4])
    prompt = language_hint + prefix
    if lang == "cpp":
        current_line = prefix.splitlines()[-1] if prefix.splitlines() else ""
        previous_lines = prefix.splitlines()[:-1]
        previous_line = previous_lines[-1].rstrip() if previous_lines else ""
        if not current_line.strip() and previous_line.endswith("{"):
            prompt += "// Complete one likely next C++ statement inside this block.\n"
    payload = {
        "model": AI_COMPLETION_MODEL,
        "temperature": 0.15,
        "max_tokens": 64,
        "prompt": prompt,
        "suffix": suffix,
        "stop": ["\n", "```"]
    }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        AI_COMPLETION_API_URL,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {AI_COMPLETION_API_KEY}"
        },
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=AI_COMPLETION_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8")
            data = json.loads(raw)
    except Exception as e:
        print("AI completion request failed:", e)
        return None, "ai_completion_failed"

    completion = ""
    choices = data.get("choices")
    if isinstance(choices, list) and choices:
        choice = choices[0] or {}
        message = choice.get("message") or {}
        completion = (
            choice.get("text")
            or choice.get("content")
            or message.get("content")
            or ""
        )
    completion = _trim_ai_completion(completion)
    if not completion:
        return None, "empty_completion"
    return completion, None


TASKS_SYNC_LOCK = threading.Lock()

def sync_tasks_repo(force=False):
    with TASKS_SYNC_LOCK:
        return _sync_tasks_repo_locked(force)

def _sync_tasks_repo_locked(force=False):
    global LAST_TASKS_SYNC
    now = time.time()
    if not force and LAST_TASKS_SYNC and now - LAST_TASKS_SYNC < TASKS_SYNC_TTL:
        return True

    try:
        if os.path.isdir(os.path.join(TASKS_REPO_DIR, ".git")):
            subprocess.run(
                ["git", "-C", TASKS_REPO_DIR, "pull", "--ff-only"],
                check=True,
                capture_output=True,
                text=True,
                env=_git_env(),
                timeout=90
            )
        else:
            if os.path.isdir(TASKS_REPO_DIR):
                subprocess.run(
                    ["rm", "-rf", TASKS_REPO_DIR],
                    check=True
                )
            subprocess.run(
                ["git", "clone", TASKS_REPO_URL, TASKS_REPO_DIR],
                check=True,
                capture_output=True,
                text=True,
                env=_git_env(),
                timeout=90
            )
        LAST_TASKS_SYNC = now
        return True
    except Exception as e:
        print("Tasks sync failed:", e)
        # Fallback to already cloned local repository if it exists.
        if os.path.isdir(TASKS_REPO_DIR):
            for name in os.listdir(debug_root(TASKS_REPO_DIR)):
                if name.isdigit():
                    return True
        return False


def _ready_tasks_for_read():
    # Existing files are served immediately. Network Git work runs in one worker.
    _ensure_tasks_sync_worker()
    root = debug_root(TASKS_REPO_DIR)
    if os.path.isdir(root) and any(
        name.isdigit() and (os.path.isfile(_problem_path(name)) or os.path.isfile(_meta_path(name)))
        for name in os.listdir(root)
    ):
        return True
    return sync_tasks_repo()


def _parse_judge_log(log_text):
    final = "CE"
    score_value = None
    peak_time_ms = None
    peak_memory_mb = None
    first_fail_label = None
    passed_groups = []
    for line in log_text.splitlines():
        if line.startswith("Score:"):
            try:
                score_value = int(line.split(":", 1)[1].strip())
            except (TypeError, ValueError):
                score_value = None
        if line.startswith("Peak time:"):
            try:
                peak_time_ms = int(line.split(":", 1)[1].strip().split()[0])
            except (TypeError, ValueError, IndexError):
                peak_time_ms = None
        if line.startswith("Peak memory:"):
            try:
                peak_memory_mb = float(line.split(":", 1)[1].strip().split()[0])
            except (TypeError, ValueError, IndexError):
                peak_memory_mb = None
        if line.startswith("First failing test:"):
            first_fail_label = line.split(":", 1)[1].strip() or None
        if line.startswith("Group ") and " verdict:" in line:
            try:
                left, right = line.split(" verdict:", 1)
                gid = int(left.replace("Group", "").strip())
                verdict_value = right.strip().upper()
                if verdict_value == "OK":
                    passed_groups.append(gid)
            except Exception:
                pass
        if line.startswith("Final verdict:"):
            final = line.split(":")[1].strip()
            break
    return {
        "final": final,
        "score": score_value,
        "timeMs": peak_time_ms,
        "memoryMb": peak_memory_mb,
        "firstFail": first_fail_label,
        "passedGroups": sorted(set(passed_groups)),
    }


def _extract_compilation_diagnostics(log_text):
    """Return a bounded, host-path-free compiler message for the submission owner."""
    text = str(log_text or "")
    marker = "Compilation Error\n"
    if marker not in text or "Checker Compilation Error" in text or "Interactor Compilation Error" in text:
        return ""
    details = text.split(marker, 1)[1]
    details = details.split("Final verdict:", 1)[0]
    details = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", details)
    # Compiler output may contain the ephemeral host/container directory. Keep
    # the useful source filename and line/column, but never expose server paths.
    details = re.sub(
        r"(?:(?:/[A-Za-z0-9_.-]+)+/)(sol\.(?:cpp|py))",
        r"\1",
        details,
    )
    details = details.strip()
    if not details:
        details = "Компилятор не предоставил дополнительное описание ошибки."
    return details[:16_000]


_VERIFIED_REFERENCE_CACHE = {}
_VERIFIED_REFERENCE_LOCK = threading.Lock()


def _reference_match_key(task, code, language):
    """Identify an unchanged task whose submitted source matches its reference.

    A clean Git tree is required so a cached verdict cannot survive edited tests,
    checker files or reference source. The first matching submission is still
    judged normally; only a previously verified tree can take the shortcut.
    """
    problem = read_problem_config(task)
    if not problem or problem.get("taskType", "standard") != "standard":
        return None
    if (problem.get("checker") or {}).get("type", "standard") != "standard":
        return None
    files = problem.get("files") or {}
    relative = files.get("solution")
    if not isinstance(relative, str) or not relative:
        return None
    git_path = os.path.relpath(task_dir(task), TASKS_REPO_DIR)
    task_root = os.path.realpath(task_dir(task))
    reference_path = os.path.realpath(os.path.join(task_root, relative))
    if os.path.commonpath((task_root, reference_path)) != task_root:
        return None
    try:
        with open(reference_path, encoding="utf-8") as source_file:
            reference = source_file.read()
    except (OSError, UnicodeError):
        return None
    if not matches_reference(code, reference, language):
        return None
    if not os.path.isdir(os.path.join(TASKS_REPO_DIR, ".git")):
        return None
    try:
        with TASKS_SYNC_LOCK:
            status = subprocess.run(
                ["git", "-C", TASKS_REPO_DIR, "status", "--porcelain", "--untracked-files=all", "--", git_path],
                capture_output=True, text=True, check=True, timeout=5,
            )
            if status.stdout.strip():
                return None
            tree = subprocess.run(
                ["git", "-C", TASKS_REPO_DIR, "rev-parse", f"HEAD:{git_path}"],
                capture_output=True, text=True, check=True, timeout=5,
            ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not re.fullmatch(r"[0-9a-f]{40,64}", tree):
        return None
    reference_hash = hashlib.sha256(reference.encode("utf-8")).hexdigest()
    return (str(task), tree, language, reference_hash)


def _verified_reference_result(key):
    if key is None:
        return None
    with _VERIFIED_REFERENCE_LOCK:
        return _VERIFIED_REFERENCE_CACHE.get(key)


def _remember_verified_reference(key, parsed):
    if key is None or str(parsed.get("final") or "").upper() != "OK":
        return
    with _VERIFIED_REFERENCE_LOCK:
        if len(_VERIFIED_REFERENCE_CACHE) >= 512:
            _VERIFIED_REFERENCE_CACHE.clear()
        _VERIFIED_REFERENCE_CACHE[key] = {
            "score": parsed.get("score"),
            "passedGroups": tuple(parsed.get("passedGroups") or ()),
        }


def _verified_reference_log(verified):
    lines = ["Matched a reference already accepted on this task revision"]
    for group in verified["passedGroups"]:
        lines.append(f"Group {int(group)} verdict: OK")
    if verified["score"] is not None:
        lines.append(f"Score: {verified['score']}")
    lines.append("Final verdict: OK")
    return "\n".join(lines) + "\n"


def _run_submission_job(job):
    task = str(job["task"])
    code = str(job["code"])
    login = str(job.get("login") or "")
    submission_id = job.get("submission_id")
    task_meta = read_task_meta(task)
    task_lang = normalize_language(task_meta.get("language"))
    source_name = "sol.py" if task_lang == "python" else "sol.cpp"
    reference_key = _reference_match_key(task, code, task_lang)
    verified_reference = _verified_reference_result(reference_key)

    if submission_id and FIREBASE_READY:
        try:
            db.reference(f"submissions/global/{submission_id}").update({"verdict": "TESTING"})
        except Exception as e:
            print("Queue update TESTING failed:", e)

    log_text = "(log.txt не найден)"
    result_obj = {
        "status": "SE",
        "statusLabel": "SE",
        "rawVerdict": "SE",
        "score": None,
        "timeMs": None,
        "memoryMb": None,
        "firstFail": None,
        "passedGroups": [],
        "log": log_text,
    }
    try:
        if verified_reference is not None:
            log_text = _verified_reference_log(verified_reference)
        else:
            with _runtime_tempdir("codebug_submit_") as workdir:
                source_path = os.path.join(workdir, source_name)
                with open(source_path, "w") as f:
                    f.write(code)

                judge_env = {
                    **_scrubbed_env(),
                    "TASKS_REPO_DIR": os.path.abspath(TASKS_REPO_DIR),
                    "JUDGE_SOURCE": source_name,
                    "JUDGE_BINARY": "sol",
                    "JUDGE_LANG": task_lang,
                    "JUDGE_LOG_FILE": "log.txt"
                }
                result = subprocess.run(
                    ["python3", os.path.abspath(JUDGE_SCRIPT), task],
                    capture_output=True,
                    text=True,
                    timeout=JUDGE_PROCESS_TIMEOUT,
                    cwd=workdir,
                    env=judge_env
                )
                log_path = os.path.join(workdir, "log.txt")
                if os.path.exists(log_path):
                    with open(log_path, "r") as f:
                        log_text = f.read()
                else:
                    log_text = (result.stdout or "") + "\n" + (result.stderr or "")
    except subprocess.TimeoutExpired:
        log_text = "Judge timeout"
        result_obj.update({
            "status": "TL",
            "statusLabel": "TL",
            "rawVerdict": "TL",
            "log": log_text
        })
    except Exception as e:
        print("Judge launch error in queue worker:", e)
        log_text = "judge_launch_failed"
        result_obj.update({
            "status": "SE",
            "statusLabel": "SE",
            "rawVerdict": "SE",
            "log": log_text
        })
    else:
        parsed = _parse_judge_log(log_text)
        final = str(parsed.get("final") or "").strip().upper()
        if not final:
            # Ensure we never leave a submission without terminal verdict.
            final = "SE"
        public_status = final
        status_label = final
        problem_cfg = read_problem_config(task)
        scoring_mode = str((problem_cfg or {}).get("scoringMode") or "ioi").strip().lower()
        has_groups = bool((problem_cfg or {}).get("groups")) and scoring_mode != "icpc"
        terminal_errors = {"CE", "TL", "RE", "ML", "SE", "NO_TESTS"}
        if has_groups and final not in terminal_errors and parsed["score"] is not None:
            try:
                score_value = float(parsed["score"])
            except Exception:
                score_value = None
            if score_value is not None and score_value >= 100:
                public_status = "OK"
                status_label = "OK"
            elif score_value is not None and score_value > 0:
                public_status = "PS"
                status_label = "PS"
            else:
                public_status = "WA"
                status_label = "WA"
        if status_label != "PS" and parsed["firstFail"] and final in {"WA", "TL", "ML", "RE"}:
            status_label = parsed["firstFail"]
        result_obj.update({
            "status": public_status,
            "statusLabel": status_label,
            "rawVerdict": final,
            "score": parsed["score"],
            "timeMs": parsed["timeMs"],
            "memoryMb": parsed["memoryMb"],
            "firstFail": parsed["firstFail"],
            "passedGroups": parsed["passedGroups"],
            "log": log_text,
        })
        if verified_reference is None and reference_key is not None and final == "OK":
            # Recheck the tree: an admin may have updated the task during judge.
            if _reference_match_key(task, code, task_lang) == reference_key:
                _remember_verified_reference(reference_key, parsed)
        print(
            "[XP TRACE][SERVER] judge parsed:",
            {
                "login": login,
                "task": task,
                "submissionId": submission_id,
                "final": final,
                "status": public_status,
                "statusLabel": status_label,
                "score": parsed.get("score"),
                "firstFail": parsed.get("firstFail"),
                "passedGroups": parsed.get("passedGroups"),
            },
        )

    if submission_id and FIREBASE_READY:
        compilation_diagnostics = (
            _extract_compilation_diagnostics(result_obj.get("log"))
            if str(result_obj.get("rawVerdict") or "").upper() == "CE"
            else ""
        )
        updated = False
        for attempt in range(3):
            try:
                db.reference(f"submissions/global/{submission_id}").update({
                    "verdict": result_obj["status"],
                    "statusLabel": result_obj["statusLabel"],
                    "timeMs": result_obj["timeMs"],
                    "memoryMb": result_obj["memoryMb"],
                    "score": result_obj["score"],
                    "passedGroups": result_obj["passedGroups"],
                    "diagnosticsAvailable": bool(compilation_diagnostics),
                })
                if compilation_diagnostics:
                    db.reference(f"submissionDiagnostics/{submission_id}").set({
                        "login": login,
                        "task": int(task),
                        "verdict": "CE",
                        "details": compilation_diagnostics,
                        "createdAt": _now_ms(),
                    })
                updated = True
                print(
                    "[XP TRACE][SERVER] submission final status written:",
                    {
                        "submissionId": submission_id,
                        "login": login,
                        "task": task,
                        "status": result_obj.get("status"),
                        "statusLabel": result_obj.get("statusLabel"),
                        "score": result_obj.get("score"),
                    },
                )
                break
            except Exception as e:
                print(f"Queue final firebase update failed (attempt {attempt + 1}/3):", e)
                time.sleep(0.2)
        if not updated:
            print(f"Queue final firebase update permanently failed for submission={submission_id}")

    invalidate_submissions(sys.modules[__name__], login, job.get("contestId"))
    _cache_delete(("profile-lite", login))
    solved_like = _is_solved_submission({
        "verdict": result_obj.get("status"),
        "statusLabel": result_obj.get("statusLabel"),
        "rawVerdict": result_obj.get("rawVerdict"),
        "score": result_obj.get("score"),
    })
    print(
        "[XP TRACE][SERVER] solved check:",
        {
            "login": login,
            "task": task,
            "submissionId": submission_id,
            "status": result_obj.get("status"),
            "statusLabel": result_obj.get("statusLabel"),
            "rawVerdict": result_obj.get("rawVerdict"),
            "score": result_obj.get("score"),
            "isSolved": solved_like,
        },
    )
    _append_activity(login, "submission", {
        "task": task,
        "verdict": result_obj.get("status"),
        "score": result_obj.get("score"),
        "contestId": job.get("contestId"),
    })
    if solved_like:
        print(f"[XP TRACE][SERVER] calling _mark_task_solved_for_user(login={login}, task={task})")
        mark_trace = _mark_task_solved_for_user(login, task) or {}
        print("[XP TRACE][SERVER] mark trace:", mark_trace)
        if submission_id and FIREBASE_READY:
            try:
                db.reference(f"submissions/global/{submission_id}").update({
                    "xpMarked": bool(mark_trace.get("ok")),
                    "xpAlreadySolved": mark_trace.get("alreadySolved"),
                    "xpBeforeCnt": mark_trace.get("beforeCnt"),
                    "xpAfterCnt": mark_trace.get("afterCnt"),
                    "xpBeforeExp": mark_trace.get("beforeExp"),
                    "xpAfterExp": mark_trace.get("afterExp"),
                    "xpHasTaskAfter": mark_trace.get("hasTaskAfter"),
                    "xpError": mark_trace.get("error"),
                })
            except Exception as e:
                print("[XP TRACE][SERVER] failed to write xp trace to submission:", e)
    else:
        print(
            "[XP TRACE][SERVER] submission not solved-like, stats untouched:",
            {
                "submissionId": submission_id,
                "login": login,
                "task": task,
                "status": result_obj.get("status"),
                "statusLabel": result_obj.get("statusLabel"),
                "score": result_obj.get("score"),
            },
        )


def _submit_worker():
    global ACTIVE_SUBMISSIONS, ACTIVE_SUBMISSION_STARTED_AT
    while True:
        with SUBMIT_QUEUE_COND:
            while not SUBMIT_QUEUE and not SUBMIT_QUEUE_PRO:
                SUBMIT_QUEUE_COND.wait()
            if SUBMIT_QUEUE_PRO:
                job = SUBMIT_QUEUE_PRO.popleft()
            else:
                job = SUBMIT_QUEUE.popleft()
            queued_at = float(job.get("queued_at") or time.time())
            QUEUE_WAIT_SAMPLES.append(max(0.0, time.time() - queued_at))
            ACTIVE_SUBMISSIONS += 1
            ACTIVE_SUBMISSION_STARTED_AT = time.time()
        try:
            _run_submission_job(job)
        except Exception as e:
            print("Submission worker fatal job error:", e)
            _record_runtime_event("judge", "WORKER_JOB_FAILED", type(e).__name__, severity="critical")
        finally:
            with SUBMIT_QUEUE_LOCK:
                ACTIVE_SUBMISSIONS = max(0, ACTIVE_SUBMISSIONS - 1)
                if ACTIVE_SUBMISSIONS == 0:
                    ACTIVE_SUBMISSION_STARTED_AT = None


def _ensure_submit_worker():
    global SUBMIT_WORKER_STARTED
    with SUBMIT_QUEUE_LOCK:
        if SUBMIT_WORKER_STARTED:
            return
        t = threading.Thread(target=_submit_worker, daemon=True, name="submit-worker")
        t.start()
        SUBMIT_WORKER_STARTED = True


def _tasks_sync_worker():
    # Keep tasks repo fresh outside the /submit hot path.
    while True:
        try:
            sync_tasks_repo(force=False)
        except Exception as e:
            print("Tasks sync worker error:", e)
        sleep_for = max(15, TASKS_SYNC_TTL)
        time.sleep(sleep_for)


def _ensure_tasks_sync_worker():
    global TASKS_SYNC_WORKER_STARTED
    with SUBMIT_QUEUE_LOCK:
        if TASKS_SYNC_WORKER_STARTED:
            return
        t = threading.Thread(target=_tasks_sync_worker, daemon=True, name="tasks-sync-worker")
        t.start()
        TASKS_SYNC_WORKER_STARTED = True


def task_dir(task_id):
    return os.path.join(debug_root(TASKS_REPO_DIR), str(task_id))


def normalize_language(lang):
    val = str(lang or "").strip().lower()
    if val in ("c++", "cpp", "cc", "cxx"):
        return "cpp"
    if val in ("py", "python", "python3"):
        return "python"
    return "cpp"


def language_file_map(lang):
    norm = normalize_language(lang)
    if norm == "python":
        return {
            "code": "code.py",
            "solution": "sol.py",
            "generator": "generator.py"
        }
    return {
        "code": "code.cpp",
        "solution": "sol.cpp",
        "generator": "generator.cpp"
    }


def _read_json(path):
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception as e:
        print(f"JSON load failed for {path}:", e)
        return None


def _problem_path(task_id):
    return os.path.join(task_dir(task_id), "problem.json")


def _meta_path(task_id):
    return os.path.join(task_dir(task_id), "meta.json")


def _task_has_v2(task_id):
    return os.path.isfile(_problem_path(task_id))


def _pad_test_name(idx):
    return str(idx).zfill(3)


def _legacy_tests_manifest(task_id):
    tests_path = os.path.join(task_dir(task_id), "tests")
    if not os.path.isdir(tests_path):
        return []
    tests = []
    for filename in os.listdir(tests_path):
        match = re.fullmatch(r"([1-9]\d*)\.in", filename)
        if not match:
            continue
        num = match.group(1)
        out_name = f"{num}.out"
        if not os.path.isfile(os.path.join(tests_path, out_name)):
            continue
        tests.append({
            "name": num,
            "input": f"tests/{num}.in",
            "answer": f"tests/{num}.out",
            "visibility": "open" if len(tests) < 2 else "private",
            "subtask": 1
        })
    tests.sort(key=lambda item: int(item["name"]))
    return tests


def read_problem_config(task_id):
    problem = _read_json(_problem_path(task_id))
    if problem:
        problem["id"] = int(problem.get("id", task_id))
        problem["formatVersion"] = int(problem.get("formatVersion", problem.get("schemaVersion", 2)))
        problem["schemaVersion"] = int(problem.get("schemaVersion", 2))
        problem["language"] = normalize_language(problem.get("language"))
        problem.setdefault("taskType", "standard")
        problem.setdefault("checker", {"type": "standard"})
        problem.setdefault("statement", {
            "html": "statement/russian.html",
            "tex": "statement/russian.tex"
        })
        problem.setdefault("files", {})
        problem.setdefault("tests", [])
        problem.setdefault("groups", problem.get("subtasks", []))
        problem.setdefault("subtasks", [])
        problem.setdefault("verificationStatus", "approved")
        problem.pop("author", None)
        return problem

    if not os.path.isfile(_meta_path(task_id)):
        return None

    meta = _read_json(_meta_path(task_id)) or {}
    lang = normalize_language(meta.get("language"))
    file_names = language_file_map(lang)
    problem = {
        "formatVersion": 1,
        "schemaVersion": 1,
        "id": int(meta.get("id", task_id)),
        "title": meta.get("title") or f"Задача {task_id}",
        "difficulty": meta.get("difficulty", ""),
        "language": lang,
        "type": meta.get("type", ""),
        "tags": meta.get("tags") or [],
        "verificationStatus": str(meta.get("verificationStatus") or "approved").strip().lower(),
        "taskType": "standard",
        "checker": {"type": "standard"},
        "statement": {
            "markdown": "statement.md"
        },
        "files": {
            "code": file_names["code"],
            "solution": file_names["solution"],
            "generator": file_names["generator"]
        },
        "tests": _legacy_tests_manifest(task_id),
        "groups": [{
            "id": 1,
            "name": "all",
            "points": 100,
            "dependencies": [],
            "tests": []
        }],
        "subtasks": [{
            "id": 1,
            "name": "all",
            "score": 100
        }]
    }
    problem.pop("author", None)
    return problem


def task_verification_status(problem, *, default="approved"):
    """Return the normalized moderation state for a task.

    Existing tasks predate moderation, so missing metadata stays approved. Every
    creation/import path writes ``pending`` explicitly for newly added tasks.
    """
    value = str((problem or {}).get("verificationStatus") or default).strip().lower()
    return value if value in {"approved", "pending"} else default


def task_hidden_now(problem):
    """A task prepared for a contest stays hidden until `hiddenUntil` (ms since
    epoch): it is not listed and only admins can open it before that moment."""
    try:
        until = int((problem or {}).get("hiddenUntil") or 0)
    except (TypeError, ValueError):
        return False
    return until > time.time() * 1000


TASK_KINDS = ("idea", "implementation", "algorithm")


def task_kinds(problem):
    """Every kind the task belongs to: idea, implementation, algorithm.

    A task may be several at once. Older tasks only carry a single mainTag.
    """
    raw = (problem or {}).get("kinds")
    kinds = []
    if isinstance(raw, list):
        for item in raw:
            value = str(item or "").strip().lower()
            if value in TASK_KINDS and value not in kinds:
                kinds.append(value)
    if not kinds:
        main = str((problem or {}).get("mainTag") or "").strip().lower()
        if main in TASK_KINDS:
            kinds.append(main)
    return kinds


_CHANGE_BUDGET_CACHE = {}


def task_change_budget(task_id, problem=None):
    """How many lines a participant may change in the broken code.

    An explicit maxChangedLines in problem.json wins; otherwise it is the
    number of changed lines between the broken and the reference solution.
    None means the task has no limit (no reference to compare with).
    """
    problem = problem if problem is not None else read_problem_config(task_id)
    if not problem:
        return None
    explicit = problem.get("maxChangedLines")
    if isinstance(explicit, int) and explicit > 0:
        return explicit
    files = problem.get("files") or {}
    base = task_dir(task_id)
    broken = os.path.join(base, files.get("code") or "")
    reference = os.path.join(base, files.get("solution") or "")
    if not (files.get("code") and files.get("solution") and os.path.isfile(broken) and os.path.isfile(reference)):
        return None
    key = (str(task_id), os.path.getmtime(broken), os.path.getmtime(reference))
    cached = _CHANGE_BUDGET_CACHE.get(str(task_id))
    if cached and cached[0] == key:
        return cached[1]
    budget = count_changed_lines(_read_text(broken), _read_text(reference)) or None
    _CHANGE_BUDGET_CACHE[str(task_id)] = (key, budget)
    return budget


# Slack over the reference fix, in characters: (share of the fix, at least).
# A fix can be written a little differently from the reference, and easier
# tasks get more room because their fixes are short and easy to phrase otherwise.
_CHAR_SLACK = {
    "easy": (0.6, 10),
    "normal": (0.4, 7),
    "medium": (0.4, 7),
    "hard": (0.3, 5),
    "impossible": (0.25, 4),
}
_CHAR_BUDGET_CACHE = {}


def task_char_budget(task_id, problem=None):
    """How many characters a participant may change in the broken code.

    An explicit maxChangedChars in problem.json wins; otherwise it is the
    character diff between the broken and the reference solution plus a
    small slack that depends on difficulty. None means no limit.
    """
    problem = problem if problem is not None else read_problem_config(task_id)
    if not problem:
        return None
    explicit = problem.get("maxChangedChars")
    if isinstance(explicit, int) and explicit > 0:
        return explicit
    files = problem.get("files") or {}
    base = task_dir(task_id)
    broken = os.path.join(base, files.get("code") or "")
    reference = os.path.join(base, files.get("solution") or "")
    if not (files.get("code") and files.get("solution") and os.path.isfile(broken) and os.path.isfile(reference)):
        return None
    difficulty = str(problem.get("difficulty") or "").strip().lower()
    key = (str(task_id), os.path.getmtime(broken), os.path.getmtime(reference), difficulty)
    cached = _CHAR_BUDGET_CACHE.get(str(task_id))
    if cached and cached[0] == key:
        return cached[1]
    fix = count_changed_chars(_read_text(broken), _read_text(reference))
    share, at_least = _CHAR_SLACK.get(difficulty, _CHAR_SLACK["normal"])
    budget = fix + max(at_least, math.ceil(fix * share)) if fix else None
    _CHAR_BUDGET_CACHE[str(task_id)] = (key, budget)
    return budget


def task_broken_code(task_id, problem=None):
    problem = problem if problem is not None else read_problem_config(task_id)
    files = (problem or {}).get("files") or {}
    return _task_text(task_id, files.get("code")) if files.get("code") else ""


def read_task_meta(task_id):
    problem = read_problem_config(task_id)
    if not problem:
        return {}
    visibility = str(problem.get("visibility") or "public").strip().lower()
    if visibility not in {"public", "private"}:
        visibility = "public"
    return {
        "id": problem.get("id"),
        "title": problem.get("title", ""),
        "difficulty": problem.get("difficulty", ""),
        "language": normalize_language(problem.get("language")),
        "type": problem.get("type", ""),
        "tags": problem.get("tags") or [],
        "kinds": task_kinds(problem),
        "mainTag": (task_kinds(problem) or [""])[0],
        "visibility": visibility,
        "ownerLogin": str(problem.get("ownerLogin") or "").strip(),
        "verificationStatus": task_verification_status(problem),
    }


def public_problem_meta(problem):
    tests = problem.get("tests") or []
    open_tests = [t for t in tests if t.get("visibility", "private") == "open"]
    public_tests = [{
        "id": t.get("id"),
        "name": t.get("name"),
        "visibility": t.get("visibility", "private"),
        "group": t.get("group", t.get("subtask", 1)),
        "subtask": t.get("subtask", 1),
        "points": t.get("points", 0)
    } for t in tests]
    checker = problem.get("checker") or {"type": "standard"}
    files = problem.get("files") or {}
    statement = problem.get("statement") or {}
    public_statement = {
        key: statement.get(key)
        for key in ("language", "html", "tex", "markdown", "hint", "assets")
        if statement.get(key)
    }
    return {
        "formatVersion": problem.get("formatVersion", problem.get("schemaVersion", 2)),
        "schemaVersion": problem.get("schemaVersion", 2),
        "id": problem.get("id"),
        "title": problem.get("title", ""),
        "difficulty": problem.get("difficulty", ""),
        "language": normalize_language(problem.get("language")),
        "type": problem.get("type", ""),
        "tags": problem.get("tags") or [],
        "visibility": str(problem.get("visibility") or "public").strip().lower(),
        "ownerLogin": str(problem.get("ownerLogin") or "").strip(),
        "verificationStatus": task_verification_status(problem),
        "kinds": task_kinds(problem),
        "mainTag": (task_kinds(problem) or [""])[0],
        "maxChangedLines": task_change_budget(problem.get("id"), problem) if problem.get("id") is not None else None,
        "maxChangedChars": task_char_budget(problem.get("id"), problem) if problem.get("id") is not None else None,
        "taskType": problem.get("taskType", "standard"),
        "grader": problem.get("grader") if problem.get("taskType") == "grader" else None,
        "interactor": problem.get("interactor") if problem.get("taskType") == "interactive" else None,
        "statement": public_statement,
        "files": {
            "code": files.get("code")
        },
        "checker": {
            "type": checker.get("type", "standard")
        },
        "groups": problem.get("groups") or problem.get("subtasks") or [],
        "subtasks": problem.get("subtasks") or [],
        "tests": public_tests,
        "openTests": open_tests,
        "testCount": len(tests),
        "openTestCount": len(open_tests)
    }


def _test_entry_by_path(task_id, filename):
    problem = read_problem_config(task_id)
    if not problem:
        return None
    for test in problem.get("tests") or []:
        if filename in (test.get("input"), test.get("answer")):
            return test
    return None


def safe_task_file(task_id, filename):
    if ".." in filename or filename.startswith("/") or "\\\\" in filename:
        return None
    if filename == "problem.json":
        path = _problem_path(task_id)
        return path if os.path.isfile(path) else None

    problem = read_problem_config(task_id)
    if not problem:
        return None

    statement = problem.get("statement") or {}
    files = problem.get("files") or {}
    public_exact = {
        statement.get("html"),
        statement.get("tex"),
        statement.get("hint"),
        files.get("code")
    }
    public_exact = {item for item in public_exact if item}
    if filename.startswith("statement/assets/"):
        public_exact.add(filename)

    if problem.get("schemaVersion") == 1:
        public_exact.update({
            "statement.md",
            "help.md",
            files.get("code"),
        })

    allowed_exact = {
        "meta.json",
    }
    is_v2_test_file = re.fullmatch(r"tests/\d{3}(\.a)?", filename) is not None
    is_legacy_test_file = re.fullmatch(r"tests/[1-9]\d*\.(in|out)", filename) is not None
    if is_v2_test_file:
        test = _test_entry_by_path(task_id, filename)
        if not test or test.get("visibility", "private") != "open":
            return None
    if is_legacy_test_file:
        test = _test_entry_by_path(task_id, filename)
        if not test or test.get("visibility", "private") != "open":
            return None
    if filename not in allowed_exact and filename not in public_exact and not is_legacy_test_file and not is_v2_test_file:
        return None
    path = os.path.join(task_dir(task_id), filename)
    if not os.path.isfile(path):
        return None
    return path


def list_tasks(*, viewer_login=None, viewer_is_admin=False):
    tasks = []
    if not os.path.isdir(TASKS_REPO_DIR):
        return tasks
    for name in os.listdir(debug_root(TASKS_REPO_DIR)):
        if not name.isdigit():
            continue
        if not os.path.isfile(_problem_path(name)) and not os.path.isfile(_meta_path(name)):
            continue
        try:
            problem = read_problem_config(name)
            if task_verification_status(problem) != "approved" and not viewer_is_admin:
                continue
            if task_hidden_now(problem) and not viewer_is_admin:
                continue
            visibility = str(problem.get("visibility") or "public").strip().lower()
            if visibility == "private":
                owner = str(problem.get("ownerLogin") or "").strip()
                if not viewer_is_admin and (not viewer_login or owner != viewer_login):
                    continue
            tasks.append(public_problem_meta(problem))
        except Exception as e:
            print(f"Task load failed for {name}:", e)
    tasks.sort(key=lambda x: int(x.get("id", 0)))
    return tasks


def _viewer_from_auth_header():
    viewer_login = None
    viewer_is_admin = False
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header.removeprefix("Bearer ").strip()
        if token:
            viewer_login = _resolve_login_from_token(token)
            if viewer_login and FIREBASE_READY:
                try:
                    viewer_is_admin = bool(db.reference(f"admins/{viewer_login}").get())
                except Exception:
                    viewer_is_admin = False
    return viewer_login, viewer_is_admin


def _task_access_allowed(task_id, viewer_login=None, viewer_is_admin=False):
    problem = read_problem_config(task_id)
    if not problem:
        return False
    if task_verification_status(problem) != "approved" and not viewer_is_admin:
        return False
    if task_hidden_now(problem) and not viewer_is_admin:
        return False
    visibility = str(problem.get("visibility") or "public").strip().lower()
    if visibility != "private":
        return True
    if viewer_is_admin:
        return True
    owner = str(problem.get("ownerLogin") or "").strip()
    return bool(owner and viewer_login == owner)


def _ensure_git_identity():
    try:
        subprocess.run(
            ["git", "-C", TASKS_REPO_DIR, "config", "user.name", TASKS_COMMIT_NAME],
            check=True,
            capture_output=True,
            text=True
        )
        subprocess.run(
            ["git", "-C", TASKS_REPO_DIR, "config", "user.email", TASKS_COMMIT_EMAIL],
            check=True,
            capture_output=True,
            text=True
        )
    except Exception as e:
        print("Git identity config failed:", e)


def _next_task_id():
    existing = []
    if not os.path.isdir(TASKS_REPO_DIR):
        return 0
    for name in os.listdir(debug_root(TASKS_REPO_DIR)):
        if name.isdigit():
            existing.append(int(name))
    return (max(existing) + 1) if existing else 0


def _write_text(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def _runtime_tempdir(prefix):
    os.makedirs(RUNTIME_WORK_DIR, exist_ok=True)
    return tempfile.TemporaryDirectory(prefix=prefix, dir=RUNTIME_WORK_DIR)


def _read_text(path):
    if not path or not os.path.isfile(path):
        return ""
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def _task_text(task_id, relpath):
    if not relpath or ".." in relpath or relpath.startswith("/") or "\\\\" in relpath:
        return ""
    base = os.path.abspath(task_dir(task_id))
    path = os.path.abspath(os.path.join(base, relpath))
    if path != base and not path.startswith(base + os.sep):
        return ""
    return _read_text(path)


def _statement_to_html(text):
    escaped = html.escape(text or "").strip()
    if not escaped:
        return "<p>Условие пока не заполнено.</p>\n"
    blocks = [p.strip() for p in re.split(r"\n\s*\n", escaped) if p.strip()]
    return "\n".join(f"<p>{block.replace(chr(10), '<br>')}</p>" for block in blocks) + "\n"


def _safe_int(value, fallback=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _safe_int_list(value):
    if not isinstance(value, list):
        return []
    result = []
    for item in value:
        try:
            result.append(int(item))
        except (TypeError, ValueError):
            continue
    return sorted(set(result))


def _normalize_groups(raw_groups, test_manifest):
    tests_by_group = {}
    for test in test_manifest:
        gid = _safe_int(test.get("group"), 1)
        tests_by_group.setdefault(gid, []).append(test["name"])

    groups = []
    seen = set()
    if isinstance(raw_groups, list):
        for item in raw_groups:
            if not isinstance(item, dict):
                continue
            gid = _safe_int(item.get("id"), 0)
            if gid <= 0 or gid in seen:
                continue
            seen.add(gid)
            groups.append({
                "id": gid,
                "name": str(item.get("name") or f"group {gid}"),
                "points": _safe_int(item.get("points"), 0),
                "dependencies": _safe_int_list(item.get("dependencies")),
                "tests": [str(t) for t in (item.get("tests") or tests_by_group.get(gid, []))]
            })

    for gid in sorted(tests_by_group):
        if gid in seen:
            continue
        seen.add(gid)
        groups.append({
            "id": gid,
            "name": f"group {gid}",
            "points": 100 if len(tests_by_group) == 1 else 0,
            "dependencies": [],
            "tests": tests_by_group[gid]
        })

    if not groups:
        groups.append({
            "id": 1,
            "name": "group 1",
            "points": 100,
            "dependencies": [],
            "tests": []
        })
    return sorted(groups, key=lambda item: item["id"])


def _build_problem_v2(task_id, meta, files, tests):
    lang = normalize_language(meta.get("language"))
    ext = "py" if lang == "python" else "cpp"
    raw_task_type = str(meta.get("taskType") or "standard").strip().lower()
    task_type = raw_task_type if raw_task_type in ("standard", "grader", "interactive") else "standard"
    test_manifest = []
    for idx, t in enumerate(tests, start=1):
        name = _pad_test_name(idx)
        visibility = str(t.get("visibility") or ("open" if idx <= 2 else "private")).lower()
        if visibility not in ("open", "private"):
            visibility = "private"
        group = _safe_int(t.get("group", t.get("subtask", 1)), 1)
        if group <= 0:
            group = 1
        subtask = _safe_int(t.get("subtask", group), group)
        points = _safe_int(t.get("points"), 0)
        test_manifest.append({
            "id": idx,
            "name": name,
            "input": f"tests/{name}",
            "answer": f"tests/{name}.a",
            "visibility": visibility,
            "group": group,
            "subtask": subtask,
            "points": points
        })

    checker_path = "checker/checker.cpp" if files.get("checker") else None
    checker = {
        "type": "custom" if checker_path else "standard"
    }
    if checker_path:
        checker["path"] = checker_path

    scoring_mode = str(meta.get("scoringMode") or "ioi").strip().lower()
    groups = _normalize_groups(meta.get("groups"), test_manifest)
    if scoring_mode == "icpc":
        groups = []
    subtasks = [{
        "id": group["id"],
        "name": group["name"],
        "score": group["points"],
        "dependencies": group["dependencies"],
        "tests": group["tests"]
    } for group in groups]

    problem = {
        "formatVersion": 2,
        "schemaVersion": 2,
        "id": task_id,
        "title": meta.get("title") or f"Задача {task_id}",
        "difficulty": meta.get("difficulty", ""),
        "language": lang,
        "type": meta.get("type", ""),
        "tags": meta.get("tags") or [],
        "mainTag": (task_kinds(meta) or [str(meta.get("mainTag") or "").strip()])[0],
        **({"kinds": task_kinds(meta)} if task_kinds(meta) else {}),
        **({"timeLimit": meta["timeLimit"]} if isinstance(meta.get("timeLimit"), (int, float)) and meta["timeLimit"] > 0 else {}),
        **({"memoryLimitMb": meta["memoryLimitMb"]} if isinstance(meta.get("memoryLimitMb"), int) and meta["memoryLimitMb"] > 0 else {}),
        "visibility": str(meta.get("visibility") or "public").strip().lower(),
        "ownerLogin": str(meta.get("ownerLogin") or "").strip(),
        "verificationStatus": task_verification_status(meta, default="pending"),
        "taskType": task_type,
        "scoringMode": "icpc" if scoring_mode == "icpc" else "ioi",
        "statement": {
            "language": "ru",
            "tex": "statement/russian.tex",
            "html": "statement/russian.html",
            "assets": "statement/assets",
            **({"hint": "statement/hint.md"} if files.get("help") else {})
        },
        "files": {
            "code": f"solutions/wa.{ext}",
            "solution": f"solutions/main.{ext}",
            "generator": f"generator/gen.{ext}",
            **({"validator": "validator/validator.cpp"} if files.get("validator") else {}),
            **({"checker": checker_path} if checker_path else {})
        },
        "checker": checker,
        "tests": test_manifest,
        "groups": groups,
        "subtasks": subtasks
    }
    if task_type == "grader":
        problem["grader"] = {
            "language": "cpp",
            "source": "grader/grader.cpp",
            "header": "grader/grader.h"
        }
    if task_type == "interactive":
        problem["interactor"] = {
            "language": "cpp",
            "source": "interactor/interactor.cpp"
        }
    return problem


def _commit_task_change(task_id, message):
    git_path = os.path.relpath(task_dir(task_id), TASKS_REPO_DIR)
    _ensure_git_identity()
    subprocess.run(
        ["git", "-C", TASKS_REPO_DIR, "add", "-A", "--", git_path],
        check=True,
        capture_output=True,
        text=True
    )
    diff = subprocess.run(
        ["git", "-C", TASKS_REPO_DIR, "diff", "--cached", "--quiet", "--", git_path],
        capture_output=True,
        text=True
    )
    if diff.returncode == 0:
        return
    subprocess.run(
        ["git", "-C", TASKS_REPO_DIR, "commit", "-m", message, "--", git_path],
        check=True,
        capture_output=True,
        text=True,
        env=_git_env()
    )
    subprocess.run(
        ["git", "-C", TASKS_REPO_DIR, "push"],
        check=True,
        capture_output=True,
        text=True,
        env=_git_env()
    )


def _write_task_tree(task_path, problem_v2, files, tests):
    tests_path = os.path.join(task_path, "tests")

    _write_text(os.path.join(task_path, "problem.json"), json.dumps(problem_v2, ensure_ascii=False, indent=2))
    statement_text = files.get("statement", "")
    statement_tex = files.get("statementTex") or statement_text
    tex_path = os.path.join(task_path, "statement", "russian.tex")
    html_path = os.path.join(task_path, "statement", "russian.html")
    _write_text(tex_path, statement_tex)
    os.makedirs(os.path.join(task_path, "statement", "assets"), exist_ok=True)
    compile_result = compile_latex_statement(tex_path, html_path)
    if not compile_result.ok:
        return compile_result

    if files.get("help"):
        _write_text(os.path.join(task_path, "statement", "hint.md"), files["help"])
    if files.get("code"):
        _write_text(os.path.join(task_path, problem_v2["files"]["code"]), files["code"])
    if files.get("solution"):
        _write_text(os.path.join(task_path, problem_v2["files"]["solution"]), files["solution"])
    if files.get("generator"):
        _write_text(os.path.join(task_path, problem_v2["files"]["generator"]), files["generator"])
    if files.get("checker"):
        _write_text(os.path.join(task_path, "checker", "checker.cpp"), files["checker"])
    if files.get("validator"):
        _write_text(os.path.join(task_path, "validator", "validator.cpp"), files["validator"])
    if files.get("grader"):
        _write_text(os.path.join(task_path, "grader", "grader.cpp"), files["grader"])
    if files.get("graderHeader"):
        _write_text(os.path.join(task_path, "grader", "grader.h"), files["graderHeader"])
    if files.get("interactor"):
        _write_text(os.path.join(task_path, "interactor", "interactor.cpp"), files["interactor"])
    for idx, t in enumerate(tests, start=1):
        name = _pad_test_name(idx)
        _write_text(os.path.join(tests_path, name), t.get("input", ""))
        _write_text(os.path.join(tests_path, f"{name}.a"), t.get("output", ""))
    return compile_result


_CARRY_FIELDS = ("timeLimit", "memoryLimitMb", "kinds", "maxChangedLines", "maxChangedChars", "hiddenUntil", "reviewDecision")
_CARRY_STATEMENT_FILES = ("editorial", "hypothesis")


def _carry_over_task_extras(problem_v2, old_problem):
    """The admin form does not know every field a task can have. Whatever the
    form did not send is taken from the previous problem.json, so a re-save
    never silently drops limits, kinds, editorials or a custom checker.
    Returns the files that have to be copied from the old task directory."""
    if not old_problem:
        return []
    copy = []
    for key in _CARRY_FIELDS:
        if key not in problem_v2 and key in old_problem:
            problem_v2[key] = old_problem[key]
    old_statement = old_problem.get("statement") or {}
    new_statement = problem_v2.setdefault("statement", {})
    for key in _CARRY_STATEMENT_FILES:
        rel = old_statement.get(key)
        if rel and key not in new_statement:
            new_statement[key] = rel
            copy.append(rel)
    old_checker = old_problem.get("checker") or {}
    if old_checker.get("type") == "custom" and (problem_v2.get("checker") or {}).get("type") != "custom":
        problem_v2["checker"] = dict(old_checker)
        rel = old_checker.get("path") or "checker/checker.cpp"
        problem_v2.setdefault("files", {})["checker"] = rel
        copy.append(rel)
    return copy


def _save_task_payload(task_id, meta, files, tests, commit_message):
    problem_v2 = _build_problem_v2(task_id, meta, files, tests)
    old_problem = read_problem_config(task_id) if os.path.isdir(task_dir(task_id)) else None
    carried_files = _carry_over_task_extras(problem_v2, old_problem)
    parent = os.path.abspath(debug_root(TASKS_REPO_DIR))
    os.makedirs(parent, exist_ok=True)
    tmp_path = tempfile.mkdtemp(prefix=f".task_{task_id}_", dir=parent)
    final_path = task_dir(task_id)
    backup_path = None
    try:
        compile_result = _write_task_tree(tmp_path, problem_v2, files, tests)
        for rel in carried_files:
            if ".." in rel or rel.startswith("/"):
                continue
            src = os.path.join(final_path, rel)
            if os.path.isfile(src):
                dst = os.path.join(tmp_path, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copyfile(src, dst)
        if not compile_result.ok:
            print("statement compile failed:", (compile_result.stderr or "")[:2000])
            shutil.rmtree(tmp_path, ignore_errors=True)
            return False, {
                "error": "statement_compile_failed"
            }
        if os.path.isdir(final_path):
            backup_path = tempfile.mkdtemp(prefix=f".task_{task_id}_old_", dir=parent)
            shutil.rmtree(backup_path)
            os.replace(final_path, backup_path)
        os.replace(tmp_path, final_path)
        try:
            _commit_task_change(task_id, commit_message)
        except Exception:
            if os.path.isdir(final_path):
                shutil.rmtree(final_path, ignore_errors=True)
            if backup_path and os.path.isdir(backup_path):
                os.replace(backup_path, final_path)
            raise
        if backup_path:
            shutil.rmtree(backup_path, ignore_errors=True)
        return True, {"status": "ok", "id": task_id}
    finally:
        if os.path.isdir(tmp_path):
            shutil.rmtree(tmp_path, ignore_errors=True)
        if backup_path and os.path.isdir(backup_path):
            shutil.rmtree(backup_path, ignore_errors=True)


def _compile_cpp(src_path, out_path):
    workdir = os.path.dirname(os.path.abspath(src_path)) or os.getcwd()
    result = run_in_sandbox(
        ["g++", "-std=c++17", "-O2", os.path.basename(src_path), "-o", os.path.basename(out_path)],
        workdir=workdir,
        language="cpp",
        timeout=30,
    )
    return result


def _compile_python(src_path):
    workdir = os.path.dirname(os.path.abspath(src_path)) or os.getcwd()
    return run_in_sandbox(
        ["python3", "-m", "py_compile", os.path.basename(src_path)],
        workdir=workdir,
        language="python",
        timeout=30,
    )


def _run_with_limits(cmd, input_data, timeout_sec, workdir=None, language="cpp"):
    start = time.perf_counter()
    try:
        run_res = run_in_sandbox(
            cmd,
            workdir=workdir or os.getcwd(),
            language=language,
            input_data=input_data,
            timeout=timeout_sec,
        )
    except (subprocess.TimeoutExpired, SandboxError):
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        return {
            "timeout": True,
            "timeMs": elapsed_ms,
            "memoryMb": None,
            "runRes": None
        }
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    return {
        "timeout": bool(getattr(run_res, "timeout", False)),
        "timeMs": elapsed_ms,
        "memoryMb": run_res.memory_mb,
        "runRes": run_res
    }


def _run_cpp_single(code, input_data, timeout_sec):
    with _runtime_tempdir("run_cpp_") as tmp:
        src_path = os.path.join(tmp, "main.cpp")
        bin_path = os.path.join(tmp, "main")
        _write_text(src_path, code)

        compile_res = _compile_cpp(src_path, bin_path)
        if compile_res.returncode != 0:
            print("run-single cpp compile failed:", (compile_res.stderr or "")[:2000])
            return {
                "status": "CE",
                "output": ""
            }

        run_info = _run_with_limits(["./main"], input_data, timeout_sec, workdir=tmp, language="cpp")
        if run_info["timeout"]:
            return {
                "status": "TL",
                "output": "",
                "timeMs": run_info["timeMs"],
                "memoryMb": run_info["memoryMb"]
            }

        run_res = run_info["runRes"]
        if getattr(run_res, "memory_exceeded", False):
            return {
                "status": "ML",
                "output": run_res.stdout,
                "timeMs": run_info["timeMs"],
                "memoryMb": run_info["memoryMb"]
            }
        if run_res.returncode != 0:
            print("run-single cpp runtime failed:", (run_res.stderr or "")[:2000])
            return {
                "status": "RE",
                "output": run_res.stdout,
                "timeMs": run_info["timeMs"],
                "memoryMb": run_info["memoryMb"]
            }

        return {
            "status": "OK",
            "output": run_res.stdout,
            "timeMs": run_info["timeMs"],
            "memoryMb": run_info["memoryMb"]
        }


def _run_python_single(code, input_data, timeout_sec):
    with _runtime_tempdir("run_python_") as tmp:
        src_path = os.path.join(tmp, "main.py")
        _write_text(src_path, code)

        compile_res = _compile_python(src_path)
        if compile_res.returncode != 0:
            print("run-single py compile failed:", (compile_res.stderr or "")[:2000])
            return {
                "status": "CE",
                "output": ""
            }

        run_info = _run_with_limits(["python3", "main.py"], input_data, timeout_sec, workdir=tmp, language="python")
        if run_info["timeout"]:
            return {
                "status": "TL",
                "output": "",
                "timeMs": run_info["timeMs"],
                "memoryMb": run_info["memoryMb"]
            }

        run_res = run_info["runRes"]
        if getattr(run_res, "memory_exceeded", False):
            return {
                "status": "ML",
                "output": run_res.stdout,
                "timeMs": run_info["timeMs"],
                "memoryMb": run_info["memoryMb"]
            }
        if run_res.returncode != 0:
            print("run-single py runtime failed:", (run_res.stderr or "")[:2000])
            return {
                "status": "RE",
                "output": run_res.stdout,
                "timeMs": run_info["timeMs"],
                "memoryMb": run_info["memoryMb"]
            }

        return {
            "status": "OK",
            "output": run_res.stdout,
            "timeMs": run_info["timeMs"],
            "memoryMb": run_info["memoryMb"]
        }


def _parse_cpp_diagnostics(stderr_text):
    markers = []
    if not stderr_text:
        return markers
    pattern = re.compile(r"^(?:[^:\n]+):(\d+):(\d+):\s*(fatal error|error|warning|note):\s*(.+)$")
    severity_map = {
        "fatal error": 8,
        "error": 8,
        "warning": 4,
        "note": 2,
    }
    for raw_line in stderr_text.splitlines():
        line = raw_line.strip()
        m = pattern.match(line)
        if not m:
            continue
        line_no = int(m.group(1))
        col_no = int(m.group(2))
        kind = m.group(3).lower()
        msg = m.group(4).strip()
        markers.append({
            "startLineNumber": line_no,
            "startColumn": max(1, col_no),
            "endLineNumber": line_no,
            "endColumn": max(2, col_no + 1),
            "message": f"{kind}: {msg}",
            "severity": severity_map.get(kind, 8),
        })
    return markers


def _parse_python_diagnostics(stderr_text):
    markers = []
    if not stderr_text:
        return markers
    line_no = None
    col_no = 1
    message = ""
    file_line = re.search(r'File\s+"[^"]*",\s+line\s+(\d+)', stderr_text)
    if file_line:
        line_no = int(file_line.group(1))
    syntax_msg = re.search(r"^(SyntaxError|IndentationError|TabError):\s*(.+)$", stderr_text, re.MULTILINE)
    if syntax_msg:
        message = f"{syntax_msg.group(1)}: {syntax_msg.group(2)}"
    elif stderr_text.strip():
        message = stderr_text.strip().splitlines()[-1]
    if line_no:
        markers.append({
            "startLineNumber": line_no,
            "startColumn": col_no,
            "endLineNumber": line_no,
            "endColumn": col_no + 1,
            "message": message or "python error",
            "severity": 8,
        })
    return markers


def _diagnose_cpp(code):
    with _runtime_tempdir("diag_cpp_") as tmp:
        src_path = os.path.join(tmp, "main.cpp")
        _write_text(src_path, code)
        result = run_in_sandbox(
            ["g++", "-std=c++17", "-fsyntax-only", "main.cpp"],
            workdir=tmp,
            language="cpp",
            timeout=20,
        )
        stderr_text = (result.stderr or "").strip()
        markers = _parse_cpp_diagnostics(stderr_text)
        return {
            "ok": result.returncode == 0,
            "markers": markers
        }


def _diagnose_python(code):
    with _runtime_tempdir("diag_py_") as tmp:
        src_path = os.path.join(tmp, "main.py")
        _write_text(src_path, code)
        result = _compile_python(src_path)
        stderr_text = (result.stderr or "").strip()
        markers = _parse_python_diagnostics(stderr_text)
        return {
            "ok": result.returncode == 0,
            "markers": markers
        }


def _format_cpp(code):
    with _runtime_tempdir("fmt_cpp_") as tmp:
        src_path = os.path.join(tmp, "main.cpp")
        _write_text(src_path, code)
        result = run_in_sandbox(
            ["clang-format", "-i", "main.cpp"],
            workdir=tmp,
            language="cpp",
            timeout=20,
        )
        if result.returncode != 0:
            print("format cpp failed:", (result.stderr or "")[:2000])
            return {"ok": False, "formatted": code}
        with open(src_path, "r", encoding="utf-8") as f:
            formatted = f.read()
        return {"ok": True, "formatted": formatted}


def _format_python(code):
    with _runtime_tempdir("fmt_py_") as tmp:
        src_path = os.path.join(tmp, "main.py")
        _write_text(src_path, code)
        result = run_in_sandbox(
            ["python3", "-m", "black", "--quiet", "main.py"],
            workdir=tmp,
            language="python",
            timeout=20,
        )
        if result.returncode != 0:
            print("format py failed:", (result.stderr or "")[:2000])
            return {"ok": False, "formatted": code}
        with open(src_path, "r", encoding="utf-8") as f:
            formatted = f.read()
        return {"ok": True, "formatted": formatted}


@app.route("/submit", methods=["POST", "OPTIONS"])
def submit():
    # --- OPTIONS preflight ---
    if request.method == "OPTIONS":
        print("=== OPTIONS OK ===")
        return ("", 200)

    print("\n=== ПОЛУЧЕН POST /submit ===")

    # Never log the request body: it contains the user's submitted source code.
    data = request.get_json(silent=True) or {}

    login, auth_error = _require_user_login()
    if auth_error:
        return auth_error

    payload, payload_error = _validate_submit_payload(data)
    if payload_error:
        return payload_error

    task = str(payload["task_id"])
    code = payload["code"]
    contest_id = payload["contest_id"]
    tier = _subscription_tier_label(login)
    has_priority = tier in {"pro", "pro_plus"}
    _ensure_tasks_sync_worker()
    if not _rate_limit_global("submit_global", SUBMIT_GLOBAL_RATE_LIMIT, SUBMIT_GLOBAL_RATE_WINDOW):
        return _api_error("service_busy", 429, "GLOBAL_RATE_LIMIT_EXCEEDED")
    if not _rate_limit("submit", login, limit=_submission_rate_limit_for_tier(tier), per_seconds=60):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    print(f"Task = {task}")
    print("Code length:", len(code))
    print("User =", login)
    _ensure_submit_worker()

    # Do not run git sync in the hot path. Verify task exists in local mirror.
    if not read_task_meta(task):
        return _api_error("task_not_found", 404, "TASK_NOT_FOUND")
    if not _task_access_allowed(task, viewer_login=login, viewer_is_admin=_is_admin_request()):
        return _api_error("forbidden", 403, "FORBIDDEN")
    # The point of a task is to find the bug, not to rewrite the solution:
    # a fix may touch no more lines than the reference fix does.
    change_budget = task_change_budget(task)
    if change_budget is not None:
        changed_lines = count_changed_lines(task_broken_code(task), code)
        if changed_lines > change_budget:
            return jsonify({
                "error": "too_many_changes",
                "code": "TOO_MANY_CHANGES",
                "changedLines": changed_lines,
                "maxChangedLines": change_budget,
            }), 400
    char_budget = task_char_budget(task)
    if char_budget is not None:
        changed_chars = count_changed_chars(task_broken_code(task), code)
        if changed_chars > char_budget:
            return jsonify({
                "error": "too_many_changes",
                "code": "TOO_MANY_CHANGED_CHARS",
                "changedChars": changed_chars,
                "maxChangedChars": char_budget,
            }), 400
    with SUBMIT_QUEUE_LOCK:
        if (len(SUBMIT_QUEUE) + len(SUBMIT_QUEUE_PRO)) >= MAX_SUBMIT_QUEUE_SIZE:
            return _api_error("queue_overloaded", 503, "QUEUE_OVERLOADED")

    submission_ref = None
    firebase_error = None
    firebase_saved = False

    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not FIREBASE_READY:
        return _api_error("submit_storage_unavailable", 503, "SUBMIT_STORAGE_UNAVAILABLE")

    record = {
        "login": str(login),
        "task": int(task),
        "verdict": "QUEUE",
        "date": int(time.time() * 1000),
        "contestId": contest_id or None
    }
    try:
        submission_ref = db.reference("submissions/global").push()
        submission_ref.set(record)
        invalidate_submissions(sys.modules[__name__], login, contest_id)
        firebase_saved = True
    except Exception as e:
        firebase_error = f"firebase_write_error: {e}"
        print(firebase_error)
        return _api_error("submit_storage_write_failed", 503, "SUBMIT_STORAGE_WRITE_FAILED")

    submission_id = submission_ref.key if submission_ref is not None else None
    with SUBMIT_QUEUE_COND:
        if (len(SUBMIT_QUEUE) + len(SUBMIT_QUEUE_PRO)) >= MAX_SUBMIT_QUEUE_SIZE:
            if submission_id and FIREBASE_READY:
                try:
                    db.reference(f"submissions/global/{submission_id}").update({"verdict": "ERROR"})
                except Exception:
                    pass
            return _api_error("queue_overloaded", 503, "QUEUE_OVERLOADED")
        job = {
            "task": task,
            "code": code,
            "submission_id": submission_id,
            "login": login,
            "contestId": contest_id or None,
            "queued_at": time.time(),
        }
        if has_priority:
            SUBMIT_QUEUE_PRO.append(job)
            queue_position = len(SUBMIT_QUEUE_PRO)
        else:
            SUBMIT_QUEUE.append(job)
            queue_position = len(SUBMIT_QUEUE) + len(SUBMIT_QUEUE_PRO)
        SUBMIT_QUEUE_COND.notify()

    return jsonify({
        "status": "QUEUE",
        "statusLabel": "QUEUE",
        "submissionId": submission_id,
        "queuePosition": queue_position,
        "firebaseSaved": firebase_saved,
        "priority": "pro" if has_priority else "free",
        "tier": tier
    })


@app.route("/submissions/<submission_id>/diagnostics", methods=["GET"])
def submission_diagnostics(submission_id):
    login, auth_error = _require_user_login()
    if auth_error:
        return auth_error
    submission_id = str(submission_id or "").strip()
    if not re.fullmatch(r"[-A-Za-z0-9_]{1,128}", submission_id):
        return _api_error("invalid_submission_id", 400, "INVALID_SUBMISSION_ID")
    if not _rate_limit("submission_diagnostics", login, limit=120, per_seconds=60):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")

    submission = db.reference(f"submissions/global/{submission_id}").get()
    if not isinstance(submission, dict):
        return _api_error("submission_not_found", 404, "SUBMISSION_NOT_FOUND")
    owner = str(submission.get("login") or submission.get("user") or "").strip()
    is_admin = bool(db.reference(f"admins/{login}").get())
    if owner != login and not is_admin:
        return _api_error("forbidden", 403, "FORBIDDEN")

    diagnostics = db.reference(f"submissionDiagnostics/{submission_id}").get()
    if not isinstance(diagnostics, dict) or not str(diagnostics.get("details") or "").strip():
        return _api_error("diagnostics_not_found", 404, "DIAGNOSTICS_NOT_FOUND")
    if str(diagnostics.get("login") or "").strip() != owner:
        return _api_error("diagnostics_owner_mismatch", 409, "DIAGNOSTICS_OWNER_MISMATCH")
    return jsonify({
        "submissionId": submission_id,
        "verdict": "CE",
        "details": str(diagnostics.get("details"))[:16_000],
    })


def _normalize_auth_email(value):
    email = str(value or "").strip().lower()
    if len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        return ""
    return email


def _firebase_identity_request(endpoint, payload):
    if not PUBLIC_FIREBASE_WEB_API_KEY:
        return None, "firebase_auth_not_configured"
    url = (
        "https://identitytoolkit.googleapis.com/v1/"
        + str(endpoint).lstrip("/")
        + "?key="
        + urllib.parse.quote(PUBLIC_FIREBASE_WEB_API_KEY, safe="")
    )
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            return json.loads(resp.read().decode("utf-8")), None
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
            code = str((body.get("error") or {}).get("message") or "firebase_auth_rejected")
        except Exception:
            code = "firebase_auth_rejected"
        return None, code.split(" : ", 1)[0]
    except Exception:
        return None, "firebase_auth_unavailable"


def _login_for_identity(uid, email=""):
    login = db.reference(f"userAuthMap/{uid}").get()
    if login:
        return str(login).strip()
    email = _normalize_auth_email(email)
    if email:
        login = db.reference(f"emailToLogin/{email.replace('.', ',')}").get()
        if login:
            return str(login).strip()
    return ""


@app.route("/auth/login", methods=["POST"])
def auth_login():
    if not _rate_limit("auth_login", _request_ip(), limit=12, per_seconds=300):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    data = request.get_json(silent=True) or {}
    identity = str(data.get("identity") or "").strip()
    password = str(data.get("password") or "")
    if not identity or not password or len(identity) > 254 or len(password) > 256:
        return _api_error("invalid_credentials", 401, "INVALID_CREDENTIALS")

    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not FIREBASE_READY:
        return _api_error("firebase_not_ready", 503, "FIREBASE_NOT_READY")

    if "@" in identity:
        email = _normalize_auth_email(identity)
    elif _is_valid_login_name(identity):
        email = _normalize_auth_email(db.reference(f"users/{identity}/email").get())
    else:
        email = ""
    if not email:
        return _api_error("invalid_credentials", 401, "INVALID_CREDENTIALS")

    auth_result, auth_error = _firebase_identity_request(
        "accounts:signInWithPassword",
        {"email": email, "password": password, "returnSecureToken": True},
    )
    if auth_error:
        if auth_error in {"firebase_auth_not_configured", "firebase_auth_unavailable"}:
            return _api_error("auth_unavailable", 503, "AUTH_UNAVAILABLE")
        return _api_error("invalid_credentials", 401, "INVALID_CREDENTIALS")

    uid = str((auth_result or {}).get("localId") or "").strip()
    login = _login_for_identity(uid, email)
    if not uid or not _is_valid_login_name(login):
        return _api_error("account_not_initialized", 409, "ACCOUNT_NOT_INITIALIZED")
    try:
        custom_token = admin_auth.create_custom_token(uid)
        if isinstance(custom_token, bytes):
            custom_token = custom_token.decode("utf-8")
    except Exception as exc:
        return _server_error("custom_token_failed", "CUSTOM_TOKEN_FAILED", exc=exc)
    return jsonify({"ok": True, "customToken": custom_token, "login": login})


@app.route("/auth/password-reset", methods=["POST"])
def auth_password_reset():
    if not _rate_limit("auth_password_reset", _request_ip(), limit=6, per_seconds=900):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    data = request.get_json(silent=True) or {}
    identity = str(data.get("identity") or "").strip()
    if not identity or len(identity) > 254:
        return jsonify({"ok": True})

    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not FIREBASE_READY:
        return _api_error("firebase_not_ready", 503, "FIREBASE_NOT_READY")
    if "@" in identity:
        email = _normalize_auth_email(identity)
    elif _is_valid_login_name(identity):
        email = _normalize_auth_email(db.reference(f"users/{identity}/email").get())
    else:
        email = ""
    if not email:
        return jsonify({"ok": True})

    _, auth_error = _firebase_identity_request(
        "accounts:sendOobCode",
        {"requestType": "PASSWORD_RESET", "email": email},
    )
    if auth_error in {"firebase_auth_not_configured", "firebase_auth_unavailable"}:
        return _api_error("auth_unavailable", 503, "AUTH_UNAVAILABLE")
    # Do not reveal whether an email/login exists.
    return jsonify({"ok": True})


@app.route("/auth/finalize-profile", methods=["POST"])
def auth_finalize_profile():
    identity, auth_error = _verified_identity_from_request(require_verified_email=True)
    if auth_error:
        return auth_error
    uid = str(identity.get("uid") or "").strip()
    email = _normalize_auth_email(identity.get("email"))
    if not email:
        return _api_error("email_required", 400, "EMAIL_REQUIRED")
    if not _rate_limit("auth_finalize_profile", uid, limit=10, per_seconds=300):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")

    data = request.get_json(silent=True) or {}
    requested_login = str(data.get("login") or "").strip()
    mapped_login = _login_for_identity(uid, email)
    login = mapped_login or requested_login
    if not _is_valid_login_name(login):
        return _api_error("invalid_login", 400, "INVALID_LOGIN")

    now = _now_ms()
    uid_mapping = db.reference(f"userAuthMap/{uid}").get()
    if uid_mapping and str(uid_mapping).strip() != login:
        return _api_error("identity_conflict", 409, "IDENTITY_CONFLICT")
    email_key = email.replace(".", ",")
    email_mapping = db.reference(f"emailToLogin/{email_key}").get()
    if email_mapping and str(email_mapping).strip() != login:
        return _api_error("email_taken", 409, "EMAIL_TAKEN")

    class LoginTaken(Exception):
        pass

    def claim_login(current):
        if current and not isinstance(current, dict):
            raise LoginTaken()
        value = dict(current) if isinstance(current, dict) else {}
        existing_uid = str(value.get("id") or "").strip()
        if existing_uid and existing_uid != uid:
            raise LoginTaken()
        value.update({
            "login": login,
            "id": uid,
            "email": email,
            "emailVerified": True,
            "created": value.get("created") or now,
            "avatarUrl": str(value.get("avatarUrl") or ""),
            "coverUrl": str(value.get("coverUrl") or ""),
            "updatedAt": now,
        })
        if not isinstance(value.get("stats"), dict):
            value["stats"] = {"exp": 0, "cnt": 0, "rating": 0, "solved": {}}
        return value

    user_ref = db.reference(f"users/{login}")
    try:
        user_value = user_ref.transaction(claim_login)
    except LoginTaken:
        return _api_error("login_taken", 409, "LOGIN_TAKEN")
    except Exception as exc:
        return _server_error("profile_finalize_failed", "PROFILE_FINALIZE_FAILED", exc=exc)

    public_ref = db.reference(f"publicProfiles/{login}")
    public_value = public_ref.get() or {}
    public_value = dict(public_value) if isinstance(public_value, dict) else {}
    public_value.update({
        "login": login,
        "avatarUrl": user_value.get("avatarUrl", ""),
        "coverUrl": user_value.get("coverUrl", ""),
        "stats": {
            "exp": max(0, _to_int(user_value["stats"].get("exp"))),
            "cnt": max(0, _to_int(user_value["stats"].get("cnt"))),
            "rating": max(0, _to_int(user_value["stats"].get("rating"))),
        },
        "profileStyle": public_value.get("profileStyle") if isinstance(public_value.get("profileStyle"), dict) else {"coverId": None},
        "updatedAt": now,
    })

    leaderboard_ref = db.reference(f"ratingLeaderboard/{login}")
    leaderboard_value = leaderboard_ref.get() or {}
    leaderboard_value = dict(leaderboard_value) if isinstance(leaderboard_value, dict) else {}
    leaderboard_value.update({
        "login": login,
        "exp": public_value["stats"]["exp"],
        "cnt": public_value["stats"]["cnt"],
        "rating": public_value["stats"]["rating"],
        "avatarUrl": user_value.get("avatarUrl", ""),
        "profileStyle": leaderboard_value.get("profileStyle") if isinstance(leaderboard_value.get("profileStyle"), dict) else {"coverId": None},
        "updatedAt": now,
    })
    try:
        db.reference("/").update({
            f"publicProfiles/{login}": public_value,
            f"ratingLeaderboard/{login}": leaderboard_value,
            f"userAuthMap/{uid}": login,
            f"emailToLogin/{email_key}": login,
        })
    except Exception as exc:
        return _server_error("profile_finalize_failed", "PROFILE_FINALIZE_FAILED", exc=exc)
    return jsonify({"ok": True, "login": login})


@app.route("/auth/verify-captcha", methods=["POST", "OPTIONS"])
def auth_verify_captcha():
    if request.method == "OPTIONS":
        return ("", 204)

    if not _rate_limit("verify_captcha", _request_ip(), limit=30, per_seconds=60):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")

    data = request.get_json(silent=True) or {}
    token = str(data.get("token", "")).strip()
    ok, error_code = _verify_captcha_token(token, remote_ip=_request_ip())
    if not ok:
        status = 503 if error_code == "captcha_not_configured" else 400
        return jsonify({"ok": False, "error": error_code or "captcha_invalid"}), status

    return jsonify({"ok": True})


@app.route("/tasks/list", methods=["GET"])
def tasks_list():
    if not _ready_tasks_for_read():
        return _api_error("tasks_sync_failed", 500, "TASKS_SYNC_FAILED")
    viewer_login, viewer_is_admin = _viewer_from_auth_header()
    response = jsonify(list_tasks(viewer_login=viewer_login, viewer_is_admin=viewer_is_admin))
    if request.headers.get("Authorization"):
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Vary"] = "Authorization"
    return response


@app.route("/tasks/<int:task_id>/verification", methods=["POST"])
@app.post("/counterexamples/<int:task_id>/verification", defaults={"counter": True})
def tasks_set_verification(task_id, counter=False):
    if not _is_admin_request():
        return _api_error("admin_required", 403, "ADMIN_REQUIRED")
    if not _rate_limit("tasks_verification", "admin", limit=60, per_seconds=60):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    if not sync_tasks_repo():
        return _api_error("tasks_sync_failed", 500, "TASKS_SYNC_FAILED")

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return _api_error("invalid_status", 400, "INVALID_STATUS")
    status = str(data.get("status") or "").strip().lower()
    if status not in {"approved", "pending"}:
        return _api_error("invalid_status", 400, "INVALID_STATUS")

    with TASKS_SYNC_LOCK:
        return _set_verification(task_id, status, counter)


def _set_verification(task_id, status, counter):
    if counter:
        package = counterexamples.load_package(TASKS_REPO_DIR, task_id)
        if not package:
            return _api_error("not_found", 404, "NOT_FOUND")
        root, problem = package
        problem_path = root / "problem.json"
    else:
        problem_path = _problem_path(task_id)
        problem = _read_json(problem_path)
    if not isinstance(problem, dict) or not problem:
        return _api_error("not_found", 404, "NOT_FOUND")

    if task_verification_status(problem) == status and "verificationStatus" in problem:
        return jsonify({"ok": True, "id": task_id, "verificationStatus": status})

    problem["verificationStatus"] = status
    try:
        content = json.dumps(problem, ensure_ascii=False, indent=2) + "\n"
        if counter:
            _publish_counter_manifest(problem_path, content, f"Set counterexample {task_id} verification to {status}")
        else:
            _write_text(problem_path, content)
            _commit_task_change(task_id, f"Set task {task_id} verification to {status}")
    except Exception as exc:
        return _server_error("git_failed", "TASK_VERIFICATION_FAILED", exc=exc)
    return jsonify({"ok": True, "id": task_id, "verificationStatus": status})


def _publish_counter_manifest(path, content, message):
    # Keep pending tasks out of the public checkout until the push succeeds.
    _ensure_git_identity()
    env = _git_env()

    def git(*args, stdin=None):
        return subprocess.run(
            ["git", "-C", TASKS_REPO_DIR, *args], env=env, input=stdin,
            capture_output=True, text=True, check=True, timeout=60,
        ).stdout.strip()

    branch = git("symbolic-ref", "HEAD")
    base = git("rev-parse", "HEAD")
    relative = os.path.relpath(path, TASKS_REPO_DIR)
    with tempfile.TemporaryDirectory() as temp:
        env["GIT_INDEX_FILE"] = os.path.join(temp, "index")
        git("read-tree", base)
        blob = git("hash-object", "-w", "--stdin", stdin=content)
        git("update-index", "--cacheinfo", f"100644,{blob},{relative}")
        commit = git("commit-tree", git("write-tree"), "-p", base, "-m", message)
    del env["GIT_INDEX_FILE"]
    git("push", "origin", f"{commit}:{branch}")
    git("merge", "--ff-only", commit)


@app.route("/tasks/<int:task_id>/admin-bundle", methods=["GET"])
def tasks_admin_bundle(task_id):
    if not _is_admin_request():
        return _api_error("admin_required", 403, "ADMIN_REQUIRED")
    if not sync_tasks_repo():
        return _api_error("tasks_sync_failed", 500, "TASKS_SYNC_FAILED")

    problem = read_problem_config(task_id)
    if not problem:
        return abort(404)

    statement = problem.get("statement") or {}
    files = problem.get("files") or {}
    checker = problem.get("checker") or {}
    grader = problem.get("grader") or {}
    interactor = problem.get("interactor") or {}

    tests = []
    for item in problem.get("tests") or []:
        tests.append({
            "id": item.get("id"),
            "name": item.get("name"),
            "visibility": item.get("visibility", "private"),
            "group": item.get("group", item.get("subtask", 1)),
            "subtask": item.get("subtask", 1),
            "points": item.get("points", 0),
            "input": _task_text(task_id, item.get("input")),
            "output": _task_text(task_id, item.get("answer"))
        })

    return jsonify({
        "problem": problem,
        "files": {
            "statementTex": _task_text(task_id, statement.get("tex")),
            "statementHtml": _task_text(task_id, statement.get("html")),
            "help": _task_text(task_id, statement.get("hint")),
            "editorial": _task_text(task_id, statement.get("editorial")),
            "code": _task_text(task_id, files.get("code")),
            "solution": _task_text(task_id, files.get("solution")),
            "generator": _task_text(task_id, files.get("generator")),
            "validator": _task_text(task_id, files.get("validator")),
            "checker": _task_text(task_id, checker.get("path") or files.get("checker")),
            "grader": _task_text(task_id, grader.get("source")),
            "graderHeader": _task_text(task_id, grader.get("header")),
            "interactor": _task_text(task_id, interactor.get("source")),
        },
        "tests": tests
    })


@app.route("/tasks/<int:task_id>/admin-review", methods=["GET"])
def tasks_admin_review(task_id):
    if not _is_admin_request():
        return _api_error("admin_required", 403, "ADMIN_REQUIRED")
    if not sync_tasks_repo():
        return _api_error("tasks_sync_failed", 500, "TASKS_SYNC_FAILED")

    problem = read_problem_config(task_id)
    if not problem:
        return abort(404)

    statement = problem.get("statement") or {}
    files = problem.get("files") or {}
    return jsonify({
        "editorial": _task_text(task_id, statement.get("editorial")),
        "hypothesis": _task_text(task_id, statement.get("hypothesis")),
        "solution": _task_text(task_id, files.get("solution")),
        "kinds": task_kinds(problem),
        "maxChangedLines": task_change_budget(task_id, problem),
        "maxChangedChars": task_char_budget(task_id, problem),
    })


@app.route("/tasks/<int:task_id>/<path:filename>", methods=["GET"])
def tasks_file(task_id, filename):
    if not _ready_tasks_for_read():
        return _api_error("tasks_sync_failed", 500, "TASKS_SYNC_FAILED")
    viewer_login, viewer_is_admin = _viewer_from_auth_header()
    if not _task_access_allowed(task_id, viewer_login=viewer_login, viewer_is_admin=viewer_is_admin):
        return _api_error("forbidden", 403, "FORBIDDEN")
    if filename == "problem.json":
        problem = read_problem_config(task_id)
        if not problem:
            return abort(404)
        return jsonify(public_problem_meta(problem))
    if filename == "meta.json":
        meta = read_task_meta(task_id)
        if not meta:
            return abort(404)
        return jsonify(meta)
    path = safe_task_file(task_id, filename)
    if not path:
        return abort(404)
    return send_file(path)


@app.route("/tasks/create", methods=["POST"])
def tasks_create():
    actor, actor_error = _require_task_manager()
    if actor_error:
        return actor_error
    if not _rate_limit("tasks_create", actor, limit=20, per_seconds=60):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    if not sync_tasks_repo():
        return _api_error("tasks_sync_failed", 500, "TASKS_SYNC_FAILED")

    data = request.get_json(silent=True) or {}
    meta = data.get("meta") or {}
    files = data.get("files") or {}
    tests = data.get("tests") or []
    if not isinstance(meta, dict) or not isinstance(files, dict) or not isinstance(tests, list):
        return _api_error("invalid_payload", 400, "INVALID_PAYLOAD")
    statement_text = files.get("statement")
    if statement_text is not None and (not isinstance(statement_text, str) or len(statement_text) > MAX_STATEMENT_LEN):
        return _api_error("invalid_statement", 400, "INVALID_STATEMENT")
    for key in ("code", "solution", "generator", "checker", "validator", "grader", "graderHeader", "interactor"):
        value = files.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            return _api_error("invalid_payload", 400, "INVALID_PAYLOAD")
        if len(value.encode("utf-8", errors="replace")) > MAX_CODE_SIZE_BYTES:
            return _api_error("payload_too_large", 400, "PAYLOAD_TOO_LARGE")

    task_id = meta.get("id")
    if not isinstance(task_id, int):
        return _api_error("new_task_creation_disabled", 400, "NEW_TASK_CREATION_DISABLED")
    if not os.path.isdir(task_dir(task_id)):
        return _api_error("new_task_creation_disabled", 400, "NEW_TASK_CREATION_DISABLED")
    existing_problem = read_problem_config(task_id)
    meta["verificationStatus"] = task_verification_status(existing_problem)

    title = meta.get("title")
    if not _is_nonempty_string(title) or len(str(title)) > MAX_TASK_TITLE_LEN:
        return _api_error("title_required", 400, "TITLE_REQUIRED")
    tags = meta.get("tags")
    if tags is not None:
        if not isinstance(tags, list) or len(tags) > MAX_TAGS_COUNT:
            return _api_error("invalid_tags", 400, "INVALID_TAGS")
        for tag in tags:
            if not isinstance(tag, str) or not tag.strip() or len(tag) > MAX_TAG_LEN:
                return _api_error("invalid_tags", 400, "INVALID_TAGS")
    meta.pop("author", None)
    if actor != "admin":
        meta["ownerLogin"] = actor
        meta["visibility"] = str(meta.get("visibility") or "private").strip().lower()
    else:
        vis = str(meta.get("visibility") or "public").strip().lower()
        meta["visibility"] = vis if vis in {"public", "private"} else "public"
    lang = normalize_language(meta.get("language"))
    if lang not in SUPPORTED_LANGUAGES:
        return _api_error("language_not_supported", 400, "LANGUAGE_NOT_SUPPORTED")
    meta["language"] = lang

    try:
        ok, payload = _save_task_payload(task_id, meta, files, tests, f"Add task {task_id}")
    except Exception as e:
        return _server_error("git_failed", "TASK_CREATE_GIT_FAILED", exc=e)
    if not ok:
        return _api_error(payload.get("error", "task_create_failed"), 400, "TASK_CREATE_FAILED")
    return jsonify(payload)


def _safe_extract_zip(archive, dest_dir):
    with zipfile.ZipFile(archive) as zf:
        dest_abs = os.path.abspath(dest_dir)
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ValueError("zip_too_many_entries")
        total = 0
        for info in infos:
            target = os.path.abspath(os.path.join(dest_abs, info.filename))
            if target != dest_abs and not target.startswith(dest_abs + os.sep):
                raise ValueError("unsafe_zip_path")
            # Refuse symlink entries: extracting one lets a later entry (or the
            # judge) write through it to an arbitrary path.
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("unsafe_zip_symlink")
            if info.file_size > MAX_ZIP_ENTRY_BYTES:
                raise ValueError("zip_entry_too_large")
            total += info.file_size
            if total > MAX_ZIP_TOTAL_BYTES:
                raise ValueError("zip_too_large")
        zf.extractall(dest_abs)


@app.route("/tasks/import-polygon", methods=["POST"])
def tasks_import_polygon():
    actor, actor_error = _require_task_manager()
    if actor_error:
        return actor_error
    if not _rate_limit("tasks_import_polygon", actor, limit=15, per_seconds=60):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    if not sync_tasks_repo():
        return _api_error("tasks_sync_failed", 500, "TASKS_SYNC_FAILED")

    upload = request.files.get("archive")
    if not upload:
        return _api_error("archive_required", 400, "ARCHIVE_REQUIRED")
    buggy_code = (request.form.get("buggyCode") or "").strip()
    if not buggy_code:
        return _api_error("buggy_code_required", 400, "BUGGY_CODE_REQUIRED")
    if len(buggy_code.encode("utf-8", errors="replace")) > MAX_CODE_SIZE_BYTES:
        return _api_error("code_too_large", 400, "CODE_TOO_LARGE")

    language = normalize_language(request.form.get("language"))
    if language not in SUPPORTED_LANGUAGES:
        return _api_error("language_not_supported", 400, "LANGUAGE_NOT_SUPPORTED")
    task_type = str(request.form.get("taskType") or "standard").strip().lower()
    if task_type not in ("standard", "grader", "interactive"):
        task_type = "standard"
    scoring_mode = str(request.form.get("scoringMode") or "ioi").strip().lower()
    if scoring_mode not in ("ioi", "icpc"):
        scoring_mode = "ioi"

    title_override = (request.form.get("title") or "").strip()
    difficulty_override = (request.form.get("difficulty") or "").strip()
    type_override = (request.form.get("type") or "").strip()
    code_explanation_latex = (request.form.get("codeExplanationLatex") or "").strip()

    task_id = _next_task_id()

    with tempfile.TemporaryDirectory(prefix="polygon_import_") as tmp:
        archive_path = os.path.join(tmp, "polygon.zip")
        extract_path = os.path.join(tmp, "extract")
        os.makedirs(extract_path, exist_ok=True)
        upload.save(archive_path)
        try:
            _safe_extract_zip(archive_path, extract_path)
            payload = parse_polygon_package(extract_path, task_id)
            if title_override:
                payload["meta"]["title"] = title_override
            payload["meta"]["language"] = language
            payload["meta"]["taskType"] = task_type
            payload["meta"]["scoringMode"] = scoring_mode
            payload["meta"]["verificationStatus"] = "pending"
            if actor != "admin":
                payload["meta"]["ownerLogin"] = actor
                payload["meta"]["visibility"] = "private"
            else:
                vis = str(payload["meta"].get("visibility") or "public").strip().lower()
                payload["meta"]["visibility"] = vis if vis in {"public", "private"} else "public"
            if difficulty_override:
                payload["meta"]["difficulty"] = difficulty_override
            if type_override:
                payload["meta"]["type"] = type_override
            payload["files"]["code"] = buggy_code
            if code_explanation_latex:
                payload["files"]["help"] = code_explanation_latex
            ok, result = _save_task_payload(
                task_id,
                payload["meta"],
                payload["files"],
                payload["tests"],
                f"Import Polygon task {task_id}"
            )
        except (PolygonImportError, zipfile.BadZipFile, ValueError) as e:
            print("polygon import failed:", e)
            return _api_error("polygon_import_failed", 400, "POLYGON_IMPORT_FAILED")
        except Exception as e:
            return _server_error("git_failed", "POLYGON_IMPORT_GIT_FAILED", exc=e)

    if not ok:
        return _api_error(result.get("error", "polygon_import_failed"), 400, "POLYGON_IMPORT_FAILED")
    return jsonify(result)


@app.route("/tasks/delete", methods=["POST"])
def tasks_delete():
    if not _is_admin_request():
        return _api_error("admin_required", 403, "ADMIN_REQUIRED")
    if not _rate_limit("tasks_delete", "admin", limit=20, per_seconds=60):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    if not sync_tasks_repo():
        return _api_error("tasks_sync_failed", 500, "TASKS_SYNC_FAILED")

    data = request.get_json(silent=True) or {}
    task_id = data.get("id")
    if not isinstance(task_id, int):
        return _api_error("id_required", 400, "ID_REQUIRED")

    task_path = task_dir(task_id)
    if not os.path.isdir(task_path):
        return _api_error("not_found", 404, "NOT_FOUND")

    try:
        shutil.rmtree(task_path)
    except Exception as e:
        return _server_error("delete_failed", "TASK_DELETE_FAILED", exc=e)

    try:
        _commit_task_change(task_id, f"Delete task {task_id}")
    except Exception as e:
        return _server_error("git_failed", "TASK_DELETE_GIT_FAILED", exc=e)

    return jsonify({"status": "ok", "id": task_id})


@app.route("/tasks/generate-tests", methods=["POST"])
def tasks_generate_tests():
    actor, actor_error = _require_task_manager()
    if actor_error:
        return actor_error
    if not _rate_limit("tasks_generate_tests", actor, limit=10, per_seconds=60):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")

    data = request.get_json(silent=True) or {}
    generator_code = data.get("generator", "")
    solution_code = data.get("solution", "")
    count = data.get("count", 0)
    lang = normalize_language(data.get("language"))

    if not isinstance(count, int) or count <= 0:
        return _api_error("count_required", 400, "COUNT_REQUIRED")
    if count > MAX_GENERATED_TESTS:
        return _api_error("count_too_large", 400, "COUNT_TOO_LARGE")
    if not generator_code.strip():
        return _api_error("generator_required", 400, "GENERATOR_REQUIRED")
    if not solution_code.strip():
        return _api_error("solution_required", 400, "SOLUTION_REQUIRED")
    if len(generator_code.encode("utf-8", errors="replace")) > MAX_CODE_SIZE_BYTES:
        return _api_error("generator_too_large", 400, "GENERATOR_TOO_LARGE")
    if len(solution_code.encode("utf-8", errors="replace")) > MAX_CODE_SIZE_BYTES:
        return _api_error("solution_too_large", 400, "SOLUTION_TOO_LARGE")

    with _runtime_tempdir("generate_tests_") as tmp:
        if lang == "python":
            gen_src = os.path.join(tmp, "generator.py")
            sol_src = os.path.join(tmp, "solution.py")
            _write_text(gen_src, generator_code)
            _write_text(sol_src, solution_code)

            gen_compile = _compile_python(gen_src)
            if gen_compile.returncode != 0:
                print("generator compile failed:", (gen_compile.stderr or "")[:2000])
                return _api_error("generator_compile_failed", 400, "GENERATOR_COMPILE_FAILED")

            sol_compile = _compile_python(sol_src)
            if sol_compile.returncode != 0:
                print("solution compile failed:", (sol_compile.stderr or "")[:2000])
                return _api_error("solution_compile_failed", 400, "SOLUTION_COMPILE_FAILED")
        else:
            gen_src = os.path.join(tmp, "generator.cpp")
            sol_src = os.path.join(tmp, "solution.cpp")
            gen_bin = os.path.join(tmp, "gen")
            sol_bin = os.path.join(tmp, "sol")
            _write_text(gen_src, generator_code)
            _write_text(sol_src, solution_code)

            gen_compile = _compile_cpp(gen_src, gen_bin)
            if gen_compile.returncode != 0:
                print("generator compile failed:", (gen_compile.stderr or "")[:2000])
                return _api_error("generator_compile_failed", 400, "GENERATOR_COMPILE_FAILED")

            sol_compile = _compile_cpp(sol_src, sol_bin)
            if sol_compile.returncode != 0:
                print("solution compile failed:", (sol_compile.stderr or "")[:2000])
                return _api_error("solution_compile_failed", 400, "SOLUTION_COMPILE_FAILED")

        tests = []
        for i in range(1, count + 1):
            try:
                if lang == "python":
                    gen_run = run_in_sandbox(
                        ["python3", "generator.py", str(i)],
                        workdir=tmp,
                        language="python",
                        timeout=5,
                    )
                else:
                    gen_run = run_in_sandbox(
                        ["./gen", str(i)],
                        workdir=tmp,
                        language="cpp",
                        timeout=5,
                    )
            except (subprocess.TimeoutExpired, SandboxError):
                return _api_error("generator_timeout", 400, "GENERATOR_TIMEOUT")

            if gen_run.returncode != 0:
                print("generator runtime failed:", (gen_run.stderr or "")[:2000], "index=", i)
                if getattr(gen_run, "timeout", False):
                    return _api_error("generator_timeout", 400, "GENERATOR_TIMEOUT")
                return _api_error("generator_runtime_failed", 400, "GENERATOR_RUNTIME_FAILED")

            inp = gen_run.stdout
            try:
                if lang == "python":
                    sol_run = run_in_sandbox(
                        ["python3", "solution.py"],
                        workdir=tmp,
                        language="python",
                        input_data=inp,
                        timeout=5,
                    )
                else:
                    sol_run = run_in_sandbox(
                        ["./sol"],
                        workdir=tmp,
                        language="cpp",
                        input_data=inp,
                        timeout=5,
                    )
            except (subprocess.TimeoutExpired, SandboxError):
                return _api_error("solution_timeout", 400, "SOLUTION_TIMEOUT")

            if sol_run.returncode != 0:
                print("solution runtime failed:", (sol_run.stderr or "")[:2000], "index=", i)
                if getattr(sol_run, "timeout", False):
                    return _api_error("solution_timeout", 400, "SOLUTION_TIMEOUT")
                return _api_error("solution_runtime_failed", 400, "SOLUTION_RUNTIME_FAILED")
            tests.append({
                "input": inp,
                "output": sol_run.stdout
            })

        return jsonify({"tests": tests})


def _counterexample_public(task):
    return (task.get("verificationStatus") == "approved" and not task_hidden_now(task)
            and task.get("visibility", "public") == "public")


def _visible_counterexample(task_id):
    if not _ready_tasks_for_read():
        return None
    package = counterexamples.load_package(TASKS_REPO_DIR, task_id)
    if package is None:
        return None
    _, task = package
    if not _counterexample_public(task) and not _is_admin_request():
        return None
    return package


@app.get("/counterexamples/catalog")
def counterexample_catalog():
    if not _ready_tasks_for_read():
        return _api_error("tasks_sync_failed", 503)
    admin = _is_admin_request()
    rows = []
    for path in (Path(TASKS_REPO_DIR) / "counterexamples").glob("*/problem.json"):
        if not path.parent.name.isdigit():
            continue
        task = _read_json(str(path)) or {}
        if task.get("mode") != "counterexample" or task.get("id") != int(path.parent.name):
            continue
        if not admin and not _counterexample_public(task):
            continue
        rows.append({key: task.get(key) for key in
                     ("id", "title", "language", "difficulty", "verificationStatus")})
    response = jsonify(sorted(rows, key=lambda row: row["id"]))
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.get("/counterexamples/<int:task_id>/admin-review")
def counterexample_admin_review(task_id):
    if not _is_admin_request():
        return _api_error("admin_required", 403, "ADMIN_REQUIRED")
    package = _visible_counterexample(task_id)
    if not package:
        return _api_error("not_found", 404, "NOT_FOUND")
    root, task = package
    response = jsonify({
        "solution": counterexamples.read_file(root, task["files"]["solution"]),
        "validator": counterexamples.read_file(root, task["files"]["validator"]),
        "witnesses": [counterexamples.read_file(root, item["input"]) for item in task.get("witnesses", [])],
    })
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.get("/counterexamples/state")
def counterexample_state():
    login, error = _require_user_login()
    if error:
        return error
    state = db.reference(f"counterexampleProgress/{login}").get() or {}
    history = list((state.get("history") or {}).values())
    history.sort(key=lambda row: row["timestamp"], reverse=True)
    return jsonify(history=history, wait=max(0, (state.get("reservation") or {}).get("until", 0) - time.time()))


@app.post("/counterexamples/<int:task_id>/run")
def counterexample_run(task_id):
    login, error = _require_user_login()
    if error:
        return error
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or set(payload) != {"input"} or not isinstance(payload["input"], str):
        return _api_error("invalid_input", 400)
    package = _visible_counterexample(task_id)
    if package is None:
        return _api_error("task_not_found", 404)
    root, task = package
    data = payload["input"]
    if len(data.encode()) > task["limits"]["inputBytes"]:
        return _api_error("input_too_large", 400)
    slot_error = _acquire_direct_exec_slot()
    if slot_error is not None:
        return slot_error
    try:
        with _runtime_tempdir("counter_run_") as tmp:
            source = counterexamples.read_file(root, task["files"]["code"])
            result = counterexamples.run_program(Path(tmp) / "code", source, task["language"],
                                                 data, task["limits"]["timeMs"] / 1000)
            if result and result.timeout:
                return jsonify(message="Превышено время выполнения")
            if not counterexamples.completed(result):
                return jsonify(message="Ошибка выполнения")
            return jsonify(message=result.stdout or "Программа ничего не вывела")
    finally:
        DIRECT_EXEC_SEMAPHORE.release()


@app.get("/counterexamples/<int:task_id>")
def counterexample_view(task_id):
    package = _visible_counterexample(task_id)
    if package is None:
        return _api_error("task_not_found", 404, "TASK_NOT_FOUND")
    return jsonify(counterexamples.public_view(*package))


@app.post("/counterexamples/<int:task_id>/submit")
def counterexample_submit(task_id):
    login, error = _require_user_login()
    if error:
        return error
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or ("input" in data) == ("generator" in data):
        return _api_error("invalid_payload", 400, "INVALID_PAYLOAD")
    if "generator" in data:
        if data.get("language") != "cpp" or not isinstance(data["generator"], str):
            return _api_error("invalid_generator", 400, "INVALID_GENERATOR")
        if len(data["generator"].encode()) > MAX_CODE_SIZE_BYTES:
            return _api_error("code_too_large", 400, "CODE_TOO_LARGE")
    elif not isinstance(data["input"], str):
        return _api_error("invalid_input", 400, "INVALID_INPUT")
    package = _visible_counterexample(task_id)
    if package is None:
        return _api_error("task_not_found", 404, "TASK_NOT_FOUND")
    slot_error = _acquire_direct_exec_slot()
    if slot_error is not None:
        return slot_error
    try:
        progress = db.reference(f"counterexampleProgress/{login}")
        now = time.time()

        request_id = secrets.token_hex(16)

        def reserve(previous):
            if previous and previous["until"] > now:
                return previous
            return {"until": now + 30, "id": request_id}

        reservation = progress.child("reservation").transaction(reserve)
        if reservation["id"] != request_id:
            return jsonify(wait=reservation["until"] - now, message="Подождите до следующей посылки."), 429
        with _runtime_tempdir("counterexample_") as tmp:
            verdict = counterexamples.judge(*package, data, Path(tmp))
        progress.child("history").push().set({
            "id": task_id, "timestamp": int(now * 1000), "verdict": verdict,
            "mode": "C++17" if "generator" in data else "Тест",
            "accepted": verdict in ("WA", "TL"),
        })
    except (SandboxError, OSError, subprocess.TimeoutExpired, ValueError, KeyError):
        verdict = "JUDGE_ERROR"
    finally:
        DIRECT_EXEC_SEMAPHORE.release()
    return jsonify({"verdict": verdict, "accepted": verdict in ("WA", "TL")})


@app.route("/run-single", methods=["POST"])
def run_single():
    user_login, auth_error = _require_user_login()
    if auth_error:
        return auth_error
    tier = _subscription_tier_label(user_login)
    payload, payload_error = _validate_run_payload(request.get_json(silent=True) or {}, tier=tier)
    if payload_error:
        return payload_error
    user_limit = RUN_SINGLE_RATE_PRO if tier in {"pro", "pro_plus"} else RUN_SINGLE_RATE_FREE
    if not _rate_limit("run_single", user_login, user_limit, 60):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    if tier in {"pro", "pro_plus"}:
        timeout_sec = RUN_SINGLE_TIMEOUT_PRO
    else:
        timeout_sec = RUN_SINGLE_TIMEOUT_FREE
    slot_error = _acquire_direct_exec_slot()
    if slot_error is not None:
        return slot_error
    try:
        if payload["language"] == "python":
            result = _run_python_single(payload["code"], payload["input"], timeout_sec)
        else:
            result = _run_cpp_single(payload["code"], payload["input"], timeout_sec)
    finally:
        DIRECT_EXEC_SEMAPHORE.release()
    result["tier"] = tier
    return jsonify(result)


@app.route("/editor/diagnostics", methods=["POST"])
def editor_diagnostics():
    user_login, auth_error = _require_user_login()
    if auth_error:
        return auth_error
    tier = _subscription_tier_label(user_login)
    if not _rate_limit("editor_diag", user_login, limit=_editor_rate_limit_for_tier(tier), per_seconds=60):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")

    data = request.get_json(silent=True) or {}
    code = data.get("code", "")
    if not isinstance(code, str):
        return _api_error("invalid_payload", 400, "INVALID_PAYLOAD")
    if len(code.encode("utf-8", errors="replace")) > MAX_CODE_SIZE_BYTES:
        return _api_error("code_too_large", 400, "CODE_TOO_LARGE")
    lang = _validate_language(data.get("language")) or "cpp"
    if not code.strip():
        return jsonify({"ok": True, "markers": []})
    slot_error = _acquire_direct_exec_slot()
    if slot_error is not None:
        return slot_error
    try:
        if lang == "python":
            result = _diagnose_python(code)
        else:
            result = _diagnose_cpp(code)
    except (subprocess.TimeoutExpired, SandboxError) as e:
        print("diagnostics timeout/error:", e)
        return _api_error("diagnostics_failed", 500, "DIAGNOSTICS_TIMEOUT")
    except Exception as e:
        return _server_error("diagnostics_failed", "DIAGNOSTICS_FAILED", exc=e)
    finally:
        DIRECT_EXEC_SEMAPHORE.release()
    return jsonify({"ok": bool(result.get("ok")), "markers": result.get("markers") or []})


@app.route("/editor/format", methods=["POST"])
def editor_format():
    user_login, auth_error = _require_user_login()
    if auth_error:
        return auth_error
    tier = _subscription_tier_label(user_login)
    if not _rate_limit("editor_format", user_login, limit=_editor_rate_limit_for_tier(tier), per_seconds=60):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")

    data = request.get_json(silent=True) or {}
    code = data.get("code", "")
    if not isinstance(code, str):
        return _api_error("invalid_payload", 400, "INVALID_PAYLOAD")
    if len(code.encode("utf-8", errors="replace")) > MAX_CODE_SIZE_BYTES:
        return _api_error("code_too_large", 400, "CODE_TOO_LARGE")
    lang = _validate_language(data.get("language")) or "cpp"
    if not code.strip():
        return jsonify({"ok": True, "formatted": ""})
    slot_error = _acquire_direct_exec_slot()
    if slot_error is not None:
        return slot_error
    try:
        if lang == "python":
            result = _format_python(code)
        else:
            result = _format_cpp(code)
    except (subprocess.TimeoutExpired, SandboxError) as e:
        print("format timeout/error:", e)
        return _api_error("format_failed", 500, "FORMAT_TIMEOUT")
    except Exception as e:
        return _server_error("format_failed", "FORMAT_FAILED", exc=e)
    finally:
        DIRECT_EXEC_SEMAPHORE.release()
    return jsonify({"ok": bool(result.get("ok")), "formatted": result.get("formatted", code)})


@app.route("/editor/ai-complete", methods=["POST"])
def editor_ai_complete():
    user_login, auth_error = _require_user_login()
    if auth_error:
        return auth_error
    tier = _subscription_tier_label(user_login)
    limit = 20 if tier == "free" else 30
    if not _rate_limit("editor_ai", user_login, limit=limit, per_seconds=60):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")

    data = request.get_json(silent=True) or {}
    language = _validate_language(data.get("language")) or "cpp"
    prefix = data.get("prefix", "")
    suffix = data.get("suffix", "")

    if not isinstance(prefix, str) or not isinstance(suffix, str):
        return _api_error("invalid_payload", 400, "INVALID_PAYLOAD")
    if len(prefix.encode("utf-8", errors="replace")) > MAX_EDITOR_PREFIX_BYTES:
        return _api_error("prefix_too_large", 400, "PREFIX_TOO_LARGE")
    if len(suffix.encode("utf-8", errors="replace")) > MAX_EDITOR_SUFFIX_BYTES:
        return _api_error("suffix_too_large", 400, "SUFFIX_TOO_LARGE")
    if not prefix.strip():
        return jsonify({"ok": True, "completion": ""})

    completion, error = _request_ai_code_completion(language, prefix, suffix)
    if error:
        status = 503 if error == "ai_completion_not_configured" else 502
        return _api_error("ai_completion_failed", status, error.upper())
    return jsonify({"ok": True, "completion": completion})


@app.route("/admin/subscriptions/update", methods=["POST"])
def admin_update_subscription():
    if not _is_admin_request():
        return _api_error("forbidden", 403, "FORBIDDEN")
    if not _rate_limit("admin_update_subscription", "admin", limit=60, per_seconds=300):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")

    data = request.get_json(silent=True) or {}
    action = str(data.get("action") or "").strip().lower()
    request_id = str(data.get("requestId") or "").strip()
    resolution = str(data.get("resolution") or "").strip().lower()

    if request_id:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id):
            return _api_error("invalid_request_id", 400, "INVALID_REQUEST_ID")
        if resolution not in {"approve", "reject"}:
            return _api_error("invalid_resolution", 400, "INVALID_RESOLUTION")
        request_ref = db.reference(f"subscriptions/requests/{request_id}")
        request_value = request_ref.get() or {}
        if not isinstance(request_value, dict):
            return _api_error("request_not_found", 404, "REQUEST_NOT_FOUND")
        login = str(request_value.get("login") or "").strip()
        action = "activate" if resolution == "approve" else "disable"
        tier = str(data.get("tier") or request_value.get("tier") or "pro").strip().lower()
    else:
        request_ref = None
        login = str(data.get("login") or "").strip()
        tier = str(data.get("tier") or "pro").strip().lower()

    if not _is_valid_login_name(login):
        return _api_error("invalid_login", 400, "INVALID_LOGIN")
    if tier not in PAID_TIERS:
        return _api_error("invalid_tier", 400, "INVALID_TIER")
    if action not in {"activate", "add_days", "infinite", "disable"}:
        return _api_error("invalid_action", 400, "INVALID_ACTION")

    days = 0
    if action == "add_days":
        raw_days = data.get("days")
        if isinstance(raw_days, bool):
            return _api_error("invalid_days", 400, "INVALID_DAYS")
        try:
            days = int(raw_days)
        except (TypeError, ValueError):
            return _api_error("invalid_days", 400, "INVALID_DAYS")
        if days == 0 or abs(days) > 3650:
            return _api_error("invalid_days", 400, "INVALID_DAYS")

    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not _ensure_firebase_ready():
        return _api_error("firebase_not_ready", 500, "FIREBASE_NOT_READY")

    user_ref = db.reference(f"users/{login}")
    if not isinstance(user_ref.get(), dict):
        return _api_error("user_not_found", 404, "USER_NOT_FOUND")

    subscription_ref = user_ref.child("subscription")
    result = {"value": None}

    def _update(current):
        value = _admin_subscription_payload(current, tier, action, days)
        result["value"] = value
        return value

    try:
        subscription_ref.transaction(_update)
        value = result["value"] or subscription_ref.get() or {}
        public_value = _public_subscription_value(login, value)
        db.reference(f"publicProfiles/{login}/subscription").set(public_value)
        db.reference(f"ratingLeaderboard/{login}/subscription").set(public_value)
        if request_ref is not None:
            request_ref.update({
                "status": "approved" if resolution == "approve" else "rejected",
                "resolvedAt": _now_ms(),
                "resolvedBy": "server_admin",
            })
        return jsonify({
            "ok": True,
            "login": login,
            "action": action,
            "subscription": _normalize_subscription(login, value, write_back=False),
        })
    except Exception as e:
        return _server_error("subscription_update_failed", "SUBSCRIPTION_UPDATE_FAILED", exc=e)


@app.route("/admin/purge-users", methods=["POST"])
def admin_purge_users():
    if not _is_admin_request():
        return _api_error("forbidden", 403, "FORBIDDEN")
    if not _rate_limit("admin_purge_users", "admin", limit=3, per_seconds=300):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")

    data = request.get_json(silent=True) or {}
    if data.get("confirm") != "DELETE_ALL_USERS":
        return _api_error("confirm_required", 400, "CONFIRM_REQUIRED")

    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not _ensure_firebase_ready():
        return _api_error("firebase_not_ready", 500, "FIREBASE_NOT_READY")

    deleted_auth = 0
    next_token = None
    try:
        while True:
            page = admin_auth.list_users(page_token=next_token, max_results=1000)
            users_batch = list(page.users)
            if not users_batch:
                break
            for u in users_batch:
                admin_auth.delete_user(u.uid)
                deleted_auth += 1
            next_token = page.next_page_token
            if not next_token:
                break
    except Exception as e:
        return _server_error("auth_purge_failed", "AUTH_PURGE_FAILED", exc=e)

    try:
        db.reference("users").set(None)
        db.reference("userAuthMap").set(None)
        db.reference("emailToLogin").set(None)
        db.reference("admins").set(None)
    except Exception as e:
        return _server_error("db_purge_failed", "DB_PURGE_FAILED", exc=e)

    return jsonify({
        "status": "ok",
        "deletedAuth": deleted_auth,
        "deletedDbNodes": ["users", "userAuthMap", "emailToLogin", "admins"]
    })


def _is_solved_submission(item):
    item = item or {}
    verdict = str(item.get("verdict", "")).strip().upper()
    status_label = str(item.get("statusLabel", "")).strip().upper()
    status = str(item.get("status", "")).strip().upper()
    raw_verdict = str(item.get("rawVerdict", "")).strip().upper()

    if verdict == "OK" or status_label == "OK" or status == "OK" or raw_verdict == "OK":
        return True

    score = item.get("score")
    try:
        if score is not None and float(str(score).replace(",", ".")) >= 100.0:
            return True
    except Exception:
        pass

    for field in (verdict, status_label, status):
        try:
            if field and float(str(field).replace(",", ".")) >= 100.0:
                return True
        except Exception:
            continue
    return False


def _normalize_solved_map(raw):
    if isinstance(raw, list):
        return {
            str(idx): True
            for idx, value in enumerate(raw)
            if bool(value)
        }
    if isinstance(raw, dict):
        return {
            str(task): True
            for task, value in raw.items()
            if bool(value)
        }
    return {}


def _mark_task_solved_for_user(login, task):
    trace = {
        "ok": False,
        "login": str(login or "").strip(),
        "task": str(task or "").strip(),
        "alreadySolved": None,
        "beforeCnt": None,
        "beforeExp": None,
        "afterCnt": None,
        "afterExp": None,
        "hasTaskAfter": None,
        "error": None,
    }
    if not FIREBASE_READY:
        trace["error"] = "FIREBASE_NOT_READY"
        return trace
    login = str(login or "").strip()
    task = str(task or "").strip()
    if not login or not task:
        trace["error"] = "INVALID_LOGIN_OR_TASK"
        return trace
    try:
        task_difficulties = _load_task_difficulties()
        stats_ref = db.reference(f"users/{login}/stats")
        current = stats_ref.get() or {}
        current = current if isinstance(current, dict) else {}
        before_solved = _normalize_solved_map(current.get("solved"))
        before_cnt = int(current.get("cnt") or 0)
        before_exp = int(current.get("exp") or 0)
        solved_map = _normalize_solved_map(current.get("solved"))
        already_solved = bool(solved_map.get(task))
        contest_exp = max(0, _to_int(current.get("contestExp")))
        trace["alreadySolved"] = already_solved
        trace["beforeCnt"] = before_cnt
        trace["beforeExp"] = before_exp
        solved_map[task] = True
        exp = contest_exp + sum(
            _xp_for_difficulty(_task_difficulty_for_xp(task_id, task_difficulties))
            for task_id in solved_map
        )
        payload = {
            "solved": solved_map,
            "cnt": len(solved_map),
            "exp": exp,
            "contestExp": contest_exp,
        }
        print(
            "[XP TRACE][SERVER] stats recompute before write:",
            {
                "login": login,
                "task": task,
                "alreadySolved": already_solved,
                "beforeCnt": before_cnt,
                "beforeExp": before_exp,
                "beforeSolvedSize": len(before_solved),
                "afterCnt": payload["cnt"],
                "afterExp": payload["exp"],
                "afterSolvedSize": len(solved_map),
            },
        )
        stats_ref.update(payload)
        final_stats = stats_ref.get() or {}
        final_stats = final_stats if isinstance(final_stats, dict) else {}
        final_solved = _normalize_solved_map(final_stats.get("solved"))
        trace["afterCnt"] = int(final_stats.get("cnt") or 0)
        trace["afterExp"] = int(final_stats.get("exp") or 0)
        trace["hasTaskAfter"] = bool(final_solved.get(task))
        now = _now_ms()
        public_stats = {
            "cnt": trace["afterCnt"],
            "exp": trace["afterExp"],
            "rating": max(0, _to_int(final_stats.get("rating"))),
        }
        db.reference("/").update({
            f"publicProfiles/{login}/stats": public_stats,
            f"publicProfiles/{login}/updatedAt": now,
            f"ratingLeaderboard/{login}/login": login,
            f"ratingLeaderboard/{login}/cnt": public_stats["cnt"],
            f"ratingLeaderboard/{login}/exp": public_stats["exp"],
            f"ratingLeaderboard/{login}/rating": public_stats["rating"],
            f"ratingLeaderboard/{login}/updatedAt": now,
        })
        _cache_delete(("profile-lite", login))
        trace["ok"] = True
        print(
            "[XP TRACE][SERVER] stats committed:",
            {
                "login": login,
                "task": task,
                "finalCnt": final_stats.get("cnt"),
                "finalExp": final_stats.get("exp"),
                "hasTask": bool(final_solved.get(task)),
            },
        )
    except Exception as e:
        print(f"mark solved stats update failed (login={login}, task={task}):", e)
        trace["error"] = str(e)
    return trace


def _xp_for_difficulty(difficulty):
    difficulty = str(difficulty or "").strip().lower()
    values = {
        "tutorial": 2,
        "easy": 4,
        "casual": 7,
        "normal": 12,
        "hard": 20,
        "insane": 30,
        "extreme": 45,
        "ultra": 60,
        "impossible": 80,
        "tourist": 110,
    }
    return values.get(difficulty, 5)


def _rank_name_by_exp(exp):
    try:
        x = int(exp)
    except Exception:
        x = 0
    if x < 20:
        return "tutorial"
    if x < 50:
        return "easy"
    if x < 100:
        return "casual"
    if x < 180:
        return "normal"
    if x < 300:
        return "hard"
    if x < 450:
        return "insane"
    if x < 650:
        return "extreme"
    if x < 900:
        return "ultra"
    if x < 1200:
        return "impossible"
    return "tourist"


def _load_task_difficulties():
    difficulties = {}
    if not os.path.isdir(TASKS_REPO_DIR):
        return difficulties
    for name in os.listdir(debug_root(TASKS_REPO_DIR)):
        if not str(name).isdigit():
            continue
        problem = _read_json(_problem_path(name)) or {}
        if problem:
            difficulties[str(name)] = str(problem.get("difficulty") or "")
            continue
        meta = _read_json(_meta_path(name)) or {}
        difficulties[str(name)] = str(meta.get("difficulty") or "")
    return difficulties


def _task_difficulty_for_xp(task_id, task_difficulties):
    try:
        numeric_id = int(str(task_id))
    except (TypeError, ValueError):
        return task_difficulties.get(str(task_id), "")
    if 0 <= numeric_id <= 22:
        return "normal"
    if numeric_id in (23, 24):
        return "hard"
    if numeric_id in (25, 26):
        return "impossible"
    return task_difficulties.get(str(task_id), "")


def _is_valid_firebase_path_part(value):
    part = str(value or "").strip()
    if not part:
        return False
    return not bool(re.search(r"[.#$/\[\]]", part))


COVER_URL_ALLOWED_HOSTS = {
    host.strip().lower()
    for host in os.getenv(
        "COVER_URL_ALLOWED_HOSTS",
        "res.cloudinary.com,codebug.online,www.codebug.online",
    ).split(",")
    if host.strip()
}


def _is_allowed_cover_url(url):
    """Cover images may only come from hosts we control or already trust.

    Any external URL here becomes a beacon that reports every profile viewer to a
    third party, and it is rendered into a CSS url() on the rating page.
    """
    value = str(url or "").strip()
    if not value:
        return False
    if value.startswith("/"):
        # Site-relative, but not protocol-relative ("//evil.example/x.png").
        return not value.startswith("//")
    if not value.startswith("https://"):
        return False
    try:
        host = urllib.parse.urlparse(value).hostname or ""
    except ValueError:
        return False
    host = host.lower()
    return host in COVER_URL_ALLOWED_HOSTS or any(
        host.endswith("." + allowed) for allowed in COVER_URL_ALLOWED_HOSTS
    )


def _is_valid_login_name(login):
    if not isinstance(login, str):
        return False
    value = login.strip()
    return bool(re.fullmatch(r"[A-Za-z0-9_]{3,16}", value))


@app.route("/profile/change-login", methods=["POST"])
def profile_change_login():
    login, auth_error = _require_user_login()
    if auth_error:
        return auth_error
    if not _rate_limit("change_login", login, limit=5, per_seconds=3600):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    if not _is_pro_active(login):
        return _api_error("pro_required", 403, "PRO_REQUIRED")
    data = request.get_json(silent=True) or {}
    new_login = str(data.get("newLogin") or "").strip()
    if not _is_valid_login_name(new_login):
        return _api_error("invalid_login", 400, "INVALID_LOGIN")
    if new_login == login:
        return _api_error("same_login", 400, "SAME_LOGIN")
    sub = _get_user_subscription(login)
    now_ms = int(time.time() * 1000)
    changed_at = sub.get("nicknameChangedAt")
    try:
        changed_at = int(changed_at) if changed_at is not None else None
    except Exception:
        changed_at = None
    if changed_at is not None:
        cooldown_ms = NICKNAME_CHANGE_COOLDOWN_SECONDS * 1000
        left = changed_at + cooldown_ms - now_ms
        if left > 0:
            return _api_error("nickname_cooldown", 429, f"COOLDOWN_{left}")

    if not _ensure_firebase_ready():
        return _api_error("firebase_not_ready", 500, "FIREBASE_NOT_READY")
    try:
        current_uid = None
        # find uid by reverse lookup userAuthMap/{uid}=login
        user_auth_map = db.reference("userAuthMap").get() or {}
        for uid, mapped in (user_auth_map or {}).items():
            if str(mapped) == login:
                current_uid = str(uid)
                break
        if not current_uid:
            return _api_error("user_mapping_missing", 400, "USER_MAPPING_MISSING")
        # enforce uniqueness
        existing_user = db.reference(f"users/{new_login}").get()
        if existing_user:
            return _api_error("login_taken", 409, "LOGIN_TAKEN")
        for _, mapped in (user_auth_map or {}).items():
            if str(mapped) == new_login:
                return _api_error("login_taken", 409, "LOGIN_TAKEN")

        old_profile = db.reference(f"users/{login}").get() or {}
        if not isinstance(old_profile, dict):
            old_profile = {}
        old_profile["login"] = new_login
        if not isinstance(old_profile.get("subscription"), dict):
            old_profile["subscription"] = {}
        old_profile["subscription"]["nicknameChangedAt"] = now_ms
        old_profile["subscription"]["updatedAt"] = now_ms

        updates = {
            f"users/{new_login}": old_profile,
            f"users/{login}": None,
            f"userAuthMap/{current_uid}": new_login
        }
        email = str(old_profile.get("email") or "").strip().lower()
        if email:
            updates[f"emailToLogin/{email.replace('.', ',')}"] = new_login

        # Migrate incoming friend links in other user profiles.
        users_raw = db.reference("users").get() or {}
        if isinstance(users_raw, dict):
            for other_login, other_profile in users_raw.items():
                if not isinstance(other_profile, dict):
                    continue
                friends = other_profile.get("friends")
                if not isinstance(friends, dict):
                    continue
                if login in friends:
                    updates[f"users/{other_login}/friends/{new_login}"] = friends.get(login)
                    updates[f"users/{other_login}/friends/{login}"] = None

        # Migrate contest registration keys.
        contest_regs = db.reference("contest_regs").get() or {}
        if isinstance(contest_regs, dict):
            for contest_id, regs in contest_regs.items():
                if not isinstance(regs, dict):
                    continue
                if login in regs:
                    updates[f"contest_regs/{contest_id}/{new_login}"] = regs.get(login)
                    updates[f"contest_regs/{contest_id}/{login}"] = None

        db.reference("/").update(updates)
        _append_activity(new_login, "nickname_change", {"oldLogin": login, "newLogin": new_login})
        return jsonify({"status": "ok", "oldLogin": login, "newLogin": new_login, "nextChangeAt": now_ms + NICKNAME_CHANGE_COOLDOWN_SECONDS * 1000})
    except Exception as e:
        return _server_error("change_login_failed", "CHANGE_LOGIN_FAILED", exc=e)


def _platega_headers():
    return {
        "X-MerchantId": PLATEGA_MERCHANT_ID,
        "X-Secret": PLATEGA_SECRET,
        "Content-Type": "application/json",
        "Accept": "application/json"
    }


def _platega_request(path, method="GET", payload=None, timeout=20):
    url = urllib.parse.urljoin(PLATEGA_API_BASE + "/", str(path or "").lstrip("/"))
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method.upper(), headers=_platega_headers())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "ignore")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore")
        raise RuntimeError(f"Platega HTTP {e.code}: {body[:1000]}") from e


def _payment_matches_expected(payment, data):
    """Compare the callback's amount and currency against what we recorded on create.

    A provider that omits these fields cannot be checked; anything it does send must
    agree with the transaction we created.
    """
    expected_amount = payment.get("amount")
    got_amount = data.get("amount")
    if got_amount is not None and expected_amount is not None:
        try:
            if abs(float(got_amount) - float(expected_amount)) > 0.01:
                return False
        except (TypeError, ValueError):
            return False
    expected_currency = str(payment.get("currency") or "").strip().upper()
    got_currency = str(data.get("currency") or "").strip().upper()
    if got_currency and expected_currency and got_currency != expected_currency:
        return False
    return True


def _claim_payment_confirmation(pay_ref):
    """Record this transaction as confirmed, atomically, exactly once.

    Returns True only for the callback that actually performed the transition, so a
    provider retry (or a replayed webhook) cannot stack another subscription period.
    """
    claimed = {"first": False}

    def _txn(current):
        current = dict(current) if isinstance(current, dict) else {}
        if current.get("confirmedAt"):
            return current
        current["confirmedAt"] = _now_ms()
        claimed["first"] = True
        return current

    pay_ref.transaction(_txn)
    return claimed["first"]


def _activate_paid_subscription(login, tier, transaction_id, amount=None):
    now = _now_ms()
    period_ms = SUBSCRIPTION_PERIOD_DAYS * 86_400_000
    ref = db.reference(f"users/{login}/subscription")
    current = ref.get() or {}
    if not isinstance(current, dict):
        current = {}
    normalized = _normalize_subscription(login, current, write_back=False)
    current_exp = _to_int(normalized.get("expiresAt"))
    base = current_exp if normalized.get("status") in {"active", "grace"} and current_exp > now else now
    expires_at = base + period_ms
    payload = {
        "tier": str(tier or "pro").lower(),
        "status": "active",
        "activatedAt": current.get("activatedAt") or now,
        "updatedAt": now,
        "expiresAt": expires_at,
        "graceUntil": None,
        "paymentWarning": None,
        "failedPaymentAt": None,
        "lastPaymentAt": now,
        "lastPaymentTransactionId": transaction_id,
        "lastPaymentAmount": amount,
        "source": "payment",
        "visuals": current.get("visuals") if isinstance(current.get("visuals"), dict) else {"seasonalEnabled": True},
        "features": _subscription_features_for_tier(tier)
    }
    payload["visuals"]["seasonalEnabled"] = True
    ref.update(payload)
    _append_activity(login, "subscription_payment", {
        "tier": tier,
        "transactionId": transaction_id,
        "expiresAt": expires_at
    })
    return _normalize_subscription(login, payload, write_back=False)


def _mark_paid_subscription_problem(login, tier, transaction_id, status):
    now = _now_ms()
    ref = db.reference(f"users/{login}/subscription")
    current = ref.get() or {}
    if not isinstance(current, dict):
        current = {}
    normalized = _normalize_subscription(login, current, write_back=False)
    if str(status).upper() == "CHARGEBACKED":
        update = {
            "tier": str(tier or normalized.get("tier") or "pro").lower(),
            "status": "disabled",
            "paymentWarning": "chargeback",
            "failedPaymentAt": now,
            "updatedAt": now,
            "features": {"earlyAccess": False}
        }
    elif normalized.get("status") in {"active", "grace"}:
        update = {
            "tier": str(tier or normalized.get("tier") or "pro").lower(),
            "status": "grace",
            "paymentWarning": "payment_failed",
            "failedPaymentAt": now,
            "graceUntil": max(_to_int(normalized.get("graceUntil")), now + SUBSCRIPTION_GRACE_DAYS * 86_400_000),
            "updatedAt": now,
            "features": _subscription_features_for_tier(tier or normalized.get("tier"))
        }
    else:
        update = {
            "tier": str(tier or normalized.get("tier") or "pro").lower(),
            "status": "disabled",
            "paymentWarning": "payment_failed",
            "failedPaymentAt": now,
            "updatedAt": now,
            "features": {"earlyAccess": False}
        }
    ref.update(update)
    return _normalize_subscription(login, {**current, **update}, write_back=False)


@app.route("/payments/platega/create", methods=["POST"])
def platega_create_payment():
    login, auth_error = _require_user_login()
    if auth_error:
        return auth_error
    if not _rate_limit("payments_create", login, limit=10, per_seconds=600):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    if not _ensure_firebase_ready():
        return _api_error("firebase_not_ready", 500, "FIREBASE_NOT_READY")
    if not PLATEGA_MERCHANT_ID or not PLATEGA_SECRET:
        return _api_error("payments_not_configured", 503, "PAYMENTS_NOT_CONFIGURED")

    data = request.get_json(silent=True) or {}
    tier = str(data.get("tier") or "").strip().lower()
    if tier not in {"pro", "pro_plus"}:
        return _api_error("invalid_tier", 400, "INVALID_TIER")
    public_price = _subscription_price_for_tier(tier)
    if public_price is None:
        return _api_error("invalid_tier", 400, "INVALID_TIER")
    amount = _platega_amount_for_price(public_price)

    label = "PRO+" if tier == "pro_plus" else "PRO"
    payload_obj = {
        "login": login,
        "tier": tier,
        "periodDays": SUBSCRIPTION_PERIOD_DAYS,
        "publicPrice": public_price,
        "providerAmount": amount,
        "amountMultiplier": PLATEGA_AMOUNT_MULTIPLIER,
        "createdAt": _now_ms()
    }
    body = {
        "paymentDetails": {
            "amount": amount,
            "currency": PLATEGA_CURRENCY
        },
        "description": f"CodeBug {label} на {SUBSCRIPTION_PERIOD_DAYS} дней для {login}",
        "return": PLATEGA_SUCCESS_URL,
        "failedUrl": PLATEGA_FAILED_URL,
        "payload": json.dumps(payload_obj, ensure_ascii=False)
    }
    if PLATEGA_PAYMENT_METHOD:
        try:
            body["paymentMethod"] = int(PLATEGA_PAYMENT_METHOD)
        except ValueError:
            body["paymentMethod"] = PLATEGA_PAYMENT_METHOD

    try:
        result = _platega_request(PLATEGA_CREATE_PATH, method="POST", payload=body)
        transaction_id = str(result.get("transactionId") or result.get("id") or "").strip()
        payment_url = str(result.get("redirect") or result.get("url") or result.get("payformSuccessUrl") or "").strip()
        if not transaction_id or not payment_url:
            print("[payments][platega] unexpected create response shape")
            return _api_error("payment_provider_bad_response", 502, "PAYMENT_PROVIDER_BAD_RESPONSE")

        record = {
            "provider": "platega",
            "login": login,
            "tier": tier,
            "label": label,
            "publicPrice": public_price,
            "amountMultiplier": PLATEGA_AMOUNT_MULTIPLIER,
            "amount": amount,
            "currency": PLATEGA_CURRENCY,
            "status": str(result.get("status") or "PENDING").upper(),
            "transactionId": transaction_id,
            "paymentUrl": payment_url,
            "expiresIn": result.get("expiresIn"),
            "createdAt": _now_ms(),
            "updatedAt": _now_ms(),
            "request": body,
            "providerResponse": result
        }
        db.reference(f"subscriptions/payments/{transaction_id}").set(record)
        db.reference(f"subscriptions/requests/{transaction_id}").set({
            "login": login,
            "tier": tier,
            "label": label,
            "status": "awaiting_payment",
            "provider": "platega",
            "transactionId": transaction_id,
            "publicPrice": public_price,
            "amountMultiplier": PLATEGA_AMOUNT_MULTIPLIER,
            "amount": amount,
            "currency": PLATEGA_CURRENCY,
            "paymentUrl": payment_url,
            "createdAt": record["createdAt"],
            "updatedAt": record["updatedAt"]
        })
        return jsonify({
            "ok": True,
            "transactionId": transaction_id,
            "status": record["status"],
            "paymentUrl": payment_url,
            "redirect": payment_url
        })
    except Exception as e:
        return _server_error("payment_create_failed", "PAYMENT_CREATE_FAILED", exc=e, status=502)


@app.route("/payments/platega/callback", methods=["POST"])
def platega_callback():
    merchant_id = request.headers.get("X-MerchantId", "")
    secret = request.headers.get("X-Secret", "")
    if (
        not PLATEGA_MERCHANT_ID
        or not PLATEGA_SECRET
        or not hmac.compare_digest(merchant_id, PLATEGA_MERCHANT_ID)
        or not hmac.compare_digest(secret, PLATEGA_SECRET)
    ):
        print("[payments][platega] callback auth failed")
        return _api_error("forbidden", 403, "FORBIDDEN")
    if not _rate_limit("payments_callback", _request_ip(), limit=240, per_seconds=60):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    if not _ensure_firebase_ready():
        return _api_error("firebase_not_ready", 500, "FIREBASE_NOT_READY")

    data = request.get_json(silent=True) or {}
    transaction_id = str(data.get("id") or data.get("transactionId") or "").strip()
    status = str(data.get("status") or "").strip().upper()
    if not transaction_id or not status:
        return _api_error("invalid_payload", 400, "INVALID_PAYLOAD")
    # The id is interpolated into a Firebase path below.
    if not _is_valid_firebase_path_part(transaction_id):
        return _api_error("invalid_transaction_id", 400, "INVALID_TRANSACTION_ID")

    try:
        pay_ref = db.reference(f"subscriptions/payments/{transaction_id}")
        payment = pay_ref.get() or {}
        if not isinstance(payment, dict) or not payment:
            print("[payments][platega] callback for unknown transaction:", transaction_id)
            return _api_error("payment_not_found", 404, "PAYMENT_NOT_FOUND")
        login = str(payment.get("login") or "").strip()
        tier = str(payment.get("tier") or "pro").strip().lower()
        prior_status = str(payment.get("status") or "").strip().upper()

        if status == "CONFIRMED":
            # Never re-activate a payment the provider already reversed.
            if prior_status in {"CANCELED", "CHARGEBACKED"}:
                print(
                    "[payments][platega] refused CONFIRMED after",
                    prior_status, transaction_id,
                )
                return _api_error("payment_already_reversed", 409, "PAYMENT_ALREADY_REVERSED")
            # The amount and currency must match what we recorded when creating it.
            if not _payment_matches_expected(payment, data):
                print(
                    "[payments][platega] amount/currency mismatch for", transaction_id,
                    "expected", payment.get("amount"), payment.get("currency"),
                )
                return _api_error("payment_amount_mismatch", 400, "PAYMENT_AMOUNT_MISMATCH")

        amount = data.get("amount", payment.get("amount"))
        now = _now_ms()

        subscription = None
        if status == "CONFIRMED":
            # Claim first: only the callback that wins the transition may grant a
            # period, so provider retries and replays are no-ops.
            first_confirmation = _claim_payment_confirmation(pay_ref)
            pay_ref.update({"status": status, "callback": data, "updatedAt": now})
            if first_confirmation:
                subscription = _activate_paid_subscription(login, tier, transaction_id, amount)
                print("[payments][platega] subscription activated", login, tier, transaction_id)
            else:
                subscription = _get_user_subscription(login)
                print("[payments][platega] duplicate CONFIRMED ignored", transaction_id)
        else:
            pay_ref.update({"status": status, "callback": data, "updatedAt": now})
            if status in {"CANCELED", "CHARGEBACKED"}:
                subscription = _mark_paid_subscription_problem(login, tier, transaction_id, status)
                print("[payments][platega] subscription payment problem", login, tier, status, transaction_id)
            else:
                subscription = _get_user_subscription(login)

        db.reference(f"subscriptions/requests/{transaction_id}").update({
            "status": "approved" if status == "CONFIRMED" else status.lower(),
            "callbackStatus": status,
            "updatedAt": now,
            "resolvedAt": now if status in {"CONFIRMED", "CANCELED", "CHARGEBACKED"} else None
        })
        return jsonify({"ok": True, "status": status, "subscription": subscription})
    except Exception as e:
        return _server_error("payment_callback_failed", "PAYMENT_CALLBACK_FAILED", exc=e)


@app.route("/payments/subscription-status", methods=["GET"])
def payment_subscription_status():
    login, auth_error = _require_user_login()
    if auth_error:
        return auth_error
    return jsonify({"ok": True, "login": login, "subscription": _get_user_subscription(login)})


@app.route("/users/<login>/profile-lite", methods=["GET"])
def user_profile_lite(login):
    # Was <path:login>, which allowed "/" and let an unauthenticated caller steer
    # db.reference("publicProfiles/{login}") and db.reference("users/{login}") into
    # arbitrary subtrees.
    login = str(login or "").strip()
    if not _is_valid_login_name(login):
        return _api_error("invalid_login", 400, "INVALID_LOGIN")
    if not _ensure_firebase_ready():
        return _api_error("firebase_not_ready", 500, "FIREBASE_NOT_READY")
    cache_key = ("profile-lite", login)
    cached = _cache_get(cache_key)
    if cached is not None:
        response = jsonify(cached)
        response.headers["Cache-Control"] = "public, max-age=30"
        response.headers["X-CodeBug-Cache"] = "hit"
        return response
    try:
        public_profile = db.reference(f"publicProfiles/{login}").get() or {}
        if isinstance(public_profile, dict) and public_profile:
            stats = public_profile.get("stats") if isinstance(public_profile.get("stats"), dict) else {}
            profile_style = public_profile.get("profileStyle") if isinstance(public_profile.get("profileStyle"), dict) else {}
            raw_sub = db.reference(f"users/{login}/subscription").get() or {}
            if not isinstance(raw_sub, dict):
                raw_sub = public_profile.get("subscription") if isinstance(public_profile.get("subscription"), dict) else {}
            payload = {
                "login": public_profile.get("login") or login,
                "avatarUrl": public_profile.get("avatarUrl") or "",
                "coverUrl": public_profile.get("coverUrl") or "",
                "profileStyle": {
                    "coverId": profile_style.get("coverId"),
                    "coverUrl": public_profile.get("coverUrl") or profile_style.get("coverUrl") or ""
                },
                "subscription": _normalize_subscription(login, raw_sub, write_back=False),
                "stats": {
                    "cnt": stats.get("cnt", stats.get("solved", 0)),
                    "exp": stats.get("exp", 0),
                    "rating": stats.get("rating", 0)
                }
            }
            _cache_set(cache_key, payload, PROFILE_LITE_CACHE_TTL)
            response = jsonify(payload)
            response.headers["Cache-Control"] = "public, max-age=30"
            response.headers["X-CodeBug-Cache"] = "miss"
            return response

        user_ref = db.reference(f"users/{login}")
        profile_style = user_ref.child("profileStyle").get() or {}
        if not isinstance(profile_style, dict):
            profile_style = {}
        stats = user_ref.child("stats").get() or {}
        if not isinstance(stats, dict):
            stats = {}
        raw_sub = user_ref.child("subscription").get() or {}
        if not isinstance(raw_sub, dict):
            raw_sub = {}
        login_value = user_ref.child("login").get()
        if not login_value:
            return _api_error("not_found", 404, "NOT_FOUND")
        payload = {
            "login": login_value or login,
            "avatarUrl": user_ref.child("avatarUrl").get() or "",
            "coverUrl": user_ref.child("coverUrl").get() or "",
            "profileStyle": {
                "coverId": profile_style.get("coverId"),
                "coverUrl": user_ref.child("coverUrl").get() or ""
            },
            # write_back=False: this endpoint is unauthenticated, and a public GET
            # must never trigger a database write.
            "subscription": _normalize_subscription(login, raw_sub, write_back=False),
            "stats": {
                "cnt": stats.get("cnt", 0),
                "exp": stats.get("exp", 0),
                "rating": stats.get("rating", 0)
            }
        }
        _cache_set(cache_key, payload, PROFILE_LITE_CACHE_TTL)
        response = jsonify(payload)
        response.headers["Cache-Control"] = "public, max-age=30"
        response.headers["X-CodeBug-Cache"] = "miss"
        return response
    except Exception as e:
        return _server_error("profile_lite_failed", "PROFILE_LITE_FAILED", exc=e)


@app.route("/users/<login>/training-stats", methods=["GET"])
def user_training_stats(login):
    """Return the authenticated user's private progress for the training page."""
    login = str(login or "").strip()
    if not _is_valid_login_name(login):
        return _api_error("invalid_login", 400, "INVALID_LOGIN")
    requester, auth_error = _require_user_login()
    if auth_error:
        return auth_error
    if requester != login:
        return _api_error("forbidden", 403, "FORBIDDEN")
    if not _ensure_firebase_ready():
        return _api_error("firebase_not_ready", 503, "FIREBASE_NOT_READY")
    try:
        stats = db.reference(f"users/{login}/stats").get() or {}
        stats = stats if isinstance(stats, dict) else {}
        solved = _normalize_solved_map(stats.get("solved"))
        rows = submission_rows(sys.modules[__name__], "login", login)
        successes = [item for item in rows if str(item.get("verdict") or item.get("status") or "").upper() in {"OK", "AC", "PS"} or _to_int(item.get("score")) > 0]
        now = _now_ms()
        recent = lambda hours: len({str(item.get("task")) for item in successes if _to_int(item.get("date")) >= now - hours * 3600000})
        return jsonify({
            "login": login,
            "metrics": {"attempts": len(rows), "accuracy": round(100 * len(successes) / len(rows)) if rows else 0, "todaySolved": recent(24), "weekSolved": recent(168)},
            "stats": {
                "cnt": max(0, _to_int(stats.get("cnt") or len(solved))),
                "exp": max(0, _to_int(stats.get("exp"))),
                "rating": max(0, _to_int(stats.get("rating"))),
                "solved": solved,
            },
        })
    except Exception as exc:
        return _server_error("training_stats_failed", "TRAINING_STATS_FAILED", exc=exc)


@app.route("/profile/set-nick-color", methods=["POST"])
def profile_set_nick_color():
    login, auth_error = _require_user_login()
    if auth_error:
        return auth_error
    if not _rate_limit("set_nick_color", login, limit=60, per_seconds=3600):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    if not _is_pro_active(login):
        return _api_error("pro_required", 403, "PRO_REQUIRED")
    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not FIREBASE_READY:
        return _api_error("firebase_not_ready", 500, "FIREBASE_NOT_READY")
    data = request.get_json(silent=True) or {}
    color = str(data.get("color") or "").strip().lower()
    tier = _subscription_tier_label(login)
    allowed = set(PRO_NICK_COLORS)
    if tier in {"pro_plus"}:
        allowed.update(PRO_PLUS_NICK_THEMES)
    if color not in allowed:
        return _api_error("invalid_color", 400, "INVALID_COLOR")
    try:
        ref = db.reference(f"users/{login}/subscription")
        current = ref.get() or {}
        if not isinstance(current, dict):
            current = {}
        visuals = current.get("visuals") if isinstance(current.get("visuals"), dict) else {}
        visuals["nickColor"] = color
        updated_at = int(time.time() * 1000)
        db.reference("/").update({
            f"users/{login}/subscription/visuals": visuals,
            f"users/{login}/subscription/updatedAt": updated_at,
            f"publicProfiles/{login}/subscription/visuals": visuals,
            f"publicProfiles/{login}/subscription/updatedAt": updated_at,
            f"ratingLeaderboard/{login}/subscription/visuals": visuals,
            f"ratingLeaderboard/{login}/subscription/updatedAt": updated_at,
        })
        _cache_delete(("profile-lite", login))
        return jsonify({"ok": True, "color": color})
    except Exception as e:
        return _server_error("set_nick_color_failed", "SET_NICK_COLOR_FAILED", exc=e)


@app.route("/profile/set-cover", methods=["POST"])
def profile_set_cover():
    login, auth_error = _require_user_login()
    if auth_error:
        return auth_error
    if not _rate_limit("profile_set_cover", login, limit=30, per_seconds=3600):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not FIREBASE_READY:
        return _api_error("firebase_not_ready", 500, "FIREBASE_NOT_READY")

    data = request.get_json(silent=True) or {}
    cover_id = str(data.get("coverId") or "").strip().lower()
    cover_url = str(data.get("coverUrl") or "").strip()
    clear_custom = bool(data.get("clearCustom"))

    if not cover_id and not cover_url and not clear_custom:
        return _api_error("invalid_payload", 400, "INVALID_PAYLOAD")
    if cover_id and cover_id not in PROFILE_COVER_PRESETS:
        return _api_error("invalid_cover_id", 400, "INVALID_COVER_ID")
    if cover_id in PROFILE_COVER_PRO_PLUS and not _is_pro_plus_active(login):
        return _api_error("pro_plus_required", 403, "PRO_PLUS_REQUIRED")

    if cover_url:
        if not _is_pro_active(login):
            return _api_error("pro_required", 403, "PRO_REQUIRED")
        if not _is_allowed_cover_url(cover_url):
            return _api_error("invalid_cover_url", 400, "INVALID_COVER_URL")

    try:
        ref = db.reference(f"users/{login}/profileStyle")
        current = ref.get() or {}
        if not isinstance(current, dict):
            current = {}

        next_style = dict(current)
        current_id = str(next_style.get("coverId") or "")
        next_style["coverId"] = cover_id or (current_id if current_id in PROFILE_COVER_PRESETS else _random_free_cover())
        next_style.pop("customCover", None)
        next_style["updatedAt"] = int(time.time() * 1000)

        ref.set(next_style)
        updates = {
            f"users/{login}/profileStyle": next_style,
            f"publicProfiles/{login}/profileStyle/coverId": next_style.get("coverId"),
            f"publicProfiles/{login}/updatedAt": next_style["updatedAt"],
            f"ratingLeaderboard/{login}/profileStyle/coverId": next_style.get("coverId"),
            f"ratingLeaderboard/{login}/updatedAt": next_style["updatedAt"]
        }
        if clear_custom:
            updates[f"users/{login}/coverUrl"] = ""
            updates[f"publicProfiles/{login}/coverUrl"] = ""
            updates[f"ratingLeaderboard/{login}/profileStyle/coverUrl"] = ""
        if cover_url:
            updates[f"users/{login}/coverUrl"] = cover_url
            updates[f"publicProfiles/{login}/coverUrl"] = cover_url
            updates[f"ratingLeaderboard/{login}/profileStyle/coverUrl"] = cover_url
        db.reference("/").update(updates)
        _cache_delete(("profile-lite", login))
        return jsonify({
            "ok": True,
            "coverId": next_style.get("coverId"),
            "coverUrl": cover_url if cover_url else "",
            "hasCustomCover": bool(cover_url)
        })
    except Exception as e:
        return _server_error("set_cover_failed", "SET_COVER_FAILED", exc=e)


@app.route("/admin/rebuild-user-stats", methods=["POST"])
def admin_rebuild_user_stats():
    if not _is_admin_request():
        return _api_error("forbidden", 403, "FORBIDDEN")
    if not _rate_limit("admin_rebuild_user_stats", "admin", limit=6, per_seconds=300):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")

    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not FIREBASE_READY:
        return _api_error("firebase_not_ready", 500, "FIREBASE_NOT_READY")

    started_at = time.time()
    try:
        users_raw = db.reference("users").get() or {}
        submissions_raw = db.reference("submissions/global").get() or {}
        task_difficulties = _load_task_difficulties() or {}

        if isinstance(submissions_raw, dict):
            submissions_iter = submissions_raw.values()
            submissions_scanned = len(submissions_raw)
        elif isinstance(submissions_raw, list):
            submissions_iter = submissions_raw
            submissions_scanned = len(submissions_raw)
        else:
            submissions_iter = []
            submissions_scanned = 0

        solved_by_user = {}
        for sub in submissions_iter:
            if not isinstance(sub, dict):
                continue
            login = str(sub.get("login") or "").strip()
            if not login:
                continue
            task = str(sub.get("task") or "").strip()
            if not task or not task.isdigit():
                continue
            if not _is_solved_submission(sub):
                continue
            solved_by_user.setdefault(login, {})[task] = True

        users_map = users_raw if isinstance(users_raw, dict) else {}
        updates = {}
        updated = 0
        skipped_users = 0

        for login, udata in users_map.items():
            login = str(login or "").strip()
            if not _is_valid_firebase_path_part(login):
                skipped_users += 1
                continue
            stats = {}
            if isinstance(udata, dict):
                raw_stats = udata.get("stats")
                if isinstance(raw_stats, dict):
                    stats = dict(raw_stats)
            solved_map = solved_by_user.get(login, {})
            stats["solved"] = solved_map
            stats["cnt"] = len(solved_map)
            stats["contestExp"] = max(0, _to_int(stats.get("contestExp")))
            stats["exp"] = stats["contestExp"] + sum(
                _xp_for_difficulty(_task_difficulty_for_xp(task_id, task_difficulties))
                for task_id in solved_map
            )
            updates[f"users/{login}/stats"] = stats
            updated += 1

        failed_updates = 0
        if updates:
            items = list(updates.items())
            chunk_size = 120
            for start in range(0, len(items), chunk_size):
                chunk_items = items[start:start + chunk_size]
                chunk_payload = dict(chunk_items)
                try:
                    db.reference("/").update(chunk_payload)
                except Exception as chunk_err:
                    # Fallback: isolate bad record(s) instead of failing the whole rebuild.
                    for path, value in chunk_items:
                        try:
                            db.reference(path).set(value)
                        except Exception:
                            failed_updates += 1

        elapsed_ms = int((time.time() - started_at) * 1000)
        return jsonify({
            "status": "ok",
            "usersUpdated": updated,
            "usersWithSolved": len(solved_by_user),
            "submissionsScanned": submissions_scanned,
            "tasksLoaded": len(task_difficulties),
            "skippedUsers": skipped_users,
            "failedUpdates": failed_updates,
            "elapsedMs": elapsed_ms
        })
    except Exception as e:
        return _server_error("rebuild_user_stats_failed", "REBUILD_USER_STATS_FAILED", exc=e)


def _difficulty_rank(value):
    order = {
        "tutorial": 0,
        "easy": 1,
        "casual": 2,
        "normal": 3,
        "hard": 4,
        "insane": 5,
        "extreme": 6,
        "ultra": 7,
        "impossible": 8,
        "tourist": 9,
    }
    return order.get(str(value or "").strip().lower(), 3)


@app.route("/profile/extended-stats/<login>", methods=["GET"])
def profile_extended_stats(login):
    requester, auth_error = _require_user_login()
    if auth_error:
        return auth_error
    target = str(login or "").strip()
    if not _is_valid_login_name(target):
        return _api_error("invalid_login", 400, "INVALID_LOGIN")
    # This exposes another user's full activity feed, so it is owner-or-admin only.
    if target != requester and not _is_admin_request():
        return _api_error("forbidden", 403, "FORBIDDEN")
    if not _is_pro_plus_active(requester):
        return _api_error("pro_plus_required", 403, "PRO_PLUS_REQUIRED")
    if not _rate_limit("extended_stats", requester, limit=30, per_seconds=60):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not FIREBASE_READY:
        return _api_error("firebase_not_ready", 500, "FIREBASE_NOT_READY")
    try:
        submissions = db.reference("submissions/global").get() or {}
    except Exception as e:
        return _server_error("stats_load_failed", "STATS_LOAD_FAILED", exc=e)
    now_ms = int(time.time() * 1000)
    day_ms = 24 * 60 * 60 * 1000
    verdicts = {}
    by_day_30 = {}
    by_day_90 = {}
    ac_times = []
    for sub in (submissions or {}).values():
        if not isinstance(sub, dict):
            continue
        if str(sub.get("login") or "").strip() != target:
            continue
        ts = int(sub.get("date") or 0)
        verdict = str(sub.get("verdict") or sub.get("statusLabel") or "UNKNOWN").strip().upper()
        verdicts[verdict] = verdicts.get(verdict, 0) + 1
        d = ts // day_ms
        if now_ms - ts <= 30 * day_ms:
            by_day_30[str(d)] = by_day_30.get(str(d), 0) + 1
        if now_ms - ts <= 90 * day_ms:
            by_day_90[str(d)] = by_day_90.get(str(d), 0) + 1
        if _is_solved_submission(sub):
            try:
                ac_times.append(float(sub.get("timeMs") or 0))
            except Exception:
                pass
    avg_ac_time = round(sum(ac_times) / len(ac_times), 2) if ac_times else 0.0
    feed = db.reference(f"users/{target}/activityFeed").get() or {}
    feed_items = sorted(
        [v for v in feed.values() if isinstance(v, dict)],
        key=lambda x: int(x.get("ts") or 0),
        reverse=True
    )[:100]
    return jsonify({
        "ok": True,
        "target": target,
        "avgAcTimeMs": avg_ac_time,
        "verdictDistribution": verdicts,
        "dailySolved30": by_day_30,
        "dailySolved90": by_day_90,
        "activityFeed": feed_items,
    })


@app.route("/recommendations", methods=["GET"])
def recommendations():
    login, auth_error = _require_user_login()
    if auth_error:
        return auth_error
    # Scans all of submissions/global, so it must not be callable in a tight loop.
    if not _rate_limit("recommendations", login, limit=20, per_seconds=60):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not FIREBASE_READY:
        return _api_error("firebase_not_ready", 500, "FIREBASE_NOT_READY")
    if not _is_pro_plus_active(login):
        return _api_error("pro_plus_required", 403, "PRO_PLUS_REQUIRED")
    cache_key = ("recommendations", login)
    cached = _cache_get(cache_key)
    if cached is not None:
        response = jsonify(cached)
        response.headers["Cache-Control"] = "private, max-age=120"
        response.headers["X-CodeBug-Cache"] = "hit"
        return response
    if not sync_tasks_repo():
        return _api_error("tasks_sync_failed", 500, "TASKS_SYNC_FAILED")
    solved = _normalize_solved_map((db.reference(f"users/{login}/stats/solved").get() if FIREBASE_READY else {}) or {})
    all_tasks = list_tasks(viewer_login=login, viewer_is_admin=False)
    user_stats = db.reference(f"users/{login}/stats").get() if FIREBASE_READY else {}
    user_exp = int((user_stats or {}).get("exp") or 0)
    target_rank = _difficulty_rank(_rank_name_by_exp(user_exp))
    recent_ac_tags = {}
    submissions = db.reference("submissions/global").get() if FIREBASE_READY else {}
    ac_tasks = []
    for sub in (submissions or {}).values():
        if not isinstance(sub, dict):
            continue
        if str(sub.get("login") or "").strip() != login:
            continue
        if not _is_solved_submission(sub):
            continue
        ac_tasks.append(str(sub.get("task") or ""))
    ac_tasks = ac_tasks[-40:]
    for task_meta in all_tasks:
        if str(task_meta.get("id")) in ac_tasks:
            for tag in (task_meta.get("tags") or []):
                key = str(tag or "").strip().lower()
                if key:
                    recent_ac_tags[key] = recent_ac_tags.get(key, 0) + 1
    candidates = []
    for task_meta in all_tasks:
        task_id = str(task_meta.get("id") or "")
        if not task_id or task_id in solved:
            continue
        tags = [str(t or "").strip().lower() for t in (task_meta.get("tags") or []) if str(t or "").strip()]
        tag_score = sum(recent_ac_tags.get(t, 0) for t in tags)
        diff_score = 5 - abs(_difficulty_rank(task_meta.get("difficulty")) - target_rank)
        candidates.append((tag_score * 3 + diff_score, task_meta))
    candidates.sort(key=lambda x: (x[0], -int(x[1].get("id") or 0)), reverse=True)
    payload = {
        "ok": True,
        "items": [c[1] for c in candidates[:25]]
    }
    _cache_set(cache_key, payload, RECOMMENDATIONS_CACHE_TTL)
    response = jsonify(payload)
    response.headers["Cache-Control"] = "private, max-age=120"
    response.headers["X-CodeBug-Cache"] = "miss"
    return response


def _foi_contest_payload():
    return {
        "title": "FOI",
        "description": "Подробности и задачи появятся позже.",
        "authors": ["foxserg"],
        "tasks": [],
        "start": 1790416800000,
        "end": 1790532000000,
        "visibility": "public",
        "kind": "open",
        "ownerLogin": "foxserg",
        "allowedUsers": [],
        "participantsCount": 0,
        "rewards": [
            {"place": 1, "exp": 500, "subscription": {"tier": "pro_plus", "days": 30}},
            {"place": 2, "exp": 300, "subscription": {"tier": "pro", "days": 30}},
            {"place": 3, "exp": 150}
        ],
        "createdAt": _now_ms()
    }


@app.route("/admin/contests/reset-foi", methods=["POST"])
def admin_contests_reset_foi():
    if not _is_admin_request():
        return _api_error("forbidden", 403, "FORBIDDEN")
    # This wipes every contest and every registration; require the same explicit
    # confirmation token that /admin/purge-users uses.
    data = request.get_json(silent=True) or {}
    if str(data.get("confirm") or "") != "RESET_ALL_CONTESTS":
        return _api_error("confirmation_required", 400, "CONFIRMATION_REQUIRED")
    if not _rate_limit("admin_reset_foi", "admin", limit=3, per_seconds=300):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not FIREBASE_READY:
        return _api_error("firebase_not_ready", 500, "FIREBASE_NOT_READY")
    try:
        payload = _foi_contest_payload()
        db.reference("contests").set({"foi-2026": payload})
        db.reference("contest_regs").set({})
        return jsonify({"ok": True, "id": "foi-2026", "contest": payload})
    except Exception as e:
        return _server_error("contest_reset_failed", "CONTEST_RESET_FAILED", exc=e)


@app.route("/admin/covers/randomize", methods=["POST"])
def admin_covers_randomize():
    """Gives a random free cover to every user whose cover is missing, unknown
    or still the old default. Custom uploaded covers are left alone."""
    if not _is_admin_request():
        return _api_error("forbidden", 403, "FORBIDDEN")
    data = request.get_json(silent=True) or {}
    if str(data.get("confirm") or "") != "RANDOMIZE_COVERS":
        return _api_error("confirmation_required", 400, "CONFIRMATION_REQUIRED")
    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not FIREBASE_READY:
        return _api_error("firebase_not_ready", 500, "FIREBASE_NOT_READY")
    try:
        users = db.reference("users").get() or {}
        leaderboard = db.reference("ratingLeaderboard").get() or {}
        public = db.reference("publicProfiles").get() or {}
    except Exception as e:
        return _server_error("covers_randomize_failed", "COVERS_RANDOMIZE_FAILED", exc=e)
    updates, changed = {}, []
    now = int(time.time() * 1000)
    for login, user in users.items():
        if not isinstance(user, dict):
            continue
        style = user.get("profileStyle") if isinstance(user.get("profileStyle"), dict) else {}
        current = str(style.get("coverId") or "")
        if current in PROFILE_COVER_PRESETS and current != "grad_sunset":
            continue
        cover = _random_free_cover()
        updates[f"users/{login}/profileStyle/coverId"] = cover
        updates[f"users/{login}/profileStyle/updatedAt"] = now
        if login in public:
            updates[f"publicProfiles/{login}/profileStyle/coverId"] = cover
        if login in leaderboard:
            updates[f"ratingLeaderboard/{login}/profileStyle/coverId"] = cover
        changed.append(login)
    if updates:
        try:
            db.reference("/").update(updates)
        except Exception as e:
            return _server_error("covers_randomize_failed", "COVERS_RANDOMIZE_FAILED", exc=e)
    for login in changed:
        _cache_delete(("profile-lite", login))
    return jsonify({"ok": True, "changed": len(changed)})


@app.route("/admin/contests/delete", methods=["POST"])
def admin_contests_delete():
    if not _is_admin_request():
        return _api_error("forbidden", 403, "FORBIDDEN")
    data = request.get_json(silent=True) or {}
    contest_id = str(data.get("contestId") or "").strip()
    if not contest_id or any(ch in contest_id for ch in ".#$[]/"):
        return _api_error("contest_id_required", 400, "CONTEST_ID_REQUIRED")
    # Deleting is irreversible, so the caller repeats the id as confirmation.
    if str(data.get("confirm") or "") != contest_id:
        return _api_error("confirmation_required", 400, "CONFIRMATION_REQUIRED")
    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not FIREBASE_READY:
        return _api_error("firebase_not_ready", 500, "FIREBASE_NOT_READY")
    if not db.reference(f"contests/{contest_id}").get():
        return _api_error("contest_not_found", 404, "CONTEST_NOT_FOUND")
    try:
        db.reference(f"contests/{contest_id}").delete()
        db.reference(f"contest_regs/{contest_id}").delete()
    except Exception as e:
        return _server_error("contest_delete_failed", "CONTEST_DELETE_FAILED", exc=e)
    _cache_delete(("contests-read",))
    return jsonify({"ok": True, "id": contest_id})


def _contest_standings(contest_id, contest):
    registrations = db.reference(f"contest_regs/{contest_id}").get() or {}
    if not isinstance(registrations, dict):
        registrations = {}
    logins = []
    for key, value in registrations.items():
        login = str((value.get("login") if isinstance(value, dict) else "") or key).strip()
        if login and login not in logins:
            logins.append(login)

    tasks = [int(task) for task in (contest.get("tasks") or []) if str(task).isdigit()]
    start = _to_int(contest.get("start"))
    end = _to_int(contest.get("end"))
    attempts = {login: {task: {"wrong": 0, "ok": None} for task in tasks} for login in logins}
    submissions = db.reference("submissions/global").get() or {}
    submissions = submissions.values() if isinstance(submissions, dict) else submissions if isinstance(submissions, list) else []
    pending_verdicts = {"", "QUEUE", "QUEUED", "TESTING", "RUNNING", "PENDING"}

    for submission in submissions:
        if not isinstance(submission, dict) or str(submission.get("contestId") or "") != str(contest_id):
            continue
        login = str(submission.get("login") or "").strip()
        task = _to_int(submission.get("task"), -1)
        submitted_at = _to_int(submission.get("date"))
        if login not in attempts or task not in attempts[login] or submitted_at < start or submitted_at > end:
            continue
        entry = attempts[login][task]
        if entry["ok"] is not None:
            continue
        verdict = str(submission.get("verdict") or submission.get("status") or "").strip().upper()
        if verdict == "OK":
            entry["ok"] = max(0, (submitted_at - start) // 60_000)
        elif verdict not in pending_verdicts:
            entry["wrong"] += 1

    standings = []
    for login in logins:
        solved = 0
        penalty = 0
        for entry in attempts[login].values():
            if entry["ok"] is None:
                continue
            solved += 1
            penalty += entry["ok"] + entry["wrong"] * 20
        standings.append({"login": login, "solved": solved, "penalty": penalty})
    standings.sort(key=lambda row: (-row["solved"], row["penalty"], row["login"].lower()))
    for index, row in enumerate(standings, start=1):
        row["place"] = index
    return standings


@app.route("/admin/contests/finalize", methods=["POST"])
def admin_contests_finalize():
    if not _is_admin_request():
        return _api_error("forbidden", 403, "FORBIDDEN")
    if not _rate_limit("admin_finalize", "admin", limit=20, per_seconds=300):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not FIREBASE_READY:
        return _api_error("firebase_not_ready", 500, "FIREBASE_NOT_READY")
    data = request.get_json(silent=True) or {}
    contest_id = str(data.get("contestId") or "").strip()
    if not contest_id:
        return _api_error("contest_id_required", 400, "CONTEST_ID_REQUIRED")
    try:
        contest_ref = db.reference(f"contests/{contest_id}")
        contest = contest_ref.get() or {}
        if not isinstance(contest, dict) or not contest:
            return _api_error("contest_not_found", 404, "CONTEST_NOT_FOUND")
        if _to_int(contest.get("end")) > _now_ms():
            return _api_error("contest_not_finished", 409, "CONTEST_NOT_FINISHED")
        if not contest.get("tasks"):
            return _api_error("contest_has_no_tasks", 409, "CONTEST_HAS_NO_TASKS")

        standings = _contest_standings(contest_id, contest)
        rewards = contest.get("rewards") if isinstance(contest.get("rewards"), list) else []
        rewards_by_place = {max(0, _to_int(item.get("place"))): item for item in rewards if isinstance(item, dict)}
        awarded = []
        for row in standings:
            if row["solved"] <= 0:
                continue
            reward = rewards_by_place.get(row["place"], {})
            if row["place"] != 1 and not reward:
                continue
            _apply_contest_reward(row["login"], contest_id, row["place"], reward)
            awarded.append({"login": row["login"], "place": row["place"], "reward": reward})

        finalized_at = _now_ms()
        contest_ref.update({
            "results": standings,
            "finalizedAt": contest.get("finalizedAt") or finalized_at,
            "updatedAt": finalized_at
        })
        return jsonify({"ok": True, "contestId": contest_id, "standings": standings, "awarded": awarded})
    except Exception as e:
        return _server_error("contest_finalize_failed", "CONTEST_FINALIZE_FAILED", exc=e)


def _is_allowed_contest_logo(logo):
    # Keep old inline logos readable while new uploads use our Cloudinary cloud.
    if len(logo) <= 500_000 and re.match(r"^data:image/(png|jpe?g|webp|gif);base64,", logo, re.I):
        return True
    if len(logo) > 2048 or any(character.isspace() for character in logo):
        return False
    try:
        parsed = urllib.parse.urlsplit(logo)
        prefix = f"/{PUBLIC_CLOUDINARY_CLOUD_NAME}/image/upload/"
        return (parsed.scheme == "https" and parsed.netloc == "res.cloudinary.com"
                and parsed.path.startswith(prefix) and len(parsed.path) > len(prefix)
                and not parsed.fragment)
    except ValueError:
        return False


@app.route("/contests/create", methods=["POST"])
def contests_create():
    login, auth_error = _require_user_login()
    if auth_error:
        return auth_error
    if not _rate_limit("contests_create", login, limit=10, per_seconds=600):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    is_admin = _is_admin_request()
    if not is_admin and not _is_pro_plus_active(login):
        return _api_error("pro_plus_required", 403, "PRO_PLUS_REQUIRED")
    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not FIREBASE_READY:
        return _api_error("firebase_not_ready", 500, "FIREBASE_NOT_READY")
    data = request.get_json(silent=True) or {}
    title = str(data.get("title") or "").strip()
    tasks = data.get("tasks") or []
    if not title or not isinstance(tasks, list):
        return _api_error("invalid_payload", 400, "INVALID_PAYLOAD")
    if not tasks and not is_admin:
        return _api_error("tasks_required", 400, "TASKS_REQUIRED")
    description = str(data.get("description") or "").strip()[:1000]
    logo = str(data.get("logo") or "").strip()
    if logo and not _is_allowed_contest_logo(logo):
        return _api_error("invalid_logo", 400, "INVALID_LOGO")
    start = int(data.get("start") or 0)
    end = int(data.get("end") or 0)
    try:
        start_year = time.gmtime(start / 1000).tm_year
        end_year = time.gmtime(end / 1000).tm_year
    except Exception:
        start_year = 0
        end_year = 0
    if end <= start or not (2020 <= start_year <= 2100) or not (2020 <= end_year <= 2100):
        return _api_error("invalid_time_range", 400, "INVALID_TIME_RANGE")
    visibility = str(data.get("visibility") or "private").strip().lower()
    if visibility not in {"private", "public"}:
        visibility = "private"
    if visibility == "public" and not is_admin:
        return _api_error("admin_required", 403, "ADMIN_REQUIRED")
    allowed = data.get("allowedUsers") or []
    if not isinstance(allowed, list):
        allowed = []
    allowed = [str(x).strip() for x in allowed if str(x).strip()]
    if login not in allowed:
        allowed.append(login)
    payload = {
        "title": title,
        "description": description,
        "logo": logo,
        "authors": [login],
        "tasks": [int(x) for x in tasks if str(x).isdigit()],
        "start": start,
        "end": end,
        "visibility": visibility,
        "ownerLogin": login,
        "allowedUsers": allowed,
        "createdAt": int(time.time() * 1000),
    }
    ref = db.reference("contests").push()
    ref.set(payload)
    _cache_delete(("contests-read",))
    _append_activity(login, "contest_create", {"contestId": ref.key, "title": title, "visibility": visibility})
    return jsonify({"ok": True, "id": ref.key})


@app.route("/contest/register", methods=["POST"])
def contest_register():
    login, auth_error = _require_user_login()
    if auth_error:
        return auth_error
    if not _rate_limit("contest_register", login, limit=30, per_seconds=60):
        return _api_error("rate_limit_exceeded", 429, "RATE_LIMIT_EXCEEDED")
    global FIREBASE_READY
    if not FIREBASE_READY:
        FIREBASE_READY = init_firebase()
    if not FIREBASE_READY:
        return _api_error("firebase_not_ready", 500, "FIREBASE_NOT_READY")
    data = request.get_json(silent=True) or {}
    contest_id = str(data.get("contestId") or "").strip()
    if not contest_id:
        return _api_error("contest_id_required", 400, "CONTEST_ID_REQUIRED")
    contest = db.reference(f"contests/{contest_id}").get() or {}
    if not isinstance(contest, dict) or not contest:
        return _api_error("contest_not_found", 404, "CONTEST_NOT_FOUND")
    if str(contest.get("visibility") or "public").lower() == "private":
        allowed = contest.get("allowedUsers") or []
        if login not in [str(x).strip() for x in allowed]:
            return _api_error("forbidden", 403, "FORBIDDEN")
    registration_ref = db.reference(f"contest_regs/{contest_id}/{login}")
    was_registered = bool(registration_ref.get())
    registration_ref.set({
        "login": login,
        "registeredAt": int(time.time() * 1000)
    })
    if not was_registered:
        try:
            db.reference(f"contests/{contest_id}/participantsCount").transaction(lambda value: max(0, _to_int(value)) + 1)
        except Exception as e:
            print("contest participants count update failed:", e)
    _append_activity(login, "contest_register", {"contestId": contest_id})
    return jsonify({"ok": True})


def _telegram_queue_snapshot():
    with SUBMIT_QUEUE_LOCK:
        free_count = len(SUBMIT_QUEUE)
        pro_count = len(SUBMIT_QUEUE_PRO)
        worker_started = bool(SUBMIT_WORKER_STARTED)
        active = int(ACTIVE_SUBMISSIONS)
        active_started = ACTIVE_SUBMISSION_STARTED_AT
        average_wait = sum(QUEUE_WAIT_SAMPLES) / len(QUEUE_WAIT_SAMPLES) if QUEUE_WAIT_SAMPLES else 0
    return {
        "free": free_count,
        "pro": pro_count,
        "total": free_count + pro_count,
        "workerStarted": worker_started,
        "limit": MAX_SUBMIT_QUEUE_SIZE,
        "active": active,
        "averageWaitSeconds": average_wait,
        "oldestActiveSeconds": max(0, time.time() - active_started) if active_started else 0,
    }


def _telegram_tasks_snapshot():
    approved = 0
    pending = 0
    pending_items = []
    if os.path.isdir(TASKS_REPO_DIR):
        for name in os.listdir(debug_root(TASKS_REPO_DIR)):
            if not name.isdigit():
                continue
            problem = read_problem_config(name)
            if not problem:
                continue
            if task_verification_status(problem) == "approved":
                approved += 1
            else:
                pending += 1
                pending_items.append({
                    "id": int(name),
                    "title": str(problem.get("title") or f"Задача {name}")[:100],
                })
    pending_items.sort(key=lambda item: item["id"])
    return {
        "approved": approved,
        "pending": pending,
        "total": approved + pending,
        "pendingItems": pending_items,
    }


def _telegram_firebase_ok():
    if not _ensure_firebase_ready():
        return False
    try:
        # Firebase Admin returns a Query only after choosing an ordering;
        # limit_to_first() is not available directly on Reference.
        db.reference("admins").order_by_key().limit_to_first(1).get()
        return True
    except Exception:
        return False


def _telegram_recent_collection(path, timestamp_field, hours):
    if not _ensure_firebase_ready():
        return {}
    cutoff = _now_ms() - int(hours * 3600 * 1000)
    try:
        value = (
            db.reference(path)
            .order_by_child(timestamp_field)
            .start_at(cutoff)
            .get()
            or {}
        )
        return value if isinstance(value, dict) else {}
    except Exception as exc:
        _record_runtime_event("firebase", "MONITOR_QUERY_FAILED", type(exc).__name__)
        return {}


def _telegram_snapshot(section, hours=24):
    section = str(section or "status")
    uptime = max(0, time.time() - PROCESS_STARTED_AT)
    if section == "queue":
        return _telegram_queue_snapshot()
    if section == "tasks":
        return _telegram_tasks_snapshot()
    if section == "errors":
        with RUNTIME_EVENTS_LOCK:
            return {"errors": list(RUNTIME_EVENTS)}
    if section == "submissions":
        hours = min(168, max(1, int(hours or 24)))
        records = _telegram_recent_collection("submissions/global", "date", hours)
        verdicts = {}
        timings = []
        for record in records.values():
            if not isinstance(record, dict):
                continue
            verdict = str(record.get("verdict") or record.get("status") or "UNKNOWN").upper()
            verdicts[verdict] = verdicts.get(verdict, 0) + 1
            try:
                timing = float(record.get("timeMs"))
                if timing >= 0:
                    timings.append(timing)
            except (TypeError, ValueError):
                pass
        return {
            "hours": hours,
            "total": sum(verdicts.values()),
            "verdicts": verdicts,
            "averageTimeMs": sum(timings) / len(timings) if timings else 0,
        }
    if section == "users":
        try:
            users = db.reference("users").get() if _ensure_firebase_ready() else {}
        except Exception:
            users = {}
        users = users if isinstance(users, dict) else {}
        cutoff = _now_ms() - 86400000
        new_count = 0
        for value in users.values():
            if not isinstance(value, dict):
                continue
            created = value.get("createdAt") or value.get("registeredAt") or 0
            try:
                new_count += int(float(created)) >= cutoff
            except (TypeError, ValueError):
                pass
        return {"total": len(users), "new24h": new_count}
    if section == "payments":
        records = _telegram_recent_collection("subscriptions/payments", "updatedAt", 24)
        statuses = {}
        problem_statuses = {"FAILED", "CANCELED", "CHARGEBACKED", "ERROR"}
        for record in records.values():
            if not isinstance(record, dict):
                continue
            status = str(record.get("status") or "UNKNOWN").upper()
            statuses[status] = statuses.get(status, 0) + 1
        return {
            "total": sum(statuses.values()),
            "statuses": statuses,
            "problems": sum(count for status, count in statuses.items() if status in problem_statuses),
        }
    if section == "deploy":
        def _git_value(*args):
            try:
                return subprocess.run(
                    ["git", *args], capture_output=True, text=True, timeout=3, check=True
                ).stdout.strip()
            except Exception:
                return "unknown"
        return {
            "commit": os.getenv("RENDER_GIT_COMMIT", "").strip()[:12] or _git_value("rev-parse", "--short", "HEAD"),
            "branch": os.getenv("RENDER_GIT_BRANCH", "").strip() or _git_value("branch", "--show-current"),
            "uptimeSeconds": uptime,
        }

    queue = _telegram_queue_snapshot()
    tasks = _telegram_tasks_snapshot()
    try:
        disk = shutil.disk_usage(RUNTIME_WORK_DIR if os.path.isdir(RUNTIME_WORK_DIR) else ".")
        disk_free_percent = (disk.free / disk.total * 100) if disk.total else 0
    except Exception:
        disk_free_percent = 0
    backup_heartbeat = os.getenv("BACKUP_HEARTBEAT_FILE", "").strip()
    backup_max_age = max(3600, int(os.getenv("BACKUP_MAX_AGE_SECONDS", "93600")))
    backup_age = None
    if backup_heartbeat:
        try:
            backup_age = max(0, time.time() - os.path.getmtime(backup_heartbeat))
        except OSError:
            backup_age = backup_max_age + 1
    return {
        "backend": True,
        "firebase": _telegram_firebase_ok(),
        "judgeWorker": bool(queue["workerStarted"] or queue["total"] == 0),
        "queue": queue,
        "tasks": tasks,
        "diskFreePercent": disk_free_percent,
        "uptimeSeconds": uptime,
        "backup": {
            "configured": bool(backup_heartbeat),
            "fresh": backup_age is not None and backup_age <= backup_max_age,
            "ageSeconds": backup_age,
        },
    }


def _telegram_task(task_id):
    problem = read_problem_config(task_id)
    if not problem:
        return None
    return {
        "id": int(task_id),
        "title": str(problem.get("title") or f"Задача {task_id}")[:120],
        "language": normalize_language(problem.get("language")),
        "difficulty": str(problem.get("difficulty") or "—")[:40],
        "verificationStatus": task_verification_status(problem),
    }


def _telegram_moderate_task(task_id, status, telegram_user_id):
    if status not in {"approved", "pending"}:
        raise ValueError("invalid_status")
    if not sync_tasks_repo():
        raise RuntimeError("tasks_sync_failed")
    problem_path = _problem_path(task_id)
    problem = _read_json(problem_path)
    if not isinstance(problem, dict) or not problem:
        raise LookupError("task_not_found")
    problem["verificationStatus"] = status
    _write_text(problem_path, json.dumps(problem, ensure_ascii=False, indent=2) + "\n")
    _commit_task_change(task_id, f"Set task {task_id} verification to {status} via Telegram")
    _record_runtime_event("telegram", "TASK_MODERATED", f"task={task_id} status={status}", severity="info")
    if _ensure_firebase_ready():
        try:
            db.reference("adminAudit/telegram").push().set({
                "action": "task_verification",
                "taskId": int(task_id),
                "status": status,
                "telegramUserId": int(telegram_user_id),
                "createdAt": _now_ms(),
            })
        except Exception as exc:
            _record_runtime_event("firebase", "AUDIT_WRITE_FAILED", type(exc).__name__)
    return {"id": int(task_id), "verificationStatus": status}


TELEGRAM_BOT_CONFIG = TelegramBotConfig.from_env()
TELEGRAM_ADMIN_BOT = (
    TelegramAdminBot(
        TELEGRAM_BOT_CONFIG,
        _telegram_snapshot,
        _telegram_task,
        _telegram_moderate_task,
    )
    if TELEGRAM_BOT_CONFIG.enabled
    else None
)
TELEGRAM_MONITOR = TelegramMonitor(TELEGRAM_ADMIN_BOT, _telegram_snapshot) if TELEGRAM_ADMIN_BOT else None
TELEGRAM_MONITOR_ENABLED = os.getenv("TELEGRAM_MONITOR_ENABLED", "0") == "1"
TELEGRAM_WEBHOOK_SETUP_LOCK = threading.Lock()
TELEGRAM_WEBHOOK_SETUP_RUNNING = False
TELEGRAM_WEBHOOK_CONFIGURED = False
TELEGRAM_WEBHOOK_LAST_ATTEMPT = 0.0


def _configure_telegram_webhook_background():
    global TELEGRAM_WEBHOOK_SETUP_RUNNING, TELEGRAM_WEBHOOK_CONFIGURED
    try:
        configure_telegram_webhook(TELEGRAM_BOT_CONFIG, PUBLIC_API_BASE)
        TELEGRAM_WEBHOOK_CONFIGURED = True
        _record_runtime_event("telegram", "WEBHOOK_CONFIGURED", "automatic setup complete", severity="info")
    except Exception as exc:
        _record_runtime_event("telegram", "WEBHOOK_SETUP_FAILED", type(exc).__name__)
    finally:
        with TELEGRAM_WEBHOOK_SETUP_LOCK:
            TELEGRAM_WEBHOOK_SETUP_RUNNING = False


def _schedule_telegram_webhook_setup():
    global TELEGRAM_WEBHOOK_SETUP_RUNNING, TELEGRAM_WEBHOOK_LAST_ATTEMPT
    if TELEGRAM_ADMIN_BOT is None or TELEGRAM_WEBHOOK_CONFIGURED:
        return
    now = time.monotonic()
    with TELEGRAM_WEBHOOK_SETUP_LOCK:
        if TELEGRAM_WEBHOOK_SETUP_RUNNING or now - TELEGRAM_WEBHOOK_LAST_ATTEMPT < 60:
            return
        TELEGRAM_WEBHOOK_SETUP_RUNNING = True
        TELEGRAM_WEBHOOK_LAST_ATTEMPT = now
    threading.Thread(
        target=_configure_telegram_webhook_background,
        daemon=True,
        name="telegram-webhook-setup",
    ).start()


@app.before_request
def _start_telegram_services_once():
    _schedule_telegram_webhook_setup()
    if TELEGRAM_MONITOR_ENABLED and TELEGRAM_MONITOR is not None:
        TELEGRAM_MONITOR.start()


@app.route("/telegram/webhook", methods=["POST"])
def telegram_webhook():
    if TELEGRAM_ADMIN_BOT is None:
        return _api_error("not_found", 404, "NOT_FOUND")
    supplied_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not supplied_secret or not hmac.compare_digest(supplied_secret, TELEGRAM_BOT_CONFIG.webhook_secret):
        return _api_error("forbidden", 403, "FORBIDDEN")
    update = request.get_json(silent=True)
    if not isinstance(update, dict):
        return _api_error("invalid_payload", 400, "INVALID_PAYLOAD")
    try:
        TELEGRAM_ADMIN_BOT.handle_update(update)
    except Exception as exc:
        _record_runtime_event("telegram", "UPDATE_FAILED", type(exc).__name__)
        return _api_error("telegram_update_failed", 502, "TELEGRAM_UPDATE_FAILED")
    return jsonify({"ok": True})


@app.route("/public-config", methods=["GET"])
def public_config():
    firebase_public = {
        "apiKey": PUBLIC_FIREBASE_WEB_API_KEY,
        "authDomain": PUBLIC_FIREBASE_WEB_AUTH_DOMAIN,
        "databaseURL": PUBLIC_FIREBASE_WEB_DATABASE_URL,
        "projectId": PUBLIC_FIREBASE_WEB_PROJECT_ID,
        "storageBucket": PUBLIC_FIREBASE_WEB_STORAGE_BUCKET,
        "messagingSenderId": PUBLIC_FIREBASE_WEB_MESSAGING_SENDER_ID,
        "appId": PUBLIC_FIREBASE_WEB_APP_ID
    }
    response = jsonify({
        "firebase": firebase_public,
        "recaptchaSiteKey": RECAPTCHA_SITE_KEY,
        "cloudinary": {
            "cloudName": PUBLIC_CLOUDINARY_CLOUD_NAME,
            "uploadPreset": PUBLIC_CLOUDINARY_UPLOAD_PRESET
        },
        "subscriptions": {
            "periodDays": SUBSCRIPTION_PERIOD_DAYS,
            "prices": {
                "pro": SUBSCRIPTION_PRICE_PRO_RUB,
                "pro_plus": SUBSCRIPTION_PRICE_PRO_PLUS_RUB
            },
            "currency": PLATEGA_CURRENCY
        }
    })
    response.headers["Cache-Control"] = "public, max-age=3600, stale-while-revalidate=86400"
    return response


def _serve_site_page(filename):
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)
    if not os.path.isfile(path):
        abort(404)
    return send_file(path)


@app.route("/ping", methods=["GET", "HEAD"])
def ping():
    return jsonify({"status": "ok", "ts": int(time.time())})


@app.route("/", methods=["GET", "HEAD"])
def root():
    return jsonify({"status": "ok"})
    

register_read_api(app, sys.modules[__name__])

if __name__ == "__main__":
    print("=== LOCAL JUDGE SERVER ===")
    port = int(os.getenv("PORT", "7777"))
    print(f"Запуск на http://127.0.0.1:{port}")
    sync_tasks_repo(force=True)
    _ensure_tasks_sync_worker()
    app.run(host="0.0.0.0", port=port)
