# -*- coding: utf-8 -*-
"""Settlement-answer-lost recheck against chain facts (x402 exact / EIP-3009 / Base USDC).

Why this exists: when the answer to /settle is lost, "no answer" is not "no payment".
The facilitator may already have broadcast a successful transferWithAuthorization.
Only a chain fact can decide it: an AuthorizationUsed event for (payer, nonce),
followed by the USDC contract's *next* Transfer log in that same transaction,
from that payer to our payTo, of at least the quoted amount. Any other Transfer in
that transaction can belong to another payment, so it must not count.

Zero third-party dependencies (stdlib urllib only), so the public repository stays
runnable on any machine, offline or not.
"""
from __future__ import annotations

import json
import os
import urllib.request

AUTHORIZATION_USED = "0x98de503528ee59b575ef0c0a2576a82497bfc029a5685b209e9ec333479b10a5"
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

USDC = {
    "eip155:8453": "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",   # Base mainnet
    "eip155:84532": "0x036cbd53842c5426634e7929541ec2318f3dcf7c",    # Base Sepolia
}

DEFAULT_RPCS = [
    "https://base-rpc.publicnode.com",
    "https://base.drpc.org",
    "https://mainnet.base.org",
    "https://base.llamarpc.com",
]

# Base produces a block every 2s; 6000 blocks is ~3h20m, well past any x402
# authorization window. Bounded so a public RPC never has to scan from genesis.
LOOKBACK_BLOCKS = int(os.environ.get("CHAIN_LOOKBACK_BLOCKS", "6000"))
RPC_TIMEOUT = float(os.environ.get("CHAIN_RPC_TIMEOUT", "8"))


def _rpcs() -> list[str]:
    env = os.environ.get("BASE_RPCS", "").strip()
    return [u.strip() for u in env.split(",") if u.strip()] if env else list(DEFAULT_RPCS)


def _rpc(method: str, params: list):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    last = None
    for url in _rpcs():
        try:
            req = urllib.request.Request(
                url, data=body, headers={"content-type": "application/json"})
            with urllib.request.urlopen(req, timeout=RPC_TIMEOUT) as r:
                j = json.loads(r.read())
            if j.get("result") is not None:
                return j["result"]
            last = j.get("error")
        except Exception as e:  # noqa: BLE001
            last = str(e)
    raise RuntimeError("rpc_failed:%s" % str(last)[:160])


def _pad_addr(a: str) -> str:
    return "0x" + str(a or "").lower().replace("0x", "").zfill(64)


def _pad_bytes32(v) -> str:
    """EIP-3009 nonce is bytes32; accept '0x…', plain hex, or an int.

    Never strip trailing characters: a nonce ending in 0 (1 in 16) would be
    looked up under a different topic and the paid buyer would be left waiting.
    The "0x" prefix is already removed above; only left-pad to 32 bytes.
    """
    if isinstance(v, int):
        return "0x" + format(v, "064x")
    s = str(v or "")
    if s.startswith("0x"):
        s = s[2:]
    s = s.lower()
    if not all(c in "0123456789abcdef" for c in s) or not s:
        # Non-hex nonce: hash it so the topic is still a deterministic bytes32.
        import hashlib
        s = hashlib.sha256(str(v).encode()).hexdigest()
    return "0x" + s[-64:].zfill(64)


def _addr_from_topic(t: str) -> str:
    return "0x" + str(t or "")[-40:].lower()


def find_settled_transfer(payer: str, nonce, pay_to: str, min_amount: int,
                          network: str, valid_before: int = 0) -> dict:
    """Return {'ok': True, 'tx': ..., 'amount': ...} or
    {'ok': False, 'expired': bool, 'reason': ...}.

    'expired' is decided by the chain, not by our clock: the latest block's
    timestamp must be past the authorization's validBefore with no matching
    transfer up to it. Until then the outcome is open and the buyer must not be
    offered another payment.
    """
    usdc = (USDC.get(network) or USDC["eip155:8453"]).lower()
    payer_l = str(payer or "").lower()
    payto_l = str(pay_to or "").lower()
    if not payer_l or not payto_l or min_amount is None:
        return {"ok": False, "expired": False, "reason": "missing_payment_fields"}

    try:
        latest = int(_rpc("eth_blockNumber", []), 16)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "expired": False, "reason": "rpc_unavailable:%s" % str(e)[:100]}

    query = {
        "address": usdc,
        "fromBlock": hex(max(0, latest - LOOKBACK_BLOCKS)),
        "toBlock": "latest",
        "topics": [AUTHORIZATION_USED, _pad_addr(payer_l), _pad_bytes32(nonce)],
    }
    try:
        logs = _rpc("eth_getLogs", [query]) or []
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "expired": False, "reason": "rpc_unavailable:%s" % str(e)[:100]}

    want_payer_topic = _pad_addr(payer_l)
    want_nonce_topic = _pad_bytes32(nonce)
    seen = set()
    for lg in logs:
        tx = lg.get("transactionHash")
        if not tx or tx in seen:
            continue
        seen.add(tx)
        try:
            rc = _rpc("eth_getTransactionReceipt", [tx])
        except Exception:  # noqa: BLE001
            continue
        if not rc or str(rc.get("status")) not in ("0x1", "1"):
            continue
        rlogs = rc.get("logs") or []
        # A receipt can hold several payments. Only AuthorizationUsed events
        # whose payer AND nonce are ours may start our search; taking the first
        # one in the receipt would let somebody else's payment hide ours.
        matches = [
            i for i, x in enumerate(rlogs)
            if ((x.get("address") or "").lower() == usdc
                and len(x.get("topics") or []) >= 3
                and str(x["topics"][0]).lower() == AUTHORIZATION_USED.lower()
                and str(x["topics"][1]).lower() == want_payer_topic
                and str(x["topics"][2]).lower() == want_nonce_topic)
        ]
        if not matches:
            continue
        for idx in matches:
            # The token's next Transfer after that event belongs to this payment.
            # Stop at the next AuthorizationUsed: beyond it a Transfer belongs to
            # a different payment in the same transaction.
            for x in rlogs[idx + 1:]:
                tp = x.get("topics") or []
                if (x.get("address") or "").lower() != usdc or not tp:
                    continue
                first = str(tp[0]).lower()
                if first == AUTHORIZATION_USED.lower():
                    break
                if first != TRANSFER.lower() or len(tp) < 3:
                    continue
                try:
                    val = int(x.get("data") or "0x0", 16)
                except Exception:  # noqa: BLE001
                    val = 0
                if (_addr_from_topic(tp[1]) == payer_l
                        and _addr_from_topic(tp[2]) == payto_l
                        and val >= int(min_amount)):
                    return {"ok": True, "tx": tx, "amount": val, "network": network}
                break

    expired = False
    if valid_before:
        try:
            blk = _rpc("eth_getBlockByNumber", ["latest", False]) or {}
            ts = int(blk.get("timestamp", "0x0"), 16)
            expired = ts > int(valid_before)
        except Exception:  # noqa: BLE001
            expired = False
    return {"ok": False, "expired": expired, "reason": "no_matching_transfer"}
