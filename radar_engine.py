"""DNSBP Terminal V4.3.4 — Pure Mid-Cap Solana Swing Radar Engine:
- 100% Mid-Cap Swing ($250K-$15M): Trending 6h/24h + Hot-Searches 1h/6h/24h + Smart Money/KOL + DexScreener Mid-Cap + CT Alpha
- Zero-Junk DB + Anti-Duplicate Entry Siap <-> Paper <-> Riwayat Lifecycle
- V4.3.4 Brain, Timing & Exit Intelligence: Support/Resistance Guards + Dynamic Support SL + Adaptive TP by MC + Soft BEP + Smart Time-Stop + 2-Tick Anti-Wick SL + Equal-Risk Sizing + Smart Watchlist Retention + Free 15m Reversal Detector + CT Alpha Pin Immunity
- 2.5s Free Real-Time Jupiter v3 + 6s DexScreener + GeckoTerminal 15m/5m
- Compact RAM-only SSE Delta Snapshot (~3 KB) & 429 Circuit Breaker
"""

from concurrent.futures import ThreadPoolExecutor
import heapq
import logging
import math
import os
import threading
import time
from collections import deque
from typing import Any, Optional

from alerts import format_scout_message, send_alerts
from auditor import (
    MODE_MIDCAP,
    analyze_kline_15m,
    analyze_kline_5m,
    analyze_top15_holders,
    detect_velocity_spike,
    evaluate_deep_audit,
    evaluate_kill_switches,
    evaluate_sniper_trigger,
    ffloat,
    fint,
    max_mc_lp_for,
    passes_volume_gate,
    pct_val,
    quick_screen_candidate,
)
from db import RadarDB, paper_entry_block_reason
from gmgn_client import GmgnClient
from live_prices import LivePriceFeed
from narrative import evaluate_narrative, matches_ct_watchlist, parse_ct_watchlist
from net_utils import APP_VERSION, is_valid_sol_address
from solana_rpc import SolanaRpcPreChecker

logger = logging.getLogger("dnsbp.engine")

SKIP_BASE_TOKENS = {
    "So11111111111111111111111111111111111111112",
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
    "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh",
    "cbLTC4T5NpzSUtQ7ekgEMZGaUPVJY1ko6BUikqa4gGf",
    "ANTBTZQ1EUuTxUs3tfeampxdqTWPHmwyJmcWj4xoAyNe",
}

_HOT_INTERVALS = ("1h", "6h", "24h")
_TREND_INTERVALS_V21 = ("1h", "6h", "1h", "24h")
_DEXS_DISC_ENDPOINTS = (
    ("https://api.dexscreener.com/token-boosts/latest/v1", "dexs:latest"),
    ("https://api.dexscreener.com/token-profiles/latest/v1", "dexs:profile"),
    ("https://api.dexscreener.com/token-boosts/top/v1", "dexs:midcap"),
)


def _dexs_fresh(live: Optional[dict[str, Any]], max_age_sec: int = 180) -> bool:
    """Verify DexScreener-sourced fields in live snapshot are genuinely fresh (not stale behind 2.5s Jupiter ts)."""
    if not isinstance(live, dict) or not live:
        return False
    dts = fint(live.get("dexs_ts"))
    if dts > 0:
        return (int(time.time()) - dts) <= max_age_sec
    if str(live.get("source") or "") == "Jupiter":
        return False
    ts = fint(live.get("ts"))
    return (ts == 0) or ((int(time.time()) - ts) <= max_age_sec)


