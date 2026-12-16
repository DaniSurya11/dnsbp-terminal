# DNSBP Mid-Cap Trading Terminal — Canonical Domain Glossary

Monitors established Solana mid-cap tokens (`$250K–$15M` MC), performs five-layer on-chain and off-chain forensics, tracks pullback setups for disciplined entries, and evaluates strategy expectancy through simulated paper trading.

## Discovery, Forensics & Entry Pipeline

**Mid-Cap Token**:
An established Solana token within the terminal's configured market-capitalization band that is eligible for swing evaluation.
_Avoid_: Trenches token, micro-cap, coin

**Audit**:
A complete five-layer forensic evaluation of a **Mid-Cap Token** covering contract safety, holder distribution, chart structure, order flow, and off-chain narrative.
_Avoid_: Bedah CA, deep scan

**Lite Audit**:
A partial evaluation of a **Mid-Cap Token** (`deferred_security=True`) that defers contract security and top-holder forensics while market activity or catalyst fuel remains insufficient.
_Avoid_: Watch-lite, deferred security, Audit Lite

**Market Preview**:
A live price, liquidity, and chart snapshot (`source_tag="free_fallback"`) assembled without forensic data when upstream GMGN sources are cooling down; ineligible for opening a **Paper Position**.
_Avoid_: Free fallback, Preview Gratis, Audit Lite

**Kill-Switch Rejection**:
Disqualification of a token that violates a hard safety, liquidity, concentration, or developer-history rule. Never stored in SQLite (`verdict="REJECTED"` stays transient in RAM).
_Avoid_: Disaring, Dicoret, hard reject

**Watchlist Candidate**:
A **Mid-Cap Token** that passes hard kill-switch checks (`verdict="WATCHLIST"`) but is held out of entry consideration due to one or more active **Hold Reasons**.
_Avoid_: Pantau

**Hold Reason**:
The primary non-fatal condition (`hold_tag`) preventing a **Watchlist Candidate** from becoming an actionable setup (such as `DOWNTREND`, `ARUS JUAL`, `DISTRIBUSI`, `VOL SEPI`, `OVEREXTENDED`, `DATA KURANG`).
_Avoid_: Yellow flag

**Rebound Watch**:
A qualified **Mid-Cap Token** (`verdict="SCOUT_PASS"`, `entry_stage="ARMED"`) whose forensics and catalyst fuel pass, held pending a healthier pullback and green short-term reversal confirmation before entry.
_Avoid_: Sniper, ARMED, Siap Bidik, Stage-2 watcher

**Confirmed Entry**:
A qualified **Mid-Cap Token** (`verdict="SCOUT_PASS"`, `entry_stage="ENTRY_TRIGGERED"`) whose forensics, catalyst fuel, and entry timing are all satisfied and actionable for opening a **Paper Position**.
_Avoid_: SCOUT_PASS, Signal, Entry Siap, SIAP_ENTRY

**Invalidated Setup**:
A **Watchlist Candidate**, **Rebound Watch**, or **Confirmed Entry** transitioned to `verdict="EXPIRED"` because price broke invalidation support, market bounds were violated, the entry window elapsed, or a subsequent **Audit** failed kill-switch checks.
_Avoid_: Disarm, Batal Bidik, EXPIRED

**Archived Token**:
A non-`ENTERED` token explicitly dismissed (`archived=1`) by the trader from active lists; ignored by background scans until manually restored or re-audited.
_Avoid_: History, Riwayat

**CT Alpha Watchlist**:
A trader-curated list of tokens or tickers that receive narrative confluence priority and immunity from passive watchlist expiration.
_Avoid_: X Alpha list, pinned list

## Paper Trading & Performance

**Paper Position**:
A simulated trade opened on a **Mid-Cap Token** (`paper_trades` row + `audits.verdict="ENTERED"`) with simulated entry slippage, transaction fees, stop-loss, and staged take-profit targets.
_Avoid_: Scout, peluru, bullet, ENTERED

**Soft Loss-Protection Stop**:
A pre-TP1 protective stop tightened to `-3%` below entry after an open **Paper Position** reaches an initial unrealized gain, reducing downside risk without guaranteeing breakeven.
_Avoid_: Soft BEP, S-BEP, breakeven

**Post-TP1 Breakeven Stop**:
A protective stop placed above entry (default `+3%`) after TP1 partial profit-taking to lock net profit on the remaining **Paper Position** after fees and slippage.
_Avoid_: BEP bersih, net BEP

**Trailing Stop**:
A ratcheting exit floor that follows upward price movement on a **Paper Position** after partial profit-taking to protect accumulated gains.
_Avoid_: TRL, TRL-TP1, moonbag trail

**Anti-Revenge Cooldown**:
A mandatory waiting period blocking automated re-entry into a token after `CLOSED_SL`, `CLOSED_BEP` (failed post-TP1 rally), losing `CLOSED_TIMESTOP`, or `CLOSED_LP_DRAIN` (`>=24h`) exits on a prior **Paper Position**.
_Avoid_: Cooldown, SL block

**Total Net PnL**:
Combined profit or loss across both closed and currently open **Paper Positions**, net of simulated fees and slippage (`paper_summary.net_pnl_usd`).
_Avoid_: Unqualified "Net PnL"

**Realized Net PnL**:
Locked-in profit or loss from completed closed **Paper Positions**, net of fees and slippage (`paper_analytics.*.net_pnl_usd`).
_Avoid_: Unqualified "Net PnL"

**Unrealized PnL**:
Mark-to-market profit or loss on currently open **Paper Positions** (`paper_analytics.*.unrealized_pnl_usd`).
_Avoid_: Floating PnL

**Live Readiness**:
A statistical gate (`>=30` closed trades, `PF >= 1.4`, positive closed return, `Max DD <= 25%`) determining whether simulated performance justifies live capital.
_Avoid_: Soak test, scorecard
