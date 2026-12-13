"""
ShopPulse Pro — Production Multi-Platform Scraper Engine (v2.0)
Supports: Ajio · Amazon India · Flipkart · Myntra
- Smart short-link resolver (dl.flipkart.com/s/..., amzn.in, fkrt.it, myntr.it, ajiio.in)
- Amazon Official ScraperAPI Structured JSON Endpoint + HTML fallback
- Flipkart 4-layer parser (JSON-LD + __INITIAL_STATE__ + OG/Canonical + Regex) + Mobile/Render bypass
- Myntra __myx JSON + Colours + Sizes + JSON-LD fallback
- Proxy-first (0 credits) -> Direct -> ScraperAPI Desktop (1 cr) -> ScraperAPI Mobile (1 cr) -> JS Render
"""
import asyncio
import hashlib
import html as html_lib
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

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


def _extract_redirect_url_from_html(html_text: str, platform: str) -> str:
    """Extracts a real full PDP URL from short-link HTML redirect stubs (meta refresh / JS / canonical / intent)."""
    if not html_text:
        return ""
    patterns = []
    if platform == "flipkart":
        patterns = [
            r'https?://(?:www\.|m\.)?flipkart\.com/[^"\'\s<>]+/p/itm[a-zA-Z0-9]+[^"\'\s<>]*',
            r'https?://(?:www\.|m\.)?flipkart\.com/[^"\'\s<>]*pid=[A-Z0-9]+[^"\'\s<>]*',
        ]
    elif platform == "amazon":
        patterns = [
            r'https?://(?:www\.|m\.)?amazon\.in/[^"\'\s<>]*/(?:dp|gp/product)/[A-Z0-9]{10}[^"\'\s<>]*',
        ]
    elif platform == "myntra":
        patterns = [
            r'https?://(?:www\.)?myntra\.com/[^"\'\s<>]*/\d{5,12}(?:/buy)?[^"\'\s<>]*',
        ]
    for pat in patterns:
        m = re.search(pat, html_text, re.IGNORECASE)
        if m:
            found = html_lib.unescape(unquote(m.group(0))).rstrip("\\\"'")
            return found
    return ""


def _is_short_link(url: str) -> bool:
    host = (urlparse(url or "").netloc or "").lower()
    return any(
        d in host
        for d in ("dl.flipkart.com", "fkrt.", "amzn.in", "amzn.to", "a.co", "myntr.it", "myntra.app.link")
    )


