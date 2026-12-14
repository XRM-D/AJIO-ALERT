"""
ShopPulse Pro — Production Multi-Platform Scraper Engine (v3.0)
Supports: Ajio · Amazon India · Flipkart · Myntra

Architecture & Anti-Bot Strategy:
- Ajio: Official internal JSON API (/api/p/{sku}) via scraper.py
- Amazon India: ScraperAPI Official Structured Amazon Product JSON API (tld=in, Free-plan compatible) + HTML fallback
- Flipkart: 3-stage short-link unshortener (dl.flipkart.com/s/... -> dl.flipkart.com/dl/... -> www.flipkart.com/.../p/...)
  + Free-plan-compatible ScraperAPI cascade (1-cr standard + retry_404 -> 10-cr residential premium=true -> JS render)
  + 5-layer parser (JSON-LD + 2026 __INITIAL_STATE__ psi/multiWidgetState via raw_decode + OG + HTML/Regex)
- Myntra: Server-rendered window.__myx (pdpData) via raw_decode + JSON-LD fallback
"""
import asyncio
import random
import hashlib
import html as html_lib
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlencode, unquote, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup

from scraper import (
    _KEY_LAST_REMAINING,
    _clean_html_text,
    _estimate_sapi_credits,
    _get_http_client,
    _parse_int,
    _rotate_keys,
    _rotate_proxies,
    check_scraperapi_key_detail,
    fetch_ajio_product,
    mask_api_key,
    mask_proxy_label,
)

logger = logging.getLogger("shoppulse.multi_scraper")

PLATFORM_META: Dict[str, Dict[str, Any]] = {
    "ajio": {"name": "Ajio", "badge": "AJIO", "icon": "🛍️"},
    "amazon": {"name": "Amazon", "badge": "AMAZON", "icon": "📦"},
    "flipkart": {"name": "Flipkart", "badge": "FLIPKART", "icon": "🛒"},
    "myntra": {"name": "Myntra", "badge": "MYNTRA", "icon": "🎗️"},
}

SUPPORTED_DOMAIN_RE = re.compile(
    r"https?://[^\s<>\"\)\]]*?"
    r"(?:ajio\.com|ajio\.in|ajio\.me|ajio\.page\.link|ajioapps\.onelink\.me|ajio\.onelink\.me|ajiio\.(?:in|co)|"
    r"amazon\.in|amazon\.com|amzn\.in|amzn\.to|amzn\.eu|a\.co|"
    r"flipkart\.com|flipkart\.onelink\.me|fkrt\.(?:it|cc|co|to|in|site|net|me)|fktr\.in|"
    r"myntra\.com|myntra\.me|myntr\.(?:it|in)|myntra\.app\.link|myntra\.onelink\.me|myntra\.page\.link)"
    r"[^\s<>\"\)\]]*",
    re.IGNORECASE,
)

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
}

_MOBILE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Mobile Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
}

_PREVIEW_BOT_UAS = (
    "WhatsApp/2.24.16.76",
    "TelegramBot (like TwitterBot)",
    "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
    "curl/8.7.1",
)

_FLIPKART_KEEP_QS = ("pid", "lid")


def extract_share_title_hint(text: str) -> str:
    """Extracts the product title from mobile app share text (e.g. 'Take a look at this <TITLE> on Flipkart')."""
    if not text:
        return ""
    cleaned = re.sub(r"https?://\S+", " ", text).strip()
    m = re.search(
        r"(?:take a look at this|check out this|check this out)\s+(.+?)(?:\s+on\s+(?:flipkart|amazon|myntra|ajio)\b|$)",
        cleaned,
        re.IGNORECASE | re.DOTALL,
    )
    if m:
        hint = re.sub(r"\s+", " ", m.group(1)).strip(" -:|,.\n\t")
        hint = re.sub(r"\s+on\s+(?:flipkart|amazon|myntra|ajio)\b.*$", "", hint, flags=re.IGNORECASE).strip()
        if len(hint) >= 6:
            return hint[:140]
    return ""
    cleaned = re.sub(r"https?://\S+", " ", text).strip()
    m = re.search(
        r"(?:take a look at this|check out this|check this out)\s+(.+?)(?:\s+on\s+(?:flipkart|amazon|myntra|ajio)|$)",
        cleaned,
        re.IGNORECASE | re.DOTALL,
    )
    if m:
        hint = re.sub(r"\s+", " ", m.group(1)).strip(" -:|,.\n\t")
        if len(hint) >= 6:
            return hint[:140]
    return ""


def get_platform_meta(platform: str) -> Dict[str, Any]:
    return PLATFORM_META.get((platform or "ajio").lower(), PLATFORM_META["ajio"])


def detect_platform(url: str) -> str:
    host = (urlparse(url or "").netloc or "").lower().split(":")[0]
    if host.startswith("www."):
        host = host[4:]

    def _match(domains: Tuple[str, ...]) -> bool:
        return any(host == d or host.endswith("." + d) for d in domains)

    if _match(("ajio.com", "ajio.in", "ajio.me", "ajio.page.link", "ajioapps.onelink.me", "ajio.onelink.me", "ajiio.in", "ajiio.co")):
        return "ajio"
    if _match(("amazon.in", "amazon.com", "amzn.in", "amzn.to", "amzn.eu", "a.co")):
        return "amazon"
    if _match(("flipkart.com", "flipkart.onelink.me", "fkrt.it", "fkrt.cc", "fkrt.co", "fkrt.to", "fkrt.in", "fkrt.site", "fkrt.net", "fkrt.me", "fktr.in")):
        return "flipkart"
    if _match(("myntra.com", "myntra.me", "myntr.it", "myntr.in", "myntra.app.link", "myntra.onelink.me", "myntra.page.link")):
        return "myntra"
    return ""


def extract_all_supported_urls(text: str) -> List[str]:
    if not text:
        return []
    found = SUPPORTED_DOMAIN_RE.findall(text)
    seen = set()
    out: List[str] = []
    for u in found:
        clean = u.rstrip(".,;:!?\"')]>")
        if clean and clean not in seen and detect_platform(clean):
            seen.add(clean)
            out.append(clean)
    return out[:25]


def _normalize_store_url(url: str, platform: str) -> str:
    """
    Normalizes mobile/deep-link store URLs into clean canonical web URLs.
    Critical for Flipkart: dl.flipkart.com/dl/<slug>/p/itm... -> www.flipkart.com/<slug>/p/itm...
    """
    u = (url or "").strip()
    if not u:
        return u
    u = re.sub(r"^https?://", lambda m: m.group(0).lower(), u, flags=re.IGNORECASE)

    if platform == "flipkart":
        # Convert dl.flipkart.com/dl/... or m.flipkart.com/... to www.flipkart.com/...
        m_dl = re.match(r"^https?://dl\.flipkart\.com/dl/(.+)$", u, re.IGNORECASE)
        if m_dl:
            u = f"https://www.flipkart.com/{m_dl.group(1)}"
        else:
            m_mob = re.match(r"^https?://m\.flipkart\.com/(.+)$", u, re.IGNORECASE)
            if m_mob:
                u = f"https://www.flipkart.com/{m_mob.group(1)}"

        parsed = urlparse(u)
        if "flipkart.com" in parsed.netloc.lower() and not _is_short_link(u):
            if parsed.path.rstrip("/").lower() == "/search":
                u = urlunparse(("https", "www.flipkart.com", parsed.path, "", parsed.query, ""))
            else:
                qs = parse_qs(parsed.query)
                kept = {k: qs[k][0] for k in _FLIPKART_KEEP_QS if k in qs and qs[k]}
                new_q = urlencode(kept) if kept else ""
                u = urlunparse(("https", "www.flipkart.com", parsed.path, "", new_q, ""))
        return u

    if platform == "myntra":
        # Strip /mailers/ from Myntra mobile app share links & preserve the full valid slug!
        # Note: https://www.myntra.com/<id>/buy WITHOUT slug returns 404 on Myntra.
        p_m = urlparse(u)
        clean_path = re.sub(r"^/mailers/", "/", p_m.path or "", flags=re.IGNORECASE)
        clean_path = re.sub(r"/{2,}", "/", clean_path).rstrip("/")
        # Full slug URL: /<cat>/<brand>/<slug>/<id>/buy or /<cat>/<brand>/<slug>/<id>
        m_full = re.match(r"^(/[^/]+(?:/[^/]+)+/\d{5,12})(?:/buy)?$", clean_path, re.IGNORECASE)
        if m_full:
            safe_p = m_full.group(1).replace("'", "%27")
            return f"https://www.myntra.com{safe_p}/buy"
        # Bare numeric ID URL: /<id> or /<id>/buy -> use https://www.myntra.com/<id> (Myntra 301s to full slug)
        m_sid = re.search(r"/(\d{5,12})(?:/buy/?|/?(?:\?|#|$))", clean_path)
        if m_sid:
            return f"https://www.myntra.com/{m_sid.group(1)}"
        return u

    if platform == "amazon":
        m_asin = re.search(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})", u, re.IGNORECASE)
        if m_asin:
            return f"https://www.amazon.in/dp/{m_asin.group(1).upper()}"
        return u

    return u


def _is_short_link(url: str) -> bool:
    p = urlparse(url or "")
    host = (p.netloc or "").lower()
    path = (p.path or "").lower()
    if host == "dl.flipkart.com":
        # dl.flipkart.com/s/... is a true short link; dl.flipkart.com/dl/... is a normalizable deep link
        return path.startswith("/s/") or "/p/" not in path
    return any(
        d in host
        for d in (
            "onelink.me", "page.link", "app.link",
            "ajiio.", "ajio.me", "ajio.in",
            "fkrt.", "fktr.in",
            "amzn.in", "amzn.to", "amzn.eu", "a.co",
            "myntr.", "myntra.me",
        )
    )


def _extract_redirect_url_from_html(html_text: str, platform: str) -> str:
    """Extracts a real full PDP URL from short-link HTML redirect stubs (meta refresh / JS / canonical / intent)."""
    if not html_text:
        return ""
    patterns: List[str] = []
    if platform == "flipkart":
        patterns = [
            r'https?://(?:www\.|m\.|dl\.)?flipkart\.com/(?:dl/)?[^"\'\s<>\\]+/p/itm[a-zA-Z0-9]+[^"\'\s<>\\]*',
            r'https?://(?:www\.|m\.|dl\.)?flipkart\.com/[^"\'\s<>\\]*pid=[A-Z0-9]+[^"\'\s<>\\]*',
        ]
    elif platform == "amazon":
        patterns = [
            r'https?://(?:www\.|m\.)?amazon\.in/[^"\'\s<>\\]*/(?:dp|gp/product)/[A-Z0-9]{10}[^"\'\s<>\\]*',
        ]
    elif platform == "myntra":
        patterns = [
            r'https?://(?:www\.)?myntra\.com/[^"\'\s<>\\]*/\d{5,12}(?:/buy)?[^"\'\s<>\\]*',
        ]
    elif platform == "ajio":
        patterns = [
            r'https?://(?:www\.|luxe\.)?ajio\.com/[^"\'\s<>\\]*/p/[a-zA-Z0-9_-]+[^"\'\s<>\\]*',
            r'https?://(?:www\.|luxe\.)?ajio\.com/p/[a-zA-Z0-9_-]+[^"\'\s<>\\]*',
        ]
    for blob in (html_text, unquote(html_text)):
        for pat in patterns:
            m = re.search(pat, blob, re.IGNORECASE)
            if m:
                found = html_lib.unescape(unquote(m.group(0))).split(";")[0].rstrip("\\\"'&")
                return _normalize_store_url(found, platform)
    return ""


async def _follow_hops_no_body(
    url: str,
    platform: str,
    headers: Dict[str, str],
    proxy: Optional[str] = None,
    max_hops: int = 5,
) -> str:
    """Walks HTTP 3xx Location headers manually (stops immediately on valid PDP URL before app-scheme redirects)."""
    cur = url
    kwargs: Dict[str, Any] = {"follow_redirects": False, "timeout": 10.0, "verify": False}
    if proxy:
        kwargs["proxy"] = proxy
    try:
        async with httpx.AsyncClient(**kwargs) as hc:
            for _ in range(max_hops):
                resp = await hc.get(cur, headers=headers)
                loc = resp.headers.get("location") or resp.headers.get("Location") or ""
                if loc:
                    if loc.startswith("/"):
                        p = urlparse(cur)
                        loc = f"{p.scheme}://{p.netloc}{loc}"
                    norm = _normalize_store_url(loc, platform)
                    if norm and not _is_short_link(norm) and detect_platform(norm):
                        return norm
                    if loc.startswith("http"):
                        cur = loc
                        continue
                stub = _extract_redirect_url_from_html(resp.text or "", platform)
                if stub and not _is_short_link(stub):
                    return stub
                break
    except Exception:
        pass
    return ""


async def _expand_via_public_unshorteners(url: str, platform: str) -> Tuple[str, str]:
    """
    Uses free, no-auth public URL unshortener APIs IN PARALLEL (0 ScraperAPI credits).
    Returns: (resolved_url_or_empty, discovered_title_hint)
    """
    now_t = time.time()
    cached = _SHORT_URL_CACHE.get(url)
    if cached and (now_t - cached[0]) < _SHORT_CACHE_TTL_SEC:
        return cached[1], cached[2]

    client = _get_http_client()

    async def _try_unshorten():
        try:
            r = await client.get(f"https://unshorten.me/json/{url}", timeout=4.0)
            if r.status_code == 200:
                res_u = str((r.json() or {}).get("resolved_url") or "").strip()
                if res_u:
                    nc = _normalize_store_url(res_u, platform)
                    if nc and not _is_short_link(nc) and detect_platform(nc):
                        return nc, ""
        except Exception:
            pass
        return "", ""

    async def _try_microlink():
        disc = ""
        try:
            r = await client.get("https://api.microlink.io/", params={"url": url}, timeout=4.5)
            if r.status_code == 200:
                data = (r.json() or {}).get("data") or {}
                res_u = str(data.get("url") or "").strip()
                t_raw = str(data.get("title") or "").strip()
                if t_raw and "flipkart" not in t_raw.lower()[:12]:
                    disc = re.sub(r"\s*[-|:]\s*(?:Buy|Flipkart).*$", "", t_raw, flags=re.IGNORECASE).strip()
                if res_u:
                    nc = _normalize_store_url(res_u, platform)
                    if nc and not _is_short_link(nc) and detect_platform(nc):
                        return nc, disc
        except Exception:
            pass
        return "", disc

    res1, res2 = await asyncio.gather(_try_unshorten(), _try_microlink())
    best_url = res1[0] or res2[0]
    best_title = res2[1] or res1[1]
    if best_url:
        _SHORT_URL_CACHE[url] = (now_t, best_url, best_title)
    return best_url, best_title


def _build_search_queries(title_hint: str) -> List[str]:
    """Builds full and concise search queries for Flipkart fallback lookup."""
    clean = re.sub(r"[|,&/()]+", " ", title_hint or "")
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean:
        return []
    words = [w for w in clean.split() if len(w) > 1 or w.isalnum()]
    queries = [clean[:90]]
    if len(words) > 5:
        short_q = " ".join(words[:4] + [words[-1]])
        if short_q.lower() != queries[0].lower():
            queries.append(short_q)
    return queries


def _extract_first_flipkart_pdp_from_search(html_text: str, title_hint: str = "") -> str:
    """Extracts the best-matching product PDP URL from Flipkart search HTML by scoring URL slugs against title_hint."""
    if not html_text:
        return ""
    raw_cands: List[str] = []
    for m in re.finditer(r'href="(/[^"\s<>]+/p/itm[a-zA-Z0-9]+[^"\s<>]*)"', html_text):
        raw_cands.append(f"https://www.flipkart.com{html_lib.unescape(m.group(1))}")
    for m in re.finditer(r'"(?:baseUrl|url)"\s*:\s*"(/[^"\\]+/p/itm[a-zA-Z0-9]+[^"\\]*)"', html_text):
        raw_cands.append(f"https://www.flipkart.com{html_lib.unescape(m.group(1))}")
    for m in re.finditer(r'https?://www\.flipkart\.com/[^"\'\s<>]+/p/itm[a-zA-Z0-9]+[^"\'\s<>]*', html_text):
        raw_cands.append(html_lib.unescape(m.group(0)))

    seen = set()
    cands: List[str] = []
    for u in raw_cands:
        nu = _normalize_store_url(u, "flipkart")
        if nu and nu not in seen:
            seen.add(nu)
            cands.append(nu)
    if not cands:
        return ""
    if not title_hint:
        return cands[0]

    stop = {"the", "for", "and", "with", "from", "flipkart", "men", "women", "pack", "set"}
    tokens = [t for t in re.findall(r"[a-z0-9]+", title_hint.lower()) if len(t) >= 2 and t not in stop]
    if not tokens:
        return cands[0]

    best_u = ""
    best_score = 0.0
    for u in cands[:25]:
        slug = (urlparse(u).path or "").lower()
        hits = sum(1 for t in tokens if t in slug)
        score = hits / len(tokens)
        # Strong bonus if brand (first token) matches slug
        if tokens[0] in slug:
            score += 0.25
        if hits >= 2 and score > best_score:
            best_score = score
            best_u = u
    return best_u if best_score >= 0.45 else ""


