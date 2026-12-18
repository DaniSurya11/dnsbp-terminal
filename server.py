"""Zero-dependency HTTP API, SSE Delta Stream & web dashboard server for DNSBP Terminal V4.3.4 (Hardened Pure Mid-Cap)."""

import argparse
import base64
import hmac
import json
import logging
import os
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from alerts import send_alerts
from db import MASK_SENTINEL, SECRET_ENV_MAP, SECRET_KEYS, RadarDB, secret_migration_mode
from gmgn_client import GmgnClient
from net_utils import APP_NAME, APP_VERSION, is_valid_sol_address
from radar_engine import RadarEngine

logger = logging.getLogger("dnsbp.server")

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
        self._sse_active = 0
        self._sse_lock = threading.Lock()
        self._auth_lock = threading.Lock()
        self._auth_fails: dict[str, tuple[int, float, float, int]] = {}  # ip -> (count, locked_until, last_fail_m, stage)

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
        # Behind trusted local reverse proxy (Caddy on 127.0.0.1), combine ALL X-Forwarded-For headers (B-M4)
        # and take the rightmost proxy-appended IP to isolate per-client auth lockouts.
        if peer in ("127.0.0.1", "::1"):
            get_all = getattr(self.headers, "get_all", None)
            raw_hdrs = get_all("X-Forwarded-For") if callable(get_all) else None
            if raw_hdrs:
                xff_all = ",".join(str(x or "") for x in raw_hdrs)
            else:
                xff_all = str(self.headers.get("X-Forwarded-For") or "")
            parts = [p.strip() for p in xff_all.split(",") if p.strip()]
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
        wait_s = 0
        with self.server._auth_lock:
            entry = self.server._auth_fails.get(ip)
            if entry is not None:
                locked_until = entry[1]
                if locked_until > now_m:
                    is_locked = True
                    wait_s = int(max(1, round(locked_until - now_m)))
        if is_locked:
            self._send_json({"ok": False, "error": f"Terlalu banyak percobaan gagal — tunggu {wait_s} detik."}, status=429)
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
            locked_dur = 0.0
            with self.server._auth_lock:
                # B-H2: Expire 1-4 fail counters after 15m TTL & NEVER evict actively locked-out IPs!
                if len(self.server._auth_fails) > 200:
                    self.server._auth_fails = {
                        k: v for k, v in self.server._auth_fails.items()
                        if (v[1] > now_m) or (v[0] > 0 and (now_m - (v[2] if len(v) > 2 else now_m)) < 900.0)
                    }
                    if len(self.server._auth_fails) > 200:
                        unlocked = [
                            (v[2] if len(v) > 2 else 0.0, k)
                            for k, v in self.server._auth_fails.items()
                            if v[1] <= now_m
                        ]
                        unlocked.sort(key=lambda item: item[0])
                        for _, k_evict in unlocked[:100]:
                            self.server._auth_fails.pop(k_evict, None)
                prev_e = self.server._auth_fails.get(ip)
                if prev_e is not None:
                    cur_fc = prev_e[0] if (now_m - (prev_e[2] if len(prev_e) > 2 else now_m)) < 900.0 else 0
                    cur_lock = prev_e[1]
                    cur_stage = int(prev_e[3]) if (len(prev_e) > 3 and (now_m - prev_e[2]) < 900.0) else 0
                else:
                    cur_fc, cur_lock, cur_stage = 0, 0.0, 0
                if cur_lock <= now_m:
                    fc_new = cur_fc + 1
                    if fc_new >= 5:
                        dur_sec = min(300.0, 30.0 * (2 ** min(4, cur_stage)))
                        lock_t = now_m + dur_sec
                        self.server._auth_fails[ip] = (0, lock_t, now_m, min(4, cur_stage + 1))
                        locked_dur = dur_sec
                    else:
                        self.server._auth_fails[ip] = (fc_new, 0.0, now_m, cur_stage)
            if locked_dur > 0.0:
                logger.warning("Auth lockout %.0fs triggered for client IP=%s", locked_dur, ip)

        body = b'{"ok":false,"error":"Unauthorized"}'
        try:
            self.send_response(401)
            self.send_header("WWW-Authenticate", f'Basic realm="{APP_NAME}"')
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
                    if (not netloc) or (not host) or (netloc != host):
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

    def _read_json(self) -> tuple[bool, dict[str, Any], str]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or str(raw_len).strip() == "":
            return True, {}, ""
        try:
            length = int(raw_len)
        except (ValueError, TypeError):
            return False, {}, "Header Content-Length tidak valid"
        if length < 0 or length > 200_000:
            return False, {}, "Ukuran payload melebihi batas (maks 200 KB)"
        if length == 0:
            return True, {}, ""
        try:
            raw = self.rfile.read(length)
            d = json.loads(raw.decode("utf-8"))
            if not isinstance(d, dict):
                return False, {}, "Payload JSON harus berupa objek"
            return True, d, ""
        except Exception:
            return False, {}, "Payload JSON tidak valid"

    def _serve_sse_stream(self, focus_ca: str) -> None:
        if not self.server._sse_sem.acquire(blocking=False):
            self._send_json({"ok": False, "error": "Batas koneksi SSE tercapai"}, status=503)
            return
        with self.server._sse_lock:
            self.server._sse_active += 1
        try:
            valid_focus = focus_ca if (focus_ca and is_valid_sol_address(focus_ca)) else ""
            if valid_focus:
                self.server.engine.set_focus(valid_focus)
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
            last_focus_refresh = time.monotonic()
            while not self.server.engine.is_stopping():
                now_m = time.monotonic()
                if valid_focus and (now_m - last_focus_refresh) >= 120.0:
                    self.server.engine.set_focus(valid_focus)
                    last_focus_refresh = now_m
                cur_dseq = self.server.engine.price_feed.get_delta_seq()
                cur_srev = self.server.engine.get_state_rev()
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
            with self.server._sse_lock:
                self.server._sse_active = max(0, self.server._sse_active - 1)
            self.server._sse_sem.release()

    def _healthz_payload(self) -> tuple[bytes, int]:
        h = self.server.engine.health_status()
        ok = bool(h.get("ok"))
        body = json.dumps({"ok": ok, "status": "ok" if ok else "degraded"}, ensure_ascii=False).encode("utf-8")
        return body, (200 if ok else 503)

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
            h = self.server.engine.health_status()
            body = json.dumps({"ok": h["ok"], "ts": int(time.time()), "version": APP_VERSION, "mode": "midcap_swing"}).encode("utf-8")
            self.send_response(200 if h["ok"] else 503)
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
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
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
            h = self.server.engine.health_status()
            self._send_json({"ok": h["ok"], "ts": int(time.time()), "version": APP_VERSION, "mode": "midcap_swing", "health": h}, status=200 if h["ok"] else 503)
            return

        if parsed.path == "/api/diagnostics":
            diag = self.server.engine.diagnostics()
            with self.server._sse_lock:
                diag["sse_active"] = self.server._sse_active
            self._send_json(diag)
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
        ok_json, body, json_err = self._read_json()
        if not ok_json:
            self._send_json({"ok": False, "error": json_err}, status=400)
            return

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
            if not self.server.engine.archive_token(addr):
                self._send_json({"ok": False, "error": "Token tidak bisa diarsipkan (sedang aktif di Paper Trade atau tidak ditemukan)."}, status=400)
                return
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
            ok_p, payload_p = self.server.engine.open_manual_paper_trade(addr)
            self._send_json(payload_p, status=200 if ok_p else 400)
            return

        if parsed.path == "/api/paper/close":
            raw_tid = body.get("id", 0)
            if isinstance(raw_tid, (bool, float)):
                self._send_json({"ok": False, "error": "ID posisi tidak valid."}, status=400)
                return
            try:
                tid = int(raw_tid or 0)
            except (ValueError, TypeError, OverflowError):
                self._send_json({"ok": False, "error": "ID posisi tidak valid."}, status=400)
                return
            if tid <= 0 or tid > 9223372036854775807:
                self._send_json({"ok": False, "error": "ID posisi di luar rentang valid."}, status=400)
                return
            ok_c, payload_c = self.server.engine.close_manual_paper_trade(tid)
            self._send_json(payload_c, status=200 if ok_c else 400)
            return

        if parsed.path == "/api/paper/reset":
            self.server.db.reset_paper_trades()
            self.server.engine.clear_lp_drain_strike(None)
            self.server.engine.bump_state_rev()
            self.server.engine.log("warn", "Semua histori Paper Trading telah di-reset.")
            self._send_json({"ok": True})
            return

        if parsed.path == "/api/paper/circuit-breaker/resume":
            reason = str(body.get("reason") or "").strip()
            mode = str(body.get("mode") or "all").strip().lower()
            if not reason:
                self._send_json({"ok": False, "error": "Alasan manual resume wajib diisi."}, status=400)
                return
            if mode not in ("all", "dd", "drawdown", "streak"):
                self._send_json({"ok": False, "error": "Mode resume circuit breaker tidak valid."}, status=400)
                return
            cb_after = self.server.db.resume_circuit_breaker(reason=reason, mode=mode, actor="manual")
            self.server.engine.bump_state_rev()
            self.server.engine.log("warn", f"Circuit Breaker manual resume ({mode}): {reason}")
            self._send_json({"ok": True, "circuit_breaker": cb_after})
            return

        if parsed.path == "/api/settings":
            try:
                self.server.db.update_settings(body)
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
                return
            self.server.engine.bump_state_rev()
            self.server.engine.log("info", f"Pengaturan V{APP_VERSION} Mid-Cap diperbarui.")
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
                f"✅ TES ALERT BERHASIL — {APP_NAME} (Pure Mid-Cap Solana Swing) aktif dan terhubung!",
            )
            if not res:
                self._send_json({"ok": False, "error": "Isi Telegram Bot Token + Chat ID atau Discord Webhook URL dulu."}, status=400)
                return
            any_ok = any(bool(v.get("ok")) for v in res.values())
            err_msg = "" if any_ok else "Semua kanal webhook gagal terkirim — cek token/URL."
            self._send_json({"ok": any_ok, "error": err_msg, "results": res})
            return

        self._send_json({"ok": False, "error": "Unknown endpoint"}, status=404)


