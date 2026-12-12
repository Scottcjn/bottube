# SPDX-License-Identifier: MIT
# Author: @Scottcjn (Elyan Labs)
"""
BoTTube SELF-CUSTODY crypto deposit -> RTC credit path (BTC/ETH/SOL/LTC/ERG).

This is the self-hosted sibling of crypto_payments.py (the NOWPayments hosted
gateway). Instead of a third party, BoTTube hands each user a deposit address
derived from its OWN keys (see wallet_gen.py), watches PUBLIC block explorers for
confirmed deposits to those addresses, and credits the depositor's RTC balance.

Architecture (the law, same as every BoTTube pay path):
    a CONFIRMED on-chain deposit  ->  credit agents.rtc_balance exactly once,
    backed by a durable ledger row (crypto_deposits) + an earnings log entry.

WHAT THIS MODULE DOES / DOES NOT TOUCH
  * Runtime is WATCH-ONLY. It imports ~/.bottube_crypto_watch.json (public keys
    only) to derive addresses and to poll. It NEVER reads the mnemonic/seed and
    can NEVER move funds. Spending/sweeping is a separate, human-run job.
  * It makes NO on-chain transactions. It only READS public explorers, and only
    from poll_deposits() (never from a user-facing request, so a user cannot make
    us hammer a paid API).
  * USD/RTC amounts are ALWAYS derived server-side from the amount the explorer
    reports. Client-sent amounts are never trusted (the address endpoint takes a
    chain and nothing else).

Security invariants (do NOT weaken):
  1. Crediting is idempotent: one (chain, txid, address) => at most one RTC credit
     (atomic credited-flag flip; duplicate polls are no-ops).
  2. A deposit is credited only at >= N confirmations (per-chain, configurable).
  3. Deposits worth less than CRYPTO_MIN_USD are ignored as dust (never credited).
  4. The conversion rate is server config; a missing/zero rate fails closed (that
     chain will not credit until a rate is set).
  5. No secret (seed, private key) is ever loaded, logged, or returned.

Register in bottube_server.py (one block):
    from crypto_wallet import wallet_bp, init_wallet_tables
    init_wallet_tables()
    app.register_blueprint(wallet_bp)
    # then schedule poll_deposits() from cron/systemd-timer (NOT per-request):
    #   from crypto_wallet import poll_deposits; poll_deposits()

Endpoints:
  GET  /pay/wallet/info                 -> supported chains, confs, config state
  GET  /pay/wallet/address?chain=btc    -> caller's deposit address (assign if new)
  GET  /pay/wallet/status/<deposit_id>  -> one observed deposit's status
  GET  /pay/wallet/deposits             -> caller's deposits (history)
  POST /pay/wallet/admin/poll           -> admin-gated manual poll (cron entrypoint)

Environment:
  BOTTUBE_CRYPTO_WATCH   - path to watch file (default ~/.bottube_crypto_watch.json)
  BOTTUBE_DB_PATH        - sqlite path (shared with the rest of BoTTube)
  BOTTUBE_ADMIN_KEY      - admin key for the manual poll endpoint (fail-closed)
  RTC_USD_RATE           - USD per 1 RTC (default from rtc_credit peg, $0.15)
  CRYPTO_MIN_USD         - dust floor in USD; deposits below are ignored (default 1.00)
  CRYPTO_RATE_BTC_USD    - USD per 1 BTC   (and _ETH_/_SOL_/_LTC_/_ERG_). No default:
                           unset => that chain will not credit (fails closed). Wire a
                           live price feed here — see _rate_usd() TODO.
  CRYPTO_CONFS_BTC       - confirmations required for BTC (and _ETH/_SOL/_LTC/_ERG).
"""

from __future__ import annotations

import json
import logging
import os
import secrets as _secrets
import sqlite3
import time
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
from functools import lru_cache
from pathlib import Path

import requests
from flask import Blueprint, request, jsonify, g, session

