# DNSBP Discovery V2.1 — Pre-Pump Early Discovery & Adaptive Filtering Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan step-by-step with strict TDD (`RED -> GREEN`) and zero hard-safety relaxation.

**Goal:** Shift DNSBP Terminal from re-queuing established `$250K+` leaderboard tickers into catching high-potential emerging tokens (`$80K–$250K+`) **before** major pumps, cleanly separated into `EARLY_DISCOVERY` vs `WATCHLIST` (`Confirmed`), evaluated by age/phase-adaptive volume gates and controlled Scoring V2, with strict hard safety filters intact and quantitative pre-pump catch telemetry (`>=1.5x`, `>=2.0x`, `avg_discovery_mc`, `V1 vs V2`).

**Architecture:** Remains inside the Python 3.12+ stdlib-only single-process monolith (`auditor.py`, `db.py`, `radar_engine.py`, `static/index.html`, `test_radar.py`, `scripts/check.py`) with zero paid APIs (uses free DexScreener `token-boosts/latest/v1` + `token-profiles/latest/v1` + `token-boosts/top/v1` and GMGN-CLI `1h` trending / hot-searches / SM / KOL buys). Live wallet execution (`F-01`) stays `DEFERRED`.

**Tech Stack:** Python 3.12+, SQLite WAL (`ALTER TABLE` additive columns + idempotent backfill), Vanilla JS SPA, `scripts/check.py`, `ruff`, `mypy`, GitHub Actions CI, VPS systemd deploy (no DB reset).

---

## Global Safety & Compatibility Invariants

- All V2.1 opt-in flags (`early_discovery_enabled`, `adaptive_vol_by_phase`, `scoring_v2_clean`) default `False` in `DEFAULT_SETTINGS` so baseline tests stay 100% green, and are explicitly enabled on VPS V2.1 (`radar.db`).
- **Hard safety filters NEVER relax** on Early Discovery (`$80K–$250K`) or Confirmed (`$250K+`): mint/freeze unrenounced, GMGN `is_show_alert`, tax > 2%, `lp_safe_pct < 90%` (`<95%` for early CTO), `bundler > max_bnd`, `dev_hold >= limit`, Token-2022 `permanentDelegate`/`transferFeeConfig`/`transferHook`, `max_non_lp_pct >= 8%`, `max_lp_pct >= 55%`, and live LP-drain exit remain hard-enforced.
- `EARLY_DISCOVERY` tokens **cannot** open Paper Trades until promoted/graduated to Confirmed `SCOUT_PASS` (`>= mc_min` & `>= min_liquidity`).
- Maintain Python 3.12 annotation compatibility, zero unused variables (`ruff`), strict `mypy`, `check.py` `7/7`, and `100%` local/VPS SHA-256 parity.

---

### Task 1: Early-MC Band, Age/Phase Adaptive Volume Gate & Controlled Scoring V2 (`auditor.py`)

- **Step 1 (RED):** Add unit tests in `test_radar.py` (`test_discovery_v21_pipeline`) testing:
  1. `passes_volume_gate` with `adaptive_vol_by_phase=True`: young token (`age_hours=0.5`, `$12K` 1h, `$1.6K` 5m, `buy > sell`) passes while stale `20h` token with identical volume does NOT pass; early `$120K` token passes `"early"` young tier (`$2.5K` 1h, `$500` 5m).
  2. `evaluate_deep_audit` with `early_discovery_enabled=True`: clean `$120K` MC / `$20K` LP token gets `verdict="EARLY_DISCOVERY"` (`entry_stage="NONE"`, `discovery_tier="early_discovery"`), while dangerous `$120K` tokens (unrenounced mint OR `lp_burned=0.40` OR non-CTO `cre_cnt=80`) are still `REJECTED`.
  3. `scoring_v2_clean=True`: stamps `detail["scoring_version"] == "v2"` and awards fresh breakout momentum (`age_hours=1.5`) without double counting.
- **Step 2 (GREEN):** Implement age/phase volume tiers in `passes_volume_gate`, `quick_screen_candidate`, `evaluate_kill_switches`, and `evaluate_deep_audit`.

### Task 2: DB Schema, `EARLY_DISCOVERY` Separation & `discovery_metrics()` Pre-Pump Telemetry (`db.py`)

- **Step 1 (RED):** Test `DEFAULT_SETTINGS` & `update_settings` bounds for `early_discovery_enabled`, `early_mc_min`, `early_min_liquidity`, `adaptive_vol_by_phase`; test additive migration of `discovery_mc`, `discovery_price`, `discovery_ts`, `pre_pump_peak_mult`, `discovery_tier`, `scoring_version`; test immutable `discovery_price`/`discovery_mc` across re-audits, monotonic `pre_pump_peak_mult` via `update_peak_mult`, and `db.discovery_metrics()` pre-pump rates & `V1 vs V2` breakdown.
- **Step 2 (GREEN):** Implement schema migration + idempotent backfill, `upsert_audit` / `update_peak_mult` preservation, `pipeline_counts()` separation, and `discovery_metrics()`.

### Task 3: Free DexScreener Boosts/Profiles + `1h` Trending Discovery & Early Graduation (`radar_engine.py`)

- **Step 1 (RED):** Mock DexScreener `/token-boosts/latest/v1`, `/token-profiles/latest/v1`, `/tokens/v1/solana/...`, GMGN `market_trending("1h")`, and `_lifecycle_tick` to verify:
  1. `$120K` emerging token is discovered (`0` GMGN quota from DexS latest/profiles) and saved as `EARLY_DISCOVERY`.
  2. When live MC grows `$120K -> $270K` (`>= mc_min`) & LP >= `$30K`, `_lifecycle_tick` wakes it up for confirmed graduation and `pre_pump_peak_mult` reflects `2.25x`.
  3. `snapshot()` exposes `early_discovery`, `pipeline.early_discovery`, and `discovery_metrics`.
- **Step 2 (GREEN):** Implement `_fetch_dexs_midcap_boosts` multi-feed rotation, `_TREND_INTERVALS` `1h` priority, `_fetch_track` `early_mc_min`, `_lifecycle_tick` early graduation/expiration, and `snapshot()` telemetry.

### Task 4: Frontend Early Discovery Tab, Pre-Pump Metrics & Settings + Final Deploy & Verify

- **Step 1 (RED):** Add UI/HTTP contract test verifying `static/index.html` exposes `Early` tab (`cntEarly`), pre-pump metrics panel, V2.1 settings keys, and `GET /api/state` returns `early_discovery` + `discovery_metrics`.
- **Step 2 (GREEN):** Update `static/index.html` & `scripts/check.py`, verify `check.py` + `ruff` + `mypy`, commit & push (`GitHub CI success`), deploy safely to VPS (`no DB reset`), enable V2.1 flags (`early_discovery_enabled=True`, `adaptive_vol_by_phase=True`, `scoring_v2_clean=True`), and verify live VPS logs & metrics!
