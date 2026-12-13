# DNSBP Terminal

**Zero-dependency Solana Pure Mid-Cap (`$250K–$15M` MC) Swing Radar, Multi-Layer On-Chain Forensics, and Realistic Paper Trading Terminal.**

DNSBP Terminal is a self-hosted, single-process Python 3 standard-library web application (SQLite WAL + Server-Sent Events + vanilla HTML/CSS/JS) built to scan Solana mid-cap setups, audit contract/holder/wallet forensics automatically, watch for structured pullbacks, and evaluate strategies via a realistic paper-trading simulator before risking real capital.

---

## Key Features

- **Zero External Python Dependencies:** Runs entirely on Python 3 stdlib (`http.server`, `sqlite3`, `urllib`, `threading`) with a single-page dark dashboard served from `static/index.html` over live SSE delta streams.
- **Pure Mid-Cap Swing Focus (`$250K–$15M` MC):** Rate-limited radar polling (`gmgn-cli` + DexScreener + GeckoTerminal + Jupiter v3 + Solana RPC) targeting established mid-cap setups instead of ultra-noisy launchpad micro-caps.
- **5-Layer On-Chain Forensics & Manual CA Inspector:**
  1. **Contract & Liquidity Safety:** Mint/freeze authority, renounced status, LP lock/burn checks, and MC/LP ratio checks.
  2. **Holder & Distribution Forensics:** Bundler %, Top-10 / Top-15 holder concentration, CEX/transfer-in wallet flags, and developer history checks.
  3. **15m Market Structure:** Support/resistance zone detection, liquidity depth, and pullback quality scoring.
  4. **Flow & Smart Money Tracking:** Buy/sell pressure analysis and active Smart Money / KOL retention checks.
  5. **Narrative & CT Alpha Watchlist:** Track narrative buckets and manually inspect or pin any Solana Contract Address (CA).
- **Stage-2 Rebound Watcher (`ARMED`):** Monitors qualified tokens for healthier pullback/rebound entries instead of blindly market-buying local tops.
- **Paper Trading Engine (V4.3):**
  - Dynamic Support Stop-Loss & Equal-Risk position sizing.
  - Soft Break-Even Protection (`+20%` moves SL to `-3%`), TP1 Partial Take-Profit with `+3%` Net BEP, and Post-TP1 Trailing Stop (`>= 1.55x`).
  - Liquidity-aware dynamic slippage simulation, Smart Time-Stop (`12h` / `24h` / `36h`), and `12h` Anti-Revenge re-entry cooldown.
  - Equity Curve, Profit Factor, Max Drawdown, Live Readiness Scorecard, and persistent per-trade event timelines.
- **Security & Production Hardening:**
  - Constant-time HTTP Basic Auth with per-client IP rate-limiting (reverse-proxy `X-Forwarded-For` aware), CSRF origin checks, SSRF protection for outbound webhooks/RPC, and strict Base58 CA validation.
  - Unauthenticated `/healthz` (`GET` & `HEAD`) endpoint for uptime monitoring.
  - Optional Telegram Bot and Discord Webhook alerts configured from the Settings modal.

---

## Project Structure

```text
dnsbp-terminal/
├── server.py           # HTTP API, SSE stream, Basic Auth, CSRF & healthz server
├── radar_engine.py     # Background radar loop, Stage-2 watcher & Paper Trading V4.3 engine
├── auditor.py          # 5-layer on-chain forensics & scoring pipeline
├── gmgn_client.py      # Rate-limited gmgn-cli wrapper & Base58 address validator
├── live_prices.py      # Live Solana token & SOL price feeds (Jupiter / DexScreener / GeckoTerminal)
├── solana_rpc.py       # Direct Solana JSON-RPC fallback & on-chain verification
├── narrative.py        # Narrative tagging & meta classification
├── alerts.py           # SSRF-safe Telegram & Discord alert dispatcher
├── db.py               # Thread-safe SQLite (WAL) persistence & masked secret storage
├── test_radar.py       # Self-contained unit & integration test suite (10 suites)
├── static/             # Single-page web dashboard & favicon assets
├── deploy/             # Ubuntu systemd service, Caddy HTTPS reverse proxy & backup scripts
├── docs/               # Trading playbooks & reference documentation
├── start_radar.bat     # Windows quick-start launcher
└── start_24x7.ps1      # Windows resilient 24/7 restart wrapper
```

