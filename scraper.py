import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse
import httpx

COOKIES_FILE = os.getenv("AJIO_COOKIES_FILE", "ajio_cookies.json")

DEFAULT_DELIVERY_FEE = int(os.getenv("AJIO_DELIVERY_FEE", "99"))
DEFAULT_FREE_DELIVERY_MIN = int(os.getenv("AJIO_FREE_DELIVERY_MIN", "799"))
DEFAULT_PLATFORM_FEE = int(os.getenv("AJIO_PLATFORM_FEE", "19"))

# Supports Ajio web links AND all Ajio mobile app share links (ajioapps.onelink.me, ajio.page.link, ajiio.in)
AJIO_URL_REGEX = re.compile(
    r"https?://(?:www\.)?(?:ajio\.com|ajioapps\.onelink\.me|ajio\.page\.link|ajiio\.in)/[^\s<>\"']+",
    re.IGNORECASE,
)

# Stores last raw QuickCommerceAPI response keys for /debug_last
LAST_RAW_DEBUG: Dict[str, Any] = {}


def extract_all_ajio_urls(text: str) -> List[str]:
    raw = AJIO_URL_REGEX.findall(text or "")
    seen = set()
    cleaned = []
    for u in raw:
        u = u.rstrip(".,);!?")
        if u not in seen:
            seen.add(u)
            cleaned.append(u)
    return cleaned


def _clean_ajio_url(url: str) -> str:
    """Extracts clean canonical https://www.ajio.com/.../p/<sku> from deep-link params or tracking URLs."""
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    for param in ("deep_link_value", "af_android_url", "af_web_dp", "url"):
        if param in qs and qs[param]:
            candidate = unquote(qs[param][0])
            if "ajio.com" in candidate.lower() and "/p/" in candidate:
                return candidate.split("?")[0]
    if "ajio.com" in parsed.netloc.lower() and "/p/" in parsed.path:
        return f"https://www.ajio.com{parsed.path}"
    return url


async def resolve_short_url(url: str) -> str:
    """Expands Ajio app share links (ajioapps.onelink.me / ajio.page.link / ajiio.in) into clean ajio.com/p/... URL."""
    cleaned = _clean_ajio_url(url)
    if "ajio.com" in cleaned.lower() and "/p/" in cleaned:
        return cleaned

    try:
        async with httpx.AsyncClient(
            timeout=18.0,
            follow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Linux; Android 14; Pixel 8) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Mobile Safari/537.36"
                )
            },
        ) as client:
            resp = await client.get(url)
            final_url = _clean_ajio_url(str(resp.url))
            if "ajio.com" in final_url.lower() and "/p/" in final_url:
                return final_url
            # Some OneLink pages embed the target URL in HTML/JS
            m = re.search(r"https?://(?:www\.)?ajio\.com/[^\"'\\s<>]+/p/[a-zA-Z0-9_-]+", resp.text)
            if m:
                return m.group(0).split("?")[0]
            return final_url
    except Exception:
        return cleaned


def extract_ajio_sku(url: str) -> str:
    m = re.search(r"/p/([a-zA-Z0-9_-]+)", url)
    if m:
        return m.group(1)
    clean = url.split("?")[0].rstrip("/")
    return clean.split("/")[-1] or "unknown_sku"


def extract_url_slug_query(url: str) -> str:
    m = re.search(r"ajio\.com/([^/?#]+)/p/", url, re.I)
    if not m:
        return ""
    words = [w for w in re.split(r"[-_]+", m.group(1)) if w and not w.isdigit()]
    return " ".join(words[:7])


