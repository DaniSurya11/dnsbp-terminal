# ADR-0004: Single-Row-Per-Mint Audit State & `ENTERED` Exclusivity

- **Status:** Accepted
- **Date:** 2026-12-16

## Context
The dashboard displays tokens across mutually exclusive operational tabs (`Entry Siap`, `Siap Bidik`, `Watchlist`, `Paper`, `Riwayat`). Allowing the same mint to appear simultaneously as an open Paper Trade and an active Entry Signal causes accidental duplicate entries and UI confusion.

## Decision
Key `audits` by `address PRIMARY KEY` and atomically transition `verdict` to `ENTERED` when a Paper Position opens (enforced alongside a SQLite partial unique index `WHERE status = 'OPEN'` on `paper_trades`), transitioning cleanly to `EXPIRED` (`archived=0`) when the position closes. Refuse archiving `ENTERED` rows.

## Consequences
- **Benefits:** `O(1)` lookup by CA and strict anti-duplicate exclusivity across all UI tabs.
- **Trade-offs:** Historical re-audits overwrite the prior `audits` snapshot for that mint rather than storing an append-only event log (partially offset by `paper_trades.events_json`).
