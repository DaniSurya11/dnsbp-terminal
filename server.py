"""Zero-dependency HTTP API, SSE Delta Stream & web dashboard server for DNSBP Terminal V4.3 (Hardened Pure Mid-Cap)."""

import argparse
import base64
import hmac
import json
import os
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from alerts import send_alerts
from db import MASK_SENTINEL, SECRET_KEYS, RadarDB
from gmgn_client import GmgnClient, is_valid_sol_address
from radar_engine import RadarEngine

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_INDEX = os.path.join(BASE_DIR, "static", "index.html")
STATIC_FAVICON_SVG = os.path.join(BASE_DIR, "static", "favicon.svg")
STATIC_FAVICON_ICO = os.path.join(BASE_DIR, "static", "favicon.ico")
DB_PATH = os.path.join(BASE_DIR, "data", "radar.db")

_BENIGN_NET_ERRORS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError)


class RadarHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(
        self,
        server_address,
        RequestHandlerClass,
        engine: RadarEngine,
        db: RadarDB,
        auth_user: str = "",
        auth_pass: str = "",
    ):
        super().__init__(server_address, RequestHandlerClass)
        self.engine = engine
        self.db = db
        self.auth_user = (auth_user or "").strip() or "admin"
        self.auth_pass = (auth_pass or "").strip()
        self._sse_sem = threading.BoundedSemaphore(8)
        self._auth_lock = threading.Lock()
        self._auth_fails: dict[str, tuple[int, float]] = {}  # ip -> (count, locked_until)

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, _BENIGN_NET_ERRORS):
            return
        if isinstance(exc, OSError) and getattr(exc, "winerror", None) in (10053, 10054, 10038):
            return
        super().handle_error(request, client_address)


