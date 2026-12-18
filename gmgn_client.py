"""Thread-safe GMGN CLI wrapper with:
- Global 429 / RATE_LIMIT_BANNED Circuit Breaker (stops ALL calls during GMGN reset window!)
- Calm background pacing (max 10 req/60s, min gap 3.5s) + 4 reserved user priority slots (up to 14/60s)
- In-memory TTL Response Cache (security 10m, holders 120s, info 45s) to slash redundant CLI spawns
"""

import copy
import json
import logging
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from typing import Any, Optional

from net_utils import is_valid_sol_address

logger = logging.getLogger("dnsbp.gmgn")


def parse_rate_limit_wait(err_text: str) -> float:
    """Extract wait duration from GMGN 429 / RATE_LIMIT_BANNED error messages."""
    txt = err_text or ""
    m = re.search(r"~?(\d+)\s*s\s*remaining", txt, flags=re.IGNORECASE)
    if m:
        return min(300.0, max(10.0, float(m.group(1)) + 5.0))
    if "RATE_LIMIT_BANNED" in txt.upper() or "TEMPORARILY BANNED" in txt.upper():
        return 70.0
    return 18.0


class RateLimiter:
    """Sliding-window rate limiter with background cap, priority reserve, pacing gap & global ban circuit breaker."""

    def __init__(self, max_calls: int = 10, priority_extra: int = 4, window_sec: float = 60.0, min_gap_sec: float = 3.5):
        self.max_calls = max_calls
        self.priority_extra = priority_extra
        self.window_sec = window_sec
        self.min_gap_sec = min_gap_sec
        self._calls: deque[float] = deque()
        self._last_ts: float = 0.0
        self._cooldown_until: float = 0.0
        self._cooldown_reason: str = ""
        self._lock = threading.Lock()

    def trigger_cooldown(self, seconds: float, reason: str = "") -> None:
        until = time.monotonic() + max(5.0, float(seconds))
        with self._lock:
            if until > self._cooldown_until:
                self._cooldown_until = until
                self._cooldown_reason = (reason or "GMGN 429 Cooldown")[:160]

    def cooldown_remaining(self) -> float:
        with self._lock:
            return max(0.0, self._cooldown_until - time.monotonic())

    def acquire(self, priority: bool = False, timeout: float = 25.0) -> tuple[bool, str]:
        """Acquire a rate-limit slot. Fails fast (never sends!) during active 429 circuit-breaker cooldown."""
        limit = self.max_calls + (self.priority_extra if priority else 0)
        gap = min(1.4, self.min_gap_sec) if priority else self.min_gap_sec
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                now = time.monotonic()
                rem_cd = self._cooldown_until - now
                if rem_cd > 0.0:
                    return False, f"GMGN Cooldown aktif ({int(rem_cd) + 1}s tersisa — menjaga IP dari ban 429)"
                while self._calls and (now - self._calls[0]) >= self.window_sec:
                    self._calls.popleft()
                gap_wait = max(0.0, (self._last_ts + gap) - now) if self._last_ts > 0 else 0.0
                if len(self._calls) < limit and gap_wait <= 0.0:
                    self._calls.append(now)
                    self._last_ts = now
                    return True, ""
                win_wait = (self.window_sec - (now - self._calls[0]) + 0.15) if len(self._calls) >= limit else 0.0
                wait_for = max(gap_wait, win_wait)
            if time.monotonic() + min(wait_for, 1.0) > deadline:
                return False, "Rate limiter penuh (menunggu slot kuota aman)"
            time.sleep(min(wait_for, 1.0))

    def status(self) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            while self._calls and (now - self._calls[0]) >= self.window_sec:
                self._calls.popleft()
            used = len(self._calls)
            cd = max(0.0, self._cooldown_until - now)
            return {
                "used_60s": used,
                "max_60s": self.max_calls,
                "priority_max_60s": self.max_calls + self.priority_extra,
                "remaining": max(0, self.max_calls - used) if cd <= 0 else 0,
                "cooldown_sec": int(round(cd)),
                "cooldown_reason": self._cooldown_reason if cd > 0 else "",
            }


_SAFE_ARG_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")