def load_saved_cookies() -> List[Dict[str, Any]]:
    env_cookies = os.getenv("AJIO_COOKIES_JSON", "").strip()
    if env_cookies:
        try:
            data = json.loads(env_cookies)
            if isinstance(data, list):
                return data
        except Exception:
            pass
    if os.path.exists(COOKIES_FILE):
        try:
            with open(COOKIES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return data
        except Exception:
            pass
    return []


def save_cookies(cookies: List[Dict[str, Any]]) -> None:
    with open(COOKIES_FILE, "w", encoding="utf-8") as f:
        json.dump(cookies, f, indent=2)


def clear_cookies() -> None:
    if os.path.exists(COOKIES_FILE):
        try:
            os.remove(COOKIES_FILE)
        except Exception:
            pass


def _cookies_to_header(cookies: List[Dict[str, Any]]) -> str:
    return "; ".join(
        f"{c['name']}={c['value']}"
        for c in cookies
        if isinstance(c, dict) and c.get("name") and c.get("value") is not None
    )


def _parse_int(val: Any) -> int:
    if val is None:
        return 0
    if isinstance(val, (int, float)):
        return int(round(val))
    digits = re.sub(r"[^\d.]", "", str(val))
    try:
        return int(round(float(digits))) if digits else 0
    except Exception:
        return 0


def _estimate_coupon_savings(selling_price: int, coupon: Dict[str, Any]) -> int:
    bp = _parse_int(coupon.get("best_price"))
    if 0 < bp < selling_price:
        return selling_price - bp

    desc = str(coupon.get("description") or "")
    min_match = re.search(r"(?:min(?:imum)?|above|orders?\s+of)\s*(?:rs\.?|₹)?\s*([\d,]+)", desc, re.I)
    if min_match:
        min_cart = _parse_int(min_match.group(1))
        if min_cart > selling_price:
            return 0

    pct_match = re.search(r"(\d{1,2})\s*%\s*off", desc, re.I)
    if pct_match:
        pct = int(pct_match.group(1))
        disc = int(round(selling_price * (pct / 100.0)))
        cap_match = re.search(r"(?:up\s*to|max(?:imum)?)\s*(?:rs\.?|₹)?\s*([\d,]+)", desc, re.I)
        if cap_match:
            cap = _parse_int(cap_match.group(1))
            if cap > 0:
                disc = min(disc, cap)
        return min(disc, selling_price)

    flat_match = re.search(r"(?:flat|save|get)\s*(?:rs\.?|₹)\s*([\d,]+)\s*off", desc, re.I)
    if flat_match:
        return min(_parse_int(flat_match.group(1)), selling_price)

    return 0


def calculate_final_bill(
    selling_price: int,
    coupons: List[Dict[str, Any]],
    delivery_fee_cfg: int = DEFAULT_DELIVERY_FEE,
    free_delivery_min: int = DEFAULT_FREE_DELIVERY_MIN,
    platform_fee_cfg: int = DEFAULT_PLATFORM_FEE,
    apply_new30: bool = False,
) -> Dict[str, Any]:
    best_code = ""
    best_savings = 0
    best_desc = ""
    for c in coupons or []:
        sav = _estimate_coupon_savings(selling_price, c)
        if sav > best_savings:
            best_savings = sav
            best_code = str(c.get("code") or "OFFER")
            best_desc = str(c.get("description") or "")

    # Optional NEW30 simulator (30% off up to ₹300 on ₹1,000+)
    if apply_new30 and selling_price >= 1000:
        new30_sav = min(300, int(round(selling_price * 0.30)))
        if new30_sav > best_savings:
            best_savings = new30_sav
            best_code = "NEW30 (Est.)"
            best_desc = "30% off up to ₹300 on ₹1,000+ (New Account)"

    discounted_subtotal = max(0, selling_price - best_savings)
    delivery_fee = 0 if discounted_subtotal >= free_delivery_min else delivery_fee_cfg
    platform_fee = platform_fee_cfg
    final_payable = discounted_subtotal + delivery_fee + platform_fee

    return {
        "selling_price": selling_price,
        "best_coupon_code": best_code,
        "best_coupon_desc": best_desc,
        "best_coupon_savings": best_savings,
        "discounted_subtotal": discounted_subtotal,
        "delivery_fee": delivery_fee,
        "free_delivery_min": free_delivery_min,
        "platform_fee": platform_fee,
        "final_payable": final_payable,
    }


def _extract_coupons_from_json(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    coupons: List[Dict[str, Any]] = []
    seen = set()
    for key in ("potentialPromotions", "promotions", "offers", "coupons", "bankOffers", "bank_offers", "discounts"):
        items = data.get(key)
        if isinstance(items, str) and items.strip():
            if items[:30] not in seen:
                seen.add(items[:30])
                coupons.append({"code": "AJIO_OFFER", "description": items.strip(), "best_price": 0})
        elif isinstance(items, list):
            for item in items:
                if isinstance(item, str) and item.strip():
                    if item[:30] not in seen:
                        seen.add(item[:30])
                        code_m = re.search(r"(?:code|use)\s+([A-Z0-9]{4,15})", item, re.I)
                        coupons.append({
                            "code": code_m.group(1).upper() if code_m else "AJIO_OFFER",
                            "description": item.strip(),
                            "best_price": 0,
                        })
                elif isinstance(item, dict):
                    code = str(
                        item.get("code")
                        or item.get("couponCode")
                        or item.get("coupon_code")
                        or item.get("promoCode")
                        or item.get("title")
                        or ""
                    ).strip()
                    desc = str(
                        item.get("description")
                        or item.get("message")
                        or item.get("offerDescription")
                        or item.get("text")
                        or ""
                    ).strip()
                    best_price = _parse_int(item.get("bestPrice") or item.get("offerPrice") or item.get("best_price"))
                    dedup = code or desc[:32]
                    if (code or desc) and dedup not in seen:
                        seen.add(dedup)
                        coupons.append(
                            {
                                "code": code or "AJIO_OFFER",
                                "description": desc or "Applicable Ajio offer",
                                "best_price": best_price,
                            }
                        )
    return coupons


def _extract_sizes_from_json(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    sizes: List[Dict[str, Any]] = []
    seen = set()
    for key in ("variantOptions", "sizes", "variants", "available_sizes", "size_options", "options"):
        variants = data.get(key)
        if not isinstance(variants, list):
            continue
        for v in variants:
            if isinstance(v, str) and v.strip():
                lbl = v.strip()
                if lbl not in seen:
                    seen.add(lbl)
                    sizes.append({"size": lbl, "in_stock": True})
                continue
            if not isinstance(v, dict):
                continue
            label = ""
            for q in v.get("variantOptionQualifiers", []):
                if isinstance(q, dict) and q.get("qualifier") in ("size", "sizeDisplayValue"):
                    label = str(q.get("value") or "").strip()
            if not label:
                label = str(
                    v.get("scDisplaySize")
                    or v.get("size")
                    or v.get("label")
                    or v.get("value")
                    or v.get("name")
                    or ""
                ).strip()
            if not label or label in seen:
                continue
            seen.add(label)
            stock = v.get("stock") if isinstance(v.get("stock"), dict) else {}
            status = str(stock.get("stockLevelStatus") or v.get("stockStatus") or v.get("status") or "").lower()
            qty = _parse_int(stock.get("stockLevel", v.get("inventory", v.get("quantity", 1 if "out" not in status else 0))))
            avail_flag = v.get("in_stock", v.get("available", v.get("is_available", True)))
            in_stock = bool(avail_flag) and ("out" not in status) and (qty > 0 or status in ("instock", "available", ""))
            sizes.append({"size": label, "in_stock": in_stock})
    return sizes


def _parse_qc_item(item: Dict[str, Any], sku: str) -> Optional[Dict[str, Any]]:
    price = _parse_int(
        item.get("offer_price")
        or item.get("selling_price")
        or item.get("price")
        or item.get("sp")
    )
    if price <= 0:
        return None
    mrp = _parse_int(item.get("mrp") or item.get("original_price")) or price
    return {
        "sku": sku,
        "qc_item_id": str(item.get("item_id") or item.get("id") or item.get("product_id") or ""),
        "brand": str(item.get("brand") or item.get("brand_name") or "Ajio"),
        "title": str(item.get("name") or item.get("title") or f"Ajio Product {sku}"),
        "image_url": str(item.get("image") or item.get("image_url") or ""),
        "current_price": price,
        "mrp": max(mrp, price),
        "sizes": _extract_sizes_from_json(item),
        "coupons": _extract_coupons_from_json(item),
        "source": "quickcommerce_api",
    }


async def check_qc_credits(api_key: str) -> Tuple[bool, str]:
    if not api_key:
        return False, "No API Key configured"
    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.get(
                "https://api.quickcommerceapi.com/v1/credits",
                headers={"X-API-Key": api_key},
            )
            if resp.status_code == 200:
                return True, json.dumps(resp.json())[:180]
            return False, f"HTTP {resp.status_code}: {resp.text[:120]}"
    except Exception as exc:
        return False, str(exc)


async def _fetch_qc_item_details(client: httpx.AsyncClient, headers: dict, item_id: str, sku: str) -> Optional[Dict[str, Any]]:
    if not item_id:
        return None
    try:
        r = await client.get(
            "https://api.quickcommerceapi.com/v1/item",
            headers=headers,
            params={"item_id": item_id, "platform": "Ajio", "lat": "28.6139", "lon": "77.2090"},
        )
        if r.status_code == 200:
            payload = r.json()
            cand = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
            if isinstance(cand, dict):
                LAST_RAW_DEBUG["item_keys"] = list(cand.keys())[:30]
                return _parse_qc_item(cand, sku)
    except Exception:
        pass
    return None


async def _fetch_via_managed_api(
    sku: str, url: str, api_key: str
) -> Tuple[Optional[Dict[str, Any]], str]:
    if not api_key:
        return None, "no_api_key"

    headers = {"X-API-Key": api_key}
    base = "https://api.quickcommerceapi.com"
    last_err = ""
    numeric_sku = sku.split("_")[0]

    async with httpx.AsyncClient(timeout=22.0) as client:
        # 1) Try /v1/item directly with full SKU and numeric SKU (gets sizes + offers!)
        for candidate_id in dict.fromkeys([sku, numeric_sku]):
            detailed = await _fetch_qc_item_details(client, headers, candidate_id, sku)
            if detailed:
                return detailed, ""

        # 2) Search endpoint by SKU, numeric SKU, then URL slug words
        queries = list(dict.fromkeys([q for q in [sku, numeric_sku, extract_url_slug_query(url)] if q]))
        for q_text in queries:
            try:
                r = await client.get(
                    f"{base}/v1/search",
                    headers=headers,
                    params={"q": q_text, "platform": "Ajio", "lat": "28.6139", "lon": "77.2090"},
                )
                if r.status_code in (401, 402, 403):
                    return None, f"QuickCommerceAPI HTTP {r.status_code}: {r.text[:120]}"
                if r.status_code != 200:
                    last_err = f"HTTP {r.status_code}"
                    continue

                payload = r.json()
                items = []
                if isinstance(payload, list):
                    items = payload
                elif isinstance(payload, dict):
                    d = payload.get("data")
                    if isinstance(d, list):
                        items = d
                    elif isinstance(d, dict):
                        items = d.get("products") or d.get("items") or d.get("results") or []
                    else:
                        items = payload.get("products") or payload.get("results") or payload.get("items") or []

                if isinstance(items, list) and items:
                    chosen = items[0]
                    for it in items:
                        if isinstance(it, dict) and (sku.lower() in json.dumps(it).lower() or numeric_sku in json.dumps(it)):
                            chosen = it
                            break
                    if isinstance(chosen, dict):
                        LAST_RAW_DEBUG["search_keys"] = list(chosen.keys())[:30]
                        parsed = _parse_qc_item(chosen, sku)
                        if parsed:
                            # Follow up with /v1/item using returned item_id to enrich sizes & offers!
                            qc_id = parsed.get("qc_item_id", "")
                            if qc_id and (not parsed["sizes"] or not parsed["coupons"]):
                                enriched = await _fetch_qc_item_details(client, headers, qc_id, sku)
                                if enriched:
                                    if enriched["sizes"]:
                                        parsed["sizes"] = enriched["sizes"]
                                    if enriched["coupons"]:
                                        parsed["coupons"] = enriched["coupons"]
                            return parsed, ""
            except Exception as exc:
                last_err = str(exc)

    return None, last_err or "QuickCommerceAPI returned no matching product"


async def _fetch_via_ajio_api(
    sku: str, cookies: List[Dict[str, Any]], proxy_url: str = ""
) -> Optional[Dict[str, Any]]:
    api_url = f"https://www.ajio.com/api/p/{sku}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-IN,en;q=0.9",
        "Referer": f"https://www.ajio.com/p/{sku}",
        "Origin": "https://www.ajio.com",
    }
    cookie_header = _cookies_to_header(cookies)
    if cookie_header:
        headers["Cookie"] = cookie_header

    try:
        client_kwargs: Dict[str, Any] = {"timeout": 20.0, "follow_redirects": True}
        if proxy_url:
            client_kwargs["proxy"] = proxy_url
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(api_url, headers=headers)
            if resp.status_code != 200:
                return None
            data = resp.json()
            if not isinstance(data, dict) or not (data.get("name") or data.get("price")):
                return None
            price_obj = data.get("price") or {}
            mrp_obj = data.get("wasPriceData") or data.get("mrp") or {}
            selling_price = _parse_int(price_obj.get("value") if isinstance(price_obj, dict) else price_obj)
            mrp = _parse_int(mrp_obj.get("value") if isinstance(mrp_obj, dict) else mrp_obj) or selling_price
            images = data.get("images") or []
            img_url = images[0].get("url", "") if (isinstance(images, list) and images and isinstance(images[0], dict)) else ""
            return {
                "sku": sku,
                "brand": str(data.get("brandName") or data.get("fnlColorVariantData", {}).get("brandName") or "Ajio"),
                "title": str(data.get("name") or f"Ajio Product {sku}"),
                "image_url": img_url,
                "current_price": selling_price,
                "mrp": max(mrp, selling_price),
                "sizes": _extract_sizes_from_json(data),
                "coupons": _extract_coupons_from_json(data),
                "source": "ajio_json_api",
            }
    except Exception:
        return None


async def _fetch_via_playwright(
    url: str, sku: str, cookies: List[Dict[str, Any]], proxy_url: str = ""
) -> Optional[Dict[str, Any]]:
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return None

    captured_json: Dict[str, Any] = {}
    try:
        async with async_playwright() as p:
            launch_kwargs: Dict[str, Any] = {
                "headless": True,
                "args": [
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-blink-features=AutomationControlled",
                    "--disable-dev-shm-usage",
                ],
            }
            if proxy_url:
                launch_kwargs["proxy"] = {"server": proxy_url}

            browser = await p.chromium.launch(**launch_kwargs)
            context = await browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                locale="en-IN",
                timezone_id="Asia/Kolkata",
                viewport={"width": 1366, "height": 900},
            )
            await context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
            if cookies:
                safe = [
                    {
                        "name": str(c["name"]),
                        "value": str(c["value"]),
                        "domain": c.get("domain", ".ajio.com"),
                        "path": c.get("path", "/"),
                    }
                    for c in cookies
                    if isinstance(c, dict) and c.get("name") and c.get("value") is not None
                ]
                if safe:
                    await context.add_cookies(safe)

            page = await context.new_page()

            async def on_resp(response):
                if f"/api/p/{sku}" in response.url and response.status == 200:
                    try:
                        captured_json["data"] = await response.json()
                    except Exception:
                        pass

            page.on("response", on_resp)
            await page.goto(url, wait_until="domcontentloaded", timeout=35000)
            await page.wait_for_timeout(3500)

            if "data" in captured_json and isinstance(captured_json["data"], dict):
                data = captured_json["data"]
                price_obj = data.get("price") or {}
                mrp_obj = data.get("wasPriceData") or {}
                selling_price = _parse_int(price_obj.get("value") if isinstance(price_obj, dict) else price_obj)
                mrp = _parse_int(mrp_obj.get("value") if isinstance(mrp_obj, dict) else mrp_obj) or selling_price
                await browser.close()
                return {
                    "sku": sku,
                    "brand": str(data.get("brandName") or "Ajio"),
                    "title": str(data.get("name") or f"Ajio Product {sku}"),
                    "image_url": (data.get("images") or [{}])[0].get("url", "") if data.get("images") else "",
                    "current_price": selling_price,
                    "mrp": max(mrp, selling_price),
                    "sizes": _extract_sizes_from_json(data),
                    "coupons": _extract_coupons_from_json(data),
                    "source": "playwright_intercept",
                }
            await browser.close()
    except Exception:
        return None
    return None




async def check_scraperapi_credits(api_key: str) -> Tuple[bool, str]:
    key = (api_key or "").strip()
    if not key:
        return False, "ScraperAPI Key set nahi hai."
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get("https://api.scraperapi.com/account", params={"api_key": key})
            if resp.status_code == 200:
                d = resp.json()
                used = int(d.get("requestCount", 0) or 0)
                limit = int(d.get("requestLimit", 0) or 0)
                rem = max(0, limit - used)
                return True, f"ScraperAPI: {rem:,} / {limit:,} credits left (Used: {used:,})"
            return False, f"HTTP {resp.status_code}: {resp.text[:160]}"
    except Exception as exc:
        return False, str(exc)


def _parse_ajio_pdp_dict(data: Dict[str, Any], sku: str, source: str) -> Optional[Dict[str, Any]]:
    if not isinstance(data, dict):
        return None
    price_obj = data.get("price") or {}
    mrp_obj = data.get("wasPriceData") or data.get("mrp") or {}
    selling_price = _parse_int(price_obj.get("value") if isinstance(price_obj, dict) else price_obj)
    mrp = _parse_int(mrp_obj.get("value") if isinstance(mrp_obj, dict) else mrp_obj) or selling_price
    if selling_price <= 0:
        return None
    images = data.get("images") or []
    img_url = ""
    if isinstance(images, list) and images and isinstance(images[0], dict):
        img_url = str(images[0].get("url", ""))
    brand = (
        data.get("brandName")
        or (data.get("fnlColorVariantData") or {}).get("brandName")
        or "Ajio"
    )
    return {
        "sku": sku,
        "brand": str(brand),
        "title": str(data.get("name") or f"Ajio Product {sku}"),
        "image_url": img_url,
        "current_price": selling_price,
        "mrp": max(mrp, selling_price),
        "sizes": _extract_sizes_from_json(data),
        "coupons": _extract_coupons_from_json(data),
        "source": source,
    }


def _extract_preloaded_state(html_text: str) -> Optional[Dict[str, Any]]:
    m = re.search(r"window\.__PRELOADED_STATE__\s*=\s*(\{.*?\});\s*</script>", html_text, re.S)
    if not m:
        return None
    try:
        state = json.loads(m.group(1))
        prod = state.get("product") or {}
        if isinstance(prod, dict) and isinstance(prod.get("productDetails"), dict):
            return prod["productDetails"]
    except Exception:
        return None
    return None


async def _fetch_via_scraperapi(
    sku: str, resolved_url: str, scraperapi_key: str, cookies: List[Dict[str, Any]]
) -> Tuple[Optional[Dict[str, Any]], str]:
    """
    Fetches live Ajio product JSON (full sizes, stock, coupons, MRP, selling price)
    using ScraperAPI with Indian IP (country_code=in).
    Tries low-cost JSON API first, then residential Indian IP (premium=true), then PDP HTML.
    """
    api_url = f"https://www.ajio.com/api/p/{sku}"
    cookie_header = _cookies_to_header(cookies)
    base_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-IN,en;q=0.9",
        "Referer": resolved_url or "https://www.ajio.com/",
    }
    if cookie_header:
        base_headers["Cookie"] = cookie_header

    attempts = [
        ("scraperapi_in_json", api_url, {"api_key": scraperapi_key, "url": api_url, "country_code": "in"}, False),
        ("scraperapi_in_premium_json", api_url, {"api_key": scraperapi_key, "url": api_url, "country_code": "in", "premium": "true", "keep_headers": "true"}, True),
        ("scraperapi_in_premium_html", resolved_url, {"api_key": scraperapi_key, "url": resolved_url, "country_code": "in", "premium": "true"}, False),
    ]

    last_err = ""
    async with httpx.AsyncClient(timeout=65.0, follow_redirects=True) as client:
        for label, target, params, send_hdrs in attempts:
            try:
                resp = await client.get(
                    "https://api.scraperapi.com",
                    params=params,
                    headers=base_headers if send_hdrs else None,
                )
                if resp.status_code != 200:
                    last_err = f"{label}: HTTP {resp.status_code}"
                    continue

                text = resp.text or ""
                if "access denied" in text[:1000].lower() or "errors.edgesuite.net" in text[:1000].lower():
                    last_err = f"{label}: Akamai Access Denied"
                    continue

                # Try JSON parse first
                try:
                    data = resp.json()
                    if isinstance(data, dict):
                        LAST_RAW_DEBUG["scraperapi_source"] = label
                        LAST_RAW_DEBUG["scraperapi_keys"] = list(data.keys())[:30]
                        parsed = _parse_ajio_pdp_dict(data, sku, label)
                        if parsed:
                            return parsed, ""
                except Exception:
                    pass

                # Fallback: HTML __PRELOADED_STATE__
                pdp_dict = _extract_preloaded_state(text)
                if pdp_dict:
                    LAST_RAW_DEBUG["scraperapi_source"] = label
                    LAST_RAW_DEBUG["scraperapi_keys"] = list(pdp_dict.keys())[:30]
                    parsed = _parse_ajio_pdp_dict(pdp_dict, sku, label)
                    if parsed:
                        return parsed, ""

                last_err = f"{label}: parsed 0 price"
            except Exception as exc:
                last_err = f"{label}: {exc}"

    return None, last_err


