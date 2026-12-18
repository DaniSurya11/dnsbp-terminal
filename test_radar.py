"""Comprehensive V4.0 Pure Mid-Cap Test Suite:
- Circuit Breaker & Rate Limiter
- Pure Mid-Cap Forensics (15m S/R, Sell-Flow 1h Guard, Dead Vol < $3K Filter, CEX Detection, Honest Watchlist Hold Tags)
- Anti-Duplicate Lifecycle (Entry Siap -> Paper OPEN [ENTERED] -> Close -> Riwayat [EXPIRED], never leaks back)
- Paper Trading V4.0 Double-Entry, Mid-Cap SL/TP, LP-Drain, Anti-Revenge 24h
- Stage-2 Rebound Watcher, SSRF Guard, Solana RPC Pre-Check
- End-to-End _run_auto_audit() + HTTP/SSE + Basic Auth + /api/kline 15m/5m Smoke Test
"""

import base64
import json
import os
import sqlite3
import tempfile
import threading
import time
from typing import Any, Optional
import urllib.error
import urllib.request

from alerts import format_scout_message, send_alerts
from auditor import (
    MODE_MIDCAP,
    analyze_kline_15m,
    build_trade_plan,
    classify_entry_timing,
    detect_cex_name,
    detect_velocity_spike,
    evaluate_deep_audit,
    evaluate_sniper_trigger,
    passes_volume_gate,
    quick_screen_candidate,
)
from db import DEFAULT_SETTINGS, MASK_SENTINEL, RadarDB, compute_effective_slippage
from gmgn_client import GmgnClient, RateLimiter, parse_rate_limit_wait
from live_prices import LivePriceFeed
from narrative import _is_public_host, evaluate_narrative, parse_ct_watchlist
from net_utils import APP_VERSION, is_valid_sol_address, resolve_public_ips
from radar_engine import RadarEngine
from server import RadarHandler, RadarHTTPServer
from solana_rpc import SolanaRpcPreChecker, parse_largest_accounts, parse_mint_account_info


def _make_candles_15m(trend: str = "up", base: float = 0.0010, n: int = 48) -> list[dict[str, float]]:
    now = int(time.time())
    out = []
    p = base
    for i in range(n):
        ts = now - (n - i) * 900
        if trend == "up":
            nxt = base * (1.0 + 0.008 * i + (0.015 if i % 4 == 0 else -0.005))
        elif trend == "down":
            nxt = base * (1.0 - 0.006 * i - (0.01 if i % 3 == 0 else -0.002))
        else:
            nxt = base * (1.0 + (0.02 if i % 4 < 2 else -0.02))
        o = p
        cl = max(0.00001, nxt)
        hi = max(o, cl) * 1.015
        lo = min(o, cl) * 0.985
        out.append({"ts": float(ts), "open": o, "high": hi, "low": lo, "close": cl, "volume": 12000.0})
        p = cl
    return out


def _sample_midcap_info(
    addr: str = "7jHGjfwer6d7eMjvPuHJdxpRxsQk7TDZ7BxVyHEFpump",
    sym: str = "TWO",
    price: float = 0.0012,
    mc: float = 1_200_000.0,
    liq: float = 110_000.0,
    vol_1h: float = 65_000.0,
    vol_5m: float = 6_500.0,
    buy_1h: float = 38_000.0,
    sell_1h: float = 27_000.0,
    holders: int = 3500,
    sm: int = 45,
    kol: int = 5,
    vis: int = 68,
) -> dict:
    supply = mc / price
    return {
        "address": addr,
        "symbol": sym,
        "name": f"{sym} Project",
        "circulating_supply": supply,
        "liquidity": liq,
        "holder_count": holders,
        "visiting_count": vis,
        "ath_price": price * 1.8,
        "biggest_pool_address": "P222222222222222222222222222222222222222222",
        "price": {
            "price": price,
            "price_5m": price * 0.98,
            "price_1h": price * 0.94,
            "price_6h": price * 0.88,
            "volume_1m": vol_5m / 5.0,
            "volume_5m": vol_5m,
            "volume_1h": vol_1h,
            "buy_volume_5m": vol_5m * 0.62,
            "sell_volume_5m": vol_5m * 0.38,
            "buy_volume_1h": buy_1h,
            "sell_volume_1h": sell_1h,
            "buys_5m": 18,
            "sells_5m": 10,
            "buys_1h": 140,
            "sells_1h": 95,
        },
        "stat": {
            "top_bundler_trader_percentage": 0.09,
            "top_bot_degen_percentage": 0.25,
            "top_10_holder_rate": 0.14,
            "dev_team_hold_rate": 0.001,
            "creator_created_count": 1,
        },
        "dev": {"dexscr_update_link": True, "twitter_name_change_history": []},
        "link": {"twitter_username": "twoproject", "website": "https://two.example"},
        "wallet_tags_stat": {"smart_wallets": sm, "renowned_wallets": kol},
        "pool": {"quote_symbol": "SOL", "exchange": "pumpswap"},
    }


def _sample_sec(lp_burned: float = 0.98) -> dict:
    return {
        "renounced_mint": True,
        "renounced_freeze_account": True,
        "is_show_alert": False,
        "buy_tax": 0.0,
        "sell_tax": 0.0,
        "burn_ratio": lp_burned,
        "flags": [],
    }


def _sample_holders(with_cex: bool = True) -> dict:
    rows = [
        {"address": "LP1111111111111111111111111111111111111111", "addr_type": 2, "amount_percentage": 0.12, "usd_value": 120000},
    ]
    if with_cex:
        rows.append({
            "address": "MEXC11111111111111111111111111111111111111",
            "addr_type": 1,
            "exchange": "MEXC",
            "tags": ["cex"],
            "amount_percentage": 0.095,  # >8% must NOT trigger private whale red flag because it is CEX!
            "usd_value": 114000,
        })
    for i in range(1, 13):
        rows.append({
            "address": f"Holder{i:02d}11111111111111111111111111111111111",
            "addr_type": 1,
            "amount_percentage": 0.014,
            "usd_value": 16800,
            "unrealized_pnl": -0.10 if i <= 4 else 0.35,
            "transfer_in": False,
            "twitter_username": "topkol" if i == 1 else "",
            "tags": ["renowned"] if i == 1 else [],
        })
    return {"list": rows}


def test_circuit_breaker_and_limiter() -> None:
    assert parse_rate_limit_wait("(~66s remaining)") >= 70.0
    lim = RateLimiter(max_calls=3, priority_extra=1, min_gap_sec=0.0)
    assert lim.acquire(timeout=1.0)[0]
    assert lim.acquire(timeout=1.0)[0]
    assert lim.acquire(timeout=1.0)[0]
    assert not lim.acquire(timeout=0.05)[0]
    assert lim.acquire(priority=True, timeout=2.0)[0]
    lim.trigger_cooldown(15.0, "HTTP 429 RATE_LIMIT_BANNED")
    assert lim.cooldown_remaining() > 10.0
    assert not lim.acquire(priority=True, timeout=0.05)[0]
    print("[TEST 1] Circuit Breaker & Rate Limiter PASSED")


def test_auditor_v4_midcap_guards() -> None:
    cfg = dict(DEFAULT_SETTINGS)

    # 1. Authoritative CEX detection precision (H5: NEVER fooled by twitter_username or personal whale tags!)
    assert detect_cex_name({"exchange": "MEXC", "tags": ["cex"]}) == "MEXC"
    assert detect_cex_name({"name": "Gate.io Hot Wallet"}) == "Gate.io"
    assert detect_cex_name({"name": "Bitget Deposit Wallet"}) == "Bitget"
    assert detect_cex_name({"name": "nextgen trader", "twitter_username": "agate_dev"}) == ""
    assert detect_cex_name({"twitter_username": "mexc_whale", "name": "Kraken Whale", "tags": ["whale"]}) == ""
    assert detect_cex_name({"name": "Gate Keeper"}) == ""

    # 1b. L2: Split burned (55%) + locked (45%) LP = 100% safe!
    sec_split = dict(_sample_sec(lp_burned=0.55), lock_summary={"lock_percent": 0.45})
    res_split = evaluate_deep_audit(_sample_midcap_info(), sec_split, _sample_holders(), cfg)
    assert res_split["verdict"] != "REJECTED" and res_split["detail"]["lp_safe_pct"] >= 99.0

    # 2. Healthy Mid-Cap with CEX + 15m Uptrend -> SCOUT_PASS + ENTRY_TRIGGERED + hold_tag == ""
    k15_up = _make_candles_15m("up", base=0.0010, n=48)
    k15_obj = analyze_kline_15m(k15_up, k15_up[-1]["close"])
    assert k15_obj["trend_12h"] == "UPTREND", f"Expected UPTREND, got {k15_obj}"
    info_ok = _sample_midcap_info(price=k15_up[-1]["close"])
    res_ok = evaluate_deep_audit(info_ok, _sample_sec(), _sample_holders(with_cex=True), cfg, kline_15m_data=k15_up)
    assert res_ok["verdict"] == "SCOUT_PASS", f"Expected SCOUT_PASS: {res_ok['reasons']}"
    assert res_ok["entry_stage"] == "ENTRY_TRIGGERED"
    assert res_ok["hold_tag"] == ""
    assert "MEXC" in res_ok["detail"]["cex_names"]
    assert res_ok["detail"]["holders_forensics"]["max_non_lp_pct"] < 5.0  # CEX excluded from private whale!
    assert res_ok["detail"]["plan"]["support_12h"] > 0

    # 3. Dead volume ($116 like CODEC) -> REJECTED (never pollutes Watchlist!)
    info_dead = _sample_midcap_info(sym="CODEC", vol_1h=116.0, vol_5m=0.0, buy_1h=60.0, sell_1h=56.0)
    res_dead = evaluate_deep_audit(info_dead, _sample_sec(), _sample_holders(), cfg)
    assert res_dead["verdict"] == "REJECTED"
    assert res_dead["timing_status"] == "VOL_SEPI"
    passed_q, _ = quick_screen_candidate({"mc": 2_000_000, "liq": 170_000, "vol_1h": 116.0}, cfg)
    assert not passed_q

    # 4. classify_entry_timing($0 vol 5m) MUST return VOL_SEPI, NEVER SIAP_ENTRY!
    t_st, _ = classify_entry_timing(0.001, 0.001, 0.002, 0.0, 0.0, buys_5m=0, sells_5m=0, vol_5m=0.0, min_vol_5m=2000.0)
    assert t_st == "VOL_SEPI", f"Expected VOL_SEPI for $0 vol, got {t_st}"

    # 5. Sell-Flow 1h Guard (ETCHY-like: Sell $14.3K vs Buy $4.6K) -> WATCHLIST with hold_tag == "ARUS JUAL"
    info_sell = _sample_midcap_info(sym="ETCHY", vol_1h=32_000.0, vol_5m=3_000.0, buy_1h=9_000.0, sell_1h=23_000.0)
    res_sell = evaluate_deep_audit(info_sell, _sample_sec(), _sample_holders(), cfg)
    assert res_sell["verdict"] == "WATCHLIST"
    assert res_sell["hold_tag"] == "ARUS JUAL", f"Expected ARUS JUAL, got {res_sell['hold_tag']}"
    assert res_sell["detail"]["sell_flow_heavy"] is True

    # 6. 15m Downtrend Guard -> WATCHLIST with hold_tag == "DOWNTREND"
    k15_dn = _make_candles_15m("down", base=0.0020, n=48)
    info_dn = _sample_midcap_info(sym="FALL", price=k15_dn[-1]["close"])
    res_dn = evaluate_deep_audit(info_dn, _sample_sec(), _sample_holders(), cfg, kline_15m_data=k15_dn)
    assert res_dn["verdict"] == "WATCHLIST"
    assert res_dn["hold_tag"] == "DOWNTREND", f"Expected DOWNTREND, got {res_dn['hold_tag']}"

    # 7. Low 1h vol ($10K like CLAUDIA: above $3K watchlist floor, below $25K entry floor) -> WATCHLIST + hold_tag == "VOL SEPI"
    info_cl = _sample_midcap_info(sym="CLAUDIA", vol_1h=10_500.0, vol_5m=1_200.0, buy_1h=6_000.0, sell_1h=4_500.0)
    res_cl = evaluate_deep_audit(info_cl, _sample_sec(), _sample_holders(), cfg)
    assert res_cl["verdict"] == "WATCHLIST"
    assert res_cl["hold_tag"] == "VOL SEPI", f"Expected VOL SEPI, got {res_cl['hold_tag']}"

    # 8. Holder < 800 -> WATCHLIST + hold_tag == "HOLDER < 800"
    info_h = _sample_midcap_info(sym="FINE", holders=317)
    res_h = evaluate_deep_audit(info_h, _sample_sec(), _sample_holders(), cfg)
    assert res_h["verdict"] == "WATCHLIST"
    assert res_h["hold_tag"] == "HOLDER < 800", f"Expected HOLDER < 800, got {res_h['hold_tag']}"

    # 9. Thin fuel (no CEX, low SM/KOL/vis) -> WATCHLIST + hold_tag == "BENSIN TIPIS"
    info_f = _sample_midcap_info(sym="DRY", sm=2, kol=0, vis=8)
    res_f = evaluate_deep_audit(info_f, _sample_sec(), _sample_holders(with_cex=False), cfg)
    assert res_f["verdict"] == "WATCHLIST"
    assert res_f["hold_tag"] == "BENSIN TIPIS", f"Expected BENSIN TIPIS, got {res_f['hold_tag']}"

    # 10. Alert formatter single-source APP_VERSION check
    msg = format_scout_message(res_ok)
    assert f"DNSBP V{APP_VERSION} [MID-CAP SWING]" in msg and "MEXC" in msg and "Support" in msg
    print("[TEST 2] Auditor Pure Mid-Cap Forensics, 15m S/R, Sell-Flow & CEX PASSED")


def test_anti_duplicate_lifecycle_and_legacy_purge() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        dbp = os.path.join(tmp, "v4.db")
        # Create valid schema, inject legacy trenches_10x & REJECTED rows, then re-open with V4.0 RadarDB -> MUST auto-purge!
        RadarDB(dbp)
        conn = sqlite3.connect(dbp)
        conn.executescript(
            """
            INSERT INTO audits (address, symbol, verdict, mode, archived, updated_ts) VALUES ('OLDTRENCH111111111111111111111111', 'OLD', 'SCOUT_PASS', 'trenches_10x', 0, 1);
            INSERT INTO audits (address, symbol, verdict, mode, archived, updated_ts) VALUES ('OLDREJ111111111111111111111111111', 'REJ', 'REJECTED', 'midcap_swing', 0, 1);
            INSERT INTO paper_trades (address, symbol, status, entry_ts, entry_price, entry_mc, current_price, current_mc, peak_price, peak_mult, initial_usd, remaining_frac, realized_usd, sl_price, tp1_price, tp2_price, tp3_price, last_update_ts, mode)
            VALUES ('OLDTRENCH111111111111111111111111', 'OLD', 'OPEN', 1, 1, 1, 1, 1, 1, 1, 35, 1, 0, 0.8, 1.4, 2, 3, 1, 'trenches_10x');
            """
        )
        conn.commit()
        conn.close()

        db = RadarDB(dbp)
        assert db.journal_mode().lower() == "wal"
        assert db.get_audit("OLDTRENCH111111111111111111111111") is None
        assert db.get_audit("OLDREJ111111111111111111111111111") is None
        assert len(db.list_all_paper_trades()) == 0

        cfg = db.get_settings()
        info = _sample_midcap_info()
        audit = evaluate_deep_audit(info, _sample_sec(), _sample_holders(), cfg)
        assert db.upsert_audit(audit) is True
        assert len(db.list_audits("SCOUT_PASS", entry_stage="ENTRY_TRIGGERED")) == 1

        # Open Paper Trade -> MUST vanish from Entry Siap immediately (verdict = ENTERED)
        pt = db.open_paper_trade(audit, cfg, live_price=0.0012, live_mc=1_200_000, live_liq=110_000, is_auto=True)
        assert pt is not None
        assert len(db.list_audits("SCOUT_PASS", entry_stage="ENTRY_TRIGGERED")) == 0
        assert db.get_audit(audit["address"])["verdict"] == "ENTERED"
        assert len(db.list_history()) == 0  # Not prematurely in Riwayat while OPEN

        # H2 Regression: expire_audit() MUST NOT clobber an active OPEN Paper Trade into EXPIRED!
        assert db.expire_audit(audit["address"], "Stale race") is None
        assert db.get_audit(audit["address"])["verdict"] == "ENTERED"
        assert len(db.list_history()) == 0

        # Re-upserting the same CA while OPEN in Paper MUST keep it as ENTERED (never leak back to Entry Siap!)
        audit2 = evaluate_deep_audit(info, _sample_sec(), _sample_holders(), cfg)
        assert db.upsert_audit(audit2) is False
        assert len(db.list_audits("SCOUT_PASS", entry_stage="ENTRY_TRIGGERED")) == 0
        assert db.get_audit(audit["address"])["verdict"] == "ENTERED"

        # Close Paper manually -> MUST move cleanly to EXPIRED (Riwayat), NEVER return to Entry Siap!
        closed = db.close_paper_trade_manual(pt["id"], settings=cfg)
        assert closed["status"] == "CLOSED_MANUAL"
        assert len(db.list_audits("SCOUT_PASS", entry_stage="ENTRY_TRIGGERED")) == 0
        assert db.get_audit(audit["address"])["verdict"] == "EXPIRED"
        assert len(db.list_history()) == 1
        assert db.has_recent_closed_paper(audit["address"], within_sec=3600) is True

        # H6 Regression: Restore from Riwayat -> ALWAYS WATCHLIST with clean hold_tag & non-misleading reason!
        restored = db.restore_audit(audit["address"])
        assert restored["verdict"] == "WATCHLIST"
        assert restored["hold_tag"] == "PANTAU"
        assert "Dipulihkan manual" in restored["reasons"][0]

        # H3 Regression: User-archived (×) signal MUST NOT be resurrected by background scan!
        info_arch = _sample_midcap_info(addr="ARCH11111111111111111111111111111111111111", sym="ARCH")
        a_arch = evaluate_deep_audit(info_arch, _sample_sec(), _sample_holders(), cfg, source_tag="trending:6h:midcap")
        db.upsert_audit(a_arch)
        db.set_archived(a_arch["address"], True)
        db.upsert_audit(a_arch)  # background re-scan
        assert db.get_audit(a_arch["address"])["archived"] == 1

        # M5 Regression: Secret env-only resolution, masking, preservation & DB write-lock (F-22)
        prev_tg = os.environ.get("DNSBP_TELEGRAM_BOT_TOKEN")
        prev_rpc = os.environ.get("DNSBP_SOLANA_RPC_URL")
        try:
            os.environ["DNSBP_TELEGRAM_BOT_TOKEN"] = "12345678:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234"
            os.environ["DNSBP_SOLANA_RPC_URL"] = "https://mainnet.helius-rpc.com/?api-key=secret1234"
            pub = db.get_public_settings()
            assert pub["telegram_bot_token"] == MASK_SENTINEL and pub["telegram_bot_token_set"] is True
            assert pub["telegram_bot_token_source"] == "env"
            assert "secret1234" not in pub["solana_rpc_url"] and "secret1234" not in pub["solana_rpc_url_hint"]
            db.update_settings({"telegram_bot_token": MASK_SENTINEL, "mc_min": 300000})
            assert db.get_settings()["telegram_bot_token"] == "12345678:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234"
        finally:
            if prev_tg is None:
                os.environ.pop("DNSBP_TELEGRAM_BOT_TOKEN", None)
            else:
                os.environ["DNSBP_TELEGRAM_BOT_TOKEN"] = prev_tg
            if prev_rpc is None:
                os.environ.pop("DNSBP_SOLANA_RPC_URL", None)
            else:
                os.environ["DNSBP_SOLANA_RPC_URL"] = prev_rpc

    print("[TEST 3] Anti-Duplicate Lifecycle (Entry Siap -> Paper -> Riwayat) & Legacy Purge PASSED")


def test_paper_trading_v4_economics() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = RadarDB(os.path.join(tmp, "paper.db"))
        cfg = db.get_settings()
        a1 = evaluate_deep_audit(_sample_midcap_info(), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(a1)

        # $0 live LP rug guard
        assert db.open_paper_trade(a1, cfg, live_price=0.0012, live_mc=1_200_000, live_liq=0.0) is None
        assert "$0" in db.last_paper_error

        # Valid open
        pt = db.open_paper_trade(a1, cfg, live_price=0.0012, live_mc=1_200_000, live_liq=110_000)
        assert pt is not None
        s0 = db.paper_summary(cfg)
        assert s0["available_cash"] == round(150.0 - 35.0 - 0.35, 2)
        assert s0["open_count"] == 1

        # TP1 (+40%) -> sells 50%, moves to BEP wording
        tp1_p = pt["tp1_price"] * 1.01
        u1 = db.update_paper_trade_price(pt["id"], tp1_p, 1_700_000, live_liq=120_000, settings=cfg)
        assert u1["tp1_hit"] == 1 and abs(u1["remaining_frac"] - 0.50) < 1e-6
        assert "BEP" in u1["events"][0]

        # TP2 (+100%) -> sells 25%, trailing stop -18% activates
        tp2_p = pt["tp2_price"] * 1.02
        u2 = db.update_paper_trade_price(pt["id"], tp2_p, 2_450_000, live_liq=130_000, settings=cfg)
        assert u2["tp2_hit"] == 1 and abs(u2["remaining_frac"] - 0.25) < 1e-6
        assert u2["trailing_stop_price"] > 0

        # Trailing Stop exit -> closes trade, moves audit to EXPIRED, AND syncs audits.peak_mult (M2)!
        u3 = db.update_paper_trade_price(pt["id"], u2["trailing_stop_price"] * 0.99, 2_000_000, live_liq=130_000, settings=cfg)
        assert u3["status"] == "CLOSED_TRAILING"
        a1_after = db.get_audit(a1["address"])
        assert a1_after["verdict"] == "EXPIRED"
        assert a1_after["peak_mult"] >= 2.0, f"Expected synced peak_mult >= 2.0, got {a1_after['peak_mult']}"
        s1 = db.paper_summary(cfg)
        assert s1["wins"] == 1 and s1["net_pnl_usd"] > 0

        # SL (2-Tick Anti-Wick Confirmation!) + Flexible Anti-Revenge Cooldown
        a2 = evaluate_deep_audit(_sample_midcap_info(addr="SL2222222222222222222222222222222222222222", sym="SLX"), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(a2)
        pt2 = db.open_paper_trade(a2, cfg, live_price=0.0012, live_mc=1_200_000, live_liq=110_000, is_auto=True)
        assert pt2 is not None
        u_sl_1 = db.update_paper_trade_price(pt2["id"], pt2["sl_price"] * 0.98, 900_000, live_liq=100_000, settings=cfg)
        assert u_sl_1["status"] == "OPEN"  # Tick 1 held by V4.2 Anti-Wick Guard!
        u_sl = db.update_paper_trade_price(pt2["id"], pt2["sl_price"] * 0.98, 900_000, live_liq=100_000, settings=cfg)
        assert u_sl["status"] == "CLOSED_SL"
        assert db.open_paper_trade(a2, cfg, live_price=0.0010, live_mc=1_000_000, live_liq=100_000, is_auto=True) is None
        assert "Anti-Revenge" in db.last_paper_error
    print("[TEST 4] Paper Trading V4.2 Economics, Trailing, 2-Tick SL & Anti-Revenge PASSED")


def test_rebound_watcher_ssrf_and_rpc() -> None:
    cfg = dict(DEFAULT_SETTINGS)
    audit = {"address": "ARM111111111111111111111111111111111111111", "price": 0.0010, "signal_price": 0.0010, "liquidity": 80_000}
    act0, _ = evaluate_sniper_trigger(audit, 0.0010, 1_000_000, 0.0, 2.0, 8, 2, 5000.0, None, cfg)
    assert act0 == "DISARM"
    act1, _ = evaluate_sniper_trigger(audit, 0.00102, 1_020_000, 80_000, 3.0, 10, 4, 4500.0, [
        {"ts": 100, "open": 0.00101, "high": 0.00102, "low": 0.00098, "close": 0.00099, "volume": 3000},
        {"ts": 400, "open": 0.00099, "high": 0.00103, "low": 0.00099, "close": 0.00102, "volume": 4500},
    ], cfg)
    assert act1 == "TRIGGER"

    assert not _is_public_host("127.0.0.1")
    assert not _is_public_host("169.254.169.254")
    assert not _is_public_host("localhost")
    ct = parse_ct_watchlist("TWO, $CLAUDIA\n7jHGjfwer6d7eMjvPuHJdxpRxsQk7TDZ7BxVyHEFpump")
    assert "two" in ct and "claudia" in ct
    narr = evaluate_narrative("addr1", "TWO", "TwoStrangers", "imadvay", "", "TWO", allow_network=False)
    assert narr["ct_confluence"] is True

    bad_mint = parse_mint_account_info({"result": {"value": {"data": {"parsed": {"info": {"mintAuthority": "BAD_MINT", "freezeAuthority": None, "supply": "1000000", "decimals": 6}}}}}})
    assert bad_mint["ok"] and (not bad_mint["renounced_mint"])
    raw_list_guard = parse_mint_account_info({"result": {"value": {"data": ["base64blob", "base64"]}}})
    assert not raw_list_guard["ok"]
    # C1 & C2 Regressions: CA Base58 allowlist, SSRF webhook & RPC blocking, H1 negative cache
    assert is_valid_sol_address("7jHGjfwer6d7eMjvPuHJdxpRxsQk7TDZ7BxVyHEFpump")
    assert not is_valid_sol_address("7jHGjfwer6d7e&calc.exe|whoami111111")
    assert not is_valid_sol_address("http://127.0.0.1:8787/api/paper/reset")
    ssrf_res = send_alerts({"discord_webhook_url": "http://127.0.0.1:8787/api/health", "telegram_bot_token": "../../evil", "telegram_chat_id": "123"}, "hi")
    assert not ssrf_res["discord"]["ok"] and not ssrf_res["telegram"]["ok"]
    rpc_chk = SolanaRpcPreChecker()
    assert rpc_chk._valid_url("http://127.0.0.1:8787/") == ""
    assert rpc_chk._valid_url("http://169.254.169.254/latest/meta-data", check_dns=True) == ""

    # H1 Regression: Negative cache prevents GeckoTerminal cache-penetration loops!
    lpf = LivePriceFeed()
    lpf._ohlcv_cache["P222222222222222222222222222222222222222222:15m:64"] = (time.monotonic(), 50.0, [])
    assert lpf.fetch_ohlcv_15m("P222222222222222222222222222222222222222222") == []
    assert len(lpf._gt_calls) == 0

    print("[TEST 5] Rebound Watcher, SSRF Guard, CA Allowlist & Gecko Negative Cache PASSED")


def test_e2e_auto_audit_and_http_auth() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = RadarDB(os.path.join(tmp, "e2e.db"))
        client = GmgnClient(max_calls_per_min=10, priority_extra=4)
        engine = RadarEngine(db=db, client=client)

        k15_up = _make_candles_15m("up", base=0.0010, n=48)
        info_good = _sample_midcap_info(addr="G222222222222222222222222222222222222222222", sym="GOOD", price=k15_up[-1]["close"])
        info_watch = _sample_midcap_info(addr="W222222222222222222222222222222222222222222", sym="WATC", vol_1h=11_000.0, vol_5m=1_100.0)
        info_dead = _sample_midcap_info(addr="D222222222222222222222222222222222222222222", sym="DEAD", vol_1h=120.0, vol_5m=0.0)

        info_map = {x["address"]: x for x in (info_good, info_watch, info_dead)}
        client.token_info = lambda addr, **kw: info_map.get(addr)
        client.token_security = lambda addr, **kw: _sample_sec()
        client.token_holders = lambda addr, **kw: _sample_holders(with_cex=True)
        engine._build_narrative = lambda info, cfg: {"category": "Utility", "web_status": "LIVE_PRODUCT", "score_delta": 6, "ct_confluence": False}
        engine.price_feed.fetch_ohlcv_15m = lambda pool, limit=64: k15_up
        engine.price_feed.fetch_ohlcv_5m = lambda pool, limit=24: k15_up[-12:]

        cfg = db.get_settings()
        # 1. Dead coin filtered with ZERO DB writes
        engine._run_auto_audit(info_dead["address"], "trending:6h:midcap", cfg)
        assert db.get_audit(info_dead["address"]) is None
        assert engine._session_filtered == 1

        # 2. Watch-lite coin enters Watchlist with honest hold_tag == "AUDIT LITE" (never SIAP ENTRY!)
        engine._run_auto_audit(info_watch["address"], "hot_search:6h", cfg)
        w_row = db.get_audit(info_watch["address"])
        assert w_row and w_row["verdict"] == "WATCHLIST" and w_row["hold_tag"] == "AUDIT LITE"

        # 3. Good coin passes -> Auto Paper Trade opens -> vanishes from snapshot()["signals"]!
        engine._run_auto_audit(info_good["address"], "trending:6h:midcap", cfg)
        snap = engine.snapshot()
        assert snap["version"] == APP_VERSION
        assert snap["trading_mode"] == MODE_MIDCAP
        assert len(snap["signals"]) == 0  # Already entered Paper -> MUST NOT linger in Entry Siap!
        assert len(snap["paper_trades"]) == 1
        assert info_good["address"] in snap["paper_audits"]  # Inspector still works from Paper tab!
        assert len(snap["watchlist"]) == 1 and snap["watchlist"][0]["hold_tag"] == "AUDIT LITE"

        # 4. Live HTTP + Basic Auth + /api/kline?tf=15m & 5m + SSE Smoke Test
        httpd = RadarHTTPServer(("127.0.0.1", 0), RadarHandler, engine=engine, db=db, auth_user="trader", auth_pass="secret40")
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            # Unauthenticated /healthz MUST return 200 (safe UptimeRobot probe), while /api/health returns 401
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as r:
                hz = json.loads(r.read().decode("utf-8"))
                assert r.status == 200 and hz.get("ok") is True and hz.get("status") == "ok"
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=3)
                raise AssertionError("Expected 401 without auth")
            except urllib.error.HTTPError as e:
                assert e.code == 401

            auth_hdr = "Basic " + base64.b64encode(b"trader:secret40").decode("ascii")
            req_h = urllib.request.Request(f"http://127.0.0.1:{port}/api/health", headers={"Authorization": auth_hdr})
            with urllib.request.urlopen(req_h, timeout=3) as r:
                hd = json.loads(r.read().decode("utf-8"))
                assert hd["ok"] and hd["version"] == APP_VERSION

            for fpath, expected_ct in (("/favicon.svg", "image/svg+xml"), ("/favicon.ico", "image/x-icon")):
                req_fav = urllib.request.Request(f"http://127.0.0.1:{port}{fpath}", headers={"Authorization": auth_hdr})
                with urllib.request.urlopen(req_fav, timeout=3) as r:
                    assert r.status == 200 and expected_ct in (r.headers.get("Content-Type") or "")
                    assert len(r.read()) > 100

            req_k15 = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/kline?address={info_good['address']}&tf=15m",
                headers={"Authorization": auth_hdr},
            )
            with urllib.request.urlopen(req_k15, timeout=3) as r:
                kd = json.loads(r.read().decode("utf-8"))
                assert kd["ok"] and kd["tf"] == "15m" and kd["support_12h"] > 0 and kd["trend_12h"] == "UPTREND"
                assert isinstance(kd.get("ohlcv"), list) and len(kd["ohlcv"]) >= 2 and len(kd["ohlcv"][0]) == 6

            req_k5 = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/kline?address={info_good['address']}&tf=5m",
                headers={"Authorization": auth_hdr},
            )
            with urllib.request.urlopen(req_k5, timeout=3) as r:
                kd5 = json.loads(r.read().decode("utf-8"))
                assert kd5["ok"] and kd5["tf"] == "5m" and len(kd5["points"]) > 0
                assert isinstance(kd5.get("ohlcv"), list) and len(kd5["ohlcv"]) >= 2 and len(kd5["ohlcv"][0]) == 6

            # C3 Regression: Cross-origin CSRF & text/plain POST MUST return 403!
            try:
                req_csrf = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/paper/reset",
                    data=b"{}",
                    headers={"Authorization": auth_hdr, "Content-Type": "text/plain"},
                    method="POST",
                )
                urllib.request.urlopen(req_csrf, timeout=3)
                raise AssertionError("Expected 403 for text/plain CSRF POST")
            except urllib.error.HTTPError as e:
                assert e.code == 403

            try:
                req_evil = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/paper/reset",
                    data=b"{}",
                    headers={"Authorization": auth_hdr, "Content-Type": "application/json", "Origin": "https://evil.example"},
                    method="POST",
                )
                urllib.request.urlopen(req_evil, timeout=3)
                raise AssertionError("Expected 403 for cross-origin POST")
            except urllib.error.HTTPError as e:
                assert e.code == 403

            # C1 Regression: Shell-metacharacter CA MUST return 400!
            try:
                req_bad_ca = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/audit",
                    data=json.dumps({"address": "AAA&calc.exe|whoami11111111111111111"}).encode("utf-8"),
                    headers={"Authorization": auth_hdr, "Content-Type": "application/json", "X-DNSBP-Req": "1"},
                    method="POST",
                )
                urllib.request.urlopen(req_bad_ca, timeout=3)
                raise AssertionError("Expected 400 for invalid CA")
            except urllib.error.HTTPError as e:
                assert e.code == 400

            # SSE stream push
            req_sse = urllib.request.Request(f"http://127.0.0.1:{port}/api/stream", headers={"Authorization": auth_hdr})
            with urllib.request.urlopen(req_sse, timeout=5) as r:
                line1 = r.readline().decode("utf-8")
                line2 = r.readline().decode("utf-8")
                assert "event: delta" in line1 and "data:" in line2
        finally:
            engine.stop()
            httpd.shutdown()
            httpd.server_close()

    print("[TEST 6] End-to-End _run_auto_audit + HTTP/SSE + Basic Auth + /api/kline 15m/5m PASSED")


def test_v41_brain_and_timing_upgrades() -> None:
    cfg = dict(DEFAULT_SETTINGS)

    # 1. Support-Distance Guard (exact TWO scenario: recent 6h low $0.00106, sharp spike to $0.00155 (+46%) -> ARMED!)
    k15_ext = _make_candles_15m("flat", base=0.00106, n=48)
    k15_ext[-3]["close"] = 0.00130
    k15_ext[-2]["close"] = 0.00145
    k15_ext[-1]["close"] = 0.00155
    k15_ext[-1]["high"] = 0.00158
    info_ext = _sample_midcap_info(addr="EXT111111111111111111111111111111111111111", sym="EXT", price=0.00155, mc=1_550_000.0)
    a_ext = evaluate_deep_audit(info_ext, _sample_sec(), _sample_holders(), cfg, kline_15m_data=k15_ext)
    assert a_ext["verdict"] == "SCOUT_PASS"
    assert a_ext["detail"]["overextended_guard"] is True
    assert a_ext["timing_status"] == "TUNGGU_PULLBACK"
    assert a_ext["entry_stage"] == "ARMED"

    # 2. Resistance-Ceiling Guard (SIDEWAYS token only +3% under Resistance -> ARMED!)
    k15_sw = _make_candles_15m("flat", base=0.0010, n=48)
    # Create a clear 25% swing range (sup ~0.00090, res ~0.00120), price at 0.00117 (+2.5% under res)
    k15_sw[5]["low"] = 0.00090
    k15_sw[20]["high"] = 0.00120
    info_res = _sample_midcap_info(addr="RES111111111111111111111111111111111111111", sym="RES", price=0.00117, mc=1_170_000.0)
    a_res = evaluate_deep_audit(info_res, _sample_sec(), _sample_holders(), cfg, kline_15m_data=k15_sw)
    assert a_res["verdict"] == "SCOUT_PASS"
    assert a_res["detail"]["near_resistance_guard"] is True
    assert a_res["entry_stage"] == "ARMED"

    # 3. Dynamic Support-Based SL (4.5% below Support 12h, clamped [15%, 24%]) + Paper Trade alignment!
    plan_sup = build_trade_plan(0.00125, 1_250_000.0, cfg, kline_15m={"support_12h": 0.00102, "resistance_12h": 0.00160, "trend_12h": "UPTREND"})
    # cand_sl = 0.00102 * 0.955 = 0.0009741 -> -22.07% from 0.00125 -> allowed within [-24%, -15%]!
    assert plan_sup["sl_source"] == "SUPPORT_12H"
    assert 21.5 <= plan_sup["sl_pct"] <= 22.5, f"Expected ~22.1% support SL, got {plan_sup['sl_pct']}"
    with tempfile.TemporaryDirectory() as tmp:
        db = RadarDB(os.path.join(tmp, "v41_sl.db"))
        a_sl = evaluate_deep_audit(
            _sample_midcap_info(addr="SLP111111111111111111111111111111111111111", sym="SLP", price=0.00125, mc=1_250_000.0),
            _sample_sec(), _sample_holders(), cfg,
            kline_15m_data=[{"ts": float(int(time.time()) - i * 900), "open": 0.00120, "high": 0.00150, "low": 0.00102, "close": 0.00125, "volume": 10000.0} for i in range(48, 0, -1)],
        )
        db.upsert_audit(a_sl)
        pt_sl = db.open_paper_trade(a_sl, cfg, live_price=0.00125, live_mc=1_250_000.0, live_liq=110_000.0)
        assert pt_sl is not None
        eff_pct = (1.0 - pt_sl["sl_price"] / pt_sl["entry_price"]) * 100.0
        assert 21.0 <= eff_pct <= 24.1, f"Paper dynamic support SL mismatch: {eff_pct:.2f}%"

    # 4. Rebound Watcher Support-Distance Guard: blocks green trigger while still +48% above Support 12h!
    act_wait, note_wait = evaluate_sniper_trigger(
        a_ext, 0.00148, 1_480_000.0, 110_000.0, 3.0, 12, 4, 5000.0,
        [{"ts": 100, "open": 0.00144, "high": 0.00149, "low": 0.00143, "close": 0.00148, "volume": 5000.0},
         {"ts": 400, "open": 0.00146, "high": 0.00150, "low": 0.00145, "close": 0.00149, "volume": 5500.0}],
        cfg, kline_15m={"support_12h": 0.00100},
    )
    assert act_wait == "WAIT" and "Support" in note_wait
    act_trig, _ = evaluate_sniper_trigger(
        a_ext, 0.00125, 1_250_000.0, 110_000.0, 3.0, 12, 4, 5000.0,
        [{"ts": 100, "open": 0.00122, "high": 0.00126, "low": 0.00121, "close": 0.00125, "volume": 5000.0},
         {"ts": 400, "open": 0.00124, "high": 0.00128, "low": 0.00123, "close": 0.00127, "volume": 5500.0}],
        cfg, kline_15m={"support_12h": 0.00100},
    )
    assert act_trig == "TRIGGER"

    # 5. Adaptive Mid-Cap Volume Gate (CLAUDIA scenario: $20K 1h vol, $500K LP, Buy > Sell -> PASS!)
    ok_ad, is_ad, _ = passes_volume_gate(20_000.0, 1_300.0, 180_000.0, 500_000.0, 12_000.0, 8_000.0, cfg)
    assert ok_ad and is_ad
    # Thin LP ($45K) & low 6h vol ($40K) MUST NOT get adaptive pass
    ok_thin, _, _ = passes_volume_gate(20_000.0, 1_300.0, 40_000.0, 45_000.0, 12_000.0, 8_000.0, cfg)
    assert not ok_thin

    # 6. Watchlist Velocity Spike Detector (3.0x+ green surge vs red dump & dust)
    spk_ok, spk_m = detect_velocity_spike(5_500.0, 12_000.0, 4.2, 14, 5, cfg)
    assert spk_ok and spk_m >= 5.0
    spk_red, _ = detect_velocity_spike(5_500.0, 12_000.0, -5.0, 5, 14, cfg)
    assert not spk_red
    spk_dust, _ = detect_velocity_spike(500.0, 1_200.0, 4.0, 6, 1, cfg)
    assert not spk_dust

    # 7. Smart Money Active-Hold & Buy-Velocity Filter (Accumulation vs Severe Distribution)
    h_acc = _sample_holders(with_cex=True)
    for row in h_acc["list"][2:6]:
        row["tags"] = ["smart_degen"]
        row["buy_volume_cur"] = 18_000.0
        row["sell_volume_cur"] = 1_000.0
        row["sell_amount_percentage"] = 0.05
    a_acc = evaluate_deep_audit(_sample_midcap_info(), _sample_sec(), h_acc, cfg)
    assert a_acc["detail"]["sm_accumulating"] is True and a_acc["detail"]["sm_distributing"] is False
    assert a_acc["verdict"] == "SCOUT_PASS"

    h_dist = _sample_holders(with_cex=False)
    for row in h_dist["list"][1:5]:
        row["tags"] = ["smart_degen"]
        row["buy_volume_cur"] = 8_000.0
        row["sell_volume_cur"] = 22_000.0
        row["sell_amount_percentage"] = 0.78
    a_dist = evaluate_deep_audit(
        _sample_midcap_info(buy_1h=25_000.0, sell_1h=32_000.0), _sample_sec(), h_dist, cfg
    )
    assert a_dist["detail"]["severe_distribution"] is True
    assert a_dist["detail"]["sm_accumulating"] is False
    assert a_dist["verdict"] == "WATCHLIST" and a_dist["hold_tag"] == "DISTRIBUSI"

    # ---- Adversarial Audit Regression Guards (#1-#12) ----

    # Reg #1: Catch-22 deadlock fix — armed at +70% above Support ($0.00170 vs $0.00100), pulls back -32% to $0.00115 -> TRIGGER (not DISARM!)
    a_c22 = dict(a_ext)
    a_c22["price"] = 0.00170
    a_c22["detail"] = dict(a_ext["detail"], overextended_guard=True)
    act_c22, _ = evaluate_sniper_trigger(
        a_c22, 0.00115, 1_150_000.0, 110_000.0, 3.0, 12, 4, 5000.0,
        [{"ts": 100, "open": 0.00111, "high": 0.00116, "low": 0.00110, "close": 0.00115, "volume": 5000.0},
         {"ts": 400, "open": 0.00114, "high": 0.00118, "low": 0.00113, "close": 0.00117, "volume": 5500.0}],
        cfg, kline_15m={"support_12h": 0.00100, "resistance_12h": 0.00180, "trend_12h": "SIDEWAYS"},
    )
    assert act_c22 == "TRIGGER", f"Expected Catch-22 pullback to TRIGGER, got {act_c22}"
    # Drops below Support buffer (< 0.00100 * 0.955 = 0.000955) -> DISARM!
    act_c22_dis, _ = evaluate_sniper_trigger(
        a_c22, 0.00094, 940_000.0, 110_000.0, -4.0, 3, 12, 4000.0, [], cfg,
        kline_15m={"support_12h": 0.00100, "resistance_12h": 0.00180, "trend_12h": "SIDEWAYS"},
    )
    assert act_c22_dis == "DISARM", f"Expected break below Support to DISARM, got {act_c22_dis}"

    # Reg #2: Resistance-Ceiling Guard inside evaluate_sniper_trigger + exact 0.0% touch in evaluate_deep_audit
    act_res_wait, note_res_wait = evaluate_sniper_trigger(
        a_res, 0.00117, 1_170_000.0, 110_000.0, 2.5, 12, 4, 5000.0,
        [{"ts": 100, "open": 0.00114, "high": 0.00117, "low": 0.00113, "close": 0.00117, "volume": 5000.0},
         {"ts": 400, "open": 0.00116, "high": 0.00118, "low": 0.00115, "close": 0.00118, "volume": 5500.0}],
        cfg, kline_15m={"support_12h": 0.00090, "resistance_12h": 0.00120, "trend_12h": "SIDEWAYS"},
    )
    assert act_res_wait == "WAIT" and "Resistance" in note_res_wait, f"Expected Resistance WAIT, got {act_res_wait} ({note_res_wait})"
    info_touch = _sample_midcap_info(addr="TCH111111111111111111111111111111111111111", sym="TCH", price=0.00120, mc=1_200_000.0)
    a_touch = evaluate_deep_audit(info_touch, _sample_sec(), _sample_holders(), cfg, kline_15m_data=k15_sw)
    assert a_touch["detail"]["near_resistance_guard"] is True and a_touch["entry_stage"] == "ARMED"

    # Reg #3: Smart Money fixes — sell_amount_percentage > 1.0 (1.05 = 100%, not 1.05%), healthy 20% profit-taker NOT banned, strong buy flow absorbs rotation
    h_prof = _sample_holders(with_cex=False)
    for row in h_prof["list"][1:5]:
        row["tags"] = ["smart_degen"]
        row["buy_volume_cur"] = 10_000.0
        row["sell_volume_cur"] = 15_000.0
        row["sell_amount_percentage"] = 0.20  # Still holding 80% of tokens after taking initial profit!
    a_prof = evaluate_deep_audit(_sample_midcap_info(), _sample_sec(), h_prof, cfg)
    assert a_prof["detail"]["severe_distribution"] is False and a_prof["verdict"] == "SCOUT_PASS"

    h_over1 = _sample_holders(with_cex=False)
    for row in h_over1["list"][1:5]:
        row["tags"] = ["smart_degen"]
        row["buy_volume_cur"] = 10_000.0
        row["sell_volume_cur"] = 25_000.0
        row["sell_amount_percentage"] = 1.05  # GMGN >1.0 ratio must map to 100%, never 1.05%!
    a_over1 = evaluate_deep_audit(_sample_midcap_info(buy_1h=25_000.0, sell_1h=32_000.0), _sample_sec(), h_over1, cfg)
    assert a_over1["detail"]["severe_distribution"] is True
    # Same distributing holders, but 4:1 strong 1h buying absorbs it -> rotation, not severe_distribution!
    a_absorb = evaluate_deep_audit(_sample_midcap_info(buy_1h=120_000.0, sell_1h=30_000.0), _sample_sec(), h_over1, cfg)
    assert a_absorb["detail"]["severe_distribution"] is False

    # Reg #4D & #12: Velocity spike prior-55m baseline + txns_known blocks 0-buy/single-buy spoofs
    spk_ok2, spk_m2 = detect_velocity_spike(6_000.0, 17_000.0, 3.5, 10, 4, cfg)
    assert spk_ok2 and abs(spk_m2 - 6.0) < 0.05, f"Expected 6.0x prior-55m mult, got {spk_m2}"
    assert not detect_velocity_spike(6_000.0, 17_000.0, 3.5, 0, 3, cfg)[0]
    assert not detect_velocity_spike(6_000.0, 17_000.0, 3.5, 1, 0, cfg)[0]

    # Reg #7: dynamic_support_sl=False strictly uses FIXED SL + honest sl_source + no 0.04 cliff
    cfg_fixed = dict(cfg, dynamic_support_sl=False, sl_pct=18.0)
    plan_fix = build_trade_plan(0.00125, 1_250_000.0, cfg_fixed, kline_15m={"support_12h": 0.00102, "resistance_12h": 0.00160, "trend_12h": "UPTREND"})
    assert plan_fix["sl_source"] == "FIXED" and abs(plan_fix["sl_pct"] - 18.0) < 0.05
    plan_cap = build_trade_plan(0.00135, 1_350_000.0, cfg, kline_15m={"support_12h": 0.00100, "resistance_12h": 0.00200, "trend_12h": "SIDEWAYS"})
    assert plan_cap["sl_source"] == "MAX_SL_CAP" and abs(plan_cap["sl_pct"] - 24.0) < 0.05
    plan_near = build_trade_plan(0.00102, 1_020_000.0, cfg, kline_15m={"support_12h": 0.00100, "resistance_12h": 0.00150, "trend_12h": "SIDEWAYS"})
    assert plan_near["sl_source"] == "SUPPORT_12H" and abs(plan_near["sl_pct"] - 15.0) < 0.05

    # Reg #5, #6, #7 & #11: promote_armed_to_triggered updates fresh kline_15m + open_paper_trade respects dynamic_support_sl=False + _lifecycle_tick dynamic SL & ARMED expiry
    with tempfile.TemporaryDirectory() as tmp:
        db = RadarDB(os.path.join(tmp, "v41_reg.db"))
        # Test promote_armed_to_triggered with fresh kline_15m
        db.upsert_audit(a_ext)
        fresh_k15 = {"candles": 48, "support_12h": 0.00102, "resistance_12h": 0.00160, "trend_12h": "UPTREND", "recent_support_6h": 0.00102}
        prom = db.promote_armed_to_triggered(a_ext["address"], 0.00125, 1_250_000.0, "Pantulan bersih", settings=cfg, kline_15m=fresh_k15)
        assert prom is not None
        assert prom["detail"]["overextended_guard"] is False
        assert prom["detail"]["kline_15m"]["support_12h"] == 0.00102
        assert prom["detail"]["plan"]["sl_source"] == "SUPPORT_12H"
        # open_paper_trade with dynamic_support_sl=False MUST ignore dynamic plan_sl and use fixed 18%
        pt_fix = db.open_paper_trade(prom, cfg_fixed, live_price=0.00125, live_mc=1_250_000.0, live_liq=110_000.0)
        assert pt_fix is not None
        eff_fix_pct = (1.0 - pt_fix["sl_price"] / pt_fix["entry_price"]) * 100.0
        assert abs(eff_fix_pct - 18.0) < 0.2, f"Expected fixed 18% SL, got {eff_fix_pct:.2f}%"

        # Test _lifecycle_tick dynamic SL expiry (#6) + ARMED expiry (#11)
        eng = RadarEngine(db, GmgnClient(max_calls_per_min=10, priority_extra=4))
        a_dyn_trig = evaluate_deep_audit(
            _sample_midcap_info(addr="DYN111111111111111111111111111111111111111", sym="DYN", price=0.00125, mc=1_250_000.0),
            _sample_sec(), _sample_holders(), cfg,
            kline_15m_data=[{"ts": float(int(time.time()) - i * 900), "open": 0.00120, "high": 0.00150, "low": 0.00100, "close": 0.00125, "volume": 10000.0} for i in range(48, 0, -1)],
        )
        # Dynamic SL = 0.00100 * 0.955 = 0.000955 (-23.6%, wider than fixed -20%!)
        db.upsert_audit(a_dyn_trig)
        dyn_row = db.get_audit(a_dyn_trig["address"])
        eng.price_feed.prices[a_dyn_trig["address"]] = {"price": 0.00098, "ts": int(time.time()), "source": "Test"}  # -21.6%: still above dynamic SL 0.000955!
        eng._lifecycle_tick([], [dyn_row], [], {}, cfg, armed_list=[])
        assert db.get_audit(a_dyn_trig["address"])["verdict"] == "SCOUT_PASS"
        eng.price_feed.prices[a_dyn_trig["address"]] = {"price": 0.00094, "ts": int(time.time()), "source": "Test"}  # -24.8%: breaches dynamic SL!
        eng._lifecycle_tick([], [dyn_row], [], {}, cfg, armed_list=[])
        assert db.get_audit(a_dyn_trig["address"])["verdict"] == "EXPIRED"

        # ARMED older than 6h expires (#11)
        old_arm = dict(a_res)
        db.upsert_audit(old_arm)
        old_ts = int(time.time()) - 7 * 3600
        with db._conn() as conn:
            conn.execute("UPDATE audits SET armed_ts = ?, updated_ts = ? WHERE address = ?", (old_ts, old_ts, old_arm["address"]))
        old_arm_db = db.get_audit(old_arm["address"])
        eng._lifecycle_tick([], [], [], {}, cfg, armed_list=[old_arm_db])
        assert db.get_audit(old_arm["address"])["verdict"] == "EXPIRED"

    print("[TEST 7] V4.1 Support-Distance Guard, Dynamic Support SL, Adaptive Vol/Velocity Spike, SM Active-Hold & 12 Audit Regressions PASSED")


def test_v42_exit_retention_and_analytics() -> None:
    # Disable V4.3.4 daily/DD CB inside this V4.2 unit suite so -13h close_ts shifts remain time-of-day invariant across 13:00 UTC!
    cfg = dict(DEFAULT_SETTINGS, cb_daily_loss_usd=0.0, cb_max_drawdown_pct=0.0)

    # 1. Adaptive TP by Mid-Cap Tier & 12h Resistance Ceiling
    p_small = build_trade_plan(0.0010, 800_000.0, cfg)
    assert p_small["tp_source"] == "FIXED" and abs(p_small["tp1_mult"] - 1.4) < 1e-4
    p_mid = build_trade_plan(0.0035, 3_500_000.0, cfg)
    assert p_mid["tp_source"] == "MC_MID" and abs(p_mid["tp1_mult"] - 1.30) < 1e-4 and abs(p_mid["tp2_mult"] - 1.80) < 1e-4
    p_large = build_trade_plan(0.0115, 11_500_000.0, cfg)
    assert p_large["tp_source"] == "MC_LARGE" and abs(p_large["tp1_mult"] - 1.25) < 1e-4 and abs(p_large["tp2_mult"] - 1.60) < 1e-4
    p_res = build_trade_plan(0.0010, 1_000_000.0, cfg, kline_15m={"support_12h": 0.00085, "resistance_12h": 0.00125, "trend_12h": "SIDEWAYS"})
    # res_target = 0.00125 * 0.98 = 0.001225 -> 1.225x (within [1.18, 1.40)) -> RES_12H!
    assert p_res["tp_source"] == "RES_12H" and abs(p_res["tp1_mult"] - 1.225) < 1e-3
    p_off = build_trade_plan(0.0115, 11_500_000.0, dict(cfg, adaptive_tp_by_mc=False))
    assert p_off["tp_source"] == "FIXED" and abs(p_off["tp1_mult"] - 1.40) < 1e-4

    # 2. Equal-Risk Sizing (hand-derived literals: tight SL caps at 1.35x = $47.25; wide SL floors at 0.75x = $26.25)
    p_tight = build_trade_plan(0.0010, 1_000_000.0, dict(cfg, min_sl_pct=12.0), kline_15m={"support_12h": 0.00090, "resistance_12h": 0.00150, "trend_12h": "SIDEWAYS"})
    assert p_tight["sl_pct"] == 14.1 and p_tight["scout_usd"] == 47.25, f"Expected 1.35x cap ($47.25), got {p_tight}"
    p_wide = build_trade_plan(0.0010, 1_000_000.0, dict(cfg, max_sl_pct=30.0), kline_15m={"support_12h": 0.00074, "resistance_12h": 0.00150, "trend_12h": "SIDEWAYS"})
    assert p_wide["sl_pct"] == 29.3 and p_wide["scout_usd"] == 26.25, f"Expected 0.75x floor ($26.25), got {p_wide}"
    assert p_res["scout_usd"] == 37.18, f"Expected literal $37.18 for 18.825% SL, got {p_res}"
    p_eq_off = build_trade_plan(0.0010, 1_000_000.0, dict(cfg, equal_risk_sizing=False), kline_15m={"support_12h": 0.00090, "resistance_12h": 0.00150})
    assert p_eq_off["scout_usd"] == 35.0

    with tempfile.TemporaryDirectory() as tmp:
        db = RadarDB(os.path.join(tmp, "v42.db"))

        # 3. Soft BEP Guard (+20% peak lifts SL to -3% -> closes as CLOSED_BEP after 2 ticks!)
        a_bep = evaluate_deep_audit(
            _sample_midcap_info(addr="BEP111111111111111111111111111111111111111", sym="BEP", price=0.0010, mc=1_000_000.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        db.upsert_audit(a_bep)
        pt_bep = db.open_paper_trade(a_bep, cfg, live_price=0.0010, live_mc=1_000_000.0, live_liq=110_000.0)
        assert pt_bep is not None
        # Push to +22% (below TP1 +40%) -> Soft BEP activates!
        u_hi = db.update_paper_trade_price(pt_bep["id"], pt_bep["entry_price"] * 1.22, 1_220_000.0, live_liq=110_000.0, settings=cfg)
        assert u_hi["soft_bep_hit"] == 1 and abs(u_hi["sl_price"] - pt_bep["entry_price"] * 0.97) < 1e-9
        assert any("Soft BEP" in e for e in u_hi["events"])
        # Pullback 1 tick to -4% -> held by Anti-Wick 2-Tick Guard!
        u_w1 = db.update_paper_trade_price(pt_bep["id"], pt_bep["entry_price"] * 0.96, 960_000.0, live_liq=110_000.0, settings=cfg)
        assert u_w1["status"] == "OPEN"
        # Recover above Soft BEP SL -> resets strike counter!
        u_rec = db.update_paper_trade_price(pt_bep["id"], pt_bep["entry_price"] * 0.99, 990_000.0, live_liq=110_000.0, settings=cfg)
        assert u_rec["status"] == "OPEN"
        # Next single tick below -> STILL OPEN (proves strike reset!)
        u_w2 = db.update_paper_trade_price(pt_bep["id"], pt_bep["entry_price"] * 0.96, 960_000.0, live_liq=110_000.0, settings=cfg)
        assert u_w2["status"] == "OPEN"
        # 2nd consecutive tick below -> closes cleanly as CLOSED_BEP!
        u_bep_cl = db.update_paper_trade_price(pt_bep["id"], pt_bep["entry_price"] * 0.955, 955_000.0, live_liq=110_000.0, settings=cfg)
        assert u_bep_cl["status"] == "CLOSED_BEP" and "Soft BEP" in (u_bep_cl["close_reason"] or "")

        # 4. Extreme Crash Instant SL Exit (>= 1.35x SL dist bypasses 2-tick wait!)
        a_cr = evaluate_deep_audit(
            _sample_midcap_info(addr="CRH111111111111111111111111111111111111111", sym="CRH", price=0.0010, mc=1_000_000.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        db.upsert_audit(a_cr)
        pt_cr = db.open_paper_trade(a_cr, cfg, live_price=0.0010, live_mc=1_000_000.0, live_liq=110_000.0)
        u_cr = db.update_paper_trade_price(pt_cr["id"], pt_cr["entry_price"] * 0.70, 700_000.0, live_liq=100_000.0, settings=cfg)
        assert u_cr["status"] == "CLOSED_SL"

        # 5. Smart Time-Stop: 13h stagnant closes; 13h +8% green auto-extends to 24h, then closes at 25h if still < +12%
        a_ts = evaluate_deep_audit(
            _sample_midcap_info(addr="TST111111111111111111111111111111111111111", sym="TST", price=0.0060, mc=6_500_000.0, liq=400_000.0),
            _sample_sec(), _sample_holders(), cfg, source_tag="watchlist:velocity_spike",
        )
        db.upsert_audit(a_ts)
        pt_ts = db.open_paper_trade(a_ts, cfg, live_price=0.0060, live_mc=6_500_000.0, live_liq=400_000.0)
        assert abs(pt_ts["tp1_price"] / pt_ts["entry_price"] - 1.25) < 1e-3  # MC $6.5M adaptive TP1!
        with db._conn() as conn:
            conn.execute("UPDATE paper_trades SET entry_ts = ? WHERE id = ?", (int(time.time()) - 13 * 3600, pt_ts["id"]))
        # At 13h and +8% green -> STAYS OPEN (auto-extended!)
        u_ext = db.update_paper_trade_price(pt_ts["id"], pt_ts["entry_price"] * 1.08, 7_020_000.0, live_liq=400_000.0, live_vol_1h=15_000.0, settings=cfg)
        assert u_ext["status"] == "OPEN"
        # Push age to 25h still at +8% (< +12%) -> closes CLOSED_TIMESTOP!
        with db._conn() as conn:
            conn.execute("UPDATE paper_trades SET entry_ts = ? WHERE id = ?", (int(time.time()) - 25 * 3600, pt_ts["id"]))
        u_ts_cl = db.update_paper_trade_price(pt_ts["id"], pt_ts["entry_price"] * 1.08, 7_020_000.0, live_liq=400_000.0, live_vol_1h=15_000.0, settings=cfg)
        assert u_ts_cl["status"] == "CLOSED_TIMESTOP"

        # 6. Flexible Anti-Revenge Cooldown: 12h SL expires after 13h, while LP-Drain stays strictly locked >= 24h!
        with db._conn() as conn:
            conn.execute("UPDATE paper_trades SET close_ts = ? WHERE id = ?", (int(time.time()) - 13 * 3600, pt_cr["id"]))
        pt_cr_re = db.open_paper_trade(a_cr, cfg, live_price=0.0010, live_mc=1_000_000.0, live_liq=110_000.0, is_auto=True)
        assert pt_cr_re is not None  # Allowed after 13h (> 12h cooldown!)
        u_lpd = db.update_paper_trade_price(pt_cr_re["id"], pt_cr_re["entry_price"], 1_000_000.0, live_liq=40_000.0, settings=cfg)
        assert u_lpd["status"] == "CLOSED_LP_DRAIN"
        with db._conn() as conn:
            conn.execute("UPDATE paper_trades SET close_ts = ? WHERE id = ?", (int(time.time()) - 18 * 3600, pt_cr_re["id"]))
        assert db.open_paper_trade(a_cr, dict(cfg, revenge_cooldown_hours=6.0), live_price=0.0010, live_mc=1_000_000.0, live_liq=110_000.0, is_auto=True) is None
        assert "LP-Drain" in db.last_paper_error

        # 7. Smart Watchlist Retention (ETCHY) + CT Alpha Pin Immunity + Free 15m Reversal Detector
        eng = RadarEngine(db, GmgnClient(max_calls_per_min=10, priority_extra=4))
        now_i = int(time.time())
        a_etchy = evaluate_deep_audit(
            _sample_midcap_info(addr="ETC111111111111111111111111111111111111111", sym="ETCHY", mc=4_200_000.0, liq=200_000.0, vol_1h=19_000.0, vol_5m=300.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        a_etchy["verdict"] = "WATCHLIST"
        db.upsert_audit(a_etchy)
        with db._conn() as conn:
            conn.execute("UPDATE audits SET updated_ts = ? WHERE address = ?", (now_i - 55 * 60, a_etchy["address"]))
        w_etchy = db.get_audit(a_etchy["address"])
        eng.price_feed.prices[a_etchy["address"]] = {"price": 0.0042, "mc": 4_200_000.0, "liquidity": 200_000.0, "vol_1h": 19_000.0, "vol_5m": 200.0, "ts": now_i}
        eng._lifecycle_tick([w_etchy], [], [], {}, cfg, armed_list=[])
        assert db.get_audit(a_etchy["address"])["verdict"] == "WATCHLIST"
        with db._conn() as conn:
            conn.execute("UPDATE audits SET updated_ts = ? WHERE address = ?", (now_i - 190 * 60, a_etchy["address"]))
        w_etchy = db.get_audit(a_etchy["address"])
        eng._lifecycle_tick([w_etchy], [], [], {}, cfg, armed_list=[])
        assert db.get_audit(a_etchy["address"])["verdict"] == "EXPIRED"

        # CT Alpha Pin Immunity
        cfg_ct = dict(cfg, ct_alpha_watchlist="PINNED")
        a_pin = evaluate_deep_audit(
            _sample_midcap_info(addr="PIN111111111111111111111111111111111111111", sym="PINNED", mc=600_000.0, liq=60_000.0, vol_1h=2_000.0, vol_5m=50.0),
            _sample_sec(), _sample_holders(), cfg_ct,
        )
        a_pin["verdict"] = "WATCHLIST"
        db.upsert_audit(a_pin)
        with db._lock, db._conn() as conn:
            conn.execute("UPDATE audits SET updated_ts = ? WHERE address = ?", (now_i - 240 * 60, a_pin["address"]))
        w_pin = db.get_audit(a_pin["address"])
        eng.price_feed.prices[a_pin["address"]] = {"price": 0.0006, "mc": 600_000.0, "liquidity": 60_000.0, "vol_1h": 2_000.0, "vol_5m": 50.0, "ts": now_i}
        eng._lifecycle_tick([w_pin], [], [], {}, cfg_ct, armed_list=[])
        assert db.get_audit(a_pin["address"])["verdict"] == "WATCHLIST"
        # Prove mutation: removing PINNED from ct_alpha_watchlist actually expires the SAME DB row!
        eng._lifecycle_tick([w_pin], [], [], {}, dict(cfg, ct_alpha_watchlist=""), armed_list=[])
        assert db.get_audit(a_pin["address"])["verdict"] == "EXPIRED"

        # Free 15m Reversal Detector (0 GMGN calls!)
        a_dt = evaluate_deep_audit(
            _sample_midcap_info(addr="REV111111111111111111111111111111111111111", sym="REV", mc=1_200_000.0, vol_1h=30_000.0, vol_5m=3_000.0),
            _sample_sec(), _sample_holders(), cfg, kline_15m_data=_make_candles_15m("down"),
        )
        assert a_dt["verdict"] == "WATCHLIST" and a_dt["hold_tag"] == "DOWNTREND"
        db.upsert_audit(a_dt)
        w_dt = db.get_audit(a_dt["address"])
        k15_flip = _make_candles_15m("up")
        eng.price_feed.prices[a_dt["address"]] = {
            "price": k15_flip[-1]["close"], "mc": 1_200_000.0, "vol_1h": 30_000.0, "buys_5m": 10, "sells_5m": 4,
            "chg_5m": 2.5, "pair_address": "POOLREV11111111111111111111111111111111111", "ts": now_i,
        }
        eng.price_feed.fetch_ohlcv_15m = lambda pool, limit=64: k15_flip
        eng._reversal_scan_tick([w_dt], cfg, set())
        assert a_dt["address"] in eng._queued_prio
        assert eng.client.total_calls == 0

        # 8. V4.2 Analytics: by_mc_tier, exit_breakdown & Velocity Spike source bucket
        ana = db.paper_analytics()
        assert len(ana["by_mc_tier"]) == 3
        mc_map = {x["tier"]: x for x in ana["by_mc_tier"]}
        assert mc_map["$5M+"]["total"] >= 1 and mc_map["$1M-$5M"]["total"] >= 1
        exit_keys = {x["status"] for x in ana["exit_breakdown"]}
        assert {"CLOSED_BEP", "CLOSED_SL", "CLOSED_TIMESTOP", "CLOSED_LP_DRAIN"}.issubset(exit_keys)
        src_names = {x["source"] for x in ana["by_source"]}
        assert "Velocity Spike" in src_names

        # ---- V4.2 Adversarial Audit Regression Guards (#1-#12) ----

        # Reg #1: Time-separated Anti-Wick SL (sl_min_confirm_sec=6.0 holds 2 fast ticks < 6s apart!)
        a_tw = evaluate_deep_audit(
            _sample_midcap_info(addr="TWK111111111111111111111111111111111111111", sym="TWK", price=0.0010, mc=1_000_000.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        db.upsert_audit(a_tw)
        pt_tw = db.open_paper_trade(a_tw, cfg, live_price=0.0010, live_mc=1_000_000.0, live_liq=110_000.0)
        u_tw1 = db.update_paper_trade_price(pt_tw["id"], pt_tw["sl_price"] * 0.98, 780_000.0, settings=cfg, sl_min_confirm_sec=6.0)
        u_tw2 = db.update_paper_trade_price(pt_tw["id"], pt_tw["sl_price"] * 0.98, 780_000.0, settings=cfg, sl_min_confirm_sec=6.0)
        assert u_tw1["status"] == "OPEN" and u_tw2["status"] == "OPEN"  # Still < 6s elapsed!
        db.close_paper_trade_manual(pt_tw["id"], settings=cfg)

        # Reg #2: Smart Time-Stop closes underwater -14% bag at 13h even with early 1.16x peak, & 36h hard backstop closes +14% dead bag!
        a_uw = evaluate_deep_audit(
            _sample_midcap_info(addr="UWB111111111111111111111111111111111111111", sym="UWB", price=0.0010, mc=1_000_000.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        db.upsert_audit(a_uw)
        pt_uw = db.open_paper_trade(a_uw, cfg, live_price=0.0010, live_mc=1_000_000.0, live_liq=110_000.0)
        with db._conn() as conn:
            conn.execute("UPDATE paper_trades SET entry_ts = ?, peak_mult = 1.16 WHERE id = ?", (now_i - 13 * 3600, pt_uw["id"]))
        u_uw = db.update_paper_trade_price(pt_uw["id"], pt_uw["entry_price"] * 0.86, 860_000.0, live_vol_1h=8_000.0, settings=cfg)
        assert u_uw["status"] == "CLOSED_TIMESTOP"

        a_hb = evaluate_deep_audit(
            _sample_midcap_info(addr="HBS111111111111111111111111111111111111111", sym="HBS", price=0.0010, mc=1_000_000.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        db.upsert_audit(a_hb)
        pt_hb = db.open_paper_trade(a_hb, cfg, live_price=0.0010, live_mc=1_000_000.0, live_liq=110_000.0)
        with db._conn() as conn:
            conn.execute("UPDATE paper_trades SET entry_ts = ? WHERE id = ?", (now_i - 37 * 3600, pt_hb["id"]))
        u_hb = db.update_paper_trade_price(pt_hb["id"], pt_hb["entry_price"] * 1.14, 1_140_000.0, live_vol_1h=20_000.0, settings=cfg)
        assert u_hb["status"] == "CLOSED_TIMESTOP"  # Hard 36h backstop prevents permanent slot lock!

        # Reg #3: No retroactive Soft BEP ambush on open trade with prior peak currently underwater + losing Soft BEP respects Anti-Revenge!
        a_amb = evaluate_deep_audit(
            _sample_midcap_info(addr="AMB111111111111111111111111111111111111111", sym="AMB", price=0.0010, mc=1_000_000.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        db.upsert_audit(a_amb)
        pt_amb = db.open_paper_trade(a_amb, cfg, live_price=0.0010, live_mc=1_000_000.0, live_liq=110_000.0)
        with db._conn() as conn:
            conn.execute("UPDATE paper_trades SET peak_mult = 1.25, soft_bep_hit = 0 WHERE id = ?", (pt_amb["id"],))
        u_amb = db.update_paper_trade_price(pt_amb["id"], pt_amb["entry_price"] * 0.90, 900_000.0, settings=cfg)
        assert u_amb["status"] == "OPEN" and u_amb["soft_bep_hit"] == 0  # Zero ambush!
        db.close_paper_trade_manual(pt_amb["id"], settings=cfg)
        # Losing Soft BEP on a_bep earlier MUST block immediate auto re-entry via Anti-Revenge!
        assert db.open_paper_trade(a_bep, cfg, live_price=0.0010, live_mc=1_000_000.0, live_liq=110_000.0, is_auto=True) is None
        assert "Anti-Revenge" in db.last_paper_error

        # Reg #4: _reversal_scan_tick skips deep 6h/1h crash tokens with ZERO Gecko calls!
        gt_calls = [0]
        def _count_gt(pool, limit=64):
            gt_calls[0] += 1
            return k15_flip
        eng.price_feed.fetch_ohlcv_15m = _count_gt
        a_crash = evaluate_deep_audit(
            _sample_midcap_info(addr="CRS111111111111111111111111111111111111111", sym="CRS", mc=1_200_000.0, vol_1h=30_000.0, vol_5m=3_000.0),
            _sample_sec(), _sample_holders(), cfg, kline_15m_data=_make_candles_15m("down"),
        )
        db.upsert_audit(a_crash)
        w_crash = db.get_audit(a_crash["address"])
        eng.price_feed.prices[a_crash["address"]] = {
            "price": 0.0012, "mc": 1_200_000.0, "vol_1h": 30_000.0, "vol_5m": 3_000.0,
            "chg_6h": -25.0, "chg_1h": -6.0, "pair_address": "POOLCRS11111111111111111111111111111111111", "ts": now_i,
        }
        eng._reversal_scan_tick([w_crash], cfg, set())
        assert gt_calls[0] == 0  # Zero wasted GeckoTerminal calls on still-crashing 6h/1h coin!

        # Reg #5: _source_bucket("dexs:midcap") classifies as "DexScreener Mid-Cap" (not "Mid-Cap Trending"!)
        from db import _source_bucket
        assert _source_bucket("dexs:midcap") == "DexScreener Mid-Cap"
        assert _source_bucket("watchlist:reversal_15m") == "Reversal 15m"

        # Reg #6: Adaptive TP NEVER inflates conservative user TPs, & scales Soft BEP below RES_12H TP1!
        p_cons = build_trade_plan(0.0010, 500_000.0, dict(cfg, tp1_mult=1.25, tp2_mult=1.40, tp3_mult=1.60))
        assert abs(p_cons["tp1_mult"] - 1.25) < 1e-4 and abs(p_cons["tp2_mult"] - 1.40) < 1e-4 and abs(p_cons["tp3_mult"] - 1.60) < 1e-4
        p_res_low = build_trade_plan(0.0010, 1_000_000.0, cfg, kline_15m={"support_12h": 0.00085, "resistance_12h": 0.00121, "trend_12h": "SIDEWAYS"})
        assert p_res_low["tp_source"] == "RES_12H" and p_res_low["soft_bep_trigger_pct"] < (p_res_low["tp1_mult"] - 1.0) * 100.0

        # Reg #9: narrative.py normalizes "$"-prefixed symbols for CT Alpha
        narr_dollar = evaluate_narrative("addrX", "$PEPE", "Pepe", "", "", "PEPE", allow_network=False)
        assert narr_dollar["ct_confluence"] is True

        # Reg #10: Equal-Risk floor-cap with 3-decimal gas_fee ($0.354) NEVER rounds up past avail_cash!
        db_cash = RadarDB(os.path.join(tmp, "cash_floor.db"))
        cfg_cash = dict(cfg, paper_starting_budget=40.0, scout_size_usd=35.0, gas_fee_usd=0.354)
        a_cf = evaluate_deep_audit(
            _sample_midcap_info(addr="CFL111111111111111111111111111111111111111", sym="CFL", price=0.0010, mc=1_000_000.0),
            _sample_sec(), _sample_holders(), cfg_cash,
            kline_15m_data=[{"ts": float(now_i - i * 900), "open": 0.00095, "high": 0.00125, "low": 0.00092, "close": 0.0010, "volume": 10000.0} for i in range(48, 0, -1)],
        )
        db_cash.upsert_audit(a_cf)
        pt_cf = db_cash.open_paper_trade(a_cf, cfg_cash, live_price=0.0010, live_mc=1_000_000.0, live_liq=110_000.0)
        assert pt_cf is not None and pt_cf["initial_usd"] == 39.64

        # Reg #11: TP1 hit lifts sl_price in SQLite to V4.3 Net BEP (+3%, >= 1.03x)
        u_tp1_sl = db_cash.update_paper_trade_price(pt_cf["id"], pt_cf["tp1_price"] * 1.01, 1_500_000.0, settings=cfg_cash)
        assert u_tp1_sl["tp1_hit"] == 1 and u_tp1_sl["sl_price"] >= pt_cf["entry_price"] * 1.029 - 1e-9

    print("[TEST 8] V4.2 Exit Intelligence, 2-Tick SL, Equal-Risk, Smart Retention, Reversal 15m, CT Pin, Analytics & 12 Audit Regressions PASSED")


def test_v42_full_audit_20_regressions() -> None:
    import types
    import live_prices
    import narrative
    import solana_rpc
    from auditor import _parse_candles

    cfg = dict(DEFAULT_SETTINGS)
    now_i = int(time.time())

    # 1. Auditor guards: tight sl_pct=10% NOT widened to 15%, fail-closed sec dict, empty sell_amount_percentage, non-positive OHLC, tax 0% check, holders_missing +8 guard
    plan_tight = build_trade_plan(
        0.00105, 1_050_000.0, dict(cfg, sl_pct=10.0, min_sl_pct=15.0, max_sl_pct=24.0),
        kline_15m={"support_12h": 0.00100, "resistance_12h": 0.00160, "trend_12h": "SIDEWAYS"},
    )
    assert abs(plan_tight["sl_pct"] - 10.0) < 0.05, f"Tight user sl_pct=10% must not widen to 15%, got {plan_tight['sl_pct']}"

    a_bad_sec = evaluate_deep_audit(_sample_midcap_info(), {"foo": "bar"}, _sample_holders(), cfg)
    assert a_bad_sec["verdict"] == "WATCHLIST" and a_bad_sec["hold_tag"] == "DATA KURANG"

    # Non-vacuous empty sell_amount_percentage on a real non-CEX holder with active sell volume (not MEXC index 1!)
    h_emp = _sample_holders()
    non_cex_h = next(r for r in h_emp["list"] if r.get("addr_type") == 1 and not r.get("exchange"))
    non_cex_h["sell_amount_percentage"] = ""
    non_cex_h["buy_volume_cur"] = 5000.0
    non_cex_h["sell_volume_cur"] = 1000.0
    a_emp = evaluate_deep_audit(_sample_midcap_info(), _sample_sec(), h_emp, cfg)
    assert a_emp["verdict"] == "SCOUT_PASS"
    assert a_emp["detail"]["holders_forensics"]["distributors_cnt"] == 0

    sec_tax = dict(_sample_sec(), buy_tax=0.02, sell_tax=0.0)
    a_tax = evaluate_deep_audit(_sample_midcap_info(), sec_tax, _sample_holders(), cfg)
    assert not any("tax 0%" in p for p in a_tax["detail"]["positives"])

    a_with_hold = evaluate_deep_audit(_sample_midcap_info(), _sample_sec(), _sample_holders(), cfg)
    a_no_hold = evaluate_deep_audit(_sample_midcap_info(), _sample_sec(), None, cfg)
    assert a_with_hold["safety_score"] == 100 and a_no_hold["safety_score"] == 68, (
        f"Missing holders must lose both -25 penalty and +8 transfer-in bonus (expected 68, got {a_no_hold['safety_score']})"
    )

    good_bars = _parse_candles([
        {"time": now_i - 900, "open": 0.0, "high": 1.0, "low": 0.5, "close": 0.8, "volume": 100},
        {"time": now_i - 600, "open": 1.0, "high": 1.2, "low": -0.1, "close": 1.1, "volume": 100},
        {"time": now_i - 300, "open": 1.0, "high": 1.2, "low": 0.9, "close": 1.1, "volume": 100},
    ])
    assert len(good_bars) == 1 and good_bars[0]["open"] == 1.0

    # Overextended token with min_vol_5m=500 stays ARMED (never leaks straight to ENTRY_TRIGGERED)
    k15_ext = [{"ts": float(now_i - i * 900), "open": 0.0010, "high": 0.0014, "low": 0.00095, "close": 0.00135, "volume": 8000.0} for i in range(48, 0, -1)]
    info_ext = _sample_midcap_info(addr="OVX111111111111111111111111111111111111111", sym="OVX", price=0.00145, mc=1_450_000.0, vol_5m=4_000.0)
    a_ovx = evaluate_deep_audit(info_ext, _sample_sec(), _sample_holders(), dict(cfg, min_vol_5m=500.0, sniper_wait_trigger=True), kline_15m_data=k15_ext)
    assert a_ovx["detail"]["overextended_guard"] is True and a_ovx["entry_stage"] == "ARMED"

    # 2. GmgnClient exit-0 non-429 JSON error NOT cached + bracketed stdout JSON extraction
    gc = GmgnClient(max_calls_per_min=10, priority_extra=4)
    fake_err = types.SimpleNamespace(returncode=0, stdout='[warn] {"code": 500, "error": "INTERNAL", "msg": "oops"}', stderr="")
    orig_sub = __import__("gmgn_client").subprocess.run
    try:
        __import__("gmgn_client").subprocess.run = lambda *a, **kw: fake_err
        res_err = gc._run(["token", "info", "ERR1"], cache_ttl=60, priority=True)
        assert res_err is None and len(gc._cache) == 0
        fake_ok = types.SimpleNamespace(returncode=0, stdout='[info] prefix {"code": 0, "data": {"symbol": "OK"}}', stderr="")
        __import__("gmgn_client").subprocess.run = lambda *a, **kw: fake_ok
        res_ok = gc._run(["token", "info", "OK1"], cache_ttl=60, priority=True)
        assert isinstance(res_ok, dict) and (res_ok.get("data") or {}).get("symbol") == "OK" and len(gc._cache) == 1
    finally:
        __import__("gmgn_client").subprocess.run = orig_sub

    # 3. narrative.py SSRF private IP pin block + "coming soon" not PARKED; solana_rpc.py private IP & non-mint guard
    assert narrative._resolve_public_ip("127.0.0.1") is None
    assert narrative._resolve_public_ip("169.254.169.254") is None
    assert "coming soon" not in narrative._PARKED_SIGNATURES
    rpc_chk = solana_rpc.SolanaRpcPreChecker()
    assert rpc_chk.status("http://127.0.0.1:8899")["configured"] is False
    assert rpc_chk.status("https://169.254.169.254")["configured"] is False
    parsed_non_mint = solana_rpc.parse_mint_account_info({
        "result": {"value": {"data": {"parsed": {"type": "account", "info": {"mintAuthority": None, "freezeAuthority": None, "decimals": 6}}}}}
    })
    assert parsed_non_mint.get("ok") is False

    # 4. live_prices quote-token filter & OHLCV transient cache preservation
    pf = live_prices.LivePriceFeed()
    orig_get_st = live_prices._get_json_status
    try:
        target_ca = "TGT111111111111111111111111111111111111111"
        other_ca = "OTH111111111111111111111111111111111111111"
        def _fake_get_st(url, timeout=7):
            if "dexscreener.com" in url:
                return ([
                    {"chainId": "solana", "baseToken": {"address": other_ca}, "quoteToken": {"address": target_ca}, "priceUsd": "999", "liquidity": {"usd": 500000}},
                    {"chainId": "solana", "baseToken": {"address": target_ca}, "quoteToken": {"address": "So111"}, "priceUsd": "0.002", "liquidity": {"usd": 80000}, "marketCap": 2000000, "pairAddress": "PAIR1"},
                ], 200)
            return ({}, 200)
        live_prices._get_json_status = _fake_get_st
        got_batch = pf.fetch_batch([target_ca], force_dexs=True)
        assert target_ca in got_batch and other_ca not in got_batch and abs(got_batch[target_ca]["price"] - 0.002) < 1e-9

        # Preserve cached OHLCV when GeckoTerminal transiently returns None (5xx/timeout)
        pool_x = "PXX111111111111111111111111111111111111111"
        pf._ohlcv_cache[f"{pool_x}:15m:64"] = (time.monotonic() - 999.0, 45.0, [{"ts": float(now_i - 900), "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.05, "volume": 500.0}])
        live_prices._get_json_status = lambda url, timeout=7: (None, 502)
        kept_bars = pf.fetch_ohlcv_15m(pool_x, limit=64)
        assert len(kept_bars) == 1 and kept_bars[0]["close"] == 1.05
    finally:
        live_prices._get_json_status = orig_get_st

    # 5. DB & Engine regressions: archived guard, CAS disarm, ENTERED signal_price & peak_mult, LP=0.0 rug, watch-lite preservation, CEX top10_stat cap, watchlist hard TTL, reversal rotation, manual re-audit free_fallback + REJECTED expire
    with tempfile.TemporaryDirectory() as tmp:
        db = RadarDB(os.path.join(tmp, "v42_20reg.db"))
        # _source_bucket precedence
        from db import _source_bucket
        assert _source_bucket("kol_buy:6h_hot") == "KOL Track"
        assert _source_bucket("smartmoney:midcap") == "Smart Money"

        # Archived guard: upsert_audit returns is_new_pass=False, promote_armed_to_triggered returns None, cleanup_old_records prunes >72h archived
        a_arc = evaluate_deep_audit(
            _sample_midcap_info(addr="ARC111111111111111111111111111111111111111", sym="ARC"),
            _sample_sec(), _sample_holders(), cfg,
        )
        a_arc["entry_stage"] = "ARMED"
        db.upsert_audit(a_arc)
        db.set_archived(a_arc["address"], True)
        assert db.promote_armed_to_triggered(a_arc["address"], 0.001, 1_000_000.0, "test", settings=cfg) is None
        a_arc_pass = dict(a_arc, entry_stage="ENTRY_TRIGGERED")
        assert db.upsert_audit(a_arc_pass) is False  # Archived row MUST NOT fire new-pass alert/auto-paper!
        with db._conn() as conn:
            conn.execute("UPDATE audits SET updated_ts = ? WHERE address = ?", (now_i - 80 * 3600, a_arc["address"]))
        assert db.cleanup_old_records()["deleted_expired"] >= 1
        assert db.get_audit(a_arc["address"]) is None

        # CAS guard on disarm_audit: does NOT clobber ENTRY_TRIGGERED
        a_cas = evaluate_deep_audit(
            _sample_midcap_info(addr="CAS111111111111111111111111111111111111111", sym="CAS"),
            _sample_sec(), _sample_holders(), cfg,
        )
        db.upsert_audit(a_cas)  # ENTRY_TRIGGERED
        assert db.disarm_audit(a_cas["address"], "stale") is None
        assert db.get_audit(a_cas["address"])["verdict"] == "SCOUT_PASS"

        # ENTERED re-audit preserves signal_price; update_paper_trade_price computes audit peak_mult from signal_price; post-TP1 exit respects Soft BEP 0.97
        a_ent = evaluate_deep_audit(
            _sample_midcap_info(addr="ENT111111111111111111111111111111111111111", sym="ENT", price=0.0010, mc=1_000_000.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        db.upsert_audit(a_ent)
        pt_ent = db.open_paper_trade(a_ent, cfg, live_price=0.0010, live_mc=1_000_000.0, live_liq=110_000.0)
        assert pt_ent is not None
        a_ent_re = dict(a_ent, price=0.0015, signal_price=0.0015, verdict="ENTERED")
        db.upsert_audit(a_ent_re)
        assert abs(db.get_audit(a_ent["address"])["signal_price"] - 0.0010) < 1e-9
        u_ent_tp1 = db.update_paper_trade_price(pt_ent["id"], pt_ent["tp1_price"] * 1.05, 1_500_000.0, settings=cfg)
        assert u_ent_tp1["tp1_hit"] == 1
        # Audit peak_mult should reflect signal_price (0.0010 -> > 1.45x)
        assert db.get_audit(a_ent["address"])["peak_mult"] >= 1.45
        # Non-vacuous Soft BEP (0.97) vs lower post-TP1 floor (0.96): raise sl_price to 0.97 BEFORE TP1 and verify TP1 preserves max(0.97, 0.96)!
        ca_sbf = "SBF111111111111111111111111111111111111111"
        a_sbf = evaluate_deep_audit(
            _sample_midcap_info(addr=ca_sbf, sym="SBF", price=0.0010, mc=1_000_000.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        db.upsert_audit(a_sbf)
        pt_sbf = db.open_paper_trade(a_sbf, dict(cfg, max_open_paper=10), live_price=0.0010, live_mc=1_000_000.0, live_liq=110_000.0)
        assert pt_sbf is not None
        # Trigger Soft BEP (+20% -> sl_price = entry * 0.97) BEFORE TP1 (+40%)
        u_sb = db.update_paper_trade_price(pt_sbf["id"], pt_sbf["entry_price"] * 1.22, 1_220_000.0, settings=dict(cfg, soft_bep_trigger_pct=20.0))
        assert u_sb is not None and abs(u_sb["sl_price"] - pt_sbf["entry_price"] * 0.97) < 1e-12
        # Hit TP1 with post_tp1_bep_pct=-4.0 (0.96 floor) -> MUST keep 0.97 (NOT lower SL to 0.96!)
        cfg_f96 = dict(cfg, post_tp1_bep_pct=-4.0)
        u_sbf_tp1 = db.update_paper_trade_price(pt_sbf["id"], pt_sbf["tp1_price"] * 1.05, 1_500_000.0, settings=cfg_f96)
        assert u_sbf_tp1 is not None and u_sbf_tp1["tp1_hit"] == 1
        assert abs(u_sbf_tp1["sl_price"] - pt_sbf["entry_price"] * 0.97) < 1e-12, f"TP1 lowered Soft BEP SL: {u_sbf_tp1['sl_price']}"
        u_b1 = db.update_paper_trade_price(pt_sbf["id"], pt_sbf["entry_price"] * 0.965, 965_000.0, settings=cfg_f96)
        assert u_b1 is not None and u_b1["status"] == "CLOSED_BEP"
        db.close_paper_trade_manual(pt_ent["id"], settings=cfg)

        # RadarEngine checks
        eng = RadarEngine(db, GmgnClient(max_calls_per_min=10, priority_extra=4))
        eng._peak_cache["X"] = 2.0
        g0 = eng._peak_gen.get("X", 0)
        eng.clear_peak_cache("X")
        assert "X" not in eng._peak_cache and eng._peak_gen.get("X", 0) == g0 + 1

        # Anti-zombie hard Watchlist TTL expires unpriced stale watchlist (>3h)
        a_zmb = evaluate_deep_audit(
            _sample_midcap_info(addr="ZMB111111111111111111111111111111111111111", sym="ZMB", vol_1h=30_000.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        a_zmb["verdict"] = "WATCHLIST"
        db.upsert_audit(a_zmb)
        with db._conn() as conn:
            conn.execute("UPDATE audits SET updated_ts = ? WHERE address = ?", (now_i - 4 * 3600, a_zmb["address"]))
        w_zmb = db.get_audit(a_zmb["address"])
        eng._lifecycle_tick([w_zmb], [], [], {}, cfg, armed_list=[])
        assert db.get_audit(a_zmb["address"])["verdict"] == "EXPIRED"

        # Reversal scan fair rotation past token #6
        k15_down = _make_candles_15m("down")
        checked_pools = []
        eng.price_feed.fetch_ohlcv_15m = lambda pool, limit=64: (checked_pools.append(pool) or k15_down)
        watch_8 = []
        for idx in range(8):
            ca_i = f"ROT{idx + 1}11111111111111111111111111111111111111"
            watch_8.append({
                "address": ca_i, "symbol": f"ROT{idx + 1}", "verdict": "WATCHLIST",
                "hold_tag": "DOWNTREND", "score": 70 - idx, "holders": 1200, "smart_wallets": 20,
                "vol_1h": 30_000.0, "vol_5m": 3_000.0, "liquidity": 120_000.0, "pair_address": f"POOLROT{idx}",
                "detail": {"hold_tag": "DOWNTREND", "trend_12h": "DOWNTREND", "pool_address": f"POOLROT{idx}"},
            })
            eng.price_feed.prices[ca_i] = {
                "price": 0.001, "mc": 1_000_000.0, "liquidity": 120_000.0, "vol_1h": 30_000.0, "vol_5m": 3_000.0,
                "chg_6h": -5.0, "chg_1h": 1.0, "pair_address": f"POOLROT{idx}", "ts": now_i,
            }
        eng._reversal_scan_tick(watch_8, cfg, set())
        assert len(checked_pools) == 6
        eng._reversal_scan_tick(watch_8, cfg, set())
        assert "POOLROT6" in checked_pools and "POOLROT7" in checked_pools

        # LP = 0.0 rug pull MUST NOT be masked by GMGN info liquidity in _run_auto_audit, AND existing full WATCHLIST forensics MUST NOT be overwritten by watch-lite!
        a_full_w = evaluate_deep_audit(
            _sample_midcap_info(addr="WFL111111111111111111111111111111111111111", sym="WFL", mc=1_000_000.0, vol_1h=10_000.0, vol_5m=300.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        assert a_full_w["verdict"] == "WATCHLIST" and not a_full_w["detail"].get("deferred_security")
        db.upsert_audit(a_full_w)
        eng.client.token_info = lambda addr, **kw: _sample_midcap_info(addr=addr, sym="WFL", mc=1_000_000.0, liq=120_000.0, vol_1h=10_000.0, vol_5m=200.0)
        eng.client.token_security = lambda addr, **kw: _sample_sec()
        eng.client.token_holders = lambda addr, **kw: _sample_holders()
        eng.price_feed.prices[a_full_w["address"]] = {"price": 0.001, "mc": 1_000_000.0, "liquidity": 0.0, "vol_1h": 10_000.0, "vol_5m": 200.0, "ts": now_i}
        eng._run_auto_audit(a_full_w["address"], "test:rug", cfg)
        # Because live LP=0.0 < min_liquidity ($30K), it must be rejected/expired and NOT keep stale $120K LP!
        assert db.get_audit(a_full_w["address"])["verdict"] == "EXPIRED"

        # Now test watch-lite preservation when LP is healthy
        a_full_w2 = evaluate_deep_audit(
            _sample_midcap_info(addr="WF211111111111111111111111111111111111111", sym="WF2", mc=1_000_000.0, vol_1h=10_000.0, vol_5m=300.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        db.upsert_audit(a_full_w2)
        eng.price_feed.prices[a_full_w2["address"]] = {"price": 0.001, "mc": 1_000_000.0, "liquidity": 110_000.0, "vol_1h": 10_000.0, "vol_5m": 200.0, "ts": now_i}
        eng._run_auto_audit(a_full_w2["address"], "test:lite", cfg)
        kept_w2 = db.get_audit(a_full_w2["address"])
        assert kept_w2["verdict"] == "WATCHLIST" and kept_w2["detail"].get("deferred_security") is not True

        # manual_audit: REJECTED expires stale DB SCOUT_PASS; free_fallback re-audit with in_range persists to DB
        a_man_st = evaluate_deep_audit(
            _sample_midcap_info(addr="MNR111111111111111111111111111111111111111", sym="MNR"),
            _sample_sec(), _sample_holders(), cfg,
        )
        db.upsert_audit(a_man_st)
        eng.client.token_info = lambda addr, **kw: _sample_midcap_info(addr=addr, sym="MNR", mc=1_000_000.0, liq=120_000.0)
        eng.client.token_security = lambda addr, **kw: dict(_sample_sec(), is_show_alert=True)
        res_man_rej = eng.manual_audit(a_man_st["address"], source_tag="re_audit")
        assert res_man_rej["ok"] and res_man_rej["audit"]["verdict"] == "REJECTED"
        assert db.get_audit(a_man_st["address"])["verdict"] == "EXPIRED"
        assert eng.get_any_audit(a_man_st["address"])["verdict"] == "REJECTED"

        # Re-Audit on a prior free_fallback preview (existing_db=None, in_range=True) persists cleanly into SQLite!
        fb_ca = "FBR111111111111111111111111111111111111111"
        eng.client.token_info = lambda addr, **kw: _sample_midcap_info(addr=addr, sym="FBR", mc=900_000.0, liq=90_000.0)
        eng.client.token_security = lambda addr, **kw: _sample_sec()
        eng.client.token_holders = lambda addr, **kw: _sample_holders()
        res_fb = eng.manual_audit(fb_ca, source_tag="re_audit")
        assert res_fb["ok"] and res_fb.get("in_range") is True and db.get_audit(fb_ca) is not None

        # 6. Server CSRF Origin: null rejection & Basic Auth missing-header 401 does NOT lock out IP
        import threading as _th
        import server as srv
        fake_srv = types.SimpleNamespace(
            auth_user="admin", auth_pass="secret", _auth_lock=_th.Lock(), _auth_fails={}
        )
        class _DummyH:
            def __init__(self, headers, client_ip="127.0.0.1"):
                self.headers = headers
                self.client_address = (client_ip, 12345)
                self.server = fake_srv
                self.sent = []
            def send_response(self, c): self.sent.append(("code", c))
            def send_header(self, k, v): self.sent.append((k, v))
            def end_headers(self): pass
            def _safe_write(self, raw): return True
            def _send_json(self, data, status=200): self.sent.append(("json", status, data))
        assert srv.RadarHandler._check_csrf(_DummyH({"Content-Type": "application/json", "Origin": "null", "Host": "127.0.0.1:8787"})) is False
        assert srv.RadarHandler._check_csrf(_DummyH({"Content-Type": "application/json", "Origin": "http://127.0.0.1:8787", "Host": "127.0.0.1:8787"})) is True
        for _ in range(15):
            dh = _DummyH({}, client_ip="10.0.0.9")
            assert srv.RadarHandler._check_auth(dh) is False
            assert ("code", 401) in dh.sent and not any(x[0] == "json" and x[1] == 429 for x in dh.sent)
        assert "10.0.0.9" not in fake_srv._auth_fails

        # 7. Post-Re-Audit regression checks: CEX Stage-1 top10=42%, fail_closed flag under DOWNTREND, restore_token clears _manual_cache REJECTED, archived skip in _run_auto_audit, monotonic boot-time enqueue
        from auditor import quick_screen_candidate
        ok_cex1, _ = quick_screen_candidate({"mc": 1_200_000.0, "liq": 150_000.0, "holders": 1200, "bundler": 5.0, "top10": 42.0, "dev_hold": 0.5, "vol_1h": 30_000.0}, cfg)
        assert ok_cex1 is True, "Stage-1 quick_screen_candidate must allow 42% raw top10 (CEX/LP included)"

        a_fc_dt = evaluate_deep_audit(_sample_midcap_info(addr="FCD111111111111111111111111111111111111111", sym="FCD"), None, None, cfg, kline_15m_data=_make_candles_15m("down"))
        assert a_fc_dt["hold_tag"] == "DOWNTREND" and a_fc_dt["detail"]["fail_closed"] is True

        # restore_token clears stale _manual_cache REJECTED so get_any_audit returns restored WATCHLIST
        res_rest = eng.restore_token(a_man_st["address"])
        assert res_rest["ok"] and eng.get_any_audit(a_man_st["address"])["verdict"] == "WATCHLIST"

        # _run_auto_audit skips archived=1 without calling token_info
        a_sk = evaluate_deep_audit(_sample_midcap_info(addr="SKA111111111111111111111111111111111111111", sym="SKA"), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(a_sk)
        db.set_archived(a_sk["address"], True)
        called_sk = [0]
        eng.client.token_info = lambda addr, **kw: (called_sk.__setitem__(0, called_sk[0] + 1) or _sample_midcap_info(addr=addr))
        eng._run_auto_audit(a_sk["address"], "test:arch", cfg)
        assert called_sk[0] == 0

        # Fresh OS/VPS boot (monotonic = 30s): _enqueue_candidate MUST NOT wait 480s!
        import radar_engine as _re_mod
        orig_mono = _re_mod.time.monotonic
        try:
            _re_mod.time.monotonic = lambda: 30.0
            enq_ok = eng._enqueue_candidate("BQT111111111111111111111111111111111111111", "trending:6h:midcap", None, cfg)
            assert enq_ok is True
        finally:
            _re_mod.time.monotonic = orig_mono

        # 8. VPS-Soak Bugfixes (#1 BEATCAT MC/LP/-45% disarm & open_paper_trade guard, #2 12h Anti-Revenge sync, #3 1800s/3600s GMGN reject cooldown)
        a_bc = evaluate_deep_audit(
            _sample_midcap_info(addr="BTC111111111111111111111111111111111111111", sym="BTC", price=0.0010, mc=1_000_000.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        a_bc["detail"] = dict(a_bc["detail"], overextended_guard=True)
        # Crash below mc_min * 0.90 ($225K) -> DISARM
        act_bc_mc, _ = evaluate_sniper_trigger(a_bc, 0.000114, 113_862.0, 26_674.0, 1.0, 5, 2, 3000.0, [], cfg, kline_15m={"support_12h": 0.00008})
        assert act_bc_mc == "DISARM"
        # Crash >= -45% while overextended even if MC stays >= $225K -> DISARM
        act_bc_dd, _ = evaluate_sniper_trigger(a_bc, 0.00050, 500_000.0, 80_000.0, 1.0, 5, 2, 3000.0, [], cfg, kline_15m={"support_12h": 0.00040})
        assert act_bc_dd == "DISARM"
        # Tightened LP floor < min_liquidity * 0.85 ($25.5K) -> DISARM
        act_bc_lp, _ = evaluate_sniper_trigger(a_bc, 0.00095, 950_000.0, 25_000.0, 1.0, 5, 2, 3000.0, [], cfg, kline_15m={"support_12h": 0.00080})
        assert act_bc_lp == "DISARM"

        # open_paper_trade blocks BEATCAT-style sub-MC & sub-LP entries
        assert db.open_paper_trade(a_bc, cfg, live_price=0.000114, live_mc=113_862.0, live_liq=26_674.0, is_auto=True) is None
        assert "Mid-Cap" in db.last_paper_error
        assert db.open_paper_trade(a_bc, cfg, live_price=0.00095, live_mc=950_000.0, live_liq=25_000.0, is_auto=True) is None
        assert "LP live" in db.last_paper_error

        # Anti-Revenge 12h (43200s): closed 3h ago MUST NOT re-enter _run_auto_audit!
        a_rev = evaluate_deep_audit(_sample_midcap_info(addr="RVG111111111111111111111111111111111111111", sym="RVG"), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(a_rev)
        pt_rev = db.open_paper_trade(a_rev, cfg, live_price=0.0010, live_mc=1_000_000.0, live_liq=110_000.0)
        assert pt_rev is not None
        with db._lock, db._conn() as conn:
            conn.execute("UPDATE paper_trades SET status='CLOSED_SL', close_ts=?, realized_usd=25.0 WHERE id=?", (int(time.time()) - 10800, pt_rev["id"]))
        rev_calls = [0]
        eng.client.token_info = lambda addr, **kw: (rev_calls.__setitem__(0, rev_calls[0] + 1) or _sample_midcap_info(addr=addr, sym="RVG"))
        eng._run_auto_audit(a_rev["address"], "trending:6h:midcap", cfg)
        assert rev_calls[0] == 0

        # Extended GMGN cooldown: structural hard reject (3600s) & dead 1h vol (1800s) block re-enqueue at +1000s
        ca_mass = "MAS111111111111111111111111111111111111111"
        ca_dvol = "DVL111111111111111111111111111111111111111"
        def _mock_cd_info(addr: str, **kw: Any) -> dict:
            if addr == ca_mass:
                d = _sample_midcap_info(addr=addr, sym="MAS", holders=900, liq=60_000.0)
                d.setdefault("stat", {})["creator_created_count"] = 60
                return d
            return _sample_midcap_info(addr=addr, sym="DVL", vol_1h=500.0, vol_5m=0.0)
        eng.client.token_info = _mock_cd_info
        t_base = 5000.0
        _re_mod.time.monotonic = lambda: t_base
        try:
            eng._run_auto_audit(ca_mass, "trending:6h:midcap", cfg)
            eng._run_auto_audit(ca_dvol, "trending:6h:midcap", cfg)
            t_later = t_base + 1000.0
            _re_mod.time.monotonic = lambda: t_later
            assert eng._enqueue_candidate(ca_mass, "trending:6h:midcap", None, cfg) is False
            assert eng._enqueue_candidate(ca_dvol, "trending:6h:midcap", None, cfg) is False
            t_mid = t_base + 2000.0
            _re_mod.time.monotonic = lambda: t_mid
            assert eng._enqueue_candidate(ca_dvol, "trending:6h:midcap", None, cfg) is True
            assert eng._enqueue_candidate(ca_mass, "trending:6h:midcap", None, cfg) is False
        finally:
            _re_mod.time.monotonic = orig_mono

    print("[TEST 9] V4.2 Full 20-Item Audit + Re-Audit Regression Suite PASSED")


def test_v43_exit_slippage_equity_and_timeline() -> None:
    from db import compute_effective_slippage

    # 1. Dynamic Slippage model (LP impact + thin-LP spread + panic SL / LP-Drain vs flat)
    s_flat = compute_effective_slippage(1.5, 35.0, 30_000.0, dynamic=False, is_panic=True)
    assert abs(s_flat - 0.015) < 1e-9
    s_deep = compute_effective_slippage(1.5, 35.0, 200_000.0, dynamic=True)
    s_thin = compute_effective_slippage(1.5, 35.0, 30_000.0, dynamic=True)
    s_sl = compute_effective_slippage(1.5, 35.0, 30_000.0, dynamic=True, is_panic=True)
    s_lpd = compute_effective_slippage(1.5, 35.0, 15_000.0, dynamic=True, is_panic=True, is_lp_drain=True)
    assert 0.015 < s_deep < s_thin < s_sl < s_lpd <= 0.25

    with tempfile.TemporaryDirectory() as tmp:
        db = RadarDB(os.path.join(tmp, "v43.db"))
        cfg = db.get_settings()

        # 2. CONCENTRIC scenario: TP1 (1.40x) moves SL to +3% Net BEP (1.03x); reaching 1.68x arms Post-TP1 Trailing (-16% -> ~1.41x)!
        a_c = evaluate_deep_audit(
            _sample_midcap_info(addr="CNC111111111111111111111111111111111111111", sym="CONC", price=0.0010, mc=350_000.0, liq=40_000.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        db.upsert_audit(a_c)
        pt_c = db.open_paper_trade(a_c, cfg, live_price=0.0010, live_mc=350_000.0, live_liq=40_000.0)
        assert pt_c is not None
        assert len(pt_c["events_log"]) == 1 and pt_c["events_log"][0]["type"] == "ENTRY"
        # Hit TP1 at 1.42x -> SL MUST lift to >= entry_p * 1.03 (+3% Net BEP)
        u_tp1 = db.update_paper_trade_price(pt_c["id"], pt_c["entry_price"] * 1.42, 497_000.0, live_liq=55_000.0, settings=cfg)
        assert u_tp1["tp1_hit"] == 1 and u_tp1["trailing_stop_price"] == 0.0
        assert abs(u_tp1["sl_price"] - pt_c["entry_price"] * 1.03) < 1e-9
        # Push to 1.56x -> Post-TP1 Trailing arms!
        u_arm = db.update_paper_trade_price(pt_c["id"], pt_c["entry_price"] * 1.56, 546_000.0, live_liq=60_000.0, settings=cfg)
        assert u_arm["status"] == "OPEN" and u_arm["trailing_stop_price"] > pt_c["entry_price"] * 1.30
        assert any("Trailing pasca-TP1" in e for e in u_arm["events"])
        # Push to 1.68x -> Trailing ratchets up to 1.68 * 0.84 = 1.4112x!
        u_pk = db.update_paper_trade_price(pt_c["id"], pt_c["entry_price"] * 1.68, 588_000.0, live_liq=65_000.0, settings=cfg)
        assert u_pk["status"] == "OPEN" and abs(u_pk["trailing_stop_price"] - pt_c["entry_price"] * 1.68 * 0.84) < 1e-8
        # Pull back to 1.40x (<= 1.4112x) -> closes CLOSED_TRAILING instead of dropping to 0.95x!
        u_ex = db.update_paper_trade_price(pt_c["id"], pt_c["entry_price"] * 1.40, 490_000.0, live_liq=55_000.0, settings=cfg)
        assert u_ex["status"] == "CLOSED_TRAILING" and "pasca-TP1" in (u_ex["close_reason"] or "")
        ev_types = [e["type"] for e in u_ex["events_log"]]
        assert ev_types == ["ENTRY", "TP1", "POST_TP1_TRL", "EXIT"], f"Unexpected timeline: {ev_types}"

        # 3. Post-TP1 Net BEP (+3%) exit when price NEVER reached 1.55x (e.g., hacked 1.46x -> 1.02x!)
        a_h = evaluate_deep_audit(
            _sample_midcap_info(addr="HCK111111111111111111111111111111111111111", sym="HCK", price=0.0010, mc=350_000.0, liq=45_000.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        db.upsert_audit(a_h)
        pt_h = db.open_paper_trade(a_h, cfg, live_price=0.0010, live_mc=350_000.0, live_liq=45_000.0)
        db.update_paper_trade_price(pt_h["id"], pt_h["entry_price"] * 1.46, 511_000.0, live_liq=50_000.0, settings=cfg)
        u_h_bep = db.update_paper_trade_price(pt_h["id"], pt_h["entry_price"] * 1.02, 357_000.0, live_liq=45_000.0, settings=cfg)
        assert u_h_bep["status"] == "CLOSED_BEP" and "BEP bersih" in (u_h_bep["close_reason"] or "")

        # 4. Anti-ambush guard on Post-TP1 Trailing: legacy trade with peak_mult=1.65 but current live=1.25 MUST NOT retroactively arm & close!
        a_leg = evaluate_deep_audit(
            _sample_midcap_info(addr="LEG111111111111111111111111111111111111111", sym="LEG", price=0.0010, mc=500_000.0, liq=60_000.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        db.upsert_audit(a_leg)
        pt_leg = db.open_paper_trade(a_leg, cfg, live_price=0.0010, live_mc=500_000.0, live_liq=60_000.0)
        with db._conn() as conn:
            conn.execute(
                "UPDATE paper_trades SET tp1_hit=1, remaining_frac=0.5, peak_mult=1.65, peak_price=?, sl_price=?, trailing_stop_price=0.0, events_json='[]' WHERE id=?",
                (pt_leg["entry_price"] * 1.65, pt_leg["entry_price"] * 0.96, pt_leg["id"]),
            )
        u_leg = db.update_paper_trade_price(pt_leg["id"], pt_leg["entry_price"] * 1.25, 625_000.0, live_liq=60_000.0, settings=cfg)
        assert u_leg["status"] == "OPEN" and u_leg["trailing_stop_price"] == 0.0
        db.close_paper_trade_manual(pt_leg["id"], settings=cfg, live_liq=60_000.0)

        # 5. Paper Summary V4.3: Profit Factor, Max Drawdown, Avg Win/Loss, Expectancy, Equity Curve & Live Readiness
        s_soak = db.paper_summary(cfg)
        assert s_soak["closed_count"] == 3 and s_soak["wins"] >= 2
        assert s_soak["profit_factor"] is not None
        assert len(s_soak["equity_curve"]) == 4  # START + 3 closed
        assert s_soak["live_readiness"]["status"] == "SOAK_TEST"

        # Simulate 30 closed trades (20W / 10L, PF >= 1.4, Max DD <= 25%) -> READY!
        syn_trades = []
        now_i = int(time.time())
        for i in range(30):
            is_win = (i % 3) != 2  # 20 wins, 10 losses
            realized = 48.0 if is_win else 27.0
            syn_trades.append({
                "id": i + 1, "symbol": f"T{i}", "status": "CLOSED_TRAILING" if is_win else "CLOSED_SL",
                "entry_ts": now_i - (35 - i) * 3600, "close_ts": now_i - (34 - i) * 3600,
                "entry_price": 0.001, "current_price": 0.001, "peak_mult": 1.6 if is_win else 1.02,
                "initial_usd": 35.0, "remaining_frac": 0.0, "realized_usd": realized, "fee_usd": 0.70,
            })
        s_ready = db.paper_summary(cfg, trades=syn_trades)
        assert s_ready["live_readiness"]["status"] == "READY"
        assert s_ready["profit_factor"] >= 1.4 and s_ready["max_drawdown_pct"] <= 25.0
        assert s_ready["expectancy_usd"] > 0 and s_ready["avg_win_usd"] > s_ready["avg_loss_usd"]
        assert len(s_ready["equity_curve"]) == 31

        # Simulate 30 losing trades -> NEEDS_TUNE!
        bad_trades = [dict(x, realized_usd=22.0, status="CLOSED_SL") for x in syn_trades]
        s_bad = db.paper_summary(cfg, trades=bad_trades)
        assert s_bad["live_readiness"]["status"] == "NEEDS_TUNE" and s_bad["max_drawdown_pct"] > 25.0

        # ---- V4.3 Adversarial Audit Regression Guards (#1-#9) ----
        # Reg #1: 2-Tick Retroactive Ambush fix — legacy trade with peak=1.90x currently at 1.56x arms at 1.31x; Tick 2 green 1.58x MUST NOT jump to 1.90*0.84 and close!
        a_r1 = evaluate_deep_audit(_sample_midcap_info(addr="RR1111111111111111111111111111111111111111", sym="RR1", price=0.0010, mc=500_000.0, liq=60_000.0), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(a_r1)
        pt_r1 = db.open_paper_trade(a_r1, cfg, live_price=0.0010, live_mc=500_000.0, live_liq=60_000.0)
        with db._conn() as conn:
            conn.execute(
                "UPDATE paper_trades SET tp1_hit=1, soft_bep_hit=1, remaining_frac=0.5, peak_mult=1.90, peak_price=?, sl_price=?, trailing_stop_price=0.0, events_json='[]' WHERE id=?",
                (pt_r1["entry_price"] * 1.90, pt_r1["entry_price"] * 0.96, pt_r1["id"]),
            )
        u_r1_1 = db.update_paper_trade_price(pt_r1["id"], pt_r1["entry_price"] * 1.56, 780_000.0, live_liq=60_000.0, settings=cfg)
        assert u_r1_1["status"] == "OPEN" and u_r1_1["trailing_stop_price"] > 0
        # Reg #2: Legacy SOFT_BEP & TP1 milestones MUST be preserved (not wiped to only ENTRY) on first tick!
        r1_ev_types = [e["type"] for e in u_r1_1["events_log"]]
        assert "SOFT_BEP" in r1_ev_types and "TP1" in r1_ev_types and "POST_TP1_TRL" in r1_ev_types
        # Tick 2 at 1.58x MUST stay OPEN (trailing ratchets from 1.58, NOT historical 1.90!)
        u_r1_2 = db.update_paper_trade_price(pt_r1["id"], pt_r1["entry_price"] * 1.58, 790_000.0, live_liq=60_000.0, settings=cfg)
        assert u_r1_2["status"] == "OPEN" and abs(u_r1_2["trailing_stop_price"] - pt_r1["entry_price"] * 1.58 * 0.84) < 1e-8
        # Reg #5: Disabling post_tp1_trailing_mult=0 mid-trade MUST keep ratcheting already-armed trailing stop!
        u_r1_3 = db.update_paper_trade_price(pt_r1["id"], pt_r1["entry_price"] * 1.80, 900_000.0, live_liq=60_000.0, settings=dict(cfg, post_tp1_trailing_mult=0.0))
        assert u_r1_3["status"] == "OPEN" and abs(u_r1_3["trailing_stop_price"] - pt_r1["entry_price"] * 1.80 * 0.84) < 1e-8
        db.close_paper_trade_manual(pt_r1["id"], settings=cfg, live_liq=60_000.0)

        # Reg #3: Negative post_tp1_bep_pct (-8%) MUST NOT be overridden by hardcoded 0.96 floor!
        a_r3 = evaluate_deep_audit(_sample_midcap_info(addr="RR3111111111111111111111111111111111111111", sym="RR3", price=0.0010, mc=500_000.0, liq=60_000.0), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(a_r3)
        cfg_neg_bep = dict(cfg, post_tp1_bep_pct=-8.0, soft_bep_trigger_pct=0.0)
        pt_r3 = db.open_paper_trade(a_r3, cfg_neg_bep, live_price=0.0010, live_mc=500_000.0, live_liq=60_000.0)
        db.update_paper_trade_price(pt_r3["id"], pt_r3["entry_price"] * 1.42, 710_000.0, live_liq=60_000.0, settings=cfg_neg_bep)
        u_r3_mid = db.update_paper_trade_price(pt_r3["id"], pt_r3["entry_price"] * 0.95, 475_000.0, live_liq=60_000.0, settings=cfg_neg_bep)
        assert u_r3_mid["status"] == "OPEN"  # 0.95x is above -8% (0.92x), so MUST stay OPEN!
        u_r3_cl = db.update_paper_trade_price(pt_r3["id"], pt_r3["entry_price"] * 0.91, 455_000.0, live_liq=60_000.0, settings=cfg_neg_bep)
        assert u_r3_cl["status"] == "CLOSED_BEP"

        # Reg #4: Confirmed $0 LP rug pull MUST incur MORE slippage than $500 LP or $40K LP (never less!), & NaN prices rejected
        s_lp_zero = compute_effective_slippage(1.5, 35.0, 0.0, dynamic=True, is_panic=True, is_lp_drain=True)
        s_lp_500 = compute_effective_slippage(1.5, 35.0, 500.0, dynamic=True, is_panic=True, is_lp_drain=True)
        s_lp_zero_man = compute_effective_slippage(1.5, 35.0, 0.0, dynamic=True, is_panic=False)
        s_lp_40k_man = compute_effective_slippage(1.5, 35.0, 40_000.0, dynamic=True, is_panic=False)
        assert s_lp_zero >= s_lp_500 and s_lp_zero_man > s_lp_40k_man
        assert db.open_paper_trade(a_r3, cfg, live_price=float("nan"), live_mc=500_000.0, live_liq=60_000.0) is None
        assert db.update_paper_trade_price(pt_r3["id"], float("nan"), 500_000.0, settings=cfg) is None

        # Reg #7 & #8: Sub-cent loss payoff_ratio != 0.0, profit_factor <= 99.9, dd_pct <= 100.0, equity_curve capped <= 120 pts
        micro_loss_trades = [
            {"id": 1, "symbol": "W1", "status": "CLOSED_TRAILING", "entry_ts": now_i - 7200, "close_ts": now_i - 3600, "entry_price": 0.001, "current_price": 0.001, "peak_mult": 1.6, "initial_usd": 35.0, "remaining_frac": 0.0, "realized_usd": 50.0, "fee_usd": 0.70},
            {"id": 2, "symbol": "L1", "status": "CLOSED_BEP", "entry_ts": now_i - 3500, "close_ts": now_i - 1800, "entry_price": 0.001, "current_price": 0.001, "peak_mult": 1.4, "initial_usd": 35.0, "remaining_frac": 0.0, "realized_usd": 35.698, "fee_usd": 0.70},
        ]
        s_mic = db.paper_summary(cfg, trades=micro_loss_trades)
        assert s_mic["profit_factor"] == 99.9 and s_mic["payoff_ratio"] == 99.9
        # Huge loss exceeding budget -> max_drawdown_pct clamped strictly to 100.0%
        s_neg = db.paper_summary(dict(cfg, paper_starting_budget=50.0), trades=bad_trades)
        assert s_neg["max_drawdown_pct"] == 100.0
        # 250 trades -> equity_curve cleanly downsampled to <= 120 points!
        many_trades = [dict(syn_trades[i % 30], id=i + 1, close_ts=now_i - (300 - i) * 600) for i in range(250)]
        s_many = db.paper_summary(cfg, trades=many_trades)
        assert len(s_many["equity_curve"]) <= 120 and s_many["closed_count"] == 250

        # ---- VPS Live Production Audit Regressions (HEAD /healthz, XFF Auth Isolation, PENGUIN/ETCHY/CLAUDIA) ----
        import http.client
        import threading as _th

        # VPS #1 & #8: HEAD /healthz returns 200 (UptimeRobot!), request_queue_size >= 64
        eng_v = RadarEngine(db=db, client=GmgnClient(max_calls_per_min=10, priority_extra=4))
        httpd_v = RadarHTTPServer(("127.0.0.1", 0), RadarHandler, engine=eng_v, db=db, auth_user="admin", auth_pass="secret43")
        assert httpd_v.request_queue_size >= 64
        port_v = httpd_v.server_address[1]
        t_v = _th.Thread(target=httpd_v.serve_forever, daemon=True)
        t_v.start()
        try:
            conn_h = http.client.HTTPConnection("127.0.0.1", port_v, timeout=5)
            conn_h.request("HEAD", "/healthz")
            resp_h = conn_h.getresponse()
            assert resp_h.status == 200 and resp_h.read() == b""
            conn_h.close()

            # VPS #2: 5 bad Basic Auth attempts from attacker XFF MUST NOT lock out legit user on different XFF!
            bad_b64 = base64.b64encode(b"admin:wrong").decode()
            ok_b64 = base64.b64encode(b"admin:secret43").decode()
            for _ in range(5):
                c_bad = http.client.HTTPConnection("127.0.0.1", port_v, timeout=5)
                c_bad.request("GET", "/api/health", headers={"Authorization": f"Basic {bad_b64}", "X-Forwarded-For": "198.51.100.77"})
                r_b = c_bad.getresponse(); r_b.read(); c_bad.close()
            # Attacker IP is now 429 locked
            c_atk = http.client.HTTPConnection("127.0.0.1", port_v, timeout=5)
            c_atk.request("GET", "/api/health", headers={"Authorization": f"Basic {ok_b64}", "X-Forwarded-For": "198.51.100.77"})
            r_atk = c_atk.getresponse(); r_atk.read(); c_atk.close()
            assert r_atk.status == 429
            # Legit user on different IP behind Caddy MUST STILL GET 200!
            c_ok = http.client.HTTPConnection("127.0.0.1", port_v, timeout=5)
            c_ok.request("GET", "/api/health", headers={"Authorization": f"Basic {ok_b64}", "X-Forwarded-For": "203.0.113.10"})
            r_ok = c_ok.getresponse(); r_ok.read(); c_ok.close()
            assert r_ok.status == 200
        finally:
            httpd_v.shutdown()
            httpd_v.server_close()

        # VPS #5: PENGUIN ("dompet pribadi"), DBC vault, transfer_in, tax, dev hold, "volume 1j terlalu mati" cooldowns
        import radar_engine as _re_v
        orig_m2 = _re_v.time.monotonic
        try:
            _re_v.time.monotonic = lambda: 10_000.0
            for idx_p, reason_p in enumerate([
                "Ada 1 dompet pribadi pegang 10.8% (>= 8%)",
                "Vault/LP pegang 85.0% supply (pola DBC rug!)",
                "Dompet transfer_in mencurigakan: 7/14 (50.0%)",
                "Tax tinggi (Buy 10.0% / Sell 10.0%)",
                "Dev masih pegang 5.20% (batas < 3.0%)",
            ]):
                ca_p = f"PNG{idx_p}11111111111111111111111111111111111111"
                eng_v._apply_reject_cooldown(ca_p, [reason_p])
                assert eng_v._audited_ts[ca_p] >= 10_000.0 + 3000.0
            ca_vm = "VMT111111111111111111111111111111111111111"
            eng_v._apply_reject_cooldown(ca_vm, ["Volume 1j terlalu mati ($900 < $3,000)"])
            assert eng_v._audited_ts[ca_vm] >= 10_000.0 + 1200.0
        finally:
            _re_v.time.monotonic = orig_m2

        # VPS #6: ETCHY ARUS JUAL MUST NOT wake up after only 3 minutes (requires >= 15m + green 5m)
        a_etc = evaluate_deep_audit(_sample_midcap_info(addr="ET2111111111111111111111111111111111111111", sym="ET2", mc=3_500_000.0, liq=180_000.0, vol_1h=22_000.0, buy_1h=8_000.0, sell_1h=14_000.0), _sample_sec(), _sample_holders(), cfg)
        a_etc["verdict"] = "WATCHLIST"; a_etc["hold_tag"] = "ARUS JUAL"; a_etc["detail"]["hold_tag"] = "ARUS JUAL"
        db.upsert_audit(a_etc)
        with db._conn() as conn:
            conn.execute("UPDATE audits SET updated_ts=? WHERE address=?", (now_i - 220, a_etc["address"]))
        w_etc = db.get_audit(a_etc["address"])
        eng_v.price_feed.prices[a_etc["address"]] = {"price": 0.0035, "mc": 3_500_000.0, "liquidity": 180_000.0, "vol_1h": 22_000.0, "vol_5m": 4_000.0, "chg_5m": 2.0, "buys_5m": 8, "sells_5m": 3, "buys_1h": 50, "sells_1h": 40, "ts": now_i}
        eng_v._lifecycle_tick([w_etc], [], [], {}, cfg, armed_list=[])
        assert a_etc["address"] not in eng_v._queued_prio  # Blocked at 220s (< 900s for ARUS JUAL)!
        # After 950s but still red (-1.5% 5m) -> STILL blocked!
        with db._conn() as conn:
            conn.execute("UPDATE audits SET updated_ts=? WHERE address=?", (now_i - 950, a_etc["address"]))
        w_etc2 = db.get_audit(a_etc["address"])
        eng_v.price_feed.prices[a_etc["address"]]["chg_5m"] = -1.5
        eng_v._lifecycle_tick([w_etc2], [], [], {}, cfg, armed_list=[])
        assert a_etc["address"] not in eng_v._queued_prio
        # After 950s AND green (+2.0% 5m, buys > sells) -> ALLOWED to wake up!
        eng_v.price_feed.prices[a_etc["address"]]["chg_5m"] = 2.0
        eng_v._lifecycle_tick([w_etc2], [], [], {}, cfg, armed_list=[])
        assert a_etc["address"] in eng_v._queued_prio

        # VPS #7: CLAUDIA stuck in Entry Siap while under Anti-Revenge 12h MUST auto-expire to Riwayat on _lifecycle_tick!
        a_cld = evaluate_deep_audit(_sample_midcap_info(addr="CLD111111111111111111111111111111111111111", sym="CLD"), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(a_cld)
        pt_cld = db.open_paper_trade(a_cld, cfg, live_price=0.0012, live_mc=1_200_000.0, live_liq=110_000.0)
        with db._conn() as conn:
            conn.execute("UPDATE paper_trades SET status='CLOSED_TIMESTOP', close_ts=? WHERE id=?", (now_i - 3600, pt_cld["id"]))
            conn.execute("UPDATE audits SET verdict='SCOUT_PASS', entry_stage='ENTRY_TRIGGERED', updated_ts=? WHERE address=?", (now_i - 600, a_cld["address"]))
        t_cld = db.get_audit(a_cld["address"])
        eng_v._lifecycle_tick([], [t_cld], [], {}, cfg, armed_list=[])
        assert db.get_audit(a_cld["address"])["verdict"] == "EXPIRED" and "Anti-Revenge" in db.get_audit(a_cld["address"])["expired_reason"]

        # Soak-4.5h Bug #1: Watchlist Hemat 30m passive cooldown + preserve updated_ts (stops 8m loop & 25h zombies!) while allowing active velocity_spike
        ca_wh = "WHZ111111111111111111111111111111111111111"
        eng_v.client.token_info = lambda addr, **kw: _sample_midcap_info(addr=addr, sym="WHZ", vol_1h=5_000.0, vol_5m=300.0)
        _re_v.time.monotonic = lambda: 20_000.0
        try:
            eng_v._run_auto_audit(ca_wh, "trending:6h:midcap", cfg)
            w_wh1 = db.get_audit(ca_wh)
            assert w_wh1 and w_wh1["verdict"] == "WATCHLIST"
            # Backdate updated_ts by 20m -> second passive Watchlist Hemat re-audit MUST preserve old updated_ts!
            old_uts = now_i - 1200
            with db._conn() as conn:
                conn.execute("UPDATE audits SET updated_ts=? WHERE address=?", (old_uts, ca_wh))
            eng_v._run_auto_audit(ca_wh, "trending:6h:midcap", cfg)
            assert db.get_audit(ca_wh)["updated_ts"] == old_uts
            # Passive trending blocked at +1000s (< 1800s), allowed at +1900s; active velocity_spike allowed at +100s!
            _re_v.time.monotonic = lambda: 20_100.0
            assert eng_v._enqueue_candidate(ca_wh, "trending:6h:midcap", None, cfg) is False
            assert eng_v._enqueue_candidate(ca_wh, "watchlist:velocity_spike", None, cfg) is True
            eng_v._queued_prio.pop(ca_wh, None)
            _re_v.time.monotonic = lambda: 21_000.0
            assert eng_v._enqueue_candidate(ca_wh, "trending:6h:midcap", None, cfg) is False
            _re_v.time.monotonic = lambda: 21_900.0
            assert eng_v._enqueue_candidate(ca_wh, "trending:6h:midcap", None, cfg) is True
        finally:
            _re_v.time.monotonic = orig_m2

        # Soak-4.5h Bug #2: Impossible ARMED deadlock (PUNCH: MC $256K, Support 12h $47K -> +444%) held in WATCHLIST OVEREXTENDED & DISARMED if already ARMED!
        k15_pch = _make_candles_15m("up", base=0.0000471, n=48)
        for c_i in k15_pch[-10:]:
            c_i["close"] = 0.0002565; c_i["high"] = 0.000286; c_i["low"] = 0.0000471
        info_pch = _sample_midcap_info(addr="PCH111111111111111111111111111111111111111", sym="PUNCH", price=0.0002565, mc=256_498.0, liq=39_000.0)
        a_pch = evaluate_deep_audit(info_pch, _sample_sec(), _sample_holders(), cfg, kline_15m_data=k15_pch)
        assert a_pch["verdict"] == "WATCHLIST" and a_pch["hold_tag"] == "OVEREXTENDED"
        # Existing already-ARMED PUNCH row on VPS MUST immediately DISARM on next sniper tick!
        a_pch_arm = dict(a_pch, verdict="SCOUT_PASS", entry_stage="ARMED")
        act_pch, note_pch = evaluate_sniper_trigger(
            a_pch_arm, 0.0002565, 256_498.0, 39_000.0, 1.0, 6, 3, 3000.0, [], cfg,
            kline_15m={"support_12h": 0.0000471, "recent_support_6h": 0.0000471, "trend_12h": "UPTREND"},
        )
        assert act_pch == "DISARM" and "ekstrem" in note_pch

        # ---- Second-Pass Independent Audit Regressions (BUG-1..BUG-8) ----
        # BUG-7: Residual Catch-22 deadlock when overextended_guard=False (trend flips UPTREND->SIDEWAYS, max_trig_p <= disarm_floor) -> DISARM!
        a_res_dl = evaluate_deep_audit(
            _sample_midcap_info(addr="RDL111111111111111111111111111111111111111", sym="RDL", price=0.0010, mc=1_000_000.0, liq=90_000.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        a_res_dl["detail"] = dict(a_res_dl["detail"], overextended_guard=False, plan={"sl_price": 0.00078})
        act_rdl, _ = evaluate_sniper_trigger(
            a_res_dl, 0.00095, 950_000.0, 90_000.0, 1.0, 6, 3, 3000.0, [], cfg,
            kline_15m={"support_12h": 0.00040, "recent_support_6h": 0.00040, "trend_12h": "SIDEWAYS"},
        )
        assert act_rdl == "DISARM"

        # BUG-1, BUG-2, BUG-4: Full-Watchlist early return sets 30m passive cooldown, full WATCHLIST->WATCHLIST preserves updated_ts, & sec=None never clobbers full-Watchlist!
        ca_fw = "FWT111111111111111111111111111111111111111"
        a_fw = evaluate_deep_audit(
            _sample_midcap_info(addr=ca_fw, sym="FWT", price=0.0010, mc=1_000_000.0, liq=120_000.0),
            _sample_sec(), _sample_holders(with_cex=True), cfg, kline_15m_data=_make_candles_15m("down"),
        )
        assert a_fw["verdict"] == "WATCHLIST" and not a_fw["detail"].get("deferred_security")
        db.upsert_audit(a_fw)
        old_fw_ts = now_i - 2400
        with db._conn() as conn:
            conn.execute("UPDATE audits SET updated_ts=? WHERE address=?", (old_fw_ts, ca_fw))
        _re_v.time.monotonic = lambda: 30_000.0
        try:
            # BUG-1: Low vol early return MUST set _watch_passive_until (blocks passive at +1000s!)
            eng_v.client.token_info = lambda addr, **kw: _sample_midcap_info(addr=addr, sym="FWT", vol_1h=5_000.0, vol_5m=300.0)
            eng_v._run_auto_audit(ca_fw, "trending:6h:midcap", cfg)
            _re_v.time.monotonic = lambda: 31_000.0
            assert eng_v._enqueue_candidate(ca_fw, "trending:6h:midcap", None, cfg) is False

            # BUG-4: Transient sec=None during full auto-audit MUST NOT clobber full-Watchlist into DATA KURANG!
            eng_v.client.token_info = lambda addr, **kw: _sample_midcap_info(addr=addr, sym="FWT", vol_1h=65_000.0, vol_5m=6_500.0)
            eng_v.client.token_security = lambda addr, **kw: None
            eng_v.client.token_holders = lambda addr, **kw: _sample_holders(with_cex=True)
            eng_v._run_auto_audit(ca_fw, "watchlist:wakeup", cfg)
            fw_after_none = db.get_audit(ca_fw)
            assert fw_after_none["hold_tag"] != "DATA KURANG" and fw_after_none["updated_ts"] == old_fw_ts

            # BUG-2: Full auto-audit WATCHLIST->WATCHLIST MUST preserve old_fw_ts!
            eng_v.client.token_security = lambda addr, **kw: _sample_sec()
            eng_v.price_feed.fetch_ohlcv_15m = lambda pool, limit=64: _make_candles_15m("down")
            eng_v._run_auto_audit(ca_fw, "watchlist:wakeup", cfg)
            fw_after_full = db.get_audit(ca_fw)
            assert fw_after_full["verdict"] == "WATCHLIST" and fw_after_full["updated_ts"] == old_fw_ts

            # BUG-3: restore_token MUST clear future _audited_ts, _watch_passive_until, _wakeup_hist & _reversal_checked_at!
            db.expire_audit(ca_fw, "Test expire")
            eng_v._apply_reject_cooldown(ca_fw, ["Volume 1j mati"])
            eng_v._mark_watch_passive(ca_fw, 1800.0)
            eng_v._wakeup_hist[ca_fw] = (31_000.0, 2)
            eng_v._reversal_checked_at[ca_fw] = 31_000.0
            assert eng_v.restore_token(ca_fw)["ok"] is True
            assert ca_fw not in eng_v._audited_ts and ca_fw not in eng_v._watch_passive_until
            assert ca_fw not in eng_v._wakeup_hist and ca_fw not in eng_v._reversal_checked_at
            assert eng_v._enqueue_candidate(ca_fw, "watchlist:velocity_spike", None, cfg) is True
        finally:
            _re_v.time.monotonic = orig_m2

        # BUG-5: Out-of-band upper MC ($20M > 1.25 * $15M) expires Watchlist cleanly!
        a_oob = evaluate_deep_audit(_sample_midcap_info(addr="OOB111111111111111111111111111111111111111", sym="OOB", price=0.014, mc=14_000_000.0, liq=500_000.0), _sample_sec(), _sample_holders(), cfg, kline_15m_data=_make_candles_15m("down"))
        assert a_oob["verdict"] == "WATCHLIST"
        db.upsert_audit(a_oob)
        w_oob = db.get_audit(a_oob["address"])
        eng_v.price_feed.prices[a_oob["address"]] = {"price": 0.020, "mc": 20_000_000.0, "liquidity": 500_000.0, "vol_1h": 100_000.0, "vol_5m": 10_000.0, "ts": now_i}
        eng_v._lifecycle_tick([w_oob], [], [], {a_oob["address"]: 1e9}, cfg, armed_list=[])
        assert db.get_audit(a_oob["address"])["verdict"] == "EXPIRED"

        # BUG-6: Full 35-slot priority queue evicts lowest-prio candidate when high-prio velocity_spike arrives!
        eng_q = RadarEngine(db=db, client=GmgnClient(max_calls_per_min=10, priority_extra=4))
        b58_chars = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
        q_addrs = [f"Q{b58_chars[i_q]}1111111111111111111111111111111111111111" for i_q in range(35)]
        for i_q, ca_q in enumerate(q_addrs):
            assert eng_q._enqueue_candidate(ca_q, "dexs:midcap", None, cfg, base_prio=10.0 + i_q * 0.1) is True
        ca_hi = "HPR111111111111111111111111111111111111111"
        assert eng_q._enqueue_candidate(ca_hi, "watchlist:velocity_spike", None, cfg, base_prio=70.0) is True
        assert ca_hi in eng_q._queued_prio and len(eng_q._queued_prio) == 35
        assert q_addrs[0] not in eng_q._queued_prio

        # BUG-8: HEAD /api/health returns 401 (no auth) and 429 (locked IP) with ZERO response body (RFC 9110 §9.3.2)!
        httpd_hd = RadarHTTPServer(("127.0.0.1", 0), RadarHandler, engine=eng_q, db=db, auth_user="admin", auth_pass="secret43")
        port_hd = httpd_hd.server_address[1]
        t_hd = _th.Thread(target=httpd_hd.serve_forever, daemon=True)
        t_hd.start()
        try:
            c401 = http.client.HTTPConnection("127.0.0.1", port_hd, timeout=5)
            c401.request("HEAD", "/api/health")
            r401 = c401.getresponse()
            assert r401.status == 401 and r401.read() == b""
            c401.close()
            bad_b64_2 = base64.b64encode(b"admin:nope").decode()
            for _ in range(5):
                cb = http.client.HTTPConnection("127.0.0.1", port_hd, timeout=5)
                cb.request("HEAD", "/api/health", headers={"Authorization": f"Basic {bad_b64_2}", "X-Forwarded-For": "198.51.100.88"})
                rb = cb.getresponse(); assert rb.read() == b""; cb.close()
            c429 = http.client.HTTPConnection("127.0.0.1", port_hd, timeout=5)
            c429.request("HEAD", "/api/health", headers={"Authorization": f"Basic {bad_b64_2}", "X-Forwarded-For": "198.51.100.88"})
            r429 = c429.getresponse()
            assert r429.status == 429 and r429.read() == b""
            c429.close()
        finally:
            httpd_hd.shutdown()
            httpd_hd.server_close()

    print("[TEST 10] V4.3 Post-TP1 Net BEP/Trailing, Dynamic Slippage, Equity Curve, Readiness, Timeline & All Audit Regressions PASSED")


def test_soak_24h_12_bug_regressions() -> None:
    """Suite 11: Regression tests for all 12 engine bugs uncovered during the 24-hour VPS live soak."""
    import narrative as _narr
    from radar_engine import _dexs_fresh

    cfg = dict(DEFAULT_SETTINGS)
    now_i = int(time.time())

    # ---- Fix #1: RES_12H Adaptive TP1 floor (1.12x) & entry slippage MUST NOT jump TP1 above 12h resistance (LEAN bug!) ----
    k15_lean = {
        "candles": 64, "support_12h": 0.0008845, "recent_support_6h": 0.0009749,
        "resistance_12h": 0.00143766, "trend_12h": "UPTREND",
        "change_12h_pct": 42.3, "dist_support_pct": 33.4, "dist_recent_support_pct": 21.1,
        "dist_resistance_pct": 21.8, "range_pos_pct": 53.5, "last_candle_green": True,
    }
    p_lean_raw = build_trade_plan(0.00118027, 1_180_245.0, cfg, kline_15m=k15_lean)
    assert p_lean_raw["tp_source"] == "RES_12H" and p_lean_raw["tp1_price"] < k15_lean["resistance_12h"]
    # Also test right at the 1.125x boundary where +1.6% entry slippage drops res_mult below 1.12 -> MUST still cap TP1 below resistance!
    k15_edge = dict(k15_lean, resistance_12h=0.0013548)  # 0.0013548*0.98/0.00118027 = 1.1249x; after +1.6% slip -> 1.107x!
    with tempfile.TemporaryDirectory() as tmp:
        db = RadarDB(os.path.join(tmp, "soak24.db"))
        a_lean = evaluate_deep_audit(
            _sample_midcap_info(addr="LEN111111111111111111111111111111111111111", sym="LEAN", price=0.00118027, mc=1_180_245.0, liq=91_000.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        a_lean["detail"]["kline_15m"] = k15_lean
        db.upsert_audit(a_lean)
        pt_lean = db.open_paper_trade(a_lean, cfg, live_price=0.00118027, live_mc=1_180_245.0, live_liq=91_000.0)
        assert pt_lean is not None
        assert pt_lean["tp1_price"] <= k15_lean["resistance_12h"] * 0.99, f"LEAN TP1 jumped above resistance: {pt_lean['tp1_price']}"
        # Fix #5: peak_price MUST be initialized to entry_price (never raw_price < entry_price!)
        assert pt_lean["peak_price"] == pt_lean["entry_price"] and pt_lean["peak_price"] >= pt_lean["current_price"]
        # Test cliff-edge (1.125x -> 1.107x after slippage)
        a_edge = evaluate_deep_audit(
            _sample_midcap_info(addr="EDG111111111111111111111111111111111111111", sym="EDG", price=0.00118027, mc=1_180_245.0, liq=91_000.0),
            _sample_sec(), _sample_holders(), cfg,
        )
        a_edge["detail"]["kline_15m"] = k15_edge
        db.upsert_audit(a_edge)
        pt_edge = db.open_paper_trade(a_edge, cfg, live_price=0.00118027, live_mc=1_180_245.0, live_liq=91_000.0)
        assert pt_edge is not None and pt_edge["tp1_price"] <= k15_edge["resistance_12h"] * 0.99
        db.close_paper_trade_manual(pt_lean["id"], settings=cfg)
        db.close_paper_trade_manual(pt_edge["id"], settings=cfg)

        # ---- Fix #2: in_revenge_cooldown NEVER blocks winners, blocks SL 12h & LP-Drain 24h ----
        ca_win = "WIN111111111111111111111111111111111111111"
        ca_los = "LOS111111111111111111111111111111111111111"
        ca_lpd = "LPD111111111111111111111111111111111111111"
        with db._conn() as conn:
            conn.execute(
                "INSERT INTO paper_trades (address,symbol,name,status,entry_ts,entry_price,entry_mc,current_price,current_mc,peak_price,peak_mult,initial_usd,remaining_frac,realized_usd,sl_price,tp1_price,tp2_price,tp3_price,close_ts,last_update_ts,fee_usd) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ca_win, "WIN", "Win", "CLOSED_TRAILING", now_i - 3600, 0.001, 1e6, 0.0015, 1.5e6, 0.0017, 1.7, 35.0, 0.0, 48.0, 0.00103, 0.0014, 0.002, 0.003, now_i - 1200, now_i - 1200, 1.05),
            )
            conn.execute(
                "INSERT INTO paper_trades (address,symbol,name,status,entry_ts,entry_price,entry_mc,current_price,current_mc,peak_price,peak_mult,initial_usd,remaining_frac,realized_usd,sl_price,tp1_price,tp2_price,tp3_price,close_ts,last_update_ts,fee_usd) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ca_los, "LOS", "Los", "CLOSED_SL", now_i - 7200, 0.001, 1e6, 0.0008, 8e5, 0.001, 1.0, 35.0, 0.0, 27.0, 0.0008, 0.0014, 0.002, 0.003, now_i - 3600, now_i - 3600, 0.70),
            )
            conn.execute(
                "INSERT INTO paper_trades (address,symbol,name,status,entry_ts,entry_price,entry_mc,current_price,current_mc,peak_price,peak_mult,initial_usd,remaining_frac,realized_usd,sl_price,tp1_price,tp2_price,tp3_price,close_ts,last_update_ts,fee_usd) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ca_lpd, "LPD", "Lpd", "CLOSED_LP_DRAIN", now_i - 20 * 3600, 0.001, 1e6, 0.0006, 6e5, 0.001, 1.0, 35.0, 0.0, 18.0, 0.0008, 0.0014, 0.002, 0.003, now_i - 15 * 3600, now_i - 15 * 3600, 0.70),
            )
        assert db.in_revenge_cooldown(ca_win, 12.0)[0] is False, "Winning CLOSED_TRAILING must NOT trigger Anti-Revenge Cooldown!"
        assert db.in_revenge_cooldown(ca_los, 12.0)[0] is True, "Losing CLOSED_SL within 12h must trigger Anti-Revenge Cooldown!"
        assert db.in_revenge_cooldown(ca_lpd, 12.0)[0] is True, "CLOSED_LP_DRAIN at 15h (< 24h) MUST remain in 24h cooldown!"

        # Lifecycle tick must keep winning token in Entry Siap while clearing 15h LP-Drain token!
        eng = RadarEngine(db=db, client=GmgnClient(max_calls_per_min=10, priority_extra=4))
        a_win = evaluate_deep_audit(_sample_midcap_info(addr=ca_win, sym="WIN"), _sample_sec(), _sample_holders(), cfg)
        a_lpd = evaluate_deep_audit(_sample_midcap_info(addr=ca_lpd, sym="LPD"), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(a_win)
        db.upsert_audit(a_lpd)
        eng._lifecycle_tick([], [db.get_audit(ca_win), db.get_audit(ca_lpd)], [], {}, cfg, armed_list=[])
        assert db.get_audit(ca_win)["verdict"] == "SCOUT_PASS"
        assert db.get_audit(ca_lpd)["verdict"] == "EXPIRED"

        # ---- Fix #3: Stale DexScreener metrics behind Jupiter ts & live_liq passed to evaluate_deep_audit ----
        assert _dexs_fresh({"price": 0.001, "ts": now_i, "dexs_ts": now_i - 300, "liquidity": 90_000.0}, 180) is False
        assert _dexs_fresh({"price": 0.001, "ts": now_i, "source": "Jupiter"}, 180) is False
        assert _dexs_fresh({"price": 0.001, "ts": now_i, "dexs_ts": now_i - 30, "liquidity": 90_000.0}, 180) is True
        a_stlp = evaluate_deep_audit(
            _sample_midcap_info(addr="SLP111111111111111111111111111111111111111", sym="SLP", liq=80_000.0),
            _sample_sec(), _sample_holders(), cfg, live_liq=22_000.0,
        )
        assert a_stlp["verdict"] == "REJECTED" and a_stlp["liquidity"] == 22_000.0

        # ---- Fix #4: promote_armed_to_triggered refreshes kline_15m distances & strips stale guard yellow_flags ----
        ca_opc = "OPC111111111111111111111111111111111111111"
        a_opc = evaluate_deep_audit(
            _sample_midcap_info(addr=ca_opc, sym="OPCAT", price=0.001279, mc=1_170_000.0),
            _sample_sec(), _sample_holders(), cfg,
            kline_15m_data=[{"ts": float(now_i - i * 900), "open": 0.00090, "high": 0.001448, "low": 0.0008507, "close": 0.001279, "volume": 10000.0} for i in range(48, 0, -1)],
        )
        assert a_opc["entry_stage"] == "ARMED" and any("Harga terlalu jauh di atas Support" in y for y in a_opc["detail"]["yellow_flags"])
        db.upsert_audit(a_opc)
        stale_k15 = dict(a_opc["detail"]["kline_15m"])
        assert stale_k15["dist_support_pct"] > 45.0
        prom_opc = db.promote_armed_to_triggered(ca_opc, 0.0011025, 1_008_845.0, "Pantulan bersih", settings=cfg, kline_15m=stale_k15)
        assert prom_opc is not None
        assert abs(prom_opc["detail"]["kline_15m"]["dist_support_pct"] - 29.6) < 0.3
        assert not any("Harga terlalu jauh di atas Support" in y for y in prom_opc["detail"]["yellow_flags"])

        # ---- Fix #6: ARUS JUAL excluded from fast 60s velocity spikes (stops TripleT 2m ping-pong!) ----
        ca_trp = "TRP111111111111111111111111111111111111111"
        a_trp = evaluate_deep_audit(_sample_midcap_info(addr=ca_trp, sym="TripleT", mc=1_900_000.0, liq=240_000.0), _sample_sec(), _sample_holders(), cfg)
        a_trp["verdict"] = "WATCHLIST"; a_trp["hold_tag"] = "ARUS JUAL"; a_trp["detail"]["hold_tag"] = "ARUS JUAL"
        db.upsert_audit(a_trp)
        with db._conn() as conn:
            conn.execute("UPDATE audits SET updated_ts=? WHERE address=?", (now_i - 180, ca_trp))
        eng.price_feed.prices[ca_trp] = {
            "price": 0.0019, "mc": 1_900_000.0, "liquidity": 240_000.0,
            "vol_1h": 24_000.0, "vol_5m": 4_500.0, "vol_6h": 40_000.0,
            "chg_5m": 3.5, "buys_5m": 12, "sells_5m": 4, "buys_1h": 50, "sells_1h": 80,
            "ts": now_i, "dexs_ts": now_i,
        }
        eng._lifecycle_tick([db.get_audit(ca_trp)], [], [], {ca_trp: 1e9}, cfg, armed_list=[])
        assert ca_trp not in eng._queued_prio, "ARUS JUAL must NOT fire fast 60s velocity spike ping-pong!"

        # ---- Fix #7: narrative LIVE_PRODUCT strips HTML/CSS/scripts (no googleapis/robots false positive!) ----
        orig_pin = _narr._pinned_http_request
        try:
            _narr._WEB_CACHE.clear()
            meme_html = b'<html><head><meta name="robots" content="index"><link href="https://fonts.googleapis.com/css2?family=Inter"><title>DogWifJob</title></head><body class="bottom bootstrap"><h1>Just a dog meme</h1></body></html>'
            _narr._pinned_http_request = lambda *a, **kw: (200, meme_html)
            r_meme = _narr.verify_website("https://dogwifjob.example.com", allow_network=True)
            assert r_meme["status"] == "LIVE_SITE", f"Memecoin HTML falsely flagged as {r_meme['status']}"

            prod_html = b'<html><head><title>Lean Swap Protocol</title></head><body><a href="https://docs.leanswap.example.com">Documentation</a><button>Launch App</button><p>SDK & API terminal</p></body></html>'
            _narr._pinned_http_request = lambda *a, **kw: (200, prod_html)
            r_prod = _narr.verify_website("https://leanswap.example.com", allow_network=True)
            assert r_prod["status"] == "LIVE_PRODUCT", f"Real product HTML got {r_prod['status']}"
        finally:
            _narr._pinned_http_request = orig_pin
            _narr._WEB_CACHE.clear()

        # ---- Fix #8: watch-lite MUST NOT overwrite forensic audit of closed Paper Trade (ORDILINK bug!) ----
        ca_ord = "ORD111111111111111111111111111111111111111"
        a_ord = evaluate_deep_audit(_sample_midcap_info(addr=ca_ord, sym="ORDILINK"), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(a_ord)
        pt_ord = db.open_paper_trade(a_ord, cfg, live_price=0.0012, live_mc=1_200_000.0, live_liq=110_000.0)
        db.close_paper_trade_manual(pt_ord["id"], settings=cfg)
        with db._conn() as conn:
            conn.execute("UPDATE paper_trades SET close_ts = ? WHERE id = ?", (now_i - 3600, pt_ord["id"]))
        ord_before = db.get_audit(ca_ord)
        assert ord_before["verdict"] == "EXPIRED" and ord_before["score"] >= 75
        low_vol_info = _sample_midcap_info(addr=ca_ord, sym="ORDILINK", vol_1h=8_000.0, vol_5m=300.0)
        eng.client.token_info = lambda addr, **kw: low_vol_info
        eng._run_auto_audit(ca_ord, "hot_search:24h", cfg)
        ord_after = db.get_audit(ca_ord)
        assert ord_after["verdict"] == "EXPIRED" and ord_after["score"] == ord_before["score"]
        assert not ord_after["detail"].get("deferred_security")

        # ---- Fix #9: max_top10_pct strictly enforced (> 24% -> REJECTED, no hidden +4% slack!) ----
        h_26 = _sample_holders(with_cex=False)
        for row in h_26["list"]:
            if row.get("addr_type") != 2:
                row["amount_percentage"] = 0.026  # 10 non-LP * 2.6% = 26.0% (> 24.0% max_top10_pct!)
        a_t10 = evaluate_deep_audit(_sample_midcap_info(addr="T101111111111111111111111111111111111111111", sym="T10"), _sample_sec(), h_26, cfg)
        assert a_t10["verdict"] == "REJECTED" and any("Top 10" in r for r in a_t10["reasons"])

        # ---- Fix #10: sm_accumulating honest text when sm_holding_cnt == 0 ----
        h_nosm = _sample_holders(with_cex=False)
        for row in h_nosm["list"]:
            if row.get("addr_type") != 2:
                row["tags"] = []
                row["twitter_username"] = ""
                row["usd_value"] = 10_000.0
                row["buy_volume_cur"] = 8_000.0
                row["sell_volume_cur"] = 0.0
                row["sell_amount_percentage"] = 0.0
        info_nosm = _sample_midcap_info(addr="NSM111111111111111111111111111111111111111", sym="NSM")
        info_nosm["price"]["buy_volume_1h"] = 60_000.0
        info_nosm["price"]["sell_volume_1h"] = 40_000.0
        a_nosm = evaluate_deep_audit(info_nosm, _sample_sec(), h_nosm, cfg)
        assert a_nosm["detail"]["sm_accumulating"] is True
        assert not any("0 SM/KOL hold 0.0%" in p for p in a_nosm["detail"]["positives"])
        assert any("Akumulasi Top 15 Holder aktif" in p for p in a_nosm["detail"]["positives"])

        # ---- Fix #11: paper_analytics closed-only PnL reconciliation + by_score.open ----
        syn_ana = [
            {"id": 1, "symbol": "C1", "status": "CLOSED_TRAILING", "source_tag": "trending:6h:midcap", "entry_score": 80, "entry_mc": 1_500_000.0, "entry_price": 0.001, "current_price": 0.0014, "peak_mult": 1.6, "initial_usd": 35.0, "remaining_frac": 0.0, "realized_usd": 46.05, "fee_usd": 1.05},
            {"id": 2, "symbol": "O1", "status": "OPEN", "source_tag": "trending:6h:midcap", "entry_score": 79, "entry_mc": 1_200_000.0, "entry_price": 0.001, "current_price": 0.0012, "peak_mult": 1.2, "initial_usd": 35.0, "remaining_frac": 1.0, "realized_usd": 0.0, "fee_usd": 0.35},
        ]
        ana = db.paper_analytics(trades=syn_ana)
        sum_src = round(sum(x["net_pnl_usd"] for x in ana["by_source"]), 2)
        sum_sc = round(sum(x["net_pnl_usd"] for x in ana["by_score"]), 2)
        sum_mc = round(sum(x["net_pnl_usd"] for x in ana["by_mc_tier"]), 2)
        sum_ex = round(sum(x["net_pnl_usd"] for x in ana["exit_breakdown"]), 2)
        assert sum_src == sum_sc == sum_mc == sum_ex == 10.0, f"Analytics mismatch: {sum_src}/{sum_sc}/{sum_mc}/{sum_ex}"
        tier_75 = next(x for x in ana["by_score"] if x["tier"] == "75-84")
        assert tier_75["total"] == 2 and tier_75["open"] == 1 and tier_75["wins"] == 1 and tier_75["unrealized_pnl_usd"] > 0

        # ---- Fix #12: TP1 sets soft_bep_hit=1, Post-TP1 2-tick anti-wick, Post-TP1 moonbag time-stop, SUPPORT_6H & <32 candle guard ----
        # 12a. Young 28-candle rocket (SI-01 pattern) -> recent_support_6h == support_12h!
        c28 = [{"ts": float(now_i - (28 - i) * 900), "open": 0.0001 + i * 0.000035, "high": 0.00015 + i * 0.00004, "low": 0.000093 if i == 0 else 0.00095, "close": 0.0011, "volume": 10000.0} for i in range(28)]
        k15_yng = analyze_kline_15m(c28, 0.0011)
        assert abs(k15_yng["recent_support_6h"] - k15_yng["support_12h"]) < 1e-9
        # 12b. Mature UPTREND with higher 6h swing support -> sl_source == "SUPPORT_6H"!
        p_s6 = build_trade_plan(0.00115, 1_150_000.0, cfg, kline_15m={"support_12h": 0.00080, "recent_support_6h": 0.00100, "resistance_12h": 0.00180, "trend_12h": "UPTREND"})
        assert p_s6["sl_source"] == "SUPPORT_6H"
        # 12c. TP1 jump sets soft_bep_hit=1 + Post-TP1 2-tick anti-wick when sl_min_confirm_sec=6.0 + 72h moonbag time-stop!
        a_p12 = evaluate_deep_audit(_sample_midcap_info(addr="P121111111111111111111111111111111111111111", sym="P12"), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(a_p12)
        pt_p12 = db.open_paper_trade(a_p12, cfg, live_price=0.0010, live_mc=1_000_000.0, live_liq=100_000.0)
        u_p1 = db.update_paper_trade_price(pt_p12["id"], pt_p12["tp1_price"] * 1.02, 1_450_000.0, settings=cfg, sl_min_confirm_sec=6.0)
        assert u_p1["tp1_hit"] == 1 and u_p1["soft_bep_hit"] == 1
        # Single-tick BEP dip with sl_min_confirm_sec=6.0 MUST hold OPEN (anti-wick!)
        u_wick = db.update_paper_trade_price(pt_p12["id"], u_p1["sl_price"] * 0.99, 1_020_000.0, settings=cfg, sl_min_confirm_sec=6.0)
        assert u_wick["status"] == "OPEN", "1st post-TP1 BEP wick tick should hold OPEN when sl_min_confirm_sec=6.0"
        # Bounce back above BEP -> clears strike; then age 73h triggers post-TP1 Moonbag Time-Stop!
        u_rec = db.update_paper_trade_price(pt_p12["id"], pt_p12["entry_price"] * 1.15, 1_150_000.0, settings=cfg, sl_min_confirm_sec=6.0)
        assert u_rec["status"] == "OPEN"
        with db._conn() as conn:
            conn.execute("UPDATE paper_trades SET entry_ts = ? WHERE id = ?", (now_i - 73 * 3600, pt_p12["id"]))
        u_moon = db.update_paper_trade_price(pt_p12["id"], pt_p12["entry_price"] * 1.15, 1_150_000.0, settings=cfg, sl_min_confirm_sec=6.0)
        assert u_moon["status"] == "CLOSED_TIMESTOP" and "Moonbag" in (u_moon["close_reason"] or "")
        # Adversarial Audit #1: Profitable Moonbag Time-Stop MUST NOT trigger Anti-Revenge Cooldown!
        assert db.in_revenge_cooldown(pt_p12["address"], 12.0)[0] is False

        # Adversarial Audit #3: promote_armed_to_triggered strips stale PISAU_JATUH yellow_flags too!
        ca_pj = "PJH111111111111111111111111111111111111111"
        info_pj = _sample_midcap_info(addr=ca_pj, sym="PJH", price=0.0010, mc=1_000_000.0)
        info_pj["price"]["price_5m"] = 0.00116  # -13.8% 5m -> PISAU_JATUH -> ARMED!
        a_pj = evaluate_deep_audit(info_pj, _sample_sec(), _sample_holders(), cfg)
        assert a_pj["entry_stage"] == "ARMED" and any("Tekanan jual 5m dominan" in y for y in a_pj["detail"]["yellow_flags"])
        db.upsert_audit(a_pj)
        prom_pj = db.promote_armed_to_triggered(ca_pj, 0.00102, 1_020_000.0, "Pantulan 5m terkonfirmasi", settings=cfg)
        assert prom_pj is not None and not any("Tekanan jual 5m dominan" in y for y in prom_pj["detail"]["yellow_flags"])

        # Adversarial Audit #5: narrative O(N) HTMLParser immune to truncated <script>, ReDoS "<"*28000, and &#65;PI entity case!
        t_rd0 = time.monotonic()
        orig_pin2 = _narr._pinned_http_request
        try:
            _narr._WEB_CACHE.clear()
            trunc_js = b"<html><body><h1>Just a Dog Meme</h1><script>const p=window.location.protocol; fetch('/api/v1'); // cut at 28KB"
            _narr._pinned_http_request = lambda *a, **kw: (200, trunc_js)
            r_trunc = _narr.verify_website("https://trunc.example.com", allow_network=True)
            assert r_trunc["status"] == "LIVE_SITE", f"Truncated <script> bypassed stripping: {r_trunc}"
            _narr._pinned_http_request = lambda *a, **kw: (200, b"<html><body>" + (b"<" * 28000))
            _narr.verify_website("https://redos.example.com", allow_network=True)
            assert (time.monotonic() - t_rd0) < 0.5, "ReDoS detected in narrative parser!"
            _narr._pinned_http_request = lambda *a, **kw: (200, b"<html><body><p>&#65;PI &amp; &#83;DK Docs</p></body></html>")
            r_ent = _narr.verify_website("https://ent.example.com", allow_network=True)
            assert r_ent["status"] == "LIVE_PRODUCT", f"HTML entity case bug: {r_ent}"
        finally:
            _narr._pinned_http_request = orig_pin2
            _narr._WEB_CACHE.clear()

        # Adversarial Audit #6: Closed Paper Trade EXPIRED full audit NOT overwritten by DATA KURANG when holders=None!
        hi_vol_ord = _sample_midcap_info(addr=ca_ord, sym="ORDILINK", vol_1h=80_000.0, vol_5m=6_000.0)
        eng.client.token_info = lambda addr, **kw: hi_vol_ord
        eng.client.token_security = lambda addr, **kw: _sample_sec()
        eng.client.token_holders = lambda addr, **kw: None  # transient timeout
        eng._run_auto_audit(ca_ord, "trending:6h:midcap", cfg)
        ord_safe = db.get_audit(ca_ord)
        assert ord_safe["verdict"] == "EXPIRED" and ord_safe["hold_tag"] != "DATA KURANG"

        # Adversarial Audit #7: watch-lite raw top10_stat=26% (incl. LP/CEX) stays WATCHLIST + max_top10_pct=15% yellow zone works!
        info_wl26 = _sample_midcap_info(addr="W261111111111111111111111111111111111111111", sym="W26", vol_1h=9_000.0, vol_5m=400.0)
        info_wl26["stat"]["top_10_holder_rate"] = 0.26
        a_wl26 = evaluate_deep_audit(info_wl26, None, None, cfg, deferred_security=True)
        assert a_wl26["verdict"] == "WATCHLIST", f"watch-lite falsely rejected raw top10=26%: {a_wl26['reasons']}"
        h_145 = _sample_holders(with_cex=False)
        for row in h_145["list"]:
            if row.get("addr_type") != 2:
                row["amount_percentage"] = 0.0145  # 14.5% under max_top10_pct=15.0% -> yellow warning reachable!
        a_y15 = evaluate_deep_audit(_sample_midcap_info(addr="Y151111111111111111111111111111111111111111", sym="Y15"), _sample_sec(), h_145, dict(cfg, max_top10_pct=15.0))
        assert a_y15["verdict"] != "REJECTED" and any("Top 10 non-LP agak padat" in y for y in a_y15["detail"]["yellow_flags"])

        # Re-Audit Bug #1: <title> ReDoS O(N) & <script>-injected <title> ignored!
        orig_pin3 = _narr._pinned_http_request
        try:
            _narr._WEB_CACHE.clear()
            t_t0 = time.monotonic()
            _narr._pinned_http_request = lambda *a, **kw: (200, b"<title>" * 4000)
            r_trd = _narr.verify_website("https://titleredos.example.com", allow_network=True)
            assert (time.monotonic() - t_t0) < 0.3 and r_trd["title"] == ""
            _narr._pinned_http_request = lambda *a, **kw: (200, b"<script>var s='<title>FAKE</title>';</script><title>REAL APP</title><body>hi</body>")
            r_tscr = _narr.verify_website("https://titlescript.example.com", allow_network=True)
            assert r_tscr["title"] == "REAL APP", f"Extracted fake script title: {r_tscr}"
        finally:
            _narr._pinned_http_request = orig_pin3
            _narr._WEB_CACHE.clear()

        # Re-Audit Bug #2 & #3: Stale DexScreener LP=0.0 in _price_tick does NOT trigger false CLOSED_LP_DRAIN, and _enrich_audit_live/delta_snapshot omit stale DexS fields!
        ca_st = "STL111111111111111111111111111111111111111"
        a_st = evaluate_deep_audit(_sample_midcap_info(addr=ca_st, sym="STL", price=0.001, mc=1_000_000.0, liq=90_000.0), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(a_st)
        pt_st = db.open_paper_trade(a_st, cfg, live_price=0.001, live_mc=1_000_000.0, live_liq=90_000.0)
        assert pt_st is not None
        # Backdate entry_ts BEFORE dexs_ts so lp_post_entry is True and _dexs_fresh (180s) is what actually blocks the stale 240s LP=0.0!
        with db._lock, db._conn() as conn:
            conn.execute("UPDATE paper_trades SET entry_ts = ? WHERE id = ?", (now_i - 600, pt_st["id"]))
        stale_u = {"price": 0.00102, "ts": now_i, "dexs_ts": now_i - 240, "liquidity": 0.0, "vol_1h": 100.0, "chg_5m": -40.0, "source": "Jupiter"}
        eng.price_feed.prices[ca_st] = dict(stale_u)
        orig_fb = eng.price_feed.fetch_batch
        try:
            eng.price_feed.fetch_batch = lambda addrs, **kw: {ca_st: dict(stale_u)}
            eng._price_tick()
        finally:
            eng.price_feed.fetch_batch = orig_fb
        pt_st_after = next(t for t in db.list_all_paper_trades(limit=50) if t["id"] == pt_st["id"])
        assert pt_st_after["status"] == "OPEN", f"Stale 240s LP=0.0 falsely closed trade: {pt_st_after['status']}"
        eng.price_feed.prices[ca_st]["dexs_ts"] = now_i - 7200
        enr_old = eng._enrich_audit_live(a_st, cfg)
        assert "live_liquidity" not in enr_old and "live_chg_5m" not in enr_old
        eng._active_tracked.add(ca_st)
        dsnap = eng.delta_snapshot()
        assert dsnap["prices"][ca_st]["lp"] is None and dsnap["prices"][ca_st]["c5"] is None
        db.close_paper_trade_manual(pt_st["id"], settings=cfg)

        # Re-Audit Bug #4: Empty non-None holders={"list": []} MUST NOT clobber protected EXPIRED Paper Trade audit with DATA KURANG!
        eng.client.token_holders = lambda addr, **kw: {"list": []}
        eng._run_auto_audit(ca_ord, "trending:6h:midcap", cfg)
        ord_still_safe = db.get_audit(ca_ord)
        assert ord_still_safe["verdict"] == "EXPIRED" and ord_still_safe["hold_tag"] != "DATA KURANG"

        # ---- 20h Live VPS Soak Bugfixes (#1 ARMED re-audit loop, #2 Watchlist churn & dead-vol skip, #3 Fail-closed MC=0) ----
        import radar_engine as _re20
        orig_m20 = _re20.time.monotonic
        try:
            _re20.time.monotonic = lambda: 50_000.0
            # Bug #1: Already-ARMED token MUST NEVER be re-enqueued or re-audited (0 GMGN calls, preserves sniper_note!)
            ca_arm = "ARM2011111111111111111111111111111111111111"
            info_arm = _sample_midcap_info(addr=ca_arm, sym="ARM20", price=0.0046, mc=4_600_000.0, liq=190_000.0)
            info_arm["price"]["price_5m"] = 0.0054  # -14.8% 5m -> PISAU_JATUH -> ARMED!
            a_arm = evaluate_deep_audit(info_arm, _sample_sec(), _sample_holders(), cfg)
            assert a_arm["verdict"] == "SCOUT_PASS" and a_arm["entry_stage"] == "ARMED"
            db.upsert_audit(a_arm)
            db.update_sniper_note(ca_arm, "Menunggu pantulan sehat")
            assert db.is_active_scout_pass(ca_arm) is True
            assert eng._enqueue_candidate(ca_arm, "hot_search:24h", None, cfg) is False
            arm_calls = {"n": 0}
            def _count_info(addr, **kw):
                arm_calls["n"] += 1
                return _sample_midcap_info(addr=addr, sym="ARM20", price=0.0046, mc=4_600_000.0, liq=190_000.0)
            eng.client.token_info = _count_info
            eng._run_auto_audit(ca_arm, "hot_search:24h", cfg)
            assert arm_calls["n"] == 0, f"ARMED token burned {arm_calls['n']} GMGN calls!"
            arm_after = db.get_audit(ca_arm)
            assert arm_after["entry_stage"] == "ARMED" and arm_after["detail"].get("sniper_note") == "Menunggu pantulan sehat"
            # Disarming clears is_active_scout_pass
            db.disarm_audit(ca_arm, "Test disarm")
            assert db.is_active_scout_pass(ca_arm) is False

            # Bug #2a: Watchlist dead-volume expiry applies 60m passive cooldown (blocks 30m churn, allows after 60m & on restore!)
            ca_ch = "CHRN111111111111111111111111111111111111111"
            a_ch = evaluate_deep_audit(_sample_midcap_info(addr=ca_ch, sym="CHRN", vol_1h=6_000.0, vol_5m=100.0), None, None, cfg, deferred_security=True)
            a_ch["verdict"] = "WATCHLIST"; a_ch["entry_stage"] = "NONE"
            db.upsert_audit(a_ch)
            with db._conn() as conn:
                conn.execute("UPDATE audits SET updated_ts=? WHERE address=?", (now_i - 3000, ca_ch))
            eng.price_feed.prices[ca_ch] = {"price": 0.001, "mc": 1_000_000.0, "liquidity": 80_000.0, "vol_1h": 2_000.0, "vol_5m": 50.0, "ts": now_i, "dexs_ts": now_i}
            eng._lifecycle_tick([db.get_audit(ca_ch)], [], [], {ca_ch: 1e9}, cfg, armed_list=[])
            assert db.get_audit(ca_ch)["verdict"] == "EXPIRED"
            _re20.time.monotonic = lambda: 51_800.0  # +30m -> still blocked by 60m expiry cooldown!
            assert eng._enqueue_candidate(ca_ch, "hot_search:24h", None, cfg) is False
            _re20.time.monotonic = lambda: 53_700.0  # +61.6m -> allowed again
            assert eng._enqueue_candidate(ca_ch, "hot_search:24h", None, cfg) is True
            eng._queued_prio.pop(ca_ch, None)

            # Bug #2b: Passive re-audit on already-WATCHLIST token with fresh dead DexS vol skips with 0 GMGN calls; active velocity_spike still audits!
            _re20.time.monotonic = lambda: 55_000.0
            ca_dw = "DWL2011111111111111111111111111111111111111"
            a_dw = evaluate_deep_audit(_sample_midcap_info(addr=ca_dw, sym="DWL20", vol_1h=6_000.0, vol_5m=120.0), None, None, cfg, deferred_security=True)
            a_dw["verdict"] = "WATCHLIST"; a_dw["entry_stage"] = "NONE"
            db.upsert_audit(a_dw)
            eng.price_feed.prices[ca_dw] = {"price": 0.001, "mc": 1_000_000.0, "liquidity": 75_000.0, "vol_1h": 1_800.0, "vol_5m": 80.0, "ts": now_i, "dexs_ts": now_i}
            dw_calls = {"n": 0}
            def _dw_info(addr, **kw):
                dw_calls["n"] += 1
                return _sample_midcap_info(addr=addr, sym="DWL20", vol_1h=6_000.0, vol_5m=120.0)
            eng.client.token_info = _dw_info
            eng._run_auto_audit(ca_dw, "hot_search:24h", cfg)
            assert dw_calls["n"] == 0, f"Dead-vol passive Watchlist burned {dw_calls['n']} GMGN calls!"
            eng._run_auto_audit(ca_dw, "watchlist:velocity_spike", cfg)
            assert dw_calls["n"] == 1, "Active velocity_spike MUST still run GMGN audit!"

            # Bug #2c: RPC Pre-Check rejection applies 3600s contract cooldown (blocks at +600s > 540s!)
            _re20.time.monotonic = lambda: 58_000.0
            ca_rpc = "RPC2011111111111111111111111111111111111111"
            orig_rpc = eng.rpc_checker.check_token
            try:
                eng.rpc_checker.check_token = lambda url, a: {"passed": False, "reasons": ["Mint authority BELUM renounced"]}
                eng._run_auto_audit(ca_rpc, "trending:6h:midcap", dict(cfg, solana_rpc_url="https://rpc.example"))
                _re20.time.monotonic = lambda: 58_600.0  # +10m (> 9m default cooldown, < 60m contract cooldown!)
                assert eng._enqueue_candidate(ca_rpc, "trending:6h:midcap", None, cfg) is False
            finally:
                eng.rpc_checker.check_token = orig_rpc
        finally:
            _re20.time.monotonic = orig_m20

        # Bug #3: Fail-closed MC=0 guard in open_paper_trade (manual & auto), evaluate_sniper_trigger, and force_trigger_sniper!
        a_mc0 = evaluate_deep_audit(_sample_midcap_info(addr="MC01111111111111111111111111111111111111111", sym="MC0"), _sample_sec(), _sample_holders(), cfg)
        a_mc0["mc"] = 0.0
        assert db.open_paper_trade(a_mc0, cfg, live_price=0.001, live_mc=0.0, live_liq=90_000.0, is_auto=False) is None
        assert "kosong" in (db.last_paper_error or "").lower()
        act_mc0, _ = evaluate_sniper_trigger(a_mc0, 0.001, 0.0, 90_000.0, 3.0, 10, 2, 5000.0, [], cfg)
        assert act_mc0 == "WAIT"
        # Adversarial #3: evaluate_sniper_trigger with live_mc=0 MUST STILL DISARM on LP=$0 rug or SL breach!
        act_mc0_rug, _ = evaluate_sniper_trigger(a_mc0, 0.001, 0.0, 0.0, 3.0, 10, 2, 5000.0, [], cfg)
        assert act_mc0_rug == "DISARM", f"live_mc=0 masked LP=$0 DISARM: {act_mc0_rug}"
        act_mc0_sl, _ = evaluate_sniper_trigger(a_mc0, 0.0005, 0.0, 90_000.0, -5.0, 2, 10, 5000.0, [], cfg)
        assert act_mc0_sl == "DISARM", f"live_mc=0 masked SL crash DISARM: {act_mc0_sl}"
        # Adversarial #6: force_trigger_sniper MUST reject mc=0 instead of promoting to ENTRY_TRIGGERED @ MC $0!
        a_mc0_arm = dict(a_mc0, verdict="SCOUT_PASS", entry_stage="ARMED", mc=0.0, supply=0.0)
        db.upsert_audit(a_mc0_arm)
        ft_mc0 = eng.force_trigger_sniper(a_mc0["address"], open_paper=True)
        assert ft_mc0["ok"] is False and db.get_audit(a_mc0["address"])["entry_stage"] == "ARMED"

        # Adversarial #1, #2, #4, #5: MC/LP ratio & missing-LP never skipped; >600 _audited_ts no mass-wipe; RPC Vault cooldown & Watchlist expiry!
        try:
            _re20.time.monotonic = lambda: 60_000.0
            # Adv #1: WATCHLIST token with MC/LP = 62.5x ($2.5M / $40K > 20x) MUST NOT be skipped by dead-vol passive skip!
            ca_mclp = "MCLP111111111111111111111111111111111111111"
            a_mclp = evaluate_deep_audit(_sample_midcap_info(addr=ca_mclp, sym="MCLP", price=0.0025, mc=2_500_000.0, liq=150_000.0, vol_1h=6_000.0, vol_5m=100.0), None, None, cfg, deferred_security=True)
            a_mclp["verdict"] = "WATCHLIST"; a_mclp["entry_stage"] = "NONE"
            db.upsert_audit(a_mclp)
            eng.price_feed.prices[ca_mclp] = {"price": 0.0025, "mc": 2_500_000.0, "liquidity": 40_000.0, "vol_1h": 5_000.0, "vol_5m": 80.0, "ts": now_i, "dexs_ts": now_i}
            mclp_calls = {"n": 0}
            def _mclp_info(addr, **kw):
                mclp_calls["n"] += 1
                return _sample_midcap_info(addr=addr, sym="MCLP", price=0.0025, mc=2_500_000.0, liq=40_000.0, vol_1h=5_000.0, vol_5m=80.0)
            eng.client.token_info = _mclp_info
            eng._run_auto_audit(ca_mclp, "hot_search:24h", cfg)
            assert mclp_calls["n"] == 1, "Illiquid MC/LP=62.5x WATCHLIST token was falsely skipped!"

            # Adv #2: _apply_reject_cooldown with >600 entries MUST NOT wipe active cooldowns!
            eng_wipe = RadarEngine(db=db, client=GmgnClient(max_calls_per_min=10, priority_extra=4))
            for wi in range(605):
                eng_wipe._audited_ts[f"W{wi:03d}111111111111111111111111111111111111111"] = 59_950.0  # active 50s ago!
            eng_wipe._apply_reject_cooldown("RPW111111111111111111111111111111111111111", ["Mint authority BELUM renounced"])
            assert len(eng_wipe._audited_ts) >= 605, f"Future timestamp mass-wiped _audited_ts to {len(eng_wipe._audited_ts)}!"

            # Adv #4 & #5: RPC Vault ("Akun #1/Vault") applies 3600s cooldown AND expires existing WATCHLIST row!
            ca_rv = "RVLT111111111111111111111111111111111111111"
            a_rv = evaluate_deep_audit(_sample_midcap_info(addr=ca_rv, sym="RVLT", vol_1h=6_000.0, vol_5m=100.0), None, None, cfg, deferred_security=True)
            a_rv["verdict"] = "WATCHLIST"; a_rv["entry_stage"] = "NONE"
            db.upsert_audit(a_rv)
            orig_rpc2 = eng.rpc_checker.check_token
            try:
                eng.rpc_checker.check_token = lambda url, a: {"passed": False, "reasons": ["RPC On-Chain: Akun #1/Vault pegang 71.0% supply"]}
                eng._run_auto_audit(ca_rv, "trending:6h:midcap", dict(cfg, solana_rpc_url="https://rpc.example"))
                assert db.get_audit(ca_rv)["verdict"] == "EXPIRED", "RPC Pre-Check did not expire existing WATCHLIST row!"
                _re20.time.monotonic = lambda: 61_000.0  # +1000s (> 540s, < 3600s) -> must stay blocked!
                assert eng._enqueue_candidate(ca_rv, "trending:6h:midcap", None, cfg) is False
            finally:
                eng.rpc_checker.check_token = orig_rpc2
        finally:
            _re20.time.monotonic = orig_m20

    print("[TEST 11] 24h VPS Soak 12-Bug + 11 Adversarial Audit + 20h Live Soak + 7 Re-Audit Regressions PASSED")


def test_v433_full_matt_pocock_bug_fixes() -> None:
    """Suite 12: Direct regression verification for every HIGH/MEDIUM/Domain/VPS/HTTP bug fixed in V4.3.3."""
    import live_prices
    import narrative as _narr
    import net_utils
    import socket as _sock
    import subprocess as _subp
    import types

    cfg = dict(DEFAULT_SETTINGS)
    now_i = int(time.time())

    # 1. B-H1: Stale liquidity MUST be dropped when DexScreener omits liquidity.usd (never refresh stale LP with new dexs_ts!)
    pf = LivePriceFeed()
    ca_lp = "LPD1111111111111111111111111111111111111111"
    orig_st = live_prices._get_json_status
    try:
        live_prices._get_json_status = lambda url, timeout=6: (
            [{"baseToken": {"address": ca_lp}, "priceUsd": "0.001", "liquidity": {"usd": 50000}, "marketCap": 1000000}]
            if "dexscreener.com" in url else ({}, 200),
            200,
        )
        r1 = pf.fetch_batch([ca_lp], force_dexs=True)
        assert r1[ca_lp]["liquidity"] == 50000.0
        # Next DexScreener tick omits liquidity & marketCap (e.g. drained/removed pool)
        live_prices._get_json_status = lambda url, timeout=6: (
            [{"baseToken": {"address": ca_lp}, "priceUsd": "0.0005"}]
            if "dexscreener.com" in url else ({}, 200),
            200,
        )
        r2 = pf.fetch_batch([ca_lp], force_dexs=True)
        assert "liquidity" not in r2[ca_lp], f"Stale LP leaked with fresh dexs_ts: {r2[ca_lp]}"
        assert "dexs_mc" not in r2[ca_lp] and "mc" not in r2[ca_lp]

        # Also test Jupiter v3 parsing + SOL_MINT + GeckoTerminal raw ohlcv_list parsing + fetch_dexs_quick 429 breaker (B-M7)
        ca_jup = "JUP1111111111111111111111111111111111111111"
        live_prices._get_json_status = lambda url, timeout=6: (
            {live_prices.SOL_MINT: {"usdPrice": "185.42"}, ca_jup: {"usdPrice": "0.0123", "priceChange24h": "14.5"}}
            if "jup.ag" in url else (
                # Real GeckoTerminal API returns newest-first (descending) ohlcv_list!
                {"data": {"attributes": {"ohlcv_list": [[now_i - 900, 0.012, 0.015, 0.011, 0.014, 7000.0], [now_i - 1800, 0.01, 0.013, 0.009, 0.012, 5000.0]]}}}
                if "geckoterminal.com" in url else (None, 429)
            ),
            200 if ("jup.ag" in url or "geckoterminal.com" in url) else 429,
        )
        rj = pf.fetch_batch([ca_jup], force_dexs=False)
        assert abs(pf.sol_usd - 185.42) < 1e-6 and abs(rj[ca_jup]["price"] - 0.0123) < 1e-9
        pool_gt = "PGT1111111111111111111111111111111111111111"
        bars_gt = pf.fetch_ohlcv_15m(pool_gt, limit=18)
        assert len(bars_gt) == 2 and bars_gt[0]["ts"] < bars_gt[1]["ts"]
        # fetch_dexs_quick triggers 429 breaker -> subsequent call does zero network calls!
        calls_429 = {"n": 0}
        def _count_429(url, timeout=6):
            calls_429["n"] += 1
            return (None, 429)
        live_prices._get_json_status = _count_429
        pf._dexs_cooldown_until = 0.0
        assert pf.fetch_dexs_quick(ca_jup) is None and calls_429["n"] == 1
        assert pf.fetch_dexs_quick(ca_jup) is None and calls_429["n"] == 1, "fetch_dexs_quick bypassed 429 cooldown!"
    finally:
        live_prices._get_json_status = orig_st

    # 2. B-H3: Stage-2 evaluate_sniper_trigger MUST refuse DOWNTREND 12h!
    a_dt = evaluate_deep_audit(_sample_midcap_info(addr="DTN1111111111111111111111111111111111111111", sym="DTN"), _sample_sec(), _sample_holders(), cfg)
    act_dt, note_dt = evaluate_sniper_trigger(
        a_dt, 0.00105, 1_050_000.0, 90_000.0, 4.0, 12, 3, 5000.0,
        [{"ts": now_i - 600, "open": 0.0010, "high": 0.00106, "low": 0.00099, "close": 0.00105, "volume": 5000.0},
         {"ts": now_i - 300, "open": 0.00101, "high": 0.00107, "low": 0.00100, "close": 0.00106, "volume": 6000.0}],
        cfg,
        kline_15m={"support_12h": 0.00090, "resistance_12h": 0.00180, "trend_12h": "DOWNTREND"},
    )
    assert act_dt == "WAIT" and "DOWNTREND" in note_dt, f"Sniper triggered into 12h DOWNTREND: {act_dt} ({note_dt})"

    # 3. B-H7: resolve_public_ips sorts IPv4 BEFORE IPv6 and rejects mixed public+private DNS
    orig_gai = _sock.getaddrinfo
    try:
        _sock.getaddrinfo = lambda h, p, proto=0: [
            (_sock.AF_INET6, _sock.SOCK_STREAM, 6, "", ("2606:4700:4700::1111", 0, 0, 0)),
            (_sock.AF_INET, _sock.SOCK_STREAM, 6, "", ("1.1.1.1", 0)),
        ]
        ips = resolve_public_ips("dualstack.example")
        assert ips == ["1.1.1.1", "2606:4700:4700::1111"], f"Expected IPv4-first ordering, got {ips}"
        _sock.getaddrinfo = lambda h, p, proto=0: [
            (_sock.AF_INET, _sock.SOCK_STREAM, 6, "", ("1.1.1.1", 0)),
            (_sock.AF_INET, _sock.SOCK_STREAM, 6, "", ("127.0.0.1", 0)),
        ]
        assert resolve_public_ips("rebind.example") == [], "Mixed public+loopback DNS must fail closed!"
    finally:
        _sock.getaddrinfo = orig_gai

    # 4. B-M6: Malformed Solana RPC supply/uiAmountString never raises ValueError + cache checked before DNS!
    assert parse_mint_account_info({"result": {"value": {"data": {"parsed": {"type": "mint", "info": {"decimals": 6, "supply": "BAD_NUM"}}}}}})["ok"] is False
    la = parse_largest_accounts({"result": {"value": ["not_a_dict", {"uiAmountString": "NaN"}, {"uiAmountString": "250"}]}}, 1000.0)
    assert la["ok"] is True and abs(la["top1_pct"] - 25.0) < 0.01
    import solana_rpc as _srpc
    rpc_c = _srpc.SolanaRpcPreChecker()
    cached_mint = "7jHGjfwer6d7eMjvPuHJdxpRxsQk7TDZ7BxVyHEFpump"
    cached_url = "https://rpc-cache-test.example"
    with rpc_c._lock:
        rpc_c._cache[f"{cached_url}|{cached_mint}"] = (time.monotonic(), {"ok": True, "renounced_mint": True})
    orig_rpc_pub = _srpc.is_public_host
    try:
        dns_called = {"n": 0}
        def _boom_dns(_h: str) -> bool:
            dns_called["n"] += 1
            raise AssertionError("DNS should not be called on fresh RPC cache hit!")
        _srpc.is_public_host = _boom_dns
        hit_c = rpc_c.check_token(cached_url, cached_mint)
        assert hit_c is not None and hit_c["ok"] is True and dns_called["n"] == 0
    finally:
        _srpc.is_public_host = orig_rpc_pub

    # 5. B-M10: verify_website caches ValueError & uses short TTL (300s) for transient errors
    orig_p = _narr._pinned_http_request
    try:
        _narr._WEB_CACHE.clear()
        calls_v = {"n": 0}
        def _raise_val(*a, **kw):
            calls_v["n"] += 1
            raise ValueError("Too many redirects")
        _narr._pinned_http_request = _raise_val
        assert _narr.verify_website("https://loop-test.example")["status"] == "NONE"
        assert _narr.verify_website("https://loop-test.example")["status"] == "NONE"
        assert calls_v["n"] == 1, "ValueError must be negative-cached!"
        def _raise_to(*a, **kw):
            raise TimeoutError("transient")
        _narr._pinned_http_request = _raise_to
        r_to = _narr.verify_website("https://timeout-test.example")
        assert r_to["status"] == "DEAD" and _narr._WEB_CACHE["https://timeout-test.example"][1] == _narr._WEB_CACHE_TTL_SHORT
    finally:
        _narr._pinned_http_request = orig_p
        _narr._WEB_CACHE.clear()

    # 6. DB / Paper Trading fixes: B-H4 (IEEE-754 float), B-M1 (LP-Drain before TP), B-M8 (Dynamic-SL cap),
    #    DM-1 (72h cleanup preserves paper audits), DM-2 (archive refuses ENTERED), DM-4 (manual close live_price),
    #    DM-5 (single-tick multi-TP single gas), CLOSED_BEP 12h Anti-Revenge, real >=6.0s SL confirm via clock seam,
    #    & backend cross-field settings validation + bool("false")
    with tempfile.TemporaryDirectory() as tmp:
        fake_clk = {"ts": float(now_i), "mono": 1000.0}
        db = RadarDB(os.path.join(tmp, "v433.db"), clock_fn=lambda: fake_clk["ts"], mono_fn=lambda: fake_clk["mono"])

        # Settings: bool("false") -> False & cross-field post_tp1_bep_pct / post_tp1_trailing_mult enforced
        s_upd = db.update_settings({"auto_paper_trade": "false", "tp1_mult": 1.10, "tp2_mult": 1.50, "post_tp1_bep_pct": 15.0, "post_tp1_trailing_mult": 1.90})
        assert s_upd["auto_paper_trade"] is False, 'bool("false") coerced to True!'
        assert s_upd["post_tp1_bep_pct"] < 10.0, f"Cross-field BEP not clamped: {s_upd['post_tp1_bep_pct']}"
        assert 1.10 < s_upd["post_tp1_trailing_mult"] < 1.50

        # B-H4: IEEE-754 cash-capped Equal-Risk trade (avail=41.37, gas=0.35 -> size=41.02 -> needed=41.370000000000005)
        cfg_f = dict(cfg, paper_starting_budget=41.37, scout_size_usd=35.0, gas_fee_usd=0.35, equal_risk_sizing=True, dynamic_support_sl=True, min_sl_pct=15.0, max_sl_pct=24.0)
        ca_f = "FLT1111111111111111111111111111111111111111"
        a_f = evaluate_deep_audit(
            _sample_midcap_info(addr=ca_f, sym="FLT", price=0.0010, mc=1_000_000.0),
            _sample_sec(), _sample_holders(), cfg_f,
            kline_15m_data=[{"ts": float(now_i - i * 900), "open": 0.00095, "high": 0.0012, "low": 0.00089, "close": 0.0010, "volume": 9000.0} for i in range(48, 0, -1)],
        )
        db.upsert_audit(a_f)
        pt_f = db.open_paper_trade(a_f, cfg_f, live_price=0.0010, live_mc=1_000_000.0, live_liq=120_000.0)
        assert pt_f is not None and pt_f["initial_usd"] == 41.02, f"IEEE-754 trap rejected valid trade: {db.last_paper_error}"

        # DM-2: Archiving an ENTERED token MUST be refused!
        assert db.set_archived(ca_f, True) is False and db.get_audit(ca_f)["archived"] == 0

        # Real >= 6.0s SL confirmation via injected mono_fn (no time.sleep!)
        sl_p = pt_f["sl_price"] * 0.99
        u_sl1 = db.update_paper_trade_price(pt_f["id"], sl_p, 850_000.0, settings=cfg_f, sl_min_confirm_sec=6.0)
        assert u_sl1["status"] == "OPEN"
        fake_clk["mono"] += 3.0  # only 3s elapsed -> still OPEN
        u_sl2 = db.update_paper_trade_price(pt_f["id"], sl_p, 850_000.0, settings=cfg_f, sl_min_confirm_sec=6.0)
        assert u_sl2["status"] == "OPEN"
        fake_clk["mono"] += 4.0  # 7s total >= 6.0s -> MUST CLOSE as CLOSED_SL!
        u_sl3 = db.update_paper_trade_price(pt_f["id"], sl_p, 850_000.0, settings=cfg_f, sl_min_confirm_sec=6.0)
        assert u_sl3["status"] == "CLOSED_SL"

        # DM-1: cleanup_old_records() after > 72h MUST preserve audit for ca_f (referenced by paper_trades) while deleting orphan EXPIRED!
        ca_orp = "ORP1111111111111111111111111111111111111111"
        a_orp = evaluate_deep_audit(_sample_midcap_info(addr=ca_orp, sym="ORP"), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(a_orp)
        db.expire_audit(ca_orp, "Old expired")
        fake_clk["ts"] += 90 * 3600  # +90h > 72h
        cln = db.cleanup_old_records()
        assert cln["deleted_expired"] == 1
        assert db.get_audit(ca_orp) is None and db.get_audit(ca_f) is not None, "cleanup_old_records deleted closed Paper Trade audit!"

        # B-M1: LP-Drain ($0 LP rug) runs BEFORE TP1/TP2/TP3 even if price quotes 3.5x!
        cfg_big = dict(cfg, paper_starting_budget=500.0, gas_fee_usd=0.35)
        ca_rug = "RUG1111111111111111111111111111111111111111"
        a_rug = evaluate_deep_audit(_sample_midcap_info(addr=ca_rug, sym="RUG"), _sample_sec(), _sample_holders(), cfg_big)
        db.upsert_audit(a_rug)
        pt_rug = db.open_paper_trade(a_rug, cfg_big, live_price=0.001, live_mc=1_000_000.0, live_liq=100_000.0)
        u_rug = db.update_paper_trade_price(pt_rug["id"], 0.0035, 3_500_000.0, settings=cfg_big, live_liq=0.0)
        assert u_rug["status"] == "CLOSED_LP_DRAIN" and u_rug["tp1_hit"] == 0, f"Booked fake TP on $0 LP rug: {u_rug['status']}"

        # DM-5: Single-tick TP1+TP2+TP3 cascade charges gas ONCE (entry gas + 1 exit gas = 2 * gas_fee)
        ca_moon = "MNN1111111111111111111111111111111111111111"
        a_moon = evaluate_deep_audit(_sample_midcap_info(addr=ca_moon, sym="MNN"), _sample_sec(), _sample_holders(), cfg_big)
        db.upsert_audit(a_moon)
        pt_moon = db.open_paper_trade(a_moon, cfg_big, live_price=0.001, live_mc=1_000_000.0, live_liq=100_000.0)
        u_moon = db.update_paper_trade_price(pt_moon["id"], pt_moon["tp3_price"] * 1.05, 4_000_000.0, settings=cfg_big, live_liq=100_000.0)
        assert u_moon["status"] == "CLOSED_TP3" and abs(u_moon["fee_usd"] - 0.70) < 1e-6, f"Triple-charged gas: {u_moon['fee_usd']}"

        # Phase 1 F-08a (ENG-P1-04): Profitable CLOSED_BEP (#28 CLAUDIA / #29 SLEEPCAT) MUST NOT trigger 12h Anti-Revenge!
        ca_bep = "BEP1111111111111111111111111111111111111111"
        a_bep = evaluate_deep_audit(_sample_midcap_info(addr=ca_bep, sym="PUNCH"), _sample_sec(), _sample_holders(), cfg_big)
        db.upsert_audit(a_bep)
        pt_bep = db.open_paper_trade(a_bep, cfg_big, live_price=0.001, live_mc=1_000_000.0, live_liq=120_000.0)
        db.update_paper_trade_price(pt_bep["id"], pt_bep["tp1_price"] * 1.02, 1_500_000.0, settings=cfg_big, live_liq=120_000.0)
        u_bep = db.update_paper_trade_price(pt_bep["id"], pt_bep["entry_price"] * 1.02, 1_020_000.0, settings=cfg_big, live_liq=120_000.0)
        assert u_bep["status"] == "CLOSED_BEP" and db._trade_net_pnl(u_bep) > 0
        assert db.in_revenge_cooldown(ca_bep, 12.0)[0] is False, "Positive-PnL CLOSED_BEP should NOT trigger 12h Anti-Revenge (F-08a)!"

        # DM-4: close_paper_trade_manual executes at fresh live_price (not stale DB current_price!)
        ca_mc = "MCL1111111111111111111111111111111111111111"
        a_mc = evaluate_deep_audit(_sample_midcap_info(addr=ca_mc, sym="MCL"), _sample_sec(), _sample_holders(), cfg_big)
        db.upsert_audit(a_mc)
        pt_mc = db.open_paper_trade(a_mc, cfg_big, live_price=0.001, live_mc=1_000_000.0, live_liq=120_000.0)
        cl_mc = db.close_paper_trade_manual(pt_mc["id"], settings=cfg_big, live_liq=120_000.0, live_price=0.0015, live_mc=1_500_000.0)
        assert cl_mc["status"] == "CLOSED_MANUAL" and abs(cl_mc["current_price"] - 0.0015) < 1e-9 and db._trade_net_pnl(cl_mc) > 10.0

        # 7. B-H5 (Confluence wakeup preservation + boost) & B-M9 (Force trigger open_paper=True even when auto_paper_trade=False)
        eng = RadarEngine(db=db, client=GmgnClient(max_calls_per_min=10, priority_extra=4))
        ca_q1 = "QQ11111111111111111111111111111111111111111"
        eng._enqueue_candidate(ca_q1, "watchlist:velocity_spike", None, cfg_big, base_prio=70.0)
        eng._enqueue_candidate(ca_q1, "trending:6h:midcap", None, cfg_big, base_prio=130.0)
        popped_a, popped_tag = eng._pop_highest_priority()
        assert popped_a == ca_q1 and "velocity_spike" in popped_tag and "(+1x)" in popped_tag, f"Wakeup tag lost: {popped_tag}"

        ca_q2 = "QQ21111111111111111111111111111111111111111"
        eng._enqueue_candidate(ca_q2, "trending:6h:midcap", None, cfg_big, base_prio=130.0)
        p_before = eng._queued_prio[ca_q2]
        eng._enqueue_candidate(ca_q2, "dexs:midcap", None, cfg_big, base_prio=28.0)
        assert eng._queued_prio[ca_q2] >= p_before + 31.9, "Confluence +32 boost lost on lower-prio second source!"

        # B-M9: force_trigger_sniper(open_paper=True) opens Paper Trade even when auto_paper_trade=False
        db.update_settings({"auto_paper_trade": False, "paper_starting_budget": 500.0})
        ca_ft = "FTR1111111111111111111111111111111111111111"
        a_ft = evaluate_deep_audit(_sample_midcap_info(addr=ca_ft, sym="FTR"), _sample_sec(), _sample_holders(), cfg_big)
        a_ft["verdict"] = "SCOUT_PASS"; a_ft["entry_stage"] = "ARMED"
        db.upsert_audit(a_ft)
        eng.price_feed.prices[ca_ft] = {"price": 0.001, "mc": 1_000_000.0, "liquidity": 120_000.0, "dexs_ts": now_i, "ts": now_i}
        ft_res = eng.force_trigger_sniper(ca_ft, open_paper=True)
        assert ft_res["ok"] and ft_res["paper_trade"] is not None, f"Force trigger blocked by auto_paper_trade=False: {ft_res}"

        # 8. B-H2 (Auth lockout eviction immunity) & B-M4 (multi-header XFF) & B-M3 (/api/paper/open blocks Dicoret EXPIRED)
        #    & HTTP POST happy paths + malformed JSON 400 + /api/diagnostics + /healthz
        httpd = RadarHTTPServer(("127.0.0.1", 0), RadarHandler, engine=eng, db=db, auth_user="admin", auth_pass="secret123")
        port = httpd.server_address[1]
        t_srv = threading.Thread(target=httpd.serve_forever, daemon=True)
        t_srv.start()
        try:
            auth_ok = "Basic " + base64.b64encode(b"admin:secret123").decode()
            auth_bad = "Basic " + base64.b64encode(b"admin:wrong").decode()

            # B-H2: Seed locked-out attacker + 205 single-fail IPs -> attacker MUST remain locked out (429)!
            now_m = time.monotonic()
            with httpd._auth_lock:
                httpd._auth_fails["198.51.100.99"] = (0, now_m + 30.0, now_m)
                for i in range(205):
                    httpd._auth_fails[f"203.0.113.{i % 250}:{i}"] = (1, 0.0, now_m - 10.0)
            req_trig = urllib.request.Request(f"http://127.0.0.1:{port}/api/health", headers={"Authorization": auth_bad, "X-Forwarded-For": "198.51.100.1"})
            try:
                urllib.request.urlopen(req_trig, timeout=5)
            except urllib.error.HTTPError as e:
                assert e.code == 401
            assert "198.51.100.99" in httpd._auth_fails, "Actively locked-out attacker IP was evicted!"

            # GET /api/diagnostics & /healthz
            req_diag = urllib.request.Request(f"http://127.0.0.1:{port}/api/diagnostics", headers={"Authorization": auth_ok})
            with urllib.request.urlopen(req_diag, timeout=5) as resp:
                diag = json.loads(resp.read().decode())
                assert diag["ok"] is True and diag["version"] == APP_VERSION and "caches" in diag and "db" in diag

            # Malformed JSON -> HTTP 400 (not silent 200 ok!)
            req_bad_j = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/settings",
                data=b"{bad json",
                headers={"Authorization": auth_ok, "Content-Type": "application/json", "X-DNSBP-Req": "1"},
                method="POST",
            )
            try:
                urllib.request.urlopen(req_bad_j, timeout=5)
                raise AssertionError("Malformed JSON should have returned 400")
            except urllib.error.HTTPError as e:
                assert e.code == 400

            # B-M3: /api/paper/open blocks EXPIRED token whose expired_reason starts with "Dicoret"
            ca_kil = "KIL1111111111111111111111111111111111111111"
            a_kil = evaluate_deep_audit(_sample_midcap_info(addr=ca_kil, sym="KIL"), _sample_sec(), _sample_holders(), cfg_big)
            db.upsert_audit(a_kil)
            db.expire_audit(ca_kil, "Dicoret saat Re-Audit: Bundler 45%")
            req_open_k = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/paper/open",
                data=json.dumps({"address": ca_kil}).encode(),
                headers={"Authorization": auth_ok, "Content-Type": "application/json", "X-DNSBP-Req": "1"},
                method="POST",
            )
            try:
                urllib.request.urlopen(req_open_k, timeout=5)
                raise AssertionError("POST /api/paper/open allowed Dicoret EXPIRED token!")
            except urllib.error.HTTPError as e:
                assert e.code == 400

            # Re-Audit Fix #5: restore_audit on a kill-switched token MUST set fail_closed=True so 1-click Pulihkan cannot bypass B-M3!
            restored_kil = db.restore_audit(ca_kil)
            assert restored_kil is not None and restored_kil["verdict"] == "WATCHLIST"
            assert bool((restored_kil.get("detail") or {}).get("fail_closed")) is True
            assert (restored_kil.get("detail") or {}).get("hold_tag") == "WAJIB RE-AUDIT"
            try:
                urllib.request.urlopen(req_open_k, timeout=5)
                raise AssertionError("POST /api/paper/open allowed restored kill-switched token without Re-Audit!")
            except urllib.error.HTTPError as e:
                assert e.code == 400
        finally:
            httpd.shutdown()
            httpd.server_close()

        # Re-Audit Fix #6: update_settings preserves adaptive-TP post_tp1_trailing_mult (e.g. 1.35x when adaptive_tp_by_mc=True)
        cfg_adp = db.update_settings({"adaptive_tp_by_mc": True, "tp1_mult": 1.4, "tp2_mult": 2.0, "post_tp1_trailing_mult": 1.35})
        assert abs(cfg_adp["post_tp1_trailing_mult"] - 1.35) < 1e-6, f"Clobbered adaptive trailing mult: {cfg_adp['post_tp1_trailing_mult']}"
        cfg_fix = db.update_settings({"adaptive_tp_by_mc": False, "tp1_mult": 1.4, "tp2_mult": 2.0, "post_tp1_trailing_mult": 1.35})
        assert cfg_fix["post_tp1_trailing_mult"] > 1.4, f"Fixed-TP trailing mult should be clamped above tp1: {cfg_fix['post_tp1_trailing_mult']}"

        # Re-Audit Fix #1 (CRITICAL): B-M2 CEX Catch-22 breaker in _run_auto_audit MUST NOT crash with TypeError!
        ca_cex = "CEX1111111111111111111111111111111111111111"
        k15_cex = _make_candles_15m("up", base=0.0022, n=48)
        info_cex = _sample_midcap_info(
            addr=ca_cex, sym="CEXM", mc=2_500_000.0, price=k15_cex[-1]["close"],
            liq=300_000.0, vol_1h=95_000.0, vol_5m=9_500.0, holders=1800, sm=6, kol=0, vis=18,
        )
        c_cex = GmgnClient(max_calls_per_min=10, priority_extra=4)
        c_cex.token_info = lambda a, **kw: info_cex if a == ca_cex else None
        c_cex.token_security = lambda a, **kw: _sample_sec()
        c_cex.token_holders = lambda a, **kw: _sample_holders(with_cex=True)
        eng_cex = RadarEngine(db=db, client=c_cex)
        eng_cex._build_narrative = lambda info, cfg: {"category": "Utility", "web_status": "LIVE_PRODUCT", "score_delta": 6, "ct_confluence": False}
        eng_cex.price_feed.fetch_ohlcv_15m = lambda pool, limit=64: k15_cex
        eng_cex.price_feed.fetch_dexs_quick = lambda a: {
            "price": k15_cex[-1]["close"], "mc": 2_500_000.0, "liquidity": 300_000.0, "vol_1h": 95_000.0, "vol_6h": 280_000.0,
        }
        eng_cex._run_auto_audit(ca_cex, "test_bm2", cfg_big)
        saved_cex = db.get_audit(ca_cex)
        assert saved_cex is not None and not bool((saved_cex.get("detail") or {}).get("deferred_security")), (
            f"B-M2 CEX Catch-22 breaker failed to promote established CEX mid-cap: {saved_cex}"
        )
        assert "MEXC" in ((saved_cex.get("detail") or {}).get("cex_names") or [])

        # Re-Audit Fix #11: net_utils.pinned_http_request rejects explicit :0 port
        try:
            net_utils.pinned_http_request("https://example.com:0/", resolve_ips_fn=lambda h: ["93.184.216.34"])
            raise AssertionError("Explicit :0 port should have been rejected!")
        except ValueError as ve:
            assert "port" in str(ve).lower()

        # Re-Audit Fix #9: gmgn_client prefers largest valid JSON array over tiny stray `{}` log prefix
        gc_parse = GmgnClient(max_calls_per_min=10, priority_extra=4)
        orig_subp_run = _subp.run
        try:
            _subp.run = lambda *a, **kw: types.SimpleNamespace(
                returncode=0,
                stdout='[warn] {"meta":1}\n[{"address":"A1","symbol":"ONE"},{"address":"A2","symbol":"TWO"}]',
                stderr="",
            )
            parsed_arr = gc_parse._exec_cli(["market", "hot"], "test_arr", priority=True, cache_ttl=0.0)
            assert isinstance(parsed_arr, list) and len(parsed_arr) == 2 and parsed_arr[0]["symbol"] == "ONE"
        finally:
            _subp.run = orig_subp_run

        # B-M4: Multi-header X-Forwarded-For reads ALL header occurrences via get_all
        class _MultiHdr:
            def get_all(self, k):
                return ["10.0.0.1", "203.0.113.55"] if k == "X-Forwarded-For" else []
            def get(self, k, d=None):
                return "10.0.0.1" if k == "X-Forwarded-For" else d
        dummy_h = types.SimpleNamespace(client_address=("127.0.0.1", 1234), headers=_MultiHdr())
        assert RadarHandler._client_ip(dummy_h) == "203.0.113.55"

    print("[TEST 12] V4.3.3 Full Matt Pocock Bug-Fix, Hardening, Clock Seam & HTTP Contract Suite PASSED")


def test_v434_superpowers_zero_bug_regressions() -> None:
    """Suite 13 (Superpowers TDD): Failing-first regression suite for every HIGH/MEDIUM/LOW bug from the V4.3.3 Matt Pocock re-audit."""
    import net_utils
    import solana_rpc

    cfg = dict(DEFAULT_SETTINGS)
    now_i = int(time.time())

    # 1. MEDIUM-1 & LOW-1: SSRF guard MUST reject multicast, RFC 6052 NAT64 & IPv6 Site-Local (fec0::/10)
    for bad_host in ("224.0.0.1", "239.255.255.250", "ff02::1", "64:ff9b::169.254.169.254", "64:ff9b:1::127.0.0.1", "fec0::1", "fec0:0:0:ffff::1"):
        assert net_utils.resolve_public_ips(bad_host) == [], f"SSRF bypass allowed {bad_host}"
    rpc_s = solana_rpc.SolanaRpcPreChecker()
    # Public status() exercises check_dns=False literal path directly (cannot be masked by is_public_host!)
    assert rpc_s.status("http://[64:ff9b::169.254.169.254]/")["configured"] is False
    assert rpc_s.status("http://224.0.0.1/")["configured"] is False
    assert rpc_s.status("http://[fec0::1]/")["configured"] is False

    # 1b. LOW-4: pinned_http_request MUST bracket IPv6 literals in Host header (RFC 9110 §7.2)!
    seen_hosts: list[str] = []
    class _FakeIPv6Resp:
        status = 200
        def __init__(self) -> None: self._sent = False
        def getheader(self, _k: str, _d: str = "") -> str: return ""
        def read(self, _n: int = -1) -> bytes:
            if self._sent:
                return b""
            self._sent = True
            return b"ok"
    class _FakeIPv6Conn:
        sock = None
        def __init__(self, *_a: Any, **_kw: Any) -> None: pass
        def request(self, _m: str, _p: str, body: Any = None, headers: Any = None) -> None:
            seen_hosts.append((headers or {}).get("Host", ""))
        def getresponse(self) -> Any: return _FakeIPv6Resp()
        def close(self) -> None: pass
    orig_pin_cls = net_utils.PinnedHTTPSConnection
    try:
        net_utils.PinnedHTTPSConnection = _FakeIPv6Conn  # type: ignore[misc,assignment]
        st_v6, _ = net_utils.pinned_http_request(
            "https://[2606:4700:4700::1111]/health",
            resolve_ips_fn=lambda h: ["2606:4700:4700::1111"],
        )
        assert st_v6 == 200 and seen_hosts == ["[2606:4700:4700::1111]"], f"Unbracketed IPv6 Host header: {seen_hosts}"
    finally:
        net_utils.PinnedHTTPSConnection = orig_pin_cls

    # 1c. LOW-3: evaluate_deep_audit with min_vol_5m=0 & $0 5m vol MUST NOT return empty reasons/yellow_flags on VOL_SEPI WATCHLIST!
    info_vs0 = _sample_midcap_info(addr="VS01111111111111111111111111111111111111111", sym="VS0", price=0.0010, mc=1_000_000.0, vol_5m=0.0)
    info_vs0["price"]["buys_5m"] = 0
    info_vs0["price"]["sells_5m"] = 0
    res_vs0 = evaluate_deep_audit(info_vs0, _sample_sec(), _sample_holders(), dict(cfg, min_vol_5m=0.0))
    assert res_vs0["verdict"] == "WATCHLIST" and res_vs0["hold_tag"] == "VOL SEPI"
    assert len(res_vs0["reasons"]) > 0, f"LOW-3 empty reasons on VOL_SEPI WATCHLIST: {res_vs0}"
    assert len(res_vs0["detail"]["yellow_flags"]) > 0, f"LOW-3 empty yellow_flags on VOL_SEPI WATCHLIST: {res_vs0['detail']}"

    # 2. MEDIUM-3: evaluate_deep_audit MUST NOT use broken 6h support when price <= recent_support_6h!
    k15_brk = _make_candles_15m("up", base=0.0010, n=48)
    # Build synthetic candles where 12h support=0.0010, 6h support=0.0015, and current live price=0.00148 (+48% above 12h sup!)
    for idx_c, c in enumerate(k15_brk):
        if idx_c < 24:
            c["open"], c["high"], c["low"], c["close"] = 0.00102, 0.00120, 0.00100, 0.00118
        else:
            c["open"], c["high"], c["low"], c["close"] = 0.00155, 0.00175, 0.00150, 0.00160
    info_brk = _sample_midcap_info(addr="BRK1111111111111111111111111111111111111111", sym="BRK", price=0.00148, mc=1_480_000.0)
    res_brk = evaluate_deep_audit(info_brk, _sample_sec(), _sample_holders(with_cex=True), cfg, kline_15m_data=k15_brk)
    assert res_brk["detail"]["overextended_guard"] is True, f"Broken 6h support bypassed overextended_guard: {res_brk['detail']}"
    assert res_brk["entry_stage"] != "ENTRY_TRIGGERED", "Broken 6h support emitted ENTRY_TRIGGERED while +48% above 12h support!"

    # 3. B-M8: Dynamic-SL fallback in open_paper_trade MUST respect min(min_sl_pct, sl_pct)
    with tempfile.TemporaryDirectory() as tmp:
        fake_now = [float(now_i)]
        fake_mono = [1000.0]
        db = RadarDB(os.path.join(tmp, "v434.db"), clock_fn=lambda: int(fake_now[0]), mono_fn=lambda: fake_mono[0])
        cfg_big = db.update_settings({"paper_starting_budget": 1000.0, "max_open_paper": 10})

        # 3. B-M8 (LOW-2 non-vacuous): Dynamic-SL fallback branch (kline_15m=None) MUST respect eff_min_s=min(min_sl_pct, sl_pct)!
        cfg_bm8 = dict(cfg_big, min_sl_pct=15.0, max_sl_pct=24.0, sl_pct=10.0, dynamic_support_sl=True, slippage_pct=0.0, dynamic_slippage=False)
        ca_bm8 = "BM81111111111111111111111111111111111111111"
        a_bm8 = evaluate_deep_audit(_sample_midcap_info(addr=ca_bm8, sym="BM8", price=0.0010, mc=1_000_000.0), _sample_sec(), _sample_holders(), cfg_bm8)
        a_bm8["detail"]["kline_15m"] = None  # Force else-branch in db.py open_paper_trade
        a_bm8["detail"]["plan"] = {"sl_price": 0.00089, "sl_source": "SUPPORT_12H"}  # -11% (between -10% eff_min_s and -15% min_sl_pct!)
        db.upsert_audit(a_bm8)
        pt_bm8 = db.open_paper_trade(a_bm8, cfg_bm8, live_price=0.0010, live_mc=1_000_000.0, live_liq=120_000.0)
        assert pt_bm8 is not None
        assert abs(pt_bm8["sl_price"] - 0.00089) < 1e-9, f"B-M8 fallback rejected valid -11% SUPPORT_12H SL: got {pt_bm8['sl_price']}"
        db.close_paper_trade_manual(pt_bm8["id"], cfg_bm8)

        # 4. HIGH-1 Path A & B: Kill-switched ENTERED re-audit & CLOSED_LP_DRAIN MUST block re-entry after close & mark fail_closed on restore!
        eng = RadarEngine(db=db, client=GmgnClient(max_calls_per_min=10, priority_extra=4))
        ca_h1a = "H1A1111111111111111111111111111111111111111"
        a_h1a = evaluate_deep_audit(_sample_midcap_info(addr=ca_h1a, sym="H1A", price=0.0010, mc=1_000_000.0), _sample_sec(), _sample_holders(), cfg_big)
        db.upsert_audit(a_h1a)
        pt_h1a = db.open_paper_trade(a_h1a, cfg_big, live_price=0.0010, live_mc=1_000_000.0, live_liq=120_000.0)
        assert pt_h1a is not None
        # Simulate kill-switch Re-Audit on OPEN position (saves red_flags + reaudit_warning on ENTERED row)
        a_h1a_bad = evaluate_deep_audit(_sample_midcap_info(addr=ca_h1a, sym="H1A", price=0.0010, mc=1_000_000.0), dict(_sample_sec(), renounced_mint=False), _sample_holders(), cfg_big)
        assert a_h1a_bad["verdict"] == "REJECTED"
        a_h1a_bad.setdefault("detail", {})["reaudit_warning"] = a_h1a_bad["reasons"][0]
        assert db.upsert_audit(a_h1a_bad, only_if_open_paper=True) is True
        # Close the position -> audit transitions to EXPIRED ("Selesai Paper Trade: ...")
        db.close_paper_trade_manual(pt_h1a["id"], cfg_big, live_price=0.0010, live_mc=1_000_000.0, live_liq=120_000.0)
        ok_h1a, res_h1a = eng.open_manual_paper_trade(ca_h1a)
        assert not ok_h1a, f"HIGH-1 Path A allowed manual Paper Trade on kill-switched token after close: {res_h1a}"
        rest_h1a = db.restore_audit(ca_h1a)
        assert rest_h1a is not None and bool((rest_h1a.get("detail") or {}).get("fail_closed")) is True
        assert (rest_h1a.get("detail") or {}).get("hold_tag") == "WAJIB RE-AUDIT"

        # HIGH-1 Path B: CLOSED_LP_DRAIN blocks manual re-entry even if remaining LP >= min_liq * 0.85
        ca_h1b = "H1B1111111111111111111111111111111111111111"
        a_h1b = evaluate_deep_audit(_sample_midcap_info(addr=ca_h1b, sym="H1B", price=0.0010, mc=1_000_000.0, liq=200_000.0), _sample_sec(), _sample_holders(), cfg_big)
        db.upsert_audit(a_h1b)
        pt_h1b = db.open_paper_trade(a_h1b, cfg_big, live_price=0.0010, live_mc=1_000_000.0, live_liq=200_000.0)
        assert pt_h1b is not None
        u_lpd = db.update_paper_trade_price(pt_h1b["id"], 0.0010, 1_000_000.0, live_liq=60_000.0, settings=cfg_big)
        assert u_lpd is not None and u_lpd["status"] == "CLOSED_LP_DRAIN"
        ok_h1b, res_h1b = eng.open_manual_paper_trade(ca_h1b)
        assert not ok_h1b, f"HIGH-1 Path B allowed manual Paper Trade after CLOSED_LP_DRAIN: {res_h1b}"
        rest_h1b = db.restore_audit(ca_h1b)
        assert rest_h1b is not None and bool((rest_h1b.get("detail") or {}).get("fail_closed")) is True

        # 5. HIGH-2: open_manual_paper_trade & force_trigger_sniper MUST use fresh price & mc from fetch_dexs_quick (never stale DB price!)
        ca_h2 = "H2S1111111111111111111111111111111111111111"
        a_h2 = evaluate_deep_audit(_sample_midcap_info(addr=ca_h2, sym="H2S", price=0.0010, mc=1_000_000.0, liq=120_000.0), _sample_sec(), _sample_holders(), cfg_big)
        db.upsert_audit(a_h2)
        db.expire_audit(ca_h2, "Jendela Entry Siap berakhir")
        # Stale price_feed entry (>180s old) at $1M while live DexS crashed to $180K (below mc_min * 0.90 = $225K)
        eng.price_feed.prices[ca_h2] = {"price": 0.0010, "mc": 1_000_000.0, "liquidity": 120_000.0, "ts": now_i - 600, "dexs_ts": now_i - 600}
        eng.price_feed.fetch_dexs_quick = lambda a: {"price": 0.00018, "mc": 180_000.0, "liquidity": 40_000.0} if a == ca_h2 else None
        ok_h2, res_h2 = eng.open_manual_paper_trade(ca_h2)
        assert not ok_h2, f"HIGH-2 opened crashed $180K token at stale $1M DB price: {res_h2}"

        # Same for force_trigger_sniper: fresh crashed quote must block promotion!
        ca_h2f = "H2F1111111111111111111111111111111111111111"
        a_h2f = evaluate_deep_audit(_sample_midcap_info(addr=ca_h2f, sym="H2F", price=0.0010, mc=1_000_000.0, liq=120_000.0), _sample_sec(), _sample_holders(), cfg_big)
        a_h2f["verdict"] = "SCOUT_PASS"; a_h2f["entry_stage"] = "ARMED"
        db.upsert_audit(a_h2f)
        eng.price_feed.prices[ca_h2f] = {"price": 0.0010, "mc": 1_000_000.0, "ts": now_i - 600}
        eng.price_feed.fetch_dexs_quick = lambda a: {"price": 0.00015, "mc": 150_000.0, "liquidity": 40_000.0} if a == ca_h2f else None
        ft_h2 = eng.force_trigger_sniper(ca_h2f, open_paper=True)
        assert not ft_h2["ok"], f"HIGH-2 force_trigger promoted crashed $150K token at stale $1M: {ft_h2}"

        # 5b. MEDIUM-2: Fail-closed when audit is stale (>180s) AND fetch_dexs_quick returns None (delisted/429)!
        ca_m2s = "M2S1111111111111111111111111111111111111111"
        a_m2s = evaluate_deep_audit(_sample_midcap_info(addr=ca_m2s, sym="M2S", price=0.0010, mc=1_000_000.0, liq=120_000.0), _sample_sec(), _sample_holders(), cfg_big)
        db.upsert_audit(a_m2s)
        db.expire_audit(ca_m2s, "Jendela Entry Siap berakhir")
        with db._lock, db._conn() as conn:
            conn.execute("UPDATE audits SET updated_ts=?, quote_ts=? WHERE address=?", (int(fake_now[0]) - 14400, int(fake_now[0]) - 14400, ca_m2s))
        eng.price_feed.prices.pop(ca_m2s, None)
        eng.price_feed.fetch_dexs_quick = lambda a: None
        ok_m2s, res_m2s = eng.open_manual_paper_trade(ca_m2s)
        assert not ok_m2s, f"MEDIUM-2 failed open on stale EXPIRED audit when DexS returned None: {res_m2s}"
        # Even if Jupiter has fresh price while live LP is unknown and DexS returns None on a 4h-old audit, MUST fail closed!
        eng.price_feed.prices[ca_m2s] = {"price": 0.0010, "ts": now_i}
        ok_m2s_lp, res_m2s_lp = eng.open_manual_paper_trade(ca_m2s)
        assert not ok_m2s_lp, f"MEDIUM-2 substituted 4h-old DB LP when live LP unavailable: {res_m2s_lp}"
        # Same fail-closed check for force_trigger_sniper on stale ARMED audit when DexS returns None!
        ca_m2f = "M2F1111111111111111111111111111111111111111"
        a_m2f = evaluate_deep_audit(_sample_midcap_info(addr=ca_m2f, sym="M2F", price=0.0010, mc=1_000_000.0, liq=120_000.0), _sample_sec(), _sample_holders(), cfg_big)
        a_m2f["verdict"] = "SCOUT_PASS"; a_m2f["entry_stage"] = "ARMED"
        db.upsert_audit(a_m2f)
        with db._lock, db._conn() as conn:
            conn.execute("UPDATE audits SET updated_ts=?, quote_ts=? WHERE address=?", (int(fake_now[0]) - 14400, int(fake_now[0]) - 14400, ca_m2f))
        eng.price_feed.prices.pop(ca_m2f, None)
        ft_m2f = eng.force_trigger_sniper(ca_m2f, open_paper=True)
        assert not ft_m2f["ok"], f"MEDIUM-2 force_trigger failed open on stale ARMED audit when DexS returned None: {ft_m2f}"

        # 5c. MEDIUM-1: Re-auditing manually archived SCOUT_PASS (unarchived_now) MUST reset signal_price & peak_price!
        ca_ua = "UAT1111111111111111111111111111111111111111"
        a_ua1 = evaluate_deep_audit(_sample_midcap_info(addr=ca_ua, sym="UAT", price=0.0010, mc=1_000_000.0, liq=120_000.0), _sample_sec(), _sample_holders(), cfg_big)
        a_ua1["verdict"] = "SCOUT_PASS"; a_ua1["entry_stage"] = "ARMED"
        db.upsert_audit(a_ua1)
        assert db.set_archived(ca_ua, True) is True
        a_ua2 = evaluate_deep_audit(_sample_midcap_info(addr=ca_ua, sym="UAT", price=0.0005, mc=500_000.0, liq=90_000.0), _sample_sec(), _sample_holders(), cfg_big)
        a_ua2["verdict"] = "SCOUT_PASS"; a_ua2["entry_stage"] = "ARMED"; a_ua2["source_tag"] = "manual_audit"
        assert db.upsert_audit(a_ua2) is True
        row_ua = db.get_audit(ca_ua)
        assert row_ua is not None and row_ua["archived"] == 0
        assert abs(row_ua["signal_price"] - 0.0005) < 1e-9, f"MEDIUM-1 preserved stale pre-archive signal_price={row_ua['signal_price']}"
        assert abs(row_ua["peak_price"] - 0.0005) < 1e-9, f"MEDIUM-1 preserved stale pre-archive peak_price={row_ua['peak_price']}"
        dec_ua, note_ua = evaluate_sniper_trigger(row_ua, 0.00051, 510_000.0, 90_000.0, 2.0, 12, 4, 5000.0, None, cfg_big)
        assert dec_ua != "DISARM", f"MEDIUM-1 disarmed brand-new unarchived setup against stale price: {note_ua}"

        # 5d. LOW-5: Opening manual Paper Trade from tolerance-band _manual_cache over stale EXPIRED DB row MUST sync fresh forensics!
        ca_l5 = "L5S1111111111111111111111111111111111111111"
        a_l5_old = evaluate_deep_audit(_sample_midcap_info(addr=ca_l5, sym="L5S", price=0.0010, mc=1_000_000.0, liq=120_000.0), _sample_sec(), _sample_holders(), cfg_big)
        a_l5_old["score"] = 66
        a_l5_old["detail"]["red_flags"] = ["Old stale flag"]
        a_l5_old["detail"]["reaudit_warning"] = "Old stale warning"
        db.upsert_audit(a_l5_old)
        db.expire_audit(ca_l5, "Selesai Paper Trade: CLOSED_SL")
        a_l5_new = evaluate_deep_audit(_sample_midcap_info(addr=ca_l5, sym="L5S", price=0.00024, mc=240_000.0, liq=80_000.0), _sample_sec(), _sample_holders(), cfg_big)
        a_l5_new["verdict"] = "WATCHLIST"; a_l5_new["score"] = 92; a_l5_new["updated_ts"] = int(fake_now[0]) + 5
        a_l5_new["detail"]["red_flags"] = []; a_l5_new["detail"].pop("reaudit_warning", None)
        with eng._state_lock:
            eng._manual_cache[ca_l5] = a_l5_new
        eng.price_feed.prices[ca_l5] = {"price": 0.00024, "mc": 240_000.0, "liquidity": 80_000.0, "ts": now_i, "dexs_ts": now_i}
        ok_l5, res_l5 = eng.open_manual_paper_trade(ca_l5)
        assert ok_l5, f"LOW-5 manual open from tolerance-band cache failed: {res_l5}"
        row_l5 = db.get_audit(ca_l5)
        assert row_l5 is not None and row_l5["verdict"] == "ENTERED" and row_l5["score"] == 92, f"LOW-5 discarded fresh manual_cache forensics: {row_l5}"
        assert not (row_l5.get("detail") or {}).get("red_flags"), f"LOW-5 left stale red_flags on ENTERED row: {row_l5.get('detail')}"
        assert not (row_l5.get("detail") or {}).get("reaudit_warning"), f"LOW-5 left stale reaudit_warning on ENTERED row: {row_l5.get('detail')}"
        db.close_paper_trade_manual(res_l5["trade"]["id"], cfg_big, live_price=0.00024, live_mc=240_000.0, live_liq=80_000.0)

        # 6. MEDIUM-2: Losing CLOSED_TRAILING gap-down applies panic slippage AND triggers Anti-Revenge cooldown!
        ca_m2 = "M2T1111111111111111111111111111111111111111"
        cfg_m2 = dict(cfg_big, revenge_cooldown_hours=12.0, adaptive_tp_by_mc=True)
        a_m2 = evaluate_deep_audit(_sample_midcap_info(addr=ca_m2, sym="M2T", price=0.0070, mc=7_000_000.0, liq=400_000.0), _sample_sec(), _sample_holders(), cfg_m2)
        db.upsert_audit(a_m2)
        pt_m2 = db.open_paper_trade(a_m2, cfg_m2, live_price=0.0070, live_mc=7_000_000.0, live_liq=150_000.0)
        assert pt_m2 is not None
        ep_m2 = pt_m2["entry_price"]
        # Hit TP1 (1.25x) & arm post-TP1 trailing (1.56x)
        u_m2_1 = db.update_paper_trade_price(pt_m2["id"], ep_m2 * 1.58, 11_000_000.0, live_liq=150_000.0, settings=cfg_m2)
        assert u_m2_1 is not None and u_m2_1["tp1_hit"] == 1 and u_m2_1["trailing_stop_price"] > 0
        # Flash-crash to 0.25x -> closes CLOSED_TRAILING at net loss WITH panic slippage AND triggers Anti-Revenge!
        realized_before = float(u_m2_1["realized_usd"])
        u_m2_2 = db.update_paper_trade_price(pt_m2["id"], ep_m2 * 0.25, 1_750_000.0, live_liq=150_000.0, settings=cfg_m2)
        assert u_m2_2 is not None and u_m2_2["status"] == "CLOSED_TRAILING"
        # Known-good literal check: 0.25x exit on remaining 50% of $35 ($4.375) with panic slippage (~2.506% -> $4.2654, NOT non-panic $4.3091!)
        exit_proceeds = float(u_m2_2["realized_usd"]) - realized_before
        assert abs(exit_proceeds - 4.2654) < 0.001, f"CLOSED_TRAILING gap-down exit proceeds mismatch (expected ~$4.2654): {exit_proceeds}"
        assert db._trade_net_pnl(u_m2_2) < 0
        assert ca_m2 in db.get_revenge_cooldown_map([ca_m2], 12.0), "Losing CLOSED_TRAILING did not trigger Anti-Revenge!"
        assert db.open_paper_trade(a_m2, cfg_m2, live_price=ep_m2, live_mc=7_000_000.0, live_liq=150_000.0, is_auto=True) is None

        # 7. Domain #4 & #5: Archived SCOUT_PASS shows live_status="ARCHIVED" & force_trigger rejects without DexS call; restore_token on ENTERED returns ok=False
        ca_ar = "ARC1111111111111111111111111111111111111111"
        a_ar = evaluate_deep_audit(_sample_midcap_info(addr=ca_ar, sym="ARC", price=0.0010, mc=1_000_000.0), _sample_sec(), _sample_holders(), cfg_big)
        a_ar["verdict"] = "SCOUT_PASS"; a_ar["entry_stage"] = "ARMED"
        db.upsert_audit(a_ar)
        assert eng.archive_token(ca_ar) is True
        enr_ar = eng._enrich_audit_live(db.get_audit(ca_ar), cfg_big, set())
        assert enr_ar["live_status"] == "ARCHIVED", f"Archived SCOUT_PASS showed {enr_ar['live_status']}"
        dexs_hit = {"n": 0}
        eng.price_feed.fetch_dexs_quick = lambda a: (dexs_hit.__setitem__("n", dexs_hit["n"] + 1) or None)
        assert eng.force_trigger_sniper(ca_ar)["ok"] is False and dexs_hit["n"] == 0

        # Domain #5: restore_token on ENTERED returns ok=False (not 200 OK!)
        ca_en = "ENT1111111111111111111111111111111111111111"
        a_en = evaluate_deep_audit(_sample_midcap_info(addr=ca_en, sym="ENT", price=0.0010, mc=1_000_000.0), _sample_sec(), _sample_holders(), cfg_big)
        db.upsert_audit(a_en)
        pt_en = db.open_paper_trade(a_en, cfg_big, live_price=0.0010, live_mc=1_000_000.0, live_liq=120_000.0)
        assert pt_en is not None
        assert db.restore_audit(ca_en) is None and eng.restore_token(ca_en)["ok"] is False

        # 8. Domain #6 (non-vacuous): closed_max_drawdown excludes open unrealized DD!
        with tempfile.TemporaryDirectory() as tmp_d6:
            db_d6 = RadarDB(os.path.join(tmp_d6, "d6.db"))
            cfg_d6 = db_d6.update_settings({
                "paper_starting_budget": 100.0, "scout_size_usd": 50.0,
                "slippage_pct": 0.0, "dynamic_slippage": False, "gas_fee_usd": 0.0,
                "equal_risk_sizing": False, "dynamic_support_sl": False, "sl_pct": 50.0,
            })
            a_d6a = evaluate_deep_audit(_sample_midcap_info(addr="D6A1111111111111111111111111111111111111111", sym="D6A", price=1.0, mc=1_000_000.0), _sample_sec(), _sample_holders(), cfg_d6)
            db_d6.upsert_audit(a_d6a)
            pt_d6a = db_d6.open_paper_trade(a_d6a, cfg_d6, live_price=1.0, live_mc=1_000_000.0, live_liq=120_000.0)
            assert pt_d6a is not None
            # Close -$5 (-5.0% closed DD on $100 budget)
            db_d6.close_paper_trade_manual(pt_d6a["id"], cfg_d6, live_price=0.90, live_mc=900_000.0, live_liq=120_000.0)
            a_d6b = evaluate_deep_audit(_sample_midcap_info(addr="D6B1111111111111111111111111111111111111111", sym="D6B", price=1.0, mc=1_000_000.0), _sample_sec(), _sample_holders(), cfg_d6)
            db_d6.upsert_audit(a_d6b)
            pt_d6b = db_d6.open_paper_trade(a_d6b, cfg_d6, live_price=1.0, live_mc=1_000_000.0, live_liq=120_000.0)
            assert pt_d6b is not None
            # Open unrealized -$20 (total equity $75 -> -25.0% total DD, while closed DD remains -5.0%!)
            db_d6.update_paper_trade_price(pt_d6b["id"], 0.60, 600_000.0, live_liq=120_000.0, settings=cfg_d6)
            summ_d6 = db_d6.paper_summary(cfg_d6)
            assert summ_d6["closed_max_drawdown_pct"] == 5.0 and summ_d6["closed_max_drawdown_usd"] == 5.0, f"Wrong closed DD: {summ_d6}"
            assert summ_d6["max_drawdown_pct"] == 25.0, f"Wrong total DD: {summ_d6}"

        # 9. Domain #7a/b/c & #9: mc_max block ($500M manual cache over EXPIRED DB row), atomic ENTERED audit insert, get_any_audit newer manual cache, PREVIEW GRATIS
        ca_big = "BIG1111111111111111111111111111111111111111"
        a_big_old = evaluate_deep_audit(_sample_midcap_info(addr=ca_big, sym="BIG", price=0.001, mc=1_000_000.0, liq=120_000.0), _sample_sec(), _sample_holders(), cfg_big)
        db.upsert_audit(a_big_old)
        db.expire_audit(ca_big, "Jendela Entry Siap berakhir")
        a_big = evaluate_deep_audit(_sample_midcap_info(addr=ca_big, sym="BIG", price=0.50, mc=500_000_000.0, liq=5_000_000.0), _sample_sec(), _sample_holders(), cfg_big)
        a_big["verdict"] = "WATCHLIST"; a_big["updated_ts"] = int(fake_now[0]) + 10
        with eng._state_lock:
            eng._manual_cache[ca_big] = a_big
        got_big = eng.get_any_audit(ca_big)
        assert got_big is not None and got_big["mc"] == 500_000_000.0, f"get_any_audit did not prefer newer manual_cache over EXPIRED DB row: {got_big}"
        eng.price_feed.prices[ca_big] = {"price": 0.50, "mc": 500_000_000.0, "liquidity": 5_000_000.0, "ts": now_i, "dexs_ts": now_i}
        ok_big, res_big = eng.open_manual_paper_trade(ca_big)
        assert not ok_big, f"Domain #7a allowed $500M token above mc_max: {res_big}"

        # Domain #7b: open_paper_trade atomically inserts ENTERED audit row for manual-cache-only token
        ca_atm = "ATM1111111111111111111111111111111111111111"
        a_atm = evaluate_deep_audit(_sample_midcap_info(addr=ca_atm, sym="ATM", price=0.0010, mc=1_000_000.0, liq=120_000.0), _sample_sec(), _sample_holders(), cfg_big)
        assert db.get_audit(ca_atm) is None
        pt_atm = db.open_paper_trade(a_atm, cfg_big, live_price=0.0010, live_mc=1_000_000.0, live_liq=120_000.0)
        assert pt_atm is not None
        atm_row = db.get_audit(ca_atm)
        assert atm_row is not None and atm_row["verdict"] == "ENTERED", f"Domain #7b did not atomically persist ENTERED audit: {atm_row}"

        # Domain #9: _build_free_fallback_audit uses PREVIEW GRATIS (not AUDIT LITE)
        ca_fb = "FBP1111111111111111111111111111111111111111"
        eng.price_feed.fetch_dexs_quick = lambda a: {"price": 0.001, "mc": 1_000_000.0, "liquidity": 120_000.0, "symbol": "FBP", "name": "Free Preview"}
        fb_a = eng._build_free_fallback_audit(ca_fb, cfg_big, "GMGN 429 cooldown")
        assert fb_a is not None and fb_a["hold_tag"] == "PREVIEW GRATIS" and fb_a["detail"]["hold_tag"] == "PREVIEW GRATIS"

        # 10. Domain #8: ENTRY_TRIGGERED expires in _lifecycle_tick on $0 LP rug or live MC crash
        ca_tr = "TRG1111111111111111111111111111111111111111"
        a_tr = evaluate_deep_audit(_sample_midcap_info(addr=ca_tr, sym="TRG", price=0.0010, mc=1_000_000.0, liq=120_000.0), _sample_sec(), _sample_holders(), cfg_big)
        a_tr["verdict"] = "SCOUT_PASS"; a_tr["entry_stage"] = "ENTRY_TRIGGERED"
        db.upsert_audit(a_tr)
        tr_row = db.get_audit(ca_tr)
        eng.price_feed.prices[ca_tr] = {"price": 0.0010, "mc": 1_000_000.0, "liquidity": 0.0, "ts": now_i, "dexs_ts": now_i}
        eng._lifecycle_tick([], [tr_row], [], {}, cfg_big, armed_list=[])
        assert db.get_audit(ca_tr)["verdict"] == "EXPIRED", "Domain #8 left $0 LP ENTRY_TRIGGERED active!"

        # 11. LOW-3: Dead-volume moonbag WITH trailing_p > 0 closes at 48h dead vol instead of locking slot forever!
        ca_mb = "MNB1111111111111111111111111111111111111111"
        a_mb = evaluate_deep_audit(_sample_midcap_info(addr=ca_mb, sym="MNB", price=0.0010, mc=1_000_000.0, liq=120_000.0), _sample_sec(), _sample_holders(), cfg_big)
        db.upsert_audit(a_mb)
        pt_mb = db.open_paper_trade(a_mb, cfg_big, live_price=0.0010, live_mc=1_000_000.0, live_liq=120_000.0)
        assert pt_mb is not None
        ep_mb = pt_mb["entry_price"]
        u_mb1 = db.update_paper_trade_price(pt_mb["id"], ep_mb * 1.60, 1_600_000.0, live_liq=120_000.0, settings=cfg_big)
        assert u_mb1 is not None and u_mb1["tp1_hit"] == 1 and u_mb1["trailing_stop_price"] > 0
        fake_now[0] += 50 * 3600  # 50 hours later, dead volume ($200/h) while price sits flat above trailing!
        u_mb2 = db.update_paper_trade_price(pt_mb["id"], ep_mb * 1.50, 1_500_000.0, live_liq=120_000.0, live_vol_1h=200.0, settings=cfg_big)
        assert u_mb2 is not None and u_mb2["status"] == "CLOSED_TIMESTOP", f"LOW-3 locked dead trailing moonbag forever: {u_mb2}"

        # 12. LOW-4: update_settings clamps post_tp1_trailing_mult <= 10.0; _init_schema repairs orphan ENTERED rows
        cfg_cl = db.update_settings({"adaptive_tp_by_mc": False, "tp1_mult": 1.5, "tp2_mult": 50.0, "tp3_mult": 60.0, "post_tp1_trailing_mult": 1.2})
        assert cfg_cl["post_tp1_trailing_mult"] <= 10.0, f"LOW-4 stored post_tp1_trailing_mult > 10.0: {cfg_cl['post_tp1_trailing_mult']}"
        with db._lock, db._conn() as conn:
            conn.execute("UPDATE audits SET verdict='ENTERED', archived=1 WHERE address=?", (ca_mb,))
        db._init_schema()
        rep_mb = db.get_audit(ca_mb)
        assert rep_mb is not None and rep_mb["verdict"] == "EXPIRED" and rep_mb["archived"] == 0, f"Orphan ENTERED not repaired: {rep_mb}"

        # 13. LOW-1 & L-1 HTTP tests: /api/paper/close rejects 1e309 / 10**22 / true / 1.9 with 400; test {"id": true} while trade #1 is OPEN!
        httpd = RadarHTTPServer(("127.0.0.1", 0), RadarHandler, engine=eng, db=db, auth_user="admin", auth_pass="secret434")
        port = httpd.server_address[1]
        t_h = threading.Thread(target=httpd.serve_forever, daemon=True)
        t_h.start()
        try:
            auth_h = "Basic " + base64.b64encode(b"admin:secret434").decode()
            for raw_body in (b'{"id": 1e309}', b'{"id": 1000000000000000000000}', b'{"id": true}'):
                req_ov = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/paper/close",
                    data=raw_body,
                    headers={"Authorization": auth_h, "Content-Type": "application/json", "X-DNSBP-Req": "1"},
                    method="POST",
                )
                try:
                    urllib.request.urlopen(req_ov, timeout=5)
                    raise AssertionError(f"Expected 400 for {raw_body!r}")
                except urllib.error.HTTPError as e:
                    err_txt = e.read().decode()
                    assert e.code == 400 and ("tidak valid" in err_txt or "rentang" in err_txt), (
                        f"Expected 400 validation error for {raw_body!r}, got {e.code}: {err_txt}"
                    )
            # Non-vacuous bool guard check: open trade id=1 on isolated DB and verify {"id": true} returns 400 and leaves #1 OPEN!
            with tempfile.TemporaryDirectory() as tmp_b1:
                db_b1 = RadarDB(os.path.join(tmp_b1, "b1.db"))
                eng_b1 = RadarEngine(db=db_b1, client=GmgnClient(max_calls_per_min=10, priority_extra=4))
                a_b1 = evaluate_deep_audit(_sample_midcap_info(addr="B111111111111111111111111111111111111111111", sym="B1", price=0.001, mc=1_000_000.0), _sample_sec(), _sample_holders(), cfg)
                db_b1.upsert_audit(a_b1)
                pt_b1 = db_b1.open_paper_trade(a_b1, cfg, live_price=0.001, live_mc=1_000_000.0, live_liq=120_000.0)
                assert pt_b1 is not None and pt_b1["id"] == 1
                hd_b1 = RadarHTTPServer(("127.0.0.1", 0), RadarHandler, engine=eng_b1, db=db_b1, auth_user="admin", auth_pass="secret434")
                tb1 = threading.Thread(target=hd_b1.serve_forever, daemon=True)
                tb1.start()
                try:
                    req_b1 = urllib.request.Request(
                        f"http://127.0.0.1:{hd_b1.server_address[1]}/api/paper/close",
                        data=b'{"id": true}',
                        headers={"Authorization": auth_h, "Content-Type": "application/json", "X-DNSBP-Req": "1"},
                        method="POST",
                    )
                    try:
                        urllib.request.urlopen(req_b1, timeout=5)
                        raise AssertionError('Expected 400 for {"id": true} with open trade #1')
                    except urllib.error.HTTPError as e:
                        assert e.code == 400 and "tidak valid" in e.read().decode()
                    assert len(db_b1.get_open_paper_trades()) == 1, '{"id": true} liquidated open trade #1!'
                finally:
                    hd_b1.shutdown()
                    hd_b1.server_close()
            # /api/restore on ENTERED returns 400
            req_re = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/restore",
                data=json.dumps({"address": ca_en}).encode(),
                headers={"Authorization": auth_h, "Content-Type": "application/json", "X-DNSBP-Req": "1"},
                method="POST",
            )
            try:
                urllib.request.urlopen(req_re, timeout=5)
                raise AssertionError("Expected 400 for /api/restore on ENTERED token")
            except urllib.error.HTTPError as e:
                assert e.code == 400
            # /api/test-webhook when all channels fail returns ok=False
            import server as _srv_mod
            orig_srv_sa = _srv_mod.send_alerts
            try:
                _srv_mod.send_alerts = lambda *a, **kw: {"telegram": {"ok": False, "info": "HTTP 401"}}
                req_wh = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/test-webhook",
                    data=b"{}",
                    headers={"Authorization": auth_h, "Content-Type": "application/json", "X-DNSBP-Req": "1"},
                    method="POST",
                )
                with urllib.request.urlopen(req_wh, timeout=5) as rwh:
                    dwh = json.loads(rwh.read().decode())
                    assert dwh["ok"] is False, f"L-1 returned ok=True when all webhooks failed: {dwh}"
            finally:
                _srv_mod.send_alerts = orig_srv_sa
        finally:
            httpd.shutdown()
            httpd.server_close()

    print("[TEST 13] V4.3.4 Superpowers Zero-Bug TDD Regressions PASSED")


def test_v434_wave_a_ssot_invariants() -> None:
    """Suite 14 (Superpowers TDD): Wave A SSOT root-cause regressions (H1 quote_ts, H2 TOCTOU forensic gate, H3 _sniper_tick, H4 LP-Drain Strike-1 TP block, M8 min_liq)."""
    now_wall = int(time.time())

    # H1: Lifecycle writes (expire_audit / restore_audit / set_archived) bump updated_ts WITHOUT bumping quote_ts!
    with tempfile.TemporaryDirectory() as tmp:
        clk = [float(now_wall - 100_000)]
        db = RadarDB(os.path.join(tmp, "h1.db"), clock_fn=lambda: int(clk[0]))
        cfg = db.update_settings({"paper_starting_budget": 1000.0})
        eng = RadarEngine(db=db, client=GmgnClient(max_calls_per_min=10, priority_extra=4))
        eng.price_feed.fetch_dexs_quick = lambda _a: None  # DexScreener down / 429
        ca = "H1Q1111111111111111111111111111111111111111"
        a = evaluate_deep_audit(_sample_midcap_info(addr=ca, sym="H1Q", price=1.0, mc=1_000_000.0, liq=200_000.0), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(a)
        orig_qts = int(db.get_audit(ca)["quote_ts"])
        # Advance 24h -> expire -> restore (sets updated_ts = now, MUST leave quote_ts untouched!)
        clk[0] += 86400
        db.expire_audit(ca, "Watchlist kedaluwarsa")
        assert int(db.get_audit(ca)["quote_ts"]) == orig_qts, "expire_audit mutated quote_ts!"
        res_rest = eng.restore_token(ca)
        assert res_rest["ok"] is True
        row_rest = db.get_audit(ca)
        assert row_rest is not None and int(row_rest["quote_ts"]) == orig_qts, "restore_audit mutated quote_ts!"
        ok_open, pay_open = eng.open_manual_paper_trade(ca)
        assert not ok_open and "basi" in pay_open.get("error", "").lower(), f"H1 forged audit_fresh=True via restore_audit: {pay_open}"

    # H2: TOCTOU race across fetch_dexs_quick MUST NOT open a concurrently Dicoret (kill-switched) token or overwrite it!
    with tempfile.TemporaryDirectory() as tmp:
        clk = [float(now_wall)]
        db = RadarDB(os.path.join(tmp, "h2.db"), clock_fn=lambda: int(clk[0]))
        cfg = db.update_settings({"paper_starting_budget": 1000.0})
        eng = RadarEngine(db=db, client=GmgnClient(max_calls_per_min=10, priority_extra=4))
        ca = "H2T1111111111111111111111111111111111111111"
        a = evaluate_deep_audit(_sample_midcap_info(addr=ca, sym="H2T", price=1.0, mc=1_000_000.0, liq=150_000.0), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(a)
        def _dexs_with_concurrent_kill(_addr: str) -> dict[str, Any]:
            # Simulate concurrent re_audit killing the token IN THE SAME SECOND while HTTP fetch_dexs_quick runs!
            db.expire_audit(ca, "Dicoret saat Re-Audit: Mint authority BELUM renounced")
            return {"price": 1.0, "mc": 1_000_000.0, "liquidity": 150_000.0}
        eng.price_feed.fetch_dexs_quick = _dexs_with_concurrent_kill
        ok_h2, pay_h2 = eng.open_manual_paper_trade(ca)
        assert not ok_h2, f"H2 TOCTOU opened concurrently Dicoret token: {pay_h2}"
        row_h2 = db.get_audit(ca)
        assert row_h2 is not None and row_h2["verdict"] == "EXPIRED" and "dicoret" in row_h2["expired_reason"].lower(), (
            f"H2 TOCTOU overwrote Dicoret audit row: {row_h2}"
        )
        assert db.get_open_paper_trades() == []

    # H3: _sniper_tick fails closed on missing live_liq (when audit stale) AND ignores hours-old Jupiter price!
    with tempfile.TemporaryDirectory() as tmp:
        clk = [float(now_wall)]
        db = RadarDB(os.path.join(tmp, "h3.db"), clock_fn=lambda: int(clk[0]))
        cfg = db.update_settings({"paper_starting_budget": 1000.0, "auto_paper_trade": True})
        eng = RadarEngine(db=db, client=GmgnClient(max_calls_per_min=10, priority_extra=4))
        eng.price_feed.fetch_dexs_quick = lambda _a: None
        eng.price_feed.fetch_ohlcv_5m = lambda *_a, **_kw: [{"ts": float(now_wall - 300), "open": 0.98, "high": 1.05, "low": 0.97, "close": 1.02, "volume": 5000.0}]
        eng.price_feed.fetch_ohlcv_15m = lambda *_a, **_kw: []
        # (a) Stale 5h ARMED audit, fresh DexS without liquidity key, fetch_dexs_quick -> None => MUST NOT open Paper Trade!
        ca_a = "H3A1111111111111111111111111111111111111111"
        a_a = evaluate_deep_audit(_sample_midcap_info(addr=ca_a, sym="H3A", price=1.0, mc=1_000_000.0, liq=200_000.0), _sample_sec(), _sample_holders(), cfg)
        a_a["verdict"] = "SCOUT_PASS"; a_a["entry_stage"] = "ARMED"
        db.upsert_audit(a_a)
        with db._lock, db._conn() as conn:
            conn.execute("UPDATE audits SET quote_ts = ?, updated_ts = ? WHERE address = ?", (now_wall - 18000, now_wall - 18000, ca_a))
        eng.price_feed.prices[ca_a] = {"price": 1.02, "mc": 1_020_000.0, "ts": now_wall, "dexs_ts": now_wall, "chg_5m": 2.0, "buys_5m": 10, "sells_5m": 2, "vol_5m": 5000.0}
        eng._sniper_tick([db.get_audit(ca_a)], {ca_a: 1_000_000.0}, cfg)
        assert db.get_open_paper_trades() == [], "H3a _sniper_tick substituted 5h-old DB LP when live_liq was missing!"
        # (b) Fresh ARMED audit at 1.0, stale 5h-old Jupiter price 0.50 => MUST NOT DISARM!
        ca_b = "H3B1111111111111111111111111111111111111111"
        a_b = evaluate_deep_audit(_sample_midcap_info(addr=ca_b, sym="H3B", price=1.0, mc=1_000_000.0, liq=200_000.0), _sample_sec(), _sample_holders(), cfg)
        a_b["verdict"] = "SCOUT_PASS"; a_b["entry_stage"] = "ARMED"
        db.upsert_audit(a_b)
        eng.price_feed.prices[ca_b] = {"price": 0.50, "source": "Jupiter", "ts": now_wall - 18000}
        eng._sniper_tick([db.get_audit(ca_b)], {ca_b: 1_000_000.0}, cfg)
        row_b = db.get_audit(ca_b)
        assert row_b is not None and row_b["verdict"] == "SCOUT_PASS" and row_b["entry_stage"] == "ARMED", f"H3b disarmed on stale 5h Jupiter price: {row_b}"

    # H4: LP-Drain Strike 1 on partial/dust rug ($100K -> $100) MUST NOT book TP1-TP3 profits!
    with tempfile.TemporaryDirectory() as tmp:
        clk = [float(now_wall)]
        db = RadarDB(os.path.join(tmp, "h4.db"), clock_fn=lambda: int(clk[0]))
        cfg = db.update_settings({"paper_starting_budget": 1000.0, "scout_size_usd": 100.0, "equal_risk_sizing": False})
        eng = RadarEngine(db=db, client=GmgnClient(max_calls_per_min=10, priority_extra=4))
        ca = "H4L1111111111111111111111111111111111111111"
        a = evaluate_deep_audit(_sample_midcap_info(addr=ca, sym="H4L", price=1.0, mc=1_000_000.0, liq=100_000.0), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(a)
        pt = db.open_paper_trade(a, cfg, live_price=1.0, live_mc=1_000_000.0, live_liq=100_000.0)
        assert pt is not None
        tick1 = {"price": 3.5, "mc": 3_500_000.0, "liquidity": 100.0, "ts": now_wall + 5, "dexs_ts": now_wall + 5}
        eng.price_feed.fetch_batch = lambda *_a, **_kw: {ca: dict(tick1)}
        eng.price_feed.prices[ca] = dict(tick1)
        eng._price_tick()
        pt_after1 = next(t for t in db.list_all_paper_trades(limit=10) if t["id"] == pt["id"])
        assert pt_after1["status"] == "OPEN" and pt_after1["tp1_hit"] == 0 and pt_after1["realized_usd"] == 0.0, (
            f"H4 booked TP profits during LP-Drain Strike 1 ($100K -> $100): {pt_after1}"
        )
        # Follow-up Jupiter-only tick (no liquidity key) while Strike 1 is still pending MUST also block TP booking!
        tick_jup = {"price": 4.0, "mc": 4_000_000.0, "ts": now_wall + 8, "source": "Jupiter"}
        eng.price_feed.fetch_batch = lambda *_a, **_kw: {ca: dict(tick_jup)}
        eng.price_feed.prices[ca] = dict(tick_jup)
        eng._price_tick()
        pt_after_j = next(t for t in db.list_all_paper_trades(limit=10) if t["id"] == pt["id"])
        assert pt_after_j["status"] == "OPEN" and pt_after_j["tp1_hit"] == 0 and pt_after_j["realized_usd"] == 0.0, (
            f"H4 booked TP profits on Jupiter tick while Strike 1 pending: {pt_after_j}"
        )
        # Strike 2 (distinct fresh DexS fetch still $100 LP) -> closes CLOSED_LP_DRAIN!
        tick2 = {"price": 3.5, "mc": 3_500_000.0, "liquidity": 100.0, "ts": now_wall + 15, "dexs_ts": now_wall + 15}
        eng.price_feed.fetch_batch = lambda *_a, **_kw: {ca: dict(tick2)}
        eng.price_feed.prices[ca] = dict(tick2)
        eng._price_tick()
        pt_after2 = next(t for t in db.list_all_paper_trades(limit=10) if t["id"] == pt["id"])
        assert pt_after2["status"] == "CLOSED_LP_DRAIN", f"H4 did not exit CLOSED_LP_DRAIN on Strike 2: {pt_after2}"

    # M8 (closed via shared _resolve_live_entry_quote): force_trigger_sniper rejects thin LP (< min_liq * 0.85) before promoting!
    with tempfile.TemporaryDirectory() as tmp:
        db = RadarDB(os.path.join(tmp, "m8.db"))
        cfg = db.update_settings({"min_liquidity": 30000.0})
        eng = RadarEngine(db=db, client=GmgnClient(max_calls_per_min=10, priority_extra=4))
        ca = "M8L1111111111111111111111111111111111111111"
        a = evaluate_deep_audit(_sample_midcap_info(addr=ca, sym="M8L", price=1.0, mc=1_000_000.0, liq=100_000.0), _sample_sec(), _sample_holders(), cfg)
        a["verdict"] = "SCOUT_PASS"; a["entry_stage"] = "ARMED"
        db.upsert_audit(a)
        eng.price_feed.prices[ca] = {"price": 1.0, "mc": 1_000_000.0, "liquidity": 10_000.0, "ts": now_wall, "dexs_ts": now_wall}
        ft_m8 = eng.force_trigger_sniper(ca, open_paper=True)
        assert not ft_m8["ok"] and db.get_audit(ca)["entry_stage"] == "ARMED", f"M8 promoted thin-LP token: {ft_m8}"

    print("[TEST 14] V4.3.4 Wave A SSOT Invariants (H1-H4, M8) PASSED")


def test_secret_migration_and_env_lock() -> None:
    """Phase 0 F-22: env-only secret resolution, migration-mode gating, write-lock HTTP 400, & script guards."""
    import sqlite3
    import urllib.error
    import urllib.request
    from server import verify_env_secrets

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "sec_mig.db")
        rdb = RadarDB(db_path)
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                ("solana_rpc_url", json.dumps("https://mainnet.helius-rpc.com/?api-key=legacy1234567890")),
            )
            conn.commit()
        finally:
            conn.close()

        env_backup = {
            k: os.environ.get(k)
            for k in (
                "DNSBP_SOLANA_RPC_URL",
                "DNSBP_TELEGRAM_BOT_TOKEN",
                "DNSBP_DISCORD_WEBHOOK_URL",
                "DNSBP_SECRET_MIGRATION_MODE",
                "DNSBP_LOCK_DB_SECRETS",
            )
        }
        try:
            for k in env_backup:
                os.environ.pop(k, None)

            # 1. Normal mode MUST NOT load plaintext secret from DB when env & migration mode are unset
            assert rdb.find_plaintext_db_secrets() == ["solana_rpc_url"]
            s_norm = rdb.get_settings()
            assert s_norm["solana_rpc_url"] == "", f"Normal mode leaked SQLite secret: {s_norm['solana_rpc_url']!r}"

            # 2. Migration mode explicitly permits reading legacy DB secret for copy -> env
            os.environ["DNSBP_SECRET_MIGRATION_MODE"] = "1"
            legacy_map = rdb.read_migration_db_secrets()
            assert legacy_map.get("solana_rpc_url") == "https://mainnet.helius-rpc.com/?api-key=legacy1234567890"
            assert rdb.get_settings()["solana_rpc_url"] == "https://mainnet.helius-rpc.com/?api-key=legacy1234567890"

            # 3. Copy to env -> scrub DB -> verify DB clean -> disable migration mode
            os.environ["DNSBP_SOLANA_RPC_URL"] = legacy_map["solana_rpc_url"]
            scrubbed_cnt = rdb.scrub_db_secrets()
            assert scrubbed_cnt >= 1
            assert rdb.find_plaintext_db_secrets() == []
            os.environ.pop("DNSBP_SECRET_MIGRATION_MODE", None)
            conn2 = sqlite3.connect(db_path)
            try:
                rows = conn2.execute(
                    "SELECT key, length(value), value FROM settings WHERE key IN ('solana_rpc_url','telegram_bot_token','discord_webhook_url')"
                ).fetchall()
            finally:
                conn2.close()
            assert all(r[1] == 2 and r[2] == '""' for r in rows), f"DB not scrubbed clean: {rows}"
            assert rdb.get_settings()["solana_rpc_url"] == "https://mainnet.helius-rpc.com/?api-key=legacy1234567890"

            # 4. Write lock rejects plaintext secret writes to SQLite (raises ValueError & HTTP 400 on /api/settings)
            lock_failed = False
            try:
                rdb.update_settings({"discord_webhook_url": "https://discord.com/api/webhooks/1/abc"})
            except ValueError:
                lock_failed = True
            assert lock_failed, "update_settings allowed writing secret when DNSBP_LOCK_DB_SECRETS is active"
            assert rdb.find_plaintext_db_secrets() == []

            eng = RadarEngine(db=rdb, client=GmgnClient(max_calls_per_min=10, priority_extra=4))
            srv = RadarHTTPServer(("127.0.0.1", 0), RadarHandler, engine=eng, db=rdb, auth_user="admin", auth_pass="")
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                port = srv.server_address[1]
                req_bad = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/settings",
                    data=json.dumps({"solana_rpc_url": "https://mainnet.helius-rpc.com/?api-key=newkey999999999"}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    urllib.request.urlopen(req_bad, timeout=5)
                    raise AssertionError("Expected HTTP 400 when writing secret over locked /api/settings")
                except urllib.error.HTTPError as he:
                    assert he.code == 400, f"Expected 400, got {he.code}"

                req_ok = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/settings",
                    data=json.dumps({"solana_rpc_url": MASK_SENTINEL, "mc_min": 310000}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_ok, timeout=5) as resp:
                    assert resp.status == 200
                assert rdb.get_settings()["mc_min"] == 310000
            finally:
                srv.shutdown()
                srv.server_close()
                eng.stop()

            # 5. Fail-closed verify_env_secrets helper checks malformed env or leftover plaintext DB secrets
            os.environ["DNSBP_SOLANA_RPC_URL"] = "http://insecure-non-https.example"
            ok_env, errs_env = verify_env_secrets(rdb, require_rpc_env=True)
            assert not ok_env and errs_env, "verify_env_secrets must reject non-https RPC URL"
            os.environ["DNSBP_SOLANA_RPC_URL"] = legacy_map["solana_rpc_url"]
            ok_env2, errs_env2 = verify_env_secrets(rdb, require_rpc_env=True)
            assert ok_env2 and not errs_env2, f"Expected valid env check, got: {errs_env2}"

            # 6. Static contract check on backup_db.sh, restore_db.sh (--scrub-secrets guard), and .gitignore (*.zip)
            base_dir = os.path.dirname(os.path.abspath(__file__))
            bkp_sh = open(os.path.join(base_dir, "deploy", "backup_db.sh"), encoding="utf-8").read()
            rst_sh = open(os.path.join(base_dir, "deploy", "restore_db.sh"), encoding="utf-8").read()
            gi = open(os.path.join(base_dir, ".gitignore"), encoding="utf-8").read()
            assert "solana_rpc_url" in bkp_sh and "telegram_bot_token" in bkp_sh and "discord_webhook_url" in bkp_sh
            assert "--scrub-secrets" in rst_sh and "solana_rpc_url" in rst_sh
            assert "*.zip" in gi.splitlines()
        finally:
            for k, v in env_backup.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            if hasattr(rdb, "close"):
                rdb.close()

    print("[TEST 0-SEC] Phase 0 F-22 Secret Management, Env Lock & Backup/Restore Guard PASSED")


def test_phase1_safety_cb_and_accounting() -> None:
    """Phase 1 [TEST 15]: F-08a, F-09 (CB + 5 UTC daily + race/OPEN exit), F-12 (ENG-P1-01/02/P2-06 + 9 V4.3 Acct), F-13, F-15a."""
    import sqlite3
    import urllib.error
    import urllib.request

    # 1. F-08a: Profitable CLOSED_BEP exempt from Anti-Revenge Cooldown; losing BEP/SL/forced stays blocked
    with tempfile.TemporaryDirectory() as tmp:
        t0 = 1_760_000_000
        db = RadarDB(os.path.join(tmp, "f08a.db"), clock_fn=lambda: float(t0))
        cfg = db.get_settings()
        ca_win = "BEPW111111111111111111111111111111111111111"
        ca_loss = "BEPL111111111111111111111111111111111111111"
        ca_stale = "STAL111111111111111111111111111111111111111"
        conn = sqlite3.connect(db.db_path)
        try:
            conn.execute(
                "INSERT INTO paper_trades (address, symbol, name, status, entry_ts, entry_price, entry_mc, current_price, current_mc, peak_price, peak_mult, initial_usd, remaining_frac, realized_usd, sl_price, tp1_price, tp2_price, tp3_price, tp1_hit, tp2_hit, tp3_hit, close_ts, close_reason, last_update_ts, fee_usd) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0.8,1.2,1.6,2.0,1,0,0,?,?,?,?)",
                (ca_win, "BEPW", "Win BEP", "CLOSED_BEP", t0 - 3600, 1.0, 1e6, 1.03, 1.03e6, 1.45, 1.45, 35.0, 0.0, 40.61, t0 - 1200, "Win BEP", t0 - 1200, 1.05),
            )
            conn.execute(
                "INSERT INTO paper_trades (address, symbol, name, status, entry_ts, entry_price, entry_mc, current_price, current_mc, peak_price, peak_mult, initial_usd, remaining_frac, realized_usd, sl_price, tp1_price, tp2_price, tp3_price, tp1_hit, tp2_hit, tp3_hit, close_ts, close_reason, last_update_ts, fee_usd) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0.8,1.2,1.6,2.0,0,0,0,?,?,?,?)",
                (ca_loss, "BEPL", "Loss BEP", "CLOSED_BEP", t0 - 3600, 1.0, 1e6, 0.97, 0.97e6, 1.22, 1.22, 35.0, 0.0, 32.92, t0 - 1200, "Loss BEP", t0 - 1200, 0.70),
            )
            conn.execute(
                "INSERT INTO paper_trades (address, symbol, name, status, entry_ts, entry_price, entry_mc, current_price, current_mc, peak_price, peak_mult, initial_usd, remaining_frac, realized_usd, sl_price, tp1_price, tp2_price, tp3_price, tp1_hit, tp2_hit, tp3_hit, close_ts, close_reason, last_update_ts, fee_usd) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0.8,1.2,1.6,2.0,0,0,0,?,?,?,?)",
                (ca_stale, "STAL", "Stale Loss", "STALE_PRICE_FORCED_EXIT", t0 - 140000, 1.0, 1e6, 0.90, 0.9e6, 1.02, 1.02, 35.0, 0.0, 30.0, t0 - 1200, "Stale loss", t0 - 1200, 0.70),
            )
            conn.commit()
        finally:
            conn.close()
        in_cd_w, _ = db.in_revenge_cooldown(ca_win, 12.0)
        assert not in_cd_w, "Winning CLOSED_BEP wrongly triggered Anti-Revenge cooldown!"
        in_cd_l, _ = db.in_revenge_cooldown(ca_loss, 12.0)
        assert in_cd_l, "Losing CLOSED_BEP should trigger Anti-Revenge cooldown!"
        in_cd_s, _ = db.in_revenge_cooldown(ca_stale, 12.0)
        assert in_cd_s, "Losing STALE_PRICE_FORCED_EXIT should trigger cooldown!"
        assert not db.get_revenge_cooldown_map([ca_win, ca_loss], 12.0).get(ca_win)

    # 2. F-15a (ENG-P2-07) + F-12 (ENG-P1-01 + ENG-P1-02 missing liquidity) + F-13 manual overrides
    with tempfile.TemporaryDirectory() as tmp:
        now_box = [int(time.time())]
        db = RadarDB(os.path.join(tmp, "f12.db"), clock_fn=lambda: float(now_box[0]))
        cfg = db.update_settings({"min_liquidity": 30000.0, "auto_paper_trade": True, "sniper_wait_trigger": False})
        eng = RadarEngine(db=db, client=GmgnClient(max_calls_per_min=10, priority_extra=4))
        ca_j = "JUPP111111111111111111111111111111111111111"
        aud_j = evaluate_deep_audit(_sample_midcap_info(addr=ca_j, sym="JUPP", price=1.80, mc=1_800_000.0, liq=100_000.0), _sample_sec(), _sample_holders(), cfg)
        aud_j["quote_ts"] = now_box[0]
        eng.price_feed.prices[ca_j] = {"price": 2.0, "mc": 2_000_000.0, "ts": now_box[0], "source": "Jupiter"}
        orig_fq_j = eng.price_feed.fetch_dexs_quick
        eng.price_feed.fetch_dexs_quick = lambda _a: {"price": 1.70, "liquidity": 55_000.0, "mc": 1_700_000.0, "vol_1h": 65_000.0}
        ok_q, lp_q, _lmc_q, lliq_q, _err_q = eng._resolve_live_entry_quote(ca_j, aud_j)
        eng.price_feed.fetch_dexs_quick = orig_fq_j
        assert ok_q and abs(lp_q - 2.0) < 1e-9 and lliq_q == 55_000.0, f"ENG-P2-07 overwrote Jupiter quote: {lp_q}"

        # ENG-P1-01: _run_auto_audit must use live quote (not stale audit price) when entering
        ca_auto = "AUTQ111111111111111111111111111111111111111"
        eng.client.token_info = lambda _a: _sample_midcap_info(addr=ca_auto, sym="AUTQ", price=1.00, mc=1_000_000.0, liq=100_000.0)
        eng.client.token_security = lambda _a: _sample_sec()
        eng.client.token_holders = lambda _a, limit=15: _sample_holders()
        eng.client.token_kline = lambda *_a, **_kw: []
        eng.price_feed.prices[ca_auto] = {"price": 1.05, "mc": 1_050_000.0, "liquidity": 100_000.0, "ts": int(time.time()), "dexs_ts": int(time.time())}
        eng.price_feed.fetch_ohlcv_15m = lambda *_a, **_kw: []
        eng._run_auto_audit(ca_auto, "smartmoney_buy", cfg)
        pts_auto = [t for t in db.get_open_paper_trades() if t["address"] == ca_auto]
        assert pts_auto and pts_auto[0]["entry_price"] > 1.05, f"ENG-P1-01 did not enter off live quote 1.05: {pts_auto}"

        # ENG-P1-02: DexScreener fresh pair omitting "liquidity" key -> Strike-1 blocks TP, Strike-2 exits CLOSED_LP_DRAIN
        pt_om = pts_auto[0]
        import live_prices as _lp_mod
        feed = _lp_mod.LivePriceFeed()
        ts_dexs_box = [int(time.time()) - 20]
        feed.prices[ca_auto] = {"price": 1.05, "liquidity": 100_000.0, "dexs_ts": ts_dexs_box[0], "ts": ts_dexs_box[0]}
        orig_gjs = _lp_mod._get_json_status
        feed_pair_nolp = [{"baseToken": {"address": ca_auto}, "priceUsd": "1.60", "fdv": 1_600_000.0, "volume": {"h1": 50000}}]
        def _mock_gjs(url, *_a, **_kw):
            if "dexscreener.com" in url:
                return feed_pair_nolp, 200
            return {ca_auto: {"usdPrice": 1.60}}, 200
        _lp_mod._get_json_status = _mock_gjs
        try:
            eng.price_feed = feed
            up1 = feed.fetch_batch([ca_auto], force_dexs=True)
            assert up1[ca_auto].get("dexs_lp_omitted") is True and "liquidity" not in up1[ca_auto]
            eng._price_tick()
            after_s1 = next(t for t in db.list_all_paper_trades(limit=20) if t["id"] == pt_om["id"])
            assert after_s1["status"] == "OPEN" and after_s1["tp1_hit"] == 0, f"Strike-1 omitted LP booked TP: {after_s1}"
            # Second fresh omitted-LP tick with advancing dexs_ts -> closes CLOSED_LP_DRAIN
            feed.prices[ca_auto]["dexs_ts"] = int(time.time()) - 5
            up2 = feed.fetch_batch([ca_auto], force_dexs=True)
            eng.price_feed.prices[ca_auto]["dexs_ts"] = up2[ca_auto]["dexs_ts"] + 1
            eng._price_tick()
            after_s2 = next(t for t in db.list_all_paper_trades(limit=20) if t["id"] == pt_om["id"])
            assert after_s2["status"] == "CLOSED_LP_DRAIN", f"Strike-2 omitted LP did not exit CLOSED_LP_DRAIN: {after_s2}"
        finally:
            _lp_mod._get_json_status = orig_gjs

        # F-13: close_manual_paper_trade refreshes stale price cache & open_manual_paper_trade rejects EXPIRED > 30m
        ca_man = "MANP111111111111111111111111111111111111111"
        aud_m = evaluate_deep_audit(_sample_midcap_info(addr=ca_man, sym="MANP", price=1.0, mc=1_000_000.0, liq=90_000.0), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(aud_m)
        pt_m = db.open_paper_trade(aud_m, cfg, live_price=1.0, live_mc=1_000_000.0, live_liq=90_000.0, is_auto=False)
        assert pt_m is not None
        eng.price_feed.prices[ca_man] = {"price": 0.90, "mc": 900_000.0, "ts": int(time.time()) - 7200}
        ref_called = [0]
        def _ref_m(_addr):
            ref_called[0] += 1
            return {"price": 1.25, "mc": 1_250_000.0, "liquidity": 95_000.0}
        eng.price_feed.fetch_dexs_quick = _ref_m
        ok_cm, pay_cm = eng.close_manual_paper_trade(int(pt_m["id"]))
        assert ok_cm and ref_called[0] == 1 and abs(pay_cm["trade"]["current_price"] - 1.25) < 1e-6, f"Manual close used stale cache: {pay_cm}"

        ca_exp = "EXPD111111111111111111111111111111111111111"
        aud_e = evaluate_deep_audit(_sample_midcap_info(addr=ca_exp, sym="EXPD", price=1.0, mc=1_000_000.0, liq=90_000.0), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(aud_e)
        db.expire_audit(ca_exp, "Kedaluwarsa lama")
        conn_e = sqlite3.connect(db.db_path)
        try:
            conn_e.execute("UPDATE audits SET updated_ts = ? WHERE address = ?", (now_box[0] - 2400, ca_exp))
            conn_e.commit()
        finally:
            conn_e.close()
        ok_om, pay_om = eng.open_manual_paper_trade(ca_exp)
        assert not ok_om and "30 menit" in pay_om["error"], f"Manual open allowed >30m EXPIRED: {pay_om}"

    # 3. V4.3 Forced Exit Accounting Integrity — All 9 Mandatory Tests (#1..#9) + Restart & <36h & 503 Lifecycle
    with tempfile.TemporaryDirectory() as tmp:
        now_box = [1_760_200_000]
        db_a = RadarDB(os.path.join(tmp, "acct.db"), clock_fn=lambda: float(now_box[0]))
        cfg_a = db_a.update_settings({"paper_starting_budget": 150.0, "slippage_pct": 1.5, "dynamic_slippage": True, "gas_fee_usd": 0.35, "time_stop_hours": 12.0})
        conn_a = sqlite3.connect(db_a.db_path)
        try:
            base_cols = "(id, address, symbol, name, status, entry_ts, entry_price, entry_mc, current_price, current_mc, peak_price, peak_mult, initial_usd, remaining_frac, realized_usd, sl_price, tp1_price, tp2_price, tp3_price, tp1_hit, tp2_hit, tp3_hit, last_update_ts, fee_usd, entry_liq, last_valid_price, last_valid_price_ts, events_json)"
            t_old = now_box[0] - 37 * 3600
            t0_v = now_box[0] - 36 * 3600
            # id=1 Case A normal
            conn_a.execute(f"INSERT INTO paper_trades {base_cols} VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (1, "CA01"*11, "C1", "C1", "OPEN", t_old, 0.0010, 1e6, 0.0020, 2e6, 0.0020, 2.0, 35.0, 1.0, 0.0, 0.0008, 0.0014, 0.002, 0.003, 0, 0, 0, t0_v, 0.35, 100000.0, 0.0020, t0_v, "[]"))
            # id=2 Case B corrupted cur_p=0, last_valid_price=0, only ENTRY event
            ev_b = json.dumps([{"ts": t_old, "type": "ENTRY", "price": 0.0010, "mult": 1.0, "text": "ENTRY"}])
            conn_a.execute(f"INSERT INTO paper_trades {base_cols} VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (2, "CA02"*11, "C2", "C2", "OPEN", t_old, 0.0010, 1e6, 0.0, 0.0, 0.0010, 1.0, 35.0, 1.0, 0.0, 0.0008, 0.0014, 0.002, 0.003, 0, 0, 0, t0_v, 0.35, 100000.0, 0.0, t0_v, ev_b))
            # id=3 Case C never received valid price
            conn_a.execute(f"INSERT INTO paper_trades {base_cols} VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (3, "CA03"*11, "C3", "C3", "OPEN", t_old, 0.0015, 1e6, 0.0015, 1e6, 0.0015, 1.0, 35.0, 1.0, 0.0, 0.0012, 0.0021, 0.003, 0.0045, 0, 0, 0, t_old, 0.35, 100000.0, 0.0, 0, "[]"))
            # id=4 Case A corrupted cur_p=0 recovered from last_valid_price=0.0025
            conn_a.execute(f"INSERT INTO paper_trades {base_cols} VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (4, "CA04"*11, "C4", "C4", "OPEN", t_old, 0.0010, 1e6, 0.0, 0.0, 0.0025, 2.5, 40.0, 1.0, 0.0, 0.0008, 0.0014, 0.002, 0.003, 0, 0, 0, t0_v, 0.35, 100000.0, 0.0025, t0_v, "[]"))
            # id=5 Case A post-TP1 (rem=0.50, prior_realized=25.0)
            conn_a.execute(f"INSERT INTO paper_trades {base_cols} VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (5, "CA05"*11, "C5", "C5", "OPEN", t_old, 0.0010, 1e6, 0.0015, 1.5e6, 0.0015, 1.5, 35.0, 0.50, 25.0, 0.00103, 0.0014, 0.002, 0.003, 1, 0, 0, t0_v, 0.70, 100000.0, 0.0015, t0_v, "[]"))
            conn_a.commit()
        finally:
            conn_a.close()

        # Test #1 & #4 (id=1)
        r1 = db_a.close_stale_forced_exit(1, cfg_a)
        assert r1 and r1["status"] == "STALE_PRICE_FORCED_EXIT" and r1["exit_price_source"] == "LAST_VALID_PRICE"
        assert r1["is_estimated_exit"] == 1 and abs(r1["current_price"] - 0.0020) < 1e-9 and r1["realized_usd"] > 65.0
        s1_exp = compute_effective_slippage(1.5, 35.0 * 1.0 * 2.0, 100000.0, dynamic=True)
        assert abs(r1["realized_usd"] - (35.0 * 1.0 * (0.0020 * (1.0 - s1_exp) / 0.0010))) < 1e-6

        # Test #2 (id=2 Case B)
        r2 = db_a.close_stale_forced_exit(2, cfg_a)
        assert r2 and r2["status"] == "ENTRY_PRICE_FALLBACK" and r2["exit_fallback_reason"] == "LAST_PRICE_VALUE_UNAVAILABLE"
        assert abs(r2["current_price"] - 0.0010) < 1e-9 and r2["last_valid_price"] == 0.0 and r2["is_estimated_exit"] == 1

        # Test #3 (id=3 Case C)
        r3 = db_a.close_stale_forced_exit(3, cfg_a)
        assert r3 and r3["status"] == "ENTRY_PRICE_FALLBACK" and r3["exit_fallback_reason"] == "NO_VALID_PRICE_RECORDED"
        assert r3["last_valid_price_ts"] == 0 and r3["price_staleness_sec"] >= 37 * 3600

        # Test #4 (id=4 recovered cur_p=0 & id=5 post-TP1 V4.1)
        r4 = db_a.close_stale_forced_exit(4, cfg_a)
        assert r4 and r4["status"] == "STALE_PRICE_FORCED_EXIT" and abs(r4["current_price"] - 0.0025) < 1e-9
        s4_exp = compute_effective_slippage(1.5, 40.0 * 1.0 * 2.5, 100000.0, dynamic=True)
        assert abs(r4["realized_usd"] - (40.0 * 1.0 * (0.0025 * (1.0 - s4_exp) / 0.0010))) < 1e-6

        r5 = db_a.close_stale_forced_exit(5, cfg_a)
        assert r5 and r5["status"] == "STALE_PRICE_FORCED_EXIT" and abs(r5["current_price"] - 0.0015) < 1e-9
        s5_exp = compute_effective_slippage(1.5, 35.0 * 0.50 * 1.5, 100000.0, dynamic=True)
        exp_delta5 = 35.0 * 0.50 * (0.0015 * (1.0 - s5_exp) / 0.0010)
        assert abs((r5["realized_usd"] - 25.0) - exp_delta5) < 1e-6

        # Test #8 (idempotency 2nd call) & Test #9 (fee_usd exact 1x gas_fee) & Test #5 (manual _trade_net_pnl)
        assert db_a.close_stale_forced_exit(5, cfg_a) is None
        assert abs(r1["fee_usd"] - 0.70) < 1e-6 and abs(r5["fee_usd"] - 1.05) < 1e-6
        for row_chk in (r1, r2, r3, r4, r5):
            assert row_chk["remaining_frac"] == 0.0
            manual_net = row_chk["realized_usd"] - row_chk["initial_usd"] - row_chk["fee_usd"]
            assert abs(db_a._trade_net_pnl(row_chk) - manual_net) < 1e-9

    # Test #6 (V4.2 exact raw fixture) & Test #7 (FER SQL vs Python parity)
    with tempfile.TemporaryDirectory() as tmp:
        db_sum = RadarDB(os.path.join(tmp, "sum.db"), clock_fn=lambda: 1_760_300_000.0)
        cfg_s = db_sum.update_settings({"paper_starting_budget": 150.0})
        conn_s = sqlite3.connect(db_sum.db_path)
        try:
            cols = "(id, address, symbol, name, status, entry_ts, entry_price, entry_mc, current_price, current_mc, peak_price, peak_mult, initial_usd, remaining_frac, realized_usd, sl_price, tp1_price, tp2_price, tp3_price, tp1_hit, tp2_hit, tp3_hit, close_ts, last_update_ts, fee_usd)"
            ts_base = 1_760_290_000
            rows_seed = [
                (1, "S1"*22, "S1", "S1", "CLOSED_TP3", ts_base - 5000, 0.0010, 1e6, 0.0030, 3e6, 0.0030, 3.0, 35.0, 0.0, 46.05, 0.0008, 0.0014, 0.002, 0.003, 1, 1, 1, ts_base - 1000, ts_base - 1000, 1.05),
                (2, "S2"*22, "S2", "S2", "CLOSED_SL", ts_base - 5000, 0.0010, 1e6, 0.0008, 8e5, 0.00102, 1.02, 35.0, 0.0, 30.70, 0.0008, 0.0014, 0.002, 0.003, 0, 0, 0, ts_base - 900, ts_base - 900, 0.70),
                (3, "S3"*22, "S3", "S3", "STALE_PRICE_FORCED_EXIT", ts_base - 5000, 0.0010, 1e6, 0.0012, 1.2e6, 0.0012, 1.2, 35.0, 0.0, 38.70, 0.0008, 0.0014, 0.002, 0.003, 0, 0, 0, ts_base - 800, ts_base - 800, 0.70),
                (4, "S4"*22, "S4", "S4", "ENTRY_PRICE_FALLBACK", ts_base - 5000, 0.0010, 1e6, 0.0010, 1e6, 0.0010, 1.0, 35.0, 0.0, 34.475, 0.0008, 0.0014, 0.002, 0.003, 0, 0, 0, ts_base - 700, ts_base - 700, 0.70),
                (5, "S5"*22, "S5", "S5", "OPEN", ts_base - 500, 0.0010, 1e6, 0.00095, 9.5e5, 0.0010, 1.0, 35.0, 1.0, 0.0, 0.0008, 0.0014, 0.002, 0.003, 0, 0, 0, 0, ts_base, 0.35),
            ]
            for rw in rows_seed:
                conn_s.execute(f"INSERT INTO paper_trades {cols} VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rw)
            conn_s.commit()
        finally:
            conn_s.close()
        summ = db_sum.paper_summary(cfg_s)
        all_t = db_sum.list_all_paper_trades(limit=None)
        closed_u = [t for t in all_t if t["status"] != "OPEN"]
        canon_closed = sum(db_sum._trade_net_pnl(t) for t in closed_u)
        exp_fees = sum(float(t["fee_usd"]) for t in all_t)
        assert summ["closed_count"] == 4
        assert summ["normal_closed_count"] + summ["stale_forced_exit_count"] + summ["entry_fallback_exit_count"] == 4
        bucket_sum = summ["normal_closed_net_pnl_usd"] + summ["stale_forced_exit_net_pnl_usd"] + summ["entry_fallback_exit_net_pnl_usd"]
        assert abs(bucket_sum - canon_closed) < 1e-4 and abs(canon_closed - 6.775) < 1e-6
        assert abs(summ["total_fees_usd"] - exp_fees) < 1e-6 and abs(summ["total_fees_usd"] - 3.50) < 1e-6
        assert abs(summ["net_pnl_usd"] - 4.675) < 0.015 and abs((summ["current_equity"] - summ["starting_budget"]) - summ["net_pnl_usd"]) < 0.02

        # Test #7 FER parity (SQL vs Python _trade_net_pnl; OPEN excluded; double-match LP_DRAIN + peak<1.05 counted 1x)
        conn_s2 = sqlite3.connect(db_sum.db_path)
        try:
            conn_s2.execute(f"INSERT INTO paper_trades {cols} VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (6, "S6"*22, "S6", "S6", "CLOSED_LP_DRAIN", ts_base - 4000, 0.0010, 1e6, 0.0002, 2e5, 0.00101, 1.01, 35.0, 0.0, 5.0, 0.0008, 0.0014, 0.002, 0.003, 0, 0, 0, ts_base - 500, ts_base - 500, 0.70))
            conn_s2.commit()
        finally:
            conn_s2.close()
        fer_info = db_sum.compute_fer()
        py_fer_ids = {t["id"] for t in db_sum.list_all_paper_trades(limit=None) if t["status"] != "OPEN" and (t["status"] == "CLOSED_LP_DRAIN" or (float(t.get("peak_mult") or 1.0) < 1.05 and db_sum._trade_net_pnl(t) < 0.0))}
        assert fer_info["denominator"] == 5 and fer_info["numerator"] == len(py_fer_ids) == 3, f"FER mismatch: {fer_info} vs {py_fer_ids}"

    # 4. F-09 Circuit Breaker: Persistent HWM, 5 UTC Daily Loss tests, Streak, Single Atomic Gate, OPEN Active, 503/Restart/Race
    with tempfile.TemporaryDirectory() as tmp:
        # Day 1 = 2026-10-15 00:00:00 UTC (epoch divisible by 86400)
        day1_00 = (1_792_022_400 // 86400) * 86400
        clk = [float(day1_00 + 3600)]  # Day1 01:00 UTC
        db_cb = RadarDB(os.path.join(tmp, "cb.db"), clock_fn=lambda: clk[0])
        cfg_cb = db_cb.update_settings({
            "paper_starting_budget": 150.0,
            "cb_max_drawdown_pct": 25.0,
            "cb_daily_loss_usd": 25.0,
            "cb_max_loss_streak": 4,
            "cb_streak_pause_hours": 12.0,
            "scout_size_usd": 35.0,
            "max_open_paper": 4,
            "equal_risk_sizing": False,
        })
        # Test Daily #1: Yesterday's old OPEN position (-$8.00 loss incurred yesterday) rolled over at 00:00 UTC -> today's Daily PnL == $0.00
        ca_yest = "YEST111111111111111111111111111111111111111"
        conn_cb = sqlite3.connect(db_cb.db_path)
        try:
            conn_cb.execute(
                "INSERT INTO paper_trades (id, address, symbol, name, status, entry_ts, entry_price, entry_mc, current_price, current_mc, peak_price, peak_mult, initial_usd, remaining_frac, realized_usd, sl_price, tp1_price, tp2_price, tp3_price, tp1_hit, tp2_hit, tp3_hit, last_update_ts, fee_usd, entry_liq) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (10, ca_yest, "YEST", "Yest", "OPEN", day1_00 - 7200, 1.0, 1e6, 0.78142857, 7.8e5, 1.0, 1.0, 35.0, 1.0, 0.0, 0.50, 1.4, 2.0, 3.0, 0, 0, 0, int(clk[0]), 0.35, 100000.0),
            )
            conn_cb.commit()
        finally:
            conn_cb.close()
        cb1 = db_cb.get_circuit_breaker_state(cfg_cb)
        assert abs(cb1["daily_pnl_utc"]) < 0.02 and not cb1["daily_tripped"], f"Old loss dragged into Day1: {cb1}"

        # Test Daily #2: Same yesterday position drops further today to -$16 -> today's contribution == -$8.00
        db_cb.update_paper_trade_price(10, 0.55285714, 5.5e5, live_liq=100_000.0, settings=cfg_cb)
        cb2 = db_cb.get_circuit_breaker_state(cfg_cb)
        assert abs(cb2["daily_pnl_utc"] - (-8.0)) < 0.05 and not cb2["daily_tripped"], f"Daily delta wrong: {cb2}"

        # Test Daily #3: Open new position today losing -$18 -> total -$26 <= -$25 -> TRIP!
        ca_new = "NEWD111111111111111111111111111111111111111"
        conn_cb2 = sqlite3.connect(db_cb.db_path)
        try:
            conn_cb2.execute(
                "INSERT INTO paper_trades (id, address, symbol, name, status, entry_ts, entry_price, entry_mc, current_price, current_mc, peak_price, peak_mult, initial_usd, remaining_frac, realized_usd, sl_price, tp1_price, tp2_price, tp3_price, tp1_hit, tp2_hit, tp3_hit, last_update_ts, fee_usd, entry_liq) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (11, ca_new, "NEWD", "New", "OPEN", day1_00 + 3600, 1.0, 1e6, 0.49571429, 4.95e5, 1.0, 1.0, 35.0, 1.0, 0.0, 0.20, 1.4, 2.0, 3.0, 0, 0, 0, int(clk[0]), 0.35, 100000.0),
            )
            conn_cb2.commit()
        finally:
            conn_cb2.close()
        cb3 = db_cb.get_circuit_breaker_state(cfg_cb)
        assert cb3["daily_tripped"] and cb3["tripped"], f"Expected Daily Loss TRIP around -$26: {cb3}"

        # Atomic auto-entry blocked (both direct open_paper_trade & _run_auto_audit/_sniper_tick); OPEN monitoring still closes TP/SL!
        ca_blk = "CBBK111111111111111111111111111111111111111"
        aud_blk = evaluate_deep_audit(_sample_midcap_info(addr=ca_blk, sym="CBBK", price=1.0, mc=1_000_000.0, liq=100_000.0), _sample_sec(), _sample_holders(), cfg_cb)
        db_cb.upsert_audit(aud_blk)
        assert db_cb.open_paper_trade(aud_blk, cfg_cb, live_price=1.0, live_mc=1_000_000.0, live_liq=100_000.0, is_auto=True) is None
        assert "Circuit Breaker" in db_cb.last_paper_error
        # While CB is tripped, OPEN trade #11 hits TP1 at 1.45 -> STILL monitored & TP1 books!
        upd_open = db_cb.update_paper_trade_price(11, 1.45, 1_450_000.0, live_liq=100_000.0, settings=cfg_cb)
        assert upd_open and upd_open["tp1_hit"] == 1 and upd_open["realized_usd"] > 20.0, "CB blocked OPEN trade management!"

        # Test Daily #4: Old position #10 closes today for net -$10.50 -> only -$2.50 delta realized today (no double count of yesterday's -$8)
        db_cb.close_paper_trade_manual(10, settings=cfg_cb, live_liq=100_000.0, live_price=0.7205, live_mc=720_500.0)
        cb4 = db_cb.get_circuit_breaker_state(cfg_cb)
        # Verify #10 close contributes approx -(actual_loss - 8.0), NOT -(actual_loss)
        row10 = next(t for t in db_cb.list_all_paper_trades(limit=20) if t["id"] == 10)
        net10 = db_cb._trade_net_pnl(row10)
        net11 = db_cb._trade_net_pnl(next(t for t in db_cb.list_all_paper_trades(limit=20) if t["id"] == 11))
        assert abs(cb4["daily_pnl_utc"] - ((net10 - (-8.0)) + net11)) < 0.05

        # Test Daily #5: Manual resume at 14:00 UTC same day MUST NOT clear Daily Loss; resets only at 00:00:05 UTC next day!
        clk[0] = float(day1_00 + 14 * 3600)
        # Ensure daily loss is tripped today by closing #11 + realizing a Day-1 loss on #12
        db_cb.close_paper_trade_manual(11, settings=cfg_cb, live_liq=100_000.0, live_price=0.45, live_mc=450_000.0)
        ca_d5 = "DAY5111111111111111111111111111111111111111"
        conn_cb3 = sqlite3.connect(db_cb.db_path)
        try:
            conn_cb3.execute(
                "INSERT INTO paper_trades (id, address, symbol, name, status, entry_ts, entry_price, entry_mc, current_price, current_mc, peak_price, peak_mult, initial_usd, remaining_frac, realized_usd, sl_price, tp1_price, tp2_price, tp3_price, tp1_hit, tp2_hit, tp3_hit, close_ts, last_update_ts, fee_usd) VALUES (12,?,'D5','D5','CLOSED_SL',?,1.0,1e6,0.1,1e5,1.0,1.0,35.0,0.0,5.0,0.8,1.4,2.0,3.0,0,0,0,?,?,0.70)",
                (ca_d5, day1_00 + 7200, int(clk[0]) - 60, int(clk[0]) - 60),
            )
            conn_cb3.commit()
        finally:
            conn_cb3.close()
        assert db_cb.get_circuit_breaker_state(cfg_cb)["daily_tripped"]
        db_cb.resume_circuit_breaker(reason="Operator check 14:00 UTC", mode="all")
        assert db_cb.get_circuit_breaker_state(cfg_cb)["daily_tripped"], "Manual resume wrongly erased same-day UTC Daily Loss!"
        assert db_cb.open_paper_trade(aud_blk, cfg_cb, live_price=1.0, live_mc=1_000_000.0, live_liq=100_000.0, is_auto=True) is None
        clk[0] = float(day1_00 + 86400 + 5)  # 00:00:05 UTC Day 2!
        cb_day2 = db_cb.get_circuit_breaker_state(cfg_cb)
        assert not cb_day2["daily_tripped"] and abs(cb_day2["daily_pnl_utc"]) < 1e-6, f"Daily loss failed UTC midnight reset: {cb_day2}"

        # HWM survives restart & 2-thread race cannot double-open past max_open or CB limit
        db_cb2 = RadarDB(db_cb.db_path, clock_fn=lambda: clk[0])
        assert abs(db_cb2.get_circuit_breaker_state(cfg_cb)["hwm_equity"] - db_cb.get_circuit_breaker_state(cfg_cb)["hwm_equity"]) < 1e-6
        db_cb2.update_settings({"max_open_paper": 1})
        cfg_race = db_cb2.get_settings()
        ca_r1 = "RC11111111111111111111111111111111111111111"
        ca_r2 = "RC222222222222222222222222222222222222222"
        a_r1 = evaluate_deep_audit(_sample_midcap_info(addr=ca_r1, sym="RC1", price=1.0, mc=1e6, liq=100_000.0), _sample_sec(), _sample_holders(), cfg_race)
        a_r2 = evaluate_deep_audit(_sample_midcap_info(addr=ca_r2, sym="RC2", price=1.0, mc=1e6, liq=100_000.0), _sample_sec(), _sample_holders(), cfg_race)
        db_cb2.upsert_audit(a_r1); db_cb2.upsert_audit(a_r2)
        res_race: list[Any] = []
        bar = threading.Barrier(2)
        def _race_w(aud_x):
            bar.wait(timeout=3)
            res_race.append(db_cb2.open_paper_trade(aud_x, cfg_race, live_price=1.0, live_mc=1e6, live_liq=100_000.0, is_auto=True))
        t1 = threading.Thread(target=_race_w, args=(a_r1,)); t2 = threading.Thread(target=_race_w, args=(a_r2,))
        t1.start(); t2.start(); t1.join(5); t2.join(5)
        assert sum(1 for x in res_race if x is not None) == 1, f"Atomic race gate allowed >1 open: {res_race}"

        # Forced Exit via _lifecycle_tick: <36h must stay OPEN when feed=503/{}, >=36h closes Case A across restart!
        db_f = RadarDB(os.path.join(tmp, "lc_forced.db"))
        cfg_f = db_f.update_settings({"paper_starting_budget": 150.0, "time_stop_hours": 12.0})
        ca_lc1 = "LCF1111111111111111111111111111111111111111"
        ca_lc2 = "LCF2222222222222222222222222222222222222222"
        a_lc1 = evaluate_deep_audit(_sample_midcap_info(addr=ca_lc1, sym="LCF1", price=0.001, mc=1e6, liq=100_000.0), _sample_sec(), _sample_holders(), cfg_f)
        a_lc2 = evaluate_deep_audit(_sample_midcap_info(addr=ca_lc2, sym="LCF2", price=0.001, mc=1e6, liq=100_000.0), _sample_sec(), _sample_holders(), cfg_f)
        db_f.upsert_audit(a_lc1); db_f.upsert_audit(a_lc2)
        p1 = db_f.open_paper_trade(a_lc1, cfg_f, live_price=0.001, live_mc=1e6, live_liq=100_000.0, is_auto=False)
        p2 = db_f.open_paper_trade(a_lc2, cfg_f, live_price=0.001, live_mc=1e6, live_liq=100_000.0, is_auto=False)
        assert p1 and p2
        now_w = int(time.time())
        db_f.update_paper_trade_price(int(p1["id"]), 0.0012, 1.2e6, live_liq=100_000.0, settings=cfg_f)
        db_f.update_paper_trade_price(int(p2["id"]), 0.0012, 1.2e6, live_liq=100_000.0, settings=cfg_f)
        conn_f = sqlite3.connect(db_f.db_path)
        try:
            conn_f.execute("UPDATE paper_trades SET entry_ts = ? WHERE id = ?", (now_w - 20 * 3600, p1["id"]))
            conn_f.execute("UPDATE paper_trades SET entry_ts = ?, current_price = 0.0 WHERE id = ?", (now_w - 37 * 3600, p2["id"]))
            conn_f.commit()
        finally:
            conn_f.close()
        # Simulate worker restart with empty RAM price cache
        db_f_re = RadarDB(db_f.db_path)
        eng_f = RadarEngine(db=db_f_re, client=GmgnClient(max_calls_per_min=10, priority_extra=4))
        eng_f._lifecycle_tick([], [], db_f_re.get_open_paper_trades(), {}, cfg_f, armed_list=[])
        rows_after = {r["id"]: r for r in db_f_re.list_all_paper_trades(limit=10)}
        assert rows_after[p1["id"]]["status"] == "OPEN", "<36h trade forced-closed early!"
        assert rows_after[p2["id"]]["status"] == "STALE_PRICE_FORCED_EXIT" and abs(rows_after[p2["id"]]["current_price"] - 0.0012) < 1e-9

        # HTTP POST /api/paper/circuit-breaker/resume validation (400 empty reason -> 200 valid reason) + _sniper_tick CB gate
        db_cb_http = RadarDB(os.path.join(tmp, "cb_http.db"))
        cfg_ch = db_cb_http.update_settings({"cb_daily_loss_usd": 100.0, "cb_max_drawdown_pct": 10.0, "paper_starting_budget": 150.0})
        conn_ch = sqlite3.connect(db_cb_http.db_path)
        try:
            t_ch = int(time.time())
            conn_ch.execute(
                "INSERT INTO paper_trades (id, address, symbol, name, status, entry_ts, entry_price, entry_mc, current_price, current_mc, peak_price, peak_mult, initial_usd, remaining_frac, realized_usd, sl_price, tp1_price, tp2_price, tp3_price, tp1_hit, tp2_hit, tp3_hit, close_ts, last_update_ts, fee_usd) VALUES (1,'CBHT111111111111111111111111111111111111111','CBH','CBH','CLOSED_SL',?,1.0,1e6,0.5,5e5,1.0,1.0,35.0,0.0,10.0,0.8,1.4,2.0,3.0,0,0,0,?,?,0.70)",
                (t_ch - 3600, t_ch - 60, t_ch - 60),
            )
            conn_ch.commit()
        finally:
            conn_ch.close()
        assert db_cb_http.get_circuit_breaker_state(cfg_ch)["dd_tripped"]
        eng_ch = RadarEngine(db=db_cb_http, client=GmgnClient(max_calls_per_min=10, priority_extra=4))
        srv_ch = RadarHTTPServer(("127.0.0.1", 0), RadarHandler, engine=eng_ch, db=db_cb_http, auth_user="admin", auth_pass="")
        t_ch_srv = threading.Thread(target=srv_ch.serve_forever, daemon=True)
        t_ch_srv.start()
        try:
            port_ch = srv_ch.server_address[1]
            req_e = urllib.request.Request(
                f"http://127.0.0.1:{port_ch}/api/paper/circuit-breaker/resume",
                data=json.dumps({"reason": "", "mode": "dd"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                urllib.request.urlopen(req_e, timeout=5)
                raise AssertionError("Expected HTTP 400 on empty CB resume reason")
            except urllib.error.HTTPError as he:
                assert he.code == 400
            req_ok_cb = urllib.request.Request(
                f"http://127.0.0.1:{port_ch}/api/paper/circuit-breaker/resume",
                data=json.dumps({"reason": "DD anchor reset approved", "mode": "dd"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_ok_cb, timeout=5) as resp_cb:
                assert resp_cb.status == 200
                body_cb = json.loads(resp_cb.read().decode("utf-8"))
                assert body_cb["ok"] and not body_cb["circuit_breaker"]["dd_tripped"]
        finally:
            srv_ch.shutdown()
            srv_ch.server_close()
            eng_ch.stop()

    print("[TEST 15] V4.3.4 Phase 1 CB, Daily UTC, 9 Accounting V4.3 & P0 Fixes PASSED")


def test_phase2_runtime_data_and_sqlite_resilience() -> None:
    """Phase 2 [TEST 16]: F-14, F-15b, F-16 (5xx/RPC429/Token-2022/redact), F-17, F-18 (persisted strikes), F-19 (headless watchdog/stop), F-20 (heap/CAS), F-21 (safe JSON/peak_ts/WAL)."""
    import sqlite3
    import live_prices as _lp_mod
    import solana_rpc as _rpc_mod
    from live_prices import LivePriceFeed
    from net_utils import is_valid_sol_address
    from solana_rpc import SolanaRpcPreChecker, parse_mint_account_info

    # 1. F-16 NET-P1-05: 5xx multi-chunk abort + zero secret in URL redaction + Token-2022 & RPC 429 cooldown
    feed = LivePriceFeed()
    orig_gjs = _lp_mod._get_json_status
    jup_calls = [0]
    ds_calls = [0]
    def _mock_503(url, *_a, **_kw):
        if "jup.ag" in url:
            jup_calls[0] += 1
        elif "dexscreener.com" in url:
            ds_calls[0] += 1
        return None, 503
    _lp_mod._get_json_status = _mock_503
    try:
        cas120 = []
        alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
        for i in range(120):
            prefix = f"{alphabet[i // 50]}{alphabet[i % 50]}"
            addr_i = prefix + "1" * 42
            assert is_valid_sol_address(addr_i)
            cas120.append(addr_i)
        feed.fetch_batch(cas120, force_dexs=True)
        assert jup_calls[0] == 1 and ds_calls[0] == 1, f"503 chunk 1 failed to abort remaining chunks: jup={jup_calls[0]} ds={ds_calls[0]}"
    finally:
        _lp_mod._get_json_status = orig_gjs

    from net_utils import redact_url
    red_u = redact_url("https://mainnet.helius-rpc.com/?api-key=SUPERSECRET999")
    assert "SUPERSECRET999" not in red_u and "api-key=" in red_u

    # Token-2022 PermanentDelegate + RPC 429 cooldown
    t22_resp = {
        "result": {
            "value": {
                "owner": "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
                "data": {
                    "parsed": {
                        "type": "mint",
                        "info": {
                            "mintAuthority": None,
                            "freezeAuthority": None,
                            "decimals": 6,
                            "supply": "1000000000",
                            "extensions": [{"extension": "permanentDelegate", "state": {"delegate": "SomeBadWallet"}}],
                        },
                    }
                },
            }
        }
    }
    pm = parse_mint_account_info(t22_resp)
    assert pm["ok"] and pm["is_token_2022"] and "permanentDelegate" in pm["risky_extensions"]

    rpc = SolanaRpcPreChecker()
    orig_rpc_post = _rpc_mod._rpc_post_status
    orig_dns = _rpc_mod.is_public_host
    _rpc_mod.is_public_host = lambda _h: True
    rpc_calls = [0]
    def _mock_rpc_429(*_a, **_kw):
        rpc_calls[0] += 1
        return None, 429
    _rpc_mod._rpc_post_status = _mock_rpc_429
    try:
        assert rpc.check_token("https://mainnet.helius-rpc.com/?api-key=k1234", "RPK1111111111111111111111111111111111111111") is None
        assert rpc.check_token("https://mainnet.helius-rpc.com/?api-key=k1234", "RPK2111111111111111111111111111111111111111") is None
        assert rpc_calls[0] == 1, f"RPC 429 cooldown did not stop 2nd call: {rpc_calls[0]}"
    finally:
        _rpc_mod._rpc_post_status = orig_rpc_post
        _rpc_mod.is_public_host = orig_dns

    # 2. F-17: None bundler/dev_hold gives +0 bonus (-18 vs explicit 0.0); _fetch_hot_searches does NOT fake cre_cnt=0
    info_zero = _sample_midcap_info(mc=1_800_000.0, liq=150_000.0)
    info_none = _sample_midcap_info(mc=1_800_000.0, liq=150_000.0)
    info_none["stat"].pop("top_bundler_trader_percentage", None)
    info_none["stat"].pop("dev_team_hold_rate", None)
    h_mod = _sample_holders()
    for hi in range(3):
        h_mod["list"][hi]["is_transfer"] = True
        h_mod["list"][hi]["amount_percentage"] = 0.02
    aud_zero = evaluate_deep_audit(info_zero, _sample_sec(lp_burned=0.92), h_mod, DEFAULT_SETTINGS)
    aud_none = evaluate_deep_audit(info_none, _sample_sec(lp_burned=0.92), h_mod, DEFAULT_SETTINGS)
    assert (aud_zero["safety_score"] - aud_none["safety_score"]) == 18, (
        f"Expected -18 safety diff for missing bundler/dev metrics, got {aud_zero['safety_score']} vs {aud_none['safety_score']}"
    )

    with tempfile.TemporaryDirectory() as tmp:
        db = RadarDB(os.path.join(tmp, "p2.db"))
        cfg = db.get_settings()
        eng = RadarEngine(db=db, client=GmgnClient(max_calls_per_min=10, priority_extra=4))

        # F-14: 0-quota DexScreener pre-filter skips dead vol_1h tokens without spending GMGN token_info call
        ca_dead = "DEAD111111111111111111111111111111111111111"
        gmgn_ti_calls = [0]
        def _count_ti(_a):
            gmgn_ti_calls[0] += 1
            return None
        eng.client.token_info = _count_ti
        eng.price_feed.prices[ca_dead] = {"price": 1.0, "mc": 500_000.0, "liquidity": 50_000.0, "vol_1h": 400.0, "ts": int(time.time()), "dexs_ts": int(time.time())}
        eng._run_auto_audit(ca_dead, "trending:24h:midcap", cfg)
        assert gmgn_ti_calls[0] == 0, f"Dead DexS cache burned GMGN token_info call: {gmgn_ti_calls[0]}"

        # F-17 hot_search omits cre_cnt -> passes None (not 0) and passes real cre_cnt when provided (80 -> rejected!)
        enq_cands = []
        orig_enq = eng._enqueue_candidate
        eng._enqueue_candidate = lambda addr, tag, cand, s, **kw: enq_cands.append((addr, cand)) or True
        ca_hs1 = "HS11111111111111111111111111111111111111111"
        ca_hs2 = "HS22222222222222222222222222222222222222222"
        eng.client.market_hot_searches = lambda *_a, **_kw: [{"tokens": [
            {"address": ca_hs1, "symbol": "HS1", "price": 1.0, "market_cap": 600_000, "liquidity": 60_000, "volume_1h": 30_000, "holder_count": 1000},
            {"address": ca_hs2, "symbol": "HS2", "price": 1.0, "market_cap": 600_000, "liquidity": 60_000, "volume_1h": 30_000, "holder_count": 1000, "creator_created_count": 80},
        ]}]
        eng._fetch_hot_searches("1h", 250_000, 15_000_000, cfg)
        eng._enqueue_candidate = orig_enq
        assert enq_cands[0][1]["creator_created_count"] is None
        assert enq_cands[1][1]["creator_created_count"] == 80

        # F-15b: _sniper_tick refuses 3-hour stale stored_k15 when Gecko OHLCV returns []
        ca_sn = "SN15111111111111111111111111111111111111111"
        aud_sn = evaluate_deep_audit(
            _sample_midcap_info(addr=ca_sn, sym="SN15", price=1.0, mc=1_000_000.0, liq=100_000.0),
            _sample_sec(), _sample_holders(), cfg,
            kline_15m_data=_make_candles_15m("up", base=0.9, n=48),
        )
        aud_sn["verdict"] = "SCOUT_PASS"; aud_sn["entry_stage"] = "ARMED"; aud_sn["quote_ts"] = int(time.time()) - 3 * 3600
        db.upsert_audit(aud_sn)
        conn_sn = sqlite3.connect(db.db_path)
        try:
            conn_sn.execute("UPDATE audits SET quote_ts = ?, updated_ts = ? WHERE address = ?", (int(time.time()) - 3 * 3600, int(time.time()) - 3 * 3600, ca_sn))
            conn_sn.commit()
        finally:
            conn_sn.close()
        eng.price_feed.prices[ca_sn] = {"price": 1.03, "mc": 1_030_000.0, "liquidity": 100_000.0, "chg_5m": 2.5, "buys_5m": 15, "sells_5m": 5, "vol_5m": 6000.0, "ts": int(time.time()), "dexs_ts": int(time.time())}
        eng.price_feed.fetch_ohlcv_5m = lambda *_a, **_kw: _make_candles_15m("up", base=1.0, n=18)
        eng.price_feed.fetch_ohlcv_15m = lambda *_a, **_kw: []
        eng._sniper_tick([db.get_audit(ca_sn)], {ca_sn: 1_000_000.0}, cfg)
        assert db.get_audit(ca_sn)["entry_stage"] == "ARMED", "F-15b triggered sniper entry from 3h stale stored_k15!"

        # F-20 ENG-P2-01: Heap exact sequence check prevents stale re-pop after pop & lower re-enqueue
        ca_qa = "QAAA111111111111111111111111111111111111111"
        ca_qb = "QBBB111111111111111111111111111111111111111"
        eng._enqueue_candidate(ca_qa, "dexs:midcap", None, cfg, base_prio=50.0, open_addrs=set())
        eng._enqueue_candidate(ca_qa, "kol_buy:x", None, cfg, base_prio=90.0, open_addrs=set())
        pop1 = eng._pop_highest_priority()
        assert pop1 and pop1[0] == ca_qa
        eng._enqueue_candidate(ca_qa, "dexs:midcap", None, cfg, base_prio=40.0, open_addrs=set())
        eng._enqueue_candidate(ca_qb, "dexs:midcap", None, cfg, base_prio=45.0, open_addrs=set())
        pop2 = eng._pop_highest_priority()
        assert pop2 and pop2[0] == ca_qb, f"ENG-P2-01 popped stale upgraded entry {pop2} before QBBB(45)!"

        # F-20 ENG-P2-02: Concurrent manual_audit upgrade prevents slow _run_auto_audit from expiring SCOUT_PASS via CAS guard
        ca_cas = "CASS111111111111111111111111111111111111111"
        aud_w0 = evaluate_deep_audit(_sample_midcap_info(addr=ca_cas, sym="CAS", price=1.0, mc=1e6, vol_1h=10_000.0, vol_5m=300.0), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(aud_w0)
        def _slow_dead_info(a):
            aud_sp = evaluate_deep_audit(_sample_midcap_info(addr=ca_cas, sym="CAS", price=1.0, mc=1e6, liq=120_000.0, vol_1h=70_000.0, vol_5m=6_000.0), _sample_sec(), _sample_holders(), cfg)
            db.upsert_audit(aud_sp)
            conn_c = sqlite3.connect(db.db_path)
            try:
                conn_c.execute("UPDATE audits SET updated_ts = updated_ts + 10 WHERE address = ?", (ca_cas,))
                conn_c.commit()
            finally:
                conn_c.close()
            return _sample_midcap_info(addr=ca_cas, sym="CAS", price=1.0, mc=1e6, liq=5_000.0, vol_1h=500.0)
        eng.client.token_info = _slow_dead_info
        eng._run_auto_audit(ca_cas, "trending:6h:midcap", cfg)
        assert db.get_audit(ca_cas)["verdict"] == "SCOUT_PASS", "ENG-P2-02 slow auto audit clobbered newer SCOUT_PASS!"

        # F-21 corrupt JSON resilience + peak_ts + entry_audit_json + WAL checkpoint + F-18 persisted SL strike across restart
        ca_fk = "JSON111111111111111111111111111111111111111"
        aud_fk = evaluate_deep_audit(_sample_midcap_info(addr=ca_fk, sym="JOK", price=1.0, mc=1e6, liq=90_000.0), _sample_sec(), _sample_holders(), cfg)
        db.upsert_audit(aud_fk)
        conn_j = sqlite3.connect(db.db_path)
        try:
            conn_j.execute("UPDATE audits SET detail_json = 'broken{json', reasons_json = '{bad' WHERE address = ?", (ca_fk,))
            conn_j.commit()
        finally:
            conn_j.close()
        bad_row = db.get_audit(ca_fk)
        assert bad_row and bad_row["detail"] == {} and bad_row["reasons"] == []

        # F-18 persisted SL strike + peak_ts + entry_audit_json
        clk_r = [1_760_500_000.0]
        db_s = RadarDB(os.path.join(tmp, "strikes.db"), clock_fn=lambda: clk_r[0], mono_fn=lambda: clk_r[0])
        cfg_s = db_s.update_settings({"equal_risk_sizing": False})
        ca_st = "STRK111111111111111111111111111111111111111"
        aud_st = evaluate_deep_audit(_sample_midcap_info(addr=ca_st, sym="STRK", price=1.0, mc=1e6, liq=100_000.0), _sample_sec(), _sample_holders(), cfg_s)
        db_s.upsert_audit(aud_st)
        pt_s = db_s.open_paper_trade(aud_st, cfg_s, live_price=1.0, live_mc=1e6, live_liq=100_000.0)
        assert pt_s and int(pt_s.get("peak_ts") or 0) == int(clk_r[0])
        ej = json.loads(pt_s.get("entry_audit_json") or "{}")
        assert ej.get("score") == aud_st["score"] and "holders" in ej

        # Strike-1 below SL -> restart DB/Engine -> 1 tick >=6s later MUST immediately close CLOSED_SL!
        sl_p = float(pt_s["sl_price"])
        u_s1 = db_s.update_paper_trade_price(int(pt_s["id"]), sl_p * 0.98, 700_000.0, live_liq=100_000.0, settings=cfg_s, sl_min_confirm_sec=6.0)
        assert u_s1 and u_s1["status"] == "OPEN" and int(u_s1.get("sl_strike_ts") or 0) == int(clk_r[0])
        clk_r[0] += 8.0
        db_s_re = RadarDB(db_s.db_path, clock_fn=lambda: clk_r[0], mono_fn=lambda: clk_r[0])
        u_s2 = db_s_re.update_paper_trade_price(int(pt_s["id"]), sl_p * 0.97, 690_000.0, live_liq=100_000.0, settings=cfg_s, sl_min_confirm_sec=6.0)
        assert u_s2 and u_s2["status"] == "CLOSED_SL", f"F-18 lost Strike-1 across DB restart: {u_s2}"
        assert isinstance(db_s_re.wal_checkpoint_passive(), tuple)

        # F-19 Headless watchdog starts & joins cleanly in stop()
        eng_w = RadarEngine(db=db_s_re, client=GmgnClient(max_calls_per_min=10, priority_extra=4))
        eng_w._tick = lambda: None
        eng_w._price_tick = lambda: None
        eng_w.start()
        try:
            assert eng_w._watchdog_thread is not None and eng_w._watchdog_thread.is_alive()
            assert eng_w.health_status()["ok"]
        finally:
            t_stop0 = time.monotonic()
            eng_w.stop()
            assert (time.monotonic() - t_stop0) < 5.0 and not eng_w.running
        eng.stop()

    print("[TEST 16] V4.3.4 Phase 2 Runtime, Network 5xx/RPC, F-17, F-18 Strikes, F-19 Watchdog, F-20 Heap/CAS & F-21 PASSED")


def test_phase3_strategy_ssot_and_experiments() -> None:
    import glob
    from auditor import (
        compute_position_size_usd,
        compute_post_tp1_trailing_trigger,
        compute_soft_bep_trigger_pct,
        evaluate_kill_switches,
        quick_screen_candidate,
    )
    from narrative import matches_ct_watchlist, parse_ct_watchlist

    cfg_base = dict(DEFAULT_SETTINGS)

    # 1. F-25a SSOT: kill switches, CT matching, Soft BEP & trailing trigger shared math
    ct_set = parse_ct_watchlist("$LAURA, So11111111111111111111111111111111111111112")
    assert matches_ct_watchlist(ct_set, "ANY1111111111111111111111111111111111111111", "$laura") is True
    assert matches_ct_watchlist(ct_set, "So11111111111111111111111111111111111111112", "OTHER") is True
    assert compute_soft_bep_trigger_pct(20.0, 1.15) == 9.7
    assert abs(compute_post_tp1_trailing_trigger(1.55, 1.15, adaptive=False) - 1.55) < 1e-9
    assert abs(compute_post_tp1_trailing_trigger(1.55, 1.15, adaptive=True) - 1.22) < 1e-9
    assert abs(compute_post_tp1_trailing_trigger(1.55, 1.40, adaptive=True) - 1.46) < 1e-9

    # 2. Exp A (F-03, F-04, F-05): Early CTO (LAURA/ASSTRA) & CEX transfer_in (PINO) & discovery priority
    eng_exp = RadarEngine(db=RadarDB(os.path.join(tempfile.gettempdir(), f"p3_prio_{int(time.time()*1000)}.db")), client=GmgnClient())
    try:
        p_24h = eng_exp._compute_priority("trending:24h:midcap", {"mc": 4_000_000, "smart": 10, "kol": 1, "visiting": 20})
        p_1h_early = eng_exp._compute_priority("trending:1h:midcap", {"mc": 450_000, "smart": 10, "kol": 1, "visiting": 20})
        assert p_1h_early > p_24h + 10.0, f"F-03 failed to prioritize emerging <$1M over 24h trending: {p_1h_early} vs {p_24h}"
    finally:
        try:
            os.remove(eng_exp.db.db_path)
        except OSError:
            pass

    # F-04: Early CTO exemption (e.g. LAURA/ASSTRA style $450K MC, 750 holders, $45k LP, 0.05% dev, cre_cnt=80, rug=85%, cto_flag=True)
    laura_info = _sample_midcap_info(addr="LAUR111111111111111111111111111111111111111", sym="LAURA", mc=450_000.0, liq=45_000.0, holders=750)
    laura_info["stat"]["creator_created_count"] = 80
    laura_info["stat"]["dev_team_hold_rate"] = 0.0005
    laura_info["dev"]["rug_ratio"] = 0.85
    laura_info["dev"]["cto_flag"] = True
    aud_l_base = evaluate_deep_audit(laura_info, _sample_sec(lp_burned=0.98), _sample_holders(), cfg_base)
    assert aud_l_base["verdict"] == "REJECTED"
    cfg_exp_a = dict(cfg_base, cto_early_exemption=True, cex_transfer_in_exemption=True)
    aud_l_exp = evaluate_deep_audit(laura_info, _sample_sec(lp_burned=0.98), _sample_holders(), cfg_exp_a)
    assert aud_l_exp["verdict"] != "REJECTED" and aud_l_exp["detail"]["cto_early_exempt"] is True
    # Safety check: if dev holds >= 0.5%, early CTO MUST still reject!
    laura_bad_dev = _sample_midcap_info(addr="LAUB111111111111111111111111111111111111111", sym="LAUB", mc=450_000.0, liq=45_000.0, holders=750)
    laura_bad_dev["stat"]["creator_created_count"] = 80
    laura_bad_dev["stat"]["dev_team_hold_rate"] = 0.005
    laura_bad_dev["dev"]["cto_flag"] = True
    assert evaluate_deep_audit(laura_bad_dev, _sample_sec(lp_burned=0.98), _sample_holders(), cfg_exp_a)["verdict"] == "REJECTED"
    # Stage-full LP guard: unburned/unlocked LP (50% < 95%) MUST still reject even with cto_flag=True
    assert evaluate_deep_audit(laura_info, _sample_sec(lp_burned=0.50), _sample_holders(), cfg_exp_a)["verdict"] == "REJECTED"
    # Stage-quick & stage-fast passthrough for clean early CTO when Exp A is enabled
    cand_early_cto = {
        "mc": 450_000.0, "liq": 45_000.0, "vol_1h": 35_000.0, "bundler": 8.0, "top10": 18.0,
        "dev_hold": 0.05, "rug_ratio": 0.85, "creator_created_count": 80, "holders": 750, "cto_flag": True,
    }
    ok_q_base, _ = quick_screen_candidate(cand_early_cto, cfg_base)
    assert ok_q_base is False, "Baseline must keep rejecting early CTO at stage=quick"
    ok_q_exp, reds_q_exp = quick_screen_candidate(cand_early_cto, cfg_exp_a)
    assert ok_q_exp is True, f"Exp A stage=quick must let clean early CTO reach full audit, got {reds_q_exp}"
    cand_no_cto_meta = dict(cand_early_cto)
    cand_no_cto_meta.pop("cto_flag")
    ok_q_nometa, reds_q_nometa = quick_screen_candidate(cand_no_cto_meta, cfg_exp_a)
    assert ok_q_nometa is True, f"Exp A stage=quick must defer clean early CTO when leaderboard omits cto_flag, got {reds_q_nometa}"
    ok_q_bad_dev, _ = quick_screen_candidate(dict(cand_early_cto, dev_hold=0.5), cfg_exp_a)
    assert ok_q_bad_dev is False, "Exp A stage=quick must still reject unsafe dev_hold=0.5"
    reds_fast, _, flags_fast = evaluate_kill_switches(
        stage="fast", mc=450_000.0, liq=45_000.0, vol_1h=35_000.0, bundler_pct=8.0, bot_pct=0.0,
        top10_pct=18.0, dev_hold_pct=0.05, rug_ratio_pct=85.0, cre_cnt=80, del_post=0, renames=0,
        holders=750, settings=cfg_exp_a, vol_is_avg=False, holders_missing=False,
        cto_flag=False, dexscr_upd=True,
    )
    assert reds_fast == [] and flags_fast.get("early_cto_used") is True, f"Exp A stage=fast must accept dexscr_upd=True, got {reds_fast}, {flags_fast}"

    # F-05: CEX transfer_in context (PINO style: CEX present, 1400 holders, bundler 9%, 7/14 transfer_in)
    pino_info = _sample_midcap_info(addr="PINO111111111111111111111111111111111111111", sym="PINO", mc=950_000.0, liq=90_000.0, holders=1400)
    h_pino = _sample_holders(with_cex=True)
    for row_h in h_pino["list"][2:9]:
        row_h["transfer_in"] = True
    aud_p_base = evaluate_deep_audit(pino_info, _sample_sec(), h_pino, cfg_base)
    aud_p_exp = evaluate_deep_audit(pino_info, _sample_sec(), h_pino, cfg_exp_a)
    assert aud_p_base["verdict"] == "REJECTED" and aud_p_exp["verdict"] != "REJECTED" and aud_p_exp["detail"]["cex_ti_exempt"] is True

    # 3. Exp B (F-06, F-07): Scoring dedup + stale decay & Watchlist cap 60 + 1x grace extension
    stale_info = _sample_midcap_info(addr="STAL111111111111111111111111111111111111111", sym="STAL", vol_1h=40_000.0)
    stale_info["creation_timestamp"] = int(time.time()) - 30 * 3600
    h_acc = _sample_holders(with_cex=True)
    for row_h in h_acc["list"][2:8]:
        row_h["buy_volume_cur"] = 2500.0
        row_h["sell_volume_cur"] = 200.0
    aud_s_base = evaluate_deep_audit(stale_info, _sample_sec(), h_acc, cfg_base)
    aud_s_expb = evaluate_deep_audit(stale_info, _sample_sec(), h_acc, dict(cfg_base, scoring_v2_clean=True))
    assert aud_s_expb["fuel_score"] < aud_s_base["fuel_score"], f"Exp B failed to remove double-count + stale decay: {aud_s_expb['fuel_score']} vs {aud_s_base['fuel_score']}"

    with tempfile.TemporaryDirectory() as tmp3:
        db3 = RadarDB(os.path.join(tmp3, "p3.db"))
        eng3 = RadarEngine(db=db3, client=GmgnClient())
        try:
            # Watchlist 1x grace extension when vol_5m >= $1K & buys > sells, capped by hard TTL
            cfg_wl = dict(cfg_base, watchlist_expire_mins=45.0, watchlist_grace_mins=15.0, max_active_watchlist=3)
            now3 = int(time.time())
            a_g = evaluate_deep_audit(_sample_midcap_info(addr="GRAC111111111111111111111111111111111111111", sym="GRAC", vol_1h=10_000.0, vol_5m=300.0), _sample_sec(), _sample_holders(), cfg_wl)
            a_g["verdict"] = "WATCHLIST"; db3.upsert_audit(a_g)
            c3 = sqlite3.connect(db3.db_path)
            try:
                c3.execute("UPDATE audits SET updated_ts = ? WHERE address = ?", (now3 - 50 * 60, a_g["address"]))
                c3.commit()
            finally:
                c3.close()
            eng3.price_feed.prices[a_g["address"]] = {
                "price": 1.0, "mc": 1_000_000.0, "liquidity": 80_000.0,
                "vol_1h": 2_500.0, "vol_5m": 1_200.0, "buys_5m": 12, "sells_5m": 4,
                "ts": now3, "dexs_ts": now3,
            }
            eng3._lifecycle_tick(db3.list_audits("WATCHLIST"), [], [], {a_g["address"]: 1_000_000.0}, cfg_wl)
            assert db3.get_audit(a_g["address"])["verdict"] == "WATCHLIST", "1x grace failed on active 5m flow!"
            # Second tick with grace ALREADY used expires when still below watch vol floor
            eng3._lifecycle_tick(db3.list_audits("WATCHLIST"), [], [], {a_g["address"]: 1_000_000.0}, cfg_wl)
            assert db3.get_audit(a_g["address"])["verdict"] == "EXPIRED", "Grace exceeded 1x limit!"

            # Watchlist capacity cap evicts lowest score non-CT row cleanly
            for idx_w, sc_w in enumerate((62, 64, 71, 74)):
                ca_w = f"WCAP{idx_w}" + "1" * 38
                aw = evaluate_deep_audit(_sample_midcap_info(addr=ca_w, sym=f"WC{idx_w}", vol_1h=10_000.0, vol_5m=300.0), _sample_sec(), _sample_holders(), cfg_wl)
                aw["verdict"] = "WATCHLIST"; aw["score"] = sc_w
                db3.upsert_audit(aw)
            eng3._lifecycle_tick(db3.list_audits("WATCHLIST"), [], [], {}, cfg_wl)
            assert len(db3.list_audits("WATCHLIST")) == 3
            assert db3.get_audit("WCAP0" + "1" * 38)["verdict"] == "EXPIRED"

            # 4. Exp C (F-02, F-08b, F-10, F-11)
            cfg_c = dict(
                cfg_base,
                soft_bep_mode="net_plus3",
                adaptive_post_tp1_trailing=True,
                fee_aware_sizing=True,
                lp_exposure_cap_pct=0.12,
                progressive_loss_cooldown=True,
                ca_max_loss_entries=2,
            )
            sz_lp = compute_position_size_usd(35.0, 20.0, 20.0, True, round_trip_cost_pct=4.0, liq_usd=25_000.0, lp_cap_pct=0.12)
            assert abs(sz_lp - 30.0) < 0.01  # $25k * 0.12% = $30 < $35
            # F-10a/b + F-02 slippage telemetry
            a_c3 = evaluate_deep_audit(_sample_midcap_info(addr="EXPC111111111111111111111111111111111111111", sym="EXPC", price=0.0010, mc=500_000.0, liq=50_000.0), _sample_sec(), _sample_holders(), cfg_c)
            db3.upsert_audit(a_c3)
            pt_c3 = db3.open_paper_trade(a_c3, cfg_c, live_price=0.0010, live_mc=500_000.0, live_liq=50_000.0)
            assert pt_c3 and "slip_pct" in pt_c3["events_log"][0] and "slip_usd" in pt_c3["events_log"][0]
            # Net Soft BEP (+3%) instead of -3%
            u_sb3 = db3.update_paper_trade_price(pt_c3["id"], pt_c3["entry_price"] * 1.22, 610_000.0, live_liq=50_000.0, settings=cfg_c)
            assert u_sb3 and abs(u_sb3["sl_price"] - pt_c3["entry_price"] * 1.03) < 1e-9, f"F-10b failed: {u_sb3}"
            # Adaptive post-TP1 trailing arms at 1.46x (< legacy 1.55x!)
            u_tp1_c = db3.update_paper_trade_price(pt_c3["id"], pt_c3["entry_price"] * 1.41, 705_000.0, live_liq=55_000.0, settings=cfg_c)
            assert u_tp1_c["tp1_hit"] == 1 and u_tp1_c["trailing_stop_price"] == 0.0
            u_trl_c = db3.update_paper_trade_price(pt_c3["id"], pt_c3["entry_price"] * 1.47, 735_000.0, live_liq=55_000.0, settings=cfg_c)
            assert u_trl_c["trailing_stop_price"] > 0.0 and "slip_pct" in u_trl_c["events_log"][2]

            # F-08b progressive cooldown & per-CA 2-loss cap (JOB stops at 2x, TWO profitable recovery preserved!)
            ca_job = "JOB2111111111111111111111111111111111111111"
            now_j = int(time.time())
            cj = sqlite3.connect(db3.db_path)
            try:
                for idx_j in range(2):
                    cj.execute(
                        "INSERT INTO paper_trades (address, symbol, name, status, entry_ts, close_ts, entry_price, entry_mc, current_price, current_mc, peak_price, peak_mult, initial_usd, remaining_frac, realized_usd, sl_price, tp1_price, tp2_price, tp3_price, last_update_ts, fee_usd) "
                        "VALUES (?, 'JOB', 'Job', 'CLOSED_SL', ?, ?, 1.0, 1e6, 0.8, 8e5, 1.0, 1.0, 35.0, 0.0, 26.0, 0.8, 1.4, 2.0, 3.0, ?, 0.7)",
                        (ca_job, now_j - (40 - idx_j * 10) * 3600, now_j - 30 * 3600, now_j - 30 * 3600),
                    )
                cj.commit()
            finally:
                cj.close()
            # 30h elapsed -> legacy 12h would allow re-entry, progressive 48h & 2-loss 72h cap BLOCKS it!
            assert db3.in_revenge_cooldown(ca_job, 12.0, progressive=False, max_loss_entries=0)[0] is False
            assert db3.in_revenge_cooldown(ca_job, 12.0, progressive=True, max_loss_entries=2)[0] is True
        finally:
            eng3.stop()

    # 5. F-01 stays DEFERRED: zero live wallet signing modules
    py_files = [os.path.basename(p).lower() for p in glob.glob(os.path.join(os.path.dirname(__file__), "*.py"))]
    assert not any(k in fn for fn in py_files for k in ("wallet", "signer", "jito"))

    print("[TEST 16.5] V4.3.4 Phase 3 SSOT (F-25a), Exp A/B/C & F-01 DEFERRED PASSED")


def test_phase4_http_security_ui_and_docs() -> None:
    import http.client
    from threading import Thread
    from server import RadarHandler, RadarHTTPServer

    # 1. F-25b Sniper Wait message distinguishes Higher-Low vs buy dominance
    a_w = evaluate_deep_audit(_sample_midcap_info(), _sample_sec(), _sample_holders(), DEFAULT_SETTINGS)
    now_s = int(time.time())
    flat_5m = [
        {"ts": float(now_s - i * 300), "open": 0.99, "high": 1.00, "low": 0.985, "close": 0.995, "volume": 5000.0}
        for i in range(10, 1, -1)
    ] + [{"ts": float(now_s - 300), "open": 0.995, "high": 1.00, "low": 0.960, "close": 0.998, "volume": 5000.0}]
    act_hl, note_hl = evaluate_sniper_trigger(a_w, 0.998, 998_000.0, 90_000.0, 0.4, 14, 5, 5000.0, flat_5m, DEFAULT_SETTINGS, kline_15m=a_w["detail"]["kline_15m"])
    assert act_hl == "WAIT" and "Higher-Low" in note_hl and "dominasi beli" not in note_hl, f"F-25b message inaccurate: {note_hl}"

    # 2. F-23 Caddyfile CSP hardened
    caddy_tpl = open(os.path.join(os.path.dirname(__file__), "deploy", "Caddyfile.template"), encoding="utf-8").read()
    assert "script-src 'self'" in caddy_tpl and "object-src 'none'" in caddy_tpl and "frame-ancestors 'none'" in caddy_tpl

    # 3. F-23 + F-26 HTTP Contracts (float ID 400, settings validation 400, exponential auth lockout, CB resume)
    with tempfile.TemporaryDirectory() as tmp4:
        db4 = RadarDB(os.path.join(tmp4, "p4.db"))
        eng4 = RadarEngine(db=db4, client=GmgnClient(max_calls_per_min=10, priority_extra=4))
        httpd = RadarHTTPServer(("127.0.0.1", 0), RadarHandler, eng4, db4, auth_user="admin", auth_pass="supersecret42")
        port = httpd.server_address[1]
        t_srv = Thread(target=httpd.serve_forever, daemon=True)
        t_srv.start()
        try:
            import base64
            good_auth = "Basic " + base64.b64encode(b"admin:supersecret42").decode()
            bad_auth = "Basic " + base64.b64encode(b"admin:wrong").decode()
            hdrs_ok = {
                "Authorization": good_auth,
                "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{port}",
                "Host": f"127.0.0.1:{port}",
                "X-DNSBP-Req": "1",
            }

            def _req(method: str, path: str, body_obj: Optional[dict[str, Any]] = None, hdrs: Optional[dict[str, str]] = None) -> tuple[int, dict[str, Any]]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    raw_b = json.dumps(body_obj).encode("utf-8") if body_obj is not None else b""
                    conn.request(method, path, body=raw_b, headers=hdrs or hdrs_ok)
                    resp = conn.getresponse()
                    data = json.loads(resp.read().decode("utf-8") or "{}")
                    return resp.status, data
                finally:
                    conn.close()

            # /api/state exposes circuit_breaker dict
            st, js_st = _req("GET", "/api/state")
            assert st == 200 and "circuit_breaker" in js_st

            # Float id=1.9 -> HTTP 400 on /api/paper/close
            st_fl, _ = _req("POST", "/api/paper/close", {"id": 1.9})
            assert st_fl == 400, f"Expected 400 for float ID 1.9, got {st_fl}"

            # Invalid mc_min >= mc_max & budget <= 0 -> HTTP 400 on /api/settings
            st_mc, _ = _req("POST", "/api/settings", {"mc_min": 5_000_000, "mc_max": 1_000_000})
            assert st_mc == 400, f"Expected 400 for mc_min >= mc_max, got {st_mc}"
            st_bg, _ = _req("POST", "/api/settings", {"paper_starting_budget": 0})
            assert st_bg == 400, f"Expected 400 for budget=0, got {st_bg}"
            st_sb, _ = _req("POST", "/api/settings", {"soft_bep_mode": "invalid_mode"})
            assert st_sb == 400, f"Expected 400 for invalid soft_bep_mode, got {st_sb}"
            clamped_p3 = db4.update_settings({
                "lp_exposure_cap_pct": -1.0,
                "watchlist_grace_mins": -10.0,
                "max_active_watchlist": 5,
                "ca_max_loss_entries": 99,
            })
            assert clamped_p3["lp_exposure_cap_pct"] == 0.0
            assert clamped_p3["watchlist_grace_mins"] == 0.0
            assert clamped_p3["max_active_watchlist"] == 10
            assert clamped_p3["ca_max_loss_entries"] == 10

            # CB resume validation + valid round-trip
            st_cbr0, _ = _req("POST", "/api/paper/circuit-breaker/resume", {"reason": ""})
            st_cbr1, js_cbr1 = _req("POST", "/api/paper/circuit-breaker/resume", {"mode": "all", "reason": "Audit OK"})
            assert st_cbr0 == 400 and st_cbr1 == 200 and js_cbr1.get("ok") is True

            # Exponential auth lockout: stage 0 = 30s -> fast-forward unlock -> stage 1 = 60s!
            bad_h = {"Authorization": bad_auth}
            for _ in range(5):
                sb, _ = _req("GET", "/api/state", hdrs=bad_h)
                assert sb == 401
            with httpd._auth_lock:
                ip_k = next(iter(httpd._auth_fails.keys()))
                e0 = httpd._auth_fails[ip_k]
                dur0 = e0[1] - e0[2]
                assert 25.0 <= dur0 <= 35.0 and e0[3] == 1, f"Expected 30s stage 1 lockout, got {e0}"
                httpd._auth_fails[ip_k] = (0, e0[2] - 1.0, e0[2], e0[3])  # expire lock while preserving stage=1
            for _ in range(5):
                sb2, _ = _req("GET", "/api/state", hdrs=bad_h)
                assert sb2 == 401
            with httpd._auth_lock:
                e1 = httpd._auth_fails[ip_k]
                dur1 = e1[1] - e1[2]
                assert 55.0 <= dur1 <= 65.0 and e1[3] == 2, f"Expected 60s stage 2 backoff, got {e1}"

            # During active lockout, requests return 429; clearing lockout restores 404 for unknown route
            st_blk, _ = _req("GET", "/api/state")
            assert st_blk == 429
            with httpd._auth_lock:
                httpd._auth_fails.clear()
            st_404, _ = _req("GET", "/api/nonexistent-route")
            assert st_404 == 404
        finally:
            httpd.shutdown()
            httpd.server_close()
            eng4.stop()

    print("[TEST 17] V4.3.4 Phase 4 Security (Float ID, Settings 400, Exp Lockout, CSP), UI/F-25b & HTTP Contracts PASSED")


def test_discovery_v21_pipeline() -> None:
    """Discovery V2.1: Lower-MC Early Discovery tier, Age/Phase Adaptive Vol Gate, Hard Safety Guards & Controlled Scoring V2."""
    from auditor import evaluate_kill_switches

    cfg_v21 = dict(
        DEFAULT_SETTINGS,
        early_discovery_enabled=True,
        early_mc_min=80_000,
        early_min_liquidity=15_000,
        adaptive_vol_by_phase=True,
        scoring_v2_clean=True,
        cto_early_exemption=True,
        cex_transfer_in_exemption=True,
    )

    # 1. Age/Phase Adaptive Volume Gate
    # Young token (<2h) at $300K MC with strong 5m velocity ($1.6K) & buyer flow ($8K buy vs $4K sell) passes confirmed adaptive gate
    ok_y, is_ad_y, note_y = passes_volume_gate(
        12_000.0, 1_600.0, 12_000.0, 45_000.0, 8_000.0, 4_000.0, cfg_v21,
        age_hours=0.6, mc=300_000.0, discovery_phase="confirmed", buys_5m=14, sells_5m=6,
    )
    assert ok_y and is_ad_y and "Adaptive" in note_y, f"Young <2h token wrongly rejected: {ok_y}, {note_y}"
    # Stale 20h token with identical thin $12K vol / $45K LP MUST NOT pass confirmed gate
    ok_old, _, _ = passes_volume_gate(
        12_000.0, 1_600.0, 12_000.0, 45_000.0, 8_000.0, 4_000.0, cfg_v21,
        age_hours=20.0, mc=300_000.0, discovery_phase="confirmed", buys_5m=14, sells_5m=6,
    )
    assert not ok_old, "Stale 20h low-vol token bypassed confirmed volume gate!"
    # Early Discovery (<2h, $120K MC) accepts $2.5K 1h / $500 5m young launch flow
    ok_e, _, _ = passes_volume_gate(
        2_500.0, 500.0, 2_500.0, 20_000.0, 1_600.0, 900.0, cfg_v21,
        age_hours=0.4, mc=120_000.0, discovery_phase="early", buys_5m=8, sells_5m=3,
    )
    assert ok_e, "Young early-discovery token ($120K MC, $2.5K 1h, $500 5m) should pass early volume gate"

    # 2. Early Discovery vs Confirmed Separation & Hard Safety Preservation at $120K MC
    cand_early = {
        "mc": 120_000.0, "liq": 20_000.0, "vol_1h": 2_400.0, "vol_5m": 550.0,
        "bundler": 7.0, "top10": 18.0, "dev_hold": 0.05, "rug_ratio": 0.0,
        "creator_created_count": 2, "holders": 420, "age_hours": 0.5,
    }
    ok_q_early, reds_qe = quick_screen_candidate(cand_early, cfg_v21)
    assert ok_q_early, f"V2.1 quick_screen dropped clean $120K early candidate: {reds_qe}"
    ok_q_base, _ = quick_screen_candidate(cand_early, dict(DEFAULT_SETTINGS))
    assert not ok_q_base, "Baseline (early_discovery_enabled=False) must still reject $120K MC"

    early_info = _sample_midcap_info(addr="EARL111111111111111111111111111111111111111", sym="EARL", price=0.00012, mc=120_000.0, liq=20_000.0, vol_1h=6_500.0, vol_5m=900.0, holders=500, buy_1h=4_500.0, sell_1h=2_000.0)
    early_info["creation_timestamp"] = int(time.time()) - 2700  # 45m old
    h_early = _sample_holders()
    aud_early = evaluate_deep_audit(early_info, _sample_sec(lp_burned=0.98), h_early, cfg_v21)
    assert aud_early["verdict"] == "EARLY_DISCOVERY", f"Expected EARLY_DISCOVERY, got {aud_early['verdict']}: {aud_early['reasons']}"
    assert aud_early["entry_stage"] == "NONE"
    assert aud_early["detail"]["discovery_tier"] == "early_discovery"
    assert aud_early["detail"]["scoring_version"] == "v2"

    # Hard Safety Filters MUST STILL REJECT dangerous $120K early tokens!
    assert evaluate_deep_audit(early_info, dict(_sample_sec(), renounced_mint=False), h_early, cfg_v21)["verdict"] == "REJECTED"
    assert evaluate_deep_audit(early_info, _sample_sec(lp_burned=0.40), h_early, cfg_v21)["verdict"] == "REJECTED"
    bad_rug = dict(early_info)
    bad_rug["stat"] = dict(early_info["stat"], creator_created_count=90)
    assert evaluate_deep_audit(bad_rug, _sample_sec(lp_burned=0.98), h_early, cfg_v21)["verdict"] == "REJECTED"
    reds_kill, _, _ = evaluate_kill_switches(
        stage="fast", mc=120_000.0, liq=20_000.0, vol_1h=6_000.0, bundler_pct=28.0, bot_pct=0.0,
        top10_pct=18.0, dev_hold_pct=0.0, rug_ratio_pct=0.0, cre_cnt=1, del_post=0, renames=0,
        holders=500, settings=cfg_v21, holders_missing=False,
    )
    assert reds_kill, "High bundler 28% at $120K must still HARD REJECT"

    # 3. DB Schema, EARLY_DISCOVERY Separation, Pre-Pump Telemetry & discovery_metrics() (Task 2 RED)
    with tempfile.TemporaryDirectory() as tmp_d2:
        t_clk = [1_760_800_000]
        db21 = RadarDB(os.path.join(tmp_d2, "v21.db"), clock_fn=lambda: float(t_clk[0]))
        s21 = db21.update_settings({
            "early_discovery_enabled": True,
            "early_mc_min": 5000,   # clamped to 20000
            "early_min_liquidity": 1000,  # clamped to 5000
            "adaptive_vol_by_phase": True,
            "scoring_v2_clean": True,
        })
        assert s21["early_discovery_enabled"] is True and s21["early_mc_min"] == 20000 and s21["early_min_liquidity"] == 5000
        s21 = db21.update_settings({"early_mc_min": 80_000, "early_min_liquidity": 15_000})

        # Insert EARLY_DISCOVERY at MC $120K (price $0.00012), then simulate rally to $300K ($0.00030 -> 2.50x pre-pump!)
        db21.upsert_audit(aud_early)
        row_e0 = db21.get_audit(aud_early["address"])
        assert row_e0 and row_e0["verdict"] == "EARLY_DISCOVERY"
        assert abs(row_e0["discovery_mc"] - 120_000.0) < 1.0 and abs(row_e0["discovery_price"] - 0.00012) < 1e-9
        assert row_e0["scoring_version"] == "v2" and row_e0["discovery_tier"] == "early_discovery"

        t_clk[0] += 900
        db21.update_peak_mult(aud_early["address"], 0.00030)  # 2.50x pre-pump!
        prom_info = _sample_midcap_info(addr=aud_early["address"], sym="EARL", price=0.00030, mc=300_000.0, liq=55_000.0, vol_1h=40_000.0, vol_5m=3_500.0, holders=1000)
        aud_prom = evaluate_deep_audit(prom_info, _sample_sec(lp_burned=0.98), _sample_holders(), s21)
        db21.upsert_audit(aud_prom)
        row_p1 = db21.get_audit(aud_early["address"])
        assert row_p1 and abs(row_p1["discovery_mc"] - 120_000.0) < 1.0, "discovery_mc overwritten on promotion!"
        assert row_p1["pre_pump_peak_mult"] >= 2.49, f"pre_pump_peak_mult lost: {row_p1['pre_pump_peak_mult']}"

        # Also insert a baseline V1 confirmed watchlist item at $600K MC (no pump)
        conf_info = _sample_midcap_info(addr="CONF111111111111111111111111111111111111111", sym="CONF", price=0.00060, mc=600_000.0, liq=50_000.0, vol_1h=10_000.0, vol_5m=500.0, holders=900)
        aud_conf_v1 = evaluate_deep_audit(conf_info, _sample_sec(), _sample_holders(), dict(DEFAULT_SETTINGS))
        assert aud_conf_v1["verdict"] == "WATCHLIST"
        db21.upsert_audit(aud_conf_v1)

        pc = db21.pipeline_counts()
        assert pc["watchlist"] == 1 and "early_discovery" in pc
        dm = db21.discovery_metrics(s21)
        assert dm["early_discovered_count"] == 1
        assert dm["pre_pump_1_5x_count"] == 1 and dm["pre_pump_2x_count"] == 1
        assert dm["by_scoring_version"]["v2"]["count"] == 1 and dm["by_scoring_version"]["v1"]["count"] == 1

    # 4. RadarEngine Discovery V2.1 Integration: DexScreener latest/profiles, 1h trending, EARLY_DISCOVERY graduation & snapshot (Task 3 RED)
    with tempfile.TemporaryDirectory() as tmp_d3:
        t_clk3 = [1_760_900_000]
        db3 = RadarDB(os.path.join(tmp_d3, "eng21.db"), clock_fn=lambda: float(t_clk3[0]))
        s3 = db3.update_settings({
            "early_discovery_enabled": True,
            "early_mc_min": 80_000,
            "early_min_liquidity": 15_000,
            "adaptive_vol_by_phase": True,
            "scoring_v2_clean": True,
            "auto_paper_trade": True,
        })
        cli3 = GmgnClient()
        cli3.market_hot_searches = lambda *a, **kw: []  # type: ignore[method-assign]
        cli3.track_kol = lambda *a, **kw: {"list": []}  # type: ignore[method-assign]
        cli3.track_smartmoney = lambda *a, **kw: {"list": []}  # type: ignore[method-assign]
        eng3 = RadarEngine(db3, cli3)
        early_ca = "ED21111111111111111111111111111111111111111"
        trend_calls: list[dict[str, Any]] = []

        def _fake_trending(interval: str, mc_min: int = 0, mc_max: int = 0, min_liq: int = 0, filters=None, limit: int = 60):
            trend_calls.append({"interval": interval, "mc_min": mc_min, "min_liq": min_liq})
            return {"data": {"rank": []}}

        cli3.market_trending = _fake_trending  # type: ignore[method-assign]
        eng3._tick()
        assert trend_calls and trend_calls[0]["interval"] == "1h", f"Expected 1h trending first under V2.1, got {trend_calls}"
        assert trend_calls[0]["mc_min"] == 80_000 and trend_calls[0]["min_liq"] == 15_000

        seen_dexs_urls: list[str] = []

        def _fake_dexs_json(url: str, timeout: int = 6):
            seen_dexs_urls.append(url)
            if "token-boosts" in url or "token-profiles" in url:
                return [{"chainId": "solana", "tokenAddress": early_ca}]
            if "tokens/v1/solana/" in url:
                return [{
                    "chainId": "solana",
                    "baseToken": {"address": early_ca, "symbol": "E21"},
                    "marketCap": 120_000.0,
                    "liquidity": {"usd": 20_000.0},
                    "volume": {"h1": 4_500.0, "m5": 700.0, "h6": 6_000.0},
                    "txns": {"m5": {"buys": 9, "sells": 3}, "h1": {"buys": 40, "sells": 15}},
                    "pairCreatedAt": int((time.time() - 1800) * 1000),
                }]
            return []

        eng3.price_feed.fetch_dexs_json = _fake_dexs_json  # type: ignore[method-assign]
        eng3._fetch_dexs_midcap_boosts(s3)
        assert any(("token-boosts/latest/v1" in u or "token-profiles/latest/v1" in u) for u in seen_dexs_urls), f"No latest/profiles fetch: {seen_dexs_urls}"
        queued_e = eng3._pop_highest_priority()
        assert queued_e and queued_e[0] == early_ca, f"Early $120K DexScreener candidate not queued: {queued_e}"

        # Run auto-audit in early band -> must produce EARLY_DISCOVERY, NEVER open Paper Trade!
        cli3.token_info = lambda ca: _sample_midcap_info(  # type: ignore[method-assign]
            addr=ca, sym="E21", price=0.00012, mc=120_000.0, liq=20_000.0, vol_1h=6_500.0, vol_5m=900.0, holders=450, buy_1h=4_500.0, sell_1h=2_000.0
        )
        cli3.token_security = lambda ca: _sample_sec(lp_burned=0.98)  # type: ignore[method-assign]
        cli3.token_holders = lambda ca, limit=15: _sample_holders()  # type: ignore[method-assign]
        eng3._run_auto_audit(early_ca, queued_e[1], s3)
        aud_db = db3.get_audit(early_ca)
        assert aud_db and aud_db["verdict"] == "EARLY_DISCOVERY", f"Expected EARLY_DISCOVERY in DB, got {aud_db}"
        assert len(db3.get_open_paper_trades()) == 0, "EARLY_DISCOVERY must NEVER auto-open a Paper Trade!"

        # Simulate climb to $270K MC ($0.00027 -> 2.25x) in live price feed -> _price_tick updates pre_pump_peak_mult, _lifecycle_tick graduates to early:wakeup
        eng3.price_feed.prices[early_ca] = {
            "price": 0.00027, "mc": 270_000.0, "liquidity": 48_000.0,
            "vol_1h": 36_000.0, "vol_5m": 3_200.0, "vol_6h": 45_000.0,
            "buys_5m": 18, "sells_5m": 6, "ts": int(time.time()), "dexs_ts": int(time.time()), "source": "DexScreener",
        }
        eng3.price_feed.fetch_batch = lambda addrs_arg: {early_ca: dict(eng3.price_feed.prices[early_ca])} if early_ca in addrs_arg else {}  # type: ignore[method-assign]
        eng3._price_tick()
        aud_climbed = db3.get_audit(early_ca)
        assert aud_climbed and aud_climbed["pre_pump_peak_mult"] >= 2.24, f"pre_pump_peak_mult not updated on price tick: {aud_climbed}"

        with eng3._queue_lock:
            eng3._audited_ts.pop(early_ca, None)
            eng3._watch_passive_until.pop(early_ca, None)
        eng3._lifecycle_tick([], [], [], {early_ca: 1_000_000_000.0}, s3)
        pop_wk = eng3._pop_highest_priority()
        assert pop_wk and pop_wk[0] == early_ca and "early:wakeup" in pop_wk[1], f"Expected early:wakeup graduation, got {pop_wk}"

        snap3 = eng3.snapshot()
        assert "early_discovery" in snap3 and len(snap3["early_discovery"]) == 1
        assert "discovery_metrics" in snap3 and snap3["discovery_metrics"]["pre_pump_2x_count"] == 1
        assert snap3["pipeline"]["early_discovery"] == 1

        # 5. Task 4 UI, Telemetry Panel & HTTP /api/state + /api/settings V2.1 Round-Trip (Task 4 RED)
        import http.client
        httpd21 = RadarHTTPServer(("127.0.0.1", 0), RadarHandler, eng3, db3, auth_user="admin", auth_pass="v21secret")
        port21 = httpd21.server_address[1]
        t21 = threading.Thread(target=httpd21.serve_forever, daemon=True)
        t21.start()
        try:
            auth21 = "Basic " + base64.b64encode(b"admin:v21secret").decode()
            hdr21 = {
                "Authorization": auth21,
                "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{port21}",
                "Host": f"127.0.0.1:{port21}",
                "X-DNSBP-Req": "1",
            }
            c21 = http.client.HTTPConnection("127.0.0.1", port21, timeout=5)
            c21.request("POST", "/api/settings", body=json.dumps({
                "early_discovery_enabled": True,
                "early_mc_min": 85_000,
                "early_min_liquidity": 18_000,
                "adaptive_vol_by_phase": True,
                "scoring_v2_clean": True,
            }).encode("utf-8"), headers=hdr21)
            r_post = c21.getresponse()
            d_post = json.loads(r_post.read().decode("utf-8") or "{}")
            assert r_post.status == 200 and d_post.get("ok") is True
            assert d_post["settings"]["early_mc_min"] == 85_000 and d_post["settings"]["early_discovery_enabled"] is True

            c21.request("GET", "/api/state", headers=hdr21)
            r_get = c21.getresponse()
            st21 = json.loads(r_get.read().decode("utf-8") or "{}")
            c21.close()
            assert r_get.status == 200
            assert "early_discovery" in st21 and "discovery_metrics" in st21
        finally:
            httpd21.shutdown()
            httpd21.server_close()

        idx_html = open(os.path.join(os.path.dirname(__file__), "static", "index.html"), encoding="utf-8").read()
        for tok in (
            'data-tab="early"',
            "cntEarly",
            "EARLY DISCOVERY",
            "discovery_metrics",
            "Pre-Pump",
            "set_early_discovery_enabled",
            "'early_mc_min'",
            "'early_min_liquidity'",
            "set_adaptive_vol_by_phase",
            "set_scoring_v2_clean",
        ):
            assert tok in idx_html, f"Missing V2.1 UI element in static/index.html: {tok}"

    print("[TEST 18] Discovery V2.1 Early MC Band, Age/Phase Adaptive Gate, Hard Safety & Scoring V2 PASSED")


if __name__ == "__main__":
    test_secret_migration_and_env_lock()
    test_circuit_breaker_and_limiter()
    test_auditor_v4_midcap_guards()
    test_anti_duplicate_lifecycle_and_legacy_purge()
    test_paper_trading_v4_economics()
    test_rebound_watcher_ssrf_and_rpc()
    test_e2e_auto_audit_and_http_auth()
    test_v41_brain_and_timing_upgrades()
    test_v42_exit_retention_and_analytics()
    test_v42_full_audit_20_regressions()
    test_v43_exit_slippage_equity_and_timeline()
    test_soak_24h_12_bug_regressions()
    test_v433_full_matt_pocock_bug_fixes()
    test_v434_superpowers_zero_bug_regressions()
    test_v434_wave_a_ssot_invariants()
    test_phase1_safety_cb_and_accounting()
    test_phase2_runtime_data_and_sqlite_resilience()
    test_phase3_strategy_ssot_and_experiments()
    test_phase4_http_security_ui_and_docs()
    test_discovery_v21_pipeline()
    print(f"\nALL 16 V{APP_VERSION} PURE MID-CAP TEST SUITES PASSED!")
