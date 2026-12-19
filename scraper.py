# DMRX ALERT | scraper.py | v63 · 19 Dec 2026 · 07:35 AM IST
import logging
logger = logging.getLogger("scraper")
import asyncio
import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse
import httpx

COOKIES_FILE = os.getenv("AJIO_COOKIES_FILE", "ajio_cookies.json")
COOKIES_POOL_FILE = os.getenv("AJIO_COOKIES_POOL_FILE", "ajio_cookies_pool.json")

DEFAULT_DELIVERY_FEE = int(os.getenv("AJIO_DELIVERY_FEE", "49"))
DEFAULT_FREE_DELIVERY_MIN = int(os.getenv("AJIO_FREE_DELIVERY_MIN", "799"))
DEFAULT_PLATFORM_FEE = int(os.getenv("AJIO_PLATFORM_FEE", "23"))

# Supports Ajio web links AND all Ajio mobile app share links (ajioapps.onelink.me, ajio.page.link, ajiio.in)
AJIO_URL_REGEX = re.compile(
    r"https?://(?:www\.)?(?:ajio\.com|ajioapps\.onelink\.me|ajio\.page\.link|ajiio\.in)/[^\s<>\"']+",
    re.IGNORECASE,
)

# Stores last raw Ajio API response keys for /debug_last
LAST_RAW_DEBUG: Dict[str, Any] = {}
_KEY_LAST_REMAINING: Dict[str, int] = {}  # Tracks real ScraperAPI credit delta (0-cost /account)
_KEY_COOLDOWN: Dict[str, float] = {}      # 10-min cooldown for keys returning HTTP 401/403
_AJIO_INFLIGHT_TASKS: Dict[str, asyncio.Future] = {}  # Deduplicate concurrent identical PDP scrapes


def _estimate_sapi_credits(params: Dict[str, Any], resp_headers: Optional[Any] = None, endpoint: str = "") -> int:
    """Exact ScraperAPI credit calculator: prefers live sa-credit-cost header, then official domain/mode cost."""
    if resp_headers is not None:
        _hdr_map = {str(k).lower(): v for k, v in resp_headers.items()} if hasattr(resp_headers, "items") else {}
        for hk in ("sa-credit-cost", "x-scraperapi-credits-used", "x-credit-cost", "x-api-credits-used"):
            hv = _hdr_map.get(hk)
            if hv is not None:
                try:
                    c = int(round(float(str(hv).strip())))
                    if c > 0:
                        return c
                except (ValueError, TypeError):
                    pass
    if "structured" in (endpoint or "").lower():
        return 5
    is_ultra = str(params.get("ultra_premium", "")).lower() == "true"
    is_prem = str(params.get("premium", "")).lower() == "true"
    is_rend = str(params.get("render", "")).lower() == "true"
    if is_ultra:
        return 75 if is_rend else 30
    if is_prem and is_rend:
        return 25
    if is_prem:
        return 10
    if is_rend:
        return 5
    u_low = str(params.get("url") or "").lower()
    if any(d in u_low for d in ("amazon.in", "flipkart.com", "myntra.com")):
        return 5
    return 1
_KEY_RR_IDX = 0


def is_product_out_of_stock(sizes: List[Dict[str, Any]]) -> bool:
    if not sizes:
        return False
    return not any(bool(s.get("in_stock")) for s in sizes)

_SHARED_CLIENT: Optional[httpx.AsyncClient] = None


def _get_http_client() -> httpx.AsyncClient:
    """Reuses a shared HTTP/1.1+2 connection pool to eliminate repeat TLS handshake latency."""
    global _SHARED_CLIENT
    if _SHARED_CLIENT is None or _SHARED_CLIENT.is_closed:
        _SHARED_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=6.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=25),
        )
    return _SHARED_CLIENT


DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)
_AJIO_DIRECT_BLOCKED_UNTIL = 0.0


def mask_api_key(key: str) -> str:
    k = (key or "").strip()
    if len(k) >= 10:
        return f"{k[:6]}•••{k[-4:]}"
    return "Set" if k else "Not Set"


_KEY_EXPIRY: Dict[str, str] = {}


def _normalize_expiry_date(exp_raw: str) -> str:
    """Normalizes ScraperAPI expiry/reset date into sortable YYYY-MM-DD (or 9999-99-99 if unknown)."""
    raw = str(exp_raw or "").strip()
    if not raw:
        return "9999-99-99"
    m_iso = re.search(r"(\d{4}-\d{2}-\d{2})", raw)
    if m_iso:
        return m_iso.group(1)
    return "9999-99-99"


def _rotate_keys(keys: List[str]) -> List[str]:
    """
    Expiry-First Smart Key Priority:
    1) Healthy keys (remaining > 0 or unknown) before exhausted/expired keys (remaining == 0).
    2) Earliest expiry date first (e.g. 2027-01-12 completely drained BEFORE 2027-01-13).
    3) Within the same expiry date, lowest positive remaining credits first so expiring keys drain cleanly to 0.
    """
    clean: List[str] = []
    seen = set()
    for k in keys or []:
        kk = (k or "").strip()
        if kk and kk not in seen:
            seen.add(kk)
            clean.append(kk)
    if not clean:
        env_k = (os.getenv("SCRAPERAPI_KEY") or os.getenv("SCRAPER_API_KEY") or "").strip()
        if env_k:
            for part in re.split(r"[\s,;]+", env_k):
                if part.strip() and part.strip() not in seen:
                    seen.add(part.strip())
                    clean.append(part.strip())
    if len(clean) <= 1:
        return clean

    def _key_priority(item):
        orig_i, k = item
        rem = _KEY_LAST_REMAINING.get(k)
        is_dead = 1 if (rem is not None and rem <= 0) else 0
        exp = _KEY_EXPIRY.get(k) or "9999-99-99"
        rem_rank = int(rem) if (rem is not None and rem > 0) else 999_999_999
        return (is_dead, exp, rem_rank, orig_i)

    ordered = [k for _, k in sorted(enumerate(clean), key=_key_priority)]
    return ordered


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


def _clean_html_text(raw: str) -> str:
    """Strips HTML tags (like <a href="/s/...">View All Products</a>) and cleans whitespace."""
    if not raw:
        return ""
    s = re.sub(r"<a\b[^>]*>.*?</a>", "", str(raw), flags=re.I | re.S)
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"\bView All Products\b", "", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip(" .-\n\t")
    return s


def _extract_ajio_pdp_from_blob(blob: str) -> str:
    """Recursively URL-decodes a URL/HTML/referrer string to find a canonical ajio.com/.../p/<sku> URL."""
    cur = blob or ""
    for _ in range(3):
        m = re.search(r"https?://(?:www\.)?ajio\.com/[^\s\"'<>\\&?]+/p/[a-zA-Z0-9_-]+", cur, re.I)
        if m:
            return m.group(0).split("?")[0]
        m2 = re.search(r"https?://(?:www\.)?ajio\.com/p/[a-zA-Z0-9_-]+", cur, re.I)
        if m2:
            return m2.group(0).split("?")[0]
        nxt = unquote(cur)
        if nxt == cur:
            break
        cur = nxt
    return ""


def _clean_ajio_url(url: str) -> str:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    for param in ("deep_link_value", "af_android_url", "af_web_dp", "af_dp", "referrer", "url"):
        if param in qs and qs[param]:
            found = _extract_ajio_pdp_from_blob(qs[param][0])
            if found:
                return found
    if "ajio.com" in parsed.netloc.lower() and "/p/" in parsed.path:
        return f"https://www.ajio.com{parsed.path}"
    found = _extract_ajio_pdp_from_blob(url)
    return found or url


async def resolve_short_url(
    url: str, scraperapi_key: str = "", scraperapi_keys: Optional[List[str]] = None
) -> str:
    cleaned = _clean_ajio_url(url)
    if "ajio.com" in cleaned.lower() and "/p/" in cleaned:
        return cleaned

    headers = {
        "User-Agent": DESKTOP_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-IN,en;q=0.9",
    }

    try:
        async with httpx.AsyncClient(timeout=18.0, follow_redirects=True, headers=headers) as client:
            resp = await client.get(url)
            candidates = [str(resp.url)]
            for h in resp.history:
                loc = h.headers.get("location")
                if loc:
                    candidates.append(loc)
                candidates.append(str(h.url))
            for cand in candidates:
                hit = _clean_ajio_url(cand)
                if "ajio.com" in hit.lower() and "/p/" in hit:
                    return hit
            hit = _extract_ajio_pdp_from_blob(resp.text or "")
            if hit:
                return hit
    except Exception:
        pass

    key_list = _rotate_keys(list(scraperapi_keys or []) + ([scraperapi_key] if scraperapi_key else []))
    for eff_sapi in key_list:
        try:
            async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
                resp = await client.get(
                    "https://api.scraperapi.com",
                    params={
                        "api_key": eff_sapi,
                        "url": url,
                        "country_code": "in",
                        "device_type": "mobile",
                    },
                )
                hit = _extract_ajio_pdp_from_blob(str(resp.url)) or _extract_ajio_pdp_from_blob(resp.text or "")
                if hit:
                    return hit
        except Exception:
            continue

    return cleaned


def extract_ajio_sku(url: str) -> str:
    m = re.search(r"/p/([a-zA-Z0-9_-]+)", url)
    if m:
        return m.group(1)
    clean = url.split("?")[0].rstrip("/")
    return clean.split("/")[-1] or "unknown_sku"


# ==================== MULTI-COOKIE PROFILE MANAGEMENT (DB PERSISTENT) ====================
def _db_read_cookie_pool() -> Optional[Dict[str, Any]]:
    try:
        from database import SessionLocal, get_setting_str
        db = SessionLocal()
        try:
            raw = get_setting_str(db, "ajio_cookies_pool_json", "")
            if raw:
                data = json.loads(raw)
                if isinstance(data, dict) and isinstance(data.get("profiles"), list):
                    return data
        finally:
            db.close()
    except Exception:
        pass
    return None


def _db_write_cookie_pool(pool: Dict[str, Any]) -> None:
    try:
        from database import SessionLocal, set_setting
        db = SessionLocal()
        try:
            set_setting(db, "ajio_cookies_pool_json", json.dumps(pool))
        finally:
            db.close()
    except Exception:
        pass


def _save_cookie_pool(pool: Dict[str, Any]) -> None:
    _db_write_cookie_pool(pool)
    try:
        with open(COOKIES_POOL_FILE, "w", encoding="utf-8") as f:
            json.dump(pool, f, indent=2)
    except Exception:
        pass


