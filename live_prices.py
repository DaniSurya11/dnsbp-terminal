"""Free multi-source Solana real-time 2.5s price engine + GeckoTerminal 15m/5m OHLCV (V4.3.4, rate-limited & Base58-safe)."""

import json
import logging
import threading
import time
import urllib.parse
from collections import deque
from typing import Any, Optional

from net_utils import (
    APP_USER_AGENT,
    ffloat as _ff,
    fint as _fi,
    is_valid_sol_address,
    pinned_http_request,
    redact_url,
)

logger = logging.getLogger("dnsbp.live_prices")
SOL_MINT = "So11111111111111111111111111111111111111112"


def _valid_addr(s: str) -> str:
    a = (s or "").strip()
    return a if is_valid_sol_address(a) else ""


def _get_json_status(url: str, timeout: int = 6) -> tuple[Optional[Any], int]:
    """DNS-pinned, IPv4-first JSON GET helper (NET-P1-05)."""
    try:
        code, raw = pinned_http_request(
            url,
            method="GET",
            headers={
                "User-Agent": APP_USER_AGENT,
                "Accept": "application/json",
            },
            max_bytes=1_000_000,
            max_redirects=1,
            wall_timeout=float(timeout),
        )
        if not raw or code < 200 or code >= 300:
            return None, int(code)
        data = json.loads(raw.decode("utf-8", errors="replace"))
        return data, int(code)
    except Exception:
        return None, 0


