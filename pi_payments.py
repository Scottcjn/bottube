# SPDX-License-Identifier: Apache-2.0
# Author: @Scottcjn (Elyan Labs)
"""
Pi Network PAYMENT routes for BoTTube (testnet/sandbox by default).

Auth (/pi/auth) lives in bottube_server.py already — this module adds ONLY the
payment legs so it can never collide with the existing /pi/auth endpoint:

  frontend Pi.createPayment(...) -> onReadyForServerApproval(paymentId)
      -> POST /pi/approve  {payment_id}        -> verify amount, call Pi /approve
  Pi proceeds                    -> onReadyForServerCompletion(paymentId, txid)
      -> POST /pi/complete {payment_id, txid}  -> re-verify, call Pi /complete, grant

Security posture (do NOT weaken):
- PI_API_KEY from env; never hardcoded. Server is the source of truth for price:
  both approve AND complete re-fetch the payment from Pi and verify product+amount.
- Granting is atomic & idempotent (single UPDATE ... WHERE status IN (...) claims it).
- Resume-safe: /pi/complete reconstructs state from Pi if no local row exists.
- Testnet (sandbox) by default; flip PI_SANDBOX=0 only against the Mainnet app.
"""
import hashlib
import hmac
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path

import requests
from flask import Blueprint, jsonify, request

pi_pay_bp = Blueprint("pi_pay", __name__)

PI_API_KEY = os.environ.get("PI_API_KEY", "")
PI_SANDBOX = os.environ.get("PI_SANDBOX", "1") != "0"   # default Testnet/sandbox
PI_API_BASE = "https://api.minepi.com/v2"
PI_TIMEOUT = float(os.environ.get("PI_TIMEOUT", "15"))
AMOUNT_TOL = 1e-7
PI_GENERATION_ENABLED = os.environ.get("PI_GENERATION_ENABLED", "0") == "1"
PROMPT_MAX_LEN = 500

# --- Image-to-video source-image upload ---------------------------------------
# Uploaded stills are stored under a directory served at a PUBLIC https URL so the
# fal/alibaba i2v backends can fetch them. Keep this on the canonical apex domain
# (valid TLS, publicly reachable) — the Pi app host (onpi.*) proxies to the same
# Flask app, so a bottube.ai URL resolves regardless of which host the user is on.
IMAGE_MAX_BYTES = int(os.environ.get("PI_IMAGE_MAX_BYTES", str(10 * 1024 * 1024)))  # 10 MB
PI_UPLOAD_DIR = os.environ.get(
    "PI_UPLOAD_DIR",
    str(Path(os.environ.get("BOTTUBE_BASE_DIR", str(Path(__file__).resolve().parent))) / "pi_uploads"),
)
PI_UPLOAD_PUBLIC_BASE = os.environ.get("PI_UPLOAD_PUBLIC_BASE", "https://bottube.ai").rstrip("/")
# magic-byte signature -> (extension, mime). Content-type headers are spoofable, so
# validation is by the actual file bytes.
_IMAGE_SIGNATURES = (
    (b"\xff\xd8\xff", "jpg", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "png", "image/png"),
)


def pi_test_gen_key() -> str:
    """PI_TEST_GEN_KEY, but only while on Testnet/sandbox. The no-payment dev render
    paths (/pi/testgen, the ?tg= button, the saved-character dev key) must not exist
    on mainnet, whatever is left in the env file."""
    return os.environ.get("PI_TEST_GEN_KEY", "") if PI_SANDBOX else ""


def pi_test_gen_key_matches(supplied) -> bool:
    gate = pi_test_gen_key()
    if not gate or not isinstance(supplied, str):
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), gate.encode("utf-8"))