async def fetch_ajio_product(
    url: str,
    api_key: str = "",
    proxy_url: str = "",
    scraperapi_key: str = "",
) -> Dict[str, Any]:
    resolved_url = await resolve_short_url(url)
    sku = extract_ajio_sku(resolved_url)
    cookies = load_saved_cookies()

    eff_sapi = (scraperapi_key or os.getenv("SCRAPERAPI_KEY", "")).strip()
    eff_key = (api_key or os.getenv("QUICKCOMMERCE_API_KEY", "")).strip()
    eff_proxy = (proxy_url or os.getenv("PROXY_URL", "")).strip()

    err_notes = []
    if eff_sapi:
        res, sapi_err = await _fetch_via_scraperapi(sku, resolved_url, eff_sapi, cookies)
        if res and res.get("current_price", 0) > 0:
            res["resolved_url"] = resolved_url
            return res
        if sapi_err:
            err_notes.append(f"ScraperAPI: {sapi_err}")

    if eff_key:
        res, qc_err = await _fetch_via_managed_api(sku, resolved_url, eff_key)
        if res and res.get("current_price", 0) > 0:
            res["resolved_url"] = resolved_url
            return res
        if qc_err:
            err_notes.append(f"QuickCommerce: {qc_err}")

    res = await _fetch_via_ajio_api(sku, cookies, proxy_url=eff_proxy)
    if res and res.get("current_price", 0) > 0:
        res["resolved_url"] = resolved_url
        return res

    res = await _fetch_via_playwright(resolved_url, sku, cookies, proxy_url=eff_proxy)
    if res and res.get("current_price", 0) > 0:
        res["resolved_url"] = resolved_url
        return res

    detail = f" ({ ' | '.join(err_notes) })" if err_notes else ""
    raise RuntimeError(
        f"Ajio fetch failed{detail}. "
        "Bot ke ⚙️ Settings mein API Key ya Indian Proxy check karein."
    )
