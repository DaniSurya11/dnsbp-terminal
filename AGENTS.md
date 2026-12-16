# DNSBP Terminal — Agent Navigation

Zero-dependency Python 3.10+ stdlib app (SQLite WAL + SSE delta stream + single-file `static/index.html`).
Verify every change with one command: `python3 scripts/check.py`

## Context Pointers
- Editing domain terms, audit states, Paper Trade lifecycle, or UI labels -> read `GLOSSARY.md`
- Implementing or reviewing code (fail-closed trading rules, lock boundaries, SSRF/auth/soak invariants, SQLite & SSE discipline) -> read `CODING_STANDARDS.md`
- Changing core architecture decisions or GMGN rate-limit / SQLite WAL trade-offs -> read `docs/adr/`
- Changing outbound SSRF HTTP / IPv4-first DNS pinning -> read `net_utils.py`
- Deploying, backing up, restoring, or hardening VPS -> inspect `deploy/`
- Historical manual trading notes live in `docs/sol_*.md` (automated V4.3+ engine rules are defined in `GLOSSARY.md`, `CODING_STANDARDS.md`, and `docs/adr/`).