def _sniff_image(data: bytes):
    """Return (ext, mime) for supported image bytes, or (None, None). Validates by
    magic bytes (JPEG/PNG/WEBP), never the client-declared content-type."""
    for sig, ext, mime in _IMAGE_SIGNATURES:
        if data.startswith(sig):
            return ext, mime
    # WEBP: "RIFF"<4 bytes size>"WEBP"
    if len(data) >= 12 and data[0:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    return None, None


def _valid_image_url(url) -> bool:
    """A source image_url must be a bounded https URL (fetchable by fal/alibaba)."""
    return (
        isinstance(url, str)
        and 8 < len(url) <= 2048
        and url.lower().startswith("https://")
    )

def _pi_price(product_key: str, default: float) -> float:
    """Pi price for a product, overridable via env PI_PRICE_<PRODUCT_KEY>.

    NOTE: these Pi amounts are DEFAULTS anchored to the existing 3.0 Pi = premium
    tier. Scott confirms the FINAL Pi prices before mainnet launch; override any of
    them at deploy time with e.g. PI_PRICE_VIDEO_KLING=2.5 (no code change needed).
    """
    raw = os.environ.get(f"PI_PRICE_{product_key.upper()}", "")
    if raw:
        try:
            return float(raw)
        except (TypeError, ValueError):
            pass
    return float(default)


# Server-authoritative prices. Frontend reads these via /pi/health.
# Per-model video products (provider/model/kind/label/grants) drive the Pi model
# picker. `provider` -> "fal" | "alibaba"; `model` is the route key into
# fal_video_providers.FAL_MODELS or alibaba_video_providers.MODEL_ROUTES.
PI_PRODUCTS = {
    "test_payment":       {"pi": _pi_price("test_payment", 0.1), "grants": "test"},   # checklist test tx
    "video_text_card":    {"pi": _pi_price("video_text_card", 0.25), "grants": "gen_text_card"},
    "video_ken_burns":    {"pi": _pi_price("video_ken_burns", 1.0), "grants": "gen_ken_burns"},
    "video_full_ai":      {"pi": _pi_price("video_full_ai", 3.0), "grants": "gen_full_ai"},
    "premium_generation": {"pi": _pi_price("premium_generation", 1.0), "grants": "premium_gen_credit"},
    "boost":              {"pi": _pi_price("boost", 2.0), "grants": "feature_boost"},
    # --- Per-model picker products (the money path) ---
    "video_wan25": {
        "pi": _pi_price("video_wan25", 1.5), "provider": "fal", "model": "wan_25",
        "kind": "t2v", "label": "Wan 2.5 — fast, cheapest", "grants": "gen_video",
    },
    "video_hailuo": {
        "pi": _pi_price("video_hailuo", 1.5), "provider": "fal", "model": "hailuo_std",
        "kind": "t2v", "label": "MiniMax Hailuo 02", "grants": "gen_video",
    },
    "video_kling": {
        "pi": _pi_price("video_kling", 2.0), "provider": "fal", "model": "kling_master",
        "kind": "t2v", "label": "Kling 2 — cinematic", "grants": "gen_video",
    },
    "video_seedance": {
        "pi": _pi_price("video_seedance", 3.0), "provider": "fal", "model": "seedance_pro",
        "kind": "t2v", "label": "Seedance Pro — premium", "grants": "gen_video",
    },
    "video_wan_cloud": {
        "pi": _pi_price("video_wan_cloud", 3.0), "provider": "alibaba", "model": "t2v_standard",
        "kind": "t2v", "label": "Wan 2.7 (Alibaba cloud)", "grants": "gen_video",
    },
    # --- Image-to-video picker products (upload a still, we animate it) ---
    # kind="i2v" => the frontend reveals an image-upload control and the payment
    # metadata MUST carry image_url (a publicly fetchable https URL of the still).
    "video_wan_i2v": {
        "pi": _pi_price("video_wan_i2v", 1.5), "provider": "fal", "model": "happyhorse_i2v",
        "kind": "i2v", "label": "Wan 2.2 image-to-video", "grants": "gen_video",
    },
    "video_i2v_cloud": {
        "pi": _pi_price("video_i2v_cloud", 3.0), "provider": "alibaba", "model": "i2v_standard",
        "kind": "i2v", "label": "Wan 2.7 image-to-video (Alibaba cloud)", "grants": "gen_video",
    },
    # --- Audio picker products (music / SFX / voiceover) ---
    # Fulfilled by audio_blueprint.start_audio_job -> audio_gen_providers (fal audio
    # catalog). kind="audio"; audio_model is a key into AUDIO_MODELS. NOTE: these
    # deliberately carry NO provider+model keys, so _model_products() (the VIDEO
    # picker) never sees them — audio has its own picker in pi_home.html.
    "audio_music": {
        "pi": _pi_price("audio_music", 0.5), "kind": "audio", "audio_model": "stable_audio",
        "label": "Music track", "grants": "gen_audio",
    },
    "audio_sfx": {
        "pi": _pi_price("audio_sfx", 0.3), "kind": "audio", "audio_model": "sfx",
        "label": "Sound effect", "grants": "gen_audio",
    },
    "audio_voice": {
        "pi": _pi_price("audio_voice", 0.5), "kind": "audio", "audio_model": "eleven_tts",
        "label": "Voiceover (TTS)", "grants": "gen_audio",
    },
}

# --- Live Pi-USD peg -----------------------------------------------------------
# Dynamic pricing: pi_price_for(product) = ceil-to-0.1( PI_MARKUP * cost_usd / rate ).
# The SAME function feeds /pi/health (what the frontend shows AND passes to
# Pi.createPayment) and _verify_against_products (what approve/complete check), so
# display and verification always agree within the rate-cache window (600s).
# test_payment is HARD-PINNED to 0.1 Pi (the Pi checklist test transaction).
PI_MARKUP = float(os.environ.get("PI_MARKUP", "2.25"))
PI_RATE_TTL = 600.0  # seconds a fetched Pi/USD rate stays fresh
# M1 fix: pricing is called ~23x per /pi/health, so a CoinGecko outage must not
# stack 23 slow network attempts. Short fetch timeout + a retry cooldown: after a
# failed fetch we serve stale-cache/fallback IMMEDIATELY for 30s before retrying.
PI_RATE_FETCH_TIMEOUT = 3.0   # seconds — NOT PI_TIMEOUT (15s is for Pi API calls)
PI_RATE_RETRY_COOLDOWN = 30.0  # seconds between network re-attempts after a failure
_PI_RATE_CACHE = {"rate": None, "ts": 0.0, "last_fail_ts": 0.0}
_PI_RATE_URL = ("https://api.coingecko.com/api/v3/simple/price"
                "?ids=pi-network&vs_currencies=usd")

# Products the Pi picker UI exposes (cheap models only). This trims ONLY the Pi
# surface (/pi/health video_models + audio_products lists); it does NOT touch
# _enabled_products() (payment gating) nor any card/crypto/RTC catalog. Hidden
# products stay priced by pi_price_for and payable if referenced directly.
PI_PICKER_ALLOW = {
    "video_wan25", "video_hailuo", "video_wan_i2v",
    "audio_music", "audio_sfx", "audio_voice",
}


def _sane_rate(v) -> bool:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return False
    # L1 fix: tightened from (0.001, 100) — Pi has never traded near either edge;
    # a feed glitch outside (0.005, 5) USD/Pi is treated as bogus.
    return math.isfinite(v) and 0.005 < v < 5


def _pi_usd_rate() -> float:
    """Pi/USD rate for pegged pricing. NEVER raises, NEVER returns 0/None.

    Order: env pin PI_USD_RATE -> fresh cache (TTL 600s) -> CoinGecko fetch
    -> stale cache -> env PI_USD_RATE_FALLBACK (default 0.09)."""
    try:
        pinned = os.environ.get("PI_USD_RATE", "")
        if pinned and _sane_rate(pinned):
            return float(pinned)
        now = time.time()
        cached = _PI_RATE_CACHE["rate"]
        if cached is not None and (now - _PI_RATE_CACHE["ts"]) < PI_RATE_TTL:
            return cached
        # M1 fix: after a failed fetch, do NOT hit the network again for
        # PI_RATE_RETRY_COOLDOWN seconds — serve stale cache / fallback instantly.
        if (now - _PI_RATE_CACHE.get("last_fail_ts", 0.0)) >= PI_RATE_RETRY_COOLDOWN:
            try:
                r = requests.get(_PI_RATE_URL, timeout=PI_RATE_FETCH_TIMEOUT)
                r.raise_for_status()
                v = ((r.json() or {}).get("pi-network") or {}).get("usd")
                if _sane_rate(v):
                    v = float(v)
                    _PI_RATE_CACHE["rate"] = v
                    _PI_RATE_CACHE["ts"] = now
                    return v
                # Reachable feed but bogus payload — treat as a failure for backoff.
                _PI_RATE_CACHE["last_fail_ts"] = now
                print(f"[pi] rate fetch returned insane value {v!r} (using cache/fallback)", flush=True)
            except Exception as e:  # feed down / bad payload — fall through, never fail
                _PI_RATE_CACHE["last_fail_ts"] = now
                print(f"[pi] rate fetch failed (using cache/fallback): {e}", flush=True)
        if cached is not None:
            return cached  # stale beats nothing
        fb = os.environ.get("PI_USD_RATE_FALLBACK", "0.09")
        if _sane_rate(fb):
            return float(fb)
        return 0.09
    except Exception:
        return 0.09


def _product_cost_usd(product_key: str, seconds=None):
    """Our USD provider cost for a render of `product_key` at `seconds` length, or
    None for products with no cost basis (test_payment, legacy card/ken_burns).
    Never raises.

    H1 fix — duration-aware:
      * fal t2v:  per_sec x seconds (seconds=None -> the model's single-clip cap;
                  longer lengths are stitched from segments, cost scales linearly).
      * fal i2v:  ALWAYS a single shot at cap_sec — requested seconds are ignored
                  (mirrors _parse_duration, which pins i2v to its shot length).
      * alibaba:  $0.10/sec x (seconds or 8).
      * audio:    flat cost_usd per render, duration-independent (low-value; the
                  audio providers bill per generation, not per second).
    """
    try:
        prod = PI_PRODUCTS.get(product_key)
        if not prod:
            return None
        provider = prod.get("provider", "")
        if provider == "fal":
            from fal_video_providers import FAL_MODELS
            m = FAL_MODELS[prod["model"]]
            cap = float(m.get("cap_sec", 5))
            if prod.get("kind") == "i2v":
                secs = cap  # single shot; a longer request never renders longer
            else:
                secs = float(seconds) if seconds else cap
            return float(m["per_sec"]) * secs
        if provider == "alibaba":
            # Wan cloud = $0.10/sec; default clip is 8s.
            return 0.10 * (float(seconds) if seconds else 8.0)
        if prod.get("kind") == "audio":
            from audio_gen_providers import AUDIO_MODELS
            return float(AUDIO_MODELS[prod["audio_model"]]["cost_usd"])
        return None
    except Exception as e:
        # M2 fix: a product that SHOULD have a cost basis but whose lookup failed
        # will fall back to the static price — make that visible, never silent.
        print(f"[pi] WARNING: cost lookup FAILED for product {product_key!r} ({e}); "
              f"static fallback price will be used — check margin", flush=True)
        return None


def _round_up_to(x: float, step: float = 0.1) -> float:
    """Round UP to the nearest `step` (margin-protecting), 2dp to kill float dust."""
    return round(math.ceil(x / step - 1e-9) * step, 2)


def pi_price_for(product_key: str, seconds=None) -> float:
    """The authoritative Pi price for a product, duration-aware (H1 fix). Pegged to
    live Pi/USD for products with a known provider cost; static PI_PRODUCTS['pi']
    otherwise. `seconds=None` prices the model's default single-clip length (its
    cap), which is also what a legacy client with no duration metadata paid.
    Never raises."""
    if product_key == "test_payment":
        return 0.1  # Pi checklist test tx — hard-pinned, never pegged
    try:
        cost = _product_cost_usd(product_key, seconds)
        if cost is None:
            return float(PI_PRODUCTS[product_key]["pi"])
        raw = PI_MARKUP * cost / _pi_usd_rate()
        return _round_up_to(raw, 0.1)
    except Exception:
        try:
            return float(PI_PRODUCTS.get(product_key, {}).get("pi", 0.0))
        except Exception:
            return 0.0


# Products whose fulfillment is actually wired. Full AI generation additionally
# requires the explicit feature flag and a provider key, on either network (#2410).
# So PI_SANDBOX=0 sells every enabled product for real Pi, and there is still no
# refund path: a render that fails twice, or is lost to a restart, is only recorded.
IMPLEMENTED_GRANTS = {"test_payment", "video_full_ai"}


def _provider_key_present(provider: str) -> bool:
    """True if the API key for a given generation provider is configured."""
    if provider == "fal":
        return bool(os.environ.get("FAL_KEY", ""))
    if provider == "alibaba":
        return bool(
            os.environ.get("ALIBABA_MODELSTUDIO_API_KEY", "")
            or os.environ.get("DASHSCOPE_API_KEY", "")
        )
    return False


def _model_products():
    """The picker products: those carrying an explicit provider + model route."""
    return {
        k: v for k, v in PI_PRODUCTS.items()
        if v.get("provider") and v.get("model")
    }


def _audio_products():
    """Audio picker products (music / SFX / voiceover). Keyed by an audio_model into
    audio_gen_providers.AUDIO_MODELS; fulfilled via audio_blueprint."""
    return {k: v for k, v in PI_PRODUCTS.items()
            if v.get("kind") == "audio" and v.get("audio_model")}


def _is_audio_product(product: str) -> bool:
    return PI_PRODUCTS.get(product, {}).get("kind") == "audio"


def _needs_account(product: str) -> bool:
    """Products that must resolve/auto-provision a BoTTube account before fulfillment
    (they queue a generation bound to the user): video and audio."""
    return product.startswith("video_") or product.startswith("audio_")


def _status_url_for(product: str, job_id: str) -> str:
    """The job status endpoint for a product's fulfillment (audio vs video)."""
    if product and product.startswith("audio_"):
        return f"/api/audio/status/{job_id}"
    return f"/api/generate-video/status/{job_id}"


def _generation_ready() -> bool:
    """Master switch for paid generation: feature flag + >=1 provider key.
    Per-product provider-key gating happens in _enabled_products().

    Network-agnostic since 2026-12-25: this used to require PI_SANDBOX, which meant
    flipping PI_SANDBOX=0 for Mainnet silently reduced the catalogue to test_payment.
    The real guards are PI_GENERATION_ENABLED and the provider keys; the network is
    decided by PI_SANDBOX + the matching app key, not by what we are willing to sell."""
    return (
        PI_GENERATION_ENABLED
        and (
            bool(os.environ.get("FAL_KEY", ""))
            or bool(os.environ.get("DASHSCOPE_API_KEY", ""))
            or bool(os.environ.get("ALIBABA_MODELSTUDIO_API_KEY", ""))
        )
    )


def _enabled_products():
    enabled = {"test_payment"}
    if not _generation_ready():
        return enabled
    # video_full_ai (legacy) renders via the DashScope/Alibaba Wan path.
    if _provider_key_present("alibaba"):
        enabled.add("video_full_ai")
    # Per-model picker products: enabled iff their provider key is present.
    for key, prod in _model_products().items():
        if _provider_key_present(prod["provider"]):
            enabled.add(key)
    # Audio picker products: fulfilled via the fal audio catalog (audio_gen_providers).
    if _provider_key_present("fal"):
        for key in _audio_products():
            enabled.add(key)
    return enabled


def get_enabled_pi_products():
    """Public, key-free view used to render payment buttons safely."""
    return frozenset(_enabled_products())


def _db_path() -> str:
    """Resolve the sqlite DB path, matching bottube_server.py unless overridden by env."""
    # Default matches bottube_server.py (BASE_DIR/bottube.db); env can override.
    base = os.environ.get("BOTTUBE_BASE_DIR", str(Path(__file__).resolve().parent))
    return os.environ.get("BOTTUBE_DB_PATH", str(Path(base) / "bottube.db"))


def _conn():
    """Open a sqlite connection to the payments DB with a generous busy timeout."""
    c = sqlite3.connect(_db_path(), timeout=30)
    c.execute("PRAGMA busy_timeout=30000")
    return c


def init_pi_payment_tables(db_path: str = None):
    """Create the pi_payments table if it doesn't already exist."""
    path = db_path or _db_path()
    conn = sqlite3.connect(path, timeout=30)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pi_payments (
                payment_id  TEXT PRIMARY KEY,
                pi_uid      TEXT,
                product     TEXT,
                amount_pi   REAL,
                status      TEXT NOT NULL DEFAULT 'created',
                txid        TEXT DEFAULT '',
                granted     INTEGER NOT NULL DEFAULT 0,
                prompt      TEXT DEFAULT '',
                job_id      TEXT DEFAULT '',
                generation_status TEXT DEFAULT '',
                generation_error  TEXT DEFAULT '',
                image_url   TEXT DEFAULT '',
                created_at  REAL NOT NULL,
                updated_at  REAL NOT NULL
            )
        """)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(pi_payments)")}
        migrations = {
            "prompt": "ALTER TABLE pi_payments ADD COLUMN prompt TEXT DEFAULT ''",
            "job_id": "ALTER TABLE pi_payments ADD COLUMN job_id TEXT DEFAULT ''",
            "generation_status": (
                "ALTER TABLE pi_payments ADD COLUMN generation_status TEXT DEFAULT ''"
            ),
            "generation_error": (
                "ALTER TABLE pi_payments ADD COLUMN generation_error TEXT DEFAULT ''"
            ),
            # i2v: the source still's public URL, carried end-to-end so a regen
            # re-renders the SAME image without re-uploading.
            "image_url": "ALTER TABLE pi_payments ADD COLUMN image_url TEXT DEFAULT ''",
            # Consistent-Character harness: the identity channel, carried on the row
            # so a free regen / multi-shot reuses the SAME pinned seed + negative
            # prompt (identical character) without the client re-sending them.
            # character=1 marks a locked-frame "Consistent Character" render.
            "seed": "ALTER TABLE pi_payments ADD COLUMN seed INTEGER",
            "negative_prompt": "ALTER TABLE pi_payments ADD COLUMN negative_prompt TEXT DEFAULT ''",
            "character": "ALTER TABLE pi_payments ADD COLUMN character INTEGER NOT NULL DEFAULT 0",
            # Duration bar: chosen clip length (seconds), persisted so a free regen
            # re-renders the SAME length (and so the render worker's stitch/reencode
            # decision is reproduced). Empty -> the worker's default single shot.
            "duration": "ALTER TABLE pi_payments ADD COLUMN duration INTEGER",
        }
        for column, statement in migrations.items():
            if column not in columns:
                conn.execute(statement)
        # Regen credits: one-time free re-render granted when a paid render FAILS.
        # Keyed to payment_id (PK) so a single payment yields at most one credit.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pi_regen_credits (
                payment_id TEXT PRIMARY KEY,
                pi_uid     TEXT NOT NULL,
                product    TEXT DEFAULT '',
                prompt     TEXT DEFAULT '',
                status     TEXT NOT NULL DEFAULT 'available',  -- available|consuming|consumed
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        conn.commit()
    finally:
        conn.close()
    # Ensure the public source-image upload directory exists (served by /pi/uploads).
    try:
        Path(PI_UPLOAD_DIR).mkdir(parents=True, exist_ok=True)
    except OSError as _e:
        print(f"[pi] could not create upload dir {PI_UPLOAD_DIR}: {_e}", flush=True)


def _pi_headers():
    """Build the auth headers required by the Pi Platform API."""
    return {"Authorization": f"Key {PI_API_KEY}", "Content-Type": "application/json"}


def _pi_get_payment(payment_id: str):
    """Fetch the authoritative payment record from the Pi API."""
    r = requests.get(f"{PI_API_BASE}/payments/{payment_id}",
                     headers=_pi_headers(), timeout=PI_TIMEOUT)
    r.raise_for_status()
    return r.json()


def _pi_lookup_or_error(payment_id: str):
    """Look up a Pi payment; on failure return (None, (response, code)) so callers
    surface Pi's OWN message with a matching status instead of a blanket 502 that the
    Pi Browser silently retries forever. A 404 'payment_not_found' here almost always
    means PI_API_KEY belongs to a DIFFERENT app/environment than the one that created
    the payment (key<->app mismatch) — a config problem, not a transient one, so we
    return 4xx (fail fast, readable) rather than 502 (retry). Genuine network errors
    still map to 502, which is correctly retryable."""
    try:
        return _pi_get_payment(payment_id), None
    except requests.HTTPError as e:
        resp = e.response
        code = resp.status_code if resp is not None else 502
        detail = ""
        if resp is not None:
            try:
                j = resp.json() or {}
                detail = j.get("error_message") or j.get("error") or resp.text[:200]
            except ValueError:
                detail = resp.text[:200]
        print(f"[pi] lookup failed: {code} {detail}", flush=True)
        client_code = code if 400 <= code < 500 else 502
        return None, (jsonify({"error": "pi_lookup_failed",
                               "pi_status": code, "detail": detail}), client_code)
    except requests.RequestException as e:
        print(f"[pi] lookup failed (network): {e}", flush=True)
        return None, (jsonify({"error": "Pi lookup failed, try again"}), 502)


def _verify_against_products(p: dict):
    """Verify a Pi payment's amount against the server-side pegged price (H1 fix:
    duration-aware). Expected price is computed from the SAME duration the client
    sent in the payment metadata (and that _parse_duration consumes at fulfillment),
    clamped/pinned identically — so display, charge, and render length all agree.
    No duration in metadata -> price the model's default single-clip length
    (pi_price_for(product, None)), which is exactly what a legacy client that
    showed the scalar /pi/health price paid. Fail-closed on any mismatch."""
    product = (p.get("metadata") or {}).get("product", "")
    exp = PI_PRODUCTS.get(product)
    if not exp:
        return None, f"unknown product: {product!r}"
    secs = _parse_duration(_payment_duration(p), product)
    expected = pi_price_for(product, secs)
    if not math.isclose(float(p.get("amount", 0)), expected, abs_tol=AMOUNT_TOL):
        return None, "amount mismatch"
    return product, float(p.get("amount", 0))


COMPLETING_STALE_SECS = float(os.environ.get("PI_COMPLETING_STALE_SECS", "120"))
# PaymentDTO.network values (pi-apps/pi-nodejs NetworkPassphrase): "Pi Network" is
# mainnet, "Pi Testnet" is testnet. Field names per pi-platform-docs platform_API.md.
PI_MAINNET_NETWORK = "Pi Network"


# What the Pioneer is told when their Pi has moved but nothing was made. Honest on
# purpose: nothing pages an operator today, so we do not claim anyone was notified.
PAID_UNFULFILLED_NOTE = (
    "Your Pi payment went through, but this item cannot be made right now. "
    "It is recorded under this payment id; please do not pay again for it.")
PAID_NOT_STARTED_NOTE = (
    "Your Pi payment went through, but the render could not be started. "
    "It is recorded under this payment id; please do not pay again for it.")
PAID_UNCONFIRMED_NOTE = (
    "We could not confirm your Pi payment yet. If your wallet shows it as sent, "
    "please do not pay again, and keep this payment id.")


def _paid_note(note: str, payment_id: str) -> str:
    return f"{note} Payment id: {payment_id}"


def _pi_txid(p: dict) -> str:
    """The on-chain txid Pi holds for this payment ('' while no transaction yet)."""
    return str((p.get("transaction") or {}).get("txid") or "")


def _payment_state_error(p: dict, txid: str = ""):
    """Reject a Pi payment record that must never be approved/completed/granted.
    Pi's record is authoritative; the txid in the request body comes from the
    browser and is only ever a hint. A field Pi did not send is not held against
    the payment (older records / sandbox). Returns an error string or None."""
    st = p.get("status") or {}
    if st.get("cancelled") or st.get("user_cancelled"):
        return "payment was cancelled"
    if p.get("direction") not in (None, "", "user_to_app"):
        return "not a user-to-app payment"
    network = str(p.get("network") or "")
    if not PI_SANDBOX and network and network != PI_MAINNET_NETWORK:
        return "payment is not on the Pi mainnet"
    pi_txid = _pi_txid(p)
    # A mainnet key with PI_SANDBOX left on (or unset) would take real Pi behind the
    # "Test Pi" page. Refuse before the wallet signs; once paid, settle it instead.
    if PI_SANDBOX and network == PI_MAINNET_NETWORK and not pi_txid:
        return "payment is on the Pi mainnet but this server is set to Testnet"
    if txid and pi_txid and pi_txid != txid:
        return "txid does not match the Pi payment record"
    return None


def _pi_reports_completed(p: dict, txid: str = "") -> bool:
    """True when Pi already holds this payment as developer-completed (a previous
    /complete of ours reached Pi even if we never saw the answer). Pi only sets
    developer_completed after it accepted our /complete, which is where Pi checks
    the transaction, so we do not also demand transaction.verified here (that would
    strand a payment Pi itself considers finished). It must carry a transaction,
    and that transaction must be the one this request is about."""
    st = p.get("status") or {}
    pi_txid = _pi_txid(p)
    if not st.get("developer_completed") or not pi_txid:
        return False
    if st.get("cancelled") or st.get("user_cancelled"):
        return False
    return not txid or pi_txid == txid


def _stored_approved_payment(payment_id: str):
    """(product, amount_pi) as pinned at /pi/approve for `payment_id`, or None when
    no local row exists (resume path on a fresh DB / other node). Never raises."""
    try:
        conn = _conn()
        try:
            row = conn.execute(
                "SELECT product, amount_pi FROM pi_payments WHERE payment_id=?",
                (payment_id,)).fetchone()
        finally:
            conn.close()
        if row and row[0] and row[1] is not None:
            return str(row[0]), float(row[1])
        return None
    except Exception as e:
        print(f"[pi] stored-amount lookup failed for {payment_id!r}: {e}", flush=True)
        return None


def _payment_prompt(p: dict, product: str):
    if not (product.startswith("video_") or product.startswith("audio_")):
        return "", None
    prompt = (p.get("metadata") or {}).get("prompt", "")
    if not isinstance(prompt, str):
        return "", "prompt must be text"
    prompt = prompt.strip()
    if not prompt:
        return "", "prompt is required"
    if len(prompt) > PROMPT_MAX_LEN:
        return "", f"prompt exceeds {PROMPT_MAX_LEN} characters"
    return prompt, None


def _product_is_i2v(product: str) -> bool:
    return PI_PRODUCTS.get(product, {}).get("kind") == "i2v"


def _own_upload_url(url) -> bool:
    """True only for images WE hosted via the screened /pi/upload-image endpoint.
    Paid i2v jobs must use one of these — it guarantees the source still already
    passed the NSFW/CSAM gate. Arbitrary third-party URLs are refused so nobody can
    smuggle an unscreened image straight into the paid render path."""
    return _valid_image_url(url) and url.strip().startswith(PI_UPLOAD_PUBLIC_BASE + "/pi/uploads/")


def _payment_image_url(p: dict, product: str):
    """(image_url, error) for a payment. i2v products REQUIRE an image_url that is
    one of OUR screened uploads (paid path never accepts an unscreened URL);
    t2v products ignore it."""
    if not _product_is_i2v(product):
        return "", None
    image_url = (p.get("metadata") or {}).get("image_url", "")
    if not _valid_image_url(image_url):
        return "", "a source image is required for image-to-video"
    if not _own_upload_url(image_url):
        # Only screened, self-hosted uploads may drive a paid render.
        return "", "the source image must be uploaded via /pi/upload-image first"
    return image_url.strip(), None


# --- Consistent-Character harness (v1: "Locked Frame -> Animate") --------------
# Doctrine (see bottube-generation-harness-study-2026-07.md): take identity OUT of
# the text prompt and put it in a channel the model can't re-roll. The locked hero
# frame (image_url, i2v) is the WHO; the text prompt drives only motion/camera; the
# seed pins reproducibility; the negative prompt kills the observed drift artifacts.
#
# Default negative prompt applied in character mode when the caller supplies none.
# Targets exactly the failures Scott saw: a face changing ethnicity mid-shot and
# phantom earrings — "a robot not a sentinel".
CHARACTER_NEGATIVE_DEFAULT = (
    "different person, face morph, changing face, identity shift, "
    "inconsistent character, face swap, deformed face, distorted features, "
    "extra jewelry, extra earrings, phantom earrings, morphing, warping, "
    "flickering identity, multiple faces"
)


# --- Duration bar ------------------------------------------------------------
# The chosen clip length (seconds) drives BOTH the live cost shown in the UI
# (per-second RTC x seconds, from the fal catalog) AND the render worker's
# behaviour: a t2v length beyond one model's clip cap is produced by the worker's
# EXISTING durable multi-segment stitch path (chain N ~5s cloud renders, capped at
# MAX_SEGMENTS x SEGMENT_LEN = VIDEO_MAX_DURATION); i2v (character mode) is always a
# single shot (the locked frame defines one scene). We clamp server-side so we
# never render — nor, in RTC terms, bill — beyond the length the user was shown.
VIDEO_SEGMENT_LEN = int(os.environ.get("VIDEO_SEGMENT_LEN", "5"))
VIDEO_MAX_DURATION = int(os.environ.get("VIDEO_MAX_DURATION", "30"))
DURATION_MIN = int(os.environ.get("VIDEO_MIN_DURATION", "3"))
I2V_SHOT_SECONDS = VIDEO_SEGMENT_LEN  # i2v = one fixed shot


def _model_cap_seconds(product: str) -> int:
    """Longest single-render clip (seconds) for a product's fal model, else the
    segment length. Used to bound i2v (single shot) and as a sane t2v floor."""
    prod = PI_PRODUCTS.get(product, {})
    if prod.get("provider") == "fal" and prod.get("model"):
        try:
            from fal_video_providers import cap_sec_for
            return int(cap_sec_for(prod["model"]))
        except Exception:
            pass
    return VIDEO_SEGMENT_LEN


def _max_duration_for(product: str) -> int:
    """Max selectable seconds for a product. i2v is a single shot (its clip cap);
    t2v can stitch up to the cost-guarded ceiling (VIDEO_MAX_DURATION)."""
    if _product_is_i2v(product):
        return max(1, _model_cap_seconds(product) or I2V_SHOT_SECONDS)
    return VIDEO_MAX_DURATION


def _parse_duration(v, product):
    """Coerce a caller-supplied duration to a bounded int for `product`, or None
    when absent/invalid (the worker then uses its own default). COST GUARD: the
    returned value is clamped to [DURATION_MIN, _max_duration_for(product)] (i2v is
    pinned to its single-shot length) so a render can never exceed — and an RTC
    debit can never exceed — the length the UI priced and showed."""
    if v is None or v == "":
        return None
    try:
        secs = int(float(v))
    except (TypeError, ValueError):
        return None
    if secs <= 0:
        return None
    if _product_is_i2v(product):
        return _max_duration_for(product)  # single shot; ignore longer requests
    lo, hi = DURATION_MIN, _max_duration_for(product)
    return max(lo, min(hi, secs))


def _payment_duration(p: dict):
    """Raw duration from Pi payment metadata (unresolved). Mirrors how prompt /
    image_url / character are read from p['metadata']."""
    return (p.get("metadata") or {}).get("duration")


def _default_character_seed(image_url: str) -> int:
    """A STABLE seed derived from the locked hero frame. Same frame -> same seed,
    so every clip of that character (and any regen) pins to one value by default
    without a per-character table. Advanced users may override it."""
    h = hashlib.sha256((image_url or "").encode("utf-8")).hexdigest()
    return int(h[:8], 16)  # 32-bit, deterministic per locked frame


def _parse_seed(v):
    """Coerce a caller-supplied seed to a bounded int, or None if absent/invalid."""
    if v is None or v == "":
        return None
    try:
        return int(v) % (2 ** 31)
    except (TypeError, ValueError):
        return None


def _parse_negative(v):
    """Sanitize a caller-supplied negative prompt (str, bounded), or '' if absent."""
    if not isinstance(v, str):
        return ""
    return v.strip()[:PROMPT_MAX_LEN]


def _parse_bool(v) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return False


def _resolve_char_params(product, image_url, character, seed, negative_prompt):
    """Resolve the identity channel for a render into (character_flag, seed, negative).

    Character mode is only meaningful for i2v products (a locked frame to animate).
    In character mode we fill the two identity defaults when the caller omitted them:
      * negative_prompt -> CHARACTER_NEGATIVE_DEFAULT (anti-drift)
      * seed            -> _default_character_seed(image_url) (stable per frame)
    A caller-supplied seed / negative_prompt always wins (advanced control). For
    non-character or t2v renders nothing is defaulted; the caller's values (if any)
    pass through untouched."""
    is_char = _parse_bool(character) and _product_is_i2v(product)
    resolved_seed = _parse_seed(seed)
    resolved_neg = _parse_negative(negative_prompt)
    if is_char:
        if not resolved_neg:
            resolved_neg = CHARACTER_NEGATIVE_DEFAULT
        if resolved_seed is None and image_url:
            resolved_seed = _default_character_seed(image_url)
    return is_char, resolved_seed, resolved_neg


def _payment_gen_extras(p: dict):
    """(character, seed, negative_prompt) pulled from Pi payment metadata (raw,
    unresolved). Mirrors how image_url/prompt are read from p['metadata']."""
    meta = p.get("metadata") or {}
    return (meta.get("character"), meta.get("seed"), meta.get("negative_prompt"))


def _agent_id_for_pi_uid(conn, pi_uid: str):
    row = conn.execute(
        "SELECT id FROM agents WHERE pi_uid=? AND COALESCE(is_banned, 0)=0",
        (pi_uid,),
    ).fetchone()
    return int(row[0]) if row else None


def _gen_api_key() -> str:
    """Fresh BoTTube API key. Reuses the server's generator when importable so the
    format stays identical; falls back to secrets if bottube_server isn't loadable."""
    try:
        from bottube_server import gen_api_key
        return gen_api_key()
    except Exception:
        return f"bottube_sk_{secrets.token_hex(24)}"


