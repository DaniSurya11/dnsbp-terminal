# Coding Standards (Review-Only Judgement Guide)

> Mechanical checks (zero non-stdlib imports, private cross-module imports, version parity, JS syntax, `/api/*` route parity, broken `file:///` links, ruff/mypy/shellcheck) are enforced automatically by `scripts/check.py` and `.github/workflows/ci.yml`. Only judgement calls belong here.

## 1. Fail-Closed Financial & Security Semantics
- Treat missing, stale, zero, `NaN`, or `Inf` market data (`price`, `mc`, `liquidity`) as untrusted: refuse entry (`WAIT`/`DISARM`/error), never substitute stale pre-rug metrics as fresh.
- Always evaluate emergency `LP-Drain` **before** booking any simulated TP profits.
- Never allow automated or manual entry on tokens with incomplete forensics (`deferred_security`, `free_fallback`, `fail_closed`, `DATA KURANG`) or kill-switch rejections (including `EXPIRED` rows whose reason starts with `Dicoret`).
- Keep auth lockout and SSRF checks fail-closed: never evict actively locked-out IPs, and reject any host resolving to even one non-global IP.

## 2. Concurrency & Lock Boundaries
- Never execute network I/O, DNS lookups, or `gmgn-cli` subprocess spawns while holding `_state_lock`, `_queue_lock`, `db._lock`, or `price_feed._lock`.
- Guard cross-thread mutable state consistently on both reads and writes, and use generation counters when reconciling post-I/O snapshots against concurrent resets (`_peak_gen`).

## 3. Low-Overhead SSE & SQLite Discipline
- Keep `delta_snapshot()` 100% RAM-only (zero SQLite queries) and compact (~2–4 KB).
- Prefer batch SQLite lookups (`get_audits_by_addresses`, `get_revenge_cooldown_map`) over per-token loops in periodic ticks and `/api/state`.
- Every schema change must migrate live `data/radar.db` files non-destructively and preserve forensic audit rows referenced by `paper_trades`.

## 4. Honest UI & Bilingual Copy
- Every rejection reason, hold tag, and PnL label in `static/index.html` must reflect the exact backend logic (distinguish `Realized PnL` vs `Total Net PnL`; disable actions the backend will reject).
- When modifying SL/TP/trailing/slippage math, review single-tick gap-up, gap-down, float-precision, and partial-TP edge cases with deterministic tests.
