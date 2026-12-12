# SPDX-License-Identifier: Apache-2.0
# Author: Elyan Labs
"""
Render durability for BoTTube's PAID render path (persist-intent -> reconcile).

Scott's hard requirement: "render should not depend on bottube.service restarts,
it should recover regardless." The money is spent the instant we submit to
fal/Alibaba, so the provider job handle (request_id + poll URLs) is persisted to
the DB BEFORE polling begins. If the poll thread dies (restart, crash), a startup
reconciler re-polls the SAME provider job and finalizes it (download -> reencode
-> insert the draft), so the paid render is never lost.

Flow:
  submit()  -> persist_render_submit(state='submitted')   [request_id saved]
            -> provider finalize (poll+download+reencode+insert draft)
            -> mark_render_state('completed')              [on the happy path]
  restart   -> recover_orphaned_renders():
                 rows still 'submitted', older than RENDER_STALE_SECS, with no
                 video row for their gen_job_id  ->  re-poll SAME job:
                   COMPLETED -> download+reencode+insert draft -> 'recovered'
                   FAILED/expired               -> 'failed' (logged for credit)

This module owns ONLY the render_jobs table + reconciler. The actual download/
reencode/draft-insert is delegated back to the provider finalize functions and
video_gen_blueprint._finalize_and_insert, so recovered renders are byte-identical
to happy-path renders. Idempotent + safe to run on every startup (and a timer).
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

# A submitted row younger than this is assumed to still be polling in a live
# thread; older than this with no video means the poller is gone -> recover.
RENDER_STALE_SECS = int(os.environ.get("RENDER_STALE_SECS", "20"))

VALID_STATES = ("submitted", "recovering", "completed", "failed", "recovered")


def _db_path() -> str:
    base = os.environ.get("BOTTUBE_BASE_DIR", str(Path(__file__).resolve().parent))
    return os.environ.get("BOTTUBE_DB_PATH", str(Path(base) / "bottube.db"))


def _conn():
    c = sqlite3.connect(_db_path(), timeout=30)
    c.execute("PRAGMA busy_timeout=30000")
    return c


def init_render_jobs_table(db_path: str = None) -> None:
    """Create the render_jobs table. Idempotent."""
    conn = sqlite3.connect(db_path or _db_path(), timeout=30)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS render_jobs (
                gen_job_id          TEXT PRIMARY KEY,   -- the render capability id
                provider            TEXT NOT NULL,      -- fal | alibaba | dashscope
                provider_request_id TEXT DEFAULT '',    -- fal request_id / dashscope+alibaba task_id
                status_url          TEXT DEFAULT '',    -- fal poll urls (empty for others)
                response_url        TEXT DEFAULT '',
                model_key           TEXT DEFAULT '',    -- fal model / alibaba route / dashscope model
                prompt              TEXT DEFAULT '',
                image_url           TEXT DEFAULT '',
                duration            INTEGER DEFAULT 8,
                agent_id            INTEGER DEFAULT 0,
                payment_id          TEXT DEFAULT '',
                video_id            TEXT DEFAULT '',     -- pre-allocated target video id
                category            TEXT DEFAULT '',
                title               TEXT DEFAULT '',
                geo_title           TEXT DEFAULT '',
                geo_desc            TEXT DEFAULT '',
                geo_tags            TEXT DEFAULT '',
                state               TEXT NOT NULL DEFAULT 'submitted',
                error               TEXT DEFAULT '',
                created_at          REAL NOT NULL,
                updated_at          REAL NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_render_jobs_state "
            "ON render_jobs(state, updated_at)"
        )
        conn.commit()
    finally:
        conn.close()
    _ensure_videos_gen_job_id_unique(db_path)


def _ensure_videos_gen_job_id_unique(db_path: str = None) -> None:
    """M4: enforce at-most-one videos row per non-empty gen_job_id at the DB level.

    _finalize_and_insert's SELECT-then-INSERT double-insert guard is non-atomic;
    only videos.video_id UNIQUE backstops it today. A PARTIAL unique index on
    gen_job_id (skipping the many '' rows from non-generated uploads) makes the
    guard atomic, so a concurrent worker/reconciler can use INSERT ... ON CONFLICT
    instead of racing. Best-effort + idempotent: if legacy duplicate gen_job_ids
    exist the index creation fails and we log rather than break startup."""
    conn = sqlite3.connect(db_path or _db_path(), timeout=30)
    try:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_videos_gen_job_id "
            "ON videos(gen_job_id) WHERE gen_job_id IS NOT NULL AND gen_job_id != ''"
        )
        conn.commit()
        print("[durable] videos.gen_job_id UNIQUE (partial) index ready", flush=True)
    except sqlite3.Error as e:
        # Either the videos table isn't created yet (created elsewhere at startup)
        # or pre-existing duplicate gen_job_ids block a UNIQUE index. Neither should
        # abort startup; log so ops can dedupe if it's the latter.
        print(f"[durable] gen_job_id UNIQUE index not created ({e}); "
              f"video_id UNIQUE still backstops idempotency", flush=True)
    finally:
        conn.close()


def persist_render_submit(gen_job_id, provider, submit_result, model_key, prompt,
                          image_url, duration, agent_id, payment_id, video_id,
                          category, title, geo_title, geo_desc, geo_tags) -> None:
    """Record a submitted provider job BEFORE polling. `submit_result` is the dict
    returned by the provider submit_job: {request_id[, status_url, response_url]}.
    Best-effort: a persistence failure must NOT block the render, only its
    recoverability, so callers wrap this and continue on error."""
    sr = submit_result or {}
    now = time.time()
    conn = _conn()
    try:
        conn.execute(
            """
            INSERT INTO render_jobs
              (gen_job_id, provider, provider_request_id, status_url, response_url,
               model_key, prompt, image_url, duration, agent_id, payment_id, video_id,
               category, title, geo_title, geo_desc, geo_tags, state, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'submitted', ?, ?)
            ON CONFLICT(gen_job_id) DO UPDATE SET
               provider=excluded.provider,
               provider_request_id=excluded.provider_request_id,
               status_url=excluded.status_url,
               response_url=excluded.response_url,
               model_key=excluded.model_key,
               video_id=excluded.video_id,
               state='submitted',
               updated_at=excluded.updated_at
            """,
            (gen_job_id, provider, sr.get("request_id", ""), sr.get("status_url", ""),
             sr.get("response_url", ""), model_key, prompt, image_url or "", int(duration or 8),
             int(agent_id or 0), payment_id or "", video_id, category or "", title or "",
             geo_title or "", geo_desc or "", geo_tags or "", now, now),
        )
        conn.commit()
    finally:
        conn.close()


def mark_render_state(gen_job_id, state, video_id="", error="") -> None:
    """Update a render_jobs row's terminal/transition state. Never raises."""
    if not gen_job_id:
        return
    try:
        conn = _conn()
        try:
            if video_id:
                conn.execute(
                    "UPDATE render_jobs SET state=?, video_id=?, error=?, updated_at=? "
                    "WHERE gen_job_id=?",
                    (state, video_id, str(error)[:500], time.time(), gen_job_id))
            else:
                conn.execute(
                    "UPDATE render_jobs SET state=?, error=?, updated_at=? WHERE gen_job_id=?",
                    (state, str(error)[:500], time.time(), gen_job_id))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"[durable] mark_render_state({gen_job_id},{state}) failed: {e}", flush=True)


