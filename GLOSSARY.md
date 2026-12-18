# DNSBP Mid-Cap Trading Terminal — Canonical Domain Glossary

Monitors established Solana mid-cap tokens (`$250K–$15M` MC), performs five-layer on-chain and off-chain forensics, tracks pullback setups for disciplined entries, and evaluates strategy expectancy through simulated paper trading.

> **Language convention:** This glossary defines canonical **English** domain terms for specs, ADRs, and code review. User-facing dashboard copy in `static/index.html` intentionally uses localized Indonesian trader labels (e.g., `Siap Bidik`, `Entry Siap`, `Riwayat`, `Soft BEP`, `BEP Bersih`).

## Discovery, Forensics & Entry Pipeline

**Mid-Cap Token**:
An established Solana token within the terminal's configured market-capitalization band that is eligible for swing evaluation.
_Avoid_: Trenches token, micro-cap, coin

**Audit**:
A complete five-layer forensic evaluation of a **Mid-Cap Token** covering contract safety, holder distribution, chart structure, order flow, and off-chain narrative.
_Avoid_: Bedah CA, deep scan

**Lite Audit**:
A partial evaluation of a **Mid-Cap Token** that defers contract security and top-holder forensics while market activity or catalyst fuel remains insufficient.
_Avoid_: Watch-lite, deferred security

**Market Preview**:
A live price, liquidity, and chart snapshot assembled without GMGN forensic data while upstream sources are cooling down; tagged separately from **Lite Audit** and ineligible for opening a **Paper Position**.
_Avoid_: Free fallback, Audit Lite

**Kill-Switch Rejection**:
Disqualification of a token that violates a hard safety, liquidity, concentration, or developer-history rule. Never persisted to SQLite; kept transient in memory for manual inspection.
_Avoid_: Disaring, Dicoret, hard reject

**Watchlist Candidate**:
A **Mid-Cap Token** that passes hard kill-switch checks but is held out of entry consideration due to one or more active **Hold Reasons**.
_Avoid_: Pantau

**Hold Reason**:
The primary non-fatal condition preventing a **Watchlist Candidate** from becoming an actionable setup (downtrend, heavy sell flow, distribution, low volume, overextended above support, missing data, or mandatory re-audit).
_Avoid_: Yellow flag

**Rebound Watch**:
A qualified **Mid-Cap Token** whose forensics and catalyst fuel pass, held pending a healthier pullback and green short-term reversal confirmation before entry.
_Avoid_: Sniper, ARMED, Stage-2 watcher

**Confirmed Entry**:
A qualified **Mid-Cap Token** whose forensics, catalyst fuel, and entry timing are all satisfied and actionable for opening a **Paper Position**.
_Avoid_: SCOUT_PASS, Signal, SIAP_ENTRY

**Invalidated Setup**:
A **Watchlist Candidate**, **Rebound Watch**, or **Confirmed Entry** retired to history because price broke invalidation support, market bounds or liquidity failed, the entry window elapsed, a subsequent **Audit** failed kill-switch checks, or an active **Paper Position** closed.
_Avoid_: Disarm, Batal Bidik, EXPIRED

**Archived Token**:
A non-active token explicitly dismissed by the trader from active lists; ignored by background scans until manually restored or re-audited.
_Avoid_: History, Riwayat

**CT Alpha Watchlist**:
A trader-curated list of tokens or tickers that receive narrative confluence priority and immunity from passive watchlist expiration.
_Avoid_: X Alpha list, pinned list

## Paper Trading & Performance

**Paper Position**:
A simulated trade opened on a **Mid-Cap Token** with simulated entry slippage, transaction fees, stop-loss, and staged take-profit targets; mutually exclusive with active discovery lists while open.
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
A mandatory waiting period blocking automated re-entry into a token after stop-loss, any breakeven/soft-protection exit (pre-TP1 or failed post-TP1 rally), losing time-stop, losing trailing gap-down, or liquidity-drain (`>=24h`) exits on a prior **Paper Position**.
_Avoid_: Cooldown, SL block

**Total Net PnL**:
Combined profit or loss across both closed and currently open **Paper Positions**, net of simulated fees and slippage.
_Avoid_: Unqualified "Net PnL"

**Realized Net PnL**:
Locked-in profit or loss from completed closed **Paper Positions**, net of fees and slippage.
_Avoid_: Unqualified "Net PnL"

**Unrealized PnL**:
Mark-to-market profit or loss on currently open **Paper Positions** (computed per open trade and per source/score/MC breakdown in `analytics`).
_Avoid_: Floating PnL

**Live Readiness**:
A statistical gate (`>=30` closed trades in V1; expanded V2 OOS target `>=50` closed trades & `>=25` unique CAs, `PF >= 1.4`, positive closed return, `Max DD <= 25%`) determining whether simulated performance justifies live capital.
_Avoid_: Soak test, scorecard

**Circuit Breaker**:
An automated risk guard that halts automatic **Paper Position** entries on portfolio max drawdown, incremental UTC daily loss, or consecutive losing exits while keeping open-position monitoring and exits active until manual audit-logged resume.
_Avoid_: Global stop, kill-switch

**Stale-Price Forced Exit**:
Time-stop fallback exit when live market prices stay unavailable past the hard cap (`36h` pre-TP1 / `96h` post-TP1), tagged explicitly as an estimated close (`STALE_PRICE_FORCED_EXIT` or `ENTRY_PRICE_FALLBACK`).
_Avoid_: Normal market close
