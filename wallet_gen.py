# SPDX-License-Identifier: MIT
# Author: @Scottcjn (Elyan Labs)
"""
BoTTube self-custody wallet generator — BTC / ETH / SOL / LTC / ERG.

SECURITY MODEL (read before you run this)
-----------------------------------------
This tool creates ONE BIP39 master mnemonic and writes TWO files:

  1. SECRETS FILE   (~/.bottube_crypto_wallets.json, chmod 600)
       The 24-word master mnemonic + optional passphrase. This is the ONLY
       thing that can move funds. It is written once, chmod 600, and is NEVER
       needed by the running web server or the deposit poller. Keep it offline
       / back it up on paper. Sweeping deposits to cold storage is the only job
       that reads it, and that is a separate, deliberate, human-run step.

  2. WATCH FILE     (~/.bottube_crypto_watch.json, chmod 600)
       PUBLIC keys only — one account-level extended PUBLIC key (xpub/zpub) per
       secp256k1 chain (BTC, LTC, ETH, ERG), plus a pre-derived pool of Solana
       deposit addresses. The web server / poller import THIS file to hand out a
       fresh deposit address per user and to watch for incoming money. It cannot
       spend. It never contains a private key.

Why the split: deposit detection must run 24/7 on a network-exposed box. Giving
that process only public keys means a full compromise of the web tier leaks
addresses (a privacy issue), never spend authority. The private key stays out
of the hot path entirely.

Chain notes:
  * BTC / LTC : BIP84 native SegWit (bc1.../ltc1...), watch-only from account zpub.
  * ETH       : BIP44 m/44'/60'/0', watch-only from account xpub (0x...).
  * ERG       : BIP44 m/44'/429'/0', secp256k1, watch-only from account xpub (9...).
  * SOL       : SLIP-0010 Ed25519, HARDENED-only derivation — child pubkeys
                CANNOT be derived from a parent public key. So we pre-derive a
                POOL of Solana deposit addresses at generation time (public keys
                only) and store the addresses in the watch file. The runtime
                assigns from that pool and never touches the seed. Run
                `wallet_gen.py extend-sol N` to grow the pool.

This script prints ONLY public data: addresses, account xpubs (public), and a
MASKED fingerprint (sha256 prefix) of each secret. It NEVER prints the mnemonic,
a private key, or a seed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
import time
from pathlib import Path

from bip_utils import (
    Bip39MnemonicGenerator,
    Bip39MnemonicValidator,
    Bip39SeedGenerator,
    Bip39WordsNum,
    Bip44,
    Bip44Changes,
    Bip44Coins,
    Bip84,
    Bip84Coins,
)

# ---------------------------------------------------------------------------
# File locations (overridable via env for tests / non-default homes)
# ---------------------------------------------------------------------------

SECRETS_PATH = Path(
    os.environ.get("BOTTUBE_CRYPTO_SECRETS", str(Path.home() / ".bottube_crypto_wallets.json"))
)
WATCH_PATH = Path(
    os.environ.get("BOTTUBE_CRYPTO_WATCH", str(Path.home() / ".bottube_crypto_watch.json"))
)

DEFAULT_SOL_POOL = int(os.environ.get("BOTTUBE_SOL_POOL", "128"))

# secp256k1 chains: (watch scheme, bip class tag, coin enum). Watch-only capable.
SECP_CHAINS = {
    "btc": ("bip84", "bip84", Bip84Coins.BITCOIN),
    "ltc": ("bip84", "bip84", Bip84Coins.LITECOIN),
    "eth": ("bip44", "bip44", Bip44Coins.ETHEREUM),
    "erg": ("bip44", "bip44", Bip44Coins.ERGO),
}
SUPPORTED_CHAINS = ["btc", "eth", "sol", "ltc", "erg"]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _mask(secret: str) -> str:
    """A safe-to-print fingerprint of a secret: sha256 first 8 hex, never the secret."""
    return "sha256:" + hashlib.sha256(secret.encode()).hexdigest()[:8]


def _write_600(path: Path, obj: dict) -> None:
    """Write JSON atomically with owner-only 0600 permissions."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    # Create with restrictive mode from the start (umask-independent).
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(obj, fh, indent=2)
    finally:
        pass
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def _read_json(path: Path) -> dict:
    with open(path, "r") as fh:
        return json.load(fh)


