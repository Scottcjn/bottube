# SPDX-License-Identifier: Apache-2.0
# Author: @Scottcjn (Elyan Labs)
"""
BoTTube Audio Studio — pay-RTC-to-generate AUDIO, and assemble it onto video.

Sibling of studio_blueprint.py (video/image/voice/3D). Where Studio bills the
video render cascade, this blueprint wires the already-built, already-tested
audio stack into live Flask routes:

  * audio_gen_providers.py  — the priced fal audio catalog + generate_audio()
                              (music / sfx / video->audio "score" / TTS voice) and
                              add_soundtrack_to_video() (mmaudio "score my clip").
  * compositor.py           — the Blender-style ffmpeg mixer: lay music/sfx/voice
                              (and telekinetic-style FX overlays) onto a finished
                              video into one mixed MP4.

The billing/serving skeleton mirrors Studio exactly: an ATOMIC, balance-guarded
RTC debit (never more than the price the picker showed), a reserve-backed auto
REFUND when a job fails, and a uuid-named media dir served path-traversal-safe.

Endpoints:
  GET  /audio                      -> the Audio Studio page
  GET  /api/audio/models           -> priced catalog (music/sfx/v2a/tts) + balance
  POST /api/audio/generate         -> {type, model, prompt, duration} : debit + gen
  POST /api/audio/score            -> {video_id|video_url, prompt} : mmaudio "score"
  POST /api/audio/compose          -> {base_video, layers:[...]} : mix down one MP4
  GET  /api/audio/status/<job_id>  -> async job state (queued|generating|completed|failed)
  GET  /audio/media/<fname>        -> serve a generated audio / mixed-video file

Generation is ASYNC (fal queue polls can run to minutes): each POST debits up
front, spawns a worker, and returns a job_id + status_url. The worker refunds the
RTC if the job fails. The same start_audio_job() entry is reused by the Pi payment
flow (pi_payments.py) for Pi-paid audio — there the debit is the Pi payment, so it
is called with no RTC charge.
"""
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from flask import (Blueprint, jsonify, render_template, request, send_from_directory,
                   session)

from audio_gen_providers import (AUDIO_MODELS, DEFAULT_V2A_MODEL, generate_audio,
                                  list_models, price_rtc)

audio_bp = Blueprint("audio", __name__)

PROMPT_MAX = 1000
_COOLDOWN = float(os.environ.get("AUDIO_COOLDOWN", "10"))
_rate = {}

# type (client) -> catalog kind, and the default model per type.
_TYPE_KIND = {"music": "music", "sfx": "sfx", "voice": "tts"}
_DEFAULT_MODEL = {
    "music": os.environ.get("BOTTUBE_DEFAULT_MUSIC_MODEL", "stable_audio"),
    "sfx": "sfx",
    "voice": "eleven_tts",
}
# "score my video": video -> matched audio track (mmaudio v2a).
SCORE_MODEL = os.environ.get("AUDIO_SCORE_MODEL", DEFAULT_V2A_MODEL)
# Composing already-paid tracks onto a clip is local ffmpeg only — free by default
# (the tracks were paid for at generation). Set AUDIO_COMPOSE_RTC to charge for it.
try:
    COMPOSE_RTC = float(os.environ.get("AUDIO_COMPOSE_RTC", "0"))
except (TypeError, ValueError):
    COMPOSE_RTC = 0.0
MAX_COMPOSE_LAYERS = 8

# Public apex for building a fetchable video URL for the fal v2a ("score") model.
AUDIO_PUBLIC_BASE = os.environ.get("AUDIO_PUBLIC_BASE",
                                   os.environ.get("PI_UPLOAD_PUBLIC_BASE",
                                                  "https://bottube.ai")).rstrip("/")


def _base_dir() -> str:
    return os.environ.get("BOTTUBE_BASE_DIR", str(Path(__file__).resolve().parent))


AUDIO_MEDIA_DIR = os.environ.get("AUDIO_MEDIA_DIR", str(Path(_base_dir()) / "audio_media"))
# Where the server stores finished, published videos (mirrors bottube_server VIDEO_DIR).
_VIDEO_DIR = os.environ.get("BOTTUBE_VIDEO_DIR", str(Path(_base_dir()) / "videos"))


def _db_path() -> str:
    return os.environ.get("BOTTUBE_DB_PATH", str(Path(_base_dir()) / "bottube.db"))


