"""Feegate 数据市场 MCP Server（只读） + x402 按次计费。

Feegate 自己的 x402 接入（2026-10-28）：平台既是协议的运营方，也是它的用户。
- 严格只读：所有工具只查询 catalog.json / pricing.json / analytics.json，不写任何状态。
- 发现免费：ping / fee_quote / list_products 不收费（agent 看不到的东西不可能买）。
- 数据付费：marketplace_catalog / product_detail / platform_stats 过 402 挑战 → 验签 → 结算。
- 交付失败不收费：查不到数据时返回 CallToolResult(isError=True)，x402 wrapper 不会结算。
- 结算结果不确定不重收：/settle 的应答丢失时按链上事实判定（chain_recheck.py），
  未定期间只让买家等待并重发同一笔支付，绝不给新的支付 offer。
- 链上确认过的支付绑定首次请求的签名/金额/地址/网络/工具（以及不上链的
  payment identifier），且只交付一次。identifier 从协议自己的
  extensions["payment-identifier"].info.id 读取，也兼容 X-Payment-Id 头与
  payment_id 字段；首次请求时连同交付结果一起保存。
  同一支付带相同 identifier 回来时原样回放保存的结果、不收费（连接中断的买家
  仍能拿到已付款的数据）；没有 identifier、或 identifier 不同，则拒绝并给出交易号。
  payer 与 nonce 在链上公开，单凭它们不能作为领取付费内容的凭证。

链：Base 主网（eip155:8453），USDC（Circle 官方 0x8335…2913），exact scheme，x402 v2。
facilitator：PayAI。收款地址与 rentgpu 同一平台收款地址。
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import os
from pathlib import Path
from typing import Any

from mcp.types import CallToolResult, TextContent, ToolAnnotations

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from x402 import x402ResourceServer
from x402.http import FacilitatorConfig, HTTPFacilitatorClient
from x402.mechanisms.evm.exact import ExactEvmServerScheme
from x402.mcp import create_payment_wrapper
from x402.mcp.constants import MCP_PAYMENT_META_KEY
from x402.schemas.config import ResourceConfig
from x402.schemas.responses import SettleResponse, VerifyResponse

import chain_recheck

# ---------------------------------------------------------------- 配置

HERE = Path(__file__).parent

NETWORK = os.environ.get("X402_NETWORK", "eip155:8453")
FACILITATOR_URL = os.environ.get("X402_FACILITATOR", "https://facilitator.payai.network")
PAY_TO = os.environ.get("PAY_TO") or "0x230cd9cd33589bcf33cd32e5aa4f9e0c3994a63b"

CATALOG_JSON = os.environ.get("CATALOG_JSON", str(HERE / "data" / "catalog.json"))
PRICING_JSON = "/var/www/feegate/pricing.json"
ANALYTICS_JSON = "/var/www/feegate/admin/data/analytics.json"

# 定价（USD，按次）。2026-10-28 口径：小颗粒单次读取（$0.001–0.008）是 x402
# Bazaar 上实际成交最密集的区间，目录类查询便宜、全量/统计类略贵。
PRICE = {
    "product_detail": "$0.002",
    "marketplace_catalog": "$0.005",
    "platform_stats": "$0.005",
}

# ---------------------------------------------------------------- 数据源（只读 + mtime 自动重载）

_cache: dict = {}
_mtime: dict = {}


def _load(path: str) -> dict | list:
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return _cache.get(path, {})
    if _cache.get(path) is None or _mtime.get(path) != mt:
        with open(path, encoding="utf-8") as f:
            _cache[path] = json.load(f)
        _mtime[path] = mt
    return _cache[path]


def catalog() -> list:
    return _load(CATALOG_JSON) or []


def pricing() -> dict:
    return _load(PRICING_JSON) or {}


def analytics() -> dict:
    try:
        return _load(ANALYTICS_JSON) or {}
    except Exception:
        return {}


# ---------------------------------------------------------------- 成交流水（与 rentgpu 同一套账法）

import datetime as _dt  # noqa: E402

LEDGER_PATH = str(HERE / "data" / "payments.jsonl")
OPEN_PAYMENTS_PATH = str(HERE / "data" / "open_payments.json")
ALARM_PATH = str(HERE / "data" / "settlement_alarms.jsonl")
OPEN_MARK = "settlement_outcome_open"

SELF_PAYERS = {
    "0x6274a5e39e84168c5de57110a6e0ab1fbbe0a89e",
    "0x230cd9cd33589bcf33cd32e5aa4f9e0c3994a63b",
}


class SettlementOutcomeOpen(Exception):
    """结算应答丢失、链上也还不能判定：不给新 offer，让买家等待并重发同一笔支付。"""


DELIVERED_MARK = "payment_already_delivered"


class PaymentAlreadyDelivered(Exception):
    """这笔支付已经交付过一次：拒绝重放，给出交易号，不发新的支付 offer。"""

    def __init__(self, tx: str = ""):
        super().__init__(DELIVERED_MARK + ": this payment was delivered once; no new offer")
        self.tx = tx


def _payload_from_call(args, kwargs):
    """返回 (x402 支付头, X-Payment-Id 头)。Context 可能是位置参数或 ctx 关键字。"""
    ctx = kwargs.get("ctx")
    if ctx is None:
        for a in args:
            if hasattr(a, "request_context"):
                ctx = a
                break
    if ctx is None:
        return None, ""
    meta = getattr(getattr(ctx, "request_context", None), "meta", None)
    if isinstance(meta, dict):
        payload = meta.get(MCP_PAYMENT_META_KEY)
    else:
        extra = getattr(meta, "model_extra", None)
        payload = extra.get(MCP_PAYMENT_META_KEY) if isinstance(extra, dict) else None
    pid = ""
    try:
        headers = getattr(getattr(ctx, "request_context", None).request, "headers", None)
        if headers:
            pid = headers.get("x-payment-id") or headers.get("X-Payment-Id") or ""
    except Exception:  # noqa: BLE001
        pid = ""
    return payload, str(pid or "")


# 当前调用上下文：工具名 / 支付标识 / 台账 key（asyncio task 级隔离）
_CURRENT_TOOL = contextvars.ContextVar("feegate_current_tool", default="")
_CURRENT_PAYMENT_ID = contextvars.ContextVar("feegate_current_payment_id", default="")
_CURRENT_KEY = contextvars.ContextVar("feegate_current_payment_key", default="")
_CURRENT_BINDING = contextvars.ContextVar("feegate_current_binding", default=None)

# 记录与当前请求必须逐项一致的绑定字段。payer / nonce 只是索引，不是凭证。
BINDING_KEYS = ("signature", "auth_value", "min_amount", "pay_to", "network",
                "tool", "payment_id")
CHAIN_KEYS = ("payer", "nonce", "pay_to", "min_amount", "valid_before", "network")


def _dig(obj, *keys):
    cur = obj
    for k in keys:
        if cur is None:
            return None
        if isinstance(cur, dict):
            cur = cur.get(k)
        else:
            cur = getattr(cur, k, None)
    return cur


def _extension_identifier(obj, depth: int = 0) -> str:
    """在 x402 v2 协议字段 extensions["payment-identifier"].info.id 里找买家标识。

    扩展可能在 payment 顶层、inner payload、accepted 或更深的容器里；服务端声明的
    扩展只有 required、没有 id，取不到就跳过。递归有深度上限，避免异常输入打爆栈。
    """
    if depth > 6:
        return ""
    if isinstance(obj, dict):
        exts = obj.get("extensions")
        if isinstance(exts, dict):
            ext = exts.get("payment-identifier") or exts.get("payment_identifier")
            info = ext.get("info") if isinstance(ext, dict) else None
            val = info.get("id") if isinstance(info, dict) else None
            if isinstance(val, str) and val.strip():
                return val.strip()
        for k, v in obj.items():
            if k != "extensions" and isinstance(v, (dict, list)):
                got = _extension_identifier(v, depth + 1)
                if got:
                    return got
    elif isinstance(obj, list):
        for v in obj:
            got = _extension_identifier(v, depth + 1)
            if got:
                return got
    else:
        # x402 会把 dict 转成 pydantic 模型再交给 facilitator；两种形态都要读到。
        dump = getattr(obj, "model_dump", None)
        if callable(dump):
            try:
                got = _extension_identifier(dump(), depth + 1)
                if got:
                    return got
            except Exception:  # noqa: BLE001
                pass
        exts = getattr(obj, "extensions", None)
        if isinstance(exts, dict):
            got = _extension_identifier({"extensions": exts}, depth + 1)
            if got:
                return got
    return ""


def _payment_identifier(payload, header_pid: str = "") -> str:
    """买家标识：协议扩展优先，其次 payment_id / paymentId 字段，最后 HTTP 头。

    这是唯一永不上链的凭证：签名结算后会上链公开，陌生人可据此重建整笔支付，
    只有随第一次请求送来的标识能证明「是谁先付的」。四处来源必须统一读到，
    否则记录里存的是空标识，比对会被跳过（Optitransfer Finding 4）。
    """
    return str(_extension_identifier(payload)
               or _dig(payload, "payment_id") or _dig(payload, "paymentId")
               or _dig(payload, "payload", "payment_id")
               or _dig(payload, "payload", "paymentId")
               or header_pid or _CURRENT_PAYMENT_ID.get() or "").strip()


def not_delivered(text: str) -> CallToolResult:
    """交付失败：必须是 CallToolResult(isError=True)，plain dict 的 isError 无效。

    x402 的 MCP wrapper 只对 CallToolResult 读 isError；普通 dict 会被转成文本并照常结算。
    """
    return CallToolResult(content=[TextContent(type="text", text=text)], isError=True)


# ---------------------------------------------------------------- open payment 台账（按 payer + nonce）


def _payment_fields(payload) -> dict:
    auth = _dig(payload, "payload", "authorization") or _dig(payload, "authorization") or {}
    if not isinstance(auth, dict):
        auth = {}
    accepted = _dig(payload, "accepted")
    payer = (auth.get("from") or _dig(payload, "payload", "from")
             or _dig(payload, "from") or "")
    nonce = auth.get("nonce") or ""
    pay_to = (_dig(accepted, "pay_to") or _dig(accepted, "payTo") or PAY_TO)
    amount = (_dig(accepted, "amount") or _dig(accepted, "max_amount_required")
              or _dig(accepted, "maxAmountRequired") or 0)
    try:
        amount = int(amount)
    except Exception:  # noqa: BLE001
        amount = 0
    vb = auth.get("validBefore") or auth.get("valid_before") or 0
    try:
        vb = int(vb)
    except Exception:  # noqa: BLE001
        vb = 0
    signature = (_dig(payload, "payload", "signature") or _dig(payload, "signature") or "")
    auth_value = auth.get("value") or auth.get("value_") or ""
    payment_id = _payment_identifier(payload)
    return {
        "payer": str(payer).lower(),
        "nonce": nonce,
        "pay_to": str(pay_to).lower(),
        "min_amount": amount,
        "valid_before": vb,
        "network": _dig(accepted, "network") or NETWORK,
        "signature": str(signature).lower(),
        "auth_value": str(auth_value).lower(),
        "tool": _CURRENT_TOOL.get() or "",
        "payment_id": str(payment_id),
    }


def _payment_key(payload) -> str:
    f = _payment_fields(payload)
    return "%s|%s" % (f["payer"], chain_recheck._pad_bytes32(f["nonce"]))


def _binding_matches(rec: dict, f: dict) -> bool:
    """记录必须与当前请求逐项一致，才允许用链上事实放行。

    老格式记录缺少绑定字段时一律不放行（fail closed）：payer+nonce 是公开的，
    不能凭它们领取内容。payment_id 只在首次请求提供并保存后才强制比对。
    """
    for k in BINDING_KEYS:
        want, got = rec.get(k), f.get(k)
        if k == "payment_id":
            if want and str(want) != str(got):
                return False
            continue
        if want is None or got is None:
            return False
        if str(want).lower() != str(got).lower():
            return False
    return True


_KEY_MIGRATED = False


def _open_read() -> dict:
    global _KEY_MIGRATED
    try:
        with open(OPEN_PAYMENTS_PATH, encoding="utf-8") as f:
            d = json.load(f)
        d = d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}
    # _pad_bytes32 曾截掉 nonce 尾部的 0，旧 key 与新算法不一致。按记录里保存的
    # 原始 nonce 重算一次，避免已有 open/resolved 记录变成孤儿。
    if not _KEY_MIGRATED:
        _KEY_MIGRATED = True
        fixed, changed = {}, False
        for k, r in d.items():
            want = ("%s|%s" % (str((r or {}).get("payer", "")).lower(),
                               chain_recheck._pad_bytes32((r or {}).get("nonce")))
                    if isinstance(r, dict) else k)
            if want != k:
                changed = True
            fixed[want] = r
        if changed:
            _open_write(fixed)
            d = fixed
    return d


def _open_write(d: dict) -> None:
    try:
        os.makedirs(os.path.dirname(OPEN_PAYMENTS_PATH), exist_ok=True)
        tmp = OPEN_PAYMENTS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, OPEN_PAYMENTS_PATH)
        os.chmod(OPEN_PAYMENTS_PATH, 0o644)
    except Exception as e:  # noqa: BLE001
        print("[x402] open payment ledger write failed:", e)


def _open_record(key: str) -> dict | None:
    r = _open_read().get(key)
    return r if isinstance(r, dict) else None


def _record_fields(f: dict, state: str, tx: str = "") -> dict:
    """台账记录的统一形状：链查字段 + 首次请求的绑定字段 + 交付状态。"""
    row = {
        "ts": _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=8))).isoformat(timespec="seconds"),
        "state": state,
        "payer": f["payer"], "nonce": str(f["nonce"]), "pay_to": f["pay_to"],
        "min_amount": f["min_amount"], "valid_before": f["valid_before"],
        "network": f["network"],
    }
    for k in BINDING_KEYS:
        row[k] = f.get(k)
    if tx:
        row["resolved_tx"] = tx
    return row


def _mark_open(key: str, f: dict) -> None:
    global _LAST_OPEN_KEY
    _LAST_OPEN_KEY = key
    d = _open_read()
    if key not in d:
        d[key] = _record_fields(f, "open")
        _open_write(d)
        print("[x402] open payment recorded key=%s" % key)


def _close_open(key: str, resolved_tx: str = "") -> None:
    d = _open_read()
    if key not in d:
        return
    if resolved_tx:
        d[key]["state"] = "resolved"
        d[key]["resolved_tx"] = resolved_tx
    else:
        d.pop(key, None)
    _open_write(d)


def _mark_resolved(key: str, f: dict, tx: str) -> None:
    """链上确认后落一条已判定记录：同一笔支付重发时直接交付，不再查链、不再收费。

    绑定字段来自首次请求，不能被后来重发的请求覆盖，否则等于没有绑定。
    """
    d = _open_read()
    old = d.get(key) if isinstance(d.get(key), dict) else {}
    row = _record_fields(f, "resolved", tx)
    for k in BINDING_KEYS:
        if old.get(k) is not None:
            row[k] = old[k]
    if old.get("delivered"):
        row["state"] = "delivered"
        row["delivered"] = True
        if old.get("answer") is not None:
            row["answer"] = old["answer"]
        if old.get("delivered_ts"):
            row["delivered_ts"] = old["delivered_ts"]
    d[key] = row
    _open_write(d)
    print("[x402] payment resolved on chain key=%s tx=%s" % (key, tx))


ANSWER_MAX_BYTES = 256 * 1024


def _serialize_answer(result) -> dict | None:
    """把首次交付的 CallToolResult 存成可原样回放的 dict；过大或异常则不存。"""
    try:
        content = [{"type": getattr(c, "type", "text") or "text",
                    "text": getattr(c, "text", "") or ""}
                   for c in (getattr(result, "content", None) or [])]
        a = {"content": content, "isError": bool(getattr(result, "isError", False) or False)}
        sc = getattr(result, "structuredContent", None)
        if isinstance(sc, dict):
            a["structuredContent"] = sc
        if len(json.dumps(a, ensure_ascii=False).encode("utf-8")) > ANSWER_MAX_BYTES:
            return None
        return a
    except Exception:  # noqa: BLE001
        return None


def _restore_answer(a: dict) -> CallToolResult | None:
    try:
        content = [TextContent(type=c.get("type") or "text", text=c.get("text") or "")
                  for c in (a.get("content") or [])]
        kw = {"content": content, "isError": bool(a.get("isError") or False)}
        if isinstance(a.get("structuredContent"), dict):
            kw["structuredContent"] = a["structuredContent"]
        return CallToolResult(**kw)
    except Exception:  # noqa: BLE001
        return None


def _mark_delivered(key: str, f: dict | None = None, answer: dict | None = None) -> None:
    """数据已交付：标记一次性并保存答案。带相同 identifier 回来时原样回放，不收费。"""
    if not key:
        return
    d = _open_read()
    r = d.get(key)
    if not isinstance(r, dict):
        # 普通（非丢应答）支付没有 open 记录，也要留下一次性交付的凭证。
        if not f:
            return
        r = _record_fields(f, "delivered")
        d[key] = r
    if r.get("delivered"):
        return
    r["state"] = "delivered"
    r["delivered"] = True
    r["delivered_ts"] = _dt.datetime.now(
        _dt.timezone(_dt.timedelta(hours=8))).isoformat(timespec="seconds")
    if answer and r.get("payment_id"):
        r["answer"] = answer
    _open_write(d)
    print("[x402] payment delivered once key=%s answer_saved=%s" % (key, bool(answer)))


_LAST_OPEN_KEY = ""


def _chain_lookup(f: dict) -> dict:
    return chain_recheck.find_settled_transfer(
        f["payer"], f["nonce"], f["pay_to"], f["min_amount"],
        f["network"], f["valid_before"])


def _alarm(kind: str, detail: dict) -> None:
    """结算成功却拿不到 tx 之类：不能静默写一行 null 就完事。"""
    row = {"ts": _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=8))).isoformat(timespec="seconds"),
           "kind": kind, **detail}
    print("[x402] ALARM %s %s" % (kind, json.dumps(detail, ensure_ascii=False)[:300]))
    try:
        os.makedirs(os.path.dirname(ALARM_PATH), exist_ok=True)
        with open(ALARM_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _record_settlement(payload, requirements, res):
    """settle 成功后写一行流水（按 tx 幂等）。任何异常都不能影响付费调用本身。"""
    try:
        req = requirements[0] if isinstance(requirements, list) and requirements else requirements
        raw_amount = _dig(req, "max_amount_required") or _dig(req, "amount") or _dig(req, "maxAmountRequired")
        amount = None
        if raw_amount is not None:
            try:
                amount = int(raw_amount) / 1000000.0
            except Exception:  # noqa: BLE001
                amount = None
        payer = (_dig(payload, "payload", "authorization", "from")
                 or _dig(payload, "authorization", "from")
                 or _dig(payload, "from"))
        payee = _dig(req, "pay_to") or _dig(req, "payTo") or PAY_TO
        tx = _dig(res, "transaction") or _dig(res, "tx_hash") or _dig(res, "txHash")
        network = _dig(req, "network") or NETWORK
        if not tx:
            # 告警即可，绝不能再落一行 tx=null 的流水（Note 1）。
            _alarm("settlement_success_without_transaction",
                   {"payer": payer, "amount_usdc": amount, "network": network})
            return
        else:
            # 幂等：同一笔链上交易只记一次流水，重试/重发不能重复入账。
            try:
                with open(LEDGER_PATH, encoding="utf-8") as f:
                    if any(('"tx": "%s"' % tx) in ln or ('"tx":"%s"' % tx) in ln for ln in f):
                        print("[x402] ledger duplicate tx skipped tx=%s" % tx)
                        return
            except FileNotFoundError:
                pass
        row = {
            "ts": _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=8))).isoformat(timespec="seconds"),
            "tx": tx,
            "amount_usdc": amount,
            "tool": None,
            "payer": payer,
            "payee": payee,
            "network": network,
            "kind": "internal" if (payer and str(payer).lower() in SELF_PAYERS) else "external",
            "source": "settle_hook",
        }
        os.makedirs(os.path.dirname(LEDGER_PATH), exist_ok=True)
        with open(LEDGER_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        os.chmod(LEDGER_PATH, 0o644)
        print("[x402] ledger +1 tx=%s amount=%s kind=%s" % (tx, amount, row["kind"]))
    except Exception as e:  # noqa: BLE001
        print("[x402] ledger write failed (non-fatal):", e)


class RetryFacilitator:
    """facilitator settle 自动重试 + 应答丢失时按链上事实判定。

    公共 RPC 偶发广播失败，不重试=用户付了钱拿不到数据；但「没有应答」不等于
    「没有付款」，所以失败后必须查链（chain_recheck），而不是直接给新的支付 offer。
    """

    RETRYABLE = ("transaction_failed", "settlement_pending", "unable_to_broadcast")
    UNCERTAIN = ("transaction_failed", "settlement_pending", "unable_to_broadcast",
                 "timeout", "timed out", "connection", "settle_exception")

    def __init__(self, inner, retries: int = 3, delay: float = 3.0):
        self._inner = inner
        self.retries = retries
        self.delay = delay

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def verify(self, payload, requirements):
        r = await self._inner.verify(payload, requirements)
        key = _payment_key(payload)
        _CURRENT_KEY.set(key)
        _CURRENT_BINDING.set(_payment_fields(payload))
        rec = _open_record(key)
        if r.is_valid or not rec:
            return r
        # deliver once：这笔支付已经交付过，拒绝重放并给出交易号，不给新 offer。
        if rec.get("delivered"):
            raise PaymentAlreadyDelivered(rec.get("resolved_tx") or "")
        # payer 与 nonce 在 AuthorizationUsed 事件里公开；放行前必须把当前请求的
        # 签名/金额/地址/网络/工具（及可选 payment_id）与首次请求保存的绑定逐项核对。
        cur = _payment_fields(payload)
        if not _binding_matches(rec, cur):
            print("[x402] binding mismatch, replay refused key=%s" % key)
            return r
        # open payment：/verify 的 "nonce already used" 不能单独作证，
        # 取消授权也会给同样答案。链上 transfer 才是凭证。
        if rec.get("resolved_tx"):
            return VerifyResponse(is_valid=True, payer=rec.get("payer"))
        f = {k: rec.get(k) for k in CHAIN_KEYS}
        found = await asyncio.to_thread(_chain_lookup, f)
        if found.get("ok"):
            _mark_resolved(key, cur, found["tx"])
            return VerifyResponse(is_valid=True, payer=f["payer"])
        if found.get("expired"):
            _close_open(key)
            return r
        raise SettlementOutcomeOpen(OPEN_MARK + ": payment outcome is still open on /verify")

    async def settle(self, payload, requirements):
        key = _payment_key(payload)
        _CURRENT_KEY.set(key)
        f = _payment_fields(payload)
        _CURRENT_BINDING.set(f)
        rec = _open_record(key)
        if rec and rec.get("delivered"):
            raise PaymentAlreadyDelivered(rec.get("resolved_tx") or "")
        if rec and rec.get("resolved_tx"):
            if not _binding_matches(rec, f):
                raise SettlementOutcomeOpen(
                    OPEN_MARK + ": payment binding mismatch; wait, do not pay again")
            res = SettleResponse(success=True, transaction=rec["resolved_tx"],
                                 network=f["network"] or NETWORK, payer=f["payer"])
            # Note 2: 链上确认发生在买家「回来」的那次请求时，这里提前 return 之前
            # 必须补写流水，否则数据交付了却漏记收入（按 tx 幂等，不会重复入账）。
            _record_settlement(payload, requirements, res)
            return res

        last = None
        reason = ""
        for attempt in range(1, self.retries + 1):
            try:
                last = await self._inner.settle(payload, requirements)
                reason = str(getattr(last, "error_reason", "") or "")
                if last.success:
                    if attempt > 1:
                        print(f"[x402] settle succeeded on retry #{attempt}")
                    _record_settlement(payload, requirements, last)
                    _tx = (_dig(last, "transaction") or _dig(last, "tx_hash")
                           or _dig(last, "txHash") or "")
                    if _tx:
                        _mark_resolved(key, f, _tx)
                    else:
                        _close_open(key)
                    return last
            except Exception as e:  # noqa: BLE001
                last = None
                reason = "settle_exception:" + str(e)[:120]
            if not any(k in reason.lower() for k in self.UNCERTAIN):
                break  # 明确的「未付款」，无需查链
            print(f"[x402] settle attempt {attempt} inconclusive ({reason}), retrying…")
            if attempt < self.retries:
                await asyncio.sleep(self.delay)

        # 链上事实判定（读操作放线程，避免阻塞事件循环）
        found = await asyncio.to_thread(_chain_lookup, f)
        if found.get("ok"):
            _mark_resolved(key, f, found["tx"])
            res = SettleResponse(success=True, transaction=found["tx"],
                                 network=f["network"] or NETWORK, payer=f["payer"])
            _record_settlement(payload, requirements, res)
            print("[x402] settlement confirmed on chain after lost answer tx=%s" % found["tx"])
            return res
        if found.get("expired"):
            _close_open(key)
            return last or SettleResponse(success=False, error_reason="settlement_expired_unpaid",
                                          transaction="", network=f["network"] or NETWORK)
        _mark_open(key, f)
        raise SettlementOutcomeOpen(
            OPEN_MARK + ": settlement answer lost; no matching transfer seen yet; "
            "do not pay again, wait and re-send the same payment")


facilitator = RetryFacilitator(
    HTTPFacilitatorClient(FacilitatorConfig(url=FACILITATOR_URL))
)
resource_server = x402ResourceServer(facilitator)
resource_server.register(NETWORK, ExactEvmServerScheme())
resource_server.initialize()


def accepts_for(tool: str, price: str) -> list:
    return resource_server.build_payment_requirements(
        ResourceConfig(
            scheme="exact",
            pay_to=PAY_TO,
            price=price,
            network=NETWORK,
        )
    )


ALLOWED_HOSTS = [
    "feegate.org", "feegate.org:*",
    "www.feegate.org", "www.feegate.org:*",
    "127.0.0.1", "127.0.0.1:*",
    "localhost", "localhost:*",
]
ALLOWED_ORIGINS = [
    "https://feegate.org", "https://www.feegate.org",
    "http://127.0.0.1:*", "http://localhost:*",
]

mcp = FastMCP(
    "feegate-marketplace",
    instructions=(
        "Feegate（feegate.org）AI Agent 数据市场目录与平台指标数据源。"
        "目录列表、价目、合作方案免费；完整目录明细、单品深查、平台流量指标按次支付 USDC（Base 主网，x402 协议）。"
    ),
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=ALLOWED_HOSTS,
        allowed_origins=ALLOWED_ORIGINS,
    ),
)


# ---------------------------------------------------------------- 结算不确定时的外层护栏


def _is_open_outcome(result) -> bool:
    try:
        sc = getattr(result, "structuredContent", None)
        txt = json.dumps(sc, ensure_ascii=False) if isinstance(sc, dict) else ""
        if not txt and getattr(result, "content", None):
            c = result.content[0]
            txt = getattr(c, "text", "") or ""
        return OPEN_MARK in txt
    except Exception:  # noqa: BLE001
        return False


def _wait_result() -> CallToolResult:
    """不带 accepts / 不带新 offer：明确告诉买家已可能付款、不要重付。"""
    body = {
        "error": OPEN_MARK,
        "status": "open",
        "message": ("Your payment may already have settled but the settlement answer was lost. "
                    "Do not pay again. Re-send the SAME payment payload later; we will look "
                    "the payment up on chain (AuthorizationUsed + the following USDC Transfer)."),
        "hint": "No new payment offer is issued while a settlement outcome is open.",
    }
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(body, ensure_ascii=False))],
        isError=True,
    )


def _is_delivered_outcome(result) -> bool:
    try:
        sc = getattr(result, "structuredContent", None)
        txt = json.dumps(sc, ensure_ascii=False) if isinstance(sc, dict) else ""
        if not txt and getattr(result, "content", None):
            txt = getattr(result.content[0], "text", "") or ""
        return DELIVERED_MARK in txt
    except Exception:  # noqa: BLE001
        return False


def _binding_mismatch_result(rec: dict | None = None) -> CallToolResult:
    """绑定不符：拒绝这次重放，且不给新的支付 offer（payer+nonce 不是凭证）。

    Note 3: 旧格式记录没有可比对字段，真实买家可能已经付过钱，绝不能叫他
    「start a fresh payment」——只让他等待并联系我们。
    """
    legacy = not rec or rec.get("signature") is None or rec.get("tool") is None
    body = {
        "error": "payment_binding_mismatch",
        "charged": False,
        "message": ("This payer/nonce has an earlier payment on record, but the signature, "
                    "amount, address, network, tool or payment identifier does not match it. "
                    "No content and no new payment offer is issued."),
        "hint": (("Do not pay again. This record predates the current format, so your "
                  "payment may already have settled. Wait and contact feegate@163.com "
                  "with the payer, nonce and transaction hash; we will check the chain.")
                 if legacy else
                 ("Do not pay again. Re-send the ORIGINAL payment payload unchanged, "
                  "including the same payment identifier. If you already paid, wait "
                  "and contact feegate@163.com with the transaction hash.")),
    }
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(body, ensure_ascii=False))],
        isError=True,
    )


def _delivered_result(tx: str) -> CallToolResult:
    """无标识 / 标识不符的重放：拒绝、给出交易号、不发新的支付 offer。"""
    body = {
        "error": "payment_already_delivered",
        "status": "delivered",
        "tx": tx,
        "charged": False,
        "message": ("This payment was already delivered once. No data is sent again "
                    "and no new payment offer is issued."),
        "hint": ("If your connection broke while the answer was on its way, re-send the "
                 "SAME payment with the same payment identifier to receive the saved "
                 "answer. Use the transaction above when disputing a charge."),
    }
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(body, ensure_ascii=False))],
        isError=True,
    )


def _replay_or_refuse(rec: dict, f: dict) -> CallToolResult:
    """已交付的支付回来：同一标识原样回放答案（不收费），否则拒绝并给出交易号。"""
    want = str(rec.get("payment_id") or "")
    got = str((f or {}).get("payment_id") or "")
    if want and want == got and rec.get("answer"):
        replayed = _restore_answer(rec["answer"])
        if replayed is not None:
            print("[x402] saved answer replayed, no charge key=%s" % str(rec.get("ts", "")))
            return replayed
    return _delivered_result(rec.get("resolved_tx") or "")


def paid(tool_name: str):
    inner = create_payment_wrapper(
        resource_server,
        accepts=accepts_for(tool_name, PRICE[tool_name]),
        resource=None,
    )

    def deco(fn):
        wrapped = inner(fn)

        @functools.wraps(fn)
        async def guard(*args, **kwargs):
            tok = _CURRENT_TOOL.set(tool_name)
            _CURRENT_KEY.set("")
            _CURRENT_BINDING.set(None)
            _CURRENT_PAYMENT_ID.set("")
            try:
                # 前置拦截：x402 会把 facilitator 抛出的异常吞成「带 accepts 的新 402」，
                # 所以已交付/绑定不符的支付必须在进入 wrapper 之前就挡掉。
                p, pid = _payload_from_call(args, kwargs)
                # 从原始 dict 读出标识并存入上下文：x402 会把 payment 转成 pydantic
                # 模型，顶层自定义字段会被丢掉，facilitator 侧必须能读到同一个值。
                _CURRENT_PAYMENT_ID.set(_payment_identifier(p, pid) if p is not None else pid)
                if p is not None:
                    key = _payment_key(p)
                    _CURRENT_KEY.set(key)
                    f = _payment_fields(p)
                    _CURRENT_BINDING.set(f)
                    rec = _open_record(key)
                    if rec and rec.get("delivered"):
                        return _replay_or_refuse(rec, f)
                    if rec and not _binding_matches(rec, f):
                        return _binding_mismatch_result(rec)
                r = await wrapped(*args, **kwargs)
                if _is_delivered_outcome(r):
                    rec = _open_record(_CURRENT_KEY.get()) or {}
                    return _replay_or_refuse(rec, _CURRENT_BINDING.get() or {})
                if _is_open_outcome(r):
                    return _wait_result()
                # 结果不是 error 说明数据已交付：保存答案与标识，供断线买家原样回放。
                if not getattr(r, "isError", False):
                    _mark_delivered(_CURRENT_KEY.get(), _CURRENT_BINDING.get(),
                                    _serialize_answer(r))
                return r
            finally:
                _CURRENT_TOOL.reset(tok)

        # create_payment_wrapper 改过签名（多了 ctx 参数），必须原样搬过来，
        # 否则 FastMCP 不会再注入 Context，付费链路会静默失效。
        if hasattr(wrapped, "__signature__"):
            guard.__signature__ = wrapped.__signature__
        guard.__annotations__ = getattr(wrapped, "__annotations__", dict(fn.__annotations__))
        return guard

    return deco


# ---------------------------------------------------------------- 免费工具（发现层）


@mcp.tool(
    name="ping",
    annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True),
    description="健康检查，免费。返回服务状态、收款地址、网络与价目表。",
)
async def ping() -> str:
    return json.dumps(
        {
            "ok": True,
            "service": "feegate marketplace MCP (read-only)",
            "network": NETWORK,
            "asset": "USDC",
            "pay_to": PAY_TO,
            "prices_usd": PRICE,
            "products": len(catalog()),
            "note": "tools/list 与 ping / fee_quote / list_products 免费；数据类工具按次计费。",
        },
        ensure_ascii=False,
    )


@mcp.tool(
    name="fee_quote",
    annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True),
    description=(
        "Feegate 合作方案与结算规则报价（免费）：三档抽成（Self-serve 3% / Managed 2% / "
        "Enterprise 1%，月流水超过阈值的部分累进降档）、一次性服务费、四项单项服务价格、"
        "结算周期与起结门槛。费率以 revenue.json 为唯一出处，本工具实时返回当前值。"
        "给数据持有方推荐合作方式前先调这个拿权威报价。"
    ),
)
async def fee_quote() -> str:
    p = pricing()
    return json.dumps(
        {
            "url": "https://feegate.org/pricing",
            "currency": p.get("currency", "USD"),
            "settlement": p.get("settlementRule", {}),
            "plans": p.get("plans", []),
            "services": p.get("services", []),
            "bundle_note": p.get("bundleNote", ""),
        },
        ensure_ascii=False,
    )


@mcp.tool(
    name="list_products",
    annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True),
    description=(
        "列出 Feegate 数据市场全部在售数据产品（免费）：id、名称、供应商、类目、单价、"
        "是否认证。付费深查前先调这个拿准确的 product_id。"
    ),
)
async def list_products() -> str:
    items = [
        {
            "product_id": p.get("id"),
            "name": p.get("name"),
            "vendor": p.get("vendor"),
            "category": p.get("cat"),
            "price_usd_per_call": p.get("price"),
            "verified": p.get("verified", False),
            "featured": p.get("featured", False),
        }
        for p in catalog()
    ]
    return json.dumps({"count": len(items), "products": items}, ensure_ascii=False)


# ---------------------------------------------------------------- 付费工具


@mcp.tool(
    name="product_detail",
    annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True),
    description=(
        "查单个数据产品的完整档案（按次计费 $0.002 USDC）：提供的全部 MCP 工具清单、"
        "累计调用次数、买家数、销售额、可用率、数据许可、结算地址、简介。"
        "示例: product_detail(product_id='gpu-market')。"
    ),
)
@paid("product_detail")
async def product_detail(product_id: str) -> str:
    pid = (product_id or "").strip().lower()
    hit = next((p for p in catalog() if str(p.get("id", "")).lower() == pid), None)
    if hit is None:
        partial = [p["id"] for p in catalog() if pid and pid in str(p.get("id", "")).lower()]
        return not_delivered(json.dumps(
            {
                "error": f"找不到产品 {product_id!r}",
                "close_matches": partial or None,
                "hint": "先调 list_products 拿准确的 product_id",
            },
            ensure_ascii=False,
        ))
    return json.dumps(hit, ensure_ascii=False)


@mcp.tool(
    name="marketplace_catalog",
    annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True),
    description=(
        "Feegate 数据市场全量目录（按次计费 $0.005 USDC）：全部在售数据产品及其类目、"
        "单价、工具清单、调用/买家/销售额、可用率。适合做市场全景分析或采购比价。"
    ),
)
@paid("marketplace_catalog")
async def marketplace_catalog() -> str:
    items = [
        {
            "product_id": p.get("id"),
            "name": p.get("name"),
            "vendor": p.get("vendor"),
            "category": p.get("cat"),
            "description": p.get("desc"),
            "tools": p.get("tools"),
            "price_usd_per_call": p.get("price"),
            "calls": p.get("calls"),
            "buyers": p.get("buyers"),
            "sales_usd": p.get("sales"),
            "uptime": p.get("uptime"),
            "verified": p.get("verified", False),
            "license": p.get("license"),
        }
        for p in catalog()
    ]
    total_calls = sum(int(p.get("calls") or 0) for p in catalog())
    total_sales = sum(float(p.get("sales") or 0) for p in catalog())
    return json.dumps(
        {
            "count": len(items),
            "total_calls": total_calls,
            "total_sales_usd": round(total_sales, 2),
            "products": items,
            "source": "feegate.org/marketplace",
        },
        ensure_ascii=False,
    )


@mcp.tool(
    name="platform_stats",
    annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True),
    description=(
        "Feegate 平台自身运营指标（按次计费 $0.005 USDC，30 天窗口）：真实访问量、"
        "独立访客、AI 爬虫 / 搜索引擎抓取明细（哪家 AI 来抓过、抓了多少次）、"
        "热门页面、地区分布。衡量'这个市场有没有真实 Agent 流量'时用。"
    ),
)
@paid("platform_stats")
async def platform_stats() -> str:
    a = analytics()
    if not a:
        return not_delivered(json.dumps({"error": "统计数据暂不可用"}, ensure_ascii=False))
    s = a.get("summary", {})
    return json.dumps(
        {
            "window": a.get("window"),
            "updated": a.get("updated"),
            "traffic": {
                "pv": s.get("pv"),
                "unique_visitors": s.get("uv"),
                "sessions": s.get("sessions"),
                "avg_duration_sec": s.get("avgDur"),
                "bounce_rate": s.get("bounce"),
                "visitors": {"human": s.get("humans"), "ai_bot": s.get("ai"),
                             "search_engine": s.get("search"), "tool": s.get("tool")},
                "returning_visitors": s.get("retV"),
            },
            "top_pages": (a.get("pages") or [])[:8],
            "top_countries": (a.get("countries") or [])[:8],
            "ai_crawler_breakdown": (a.get("bots") or [])[:12],
            "daily_trend": a.get("daily", []),
            "source": "feegate.org nginx access log (bot-filtered)",
        },
        ensure_ascii=False,
    )


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8801"))
    print(f"[mcp] network={NETWORK} pay_to={PAY_TO} catalog={CATALOG_JSON}")
    app = mcp.streamable_http_app()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