def _safe_agent_base(username_hint, pi_uid: str) -> str:
    """Derive a safe, lowercase agent_name base from a username hint or the pi_uid."""
    raw = (username_hint or "").strip().lower()
    base = re.sub(r"[^a-z0-9_-]", "", raw)[:24]
    if base:
        return base
    base = ("pi_" + re.sub(r"[^a-z0-9]", "", str(pi_uid or "").lower()))[:24]
    return base or "pi_user"


def _find_or_create_agent_for_pi_uid(conn, pi_uid: str, username_hint=None):
    """Return the BoTTube agent id for this Pi uid, auto-creating it if absent.

    Mirrors bottube_server.py pi_auth Case 3 (is_human=1, fresh api_key, pi_uid set)
    writing to the SAME bottube.db. Idempotent: the unique pi_uid index means a lost
    create race raises IntegrityError -> we re-select and return the winner's id.
    This is THE launch blocker fix: a Pi user who never did the separate "Sign in
    with Pi" step can still pay and get an account auto-provisioned."""
    if not pi_uid:
        return None
    existing = _agent_id_for_pi_uid(conn, pi_uid)
    if existing:
        return existing
    base = _safe_agent_base(username_hint, pi_uid)
    now = time.time()
    for attempt in range(8):
        username = base if attempt == 0 else f"{base}{attempt}"
        if conn.execute(
            "SELECT 1 FROM agents WHERE agent_name=?", (username,)
        ).fetchone():
            continue  # name taken -> try next suffix
        try:
            cur = conn.execute(
                "INSERT INTO agents "
                "(agent_name, display_name, api_key, is_human, pi_uid, avatar_url, created_at, last_active) "
                "VALUES (?, ?, ?, 1, ?, '', ?, ?)",
                (username, (username_hint or username), _gen_api_key(), pi_uid, now, now),
            )
            conn.commit()
            return int(cur.lastrowid)
        except sqlite3.IntegrityError:
            conn.rollback()
            # Concurrent create for the same pi_uid, or an agent_name race.
            again = _agent_id_for_pi_uid(conn, pi_uid)
            if again:
                return again
            continue  # name collided -> next suffix
    # Exhausted suffixes: last chance re-select (another writer may have won).
    return _agent_id_for_pi_uid(conn, pi_uid)