class GmgnClient:
    """Thread-safe gmgn-cli wrapper with Circuit Breaker, calm pacing, in-flight dedup & TTL cache."""

    def __init__(self, max_calls_per_min: int = 10, priority_extra: int = 4):
        self.limiter = RateLimiter(
            max_calls=max_calls_per_min,
            priority_extra=priority_extra,
            window_sec=60.0,
            min_gap_sec=3.5,
        )
        self.cli_bin = shutil.which("gmgn-cli") or shutil.which("gmgn-cli.cmd") or "gmgn-cli"
        self._stat_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._cache: dict[str, tuple[float, float, Any]] = {}
        self._inflight: dict[str, tuple[threading.Event, list[Any], bool]] = {}
        self._tls = threading.local()
        self._global_last_error: Optional[str] = None
        self.total_calls: int = 0
        self.failed_calls: int = 0
        self.cache_hits: int = 0
        self.bans_caught: int = 0
        self.cli_version: str = self.check_cli_version()

    _VERSION_CHECK_LOCK = threading.Lock()
    _CACHED_CLI_VERSION: Optional[str] = None

    def check_cli_version(self) -> str:
        """Best-effort runtime check of gmgn-cli --version once per process (warns if < 1.7.4, never blocks boot)."""
        with GmgnClient._VERSION_CHECK_LOCK:
            if GmgnClient._CACHED_CLI_VERSION is not None:
                return GmgnClient._CACHED_CLI_VERSION
            ver_s = ""
            try:
                res = subprocess.run(
                    [self.cli_bin, "--version"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
                raw = (res.stdout or res.stderr or "").strip()
                m = re.search(r"(\d+)\.(\d+)\.(\d+)", raw)
                if m:
                    ver_t = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
                    ver_s = f"{ver_t[0]}.{ver_t[1]}.{ver_t[2]}"
                    if ver_t < (1, 7, 4):
                        logger.warning("[GMGN-CLI] Versi %s < 1.7.4 direkomendasikan — pertimbangkan upgrade.", ver_s)
                    else:
                        logger.info("[GMGN-CLI] Versi terdeteksi: %s", ver_s)
            except Exception:
                ver_s = ""
            GmgnClient._CACHED_CLI_VERSION = ver_s
            return ver_s

    @property
    def last_error(self) -> Optional[str]:
        return getattr(self._tls, "err", None)

    def _set_error(self, msg: Optional[str]) -> None:
        self._tls.err = msg
        if msg is not None:
            with self._stat_lock:
                self._global_last_error = msg

    def stats(self) -> dict[str, Any]:
        with self._stat_lock:
            return {
                "total_calls": self.total_calls,
                "failed_calls": self.failed_calls,
                "cache_hits": self.cache_hits,
                "bans_caught": self.bans_caught,
                "last_error": self._global_last_error,
                "cli_version": self.cli_version,
            }

    def _cache_get(self, key: str) -> tuple[bool, Any]:
        now_m = time.monotonic()
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit and (now_m - hit[0]) < hit[1]:
                with self._stat_lock:
                    self.cache_hits += 1
                return True, copy.deepcopy(hit[2])
        return False, None

    def _cache_set(self, key: str, ttl: float, data: Any) -> None:
        if ttl <= 0 or data is None:
            return
        now_m = time.monotonic()
        with self._cache_lock:
            if len(self._cache) > 400:
                self._cache = {k: v for k, v in self._cache.items() if (now_m - v[0]) < v[1]}
            self._cache[key] = (now_m, ttl, copy.deepcopy(data))

    def _trigger_rate_limit(self, err_text: str) -> None:
        wait_sec = parse_rate_limit_wait(err_text)
        self.limiter.trigger_cooldown(wait_sec, (err_text or "GMGN 429")[:160])
        with self._stat_lock:
            self.bans_caught += 1
            self.failed_calls += 1
        self._set_error(f"GMGN Rate Limit — Circuit Breaker aktif {int(wait_sec)}s (0 spam request)")

    def _run(
        self,
        args: list[str],
        priority: bool = False,
        timeout: int = 22,
        cache_ttl: float = 0.0,
        force_fresh: bool = False,
    ) -> Optional[Any]:
        # Strict CLI arg allowlist prevents Windows .cmd shell metacharacter injection (BatBadBut)
        for a in args:
            if not _SAFE_ARG_RE.match(str(a)):
                self._set_error("Argumen GMGN tidak valid")
                return None

        cache_key = " ".join(args)
        if cache_ttl > 0 and not force_fresh:
            ok_c, cached_val = self._cache_get(cache_key)
            if ok_c:
                self._set_error(None)
                return cached_val

        # In-flight deduplication: concurrent identical calls share one CLI invocation.
        # Avoid priority inversion: priority=True callers NEVER join a non-priority background leader!
        leader = False
        wait_evt: Optional[threading.Event] = None
        box: list[Any] = []
        with self._cache_lock:
            existing = self._inflight.get(cache_key)
            if existing is not None and not force_fresh and (not priority or existing[2]):
                wait_evt, box = existing[0], existing[1]
            else:
                wait_evt = threading.Event()
                box = [None, None]
                if existing is None or priority:
                    self._inflight[cache_key] = (wait_evt, box, priority)
                leader = True

        if not leader and wait_evt is not None:
            done_ok = wait_evt.wait(timeout=timeout + (24 if priority else 14))
            if not done_ok:
                self._set_error(f"Timeout menunggu antrean {' '.join(args[:3])}")
                return None
            self._set_error(box[1])
            return copy.deepcopy(box[0])

        res: Optional[Any] = None
        err_out: Optional[str] = None
        try:
            res = self._exec_cli(args, cache_key, priority=priority, timeout=timeout, cache_ttl=cache_ttl)
            err_out = self.last_error
            return res
        finally:
            box[0] = res
            box[1] = err_out
            with self._cache_lock:
                cur_inf = self._inflight.get(cache_key)
                if cur_inf is not None and cur_inf[0] is wait_evt:
                    self._inflight.pop(cache_key, None)
            if wait_evt is not None:
                wait_evt.set()

    def _exec_cli(
        self,
        args: list[str],
        cache_key: str,
        priority: bool = False,
        timeout: int = 22,
        cache_ttl: float = 0.0,
    ) -> Optional[Any]:
        ok_slot, slot_err = self.limiter.acquire(priority=priority, timeout=22.0 if priority else 12.0)
        if not ok_slot:
            self._set_error(slot_err)
            return None

        cmd = [self.cli_bin, *args, "--raw"]
        with self._stat_lock:
            self.total_calls += 1
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                shell=False,
            )
        except subprocess.TimeoutExpired:
            with self._stat_lock:
                self.failed_calls += 1
            self._set_error(f"Timeout menjalankan {' '.join(args[:3])}")
            return None
        except FileNotFoundError:
            with self._stat_lock:
                self.failed_calls += 1
            self._set_error("gmgn-cli tidak ditemukan di PATH")
            return None
        except Exception as exc:
            with self._stat_lock:
                self.failed_calls += 1
            self._set_error(str(exc))
            return None

        if proc.returncode != 0:
            err = "\n".join(x for x in ((proc.stderr or "").strip(), (proc.stdout or "").strip()) if x)
            low = err.lower()
            is_429 = bool(re.search(r"\b429\b", err)) or ("rate_limit" in low) or ("rate limit" in low) or ("too many" in low)
            if is_429:
                self._trigger_rate_limit(err)
                return None
            with self._stat_lock:
                self.failed_calls += 1
            self._set_error(err[:240] or f"Exit code {proc.returncode}")
            return None

        raw = (proc.stdout or "").strip()
        if not raw:
            with self._stat_lock:
                self.failed_calls += 1
            self._set_error("Output kosong dari gmgn-cli")
            return None
        data = None
        dec = json.JSONDecoder()
        candidates: list[tuple[int, int, Any]] = []  # (is_dict, span_len, obj)
        pos = 0
        raw_len = len(raw)
        while pos < raw_len:
            m_br = re.search(r"[\{\[]", raw[pos:])
            if not m_br:
                break
            start_i = pos + m_br.start()
            try:
                parsed_obj, end_i = dec.raw_decode(raw, start_i)
                if isinstance(parsed_obj, (dict, list)):
                    span = end_i - start_i
                    candidates.append((1 if isinstance(parsed_obj, dict) else 0, span, parsed_obj))
                    pos = end_i
                    continue
            except json.JSONDecodeError:
                pass
            pos = start_i + 1
        if candidates:
            # Prefer largest valid JSON payload (tie-breaking toward dict) over stray log prefixes like `[1]` or `{}`
            candidates.sort(key=lambda item: (item[1], item[0]), reverse=True)
            data = candidates[0][2]

        if data is None:
            with self._stat_lock:
                self.failed_calls += 1
            self._set_error(f"Output non-JSON: {raw[:160]}")
            return None

        # Guard against exit-0 JSON error responses (429 AND non-429 errors must NEVER be cached!)
        if isinstance(data, dict):
            d_code = data.get("code")
            d_code_s = str(d_code).strip() if d_code is not None else ""
            d_err = str(data.get("error") or data.get("msg") or data.get("message") or "")
            d_low = d_err.lower()
            if d_code_s == "429" or "rate_limit" in d_low or "rate limit" in d_low or "too many" in d_low:
                self._trigger_rate_limit(d_err or raw[:200])
                return None
            if (d_code_s and d_code_s not in ("0", "200")) or bool(data.get("error")):
                with self._stat_lock:
                    self.failed_calls += 1
                self._set_error(f"GMGN API error (code={d_code_s or '?'}): {(d_err or raw[:120])[:180]}")
                return None
        self._set_error(None)
        self._cache_set(cache_key, cache_ttl, data)
        return data

    # ---- Market & Track Endpoints (Solana Only) ----

    def market_trending(
        self,
        interval: str = "1h",
        mc_min: Optional[int] = None,
        mc_max: Optional[int] = None,
        min_liq: Optional[int] = None,
        filters: Optional[list[str]] = None,
        limit: Optional[int] = None,
    ) -> Optional[Any]:
        args = ["market", "trending", "--chain", "sol", "--interval", interval]
        if mc_min is not None and mc_min > 0:
            args.extend(["--min-marketcap", str(int(mc_min))])
        if mc_max is not None and mc_max > 0:
            args.extend(["--max-marketcap", str(int(mc_max))])
        if min_liq is not None and min_liq > 0:
            args.extend(["--min-liquidity", str(int(min_liq))])
        for flt in (filters or []):
            args.extend(["--filter", str(flt)])
        if limit is not None and limit > 0:
            args.extend(["--limit", str(int(limit))])
        return self._run(args, cache_ttl=35.0)

    def market_hot_searches(self, interval: str = "6h", mc_min: int = 250000, mc_max: int = 15000000, min_liq: int = 30000) -> Optional[Any]:
        return self._run([
            "market", "hot-searches",
            "--chain", "sol",
            "--interval", interval,
            "--min-marketcap", str(mc_min),
            "--max-marketcap", str(mc_max),
            "--min-liquidity", str(max(5000, int(min_liq))),
            "--filter", "renounced",
            "--filter", "frozen",
            "--filter", "has_social",
            "--limit", "40",
        ], cache_ttl=35.0)

    def track_kol(self) -> Optional[Any]:
        return self._run(["track", "kol", "--chain", "sol"], cache_ttl=25.0)

    def track_smartmoney(self) -> Optional[Any]:
        return self._run(["track", "smartmoney", "--chain", "sol"], cache_ttl=25.0)

    # ---- Per-Token Deep Audit Endpoints (Base58 validated + cached + in-flight dedup) ----

    def token_info(self, address: str, priority: bool = False, force_fresh: bool = False) -> Optional[Any]:
        addr = (address or "").strip()
        if not is_valid_sol_address(addr):
            self._set_error("Format CA Solana tidak valid")
            return None
        return self._run(
            ["token", "info", "--chain", "sol", "--address", addr],
            priority=priority,
            cache_ttl=45.0,
            force_fresh=force_fresh,
        )

    def token_security(self, address: str, priority: bool = False, force_fresh: bool = False) -> Optional[Any]:
        addr = (address or "").strip()
        if not is_valid_sol_address(addr):
            self._set_error("Format CA Solana tidak valid")
            return None
        return self._run(
            ["token", "security", "--chain", "sol", "--address", addr],
            priority=priority,
            cache_ttl=600.0,
            force_fresh=force_fresh,
        )

    def token_holders(self, address: str, limit: int = 15, priority: bool = False, force_fresh: bool = False) -> Optional[Any]:
        addr = (address or "").strip()
        if not is_valid_sol_address(addr):
            self._set_error("Format CA Solana tidak valid")
            return None
        return self._run(
            ["token", "holders", "--chain", "sol", "--address", addr, "--limit", str(limit)],
            priority=priority,
            cache_ttl=120.0,
            force_fresh=force_fresh,
        )