async def _expand_short_url(
    url: str,
    platform: str,
    proxies: Optional[List[str]] = None,
    scraperapi_keys: Optional[List[str]] = None,
) -> Tuple[str, str]:
    """
    4-Stage Short-Link Unshortener (returns (resolved_url, discovered_title_hint)):
      1) Free Public Unshortener APIs: unshorten.me + microlink.io (clean external IPs, 0 cr)
      2) Direct HEAD/GET with link-preview bot UAs (WhatsApp/TelegramBot/facebookexternalhit/curl) + browser UAs (0 cr)
      3) User Proxy Pool 3xx Location walk (0 cr)
      4) ScraperAPI follow_redirect=false
    """
    norm_in = _normalize_store_url(url, platform)
    if not _is_short_link(norm_in):
        return norm_in, ""

    # Stage 1: Public Unshortener APIs (fast, bypasses Render 429 & Flipkart datacenter 404, 0 credits!)
    pub_u, disc_title = await _expand_via_public_unshorteners(norm_in, platform)
    if pub_u:
        return pub_u, disc_title

    # Stage 2: Direct with Link-Preview Bot UAs (often whitelisted for WhatsApp/Telegram previews) + Browser UAs
    for ua in _PREVIEW_BOT_UAS:
        hdrs = {"User-Agent": ua, "Accept": "*/*"}
        hit = await _follow_hops_no_body(norm_in, platform, hdrs)
        if hit:
            return hit, disc_title

    for hdrs in (_MOBILE_HEADERS, _BROWSER_HEADERS):
        hit = await _follow_hops_no_body(norm_in, platform, hdrs)
        if hit:
            return hit, disc_title

    client = _get_http_client()
    for hdrs in (_MOBILE_HEADERS, _BROWSER_HEADERS):
        try:
            resp = await client.get(norm_in, headers=hdrs, follow_redirects=True, timeout=5.0)
            for cand in [str(resp.url)] + [str(h.url) for h in resp.history] + [
                h.headers.get("location", "") for h in resp.history
            ]:
                if not cand:
                    continue
                nc = _normalize_store_url(cand, platform)
                if nc and not _is_short_link(nc) and detect_platform(nc):
                    return nc, disc_title
            stub_u = _extract_redirect_url_from_html(resp.text or "", platform)
            if stub_u and not _is_short_link(stub_u):
                return stub_u, disc_title
        except Exception:
            pass

    # Stage 3: Proxy Pool (0 cr)
    for px in _rotate_proxies(proxies or [])[:3]:
        hit = await _follow_hops_no_body(norm_in, platform, _MOBILE_HEADERS, proxy=px)
        if hit:
            return hit, disc_title

    # Stage 4: ScraperAPI Redirect Resolver (fast 9s cap)
    for key in _rotate_keys(scraperapi_keys or [])[:2]:
        for dev in ("desktop",):
            try:
                resp = await client.get(
                    "https://api.scraperapi.com",
                    params={
                        "api_key": key,
                        "url": norm_in,
                        "device_type": dev,
                        "follow_redirect": "false",
                    },
                    timeout=9.0,
                )
                for h_name in ("location", "Location", "sa-final-url", "x-final-url"):
                    hv = resp.headers.get(h_name) or ""
                    if hv:
                        nc = _normalize_store_url(hv, platform)
                        if nc and not _is_short_link(nc) and detect_platform(nc):
                            return nc, disc_title
                stub_u = _extract_redirect_url_from_html(resp.text or "", platform)
                if stub_u and not _is_short_link(stub_u):
                    return stub_u, disc_title
            except Exception:
                continue

    return norm_in, disc_title


def _is_blocked_html(platform: str, text: str) -> bool:
    if not text or len(text) < 500:
        return True
    head = text[:12000].lower()
    if platform == "amazon":
        return any(
            m in head
            for m in (
                "validatecaptcha",
                "enter the characters you see below",
                "sorry! something went wrong",
                "robot check",
            )
        )
    if platform == "flipkart":
        if len(text) < 4000 and any(
            m in head for m in ("access denied", "are you a human", "something went wrong", "enable javascript")
        ):
            return True
        if "<title>access denied" in head or "<title>403" in head or "<title>something went wrong" in head:
            return True
        return False
    if platform == "myntra":
        if len(text) < 4000 and any(m in head for m in ("access denied", "akamai", "reference #")):
            return True
        return False
    return False


def _has_product_data(platform: str, html_text: str, url: str) -> bool:
    """For Myntra, verify the 200 HTML actually contains parseable price/title before accepting."""
    if platform != "myntra":
        return True
    try:
        parsed = parse_myntra_html(html_text, url)
        return bool(parsed and int(parsed.get("current_price") or 0) > 0)
    except Exception:
        return False



_PLATFORM_BEST_MODE: Dict[str, Tuple[str, float]] = {}
_DIRECT_BLOCKED_UNTIL: Dict[str, float] = {}
_FAST_LANE_TTL_SEC = 1800.0

_JUNK_COLOR_NAMES = {
    "image", "img", "photo", "picture", "pic", "thumbnail", "thumb", "swatch",
    "color", "colour", "product", "product image", "variant", "option", "icon",
    "placeholder", "current", "default", "na", "n/a", "none", "null", "select",
    "selected", "out of stock", "sold out", "unavailable",
}
_KNOWN_COLOR_WORDS = (
    "midnight black", "matte black", "jet black", "carbon black", "phantom black", "black",
    "pearl white", "snow white", "off white", "ivory white", "white",
    "crimson red", "cherry red", "ruby red", "maroon", "wine", "red",
    "navy blue", "royal blue", "sky blue", "ice blue", "midnight blue", "cobalt blue", "teal", "cyan", "blue",
    "olive green", "forest green", "mint green", "sage green", "emerald", "green",
    "space grey", "space gray", "slate grey", "dark grey", "charcoal", "graphite", "grey", "gray",
    "rose gold", "champagne gold", "gold", "silver", "titanium", "bronze", "copper",
    "pink", "coral", "peach", "purple", "violet", "lavender", "yellow", "mustard", "orange", "brown", "beige", "khaki", "cream", "multicolor",
)


def _is_junk_color_name(name: str) -> bool:
    low = re.sub(r"[^a-z0-9 ]+", " ", str(name or "").lower()).strip()
    if not low or len(low) < 2:
        return True
    if low in _JUNK_COLOR_NAMES:
        return True
    if low.startswith(("image", "img ", "photo ", "product image", "swatch")):
        return True
    return False


def _extract_color_from_url_slug(url_str: str) -> str:
    if not url_str:
        return ""
    m_slug = re.search(r"/([a-z0-9-]+?)/p/itm", url_str, re.IGNORECASE)
    if not m_slug:
        return ""
    slug_txt = " " + m_slug.group(1).lower().replace("-", " ") + " "
    for cw in _KNOWN_COLOR_WORDS:
        if f" {cw} " in slug_txt:
            return cw.title()
    return ""


def _clean_color_label(raw_lbl: str, href: str = "", fallback: str = "") -> str:
    cand = _clean_html_text(raw_lbl or "").strip()
    cand = re.sub(r"out\s*of\s*stock|currently\s*unavailable|sold\s*out", "", cand, flags=re.IGNORECASE).strip(" -:|·")
    if cand and not _is_junk_color_name(cand):
        return cand[:35]
    from_slug = _extract_color_from_url_slug(href)
    if from_slug:
        return from_slug[:35]
    if fallback and not _is_junk_color_name(fallback):
        return fallback[:35]
    return ""

_SHORT_URL_CACHE: Dict[str, Tuple[float, str, str]] = {}
_PRODUCT_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_KEY_RECONCILE_CTR: Dict[str, int] = {}
_SHORT_CACHE_TTL_SEC = 86400.0
_PRODUCT_CACHE_TTL_SEC = 120.0

_MYNTRA_STICKY_SESSIONS: Dict[str, Tuple[str, str]] = {}  # url/style -> (key, session_number)


def _safe_estimate_sapi_credits(params: Dict[str, Any], resp_headers: Optional[Any] = None, endpoint: str = "") -> int:
    """Backward-compatible credit estimator: reads sa-credit-cost header directly and never raises TypeError."""
    if resp_headers is not None:
        try:
            for hk in ("sa-credit-cost", "x-scraperapi-credits-used", "x-credit-cost", "x-api-credits-used"):
                hv = resp_headers.get(hk) if hasattr(resp_headers, "get") else None
                if hv is not None:
                    try:
                        c = int(round(float(str(hv).strip())))
                        if c > 0:
                            return c
                    except (ValueError, TypeError):
                        pass
        except Exception:
            pass
    try:
        return int(_estimate_sapi_credits(params, resp_headers=resp_headers, endpoint=endpoint) or 1)
    except TypeError:
        try:
            return int(_estimate_sapi_credits(params) or 1)
        except Exception:
            pass
    except Exception:
        pass
    is_prem = str((params or {}).get("premium") or "").lower() == "true"
    is_rend = str((params or {}).get("render") or "").lower() == "true"
    if is_prem and is_rend:
        return 25
    if is_prem:
        return 10
    if is_rend or "structured" in (endpoint or "").lower():
        return 5
    if any(d in str((params or {}).get("url") or "").lower() for d in ("amazon.in", "flipkart.com", "myntra.com")):
        return 5
    return 1


async def _record_sapi_credits(key: str, before_info: Dict[str, Any], params: Dict[str, Any], min_cost: int = 0, resp_headers: Optional[Any] = None, endpoint: str = "") -> Tuple[int, str]:
    masked = mask_api_key(key)
    before_rem = before_info["remaining"] if before_info.get("ok") else _KEY_LAST_REMAINING.get(key)
    est_cost = max(int(min_cost or 0), _safe_estimate_sapi_credits(params, resp_headers=resp_headers, endpoint=endpoint))
    lim = before_info.get("limit") or 5000

    cnt = _KEY_RECONCILE_CTR.get(key, 0) + 1
    _KEY_RECONCILE_CTR[key] = cnt
    need_reconcile = (before_rem is None) or (cnt % 20 == 0) or (before_rem < 100)

    after_rem = None
    if need_reconcile:
        after_info = await check_scraperapi_key_detail(key)
        if after_info.get("ok"):
            after_rem = after_info["remaining"]
            lim = after_info.get("limit") or lim
    elif before_rem is not None:
        after_rem = max(0, int(before_rem) - est_cost)

    if before_rem is not None and after_rem is not None:
        api_delta = max(0, before_rem - after_rem)
        cr_used = max(api_delta, est_cost)
    else:
        cr_used = est_cost

    if after_rem is not None:
        _KEY_LAST_REMAINING[key] = after_rem
        note = f"Key {masked} · -{cr_used} cr · Left: {after_rem:,}/{lim:,}"
    else:
        note = f"Key {masked} · -{cr_used} cr"
    return cr_used, note


