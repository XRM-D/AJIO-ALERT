# DMRX ALERT | webapp_views.py | v69 · 19 Dec 2026 · 08:42 AM IST
"""
DMRX ALERT — Zero-OOM Dark-Mode Telegram Mini-App Views (Pure Stdlib)
Serves:
  - GET /history?pid=<id>&sig=<hmac>
  - GET /dashboard?cid=<chat_id>&sig=<hmac>
"""
from __future__ import annotations

import gzip
import hashlib
import html
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import httpx as _httpx
except Exception:
    _httpx = None
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from database import Alert, PriceSnapshot, Product, UserWatch

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))


_HIST_CACHE: Dict[str, Tuple[float, float, Dict[str, object]]] = {}
_HIST_CACHE_LOCK = threading.Lock()
_HIST_CACHE_MAX = 400
_HIST_TTL_OK = 86400.0   # 24 hours for valid history
_HIST_TTL_EMPTY = 180.0  # 3 min for transient empty/timeout

try:
    from curl_cffi import requests as _cffi_requests
except Exception:
    _cffi_requests = None

_BH_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 14) Chrome/126.0 Mobile Safari/537.36",
}
_BH_DESKTOP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
}

_BH_MOBILE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
    "Referer": "https://buyhatke.com/",
}
_BH_API_BLOCKED_UNTIL = 0.0


def _extract_bh_pos_pid(clean_u: str, sku: str = "") -> List[Tuple[int, str, str]]:
    """Extracts (site_pos, store_pid, url_slug) candidates for fast direct productData lookup."""
    u = (clean_u or "").strip()
    sk = (sku or "").strip()
    if sk.lower() in ("unknown", "unknown_sku", "none"):
        sk = ""
    if not u and not sk:
        return []
    low = u.lower()
    out: List[Tuple[int, str, str]] = []
    if "ajio.com" in low:
        m = re.search(r"/p/([A-Za-z0-9_-]+)", u)
        pid = m.group(1) if m else sk
        if pid:
            out.append((2191, pid, "ajio"))
            out.append((8975, pid, "ajio"))
    elif "amazon." in low or "amzn." in low:
        m = re.search(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})", u, re.I)
        pid = m.group(1).upper() if m else (sk.upper() if re.fullmatch(r"[A-Z0-9]{10}", sk, re.I) else "")
        if pid:
            out.append((63, pid, "amazon"))
    elif "flipkart.com" in low or "fkrt." in low:
        qs_low = {k.lower(): v.strip() for k, v in urllib.parse.parse_qsl(urllib.parse.urlsplit(u).query) if v.strip()}
        pid = qs_low.get("pid", "")
        if not pid and sk and not sk.lower().startswith("itm"):
            pid = sk
        if pid:
            out.append((2, pid, "flipkart"))
    elif "myntra.com" in low:
        m = re.search(r"/(\d{5,12})(?:/buy)?(?:[/?#]|$)", u)
        pid = m.group(1) if m else (sk if re.fullmatch(r"\d{5,12}", sk) else "")
        if pid:
            out.append((111, pid, "myntra"))
    return out


def _parse_bh_productdata_json(payload: dict, slug: str, fallback_pos: int) -> Tuple[str, Dict[str, object], Dict[int, int]]:
    """Parses productData JSON into (canon_url, stats_dict, quarterly_backup_pts)."""
    if not isinstance(payload, dict) or int(payload.get("status") or 0) != 1:
        return "", {}, {}
    d = payload.get("data")
    if not isinstance(d, dict) or not d:
        return "", {}, {}

    def _int_pos(v) -> int:
        try:
            iv = int(round(float(v)))
            return iv if 1 <= iv <= 5_000_000 else 0
        except Exception:
            return 0

    site_pos = _int_pos(d.get("site_pos")) or fallback_pos
    internal_pid = str(d.get("internalPid") or "").strip()
    canon_url = ""
    if internal_pid and internal_pid.isdigit() and site_pos:
        canon_url = f"https://buyhatke.com/{slug}-price-in-india-{site_pos}-{internal_pid}"

    atl = _int_pos(d.get("min")) or _int_pos(d.get("min6"))
    ath = _int_pos(d.get("maxall"))
    avg = _int_pos(d.get("avg")) or _int_pos(d.get("yearavg")) or _int_pos(d.get("avg1mon"))
    stats_out = {"atl": atl, "ath": ath, "avg": avg, "points": [], "compare": []}

    q_pts: Dict[int, int] = {}
    q_month_map = {1: 2, 2: 5, 3: 8, 4: 11}
    for k, v in d.items():
        m = re.fullmatch(r"(20\d{2})_([1-4])", str(k))
        if m:
            yr, qtr = int(m.group(1)), int(m.group(2))
            pv = _int_pos(v)
            if pv > 0:
                try:
                    ts_ms = int(datetime(yr, q_month_map[qtr], 15, tzinfo=timezone.utc).timestamp() * 1000)
                    q_pts[ts_ms] = pv
                except Exception:
                    pass
    cur_p = _int_pos(d.get("cur_price"))
    if cur_p > 0 and q_pts:
        q_pts[int(time.time() * 1000)] = cur_p

    return canon_url, stats_out, q_pts

_STRIP_QS_KEYS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "fbclid", "gclid", "srsltid", "ref", "ref_", "shared", "cmpid", "affid",
    "tag", "linkcode", "sp_csd",
}