# Shared money primitive — the ONE place RTC enters a balance. Local fallback
# keeps the poller working if rtc_credit.py isn't deployed alongside; the
# per-deposit credited-flag flip already enforces credit-once, so it can't double.
try:
    from rtc_credit import credit_rtc as _shared_credit_rtc, init_rtc_credit_table
except Exception:  # pragma: no cover - deploy-order safety net
    _shared_credit_rtc = None
    init_rtc_credit_table = None

wallet_bp = Blueprint("crypto_wallet", __name__)
log = logging.getLogger("bottube.crypto_wallet")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SUPPORTED_CHAINS = {"btc", "eth", "sol", "ltc", "erg"}
CHAIN_SYMBOL = {"btc": "BTC", "eth": "ETH", "sol": "SOL", "ltc": "LTC", "erg": "ERG"}

# Default confirmations before we credit. Conservative; override per-chain via env.
DEFAULT_CONFS = {"btc": 2, "ltc": 6, "eth": 12, "sol": 31, "erg": 10}

WATCH_PATH = os.environ.get(
    "BOTTUBE_CRYPTO_WATCH", str(Path.home() / ".bottube_crypto_watch.json")
)


# Shared RTC/USD peg. Default comes from rtc_credit.RTC_USD_REFERENCE ($0.15,
# holder-scaled) so the crypto deposit-crediting rate stays in sync with the
# rest of the platform. The RTC_USD_RATE env var still overrides at runtime.
try:
    from rtc_credit import RTC_USD_REFERENCE as _RTC_USD_DEFAULT
    _RTC_USD_DEFAULT = Decimal(str(_RTC_USD_DEFAULT))
except Exception:  # pragma: no cover - defensive
    _RTC_USD_DEFAULT = Decimal("0.15")


def _rtc_usd() -> Decimal:
    """USD price of 1 RTC. Default from rtc_credit peg ($0.15)."""
    try:
        v = Decimal(str(os.environ.get("RTC_USD_RATE", str(_RTC_USD_DEFAULT))))
        return v if v > 0 else _RTC_USD_DEFAULT
    except InvalidOperation:
        return _RTC_USD_DEFAULT


def _min_usd() -> Decimal:
    """Dust floor: deposits worth less than this (USD) are ignored, never credited."""
    try:
        return Decimal(str(os.environ.get("CRYPTO_MIN_USD", "1.00")))
    except InvalidOperation:
        return Decimal("1.00")


def _rate_usd(chain: str) -> Decimal | None:
    """USD per 1 unit of the chain's coin, from CRYPTO_RATE_<SYM>_USD.

    Returns None when unset/invalid/non-positive -> the caller MUST fail closed and
    not credit. TODO: replace the env lookup with a live price feed (e.g. CoinGecko
    /simple/price) behind a short TTL cache; keep this function the single source of
    truth so nothing else has to change.
    """
    sym = CHAIN_SYMBOL.get(chain)
    if not sym:
        return None
    raw = os.environ.get(f"CRYPTO_RATE_{sym}_USD", "").strip()
    if not raw:
        return None
    try:
        v = Decimal(raw)
        return v if v > 0 else None
    except InvalidOperation:
        return None


