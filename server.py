"""Feegate 数据市场 MCP Server（只读） + x402 按次计费。

Feegate 自己的 x402 接入（2026-10-28）：平台既是协议的运营方，也是它的用户。
- 严格只读：所有工具只查询 catalog.json / pricing.json / analytics.json，不写任何状态。
- 发现免费：ping / fee_quote / list_products 不收费（agent 看不到的东西不可能买）。
- 数据付费：marketplace_catalog / product_detail / platform_stats 过 402 挑战 → 验签 → 结算。
- 交付失败不收费：查不到数据时返回 CallToolResult(isError=True)，x402 wrapper 不会结算。
- 结算结果不确定不重收：/settle 的应答丢失时按链上事实判定（chain_recheck.py），
  未定期间只让买家等待并重发同一笔支付，绝不给新的支付 offer。

链：Base 主网（eip155:8453），USDC（Circle 官方 0x8335…2913），exact scheme，x402 v2。
facilitator：PayAI。收款地址与 rentgpu 同一平台收款地址。
"""

from __future__ import annotations

import asyncio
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
    return {
        "payer": str(payer).lower(),
        "nonce": nonce,
        "pay_to": str(pay_to).lower(),
        "min_amount": amount,
        "valid_before": vb,
        "network": _dig(accepted, "network") or NETWORK,
    }


def _payment_key(payload) -> str:
    f = _payment_fields(payload)
    return "%s|%s" % (f["payer"], chain_recheck._pad_bytes32(f["nonce"]))


def _open_read() -> dict:
    try:
        with open(OPEN_PAYMENTS_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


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


def _mark_open(key: str, f: dict) -> None:
    global _LAST_OPEN_KEY
    _LAST_OPEN_KEY = key
    d = _open_read()
    if key not in d:
        d[key] = {
            "ts": _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=8))).isoformat(timespec="seconds"),
            "state": "open",
            "payer": f["payer"], "nonce": str(f["nonce"]), "pay_to": f["pay_to"],
            "min_amount": f["min_amount"], "valid_before": f["valid_before"],
            "network": f["network"],
        }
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
    """链上确认后落一条已判定记录：同一笔支付重发时直接交付，不再查链、不再收费。"""
    d = _open_read()
    d[key] = {
        "ts": _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=8))).isoformat(timespec="seconds"),
        "state": "resolved", "resolved_tx": tx,
        "payer": f["payer"], "nonce": str(f["nonce"]), "pay_to": f["pay_to"],
        "min_amount": f["min_amount"], "valid_before": f["valid_before"],
        "network": f["network"],
    }
    _open_write(d)
    print("[x402] payment resolved on chain key=%s tx=%s" % (key, tx))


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
            _alarm("settlement_success_without_transaction",
                   {"payer": payer, "amount_usdc": amount, "network": network})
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
        rec = _open_record(key)
        if r.is_valid or not rec:
            return r
        # open payment：/verify 的 "nonce already used" 不能单独作证，
        # 取消授权也会给同样答案。链上 transfer 才是凭证。
        if rec.get("resolved_tx"):
            return VerifyResponse(is_valid=True, payer=rec.get("payer"))
        f = {k: rec.get(k) for k in
             ("payer", "nonce", "pay_to", "min_amount", "valid_before", "network")}
        found = await asyncio.to_thread(_chain_lookup, f)
        if found.get("ok"):
            _mark_resolved(key, f, found["tx"])
            return VerifyResponse(is_valid=True, payer=f["payer"])
        if found.get("expired"):
            _close_open(key)
            return r
        raise SettlementOutcomeOpen(OPEN_MARK + ": payment outcome is still open on /verify")

    async def settle(self, payload, requirements):
        key = _payment_key(payload)
        f = _payment_fields(payload)
        rec = _open_record(key)
        if rec and rec.get("resolved_tx"):
            return SettleResponse(success=True, transaction=rec["resolved_tx"],
                                  network=f["network"] or NETWORK, payer=f["payer"])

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
            r = await wrapped(*args, **kwargs)
            if _is_open_outcome(r):
                return _wait_result()
            return r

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
