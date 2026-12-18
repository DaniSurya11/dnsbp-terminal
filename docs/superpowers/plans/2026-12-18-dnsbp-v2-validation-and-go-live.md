# DNSBP Terminal V4.3.4 — Post-Implementation Validation & Phased Go-Live Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan step-by-step only after explicit user sign-off. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Commit & preserve the completed Phase 0–4 V4.3.4 codebase cleanly, safely exit Dashboard-Only Mode when approved, execute isolated live Paper Trading validation (`Exp A -> Exp B -> Exp C -> Final Paper Trading V2 OOS`), and establish a hard statistical gate before any future `F-01` live-wallet work.

**Architecture:** All Phase 0–4 backend/frontend/security/infra changes are already deployed identically (`18/18` SHA-256 parity) on VPS `/opt/dnsbp-terminal` and `D:\dnsbp-terminal`. Remaining work is operational orchestration and controlled validation over the existing monolith (`server.py`, `radar_engine.py`, `db.py`, SQLite WAL, Caddy reverse proxy, systemd service `--no-auto-scan` drop-in). Zero changes to trading architecture or providers; `F-01` (live wallet) remains strictly `DEFERRED`.

**Tech Stack:** Python 3.12 stdlib, SQLite WAL, systemd, Caddy, PowerShell + OpenSSH/SCP, `scripts/check.py`, `scripts/replay_v434.py`.

**Spec:** `DNSBP_IMPLEMENTATION_PLAN_V4.3.4_FINAL_REVIEW_V4.3.md` & `DNSBP_IMPLEMENTATION_PLAN_V4.3.4_FINAL_REVIEW.md`

---

## Global Constraints

- Do **NOT** delete or overwrite V1 soak history (`32` trades: `30` closed, `2` OPEN, `69` audits, `FER 8/30 = 26.67%`); keep an immutable backup copy before starting V2.
- Keep **all strategy flags (`[PROPOSED]`) isolated one experiment group at a time**: never mix `Exp A`, `Exp B`, and `Exp C` changes inside the same tuning round.
- **Final Paper Trading V2 (`Frozen OOS`)** MUST use a clean new dataset separate from V1 and `Exp A/B/C` mini-soaks, with **zero mid-run parameter changes**.
- **`F-01` (Live Wallet & On-Chain Swap)** stays **`DEFERRED`** (`0` signing modules, `0` live capital at risk) until Final Paper Trading V2 passes all criteria simultaneously.
- Keep VPS secrets env-only (`/etc/dnsbp-terminal.env`, `DNSBP_LOCK_DB_SECRETS=1`) and keep `scripts/check.py` `7/7` green across every step.

## Review Focus

- **V1 Drawdown Blocks Auto-Entry Immediately on Unpause:** V1 DB already sits at `-$57.36` / `-40.31%` Max DD (`> cb_max_drawdown_pct = 25.0%`), so unpausing `--no-auto-scan` on the same DB without archiving or manual CB resume would silently block all auto-entries.
- **Accidental Secret or DB File Commit in Git:** `*.db`, `.secrets.env`, backups, and local audit scratch files must remain excluded when committing `D:\dnsbp-terminal` to GitHub.
- **Mixing Legacy Settings with Exp A/B/C Flags:** Unintended residual DB `settings` rows from prior experiments could leak into the next experiment or Final OOS if settings are not explicitly verified before freeze.
- **Quota / Rate-Limit Spike After Unpause (`GMGN <= 10/m`):** Removing `--no-auto-scan` resumes full discovery loops; monitoring `/api/diagnostics` and `gmgn_client.stats()` right after unpause catches `429` bursts early.
- **Stopping Too Soon or Moving Goalposts on Paper V2:** Reaching `>= 50` closed trades with high Win Rate alone (while `Net PnL <= 0` under `+1.0%` slippage stress or single-CA concentration `> 12%`) is a **FAIL** and must trigger stop + re-tuning on a fresh dataset, never mid-run edits.

---

### Task 1: Commit & Push Completed Phase 0–4 Codebase in Git

**Files:**
- Verify & Stage: tracked modified code, tests, deploy templates, and docs in `D:\dnsbp-terminal`
- Exclude: runtime/local DBs, archives (`*.db`, `*.zip`, `*.tar.gz`), `.secrets.env`, and ad-hoc report drafts (`01_PERFORMANCE_REPORT.md`, `02_TRADE_FORENSICS.md`, `FULL_PIPELINE_AUDIT_REPORT.md`) unless user requests versioning them.