async def _fetch_amazon_structured(
    asin: str,
    scraperapi_keys: Optional[List[str]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Uses ScraperAPI's official Structured Amazon Product JSON API.
    Tries tld=in WITHOUT country_code first (works on Free/Hobby plans!), then with country_code=in.
    """
    keys = _rotate_keys(scraperapi_keys or [])
    if not keys or not asin:
        return None
    client = _get_http_client()
    for key in keys[:3]:
        cached_rem = _KEY_LAST_REMAINING.get(key)
        if cached_rem is not None:
            if cached_rem <= 0:
                continue
            before_info = {"ok": True, "remaining": cached_rem, "limit": 5000}
        else:
            before_info = {"ok": False, "remaining": 5000, "limit": 5000}
        param_variants = [
            {"api_key": key, "asin": asin, "tld": "in"},
        ]
        for params in param_variants:
            try:
                resp = await client.get(
                    "https://api.scraperapi.com/structured/amazon/product",
                    params=params,
                    timeout=14.0,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict) and (data.get("name") or data.get("pricing")):
                        cr_used, cr_note = await _record_sapi_credits(key, before_info, params, resp_headers=resp.headers, endpoint="structured")
                        return parse_amazon_structured_json(data, asin, credits_used=cr_used, credit_note=cr_note)
                elif resp.status_code in (401, 403):
                    # Try next param variant if 403 was caused by geo restriction; stop key on 401
                    if resp.status_code == 401:
                        break
            except Exception as exc:
                logger.debug("ScraperAPI Amazon structured (%s) error: %s", mask_api_key(key), exc)
    return None


async def _fetch_html_multi(
    platform: str,
    url: str,
    scraperapi_keys: Optional[List[str]] = None,
    proxies: Optional[List[str]] = None,
) -> Tuple[Optional[str], str, str, int, str, str]:
    """
    Fetches live product HTML with Free-plan-safe ScraperAPI escalation:
      1) User Proxy Pool (0 cr)
      2) Direct lightweight HTTP (0 cr)
      3) ScraperAPI Standard Mobile/Desktop + retry_404=true (1 cr, NO country_code=in so Free plans work!)
      4) ScraperAPI Residential/Mobile Proxy premium=true + retry_404=true (10 cr — bypasses Flipkart/Myntra 404/403!)
      5) ScraperAPI Residential + JS Render (25 cr — last resort for JS-only pages)
    Returns: (html_text, final_url, source_label, credits_used, credit_note, trace_err)
    """
    traces: List[str] = []
    target_url = _normalize_store_url(url, platform)

    # 1. Proxy Pool first (0 credits)
    for px in _rotate_proxies(proxies or [])[:3]:
        try:
            async with httpx.AsyncClient(proxy=px, follow_redirects=True, timeout=3.0, verify=False) as pc:
                resp = await pc.get(target_url, headers=_BROWSER_HEADERS)
                eff_u = _normalize_store_url(str(resp.url) or target_url, platform)
                if resp.status_code == 200 and not _is_blocked_html(platform, resp.text):
                    return resp.text, eff_u, f"proxy:{mask_proxy_label(px)}", 0, f"Proxy {mask_proxy_label(px)} (0 cr)", ""
                traces.append(f"px:{resp.status_code}")
        except Exception:
            traces.append("px:err")

    # 2. Direct fetch (0 credits) — skipped for 30m once datacenter IP is blocked on this platform
    now_t = time.time()
    if now_t >= _DIRECT_BLOCKED_UNTIL.get(platform, 0.0):
        try:
            client = _get_http_client()
            _req_hdrs = (
                {
                    "User-Agent": "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36",
                    "Accept": "text/html,application/xhtml+xml",
                    "Accept-Language": "en-IN,en;q=0.9",
                }
                if platform == "myntra"
                else _BROWSER_HEADERS
            )
            resp = await client.get(target_url, headers=_req_hdrs, follow_redirects=True, timeout=1.8)
            eff_u = _normalize_store_url(str(resp.url) or target_url, platform)
            if resp.status_code == 200 and not _is_blocked_html(platform, resp.text):
                return resp.text, eff_u, "direct_html", 0, "Direct (0 cr)", ""
            traces.append(f"direct:{resp.status_code}")
            _DIRECT_BLOCKED_UNTIL[platform] = now_t + _FAST_LANE_TTL_SEC
        except Exception:
            traces.append("direct:err")
            _DIRECT_BLOCKED_UNTIL[platform] = now_t + _FAST_LANE_TTL_SEC

    # 3. ScraperAPI Key Pool — Free-plan compatible, cost-escalating cascade
    keys = _rotate_keys(scraperapi_keys or [])
    if not keys:
        return None, target_url, "failed", 0, "", f"No ScraperAPI keys ({' | '.join(traces)})"

    client = _get_http_client()
    def _mode_cost(p_dict: Dict[str, str]) -> int:
        is_prem = str(p_dict.get("premium") or "").lower() == "true"
        is_rend = str(p_dict.get("render") or "").lower() == "true"
        if is_prem and is_rend:
            return 25
        if is_prem:
            return 10
        if is_rend:
            return 5
        return 1

    if platform == "flipkart":
        modes: List[Tuple[str, Dict[str, str], float]] = [
            ("sapi_desktop", {"device_type": "desktop", "retry_404": "true", "follow_redirect": "true"}, 9.5),
            ("sapi_premium", {"premium": "true", "device_type": "desktop", "retry_404": "true", "follow_redirect": "true"}, 11.5),
            ("sapi_prem_render", {"premium": "true", "render": "true", "device_type": "desktop", "follow_redirect": "true"}, 15.5),
        ]
    elif platform == "myntra":
        modes = [
            ("sapi_mobile", {"device_type": "mobile", "retry_404": "true", "follow_redirect": "true"}, 8.5),
            ("sapi_desktop", {"device_type": "desktop", "retry_404": "true", "follow_redirect": "true"}, 9.5),
            ("sapi_premium", {"premium": "true", "device_type": "mobile", "retry_404": "true", "follow_redirect": "true"}, 11.0),
            ("sapi_prem_render", {"premium": "true", "render": "true", "device_type": "mobile", "follow_redirect": "true"}, 15.0),
        ]
    else:
        modes = [
            ("sapi_desktop", {"device_type": "desktop", "follow_redirect": "true"}, 8.5),
            ("sapi_premium", {"premium": "true", "device_type": "desktop", "follow_redirect": "true"}, 11.0),
        ]

    # Superfast Adaptive Fast-Lane: jump straight to the last known working tier for this platform (30-min TTL)
    _bm = _PLATFORM_BEST_MODE.get(platform)
    if _bm and time.time() < _bm[1]:
        _bm_name = _bm[0]
        _bm_idx = next((i for i, m in enumerate(modes) if m[0] == _bm_name), 0)
        if _bm_idx > 0:
            modes = modes[_bm_idx:] + modes[:_bm_idx]

    # Filter out known 0-credit / dead keys immediately (0ms, no wasted HTTP round-trips)
    healthy_keys = [k for k in keys if _KEY_LAST_REMAINING.get(k, 1) > 0] or keys
    total_billed_cr = 0
    for key in healthy_keys[:2]:
        masked = mask_api_key(key)
        key_dead = False
        for mode_name, mode_params, req_timeout in modes:
            _myn_sess = str(random.randint(10000, 999999)) if platform == "myntra" else ""
            params = {"api_key": key, "url": target_url, **mode_params, **({"session_number": _myn_sess} if _myn_sess else {})}
            step_cost = _mode_cost(params)
            try:
                resp = await client.get("https://api.scraperapi.com", params=params, timeout=req_timeout)
                body = resp.text or ""
                sa_final = resp.headers.get("sa-final-url") or resp.headers.get("x-final-url") or ""
                if resp.status_code == 200:
                    _real_step = max(step_cost, _safe_estimate_sapi_credits(params, resp_headers=resp.headers))
                    total_billed_cr += _real_step

                # If target_url was still a short link and body/header revealed the real PDP URL, normalize & re-fetch!
                if _is_short_link(target_url):
                    cand = _normalize_store_url(sa_final, platform) if sa_final else ""
                    if not cand or _is_short_link(cand):
                        cand = _extract_redirect_url_from_html(body, platform)
                    if cand and not _is_short_link(cand) and detect_platform(cand):
                        target_url = cand
                        params["url"] = target_url
                        resp = await client.get("https://api.scraperapi.com", params=params, timeout=req_timeout)
                        body = resp.text or ""
                        sa_final = resp.headers.get("sa-final-url") or target_url
                        if resp.status_code == 200:
                            total_billed_cr += max(step_cost, _safe_estimate_sapi_credits(params, resp_headers=resp.headers))

                if resp.status_code == 401:
                    traces.append(f"{mode_name}:401")
                    _KEY_LAST_REMAINING[key] = 0
                    key_dead = True
                    break
                if resp.status_code == 403 and ("credit" in body.lower() or "exhausted" in body.lower() or "plan" in body.lower()):
                    traces.append(f"{mode_name}:403(plan)")
                    if "exhausted" in body.lower() or "credit" in body.lower():
                        _KEY_LAST_REMAINING[key] = 0
                        key_dead = True
                        break
                    continue

                if resp.status_code == 200 and not _is_blocked_html(platform, body) and _has_product_data(platform, body, target_url):
                    _prev_rem = _KEY_LAST_REMAINING.get(key)
                    _after_rem = None
                    _lim = 5000
                    _k_cnt = _KEY_RECONCILE_CTR.get(key, 0) + 1
                    _KEY_RECONCILE_CTR[key] = _k_cnt
                    if _prev_rem is None or (_k_cnt % 20 == 0) or _prev_rem < 100:
                        async def _bg_reconcile_key(_rk=key):
                            try:
                                _post = await asyncio.wait_for(check_scraperapi_key_detail(_rk), timeout=4.0)
                                if _post.get("ok"):
                                    _KEY_LAST_REMAINING[_rk] = int(_post["remaining"])
                            except Exception:
                                pass
                        try:
                            asyncio.create_task(_bg_reconcile_key())
                        except Exception:
                            pass
                        if _prev_rem is not None:
                            _after_rem = max(0, int(_prev_rem) - total_billed_cr)
                            _KEY_LAST_REMAINING[key] = _after_rem
                    else:
                        _after_rem = max(0, int(_prev_rem) - total_billed_cr)
                        _KEY_LAST_REMAINING[key] = _after_rem
                    _PLATFORM_BEST_MODE[platform] = (mode_name, time.time() + _FAST_LANE_TTL_SEC)
                    if _after_rem is not None:
                        cr_note = f"Key {masked} · -{total_billed_cr} cr · Left: {_after_rem:,}/{_lim:,}"
                    else:
                        if key in _KEY_LAST_REMAINING:
                            _KEY_LAST_REMAINING[key] = max(0, _KEY_LAST_REMAINING[key] - total_billed_cr)
                            cr_note = f"Key {masked} · -{total_billed_cr} cr · Left: {_KEY_LAST_REMAINING[key]:,}/5,000"
                        else:
                            cr_note = f"Key {masked} · -{total_billed_cr} cr ({mode_name})"
                    eff_u = _normalize_store_url(sa_final, platform) if (sa_final and detect_platform(sa_final)) else target_url
                    if platform == "myntra" and _myn_sess:
                        _m_sid_s = re.search(r"/(\d{5,12})(?:/buy/?|/?(?:\?|#|$))", eff_u)
                        if _m_sid_s:
                            _MYNTRA_STICKY_SESSIONS[_m_sid_s.group(1)] = (key, _myn_sess)
                    return body, eff_u, f"{mode_name}_{platform}", total_billed_cr, cr_note, ""

                traces.append(f"{mode_name}:{resp.status_code}({len(body)}B)")
                if resp.status_code == 404 and len(body) > 50000 and not _is_short_link(target_url):
                    break
            except Exception as exc:
                traces.append(f"{mode_name}:{type(exc).__name__}")

        if not key_dead:
            break

    return None, target_url, "failed", total_billed_cr, "", " | ".join(traces[-5:])


def _extract_json_ld_products(soup: BeautifulSoup) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for sc in soup.find_all("script", type="application/ld+json"):
        raw = sc.string or sc.get_text() or ""
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        items = obj if isinstance(obj, list) else [obj]
        for it in items:
            if not isinstance(it, dict):
                continue
            if "@graph" in it and isinstance(it["@graph"], list):
                items.extend([g for g in it["@graph"] if isinstance(g, dict)])
                continue
            t = str(it.get("@type") or "").lower()
            if "product" in t:
                out.append(it)
    return out


def _extract_balanced_json(text: str, marker: str) -> Optional[Dict[str, Any]]:
    """Extracts a JS-assigned JSON object cleanly using json.JSONDecoder().raw_decode."""
    idx = text.find(marker)
    if idx == -1:
        return None
    start = text.find("{", idx + len(marker))
    if start == -1:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(text, start)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass

    # Fallback balanced brace scanner
    depth = 0
    in_str = False
    esc = False
    for i in range(start, min(len(text), start + 900000)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start : i + 1])
                    except Exception:
                        return None
    return None


def _finalize_product(
    platform: str,
    sku: str,
    url: str,
    brand: str,
    title: str,
    mrp: int,
    current_price: int,
    image_url: str,
    sizes: List[Dict[str, Any]],
    coupons: List[Dict[str, Any]],
    color: str,
    colors: List[Dict[str, Any]],
    source: str,
    credits_used: int,
    credit_note: str,
    scraped_platform_fee: Optional[int] = None,
    scraped_delivery_fee: Optional[int] = None,
) -> Dict[str, Any]:
    if mrp <= 0 and current_price > 0:
        mrp = current_price
    if current_price <= 0 and mrp > 0:
        current_price = mrp
    if mrp < current_price:
        mrp = current_price
    disc = int(round(((mrp - current_price) / mrp) * 100)) if (mrp > 0 and current_price > 0 and mrp > current_price) else 0
    return {
        "sku": sku,
        "platform": platform,
        "url": url,
        "resolved_url": url,
        "visited_url": url,
        "brand": (brand or get_platform_meta(platform)["name"]).strip()[:180],
        "title": (title or f"{get_platform_meta(platform)['name']} Product").strip()[:450],
        "image_url": image_url or "",
        "mrp": mrp,
        "current_price": current_price,
        "discount_pct": disc,
        "coupons": coupons,
        "sizes": sizes,
        "color": color or "",
        "colors": colors,
        "source": source,
        "credits_used": credits_used,
        "credit_note": credit_note,
        "scraped_platform_fee": scraped_platform_fee,
        "scraped_delivery_fee": scraped_delivery_fee,
    }


# ==================== AMAZON INDIA PARSERS ====================
def parse_amazon_structured_json(
    data: Dict[str, Any],
    asin: str,
    credits_used: int = 0,
    credit_note: str = "",
) -> Optional[Dict[str, Any]]:
    title = _clean_html_text(str(data.get("name") or ""))
    brand = _clean_html_text(str(data.get("brand") or ""))
    brand = re.sub(r"^(?:Visit the\s+|Brand:\s*)", "", brand, flags=re.IGNORECASE)
    brand = re.sub(r"\s+Store$", "", brand, flags=re.IGNORECASE).strip()

    price = _parse_int(data.get("pricing"))
    mrp = _parse_int(data.get("list_price")) or price
    images = data.get("images") or []
    image_url = str(images[0]) if images else ""

    avail = str(data.get("availability_status") or "").lower()
    is_unavail = any(w in avail for w in ("currently unavailable", "out of stock", "temporarily out"))

    sizes: List[Dict[str, Any]] = []
    color = ""
    colors: List[Dict[str, Any]] = []
    seen_col_asins = set()
    asin_up = asin.upper()
    cur_in_stock = (not is_unavail and price > 0)

    cust = data.get("customization_options") or {}
    if isinstance(cust, dict):
        for k, opts in cust.items():
            kl = k.lower()
            if "size" in kl and isinstance(opts, list):
                for o in opts[:15]:
                    if isinstance(o, dict) and o.get("value"):
                        avail_flag = o.get("is_available")
                        sz_in = bool(avail_flag) if isinstance(avail_flag, bool) else True
                        sizes.append({"size": str(o["value"])[:14], "in_stock": sz_in})
            elif any(w in kl for w in ("color", "colour")) and isinstance(opts, list):
                for o in opts[:16]:
                    if not isinstance(o, dict):
                        continue
                    c_val = _clean_html_text(str(o.get("value") or o.get("name") or "")).strip()
                    c_asin = str(o.get("asin") or "").strip().upper()
                    o_url = str(o.get("url") or "").strip()
                    if not c_asin and o_url:
                        m_ca = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})", o_url, re.IGNORECASE)
                        if m_ca:
                            c_asin = m_ca.group(1).upper()
                    is_sel = bool(o.get("is_selected")) or (c_asin == asin_up)
                    if is_sel and c_val and not color:
                        color = c_val[:40]
                    if not c_asin and is_sel:
                        c_asin = asin_up
                    if not c_asin or c_asin in seen_col_asins:
                        continue
                    seen_col_asins.add(c_asin)
                    c_in_stock: Optional[bool] = None
                    if isinstance(o.get("is_available"), bool):
                        c_in_stock = o["is_available"]
                    elif is_sel:
                        c_in_stock = cur_in_stock
                    elif _parse_int(o.get("price")) > 0:
                        c_in_stock = True
                    colors.append({
                        "sku": f"amz_{c_asin}",
                        "color": (c_val or c_asin)[:40],
                        "url": f"https://www.amazon.in/dp/{c_asin}",
                        "in_stock": c_in_stock,
                        "selected": is_sel,
                    })

    if not color:
        pinfo = data.get("product_information") or {}
        if isinstance(pinfo, dict):
            for pk in ("Colour", "Color", "colour", "color"):
                if pinfo.get(pk):
                    color = _clean_html_text(str(pinfo[pk]))[:40]
                    break
    if colors and asin_up not in seen_col_asins:
        colors.insert(0, {
            "sku": f"amz_{asin_up}",
            "color": (color or "Current")[:40],
            "url": f"https://www.amazon.in/dp/{asin_up}",
            "in_stock": cur_in_stock,
            "selected": True,
        })

    if not sizes:
        sizes = [{"size": "One Size", "in_stock": cur_in_stock}]

    if not title and price <= 0:
        return None

    return _finalize_product(
        platform="amazon",
        sku=f"amz_{asin_up}",
        url=f"https://www.amazon.in/dp/{asin_up}",
        brand=brand or (title.split()[0] if title else "Amazon"),
        title=title,
        mrp=mrp,
        current_price=price,
        image_url=image_url,
        sizes=sizes,
        coupons=[],
        color=color,
        colors=colors[:16],
        source="scraperapi_amazon_structured",
        credits_used=credits_used,
        credit_note=credit_note,
    )



_KNOWN_MYNTRA_COUPON_RULES: Dict[str, Dict[str, Any]] = {
    "MYNTRA100": {"flat_discount": 100, "min_purchase": 599, "description": "Flat ₹100 off on orders above ₹599"},
    "MYNTRA200": {"flat_discount": 200, "min_purchase": 999, "description": "Flat ₹200 off on minimum purchase of ₹999"},
    "MYNTRA300": {"flat_discount": 300, "min_purchase": 1499, "description": "Flat ₹300 off on minimum purchase of ₹1,499"},
    "MYNTRA400": {"flat_discount": 400, "min_purchase": 1999, "description": "Flat ₹400 off on minimum purchase of ₹1,999"},
    "MYNTRA500": {"flat_discount": 500, "min_purchase": 2499, "description": "Flat ₹500 off on minimum purchase of ₹2,499"},
    "NEW200": {"flat_discount": 200, "min_purchase": 999, "description": "Flat ₹200 off for new users on min ₹999"},
    "NEW300": {"flat_discount": 300, "min_purchase": 1499, "description": "Flat ₹300 off for new users on min ₹1,499"},
    "FIRSTBUY": {"flat_discount": 200, "min_purchase": 999, "description": "Flat ₹200 off on first order (min ₹999)"},
    "INSIDER10": {"percent_discount": 10, "max_discount": 300, "min_purchase": 999, "description": "Extra 10% off (up to ₹300) for Myntra Insiders on min ₹999"},
}

_BANK_PATTERNS = [
    ("FLIPKART AXIS", r"flipkart\s*axis\s*bank"),
    ("AMZ PAY ICICI", r"amazon\s*pay\s*icici"),
    ("HDFC CARD", r"hdfc\s*bank"),
    ("ICICI CARD", r"icici\s*bank"),
    ("SBI CARD", r"\bsbi\b|state\s*bank\s*of\s*india"),
    ("AXIS CARD", r"axis\s*bank"),
    ("KOTAK CARD", r"kotak\s*(?:mahindra\s*)?bank"),
    ("BOB CARD", r"bank\s*of\s*baroda|\bbob\b\s*card"),
    ("IDFC CARD", r"idfc\s*first"),
    ("INDUSIND CARD", r"indusind\s*bank"),
    ("YES BANK", r"yes\s*bank"),
    ("UPI OFFER", r"\bupi\b\s*(?:transaction|payment|instant|offer)"),
]


def _extract_bank_card_offers(raw_text: str, price: int, platform: str = "") -> List[Dict[str, Any]]:
    """Extracts structured Bank / Credit & Debit Card Instant Discounts from Flipkart & Amazon PDP text."""
    if not raw_text or price <= 0:
        return []
    offers: List[Dict[str, Any]] = []
    seen_codes = set()
    # Split into offer-sized segments
    chunks = re.split(r"(?:Bank Offer|Partner Offer|Instant Bank Discount|No Cost EMI|T&C|•|\n|\|)", raw_text, flags=re.IGNORECASE)
    for ch in chunks:
        seg = _clean_html_text(ch)
        if len(seg) < 15 or len(seg) > 260:
            continue
        low = seg.lower()
        if not any(w in low for w in ("bank", "card", "cashback", "instant discount", "upi", "axis", "hdfc", "icici", "sbi", "kotak")):
            continue
        pct_m = re.search(r"(\d{1,2})\s*%\s*(?:instant\s*discount|off|cashback|back|discount)", seg, re.IGNORECASE)
        flat_m = re.search(r"(?:flat|save|get|instant\s*discount\s*of)\s*(?:₹|Rs\.?|INR)\s*([1-9][0-9,]{1,4})", seg, re.IGNORECASE)
        if not pct_m and not flat_m:
            continue
        bank_code = ""
        for lbl, pat in _BANK_PATTERNS:
            if re.search(pat, seg, re.IGNORECASE):
                bank_code = lbl
                break
        if not bank_code:
            bank_code = "CARD OFFER"
        # Keep best offer per bank (replace weaker earlier match if new one saves more)
        max_m = re.search(r"(?:up\s*to|upto|max(?:imum)?)\s*(?:₹|Rs\.?|INR)\s*([1-9][0-9,]{1,5})", seg, re.IGNORECASE)
        min_m = re.search(r"(?:min(?:imum)?\s*(?:order|purchase|txn|transaction|cart)?(?:\s*value)?(?:\s*of)?|orders?\s*(?:above|of))\s*(?:₹|Rs\.?|INR)\s*([1-9][0-9,]{2,5})", seg, re.IGNORECASE)
        max_d = _parse_int(max_m.group(1)) if max_m else 0
        min_p = _parse_int(min_m.group(1)) if min_m else 0
        entry: Dict[str, Any] = {
            "code": bank_code,
            "description": seg[:140],
            "min_purchase": min_p,
            "is_bank_offer": True,
        }
        if pct_m:
            pct = int(pct_m.group(1))
            if 1 <= pct <= 50:
                entry["percent_discount"] = pct
                if max_d > 0:
                    entry["max_discount"] = max_d
                    entry["max_saving"] = max_d
        elif flat_m:
            amt = _parse_int(flat_m.group(1))
            if 0 < amt < int(price * 0.6):
                entry["flat_discount"] = amt
                entry["max_saving"] = amt
        if entry.get("percent_discount") or entry.get("flat_discount"):
            seen_codes.add(bank_code)
            offers.append(entry)
            if len(offers) >= 6:
                break
    return offers


def _extract_color_from_specs_or_title(soup, title: str = "") -> str:
    """Fallback colour extractor from Flipkart/Amazon specification tables or title parentheses."""
    try:
        for tr in soup.find_all(["tr", "li"]):
            cells = tr.find_all(["td", "th", "span"])
            if len(cells) >= 2:
                k = _clean_html_text(cells[0].get_text(" ", strip=True)).lower().rstrip(":")
                if k in ("color", "colour", "base colour", "primary colour", "shade"):
                    val = _clean_html_text(cells[1].get_text(" ", strip=True))
                    if val and 2 <= len(val) <= 35 and val.lower() not in ("na", "n/a", "none", "multicolor"):
                        return val
    except Exception:
        pass
    # Common colour token in title parentheses e.g. "(Black)" or "(Red, For PC, iOS, Android)"
    _COL_WORD_RE = re.compile(
        r"\b(?:Black|White|Blue|Red|Green|Grey|Gray|Silver|Gold|Pink|Yellow|Orange|Purple|Brown|Beige|Navy|Olive|Maroon|Teal|Carbon|Graphite|Midnight|Cosmic|Cyan|Violet|Cream|Ivory|Khaki|Charcoal|Rose|Coral|Mint|Space|Starlight|Titanium|Phantom)\b",
        re.IGNORECASE,
    )
    for m_par in re.finditer(r"\(([^()]{2,120})\)", title or ""):
        inner = _clean_html_text(m_par.group(1))
        first_tok = inner.split(",")[0].strip()
        if first_tok and 2 <= len(first_tok) <= 32 and _COL_WORD_RE.search(first_tok):
            return first_tok[:35]
        if 2 <= len(inner) <= 32 and _COL_WORD_RE.search(inner):
            return inner[:35]
    return ""


def _extract_myntra_coupons_from_json(payload: Any, selling_price: int) -> List[Dict[str, Any]]:
    """Recursively extracts real Myntra coupon objects from gateway JSON (excluding SERVICEONPDP & bank/card offers)."""
    found: List[Dict[str, Any]] = []
    seen: set = set()
    _FAKE_PREF = ("SERVICE", "INTERNAL", "TEST", "DEFAULT", "DUMMY", "SAMPLE", "SYSTEM", "DEBUG", "BANK_")
    _FAKE_EXACT = {"SERVICEONPDP", "NULL", "NONE", "OFFER", "COUPON", "CODE", "MYNTRA_OFFER", "BANK_OFFER"}
    _BANK_WORDS = ("credit card", "debit card", "kotak bank", "hdfc bank", "icici bank", "sbi card", "axis bank", "instant bank discount", "emi offer")

    def _walk(node: Any, depth: int = 0) -> None:
        if depth > 9 or node is None:
            return
        if isinstance(node, list):
            for x in node[:30]:
                _walk(x, depth + 1)
            return
        if not isinstance(node, dict):
            return
        raw_cc = str(
            node.get("couponCode")
            or node.get("coupon_code")
            or node.get("code")
            or ""
        ).strip().upper()
        if raw_cc and 4 <= len(raw_cc) <= 24 and re.fullmatch(r"[A-Z0-9_-]+", raw_cc):
            if raw_cc not in _FAKE_EXACT and not any(raw_cc.startswith(p) for p in _FAKE_PREF):
                desc = _clean_html_text(
                    " ".join(
                        str(node.get(k) or "").strip()
                        for k in ("title", "description", "subtitle", "message", "offerText", "couponDescriptionText")
                        if isinstance(node.get(k), str) and node.get(k).strip()
                    )
                )
                dl = desc.lower()
                is_bank = bool(node.get("isBankOffer") or node.get("bankOffer")) or any(w in dl for w in _BANK_WORDS)
                if not is_bank and raw_cc not in seen:
                    min_p = _parse_int(
                        node.get("minOrderValue")
                        or node.get("minimumOrder")
                        or node.get("minPurchase")
                        or node.get("minCartValue")
                        or node.get("minOrder")
                    )
                    sav = _parse_int(
                        node.get("couponDiscount")
                        or node.get("discountAmount")
                        or node.get("discount")
                        or node.get("maxDiscount")
                        or node.get("saving")
                        or node.get("savings")
                    )
                    bp = _parse_int(
                        node.get("bestPrice")
                        or node.get("best_price")
                        or node.get("discountedPrice")
                        or node.get("effectivePrice")
                    )
                    if sav <= 0 and desc:
                        m_fd = re.search(r"(?:rs\.?|₹)\s*([1-9][0-9,]{1,4})\s*off", desc, re.IGNORECASE)
                        if m_fd:
                            sav = _parse_int(m_fd.group(1))
                    if min_p <= 0 and desc:
                        m_mo = re.search(r"(?:above|min(?:imum)?\s*(?:order|purchase)?(?:\s*of)?)\s*(?:rs\.?|₹)\s*([1-9][0-9,]{1,5})", desc, re.IGNORECASE)
                        if m_mo:
                            min_p = _parse_int(m_mo.group(1))
                    if sav <= 0 and 0 < bp < selling_price:
                        sav = selling_price - bp
                    elig = node.get("applicable")
                    if elig is None:
                        elig = (min_p <= 0 or selling_price >= min_p) and sav > 0
                    elig_b = bool(elig)
                    shortfall = max(0, min_p - selling_price) if (not elig_b and min_p > selling_price) else 0
                    if not desc:
                        if sav > 0 and min_p > 0:
                            desc = f"Flat ₹{sav:,} off on orders above ₹{min_p:,}"
                        elif sav > 0:
                            desc = f"Flat ₹{sav:,} off at checkout"
                        else:
                            desc = f"Myntra coupon {raw_cc}"
                    seen.add(raw_cc)
                    found.append({
                        "code": raw_cc,
                        "description": desc[:150],
                        "flat_discount": sav if 0 < sav < selling_price else 0,
                        "max_saving": sav if 0 < sav < selling_price else 0,
                        "best_price": bp if 0 < bp < selling_price else 0,
                        "min_purchase": min_p if min_p > 0 else 0,
                        "cart_verified": True,
                        "cart_eligible": elig_b,
                        "cart_savings": sav if (elig_b and 0 < sav < selling_price) else 0,
                        "cart_shortfall": shortfall,
                    })
        for k, v in node.items():
            if str(k).lower() in ("bankoffers", "bank_offers", "cardoffers", "emioffers"):
                continue
            if isinstance(v, (dict, list)):
                _walk(v, depth + 1)

    _walk(payload)
    return found


def _extract_myntra_megadeal_from_html(html_text: str, selling_price: int) -> List[Dict[str, Any]]:
    """Extracts real coupons from rendered Myntra Mega Deal / Best Price DOM text."""
    out: List[Dict[str, Any]] = []
    seen: set = set()
    if not html_text:
        return out
    vis = _clean_html_text(BeautifulSoup(html_text, "html.parser").get_text(" ", strip=True))
    patterns = [
        re.compile(
            r"Coupon\s+([A-Z0-9]{4,22})\s*(?:₹|Rs\.?)\s*([1-9][0-9,]{1,4})\s*off(?:[^₹\n]{0,65}?(?:above|min(?:imum)?\s*(?:order|purchase)?(?:\s*of)?)\s*(?:₹|Rs\.?)\s*([1-9][0-9,]{1,5}))?",
            re.IGNORECASE,
        ),
        re.compile(
            r"Coupon\s*Discount\s*[:\-]?\s*(?:₹|Rs\.?)\s*([1-9][0-9,]{1,4})\s*off.{0,90}?Coupon\s*code\s*[:\-]?\s*([A-Z0-9]{4,22})",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?:Use\s*code|Coupon\s*code)\s*[:\-]?\s*([A-Z0-9]{4,22}).{0,70}?(?:₹|Rs\.?)\s*([1-9][0-9,]{1,4})\s*off(?:.{0,65}?(?:above|min(?:imum)?\s*(?:order|purchase)?(?:\s*of)?)\s*(?:₹|Rs\.?)\s*([1-9][0-9,]{1,5}))?",
            re.IGNORECASE,
        ),
    ]
    _FAKE = {"SERVICEONPDP", "CODE", "OFFER", "DISCOUNT", "APPLICABLE", "AVAILABLE", "COUPON", "NONE", "NULL"}
    for idx, pat in enumerate(patterns):
        for m in pat.finditer(vis):
            if idx == 1:
                amt = _parse_int(m.group(1))
                code = m.group(2).upper()
                min_o = 0
            else:
                code = m.group(1).upper()
                amt = _parse_int(m.group(2))
                min_o = _parse_int(m.group(3)) if (len(m.groups()) >= 3 and m.group(3)) else 0
            if not code or code in _FAKE or code.startswith(("SERVICE", "INTERNAL", "TEST", "BANK_")) or code in seen:
                continue
            if amt <= 0 or amt >= selling_price:
                continue
            seen.add(code)
            desc = f"Flat ₹{amt:,} off" + (f" on orders above ₹{min_o:,}" if min_o > 0 else "")
            elig_b = (min_o <= 0 or selling_price >= min_o)
            out.append({
                "code": code,
                "description": desc,
                "flat_discount": amt,
                "max_saving": amt,
                "best_price": max(0, selling_price - amt),
                "min_purchase": min_o,
                "cart_verified": True,
                "cart_eligible": elig_b,
                "cart_savings": amt if elig_b else 0,
                "cart_shortfall": max(0, min_o - selling_price) if not elig_b else 0,
            })
    return out


async def verify_myntra_cart_coupons(
    style_id: str,
    selling_price: int,
    existing_coupons: List[Dict[str, Any]],
    proxies: Optional[List[str]] = None,
    scraperapi_keys: Optional[List[str]] = None,
    has_service_on_pdp: bool = False,
) -> Tuple[List[Dict[str, Any]], int, str]:
    """
    3-Stage Myntra Live Coupon Engine (excludes bank/card & SERVICEONPDP):
    Stage 1: Direct Myntra gateway JSON with session cookie warm-up (0 cr)
    Stage 2: ScraperAPI Premium JSON gateway (/best-price & /offers) when direct is blocked
    Stage 3: Mobile rendered Mega-Deal DOM fallback ONLY when SERVICEONPDP was flagged and Stages 1-2 returned 0
    """
    _BANK_KW = ("credit card", "debit card", "kotak bank", "hdfc bank", "icici bank", "sbi card", "axis bank", "rbl bank", "idfc", "indusind", "yes bank", "bob card", "hsbc", "citi", "amex", "rupay", "paytm", "phonepe", "cred", "mobikwik", "emi offer", "instant bank discount")
    _FAKE_PREF_V = ("SERVICE", "INTERNAL", "TEST", "DEFAULT", "DUMMY", "BANK_", "HDFC", "ICICI", "SBI", "AXIS", "KOTAK", "RBL", "IDFC")
    _FAKE_EX_V = {"SERVICEONPDP", "BANK_OFFER", "MYNTRA_OFFER", "NULL", "NONE", "OFFER", "COUPON", "CODE"}
    merged: List[Dict[str, Any]] = []
    for _ec in (existing_coupons or []):
        _ecc = str(_ec.get("code") or "").strip().upper()
        _edl = str(_ec.get("description") or "").lower()
        if not _ecc or _ecc in _FAKE_EX_V or _ecc.startswith(_FAKE_PREF_V) or _ec.get("is_bank_offer") or any(w in _edl for w in _BANK_KW):
            continue
        merged.append(dict(_ec))
    by_code: Dict[str, Dict[str, Any]] = {str(c.get("code") or "").upper(): c for c in merged if c.get("code")}
    extra_cr = 0
    extra_key = ""

    def _merge_entries(entries: List[Dict[str, Any]]) -> int:
        added = 0
        for entry in entries:
            cc = str(entry.get("code") or "").upper()
            if not cc:
                continue
            if cc in by_code:
                by_code[cc].update({k: v for k, v in entry.items() if v or k in ("cart_verified", "cart_eligible")})
            else:
                by_code[cc] = entry
                merged.append(entry)
                added += 1
        return added

    if style_id and str(style_id).isdigit() and selling_price > 0:
        gw_urls = [
            f"https://www.myntra.com/gateway/v2/product/{style_id}/best-price",
            f"https://www.myntra.com/gateway/v2/product/{style_id}/offers",
            f"https://www.myntra.com/gateway/v4/product/{style_id}",
        ]
        gw_headers = {
            "User-Agent": _BROWSER_HEADERS["User-Agent"],
            "Accept": "application/json, text/plain, */*",
            "Referer": f"https://www.myntra.com/{style_id}/buy",
            "X-Requested-With": "XMLHttpRequest",
            "x-meta-app": "channel=web",
            "x-myntraweb": "Yes",
        }

        # Fast 2.0s parallel direct gateway coupon check (0 credits; no 60s blocking render!)
        try:
            async with httpx.AsyncClient(headers=gw_headers, follow_redirects=True, timeout=2.0) as sess:
                async def _try_gw(gu: str):
                    try:
                        r_g = await sess.get(gu, timeout=2.0)
                        if r_g.status_code == 200 and r_g.text.strip().startswith(("{", "[")):
                            return _extract_myntra_coupons_from_json(r_g.json(), selling_price)
                    except Exception:
                        return []
                    return []
                gw_results = await asyncio.gather(*(_try_gw(gu) for gu in gw_urls[:2]), return_exceptions=True)
                for res_g in gw_results:
                    if isinstance(res_g, list) and res_g:
                        _merge_entries(res_g)
        except Exception:
            pass

    for c in merged:
        cc = str(c.get("code") or "").upper()
        rule = _KNOWN_MYNTRA_COUPON_RULES.get(cc)
        if rule:
            if not _parse_int(c.get("min_purchase")) and rule.get("min_purchase"):
                c["min_purchase"] = rule["min_purchase"]
            if not _parse_int(c.get("flat_discount")) and rule.get("flat_discount"):
                c["flat_discount"] = rule["flat_discount"]
            if not _parse_int(c.get("percent_discount")) and rule.get("percent_discount"):
                c["percent_discount"] = rule["percent_discount"]
            if not _parse_int(c.get("max_discount")) and rule.get("max_discount"):
                c["max_discount"] = rule["max_discount"]
            if len(str(c.get("description") or "")) < 18:
                c["description"] = rule["description"]
        if len(str(c.get("description") or "")) < 10:
            fd = _parse_int(c.get("flat_discount") or c.get("max_saving"))
            mp = _parse_int(c.get("min_purchase"))
            if fd > 0 and mp > 0:
                c["description"] = f"Save ₹{fd:,} on orders above ₹{mp:,}"
            elif fd > 0:
                c["description"] = f"Save ₹{fd:,} at Myntra checkout"
            elif mp > 0:
                c["description"] = f"Applicable on orders above ₹{mp:,}"

    clean_out = []
    for c in merged:
        cc = str(c.get("code") or "").strip().upper()
        dl = str(c.get("description") or "").lower()
        if not cc or cc.startswith(("SERVICE", "INTERNAL", "TEST", "BANK_")) or cc in ("SERVICEONPDP", "BANK_OFFER", "MYNTRA_OFFER"):
            continue
        if c.get("is_bank_offer") or any(w in dl for w in ("credit card", "debit card", "kotak bank", "hdfc bank", "icici bank", "sbi card", "axis bank")):
            continue
        clean_out.append(c)
    return clean_out, extra_cr, extra_key

def parse_amazon_html(html_text: str, url: str, source: str = "amazon", credits_used: int = 0, credit_note: str = "") -> Optional[Dict[str, Any]]:
    soup = BeautifulSoup(html_text, "html.parser")
    m_asin = re.search(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})", url, re.IGNORECASE)
    if not m_asin:
        m_asin = re.search(r'"asin"\s*:\s*"([A-Z0-9]{10})"', html_text)
    asin = (m_asin.group(1).upper() if m_asin else hashlib.md5(url.encode()).hexdigest()[:10].upper())
    canon_url = f"https://www.amazon.in/dp/{asin}"

    title_el = soup.select_one("#productTitle") or soup.select_one("h1#title")
    title = _clean_html_text(title_el.get_text(" ", strip=True)) if title_el else ""

    brand_el = soup.select_one("#bylineInfo")
    brand = ""
    if brand_el:
        brand = _clean_html_text(brand_el.get_text(" ", strip=True))
        brand = re.sub(r"^(?:Visit the\s+|Brand:\s*)", "", brand, flags=re.IGNORECASE)
        brand = re.sub(r"\s+Store$", "", brand, flags=re.IGNORECASE).strip()

    price = 0
    for sel in (
        "#corePriceDisplay_desktop_feature_div .priceToPay .a-price-whole",
        "#corePrice_feature_div .a-price .a-price-whole",
        "#priceblock_dealprice",
        "#priceblock_ourprice",
        ".a-price.priceToPay .a-offscreen",
        ".a-price .a-price-whole",
    ):
        el = soup.select_one(sel)
        if el:
            val = _parse_int(el.get_text(" ", strip=True))
            if val > 0:
                price = val
                break

    mrp = 0
    for sel in (
        "#corePriceDisplay_desktop_feature_div .basisPrice .a-offscreen",
        ".basisPrice .a-text-price .a-offscreen",
        ".a-text-price[data-a-strike='true'] .a-offscreen",
        "#priceblock_listprice",
    ):
        el = soup.select_one(sel)
        if el:
            val = _parse_int(el.get_text(" ", strip=True))
            if val > 0:
                mrp = val
                break

    for prod in _extract_json_ld_products(soup):
        if not title and prod.get("name"):
            title = _clean_html_text(str(prod["name"]))
        if not brand and prod.get("brand"):
            b = prod["brand"]
            brand = str(b.get("name") if isinstance(b, dict) else b).strip()
        offers = prod.get("offers")
        if isinstance(offers, list) and offers:
            offers = offers[0]
        if isinstance(offers, dict) and price <= 0:
            price = _parse_int(offers.get("price"))

    if not title and price <= 0:
        return None

    image_url = ""
    img_el = soup.select_one("#landingImage") or soup.select_one("#imgBlkFront")
    if img_el:
        image_url = img_el.get("data-old-hires") or ""
        if not image_url:
            dyn = img_el.get("data-a-dynamic-image") or ""
            m_i = re.search(r'"(https://m\.media-amazon\.com/images/I/[^"]+)"', dyn)
            image_url = m_i.group(1) if m_i else (img_el.get("src") or "")

    avail_el = soup.select_one("#availability")
    avail_txt = _clean_html_text(avail_el.get_text(" ", strip=True)).lower() if avail_el else ""
    is_unavail = any(w in avail_txt for w in ("currently unavailable", "out of stock", "temporarily out of stock"))

    sizes: List[Dict[str, Any]] = []
    for opt in soup.select("#native_dropdown_selected_size_name option"):
        txt = _clean_html_text(opt.get_text(" ", strip=True))
        if not txt or txt.lower() in ("select", "select size"):
            continue
        cls = " ".join(opt.get("class") or []).lower()
        in_st = ("dropdownunavailable" not in cls) and ("unavailable" not in txt.lower())
        sizes.append({"size": txt[:14], "in_stock": in_st})

    if not sizes:
        _seen_amz_sz = set()
        for li in soup.select("#variation_size_name li"):
            txt = _clean_html_text(li.get_text(" ", strip=True))
            if not txt:
                continue
            # Clean Amazon price noise appended inside swatch button (e.g. "100 g ₹73.00")
            txt = re.sub(r"\s*(?:₹|Rs\.?)\s*[0-9,]+(?:\.\d+)?.*$", "", txt).strip()
            if not txt or len(txt) > 32:
                continue
            k_sz = txt.upper()
            if k_sz in _seen_amz_sz:
                continue
            _seen_amz_sz.add(k_sz)
            cls = " ".join(li.get("class") or []).lower()
            sizes.append({"size": txt[:28], "in_stock": "swatchunavailable" not in cls})

    if not sizes:
        sizes = [{"size": "One Size", "in_stock": not is_unavail and price > 0}]

    coupons: List[Dict[str, Any]] = []
    cpn_el = soup.select_one("#couponBadgeRegularVpc") or soup.select_one("[id*='coupon']")
    if cpn_el:
        ctxt = _clean_html_text(cpn_el.get_text(" ", strip=True))
        m_pct = re.search(r"(\d+)\s*%\s*coupon", ctxt, re.IGNORECASE)
        m_rs = re.search(r"(?:₹|Rs\.?)\s*([0-9,]+)\s*coupon", ctxt, re.IGNORECASE)
        if m_rs:
            amt = _parse_int(m_rs.group(1))
            if amt > 0:
                coupons.append({"code": "AMZCOUPON", "description": f"Flat Rs {amt} off", "flat_discount": amt})
        elif m_pct:
            pct = int(m_pct.group(1))
            if 0 < pct <= 90:
                coupons.append({"code": f"SAVE{pct}", "description": f"Extra {pct}% off", "percent_discount": pct})

    color_el = (
        soup.select_one("#variation_color_name .selection")
        or soup.select_one("#inline-twister-expanded-dimension-text-color_name")
    )
    # Extract Amazon Bank & Card Instant Discounts (HDFC/ICICI/SBI/Axis/Amazon Pay ICICI)
    amz_offer_txt = ""
    for sel in ("#itembox-InstantBankDiscount", "#vsx-offers-desktop-lv", "#sopp_feature_div", "#applicable_promotion_list_sec"):
        el_o = soup.select_one(sel)
        if el_o:
            amz_offer_txt += " | " + el_o.get_text(" ", strip=True)
    if not amz_offer_txt:
        amz_offer_txt = soup.get_text(" ", strip=True)[:18000]
    for bo in _extract_bank_card_offers(amz_offer_txt, price, platform="amazon"):
        if not any(str(c.get("code") or "").upper() == bo["code"] for c in coupons):
            coupons.append(bo)

    color = _clean_html_text(color_el.get_text(" ", strip=True)) if color_el else ""
    if not color:
        color = _extract_color_from_specs_or_title(soup, title)
    cur_in_stock = (not is_unavail) and (any(s.get("in_stock") for s in sizes) if sizes else (price > 0))

    colors: List[Dict[str, Any]] = []
    seen_col_asins = set()

    def _add_amz_col(c_asin: str, c_name: str, c_in_stock: Optional[bool]):
        nonlocal color
        ca = (c_asin or "").strip().upper()
        if not ca or len(ca) != 10 or ca in seen_col_asins:
            return
        seen_col_asins.add(ca)
        cn = re.sub(r"^click to select\s+", "", _clean_html_text(c_name or ""), flags=re.IGNORECASE).strip()
        is_sel = (ca == asin)
        if is_sel and cn and not color:
            color = cn[:40]
        colors.append({
            "sku": f"amz_{ca}",
            "color": (cn or ca)[:40],
            "url": f"https://www.amazon.in/dp/{ca}",
            "in_stock": (cur_in_stock if is_sel else c_in_stock),
            "selected": is_sel,
        })

    for li in soup.select("#variation_color_name li, #inline-twister-row-color_name li, li[id^='color_name_']"):
        c_asin = (li.get("data-defaultasin") or li.get("data-asin") or "").strip().upper()
        dp_url = str(li.get("data-dp-url") or "")
        if not c_asin and dp_url:
            m_ca = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})", dp_url, re.IGNORECASE)
            if m_ca:
                c_asin = m_ca.group(1).upper()
        if not c_asin:
            a_el = li.find("a", href=True)
            if a_el:
                m_ca = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})", str(a_el["href"]), re.IGNORECASE)
                if m_ca:
                    c_asin = m_ca.group(1).upper()
        img_t = li.find("img")
        c_name = (
            (li.get("title") or "")
            or (img_t.get("alt") if img_t else "")
            or _clean_html_text(li.get_text(" ", strip=True))
        )
        cls = " ".join(li.get("class") or []).lower()
        c_stock: Optional[bool] = None
        if "swatchunavailable" in cls or "unavailable" in cls:
            c_stock = False
        elif "swatchavailable" in cls or "swatchselect" in cls:
            c_stock = True
        _add_amz_col(c_asin, c_name, c_stock)

    if len(colors) <= 1:
        m_cta = re.search(r'"colorToAsin"\s*:\s*(\{.*?\})', html_text)
        if m_cta:
            try:
                cta_obj = json.loads(m_cta.group(1))
                if isinstance(cta_obj, dict):
                    for cn, cv in cta_obj.items():
                        ca = cv.get("asin") if isinstance(cv, dict) else str(cv)
                        _add_amz_col(ca, str(cn), None)
            except Exception:
                pass

    if colors and asin not in seen_col_asins:
        colors.insert(0, {
            "sku": f"amz_{asin}",
            "color": (color or "Current")[:40],
            "url": canon_url,
            "in_stock": cur_in_stock,
            "selected": True,
        })

    return _finalize_product(
        platform="amazon",
        sku=f"amz_{asin}",
        url=canon_url,
        brand=brand or (title.split()[0] if title else "Amazon"),
        title=title,
        mrp=mrp,
        current_price=price,
        image_url=image_url,
        sizes=sizes,
        coupons=coupons,
        color=color,
        colors=colors[:16],
        source=source,
        credits_used=credits_used,
        credit_note=credit_note,
    )


# ==================== FLIPKART 5-LAYER PARSER (2026) ====================
def _extract_flipkart_psi(state_obj: Dict[str, Any]) -> Dict[str, Any]:
    """Extracts 2026 Flipkart pageContext.fdpEventTracking.events.psi product metadata."""
    try:
        # Walk common roots: pageDataV4.page.pageData.pageContext OR multiWidgetState.pageDataResponse.pageContext
        roots = [
            state_obj.get("pageDataV4", {}).get("page", {}).get("pageData", {}).get("pageContext"),
            state_obj.get("multiWidgetState", {}).get("pageDataResponse", {}).get("pageContext"),
            state_obj.get("pageContext"),
        ]
        for ctx in roots:
            if not isinstance(ctx, dict):
                continue
            psi = ctx.get("fdpEventTracking", {}).get("events", {}).get("psi")
            if isinstance(psi, dict):
                return {"ctx": ctx, "psi": psi}
            if ctx.get("titles") or ctx.get("pricing"):
                return {"ctx": ctx, "psi": {}}
    except Exception:
        pass
    return {}


def parse_flipkart_html(html_text: str, url: str, source: str = "flipkart", credits_used: int = 0, credit_note: str = "") -> Optional[Dict[str, Any]]:
    soup = BeautifulSoup(html_text, "html.parser")

    canon_el = soup.find("link", rel="canonical")
    canon_href = (canon_el.get("href") or "").strip() if canon_el else ""
    if canon_href and "flipkart.com" in canon_href.lower():
        eff_url = _normalize_store_url(canon_href, "flipkart")
    else:
        eff_url = _normalize_store_url(url, "flipkart")

    parsed = urlparse(eff_url)
    qs = parse_qs(parsed.query)
    pid = (qs.get("pid") or [""])[0]
    if not pid:
        m_pid = re.search(r'"(?:pid|productId)"\s*:\s*"([A-Z0-9]{10,24})"', html_text)
        if m_pid:
            pid = m_pid.group(1)
    if not pid:
        m_itm = re.search(r"/p/(itm[a-zA-Z0-9]+)", eff_url)
        pid = m_itm.group(1) if m_itm else hashlib.md5(eff_url.encode()).hexdigest()[:12]

    title = ""
    brand = ""
    price = 0
    mrp = 0
    image_url = ""
    is_oos = False
    sizes: List[Dict[str, Any]] = []
    coupons: List[Dict[str, Any]] = []

    # Layer 1: JSON-LD Product schema
    for prod in _extract_json_ld_products(soup):
        if prod.get("name"):
            title = _clean_html_text(str(prod["name"]))
        if prod.get("brand"):
            b = prod["brand"]
            brand = str(b.get("name") if isinstance(b, dict) else b).strip()
        img = prod.get("image")
        if isinstance(img, list) and img:
            image_url = str(img[0])
        elif isinstance(img, str):
            image_url = img
        offers = prod.get("offers")
        if isinstance(offers, list) and offers:
            offers = offers[0]
        if isinstance(offers, dict):
            price = _parse_int(offers.get("price"))
            avail = str(offers.get("availability") or "").lower()
            if "outofstock" in avail or "soldout" in avail:
                is_oos = True

    # Layer 2: 2026 window.__INITIAL_STATE__ (structured psi/pageContext + deep fallback)
    state_obj = _extract_balanced_json(html_text, "window.__INITIAL_STATE__ =")
    if isinstance(state_obj, dict):
        fk_ctx = _extract_flipkart_psi(state_obj)
        ctx = fk_ctx.get("ctx") or {}
        psi = fk_ctx.get("psi") or {}

        # Structured pageContext fields
        if isinstance(ctx, dict):
            titles = ctx.get("titles") or {}
            fk_subtitle = ""
            if isinstance(titles, dict):
                fk_subtitle = _clean_html_text(str(titles.get("subtitle") or titles.get("coSubtitle") or ""))
                if not title:
                    title = _clean_html_text(str(titles.get("title") or titles.get("newTitle") or ""))
            if not brand:
                brand = _clean_html_text(str(ctx.get("brand") or ""))
            pr_obj = ctx.get("pricing") or {}
            if isinstance(pr_obj, dict):
                if price <= 0:
                    fp = pr_obj.get("finalPrice") or pr_obj.get("sellingPrice") or {}
                    price = _parse_int(fp.get("value") if isinstance(fp, dict) else fp)
                if mrp <= 0:
                    mp = pr_obj.get("mrp") or {}
                    mrp = _parse_int(mp.get("value") if isinstance(mp, dict) else mp)
            if not image_url and ctx.get("imageUrl"):
                image_url = str(ctx["imageUrl"]).replace("{@width}", "832").replace("{@height}", "832").replace("{@quality}", "80")

        # Structured psi event fields
        if isinstance(psi, dict):
            p_pr = psi.get("pricing") or {}
            if isinstance(p_pr, dict):
                if price <= 0:
                    price = _parse_int(p_pr.get("finalPrice") or p_pr.get("sellingPrice"))
                if mrp <= 0:
                    mrp = _parse_int(p_pr.get("mrp"))
            p_st = str(psi.get("productStatus") or "").lower()
            if any(w in p_st for w in ("out_of_stock", "sold_out", "unavailable")):
                is_oos = True

        # Deep regex fallback over serialized __INITIAL_STATE__
        raw_st = json.dumps(state_obj)
        if price <= 0:
            for pat in (
                r'"finalPrice"\s*:\s*\{\s*"[^"]*"\s*:\s*[^,}]*,\s*"value"\s*:\s*(\d+)',
                r'"finalPrice"\s*:\s*\{\s*"value"\s*:\s*(\d+)',
                r'"finalPrice"\s*:\s*(\d+)',
                r'"sellingPrice"\s*:\s*(\d+)',
                r'"price"\s*:\s*\{\s*"decimalValue"\s*:\s*"(\d+)',
            ):
                m_fp = re.search(pat, raw_st)
                if m_fp:
                    price = int(m_fp.group(1))
                    break
        if mrp <= 0:
            for pat in (
                r'"mrp"\s*:\s*\{\s*"value"\s*:\s*(\d+)',
                r'"mrp"\s*:\s*(\d+)',
            ):
                m_mrp = re.search(pat, raw_st)
                if m_mrp:
                    mrp = int(m_mrp.group(1))
                    break
        if not title:
            m_t = re.search(r'"title"\s*:\s*"([^"]{8,180})"', raw_st)
            if m_t:
                title = _clean_html_text(m_t.group(1))
        if not brand:
            m_b = re.search(r'"brand"\s*:\s*"([^"]{2,60})"', raw_st)
            if m_b:
                brand = _clean_html_text(m_b.group(1))

    # Layer 3: OpenGraph / Meta tags
    if not title:
        og_t = soup.find("meta", property="og:title")
        if og_t and og_t.get("content"):
            title = re.sub(r"\s*[-|:]\s*Buy\s+.*$", "", str(og_t["content"]), flags=re.IGNORECASE).strip()
            title = re.sub(r"\s*\|\s*Flipkart.*$", "", title, flags=re.IGNORECASE).strip()
    if not image_url:
        og_i = soup.find("meta", property="og:image")
        if og_i and og_i.get("content"):
            image_url = str(og_i["content"]).strip()

    # Layer 4: HTML & Regex fallback
    if not title:
        h1 = soup.find("h1")
        if h1:
            title = _clean_html_text(h1.get_text(" ", strip=True))
    if price <= 0:
        for el in soup.find_all(["div", "span"], string=re.compile(r"^\s*₹\s*[0-9,]+\s*$")):
            val = _parse_int(el.get_text())
            if val > 0:
                price = val
                break
    if price <= 0:
        m_pr = re.search(r"₹\s*([1-9][0-9,]{1,7})", soup.get_text(" ", strip=True))
        if m_pr:
            price = _parse_int(m_pr.group(1))
    if mrp <= 0:
        for el in soup.find_all(["div", "span", "s"], string=re.compile(r"^\s*₹\s*[0-9,]+\s*$")):
            val = _parse_int(el.get_text())
            if val > price:
                mrp = val
                break
    if not image_url:
        m_img = re.search(r'https://rukminim\d+\.flixcart\.com/image/[^"\'\s]+', html_text)
        if m_img:
            image_url = m_img.group(0)

    page_txt = soup.get_text(" ", strip=True)
    page_txt_low = page_txt.lower()
    if any(w in page_txt_low for w in ("currently out of stock", "sold out", "this item is currently out of stock", "coming soon")):
        is_oos = True

    # Real Flipkart extra-off / coupon + Bank & Card Instant Discount extraction
    if price > 0:
        m_fk_cpn = re.search(
            r"(?:special\s*price|coupon|extra\s*discount)[^₹\n]{0,40}?(?:get\s*extra|flat|save)\s*(?:₹|Rs\.?)\s*([1-9][0-9,]{1,4})\s*off",
            page_txt,
            re.IGNORECASE,
        )
        if m_fk_cpn:
            amt = _parse_int(m_fk_cpn.group(1))
            if 0 < amt < int(price * 0.5):
                coupons.append({
                    "code": "FK_EXTRA",
                    "description": f"Extra ₹{amt:,} off on special price",
                    "flat_discount": amt,
                    "max_saving": amt,
                })
        for bo in _extract_bank_card_offers(page_txt, price, platform="flipkart"):
            if not any(str(c.get("code") or "").upper() == bo["code"] for c in coupons):
                coupons.append(bo)

    fk_color = ""
    fk_colors: List[Dict[str, Any]] = []
    fk_plat_fee: Optional[int] = None
    m_ppf = re.search(
        r"\+?\s*(?:₹|Rs\.?)\s*(\d{1,3})\s*(?:Protect\s*Promise\s*Fee|Secured\s*Packaging\s*Fee|Platform\s*Fee|Handling\s*Fee)",
        page_txt,
        re.IGNORECASE,
    )
    if m_ppf:
        _pf_v = _parse_int(m_ppf.group(1))
        if 0 < _pf_v <= 299:
            fk_plat_fee = _pf_v
    m_sel_c = re.search(
        r"Selected\s+Colou?r\s*:\s*([A-Za-z][A-Za-z0-9 /&+-]{1,28}?)(?:\s{2,}|$|\n|Out\s+of\s+stock)",
        page_txt,
        re.IGNORECASE,
    )
    if m_sel_c:
        fk_color = _clean_html_text(m_sel_c.group(1))[:35]
    seen_fk_pids = set()
    cur_in_stock = (not is_oos and price > 0)

    _SIZE_TOKEN_RE = re.compile(
        r"^(?:XXS|XS|S|M|L|XL|XXL|XXXL|[2-6]XL|FREE(?:\s*SIZE)?|ONE\s*SIZE|"
        r"(?:UK|US|EU|IND)?\s*\d{1,2}(?:\.\d)?|\d{2,3}\s*(?:CM|MM|ML|GM|G|KG|L|GB|TB|MB|INCH|W))$",
        re.IGNORECASE,
    )

    def _fk_pid_from_url(u: str) -> str:
        if not u:
            return ""
        pu = urlparse(u)
        q_pid = (parse_qs(pu.query).get("pid") or [""])[0]
        if q_pid:
            return q_pid
        m_i = re.search(r"/p/(itm[a-zA-Z0-9]+)", u)
        return m_i.group(1) if m_i else ""

    def _add_fk_col(c_pid: str, c_name: str, c_url: str, c_in_stock: Optional[bool], is_sel: bool = False):
        nonlocal fk_color
        full_u = (c_url or "").strip()
        if full_u.startswith("/"):
            full_u = "https://www.flipkart.com" + full_u
        full_u = _normalize_store_url(full_u, "flipkart") if full_u else ""
        cp = (c_pid or _fk_pid_from_url(full_u) or "").strip()
        if not cp and is_sel:
            cp = pid
        if not cp:
            return
        key = cp.upper()
        if key in seen_fk_pids:
            return
        seen_fk_pids.add(key)
        sel_flag = is_sel or (key == pid.upper())
        cn = _clean_color_label(c_name, href=full_u, fallback=(fk_color if sel_flag else ""))
        if sel_flag and cn and not fk_color:
            fk_color = cn[:40]
        if not full_u:
            full_u = eff_url if sel_flag else f"https://www.flipkart.com/product/p/itme?pid={cp}"
        fk_colors.append({
            "sku": f"fk_{cp[:40]}",
            "color": (cn or (fk_color if sel_flag else "") or f"Colour {len(fk_colors) + 1}")[:40],
            "url": full_u,
            "in_stock": (cur_in_stock if sel_flag else c_in_stock),
            "selected": sel_flag,
        })

    # Layer A: Extract colours from Flipkart window.__INITIAL_STATE__ swatchComponent / attributeOptions
    if isinstance(state_obj, dict):
        def _walk_fk_swatches(obj: Any, depth: int = 0) -> None:
            if depth > 22 or len(fk_colors) >= 16:
                return
            if isinstance(obj, dict):
                # Pattern 1: Flipkart native swatchComponent (attributes + attributeOptions + products)
                attrs = obj.get("attributes")
                attr_opts = obj.get("attributeOptions")
                prods_map = obj.get("products")
                if isinstance(attrs, list) and isinstance(attr_opts, list) and isinstance(prods_map, dict):
                    col_idx = -1
                    size_idx = -1
                    for i, a_item in enumerate(attrs):
                        if isinstance(a_item, dict):
                            aid = str(a_item.get("id") or a_item.get("text") or a_item.get("name") or "").lower()
                            if col_idx < 0 and ("color" in aid or "colour" in aid):
                                col_idx = i
                            elif size_idx < 0 and ("size" in aid or "waist" in aid or "uk/india" in aid):
                                size_idx = i
                    # Extract real Flipkart sizes (e.g., 6, 7, 8, 9, 10 / S, M, L, XL) for current colour
                    if 0 <= size_idx < len(attr_opts) and isinstance(attr_opts[size_idx], list):
                        cur_col_i = None
                        if col_idx >= 0:
                            for p_key, p_info in prods_map.items():
                                if str(p_key).upper() == pid.upper() and isinstance(p_info, dict):
                                    ai = p_info.get("attributeIndexes")
                                    if isinstance(ai, list) and col_idx < len(ai):
                                        cur_col_i = ai[col_idx]
                                        break
                        sz_avail_map: Dict[int, bool] = {}
                        for p_key, p_info in prods_map.items():
                            if not isinstance(p_info, dict):
                                continue
                            ai = p_info.get("attributeIndexes")
                            if not (isinstance(ai, list) and size_idx < len(ai)):
                                continue
                            if cur_col_i is not None and col_idx < len(ai) and ai[col_idx] != cur_col_i:
                                continue
                            s_i = ai[size_idx]
                            if not isinstance(s_i, int):
                                continue
                            av = p_info.get("available")
                            if av is None and "outOfStock" in p_info:
                                av = not bool(p_info.get("outOfStock"))
                            if av is None and p_info.get("productStatus"):
                                ps_l = str(p_info["productStatus"]).lower()
                                av = not any(w in ps_l for w in ("out_of_stock", "sold_out", "unavailable"))
                            is_av = bool(av) if isinstance(av, bool) else True
                            sz_avail_map[s_i] = sz_avail_map.get(s_i, False) or is_av
                        for s_i, opt in enumerate(attr_opts[size_idx]):
                            if not isinstance(opt, dict):
                                continue
                            sname = str(opt.get("value") or opt.get("text") or opt.get("name") or "").strip()
                            if not sname or len(sname) > 14:
                                continue
                            if any(s["size"].upper() == sname.upper() for s in sizes):
                                continue
                            opt_av = opt.get("available")
                            if opt_av is None and "outOfStock" in opt:
                                opt_av = not bool(opt.get("outOfStock"))
                            if s_i in sz_avail_map:
                                final_av = sz_avail_map[s_i]
                            elif isinstance(opt_av, bool):
                                final_av = opt_av
                            else:
                                final_av = bool(cur_in_stock)
                            sizes.append({"size": sname, "in_stock": final_av})
                    if 0 <= col_idx < len(attr_opts) and isinstance(attr_opts[col_idx], list):
                        col_vals = attr_opts[col_idx]
                        idx_to_prod: Dict[int, Tuple[str, Dict[str, Any]]] = {}
                        for p_key, p_info in prods_map.items():
                            if not isinstance(p_info, dict):
                                continue
                            a_idxs = p_info.get("attributeIndexes")
                            if isinstance(a_idxs, list) and col_idx < len(a_idxs):
                                c_i = a_idxs[col_idx]
                                if isinstance(c_i, int):
                                    # Prefer current PID or available product for that colour index
                                    if (c_i not in idx_to_prod) or (str(p_key).upper() == pid.upper()) or (p_info.get("available") is True):
                                        idx_to_prod[c_i] = (str(p_key), p_info)
                        for c_i, opt in enumerate(col_vals):
                            if isinstance(opt, str):
                                cname = opt.strip()
                            elif isinstance(opt, dict):
                                cname = str(opt.get("value") or opt.get("text") or opt.get("name") or opt.get("label") or "").strip()
                            else:
                                continue
                            if not cname:
                                continue
                            p_entry = idx_to_prod.get(c_i)
                            if p_entry:
                                p_key, p_info = p_entry
                                p_u = str(p_info.get("url") or (p_info.get("action") or {}).get("url") or "")
                                avail_v = p_info.get("available")
                                if avail_v is None and "outOfStock" in p_info:
                                    avail_v = not bool(p_info.get("outOfStock"))
                                if avail_v is None and p_info.get("productStatus"):
                                    ps_l = str(p_info["productStatus"]).lower()
                                    avail_v = not any(w in ps_l for w in ("out_of_stock", "sold_out", "unavailable"))
                                c_st = bool(avail_v) if isinstance(avail_v, bool) else None
                                _add_fk_col(p_key, cname, p_u, c_st, is_sel=(p_key.upper() == pid.upper()))
                # Pattern 2: Attribute dict with title/name == Color or Size and values/options list
                t_lbl = str(obj.get("title") or obj.get("name") or obj.get("attributeName") or "").lower()
                if ("size" in t_lbl) and isinstance(obj.get("values") or obj.get("options"), list):
                    for opt in (obj.get("values") or obj.get("options") or [])[:24]:
                        if not isinstance(opt, dict):
                            continue
                        sname = str(opt.get("value") or opt.get("text") or opt.get("name") or opt.get("label") or "").strip()
                        if not sname or len(sname) > 14 or any(s["size"].upper() == sname.upper() for s in sizes):
                            continue
                        av = opt.get("available")
                        if av is None and "outOfStock" in opt:
                            av = not bool(opt.get("outOfStock"))
                        sizes.append({"size": sname, "in_stock": bool(av) if isinstance(av, bool) else bool(cur_in_stock)})
                if t_lbl in ("color", "colour") and isinstance(obj.get("values") or obj.get("options"), list):
                    for opt in (obj.get("values") or obj.get("options") or [])[:16]:
                        if not isinstance(opt, dict):
                            continue
                        cname = str(opt.get("value") or opt.get("text") or opt.get("name") or opt.get("label") or "").strip()
                        o_url = str(opt.get("url") or (opt.get("action") or {}).get("url") or "")
                        o_pid = str(opt.get("pid") or opt.get("productId") or "")
                        avail_v = opt.get("available")
                        if avail_v is None and "outOfStock" in opt:
                            avail_v = not bool(opt.get("outOfStock"))
                        c_st = bool(avail_v) if isinstance(avail_v, bool) else None
                        if cname and (o_url or o_pid):
                            _add_fk_col(o_pid, cname, o_url, c_st, is_sel=bool(opt.get("selected")))
                # Pattern 3: Flipkart 2026 renderableComponents / swatchValues / swatches list
                for rc_key in ("renderableComponents", "swatchValues", "swatches", "colorSwatches"):
                    rc_list = obj.get(rc_key)
                    if isinstance(rc_list, list) and len(rc_list) >= 2:
                        cands_rc = []
                        for rc in rc_list[:16]:
                            if not isinstance(rc, dict):
                                continue
                            val = rc.get("value") if isinstance(rc.get("value"), dict) else rc
                            act = rc.get("action") if isinstance(rc.get("action"), dict) else (val.get("action") if isinstance(val.get("action"), dict) else {})
                            o_url = str(act.get("url") or val.get("url") or rc.get("url") or "").strip()
                            o_pid = str(
                                (act.get("params") or {}).get("productId")
                                or val.get("productId")
                                or val.get("pid")
                                or rc.get("pid")
                                or ""
                            ).strip()
                            cname = str(
                                val.get("text")
                                or val.get("title")
                                or val.get("value")
                                or val.get("name")
                                or val.get("label")
                                or ""
                            ).strip()
                            if (o_url and ("/p/" in o_url or "pid=" in o_url)) or (o_pid and len(o_pid) >= 10):
                                av = val.get("available")
                                if av is None and "outOfStock" in val:
                                    av = not bool(val.get("outOfStock"))
                                if av is None and val.get("availability"):
                                    av = "out" not in str(val.get("availability")).lower()
                                c_st = bool(av) if isinstance(av, bool) else None
                                cands_rc.append((o_pid, cname, o_url, c_st, bool(val.get("selected") or rc.get("selected"))))
                        if len(cands_rc) >= 2:
                            for o_pid, cname, o_url, c_st, is_s in cands_rc:
                                if cname and not _SIZE_TOKEN_RE.match(cname):
                                    _add_fk_col(o_pid, cname, o_url, c_st, is_sel=is_s)
                for v in obj.values():
                    if isinstance(v, (dict, list)):
                        _walk_fk_swatches(v, depth + 1)
            elif isinstance(obj, list):
                for item in obj[:60]:
                    if isinstance(item, (dict, list)):
                        _walk_fk_swatches(item, depth + 1)

        _walk_fk_swatches(state_obj)

    # Layer B: Separate HTML colour swatches vs size swatches
    for sw in soup.select("li[id^='swatch-'], a[id^='swatch-']"):
        a_el = sw if sw.name == "a" else sw.find("a")
        if not a_el:
            continue
        sw_id = str(sw.get("id") or a_el.get("id") or "").lower()
        href = str(a_el.get("href") or "").strip()
        txt = _clean_html_text(a_el.get_text(" ", strip=True))
        img_el = a_el.find("img") or sw.find("img")
        title_attr = _clean_html_text(str(a_el.get("title") or sw.get("title") or (img_el.get("alt") if img_el else "") or ""))
        cls = (" ".join(sw.get("class") or []) + " " + " ".join(a_el.get("class") or [])).lower()
        is_disabled = any(w in cls for w in ("disabled", "out", "oos", "unavail"))

        # Decide whether this swatch is a colour or a size
        is_color_sw = (
            ("color" in sw_id or "colour" in sw_id)
            or (img_el is not None and bool(href) and ("/p/" in href or "pid=" in href))
            or (bool(href) and ("/p/" in href or "pid=" in href) and bool(title_attr or txt) and not _SIZE_TOKEN_RE.match(title_attr or txt))
        )
        if is_color_sw:
            c_lbl = title_attr or txt
            if c_lbl and len(c_lbl) <= 40:
                c_st: Optional[bool] = False if is_disabled else None
                _add_fk_col("", c_lbl, href, c_st)
        elif txt and len(txt) <= 12 and not any(s["size"] == txt for s in sizes):
            sizes.append({"size": txt, "in_stock": not is_disabled})

    # Layer C: 2026 Flipkart Color / "Selected Color: Red" section links (electronics/gamepads without id='swatch-')
    if len(fk_colors) <= 1:
        for lbl_el in soup.find_all(["span", "div", "p", "h2", "h3"], string=re.compile(r"^\s*(?:Selected\s+)?Colou?r\s*(?::.*)?$", re.IGNORECASE)):
            lbl_txt = _clean_html_text(lbl_el.get_text(" ", strip=True))
            m_lc = re.search(r"Colou?r\s*:\s*([A-Za-z][A-Za-z0-9 /&+-]{1,28})", lbl_txt, re.IGNORECASE)
            if m_lc and not fk_color:
                fk_color = m_lc.group(1).strip()[:35]
            container = lbl_el.parent
            for _ in range(5):
                if not container:
                    break
                cand_links = [
                    a for a in container.find_all("a", href=True)
                    if ("/p/" in str(a["href"]) or "pid=" in str(a["href"]))
                ]
                if len(cand_links) >= 2:
                    for a in cand_links[:16]:
                        href = str(a["href"]).strip()
                        img_t = a.find("img")
                        raw_a_txt = _clean_html_text(a.get_text(" ", strip=True))
                        clean_a_txt = re.sub(r"out\s*of\s*stock|currently\s*unavailable|sold\s*out", "", raw_a_txt, flags=re.IGNORECASE).strip()
                        # Build pid->color map from Flipkart embedded JSON once per page
                        if "_fk_pid_color_map" not in locals():
                            _fk_pid_color_map = {}
                            for _pm in re.finditer(
                                r'"pid"\s*:\s*"([A-Z0-9]{10,20})"[^{}]{0,400}?"(?:color|colour|value|label|name)"\s*:\s*"([A-Za-z][A-Za-z0-9 /&+-]{1,28})"',
                                html_text,
                            ):
                                _cand_m = _clean_color_label(_pm.group(2), href="")
                                if _cand_m and not _SIZE_TOKEN_RE.match(_cand_m):
                                    _fk_pid_color_map[_pm.group(1).upper()] = _cand_m
                            for _pm2 in re.finditer(
                                r'"(?:value|color|colour)"\s*:\s*"([A-Za-z][A-Za-z0-9 /&+-]{1,28})"[^{}]{0,400}?"pid"\s*:\s*"([A-Z0-9]{10,20})"',
                                html_text,
                            ):
                                _p_up = _pm2.group(2).upper()
                                if _p_up not in _fk_pid_color_map:
                                    _cand_m2 = _clean_color_label(_pm2.group(1), href="")
                                    if _cand_m2 and not _SIZE_TOKEN_RE.match(_cand_m2):
                                        _fk_pid_color_map[_p_up] = _cand_m2

                        _href_pid_m = re.search(r"[?&]pid=([A-Z0-9]{10,20})", href, re.I)
                        _href_pid_up = _href_pid_m.group(1).upper() if _href_pid_m else ""
                        _par_txt = ""
                        if a.parent and a.parent.name in ("li", "div", "span"):
                            _pt_raw = _clean_html_text(a.parent.get_text(" ", strip=True))
                            _par_txt = re.sub(r"out\s*of\s*stock|currently\s*unavailable|sold\s*out", "", _pt_raw, flags=re.IGNORECASE).strip()
                            if len(_par_txt) > 32:
                                _par_txt = ""

                        c_lbl = ""
                        for _raw_c in (
                            _fk_pid_color_map.get(_href_pid_up, ""),
                            a.get("title"),
                            a.get("aria-label"),
                            a.get("data-tooltip"),
                            clean_a_txt,
                            _par_txt,
                            (img_t.get("alt") if img_t else ""),
                        ):
                            _cand_c = _clean_color_label(str(_raw_c or ""), href="")
                            if _cand_c:
                                c_lbl = _cand_c
                                break
                        if not c_lbl:
                            c_lbl = _extract_color_from_url_slug(href)
                        if not c_lbl:
                            c_lbl = f"Colour {len(fk_colors) + 1}"
                        if c_lbl and not _SIZE_TOKEN_RE.match(c_lbl):
                            cls = (" ".join(a.get("class") or []) + " " + " ".join((a.parent.get("class") or []) if a.parent else [])).lower()
                            oos_txt = "out of stock" in raw_a_txt.lower() or "out of stock" in (a.parent.get_text(" ", strip=True).lower() if a.parent else "")
                            c_st: Optional[bool] = False if (oos_txt or any(w in cls for w in ("disabled", "out", "oos", "unavail"))) else None
                            _add_fk_col("", c_lbl[:35], href, c_st)
                    break
                container = container.parent
            if len(fk_colors) > 1:
                break

    if fk_colors and pid.upper() not in seen_fk_pids:
        fk_colors.insert(0, {
            "sku": f"fk_{pid[:40]}",
            "color": (fk_color or "Current")[:40],
            "url": eff_url,
            "in_stock": cur_in_stock,
            "selected": True,
        })

    # Layer C2: 2026 Flipkart HTML Size section (e.g. "Size- UK/India" -> 6, 7, 8, 9, 10)
    if not sizes:
        for lbl_el in soup.find_all(["span", "div", "p"], string=re.compile(r"^\s*Size(?:\s*[-–:]\s*UK/India|\s*[-–:]\s*UK|\s*[-–:]\s*IND)?\s*:?\s*$", re.IGNORECASE)):
            container = lbl_el.parent
            for _ in range(3):
                if not container:
                    break
                cand_els = container.find_all(["a", "li", "button"])
                found_here = []
                for el in cand_els[:30]:
                    t = _clean_html_text(el.get_text(" ", strip=True))
                    if not t or len(t) > 12 or not _SIZE_TOKEN_RE.match(t):
                        continue
                    if any(x["size"].upper() == t.upper() for x in found_here):
                        continue
                    cls = " ".join(el.get("class") or []).lower()
                    is_dis = any(w in cls for w in ("disabled", "out", "oos", "unavail", "strike"))
                    found_here.append({"size": t, "in_stock": not is_dis})
                if len(found_here) >= 2:
                    sizes.extend(found_here)
                    break
                container = container.parent
            if sizes:
                break

    if not sizes:
        sizes = [{"size": "One Size", "in_stock": cur_in_stock}]

    if not title and price <= 0:
        return None

    if not fk_color:
        _title_with_sub = f"{title} {locals().get('fk_subtitle', '')}".strip()
        fk_color = _extract_color_from_specs_or_title(soup, _title_with_sub)
    if fk_colors and fk_color:
        for _fc in fk_colors:
            if _fc.get("selected") and (_is_junk_color_name(_fc.get("color", "")) or str(_fc.get("color", "")).startswith("Colour ") or _fc.get("color") == pid):
                _fc["color"] = fk_color[:40]

    return _finalize_product(
        platform="flipkart",
        sku=f"fk_{pid[:40]}",
        url=eff_url,
        brand=brand or (title.split()[0] if title else "Flipkart"),
        title=title,
        mrp=mrp,
        current_price=price,
        image_url=image_url,
        sizes=sizes,
        coupons=coupons,
        color=fk_color,
        colors=fk_colors[:16],
        source=source,
        credits_used=credits_used,
        credit_note=credit_note,
        scraped_platform_fee=fk_plat_fee,
    )


# ==================== MYNTRA PARSER ====================
def parse_myntra_html(html_text: str, url: str, source: str = "myntra", credits_used: int = 0, credit_note: str = "") -> Optional[Dict[str, Any]]:
    m_id = re.search(r"/(\d{5,12})(?:/buy/?|/?(?:\?|#|$))", url)
    style_id = m_id.group(1) if m_id else hashlib.md5(url.encode()).hexdigest()[:10]
    canon_url = f"https://www.myntra.com/{style_id}"

    myx = _extract_balanced_json(html_text, "window.__myx =")
    pdp = (myx or {}).get("pdpData") if isinstance(myx, dict) else None

    title = ""
    brand = ""
    price = 0
    mrp = 0
    image_url = ""
    color = ""
    sizes: List[Dict[str, Any]] = []
    colors: List[Dict[str, Any]] = []
    coupons: List[Dict[str, Any]] = []

    if isinstance(pdp, dict):
        title = _clean_html_text(str(pdp.get("name") or ""))
        br = pdp.get("brand")
        brand = str(br.get("name") if isinstance(br, dict) else (br or "")).strip()
        pr = pdp.get("price") or {}
        mrp = _parse_int(pr.get("mrp") or pdp.get("mrp"))
        price = _parse_int(pr.get("discounted") or pdp.get("discountedPrice") or mrp)
        color = str(pdp.get("baseColour") or "").strip()

        media = pdp.get("media") or {}
        for alb in (media.get("albums") or []):
            for img in (alb.get("images") or []):
                u = img.get("imageURL") or img.get("src") or ""
                if u:
                    image_url = u.replace("($height)", "1080").replace("($width)", "810").replace("($qualityPercentage)", "90")
                    break
            if image_url:
                break

        for sz in (pdp.get("sizes") or []):
            if not isinstance(sz, dict):
                continue
            lbl = str(sz.get("label") or sz.get("size") or "").strip()
            if lbl:
                sizes.append({"size": lbl[:14], "in_stock": bool(sz.get("available"))})

        cur_in_stock = any(s.get("in_stock") for s in sizes) if sizes else None
        seen_myn_ids = set()

        def _add_myn_col(col_obj: Any) -> None:
            if not isinstance(col_obj, dict):
                return
            cid = str(col_obj.get("id") or col_obj.get("styleId") or col_obj.get("productId") or "").strip()
            if not cid or not cid.isdigit():
                u_ref = str(col_obj.get("url") or col_obj.get("pdpUrl") or col_obj.get("landingPageUrl") or "")
                m_cid = re.search(r"/(\d{5,12})(?:/buy|\?|$)", u_ref)
                if m_cid:
                    cid = m_cid.group(1)
            if not cid or not cid.isdigit() or cid in seen_myn_ids:
                return
            cname = str(
                col_obj.get("label")
                or col_obj.get("baseColour")
                or col_obj.get("colour")
                or col_obj.get("color")
                or col_obj.get("title")
                or col_obj.get("name")
                or cid
            ).strip()
            if len(cname) > 40:
                cname = cname[:40]
            seen_myn_ids.add(cid)
            is_sel = (cid == style_id)
            c_st: Optional[bool] = None
            for bk in ("available", "isAvailable", "inStock"):
                if isinstance(col_obj.get(bk), bool):
                    c_st = col_obj[bk]
                    break
            if c_st is None and isinstance(col_obj.get("outOfStock"), bool):
                c_st = not col_obj["outOfStock"]
            if c_st is None and is_sel:
                c_st = cur_in_stock
            colors.append({
                "sku": f"myn_{cid}",
                "color": cname,
                "url": f"https://www.myntra.com/{cid}",
                "in_stock": c_st,
                "selected": is_sel,
            })

        # Layer 1: pdpData.colours / colourVariants / styles
        for ckey in ("colours", "colors", "colourVariants", "colorVariants", "styles"):
            arr_c = pdp.get(ckey)
            if isinstance(arr_c, list):
                for col in arr_c[:20]:
                    _add_myn_col(col)

        # Layer 2: pdpData.related (Myntra 2025/2026 stores colour swatches here on many brands like Decathlon)
        rel_obj = pdp.get("related")
        if isinstance(rel_obj, dict):
            for rkey in ("colours", "colors", "styles", "products", "styleOptions"):
                arr_r = rel_obj.get(rkey)
                if isinstance(arr_r, list):
                    for col in arr_r[:20]:
                        _add_myn_col(col)
        elif isinstance(rel_obj, list):
            for col in rel_obj[:20]:
                if isinstance(col, dict) and (col.get("label") or col.get("baseColour") or col.get("colour")):
                    _add_myn_col(col)

        # Layer 3: Deep recursive scan inside window.__myx for nested colours/colourVariants lists
        if len(colors) <= 1 and isinstance(myx, dict):
            def _walk_myn_cols(node: Any, depth: int = 0) -> None:
                if depth > 6 or len(colors) >= 16:
                    return
                if isinstance(node, dict):
                    for k, v in node.items():
                        kl = str(k).lower()
                        if kl in ("colours", "colourvariants", "colorvariants", "relatedcolours") and isinstance(v, list):
                            for it in v[:20]:
                                _add_myn_col(it)
                        elif isinstance(v, (dict, list)):
                            _walk_myn_cols(v, depth + 1)
                elif isinstance(node, list):
                    for it in node[:15]:
                        if isinstance(it, (dict, list)):
                            _walk_myn_cols(it, depth + 1)
            _walk_myn_cols(myx)

        if colors and style_id not in seen_myn_ids:
            colors.insert(0, {
                "sku": f"myn_{style_id}",
                "color": (color or "Current")[:40],
                "url": canon_url,
                "in_stock": cur_in_stock,
                "selected": True,
            })

        cpn_by_code: Dict[str, Dict[str, Any]] = {}

        _BAD_MYN_CODES = {
            "SERVICEONPDP", "SERVICE", "INTERNAL", "TEST", "DEFAULT", "DUMMY", "SAMPLE",
            "SYSTEM", "DEBUG", "NULL", "NONE", "CODE", "OFFER", "COUPON", "DISCOUNT",
            "APPLICABLE", "AVAILABLE", "BANK_OFFER", "MYNTRA_OFFER",
        }
        def _is_valid_myntra_code(code_u: str, desc_txt: str = "") -> bool:
            if not code_u or len(code_u) < 4 or len(code_u) > 24:
                return False
            if code_u in _BAD_MYN_CODES or any(code_u.startswith(p) for p in ("SERVICE", "INTERNAL", "TEST_", "DUMMY", "BANK_")):
                return False
            dl = (desc_txt or "").lower()
            if any(w in dl for w in ("credit card", "debit card", "kotak bank", "hdfc bank", "icici bank", "sbi card", "axis bank", "instant bank discount")):
                return False
            return True

        def _add_myntra_cpn(code: str, desc: str = "", best_p: int = 0, flat_d: int = 0, min_ord: int = 0) -> None:
            c = (code or "").strip().upper()
            clean_d = _clean_html_text(desc or "")
            if not _is_valid_myntra_code(c, clean_d):
                return
            # Auto-extract missing flat_d / best_p / min_ord from description text
            if flat_d <= 0 and clean_d:
                m_fd = re.search(r"(?:extra|flat|save|get)?\s*(?:rs\.?|₹)\s*([\d,]+)\s*off", clean_d, re.IGNORECASE)
                if m_fd:
                    flat_d = _parse_int(m_fd.group(1))
            if best_p <= 0 and clean_d:
                m_bpt = re.search(r"(?:best\s*price|get\s*at)\s*[:\-]?\s*(?:rs\.?|₹)\s*([\d,]+)", clean_d, re.IGNORECASE)
                if m_bpt:
                    best_p = _parse_int(m_bpt.group(1))
            if flat_d <= 0 and 0 < best_p < price:
                flat_d = price - best_p
            if min_ord <= 0 and clean_d:
                m_mo = re.search(r"(?:orders?\s*above|above|min(?:imum)?\s*(?:purchase|order|cart)?\s*(?:of)?)\s*(?:rs\.?|₹)\s*([\d,]+)", clean_d, re.IGNORECASE)
                if m_mo:
                    min_ord = _parse_int(m_mo.group(1))

            d_parts = []
            if clean_d:
                d_parts.append(clean_d)
            if flat_d > 0 and "off" not in clean_d.lower():
                d_parts.append(f"Rs. {flat_d} off")
            if min_ord > 0 and "minimum" not in clean_d.lower() and "above" not in clean_d.lower() and "min" not in clean_d.lower():
                d_parts.append(f"on orders above Rs. {min_ord}")
            eff_bp = best_p if (0 < best_p < price) else 0
            eff_fd = flat_d if (0 < flat_d < price) else 0
            new_desc = " · ".join(d_parts) or f"Myntra coupon {c}"

            if c in cpn_by_code:
                existing = cpn_by_code[c]
                if eff_bp > 0 and existing["best_price"] == 0:
                    existing["best_price"] = eff_bp
                if eff_fd > existing["flat_discount"]:
                    existing["flat_discount"] = eff_fd
                    existing["max_saving"] = eff_fd
                if len(new_desc) > len(existing["description"]) and "myntra coupon" not in new_desc.lower():
                    existing["description"] = new_desc
                return

            entry = {
                "code": c,
                "description": new_desc,
                "best_price": eff_bp,
                "flat_discount": eff_fd,
                "max_saving": eff_fd,
                "min_purchase": min_ord if min_ord > 0 else 0,
            }
            cpn_by_code[c] = entry
            coupons.append(entry)

        # Source A: pdpData.couponData (Myntra's primary 2025/2026 coupon object)
        cdata = pdp.get("couponData") or pdp.get("coupon")
        if isinstance(cdata, dict):
            cdesc_obj = cdata.get("couponDescription") or cdata.get("coupon_description") or cdata.get("couponDetails") or {}
            if not isinstance(cdesc_obj, dict):
                cdesc_obj = {}
            c_code = str(
                cdesc_obj.get("couponCode")
                or cdesc_obj.get("coupon_code")
                or cdata.get("couponCode")
                or cdata.get("code")
                or ""
            ).strip()
            c_bp = _parse_int(
                cdesc_obj.get("bestPrice")
                or cdesc_obj.get("best_price")
                or cdesc_obj.get("bestPriceText")
                or cdata.get("bestPrice")
                or cdata.get("best_price")
            )
            c_disc = _parse_int(
                cdesc_obj.get("couponDiscount")
                or cdesc_obj.get("discount")
                or cdata.get("couponDiscount")
                or cdata.get("coupon_discount")
                or cdata.get("discount")
            )
            c_min = _parse_int(
                cdesc_obj.get("minOrderValue")
                or cdesc_obj.get("minimumOrder")
                or cdata.get("minOrderValue")
                or cdata.get("minimumOrder")
                or cdata.get("minOrder")
            )
            c_txt = " ".join(
                str(x).strip()
                for x in (
                    cdesc_obj.get("title"),
                    cdesc_obj.get("description"),
                    cdesc_obj.get("subtitle"),
                    cdata.get("description"),
                    cdata.get("title"),
                )
                if x
            )
            if c_code:
                _add_myntra_cpn(c_code, c_txt, best_p=c_bp, flat_d=c_disc, min_ord=c_min)

        # Source B: pdpData.offers (ONLY real coupon codes — skip bank/card offers on Myntra)
        all_offers = list(pdp.get("offers") or [])
        for off in all_offers:
            if not isinstance(off, dict):
                continue
            raw_title = _clean_html_text(str(off.get("title") or off.get("header") or ""))
            raw_desc = _clean_html_text(str(off.get("description") or off.get("offerText") or ""))
            raw_details = _clean_html_text(str(off.get("details") or off.get("subtitle") or off.get("discountText") or ""))
            combo_txt = " ".join(x for x in (raw_title, raw_desc, raw_details) if x)
            code = str(off.get("couponCode") or off.get("code") or (off.get("couponDetails") or {}).get("couponCode") or "").strip()
            if not code:
                m_c = re.search(r"(?:coupon\s*code|use\s*code|coupon|code)\s*[:\-]?\s*([A-Z0-9]{4,20})", combo_txt, re.IGNORECASE)
                if m_c and m_c.group(1).upper() not in ("CODE", "OFFER", "DISCOUNT", "APPLICABLE", "AVAILABLE"):
                    code = m_c.group(1)
            off_bp = _parse_int(off.get("bestPrice") or off.get("discountedPrice") or off.get("best_price"))
            off_disc = _parse_int(off.get("discount") or off.get("maxDiscount") or off.get("saving") or off.get("couponDiscount") or off.get("discountAmount"))
            if code:
                _add_myntra_cpn(code, combo_txt, best_p=off_bp, flat_d=off_disc)

        # Source A2: list-form couponData / coupons / discounts / applicableCoupons
        for extra_list_key in ("couponData", "coupons", "discounts", "applicableCoupons"):
            arr = pdp.get(extra_list_key)
            if isinstance(arr, list):
                for item in arr[:10]:
                    if not isinstance(item, dict):
                        continue
                    cd_sub = item.get("couponDescription") or item.get("couponDetails") or {}
                    if not isinstance(cd_sub, dict):
                        cd_sub = {}
                    cc = str(item.get("couponCode") or item.get("code") or cd_sub.get("couponCode") or "").strip()
                    cbp = _parse_int(item.get("bestPrice") or cd_sub.get("bestPrice"))
                    cdi = _parse_int(item.get("couponDiscount") or item.get("discount") or item.get("maxDiscount") or cd_sub.get("discount"))
                    cmin = _parse_int(item.get("minOrderValue") or item.get("minimumOrder") or cd_sub.get("minOrderValue"))
                    cdesc = str(item.get("description") or item.get("title") or cd_sub.get("description") or "")
                    if cc:
                        _add_myntra_cpn(cc, cdesc, best_p=cbp, flat_d=cdi, min_ord=cmin)

        # Source C (ALWAYS runs to enrich 0-saving coupons or discover nested offers inside window.__myx!)
        raw_myx = json.dumps(myx if isinstance(myx, dict) else pdp)
        _FAKE_MYN_PREFIXES = ("SERVICE", "INTERNAL", "TEST", "DEFAULT", "DUMMY", "SAMPLE", "SYSTEM", "DEBUG", "NULL", "NONE")
        for m_cc in re.finditer(r'"(?:couponCode|coupon_code)"\s*:\s*"([A-Z0-9_-]{4,22})"', raw_myx):
            c_code = m_cc.group(1)
            if any(c_code.upper().startswith(p) for p in _FAKE_MYN_PREFIXES):
                continue
            win = raw_myx[max(0, m_cc.start() - 450):min(len(raw_myx), m_cc.end() + 550)]
            m_bp = re.search(r'"(?:bestPrice|best_price|bestPriceText)"\s*:\s*"?(?:₹|Rs\.?\s*)?(\d{2,7})"?', win)
            m_cd = re.search(r'"(?:couponDiscount|coupon_discount|discount|maxDiscount|discountAmount|saving)"\s*:\s*"?(?:₹|Rs\.?\s*)?(\d{1,6})"?', win)
            m_min = re.search(r'"(?:minOrderValue|minimumOrder|minOrder|minPurchase)"\s*:\s*"?(?:₹|Rs\.?\s*)?(\d{2,6})"?', win)
            m_ds = re.search(r'"(?:description|offerText|title)"\s*:\s*"([^"]{4,160})"', win)
            bp_v = int(m_bp.group(1)) if m_bp else 0
            cd_v = int(m_cd.group(1)) if m_cd else 0
            min_v = int(m_min.group(1)) if m_min else 0
            ds_v = m_ds.group(1) if m_ds else f"Myntra coupon {c_code}"
            _add_myntra_cpn(c_code, ds_v, best_p=bp_v, flat_d=cd_v, min_ord=min_v)

        # Source D: Rendered PDP Mega Deal / Coupon HTML text (e.g. "Coupon EORSEXCLUSIVE35  ₹335 off  On orders above ₹300")
        _vis_txt = _clean_html_text(BeautifulSoup(html_text, "html.parser").get_text(" ", strip=True))
        for m_md in re.finditer(
            r"Coupon\s+([A-Z0-9]{4,22})\s*(?:₹|Rs\.?)\s*([1-9][0-9,]{1,4})\s*off(?:[^₹\n]{0,60}?(?:above|min(?:imum)?\s*(?:order|purchase)?(?:\s*of)?)\s*(?:₹|Rs\.?)\s*([1-9][0-9,]{1,5}))?",
            _vis_txt,
            re.IGNORECASE,
        ):
            md_code = m_md.group(1).upper()
            md_amt = _parse_int(m_md.group(2))
            md_min = _parse_int(m_md.group(3)) if m_md.group(3) else 0
            md_desc = f"Flat ₹{md_amt:,} off" + (f" on orders above ₹{md_min:,}" if md_min > 0 else "")
            _add_myntra_cpn(md_code, md_desc, flat_d=md_amt, min_ord=md_min)

    # Fallback: extract sizes array directly from mobile SSR HTML JSON when pdpData wasn't top-level
    if not sizes and html_text:
        try:
            for m_sarr in re.finditer(r'"sizes"\s*:\s*\[', html_text):
                j0 = html_text.find("[", m_sarr.start())
                depth, instr, esc = 0, False, False
                raw_arr = None
                for k in range(j0, min(len(html_text), j0 + 80000)):
                    ch = html_text[k]
                    if instr:
                        if esc:
                            esc = False
                        elif ch == "\\":
                            esc = True
                        elif ch == '"':
                            instr = False
                    else:
                        if ch == '"':
                            instr = True
                        elif ch == "[":
                            depth += 1
                        elif ch == "]":
                            depth -= 1
                            if depth == 0:
                                raw_arr = html_text[j0:k + 1]
                                break
                if not raw_arr or '"label"' not in raw_arr:
                    continue
                arr_obj = json.loads(raw_arr)
                if not isinstance(arr_obj, list):
                    continue
                tmp_sz = []
                for sz_it in arr_obj:
                    if not isinstance(sz_it, dict):
                        continue
                    lbl = str(sz_it.get("label") or sz_it.get("unifiedSize") or sz_it.get("size") or "").strip()
                    if not lbl or len(lbl) > 16:
                        continue
                    avail = sz_it.get("available")
                    if avail is None:
                        avail = sz_it.get("inStock")
                    if avail is None and isinstance(sz_it.get("sizeSellerData"), list):
                        avail = any(int(sd.get("availableCount") or 0) > 0 for sd in sz_it["sizeSellerData"] if isinstance(sd, dict))
                    tmp_sz.append({"size": lbl[:14], "in_stock": bool(avail)})
                if tmp_sz:
                    sizes = tmp_sz
                    break
        except Exception:
            pass

    if not title or price <= 0:
        soup = BeautifulSoup(html_text, "html.parser")
        for prod in _extract_json_ld_products(soup):
            if not title and prod.get("name"):
                title = _clean_html_text(str(prod["name"]))
            if not brand and prod.get("brand"):
                b = prod["brand"]
                brand = str(b.get("name") if isinstance(b, dict) else b).strip()
            if not image_url and prod.get("image"):
                im = prod["image"]
                image_url = str(im[0] if isinstance(im, list) else im)
            offers = prod.get("offers")
            if isinstance(offers, list) and offers:
                offers = offers[0]
            if isinstance(offers, dict) and price <= 0:
                price = _parse_int(offers.get("price"))

    # Layer 4 HTML colour swatches fallback (e.g. .colors-container a[href*="/buy"])
    if len(colors) <= 1:
        try:
            _csoup = BeautifulSoup(html_text, "html.parser")
            _seen_hc = {str(c.get("sku") or "").replace("myn_", "") for c in colors}
            for a_el in _csoup.select('a.colors-imageLink, .colors-container a[href], [class*="colors-"] a[href]'):
                href = str(a_el.get("href") or "")
                m_hc_id = re.search(r"/(\d{5,12})(?:/buy/?|/?(?:\?|#|$))", href)
                if not m_hc_id:
                    continue
                hc_id = m_hc_id.group(1)
                if hc_id in _seen_hc:
                    continue
                _seen_hc.add(hc_id)
                img_el = a_el.find("img")
                hc_nm = str(a_el.get("title") or (img_el.get("title") if img_el else "") or (img_el.get("alt") if img_el else "") or hc_id).strip()
                colors.append({
                    "sku": f"myn_{hc_id}",
                    "color": hc_nm[:40],
                    "url": f"https://www.myntra.com/{hc_id}",
                    "in_stock": None,
                    "selected": (hc_id == style_id),
                })
            if len(colors) > 1 and not any(c.get("selected") for c in colors):
                colors.insert(0, {
                    "sku": f"myn_{style_id}",
                    "color": (color or "Current")[:40],
                    "url": canon_url,
                    "in_stock": any(s.get("in_stock") for s in sizes) if sizes else None,
                    "selected": True,
                })
        except Exception:
            pass

    # Source D: Visible HTML fallback / enrichment for Myntra Best Price / MEGA DEAL / Coupon Code
    has_priced_cpn = any((int(c.get("flat_discount") or 0) > 0 or int(c.get("best_price") or 0) > 0) for c in coupons)
    if (not coupons or not has_priced_cpn) and price > 0:
        m_hc = re.search(r"(?:Coupon\s*code|Use\s*code|Coupon)\s*[:\-]?\s*([A-Z0-9]{4,20})", html_text, re.IGNORECASE)
        m_hbp = re.search(r"(?:Best\s*Price|Get\s*at)\s*[:\-]?\s*(?:Rs\.?|₹)\s*([\d,]+)", html_text, re.IGNORECASE)
        bp_v = _parse_int(m_hbp.group(1)) if m_hbp else 0
        m_hd = re.search(r"(?:Extra|Flat|Save)?\s*(?:Rs\.?|₹)\s*([\d,]+)\s*Off", html_text, re.IGNORECASE)
        hd_v = _parse_int(m_hd.group(1)) if m_hd else (price - bp_v if (0 < bp_v < price) else 0)
        if m_hc:
            hc = m_hc.group(1).upper()
            if hc in ("CODE", "OFFER", "DISCOUNT", "APPLICABLE", "AVAILABLE", "SERVICEONPDP", "MYNTRA_OFFER") or hc.startswith(("SERVICE", "INTERNAL", "TEST", "BANK_")):
                hc = ""
        else:
            hc = ""
        if hc:
            existing_c = next((c for c in coupons if str(c.get("code") or "").upper() == hc), None)
            if existing_c:
                if 0 < bp_v < price and not existing_c.get("best_price"):
                    existing_c["best_price"] = bp_v
                if 0 < hd_v < price and not existing_c.get("flat_discount"):
                    existing_c["flat_discount"] = hd_v
                    existing_c["max_saving"] = hd_v
                    existing_c["description"] = f"Rs. {hd_v} off"
            else:
                coupons.append({
                    "code": hc,
                    "description": f"Rs. {hd_v} off" if hd_v > 0 else f"Myntra offer {hc}",
                    "best_price": bp_v if (0 < bp_v < price) else 0,
                    "flat_discount": hd_v if (0 < hd_v < price) else 0,
                    "max_saving": hd_v if (0 < hd_v < price) else 0,
                })

    if not title and price <= 0:
        return None
    if not sizes:
        sizes = [{"size": "One Size", "in_stock": price > 0}]

    return _finalize_product(
        platform="myntra",
        sku=f"myn_{style_id}",
        url=canon_url,
        brand=brand or "Myntra",
        title=title,
        mrp=mrp,
        current_price=price,
        image_url=image_url,
        sizes=sizes,
        coupons=coupons,
        color=color,
        colors=colors,
        source=source,
        credits_used=credits_used,
        credit_note=credit_note,
    )


# ==================== UNIFIED MULTI-PLATFORM DISPATCHER ====================
async def fetch_any_product(
    url: str,
    scraperapi_keys: Optional[List[str]] = None,
    proxies: Optional[List[str]] = None,
    title_hint: str = "",
    verify_coupons: bool = True,
    prev_price: Optional[int] = None,
    prev_coupons: Optional[List[Dict[str, Any]]] = None,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Routes any Ajio / Amazon / Flipkart / Myntra URL to its specialized live scraper."""
    platform = detect_platform(url)
    if not platform:
        raise ValueError("Unsupported store URL. Supported: Ajio, Amazon, Flipkart, Myntra.")

    cache_key = f"{platform}:{url.strip().split('#')[0]}"
    now_t = time.time()
    if not force_refresh:
        c_hit = _PRODUCT_CACHE.get(cache_key)
        if c_hit and (now_t - c_hit[0]) < _PRODUCT_CACHE_TTL_SEC:
            cached_copy = dict(c_hit[1])
            cached_copy["credits_used"] = 0
            cached_copy["credit_note"] = "⚡ Cache hit (0 cr)"
            return cached_copy

    if platform == "ajio":
        target_ajio_url = url
        if _is_short_link(url):
            expanded_ajio, _ = await _expand_short_url(
                url,
                platform="ajio",
                proxies=proxies,
                scraperapi_keys=scraperapi_keys,
            )
            if expanded_ajio:
                target_ajio_url = expanded_ajio
        data = await fetch_ajio_product(
            target_ajio_url,
            scraperapi_keys=scraperapi_keys,
            proxies=proxies,
            verify_cart=verify_coupons,
        )
        data["platform"] = "ajio"
        _PRODUCT_CACHE[cache_key] = (time.time(), dict(data))
        return data

    # Expand short links (dl.flipkart.com/s/..., amzn.in, fkrt.it, myntr.it) via 4-stage resolver
    expanded_url, disc_title = await _expand_short_url(
        url,
        platform=platform,
        proxies=proxies,
        scraperapi_keys=scraperapi_keys,
    )
    platform = detect_platform(expanded_url) or platform
    eff_hint = (title_hint or disc_title or "").strip()

    # Stage 5 Nuclear Fallback for Flipkart App Short Links:
    # If dl.flipkart.com/s/... stayed unexpanded (blocked/404 by Flipkart edge) and we have the shared product title,
    # look up the exact product on www.flipkart.com/search?q=<title> (which works 100%) and scrape its real PDP!
    search_note = ""
    extra_cr_used = 0
    if platform == "flipkart" and _is_short_link(expanded_url) and eff_hint:
        for sq in _build_search_queries(eff_hint):
            search_u = f"https://www.flipkart.com/search?{urlencode({'q': sq})}"
            s_html, _, _, _s_cr, _, s_err = await _fetch_html_multi(
                platform="flipkart",
                url=search_u,
                scraperapi_keys=scraperapi_keys,
                proxies=proxies,
            )
            extra_cr_used += int(_s_cr or 0)
            found_pdp = _extract_first_flipkart_pdp_from_search(s_html or "", title_hint=eff_hint)
            if found_pdp:
                expanded_url = found_pdp
                break
            search_note = f"search:{s_err or 'no_match'}"

    # Fast-path for Amazon India: ScraperAPI's official Structured Amazon Product JSON API
    if platform == "amazon":
        m_asin = re.search(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})", expanded_url, re.IGNORECASE)
        if m_asin and scraperapi_keys:
            structured = await _fetch_amazon_structured(m_asin.group(1), scraperapi_keys=scraperapi_keys)
            if structured:
                return structured

    html_text, eff_url, source, cr_used, cr_note, last_err = await _fetch_html_multi(
        platform=platform,
        url=expanded_url,
        scraperapi_keys=scraperapi_keys,
        proxies=proxies,
    )
    cr_used = int(cr_used or 0) + extra_cr_used
    if not html_text:
        raise RuntimeError(
            f"{get_platform_meta(platform)['name']} fetch failed ({last_err or 'blocked'}{f' | {search_note}' if search_note else ''}). "
            f"Check Bot Logs or try full product URL."
        )

    if platform == "amazon":
        parsed = parse_amazon_html(html_text, eff_url, source=source, credits_used=cr_used, credit_note=cr_note)
    elif platform == "flipkart":
        parsed = parse_flipkart_html(html_text, eff_url, source=source, credits_used=cr_used, credit_note=cr_note)
    elif platform == "myntra":
        parsed = parse_myntra_html(html_text, eff_url, source=source, credits_used=cr_used, credit_note=cr_note)
        if parsed and parsed.get("current_price", 0) > 0:
            _cur_p = int(parsed["current_price"])
            # 1) Instant 0ms Myntra Mega Deal widget parse from fetched mobile HTML (myntra_coupons.py V8)
            _mc_found = False
            try:
                from myntra_coupons import get_myntra_coupon_data
                _mc_url = eff_url or parsed.get("resolved_url") or expanded_url
                _mc_data = get_myntra_coupon_data(_mc_url, html=html_text)
                if not _mc_data.get("found") and time.time() >= _DIRECT_BLOCKED_UNTIL.get("myntra", 0.0):
                    _mc_data = await asyncio.wait_for(
                        asyncio.to_thread(get_myntra_coupon_data, _mc_url),
                        timeout=4.5,
                    )
                logger.info(
                    "[MYNTRA_COUPON] url=%s found=%s code=%s sav=%s fp=%s err=%s has_hc=%s",
                    _mc_url[:70],
                    _mc_data.get("found"),
                    _mc_data.get("best_coupon_code"),
                    _mc_data.get("best_coupon_savings"),
                    _mc_data.get("final_payable"),
                    _mc_data.get("error"),
                    ("halfcardData" in (html_text or "")),
                )
                if _mc_data and _mc_data.get("found"):
                    _mc_found = True
                    parsed["myntra_mega_deal"] = _mc_data
                    try:
                        _mc_list = json.loads(_mc_data.get("coupons_json") or "[]")
                    except Exception:
                        _mc_list = []
                    if _mc_list:
                        _norm_mc = []
                        for _it in _mc_list:
                            _sv = int(_it.get("savings") or 0)
                            _cd = str(_it.get("code") or "").strip()
                            _ds = str(_it.get("description") or "").strip()
                            if (not _cd and not _ds) or _cd.upper() == "BANK":
                                continue
                            _norm_mc.append({
                                "code": _cd or "OFFER",
                                "description": _ds,
                                "savings": _sv,
                                "flat_discount": _sv,
                                "max_saving": _sv,
                                "best_price": max(0, _cur_p - _sv) if _sv > 0 else 0,
                                "min_purchase": 0,
                                "cart_verified": True,
                                "cart_eligible": True,
                                "cart_savings": _sv,
                                "cart_shortfall": 0,
                            })
                        if _norm_mc:
                            parsed["coupons"] = _norm_mc
            except Exception as _mc_err:
                logger.warning("Myntra coupon fetch failed: %s", _mc_err)

            # 2) Fallback gateway coupon check only if Mega Deal widget wasn't present
            if not _mc_found:
                _skip_m_verify = (
                    (not verify_coupons)
                    and (prev_price is not None)
                    and (_cur_p == int(prev_price))
                    and bool(prev_coupons)
                )
                if _skip_m_verify:
                    parsed["coupons"] = list(prev_coupons or [])
                else:
                    try:
                        _m_sid = str(parsed.get("sku") or "").replace("myn_", "")
                        _v_cpns, _v_cr, _v_key = await verify_myntra_cart_coupons(
                            _m_sid,
                            _cur_p,
                            parsed.get("coupons") or [],
                            proxies=proxies,
                            scraperapi_keys=scraperapi_keys,
                            has_service_on_pdp=False,
                        )
                        parsed["coupons"] = _v_cpns
                    except Exception as _mc_exc:
                        logger.debug("Myntra coupon verify skipped: %s", _mc_exc)
    else:
        parsed = None

    if not parsed:
        raise RuntimeError(
            f"{get_platform_meta(platform)['name']} page loaded ({source}, {len(html_text)}B) but price/title not found."
        )
    _PRODUCT_CACHE[cache_key] = (time.time(), dict(parsed))
    return parsed


