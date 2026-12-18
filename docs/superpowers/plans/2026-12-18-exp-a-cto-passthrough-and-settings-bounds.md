# Experiment A CTO Passthrough & Settings Validation Fix Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-step. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix Bug #1 (early-CTO candidates dropped prematurely at `quick`/`fast` stages before reaching `stage="full"` when `cto_early_exemption=True`) and Bug #2 (`num_bounds` & `soft_bep_mode` validation in `db.update_settings()`), verify with TDD unit tests (`Bug #3`), and deploy safely to VPS without resetting the active Experiment A V2 DB.

**Architecture:** All changes remain strictly inside the existing Python 3 stdlib-only monolith (`auditor.py`, `radar_engine.py`, `db.py`, `test_radar.py`). Deploy updates source code on VPS only (`0` DB reset, preserving active Experiment A `WATCHLIST` & any open/closed paper trades).

**Tech Stack:** Python 3.12 stdlib, SQLite WAL, `scripts/check.py` (7 guardrails), SSH/SCP + systemd restart.

**Spec:** `DNSBP_IMPLEMENTATION_PLAN_V4.3.4_FINAL_REVIEW_V4.3.md` (`F-04`, `F-23`, `F-25a`) & live VPS audit findings `2026-12-18`.

---

## Global Constraints

- Do **NOT** reset or modify existing rows in VPS `/opt/dnsbp-terminal/data/radar.db` during deployment.
- Keep `cto_early_exemption=False` in `DEFAULT_SETTINGS` so baseline compatibility stays intact when Experiment A is off; keep `F-01` `DEFERRED`.
- Every fix must start with a failing RED test in `test_radar.py`, pass GREEN, pass `python -B scripts/check.py` locally and on VPS, and keep `100%` SHA-256 parity between `D:\dnsbp-terminal` and `/opt/dnsbp-terminal`.

## Review Focus

- **Do not weaken serial-rug rejection when `cto_early_exemption=False`:** Baseline config must keep rejecting `<1500` holders / `<$100K` LP with `cre_cnt >= 50` or `rug_ratio >= 70%` at every stage (`quick`, `fast`, `full`).
- **Do not bypass `dev <= 0.1%`, `bundler < 15%`, `holders >= 600`, or `liq >= $30K` at `quick`/`fast`:** Unsafe deployers (`CALYPSO`-style `dev > 0.1%` or `<600` holders or high bundler) must still be killed cleanly before spending security/holder GMGN calls.
- **Keep `lp_safe_pct >= 95%` & `bundler_top15 < 4` enforced at `stage="full"`:** `quick`/`fast` only defers clean early-CTO candidates to `stage="full"`; `stage="full"` never assumes `lp_safe_pct = 100.0`.
- **Keep valid `POST /api/settings` payloads unbroken:** Only clamp/reject genuinely out-of-bounds or invalid `soft_bep_mode` values.

---

### Task 1: Fix `F-04` Early-CTO Passthrough in `auditor.py` & `radar_engine.py`

**Files:**
- Modify: `auditor.py:159-250` (`evaluate_kill_switches`, `quick_screen_candidate`)
- Modify: `radar_engine.py:1989-2062` (`_fetch_midcap_trending`, `_fetch_hot_searches`)
- Test: `test_radar.py:4037-4054` (`test_phase3_strategy_ssot_and_experiments`)

**Interfaces:**
- Consumes: `check_mature_cto_exemption(...) -> tuple[bool, bool]` in `auditor.py:144`
- Produces: `evaluate_kill_switches(..., has_cto_metadata: bool = True)` & `cand["cto_flag"]`, `cand["dexscr_update_link"]` passthrough

- [ ] **Step 1: Write failing tests (RED) in `test_radar.py`**
  - Verify `quick_screen_candidate` passes a clean early-CTO candidate (`holders=750, liq=45_000, dev_hold=0.05, bundler=8.0, cre_cnt=80, rug_ratio=0.85`) when `cto_early_exemption=True` (both with `cto_flag=True` and when leaderboard omits `cto_flag`), while STILL rejecting when `cto_early_exemption=False` OR when `dev_hold=0.5`.
  - Verify `evaluate_kill_switches(..., stage="fast", dexscr_upd=True, cto_flag=False)` passes clean early-CTO (`cre_cnt=80`) when `cto_early_exemption=True` so it reaches `stage="full"`.
  - Verify `evaluate_deep_audit(..., stage="full", lp_burned=0.50)` STILL rejects unburned/unlocked early CTO (`lp_safe_pct=50% < 95%`).