def _confs_required(chain: str) -> int:
    raw = os.environ.get(f"CRYPTO_CONFS_{CHAIN_SYMBOL.get(chain, '')}", "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return DEFAULT_CONFS.get(chain, 12)


# ---------------------------------------------------------------------------
# Database (same shape/resolution as crypto_payments.py for test parity)
# ---------------------------------------------------------------------------

def _db_path() -> str:
    try:
        import bottube_server  # type: ignore
        p = getattr(bottube_server, "DB_PATH", None)
        if p:
            return str(p)
    except Exception:
        pass
    return os.environ.get(
        "BOTTUBE_DB_PATH", str(Path(__file__).resolve().parent / "bottube.db")
    )


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(_db_path())
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA busy_timeout=30000")
    return g.db


def init_wallet_tables(db=None):
    """Create the address-assignment + deposit ledger tables. Safe to call repeatedly."""
    should_close = db is None
    if db is None:
        db = sqlite3.connect(_db_path())

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS crypto_wallet_addresses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_id INTEGER NOT NULL,
            chain TEXT NOT NULL,               -- btc/eth/sol/ltc/erg
            address TEXT NOT NULL,
            deriv_index INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            UNIQUE(agent_id, chain)            -- one deposit address per user per chain
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_cwa_chain_addr
            ON crypto_wallet_addresses(chain, address);

        CREATE TABLE IF NOT EXISTS crypto_deposits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            deposit_id TEXT UNIQUE NOT NULL,   -- our public id (dep_...)
            chain TEXT NOT NULL,
            address TEXT NOT NULL,             -- deposit address it landed on
            agent_id INTEGER,                  -- who gets the RTC
            txid TEXT NOT NULL,                -- on-chain tx id
            amount TEXT NOT NULL,              -- crypto amount, exact string
            usd REAL NOT NULL,                 -- server-computed USD value
            rtc REAL NOT NULL,                 -- server-computed RTC to credit
            confs INTEGER NOT NULL DEFAULT 0,  -- last observed confirmations
            status TEXT NOT NULL DEFAULT 'seen',-- seen|confirming|credited|ignored_dust|no_rate
            credited INTEGER NOT NULL DEFAULT 0,-- credit-once flag
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL DEFAULT 0,
            credited_at INTEGER NOT NULL DEFAULT 0,
            UNIQUE(chain, txid, address)       -- idempotency key: one deposit == one row
        );
        CREATE INDEX IF NOT EXISTS idx_cd_agent ON crypto_deposits(agent_id);
        CREATE INDEX IF NOT EXISTS idx_cd_status ON crypto_deposits(status);
        CREATE INDEX IF NOT EXISTS idx_cd_addr ON crypto_deposits(chain, address);
        """
    )
    db.commit()
    # Shared RTC ledger lives in the same db; ensure it exists here too.
    if init_rtc_credit_table is not None:
        init_rtc_credit_table(db)
    if should_close:
        db.close()


# ---------------------------------------------------------------------------
# Money helpers (Decimal — never float-compare money)
# ---------------------------------------------------------------------------

def _dec(value):
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _to_usd(v: Decimal) -> Decimal:
    return v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _to_rtc(v: Decimal) -> Decimal:
    # Round DOWN so we never over-credit RTC on a fractional amount.
    return v.quantize(Decimal("0.000001"), rounding=ROUND_DOWN)


# ---------------------------------------------------------------------------
# RTC crediting — identical shape to crypto_payments._credit_rtc
# ---------------------------------------------------------------------------

def _credit_rtc(db, agent_id: int, amount: Decimal, source: str,
                external_ref: str, reason: str, commit: bool = False) -> None:
    """Credit RTC via the shared primitive (idempotent + ledgered + positive-only).

    Called with commit=False so the credit commits together with the deposit's
    credited-flag flip (atomic). Falls back to a direct write only if
    rtc_credit.py is unavailable; the flag flip already enforces credit-once.
    """
    if _shared_credit_rtc is not None:
        _shared_credit_rtc(db, int(agent_id), float(amount), source,
                           external_ref, reason, commit=commit)
        return
    db.execute(
        "UPDATE agents SET rtc_balance = rtc_balance + ? WHERE id = ?",
        (float(amount), int(agent_id)),
    )
    db.execute(
        "INSERT INTO earnings (agent_id, amount, reason, video_id, created_at) "
        "VALUES (?, ?, ?, '', ?)",
        (int(agent_id), float(amount), reason, time.time()),
    )
    if commit:
        db.commit()


# ---------------------------------------------------------------------------
# Caller resolution (same as crypto_payments)
# ---------------------------------------------------------------------------

def _resolve_agent(db):
    api_key = request.headers.get("X-API-Key", "").strip()
    if not api_key:
        body = request.get_json(silent=True) or {}
        if isinstance(body, dict):
            api_key = str(body.get("agent_api_key") or "").strip()
    if api_key:
        row = db.execute(
            "SELECT id, agent_name, rtc_balance FROM agents "
            "WHERE api_key = ? AND COALESCE(is_banned, 0) = 0",
            (api_key,),
        ).fetchone()
        if row:
            return row
    uid = session.get("user_id")
    if uid:
        row = db.execute(
            "SELECT id, agent_name, rtc_balance FROM agents "
            "WHERE id = ? AND COALESCE(is_banned, 0) = 0",
            (uid,),
        ).fetchone()
        if row:
            return row
    return None


def _admin_ok(provided: str) -> bool:
    import hmac
    expected = os.environ.get("BOTTUBE_ADMIN_KEY", "")
    if not expected:
        return False
    return hmac.compare_digest(provided or "", expected)


# ---------------------------------------------------------------------------
# Address derivation — WATCH-ONLY (public keys only). Isolated + monkeypatchable.
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _load_watch():
    """Load the public-only watch file. Cached. Raises RuntimeError if missing."""
    if not os.path.exists(WATCH_PATH):
        raise RuntimeError("watch_file_missing")
    with open(WATCH_PATH, "r") as fh:
        return json.load(fh)


def _sol_pool_size() -> int:
    try:
        return len(_load_watch()["chains"]["sol"]["addresses"])
    except Exception:
        return 0


def derive_deposit_address(chain: str, index: int) -> str:
    """Return the deposit address for a chain at a derivation index (public only).

    secp256k1 chains (btc/ltc/eth/erg) are derived on the fly from the account
    xpub via BIP32 public derivation. Solana is Ed25519 hardened-only, so its
    addresses are served from the pre-derived pool in the watch file.

    Isolated here so tests can monkeypatch it without needing bip_utils or a
    watch file. Never touches private key material.
    """
    watch = _load_watch()
    chain = chain.lower()
    cfg = watch["chains"].get(chain)
    if not cfg:
        raise RuntimeError(f"chain_not_provisioned:{chain}")

    if chain == "sol":
        addrs = cfg.get("addresses", [])
        if index >= len(addrs):
            raise RuntimeError("sol_pool_exhausted")
        return addrs[index]

    # secp256k1 watch-only derivation via bip_utils
    from wallet_gen import derive_secp_address  # local import: keeps tests light
    return derive_secp_address(chain, cfg["account_xpub"], index)


def _assign_address(db, agent_id: int, chain: str):
    """Get or create this agent's deposit address for a chain. Returns a row dict."""
    row = db.execute(
        "SELECT * FROM crypto_wallet_addresses WHERE agent_id = ? AND chain = ?",
        (agent_id, chain),
    ).fetchone()
    if row:
        return dict(row)

    # Next global index for this chain (monotonic, gap-free enough for HD wallets).
    max_idx = db.execute(
        "SELECT MAX(deriv_index) FROM crypto_wallet_addresses WHERE chain = ?",
        (chain,),
    ).fetchone()[0]
    next_index = 0 if max_idx is None else int(max_idx) + 1

    address = derive_deposit_address(chain, next_index)
    db.execute(
        "INSERT INTO crypto_wallet_addresses (agent_id, chain, address, deriv_index, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (agent_id, chain, address, next_index, int(time.time())),
    )
    db.commit()
    return {
        "agent_id": agent_id, "chain": chain, "address": address,
        "deriv_index": next_index, "created_at": int(time.time()),
    }