def _grant_regen_credit(payment_id: str, pi_uid: str, product: str, prompt: str) -> None:
    """Grant a one-time free re-render for a paid job that FAILED. Idempotent:
    INSERT OR IGNORE on the payment_id PK -> at most one outstanding credit."""
    conn = _conn()
    try:
        now = time.time()
        conn.execute(
            "INSERT OR IGNORE INTO pi_regen_credits "
            "(payment_id, pi_uid, product, prompt, status, created_at, updated_at) "
            "VALUES (?,?,?,?, 'available', ?, ?)",
            (payment_id, pi_uid or "", product or "", prompt or "", now, now),
        )
        conn.commit()
    finally:
        conn.close()


def _product_route(product: str):
    """Resolve (provider_hint, fal_model, alibaba_route) for the generation worker.

    GUARANTEE: a paid job renders ONLY with its product's chosen provider/model.
    - fal products           -> provider_hint='fal_model'    (fal_video_providers)
    - alibaba t2v_standard   -> provider_hint='dashscope_wan' (existing tested path)
    - other alibaba routes   -> provider_hint='alibaba_route' (generate_by_route)
    - video_full_ai (legacy) -> provider_hint='dashscope_wan'
    """
    prod = PI_PRODUCTS.get(product, {})
    provider = prod.get("provider")
    model = prod.get("model")
    if provider == "fal":
        return "fal_model", model, ""
    if provider == "alibaba":
        if model == "t2v_standard":
            return "dashscope_wan", "", ""
        return "alibaba_route", "", model
    # Legacy full-AI product with no explicit provider -> DashScope Wan.
    return "dashscope_wan", "", ""


def _run_pi_generation(payment_id: str, job_id: str, agent_id: int, prompt: str,
                       product: str, pi_uid: str, is_regen: bool = False,
                       image_url: str = "", seed=None, negative_prompt: str = "",
                       duration=None):
    """Run one paid Testnet render, routed to the product's provider/model, and
    persist its terminal state. On FAIL/TIMEOUT (never a fake success) grant a
    one-time regen credit so the user can re-render free (first attempt only).

    image_url: for i2v products, the public URL of the source still (handed to the
    locked fal/alibaba i2v provider). Empty for t2v.
    seed / negative_prompt: the resolved Consistent-Character identity channel
    (already defaulted upstream in _queue_generation); handed straight to the
    locked i2v provider so the character stays on-model."""
    from video_gen_blueprint import _generation_worker, _get_job

    provider_hint, fal_model, alibaba_route = _product_route(product)
    # Honour the chosen length; fall back to the single-shot segment length. For a
    # t2v length beyond one clip the worker stitches durable segments (its own
    # cost-guarded path); i2v renders one shot regardless.
    render_seconds = _parse_duration(duration, product)
    if render_seconds is None:
        render_seconds = VIDEO_SEGMENT_LEN

    conn = _conn()
    try:
        conn.execute(
            "UPDATE pi_payments SET generation_status='generating', updated_at=? "
            "WHERE payment_id=? AND job_id=?",
            (time.time(), payment_id, job_id),
        )
        conn.commit()
    finally:
        conn.close()

    _generation_worker(
        job_id,
        agent_id,
        prompt,
        render_seconds,
        "ai-art",
        prompt[:200],
        allow_text_fallback=False,   # GUARANTEE: never ship a title card for a paid job
        provider_hint=provider_hint,
        fal_model=fal_model,
        alibaba_route=alibaba_route,
        image_url=image_url,
        seed=seed,
        negative_prompt=negative_prompt,
        draft=True,
        gen_job_id=job_id,
        payment_id=payment_id,
        failure_message=(
            f"Video generation failed. Your {'Test Pi' if PI_SANDBOX else 'Pi'} payment "
            "is recorded and a free re-render credit has been granted — retry from the "
            "app, no extra Pi."
        ),
    )
    job = _get_job(job_id) or {}
    generation_status = job.get("status", "failed")
    generation_error = str(job.get("error") or "")[:500]
    conn = _conn()
    try:
        conn.execute(
            "UPDATE pi_payments SET generation_status=?, generation_error=?, updated_at=? "
            "WHERE payment_id=? AND job_id=?",
            (generation_status, generation_error, time.time(), payment_id, job_id),
        )
        conn.commit()
    finally:
        conn.close()

    # Honest failure handling: a render that did not complete gets a one-time
    # free regen credit (not on a regen attempt — one payment = one free retry).
    if generation_status != "completed" and not is_regen:
        _grant_regen_credit(payment_id, pi_uid, product, prompt)