- [ ] **Step 2: Run `python -B test_radar.py` to confirm RED failure**
  - Expected: `AssertionError` because `quick_screen_candidate` and `stage="fast"` with `dexscr_upd=True` currently return `REJECTED`.

- [ ] **Step 3: Implement minimal fix in `auditor.py` and `radar_engine.py`**
  - In `radar_engine.py` (`_fetch_midcap_trending` & `_fetch_hot_searches`), forward optional `"cto_flag"` and `"dexscr_update_link"` onto `cand` (`None` if absent in raw leaderboard dict).
  - In `auditor.py` (`evaluate_kill_switches` & `quick_screen_candidate`), accept `defer_cto_check: bool = False`:
    - When `stage == "fast"`: set `eff_lp_safe = 100.0 if (early_cto_enabled and (cto_flag or dexscr_upd)) else 0.0`.
    - When `stage == "quick"`: set `eff_lp_safe = 100.0 if early_cto_enabled else 0.0`, and if raw leaderboard omitted `cto_flag` and `dexscr_update_link` (`None`), allow deferral to full audit only while `holders >= 600`, `liq >= 30_000`, `dev_hold_pct <= 0.1`, `bundler_pct < 15.0` all hold.
    - When `stage == "full"`: use strict `lp_safe_pct` + strict `(cto_flag or dexscr_upd)` unchanged.

- [ ] **Step 4: Run `python -B scripts/check.py` to verify GREEN**
  - Expected: `ALL DNSBP GUARDRAIL CHECKS PASSED!` (`16/16` suites).

---

### Task 2: Add Missing Phase 3 Settings Bounds & Enum Validation in `db.py`

**Files:**
- Modify: `db.py:697-786` (`update_settings`)
- Test: `test_radar.py` (`test_phase4_http_security_ui_and_docs`)

- [ ] **Step 1: Write failing tests (RED) in `test_radar.py`**
  - Assert `db.update_settings({"lp_exposure_cap_pct": -1.0, "watchlist_grace_mins": -10.0, "max_active_watchlist": 5, "ca_max_loss_entries": 99})` clamps cleanly to `(0.0, 0.0, 10, 10)`.
  - Assert `POST /api/settings` with `{"soft_bep_mode": "invalid_mode"}` returns HTTP `400`.

- [ ] **Step 2: Run `python -B test_radar.py` to confirm RED failure**
  - Expected: `AssertionError` (unclamped values / `200` on invalid `soft_bep_mode`).

- [ ] **Step 3: Implement bounds & enum check in `db.py:update_settings`**
  - Add `"lp_exposure_cap_pct": (0.0, 5.0)`, `"watchlist_grace_mins": (0.0, 120.0)`, `"max_active_watchlist": (10.0, 200.0)`, `"ca_max_loss_entries": (0.0, 10.0)` to `num_bounds`.
  - Raise `ValueError("soft_bep_mode harus 'legacy_minus3' atau 'net_plus3'.")` if `k == "soft_bep_mode"` and normalized string not in `("legacy_minus3", "net_plus3")`.

- [ ] **Step 4: Run `python -B scripts/check.py` to verify GREEN**
  - Expected: `7/7` checks + `16/16` test suites PASS.

---

### Task 3: Deploy Patch to VPS, Verify Parity, Commit & Push

**Files:**
- Upload: `auditor.py`, `radar_engine.py`, `db.py`, `test_radar.py` -> `/opt/dnsbp-terminal/`
- Preserve: `/opt/dnsbp-terminal/data/radar.db` (take pre-deploy backup first; verify DB trade/audit counts intact)

- [ ] **Step 1: Backup VPS DB & code pre-patch**
  - Run `/usr/local/bin/dnsbp-backup.sh` and create tarball `/opt/dnsbp-backups/code_pre_expa_fix_<ts>.tar.gz`.

- [ ] **Step 2: Upload the 4 updated files, restart `dnsbp-terminal`, verify live runtime & VPS tests**
  - Verify `systemctl is-active dnsbp-terminal caddy`, `curl http://127.0.0.1:8787/healthz`, `EXP_A_FLAGS` unchanged, `0` errors in `journalctl`, and `python3 -B /opt/dnsbp-terminal/scripts/check.py` `7/7` PASS on VPS.

- [ ] **Step 3: Commit & push locally**
  - Run `git commit` + `git push origin main` on `D:\dnsbp-terminal`.