class LivePriceFeed:
    """Maintains 2.5-second live prices, rolling history, and rate-limited free 15m/5m OHLCV."""

    def __init__(self):
        self._lock = threading.Lock()
        self.prices: dict[str, dict[str, Any]] = {}
        self.history: dict[str, deque[tuple[int, float]]] = {}
        self._ohlcv_cache: dict[str, tuple[float, float, list[dict[str, float]]]] = {}
        self._gt_calls: deque[float] = deque()
        self._gt_cooldown_until: float = 0.0
        self._dexs_cooldown_until: float = 0.0
        self._jup_cooldown_until: float = 0.0
        self._last_gt_price_at: float = -1e9
        self._net_err_last_log: dict[str, float] = {}
        self.sol_usd: float = 0.0
        self.last_source: str = "init"
        self.last_ok_ts: int = 0
        self.total_ticks: int = 0
        self.delta_seq: int = 0
        self._last_dexs_at: float = -1e9

    def _log_net_err(self, provider: str, status: int, url: str) -> None:
        now_m = time.monotonic()
        with self._lock:
            if (now_m - self._net_err_last_log.get(provider, -1e9)) < 60.0:
                return
            self._net_err_last_log[provider] = now_m
        logger.warning("[NET-ERR] %s failed (status=%s, url=%s) — cooldown aktif", provider, status, redact_url(url))

    def _acquire_gecko_slot(self, max_per_min: int = 18) -> bool:
        now_m = time.monotonic()
        with self._lock:
            if now_m < self._gt_cooldown_until:
                return False
            while self._gt_calls and (now_m - self._gt_calls[0]) >= 60.0:
                self._gt_calls.popleft()
            if len(self._gt_calls) >= max_per_min:
                return False
            self._gt_calls.append(now_m)
            return True

    def _trigger_gecko_cooldown(self, seconds: float = 60.0) -> None:
        until = time.monotonic() + max(15.0, float(seconds))
        with self._lock:
            if until > self._gt_cooldown_until:
                self._gt_cooldown_until = until

    def fetch_dexs_json(self, url: str, timeout: int = 6) -> Optional[Any]:
        """DexScreener GET helper that shares the global 429 cooldown breaker."""
        now_m = time.monotonic()
        with self._lock:
            if now_m < self._dexs_cooldown_until:
                return None
        data, st = _get_json_status(url, timeout=timeout)
        if st == 429:
            with self._lock:
                self._dexs_cooldown_until = max(self._dexs_cooldown_until, time.monotonic() + 35.0)
            return None
        return data

    def fetch_dexs_quick(self, address: str) -> Optional[dict[str, Any]]:
        """Single-token 70ms DexScreener pre-gate / free fallback (0 GMGN quota, 429-aware)."""
        addr = _valid_addr(address)
        if not addr:
            return None
        ds = self.fetch_dexs_json(f"https://api.dexscreener.com/tokens/v1/solana/{urllib.parse.quote(addr, safe='')}", timeout=5)
        if not isinstance(ds, list) or not ds:
            return None
        best = max(
            (p for p in ds if isinstance(p, dict) and (p.get("baseToken") or {}).get("address") == addr),
            key=lambda p: _ff((p.get("liquidity") or {}).get("usd")),
            default=None,
        )
        if not best:
            return None
        bt = best.get("baseToken") or {}
        pc = best.get("priceChange") or {}
        vol = best.get("volume") or {}
        txns = best.get("txns") or {}
        tx_m5 = txns.get("m5") or {}
        info = best.get("info") or {}
        socials = info.get("socials") or []
        tw = next((s.get("url", "") for s in socials if isinstance(s, dict) and s.get("type") == "twitter"), "")
        webs = info.get("websites") or []
        web = webs[0].get("url", "") if webs and isinstance(webs[0], dict) else ""
        created_ms = _fi(best.get("pairCreatedAt"))
        return {
            "address": addr,
            "symbol": bt.get("symbol", "?"),
            "name": bt.get("name", ""),
            "logo": info.get("imageUrl") or "",
            "price": _ff(best.get("priceUsd")),
            "mc": _ff(best.get("marketCap") or best.get("fdv")),
            "liquidity": _ff((best.get("liquidity") or {}).get("usd")),
            "chg_5m": _ff(pc.get("m5")),
            "chg_1h": _ff(pc.get("h1")),
            "chg_6h": _ff(pc.get("h6")),
            "vol_5m": _ff(vol.get("m5")),
            "vol_1h": _ff(vol.get("h1")),
            "vol_6h": _ff(vol.get("h6")),
            "buys_5m": _fi(tx_m5.get("buys")),
            "sells_5m": _fi(tx_m5.get("sells")),
            "pair_address": best.get("pairAddress") or "",
            "pair_created_ts": (created_ms // 1000) if created_ms > 0 else 0,
            "twitter": tw,
            "website": web,
        }

    def fetch_batch(self, addresses: list[str], force_dexs: bool = False) -> dict[str, dict[str, Any]]:
        """Fetch live USD prices for up to 120 validated Solana CAs (chunked in 30s) + live SOL/USD price."""
        all_clean = [a for a in dict.fromkeys(_valid_addr(x) for x in addresses) if a][:120]
        if not all_clean:
            return {}

        now = int(time.time())
        now_m = time.monotonic()
        updates: dict[str, dict[str, Any]] = {}
        source_used = ""

        with self._lock:
            dexs_cd = now_m < getattr(self, "_dexs_cooldown_until", 0.0)
            jup_cd = now_m < getattr(self, "_jup_cooldown_until", 0.0)
            dexs_due = (now_m - self._last_dexs_at) >= 6.0
            run_dexs = (not dexs_cd) and (force_dexs or dexs_due)
            if run_dexs and not force_dexs:
                self._last_dexs_at = now_m
            need_sol = (self.sol_usd <= 0) or run_dexs
            allow_gt_fallback = (not run_dexs) and ((now_m - self._last_gt_price_at) >= 20.0)

        jup_list = ([SOL_MINT] + [a for a in all_clean if a != SOL_MINT]) if need_sol else list(all_clean)
        jup_by_addr: dict[str, Any] = {}
        if not jup_cd:
            for i in range(0, len(jup_list), 30):
                jup_ids = jup_list[i:i + 30]
                q_ids = urllib.parse.quote(",".join(jup_ids), safe=",")
                jup_url = "https://lite-api.jup.ag/price/v3?ids=" + q_ids
                jup, j_st = _get_json_status(jup_url, timeout=5)
                if j_st == 429:
                    with self._lock:
                        self._jup_cooldown_until = max(self._jup_cooldown_until, time.monotonic() + 30.0)
                    self._log_net_err("Jupiter", j_st, jup_url)
                    break
                if j_st == 0 or j_st >= 500:
                    with self._lock:
                        self._jup_cooldown_until = max(self._jup_cooldown_until, time.monotonic() + 15.0)
                    self._log_net_err("Jupiter", j_st, jup_url)
                    break
                if isinstance(jup, dict) and jup:
                    if not source_used:
                        source_used = "Jupiter v3"
                    sol_item = jup.get(SOL_MINT)
                    if isinstance(sol_item, dict):
                        sp = _ff(sol_item.get("usdPrice"))
                        if sp > 10.0:
                            with self._lock:
                                self.sol_usd = sp
                    jup_by_addr.update(jup)

        for i in range(0, len(all_clean), 30):
            chunk = all_clean[i:i + 30]
            chunk_set = set(chunk)

            # 1. Primary: Jupiter Price API v3
            for addr in chunk:
                item = jup_by_addr.get(addr)
                if isinstance(item, dict):
                    p = _ff(item.get("usdPrice"))
                    if p > 0:
                        updates[addr] = {
                            "price": p,
                            "chg_24h": _ff(item.get("priceChange24h")),
                            "source": "Jupiter",
                            "ts": now,
                        }

            # 2. Throttled & rate-limited GeckoTerminal Simple Price fallback (at most 1 chunk per 20s!)
            missing = [a for a in chunk if a not in updates]
            if missing and allow_gt_fallback and self._acquire_gecko_slot():
                allow_gt_fallback = False
                with self._lock:
                    self._last_gt_price_at = now_m
                q_miss = urllib.parse.quote(",".join(missing), safe=",")
                gt, st = _get_json_status(
                    "https://api.geckoterminal.com/api/v2/simple/networks/solana/token_price/" + q_miss,
                    timeout=6,
                )
                if st == 429:
                    self._trigger_gecko_cooldown(60.0)
                tmap = (((gt or {}).get("data") or {}).get("attributes") or {}).get("token_prices") or {}
                if isinstance(tmap, dict):
                    if not source_used and tmap:
                        source_used = "GeckoTerminal"
                    for addr in missing:
                        p = _ff(tmap.get(addr))
                        if p > 0:
                            updates[addr] = {
                                "price": p,
                                "chg_24h": 0.0,
                                "source": "GeckoTerminal",
                                "ts": now,
                            }

            # 3. DexScreener enrichment (throttled to >= 6s + 429/5xx circuit break; filters strictly to requested base tokens!)
            if run_dexs:
                q_ch = urllib.parse.quote(",".join(chunk), safe=",")
                ds_url = "https://api.dexscreener.com/tokens/v1/solana/" + q_ch
                ds, ds_st = _get_json_status(ds_url, timeout=6)
                if ds_st == 429:
                    with self._lock:
                        self._dexs_cooldown_until = max(self._dexs_cooldown_until, time.monotonic() + 35.0)
                    self._log_net_err("DexScreener", ds_st, ds_url)
                    run_dexs = False
                    ds = None
                elif ds_st == 0 or ds_st >= 500:
                    with self._lock:
                        self._dexs_cooldown_until = max(self._dexs_cooldown_until, time.monotonic() + 15.0)
                    self._log_net_err("DexScreener", ds_st, ds_url)
                    run_dexs = False
                    ds = None
                if isinstance(ds, list):
                    best_pair: dict[str, dict[str, Any]] = {}
                    for pair in ds:
                        if not isinstance(pair, dict):
                            continue
                        base_addr = (pair.get("baseToken") or {}).get("address")
                        if not base_addr or base_addr not in chunk_set:
                            continue
                        liq_usd = _ff((pair.get("liquidity") or {}).get("usd"))
                        prev = best_pair.get(base_addr)
                        if prev is None or liq_usd > _ff((prev.get("liquidity") or {}).get("usd")):
                            best_pair[base_addr] = pair

                    if not source_used and best_pair:
                        source_used = "DexScreener"

                    for addr, pair in best_pair.items():
                        p = _ff(pair.get("priceUsd"))
                        if p <= 0 and addr not in updates:
                            continue
                        pc = pair.get("priceChange") or {}
                        vol = pair.get("volume") or {}
                        txns = pair.get("txns") or {}
                        tx_m5 = txns.get("m5") or {}
                        tx_h1 = txns.get("h1") or {}
                        liq_obj = pair.get("liquidity")
                        liq_usd = _ff(liq_obj.get("usd")) if isinstance(liq_obj, dict) else 0.0
                        mc_val = _ff(pair.get("marketCap") or pair.get("fdv"))
                        created_ms = _fi(pair.get("pairCreatedAt"))
                        rec = updates.setdefault(addr, {"price": p, "source": "DexScreener", "ts": now})
                        if rec["price"] <= 0 and p > 0:
                            rec["price"] = p
                        if isinstance(liq_obj, dict) and "usd" in liq_obj:
                            rec["liquidity"] = liq_usd
                        if mc_val > 0 and p > 0:
                            rec["dexs_mc"] = mc_val
                            rec["dexs_supply"] = mc_val / p
                        rec["dexs_ts"] = now
                        rec["chg_5m"] = _ff(pc.get("m5"))
                        rec["chg_1h"] = _ff(pc.get("h1"))
                        rec["chg_6h"] = _ff(pc.get("h6"))
                        rec["chg_24h"] = _ff(pc.get("h24"))
                        rec["vol_5m"] = _ff(vol.get("m5"))
                        rec["vol_1h"] = _ff(vol.get("h1"))
                        rec["vol_6h"] = _ff(vol.get("h6"))
                        rec["buys_5m"] = _fi(tx_m5.get("buys"))
                        rec["sells_5m"] = _fi(tx_m5.get("sells"))
                        rec["buys_1h"] = _fi(tx_h1.get("buys"))
                        rec["sells_1h"] = _fi(tx_h1.get("sells"))
                        rec["pair_address"] = pair.get("pairAddress") or ""
                        if created_ms > 0:
                            rec["pair_created_ts"] = created_ms // 1000

        merged_out: dict[str, dict[str, Any]] = {}
        if updates:
            with self._lock:
                self.last_source = source_used or self.last_source
                self.last_ok_ts = now
                self.total_ticks += 1
                self.delta_seq += 1
                for addr, u in updates.items():
                    prev_rec = self.prices.get(addr, {})
                    merged = dict(prev_rec)
                    # Expire stale DexScreener metrics (>300s) when Jupiter keeps updating ts so stale LP/vol/txns never masquerade as fresh!
                    if "dexs_ts" not in u and merged.get("dexs_ts"):
                        if (now - _fi(merged.get("dexs_ts"))) > 300:
                            for dk in ("liquidity", "vol_5m", "vol_1h", "vol_6h", "chg_5m", "chg_1h", "chg_6h", "buys_5m", "sells_5m", "buys_1h", "sells_1h", "dexs_ts", "dexs_mc", "dexs_supply", "dexs_lp_omitted"):
                                merged.pop(dk, None)
                    elif "dexs_ts" in u:
                        # CRITICAL: If a fresh DexScreener pair omits liquidity or marketCap/fdv (e.g. drained/removed pool),
                        # NEVER stamp stale pre-rug liquidity/MC with the new dexs_ts, and flag omitted LP explicitly (ENG-P1-02).
                        if "liquidity" not in u:
                            merged.pop("liquidity", None)
                            merged["dexs_lp_omitted"] = True
                        else:
                            merged.pop("dexs_lp_omitted", None)
                        if "dexs_mc" not in u:
                            merged.pop("dexs_mc", None)
                            merged.pop("dexs_supply", None)
                    for k, v in u.items():
                        if v is not None and v != "":
                            merged[k] = v
                    lp_now = _ff(merged.get("price"))
                    sup_now = _ff(merged.get("dexs_supply"))
                    if lp_now > 0 and sup_now > 0:
                        merged["mc"] = round(lp_now * sup_now, 2)
                    elif _ff(merged.get("dexs_mc")) > 0:
                        merged["mc"] = round(_ff(merged.get("dexs_mc")), 2)
                    else:
                        merged.pop("mc", None)
                    self.prices[addr] = merged
                    merged_out[addr] = dict(merged)
                    dq = self.history.setdefault(addr, deque(maxlen=80))
                    if lp_now > 0:
                        dq.append((now, lp_now))
        return merged_out

    def fetch_ohlcv(self, pool_address: str, tf: str = "15m", limit: int = 64) -> list[dict[str, float]]:
        """Fetch free 15m (12-24h) or 5m (2-5h) OHLCV candles from GeckoTerminal (rate-limited + negative-cached)."""
        pool = _valid_addr(pool_address)
        if not pool:
            return []
        tf_norm = "5m" if str(tf).strip().lower() == "5m" else "15m"
        agg = 5 if tf_norm == "5m" else 15
        cap_lim = min(max(int(limit), 8), 96 if tf_norm == "15m" else 60)
        ttl_ok = 30.0 if tf_norm == "5m" else 45.0
        cache_key = f"{pool}:{tf_norm}:{cap_lim}"
        now_m = time.monotonic()
        with self._lock:
            cached = self._ohlcv_cache.get(cache_key)
            if cached and (now_m - cached[0]) < cached[1]:
                return list(cached[2])

        if not self._acquire_gecko_slot():
            return list(cached[2]) if cached else []

        gt, st = _get_json_status(
            f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{urllib.parse.quote(pool, safe='')}/ohlcv/minute?aggregate={agg}&limit={cap_lim}",
            timeout=6,
        )
        done_m = time.monotonic()
        if st == 429:
            self._trigger_gecko_cooldown(60.0)
            with self._lock:
                self._ohlcv_cache[cache_key] = (done_m, 60.0, list(cached[2]) if cached else [])
            return list(cached[2]) if cached else []
        if gt is None:
            # Preserve existing valid cached candles on transient 5xx/network timeout instead of wiping to []!
            prev_c = list(cached[2]) if (cached and cached[2]) else []
            with self._lock:
                self._ohlcv_cache[cache_key] = (done_m, 25.0 if prev_c else 50.0, prev_c)
            return prev_c

        raw_list = (((gt or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
        candles: list[dict[str, float]] = []
        for row in raw_list:
            if not isinstance(row, list) or len(row) < 6:
                continue
            ts = _ff(row[0])
            o, h, lo, cl, vol = _ff(row[1]), _ff(row[2]), _ff(row[3]), _ff(row[4]), _ff(row[5])
            if o > 0 and h > 0 and lo > 0 and cl > 0:
                candles.append({"ts": ts, "open": o, "high": max(h, o, cl), "low": min(lo, o, cl), "close": cl, "volume": max(0.0, vol)})
        candles.sort(key=lambda c: c["ts"])

        # Negative-cache empty results for 50s to prevent GeckoTerminal cache-penetration storms!
        eff_ttl = ttl_ok if candles else 50.0
        with self._lock:
            if len(self._ohlcv_cache) > 180:
                self._ohlcv_cache = {k: v for k, v in self._ohlcv_cache.items() if (done_m - v[0]) < v[1]}
                if len(self._ohlcv_cache) > 180:
                    self._ohlcv_cache.clear()
            self._ohlcv_cache[cache_key] = (done_m, eff_ttl, list(candles))
        return candles

    def fetch_ohlcv_15m(self, pool_address: str, limit: int = 64) -> list[dict[str, float]]:
        return self.fetch_ohlcv(pool_address, tf="15m", limit=limit)

    def fetch_ohlcv_5m(self, pool_address: str, limit: int = 24) -> list[dict[str, float]]:
        return self.fetch_ohlcv(pool_address, tf="5m", limit=limit)

    def get(self, address: str) -> Optional[dict[str, Any]]:
        with self._lock:
            r = self.prices.get(address)
            return dict(r) if r else None

    def get_history(self, address: str) -> list[list[Any]]:
        with self._lock:
            dq = self.history.get(address)
            return [[ts, p] for ts, p in dq] if dq else []

    def prune_stale(self, keep_addresses: Optional[set[str]] = None, max_age_sec: int = 21600) -> int:
        cutoff = int(time.time()) - max(600, int(max_age_sec))
        now_m = time.monotonic()
        keep = keep_addresses or set()
        removed = 0
        with self._lock:
            stale = [
                addr for addr, rec in self.prices.items()
                if addr not in keep and int(rec.get("ts") or 0) < cutoff
            ]
            for addr in stale:
                self.prices.pop(addr, None)
                self.history.pop(addr, None)
                removed += 1
            for addr in list(self.history.keys()):
                if addr not in self.prices and addr not in keep:
                    self.history.pop(addr, None)
            self._ohlcv_cache = {k: v for k, v in self._ohlcv_cache.items() if (now_m - v[0]) < v[1]}
        return removed

    def get_delta_seq(self) -> int:
        with self._lock:
            return self.delta_seq

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "source": self.last_source,
                "last_ok_ts": self.last_ok_ts,
                "tracked_count": len(self.prices),
                "total_ticks": self.total_ticks,
                "delta_seq": self.delta_seq,
                "sol_usd": round(self.sol_usd, 2),
                "gecko_cooldown_sec": max(0, int(self._gt_cooldown_until - time.monotonic())),
            }