def _clean_product_url_for_history(product_url: str) -> str:
    """Strips ad tracking params while preserving essential product IDs (e.g. Flipkart pid/lid, Amazon th/psc)."""
    raw = (product_url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return ""
    try:
        p = urllib.parse.urlsplit(raw)
        netloc = p.netloc
        nl_low = netloc.lower()
        if nl_low in ("m.ajio.com", "ajio.com"):
            netloc = "www.ajio.com"
        elif nl_low in ("m.flipkart.com", "flipkart.com"):
            netloc = "www.flipkart.com"
        if p.query:
            qs = urllib.parse.parse_qsl(p.query, keep_blank_values=False)
            if "flipkart.com" in netloc.lower():
                kept = [(k, v) for k, v in qs if k.lower() == "pid"]
            elif "ajio.com" in netloc.lower() or "myntra.com" in netloc.lower():
                kept = []
            else:
                kept = [(k, v) for k, v in qs if k.lower() not in _STRIP_QS_KEYS and not k.lower().startswith("utm_")]
            new_q = urllib.parse.urlencode(kept)
        else:
            new_q = ""
        return urllib.parse.urlunsplit((p.scheme, netloc, p.path, new_q, ""))
    except Exception:
        return raw


def _safe_bh_entry_url(product_url: str) -> str:
    """Builds https://buyhatke.com/<product_url> safely without breaking slashes/query params."""
    safe_tail = urllib.parse.quote(product_url.strip(), safe=":/?&=%-+_.~@#")
    return f"https://buyhatke.com/{safe_tail}"


def _short_err(exc: Exception) -> str:
    name = type(exc).__name__
    if "Timeout" in name or "timed out" in str(exc).lower():
        return "Timeout"
    if "Connect" in name:
        return "ConnErr"
    if "SSL" in name:
        return "SSL"
    return name[:10]


_HTTPX_POOL = None
_HTTPX_POOL_LOCK = threading.Lock()


def _get_httpx_pool():
    global _HTTPX_POOL
    if _httpx is None:
        return None
    if _HTTPX_POOL is None:
        with _HTTPX_POOL_LOCK:
            if _HTTPX_POOL is None:
                _HTTPX_POOL = _httpx.Client(
                    follow_redirects=True,
                    limits=_httpx.Limits(max_connections=16, max_keepalive_connections=8, keepalive_expiry=60.0),
                )
    return _HTTPX_POOL


def _db_hist_cache_key(clean_u: str) -> str:
    return "bh_hist:" + hashlib.sha1(clean_u.encode("utf-8", errors="ignore")).hexdigest()[:16]


def _db_get_hist_cache(db, clean_u: str) -> Optional[Dict[str, object]]:
    if db is None or not clean_u:
        return None
    try:
        from database import BotSetting
        row = db.query(BotSetting).filter(BotSetting.key == _db_hist_cache_key(clean_u)).first()
        if not row or not row.value:
            return None
        obj = json.loads(row.value)
        ts = float(obj.get("_ts") or 0)
        if (time.time() - ts) < _HIST_TTL_OK and (obj.get("points") or obj.get("atl")):
            obj.pop("_ts", None)
            return obj
    except Exception:
        pass
    return None


def _db_set_hist_cache(db, clean_u: str, res: Dict[str, object]) -> None:
    if db is None or not clean_u:
        return
    try:
        from database import BotSetting
        payload = {
            "_ts": int(time.time()),
            "points": list(res.get("points") or [])[-240:],
            "atl": int(res.get("atl") or 0),
            "ath": int(res.get("ath") or 0),
            "avg": int(res.get("avg") or 0),
            "compare": list(res.get("compare") or [])[:4],
            "diag": str(res.get("diag") or "db-cache"),
        }
        k = _db_hist_cache_key(clean_u)
        val = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        row = db.query(BotSetting).filter(BotSetting.key == k).first()
        if row:
            row.value = val
        else:
            db.add(BotSetting(key=k, value=val))
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def _httpx_get_text(
    url: str,
    params: Optional[Dict[str, str]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 12.0,
    max_bytes: int = 6_000_000,
) -> Tuple[int, str, str, Dict[str, str]]:
    """Ultra-fast HTTP GET via persistent keep-alive httpx pool + gzip + clean timeouts, with urllib fallback."""
    hdrs = dict(headers or _BH_DESKTOP_HEADERS)
    hdrs.setdefault("Accept-Encoding", "gzip, deflate")
    cli = _get_httpx_pool()
    if cli is not None:
        t_cfg = _httpx.Timeout(timeout, connect=min(3.5, timeout))
        r = cli.get(url, params=params, headers=hdrs, timeout=t_cfg)
        body = (r.text or "")[:max_bytes]
        r_hdrs = {k.lower(): v for k, v in r.headers.items()}
        return int(r.status_code or 0), str(r.url or url), body, r_hdrs

    # Stdlib urllib fallback
    full_url = url
    if params:
        sep = "&" if "?" in url else "?"
        full_url = f"{url}{sep}{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(full_url, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            final_url = resp.geturl() or full_url
            raw = resp.read(max_bytes)
            enc = (resp.headers.get("Content-Encoding") or "").lower()
            if "gzip" in enc or raw[:2] == b"\x1f\x8b":
                try:
                    raw = gzip.decompress(raw)
                except Exception:
                    pass
            r_hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return status, final_url, raw.decode("utf-8", errors="ignore"), r_hdrs
    except urllib.error.HTTPError as he:
        return int(getattr(he, "code", 0) or 0), full_url, "", {}


def _urllib_get_text(url: str, headers: Optional[Dict[str, str]] = None, timeout: float = 15.0, max_bytes: int = 6_000_000) -> Tuple[int, str, str]:
    st, fu, body, _ = _httpx_get_text(url, headers=headers, timeout=timeout, max_bytes=max_bytes)
    return st, fu, body


def _cffi_get_text(url: str, accept: str = "", timeout: float = 12.0, max_bytes: int = 6_000_000) -> Tuple[int, str, str]:
    """Optional curl_cffi Chrome TLS impersonation if installed."""
    if _cffi_requests is None:
        return 0, url, ""
    headers = dict(_BH_DESKTOP_HEADERS)
    if accept:
        headers["Accept"] = accept
    r = _cffi_requests.get(
        url,
        headers=headers,
        impersonate="chrome124",
        allow_redirects=True,
        timeout=timeout,
    )
    return int(r.status_code or 0), str(r.url or url), (r.text or "")[:max_bytes]


def _http_get_text(url: str, accept: str = "", timeout: float = 14.0, max_bytes: int = 6_000_000) -> Tuple[int, str, str]:
    hdrs = dict(_BH_DESKTOP_HEADERS)
    if accept:
        hdrs["Accept"] = accept
    try:
        st, fu, body, _ = _httpx_get_text(url, headers=hdrs, timeout=timeout, max_bytes=max_bytes)
        if st == 200 and body:
            return st, fu, body
    except Exception as exc:
        logger.debug("httpx GET failed (%s): %s", url[:60], exc)
    if _cffi_requests is not None:
        try:
            return _cffi_get_text(url, accept=accept, timeout=timeout, max_bytes=max_bytes)
        except Exception as exc:
            logger.debug("curl_cffi GET failed (%s): %s", url[:60], exc)
    return 0, url, ""


def _get_active_scraperapi_keys(db) -> List[str]:
    """Gets all ScraperAPI keys ordered by expiry-first priority (healthy keys before exhausted ones)."""
    import os
    keys: List[str] = []
    if db is not None:
        try:
            from database import BotSetting
            row = db.query(BotSetting).filter(BotSetting.key == "scraperapi_keys_json").first()
            if row and row.value:
                arr = json.loads(row.value)
                if isinstance(arr, list):
                    keys = [str(k).strip() for k in arr if str(k).strip()]
        except Exception:
            pass
    if not keys:
        env_raw = os.environ.get("SCRAPER_API_KEY") or os.environ.get("SCRAPERAPI_KEY") or ""
        keys = [k.strip() for k in env_raw.split(",") if k.strip()]
    if not keys:
        return []
    try:
        import scraper as _sc
        rotated = _sc._rotate_keys(keys)
        return rotated if rotated else keys
    except Exception:
        return keys


def _get_active_scraperapi_key(db) -> str:
    keys = _get_active_scraperapi_keys(db)
    return keys[0] if keys else ""


def _decode_sveltekit_devalue(payload: Any) -> List[Any]:
    """Decodes SvelteKit __data.json integer-indexed reference arrays into normal Python dicts/lists."""
    if not isinstance(payload, dict):
        return []
    nodes = payload.get("nodes")
    if not isinstance(nodes, list):
        return []

    decoded_nodes: List[Any] = []
    for node in nodes:
        if not isinstance(node, dict) or node.get("type") != "data":
            continue
        arr = node.get("data")
        if not isinstance(arr, list) or not arr:
            continue

        memo: Dict[int, Any] = {}
        visiting: set = set()
        budget = [14000]

        def resolve(idx: Any, depth: int = 0) -> Any:
            if budget[0] <= 0 or depth > 14:
                return None
            if not isinstance(idx, int) or idx < 0 or idx >= len(arr):
                return idx
            if idx in memo:
                return memo[idx]
            if idx in visiting:
                return None
            visiting.add(idx)
            budget[0] -= 1
            val = arr[idx]
            if isinstance(val, dict):
                out_d = {}
                for k, v in val.items():
                    out_d[k] = resolve(v, depth + 1) if isinstance(v, int) else v
                res = out_d
            elif isinstance(val, list):
                if len(val) == 2 and isinstance(val[0], str) and val[0] in ("Date", "BigInt", "URL"):
                    res = val[1]
                else:
                    res = [resolve(x, depth + 1) if isinstance(x, int) else x for x in val[:2500]]
            else:
                res = val
            visiting.discard(idx)
            memo[idx] = res
            return res

        try:
            decoded_nodes.append(resolve(0, 0))
        except Exception:
            continue
    return decoded_nodes


def _parse_ts_ms(raw_t: Any) -> int:
    """Converts epoch s/ms or ISO/human date strings into epoch milliseconds (2020..2032)."""
    if isinstance(raw_t, (int, float)):
        iv = int(raw_t)
        ts_ms = iv * 1000 if 1_577_836_800 <= iv <= 1_956_528_000 else iv
        if 1_577_836_800_000 <= ts_ms <= 1_956_528_000_000:
            return ts_ms
        return 0
    if isinstance(raw_t, str):
        s = raw_t.strip()
        if not s:
            return 0
        if s.isdigit():
            return _parse_ts_ms(int(s))
        m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
        if m:
            try:
                dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
                return int(dt.timestamp() * 1000)
            except Exception:
                return 0
        m2 = re.match(r"^(\d{2})[-/](\d{2})[-/](\d{4})", s)
        if m2:
            try:
                dt = datetime(int(m2.group(3)), int(m2.group(2)), int(m2.group(1)), tzinfo=timezone.utc)
                return int(dt.timestamp() * 1000)
            except Exception:
                return 0
    return 0


def _parse_price_int(raw_p: Any) -> int:
    if isinstance(raw_p, bool):
        return 0
    if isinstance(raw_p, (int, float)):
        iv = int(round(raw_p))
        return iv if 10 <= iv <= 5_000_000 else 0
    if isinstance(raw_p, str):
        s = raw_p.strip().upper().replace(",", "")
        mult = 1.0
        if s.endswith("K"):
            mult = 1000.0
            s = s[:-1]
        elif s.endswith("L"):
            mult = 100000.0
            s = s[:-1]
        cleaned = re.sub(r"[^\d.]", "", s)
        if cleaned:
            try:
                iv = int(round(float(cleaned) * mult))
                return iv if 10 <= iv <= 5_000_000 else 0
            except Exception:
                return 0
    return 0


def _parse_tilde_series(s: str, pts_map: Dict[int, int]) -> None:
    if not s or len(s) < 12 or "~" not in s:
        return
    parts = s.split("~")
    if len(parts) >= 4:
        for i in range(0, len(parts) - 1, 2):
            ts_ms = _parse_ts_ms(parts[i])
            pr = _parse_price_int(parts[i + 1])
            if ts_ms and pr:
                pts_map[ts_ms] = pr


def _parse_highcharts_svg(raw_html: str, pts_map: Dict[int, int]) -> None:
    """
    Reverse-maps Highcharts rendered SVG (<path class="highcharts-graph" d="M ...">)
    using its Y-axis price labels (e.g. ₹0, ₹2.5K, ₹5K) and X-axis date labels (e.g. 1 Jul, 1 Sep, 1 Nov).
    """
    if "highcharts-graph" not in raw_html:
        return
    m_path = re.search(r'<path[^>]+class="[^"]*highcharts-graph[^"]*"[^>]+d="([^"]+)"', raw_html)
    if not m_path:
        m_path = re.search(r'<path[^>]+d="([^"]+)"[^>]+class="[^"]*highcharts-graph[^"]*"', raw_html)
    if not m_path:
        return

    coords = [(float(x), float(y)) for x, y in re.findall(r"[ML]\s*(-?\d+(?:\.\d+)?)\s*[,\s]\s*(-?\d+(?:\.\d+)?)", m_path.group(1))]
    if len(coords) < 2:
        return

    # Extract Y-axis ticks (pixel y -> ₹ value)
    y_ticks: List[Tuple[float, float]] = []
    ym = re.search(r'highcharts-yaxis-labels[^>]*>(.*?)</g>', raw_html, re.S)
    if ym:
        for tm in re.finditer(r'<text[^>]+y="(-?\d+(?:\.\d+)?)"[^>]*>(.*?)</text>', ym.group(1), re.S):
            py = float(tm.group(1))
            lbl = re.sub(r"<[^>]+>", "", tm.group(2)).strip()
            lbl_u = lbl.upper().replace(",", "").replace("₹", "").replace("RS.", "").replace("RS", "").strip()
            if lbl_u == "0":
                y_ticks.append((py, 0.0))
            else:
                pv = _parse_price_int(lbl)
                if pv > 0:
                    y_ticks.append((py, float(pv)))

    if len(y_ticks) < 2:
        return
    # Sort by pixel y ascending (top of chart = smallest y = highest price)
    y_ticks.sort(key=lambda t: t[0])
    y_top_px, v_top = y_ticks[0]
    y_bot_px, v_bot = y_ticks[-1]
    if abs(y_bot_px - y_top_px) < 10 or v_top <= v_bot:
        return

    # Account for plot group translate(tx, ty) if present on highcharts-series-group
    plot_ty = 0.0
    gm = re.search(r'class="[^"]*highcharts-series\b[^"]*"[^>]*transform="translate\((-?\d+(?:\.\d+)?),\s*(-?\d+(?:\.\d+)?)\)"', raw_html)
    if gm:
        plot_ty = float(gm.group(2))

    # Extract X-axis date labels (e.g., "1 Jul", "1 Sep", "1 Nov", "15 Oct")
    months = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
              "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
    now_dt = datetime.now(timezone.utc)
    x_ticks: List[Tuple[float, int]] = []
    xm = re.search(r'highcharts-xaxis-labels[^>]*>(.*?)</g>', raw_html, re.S)
    if xm:
        for tm in re.finditer(r'<text[^>]+x="(-?\d+(?:\.\d+)?)"[^>]*>(.*?)</text>', xm.group(1), re.S):
            px = float(tm.group(1))
            lbl = re.sub(r"<[^>]+>", "", tm.group(2)).strip()
            dm = re.match(r"^(\d{1,2})\s+([A-Za-z]{3})(?:\s+(\d{2,4}))?$", lbl)
            if dm:
                day_i = int(dm.group(1))
                mon_i = months.get(dm.group(2).lower(), 0)
                if mon_i:
                    yr_i = int(dm.group(3)) if dm.group(3) else now_dt.year
                    if yr_i < 100:
                        yr_i += 2000
                    try:
                        cand = datetime(yr_i, mon_i, day_i, tzinfo=timezone.utc)
                        if not dm.group(3) and cand > now_dt + timedelta(days=15):
                            cand = datetime(yr_i - 1, mon_i, day_i, tzinfo=timezone.utc)
                        x_ticks.append((px, int(cand.timestamp() * 1000)))
                    except Exception:
                        pass

    xs = [c[0] for c in coords]
    min_x, max_x = min(xs), max(xs)
    span_x = max(1.0, max_x - min_x)

    if len(x_ticks) >= 2:
        x_ticks.sort(key=lambda t: t[0])
        tx0, ts0 = x_ticks[0]
        tx1, ts1 = x_ticks[-1]
        if abs(tx1 - tx0) > 10 and ts1 > ts0:
            ms_per_px = (ts1 - ts0) / (tx1 - tx0)
            plot_tx = float(gm.group(1)) if gm else 0.0
            def x_to_ms(cx: float) -> int:
                return int(ts0 + ((cx + plot_tx) - tx0) * ms_per_px)
        else:
            now_ms = int(now_dt.timestamp() * 1000)
            start_ms = now_ms - 90 * 86400 * 1000
            def x_to_ms(cx: float) -> int:
                return int(start_ms + ((cx - min_x) / span_x) * (now_ms - start_ms))
    else:
        now_ms = int(now_dt.timestamp() * 1000)
        start_ms = now_ms - 90 * 86400 * 1000
        def x_to_ms(cx: float) -> int:
            return int(start_ms + ((cx - min_x) / span_x) * (now_ms - start_ms))

    # Sample up to 90 points cleanly
    step = max(1, len(coords) // 90)
    for i in range(0, len(coords), step):
        cx, cy = coords[i]
        abs_y = cy + plot_ty
        # Linear interpolation from Y-axis ticks
        frac = (abs_y - y_top_px) / (y_bot_px - y_top_px)
        price_est = int(round(v_top - frac * (v_top - v_bot)))
        ts_ms = x_to_ms(cx)
        if 10 <= price_est <= 5_000_000 and 1_577_836_800_000 <= ts_ms <= 1_956_528_000_000:
            pts_map[ts_ms] = price_est


def _extract_from_decoded_tree(root: Any, pts_map: Dict[int, int], stats: Dict[str, int], compare: List[dict], seen_c: set) -> None:
    """Recursively walks decoded JSON to pull price history points, stats, and cross-store offers."""
    stack: List[Tuple[Any, int]] = [(root, 0)]
    visited_ids: set = set()
    steps = 0

    while stack and steps < 12000:
        obj, depth = stack.pop()
        steps += 1
        if depth > 14 or obj is None:
            continue
        oid = id(obj)
        if isinstance(obj, (dict, list)):
            if oid in visited_ids:
                continue
            visited_ids.add(oid)

        if isinstance(obj, str):
            if "~" in obj and len(obj) >= 16:
                _parse_tilde_series(obj, pts_map)
            continue

        if isinstance(obj, list):
            for item in obj:
                if isinstance(item, list) and len(item) >= 2:
                    ts_ms = _parse_ts_ms(item[0])
                    pr = _parse_price_int(item[1])
                    if ts_ms and pr:
                        pts_map[ts_ms] = pr
                        continue
                elif isinstance(item, dict):
                    t_raw = (
                        item.get("date") or item.get("time") or item.get("x")
                        or item.get("timestamp") or item.get("recordedAt") or item.get("created_at")
                    )
                    p_raw = (
                        item.get("price") if "price" in item else
                        item.get("y") if "y" in item else
                        item.get("sellingPrice") if "sellingPrice" in item else
                        item.get("cur_price") if "cur_price" in item else
                        item.get("value")
                    )
                    ts_ms = _parse_ts_ms(t_raw)
                    pr = _parse_price_int(p_raw)
                    if ts_ms and pr:
                        pts_map[ts_ms] = pr
                    st_raw = (
                        item.get("siteName") or item.get("storeName") or item.get("site_name")
                        or item.get("site") or item.get("store") or item.get("domain")
                    )
                    u_raw = (
                        item.get("link") or item.get("url") or item.get("productUrl")
                        or item.get("prod_url") or item.get("deeplink") or item.get("redirectUrl")
                    )
                    if isinstance(st_raw, str) and isinstance(u_raw, str) and u_raw.startswith("http") and pr:
                        st_clean = re.sub(r"\.com$|\.in$", "", st_raw.strip(), flags=re.I)[:20].strip()
                        if st_clean and "buyhatke" not in st_clean.lower() and "buyhatke.com" not in u_raw.lower():
                            ck = (st_clean.lower(), pr)
                            if ck not in seen_c and len(compare) < 4:
                                seen_c.add(ck)
                                compare.append({"store": st_clean, "price": pr, "url": u_raw.strip()})
                if isinstance(item, (dict, list, str)):
                    stack.append((item, depth + 1))
            continue

        if isinstance(obj, dict):
            x_arr = obj.get("dates") or obj.get("labels") or obj.get("timestamps") or obj.get("x")
            y_arr = obj.get("prices") or obj.get("values") or obj.get("y")
            if isinstance(x_arr, list) and isinstance(y_arr, list) and len(x_arr) == len(y_arr) and len(x_arr) >= 2:
                for xv, yv in zip(x_arr, y_arr):
                    ts_ms = _parse_ts_ms(xv)
                    pr = _parse_price_int(yv)
                    if ts_ms and pr:
                        pts_map[ts_ms] = pr

            for k, v in obj.items():
                kl = str(k).lower()
                if kl in ("lowprice", "lowestprice", "minprice", "min_price", "alltimelow", "lowest") and not stats["atl"]:
                    pv = _parse_price_int(v)
                    if pv:
                        stats["atl"] = pv
                elif kl in ("highprice", "highestprice", "maxprice", "max_price", "alltimehigh", "highest") and not stats["ath"]:
                    pv = _parse_price_int(v)
                    if pv:
                        stats["ath"] = pv
                elif kl in ("avgprice", "averageprice", "avg_price", "average") and not stats["avg"]:
                    pv = _parse_price_int(v)
                    if pv:
                        stats["avg"] = pv
                if isinstance(v, (dict, list, str)):
                    stack.append((v, depth + 1))


def _finalize_history_result(pts_map: Dict[int, int], stats: Dict[str, int], compare: List[dict]) -> Dict[str, object]:
    out: Dict[str, object] = {
        "points": [],
        "atl": stats.get("atl", 0),
        "ath": stats.get("ath", 0),
        "avg": stats.get("avg", 0),
        "compare": compare[:4],
    }
    if pts_map:
        sorted_pts = []
        for ts_ms in sorted(pts_map.keys()):
            dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
            pr_val = pts_map[ts_ms]
            sorted_pts.append({
                "t": ts_ms,
                "lbl": _fmt_ist(dt),
                "sp": pr_val,
                "fp": pr_val,
                "cc": "",
                "sz": 0,
            })
        out["points"] = sorted_pts
        vals = [p["sp"] for p in sorted_pts]
        if not out["atl"]:
            out["atl"] = min(vals)
        if not out["ath"]:
            out["ath"] = max(vals)
        if not out["avg"]:
            out["avg"] = int(round(sum(vals) / len(vals)))
    return out


def _parse_buyhatke_html(raw_html: str) -> Dict[str, object]:
    """
    Extracts historical price points, ATL/ATH/Avg stats, Highcharts SVG curves,
    and cross-store compare offers from SSR/rendered HTML or JSON payloads.
    """
    pts_map: Dict[int, int] = {}
    stats = {"atl": 0, "ath": 0, "avg": 0}
    comp: List[dict] = []
    seen_c: set = set()
    if not raw_html or len(raw_html) < 20:
        return _finalize_history_result(pts_map, stats, comp)

    stripped = raw_html.lstrip()
    if stripped.startswith("{"):
        try:
            j = json.loads(stripped)
            decoded = _decode_sveltekit_devalue(j)
            if decoded:
                for dn in decoded:
                    _extract_from_decoded_tree(dn, pts_map, stats, comp, seen_c)
            else:
                _extract_from_decoded_tree(j, pts_map, stats, comp, seen_c)
            if pts_map or comp or stats["atl"]:
                return _finalize_history_result(pts_map, stats, comp)
        except Exception:
            pass

    # 0b) Real BuyHatke SSR format: predictedData:{...history:[{from:"...",to:"...",price:N},...]}
    hist_m = re.search(r'predictedData"?\s*:\s*\{.{0,2200}?"?history"?\s*:\s*\[(.*?)\]', raw_html, re.DOTALL)
    if not hist_m:
        hist_m = re.search(r'"?history"?\s*:\s*\[(\s*\{\s*"?from"?\s*:.*?)\]', raw_html, re.DOTALL)
    if hist_m:
        hist_chunk = hist_m.group(1)
        def _parse_bh_dt_ms(d_str: str) -> int:
            s_clean = d_str.strip().split(".")[0].strip()
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(s_clean, fmt).replace(tzinfo=IST)
                    return int(dt.timestamp() * 1000)
                except ValueError:
                    continue
            return _parse_ts_ms(s_clean)

        matched_pd = 0
        for m in re.finditer(
            r'from"?\s*:\s*["\']([\d: .TZ-]+)["\']\s*,\s*"?to"?\s*:\s*["\']([\d: .TZ-]+)["\']\s*,\s*"?price"?\s*:\s*["\']?(\d+(?:\.\d+)?)["\']?',
            hist_chunk,
        ):
            pr_val = _parse_price_int(float(m.group(3)))
            if not pr_val:
                continue
            t_from = _parse_bh_dt_ms(m.group(1))
            t_to = _parse_bh_dt_ms(m.group(2))
            if t_from:
                pts_map[t_from] = pr_val
                matched_pd += 1
            if t_to:
                t_end = (t_to - 1000) if (t_from and t_to > t_from + 2000) else t_to
                pts_map[t_end] = pr_val
                matched_pd += 1

        # Fallback if keys inside history object are reordered or have extra fields
        if matched_pd == 0:
            for obj_m in re.finditer(r"\{[^{}]{10,240}\}", hist_chunk):
                blk = obj_m.group(0)
                pm = re.search(r'price"?\s*:\s*(\d+(?:\.\d+)?)', blk)
                if not pm:
                    continue
                pr_val = _parse_price_int(float(pm.group(1)))
                if not pr_val:
                    continue
                for k_dt in ("from", "to"):
                    dm = re.search(k_dt + r'"?\s*:\s*["\']([\d: .T-]+)["\']', blk)
                    if dm:
                        ts_ms = _parse_bh_dt_ms(dm.group(1))
                        if ts_ms:
                            pts_map[ts_ms] = pr_val

        head_blk = raw_html[max(0, hist_m.start() - 1500):hist_m.start()]
        for key_out, name in (("atl", "min"), ("ath", "maxall"), ("avg", "avg"), ("avg", "yearavg")):
            if key_out == "avg" and stats["avg"] > 0 and name == "yearavg":
                continue
            found = re.findall(r'[,{]"?' + name + r'"?\s*:\s*(\d+(?:\.\d+)?)', head_blk)
            if found:
                pv = _parse_price_int(float(found[-1]))
                if pv:
                    stats[key_out] = pv

    # 1) Compact tilde-delimited price history strings (ONLY if predictedData.history did not already extract clean points!)
    if len(pts_map) < 2:
        for tm in re.finditer(r'["\']((?:\d{4}-\d{2}-\d{2}~\d{2,7}~?){2,})["\']', raw_html):
            _parse_tilde_series(tm.group(1), pts_map)
        for tm2 in re.finditer(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})~(\d{2,7}(?:\.\d+)?)~", raw_html):
            try:
                dt_t = datetime.strptime(tm2.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)
                pr_t = _parse_price_int(float(tm2.group(2)))
                if pr_t:
                    pts_map[int(dt_t.timestamp() * 1000)] = pr_t
            except Exception:
                continue

    # 2) Extract [timestamp, price] pairs (ONLY if still no clean series — prevents mixing unrelated Similar/Compare widgets!)
    if len(pts_map) < 2:
        for m in re.finditer(r"\[\s*(\d{10,13})\s*,\s*(\d{2,7}(?:\.\d+)?)\s*\]", raw_html):
            ts_ms = _parse_ts_ms(int(m.group(1)))
            pr_val = _parse_price_int(float(m.group(2)))
            if ts_ms and pr_val:
                pts_map[ts_ms] = pr_val

    # 3) Extract ISO-date price objects e.g. {"date":"2026-10-12","price":2847}
    if len(pts_map) < 3:
        for m in re.finditer(
            r'["\']?(?:date|time|x|recordedAt)["\']?\s*:\s*["\'](\d{4}-\d{2}-\d{2}[^"\']{0,16})["\']\s*,\s*["\']?(?:price|y|value|sellingPrice)["\']?\s*:\s*(\d{2,7})',
            raw_html,
            re.IGNORECASE,
        ):
            ts_ms = _parse_ts_ms(m.group(1))
            pr_val = _parse_price_int(m.group(2))
            if ts_ms and pr_val:
                pts_map[ts_ms] = pr_val

    # 4) Highcharts SVG reverse-mapping (works on rendered DOM even when XHR API is private!)
    if len(pts_map) < 3:
        _parse_highcharts_svg(raw_html, pts_map)

    # 5) Explicit lowest/highest/average stats in JSON, unquoted JS literals, or rendered DOM text
    for key_out, pats in (
        ("atl", (
            r'["\']?(?:lowPrice|lowestPrice|minPrice|min_price|allTimeLow|lowest)["\']?\s*:\s*(\d{2,7}(?:\.\d+)?)',
            r"Lowest\s+Price[^₹0-9]{0,80}₹\s*([0-9,]+(?:\.\d+)?)",
            r"All\s*time\s*low\s*price\s*\(?₹\s*([0-9,]+)\)?",
        )),
        ("ath", (
            r'["\']?(?:highPrice|highestPrice|maxPrice|max_price|allTimeHigh|highest)["\']?\s*:\s*(\d{2,7}(?:\.\d+)?)',
            r"Highest\s+Price[^₹0-9]{0,80}₹\s*([0-9,]+(?:\.\d+)?)",
        )),
        ("avg", (
            r'["\']?(?:avgPrice|averagePrice|avg_price|average)["\']?\s*:\s*(\d{2,7}(?:\.\d+)?)',
            r"Average\s+Price[^₹0-9]{0,80}₹\s*([0-9,]+(?:\.\d+)?)",
        )),
    ):
        if not stats[key_out]:
            for pat in pats:
                mm = re.search(pat, raw_html, re.IGNORECASE | re.S)
                if mm:
                    val = _parse_price_int(mm.group(1))
                    if val:
                        stats[key_out] = val
                        break

    # 6) Cross-store comparison items in JSON/HTML
    if not comp:
        for m in re.finditer(
            r'["\']?(?:siteName|storeName|site_name|site|store)["\']?\s*:\s*["\']([A-Za-z][A-Za-z0-9 .]{1,20})["\'][^{}]{0,260}?["\']?(?:price|cur_price|sellingPrice)["\']?\s*:\s*(\d{2,7})[^{}]{0,260}?["\']?(?:link|url|productUrl|prod_url)["\']?\s*:\s*["\'](https?://[^"\']+)["\']',
            raw_html,
            re.IGNORECASE,
        ):
            st_n = re.sub(r"\.com$|\.in$", "", m.group(1).strip(), flags=re.I)[:20].strip()
            pr_v = _parse_price_int(m.group(2))
            u_v = m.group(3).strip()
            k = (st_n.lower(), pr_v)
            if st_n and "buyhatke" not in st_n.lower() and "buyhatke.com" not in u_v.lower() and k not in seen_c and pr_v:
                seen_c.add(k)
                comp.append({"store": st_n, "price": pr_v, "url": u_v})
                if len(comp) >= 4:
                    break

    return _finalize_history_result(pts_map, stats, comp)


_HIST_INFLIGHT: Dict[str, threading.Event] = {}
_HIST_INFLIGHT_LOCK = threading.Lock()
_HIST_BG_INFLIGHT: set = set()
_HIST_PREWARM_SEM = threading.Semaphore(2)
_HIST_KEY_COOLDOWN: Dict[str, float] = {}
_BH_DIRECT_BLOCKED_UNTIL: float = 0.0
_BH_BEST_TIER: Tuple[str, float] = ("", 0.0)


def _ajio_slug_fallback_url(prod) -> str:
    """Builds a slugged Ajio URL (ajio.com/<slug>/p/<sku>) when prod.url is a bare /p/<sku> ART redirect."""
    try:
        u = (getattr(prod, "url", "") or "").strip()
        if "ajio.com" not in u.lower():
            return ""
        m = re.search(r"https?://(?:www\.|m\.)?ajio\.com/p/([A-Za-z0-9_]+)", u, re.I)
        if not m:
            return ""
        sku_part = m.group(1)
        raw_name = f"{getattr(prod, 'brand', '') or ''} {getattr(prod, 'title', '') or ''}".strip().lower()
        slug = re.sub(r"[^a-z0-9]+", "-", raw_name).strip("-")[:80]
        if not slug:
            return ""
        return f"https://www.ajio.com/{slug}/p/{sku_part}"
    except Exception:
        return ""


def prewarm_history_async(product_url: str) -> None:
    """Starts a bounded daemon background thread (max 2 concurrent) so bulk scans never flood ScraperAPI."""
    clean_u = _clean_product_url_for_history(product_url)
    if not clean_u:
        return
    cached = _HIST_CACHE.get(clean_u)
    if cached and (time.time() - cached[0]) < cached[1] and (cached[2].get("points") or cached[2].get("atl")):
        return
    with _HIST_INFLIGHT_LOCK:
        if clean_u in _HIST_INFLIGHT:
            return
    if not _HIST_PREWARM_SEM.acquire(blocking=False):
        return
    def _runner():
        db_bg = None
        try:
            from database import SessionLocal
            db_bg = SessionLocal()
            _fetch_buyhatke_history(product_url, db=db_bg, allow_paid=True)
        except Exception:
            pass
        finally:
            if db_bg is not None:
                try:
                    db_bg.close()
                except Exception:
                    pass
            try:
                _HIST_PREWARM_SEM.release()
            except Exception:
                pass
    threading.Thread(target=_runner, daemon=True, name="hist-prewarm").start()


def _fetch_buyhatke_history(product_url: str, db=None, allow_paid: bool = True, force: bool = False, fallback_url: str = "", sku: str = "") -> Dict[str, object]:
    """
    Fast, adaptive Price History engine using httpx + ScraperAPI (Free+Paid compatible):
      - T1: Direct httpx GET (0 cr, 6s; auto-skipped for 30m once Render datacenter IP is blocked)
      - T2: ScraperAPI SSR (1 cr, 14s, follow_redirect=true, device_type=desktop, rotates keys)
      - T3: ScraperAPI Premium SSR (10 cr, 16s, premium=true, bypasses Cloudflare without JS render)
      - T4: ScraperAPI JS Render (5 cr, 22s, render=true, Highcharts SVG fallback)
      Adaptive fast-lane remembers the working tier for 30m so subsequent opens load in ~3-8s.
    """
    global _BH_DIRECT_BLOCKED_UNTIL, _BH_API_BLOCKED_UNTIL, _BH_BEST_TIER

    raw_u = (product_url or "").strip()
    clean_u = _clean_product_url_for_history(raw_u)
    if not clean_u:
        return {"points": [], "atl": 0, "ath": 0, "avg": 0, "compare": []}

    now_t = time.time()
    if force:
        with _HIST_CACHE_LOCK:
            _HIST_CACHE.pop(clean_u, None)
        _HIST_KEY_COOLDOWN.clear()
    else:
        cached = _HIST_CACHE.get(clean_u)
        if cached and (now_t - cached[0]) < cached[1]:
            if cached[2].get("points") or cached[2].get("atl"):
                return cached[2]

        # Check 24h persistent Postgres/SQLite cache (0.05s, 0 credits, survives Render restarts!)
        db_cached = _db_get_hist_cache(db, clean_u)
        if db_cached and (db_cached.get("points") or db_cached.get("atl")):
            _HIST_CACHE[clean_u] = (now_t, _HIST_TTL_OK, db_cached)
            return db_cached

    # Only paid/full requests participate in _HIST_INFLIGHT so 0-credit prewarm NEVER blocks the user!
    wait_ev = None
    own_ev = None
    if allow_paid and db is not None:
        with _HIST_INFLIGHT_LOCK:
            if clean_u in _HIST_INFLIGHT:
                wait_ev = _HIST_INFLIGHT[clean_u]
            else:
                own_ev = threading.Event()
                _HIST_INFLIGHT[clean_u] = own_ev

    if wait_ev is not None:
        wait_ev.wait(timeout=12.0)
        cached2 = _HIST_CACHE.get(clean_u)
        if cached2 and (time.time() - cached2[0]) < cached2[1] and (cached2[2].get("points") or cached2[2].get("atl")):
            return cached2[2]
        with _HIST_INFLIGHT_LOCK:
            own_ev = threading.Event()
            _HIST_INFLIGHT[clean_u] = own_ev

    try:
        _global_deadline = time.monotonic() + 18.0
        pts_map: Dict[int, int] = {}
        stats = {"atl": 0, "ath": 0, "avg": 0}
        comp: List[dict] = []
        seen_c: set = set()

        entry_url = _safe_bh_entry_url(clean_u)
        t0_tag = "skip"
        t1_tag = "skip"
        t2_tag = "-"
        t3_tag = "-"
        t4_tag = "-"
        last_len = 0
        has_pd = False
        canon_url = ""
        q_backup_pts: Dict[int, int] = {}

        def _merge(parsed: Dict[str, object]) -> None:
            for p in (parsed.get("points") or []):
                if p["t"] not in pts_map:
                    pts_map[p["t"]] = p["sp"]
            for sk in ("atl", "ath", "avg"):
                if not stats[sk] and int(parsed.get(sk) or 0) > 0:
                    stats[sk] = int(parsed[sk])
            for c_it in (parsed.get("compare") or []):
                ck = (str(c_it.get("store", "")).lower(), int(c_it.get("price", 0)))
                if ck not in seen_c and len(comp) < 4:
                    seen_c.add(ck)
                    comp.append(c_it)

        def _extract_canon(body: str, final_u: str = "") -> None:
            nonlocal canon_url
            if final_u and "price-in-india-" in final_u:
                canon_url = final_u
                return
            if not body or "price-in-india-" in canon_url:
                return
            cm = re.search(r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\'](https://(?:www\.)?buyhatke\.com/[^"\']+)["\']', body, re.I)
            if cm and "price-in-india-" in cm.group(1):
                canon_url = cm.group(1).strip()
                return
            sm = re.search(r'https://(?:www\.)?buyhatke\.com/[a-z0-9-]+-price-in-india-\d+-\d+', body, re.I)
            if sm:
                canon_url = sm.group(0)

        def _ingest_html(body: str, final_u: str = "") -> None:
            nonlocal last_len, has_pd
            if not body:
                return
            last_len = len(body)
            if "predictedData" in body:
                has_pd = True
            _extract_canon(body, final_u)
            _merge(_parse_buyhatke_html(body))

        # --- SMART HYBRID Routing (proven on live Render Deploy #39):
        #   1) T0a productData JSON: Render IP is NOT blocked (200 OK in ~0.3s, 0 cr) -> keep BOTH (Direct first, ScraperAPI fallback!)
        #   2) HTML page (price-in-india): Render IP IS blocked (403) -> skip direct HTML when ScraperAPI keys exist, go straight to T2 ScraperAPI! ---
        _t_bh0 = time.monotonic()
        bh_credits = 0
        api_keys = _get_active_scraperapi_keys(db) if (allow_paid and db is not None) else []
        _t0_cands = _extract_bh_pos_pid(clean_u, sku=sku)

        if _t0_cands:
            _t0_got_resp = False
            # Step 1: Direct Render IP first (0 credits, ~0.3s)
            if time.time() >= _BH_API_BLOCKED_UNTIL:
                _api_hdrs = {**_BH_MOBILE_HEADERS, "Accept": "application/json,text/plain,*/*;q=0.8"}
                for _pos_id, _spid, _slug in _t0_cands:
                    if time.monotonic() >= _global_deadline - 3.0:
                        break
                    try:
                        _api_u = f"https://buyhatke.com/api/productData?pos={_pos_id}&pid={urllib.parse.quote(_spid, safe='')}"
                        _st0, _, _b0, _ = _httpx_get_text(_api_u, headers=_api_hdrs, timeout=3.0, max_bytes=1_500_000)
                        t0_tag = str(_st0)
                        if _st0 == 200 and _b0 and _b0.lstrip().startswith("{"):
                            _t0_got_resp = True
                            _j0 = json.loads(_b0)
                            _c0, _st_d0, _qp0 = _parse_bh_productdata_json(_j0, _slug, _pos_id)
                            if _st_d0:
                                _merge(_st_d0)
                            if _qp0 and not q_backup_pts:
                                q_backup_pts = _qp0
                            if _c0:
                                canon_url = _c0
                                break
                        elif _st0 in (403, 429, 503):
                            _BH_API_BLOCKED_UNTIL = time.time() + 600.0
                            break
                    except Exception as _e0:
                        t0_tag = _short_err(_e0)
                        break

            # Step 2: ScraperAPI fallback for T0a ONLY if Direct failed/blocked (never wastes credits when Direct succeeds!)
            if not canon_url and not _t0_got_resp and api_keys:
                _t0_key = api_keys[int(globals().get("_HIST_KEY_RR", 0)) % len(api_keys)]
                for _pos_id, _spid, _slug in _t0_cands:
                    if time.monotonic() >= _global_deadline - 3.0:
                        break
                    try:
                        _api_u = f"https://buyhatke.com/api/productData?pos={_pos_id}&pid={urllib.parse.quote(_spid, safe='')}"
                        _st0, _, _b0, _ = _httpx_get_text(
                            "https://api.scraperapi.com",
                            params={"api_key": _t0_key, "url": _api_u, "device_type": "mobile"},
                            headers={"Accept": "application/json,text/plain,*/*;q=0.8"},
                            timeout=min(4.5, max(2.0, _global_deadline - time.monotonic())),
                            max_bytes=1_500_000,
                        )
                        t0_tag = f"{t0_tag}/sapi:{_st0}" if t0_tag != "skip" else f"sapi:{_st0}"
                        if _st0 == 200:
                            bh_credits += 1
                            try:
                                import scraper as _sc_d0
                                if _t0_key in _sc_d0._KEY_LAST_REMAINING and isinstance(_sc_d0._KEY_LAST_REMAINING[_t0_key], int):
                                    _sc_d0._KEY_LAST_REMAINING[_t0_key] = max(0, _sc_d0._KEY_LAST_REMAINING[_t0_key] - 1)
                            except Exception:
                                pass
                        if _st0 == 200 and _b0 and _b0.lstrip().startswith("{"):
                            _j0 = json.loads(_b0)
                            _c0, _st_d0, _qp0 = _parse_bh_productdata_json(_j0, _slug, _pos_id)
                            if _st_d0:
                                _merge(_st_d0)
                            if _qp0 and not q_backup_pts:
                                q_backup_pts = _qp0
                            if _c0:
                                canon_url = _c0
                                break
                        elif _st0 in (401, 403):
                            break
                    except Exception as _e0:
                        t0_tag = f"sapi:{_short_err(_e0)}"
                        break

        # Direct HTML (T1) ONLY when NO ScraperAPI keys exist (Render IP gets 403 on BuyHatke HTML)
        if not api_keys and len(pts_map) < 2 and time.time() >= _BH_DIRECT_BLOCKED_UNTIL:
            try:
                _t1_target = canon_url if "price-in-india-" in canon_url else entry_url
                st, fu, body, _ = _httpx_get_text(_t1_target, headers=_BH_MOBILE_HEADERS, timeout=min(4.0, max(1.5, _global_deadline - time.monotonic())), max_bytes=6_000_000)
                t1_tag = str(st)
                if st == 200 and body:
                    _ingest_html(body, fu)
                elif st in (403, 429, 503, 520, 521, 522, 525):
                    if fu:
                        _extract_canon(body or "", fu)
                    _BH_DIRECT_BLOCKED_UNTIL = time.time() + 900.0
            except Exception as exc:
                t1_tag = _short_err(exc)
                _BH_DIRECT_BLOCKED_UNTIL = time.time() + 900.0

        # --- Paid ScraperAPI Cascade (T2: SSR 1cr, T3: Premium SSR 10cr, T4: Render 5cr) ---
        if len(pts_map) < 2 and api_keys:
            if "price-in-india-" in canon_url:
                # T0a resolved canonical price-in-india URL -> 1-credit Mobile SSR returns full ~187KB HTML in ~2-4s!
                tiers: List[Tuple[str, Dict[str, str], float]] = [
                    ("sapi_ssr", {"follow_redirect": "true", "device_type": "mobile"}, 6.0),
                    ("sapi_prem", {"premium": "true", "follow_redirect": "true", "device_type": "mobile"}, 7.0),
                ]
                if len(q_backup_pts) < 2:
                    tiers.append(("sapi_render", {"render": "true", "follow_redirect": "true", "device_type": "desktop"}, 10.0))
            elif t1_tag == "200" and 15_000 <= last_len <= 120_000 and len(pts_map) < 2:
                tiers = [
                    ("sapi_render", {"render": "true", "follow_redirect": "true", "device_type": "desktop"}, 10.0),
                    ("sapi_prem", {"premium": "true", "follow_redirect": "true", "device_type": "mobile"}, 7.0),
                    ("sapi_ssr", {"follow_redirect": "true", "device_type": "mobile"}, 6.0),
                ]
            else:
                tiers = [
                    ("sapi_ssr", {"follow_redirect": "true", "device_type": "mobile"}, 6.0),
                    ("sapi_prem", {"premium": "true", "follow_redirect": "true", "device_type": "mobile"}, 7.0),
                    ("sapi_render", {"render": "true", "follow_redirect": "true", "device_type": "desktop"}, 10.0),
                ]
                # Adaptive fast-lane: try the last working tier first (30m TTL)
                if _BH_BEST_TIER[0] and time.time() < _BH_BEST_TIER[1]:
                    b_idx = next((i for i, t in enumerate(tiers) if t[0] == _BH_BEST_TIER[0]), 0)
                    if b_idx > 0:
                        tiers = tiers[b_idx:] + tiers[:b_idx]

            # Filter out known dead/0-credit keys immediately across both scraper & multi_scraper caches
            dead_keys_local: set = set()
            def _is_key_dead(k: str) -> bool:
                if k in dead_keys_local:
                    return True
                if _HIST_KEY_COOLDOWN.get(k, 0.0) > time.time():
                    return True
                try:
                    import scraper as _sc
                    if _sc._KEY_LAST_REMAINING.get(k, 1) <= 0:
                        return True
                    if getattr(_sc, "_KEY_COOLDOWN", {}).get(k, 0.0) > time.time():
                        return True
                except Exception:
                    pass
                try:
                    import multi_scraper as _ms
                    if _ms._KEY_LAST_REMAINING.get(k, 1) <= 0:
                        return True
                except Exception:
                    pass
                return False

            def _mark_key_dead(k: str) -> None:
                dead_keys_local.add(k)
                try:
                    import scraper as _sc
                    _sc._KEY_LAST_REMAINING[k] = 0
                except Exception:
                    pass
                try:
                    import multi_scraper as _ms
                    _ms._KEY_LAST_REMAINING[k] = 0
                except Exception:
                    pass

            healthy_keys = [k for k in api_keys if not _is_key_dead(k)] or api_keys

            def _set_tier_tag(tname: str, val: str) -> None:
                nonlocal t2_tag, t3_tag, t4_tag
                if tname == "sapi_ssr":
                    t2_tag = val
                elif tname == "sapi_prem":
                    t3_tag = val
                else:
                    t4_tag = val

            # Round-robin rotate healthy keys so concurrent users never collide on keys[0]
            if len(healthy_keys) > 1:
                _hrr = int(globals().get("_HIST_KEY_RR", 0))
                globals()["_HIST_KEY_RR"] = (_hrr + 1) % len(healthy_keys)
                _hoff = _hrr % len(healthy_keys)
                healthy_keys = healthy_keys[_hoff:] + healthy_keys[:_hoff]

            _bh_deadline = _global_deadline
            for tname, tparams, t_out in tiers:
                if len(pts_map) >= 2 or time.monotonic() >= _bh_deadline - 1.5:
                    break
                target_u = canon_url if "price-in-india-" in canon_url else entry_url

                max_real_tries = 1
                real_tries = 0
                for ak in healthy_keys:
                    if len(pts_map) >= 2 or real_tries >= max_real_tries:
                        break
                    _rem_s = _bh_deadline - time.monotonic()
                    if _rem_s < 2.5:
                        break
                    _eff_out = min(t_out, _rem_s)
                    if ak in dead_keys_local:
                        continue
                    _t_ht = time.monotonic()
                    try:
                        q_params = {"api_key": ak, "url": target_u, **tparams}
                        st_s, _, html_s, hdrs_s = _httpx_get_text(
                            "https://api.scraperapi.com",
                            params=q_params,
                            headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8", "Accept-Encoding": "gzip, deflate"},
                            timeout=_eff_out,
                            max_bytes=6_000_000,
                        )
                        _set_tier_tag(tname, str(st_s))
                        logger.info("[PERF] HIST_TIER tier=%s status=%d len=%dk ms=%d", tname, st_s, len(html_s or "") // 1024, int((time.monotonic() - _t_ht) * 1000))
                        sa_fin = hdrs_s.get("sa-final-url") or hdrs_s.get("x-final-url") or ""
                        if st_s == 200 and html_s:
                            _t_cost = 10 if tname == "sapi_prem" else (5 if tname == "sapi_render" else 1)
                            bh_credits += _t_cost
                            try:
                                import scraper as _sc_dt
                                if ak in _sc_dt._KEY_LAST_REMAINING and isinstance(_sc_dt._KEY_LAST_REMAINING[ak], int):
                                    _sc_dt._KEY_LAST_REMAINING[ak] = max(0, _sc_dt._KEY_LAST_REMAINING[ak] - _t_cost)
                            except Exception:
                                pass
                            real_tries += 1
                            _ingest_html(html_s, sa_fin)

                            if len(pts_map) >= 2 or stats["atl"] > 0:
                                _BH_BEST_TIER = (tname, time.time() + 1800.0)
                                break
                            # 200 OK received with HTML but no chart data -> move to next tier (e.g. render)
                            break
                        elif st_s in (401, 403):
                            # Only mark key dead on 401 or explicit ScraperAPI account/credit exhaustion (NEVER on BuyHatke 403!)
                            _hs_low = (html_s or "")[:1200].lower()
                            _sapi_dead_words = ("request limit", "credits exhausted", "out of credits", "plan limit", "account suspended", "invalid api key", "api key is invalid")
                            if st_s == 401 or any(w in _hs_low for w in _sapi_dead_words):
                                _mark_key_dead(ak)
                            continue
                        elif st_s == 500:
                            real_tries += 1
                            continue
                        else:
                            real_tries += 1
                    except Exception as exc:
                        real_tries += 1
                        _HIST_KEY_COOLDOWN[ak] = time.time() + 60.0
                        _set_tier_tag(tname, _short_err(exc))
                        logger.info("[HIST] %s failed: %s", tname, exc)
                        continue

        if len(pts_map) < 2 and q_backup_pts:
            for _qt, _qp in q_backup_pts.items():
                if _qt not in pts_map:
                    pts_map[_qt] = _qp
        res = _finalize_history_result(pts_map, stats, comp)
        res["credits_used"] = int(bh_credits)
        res["elapsed_s"] = round(time.monotonic() - _t_bh0, 1)
        res["fetched_at"] = int(time.time())
        diag_str = f"T0:{t0_tag} T1:{t1_tag} T2:{t2_tag} T3:{t3_tag} T4:{t4_tag} len:{last_len//1024}k pd:{int(has_pd)} k:{len(api_keys)} cr:{bh_credits}"
        res["diag"] = diag_str
        logger.info(
            "[HIST] %s pts=%d atl=%d ath=%d avg=%d cmp=%d url=%s",
            diag_str, len(res["points"]), res["atl"], res["ath"], res["avg"], len(res["compare"]), clean_u[:90],
        )

        has_useful = bool(res.get("points") or res.get("compare") or res.get("atl"))
        with _HIST_CACHE_LOCK:
            if len(_HIST_CACHE) >= _HIST_CACHE_MAX:
                _now_hc = time.time()
                for _hk in [k for k, (ts_h, ttl_h, _) in _HIST_CACHE.items() if (_now_hc - ts_h) >= ttl_h]:
                    _HIST_CACHE.pop(_hk, None)
                while len(_HIST_CACHE) >= _HIST_CACHE_MAX:
                    _HIST_CACHE.pop(next(iter(_HIST_CACHE)), None)
            if has_useful:
                _HIST_CACHE[clean_u] = (time.time(), _HIST_TTL_OK, res)
        if has_useful:
            _db_set_hist_cache(db, clean_u, res)
            return res
        # If bare Ajio /p/<sku> URL returned empty, retry once with slugged Ajio URL (ajio.com/<slug>/p/<sku>)
        _fb_clean = _clean_product_url_for_history(fallback_url) if fallback_url else ""
        if _fb_clean and _fb_clean != clean_u and allow_paid and db is not None:
            fb_res = _fetch_buyhatke_history(_fb_clean, db=db, allow_paid=True, force=force, fallback_url="")
            if fb_res and (fb_res.get("points") or fb_res.get("atl")):
                fb_res["credits_used"] = int(bh_credits) + int(fb_res.get("credits_used") or 0)
                fb_res["elapsed_s"] = round(time.monotonic() - _t_bh0, 1)
                fb_res["fetched_at"] = int(time.time())
                with _HIST_CACHE_LOCK:
                    _HIST_CACHE[clean_u] = (time.time(), _HIST_TTL_OK, fb_res)
                _db_set_hist_cache(db, clean_u, fb_res)
                return fb_res
        return res
    finally:
        if own_ev is not None:
            own_ev.set()
            with _HIST_INFLIGHT_LOCK:
                if _HIST_INFLIGHT.get(clean_u) is own_ev:
                    del _HIST_INFLIGHT[clean_u]


_STORE_META: Dict[str, Dict[str, str]] = {
    "ajio": {"name": "Ajio", "badge": "#0ea5e9", "bg": "rgba(14,165,233,0.16)"},
    "myntra": {"name": "Myntra", "badge": "#f43f5e", "bg": "rgba(244,63,94,0.16)"},
    "flipkart": {"name": "Flipkart", "badge": "#eab308", "bg": "rgba(234,179,8,0.16)"},
    "amazon": {"name": "Amazon", "badge": "#f97316", "bg": "rgba(249,115,22,0.16)"},
}


def _safe_json_for_script(obj) -> str:
    """Safely serialize Python object into an inline <script> tag without XSS breakout."""
    return (
        json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _fmt_ist(dt: Optional[datetime]) -> str:
    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST).strftime("%d %b, %I:%M %p")


def _to_epoch_ms(dt: Optional[datetime]) -> int:
    if not dt:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _downsample_snapshots(points: List[dict], max_points: int = 120) -> List[dict]:
    """Preserves first, last, ATL, ATH, and evenly strided intermediate points."""
    n = len(points)
    if n <= max_points:
        return points
    keep = {0, n - 1}
    min_i = min(range(n), key=lambda i: points[i]["sp"] if points[i]["sp"] > 0 else 10**9)
    max_i = max(range(n), key=lambda i: points[i]["sp"])
    keep.add(min_i)
    keep.add(max_i)
    step = (n - 1) / float(max_points - 1)
    for k in range(max_points):
        keep.add(min(n - 1, int(round(k * step))))
    return [points[i] for i in sorted(keep)][:max_points]


_BASE_CSS = """
:root, body[data-theme="paper"], body[data-theme="paper"][data-mode="light"] {
  --bg: #f7f5f0;
  --header: #fdfcf9;
  --card: #ffffff;
  --card2: #f5f3ee;
  --border: #dfd9ce;
  --text: #1c1917;
  --muted: #57534e;
  --accent: #ea580c;
  --accent-fg: #ffffff;
  --green: #15803d;
  --cyan: #ea580c;
  --amber: #c2410c;
  --red: #b91c1c;
  --purple: #7c3aed;
  --pill-bg: rgba(234,88,12,0.13);
  --shadow: 0 2px 10px rgba(28,25,23,0.06);
}
body[data-theme="paper"][data-mode="dark"] {
  --bg: #12100e;
  --header: #191613;
  --card: #1e1a16;
  --card2: #29231d;
  --border: #3b3128;
  --text: #faf6f0;
  --muted: #b5a898;
  --accent: #f97316;
  --accent-fg: #1a0c02;
  --green: #22c55e;
  --cyan: #f97316;
  --amber: #fb923c;
  --red: #f87171;
  --purple: #c084fc;
  --pill-bg: rgba(249,115,22,0.18);
  --shadow: 0 6px 20px rgba(0,0,0,0.42);
}
body[data-theme="quant"], body[data-theme="quant"][data-mode="dark"] {
  --bg: #0b0e11;
  --header: #0f1318;
  --card: #131722;
  --card2: #1a1f2e;
  --border: #262d3d;
  --text: #f1f5f9;
  --muted: #94a3b8;
  --accent: #00c853;
  --accent-fg: #031f0d;
  --green: #00e676;
  --cyan: #00c853;
  --amber: #f59e0b;
  --red: #ff5252;
  --purple: #a855f7;
  --pill-bg: rgba(0,200,83,0.15);
  --shadow: 0 10px 24px rgba(0,0,0,0.45);
}
body[data-theme="quant"][data-mode="light"] {
  --bg: #f2f7f4;
  --header: #ffffff;
  --card: #ffffff;
  --card2: #eef5f0;
  --border: #cfe2d6;
  --text: #0b1f14;
  --muted: #4b6356;
  --accent: #00a846;
  --accent-fg: #ffffff;
  --green: #15803d;
  --cyan: #00a846;
  --amber: #d97706;
  --red: #dc2626;
  --purple: #7c3aed;
  --pill-bg: rgba(0,168,70,0.14);
  --shadow: 0 2px 10px rgba(11,31,20,0.06);
}
body[data-theme="swiss"], body[data-theme="swiss"][data-mode="light"] {
  --bg: #f4f4f5;
  --header: #ffffff;
  --card: #ffffff;
  --card2: #f8fafc;
  --border: #d4d4d8;
  --text: #09090b;
  --muted: #52525b;
  --accent: #09090b;
  --accent-fg: #ffffff;
  --green: #15803d;
  --cyan: #09090b;
  --amber: #b45309;
  --red: #dc2626;
  --purple: #6d28d9;
  --pill-bg: #e4e4e7;
  --shadow: 0 2px 10px rgba(9,9,11,0.06);
}
body[data-theme="swiss"][data-mode="dark"] {
  --bg: #09090b;
  --header: #111114;
  --card: #16161a;
  --card2: #202026;
  --border: #2e2e36;
  --text: #fafafa;
  --muted: #a1a1aa;
  --accent: #f4f4f5;
  --accent-fg: #09090b;
  --green: #22c55e;
  --cyan: #f4f4f5;
  --amber: #f59e0b;
  --red: #f87171;
  --purple: #c084fc;
  --pill-bg: rgba(244,244,245,0.14);
  --shadow: 0 10px 24px rgba(0,0,0,0.45);
}
* { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
html, body {
  margin: 0; padding: 0;
  background: var(--bg); color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
  font-size: 14px; font-weight: 500; line-height: 1.45;
  overflow-x: hidden;
  -webkit-font-smoothing: antialiased;
}
.num { font-variant-numeric: tabular-nums; }
.wrap { max-width: 640px; margin: 0 auto; padding: 12px 12px 92px; }

.ht-toast { position: fixed; left: 50%; bottom: 76px; transform: translateX(-50%) translateY(12px); background: var(--text); color: var(--bg); font-size: 12px; font-weight: 700; padding: 7px 14px; border-radius: 999px; box-shadow: 0 8px 24px rgba(0,0,0,0.28); opacity: 0; pointer-events: none; transition: opacity .18s ease, transform .18s ease; z-index: 999; white-space: nowrap; }
.ht-toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }
.card {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 14px;
  margin-bottom: 12px;
}
.badge {
  display: inline-flex; align-items: center; gap: 4px;
  font-size: 11px; font-weight: 700; letter-spacing: 0.02em;
  padding: 3px 9px; border-radius: 999px;
  text-transform: uppercase;
}
.pill-green { background: rgba(34,197,94,0.14); color: var(--green); border: 1px solid rgba(34,197,94,0.35); }
.pill-amber { background: rgba(245,158,11,0.14); color: var(--amber); border: 1px solid rgba(245,158,11,0.35); }
.pill-cyan  { background: var(--pill-bg); color: var(--accent); border: 1px solid var(--border); }
.pill-red   { background: rgba(239,68,68,0.14); color: var(--red); border: 1px solid rgba(239,68,68,0.35); }
.btn {
  display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  min-height: 46px; padding: 0 16px; border-radius: 12px;
  font-weight: 700; font-size: 15px; border: none; cursor: pointer;
  text-decoration: none; color: #fff;
  transition: transform 0.1s ease, opacity 0.1s ease;
}
.btn:active { transform: scale(0.985); opacity: 0.92; }
.btn-buy { background: linear-gradient(180deg, #22c55e 0%, #16a34a 100%); color: #052e16; font-weight: 800; box-shadow: 0 4px 16px rgba(34,197,94,0.22); }
.btn-hist { background: var(--card2); color: var(--text); border: 1px solid var(--border); }
.toast {
  position: fixed; left: 50%; bottom: 86px; transform: translateX(-50%) translateY(16px);
  background: var(--text); color: var(--bg); border: 1px solid var(--border);
  padding: 9px 16px; border-radius: 10px; font-size: 13px; font-weight: 700;
  opacity: 0; pointer-events: none; transition: all 0.2s ease; z-index: 99;
}
.toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }
"""


def _get_cached_buyhatke_history(product_url: str) -> Optional[Dict[str, object]]:
    """Returns cached external history immediately (0ms) or None if not yet cached."""
    clean_u = _clean_product_url_for_history(product_url)
    if not clean_u:
        return None
    cached = _HIST_CACHE.get(clean_u)
    if cached and (time.time() - cached[0]) < cached[1] and (cached[2].get("points") or cached[2].get("atl")):
        return cached[2]
    return None


def _build_local_points(db, prod: Product) -> List[dict]:
    rows = (
        db.query(
            PriceSnapshot.selling_price,
            PriceSnapshot.final_payable,
            PriceSnapshot.mrp,
            PriceSnapshot.best_coupon_code,
            PriceSnapshot.in_stock_sizes,
            PriceSnapshot.recorded_at,
        )
        .filter(PriceSnapshot.product_id == prod.id)
        .order_by(PriceSnapshot.recorded_at.desc())
        .limit(400)
        .all()
    )
    rows.reverse()
    points: List[dict] = []
    for sp, fp, mrp_v, ccode, sz_json, rec_at in rows:
        try:
            sz_list = json.loads(sz_json or "[]")
            sz_cnt = len(sz_list) if isinstance(sz_list, list) else 0
        except Exception:
            sz_cnt = 0
        sp_i = int(sp or 0)
        if sp_i <= 0:
            continue
        raw_fp = int(fp or 0)
        fp_i = raw_fp if (raw_fp >= int(sp_i * 0.25)) else sp_i
        points.append({
            "t": _to_epoch_ms(rec_at),
            "lbl": _fmt_ist(rec_at),
            "sp": sp_i,
            "fp": fp_i,
            "cc": str(ccode or "")[:32],
            "sz": sz_cnt,
        })
    # Filter out Out-of-Stock (sz == 0) MRP spikes whenever in-stock snapshots exist
    in_stock_pts = [pt for pt in points if int(pt.get("sz") or 0) > 0]
    if in_stock_pts:
        points = in_stock_pts
    if not points and int(prod.current_price or 0) > 0:
        cur_p = int(prod.current_price or 0)
        raw_fp0 = int(prod.final_payable or 0)
        points.append({
            "t": _to_epoch_ms(prod.last_checked_at or datetime.now(timezone.utc)),
            "lbl": _fmt_ist(prod.last_checked_at or datetime.now(timezone.utc)),
            "sp": cur_p,
            "fp": raw_fp0 if raw_fp0 >= int(cur_p * 0.25) else cur_p,
            "cc": str(prod.best_coupon_code or "")[:32],
            "sz": 0,
        })
    return points


def get_history_data_json(db, product_id: int, force: bool = False, chat_id: int = 0) -> Optional[Dict[str, object]]:
    """Async JSON endpoint payload for /history_data so /history renders in <50ms with a live % loader."""
    t0 = time.monotonic()
    _h_src = "local"
    prod = db.query(Product).filter(Product.id == product_id).first()
    if not prod:
        return None
    points = _build_local_points(db, prod)
    # 0-SECOND FAST PATH: Check RAM + 24h DB cache immediately (<5ms) — ONLY accept non-empty hits!
    _clean_u = _clean_product_url_for_history((prod.url or "").strip())
    _fb_slug_u = _ajio_slug_fallback_url(prod)
    _now_t = time.time()
    bh_data = None
    _hist_warming = False
    if _clean_u:
        if not force:
            _c_entry = _HIST_CACHE.get(_clean_u)
            if _c_entry and (_now_t - _c_entry[0]) < _c_entry[1] and (_c_entry[2].get("points") or _c_entry[2].get("atl")):
                bh_data = _c_entry[2]
                _h_src = "ram_cache"
            if bh_data is None:
                _dbc = _db_get_hist_cache(db, _clean_u)
                if _dbc and (_dbc.get("points") or _dbc.get("atl")):
                    _HIST_CACHE[_clean_u] = (_now_t, _HIST_TTL_OK, _dbc)
                    bh_data = _dbc
                    _h_src = "db_cache"
        if bh_data is None:
            try:
                bh_data = _fetch_buyhatke_history(
                    prod.url, db=db, allow_paid=True, force=force, fallback_url=_fb_slug_u, sku=(prod.sku or "")
                ) or {}
                _h_src = "live_force" if force else "live"
            except Exception:
                bh_data = {"points": [], "atl": 0, "ath": 0, "avg": 0, "compare": []}
    else:
        bh_data = {"points": [], "atl": 0, "ath": 0, "avg": 0, "compare": []}
    bh_pts = list(bh_data.get("points") or [])
    bh_compare = list(bh_data.get("compare") or [])
    has_bh = (len(bh_pts) >= 2) or (int(bh_data.get("atl") or 0) > 0 and int(bh_data.get("ath") or 0) > 0)
    if has_bh and bh_pts:
        # Keep BuyHatke's FULL clean timeline intact; ONLY append verified in-stock local points NEWER than BuyHatke's last timestamp!
        last_bh_t = bh_pts[-1]["t"]
        newer_local = [lp for lp in points if lp["t"] > last_bh_t and int(lp.get("sz") or 0) > 0]
        points = bh_pts + newer_local
    points = _downsample_snapshots(points, max_points=260)

    cur = int(prod.current_price or 0)
    bh_atl = int(bh_data.get("atl") or 0)
    bh_ath = int(bh_data.get("ath") or 0)
    bh_avg = int(bh_data.get("avg") or 0)
    _is_sp = [int(pt["sp"]) for pt in points if int(pt.get("sp") or 0) > 0]
    if has_bh and (bh_atl > 0 or bh_ath > 0):
        # Trust BuyHatke's clean historical ATL/ATH/Avg first so stale/glitched local DB values never corrupt it!
        atl = bh_atl if bh_atl > 0 else (min(_is_sp) if _is_sp else cur)
        ath = bh_ath if bh_ath > 0 else (max(_is_sp) if _is_sp else cur)
        avg = bh_avg if bh_avg > 0 else (int(round(sum(_is_sp) / len(_is_sp))) if _is_sp else cur)
    elif _is_sp:
        atl = min(_is_sp)
        ath = max(_is_sp)
        avg = int(round(sum(_is_sp) / len(_is_sp)))
    else:
        atl = int(prod.all_time_low or 0) or cur
        ath = int(prod.all_time_high or 0) or cur
        avg = int(prod.avg_price or 0) or cur
    elapsed_s = round(time.monotonic() - t0, 1)
    bh_credits = int(bh_data.get("credits_used") or 0) if _h_src in ("live", "live_force") else 0
    if _h_src in ("live", "live_force") and db is not None:
        try:
            from database import ActivityLog as _ALog
            _g_det = (
                f"📈 {len(points)} pts · Low ₹{atl:,} · High ₹{ath:,} · ({elapsed_s:.1f}s)"
                if has_bh
                else f"Graph empty · ({elapsed_s:.1f}s)"
            )
            db.add(_ALog(
                event_type="GRAPH",
                status="OK" if has_bh else "ERR",
                site_url=(prod.url or "")[:500],
                product_title=(prod.title or prod.brand or "Product")[:240],
                details=_g_det,
                chat_id=int(chat_id or 0) or None,
                credits_used=bh_credits,
            ))
            db.commit()
        except Exception as _lge:
            try:
                db.rollback()
            except Exception:
                pass
            logger.debug("GRAPH ActivityLog write skipped: %s", _lge)
    logger.info("[PERF] HIST_TOTAL pid=%d src=%s pts=%d cr=%d ms=%d", product_id, _h_src, len(points), bh_credits, int((time.monotonic() - t0) * 1000))
    _f_ts = int(bh_data.get("fetched_at") or time.time())
    _f_str = datetime.fromtimestamp(_f_ts, tz=IST).strftime("%d %b · %I:%M %p IST").lstrip("0")
    return {
        "points": points,
        "warming": bool(_hist_warming),
        "atl": atl,
        "ath": ath,
        "avg": avg,
        "compare": bh_compare,
        "has_bh": has_bh,
        "bh_pts": len(bh_pts),
        "elapsed_s": elapsed_s,
        "credits_used": bh_credits,
        "source": _h_src,
        "fetched_at": _f_ts,
        "fetched_at_str": _f_str,
    }


def render_history_page(
    db,
    product_id: int,
    wrap_url_fn: Optional[Callable[[str, str], str]] = None,
) -> Optional[str]:
    """Renders the dark-mode interactive Price History Telegram Mini-App page."""
    prod = db.query(Product).filter(Product.id == product_id).first()
    if not prod:
        return None

    rows = (
        db.query(
            PriceSnapshot.selling_price,
            PriceSnapshot.final_payable,
            PriceSnapshot.mrp,
            PriceSnapshot.best_coupon_code,
            PriceSnapshot.in_stock_sizes,
            PriceSnapshot.recorded_at,
        )
        .filter(PriceSnapshot.product_id == prod.id)
        .order_by(PriceSnapshot.recorded_at.desc())
        .limit(400)
        .all()
    )
    rows.reverse()

    points: List[dict] = []
    for sp, fp, mrp_v, ccode, sz_json, rec_at in rows:
        try:
            sz_list = json.loads(sz_json or "[]")
            sz_cnt = len(sz_list) if isinstance(sz_list, list) else 0
        except Exception:
            sz_cnt = 0
        sp_i = int(sp or 0)
        if sp_i <= 0:
            continue
        raw_fp = int(fp or 0)
        fp_i = raw_fp if (raw_fp >= int(sp_i * 0.25)) else sp_i
        points.append({
            "t": _to_epoch_ms(rec_at),
            "lbl": _fmt_ist(rec_at),
            "sp": sp_i,
            "fp": fp_i,
            "cc": str(ccode or "")[:32],
            "sz": sz_cnt,
        })

    # Filter out Out-of-Stock (sz == 0) MRP spikes whenever in-stock snapshots exist
    in_stock_pts = [pt for pt in points if int(pt.get("sz") or 0) > 0]
    if in_stock_pts:
        points = in_stock_pts
    if not points and int(prod.current_price or 0) > 0:
        points.append({
            "t": _to_epoch_ms(prod.last_checked_at or datetime.now(timezone.utc)),
            "lbl": _fmt_ist(prod.last_checked_at or datetime.now(timezone.utc)),
            "sp": int(prod.current_price or 0),
            "fp": (int(prod.final_payable or 0) if int(prod.final_payable or 0) >= int((prod.current_price or 0) * 0.25) else int(prod.current_price or 0)),
            "cc": str(prod.best_coupon_code or "")[:32],
            "sz": 0,
        })

    _cached_bh = _get_cached_buyhatke_history(prod.url)
    if _cached_bh is None:
        _c_u = _clean_product_url_for_history(prod.url)
        _cached_bh = _db_get_hist_cache(db, _c_u)
        if _cached_bh:
            _HIST_CACHE[_c_u] = (time.time(), _HIST_TTL_OK, _cached_bh)
    need_async_hist = _cached_bh is None
    bh_data = _cached_bh if _cached_bh is not None else {"points": [], "atl": 0, "ath": 0, "avg": 0, "compare": []}
    bh_pts = list(bh_data.get("points") or [])
    bh_compare = list(bh_data.get("compare") or [])
    has_bh = (len(bh_pts) >= 2) or (int(bh_data.get('atl') or 0) > 0 and int(bh_data.get('ath') or 0) > 0)
    if has_bh and bh_pts:
        # Keep BuyHatke's FULL clean timeline intact; ONLY append verified in-stock local points NEWER than BuyHatke's last timestamp!
        last_bh_t = bh_pts[-1]["t"]
        newer_local = [lp for lp in points if lp["t"] > last_bh_t and int(lp.get("sz") or 0) > 0]
        points = bh_pts + newer_local

    points = _downsample_snapshots(points, max_points=260)

    plat = (prod.platform or "ajio").strip().lower()
    sm = _STORE_META.get(plat, {"name": plat.title(), "badge": "#38bdf8", "bg": "rgba(56,189,248,0.16)"})
    buy_url = wrap_url_fn(prod.url, plat) if wrap_url_fn else prod.url

    cur = int(prod.current_price or 0)
    mrp = int(prod.mrp or 0)
    disc = int(prod.discount_pct or 0)
    bh_atl = int(bh_data.get("atl") or 0)
    bh_ath = int(bh_data.get("ath") or 0)
    bh_avg = int(bh_data.get("avg") or 0)
    _is_sp2 = [int(pt["sp"]) for pt in points if int(pt.get("sp") or 0) > 0]
    if has_bh and (bh_atl > 0 or bh_ath > 0):
        atl = bh_atl if bh_atl > 0 else (min(_is_sp2) if _is_sp2 else cur)
        ath = bh_ath if bh_ath > 0 else (max(_is_sp2) if _is_sp2 else cur)
        avg = bh_avg if bh_avg > 0 else (int(round(sum(_is_sp2) / len(_is_sp2))) if _is_sp2 else cur)
    elif _is_sp2:
        atl = min(_is_sp2)
        ath = max(_is_sp2)
        avg = int(round(sum(_is_sp2) / len(_is_sp2)))
    else:
        atl = int(prod.all_time_low or 0) or cur
        ath = int(prod.all_time_high or 0) or cur
        avg = int(prod.avg_price or 0) or cur
    raw_cur_fp = int(prod.final_payable or 0)
    fp = raw_cur_fp if (raw_cur_fp >= int(cur * 0.25)) else cur
    best_code = (prod.best_coupon_code or "").strip()
    best_save = int(prod.best_coupon_savings or 0)

    # Signal badge
    if getattr(prod, "pre_sale_hike", False):
        sig_html = '<span class="badge pill-amber">⚠️ Pre-Sale Hike</span>'
    elif cur > 0 and atl > 0 and cur <= atl:
        sig_html = '<span class="badge pill-green">🏆 All-Time Low</span>'
    elif cur > 0 and avg > 0 and cur < avg:
        pct_below = max(1, int(round((avg - cur) * 100.0 / avg)))
        sig_html = f'<span class="badge pill-cyan">📉 {pct_below}% Below Avg</span>'
    else:
        sig_html = '<span class="badge pill-cyan">📊 Live Tracked</span>'

    # Sizes matrix
    try:
        sizes = json.loads(prod.sizes_json or "[]")
    except Exception:
        sizes = []
    size_pills = []
    for s in (sizes if isinstance(sizes, list) else [])[:24]:
        sn = html.escape(str(s.get("size") or "").strip())
        if not sn:
            continue
        if s.get("in_stock"):
            size_pills.append(f'<span class="sz-pill sz-in">{sn}</span>')
        else:
            size_pills.append(f'<span class="sz-pill sz-out">{sn}</span>')
    sizes_html = "".join(size_pills) if size_pills else '<span style="color:var(--muted);font-size:12px;">No size data recorded</span>'

    # Coupons
    try:
        coupons = json.loads(prod.coupons_json or "[]")
    except Exception:
        coupons = []
    coupon_cards = []
    for c in (coupons if isinstance(coupons, list) else [])[:10]:
        code = str(c.get("code") or "").strip()
        desc = str(c.get("description") or "").strip()
        save_amt = int(c.get("savings") or 0)
        if not code and not desc:
            continue
        code_esc = html.escape(code or "OFFER")
        desc_esc = html.escape(desc[:110])
        save_badge = f'<span class="badge pill-green">Save ₹{save_amt:,}</span>' if save_amt > 0 else ""
        copy_btn = (
            f'<button class="cp-btn" type="button" data-copy="{html.escape(code, quote=True)}">Copy</button>'
            if code and code.upper() not in ("OFFER", "BANK", "BANKOFFER")
            else ""
        )
        coupon_cards.append(
            f'<div class="cp-row">'
            f'<div class="cp-info"><div class="cp-head"><span class="cp-code">{code_esc}</span>{save_badge}</div>'
            f'<div class="cp-desc">{desc_esc}</div></div>{copy_btn}</div>'
        )
    coupons_section = (
        f'<div class="card"><div class="sec-t">🎟️ Active Coupons &amp; Offers ({len(coupon_cards)})</div>'
        f'<div class="cp-list">{"".join(coupon_cards)}</div></div>'
        if coupon_cards
        else ""
    )

    thumb_html = (
        f'<img class="thumb" src="{html.escape(prod.image_url, quote=True)}" loading="lazy" alt="" onerror="this.style.display=\'none\'">'
        if (prod.image_url or "").startswith("http")
        else '<div class="thumb thumb-ph">🛍️</div>'
    )
    mrp_html = f'<span class="mrp num">₹{mrp:,}</span>' if mrp > cur else ""
    disc_html = f'<span class="badge pill-green num">{disc}% OFF</span>' if disc > 0 else ""
    fp_sub = f"with {html.escape(best_code)} (-₹{best_save:,})" if best_code and best_save > 0 else "incl. est. fees"

    compare_cards = []
    for cmp_it in bh_compare[:4]:
        st_raw = str(cmp_it.get("store") or "Store").strip()
        if "buyhatke" in st_raw.lower():
            continue
        st_n = html.escape(st_raw)
        pr_v = int(cmp_it.get("price") or 0)
        u_v = str(cmp_it.get("url") or "").strip()
        if not pr_v or not u_v.startswith("http") or "buyhatke.com" in u_v.lower():
            continue
        if wrap_url_fn:
            cmp_plat = next((k for k in ("ajio", "myntra", "flipkart", "amazon") if k in st_raw.lower() or k in u_v.lower()), plat)
            u_v = wrap_url_fn(u_v, cmp_plat)
        diff_badge = f'<span class="badge pill-green">Save ₹{cur - pr_v:,}</span>' if (cur > pr_v) else ""
        compare_cards.append(
            f'<div class="cp-row"><div class="cp-info"><div class="cp-head"><span class="cp-code">{st_n}</span>'
            f'<span class="num" style="font-weight:800;color:var(--green)">₹{pr_v:,}</span>{diff_badge}</div></div>'
            f'<button class="cp-btn" type="button" data-ext="{html.escape(u_v, quote=True)}">View</button></div>'
        )
    compare_section = (
        f'<div class="card"><div class="sec-t">🔎 Compare Other Stores ({len(compare_cards)})</div>'
        f'<div class="cp-list">{"".join(compare_cards)}</div></div>'
        if compare_cards
        else ""
    )
    src_badge = '<span class="badge pill-green" style="margin-left:auto">⚡ Full History</span>' if has_bh else '<span class="badge pill-cyan" style="margin-left:auto">📊 Live Tracked</span>'

    payload_json = _safe_json_for_script({
        "points": points,
        "avg": avg,
        "atl": atl,
        "buyUrl": buy_url, "needAsync": need_async_hist,
    })

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<title>{html.escape((prod.brand or sm['name']) + ' — Price History')}</title>
<script src="https://telegram.org/js/telegram-web-app.js" defer></script>
<style>
{_BASE_CSS}
.hdr {{ display: flex; gap: 12px; align-items: center; }}
.thumb {{ width: 56px; height: 56px; border-radius: 12px; object-fit: cover; flex-shrink: 0; background: #fff; border: 1px solid var(--border); }}
.thumb-ph {{ display:flex; align-items:center; justify-content:center; font-size:22px; background: var(--card2); }}
.p-meta {{ min-width: 0; flex: 1; }}
.p-brand {{ font-size: 12px; color: var(--muted); font-weight: 600; display: flex; align-items: center; gap: 6px; margin-bottom: 4px; }}
.p-title {{ font-size: 14.5px; font-weight: 700; color: var(--text); display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }}
.hero-row {{ display: flex; align-items: baseline; flex-wrap: wrap; gap: 8px; margin-top: 12px; }}
.hero-price {{ font-size: 30px; font-weight: 800; letter-spacing: -0.02em; color: var(--text); }}
.mrp {{ font-size: 15px; color: var(--muted); text-decoration: line-through; }}
body {{ background: var(--bg); color: var(--text); }}
.card {{
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 16px;
  box-shadow: var(--shadow);
}}
.thumb {{ box-shadow: var(--shadow); border: 1px solid var(--border); }}
.kpi-grid {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 11px; margin-bottom: 13px; }}
.kpi {{
  position: relative; overflow: hidden;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 14px; padding: 13px 14px;
  box-shadow: var(--shadow);
  transition: transform 0.15s ease;
}}
.kpi::before {{
  content: ""; position: absolute; left: 12px; right: 12px; top: 0; height: 2px; border-radius: 99px;
  background: linear-gradient(90deg, transparent, var(--kpi-glow, rgba(56,189,248,0.55)), transparent);
}}
.kpi:nth-child(1) {{ --kpi-glow: rgba(34,197,94,0.75); }}
.kpi:nth-child(2) {{ --kpi-glow: rgba(245,158,11,0.75); }}
.kpi:nth-child(3) {{ --kpi-glow: rgba(56,189,248,0.75); }}
.kpi:nth-child(4) {{ --kpi-glow: rgba(167,139,250,0.70); }}
.kpi:active {{ transform: translateY(1px) scale(0.99); }}
.kpi-lbl {{ font-size: 10.5px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; font-weight: 700; }}
.kpi-val {{ font-size: 21px; font-weight: 800; margin-top: 4px; color: var(--text); }}
.kpi-sub {{ font-size: 11px; color: var(--muted); margin-top: 3px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
.sec-head {{ display: flex; align-items: center; justify-content: space-between; gap: 6px; margin-bottom: 10px; flex-wrap: nowrap; }}
.sec-t {{ font-size: 13px; font-weight: 800; color: var(--text); margin-bottom: 8px; letter-spacing: -0.01em; }}
.ranges {{ display: flex; gap: 4px; flex-shrink: 0; }}
.r-btn {{
  background: var(--card2);
  color: var(--muted); border: 1px solid var(--border);
  border-radius: 9px; padding: 5px 8px; font-size: 11px; font-weight: 800;
  cursor: pointer; min-height: 30px;
  transition: all 0.12s ease;
}}
.r-btn:active {{ transform: scale(0.96); }}
.r-btn.act {{
  background: var(--accent) !important;
  color: var(--accent-fg) !important;
  border-color: var(--accent) !important;
}}
.tip {{
  background: var(--card2);
  color: var(--text);
  border: 1px solid var(--border); border-radius: 10px; padding: 8px 11px;
  font-size: 11.5px; margin-bottom: 9px; display: flex; align-items: center;
  justify-content: space-between; gap: 6px; white-space: nowrap; overflow-x: auto;
  scrollbar-width: none; min-height: 36px;
}}
.tip::-webkit-scrollbar {{ display: none; }}
.zoom-bar {{ display: flex; align-items: center; justify-content: space-between; gap: 6px; margin-bottom: 8px; }}
.zoom-grp {{ display: flex; align-items: center; gap: 5px; }}
.z-btn {{
  background: var(--card2);
  color: var(--text); border: 1px solid var(--border);
  border-radius: 9px; padding: 4px 10px; font-size: 12px; font-weight: 800;
  cursor: pointer; min-height: 30px; min-width: 32px;
  display: inline-flex; align-items: center; justify-content: center;
  transition: all 0.1s ease;
}}
.z-btn:active {{ transform: scale(0.95); }}
.btn-buy {{
  background: var(--accent) !important;
  color: var(--accent-fg) !important; font-weight: 800 !important;
  border: 1px solid var(--accent) !important;
  box-shadow: var(--shadow) !important;
  transition: transform 0.1s ease, opacity 0.1s ease !important;
}}
.btn-buy:active {{ transform: scale(0.985) !important; opacity: 0.92 !important; }}
.z-btn.act {{ background: var(--pill-bg); color: var(--accent); border-color: var(--accent); }}
.z-lvl {{ font-size: 11.5px; font-weight: 700; color: var(--accent); min-width: 38px; text-align: center; }}
.chart-box {{ position: relative; width: 100%; touch-action: pan-y; user-select: none; -webkit-user-select: none; overflow: hidden; border-radius: 8px; }}
.chart-box.zoomed {{ touch-action: none; }}
.chart-svg {{ width: 100%; height: 224px; display: block; cursor: crosshair; }}
.pan-track {{
  position: relative; height: 14px; margin-top: 4px; margin-bottom: 4px;
  display: none; align-items: center; touch-action: none; user-select: none; cursor: pointer;
}}
.pan-track.show {{ display: flex; }}
.pan-rail {{ width: 100%; height: 5px; border-radius: 99px; background: var(--border); position: relative; overflow: hidden; }}
.pan-thumb {{
  position: absolute; top: 0; bottom: 0; left: 0%; width: 100%;
  border-radius: 99px; background: var(--accent);
  transition: opacity 0.15s ease;
}}
.chart-hint {{ font-size: 10.5px; color: var(--muted); text-align: center; margin-top: 2px; }}
.legend {{ display: flex; gap: 12px; font-size: 11px; color: var(--muted); margin-top: 8px; }}
.lg-i {{ display: inline-flex; align-items: center; gap: 5px; }}
.lg-dot {{ width: 10px; height: 3px; border-radius: 2px; }}
.sz-wrap {{ display: flex; flex-wrap: wrap; gap: 6px; }}
.sz-pill {{ padding: 5px 10px; border-radius: 8px; font-size: 12px; font-weight: 700; }}
.sz-in {{ background: rgba(34,197,94,0.14); color: var(--green); border: 1px solid rgba(34,197,94,0.35); }}
.sz-out {{ background: var(--card2); color: var(--muted); border: 1px solid var(--border); text-decoration: line-through; opacity: 0.72; }}
.cp-list {{ display: flex; flex-direction: column; gap: 8px; }}
.cp-row {{ display: flex; align-items: center; justify-content: space-between; gap: 10px; background: var(--card2); border: 1px solid var(--border); border-radius: 10px; padding: 10px; }}
.cp-info {{ min-width: 0; flex: 1; }}
.cp-head {{ display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }}
.cp-code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-weight: 800; color: var(--text); font-size: 13px; }}
.cp-desc {{ font-size: 12px; color: var(--muted); margin-top: 3px; }}
.cp-btn {{ background: var(--pill-bg); color: var(--accent); border: 1px solid var(--accent); border-radius: 8px; padding: 6px 12px; font-weight: 700; font-size: 12px; cursor: pointer; min-height: 36px; }}
.sticky-bar {{
  position: fixed; left: 0; right: 0; bottom: 0;
  background: var(--header); backdrop-filter: blur(12px);
  border-top: 1px solid var(--border);
  padding: 10px 12px calc(10px + env(safe-area-inset-bottom));
  z-index: 50;
}}
.sticky-in {{ max-width: 640px; margin: 0 auto; display: flex; gap: 8px; }}
.sticky-in .btn {{ flex: 1; }}
</style>
</head>
<body>
<script>(function(){{try{{var t=localStorage.getItem("dmrx_theme")||"paper";var m=localStorage.getItem("dmrx_mode")||"light";document.body.setAttribute("data-theme",t);document.body.setAttribute("data-mode",m);}}catch(e){{}}}})();</script>
<div class="wrap">
  <div class="card">
    <div class="hdr">
      {thumb_html}
      <div class="p-meta">
        <div class="p-brand">
          <span class="badge" style="color:{sm['badge']};background:{sm['bg']}">{html.escape(sm['name'])}</span>
          <span>{html.escape((prod.brand or '')[:40])}</span>
        </div>
        <div class="p-title">{html.escape((prod.title or 'Product')[:140])}</div>
      </div>
    </div>
    <div class="hero-row">
      <span class="hero-price num">₹{cur:,}</span>
      {mrp_html}
      {disc_html}
      {sig_html}
    </div>
  </div>

  <div class="kpi-grid">
    <div class="kpi"><div class="kpi-lbl">🏆 All-Time Low</div><div class="kpi-val num" id="kpiAtl" style="color:var(--green)">₹{atl:,}</div><div class="kpi-sub">Best recorded price</div></div>
    <div class="kpi"><div class="kpi-lbl">📈 All-Time High</div><div class="kpi-val num" id="kpiAth" style="color:var(--amber)">₹{ath:,}</div><div class="kpi-sub">Peak recorded price</div></div>
    <div class="kpi"><div class="kpi-lbl">📊 Average Price</div><div class="kpi-val num" id="kpiAvg" style="color:var(--cyan)">₹{avg:,}</div><div class="kpi-sub">Historical mean</div></div>
    <div class="kpi"><div class="kpi-lbl">🧾 Final Payable</div><div class="kpi-val num">₹{fp:,}</div><div class="kpi-sub">{fp_sub}</div></div>
  </div>

  <div class="card">
    <div class="sec-head">
      <div class="sec-t" style="margin:0;white-space:nowrap">📉 Price History</div>
      <div class="ranges" id="ranges">
        <button class="r-btn" data-d="1">1D</button>
        <button class="r-btn" data-d="7">7D</button>
        <button class="r-btn" data-d="30">30D</button>
        <button class="r-btn" data-d="90">90D</button>
        <button class="r-btn act" data-d="0">ALL</button>
      </div>
    </div>
    <div id="histLoader" style="display:none;padding:10px 12px 12px;border-radius:10px;background:var(--card2);border:1px solid var(--border);margin-bottom:10px">
      <div style="display:flex;justify-content:space-between;align-items:center;font-size:12px;font-weight:700;margin-bottom:6px">
        <span id="histLoadTxt">⚡ Syncing price history...</span>
        <span id="histLoadPct" class="num" style="color:var(--green)">14%</span>
      </div>
      <div style="height:6px;border-radius:99px;background:var(--border);overflow:hidden">
        <div id="histLoadBar" style="height:100%;width:14%;background:var(--accent);border-radius:99px;transition:width .25s ease"></div>
      </div>
    </div>
    <div class="tip" id="tip"><span style="color:var(--muted)">Touch or pinch chart to inspect &amp; zoom</span></div>
    <div class="zoom-bar" style="justify-content:flex-end">
      <div class="zoom-grp">
        <button class="z-btn" id="zOut" type="button" title="Zoom Out">－</button>
        <span class="z-lvl num" id="zLvl">1.0×</span>
        <button class="z-btn" id="zIn" type="button" title="Zoom In">＋</button>
        <button class="z-btn" id="zReset" type="button" title="Reset Zoom">↺</button>
      </div>
    </div>
    <div class="chart-box" id="chartBox">
      <svg class="chart-svg" id="chartSvg" viewBox="0 0 360 216" preserveAspectRatio="xMidYMid meet"></svg>
    </div>
    <div class="pan-track" id="panTrack" title="Drag to scroll timeline">
      <div class="pan-rail"><div class="pan-thumb" id="panThumb"></div></div>
    </div>
    <div class="chart-hint" id="chartHint">Pinch or tap ＋ / － to zoom · Drag bar to scroll</div>
    <div class="legend" style="align-items:center;flex-wrap:wrap">
      <span class="lg-i"><span class="lg-dot" style="background:var(--accent)"></span>Selling Price</span>
      <span class="lg-i"><span class="lg-dot" style="background:#22c55e;border-top:2px dashed #22c55e;height:0"></span>Final Payable</span>
      <span class="lg-i"><span class="lg-dot" style="background:#64748b"></span>Avg</span>
      <span id="srcBadgeWrap" style="margin-left:auto">{src_badge}</span>
    </div>
  </div>

  <div class="card">
    <div class="sec-t">📏 Size Availability</div>
    <div class="sz-wrap">{sizes_html}</div>
  </div>

  {compare_section}
  {coupons_section}
</div>

<div class="sticky-bar">
  <div class="sticky-in">
    <button class="btn btn-buy" onclick="openBuy()">🛒 Buy on {html.escape(sm['name'])}</button>
  </div>
</div>
<div class="toast" id="toast">Copied!</div>

<script>
const DATA = {payload_json};
const tg = window.Telegram && window.Telegram.WebApp;
document.addEventListener("DOMContentLoaded", () => {{
  if (tg) {{
    tg.ready(); tg.expand();
    try {{ const _hbg = (getComputedStyle(document.body).getPropertyValue("--bg") || "#f7f5f0").trim(); tg.setHeaderColor(_hbg); tg.setBackgroundColor(_hbg); }} catch(e) {{}}
    if (["dash", "app"].includes(new URLSearchParams(location.search).get("from"))) {{
      tg.BackButton.show();
      tg.BackButton.onClick(() => history.back());
    }}
  }}
  setRangeDays(0);
  if (DATA.needAsync) loadAsyncHistory();
}});

let _toastTm = 0;
function showToast(msg) {{
  const t = document.getElementById("toast");
  t.textContent = msg; t.classList.add("show");
  clearTimeout(_toastTm);
  _toastTm = setTimeout(() => t.classList.remove("show"), 1800);
}}
function escHtml(s) {{
  return String(s ?? "").replace(/[&<>"']/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));
}}
async function copyCode(code) {{
  let ok = false;
  try {{
    if (navigator.clipboard && navigator.clipboard.writeText) {{
      await navigator.clipboard.writeText(code);
      ok = true;
    }}
  }} catch (e) {{}}
  if (!ok) {{
    try {{
      const ta = document.createElement("textarea");
      ta.value = code; ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.appendChild(ta); ta.focus(); ta.select();
      ok = document.execCommand("copy");
      document.body.removeChild(ta);
    }} catch (e2) {{}}
  }}
  if (tg && tg.HapticFeedback) tg.HapticFeedback.selectionChanged();
  showToast(ok ? ("Copied " + code) : "Copy failed — select code manually");
}}
function openExt(u) {{
  if (!u || !/^https?:\/\//i.test(u)) return;
  try {{ if (tg && tg.openLink) return tg.openLink(u); }} catch (e) {{}}
  window.open(u, "_blank", "noopener");
}}
function openBuy() {{
  openExt(DATA.buyUrl);
}}
document.addEventListener("click", (e) => {{
  const cp = e.target.closest("[data-copy]");
  if (cp) {{ copyCode(cp.getAttribute("data-copy") || ""); return; }}
  const ex = e.target.closest("[data-ext]");
  if (ex) {{ openExt(ex.getAttribute("data-ext") || ""); }}
}});

// ==================== SMOOTH ZOOM + PAN + SCRUB ENGINE ====================
const W = 360, H = 216, PL = 54, PR = 12, PT = 14, PB = 24;
let basePts = [];
let visPts = [];
let curDays = 0;
let rangeStartMs = 0;
let rangeEndMs = 0;
let viewStart = 0;   // normalized [0..1]
let viewEnd = 1;     // normalized [0..1]
let rafPending = false;
let inertiaRaf = 0;

function getZoom() {{
  const span = Math.max(0.05, viewEnd - viewStart);
  return 1 / span;
}}

function clampView(s, e) {{
  let w = Math.max(0.08, Math.min(1, e - s)); // up to 12.5x zoom
  if (s < 0) {{ e -= s; s = 0; }}
  if (e > 1) {{ s -= (e - 1); e = 1; }}
  s = Math.max(0, Math.min(1 - w, s));
  e = Math.min(1, s + w);
  viewStart = s;
  viewEnd = e;
}}



function scheduleDraw() {{
  if (rafPending) return;
  rafPending = true;
  requestAnimationFrame(() => {{
    rafPending = false;
    drawChart();
  }});
}}

function zoomBy(factor, anchorNorm = 0.5) {{
  cancelAnimationFrame(inertiaRaf);
  const oldW = viewEnd - viewStart;
  const newW = Math.max(0.08, Math.min(1, oldW / factor));
  const anchorVal = viewStart + anchorNorm * oldW;
  const ns = anchorVal - anchorNorm * newW;
  clampView(ns, ns + newW);
  document.getElementById("chartBox").classList.toggle("zoomed", getZoom() > 1.02);
  scheduleDraw();
}}

function resetZoom() {{
  cancelAnimationFrame(inertiaRaf);
  viewStart = 0; viewEnd = 1;
  document.getElementById("chartBox").classList.remove("zoomed");
  scheduleDraw();
}}

function setRangeDays(days) {{
  curDays = days;
  const now = Date.now();
  const allPts = DATA.points || [];
  let pts = allPts;
  if (days > 0 && allPts.length >= 1) {{
    const cut = now - days * 86400000;
    rangeStartMs = cut;
    rangeEndMs = now;
    const inside = allPts.filter(p => p.t >= cut);
    let prevPt = null;
    for (let i = allPts.length - 1; i >= 0; i--) {{
      if (allPts[i].t < cut) {{ prevPt = allPts[i]; break; }}
    }}
    if (prevPt && inside.length >= 1) {{
      const dCut = new Date(cut);
      const lblCut = days === 1
        ? dCut.toLocaleTimeString("en-IN", {{hour: "2-digit", minute: "2-digit", hour12: true}})
        : dCut.toLocaleDateString("en-IN", {{day: "2-digit", month: "short"}});
      pts = [{{...prevPt, t: cut, lbl: lblCut}}, ...inside];
    }} else if (prevPt) {{
      pts = [{{...prevPt, t: cut}}, {{...prevPt, t: now}}];
    }} else if (inside.length >= 1) {{
      pts = inside;
    }} else {{
      const last = allPts[allPts.length - 1];
      pts = [{{...last, t: cut}}, {{...last, t: now}}];
    }}
  }} else {{
    rangeStartMs = allPts.length ? allPts[0].t : 0;
    rangeEndMs = allPts.length ? allPts[allPts.length - 1].t : 0;
  }}
  basePts = pts;
  viewStart = 0; viewEnd = 1;
  document.getElementById("chartBox").classList.remove("zoomed");
  drawChart();
}}

document.getElementById("ranges").addEventListener("click", (e) => {{
  const b = e.target.closest(".r-btn");
  if (!b) return;
  document.querySelectorAll(".r-btn").forEach(x => x.classList.remove("act"));
  b.classList.add("act");
  if (tg && tg.HapticFeedback) tg.HapticFeedback.selectionChanged();
  setRangeDays(parseInt(b.dataset.d, 10) || 0);
}});

document.getElementById("zIn").addEventListener("click", () => {{
  if (tg && tg.HapticFeedback) tg.HapticFeedback.impactOccurred("light");
  zoomBy(1.65, 0.5);
}});
document.getElementById("zOut").addEventListener("click", () => {{
  if (tg && tg.HapticFeedback) tg.HapticFeedback.impactOccurred("light");
  zoomBy(1 / 1.65, 0.5);
}});
document.getElementById("zReset").addEventListener("click", () => {{
  if (tg && tg.HapticFeedback) tg.HapticFeedback.selectionChanged();
  resetZoom();
}});


window.addEventListener("error", (ev) => {{
  try {{ fetch("/api/client_diag", {{ method: "POST", headers: {{"Content-Type":"application/json"}}, body: JSON.stringify({{kind:"JS_ERR",name:"history",detail:String((ev&&ev.message)||"err").slice(0,220)}}), keepalive:true }}).catch(()=>{{}}); }} catch(_) {{}}
}});
let _htToastT = null;
function hToast(msg) {{
  let el = document.getElementById("histToast");
  if (!el) {{ el = document.createElement("div"); el.id = "histToast"; el.className = "ht-toast"; document.body.appendChild(el); }}
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(_htToastT);
  _htToastT = setTimeout(() => el.classList.remove("show"), 2800);
}}
async function loadAsyncHistory(isForce) {{
  const box = document.getElementById("histLoader");
  const txt = document.getElementById("histLoadTxt");
  const pct = document.getElementById("histLoadPct");
  const bar = document.getElementById("histLoadBar");
  if (!box) return;
  box.style.display = "block";
  let p = 14, tStart = performance.now();
  const steps = [
    [28, "⚡ Connecting to price archive..."],
    [54, "📉 Fetching multi-month history..."],
    [78, "📊 Computing ATL, ATH & Average..."],
    [92, "✨ Finalizing price chart..."]
  ];
  const iv = setInterval(() => {{
    p = Math.min(95, p + (p < 55 ? 7 : p < 82 ? 4 : 1.5));
    const elS = ((performance.now() - tStart) / 1000).toFixed(1);
    const st = steps.find(x => p <= x[0]) || steps[steps.length - 1];
    txt.textContent = `${{st[1]}} (${{elS}}s)`;
    pct.textContent = `${{Math.round(p)}}%`;
    bar.style.width = `${{Math.round(p)}}%`;
  }}, 260);
  try {{
    const _ac = new AbortController();
    const _acT = setTimeout(() => _ac.abort(), 46000);
    let r;
    try {{
      const _qs = location.search || ""; const _sep = _qs.includes("?") ? "&" : "?"; const _fUrl = "/history_data" + _qs + (isForce ? (_sep + "force=1") : ""); r = await fetch(_fUrl, {{cache: "no-store", signal: _ac.signal}});
    }} finally {{
      clearTimeout(_acT);
    }}
    if (!r.ok) throw new Error("HTTP " + r.status);
    const d = await r.json();
    clearInterval(iv);
    const totalS = d.elapsed_s != null ? d.elapsed_s : ((performance.now() - tStart) / 1000).toFixed(1);
    pct.textContent = d && d.has_bh ? "100%" : "";
    bar.style.width = "100%";
    if (d && Array.isArray(d.points) && d.points.length) {{
      DATA.points = d.points;
      if (d.avg > 0) DATA.avg = d.avg;
      const eAtl = document.getElementById("kpiAtl");
      const eAth = document.getElementById("kpiAth");
      const eAvg = document.getElementById("kpiAvg");
      if (eAtl && d.atl > 0) eAtl.textContent = "₹" + Number(d.atl).toLocaleString("en-IN");
      if (eAth && d.ath > 0) eAth.textContent = "₹" + Number(d.ath).toLocaleString("en-IN");
      if (eAvg && d.avg > 0) eAvg.textContent = "₹" + Number(d.avg).toLocaleString("en-IN");
      const _crVal = Number(d.credits_used || 0);
      const _isC = String(d.source || "").includes("cache");
      const _crLbl = _crVal > 0 ? (_crVal + " cr") : (_isC ? "0 cr · Cached" : "0 cr");
      const _fAt = d.fetched_at_str ? (" · " + d.fetched_at_str) : "";
      if (d.has_bh) {{
        txt.textContent = `✅ Synced: ${{d.fetched_at_str || "Just now"}} · ${{totalS}}s · ${{_crLbl}} (${{d.bh_pts || d.points.length}} pts)`;
        hToast(`${{Number(totalS) >= 5 ? "🐢" : "⚡"}} Graph · ${{totalS}}s · ${{_crLbl}}`);
        const bw = document.getElementById("srcBadgeWrap");
        if (bw) bw.innerHTML = `<span class="badge pill-green">⚡ ${{totalS}}s · ${{_crLbl}}${{_fAt}}</span>`;
        setTimeout(() => {{ box.style.display = "none"; }}, 1400);
      }} else {{
        txt.textContent = `⚠️ Archive empty (${{totalS}}s · ${{_crLbl}}) — tap to retry`;
        hToast(`⚠️ Graph empty · ${{totalS}}s · ${{_crLbl}}`);
        bar.style.background = "#f59e0b";
        box.style.cursor = "pointer";
        box.onclick = () => {{ box.onclick = null; bar.style.background = ""; loadAsyncHistory(true); }};
      }}
      setRangeDays(curDays);
    }} else {{
      txt.textContent = `⚠️ Archive empty (${{totalS}}s) — tap to retry`;
      bar.style.background = "#f59e0b";
      box.style.cursor = "pointer";
      box.onclick = () => {{ box.onclick = null; bar.style.background = ""; loadAsyncHistory(true); }};
    }}
  }} catch (e) {{
    clearInterval(iv);
    txt.textContent = "⚠️ Live history unavailable — showing tracked points";
    pct.textContent = "";
    setTimeout(() => {{ box.style.display = "none"; }}, 2200);
  }}
}}

let lastXAt = () => 0, lastYAt = () => 0, lastT0 = 0, lastSpan = 0;

function drawChart() {{
  const svg = document.getElementById("chartSvg");
  const z = getZoom();
  document.getElementById("zLvl").textContent = z.toFixed(1) + "×";
  const track = document.getElementById("panTrack");
  const thumb = document.getElementById("panThumb");
  if (z > 1.03) {{
    track.classList.add("show");
    thumb.style.left = (viewStart * 100).toFixed(2) + "%";
    thumb.style.width = Math.max(8, (viewEnd - viewStart) * 100).toFixed(2) + "%";
  }} else {{
    track.classList.remove("show");
  }}

  if (!basePts.length) {{
    visPts = [];
    svg.innerHTML = '<text x="180" y="110" text-anchor="middle" fill="#64748b" font-size="13">No price snapshots yet</text>';
    return;
  }}

  const fullT0 = (curDays > 0 && rangeStartMs > 0) ? rangeStartMs : basePts[0].t;
  const fullT1 = (curDays > 0 && rangeEndMs > fullT0) ? rangeEndMs : basePts[basePts.length - 1].t;
  const fullSpan = Math.max(1, fullT1 - fullT0);
  const winT0 = fullT0 + viewStart * fullSpan;
  const winT1 = fullT0 + viewEnd * fullSpan;

  // Include 1 neighbor point on each side so lines extend seamlessly to edges
  let i0 = 0, i1 = basePts.length - 1;
  while (i0 < basePts.length - 1 && basePts[i0 + 1].t < winT0) i0++;
  while (i1 > 0 && basePts[i1 - 1].t > winT1) i1--;
  const pts = basePts.slice(Math.max(0, i0), Math.min(basePts.length, i1 + 1));
  visPts = pts.length ? pts : basePts;

  const vals = visPts.flatMap(p => [p.sp, p.fp]);
  if (DATA.avg > 0 && z <= 1.2) vals.push(DATA.avg);
  let minV = Math.min(...vals), maxV = Math.max(...vals);
  if (minV === maxV) {{ minV = Math.max(0, minV - 100); maxV = maxV + 100; }}
  const pad = Math.max(10, Math.round((maxV - minV) * 0.1));
  minV = Math.max(0, minV - pad); maxV = maxV + pad;

  const t0 = basePts.length === 1 ? visPts[0].t : winT0;
  const span = basePts.length === 1 ? 0 : Math.max(1, winT1 - winT0);
  const xAt = t => span <= 0 ? (PL + W - PR) / 2 : PL + ((t - t0) / span) * (W - PL - PR);
  const yAt = v => PT + (1 - (v - minV) / (maxV - minV)) * (H - PT - PB);
  lastXAt = xAt; lastYAt = yAt; lastT0 = t0; lastSpan = span;

  const spPath = visPts.map((p, i) => (i ? "L" : "M") + xAt(p.t).toFixed(1) + "," + yAt(p.sp).toFixed(1)).join(" ");
  const areaPath = spPath + " L" + xAt(visPts[visPts.length - 1].t).toFixed(1) + "," + (H - PB) + " L" + xAt(visPts[0].t).toFixed(1) + "," + (H - PB) + " Z";
  const fpPath = visPts.map((p, i) => (i ? "L" : "M") + xAt(p.t).toFixed(1) + "," + yAt(p.fp).toFixed(1)).join(" ");

  let atlIdx = 0;
  for (let i = 1; i < visPts.length; i++) if (visPts[i].sp < visPts[atlIdx].sp) atlIdx = i;

  let grid = "";
  for (let g = 0; g <= 3; g++) {{
    const v = Math.round(minV + (maxV - minV) * (g / 3));
    const y = yAt(v).toFixed(1);
    grid += `<line x1="${{PL}}" y1="${{y}}" x2="${{W-PR}}" y2="${{y}}" stroke="var(--border)" stroke-width="1"/>`;
    grid += `<text x="${{PL-6}}" y="${{Number(y)+3}}" text-anchor="end" fill="#64748b" font-size="9.5">₹${{v}}</text>`;
  }}
  let avgLine = "";
  if (DATA.avg > 0 && DATA.avg >= minV && DATA.avg <= maxV) {{
    const avgY = yAt(DATA.avg).toFixed(1);
    avgLine = `<line x1="${{PL}}" y1="${{avgY}}" x2="${{W-PR}}" y2="${{avgY}}" stroke="#64748b" stroke-dasharray="3,3" stroke-width="1"/>`;
  }}

  const fmtD = ms => {{
    const d = new Date(ms);
    if (curDays === 1 || span <= 129600000) {{
      return d.toLocaleTimeString("en-IN", {{hour: "2-digit", minute: "2-digit", hour12: true}});
    }}
    return d.toLocaleDateString("en-IN", {{day: "2-digit", month: "short"}});
  }};
  const firstLbl = span > 0 ? fmtD(winT0) : visPts[0].lbl.split(",")[0];
  const midLbl = span > 0 ? fmtD(winT0 + span * 0.5) : "";
  const lastLbl = span > 0 ? fmtD(winT1) : visPts[visPts.length - 1].lbl.split(",")[0];

  const atlCx = xAt(visPts[atlIdx].t).toFixed(1);
  const atlCy = yAt(visPts[atlIdx].sp).toFixed(1);

  const _cs = getComputedStyle(document.body);
  const _chartAccent = (_cs.getPropertyValue("--accent") || "#ea580c").trim();
  const _chartOk = (_cs.getPropertyValue("--green") || "#15803d").trim();
  const _chartBg = (_cs.getPropertyValue("--card") || "#ffffff").trim();
  svg.innerHTML = `
    <defs>
      <linearGradient id="spGrad" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="${{_chartAccent}}" stop-opacity="0.26"/>
        <stop offset="100%" stop-color="${{_chartAccent}}" stop-opacity="0"/>
      </linearGradient>
      <clipPath id="plotClip">
        <rect x="${{PL}}" y="${{PT-4}}" width="${{W-PL-PR}}" height="${{H-PT-PB+8}}"/>
      </clipPath>
    </defs>
    ${{grid}}${{avgLine}}
    <g clip-path="url(#plotClip)">
      <path d="${{areaPath}}" fill="url(#spGrad)"/>
      <path d="${{spPath}}" fill="none" stroke="${{_chartAccent}}" stroke-width="2.1" stroke-linejoin="round" stroke-linecap="round"/>
      <path d="${{fpPath}}" fill="none" stroke="#22c55e" stroke-width="1.6" stroke-dasharray="4,3" stroke-linejoin="round"/>
      <circle cx="${{atlCx}}" cy="${{atlCy}}" r="4" fill="${{_chartOk}}" stroke="${{_chartBg}}" stroke-width="1.6"/>
      <line id="scrubLine" x1="0" y1="${{PT}}" x2="0" y2="${{H-PB}}" stroke="#94a3b8" stroke-dasharray="2,2" stroke-width="1" visibility="hidden"/>
      <circle id="scrubDot" cx="0" cy="0" r="4.8" fill="${{_chartAccent}}" stroke="${{_chartBg}}" stroke-width="1.8" visibility="hidden"/>
    </g>
    <text x="${{PL}}" y="${{H-5}}" fill="#64748b" font-size="9.5">${{firstLbl}}</text>
    ${{midLbl ? `<text x="${{(PL+W-PR)/2}}" y="${{H-5}}" text-anchor="middle" fill="#475569" font-size="9">${{midLbl}}</text>` : ""}}
    <text x="${{W-PR}}" y="${{H-5}}" text-anchor="end" fill="#64748b" font-size="9.5">${{lastLbl}}</text>
  `;

  updateTip(visPts[visPts.length - 1]);
}}

function scrubAt(clientX) {{
  if (!visPts.length) return;
  const svg = document.getElementById("chartSvg");
  const rect = svg.getBoundingClientRect();
  const plotLeft = rect.left + rect.width * (PL / W);
  const plotW = Math.max(1, rect.width * ((W - PL - PR) / W));
  const rel = Math.max(0, Math.min(1, (clientX - plotLeft) / plotW));
  const want = lastT0 + rel * lastSpan;
  let idx = 0;
  for (let i = 1; i < visPts.length; i++) {{
    if (Math.abs(visPts[i].t - want) < Math.abs(visPts[idx].t - want)) idx = i;
  }}
  const p = visPts[idx];
  const sl = document.getElementById("scrubLine");
  const sd = document.getElementById("scrubDot");
  if (sl && sd) {{
    const cx = lastXAt(p.t).toFixed(1), cy = lastYAt(p.sp).toFixed(1);
    sl.setAttribute("x1", cx); sl.setAttribute("x2", cx); sl.setAttribute("visibility", "visible");
    sd.setAttribute("cx", cx); sd.setAttribute("cy", cy); sd.setAttribute("visibility", "visible");
  }}
  updateTip(p);
}}

function updateTip(p) {{
  if (!p) return;
  const tip = document.getElementById("tip");
  const payPart = (p.fp > 0 && p.fp !== p.sp) ? ` <span style="color:var(--green)">(Pay ₹${{Number(p.fp).toLocaleString("en-IN")}})</span>` : "";
  const ccPart = p.cc ? ` · <span style="color:#fbbf24">🎟️ ${{escHtml(p.cc)}}</span>` : "";
  tip.innerHTML = `<span class="num"><b style="color:#fff">₹${{Number(p.sp).toLocaleString("en-IN")}}</b>${{payPart}}${{ccPart}}</span><span style="color:var(--muted);margin-left:auto">${{escHtml(p.lbl)}}</span>`;
}}

// Touch pinch-to-zoom + smooth drag pan + double-tap zoom + mouse wheel
(function bindChartGestures() {{
  const svg = document.getElementById("chartSvg");
  let pinching = false, pinchDist0 = 0, pinchStart0 = 0, pinchEnd0 = 1, pinchMidNorm = 0.5;
  let dragging = false, dragX0 = 0, dragStart0 = 0, dragEnd0 = 1, lastMoveX = 0, velX = 0;
  let lastTapTime = 0;

  function normX(clientX) {{
    const r = svg.getBoundingClientRect();
    const pl = r.left + r.width * (PL / W);
    const pw = Math.max(1, r.width * ((W - PL - PR) / W));
    return Math.max(0, Math.min(1, (clientX - pl) / pw));
  }}

  svg.addEventListener("touchstart", (e) => {{
    cancelAnimationFrame(inertiaRaf);
    if (e.touches.length === 2) {{
      pinching = true; dragging = false;
      const dx = e.touches[0].clientX - e.touches[1].clientX;
      const dy = e.touches[0].clientY - e.touches[1].clientY;
      pinchDist0 = Math.max(10, Math.hypot(dx, dy));
      pinchStart0 = viewStart; pinchEnd0 = viewEnd;
      pinchMidNorm = normX((e.touches[0].clientX + e.touches[1].clientX) / 2);
      e.preventDefault();
    }} else if (e.touches.length === 1) {{
      const now = Date.now();
      const cx = e.touches[0].clientX;
      if (now - lastTapTime < 280) {{
        lastTapTime = 0;
        if (getZoom() >= 3.5) resetZoom();
        else zoomBy(2.2, normX(cx));
        e.preventDefault();
        return;
      }}
      lastTapTime = now;
      if (getZoom() > 1.03) {{
        dragging = true; dragX0 = cx; lastMoveX = cx; velX = 0;
        dragStart0 = viewStart; dragEnd0 = viewEnd;
        scrubAt(cx);
      }} else {{
        scrubAt(cx);
      }}
    }}
  }}, {{passive: false}});

  svg.addEventListener("touchmove", (e) => {{
    if (pinching && e.touches.length === 2) {{
      const dx = e.touches[0].clientX - e.touches[1].clientX;
      const dy = e.touches[0].clientY - e.touches[1].clientY;
      const dist = Math.max(10, Math.hypot(dx, dy));
      const scale = dist / pinchDist0;
      const oldW = pinchEnd0 - pinchStart0;
      const newW = Math.max(0.08, Math.min(1, oldW / scale));
      const anchor = pinchStart0 + pinchMidNorm * oldW;
      clampView(anchor - pinchMidNorm * newW, anchor - pinchMidNorm * newW + newW);
      document.getElementById("chartBox").classList.toggle("zoomed", getZoom() > 1.02);
      scheduleDraw();
      e.preventDefault();
    }} else if (e.touches.length === 1) {{
      const cx = e.touches[0].clientX;
      if (dragging && getZoom() > 1.03) {{
        const r = svg.getBoundingClientRect();
        const pw = Math.max(1, r.width * ((W - PL - PR) / W));
        const dxNorm = (cx - dragX0) / pw;
        const spanW = dragEnd0 - dragStart0;
        velX = (cx - lastMoveX) / pw;
        lastMoveX = cx;
        clampView(dragStart0 - dxNorm * spanW, dragEnd0 - dxNorm * spanW);
        scheduleDraw();
        e.preventDefault();
      }} else {{
        scrubAt(cx);
      }}
    }}
  }}, {{passive: false}});

  svg.addEventListener("touchend", () => {{
    if (dragging && Math.abs(velX) > 0.004 && getZoom() > 1.03) {{
      let v = velX;
      const step = () => {{
        v *= 0.9;
        if (Math.abs(v) < 0.0008) return;
        const w = viewEnd - viewStart;
        clampView(viewStart - v * w, viewEnd - v * w);
        drawChart();
        inertiaRaf = requestAnimationFrame(step);
      }};
      inertiaRaf = requestAnimationFrame(step);
    }}
    pinching = false; dragging = false;
  }});
  svg.addEventListener("touchcancel", () => {{ pinching = false; dragging = false; }});

  // Mouse pan / scrub / wheel zoom (desktop)
  let mDown = false;
  svg.addEventListener("mousedown", (e) => {{
    mDown = true;
    dragX0 = e.clientX; dragStart0 = viewStart; dragEnd0 = viewEnd;
    if (getZoom() <= 1.03) scrubAt(e.clientX);
  }});
  window.addEventListener("mousemove", (e) => {{
    if (!mDown) return;
    if (getZoom() > 1.03) {{
      const r = svg.getBoundingClientRect();
      const pw = Math.max(1, r.width * ((W - PL - PR) / W));
      const dxNorm = (e.clientX - dragX0) / pw;
      const spanW = dragEnd0 - dragStart0;
      clampView(dragStart0 - dxNorm * spanW, dragEnd0 - dxNorm * spanW);
      scheduleDraw();
    }} else {{
      scrubAt(e.clientX);
    }}
  }});
  window.addEventListener("mouseup", () => {{ mDown = false; }});
  svg.addEventListener("wheel", (e) => {{
    e.preventDefault();
    zoomBy(e.deltaY < 0 ? 1.25 : 1 / 1.25, normX(e.clientX));
  }}, {{passive: false}});

  // Mini-scrollbar thumb drag for effortless 1-thumb scrolling when zoomed
  const track = document.getElementById("panTrack");
  let trackDrag = false;
  function scrollToTrackX(clientX) {{
    const r = track.getBoundingClientRect();
    const frac = Math.max(0, Math.min(1, (clientX - r.left) / Math.max(1, r.width)));
    const w = viewEnd - viewStart;
    clampView(frac - w / 2, frac + w / 2);
    scheduleDraw();
  }}
  track.addEventListener("pointerdown", (e) => {{
    trackDrag = true;
    track.setPointerCapture(e.pointerId);
    scrollToTrackX(e.clientX);
  }});
  track.addEventListener("pointermove", (e) => {{
    if (trackDrag) scrollToTrackX(e.clientX);
  }});
  track.addEventListener("pointerup", () => {{ trackDrag = false; }});
  track.addEventListener("pointercancel", () => {{ trackDrag = false; }});
}})();
</script>
</body>
</html>"""

def render_dashboard_page(
    db,
    chat_id: int,
    sign_hist_fn: Callable[[int], str],
    wrap_url_fn: Optional[Callable[[str, str], str]] = None,
) -> str:
    """Renders the dark-mode interactive Watchlist & Deals Telegram Mini-App."""
    rows = (
        db.query(UserWatch, Product)
        .join(Product, UserWatch.product_id == Product.id)
        .filter(UserWatch.chat_id == chat_id)
        .order_by(UserWatch.id.desc())
        .limit(150)
        .all()
    )
    active_alerts_cnt = (
        db.query(Alert)
        .filter(Alert.chat_id == chat_id, Alert.is_active == True)
        .count()
    )

    items: List[dict] = []
    deals_cnt = 0
    for _w, p in rows:
        plat = (p.platform or "ajio").strip().lower()
        cur = int(p.current_price or 0)
        mrp = int(p.mrp or 0)
        disc = int(p.discount_pct or 0)
        atl = int(p.all_time_low or 0)
        avg = int(p.avg_price or 0)
        raw_fp_d = int(p.final_payable or 0)
        fp = raw_fp_d if (raw_fp_d >= int(cur * 0.25)) else cur
        try:
            szs = json.loads(p.sizes_json or "[]")
            oos = bool(szs) and not any(bool(s.get("in_stock")) for s in szs)
        except Exception:
            oos = False

        is_atl = (not oos) and cur > 0 and atl > 0 and cur <= atl
        is_drop = is_atl or (not oos and disc >= 50)
        if is_drop:
            deals_cnt += 1

        pct_below = int(round((avg - cur) * 100.0 / avg)) if (cur > 0 and avg > cur) else 0
        items.append({
            "id": p.id,
            "plat": plat,
            "store": _STORE_META.get(plat, {}).get("name", plat.title()),
            "brand": (p.brand or "")[:40],
            "title": (p.title or "Product")[:120],
            "img": p.image_url if (p.image_url or "").startswith("http") else "",
            "cur": cur,
            "mrp": mrp,
            "fp": fp,
            "disc": disc,
            "atl": is_atl,
            "hike": bool(getattr(p, "pre_sale_hike", False)),
            "oos": oos,
            "below": pct_below,
            "drop": is_drop,
            "hist": f"/history?pid={p.id}&sig={sign_hist_fn(p.id)}&from=dash",
            "buy": wrap_url_fn(p.url, plat) if wrap_url_fn else p.url,
        })

    payload_json = _safe_json_for_script({"items": items})

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<title>DMRX ALERT · Watchlist &amp; Deals</title>
<script src="https://telegram.org/js/telegram-web-app.js" defer></script>
<style>
{_BASE_CSS}
.wrap {{ padding-bottom: 24px; }}
.top-bar {{ display: flex; align-items: center; justify-content: space-between; margin-bottom: 10px; }}
.logo {{ font-size: 17px; font-weight: 900; letter-spacing: 0.02em; }}
.stats {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-bottom: 12px; }}
.st {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 10px; text-align: center; }}
.st-v {{ font-size: 20px; font-weight: 800; }}
.st-l {{ font-size: 11px; color: var(--muted); }}
.sticky-flt {{ position: sticky; top: 0; z-index: 20; background: var(--header); backdrop-filter: blur(8px); padding: 8px 0 10px; margin: 0 -12px 10px; padding-left: 12px; padding-right: 12px; border-bottom: 1px solid var(--border); }}
.search {{ width: 100%; background: var(--card); border: 1px solid var(--border); color: var(--text); border-radius: 10px; padding: 10px 12px; font-size: 14px; outline: none; margin-bottom: 8px; }}
.search:focus {{ border-color: var(--cyan); }}
.tabs {{ display: flex; gap: 6px; overflow-x: auto; padding-bottom: 2px; scrollbar-width: none; }}
.tabs::-webkit-scrollbar {{ display: none; }}
.tab {{ flex-shrink: 0; background: var(--card); color: var(--muted); border: 1px solid var(--border); border-radius: 999px; padding: 6px 12px; font-size: 12px; font-weight: 700; cursor: pointer; min-height: 34px; }}
.tab.act {{ background: rgba(56,189,248,0.18); color: #7dd3fc; border-color: rgba(56,189,248,0.45); }}
.chips {{ display: flex; gap: 6px; margin-top: 6px; }}
.chip {{ background: var(--card2); color: var(--muted); border: 1px solid var(--border); border-radius: 8px; padding: 5px 10px; font-size: 11px; font-weight: 700; cursor: pointer; }}
.chip.act {{ background: rgba(34,197,94,0.18); color: #4ade80; border-color: rgba(34,197,94,0.4); }}
.p-card {{ background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 12px; margin-bottom: 10px; }}
.p-top {{ display: flex; gap: 10px; }}
.p-img {{ width: 64px; height: 64px; border-radius: 10px; object-fit: cover; flex-shrink: 0; background: var(--card2); }}
.p-body {{ min-width: 0; flex: 1; }}
.p-row1 {{ display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-bottom: 3px; }}
.p-t {{ font-weight: 700; font-size: 13px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }}
.p-pr {{ display: flex; align-items: baseline; gap: 7px; margin-top: 5px; flex-wrap: wrap; }}
.p-cur {{ font-size: 18px; font-weight: 800; }}
.p-mrp {{ font-size: 12px; color: var(--muted); text-decoration: line-through; }}
.p-fp {{ font-size: 11px; color: var(--green); font-weight: 700; }}
.p-acts {{ display: flex; gap: 8px; margin-top: 10px; }}
.p-acts .btn {{ flex: 1; min-height: 38px; font-size: 13px; border-radius: 10px; }}
.empty {{ text-align: center; padding: 36px 16px; color: var(--muted); }}
</style>
</head>
<body>
<script>(function(){{try{{var t=localStorage.getItem("dmrx_theme")||"paper";var m=localStorage.getItem("dmrx_mode")||"light";document.body.setAttribute("data-theme",t);document.body.setAttribute("data-mode",m);}}catch(e){{}}}})();</script>
<div class="wrap">
  <div class="top-bar">
    <div class="logo">🚀 DMRX ALERT · DEALS</div>
    <span class="badge pill-cyan">LIVE</span>
  </div>
  <div class="stats">
    <div class="st"><div class="st-v num">{len(items)}</div><div class="st-l">Watched</div></div>
    <div class="st"><div class="st-v num" style="color:var(--green)">{deals_cnt}</div><div class="st-l">Hot Deals</div></div>
    <div class="st"><div class="st-v num" style="color:var(--cyan)">{active_alerts_cnt}</div><div class="st-l">Active Alerts</div></div>
  </div>
  <div class="sticky-flt">
    <input class="search" id="q" type="search" placeholder="🔍 Search brand or product..." autocomplete="off">
    <div class="tabs" id="tabs"></div>
    <div class="chips">
      <button class="chip" id="chDrops">🔥 Drops / ATL</button>
      <button class="chip" id="chStock">🟢 In Stock</button>
    </div>
  </div>
  <div id="list"></div>
</div>
<script>
const DATA = {payload_json};
const tg = window.Telegram && window.Telegram.WebApp;
let curStore = "all", onlyDrops = false, onlyStock = false, qText = "";

document.addEventListener("DOMContentLoaded", () => {{
  if (tg) {{
    tg.ready(); tg.expand();
    try {{ const _hbg = (getComputedStyle(document.body).getPropertyValue("--bg") || "#f7f5f0").trim(); tg.setHeaderColor(_hbg); tg.setBackgroundColor(_hbg); tg.BackButton.hide(); }} catch(e) {{}}
  }}
  buildTabs(); renderList();
}});

function esc(s) {{
  return String(s || "").replace(/[&<>"']/g, m => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[m]));
}}
function openBuy(u) {{
  if (!u || !/^https?:\/\//i.test(u)) return;
  try {{ if (tg && tg.openLink) return tg.openLink(u); }} catch (e) {{}}
  window.open(u, "_blank", "noopener");
}}
document.addEventListener("click", e => {{
  const b = e.target.closest("[data-buy]");
  if (b) openBuy(b.getAttribute("data-buy") || "");
}});
function buildTabs() {{
  const counts = {{ all: DATA.items.length, ajio: 0, myntra: 0, flipkart: 0, amazon: 0 }};
  DATA.items.forEach(it => {{ if (counts[it.plat] !== undefined) counts[it.plat]++; }});
  const defs = [["all","All"],["ajio","Ajio"],["myntra","Myntra"],["flipkart","Flipkart"],["amazon","Amazon"]];
  const box = document.getElementById("tabs");
  box.innerHTML = defs.map(([k, lbl]) =>
    `<button class="tab ${{curStore===k?'act':''}}" data-s="${{k}}">${{lbl}} (${{counts[k]||0}})</button>`
  ).join("");
  box.onclick = e => {{
    const b = e.target.closest(".tab"); if (!b) return;
    curStore = b.dataset.s;
    if (tg && tg.HapticFeedback) tg.HapticFeedback.selectionChanged();
    buildTabs(); renderList();
  }};
}}
document.getElementById("q").oninput = e => {{ qText = (e.target.value || "").trim().toLowerCase(); renderList(); }};
document.getElementById("chDrops").onclick = function() {{ onlyDrops = !onlyDrops; this.classList.toggle("act", onlyDrops); renderList(); }};
document.getElementById("chStock").onclick = function() {{ onlyStock = !onlyStock; this.classList.toggle("act", onlyStock); renderList(); }};

function renderList() {{
  const list = document.getElementById("list");
  const filtered = DATA.items.filter(it => {{
    if (curStore !== "all" && it.plat !== curStore) return false;
    if (onlyDrops && !it.drop) return false;
    if (onlyStock && it.oos) return false;
    if (qText && !(it.title.toLowerCase().includes(qText) || it.brand.toLowerCase().includes(qText))) return false;
    return true;
  }});
  if (!filtered.length) {{
    list.innerHTML = '<div class="empty">No matching products found.</div>';
    return;
  }}
  list.innerHTML = filtered.map(it => {{
    const badge = it.oos ? '<span class="badge pill-red">🔴 OOS</span>'
      : it.hike ? '<span class="badge pill-amber">⚠️ Hike</span>'
      : it.atl ? '<span class="badge pill-green">🏆 ATL</span>'
      : it.below >= 5 ? `<span class="badge pill-cyan">📉 -${{it.below}}% Avg</span>`
      : it.disc >= 50 ? `<span class="badge pill-green">${{it.disc}}% OFF</span>` : '';
    const img = it.img ? `<img class="p-img" src="${{esc(it.img)}}" loading="lazy" alt="" onerror="this.style.display='none'">` : '<div class="p-img" style="display:flex;align-items:center;justify-content:center;font-size:22px">🛍️</div>';
    const fp = (it.fp > 0 && it.fp < it.cur) ? `<span class="p-fp num">Payable ₹${{it.fp.toLocaleString("en-IN")}}</span>` : '';
    const mrp = it.mrp > it.cur ? `<span class="p-mrp num">₹${{it.mrp.toLocaleString("en-IN")}}</span>` : '';
    return `<div class="p-card">
      <div class="p-top">${{img}}
        <div class="p-body">
          <div class="p-row1"><span class="badge pill-cyan">${{esc(it.store)}}</span>${{badge}}</div>
          <div class="p-t">${{esc(it.brand ? it.brand + " — " + it.title : it.title)}}</div>
          <div class="p-pr"><span class="p-cur num">₹${{it.cur.toLocaleString("en-IN")}}</span>${{mrp}}${{fp}}</div>
        </div>
      </div>
      <div class="p-acts">
        <a class="btn btn-hist" href="${{esc(it.hist)}}">📈 History</a>
        <button class="btn btn-buy" type="button" data-buy="${{esc(it.buy)}}">🛒 Buy</button>
      </div>
    </div>`;
  }}).join("");
}}
</script>
</body>
</html>"""
