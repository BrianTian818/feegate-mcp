[![M8ven Score](https://m8ven.ai/badge/mcp/briantian818-feegate-mcp-y1f4cl?v=27dfd1222d1b7ccac78618deb1ed4281)](https://m8ven.ai/mcp/briantian818-feegate-mcp-y1f4cl?s=readme)

# Feegate Marketplace MCP Server

Official **Model Context Protocol** server of the [Feegate](https://feegate.org) data marketplace — listed in the [official MCP Registry](https://registry.modelcontextprotocol.io) as **`org.feegate/marketplace`**.

Feegate helps AI-agent-facing data providers monetize APIs with [x402](https://www.x402.org): buyers pay per call in **USDC on Base**, no accounts, no API keys, no subscriptions. This server exposes Feegate's own product catalog and platform metrics over MCP with the same pay-per-call model — Feegate runs on the protocol it sells.

## Connect

Remote server (streamable HTTP, no installation):

```
https://feegate.org/mcp
```

**Claude Code / CLI**

```bash
claude mcp add --transport http feegate-marketplace https://feegate.org/mcp
```

**Cursor / Claude Desktop (mcpServers JSON)**

```json
{
  "mcpServers": {
    "feegate-marketplace": {
      "url": "https://feegate.org/mcp"
    }
  }
}
```

## Tools

| Tool | Price (USD / call) | Description |
|---|---|---|
| `ping` | Free | Liveness check + price list |
| `fee_quote` | Free | Current x402 pay-per-call prices |
| `list_products` | Free | Product catalog (id, title, category, price per call) |
| `product_detail` | $0.002 | Full detail for one data product |
| `marketplace_catalog` | $0.005 | Full catalog export with seller economics |
| `platform_stats` | $0.005 | Live platform traffic & AI-crawler analytics |

## How payment works (x402)

1. Your MCP client calls a paid tool.
2. The server responds `HTTP 402` with a signed payment request (EIP-3009 `transferWithAuthorization`).
3. The client pays **USDC on Base** (`eip155:8453`) — gas is sponsored by the facilitator; buyers never need ETH.
4. The call is retried with the payment header and returns the data. Settlement is verified on-chain.

No account, no API key, no minimum — one HTTP round trip, one micropayment.

## Failure, settlement and reproducibility

These rules are enforced in `server.py` / `chain_recheck.py` and covered by
`tests/test_payment_outcomes.py`, `tests/test_chain_recheck.py` and
`tests/replay_cases.py` (stand-in facilitator and stand-in RPC, no network, no funds):

- **An empty answer is never charged.** `product_detail` for an unknown product and
  `platform_stats` without its data file return `CallToolResult(isError=True)`. The
  x402 MCP wrapper only skips settlement for that type — a plain dict with
  `"isError": True` is turned into text and charged.
- **A lost settlement answer never produces a second payment.** When `/settle` breaks
  off, times out or stays pending, `RetryFacilitator` does not treat it as a "no".
  `chain_recheck.py` looks for `AuthorizationUsed(payer, nonce)` and the USDC
  contract's next `Transfer` log in that transaction, from the payer to `payTo`, of
  at least the quoted amount. Found → a success naming that transaction, so the
  wrapper delivers once. Not found → the outcome stays open until the chain has a
  block past the authorization's expiry; the buyer is told to wait and re-send the
  **same** payment, and no new offer is issued. Open payments are recorded by
  payer + nonce, so a repeat that `/verify` refuses is also checked against the chain.
- **A chain-confirmed payment is bound to its first request, and delivered once.**
  `payer` and `nonce` are public in the `AuthorizationUsed` event, so they are only
  an index, never a credential. The record stores the signature, authorization
  value, amount, `payTo`, network and tool of the first request; a replay is
  accepted only if all of them match. After the data has been delivered the record
  is marked `delivered`: further replays are refused, name the transaction, and get
  **no new payment offer**. `X-Payment-Id` (or `payment_id` in the payload) is an
  optional buyer-chosen identifier that never goes on-chain; when supplied with the
  first request it becomes part of the binding and closes the remaining window in
  which a stranger could rebuild the payment from the now-public signature.
- **Nonce handling and multi-payment receipts.** `_pad_bytes32` left-pads the
  bytes32 nonce without stripping trailing zeros (one nonce in sixteen ends in 0).
  A receipt may hold several payments: only the `AuthorizationUsed` whose payer
  **and** nonce match the lookup starts the search, and only that token's next
  `Transfer` after it belongs to this payment.
- **A settlement success with no transaction raises an alarm** and is **not**
  written to `payments.jsonl` as a `tx: null` row; the ledger is idempotent by tx.
- `requirements.txt` pins `x402`, `mcp` and `uvicorn` to what the live service runs,
  so a conformance result can be reproduced against the same versions.

Replay the 19 conformance cases and run the unit tests:

```bash
pip install -r requirements.txt
python -m unittest tests.test_payment_outcomes tests.test_chain_recheck -v
python tests/replay_cases.py
```

## Links

- Website: <https://feegate.org>
- MCP directory (all Feegate MCP servers): <https://feegate.org/connect>
- Pricing: <https://feegate.org/pricing>
- Docs: <https://feegate.org/docs>
- Machine-readable price catalog: <https://feegate.org/pricing.json>

## For data providers

If you have data (market data, research, rankings, monitoring, anything an agent would pay for), Feegate handles hosting, x402 payment rails, promotion and settlement. See [feegate.org/jieshao](https://feegate.org/jieshao/).

## License

MIT
