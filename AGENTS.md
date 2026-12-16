# DNSBP Terminal — Agent Navigation

Zero-dependency Python 3.10+ stdlib app (SQLite WAL + SSE delta stream + single-file `static/index.html`).
Verify every change with one command: `python3 scripts/check.py`

## Context Pointers
- Editing domain terms, audit states, Paper Trade lifecycle, or UI labels -> read `GLOSSARY.md`
- Changing architecture, soak invariants, SSRF transport, or GMGN rate limits -> read `docs/adr/`
- Reviewing a diff or PR -> read `CODING_STANDARDS.md` (review-only; mechanical rules live in `scripts/check.py` & `pyproject.toml`)
- Deploying, backing up, restoring, or debugging VPS -> inspect `deploy/` (`deploy.sh`, `rollback.sh`, `restore_db.sh`, `backup_db.sh`)
- `docs/sol_*.md` are historical manual trading playbooks, NOT specs for the V4.3+ automated engine.