# ==================== CROSS-STORE SIDE-BY-SIDE PRICE COMPARE ====================
_CMP_STOPWORDS = {
    "for", "men", "mens", "man", "women", "womens", "woman", "with", "and", "the",
    "regular", "slim", "fit", "solid", "printed", "casual", "formal", "cotton",
    "blend", "pure", "pack", "set", "style", "brand", "new", "latest", "online",
}


def _build_compare_query(brand: str, title: str) -> str:
    b = re.sub(r"\s+", " ", (brand or "").strip())
    t = re.sub(r"\s+", " ", (title or "").strip())
    if b and t.lower().startswith(b.lower()):
        t = t[len(b):].strip(" -–—:|")
    words = [w for w in re.findall(r"[A-Za-z0-9\-]+", t) if len(w) >= 2]
    core = [w for w in words if w.lower() not in _CMP_STOPWORDS][:5]
    if len(core) < 2:
        core = words[:5]
    q = f"{b} {' '.join(core)}".strip() if b and b.lower() not in ("ajio", "amazon", "flipkart", "myntra") else " ".join(core)
    return re.sub(r"\s+", " ", q).strip()[:65]


def _score_compare_match(brand: str, title: str, cand_brand: str, cand_title: str) -> float:
    b_low = (brand or "").strip().lower()
    cand_hay = f" {cand_brand} {cand_title} ".lower()
    if b_low and b_low not in ("ajio", "amazon", "flipkart", "myntra") and len(b_low) >= 3:
        if b_low not in cand_hay:
            return 0.0
    t_tokens = [w for w in re.findall(r"[a-z0-9]+", (title or "").lower()) if len(w) >= 3 and w not in _CMP_STOPWORDS]
    if not t_tokens:
        return 0.5
    hits = sum(1 for tok in t_tokens if tok in cand_hay)
    return hits / max(1, len(t_tokens))


