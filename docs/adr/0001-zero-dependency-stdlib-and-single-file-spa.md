# ADR-0001: Zero-Dependency Python Stdlib Backend & Single-File Vanilla SPA

- **Status:** Accepted
- **Date:** 2026-12-16

## Context
DNSBP Terminal runs 24/7 on a small single-node Ubuntu VPS (`MemoryMax=512M`) and on Windows laptops without Docker, bundlers, or virtualenvs.

## Decision
Build the backend exclusively on the Python 3.10+ standard library (`http.server`, `sqlite3`, `urllib`, `http.client`, `threading`, `logging`) and serve the dashboard from a vanilla HTML/CSS/JS SPA (`static/index.html`) with hand-rolled SVG candlestick/line/equity charts.

## Consequences
- **Benefits:** ~60 MB steady-state RSS, zero Python supply-chain dependencies, instant startup, zero build step.
- **Trade-offs:** No FastAPI/React ergonomics or compile-time TypeScript; requires `scripts/check.py` (`node --check` + route parity + AST stdlib check) to maintain frontend and backend hygiene.
