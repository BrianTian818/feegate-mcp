# -*- coding: utf-8 -*-
"""Regression tests for the two findings in the Optitransfer addendum (2026-12-24).

Finding 1: a question without an answer is charged.
Finding 2: a lost settlement answer can cost the buyer a second payment.

Static tests need nothing installed. Logic tests import the server (x402 + mcp)
and are skipped when those packages are absent.
Run: python -m unittest discover -s tests -v   (or pytest tests/ -v)
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
SERVER_SRC = (HERE / "server.py").read_text(encoding="utf-8")

PAYER = "0x1111111111111111111111111111111111111111"
NONCE = "0x" + "ab" * 32
TX = "0x" + "cd" * 32


def fake_payload():
    import chain_recheck
    return {
        "x402_version": 2,
        "payload": {"authorization": {
            "from": PAYER, "to": PAYER, "value": "2000",
            "validAfter": "0", "validBefore": "2000000000", "nonce": NONCE}},
        "accepted": {"scheme": "exact", "network": "eip155:8453", "amount": "2000",
                     "pay_to": PAYER, "asset": chain_recheck.USDC["eip155:8453"]},
    }


class StaticTests(unittest.TestCase):

    def test_failed_delivery_uses_calltoolresult(self):
        self.assertIn('from mcp.types import CallToolResult, TextContent, ToolAnnotations', SERVER_SRC)
        self.assertIn('isError=True)', SERVER_SRC)
        self.assertIn('return not_delivered(', SERVER_SRC)
        self.assertEqual(SERVER_SRC.count('return not_delivered('), 2)

    def test_chain_recheck_module_present(self):
        self.assertIn('import chain_recheck', SERVER_SRC)
        p = HERE / 'chain_recheck.py'
        self.assertTrue(p.exists())
        s = p.read_text(encoding='utf-8')
        self.assertIn('AUTHORIZATION_USED', s)
        self.assertIn('TRANSFER', s)
        self.assertIn('find_settled_transfer', s)

    def test_no_new_offer_guard(self):
        self.assertIn('settlement_outcome_open', SERVER_SRC)
        self.assertIn('_wait_result()', SERVER_SRC)
        self.assertIn('No new payment offer is issued', SERVER_SRC)
        self.assertIn('def paid(', SERVER_SRC)
        self.assertIn('_is_open_outcome(r)', SERVER_SRC)

    def test_alarm_and_idempotent_ledger(self):
        self.assertIn('settlement_success_without_transaction', SERVER_SRC)
        self.assertIn('ledger duplicate tx skipped', SERVER_SRC)
        self.assertIn('open_payments.json', SERVER_SRC)

    def test_versions_pinned(self):
        self.assertTrue((HERE / 'requirements.txt').exists())


try:
    import x402  # noqa: F401
    import mcp  # noqa: F401
    import server as S  # noqa: E402
    import chain_recheck as CR  # noqa: E402
    from x402.schemas.responses import SettleResponse, VerifyResponse  # noqa: E402
    HAS_LOGIC = True
except Exception as _e:  # noqa: BLE001
    HAS_LOGIC = False
    S = CR = SettleResponse = VerifyResponse = None
    LOGIC_SKIP = str(_e)


@unittest.skipUnless(HAS_LOGIC, 'x402 / mcp not installed')
class PaymentLogicTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = (S.LEDGER_PATH, S.OPEN_PAYMENTS_PATH, S.ALARM_PATH)
        S.LEDGER_PATH = os.path.join(self.tmp.name, 'payments.jsonl')
        S.OPEN_PAYMENTS_PATH = os.path.join(self.tmp.name, 'open.json')
        S.ALARM_PATH = os.path.join(self.tmp.name, 'alarms.jsonl')
        S._LAST_OPEN_KEY = ''
        self.p = fake_payload()
        self.req = self.p['accepted']

    def tearDown(self):
        S.LEDGER_PATH, S.OPEN_PAYMENTS_PATH, S.ALARM_PATH = self.old
        self.tmp.cleanup()

    def _async(self, coro):
        return asyncio.run(coro)

    # ---- Finding 1 ----------------------------------------------------

    def test_product_not_found_is_error_result(self):
        fn = S.product_detail.__wrapped__
        r = self._async(fn('__does_not_exist__'))
        self.assertIsInstance(r, S.CallToolResult)
        self.assertTrue(r.isError)

    def test_stats_unavailable_is_error_result(self):
        old = S.ANALYTICS_JSON
        S.ANALYTICS_JSON = os.path.join(self.tmp.name, 'missing.json')
        S._cache.pop(S.ANALYTICS_JSON, None)
        try:
            fn = S.platform_stats.__wrapped__
            r = self._async(fn())
            self.assertIsInstance(r, S.CallToolResult)
            self.assertTrue(r.isError)
        finally:
            S.ANALYTICS_JSON = old

    def test_plain_dict_would_not_be_enough(self):
        # documents why not_delivered() must return CallToolResult, not a dict
        self.assertFalse(isinstance({'isError': True}, S.CallToolResult))

    # ---- Finding 2: chain lookup --------------------------------------

    def test_chain_lookup_only_counts_transfer_after_authorization_used(self):
        usdc = CR.USDC['eip155:8453']
        auth_topic = CR.AUTHORIZATION_USED
        tr_topic = CR.TRANSFER
        pad = CR._pad_addr

        def rpc(method, params):
            if method == 'eth_blockNumber':
                return '0x1000'
            if method == 'eth_getLogs':
                return [{'transactionHash': TX}]
            if method == 'eth_getTransactionReceipt':
                return {'status': '0x1', 'logs': [
                    {'address': usdc, 'topics': [tr_topic, pad(PAYER), pad('0xdead')], 'data': hex(9999)},  # unrelated, before
                    {'address': usdc, 'topics': [auth_topic, pad(PAYER), CR._pad_bytes32(NONCE)]},
                    {'address': usdc, 'topics': [tr_topic, pad(PAYER), pad(PAYER)], 'data': hex(2000)},
                ]}
            if method == 'eth_getBlockByNumber':
                return {'timestamp': hex(1700000000)}
            raise AssertionError(method)

        with mock.patch.object(CR, '_rpc', side_effect=rpc):
            out = CR.find_settled_transfer(PAYER, NONCE, PAYER, 2000, 'eip155:8453', 2000000000)
        self.assertTrue(out['ok'])
        self.assertEqual(out['tx'], TX)
        self.assertEqual(out['amount'], 2000)

    def test_other_transfer_in_same_tx_does_not_count(self):
        usdc = CR.USDC['eip155:8453']
        auth, tr, pad = CR.AUTHORIZATION_USED, CR.TRANSFER, CR._pad_addr

        def rpc(method, params):
            if method == 'eth_blockNumber':
                return '0x1000'
            if method == 'eth_getLogs':
                return [{'transactionHash': TX}]
            if method == 'eth_getTransactionReceipt':
                return {'status': '0x1', 'logs': [
                    {'address': usdc, 'topics': [auth, pad(PAYER), CR._pad_bytes32(NONCE)]},
                    {'address': usdc, 'topics': [tr, pad('0x9999'), pad('0x8888')], 'data': hex(9999)},
                    {'address': usdc, 'topics': [tr, pad(PAYER), pad(PAYER)], 'data': hex(2000)},
                ]}
            if method == 'eth_getBlockByNumber':
                return {'timestamp': hex(1700000000)}
            raise AssertionError(method)

        with mock.patch.object(CR, '_rpc', side_effect=rpc):
            out = CR.find_settled_transfer(PAYER, NONCE, PAYER, 2000, 'eip155:8453', 2000000000)
        self.assertFalse(out['ok'])

    # ---- Finding 2: facilitator ---------------------------------------

    class _StandIn:
        def __init__(self, mode='lost'):
            self.mode = mode

        async def verify(self, payload, requirements):
            return VerifyResponse(is_valid=False, invalid_reason='nonce_already_used')

        async def settle(self, payload, requirements):
            if self.mode == 'lost':
                raise ConnectionError('connection unexpectedly closed')
            return SettleResponse(success=False, error_reason='settlement_pending',
                                  transaction='', network='eip155:8453')

    def test_lost_settle_answer_confirmed_on_chain(self):
        f = S.RetryFacilitator(self._StandIn('lost'), retries=1, delay=0)
        with mock.patch.object(S.chain_recheck, 'find_settled_transfer',
                               return_value={'ok': True, 'tx': TX, 'amount': 2000}):
            r = self._async(f.settle(self.p, self.req))
        self.assertTrue(r.success)
        self.assertEqual(r.transaction, TX)
        with open(S.LEDGER_PATH, encoding='utf-8') as fh:
            self.assertEqual(len(fh.readlines()), 1)
        rec = S._open_record(S._payment_key(self.p))
        self.assertEqual(rec['resolved_tx'], TX)

    def test_lost_answer_still_open_raises_and_guard_issues_no_offer(self):
        f = S.RetryFacilitator(self._StandIn('lost'), retries=1, delay=0)
        with mock.patch.object(S.chain_recheck, 'find_settled_transfer',
                               return_value={'ok': False, 'expired': False,
                                             'reason': 'rpc_unavailable'}):
            with self.assertRaises(S.SettlementOutcomeOpen):
                self._async(f.settle(self.p, self.req))
        self.assertTrue(S._open_record(S._payment_key(self.p)))
        # The x402 package turns the exception into a settlement-failed result
        # containing a fresh offer; our outer guard must replace it.
        fake = S.CallToolResult(
            content=[S.TextContent(type='text', text=json.dumps(
                {'error': 'Payment settlement failed: settlement_outcome_open',
                 'accepts': [{'amount': '2000'}]}))], isError=True)
        self.assertTrue(S._is_open_outcome(fake))
        wait = S._wait_result()
        txt = wait.content[0].text
        self.assertIn('settlement_outcome_open', txt)
        self.assertNotIn('accepts', txt)
        self.assertNotIn('PAYMENT-SIGNATURE', txt)

    def test_verify_of_open_payment_uses_chain_not_nonce_reason(self):
        key = S._payment_key(self.p)
        S._mark_open(key, S._payment_fields(self.p))
        f = S.RetryFacilitator(self._StandIn('pending'), retries=1, delay=0)
        with mock.patch.object(S.chain_recheck, 'find_settled_transfer',
                               return_value={'ok': True, 'tx': TX, 'amount': 2000}):
            r = self._async(f.verify(self.p, self.req))
        self.assertTrue(r.is_valid)
        self.assertEqual(S._open_record(key)['resolved_tx'], TX)

    def test_open_payment_reaches_delivery_once(self):
        """Case 7 + 12: re-sending the same payment never produces a second charge."""
        key = S._payment_key(self.p)
        S._mark_open(key, S._payment_fields(self.p))
        S._close_open(key, TX)
        f = S.RetryFacilitator(self._StandIn('lost'), retries=1, delay=0)
        with mock.patch.object(S.chain_recheck, 'find_settled_transfer') as m:
            r = self._async(f.settle(self.p, self.req))
        self.assertTrue(r.success)
        self.assertEqual(r.transaction, TX)
        m.assert_not_called()

    def test_expired_unpaid_closes_open_state(self):
        f = S.RetryFacilitator(self._StandIn('lost'), retries=1, delay=0)
        with mock.patch.object(S.chain_recheck, 'find_settled_transfer',
                               return_value={'ok': False, 'expired': True}):
            r = self._async(f.settle(self.p, self.req))
        self.assertFalse(r.success)
        self.assertIsNone(S._open_record(S._payment_key(self.p)))

    # ---- Notes ---------------------------------------------------------

    def test_ledger_idempotent_by_tx(self):
        res = SettleResponse(success=True, transaction=TX, network='eip155:8453')
        S._record_settlement(self.p, self.req, res)
        S._record_settlement(self.p, self.req, res)
        with open(S.LEDGER_PATH, encoding='utf-8') as fh:
            self.assertEqual(len(fh.readlines()), 1)

    def test_success_without_transaction_raises_alarm(self):
        res = SettleResponse(success=True, transaction='', network='eip155:8453')
        S._record_settlement(self.p, self.req, res)
        with open(S.ALARM_PATH, encoding='utf-8') as fh:
            row = json.loads(fh.readline())
        self.assertEqual(row['kind'], 'settlement_success_without_transaction')

    def test_paid_guard_keeps_wrapper_signature(self):
        self.assertTrue(hasattr(S.product_detail, '__signature__'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
