"""DNSBP Terminal V4.3.4 — Pure Mid-Cap Solana Swing: 5-Layer Forensics, Support/Resistance Guards, Dynamic Support SL, Adaptive TP & Equal-Risk Sizing, Adaptive Volume/Velocity Spike & Smart Money Active-Hold Filter."""

import re
import time
from typing import Any, Optional

from net_utils import ffloat, fint

MODE_MIDCAP = "midcap_swing"

_CEX_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bmexc\b", re.I), "MEXC"),
    (re.compile(r"\bbitget\b", re.I), "Bitget"),
    (re.compile(r"\bbybit\b", re.I), "Bybit"),
    (re.compile(r"\bgate(?:\.io|io)\b", re.I), "Gate.io"),
    (re.compile(r"\bokx\b", re.I), "OKX"),
    (re.compile(r"\bbinance\b", re.I), "Binance"),
    (re.compile(r"\bkucoin\b", re.I), "KuCoin"),
    (re.compile(r"\bcoinbase\b", re.I), "Coinbase"),
    (re.compile(r"\bkraken\b", re.I), "Kraken"),
    (re.compile(r"\b(?:htx|huobi)\b", re.I), "HTX"),
    (re.compile(r"\bbingx\b", re.I), "BingX"),
    (re.compile(r"\blbank\b", re.I), "LBank"),
    (re.compile(r"\bbitmart\b", re.I), "BitMart"),
    (re.compile(r"\bupbit\b", re.I), "Upbit"),
    (re.compile(r"\bbithumb\b", re.I), "Bithumb"),
    (re.compile(r"\bcrypto\.?com\b", re.I), "Crypto.com"),
    (re.compile(r"\bwhitebit\b", re.I), "WhiteBIT"),
]

_PERSONAL_WALLET_TAGS = {"kol", "renowned", "smart_degen", "whale", "bundler", "dev", "creator", "sniper"}


def pct_val(v: Any) -> float:
    x = ffloat(v, 0.0)
    if 0.0 < x <= 1.0:
        return x * 100.0
    return x


def detect_cex_name(holder: dict[str, Any]) -> str:
    """Authoritative CEX wallet detection (NEVER trusts unconstrained twitter_username/twitter_name!)."""
    tags_low = [str(x).lower() for x in ((holder.get("tags") or []) + (holder.get("maker_token_tags") or []))]
    has_cex_tag = any(t in ("cex", "cex_wallet", "centralized_exchange") for t in tags_low)
    has_personal_tag = any(any(pt in t for pt in _PERSONAL_WALLET_TAGS) for t in tags_low)
    if has_personal_tag and not has_cex_tag:
        return ""

    exch = str(holder.get("exchange") or "").strip()
    name = str(holder.get("name") or "").strip()
    # Authoritative exchange field first
    if exch:
        if exch.lower() in ("gate", "gate.io", "gateio"):
            return "Gate.io"
        for pat, label in _CEX_PATTERNS:
            if pat.search(exch):
                return label
    # Name / tags match ONLY when CEX tag is present or name clearly identifies a CEX hot/deposit wallet
    blob = " ".join(x for x in (name, " ".join(tags_low)) if x).strip()
    if blob:
        for pat, label in _CEX_PATTERNS:
            if pat.search(blob):
                if has_cex_tag or any(k in name.lower() for k in ("hot", "cold", "deposit", "wallet", "exchange", "vault")):
                    return label
    if has_cex_tag:
        raw_ex = exch or name or "CEX"
        return raw_ex[:16] if raw_ex else "CEX"
    return ""


def _ratio_to_pct(v: Any) -> float:
    """Convert GMGN ratio fields (e.g. sell_amount_percentage where 0.78=78%, 1.05=105%) without a >1.0 cliff."""
    x = ffloat(v, 0.0)
    if x <= 0.0:
        return 0.0
    if x <= 5.0:
        return x * 100.0
    return x


def compute_position_size_usd(
    base_usd: float,
    eff_sl_pct: float,
    ref_sl_pct: float = 20.0,
    equal_risk: bool = True,
    *,
    round_trip_cost_pct: float = 0.0,
    liq_usd: float = 0.0,
    lp_cap_pct: float = 0.0,
) -> float:
    """Equal-Risk Position Sizing (clamped [0.75x, 1.35x]) with optional cost-aware denominator & LP cap."""
    base = max(1.0, float(base_usd))
    if (not equal_risk) or eff_sl_pct <= 0.0 or ref_sl_pct <= 0.0:
        size = base
    else:
        rt_cost = max(0.0, float(round_trip_cost_pct))
        eff_denom = eff_sl_pct + rt_cost
        ref_denom = ref_sl_pct + rt_cost
        ratio = max(0.75, min(1.35, ref_denom / eff_denom)) if eff_denom > 0 else 1.0
        size = base * ratio
    if float(lp_cap_pct) > 0.0 and float(liq_usd) > 0.0:
        lp_cap_usd = max(25.0, float(liq_usd) * (float(lp_cap_pct) / 100.0))
        size = min(size, lp_cap_usd)
    return round(size, 2)


def compute_soft_bep_trigger_pct(soft_bep_pct: float, tp1_mult: float) -> float:
    """SSOT: keep Soft BEP trigger strictly reachable below adaptive/resistance TP1."""
    eff = max(0.0, float(soft_bep_pct))
    tp1_gain_pct = max(0.0, (float(tp1_mult) - 1.0) * 100.0) if float(tp1_mult) > 1.0 else 0.0
    if eff > 0.0 and tp1_gain_pct > 0.0 and eff >= tp1_gain_pct:
        eff = round(max(6.0, tp1_gain_pct * 0.65), 1)
    return eff


def compute_post_tp1_trailing_trigger(
    base_mult: float,
    tp1_ratio: float,
    *,
    adaptive: bool = False,
) -> float:
    """SSOT for post-TP1 trailing activation multiplier (adaptive vs legacy fixed floor)."""
    base_m = max(0.0, float(base_mult))
    if base_m <= 0.0:
        return 0.0
    if adaptive:
        floor_m = max(float(tp1_ratio) + 0.06, 1.22) if float(tp1_ratio) > 1.0 else 1.22
        return min(base_m, floor_m)
    return max(base_m, float(tp1_ratio) + 0.05) if float(tp1_ratio) > 1.0 else base_m


def check_mature_cto_exemption(
    holders: int,
    liq: float,
    dev_hold_pct: float,
    *,
    bundler_pct: float = 0.0,
    lp_safe_pct: float = 0.0,
    cto_flag: bool = False,
    dexscr_upd: bool = False,
    bundler_top15_cnt: int = 0,
    early_cto_enabled: bool = False,
) -> tuple[bool, bool]:
    """Return (is_exempt, is_early_cto_exemption) for mature mid-caps & clean CTO tokens."""
    mature_mid = holders >= 1500 and liq >= 100_000 and dev_hold_pct < 1.0
    early_cto = bool(
        early_cto_enabled
        and holders >= 600
        and liq >= 30_000
        and dev_hold_pct <= 0.1
        and lp_safe_pct >= 95.0
        and (cto_flag or dexscr_upd)
        and bundler_pct < 15.0
        and bundler_top15_cnt < 4
    )
    return (mature_mid or early_cto), (early_cto and not mature_mid)


def evaluate_kill_switches(
    *,
    stage: str,
    mc: float,
    liq: float,
    vol_1h: Optional[float],
    bundler_pct: float,
    bot_pct: float,
    top10_pct: float,
    dev_hold_pct: float,
    rug_ratio_pct: float,
    cre_cnt: int,
    del_post: int,
    renames: int,
    holders: int,
    settings: dict[str, Any],
    vol_is_avg: bool = False,
    holders_missing: bool = True,
    lp_safe_pct: float = 0.0,
    cto_flag: bool = False,
    dexscr_upd: bool = False,
    bundler_top15_cnt: int = 0,
    defer_cto_check: bool = False,
    age_hours: Optional[float] = None,
) -> tuple[list[str], list[str], dict[str, bool]]:
    """Single Source of Truth kill-switch evaluation shared by quick_screen, _run_auto_audit, and evaluate_deep_audit."""
    red_flags: list[str] = []
    yellow_flags: list[str] = []

    mc_min = ffloat(settings.get("mc_min", 250000))
    mc_max = ffloat(settings.get("mc_max", 15000000))
    min_liq = ffloat(settings.get("min_liquidity", 30000))
    early_disc_on = bool(settings.get("early_discovery_enabled", False))
    early_mc_min = ffloat(settings.get("early_mc_min", 80000))
    early_min_liq = ffloat(settings.get("early_min_liquidity", 15000))
    in_early_band = bool(early_disc_on and mc > 0 and early_mc_min <= mc < mc_min)
    eff_mc_min = min(mc_min, early_mc_min) if early_disc_on else mc_min
    eff_min_liq = early_min_liq if in_early_band else min_liq
    max_bnd = ffloat(settings.get("max_bundler_pct", 25.0))
    max_t10 = ffloat(settings.get("max_top10_pct", 24.0))
    max_bot = ffloat(settings.get("max_bot_pct", 70.0))
    max_dev = ffloat(settings.get("max_dev_hold_pct", 3.0))
    min_watch_vol = ffloat(settings.get("min_watchlist_vol_1h", 3000))
    eff_watch_vol = min_watch_vol
    if in_early_band:
        eff_watch_vol = 1200.0 if (age_hours is not None and age_hours < 2.0) else min(min_watch_vol, 2000.0)
    elif bool(settings.get("adaptive_vol_by_phase", False)) and age_hours is not None and age_hours < 2.0:
        eff_watch_vol = min(min_watch_vol, 2000.0)

    max_ratio = max_mc_lp_for(mc, liq) + (3.0 if stage == "quick" else 0.0)
    if stage == "quick":
        if mc > 0 and not (eff_mc_min <= mc <= mc_max):
            return [f"MC di luar rentang Mid-Cap (${mc:,.0f})"], [], {"mature_mid": False, "early_cto_used": False, "exempt_cre_rug": False, "early_mode": False}
        if liq > 0 and liq < (eff_min_liq * 0.90):
            red_flags.append(f"LP terlalu tipis (${liq:,.0f} < ${eff_min_liq:,.0f})")
        if liq > 0 and mc > 0 and (mc / liq) > max_ratio:
            red_flags.append(f"Rasio MC/LP ekstrem ({mc/liq:.1f}x > {max_ratio:.0f}x)")
        if vol_1h is not None:
            floor_v = (eff_watch_vol * 0.4) if vol_is_avg else eff_watch_vol
            if vol_1h < floor_v:
                red_flags.append(f"Volume 1j terlalu mati (${vol_1h:,.0f} < ${eff_watch_vol:,.0f})")
    else:
        if liq < eff_min_liq:
            red_flags.append(f"LP terlalu tipis (${liq:,.0f} < ${eff_min_liq:,.0f} — rawan rug)")
        elif liq > 0 and mc > 0 and (mc / liq) > max_ratio:
            red_flags.append(f"Rasio MC/LP bahaya ({mc/liq:.1f}x > {max_ratio:.0f}x — illiquid)")
        if eff_watch_vol > 0 and vol_1h is not None and vol_1h < eff_watch_vol:
            red_flags.append(f"Volume 1j terlalu mati (${vol_1h:,.0f} < ${eff_watch_vol:,.0f} — pasar tidak aktif)")

    if bundler_pct >= max_bnd:
        red_flags.append(f"Bundler {bundler_pct:.1f}% melanggar batas < {max_bnd:.0f}%")
    if bot_pct >= max_bot:
        red_flags.append(f"Bot {bot_pct:.1f}% terlalu tinggi (>= {max_bot:.0f}%)")

    if stage == "full" and (not holders_missing):
        if top10_pct > max_t10:
            red_flags.append(f"Top 10 non-LP terlalu terkonsentrasi ({top10_pct:.1f}% > {max_t10:.0f}%)")
        elif top10_pct > max(0.0, max_t10 * 0.85):
            yellow_flags.append(f"Top 10 non-LP agak padat ({top10_pct:.1f}%)")
    else:
        t10_raw_cap = max(58.0, max_t10 + 34.0)
        if top10_pct > t10_raw_cap:
            red_flags.append(f"Top 10 holder terlalu padat ({top10_pct:.1f}% > {t10_raw_cap:.0f}%)")
        elif stage == "full" and top10_pct > max_t10:
            yellow_flags.append(f"Top 10 mentah (termasuk LP/CEX) {top10_pct:.1f}% — menunggu audit Top 15 non-LP")

    dev_limit = max(5.0, max_dev) if stage == "quick" else max_dev
    if dev_hold_pct >= dev_limit:
        red_flags.append(f"Dev masih pegang {dev_hold_pct:.2f}% (batas < {dev_limit:.1f}%)")

    early_cto_enabled = bool(settings.get("cto_early_exemption", False))
    eff_cto_flag = bool(cto_flag or (stage == "quick" and early_cto_enabled and defer_cto_check))
    eff_lp_safe = (
        lp_safe_pct
        if stage == "full"
        else (100.0 if (early_cto_enabled and (eff_cto_flag or dexscr_upd)) else 0.0)
    )
    is_exempt, early_cto_used = check_mature_cto_exemption(
        holders, liq, dev_hold_pct,
        bundler_pct=bundler_pct, lp_safe_pct=eff_lp_safe,
        cto_flag=eff_cto_flag, dexscr_upd=dexscr_upd,
        bundler_top15_cnt=bundler_top15_cnt,
        early_cto_enabled=early_cto_enabled,
    )
    if rug_ratio_pct >= 70.0:
        if is_exempt:
            yellow_flags.append(f"Deployer awal punya rug_ratio {rug_ratio_pct:.0f}% (namun token sudah mapan/CTO, dev hold {dev_hold_pct:.2f}%)")
        else:
            red_flags.append(f"Riwayat dev rug_ratio ekstrem ({rug_ratio_pct:.0f}%)")
    elif stage == "full" and rug_ratio_pct >= 40.0:
        yellow_flags.append(f"Riwayat dev rug_ratio waspada ({rug_ratio_pct:.0f}%)")

    if cre_cnt >= 50:
        if is_exempt:
            yellow_flags.append(f"Deployer awal pernah buat {cre_cnt} token (cek CTO/komunitas)")
        else:
            red_flags.append(f"Dev mass-deployer ({cre_cnt} token pernah dibuat)")

    if del_post >= 2:
        if is_exempt:
            yellow_flags.append(f"Akun X pernah hapus {del_post} post lama")
        else:
            red_flags.append(f"Akun X hapus {del_post} post token lama (serial farmer)")

    if renames >= 3:
        red_flags.append(f"Akun X sudah ganti nama {renames}x")
    elif stage == "full" and renames >= 1:
        yellow_flags.append(f"Riwayat X pernah ganti nama {renames}x (cek tanggal)")

    return red_flags, yellow_flags, {
        "mature_mid": is_exempt,
        "early_cto_used": early_cto_used,
        "exempt_cre_rug": bool(is_exempt and (cre_cnt >= 50 or rug_ratio_pct >= 70.0)),
        "early_mode": in_early_band,
    }