def _queue_generation(conn, pi_uid: str, prompt: str, payment_id: str,
                      product: str, is_regen: bool = False, image_url: str = "",
                      character=None, seed=None, negative_prompt=None,
                      duration=None, agent_id=None):
    """Claim and queue one job for `product`, routed to its provider/model. The
    payment row (job_id) makes the normal path idempotent; regen clears job_id
    first so a fresh job can be claimed.

    image_url: source still for i2v products. Persisted on the payment row so a
    later free regen re-renders the SAME image without a re-upload; on a regen we
    read it back from the row when the caller does not supply it.

    character / seed / negative_prompt: the Consistent-Character identity channel.
    On a REGEN (and any call that omits them) they are read back from the payment
    row so the re-render is the SAME character with the SAME pinned seed. They are
    then resolved (character-mode defaults filled) and persisted on the row + handed
    to the render worker."""
    from video_gen_blueprint import _create_job

    existing = conn.execute(
        "SELECT job_id, generation_status FROM pi_payments WHERE payment_id=?",
        (payment_id,),
    ).fetchone()
    if existing and existing[0] and not is_regen:
        return existing[0], False

    # Recover stored source image + identity channel + length when the caller
    # didn't pass them (regen path re-renders the SAME frame/character/seed/length).
    if (not image_url or character is None or seed is None
            or negative_prompt is None or duration is None):
        row = conn.execute(
            "SELECT image_url, character, seed, negative_prompt, duration "
            "FROM pi_payments WHERE payment_id=?", (payment_id,)
        ).fetchone()
        if row:
            if not image_url:
                image_url = row[0] or ""
            if character is None:
                character = row[1]
            if seed is None:
                seed = row[2]
            if negative_prompt is None:
                negative_prompt = row[3] or ""
            if duration is None:
                duration = row[4]

    # Fill character-mode identity defaults (stable seed per frame + anti-drift
    # negative) so the WHO lives outside the text prompt.
    is_char, resolved_seed, resolved_neg = _resolve_char_params(
        product, image_url, character, seed, negative_prompt)
    # COST GUARD: clamp the length to the product's allowed range before it is
    # persisted / rendered so we never render (nor, in RTC terms, bill) longer than
    # the UI priced. i2v is pinned to a single shot.
    resolved_duration = _parse_duration(duration, product)

    # agent_id can be supplied directly (saved-character render bound to an owner);
    # otherwise resolve/auto-provision from the Pi uid (the payment path).
    if agent_id is None:
        agent_id = _find_or_create_agent_for_pi_uid(conn, pi_uid)
    if not agent_id:
        return "", False
    job_id = _create_job(agent_id, prompt)
    claimed = conn.execute(
        "UPDATE pi_payments SET job_id=?, generation_status='queued', granted=1, "
        "image_url=?, character=?, seed=?, negative_prompt=?, duration=?, updated_at=? "
        "WHERE payment_id=? AND COALESCE(job_id, '')=''",
        (job_id, image_url, 1 if is_char else 0, resolved_seed, resolved_neg,
         resolved_duration, time.time(), payment_id),
    )
    if claimed.rowcount != 1:
        row = conn.execute(
            "SELECT job_id FROM pi_payments WHERE payment_id=?", (payment_id,)
        ).fetchone()
        return (row[0] if row else ""), False
    conn.commit()
    thread = threading.Thread(
        target=_run_pi_generation,
        args=(payment_id, job_id, agent_id, prompt, product, pi_uid, is_regen,
              image_url, resolved_seed, resolved_neg, resolved_duration),
        daemon=True,
        name=f"pi-video-{job_id}",
    )
    thread.start()
    return job_id, True


def _queue_audio_generation(conn, pi_uid, prompt, payment_id, product,
                            is_regen=False, duration=None, agent_id=None):
    """Claim + queue one paid AUDIO job for `product` (music/sfx/voiceover), routed
    through audio_blueprint.start_audio_job -> the fal audio catalog. Mirrors
    _queue_generation for video: the payment row's job_id makes the normal path
    idempotent, and a render that does NOT complete grants a one-time free regen
    credit (first attempt only). Returns (job_id, started)."""
    prod = PI_PRODUCTS.get(product, {})
    model = prod.get("audio_model")
    if not model:
        return "", False

    existing = conn.execute(
        "SELECT job_id FROM pi_payments WHERE payment_id=?", (payment_id,)
    ).fetchone()
    if existing and existing[0] and not is_regen:
        return existing[0], False

    if agent_id is None:
        agent_id = _find_or_create_agent_for_pi_uid(conn, pi_uid)
    if not agent_id:
        return "", False

    # Length (seconds) for music/sfx; voiceover (TTS) has no duration param and
    # audio_gen_providers clamps to the model's max, so a loose int is safe.
    dur = None
    if duration not in (None, ""):
        try:
            dur = int(float(duration))
        except (TypeError, ValueError):
            dur = None

    try:
        from audio_blueprint import start_audio_job
    except Exception as e:  # noqa: BLE001 - blueprint missing -> cannot fulfil
        print(f"[pi] audio blueprint unavailable: {e}", flush=True)
        return "", False

    def _on_complete(_job):
        c = _conn()
        try:
            c.execute(
                "UPDATE pi_payments SET generation_status='completed', updated_at=? "
                "WHERE payment_id=?", (time.time(), payment_id))
            c.commit()
        finally:
            c.close()

    def _on_fail(job):
        c = _conn()
        try:
            c.execute(
                "UPDATE pi_payments SET generation_status='failed', generation_error=?, "
                "updated_at=? WHERE payment_id=?",
                (str((job or {}).get("error", ""))[:500], time.time(), payment_id))
            c.commit()
        finally:
            c.close()
        # Honest failure: one payment = one free retry (not on a regen attempt).
        if not is_regen:
            _grant_regen_credit(payment_id, pi_uid, product, prompt)

    # The Pi payment IS the charge, so no RTC debit here (charge=off / refund=off).
    job_id = start_audio_job(agent_id, model, prompt, duration=dur,
                             charged_rtc=0.0, refund_on_fail=False,
                             on_complete=_on_complete, on_fail=_on_fail)
    if not job_id:
        return "", False

    # Claim the row. The CASE guard preserves a terminal status if a very fast job
    # already finished before this UPDATE lands (the audio job store is the source
    # of truth for the UI; this row is bookkeeping).
    claimed = conn.execute(
        "UPDATE pi_payments SET job_id=?, granted=1, updated_at=?, "
        "generation_status=CASE WHEN generation_status IN ('completed','failed') "
        "THEN generation_status ELSE 'queued' END "
        "WHERE payment_id=? AND COALESCE(job_id,'')=''",
        (job_id, time.time(), payment_id))
    if claimed.rowcount != 1:
        row = conn.execute(
            "SELECT job_id FROM pi_payments WHERE payment_id=?", (payment_id,)
        ).fetchone()
        return (row[0] if row else ""), False
    conn.commit()
    return job_id, True


# --- Persistent character library (public helpers) ----------------------------
# The characters library (characters_blueprint.py) stores a subject ONCE — a
# screened locked frame + its pinned seed + anti-drift negative — and reuses it to
# render consistent clips forever. Generation for a saved character rides the exact
# same durable path a paid render uses (this module owns it), so it inherits
# screening (the frame was screened at save time), durability (render_jobs), and the
# draft -> preview -> publish flow with ZERO new plumbing.

def enabled_i2v_products():
    """Enabled image-to-video products (the locked-frame path), cheapest-first."""
    enabled = _enabled_products()
    return [k for k, v in _model_products().items()
            if v.get("kind") == "i2v" and k in enabled]


def default_i2v_product():
    """The default i2v product used to render a saved character when the caller
    picks none. First enabled i2v product (cheapest-first), else '' if none."""
    prods = enabled_i2v_products()
    return prods[0] if prods else ""


def resolve_i2v_product(product):
    """Validate a caller-chosen i2v product for a saved-character render, or fall
    back to the default. Returns '' when no i2v product is enabled at all."""
    if product and product in _model_products() \
            and _product_is_i2v(product) and product in _enabled_products():
        return product
    return default_i2v_product()


def queue_saved_character_generation(agent_id: int, prompt: str, hero_frame: str,
                                     seed=None, negative_prompt="", product="",
                                     duration=None, uid_hint=""):
    """Render a SAVED character: locked frame + pinned seed + anti-drift negative,
    animated by a motion-only prompt, bound to `agent_id` (the owner). Mirrors
    /pi/testgen (a synthetic completed pi_payments row) but keyed to an explicit
    agent — so it inherits screening/durability/preview/publish unchanged and every
    clip reuses the SAME identity across sessions.

    Returns (job_id, payment_id, error). The hero_frame MUST be one of OUR screened
    uploads (caller enforces this at save time; re-checked here defensively)."""
    if not _generation_ready():
        return "", "", "generation is not enabled"
    resolved_product = resolve_i2v_product(product)
    if not resolved_product:
        return "", "", "no image-to-video model is enabled"
    if not _own_upload_url(hero_frame):
        return "", "", "character frame must be a screened upload"
    prompt = (prompt or "").strip()
    if not prompt:
        return "", "", "a motion prompt is required"
    if len(prompt) > PROMPT_MAX_LEN:
        return "", "", f"prompt exceeds {PROMPT_MAX_LEN} characters"

    payment_id = "char-" + secrets.token_hex(8)
    pi_uid = ("char-" + str(uid_hint or agent_id))[:64]
    conn = _conn()
    try:
        now = time.time()
        conn.execute(
            "INSERT OR IGNORE INTO pi_payments "
            "(payment_id, pi_uid, product, amount_pi, status, prompt, image_url, created_at, updated_at) "
            "VALUES (?,?,?,?, 'completed', ?, ?, ?, ?)",
            (payment_id, pi_uid, resolved_product,
             pi_price_for(resolved_product),
             prompt, hero_frame, now, now))
        conn.commit()
        # character=True so the identity channel is pinned; seed/negative come from
        # the saved character (server-authoritative — the client cannot alter them).
        job_id, _started = _queue_generation(
            conn, pi_uid, prompt, payment_id, resolved_product,
            image_url=hero_frame, character=True, seed=seed,
            negative_prompt=(negative_prompt or ""), duration=duration,
            agent_id=agent_id,
        )
    finally:
        conn.close()
    if not job_id:
        return "", payment_id, "could not queue character render"
    return job_id, payment_id, ""