---

## Requirements

- **Python 3.10+** (no `pip install` required)
- **Optional (for full live scanning):**
  - `gmgn-cli` (`npm install -g gmgn-cli`, requires Node.js 18+) in `PATH` for GMGN radar & holder forensics endpoints
  - A custom Solana RPC endpoint (e.g., Helius) configurable via the dashboard **Settings** panel

---

## Quick Start

1. **Clone the repository:**
   ```bash
   git clone https://github.com/DaniSurya11/dnsbp-terminal.git
   cd dnsbp-terminal
   ```

2. **Run locally:**
   ```bash
   python3 server.py --host 127.0.0.1 --port 8787
   ```
   On Windows, you can also run `start_radar.bat` or `python server.py --port 8787`.

3. **Open the dashboard:**
   Navigate to `http://127.0.0.1:8787`.

### CLI Flags & Environment Variables

| Option / Env Var | Default | Description |
|---|---|---|
| `--host` | `127.0.0.1` | Bind address (`127.0.0.1` recommended behind a reverse proxy) |
| `--port` | `8787` | HTTP server port |
| `--db` | `data/radar.db` | Path to the SQLite database file |
| `--no-auto-scan` | `false` | Start UI/API without the background radar scanning loop |
| `DNSBP_AUTH_USER` | `admin` | HTTP Basic Auth username |
| `DNSBP_AUTH_PASS` | *(empty)* | HTTP Basic Auth password (enables auth when set) |

Example with authentication enabled:

```bash
export DNSBP_AUTH_USER="admin"
export DNSBP_AUTH_PASS="replace-with-strong-password"
python3 server.py --host 127.0.0.1 --port 8787
```

---

## Running Tests

DNSBP Terminal includes a self-contained test suite covering forensics rules, Stage-2 watcher transitions, paper trading SL/TP/trailing math, DB persistence, and server security checks:

```bash
python3 test_radar.py
```

---

## VPS Production Deployment (Linux)

Reference deployment templates for Ubuntu (systemd + Caddy automatic HTTPS + daily SQLite backups) are included under `deploy/`:

- `deploy/install_vps.sh` — Interactive installer for systemd + Caddy + backups
- `deploy/dnsbp-terminal.service` — Hardened systemd unit (`127.0.0.1:8787`, `MemoryMax=512M`, `NoNewPrivileges=true`)
- `deploy/Caddyfile.template` — HTTPS reverse proxy forwarding to loopback
- `deploy/backup_db.sh` — Safe SQLite online backup with retention rotation

Health check endpoint for UptimeRobot or similar monitors:
`GET /healthz` (or `HEAD /healthz`) returns `200 OK` with `{"ok": true, "status": "ok"}`.

---

## Security & Privacy

- **Never commit `data/radar.db` or `.env` files.** Your local SQLite database stores user settings such as optional Telegram/Discord webhooks and custom RPC URLs; it is excluded by `.gitignore`.
- Always set `DNSBP_AUTH_PASS` and terminate TLS via a reverse proxy (e.g., Caddy or Nginx) or VPN (e.g., Tailscale) if exposing the dashboard beyond `localhost`.

---

## Disclaimer

DNSBP Terminal is an open-source market-data analysis and **paper-trading** tool provided for educational and research purposes only. Nothing in this software constitutes financial advice. Cryptocurrency markets—especially Solana memecoins and mid-cap tokens—carry extreme volatility and risk of total loss.

---

## License

Released under the [MIT License](LICENSE).