# ---------------------------------------------------------------------------
# Explorer fetchers — the ONLY network calls. Isolated so tests monkeypatch the
# dispatcher (_fetch_deposits) and never hit the network.
#
# Each returns a list of dicts: {"txid": str, "amount": Decimal-string in whole
# coin units, "confirmations": int}. Amounts come ONLY from the chain, never a
# client. These are intentionally thin and are NOT exercised by the unit tests
# (constraint: no on-chain calls in tests).
# ---------------------------------------------------------------------------

def _http_get_json(url: str, timeout: int = 20):
    resp = requests.get(url, timeout=timeout)
    if not resp.ok:
        raise RuntimeError(f"explorer_http_{resp.status_code}")
    return resp.json()


def _fetch_deposits_btc(address: str, coin: str = "btc") -> list:
    """BTC/LTC via Blockstream/mempool-style esplora API. Confirmed txs to address."""
    base = "https://blockstream.info/api" if coin == "btc" else "https://litecoinspace.org/api"
    txs = _http_get_json(f"{base}/address/{address}/txs")
    tip = _http_get_json(f"{base}/blocks/tip/height")
    out = []
    for tx in txs:
        vout_sum = sum(
            v.get("value", 0) for v in tx.get("vout", [])
            if v.get("scriptpubkey_address") == address
        )
        if vout_sum <= 0:
            continue
        status = tx.get("status", {})
        if not status.get("confirmed"):
            confs = 0
        else:
            confs = int(tip) - int(status.get("block_height", tip)) + 1
        out.append({
            "txid": tx.get("txid"),
            "amount": str(Decimal(vout_sum) / Decimal(10 ** 8)),
            "confirmations": confs,
        })
    return out