- [ ] **Step 1: Verify guardrail suite & replay baseline locally**
  - Run: `python -B scripts/check.py` and `python -B scripts/replay_v434.py`
  - Expected: `ALL DNSBP GUARDRAIL CHECKS PASSED!` and `closed=30 open=2 closed_net=$-56.9555 live_net=$-57.3600`

- [ ] **Step 2: Inspect `git diff --stat` and stage only Phase 0–4 deliverables**
  - Verify zero plaintext secrets in staged diff (`git diff --cached | Select-String "helius|api-key|bot[0-9]|discord.com/api/webhooks"` -> empty).

- [ ] **Step 3: Commit & push to `origin/main` (requires explicit user confirmation if remote push desired)**
  - Run: `git commit -m "feat(v4.3.4): complete phase 0-4 security, accounting, resilience, SSOT, and UI fixes"`

---

### Task 2: Pre-Live Archival & Unpause Preparation (`Dashboard-Only -> Exp A`)

**Files on VPS:**
- Archive `/opt/dnsbp-terminal/data/radar.db` -> `/opt/dnsbp-backups/radar_v1_soak30_final.db.gz`
- Modify systemd: remove `/etc/systemd/system/dnsbp-terminal.service.d/dashboard-only.conf`
- Modify Caddy: remove `@readonly_block` in `/etc/caddy/Caddyfile` while preserving all security/CSP headers
- Runtime Settings (`DB`): enable **Experiment A only** (`cto_early_exemption=True`, `cex_transfer_in_exemption=True`; keep `Exp B` & `Exp C` flags `False`/`legacy`)

- [ ] **Step 1: Create immutable V1 final backup & verify checksum**
  - Run `/usr/local/bin/dnsbp-backup.sh` and copy verified archive to `/opt/dnsbp-backups/radar_v1_soak30_final.db.gz` (`secrets=0`, `integ=ok`, `trades=32`).

- [ ] **Step 2: Decide & initialize clean V2 working DB (recommended) OR manual CB resume on existing DB**
  - Recommended: initialize fresh `/opt/dnsbp-terminal/data/radar.db` via `RadarDB(...)` (`$150.00` clean equity baseline so V1 `-40.3%` DD does not block `cb_max_drawdown_pct=25%`), verifying `0` plaintext DB secrets via `--verify-env-secrets`.
  - Alternative (only if user picks retaining 32 V1 trades live): keep `radar.db` and execute `POST /api/paper/circuit-breaker/resume` after unpause.

- [ ] **Step 3: Apply isolated `Exp A` settings & verify flags**
  - Set `cto_early_exemption=True`, `cex_transfer_in_exemption=True`; assert `scoring_v2_clean=False`, `soft_bep_mode="legacy_minus3"`, `adaptive_post_tp1_trailing=False`, `fee_aware_sizing=False`, `progressive_loss_cooldown=False`, `ca_max_loss_entries=0`.

- [ ] **Step 4: Remove Dashboard-Only blocks & restart services**
  - Remove `/etc/systemd/system/dnsbp-terminal.service.d/dashboard-only.conf`, reload systemd, remove `@readonly_block` from `/etc/caddy/Caddyfile`, run `caddy validate --config /etc/caddy/Caddyfile && systemctl reload caddy`, restart `dnsbp-terminal`.
  - Verify `ps -ef` shows `/usr/bin/python3 /opt/dnsbp-terminal/server.py --host 127.0.0.1 --port 8787 --require-auth` (NO `--no-auto-scan`), `/healthz` returns `ok`, and `/api/diagnostics` shows active `radar` + `price` threads.

---

### Task 3: Execute & Evaluate Mini-Soak Experiment A (`Discovery & Filtering`)

**Scope:** `F-03` (`<$1M` priority / `24h` demotion), `F-04` (`cto_early_exemption`), `F-05` (`cex_transfer_in_exemption`).

- [ ] **Step 1: Accumulate Mini-Soak sample (`>= 15–20` closed trades or `>= 3` days)**
  - Monitor `GMGN <= 10 req/m`, `429` count, `error_count`, and RSS memory `< 150MB` via `/api/diagnostics` and logs.

