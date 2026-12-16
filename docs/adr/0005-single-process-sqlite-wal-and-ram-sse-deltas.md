# ADR-0005: Single-Process SQLite WAL & RAM-Only SSE Delta Streaming

- **Status:** Accepted
- **Date:** 2026-12-16

## Context
Running a personal trading terminal on a single VPS should avoid operational overhead from Redis, Postgres, or multi-worker ASGI brokers while still updating browser charts and PnL every ~2 seconds.

## Decision
Run a single Python `ThreadingHTTPServer` process with a `threading.Lock`-serialized SQLite WAL store, pushing ~2–4 KB RAM-only `delta_snapshot()` packets over Server-Sent Events (capped at 8 concurrent streams via `BoundedSemaphore(8)`) and triggering `/api/state` full refreshes only when `state_rev` increments.

## Consequences
- **Benefits:** Zero external state services, zero SQLite read pressure on 2s price ticks, instant Caddy HTTP/1.1 streaming (`flush_interval -1`).
- **Trade-offs:** Must remain single-process (multi-worker scaling would split in-RAM strikes, cooldowns, and `state_rev`); SSE is bounded to 8 concurrent browser tabs.
