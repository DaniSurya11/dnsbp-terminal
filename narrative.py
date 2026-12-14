"""Layer 5 — Off-Chain Narrative, DNS-Pinned SSRF-Safe Website Liveness & CT Alpha Confluence Verifier (V4.2, 0 GMGN quota)."""

import html
from html.parser import HTMLParser
import http.client
import ipaddress
import re
import socket
import ssl
import threading
import time
import urllib.parse
from typing import Any, Optional

_WEB_CACHE_LOCK = threading.Lock()
_WEB_CACHE: dict[str, tuple[float, float, dict[str, Any]]] = {}  # url -> (ts, ttl, res)
_WEB_CACHE_TTL_OK = 1800.0     # 30 minutes
_WEB_CACHE_TTL_SHORT = 300.0   # 5 minutes for WAF/Cloudflare 403/429

_SOCIAL_DOMAINS = (
    "x.com",
    "twitter.com",
    "t.me",
    "telegram.me",
    "pump.fun",
    "dexscreener.com",
    "gmgn.ai",
)

_PARKED_SIGNATURES = (
    "domain is for sale",
    "buy this domain",
    "sedoparking",
    "godaddy",
    "dan.com",
    "hugedomains",
    "afternic",
    "parked free",
    "this domain is parked",
    "account suspended",
    "site not found",
    "deployment_not_found",
)

_PRODUCT_URL_SIGS = (
    "github.com/",
    "docs.",
)

_PRODUCT_TEXT_PATTERNS = tuple(
    re.compile(rf"(?<![a-z0-9]){re.escape(sig)}(?![a-z0-9])")
    for sig in (
        "documentation",
        "whitepaper",
        "dashboard",
        "terminal",
        "protocol",
        "launch app",
        "open app",
        "api",
        "sdk",
        "agent",
        "marketplace",
        "explorer",
    )
)


class _SafeTextExtractor(HTMLParser):
    """Strictly O(N) HTML visible-text, <title>, & <a href> extractor immune to ReDoS, entity case, and truncated <script>/<style>."""

    _SKIP_TAGS = frozenset(("script", "style", "noscript", "template"))

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self._title_done = False
        self._title_parts: list[str] = []
        self.title: str = ""
        self.text_parts: list[str] = []
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = (tag or "").lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth == 0:
            if t == "title" and not self._title_done and not self._in_title:
                self._in_title = True
                self._title_parts = []
            elif t == "a":
                for k, v in attrs:
                    if (k or "").lower() == "href" and v:
                        self.hrefs.append(v.strip().lower())

    def handle_endtag(self, tag: str) -> None:
        t = (tag or "").lower()
        if t in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if t == "title" and self._in_title:
            self._in_title = False
            self._title_done = True
            self.title = re.sub(r"\s+", " ", "".join(self._title_parts)).strip()

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            if self._in_title:
                self._title_parts.append(data)
            self.text_parts.append(data)


def _extract_visible_and_links(raw_html: str) -> tuple[str, str, str]:
    p = _SafeTextExtractor()
    try:
        p.feed(raw_html)
        p.close()
    except Exception:
        pass
    return " ".join(p.text_parts).lower(), " ".join(p.hrefs), p.title

_NARRATIVE_KEYWORDS = {
    "AI / Agent": ("ai", "agent", "llm", "gpt", "claude", "neural", "autonomous", "bot", "copilot", "model"),
    "Utility / App": ("app", "terminal", "protocol", "swap", "dex", "bridge", "wallet", "tool", "launchpad", "sdk", "analytics"),
    "GameFi / Culture": ("game", "play", "quest", "arcade", "nft", "art", "music", "gallery", "anime", "popstar"),
    "Political / Macro": ("trump", "usa", "america", "fed", "bank", "dollar", "gold", "oil", "election", "stock", "stonk"),
    "Meme / Viral": ("dog", "cat", "pepe", "frog", "doge", "shib", "wif", "bonk", "meme", "wojak", "chad"),
}


def _resolve_public_ip(hostname: str) -> Optional[str]:
    """Resolve hostname ONCE, verify ALL returned IPs are globally routable, and return pinned IP (eliminates DNS rebinding TOCTOU)."""
    h = (hostname or "").strip().lower().rstrip(".")
    if not h or h == "localhost" or h.endswith(".local") or h.endswith(".internal"):
        return None
    try:
        ip_obj = ipaddress.ip_address(h)
        return str(ip_obj) if ip_obj.is_global else None
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(h, None, proto=socket.IPPROTO_TCP)
    except Exception:
        return None
    if not infos:
        return None
    pinned: Optional[str] = None
    for info in infos:
        ip_str = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
            if not ip_obj.is_global:
                return None
            if pinned is None:
                pinned = ip_str
        except ValueError:
            return None
    return pinned


