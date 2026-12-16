# Coding Standards (Engineering & Review Guide)

> Mechanical checks (zero non-stdlib imports, zero cross-module private imports, single-source version parity, JS syntax, `/api/*` route parity, broken `file:///` links, `bash -n`, `shellcheck`, `ruff`, and `mypy`) are enforced automatically by `scripts/check.py` and `.github/workflows/ci.yml`. Only judgement invariants belong here.

## 1. Fail-Closed Financial & Security Semantics
- Treat missing, stale, zero, `NaN`, or `Inf` market data (`price`, `mc`, `liquidity`) as untrusted: refuse entry (`WAIT`/`DISARM`/error) and fetch fresh live quotes instead of substituting stale pre-rug metrics.
- Always evaluate emergency `LP-Drain` **before** booking any simulated TP profits.
- Require complete forensics and zero kill-switch flags before automated or manual Paper Position entry: block `REJECTED`, `free_fallback` (`PREVIEW GRATIS`), `deferred_security` (`AUDIT LITE`), `fail_closed`, `DATA KURANG`, `WAJIB RE-AUDIT`, `red_flags`, `reaudit_warning`, and kill-switched/LP-drained `EXPIRED` rows.
- Keep auth lockout and SSRF checks fail-closed: retain all actively locked-out IPs during table pruning, and accept only strictly public unicast IPs (rejecting loopback, private, link-local, multicast, reserved, and NAT64 `64:ff9b::/96` addresses).

## 2. Concurrency & Lock Boundaries
- Perform all network I/O, DNS lookups, and `gmgn-cli` subprocess calls strictly **outside** `_state_lock`, `_queue_lock`, `db._lock`, and `price_feed._lock`.
- Guard cross-thread mutable state consistently on both reads and writes, and use generation counters (`_peak_gen`) when reconciling post-I/O snapshots against concurrent resets.

## 3. Low-Overhead SSE & SQLite Discipline
- Keep `delta_snapshot()` 100% RAM-only (zero SQLite queries) and compact (~2–4 KB).
- Prefer batch SQLite lookups (`get_audits_by_addresses`, `get_revenge_cooldown_map`) over per-token loops in periodic ticks and `/api/state`.
- Migrate live `data/radar.db` files non-destructively and preserve all forensic audit rows referenced by `paper_trades`.

## 4. Honest UI & Bilingual Copy
- Every rejection reason, hold tag, and PnL label in `static/index.html` must reflect exact backend logic (distinguish `Realized PnL` vs `Total Net PnL`; disable actions the backend rejects; surface `reaudit_warning` on active trades).
- When modifying SL/TP/trailing/slippage math, verify single-tick gap-up, gap-down, float-precision, and partial-TP edge cases with deterministic tests.