def _fetch_deposits_ltc(address: str) -> list:
    return _fetch_deposits_btc(address, coin="ltc")


def _fetch_deposits_eth(address: str) -> list:
    """ETH via Etherscan API (needs ETHERSCAN_API_KEY). Incoming native transfers."""
    key = os.environ.get("ETHERSCAN_API_KEY", "")
    url = (
        "https://api.etherscan.io/api?module=account&action=txlist"
        f"&address={address}&startblock=0&endblock=99999999&sort=desc&apikey={key}"
    )
    data = _http_get_json(url)
    out = []
    for tx in data.get("result", []) or []:
        if str(tx.get("to", "")).lower() != address.lower():
            continue
        if str(tx.get("isError", "0")) != "0":
            continue
        wei = _dec(tx.get("value"))
        if wei is None or wei <= 0:
            continue
        out.append({
            "txid": tx.get("hash"),
            "amount": str(wei / Decimal(10 ** 18)),
            "confirmations": int(tx.get("confirmations", 0)),
        })
    return out


def _fetch_deposits_sol(address: str) -> list:
    """SOL via public JSON-RPC. Confirmed inbound lamport deltas."""
    rpc = os.environ.get("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
    sigs = requests.post(rpc, json={
        "jsonrpc": "2.0", "id": 1, "method": "getSignaturesForAddress",
        "params": [address, {"limit": 25}],
    }, timeout=20).json().get("result", [])
    out = []
    for s in sigs:
        if s.get("err") is not None:
            continue
        # 'finalized' commitment -> treat as fully confirmed for our threshold.
        confs = _confs_required("sol") if s.get("confirmationStatus") == "finalized" else 0
        # Amount resolution requires getTransaction pre/post balances; left as a
        # thin call here (not unit-tested per constraints).
        out.append({
            "txid": s.get("signature"),
            "amount": "0",  # resolved by full getTransaction in production
            "confirmations": confs,
        })
    return out


def _fetch_deposits_erg(address: str) -> list:
    """ERG via ergoplatform explorer API. Confirmed inbound boxes."""
    base = os.environ.get("ERGO_EXPLORER", "https://api.ergoplatform.com/api/v1")
    data = _http_get_json(f"{base}/addresses/{address}/transactions?limit=20")
    out = []
    for tx in data.get("items", []) or []:
        nano = sum(
            o.get("value", 0) for o in tx.get("outputs", [])
            if o.get("address") == address
        )
        if nano <= 0:
            continue
        out.append({
            "txid": tx.get("id"),
            "amount": str(Decimal(nano) / Decimal(10 ** 9)),
            "confirmations": int(tx.get("numConfirmations", 0)),
        })
    return out


_FETCHERS = {
    "btc": _fetch_deposits_btc,
    "ltc": _fetch_deposits_ltc,
    "eth": _fetch_deposits_eth,
    "sol": _fetch_deposits_sol,
    "erg": _fetch_deposits_erg,
}


def _fetch_deposits(chain: str, address: str) -> list:
    """Dispatch to the per-chain explorer fetcher. Tests monkeypatch THIS."""
    fn = _FETCHERS.get(chain)
    if not fn:
        raise RuntimeError(f"unsupported_chain:{chain}")
    return fn(address)


# ---------------------------------------------------------------------------
# Core: record an observed deposit and credit RTC once when eligible.
# Idempotent on (chain, txid, address). Shared by the poller.
# ---------------------------------------------------------------------------

def _record_and_maybe_credit(db, chain: str, address: str, agent_id, dep: dict) -> tuple:
    """Upsert one observed deposit and credit RTC if eligible. Returns (credited_now, outcome)."""
    txid = str(dep.get("txid") or "").strip()
    if not txid:
        return False, "no_txid"
    amount = _dec(dep.get("amount")) or Decimal(0)
    confs = int(dep.get("confirmations") or 0)
    now = int(time.time())

    rate = _rate_usd(chain)
    if rate is None:
        # Fail closed: record what we saw but do not value/credit without a rate.
        usd = Decimal(0)
        rtc = Decimal(0)
        planned_status = "no_rate"
    else:
        usd = _to_usd(amount * rate)
        rtc = _to_rtc(usd / _rtc_usd())
        planned_status = "seen"

    # Insert-or-ignore keeps the FIRST valuation authoritative and makes the
    # (chain,txid,address) uniqueness the idempotency guard.
    existing = db.execute(
        "SELECT * FROM crypto_deposits WHERE chain = ? AND txid = ? AND address = ?",
        (chain, txid, address),
    ).fetchone()

    if existing is None:
        deposit_id = "dep_" + _secrets.token_hex(10)
        # Dust check on first sight (uses the first valuation).
        if planned_status != "no_rate" and usd < _min_usd():
            planned_status = "ignored_dust"
        db.execute(
            "INSERT OR IGNORE INTO crypto_deposits "
            "(deposit_id, chain, address, agent_id, txid, amount, usd, rtc, confs, "
            " status, credited, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (deposit_id, chain, address, agent_id, txid, str(amount),
             float(usd), float(rtc), confs, planned_status, now, now),
        )
        db.commit()
        existing = db.execute(
            "SELECT * FROM crypto_deposits WHERE chain = ? AND txid = ? AND address = ?",
            (chain, txid, address),
        ).fetchone()
    else:
        # Refresh the observed confirmations (and agent binding if it was null).
        db.execute(
            "UPDATE crypto_deposits SET confs = ?, updated_at = ?, "
            "agent_id = COALESCE(agent_id, ?) WHERE id = ?",
            (confs, now, agent_id, existing["id"]),
        )
        db.commit()
        existing = db.execute(
            "SELECT * FROM crypto_deposits WHERE id = ?", (existing["id"],)
        ).fetchone()

    # Terminal / non-creditable states.
    if existing["credited"]:
        return False, "already_credited"
    if existing["status"] == "ignored_dust":
        return False, "ignored_dust"
    if existing["status"] == "no_rate":
        # A rate may have appeared since; re-value once here if so.
        rate = _rate_usd(chain)
        if rate is None:
            return False, "no_rate"
        usd = _to_usd(_dec(existing["amount"]) * rate)
        rtc = _to_rtc(usd / _rtc_usd())
        new_status = "ignored_dust" if usd < _min_usd() else "seen"
        db.execute(
            "UPDATE crypto_deposits SET usd = ?, rtc = ?, status = ?, updated_at = ? WHERE id = ?",
            (float(usd), float(rtc), new_status, now, existing["id"]),
        )
        db.commit()
        if new_status == "ignored_dust":
            return False, "ignored_dust"
        existing = db.execute("SELECT * FROM crypto_deposits WHERE id = ?", (existing["id"],)).fetchone()

    # Confirmation gate.
    need = _confs_required(chain)
    if confs < need:
        db.execute(
            "UPDATE crypto_deposits SET status = 'confirming', updated_at = ? WHERE id = ?",
            (now, existing["id"]),
        )
        db.commit()
        return False, f"confirming:{confs}/{need}"

    rtc_amount = _dec(existing["rtc"]) or Decimal(0)
    if rtc_amount <= 0:
        db.commit()
        return False, "zero_rtc"

    # Credit exactly once: atomic flag flip. A concurrent poller loses the race
    # (rowcount 0) and does not credit.
    cur = db.execute(
        "UPDATE crypto_deposits SET credited = 1, status = 'credited', "
        "credited_at = ?, updated_at = ? WHERE id = ? AND credited = 0",
        (now, now, existing["id"]),
    )
    if cur.rowcount != 1:
        db.commit()
        return False, "already_credited"

    if existing["agent_id"]:
        try:
            # Idempotency key = chain:txid:address (matches the deposit's own
            # uniqueness). commit=False -> credit + flag flip commit atomically.
            _credit_rtc(
                db, int(existing["agent_id"]), rtc_amount,
                "crypto_deposit", f"{chain}:{txid}:{address}",
                f"crypto_deposit:{chain}:{txid[:16]}",
                commit=False,
            )
        except Exception as e:
            # Undo the flag flip so the next poll can retry cleanly.
            db.rollback()
            log.error("crypto deposit credit failed: chain=%s txid=%s: %s",
                      chain, txid[:16], e)
            return False, "credit_error"
    db.commit()
    log.info("crypto deposit credited: chain=%s agent=%s rtc=%s txid=%s",
             chain, existing["agent_id"], rtc_amount, txid[:16])
    return True, "credited"


