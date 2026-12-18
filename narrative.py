"""Layer 5 — Off-Chain Narrative, DNS-Pinned SSRF-Safe Website Liveness & CT Alpha Confluence Verifier (V4.3.4, 0 GMGN quota)."""

from html.parser import HTMLParser
import re
import threading
import time
import urllib.parse
from typing import Any, Optional

from net_utils import (
    is_public_host as _is_public_host,  # noqa: F401
    pinned_http_request as _pinned_http_request,
    resolve_public_ip as _resolve_public_ip,  # noqa: F401
)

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
        res = {"status": "NONE", "title": "", "http_code": 0, "is_product": False, "url": ""}
        ttl = _WEB_CACHE_TTL_SHORT
    except Exception:
        res["status"] = "DEAD"
        ttl = _WEB_CACHE_TTL_SHORT

    with _WEB_CACHE_LOCK:
        if len(_WEB_CACHE) > 400:
            _WEB_CACHE.clear()
        _WEB_CACHE[url] = (time.monotonic(), ttl, dict(res))
    return res


def parse_ct_watchlist(raw_text: str) -> set[str]:
    items: set[str] = set()
    for tok in re.split(r"[\s,;|\n\r]+", raw_text or ""):
        t = tok.strip().lstrip("$")
        if len(t) >= 2:
            items.add(t.lower())
    return items


def matches_ct_watchlist(ct_set: set[str], address: str, symbol: str) -> bool:
    """Single Source of Truth matching an address or $SYMBOL against normalized CT Alpha watchlist."""
    if not ct_set:
        return False
    addr_l = str(address or "").strip().lower()
    sym_l = str(symbol or "").strip().lstrip("$").lower()
    return bool((addr_l and addr_l in ct_set) or (sym_l and sym_l in ct_set))


def classify_narrative(symbol: str, name: str, web_title: str, twitter_url: str, website_url: str) -> str:
    corpus = f" {symbol} {name} {web_title} {twitter_url} {website_url} ".lower()
    best_cat = "Meme / Mid-Cap"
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
    ct_match = matches_ct_watchlist(ct_set, address, symbol)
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
