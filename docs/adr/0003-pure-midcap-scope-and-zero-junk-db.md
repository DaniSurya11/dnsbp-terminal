# ADR-0003: Pure Mid-Cap Scope & Zero-Junk SQLite Policy

- **Status:** Accepted
- **Date:** 2026-12-16

## Context
Earlier versions scanned noisy `<$100K` launchpad micro-caps ("trenches") and persisted every rejected token to SQLite, causing table bloat, UI noise, and frequent rug-pull losses.

## Decision
Restrict the terminal exclusively to Pure Mid-Cap Solana Swings (`$250K–$15M` MC). Never persist `verdict='REJECTED'` rows to SQLite (keep manual inspection rejections ephemeral in RAM `_manual_cache` and count auto-filtered rejections in `_session_filtered`), while retaining `EXPIRED` forensic rows referenced by `paper_trades` indefinitely (`cleanup_old_records` excludes addresses present in `paper_trades`).

## Consequences
- **Benefits:** Compact 24/7 SQLite database (<1 MB), high signal-to-noise dashboard, preserved forensic history for every Paper Trade.
- **Trade-offs:** Auto-filtered false negatives are not persisted to SQLite for post-hoc batch study (full kill-switch rejections are emitted to structured logs, while cheap pre-screen/dead-volume skips increment `_session_filtered` silently).