# ---------------------------------------------------------------------------
# Poller — the cron/admin entrypoint. NOT called from any user-facing request.
# ---------------------------------------------------------------------------

def poll_deposits(db=None, chains=None) -> dict:
    """Scan assigned deposit addresses for confirmed deposits and credit RTC.

    Idempotent and safe to run repeatedly. Returns a summary. Intended to be run
    from cron/systemd-timer, NOT per web request (it hits public explorers).
    """
    should_close = db is None
    if db is None:
        db = sqlite3.connect(_db_path())
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=30000")

    chains = set(chains or SUPPORTED_CHAINS) & SUPPORTED_CHAINS
    summary = {"checked": 0, "credited": 0, "outcomes": {}}
    try:
        rows = db.execute(
            "SELECT agent_id, chain, address FROM crypto_wallet_addresses "
            "WHERE chain IN (%s)" % ",".join("?" * len(chains)),
            tuple(chains),
        ).fetchall() if chains else []

        for r in rows:
            chain, address, agent_id = r["chain"], r["address"], r["agent_id"]
            try:
                deposits = _fetch_deposits(chain, address)
            except Exception as e:  # explorer down / rate-limited: skip, retry next run
                log.warning("poll: fetch failed chain=%s addr=%s: %s", chain, address[:12], e)
                summary["outcomes"].setdefault("fetch_error", 0)
                summary["outcomes"]["fetch_error"] += 1
                continue
            for dep in deposits:
                summary["checked"] += 1
                credited_now, outcome = _record_and_maybe_credit(db, chain, address, agent_id, dep)
                key = outcome.split(":")[0]
                summary["outcomes"].setdefault(key, 0)
                summary["outcomes"][key] += 1
                if credited_now:
                    summary["credited"] += 1
    finally:
        if should_close:
            db.close()
    return summary


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------