- [ ] **Step 2: Run offline evaluation on an isolated copy (`scripts/replay_v434.py`)**
  - Measure: `<$1M` entry share, early CTO & CEX token capture rate, `FER`, `Max DD <= 25%`, and inspect whether any serial rug slipped past `cto_early_exemption`.
  - Gate: keep only winning Exp A toggles (`cto_early_exemption`, `cex_transfer_in_exemption`) if false-entry / rug-leakage stays controlled; revert offending toggle if false entries spike.

---

### Task 4: Execute & Evaluate Mini-Soak Experiment B (`Scoring & Watchlist`)

**Scope:** `F-06` (`scoring_v2_clean=True`), `F-07` (`max_active_watchlist=60`, `watchlist_grace_mins=15.0`). Exp C stays `OFF`.

- [ ] **Step 1: Snapshot Exp A DB -> enable `scoring_v2_clean=True`**
  - Verify `POST /api/settings` applies cleanly and verify Exp C remains `False`/`legacy`.

- [ ] **Step 2: Accumulate Mini-Soak sample (`>= 15–20` closed trades or `>= 3` days)**
  - Measure Watchlist -> `ARMED` -> `OPEN` conversion rate, active Watchlist slot coverage (`<= 60` ticked every `2.5s`), grace extensions, and `FER`.
  - Gate: confirm scoring dedup + grace improves candidate quality without filling Watchlist with stale zombies.

---

### Task 5: Execute & Evaluate Mini-Soak Experiment C (`Sizing, Exit & Cooldown Cap`)

**Scope:** `F-02`, `F-08b` (`progressive_loss_cooldown=True`, `ca_max_loss_entries=2`), `F-10` (`soft_bep_mode="net_plus3"`, `adaptive_post_tp1_trailing=True`), `F-11` (`fee_aware_sizing=True`, `lp_exposure_cap_pct=0.12`).

- [ ] **Step 1: Snapshot Exp B DB -> enable Exp C settings**
  - Confirm `GET /api/state` reflects `soft_bep_mode="net_plus3"`, `adaptive_post_tp1_trailing=True`, `fee_aware_sizing=True`, `lp_exposure_cap_pct=0.12`, `progressive_loss_cooldown=True`, `ca_max_loss_entries=2`.

- [ ] **Step 2: Accumulate Mini-Soak sample (`>= 15–20` closed trades or `>= 3` days)**
  - Measure: Average Win / Average Loss ratio, Profit Factor, slippage accuracy (`slip_pct` + `slip_usd` logs), `CLOSED_BEP` net outcome, `Max DD <= 25%`, and verify `ca_max_loss_entries=2` stops repeat-loss bleeding on single CAs.

---

### Task 6: Final Paper Trading V2 (`Frozen Out-of-Sample` & Live-Capital Gate)

**Scope:** Freeze exact winning configuration from Tasks 3–5 on a **brand-new clean SQLite dataset** isolated from V1 & Mini-Soak A/B/C runs. Zero parameter modifications allowed while active.

- [ ] **Step 1: Archive Mini-Soak DB -> initialize clean Final V2 OOS DB -> lock & record config hash**
  - Record exact SHA-256 of settings JSON and verify `scripts/check.py` `7/7` PASS before starting V2 clock.

- [ ] **Step 2: Collect full Frozen OOS sample**
  - Continue uninterrupted until ALL sample minimums hold:
    - `closed_count >= 50`
    - `unique_ca_count >= 25`
    - `max_single_ca_share <= 12%`
    - `duration_utc_days >= 7`

- [ ] **Step 3: Evaluate all simultaneous PASS criteria across MC cohorts (`$250K–$500K`, `$500K–$1M`, `$1M–$5M`)**
  - Require ALL simultaneous conditions:
    - `Net PnL > $0` after `gas $0.35`/side + dynamic slippage **AND** remains `> $0` under `+1.0%` slippage stress simulation
    - `Profit Factor >= 1.35`
    - `Max Drawdown <= 25%`
    - Acceptable `FER` & Missed Opportunity Rate (`MOR`) with zero invariant violations (`CLOSED_REM_NONZERO == 0`, `3`-bucket reconciliation diff `== 0`)
  - **If PASS:** Produce Final V2 Validation Report and request explicit approval to design a separate specification for **`F-01` (Live Wallet & On-Chain Execution)**.
  - **If FAIL:** Mark **`FAIL`** (do NOT tweak parameters mid-run); stop auto-trading back to Dashboard-Only Mode, return to isolated experiment tuning, and restart Final V2 on another clean dataset.