async def _cmp_search_myntra(query: str, brand: str, title: str, keys: List[str], proxies: List[str]) -> Optional[Dict[str, Any]]:
    from urllib.parse import quote
    slug = quote(re.sub(r"\s+", "-", query.strip().lower()))
    api_url = f"https://www.myntra.com/gateway/v2/search/{slug}?p=1&rows=12&o=0"
    headers = {
        "User-Agent": _BROWSER_HEADERS["User-Agent"],
        "Accept": "application/json, text/plain, */*",
        "Referer": f"https://www.myntra.com/{slug}",
    }
    client = _get_http_client()
    raw_json = None
    for key in (keys or [])[:1]:
        try:
            r = await client.get(
                "https://api.scraperapi.com",
                params={"api_key": key, "url": api_url, "device_type": "desktop"},
                timeout=12.0,
            )
            if r.status_code == 200 and r.text.strip().startswith("{"):
                raw_json = r.json()
                break
        except Exception:
            pass
    if not raw_json:
        try:
            r = await client.get(api_url, headers=headers, timeout=6.0)
            if r.status_code == 200 and r.text.strip().startswith("{"):
                raw_json = r.json()
        except Exception:
            pass
    if not isinstance(raw_json, dict):
        return None
    prods = raw_json.get("products") or []
    best = None
    best_sc = 0.0
    for p in prods[:12]:
        if not isinstance(p, dict):
            continue
        cb = str(p.get("brand") or "")
        ct = str(p.get("productName") or p.get("product") or "")
        pr = _parse_int(p.get("price"))
        if pr <= 0:
            continue
        sc = _score_compare_match(brand, title, cb, ct)
        if sc >= 0.34 and (sc > best_sc or (sc == best_sc and best and pr < best["price"])):
            lpu = str(p.get("landingPageUrl") or "").lstrip("/")
            u = f"https://www.myntra.com/{lpu}" if lpu else f"https://www.myntra.com/{slug}"
            best_sc = sc
            best = {"platform": "myntra", "store": "Myntra", "price": pr, "title": ct[:60], "url": u, "found": True}
    return best


