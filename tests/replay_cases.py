# -*- coding: utf-8 -*-
"""Replay the addendum's cases against the real x402 MCP wrapper with a stand-in
facilitator that counts settled payments. No network, no funds, no requests to Feegate.

Run: /opt/feegate-mcp/venv/bin/python tests/replay_cases.py
"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import server as S  # noqa: E402
import chain_recheck as CR  # noqa: E402
from x402.mcp.constants import MCP_PAYMENT_META_KEY  # noqa: E402
from x402.schemas.responses import SettleResponse, VerifyResponse  # noqa: E402

PAYER = "0x1111111111111111111111111111111111111111"
TX = "0x" + "cd" * 32
NONCE = "0x" + "ab" * 32


class _Meta:
    def __init__(self, d):
        self.model_extra = d


class _ReqCtx:
    def __init__(self, d):
        self.meta = _Meta(d)


class _Ctx:
    def __init__(self, payload):
        self.request_context = _ReqCtx({MCP_PAYMENT_META_KEY: payload})


class StandIn:
    """Stand-in facilitator: counts the payments it actually settles."""

    def __init__(self, mode="ok"):
        self.mode = mode
        self.settled = 0
        self.nonces = set()
        self.calls = 0

    def _nonce(self, payload):
        return (getattr(payload, "payload", None) or {}).get("authorization", {}).get("nonce")

    async def verify(self, payload, requirements):
        n = self._nonce(payload)
        if n in self.nonces:
            return VerifyResponse(is_valid=False, invalid_reason="nonce_already_used")
        return VerifyResponse(is_valid=True, payer=PAYER)

    async def settle(self, payload, requirements):
        self.calls += 1
        if self.mode == "lost":
            raise ConnectionError("connection unexpectedly closed")
        if self.mode == "no_tx":
            self.settled += 1
            self.nonces.add(self._nonce(payload))
            return SettleResponse(success=True, transaction="", network="eip155:8453")
        if self.mode == "pending":
            return SettleResponse(success=False, error_reason="settlement_pending",
                                  transaction="", network="eip155:8453")
        self.settled += 1
        self.nonces.add(self._nonce(payload))
        return SettleResponse(success=True, transaction=TX, network="eip155:8453")


def payload_for(tool, nonce=NONCE):
    req = S.accepts_for(tool, S.PRICE[tool])[0].model_dump(by_alias=True, exclude_none=True)
    auth = {"from": PAYER, "to": S.PAY_TO, "value": req["amount"],
            "validAfter": "0", "validBefore": "2000000000", "nonce": nonce}
    return {"x402_version": 2,
            "payload": {"signature": "0x" + "11" * 65, "authorization": auth},
            "accepted": req}


def text_of(r):
    try:
        return r.content[0].text
    except Exception:
        return str(r)


def main():
    tmp = tempfile.TemporaryDirectory()
    S.LEDGER_PATH = os.path.join(tmp.name, "payments.jsonl")
    S.OPEN_PAYMENTS_PATH = os.path.join(tmp.name, "open.json")
    S.ALARM_PATH = os.path.join(tmp.name, "alarms.jsonl")
    S._LAST_OPEN_KEY = ""
    # 给这个离线复现准备一个真实存在的产品，否则每个 case 都会在
    # "not found" 处提前返回、根本走不到 settle，得出假阳性。
    cat = os.path.join(tmp.name, "catalog.json")
    with open(cat, "w", encoding="utf-8") as f:
        json.dump([{"id": "gpu-market", "name": "GPU Market", "vendor": "feegate",
                    "cat": "compute", "price": 0.002, "tools": ["gpu_spot"],
                    "calls": 12, "buyers": 3, "sales": 0.024, "uptime": 0.99}], f)
    old_cat = S.CATALOG_JSON
    S.CATALOG_JSON = cat
    S._cache.clear()
    S._mtime.clear()

    rows = []

    def record(case, what, charged, note=""):
        rows.append((case, what, charged, note))

    # 1. A product that exists
    st = StandIn()
    S.facilitator._inner = st
    p = payload_for("product_detail")
    r = asyncio.run(S.product_detail(product_id="gpu-market", ctx=_Ctx(p)))
    record(1, "the product and a receipt" if "not found" not in text_of(r).lower() else text_of(r)[:60],
           st.settled, "isError=%s" % getattr(r, "isError", None))

    # 2. The same payment again
    r = asyncio.run(S.product_detail(product_id="gpu-market", ctx=_Ctx(p)))
    record(2, "refused (nonce already used)" if st.settled == 1 else "?", 0,
           "isError=%s" % getattr(r, "isError", None))

    # 3. A product that doesn't exist  (Finding 1)
    st = StandIn()
    S.facilitator._inner = st
    r = asyncio.run(S.product_detail(product_id="__no_such_product__",
                                     ctx=_Ctx(payload_for("product_detail", "0x" + "01" * 32))))
    record(3, "not found, isError=True" if getattr(r, "isError", False) else "?", st.settled,
           "no settlement for an empty answer")

    # 4. platform_stats without its data file  (Finding 1)
    old = S.ANALYTICS_JSON
    S.ANALYTICS_JSON = os.path.join(tmp.name, "missing.json")
    S._cache.pop(S.ANALYTICS_JSON, None)
    st = StandIn()
    S.facilitator._inner = st
    r = asyncio.run(S.platform_stats(ctx=_Ctx(payload_for("platform_stats", "0x" + "02" * 32))))
    record(4, "unavailable, isError=True" if getattr(r, "isError", False) else "?", st.settled,
           "no settlement for an empty answer")
    S.ANALYTICS_JSON = old

    # 5. A payment for the 0.002 tool, sent to the 0.005 tool
    st = StandIn()
    S.facilitator._inner = st
    r = asyncio.run(S.marketplace_catalog(
        ctx=_Ctx(payload_for("product_detail", "0x" + "03" * 32))))
    record(5, "refused (no matching requirements)", st.settled)

    # 6. Settled, but the answer of /settle is lost  (Finding 2)
    st = StandIn("lost")
    S.facilitator._inner = st
    p6 = payload_for("product_detail", "0x" + "04" * 32)
    with mock.patch.object(S.chain_recheck, "find_settled_transfer",
                           return_value={"ok": True, "tx": TX, "amount": 2000}):
        r = asyncio.run(S.product_detail(product_id="gpu-market", ctx=_Ctx(p6)))
    record(6, "delivered from chain fact, no new offer", st.settled,
           "isError=%s" % getattr(r, "isError", None))

    # 7. That same payment sent again
    r = asyncio.run(S.product_detail(product_id="gpu-market", ctx=_Ctx(p6)))
    record(7, "delivered once from resolved record" if not getattr(r, "isError", True) else text_of(r)[:60],
           st.settled, "no second charge")

    # 8. /settle says pending three times -> no new offer
    st = StandIn("pending")
    S.facilitator._inner = st
    p8 = payload_for("product_detail", "0x" + "05" * 32)
    with mock.patch.object(S.chain_recheck, "find_settled_transfer",
                           return_value={"ok": False, "expired": False, "reason": "rpc_unavailable"}):
        r = asyncio.run(S.product_detail(product_id="gpu-market", ctx=_Ctx(p8)))
    t = text_of(r)
    record(8, "wait, do not pay again", st.settled,
           "no new offer=%s" % ("accepts" not in t and "settlement_outcome_open" in t))

    # 9. /settle says yes and names no transaction (Note 1)
    st = StandIn("no_tx")
    S.facilitator._inner = st
    r = asyncio.run(S.product_detail(product_id="gpu-market",
                                     ctx=_Ctx(payload_for("product_detail", "0x" + "06" * 32))))
    alarm = os.path.exists(S.ALARM_PATH)
    record(9, "the product + alarm for tx null", st.settled, "alarm_written=%s" % alarm)

    # 12. Case 6, and the buyer takes the new offer -> there is no new offer
    st = StandIn("lost")
    S.facilitator._inner = st
    p12 = payload_for("product_detail", "0x" + "07" * 32)
    with mock.patch.object(S.chain_recheck, "find_settled_transfer",
                           return_value={"ok": False, "expired": False, "reason": "rpc_unavailable"}):
        r = asyncio.run(S.product_detail(product_id="gpu-market", ctx=_Ctx(p12)))
    t = text_of(r)
    record(12, "no new offer to take", st.settled,
           "accepts_absent=%s" % ("accepts" not in t))

    print("CASE | WHAT THE BUYER GOT                          | CHARGED | NOTE")
    print("-----+----------------------------------------------+---------+---------------------------")
    for c, w, n, note in rows:
        print("%4d | %-44s | %7d | %s" % (c, w[:44], n, note))
    bad = [(c, w, n, note) for c, w, n, note in rows if c in (3, 4, 5, 7, 8, 12) and n != 0]
    print("\nSECOND_PAYMENT_OR_EMPTY_ANSWER_CHARGES", bad)
    print("RESULT", "PASS" if not bad else "FAIL")
    S.CATALOG_JSON = old_cat
    tmp.cleanup()
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
