# -*- coding: utf-8 -*-
"""链上判定回归：nonce 尾零、单交易多支付、事件归属、金额/地址/过期判定。

对应 Optitransfer 2026-12-28 报告 Finding 2 / Finding 3 及其同类边界。
全程用 stand-in RPC，不触网、不触任何链。
"""
import unittest
from unittest import mock

import chain_recheck as CR

USDC = CR.USDC["eip155:8453"]
PAYER = "0x1111111111111111111111111111111111111111"
PAYTO = "0x230cd9cd33589bcf33cd32e5aa4f9e0c3994a63b"
OTHER = "0x2222222222222222222222222222222222222222"
TX = "0x" + "cd" * 32


def auth_log(payer, nonce, addr=USDC, tx=TX):
    return {"address": addr, "transactionHash": tx,
            "topics": [CR.AUTHORIZATION_USED, CR._pad_addr(payer), CR._pad_bytes32(nonce)]}


def transfer_log(frm, to, value, addr=USDC):
    return {"address": addr,
            "topics": [CR.TRANSFER, CR._pad_addr(frm), CR._pad_addr(to)],
            "data": hex(value)}


class FakeRPC:
    def __init__(self, rlogs, logs=None, ts=2000000001):
        self.rlogs = rlogs
        self.logs = logs if logs is not None else [
            {"transactionHash": TX, "topics": [CR.AUTHORIZATION_USED]}]
        self.ts = ts
        self.queries = []

    def __call__(self, method, params):
        if method == "eth_blockNumber":
            return "0x1000"
        if method == "eth_getLogs":
            self.queries.append(params[0])
            return self.logs
        if method == "eth_getTransactionReceipt":
            return {"status": "0x1", "logs": self.rlogs}
        if method == "eth_getBlockByNumber":
            return {"timestamp": hex(self.ts)}
        raise AssertionError("unexpected rpc " + method)


def run_lookup(nonce, rlogs, **kw):
    f = FakeRPC(rlogs, **kw)
    with mock.patch.object(CR, "_rpc", side_effect=f):
        out = CR.find_settled_transfer(PAYER, nonce, PAYTO, 2000,
                                       "eip155:8453", 2000000000)
    return out, f


class ChainRecheckTests(unittest.TestCase):

    def test_nonce_ending_in_zero_is_not_truncated(self):
        nonce = "0x" + "ab" * 31 + "00"
        want = CR._pad_bytes32(nonce)
        self.assertTrue(want.endswith("00"), "尾零被截掉了")
        out, f = run_lookup(nonce, [auth_log(PAYER, nonce), transfer_log(PAYER, PAYTO, 2000)])
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(f.queries[0]["topics"][2], want)
        self.assertEqual(out["tx"], TX)

    def test_nonce_ending_in_four_zeros(self):
        nonce = "0x" + "ab" * 30 + "0000"
        out, f = run_lookup(nonce, [auth_log(PAYER, nonce), transfer_log(PAYER, PAYTO, 2000)])
        self.assertTrue(out.get("ok"), out)
        self.assertTrue(f.queries[0]["topics"][2].endswith("0000"))

    def test_all_zero_nonce(self):
        nonce = "0x" + "00" * 32
        out, f = run_lookup(nonce, [auth_log(PAYER, nonce), transfer_log(PAYER, PAYTO, 2000)])
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(f.queries[0]["topics"][2], "0x" + "0" * 64)

    def test_other_payment_first_in_same_transaction(self):
        """Finding 3: 别人的 AuthorizationUsed + Transfer 排在前面，仍须找到我们的。"""
        nonce = "0x" + "ab" * 32
        rlogs = [auth_log(OTHER, "0x" + "99" * 32),
                 transfer_log(OTHER, PAYTO, 9999),
                 auth_log(PAYER, nonce),
                 transfer_log(PAYER, PAYTO, 2000)]
        out, _ = run_lookup(nonce, rlogs)
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out["amount"], 2000)

    def test_other_payment_after_ours_in_same_transaction(self):
        nonce = "0x" + "ab" * 32
        rlogs = [auth_log(PAYER, nonce), transfer_log(PAYER, PAYTO, 2000),
                 auth_log(OTHER, "0x" + "99" * 32), transfer_log(OTHER, PAYTO, 9999)]
        out, _ = run_lookup(nonce, rlogs)
        self.assertTrue(out.get("ok"), out)

    def test_wrong_payer_topic_does_not_start_search(self):
        nonce = "0x" + "ab" * 32
        rlogs = [auth_log(OTHER, nonce), transfer_log(PAYER, PAYTO, 2000)]
        out, _ = run_lookup(nonce, rlogs)
        self.assertFalse(out.get("ok"), out)

    def test_wrong_nonce_topic_does_not_start_search(self):
        nonce = "0x" + "ab" * 32
        rlogs = [auth_log(PAYER, "0x" + "99" * 32), transfer_log(PAYER, PAYTO, 2000)]
        out, _ = run_lookup(nonce, rlogs)
        self.assertFalse(out.get("ok"), out)

    def test_transfer_must_follow_our_authorization_used(self):
        nonce = "0x" + "ab" * 32
        rlogs = [transfer_log(PAYER, PAYTO, 2000), auth_log(PAYER, nonce)]
        out, _ = run_lookup(nonce, rlogs)
        self.assertFalse(out.get("ok"), out)

    def test_amount_below_quote_is_not_a_payment(self):
        nonce = "0x" + "ab" * 32
        rlogs = [auth_log(PAYER, nonce), transfer_log(PAYER, PAYTO, 1999)]
        out, _ = run_lookup(nonce, rlogs)
        self.assertFalse(out.get("ok"), out)

    def test_wrong_recipient_is_not_a_payment(self):
        nonce = "0x" + "ab" * 32
        rlogs = [auth_log(PAYER, nonce), transfer_log(PAYER, OTHER, 5000)]
        out, _ = run_lookup(nonce, rlogs)
        self.assertFalse(out.get("ok"), out)

    def test_non_usdc_transfer_does_not_count(self):
        nonce = "0x" + "ab" * 32
        rlogs = [auth_log(PAYER, nonce),
                 transfer_log(PAYER, PAYTO, 2000, addr=OTHER),
                 auth_log(PAYER, nonce), transfer_log(PAYER, PAYTO, 2000)]
        out, _ = run_lookup(nonce, rlogs)
        self.assertTrue(out.get("ok"), out)

    def test_expired_is_decided_by_chain_timestamp(self):
        nonce = "0x" + "ab" * 32
        out, _ = run_lookup(nonce, [], ts=2000000100)
        self.assertTrue(out.get("expired"), out)
        out2, _ = run_lookup(nonce, [], ts=1999999999)
        self.assertFalse(out2.get("expired"), out2)

    def test_missing_fields_are_rejected(self):
        self.assertFalse(CR.find_settled_transfer("", "0x1", PAYTO, 1,
                                                  "eip155:8453").get("ok"))


if __name__ == "__main__":
    unittest.main()
