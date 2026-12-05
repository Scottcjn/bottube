#!/usr/bin/env python3
"""bottube_cdn_sync.py — keep S3/CloudFront in step with the BoTTube DB.

Runs ON node 2 (systemd timer, every 10 min). DB-aware:
  * uploads public videos + their renditions that are missing from S3
  * deletes S3 objects for removed videos / banned agents, then invalidates
    those paths in CloudFront so the cached 200s stop serving
Credentials come from /etc/bottube/cdn.env (scoped IAM user bottube-node2-sync:
this bucket only + CreateInvalidation on this distribution).

Exit code 0 = ok, 1 = some operations failed (see log).
"""
import os, sys, sqlite3, time, logging
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

BASE = Path("/root/bottube")
DB = BASE / "bottube.db"
VIDEO_DIR = BASE / "videos"
RENDITION_DIR = BASE / "renditions"
BUCKET = os.environ.get("BOTTUBE_S3_BUCKET", "elyan-bottube-media")
DIST = os.environ.get("BOTTUBE_CF_DIST", "EX9D0O1NFNY78")
DRY = "--dry-run" in sys.argv

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("cdn-sync")

s3 = boto3.client("s3", region_name="us-east-1")
cf = boto3.client("cloudfront")


def db_state():
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    # Private/protected videos must never sit on the public CDN.
    # Unlisted videos stay on it (anyone with the link may stream them).
    # The read-only connection cannot run the migration, so tolerate a DB
    # that does not have the column yet (then nothing is private/protected).
    cols = {r[1] for r in con.execute("PRAGMA table_info(videos)").fetchall()}
    is_private = "COALESCE(v.visibility,'public') IN ('private','protected')" if "visibility" in cols else "0"
    pub = con.execute(
        f"""SELECT v.video_id, v.filename FROM videos v JOIN agents a ON v.agent_id = a.id
           WHERE COALESCE(v.is_removed,0)=0 AND COALESCE(a.is_banned,0)=0 AND NOT ({is_private})"""
    ).fetchall()
    gone = con.execute(
        f"""SELECT v.video_id FROM videos v JOIN agents a ON v.agent_id = a.id
           WHERE COALESCE(v.is_removed,0)=1 OR COALESCE(a.is_banned,0)=1 OR ({is_private})"""
    ).fetchall()
    con.close()
    return {r["video_id"]: r["filename"] for r in pub}, {r["video_id"] for r in gone}


def s3_keys(prefix):
    keys = set()
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=prefix):
        for o in page.get("Contents", []):
            keys.add(o["Key"])
    return keys


def put(local: Path, key: str):
    if DRY:
        log.info("DRY put %s -> %s", local, key); return True
    try:
        s3.upload_file(str(local), BUCKET, key,
                       ExtraArgs={"ContentType": "video/mp4", "CacheControl": "public, max-age=2592000"})
        return True
    except ClientError as e:
        log.error("put failed %s: %s", key, e); return False


def delete_and_invalidate(keys, invalidation_paths=None):
    """Delete S3 keys and synchronously invalidate their CloudFront paths."""
    keys = sorted(set(keys))
    paths = sorted(set(invalidation_paths or ("/" + key for key in keys)))
    if DRY:
        log.info("DRY delete %d object(s), invalidate %d path(s)", len(keys), len(paths))
        return True
    try:
        for i in range(0, len(keys), 1000):
            chunk = keys[i:i + 1000]
            if not chunk:
                continue
            resp = s3.delete_objects(
                Bucket=BUCKET,
                Delete={"Objects": [{"Key": key} for key in chunk], "Quiet": True},
            )
            if resp.get("Errors"):
                log.error("delete errors: %s", resp["Errors"][:3])
                return False
        for i in range(0, len(paths), 3000):
            chunk = paths[i:i + 3000]
            if not chunk:
                continue
            cf.create_invalidation(DistributionId=DIST, InvalidationBatch={
                "Paths": {"Quantity": len(chunk), "Items": chunk},
                "CallerReference": f"cdn-sync-{time.time_ns()}-{i}",
            })
        return True
    except ClientError as e:
        log.error("CDN delete/invalidation failed: %s", e)
        return False


def purge_video(video_id):
    """Remove one video's stream and renditions from the public CDN."""
    if not isinstance(video_id, str) or not video_id or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in video_id):
        return False
    stream_key = f"api/videos/{video_id}/stream"
    rendition_keys = s3_keys(f"renditions/{video_id}/")
    return delete_and_invalidate(
        [stream_key, *rendition_keys],
        [f"/{stream_key}", f"/renditions/{video_id}/*"],
    )


def main():
    public, gone = db_state()
    have_v = s3_keys("api/videos/")
    have_r = s3_keys("renditions/")
    ok = True
    uploaded = 0

    # --- uploads: public videos missing from S3
    for vid, fn in public.items():
        key = f"api/videos/{vid}/stream"
        local = VIDEO_DIR / fn
        if key not in have_v and local.is_file():
            ok &= put(local, key); uploaded += 1
        rdir = RENDITION_DIR / vid
        if rdir.is_dir():
            for f in rdir.iterdir():
                if f.suffix == ".mp4":
                    rkey = f"renditions/{vid}/{f.name}"
                    if rkey not in have_r:
                        ok &= put(f, rkey); uploaded += 1

    # --- deletes: anything in S3 whose video is removed/banned (or unknown to the DB)
    to_delete = []
    for key in have_v:
        vid = key.split("/")[2]
        if vid in gone or vid not in public:
            to_delete.append(key)
    for key in have_r:
        vid = key.split("/")[1]
        if vid in gone or vid not in public:
            to_delete.append(key)

    if to_delete:
        log.warning("removing %d object(s) for removed/banned/unknown videos", len(to_delete))
        ok &= delete_and_invalidate(to_delete)
        if ok:
            log.info("invalidated %d path(s)", len(to_delete))

    log.info("done: public=%d gone=%d s3_videos=%d s3_renditions=%d uploaded=%d deleted=%d ok=%s",
             len(public), len(gone), len(have_v), len(have_r), uploaded, len(to_delete), ok)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
