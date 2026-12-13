"""Optional Solana JSON-RPC (e.g. Helius Free Tier) On-Chain Pre-Check (V4.2, DNS-pinned SSRF-safe, 0 GMGN quota)."""

import ipaddress
import json
import re
import threading
import time
import urllib.parse
from typing import Any, Optional

from narrative import _is_public_host, _pinned_http_request

_SOL_ADDR_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
_HELIUS_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def normalize_rpc_url(raw: str) -> str:
    u = (raw or "").strip()
    if u and _HELIUS_UUID_RE.match(u):
        return f"https://mainnet.helius-rpc.com/?api-key={u}"
    return u


def _rpc_post(rpc_url: str, method: str, params: list[Any], timeout: float = 4.5) -> Optional[dict[str, Any]]:
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode("utf-8")
    try:
        code, raw = _pinned_http_request(
            rpc_url,
            method="POST",
            body=payload,
            headers={"Content-Type": "application/json", "User-Agent": "DNSBP-Terminal/4.2"},
            max_bytes=256_000,
            max_redirects=0,
            wall_timeout=timeout,
        )
        if code != 200 or not raw:
            return None
        data = json.loads(raw.decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def parse_mint_account_info(resp: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Parse jsonParsed getAccountInfo result for SPL Token / Token-2022 mint."""
    res = (resp or {}).get("result")
    val = res.get("value") if isinstance(res, dict) else None
    if not isinstance(val, dict):
        return {"ok": False}
    data = val.get("data")
    if not isinstance(data, dict):
        return {"ok": False}
    parsed = data.get("parsed")
    if not isinstance(parsed, dict):
        return {"ok": False}
    if parsed.get("type") not in (None, "", "mint"):
        return {"ok": False}
    parsed_info = parsed.get("info")
    if not isinstance(parsed_info, dict) or not parsed_info:
        return {"ok": False}
    mint_auth = parsed_info.get("mintAuthority")
    freeze_auth = parsed_info.get("freezeAuthority")
    try:
        decimals = int(parsed_info.get("decimals") or 0)
    except (ValueError, TypeError):
        return {"ok": False}
    if not (0 <= decimals <= 18):
        return {"ok": False}
    raw_supply = float(parsed_info.get("supply") or 0)
    ui_supply = raw_supply / (10 ** decimals)
    return {
        "ok": True,
        "renounced_mint": mint_auth in (None, ""),
        "renounced_freeze": freeze_auth in (None, ""),
        "supply": ui_supply,
        "decimals": decimals,
    }


def parse_largest_accounts(resp: Optional[dict[str, Any]], total_supply: float) -> dict[str, Any]:
    """Parse getTokenLargestAccounts result to estimate Top 10 / Max single account share."""
    lst = ((resp or {}).get("result") or {}).get("value") or []
    if not lst or total_supply <= 0:
        return {"ok": False, "top10_pct": 0.0, "max_pct": 0.0, "accounts": 0}
    pcts: list[float] = []
    for item in lst[:20]:
        ui_amt = item.get("uiAmount")
        if ui_amt is None:
            ui_amt = float(item.get("uiAmountString") or 0)
        amt = float(ui_amt or 0)
        if amt > 0:
            pcts.append((amt / total_supply) * 100.0)
    pcts.sort(reverse=True)
    non_lp_est = pcts[1:11] if len(pcts) > 1 else pcts[:10]
    return {
        "ok": True,
        "top1_pct": round(pcts[0], 2) if pcts else 0.0,
        "top10_non_lp_est_pct": round(sum(non_lp_est), 2),
        "max_non_lp_est_pct": round(non_lp_est[0], 2) if non_lp_est else 0.0,
        "accounts": len(pcts),
    }


class SolanaRpcPreChecker:
    """Thread-safe, SSRF-safe, TTL-cached optional Solana RPC pre-checker."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self.total_checks = 0
        self.saved_gmgn_rejects = 0

    def _valid_url(self, url: str, check_dns: bool = False) -> str:
        u = normalize_rpc_url(url)
        if not u:
            return ""
        parsed = urllib.parse.urlparse(u)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            return ""
        try:
            if parsed.port not in (None, 80, 443):
                return ""
        except ValueError:
            return ""
        host = (parsed.hostname or "").lower().rstrip(".")
        if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local") or host.endswith(".internal"):
            return ""
        try:
            if not ipaddress.ip_address(host).is_global:
                return ""
        except ValueError:
            pass
        if check_dns and not _is_public_host(host):
            return ""
        return u

    def check_token(self, rpc_url: str, mint: str) -> Optional[dict[str, Any]]:
        """Run on-chain Mint/Freeze + Top 20 check. Returns None if RPC URL invalid or unreachable."""
        if not _SOL_ADDR_RE.match((mint or "").strip()):
            return None
        url = self._valid_url(rpc_url, check_dns=True)
        if not url:
            return None

        now_m = time.monotonic()
        cache_k = f"{url}|{mint}"
        with self._lock:
            cached = self._cache.get(cache_k)
            if cached and (now_m - cached[0]) < 180.0:
                return dict(cached[1])

        acc_resp = _rpc_post(url, "getAccountInfo", [mint, {"encoding": "jsonParsed"}])
        mint_info = parse_mint_account_info(acc_resp)
        if not mint_info.get("ok"):
            return None

        top_resp = _rpc_post(url, "getTokenLargestAccounts", [mint])
        top_info = parse_largest_accounts(top_resp, mint_info.get("supply", 0.0))

        reasons: list[str] = []
        if not mint_info["renounced_mint"]:
            reasons.append("RPC On-Chain: Mint authority BELUM renounced")
        if not mint_info["renounced_freeze"]:
            reasons.append("RPC On-Chain: Freeze authority BELUM renounced")
        if top_info.get("ok") and top_info.get("top1_pct", 0.0) >= 62.0:
            reasons.append(f"RPC On-Chain: Akun #1/Vault pegang {top_info['top1_pct']:.1f}% supply")

        result = {
            "ok": True,
            "passed": len(reasons) == 0,
            "reasons": reasons,
            "renounced_mint": mint_info["renounced_mint"],
            "renounced_freeze": mint_info["renounced_freeze"],
            "supply": mint_info["supply"],
            "top1_pct": top_info.get("top1_pct", 0.0),
            "top10_non_lp_est_pct": top_info.get("top10_non_lp_est_pct", 0.0),
        }
        with self._lock:
            self.total_checks += 1
            if not result["passed"]:
                self.saved_gmgn_rejects += 1
            if len(self._cache) > 300:
                self._cache.clear()
            self._cache[cache_k] = (now_m, dict(result))
        return result

    def status(self, rpc_url: str) -> dict[str, Any]:
        configured = bool(self._valid_url(rpc_url, check_dns=False))
        with self._lock:
            return {
                "configured": configured,
                "total_checks": self.total_checks,
                "saved_gmgn_rejects": self.saved_gmgn_rejects,
            }