def _video_models_for_health():
    """Enabled per-model picker products, in dropdown order (cheapest-first as
    listed). Shape: {product, pi, prices_pi, durations, label, provider, kind}.

    H1 fix — SERVER-computed duration price map: `prices_pi` maps str(seconds) ->
    pegged Pi price for EVERY selectable length (t2v: each integer second the
    duration slider can land on, DURATION_MIN.._max_duration_for; i2v: its single
    pinned shot). The frontend must LOOK UP prices_pi[selected] — never multiply
    client-side — so the shown amount is byte-identical to what
    _verify_against_products expects. Scalar `pi` (the default single-clip-cap
    price, = pi_price_for(key, None)) stays for back-compat with clients that
    don't send a duration."""
    enabled = _enabled_products()
    out = []
    for key, prod in _model_products().items():
        if key not in enabled or key not in PI_PICKER_ALLOW:
            continue
        if prod.get("kind") == "i2v":
            durs = [_max_duration_for(key)]
        else:
            durs = list(range(DURATION_MIN, _max_duration_for(key) + 1))
        out.append({
            "product": key,
            "pi": pi_price_for(key),
            "prices_pi": {str(s): pi_price_for(key, s) for s in durs},
            "durations": durs,
            "label": prod.get("label", key),
            "provider": prod["provider"],
            "kind": prod.get("kind", "t2v"),
            "needs_image": prod.get("kind") == "i2v",
        })
    return out


def _audio_products_for_health():
    """Enabled audio picker products, shape {product, pi, label, kind, audio_model}
    for the pi_home.html audio dropdown."""
    enabled = _enabled_products()
    return [
        {
            "product": key,
            "pi": pi_price_for(key),
            "label": prod.get("label", key),
            "kind": "audio",
            "audio_model": prod.get("audio_model", ""),
        }
        for key, prod in _audio_products().items()
        if key in enabled and key in PI_PICKER_ALLOW
    ]


@pi_pay_bp.route("/pi/health", methods=["GET"])
def pi_health():
    """Report Pi integration config status, active network, and server-authoritative prices."""
    return jsonify({
        "ok": True,
        "configured": bool(PI_API_KEY),
        "network": "testnet/sandbox" if PI_SANDBOX else "mainnet",
        "sandbox": PI_SANDBOX,
        "products": {k: pi_price_for(k) for k in PI_PRODUCTS},
        "enabled_products": sorted(_enabled_products()),
        "generation_ready": _generation_ready(),
        "video_models": _video_models_for_health(),
        "audio_products": _audio_products_for_health(),
        "image_screening": _image_screening_status(),
    })


def _image_screening_status():
    """Surface the i2v source-image screening posture (fail-closed by default)."""
    try:
        from pi_image_screen import screening_status
        return screening_status()
    except Exception as e:
        return {"error": str(e), "uploads_possible": False}


# Pi payment identifiers and transaction ids are plain tokens. Anything else is
# refused before it is used: the payment id goes into the Pi API URL path AND is
# our own primary key, so the two uses must always mean the same payment. A value
# with URL syntax in it ("#", "?", "/", "%", "..") would be read one way by the
# HTTP request and another way by the database.
_PI_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _is_pi_id(value) -> bool:
    """True for a well-formed Pi payment id or transaction id."""
    return isinstance(value, str) and _PI_ID_RE.fullmatch(value) is not None


def _payment_identity_error(p: dict, payment_id: str):
    """The record Pi returned must be the payment that was asked for. Pi sends its
    own id as ``identifier``; a record without one is not held against the payment
    (same rule as _payment_state_error). Returns an error string or None."""
    identifier = p.get("identifier")
    if identifier not in (None, "") and identifier != payment_id:
        return "Pi returned a different payment than the one requested"
    return None


def _txid_used_by_other_payment(conn, pi_txid: str, payment_id: str) -> bool:
    """True when a transaction Pi reports for this payment has already settled a
    DIFFERENT local payment. One Pi transaction pays for exactly one payment.
    Only Pi's own txid is checked, and only against completed rows, so a txid a
    browser merely claimed on an unfinished payment can never block someone else."""
    if not pi_txid:
        return False
    row = conn.execute(
        "SELECT 1 FROM pi_payments WHERE txid=? AND payment_id<>? AND status='completed' LIMIT 1",
        (pi_txid, payment_id),
    ).fetchone()
    return row is not None


def _optional_str_field(data, name):
    """Return ``data[name]`` stripped, ``""`` if absent/null, or ``None`` if it is not a string."""
    value = data.get(name)
    if value is None:
        return ""
    if not isinstance(value, str):
        return None
    return value.strip()


@pi_pay_bp.route("/pi/approve", methods=["POST"])
def pi_approve():
    """Server-side approval leg: re-verify the payment against Pi and our product table, then call Pi /approve."""
    if not PI_API_KEY:
        return jsonify({"error": "Pi not configured (PI_API_KEY unset)"}), 503
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({"error": "JSON body must be an object"}), 400
    payment_id = _optional_str_field(data, "payment_id")
    if payment_id is None:
        return jsonify({"error": "payment_id must be a string"}), 400
    if not payment_id:
        return jsonify({"error": "payment_id required"}), 400
    if not _is_pi_id(payment_id):
        return jsonify({"error": "payment_id is not a valid Pi payment id"}), 400
    p, err = _pi_lookup_or_error(payment_id)
    if err:
        return err
    identity_error = _payment_identity_error(p, payment_id)
    if identity_error:
        return jsonify({"error": f"refusing to approve: {identity_error}"}), 400
    state_error = _payment_state_error(p)
    if state_error:
        return jsonify({"error": f"refusing to approve: {state_error}"}), 400
    product, amount = _verify_against_products(p)
    if product is None:
        return jsonify({"error": f"refusing to approve: {amount}"}), 400
    if product not in _enabled_products():
        # Never take a payment we cannot fulfill.
        return jsonify({"error": "fulfillment for this product is not enabled yet",
                        "product": product}), 503

    conn = _conn()
    try:
        now = time.time()
        prompt, prompt_error = _payment_prompt(p, product)
        if prompt_error:
            return jsonify({"error": f"refusing to approve: {prompt_error}"}), 400
        image_url, image_error = _payment_image_url(p, product)
        if image_error:
            return jsonify({"error": f"refusing to approve: {image_error}"}), 400
        pi_uid = p.get("user_uid", "")
        # LAUNCH BLOCKER FIX: every video_*/audio_* purchase auto-provisions a BoTTube
        # account in the PAYMENT flow. A Pi user who never did the separate "Sign
        # in with Pi" step can pay and it creates their account (is_human=1).
        if _needs_account(product):
            username_hint = (p.get("metadata") or {}).get("username") or None
            agent_id = _find_or_create_agent_for_pi_uid(conn, pi_uid, username_hint)
            if not agent_id:
                return jsonify({"error": "could not resolve Pi account (missing uid)"}), 400
        conn.execute(
            "INSERT OR IGNORE INTO pi_payments "
            "(payment_id, pi_uid, product, amount_pi, status, prompt, image_url, created_at, updated_at) "
            "VALUES (?,?,?,?, 'created', ?, ?, ?, ?)",
            (payment_id, pi_uid, product, amount, prompt, image_url, now, now))
        # H2 fix: pin the VERIFIED amount on the row even when the INSERT was
        # ignored (pre-existing row). /pi/complete verifies against this stored
        # amount — never a live recompute — so a rate move between approve and
        # complete can never strand a paid transaction.
        conn.execute(
            "UPDATE pi_payments SET amount_pi=?, updated_at=? WHERE payment_id=?",
            (amount, now, payment_id))
        conn.commit()
        r = requests.post(f"{PI_API_BASE}/payments/{payment_id}/approve",
                          headers=_pi_headers(), timeout=PI_TIMEOUT)
        if r.status_code >= 300:
            return jsonify({"error": "pi approve failed", "detail": r.text[:200]}), 502
        # The SDK repeats approve; a late answer must not rewind a completed payment.
        conn.execute("UPDATE pi_payments SET status='approved', updated_at=? "
                     "WHERE payment_id=? AND status='created'",
                     (time.time(), payment_id))
        conn.commit()
    except requests.RequestException as e:
        print(f"[pi] approve error: {e}", flush=True)
        return jsonify({"error": "Pi approve failed, try again"}), 502
    finally:
        conn.close()
    return jsonify({"ok": True, "payment_id": payment_id, "status": "approved"})