async def _cmp_search_amazon(query: str, brand: str, title: str, keys: List[str], proxies: List[str]) -> Optional[Dict[str, Any]]:
    from urllib.parse import quote_plus
    search_url = f"https://www.amazon.in/s?k={quote_plus(query)}"
    html_txt = ""
    client = _get_http_client()
    for key in (keys or [])[:1]:
        try:
            r = await client.get(
                "https://api.scraperapi.com",
                params={"api_key": key, "url": search_url, "device_type": "desktop"},
                timeout=13.0,
            )
            if r.status_code == 200 and len(r.text) > 5000:
                html_txt = r.text
                break
        except Exception:
            pass
    if not html_txt:
        try:
            r = await client.get(search_url, headers={"User-Agent": _BROWSER_HEADERS["User-Agent"], "Accept-Language": "en-IN,en;q=0.9"}, timeout=6.0)
            if r.status_code == 200 and len(r.text) > 5000:
                html_txt = r.text
        except Exception:
            pass
    if not html_txt:
        return None
    soup = BeautifulSoup(html_txt, "html.parser")
    best = None
    best_sc = 0.0
    for card in soup.select("[data-component-type='s-search-result']")[:10]:
        asin = str(card.get("data-asin") or "").strip()
        h2 = card.select_one("h2")
        pr_el = card.select_one(".a-price-whole")
        if not h2 or not pr_el:
            continue
        ct = h2.get_text(" ", strip=True)
        pr = _parse_int(pr_el.get_text("", strip=True))
        if pr <= 0:
            continue
        sc = _score_compare_match(brand, title, "", ct)
        if sc >= 0.34 and (sc > best_sc or (sc == best_sc and best and pr < best["price"])):
            u = f"https://www.amazon.in/dp/{asin}" if asin else search_url
            best_sc = sc
            best = {"platform": "amazon", "store": "Amazon", "price": pr, "title": ct[:60], "url": u, "found": True}
    return best


