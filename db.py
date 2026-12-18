"""SQLite WAL persistence for DNSBP Terminal V4.3.4 — Pure Mid-Cap Solana Swing & Paper Trading."""

from contextlib import contextmanager
import json
import logging
import math
import os
import sqlite3
import threading
import time
from typing import Any, Callable, Iterator, Optional

from auditor import (
    MODE_MIDCAP,
    build_trade_plan,
    compute_position_size_usd,
    compute_post_tp1_trailing_trigger,
    compute_soft_bep_trigger_pct,
)
from net_utils import normalize_helius_url

logger = logging.getLogger("dnsbp.db")

DEFAULT_SETTINGS: dict[str, Any] = {
    "mc_min": 250000,
    "mc_max": 15000000,
    "min_liquidity": 30000,
    "max_bundler_pct": 25.0,
    "max_top10_pct": 24.0,
    "max_bot_pct": 70.0,
    "max_dev_hold_pct": 3.0,
    "min_vol_1h": 25000,
    "adaptive_min_vol_1h": 15000,
    "min_vol_5m": 2000,
    "min_watchlist_vol_1h": 3000,
    "velocity_spike_mult": 3.0,
    "scout_size_usd": 35.0,
    "equal_risk_sizing": True,
    "paper_starting_budget": 150.0,
    "max_open_paper": 4,
    "sl_pct": 20.0,
    "dynamic_support_sl": True,
    "min_sl_pct": 15.0,
    "max_sl_pct": 24.0,
    "max_dist_support_pct": 32.0,
    "min_room_resistance_pct": 8.0,
    "adaptive_tp_by_mc": True,
    "soft_bep_trigger_pct": 20.0,
    "revenge_cooldown_hours": 12.0,
    "progressive_loss_cooldown": False,
    "ca_max_loss_entries": 0,
    "cb_max_drawdown_pct": 25.0,
    "cb_daily_loss_usd": 25.0,
    "cb_max_loss_streak": 4,
    "cb_streak_pause_hours": 12.0,
    "tp1_mult": 1.4,
    "tp2_mult": 2.0,
    "tp3_mult": 3.0,
    "post_tp1_bep_pct": 3.0,
    "post_tp1_trailing_mult": 1.55,
    "post_tp1_trailing_pct": 16.0,
    "adaptive_post_tp1_trailing": False,
    "soft_bep_mode": "legacy_minus3",
    "cto_early_exemption": False,
    "cex_transfer_in_exemption": False,
    "early_discovery_enabled": False,
    "early_mc_min": 80000,
    "early_min_liquidity": 15000,
    "adaptive_vol_by_phase": False,
    "scoring_v2_clean": False,
    "watchlist_grace_mins": 15.0,
    "max_active_watchlist": 60,
    "fee_aware_sizing": False,
    "lp_exposure_cap_pct": 0.0,
    "auto_paper_trade": True,
    "skip_falling_knife_paper": True,
    "sniper_wait_trigger": True,
    "slippage_pct": 1.5,
    "dynamic_slippage": True,
    "gas_fee_usd": 0.35,
    "trailing_stop_pct": 18.0,
    "lp_drain_exit_pct": 40.0,
    "time_stop_hours": 12.0,
    "min_alert_score": 76,
    "watchlist_expire_mins": 45.0,
    "entry_expire_hours": 4.0,
    "solana_rpc_url": "",
    "ct_alpha_watchlist": "",
    "sound_enabled": True,
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "discord_webhook_url": "",
}


SECRET_KEYS = ("telegram_bot_token", "discord_webhook_url", "solana_rpc_url")
SECRET_ENV_MAP: dict[str, str] = {
    "telegram_bot_token": "DNSBP_TELEGRAM_BOT_TOKEN",
    "discord_webhook_url": "DNSBP_DISCORD_WEBHOOK_URL",
    "solana_rpc_url": "DNSBP_SOLANA_RPC_URL",
}
OPTIONAL_ENV_OVERRIDES: dict[str, str] = {
    "telegram_chat_id": "DNSBP_TELEGRAM_CHAT_ID",
}
MASK_SENTINEL = "__DNSBP_KEEP_SECRET__"


def secret_migration_mode() -> bool:
    """Explicit F-22 migration mode: only allow reading legacy plaintext DB secrets during copy step."""
    return os.environ.get("DNSBP_SECRET_MIGRATION_MODE", "").strip() == "1"


def db_secrets_locked() -> bool:
    """Fail-closed DB secret lock: reject writing plaintext secrets to SQLite settings."""
    return os.environ.get("DNSBP_LOCK_DB_SECRETS", "1").strip() != "0"


def _resolve_secret_from_env(key: str) -> str:
    env_name = SECRET_ENV_MAP.get(key)
    if not env_name:
        return ""
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return ""
    return normalize_helius_url(raw) if key == "solana_rpc_url" else raw


def mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "••••••••"
    return "••••••••" + s[-4:]


def compute_effective_slippage(
    base_slip_pct: float,
    trade_usd: float,
    liq_usd: Optional[float],
    *,
    dynamic: bool = True,
    is_panic: bool = False,
    is_lp_drain: bool = False,
) -> float:
    """Compute realistic DEX slippage fraction (0.0..0.25) incorporating AMM price impact, thin-LP spread & panic exit."""
    raw_base = float(base_slip_pct or 0.0)
    base = max(0.0, raw_base) if math.isfinite(raw_base) else 1.5
    if not dynamic:
        return min(0.25, base / 100.0)
    extra = 0.0
    raw_sz = float(trade_usd or 0.0)
    sz = max(0.0, raw_sz) if math.isfinite(raw_sz) else 0.0
    liq_val: Optional[float] = None
    if liq_usd is not None:
        try:
            lv = float(liq_usd)
            if math.isfinite(lv):
                liq_val = lv
        except Exception:
            liq_val = None
    if liq_val is not None:
        if liq_val <= 0.0:
            # Confirmed drained / $0 LP rug pool -> worst-case AMM impact + thin-LP spread
            extra += 9.5
        else:
            # Constant-product AMM price impact ~ 2 * size / total_lp_usd
            extra += min(8.0, (2.0 * sz / max(1000.0, liq_val)) * 100.0)
            if liq_val < 50_000.0:
                extra += ((50_000.0 - liq_val) / 50_000.0) * 1.5
    elif is_panic or is_lp_drain:
        extra += 2.0
    if is_lp_drain:
        extra += 2.5
    elif is_panic:
        extra += 1.0
    return min(0.25, (base + extra) / 100.0)


def _safe_json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _safe_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return list(raw)
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, list) else []
    except Exception:
        return []


def _append_trade_event(
    events_log: list[dict[str, Any]],
    ts: int,
    ev_type: str,
    price: float,
    mult: float,
    text: str,
    *,
    slip_pct: Optional[float] = None,
    slip_usd: Optional[float] = None,
) -> None:
    item: dict[str, Any] = {
        "ts": int(ts),
        "type": str(ev_type),
        "price": float(price or 0.0),
        "mult": round(float(mult or 1.0), 3),
        "text": str(text),
    }
    if slip_pct is not None:
        item["slip_pct"] = round(float(slip_pct) * 100.0, 2)
    if slip_usd is not None:
        item["slip_usd"] = round(float(slip_usd), 4)
    events_log.append(item)
    if len(events_log) > 24:
        del events_log[:-24]


def _seed_legacy_events(d: dict[str, Any], *, include_exit: bool = False) -> list[dict[str, Any]]:
    """Build deterministic milestone timeline for migrated pre-V4.3 rows with empty events_json."""
    ev: list[dict[str, Any]] = [{
        "ts": int(d.get("entry_ts") or 0),
        "type": "ENTRY",
        "price": float(d.get("entry_price") or 0.0),
        "mult": 1.0,
        "text": f"Buka posisi ${float(d.get('initial_usd') or 0.0):.2f} @ MC ${float(d.get('entry_mc') or 0.0):,.0f}",
    }]
    ep = float(d.get("entry_price") or 0.0)
    ref_ts = int(d.get("last_update_ts") or d.get("entry_ts") or 0)
    if int(d.get("soft_bep_hit") or 0):
        ev.append({
            "ts": ref_ts,
            "type": "SOFT_BEP",
            "price": float(d.get("sl_price") or 0.0),
            "mult": round(float(d.get("peak_mult") or 1.0), 2),
            "text": "Soft BEP aktif (SL naik ke -3%)",
        })
    if int(d.get("tp1_hit") or 0):
        tp1p = float(d.get("tp1_price") or 0.0)
        ev.append({
            "ts": ref_ts,
            "type": "TP1",
            "price": tp1p,
            "mult": round(tp1p / ep, 2) if ep > 0 else 1.4,
            "text": "TP1 tercapai (kunci profit 50%)",
        })
    if int(d.get("tp2_hit") or 0):
        tp2p = float(d.get("tp2_price") or 0.0)
        ev.append({
            "ts": ref_ts,
            "type": "TP2",
            "price": tp2p,
            "mult": round(tp2p / ep, 2) if ep > 0 else 2.0,
            "text": "TP2 tercapai (kunci 25% + Trailing)",
        })
    if include_exit and d.get("status") != "OPEN" and d.get("close_ts"):
        cp = float(d.get("current_price") or 0.0)
        ev.append({
            "ts": int(d.get("close_ts") or 0),
            "type": "MANUAL" if d.get("status") == "CLOSED_MANUAL" else "EXIT",
            "price": cp,
            "mult": round(cp / ep, 2) if ep > 0 else 1.0,
            "text": str(d.get("close_reason") or d.get("status") or "Ditutup"),
        })
    return ev


def _hydrate_paper_row(row: Any, *, hydrate_events: bool = True) -> dict[str, Any]:
    d = dict(row)
    if hydrate_events:
        raw = d.get("events_json")
        parsed: list[dict[str, Any]] = []
        if isinstance(raw, str) and raw.strip():
            try:
                obj = json.loads(raw)
                if isinstance(obj, list):
                    parsed = [x for x in obj if isinstance(x, dict)]
            except Exception:
                parsed = []
        if not parsed:
            parsed = _seed_legacy_events(d, include_exit=True)
        d["events_log"] = parsed
        d.pop("events_json", None)
    return d


def _source_bucket(raw: str) -> str:
    s = (raw or "").strip().lower()
    if s.startswith("kol_buy") or s.startswith("kol:"):
        return "KOL Track"
    if s.startswith("smartmoney") or s.startswith("smart-money"):
        return "Smart Money"
    if "velocity_spike" in s:
        return "Velocity Spike"
    if "reversal_15m" in s:
        return "Reversal 15m"
    if s.startswith("watchlist"):
        return "Watchlist Bangun"
    if s.startswith("manual") or s.startswith("re_audit"):
        return "Manual Audit"
    if "hot_search" in s:
        return "Hot Search"
    if "dexs" in s or "boost" in s:
        return "DexScreener Mid-Cap"
    if "trending" in s or "midcap" in s:
        return "Mid-Cap Trending"
    if "smartmoney" in s or "smart-money" in s:
        return "Smart Money"
    if "kol" in s:
        return "KOL Track"
    if "ct" in s:
        return "CT Alpha"
    if "watchlist" in s:
        return "Watchlist Bangun"
    if "manual" in s or "re_audit" in s:
        return "Manual Audit"
    return "Lainnya"


def is_kill_switch_or_lp_reason(reason: Any) -> bool:
    """Return True if an audit expired_reason / close_reason indicates kill-switch rejection or LP-drain."""
    r = str(reason or "").strip().lower()
    return (
        r.startswith("dicoret")
        or r.startswith("batal bidik: lp")
        or ("emergency exit: lp bocor" in r)
    )


def paper_entry_block_reason(audit: dict[str, Any]) -> str:
    """Single Source of Truth blocking incomplete, preview, kill-switched, or LP-drained audits from Paper entry."""
    raw_det = audit.get("detail")
    det: dict[str, Any] = raw_det if isinstance(raw_det, dict) else {}
    ht_u = str(audit.get("hold_tag") or det.get("hold_tag") or "").strip().upper()
    is_killed_exp = audit.get("verdict") == "EXPIRED" and (
        bool(det.get("killed_or_lp_drained")) or is_kill_switch_or_lp_reason(audit.get("expired_reason"))
    )
    if (
        audit.get("verdict") == "REJECTED"
        or is_killed_exp
        or bool(det.get("red_flags"))
        or bool(det.get("reaudit_warning"))
        or audit.get("source_tag") == "free_fallback"
        or bool(det.get("deferred_security"))
        or bool(det.get("fail_closed"))
        or ht_u in ("DATA KURANG", "WAJIB RE-AUDIT", "PREVIEW GRATIS")
    ):
        return "Tidak bisa buka Paper Trade pada token Dicoret, LP-Drain, Audit Lite, Data Kurang, atau Preview Gratis (klik Re-Audit dulu)."
    return ""


