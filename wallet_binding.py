# SPDX-License-Identifier: MIT
"""Wallet ownership proof and the deposit auto-credit gate (bottube #2264).

Two things live here because the main server and both deposit blueprints need
the same answers:

1. Proof of ownership. An account asks for a one-time message, signs it with
   the wallet's key, and posts the signature. Ethereum signatures are checked
   with EIP-191 ``personal_sign`` recovery (``eth_account``), Solana signatures
   with ed25519 (``PyNaCl``). Ergo is NOT supported: no library in this
   project can verify an Ergo wallet signature, and hand-rolling one is not
   something to do in a security fix. Ergo addresses therefore stay
   unverified.

2. The auto-credit rule. A deposit is credited automatically only when the
   sender address was *verified* by the claiming account, and verified early
   enough before the transfer. Everything else goes to manual review.
"""

from __future__ import annotations

import binascii
import math
import secrets
import time

# How long a challenge message stays valid.
CHALLENGE_TTL_SECS = 600

# Chains a signature can be verified for. Ergo is deliberately absent.
VERIFIABLE_CHAINS = ("eth", "sol")

# Server clock and chain clock are different clocks. The address must have been
# verified at least this long before the transfer's block time, so a few
# seconds of drift (or a block timestamp set slightly ahead by its producer)
# cannot make an "after the transfer" verification look like "before".
BIND_SKEW_MARGIN_SECS = 120

_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_INDEX = {ch: i for i, ch in enumerate(_B58_ALPHABET)}


class SignatureCheckUnavailable(Exception):
    """The library needed to check this chain's signatures is not installed."""


def b58decode(text: str) -> bytes:
    """Decode base58 (Bitcoin alphabet). Raises ValueError on bad input."""
    if not isinstance(text, str) or not text:
        raise ValueError("empty base58 string")
    number = 0
    for ch in text:
        if ch not in _B58_INDEX:
            raise ValueError("invalid base58 character")
        number = number * 58 + _B58_INDEX[ch]
    body = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    leading_zeros = len(text) - len(text.lstrip("1"))
    return b"\x00" * leading_zeros + body


def new_nonce() -> str:
    return secrets.token_hex(16)


def build_challenge_message(*, agent_name: str, agent_id: int, chain: str,
                            address: str, nonce: str, expires_at: float) -> str:
    """The exact text the wallet signs.

    It names the account, the chain and the address, so a signature made for
    one account or one address is useless for another, and it says in plain
    words what signing does, so a wallet prompt cannot be mistaken for a
    transaction.
    """
    expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires_at))
    return (
        "BoTTube wallet link\n"
        "Signing this message proves you control this wallet. "
        "It does not move funds.\n"
        f"Account: {agent_name} (id {int(agent_id)})\n"
        f"Chain: {chain}\n"
        f"Address: {address}\n"
        f"Nonce: {nonce}\n"
        f"Expires: {expires}"
    )


def _verify_eth(address: str, message: str, signature: str) -> bool:
    try:
        from eth_account import Account
        from eth_account.messages import encode_defunct
    except Exception as exc:  # pragma: no cover - depends on the install
        raise SignatureCheckUnavailable("eth-account is not installed") from exc
    try:
        recovered = Account.recover_message(encode_defunct(text=message), signature=signature)
    except Exception:
        return False
    return recovered.lower() == address.strip().lower()


def _signature_bytes(signature: str) -> bytes:
    """Accept a 64-byte ed25519 signature as hex (with or without 0x) or base58."""
    sig = signature.strip()
    hex_part = sig[2:] if sig.lower().startswith("0x") else sig
    if len(hex_part) == 128:
        try:
            return binascii.unhexlify(hex_part)
        except (binascii.Error, ValueError):
            pass
    return b58decode(sig)


def _verify_sol(address: str, message: str, signature: str) -> bool:
    try:
        from nacl.exceptions import BadSignatureError
        from nacl.signing import VerifyKey
    except Exception as exc:  # pragma: no cover - depends on the install
        raise SignatureCheckUnavailable("PyNaCl is not installed") from exc
    try:
        public_key = b58decode(address.strip())
        raw_signature = _signature_bytes(signature)
    except ValueError:
        return False
    if len(public_key) != 32 or len(raw_signature) != 64:
        return False
    try:
        VerifyKey(public_key).verify(message.encode("utf-8"), raw_signature)
    except (BadSignatureError, ValueError, TypeError):
        return False
    return True