async def _expand_short_url(url: str, platform: str, proxies: Optional[List[str]] = None) -> str:
    """Expands short store links (dl.flipkart.com/s/..., amzn.in, fkrt.it, myntr.it) via Direct -> Proxy."""
    if not _is_short_link(url):
        return url

    client = _get_http_client()
    for hdrs in (_MOBILE_HEADERS, _BROWSER_HEADERS):
        try:
            resp = await client.get(url, headers=hdrs, follow_redirects=True, timeout=12.0)
            final_u = str(resp.url)
            if final_u and not _is_short_link(final_u) and detect_platform(final_u):
                return final_u
            stub_u = _extract_redirect_url_from_html(resp.text or "", platform)
            if stub_u:
                return stub_u
        except Exception:
            pass

    for px in _rotate_proxies(proxies or [])[:3]:
        try:
            async with httpx.AsyncClient(proxy=px, follow_redirects=True, timeout=12.0, verify=False) as pc:
                resp = await pc.get(url, headers=_MOBILE_HEADERS)
                final_u = str(resp.url)
                if final_u and not _is_short_link(final_u) and detect_platform(final_u):
                    return final_u
                stub_u = _extract_redirect_url_from_html(resp.text or "", platform)
                if stub_u:
                    return stub_u
        except Exception:
            continue
    return url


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
        if len(text) < 4000 and any(m in head for m in ("access denied", "are you a human", "something went wrong", "enable javascript")):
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
    """Uses ScraperAPI's official Structured Amazon Product API (returns clean JSON, zero HTML breakage)."""
    keys = _rotate_keys(scraperapi_keys or [])
    if not keys or not asin:
        return None
    client = _get_http_client()
    for key in keys[:3]:
        params = {
            "api_key": key,
            "asin": asin,
            "country_code": "in",
            "tld": "in",
        }
        try:
            before_info = await check_scraperapi_key_detail(key)
            if before_info.get("ok") and before_info.get("remaining", 0) <= 0:
                continue
            resp = await client.get("https://api.scraperapi.com/structured/amazon/product", params=params, timeout=45.0)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and (data.get("name") or data.get("pricing")):
                    cr_used, cr_note = await _record_sapi_credits(key, before_info, params)
                    return parse_amazon_structured_json(data, asin, credits_used=cr_used, credit_note=cr_note)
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
    Fetches live product HTML with smart short-link redirect following & anti-bot escalation:
      1) User Proxy Pool (0 cr)
      2) Direct lightweight HTTP (0 cr)
      3) ScraperAPI Desktop IN (1 cr)
      4) ScraperAPI Mobile IN (1 cr — much higher success on dl.flipkart.com & Flipkart/Myntra)
      5) ScraperAPI JS Render IN (handles dynamic JS pages, 60s timeout)
    Returns: (html_text, final_url, source_label, credits_used, credit_note, last_err)
    """
    last_err = ""

    # 1. Proxy Pool first (0 credits)
    for px in _rotate_proxies(proxies or [])[:3]:
        try:
            async with httpx.AsyncClient(proxy=px, follow_redirects=True, timeout=14.0, verify=False) as pc:
                resp = await pc.get(url, headers=_BROWSER_HEADERS)
                eff_u = str(resp.url) or url
                if resp.status_code == 200 and not _is_blocked_html(platform, resp.text):
                    return resp.text, eff_u, f"proxy:{mask_proxy_label(px)}", 0, f"Proxy {mask_proxy_label(px)} (0 cr)", ""
                last_err = f"Proxy HTTP {resp.status_code}"
        except Exception as exc:
            last_err = f"Proxy err: {str(exc)[:50]}"

    # 2. Direct fetch (0 credits)
    try:
        client = _get_http_client()
        resp = await client.get(url, headers=_BROWSER_HEADERS, follow_redirects=True, timeout=12.0)
        eff_u = str(resp.url) or url
        if resp.status_code == 200 and not _is_blocked_html(platform, resp.text):
            return resp.text, eff_u, "direct_html", 0, "Direct (0 cr)", ""
        last_err = f"Direct HTTP {resp.status_code}"
    except Exception as exc:
        last_err = f"Direct err: {str(exc)[:50]}"

    # 3. ScraperAPI Key Pool (smart mode cascade)
    keys = _rotate_keys(scraperapi_keys or [])
    if not keys:
        return None, url, "failed", 0, "", f"No ScraperAPI keys set ({last_err})"

    client = _get_http_client()
    if platform == "flipkart":
        # Mobile & Desktop first (1 cr each), then JS render (60s)
        modes: List[Tuple[str, Dict[str, str], float]] = [
            ("sapi_in_mobile", {"country_code": "in", "device_type": "mobile", "follow_redirect": "true"}, 40.0),
            ("sapi_in_desktop", {"country_code": "in", "device_type": "desktop", "follow_redirect": "true"}, 40.0),
            ("sapi_in_render", {"country_code": "in", "device_type": "desktop", "render": "true", "follow_redirect": "true"}, 65.0),
        ]
    else:
        modes = [
            ("sapi_in_desktop", {"country_code": "in", "device_type": "desktop", "follow_redirect": "true"}, 40.0),
            ("sapi_in_mobile", {"country_code": "in", "device_type": "mobile", "follow_redirect": "true"}, 40.0),
            ("sapi_in_render", {"country_code": "in", "device_type": "desktop", "render": "true", "follow_redirect": "true"}, 65.0),
        ]

    target_url = url
    for key in keys[:3]:
        masked = mask_api_key(key)
        before_info = await check_scraperapi_key_detail(key)
        if before_info.get("ok") and before_info.get("remaining", 0) <= 0:
            last_err = f"Key {masked} exhausted"
            continue

        for mode_name, mode_params, req_timeout in modes:
            params = {"api_key": key, "url": target_url, **mode_params}
            try:
                resp = await client.get("https://api.scraperapi.com", params=params, timeout=req_timeout)
                body = resp.text or ""
                sa_final = resp.headers.get("sa-final-url") or resp.headers.get("x-final-url") or ""

                # If a short link returned an HTML redirect stub, extract real URL and immediately re-fetch it!
                if _is_short_link(target_url):
                    stub_u = _extract_redirect_url_from_html(body, platform)
                    if stub_u and not _is_short_link(stub_u):
                        target_url = stub_u
                        params["url"] = target_url
                        resp = await client.get("https://api.scraperapi.com", params=params, timeout=req_timeout)
                        body = resp.text or ""
                        sa_final = resp.headers.get("sa-final-url") or target_url

                if resp.status_code == 200 and not _is_blocked_html(platform, body):
                    cr_used, cr_note = await _record_sapi_credits(key, before_info, params)
                    eff_u = sa_final if (sa_final and detect_platform(sa_final)) else target_url
                    return body, eff_u, f"{mode_name}_{platform}", cr_used, cr_note, ""
                last_err = f"{mode_name} HTTP {resp.status_code} (len={len(body)})"
            except Exception as exc:
                last_err = f"{mode_name} err: {str(exc)[:60]}"

    return None, target_url, "failed", 0, "", last_err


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
    idx = text.find(marker)
    if idx == -1:
        return None
    start = text.find("{", idx + len(marker))
    if start == -1:
        return None
    depth = 0
    in_str = False
    esc = False
    for i in range(start, min(len(text), start + 700000)):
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


# ==================== FLIPKART 4-LAYER PARSER ====================
def parse_flipkart_html(html_text: str, url: str, source: str = "flipkart", credits_used: int = 0, credit_note: str = "") -> Optional[Dict[str, Any]]:
    soup = BeautifulSoup(html_text, "html.parser")

    # Prefer canonical Flipkart URL when present (turns dl.flipkart.com/s/... into clean www.flipkart.com/.../p/...)
    canon_el = soup.find("link", rel="canonical")
    canon_href = (canon_el.get("href") or "").strip() if canon_el else ""
    if canon_href and "flipkart.com" in canon_href.lower():
        eff_url = canon_href
    else:
        eff_url = url.split("&otracker")[0]

    parsed = urlparse(eff_url)
    qs = parse_qs(parsed.query)
    pid = (qs.get("pid") or [""])[0]
    if not pid:
        m_pid = re.search(r'"pid"\s*:\s*"([A-Z0-9]{10,24})"', html_text)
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

    # Layer 2: Embedded __INITIAL_STATE__ JSON
    state_obj = _extract_balanced_json(html_text, "window.__INITIAL_STATE__ =")
    if isinstance(state_obj, dict):
        raw_st = json.dumps(state_obj)
        if price <= 0:
            for pat in (
                r'"finalPrice"\s*:\s*\{\s*"[^"]*"\s*:\s*[^,}]*,\s*"value"\s*:\s*(\d+)',
                r'"finalPrice"\s*:\s*\{\s*"value"\s*:\s*(\d+)',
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

        for off in (pdp.get("offers") or []):
            if not isinstance(off, dict):
                continue
            code = str(off.get("couponCode") or off.get("code") or "").strip()
            desc = _clean_html_text(str(off.get("title") or off.get("description") or ""))
            if code:
                coupons.append({"code": code, "description": desc})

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
) -> Dict[str, Any]:
    """Routes any Ajio / Amazon / Flipkart / Myntra URL to its specialized live scraper."""
    platform = detect_platform(url)
    if not platform:
        raise ValueError("Unsupported store URL. Supported: Ajio, Amazon, Flipkart, Myntra.")

    if platform == "ajio":
        data = await fetch_ajio_product(url, scraperapi_keys=scraperapi_keys, proxies=proxies)
        data["platform"] = "ajio"
        return data

    # Expand short links (dl.flipkart.com/s/..., amzn.in, fkrt.it, myntr.it)
    expanded_url = await _expand_short_url(url, platform=platform, proxies=proxies)
    platform = detect_platform(expanded_url) or platform

    # Fast-path for Amazon India: ScraperAPI's official Structured Amazon Product API (100% JSON!)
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