def _video_exists_for(conn, gen_job_id) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM videos WHERE gen_job_id=? LIMIT 1", (gen_job_id,)
        ).fetchone()
        return bool(row)
    except Exception:
        return False


def _provider_finalize(provider):
    """Return the (submit-dict, output_path, duration, metadata)->bool finalizer."""
    if provider == "fal":
        from fal_video_providers import finalize_job
        return finalize_job
    if provider == "alibaba":
        from alibaba_video_providers import finalize_job
        return finalize_job
    if provider == "dashscope":
        from video_gen_blueprint import _dashscope_finalize
        return _dashscope_finalize
    if provider == "framepack":
        # Self-hosted LONG-video (.136). finalize_job(sub, out, dur, metadata) re-polls
        # the SAME .136 job off the persisted status_url, so a restart recovers it just
        # like a fal/Alibaba render. sub = {request_id, status_url, response_url}.
        from framepack_provider import finalize_job
        return finalize_job
    return None


def recover_orphaned_renders() -> dict:
    """Reconcile paid renders orphaned by a restart. Safe to call every startup.

    For each render_jobs row still 'submitted', older than RENDER_STALE_SECS, and
    with NO video row for its gen_job_id: claim it (state='recovering'), re-poll the
    SAME provider job, and finalize into the pre-allocated video_id -> draft. On
    COMPLETED -> insert draft + 'recovered'; on FAILED/expired -> 'failed' (recorded
    for a credit/refund follow-up; we do NOT auto-refund here).

    SINGLE-PROCESS ASSUMPTION: this treats every stale 'submitted' render as orphaned
    (no live poll thread holds it). That holds only while bottube runs as a single
    process. It MUST be revisited before any gunicorn / multi-worker migration, where
    a sibling worker's in-flight render could be wrongly reclaimed."""
    summary = {"scanned": 0, "recovered": 0, "failed": 0, "skipped": 0}
    try:
        init_render_jobs_table()
    except Exception as e:
        print(f"[durable] table init failed: {e}", flush=True)
        return summary

    cutoff = time.time() - RENDER_STALE_SECS
    conn = _conn()
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM render_jobs WHERE state IN ('submitted','recovering') "
            "AND updated_at < ? ORDER BY created_at ASC",
            (cutoff,),
        ).fetchall()
    finally:
        conn.close()

    from video_gen_blueprint import _video_dir, _finalize_and_insert

    for row in rows:
        gen_job_id = row["gen_job_id"]
        summary["scanned"] += 1

        # Already has a video (thread finished after all / a prior recovery) -> done.
        conn = _conn()
        try:
            if _video_exists_for(conn, gen_job_id):
                conn.execute("UPDATE render_jobs SET state='completed', updated_at=? "
                             "WHERE gen_job_id=?", (time.time(), gen_job_id))
                conn.commit()
                summary["skipped"] += 1
                continue
            # Claim atomically so a concurrent timer run can't double-finalize.
            claimed = conn.execute(
                "UPDATE render_jobs SET state='recovering', updated_at=? "
                "WHERE gen_job_id=? AND state IN ('submitted','recovering')",
                (time.time(), gen_job_id))
            conn.commit()
            if claimed.rowcount != 1:
                summary["skipped"] += 1
                continue
        finally:
            conn.close()

        finalize = _provider_finalize(row["provider"])
        if finalize is None:
            mark_render_state(gen_job_id, "failed", error=f"unknown provider {row['provider']}")
            summary["failed"] += 1
            continue

        sub = {"request_id": row["provider_request_id"],
               "status_url": row["status_url"], "response_url": row["response_url"]}
        video_id = row["video_id"] or gen_job_id
        final_path = _video_dir() / f"{video_id}.mp4"
        try:
            ok = finalize(sub, final_path, int(row["duration"] or 8), metadata=None)
        except Exception as e:
            print(f"[durable] {gen_job_id} finalize error: {e}", flush=True)
            ok = False

        if ok and final_path.exists():
            try:
                _finalize_and_insert(
                    row["agent_id"], row["prompt"], row["category"], row["title"],
                    video_id, final_path, draft=True, gen_job_id=gen_job_id,
                    geo_title=row["geo_title"], geo_desc=row["geo_desc"], geo_tags=row["geo_tags"],
                )
                mark_render_state(gen_job_id, "recovered", video_id=video_id)
                summary["recovered"] += 1
                print(f"[durable] RECOVERED {gen_job_id} ({row['provider']}:{row['model_key']}) "
                      f"-> draft {video_id}", flush=True)
            except Exception as e:
                mark_render_state(gen_job_id, "submitted", error=f"insert failed, will retry: {e}")
                print(f"[durable] {gen_job_id} draft insert failed (left for retry): {e}", flush=True)
        else:
            mark_render_state(gen_job_id, "failed",
                              error="recovery re-poll failed or provider result expired")
            summary["failed"] += 1
            print(f"[durable] FAILED to recover {gen_job_id} "
                  f"({row['provider']}:{row['model_key']}) — credit/refund follow-up", flush=True)

    if summary["scanned"]:
        print(f"[durable] recover_orphaned_renders: {summary}", flush=True)

    # Multi-segment (7-30s) stitches are NOT single render_jobs rows — each segment is
    # its own row, and the parent only becomes a video once every segment lands. A
    # permanently-failed segment would otherwise leave the parent stitch hanging
    # forever with no outcome. Now that the segment rows above are settled, drive any
    # stranded stitch to a terminal state (finalize the rendered part, or fail it).
    try:
        from video_gen_blueprint import sweep_stranded_stitches
        summary["stitches"] = sweep_stranded_stitches()
    except Exception as e:
        print(f"[durable] stitch sweep failed: {e}", flush=True)

    return summary


# ---------------------------------------------------------------------------
# M2 (remaining piece): recovery runs once at process startup. A render submitted
# <RENDER_STALE_SECS before a crash is skipped on the next boot (too fresh) and,
# with no periodic sweep, is never re-examined until the following restart. The
# reconciler is exposed here as a one-shot so a SYSTEMD TIMER can run it on an
# interval WITHOUT an in-process background timer:
#
#   # /etc/systemd/system/bottube-render-recover.{service,timer}
#   ExecStart=/usr/bin/python3 /root/bottube/render_durability.py
#   OnUnitActiveSec=60
#
# The M4 partial-unique index on videos.gen_job_id (added above) is what makes a
# concurrent (cross-process) sweep safe against the main worker's finalize.
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    init_render_jobs_table()
    recover_orphaned_renders()
