"""Shared zero-dependency primitives, version source of truth & DNS-pinned SSRF-safe HTTP transport."""

import http.client
import ipaddress
import math
import re
import socket
import ssl
import time
import urllib.parse
from typing import Any, Callable, Optional

APP_VERSION = "4.3.4"
APP_NAME = f"DNSBP Terminal V{APP_VERSION}"
APP_USER_AGENT = f"DNSBP-Terminal/{APP_VERSION}"

SOL_ADDR_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
HELIUS_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def is_valid_sol_address(addr: str) -> bool:
    return bool(SOL_ADDR_RE.match((addr or "").strip()))


def normalize_helius_url(raw: str) -> str:
    u = (raw or "").strip()
    if u and HELIUS_UUID_RE.match(u):
        return f"https://mainnet.helius-rpc.com/?api-key={u}"
    return u


_REDACT_QS_RE = re.compile(r"([?&](?:api[-_]?key|key|token|secret)=)([^&\s]+)", re.I)
_REDACT_BOT_RE = re.compile(r"(/bot)(\d+:[A-Za-z0-9_-]+)(/)", re.I)


def redact_url(url: str) -> str:
    """Redact API keys, query secrets, and bot tokens before logging any URL."""
    s = (url or "").strip()
    if not s:
        return ""
    s = _REDACT_QS_RE.sub(r"\1***REDACTED***", s)
    s = _REDACT_BOT_RE.sub(r"\1***REDACTED***\3", s)
    return s


