"""Optional Telegram Bot (HTML-safe) and Discord Webhook alert dispatcher for DNSBP Terminal V4.0 (SSRF-safe)."""

import html
import json
import re
import urllib.error
import urllib.request
from typing import Any

_TG_TOKEN_RE = re.compile(r"^\d{5,15}:[A-Za-z0-9_-]{20,80}$")
_TG_CHAT_RE = re.compile(r"^(?:-?\d{3,20}|@[A-Za-z0-9_]{3,64})$")
_DISCORD_WEBHOOK_RE = re.compile(
    r"^https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/api/webhooks/\d{10,25}/[A-Za-z0-9._-]{20,120}$"
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.URLError("Redirects disabled for webhook")


_ALERT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _post_json(url: str, payload: dict[str, Any], timeout: int = 10) -> tuple[bool, str]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "DNSBP-Terminal/4.0",
        },
        method="POST",
    )
    try:
        with _ALERT_OPENER.open(req, timeout=timeout) as resp:
            return True, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except Exception:
        return False, "Gagal terhubung ke endpoint alert"


def format_scout_message(audit: dict[str, Any], stage_label: str = "ENTRY MID-CAP TERKONFIRMASI") -> str:
    d = audit.get("detail") or {}
    plan = d.get("plan") or {}
    narr = d.get("narrative") or {}
    k15 = d.get("kline_15m") or {}
    sym = str(audit.get("symbol", "?"))
    addr = str(audit.get("address", ""))
    positives = d.get("positives") or []
    pos_text = "\n".join(f"• {p}" for p in positives[:5])
    narr_txt = f" | Narasi: {narr.get('category', '-')} ({narr.get('web_status', 'NONE')})" if narr else ""
    cex_names = d.get("cex_names") or []
    cex_txt = f" | CEX: {', '.join(cex_names[:3])}" if cex_names else ""
    trend_txt = ""
    if k15 and k15.get("support_12h"):
        trend_txt = (
            f"📐 Chart 15m (12j): {k15.get('trend_12h', '-')} ({k15.get('change_12h_pct', 0):+.1f}%) | "
            f"Support ${k15.get('support_12h', 0):.7f} | Resistance ${k15.get('resistance_12h', 0):.7f}\n"
        )
    tp1m = plan.get("tp1_mult", 1.4)
    tp2m = plan.get("tp2_mult", 2.0)
    tp3m = plan.get("tp3_mult", 3.0)
    return (
        f"🎯 DNSBP V4.0 [MID-CAP SWING] — {stage_label}: {sym} (Skor {audit.get('score', 0)}/100 | Aman {audit.get('safety_score', 0)} / Bensin {audit.get('fuel_score', 0)})\n"
        f"CA: {addr}\n"
        f"GMGN: https://gmgn.ai/sol/token/{addr}\n"
        f"DexScreener: https://dexscreener.com/solana/{addr}\n\n"
        f"📊 MC: ${audit.get('mc', 0):,.0f} | LP: ${audit.get('liquidity', 0):,.0f} "
        f"({audit.get('mc_lp_ratio', 0):.1f}x {d.get('quote_symbol', 'SOL')}){narr_txt}{cex_txt}\n"
        f"{trend_txt}"
        f"🛡 Bundler: {audit.get('bundler_pct', 0):.1f}% | Top10: {audit.get('top10_pct', 0):.1f}% | "
        f"TransferIn: {audit.get('transfer_in_cnt', 0)} ({audit.get('transfer_in_pct', 0):.1f}%)\n"
        f"🔥 Vol 1h: ${audit.get('vol_1h', 0):,.0f} | Vol 5m: ${audit.get('vol_5m', 0):,.0f} | "
        f"Visiting: {audit.get('visiting_count', 0)}\n"
        f"🧠 SM: {audit.get('smart_wallets', 0)} | KOL Hold Top15: {d.get('kol_holding_cnt', 0)}/{audit.get('kol_wallets', 0)}\n\n"
        f"🎯 Rencana Swing (${plan.get('scout_usd', 35):.0f}):\n"
        f"• Entry Zone: ${plan.get('entry_low', 0):.7f} - ${plan.get('entry_high', 0):.7f}\n"
        f"• Cut Loss (-{plan.get('sl_pct', 20)}%): < ${plan.get('sl_price', 0):.7f} (MC ${plan.get('sl_mc', 0):,.0f})\n"
        f"• TP1 ({float(tp1m):.2f}x Jual 50% + BEP): ${plan.get('tp1_price', 0):.7f} (MC ${plan.get('tp1_mc', 0):,.0f})\n"
        f"• TP2 ({float(tp2m):.2f}x Jual 25% + Trailing): ${plan.get('tp2_price', 0):.7f} (MC ${plan.get('tp2_mc', 0):,.0f})\n"
        f"• TP3 ({float(tp3m):.2f}x Moonbag): ${plan.get('tp3_price', 0):.7f} (MC ${plan.get('tp3_mc', 0):,.0f})\n\n"
        f"✅ Poin Kuat:\n{pos_text}"
    )


def send_alerts(settings: dict[str, Any], message: str) -> dict[str, Any]:
    results: dict[str, Any] = {}
    tg_token = (settings.get("telegram_bot_token") or "").strip()
    tg_chat = (settings.get("telegram_chat_id") or "").strip()
    discord_url = (settings.get("discord_webhook_url") or "").strip()

    if tg_token and tg_chat:
        if not _TG_TOKEN_RE.match(tg_token) or not _TG_CHAT_RE.match(tg_chat):
            results["telegram"] = {"ok": False, "info": "Format Telegram Bot Token / Chat ID tidak valid"}
        else:
            url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
            esc_msg = html.escape(message[:4000], quote=False)
            safe_msg = re.sub(r"&[a-zA-Z#0-9]{0,8}$", "", esc_msg[:4090]) if len(esc_msg) > 4090 else esc_msg
            ok, info = _post_json(
                url,
                {
                    "chat_id": tg_chat,
                    "text": safe_msg,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            results["telegram"] = {"ok": ok, "info": info}

    if discord_url:
        if not _DISCORD_WEBHOOK_RE.match(discord_url):
            results["discord"] = {"ok": False, "info": "URL Discord Webhook harus https://discord.com/api/webhooks/..."}
        else:
            ok, info = _post_json(discord_url, {"content": message[:1980]})
            results["discord"] = {"ok": ok, "info": info}

    return results