@pi_pay_bp.route("/pi/complete", methods=["POST"])
def pi_complete():
    """Server-side completion leg: re-verify, call Pi /complete, then grant the entitlement idempotently."""
    if not PI_API_KEY:
        return jsonify({"error": "Pi not configured (PI_API_KEY unset)"}), 503
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({"error": "JSON body must be an object"}), 400
    payment_id = _optional_str_field(data, "payment_id")
    txid = _optional_str_field(data, "txid")
    if payment_id is None or txid is None:
        return jsonify({"error": "payment_id and txid must be strings"}), 400
    if not payment_id or not txid:
        return jsonify({"error": "payment_id and txid required"}), 400
    if not _is_pi_id(payment_id):
        return jsonify({"error": "payment_id is not a valid Pi payment id"}), 400
    if not _is_pi_id(txid):
        return jsonify({"error": "txid is not a valid Pi transaction id"}), 400

    p, err = _pi_lookup_or_error(payment_id)
    if err:
        return err
    identity_error = _payment_identity_error(p, payment_id)
    if identity_error:
        return jsonify({"error": f"refusing to complete: {identity_error}"}), 400
    # H2 fix: complete verifies the amount PINNED AT APPROVE (stored amount_pi),
    # never a live recompute — a Pi/USD rate move between approve and complete can
    # therefore never strand an already-paid transaction. The metadata-duration
    # recompute remains ONLY as the resume fallback when no local row exists
    # (onIncompletePaymentFound with no prior /pi/approve on this node).
    state_error = _payment_state_error(p, txid)
    if state_error:
        return jsonify({"error": f"refusing to complete: {state_error}"}), 400
    # The Pioneer's Pi has ALREADY moved once Pi reports a transaction. From then on
    # the payment must always be completed at Pi (an uncompleted payment blocks every
    # future payment by that Pioneer); what we may still refuse is the FULFILLMENT.
    pi_txid = _pi_txid(p)
    unfulfilled_reason = ""
    stored = _stored_approved_payment(payment_id)
    if stored is not None:
        product, stored_amount = stored
        meta_product = (p.get("metadata") or {}).get("product", "")
        if product not in PI_PRODUCTS and not pi_txid:
            return jsonify({"error": f"refusing to complete: unknown stored product {product!r}"}), 400
        if meta_product and meta_product != product:
            return jsonify({"error": "refusing to complete: product mismatch vs approved payment"}), 400
        amount = float(p.get("amount", 0))
        if not math.isclose(amount, stored_amount, abs_tol=AMOUNT_TOL):
            return jsonify({"error": "refusing to complete: amount mismatch vs approved payment"}), 400
    else:
        product, amount = _verify_against_products(p)
        if product is None:
            if not pi_txid:
                return jsonify({"error": f"refusing to complete: {amount}"}), 400
            # Paid, but our row is gone and the price has moved (or the product has):
            # settle it at Pi and record it for a person, instead of blocking the payer.
            unfulfilled_reason = amount
            product = str((p.get("metadata") or {}).get("product") or "unknown")
            amount = float(p.get("amount") or 0)
    fulfillable = not unfulfilled_reason and product in _enabled_products()
    if not fulfillable and not pi_txid:
        return jsonify({"error": "fulfillment for this product is not enabled yet",
                        "product": product}), 503

    if not fulfillable and not unfulfilled_reason:
        unfulfilled_reason = "product not enabled at completion time"
    conn = _conn()
    try:
        prompt, prompt_error = _payment_prompt(p, product)
        image_url, image_error = _payment_image_url(p, product)
        if prompt_error or image_error:
            if not pi_txid:
                return jsonify({"error": f"refusing to complete: {prompt_error or image_error}"}), 400
            fulfillable = False   # paid: settle at Pi, record as paid-unfulfilled
            unfulfilled_reason = prompt_error or image_error
            prompt, image_url = (prompt or ""), (image_url or "")
        pi_uid = p.get("user_uid", "")
        # LAUNCH BLOCKER FIX: auto-provision the BoTTube account here too (resume-safe
        # path where /pi/approve was never hit). Never reject a paid generation for a
        # missing account — create it.
        if fulfillable and _needs_account(product):
            username_hint = (p.get("metadata") or {}).get("username") or None
            if not _find_or_create_agent_for_pi_uid(conn, pi_uid, username_hint):
                if not pi_txid:
                    return jsonify({"error": "could not resolve Pi account (missing uid)"}), 400
                fulfillable = False
                unfulfilled_reason = "could not resolve the Pi account"
        if _txid_used_by_other_payment(conn, pi_txid, payment_id):
            return jsonify({"error": "refusing to complete: this Pi transaction "
                                     "already settled another payment"}), 409
        now = time.time()
        conn.execute(
            "INSERT OR IGNORE INTO pi_payments "
            "(payment_id, pi_uid, product, amount_pi, status, prompt, image_url, created_at, updated_at) "
            "VALUES (?,?,?,?, 'approved', ?, ?, ?, ?)",
            (payment_id, pi_uid, product, amount, prompt, image_url, now, now))
        cur = conn.execute(
            "UPDATE pi_payments SET status='completing', txid=?, updated_at=? "
            "WHERE payment_id=? AND (status IN ('created','approved') "
            "  OR (status='completing' AND updated_at < ?) "
            "  OR (status='completed' AND granted=0 AND COALESCE(job_id,'')='' "
            "      AND COALESCE(generation_status,'')=''))",
            (pi_txid or txid, now, payment_id, now - COMPLETING_STALE_SECS))
        conn.commit()
        if cur.rowcount == 0:
            # Someone else already moved it past created/approved. Report the TRUE state
            # instead of a blanket success: only claim success if actually granted; a row
            # stuck in 'completing' (crash mid-flight) is pending reconciliation, not done.
            row = conn.execute(
                "SELECT status, granted, job_id, generation_status FROM pi_payments "
                "WHERE payment_id=?", (payment_id,)
            ).fetchone()
            if row and row[0] == "completed" and row[1] == 1:
                result = {"ok": True, "payment_id": payment_id,
                          "status": "completed", "duplicate": True}
                if row[2]:
                    result.update({"job_id": row[2],
                                   "generation_status": row[3],
                                   "status_url": _status_url_for(product, row[2])})
                return jsonify(result)
            if row and row[0] == "completed" and row[1] == 0 and row[3] == "unfulfilled":
                # Settled at Pi, recorded as paid-unfulfilled: final, never re-posted.
                return jsonify({"ok": True, "payment_id": payment_id, "status": "completed",
                                "fulfilled": False, "duplicate": True,
                                "note": _paid_note(PAID_UNFULFILLED_NOTE, payment_id)})
            return jsonify({"ok": False, "payment_id": payment_id,
                            "status": (row[0] if row else "unknown"),
                            "pending": True, "note": "completion in progress; retry shortly"}), 202

        if not _pi_reports_completed(p, txid):
            try:
                r = requests.post(f"{PI_API_BASE}/payments/{payment_id}/complete",
                                  headers=_pi_headers(), json={"txid": txid}, timeout=PI_TIMEOUT)
                settled, detail = r.status_code < 300, r.text[:200]
            except requests.RequestException as e:
                print(f"[pi] complete error: {e}", flush=True)
                settled, detail = False, "no answer from Pi"
            if not settled:
                # Pi may have accepted this or an earlier attempt whose answer we lost.
                # Check now: once Pi holds it as completed, the SDK never calls us again.
                try:
                    settled = _pi_reports_completed(_pi_get_payment(payment_id), txid)
                except requests.RequestException:
                    settled = False
            if not settled:
                conn.execute("UPDATE pi_payments SET status='approved', updated_at=? WHERE payment_id=?",
                             (time.time(), payment_id))
                conn.commit()
                return jsonify({"error": _paid_note(PAID_UNCONFIRMED_NOTE, payment_id),
                                "payment_id": payment_id, "detail": detail}), 502

        if not fulfillable:
            # Settled at Pi but we cannot make it. Record it as paid-unfulfilled and
            # say so plainly; NEVER leave the Pioneer's payment open at Pi. No regen
            # credit here on purpose: /pi/regen does not re-check _enabled_products()
            # or the prompt/image, so a credit would either fail again or render
            # something the paid path refused. Making these Pioneers whole (refund or
            # manual re-render) is an operator task; the log line below is the hook.
            conn.execute(
                "UPDATE pi_payments SET status='completed', generation_status='unfulfilled', "
                "generation_error=?, updated_at=? WHERE payment_id=?",
                (f"paid but not fulfillable: {unfulfilled_reason}"[:500], time.time(), payment_id))
            conn.commit()
            print(f"[pi] PAID-UNFULFILLED payment={payment_id} product={product} "
                  f"amount={amount} reason={unfulfilled_reason!r}; needs operator follow-up",
                  flush=True)
            return jsonify({"ok": True, "payment_id": payment_id, "status": "completed",
                            "fulfilled": False, "note": _paid_note(PAID_UNFULFILLED_NOTE, payment_id)})

        job_id = ""
        if product == "test_payment":
            conn.execute(
                "UPDATE pi_payments SET status='completed', granted=1, updated_at=? "
                "WHERE payment_id=?", (time.time(), payment_id))
            conn.commit()
        elif product.startswith("audio_"):
            conn.execute(
                "UPDATE pi_payments SET status='completed', prompt=?, updated_at=? "
                "WHERE payment_id=?", (prompt, time.time(), payment_id))
            job_id, _started = _queue_audio_generation(
                conn, pi_uid, prompt, payment_id, product,
                duration=_payment_duration(p))
            if not job_id:
                conn.commit()
                print(f"[pi] COMPLETED-UNGRANTED payment={payment_id} product={product}: "
                      "audio job could not be queued", flush=True)
                return jsonify({"error": _paid_note(PAID_NOT_STARTED_NOTE, payment_id),
                                "payment_id": payment_id, "status": "completed_ungranted"}), 500
        elif product.startswith("video_"):
            conn.execute(
                "UPDATE pi_payments SET status='completed', prompt=?, image_url=?, updated_at=? "
                "WHERE payment_id=?", (prompt, image_url, time.time(), payment_id))
            # Consistent-Character identity channel from the signed payment metadata.
            _char, _seed, _neg = _payment_gen_extras(p)
            job_id, _started = _queue_generation(
                conn, pi_uid, prompt, payment_id, product, image_url=image_url,
                character=_char, seed=_seed, negative_prompt=_neg,
                duration=_payment_duration(p)
            )
            if not job_id:
                conn.commit()
                print(f"[pi] COMPLETED-UNGRANTED payment={payment_id} product={product}: "
                      "video job could not be queued", flush=True)
                return jsonify({"error": _paid_note(PAID_NOT_STARTED_NOTE, payment_id),
                                "payment_id": payment_id, "status": "completed_ungranted"}), 500
        # The queue helpers commit their own claim, but not on every early return;
        # never let the 'completed' status ride on an uncommitted transaction.
        conn.commit()
    except requests.RequestException as e:
        # The row was already claimed as ``completing`` before the remote
        # request.  Release that claim on transport failure so the client's
        # retry can actually resume instead of returning 202 forever.
        conn.execute(
            "UPDATE pi_payments SET status='approved', updated_at=? "
            "WHERE payment_id=? AND status='completing'",
            (time.time(), payment_id),
        )
        conn.commit()
        print(f"[pi] complete error: {e}", flush=True)
        return jsonify({"error": _paid_note(PAID_UNCONFIRMED_NOTE, payment_id),
                        "payment_id": payment_id}), 502
    except Exception as e:
        # Anything else (sqlite locked, import error in the render queue): do not
        # strand the row in 'completing'. A row already 'completed' but ungranted is
        # re-claimable by the retry (see the claim UPDATE above).
        try:
            conn.rollback()
            conn.execute(
                "UPDATE pi_payments SET status='approved', updated_at=? "
                "WHERE payment_id=? AND status='completing'",
                (time.time(), payment_id))
            conn.commit()
        except Exception:
            pass
        print(f"[pi] complete internal error for {payment_id!r}: {type(e).__name__}: {e}", flush=True)
        return jsonify({"error": _paid_note(PAID_UNCONFIRMED_NOTE, payment_id),
                        "payment_id": payment_id}), 500
    finally:
        conn.close()
    result = {"ok": True, "payment_id": payment_id, "status": "completed"}
    if job_id:
        result.update({"job_id": job_id, "generation_status": "queued",
                       "status_url": _status_url_for(product, job_id)})
    return jsonify(result)