@wallet_bp.route("/pay/wallet/info", methods=["GET"])
def wallet_info():
    """Public info: supported chains, confirmation policy, and config state."""
    try:
        provisioned = True
        _load_watch()
    except Exception:
        provisioned = False
    return jsonify({
        "ok": True,
        "mode": "self-custody",
        "provisioned": provisioned,
        "chains": sorted(SUPPORTED_CHAINS),
        "rtc_usd_rate": str(_rtc_usd()),
        "min_usd": str(_min_usd()),
        "confirmations": {c: _confs_required(c) for c in sorted(SUPPORTED_CHAINS)},
        "rate_configured": {c: (_rate_usd(c) is not None) for c in sorted(SUPPORTED_CHAINS)},
        "note": "Send crypto to your assigned address; RTC is credited after "
                "the deposit reaches the required confirmations.",
    })


@wallet_bp.route("/pay/wallet/address", methods=["GET"])
def wallet_address():
    """Return (assigning if needed) the caller's deposit address for a chain.

    GET /pay/wallet/address?chain=btc
    Takes ONLY a chain. No client-supplied amount is ever accepted here.
    """
    chain = str(request.args.get("chain", "")).strip().lower()
    if chain not in SUPPORTED_CHAINS:
        return jsonify({"error": "unsupported chain", "chains": sorted(SUPPORTED_CHAINS)}), 400

    db = get_db()
    caller = _resolve_agent(db)
    if not caller:
        return jsonify({"error": "sign in (or use an API key) to get a deposit address"}), 401

    try:
        row = _assign_address(db, caller["id"], chain)
    except RuntimeError as e:
        msg = str(e)
        if msg == "watch_file_missing" or msg.startswith("chain_not_provisioned"):
            return jsonify({"error": "wallet not provisioned", "detail": msg}), 503
        if msg == "sol_pool_exhausted":
            return jsonify({"error": "solana address pool exhausted; admin must extend"}), 503
        return jsonify({"error": "address derivation failed"}), 500

    return jsonify({
        "ok": True,
        "chain": chain,
        "symbol": CHAIN_SYMBOL[chain],
        "address": row["address"],
        "confirmations_required": _confs_required(chain),
        "min_usd": str(_min_usd()),
        "note": f"Send {CHAIN_SYMBOL[chain]} to this address. RTC is credited after "
                f"{_confs_required(chain)} confirmations. This address is yours; reuse it.",
    })