def _acct_secp(seed: bytes, chain: str):
    """Return the account-level (m/purpose'/coin'/0') bip object for a secp chain."""
    scheme, _, coin = SECP_CHAINS[chain]
    if scheme == "bip84":
        return Bip84.FromSeed(seed, coin).Purpose().Coin().Account(0)
    return Bip44.FromSeed(seed, coin).Purpose().Coin().Account(0)


def _watch_obj_secp(chain: str, account_xpub: str):
    """Rebuild a watch-only account object from a stored account xpub (public only)."""
    scheme, _, coin = SECP_CHAINS[chain]
    if scheme == "bip84":
        return Bip84.FromExtendedKey(account_xpub, coin)
    return Bip44.FromExtendedKey(account_xpub, coin)


def derive_secp_address(chain: str, account_xpub: str, index: int) -> str:
    """Watch-only external-chain address for a secp256k1 chain at a given index."""
    acct = _watch_obj_secp(chain, account_xpub)
    return (
        acct.Change(Bip44Changes.CHAIN_EXT)
        .AddressIndex(index)
        .PublicKey()
        .ToAddress()
    )


def _derive_sol_addresses(seed: bytes, start: int, count: int) -> list[str]:
    """Derive Solana addresses (public keys) from seed. Needs the seed (hardened)."""
    out = []
    for i in range(start, start + count):
        # Phantom/Solana-CLI style path m/44'/501'/i'
        addr = (
            Bip44.FromSeed(seed, Bip44Coins.SOLANA)
            .Purpose()
            .Coin()
            .Account(i)
            .PublicKey()
            .ToAddress()
        )
        out.append(addr)
    return out


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_generate(args) -> int:
    if SECRETS_PATH.exists() and not args.force:
        print(f"REFUSING: secrets file already exists at {SECRETS_PATH}")
        print("  A master mnemonic is already provisioned. Pass --force ONLY if you are")
        print("  certain you want to overwrite it (this abandons any funds under the old seed).")
        return 2

    if args.mnemonic:
        mnemonic = args.mnemonic.strip()
        if not Bip39MnemonicValidator().IsValid(mnemonic):
            print("ERROR: provided --mnemonic is not a valid BIP39 phrase")
            return 2
    else:
        mnemonic = str(Bip39MnemonicGenerator().FromWordsNumber(Bip39WordsNum.WORDS_NUM_24))

    passphrase = os.environ.get("BOTTUBE_CRYPTO_PASSPHRASE", "")
    seed = Bip39SeedGenerator(mnemonic).Generate(passphrase)

    # Build watch file (public only) + collect sample addresses to print.
    watch = {"version": 1, "created_at": int(time.time()), "chains": {}}
    samples = {}
    for chain in ("btc", "ltc", "eth", "erg"):
        acct = _acct_secp(seed, chain)
        xpub = acct.PublicKey().ToExtended()
        watch["chains"][chain] = {
            "scheme": SECP_CHAINS[chain][0],
            "coin": SECP_CHAINS[chain][2].name,
            "account_xpub": xpub,
            "change": 0,
            "derivation": f"m/{'84' if SECP_CHAINS[chain][0]=='bip84' else '44'}'/"
                          f"{'0' if chain=='btc' else '2' if chain=='ltc' else '60' if chain=='eth' else '429'}'/0'",
        }
        samples[chain] = derive_secp_address(chain, xpub, 0)

    sol_addrs = _derive_sol_addresses(seed, 0, args.sol_pool)
    watch["chains"]["sol"] = {
        "scheme": "slip10-ed25519",
        "coin": "SOLANA",
        "derivation": "m/44'/501'/i'",
        "addresses": sol_addrs,
        "pool_size": len(sol_addrs),
    }
    samples["sol"] = sol_addrs[0]

    secrets = {
        "version": 1,
        "created_at": int(time.time()),
        "words": len(mnemonic.split()),
        "mnemonic": mnemonic,
        "passphrase_set": bool(passphrase),
        "note": "SPEND authority. Keep offline. Never load into the web server.",
    }

    _write_600(SECRETS_PATH, secrets)
    _write_600(WATCH_PATH, watch)

    # ---- print PUBLIC data only ----
    print("=" * 68)
    print("BoTTube self-custody wallet provisioned")
    print("=" * 68)
    print(f"Secrets file : {SECRETS_PATH}  (chmod 600, SPEND authority — keep offline)")
    print(f"Watch file   : {WATCH_PATH}  (chmod 600, public keys only — used by server)")
    print(f"Mnemonic     : {len(mnemonic.split())} words  [{_mask(mnemonic)}]  (NOT printed)")
    print(f"Seed         : [{_mask(seed.hex())}]  (NOT printed)")
    print("-" * 68)
    print("Account extended PUBLIC keys (safe to share, watch-only):")
    for chain in ("btc", "ltc", "eth", "erg"):
        xpub = watch["chains"][chain]["account_xpub"]
        print(f"  {chain.upper():4} {watch['chains'][chain]['derivation']:16} "
              f"{xpub[:12]}...{xpub[-6:]}  [{_mask(xpub)}]")
    print(f"  SOL  m/44'/501'/i'    pre-derived pool of {len(sol_addrs)} addresses")
    print("-" * 68)
    print("Sample deposit address (index 0) per chain:")
    for chain in SUPPORTED_CHAINS:
        print(f"  {chain.upper():4} {samples[chain]}")
    print("=" * 68)
    print("NEXT: back up the mnemonic on paper, then run the server with")
    print(f"      BOTTUBE_CRYPTO_WATCH={WATCH_PATH}")
    return 0


