#!/bin/bash
# SPDX-License-Identifier: MIT
# BoTTube pull-based auto-deploy: make /root/bottube run origin/main.
#
# Runs on the server from a systemd timer (systemd/bottube-autodeploy.*).
# Install a COPY at /usr/local/sbin/bottube-autodeploy: a deploy rewrites the
# working tree, so the running script must not live inside it.
#
# Deploys only when ALL of these hold, otherwise it changes nothing:
#   - /var/lib/bottube-autodeploy/PAUSED does not exist
#   - origin/main differs from HEAD and is a descendant of it (forward only)
#   - CI checks test, lint and security all concluded "success" for that commit
#   - no tracked file in /root/bottube was edited by hand (drift stops it)
#   - that commit has not failed a deploy before (no retry loops)
#   - every package pinned in the commit's requirements.txt is installed
#     (this script installs nothing; see the dependency gate below)
#   - the site is healthy before starting
# A deploy snapshots every file it may touch, checks out the commit, restarts
# bottube, checks endpoints and new traceback types, and restores the snapshot
# on any failure. Side bots whose code changed are restarted afterwards.
#
# AUTODEPLOY_DRY_RUN=1 prints the decision and stops before changing anything.
set -u

REPO=${BOTTUBE_REPO:-/root/bottube}
STATE=${AUTODEPLOY_STATE:-/var/lib/bottube-autodeploy}
GH_REPO=${AUTODEPLOY_GH_REPO:-Scottcjn/bottube}
URL=${AUTODEPLOY_HEALTH_URL:-http://127.0.0.1:8097}
REQUIRED_CHECKS=${AUTODEPLOY_REQUIRED_CHECKS:-"test lint security"}
SIDE_UNITS=${AUTODEPLOY_SIDE_UNITS:-"bottube-engagement bottube-syndication bottube-cosmo bottube-backlink-agent"}
DRY=${AUTODEPLOY_DRY_RUN:-0}
# Interpreter that runs bottube_server.py (set it if the service uses a venv).
PY=${AUTODEPLOY_PYTHON:-/usr/bin/python3}
KEEP=10

mkdir -p "$STATE"
exec 9>"$STATE/lock"
flock -n 9 || { echo "another run holds the lock"; exit 0; }

say() { echo "$(date -u +%FT%TZ) $*"; }
status() { echo "$(date -u +%FT%TZ) $*" > "$STATE/LAST_STATUS"; say "STATUS $*"; }

[ -e "$STATE/PAUSED" ] && { say "paused ($STATE/PAUSED exists)"; exit 0; }
cd "$REPO" || { status "ERROR cannot cd $REPO"; exit 1; }

git fetch -q origin main || { say "git fetch failed; will retry next run"; exit 0; }
HEAD_SHA=$(git rev-parse HEAD)
SHA=$(git rev-parse origin/main)
[ "$HEAD_SHA" = "$SHA" ] && exit 0                       # up to date: stay quiet

if grep -qx "$SHA" "$STATE/failed_shas" 2>/dev/null; then
  say "skip ${SHA:0:7}: it failed a deploy before; waiting for a newer commit"; exit 0
fi
if ! git merge-base --is-ancestor "$HEAD_SHA" "$SHA"; then
  status "STOPPED ${SHA:0:7} is not a descendant of running ${HEAD_SHA:0:7} (history rewritten?); deploy by hand"
  exit 1
fi
drift=$(git status --porcelain --untracked-files=no)
if [ -n "$drift" ]; then
  status "STOPPED tracked files edited on the server; commit or revert them first: $(echo "$drift" | head -5 | tr '\n' ' ')"
  exit 1
fi

# --- CI gate (public API, no token) ---
runs=$(curl -sf --max-time 30 -H "Accept: application/vnd.github+json" \
  "https://api.github.com/repos/$GH_REPO/commits/$SHA/check-runs?per_page=100") \
  || { say "GitHub API unavailable; will retry"; exit 0; }
for c in $REQUIRED_CHECKS; do
  concl=$(echo "$runs" | jq -r --arg n "$c" '[.check_runs[] | select(.name==$n)] | sort_by(.completed_at) | last | .conclusion // "missing"')
  case "$concl" in
    success) ;;
    null|missing) say "wait ${SHA:0:7}: check '$c' not finished"; exit 0 ;;
    *) say "skip ${SHA:0:7}: check '$c' = $concl"; echo "$SHA" >> "$STATE/failed_shas"; exit 0 ;;
  esac
done

# --- dependency gate: this script never runs pip ---
# If the target commit pins runtime packages, they must already be installed in
# the service's interpreter. Otherwise the code would deploy and the feature
# that needs the package would fail at request time. Nothing is changed and the
# commit is not marked failed: install the packages and the next run deploys.
if git cat-file -e "$SHA:requirements.txt" 2>/dev/null \
   && git cat-file -e "$SHA:scripts/check_runtime_requirements.py" 2>/dev/null; then
  if ! depmsg=$(git show "$SHA:requirements.txt" \
        | "$PY" <(git show "$SHA:scripts/check_runtime_requirements.py") - 2>&1); then
    status "STOPPED ${SHA:0:7} needs Python packages that are not installed in $PY: $(echo "$depmsg" | tr '\n' ' '). Run: $PY -m pip install -r requirements.txt (from the new commit), then wait for the next run"
    exit 1
  fi
  [ -n "$depmsg" ] && say "dependency note: $(echo "$depmsg" | tr '\n' ' ')"