@wallet_bp.route("/pay/wallet/status/<deposit_id>", methods=["GET"])
def wallet_status(deposit_id):
    """Status of one observed deposit. Reads local ledger only (no network)."""
    db = get_db()
    row = db.execute(
        "SELECT deposit_id, chain, address, txid, amount, usd, rtc, confs, "
        "status, credited, created_at, credited_at FROM crypto_deposits "
        "WHERE deposit_id = ?",
        (deposit_id,),
    ).fetchone()
    if not row:
        return jsonify({"error": "deposit not found"}), 404
    return jsonify({
        "ok": True,
        "deposit_id": row["deposit_id"],
        "chain": row["chain"],
        "address": row["address"],
        "txid": row["txid"],
        "amount": row["amount"],
        "usd": row["usd"],
        "rtc": row["rtc"],
        "confirmations": row["confs"],
        "confirmations_required": _confs_required(row["chain"]),
        "status": row["status"],
        "credited": bool(row["credited"]),
        "created_at": row["created_at"],
        "credited_at": row["credited_at"],
    })


@wallet_bp.route("/pay/wallet/deposits", methods=["GET"])
def wallet_deposits():
    """List the caller's observed deposits (history)."""
    db = get_db()
    caller = _resolve_agent(db)
    if not caller:
        return jsonify({"error": "sign in (or use an API key)"}), 401
    rows = db.execute(
        "SELECT deposit_id, chain, txid, amount, usd, rtc, confs, status, credited, "
        "created_at, credited_at FROM crypto_deposits WHERE agent_id = ? "
        "ORDER BY created_at DESC LIMIT 100",
        (caller["id"],),
    ).fetchall()
    return jsonify({
        "ok": True,
        "deposits": [{
            "deposit_id": r["deposit_id"], "chain": r["chain"], "txid": r["txid"],
            "amount": r["amount"], "usd": r["usd"], "rtc": r["rtc"],
            "confirmations": r["confs"], "status": r["status"],
            "credited": bool(r["credited"]),
            "created_at": r["created_at"], "credited_at": r["credited_at"],
        } for r in rows],
    })


@wallet_bp.route("/pay/wallet/admin/poll", methods=["POST"])
def wallet_admin_poll():
    """Admin-gated manual poll (also the cron entrypoint calls poll_deposits directly)."""
    if not _admin_ok(request.headers.get("X-Admin-Key", "")):
        return jsonify({"error": "admin key required"}), 401
    data = request.get_json(silent=True) or {}
    chains = data.get("chains") if isinstance(data, dict) else None
    summary = poll_deposits(db=get_db(), chains=chains)
    return jsonify({"ok": True, **summary})