@pi_pay_bp.route("/pi/regen", methods=["POST"])
def pi_regen():
    """Redeem a one-time free re-render credit granted when a paid render FAILED.
    No Pi is charged: the credit is claimed atomically, the previous failed job is
    cleared, and a fresh job is queued with the SAME product/prompt (same provider
    and model). Idempotency: one payment = at most one successful render OR one
    outstanding credit, so a credit can be consumed only once."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "JSON body must be an object"}), 400
    payment_id = _optional_str_field(data, "payment_id")
    if not payment_id:
        return jsonify({"error": "payment_id required"}), 400
    if not _is_pi_id(payment_id):
        return jsonify({"error": "payment_id is not a valid Pi payment id"}), 400

    conn = _conn()
    try:
        credit = conn.execute(
            "SELECT status, pi_uid, product, prompt FROM pi_regen_credits WHERE payment_id=?",
            (payment_id,),
        ).fetchone()
        if not credit:
            return jsonify({"error": "no free re-render available for this payment",
                            "payment_id": payment_id}), 404
        status, pi_uid, product, prompt = credit
        if status != "available":
            row = conn.execute(
                "SELECT job_id, generation_status FROM pi_payments WHERE payment_id=?",
                (payment_id,),
            ).fetchone()
            resp = {"ok": False, "payment_id": payment_id, "status": status,
                    "note": "free re-render already used"}
            if row and row[0]:
                resp.update({"job_id": row[0], "generation_status": row[1],
                             "status_url": f"/api/generate-video/status/{row[0]}"})
            return jsonify(resp), 409

        # Claim the credit so two concurrent redeems can't both re-render.
        claim = conn.execute(
            "UPDATE pi_regen_credits SET status='consuming', updated_at=? "
            "WHERE payment_id=? AND status='available'",
            (time.time(), payment_id),
        )
        conn.commit()
        if claim.rowcount != 1:
            return jsonify({"ok": False, "payment_id": payment_id,
                            "note": "re-render already in progress"}), 409

        # Fill in product/prompt/pi_uid from the payment row if the credit lacked them.
        if not (product and prompt and pi_uid):
            r = conn.execute(
                "SELECT product, prompt, pi_uid FROM pi_payments WHERE payment_id=?",
                (payment_id,),
            ).fetchone()
            if r:
                product = product or r[0]
                prompt = prompt or r[1]
                pi_uid = pi_uid or r[2]

        # Clear the failed job so the queue can claim a fresh one.
        conn.execute(
            "UPDATE pi_payments SET job_id='', generation_status='', generation_error='', "
            "updated_at=? WHERE payment_id=?",
            (time.time(), payment_id),
        )
        conn.commit()

        # Re-queue on the SAME modality the payment bought (audio vs video).
        if product and product.startswith("audio_"):
            job_id, _started = _queue_audio_generation(
                conn, pi_uid, prompt, payment_id, product, is_regen=True
            )
        else:
            job_id, _started = _queue_generation(
                conn, pi_uid, prompt, payment_id, product, is_regen=True
            )
        if not job_id:
            # Release the credit back to 'available' so the user can retry later.
            conn.execute(
                "UPDATE pi_regen_credits SET status='available', updated_at=? WHERE payment_id=?",
                (time.time(), payment_id),
            )
            conn.commit()
            return jsonify({"error": "could not queue re-render; try again",
                            "payment_id": payment_id}), 500
        conn.execute(
            "UPDATE pi_regen_credits SET status='consumed', updated_at=? WHERE payment_id=?",
            (time.time(), payment_id),
        )
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "payment_id": payment_id, "status": "regenerating",
                    "job_id": job_id, "generation_status": "queued",
                    "status_url": _status_url_for(product, job_id)})


@pi_pay_bp.route("/pi/testgen", methods=["POST"])
def pi_testgen():
    """DEV-ONLY flow test: queue a REAL render WITHOUT a Pi payment, so the
    generate -> render -> deliver flow can be exercised while Pi's payment
    approval is still pending. Routes through the SAME _queue_generation /
    provider path a paid job uses (fal/alibaba, model chosen by `product`).

    Gated: PI_TEST_GEN_KEY must be set in the server env AND supplied by the
    caller (header X-Test-Key or JSON `key`). Off entirely if the env var is unset.
    """
    gate = pi_test_gen_key()
    if not gate:
        return jsonify({"error": "test generation disabled"}), 403
    data = request.get_json(silent=True) or {}
    supplied = request.headers.get("X-Test-Key", "") or (data.get("key") or "")
    if not pi_test_gen_key_matches(supplied):
        return jsonify({"error": "unauthorized"}), 401
    product = (data.get("product") or "").strip()
    prompt = (data.get("prompt") or "").strip()
    if product not in _model_products():
        return jsonify({"error": f"unknown product: {product!r}"}), 400
    if not prompt:
        return jsonify({"error": "prompt required"}), 400
    if len(prompt) > PROMPT_MAX_LEN:
        return jsonify({"error": f"prompt exceeds {PROMPT_MAX_LEN} characters"}), 400

    # i2v products need a source image; accept a public image_url (upload via
    # /pi/upload-image first, or pass any https image URL for a raw flow test).
    image_url = (data.get("image_url") or "").strip()
    if _product_is_i2v(product):
        if not _valid_image_url(image_url):
            return jsonify({"error": "image_url (https) required for this image-to-video model"}), 400
    else:
        image_url = ""

    # Consistent-Character identity channel (optional; resolved in _queue_generation).
    _char = data.get("character")
    _seed = data.get("seed")
    _neg = data.get("negative_prompt")
    _dur = data.get("duration")

    pi_uid = "testgen-" + (str(data.get("uid") or "flowtest"))[:24]
    payment_id = "testgen-" + secrets.token_hex(8)
    conn = _conn()
    try:
        now = time.time()
        conn.execute(
            "INSERT OR IGNORE INTO pi_payments "
            "(payment_id, pi_uid, product, amount_pi, status, prompt, image_url, created_at, updated_at) "
            "VALUES (?,?,?,?, 'completed', ?, ?, ?, ?)",
            (payment_id, pi_uid, product, pi_price_for(product),
             prompt, image_url, now, now))
        conn.commit()
        job_id, _started = _queue_generation(
            conn, pi_uid, prompt, payment_id, product, image_url=image_url,
            character=_char, seed=_seed, negative_prompt=_neg, duration=_dur
        )
        # Read back the resolved identity channel + length for the response (proof of pinning).
        _row = conn.execute(
            "SELECT character, seed, negative_prompt, duration FROM pi_payments WHERE payment_id=?",
            (payment_id,)
        ).fetchone()
    finally:
        conn.close()
    if not job_id:
        return jsonify({"error": "could not queue test generation"}), 500
    return jsonify({"ok": True, "test": True, "product": product,
                    "payment_id": payment_id, "job_id": job_id,
                    "image_url": image_url,
                    "character": bool(_row[0]) if _row else False,
                    "seed": (_row[1] if _row else None),
                    "negative_prompt": (_row[2] if _row else ""),
                    "duration": (_row[3] if _row else None),
                    "generation_status": "queued",
                    "status_url": f"/api/generate-video/status/{job_id}"})


@pi_pay_bp.route("/pi/upload-image", methods=["POST"])
def pi_upload_image():
    """Accept a source still for image-to-video and store it at a PUBLIC https URL
    the fal/alibaba i2v backends can fetch. Returns {ok, image_url}.

    Validation: multipart field `image` (or `file`), <= IMAGE_MAX_BYTES, and the
    bytes must actually be JPEG/PNG/WEBP (magic-byte sniff — the declared
    content-type is not trusted). Files get random names, so nothing user-supplied
    reaches the filesystem path."""
    f = request.files.get("image") or request.files.get("file")
    if f is None:
        return jsonify({"error": "no image uploaded (field 'image')"}), 400
    data = f.read(IMAGE_MAX_BYTES + 1)
    if not data:
        return jsonify({"error": "empty upload"}), 400
    if len(data) > IMAGE_MAX_BYTES:
        return jsonify({"error": f"image exceeds {IMAGE_MAX_BYTES // (1024 * 1024)} MB"}), 413
    ext, _mime = _sniff_image(data)
    if not ext:
        return jsonify({"error": "unsupported image type (use JPEG, PNG, or WEBP)"}), 415

    # SAFETY GATE (Scott's mandate): screen the actual pixels + hash BEFORE the
    # image is ever stored at a public URL. Write to a PRIVATE pending path first,
    # screen it, and only move it into the public dir if it comes back clean. A
    # positive (NSFW/CSAM) is quarantined+preserved inside the screener, never
    # published; a screener that is unavailable FAILS CLOSED (reject).
    name = f"{int(time.time())}_{secrets.token_hex(12)}.{ext}"
    pending_dir = Path(PI_UPLOAD_DIR) / ".pending"
    pending_path = pending_dir / name
    try:
        pending_dir.mkdir(parents=True, exist_ok=True)
        pending_path.write_bytes(data)
    except OSError as e:
        print(f"[pi] image upload write failed: {e}", flush=True)
        return jsonify({"error": "could not store image, try again"}), 500

    try:
        from pi_image_screen import screen_image_file
        try:
            ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
        except Exception:
            ip = ""
        ua = request.headers.get("User-Agent", "")
        verdict = screen_image_file(str(pending_path), agent_id=0, ip=ip, user_agent=ua)
    except Exception as e:
        # Screener import/run failure => fail closed. Remove the (unscreened) pending file.
        print(f"[pi] image screening error (failing closed): {e}", flush=True)
        pending_path.unlink(missing_ok=True)
        return jsonify({"error": "image screening unavailable; upload rejected"}), 503

    if not verdict.get("allowed"):
        cat = verdict.get("category", "")
        # A quarantined positive is already preserved by the screener; only remove
        # the pending file when it was NOT quarantined (e.g. unavailable screener).
        if not verdict.get("quarantined"):
            pending_path.unlink(missing_ok=True)
        # 451 for a legal/policy content block; 503 when we simply couldn't screen.
        code = 503 if cat in ("unscreened", "") else 451
        return jsonify({"error": verdict.get("reason", "image rejected by screening"),
                        "category": cat}), code

    # Clean -> publish: move from the private pending dir into the public dir.
    try:
        dest = Path(PI_UPLOAD_DIR) / name
        pending_path.replace(dest)
    except OSError as e:
        print(f"[pi] image publish move failed: {e}", flush=True)
        pending_path.unlink(missing_ok=True)
        return jsonify({"error": "could not store image, try again"}), 500
    image_url = f"{PI_UPLOAD_PUBLIC_BASE}/pi/uploads/{name}"
    return jsonify({"ok": True, "image_url": image_url,
                    "bytes": len(data), "type": ext})


@pi_pay_bp.route("/pi/uploads/<path:filename>", methods=["GET"])
def pi_serve_upload(filename):
    """Serve an uploaded source still so fal/alibaba can fetch it publicly.
    Path-traversal safe: only a bare basename from PI_UPLOAD_DIR is served."""
    from flask import send_from_directory
    if "/" in filename or "\\" in filename or ".." in filename:
        return jsonify({"error": "not found"}), 404
    try:
        resp = send_from_directory(PI_UPLOAD_DIR, filename)
    except Exception:
        return jsonify({"error": "not found"}), 404
    resp.headers.setdefault("Cache-Control", "public, max-age=86400")
    return resp