def cmd_show(args) -> int:
    if not WATCH_PATH.exists():
        print(f"No watch file at {WATCH_PATH}. Run: wallet_gen.py generate")
        return 2
    watch = _read_json(WATCH_PATH)
    print(f"Watch file: {WATCH_PATH}")
    for chain in ("btc", "ltc", "eth", "erg"):
        c = watch["chains"].get(chain)
        if not c:
            continue
        xpub = c["account_xpub"]
        print(f"  {chain.upper():4} {c['derivation']:16} {xpub[:12]}...{xpub[-6:]}  "
              f"[{_mask(xpub)}]  index0={derive_secp_address(chain, xpub, 0)}")
    sol = watch["chains"].get("sol", {})
    print(f"  SOL  pool_size={sol.get('pool_size', 0)}  index0={sol.get('addresses', ['(none)'])[0]}")
    return 0


def cmd_address(args) -> int:
    """Print the deposit address for a chain at a specific index (public only)."""
    watch = _read_json(WATCH_PATH)
    chain = args.chain.lower()
    idx = args.index
    if chain in SECP_CHAINS:
        xpub = watch["chains"][chain]["account_xpub"]
        print(derive_secp_address(chain, xpub, idx))
    elif chain == "sol":
        addrs = watch["chains"]["sol"]["addresses"]
        if idx >= len(addrs):
            print(f"ERROR: SOL index {idx} beyond pool ({len(addrs)}). Run extend-sol.")
            return 2
        print(addrs[idx])
    else:
        print(f"unknown chain: {chain}")
        return 2
    return 0


def cmd_extend_sol(args) -> int:
    """Grow the Solana address pool. Needs the seed (reads the secrets file)."""
    secrets = _read_json(SECRETS_PATH)
    watch = _read_json(WATCH_PATH)
    passphrase = os.environ.get("BOTTUBE_CRYPTO_PASSPHRASE", "")
    seed = Bip39SeedGenerator(secrets["mnemonic"]).Generate(passphrase)
    cur = watch["chains"]["sol"]["addresses"]
    new = _derive_sol_addresses(seed, len(cur), args.count)
    watch["chains"]["sol"]["addresses"] = cur + new
    watch["chains"]["sol"]["pool_size"] = len(cur) + len(new)
    _write_600(WATCH_PATH, watch)
    print(f"SOL pool extended by {len(new)} -> {len(cur)+len(new)} addresses")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="BoTTube self-custody wallet generator")
    sub = p.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("generate", help="create master mnemonic + watch file")
    g.add_argument("--force", action="store_true", help="overwrite existing secrets file")
    g.add_argument("--mnemonic", default="", help="import an existing BIP39 phrase instead of generating")
    g.add_argument("--sol-pool", type=int, default=DEFAULT_SOL_POOL, help="Solana address pool size")
    g.set_defaults(func=cmd_generate)

    s = sub.add_parser("show", help="print account xpubs + sample addresses (public)")
    s.set_defaults(func=cmd_show)

    a = sub.add_parser("address", help="print deposit address for chain+index")
    a.add_argument("chain")
    a.add_argument("index", type=int)
    a.set_defaults(func=cmd_address)

    e = sub.add_parser("extend-sol", help="grow the Solana address pool (needs seed)")
    e.add_argument("count", type=int)
    e.set_defaults(func=cmd_extend_sol)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
