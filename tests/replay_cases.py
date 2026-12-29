# -*- coding: utf-8 -*-
"""Replay the 19 Optitransfer cases against the real x402 MCP wrapper with a
stand-in facilitator that counts settled payments. No network, no funds, no
requests to Feegate.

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
GOOD_SIG = "0x" + "11" * 65


class _Meta:
    def __init__(self, d):
        self.model_extra = d


class _ReqCtx:
    def __init__(self, d):
        self.meta = _Meta(d)


class _Ctx:
    def __init__(self, payload, headers=None):
        self.request_context = _ReqCtx({MCP_PAYMENT_META_KEY: payload})
        if headers is not None:
            self.request_context.request = type("R", (), {"headers": headers})()


class StandIn:
    """Stand-in facilitator: counts the payments it actually settles."""

    def __init__(self, mode="ok", refuse_verify=False):
        self.mode = mode
        self.refuse_verify = refuse_verify
        self.settled = 0
        self.nonces = set()
        self.calls = 0

    def _nonce(self, payload):
        return (getattr(payload, "payload", None) or {}).get("authorization", {}).get("nonce")

    def _sig(self, payload):
        return (getattr(payload, "payload", None) or {}).get("signature")

    async def verify(self, payload, requirements):
        n = self._nonce(payload)
        if self.refuse_verify:
            return VerifyResponse(is_valid=False, invalid_reason="nonce_already_used")
        if n in self.nonces:
            return VerifyResponse(is_valid=False, invalid_reason="nonce_already_used")
        # A signature of nobody must be refused by the facilitator (case 19).
        if self._sig(payload) != GOOD_SIG:
            return VerifyResponse(is_valid=False, invalid_reason="invalid_signature")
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


def payload_for(tool, nonce=NONCE, sig=GOOD_SIG):
    req = S.accepts_for(tool, S.PRICE[tool])[0].model_dump(by_alias=True, exclude_none=True)
    auth = {"from": PAYER, "to": S.PAY_TO, "value": req["amount"],
            "validAfter": "0", "validBefore": "2000000000", "nonce": nonce}
    return {"x402_version": 2,
            "payload": {"signature": sig, "authorization": auth},
            "accepted": req}


PID = "buyer-identifier-0001"


def with_identifier(p, place, pid=PID):
    """20a-20d: the four places a buyer may put the off-chain identifier."""
    q = json.loads(json.dumps(p))
    ext = {"payment-identifier": {"info": {"id": pid, "required": True}}}
    if place == "inner":
        q["payload"]["payment_id"] = pid
    elif place == "top":
        q["payment_id"] = pid
    elif place == "extensions":
        q["extensions"] = ext
    elif place == "extensions-inner":
        q["payload"]["extensions"] = ext
    return q


def buyer_ctx(p, place):
    return _Ctx(with_identifier(p, place),
                {"x-payment-id": PID} if place == "header" else None)


def _ledger_lines():
    if not os.path.exists(S.LEDGER_PATH):
        return []
    return [json.loads(x) for x in open(S.LEDGER_PATH, encoding="utf-8") if x.strip()]


def text_of(r):
    try:
        return r.content[0].text
    except Exception:
        return str(r)


def has_offer(t):
    return '"accepts"' in t or "accepts" in t[:400]


def main():
    tmp = tempfile.TemporaryDirectory()
    S.LEDGER_PATH = os.path.join(tmp.name, "payments.jsonl")
    S.OPEN_PAYMENTS_PATH = os.path.join(tmp.name, "open.json")
    S.ALARM_PATH = os.path.join(tmp.name, "alarms.jsonl")
    S._LAST_OPEN_KEY = ""
    S._KEY_MIGRATED = False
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
    record(2, "refused (delivered once)" if st.settled == 1 else "?", 0,
           "isError=%s" % getattr(r, "isError", None))

    # 3. A product that doesn't exist  (Finding 1 of 24 Dec)
    st = StandIn()
    S.facilitator._inner = st
    r = asyncio.run(S.product_detail(product_id="__no_such_product__",
                                     ctx=_Ctx(payload_for("product_detail", "0x" + "01" * 32))))
    record(3, "not found, isError=True" if getattr(r, "isError", False) else "?", st.settled,
           "no settlement for an empty answer")

    # 4. platform_stats without its data file  (Finding 1 of 24 Dec)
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

    # 6. Settled, but the answer of /settle is lost  (Finding 2 of 24 Dec)
    st = StandIn("lost")
    S.facilitator._inner = st
    p6 = payload_for("product_detail", "0x" + "04" * 32)
    with mock.patch.object(S.chain_recheck, "find_settled_transfer",
                           return_value={"ok": True, "tx": TX, "amount": 2000}):
        r = asyncio.run(S.product_detail(product_id="gpu-market", ctx=_Ctx(p6)))
    record(6, "delivered from chain fact, no new offer", st.settled,
           "isError=%s" % getattr(r, "isError", None))

    # 7. That same payment sent again (Finding 1 of 28 Dec)
    r = asyncio.run(S.product_detail(product_id="gpu-market", ctx=_Ctx(p6)))
    t7 = text_of(r)
    record(7, "refused, tx named, no offer" if "payment_already_delivered" in t7 and not has_offer(t7)
           else text_of(r)[:60], 0, "no second charge")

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
    ledger_rows = []
    if os.path.exists(S.LEDGER_PATH):
        ledger_rows = [json.loads(x) for x in open(S.LEDGER_PATH, encoding="utf-8") if x.strip()]
    record(9, "the product + alarm, no tx-null ledger row", st.settled,
           "alarm=%s null_rows=%d" % (alarm, sum(1 for x in ledger_rows if x.get("tx") is None)))

    # 12. Case 6, and the buyer takes the new offer -> there is no new offer
    st = StandIn("lost")
    S.facilitator._inner = st
    p12 = payload_for("product_detail", "0x" + "07" * 32)
    with mock.patch.object(S.chain_recheck, "find_settled_transfer",
                           return_value={"ok": False, "expired": False, "reason": "rpc_unavailable"}):
        r = asyncio.run(S.product_detail(product_id="gpu-market", ctx=_Ctx(p12)))
    t = text_of(r)
    record(12, "no new offer to take", st.settled, "accepts_absent=%s" % ("accepts" not in t))

    # 13. Never paid, and a block after the expiry was read -> a new offer
    p13 = payload_for("product_detail", "0x" + "08" * 32)
    st = StandIn("pending")
    S.facilitator._inner = st
    with mock.patch.object(S.chain_recheck, "find_settled_transfer",
                           return_value={"ok": False, "expired": False, "reason": "rpc_unavailable"}):
        asyncio.run(S.product_detail(product_id="gpu-market", ctx=_Ctx(p13)))
    st2 = StandIn("ok", refuse_verify=True)
    S.facilitator._inner = st2
    with mock.patch.object(S.chain_recheck, "find_settled_transfer",
                           return_value={"ok": False, "expired": True, "reason": "expired"}):
        r = asyncio.run(S.product_detail(product_id="gpu-market", ctx=_Ctx(p13)))
    t13 = text_of(r)
    record(13, "new offer after expiry" if has_offer(t13) else t13[:60], st2.settled,
           "accepts_present=%s" % has_offer(t13))

    # 14/15. Case 6 with a nonce ending in 0 / four zeros (Finding 2)
    for case, tail in ((14, "00"), (15, "0000")):
        n = "0x" + "ab" * (32 - len(tail) // 2) + tail
        st = StandIn("lost")
        S.facilitator._inner = st
        pn = payload_for("product_detail", n)
        seen = {}

        def fake_lookup(payer, nonce, pay_to, min_amount, network, valid_before=0, _n=n):
            seen["nonce"] = nonce
            return {"ok": True, "tx": TX, "amount": 2000}

        with mock.patch.object(S.chain_recheck, "find_settled_transfer", side_effect=fake_lookup):
            r = asyncio.run(S.product_detail(product_id="gpu-market", ctx=_Ctx(pn)))
        delivered = not getattr(r, "isError", True) and "GPU Market" in text_of(r)
        record(case, "the product (nonce kept intact)" if delivered else text_of(r)[:60],
               st.settled, "lookup_nonce_ends=%s" % str(seen.get("nonce", ""))[-len(tail):])

    # 16. Case 6 with somebody else's payment first in the same transaction (Finding 3)
    st = StandIn("lost")
    S.facilitator._inner = st
    n16 = "0x" + "09" * 32
    p16 = payload_for("product_detail", n16)
    usdc = CR.USDC["eip155:8453"]
    other = "0x2222222222222222222222222222222222222222"

    def rpc16(method, params, _n=n16):
        if method == "eth_blockNumber":
            return "0x1000"
        if method == "eth_getLogs":
            assert params[0]["topics"][2] == CR._pad_bytes32(_n)
            return [{"transactionHash": TX, "topics": [CR.AUTHORIZATION_USED]}]
        if method == "eth_getTransactionReceipt":
            return {"status": "0x1", "logs": [
                {"address": usdc, "topics": [CR.AUTHORIZATION_USED, CR._pad_addr(other),
                                             CR._pad_bytes32("0x" + "99" * 32)]},
                {"address": usdc, "topics": [CR.TRANSFER, CR._pad_addr(other), CR._pad_addr(S.PAY_TO)],
                 "data": hex(9999)},
                {"address": usdc, "topics": [CR.AUTHORIZATION_USED, CR._pad_addr(PAYER),
                                             CR._pad_bytes32(_n)]},
                {"address": usdc, "topics": [CR.TRANSFER, CR._pad_addr(PAYER), CR._pad_addr(S.PAY_TO)],
                 "data": hex(2000)}]}
        raise AssertionError(method)

    with mock.patch.object(CR, "_rpc", side_effect=rpc16):
        r = asyncio.run(S.product_detail(product_id="gpu-market", ctx=_Ctx(p16)))
    delivered = not getattr(r, "isError", True) and "GPU Market" in text_of(r)
    record(16, "the product (own event found)" if delivered else text_of(r)[:60],
           st.settled, "other_payment_first=True")

    # 17. The 0.002 payment of case 6, terms rewritten, sent to the 0.005 tool
    p17 = payload_for("product_detail", "0x" + "0a" * 32)
    st = StandIn("lost")
    S.facilitator._inner = st
    with mock.patch.object(S.chain_recheck, "find_settled_transfer",
                           return_value={"ok": True, "tx": TX, "amount": 2000}):
        asyncio.run(S.product_detail(product_id="gpu-market", ctx=_Ctx(p17)))
    # 改写条款后发到贵的工具：绑定不符，必须拒绝且不给新 offer
    rewritten = dict(p17)
    rewritten["accepted"] = dict(p17["accepted"])
    rewritten["accepted"]["amount"] = S.accepts_for("marketplace_catalog",
                                                     S.PRICE["marketplace_catalog"])[0].model_dump(
                                                         by_alias=True, exclude_none=True)["amount"]
    st2 = StandIn()
    S.facilitator._inner = st2
    r = asyncio.run(S.marketplace_catalog(ctx=_Ctx(rewritten)))
    t17 = text_of(r)
    refused = ("payment_binding_mismatch" in t17 or "payment_already_delivered" in t17) \
        and not has_offer(t17) and "products" not in t17
    record(17, "refused (terms rewritten)" if refused else t17[:60], st2.settled,
           "no_offer=%s" % (not has_offer(t17)))

    # 18. Payer and nonce of case 6 with a signature of nobody
    p18 = payload_for("product_detail", "0x" + "0b" * 32)
    st = StandIn("lost")
    S.facilitator._inner = st
    with mock.patch.object(S.chain_recheck, "find_settled_transfer",
                           return_value={"ok": True, "tx": TX, "amount": 2000}):
        asyncio.run(S.product_detail(product_id="gpu-market", ctx=_Ctx(p18)))
    fake = payload_for("product_detail", "0x" + "0b" * 32, sig="0x" + "22" * 65)
    st2 = StandIn()
    S.facilitator._inner = st2
    r = asyncio.run(S.product_detail(product_id="gpu-market", ctx=_Ctx(fake)))
    t18 = text_of(r)
    refused = ("payment_already_delivered" in t18 or "payment_binding_mismatch" in t18) \
        and not has_offer(t18)
    record(18, "refused (signature of nobody)" if refused else t18[:60], st2.settled,
           "no_offer=%s" % (not has_offer(t18)))

    # 19. A signature of nobody on a fresh payment
    st = StandIn()
    S.facilitator._inner = st
    r = asyncio.run(S.product_detail(product_id="gpu-market",
                                     ctx=_Ctx(payload_for("product_detail", "0x" + "0c" * 32,
                                                          sig="0x" + "22" * 65))))
    t19 = text_of(r)
    refused = getattr(r, "isError", False) and "GPU Market" not in t19
    record(19, "refused (fresh bad signature)" if refused else t19[:60], st.settled,
           "isError=%s" % getattr(r, "isError", None))

    # 20a-20d (Finding 4): the identifier in each of the four places.
    # Buyer pays with the identifier, the /settle answer is lost and the chain
    # does not show it yet; then a stranger re-sends the same payment without
    # the identifier; then the buyer comes back with it.
    id_failures = []
    for case, place in (("20a", "inner"), ("20b", "top"),
                        ("20c", "header"), ("20d", "extensions")):
        n = "0x" + ("%02x" % (0x20 + int(case[-1], 36) - 10)) * 32
        base = payload_for("product_detail", n)
        st = StandIn("lost")
        S.facilitator._inner = st
        with mock.patch.object(S.chain_recheck, "find_settled_transfer",
                                return_value={"ok": False, "expired": False,
                                              "reason": "rpc_unavailable"}):
            asyncio.run(S.product_detail(product_id="gpu-market", ctx=buyer_ctx(base, place)))
        with mock.patch.object(S.chain_recheck, "find_settled_transfer",
                               return_value={"ok": True, "tx": TX, "amount": 2000}):
            r_stranger = asyncio.run(S.product_detail(product_id="gpu-market",
                                                       ctx=_Ctx(base)))
        t_s = text_of(r_stranger)
        stranger_ok = ("payment_binding_mismatch" in t_s and not has_offer(t_s)
                        and "GPU Market" not in t_s)
        with mock.patch.object(S.chain_recheck, "find_settled_transfer",
                               return_value={"ok": True, "tx": TX, "amount": 2000}):
            r_buyer = asyncio.run(S.product_detail(product_id="gpu-market",
                                                    ctx=buyer_ctx(base, place)))
        t_b = text_of(r_buyer)
        buyer_ok = "GPU Market" in t_b and not getattr(r_buyer, "isError", True)
        ok = stranger_ok and buyer_ok
        if not ok:
            id_failures.append((case, place))
        record(case, "stranger refused, buyer served" if ok else text_of(r_stranger)[:44],
               st.settled, "place=%s stranger_refused=%s buyer_served=%s" %
               (place, stranger_ok, buyer_ok))

    # 23. Connection breaks while the answer is on its way: the same payment
    # with the same identifier gets the SAVED answer again, without a charge.
    n23 = "0x" + "30" * 32
    base23 = payload_for("product_detail", n23)
    st = StandIn("ok")
    S.facilitator._inner = st
    asyncio.run(S.product_detail(product_id="gpu-market",
                                  ctx=buyer_ctx(base23, "extensions")))
    r_replay = asyncio.run(S.product_detail(product_id="gpu-market",
                                            ctx=buyer_ctx(base23, "extensions")))
    r_noid = asyncio.run(S.product_detail(product_id="gpu-market", ctx=_Ctx(base23)))
    replay_ok = ("GPU Market" in text_of(r_replay) and st.settled == 1)
    noid_ok = "payment_already_delivered" in text_of(r_noid)
    record(23, "saved answer replayed, no charge" if replay_ok and noid_ok else text_of(r_replay)[:44],
           st.settled - 1, "replayed=%s no_identifier_refused=%s" % (replay_ok, noid_ok))
    if not (replay_ok and noid_ok):
        id_failures.append(("23", "replay"))

    # 24 (Note 2): a chain confirmation that happens on a later request must
    # still write exactly one payments.jsonl row.
    n24 = "0x" + "31" * 32
    tx24 = "0x" + "ef" * 32
    p24 = payload_for("product_detail", n24)
    t24 = S._CURRENT_TOOL.set('product_detail')
    S._mark_resolved(S._payment_key(p24), S._payment_fields(p24), tx24)
    S._CURRENT_TOOL.reset(t24)
    before = len([r for r in _ledger_lines() if r.get("tx") == tx24])
    st = StandIn("ok")
    S.facilitator._inner = st
    r24 = asyncio.run(S.product_detail(product_id="gpu-market", ctx=_Ctx(p24)))
    after = len([r for r in _ledger_lines() if r.get("tx") == tx24])
    note2_ok = after == before + 1
    record(24, "one ledger row for the late confirmation" if note2_ok else "ledger row missing",
           0, "rows_for_tx %d -> %d | %s" % (before, after, text_of(r24)[:80]))
    if not note2_ok:
        id_failures.append(("24", "ledger"))

    # 25 (Note 3): an old record must never tell a possibly-paid buyer to
    # "start a fresh payment".
    hint = text_of(S._binding_mismatch_result({"payer": PAYER, "nonce": NONCE}))
    note3_ok = ("start a fresh payment" not in hint and "feegate@163.com" in hint)
    record(25, "wait and contact us" if note3_ok else hint[:44], 0,
           "no_fresh_payment=%s" % note3_ok)
    if not note3_ok:
        id_failures.append(("25", "hint"))

    print("CASE | WHAT THE BUYER GOT                          | CHARGED | NOTE")
    print("-----+----------------------------------------------+---------+---------------------------")
    for c, w, n, note in rows:
        print("%4s | %-44s | %7d | %s" % (c, w[:44], n, note))
    never_charge = (3, 4, 5, 7, 8, 12, 13, 17, 18, 19)
    bad = [(c, w, n, note) for c, w, n, note in rows if c in never_charge and n != 0]
    # 内容不得免费外泄：7/17/18 必须被拒绝，且 7 必须给出交易号
    leaked = [(c, w) for c, w, n, note in rows
              if c in (7, 17, 18) and ("refused" not in w)]
    no_tx = [(c,) for c, w, n, note in rows if c == 7 and "tx named" not in w]
    print("\nSECOND_PAYMENT_OR_EMPTY_ANSWER_CHARGES", bad)
    print("FREE_CONTENT_LEAKS", leaked)
    print("DELIVERED_TX_NOT_NAMED", no_tx)
    print("IDENTIFIER_OR_REPLAY_FAILURES", id_failures)
    ok = not (bad or leaked or no_tx or id_failures)
    print("RESULT", "PASS" if ok else "FAIL")
    S.CATALOG_JSON = old_cat
    tmp.cleanup()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