class RadarEngine:
    def __init__(self, db: RadarDB, client: GmgnClient):
        self.db = db
        self.client = client
        self.price_feed = LivePriceFeed()
        self.rpc_checker = SolanaRpcPreChecker()
        self._io_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="dnsbp-io")
        self._web_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="dnsbp-web")
        self._stop_evt = threading.Event()
        self._wake_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._price_thread: Optional[threading.Thread] = None
        self._watchdog_thread: Optional[threading.Thread] = None
        self._last_wal_ckpt_at: float = 0.0
        self._state_lock = threading.Lock()
        self._queue_lock = threading.Lock()
        self._sniper_running = False
        self._reversal_running = False
        self._lp_drain_strikes: dict[int, tuple[int, int]] = {}
        self._watch_grace_used: dict[str, int] = {}
        self._peak_cache: dict[str, float] = {}
        self._peak_gen: dict[str, int] = {}
        self._started_at: float = time.monotonic()
        self._error_count: int = 0
        self._thread_restarts: int = 0

        # Live runtime state
        self.running = False
        self.paused = False
        self.alert_seq = 0
        self.state_rev = 1
        self.last_alert: Optional[dict[str, Any]] = None
        self.trending_midcap: list[dict[str, Any]] = []
        self.logs: deque[dict[str, Any]] = deque(maxlen=100)
        self.last_scan_ts: int = 0
        self.scan_count: int = 0
        self._focus_ca: str = ""
        self._focus_ts: float = 0.0
        self._radar_hb: float = 0.0
        self._price_hb: float = 0.0

        # Scheduling timestamps (monotonic — initialized to -1e9 so freshly booted OS/VPS runs immediately!)
        self._last_midcap_tr_at = -1e9
        self._midcap_tr_toggle = False
        self._midcap_tr_idx = 0
        self._last_hot_at = -1e9
        self._hot_idx = 0
        self._last_sm_at = -1e9
        self._last_kol_at = -1e9
        self._last_dexs_disc_at = -1e9
        self._dexs_feed_idx = 0
        self._last_sniper_at = -1e9
        self._last_reversal_at = -1e9
        self._last_lifecycle_at = -1e9
        self._last_cleanup_at = -1e9
        self._last_manual_scan_at = -1e9

        # Priority Queue (max-heap via negative priority) + Confluence tracking under _queue_lock
        self._audit_heap: list[tuple[float, int, str, str]] = []
        self._heap_seq: int = 0
        self._queued_seq: dict[str, int] = {}
        self._queued_prio: dict[str, float] = {}
        self._queued_tag: dict[str, str] = {}
        self._candidate_sources: dict[str, set[str]] = {}
        self._audited_ts: dict[str, float] = {}
        self._watch_passive_until: dict[str, float] = {}
        self._wakeup_hist: dict[str, tuple[float, int]] = {}
        self._reversal_checked_at: dict[str, float] = {}
        self._audit_cooldown_sec = 480.0
        self._kline_cache: dict[str, tuple[float, float, dict[str, Any]]] = {}

        # Protected by self._state_lock
        self._manual_cache: dict[str, dict[str, Any]] = {}
        self._supply_map: dict[str, float] = {}
        self._session_filtered: int = 0
        self._active_tracked: set[str] = set()

    def _bump_state_rev(self) -> None:
        with self._state_lock:
            self.state_rev += 1

    def clear_lp_drain_strike(self, trade_id: Optional[int]) -> None:
        with self._state_lock:
            if trade_id is None:
                self._lp_drain_strikes.clear()
            else:
                self._lp_drain_strikes.pop(int(trade_id), None)

    def clear_peak_cache(self, address: str) -> None:
        with self._state_lock:
            self._peak_cache.pop(address, None)
            self._peak_gen[address] = self._peak_gen.get(address, 0) + 1

    def _get_watchlist_prioritized(
        self, settings: dict[str, Any], limit: int = 60, preloaded: Optional[list[dict[str, Any]]] = None
    ) -> list[dict[str, Any]]:
        """Keep CT Alpha pinned tokens prioritized ahead of active Watchlist cap so they never get evicted."""
        all_w = preloaded if preloaded is not None else self.db.list_audits("WATCHLIST", limit=max(limit, 120))
        ct_set = parse_ct_watchlist(str(settings.get("ct_alpha_watchlist") or ""))
        if not ct_set or len(all_w) <= limit:
            return all_w[:limit]
        pinned: list[dict[str, Any]] = []
        rest: list[dict[str, Any]] = []
        for a in all_w:
            if matches_ct_watchlist(ct_set, a.get("address", ""), a.get("symbol", "")):
                pinned.append(a)
            else:
                rest.append(a)
        return (pinned + rest)[:limit]

    def log(self, level: str, msg: str) -> None:
        entry = {"ts": int(time.time()), "level": level, "msg": msg}
        with self._state_lock:
            self.logs.appendleft(entry)
            self.state_rev += 1
        lvl_s = (level or "info").lower()
        if lvl_s in ("err", "error"):
            logger.error("%s", msg)
        elif lvl_s in ("warn", "warning"):
            logger.warning("%s", msg)
        else:
            logger.info("[%s] %s", lvl_s, msg)

    def bump_state_rev(self) -> None:
        self._bump_state_rev()

    def get_state_rev(self) -> int:
        with self._state_lock:
            return self.state_rev

    def is_stopping(self) -> bool:
        return self._stop_evt.is_set()

    def set_focus(self, address: str) -> None:
        ca = (address or "").strip()
        if not ca:
            with self._state_lock:
                self._focus_ca = ""
                self._focus_ts = 0.0
            return
        if is_valid_sol_address(ca):
            with self._state_lock:
                self._focus_ca = ca
                self._focus_ts = time.monotonic()

    def _put_kline_cache(self, key: str, ttl: float, obj: dict[str, Any]) -> None:
        now_m = time.monotonic()
        with self._queue_lock:
            if len(self._kline_cache) >= 150:
                self._kline_cache = {k: v for k, v in self._kline_cache.items() if (now_m - v[0]) < v[1]}
                if len(self._kline_cache) >= 150:
                    for k in list(self._kline_cache.keys())[:40]:
                        self._kline_cache.pop(k, None)
            self._kline_cache[key] = (now_m, ttl, obj)

    def _send_alert_async(self, settings: dict[str, Any], message: str) -> None:
        if not ((settings.get("telegram_bot_token") and settings.get("telegram_chat_id")) or settings.get("discord_webhook_url")):
            return
        cfg = dict(settings)

        def _worker() -> None:
            try:
                res = send_alerts(cfg, message)
                for ch, r in res.items():
                    self.log("info" if r["ok"] else "warn", f"Webhook {ch}: {r['info']}")
            except Exception as exc:
                self.log("warn", f"Webhook async err: {exc}")

        threading.Thread(target=_worker, name="alert-dispatch", daemon=True).start()

    def _mark_audited(self, addr: str, now_m: float) -> None:
        with self._queue_lock:
            if len(self._audited_ts) > 600:
                cutoff = min(now_m, time.monotonic()) - self._audit_cooldown_sec
                self._audited_ts = {k: v for k, v in self._audited_ts.items() if v >= cutoff}
            self._audited_ts[addr] = now_m

    def _mark_watch_passive(self, addr: str, cooldown_sec: float = 1800.0) -> None:
        now_m = time.monotonic()
        with self._queue_lock:
            if len(self._watch_passive_until) > 600:
                self._watch_passive_until = {k: v for k, v in self._watch_passive_until.items() if v > now_m}
            self._watch_passive_until[addr] = now_m + max(0.0, float(cooldown_sec))

    def _apply_reject_cooldown(self, addr: str, reasons: list[str]) -> None:
        """Extend _audited_ts cooldown after hard structural rejects or dead volume to save GMGN quota."""
        joined = " | ".join(str(r or "") for r in reasons).lower()
        target_cd = 0.0
        if any(k in joined for k in (
            "mass-deployer", "rug_ratio", "bundler", "top 10", "x hapus", "x ganti nama",
            "bot ", "is_show_alert", "show_alert", "peringatan keamanan", "flag keamanan",
            "honeypot", "mint", "freeze", "lp tidak terkunci", "lp tidak",
            "dompet pribadi", "dev masih pegang", "tax tinggi", "pola dbc", "vault/lp", "#1/vault", "transfer_in",
        )):
            target_cd = 3600.0
        elif any(k in joined for k in ("volume 1j mati", "volume 1j terlalu mati", "lp terlalu tipis", "rasio mc/lp")):
            target_cd = 1800.0
        if target_cd > self._audit_cooldown_sec:
            extra = target_cd - self._audit_cooldown_sec
            self._mark_audited(addr, time.monotonic() + extra)

    def start(self) -> None:
        with self._state_lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop_evt.clear()
            self.running = True
            self._started_at = time.monotonic()
            now_m = self._started_at
            self._radar_hb = now_m
            self._price_hb = now_m
            self._thread = threading.Thread(target=self._loop, name="radar-loop", daemon=True)
            self._price_thread = threading.Thread(target=self._price_loop, name="live-price-loop", daemon=True)
            self._watchdog_thread = threading.Thread(target=self._watchdog_loop, name="watchdog-loop", daemon=True)
            self._thread.start()
            self._price_thread.start()
            self._watchdog_thread.start()
        self.backfill_open_peaks()
        cfg = self.db.get_settings()
        self.log(
            "info",
            f"DNSBP Terminal V{APP_VERSION} aktif (Pure Mid-Cap ${cfg['mc_min']:,.0f}-${cfg['mc_max']:,.0f}) — Post-TP1 BEP/Trailing + Dynamic Slippage + Equity Analytics.",
        )

    def backfill_open_peaks(self) -> int:
        """Best-effort 1x 5m OHLCV peak backfill for OPEN positions across restarts (never auto-triggers SL!)."""
        updated_cnt = 0
        try:
            opens = self.db.get_open_paper_trades()
            for t in opens[:4]:
                addr = t.get("address") or ""
                live = self.price_feed.get(addr) or {}
                pool = live.get("pair_address") or ((self.db.get_audit(addr) or {}).get("detail") or {}).get("pool_address") or ""
                if not pool:
                    continue
                candles = self.price_feed.fetch_ohlcv_5m(pool, limit=18)
                if not candles:
                    continue
                e_ts = fint(t.get("entry_ts"))
                max_hi = 0.0
                max_ts = 0
                for c in candles:
                    if fint(c.get("ts")) >= e_ts and ffloat(c.get("high")) > max_hi:
                        max_hi = ffloat(c.get("high"))
                        max_ts = fint(c.get("ts"))
                if max_hi > float(t.get("peak_price") or 0.0):
                    self.db.backfill_open_trade_peak(int(t["id"]), max_hi, max_ts or int(time.time()))
                    updated_cnt += 1
        except Exception:
            pass
        return updated_cnt

    def _watchdog_loop(self) -> None:
        while not self._stop_evt.is_set():
            self._stop_evt.wait(timeout=15.0)
            if self._stop_evt.is_set():
                break
            try:
                self.ensure_threads_alive()
                now_m = time.monotonic()
                if (now_m - self._last_wal_ckpt_at) >= 1800.0:
                    self._last_wal_ckpt_at = now_m
                    self.db.wal_checkpoint_passive()
            except Exception as exc:
                logger.warning("Watchdog warn: %s", exc)

    def stop(self) -> None:
        with self._state_lock:
            self._stop_evt.set()
            self._wake_evt.set()
            self.running = False
            threads = [th for th in (self._thread, self._price_thread, self._watchdog_thread) if th is not None]
        for th in threads:
            if th.is_alive() and th is not threading.current_thread():
                th.join(timeout=4.0)
        self._io_pool.shutdown(wait=True, cancel_futures=True)
        self._web_pool.shutdown(wait=True, cancel_futures=True)

    def ensure_threads_alive(self) -> None:
        """Self-healing 24/7 watchdog (thread-safe): restart background loops if either died unexpectedly."""
        restarted: list[str] = []
        with self._state_lock:
            if not self.running or self._stop_evt.is_set():
                return
            if self._thread is not None and not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name="radar-loop", daemon=True)
                self._thread.start()
                self._thread_restarts += 1
                restarted.append("radar-loop")
            if self._price_thread is not None and not self._price_thread.is_alive():
                self._price_thread = threading.Thread(target=self._price_loop, name="live-price-loop", daemon=True)
                self._price_thread.start()
                self._thread_restarts += 1
                restarted.append("live-price-loop")
        for name in restarted:
            self.log("warn", f"Watchdog 24/7: {name} otomatis dimulai ulang.")

    def trigger_scan_now(self) -> bool:
        now_m = time.monotonic()
        with self._state_lock:
            if now_m - self._last_manual_scan_at < 15.0:
                return False
            self._last_manual_scan_at = now_m
            self._last_midcap_tr_at = min(self._last_midcap_tr_at, now_m - 77.0)
            self._last_hot_at = min(self._last_hot_at, now_m - 77.0)
            self._last_dexs_disc_at = min(self._last_dexs_disc_at, now_m - 92.0)
        self._wake_evt.set()
        self.log("info", f"Scan radar Mid-Cap V{APP_VERSION} dipicu manual...")
        return True

    def toggle_pause(self) -> bool:
        with self._state_lock:
            self.paused = not self.paused
            is_p = self.paused
        self.log("warn" if is_p else "info", "Radar dijeda." if is_p else "Radar dilanjutkan.")
        if not is_p:
            self._wake_evt.set()
        return is_p

    # ---- Manual Audit (with Free DexScreener/GeckoTerminal Cooldown Fallback!), Re-Audit & Restore ----

    def _build_narrative(self, info: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
        link_obj = info.get("link") or {}
        dev_obj = info.get("dev") or {}
        fee_obj = (info.get("fee_distribution") or {}).get("platform_data") or {}
        return evaluate_narrative(
            address=str(info.get("address") or ""),
            symbol=str(info.get("symbol") or ""),
            name=str(info.get("name") or ""),
            twitter_url=str(link_obj.get("twitter_username") or ""),
            website_url=str(link_obj.get("website") or ""),
            ct_watchlist_raw=str(settings.get("ct_alpha_watchlist") or ""),
            allow_network=True,
            dexscr_upd=bool(dev_obj.get("dexscr_update_link")),
            fee_locked=bool(fee_obj.get("is_locked")),
            cto_flag=bool(dev_obj.get("cto_flag")),
        )

    def _build_free_fallback_audit(self, addr: str, settings: dict[str, Any], reason: str) -> Optional[dict[str, Any]]:
        """When GMGN is in 429 cooldown, build an instant live DexScreener + GeckoTerminal 15m preview (0 GMGN quota!)."""
        ds = self.price_feed.fetch_dexs_quick(addr)
        if not ds or ds.get("price", 0) <= 0:
            return None
        pool = ds.get("pair_address") or ""
        ohlcv_15m = self.price_feed.fetch_ohlcv_15m(pool, limit=64) if pool else []
        ohlcv_5m = self.price_feed.fetch_ohlcv_5m(pool, limit=24) if pool else []
        narr = evaluate_narrative(
            address=addr, symbol=ds["symbol"], name=ds["name"],
            twitter_url=ds.get("twitter", ""), website_url=ds.get("website", ""),
            ct_watchlist_raw=str(settings.get("ct_alpha_watchlist") or ""),
            allow_network=True,
        )
        price = ds["price"]
        mc = ds["mc"]
        liq = ds["liquidity"]
        supply = (mc / price) if (mc > 0 and price > 0) else 0.0
        k15 = analyze_kline_15m(ohlcv_15m, price) if ohlcv_15m else None
        k5 = analyze_kline_5m(ohlcv_5m, price) if ohlcv_5m else None
        warn_msg = f"Preview Gratis (DexScreener/Gecko) — {reason}. Klik Re-Audit setelah cooldown selesai untuk forensik bundler & Top 15."
        audit = {
            "address": addr,
            "symbol": ds["symbol"],
            "name": ds["name"],
            "logo": ds.get("logo", ""),
            "supply": supply,
            "verdict": "WATCHLIST",
            "entry_stage": "NONE",
            "mode": MODE_MIDCAP,
            "score": 50,
            "safety_score": 50,
            "fuel_score": 50,
            "price": price,
            "signal_price": price,
            "mc": round(mc, 2),
            "signal_mc": round(mc, 2),
            "liquidity": round(liq, 2),
            "mc_lp_ratio": round(mc / liq, 2) if liq > 0 else 999.0,
            "holders": 0,
            "bundler_pct": 0.0,
            "top10_pct": 0.0,
            "bot_pct": 0.0,
            "dev_hold_pct": 0.0,
            "vol_5m": round(ds.get("vol_5m", 0), 2),
            "vol_1h": round(ds.get("vol_1h", 0), 2),
            "visiting_count": 0,
            "smart_wallets": 0,
            "kol_wallets": 0,
            "transfer_in_cnt": 0,
            "transfer_in_pct": 0.0,
            "source_tag": "free_fallback",
            "timing_status": "VOL_SEPI",
            "hold_tag": "PREVIEW GRATIS",
            "peak_price": price,
            "peak_mult": 1.0,
            "updated_ts": self.db.now_ts(),
            "quote_ts": self.db.now_ts(),
            "reasons": [warn_msg],
            "detail": {
                "gmgn_url": f"https://gmgn.ai/sol/token/{addr}",
                "pool_address": pool,
                "twitter": ds.get("twitter", ""),
                "website": ds.get("website", ""),
                "quote_symbol": "SOL",
                "chg_5m": ds.get("chg_5m", 0),
                "chg_1h": ds.get("chg_1h", 0),
                "chg_6h": ds.get("chg_6h", 0),
                "safety_score": 50,
                "fuel_score": 50,
                "hold_tag": "PREVIEW GRATIS",
                "trend_12h": (k15 or {}).get("trend_12h", "UNKNOWN"),
                "narrative": narr,
                "kline_5m": k5,
                "kline_15m": k15,
                "timing_note": warn_msg,
                "red_flags": [],
                "yellow_flags": [warn_msg],
                "positives": [],
                "holders_forensics": {"rows": [], "cex_holders": [], "cex_names": []},
                "plan": {},
            },
        }
        with self._state_lock:
            self._manual_cache[addr] = audit
            if len(self._manual_cache) > 20:
                self._manual_cache.pop(next(iter(self._manual_cache)), None)
            if supply > 0:
                self._supply_map[addr] = supply
        self.price_feed.fetch_batch([addr], force_dexs=True)
        return audit

    def manual_audit(self, address: str, source_tag: str = "manual_audit") -> dict[str, Any]:
        addr = address.strip()
        if not is_valid_sol_address(addr):
            return {"ok": False, "error": "Format CA Solana tidak valid (harus Base58 32-44 karakter)."}
        settings = self.db.get_settings()
        is_reaudit = (source_tag == "re_audit")
        self.set_focus(addr)
        self.log("info", f"Bedah on-chain Mid-Cap CA {addr[:6]}…{addr[-4:]} (prioritas)")

        info = self.client.token_info(addr, priority=True, force_fresh=is_reaudit)
        if not info or not isinstance(info, dict) or not info.get("address"):
            err_msg = self.client.last_error or "Token tidak ditemukan di GMGN Solana."
            if (not is_reaudit) and (self.client.limiter.cooldown_remaining() > 0 or "cooldown" in err_msg.lower() or "rate" in err_msg.lower()):
                fb = self._build_free_fallback_audit(addr, settings, err_msg)
                if fb:
                    self._bump_state_rev()
                    return {"ok": True, "fallback": True, "audit": self._enrich_audit_live(fb, settings)}
            return {"ok": False, "error": err_msg}

        pool = info.get("biggest_pool_address") or (info.get("pool") or {}).get("pool_address") or ""
        fut_narr = self._web_pool.submit(self._build_narrative, info, settings)
        fut_ohlcv_15m = self._io_pool.submit(self.price_feed.fetch_ohlcv_15m, pool, 64) if pool else None
        fut_dexs = self._io_pool.submit(self.price_feed.fetch_batch, [addr], True)

        sec = self.client.token_security(addr, priority=True, force_fresh=True)
        holders = self.client.token_holders(addr, limit=15, priority=True, force_fresh=is_reaudit)

        try:
            narr = fut_narr.result(timeout=6.0)
        except Exception:
            narr = {}
        try:
            ohlcv_15m = fut_ohlcv_15m.result(timeout=6.0) if fut_ohlcv_15m else []
        except Exception:
            ohlcv_15m = []
        try:
            live_pre = (fut_dexs.result(timeout=6.0) or {}).get(addr) or {}
        except Exception:
            live_pre = {}

        if not pool and live_pre.get("pair_address"):
            pool = live_pre["pair_address"]
            try:
                ohlcv_15m = self.price_feed.fetch_ohlcv_15m(pool, limit=64)
            except Exception:
                pass

        pair_created_ts = fint(live_pre.get("pair_created_ts"))
        existing_db = self.db.get_audit(addr)

        existing_is_full_protected = (
            existing_db is not None
            and not bool((existing_db.get("detail") or {}).get("deferred_security"))
            and (
                existing_db.get("verdict") == "WATCHLIST"
                or (existing_db.get("verdict") == "EXPIRED" and self.db.has_paper_trade(addr))
            )
        )
        if existing_db is not None and (existing_db.get("verdict") in ("SCOUT_PASS", "ENTERED") or existing_is_full_protected) and (sec is None or holders is None):
            err_p = self.client.last_error or "Data keamanan/holder sementara gagal dimuat"
            return {"ok": False, "error": f"Re-Audit dibatalkan agar data forensik lama tetap aman ({err_p})"}

        ds_pre_ok = _dexs_fresh(live_pre, 180)
        audit = evaluate_deep_audit(
            info=info,
            sec=sec,
            holders_data=holders,
            settings=settings,
            source_tag=source_tag,
            manual_mode=(not is_reaudit),
            kline_data=None,
            kline_15m_data=ohlcv_15m if ohlcv_15m else None,
            narrative=narr,
            pair_created_ts=pair_created_ts,
            live_vol_6h=(ffloat(live_pre.get("vol_6h")) if ds_pre_ok else 0.0),
            live_liq=(float(live_pre["liquidity"]) if (ds_pre_ok and "liquidity" in live_pre) else None),
        )
        # Also block empty non-None GMGN responses (e.g. holders={"list": []} or sec={}) from wiping protected forensic audits!
        if (
            existing_db is not None
            and (existing_db.get("verdict") in ("SCOUT_PASS", "ENTERED") or existing_is_full_protected)
            and bool((audit.get("detail") or {}).get("fail_closed"))
        ):
            return {"ok": False, "error": "Re-Audit dibatalkan agar data forensik lama tetap aman (data keamanan/holder GMGN kosong sementara)"}
        mc = ffloat(audit.get("mc"))
        sup_a = ffloat(audit.get("supply")) or (mc / ffloat(audit.get("price")) if ffloat(audit.get("price")) > 0 else 0.0)
        if sup_a > 0:
            with self._state_lock:
                self._supply_map[addr] = sup_a

        in_range = ffloat(settings["mc_min"]) <= mc <= ffloat(settings["mc_max"])

        # Zero-Junk DB: NEVER store REJECTED tokens into SQLite! Keep transient inspection in _manual_cache.
        now_db = self.db.now_ts()
        audit["updated_ts"] = now_db
        audit["quote_ts"] = now_db
        if audit["verdict"] == "REJECTED":
            why_r = audit["reasons"][0] if audit["reasons"] else "Gagal kill-switch saat audit ulang"
            audit.setdefault("detail", {})["reaudit_warning"] = why_r
            if self.db.upsert_audit(audit, preserve_signal_on_reaudit=False, only_if_open_paper=True):
                # DM-3: Atomically confirmed OPEN Paper Trade inside db._lock -> stays ENTERED with reaudit_warning
                with self._state_lock:
                    self._manual_cache.pop(addr, None)
            else:
                if existing_db is not None and existing_db.get("verdict") in ("SCOUT_PASS", "WATCHLIST"):
                    self.db.expire_audit(addr, f"Dicoret saat {'Re-Audit' if is_reaudit else 'Audit Manual'}: {why_r}")
                audit["signal_price"] = audit["price"]
                audit["signal_mc"] = audit["mc"]
                audit["peak_price"] = audit["price"]
                audit["peak_mult"] = 1.0
                with self._state_lock:
                    self._manual_cache[addr] = audit
                    if len(self._manual_cache) > 20:
                        self._manual_cache.pop(next(iter(self._manual_cache)), None)
        elif in_range or (existing_db is not None and existing_db.get("verdict") not in ("EXPIRED", "REJECTED")):
            # Persist manual_audit/re_audit when in_range or updating an active DB row (never resurrect out-of-range EXPIRED!)
            preserve = existing_db is not None and existing_db.get("verdict") == "SCOUT_PASS"
            is_new_m = self.db.upsert_audit(audit, preserve_signal_on_reaudit=preserve)
            if is_new_m or existing_db is None or existing_db.get("verdict") != audit["verdict"]:
                self.clear_peak_cache(addr)
            with self._state_lock:
                self._manual_cache.pop(addr, None)
        else:
            audit["signal_price"] = audit["price"]
            audit["signal_mc"] = audit["mc"]
            audit["peak_price"] = audit["price"]
            audit["peak_mult"] = 1.0
            with self._state_lock:
                self._manual_cache[addr] = audit
                if len(self._manual_cache) > 20:
                    self._manual_cache.pop(next(iter(self._manual_cache)), None)

        now_m = time.monotonic()
        self._mark_audited(addr, now_m)
        if audit["verdict"] == "REJECTED":
            self._apply_reject_cooldown(addr, list(audit.get("reasons") or []))
            with self._queue_lock:
                self._watch_passive_until.pop(addr, None)
        elif audit["verdict"] == "WATCHLIST" and (existing_db is not None or in_range):
            self._mark_watch_passive(addr, 1800.0)
        else:
            with self._queue_lock:
                self._watch_passive_until.pop(addr, None)
        k15_m = (audit.get("detail") or {}).get("kline_15m") or {}
        if fint(k15_m.get("candles")) >= 8 and ffloat(k15_m.get("support_12h")) > 0:
            self._put_kline_cache(f"{addr}:15m", 45.0, k15_m)
        self._bump_state_rev()
        self.log(
            "ok" if audit["verdict"] == "SCOUT_PASS" else "info",
            f"Audit {audit['symbol']}: {audit['verdict']} (Aman {audit['safety_score']} / Bensin {audit['fuel_score']}, Skor {audit['score']})",
        )
        open_addrs = {t["address"] for t in self.db.get_open_paper_trades()}
        return {"ok": True, "in_range": in_range, "audit": self._enrich_audit_live(audit, settings, open_addrs)}

    @staticmethod
    def _compute_supply(audit: dict[str, Any]) -> float:
        sup = ffloat(audit.get("supply"))
        if sup > 0:
            return sup
        p = ffloat(audit.get("price"))
        return (ffloat(audit.get("mc")) / p) if p > 0 else 0.0

    def _resolve_live_entry_quote(
        self,
        addr: str,
        audit: dict[str, Any],
        *,
        max_price_age: int = 120,
        max_dexs_age: int = 180,
        max_audit_age: int = 180,
    ) -> tuple[bool, float, float, Optional[float], str]:
        """Single Source of Truth resolving fresh live price/MC/LP; falls back to audit only while audit.quote_ts is fresh."""
        now_wall = int(time.time())
        live = self.price_feed.get(addr) or {}
        live_ts = fint(live.get("ts"))
        live_fresh = live_ts > 0 and (now_wall - live_ts) <= max_price_age
        live_p = ffloat(live.get("price")) if live_fresh else 0.0
        sup = self._compute_supply(audit)
        live_mc = (live_p * sup) if (live_p > 0 and sup > 0) else (ffloat(live.get("mc")) if live_fresh else 0.0)
        live_liq: Optional[float] = None
        if _dexs_fresh(live, max_dexs_age) and "liquidity" in live:
            raw_l = float(live["liquidity"])
            if math.isfinite(raw_l):
                live_liq = raw_l
        if live_liq is None or live_p <= 0.0:
            ds_q = self.price_feed.fetch_dexs_quick(addr)
            if ds_q:
                if "liquidity" in ds_q:
                    raw_dl = float(ds_q["liquidity"])
                    if math.isfinite(raw_dl):
                        live_liq = raw_dl
                # Preserve fresh Jupiter price rather than overwriting with DexScreener fallback (ENG-P2-07)
                if live_p <= 0.0 and ffloat(ds_q.get("price")) > 0:
                    live_p = ffloat(ds_q["price"])
                if live_mc <= 0.0:
                    if ffloat(ds_q.get("mc")) > 0:
                        live_mc = ffloat(ds_q["mc"])
                    elif live_p > 0 and sup > 0:
                        live_mc = live_p * sup
        # Use quote_ts (NOT updated_ts!) so expire/restore/archive transitions never forge fresh quotes.
        q_ts = fint(audit.get("quote_ts"))
        audit_fresh = q_ts > 0 and (self.db.now_ts() - q_ts) <= max_audit_age
        if live_p <= 0.0:
            if audit_fresh:
                live_p = ffloat(audit.get("price"))
            else:
                return False, 0.0, 0.0, live_liq, "Harga live token tidak tersedia & quote audit sudah basi (>3 menit) — klik Re-Audit dulu."
        if live_liq is None and not audit_fresh:
            return False, live_p, live_mc, None, "Liquidity live token tidak tersedia & quote audit sudah basi (>3 menit) — klik Re-Audit dulu."
        if live_mc <= 0.0:
            live_mc = (live_p * sup) if (live_p > 0 and sup > 0) else (ffloat(audit.get("mc")) if audit_fresh else 0.0)
        if live_p <= 0.0:
            return False, 0.0, 0.0, live_liq, "Harga live token belum tersedia — dibatalkan."
        return True, live_p, live_mc, live_liq, ""

    def force_trigger_sniper(self, address: str, open_paper: bool = True) -> dict[str, Any]:
        addr = address.strip()
        a = self.db.get_audit(addr)
        if not a or a.get("verdict") != "SCOUT_PASS" or a.get("entry_stage") != "ARMED" or bool(a.get("archived")):
            return {"ok": False, "error": "Token tidak berada dalam antrean Siap Bidik (ARMED)."}
        settings = self.db.get_settings()
        ok_q, live_p, live_mc, live_liq, q_err = self._resolve_live_entry_quote(addr, a)
        if not ok_q:
            return {"ok": False, "error": q_err}
        mc_min = ffloat(settings.get("mc_min", 250000))
        mc_max = ffloat(settings.get("mc_max", 15000000))
        min_liq = ffloat(settings.get("min_liquidity", 30000))
        if mc_min > 0 and (live_mc <= 0.0 or live_mc < mc_min * 0.90):
            return {"ok": False, "error": f"MC token tidak valid untuk Mid-Cap (${live_mc:,.0f}) — promosi dibatalkan."}
        if mc_max > 0 and live_mc > mc_max * 1.15:
            return {"ok": False, "error": f"MC token melewati batas atas Mid-Cap (${live_mc:,.0f}) — promosi dibatalkan."}
        if live_liq is not None and live_liq <= 0.0:
            return {"ok": False, "error": "LP token terdeteksi $0 (indikasi rug pull) — promosi dibatalkan."}
        if min_liq > 0 and live_liq is not None and live_liq < min_liq * 0.85:
            return {"ok": False, "error": f"LP live terlalu tipis (${live_liq:,.0f} < ${min_liq * 0.85:,.0f}) — promosi dibatalkan."}
        k15_use = None
        with self._queue_lock:
            c15 = self._kline_cache.get(f"{addr}:15m")
            if c15 and (time.monotonic() - c15[0]) < 180.0 and fint((c15[2] or {}).get("candles")) >= 8 and ffloat((c15[2] or {}).get("support_12h")) > 0:
                k15_use = c15[2]
        if k15_use is None:
            k15_use = (a.get("detail") or {}).get("kline_15m")
        promoted = self.db.promote_armed_to_triggered(
            addr, live_p, live_mc, "Entry dipicu manual dari antrean Siap Bidik", settings=settings, kline_15m=k15_use
        )
        if not promoted:
            return {"ok": False, "error": "Gagal mempromosikan sinyal."}
        with self._state_lock:
            self._manual_cache.pop(addr, None)
        self.clear_peak_cache(addr)
        pt = None
        paper_err = ""
        if open_paper:
            pt = self.db.open_paper_trade(promoted, settings, live_price=live_p, live_mc=live_mc, live_liq=live_liq, is_auto=False)
            if not pt:
                paper_err = self.db.last_paper_error
                if paper_err:
                    self.log("info", f"Force-Trigger Paper {promoted['symbol']} dilewati: {paper_err}")
        self._bump_state_rev()
        dest = "Paper Trade" if pt else "Entry Siap"
        self.log("ok", f"Force-Trigger: {promoted['symbol']} -> {dest} @ MC ${live_mc:,.0f}")
        open_addrs = {t["address"] for t in self.db.get_open_paper_trades()}
        latest = self.db.get_audit(addr) or promoted
        return {"ok": True, "audit": self._enrich_audit_live(latest, settings, open_addrs), "paper_trade": pt, "paper_error": paper_err}

    def restore_token(self, address: str) -> dict[str, Any]:
        addr_c = address.strip()
        res = self.db.restore_audit(addr_c)
        if not res:
            return {"ok": False, "error": "Token tidak ditemukan di Riwayat."}
        with self._state_lock:
            self._manual_cache.pop(addr_c, None)
        with self._queue_lock:
            self._watch_passive_until.pop(addr_c, None)
            self._audited_ts.pop(addr_c, None)
            self._wakeup_hist.pop(addr_c, None)
            self._wakeup_hist.pop(f"spk:{addr_c}", None)
            self._wakeup_hist.pop(f"rev:{addr_c}", None)
            self._reversal_checked_at.pop(addr_c, None)
        self.clear_peak_cache(addr_c)
        self._bump_state_rev()
        self.log("info", f"Token {res['symbol']} dipulihkan ke Watchlist.")
        return {"ok": True, "audit": res}

    def get_any_audit(self, address: str) -> Optional[dict[str, Any]]:
        a = self.db.get_audit(address)
        with self._state_lock:
            m = self._manual_cache.get(address)
            m_copy = dict(m) if m else None
        if m_copy:
            m_ts = int(m_copy.get("updated_ts") or 0)
            a_ts = int(a.get("updated_ts") or 0) if a else 0
            if (not a) or (m_copy.get("verdict") == "REJECTED" and m_ts >= a_ts) or (a.get("verdict") == "EXPIRED" and m_ts >= a_ts):
                return m_copy
        if a:
            return a
        return m_copy

    def get_kline_chart(self, address: str, tf: str = "15m") -> dict[str, Any]:
        addr = address.strip()
        if not is_valid_sol_address(addr):
            return {"ok": False, "error": "Invalid Solana CA"}
        tf_norm = "5m" if str(tf or "").strip().lower() == "5m" else "15m"
        cache_key = f"{addr}:{tf_norm}"
        now_m = time.monotonic()
        with self._queue_lock:
            cached = self._kline_cache.get(cache_key)
        audit = self.get_any_audit(addr)
        live = self.price_feed.get(addr)
        cur_p = ffloat((live or {}).get("price")) or ffloat((audit or {}).get("price"))
        pool = (live or {}).get("pair_address") or ((audit or {}).get("detail") or {}).get("pool_address") or ""

        kline_obj = None
        if cached and (now_m - cached[0]) < cached[1]:
            kline_obj = cached[2]
        else:
            if not pool:
                ds_live = self.price_feed.fetch_batch([addr], force_dexs=True).get(addr) or {}
                pool = ds_live.get("pair_address") or ""
                if not cur_p:
                    cur_p = ffloat(ds_live.get("price"))

            if tf_norm == "15m":
                raw_bars = self.price_feed.fetch_ohlcv_15m(pool, limit=64) if pool else []
                kline_obj = analyze_kline_15m(raw_bars, cur_p) if raw_bars else {"candles": 0, "points": [], "summary": ""}
                ttl = 45.0 if raw_bars else 55.0
            else:
                raw_bars = self.price_feed.fetch_ohlcv_5m(pool, limit=36) if pool else []
                kline_obj = analyze_kline_5m(raw_bars, cur_p) if raw_bars else {"candles": 0, "points": [], "summary": ""}
                ttl = 32.0 if raw_bars else 50.0

            self._put_kline_cache(cache_key, ttl, kline_obj)

        pts = list((kline_obj or {}).get("points") or [])
        ohlcv_rows: list[list[Any]] = [list(row) for row in ((kline_obj or {}).get("ohlcv") or [])]
        live_pts = self.price_feed.get_history(addr)
        now_ts_k = int(time.time())
        if len(pts) >= 4:
            # Keep 15m/5m candle time axis honest: append at most 1 live price tail point instead of 80 2.5s ticks!
            if cur_p > 0 and now_ts_k > int(pts[-1][0]):
                pts.append([now_ts_k, cur_p])
        elif live_pts:
            last_k_ts = pts[-1][0] if pts else 0
            for ts, p in live_pts:
                if ts > last_k_ts and p > 0:
                    pts.append([ts, p])
        elif cur_p > 0 and pts:
            pts.append([now_ts_k, cur_p])

        if ohlcv_rows and cur_p > 0:
            last_c: list[Any] = list(ohlcv_rows[-1])
            step_sec = 300 if tf_norm == "5m" else 900
            now_ts = int(time.time())
            if (now_ts - int(last_c[0])) < step_sec * 2:
                last_c[2] = max(float(last_c[2]), cur_p)
                last_c[3] = min(float(last_c[3]), cur_p) if float(last_c[3]) > 0 else cur_p
                last_c[4] = cur_p
                ohlcv_rows[-1] = last_c
            else:
                prev_cl = float(last_c[4])
                ohlcv_rows.append([now_ts, prev_cl, max(prev_cl, cur_p), min(prev_cl, cur_p), cur_p, 0.0])

        k15 = kline_obj if tf_norm == "15m" else (((audit or {}).get("detail") or {}).get("kline_15m") or {})
        if not k15 or not k15.get("support_12h"):
            with self._queue_lock:
                c15 = self._kline_cache.get(f"{addr}:15m")
                if c15:
                    k15 = c15[2]

        return {
            "ok": True,
            "address": addr,
            "tf": tf_norm,
            "points": pts[-96:],
            "ohlcv": ohlcv_rows[-72:],
            "summary": (kline_obj or {}).get("summary", ""),
            "live_price": cur_p,
            "support_12h": ffloat((k15 or {}).get("support_12h")),
            "resistance_12h": ffloat((k15 or {}).get("resistance_12h")),
            "trend_12h": str((k15 or {}).get("trend_12h") or ""),
            "change_12h_pct": ffloat((k15 or {}).get("change_12h_pct")),
            "dist_support_pct": ffloat((k15 or {}).get("dist_support_pct")),
            "dist_resistance_pct": ffloat((k15 or {}).get("dist_resistance_pct")),
        }

    def archive_token(self, address: str) -> bool:
        addr_c = address.strip()
        if not self.db.set_archived(addr_c, True):
            return False
        self._bump_state_rev()
        self.log("info", f"Token {addr_c[:6]}… dipindahkan ke Riwayat.")
        return True

    def open_manual_paper_trade(self, address: str) -> tuple[bool, dict[str, Any]]:
        """Public Paper Trade open seam for HTTP API (validates audit, fetches live LP/price, persists manual cache cleanly)."""
        addr = (address or "").strip()
        audit = self.get_any_audit(addr)
        if not audit:
            return False, {"ok": False, "error": "Audit token belum tersedia. Bedah CA dulu."}
        if audit.get("verdict") == "EXPIRED" and (self.db.now_ts() - fint(audit.get("updated_ts"))) > 1800:
            return False, {"ok": False, "error": "Audit EXPIRED > 30 menit — klik Re-Audit dulu sebelum membuka Paper Trade."}
        blk_err = paper_entry_block_reason(audit)
        if blk_err:
            return False, {"ok": False, "error": blk_err}

        settings = self.db.get_settings()
        ok_q, live_p, live_mc, live_liq, q_err = self._resolve_live_entry_quote(addr, audit)
        if not ok_q:
            return False, {"ok": False, "error": q_err}
        pt = self.db.open_paper_trade(
            audit, settings, live_price=live_p, live_mc=live_mc, live_liq=live_liq, is_auto=False
        )
        if not pt:
            return False, {"ok": False, "error": self.db.last_paper_error or "Gagal membuka Paper Trade."}
        with self._state_lock:
            self._manual_cache.pop(addr, None)
        self.clear_peak_cache(addr)
        self._bump_state_rev()
        self.log("ok", f"Paper Trade Mid-Cap dibuka: {pt['symbol']} ${pt['initial_usd']:.0f} @ MC ${pt['entry_mc']:,.0f}")
        return True, {"ok": True, "trade": pt}

    def close_manual_paper_trade(self, trade_id: int) -> tuple[bool, dict[str, Any]]:
        """Public Paper Trade manual-close seam passing BOTH live price & live liquidity."""
        settings = self.db.get_settings()
        open_pts = self.db.get_open_paper_trades()
        target_pt = next((x for x in open_pts if int(x.get("id") or 0) == trade_id), None)
        live_liq_cl: Optional[float] = None
        live_p_cl: Optional[float] = None
        live_mc_cl: Optional[float] = None
        if target_pt:
            addr_cl = target_pt["address"]
            live_cl = self.price_feed.get(addr_cl) or {}
            now_wall_cl = int(time.time())
            cl_ts = fint(live_cl.get("ts"))
            p_raw = ffloat(live_cl.get("price"))
            if p_raw <= 0 or cl_ts <= 0 or (now_wall_cl - cl_ts) > 180:
                ds_q_cl = self.price_feed.fetch_dexs_quick(addr_cl)
                if ds_q_cl and ffloat(ds_q_cl.get("price")) > 0:
                    live_cl = dict(ds_q_cl)
                    p_raw = ffloat(ds_q_cl.get("price"))
            if p_raw > 0:
                live_p_cl = p_raw
                with self._state_lock:
                    sup_cl = self._supply_map.get(addr_cl, 0.0)
                if sup_cl > 0:
                    live_mc_cl = p_raw * sup_cl
                elif ffloat(live_cl.get("mc")) > 0:
                    live_mc_cl = ffloat(live_cl.get("mc"))
            if ("ts" in live_cl or _dexs_fresh(live_cl, 300)) and "liquidity" in live_cl:
                live_liq_cl = float(live_cl["liquidity"])
        res = self.db.close_paper_trade_manual(
            trade_id, settings=settings, live_liq=live_liq_cl, live_price=live_p_cl, live_mc=live_mc_cl
        )
        if not res:
            return False, {"ok": False, "error": "Posisi tidak ditemukan atau sudah tutup."}
        self.clear_lp_drain_strike(trade_id)
        self._bump_state_rev()
        self.log("info", f"Paper Trade {res['symbol']} ditutup manual -> pindah ke Riwayat.")
        return True, {"ok": True, "trade": res}

    # ---- Dedicated 2.5s Free Real-Time Price + 22s Rebound Watcher + 30s Auto-Lifecycle Loop ----

    def _price_loop(self) -> None:
        while not self._stop_evt.is_set():
            with self._state_lock:
                self._price_hb = time.monotonic()
            t0 = time.monotonic()
            try:
                self._price_tick()
            except Exception as exc:
                with self._state_lock:
                    self._error_count += 1
                logger.exception("Live price tick error")
                self.log("warn", f"Live price tick warn: {exc}")
            elapsed = time.monotonic() - t0
            self._stop_evt.wait(timeout=max(0.8, 2.5 - elapsed))

    def _price_tick(self) -> None:
        settings = self.db.get_settings()
        armed = self.db.list_audits("SCOUT_PASS", limit=25, entry_stage="ARMED")
        triggered = self.db.list_audits("SCOUT_PASS", limit=30, entry_stage="ENTRY_TRIGGERED")
        watch_all = self.db.list_audits("WATCHLIST", limit=120)
        wl_limit = max(20, fint(settings.get("max_active_watchlist", 60)))
        watch = self._get_watchlist_prioritized(settings, limit=wl_limit, preloaded=watch_all)
        early_all = self.db.list_audits("EARLY_DISCOVERY", limit=60)
        opens = self.db.get_open_paper_trades()

        addr_supply: dict[str, float] = {}
        addrs: list[str] = []

        with self._state_lock:
            focus_ca = self._focus_ca if (self._focus_ca and (time.monotonic() - self._focus_ts) < 300.0) else ""
            active_tr = list(self.trending_midcap)
            manuals = list(self._manual_cache.values())

        if focus_ca:
            addrs.append(focus_ca)
            fa = self.get_any_audit(focus_ca)
            if fa:
                sup = ffloat(fa.get("supply")) or (ffloat(fa.get("mc")) / ffloat(fa.get("price")) if ffloat(fa.get("price")) > 0 else 0.0)
                if sup > 0:
                    addr_supply[focus_ca] = sup

        for t in opens:
            addrs.append(t["address"])
            if t["entry_price"] > 0 and t["entry_mc"] > 0:
                addr_supply[t["address"]] = t["entry_mc"] / t["entry_price"]
        for a in armed + triggered + watch + early_all + manuals:
            addrs.append(a["address"])
            if a.get("supply", 0) > 0:
                addr_supply[a["address"]] = a["supply"]
            elif a.get("price", 0) > 0 and a.get("mc", 0) > 0:
                addr_supply[a["address"]] = a["mc"] / a["price"]

        for tr in active_tr[:10]:
            ta = tr.get("address")
            if ta:
                addrs.append(ta)
                if tr.get("price", 0) > 0 and tr.get("mc", 0) > 0:
                    addr_supply.setdefault(ta, tr["mc"] / tr["price"])

        with self._state_lock:
            self._supply_map.update(addr_supply)
            self._active_tracked = set(addrs)
            pre_peak_gens = {a["address"]: self._peak_gen.get(a["address"], 0) for a in (armed + triggered + watch + early_all)}

        if not addrs:
            return

        updates = self.price_feed.fetch_batch(addrs)
        if not updates:
            return

        for a in armed + triggered + watch + early_all:
            addr_a = a["address"]
            u = updates.get(addr_a)
            if u and u.get("price", 0) > 0:
                lp_a = float(u["price"])
                should_write = False
                with self._state_lock:
                    # B-H6: Discard stale pre-fetch_batch peak comparison if clear_peak_cache ran concurrently!
                    if self._peak_gen.get(addr_a, 0) == pre_peak_gens.get(addr_a, 0):
                        prev_pk = max(float(a.get("peak_price") or 0.0), self._peak_cache.get(addr_a, 0.0))
                        if lp_a > prev_pk:
                            self._peak_cache[addr_a] = lp_a
                            should_write = True
                if should_write:
                    self.db.update_peak_mult(addr_a, lp_a)

        lp_drain_pct = max(10.0, ffloat(settings.get("lp_drain_exit_pct", 40.0))) / 100.0
        for t in opens:
            u = updates.get(t["address"])
            if not u or u.get("price", 0) <= 0:
                continue
            price = float(u["price"])
            sup = addr_supply.get(t["address"], 0.0)
            mc = (price * sup) if sup > 0 else (ffloat(u.get("mc")) or t["current_mc"])
            if not math.isfinite(price) or price <= 0 or not math.isfinite(float(mc)):
                continue
            ds_ok_lp = _dexs_fresh(u, 180)
            ds_ok_vol = _dexs_fresh(u, 240)
            dexs_ts = fint(u.get("dexs_ts"))
            entry_ts_t = fint(t.get("entry_ts"))
            # Ignore stale (>180s) or pre-entry DexScreener LP cache so Jupiter-only ticks NEVER fire false LP-Drain!
            lp_post_entry = (dexs_ts == 0) or (dexs_ts >= entry_ts_t)
            raw_liq: Optional[float] = float(u["liquidity"]) if (ds_ok_lp and lp_post_entry and "liquidity" in u) else None
            # Require 2 distinct fresh DexScreener low-LP fetches ($0 rug exits immediately).
            # While Strike 1 is pending, suppress TP booking & price-spike ratchets and pass drained slip_liq (H4).
            eff_liq = raw_liq
            lp_drain_pending = False
            slip_liq_arg: Optional[float] = None
            tid = int(t["id"])
            entry_liq = float(t.get("entry_liq") or 0.0)
            if raw_liq is not None and entry_liq > 0:
                if raw_liq <= 0.0:
                    eff_liq = 0.0
                elif raw_liq <= entry_liq * (1.0 - lp_drain_pct):
                    with self._state_lock:
                        prev_s, prev_dts = self._lp_drain_strikes.get(tid, (0, 0))
                        if prev_s == 0 and fint(t.get("lp_drain_strike_ts")) > 0:
                            prev_s = 1
                        if dexs_ts == 0 or dexs_ts > prev_dts:
                            strikes = prev_s + 1
                            self._lp_drain_strikes[tid] = (strikes, dexs_ts)
                        else:
                            strikes = prev_s
                    if strikes == 1 and fint(t.get("lp_drain_strike_ts")) == 0:
                        self.db.set_lp_drain_strike_ts(tid, int(time.time()))
                    if strikes < 2:
                        eff_liq = None  # Confirm on next fresh DexScreener fetch before emergency exit
                        lp_drain_pending = True
                        slip_liq_arg = raw_liq
                else:
                    self.clear_lp_drain_strike(tid)
                    if fint(t.get("lp_drain_strike_ts")) > 0:
                        self.db.set_lp_drain_strike_ts(tid, 0)
            elif entry_liq > 0 and ds_ok_lp and lp_post_entry and bool(u.get("dexs_lp_omitted")):
                # ENG-P1-02: Fresh DexScreener pair omitted "liquidity" key -> 2-fetch LP-drain confirmation
                with self._state_lock:
                    prev_s, prev_dts = self._lp_drain_strikes.get(tid, (0, 0))
                    if prev_s == 0 and fint(t.get("lp_drain_strike_ts")) > 0:
                        prev_s = 1
                    if dexs_ts == 0 or dexs_ts > prev_dts:
                        strikes = prev_s + 1
                        self._lp_drain_strikes[tid] = (strikes, dexs_ts)
                    else:
                        strikes = prev_s
                if strikes == 1 and fint(t.get("lp_drain_strike_ts")) == 0:
                    self.db.set_lp_drain_strike_ts(tid, int(time.time()))
                if strikes < 2:
                    eff_liq = None
                    lp_drain_pending = True
                    slip_liq_arg = max(1.0, entry_liq * (1.0 - lp_drain_pct))
                else:
                    eff_liq = 0.0
            elif entry_liq > 0:
                with self._state_lock:
                    pend_s, _ = self._lp_drain_strikes.get(tid, (0, 0))
                if pend_s >= 1:
                    lp_drain_pending = True
                    slip_liq_arg = max(1.0, entry_liq * (1.0 - lp_drain_pct))
            live_vol_1h: Optional[float] = float(u["vol_1h"]) if (ds_ok_vol and "vol_1h" in u) else None
            upd = self.db.update_paper_trade_price(
                tid, price, mc, live_liq=eff_liq, live_vol_1h=live_vol_1h, settings=settings,
                sl_min_confirm_sec=6.0, allow_tp=not lp_drain_pending, slip_liq=slip_liq_arg,
            )
            if upd is None or upd.get("status") != "OPEN":
                self.clear_lp_drain_strike(tid)
            if upd and (
                upd.get("events")
                or abs(ffloat(upd.get("trailing_stop_price")) - ffloat(t.get("trailing_stop_price"))) > 1e-12
            ):
                self._bump_state_rev()
                for ev in upd["events"]:
                    ev_l = ev.lower()
                    is_neg_ev = any(k in ev_l for k in ("gap-down", "cut loss", "emergency exit", "time-stop"))
                    lvl = "warn" if is_neg_ev else ("ok" if any(k in ev_l for k in ("tp", "trailing", "bep")) else "warn")
                    self.log(lvl, f"Paper {t['symbol']}: {ev}")
                    self._send_alert_async(
                        settings,
                        f"📈 PAPER MID-CAP {t['symbol']}\n{ev}\nMC Live: ${mc:,.0f} | Peak: {upd['peak_mult']:.2f}x\nhttps://gmgn.ai/sol/token/{t['address']}",
                    )

        now_m = time.monotonic()
        # Non-blocking Stage-2 Rebound Watcher (runs on background thread so 2.5s prices & Paper SL/TP NEVER stall!)
        if armed and (now_m - self._last_sniper_at >= 22.0):
            with self._state_lock:
                can_run_sniper = not self._sniper_running
                if can_run_sniper:
                    self._sniper_running = True
                    self._last_sniper_at = now_m
            if can_run_sniper:
                threading.Thread(
                    target=self._run_sniper_async,
                    args=(list(armed), dict(addr_supply), dict(settings)),
                    name="sniper-watcher",
                    daemon=True,
                ).start()

        if now_m - self._last_lifecycle_at >= 30.0:
            self._last_lifecycle_at = now_m
            self._lifecycle_tick(watch_all, triggered, opens, addr_supply, settings, armed_list=armed, early_list=early_all)

        # V4.2 Non-blocking Free 15m Reversal Detector for DOWNTREND Watchlist tokens (0 GMGN quota, every 10m!)
        if watch and (now_m - self._last_reversal_at >= 600.0):
            dt_watch = [
                a for a in watch
                if str(a.get("hold_tag") or (a.get("detail") or {}).get("hold_tag") or "").upper() == "DOWNTREND"
            ]
            if dt_watch:
                with self._state_lock:
                    can_run_rev = not self._reversal_running
                    if can_run_rev:
                        self._reversal_running = True
                        self._last_reversal_at = now_m
                if can_run_rev:
                    open_set = {t["address"] for t in opens}
                    threading.Thread(
                        target=self._run_reversal_scan_async,
                        args=(list(dt_watch), dict(settings), open_set),
                        name="reversal-15m",
                        daemon=True,
                    ).start()

        if now_m - self._last_cleanup_at >= 1800.0:
            self._last_cleanup_at = now_m
            cleaned = self.db.cleanup_old_records()
            keep_set = set(addrs)
            open_ids = {int(t["id"]) for t in opens}
            pruned_ram = self.price_feed.prune_stale(keep_addresses=keep_set, max_age_sec=21600)
            with self._state_lock:
                if len(self._supply_map) > 400:
                    self._supply_map = {k: v for k, v in self._supply_map.items() if k in keep_set}
                if len(self._peak_cache) > 400:
                    self._peak_cache = {k: v for k, v in self._peak_cache.items() if k in keep_set}
                if len(self._peak_gen) > 400:
                    self._peak_gen = {k: v for k, v in self._peak_gen.items() if k in keep_set}
                self._lp_drain_strikes = {k: v for k, v in self._lp_drain_strikes.items() if k in open_ids}
            with self._queue_lock:
                self._wakeup_hist = {k: v for k, v in self._wakeup_hist.items() if (now_m - v[0]) < 7200.0}
                self._reversal_checked_at = {k: v for k, v in self._reversal_checked_at.items() if (now_m - v) < 7200.0}
                self._kline_cache = {k: v for k, v in self._kline_cache.items() if (now_m - v[0]) < v[1]}
            if cleaned["deleted_rejected"] or cleaned["deleted_expired"] or pruned_ram:
                self.log("info", f"Auto-Cleanup 24/7: hapus {cleaned['deleted_expired']} Riwayat tua, {pruned_ram} cache RAM.")

    def _run_sniper_async(self, armed_list: list[dict[str, Any]], addr_supply: dict[str, float], settings: dict[str, Any]) -> None:
        try:
            self._sniper_tick(armed_list, addr_supply, settings)
        except Exception as exc:
            self.log("warn", f"Sniper watcher warn: {exc}")
        finally:
            with self._state_lock:
                self._sniper_running = False

    def _run_reversal_scan_async(
        self, dt_watch: list[dict[str, Any]], settings: dict[str, Any], open_addrs: set[str]
    ) -> None:
        try:
            self._reversal_scan_tick(dt_watch, settings, open_addrs)
        except Exception as exc:
            self.log("warn", f"Reversal 15m scanner warn: {exc}")
        finally:
            with self._state_lock:
                self._reversal_running = False

    def _reversal_scan_tick(
        self, dt_watch: list[dict[str, Any]], settings: dict[str, Any], open_addrs: set[str]
    ) -> None:
        """V4.2 Free 15m Reversal Detector (0 GMGN quota): oldest-first + pre-gated so zero starvation & zero GMGN waste!"""
        min_vol_1h = ffloat(settings.get("min_vol_1h", 25000))
        min_vol_5m = ffloat(settings.get("min_vol_5m", 2000))
        adapt_vol_1h = ffloat(settings.get("adaptive_min_vol_1h", 15000))
        mc_min = ffloat(settings.get("mc_min", 250000))
        mc_max = ffloat(settings.get("mc_max", 15000000))
        rev_hours = max(0.0, ffloat(settings.get("revenge_cooldown_hours", 12.0)))
        prog_cd = bool(settings.get("progressive_loss_cooldown", False))
        max_loss_cap = fint(settings.get("ca_max_loss_entries", 0))
        revenge_map = self.db.get_revenge_cooldown_map(
            [a["address"] for a in dt_watch if a.get("address")], rev_hours,
            progressive=prog_cd, max_loss_entries=max_loss_cap,
        )
        min_v5_req = min(min_vol_5m, max(750.0, min_vol_5m * 0.50)) if min_vol_5m > 0 else 0.0
        ct_set = parse_ct_watchlist(str(settings.get("ct_alpha_watchlist") or ""))
        now_m = time.monotonic()
        checked = 0
        # Rotate fairly (least-recently-checked first, oldest tie-breaker) so DOWNTREND #7..#40 are NEVER starved!
        with self._queue_lock:
            chk_snap = dict(self._reversal_checked_at)
        ordered_dt = sorted(
            dt_watch,
            key=lambda x: (chk_snap.get(x["address"], -1e9), int(x.get("updated_ts") or 0)),
        )
        for a in ordered_dt:
            if self._stop_evt.is_set() or checked >= 6:
                break
            addr = a["address"]
            if (now_m - chk_snap.get(addr, -1e9)) < 1800.0:
                continue
            if addr in open_addrs or fint(a.get("holders")) < 800:
                continue
            if addr in revenge_map:
                continue
            live = self.price_feed.get(addr) or {}
            ds_ok_rev = _dexs_fresh(live, 240)
            live_p_rev = ffloat(live.get("price"))
            sup_rev = ffloat(a.get("supply")) or (ffloat(a.get("mc")) / ffloat(a.get("price")) if ffloat(a.get("price")) > 0 else 0.0)
            live_mc_rev = (live_p_rev * sup_rev) if (live_p_rev > 0 and sup_rev > 0) else ffloat(live.get("mc") or a.get("mc"))
            if live_mc_rev > 0 and not (mc_min <= live_mc_rev <= mc_max):
                continue
            live_v1h = ffloat(live.get("vol_1h")) if (ds_ok_rev and "vol_1h" in live) else ffloat(a.get("vol_1h"))
            live_v5 = ffloat(live.get("vol_5m")) if (ds_ok_rev and "vol_5m" in live) else ffloat(a.get("vol_5m"))
            live_v6h = ffloat(live.get("vol_6h")) if (ds_ok_rev and "vol_6h" in live) else ffloat((a.get("detail") or {}).get("vol_6h"))
            live_liq = ffloat(live.get("liquidity")) if (ds_ok_rev and "liquidity" in live) else ffloat(a.get("liquidity"))
            live_c6 = ffloat(live.get("chg_6h")) if (ds_ok_rev and "chg_6h" in live) else ffloat((a.get("detail") or {}).get("chg_6h"))
            live_c1 = ffloat(live.get("chg_1h")) if (ds_ok_rev and "chg_1h" in live) else ffloat((a.get("detail") or {}).get("chg_1h"))
            # Skip if 6h/1h is still in deep crash (auditor would immediately re-tag DOWNTREND even if 15m is SIDEWAYS!)
            if live_c6 <= -20.0 and live_c1 <= -4.0:
                continue
            # Must plausibly clear passes_volume_gate & fuel gate before spending Gecko/GMGN calls
            can_clear_v1h = (
                live_v1h >= min_vol_1h * 0.85
                or (adapt_vol_1h > 0 and live_v1h >= adapt_vol_1h * 0.85 and (live_liq >= 150_000.0 or live_v6h >= 120_000.0))
            )
            if not can_clear_v1h or (min_v5_req > 0 and live_v5 < min_v5_req):
                continue
            sym_c = str(a.get("symbol") or "").strip().lstrip("$").lower()
            is_ct = bool(ct_set and ((addr.lower() in ct_set) or (bool(sym_c) and sym_c in ct_set)))
            has_fuel_plausible = (
                fint(a.get("smart_wallets")) >= 15
                or fint(a.get("kol_wallets")) >= 2
                or fint(a.get("visiting_count")) >= 40
                or is_ct
                or bool((a.get("detail") or {}).get("cex_names"))
            )
            if not has_fuel_plausible:
                continue
            # Pre-check wakeup history & audit cooldown BEFORE calling GeckoTerminal or incrementing checked!
            rev_key = f"rev:{addr}"
            with self._queue_lock:
                if (now_m - self._audited_ts.get(addr, -1e9)) < 90.0:
                    continue
                last_r, r_att = self._wakeup_hist.get(rev_key, (-1e9, 0))
                if (now_m - last_r) >= 7200.0:
                    r_att = 0
                if not ((r_att < 2) and ((now_m - last_r) >= 600.0)):
                    continue
            pool = live.get("pair_address") or (a.get("detail") or {}).get("pool_address") or ""
            live_p = ffloat(live.get("price")) or ffloat(a.get("price"))
            if not pool or live_p <= 0:
                continue
            checked += 1
            with self._queue_lock:
                self._reversal_checked_at[addr] = now_m
            ohlcv15 = self.price_feed.fetch_ohlcv_15m(pool, limit=64)
            if not ohlcv15:
                continue
            k15 = analyze_kline_15m(ohlcv15, live_p)
            if fint(k15.get("candles")) < 12 or ffloat(k15.get("support_12h")) <= 0:
                continue
            new_trend = str(k15.get("trend_12h") or "UNKNOWN")
            if new_trend not in ("UPTREND", "SIDEWAYS"):
                continue
            buys_5m = fint(live.get("buys_5m")) if ds_ok_rev else 0
            sells_5m = fint(live.get("sells_5m")) if ds_ok_rev else 0
            chg_5m = ffloat(live.get("chg_5m")) if ds_ok_rev else 0.0
            if (buys_5m + sells_5m) >= 4 and buys_5m < sells_5m and chg_5m < 0.5:
                continue
            self._put_kline_cache(f"{addr}:15m", 45.0, k15)
            if self._enqueue_candidate(addr, "watchlist:reversal_15m", None, settings, base_prio=62.0, open_addrs=open_addrs):
                with self._queue_lock:
                    self._wakeup_hist[rev_key] = (now_m, r_att + 1)
                sym = a.get("symbol", "?")
                self.log("ok", f"🔄 REVERSAL 15M {sym}: Tren 12j berbalik DOWNTREND -> {new_trend} ({k15.get('change_12h_pct', 0):+.1f}%) -> prioritas Re-Audit!")

    def _lifecycle_tick(
        self,
        watch_list: list[dict[str, Any]],
        triggered_list: list[dict[str, Any]],
        open_trades: list[dict[str, Any]],
        addr_supply: dict[str, float],
        settings: dict[str, Any],
        armed_list: Optional[list[dict[str, Any]]] = None,
        early_list: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        now = int(time.time())
        open_addrs = {t["address"] for t in open_trades}
        watch_exp_sec = ffloat(settings.get("watchlist_expire_mins", 45.0)) * 60.0
        entry_exp_sec = ffloat(settings.get("entry_expire_hours", 4.0)) * 3600.0
        mc_min = ffloat(settings.get("mc_min", 250000))
        mc_max = ffloat(settings.get("mc_max", 15000000))
        min_vol_5m = ffloat(settings.get("min_vol_5m", 2000))
        min_vol_1h = ffloat(settings.get("min_vol_1h", 25000))
        adapt_vol_1h = ffloat(settings.get("adaptive_min_vol_1h", 15000))
        min_watch_vol = ffloat(settings.get("min_watchlist_vol_1h", 3000))
        sl_pct = ffloat(settings.get("sl_pct", 20.0))

        now_m = time.monotonic()
        ct_set = parse_ct_watchlist(str(settings.get("ct_alpha_watchlist") or ""))

        # ENG-P2-06: Forced Time-Stop on stale/dead price feeds once >= hard cap (36h pre-TP1, 96h post-TP1)
        time_stop_sec_lc = max(0.5, ffloat(settings.get("time_stop_hours", 12.0))) * 3600.0
        for ot in open_trades:
            ot_age = now - fint(ot.get("entry_ts") or now)
            hard_cap = (
                max(96.0 * 3600.0, time_stop_sec_lc * 8.0)
                if fint(ot.get("tp1_hit"))
                else max(36.0 * 3600.0, time_stop_sec_lc * 3.0)
            )
            if ot_age < hard_cap:
                continue
            live_ot = self.price_feed.get(ot["address"]) or {}
            ot_live_ts = fint(live_ot.get("ts"))
            has_live_px = ot_live_ts > 0 and (now - ot_live_ts) <= 300 and ffloat(live_ot.get("price")) > 0
            if not has_live_px:
                forced_res = self.db.close_stale_forced_exit(int(ot["id"]), settings=settings)
                if forced_res:
                    self.clear_lp_drain_strike(int(ot["id"]))
                    self._bump_state_rev()
                    self.log("warn", f"Paper {ot.get('symbol')}: {forced_res.get('close_reason')}")
        rev_hours = max(0.0, ffloat(settings.get("revenge_cooldown_hours", 12.0)))
        prog_cd = bool(settings.get("progressive_loss_cooldown", False))
        max_loss_cap = fint(settings.get("ca_max_loss_entries", 0))
        all_lc_addrs = [a["address"] for a in (watch_list + triggered_list + (armed_list or [])) if a.get("address")]
        revenge_map = self.db.get_revenge_cooldown_map(
            all_lc_addrs, rev_hours, progressive=prog_cd, max_loss_entries=max_loss_cap
        )
        max_wl_cap = max(0, fint(settings.get("max_active_watchlist", 60)))
        grace_sec = max(0.0, ffloat(settings.get("watchlist_grace_mins", 15.0))) * 60.0
        evicted_addrs: set[str] = set()
        if max_wl_cap > 0 and len(watch_list) > max_wl_cap:
            non_ct_wl = [
                a for a in watch_list
                if (a["address"] not in open_addrs)
                and (not matches_ct_watchlist(ct_set, a.get("address", ""), a.get("symbol", "")))
            ]
            over_cnt = len(watch_list) - max_wl_cap
            if over_cnt > 0 and non_ct_wl:
                evict_cands = sorted(non_ct_wl, key=lambda x: (fint(x.get("score")), int(x.get("updated_ts") or 0)))[:over_cnt]
                for ea in evict_cands:
                    e_addr = ea["address"]
                    e_uts = int(ea.get("updated_ts") or 0)
                    if self.db.expire_audit(
                        e_addr,
                        f"Watchlist penuh (kapasitas {max_wl_cap}): digantikan kandidat lebih kuat",
                        expected_verdict="WATCHLIST",
                        expected_updated_ts=e_uts,
                    ):
                        evicted_addrs.add(e_addr)
                        self._bump_state_rev()
        keep_v1h_floor = max(min_watch_vol, (max(12_000.0, adapt_vol_1h * 0.80) if adapt_vol_1h > 0 else min_vol_1h * 0.80))
        # Exclude ARUS JUAL from fast 60s velocity spikes (stops 2m ping-pong on 2x-sell coins; handled by 15m arus_jual_ok wakeup!)
        fast_spike_tags = ("", "VOL SEPI", "AUDIT LITE", "PANTAU", "PISAU JATUH")
        for a in watch_list:
            addr = a["address"]
            if addr in open_addrs or addr in evicted_addrs:
                continue
            sym = a.get("symbol", "?")
            is_ct_pinned = matches_ct_watchlist(ct_set, addr, sym)
            live = self.price_feed.get(addr) or {}
            ds_ok_lc = _dexs_fresh(live, 240)
            age_sec = now - int(a.get("updated_ts") or now)

            live_p = ffloat(live.get("price"))
            sup = addr_supply.get(addr, 0.0)
            live_mc = (live_p * sup) if (live_p > 0 and sup > 0) else ffloat(live.get("mc") or a.get("mc"))
            live_liq = ffloat(live.get("liquidity")) if (ds_ok_lc and "liquidity" in live) else ffloat(a.get("liquidity"))
            live_v5 = ffloat(live.get("vol_5m")) if (ds_ok_lc and "vol_5m" in live) else ffloat(a.get("vol_5m"))
            live_v1h = ffloat(live.get("vol_1h")) if (ds_ok_lc and "vol_1h" in live) else ffloat(a.get("vol_1h"))
            live_v6h = ffloat(live.get("vol_6h")) if (ds_ok_lc and "vol_6h" in live) else ffloat((a.get("detail") or {}).get("vol_6h"))
            live_c5 = ffloat(live.get("chg_5m")) if ds_ok_lc else 0.0
            buys_5m = fint(live.get("buys_5m")) if ds_ok_lc else 0
            sells_5m = fint(live.get("sells_5m")) if ds_ok_lc else 0
            buys_1h = fint(live.get("buys_1h")) if ds_ok_lc else 0
            sells_1h = fint(live.get("sells_1h")) if ds_ok_lc else 0
            hold_tag = str(a.get("hold_tag") or (a.get("detail") or {}).get("hold_tag") or "").upper()

            row_uts = int(a.get("updated_ts") or 0)
            if (not is_ct_pinned) and live_mc > 0 and live_mc < mc_min * 0.65:
                if self.db.expire_audit(addr, f"Watchlist kedaluwarsa: MC jatuh ke ${live_mc:,.0f}", expected_verdict="WATCHLIST", expected_updated_ts=row_uts):
                    self._mark_watch_passive(addr, 3600.0)
                    self._bump_state_rev()
                    self.log("info", f"Riwayat (Expired) {sym}: MC jatuh ke ${live_mc:,.0f}")
                continue
            if (not is_ct_pinned) and live_mc > 0 and live_mc > mc_max * 1.25:
                if self.db.expire_audit(addr, f"Watchlist kedaluwarsa: MC melewati batas atas Mid-Cap (${live_mc:,.0f})", expected_verdict="WATCHLIST", expected_updated_ts=row_uts):
                    self._mark_watch_passive(addr, 3600.0)
                    self._bump_state_rev()
                    self.log("info", f"Riwayat (Expired) {sym}: MC lewat batas atas Mid-Cap (${live_mc:,.0f})")
                continue
            # V4.2 CT Alpha Pin Immunity + Smart Watchlist Retention + 24/7 Anti-Zombie Hard TTL!
            if not is_ct_pinned:
                has_live_feed = bool(live and ffloat(live.get("price")) > 0)
                established_keep = (
                    (live_liq >= 150_000.0 or live_v6h >= 120_000.0)
                    and live_v1h >= keep_v1h_floor
                )
                eff_watch_exp_sec = max(watch_exp_sec, 180.0 * 60.0) if established_keep else watch_exp_sec
                hard_watch_ttl = max(eff_watch_exp_sec * 2.0, 6.0 * 3600.0) if has_live_feed else max(watch_exp_sec, 3.0 * 3600.0)
                if age_sec >= hard_watch_ttl:
                    if self.db.expire_audit(addr, f"Watchlist kedaluwarsa (batas pantau {int(hard_watch_ttl/3600)}j terlampaui)", expected_verdict="WATCHLIST", expected_updated_ts=row_uts):
                        self._mark_watch_passive(addr, 3600.0)
                        self._bump_state_rev()
                        self.log("info", f"Riwayat (Expired) {sym}: batas pantau Watchlist {int(hard_watch_ttl/3600)}j selesai")
                    continue
                if age_sec >= eff_watch_exp_sec and (live_v5 < max(250.0, min_vol_5m * 0.25) or live_v1h < min_watch_vol):
                    grace_ok = (
                        grace_sec > 0.0
                        and age_sec < (eff_watch_exp_sec + grace_sec)
                        and age_sec < hard_watch_ttl
                        and live_v5 >= max(1000.0, min_vol_5m * 0.50)
                        and buys_5m > sells_5m
                        and self._watch_grace_used.get(addr) != row_uts
                    )
                    if grace_ok:
                        self._watch_grace_used[addr] = row_uts
                        if len(self._watch_grace_used) > 500:
                            self._watch_grace_used.pop(next(iter(self._watch_grace_used)), None)
                        self.log("info", f"Watchlist Grace +{int(grace_sec/60)}m {sym}: Vol 5m ${live_v5:,.0f}, Buy {buys_5m}>{sells_5m}")
                        continue
                    if self.db.expire_audit(addr, f"Watchlist kedaluwarsa ({int(eff_watch_exp_sec/60)}m volume sepi: 5m ${live_v5:,.0f})", expected_verdict="WATCHLIST", expected_updated_ts=row_uts):
                        self._mark_watch_passive(addr, 3600.0)
                        self._bump_state_rev()
                        self.log("info", f"Riwayat (Expired) {sym}: volume Watchlist mati > {int(eff_watch_exp_sec/60)}m")
                    continue

            if addr in revenge_map:
                continue

            holders_cnt = fint(a.get("holders"))
            in_mc_live = (live_mc <= 0.0) or (mc_min <= live_mc <= mc_max)
            # V4.1 #2a: Instant Watchlist Velocity Spike Detector (0 GMGN quota until spike fires!)
            # Gate on recoverable hold tags + plausible 1h volume so we never burn GMGN quota on guaranteed watch-lite re-rejects.
            can_clear_v1h = (
                live_v1h >= min_vol_1h * 0.85
                or (adapt_vol_1h > 0 and live_v1h >= adapt_vol_1h * 0.85 and (live_liq >= 150_000.0 or live_v6h >= 120_000.0))
            )
            is_spike, spk_mult = detect_velocity_spike(live_v5, live_v1h, live_c5, buys_5m, sells_5m, settings)
            if in_mc_live and is_spike and age_sec >= 60 and holders_cnt >= 800 and (hold_tag in fast_spike_tags) and can_clear_v1h:
                spk_key = f"spk:{addr}"
                with self._queue_lock:
                    last_s, s_att = self._wakeup_hist.get(spk_key, (-1e9, 0))
                    if (now_m - last_s) >= 7200.0:
                        s_att = 0
                    can_spk = (s_att < 2) and ((now_m - last_s) >= 300.0)
                if can_spk and self._enqueue_candidate(addr, "watchlist:velocity_spike", None, settings, base_prio=70.0, open_addrs=open_addrs):
                    with self._queue_lock:
                        self._wakeup_hist[spk_key] = (now_m, s_att + 1)
                    self.log("ok", f"⚡ VELOCITY SPIKE {sym}: Vol 5m ${live_v5:,.0f} ({spk_mult:.1f}x rata-rata, {live_c5:+.1f}% 5m) -> prioritas Re-Audit!")
                    continue

            # V4.1 #2b: Standard OR Adaptive Mid-Cap Watchlist Wakeup (V4.3: throttle ARUS JUAL >= 15m + require green 5m to prevent 3m ETCHY ping-pong!)
            if hold_tag == "ARUS JUAL":
                min_wake_age = 900
            elif hold_tag in fast_spike_tags:
                min_wake_age = 180
            else:
                min_wake_age = 1800
            arus_jual_ok = (hold_tag != "ARUS JUAL") or (live_c5 > 0.0 and buys_5m > sells_5m)
            min_v5_adapt = min(min_vol_5m, max(750.0, min_vol_5m * 0.55))
            std_wake = (live_v5 >= min_vol_5m * 1.15 and live_v1h >= min_vol_1h)
            adapt_wake = (
                adapt_vol_1h > 0
                and live_v1h >= adapt_vol_1h
                and (live_liq >= 150_000.0 or live_v6h >= 120_000.0)
                and live_v5 >= min_v5_adapt
                and ((buys_1h + sells_1h) < 4 or buys_1h >= sells_1h)
            )
            if (
                in_mc_live
                and age_sec >= min_wake_age
                and arus_jual_ok
                and holders_cnt >= 800
                and (std_wake or adapt_wake)
                and buys_5m >= sells_5m
                and buys_5m >= 4
            ):
                with self._queue_lock:
                    last_w, attempts = self._wakeup_hist.get(addr, (-1e9, 0))
                    if (now_m - last_w) >= 7200.0:
                        attempts = 0
                    min_wait = 900.0 * (2 ** min(attempts, 2))
                    can_wake = (attempts < 2) and ((now_m - last_w) >= min_wait)
                if can_wake and self._enqueue_candidate(addr, "watchlist:wakeup", None, settings, base_prio=45.0, open_addrs=open_addrs):
                    with self._queue_lock:
                        self._wakeup_hist[addr] = (now_m, attempts + 1)
                    tag_w = "Adaptive" if (adapt_wake and not std_wake) else "Bangun"
                    self.log("ok", f"Watchlist {tag_w}: {sym} (Vol 1h ${live_v1h:,.0f}, 5m ${live_v5:,.0f}, LP ${live_liq:,.0f}) -> antrean re-audit!")

        # Discovery V2.1: Monitor EARLY_DISCOVERY cohort separately -> graduate on MC climb or expire below floor/TTL
        early_items = early_list if early_list is not None else self.db.list_audits("EARLY_DISCOVERY", limit=60)
        early_mc_min_lc = ffloat(settings.get("early_mc_min", 80000))
        min_liq_lc = ffloat(settings.get("min_liquidity", 30000))
        early_ttl_sec = max(3600.0, watch_exp_sec * 1.33)
        for a in early_items:
            addr = a["address"]
            if addr in open_addrs:
                continue
            sym = a.get("symbol", "?")
            live = self.price_feed.get(addr) or {}
            ds_ok_ed = _dexs_fresh(live, 240)
            age_ed = now - int(a.get("updated_ts") or now)
            live_p = ffloat(live.get("price"))
            sup = addr_supply.get(addr, 0.0)
            live_mc = (live_p * sup) if (live_p > 0 and sup > 0) else ffloat(live.get("mc") or a.get("mc"))
            live_liq = ffloat(live.get("liquidity")) if (ds_ok_ed and "liquidity" in live) else ffloat(a.get("liquidity"))
            live_v5 = ffloat(live.get("vol_5m")) if (ds_ok_ed and "vol_5m" in live) else ffloat(a.get("vol_5m"))
            row_uts = int(a.get("updated_ts") or 0)
            if live_mc > 0 and live_mc < early_mc_min_lc * 0.65:
                if self.db.expire_audit(addr, f"Early Discovery kedaluwarsa: MC jatuh ke ${live_mc:,.0f}", expected_verdict="EARLY_DISCOVERY", expected_updated_ts=row_uts):
                    self._mark_watch_passive(addr, 1800.0)
                    self._bump_state_rev()
                continue
            if live_mc > 0 and live_mc >= mc_min and (live_liq <= 0.0 or live_liq >= min_liq_lc):
                ewk_key = f"ewk:{addr}"
                with self._queue_lock:
                    last_ew, ew_att = self._wakeup_hist.get(ewk_key, (-1e9, 0))
                    if (now_m - last_ew) >= 7200.0:
                        ew_att = 0
                    can_ew = (ew_att < 3) and ((now_m - last_ew) >= 300.0)
                if can_ew and self._enqueue_candidate(addr, "early:wakeup", None, settings, base_prio=48.0, open_addrs=open_addrs):
                    with self._queue_lock:
                        self._wakeup_hist[ewk_key] = (now_m, ew_att + 1)
                    self.log("ok", f"🌱 EARLY GRADUATION {sym}: MC naik ke ${live_mc:,.0f} -> antrean Watchlist/Sniper!")
                continue
            if age_ed >= early_ttl_sec and live_v5 < 300.0:
                if self.db.expire_audit(addr, f"Early Discovery kedaluwarsa ({int(early_ttl_sec/60)}m volume sepi)", expected_verdict="EARLY_DISCOVERY", expected_updated_ts=row_uts):
                    self._mark_watch_passive(addr, 1800.0)
                    self._bump_state_rev()
                continue

        for a in triggered_list:
            addr = a["address"]
            if addr in open_addrs:
                continue
            sym = a.get("symbol", "?")
            trig_ts = int(a.get("triggered_ts") or a.get("updated_ts") or now)
            base_p = ffloat(a.get("signal_price")) or ffloat(a.get("price"))
            live = self.price_feed.get(addr) or {}
            live_p = ffloat(live.get("price"))
            delta_pct = ((live_p / base_p) - 1.0) * 100.0 if (live_p > 0 and base_p > 0) else 0.0
            plan = (a.get("detail") or {}).get("plan") or {}
            plan_sl = ffloat(plan.get("sl_price"))
            eff_sl_pct = ffloat(plan.get("sl_pct") or sl_pct)
            sl_breached = live_p > 0 and (
                (plan_sl > 0 and live_p <= plan_sl)
                or (plan_sl <= 0 and delta_pct <= -eff_sl_pct)
            )

            trig_uts = int(a.get("updated_ts") or 0)
            rc_tr_msg = revenge_map.get(addr, "")
            ds_ok_tr = _dexs_fresh(live, 300)
            tr_liq = float(live["liquidity"]) if (ds_ok_tr and "liquidity" in live) else None
            tr_sup = addr_supply.get(addr, 0.0) or ffloat(a.get("supply"))
            tr_mc = (live_p * tr_sup) if (live_p > 0 and tr_sup > 0) else ffloat(live.get("mc"))
            min_liq_tr = ffloat(settings.get("min_liquidity", 30000))
            if rc_tr_msg:
                if self.db.expire_audit(addr, f"Entry Siap dibersihkan: {rc_tr_msg}", expected_verdict="SCOUT_PASS", expected_stage="ENTRY_TRIGGERED", expected_updated_ts=trig_uts):
                    self._bump_state_rev()
                    self.log("info", f"Riwayat (Anti-Revenge) {sym}: dibersihkan dari Entry Siap ({rc_tr_msg})")
            elif tr_liq is not None and (tr_liq <= 0.0 or (min_liq_tr > 0 and tr_liq < min_liq_tr * 0.55)):
                if self.db.expire_audit(addr, f"Batal bidik: LP live jatuh ke ${tr_liq:,.0f}", expected_verdict="SCOUT_PASS", expected_stage="ENTRY_TRIGGERED", expected_updated_ts=trig_uts):
                    self._mark_watch_passive(addr, 3600.0)
                    self._bump_state_rev()
                    self.log("warn", f"Riwayat (LP Drop) {sym}: LP Entry Siap jatuh ke ${tr_liq:,.0f}")
            elif tr_mc > 0 and ((mc_min > 0 and tr_mc < mc_min * 0.85) or (mc_max > 0 and tr_mc > mc_max * 1.6)):
                if self.db.expire_audit(addr, f"Entry Siap batal: MC di luar rentang Mid-Cap (${tr_mc:,.0f})", expected_verdict="SCOUT_PASS", expected_stage="ENTRY_TRIGGERED", expected_updated_ts=trig_uts):
                    self._mark_watch_passive(addr, 1800.0)
                    self._bump_state_rev()
                    self.log("info", f"Riwayat (MC Bounds) {sym}: MC Entry Siap keluar rentang (${tr_mc:,.0f})")
            elif sl_breached:
                if self.db.expire_audit(addr, f"Entry Siap batal: harga jebol SL ({delta_pct:+.1f}%)", expected_verdict="SCOUT_PASS", expected_stage="ENTRY_TRIGGERED", expected_updated_ts=trig_uts):
                    self._mark_watch_passive(addr, 1800.0)
                    self._bump_state_rev()
                    self.log("warn", f"Riwayat (SL Hit) {sym}: turun {delta_pct:.1f}% dari harga Entry Siap")
            elif (now - trig_ts) >= entry_exp_sec:
                if self.db.expire_audit(addr, f"Jendela Entry Siap berakhir ({int(entry_exp_sec/3600)}j, Peak {a.get('peak_mult',1):.2f}x)", expected_verdict="SCOUT_PASS", expected_stage="ENTRY_TRIGGERED", expected_updated_ts=trig_uts):
                    self._mark_watch_passive(addr, 1800.0)
                    self._bump_state_rev()
                    self.log("info", f"Riwayat (Expired) {sym}: jendela entry {int(entry_exp_sec/3600)} jam selesai.")

        armed_exp_sec = max(entry_exp_sec, 6.0 * 3600.0)
        for a in (armed_list or []):
            addr = a["address"]
            if addr in open_addrs:
                continue
            sym = a.get("symbol", "?")
            armed_ts = int(a.get("armed_ts") or a.get("updated_ts") or now)
            arm_uts = int(a.get("updated_ts") or 0)
            rc_arm_msg = revenge_map.get(addr, "")
            if rc_arm_msg:
                if self.db.expire_audit(addr, f"Siap Bidik dibersihkan: {rc_arm_msg}", expected_verdict="SCOUT_PASS", expected_stage="ARMED", expected_updated_ts=arm_uts):
                    self._bump_state_rev()
                    self.log("info", f"Riwayat (Anti-Revenge) {sym}: dibersihkan dari Siap Bidik ({rc_arm_msg})")
            elif (now - armed_ts) >= armed_exp_sec:
                if self.db.expire_audit(addr, f"Siap Bidik kedaluwarsa ({int(armed_exp_sec/3600)}j tanpa pantulan bersih)", expected_verdict="SCOUT_PASS", expected_stage="ARMED", expected_updated_ts=arm_uts):
                    self._mark_watch_passive(addr, 1800.0)
                    self._bump_state_rev()
                    self.log("info", f"Riwayat (Expired) {sym}: antrean Siap Bidik selesai > {int(armed_exp_sec/3600)} jam.")

    def _sniper_tick(self, armed_list: list[dict[str, Any]], addr_supply: dict[str, float], settings: dict[str, Any]) -> None:
        min_alert_sc = fint(settings.get("min_alert_score", 76))
        now_wall_sn = int(time.time())
        for a in armed_list[:25]:
            addr = a["address"]
            sym = a.get("symbol", "?")
            live = self.price_feed.get(addr) or {}
            live_ts_sn = fint(live.get("ts"))
            if live_ts_sn > 0 and (now_wall_sn - live_ts_sn) > 120:
                continue
            live_p = ffloat(live.get("price"))
            if live_p <= 0:
                continue
            sup = addr_supply.get(addr, 0.0)
            live_mc = (live_p * sup) if sup > 0 else (ffloat(live.get("mc")) or ffloat(a.get("mc")))
            ds_ok_sn = _dexs_fresh(live, 120)
            live_liq: Optional[float] = float(live["liquidity"]) if (ds_ok_sn and "liquidity" in live) else None
            chg_5m = ffloat(live.get("chg_5m")) if ds_ok_sn else 0.0
            buys_5m = fint(live.get("buys_5m")) if ds_ok_sn else 0
            sells_5m = fint(live.get("sells_5m")) if ds_ok_sn else 0
            vol_5m: Optional[float] = float(live["vol_5m"]) if (ds_ok_sn and "vol_5m" in live) else None
            pool = live.get("pair_address") or (a.get("detail") or {}).get("pool_address") or ""
            ohlcv = self.price_feed.fetch_ohlcv_5m(pool, limit=18) if pool else []

            now_m = time.monotonic()
            k15_use: Optional[dict[str, Any]] = None
            need_refresh_15m = False
            with self._queue_lock:
                c15 = self._kline_cache.get(f"{addr}:15m")
            if c15:
                c15_data = c15[2] or {}
                c15_valid = fint(c15_data.get("candles")) >= 8 and ffloat(c15_data.get("support_12h")) > 0
                c15_age = now_m - c15[0]
                if c15_valid and c15_age < 60.0:
                    k15_use = c15_data
                elif c15_valid and c15_age >= 60.0:
                    need_refresh_15m = True
                elif (not c15_valid) and c15_age >= 60.0:
                    need_refresh_15m = True
            else:
                need_refresh_15m = True

            if k15_use is None and need_refresh_15m and pool:
                ohlcv15 = self.price_feed.fetch_ohlcv_15m(pool, limit=64)
                if ohlcv15:
                    k15_fresh = analyze_kline_15m(ohlcv15, live_p)
                    if fint(k15_fresh.get("candles")) >= 8 and ffloat(k15_fresh.get("support_12h")) > 0:
                        self._put_kline_cache(f"{addr}:15m", 45.0, k15_fresh)
                        k15_use = k15_fresh

            if k15_use is None:
                stored_k15 = (a.get("detail") or {}).get("kline_15m") or {}
                k15_src_ts = fint(a.get("quote_ts")) or fint(a.get("updated_ts"))
                if (
                    fint(stored_k15.get("candles")) >= 8
                    and ffloat(stored_k15.get("support_12h")) > 0
                    and k15_src_ts > 0
                    and (now_wall_sn - k15_src_ts) <= 1800
                ):
                    k15_use = stored_k15
                else:
                    self.db.update_sniper_note(addr, "Menunggu kline 15m segar (<=30m)...")
                    continue

            action, note = evaluate_sniper_trigger(
                a, live_p, live_mc, live_liq, chg_5m, buys_5m, sells_5m, vol_5m, ohlcv, settings, kline_15m=k15_use
            )
            if action == "TRIGGER":
                promoted = self.db.promote_armed_to_triggered(addr, live_p, live_mc, note, settings=settings, kline_15m=k15_use)
                if promoted:
                    self.clear_peak_cache(addr)
                    with self._state_lock:
                        self.alert_seq += 1
                        self.state_rev += 1
                        self.last_alert = {
                            "seq": self.alert_seq,
                            "symbol": sym,
                            "address": addr,
                            "mc": round(live_mc, 2),
                            "score": promoted["score"],
                            "stage": "ENTRY_TRIGGERED",
                            "ts": int(time.time()),
                        }
                    self.log("ok", f"🎯 ENTRY TERPICU: {sym} @ MC ${live_mc:,.0f} — {note}")
                    if settings.get("auto_paper_trade", True):
                        ok_q, entry_p, entry_mc, eff_liq, q_err = self._resolve_live_entry_quote(
                            addr, promoted, max_price_age=180, max_dexs_age=240, max_audit_age=180
                        )
                        if not ok_q:
                            self.log("info", f"Auto-Paper {sym} dilewati pas pantulan: {q_err}")
                            pt = None
                        else:
                            pt = self.db.open_paper_trade(
                                promoted, settings, live_price=entry_p, live_mc=entry_mc, live_liq=eff_liq, is_auto=True
                            )
                        if pt:
                            self._bump_state_rev()
                            self.log("ok", f"Paper Trade Mid-Cap dibuka pas pantulan: {sym} ${pt['initial_usd']:.0f} @ MC ${pt['entry_mc']:,.0f}")
                        elif ok_q and self.db.last_paper_error:
                            self.log("info", f"Auto Paper {sym} dilewati: {self.db.last_paper_error}")
                    if promoted["score"] >= min_alert_sc:
                        msg = format_scout_message(promoted, stage_label="ENTRY MID-CAP TERKONFIRMASI")
                        self._send_alert_async(settings, msg)
            elif action == "DISARM":
                if self.db.disarm_audit(addr, note):
                    self._mark_watch_passive(addr, 1800.0)
                    self._bump_state_rev()
                    self.log("warn", f"Batal Bidik → Riwayat ({sym}): {note}")
            else:
                self.db.update_sniper_note(addr, note)

    # ---- Background Pure Mid-Cap Radar Loop (Calm 10 req/min + Circuit Breaker) ----

    def _loop(self) -> None:
        while not self._stop_evt.is_set():
            with self._state_lock:
                self._radar_hb = time.monotonic()
                is_paused = self.paused
            if is_paused:
                self._wake_evt.wait(timeout=2.0)
                self._wake_evt.clear()
                continue
            cd = self.client.limiter.cooldown_remaining()
            if cd > 0:
                self._wake_evt.wait(timeout=min(5.0, cd + 0.5))
                self._wake_evt.clear()
                continue
            try:
                self._tick()
            except Exception as exc:
                with self._state_lock:
                    self._error_count += 1
                logger.exception("Error in radar loop")
                self.log("err", f"Error loop radar: {exc}")
            self._wake_evt.wait(timeout=4.0)
            self._wake_evt.clear()

    def _tick(self) -> None:
        now_m = time.monotonic()
        settings = self.db.get_settings()
        mc_min = fint(settings.get("mc_min", 250000))
        mc_max = fint(settings.get("mc_max", 15000000))
        early_on = bool(settings.get("early_discovery_enabled", False))
        eff_hot_mc_min = min(mc_min, fint(settings.get("early_mc_min", 80000))) if early_on else mc_min

        # 1. GMGN Mid-Cap Trending 1h/6h/24h (V2.1 rotates 1h twice per 24h cycle) + Marquee Ribbon
        with self._state_lock:
            run_tr = (now_m - self._last_midcap_tr_at) >= 75.0
            if run_tr:
                if early_on:
                    tr_interval = _TREND_INTERVALS_V21[self._midcap_tr_idx % len(_TREND_INTERVALS_V21)]
                    self._midcap_tr_idx += 1
                else:
                    self._midcap_tr_toggle = not self._midcap_tr_toggle
                    tr_interval = "6h" if self._midcap_tr_toggle else "24h"
                self._last_midcap_tr_at = now_m
            else:
                tr_interval = ""
        if run_tr:
            ok_mc = self._fetch_midcap_trending(tr_interval, settings)
            if not ok_mc:
                with self._state_lock:
                    self._last_midcap_tr_at = min(self._last_midcap_tr_at, now_m - 60.0)

        # 2. GMGN Mid-Cap Hot-Searches rotating 1h -> 6h -> 24h
        with self._state_lock:
            run_hot = (now_m - self._last_hot_at) >= 75.0
            if run_hot:
                self._last_hot_at = now_m
                h_int = _HOT_INTERVALS[self._hot_idx % len(_HOT_INTERVALS)]
                self._hot_idx += 1
            else:
                h_int = ""
        if run_hot:
            self._fetch_hot_searches(h_int, eff_hot_mc_min, mc_max, settings)
        with self._state_lock:
            self._radar_hb = time.monotonic()

        # 3. GMGN Smart Money & KOL Mid-Cap Buys (>= $200) — calm 150s cadence saves ~1,450 CLI spawns/day!
        with self._state_lock:
            run_sm = (now_m - self._last_sm_at) >= 150.0
            if run_sm:
                self._last_sm_at = now_m
            run_kol = (now_m - self._last_kol_at) >= 150.0
            if run_kol:
                self._last_kol_at = now_m
            run_dexs_disc = (now_m - self._last_dexs_disc_at) >= 90.0
            if run_dexs_disc:
                self._last_dexs_disc_at = now_m
        if run_sm:
            self._fetch_track("smartmoney", settings)
        if run_kol:
            self._fetch_track("kol", settings)

        # 4. FREE DexScreener Top Active / Boosted Mid-Cap Discovery (0 GMGN quota!)
        if run_dexs_disc:
            self._fetch_dexs_midcap_boosts(settings)

        # 5. Deep Audit highest-priority candidate ONLY when quota remaining >= 3
        if self.client.limiter.status()["remaining"] >= 3:
            cur_settings = self.db.get_settings()
            next_item = self._pop_highest_priority()
            if next_item:
                self._run_auto_audit(next_item[0], next_item[1], cur_settings)

    def _compute_priority(self, src_tag: str, cand: Optional[dict[str, Any]], base_prio: float = 0.0) -> float:
        p = base_prio
        s = (src_tag or "").lower()
        if "velocity_spike" in s:
            p += 58.0
        elif "wakeup" in s:
            p += 42.0
        elif "kol_buy" in s:
            p += 30.0
        elif "dexs:latest" in s or "dexs:profile" in s:
            p += 28.0
        elif "smartmoney_buy" in s:
            p += 24.0
        elif "hot_search" in s:
            p += 22.0
        elif "midcap" in s or "trending" in s:
            p += 18.0
        elif "dexs" in s:
            p += 14.0
        if "trending:1h" in s or ":1h:" in s:
            p += 8.0
        if "trending:24h" in s or ":24h:" in s:
            p -= 6.0
        if cand:
            mc_v = ffloat(cand.get("mc") or cand.get("market_cap"))
            if 0.0 < mc_v <= 500_000.0:
                p += 14.0
            elif 500_000.0 < mc_v <= 1_000_000.0:
                p += 10.0
            elif 1_000_000.0 < mc_v <= 2_500_000.0:
                p += 4.0
            p += min(35.0, ffloat(cand.get("smart")) * 1.2)
            p += min(32.0, ffloat(cand.get("kol")) * 6.0)
            p += min(25.0, ffloat(cand.get("visiting")) * 0.35)
        return p

    def _pop_highest_priority(self) -> Optional[tuple[str, str]]:
        with self._queue_lock:
            while self._audit_heap:
                _neg_p, seq, addr, src_tag = heapq.heappop(self._audit_heap)
                cur_best = self._queued_prio.get(addr)
                if cur_best is None:
                    continue
                if seq != self._queued_seq.get(addr):
                    continue
                self._queued_prio.pop(addr, None)
                self._queued_seq.pop(addr, None)
                self._queued_tag.pop(addr, None)
                srcs = self._candidate_sources.pop(addr, None)
                if srcs and len(srcs) >= 2:
                    src_tag = f"{src_tag} (+{len(srcs)-1}x)"
                return addr, src_tag
        return None

    def _enqueue_candidate(
        self,
        addr: str,
        src_tag: str,
        quick_cand: Optional[dict[str, Any]],
        settings: dict[str, Any],
        base_prio: float = 0.0,
        open_addrs: Optional[set[str]] = None,
    ) -> bool:
        if not is_valid_sol_address(addr) or addr in SKIP_BASE_TOKENS:
            return False

        # Never waste GMGN quota re-auditing a token that is currently OPEN in Paper Trade
        if open_addrs is None:
            open_addrs = {t["address"] for t in self.db.get_open_paper_trades()}
        if addr in open_addrs:
            return False

        now_m = time.monotonic()
        is_active_wake = any(k in src_tag for k in ("velocity_spike", "reversal_15m", "wakeup"))
        with self._queue_lock:
            if (not is_active_wake) and now_m < self._watch_passive_until.get(addr, 0.0):
                return False
            cd_req = (
                60.0 if ("velocity_spike" in src_tag)
                else (90.0 if ("reversal_15m" in src_tag) else (180.0 if ("wakeup" in src_tag) else self._audit_cooldown_sec))
            )
            if (now_m - self._audited_ts.get(addr, -1e9)) < cd_req:
                return False

        # Never waste GMGN quota or queue slots re-auditing an already-active ARMED / ENTRY_TRIGGERED token!
        if self.db.is_active_scout_pass(addr):
            return False

        if quick_cand is not None:
            passed, _ = quick_screen_candidate(quick_cand, settings)
            if not passed:
                mc = ffloat(quick_cand.get("mc"))
                if ffloat(settings.get("mc_min", 250000)) <= mc <= ffloat(settings.get("mc_max", 15000000)):
                    self._mark_audited(addr, now_m)
                    with self._state_lock:
                        self._session_filtered += 1
                return False

        prio = self._compute_priority(src_tag, quick_cand, base_prio=base_prio)
        src_bucket = src_tag.split(":")[0]
        with self._queue_lock:
            is_new = addr not in self._queued_prio
            if is_new and len(self._queued_prio) >= 35:
                min_addr = min(self._queued_prio, key=self._queued_prio.__getitem__)
                if prio <= self._queued_prio[min_addr]:
                    return False
                self._queued_prio.pop(min_addr, None)
                self._queued_seq.pop(min_addr, None)
                self._queued_tag.pop(min_addr, None)
                self._candidate_sources.pop(min_addr, None)
                if len(self._audit_heap) > 200:
                    self._audit_heap = [x for x in self._audit_heap if x[2] in self._queued_prio]
                    heapq.heapify(self._audit_heap)
            srcs = self._candidate_sources.setdefault(addr, set())
            added_src = src_bucket not in srcs
            srcs.add(src_bucket)
            prev_p = self._queued_prio.get(addr, -1.0)
            prev_tag = self._queued_tag.get(addr, "")
            if is_new:
                eff_prio = prio + (32.0 * (len(srcs) - 1) if len(srcs) >= 2 else 0.0)
            else:
                # B-H5: Always add +32 confluence bonus onto max(prev_p, prio) when a distinct new source arrives!
                eff_prio = max(prev_p, prio) + (32.0 if (added_src and len(srcs) >= 2) else 0.0)

            # B-H5: Preserve active wakeup tags (velocity_spike / wakeup / reversal) so passive trending never strips them!
            prev_is_wake = any(k in prev_tag.lower() for k in ("velocity_spike", "wakeup", "reversal"))
            new_is_wake = any(k in src_tag.lower() for k in ("velocity_spike", "wakeup", "reversal"))
            eff_tag = prev_tag if (prev_is_wake and not new_is_wake) else src_tag

            upgraded = (not is_new) and (eff_prio > prev_p + 1.0)
            if eff_prio > prev_p:
                self._queued_prio[addr] = eff_prio
                self._queued_tag[addr] = eff_tag
                self._heap_seq += 1
                self._queued_seq[addr] = self._heap_seq
                heapq.heappush(self._audit_heap, (-eff_prio, self._heap_seq, addr, eff_tag))
            return is_new or upgraded

    def _fetch_midcap_trending(self, interval: str, settings: dict[str, Any]) -> bool:
        early_on = bool(settings.get("early_discovery_enabled", False))
        mc_min = ffloat(settings.get("mc_min", 250000))
        eff_mc_min = min(mc_min, ffloat(settings.get("early_mc_min", 80000))) if early_on else mc_min
        mc_max = ffloat(settings.get("mc_max", 15000000))
        min_liq = ffloat(settings.get("min_liquidity", 30000))
        eff_min_liq = min(min_liq, ffloat(settings.get("early_min_liquidity", 15000))) if early_on else min_liq
        raw = self.client.market_trending(
            interval,
            mc_min=int(eff_mc_min),
            mc_max=int(mc_max),
            min_liq=int(eff_min_liq),
            filters=["renounced", "frozen", "has_social"],
            limit=60,
        )
        if not isinstance(raw, dict):
            return False
        rank = (raw.get("data") or {}).get("rank") or []
        vol_div = 24.0 if interval == "24h" else (6.0 if interval == "6h" else 1.0)
        open_addrs = {t["address"] for t in self.db.get_open_paper_trades()}
        items: list[dict[str, Any]] = []
        added = 0
        now_tr = time.time()
        for t in rank[:60]:
            a = t.get("address")
            if not a:
                continue
            mc = ffloat(t.get("market_cap"))
            if not (eff_mc_min <= mc <= mc_max):
                continue
            liq = ffloat(t.get("liquidity"))
            bnd = pct_val(t.get("bundler_rate"))
            cts = fint(t.get("creation_timestamp") or t.get("open_timestamp"))
            age_h_tr = max(0.0, (now_tr - cts) / 3600.0) if cts > 0 else None
            if len(items) < 10:
                items.append({
                    "rank": len(items) + 1,
                    "address": a,
                    "symbol": t.get("symbol", "?"),
                    "name": t.get("name", ""),
                    "logo": t.get("logo") or "",
                    "price": ffloat(t.get("price")),
                    "mc": round(mc, 0),
                    "liq": round(liq, 0),
                    "bundler_pct": round(bnd, 1),
                    "chg1h": round(ffloat(t.get("price_change_percent1h")), 1),
                    "visiting": fint(t.get("visiting_count")),
                    "gmgn_url": f"https://gmgn.ai/sol/token/{a}",
                })
            v1_raw = ffloat(t.get("volume_1h"))
            v_est = v1_raw if v1_raw > 0 else (ffloat(t.get("volume")) / vol_div if t.get("volume") is not None else None)
            cand = {
                "symbol": t.get("symbol", "?"),
                "name": t.get("name", ""),
                "logo": t.get("logo") or "",
                "price": ffloat(t.get("price")),
                "mc": mc,
                "liq": liq,
                "holders": fint(t.get("holder_count")),
                "bundler": bnd,
                "top10": pct_val(t.get("top_10_holder_rate")),
                "bot": pct_val(t.get("bot_degen_rate")),
                "dev_hold": pct_val(t.get("dev_team_hold_rate")),
                "rug_ratio": t.get("rug_ratio"),
                "creator_created_count": fint(t.get("creator_created_count")),
                "twitter_del_post_token_count": fint(t.get("twitter_del_post_token_count")),
                "twitter_rename_count": fint(t.get("twitter_rename_count")),
                "vol_1h": v_est,
                "vol_5m": ffloat(t.get("volume_5m")) if t.get("volume_5m") is not None else None,
                "vol_is_avg": (v1_raw <= 0 and interval == "24h"),
                "age_hours": age_h_tr,
                "visiting": fint(t.get("visiting_count")),
                "smart": fint(t.get("smart_degen_count")),
                "kol": fint(t.get("renowned_count")),
                "cto_flag": t.get("cto_flag"),
                "dexscr_update_link": t.get("dexscr_update_link"),
            }
            if self._enqueue_candidate(a, f"trending:{interval}:midcap", cand, settings, base_prio=20.0, open_addrs=open_addrs):
                added += 1

        with self._state_lock:
            if items:
                self.trending_midcap = items
            self.last_scan_ts = int(time.time())
            self.scan_count += 1
            self.state_rev += 1
        top_syms = ", ".join(f"#{x['rank']} {x['symbol']}" for x in items[:4])
        self.log("info", f"Meta Mid-Cap {interval.upper()} diperbarui ({len(items)} ticker, +{added} kandidat): {top_syms or '-'}")
        return True

    def _fetch_hot_searches(self, interval: str, mc_min: int, mc_max: int, settings: dict[str, Any]) -> None:
        early_on = bool(settings.get("early_discovery_enabled", False))
        base_liq = fint(settings.get("min_liquidity", 30000))
        eff_liq = min(base_liq, fint(settings.get("early_min_liquidity", 15000))) if early_on else base_liq
        min_liq = max(5000, eff_liq)
        raw = self.client.market_hot_searches(interval, mc_min=mc_min, mc_max=mc_max, min_liq=min_liq)
        if not isinstance(raw, list) or not raw:
            return
        toks = (raw[0] or {}).get("tokens") or []
        vol_div = 24.0 if interval == "24h" else (6.0 if interval == "6h" else 1.0)
        open_addrs = {t["address"] for t in self.db.get_open_paper_trades()}
        added = 0
        now_hot = time.time()
        for t in toks:
            addr = t.get("address")
            mc_hot = ffloat(t.get("market_cap"))
            if not addr or mc_hot <= 0:
                continue
            cts_hot = fint(t.get("creation_timestamp") or t.get("open_timestamp"))
            age_h_hot = max(0.0, (now_hot - cts_hot) / 3600.0) if cts_hot > 0 else None
            v1_raw = ffloat(t.get("volume_1h"))
            v_est = v1_raw if v1_raw > 0 else (ffloat(t.get("volume")) / vol_div if t.get("volume") is not None else None)
            cand = {
                "symbol": t.get("symbol", "?"),
                "name": t.get("name", ""),
                "logo": t.get("logo") or "",
                "price": ffloat(t.get("price")),
                "mc": ffloat(t.get("market_cap")),
                "liq": ffloat(t.get("liquidity")),
                "holders": fint(t.get("holder_count")),
                "bundler": pct_val(t.get("bundler_rate")),
                "top10": pct_val(t.get("top_10_holder_rate")),
                "bot": pct_val(t.get("bot_degen_rate")),
                "dev_hold": pct_val(t.get("dev_team_hold_rate")),
                "rug_ratio": t.get("rug_ratio"),
                "creator_created_count": t.get("creator_created_count") if t.get("creator_created_count") is not None else None,
                "twitter_del_post_token_count": fint(t.get("twitter_del_post_token_count")),
                "twitter_rename_count": fint(t.get("twitter_rename_count")),
                "vol_1h": v_est,
                "vol_5m": ffloat(t.get("volume_5m")) if t.get("volume_5m") is not None else None,
                "vol_is_avg": (v1_raw <= 0 and interval == "24h"),
                "age_hours": age_h_hot,
                "visiting": fint(t.get("visiting_count")),
                "smart": fint(t.get("smart_degen_count")),
                "kol": fint(t.get("renowned_count")),
                "cto_flag": t.get("cto_flag"),
                "dexscr_update_link": t.get("dexscr_update_link"),
            }
            if self._enqueue_candidate(addr, f"hot_search:{interval}", cand, settings, base_prio=18.0, open_addrs=open_addrs):
                added += 1
        if added:
            self.log("info", f"Hot-Searches {interval.upper()} Mid-Cap: +{added} kandidat masuk antrean.")

    def _fetch_track(self, mode_track: str, settings: dict[str, Any]) -> None:
        raw = self.client.track_kol() if mode_track == "kol" else self.client.track_smartmoney()
        if not isinstance(raw, dict):
            return
        txs = raw.get("list") or []
        mc_min = ffloat(settings.get("mc_min", 250000))
        eff_mc_min = min(mc_min, ffloat(settings.get("early_mc_min", 80000))) if bool(settings.get("early_discovery_enabled", False)) else mc_min
        mc_max = ffloat(settings.get("mc_max", 15000000))
        open_addrs = {t["address"] for t in self.db.get_open_paper_trades()}
        buys_seen = 0
        for tx in txs:
            if (tx.get("side") or "").lower() != "buy":
                continue
            buys_seen += 1
            if buys_seen > 50:
                break
            addr = tx.get("base_address")
            if not addr or addr in SKIP_BASE_TOKENS:
                continue
            tok = tx.get("base_token") or {}
            supply = ffloat(tok.get("total_supply") or tok.get("circulating_supply"))
            price_usd = ffloat(tx.get("price_usd"))
            amt_usd = ffloat(tx.get("amount_usd"))
            mc = (price_usd * supply) if (price_usd > 0 and supply > 0) else ffloat(tok.get("market_cap") or tx.get("market_cap"))
            if eff_mc_min <= mc <= mc_max and amt_usd >= 200.0:
                mi = tx.get("maker_info") or {}
                who = mi.get("twitter_username") or mode_track.upper()
                self._enqueue_candidate(addr, f"{mode_track}_buy:{who}", None, settings, open_addrs=open_addrs)

    def _fetch_dexs_midcap_boosts(self, settings: dict[str, Any]) -> None:
        """FREE DexScreener Boosts Latest/Profiles/Top Solana discovery (0 GMGN quota, 429-aware)."""
        early_on = bool(settings.get("early_discovery_enabled", False))
        if early_on:
            with self._state_lock:
                ep_url, ep_tag = _DEXS_DISC_ENDPOINTS[self._dexs_feed_idx % len(_DEXS_DISC_ENDPOINTS)]
                self._dexs_feed_idx += 1
        else:
            ep_url, ep_tag = "https://api.dexscreener.com/token-boosts/top/v1", "dexs:midcap"
        boosts = self.price_feed.fetch_dexs_json(ep_url, timeout=6)
        if not isinstance(boosts, list):
            return
        sol_addrs = []
        for item in boosts:
            if isinstance(item, dict) and str(item.get("chainId") or "").lower() == "solana":
                ca = str(item.get("tokenAddress") or "").strip()
                if is_valid_sol_address(ca) and ca not in SKIP_BASE_TOKENS and ca not in sol_addrs:
                    sol_addrs.append(ca)
            if len(sol_addrs) >= 28:
                break
        if not sol_addrs:
            return
        pairs = self.price_feed.fetch_dexs_json("https://api.dexscreener.com/tokens/v1/solana/" + ",".join(sol_addrs), timeout=6)
        if not isinstance(pairs, list):
            return
        mc_min = ffloat(settings.get("mc_min", 250000))
        eff_mc_min = min(mc_min, ffloat(settings.get("early_mc_min", 80000))) if early_on else mc_min
        mc_max = ffloat(settings.get("mc_max", 15000000))
        min_liq = ffloat(settings.get("min_liquidity", 30000))
        eff_min_liq = min(min_liq, ffloat(settings.get("early_min_liquidity", 15000))) if early_on else min_liq
        min_watch_vol = ffloat(settings.get("min_watchlist_vol_1h", 3000))

        best: dict[str, dict[str, Any]] = {}
        for p in pairs:
            if not isinstance(p, dict):
                continue
            ca = (p.get("baseToken") or {}).get("address") or ""
            if not ca:
                continue
            liq = ffloat((p.get("liquidity") or {}).get("usd"))
            prev = best.get(ca)
            if prev is None or liq > ffloat((prev.get("liquidity") or {}).get("usd")):
                best[ca] = p

        open_addrs = {t["address"] for t in self.db.get_open_paper_trades()}
        added = 0
        now_ds = time.time()
        for ca, p in best.items():
            mc = ffloat(p.get("marketCap") or p.get("fdv"))
            liq = ffloat((p.get("liquidity") or {}).get("usd"))
            vol_d = p.get("volume") or {}
            v1h = ffloat(vol_d.get("h1"))
            v5m = ffloat(vol_d.get("m5"))
            min_v1h_cand = min(min_watch_vol, 2000.0) if (early_on and mc < mc_min) else min_watch_vol
            if not (eff_mc_min <= mc <= mc_max) or liq < eff_min_liq or v1h < min_v1h_cand:
                continue
            created_ms = ffloat(p.get("pairCreatedAt"))
            age_h = max(0.0, (now_ds - created_ms / 1000.0) / 3600.0) if created_ms > 1_000_000_000_000 else None
            tx_m5 = (p.get("txns") or {}).get("m5") or {}
            cand = {
                "symbol": (p.get("baseToken") or {}).get("symbol") or "?",
                "mc": mc,
                "liq": liq,
                "vol_1h": v1h,
                "vol_5m": v5m,
                "age_hours": age_h,
                "buys_5m": fint(tx_m5.get("buys")),
                "sells_5m": fint(tx_m5.get("sells")),
            }
            if self._enqueue_candidate(ca, ep_tag, cand, settings, base_prio=14.0, open_addrs=open_addrs):
                added += 1
        if added:
            self.log("info", f"DexScreener {ep_tag} (Gratis): +{added} kandidat masuk antrean.")

    def _run_auto_audit(self, addr: str, src_tag: str, settings: dict[str, Any]) -> None:
        self._mark_audited(addr, time.monotonic())
        # Guard: skip if token is OPEN in Paper Trade, manually archived, or closed in Paper within cooldown
        open_addrs = {t["address"] for t in self.db.get_open_paper_trades()}
        if addr in open_addrs:
            return
        pre_existing = self.db.get_audit(addr)
        base_verdict = pre_existing.get("verdict") if pre_existing else None
        base_ts = fint(pre_existing.get("updated_ts")) if pre_existing else None
        if pre_existing and int(pre_existing.get("archived") or 0) == 1:
            return
        # Never re-audit a token already active in ARMED / ENTRY_TRIGGERED (_sniper_tick & _lifecycle_tick manage it live!)
        if pre_existing and pre_existing.get("verdict") == "SCOUT_PASS":
            self._mark_watch_passive(addr, 1800.0)
            return
        rev_hours = max(0.0, ffloat(settings.get("revenge_cooldown_hours", 12.0)))
        prog_cd = bool(settings.get("progressive_loss_cooldown", False))
        max_loss_cap = fint(settings.get("ca_max_loss_entries", 0))
        is_active_wake = any(k in src_tag for k in ("wakeup", "velocity_spike", "reversal_15m"))
        if self.db.in_revenge_cooldown(addr, rev_hours, progressive=prog_cd, max_loss_entries=max_loss_cap)[0]:
            return
        if (not is_active_wake) and self.db.has_recent_closed_paper(addr, within_sec=600):
            return

        # Zero-quota passive skip: if token is ALREADY in WATCHLIST / EARLY_DISCOVERY (not an active wakeup) and fresh live DexScreener
        # ALREADY proves healthy LP, MC bounds & MC/LP ratio while volume is still below any passing gate -> extend
        # passive cooldown without burning GMGN/RPC! (Fail-open NEVER allowed: missing/zero/illiquid LP or MC runs full check!)
        early_on_r = bool(settings.get("early_discovery_enabled", False))
        mc_min = ffloat(settings.get("mc_min", 250000))
        eff_mc_min_r = min(mc_min, ffloat(settings.get("early_mc_min", 80000))) if early_on_r else mc_min
        mc_max = ffloat(settings.get("mc_max", 15000000))
        min_liq = ffloat(settings.get("min_liquidity", 30000))
        eff_min_liq_r = min(min_liq, ffloat(settings.get("early_min_liquidity", 15000))) if early_on_r else min_liq
        min_watch_vol = ffloat(settings.get("min_watchlist_vol_1h", 3000))

        if (not is_active_wake) and pre_existing and pre_existing.get("verdict") in ("WATCHLIST", "EARLY_DISCOVERY"):
            live_chk = self.price_feed.get(addr) or {}
            if _dexs_fresh(live_chk, 240) and ("vol_1h" in live_chk) and ("vol_5m" in live_chk) and ("liquidity" in live_chk):
                lv1 = ffloat(live_chk.get("vol_1h"))
                lv5 = ffloat(live_chk.get("vol_5m"))
                lv6 = ffloat(live_chk.get("vol_6h"))
                llp = ffloat(live_chk.get("liquidity"))
                lv_p = ffloat(live_chk.get("price"))
                sup_chk = ffloat(pre_existing.get("supply")) or (
                    ffloat(pre_existing.get("mc")) / ffloat(pre_existing.get("price"))
                    if ffloat(pre_existing.get("price")) > 0 else 0.0
                )
                lmc = (lv_p * sup_chk) if (lv_p > 0.0 and sup_chk > 0.0) else ffloat(live_chk.get("mc"))
                is_early_prev = early_on_r and pre_existing.get("verdict") == "EARLY_DISCOVERY"
                min_liq_chk = eff_min_liq_r if is_early_prev else min_liq
                mc_min_chk = eff_mc_min_r if is_early_prev else mc_min
                mc_max_chk = mc_min if is_early_prev else mc_max
                min_v1_chk = ffloat(settings.get("min_vol_1h", 25000))
                min_v5_chk = ffloat(settings.get("min_vol_5m", 2000))
                adapt_v1_chk = ffloat(settings.get("adaptive_min_vol_1h", 15000))
                min_v5_ad_chk = min(min_v5_chk, max(750.0, min_v5_chk * 0.50)) if min_v5_chk > 0 else 0.0
                plausible_vol = (
                    (lv1 >= min_v1_chk * 0.85 and lv5 >= min_v5_chk * 0.85)
                    or (
                        adapt_v1_chk > 0
                        and lv1 >= adapt_v1_chk * 0.85
                        and lv5 >= min_v5_ad_chk * 0.85
                        and (llp >= 150_000.0 or lv6 >= 120_000.0)
                    )
                )
                mc_still_ok = (lmc > 0.0) and (mc_min_chk <= lmc <= mc_max_chk)
                lp_still_ok = (llp >= min_liq_chk) and (llp > 0.0) and ((lmc / llp) <= max_mc_lp_for(lmc, llp))
                if (not plausible_vol) and lp_still_ok and mc_still_ok:
                    self._mark_watch_passive(addr, 1800.0)
                    return

        # F-14: Zero-quota DexScreener cache pre-filter for unseen candidates (never hides WATCHLIST rugs!)
        live_pre0 = self.price_feed.get(addr) or {}
        if pre_existing is None and _dexs_fresh(live_pre0, 120) and not is_active_wake:
            lv1_0 = ffloat(live_pre0.get("vol_1h"))
            lv_mc0 = ffloat(live_pre0.get("mc"))
            min_wv0 = min(min_watch_vol, 2000.0) if (early_on_r and 0 < lv_mc0 < mc_min) else min_watch_vol
            min_lp0 = eff_min_liq_r if (early_on_r and 0 < lv_mc0 < mc_min) else min_liq
            if "vol_1h" in live_pre0 and min_wv0 > 0 and lv1_0 < min_wv0 * 0.5:
                self._mark_watch_passive(addr, 1800.0)
                with self._state_lock:
                    self._session_filtered += 1
                return
            if "liquidity" in live_pre0 and ffloat(live_pre0.get("liquidity")) < min_lp0 * 0.7:
                self._mark_watch_passive(addr, 1800.0)
                with self._state_lock:
                    self._session_filtered += 1
                return

        # 1. 70ms FREE DexScreener Pre-Gate for raw Track/Wakeup candidates (0 GMGN quota!)
        if any(k in src_tag for k in ("kol_buy", "smartmoney_buy")):
            ds_q = self.price_feed.fetch_dexs_quick(addr)
            if ds_q:
                dq_mc = ffloat(ds_q.get("mc"))
                is_early_dq = early_on_r and 0 < dq_mc < mc_min
                if dq_mc > 0 and not (eff_mc_min_r * 0.85 <= dq_mc <= mc_max * 1.15):
                    return
                if ("liquidity" in ds_q) and ffloat(ds_q["liquidity"]) < (eff_min_liq_r if is_early_dq else min_liq) * 0.80:
                    return
                min_wv_dq = min(min_watch_vol, 2000.0) if is_early_dq else min_watch_vol
                if ds_q.get("vol_1h", 0) < min_wv_dq:
                    with self._state_lock:
                        self._session_filtered += 1
                    return

        # 2. Optional Solana RPC On-Chain Pre-Check (<150ms, 0 GMGN quota!)
        rpc_url = str(settings.get("solana_rpc_url") or "").strip()
        if rpc_url:
            rpc_res = self.rpc_checker.check_token(rpc_url, addr)
            if rpc_res and not rpc_res["passed"]:
                self._apply_reject_cooldown(addr, list(rpc_res.get("reasons") or []))
                if pre_existing and pre_existing.get("verdict") == "WATCHLIST":
                    if self.db.expire_audit(addr, f"Dicoret RPC Pre-Check: {rpc_res['reasons'][0]}", expected_verdict="WATCHLIST", expected_updated_ts=base_ts):
                        self._bump_state_rev()
                with self._state_lock:
                    self._session_filtered += 1
                self.log("warn", f"RPC Pre-Check DISARING {addr[:6]}…: {rpc_res['reasons'][0]} (0 kuota GMGN)")
                return

        info = self.client.token_info(addr)
        if not isinstance(info, dict) or not info.get("address"):
            return

        price_obj = info.get("price") or {}
        pool_obj = info.get("pool") or {}
        dev_obj = info.get("dev") or {}
        stat_obj = info.get("stat") or {}
        tags_obj = info.get("wallet_tags_stat") or {}
        price = ffloat(price_obj.get("price"))
        supply = ffloat(info.get("circulating_supply") or info.get("total_supply"))
        mc = price * supply if (price > 0 and supply > 0) else 0.0
        liq = ffloat(info.get("liquidity") or pool_obj.get("liquidity"))
        live_snap = self.price_feed.get(addr) or {}
        live_lp_eff: Optional[float] = None
        if "liquidity" in live_snap and _dexs_fresh(live_snap, 180):
            live_lp_snap = ffloat(live_snap.get("liquidity"))
            live_lp_eff = live_lp_snap
            if liq <= 0.0 or live_lp_snap < liq:
                liq = live_lp_snap
        vol_1h = ffloat(price_obj.get("volume_1h"))
        vol_5m = ffloat(price_obj.get("volume_5m"))
        vol_6h = ffloat(price_obj.get("volume_6h"))

        if not (eff_mc_min_r <= mc <= mc_max):
            self._mark_watch_passive(addr, 1800.0)
            pre_oob = self.db.get_audit(addr)
            if pre_oob and pre_oob.get("verdict") in ("WATCHLIST", "EARLY_DISCOVERY") and mc > 0 and (mc > mc_max * 1.25 or mc < eff_mc_min_r * 0.65):
                ct_oob = parse_ct_watchlist(str(settings.get("ct_alpha_watchlist") or ""))
                if not matches_ct_watchlist(ct_oob, addr, str(pre_oob.get("symbol") or "")):
                    if self.db.expire_audit(addr, f"Watchlist kedaluwarsa: MC di luar rentang (${mc:,.0f})", expected_verdict=str(pre_oob.get("verdict")), expected_updated_ts=base_ts):
                        self._mark_watch_passive(addr, 3600.0)
                        self._bump_state_rev()
            return

        bundler_pct = pct_val(stat_obj.get("top_bundler_trader_percentage"))
        bot_pct = pct_val(stat_obj.get("top_bot_degen_percentage") or stat_obj.get("bot_degen_rate"))
        top10_stat = pct_val(stat_obj.get("top_10_holder_rate") or dev_obj.get("top_10_holder_rate"))
        dev_hold = max(pct_val(stat_obj.get("dev_team_hold_rate")), pct_val(stat_obj.get("creator_hold_rate")))
        rug_ratio = pct_val(dev_obj.get("rug_ratio") or stat_obj.get("creator_rug_ratio") or info.get("rug_ratio"))
        cre_cnt = fint(stat_obj.get("creator_created_count"))
        del_post = fint(dev_obj.get("twitter_del_post_token_count"))
        renames = len(dev_obj.get("twitter_name_change_history") or [])
        holders_c = fint(info.get("holder_count") or stat_obj.get("holder_count"))

        fast_reds, _, _ = evaluate_kill_switches(
            stage="fast",
            mc=mc,
            liq=liq,
            vol_1h=vol_1h if min_watch_vol > 0 else None,
            bundler_pct=bundler_pct,
            bot_pct=bot_pct,
            top10_pct=top10_stat,
            dev_hold_pct=dev_hold,
            rug_ratio_pct=rug_ratio,
            cre_cnt=cre_cnt,
            del_post=del_post,
            renames=renames,
            holders=holders_c,
            settings=settings,
            holders_missing=True,
            cto_flag=bool(dev_obj.get("cto_flag")),
            dexscr_upd=bool(dev_obj.get("dexscr_update_link")),
        )

        existing_db = self.db.get_audit(addr)
        if fast_reds:
            sym_r = str(info.get("symbol") or "?")
            if existing_db and existing_db.get("verdict") in ("SCOUT_PASS", "ENTERED") and (
                base_verdict != existing_db.get("verdict") or fint(existing_db.get("updated_ts")) != base_ts
            ):
                return
            self._apply_reject_cooldown(addr, fast_reds)
            if base_verdict in ("SCOUT_PASS", "WATCHLIST", "EARLY_DISCOVERY"):
                if self.db.expire_audit(
                    addr,
                    f"Dicoret saat audit ulang: {fast_reds[0]}",
                    expected_verdict=base_verdict,
                    expected_updated_ts=base_ts,
                ):
                    self._bump_state_rev()
            else:
                with self._state_lock:
                    self._session_filtered += 1
            self.log("warn", f"DISARING {sym_r} (${mc:,.0f}): {fast_reds[0]}")
            return

        # 3. Quota Turbo: Defer security+holders (+2 GMGN calls & 0 Gecko calls!) if vol, sell-flow, or fuel is clearly insufficient!
        live_pre = self.price_feed.get(addr) or {}
        eff_vol_6h = max(vol_6h, ffloat(live_pre.get("vol_6h")) if _dexs_fresh(live_pre, 180) else 0.0)
        buy_v1h = ffloat(price_obj.get("buy_volume_1h"))
        sell_v1h = ffloat(price_obj.get("sell_volume_1h"))
        buys_1h = fint(price_obj.get("buys_1h"))
        sells_1h = fint(price_obj.get("sells_1h"))
        buys_5m_pre = fint(price_obj.get("buys_5m") or live_pre.get("buys_5m"))
        sells_5m_pre = fint(price_obj.get("sells_5m") or live_pre.get("sells_5m"))
        ts_c_pre = fint(live_pre.get("pair_created_ts") or info.get("creation_timestamp") or info.get("open_timestamp"))
        age_hours_pre = max(0.0, (time.time() - ts_c_pre) / 3600.0) if ts_c_pre > 0 else None
        is_early_band = early_on_r and (eff_mc_min_r <= mc < mc_min)
        disc_phase = "early" if is_early_band else "confirmed"
        sell_heavy_pre = (
            (sell_v1h > 0 and (buy_v1h <= 0 or sell_v1h > buy_v1h * 1.45))
            or (sell_v1h <= 0 and buy_v1h <= 0 and sells_1h >= 12 and sells_1h > buys_1h * 1.6)
        )
        sm_w = fint(tags_obj.get("smart_wallets"))
        kol_w = fint(tags_obj.get("renowned_wallets"))
        vis_c = fint(info.get("visiting_count"))
        ct_set = parse_ct_watchlist(str(settings.get("ct_alpha_watchlist") or ""))
        ct_hit = matches_ct_watchlist(ct_set, addr, str(info.get("symbol") or ""))
        existing_has_cex = bool(existing_db and ((existing_db.get("detail") or {}).get("cex_names")))
        cex_fuel_pre = existing_has_cex and (sm_w >= 5 or vis_c >= 15)
        holders_pre_ok = holders_c >= (200 if is_early_band else 800)
        has_fuel_pre = (
            (
                (sm_w >= 2 or kol_w >= 1 or vis_c >= 15 or ct_hit or (buys_5m_pre >= 6 and buys_5m_pre >= sells_5m_pre))
                if is_early_band
                else ((sm_w >= 15) or (kol_w >= 2) or (vis_c >= 40) or ct_hit or cex_fuel_pre)
            )
            and holders_pre_ok
        )
        vol_ok_pre, _, _ = passes_volume_gate(
            vol_1h, vol_5m, eff_vol_6h, liq, buy_v1h, sell_v1h, settings,
            age_hours=age_hours_pre, mc=mc, discovery_phase=disc_phase,
            buys_5m=buys_5m_pre, sells_5m=sells_5m_pre,
        )
        low_vol_pre = not vol_ok_pre

        # B-M2: Break Quota-Turbo Catch-22 for established $1M+ CEX mid-caps with healthy volume & activity (reused in step 4!)
        pre_holders = None
        if (
            not low_vol_pre
            and not sell_heavy_pre
            and not has_fuel_pre
            and holders_pre_ok
            and (sm_w >= 5 or vis_c >= 15)
            and mc >= 1_000_000.0
            and not existing_has_cex
            and self.client.limiter.status()["remaining"] >= 5
        ):
            pre_holders = self.client.token_holders(addr, limit=15)
            if pre_holders is None and self.client.limiter.cooldown_remaining() > 0:
                return
            if pre_holders is not None:
                h_pre_chk = analyze_top15_holders(pre_holders)
                if h_pre_chk.get("cex_names"):
                    has_fuel_pre = True

        if low_vol_pre or sell_heavy_pre or not has_fuel_pre:
            if existing_db and existing_db.get("verdict") in ("SCOUT_PASS", "ENTERED"):
                self._mark_watch_passive(addr, 1800.0)
                return
            # NEVER clobber an existing full WATCHLIST or closed Paper Trade forensic audit with a watch-lite stub!
            if existing_db and not bool((existing_db.get("detail") or {}).get("deferred_security")):
                if existing_db.get("verdict") == "WATCHLIST" or (
                    existing_db.get("verdict") == "EXPIRED" and self.db.has_paper_trade(addr)
                ):
                    self._mark_watch_passive(addr, 1800.0)
                    return
            audit = evaluate_deep_audit(
                info=info, sec=None, holders_data=None,
                settings=settings, source_tag=f"{src_tag} (watch-lite)",
                manual_mode=False,
                kline_15m_data=None,
                deferred_security=True,
                live_vol_6h=eff_vol_6h,
                live_liq=live_lp_eff,
            )
            if audit["verdict"] == "REJECTED":
                self._apply_reject_cooldown(addr, list(audit.get("reasons") or []))
                with self._state_lock:
                    self._session_filtered += 1
                why_r = audit["reasons"][0] if audit["reasons"] else "Gagal kill-switch"
                self.log("warn", f"DISARING {audit['symbol']} (${mc:,.0f}): {why_r}")
                return
            audit["verdict"] = "EARLY_DISCOVERY" if is_early_band else "WATCHLIST"
            audit["entry_stage"] = "NONE"
            self.db.upsert_audit(audit, preserve_signal_on_reaudit=False, preserve_updated_ts=True)
            self._mark_watch_passive(addr, 1800.0)
            with self._state_lock:
                self._manual_cache.pop(addr, None)
            self.clear_peak_cache(addr)
            self._bump_state_rev()
            why_w = audit["reasons"][0] if audit["reasons"] else "Menunggu volume/bensin"
            self.log("info", f"Watchlist Hemat {audit['symbol']} (${mc:,.0f}, {audit.get('hold_tag') or 'PANTAU'}): {why_w}")
            return

        # 4. Full Deep Audit with PARALLEL Non-GMGN I/O (15m OHLCV on _io_pool + Web check on dedicated _web_pool!)
        pool = info.get("biggest_pool_address") or pool_obj.get("pool_address") or ""
        fut_narr = self._web_pool.submit(self._build_narrative, info, settings)
        fut_ohlcv_15m = self._io_pool.submit(self.price_feed.fetch_ohlcv_15m, pool, 64) if pool else None

        sec = self.client.token_security(addr)
        if sec is None and self.client.limiter.cooldown_remaining() > 0:
            return  # Abort cleanly during 429 cooldown without wasting holders call or writing DATA KURANG
        holders = pre_holders if pre_holders is not None else self.client.token_holders(addr, limit=15)
        if holders is None and self.client.limiter.cooldown_remaining() > 0:
            return
        try:
            narr = fut_narr.result(timeout=6.0)
        except Exception:
            narr = {}
        try:
            ohlcv_15m = fut_ohlcv_15m.result(timeout=6.0) if fut_ohlcv_15m else []
        except Exception:
            ohlcv_15m = []
        live_pre = self.price_feed.get(addr) or live_pre
        eff_vol_6h = max(vol_6h, ffloat(live_pre.get("vol_6h")) if _dexs_fresh(live_pre, 180) else 0.0)
        pair_created_ts = fint(live_pre.get("pair_created_ts"))

        existing_is_full_protected = (
            existing_db is not None
            and not bool((existing_db.get("detail") or {}).get("deferred_security"))
            and (
                existing_db.get("verdict") == "WATCHLIST"
                or (existing_db.get("verdict") == "EXPIRED" and self.db.has_paper_trade(addr))
            )
        )
        if ((existing_db is not None and existing_db.get("verdict") in ("SCOUT_PASS", "ENTERED")) or existing_is_full_protected) and (sec is None or holders is None):
            return

        audit = evaluate_deep_audit(
            info=info,
            sec=sec,
            holders_data=holders,
            settings=settings,
            source_tag=src_tag,
            manual_mode=False,
            kline_data=None,
            kline_15m_data=ohlcv_15m if ohlcv_15m else None,
            narrative=narr,
            pair_created_ts=pair_created_ts,
            live_vol_6h=eff_vol_6h,
            live_liq=live_lp_eff,
        )
        # Also block empty non-None GMGN responses (holders={"list": []} or sec={}) from overwriting protected forensic audits!
        if (
            ((existing_db is not None and existing_db.get("verdict") in ("SCOUT_PASS", "ENTERED")) or existing_is_full_protected)
            and bool((audit.get("detail") or {}).get("fail_closed"))
        ):
            return
        sym = audit["symbol"]
        if audit["verdict"] == "REJECTED":
            cur_rej = self.db.get_audit(addr)
            if cur_rej and cur_rej.get("verdict") in ("SCOUT_PASS", "ENTERED") and (
                base_verdict != cur_rej.get("verdict") or fint(cur_rej.get("updated_ts")) != base_ts
            ):
                return
            why = audit["reasons"][0] if audit["reasons"] else "Gagal kill-switch"
            self._apply_reject_cooldown(addr, list(audit.get("reasons") or []))
            if base_verdict in ("SCOUT_PASS", "WATCHLIST", "EARLY_DISCOVERY"):
                if self.db.expire_audit(
                    addr,
                    f"Dicoret saat audit ulang: {why}",
                    expected_verdict=base_verdict,
                    expected_updated_ts=base_ts,
                ):
                    self._bump_state_rev()
            else:
                with self._state_lock:
                    self._session_filtered += 1
            self.log("warn", f"DISARING {sym} (${audit['mc']:,.0f}): {why}")
            return

        cur_up = self.db.get_audit(addr)
        if cur_up and cur_up.get("verdict") in ("SCOUT_PASS", "ENTERED") and base_verdict not in ("SCOUT_PASS", "ENTERED"):
            return
        is_new_pass = self.db.upsert_audit(
            audit, preserve_signal_on_reaudit=False, preserve_updated_ts=(audit["verdict"] in ("WATCHLIST", "EARLY_DISCOVERY"))
        )
        with self._state_lock:
            self._manual_cache.pop(addr, None)
        if is_new_pass or (existing_db is not None and existing_db.get("verdict") != audit["verdict"]):
            self.clear_peak_cache(addr)
        k15_a = (audit.get("detail") or {}).get("kline_15m") or {}
        if fint(k15_a.get("candles")) >= 8 and ffloat(k15_a.get("support_12h")) > 0:
            self._put_kline_cache(f"{addr}:15m", 45.0, k15_a)
        self._bump_state_rev()
        min_alert_sc = fint(settings.get("min_alert_score", 76))

        if audit["verdict"] == "SCOUT_PASS":
            self._mark_watch_passive(addr, 1800.0)
            stage = audit.get("entry_stage", "ENTRY_TRIGGERED")
            if stage == "ARMED":
                self.log(
                    "info",
                    f"🎯 SIAP BIDIK (ARMED): {sym} (MC ${audit['mc']:,.0f}, Aman {audit['safety_score']}/Bensin {audit['fuel_score']}, {audit['timing_status']})",
                )
            else:
                self.log(
                    "ok",
                    f"🚀 ENTRY SIAP MID-CAP: {sym} (MC ${audit['mc']:,.0f}, LP ${audit['liquidity']:,.0f}, Aman {audit['safety_score']}/Bensin {audit['fuel_score']}, Skor {audit['score']})",
                )
                if is_new_pass:
                    with self._state_lock:
                        self.alert_seq += 1
                        self.last_alert = {
                            "seq": self.alert_seq,
                            "symbol": sym,
                            "address": addr,
                            "mc": audit["mc"],
                            "score": audit["score"],
                            "stage": "ENTRY_TRIGGERED",
                            "ts": int(time.time()),
                        }
                    if settings.get("auto_paper_trade", True):
                        # ENG-P1-01: Resolve fresh live quote (and guard slippage) before opening direct auto-audit paper trade
                        ok_q, entry_p, entry_mc, eff_liq, q_err = self._resolve_live_entry_quote(
                            addr, audit, max_price_age=180, max_dexs_age=240, max_audit_age=180
                        )
                        if not ok_q:
                            self.log("info", f"Auto Paper {sym} dilewati: {q_err}")
                        else:
                            max_jump = max(18.0, ffloat(settings.get("max_dist_support_pct", 32.0)) * 0.6)
                            aud_p = ffloat(audit.get("price"))
                            if aud_p > 0 and ((entry_p / aud_p) - 1.0) * 100.0 > max_jump:
                                self.log("info", f"Auto Paper {sym} dilewati: harga live melonjak >{max_jump:.0f}% di atas quote audit.")
                            else:
                                pt = self.db.open_paper_trade(
                                    audit, settings, live_price=entry_p, live_mc=entry_mc, live_liq=eff_liq, is_auto=True
                                )
                                if pt:
                                    self._bump_state_rev()
                                    self.log("ok", f"Paper Trade Mid-Cap dibuka: {sym} ${pt['initial_usd']:.0f} @ MC ${pt['entry_mc']:,.0f} (keluar dari Entry Siap)")
                                elif self.db.last_paper_error:
                                    self.log("info", f"Auto Paper {sym} dilewati: {self.db.last_paper_error}")
                    if audit["score"] >= min_alert_sc:
                        msg = format_scout_message(audit, stage_label="ENTRY MID-CAP TERKONFIRMASI")
                        self._send_alert_async(settings, msg)
        elif audit["verdict"] == "EARLY_DISCOVERY":
            self._mark_watch_passive(addr, 1800.0)
            self.log("info", f"🌱 Early Discovery {sym} (${audit['mc']:,.0f}, LP ${audit['liquidity']:,.0f}, Aman {audit['safety_score']}/Bensin {audit['fuel_score']})")
        else:
            self._mark_watch_passive(addr, 1800.0)
            self.log("info", f"Watchlist {sym} (${audit['mc']:,.0f}, {audit.get('hold_tag') or 'PANTAU'}, Aman {audit['safety_score']}/Bensin {audit['fuel_score']})")

    def _enrich_audit_live(self, a: dict[str, Any], settings: dict[str, Any], open_paper_addrs: Optional[set[str]] = None) -> dict[str, Any]:
        item = dict(a)
        addr = item["address"]
        live = self.price_feed.get(addr)
        base_p = ffloat(item.get("signal_price")) or ffloat(item.get("price"))
        audit_p = ffloat(item.get("price"))
        audit_mc = ffloat(item.get("mc"))
        supply = ffloat(item.get("supply")) or (audit_mc / audit_p if audit_p > 0 else 0.0)

        live_p = ffloat((live or {}).get("price")) or audit_p
        if live_p > 0 and supply > 0:
            live_mc = live_p * supply
        else:
            live_mc = ffloat((live or {}).get("mc")) or audit_mc

        mult = (live_p / base_p) if (base_p > 0 and live_p > 0) else 1.0
        delta_pct = (mult - 1.0) * 100.0
        plan = (item.get("detail") or {}).get("plan") or {}
        sl_pct = ffloat(plan.get("sl_pct") or settings.get("sl_pct", 20.0))

        if item.get("archived"):
            live_status = "ARCHIVED"
        elif item.get("verdict") == "EXPIRED":
            live_status = "EXPIRED"
        elif item.get("verdict") == "ENTERED":
            live_status = "IN_PAPER"
        elif item.get("entry_stage") == "ARMED":
            live_status = "ARMED"
        elif mult >= 3.0:
            live_status = "3X_HIT"
        elif mult >= 2.0:
            live_status = "2X_HIT"
        elif delta_pct <= -sl_pct:
            live_status = "SL_HIT"
        else:
            live_status = "LIVE"

        item["live_price"] = live_p
        item["live_mc"] = round(live_mc, 2)
        item["live_mult"] = round(mult, 2)
        item["live_delta_pct"] = round(delta_pct, 1)
        item["peak_mult"] = round(max(ffloat(item.get("peak_mult"), 1.0), mult), 2)
        item["live_status"] = live_status
        item["in_paper"] = bool(open_paper_addrs and addr in open_paper_addrs)
        item["hold_tag"] = str(item.get("hold_tag") or (item.get("detail") or {}).get("hold_tag") or "")
        item["live_source"] = (live or {}).get("source", "GMGN")
        item["live_ts"] = (live or {}).get("ts", item.get("updated_ts", 0))
        if live:
            if _dexs_fresh(live, 240):
                if "liquidity" in live:
                    item["live_liquidity"] = round(ffloat(live["liquidity"]), 2)
                if "vol_1h" in live and ffloat(live.get("vol_1h")) > 0:
                    item["live_vol_1h"] = round(ffloat(live["vol_1h"]), 2)
                if "chg_5m" in live:
                    item["live_chg_5m"] = round(ffloat(live["chg_5m"]), 1)
                if "chg_1h" in live:
                    item["live_chg_1h"] = round(ffloat(live["chg_1h"]), 1)
                if "chg_6h" in live:
                    item["live_chg_6h"] = round(ffloat(live["chg_6h"]), 1)
                if "buys_5m" in live:
                    item["live_buys_5m"] = fint(live.get("buys_5m"))
                    item["live_sells_5m"] = fint(live.get("sells_5m"))
            if live.get("pair_address"):
                item["pair_address"] = live["pair_address"]
        item["spark"] = [p for _, p in self.price_feed.get_history(addr)[-24:]]
        return item

    def _enrich_trending_ribbon(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for t in items:
            row = dict(t)
            live = self.price_feed.get(t["address"])
            if live and live.get("price", 0) > 0:
                p = float(live["price"])
                orig_p = ffloat(t.get("price"))
                orig_mc = ffloat(t.get("mc"))
                if orig_p > 0 and orig_mc > 0:
                    row["mc"] = round(orig_mc * (p / orig_p), 0)
                elif ffloat(live.get("mc")) > 0:
                    row["mc"] = round(ffloat(live["mc"]), 0)
                row["price"] = p
                if _dexs_fresh(live, 240) and "chg_5m" in live:
                    row["chg5m"] = round(ffloat(live["chg_5m"]), 1)
            out.append(row)
        return out

    def delta_snapshot(self, focus_ca: str = "") -> dict[str, Any]:
        """Zero-SQLite RAM-only ~2-4 KB SSE delta packet for 2s browser live updates."""
        if focus_ca:
            self.set_focus(focus_ca)
        self.ensure_threads_alive()
        now_m = time.monotonic()
        with self._state_lock:
            s_rev = self.state_rev
            active_tr = list(self.trending_midcap)
            active_focus = self._focus_ca if (self._focus_ca and (now_m - self._focus_ts) < 300.0) else ""
            f_ca = focus_ca or active_focus
            tracked = set(self._active_tracked)
            sup_map = dict(self._supply_map)

        if f_ca:
            tracked.add(f_ca)
        for tr in active_tr:
            tracked.add(tr["address"])

        prices_out: dict[str, Any] = {}
        for addr in tracked:
            live = self.price_feed.get(addr)
            if not live or live.get("price", 0) <= 0:
                continue
            p = float(live["price"])
            sup = sup_map.get(addr, 0.0)
            mc = round(p * sup, 2) if sup > 0 else round(ffloat(live.get("mc")), 2)
            ds_ok_d = _dexs_fresh(live, 240)
            prices_out[addr] = {
                "p": p,
                "mc": mc,
                "lp": round(ffloat(live["liquidity"]), 2) if (ds_ok_d and "liquidity" in live) else None,
                "v1h": round(ffloat(live["vol_1h"]), 2) if (ds_ok_d and "vol_1h" in live and ffloat(live["vol_1h"]) > 0) else None,
                "c5": round(ffloat(live["chg_5m"]), 1) if (ds_ok_d and "chg_5m" in live) else None,
                "c1": round(ffloat(live["chg_1h"]), 1) if (ds_ok_d and "chg_1h" in live) else None,
                "c6": round(ffloat(live["chg_6h"]), 1) if (ds_ok_d and "chg_6h" in live) else None,
                "ts": live.get("ts", 0),
                "src": live.get("source", ""),
            }

        tr_deltas = {}
        for tr in self._enrich_trending_ribbon(active_tr):
            tr_deltas[tr["address"]] = {
                "mc": tr.get("mc", 0),
                "chg5m": tr.get("chg5m", tr.get("chg1h", 0)),
            }

        return {
            "ts": int(time.time()),
            "delta_seq": self.price_feed.get_delta_seq(),
            "state_rev": s_rev,
            "rate_limit": self.client.limiter.status(),
            "price_feed": self.price_feed.status(),
            "prices": prices_out,
            "trending": tr_deltas,
        }

    def snapshot(self, focus_ca: str = "") -> dict[str, Any]:
        if focus_ca:
            self.set_focus(focus_ca)
        self.ensure_threads_alive()
        settings = self.db.get_settings()

        with self._state_lock:
            active_tr = list(self.trending_midcap)
            logs = list(self.logs)
            alert_seq = self.alert_seq
            last_alert = self.last_alert
            s_rev = self.state_rev
            is_running = self.running
            is_paused = self.paused
            scan_cnt = self.scan_count
            last_scan = self.last_scan_ts
            manuals_copy = list(self._manual_cache.values())
            filtered_cnt = self._session_filtered
        with self._queue_lock:
            q_len = len(self._queued_prio)

        all_paper_full = self.db.list_all_paper_trades(limit=None, hydrate_events=False)
        opens = [t for t in all_paper_full if t["status"] == "OPEN"]
        open_addrs = {t["address"] for t in opens}
        all_paper = self.db.hydrate_paper_rows(all_paper_full[:80])

        sigs = [
            self._enrich_audit_live(a, settings, open_addrs)
            for a in self.db.list_audits("SCOUT_PASS", limit=30, entry_stage="ENTRY_TRIGGERED")
            if a["address"] not in open_addrs
        ]
        armed = [
            self._enrich_audit_live(a, settings, open_addrs)
            for a in self.db.list_audits("SCOUT_PASS", limit=25, entry_stage="ARMED")
            if a["address"] not in open_addrs
        ]
        watch = [
            self._enrich_audit_live(a, settings, open_addrs)
            for a in self._get_watchlist_prioritized(settings, limit=40)
            if a["address"] not in open_addrs
        ]
        early_disc = [
            self._enrich_audit_live(a, settings, open_addrs)
            for a in self.db.list_audits("EARLY_DISCOVERY", limit=40)
            if a["address"] not in open_addrs
        ]
        hist = [self._enrich_audit_live(a, settings, open_addrs) for a in self.db.list_history(limit=60)]
        manuals = {a["address"]: self._enrich_audit_live(a, settings, open_addrs) for a in manuals_copy}
        present_addrs = {a["address"] for a in (sigs + armed + watch + early_disc + hist)} | set(manuals.keys())
        missing_pa = [pt["address"] for pt in all_paper if pt["address"] not in present_addrs]
        batch_pa = self.db.get_audits_by_addresses(missing_pa)
        paper_audits: dict[str, Any] = {
            pa: self._enrich_audit_live(db_a, settings, open_addrs)
            for pa, db_a in batch_pa.items()
        }

        pipe = self.db.pipeline_counts()
        pipe["signals"] = len(sigs)
        pipe["armed"] = len(armed)
        pipe["watchlist"] = len(watch)
        pipe["early_discovery"] = len(early_disc)
        pipe["paper_open"] = len(opens)
        pipe["filtered"] = filtered_cnt
        pipe["scanned"] = pipe["watchlist"] + pipe["early_discovery"] + pipe["armed"] + pipe["signals"] + pipe["history"] + len(opens) + filtered_cnt

        return {
            "version": APP_VERSION,
            "trading_mode": MODE_MIDCAP,
            "state_rev": s_rev,
            "server_ts": int(time.time()),
            "running": is_running,
            "paused": is_paused,
            "scan_count": scan_cnt,
            "last_scan_ts": last_scan,
            "queue_len": q_len,
            "rate_limit": self.client.limiter.status(),
            "price_feed": self.price_feed.status(),
            "rpc_status": self.rpc_checker.status(str(settings.get("solana_rpc_url") or "")),
            "cli_stats": self.client.stats(),
            "alert_seq": alert_seq,
            "last_alert": last_alert,
            "pipeline": pipe,
            "trending_1h": self._enrich_trending_ribbon(active_tr),
            "signals": sigs,
            "armed": armed,
            "watchlist": watch,
            "early_discovery": early_disc,
            "discovery_metrics": self.db.discovery_metrics(settings),
            "history": hist,
            "manual_audits": manuals,
            "paper_audits": paper_audits,
            "paper_trades": all_paper,
            "paper_summary": self.db.paper_summary(settings, trades=all_paper_full),
            "circuit_breaker": self.db.get_circuit_breaker_state(settings),
            "analytics": self.db.paper_analytics(trades=all_paper_full),
            "settings": self.db.get_public_settings(),
            "logs": logs,
        }

    def health_status(self) -> dict[str, Any]:
        """Authoritative liveness + heartbeat freshness + SQLite probe for /healthz."""
        now_m = time.monotonic()
        with self._state_lock:
            running = self.running
            stopping = self._stop_evt.is_set()
            paused = self.paused
            r_alive = self._thread.is_alive() if self._thread is not None else (not running)
            p_alive = self._price_thread.is_alive() if self._price_thread is not None else (not running)
            r_hb = self._radar_hb
            p_hb = self._price_hb
            r_age = round(now_m - r_hb, 1) if r_hb > 0 else 0.0
            p_age = round(now_m - p_hb, 1) if p_hb > 0 else 0.0
        db_ok = True
        try:
            db_ok = bool(self.db.journal_mode())
        except Exception:
            db_ok = False
        stale_price = bool(running and p_hb > 0 and p_age > 90.0)
        stale_radar = bool(running and not paused and r_hb > 0 and r_age > 240.0)
        ok = (not stopping) and db_ok and ((not running) or (r_alive and p_alive and not stale_price and not stale_radar))
        return {
            "ok": ok,
            "status": "ok" if ok else "degraded",
            "version": APP_VERSION,
            "db_ok": db_ok,
            "radar_alive": r_alive,
            "price_alive": p_alive,
            "radar_hb_age_sec": r_age,
            "price_hb_age_sec": p_age,
        }

    def diagnostics(self) -> dict[str, Any]:
        """Authenticated read-only diagnostics payload for GET /api/diagnostics."""
        h = self.health_status()
        now_m = time.monotonic()
        with self._state_lock:
            uptime_sec = round(max(0.0, now_m - self._started_at), 1)
            d_paused = self.paused
            d_scans = self.scan_count
            d_last_scan = self.last_scan_ts
            err_cnt = self._error_count
            restarts = self._thread_restarts
            manual_cnt = len(self._manual_cache)
            peak_cnt = len(self._peak_cache)
            tracked_cnt = len(self._active_tracked)
            lp_strikes = len(self._lp_drain_strikes)
        with self._queue_lock:
            q_len = len(self._queued_prio)
            aud_ts_cnt = len(self._audited_ts)
            passive_cnt = len(self._watch_passive_until)
            kline_cnt = len(self._kline_cache)
        db_bytes = 0
        wal_bytes = 0
        try:
            if os.path.exists(self.db.db_path):
                db_bytes = os.path.getsize(self.db.db_path)
            wal_p = self.db.db_path + "-wal"
            if os.path.exists(wal_p):
                wal_bytes = os.path.getsize(wal_p)
        except OSError:
            pass
        return {
            "ok": h["ok"],
            "version": APP_VERSION,
            "mode": MODE_MIDCAP,
            "uptime_sec": uptime_sec,
            "health": h,
            "paused": d_paused,
            "scan_count": d_scans,
            "last_scan_ts": d_last_scan,
            "error_count": err_cnt,
            "thread_restarts": restarts,
            "gmgn_cli_bin": self.client.cli_bin,
            "cli_stats": self.client.stats(),
            "rate_limit": self.client.limiter.status(),
            "price_feed": self.price_feed.status(),
            "caches": {
                "queue_len": q_len,
                "audited_ts": aud_ts_cnt,
                "watch_passive": passive_cnt,
                "kline_cache": kline_cnt,
                "manual_cache": manual_cnt,
                "peak_cache": peak_cnt,
                "active_tracked": tracked_cnt,
                "lp_drain_strikes": lp_strikes,
            },
            "db": {
                "path": os.path.basename(self.db.db_path),
                "journal_mode": self.db.journal_mode(),
                "size_bytes": db_bytes,
                "wal_bytes": wal_bytes,
            },
        }