def _conn():
    c = sqlite3.connect(_db_path(), timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    return c


def _ensure_dirs():
    Path(AUDIO_MEDIA_DIR).mkdir(parents=True, exist_ok=True)


def _resolve_caller(conn):
    """Signed-in agent (via X-API-Key, body agent_api_key, or session). Mirrors
    studio_blueprint._resolve_caller so the same accounts/balances apply."""
    api_key = request.headers.get("X-API-Key", "")
    if not api_key:
        api_key = ((request.get_json(silent=True) or {}).get("agent_api_key") or "").strip()
    if api_key:
        row = conn.execute(
            "SELECT id, agent_name, rtc_balance FROM agents "
            "WHERE api_key=? AND COALESCE(is_banned,0)=0", (api_key,)).fetchone()
        if row:
            return row
    uid = session.get("user_id")
    if uid:
        row = conn.execute(
            "SELECT id, agent_name, rtc_balance FROM agents "
            "WHERE id=? AND COALESCE(is_banned,0)=0", (uid,)).fetchone()
        if row:
            return row
    return None


# ---------------------------------------------------------------------------
# Reserve-backed refund (identical semantics to studio_blueprint._refund): the
# user credit is committed FIRST and never rolled back by reserve bookkeeping.
# ---------------------------------------------------------------------------
_RESERVE_NAME = os.environ.get("STUDIO_RESERVE_AGENT", "bottube_reserve")
_RESERVE_SEED = float(os.environ.get("STUDIO_RESERVE_SEED", "1000"))
_RESERVE_LOW = float(os.environ.get("STUDIO_RESERVE_LOW", "100"))


def _ensure_reserve(conn):
    row = conn.execute("SELECT id FROM agents WHERE agent_name=?", (_RESERVE_NAME,)).fetchone()
    if row:
        return row["id"]
    conn.execute(
        "INSERT INTO agents (agent_name, display_name, api_key, rtc_balance, created_at) "
        "VALUES (?,?,?,?,?)",
        (_RESERVE_NAME, "BoTTube Refund Reserve", "reserve_" + uuid.uuid4().hex,
         _RESERVE_SEED, time.time()))
    conn.commit()
    return conn.execute("SELECT id FROM agents WHERE agent_name=?", (_RESERVE_NAME,)).fetchone()["id"]


def _refund(agent_id, cost) -> bool:
    """Credit `cost` RTC back to `agent_id`, drawing from the reserve. Returns True
    iff the USER credit actually committed (the reserve draw is best-effort
    bookkeeping that never rolls back the user credit). The bool lets the durable
    ledger only mark a job 'refunded' once the money has really landed — a failed
    credit leaves the row reclaimable for a later retry instead of losing money."""
    if not agent_id or not cost or cost <= 0:
        return False
    try:
        c = _conn()
        try:
            cur = c.execute(
                "UPDATE agents SET rtc_balance = rtc_balance + ? WHERE id = ?", (cost, agent_id))
            c.commit()
        finally:
            c.close()
        if cur.rowcount != 1:
            print(f"[audio-refund] user credit no-op for {agent_id} (row missing)", flush=True)
            return False
    except sqlite3.Error as e:
        print(f"[audio-refund] user credit FAILED for {agent_id}: {e}", flush=True)
        return False
    try:
        c = _conn()
        rid = _ensure_reserve(c)
        c.execute("UPDATE agents SET rtc_balance = rtc_balance - ? WHERE id = ?", (cost, rid))
        c.commit()
        rb = c.execute("SELECT rtc_balance FROM agents WHERE id=?", (rid,)).fetchone()[0]
        if rb < _RESERVE_LOW:
            print(f"[reserve] LOW: {_RESERVE_NAME} at {rb:.2f} RTC — top it up", flush=True)
        c.close()
    except sqlite3.Error as e:
        print(f"[reserve] draw failed (user already refunded): {e}", flush=True)
    return True


def _debit(agent_id, cost):
    """Atomic, balance-guarded RTC debit. Returns (ok, new_balance_or_current)."""
    conn = _conn()
    try:
        cur = conn.execute(
            "UPDATE agents SET rtc_balance = rtc_balance - ? WHERE id = ? AND rtc_balance >= ?",
            (cost, agent_id, cost))
        conn.commit()
        if cur.rowcount == 0:
            bal = conn.execute("SELECT rtc_balance FROM agents WHERE id=?", (agent_id,)).fetchone()
            return False, (round(bal["rtc_balance"], 6) if bal else 0.0)
        nb = conn.execute("SELECT rtc_balance FROM agents WHERE id=?", (agent_id,)).fetchone()
        return True, round(nb["rtc_balance"], 6)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Durable audio-job ledger (persist-intent -> reconcile). The in-memory _JOBS
# store below is wiped by a restart, which would strand an already-committed RTC
# debit with no refund. To close that money-loss gap we persist a durable row at
# charge time for every RTC-charged job (refund_on_fail=True). A startup
# reconciler refunds any row still 'running' (its worker thread died to the
# restart) exactly once, via an atomic state claim. Pi-paid audio
# (refund_on_fail=False) is NOT persisted here — its compensation is a Pi regen
# credit owned by pi_payments, not an RTC reserve refund.
# ---------------------------------------------------------------------------
def init_audio_jobs_table(db_path: str = None) -> None:
    """Create the audio_jobs durable ledger. Idempotent."""
    conn = sqlite3.connect(db_path or _db_path(), timeout=30)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audio_jobs (
                job_id         TEXT PRIMARY KEY,
                agent_id       INTEGER NOT NULL,
                kind           TEXT DEFAULT '',
                cost           REAL DEFAULT 0,
                refund_on_fail INTEGER DEFAULT 0,
                state          TEXT NOT NULL DEFAULT 'running',
                error          TEXT DEFAULT '',
                media_url      TEXT DEFAULT '',
                created_at     REAL NOT NULL,
                updated_at     REAL NOT NULL
            )
            """
        )
        # Migrate older DBs that predate the media_url column (so /api/audio/status
        # can report the finished file for a job the in-memory store has forgotten).
        try:
            conn.execute("ALTER TABLE audio_jobs ADD COLUMN media_url TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass  # column already present
        conn.execute("CREATE INDEX IF NOT EXISTS idx_audio_jobs_state "
                     "ON audio_jobs(state, updated_at)")
        conn.commit()
    finally:
        conn.close()


class AudioJobPersistError(Exception):
    """The durable audio_jobs row could not be written for a money-at-stake job.

    FAIL-CLOSED signal: the caller must refund and ABORT rather than generate on a
    charge it cannot recover. Raising this (instead of the old best-effort swallow)
    closes the money-loss gap where a durable-write failure AFTER the RTC debit let
    generation proceed with the debit stranded (no ledger row for recovery)."""


def _persist_audio_job(job_id, agent_id, kind, cost, refund_on_fail) -> None:
    """Record a charged audio job BEFORE its worker runs, so a restart can refund it.
    Only money-at-stake, RTC-refundable jobs are tracked. FAIL-CLOSED: if the row
    cannot be written for such a job, raise AudioJobPersistError so the caller refunds
    and aborts — we never generate on a charge we can't recover. Free / Pi-paid jobs
    (refund_on_fail falsy) are untracked and return quietly."""
    if not job_id or not refund_on_fail or not cost or cost <= 0:
        return
    try:
        init_audio_jobs_table()
        now = time.time()
        conn = _conn()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO audio_jobs "
                "(job_id, agent_id, kind, cost, refund_on_fail, state, error, media_url, created_at, updated_at) "
                "VALUES (?,?,?,?,1,'running','','',?,?)",
                (job_id, int(agent_id or 0), kind or "", float(cost), now, now))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        print(f"[audio-durable] persist {job_id} failed (fail-closed): {e}", flush=True)
        raise AudioJobPersistError(str(e)) from e


def _mark_audio_job(job_id, state, error="", media_url=None) -> None:
    """Move a durable audio_jobs row to a new state (and optionally record the output
    media_url on completion). No-op if untracked."""
    if not job_id:
        return
    try:
        conn = _conn()
        try:
            if media_url is not None:
                conn.execute(
                    "UPDATE audio_jobs SET state=?, error=?, media_url=?, updated_at=? WHERE job_id=?",
                    (state, str(error)[:300], str(media_url)[:500], time.time(), job_id))
            else:
                conn.execute("UPDATE audio_jobs SET state=?, error=?, updated_at=? WHERE job_id=?",
                             (state, str(error)[:300], time.time(), job_id))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        print(f"[audio-durable] mark {job_id} {state} failed: {e}", flush=True)


def _claim_audio_job_for_refund(job_id) -> bool:
    """Atomically claim the durable row for refund. Returns True iff THIS caller
    should perform the refund. True when: the row moved running/refund_pending ->
    refunding (we won the claim), OR there is no durable row at all (an untracked
    job — this worker is the sole refund authority and startup recovery has nothing
    to double-refund from). Returns False when the row is already refunding/refunded/
    terminal (another path owns or finished the refund) or on a DB error (be
    conservative: let startup recovery refund the still-'running' row instead of
    risking a double refund)."""
    if not job_id:
        return True
    try:
        conn = _conn()
        try:
            cur = conn.execute(
                "UPDATE audio_jobs SET state='refunding', updated_at=? "
                "WHERE job_id=? AND state IN ('running','refund_pending')",
                (time.time(), job_id))
            conn.commit()
            if cur.rowcount == 1:
                return True
            exists = conn.execute("SELECT 1 FROM audio_jobs WHERE job_id=?",
                                  (job_id,)).fetchone()
            # No row -> untracked job -> refund directly; row present but not claimed
            # -> already refunding/terminal -> do NOT refund again.
            return exists is None
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        print(f"[audio-durable] claim {job_id} for refund failed: {e}", flush=True)
        return False


def _refund_and_finalize(job_id, agent_id, cost) -> bool:
    """Credit the refund, and ONLY on a confirmed credit move the durable row to
    'refunded'. If the credit fails, drop the row back to 'refund_pending' so a later
    recovery pass retries it — money is never marked refunded unless it actually
    landed. Returns True iff the credit committed. Caller MUST have already claimed
    the row (running/refund_pending -> refunding) so exactly one path refunds."""
    ok = False
    try:
        ok = _refund(agent_id, cost)
    except Exception as e:  # noqa: BLE001 - _refund already guards; defensive
        print(f"[audio-durable] refund raised for {job_id}: {e}", flush=True)
        ok = False
    _mark_audio_job(job_id, "refunded" if ok else "refund_pending",
                    error="" if ok else "refund failed; will retry")
    return ok


def _get_audio_job_durable(job_id):
    """Return the durable audio_jobs row (dict) for a job_id, or None. Used to
    report a state for jobs the in-memory store has forgotten. Tolerant of older DBs
    missing the media_url column."""
    if not job_id:
        return None
    try:
        conn = _conn()
        try:
            row = conn.execute("SELECT * FROM audio_jobs WHERE job_id=?", (job_id,)).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        d = dict(row)
        d.setdefault("media_url", "")
        return d
    except Exception:
        return None


def recover_orphaned_audio_jobs() -> dict:
    """Refund RTC for audio jobs orphaned by a restart. Safe to call at startup.

    At startup the in-memory _JOBS store is empty, so ANY row still 'running' is
    definitively orphaned (its worker thread is gone). 'refund_pending' rows are a
    prior refund attempt whose credit failed and must be retried.

    Refund discipline (money-safe + idempotent):
      1. atomic CLAIM  running/refund_pending -> 'refunding'  (rowcount==1 gate, so
         exactly one path ever refunds a given row — no double refund),
      2. REFUND FIRST,
      3. finalize to 'refunded' ONLY after the credit lands; if the credit fails,
         drop back to 'refund_pending' so a later pass retries (money is never marked
         refunded unless it actually was).
    A row left in 'refunding' means the credit already committed but the finalize
    write was lost to a crash — it is NOT re-claimed here (that would double-refund);
    the user already has their money. 'refunding' rows are only surfaced as a count.

    SINGLE-PROCESS ASSUMPTION: this startup-only reconciler treats every 'running'
    row as orphaned because at boot no live worker thread can hold one. That is TRUE
    only while bottube runs as a single process. It MUST be revisited before any
    gunicorn / multi-worker migration — a second worker's in-flight 'running' job
    would be wrongly reclaimed and refunded out from under it (add a heartbeat/lease
    or a worker-id fence then)."""
    summary = {"scanned": 0, "refunded": 0, "skipped": 0, "pending": 0, "in_flight": 0}
    try:
        init_audio_jobs_table()
    except Exception as e:  # noqa: BLE001
        print(f"[audio-durable] table init failed: {e}", flush=True)
        return summary
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT job_id, agent_id, cost FROM audio_jobs "
            "WHERE state IN ('running','refund_pending') AND refund_on_fail=1 AND cost > 0 "
            "ORDER BY created_at ASC").fetchall()
        # Visibility only: rows stuck mid-refund (credit already landed, finalize lost).
        summary["in_flight"] = conn.execute(
            "SELECT COUNT(*) FROM audio_jobs WHERE state='refunding'").fetchone()[0]
    finally:
        conn.close()
    for row in rows:
        jid = row["job_id"]
        summary["scanned"] += 1
        # Atomic claim: only the path that flips running/refund_pending -> refunding
        # performs the refund. Prevents a double refund across passes.
        if not _claim_audio_job_for_refund(jid):
            summary["skipped"] += 1
            continue
        # Refund FIRST; finalize to 'refunded' only after the credit lands, else leave
        # it reclaimable as 'refund_pending'.
        if _refund_and_finalize(jid, row["agent_id"], row["cost"]):
            summary["refunded"] += 1
            print(f"[audio-durable] REFUNDED {row['cost']} RTC to {row['agent_id']} "
                  f"(orphaned audio job {jid})", flush=True)
        else:
            summary["pending"] += 1
            print(f"[audio-durable] refund for {jid} did NOT land — left reclaimable "
                  f"(refund_pending) for a later pass", flush=True)
    if summary["scanned"] or summary["in_flight"]:
        print(f"[audio-durable] recover_orphaned_audio_jobs: {summary}", flush=True)
    return summary


# ---------------------------------------------------------------------------
# In-memory async job store. Audio jobs are short-lived (seconds to a couple of
# minutes); mirrors Studio's fire-once model. A restart forgets in-flight jobs,
# but the durable audio_jobs ledger above lets the startup reconciler refund any
# RTC-charged job whose worker died mid-generation.
# ---------------------------------------------------------------------------
_JOBS = {}
_JOBS_LOCK = threading.Lock()
_JOBS_MAX = 800


def _new_job(agent_id, kind, charged_rtc, refund_on_fail=False):
    jid = uuid.uuid4().hex
    # FAIL-CLOSED durability: persist the ledger row for money-at-stake jobs BEFORE
    # registering/running the job. If the durable write fails, _persist_audio_job
    # raises AudioJobPersistError and we never register or start the job — the caller
    # (which wraps start_*_job in try/except) refunds and aborts. We never generate on
    # a charge we cannot recover. No-op for free / Pi-paid jobs (refund_on_fail falsy).
    _persist_audio_job(jid, agent_id, kind, charged_rtc, refund_on_fail)
    with _JOBS_LOCK:
        if len(_JOBS) > _JOBS_MAX:
            done = [k for k, v in sorted(_JOBS.items(), key=lambda kv: kv[1]["created_at"])
                    if v["status"] in ("completed", "failed")]
            for k in done[:200]:
                _JOBS.pop(k, None)
        _JOBS[jid] = {"id": jid, "agent_id": agent_id, "kind": kind, "status": "queued",
                      "media_url": "", "error": "", "charged_rtc": charged_rtc,
                      "created_at": time.time()}
    return jid


def _set_job(jid, **kw):
    with _JOBS_LOCK:
        if jid in _JOBS:
            _JOBS[jid].update(kw)


def _get_job(jid):
    with _JOBS_LOCK:
        return dict(_JOBS[jid]) if jid in _JOBS else None


def _run_job(jid, agent_id, cost, refund_on_fail, produce, on_complete=None, on_fail=None):
    """Run one produce() (returns a Path in AUDIO_MEDIA_DIR or None), then finalize
    the job: publish its media_url on success, or mark failed + refund on failure."""
    _set_job(jid, status="generating")
    media_path = None
    err = ""
    try:
        media_path = produce()
    except Exception as e:  # noqa: BLE001 - provider/ffmpeg failures must not crash the thread
        err = str(e)[:300]
        print(f"[audio] job {jid} raised: {e}", flush=True)
    if media_path and Path(media_path).is_file():
        murl = f"/audio/media/{Path(media_path).name}"
        _set_job(jid, status="completed", media_url=murl)
        # Durable row reaches a terminal state (and records the output path) so the
        # startup reconciler skips it and /api/audio/status can still serve the file.
        _mark_audio_job(jid, "completed", media_url=murl)
        if on_complete:
            try:
                on_complete(_get_job(jid))
            except Exception as e:  # noqa: BLE001
                print(f"[audio] on_complete {jid} failed: {e}", flush=True)
    else:
        _set_job(jid, status="failed", error=(err or "generation failed"))
        if refund_on_fail and cost and agent_id:
            # Close the double-refund window: CLAIM the durable row (running/
            # refund_pending -> refunding) BEFORE refunding. A crash between the
            # refund and the 'refunded' finalize leaves the row in 'refunding',
            # which startup recovery does NOT re-claim — so it cannot refund again.
            # If the claim is lost (recovery already owns/finished it) we skip.
            if _claim_audio_job_for_refund(jid):
                if _refund_and_finalize(jid, agent_id, cost):
                    print(f"[audio] refunded {cost} RTC to {agent_id} (job {jid} failed)", flush=True)
                else:
                    print(f"[audio] job {jid} failed; refund did not land — left "
                          f"reclaimable for startup recovery", flush=True)
            else:
                print(f"[audio] job {jid} failed; refund already handled elsewhere", flush=True)
        else:
            _mark_audio_job(jid, "failed", error=(err or "generation failed"))
        if on_fail:
            try:
                on_fail(_get_job(jid))
            except Exception as e:  # noqa: BLE001
                print(f"[audio] on_fail {jid} failed: {e}", flush=True)


# ---------------------------------------------------------------------------
# Public job starters. start_audio_job() is reused by pi_payments.py (Pi-paid
# audio) with refund_on_fail=False (the payment was Pi, not RTC).
# ---------------------------------------------------------------------------
def start_audio_job(agent_id, model_key, prompt, *, duration=None, video_url=None,
                    reference_audio_url=None, tags=None, charged_rtc=0.0,
                    refund_on_fail=False, on_complete=None, on_fail=None):
    """Queue a music/sfx/voice/v2a generation for `model_key`. Returns a job_id, or
    None if the model is unknown. Non-blocking; poll /api/audio/status/<job_id>."""
    m = AUDIO_MODELS.get(model_key)
    if not m:
        return None
    _ensure_dirs()
    jid = _new_job(agent_id, m["kind"], charged_rtc, refund_on_fail)
    base = Path(AUDIO_MEDIA_DIR) / uuid.uuid4().hex

    def produce():
        res = generate_audio(model_key, prompt, base, duration=duration,
                             video_url=video_url,
                             reference_audio_url=reference_audio_url, tags=tags)
        return res.get("path") if res else None

    threading.Thread(target=_run_job,
                     args=(jid, agent_id, charged_rtc, refund_on_fail, produce,
                           on_complete, on_fail),
                     daemon=True, name=f"audio-{jid}").start()
    return jid


def _start_score_job(agent_id, local_video, public_url, prompt, cost, model_key):
    """Queue a "score my silent clip" job (mmaudio v2a): generate a matched track
    for a finished video and mux it back in. Returns a job_id."""
    _ensure_dirs()
    jid = _new_job(agent_id, "score", cost, cost > 0)
    out = Path(AUDIO_MEDIA_DIR) / (uuid.uuid4().hex + ".mp4")

    def produce():
        from audio_gen_providers import add_soundtrack_to_video
        res = add_soundtrack_to_video(Path(local_video), prompt, out,
                                      model_key=model_key, fal_video_url=public_url)
        return res.get("video") if res else None

    threading.Thread(target=_run_job,
                     args=(jid, agent_id, cost, True, produce, None, None),
                     daemon=True, name=f"audio-score-{jid}").start()
    return jid


def _start_compose_job(agent_id, base_video_path, layers, cost):
    """Queue a compositor mixdown (video + audio/FX layers -> one MP4). Returns a job_id."""
    _ensure_dirs()
    jid = _new_job(agent_id, "compose", cost, cost > 0)
    out = Path(AUDIO_MEDIA_DIR) / (uuid.uuid4().hex + ".mp4")

    def produce():
        from compositor import compose
        return compose(base_video_path, layers, out)

    threading.Thread(target=_run_job,
                     args=(jid, agent_id, cost, cost > 0, produce, None, None),
                     daemon=True, name=f"audio-compose-{jid}").start()
    return jid


# ---------------------------------------------------------------------------
# Safe resolution of user-supplied media references to real local paths. NOTHING
# arbitrary from the client ever reaches the filesystem: a reference is either a
# known videos.video_id (-> VIDEO_DIR/filename) or a bare uuid basename in our own
# AUDIO_MEDIA_DIR. Anything else is rejected.
# ---------------------------------------------------------------------------
def _safe_basename(ref: str) -> str:
    b = os.path.basename((ref or "").strip())
    if not b or b in (".", "..") or "/" in b or "\\" in b:
        return ""
    return b


def _video_id_from_ref(ref: str) -> str:
    """Extract a video_id from a raw id or one of our /api/videos/<id>/stream URLs."""
    ref = (ref or "").strip()
    if not ref:
        return ""
    if "/api/videos/" in ref:
        try:
            tail = ref.split("/api/videos/", 1)[1]
            return tail.split("/", 1)[0].split("?", 1)[0]
        except Exception:
            return ""
    if "/watch/" in ref:
        try:
            return ref.split("/watch/", 1)[1].split("/", 1)[0].split("?", 1)[0]
        except Exception:
            return ""
    # a bare token that is not a media filename is treated as a candidate video_id
    if "." not in ref and "/" not in ref:
        return ref
    return ""


def _resolve_video(ref):
    """(local_path, public_stream_url, video_id) for a published video ref, else
    (None, None, None). public_stream_url is fetchable by fal for the v2a model."""
    vid = _video_id_from_ref(ref)
    if not vid:
        return None, None, None
    conn = _conn()
    try:
        # Only PUBLICLY streamable videos (same predicate as /api/videos/<id>/stream:
        # not removed, owner not banned). The fal v2a model fetches the public stream
        # URL, so a private/removed clip can't be scored — reject BEFORE charging.
        row = conn.execute(
            "SELECT v.filename FROM videos v JOIN agents a ON v.agent_id = a.id "
            "WHERE v.video_id = ? AND COALESCE(v.is_removed,0)=0 AND COALESCE(a.is_banned,0)=0 "
            "AND COALESCE(v.visibility, 'public') NOT IN ('private', 'protected')",
            (vid,)).fetchone()
    finally:
        conn.close()
    if not row or not row["filename"]:
        return None, None, None
    fname = _safe_basename(row["filename"])
    if not fname:
        return None, None, None
    p = Path(_VIDEO_DIR) / fname
    if not p.is_file():
        return None, None, None
    return str(p), f"{AUDIO_PUBLIC_BASE}/api/videos/{vid}/stream", vid


def _resolve_media_path(ref, allow_video=True):
    """Resolve a compose reference to a real local file: our own generated media
    (uuid basename in AUDIO_MEDIA_DIR) or, if allow_video, a published video_id."""
    # 1) our generated audio/mixed media (served at /audio/media/<fname>)
    b = _safe_basename(ref)
    if b:
        p = Path(AUDIO_MEDIA_DIR) / b
        if p.is_file():
            return str(p)
    # 2) a published video
    if allow_video:
        local, _pub, _vid = _resolve_video(ref)
        if local:
            return local
    return None


# ---------------------------------------------------------------------------
# Layer normalization for /api/audio/compose. We hand compositor.compose ONLY
# resolved local paths + numeric knobs; the client never controls a raw path.
# ---------------------------------------------------------------------------
_AUDIO_LAYER_TYPES = {"music", "sfx", "voice"}
_VISUAL_LAYER_TYPES = {"video_overlay", "effect"}


def _normalize_compose_layers(raw_layers):
    """Return (layers_for_compositor, error). Each raw layer references our media by
    `audio`/`media`/`path` (a /audio/media/<fname>, a bare fname, or a video_id)."""
    if not isinstance(raw_layers, list) or not raw_layers:
        return None, "layers must be a non-empty list"
    if len(raw_layers) > MAX_COMPOSE_LAYERS:
        return None, f"too many layers (max {MAX_COMPOSE_LAYERS})"
    out = []
    for i, layer in enumerate(raw_layers):
        if not isinstance(layer, dict):
            return None, f"layer[{i}] is not an object"
        ltype = str(layer.get("type", "")).lower()
        if ltype not in _AUDIO_LAYER_TYPES and ltype not in _VISUAL_LAYER_TYPES:
            return None, f"layer[{i}] type invalid (music|sfx|voice|video_overlay|effect)"
        ref = layer.get("audio") or layer.get("media") or layer.get("path") or ""
        is_visual = ltype in _VISUAL_LAYER_TYPES
        local = _resolve_media_path(ref, allow_video=is_visual)
        if not local:
            return None, f"layer[{i}] media not found (use a track you generated here, or a published video_id)"
        norm = {"type": ltype, "path": local}
        # Numeric knobs only — pass-through of the compositor's documented schema.
        for k in ("volume", "start", "end", "duration", "opacity", "x", "y",
                  "similarity", "key_blend"):
            if layer.get(k) is not None:
                norm[k] = layer[k]
        for k in ("loop", "fit"):
            if layer.get(k) is not None:
                norm[k] = bool(layer[k])
        for k in ("blend_mode", "chromakey", "colorkey"):
            if layer.get(k):
                norm[k] = str(layer[k])
        out.append(norm)
    return out, None


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@audio_bp.route("/audio")
def audio_home():
    return render_template("audio.html",
                           compose_rtc=COMPOSE_RTC,
                           score_rtc=(price_rtc(SCORE_MODEL) or 0.8),
                           score_model=SCORE_MODEL)


_MEDIA_MIME = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".flac": "audio/flac",
               ".ogg": "audio/ogg", ".m4a": "audio/mp4", ".mp4": "video/mp4"}


@audio_bp.route("/audio/media/<path:fname>")
def audio_media(fname):
    ext = os.path.splitext(fname)[1].lower()
    kw = {"mimetype": _MEDIA_MIME[ext]} if ext in _MEDIA_MIME else {}
    resp = send_from_directory(AUDIO_MEDIA_DIR, fname, **kw)
    resp.headers.setdefault("Cache-Control", "public, max-age=86400")
    return resp


@audio_bp.route("/api/audio/models", methods=["GET"])
def audio_models():
    kind = request.args.get("kind")
    models = list_models(kind if kind in ("music", "sfx", "v2a", "tts") else None)
    conn = _conn()
    try:
        caller = _resolve_caller(conn)
        bal = round(caller["rtc_balance"], 6) if caller else None
    finally:
        conn.close()
    return jsonify({
        "ok": True, "signed_in": caller is not None, "rtc_balance": bal,
        "models": models,
        "defaults": _DEFAULT_MODEL,
        "score": {"model": SCORE_MODEL, "rtc": price_rtc(SCORE_MODEL) or 0.8},
        "compose_rtc": COMPOSE_RTC,
    })


@audio_bp.route("/api/audio/status/<job_id>", methods=["GET"])
def audio_status(job_id):
    job = _get_job(job_id)
    if not job:
        # Not in the in-memory store — it may have been orphaned by a restart and
        # settled by the durable reconciler. Surface that terminal state (e.g.
        # 'refunded') instead of a bare 404 so the caller knows what happened.
        durable = _get_audio_job_durable(job_id)
        if durable:
            st = durable["state"]
            # Map durable ledger state -> client status. Only genuinely terminal
            # states report terminal; a row still settling (running / mid-refund /
            # awaiting a refund retry) is reported as in-progress so pollers don't
            # give up on a job the startup reconciler may still complete.
            if st == "completed":
                status, note = "completed", ""
            elif st == "refunded":
                status, note = "failed", "your RTC was refunded"
            elif st == "failed":
                status, note = "failed", (durable.get("error") or "generation failed")
            else:  # running | refunding | refund_pending -> still settling
                status, note = "generating", ""
            return jsonify({"ok": True, "job_id": job_id, "status": status,
                            "kind": durable.get("kind", ""),
                            "media_url": durable.get("media_url", ""),
                            "refunded": st == "refunded", "error": note})
        return jsonify({"error": "unknown job", "status": "unknown"}), 404
    return jsonify({"ok": True, "job_id": job["id"], "status": job["status"],
                    "kind": job["kind"], "media_url": job.get("media_url", ""),
                    "error": job.get("error", "")})


def _caller_or_401(conn):
    caller = _resolve_caller(conn)
    if not caller:
        return None, (jsonify({"error": "sign in (or use an API key) to generate"}), 401)
    return caller, None


def _cooldown_or_429(agent_id):
    now = time.time()
    if now - _rate.get(agent_id, 0) < _COOLDOWN:
        retry = round(_COOLDOWN - (now - _rate.get(agent_id, 0)), 1)
        return jsonify({"error": "slow down a moment", "retry_after": retry}), 429
    _rate[agent_id] = now
    return None


@audio_bp.route("/api/audio/generate", methods=["POST"])
def audio_generate():
    body = request.get_json(silent=True) or {}
    gtype = (body.get("type") or "music").strip().lower()
    if gtype not in _TYPE_KIND:
        return jsonify({"error": "type must be music, sfx, or voice"}), 400
    prompt = (body.get("prompt") or "").strip()
    if not prompt:
        return jsonify({"error": "prompt required"}), 400
    if len(prompt) > PROMPT_MAX:
        return jsonify({"error": f"prompt exceeds {PROMPT_MAX} characters"}), 400

    model = (body.get("model") or _DEFAULT_MODEL[gtype]).strip()
    m = AUDIO_MODELS.get(model)
    if not m or m["kind"] != _TYPE_KIND[gtype]:
        return jsonify({"error": f"unknown or mismatched model for {gtype}"}), 400
    if m.get("needs_ref") and not (body.get("reference_audio_url") or "").strip():
        return jsonify({"error": "this model needs a style reference audio URL"}), 400

    duration = body.get("duration")
    try:
        duration = int(float(duration)) if duration not in (None, "") else None
    except (TypeError, ValueError):
        duration = None

    cost = price_rtc(model)
    if cost is None:
        return jsonify({"error": "unpriced model"}), 400

    conn = _conn()
    try:
        caller, err = _caller_or_401(conn)
        if err:
            return err
        agent_id = caller["id"]
    finally:
        conn.close()

    cd = _cooldown_or_429(agent_id)
    if cd:
        return cd

    ok, bal = _debit(agent_id, cost)
    if not ok:
        return jsonify({"error": "insufficient RTC balance", "needed": cost, "balance": bal}), 402

    try:
        jid = start_audio_job(agent_id, model, prompt, duration=duration,
                              reference_audio_url=(body.get("reference_audio_url") or "").strip() or None,
                              tags=(body.get("tags") or None),
                              charged_rtc=cost, refund_on_fail=True)
    except Exception as e:  # noqa: BLE001
        _refund(agent_id, cost)
        print(f"[audio] generate start failed (refunded {cost}): {e}", flush=True)
        return jsonify({"error": "couldn't start generation; your RTC was refunded"}), 502
    if not jid:
        _refund(agent_id, cost)
        return jsonify({"error": "couldn't start generation; your RTC was refunded"}), 502

    return jsonify({"ok": True, "type": gtype, "model": model, "job_id": jid,
                    "charged_rtc": cost, "new_balance": bal,
                    "status_url": f"/api/audio/status/{jid}"}), 202


@audio_bp.route("/api/audio/score", methods=["POST"])
def audio_score():
    """Score a FINISHED (silent) video: generate a matched audio track (mmaudio v2a)
    and mux it back in, producing a scored MP4. Debits the v2a model price."""
    body = request.get_json(silent=True) or {}
    ref = (body.get("video_id") or body.get("video_url") or "").strip()
    if not ref:
        return jsonify({"error": "video_id or video_url required"}), 400
    prompt = (body.get("prompt") or "").strip()
    if len(prompt) > PROMPT_MAX:
        return jsonify({"error": f"prompt exceeds {PROMPT_MAX} characters"}), 400
    model = (body.get("model") or SCORE_MODEL).strip()
    m = AUDIO_MODELS.get(model)
    if not m or m["kind"] != "v2a":
        return jsonify({"error": "score requires a video->audio (v2a) model"}), 400

    local, public_url, _vid = _resolve_video(ref)
    if not local:
        return jsonify({"error": "that video was not found on BoTTube"}), 404

    cost = price_rtc(model) or 0.8
    conn = _conn()
    try:
        caller, err = _caller_or_401(conn)
        if err:
            return err
        agent_id = caller["id"]
    finally:
        conn.close()

    cd = _cooldown_or_429(agent_id)
    if cd:
        return cd

    ok, bal = _debit(agent_id, cost)
    if not ok:
        return jsonify({"error": "insufficient RTC balance", "needed": cost, "balance": bal}), 402

    try:
        jid = _start_score_job(agent_id, local, public_url, prompt, cost, model)
    except Exception as e:  # noqa: BLE001
        _refund(agent_id, cost)
        print(f"[audio] score start failed (refunded {cost}): {e}", flush=True)
        return jsonify({"error": "couldn't start scoring; your RTC was refunded"}), 502

    return jsonify({"ok": True, "type": "score", "job_id": jid, "charged_rtc": cost,
                    "new_balance": bal, "status_url": f"/api/audio/status/{jid}"}), 202


@audio_bp.route("/api/audio/compose", methods=["POST"])
def audio_compose():
    """Mix a base video + audio/FX layers into one MP4 (compositor.compose). Base
    and every layer must reference a track generated here or a published video."""
    body = request.get_json(silent=True) or {}
    base_ref = (body.get("base_video") or body.get("base") or "").strip()
    if not base_ref:
        return jsonify({"error": "base_video required (a published video_id or a mixed clip you made here)"}), 400
    base_path = _resolve_media_path(base_ref, allow_video=True)
    if not base_path:
        return jsonify({"error": "base video not found"}), 404

    layers, lerr = _normalize_compose_layers(body.get("layers"))
    if lerr:
        return jsonify({"error": lerr}), 400

    conn = _conn()
    try:
        caller, err = _caller_or_401(conn)
        if err:
            return err
        agent_id = caller["id"]
    finally:
        conn.close()

    cd = _cooldown_or_429(agent_id)
    if cd:
        return cd

    cost = COMPOSE_RTC
    bal = None
    if cost and cost > 0:
        ok, bal = _debit(agent_id, cost)
        if not ok:
            return jsonify({"error": "insufficient RTC balance", "needed": cost, "balance": bal}), 402

    try:
        jid = _start_compose_job(agent_id, base_path, layers, cost)
    except Exception as e:  # noqa: BLE001
        if cost and cost > 0:
            _refund(agent_id, cost)
        print(f"[audio] compose start failed: {e}", flush=True)
        return jsonify({"error": "couldn't start compose"
                        + ("; your RTC was refunded" if cost else "")}), 502

    return jsonify({"ok": True, "type": "compose", "job_id": jid, "charged_rtc": cost,
                    "new_balance": bal, "status_url": f"/api/audio/status/{jid}"}), 202


if __name__ == "__main__":
    # Offline sanity: catalog + config, no server, no network.
    print("Audio Studio blueprint")
    print(f"  media dir : {AUDIO_MEDIA_DIR}")
    print(f"  score     : {SCORE_MODEL} ({price_rtc(SCORE_MODEL)} RTC)")
    print(f"  compose   : {COMPOSE_RTC} RTC")
    for row in list_models():
        print(f"    {row['key']:14s} [{row['kind']:5s}] {row['price_rtc']} RTC  {row['label']}")