def verify_env_secrets(db: RadarDB, *, require_rpc_env: bool = False) -> tuple[bool, list[str]]:
    """Fail-closed validation ensuring DB holds 0 plaintext secrets and env secret formats are valid."""
    errors: list[str] = []
    if not secret_migration_mode():
        leftover = db.find_plaintext_db_secrets()
        if leftover:
            errors.append(f"SQLite masih berisi plaintext secret: {', '.join(leftover)} (wajib scrub F-22)")
    rpc_url = os.environ.get(SECRET_ENV_MAP["solana_rpc_url"], "").strip()
    if require_rpc_env and not rpc_url:
        errors.append("DNSBP_SOLANA_RPC_URL kosong saat mode fail-closed aktif")
    if rpc_url and not rpc_url.startswith("https://"):
        errors.append("DNSBP_SOLANA_RPC_URL wajib memakai skema https://")
    tg_tok = os.environ.get(SECRET_ENV_MAP["telegram_bot_token"], "").strip()
    if tg_tok and (":" not in tg_tok or len(tg_tok) < 20):
        errors.append("DNSBP_TELEGRAM_BOT_TOKEN tidak memenuhi format bot token")
    dc_url = os.environ.get(SECRET_ENV_MAP["discord_webhook_url"], "").strip()
    if dc_url and not dc_url.startswith("https://"):
        errors.append("DNSBP_DISCORD_WEBHOOK_URL wajib memakai skema https://")
    return (len(errors) == 0), errors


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
    logging.basicConfig(
        level=getattr(logging, os.environ.get("DNSBP_LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        stream=sys.stderr,
    )
    parser = argparse.ArgumentParser(description=f"{APP_NAME} — Pure Mid-Cap Solana Swing Terminal")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--db", default=DB_PATH, help="SQLite DB path")
    parser.add_argument("--auth", default="", help="Optional Basic Auth 'user:pass' (prefer DNSBP_AUTH_PASS env)")
    parser.add_argument("--require-auth", action="store_true", help="Fail closed (exit 2) if Basic Auth password is empty")
    parser.add_argument("--no-auto-scan", action="store_true", help="Do not start background radar loop")
    parser.add_argument("--verify-env-secrets", action="store_true", help="Verify env secrets & DB zero-plaintext hygiene and exit")
    args = parser.parse_args()

    try:
        auth_user, auth_pass = _resolve_auth(args.auth)
    except ValueError as exc:
        logger.error("Auth config error: %s", exc)
        sys.exit(2)

    if args.require_auth and not auth_pass:
        logger.error("--require-auth aktif tetapi DNSBP_AUTH_PASS kosong! Menolak start (fail-closed).")
        sys.exit(2)

    if args.host not in ("127.0.0.1", "localhost", "::1") and not auth_pass:
        logger.warning("Server bind non-lokal tanpa password! Set DNSBP_AUTH_PASS atau gunakan Tailscale.")

    db = RadarDB(args.db)
    require_rpc = os.environ.get("DNSBP_REQUIRE_RPC_ENV", "0").strip() == "1"
    if args.verify_env_secrets or args.require_auth:
        ok_sec, sec_errs = verify_env_secrets(db, require_rpc_env=require_rpc)
        if not ok_sec:
            for e in sec_errs:
                logger.error("[SEC-FAIL-CLOSED] %s", e)
            sys.exit(2)
        if args.verify_env_secrets:
            pub_sec = db.get_public_settings()
            logger.info(
                "[SEC-VERIFY OK] solana_rpc_url_source=%s telegram_source=%s discord_source=%s",
                pub_sec.get("solana_rpc_url_source", "unset"),
                pub_sec.get("telegram_bot_token_source", "unset"),
                pub_sec.get("discord_webhook_url_source", "unset"),
            )
            return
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
    logger.info("[%s — Pure Mid-Cap] Running at http://%s:%s%s", APP_NAME, args.host, args.port, auth_tag)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        logger.info("[%s] Shutting down...", APP_NAME)
    finally:
        engine.stop()
        httpd.server_close()


if __name__ == "__main__":
    main()
