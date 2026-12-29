# -*- coding: utf-8 -*-
"""Regression tests for the 29 December report: Finding 4, Notes 2 and 3.

Finding 4: the off-chain payment identifier was read from one place of four.
Notes: income missing from payments.jsonl when a chain confirmation happens on
a later request; and a refusal that told a possibly-paid buyer to start a fresh
payment.

Run: python -m unittest tests.test_identifier_replay -v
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
PID = "buyer-identifier-0001"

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


def base_payload():
    import chain_recheck
    return {
        "x402_version": 2,
        "payload": {"authorization": {
            "from": PAYER, "to": PAYER, "value": "2000",
            "validAfter": "0", "validBefore": "2000000000", "nonce": NONCE}},
        "accepted": {"scheme": "exact", "network": "eip155:8453", "amount": "2000",
                     "pay_to": PAYER, "asset": chain_recheck.USDC["eip155:8453"]},
    }


def with_identifier(place):
    """20a-20d: the four places a buyer may put the identifier."""
    p = base_payload()
    ext = {"payment-identifier": {"info": {"id": PID, "required": True}}}
    if place == "inner":
        p["payload"]["payment_id"] = PID
    elif place == "top":
        p["payment_id"] = PID
    elif place == "header":
        p["__header__"] = PID
    elif place == "extensions":
        p["extensions"] = ext
    elif place == "extensions-inner":
        p["payload"]["extensions"] = ext
    elif place == "extensions-accepted":
        p["accepted"]["extensions"] = ext
    return p


@unittest.skipUnless(HAS_LOGIC, 'x402 / mcp not installed')
class IdentifierTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = (S.LEDGER_PATH, S.OPEN_PAYMENTS_PATH, S.ALARM_PATH)
        S.LEDGER_PATH = os.path.join(self.tmp.name, 'payments.jsonl')
        S.OPEN_PAYMENTS_PATH = os.path.join(self.tmp.name, 'open.json')
        S.ALARM_PATH = os.path.join(self.tmp.name, 'alarms.jsonl')
        S._LAST_OPEN_KEY = ''
        S._CURRENT_PAYMENT_ID.set('')
        S._CURRENT_TOOL.set('')

    def tearDown(self):
        S.LEDGER_PATH, S.OPEN_PAYMENTS_PATH, S.ALARM_PATH = self.old
        S._CURRENT_PAYMENT_ID.set('')
        S._CURRENT_TOOL.set('')
        self.tmp.cleanup()

    # ---- Finding 4 ----------------------------------------------------

    def test_identifier_read_from_all_four_places(self):
        for place in ('inner', 'top', 'extensions', 'extensions-inner',
                      'extensions-accepted'):
            p = with_identifier(place)
            self.assertEqual(S._payment_fields(p)['payment_id'], PID, place)
        # The header arrives outside the payment object, through the context var.
        S._CURRENT_PAYMENT_ID.set(PID)
        self.assertEqual(S._payment_fields(base_payload())['payment_id'], PID)

    def test_protocol_extension_is_preferred_over_other_sources(self):
        p = with_identifier('extensions')
        p['payment_id'] = 'someone-else'
        self.assertEqual(S._payment_fields(p)['payment_id'], PID)

    def test_stranger_without_identifier_cannot_take_open_payment(self):
        key = S._payment_key(base_payload())
        S._mark_open(key, S._payment_fields(with_identifier('extensions')))
        rec = S._open_record(key)
        self.assertEqual(rec['payment_id'], PID)
        f_stranger = S._payment_fields(base_payload())
        self.assertFalse(S._binding_matches(rec, f_stranger))
        r = S._binding_mismatch_result(rec)
        text = r.content[0].text
        self.assertIn('payment_binding_mismatch', text)
        self.assertNotIn('start a fresh payment', text)
        self.assertTrue(S._binding_matches(rec, S._payment_fields(with_identifier('extensions'))))

    def test_stranger_cannot_take_payment_when_identifier_is_a_header(self):
        S._CURRENT_PAYMENT_ID.set(PID)
        key = S._payment_key(base_payload())
        S._mark_open(key, S._payment_fields(base_payload()))
        rec = S._open_record(key)
        self.assertEqual(rec['payment_id'], PID)
        S._CURRENT_PAYMENT_ID.set('')
        self.assertFalse(S._binding_matches(rec, S._payment_fields(base_payload())))

    # ---- saved answer --------------------------------------------------

    def test_answer_roundtrip(self):
        r = S.CallToolResult(
            content=[S.TextContent(type='text', text='the product')], isError=False,
            structuredContent={'ok': True})
        a = S._serialize_answer(r)
        self.assertIsInstance(a, dict)
        back = S._restore_answer(a)
        self.assertEqual(back.content[0].text, 'the product')
        self.assertEqual(back.structuredContent, {'ok': True})
        self.assertFalse(back.isError)

    def test_same_identifier_replays_saved_answer_without_charge(self):
        f = S._payment_fields(with_identifier('extensions'))
        key = S._payment_key(base_payload())
        r = S.CallToolResult(
            content=[S.TextContent(type='text', text='the paid product')], isError=False)
        S._mark_delivered(key, f, S._serialize_answer(r))
        rec = S._open_record(key)
        self.assertEqual(rec['payment_id'], PID)
        self.assertIn('answer', rec)
        out = S._replay_or_refuse(rec, f)
        self.assertEqual(out.content[0].text, 'the paid product')
        self.assertFalse(getattr(out, 'isError', False))
        self.assertNotIn('accepts', out.content[0].text)

    def test_no_identifier_or_another_one_is_refused_and_tx_named(self):
        f = S._payment_fields(with_identifier('extensions'))
        key = S._payment_key(base_payload())
        S._mark_resolved(key, f, TX)
        S._mark_delivered(key, f, S._serialize_answer(S.CallToolResult(
            content=[S.TextContent(type='text', text='the paid product')], isError=False)))
        rec = S._open_record(key)
        for cur in (S._payment_fields(base_payload()),
                    S._payment_fields(with_identifier('top')) | {'payment_id': 'other-id'}):
            out = S._replay_or_refuse(rec, cur)
            text = out.content[0].text
            self.assertIn('payment_already_delivered', text)
            self.assertIn(TX, text)
            self.assertTrue(getattr(out, 'isError', False))

    def test_no_identifier_saved_no_answer(self):
        """Without an identifier there is nothing safe to replay."""
        f = S._payment_fields(base_payload())
        key = S._payment_key(base_payload())
        S._mark_delivered(key, f, S._serialize_answer(S.CallToolResult(
            content=[S.TextContent(type='text', text='x')], isError=False)))
        rec = S._open_record(key)
        self.assertNotIn('answer', rec)
        out = S._replay_or_refuse(rec, f)
        self.assertIn('payment_already_delivered', out.content[0].text)

    # ---- Note 2 --------------------------------------------------------

    def test_resolved_tx_settle_branch_writes_ledger(self):
        p = base_payload()
        f = S._payment_fields(p)
        key = S._payment_key(p)
        S._mark_resolved(key, f, TX)
        self.assertFalse(os.path.exists(S.LEDGER_PATH))

        class StandIn:
            async def verify(self, payload, requirements):
                return VerifyResponse(is_valid=True, payer=PAYER)

            async def settle(self, payload, requirements):
                raise AssertionError('must not settle twice')

        fac = S.RetryFacilitator(StandIn(), retries=1, delay=0)
        with mock.patch.object(S.chain_recheck, 'find_settled_transfer') as m:
            r = asyncio.run(fac.settle(p, [p['accepted']]))
        m.assert_not_called()
        self.assertTrue(r.success)
        self.assertEqual(r.transaction, TX)
        with open(S.LEDGER_PATH, encoding='utf-8') as fh:
            rows = [json.loads(x) for x in fh if x.strip()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['tx'], TX)
        # idempotent: a second return of the same payment adds no row
        asyncio.run(fac.settle(p, [p['accepted']]))
        with open(S.LEDGER_PATH, encoding='utf-8') as fh:
            self.assertEqual(len([x for x in fh if x.strip()]), 1)

    # ---- Note 3 --------------------------------------------------------

    def test_legacy_record_hint_tells_buyer_to_wait(self):
        for rec in (None, {'payer': PAYER, 'nonce': NONCE},
                    {'payer': PAYER, 'nonce': NONCE, 'signature': '0x11'}):
            text = S._binding_mismatch_result(rec).content[0].text
            self.assertNotIn('start a fresh payment', text)
            self.assertIn('Do not pay again', text)
            self.assertIn('feegate@163.com', text)


class StaticTests(unittest.TestCase):

    def test_identifier_sources_documented(self):
        self.assertIn('extensions["payment-identifier"].info.id', SERVER_SRC)
        self.assertIn('X-Payment-Id', SERVER_SRC)
        self.assertIn('_extension_identifier', SERVER_SRC)

    def test_answer_saved_and_replayed(self):
        self.assertIn('_serialize_answer', SERVER_SRC)
        self.assertIn('_restore_answer', SERVER_SRC)
        self.assertIn('_replay_or_refuse', SERVER_SRC)
        self.assertIn('answer_saved', SERVER_SRC)

    def test_note2_ledger_before_early_return(self):
        self.assertIn('# Note 2:', SERVER_SRC)
        self.assertIn('_record_settlement(payload, requirements, res)', SERVER_SRC)


if __name__ == '__main__':
    unittest.main(verbosity=2)