def build_trade_plan(
    price: float,
    mc: float,
    settings: dict[str, Any],
    kline_15m: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    sl_pct_num = ffloat(settings.get("sl_pct", 20.0))
    sl_pct = sl_pct_num / 100.0
    dyn_sl = bool(settings.get("dynamic_support_sl", True))
    min_sl_num = ffloat(settings.get("min_sl_pct", 15.0))
    max_sl_num = ffloat(settings.get("max_sl_pct", 24.0))
    if min_sl_num > max_sl_num:
        min_sl_num, max_sl_num = max_sl_num, min_sl_num
    # Never let Dynamic SL widen a tighter user-configured sl_pct (e.g. sl_pct=10% with default min_sl_pct=15%)
    eff_min_sl_num = min(min_sl_num, sl_pct_num) if sl_pct_num > 0 else min_sl_num
    min_sl = eff_min_sl_num / 100.0
    max_sl = max(eff_min_sl_num, max_sl_num) / 100.0

    tp1_m = ffloat(settings.get("tp1_mult", 1.4))
    tp2_m = ffloat(settings.get("tp2_mult", 2.0))
    tp3_m = ffloat(settings.get("tp3_mult", 3.0))
    base_scout_usd = ffloat(settings.get("scout_size_usd", 35.0))
    adaptive_tp = bool(settings.get("adaptive_tp_by_mc", True))
    equal_risk = bool(settings.get("equal_risk_sizing", True))
    soft_bep_pct = max(0.0, ffloat(settings.get("soft_bep_trigger_pct", 20.0)))

    sup_12h = ffloat((kline_15m or {}).get("support_12h"))
    sup_6h = ffloat((kline_15m or {}).get("recent_support_6h"))
    res_12h = ffloat((kline_15m or {}).get("resistance_12h"))
    trend_12h = str((kline_15m or {}).get("trend_12h") or "")
    # In a confirmed 12h UPTREND with higher lows, anchor SL/Entry to active 6h swing support when higher than 12h floor
    use_sup_6h = bool(trend_12h == "UPTREND" and sup_6h > sup_12h and sup_6h < price)
    anchor_sup = sup_6h if use_sup_6h else sup_12h

    # Anchor Entry Zone & Dynamic Support-Based SL neatly below active Support wick (4.5% buffer, clamped [min_sl, max_sl])
    entry_low = price * 0.94
    entry_high = price * 1.02
    sl_price = price * (1.0 - sl_pct)
    sl_source = "FIXED"
    if price > 0 and anchor_sup > 0 and anchor_sup < price:
        dist_sup_from_p = (price - anchor_sup) / price
        if 0.015 <= dist_sup_from_p <= 0.18:
            entry_low = max(price * 0.88, anchor_sup * 1.008)
        elif dist_sup_from_p > 0.18:
            entry_low = max(price * 0.86, anchor_sup * 1.05)
        if dyn_sl and 0.0 < dist_sup_from_p <= (max_sl + 0.04):
            cand_sl = anchor_sup * 0.955  # 4.5% wick buffer below active Support
            max_cap_p = price * (1.0 - max_sl)
            sl_price = max(max_cap_p, min(price * (1.0 - min_sl), cand_sl))
            sl_source = "MAX_SL_CAP" if cand_sl < max_cap_p else ("SUPPORT_6H" if use_sup_6h else "SUPPORT_12H")

    eff_sl_pct = ((price - sl_price) / price * 100.0) if (price > 0 and sl_price > 0) else sl_pct_num
    sl_mc = mc * (sl_price / price) if (price > 0 and mc > 0) else mc * (1.0 - sl_pct)

    # V4.2 Adaptive TP Ladder by Mid-Cap Tier & 12h Resistance Ceiling (NEVER inflates conservative user TPs!)
    tp_source = "FIXED"
    if adaptive_tp:
        if mc >= 6_000_000.0:
            if tp1_m > 1.25 or tp2_m > 1.60 or tp3_m > 2.20:
                tp_source = "MC_LARGE"
            tp1_m = min(tp1_m, 1.25)
            tp2_m = min(tp2_m, 1.60)
            tp3_m = min(tp3_m, 2.20)
        elif mc >= 2_000_000.0:
            if tp1_m > 1.30 or tp2_m > 1.80 or tp3_m > 2.60:
                tp_source = "MC_MID"
            tp1_m = min(tp1_m, 1.30)
            tp2_m = min(tp2_m, 1.80)
            tp3_m = min(tp3_m, 2.60)
        if price > 0 and res_12h > 0:
            res_mult = (res_12h * 0.98) / price
            if 1.12 <= res_mult < tp1_m:
                tp1_m = round(res_mult, 4)
                tp_source = "RES_12H"
        tp1_m = max(1.05, round(tp1_m, 4))
        if tp2_m <= tp1_m:
            tp2_m = round(tp1_m + 0.15, 4)
        if tp3_m <= tp2_m:
            tp3_m = round(tp2_m + 0.20, 4)

    # Keep effective Soft BEP strictly reachable below TP1 when adaptive TP lowers TP1
    eff_soft_bep_pct = compute_soft_bep_trigger_pct(soft_bep_pct, tp1_m)

    scout_usd = compute_position_size_usd(base_scout_usd, eff_sl_pct, ref_sl_pct=sl_pct_num, equal_risk=equal_risk)

    return {
        "scout_usd": scout_usd,
        "base_scout_usd": base_scout_usd,
        "sl_pct": round(eff_sl_pct, 1),
        "sl_source": sl_source,
        "tp_source": tp_source,
        "soft_bep_trigger_pct": round(eff_soft_bep_pct, 1),
        "tp1_mult": tp1_m,
        "tp2_mult": tp2_m,
        "tp3_mult": tp3_m,
        "entry_low": entry_low,
        "entry_high": entry_high,
        "sl_price": sl_price,
        "sl_mc": sl_mc,
        "tp1_price": price * tp1_m,
        "tp1_mc": mc * tp1_m,
        "tp2_price": price * tp2_m,
        "tp2_mc": mc * tp2_m,
        "tp3_price": price * tp3_m,
        "tp3_mc": mc * tp3_m,
        "support_12h": sup_12h,
        "anchor_support": anchor_sup,
        "resistance_12h": res_12h,
        "trend_12h": trend_12h,
    }


def passes_volume_gate(
    vol_1h: float,
    vol_5m: float,
    vol_6h: float,
    liq: float,
    buy_vol_1h: float,
    sell_vol_1h: float,
    settings: dict[str, Any],
    *,
    age_hours: Optional[float] = None,
    mc: float = 0.0,
    discovery_phase: str = "",
    buys_5m: int = 0,
    sells_5m: int = 0,
) -> tuple[bool, bool, str]:
    """V4.1+V2.1 Adaptive Volume Gate by Token Age & Discovery Phase.

    Returns (passed, is_adaptive_pass, reason):
    - Standard pass: vol_1h >= min_vol_1h and vol_5m >= min_vol_5m
    - Early phase ($80K..$250K): age-calibrated floors (young <2h, emerging <12h, mature >=12h)
    - Confirmed adaptive_vol_by_phase: young launch (<2h) & emerging (2-12h) with positive buy flow
    - Legacy Established Mid-Cap fallback: LP >= $150K or Vol 6h >= $120K with vol_1h >= adaptive_min_vol_1h
    """
    min_v1 = ffloat(settings.get("min_vol_1h", 25000.0))
    min_v5 = ffloat(settings.get("min_vol_5m", 2000.0))
    if vol_1h >= min_v1 and vol_5m >= min_v5:
        return True, False, ""

    flow_known = (buy_vol_1h > 0 or sell_vol_1h > 0)
    txns_known = (buys_5m + sells_5m) > 0
    mc_min = ffloat(settings.get("mc_min", 250000.0))
    early_disc_on = bool(settings.get("early_discovery_enabled", False))
    early_mc_min = ffloat(settings.get("early_mc_min", 80000.0))
    eff_phase = discovery_phase or (
        "early" if (early_disc_on and mc > 0 and early_mc_min <= mc < mc_min) else "confirmed"
    )

    if eff_phase == "early":
        healthy_early = (buy_vol_1h >= sell_vol_1h * 0.90) if flow_known else (
            (buys_5m >= sells_5m) if txns_known else True
        )
        if not healthy_early:
            return False, False, ""
        if age_hours is not None and age_hours < 2.0:
            if vol_1h >= 2_000.0 and vol_5m >= 400.0:
                return True, True, f"Adaptive Early (<2j): Vol 1h ${vol_1h:,.0f}, 5m ${vol_5m:,.0f}"
            return False, False, ""
        if age_hours is None or age_hours < 12.0:
            if vol_1h >= 5_000.0 and vol_5m >= 750.0:
                return True, True, f"Adaptive Early (<12j): Vol 1h ${vol_1h:,.0f}, 5m ${vol_5m:,.0f}"
            return False, False, ""
        if vol_1h >= 12_000.0 and vol_5m >= 1_200.0:
            return True, True, f"Adaptive Early (>=12j): Vol 1h ${vol_1h:,.0f}, 5m ${vol_5m:,.0f}"
        return False, False, ""

    if bool(settings.get("adaptive_vol_by_phase", False)) and age_hours is not None:
        if age_hours < 2.0:
            pos_flow = (buy_vol_1h >= sell_vol_1h * 1.05) if flow_known else (
                (buys_5m > sells_5m) if txns_known else True
            )
            if pos_flow and vol_1h >= max(8_000.0, min_v1 * 0.40) and vol_5m >= max(1_200.0, min_v5 * 0.75):
                return (
                    True,
                    True,
                    f"Adaptive Launch (<2j, {age_hours:.1f}j): Vol 5m ${vol_5m:,.0f} & arus beli aktif",
                )
        elif age_hours < 12.0:
            healthy_em = (buy_vol_1h >= sell_vol_1h * 0.98) if flow_known else True
            if healthy_em and vol_1h >= max(15_000.0, min_v1 * 0.70) and vol_5m >= min_v5:
                return (
                    True,
                    True,
                    f"Adaptive Emerging (2-12j, {age_hours:.1f}j): Vol 1h ${vol_1h:,.0f}",
                )

    adapt_v1 = ffloat(settings.get("adaptive_min_vol_1h", 15000.0))
    min_v5_adapt = min(min_v5, max(750.0, min_v5 * 0.50)) if min_v5 > 0 else 0.0
    established = (liq >= 150_000.0) or (vol_6h >= 120_000.0)
    healthy_flow = (buy_vol_1h >= sell_vol_1h * 0.95) if flow_known else True
    if adapt_v1 > 0 and vol_1h >= adapt_v1 and vol_5m >= min_v5_adapt and established and healthy_flow:
        return (
            True,
            True,
            f"Adaptive Mid-Cap aktif: Vol 1h ${vol_1h:,.0f} didukung LP ${liq:,.0f} / Vol 6h ${vol_6h:,.0f}",
        )
    return False, False, ""


def detect_velocity_spike(
    vol_5m: float,
    vol_1h: float,
    chg_5m: float,
    buys_5m: int,
    sells_5m: int,
    settings: dict[str, Any],
) -> tuple[bool, float]:
    """V4.1 Watchlist Velocity Spike Detector (0 GMGN quota — runs on free 30s DexScreener feed).

    Fires when 5m volume surges >= velocity_spike_mult (default 3.0x) above the prior 55m 5-min baseline
    with green 5m price impulse (+1.5%+) and buyer dominance.
    """
    min_v5 = max(1200.0, ffloat(settings.get("min_vol_5m", 2000.0)))
    spike_mult = max(1.5, ffloat(settings.get("velocity_spike_mult", 3.0)))
    if vol_5m < min_v5 or chg_5m < 1.5:
        return False, 0.0
    # Use prior 55m baseline (excludes current 5m surge from denominator so spikes aren't capped at 12x)
    prior_55m = max(0.0, vol_1h - vol_5m)
    avg_5m = max(100.0, prior_55m / 11.0)
    mult = vol_5m / avg_5m
    if mult < spike_mult:
        return False, round(mult, 2)
    txns_known = (buys_5m + sells_5m) > 0
    if txns_known and (buys_5m < sells_5m or buys_5m < 3):
        return False, round(mult, 2)
    return True, round(mult, 2)


def max_mc_lp_for(mc: float, liq: float, mode: str = MODE_MIDCAP) -> float:
    """Realistic constant-product AMM MC/LP ratio limit for Mid-Cap Solana pools."""
    if liq >= 250_000:
        return 38.0
    if liq >= 120_000:
        return 28.0
    return 20.0


def quick_screen_candidate(cand: dict[str, Any], settings: dict[str, Any]) -> tuple[bool, list[str]]:
    """Stage 1 zero-API-cost kill-switch on raw Mid-Cap radar rows before spending GMGN audit calls."""
    cre_cnt = fint(cand.get("creator_created_count")) if cand.get("creator_created_count") is not None else 0
    has_vol = "vol_1h" in cand and cand.get("vol_1h") is not None
    has_cto_meta = (
        ("cto_flag" in cand and cand.get("cto_flag") is not None)
        or ("dexscr_update_link" in cand and cand.get("dexscr_update_link") is not None)
    )
    cand_age_h: Optional[float] = None
    if cand.get("age_hours") is not None:
        cand_age_h = max(0.0, ffloat(cand.get("age_hours")))
    else:
        pts_raw = fint(cand.get("pair_created_ts"))
        if pts_raw > 1_600_000_000:
            cand_age_h = round(max(0.0, (time.time() - pts_raw) / 3600.0), 2)
    reds, _, _ = evaluate_kill_switches(
        stage="quick",
        mc=ffloat(cand.get("mc")),
        liq=ffloat(cand.get("liq")),
        vol_1h=ffloat(cand.get("vol_1h")) if has_vol else None,
        bundler_pct=ffloat(cand.get("bundler")),
        bot_pct=0.0,
        top10_pct=ffloat(cand.get("top10")),
        dev_hold_pct=ffloat(cand.get("dev_hold")),
        rug_ratio_pct=pct_val(cand.get("rug_ratio")),
        cre_cnt=cre_cnt,
        del_post=fint(cand.get("twitter_del_post_token_count")),
        renames=fint(cand.get("twitter_rename_count")),
        holders=fint(cand.get("holders")),
        settings=settings,
        vol_is_avg=bool(cand.get("vol_is_avg")),
        holders_missing=True,
        cto_flag=bool(cand.get("cto_flag")),
        dexscr_upd=bool(cand.get("dexscr_update_link")),
        defer_cto_check=(not has_cto_meta),
        age_hours=cand_age_h,
    )
    return (len(reds) == 0), reds


def analyze_top15_holders(holders_data: Optional[dict[str, Any]]) -> dict[str, Any]:
    lst = (holders_data or {}).get("list") or []
    rows: list[dict[str, Any]] = []
    non_lp = 0
    top10_non_lp = 0.0
    max_non_lp_pct = 0.0
    max_lp_pct = 0.0
    ti_cnt = 0
    ti_pct = 0.0
    underwater_cnt = 0
    profit_heavy_cnt = 0
    upnl_known_cnt = 0
    bundler_cnt = 0
    creator_in_top15_pct = 0.0
    kol_holders: list[dict[str, Any]] = []
    cex_holders: list[dict[str, Any]] = []
    # V4.1 Smart Money Active-Hold & Accumulation vs Distribution metrics
    sm_holding_cnt = 0
    sm_holding_pct = 0.0
    sm_adding_cnt = 0
    sm_dumping_cnt = 0
    accumulators_cnt = 0
    distributors_cnt = 0
    top15_netflow_usd = 0.0

    for h in lst:
        cex_name = detect_cex_name(h)
        is_cex = bool(cex_name)
        is_lp = (not is_cex) and ((h.get("addr_type") == 2) or bool(h.get("exchange")))
        pct = ffloat(h.get("amount_percentage")) * 100.0
        usd = ffloat(h.get("usd_value"))
        upnl_raw = h.get("unrealized_pnl")
        upnl_pct = (ffloat(upnl_raw) * 100.0) if upnl_raw is not None else None
        ti = bool(h.get("transfer_in"))
        raw_tags = list(h.get("tags") or []) + list(h.get("maker_token_tags") or [])
        wt_v2 = str(h.get("wallet_tag_v2") or "").strip()
        if wt_v2:
            raw_tags.append(wt_v2)
        tags = sorted(set(str(t) for t in raw_tags if t))
        tags_low = [t.lower() for t in tags]
        tw = h.get("twitter_username") or ""
        avg_cost = ffloat(h.get("avg_cost"))

        # Read _cur vs history_* as consistent pairs (NEVER mix current buy=0 with old lifetime sell!)
        if h.get("buy_volume_cur") is not None or h.get("sell_volume_cur") is not None:
            buy_vol = ffloat(h.get("buy_volume_cur"))
            sell_vol = ffloat(h.get("sell_volume_cur"))
        else:
            buy_vol = ffloat(h.get("history_bought_cost"))
            sell_vol = ffloat(h.get("history_sold_income"))
        raw_netflow = h.get("netflow_usd")
        netflow = ffloat(raw_netflow) if raw_netflow is not None else (buy_vol - sell_vol)
        if netflow == 0.0 and (buy_vol > 0 or sell_vol > 0):
            netflow = buy_vol - sell_vol
        raw_sap = h.get("sell_amount_percentage")
        has_sell_pct = (raw_sap is not None) and (str(raw_sap).strip() != "")
        sell_amt_pct = _ratio_to_pct(raw_sap) if has_sell_pct else 0.0

        if is_cex:
            cex_holders.append({
                "exchange": cex_name,
                "address": h.get("address", "")[:8],
                "pct": round(pct, 2),
                "usd": round(usd, 0),
            })
        elif is_lp:
            max_lp_pct = max(max_lp_pct, pct)
        else:
            non_lp += 1
            if non_lp <= 10:
                top10_non_lp += pct
            max_non_lp_pct = max(max_non_lp_pct, pct)
            if ti:
                ti_cnt += 1
                ti_pct += pct
            if upnl_pct is not None:
                upnl_known_cnt += 1
                if upnl_pct < 0:
                    underwater_cnt += 1
                elif upnl_pct >= 80.0:
                    profit_heavy_cnt += 1
            is_bnd = any("bundler" in t for t in tags_low)
            is_cre = any("creator" in t or t == "dev" for t in tags_low)
            if is_bnd:
                bundler_cnt += 1
            if is_cre:
                creator_in_top15_pct += pct
            if tw or any("kol" in t or "renowned" in t for t in tags_low):
                kol_holders.append({
                    "address": h.get("address", "")[:8],
                    "twitter": tw or "KOL",
                    "pct": round(pct, 2),
                    "usd": round(usd, 0),
                    "upnl_pct": round(upnl_pct, 1) if upnl_pct is not None else None,
                })

            # V4.1 Accumulation vs Distribution forensic classification (skip bundlers/creators from positive SM)
            if not is_bnd and not is_cre:
                if buy_vol > 0 or sell_vol > 0 or netflow != 0.0:
                    top15_netflow_usd += netflow
                is_accum = (
                    buy_vol >= 500.0
                    and (sell_vol <= 0.0 or buy_vol >= sell_vol * 1.25)
                    and sell_amt_pct <= 25.0
                )
                # Require real token-bag reduction (not healthy 15-25% initial-out profit-taking on 5x-10x Mid-Caps!)
                if has_sell_pct:
                    is_distrib = sell_vol >= 500.0 and sell_amt_pct >= 50.0
                else:
                    is_distrib = sell_vol >= 500.0 and sell_vol > buy_vol * 1.25 and sell_vol > usd
                if is_accum:
                    accumulators_cnt += 1
                elif is_distrib:
                    distributors_cnt += 1

                is_smart_tier = (
                    bool(tw)
                    or any(k in t for t in tags_low for k in ("kol", "renowned", "smart_degen", "smart_money", "whale"))
                    or (usd >= 50_000.0 and pct >= 1.0)
                )
                if is_smart_tier and pct >= 0.15:
                    sm_holding_cnt += 1
                    sm_holding_pct += pct
                    if is_accum:
                        sm_adding_cnt += 1
                    elif is_distrib:
                        sm_dumping_cnt += 1

        addr = h.get("address", "")
        rows.append({
            "role": "CEX" if is_cex else ("LP" if is_lp else f"#{non_lp}"),
            "cex_name": cex_name,
            "address": addr,
            "short_addr": (addr[:5] + "…" + addr[-4:]) if len(addr) > 10 else addr,
            "pct": round(pct, 2),
            "usd": round(usd, 1),
            "upnl_pct": round(upnl_pct, 1) if upnl_pct is not None else None,
            "avg_cost": avg_cost,
            "transfer_in": ti,
            "twitter": tw,
            "tags": [t for t in tags if t not in ("top_holder",)],
        })

    cex_names = list(dict.fromkeys(c["exchange"] for c in cex_holders))
    return {
        "rows": rows,
        "non_lp_count": non_lp,
        "top10_non_lp_pct": round(top10_non_lp, 2),
        "max_non_lp_pct": round(max_non_lp_pct, 2),
        "max_lp_pct": round(max_lp_pct, 2),
        "transfer_in_cnt": ti_cnt,
        "transfer_in_pct": round(ti_pct, 2),
        "underwater_cnt": underwater_cnt,
        "profit_heavy_cnt": profit_heavy_cnt,
        "upnl_known_cnt": upnl_known_cnt,
        "bundler_top15_cnt": bundler_cnt,
        "creator_in_top15_pct": round(creator_in_top15_pct, 2),
        "kol_holders": kol_holders,
        "kol_holding_cnt": len(kol_holders),
        "cex_holders": cex_holders,
        "cex_names": cex_names,
        "sm_holding_cnt": sm_holding_cnt,
        "sm_holding_pct": round(sm_holding_pct, 2),
        "sm_adding_cnt": sm_adding_cnt,
        "sm_dumping_cnt": sm_dumping_cnt,
        "accumulators_cnt": accumulators_cnt,
        "distributors_cnt": distributors_cnt,
        "top15_netflow_usd": round(top15_netflow_usd, 0),
    }


def _parse_candles(kline_data: Optional[Any]) -> list[dict[str, float]]:
    if isinstance(kline_data, dict):
        raw_lst = kline_data.get("list") or []
    elif isinstance(kline_data, list):
        raw_lst = kline_data
    else:
        raw_lst = []
    candles: list[dict[str, float]] = []
    for c in raw_lst:
        if not isinstance(c, dict):
            continue
        ts = ffloat(c.get("ts") or c.get("time"))
        if ts > 1e12:
            ts /= 1000.0
        o = ffloat(c.get("open"))
        h = ffloat(c.get("high"))
        lo = ffloat(c.get("low"))
        cl = ffloat(c.get("close"))
        v = ffloat(c.get("volume"))
        if o > 0 and h > 0 and lo > 0 and cl > 0 and h >= lo:
            candles.append({
                "ts": ts,
                "open": o,
                "high": max(h, o, cl),
                "low": min(lo, o, cl),
                "close": cl,
                "volume": max(0.0, v),
            })
    candles.sort(key=lambda x: x["ts"])
    return candles


def analyze_kline_5m(kline_data: Optional[Any], current_price: float) -> dict[str, Any]:
    candles = _parse_candles(kline_data)
    if not candles:
        return {"candles": 0, "points": [], "higher_low": False, "last_candle_green": False, "summary": "Belum ada data kline 5m"}

    highs = [c["high"] for c in candles if c["high"] > 0]
    lows = [c["low"] for c in candles if c["low"] > 0]
    vols = [c["volume"] for c in candles]
    points = [[int(c["ts"]), c["close"]] for c in candles]
    ohlcv = [[int(c["ts"]), c["open"], c["high"], c["low"], c["close"], round(c["volume"], 2)] for c in candles[-60:]]
    recent_high = max(highs) if highs else current_price
    recent_low = min(lows) if lows else current_price
    drawdown_from_high = ((current_price - recent_high) / recent_high * 100.0) if recent_high > 0 else 0.0
    last_c = candles[-1]
    last_green = last_c["close"] >= last_c["open"]

    higher_low = False
    if len(candles) >= 3:
        prev_min_low = min(c["low"] for c in candles[-4:-1])
        higher_low = last_c["low"] >= (prev_min_low * 0.985) and last_c["close"] >= last_c["open"] * 0.995
    elif last_green:
        higher_low = True

    return {
        "candles": len(candles),
        "points": points[-60:],
        "ohlcv": ohlcv,
        "recent_high": recent_high,
        "recent_low": recent_low,
        "drawdown_pct": round(drawdown_from_high, 1),
        "last_vol_5m": round(vols[-1], 1) if vols else 0.0,
        "last_candle_green": last_green,
        "higher_low": higher_low,
        "summary": (
            f"High 3j: ${recent_high:.7f} | Drawdown: {drawdown_from_high:+.1f}% | "
            f"Candle 5m: {'HIJAU' if last_green else 'MERAH'}"
            + (" (Higher-Low)" if higher_low else "")
            + f" (vol ${vols[-1]:,.0f})"
            if vols else "Data kline tipis"
        ),
    }


def analyze_kline_15m(kline_data: Optional[Any], current_price: float) -> dict[str, Any]:
    """Analyze 15m candles (12h-24h) for Mid-Cap Swing Support/Resistance 12j & Trend Structure."""
    candles = _parse_candles(kline_data)
    if not candles:
        return {
            "candles": 0,
            "points": [],
            "support_12h": 0.0,
            "recent_support_6h": 0.0,
            "resistance_12h": 0.0,
            "trend_12h": "UNKNOWN",
            "change_12h_pct": 0.0,
            "dist_support_pct": 0.0,
            "dist_recent_support_pct": 0.0,
            "dist_resistance_pct": 0.0,
            "range_pos_pct": 50.0,
            "last_candle_green": False,
            "summary": "Belum ada data chart 15m",
        }

    # Use last 48 candles (12 hours) for primary Support/Resistance & Trend structure
    win = candles[-48:] if len(candles) >= 48 else candles
    eff_p = current_price if current_price > 0 else win[-1]["close"]
    pos_lows = [c["low"] for c in win if c["low"] > 0]
    pos_highs = [c["high"] for c in win if c["high"] > 0]
    sup_12h = min(pos_lows) if pos_lows else eff_p
    res_12h = max(pos_highs) if pos_highs else eff_p
    first_open = win[0]["open"] or win[0]["close"]
    last_close = win[-1]["close"]
    chg_12h = ((last_close - first_open) / first_open * 100.0) if first_open > 0 else 0.0
    dist_sup = ((eff_p - sup_12h) / sup_12h * 100.0) if sup_12h > 0 else 0.0
    dist_res = ((res_12h - eff_p) / eff_p * 100.0) if eff_p > 0 else 0.0
    span = res_12h - sup_12h
    range_pos = ((eff_p - sup_12h) / span * 100.0) if span > 0 else 50.0
    range_pos = max(0.0, min(100.0, range_pos))

    trend_12h = "SIDEWAYS" if len(win) >= 12 else "UNKNOWN"
    recent_sup_6h = sup_12h
    if len(win) >= 12:
        mid_idx = len(win) // 2
        h1 = win[:mid_idx]
        h2 = win[mid_idx:]
        h1_low = min(c["low"] for c in h1 if c["low"] > 0)
        h2_low = min(c["low"] for c in h2 if c["low"] > 0)
        # Only anchor a separate 6h swing support when >= 8h of 15m candles exist (stops young +1000% rockets bypassing overextended_guard!)
        recent_sup_6h = h2_low if len(win) >= 32 else sup_12h
        h1_high = max(c["high"] for c in h1 if c["high"] > 0)
        h2_high = max(c["high"] for c in h2 if c["high"] > 0)
        h1_avg = sum(c["close"] for c in h1) / len(h1)
        h2_avg = sum(c["close"] for c in h2) / len(h2)
        recent_tail = win[-4:]
        tail_dump = (recent_tail[-1]["close"] < recent_tail[0]["open"] * 0.88)
        if (
            (not tail_dump)
            and range_pos >= 42.0
            and (
                (h2_low >= h1_low * 0.99 and h2_high >= h1_high * 1.01 and h2_avg >= h1_avg * 1.02)
                or (chg_12h >= 8.0 and last_close >= h2_low * 1.02 and last_close >= h1_avg)
            )
        ):
            trend_12h = "UPTREND"
        elif (h2_high <= h1_high * 0.96 and h2_low <= h1_low * 0.97 and h2_avg <= h1_avg * 0.96) or (
            chg_12h <= -12.0 and range_pos <= 42.0
        ):
            trend_12h = "DOWNTREND"

    dist_recent_sup = ((eff_p - recent_sup_6h) / recent_sup_6h * 100.0) if recent_sup_6h > 0 else dist_sup
    last_green = win[-1]["close"] >= win[-1]["open"]
    points = [[int(c["ts"]), c["close"]] for c in candles[-96:]]
    ohlcv = [[int(c["ts"]), c["open"], c["high"], c["low"], c["close"], round(c["volume"], 2)] for c in candles[-72:]]
    summary = (
        f"Tren 12j: {trend_12h} ({chg_12h:+.1f}%) | "
        f"Support 12j: ${sup_12h:.7f} ({dist_sup:+.1f}%) | "
        f"Resistance 12j: ${res_12h:.7f} ({dist_res:+.1f}%)"
    )
    return {
        "candles": len(candles),
        "points": points,
        "ohlcv": ohlcv,
        "support_12h": sup_12h,
        "recent_support_6h": recent_sup_6h,
        "resistance_12h": res_12h,
        "trend_12h": trend_12h,
        "change_12h_pct": round(chg_12h, 1),
        "dist_support_pct": round(dist_sup, 1),
        "dist_recent_support_pct": round(dist_recent_sup, 1),
        "dist_resistance_pct": round(dist_res, 1),
        "range_pos_pct": round(range_pos, 1),
        "last_candle_green": last_green,
        "summary": summary,
    }


def classify_entry_timing(
    price: float,
    price_5m: float,
    ath_price: float,
    buy_vol_5m: float,
    sell_vol_5m: float,
    buys_5m: int = 0,
    sells_5m: int = 0,
    vol_5m: float = 0.0,
    min_vol_5m: float = 2000.0,
    kline_audit: Optional[dict[str, Any]] = None,
) -> tuple[str, str]:
    """Entry timing classifier — NEVER labels $0/dead 5m volume as SIAP_ENTRY!"""
    eff_vol_5m = max(vol_5m, buy_vol_5m + sell_vol_5m)
    if eff_vol_5m <= 0.0 and buys_5m == 0 and sells_5m == 0:
        return "VOL_SEPI", "Volume 5m mati ($0) — belum ada arus beli aktif"
    if min_vol_5m > 0 and eff_vol_5m < min_vol_5m:
        return "VOL_SEPI", f"Volume 5m masih tipis (${eff_vol_5m:,.0f} < ${min_vol_5m:,.0f})"

    chg_5m = ((price - price_5m) / price_5m * 100.0) if (price > 0 and price_5m > 0) else 0.0
    dd_ath = ((price - ath_price) / ath_price * 100.0) if (price > 0 and ath_price > 0) else 0.0
    if sell_vol_5m > 0:
        bs_ratio = buy_vol_5m / sell_vol_5m
    elif sells_5m > 0:
        bs_ratio = buys_5m / sells_5m
    else:
        bs_ratio = 2.0 if (buy_vol_5m > 0 or buys_5m > 0) else 1.0

    last_green = bool((kline_audit or {}).get("last_candle_green", True))
    has_kline = bool((kline_audit or {}).get("candles", 0) >= 3)

    if chg_5m >= 40.0 and dd_ath > -12.0:
        return "TUNGGU_PULLBACK", f"Barusan melonjak vertikal {chg_5m:+.0f}% dalam 5m dekat ATH — tunggu koreksi dulu"
    if chg_5m <= -12.0 or (bs_ratio < 0.58 and chg_5m < -4.0):
        return "PISAU_JATUH", f"Tekanan jual 5m dominan ({chg_5m:+.1f}%, Buy/Sell {bs_ratio:.2f}x) — tunggu konfirmasi candle hijau"
    if has_kline and (not last_green) and chg_5m <= -5.0 and bs_ratio < 0.90:
        return "PISAU_JATUH", f"Candle 5m masih merah ({chg_5m:+.1f}%, Buy/Sell {bs_ratio:.2f}x) — tunggu pantulan hijau"
    if dd_ath <= -18.0 and bs_ratio >= 0.90:
        return "SIAP_ENTRY", f"Pullback {dd_ath:.0f}% dari ATH dengan arus beli 5m aktif ({bs_ratio:.2f}x)"
    return "SIAP_ENTRY", f"Arus 5m sehat ({chg_5m:+.1f}%, Buy/Sell {bs_ratio:.2f}x, Vol ${eff_vol_5m:,.0f})"


def evaluate_sniper_trigger(
    audit: dict[str, Any],
    live_price: float,
    live_mc: float,
    live_liq: Optional[float],
    live_chg_5m: float,
    buys_5m: int,
    sells_5m: int,
    vol_5m: Optional[float],
    ohlcv_5m: Optional[list[dict[str, float]]],
    settings: dict[str, Any],
    kline_15m: Optional[dict[str, Any]] = None,
) -> tuple[str, str]:
    """Stage-2 Watcher evaluator for ARMED Mid-Cap tokens (returns 'TRIGGER' | 'WAIT' | 'DISARM')."""
    base_p = ffloat(audit.get("signal_price")) or ffloat(audit.get("price"))
    sl_pct = ffloat(settings.get("sl_pct", 20.0)) / 100.0
    max_sl_pct = max(sl_pct, ffloat(settings.get("max_sl_pct", 24.0)) / 100.0)
    mc_min = ffloat(settings.get("mc_min", 250000))
    min_liq = ffloat(settings.get("min_liquidity", 30000))
    min_vol_5m = ffloat(settings.get("min_vol_5m", 2000))
    mc_max = ffloat(settings.get("mc_max", 15000000))
    max_dist_sup = ffloat(settings.get("max_dist_support_pct", 32.0))
    min_room_res = ffloat(settings.get("min_room_resistance_pct", 8.0))

    if live_price <= 0:
        return "WAIT", "Menunggu feed harga live..."

    detail = audit.get("detail") or {}
    if live_mc > 0 and mc_min > 0 and live_mc < mc_min * 0.90:
        return "DISARM", f"Batal bidik: MC jatuh di bawah batas Mid-Cap (${live_mc:,.0f} < ${mc_min * 0.90:,.0f})"
    if detail.get("overextended_guard") and base_p > 0 and live_price <= base_p * 0.55:
        dd_ov = ((live_price / base_p) - 1.0) * 100.0
        return "DISARM", f"Batal bidik: harga crash {dd_ov:+.1f}% dari saat Siap Bidik"
    k15 = kline_15m if isinstance(kline_15m, dict) else (detail.get("kline_15m") if isinstance(detail.get("kline_15m"), dict) else None)
    k15_trend = str((k15 or {}).get("trend_12h") or "")
    sup_12h = ffloat((k15 or {}).get("support_12h"))
    sup_6h = ffloat((k15 or {}).get("recent_support_6h"))
    res_12h = ffloat((k15 or {}).get("resistance_12h"))
    eff_sup = sup_6h if (k15_trend == "UPTREND" and sup_6h > sup_12h and sup_6h < live_price) else sup_12h
    disarm_sup = sup_12h if sup_12h > 0 else eff_sup

    # Fix Catch-22 deadlock: when armed because price was overextended above Support,
    # anchor disarm floor to structural 12h Support break so elevated 6h swings never prematurely DISARM healthy pullbacks!
    if detail.get("overextended_guard") and disarm_sup > 0:
        disarm_floor = disarm_sup * 0.955
    else:
        plan_sl = ffloat((detail.get("plan") or {}).get("sl_price"))
        disarm_floor = plan_sl if (plan_sl > 0 and base_p > 0 and plan_sl >= base_p * (1.0 - max_sl_pct)) else (base_p * (1.0 - sl_pct) if base_p > 0 else 0.0)
    if disarm_floor > 0 and live_price <= disarm_floor:
        dd_now = ((live_price / base_p) - 1.0) * 100.0 if base_p > 0 else -sl_pct * 100.0
        return "DISARM", f"Batal bidik: harga sudah jebol batas Support/SL ({dd_now:+.1f}%)"
    if live_liq is not None and live_liq < min_liq * 0.85:
        return "DISARM", f"Batal bidik: LP menyusut drastis ke ${live_liq:,.0f}"
    if live_mc > 0 and live_mc > mc_max * 1.6:
        return "DISARM", f"Batal bidik: MC sudah lari terlalu tinggi (${live_mc:,.0f})"
    if mc_min > 0 and not (live_mc > 0):
        return "WAIT", "Menunggu data Market Cap live..."
    if k15_trend == "DOWNTREND":
        return "WAIT", "Struktur 15m (12j) berubah DOWNTREND — tahan entry sampai tren pulih"

    # V4.1 Support-Distance Guard in Rebound Watcher: don't trigger while still overextended above active Support!
    if eff_sup > 0 and max_dist_sup > 0:
        live_dist_sup = ((live_price - eff_sup) / eff_sup) * 100.0
        if live_dist_sup > max_dist_sup * 1.05:
            max_trig_p = eff_sup * (1.0 + (max_dist_sup * 1.05) / 100.0)
            sup_est = (live_mc / live_price) if (live_mc > 0 and live_price > 0) else 0.0
            min_viable_p = max(
                disarm_floor if disarm_floor > 0 else 0.0,
                (base_p * 0.55) if (detail.get("overextended_guard") and base_p > 0) else 0.0,
                (mc_min * 0.90 / sup_est) if (mc_min > 0 and sup_est > 0) else 0.0,
            )
            if min_viable_p > 0 and max_trig_p <= min_viable_p:
                return "DISARM", f"Batal bidik: jarak Support terlalu ekstrem (+{live_dist_sup:.0f}% — zona pullback di bawah batas aman/SL)"
            return "WAIT", f"Masih terlalu jauh di atas Support (+{live_dist_sup:.1f}% > +{max_dist_sup:.0f}%) — menunggu pullback sehat"

    # V4.1 Resistance-Ceiling Guard in Rebound Watcher: don't fire straight under 12h Resistance ceiling!
    if min_room_res > 0 and res_12h > 0 and sup_12h > 0 and res_12h > sup_12h * 1.12 and (k15_trend != "UPTREND" or live_chg_5m >= 8.0):
        live_dist_res = ((res_12h - live_price) / live_price) * 100.0
        if -1.5 < live_dist_res < min_room_res:
            return "WAIT", f"Mepet atap Resistance 12j (sisa ruang {live_dist_res:+.1f}% < +{min_room_res:.0f}%) — menunggu pullback atau breakout bersih"

    ka = analyze_kline_5m(ohlcv_5m, live_price) if ohlcv_5m else None
    if ka is not None and ka.get("candles", 0) >= 2:
        last_green = bool(ka.get("last_candle_green"))
        higher_low = bool(ka.get("higher_low"))
    else:
        last_green = live_chg_5m >= 1.5
        higher_low = live_chg_5m >= 2.5
    candle_vol = ffloat((ka or {}).get("last_vol_5m"))
    live_v5 = float(vol_5m) if vol_5m is not None else 0.0
    eff_vol_5m = max(live_v5, candle_vol)

    if live_chg_5m >= 38.0:
        return "WAIT", f"Lonjakan 5m terlalu tajam ({live_chg_5m:+.1f}%) — tunggu napas dulu"
    if eff_vol_5m < min_vol_5m * 0.55:
        return "WAIT", f"Volume 5m masih sepi (${eff_vol_5m:,.0f}) — menunggu arus masuk"

    txns_known = (buys_5m + sells_5m) >= 4
    buy_dominant = (buys_5m >= sells_5m and buys_5m >= 3) if txns_known else (live_chg_5m >= 1.5)

    if last_green and buy_dominant and (higher_low or live_chg_5m >= 1.2):
        tx_txt = f", Buy {buys_5m} vs Sell {sells_5m}" if txns_known else ""
        hl_txt = " + Higher-Low" if higher_low else ""
        return "TRIGGER", f"Pantulan 5m terkonfirmasi: candle HIJAU{hl_txt} ({live_chg_5m:+.1f}%{tx_txt}, Vol 5m ${eff_vol_5m:,.0f})"

    if not last_green:
        return "WAIT", f"Menunggu candle 5m hijau (saat ini merah {live_chg_5m:+.1f}%, Buy {buys_5m}/Sell {sells_5m})"
    if not buy_dominant:
        return "WAIT", f"Menunggu dominasi beli 5m (Buy {buys_5m} vs Sell {sells_5m}, 5m {live_chg_5m:+.1f}%)"
    return "WAIT", f"Menunggu Higher-Low atau dorongan 5m >= +1.2% (saat ini {live_chg_5m:+.1f}%, Buy {buys_5m} vs Sell {sells_5m})"


def evaluate_deep_audit(
    info: dict[str, Any],
    sec: Optional[dict[str, Any]],
    holders_data: Optional[dict[str, Any]],
    settings: dict[str, Any],
    source_tag: str = "radar",
    manual_mode: bool = False,
    kline_data: Optional[Any] = None,
    kline_15m_data: Optional[Any] = None,
    narrative: Optional[dict[str, Any]] = None,
    pair_created_ts: int = 0,
    deferred_security: bool = False,
    live_vol_6h: float = 0.0,
    live_liq: Optional[float] = None,
) -> dict[str, Any]:
    addr = info.get("address", "")
    symbol = info.get("symbol", "?")
    name = info.get("name", "")
    logo = info.get("logo") or ""
    supply = ffloat(info.get("circulating_supply") or info.get("total_supply"))
    price_obj = info.get("price") or {}
    pool_obj = info.get("pool") or {}
    dev_obj = info.get("dev") or {}
    link_obj = info.get("link") or {}
    stat_obj = info.get("stat") or {}
    tags_obj = info.get("wallet_tags_stat") or {}
    fee_obj = (info.get("fee_distribution") or {}).get("platform_data") or {}

    price = ffloat(price_obj.get("price"))
    price_5m = ffloat(price_obj.get("price_5m"))
    price_1h = ffloat(price_obj.get("price_1h"))
    price_6h = ffloat(price_obj.get("price_6h"))
    chg_5m = ((price - price_5m) / price_5m * 100.0) if (price > 0 and price_5m > 0) else 0.0
    chg_1h = ((price - price_1h) / price_1h * 100.0) if (price > 0 and price_1h > 0) else 0.0
    chg_6h = ((price - price_6h) / price_6h * 100.0) if (price > 0 and price_6h > 0) else 0.0

    mc = price * supply if (price > 0 and supply > 0) else 0.0
    ath_price = ffloat(info.get("ath_price"))
    ath_mc = ath_price * supply if (ath_price > 0 and supply > 0) else 0.0
    liq = ffloat(info.get("liquidity") or pool_obj.get("liquidity"))
    if live_liq is not None:
        lv_liq = ffloat(live_liq, -1.0)
        if lv_liq >= 0.0 and (liq <= 0.0 or lv_liq < liq):
            liq = lv_liq
    mc_lp_ratio = (mc / liq) if liq > 0 else 999.0
    holders = fint(info.get("holder_count") or stat_obj.get("holder_count"))

    vol_1m = ffloat(price_obj.get("volume_1m"))
    vol_5m = ffloat(price_obj.get("volume_5m"))
    vol_1h = ffloat(price_obj.get("volume_1h"))
    vol_6h = max(ffloat(price_obj.get("volume_6h")), ffloat(live_vol_6h))
    vol_24h = ffloat(price_obj.get("volume_24h"))
    buy_vol_5m = ffloat(price_obj.get("buy_volume_5m"))
    sell_vol_5m = ffloat(price_obj.get("sell_volume_5m"))
    buy_vol_1h = ffloat(price_obj.get("buy_volume_1h"))
    sell_vol_1h = ffloat(price_obj.get("sell_volume_1h"))
    buys_5m = fint(price_obj.get("buys_5m"))
    sells_5m = fint(price_obj.get("sells_5m"))
    buys_1h = fint(price_obj.get("buys_1h"))
    sells_1h = fint(price_obj.get("sells_1h"))

    has_bundler_metric = stat_obj.get("top_bundler_trader_percentage") is not None
    has_dev_metric = (stat_obj.get("dev_team_hold_rate") is not None) or (stat_obj.get("creator_hold_rate") is not None)
    bundler_pct = pct_val(stat_obj.get("top_bundler_trader_percentage"))
    bot_pct = pct_val(stat_obj.get("top_bot_degen_percentage") or stat_obj.get("bot_degen_rate"))
    top10_stat = pct_val(stat_obj.get("top_10_holder_rate") or dev_obj.get("top_10_holder_rate"))
    dev_hold_pct = max(
        pct_val(stat_obj.get("dev_team_hold_rate")),
        pct_val(stat_obj.get("creator_hold_rate")),
    )
    rug_ratio_pct = pct_val(dev_obj.get("rug_ratio") or stat_obj.get("creator_rug_ratio") or info.get("rug_ratio"))
    cre_cnt = fint(stat_obj.get("creator_created_count"))
    cre_open = fint(dev_obj.get("creator_open_count"))
    del_post = fint(dev_obj.get("twitter_del_post_token_count"))
    renames = len(dev_obj.get("twitter_name_change_history") or [])
    img_dup = fint(info.get("image_dup_count"))
    visiting = fint(info.get("visiting_count"))
    hot_level = fint(price_obj.get("hot_level"))
    smart_wallets = fint(tags_obj.get("smart_wallets"))
    kol_wallets = fint(tags_obj.get("renowned_wallets"))
    quote_sym = pool_obj.get("quote_symbol") or "SOL"
    exchange = pool_obj.get("exchange") or ""
    pool_address = info.get("biggest_pool_address") or pool_obj.get("pool_address") or ""
    dexscr_upd = bool(dev_obj.get("dexscr_update_link"))
    cto_flag = bool(dev_obj.get("cto_flag"))
    fee_locked = bool(fee_obj.get("is_locked"))
    twitter_url = link_obj.get("twitter_username") or ""
    website_url = link_obj.get("website") or ""

    created_ts = fint(
        info.get("creation_timestamp")
        or pool_obj.get("creation_timestamp")
        or info.get("open_timestamp")
        or pair_created_ts
    )
    if created_ts > 1e12:
        created_ts //= 1000
    age_hours = round(max(0.0, (time.time() - created_ts) / 3600.0), 2) if created_ts > 1_600_000_000 else None

    # Security layer — STRICT FAIL-CLOSED (reject non-security error dicts too!)
    sec_missing = not (
        isinstance(sec, dict)
        and any(k in sec for k in ("renounced_mint", "renounced_freeze_account", "burn_ratio", "lock_summary", "is_show_alert"))
    )
    sec_obj = sec if isinstance(sec, dict) else {}
    renounced_mint = bool(sec_obj.get("renounced_mint", False))
    renounced_freeze = bool(sec_obj.get("renounced_freeze_account", False))
    is_show_alert = bool(sec_obj.get("is_show_alert", False))
    buy_tax = ffloat(sec_obj.get("buy_tax"))
    sell_tax = ffloat(sec_obj.get("sell_tax"))
    burn_ratio = ffloat(sec_obj.get("burn_ratio"))
    lock_summary = sec_obj.get("lock_summary") or {}
    lock_pct = ffloat(lock_summary.get("lock_percent"))
    lp_safe_pct = min(1.0, burn_ratio + lock_pct) * 100.0
    sec_flags = sec_obj.get("flags") or []

    # Top 15 holders forensics + CEX detection
    h_audit = analyze_top15_holders(holders_data)
    holders_missing = (not holders_data) or (h_audit["non_lp_count"] == 0)
    top10_effective = h_audit["top10_non_lp_pct"] if h_audit["non_lp_count"] > 0 else top10_stat

    # Chart analysis: 15m (12h-24h S/R + Trend) + 5m (short-term entry trigger)
    kline_audit = analyze_kline_5m(kline_data, price) if kline_data else None
    kline_15m = analyze_kline_15m(kline_15m_data, price) if kline_15m_data else None

    mc_min = ffloat(settings.get("mc_min", 250000))
    mc_max = ffloat(settings.get("mc_max", 15000000))
    min_liq = ffloat(settings.get("min_liquidity", 30000))
    early_disc_on = bool(settings.get("early_discovery_enabled", False))
    early_mc_min = ffloat(settings.get("early_mc_min", 80000))
    early_min_liq = ffloat(settings.get("early_min_liquidity", 15000))
    in_mc_band_pre = (mc_min <= mc <= mc_max)
    in_early_band = bool(early_disc_on and mc > 0 and early_mc_min <= mc < mc_min)
    eff_min_liq = early_min_liq if in_early_band else min_liq
    min_vol_1h = ffloat(settings.get("min_vol_1h", 25000))
    min_vol_5m = ffloat(settings.get("min_vol_5m", 2000))
    min_watch_vol_1h = ffloat(settings.get("min_watchlist_vol_1h", 3000))

    # V4.1+V2.1 Adaptive Age/Phase Volume Gate
    vol_ok, adaptive_vol_pass, adaptive_vol_note = passes_volume_gate(
        vol_1h, vol_5m, vol_6h, liq, buy_vol_1h, sell_vol_1h, settings,
        age_hours=age_hours, mc=mc,
        discovery_phase=("early" if in_early_band else "confirmed"),
        buys_5m=buys_5m, sells_5m=sells_5m,
    )
    if in_early_band:
        eff_min_vol_5m = max(400.0, min_vol_5m * 0.40) if min_vol_5m > 0 else 0.0
    else:
        eff_min_vol_5m = (
            (min(min_vol_5m, max(750.0, min_vol_5m * 0.50)) if min_vol_5m > 0 else 0.0)
            if adaptive_vol_pass
            else min_vol_5m
        )

    timing_status, timing_note = classify_entry_timing(
        price, price_5m, ath_price, buy_vol_5m, sell_vol_5m,
        buys_5m=buys_5m, sells_5m=sells_5m,
        vol_5m=vol_5m, min_vol_5m=eff_min_vol_5m,
        kline_audit=kline_audit,
    )

    # ---- Evaluate Kill-Switch (Red Flags) & Cautions (Yellow Flags) ----
    red_flags: list[str] = []
    yellow_flags: list[str] = []
    priority_yellows: list[str] = []
    positives: list[str] = []

    if sec_missing:
        if deferred_security:
            yellow_flags.append("Watchlist hemat kuota (1 call GMGN) — audit penuh otomatis jika volume/bensin naik")
        else:
            priority_yellows.append("Data keamanan kontrak gagal dimuat (fail-closed — tidak boleh lolos otomatis)")
    else:
        if not renounced_mint:
            red_flags.append("Mint authority BELUM renounced")
        if not renounced_freeze:
            red_flags.append("Freeze authority BELUM renounced (rawan blacklist)")
        if is_show_alert:
            red_flags.append("GMGN Security Alert AKTIF (is_show_alert=true)")
        if sec_flags:
            red_flags.append(f"Flag keamanan GMGN: {', '.join(str(x) for x in sec_flags)}")
        if buy_tax > 0.02 or sell_tax > 0.02:
            red_flags.append(f"Tax tinggi (Buy {buy_tax*100:.1f}% / Sell {sell_tax*100:.1f}%)")
        if lp_safe_pct < 90.0:
            red_flags.append(f"LP tidak terkunci/burned ({lp_safe_pct:.0f}% — rawan rug pull!)")

    if holders_missing and not deferred_security:
        priority_yellows.append("Data Top 15 holder gagal dimuat (fail-closed — wajib cek ulang)")
    if liq < eff_min_liq:
        red_flags.append(f"LP terlalu tipis (${liq:,.0f} < ${eff_min_liq:,.0f})")
    max_mc_lp = max_mc_lp_for(mc, liq)
    if mc_lp_ratio > max_mc_lp:
        red_flags.append(f"Rasio MC/LP bahaya ({mc_lp_ratio:.1f}x > {max_mc_lp:.0f}x — illiquid)")
    if quote_sym.upper() != "SOL":
        yellow_flags.append(f"Pair {quote_sym} (bukan SOL — wajib swap via aggregator)")

    # Core kill-switch checks delegated to SSOT evaluate_kill_switches
    ks_reds, ks_yellows, ks_meta = evaluate_kill_switches(
        stage="full",
        mc=mc,
        liq=liq,
        vol_1h=vol_1h if min_watch_vol_1h > 0 else None,
        bundler_pct=bundler_pct,
        bot_pct=bot_pct,
        top10_pct=top10_effective,
        dev_hold_pct=dev_hold_pct,
        rug_ratio_pct=rug_ratio_pct,
        cre_cnt=cre_cnt,
        del_post=del_post,
        renames=renames,
        holders=holders,
        settings=settings,
        holders_missing=holders_missing,
        lp_safe_pct=lp_safe_pct,
        cto_flag=cto_flag,
        dexscr_upd=dexscr_upd,
        bundler_top15_cnt=h_audit["bundler_top15_cnt"],
        age_hours=age_hours,
    )
    red_flags.extend(ks_reds)
    yellow_flags.extend(ks_yellows)
    if img_dup >= 3:
        yellow_flags.append(f"Ada {img_dup} token lain berlogo serupa (wajar pada Mid-Cap viral yang dikloning)")
    if not twitter_url and not website_url:
        yellow_flags.append("Belum ada X maupun Website resmi")

    # Advanced Top 15 Forensics (Mid-Cap tuned)
    if h_audit["max_lp_pct"] >= 55.0:
        red_flags.append(f"Vault/LP pegang {h_audit['max_lp_pct']:.1f}% supply (pola DBC rug!)")
    if h_audit["max_non_lp_pct"] >= 8.0:
        red_flags.append(f"Ada 1 dompet pribadi pegang {h_audit['max_non_lp_pct']:.1f}% (>= 8%)")
    elif h_audit["max_non_lp_pct"] >= 5.0:
        yellow_flags.append(f"Whale terbesar pegang {h_audit['max_non_lp_pct']:.1f}%")

    ti_cnt = h_audit["transfer_in_cnt"]
    ti_pct = h_audit["transfer_in_pct"]
    cex_ti_exempt = bool(
        bool(settings.get("cex_transfer_in_exemption", False))
        and len(h_audit["cex_holders"]) >= 1
        and holders >= 1200
        and bundler_pct < 15.0
        and h_audit["bundler_top15_cnt"] < 4
    )
    if ti_pct >= 12.0 or (ti_cnt >= 6 and ti_pct >= 8.0):
        if cex_ti_exempt:
            yellow_flags.append(f"Waspada transfer_in {ti_cnt}/14 ({ti_pct:.1f}%) pada token ber-CEX (cek histori)")
        else:
            red_flags.append(f"Dompet transfer_in mencurigakan: {ti_cnt}/14 ({ti_pct:.1f}%)")
    elif ti_cnt >= 3 or ti_pct >= 6.0:
        yellow_flags.append(f"Ada {ti_cnt} dompet transfer_in ({ti_pct:.1f}%)")
    if h_audit["bundler_top15_cnt"] >= 5:
        red_flags.append(f"{h_audit['bundler_top15_cnt']} bundler menguasai Top 15 holder")

    exit_liq_risk = (
        h_audit["upnl_known_cnt"] >= 8
        and h_audit["underwater_cnt"] == 0
        and h_audit["profit_heavy_cnt"] >= 6
    )
    if exit_liq_risk:
        yellow_flags.append(
            f"Risiko Exit Liquidity: 0/{h_audit['upnl_known_cnt']} Top Holder minus ({h_audit['profit_heavy_cnt']} sudah profit >= +80%)"
        )

    kol_dumped_warn = (kol_wallets >= 3 and h_audit["kol_holding_cnt"] == 0 and not holders_missing)
    if kol_dumped_warn:
        yellow_flags.append(
            f"KOL pernah beli ({kol_wallets}), tapi 0 KOL masih hold di Top 15 (waspada sudah distribusi)"
        )

    # Layer 5 Narrative & Website Liveness
    narr = narrative or {}
    if narr.get("web_status") == "LIVE_PRODUCT":
        positives.append(f"Lapis 5: Website produk aktif ({narr.get('web_title') or narr.get('category')})")
    elif narr.get("web_status") == "LIVE_SITE":
        positives.append(f"Lapis 5: Website resmi aktif ({narr.get('category', 'Proyek')})")
    elif narr.get("web_status") == "PROTECTED":
        positives.append(f"Lapis 5: Website aktif terlindung WAF/Cloudflare ({narr.get('category', 'Proyek')})")
    elif narr.get("web_status") in ("DEAD", "PARKED"):
        yellow_flags.append(f"Lapis 5: Website tidak aktif / parkir ({narr.get('web_status')})")
    if narr.get("ct_confluence"):
        positives.append("Lapis 5: CT ALPHA CONFLUENCE — cocok dengan daftar X Alpha kamu!")

    in_mc_band = in_mc_band_pre
    if in_early_band:
        priority_yellows.append(
            f"Early Discovery (<${mc_min:,.0f} MC: ${mc:,.0f}, LP ${liq:,.0f}) — pantau pertumbuhan sebelum konfirmasi Mid-Cap"
        )
    elif not in_mc_band:
        priority_yellows.append(f"MC ${mc:,.0f} di luar zona Mid-Cap (${mc_min:,.0f}-${mc_max:,.0f})")

    # 1h Sell-Flow Pressure Guard (V4.0): hold if sellers dominate 1h volume by > 1.45x
    sell_flow_heavy = False
    if vol_1h >= max(min_watch_vol_1h, 3000.0):
        if sell_vol_1h > 0 and (buy_vol_1h <= 0 or sell_vol_1h > buy_vol_1h * 1.45):
            sell_flow_heavy = True
            ratio_txt = f"{sell_vol_1h / buy_vol_1h:.2f}x" if buy_vol_1h > 0 else "100% jual"
            priority_yellows.append(
                f"Arus jual 1j dominan (Sell ${sell_vol_1h:,.0f} vs Buy ${buy_vol_1h:,.0f}, {ratio_txt}) — tunggu pembeli masuk"
            )
        elif sell_vol_1h <= 0 and buy_vol_1h <= 0 and sells_1h >= 12 and sells_1h > buys_1h * 1.6:
            sell_flow_heavy = True
            priority_yellows.append(
                f"Transaksi jual 1j dominan (Sell {sells_1h} vs Buy {buys_1h}) — tunggu arus beli balik"
            )

    low_momentum = not vol_ok
    if low_momentum:
        adapt_v1 = ffloat(settings.get("adaptive_min_vol_1h", 15000.0))
        min_v5_adapt = min(min_vol_5m, max(750.0, min_vol_5m * 0.50)) if min_vol_5m > 0 else 0.0
        established_mc = (liq >= 150_000.0) or (vol_6h >= 120_000.0)
        if adapt_v1 > 0 and established_mc and vol_1h >= adapt_v1 and vol_5m < min_v5_adapt:
            priority_yellows.append(
                f"Volume 5m masih sepi (${vol_5m:,.0f} < ${min_v5_adapt:,.0f}) — Vol 1j Adaptive (${vol_1h:,.0f}) siap, tunggu arus 5m masuk"
            )
        else:
            if vol_1h < min_vol_1h:
                priority_yellows.append(f"Volume 1h masih sepi (${vol_1h:,.0f} < ${min_vol_1h:,.0f})")
            if vol_5m < min_vol_5m:
                priority_yellows.append(f"Volume 5m melambat (${vol_5m:,.0f} < ${min_vol_5m:,.0f})")
    elif adaptive_vol_pass and adaptive_vol_note:
        positives.append(adaptive_vol_note)

    # V4.1 #3 — Smart Money Active-Hold & Buy-Velocity Filter (mutually exclusive & flow-gated)
    buy_velocity_1h = (buy_vol_1h / sell_vol_1h) if sell_vol_1h > 0 else (2.0 if buy_vol_1h > 0 else 1.0)
    sm_distributing = (not holders_missing) and (
        (h_audit["sm_dumping_cnt"] >= 2 and h_audit["sm_dumping_cnt"] > h_audit["sm_adding_cnt"])
        or (h_audit["distributors_cnt"] >= 5 and h_audit["distributors_cnt"] > h_audit["accumulators_cnt"] * 1.8 and buy_vol_1h < sell_vol_1h)
    )
    sm_accumulating = (not holders_missing) and (not sm_distributing) and (
        (h_audit["sm_holding_cnt"] >= 2 and h_audit["sm_adding_cnt"] >= 1 and h_audit["sm_adding_cnt"] >= h_audit["sm_dumping_cnt"])
        or (h_audit["accumulators_cnt"] >= 5 and h_audit["distributors_cnt"] <= 1 and buy_velocity_1h >= 1.15)
    )
    # Gate severe_distribution with current flow/price weakness so old profit-taking never blocks live breakouts
    severe_distribution = sm_distributing and (buy_velocity_1h < 1.05 or chg_1h < 0.0) and (
        h_audit["sm_dumping_cnt"] >= 3 or (sell_vol_1h > 0 and buy_vol_1h < sell_vol_1h * 0.90)
    )
    if severe_distribution:
        priority_yellows.append(
            f"Distribusi Smart Money/Whale aktif ({h_audit['sm_dumping_cnt']} SM jual vs {h_audit['sm_adding_cnt']} akumulasi, Buy/Sell {buy_velocity_1h:.2f}x) — tahan di Watchlist"
        )
    elif sm_distributing:
        yellow_flags.append(
            f"Waspada distribusi Top Holder/SM ({h_audit['sm_dumping_cnt']} SM / {h_audit['distributors_cnt']} Top Holder jual > beli)"
        )
    elif sm_accumulating:
        if h_audit["sm_holding_cnt"] > 0:
            positives.append(
                f"Akumulasi Smart Money/Whale aktif: {h_audit['sm_holding_cnt']} SM/KOL hold {h_audit['sm_holding_pct']:.1f}% ({h_audit['sm_adding_cnt']} net beli, {h_audit['accumulators_cnt']} Top15 akumulasi)"
            )
        else:
            positives.append(
                f"Akumulasi Top 15 Holder aktif: {h_audit['accumulators_cnt']} dompet akumulasi (Buy/Sell 1j {buy_velocity_1h:.2f}x)"
            )
    if buy_velocity_1h >= 1.35 and vol_1h >= max(min_watch_vol_1h, min_vol_1h * 0.6):
        positives.append(f"Kecepatan beli 1j kuat (Buy/Sell {buy_velocity_1h:.2f}x)")

    # Pillar 2 — Mid-Cap Maturity, Fuel, 15m/6h Downtrend Guard & V4.1 Support-Distance / Resistance Guards
    ct_match = bool(narr.get("ct_confluence"))
    has_cex = len(h_audit["cex_holders"]) > 0
    cex_with_activity = has_cex and (smart_wallets >= 5 or visiting >= 15)
    has_sufficient_fuel = (smart_wallets >= 15) or (kol_wallets >= 2) or (visiting >= 40) or ct_match or cex_with_activity
    holders_ok = (holders >= 800) if holders > 0 else False
    trend_12h = str((kline_15m or {}).get("trend_12h") or "UNKNOWN")
    midcap_downtrend = (chg_6h <= -20.0 and chg_1h <= -4.0) or (trend_12h == "DOWNTREND")

    # V4.1 #1 — Support-Distance Guard & Resistance-Ceiling Guard (prevents buying local tops like TWO!)
    overextended_guard = False
    unreachable_pullback = False
    near_resistance_guard = False
    max_dist_sup = ffloat(settings.get("max_dist_support_pct", 32.0))
    min_room_res = ffloat(settings.get("min_room_resistance_pct", 8.0))
    if kline_15m and fint(kline_15m.get("candles")) >= 8 and ffloat(kline_15m.get("support_12h")) > 0:
        # On steady UPTREND with higher lows, measure extension from active 6h swing support ONLY while price holds above it
        sup_6h_v = ffloat(kline_15m.get("recent_support_6h"))
        sup_v = ffloat(kline_15m.get("support_12h"))
        use_sup_6h = trend_12h == "UPTREND" and sup_6h_v > sup_v and sup_6h_v < price
        dist_sup_eff = ffloat(kline_15m.get("dist_recent_support_pct")) if use_sup_6h else ffloat(kline_15m.get("dist_support_pct"))
        eff_sup_da = sup_6h_v if use_sup_6h else sup_v
        res_v = ffloat(kline_15m.get("resistance_12h"))
        raw_dist_res = ((res_v - price) / price * 100.0) if (price > 0 and res_v > 0) else 999.0
        if max_dist_sup > 0 and dist_sup_eff > max_dist_sup:
            overextended_guard = True
            max_trig_p = eff_sup_da * (1.0 + (max_dist_sup * 1.05) / 100.0) if eff_sup_da > 0 else 0.0
            min_viable_p = max(
                price * 0.55 if price > 0 else 0.0,
                (mc_min * 0.90 / supply) if (mc_min > 0 and supply > 0) else 0.0,
            )
            if eff_sup_da > 0 and min_viable_p > 0 and max_trig_p <= min_viable_p:
                unreachable_pullback = True
                ov_msg = f"Terlalu jauh di atas Support (+{dist_sup_eff:.0f}% — zona pullback di bawah batas aman Mid-Cap, tahan di Watchlist)"
                priority_yellows.append(ov_msg)
            else:
                ov_msg = f"Harga terlalu jauh di atas Support (+{dist_sup_eff:.1f}% > +{max_dist_sup:.0f}%) — tahan di Siap Bidik tunggu pullback"
                yellow_flags.append(ov_msg)
            if timing_status == "SIAP_ENTRY":
                timing_status = "TUNGGU_PULLBACK"
                timing_note = ov_msg
        if (
            min_room_res > 0
            and -0.2 <= raw_dist_res < min_room_res
            and res_v > sup_v * 1.12
            and (trend_12h != "UPTREND" or chg_5m >= 8.0)
        ):
            near_resistance_guard = True
            nr_msg = f"Mepet atap Resistance 12j (sisa ruang naik {raw_dist_res:+.1f}% < +{min_room_res:.0f}%) — rawan reject di atap"
            yellow_flags.append(nr_msg)
            if timing_status == "SIAP_ENTRY":
                timing_status = "TUNGGU_PULLBACK"
                timing_note = nr_msg

    if not holders_ok:
        priority_yellows.append(f"Holder Mid-Cap belum mapan ({holders:,} < 800 holders)")
    if not has_sufficient_fuel:
        priority_yellows.append(
            f"Kontrak aman, tapi bensin Mid-Cap tipis (SM {smart_wallets}, KOL {kol_wallets}, vis {visiting}) — butuh SM>=15 / KOL>=2 / vis>=40"
        )
    if midcap_downtrend:
        if trend_12h == "DOWNTREND" and kline_15m:
            priority_yellows.append(
                f"Struktur chart 15m (12j) masih DOWNTREND ({kline_15m.get('change_12h_pct', 0):+.1f}%) — jangan tangkap pisau jatuh"
            )
        else:
            priority_yellows.append(
                f"Tren 6h/1h Mid-Cap masih downtrend (6h {chg_6h:+.1f}%, 1h {chg_1h:+.1f}%) — jangan tangkap pisau jatuh"
            )
    if holders >= 3000:
        positives.append(f"Komunitas Mid-Cap sangat mapan ({holders:,} holders)")
    if trend_12h == "UPTREND" and kline_15m:
        s12_p = ffloat(kline_15m.get("support_12h"))
        s6_p = ffloat(kline_15m.get("recent_support_6h"))
        if s6_p > s12_p and s6_p < price:
            positives.append(f"Struktur chart 15m UPTREND 12j ({kline_15m.get('change_12h_pct', 0):+.1f}%, Support 6j ${s6_p:.6f})")
        else:
            positives.append(f"Struktur chart 15m UPTREND 12j ({kline_15m.get('change_12h_pct', 0):+.1f}%, Support 12j ${s12_p:.6f})")
    if has_cex:
        cex_lbl = ", ".join(f"{c['exchange']} ({c['pct']:.1f}%)" for c in h_audit["cex_holders"][:3])
        positives.append(f"Dompet CEX terdeteksi di Top 15: {cex_lbl}")

    if timing_status == "PISAU_JATUH":
        yellow_flags.append(timing_note)
    elif timing_status == "VOL_SEPI" and not low_momentum:
        priority_yellows.append(timing_note)

    yellow_flags = priority_yellows + yellow_flags

    # Standard Positives
    if lp_safe_pct >= 95.0 and renounced_mint and renounced_freeze and buy_tax == 0.0 and sell_tax == 0.0 and not is_show_alert:
        positives.append(f"Kontrak bersih (renounced, tax 0%, LP burned {lp_safe_pct:.0f}%)")
    if bundler_pct < 15.0:
        positives.append(f"Bundler sangat bersih ({bundler_pct:.1f}%)")
    if mc_lp_ratio <= 10.0 and liq >= min_liq:
        positives.append(f"Rasio MC/LP sehat ({mc_lp_ratio:.1f}x, LP ${liq:,.0f} {quote_sym})")
    if visiting >= 40:
        positives.append(f"Katalis kerumunan tinggi: visiting {visiting} di MC ${mc:,.0f}")
    if smart_wallets >= 15 or kol_wallets >= 3:
        positives.append(f"Smart Money aktif: {smart_wallets} SM & {kol_wallets} KOL")
    if h_audit["kol_holders"]:
        names = ", ".join("@" + k["twitter"] for k in h_audit["kol_holders"][:3])
        positives.append(f"KOL Conviction — masih hold di Top 15: {names}")
    if dexscr_upd:
        positives.append("DexScreener sudah di-update")
    if cto_flag:
        positives.append("Status CTO aktif")
    if fee_locked:
        positives.append("Creator fee terkunci (is_locked)")
    if ath_mc > mc * 1.35 and vol_5m >= min_vol_5m:
        dd = (mc - ath_mc) / ath_mc * 100.0
        positives.append(f"Pullback sehat {dd:.0f}% dari ATH ${ath_mc:,.0f}")

    # V4.0 Two-Pillar Scoring: Safety Score (0..100) + Fuel/Catalyst Score (0..100)
    safety_score = 45
    if lp_safe_pct >= 95.0 and renounced_mint and renounced_freeze and not is_show_alert:
        safety_score += 20
    elif lp_safe_pct >= 90.0 and renounced_mint and renounced_freeze:
        safety_score += 12
    if has_bundler_metric:
        if bundler_pct < 12.0:
            safety_score += 14
        elif bundler_pct < 20.0:
            safety_score += 7
    if top10_effective <= 20.0:
        safety_score += 10
    if (not holders_missing) and h_audit["transfer_in_cnt"] <= 2 and h_audit["transfer_in_pct"] < 5.0:
        safety_score += 8
    if mc_lp_ratio <= 10.0 and liq >= min_liq:
        safety_score += 6
    if has_dev_metric and dev_hold_pct <= 0.5:
        safety_score += 4
    safety_score -= len(red_flags) * 35
    if exit_liq_risk:
        safety_score -= 10
    if sec_missing or holders_missing:
        safety_score -= 10 if deferred_security else 25
    safety_score = max(0, min(100, int(safety_score)))

    fuel_score = 15
    if smart_wallets >= 35:
        fuel_score += 22
    elif smart_wallets >= 15:
        fuel_score += 14
    elif smart_wallets >= 5:
        fuel_score += 7
    if h_audit["kol_holding_cnt"] >= 2:
        fuel_score += 18
    elif h_audit["kol_holding_cnt"] >= 1:
        fuel_score += 12
    elif kol_wallets >= 1:
        fuel_score += 5
    if has_cex:
        fuel_score += 6
    if visiting >= 60:
        fuel_score += 16
    elif visiting >= 25:
        fuel_score += 10
    elif visiting >= 15:
        fuel_score += 4
    if vol_1h >= 120000:
        fuel_score += 14
    elif vol_1h >= min_vol_1h or adaptive_vol_pass:
        fuel_score += 8
    if vol_5m >= 8000:
        fuel_score += 10
    elif vol_5m >= eff_min_vol_5m:
        fuel_score += 5
    scoring_v2 = bool(settings.get("scoring_v2_clean", False))
    if scoring_v2:
        # Exp B (F-06): Single mutually-exclusive buy-pressure tier (eliminates 3x double counting) + stale-age decay
        strong_flow = sm_accumulating and (buy_velocity_1h >= 1.35) and (vol_1h >= min_vol_1h or adaptive_vol_pass)
        pos_flow = (sm_accumulating or (buy_vol_1h > sell_vol_1h and buy_velocity_1h >= 1.15)) and (vol_1h >= max(min_watch_vol_1h, min_vol_1h * 0.6))
        if strong_flow:
            fuel_score += 12
        elif pos_flow:
            fuel_score += 7
    else:
        if buy_vol_1h > sell_vol_1h and (vol_1h >= min_vol_1h or adaptive_vol_pass):
            fuel_score += 6
        if sm_accumulating:
            fuel_score += 6
        if buy_velocity_1h >= 1.35 and vol_1h >= max(min_watch_vol_1h, min_vol_1h * 0.6):
            fuel_score += 4
    if dexscr_upd or cto_flag or fee_locked:
        fuel_score += 5
    if holders >= 2000:
        fuel_score += 7
    if trend_12h == "UPTREND":
        fuel_score += 6
    if scoring_v2 and age_hours is not None:
        if age_hours < 6.0 and buy_velocity_1h >= 1.25 and vol_5m >= 1000.0:
            fuel_score += 6
        elif age_hours >= 24.0 and vol_1h < 80_000.0:
            fuel_score -= 10
        elif age_hours >= 12.0 and vol_1h < 50_000.0:
            fuel_score -= 6
    fuel_score += fint(narr.get("score_delta", 0))
    if kol_dumped_warn:
        fuel_score -= 8
    if sm_distributing:
        fuel_score -= 8
    if sell_flow_heavy:
        fuel_score -= 10
    if midcap_downtrend:
        fuel_score -= 14
    fuel_score = max(0, min(100, int(fuel_score)))

    score = int(round(safety_score * 0.52 + fuel_score * 0.48))
    if red_flags:
        score = max(0, min(35, score - len(red_flags) * 20))
    elif not has_sufficient_fuel:
        score = min(score, 74)
    score = max(0, min(100, score))

    fail_closed = sec_missing or holders_missing
    if red_flags:
        verdict = "REJECTED"
    elif in_early_band:
        verdict = "EARLY_DISCOVERY"
    elif (
        (not fail_closed)
        and (not low_momentum)
        and (not sell_flow_heavy)
        and (not severe_distribution)
        and has_sufficient_fuel
        and holders_ok
        and (not midcap_downtrend)
        and (not unreachable_pullback)
        and safety_score >= 65
        and score >= 68
        and in_mc_band
        and timing_status != "VOL_SEPI"
    ):
        verdict = "SCOUT_PASS"
    else:
        verdict = "WATCHLIST"

    sniper_wait = bool(settings.get("sniper_wait_trigger", True))
    if verdict == "SCOUT_PASS":
        if sniper_wait and (timing_status in ("PISAU_JATUH", "TUNGGU_PULLBACK") or overextended_guard or near_resistance_guard):
            entry_stage = "ARMED"
        else:
            entry_stage = "ENTRY_TRIGGERED"
    else:
        entry_stage = "NONE"

    discovery_tier = (
        "scout_pass" if verdict == "SCOUT_PASS"
        else ("early_discovery" if verdict == "EARLY_DISCOVERY" else "confirmed_watchlist")
    )
    scoring_ver = "v2" if scoring_v2 else "v1"

    # Compute explicit Watchlist / Early Discovery hold_tag & guarantee non-empty reason
    hold_tag = ""
    if verdict == "EARLY_DISCOVERY":
        if midcap_downtrend:
            hold_tag = "DOWNTREND"
        elif sell_flow_heavy:
            hold_tag = "ARUS JUAL"
        elif timing_status == "PISAU_JATUH":
            hold_tag = "PISAU JATUH"
        elif deferred_security:
            hold_tag = "EARLY LITE"
        else:
            hold_tag = "EARLY DISCOVERY"
    elif verdict == "WATCHLIST":
        if midcap_downtrend:
            hold_tag = "DOWNTREND"
        elif severe_distribution:
            hold_tag = "DISTRIBUSI"
        elif sell_flow_heavy:
            hold_tag = "ARUS JUAL"
        elif timing_status == "PISAU_JATUH":
            hold_tag = "PISAU JATUH"
        elif unreachable_pullback:
            hold_tag = "OVEREXTENDED"
        elif deferred_security:
            hold_tag = "AUDIT LITE"
        elif fail_closed:
            hold_tag = "DATA KURANG"
        elif low_momentum or timing_status == "VOL_SEPI":
            hold_tag = "VOL SEPI"
        elif not holders_ok:
            hold_tag = "HOLDER < 800"
        elif not has_sufficient_fuel:
            hold_tag = "BENSIN TIPIS"
        elif not in_mc_band:
            hold_tag = "DI LUAR MC"
        elif safety_score < 65 or score < 68:
            hold_tag = "SKOR KURANG"
            sc_msg = f"Skor belum memenuhi ambang Entry Siap (Skor {score}/68, Aman {safety_score}/65)"
            yellow_flags = [sc_msg] + [x for x in yellow_flags if x != sc_msg]
        else:
            hold_tag = "PANTAU"

    plan = build_trade_plan(price, mc, settings, kline_15m=kline_15m)

    return {
        "address": addr,
        "symbol": symbol,
        "name": name,
        "logo": logo,
        "supply": supply,
        "verdict": verdict,
        "entry_stage": entry_stage,
        "mode": MODE_MIDCAP,
        "score": score,
        "safety_score": safety_score,
        "fuel_score": fuel_score,
        "price": price,
        "mc": round(mc, 2),
        "ath_mc": round(ath_mc, 2),
        "liquidity": round(liq, 2),
        "mc_lp_ratio": round(mc_lp_ratio, 2),
        "holders": holders,
        "bundler_pct": round(bundler_pct, 2),
        "top10_pct": round(top10_effective, 2),
        "bot_pct": round(bot_pct, 2),
        "dev_hold_pct": round(dev_hold_pct, 2),
        "vol_1m": round(vol_1m, 2),
        "vol_5m": round(vol_5m, 2),
        "vol_1h": round(vol_1h, 2),
        "visiting_count": visiting,
        "smart_wallets": smart_wallets,
        "kol_wallets": kol_wallets,
        "transfer_in_cnt": h_audit["transfer_in_cnt"],
        "transfer_in_pct": h_audit["transfer_in_pct"],
        "source_tag": source_tag,
        "timing_status": timing_status,
        "hold_tag": hold_tag,
        "discovery_tier": discovery_tier,
        "scoring_version": scoring_ver,
        "reasons": red_flags if red_flags else (yellow_flags if verdict in ("WATCHLIST", "EARLY_DISCOVERY") else positives[:4]),
        "detail": {
            "gmgn_url": f"https://gmgn.ai/sol/token/{addr}",
            "pool_address": pool_address,
            "twitter": twitter_url,
            "website": website_url,
            "quote_symbol": quote_sym,
            "exchange": exchange,
            "hot_level": hot_level,
            "age_hours": age_hours,
            "rug_ratio_pct": round(rug_ratio_pct, 1),
            "exit_liq_risk": exit_liq_risk,
            "sell_flow_heavy": sell_flow_heavy,
            "sm_accumulating": sm_accumulating,
            "sm_distributing": sm_distributing,
            "severe_distribution": severe_distribution,
            "buy_velocity_1h": round(buy_velocity_1h, 2),
            "adaptive_vol_pass": adaptive_vol_pass,
            "overextended_guard": overextended_guard,
            "near_resistance_guard": near_resistance_guard,
            "cto_early_exempt": bool(ks_meta.get("early_cto_used")),
            "cex_ti_exempt": bool(cex_ti_exempt),
            "scoring_v2": bool(scoring_v2),
            "scoring_version": scoring_ver,
            "discovery_tier": discovery_tier,
            "sl_source": plan.get("sl_source", "FIXED"),
            "vol_6h": round(vol_6h, 2),
            "vol_24h": round(vol_24h, 2),
            "kol_holding_cnt": h_audit["kol_holding_cnt"],
            "kol_dumped_warn": kol_dumped_warn,
            "cex_names": h_audit["cex_names"],
            "safety_score": safety_score,
            "fuel_score": fuel_score,
            "has_sufficient_fuel": has_sufficient_fuel,
            "midcap_downtrend": midcap_downtrend,
            "trend_12h": trend_12h,
            "hold_tag": hold_tag,
            "deferred_security": bool(deferred_security),
            "fail_closed": bool(fail_closed),
            "narrative": narr,
            "lp_safe_pct": round(lp_safe_pct, 1),
            "renounced_mint": renounced_mint,
            "renounced_freeze": renounced_freeze,
            "dexscr_upd": dexscr_upd,
            "cto_flag": cto_flag,
            "fee_locked": fee_locked,
            "creator_created_count": cre_cnt,
            "creator_open_count": cre_open,
            "twitter_del_post": del_post,
            "twitter_renames": renames,
            "chg_5m": round(chg_5m, 1),
            "chg_1h": round(chg_1h, 1),
            "chg_6h": round(chg_6h, 1),
            "timing_status": timing_status,
            "timing_note": timing_note,
            "sniper_note": (
                "Menunggu pantulan candle 5m hijau & dominasi beli (pantau otomatis tiap 22 dtk)"
                if entry_stage == "ARMED"
                else ("Terkonfirmasi siap entry Mid-Cap" if entry_stage == "ENTRY_TRIGGERED" else "")
            ),
            "buy_vol_5m": round(buy_vol_5m, 1),
            "sell_vol_5m": round(sell_vol_5m, 1),
            "buy_vol_1h": round(buy_vol_1h, 1),
            "sell_vol_1h": round(sell_vol_1h, 1),
            "buys_5m": buys_5m,
            "sells_5m": sells_5m,
            "buys_1h": buys_1h,
            "sells_1h": sells_1h,
            "red_flags": red_flags,
            "yellow_flags": yellow_flags,
            "positives": positives,
            "holders_forensics": h_audit,
            "kline_5m": kline_audit,
            "kline_15m": kline_15m,
            "plan": plan,
        },
    }