async def _cmp_search_flipkart(query: str, brand: str, title: str, keys: List[str], proxies: List[str]) -> Optional[Dict[str, Any]]:
    from urllib.parse import quote_plus
    search_url = f"https://www.flipkart.com/search?q={quote_plus(query)}"
    html_txt = ""
    client = _get_http_client()
    for key in (keys or [])[:1]:
        try:
            r = await client.get(
                "https://api.scraperapi.com",
                params={"api_key": key, "url": search_url, "device_type": "desktop"},
                timeout=13.0,
            )
            if r.status_code == 200 and len(r.text) > 5000:
                html_txt = r.text
                break
        except Exception:
            pass
    if not html_txt:
        try:
            r = await client.get(search_url, headers={"User-Agent": _BROWSER_HEADERS["User-Agent"], "Accept-Language": "en-IN,en;q=0.9"}, timeout=6.0)
            if r.status_code == 200 and len(r.text) > 5000:
                html_txt = r.text
        except Exception:
            pass
    if not html_txt:
        return None
    soup = BeautifulSoup(html_txt, "html.parser")
    best = None
    best_sc = 0.0
    for a in soup.select("a[href*='/p/']")[:24]:
        href = str(a.get("href") or "")
        parent = a.parent.parent if (a.parent and a.parent.parent) else a.parent
        blk = parent.get_text(" ", strip=True) if parent else a.get_text(" ", strip=True)
        m_pr = re.search(r"₹\s*([\d,]+)", blk)
        if not m_pr:
            continue
        pr = _parse_int(m_pr.group(1))
        ct = (a.get("title") or a.get_text(" ", strip=True) or blk)[:80]
        if pr <= 0 or len(ct) < 4:
            continue
        sc = _score_compare_match(brand, title, "", ct)
        if sc >= 0.34 and (sc > best_sc or (sc == best_sc and best and pr < best["price"])):
            u = f"https://www.flipkart.com{href.split('?')[0]}" if href.startswith("/") else href
            best_sc = sc
            best = {"platform": "flipkart", "store": "Flipkart", "price": pr, "title": ct[:60], "url": u, "found": True}
    return best