class RadarDB:
    def __init__(
        self,
        db_path: str,
        clock_fn: Optional[Callable[[], float]] = None,
        mono_fn: Optional[Callable[[], float]] = None,
    ):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._tls = threading.local()
        self._clock_fn: Callable[[], float] = clock_fn or time.time
        self._mono_fn: Callable[[], float] = mono_fn or time.monotonic
        self._sl_strikes: dict[int, tuple[int, float]] = {}
        self._post_tp1_strikes: dict[int, tuple[int, float]] = {}
        self._warned_db_secrets: set[str] = set()
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._init_schema()

    def _now_ts(self) -> int:
        return int(self._clock_fn())

    def now_ts(self) -> int:
        """Public timestamp seam respecting injected clock_fn."""
        return self._now_ts()

    def _now_mono(self) -> float:
        return float(self._mono_fn())

    @property
    def last_paper_error(self) -> str:
        return str(getattr(self._tls, "paper_err", "") or "")

    @last_paper_error.setter
    def last_paper_error(self, val: str) -> None:
        self._tls.paper_err = str(val or "")

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        c = sqlite3.connect(self.db_path, timeout=15)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA busy_timeout = 15000")
        c.execute("PRAGMA synchronous = NORMAL")
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()

    def _init_schema(self) -> None:
        with self._lock, self._conn() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audits (
                    address TEXT PRIMARY KEY,
                    symbol TEXT,
                    name TEXT,
                    logo TEXT DEFAULT '',
                    supply REAL DEFAULT 0,
                    verdict TEXT,            -- SCOUT_PASS | WATCHLIST | ENTERED | EXPIRED
                    entry_stage TEXT DEFAULT 'NONE', -- NONE | ARMED | ENTRY_TRIGGERED
                    mode TEXT DEFAULT 'midcap_swing',
                    score INTEGER,
                    safety_score INTEGER DEFAULT 0,
                    fuel_score INTEGER DEFAULT 0,
                    price REAL,
                    mc REAL,
                    liquidity REAL,
                    mc_lp_ratio REAL,
                    holders INTEGER,
                    bundler_pct REAL,
                    top10_pct REAL,
                    bot_pct REAL,
                    dev_hold_pct REAL,
                    vol_5m REAL,
                    vol_1h REAL,
                    visiting_count INTEGER,
                    smart_wallets INTEGER,
                    kol_wallets INTEGER,
                    transfer_in_cnt INTEGER,
                    transfer_in_pct REAL,
                    source_tag TEXT,
                    timing_status TEXT DEFAULT 'VOL_SEPI',
                    archived INTEGER NOT NULL DEFAULT 0,
                    signal_price REAL DEFAULT 0,
                    signal_mc REAL DEFAULT 0,
                    peak_price REAL DEFAULT 0,
                    peak_mult REAL DEFAULT 1.0,
                    expired_reason TEXT DEFAULT '',
                    armed_ts INTEGER DEFAULT 0,
                    triggered_ts INTEGER DEFAULT 0,
                    reasons_json TEXT,
                    detail_json TEXT,
                    first_seen_ts INTEGER,
                    updated_ts INTEGER,
                    quote_ts INTEGER DEFAULT 0,
                    discovery_mc REAL DEFAULT 0,
                    discovery_price REAL DEFAULT 0,
                    discovery_ts INTEGER DEFAULT 0,
                    pre_pump_peak_mult REAL DEFAULT 1.0,
                    discovery_tier TEXT DEFAULT '',
                    scoring_version TEXT DEFAULT 'v1'
                );

                CREATE TABLE IF NOT EXISTS paper_trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    address TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    name TEXT,
                    status TEXT NOT NULL,
                    entry_ts INTEGER NOT NULL,
                    entry_price REAL NOT NULL,
                    entry_mc REAL NOT NULL,
                    current_price REAL NOT NULL,
                    current_mc REAL NOT NULL,
                    peak_price REAL NOT NULL,
                    peak_mult REAL NOT NULL,
                    initial_usd REAL NOT NULL,
                    remaining_frac REAL NOT NULL,
                    realized_usd REAL NOT NULL,
                    sl_price REAL NOT NULL,
                    tp1_price REAL NOT NULL,
                    tp2_price REAL NOT NULL,
                    tp3_price REAL NOT NULL,
                    tp1_hit INTEGER NOT NULL DEFAULT 0,
                    tp2_hit INTEGER NOT NULL DEFAULT 0,
                    tp3_hit INTEGER NOT NULL DEFAULT 0,
                    close_ts INTEGER,
                    close_reason TEXT,
                    last_update_ts INTEGER NOT NULL,
                    source_tag TEXT DEFAULT '',
                    entry_score INTEGER DEFAULT 0,
                    mode TEXT DEFAULT 'midcap_swing',
                    entry_liq REAL DEFAULT 0,
                    fee_usd REAL DEFAULT 0,
                    trailing_stop_price REAL DEFAULT 0,
                    entry_stage TEXT DEFAULT 'ENTRY_TRIGGERED',
                    soft_bep_hit INTEGER NOT NULL DEFAULT 0,
                    events_json TEXT DEFAULT '[]'
                );

                CREATE INDEX IF NOT EXISTS idx_paper_status ON paper_trades(status, entry_ts DESC);
                CREATE INDEX IF NOT EXISTS idx_paper_addr_status ON paper_trades(address, status, close_ts DESC);
                """
            )

            # Safe migrations if opening an older DB
            audit_cols = {r["name"] for r in conn.execute("PRAGMA table_info(audits)").fetchall()}
            for col_name, col_def in [
                ("logo", "TEXT DEFAULT ''"),
                ("supply", "REAL DEFAULT 0"),
                ("timing_status", "TEXT DEFAULT 'VOL_SEPI'"),
                ("archived", "INTEGER NOT NULL DEFAULT 0"),
                ("signal_price", "REAL DEFAULT 0"),
                ("signal_mc", "REAL DEFAULT 0"),
                ("entry_stage", "TEXT DEFAULT 'NONE'"),
                ("mode", "TEXT DEFAULT 'midcap_swing'"),
                ("armed_ts", "INTEGER DEFAULT 0"),
                ("triggered_ts", "INTEGER DEFAULT 0"),
                ("safety_score", "INTEGER DEFAULT 0"),
                ("fuel_score", "INTEGER DEFAULT 0"),
                ("peak_price", "REAL DEFAULT 0"),
                ("peak_mult", "REAL DEFAULT 1.0"),
                ("expired_reason", "TEXT DEFAULT ''"),
                ("quote_ts", "INTEGER DEFAULT 0"),
                ("discovery_mc", "REAL DEFAULT 0"),
                ("discovery_price", "REAL DEFAULT 0"),
                ("discovery_ts", "INTEGER DEFAULT 0"),
                ("pre_pump_peak_mult", "REAL DEFAULT 1.0"),
                ("discovery_tier", "TEXT DEFAULT ''"),
                ("scoring_version", "TEXT DEFAULT 'v1'"),
            ]:
                if col_name not in audit_cols:
                    conn.execute(f"ALTER TABLE audits ADD COLUMN {col_name} {col_def}")
            if "quote_ts" not in audit_cols:
                conn.execute("UPDATE audits SET quote_ts = COALESCE(updated_ts, first_seen_ts, 0) WHERE quote_ts = 0")
            if "discovery_price" not in audit_cols:
                conn.execute(
                    """
                    UPDATE audits SET
                        discovery_mc = COALESCE(NULLIF(mc, 0), signal_mc, 0),
                        discovery_price = COALESCE(NULLIF(price, 0), signal_price, 0),
                        discovery_ts = COALESCE(NULLIF(first_seen_ts, 0), updated_ts, 0),
                        pre_pump_peak_mult = CASE
                            WHEN COALESCE(NULLIF(price, 0), signal_price, 0) > 0 AND COALESCE(peak_price, 0) > 0
                            THEN MAX(1.0, ROUND(peak_price / COALESCE(NULLIF(price, 0), signal_price), 2))
                            ELSE MAX(1.0, COALESCE(peak_mult, 1.0))
                        END,
                        discovery_tier = CASE
                            WHEN verdict = 'SCOUT_PASS' OR verdict = 'ENTERED' THEN 'scout_pass'
                            WHEN verdict = 'EARLY_DISCOVERY' THEN 'early_discovery'
                            ELSE 'confirmed_watchlist'
                        END
                    WHERE COALESCE(discovery_price, 0) = 0
                    """
                )

            paper_cols = {r["name"] for r in conn.execute("PRAGMA table_info(paper_trades)").fetchall()}
            for col_name, col_def in [
                ("source_tag", "TEXT DEFAULT ''"),
                ("entry_score", "INTEGER DEFAULT 0"),
                ("mode", "TEXT DEFAULT 'midcap_swing'"),
                ("entry_liq", "REAL DEFAULT 0"),
                ("fee_usd", "REAL DEFAULT 0"),
                ("trailing_stop_price", "REAL DEFAULT 0"),
                ("entry_stage", "TEXT DEFAULT 'ENTRY_TRIGGERED'"),
                ("soft_bep_hit", "INTEGER NOT NULL DEFAULT 0"),
                ("events_json", "TEXT DEFAULT '[]'"),
                ("last_valid_price", "REAL DEFAULT 0.0"),
                ("last_valid_price_ts", "INTEGER DEFAULT 0"),
                ("price_staleness_sec", "INTEGER DEFAULT 0"),
                ("is_estimated_exit", "INTEGER NOT NULL DEFAULT 0"),
                ("exit_price_source", "TEXT DEFAULT 'LIVE'"),
                ("exit_fallback_reason", "TEXT DEFAULT ''"),
                ("utc_day_start_pnl", "REAL DEFAULT 0.0"),
                ("utc_day_anchor_date", "TEXT DEFAULT ''"),
                ("peak_ts", "INTEGER DEFAULT 0"),
                ("entry_audit_json", "TEXT DEFAULT '{}'"),
                ("sl_strike_ts", "INTEGER DEFAULT 0"),
                ("trailing_strike_ts", "INTEGER DEFAULT 0"),
                ("lp_drain_strike_ts", "INTEGER DEFAULT 0"),
            ]:
                if col_name not in paper_cols:
                    conn.execute(f"ALTER TABLE paper_trades ADD COLUMN {col_name} {col_def}")

            conn.execute("CREATE INDEX IF NOT EXISTS idx_audits_verdict ON audits(verdict, archived, updated_ts DESC)")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_paper_one_open_per_addr ON paper_trades(address) WHERE status = 'OPEN'"
            )

            # V4.0 Pure Mid-Cap + Zero-Junk DB Policy: purge ALL legacy trenches_10x and REJECTED rows!
            conn.execute("DELETE FROM audits WHERE verdict = 'REJECTED' OR mode = 'trenches_10x'")
            conn.execute("DELETE FROM paper_trades WHERE mode = 'trenches_10x'")
            conn.execute("DELETE FROM settings WHERE key IN ('trading_mode', 'pumpportal_enabled', 'rejected_ttl_hours')")

            # Sync any existing OPEN paper trades so their audit is ENTERED (never duplicated in Entry Siap/Watchlist/Riwayat)
            conn.execute(
                """
                UPDATE audits SET verdict = 'ENTERED', entry_stage = 'NONE', archived = 0
                WHERE address IN (SELECT address FROM paper_trades WHERE status = 'OPEN')
                  AND verdict != 'ENTERED'
                """
            )
            # Repair inverse orphan: ENTERED audit with no OPEN paper trade -> EXPIRED so it never stays invisible forever
            conn.execute(
                """
                UPDATE audits SET verdict = 'EXPIRED', entry_stage = 'NONE', archived = 0,
                    expired_reason = CASE WHEN expired_reason = '' OR expired_reason = 'Sedang aktif di Paper Trade'
                                          THEN 'Sinkronisasi otomatis: posisi Paper Trade sudah tutup'
                                          ELSE expired_reason END
                WHERE verdict = 'ENTERED'
                  AND address NOT IN (SELECT address FROM paper_trades WHERE status = 'OPEN')
                """
            )

            for k, v in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    (k, json.dumps(v)),
                )

    def journal_mode(self) -> str:
        with self._lock, self._conn() as conn:
            return str(conn.execute("PRAGMA journal_mode").fetchone()[0])

    # ---- Settings ----

    def _read_db_secret_raw(self, conn: sqlite3.Connection, key: str) -> str:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if not row:
            return ""
        try:
            decoded = json.loads(row["value"])
        except Exception:
            decoded = row["value"]
        return str(decoded or "").strip()

    def find_plaintext_db_secrets(self) -> list[str]:
        """Return any SECRET_KEYS still storing non-empty plaintext inside SQLite settings."""
        found: list[str] = []
        with self._lock, self._conn() as conn:
            for k in SECRET_KEYS:
                if self._read_db_secret_raw(conn, k):
                    found.append(k)
        return found

    def read_migration_db_secrets(self) -> dict[str, str]:
        """Read legacy plaintext secrets from SQLite ONLY when DNSBP_SECRET_MIGRATION_MODE=1."""
        if not secret_migration_mode():
            raise RuntimeError("DNSBP_SECRET_MIGRATION_MODE=1 wajib diaktifkan untuk membaca secret legacy DB.")
        out: dict[str, str] = {}
        with self._lock, self._conn() as conn:
            for k in SECRET_KEYS:
                val = self._read_db_secret_raw(conn, k)
                if val:
                    out[k] = normalize_helius_url(val) if k == "solana_rpc_url" else val
        return out

    def scrub_db_secrets(self) -> int:
        """Overwrite all SECRET_KEYS in SQLite settings with JSON empty string '\"\"'."""
        scrubbed = 0
        with self._lock, self._conn() as conn:
            for k in SECRET_KEYS:
                had_val = bool(self._read_db_secret_raw(conn, k))
                conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, '""'))
                if had_val:
                    scrubbed += 1
        return scrubbed

    def get_settings(self) -> dict[str, Any]:
        with self._lock, self._conn() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        out = dict(DEFAULT_SETTINGS)
        mig_mode = secret_migration_mode()
        for r in rows:
            k = r["key"]
            if k not in DEFAULT_SETTINGS:
                continue
            try:
                val = json.loads(r["value"])
            except Exception:
                continue
            if k in SECRET_KEYS:
                if mig_mode:
                    sv = str(val or "").strip()
                    out[k] = normalize_helius_url(sv) if (k == "solana_rpc_url" and sv) else sv
                else:
                    if str(val or "").strip() and k not in self._warned_db_secrets:
                        self._warned_db_secrets.add(k)
                        logger.warning("[SEC-WARN] Secret '%s' masih tersimpan plaintext di SQLite dan diabaikan pada runtime normal.", k)
                    out[k] = ""
            else:
                out[k] = val
        for k in SECRET_KEYS:
            env_val = _resolve_secret_from_env(k)
            if env_val:
                out[k] = env_val
        for k, env_name in OPTIONAL_ENV_OVERRIDES.items():
            ov = os.environ.get(env_name, "").strip()
            if ov:
                out[k] = ov
        return out

    def get_public_settings(self) -> dict[str, Any]:
        """Return settings safe for GET /api/state (masks secret tokens/URLs while keeping source flags)."""
        s = self.get_settings()
        mig_mode = secret_migration_mode()
        for k in SECRET_KEYS:
            raw = str(s.get(k) or "").strip()
            env_val = _resolve_secret_from_env(k)
            s[f"{k}_set"] = bool(raw)
            s[k] = MASK_SENTINEL if raw else ""
            s[f"{k}_hint"] = mask_secret(raw)
            s[f"{k}_source"] = "env" if env_val else ("migration_db" if (mig_mode and raw) else "unset")
        return s

    def update_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        """Type-, bounds-, and secret-lock-validated settings update."""
        num_bounds: dict[str, tuple[float, float]] = {
            "mc_min": (50_000.0, 50_000_000.0),
            "mc_max": (100_000.0, 500_000_000.0),
            "min_liquidity": (5_000.0, 50_000_000.0),
            "early_mc_min": (20_000.0, 500_000.0),
            "early_min_liquidity": (5_000.0, 100_000.0),
            "max_bundler_pct": (1.0, 99.0),
            "max_top10_pct": (5.0, 99.0),
            "max_bot_pct": (5.0, 99.0),
            "max_dev_hold_pct": (0.1, 50.0),
            "min_vol_1h": (0.0, 50_000_000.0),
            "adaptive_min_vol_1h": (0.0, 50_000_000.0),
            "min_vol_5m": (0.0, 10_000_000.0),
            "min_watchlist_vol_1h": (0.0, 1_000_000.0),
            "velocity_spike_mult": (1.5, 12.0),
            "scout_size_usd": (1.0, 100_000.0),
            "paper_starting_budget": (1.0, 10_000_000.0),
            "max_open_paper": (1.0, 25.0),
            "sl_pct": (5.0, 90.0),
            "min_sl_pct": (5.0, 50.0),
            "max_sl_pct": (8.0, 60.0),
            "max_dist_support_pct": (0.0, 200.0),
            "min_room_resistance_pct": (0.0, 50.0),
            "soft_bep_trigger_pct": (0.0, 80.0),
            "revenge_cooldown_hours": (0.0, 72.0),
            "cb_max_drawdown_pct": (0.0, 99.0),
            "cb_daily_loss_usd": (0.0, 1_000_000.0),
            "cb_max_loss_streak": (0.0, 100.0),
            "cb_streak_pause_hours": (0.0, 168.0),
            "tp1_mult": (1.05, 50.0),
            "tp2_mult": (1.2, 100.0),
            "tp3_mult": (1.5, 500.0),
            "post_tp1_bep_pct": (-10.0, 25.0),
            "post_tp1_trailing_mult": (0.0, 10.0),
            "post_tp1_trailing_pct": (5.0, 50.0),
            "slippage_pct": (0.0, 25.0),
            "gas_fee_usd": (0.0, 50.0),
            "trailing_stop_pct": (5.0, 80.0),
            "lp_drain_exit_pct": (10.0, 95.0),
            "time_stop_hours": (0.5, 168.0),
            "min_alert_score": (40.0, 99.0),
            "watchlist_expire_mins": (10.0, 720.0),
            "entry_expire_hours": (0.5, 48.0),
            "lp_exposure_cap_pct": (0.0, 5.0),
            "watchlist_grace_mins": (0.0, 120.0),
            "max_active_watchlist": (10.0, 200.0),
            "ca_max_loss_entries": (0.0, 10.0),
        }
        clean: dict[str, Any] = {}
        for k, v in (updates or {}).items():
            if k not in DEFAULT_SETTINGS or v is None:
                continue
            default_v = DEFAULT_SETTINGS[k]
            if isinstance(default_v, bool):
                if isinstance(v, str):
                    lv = v.strip().lower()
                    if lv in ("false", "0", "no", "off", ""):
                        clean[k] = False
                    elif lv in ("true", "1", "yes", "on"):
                        clean[k] = True
                    else:
                        continue
                else:
                    clean[k] = bool(v)
            elif isinstance(default_v, (int, float)):
                if isinstance(v, bool):
                    continue
                try:
                    fv = float(v)
                except Exception:
                    continue
                if not math.isfinite(fv):
                    continue
                if k == "paper_starting_budget" and fv <= 0.0:
                    raise ValueError("Modal simulasi awal wajib > $0.")
                if k == "scout_size_usd" and fv <= 0.0:
                    raise ValueError("Ukuran posisi awal wajib > $0.")
                lo, hi = num_bounds.get(k, (-1e12, 1e12))
                fv = max(lo, min(hi, fv))
                clean[k] = int(round(fv)) if isinstance(default_v, int) else round(fv, 4)
            elif isinstance(default_v, str):
                sv = str(v).strip()
                if k in SECRET_KEYS:
                    if sv == MASK_SENTINEL or sv.startswith("••••••••"):
                        continue  # Preserve existing env/configured secret when masked placeholder submitted!
                    if sv == "":
                        clean[k] = ""
                        continue
                    if db_secrets_locked():
                        raise ValueError(
                            f"Penulisan secret '{k}' ke SQLite dikunci (F-22 env-only): perbarui {SECRET_ENV_MAP[k]} di /etc/dnsbp-terminal.env."
                        )
                if k == "solana_rpc_url":
                    sv = normalize_helius_url(sv)
                if k == "soft_bep_mode":
                    sv = sv.lower()
                    if sv not in ("legacy_minus3", "net_plus3"):
                        raise ValueError("soft_bep_mode harus 'legacy_minus3' atau 'net_plus3'.")
                clean[k] = sv[:2000]

        # Atomic read-validate-write under self._lock (eliminates concurrent POST /api/settings TOCTOU!)
        with self._lock, self._conn() as conn:
            cur = dict(DEFAULT_SETTINGS)
            for row in conn.execute("SELECT key, value FROM settings").fetchall():
                if row["key"] in cur:
                    try:
                        cur[row["key"]] = json.loads(row["value"])
                    except Exception:
                        pass

            eff_min = clean.get("mc_min", cur.get("mc_min", 250000))
            eff_max = clean.get("mc_max", cur.get("mc_max", 15000000))
            if ("mc_min" in clean or "mc_max" in clean) and eff_min >= eff_max:
                raise ValueError(f"mc_min ({eff_min:,.0f}) wajib lebih kecil dari mc_max ({eff_max:,.0f}).")

            # Enforce strictly ascending TP ladder: tp1_mult < tp2_mult < tp3_mult
            t1 = float(clean.get("tp1_mult", cur.get("tp1_mult", 1.4)))
            t2 = float(clean.get("tp2_mult", cur.get("tp2_mult", 2.0)))
            t3 = float(clean.get("tp3_mult", cur.get("tp3_mult", 3.0)))
            if t1 >= t2:
                t2 = round(t1 + 0.4, 4)
                clean["tp2_mult"] = t2
            if t2 >= t3:
                t3 = round(t2 + 0.6, 4)
                clean["tp3_mult"] = t3

            # Enforce min_sl_pct <= max_sl_pct
            s_min = float(clean.get("min_sl_pct", cur.get("min_sl_pct", 15.0)))
            s_max = float(clean.get("max_sl_pct", cur.get("max_sl_pct", 24.0)))
            if s_min > s_max:
                clean["min_sl_pct"] = round(s_max, 4)
                clean["max_sl_pct"] = round(s_min, 4)

            # Enforce cross-field post-TP1 BEP & Trailing bounds (matching frontend adaptive-TP rules!)
            tp1_gain_pct = round((t1 - 1.0) * 100.0, 4)
            bep_p = float(clean.get("post_tp1_bep_pct", cur.get("post_tp1_bep_pct", 3.0)))
            if bep_p >= tp1_gain_pct:
                clean["post_tp1_bep_pct"] = round(max(-10.0, tp1_gain_pct - 1.0), 4)
            eff_adap_tp = bool(clean.get("adaptive_tp_by_mc", cur.get("adaptive_tp_by_mc", True)))
            min_trl = 1.05 if eff_adap_tp else t1
            pt1_trl = float(clean.get("post_tp1_trailing_mult", cur.get("post_tp1_trailing_mult", 1.55)))
            max_trl = float(num_bounds["post_tp1_trailing_mult"][1])
            if pt1_trl > 0.0:
                if pt1_trl <= min_trl or pt1_trl >= t2 or pt1_trl > max_trl:
                    mid_trl = min(max_trl, round(min_trl + (t2 - min_trl) * 0.4, 4))
                    clean["post_tp1_trailing_mult"] = mid_trl if (min_trl < mid_trl < t2 and mid_trl <= max_trl) else 0.0

            for k, v in clean.items():
                conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                    (k, json.dumps(v)),
                )
            cur.update(clean)
        return self.get_settings()

    # ---- Audits (Pure Mid-Cap, Zero-Junk DB, Anti-Duplicate Entry Siap <-> Paper <-> Riwayat) ----

    def get_audit(self, address: str) -> Optional[dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT * FROM audits WHERE address = ?", (address,)).fetchone()
        return self._row_to_audit(row) if row else None

    def get_audits_by_addresses(self, addresses: list[str]) -> dict[str, dict[str, Any]]:
        uniq = list(dict.fromkeys(a for a in addresses if a))
        if not uniq:
            return {}
        out: dict[str, dict[str, Any]] = {}
        with self._lock, self._conn() as conn:
            for i in range(0, len(uniq), 200):
                chunk = uniq[i:i + 200]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT * FROM audits WHERE address IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
                for r in rows:
                    a = self._row_to_audit(r)
                    out[a["address"]] = a
        return out

    def is_active_scout_pass(self, address: str) -> bool:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM audits WHERE address = ? AND verdict = 'SCOUT_PASS' AND archived = 0 LIMIT 1",
                (address,),
            ).fetchone()
        return row is not None

    def upsert_audit(
        self,
        audit: dict[str, Any],
        preserve_signal_on_reaudit: bool = False,
        preserve_updated_ts: bool = False,
        only_if_open_paper: bool = False,
    ) -> bool:
        now = self._now_ts()
        addr = audit["address"]
        with self._lock, self._conn() as conn:
            prev = conn.execute(
                """
                SELECT verdict, entry_stage, first_seen_ts, updated_ts, archived, signal_price, signal_mc,
                       peak_price, peak_mult, armed_ts, triggered_ts, expired_reason,
                       discovery_mc, discovery_price, discovery_ts, pre_pump_peak_mult
                FROM audits WHERE address = ?
                """,
                (addr,),
            ).fetchone()
            has_open_paper = conn.execute(
                "SELECT id FROM paper_trades WHERE address = ? AND status = 'OPEN'", (addr,)
            ).fetchone() is not None
            if only_if_open_paper and not has_open_paper:
                return False
            first_seen = prev["first_seen_ts"] if prev else now

            verdict = audit["verdict"]
            raw_stage = audit.get("entry_stage")
            entry_stage = (
                "ENTRY_TRIGGERED"
                if (verdict == "SCOUT_PASS" and (not raw_stage or raw_stage == "NONE"))
                else (raw_stage or "NONE")
            )
            expired_reason = ""

            # CRITICAL ANTI-DUPLICATE GUARD: If token already has an OPEN Paper Trade,
            # NEVER let a re-scan (or REJECTED write) replace ENTERED in SQLite!
            if has_open_paper:
                verdict = "ENTERED"
                entry_stage = "NONE"
                audit["verdict"] = "ENTERED"
                audit["entry_stage"] = "NONE"
                expired_reason = "Sedang aktif di Paper Trade"
            elif verdict == "REJECTED":
                return False
            elif verdict != "SCOUT_PASS":
                entry_stage = "NONE"
                audit["entry_stage"] = "NONE"
            elif prev and prev["verdict"] == "SCOUT_PASS" and verdict == "SCOUT_PASS":
                if (prev["entry_stage"] or "") == "ENTRY_TRIGGERED" and int(prev["archived"] or 0) == 0:
                    raw_det = audit.get("detail")
                    det_new = raw_det if isinstance(raw_det, dict) else {}
                    t_new = str(audit.get("timing_status") or "")
                    has_fresh_block = (
                        t_new in ("PISAU_JATUH", "TUNGGU_PULLBACK")
                        or bool(det_new.get("near_resistance_guard"))
                        or bool(det_new.get("overextended_guard"))
                    )
                    if not has_fresh_block:
                        entry_stage = "ENTRY_TRIGGERED"
                        audit["entry_stage"] = "ENTRY_TRIGGERED"
                        if isinstance(raw_det, dict):
                            raw_det["overextended_guard"] = False

            # Respect user manual archive (×) during background scans — NEVER fire alerts/auto-paper on archived tokens!
            was_archived = bool(prev and int(prev["archived"] or 0) == 1)
            archived = 0 if (audit.get("source_tag") in ("manual_audit", "re_audit") or verdict == "ENTERED") else (int(prev["archived"] or 0) if prev else 0)
            unarchived_now = was_archived and (archived == 0)

            upgraded_to_triggered = (
                verdict == "SCOUT_PASS"
                and entry_stage == "ENTRY_TRIGGERED"
                and prev is not None
                and prev["verdict"] == "SCOUT_PASS"
                and (prev["entry_stage"] or "") != "ENTRY_TRIGGERED"
                and not unarchived_now
            )
            if (
                prev
                and prev["verdict"] in ("SCOUT_PASS", "ENTERED")
                and (prev["signal_price"] or 0) > 0
                and verdict in ("SCOUT_PASS", "ENTERED")
                and not upgraded_to_triggered
                and not unarchived_now
            ):
                sig_price = float(prev["signal_price"])
                sig_mc = float(prev["signal_mc"] or audit.get("mc", 0))
            else:
                sig_price = float(audit.get("price", 0))
                sig_mc = float(audit.get("mc", 0))

            cur_p = float(audit.get("price", 0))
            prev_peak_p = float(prev["peak_price"] or 0) if prev else 0.0
            same_phase = bool(prev and prev["verdict"] == verdict and not upgraded_to_triggered and not unarchived_now)
            peak_p = max(prev_peak_p, cur_p) if same_phase else cur_p
            peak_m = (peak_p / sig_price) if (sig_price > 0 and peak_p > 0) else 1.0
            if same_phase:
                peak_m = max(peak_m, float(prev["peak_mult"] or 1.0))
            is_new_pass = (
                (not has_open_paper)
                and (archived == 0)
                and (
                    (verdict == "SCOUT_PASS" and (prev is None or prev["verdict"] != "SCOUT_PASS" or unarchived_now))
                    or upgraded_to_triggered
                )
            )
            armed_ts = int(prev["armed_ts"] or 0) if (prev and not unarchived_now) else 0
            triggered_ts = int(prev["triggered_ts"] or 0) if (prev and not unarchived_now) else 0
            if verdict != "SCOUT_PASS":
                armed_ts = 0
                triggered_ts = 0
            elif entry_stage == "ARMED" and (armed_ts == 0 or is_new_pass):
                armed_ts = now
            elif entry_stage == "ENTRY_TRIGGERED" and (triggered_ts == 0 or is_new_pass):
                triggered_ts = now
            # Prevent passive Watchlist / Early Discovery re-audits from resetting updated_ts
            eff_updated_ts = (
                int(prev["updated_ts"] or now)
                if (
                    preserve_updated_ts
                    and prev is not None
                    and prev["verdict"] in ("WATCHLIST", "EARLY_DISCOVERY")
                    and prev["verdict"] == verdict
                    and archived == 0
                    and int(prev["updated_ts"] or 0) > 0
                )
                else now
            )
            prev_disc_mc = float(prev["discovery_mc"] or 0) if (prev and "discovery_mc" in prev.keys()) else 0.0
            prev_disc_p = float(prev["discovery_price"] or 0) if (prev and "discovery_price" in prev.keys()) else 0.0
            prev_disc_ts = int(prev["discovery_ts"] or 0) if (prev and "discovery_ts" in prev.keys()) else 0
            disc_mc = prev_disc_mc if prev_disc_mc > 0 else float(audit.get("mc", 0))
            disc_p = prev_disc_p if prev_disc_p > 0 else cur_p
            disc_ts = prev_disc_ts if prev_disc_ts > 0 else (first_seen or now)
            prev_pre_m = float(prev["pre_pump_peak_mult"] or 1.0) if (prev and "pre_pump_peak_mult" in prev.keys()) else 1.0
            cur_pre_m = round(max(prev_pre_m, (peak_p / disc_p) if (disc_p > 0 and peak_p > 0) else 1.0), 2)
            raw_det_v = audit.get("detail")
            det_obj: dict[str, Any] = raw_det_v if isinstance(raw_det_v, dict) else {}
            disc_tier = str(
                audit.get("discovery_tier")
                or det_obj.get("discovery_tier")
                or (
                    "scout_pass" if verdict in ("SCOUT_PASS", "ENTERED")
                    else ("early_discovery" if verdict == "EARLY_DISCOVERY" else "confirmed_watchlist")
                )
            )
            sc_ver = str(
                audit.get("scoring_version")
                or det_obj.get("scoring_version")
                or ("v2" if bool(det_obj.get("scoring_v2")) else "v1")
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO audits (
                    address, symbol, name, logo, supply, verdict, entry_stage, mode,
                    score, safety_score, fuel_score, price, mc, liquidity, mc_lp_ratio,
                    holders, bundler_pct, top10_pct, bot_pct, dev_hold_pct, vol_5m, vol_1h,
                    visiting_count, smart_wallets, kol_wallets, transfer_in_cnt, transfer_in_pct,
                    source_tag, timing_status, archived, signal_price, signal_mc,
                    peak_price, peak_mult, expired_reason, armed_ts, triggered_ts,
                    reasons_json, detail_json, first_seen_ts, updated_ts, quote_ts,
                    discovery_mc, discovery_price, discovery_ts, pre_pump_peak_mult,
                    discovery_tier, scoring_version
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    addr,
                    audit.get("symbol", "?"),
                    audit.get("name", ""),
                    audit.get("logo", ""),
                    float(audit.get("supply", 0)),
                    verdict,
                    entry_stage,
                    MODE_MIDCAP,
                    int(audit.get("score", 0)),
                    int(audit.get("safety_score", 0)),
                    int(audit.get("fuel_score", 0)),
                    cur_p,
                    float(audit.get("mc", 0)),
                    float(audit.get("liquidity", 0)),
                    float(audit.get("mc_lp_ratio", 0)),
                    int(audit.get("holders", 0)),
                    float(audit.get("bundler_pct", 0)),
                    float(audit.get("top10_pct", 0)),
                    float(audit.get("bot_pct", 0)),
                    float(audit.get("dev_hold_pct", 0)),
                    float(audit.get("vol_5m", 0)),
                    float(audit.get("vol_1h", 0)),
                    int(audit.get("visiting_count", 0)),
                    int(audit.get("smart_wallets", 0)),
                    int(audit.get("kol_wallets", 0)),
                    int(audit.get("transfer_in_cnt", 0)),
                    float(audit.get("transfer_in_pct", 0)),
                    audit.get("source_tag", ""),
                    audit.get("timing_status", "VOL_SEPI"),
                    archived,
                    sig_price,
                    sig_mc,
                    peak_p,
                    round(peak_m, 2),
                    expired_reason,
                    armed_ts,
                    triggered_ts,
                    json.dumps(audit.get("reasons", []), ensure_ascii=False),
                    json.dumps(audit.get("detail", {}), ensure_ascii=False),
                    first_seen,
                    eff_updated_ts,
                    now,
                    disc_mc,
                    disc_p,
                    disc_ts,
                    cur_pre_m,
                    disc_tier,
                    sc_ver,
                ),
            )
            audit["signal_price"] = sig_price
            audit["signal_mc"] = sig_mc
            audit["peak_price"] = peak_p
            audit["peak_mult"] = round(peak_m, 2)
            audit["discovery_mc"] = disc_mc
            audit["discovery_price"] = disc_p
            audit["discovery_ts"] = disc_ts
            audit["pre_pump_peak_mult"] = cur_pre_m
            audit["discovery_tier"] = disc_tier
            audit["scoring_version"] = sc_ver
            audit["entry_stage"] = entry_stage
            audit["armed_ts"] = armed_ts
            audit["triggered_ts"] = triggered_ts
            audit["updated_ts"] = eff_updated_ts
            audit["quote_ts"] = now
        return True if only_if_open_paper else is_new_pass

    def update_peak_mult(self, address: str, live_price: float) -> None:
        if live_price <= 0:
            return
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT signal_price, price, peak_price, peak_mult, discovery_price, pre_pump_peak_mult FROM audits WHERE address = ?",
                (address,),
            ).fetchone()
            if not row:
                return
            base_p = float(row["signal_price"] or row["price"] or 0)
            prev_peak = float(row["peak_price"] or 0)
            disc_p = float(row["discovery_price"] or base_p or 0)
            prev_pre_m = float(row["pre_pump_peak_mult"] or 1.0)
            new_pre_m = max(prev_pre_m, round(live_price / disc_p, 2)) if disc_p > 0 else prev_pre_m
            if live_price <= prev_peak:
                if new_pre_m > prev_pre_m:
                    conn.execute(
                        "UPDATE audits SET pre_pump_peak_mult = ? WHERE address = ?",
                        (new_pre_m, address),
                    )
                return
            new_mult = round(live_price / base_p, 2) if base_p > 0 else float(row["peak_mult"] or 1.0)
            conn.execute(
                "UPDATE audits SET peak_price = ?, peak_mult = ?, pre_pump_peak_mult = ? WHERE address = ?",
                (live_price, max(new_mult, float(row["peak_mult"] or 1.0)), new_pre_m, address),
            )

    def promote_armed_to_triggered(
        self,
        address: str,
        live_price: float,
        live_mc: float,
        trigger_note: str,
        settings: Optional[dict[str, Any]] = None,
        kline_15m: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        now = self._now_ts()
        cfg = settings if settings is not None else self.get_settings()
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT * FROM audits WHERE address = ?", (address,)).fetchone()
            if not row or row["verdict"] != "SCOUT_PASS" or row["entry_stage"] != "ARMED" or int(row["archived"] or 0) != 0:
                return None
            # Guard: do not promote into Entry Siap if already OPEN in Paper Trade
            if conn.execute("SELECT id FROM paper_trades WHERE address = ? AND status = 'OPEN'", (address,)).fetchone():
                conn.execute(
                    "UPDATE audits SET verdict='ENTERED', entry_stage='NONE', updated_ts=? WHERE address=?",
                    (now, address),
                )
                return None
            detail = _safe_json_obj(row["detail_json"])
            p = live_price if live_price > 0 else float(row["price"] or 0)
            m = live_mc if live_mc > 0 else float(row["mc"] or 0)
            if isinstance(kline_15m, dict) and int(kline_15m.get("candles") or 0) >= 8 and float(kline_15m.get("support_12h") or 0) > 0:
                detail["kline_15m"] = dict(kline_15m)
                if kline_15m.get("trend_12h"):
                    detail["trend_12h"] = str(kline_15m["trend_12h"])
            # Refresh kline_15m distance metrics & summary against exact live trigger price p (never store stale cached distances!)
            k15_cur = detail.get("kline_15m")
            if isinstance(k15_cur, dict) and float(k15_cur.get("support_12h") or 0) > 0 and p > 0:
                k15_c = dict(k15_cur)
                s12 = float(k15_c.get("support_12h") or 0.0)
                s6 = float(k15_c.get("recent_support_6h") or s12)
                r12 = float(k15_c.get("resistance_12h") or 0.0)
                d_s12 = ((p - s12) / s12 * 100.0) if s12 > 0 else 0.0
                d_s6 = ((p - s6) / s6 * 100.0) if s6 > 0 else d_s12
                d_r12 = ((r12 - p) / p * 100.0) if r12 > 0 else 0.0
                span_k = r12 - s12
                rpos = max(0.0, min(100.0, ((p - s12) / span_k * 100.0))) if span_k > 0 else 50.0
                k15_c["dist_support_pct"] = round(d_s12, 1)
                k15_c["dist_recent_support_pct"] = round(d_s6, 1)
                k15_c["dist_resistance_pct"] = round(d_r12, 1)
                k15_c["range_pos_pct"] = round(rpos, 1)
                k15_c["summary"] = (
                    f"Tren 12j: {k15_c.get('trend_12h', 'UNKNOWN')} ({float(k15_c.get('change_12h_pct') or 0):+.1f}%) | "
                    f"Support 12j: ${s12:.7f} ({d_s12:+.1f}%) | "
                    f"Resistance 12j: ${r12:.7f} ({d_r12:+.1f}%)"
                )
                detail["kline_15m"] = k15_c
            detail["timing_status"] = "SIAP_ENTRY"
            detail["timing_note"] = trigger_note
            detail["sniper_note"] = trigger_note
            detail["hold_tag"] = ""
            detail["overextended_guard"] = False
            detail["near_resistance_guard"] = False
            # Remove stale ARMED guard banners from yellow_flags now that pullback/rebound confirmed
            yfs = detail.get("yellow_flags")
            if isinstance(yfs, list):
                detail["yellow_flags"] = [
                    y for y in yfs
                    if not (
                        str(y).startswith("Harga terlalu jauh di atas Support")
                        or str(y).startswith("Mepet atap Resistance 12j")
                        or str(y).startswith("Tekanan jual 5m dominan")
                        or str(y).startswith("Candle 5m masih merah")
                    )
                ]
            fresh_plan = build_trade_plan(p, m, cfg, kline_15m=detail.get("kline_15m"))
            detail["plan"] = fresh_plan
            detail["sl_source"] = fresh_plan.get("sl_source", "FIXED")
            conn.execute(
                """
                UPDATE audits SET
                    entry_stage='ENTRY_TRIGGERED', timing_status='SIAP_ENTRY',
                    price=?, mc=?, signal_price=?, signal_mc=?, peak_price=?, peak_mult=1.0,
                    triggered_ts=?, detail_json=?, updated_ts=?
                WHERE address=?
                """,
                (p, m, p, m, p, now, json.dumps(detail, ensure_ascii=False), now, address),
            )
            updated = conn.execute("SELECT * FROM audits WHERE address = ?", (address,)).fetchone()
        return self._row_to_audit(updated) if updated else None

    def expire_audit(
        self,
        address: str,
        reason: str,
        expected_verdict: Optional[str] = None,
        expected_stage: Optional[str] = None,
        expected_updated_ts: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """Move Batal Bidik, dead Watchlist, or expired Entry Siap into Riwayat (atomic CAS guards prevent async race clobbers!)."""
        now = self._now_ts()
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT * FROM audits WHERE address = ?", (address,)).fetchone()
            if not row:
                return None
            # Atomic race guard: if token has an OPEN Paper Trade, keep verdict='ENTERED' (never leak to Riwayat!)
            if conn.execute("SELECT id FROM paper_trades WHERE address = ? AND status = 'OPEN'", (address,)).fetchone():
                conn.execute(
                    "UPDATE audits SET verdict='ENTERED', entry_stage='NONE', archived=0, updated_ts=? WHERE address=?",
                    (now, address),
                )
                return None
            if expected_verdict is not None and row["verdict"] != expected_verdict:
                return None
            if expected_stage is not None and (row["entry_stage"] or "") != expected_stage:
                return None
            if expected_updated_ts is not None and int(row["updated_ts"] or 0) != int(expected_updated_ts):
                return None
            reasons = _safe_json_list(row["reasons_json"])
            detail = _safe_json_obj(row["detail_json"])
            detail["sniper_note"] = reason
            if is_kill_switch_or_lp_reason(reason):
                detail["killed_or_lp_drained"] = True
            new_reasons = [reason] + [x for x in reasons if x != reason]
            conn.execute(
                """
                UPDATE audits SET
                    verdict='EXPIRED', entry_stage='NONE', archived=0, armed_ts=0, triggered_ts=0,
                    expired_reason=?, reasons_json=?, detail_json=?, updated_ts=?
                WHERE address=?
                """,
                (reason, json.dumps(new_reasons, ensure_ascii=False), json.dumps(detail, ensure_ascii=False), now, address),
            )
            updated = conn.execute("SELECT * FROM audits WHERE address = ?", (address,)).fetchone()
        return self._row_to_audit(updated) if updated else None

    def disarm_audit(self, address: str, reason: str) -> Optional[dict[str, Any]]:
        return self.expire_audit(address, reason, expected_verdict="SCOUT_PASS", expected_stage="ARMED")

    def restore_audit(self, address: str) -> Optional[dict[str, Any]]:
        """Restore a token from Riwayat back to Watchlist with clean hold_tag & fresh non-misleading reason."""
        now = self._now_ts()
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT * FROM audits WHERE address = ?", (address,)).fetchone()
            if not row:
                return None
            if conn.execute("SELECT id FROM paper_trades WHERE address = ? AND status = 'OPEN'", (address,)).fetchone():
                return None
            detail = _safe_json_obj(row["detail_json"])
            was_kill_switched = (
                bool(detail.get("killed_or_lp_drained"))
                or is_kill_switch_or_lp_reason(row["expired_reason"])
                or bool(detail.get("red_flags"))
                or bool(detail.get("reaudit_warning"))
            )
            if was_kill_switched or bool(detail.get("fail_closed")):
                detail["fail_closed"] = True
                detail["hold_tag"] = "WAJIB RE-AUDIT"
                clean_reasons = ["Dipulihkan dari Riwayat pasca-kill-switch/LP-drain — WAJIB Re-Audit sebelum Paper Trade"]
            elif bool(detail.get("deferred_security")):
                detail["hold_tag"] = "AUDIT LITE"
                clean_reasons = ["Dipulihkan dari Riwayat (Audit Lite) — klik Re-Audit untuk forensik penuh"]
            else:
                detail["hold_tag"] = "PANTAU"
                clean_reasons = ["Dipulihkan manual dari Riwayat — klik Re-Audit untuk evaluasi terbaru"]
            detail["sniper_note"] = ""
            conn.execute(
                """
                UPDATE audits SET
                    archived=0, verdict='WATCHLIST', entry_stage='NONE', expired_reason='',
                    reasons_json=?, detail_json=?, armed_ts=0, triggered_ts=0, updated_ts=?
                WHERE address=?
                """,
                (json.dumps(clean_reasons, ensure_ascii=False), json.dumps(detail, ensure_ascii=False), now, address),
            )
            updated = conn.execute("SELECT * FROM audits WHERE address = ?", (address,)).fetchone()
        return self._row_to_audit(updated) if updated else None

    def cleanup_old_records(self) -> dict[str, int]:
        """24/7 SQLite maintenance: purge REJECTED/legacy rows & prune EXPIRED/archived > 72h (preserving all Paper Trade forensic audits!)."""
        now = self._now_ts()
        with self._lock, self._conn() as conn:
            c1 = conn.execute("DELETE FROM audits WHERE verdict='REJECTED' OR mode='trenches_10x'").rowcount
            c2 = conn.execute(
                """
                DELETE FROM audits
                WHERE (verdict='EXPIRED' OR (archived=1 AND verdict!='ENTERED'))
                  AND updated_ts < ?
                  AND address NOT IN (SELECT DISTINCT address FROM paper_trades)
                """,
                (now - 72 * 3600,),
            ).rowcount
        return {"deleted_rejected": c1, "deleted_expired": c2}

    def update_sniper_note(self, address: str, note: str) -> None:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT verdict, entry_stage, detail_json FROM audits WHERE address = ?", (address,)
            ).fetchone()
            if not row or row["verdict"] != "SCOUT_PASS" or row["entry_stage"] != "ARMED":
                return
            detail = _safe_json_obj(row["detail_json"])
            if detail.get("sniper_note") == note:
                return
            detail["sniper_note"] = note
            conn.execute(
                "UPDATE audits SET detail_json=? WHERE address=?",
                (json.dumps(detail, ensure_ascii=False), address),
            )

    def set_archived(self, address: str, archived: bool = True) -> bool:
        now = self._now_ts()
        with self._lock, self._conn() as conn:
            if archived:
                cur = conn.execute(
                    "UPDATE audits SET archived = 1, updated_ts = ? WHERE address = ? AND verdict != 'ENTERED'",
                    (now, address),
                )
            else:
                cur = conn.execute(
                    "UPDATE audits SET archived = 0, updated_ts = ? WHERE address = ?",
                    (now, address),
                )
            return cur.rowcount > 0

    def list_audits(
        self,
        verdict: str,
        limit: int = 50,
        include_archived: bool = False,
        entry_stage: Optional[str] = None,
        max_age_sec: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        with self._lock, self._conn() as conn:
            clauses = ["verdict = ?"]
            params: list[Any] = [verdict]
            if not include_archived:
                clauses.append("archived = 0")
            if entry_stage is not None:
                clauses.append("entry_stage = ?")
                params.append(entry_stage)
            if max_age_sec is not None and max_age_sec > 0:
                clauses.append("updated_ts >= ?")
                params.append(self._now_ts() - int(max_age_sec))
            params.append(limit)
            sql = f"SELECT * FROM audits WHERE {' AND '.join(clauses)} ORDER BY updated_ts DESC LIMIT ?"
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [self._row_to_audit(r) for r in rows]

    def list_history(self, limit: int = 60) -> list[dict[str, Any]]:
        """Return EXPIRED tokens + manually archived non-entered tokens for Riwayat tab."""
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM audits
                WHERE verdict = 'EXPIRED' OR (archived = 1 AND verdict NOT IN ('REJECTED', 'ENTERED'))
                ORDER BY updated_ts DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [self._row_to_audit(r) for r in rows]

    def pipeline_counts(self) -> dict[str, int]:
        with self._lock, self._conn() as conn:
            early = conn.execute("SELECT COUNT(*) FROM audits WHERE verdict = 'EARLY_DISCOVERY' AND archived = 0").fetchone()[0]
            watch = conn.execute("SELECT COUNT(*) FROM audits WHERE verdict = 'WATCHLIST' AND archived = 0").fetchone()[0]
            armed = conn.execute(
                "SELECT COUNT(*) FROM audits WHERE verdict = 'SCOUT_PASS' AND entry_stage = 'ARMED' AND archived = 0"
            ).fetchone()[0]
            sigs = conn.execute(
                "SELECT COUNT(*) FROM audits WHERE verdict = 'SCOUT_PASS' AND entry_stage = 'ENTRY_TRIGGERED' AND archived = 0"
            ).fetchone()[0]
            hist = conn.execute(
                "SELECT COUNT(*) FROM audits WHERE verdict = 'EXPIRED' OR (archived = 1 AND verdict NOT IN ('REJECTED', 'ENTERED'))"
            ).fetchone()[0]
            winners_2x = conn.execute(
                "SELECT COUNT(*) FROM audits WHERE COALESCE(NULLIF(pre_pump_peak_mult, 0), peak_mult, 1.0) >= 2.0 AND verdict IN ('EARLY_DISCOVERY','SCOUT_PASS','WATCHLIST','ENTERED','EXPIRED')"
            ).fetchone()[0]
        return {
            "early_discovery": early,
            "watchlist": watch,
            "armed": armed,
            "signals": sigs,
            "history": hist,
            "winners_2x": winners_2x,
        }

    def discovery_metrics(self, settings: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Pre-pump discovery recall & Scoring V1 vs V2 telemetry (not vanity Watchlist size!)."""
        cfg = settings or {}
        mc_min = float(cfg.get("mc_min", 250000.0))
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                """
                SELECT address, symbol, verdict, score, mc, peak_price, peak_mult,
                       discovery_mc, discovery_price, discovery_ts,
                       pre_pump_peak_mult, discovery_tier, scoring_version, archived, first_seen_ts
                FROM audits
                WHERE verdict IN ('EARLY_DISCOVERY','WATCHLIST','SCOUT_PASS','ENTERED','EXPIRED')
                  AND COALESCE(NULLIF(discovery_price, 0), price, 0) > 0
                """
            ).fetchall()

        total = len(rows)
        early_disc = 0
        early_active = 0
        conf_wl = 0
        graduated = 0
        pre_15 = 0
        pre_20 = 0
        mc_sum = 0.0
        mc_cnt = 0
        ver_acc: dict[str, dict[str, Any]] = {
            "v1": {"count": 0, "score_sum": 0, "disc_mc_sum": 0.0, "disc_mc_cnt": 0, "mult_sum": 0.0, "pre_15": 0, "pre_20": 0},
            "v2": {"count": 0, "score_sum": 0, "disc_mc_sum": 0.0, "disc_mc_cnt": 0, "mult_sum": 0.0, "pre_15": 0, "pre_20": 0},
        }
        catches: list[dict[str, Any]] = []
        for r in rows:
            verdict = str(r["verdict"] or "")
            archived = int(r["archived"] or 0)
            d_mc = float(r["discovery_mc"] or r["mc"] or 0.0)
            d_p = float(r["discovery_price"] or 0.0)
            pk_p = float(r["peak_price"] or 0.0)
            pre_m = float(r["pre_pump_peak_mult"] or r["peak_mult"] or 1.0)
            if d_p > 0 and pk_p > 0:
                pre_m = max(pre_m, round(pk_p / d_p, 2))
            if d_mc > 0:
                mc_sum += d_mc
                mc_cnt += 1
            if 0.0 < d_mc < mc_min:
                early_disc += 1
                if verdict in ("WATCHLIST", "SCOUT_PASS", "ENTERED"):
                    graduated += 1
            if verdict == "EARLY_DISCOVERY" and archived == 0:
                early_active += 1
            elif verdict == "WATCHLIST" and archived == 0:
                conf_wl += 1
            if pre_m >= 1.5:
                pre_15 += 1
            if pre_m >= 2.0:
                pre_20 += 1
            sv = "v2" if str(r["scoring_version"] or "v1") == "v2" else "v1"
            b = ver_acc[sv]
            b["count"] += 1
            b["score_sum"] += int(r["score"] or 0)
            b["mult_sum"] += pre_m
            if d_mc > 0:
                b["disc_mc_sum"] += d_mc
                b["disc_mc_cnt"] += 1
            if pre_m >= 1.5:
                b["pre_15"] += 1
            if pre_m >= 2.0:
                b["pre_20"] += 1
            if pre_m >= 1.25:
                pk_mc = round(d_mc * pre_m, 2) if d_mc > 0 else round(float(r["mc"] or 0.0), 2)
                catches.append({
                    "symbol": str(r["symbol"] or "?"),
                    "address": str(r["address"] or ""),
                    "discovery_mc": round(d_mc, 2),
                    "peak_mc": pk_mc,
                    "pre_pump_peak_mult": round(pre_m, 2),
                    "discovery_tier": str(r["discovery_tier"] or ""),
                    "scoring_version": sv,
                })

        by_ver: dict[str, dict[str, Any]] = {}
        for sv, b in ver_acc.items():
            cnt = b["count"]
            by_ver[sv] = {
                "count": cnt,
                "avg_score": round(b["score_sum"] / cnt, 1) if cnt > 0 else 0.0,
                "avg_discovery_mc": round(b["disc_mc_sum"] / b["disc_mc_cnt"], 0) if b["disc_mc_cnt"] > 0 else 0.0,
                "pre_pump_1_5x_count": b["pre_15"],
                "pre_pump_1_5x_rate_pct": round((b["pre_15"] / cnt) * 100.0, 1) if cnt > 0 else 0.0,
                "pre_pump_2x_count": b["pre_20"],
                "pre_pump_2x_rate_pct": round((b["pre_20"] / cnt) * 100.0, 1) if cnt > 0 else 0.0,
                "avg_pre_pump_mult": round(b["mult_sum"] / cnt, 2) if cnt > 0 else 1.0,
            }

        catches.sort(key=lambda x: (-x["pre_pump_peak_mult"], x["discovery_mc"]))
        return {
            "total_discovered": total,
            "early_discovered_count": early_disc,
            "early_active_count": early_active,
            "confirmed_watchlist_count": conf_wl,
            "graduated_from_early_count": graduated,
            "pre_pump_1_5x_count": pre_15,
            "pre_pump_1_5x_rate_pct": round((pre_15 / total) * 100.0, 1) if total > 0 else 0.0,
            "pre_pump_2x_count": pre_20,
            "pre_pump_2x_rate_pct": round((pre_20 / total) * 100.0, 1) if total > 0 else 0.0,
            "avg_discovery_mc": round(mc_sum / mc_cnt, 0) if mc_cnt > 0 else 0.0,
            "by_scoring_version": by_ver,
            "top_pre_pump": catches[:5],
        }

    def _row_to_audit(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["reasons"] = _safe_json_list(d.pop("reasons_json", "[]"))
        d["detail"] = _safe_json_obj(d.pop("detail_json", "{}"))
        d["hold_tag"] = str(d["detail"].get("hold_tag") or "")
        return d

    # ---- Paper Trading V4.0 (Pure Mid-Cap, Atomic Entry->ENTERED & Close->EXPIRED) ----

    def _compute_available_cash(self, conn: sqlite3.Connection, start_budget: float) -> float:
        rows = conn.execute("SELECT initial_usd, realized_usd, fee_usd FROM paper_trades").fetchall()
        delta = sum(float(r["realized_usd"] or 0) - float(r["initial_usd"] or 0) - float(r["fee_usd"] or 0) for r in rows)
        return round(start_budget + delta, 2)

    def _mark_audit_closed_tx(self, conn: sqlite3.Connection, address: str, close_reason: str, now: int) -> None:
        """Transition ENTERED (or lingering SCOUT_PASS) audit cleanly into EXPIRED (Riwayat) on trade close."""
        row = conn.execute("SELECT verdict, reasons_json, detail_json FROM audits WHERE address = ?", (address,)).fetchone()
        if not row:
            return
        if row["verdict"] not in ("ENTERED", "SCOUT_PASS"):
            return
        exp_msg = f"Selesai Paper Trade: {close_reason}"
        reasons = _safe_json_list(row["reasons_json"])
        detail = _safe_json_obj(row["detail_json"])
        detail["sniper_note"] = exp_msg
        if is_kill_switch_or_lp_reason(close_reason):
            detail["killed_or_lp_drained"] = True
        new_reasons = [exp_msg] + [x for x in reasons if x != exp_msg]
        conn.execute(
            """
            UPDATE audits SET
                verdict='EXPIRED', entry_stage='NONE', archived=0, armed_ts=0, triggered_ts=0,
                expired_reason=?, reasons_json=?, detail_json=?, updated_ts=?
            WHERE address=?
            """,
            (exp_msg, json.dumps(new_reasons, ensure_ascii=False), json.dumps(detail, ensure_ascii=False), now, address),
        )

    def has_paper_trade(self, address: str) -> bool:
        """Return True if this token has any historical or active Paper Trade record."""
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT id FROM paper_trades WHERE address = ? LIMIT 1", (address,)).fetchone()
        return row is not None

    def has_recent_closed_paper(self, address: str, within_sec: int = 7200) -> bool:
        """Return True if any Paper Trade for this address closed within within_sec seconds."""
        cutoff = self._now_ts() - max(60, int(within_sec))
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT id FROM paper_trades WHERE address = ? AND status != 'OPEN' AND close_ts >= ?",
                (address, cutoff),
            ).fetchone()
        return row is not None

    def _check_revenge_cooldown_tx(
        self,
        conn: sqlite3.Connection,
        address: str,
        now: int,
        rev_hours: float,
        *,
        progressive: bool = False,
        max_loss_entries: int = 0,
    ) -> tuple[bool, str]:
        """Single source of truth for Anti-Revenge Cooldown: blocks SL & losing exits (with optional progressive backoff & per-CA loss cap), NEVER blocks profitable CLOSED_BEP/TP3."""
        eff_rev = max(0.0, float(rev_hours))
        lp_drain_hours = max(24.0, eff_rev)
        loss_cond = (
            "status IN ('CLOSED_SL', 'CLOSED_LP_DRAIN') "
            "OR (status IN ('CLOSED_BEP', 'CLOSED_TIMESTOP', 'CLOSED_TRAILING', 'STALE_PRICE_FORCED_EXIT', 'ENTRY_PRICE_FALLBACK') "
            "AND (realized_usd - initial_usd - COALESCE(fee_usd, 0.0)) < 0)"
        )
        revenge = conn.execute(
            f"""
            SELECT
                MAX(CASE WHEN status = 'CLOSED_LP_DRAIN' THEN close_ts END) AS last_lp_drain,
                MAX(CASE WHEN {loss_cond} THEN close_ts END) AS last_sl_ts,
                SUM(CASE WHEN {loss_cond} THEN 1 ELSE 0 END) AS loss_count
            FROM paper_trades
            WHERE address = ?
              AND status IN ('CLOSED_SL', 'CLOSED_LP_DRAIN', 'CLOSED_TIMESTOP', 'CLOSED_BEP', 'CLOSED_TRAILING', 'STALE_PRICE_FORCED_EXIT', 'ENTRY_PRICE_FALLBACK')
            """,
            (address,),
        ).fetchone()
        if revenge:
            last_lpd = revenge["last_lp_drain"]
            last_sl = revenge["last_sl_ts"]
            loss_cnt = int(revenge["loss_count"] or 0)
            if last_lpd and ((now - int(last_lpd)) / 3600.0) < lp_drain_hours:
                return True, f"Anti-Revenge Cooldown {lp_drain_hours:.0f}j: koin ini baru saja kena LP-Drain."
            if int(max_loss_entries) > 0 and loss_cnt >= int(max_loss_entries) and last_sl:
                cap_hours = max(72.0, eff_rev)
                if ((now - int(last_sl)) / 3600.0) < cap_hours:
                    return True, f"Anti-Revenge Cap ({loss_cnt}x rugi pada CA sama): kunci {cap_hours:.0f}j."
            if last_sl and eff_rev > 0:
                needed_h = eff_rev
                if progressive:
                    if loss_cnt >= 3:
                        needed_h = max(eff_rev, 72.0)
                    elif loss_cnt >= 2:
                        needed_h = max(eff_rev, 48.0)
                if ((now - int(last_sl)) / 3600.0) < needed_h:
                    return True, f"Anti-Revenge Cooldown {needed_h:.0f}j: koin ini baru saja mengalami exit rugi ({loss_cnt}x)."
        return False, ""

    def in_revenge_cooldown(
        self,
        address: str,
        rev_hours: float = 12.0,
        *,
        progressive: bool = False,
        max_loss_entries: int = 0,
    ) -> tuple[bool, str]:
        now = self._now_ts()
        with self._lock, self._conn() as conn:
            return self._check_revenge_cooldown_tx(
                conn, address, now, rev_hours, progressive=progressive, max_loss_entries=max_loss_entries
            )

    def get_revenge_cooldown_map(
        self,
        addresses: list[str],
        rev_hours: float = 12.0,
        *,
        progressive: bool = False,
        max_loss_entries: int = 0,
    ) -> dict[str, str]:
        """Batch Anti-Revenge lookup in a single query per 200 addresses (eliminates N+1 lock churn in _lifecycle_tick)."""
        uniq = list(dict.fromkeys(a for a in addresses if a))
        if not uniq:
            return {}
        now = self._now_ts()
        eff_rev = max(0.0, float(rev_hours))
        lp_drain_hours = max(24.0, eff_rev)
        loss_cond = (
            "status IN ('CLOSED_SL', 'CLOSED_LP_DRAIN') "
            "OR (status IN ('CLOSED_BEP', 'CLOSED_TIMESTOP', 'CLOSED_TRAILING', 'STALE_PRICE_FORCED_EXIT', 'ENTRY_PRICE_FALLBACK') "
            "AND (realized_usd - initial_usd - COALESCE(fee_usd, 0.0)) < 0)"
        )
        blocked: dict[str, str] = {}
        with self._lock, self._conn() as conn:
            for i in range(0, len(uniq), 200):
                chunk = uniq[i:i + 200]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT
                        address,
                        MAX(CASE WHEN status = 'CLOSED_LP_DRAIN' THEN close_ts END) AS last_lp_drain,
                        MAX(CASE WHEN {loss_cond} THEN close_ts END) AS last_sl_ts,
                        SUM(CASE WHEN {loss_cond} THEN 1 ELSE 0 END) AS loss_count
                    FROM paper_trades
                    WHERE address IN ({placeholders})
                      AND status IN ('CLOSED_SL', 'CLOSED_LP_DRAIN', 'CLOSED_TIMESTOP', 'CLOSED_BEP', 'CLOSED_TRAILING', 'STALE_PRICE_FORCED_EXIT', 'ENTRY_PRICE_FALLBACK')
                    GROUP BY address
                    """,
                    tuple(chunk),
                ).fetchall()
                for r in rows:
                    addr = r["address"]
                    last_lpd = r["last_lp_drain"]
                    last_sl = r["last_sl_ts"]
                    loss_cnt = int(r["loss_count"] or 0)
                    if last_lpd and ((now - int(last_lpd)) / 3600.0) < lp_drain_hours:
                        blocked[addr] = f"Anti-Revenge Cooldown {lp_drain_hours:.0f}j: koin ini baru saja kena LP-Drain."
                    elif int(max_loss_entries) > 0 and loss_cnt >= int(max_loss_entries) and last_sl and ((now - int(last_sl)) / 3600.0) < max(72.0, eff_rev):
                        blocked[addr] = f"Anti-Revenge Cap ({loss_cnt}x rugi pada CA sama): kunci {max(72.0, eff_rev):.0f}j."
                    elif last_sl and eff_rev > 0:
                        needed_h = eff_rev
                        if progressive:
                            if loss_cnt >= 3:
                                needed_h = max(eff_rev, 72.0)
                            elif loss_cnt >= 2:
                                needed_h = max(eff_rev, 48.0)
                        if ((now - int(last_sl)) / 3600.0) < needed_h:
                            blocked[addr] = f"Anti-Revenge Cooldown {needed_h:.0f}j: koin ini baru saja mengalami exit rugi ({loss_cnt}x)."
        return blocked

    @staticmethod
    def _utc_day_start_ts(ts: int) -> int:
        return (int(ts) // 86400) * 86400

    @staticmethod
    def _utc_date_str(ts: int) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(int(ts)))

    def _get_kv_raw(self, conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except Exception:
            return default

    def _set_kv_raw(self, conn: sqlite3.Connection, key: str, val: Any) -> None:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, json.dumps(val)))

    def _rollover_utc_daily_anchors_tx(self, conn: sqlite3.Connection, now: int) -> str:
        today_utc = self._utc_date_str(now)
        day_start = self._utc_day_start_ts(now)
        cur_date = str(self._get_kv_raw(conn, "daily_loss_utc_date", "") or "")
        open_rows = conn.execute("SELECT * FROM paper_trades WHERE status = 'OPEN'").fetchall()
        for r in open_rows:
            rd = dict(r)
            anc_date = str(rd.get("utc_day_anchor_date") or "")
            if anc_date != today_utc or cur_date != today_utc:
                if int(rd.get("entry_ts") or 0) < day_start:
                    if anc_date != today_utc:
                        snap_pnl = self._trade_net_pnl(rd)
                        conn.execute(
                            "UPDATE paper_trades SET utc_day_start_pnl = ?, utc_day_anchor_date = ? WHERE id = ?",
                            (snap_pnl, today_utc, rd["id"]),
                        )
                else:
                    if anc_date != today_utc or float(rd.get("utc_day_start_pnl") or 0.0) != 0.0:
                        conn.execute(
                            "UPDATE paper_trades SET utc_day_start_pnl = 0.0, utc_day_anchor_date = ? WHERE id = ?",
                            (today_utc, rd["id"]),
                        )
        if cur_date != today_utc:
            self._set_kv_raw(conn, "daily_loss_utc_date", today_utc)
        return today_utc

    def _append_cb_audit_tx(self, conn: sqlite3.Connection, entry: dict[str, Any]) -> None:
        log_list = self._get_kv_raw(conn, "cb_audit_log_json", [])
        if not isinstance(log_list, list):
            log_list = []
        log_list.append(entry)
        if len(log_list) > 50:
            log_list = log_list[-50:]
        self._set_kv_raw(conn, "cb_audit_log_json", log_list)

    def _evaluate_circuit_breaker_tx(
        self, conn: sqlite3.Connection, settings: dict[str, Any], now: int
    ) -> dict[str, Any]:
        today_utc = self._rollover_utc_daily_anchors_tx(conn, now)
        day_start = self._utc_day_start_ts(now)
        start_budget = float(settings.get("paper_starting_budget", 150.0))
        dd_lim = max(0.0, float(settings.get("cb_max_drawdown_pct", 25.0)))
        daily_lim = max(0.0, float(settings.get("cb_daily_loss_usd", 25.0)))
        max_streak = max(0, int(settings.get("cb_max_loss_streak", 4)))
        streak_pause_h = max(0.0, float(settings.get("cb_streak_pause_hours", 12.0)))

        rows = conn.execute("SELECT * FROM paper_trades ORDER BY close_ts ASC, id ASC").fetchall()
        trades = [dict(r) for r in rows]

        # Reconstruct historical peak equity in case HWM key has not been seeded yet
        hist_run = start_budget
        hist_peak = start_budget
        live_total_pnl = 0.0
        for t in trades:
            pnl = self._trade_net_pnl(t)
            live_total_pnl += pnl
            if t["status"] != "OPEN":
                hist_run += pnl
                if hist_run > hist_peak:
                    hist_peak = hist_run
        live_eq = start_budget + live_total_pnl

        raw_hwm = self._get_kv_raw(conn, "cb_hwm_equity", None)
        hwm_eq = float(raw_hwm) if (raw_hwm is not None and float(raw_hwm) > 0) else max(start_budget, hist_peak)
        hwm_ts = int(self._get_kv_raw(conn, "cb_hwm_ts", 0) or 0)
        if live_eq > hwm_eq or raw_hwm is None:
            hwm_eq = max(hwm_eq, live_eq)
            hwm_ts = now
            self._set_kv_raw(conn, "cb_hwm_equity", round(hwm_eq, 6))
            self._set_kv_raw(conn, "cb_hwm_ts", hwm_ts)

        live_dd_pct = max(0.0, (hwm_eq - live_eq) / hwm_eq * 100.0) if hwm_eq > 0 else 0.0

        # Incremental UTC Daily Loss formula (V4.3 Final Review §2.1)
        daily_realized = 0.0
        daily_unrealized = 0.0
        for t in trades:
            e_ts = int(t.get("entry_ts") or 0)
            base = (
                0.0
                if e_ts >= day_start
                else (
                    float(t.get("utc_day_start_pnl") or 0.0)
                    if str(t.get("utc_day_anchor_date") or "") == today_utc
                    else 0.0
                )
            )
            if t["status"] == "OPEN":
                daily_unrealized += self._trade_net_pnl(t) - base
            elif int(t.get("close_ts") or 0) >= day_start:
                daily_realized += self._trade_net_pnl(t) - base
        daily_pnl_utc = daily_realized + daily_unrealized

        # Consecutive losing streak post-resume watermark
        streak_res_ts = int(self._get_kv_raw(conn, "cb_streak_resume_ts", 0) or 0)
        streak_after_id = int(self._get_kv_raw(conn, "cb_streak_after_id", 0) or 0)
        closed_desc = sorted(
            [t for t in trades if t["status"] != "OPEN"],
            key=lambda x: (int(x.get("close_ts") or 0), int(x.get("id") or 0)),
            reverse=True,
        )
        loss_streak = 0
        latest_loss_ts = 0
        for t in closed_desc:
            cts = int(t.get("close_ts") or 0)
            tid_x = int(t.get("id") or 0)
            if cts < streak_res_ts or (cts == streak_res_ts and tid_x <= streak_after_id):
                break
            if self._trade_net_pnl(t) < 0.0:
                if loss_streak == 0:
                    latest_loss_ts = cts
                loss_streak += 1
            else:
                break

        if max_streak > 0 and loss_streak >= max_streak and streak_pause_h > 0 and latest_loss_ts > 0:
            if (now - latest_loss_ts) >= streak_pause_h * 3600.0:
                max_cid = max((int(t.get("id") or 0) for t in closed_desc), default=0)
                self._set_kv_raw(conn, "cb_streak_resume_ts", now)
                self._set_kv_raw(conn, "cb_streak_after_id", max_cid)
                loss_streak = 0

        dd_tripped = bool(dd_lim > 0 and live_dd_pct >= dd_lim)
        daily_tripped = bool(daily_lim > 0 and daily_pnl_utc <= -abs(daily_lim))
        streak_tripped = bool(max_streak > 0 and loss_streak >= max_streak)
        reasons: list[str] = []
        if dd_tripped:
            reasons.append(f"Drawdown -{live_dd_pct:.1f}% >= {dd_lim:.1f}% (HWM ${hwm_eq:.2f})")
        if daily_tripped:
            reasons.append(f"Daily Loss UTC ${daily_pnl_utc:.2f} <= -${daily_lim:.2f}")
        if streak_tripped:
            reasons.append(f"Losing Streak {loss_streak} >= {max_streak}")
        return {
            "tripped": bool(reasons),
            "reasons": reasons,
            "dd_tripped": dd_tripped,
            "daily_tripped": daily_tripped,
            "streak_tripped": streak_tripped,
            "live_dd_pct": round(live_dd_pct, 2),
            "hwm_equity": round(hwm_eq, 2),
            "hwm_ts": hwm_ts,
            "live_equity": round(live_eq, 2),
            "daily_pnl_utc": round(daily_pnl_utc, 4),
            "daily_loss_utc_date": today_utc,
            "loss_streak": loss_streak,
        }

    def get_circuit_breaker_state(self, settings: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        cfg = settings if settings is not None else self.get_settings()
        now = self._now_ts()
        with self._lock, self._conn() as conn:
            return self._evaluate_circuit_breaker_tx(conn, cfg, now)

    def resume_circuit_breaker(
        self,
        reason: str = "",
        mode: str = "all",
        actor: str = "manual",
        settings: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        cfg = settings if settings is not None else self.get_settings()
        now = self._now_ts()
        norm_mode = (mode or "all").strip().lower()
        clean_reason = (reason or "").strip() or "Operator manual resume"
        with self._lock, self._conn() as conn:
            before = self._evaluate_circuit_breaker_tx(conn, cfg, now)
            if norm_mode in ("all", "dd", "drawdown"):
                self._set_kv_raw(conn, "cb_hwm_equity", round(float(before["live_equity"]), 6))
                self._set_kv_raw(conn, "cb_hwm_ts", now)
            if norm_mode in ("all", "streak"):
                max_id = int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM paper_trades").fetchone()[0] or 0)
                self._set_kv_raw(conn, "cb_streak_resume_ts", now)
                self._set_kv_raw(conn, "cb_streak_after_id", max_id)
            after = self._evaluate_circuit_breaker_tx(conn, cfg, now)
            # Manual resume NEVER resets daily_loss_utc_date or utc_day_start_pnl!
            self._append_cb_audit_tx(
                conn,
                {
                    "ts_utc": now,
                    "event": "CB_MANUAL_RESUME",
                    "mode": norm_mode,
                    "actor": actor,
                    "reason": clean_reason,
                    "dd_pct_before": before["live_dd_pct"],
                    "daily_pnl_utc": after["daily_pnl_utc"],
                    "still_tripped": after["tripped"],
                },
            )
            return after

    def open_paper_trade(
        self,
        audit: dict[str, Any],
        settings: dict[str, Any],
        live_price: float = 0.0,
        live_mc: float = 0.0,
        live_liq: Optional[float] = None,
        is_auto: bool = False,
    ) -> Optional[dict[str, Any]]:
        self.last_paper_error = ""
        addr = audit["address"]
        blk_in = paper_entry_block_reason(audit)
        if blk_in:
            self.last_paper_error = blk_in
            return None
        if (not math.isfinite(float(live_price))) or (not math.isfinite(float(live_mc))) or (live_liq is not None and not math.isfinite(float(live_liq))):
            self.last_paper_error = "Data harga/MC/LP live tidak valid (NaN/Inf)."
            return None
        raw_price = live_price if live_price > 0 else float(audit.get("price", 0))
        mc = live_mc if live_mc > 0 else float(audit.get("mc", 0))
        liq = float(live_liq) if (live_liq is not None) else float(audit.get("liquidity", 0))
        if not (math.isfinite(raw_price) and math.isfinite(mc) and math.isfinite(liq)) or raw_price <= 0:
            self.last_paper_error = "Harga/MC/LP token belum tersedia atau tidak valid."
            return None
        if live_liq is not None and liq <= 0.0:
            self.last_paper_error = "LP live token $0 (indikasi rug pull — posisi tidak dibuka)."
            return None
        mc_min = float(settings.get("mc_min", 250000))
        mc_max = float(settings.get("mc_max", 15000000))
        min_liq = float(settings.get("min_liquidity", 30000))
        if mc_min > 0 and (mc <= 0.0 or mc < mc_min * 0.90):
            self.last_paper_error = (
                "Entry dibatalkan: Market Cap token kosong ($0) — tidak valid untuk Mid-Cap."
                if mc <= 0.0
                else f"Entry dibatalkan: MC jatuh di bawah batas Mid-Cap (${mc:,.0f} < ${mc_min * 0.90:,.0f})."
            )
            return None
        if mc_max > 0 and mc > mc_max * 1.15:
            self.last_paper_error = f"Entry dibatalkan: MC melewati batas atas Mid-Cap (${mc:,.0f} > ${mc_max * 1.15:,.0f})."
            return None
        if min_liq > 0 and liq < min_liq * 0.85:
            self.last_paper_error = f"Entry dibatalkan: LP live terlalu tipis (${liq:,.0f} < ${min_liq * 0.85:,.0f})."
            return None
        if is_auto and settings.get("skip_falling_knife_paper", True) and audit.get("timing_status") == "PISAU_JATUH":
            self.last_paper_error = "Skip auto-entry: timing status masih PISAU JATUH."
            return None

        now = self._now_ts()
        base_size = float(settings.get("scout_size_usd", 35.0))
        max_open = int(settings.get("max_open_paper", 4))
        sl_pct_num = float(settings.get("sl_pct", 20.0))
        sl_pct = sl_pct_num / 100.0
        base_slip_pct = max(0.0, float(settings.get("slippage_pct", 1.5)))
        dyn_slip = bool(settings.get("dynamic_slippage", True))
        liq_for_slip: Optional[float] = liq if (live_liq is not None or liq > 0.0) else None
        slip_pct = compute_effective_slippage(base_slip_pct, base_size, liq_for_slip, dynamic=dyn_slip)
        gas_fee = max(0.0, float(settings.get("gas_fee_usd", 0.35)))
        start_budget = float(settings.get("paper_starting_budget", 150.0))

        # V4.2 Align Paper SL (Dynamic Support) + Adaptive TP (by MC/Resistance) + Equal-Risk Sizing
        dyn_sl = bool(settings.get("dynamic_support_sl", True))
        min_s = float(settings.get("min_sl_pct", 15.0))
        max_s = float(settings.get("max_sl_pct", 24.0))
        if min_s > max_s:
            min_s, max_s = max_s, min_s
        detail = audit.get("detail") or {}
        k15 = detail.get("kline_15m") if isinstance(detail.get("kline_15m"), dict) else None

        raw_plan = build_trade_plan(raw_price, mc, settings, kline_15m=k15)

        def _compute_entry_levels(eff_slip: float) -> tuple[float, float, float, float, float, float, float]:
            ep = raw_price * (1.0 + eff_slip)
            emc = mc * (1.0 + eff_slip) if mc > 0 else 0.0
            po = build_trade_plan(ep, emc, settings, kline_15m=k15)
            slp = ep * (1.0 - sl_pct)
            if dyn_sl:
                if k15 and float(k15.get("support_12h") or 0.0) > 0:
                    slp = float(po.get("sl_price") or slp)
                else:
                    plan_obj = detail.get("plan") or {}
                    plan_sl = float(plan_obj.get("sl_price") or 0.0)
                    plan_src = str(plan_obj.get("sl_source") or "")
                    eff_min_s = min(min_s, sl_pct_num)
                    lo_cap = ep * (1.0 - max_s / 100.0)
                    hi_cap = ep * (1.0 - eff_min_s / 100.0)
                    if plan_src in ("SUPPORT_12H", "SUPPORT_6H", "MAX_SL_CAP") and plan_sl > 0 and lo_cap <= plan_sl <= hi_cap:
                        slp = plan_sl
            t1 = float(po.get("tp1_price") or (ep * float(settings.get("tp1_mult", 1.4))))
            # Prevent entry slippage cliff from discarding RES_12H TP1 and jumping above 12h resistance!
            if raw_plan.get("tp_source") == "RES_12H" and po.get("tp_source") != "RES_12H":
                raw_t1 = float(raw_plan.get("tp1_price") or 0.0)
                if raw_t1 >= ep * 1.04 and raw_t1 < t1:
                    t1 = raw_t1
            t2 = float(po.get("tp2_price") or (ep * float(settings.get("tp2_mult", 2.0))))
            t3 = float(po.get("tp3_price") or (ep * float(settings.get("tp3_mult", 3.0))))
            esl = ((ep - slp) / ep * 100.0) if (ep > 0 and slp > 0) else sl_pct_num
            return ep, emc, slp, t1, t2, t3, esl

        eff_entry_p, eff_entry_mc, sl_price, tp1_price, tp2_price, tp3_price, eff_sl_pct = _compute_entry_levels(slip_pct)
        equal_risk = bool(settings.get("equal_risk_sizing", True))
        fee_aware = bool(settings.get("fee_aware_sizing", False))
        lp_cap_pct = max(0.0, float(settings.get("lp_exposure_cap_pct", 0.0)))
        rt_cost_pct = ((slip_pct * 2.0 * 100.0) + (gas_fee / max(1.0, base_size) * 100.0)) if fee_aware else 0.0
        size = compute_position_size_usd(
            base_size, eff_sl_pct, ref_sl_pct=sl_pct_num, equal_risk=equal_risk,
            round_trip_cost_pct=rt_cost_pct, liq_usd=liq, lp_cap_pct=lp_cap_pct,
        )

        rev_hours = max(0.0, float(settings.get("revenge_cooldown_hours", 12.0)))
        prog_cd = bool(settings.get("progressive_loss_cooldown", False))
        max_loss_cap = int(settings.get("ca_max_loss_entries", 0) or 0)

        with self._lock, self._conn() as conn:
            existing = conn.execute(
                "SELECT id FROM paper_trades WHERE address = ? AND status = 'OPEN'", (addr,)
            ).fetchone()
            if existing:
                self.last_paper_error = "Sudah ada posisi OPEN untuk CA ini."
                return None

            # Atomic TOCTOU guard: re-validate live DB audit row inside self._lock (even same-second concurrent kill-switch!)
            prev_a = conn.execute("SELECT * FROM audits WHERE address = ?", (addr,)).fetchone()
            audit_upd_ts = int(audit.get("updated_ts") or 0)
            if prev_a is not None:
                if is_auto and int(prev_a["archived"] or 0) == 1:
                    self.last_paper_error = "Skip auto-entry: token sedang diarsipkan."
                    return None
                if audit_upd_ts <= int(prev_a["updated_ts"] or 0):
                    blk_db = paper_entry_block_reason(self._row_to_audit(prev_a))
                    if blk_db:
                        self.last_paper_error = blk_db
                        return None

            # Atomic Circuit Breaker gate (single gate for ALL auto-entry paths; OPEN management remains active!)
            cb_state = self._evaluate_circuit_breaker_tx(conn, settings, now)
            if is_auto and cb_state["tripped"]:
                self._append_cb_audit_tx(
                    conn,
                    {
                        "ts_utc": now,
                        "event": "CB_TRIP",
                        "address": addr,
                        "symbol": str(audit.get("symbol") or "?"),
                        "dd_pct": cb_state["live_dd_pct"],
                        "daily_pnl_utc": cb_state["daily_pnl_utc"],
                        "streak": cb_state["loss_streak"],
                        "actor": "auto",
                        "reason": "; ".join(cb_state["reasons"]),
                    },
                )
                self.last_paper_error = f"Circuit Breaker Aktif: {'; '.join(cb_state['reasons'])}"
                return None

            # V4.3+ Anti-Revenge Cooldown (progressive + max loss cap + LP-Drain)
            if is_auto:
                in_cd, cd_msg = self._check_revenge_cooldown_tx(
                    conn, addr, now, rev_hours, progressive=prog_cd, max_loss_entries=max_loss_cap
                )
                if in_cd:
                    self.last_paper_error = cd_msg
                    return None

            open_cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM paper_trades WHERE status = 'OPEN'"
            ).fetchone()["c"]
            if open_cnt >= max_open:
                self.last_paper_error = f"Kuota posisi terbuka penuh ({open_cnt}/{max_open})."
                return None

            avail_cash = self._compute_available_cash(conn, start_budget)
            # If Equal-Risk scaled size above base_size, gracefully floor-cap to available cash when base_size is affordable
            if size > base_size and avail_cash + 1e-6 >= (base_size + gas_fee) and avail_cash + 1e-6 < (size + gas_fee):
                size = round(math.floor(max(0.0, (avail_cash - gas_fee) * 100.0 + 1e-9)) / 100.0, 2)
            needed = round(size + gas_fee, 4)
            if avail_cash + 1e-6 < needed:
                self.last_paper_error = f"Kas simulasi tidak cukup (${avail_cash:.2f} < ${needed:.2f})."
                return None

            # Re-price dynamic entry slippage using actual Equal-Risk / cash-capped size (Audit Fix #6)
            if dyn_slip and abs(size - base_size) > 0.01:
                slip_pct = compute_effective_slippage(base_slip_pct, size, liq_for_slip, dynamic=True)
                eff_entry_p, eff_entry_mc, sl_price, tp1_price, tp2_price, tp3_price, eff_sl_pct = _compute_entry_levels(slip_pct)

            init_events: list[dict[str, Any]] = []
            cb_ov_tag = " [Manual CB Override]" if (not is_auto and cb_state["tripped"]) else ""
            _append_trade_event(
                init_events, now, "ENTRY", eff_entry_p, 1.0,
                f"Buka posisi ${size:.2f} @ MC ${eff_entry_mc:,.0f} (SL -{eff_sl_pct:.1f}%, slip {slip_pct*100:.2f}%){cb_ov_tag}",
                slip_pct=slip_pct, slip_usd=size * slip_pct,
            )
            if not is_auto and cb_state["tripped"]:
                self._append_cb_audit_tx(
                    conn,
                    {
                        "ts_utc": now,
                        "event": "CB_MANUAL_ENTRY_OVERRIDE",
                        "address": addr,
                        "symbol": str(audit.get("symbol") or "?"),
                        "dd_pct": cb_state["live_dd_pct"],
                        "daily_pnl_utc": cb_state["daily_pnl_utc"],
                        "streak": cb_state["loss_streak"],
                        "actor": "manual",
                        "reason": "; ".join(cb_state["reasons"]),
                    },
                )
            today_utc_str = self._utc_date_str(now)
            entry_snap = json.dumps(
                {
                    "score": int(audit.get("score") or 0),
                    "safety_score": int(audit.get("safety_score") or 0),
                    "fuel_score": int(audit.get("fuel_score") or 0),
                    "liq": round(liq, 2),
                    "mc": round(mc, 2),
                    "bundler_pct": round(float(audit.get("bundler_pct") or 0.0), 2),
                    "holders": int(audit.get("holders") or 0),
                    "dev_hold_pct": round(float(audit.get("dev_hold_pct") or 0.0), 2),
                    "source_tag": str(audit.get("source_tag") or "")[:64],
                    "timing_status": str(audit.get("timing_status") or "")[:32],
                    "quote_ts": int(audit.get("quote_ts") or now),
                },
                ensure_ascii=False,
            )
            cur = conn.execute(
                """
                INSERT INTO paper_trades (
                    address, symbol, name, status, entry_ts, entry_price, entry_mc,
                    current_price, current_mc, peak_price, peak_mult,
                    initial_usd, remaining_frac, realized_usd,
                    sl_price, tp1_price, tp2_price, tp3_price,
                    tp1_hit, tp2_hit, tp3_hit, last_update_ts,
                    source_tag, entry_score, mode, entry_liq, fee_usd, trailing_stop_price, entry_stage, soft_bep_hit, events_json,
                    last_valid_price, last_valid_price_ts, utc_day_start_pnl, utc_day_anchor_date,
                    peak_ts, entry_audit_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,0,0,?,?,?,?,?,?,0.0,?,0,?,0.0,0,0.0,?,?,?)
                """,
                (
                    addr,
                    audit.get("symbol", "?"),
                    audit.get("name", ""),
                    "OPEN",
                    now,
                    eff_entry_p,
                    eff_entry_mc,
                    raw_price,
                    mc,
                    eff_entry_p,
                    1.0,
                    size,
                    1.0,
                    0.0,
                    sl_price,
                    tp1_price,
                    tp2_price,
                    tp3_price,
                    now,
                    str(audit.get("source_tag", "")),
                    int(audit.get("score", 0)),
                    MODE_MIDCAP,
                    liq,
                    gas_fee,
                    str(audit.get("entry_stage", "ENTRY_TRIGGERED")),
                    json.dumps(init_events, ensure_ascii=False),
                    today_utc_str,
                    now,
                    entry_snap,
                ),
            )
            # Atomic Anti-Duplicate: ensure audit row exists & transitions to ENTERED in the SAME transaction!
            # Also sync fresh forensics, quote_ts & recomputed mc_lp_ratio when upgrading EXPIRED or applying a newer _manual_cache audit!
            fresh_ratio = round(mc / liq, 2) if liq > 0 else 0.0
            if prev_a is None:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO audits (
                        address, symbol, name, logo, supply, verdict, entry_stage, mode,
                        score, safety_score, fuel_score, price, mc, liquidity, mc_lp_ratio,
                        holders, bundler_pct, top10_pct, bot_pct, dev_hold_pct, vol_5m, vol_1h,
                        visiting_count, smart_wallets, kol_wallets, transfer_in_cnt, transfer_in_pct,
                        source_tag, timing_status, archived, signal_price, signal_mc,
                        peak_price, peak_mult, expired_reason, armed_ts, triggered_ts,
                        reasons_json, detail_json, first_seen_ts, updated_ts, quote_ts
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        addr,
                        audit.get("symbol", "?"),
                        audit.get("name", ""),
                        audit.get("logo", ""),
                        float(audit.get("supply", 0)),
                        "ENTERED",
                        "NONE",
                        MODE_MIDCAP,
                        int(audit.get("score", 0)),
                        int(audit.get("safety_score", 0)),
                        int(audit.get("fuel_score", 0)),
                        raw_price,
                        mc,
                        liq,
                        fresh_ratio,
                        int(audit.get("holders", 0)),
                        float(audit.get("bundler_pct", 0)),
                        float(audit.get("top10_pct", 0)),
                        float(audit.get("bot_pct", 0)),
                        float(audit.get("dev_hold_pct", 0)),
                        float(audit.get("vol_5m", 0)),
                        float(audit.get("vol_1h", 0)),
                        int(audit.get("visiting_count", 0)),
                        int(audit.get("smart_wallets", 0)),
                        int(audit.get("kol_wallets", 0)),
                        int(audit.get("transfer_in_cnt", 0)),
                        float(audit.get("transfer_in_pct", 0)),
                        str(audit.get("source_tag", "")),
                        str(audit.get("timing_status", "VOL_SEPI")),
                        0,
                        raw_price,
                        mc,
                        raw_price,
                        1.0,
                        "Sedang aktif di Paper Trade",
                        0,
                        0,
                        json.dumps(audit.get("reasons", []), ensure_ascii=False),
                        json.dumps(audit.get("detail", {}), ensure_ascii=False),
                        now,
                        now,
                        now,
                    ),
                )
            elif prev_a["verdict"] == "EXPIRED" or audit_upd_ts > int(prev_a["updated_ts"] or 0):
                conn.execute(
                    """
                    UPDATE audits SET
                        symbol=?, name=?, logo=?, supply=?, verdict='ENTERED', entry_stage='NONE',
                        score=?, safety_score=?, fuel_score=?, price=?, mc=?, liquidity=?, mc_lp_ratio=?,
                        holders=?, bundler_pct=?, top10_pct=?, bot_pct=?, dev_hold_pct=?, vol_5m=?, vol_1h=?,
                        visiting_count=?, smart_wallets=?, kol_wallets=?, transfer_in_cnt=?, transfer_in_pct=?,
                        source_tag=?, timing_status=?, archived=0, signal_price=?, signal_mc=?,
                        peak_price=?, peak_mult=1.0, expired_reason='Sedang aktif di Paper Trade',
                        armed_ts=0, triggered_ts=0, reasons_json=?, detail_json=?, updated_ts=?, quote_ts=?
                    WHERE address=?
                    """,
                    (
                        audit.get("symbol", "?"),
                        audit.get("name", ""),
                        audit.get("logo", ""),
                        float(audit.get("supply", 0)),
                        int(audit.get("score", 0)),
                        int(audit.get("safety_score", 0)),
                        int(audit.get("fuel_score", 0)),
                        raw_price,
                        mc,
                        liq,
                        fresh_ratio,
                        int(audit.get("holders", 0)),
                        float(audit.get("bundler_pct", 0)),
                        float(audit.get("top10_pct", 0)),
                        float(audit.get("bot_pct", 0)),
                        float(audit.get("dev_hold_pct", 0)),
                        float(audit.get("vol_5m", 0)),
                        float(audit.get("vol_1h", 0)),
                        int(audit.get("visiting_count", 0)),
                        int(audit.get("smart_wallets", 0)),
                        int(audit.get("kol_wallets", 0)),
                        int(audit.get("transfer_in_cnt", 0)),
                        float(audit.get("transfer_in_pct", 0)),
                        str(audit.get("source_tag", "")),
                        str(audit.get("timing_status", "VOL_SEPI")),
                        raw_price,
                        mc,
                        raw_price,
                        json.dumps(audit.get("reasons", []), ensure_ascii=False),
                        json.dumps(audit.get("detail", {}), ensure_ascii=False),
                        now,
                        now,
                        addr,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE audits SET
                        verdict='ENTERED', entry_stage='NONE', archived=0,
                        expired_reason='Sedang aktif di Paper Trade', updated_ts=?
                    WHERE address=?
                    """,
                    (now, addr),
                )
            row = conn.execute("SELECT * FROM paper_trades WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _hydrate_paper_row(row) if row else None

    def get_open_paper_trades(self) -> list[dict[str, Any]]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM paper_trades WHERE status = 'OPEN' ORDER BY entry_ts DESC"
            ).fetchall()
        return [_hydrate_paper_row(r) for r in rows]

    def hydrate_paper_rows(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [_hydrate_paper_row(r, hydrate_events=True) for r in rows]

    def list_all_paper_trades(self, limit: Optional[int] = 80, hydrate_events: bool = True) -> list[dict[str, Any]]:
        with self._lock, self._conn() as conn:
            if limit is None:
                rows = conn.execute(
                    "SELECT * FROM paper_trades ORDER BY CASE WHEN status='OPEN' THEN 0 ELSE 1 END, entry_ts DESC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM paper_trades ORDER BY CASE WHEN status='OPEN' THEN 0 ELSE 1 END, entry_ts DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [_hydrate_paper_row(r, hydrate_events=hydrate_events) for r in rows]

    def update_paper_trade_price(
        self,
        trade_id: int,
        price: float,
        mc: float,
        live_liq: Optional[float] = None,
        live_vol_1h: Optional[float] = None,
        settings: Optional[dict[str, Any]] = None,
        sl_min_confirm_sec: float = 0.0,
        allow_tp: bool = True,
        slip_liq: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        if not math.isfinite(price) or price <= 0 or not math.isfinite(mc):
            return None
        now = self._now_ts()
        cfg = settings or {}
        base_slip_pct = max(0.0, float(cfg.get("slippage_pct", 1.5)))
        dyn_slip = bool(cfg.get("dynamic_slippage", True))
        gas_fee = max(0.0, float(cfg.get("gas_fee_usd", 0.35)))
        trail_pct = max(5.0, float(cfg.get("trailing_stop_pct", 18.0))) / 100.0
        post_tp1_bep_pct = float(cfg.get("post_tp1_bep_pct", 3.0))
        post_tp1_trl_mult = max(0.0, float(cfg.get("post_tp1_trailing_mult", 1.55)))
        post_tp1_trl_pct = max(5.0, float(cfg.get("post_tp1_trailing_pct", 16.0))) / 100.0
        lp_drain_pct = max(10.0, float(cfg.get("lp_drain_exit_pct", 40.0))) / 100.0
        time_stop_sec = max(0.5, float(cfg.get("time_stop_hours", 12.0))) * 3600.0
        dead_vol_1h = max(500.0, float(cfg.get("min_watchlist_vol_1h", 3000.0)))
        soft_bep_pct = max(0.0, float(cfg.get("soft_bep_trigger_pct", 20.0)))

        events: list[str] = []
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT * FROM paper_trades WHERE id = ?", (trade_id,)).fetchone()
            if not row or row["status"] != "OPEN":
                self._sl_strikes.pop(trade_id, None)
                self._post_tp1_strikes.pop(trade_id, None)
                return None
            t = dict(row)
            entry_p = t["entry_price"]
            mult = price / entry_p if entry_p > 0 else 1.0
            peak_p = max(t["peak_price"], price) if allow_tp else t["peak_price"]
            peak_m = max(t["peak_mult"], mult) if allow_tp else t["peak_mult"]
            prev_peak_ts = int(t.get("peak_ts") or t.get("entry_ts") or now)
            peak_ts_val = now if (peak_p > float(t.get("peak_price") or 0.0)) else prev_peak_ts
            sl_strike_ts_val = int(t.get("sl_strike_ts") or 0)
            trl_strike_ts_val = int(t.get("trailing_strike_ts") or 0)
            rem = t["remaining_frac"]
            realized = t["realized_usd"]
            fee_usd = float(t.get("fee_usd") or 0.0)
            init_usd = t["initial_usd"]
            sl_price = float(t["sl_price"])
            tp1_hit, tp2_hit, tp3_hit = t["tp1_hit"], t["tp2_hit"], t["tp3_hit"]
            soft_bep_hit = int(t.get("soft_bep_hit") or 0)
            trailing_p = float(t.get("trailing_stop_price") or 0.0)
            entry_liq = float(t.get("entry_liq") or 0.0)
            if slip_liq is not None and math.isfinite(float(slip_liq)) and float(slip_liq) > 0.0:
                eff_liq_slip: Optional[float] = float(slip_liq)
            elif live_liq is not None and math.isfinite(float(live_liq)):
                eff_liq_slip = float(live_liq)
            else:
                eff_liq_slip = entry_liq if entry_liq > 0.0 else None
            status = "OPEN"
            close_ts = None
            close_reason = None

            events_log: list[dict[str, Any]] = []
            raw_ev = t.get("events_json")
            if isinstance(raw_ev, str) and raw_ev.strip():
                try:
                    parsed_ev = json.loads(raw_ev)
                    if isinstance(parsed_ev, list):
                        events_log = [x for x in parsed_ev if isinstance(x, dict)]
                except Exception:
                    events_log = []
            if not events_log:
                events_log = _seed_legacy_events(t, include_exit=False)

            def _sell_mult(sell_frac: float, *, is_panic: bool = False, is_lp_drain: bool = False) -> tuple[float, float]:
                s_usd = init_usd * max(0.0, sell_frac) * mult
                s_slip = compute_effective_slippage(
                    base_slip_pct, s_usd, eff_liq_slip,
                    dynamic=dyn_slip, is_panic=is_panic, is_lp_drain=is_lp_drain,
                )
                return ((price * (1.0 - s_slip)) / entry_p if entry_p > 0 else 1.0), s_slip

            tp1_ratio = (float(t.get("tp1_price") or 0.0) / entry_p) if entry_p > 0 else 1.4
            raw_bep_mult = 1.0 + (post_tp1_bep_pct / 100.0)
            bep_floor_mult = min(raw_bep_mult, max(0.96, tp1_ratio * 0.95)) if tp1_ratio > 1.02 else raw_bep_mult

            # CRITICAL (B-M1): Check Emergency LP-Drain BEFORE booking any TP1/TP2/TP3 profits!
            # Prevents fake TP profits if a token rugs to $0 LP while Jupiter quotes a stale/thin-pool high price.
            if status == "OPEN" and rem > 0 and entry_liq > 0 and live_liq is not None and live_liq <= entry_liq * (1.0 - lp_drain_pct):
                drop_p = max(0.0, (1.0 - float(live_liq) / entry_liq) * 100.0)
                sm_lpd, slip_lpd = _sell_mult(rem, is_panic=True, is_lp_drain=True)
                s_lpd_usd = init_usd * rem * mult * slip_lpd
                realized += init_usd * rem * sm_lpd
                fee_usd += gas_fee
                rem = 0.0
                status = "CLOSED_LP_DRAIN"
                close_ts = now
                close_reason = f"Emergency Exit: LP bocor -{drop_p:.0f}% (${entry_liq:,.0f} -> ${float(live_liq):,.0f}, slip {slip_lpd*100:.1f}%)"
                events.append(close_reason)
                _append_trade_event(events_log, now, "EXIT", price, mult, close_reason, slip_pct=slip_lpd, slip_usd=s_lpd_usd)

            # Single-tick multi-TP cascade shares one gas fee instead of triple-charging gas on one price jump (DM-5)
            tp_fee_charged = False
            if status == "OPEN" and allow_tp and not tp1_hit and price >= t["tp1_price"] and rem > 0:
                sell_frac = min(0.50, rem)
                sm_tp1, slip_tp1 = _sell_mult(sell_frac)
                realized += init_usd * sell_frac * sm_tp1
                if not tp_fee_charged:
                    fee_usd += gas_fee
                    tp_fee_charged = True
                rem = max(0.0, rem - sell_frac)
                tp1_hit = 1
                soft_bep_hit = 1
                sl_price = max(sl_price, entry_p * bep_floor_mult)
                self._sl_strikes.pop(trade_id, None)
                self._post_tp1_strikes.pop(trade_id, None)
                bep_lbl = ((sl_price / entry_p) - 1.0) * 100.0 if entry_p > 0 else (bep_floor_mult - 1.0) * 100.0
                ev_tp1 = f"TP1 tercapai ({mult:.2f}x)! Kunci profit 50% & SL pindah BEP bersih ({bep_lbl:+.1f}%, slip {slip_tp1*100:.1f}%)"
                events.append(ev_tp1)
                _append_trade_event(events_log, now, "TP1", price, mult, ev_tp1, slip_pct=slip_tp1, slip_usd=init_usd * sell_frac * mult * slip_tp1)

            # Soft Breakeven Guard (SSOT trigger + configurable legacy -3% vs Net-True +BEP)
            eff_soft_bep_pct = compute_soft_bep_trigger_pct(soft_bep_pct, tp1_ratio)
            if (
                status == "OPEN"
                and allow_tp
                and not tp1_hit
                and not soft_bep_hit
                and eff_soft_bep_pct > 0.0
                and entry_p > 0
                and mult >= (1.0 + eff_soft_bep_pct / 100.0)
            ):
                sb_mode = str(cfg.get("soft_bep_mode") or "legacy_minus3").strip()
                if sb_mode == "net_plus3":
                    soft_sl = entry_p * bep_floor_mult
                    sb_lbl = f"BEP bersih ({(bep_floor_mult - 1.0)*100:+.1f}%)"
                else:
                    soft_sl = entry_p * 0.97
                    sb_lbl = "-3% dari entry"
                if soft_sl > sl_price:
                    sl_price = soft_sl
                    soft_bep_hit = 1
                    self._sl_strikes.pop(trade_id, None)
                    ev_sb = f"Soft BEP aktif (Live {mult:.2f}x >= +{eff_soft_bep_pct:.0f}%)! SL naik ke {sb_lbl}"
                    events.append(ev_sb)
                    _append_trade_event(events_log, now, "SOFT_BEP", price, mult, ev_sb)

            if status == "OPEN" and allow_tp and not tp2_hit and price >= t["tp2_price"] and rem > 0:
                sell_frac = min(0.25, rem)
                sm_tp2, slip_tp2 = _sell_mult(sell_frac)
                realized += init_usd * sell_frac * sm_tp2
                if not tp_fee_charged:
                    fee_usd += gas_fee
                    tp_fee_charged = True
                rem = max(0.0, rem - sell_frac)
                tp2_hit = 1
                trailing_p = max(trailing_p, sl_price, price * (1.0 - trail_pct))
                ev_tp2 = f"TP2 tercapai ({mult:.2f}x)! Kunci 25% & Trailing Stop -{trail_pct*100:.0f}% aktif (slip {slip_tp2*100:.1f}%)"
                events.append(ev_tp2)
                _append_trade_event(events_log, now, "TP2", price, mult, ev_tp2, slip_pct=slip_tp2, slip_usd=init_usd * sell_frac * mult * slip_tp2)

            if status == "OPEN" and allow_tp and not tp3_hit and price >= t["tp3_price"] and rem > 0:
                sm_tp3, slip_tp3 = _sell_mult(rem)
                s_tp3_usd = init_usd * rem * mult * slip_tp3
                realized += init_usd * rem * sm_tp3
                if not tp_fee_charged:
                    fee_usd += gas_fee
                    tp_fee_charged = True
                rem = 0.0
                tp3_hit = 1
                status = "CLOSED_TP3"
                close_ts = now
                close_reason = f"TP3 MOONBAG ({mult:.2f}x)!"
                events.append(close_reason)
                _append_trade_event(events_log, now, "TP3", price, mult, close_reason, slip_pct=slip_tp3, slip_usd=s_tp3_usd)

            # V4.3+ Trailing Ratchet (SSOT adaptive/legacy trigger + strict live max() monotonic ratchet)
            if allow_tp and tp2_hit and status == "OPEN":
                trailing_p = max(trailing_p, sl_price, price * (1.0 - trail_pct))
            elif allow_tp and tp1_hit and not tp2_hit and status == "OPEN":
                if trailing_p > 0.0:
                    trailing_p = max(trailing_p, sl_price, price * (1.0 - post_tp1_trl_pct))
                elif post_tp1_trl_mult > 0.0:
                    eff_pt1_trig = compute_post_tp1_trailing_trigger(
                        post_tp1_trl_mult, tp1_ratio,
                        adaptive=bool(cfg.get("adaptive_post_tp1_trailing", False)),
                    )
                    if mult >= eff_pt1_trig:
                        trailing_p = max(sl_price, price * (1.0 - post_tp1_trl_pct))
                        ev_pt1 = (
                            f"Trailing pasca-TP1 aktif (Live {mult:.2f}x >= {eff_pt1_trig:.2f}x)! "
                            f"Kawal sisa 50% -{post_tp1_trl_pct*100:.0f}% dari peak"
                        )
                        events.append(ev_pt1)
                        _append_trade_event(events_log, now, "POST_TP1_TRL", price, mult, ev_pt1)

            if status == "OPEN" and rem > 0:
                if (tp1_hit or tp2_hit) and trailing_p > 0 and price <= trailing_p:
                    # Live Anti-Wick confirmation for post-TP1 Trailing Stop when sl_min_confirm_sec > 0 (instant on extreme gap-down <= -8%!)
                    trl_confirmed = True
                    if float(sl_min_confirm_sec) > 0.0 and price > trailing_p * 0.92:
                        now_m = self._now_mono()
                        prev_ps, first_pm = self._post_tp1_strikes.get(trade_id, (0, now_m))
                        if prev_ps == 0 and trl_strike_ts_val > 0:
                            prev_ps = 1
                            first_pm = now_m - max(0.0, float(now - trl_strike_ts_val))
                        p_strikes = prev_ps + 1
                        self._post_tp1_strikes[trade_id] = (p_strikes, first_pm)
                        if trl_strike_ts_val == 0:
                            trl_strike_ts_val = now
                        trl_confirmed = (p_strikes >= 2) and ((now_m - first_pm) >= float(sl_min_confirm_sec))
                    if trl_confirmed:
                        trl_strike_ts_val = 0
                        is_trl_gap = price <= trailing_p * 0.92
                        sm_trl, slip_trl = _sell_mult(rem, is_panic=is_trl_gap)
                        s_trl_usd = init_usd * rem * mult * slip_trl
                        realized += init_usd * rem * sm_trl
                        fee_usd += gas_fee
                        rem = 0.0
                        status = "CLOSED_TRAILING"
                        close_ts = now
                        trl_lbl = "pasca-TP2" if tp2_hit else "pasca-TP1"
                        close_reason = f"Trailing Stop {trl_lbl} terkunci @ {mult:.2f}x (Peak {peak_m:.2f}x, slip {slip_trl*100:.1f}%)"
                        events.append(close_reason)
                        _append_trade_event(events_log, now, "EXIT", price, mult, close_reason, slip_pct=slip_trl, slip_usd=s_trl_usd)
                elif not tp1_hit and price <= sl_price:
                    # V4.2 Anti-Wick 2-Tick + Time-Separated SL Confirmation (instant exit on extreme crash!)
                    if soft_bep_hit:
                        extreme_p = sl_price * 0.92
                    else:
                        extreme_p = max(sl_price * 0.92, entry_p - max(0.0, entry_p - sl_price) * 1.35)
                    now_m = self._now_mono()
                    prev_s, first_m = self._sl_strikes.get(trade_id, (0, now_m))
                    if prev_s == 0 and sl_strike_ts_val > 0:
                        prev_s = 1
                        first_m = now_m - max(0.0, float(now - sl_strike_ts_val))
                    strikes = prev_s + 1
                    self._sl_strikes[trade_id] = (strikes, first_m)
                    if sl_strike_ts_val == 0:
                        sl_strike_ts_val = now
                    sustained = (strikes >= 2) and ((now_m - first_m) >= max(0.0, float(sl_min_confirm_sec)))
                    if price <= extreme_p or sustained:
                        sl_strike_ts_val = 0
                        is_clean_sb = bool(soft_bep_hit and price >= entry_p * 0.92)
                        sm_sl, slip_sl = _sell_mult(rem, is_panic=(not is_clean_sb))
                        s_sl_usd = init_usd * rem * mult * slip_sl
                        realized += init_usd * rem * sm_sl
                        fee_usd += gas_fee
                        rem = 0.0
                        close_ts = now
                        if is_clean_sb:
                            status = "CLOSED_BEP"
                            close_reason = f"Soft BEP melindungi modal ({(mult - 1.0)*100:+.1f}%, Peak {peak_m:.2f}x)"
                        elif soft_bep_hit:
                            status = "CLOSED_SL"
                            close_reason = f"Soft BEP Gap-Down ({(mult - 1.0)*100:+.1f}%, Peak {peak_m:.2f}x, slip {slip_sl*100:.1f}%)"
                        else:
                            status = "CLOSED_SL"
                            close_reason = f"Cut Loss ({(mult - 1.0)*100:.1f}%, slip {slip_sl*100:.1f}%)"
                        events.append(close_reason)
                        _append_trade_event(events_log, now, "EXIT", price, mult, close_reason, slip_pct=slip_sl, slip_usd=s_sl_usd)
                elif tp1_hit and price <= (sl_price if sl_price > 0 else entry_p * 0.96):
                    bep_trig_p = sl_price if sl_price > 0 else entry_p * 0.96
                    bep_confirmed = True
                    if float(sl_min_confirm_sec) > 0.0 and price > bep_trig_p * 0.92:
                        now_m = self._now_mono()
                        prev_ps, first_pm = self._post_tp1_strikes.get(trade_id, (0, now_m))
                        if prev_ps == 0 and trl_strike_ts_val > 0:
                            prev_ps = 1
                            first_pm = now_m - max(0.0, float(now - trl_strike_ts_val))
                        p_strikes = prev_ps + 1
                        self._post_tp1_strikes[trade_id] = (p_strikes, first_pm)
                        if trl_strike_ts_val == 0:
                            trl_strike_ts_val = now
                        bep_confirmed = (p_strikes >= 2) and ((now_m - first_pm) >= float(sl_min_confirm_sec))
                    if bep_confirmed:
                        trl_strike_ts_val = 0
                        is_bep_gap_down = price <= bep_trig_p * 0.92
                        sm_bep, slip_bep = _sell_mult(rem, is_panic=is_bep_gap_down)
                        s_bep_usd = init_usd * rem * mult * slip_bep
                        realized += init_usd * rem * sm_bep
                        fee_usd += gas_fee
                        rem = 0.0
                        status = "CLOSED_BEP"
                        close_ts = now
                        final_net = realized - init_usd - fee_usd
                        if final_net >= 0:
                            close_reason = f"Moonbag ditutup di BEP bersih @ {mult:.2f}x (Profit terjaga pasca TP1)"
                        else:
                            close_reason = f"Moonbag ditutup pasca TP1 @ {mult:.2f}x (Gap-down)"
                        events.append(close_reason)
                        _append_trade_event(events_log, now, "EXIT", price, mult, close_reason, slip_pct=slip_bep, slip_usd=s_bep_usd)
                else:
                    # Price cleanly above SL/Trailing -> reset Anti-Wick strike counters
                    self._sl_strikes.pop(trade_id, None)
                    self._post_tp1_strikes.pop(trade_id, None)
                    sl_strike_ts_val = 0
                    trl_strike_ts_val = 0
                    # V4.2 Smart Time-Stop: 12h closes red/stagnant; 24h closes < +12% or low vol; 36h hard backstop prevents permanent slot locks!
                    age_sec = now - int(t["entry_ts"])
                    if not tp1_hit and age_sec >= time_stop_sec:
                        stagnant_12h = (
                            (mult < 1.0)
                            or (
                                mult < 1.05
                                and (peak_m < 1.15 or live_vol_1h is None or live_vol_1h < dead_vol_1h * 2.0)
                            )
                        )
                        expired_24h = (age_sec >= time_stop_sec * 2.0) and (
                            mult < 1.12 or (live_vol_1h is not None and live_vol_1h < dead_vol_1h * 2.0)
                        )
                        hard_36h = age_sec >= time_stop_sec * 3.0
                        if stagnant_12h or expired_24h or hard_36h:
                            sm_ts, slip_ts = _sell_mult(rem)
                            s_ts_usd = init_usd * rem * mult * slip_ts
                            realized += init_usd * rem * sm_ts
                            fee_usd += gas_fee
                            rem = 0.0
                            status = "CLOSED_TIMESTOP"
                            close_ts = now
                            hrs = int(round(age_sec / 3600.0))
                            lbl_ts = "stagnan" if stagnant_12h else ("lanjutan" if expired_24h else "batas maks")
                            close_reason = f"Time-Stop {hrs}j ({lbl_ts} {(mult - 1.0)*100:+.1f}%, Peak {peak_m:.2f}x)"
                            events.append(close_reason)
                            _append_trade_event(events_log, now, "EXIT", price, mult, close_reason, slip_pct=slip_ts, slip_usd=s_ts_usd)
                    elif tp1_hit:
                        # Post-TP1 moonbag anti-lock backstop (even with active trailing): close dead sideways moonbag at 48h (low vol) or 72h hard cap!
                        moon_dead_48h = (
                            age_sec >= max(48.0 * 3600.0, time_stop_sec * 4.0)
                            and live_vol_1h is not None
                            and live_vol_1h < dead_vol_1h * 2.0
                        )
                        moon_hard_72h = (trailing_p <= 0.0) and (age_sec >= max(72.0 * 3600.0, time_stop_sec * 6.0))
                        moon_hard_96h = age_sec >= max(96.0 * 3600.0, time_stop_sec * 8.0)
                        if moon_dead_48h or moon_hard_72h or moon_hard_96h:
                            sm_ts, slip_ts2 = _sell_mult(rem)
                            s_ts2_usd = init_usd * rem * mult * slip_ts2
                            realized += init_usd * rem * sm_ts
                            fee_usd += gas_fee
                            rem = 0.0
                            status = "CLOSED_TIMESTOP"
                            close_ts = now
                            hrs = int(round(age_sec / 3600.0))
                            close_reason = f"Time-Stop Moonbag {hrs}j (pasca-TP1 {(mult - 1.0)*100:+.1f}%, Peak {peak_m:.2f}x)"
                            events.append(close_reason)
                            _append_trade_event(events_log, now, "EXIT", price, mult, close_reason, slip_pct=slip_ts2, slip_usd=s_ts2_usd)

            if status != "OPEN":
                self._sl_strikes.pop(trade_id, None)
                self._post_tp1_strikes.pop(trade_id, None)
                sl_strike_ts_val = 0
                trl_strike_ts_val = 0

            conn.execute(
                """
                UPDATE paper_trades SET
                    current_price=?, current_mc=?, peak_price=?, peak_mult=?,
                    remaining_frac=?, realized_usd=?, fee_usd=?, sl_price=?, trailing_stop_price=?,
                    tp1_hit=?, tp2_hit=?, tp3_hit=?, soft_bep_hit=?,
                    status=?, close_ts=?, close_reason=?, last_update_ts=?, events_json=?,
                    last_valid_price=?, last_valid_price_ts=?,
                    peak_ts=?, sl_strike_ts=?, trailing_strike_ts=?
                WHERE id=?
                """,
                (
                    price, mc, peak_p, peak_m,
                    rem, realized, round(fee_usd, 4), sl_price, trailing_p,
                    tp1_hit, tp2_hit, tp3_hit, soft_bep_hit,
                    status, close_ts, close_reason, now,
                    json.dumps(events_log, ensure_ascii=False),
                    price, now,
                    peak_ts_val, sl_strike_ts_val, trl_strike_ts_val,
                    trade_id,
                ),
            )
            if peak_p > float(t.get("peak_price") or 0.0):
                conn.execute(
                    """
                    UPDATE audits SET
                        peak_price = MAX(COALESCE(peak_price, 0), ?),
                        peak_mult = MAX(
                            COALESCE(peak_mult, 1.0),
                            CASE WHEN COALESCE(NULLIF(signal_price, 0), price, 0) > 0
                                 THEN ROUND(MAX(COALESCE(peak_price, 0), ?) / COALESCE(NULLIF(signal_price, 0), price), 2)
                                 ELSE ? END
                        ),
                        pre_pump_peak_mult = MAX(
                            COALESCE(pre_pump_peak_mult, 1.0),
                            CASE WHEN COALESCE(NULLIF(discovery_price, 0), price, 0) > 0
                                 THEN ROUND(MAX(COALESCE(peak_price, 0), ?) / COALESCE(NULLIF(discovery_price, 0), price), 2)
                                 ELSE ? END
                        )
                    WHERE address = ?
                    """,
                    (peak_p, peak_p, round(peak_m, 2), peak_p, round(peak_m, 2), t["address"]),
                )
            if status != "OPEN":
                self._mark_audit_closed_tx(conn, t["address"], close_reason or status, now)
            updated = _hydrate_paper_row(conn.execute("SELECT * FROM paper_trades WHERE id = ?", (trade_id,)).fetchone())
            updated["events"] = events
            return updated

    def set_lp_drain_strike_ts(self, trade_id: int, strike_ts: int) -> None:
        with self._lock, self._conn() as conn:
            conn.execute("UPDATE paper_trades SET lp_drain_strike_ts = ? WHERE id = ?", (int(strike_ts), int(trade_id)))

    def wal_checkpoint_passive(self) -> tuple[int, int, int]:
        with self._lock, self._conn() as conn:
            row = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        if not row:
            return (0, 0, 0)
        return (int(row[0] or 0), int(row[1] or 0), int(row[2] or 0))

    def backfill_open_trade_peak(self, trade_id: int, peak_price: float, peak_ts: int) -> None:
        if peak_price <= 0:
            return
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT entry_price, peak_price FROM paper_trades WHERE id = ? AND status = 'OPEN'", (trade_id,)).fetchone()
            if not row or float(peak_price) <= float(row["peak_price"] or 0.0):
                return
            ep = float(row["entry_price"] or 0.0)
            pm = (float(peak_price) / ep) if ep > 0 else 1.0
            conn.execute(
                "UPDATE paper_trades SET peak_price = ?, peak_mult = ?, peak_ts = ? WHERE id = ?",
                (float(peak_price), pm, int(peak_ts), trade_id),
            )

    def close_stale_forced_exit(
        self,
        trade_id: int,
        settings: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        """Atomic Case A/B/C forced Time-Stop accounting exit per V4.3 8 Invariants (never calls with current_price<=0)."""
        now = self._now_ts()
        cfg = settings or {}
        base_slip_pct = max(0.0, float(cfg.get("slippage_pct", 1.5)))
        dyn_slip = bool(cfg.get("dynamic_slippage", True))
        gas_fee = max(0.0, float(cfg.get("gas_fee_usd", 0.35)))
        with self._lock, self._conn() as conn:
            self._sl_strikes.pop(trade_id, None)
            self._post_tp1_strikes.pop(trade_id, None)
            row = conn.execute("SELECT * FROM paper_trades WHERE id = ?", (trade_id,)).fetchone()
            if not row or row["status"] != "OPEN":
                return None
            t = dict(row)
            rem = float(t.get("remaining_frac") or 0.0)
            if rem <= 0.0:
                return None

            entry_p = float(t.get("entry_price") or 0.0)
            entry_mc = float(t.get("entry_mc") or 0.0)
            init_usd = float(t.get("initial_usd") or 0.0)
            prior_realized = float(t.get("realized_usd") or 0.0)
            prior_fee = float(t.get("fee_usd") or 0.0)
            entry_liq = float(t.get("entry_liq") or 0.0)
            eff_liq: Optional[float] = entry_liq if entry_liq > 0.0 else None

            events_log: list[dict[str, Any]] = []
            raw_ev = t.get("events_json")
            if isinstance(raw_ev, str) and raw_ev.strip():
                try:
                    parsed_ev = json.loads(raw_ev)
                    if isinstance(parsed_ev, list):
                        events_log = [x for x in parsed_ev if isinstance(x, dict)]
                except Exception:
                    events_log = []

            lvp_ts = int(t.get("last_valid_price_ts") or 0)
            lvp = float(t.get("last_valid_price") or 0.0)
            cur_p = float(t.get("current_price") or 0.0)

            recovered_lvp = 0.0
            if lvp_ts > 0:
                if math.isfinite(lvp) and lvp > 0.0:
                    recovered_lvp = lvp
                elif math.isfinite(cur_p) and cur_p > 0.0:
                    recovered_lvp = cur_p
                else:
                    for ev in reversed(events_log):
                        if str(ev.get("type") or "").upper() != "ENTRY":
                            ep_ev = float(ev.get("price") or 0.0)
                            if math.isfinite(ep_ev) and ep_ev > 0.0:
                                recovered_lvp = ep_ev
                                break

            if lvp_ts > 0 and recovered_lvp > 0.0:
                p_exit = recovered_lvp
                status = "STALE_PRICE_FORCED_EXIT"
                exit_src = "LAST_VALID_PRICE"
                fallback_reason = ""
                staleness_sec = max(0, now - lvp_ts)
                close_reason = f"Forced Time-Stop Estimasi (Last Valid Price, stale {int(staleness_sec // 3600)}j)"
            elif lvp_ts > 0:
                p_exit = entry_p
                status = "ENTRY_PRICE_FALLBACK"
                exit_src = "ENTRY_PRICE_FALLBACK"
                fallback_reason = "LAST_PRICE_VALUE_UNAVAILABLE"
                staleness_sec = max(0, now - lvp_ts)
                close_reason = "Forced Time-Stop Fallback Akuntansi (LAST_PRICE_VALUE_UNAVAILABLE)"
            else:
                p_exit = entry_p
                status = "ENTRY_PRICE_FALLBACK"
                exit_src = "ENTRY_PRICE_FALLBACK"
                fallback_reason = "NO_VALID_PRICE_RECORDED"
                staleness_sec = max(0, now - int(t.get("entry_ts") or now))
                close_reason = "Forced Time-Stop Fallback Akuntansi (NO_VALID_PRICE_RECORDED)"

            m_exit = (p_exit / entry_p) if entry_p > 0 else 1.0
            s_usd_rem = init_usd * rem * m_exit
            slip_exit = compute_effective_slippage(base_slip_pct, s_usd_rem, eff_liq, dynamic=dyn_slip)
            sell_mult = (p_exit * (1.0 - slip_exit)) / entry_p if entry_p > 0 else (1.0 - slip_exit)
            delta_realized = init_usd * rem * sell_mult
            new_realized = prior_realized + delta_realized
            new_fee_usd = round(prior_fee + gas_fee, 4)
            new_mc = (entry_mc * m_exit) if entry_mc > 0 else 0.0

            if not events_log:
                events_log = _seed_legacy_events(t, include_exit=False)
            _append_trade_event(events_log, now, "EXIT", p_exit, m_exit, close_reason)

            conn.execute(
                """
                UPDATE paper_trades SET
                    current_price=?, current_mc=?,
                    remaining_frac=0.0, realized_usd=?, fee_usd=?,
                    status=?, close_ts=?, close_reason=?, last_update_ts=?, events_json=?,
                    price_staleness_sec=?, is_estimated_exit=1, exit_price_source=?, exit_fallback_reason=?
                WHERE id=?
                """,
                (
                    p_exit, new_mc,
                    new_realized, new_fee_usd,
                    status, now, close_reason, now, json.dumps(events_log, ensure_ascii=False),
                    staleness_sec, exit_src, fallback_reason,
                    trade_id,
                ),
            )
            self._mark_audit_closed_tx(conn, t["address"], close_reason, now)
            return _hydrate_paper_row(conn.execute("SELECT * FROM paper_trades WHERE id = ?", (trade_id,)).fetchone())

    def close_paper_trade_manual(
        self,
        trade_id: int,
        settings: Optional[dict[str, Any]] = None,
        live_liq: Optional[float] = None,
        live_price: Optional[float] = None,
        live_mc: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        now = self._now_ts()
        cfg = settings or {}
        base_slip_pct = max(0.0, float(cfg.get("slippage_pct", 1.5)))
        dyn_slip = bool(cfg.get("dynamic_slippage", True))
        gas_fee = max(0.0, float(cfg.get("gas_fee_usd", 0.35)))
        with self._lock, self._conn() as conn:
            self._sl_strikes.pop(trade_id, None)
            self._post_tp1_strikes.pop(trade_id, None)
            row = conn.execute("SELECT * FROM paper_trades WHERE id = ?", (trade_id,)).fetchone()
            if not row or row["status"] != "OPEN":
                return None
            t = dict(row)
            entry_p = float(t["entry_price"] or 0.0)
            cur_p = (
                float(live_price)
                if (live_price is not None and math.isfinite(float(live_price)) and float(live_price) > 0)
                else float(t["current_price"] or 0.0)
            )
            cur_mc = (
                float(live_mc)
                if (live_mc is not None and math.isfinite(float(live_mc)) and float(live_mc) > 0)
                else (
                    float(t["entry_mc"]) * (cur_p / entry_p)
                    if (entry_p > 0 and float(t.get("entry_mc") or 0) > 0)
                    else float(t.get("current_mc") or 0.0)
                )
            )
            m_now = (cur_p / entry_p) if entry_p > 0 else 1.0
            peak_p = max(float(t.get("peak_price") or 0.0), cur_p)
            peak_m = max(float(t.get("peak_mult") or 1.0), m_now)
            entry_liq_m = float(t.get("entry_liq") or 0.0)
            eff_liq: Optional[float] = float(live_liq) if (live_liq is not None) else (entry_liq_m if entry_liq_m > 0.0 else None)
            s_usd = float(t["initial_usd"]) * float(t["remaining_frac"]) * m_now
            slip_pct = compute_effective_slippage(base_slip_pct, s_usd, eff_liq, dynamic=dyn_slip)
            sell_mult = (cur_p * (1.0 - slip_pct)) / entry_p if entry_p > 0 else 1.0
            realized = t["realized_usd"] + (t["initial_usd"] * t["remaining_frac"] * sell_mult)
            fee_usd = float(t.get("fee_usd") or 0.0) + gas_fee

            events_log: list[dict[str, Any]] = []
            raw_ev = t.get("events_json")
            if isinstance(raw_ev, str) and raw_ev.strip():
                try:
                    parsed_ev = json.loads(raw_ev)
                    if isinstance(parsed_ev, list):
                        events_log = [x for x in parsed_ev if isinstance(x, dict)]
                except Exception:
                    events_log = []
            if not events_log:
                events_log = _seed_legacy_events(t, include_exit=False)
            _append_trade_event(
                events_log, now, "MANUAL", cur_p, m_now,
                f"Ditutup manual @ {m_now:.2f}x (slip {slip_pct*100:.1f}%)",
            )
            conn.execute(
                """
                UPDATE paper_trades SET
                    current_price=?, current_mc=?, peak_price=?, peak_mult=?,
                    remaining_frac=0.0, realized_usd=?, fee_usd=?, status='CLOSED_MANUAL',
                    close_ts=?, close_reason='Ditutup manual', last_update_ts=?, events_json=?
                WHERE id=?
                """,
                (cur_p, cur_mc, peak_p, peak_m, realized, round(fee_usd, 4), now, now, json.dumps(events_log, ensure_ascii=False), trade_id),
            )
            self._mark_audit_closed_tx(conn, t["address"], "Ditutup manual", now)
            return _hydrate_paper_row(conn.execute("SELECT * FROM paper_trades WHERE id = ?", (trade_id,)).fetchone())

    def reset_paper_trades(self) -> None:
        now = self._now_ts()
        with self._lock, self._conn() as conn:
            self._sl_strikes.clear()
            self._post_tp1_strikes.clear()
            conn.execute("DELETE FROM paper_trades")
            for kv_k in ("cb_hwm_equity", "cb_hwm_ts", "daily_loss_utc_date", "cb_streak_resume_ts", "cb_streak_after_id", "cb_audit_log_json"):
                conn.execute("DELETE FROM settings WHERE key = ?", (kv_k,))
            conn.execute(
                """
                UPDATE audits SET
                    verdict='EXPIRED', entry_stage='NONE', armed_ts=0, triggered_ts=0,
                    expired_reason='Paper Trade di-reset', updated_ts=?
                WHERE verdict='ENTERED'
                """,
                (now,),
            )

    def _trade_net_pnl(self, t: dict[str, Any]) -> float:
        mult = t["current_price"] / t["entry_price"] if t["entry_price"] > 0 else 1.0
        rem_val = t["initial_usd"] * t["remaining_frac"] * mult
        fee_usd = float(t.get("fee_usd") or 0.0)
        return (t["realized_usd"] + rem_val) - t["initial_usd"] - fee_usd

    def paper_summary(self, settings: dict[str, Any], trades: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
        trades = self.list_all_paper_trades(limit=None) if trades is None else trades
        start_budget = float(settings.get("paper_starting_budget", 150.0))
        wins = 0
        losses = 0
        open_count = 0
        best_mult = 1.0
        total_fees = 0.0
        total_net_pnl = 0.0
        open_net_pnl = 0.0
        cash_delta = 0.0
        locked_usd = 0.0
        gross_profit = 0.0
        gross_loss = 0.0
        closed_rows: list[tuple[int, int, dict[str, Any], float]] = []

        for t in trades:
            best_mult = max(best_mult, float(t.get("peak_mult") or 1.0))
            fee_usd = float(t.get("fee_usd") or 0.0)
            total_fees += fee_usd
            net_pnl = self._trade_net_pnl(t)
            total_net_pnl += net_pnl
            cash_delta += float(t.get("realized_usd") or 0) - float(t.get("initial_usd") or 0) - fee_usd
            if t["status"] == "OPEN":
                open_count += 1
                open_net_pnl += net_pnl
                mult = t["current_price"] / t["entry_price"] if t["entry_price"] > 0 else 1.0
                locked_usd += float(t["initial_usd"]) * float(t["remaining_frac"]) * mult
            else:
                if net_pnl >= 0.0:
                    wins += 1
                    gross_profit += net_pnl
                else:
                    losses += 1
                    gross_loss += abs(net_pnl)
                ts_key = int(t.get("close_ts") or t.get("entry_ts") or 0)
                closed_rows.append((ts_key, int(t.get("id") or 0), t, net_pnl))

        closed_rows.sort(key=lambda x: (x[0], x[1]))
        first_ts = min((int(t.get("entry_ts") or 0) for t in trades if t.get("entry_ts")), default=self._now_ts())
        running_eq = start_budget
        peak_eq = start_budget
        max_dd_pct = 0.0
        max_dd_usd = 0.0
        equity_curve: list[dict[str, Any]] = [{
            "idx": 0,
            "id": 0,
            "ts": first_ts,
            "symbol": "MODAL",
            "status": "START",
            "equity": round(start_budget, 2),
            "pnl": 0.0,
            "dd_pct": 0.0,
        }]
        for idx, (ts_k, tid, t, pnl) in enumerate(closed_rows, start=1):
            running_eq += pnl
            if running_eq > peak_eq:
                peak_eq = running_eq
            dd_usd = max(0.0, peak_eq - running_eq)
            dd_pct = min(100.0, (dd_usd / peak_eq * 100.0)) if peak_eq > 0 else 0.0
            if dd_pct > max_dd_pct:
                max_dd_pct = dd_pct
            if dd_usd > max_dd_usd:
                max_dd_usd = dd_usd
            equity_curve.append({
                "idx": idx,
                "id": tid,
                "ts": ts_k,
                "symbol": str(t.get("symbol") or "?"),
                "status": str(t.get("status") or ""),
                "equity": round(running_eq, 2),
                "pnl": round(pnl, 2),
                "dd_pct": round(dd_pct, 1),
            })

        closed_peak_eq = peak_eq
        closed_max_dd_pct = round(max_dd_pct, 1)
        closed_max_dd_usd = round(max_dd_usd, 2)
        live_eq = start_budget + total_net_pnl
        if open_count > 0:
            live_peak = max(peak_eq, live_eq)
            live_dd_usd = max(0.0, live_peak - live_eq)
            live_dd_pct = min(100.0, (live_dd_usd / live_peak * 100.0)) if live_peak > 0 else 0.0
            if live_dd_pct > max_dd_pct:
                max_dd_pct = live_dd_pct
            if live_dd_usd > max_dd_usd:
                max_dd_usd = live_dd_usd
            equity_curve.append({
                "idx": len(closed_rows) + 1,
                "id": 0,
                "ts": self._now_ts(),
                "symbol": f"LIVE ({open_count})",
                "status": "OPEN",
                "equity": round(live_eq, 2),
                "pnl": round(open_net_pnl, 2),
                "dd_pct": round(live_dd_pct, 1),
            })

        # Downsample very long equity histories (>120 pts) while preserving START, global peak, max-DD trough, recent 40 & LIVE (Audit Fix #8)
        if len(equity_curve) > 120:
            n_ec = len(equity_curve)
            keep: set[int] = {0, n_ec - 1}
            for k_i in range(max(0, n_ec - 41), n_ec):
                keep.add(k_i)
            pk_i = max(range(n_ec), key=lambda i: equity_curve[i]["equity"])
            dd_i = max(range(n_ec), key=lambda i: equity_curve[i]["dd_pct"])
            keep.add(pk_i)
            keep.add(dd_i)
            rem_slots = max(10, 120 - len(keep))
            body_end = max(1, n_ec - 41)
            step = max(1.0, body_end / float(rem_slots))
            pos = 1.0
            while int(pos) < body_end:
                keep.add(int(pos))
                pos += step
            equity_curve = [equity_curve[i] for i in sorted(keep)]

        closed_total = wins + losses
        pf_inf = bool(closed_total > 0 and gross_loss <= 1e-9 and gross_profit > 0.0)
        if closed_total == 0:
            profit_factor: Optional[float] = None
        elif pf_inf:
            profit_factor = 99.9
        elif gross_loss > 0.0:
            profit_factor = min(99.9, round(gross_profit / gross_loss, 2))
        else:
            profit_factor = 0.0

        raw_avg_win = (gross_profit / wins) if wins > 0 else 0.0
        raw_avg_loss = (gross_loss / losses) if losses > 0 else 0.0
        avg_win = round(raw_avg_win, 2)
        avg_loss = round(raw_avg_loss, 2)
        payoff_inf = bool(wins > 0 and raw_avg_win > 0.0 and raw_avg_loss <= 1e-9)
        if closed_total == 0:
            payoff_ratio: Optional[float] = None
        elif payoff_inf:
            payoff_ratio = 99.9
        elif raw_avg_loss > 1e-9:
            payoff_ratio = min(99.9, round(raw_avg_win / raw_avg_loss, 2))
        else:
            payoff_ratio = 0.0
        expectancy = round((gross_profit - gross_loss) / closed_total, 2) if closed_total > 0 else 0.0

        max_dd_pct_r = round(max_dd_pct, 1)
        min_req_trades = 30
        target_pf = 1.4
        max_dd_lim = 25.0
        trades_ok = closed_total >= min_req_trades
        pf_ok = bool(pf_inf or (profit_factor is not None and profit_factor >= target_pf))
        dd_ok = max_dd_pct_r <= max_dd_lim
        pnl_ok = (gross_profit - gross_loss) > 0.0
        if trades_ok and pf_ok and dd_ok and pnl_ok:
            r_status = "READY"
            r_label = "SIAP LIVE"
            r_note = f"Lulus uji {closed_total} trade · PF {('∞' if pf_inf else f'{profit_factor:.2f}')} · Max DD -{max_dd_pct_r:.1f}%."
        elif not trades_ok:
            r_status = "SOAK_TEST"
            r_label = f"SOAK TEST ({closed_total}/{min_req_trades})"
            r_note = f"Butuh {min_req_trades - closed_total} closed trade lagi untuk sampel statistik yang valid."
        else:
            r_status = "NEEDS_TUNE"
            r_label = "PERLU KALIBRASI"
            fails = []
            if not pf_ok:
                fails.append(f"PF < {target_pf:.1f}")
            if not dd_ok:
                fails.append(f"Max DD > {max_dd_lim:.0f}%")
            if not pnl_ok:
                fails.append("Closed PnL belum positif")
            r_note = "Belum memenuhi syarat live: " + ", ".join(fails) + "."

        return {
            "starting_budget": start_budget,
            "current_equity": round(live_eq, 2),
            "closed_peak_equity": round(closed_peak_eq, 2),
            "available_cash": round(max(0.0, start_budget + cash_delta), 2),
            "locked_usd": round(locked_usd, 2),
            "net_pnl_usd": round(total_net_pnl, 2),
            "closed_net_pnl_usd": round(total_net_pnl - open_net_pnl, 4),
            "net_pnl_pct": round((total_net_pnl / start_budget) * 100, 1) if start_budget > 0 else 0.0,
            "total_fees_usd": round(total_fees, 2),
            "open_count": open_count,
            "closed_count": closed_total,
            "normal_closed_count": sum(1 for _, _, tt, _ in closed_rows if tt.get("status") not in ("STALE_PRICE_FORCED_EXIT", "ENTRY_PRICE_FALLBACK")),
            "normal_closed_net_pnl_usd": round(sum(pnl for _, _, tt, pnl in closed_rows if tt.get("status") not in ("STALE_PRICE_FORCED_EXIT", "ENTRY_PRICE_FALLBACK")), 6),
            "stale_forced_exit_count": sum(1 for _, _, tt, _ in closed_rows if tt.get("status") == "STALE_PRICE_FORCED_EXIT"),
            "stale_forced_exit_net_pnl_usd": round(sum(pnl for _, _, tt, pnl in closed_rows if tt.get("status") == "STALE_PRICE_FORCED_EXIT"), 6),
            "entry_fallback_exit_count": sum(1 for _, _, tt, _ in closed_rows if tt.get("status") == "ENTRY_PRICE_FALLBACK"),
            "entry_fallback_exit_net_pnl_usd": round(sum(pnl for _, _, tt, pnl in closed_rows if tt.get("status") == "ENTRY_PRICE_FALLBACK"), 6),
            "fer_numerator": sum(1 for _, _, tt, pnl in closed_rows if tt.get("status") == "CLOSED_LP_DRAIN" or (float(tt.get("peak_mult") or 1.0) < 1.05 and pnl < 0.0)),
            "fer_denominator": closed_total,
            "fer_pct": round((sum(1 for _, _, tt, pnl in closed_rows if tt.get("status") == "CLOSED_LP_DRAIN" or (float(tt.get("peak_mult") or 1.0) < 1.05 and pnl < 0.0)) * 100.0 / closed_total), 2) if closed_total > 0 else 0.0,
            "circuit_breaker": self.get_circuit_breaker_state(settings),
            "wins": wins,
            "losses": losses,
            "win_rate_pct": round((wins / closed_total) * 100, 1) if closed_total > 0 else 0.0,
            "best_mult": round(best_mult, 2),
            "gross_profit_usd": round(gross_profit, 2),
            "gross_loss_usd": round(gross_loss, 2),
            "profit_factor": profit_factor,
            "profit_factor_infinite": pf_inf,
            "avg_win_usd": avg_win,
            "avg_loss_usd": avg_loss,
            "payoff_ratio": payoff_ratio,
            "payoff_infinite": payoff_inf,
            "expectancy_usd": expectancy,
            "max_drawdown_pct": max_dd_pct_r,
            "max_drawdown_usd": round(max_dd_usd, 2),
            "closed_max_drawdown_pct": closed_max_dd_pct,
            "closed_max_drawdown_usd": closed_max_dd_usd,
            "equity_curve": equity_curve,
            "live_readiness": {
                "status": r_status,
                "label": r_label,
                "note": r_note,
                "min_trades": min_req_trades,
                "target_pf": target_pf,
                "max_dd_limit": max_dd_lim,
                "trades_ok": trades_ok,
                "pf_ok": pf_ok,
                "dd_ok": dd_ok,
                "pnl_ok": pnl_ok,
            },
        }

    def paper_analytics(self, trades: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
        trades = self.list_all_paper_trades(limit=None) if trades is None else trades
        by_src: dict[str, dict[str, Any]] = {}
        by_score: dict[str, dict[str, Any]] = {
            "85+": {"tier": "85+", "total": 0, "open": 0, "wins": 0, "losses": 0, "net_pnl": 0.0, "unrealized_pnl": 0.0},
            "75-84": {"tier": "75-84", "total": 0, "open": 0, "wins": 0, "losses": 0, "net_pnl": 0.0, "unrealized_pnl": 0.0},
            "<75": {"tier": "<75", "total": 0, "open": 0, "wins": 0, "losses": 0, "net_pnl": 0.0, "unrealized_pnl": 0.0},
        }
        by_mc: dict[str, dict[str, Any]] = {
            "$250K-$1M": {"tier": "$250K-$1M", "total": 0, "open": 0, "wins": 0, "losses": 0, "net_pnl": 0.0, "unrealized_pnl": 0.0, "best_mult": 1.0},
            "$1M-$5M": {"tier": "$1M-$5M", "total": 0, "open": 0, "wins": 0, "losses": 0, "net_pnl": 0.0, "unrealized_pnl": 0.0, "best_mult": 1.0},
            "$5M+": {"tier": "$5M+", "total": 0, "open": 0, "wins": 0, "losses": 0, "net_pnl": 0.0, "unrealized_pnl": 0.0, "best_mult": 1.0},
        }
        exit_labels = {
            "CLOSED_TP3": "TP3 / Moonbag",
            "CLOSED_TRAILING": "Trailing Stop",
            "CLOSED_BEP": "BEP / Soft BEP",
            "CLOSED_SL": "Cut Loss (SL)",
            "CLOSED_TIMESTOP": "Time-Stop",
            "STALE_PRICE_FORCED_EXIT": "Stale Exit (Estimasi)",
            "ENTRY_PRICE_FALLBACK": "Fallback Entry (Estimasi)",
            "CLOSED_LP_DRAIN": "LP Drain",
            "CLOSED_MANUAL": "Tutup Manual",
        }
        exits: dict[str, int] = {}
        exit_pnl: dict[str, float] = {}

        for t in trades:
            pnl = self._trade_net_pnl(t)
            pk = float(t.get("peak_mult") or 1.0)
            src = _source_bucket(t.get("source_tag", ""))
            b = by_src.setdefault(src, {"source": src, "total": 0, "open": 0, "wins": 0, "losses": 0, "net_pnl": 0.0, "unrealized_pnl": 0.0, "best_mult": 1.0})
            b["total"] += 1
            b["best_mult"] = max(b["best_mult"], pk)

            sc = int(t.get("entry_score") or 0)
            tk = "85+" if sc >= 85 else ("75-84" if sc >= 75 else "<75")
            by_score[tk]["total"] += 1

            emc = float(t.get("entry_mc") or 0.0)
            mk = "$5M+" if emc >= 5_000_000.0 else ("$1M-$5M" if emc >= 1_000_000.0 else "$250K-$1M")
            by_mc[mk]["total"] += 1
            by_mc[mk]["best_mult"] = max(by_mc[mk]["best_mult"], pk)

            st = t["status"]
            if st == "OPEN":
                b["open"] += 1
                b["unrealized_pnl"] += pnl
                by_score[tk]["open"] += 1
                by_score[tk]["unrealized_pnl"] += pnl
                by_mc[mk]["open"] += 1
                by_mc[mk]["unrealized_pnl"] += pnl
            else:
                b["net_pnl"] += pnl
                by_score[tk]["net_pnl"] += pnl
                by_mc[mk]["net_pnl"] += pnl
                exits[st] = exits.get(st, 0) + 1
                exit_pnl[st] = exit_pnl.get(st, 0.0) + pnl
                if pnl >= 0.0:
                    b["wins"] += 1
                    by_score[tk]["wins"] += 1
                    by_mc[mk]["wins"] += 1
                else:
                    b["losses"] += 1
                    by_score[tk]["losses"] += 1
                    by_mc[mk]["losses"] += 1

        src_list = []
        for b in by_src.values():
            cl = b["wins"] + b["losses"]
            src_list.append({
                "source": b["source"],
                "total": b["total"],
                "open": b["open"],
                "wins": b["wins"],
                "losses": b["losses"],
                "win_rate_pct": round((b["wins"] / cl) * 100.0, 1) if cl > 0 else 0.0,
                "net_pnl_usd": round(b["net_pnl"], 2),
                "unrealized_pnl_usd": round(b["unrealized_pnl"], 2),
                "total_net_pnl_usd": round(b["net_pnl"] + b["unrealized_pnl"], 2),
                "best_mult": round(b["best_mult"], 2),
            })
        src_list.sort(key=lambda x: (-x["net_pnl_usd"], -x["total"]))

        score_list = []
        for tk in ("85+", "75-84", "<75"):
            v = by_score[tk]
            cl = v["wins"] + v["losses"]
            score_list.append({
                "tier": tk,
                "total": v["total"],
                "open": v["open"],
                "wins": v["wins"],
                "losses": v["losses"],
                "win_rate_pct": round((v["wins"] / cl) * 100.0, 1) if cl > 0 else 0.0,
                "net_pnl_usd": round(v["net_pnl"], 2),
                "unrealized_pnl_usd": round(v["unrealized_pnl"], 2),
                "total_net_pnl_usd": round(v["net_pnl"] + v["unrealized_pnl"], 2),
            })

        mc_list = []
        for mk in ("$250K-$1M", "$1M-$5M", "$5M+"):
            v = by_mc[mk]
            cl = v["wins"] + v["losses"]
            mc_list.append({
                "tier": mk,
                "total": v["total"],
                "open": v["open"],
                "wins": v["wins"],
                "losses": v["losses"],
                "win_rate_pct": round((v["wins"] / cl) * 100.0, 1) if cl > 0 else 0.0,
                "net_pnl_usd": round(v["net_pnl"], 2),
                "unrealized_pnl_usd": round(v["unrealized_pnl"], 2),
                "total_net_pnl_usd": round(v["net_pnl"] + v["unrealized_pnl"], 2),
                "best_mult": round(v["best_mult"], 2),
            })

        exit_breakdown: list[dict[str, Any]] = []
        for st_key, cnt in exits.items():
            exit_breakdown.append({
                "status": st_key,
                "label": exit_labels.get(st_key, st_key),
                "count": cnt,
                "net_pnl_usd": round(exit_pnl.get(st_key, 0.0), 2),
            })
        exit_breakdown.sort(key=lambda x: (-x["count"], x["label"]))

        return {
            "by_source": src_list,
            "by_score": score_list,
            "by_mc_tier": mc_list,
            "exit_breakdown": exit_breakdown,
            "exits": exits,
            "total_trades": len(trades),
        }

    def compute_fer(self) -> dict[str, Any]:
        """Canonical SQL False Entry Rate (FER) matching db._trade_net_pnl(t) with COUNT(DISTINCT id)."""
        with self._lock, self._conn() as conn:
            row = conn.execute(
                """
                WITH canonical_closed AS (
                  SELECT
                    id,
                    status,
                    peak_mult,
                    (
                      realized_usd + (
                        initial_usd * remaining_frac *
                        (CASE WHEN entry_price > 0 THEN current_price / entry_price ELSE 1.0 END)
                      )
                    ) - initial_usd - COALESCE(fee_usd, 0.0) AS canonical_net_pnl
                  FROM paper_trades
                  WHERE status != 'OPEN'
                )
                SELECT
                  COUNT(DISTINCT CASE
                    WHEN status = 'CLOSED_LP_DRAIN'
                      OR (peak_mult < 1.05 AND canonical_net_pnl < 0.0)
                    THEN id
                  END) AS fer_numerator,
                  COUNT(DISTINCT id) AS closed_denominator,
                  ROUND(
                    COUNT(DISTINCT CASE
                      WHEN status = 'CLOSED_LP_DRAIN'
                        OR (peak_mult < 1.05 AND canonical_net_pnl < 0.0)
                      THEN id
                    END) * 100.0 / NULLIF(COUNT(DISTINCT id), 0),
                    2
                  ) AS fer_pct
                FROM canonical_closed
                """
            ).fetchone()
        return {
            "numerator": int(row["fer_numerator"] or 0),
            "denominator": int(row["closed_denominator"] or 0),
            "fer_pct": float(row["fer_pct"] or 0.0),
        }