def verify_wallet_signature(chain: str, address: str, message: str, signature: str) -> bool:
    """True only if ``signature`` over ``message`` was made by ``address``'s key.

    Raises SignatureCheckUnavailable when the chain's library is missing, and
    ValueError for a chain that cannot be verified at all (Ergo).
    """
    if not isinstance(signature, str) or not signature.strip():
        return False
    if chain == "eth":
        return _verify_eth(address, message, signature.strip())
    if chain == "sol":
        return _verify_sol(address, message, signature.strip())
    raise ValueError(f"signatures cannot be verified for chain {chain!r}")


def _positive_finite(value) -> float:
    try:
        number = float(value) if value else 0.0
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) and number > 0 else 0.0


def deposit_autocredit_decision(*, verified_at, block_timestamp,
                                margin_secs: float = BIND_SKEW_MARGIN_SECS):
    """Decide whether a sender-matched deposit may be credited without review.

    Returns ``(True, "")`` or ``(False, reason)``. Auto-credit needs all of:
    the account proved ownership of the sender address (``verified_at`` known),
    the transfer's block time is known, and the proof came at least
    ``margin_secs`` before that block time. Anything unknown fails closed.
    """
    verified = _positive_finite(verified_at)
    block_time = _positive_finite(block_timestamp)
    if verified <= 0:
        return False, "wallet ownership not verified"
    if block_time <= 0:
        return False, "transfer block time unavailable"
    if verified > block_time:
        return False, "wallet was verified after the transfer"
    if verified + float(margin_secs) > block_time:
        # Verified first, but inside the clock-skew margin: say so, instead of
        # telling the user something that is not true.
        return False, "wallet verification was too recent for automatic credit"
    return True, ""


def verified_at_of(row, column: str) -> float:
    """``row[column]`` as a verification time, 0 when the row or the column is
    missing (a database that has not run the migration: not verified)."""
    if row is None:
        return 0.0
    try:
        keys = row.keys()
    except AttributeError:
        keys = ()
    if column not in keys:
        return 0.0
    return _positive_finite(row[column])


def claimed_by_another_account(*, pending_review: bool, caller_address, caller_verified_at,
                               sender, case_insensitive: bool = False) -> dict:
    """Body of the 409 for "this transaction was already claimed by another account".

    If that claim is only held for review and the caller holds the sender
    address, the caller is told so instead of a bare refusal: an account that
    linked someone else's address unsigned can claim their transfer first, and
    the real sender must not be left with nothing to act on. The reviewer sees
    every account that holds the sender address, and whether it is verified,
    in GET /api/admin/deposits, and has to name who is credited.
    """
    mine = str(caller_address or "").strip()
    theirs = str(sender or "").strip()
    if case_insensitive:
        mine, theirs = mine.lower(), theirs.lower()
    body = {"error": "Transaction already claimed by another account"}
    if pending_review and mine and mine == theirs:
        verified = _positive_finite(caller_verified_at) > 0
        body.update({
            "status": "pending_review",
            "credited": False,
            "your_wallet_matches_sender": True,
            "your_wallet_verified": verified,
            "message": (
                "Another account claimed this transfer first. It was not credited: it is "
                "held for manual review, and the reviewer sees that your account holds the "
                "sender wallet" + (" and has proved it." if verified else
                                   ". Prove the wallet is yours (GET /api/agents/me/wallet/challenge) "
                                   "so the reviewer can tell you apart from the other account.")
            ),
        })
    return body


def signature_backend_status() -> dict:
    """Which signature libraries this install can actually import.

    ``{"eth": None, "sol": None}`` when both work; otherwise the value is the
    import error. Used for the startup readiness line: a missing library does
    not stop the server, it makes that chain's verification answer 503 and
    leaves every deposit from that chain in manual review.
    """
    status = {}
    try:
        from eth_account import Account  # noqa: F401
        from eth_account.messages import encode_defunct  # noqa: F401
        status["eth"] = None
    except Exception as exc:
        status["eth"] = f"{type(exc).__name__}: {exc}"
    try:
        from nacl.signing import VerifyKey  # noqa: F401
        status["sol"] = None
    except Exception as exc:
        status["sol"] = f"{type(exc).__name__}: {exc}"
    return status