def _is_public_host(hostname: str) -> bool:
    """Resolve hostname and reject loopback, private, link-local, multicast, or reserved IPs (SSRF guard)."""
    return _resolve_public_ip(hostname) is not None


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connects directly to a pre-validated public IP while preserving original Host TLS SNI & cert verification."""

    def __init__(self, pinned_ip: str, sni_host: str, port: int = 443, timeout: float = 3.5):
        ctx = ssl.create_default_context()
        super().__init__(sni_host, port=port, timeout=timeout, context=ctx)
        self._pinned_ip = pinned_ip
        self._sni_host = sni_host

    def connect(self) -> None:
        sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self._sni_host)
        except Exception:
            try:
                sock.close()
            except Exception:
                pass
            raise


def _pinned_http_request(
    url: str,
    method: str = "GET",
    body: Optional[bytes] = None,
    headers: Optional[dict[str, str]] = None,
    max_bytes: int = 28000,
    max_redirects: int = 3,
    wall_timeout: float = 5.0,
) -> tuple[int, bytes]:
    """DNS-rebinding-safe & tarpit-bounded HTTP(S) client (single DNS resolve per hop, strict wall-clock deadline)."""
    cur_url = url
    deadline = time.monotonic() + max(1.0, float(wall_timeout))
    for _ in range(max_redirects + 1):
        rem = deadline - time.monotonic()
        if rem <= 0.15:
            raise TimeoutError("Wall-clock deadline reached")
        parsed = urllib.parse.urlparse(cur_url)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            raise ValueError("Unsupported scheme")
        host = (parsed.hostname or "").strip().rstrip(".")
        port = parsed.port or (443 if scheme == "https" else 80)
        if port not in (80, 443):
            raise ValueError("Non-standard port blocked")
        pinned_ip = _resolve_public_ip(host)
        if not pinned_ip:
            raise ValueError("Non-public host blocked")

        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        req_hdrs = dict(headers or {})
        req_hdrs.setdefault("Host", host if port in (80, 443) else f"{host}:{port}")
        req_hdrs.setdefault("Connection", "close")
        sock_to = max(0.4, min(3.2, deadline - time.monotonic()))
        conn: http.client.HTTPConnection = (
            _PinnedHTTPSConnection(pinned_ip, host, port=port, timeout=sock_to)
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
                cur_url = urllib.parse.urljoin(cur_url, loc)
                continue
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
        finally:
            try:
                conn.close()
            except Exception:
                pass
    raise ValueError("Too many redirects")


def _normalize_url(raw: str) -> str:
    u = (raw or "").strip()
    if not u:
        return ""
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", u):
        u = "https://" + u
    parsed = urllib.parse.urlparse(u)
    if parsed.scheme.lower() not in ("http", "https"):
        return ""
    try:
        if parsed.port not in (None, 80, 443):
            return ""
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or "." not in host:
        return ""
    if any(host == d or host.endswith("." + d) for d in _SOCIAL_DOMAINS):
        return ""
    return u


def verify_website(raw_url: str, allow_network: bool = True) -> dict[str, Any]:
    """DNS-pinned, SSRF-safe & tarpit-bounded HTTP liveness & builder-product check (5s wall deadline, 0 GMGN quota)."""
    url = _normalize_url(raw_url)
    if not url:
        return {"status": "NONE", "title": "", "http_code": 0, "is_product": False, "url": ""}

    now_m = time.monotonic()
    with _WEB_CACHE_LOCK:
        cached = _WEB_CACHE.get(url)
        if cached and (now_m - cached[0]) < cached[1]:
            return dict(cached[2])

    if not allow_network:
        return {"status": "UNCHECKED", "title": "", "http_code": 0, "is_product": False, "url": url}

    parsed = urllib.parse.urlparse(url)
    res = {"status": "DEAD", "title": "", "http_code": 0, "is_product": False, "url": url}
    ttl = _WEB_CACHE_TTL_OK
    try:
        code, raw_body = _pinned_http_request(
            url,
            method="GET",
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                "Accept-Encoding": "identity",
            },
            max_bytes=28000,
            max_redirects=3,
            wall_timeout=5.0,
        )
        res["http_code"] = int(code)
        if code in (403, 429, 503):
            res["status"] = "PROTECTED"
            ttl = _WEB_CACHE_TTL_SHORT
        elif code >= 400:
            res["status"] = "DEAD"
        else:
            body = raw_body.decode("utf-8", errors="replace")
            low = body.lower()
            visible_text, hrefs, parsed_title = _extract_visible_and_links(body)
            res["title"] = parsed_title[:90]

            if any(sig in low for sig in _PARKED_SIGNATURES):
                res["status"] = "PARKED"
            else:
                host_low = (parsed.hostname or "").lower()
                is_gh = ("github.com" in host_low) or ("github.com/" in hrefs)
                has_docs_link = ("docs." in host_low) or any(s in hrefs for s in _PRODUCT_URL_SIGS)
                text_hits = sum(1 for pat in _PRODUCT_TEXT_PATTERNS if pat.search(visible_text))
                is_prod = is_gh or (has_docs_link and text_hits >= 1) or (text_hits >= 2)
                res["is_product"] = is_prod
                res["status"] = "LIVE_PRODUCT" if is_prod else "LIVE_SITE"
    except ValueError:
        return {"status": "NONE", "title": "", "http_code": 0, "is_product": False, "url": ""}
    except Exception:
        res["status"] = "DEAD"

    with _WEB_CACHE_LOCK:
        if len(_WEB_CACHE) > 400:
            _WEB_CACHE.clear()
        _WEB_CACHE[url] = (now_m, ttl, dict(res))
    return res


def parse_ct_watchlist(raw_text: str) -> set[str]:
    items: set[str] = set()
    for tok in re.split(r"[\s,;|\n\r]+", raw_text or ""):
        t = tok.strip().lstrip("$")
        if len(t) >= 2:
            items.add(t.lower())
    return items


def classify_narrative(symbol: str, name: str, web_title: str, twitter_url: str, website_url: str) -> str:
    corpus = f" {symbol} {name} {web_title} {twitter_url} {website_url} ".lower()
    best_cat = "Meme / Trenches"
    best_hits = 0
    for cat, kws in _NARRATIVE_KEYWORDS.items():
        hits = sum(1 for kw in kws if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", corpus))
        if hits > best_hits:
            best_hits = hits
            best_cat = cat
    return best_cat


def evaluate_narrative(
    address: str,
    symbol: str,
    name: str,
    twitter_url: str,
    website_url: str,
    ct_watchlist_raw: str = "",
    allow_network: bool = True,
    dexscr_upd: bool = False,
    fee_locked: bool = False,
    cto_flag: bool = False,
) -> dict[str, Any]:
    web = verify_website(website_url, allow_network=allow_network)
    ct_set = parse_ct_watchlist(ct_watchlist_raw)
    ct_match = bool(
        ct_set and (
            (address or "").lower() in ct_set
            or (symbol or "").strip().lstrip("$").lower() in ct_set
        )
    )
    category = classify_narrative(symbol, name, web.get("title", ""), twitter_url, website_url)

    tags: list[str] = []
    score_delta = 0
    if web["status"] == "LIVE_PRODUCT":
        tags.append("Web Produk Aktif")
        score_delta += 6
    elif web["status"] == "LIVE_SITE":
        tags.append("Website Aktif")
        score_delta += 3
    elif web["status"] == "PROTECTED":
        tags.append("Web Aktif (WAF/CF)")
        score_delta += 1
    elif web["status"] == "PARKED":
        tags.append("Domain Parkir/Kosong")
        score_delta -= 6
    elif web["status"] == "DEAD":
        tags.append("Website Mati")
        score_delta -= 6

    if twitter_url:
        tags.append("X Resmi")
    if dexscr_upd:
        tags.append("DexScreener Paid")
    if fee_locked:
        tags.append("Fee Locked")
    if cto_flag:
        tags.append("CTO")
    if ct_match:
        tags.append("CT ALPHA MATCH")
        score_delta += 10

    return {
        "category": category,
        "web_status": web["status"],
        "web_title": web.get("title", ""),
        "web_url": web.get("url", ""),
        "ct_confluence": ct_match,
        "tags": tags,
        "score_delta": score_delta,
    }