def load_cookie_pool() -> Dict[str, Any]:
    """
    Returns {"active": int, "profiles": [{"name": str, "cookies": list}, ...]}.
    Reads from persistent DB (BotSetting) first so cookies NEVER wipe on Render redeploy.
    Falls back to local files / AJIO_COOKIES_JSON env var and auto-migrates into DB.
    """
    db_data = _db_read_cookie_pool()
    if db_data is not None:
        profs = [p for p in db_data["profiles"] if isinstance(p, dict) and isinstance(p.get("cookies"), list)]
        active = int(db_data.get("active", 0))
        if profs and not (0 <= active < len(profs)):
            active = 0
        return {"active": active, "profiles": profs}

    if os.path.exists(COOKIES_POOL_FILE):
        try:
            with open(COOKIES_POOL_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("profiles"), list):
                    profs = [p for p in data["profiles"] if isinstance(p, dict) and isinstance(p.get("cookies"), list)]
                    active = int(data.get("active", 0))
                    if profs and not (0 <= active < len(profs)):
                        active = 0
                    pool = {"active": active, "profiles": profs}
                    _db_write_cookie_pool(pool)
                    return pool
        except Exception:
            pass

    legacy: List[Dict[str, Any]] = []
    if os.path.exists(COOKIES_FILE):
        try:
            with open(COOKIES_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
                if isinstance(raw, dict) and isinstance(raw.get("cookies"), list):
                    legacy = raw["cookies"]
                elif isinstance(raw, list):
                    legacy = raw
        except Exception:
            pass
    if not legacy:
        env_c = os.getenv("AJIO_COOKIES_JSON", "").strip()
        if env_c:
            try:
                raw = json.loads(env_c)
                if isinstance(raw, dict) and isinstance(raw.get("cookies"), list):
                    legacy = raw["cookies"]
                elif isinstance(raw, list):
                    legacy = raw
            except Exception:
                pass

    if legacy:
        pool = {"active": 0, "profiles": [{"name": "Account #1", "cookies": legacy}]}
        _save_cookie_pool(pool)
        return pool
    return {"active": 0, "profiles": []}


def add_cookie_profile(name: str, cookies: List[Dict[str, Any]]) -> Tuple[int, int]:
    """Adds a new cookie profile to the persistent pool and marks it active."""
    pool = load_cookie_pool()
    clean_name = (name or "").strip() or f"Account #{len(pool['profiles']) + 1}"
    pool["profiles"].append({"name": clean_name[:40], "cookies": cookies})
    pool["active"] = len(pool["profiles"]) - 1
    _save_cookie_pool(pool)
    return pool["active"], len(pool["profiles"])


def set_active_cookie_profile(idx: int) -> bool:
    pool = load_cookie_pool()
    if 0 <= idx < len(pool["profiles"]):
        pool["active"] = idx
        _save_cookie_pool(pool)
        return True
    return False


def remove_cookie_profile(idx: int) -> Optional[str]:
    pool = load_cookie_pool()
    if 0 <= idx < len(pool["profiles"]):
        removed = pool["profiles"].pop(idx)
        if pool["active"] >= len(pool["profiles"]):
            pool["active"] = max(0, len(pool["profiles"]) - 1)
        _save_cookie_pool(pool)
        if not pool["profiles"] and os.path.exists(COOKIES_FILE):
            try:
                os.remove(COOKIES_FILE)
            except Exception:
                pass
        return str(removed.get("name", f"Account #{idx + 1}"))
    return None


def load_saved_cookies() -> List[Dict[str, Any]]:
    pool = load_cookie_pool()
    profs = pool.get("profiles") or []
    if not profs:
        return []
    idx = pool.get("active", 0)
    if not (0 <= idx < len(profs)):
        idx = 0
    return profs[idx].get("cookies") or []


def save_cookies(cookies: List[Dict[str, Any]], name: str = "") -> None:
    add_cookie_profile(name or "", cookies)


def clear_cookies() -> None:
    _db_write_cookie_pool({"active": 0, "profiles": []})
    for path in (COOKIES_POOL_FILE, COOKIES_FILE):
        if os.path.exists(path):
            try:
                os.remove(path)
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
    if isinstance(val, dict):
        val = val.get("value") or val.get("amount") or val.get("price") or 0
    if isinstance(val, (int, float)):
        return int(round(val))
    m = re.search(r"\d+(?:,\d+)*(?:\.\d+)?", str(val))
    if not m:
        return 0
    try:
        return int(round(float(m.group(0).replace(",", ""))))
    except ValueError:
        return 0


def _upgrade_ajio_image_hd(url: str) -> str:
    """Normalizes and upgrades small Ajio CDN thumbnail URLs (e.g., -78Wx98H-) to crisp HD (-473Wx593H-)."""
    u = (url or "").strip()
    if not u:
        return ""
    if u.startswith("//"):
        u = "https:" + u
    elif u.startswith("/"):
        u = "https://assets.ajio.com" + u
    u = re.sub(r"-\d{2,3}Wx\d{2,3}H-", "-473Wx593H-", u, flags=re.I)
    return u


def _extract_hd_image_url(data: Dict[str, Any]) -> str:
    """Selects the highest-resolution primary product image from Ajio's PDP JSON."""
    images = data.get("images") or []
    if not isinstance(images, list) or not images:
        return ""

    format_priority = {
        "superzoompdp": 1,
        "zoom": 2,
        "product": 3,
        "large": 4,
        "mobileproductlistingpage": 5,
        "carticon": 8,
        "thumbnail": 9,
    }

    best_url = ""
    best_rank = (999, 999, 0)
    for img in images:
        if not isinstance(img, dict):
            continue
        raw_url = str(img.get("url") or "").strip()
        if not raw_url:
            continue
        fmt = str(img.get("format") or "").strip().lower()
        img_type = str(img.get("imageType") or "").strip().upper()
        type_rank = 0 if img_type == "PRIMARY" else 1
        fmt_rank = format_priority.get(fmt, 6)
        dim_m = re.search(r"-(\d+)Wx(\d+)H-", raw_url, re.I)
        width = int(dim_m.group(1)) if dim_m else 0
        rank = (type_rank, fmt_rank, -width)
        if rank < best_rank:
            best_rank = rank
            best_url = raw_url

    return _upgrade_ajio_image_hd(best_url)


def _extract_all_hd_images(data: Dict[str, Any]) -> List[str]:
    """Extracts ALL distinct product angle photos in highest HD resolution from Ajio PDP JSON."""
    images = data.get("images") or []
    if not isinstance(images, list) or not images:
        return []
    format_priority = {
        "superzoompdp": 1,
        "zoom": 2,
        "product": 3,
        "large": 4,
        "mobileproductlistingpage": 5,
        "carticon": 8,
        "thumbnail": 9,
    }
    by_angle: Dict[str, Tuple[Tuple[int, int, int], str]] = {}
    for idx_i, img in enumerate(images):
        if not isinstance(img, dict):
            continue
        raw_url = str(img.get("url") or "").strip()
        if not raw_url:
            continue
        fmt = str(img.get("format") or "").strip().lower()
        img_type = str(img.get("imageType") or "").strip().upper()
        type_rank = 0 if img_type == "PRIMARY" else 1
        fmt_rank = format_priority.get(fmt, 6)
        dim_m = re.search(r"-(\d+)Wx(\d+)H-", raw_url, re.I)
        width = int(dim_m.group(1)) if dim_m else 0
        # Group by galleryIndex if present, else by filename angle suffix (e.g. MODEL, MODEL2, MODEL3)
        g_idx = img.get("galleryIndex")
        if g_idx is not None:
            key = f"g_{g_idx}"
        else:
            ang_m = re.search(r"-(MODEL\d*|SWATCH\d*|PACK\d*|DETAIL\d*)\.", raw_url, re.I)
            key = f"a_{ang_m.group(1).upper()}" if ang_m else f"u_{idx_i}"
        rank = (type_rank, fmt_rank, -width)
        if key not in by_angle or rank < by_angle[key][0]:
            by_angle[key] = (rank, raw_url)

    ordered = sorted(by_angle.values(), key=lambda x: x[0])
    out: List[str] = []
    seen = set()
    for _, u in ordered:
        hd = _upgrade_ajio_image_hd(u)
        if hd and hd not in seen:
            seen.add(hd)
            out.append(hd)
    return out[:12]


def _is_free_delivery_coupon(code: str, desc: str) -> bool:
    c = (code or "").upper()
    d = (desc or "").lower()
    return c in ("FREEDEL", "FREESHIP", "FREEDELIVERY") or "free delivery" in d or "free shipping" in d


def _extract_min_purchase(desc: str) -> int:
    m = re.search(
        r"(?:min(?:imum)?\s*(?:purchase|order|cart|bag)?\s*(?:of|value)?|orders?\s*(?:of|above)|above)\s*(?:rs\.?|₹)?\s*([\d,]+)",
        desc or "",
        re.I,
    )
    return _parse_int(m.group(1)) if m else 0


def _extract_min_qty(code: str, desc: str) -> int:
    """Detects multi-item / combo coupons (e.g. 'Buy 2 get 10% off', 'Buy 3 get 15% off', 'Add 2 more', 'B2G1')."""
    txt = f"{code} {desc}"
    m_buy = re.search(r"\bbuy\s*([2-9])\b", txt, re.I)
    if m_buy:
        return int(m_buy.group(1))
    m_add = re.search(r"\badd\s*([1-9])\s*more\b", txt, re.I)
    if m_add:
        return int(m_add.group(1)) + 1
    m_bg = re.search(r"\bB([2-9])G\d\b", txt, re.I)
    if m_bg:
        return int(m_bg.group(1))
    if re.search(r"\b(?:combo|bundle)\b", code, re.I) and not re.search(r"\b1\s*item\b", desc, re.I):
        return 2
    return 1


# Verified real Ajio Cart minimum-order & cap rules (guards against Ajio PDP omitting hidden cart thresholds)
_KNOWN_AJIO_COUPON_RULES: Dict[str, Dict[str, int]] = {
    "NEW30": {"min_purchase": 0, "pct": 30, "cap": 400},
    "20NEW": {"min_purchase": 0, "pct": 20, "cap": 300},
    "NEW20": {"min_purchase": 0, "pct": 20, "cap": 300},
    "FREEDEL": {"min_purchase": 499},
    "NEW500": {"min_purchase": 1499, "flat": 500},
    "NEW1000": {"min_purchase": 2999, "flat": 1000},
}


def evaluate_coupon(selling_price: int, coupon: Dict[str, Any]) -> Dict[str, Any]:
    """
    Accurately evaluates a single scraped coupon for Qty=1 against selling_price.
    Honors live Ajio Guest Cart verification when present, structured PDP min_purchase fields,
    and verified real Ajio Cart rules (e.g. NEW30 min ₹499) so locked coupons never show as applicable.
    """
    code = str(coupon.get("code") or "OFFER").strip()
    code_up = code.upper()
    desc = _clean_html_text(str(coupon.get("description") or ""))
    cart_verified = bool(coupon.get("cart_verified"))
    is_bank_offer = bool(coupon.get("is_bank_offer")) or any(
        w in (code_up + " " + desc.upper())
        for w in ("BANK", "HDFC", "ICICI", "SBI", "AXIS", "KOTAK", "CREDIT CARD", "DEBIT CARD", "CASHBACK", "UPI OFFER")
    )
    known = _KNOWN_AJIO_COUPON_RULES.get(code_up, {})

    desc_min = _extract_min_purchase(desc)
    struct_min = _parse_int(coupon.get("min_purchase") or coupon.get("min_order_value"))
    known_min = int(known.get("min_purchase") or 0) if not desc else 0
    min_req = max(desc_min, struct_min, known_min)

    desc_qty = _extract_min_qty(code, desc)
    struct_qty = _parse_int(coupon.get("min_qty"))
    min_qty = max(1, desc_qty, struct_qty)

    is_free_deliv = _is_free_delivery_coupon(code, desc)
    is_new_user = bool(re.search(r"(?:NEW\d+|\d+NEW|FIRST|WELCOME)", code, re.I)) or "first order" in desc.lower()

    if cart_verified and coupon.get("cart_eligible") is not None:
        eligible = bool(coupon.get("cart_eligible"))
        cart_sf = _parse_int(coupon.get("cart_shortfall"))
        if not eligible and cart_sf > 0:
            min_req = max(min_req, selling_price + cart_sf)
    else:
        eligible = (min_qty <= 1) and ((min_req == 0) or (selling_price >= min_req))

    shortfall = 0 if eligible else max(0, min_req - selling_price)

    if is_free_deliv:
        return {
            "code": code,
            "description": desc,
            "min_purchase": min_req,
            "min_qty": min_qty,
            "shortfall": shortfall,
            "is_free_deliv": True,
            "eligible": eligible,
            "savings": 0,
            "is_new_user": is_new_user,
            "cart_verified": cart_verified,
            "is_bank_offer": is_bank_offer,
        }

    if not eligible:
        return {
            "code": code,
            "description": desc,
            "min_purchase": min_req,
            "min_qty": min_qty,
            "shortfall": shortfall,
            "is_free_deliv": False,
            "eligible": False,
            "savings": 0,
            "is_new_user": is_new_user,
            "cart_verified": cart_verified,
            "is_bank_offer": is_bank_offer,
        }

    # Live Ajio Guest Cart exact savings takes highest precedence when verified
    if cart_verified:
        c_sav = _parse_int(coupon.get("cart_savings"))
        if 0 < c_sav < selling_price:
            return {
                "code": code,
                "description": desc,
                "min_purchase": min_req,
                "min_qty": min_qty,
                "shortfall": 0,
                "is_free_deliv": False,
                "eligible": True,
                "savings": c_sav,
                "is_new_user": is_new_user,
                "cart_verified": True,
                "is_bank_offer": is_bank_offer,
            }

    savings = 0

    # 1) Exact best_price (price AFTER coupon, e.g. Ajio maxSavingPrice / Myntra bestPrice)
    bp = _parse_int(coupon.get("best_price"))
    if int(selling_price * 0.25) <= bp < selling_price:
        savings = selling_price - bp

    # 2) Explicit percent_discount or description % off (respecting max_discount cap)
    _max_cap = _parse_int(coupon.get("max_discount") or coupon.get("max_saving")) or int(known.get("cap") or 0)
    if savings == 0:
        direct_pct = _parse_int(coupon.get("percent_discount"))
        if 0 < direct_pct <= 70:
            savings = min(int(round(selling_price * (direct_pct / 100.0))), selling_price)
            if 0 < _max_cap < savings:
                savings = _max_cap

    if savings == 0:
        pct_match = re.search(r"(\d{1,2})\s*%\s*off", desc, re.I)
        if pct_match:
            pct = int(pct_match.group(1))
            if 0 < pct <= 75:
                disc = int(round(selling_price * (pct / 100.0)))
                cap_match = re.search(r"(?:up\s*to|upto|max(?:imum)?)\s*(?:rs\.?|₹)?\s*([\d,]+)", desc, re.I)
                if cap_match:
                    cap = _parse_int(cap_match.group(1))
                    if cap > 0:
                        disc = min(disc, cap)
                elif _max_cap > 0:
                    disc = min(disc, _max_cap)
                savings = min(disc, selling_price)

    # 3) Explicit flat Rs off in description
    if savings == 0:
        flat_match = re.search(r"(?:flat|save|get|extra)?\s*(?:rs\.?|₹)\s*([\d,]+)(?:\.\d+)?\s*off", desc, re.I)
        if flat_match:
            val = _parse_int(flat_match.group(1))
            if 0 < val < selling_price:
                savings = val

    # 4) Structured flat_discount (with guard against legacy Ajio maxSavingPrice stored as max_saving)
    if savings == 0:
        direct_flat = _parse_int(coupon.get("flat_discount"))
        if 0 < direct_flat <= int(selling_price * 0.70):
            savings = direct_flat
        else:
            legacy_ms = _parse_int(coupon.get("max_saving"))
            if 0 < legacy_ms < selling_price:
                # If legacy max_saving is > 60% of selling_price, it is Ajio's maxSavingPrice (discounted final price)
                if legacy_ms > int(selling_price * 0.60):
                    savings = selling_price - legacy_ms
                else:
                    savings = legacy_ms

    # Fallback to known Ajio rule pct/cap when PDP gave no savings figure
    if savings == 0 and known:
        if known.get("pct"):
            d_val = int(round(selling_price * (known["pct"] / 100.0)))
            if known.get("cap"):
                d_val = min(d_val, int(known["cap"]))
            savings = min(d_val, selling_price)
        elif known.get("flat") and int(known["flat"]) < selling_price:
            savings = int(known["flat"])

    return {
        "code": code,
        "description": desc,
        "min_purchase": min_req,
        "min_qty": min_qty,
        "shortfall": 0,
        "is_free_deliv": False,
        "eligible": True,
        "savings": savings,
        "is_new_user": is_new_user,
        "cart_verified": cart_verified,
        "is_bank_offer": is_bank_offer,
    }


def calculate_final_bill(
    selling_price: int,
    coupons: List[Dict[str, Any]],
    delivery_fee_cfg: int = DEFAULT_DELIVERY_FEE,
    free_delivery_min: int = DEFAULT_FREE_DELIVERY_MIN,
    platform_fee_cfg: int = DEFAULT_PLATFORM_FEE,
    selected_coupon: str = "",
) -> Dict[str, Any]:
    """
    Calculates exact Ajio final checkout bill using live scraped coupons:
    - Evaluates every scraped coupon against its real min-purchase condition.
    - Waives Delivery Fee (FREE) whenever ANY coupon is applied, FREEDEL is eligible, or price >= free_delivery_min.
    - Uses Ajio's actual ₹23 Platform Fee (or live scraped platform fee if returned by Ajio).
    """
    evaluated = [evaluate_coupon(selling_price, c) for c in (coupons or [])]

    free_deliv_coupon = ""
    free_deliv_threshold = free_delivery_min
    for ev in evaluated:
        if ev["is_free_deliv"] and ev["eligible"]:
            free_deliv_coupon = ev["code"]
            if ev["min_purchase"] > 0:
                free_deliv_threshold = min(free_deliv_threshold, ev["min_purchase"])

    discount_coupons = [ev for ev in evaluated if not ev["is_free_deliv"] and ev["eligible"] and ev["savings"] > 0]
    store_discounts = [ev for ev in discount_coupons if not ev.get("is_bank_offer")]
    if store_discounts:
        discount_coupons = store_discounts
    discount_coupons.sort(key=lambda x: x["savings"], reverse=True)

    all_user_evs = [ev for ev in discount_coupons if not ev["is_new_user"]]
    best_all_user_ev = all_user_evs[0] if all_user_evs else None

    coupon_note = ""
    sel = (selected_coupon or "").strip()
    if sel == "__NONE__":
        best_ev = None
        coupon_note = "Showing base price without coupon."
    elif sel:
        matched = next((ev for ev in evaluated if ev["code"].upper() == sel.upper()), None)
        if matched and matched["eligible"] and not matched["is_free_deliv"]:
            best_ev = matched
        elif matched and not matched["eligible"]:
            need = max(0, matched["min_purchase"] - selling_price)
            best_ev = discount_coupons[0] if discount_coupons else None
            fb = f" → Auto-switched to {best_ev['code']}" if best_ev else ""
            coupon_note = f"🔒 {matched['code']} needs min ₹{matched['min_purchase']:,} (add ₹{need:,} more){fb}"
        else:
            best_ev = discount_coupons[0] if discount_coupons else None
    else:
        best_ev = discount_coupons[0] if discount_coupons else None

    best_code = best_ev["code"] if best_ev else ""
    best_savings = best_ev["savings"] if best_ev else 0
    best_desc = best_ev["description"] if best_ev else ""

    discounted_subtotal = max(0, selling_price - best_savings)

    if sel == "__NONE__":
        if selling_price >= free_delivery_min or delivery_fee_cfg <= 0:
            delivery_fee = 0
            delivery_reason = "FREE"
        else:
            delivery_fee = delivery_fee_cfg
            delivery_reason = f"₹{delivery_fee_cfg}"
    elif best_code and best_savings > 0:
        delivery_fee = 0
        delivery_reason = f"FREE with {best_code}"
    elif free_deliv_coupon:
        delivery_fee = 0
        delivery_reason = f"FREE via {free_deliv_coupon}"
    elif selling_price >= free_delivery_min:
        delivery_fee = 0
        delivery_reason = "FREE"
    elif delivery_fee_cfg > 0:
        delivery_fee = delivery_fee_cfg
        delivery_reason = f"₹{delivery_fee_cfg}"
    else:
        delivery_fee = 0
        delivery_reason = "FREE"

    platform_fee = max(0, platform_fee_cfg)
    final_payable = discounted_subtotal + delivery_fee + platform_fee

    all_user_deliv = (
        0
        if (best_all_user_ev or free_deliv_coupon or selling_price >= free_delivery_min or delivery_fee_cfg <= 0)
        else max(0, delivery_fee_cfg)
    )
    all_user_payable = (
        max(0, selling_price - best_all_user_ev["savings"]) + all_user_deliv + platform_fee
        if best_all_user_ev
        else selling_price + all_user_deliv + platform_fee
    )

    return {
        "selling_price": selling_price,
        "best_coupon_code": best_code,
        "best_coupon_desc": best_desc,
        "best_coupon_savings": best_savings,
        "best_is_new_user": bool(best_ev["is_new_user"]) if best_ev else False,
        "best_all_user_code": best_all_user_ev["code"] if best_all_user_ev else "",
        "best_all_user_savings": best_all_user_ev["savings"] if best_all_user_ev else 0,
        "best_all_user_payable": all_user_payable,
        "discounted_subtotal": discounted_subtotal,
        "delivery_fee": delivery_fee,
        "delivery_reason": delivery_reason,
        "free_delivery_min": free_deliv_threshold,
        "platform_fee": platform_fee,
        "final_payable": final_payable,
        "coupon_note": coupon_note,
        "evaluated_coupons": evaluated,
    }


def _extract_coupons_from_json(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    coupons: List[Dict[str, Any]] = []
    seen = set()
    for key in ("potentialPromotions", "promotions", "offers", "coupons", "bankOffers", "bank_offers", "discounts"):
        items = data.get(key)
        if isinstance(items, str) and items.strip():
            clean_d = _clean_html_text(items)
            if clean_d and clean_d[:30] not in seen:
                seen.add(clean_d[:30])
                coupons.append({"code": "AJIO_OFFER", "description": clean_d, "best_price": 0, "max_saving": 0})
        elif isinstance(items, list):
            for item in items:
                if isinstance(item, str) and item.strip():
                    clean_d = _clean_html_text(item)
                    if clean_d and clean_d[:30] not in seen:
                        seen.add(clean_d[:30])
                        code_m = re.search(r"(?:code|use)\s+([A-Z0-9]{4,15})", clean_d, re.I)
                        coupons.append({
                            "code": code_m.group(1).upper() if code_m else "AJIO_OFFER",
                            "description": clean_d,
                            "best_price": 0,
                            "max_saving": 0,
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
                    raw_desc = str(
                        item.get("description")
                        or item.get("message")
                        or item.get("offerDescription")
                        or item.get("text")
                        or ""
                    )
                    desc = _clean_html_text(raw_desc)
                    best_price = _parse_int(
                        item.get("bestPrice")
                        or item.get("offerPrice")
                        or item.get("best_price")
                        or item.get("maxSavingPrice")
                    )
                    max_saving = _parse_int(item.get("voucherValue") or item.get("discountValue"))
                    min_p = 0
                    for mk in (
                        "minOrderValue", "minCartValue", "minimumOrderValue", "minPurchase",
                        "minSpend", "minBagValue", "voucherMinCartValue", "threshold",
                        "qualifyingAmount", "minAmount", "min_purchase",
                    ):
                        mv = item.get(mk)
                        if isinstance(mv, dict):
                            mv = mv.get("value") or mv.get("amount") or mv.get("min")
                        mp_val = _parse_int(mv)
                        if mp_val > min_p:
                            min_p = mp_val
                    min_q = 1
                    for qk in ("minQty", "minQuantity", "qualifyingQuantity", "minItemCount", "min_qty"):
                        qv = _parse_int(item.get(qk))
                        if qv > min_q:
                            min_q = qv
                    dedup = code or desc[:32]
                    if (code or desc) and dedup not in seen:
                        seen.add(dedup)
                        coupons.append(
                            {
                                "code": code or "AJIO_OFFER",
                                "description": desc or "Applicable Ajio offer",
                                "best_price": best_price,
                                "max_saving": max_saving,
                                "min_purchase": min_p,
                                "min_qty": min_q,
                            }
                        )
    return coupons


def _variant_in_stock(v: Dict[str, Any]) -> bool:
    """Checks Ajio stock status first (inStock/lowStock/outOfStock); falls back to quantity only when status is absent."""
    stock = v.get("stock") if isinstance(v.get("stock"), dict) else {}
    status = str(stock.get("stockLevelStatus") or v.get("stockStatus") or v.get("status") or "")
    status = re.sub(r"[^a-z]", "", status.lower())
    if not v.get("in_stock", v.get("available", v.get("is_available", True))):
        return False
    if "outofstock" in status or status in ("oos", "soldout"):
        return False
    if status in ("instock", "lowstock", "available"):
        return True
    qty = stock.get("stockLevel", v.get("inventory", v.get("quantity")))
    return True if qty is None else _parse_int(qty) > 0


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
            for q in (v.get("variantOptionQualifiers") or []):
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
            v_sku = str(v.get("code") or v.get("sku") or v.get("variantCode") or "").strip()
            sz_entry: Dict[str, Any] = {"size": label, "in_stock": _variant_in_stock(v)}
            if v_sku:
                sz_entry["variant_sku"] = v_sku
            sizes.append(sz_entry)
    # Free size product: no size list, use product-level stock
    if not sizes and isinstance(data.get("stock"), dict) and data["stock"]:
        sizes.append({"size": "Free Size", "in_stock": _variant_in_stock(data)})
    return sizes


async def check_scraperapi_credits(api_key: str) -> Tuple[bool, str]:
    info = await check_scraperapi_key_detail(api_key)
    return info["ok"], info["summary"]


async def check_scraperapi_key_detail(api_key: str) -> Dict[str, Any]:
    key = (api_key or "").strip()
    if not key:
        return {"key": "", "masked": "Not Set", "ok": False, "remaining": 0, "limit": 0, "used": 0, "summary": "Key set nahi hai."}
    try:
        client = _get_http_client()
        resp = await client.get("https://api.scraperapi.com/account", params={"api_key": key}, timeout=12.0)
        if resp.status_code == 200:
            d = resp.json()
            used = int(d.get("requestCount", 0) or 0)
            limit = int(d.get("requestLimit", 0) or 0)
            rem = max(0, limit - used)
            exp_raw = ""
            for ek in ("trialEndDate", "trial_end_date", "expiryDate", "validUntil", "nextBillingDate", "resetDate", "planEndDate"):
                if d.get(ek):
                    exp_raw = str(d.get(ek)).strip()
                    break
            _KEY_LAST_REMAINING[key] = rem
            _exp_norm = _normalize_expiry_date(exp_raw)
            if _exp_norm != "9999-99-99":
                _KEY_EXPIRY[key] = _exp_norm
            return {
                "key": key,
                "masked": mask_api_key(key),
                "ok": True,
                "remaining": rem,
                "limit": limit,
                "used": used,
                "expiry_raw": exp_raw,
                "summary": f"{rem:,} / {limit:,} left (Used: {used:,})",
            }
        return {
            "key": key,
            "masked": mask_api_key(key),
            "ok": False,
            "remaining": 0,
            "limit": 0,
            "used": 0,
            "summary": f"HTTP {resp.status_code}",
        }
    except Exception as exc:
        return {
            "key": key,
            "masked": mask_api_key(key),
            "ok": False,
            "remaining": 0,
            "limit": 0,
            "used": 0,
            "summary": str(exc)[:60],
        }


async def check_all_scraperapi_credits(keys: List[str]) -> List[Dict[str, Any]]:
    if not keys:
        return []
    return list(await asyncio.gather(*(check_scraperapi_key_detail(k) for k in keys)))


def _extract_scraped_fees(data: Dict[str, Any]) -> Dict[str, int]:
    """Extracts ONLY real delivery/platform/convenience fees if Ajio's live JSON explicitly returns them."""
    fees = {"delivery_fee": 0, "platform_fee": 0, "has_delivery_field": 0, "has_platform_field": 0}
    if not isinstance(data, dict):
        return fees
    for k in ("deliveryFee", "deliveryCharge", "deliveryCharges", "shippingFee", "shippingCharge"):
        if k in data and data[k] is not None:
            fees["delivery_fee"] = _parse_int(data[k])
            fees["has_delivery_field"] = 1
            break
    for k in ("platformFee", "convenienceFee", "handlingFee", "serviceFee"):
        if k in data and data[k] is not None:
            fees["platform_fee"] = _parse_int(data[k])
            fees["has_platform_field"] = 1
            break
    return fees



def _format_color_name(raw: str, sku: str = "") -> str:
    val = str(raw or "").strip()
    if not val and "_" in (sku or ""):
        val = sku.split("_", 1)[1]
    val = re.sub(r"[_-]+", " ", val).strip()
    if not val:
        return ""
    return val.title()[:40]


def _extract_colors_from_json(data: Dict[str, Any], current_sku: str) -> Tuple[str, List[Dict[str, Any]]]:
    """Extracts current color and all available Ajio color variants (0 extra credits)."""
    fnl = data.get("fnlColorVariantData") if isinstance(data.get("fnlColorVariantData"), dict) else {}
    current_color = _format_color_name(
        fnl.get("colorGroup") or fnl.get("color") or data.get("colorGroup") or data.get("color") or "",
        current_sku,
    )

    colors: List[Dict[str, Any]] = []
    seen_skus = set()

    def _add_opt(code_val: str, color_val: str, url_val: str, stock_obj: Any = None):
        c_sku = str(code_val or "").strip()
        if not c_sku and url_val:
            c_sku = extract_ajio_sku(url_val)
        if not c_sku or c_sku == "unknown_sku" or c_sku in seen_skus:
            return
        seen_skus.add(c_sku)
        c_name = _format_color_name(color_val, c_sku) or c_sku
        full_url = str(url_val or "").strip()
        if full_url and full_url.startswith("/"):
            full_url = "https://www.ajio.com" + full_url
        if not full_url.startswith("http"):
            full_url = f"https://www.ajio.com/p/{c_sku}"
        c_in_stock: Optional[bool] = None
        if isinstance(stock_obj, dict) and (stock_obj.get("stockLevelStatus") is not None or stock_obj.get("stockLevel") is not None):
            c_in_stock = _variant_in_stock({"stock": stock_obj})
        elif isinstance(stock_obj, bool):
            c_in_stock = stock_obj
        colors.append({
            "color": c_name,
            "sku": c_sku,
            "url": full_url,
            "in_stock": c_in_stock,
            "selected": (c_sku.lower() == (current_sku or "").lower()),
        })

    # 1) Ajio standard baseOptions (FnlColorVariant / color options)
    for bo in (data.get("baseOptions") or []):
        if not isinstance(bo, dict):
            continue
        vtype = str(bo.get("variantType") or "").lower()
        sel = bo.get("selected") if isinstance(bo.get("selected"), dict) else None
        opts = bo.get("options") if isinstance(bo.get("options"), list) else []

        is_color_group = ("color" in vtype) or any(
            isinstance(o, dict) and (
                "_" in str(o.get("code") or "")
                or o.get("colorGroup")
                or any(
                    isinstance(q, dict) and str(q.get("qualifier") or "").lower() in ("color", "colorgroup", "style")
                    for q in (o.get("variantOptionQualifiers") or [])
                )
            )
            for o in opts
        )
        if not is_color_group:
            continue

        all_items = ([sel] if sel else []) + list(opts)
        for item in all_items:
            if not isinstance(item, dict):
                continue
            code = str(item.get("code") or "").strip()
            url_v = str(item.get("url") or "").strip()
            col_lbl = str(item.get("colorGroup") or item.get("color") or "").strip()
            if not col_lbl:
                for q in (item.get("variantOptionQualifiers") or []):
                    if isinstance(q, dict) and str(q.get("qualifier") or "").lower() in ("color", "colorgroup", "colorname"):
                        col_lbl = str(q.get("value") or q.get("name") or "").strip()
                        if col_lbl:
                            break
            if code.lower() == (current_sku or "").lower() and col_lbl and not current_color:
                current_color = _format_color_name(col_lbl, code)
            _add_opt(code, col_lbl, url_v, item.get("stock"))

    # 2) Fallback swatches / colorOptions arrays
    for key in ("swatches", "colorOptions", "colorVariants", "similarColorVariants"):
        arr = data.get(key)
        if not isinstance(arr, list):
            continue
        for item in arr:
            if not isinstance(item, dict):
                continue
            _add_opt(
                item.get("code") or item.get("sku") or item.get("productCode") or "",
                item.get("colorGroup") or item.get("color") or item.get("name") or "",
                item.get("url") or item.get("pdpUrl") or "",
                item.get("stock") if item.get("stock") is not None else item.get("inStock"),
            )

    # Ensure current SKU is first/present if multiple colors found
    if colors and current_sku and current_sku not in seen_skus:
        _add_opt(current_sku, current_color, f"https://www.ajio.com/p/{current_sku}")

    # Deduplicate by readable color if somehow same SKU differed only in case
    return current_color, colors[:16]


def _parse_ajio_pdp_dict(data: Dict[str, Any], sku: str, source: str) -> Optional[Dict[str, Any]]:
    if not isinstance(data, dict):
        return None
    price_obj = data.get("price") or {}
    mrp_obj = data.get("wasPriceData") or data.get("mrp") or {}
    selling_price = _parse_int(price_obj)
    mrp = _parse_int(mrp_obj) or selling_price
    if selling_price <= 0:
        return None
    img_url = _extract_hd_image_url(data)
    brand = (
        data.get("brandName")
        or (data.get("fnlColorVariantData") or {}).get("brandName")
        or "Ajio"
    )
    scraped_fees = _extract_scraped_fees(data)
    LAST_RAW_DEBUG["scraped_fees"] = scraped_fees
    LAST_RAW_DEBUG["hd_image_url"] = img_url
    curr_color, color_variants = _extract_colors_from_json(data, sku)
    LAST_RAW_DEBUG["color"] = curr_color
    LAST_RAW_DEBUG["colors_count"] = len(color_variants)
    return {
        "sku": sku,
        "brand": str(brand),
        "title": str(data.get("name") or f"Ajio Product {sku}"),
        "image_url": img_url,
        "images": _extract_all_hd_images(data) or ([img_url] if img_url else []),
        "color": curr_color,
        "colors": color_variants,
        "current_price": selling_price,
        "mrp": max(mrp, selling_price),
        "sizes": (parsed_sizes := _extract_sizes_from_json(data)),
        "first_in_stock_variant_sku": next(
            (str(s.get("variant_sku") or "") for s in parsed_sizes if s.get("in_stock") and s.get("variant_sku")),
            "",
        ),
        "coupons": _extract_coupons_from_json(data),
        "scraped_delivery_fee": scraped_fees["delivery_fee"] if scraped_fees["has_delivery_field"] else None,
        "scraped_platform_fee": scraped_fees["platform_fee"] if scraped_fees["has_platform_field"] else None,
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
    sku: str, resolved_url: str, scraperapi_key: str, cookies: List[Dict[str, Any]], deadline_mono: float = 0.0
) -> Tuple[Optional[Dict[str, Any]], str]:
    api_url = f"https://www.ajio.com/api/p/{sku}"
    cookie_header = _cookies_to_header(cookies)
    base_headers = {
        "User-Agent": MOBILE_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-IN,en;q=0.9",
        "Referer": resolved_url or "https://www.ajio.com/",
    }
    if cookie_header:
        base_headers["Cookie"] = cookie_header

    # Mobile UA/device_type passes Ajio Akamai cleanly (~1.6-3s vs 403 on desktop)
    attempts = [
        ("scraperapi_in_json", {"api_key": scraperapi_key, "url": api_url, "country_code": "in", "device_type": "mobile"}, False),
    ]
    if cookie_header:
        attempts.append(("scraperapi_in_account_json", {"api_key": scraperapi_key, "url": api_url, "country_code": "in", "device_type": "mobile", "keep_headers": "true"}, True))
    attempts.extend([
        ("scraperapi_in_premium_json", ({"api_key": scraperapi_key, "url": api_url, "country_code": "in", "device_type": "mobile", "premium": "true", "keep_headers": "true"} if cookie_header else {"api_key": scraperapi_key, "url": api_url, "country_code": "in", "device_type": "mobile", "premium": "true"}), bool(cookie_header)),
        ("scraperapi_in_premium_html", {"api_key": scraperapi_key, "url": resolved_url, "country_code": "in", "device_type": "mobile", "premium": "true"}, False),
    ])

    _fast_pdp = globals().get("_AJIO_PDP_FAST_TIER")
    _pref_lbl = _fast_pdp[1] if (_fast_pdp and (time.time() - _fast_pdp[0]) < 1800) else "scraperapi_in_json"
    _prio_map = {
        _pref_lbl: 0,
        "scraperapi_in_json": 1,
        "scraperapi_in_premium_json": 2,
        "scraperapi_in_premium_html": 3,
        "scraperapi_in_account_json": 4,
    }
    attempts.sort(key=lambda x: _prio_map.get(x[0], 5))

    _tier_timeouts = {
        "scraperapi_in_json": 6.0,
        "scraperapi_in_account_json": 6.0,
        "scraperapi_in_premium_json": 9.0,
        "scraperapi_in_premium_html": 10.0,
    }
    _key_deadline = time.monotonic() + 16.0
    if deadline_mono > 0:
        _key_deadline = min(_key_deadline, deadline_mono)
    last_err = ""
    credits_spent = 0
    client = _get_http_client()
    for label, params, send_hdrs in attempts:
        _rem = _key_deadline - time.monotonic()
        if _rem < 2.0:
            break
        _t_pdp = time.monotonic()
        try:
            resp = await client.get(
                "https://api.scraperapi.com",
                params=params,
                headers=base_headers if send_hdrs else None,
                timeout=min(_tier_timeouts.get(label, 8.0), _rem),
            )
            logger.info("[PERF] AJIO_PDP sku=%s tier=%s status=%d ms=%d", sku, label, resp.status_code, int((time.monotonic() - _t_pdp) * 1000))
            if resp.status_code == 401:
                _KEY_LAST_REMAINING[scraperapi_key] = 0
                _KEY_COOLDOWN[scraperapi_key] = time.time() + 600
                return None, f"{label}: HTTP 401 (key invalid/exhausted)"
            if resp.status_code == 403:
                _KEY_COOLDOWN[scraperapi_key] = time.time() + 600
                _b_low = (resp.text or "")[:600].lower()
                if any(w in _b_low for w in ("credit", "exhaust", "plan", "limit", "suspended")):
                    _KEY_LAST_REMAINING[scraperapi_key] = 0
                return None, f"{label}: HTTP 403 (key limit/auth)"
            if resp.status_code == 429:
                return None, f"{label}: HTTP 429 (rate limit)"
            if resp.status_code != 200:
                last_err = f"{label}: HTTP {resp.status_code}"
                continue
            credits_spent += _estimate_sapi_credits(params, resp.headers)

            text = resp.text or ""
            if "access denied" in text[:1000].lower() or "errors.edgesuite.net" in text[:1000].lower():
                last_err = f"{label}: Akamai Access Denied"
                continue

            try:
                data = resp.json()
                if isinstance(data, dict):
                    LAST_RAW_DEBUG["source"] = label
                    LAST_RAW_DEBUG["api_key"] = mask_api_key(scraperapi_key)
                    LAST_RAW_DEBUG["sku"] = sku
                    LAST_RAW_DEBUG["promotions_count"] = len(data.get("potentialPromotions") or [])
                    LAST_RAW_DEBUG["keys"] = list(data.keys())[:25]
                    parsed = _parse_ajio_pdp_dict(data, sku, label)
                    if parsed:
                        parsed["credits_used"] = credits_spent
                        parsed["visited_url"] = params.get("url", api_url)
                        parsed["api_key_masked"] = mask_api_key(scraperapi_key)
                        parsed["api_key_raw"] = scraperapi_key
                        parsed["fetch_method"] = label
                        globals()["_AJIO_PDP_FAST_TIER"] = (time.time(), label)
                        return parsed, ""
            except Exception:
                pass

            pdp_dict = _extract_preloaded_state(text)
            if pdp_dict:
                LAST_RAW_DEBUG["source"] = label
                LAST_RAW_DEBUG["api_key"] = mask_api_key(scraperapi_key)
                LAST_RAW_DEBUG["sku"] = sku
                LAST_RAW_DEBUG["keys"] = list(pdp_dict.keys())[:25]
                parsed = _parse_ajio_pdp_dict(pdp_dict, sku, label)
                if parsed:
                    parsed["credits_used"] = credits_spent
                    parsed["visited_url"] = params.get("url", resolved_url)
                    parsed["api_key_masked"] = mask_api_key(scraperapi_key)
                    parsed["api_key_raw"] = scraperapi_key
                    parsed["fetch_method"] = label
                    return parsed, ""

            last_err = f"{label}: parsed 0 price"
        except Exception as exc:
            last_err = f"{label}: {exc}"
    return None, last_err


async def _fetch_via_ajio_api(
    sku: str, cookies: List[Dict[str, Any]], proxy_url: str = "", timeout: float = 0.0
) -> Optional[Dict[str, Any]]:
    api_url = f"https://www.ajio.com/api/p/{sku}"
    headers = {
        "User-Agent": MOBILE_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-IN,en;q=0.9",
        "Referer": "https://www.ajio.com/",
    }
    cookie_header = _cookies_to_header(cookies)
    if cookie_header:
        headers["Cookie"] = cookie_header

    _eff_to = timeout if timeout > 0 else (4.0 if proxy_url else 5.0)
    client_kwargs: Dict[str, Any] = {"timeout": _eff_to, "follow_redirects": True}
    if proxy_url:
        client_kwargs["proxy"] = proxy_url

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(api_url, headers=headers)
            if resp.status_code != 200:
                return None
            data = resp.json()
            return _parse_ajio_pdp_dict(data, sku, "ajio_direct_json")
    except Exception:
        return None



def _parse_ajio_cart_vouchers_payload(payload: Dict[str, Any], selling_price: int) -> List[Dict[str, Any]]:
    """Parses Ajio guest cart voucher API response into normalized cart-verified coupon dicts."""
    out: List[Dict[str, Any]] = []
    seen = set()

    def _add_v(v: Any, eligible_flag: bool) -> None:
        if not isinstance(v, dict):
            return
        code = str(
            v.get("voucherCode") or v.get("code") or v.get("couponCode") or v.get("name") or ""
        ).strip()
        if not code or code.upper() in seen:
            return
        seen.add(code.upper())
        desc = _clean_html_text(
            str(v.get("description") or v.get("message") or v.get("offerDescription") or v.get("title") or "")
        )
        _av = v.get("appliedValue")
        sav = _parse_int(
            v.get("youSave") or v.get("saving") or v.get("savings") or v.get("discountValue")
            or v.get("voucherValue") or (_av.get("value") if isinstance(_av, dict) else _av)
        )
        shortfall = _parse_int(
            v.get("shopMoreAmount") or v.get("shortfall") or v.get("remainingAmount")
            or v.get("amountNeeded") or v.get("deltaAmount")
        )
        if not shortfall and desc:
            m_sf = re.search(r"shop\s+(?:for\s+)?(?:rs\.?|₹)\s*([\d,]+)(?:\.\d+)?\s*more", desc, re.I)
            if m_sf:
                shortfall = _parse_int(m_sf.group(1))
        min_p = _parse_int(
            v.get("minOrderValue") or v.get("minCartValue") or v.get("threshold") or v.get("qualifyingAmount")
        )
        if not eligible_flag and shortfall > 0:
            min_p = max(min_p, selling_price + shortfall)
        out.append({
            "code": code,
            "description": desc or ("Applicable in Ajio Bag" if eligible_flag else "Not applicable in Ajio Bag"),
            "best_price": max(0, selling_price - sav) if (eligible_flag and sav > 0) else 0,
            "max_saving": sav,
            "min_purchase": min_p,
            "cart_verified": True,
            "cart_eligible": eligible_flag,
            "cart_savings": sav if eligible_flag else 0,
            "cart_shortfall": shortfall if not eligible_flag else 0,
        })

    for k in ("applicableVouchers", "applicableCoupons", "applicable", "validVouchers"):
        arr = payload.get(k)
        if isinstance(arr, list):
            for v in arr:
                _add_v(v, True)
    for k in ("notApplicableVouchers", "inapplicableVouchers", "notApplicable", "ineligibleVouchers", "invalidVouchers"):
        arr = payload.get(k)
        if isinstance(arr, list):
            for v in arr:
                _add_v(v, False)
    # Unified voucherList with per-item isApplicable boolean
    for k in ("voucherList", "vouchers", "coupons"):
        arr = payload.get(k)
        if isinstance(arr, list):
            for v in arr:
                if isinstance(v, dict) and any(ak in v for ak in ("isApplicable", "applicable", "eligible", "isEligible")):
                    elig = bool(
                        v.get("isApplicable")
                        if "isApplicable" in v
                        else v.get("applicable", v.get("eligible", v.get("isEligible", False)))
                    )
                    _add_v(v, elig)
    return out


_AJIO_GUEST_CART_BLOCKED_UNTIL = 0.0
_AJIO_KEY_RECONCILE_CTR: Dict[str, int] = {}

async def verify_ajio_cart_coupons(
    variant_sku: str,
    selling_price: int,
    proxies: Optional[List[str]] = None,
    cookies: Optional[List[Dict[str, Any]]] = None,
) -> Optional[List[Dict[str, Any]]]:
    """
    Best-effort live Ajio Guest Cart verifier (no login required):
    1) Creates an anonymous guest cart
    2) Adds 1st in-stock size variant_sku (qty=1)
    3) Fetches live cart applicable / not-applicable vouchers with exact You Save & Shop More values.
    Returns None cleanly within <=7s if Akamai blocks guest cart POST from datacenter IPs (so PDP + verified rules take over).
    """
    global _AJIO_GUEST_CART_BLOCKED_UNTIL
    v_sku = (variant_sku or "").strip()
    if not v_sku or selling_price <= 0:
        return None
    if not proxies and time.time() < _AJIO_GUEST_CART_BLOCKED_UNTIL:
        return None

    headers = {
        "User-Agent": DESKTOP_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-IN,en;q=0.9",
        "Content-Type": "application/json",
        "Origin": "https://www.ajio.com",
        "Referer": f"https://www.ajio.com/p/{v_sku}",
    }
    ck_hdr = _cookies_to_header(cookies or [])
    if ck_hdr:
        headers["Cookie"] = ck_hdr

    px_targets = [px for px in (proxies or [])[:2] if px]
    targets: List[Optional[str]] = px_targets + [None]
    for px in targets:
        try:
            client_kw: Dict[str, Any] = {"timeout": 3.5, "follow_redirects": True}
            if px:
                client_kw["proxy"] = px
            async with httpx.AsyncClient(**client_kw) as c:
                # Step 1: Create anonymous guest cart
                cart_id = ""
                for create_url in (
                    "https://www.ajio.com/api/cart/create",
                    "https://www.ajio.com/api/v2/ajio/users/anonymous/carts?fields=DEFAULT",
                ):
                    try:
                        r1 = await c.post(create_url, headers=headers, json={})
                        if r1.status_code in (200, 201) and "access denied" not in (r1.text or "")[:400].lower():
                            j1 = r1.json()
                            if isinstance(j1, dict):
                                cart_id = str(j1.get("guid") or j1.get("code") or j1.get("cartId") or "").strip()
                                if cart_id:
                                    break
                    except Exception:
                        continue
                if not cart_id:
                    continue

                # Step 2: Add variant SKU (qty=1) to guest cart
                added = False
                for add_url, payload in (
                    (f"https://www.ajio.com/api/cart/{cart_id}/product/{v_sku}/add", {"quantity": 1}),
                    (
                        f"https://www.ajio.com/api/v2/ajio/users/anonymous/carts/{cart_id}/entries",
                        {"product": {"code": v_sku}, "quantity": 1},
                    ),
                ):
                    try:
                        r2 = await c.post(add_url, headers=headers, json=payload)
                        if r2.status_code in (200, 201) and "access denied" not in (r2.text or "")[:400].lower():
                            added = True
                            break
                    except Exception:
                        continue
                if not added:
                    continue

                # Step 3: Fetch live guest cart vouchers
                for v_url in (
                    f"https://www.ajio.com/api/cart/{cart_id}/vouchers",
                    f"https://www.ajio.com/api/v2/ajio/users/anonymous/carts/{cart_id}/vouchers",
                    f"https://www.ajio.com/api/cart/{cart_id}",
                ):
                    try:
                        r3 = await c.get(v_url, headers=headers)
                        if r3.status_code == 200 and "access denied" not in (r3.text or "")[:400].lower():
                            j3 = r3.json()
                            if isinstance(j3, dict):
                                parsed_v = _parse_ajio_cart_vouchers_payload(j3, selling_price)
                                if parsed_v:
                                    return parsed_v
                    except Exception:
                        continue
        except Exception:
            continue
    return None


def _merge_cart_coupons(pdp_coupons: List[Dict[str, Any]], cart_coupons: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Merges live Cart-verified vouchers over PDP coupons (cart truth wins on eligibility & savings)."""
    by_code: Dict[str, Dict[str, Any]] = {}
    for c in (pdp_coupons or []):
        k = str(c.get("code") or "").strip().upper()
        if k:
            by_code[k] = dict(c)
    for cc in (cart_coupons or []):
        k = str(cc.get("code") or "").strip().upper()
        if not k:
            continue
        if k in by_code:
            merged = dict(by_code[k])
            merged.update(cc)
            by_code[k] = merged
        else:
            by_code[k] = dict(cc)
    return list(by_code.values())

async def fetch_ajio_product(
    url: str,
    scraperapi_key: str = "",
    proxy_url: str = "",
    scraperapi_keys: Optional[List[str]] = None,
    proxies: Optional[List[str]] = None,
    verify_cart: bool = False,
) -> Dict[str, Any]:
    t0 = time.time()
    key_list = _rotate_keys(list(scraperapi_keys or []) + ([scraperapi_key] if scraperapi_key else []))
    eff_proxy = (proxy_url or os.getenv("PROXY_URL", "")).strip()

    resolved_url = await resolve_short_url(url, scraperapi_keys=key_list)
    sku = extract_ajio_sku(resolved_url)
    if not sku or sku == "unknown_sku" or "onelink.me" in resolved_url.lower():
        raise RuntimeError(
            "App short link resolve nahi ho paya. Dobara bhejein ya Settings mein ScraperAPI Keys check karein."
        )

    cookies = load_saved_cookies()

    # 1) Try saved Proxy Pool first (0 ScraperAPI credits!)
    proxy_pool = _rotate_proxies(list(proxies or []) + ([eff_proxy] if eff_proxy else []))
    for px in proxy_pool[:3]:
        res = await _fetch_via_ajio_api(sku, cookies, proxy_url=px)
        if res and res.get("current_price", 0) > 0:
            res["resolved_url"] = resolved_url
            res["credits_used"] = 0
            res["visited_url"] = f"https://www.ajio.com/api/p/{sku}"
            res["api_key_masked"] = f"Proxy {mask_proxy_label(px)}"
            res["fetch_method"] = "proxy_pool"
            if verify_cart and proxy_pool and res.get("first_in_stock_variant_sku"):
                try:
                    cv = await asyncio.wait_for(
                        verify_ajio_cart_coupons(res["first_in_stock_variant_sku"], int(res["current_price"]), proxies=proxy_pool, cookies=cookies),
                        timeout=3.0,
                    )
                    if cv:
                        res["coupons"] = _merge_cart_coupons(res.get("coupons") or [], cv)
                        res["cart_verified"] = True
                except Exception:
                    pass
            res["duration_sec"] = round(time.time() - t0, 1)
            return res

    # 1.5) Fast 0-credit Direct Mobile API probe (2.8s timeout; auto-skipped 30m if Render IP is blocked)
    global _AJIO_DIRECT_BLOCKED_UNTIL
    if time.time() >= _AJIO_DIRECT_BLOCKED_UNTIL:
        res_dir = await _fetch_via_ajio_api(sku, cookies, proxy_url=eff_proxy, timeout=2.8)
        if res_dir and res_dir.get("current_price", 0) > 0:
            res_dir["resolved_url"] = resolved_url
            res_dir["credits_used"] = 0
            res_dir["visited_url"] = f"https://www.ajio.com/api/p/{sku}"
            res_dir["api_key_masked"] = "Direct Mobile"
            res_dir["fetch_method"] = "ajio_direct_mobile_json"
            res_dir["duration_sec"] = round(time.time() - t0, 1)
            return res_dir
        _AJIO_DIRECT_BLOCKED_UNTIL = time.time() + 1800.0

    sapi_err = ""
    _now_ts = time.time()
    _total_deadline = time.monotonic() + 22.0
    _healthy_keys = [k for k in key_list if _KEY_LAST_REMAINING.get(k, 1) > 0 and _KEY_COOLDOWN.get(k, 0) <= _now_ts]
    for key in (_healthy_keys[:2] if _healthy_keys else key_list[:2]):
        if time.monotonic() >= _total_deadline - 2.0:
            break
        before_rem = _KEY_LAST_REMAINING.get(key)

        res, err = await _fetch_via_scraperapi(sku, resolved_url, key, cookies, deadline_mono=_total_deadline)
        if res and res.get("current_price", 0) > 0:
            res["resolved_url"] = resolved_url
            res["duration_sec"] = round(time.time() - t0, 1)
            raw_k = res.pop("api_key_raw", "") or key
            _a_cnt = _AJIO_KEY_RECONCILE_CTR.get(raw_k, 0) + 1
            _AJIO_KEY_RECONCILE_CTR[raw_k] = _a_cnt
            _est_a = int(res.get("credits_used") or 1)
            if before_rem is not None:
                after_rem = max(0, int(before_rem) - _est_a)
                res["credits_remaining"] = after_rem
                _KEY_LAST_REMAINING[raw_k] = after_rem
            if before_rem is None or (_a_cnt % 20 == 0) or (before_rem is not None and before_rem < 100):
                async def _bg_reconcile_ajio(_rk=raw_k):
                    try:
                        await asyncio.wait_for(check_scraperapi_key_detail(_rk), timeout=4.0)
                    except Exception:
                        pass
                try:
                    asyncio.create_task(_bg_reconcile_ajio())
                except Exception:
                    pass
            if verify_cart and proxy_pool and res.get("first_in_stock_variant_sku"):
                try:
                    cv = await asyncio.wait_for(
                        verify_ajio_cart_coupons(res["first_in_stock_variant_sku"], int(res["current_price"]), proxies=proxy_pool, cookies=cookies),
                        timeout=3.0,
                    )
                    if cv:
                        res["coupons"] = _merge_cart_coupons(res.get("coupons") or [], cv)
                        res["cart_verified"] = True
                except Exception:
                    pass
            return res
        sapi_err = err

    res = await _fetch_via_ajio_api(sku, cookies, proxy_url=eff_proxy)
    if res and res.get("current_price", 0) > 0:
        res["resolved_url"] = resolved_url
        res["credits_used"] = 0
        res["visited_url"] = f"https://www.ajio.com/api/p/{sku}"
        res["api_key_masked"] = "Direct"
        res["fetch_method"] = "ajio_direct_json"
        if verify_cart and proxy_pool and res.get("first_in_stock_variant_sku"):
            try:
                cv = await asyncio.wait_for(
                    verify_ajio_cart_coupons(res["first_in_stock_variant_sku"], int(res["current_price"]), proxies=proxy_pool, cookies=cookies),
                    timeout=3.0,
                )
                if cv:
                    res["coupons"] = _merge_cart_coupons(res.get("coupons") or [], cv)
                    res["cart_verified"] = True
            except Exception:
                pass
        res["duration_sec"] = round(time.time() - t0, 1)
        return res

    detail = f" ({sapi_err})" if sapi_err else ""
    raise RuntimeError(
        f"Ajio live fetch failed{detail}. ⚙️ Settings mein ScraperAPI Keys aur credits check karein."
    )


_PROXY_RR_IDX = 0


def normalize_proxy_url(raw: str) -> str:
    """Normalizes ip:port:user:pass, ip:port, or http://user:pass@ip:port into standard proxy URL."""
    s = (raw or "").strip()
    if not s or s.startswith("#"):
        return ""
    if "://" in s:
        return s
    parts = s.split(":")
    if len(parts) == 4:
        ip, port, user, pwd = (p.strip() for p in parts)
        if ip and port.isdigit():
            return f"http://{user}:{pwd}@{ip}:{port}"
    elif len(parts) == 2:
        ip, port = (p.strip() for p in parts)
        if ip and port.isdigit():
            return f"http://{ip}:{port}"
    return ""


def parse_proxy_lines(raw_text: str) -> List[str]:
    out: List[str] = []
    seen = set()
    for line in re.split(r"[\r\n,;]+", raw_text or ""):
        u = normalize_proxy_url(line)
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def mask_proxy_label(proxy_url: str) -> str:
    """Returns compact IP:PORT display label without exposing credentials."""
    try:
        p = urlparse(proxy_url)
        if p.hostname and p.port:
            return f"{p.hostname}:{p.port}"
        if p.hostname:
            return p.hostname
    except Exception:
        pass
    return proxy_url[:24]


def _rotate_proxies(proxies: List[str]) -> List[str]:
    global _PROXY_RR_IDX
    clean = [normalize_proxy_url(p) for p in proxies]
    clean = [p for p in clean if p]
    if not clean:
        return []
    start = _PROXY_RR_IDX % len(clean)
    _PROXY_RR_IDX = (start + 1) % len(clean)
    return clean[start:] + clean[:start]


async def test_single_proxy_ajio(proxy_url: str, test_sku: str = "443099865_blackcharcoal") -> Dict[str, Any]:
    """Tests whether a proxy can fetch live Ajio product JSON without Akamai block."""
    purl = normalize_proxy_url(proxy_url)
    lbl = mask_proxy_label(purl)
    if not purl:
        return {"proxy": proxy_url, "label": lbl, "ok": False, "status": "Invalid", "ms": 0}
    t0 = time.time()
    url = f"https://www.ajio.com/api/p/{test_sku}"
    headers = {
        "User-Agent": DESKTOP_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-IN,en;q=0.9",
        "Referer": "https://www.ajio.com/",
    }
    try:
        async with httpx.AsyncClient(proxy=purl, timeout=3.5, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
            ms = int((time.time() - t0) * 1000)
            if resp.status_code == 200:
                txt = resp.text or ""
                if "access denied" in txt[:600].lower() or "errors.edgesuite.net" in txt[:600].lower():
                    return {"proxy": purl, "label": lbl, "ok": False, "status": "Blocked (Akamai)", "ms": ms}
                try:
                    d = resp.json()
                    if isinstance(d, dict) and (_parse_int(d.get("price")) > 0 or d.get("name")):
                        return {"proxy": purl, "label": lbl, "ok": True, "status": f"Working ({ms/1000:.1f}s)", "ms": ms}
                except Exception:
                    pass
                return {"proxy": purl, "label": lbl, "ok": False, "status": "Bad JSON", "ms": ms}
            if resp.status_code in (403, 429):
                return {"proxy": purl, "label": lbl, "ok": False, "status": f"Blocked ({resp.status_code})", "ms": ms}
            if resp.status_code == 407:
                return {"proxy": purl, "label": lbl, "ok": False, "status": "Auth Failed (407)", "ms": ms}
            return {"proxy": purl, "label": lbl, "ok": False, "status": f"HTTP {resp.status_code}", "ms": ms}
    except httpx.TimeoutException:
        return {"proxy": purl, "label": lbl, "ok": False, "status": "Timeout", "ms": int((time.time() - t0) * 1000)}
    except Exception as exc:
        return {"proxy": purl, "label": lbl, "ok": False, "status": f"Dead ({type(exc).__name__})", "ms": int((time.time() - t0) * 1000)}


async def test_all_proxies_ajio(proxies: List[str], concurrency: int = 10) -> List[Dict[str, Any]]:
    sem = asyncio.Semaphore(max(1, concurrency))

    async def _run(p: str):
        async with sem:
            return await test_single_proxy_ajio(p)

    return list(await asyncio.gather(*(_run(p) for p in proxies)))


# ==================== EXPERIMENTAL: AJIO LIVE KEYWORD + PRICE-RANGE SEARCH ====================
_SEARCH_STOPWORDS = {
    "for", "foe", "fro", "fr", "men", "mens", "man", "women", "womens", "woman", "boys", "girls", "kids",
    "of", "in", "on", "the", "a", "an", "and", "with", "under", "above", "below", "rs", "inr", "to", "by",
}

# Soft style/season/material modifiers: Ajio already ranks by these; never drop valid items if title uses another word (e.g. "Woolen" vs "Winter")
_SEARCH_SOFT_MODIFIERS = {
    "winter", "summer", "monsoon", "warm", "thermal", "woolen", "wool", "cotton", "linen", "silk", "leather",
    "casual", "formal", "party", "sports", "sport", "athletic", "gym", "running", "walking", "training",
    "stylish", "latest", "new", "best", "trending", "branded", "original", "combo", "pack", "set",
    "slim", "regular", "relaxed", "oversized", "loose", "fit", "printed", "solid", "plain", "checked",
    "striped", "textured", "patterned", "daily", "wear", "office", "outdoor", "indoor", "unisex",
    "plus", "size", "big", "small", "long", "short", "full", "half", "sleeve", "sleeves", "light", "heavy",
}

# Rich Indian e-commerce synonym groups so "Winter Cap" matches "Beanie", "Shoes" matches "Sneakers/Trainers", etc.
_SEARCH_SYNONYMS: Dict[str, str] = {
    "cap": r"\b(?:caps?|beanies?|hats?|skull\s*caps?|balaclavas?|berets?|fedoras?|headwear|visors?|mufflers?|ear\s*warmers?|knit\s*caps?|monkey\s*caps?)\b",
    "beanie": r"\b(?:beanies?|caps?|hats?|skull\s*caps?|balaclavas?|headwear|knit)\b",
    "hat": r"\b(?:hats?|caps?|beanies?|fedoras?|berets?|headwear|visors?)\b",
    "shoe": r"\b(?:shoes?|sneakers?|trainers?|runners?|loafers?|boots?|footwear|cleats?|sliders?|sandals?|clogs?|slippers?|chappals?|oxfords?|derbys?|brogues?|mules?|espadrilles?|juttis?|mojaris?)\b",
    "sneaker": r"\b(?:sneakers?|shoes?|trainers?|runners?|footwear|high[\s-]?tops?|low[\s-]?tops?)\b",
    "slipper": r"\b(?:slippers?|sliders?|slides?|flip[\s-]?flops?|chappals?|clogs?|sandals?|footwear)\b",
    "sandal": r"\b(?:sandals?|sliders?|slippers?|chappals?|clogs?|floaters?|footwear)\b",
    "jacket": r"\b(?:jackets?|coats?|blazers?|windcheaters?|bombers?|puffers?|parkas?|gilets?|shrugs?|overcoats?|bikers?|varsity)\b",
    "hoodie": r"\b(?:hoodies?|sweatshirts?|pullovers?|fleece|jumpers?|sweaters?)\b",
    "sweatshirt": r"\b(?:sweatshirts?|hoodies?|pullovers?|fleece|sweaters?|jumpers?)\b",
    "sweater": r"\b(?:sweaters?|pullovers?|cardigans?|jumpers?|knitwear|sweatshirts?|hoodies?)\b",
    "jean": r"\b(?:jeans?|denims?|jeggings?)\b",
    "trouser": r"\b(?:trousers?|pants?|chinos?|cargos?|joggers?|track\s*pants?|slacks?|bottoms?)\b",
    "pant": r"\b(?:pants?|trousers?|chinos?|cargos?|joggers?|track\s*pants?|jeans?|bottoms?|pyjamas?|pajamas?)\b",
    "short": r"\b(?:shorts?|bermudas?|boxers?|capris?|trunks?)\b",
    "kurta": r"\b(?:kurtas?|kurtis?|tunics?|ethnic|pathanis?|sherwanis?)\b",
    "kurti": r"\b(?:kurtis?|kurtas?|tunics?|ethnic|tops?)\b",
    "bag": r"\b(?:bags?|backpacks?|rucksacks?|duffels?|duffles?|totes?|slings?|satchels?|pouches?|handbags?|clutches?|luggage|trolleys?|suitcases?|messengers?)\b",
    "backpack": r"\b(?:backpacks?|bags?|rucksacks?|daypacks?|laptop\s*bags?)\b",
    "watch": r"\b(?:watches?|smartwatches?|chronographs?|timepieces?|analog|digital)\b",
    "belt": r"\b(?:belts?|buckles?|straps?)\b",
    "sock": r"\b(?:socks?|anklets?|no[\s-]?show|crew\s*socks?|stockings?)\b",
    "glove": r"\b(?:gloves?|mittens?|hand\s*warmers?)\b",
    "sunglass": r"\b(?:sunglasses?|eyewear|shades?|goggles?|aviators?|wayfarers?)\b",
    "wallet": r"\b(?:wallets?|card\s*holders?|purses?|billfolds?|clutches?)\b",
    "bedsheet": r"\b(?:bedsheets?|bed\s*sheets?|bedcovers?|bed\s*covers?|fitted\s*sheets?|linen)\b",
}


def _detect_query_gender(query: str) -> str:
    """Detects explicit gender intent from query: 'men', 'women', 'boys', 'girls', 'kids', or ''."""
    q = f" {(query or '').lower()} "
    has_women = bool(re.search(r"\b(?:women|womens|woman|ladies|female)\b", q))
    has_men = bool(re.search(r"(?<!wo)\b(?:men|mens|man|male|gents)\b", q))
    has_girls = bool(re.search(r"\b(?:girl|girls)\b", q))
    has_boys = bool(re.search(r"\b(?:boy|boys)\b", q))
    has_kids = bool(re.search(r"\b(?:kid|kids|toddler|infant|baby|junior)\b", q))
    if has_women and not has_men:
        return "women"
    if has_men and not has_women:
        return "men"
    if has_girls and not has_boys:
        return "girls"
    if has_boys and not has_girls:
        return "boys"
    if has_kids:
        return "kids"
    return ""


def _matches_strict_query(query: str, brand: str, title: str, color: str, brick: str, segment: str = "") -> bool:
    """Strict Gender + Brand + Category relevance filter with Indian e-commerce synonyms:
    - 'PERFORMAX jacket for men' -> ONLY Men's PERFORMAX Jackets (blocks Women, Sweatshirts, other brands!).
    - 'Winter Cap For Men' -> Men's Caps & Beanies (synonym match for cap<->beanie, blocks Women & non-caps)."""
    q_low = (query or "").strip().lower()
    if not q_low:
        return True
    hay = f" {brand} {title} {color} {brick} {segment} ".lower()

    # 1. STRICT GENDER GUARD (Never show Women's items for 'men' queries or Men's items for 'women' queries!)
    q_gender = _detect_query_gender(q_low)
    if q_gender == "men":
        if re.search(r"\b(?:women|womens|woman|ladies|female|girl|girls)\b", hay):
            return False
    elif q_gender == "women":
        if re.search(r"(?<!wo)\b(?:men|mens|man|male|gents|boy|boys)\b", hay):
            return False
    elif q_gender == "boys":
        if re.search(r"\b(?:women|womens|woman|ladies|girl|girls)\b", hay):
            return False
    elif q_gender == "girls":
        if re.search(r"(?<!wo)\b(?:men|mens|man|boy|boys)\b", hay):
            return False

    tokens = [t for t in re.findall(r"[a-z0-9]+", q_low) if len(t) >= 2 and t not in _SEARCH_STOPWORDS]
    if not tokens:
        return True

    # 2. NEGATIVE CROSS-CATEGORY CONFLICT GUARDS
    wants_shirt = any(t in ("shirt", "shirts") for t in tokens)
    wants_tshirt = any(t in ("tshirt", "tshirts", "tee", "tees", "polo", "sweatshirt", "sweatshirts") for t in tokens) or bool(re.search(r"\bt[\s-]?shirts?\b", q_low))
    if wants_tshirt and not wants_shirt:
        if not re.search(r"\b(?:t[\s-]?shirts?|tees?|polos?|sweatshirts?|sweatshi\w*|henleys?|vests?|tops?)\b", hay):
            return False
    elif wants_shirt and not wants_tshirt:
        if re.search(r"\b(?:t[\s-]?shirts?|tees?|polos?|sweatshirts?|sweatshi\w*|hoodies?)\b", hay):
            return False
        if not re.search(r"(?<![a-z\-])\bshirts?\b", hay):
            return False

    wants_jacket = any(t in ("jacket", "jackets") for t in tokens)
    if wants_jacket:
        if not re.search(_SEARCH_SYNONYMS["jacket"], hay):
            return False
        if re.search(r"\b(?:sweatshirts?|sweatshi\w*|t[\s-]?shirts?|tees?|polos?|pullovers?)\b", hay) and not re.search(r"\bjackets?\b", hay):
            return False

    wants_jeans = any(t in ("jean", "jeans") for t in tokens)
    if wants_jeans and not re.search(_SEARCH_SYNONYMS["jean"], hay):
        return False

    wants_shoes = any(t in ("shoe", "shoes", "sneaker", "sneakers") for t in tokens)
    if wants_shoes and re.search(r"\b(?:socks?|laces?|insoles?|polish|cleaner)\b", hay) and not re.search(_SEARCH_SYNONYMS["shoe"], hay):
        return False

    wants_cap = any(t in ("cap", "caps", "beanie", "beanies", "hat", "hats") for t in tokens)
    if wants_cap:
        if re.search(r"\b(?:shoes?|sneakers?|jeans?|trousers?|pants?|shirts?|t[\s-]?shirts?|kurtas?|sarees?)\b", hay) and not re.search(_SEARCH_SYNONYMS["cap"], hay):
            return False

    # 3. EVERY CORE (NON-MODIFIER) TOKEN MUST MATCH (Brand + Product Type both enforced!)
    core_tokens = [t for t in tokens if t not in _SEARCH_SOFT_MODIFIERS]
    if not core_tokens:
        return True

    hay_words = set(re.findall(r"[a-z0-9]+", hay))
    for tok in core_tokens:
        stem = tok[:-1] if (len(tok) > 3 and tok.endswith("s") and not tok.endswith("ss")) else tok
        if tok == "beanies":
            syn_key = "beanie"
        elif tok in ("sunglasses", "sunglass"):
            syn_key = "sunglass"
        elif tok.endswith("ies") and len(tok) > 4:
            syn_key = tok[:-3] + "y"
        else:
            syn_key = stem

        syn_pat = _SEARCH_SYNONYMS.get(syn_key) or _SEARCH_SYNONYMS.get(tok)
        if syn_pat and re.search(syn_pat, hay):
            continue
        if re.search(rf"(?<![a-z0-9]){re.escape(stem)}[a-z0-9]*", hay):
            continue
        # 1-char typo tolerance for brand/non-category words >= 5 chars (e.g. "netplat" -> "netplay")
        if len(stem) >= 5 and syn_key not in _SEARCH_SYNONYMS and stem not in ("shirt", "tshirt", "kurta", "kurti", "saree", "dress", "skirt", "jeans"):
            from difflib import SequenceMatcher
            if any(len(w) >= 4 and abs(len(w) - len(stem)) <= 2 and SequenceMatcher(None, stem, w).ratio() >= 0.80 for w in hay_words):
                continue
        return False

    return True


def _is_valid_ajio_search_json(js: Any) -> bool:
    """True for any real Ajio /api/search JSON (including valid 200 OK 0-result responses so we never burn 80+ credits retrying!)."""
    if not isinstance(js, dict):
        return False
    return (
        isinstance(js.get("products"), list)
        or bool(_extract_ajio_search_redirect(js))
        or isinstance(js.get("pagination"), dict)
        or "freeTextSearch" in js
        or "currentQuery" in js
    )


def _extract_ajio_search_redirect(data: Any) -> str:
    """Extracts direct Ajio PDP redirect returned by /api/search (e.g. redirect='/p/443118128_stone')."""
    if not isinstance(data, dict):
        return ""
    for k in ("redirect", "keywordRedirectUrl", "redirectUrl", "redirectURL", "redirect_url", "pdpUrl", "url"):
        val = str(data.get(k) or "").strip()
        if "/p/" in val:
            if val.startswith("http"):
                return val
            return "https://www.ajio.com" + (val if val.startswith("/") else "/" + val)
    # Fallback regex scan supporting both bare '/p/443118128_stone' and '/slug/p/443118128_stone'
    try:
        raw_s = json.dumps(data, ensure_ascii=False)
        m = re.search(r'"((?:https?://www\.ajio\.com)?(?:/[^"\s]*)?/p/\d+(?:_[a-zA-Z0-9]+)?)"', raw_s)
        if m:
            u = m.group(1)
            return u if u.startswith("http") else ("https://www.ajio.com" + u)
    except Exception:
        pass
    return ""


def _parse_ajio_search_json(
    data: Dict[str, Any],
    min_price: int = 0,
    max_price: int = 0,
    query: str = "",
) -> Dict[str, Any]:
    """Parses Ajio /api/search JSON response into clean normalized product items with strict price-range filtering."""
    raw_products = data.get("products") if isinstance(data, dict) else None
    if not isinstance(raw_products, list) or not raw_products:
        _redir = _extract_ajio_search_redirect(data)
        if _redir:
            _m_sku = re.search(r"/p/([^/?#]+)", _redir)
            _r_sku = _m_sku.group(1) if _m_sku else (query or "")
            return {
                "items": [{"sku": _r_sku, "url": _redir, "title": query or _r_sku, "brand": "Ajio", "price": 0, "mrp": 0, "discount_pct": 0, "image_url": ""}],
                "redirect_url": _redir,
                "brands": [],
                "total_scanned": 1,
                "total_on_ajio": 1,
                "scanned_min_price": 0,
                "scanned_max_price": 0,
            }
        return {"items": [], "brands": [], "total_scanned": 0, "total_on_ajio": 0, "scanned_min_price": 0, "scanned_max_price": 0}

    pagination = data.get("pagination") if isinstance(data.get("pagination"), dict) else {}
    total_on_ajio = _parse_int(pagination.get("totalResults")) or len(raw_products)

    items: List[Dict[str, Any]] = []
    relaxed_items: List[Dict[str, Any]] = []
    fallback_items: List[Dict[str, Any]] = []
    seen_skus = set()

    for prod in raw_products:
        if not isinstance(prod, dict):
            continue
        sku = str(prod.get("code") or "").strip()
        if not sku or sku in seen_skus:
            continue
        seen_skus.add(sku)

        fnl = prod.get("fnlColorVariantData") if isinstance(prod.get("fnlColorVariantData"), dict) else {}
        brand = _clean_html_text(
            str(fnl.get("brandName") or prod.get("brandName") or prod.get("brandTypeName") or "Ajio")
        )
        title = _clean_html_text(str(prod.get("name") or sku))

        pr_obj = prod.get("price") if isinstance(prod.get("price"), dict) else {}
        mrp_obj = prod.get("wasPriceData") if isinstance(prod.get("wasPriceData"), dict) else {}
        off_obj = prod.get("offerPrice") if isinstance(prod.get("offerPrice"), dict) else {}

        price = _parse_int(pr_obj.get("value") or pr_obj.get("formattedValue") or prod.get("price"))
        mrp = _parse_int(mrp_obj.get("value") or mrp_obj.get("formattedValue") or price)
        if mrp < price:
            mrp = price
        offer_price = _parse_int(off_obj.get("value") or off_obj.get("formattedValue") or 0)
        if not (0 < offer_price < price):
            offer_price = 0

        if price <= 0:
            continue
        in_price_range = True
        if min_price > 0 and price < min_price:
            in_price_range = False
        if max_price > 0 and price > max_price:
            in_price_range = False

        disc_pct = _parse_int(prod.get("discountPercent"))
        if disc_pct <= 0 and mrp > price:
            disc_pct = int(round(((mrp - price) / mrp) * 100))

        brick_txt = _clean_html_text(str(prod.get("brickNameText") or prod.get("brickName") or prod.get("verticalNameText") or ""))
        raw_col = _clean_html_text(str(fnl.get("color") or prod.get("color") or fnl.get("colorGroup") or ""))
        if not raw_col and "_" in sku:
            raw_col = sku.split("_", 1)[1]
        if "_" in raw_col and raw_col.split("_", 1)[0].isdigit():
            raw_col = raw_col.split("_", 1)[1]
        color = raw_col.replace("-", " ").strip().title() if raw_col else ""

        seg_txt = _clean_html_text(str(prod.get("segmentNameText") or prod.get("gender") or ""))
        strict_ok = (not query) or _matches_strict_query(query, brand, title, color, brick_txt, seg_txt)
        q_gen = _detect_query_gender((query or "").lower()) if query else ""
        hay_g = f" {brand} {title} {brick_txt} {seg_txt} ".lower()
        gender_ok = True
        if q_gen == "men" and re.search(r"\b(?:women|womens|woman|ladies|female|girl|girls)\b", hay_g):
            gender_ok = False
        elif q_gen == "women" and re.search(r"(?<!wo)\b(?:men|mens|man|male|gents|boy|boys)\b", hay_g):
            gender_ok = False

        coupon_savings = (price - offer_price) if (0 < offer_price < price) else 0
        coupon_status = str(prod.get("couponStatus") or "").strip()
        coupon_code = str(
            prod.get("couponCode")
            or prod.get("voucherCode")
            or (off_obj.get("couponCode") if isinstance(off_obj, dict) else "")
            or ""
        ).strip()
        if not coupon_code:
            for promo_key in ("promotions", "potentialPromotions"):
                plist = prod.get(promo_key)
                if isinstance(plist, list):
                    for pm in plist:
                        if isinstance(pm, dict) and pm.get("code"):
                            coupon_code = str(pm["code"]).strip()
                            break
                if coupon_code:
                    break
        prod_sizes = []
        oos_sizes = []
        for sz_key in ("sizes", "availableSizes", "variantOptions"):
            sv = prod.get(sz_key)
            if isinstance(sv, list):
                for entry in sv:
                    if isinstance(entry, dict):
                        sn = str(entry.get("size") or entry.get("name") or entry.get("scDisplaySize") or "").strip()
                        if sn:
                            st = str((entry.get("stock") or {}).get("stockLevelStatus") or "inStock").lower()
                            if "out" in st:
                                oos_sizes.append(sn)
                            else:
                                prod_sizes.append(sn)
                    elif isinstance(entry, str) and entry.strip():
                        prod_sizes.append(entry.strip())
                if prod_sizes or oos_sizes:
                    break

        img_url = ""
        for img_list in (prod.get("images"), prod.get("extraImages")):
            if isinstance(img_list, list):
                for im in img_list:
                    if isinstance(im, dict) and im.get("url"):
                        img_url = str(im["url"]).strip()
                        break
                    elif isinstance(im, dict) and isinstance(im.get("images"), list):
                        for sub_im in im["images"]:
                            if isinstance(sub_im, dict) and sub_im.get("url"):
                                img_url = str(sub_im["url"]).strip()
                                break
                    if img_url:
                        break
            if img_url:
                break
        if not img_url and fnl.get("outfitPictureURL"):
            img_url = str(fnl["outfitPictureURL"]).strip()
        if img_url.startswith("//"):
            img_url = "https:" + img_url
        elif img_url.startswith("/"):
            img_url = "https://assets.ajio.com" + img_url
        if img_url.startswith("http"):
            img_url = _upgrade_ajio_image_hd(img_url)

        rel_u = str(prod.get("url") or "").strip()
        if rel_u.startswith("http"):
            full_url = rel_u
        elif rel_u.startswith("/"):
            full_url = "https://www.ajio.com" + rel_u
        else:
            full_url = f"https://www.ajio.com/p/{sku}"

        rating = prod.get("averageRating")
        rating_str = f"{float(rating):.1f}" if rating not in (None, "", 0, "0") else ""
        rating_cnt = _parse_int(prod.get("ratingCount"))

        item_obj = {
            "sku": sku,
            "brand": brand,
            "title": title,
            "price": price,
            "mrp": mrp,
            "discount_pct": disc_pct,
            "offer_price": offer_price,
            "coupon_code": coupon_code,
            "coupon_savings": coupon_savings,
            "coupon_status": coupon_status,
            "sizes": list(dict.fromkeys(prod_sizes))[:12],
            "oos_sizes": list(dict.fromkeys(oos_sizes))[:12],
            "color": color,
            "image_url": img_url,
            "url": full_url,
            "rating": rating_str,
            "rating_count": rating_cnt,
        }
        if strict_ok and in_price_range:
            items.append(item_obj)

    all_scanned_prices = []
    for prod in raw_products:
        if isinstance(prod, dict):
            po = prod.get("price") if isinstance(prod.get("price"), dict) else {}
            pv = _parse_int(po.get("value") or po.get("formattedValue") or prod.get("price"))
            if pv > 0:
                all_scanned_prices.append(pv)
    brand_counts: Dict[str, int] = {}
    for it in items:
        b = str(it.get("brand") or "").strip()
        if b and b.lower() != "ajio":
            brand_counts[b] = brand_counts.get(b, 0) + 1

    facet_brands: List[Dict[str, Any]] = []
    facets = data.get("facets") if isinstance(data, dict) else None
    if isinstance(facets, list):
        for fc in facets:
            if not isinstance(fc, dict):
                continue
            fc_id = str(fc.get("code") or fc.get("name") or "").lower()
            if "brand" in fc_id and isinstance(fc.get("values"), list):
                for fv in fc["values"]:
                    if isinstance(fv, dict):
                        bn = _clean_html_text(str(fv.get("name") or fv.get("displayName") or "")).strip()
                        bc = _parse_int(fv.get("count"))
                        if bn and bc > 0:
                            facet_brands.append({"name": bn, "count": bc})
                break

    brands_out: List[Dict[str, Any]] = []
    seen_b = set()
    for bn, bc in sorted(brand_counts.items(), key=lambda kv: (-kv[1], kv[0].lower())):
        seen_b.add(bn.lower())
        brands_out.append({"name": bn, "count": bc, "in_results": True})
    for fb in sorted(facet_brands, key=lambda x: -x["count"]):
        if fb["name"].lower() not in seen_b and len(brands_out) < 24:
            seen_b.add(fb["name"].lower())
            brands_out.append({"name": fb["name"], "count": fb["count"], "in_results": False})

    items.sort(key=lambda x: x["price"])
    return {
        "items": items,
        "brands": brands_out[:22],
        "total_scanned": len(raw_products),
        "total_on_ajio": total_on_ajio,
        "scanned_min_price": min(all_scanned_prices) if all_scanned_prices else 0,
        "scanned_max_price": max(all_scanned_prices) if all_scanned_prices else 0,
    }


def _merge_ajio_search_pages(pages: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Merges multiple parsed Ajio search pages, deduplicating by SKU and rebuilding brand counts."""
    merged_items: List[Dict[str, Any]] = []
    seen_skus = set()
    total_scanned = 0
    total_on_ajio = 0
    s_mins: List[int] = []
    s_maxs: List[int] = []
    facet_brands_pool: List[Dict[str, Any]] = []

    for pg in pages:
        if not isinstance(pg, dict):
            continue
        total_scanned += int(pg.get("total_scanned") or 0)
        total_on_ajio = max(total_on_ajio, int(pg.get("total_on_ajio") or 0))
        if int(pg.get("scanned_min_price") or 0) > 0:
            s_mins.append(int(pg["scanned_min_price"]))
        if int(pg.get("scanned_max_price") or 0) > 0:
            s_maxs.append(int(pg["scanned_max_price"]))
        for fb in (pg.get("brands") or []):
            if isinstance(fb, dict) and fb.get("name"):
                facet_brands_pool.append(fb)
        for it in (pg.get("items") or []):
            sku = str(it.get("sku") or "").strip()
            if sku and sku not in seen_skus:
                seen_skus.add(sku)
                merged_items.append(it)

    brand_counts: Dict[str, int] = {}
    for it in merged_items:
        b = str(it.get("brand") or "").strip()
        if b and b.lower() != "ajio":
            brand_counts[b] = brand_counts.get(b, 0) + 1

    brands_out: List[Dict[str, Any]] = []
    seen_b = set()
    for bn, bc in sorted(brand_counts.items(), key=lambda kv: (-kv[1], kv[0].lower())):
        seen_b.add(bn.lower())
        brands_out.append({"name": bn, "count": bc, "in_results": True})
    for fb in sorted(facet_brands_pool, key=lambda x: -int(x.get("count") or 0)):
        bn = str(fb.get("name") or "").strip()
        if bn and bn.lower() not in seen_b and len(brands_out) < 24:
            seen_b.add(bn.lower())
            brands_out.append({"name": bn, "count": int(fb.get("count") or 0), "in_results": False})

    merged_items.sort(key=lambda x: x["price"])
    return {
        "items": merged_items,
        "brands": brands_out[:22],
        "total_scanned": total_scanned,
        "total_on_ajio": total_on_ajio,
        "scanned_min_price": min(s_mins) if s_mins else 0,
        "scanned_max_price": max(s_maxs) if s_maxs else 0,
    }


_AJIO_SEARCH_SEM: Optional[asyncio.Semaphore] = None


def _get_ajio_search_sem() -> asyncio.Semaphore:
    global _AJIO_SEARCH_SEM
    if _AJIO_SEARCH_SEM is None:
        _AJIO_SEARCH_SEM = asyncio.Semaphore(6)
    return _AJIO_SEARCH_SEM


async def search_ajio_products(
    query: str,
    min_price: int = 0,
    max_price: int = 0,
    page_size: int = 45,
    scraperapi_keys: Optional[List[str]] = None,
    proxies: Optional[List[str]] = None,
    sort_by: str = "prce-asc",
    brands: Optional[List[str]] = None,
    sizes: Optional[List[str]] = None,
    start_page: int = 0,
    max_pages: int = 3,
) -> Dict[str, Any]:
    """
    Live-searches Ajio catalog via /api/search with multi-page parallel fetch (up to max_pages x 45 = 135+ items).
    Uses ScraperAPI IN -> Direct -> Proxy fallback, remembers the fastest working backend for extra pages.
    """
    from urllib.parse import urlencode

    q_clean = re.sub(r"\s+", " ", (query or "").strip())
    if not q_clean:
        raise ValueError("Empty search query")

    valid_sorts = {"prce-asc", "prce-desc", "discount-desc", "newn", "relevance"}
    eff_sort = sort_by if sort_by in valid_sorts else "prce-asc"
    eff_ps = min(45, max(10, int(page_size)))
    eff_start = max(0, int(start_page))
    eff_max_pages = max(1, min(5, int(max_pages)))

    facet_parts: List[str] = []
    _q_gen = _detect_query_gender(q_clean)
    _gen_facet_map = {"men": "Men", "women": "Women", "boys": "Boys", "girls": "Girls"}
    if _q_gen in _gen_facet_map:
        facet_parts.append(f"genderfilter:{_gen_facet_map[_q_gen]}")
    if min_price > 0 or max_price > 0:
        lo = max(0, int(min_price))
        hi = int(max_price) if max_price > 0 else 999999
        facet_parts.append(f"price:{lo}-{hi}")
    for b_sel in (brands or []):
        bs = str(b_sel or "").strip()
        if bs:
            facet_parts.append(f"brand:{bs}")
    for s_sel in (sizes or []):
        ss = str(s_sel or "").strip().upper()
        if ss and ss not in ("ANY", "ALL"):
            facet_parts.append(f"verticalsizegroupformat:{ss}")

    # Ajio's prce-asc returns ₹80 briefs/socks/polo t-shirts before actual shirts/jackets.
    # Query Ajio with 'relevance' so pages 0-2 contain actual matching products, then sort locally by eff_sort.
    api_sort = "relevance" if eff_sort == "prce-asc" else eff_sort

    def _build_url(pg_num: int) -> str:
        qp: Dict[str, Any] = {
            "fields": "SITE",
            "currentPage": pg_num,
            "pageSize": eff_ps,
            "format": "json",
            "query": f"{q_clean}:{api_sort}",
            "sortBy": api_sort,
            "gridColumns": 3,
            "advfilter": "true",
            "platform": "Desktop",
            "is_ads_enable_plp": "false",
        }
        if facet_parts:
            qp["facets"] = ":".join(facet_parts)
        return f"https://www.ajio.com/api/search?{urlencode(qp)}"

    first_url = _build_url(eff_start)
    headers = {
        "User-Agent": DESKTOP_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-IN,en;q=0.9",
        "Referer": "https://www.ajio.com/",
    }

    errors: List[str] = []
    client = _get_http_client()
    _raw_sk = [k.strip() for k in (scraperapi_keys or []) if k and k.strip()]
    _now_sk = time.time()
    keys = [k for k in _raw_sk if _KEY_LAST_REMAINING.get(k, 1) > 0 and _KEY_COOLDOWN.get(k, 0) <= _now_sk] or _raw_sk
    # Round-robin rotate keys across concurrent users/bulk scans so all requests don't hammer keys[0] and trigger 429!
    if len(keys) > 1:
        _rr = int(globals().get("_AJIO_SEARCH_RR", 0))
        globals()["_AJIO_SEARCH_RR"] = (_rr + 1) % len(keys)
        _off = _rr % len(keys)
        keys = keys[_off:] + keys[:_off]

    first_parsed: Optional[Dict[str, Any]] = None
    win_backend: Optional[Dict[str, Any]] = None
    total_credits = 0

    # 1. Fetch first page (or ALL pages in parallel when fast tier is warm!) for minimum live latency
    _tiers = [
        ("sapi_ajio_search", {"country_code": "in", "device_type": "mobile"}, 8.0),
        ("sapi_ajio_search_prem", {"country_code": "in", "device_type": "mobile", "premium": "true"}, 12.0),
    ]
    _last_m = globals().get("_AJIO_SEARCH_FAST_TIER")
    if _last_m and (time.time() - _last_m[0]) < 900 and _last_m[1] == "sapi_ajio_search":
        _tiers.reverse()

    # Parallel turbo path: if fast tier is warm and we have keys + multiple pages, fire pages concurrently right away!
    _turbo_pages: List[Dict[str, Any]] = []
    if _last_m and (time.time() - _last_m[0]) < 900 and keys and eff_max_pages > 1:
        _t_lbl, _t_extra, _t_out = _tiers[0]
        _t_key = keys[0]
        _par_cnt = 2 if _t_lbl == "sapi_ajio_search_prem" else min(eff_max_pages, 3)
        async def _fetch_turbo(pg_idx: int):
            u = _build_url(pg_idx)
            params = {"api_key": _t_key, "url": u, **_t_extra}
            _t_srch = time.monotonic()
            try:
                r = await client.get("https://api.scraperapi.com", params=params, timeout=_t_out)
                logger.info("[PERF] AJIO_SEARCH_TURBO pg=%d tier=%s status=%d ms=%d", pg_idx, _t_lbl, r.status_code, int((time.monotonic() - _t_srch) * 1000))
                if r.status_code == 200 and "access denied" not in (r.text or "")[:800].lower():
                    cr = _estimate_sapi_credits(params, r.headers)
                    js = r.json()
                    if _is_valid_ajio_search_json(js):
                        return _parse_ajio_search_json(js, min_price=min_price, max_price=max_price, query=q_clean), cr
            except Exception:
                pass
            return None, 0
        _t_res = await asyncio.gather(*(_fetch_turbo(eff_start + i) for i in range(_par_cnt)))
        for _pr, _pcr in _t_res:
            total_credits += _pcr
            if _pr is not None:
                _turbo_pages.append(_pr)
        if _turbo_pages:
            first_parsed = _turbo_pages[0]
            win_backend = {"kind": "sapi", "label": _t_lbl, "key": _t_key, "extra": _t_extra, "t_out": _t_out}
            globals()["_AJIO_SEARCH_FAST_TIER"] = (time.time(), _t_lbl)
    async with _get_ajio_search_sem():
        for key in ([] if first_parsed is not None else keys):
            for label, extra, t_out in _tiers:
                params = {"api_key": key, "url": first_url, **extra}
                try:
                    r = await client.get("https://api.scraperapi.com", params=params, timeout=t_out)
                    if r.status_code in (401, 403, 429):
                        errors.append(f"{label}: HTTP {r.status_code}")
                        break
                    if r.status_code != 200:
                        errors.append(f"{label}: HTTP {r.status_code}")
                        continue
                    total_credits += _estimate_sapi_credits(params, r.headers)
                    if "access denied" in (r.text or "")[:800].lower():
                        errors.append(f"{label}: Akamai")
                        continue
                    js = r.json()
                    if _is_valid_ajio_search_json(js):
                        first_parsed = _parse_ajio_search_json(js, min_price=min_price, max_price=max_price, query=q_clean)
                        win_backend = {"kind": "sapi", "label": label, "key": key, "extra": extra, "t_out": t_out}
                        globals()["_AJIO_SEARCH_FAST_TIER"] = (time.time(), label)
                        break
                except Exception as exc:
                    errors.append(f"{label}: {str(exc)[:50]}")
            if first_parsed is not None:
                break

    # Fallback 1: Direct Ajio API
    if first_parsed is None:
        try:
            r = await client.get(first_url, headers=headers, timeout=6.0)
            if r.status_code == 200 and "access denied" not in (r.text or "")[:800].lower():
                js = r.json()
                if _is_valid_ajio_search_json(js):
                    first_parsed = _parse_ajio_search_json(js, min_price=min_price, max_price=max_price, query=q_clean)
                    win_backend = {"kind": "direct", "label": "ajio_direct_search"}
            else:
                errors.append(f"direct: HTTP {r.status_code}")
        except Exception as exc:
            errors.append(f"direct: {str(exc)[:50]}")

    # Fallback 2: User proxies
    if first_parsed is None:
        for px in (proxies or [])[:2]:
            try:
                async with httpx.AsyncClient(proxy=px, timeout=6.0, follow_redirects=True) as pclient:
                    r = await pclient.get(first_url, headers=headers)
                if r.status_code == 200 and "access denied" not in (r.text or "")[:800].lower():
                    js = r.json()
                    if _is_valid_ajio_search_json(js):
                        first_parsed = _parse_ajio_search_json(js, min_price=min_price, max_price=max_price, query=q_clean)
                        win_backend = {"kind": "proxy", "label": "proxy_ajio_search", "proxy": px}
                        break
            except Exception as exc:
                errors.append(f"proxy: {str(exc)[:40]}")

    if first_parsed is None or win_backend is None:
        raise RuntimeError(f"Ajio search failed ({'; '.join(errors[-3:]) or 'blocked'})")

    # 2. If Ajio has more products beyond page 0, fetch remaining pages (up to eff_max_pages) concurrently!
    total_on_ajio = int(first_parsed.get("total_on_ajio") or 0)
    first_scanned = int(first_parsed.get("total_scanned") or 0)
    pages_collected = list(_turbo_pages) if _turbo_pages else [first_parsed]
    pages_fetched = len(pages_collected)

    if not _turbo_pages and eff_max_pages > 1 and first_scanned > 0 and total_on_ajio > (eff_start + 1) * eff_ps:
        needed_extra = min(
            eff_max_pages - 1,
            max(0, ((total_on_ajio - 1) // eff_ps) - eff_start),
        )
        # Don't burn premium (10-cr) credits on extra pages unless needed; standard 1-cr / direct / proxy fetches all in parallel
        if win_backend.get("label") == "sapi_ajio_search_prem":
            needed_extra = min(needed_extra, 1)

        if needed_extra > 0:
            async def _fetch_extra(pg_idx: int) -> Tuple[Optional[Dict[str, Any]], int]:
                u = _build_url(pg_idx)
                try:
                    if win_backend["kind"] == "sapi":
                        params = {"api_key": win_backend["key"], "url": u, **win_backend["extra"]}
                        r = await client.get("https://api.scraperapi.com", params=params, timeout=min(14.0, win_backend["t_out"]))
                        if r.status_code == 200 and "access denied" not in (r.text or "")[:800].lower():
                            cr = _estimate_sapi_credits(params, r.headers)
                            js = r.json()
                            if _is_valid_ajio_search_json(js):
                                return _parse_ajio_search_json(js, min_price=min_price, max_price=max_price, query=q_clean), cr
                    elif win_backend["kind"] == "direct":
                        r = await client.get(u, headers=headers, timeout=6.0)
                        if r.status_code == 200 and "access denied" not in (r.text or "")[:800].lower():
                            js = r.json()
                            if _is_valid_ajio_search_json(js):
                                return _parse_ajio_search_json(js, min_price=min_price, max_price=max_price, query=q_clean), 0
                    elif win_backend["kind"] == "proxy":
                        async with httpx.AsyncClient(proxy=win_backend["proxy"], timeout=6.0, follow_redirects=True) as pclient:
                            r = await pclient.get(u, headers=headers)
                        if r.status_code == 200 and "access denied" not in (r.text or "")[:800].lower():
                            js = r.json()
                            if _is_valid_ajio_search_json(js):
                                return _parse_ajio_search_json(js, min_price=min_price, max_price=max_price, query=q_clean), 0
                except Exception:
                    pass
                return None, 0

            extra_results = await asyncio.gather(*(_fetch_extra(eff_start + 1 + i) for i in range(needed_extra)))
            for pg_res, cr_used in extra_results:
                total_credits += cr_used
                if pg_res is not None:
                    pages_collected.append(pg_res)
                    pages_fetched += 1

    merged = _merge_ajio_search_pages(pages_collected) if len(pages_collected) > 1 else first_parsed
    for _it in (merged.get("items") or []):
        _it.pop("_in_range", None)
    if eff_sort == "prce-asc":
        merged["items"].sort(key=lambda x: x.get("price", 0))
    elif eff_sort == "prce-desc":
        merged["items"].sort(key=lambda x: -x.get("price", 0))
    elif eff_sort == "discount-desc":
        merged["items"].sort(key=lambda x: (-x.get("discount_pct", 0), x.get("price", 0)))
    next_page = eff_start + pages_fetched
    merged["source"] = win_backend["label"]
    merged["credits_used"] = total_credits
    merged["search_url"] = first_url
    merged["next_page"] = next_page
    merged["has_more"] = (next_page * eff_ps) < int(merged.get("total_on_ajio") or 0)
    return merged
