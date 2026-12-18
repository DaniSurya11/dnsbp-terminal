# ADR-0002: `gmgn-cli` Subprocess Forensics Split from Free Real-Time Price Feeds

- **Status:** Accepted
- **Date:** 2026-12-16

## Context
GMGN exposes rich Solana bundler, holder, KOL, and Smart Money forensics, but blocks raw HTTP scrapers behind Cloudflare and enforces strict per-IP 429 bans. Meanwhile, 2.5-second live price ticks and 15m/5m OHLCV charts are needed continuously for up to 120 tracked tokens.

## Decision
Invoke pinned `gmgn-cli@1.7.4` via `subprocess.run(..., shell=False)` under a global sliding-window rate limiter (`10 req/60s` background + `4` user priority slots + 429 circuit breaker + in-flight dedup + TTL cache), while offloading all 2.5s prices, liquidity, and OHLCV to free Jupiter v3, DexScreener, and GeckoTerminal APIs (plus optional Helius Solana RPC pre-checks).

## Consequences
- **Benefits:** Sustains 24/7 scanning with zero IP bans while delivering 2.5s live pricing and free 15m/5m charts.
- **Trade-offs:** Subprocess overhead per GMGN call, sensitivity to upstream CLI schema changes (mitigated by pinned installation + runtime `GmgnClient.check_cli_version()` check + health status hints), and mandatory IPv4-first DNS handling (`NODE_OPTIONS` + `net_utils.resolve_public_ips` + proxy HTTP `5xx` short-circuit cooldowns).