class RadarHandler(BaseHTTPRequestHandler):
    server: RadarHTTPServer

    def setup(self) -> None:
        super().setup()
        try:
            self.connection.settimeout(15.0)
        except Exception:
            pass

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _safe_write(self, raw: bytes) -> bool:
        try:
            self.wfile.write(raw)
            return True
        except _BENIGN_NET_ERRORS:
            return False

    def _client_ip(self) -> str:
        peer = str(self.client_address[0] if self.client_address else "unknown")
        # Behind trusted local reverse proxy (Caddy on 127.0.0.1), use rightmost X-Forwarded-For to isolate per-client auth lockouts
        if peer in ("127.0.0.1", "::1"):
            xff = str(self.headers.get("X-Forwarded-For") or "").strip()
            if xff:
                parts = [p.strip() for p in xff.split(",") if p.strip()]
                if parts:
                    return parts[-1]
        return peer

    def _check_auth(self) -> bool:
        expected_pass = self.server.auth_pass
        if not expected_pass:
            return True
        ip = RadarHandler._client_ip(self)
        now_m = time.monotonic()
        is_locked = False
        with self.server._auth_lock:
            _, locked_until = self.server._auth_fails.get(ip, (0, 0.0))
            if locked_until > now_m:
                is_locked = True
        if is_locked:
            self._send_json({"ok": False, "error": "Terlalu banyak percobaan gagal — tunggu 30 detik."}, status=429)
            return False

        hdr = str(self.headers.get("Authorization") or "")
        had_auth_hdr = bool(hdr.strip())
        if len(hdr) > 6 and hdr[:6].lower() == "basic ":
            try:
                decoded = base64.b64decode(hdr[6:].strip()).decode("utf-8", errors="strict")
                if ":" in decoded:
                    u, p = decoded.split(":", 1)
                    if hmac.compare_digest(u.encode("utf-8"), self.server.auth_user.encode("utf-8")) and hmac.compare_digest(p.encode("utf-8"), expected_pass.encode("utf-8")):
                        with self.server._auth_lock:
                            self.server._auth_fails.pop(ip, None)
                        return True
            except Exception:
                pass

        # Only count failed credential attempts (do NOT punish standard initial browser 401 challenges with no Authorization header!)
        if had_auth_hdr:
            with self.server._auth_lock:
                if len(self.server._auth_fails) > 200:
                    self.server._auth_fails = {
                        k: v for k, v in self.server._auth_fails.items() if v[1] > now_m or v[0] > 0
                    }
                    if len(self.server._auth_fails) > 200:
                        for k in list(self.server._auth_fails.keys())[:100]:
                            self.server._auth_fails.pop(k, None)
                cur_fc, cur_lock = self.server._auth_fails.get(ip, (0, 0.0))
                if cur_lock <= now_m:
                    fc_new = cur_fc + 1
                    lock_t = (now_m + 30.0) if fc_new >= 5 else 0.0
                    self.server._auth_fails[ip] = (0 if lock_t else fc_new, lock_t)

        body = b'{"ok":false,"error":"Unauthorized"}'
        try:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="DNSBP Terminal V4.2"')
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if getattr(self, "command", "GET") != "HEAD":
                self._safe_write(body)
        except _BENIGN_NET_ERRORS:
            pass
        return False

    def _check_csrf(self) -> bool:
        """Block cross-origin CSRF POSTs (form / text-plain / Origin: null / mismatched Origin or Referer)."""
        ct = str(self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        has_xhr_hdr = str(self.headers.get("X-DNSBP-Req") or "").strip() == "1"
        if ct != "application/json" and not has_xhr_hdr:
            self._send_json({"ok": False, "error": "Forbidden: Content-Type application/json wajib"}, status=403)
            return False

        host = str(self.headers.get("Host") or "").strip().lower()
        for hdr_name in ("Origin", "Referer"):
            val = str(self.headers.get(hdr_name) or "").strip()
            if val:
                if val.lower() == "null":
                    self._send_json({"ok": False, "error": "Forbidden: Origin null ditolak"}, status=403)
                    return False
                try:
                    p = urlparse(val)
                    netloc = (p.netloc or "").lower()
                    if (not netloc) or (host and netloc != host):
                        self._send_json({"ok": False, "error": "Forbidden: Cross-origin request ditolak"}, status=403)
                        return False
                except Exception:
                    self._send_json({"ok": False, "error": "Forbidden: Origin tidak valid"}, status=403)
                    return False
        return True

    def _send_json(self, data: Any, status: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if getattr(self, "command", "GET") != "HEAD":
                self._safe_write(raw)
        except _BENIGN_NET_ERRORS:
            pass

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except (ValueError, TypeError):
            return {}
        if length <= 0 or length > 200_000:
            return {}
        try:
            raw = self.rfile.read(length)
            d = json.loads(raw.decode("utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _serve_sse_stream(self, focus_ca: str) -> None:
        if not self.server._sse_sem.acquire(blocking=False):
            self._send_json({"ok": False, "error": "Batas koneksi SSE tercapai"}, status=503)
            return
        try:
            if focus_ca and is_valid_sol_address(focus_ca):
                self.server.engine.set_focus(focus_ca)
            try:
                self.connection.settimeout(10.0)
            except Exception:
                pass
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            last_dseq = -1
            last_srev = -1
            last_sent = 0.0
            while not self.server.engine._stop_evt.is_set():
                now_m = time.monotonic()
                cur_dseq = self.server.engine.price_feed.delta_seq
                cur_srev = self.server.engine.state_rev
                if cur_dseq != last_dseq or cur_srev != last_srev or (now_m - last_sent) >= 2.0:
                    pkt = self.server.engine.delta_snapshot(focus_ca="")
                    last_dseq = pkt["delta_seq"]
                    last_srev = pkt["state_rev"]
                    last_sent = now_m
                    msg = f"event: delta\ndata: {json.dumps(pkt, ensure_ascii=False)}\n\n".encode("utf-8")
                    self.wfile.write(msg)
                    self.wfile.flush()
                time.sleep(0.75)
        except _BENIGN_NET_ERRORS:
            pass
        finally:
            self.server._sse_sem.release()

    def _healthz_payload(self) -> tuple[bytes, int]:
        eng = self.server.engine
        dead = bool(
            eng.running
            and (
                eng._stop_evt.is_set()
                or (eng._thread is not None and not eng._thread.is_alive())
                or (eng._price_thread is not None and not eng._price_thread.is_alive())
            )
        )
        body = json.dumps({"ok": not dead, "status": "degraded" if dead else "ok"}, ensure_ascii=False).encode("utf-8")
        return body, (503 if dead else 200)

    def do_HEAD(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/healthz":
            body, status = self._healthz_payload()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        if not self._check_auth():
            return
        if parsed.path == "/api/health":
            body = json.dumps({"ok": True, "ts": int(time.time()), "version": "4.3", "mode": "midcap_swing"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        if parsed.path in ("/", "/index.html"):
            try:
                sz = os.path.getsize(STATIC_INDEX)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(sz))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
            except OSError:
                self.send_response(404)
                self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/healthz":
            body, status = self._healthz_payload()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self._safe_write(body)
            return
        if not self._check_auth():
            return
        qs = parse_qs(parsed.query)

        if parsed.path in ("/", "/index.html"):
            try:
                with open(STATIC_INDEX, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self._safe_write(body)
            except FileNotFoundError:
                self.send_error(404, "index.html not found")
            except _BENIGN_NET_ERRORS:
                pass
            return

        if parsed.path in ("/favicon.svg", "/favicon.ico"):
            fpath = STATIC_FAVICON_SVG if parsed.path == "/favicon.svg" else STATIC_FAVICON_ICO
            ctype = "image/svg+xml" if parsed.path == "/favicon.svg" else "image/x-icon"
            try:
                with open(fpath, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self._safe_write(body)
            except FileNotFoundError:
                self.send_error(404, "favicon not found")
            except _BENIGN_NET_ERRORS:
                pass
            return

        if parsed.path == "/api/state":
            focus = (qs.get("focus") or [""])[0]
            if focus and not is_valid_sol_address(focus):
                focus = ""
            self._send_json(self.server.engine.snapshot(focus_ca=focus))
            return

        if parsed.path == "/api/stream":
            focus = (qs.get("focus") or [""])[0]
            if focus and not is_valid_sol_address(focus):
                focus = ""
            self._serve_sse_stream(focus)
            return

        if parsed.path == "/api/kline":
            addr = (qs.get("address") or [""])[0].strip()
            if not is_valid_sol_address(addr):
                self._send_json({"ok": False, "error": "CA Solana tidak valid"}, status=400)
                return
            tf = (qs.get("tf") or ["15m"])[0]
            res = self.server.engine.get_kline_chart(addr, tf=tf)
            self._send_json(res, status=200 if res.get("ok") else 400)
            return

        if parsed.path == "/api/health":
            self._send_json({"ok": True, "ts": int(time.time()), "version": "4.3", "mode": "midcap_swing"})
            return

        self._send_json({"ok": False, "error": "Not found"}, status=404)

    def _drain_small_body(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if 0 < length <= 4096:
                self.rfile.read(length)
        except Exception:
            pass

    def do_POST(self) -> None:
        if not self._check_auth():
            self._drain_small_body()
            return
        if not self._check_csrf():
            self._drain_small_body()
            return
        parsed = urlparse(self.path)
        body = self._read_json()

        if parsed.path == "/api/focus":
            addr = str(body.get("address", "")).strip()
            if addr and not is_valid_sol_address(addr):
                self._send_json({"ok": False, "error": "CA tidak valid"}, status=400)
                return
            self.server.engine.set_focus(addr)
            self._send_json({"ok": True})
            return

        if parsed.path == "/api/sniper/force-trigger":
            addr = str(body.get("address", "")).strip()
            if not is_valid_sol_address(addr):
                self._send_json({"ok": False, "error": "CA tidak valid"}, status=400)
                return
            open_paper = bool(body.get("open_paper", True))
            res = self.server.engine.force_trigger_sniper(addr, open_paper=open_paper)
            self._send_json(res, status=200 if res.get("ok") else 400)
            return

        if parsed.path == "/api/audit":
            addr = str(body.get("address", "")).strip()
            if not is_valid_sol_address(addr):
                self._send_json({"ok": False, "error": "Format CA Solana tidak valid (harus Base58 32-44 karakter)."}, status=400)
                return
            res = self.server.engine.manual_audit(addr, source_tag="manual_audit")
            self._send_json(res, status=200 if res.get("ok") else 400)
            return

        if parsed.path == "/api/re-audit":
            addr = str(body.get("address", "")).strip()
            if not is_valid_sol_address(addr):
                self._send_json({"ok": False, "error": "Format CA Solana tidak valid."}, status=400)
                return
            res = self.server.engine.manual_audit(addr, source_tag="re_audit")
            self._send_json(res, status=200 if res.get("ok") else 400)
            return

        if parsed.path == "/api/archive":
            addr = str(body.get("address", "")).strip()
            if not is_valid_sol_address(addr):
                self._send_json({"ok": False, "error": "CA tidak valid"}, status=400)
                return
            self.server.engine.archive_token(addr)
            self._send_json({"ok": True})
            return

        if parsed.path == "/api/restore":
            addr = str(body.get("address", "")).strip()
            if not is_valid_sol_address(addr):
                self._send_json({"ok": False, "error": "CA tidak valid"}, status=400)
                return
            res = self.server.engine.restore_token(addr)
            self._send_json(res, status=200 if res.get("ok") else 400)
            return

        if parsed.path == "/api/scan-now":
            ok = self.server.engine.trigger_scan_now()
            self._send_json({"ok": True, "triggered": ok})
            return

        if parsed.path == "/api/pause":
            paused = self.server.engine.toggle_pause()
            self._send_json({"ok": True, "paused": paused})
            return

        if parsed.path == "/api/paper/open":
            addr = str(body.get("address", "")).strip()
            if not is_valid_sol_address(addr):
                self._send_json({"ok": False, "error": "CA Solana tidak valid."}, status=400)
                return
            audit = self.server.engine.get_any_audit(addr)
            if not audit:
                self._send_json({"ok": False, "error": "Audit token belum tersedia. Bedah CA dulu."}, status=400)
                return
            det_p = audit.get("detail") or {}
            if (
                audit.get("verdict") == "REJECTED"
                or audit.get("source_tag") == "free_fallback"
                or bool(det_p.get("deferred_security"))
                or bool(det_p.get("fail_closed"))
                or str(audit.get("hold_tag") or det_p.get("hold_tag") or "").upper() == "DATA KURANG"
            ):
                self._send_json(
                    {"ok": False, "error": "Tidak bisa buka Paper Trade pada token Dicoret, Audit Lite, Data Kurang, atau Preview Gratis (klik Re-Audit dulu)."},
                    status=400,
                )
                return

            settings = self.server.db.get_settings()
            live = self.server.engine.price_feed.get(addr) or {}
            live_p = float(live.get("price") or 0)
            sup = float(audit.get("supply") or 0) or (
                float(audit["mc"]) / float(audit["price"]) if float(audit.get("price") or 0) > 0 else 0.0
            )
            live_mc = (live_p * sup) if (live_p > 0 and sup > 0) else float(live.get("mc") or audit.get("mc") or 0)
            live_liq = float(live["liquidity"]) if ("liquidity" in live) else None
            if live_liq is None:
                ds_q = self.server.engine.price_feed.fetch_dexs_quick(addr)
                if ds_q and ("liquidity" in ds_q):
                    live_liq = float(ds_q["liquidity"])
            pt = self.server.db.open_paper_trade(
                audit, settings, live_price=live_p, live_mc=live_mc, live_liq=live_liq, is_auto=False
            )
            if not pt:
                self._send_json(
                    {"ok": False, "error": self.server.db.last_paper_error or "Gagal membuka Paper Trade."},
                    status=400,
                )
                return
            # Persist manual-cache audit ONLY after Paper Trade succeeds (never leaves orphaned Watchlist rows on failure!)
            if self.server.db.get_audit(addr) is None:
                self.server.db.upsert_audit(audit, preserve_signal_on_reaudit=False)
                with self.server.engine._state_lock:
                    self.server.engine._manual_cache.pop(addr, None)
            self.server.engine.clear_peak_cache(addr)
            self.server.engine._bump_state_rev()
            self.server.engine.log("ok", f"Paper Trade Mid-Cap dibuka: {pt['symbol']} ${pt['initial_usd']:.0f} @ MC ${pt['entry_mc']:,.0f}")
            self._send_json({"ok": True, "trade": pt})
            return

        if parsed.path == "/api/paper/close":
            try:
                tid = int(body.get("id", 0) or 0)
            except (ValueError, TypeError):
                self._send_json({"ok": False, "error": "ID posisi tidak valid."}, status=400)
                return
            settings = self.server.db.get_settings()
            open_pts = self.server.db.get_open_paper_trades()
            target_pt = next((x for x in open_pts if int(x.get("id") or 0) == tid), None)
            live_liq_cl = None
            if target_pt:
                live_cl = self.server.engine.price_feed.get(target_pt["address"]) or {}
                dexs_ts_cl = int(live_cl.get("dexs_ts") or live_cl.get("ts") or 0)
                if "liquidity" in live_cl and dexs_ts_cl > 0 and (int(time.time()) - dexs_ts_cl) <= 300:
                    live_liq_cl = float(live_cl["liquidity"])
            res = self.server.db.close_paper_trade_manual(tid, settings=settings, live_liq=live_liq_cl)
            if not res:
                self._send_json({"ok": False, "error": "Posisi tidak ditemukan atau sudah tutup."}, status=400)
                return
            self.server.engine.clear_lp_drain_strike(tid)
            self.server.engine._bump_state_rev()
            self.server.engine.log("info", f"Paper Trade {res['symbol']} ditutup manual -> pindah ke Riwayat.")
            self._send_json({"ok": True, "trade": res})
            return

        if parsed.path == "/api/paper/reset":
            self.server.db.reset_paper_trades()
            self.server.engine.clear_lp_drain_strike(None)
            self.server.engine._bump_state_rev()
            self.server.engine.log("warn", "Semua histori Paper Trading telah di-reset.")
            self._send_json({"ok": True})
            return

        if parsed.path == "/api/settings":
            self.server.db.update_settings(body)
            self.server.engine._bump_state_rev()
            self.server.engine.log("info", "Pengaturan V4.3 Mid-Cap diperbarui.")
            self._send_json({"ok": True, "settings": self.server.db.get_public_settings()})
            return

        if parsed.path == "/api/test-webhook":
            settings = self.server.db.get_settings()
            merged = dict(settings)
            for k in ("telegram_bot_token", "telegram_chat_id", "discord_webhook_url"):
                if k in body:
                    val = str(body.get(k) or "").strip()
                    if k in SECRET_KEYS and (val == MASK_SENTINEL or val.startswith("••••••••")):
                        continue
                    merged[k] = val
            res = send_alerts(
                merged,
                "✅ TES ALERT BERHASIL — DNSBP Terminal V4.3 (Pure Mid-Cap Solana Swing) aktif dan terhubung!",
            )
            if not res:
                self._send_json({"ok": False, "error": "Isi Telegram Bot Token + Chat ID atau Discord Webhook URL dulu."}, status=400)
                return
            self._send_json({"ok": True, "results": res})
            return

        self._send_json({"ok": False, "error": "Unknown endpoint"}, status=404)


def _resolve_auth(auth_arg: str) -> tuple[str, str]:
    if auth_arg is not None and auth_arg != "":
        raw = auth_arg.strip()
        if ":" in raw:
            u, p = raw.split(":", 1)
            u, p = (u.strip() or "admin"), p.strip()
        else:
            u, p = "admin", raw
        if not p:
            raise ValueError("--auth diberikan dengan password kosong!")
        return u, p
    env_pass = os.environ.get("DNSBP_AUTH_PASS", "").strip()
    env_user = os.environ.get("DNSBP_AUTH_USER", "admin").strip() or "admin"
    return env_user, env_pass


def main() -> None:
    parser = argparse.ArgumentParser(description="DNSBP Terminal V4.3 — Pure Mid-Cap Solana Swing Terminal")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--db", default=DB_PATH, help="SQLite DB path")
    parser.add_argument("--auth", default="", help="Optional Basic Auth 'user:pass' (prefer DNSBP_AUTH_PASS env)")
    parser.add_argument("--no-auto-scan", action="store_true", help="Do not start background radar loop")
    args = parser.parse_args()

    try:
        auth_user, auth_pass = _resolve_auth(args.auth)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr, flush=True)
        sys.exit(2)

    if args.host not in ("127.0.0.1", "localhost", "::1") and not auth_pass:
        print("[PERINGATAN KEAMANAN] Server bind non-lokal tanpa password! Set DNSBP_AUTH_PASS atau gunakan Tailscale.", flush=True)

    db = RadarDB(args.db)
    client = GmgnClient(max_calls_per_min=10, priority_extra=4)
    engine = RadarEngine(db=db, client=client)
    if not args.no_auto_scan:
        engine.start()

    httpd = RadarHTTPServer(
        (args.host, args.port),
        RadarHandler,
        engine=engine,
        db=db,
        auth_user=auth_user,
        auth_pass=auth_pass,
    )

    def _on_sigterm(_signum, _frame):
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGTERM, _on_sigterm)
    except Exception:
        pass

    auth_tag = " [Basic Auth AKTIF]" if auth_pass else ""
    print(f"[DNSBP Terminal V4.3 — Pure Mid-Cap] Running at http://{args.host}:{args.port}{auth_tag}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[DNSBP Terminal V4.3] Shutting down...", flush=True)
    finally:
        engine.stop()
        httpd.server_close()


if __name__ == "__main__":
    main()
