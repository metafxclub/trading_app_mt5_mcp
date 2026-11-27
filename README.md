# Metafxclub MCP Terminal

A local Windows dashboard for MetaTrader 5's built-in MCP server. Quotes, candles, positions, history and a guarded manual trading panel without an EA. Based on [omesbooks/trading_app_mt5_mcp](https://github.com/omesbooks/trading_app_mt5_mcp).

## Install and open

Use Windows x64 and Python 3.12. Enable MCP in your intended MT5 terminal and start with a demo account.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --require-hashes -r requirements-windows-py312.lock
.\start_terminal.cmd
```

Open **http://127.0.0.1:8790/**. In Settings enter the key from your own MT5 MCP settings. Default MCP address: `http://127.0.0.1:22346/mcp`. Credentials are encrypted with Windows DPAPI. No credential is imported from another application automatically. MT5 permissions remain under your control.

The bundled chart needs no CDN. Startup verifies its SHA-256; the HTTP app enforces a restrictive Content Security Policy and local Host checks. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Update and private state

Stop only this dashboard, update source, run tests and restart `start_terminal.cmd`. Do not stop MT5 or delete private state. The launcher preserves an existing `.local/state` directory in place; otherwise it uses `%USERPROFILE%\.mcp-terminal`. An absolute `MCP_TERMINAL_HOME` overrides that choice. Private state is never part of the repository.

For a background launch use `.venv\Scripts\python.exe -I -B terminal_launcher.py --no-browser`. `MCP_TERMINAL_PORT` can select another loopback port. Do not expose this dashboard through a public proxy.

## Trading and recovery

- Demo-only is on by default. Every mutation rechecks exact account identity and permissions. Account changes invalidate prepared actions.
- Market/pending orders, SL/TP edits, full-position close and pending cancellation depend on the connected tool schema. Unsupported fields are rejected instead of silently dropped.
- Quote freshness, price precision, volume and risk limits are checked on the backend. Missing data or unsupported calculation modes fail closed.
- Every mutation has a durable request ID and expected account identity. SQLite records the intent before dispatch; the same intent is never sent again.
- Timeouts, disconnects, partial results and ambiguous replies are not confirmed fills. The original request survives browser reload and is reconciled using GET only. An unresolved request blocks further writes on that account.
- Tickets are decimal strings. Numeric MCP arguments outside exact representability are refused.
- Omitted SL/TP keeps the existing level; explicit zero removes it. Partial close and nonzero Magic Number are refused when the current schema cannot express them.

If execution is unknown, **do not resend with a new request ID**. Keep the receipt and inspect the same account's MT5 history. Only matching evidence can resolve the result; absence from truncated history does not prove failure. Preserve the ledger, but never publish account data or credentials.

Risk estimates describe price movement to SL. Fees, swap, gaps and slippage can change realized loss. The software does not guarantee execution, profitability or uninterrupted operation.

## AI Trade Council integration

HQ can consume local read APIs and closed-candle metadata without receiving the MT5 API key. The currently observed MT5 MCP market-order schema lacks Magic Number, an explicit slippage limit and a margin/order-check operation. Automated callers must expose these capability gaps and block execution when required guards cannot be enforced. Manual dashboard trading is not proof of automated guard parity.

## Tests

Regression tests use mocked MCP and temporary state. They do not submit broker orders.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v
node --test tests/frontend.test.js
```

Coverage includes protocol ambiguity, connection loss after dispatch, duplicate requests, exact tickets, stale/account-mismatched data, UI request races and offline asset integrity. GitHub Actions runs the suites on Windows.

## Source layout

| File | Responsibility |
|---|---|
| `server.py` | API, account/quote/risk checks and receipts |
| `execution_store.py` | Durable execution intents and recovery |
| `mcp_client.py` | Allowlisted MCP protocol and DPAPI credentials |
| `index.html` | UI and persisted intent recovery |
| `terminal_launcher.py`, `web_security.py` | Local startup and verified assets |
| `tests/` | Offline regression checks |

Only source and public assets belong in Git. Exclude `.local`, `.venv`, `.env`, DPAPI files, account history, logs, settings and execution ledgers from published files.
