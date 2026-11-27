# Upstream and bundled components

MCP Terminal originated at https://github.com/omesbooks/trading_app_mt5_mcp
(baseline commit `388f3095fb90f8c786ee6f81685fabe8226f54e1`).
This repository preserves that history and identifies subsequent changes separately.
The upstream snapshot did not include a source-code license; this notice does not
grant or replace the upstream author's licensing terms.

TradingView Lightweight Charts 4.2.0 is bundled unchanged in
`assets/lightweight-charts.js`. Its Apache 2.0 license and attribution are in
`assets/licenses/`. SHA-256:
`46fc69534ec098f095bbcd1d9a26d693d39a8b9eeff7343536765b3dd28c2bdf`.

Python dependency versions and artifact hashes for Windows x64 / Python 3.12
are recorded in `requirements-windows-py312.lock`. User credentials, trading
history, account configuration, and execution ledgers are never distribution files.