async def _cmp_search_ajio(query: str, brand: str, title: str, keys: List[str], proxies: List[str]) -> Optional[Dict[str, Any]]:
    from scraper import search_ajio_products
    try:
        res = await search_ajio_products(query=query, page_size=12, scraperapi_keys=keys, proxies=proxies)
        best = None
        best_sc = 0.0
        for it in (res.get("items") or [])[:12]:
            pr = int(it.get("price") or 0)
            if pr <= 0:
                continue
            sc = _score_compare_match(brand, title, it.get("brand", ""), it.get("title", ""))
            if sc >= 0.30 and (sc > best_sc or (sc == best_sc and best and pr < best["price"])):
                best_sc = sc
                best = {"platform": "ajio", "store": "Ajio", "price": pr, "title": str(it.get("title") or "")[:60], "url": it.get("url", ""), "found": True}
        return best
    except Exception:
        return None


async def compare_product_across_stores(
    brand: str,
    title: str,
    current_platform: str,
    current_price: int,
    current_url: str,
    scraperapi_keys: Optional[List[str]] = None,
    proxies: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Compares a product's live price side-by-side across Ajio, Myntra, Flipkart & Amazon India in parallel.
    Returns matched prices sorted lowest-first + direct search links for stores without an exact match.
    """
    from urllib.parse import quote_plus, quote
    t0 = time.time()
    q = _build_compare_query(brand, title)
    cur_p = (current_platform or "ajio").lower()
    keys = list(scraperapi_keys or [])
    pxs = list(proxies or [])

    myntra_slug = quote(re.sub(r"\s+", "-", q.lower()))
    search_urls = {
        "ajio": f"https://www.ajio.com/search/?text={quote_plus(q)}",
        "myntra": f"https://www.myntra.com/{myntra_slug}",
        "flipkart": f"https://www.flipkart.com/search?q={quote_plus(q)}",
        "amazon": f"https://www.amazon.in/s?k={quote_plus(q)}",
    }
    store_names = {"ajio": "Ajio", "myntra": "Myntra", "flipkart": "Flipkart", "amazon": "Amazon"}

    tasks = {}
    if cur_p != "ajio":
        tasks["ajio"] = asyncio.wait_for(_cmp_search_ajio(q, brand, title, keys, pxs), timeout=15.0)
    if cur_p != "myntra":
        tasks["myntra"] = asyncio.wait_for(_cmp_search_myntra(q, brand, title, keys, pxs), timeout=15.0)
    if cur_p != "flipkart":
        tasks["flipkart"] = asyncio.wait_for(_cmp_search_flipkart(q, brand, title, keys, pxs), timeout=15.0)
    if cur_p != "amazon":
        tasks["amazon"] = asyncio.wait_for(_cmp_search_amazon(q, brand, title, keys, pxs), timeout=15.0)

    results: List[Dict[str, Any]] = [
        {
            "platform": cur_p,
            "store": store_names.get(cur_p, cur_p.title()),
            "price": int(current_price or 0),
            "title": (title or "")[:60],
            "url": current_url,
            "found": True,
            "is_current": True,
        }
    ]

    keys_order = list(tasks.keys())
    gathered = await asyncio.gather(*[tasks[k] for k in keys_order], return_exceptions=True)
    for plat_k, res in zip(keys_order, gathered):
        if isinstance(res, dict) and res.get("found") and int(res.get("price") or 0) > 0:
            res["is_current"] = False
            results.append(res)
        else:
            results.append({
                "platform": plat_k,
                "store": store_names.get(plat_k, plat_k.title()),
                "price": 0,
                "title": "",
                "url": search_urls.get(plat_k, ""),
                "found": False,
                "is_current": False,
            })

    found_only = [r for r in results if r["found"] and r["price"] > 0]
    found_only.sort(key=lambda x: x["price"])
    cheapest = found_only[0] if found_only else None
    savings_vs_cur = max(0, int(current_price or 0) - cheapest["price"]) if (cheapest and current_price > 0) else 0

    results.sort(key=lambda x: (not x["found"], x["price"] if x["found"] else 9999999))
    return {
        "query": q,
        "results": results,
        "cheapest": cheapest,
        "savings_vs_current": savings_vs_cur,
        "elapsed_sec": round(time.time() - t0, 1),
    }
