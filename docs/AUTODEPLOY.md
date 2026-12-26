# Auto-deploy (bottube.ai)

`main` is the source of truth. A timer on the server checks every 5 minutes and
deploys `origin/main` when CI is green. It is pull-based: GitHub holds no key to
the server.

## When it deploys
All must hold, otherwise nothing changes:
- `/var/lib/bottube-autodeploy/PAUSED` does not exist
- `origin/main` is newer than what runs and descends from it (forward only)
- CI checks `test`, `lint` and `security` all succeeded for that commit
- no tracked file was edited by hand on the server
- that commit has not failed a deploy before
- the site is healthy before starting
- every package pinned in the new commit's `requirements.txt` is already
  installed in the interpreter that runs the server

## Python packages
A deploy does not install anything. `requirements.txt` lists the runtime
packages a commit needs beyond what was installed by hand (today: `eth-account`
and `PyNaCl`, for wallet ownership proof). Install them before merging:
```bash
/usr/bin/python3 -m pip install -r requirements.txt
```
If one is missing the deploy stops with `STOPPED ... needs Python packages` in
`LAST_STATUS`, changes nothing, and tries again on the next run. If the service
runs from a virtualenv, set `AUTODEPLOY_PYTHON` to that interpreter in
`bottube-autodeploy.service`. The server also prints a `[wallet-proof]` line
at startup that says whether both libraries import.

## What a deploy does
Snapshots every file it may touch, checks out the commit (and deletes files the
commit removed), restarts `bottube`, checks 15 endpoints and `/api/stats`, waits
90 s for new traceback types, and restores the snapshot on any failure. If any
Python changed, active side bots (engagement, syndication, cosmo, backlink) are
restarted afterwards. Logs and snapshots: `/var/lib/bottube-autodeploy/<time>-<sha>/`
(last 10 kept). Latest outcome: `/var/lib/bottube-autodeploy/LAST_STATUS`.

## Operate
```bash
touch /var/lib/bottube-autodeploy/PAUSED          # stop deploying
rm /var/lib/bottube-autodeploy/PAUSED             # resume
AUTODEPLOY_DRY_RUN=1 /usr/local/sbin/bottube-autodeploy   # show the plan only
journalctl -u bottube-autodeploy -n 50            # recent runs
```
A commit that failed is listed in `failed_shas` and is not retried; push a fix.
To retry the same commit, remove its line from that file.

## Install / update
```bash
install -m 755 scripts/bottube_autodeploy.sh /usr/local/sbin/bottube-autodeploy
cp systemd/bottube-autodeploy.{service,timer} /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now bottube-autodeploy.timer
```
The installed copy is not updated by a deploy; reinstall it when the script changes.