fi

CHANGED=$(git diff --name-only "$HEAD_SHA" "$SHA")
say "deploy plan: ${HEAD_SHA:0:7} -> ${SHA:0:7}, $(echo "$CHANGED" | grep -c .) files changed"
if [ "$DRY" = 1 ]; then
  echo "$CHANGED" | sed 's/^/  /' | head -40
  say "dry run: stopping before any change"; exit 0
fi

health_ok() {
  for _ in $(seq 1 "$1"); do
    [ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$URL/health")" = 200 ] && return 0
    sleep 1
  done
  return 1
}
health_ok 10 || { say "site unhealthy before deploy; not touching it"; exit 0; }

C="$STATE/$(date -u +%Y%m%dT%H%M%SZ)-${SHA:0:7}"
mkdir -p "$C"
exec > >(tee -a "$C/deploy.log") 2>&1
status "RUNNING ${HEAD_SHA:0:7} -> ${SHA:0:7} (log $C/deploy.log)"

# Snapshot every path tracked now or in the target that exists on disk.
{ git ls-files -z; git ls-tree -r -z --name-only "$SHA"; } | sort -zu > "$C/all.lst"
: > "$C/existing.lst"; : > "$C/new.lst"
while IFS= read -r -d '' f; do
  if [ -e "$f" ]; then printf '%s\0' "$f" >> "$C/existing.lst"; else printf '%s\0' "$f" >> "$C/new.lst"; fi
done < "$C/all.lst"
tar --null -czf "$C/pre.tgz" -T "$C/existing.lst" && tar -tzf "$C/pre.tgz" > /dev/null \
  || { status "STOPPED snapshot failed; nothing changed"; exit 1; }
say "snapshot $(du -h "$C/pre.tgz" | cut -f1)"

rollback() {
  say "!!! ROLLBACK: $1"
  tar -xzf "$C/pre.tgz" -C "$REPO"
  while IFS= read -r -d '' f; do rm -f -- "$REPO/$f"; done < "$C/new.lst"
  git update-ref refs/heads/main "$HEAD_SHA"; git reset -q
  systemctl restart bottube
  echo "$SHA" >> "$STATE/failed_shas"
  if health_ok 90; then status "ROLLED_BACK ${SHA:0:7}: $1"; else status "ROLLBACK_UNHEALTHY ${SHA:0:7}: $1"; fi
  exit 1
}

# --- deploy: target tree, plus delete files the target no longer tracks ---
git checkout "$SHA" -- . || rollback "git checkout failed"
git diff --name-only --diff-filter=D "$HEAD_SHA" "$SHA" | while IFS= read -r f; do rm -f -- "$f"; done
T0=$(date "+%F %T")
systemctl restart bottube
health_ok 90 || rollback "health not 200 within 90s"

VID=$(sqlite3 "file:$REPO/bottube.db?mode=ro" \
  "select video_id from videos where visibility='public' and is_removed=0 order by views desc limit 1")
bad=""
for p in / /health /api/stats "/watch/$VID" /agents "/search?q=n64" /api/rtc/services /api/ergo/rate \
         /llms.txt /sitemap.xml /credits /create /articles /discover/api/agents "/api/agents?page=2"; do
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 30 "$URL$p")
  [ "$code" = 200 ] || bad="$bad $p=$code"
done
[ -z "$bad" ] || rollback "endpoint failures:$bad"
agents=$(curl -s --max-time 30 "$URL/api/stats" | jq -r '.agents // 0')
[ "${agents:-0}" -gt 1000 ] 2>/dev/null || rollback "api/stats agents=$agents looks wrong"

sleep 90
newtb=$(journalctl -u bottube --since "$T0" --no-pager -o cat \
  | awk '/^Traceback/{t=1; next} t && /^[ \t]/{next} t{print; t=0}' \
  | grep -v 'database is locked' | sort | uniq -c)
[ -z "$newtb" ] || { echo "$newtb"; rollback "new traceback types after restart"; }

git update-ref refs/heads/main "$SHA"
git reset -q

# --- side bots: restart active ones if any Python changed ---
if echo "$CHANGED" | grep -q '\.py$'; then
  for u in $SIDE_UNITS; do
    systemctl is-active -q "$u" && systemctl restart --no-block "$u" && say "restarting $u"
  done
  sleep 60
  for u in $SIDE_UNITS; do
    systemctl is-enabled -q "$u" 2>/dev/null && say "  $u: $(systemctl is-active "$u")"
  done
fi

status "DEPLOYED ${SHA:0:7} (from ${HEAD_SHA:0:7})"
ls -1d "$STATE"/20*Z-* 2>/dev/null | head -n -"$KEEP" | xargs -r rm -rf
