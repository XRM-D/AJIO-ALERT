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
import hashlib
import html as html_lib
import json
import logging
import re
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
    "myntra": {"name": "Myntra", "badge": "MYNTRA", "icon": "👗"},
}

SUPPORTED_DOMAIN_RE = re.compile(
    r"https?://[^\s<>'\"\)\]]*?"
    r"(?:ajio\.com|ajio\.page\.link|ajiio\.(?:in|co)|"
    r"amazon\.in|amzn\.in|amzn\.to|a\.co|"
    r"flipkart\.com|fkrt\.(?:it|cc|co)|"
    r"myntra\.com|myntr\.it|myntra\.app\.link)"
    r"[^\s<>'\"\)\]]*",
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

    if _match(("ajio.com", "ajio.page.link", "ajiio.in", "ajiio.co")):
        return "ajio"
    if _match(("amazon.in", "amzn.in", "amzn.to", "a.co")):
        return "amazon"
    if _match(("flipkart.com", "fkrt.it", "fkrt.cc", "fkrt.co")):
        return "flipkart"
    if _match(("myntra.com", "myntr.it", "myntra.app.link")):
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
            qs = parse_qs(parsed.query)
            kept = {k: qs[k][0] for k in _FLIPKART_KEEP_QS if k in qs and qs[k]}
            new_q = urlencode(kept) if kept else ""
            u = urlunparse(("https", "www.flipkart.com", parsed.path, "", new_q, ""))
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
        for d in ("fkrt.", "amzn.in", "amzn.to", "a.co", "myntr.it", "myntra.app.link")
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
    Uses free, no-auth public URL unshortener APIs (clean external IPs, 0 ScraperAPI credits).
    Returns: (resolved_url_or_empty, discovered_title_hint)
    """
    client = _get_http_client()
    discovered_title = ""

    # 1) unshorten.me JSON API (free, no key)
    try:
        r = await client.get(f"https://unshorten.me/json/{url}", timeout=10.0)
        if r.status_code == 200:
            data = r.json()
            res_u = str(data.get("resolved_url") or "").strip()
            if res_u:
                nc = _normalize_store_url(res_u, platform)
                if nc and not _is_short_link(nc) and detect_platform(nc):
                    return nc, discovered_title
    except Exception:
        pass

    # 2) Microlink public metadata/redirect resolver (free, no key)
    try:
        r = await client.get("https://api.microlink.io/", params={"url": url}, timeout=12.0)
        if r.status_code == 200:
            data = (r.json() or {}).get("data") or {}
            res_u = str(data.get("url") or "").strip()
            t_raw = str(data.get("title") or "").strip()
            if t_raw and "flipkart" not in t_raw.lower()[:12]:
                discovered_title = re.sub(r"\s*[-|:]\s*(?:Buy|Flipkart).*$", "", t_raw, flags=re.IGNORECASE).strip()
            if res_u:
                nc = _normalize_store_url(res_u, platform)
                if nc and not _is_short_link(nc) and detect_platform(nc):
                    return nc, discovered_title
    except Exception:
        pass

    return "", discovered_title


def _extract_first_flipkart_pdp_from_search(html_text: str) -> str:
    """Extracts the top product PDP URL from a Flipkart search results HTML page."""
    if not html_text:
        return ""
    m = re.search(r'href="(/[^"\s<>]+/p/itm[a-zA-Z0-9]+[^"\s<>]*)"', html_text)
    if m:
        rel = html_lib.unescape(m.group(1))
        return _normalize_store_url(f"https://www.flipkart.com{rel}", "flipkart")
    m_js = re.search(r'"(?:baseUrl|url)"\s*:\s*"(/[^"\\]+/p/itm[a-zA-Z0-9]+[^"\\]*)"', html_text)
    if m_js:
        rel = html_lib.unescape(m_js.group(1))
        return _normalize_store_url(f"https://www.flipkart.com{rel}", "flipkart")
    m2 = re.search(r'https?://www\.flipkart\.com/[^"\'\s<>]+/p/itm[a-zA-Z0-9]+[^"\'\s<>]*', html_text)
    if m2:
        return _normalize_store_url(html_lib.unescape(m2.group(0)), "flipkart")
    return ""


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
            resp = await client.get(norm_in, headers=hdrs, follow_redirects=True, timeout=12.0)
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

    # Stage 4: ScraperAPI Redirect Resolver
    for key in _rotate_keys(scraperapi_keys or [])[:2]:
        for dev in ("desktop", "mobile"):
            try:
                resp = await client.get(
                    "https://api.scraperapi.com",
                    params={
                        "api_key": key,
                        "url": norm_in,
                        "device_type": dev,
                        "follow_redirect": "false",
                    },
                    timeout=25.0,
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


async def _record_sapi_credits(key: str, before_info: Dict[str, Any], params: Dict[str, Any]) -> Tuple[int, str]:
    masked = mask_api_key(key)
    before_rem = before_info["remaining"] if before_info.get("ok") else _KEY_LAST_REMAINING.get(key)
    after_info = await check_scraperapi_key_detail(key)
    after_rem = after_info["remaining"] if after_info.get("ok") else None
    lim = after_info.get("limit") or before_info.get("limit") or 5000
    if before_rem is not None and after_rem is not None:
        cr_used = max(0, before_rem - after_rem)
    else:
        cr_used = _estimate_sapi_credits(params)
    if after_rem is not None:
        _KEY_LAST_REMAINING[key] = after_rem
        note = f"Key {masked} · -{cr_used} cr · Left: {after_rem:,}/{lim:,}"
    else:
        note = f"Key {masked} · ~{cr_used} cr"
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
        before_info = await check_scraperapi_key_detail(key)
        if before_info.get("ok") and before_info.get("remaining", 0) <= 0:
            continue
        param_variants = [
            {"api_key": key, "asin": asin, "tld": "in"},
            {"api_key": key, "asin": asin, "country_code": "in", "tld": "in"},
        ]
        for params in param_variants:
            try:
                resp = await client.get(
                    "https://api.scraperapi.com/structured/amazon/product",
                    params=params,
                    timeout=45.0,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict) and (data.get("name") or data.get("pricing")):
                        cr_used, cr_note = await _record_sapi_credits(key, before_info, params)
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
            async with httpx.AsyncClient(proxy=px, follow_redirects=True, timeout=14.0, verify=False) as pc:
                resp = await pc.get(target_url, headers=_BROWSER_HEADERS)
                eff_u = _normalize_store_url(str(resp.url) or target_url, platform)
                if resp.status_code == 200 and not _is_blocked_html(platform, resp.text):
                    return resp.text, eff_u, f"proxy:{mask_proxy_label(px)}", 0, f"Proxy {mask_proxy_label(px)} (0 cr)", ""
                traces.append(f"px:{resp.status_code}")
        except Exception:
            traces.append("px:err")

    # 2. Direct fetch (0 credits)
    try:
        client = _get_http_client()
        resp = await client.get(target_url, headers=_BROWSER_HEADERS, follow_redirects=True, timeout=12.0)
        eff_u = _normalize_store_url(str(resp.url) or target_url, platform)
        if resp.status_code == 200 and not _is_blocked_html(platform, resp.text):
            return resp.text, eff_u, "direct_html", 0, "Direct (0 cr)", ""
        traces.append(f"direct:{resp.status_code}")
    except Exception:
        traces.append("direct:err")

    # 3. ScraperAPI Key Pool — Free-plan compatible, cost-escalating cascade
    keys = _rotate_keys(scraperapi_keys or [])
    if not keys:
        return None, target_url, "failed", 0, "", f"No ScraperAPI keys ({' | '.join(traces)})"

    client = _get_http_client()
    if platform == "flipkart":
        modes: List[Tuple[str, Dict[str, str], float]] = [
            ("sapi_desktop", {"device_type": "desktop", "retry_404": "true", "follow_redirect": "true"}, 38.0),
            ("sapi_mobile", {"device_type": "mobile", "retry_404": "true", "follow_redirect": "true"}, 38.0),
            ("sapi_premium", {"premium": "true", "device_type": "desktop", "retry_404": "true", "follow_redirect": "true"}, 50.0),
            ("sapi_prem_render", {"premium": "true", "render": "true", "device_type": "desktop", "follow_redirect": "true"}, 68.0),
        ]
    elif platform == "myntra":
        modes = [
            ("sapi_desktop", {"device_type": "desktop", "follow_redirect": "true"}, 38.0),
            ("sapi_premium", {"premium": "true", "device_type": "desktop", "follow_redirect": "true"}, 50.0),
            ("sapi_prem_render", {"premium": "true", "render": "true", "device_type": "desktop", "follow_redirect": "true"}, 68.0),
        ]
    else:
        modes = [
            ("sapi_desktop", {"device_type": "desktop", "follow_redirect": "true"}, 38.0),
            ("sapi_mobile", {"device_type": "mobile", "follow_redirect": "true"}, 38.0),
            ("sapi_premium", {"premium": "true", "device_type": "desktop", "follow_redirect": "true"}, 50.0),
        ]

    # Pick first healthy key (up to 2 keys if a key is exhausted/401)
    for key in keys[:2]:
        masked = mask_api_key(key)
        before_info = await check_scraperapi_key_detail(key)
        if before_info.get("ok") and before_info.get("remaining", 0) <= 0:
            traces.append(f"{masked}:0cr")
            continue

        key_dead = False
        for mode_name, mode_params, req_timeout in modes:
            params = {"api_key": key, "url": target_url, **mode_params}
            try:
                resp = await client.get("https://api.scraperapi.com", params=params, timeout=req_timeout)
                body = resp.text or ""
                sa_final = resp.headers.get("sa-final-url") or resp.headers.get("x-final-url") or ""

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

                if resp.status_code == 401:
                    traces.append(f"{mode_name}:401")
                    key_dead = True
                    break
                if resp.status_code == 403 and ("credit" in body.lower() or "exhausted" in body.lower() or "plan" in body.lower()):
                    traces.append(f"{mode_name}:403(plan)")
                    continue

                if resp.status_code == 200 and not _is_blocked_html(platform, body):
                    cr_used, cr_note = await _record_sapi_credits(key, before_info, params)
                    eff_u = _normalize_store_url(sa_final, platform) if (sa_final and detect_platform(sa_final)) else target_url
                    return body, eff_u, f"{mode_name}_{platform}", cr_used, cr_note, ""

                traces.append(f"{mode_name}:{resp.status_code}({len(body)}B)")
            except Exception as exc:
                traces.append(f"{mode_name}:{type(exc).__name__}")

        if not key_dead:
            # Don't burn a second healthy key repeating the exact same 404/blocked URL
            break

    return None, target_url, "failed", 0, "", " | ".join(traces[-5:])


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
    cust = data.get("customization_options") or {}
    if isinstance(cust, dict):
        for k, opts in cust.items():
            if "size" in k.lower() and isinstance(opts, list):
                for o in opts[:15]:
                    if isinstance(o, dict) and o.get("value"):
                        sizes.append({"size": str(o["value"])[:14], "in_stock": True})
    if not sizes:
        sizes = [{"size": "One Size", "in_stock": not is_unavail and price > 0}]

    if not title and price <= 0:
        return None

    return _finalize_product(
        platform="amazon",
        sku=f"amz_{asin.upper()}",
        url=f"https://www.amazon.in/dp/{asin.upper()}",
        brand=brand or (title.split()[0] if title else "Amazon"),
        title=title,
        mrp=mrp,
        current_price=price,
        image_url=image_url,
        sizes=sizes,
        coupons=[],
        color="",
        colors=[],
        source="scraperapi_amazon_structured",
        credits_used=credits_used,
        credit_note=credit_note,
    )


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
        for li in soup.select("#variation_size_name li"):
            txt = _clean_html_text(li.get_text(" ", strip=True))
            if not txt:
                continue
            cls = " ".join(li.get("class") or []).lower()
            sizes.append({"size": txt[:14], "in_stock": "swatchunavailable" not in cls})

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

    color_el = soup.select_one("#variation_color_name .selection")
    color = _clean_html_text(color_el.get_text(" ", strip=True)) if color_el else ""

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
        colors=[],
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
            if not title and isinstance(titles, dict):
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

    page_txt_low = soup.get_text(" ", strip=True).lower()
    if any(w in page_txt_low for w in ("currently out of stock", "sold out", "this item is currently out of stock", "coming soon")):
        is_oos = True

    for a in soup.select("a[id^='swatch-']"):
        sz_txt = _clean_html_text(a.get_text(" ", strip=True))
        if sz_txt and len(sz_txt) <= 12:
            cls = " ".join(a.get("class") or []).lower()
            sizes.append({"size": sz_txt, "in_stock": ("disabled" not in cls and "out" not in cls)})

    if not sizes:
        sizes = [{"size": "One Size", "in_stock": not is_oos and price > 0}]

    if not title and price <= 0:
        return None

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
        color="",
        colors=[],
        source=source,
        credits_used=credits_used,
        credit_note=credit_note,
    )


# ==================== MYNTRA PARSER ====================
def parse_myntra_html(html_text: str, url: str, source: str = "myntra", credits_used: int = 0, credit_note: str = "") -> Optional[Dict[str, Any]]:
    m_id = re.search(r"/(\d{5,12})(?:/buy|\?|$)", url)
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

        for col in (pdp.get("colours") or []):
            if not isinstance(col, dict):
                continue
            cid = str(col.get("id") or "")
            cname = str(col.get("label") or col.get("baseColour") or cid).strip()
            if cid:
                colors.append({"sku": f"myn_{cid}", "color": cname, "url": f"https://www.myntra.com/{cid}"})

        seen_cpn = set()

        def _add_myntra_cpn(code: str, desc: str = "", best_p: int = 0, flat_d: int = 0, min_ord: int = 0) -> None:
            c = (code or "").strip().upper()
            if not c or len(c) < 3 or c in seen_cpn:
                return
            seen_cpn.add(c)
            d_parts = []
            if desc:
                d_parts.append(_clean_html_text(desc))
            if flat_d > 0 and "off" not in desc.lower():
                d_parts.append(f"Rs. {flat_d} off")
            if min_ord > 0 and "minimum" not in desc.lower() and "above" not in desc.lower() and "min" not in desc.lower():
                d_parts.append(f"on min order Rs. {min_ord}")
            coupons.append({
                "code": c,
                "description": " · ".join(d_parts) or f"Myntra coupon {c}",
                "best_price": best_p if (0 < best_p < price) else 0,
                "flat_discount": flat_d if (0 < flat_d < price) else 0,
                "max_saving": flat_d if (0 < flat_d < price) else 0,
            })

        # Source A: pdpData.couponData (Myntra's primary 2025/2026 coupon object)
        cdata = pdp.get("couponData") or pdp.get("coupon")
        if isinstance(cdata, dict):
            cdesc_obj = cdata.get("couponDescription") or cdata.get("coupon_description") or {}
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
                or cdata.get("bestPrice")
                or cdata.get("best_price")
            )
            c_disc = _parse_int(
                cdata.get("couponDiscount")
                or cdata.get("coupon_discount")
                or cdata.get("discount")
            )
            c_min = _parse_int(cdata.get("minOrderValue") or cdata.get("minimumOrder") or cdata.get("minOrder"))
            c_txt = str(cdesc_obj.get("description") or cdata.get("description") or "")
            if c_code:
                _add_myntra_cpn(c_code, c_txt, best_p=c_bp, flat_d=c_disc, min_ord=c_min)

        # Source B: pdpData.offers (COUPON / BEST_PRICE / BANK_OFFER entries)
        for off in (pdp.get("offers") or []):
            if not isinstance(off, dict):
                continue
            raw_title = _clean_html_text(str(off.get("title") or ""))
            raw_desc = _clean_html_text(str(off.get("description") or ""))
            raw_details = _clean_html_text(str(off.get("details") or off.get("subtitle") or ""))
            combo_txt = " ".join(x for x in (raw_title, raw_desc, raw_details) if x)
            code = str(off.get("couponCode") or off.get("code") or "").strip()
            if not code:
                m_c = re.search(r"(?:coupon\s*code|use\s*code|code)\s*[:\-]?\s*([A-Z0-9]{4,20})", combo_txt, re.IGNORECASE)
                if m_c:
                    code = m_c.group(1)
            off_bp = _parse_int(off.get("bestPrice") or off.get("discountedPrice") or off.get("best_price"))
            if off_bp <= 0:
                m_bp = re.search(r"best\s*price\s*[:\-]?\s*(?:rs\.?|₹)\s*([\d,]+)", combo_txt, re.IGNORECASE)
                if m_bp:
                    off_bp = _parse_int(m_bp.group(1))
            off_disc = _parse_int(off.get("discount") or off.get("maxDiscount") or off.get("saving") or off.get("couponDiscount"))
            if off_disc <= 0 and off_bp > 0 and off_bp < price:
                off_disc = price - off_bp
            if code:
                _add_myntra_cpn(code, combo_txt, best_p=off_bp, flat_d=off_disc)

        # Source C: Deep JSON scan inside pdpData for nested couponCode / bestPrice
        if not coupons:
            raw_pdp = json.dumps(pdp)
            m_cc = re.search(r'"(?:couponCode|coupon_code)"\s*:\s*"([A-Z0-9_-]{4,22})"', raw_pdp)
            if m_cc:
                c_code = m_cc.group(1)
                m_bp = re.search(r'"(?:bestPrice|best_price)"\s*:\s*"?(?:₹|Rs\.?\s*)?(\d{2,7})"?', raw_pdp)
                m_cd = re.search(r'"(?:couponDiscount|coupon_discount)"\s*:\s*(\d{1,6})', raw_pdp)
                bp_v = int(m_bp.group(1)) if m_bp else 0
                cd_v = int(m_cd.group(1)) if m_cd else 0
                _add_myntra_cpn(c_code, f"Best price coupon {c_code}", best_p=bp_v, flat_d=cd_v)

    # Source D: Visible HTML fallback for Myntra Best Price / Coupon Code
    if not coupons and price > 0:
        m_hc = re.search(r"(?:Coupon\s*code|Use\s*code)\s*[:\-]?\s*([A-Z0-9]{4,20})", html_text, re.IGNORECASE)
        if m_hc:
            hc = m_hc.group(1).upper()
            m_hbp = re.search(r"Best\s*Price\s*[:\-]?\s*(?:Rs\.?|₹)\s*([\d,]+)", html_text, re.IGNORECASE)
            bp_v = _parse_int(m_hbp.group(1)) if m_hbp else 0
            m_hd = re.search(r"(?:Extra|Flat|Save)\s*(?:Rs\.?|₹)\s*([\d,]+)\s*Off", html_text, re.IGNORECASE)
            hd_v = _parse_int(m_hd.group(1)) if m_hd else (price - bp_v if (0 < bp_v < price) else 0)
            coupons.append({
                "code": hc,
                "description": f"Rs. {hd_v} off" if hd_v > 0 else f"Myntra coupon {hc}",
                "best_price": bp_v if (0 < bp_v < price) else 0,
                "flat_discount": hd_v if (0 < hd_v < price) else 0,
                "max_saving": hd_v if (0 < hd_v < price) else 0,
            })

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
) -> Dict[str, Any]:
    """Routes any Ajio / Amazon / Flipkart / Myntra URL to its specialized live scraper."""
    platform = detect_platform(url)
    if not platform:
        raise ValueError("Unsupported store URL. Supported: Ajio, Amazon, Flipkart, Myntra.")

    if platform == "ajio":
        data = await fetch_ajio_product(url, scraperapi_keys=scraperapi_keys, proxies=proxies)
        data["platform"] = "ajio"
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
    if platform == "flipkart" and _is_short_link(expanded_url) and eff_hint:
        search_u = f"https://www.flipkart.com/search?{urlencode({'q': eff_hint})}"
        s_html, _, _, _, _, _ = await _fetch_html_multi(
            platform="flipkart",
            url=search_u,
            scraperapi_keys=scraperapi_keys,
            proxies=proxies,
        )
        found_pdp = _extract_first_flipkart_pdp_from_search(s_html or "")
        if found_pdp:
            expanded_url = found_pdp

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
    if not html_text:
        raise RuntimeError(
            f"{get_platform_meta(platform)['name']} fetch failed ({last_err or 'blocked'}). "
            f"Check Bot Logs or try full product URL."
        )

    if platform == "amazon":
        parsed = parse_amazon_html(html_text, eff_url, source=source, credits_used=cr_used, credit_note=cr_note)
    elif platform == "flipkart":
        parsed = parse_flipkart_html(html_text, eff_url, source=source, credits_used=cr_used, credit_note=cr_note)
    elif platform == "myntra":
        parsed = parse_myntra_html(html_text, eff_url, source=source, credits_used=cr_used, credit_note=cr_note)
    else:
        parsed = None

    if not parsed:
        raise RuntimeError(
            f"{get_platform_meta(platform)['name']} page loaded ({source}, {len(html_text)}B) but price/title not found."
        )
    return parsed