def ffloat(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        out = float(val)
        return out if math.isfinite(out) else default
    except (ValueError, TypeError):
        return default


def fint(val: Any, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        f = float(val)
        return int(f) if math.isfinite(f) else default
    except (ValueError, TypeError):
        return default


_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")


def is_strict_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True only for globally routable unicast public IPs (rejecting multicast, reserved, NAT64, site-local, private, loopback, link-local)."""
    if (
        not ip_obj.is_global
        or ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return False
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.is_site_local:
            return False
        if ip_obj in _NAT64_WELL_KNOWN or ip_obj in _NAT64_LOCAL:
            return False
        if ip_obj.ipv4_mapped is not None and not is_strict_public_ip(ip_obj.ipv4_mapped):
            return False
        if ip_obj.sixtofour is not None and not is_strict_public_ip(ip_obj.sixtofour):
            return False
        if ip_obj.teredo is not None:
            t_srv, t_cli = ip_obj.teredo
            if not is_strict_public_ip(t_srv) or not is_strict_public_ip(t_cli):
                return False
    return True


def resolve_public_ips(hostname: str) -> list[str]:
    """Resolve hostname ONCE, require ALL returned IPs to be strictly public unicast, and return IPv4-first list."""
    h = (hostname or "").strip().lower().rstrip(".")
    if not h or h == "localhost" or h.endswith(".local") or h.endswith(".internal"):
        return []
    try:
        ip_obj = ipaddress.ip_address(h)
        return [str(ip_obj)] if is_strict_public_ip(ip_obj) else []
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(h, None, proto=socket.IPPROTO_TCP)
    except Exception:
        return []
    if not infos:
        return []

    v4_ips: list[str] = []
    v6_ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        ip_str = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
            if not is_strict_public_ip(ip_obj):
                return []
            norm_ip = str(ip_obj)
            if norm_ip not in seen:
                seen.add(norm_ip)
                if ip_obj.version == 4:
                    v4_ips.append(norm_ip)
                else:
                    v6_ips.append(norm_ip)
        except ValueError:
            return []
    return v4_ips + v6_ips


def resolve_public_ip(hostname: str) -> Optional[str]:
    ips = resolve_public_ips(hostname)
    return ips[0] if ips else None


def is_public_host(hostname: str) -> bool:
    """Resolve hostname and reject loopback, private, link-local, multicast, or reserved IPs (SSRF guard)."""
    return bool(resolve_public_ips(hostname))


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connects directly to a pre-validated public IP while preserving original Host TLS SNI & cert verification."""

    def __init__(self, pinned_ip: str, sni_host: str, port: int = 443, timeout: float = 3.5):
        ctx = ssl.create_default_context()
        super().__init__(sni_host, port=port, timeout=timeout, context=ctx)
        self._ssl_ctx = ctx
        self._pinned_ip = pinned_ip
        self._sni_host = sni_host

    def connect(self) -> None:
        sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        try:
            self.sock = self._ssl_ctx.wrap_socket(sock, server_hostname=self._sni_host)
        except Exception:
            try:
                sock.close()
            except Exception:
                pass
            raise


def pinned_http_request(
    url: str,
    method: str = "GET",
    body: Optional[bytes] = None,
    headers: Optional[dict[str, str]] = None,
    max_bytes: int = 28000,
    max_redirects: int = 3,
    wall_timeout: float = 5.0,
    resolve_ips_fn: Optional[Callable[[str], list[str]]] = None,
) -> tuple[int, bytes]:
    """DNS-rebinding-safe, IPv4-first multi-IP fallback & tarpit-bounded HTTP(S) client."""
    cur_url = url
    deadline = time.monotonic() + max(1.0, float(wall_timeout))
    resolver = resolve_ips_fn or resolve_public_ips

    for _ in range(max_redirects + 1):
        rem = deadline - time.monotonic()
        if rem <= 0.15:
            raise TimeoutError("Wall-clock deadline reached")
        parsed = urllib.parse.urlparse(cur_url)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            raise ValueError("Unsupported scheme")
        host = (parsed.hostname or "").strip().rstrip(".")
        raw_port = parsed.port
        if raw_port is not None and raw_port == 0:
            raise ValueError("Non-standard port blocked")
        port = raw_port if raw_port is not None else (443 if scheme == "https" else 80)
        if port not in (80, 443):
            raise ValueError("Non-standard port blocked")
        pinned_ips = resolver(host)
        if not pinned_ips:
            raise ValueError("Non-public host blocked")

        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        req_hdrs = dict(headers or {})
        host_hdr = f"[{host}]" if ":" in host else host
        req_hdrs.setdefault("Host", host_hdr if port in (80, 443) else f"{host_hdr}:{port}")
        req_hdrs.setdefault("Connection", "close")

        last_err: Optional[Exception] = None
        redirect_url: Optional[str] = None
        for idx, pinned_ip in enumerate(pinned_ips):
            rem_try = deadline - time.monotonic()
            if rem_try <= 0.15:
                raise TimeoutError("Wall-clock deadline reached")
            # Split remaining budget across candidate IPs so unreachable IPv6/secondary IPs never eat entire wall_timeout
            left_ips = max(1, len(pinned_ips) - idx)
            per_ip_cap = rem_try if left_ips == 1 else max(0.8, min(2.5, rem_try * 0.65))
            sock_to = max(0.4, min(3.2, per_ip_cap, rem_try))
            conn: http.client.HTTPConnection = (
                PinnedHTTPSConnection(pinned_ip, host, port=port, timeout=sock_to)
                if scheme == "https"
                else http.client.HTTPConnection(pinned_ip, port=port, timeout=sock_to)
            )
            try:
                conn.request(method, path, body=body, headers=req_hdrs)
                resp = conn.getresponse()
                code = int(resp.status)
                if code in (301, 302, 303, 307, 308) and max_redirects > 0:
                    loc = resp.getheader("Location")
                    if not loc:
                        return code, b""
                    redirect_url = urllib.parse.urljoin(cur_url, loc)
                    break
                chunks: list[bytes] = []
                total = 0
                while total < max_bytes:
                    rem_read = deadline - time.monotonic()
                    if rem_read <= 0.05:
                        break
                    if conn.sock is not None:
                        try:
                            conn.sock.settimeout(max(0.2, min(2.0, rem_read)))
                        except Exception:
                            pass
                    chunk = resp.read(min(4096, max_bytes - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                return code, b"".join(chunks)
            except (OSError, TimeoutError, http.client.HTTPException) as exc:
                last_err = exc
                continue
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
        if redirect_url is not None:
            cur_url = redirect_url
            continue
        if last_err is not None:
            raise last_err
        raise OSError("Failed to connect to resolved public IPs")
    raise ValueError("Too many redirects")
