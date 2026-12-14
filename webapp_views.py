"""
DMRX ALERT — Zero-OOM Dark-Mode Telegram Mini-App Views (Pure Stdlib)
Serves:
  - GET /history?pid=<id>&sig=<hmac>
  - GET /dashboard?cid=<chat_id>&sig=<hmac>
"""
from __future__ import annotations

import gzip
import html
import json
import logging
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from database import Alert, PriceSnapshot, Product, UserWatch

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))


_HIST_CACHE: Dict[str, Tuple[float, float, Dict[str, object]]] = {}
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
        if p.query:
            qs = urllib.parse.parse_qsl(p.query, keep_blank_values=False)
            kept = [(k, v) for k, v in qs if k.lower() not in _STRIP_QS_KEYS and not k.lower().startswith("utm_")]
            new_q = urllib.parse.urlencode(kept)
        else:
            new_q = ""
        return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, new_q, ""))
    except Exception:
        return raw


def _safe_bh_entry_url(product_url: str) -> str:
    """Builds https://buyhatke.com/<product_url> safely without breaking slashes/query params."""
    safe_tail = urllib.parse.quote(product_url.strip(), safe=":/?&=%-+_.~@#")
    return f"https://buyhatke.com/{safe_tail}"


def _urllib_get_text(url: str, headers: Optional[Dict[str, str]] = None, timeout: float = 20.0, max_bytes: int = 6_000_000) -> Tuple[int, str, str]:
    """Exact 1bh.py-compatible stdlib urllib GET (full response up to 6MB, gzip-aware)."""
    hdrs = dict(headers or _BH_HEADERS)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        status = int(getattr(resp, "status", 200) or 200)
        final_url = resp.geturl() or url
        raw = resp.read(max_bytes)
        enc = (resp.headers.get("Content-Encoding") or "").lower()
        if "gzip" in enc or raw[:2] == b"\x1f\x8b":
            try:
                raw = gzip.decompress(raw)
            except Exception:
                pass
        return status, final_url, raw.decode("utf-8", errors="ignore")


def _cffi_get_text(url: str, accept: str = "", timeout: float = 18.0, max_bytes: int = 6_000_000) -> Tuple[int, str, str]:
    """Optional curl_cffi Chrome TLS impersonation with matching Desktop Chrome UA."""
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


def _http_get_text(url: str, accept: str = "", timeout: float = 20.0, max_bytes: int = 6_000_000) -> Tuple[int, str, str]:
    """Primary: exact 1bh.py urllib GET (no TLS/UA mismatch). Fallback: curl_cffi Chrome124."""
    hdrs = dict(_BH_HEADERS)
    if accept:
        hdrs["Accept"] = accept
    try:
        st, fu, body = _urllib_get_text(url, headers=hdrs, timeout=timeout, max_bytes=max_bytes)
        if st == 200 and body:
            return st, fu, body
    except Exception as exc:
        logger.debug("urllib GET failed (%s): %s", url[:60], exc)
    if _cffi_requests is not None:
        try:
            return _cffi_get_text(url, accept=accept, timeout=timeout, max_bytes=max_bytes)
        except Exception as exc:
            logger.debug("curl_cffi GET failed (%s): %s", url[:60], exc)
    return 0, url, ""


def _get_active_scraperapi_key(db) -> str:
    """Gets the highest-priority (expiry-first) ScraperAPI key from BotSetting or env."""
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
        return ""
    try:
        import scraper as _sc
        rotated = _sc._rotate_keys(keys)
        return rotated[0] if rotated else keys[0]
    except Exception:
        return keys[0]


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

    # 0b) Real BuyHatke SSR format (exact 1bh.py match): predictedData:{history:[{from:"...",to:"...",price:N},...]}
    hist_m = re.search(r'predictedData"?\s*:\s*\{\s*"?history"?\s*:\s*\[(.*?)\]', raw_html, re.DOTALL)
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
            r'from"?\s*:\s*["\']([\d: .T-]+)["\']\s*,\s*"?to"?\s*:\s*["\']([\d: .T-]+)["\']\s*,\s*"?price"?\s*:\s*(\d+(?:\.\d+)?)',
            hist_chunk,
        ):
            pr_val = _parse_price_int(float(m.group(3)))
            if not pr_val:
                continue
            for d_str in (m.group(1), m.group(2)):
                ts_ms = _parse_bh_dt_ms(d_str)
                if ts_ms:
                    pts_map[ts_ms] = pr_val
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

    # 1) Compact tilde-delimited price history strings inside HTML/scripts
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

    # 2) Extract [timestamp, price] pairs (Highcharts / SvelteKit price series)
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


def _fetch_buyhatke_history(product_url: str, db=None) -> Dict[str, object]:
    """
    Silently fetches historical price data + cross-store comparisons on the backend:
      Tier 1: Exact 1bh.py urllib.request (20s timeout, 6MB read, 0 credits)
      Tier 2: curl_cffi Chrome124 + SvelteKit __data.json (0 credits)
      Tier 3: ScraperAPI country_code=in SSR (fast Indian IP, 1 credit — bypasses Render datacenter IP blocks)
      Tier 4: ScraperAPI render=true&country_code=in (JS + Highcharts SVG fallback)
    """
    raw_u = (product_url or "").strip()
    clean_u = _clean_product_url_for_history(raw_u)
    if not clean_u:
        return {"points": [], "atl": 0, "ath": 0, "avg": 0, "compare": []}

    now_t = time.time()
    cached = _HIST_CACHE.get(clean_u)
    if cached and (now_t - cached[0]) < cached[1]:
        return cached[2]

    pts_map: Dict[int, int] = {}
    stats = {"atl": 0, "ath": 0, "avg": 0}
    comp: List[dict] = []
    seen_c: set = set()

    entry_url = _safe_bh_entry_url(clean_u)
    raw_entry_url = _safe_bh_entry_url(raw_u) if (raw_u and raw_u != clean_u) else ""

    t1_status = 0
    t2_status = 0
    t3_status = 0
    t4_status = 0
    last_len = 0
    has_pd = False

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

    def _ingest_html(body: str) -> None:
        nonlocal last_len, has_pd
        if not body:
            return
        last_len = len(body)
        if "predictedData" in body:
            has_pd = True
        _merge(_parse_buyhatke_html(body))

    # --- Tier 1: Exact 1bh.py urllib.request (0 credits, 20s timeout, 6MB cap) ---
    canon_url = ""
    for cand_url in ([entry_url, raw_entry_url] if raw_entry_url else [entry_url]):
        if len(pts_map) >= 2:
            break
        try:
            st, fu, html_body = _urllib_get_text(cand_url, headers=_BH_HEADERS, timeout=20.0, max_bytes=6_000_000)
            t1_status = st
            if fu:
                canon_url = fu
            if html_body:
                _ingest_html(html_body)
                if len(pts_map) < 2 and "price-in-india-" not in canon_url:
                    cm = re.search(r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\'](https://(?:www\.)?buyhatke\.com/[^"\']+)["\']', html_body, re.I)
                    if cm:
                        canon_url = cm.group(1).strip()
                    else:
                        sm = re.search(r'https://(?:www\.)?buyhatke\.com/[a-z0-9-]+-price-in-india-\d+-\d+', html_body, re.I)
                        if sm:
                            canon_url = sm.group(0)
        except Exception as exc:
            logger.info("[HIST] tier1 urllib failed: %s", exc)

    # --- Tier 2: curl_cffi Chrome124 + SvelteKit __data.json (0 credits) ---
    if len(pts_map) < 2 and _cffi_requests is not None:
        try:
            t2_status, fu2, body2 = _cffi_get_text(entry_url, timeout=18.0, max_bytes=6_000_000)
            if fu2 and not canon_url:
                canon_url = fu2
            if body2:
                _ingest_html(body2)
        except Exception as exc:
            logger.info("[HIST] tier2 cffi failed: %s", exc)

    if len(pts_map) < 2 and "price-in-india-" in canon_url:
        base_u = canon_url.split("?", 1)[0].rstrip("/")
        try:
            dj_st, _, dj_text = _http_get_text(f"{base_u}/__data.json", accept="application/json,*/*;q=0.8", timeout=10.0)
            if dj_st == 200 and dj_text.lstrip().startswith("{"):
                _merge(_parse_buyhatke_html(dj_text))
        except Exception:
            pass

    # --- Tier 3: ScraperAPI Indian IP SSR (no render=true -> fast 1 credit, exact same HTML as 1bh.py!) ---
    api_key = _get_active_scraperapi_key(db) if len(pts_map) < 2 else ""
    if len(pts_map) < 2 and api_key:
        try:
            sapi_ssr_url = (
                f"https://api.scraperapi.com/?api_key={urllib.parse.quote(api_key)}"
                f"&url={urllib.parse.quote(entry_url, safe='')}&country_code=in"
            )
            t3_status, _, ssr_html = _urllib_get_text(sapi_ssr_url, headers=_BH_HEADERS, timeout=25.0, max_bytes=6_000_000)
            if t3_status == 200 and ssr_html:
                _ingest_html(ssr_html)
        except Exception as exc:
            logger.info("[HIST] tier3 sapi-ssr failed: %s", exc)

    # --- Tier 4: ScraperAPI render=true fallback (JS + Highcharts SVG) ---
    if len(pts_map) < 2 and not stats["atl"] and api_key:
        try:
            sapi_ren_url = (
                f"https://api.scraperapi.com/?api_key={urllib.parse.quote(api_key)}"
                f"&url={urllib.parse.quote(entry_url, safe='')}&render=true&country_code=in"
            )
            t4_status, _, rendered_html = _urllib_get_text(sapi_ren_url, headers=_BH_HEADERS, timeout=30.0, max_bytes=6_000_000)
            if t4_status == 200 and rendered_html:
                _ingest_html(rendered_html)
        except Exception as exc:
            logger.info("[HIST] tier4 sapi-render failed: %s", exc)

    res = _finalize_history_result(pts_map, stats, comp)
    logger.info(
        "[HIST] t1=%s t2=%s t3_in=%s t4_ren=%s len=%d pd=%s pts=%d atl=%d ath=%d avg=%d cmp=%d",
        t1_status, t2_status, t3_status, t4_status, last_len, int(has_pd),
        len(res["points"]), res["atl"], res["ath"], res["avg"], len(res["compare"]),
    )

    has_useful = bool(res.get("points") or res.get("compare") or res.get("atl"))
    ttl = _HIST_TTL_OK if has_useful else _HIST_TTL_EMPTY
    _HIST_CACHE[clean_u] = (now_t, ttl, res)
    return res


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
:root {
  --bg: #faf9f5;
  --card: #ffffff;
  --card2: #f0eee8;
  --border: #dedbd2;
  --text: #141413;
  --muted: #4a4842;
  --green: #15803d;
  --cyan: #0369a1;
  --amber: #b45309;
  --red: #b91c1c;
  --purple: #6d28d9;
}
html.dark {
  --bg: #0e0e0d;
  --card: #171715;
  --card2: #22211e;
  --border: #2e2d28;
  --text: #f6f5f0;
  --muted: #bab7ad;
  --green: #34d399;
  --cyan: #38bdf8;
  --amber: #fbbf24;
  --red: #f87171;
  --purple: #c084fc;
}
* { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
html, body {
  margin: 0; padding: 0;
  background: var(--bg); color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
  font-size: 14.5px; font-weight: 600; line-height: 1.45;
  overflow-x: hidden;
  transition: background 0.16s ease, color 0.16s ease;
}
.num { font-variant-numeric: tabular-nums; }
.wrap { max-width: 640px; margin: 0 auto; padding: 12px 12px 92px; }
.card {
  background: var(--card);
  border: 1.5px solid var(--border);
  border-radius: 10px;
  padding: 14px;
  margin-bottom: 12px;
}
.badge {
  display: inline-flex; align-items: center; gap: 4px;
  font-size: 11px; font-weight: 800; letter-spacing: 0.02em;
  padding: 3px 8px; border-radius: 6px;
  text-transform: uppercase;
}
.pill-green { background: rgba(21,128,61,0.14); color: var(--green); border: 1px solid var(--green); }
.pill-amber { background: rgba(180,83,9,0.14); color: var(--amber); border: 1px solid var(--amber); }
.pill-cyan  { background: rgba(3,105,161,0.14); color: var(--cyan); border: 1px solid var(--cyan); }
.pill-red   { background: rgba(185,28,28,0.14); color: var(--red); border: 1px solid var(--red); }
.btn {
  display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  min-height: 44px; padding: 0 14px; border-radius: 8px;
  font-weight: 800; font-size: 14.5px; border: none; cursor: pointer;
  text-decoration: none; color: #fff;
  transition: transform 0.1s ease, opacity 0.1s ease;
}
.btn:active { transform: scale(0.98); opacity: 0.92; }
.btn-buy { background: var(--green); color: #ffffff; }
.btn-hist { background: var(--card2); color: var(--text); border: 1.5px solid var(--border); }
.theme-tog {
  position: fixed; top: 10px; right: 12px; z-index: 60;
  background: var(--card); color: var(--text); border: 1.5px solid var(--border);
  border-radius: 7px; padding: 5px 10px; font-size: 12px; font-weight: 800; cursor: pointer;
}
.toast {
  position: fixed; left: 50%; bottom: 84px; transform: translateX(-50%) translateY(16px);
  background: var(--text); color: var(--bg); border: 1.5px solid var(--border);
  padding: 9px 15px; border-radius: 8px; font-size: 13px; font-weight: 800;
  opacity: 0; pointer-events: none; transition: all 0.2s ease; z-index: 99;
}
.toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }
"""


def _get_cached_buyhatke_history(product_url: str) -> Optional[Dict[str, object]]:
    """Returns cached external history immediately (0ms) or None if not yet cached."""
    clean_u = _clean_product_url_for_history(product_url)
    if not clean_u:
        return {"points": [], "atl": 0, "ath": 0, "avg": 0, "compare": []}
    cached = _HIST_CACHE.get(clean_u)
    if cached and (time.time() - cached[0]) < cached[1]:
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


def get_history_data_json(db, product_id: int) -> Optional[Dict[str, object]]:
    """Async JSON endpoint payload for /history_data so /history renders in <50ms with a live % loader."""
    t0 = time.monotonic()
    prod = db.query(Product).filter(Product.id == product_id).first()
    if not prod:
        return None
    points = _build_local_points(db, prod)
    bh_data = _fetch_buyhatke_history(prod.url, db=db)
    bh_pts = list(bh_data.get("points") or [])
    bh_compare = list(bh_data.get("compare") or [])
    has_bh = (len(bh_pts) >= 2) or (int(bh_data.get("atl") or 0) > 0 and int(bh_data.get("ath") or 0) > 0)
    if has_bh:
        first_dmrx_t = points[0]["t"] if points else 10**15
        points = [bp for bp in bh_pts if bp["t"] < first_dmrx_t] + points
    points = _downsample_snapshots(points, max_points=120)

    cur = int(prod.current_price or 0)
    atl = int(prod.all_time_low or 0) or cur
    ath = int(prod.all_time_high or 0) or cur
    avg = int(prod.avg_price or 0) or cur
    bh_atl = int(bh_data.get("atl") or 0)
    bh_ath = int(bh_data.get("ath") or 0)
    bh_avg = int(bh_data.get("avg") or 0)
    if bh_atl > 0 and (atl <= 0 or bh_atl < atl):
        atl = bh_atl
    if bh_ath > 0 and bh_ath > ath:
        ath = bh_ath
    if bh_avg > 0 and (has_bh or avg <= 0):
        avg = bh_avg
    return {
        "points": points,
        "atl": atl,
        "ath": ath,
        "avg": avg,
        "compare": bh_compare,
        "has_bh": has_bh,
        "elapsed_s": round(time.monotonic() - t0, 1),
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
    need_async_hist = _cached_bh is None
    bh_data = _cached_bh if _cached_bh is not None else {"points": [], "atl": 0, "ath": 0, "avg": 0, "compare": []}
    bh_pts = list(bh_data.get("points") or [])
    bh_compare = list(bh_data.get("compare") or [])
    has_bh = (len(bh_pts) >= 2) or (int(bh_data.get('atl') or 0) > 0 and int(bh_data.get('ath') or 0) > 0)
    if has_bh:
        # Merge BuyHatke historical timeline + DMRX live snapshots chronologically
        first_dmrx_t = points[0]["t"] if points else 10**15
        merged_pts = [bp for bp in bh_pts if bp["t"] < first_dmrx_t] + points
        points = merged_pts

    points = _downsample_snapshots(points, max_points=120)

    plat = (prod.platform or "ajio").strip().lower()
    sm = _STORE_META.get(plat, {"name": plat.title(), "badge": "#38bdf8", "bg": "rgba(56,189,248,0.16)"})
    buy_url = wrap_url_fn(prod.url, plat) if wrap_url_fn else prod.url

    cur = int(prod.current_price or 0)
    mrp = int(prod.mrp or 0)
    disc = int(prod.discount_pct or 0)
    atl = int(prod.all_time_low or 0) or cur
    ath = int(prod.all_time_high or 0) or cur
    avg = int(prod.avg_price or 0) or cur
    bh_atl = int(bh_data.get("atl") or 0)
    bh_ath = int(bh_data.get("ath") or 0)
    bh_avg = int(bh_data.get("avg") or 0)
    if bh_atl > 0 and (atl <= 0 or bh_atl < atl):
        atl = bh_atl
    if bh_ath > 0 and bh_ath > ath:
        ath = bh_ath
    if bh_avg > 0 and (has_bh or avg <= 0):
        avg = bh_avg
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
            f'<button class="cp-btn" onclick="copyCode({json.dumps(code)})">Copy</button>'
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
            f'<button class="cp-btn" onclick=\'openExt({json.dumps(u_v)})\'>View</button></div>'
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
.thumb {{ width: 54px; height: 54px; border-radius: 12px; object-fit: cover; flex-shrink: 0; background: var(--card2); border: 1px solid var(--border); }}
.thumb-ph {{ display:flex; align-items:center; justify-content:center; font-size:22px; }}
.p-meta {{ min-width: 0; flex: 1; }}
.p-brand {{ font-size: 12px; color: var(--muted); font-weight: 600; display: flex; align-items: center; gap: 6px; margin-bottom: 3px; }}
.p-title {{ font-size: 14px; font-weight: 700; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }}
.hero-row {{ display: flex; align-items: baseline; flex-wrap: wrap; gap: 8px; margin-top: 10px; }}
.hero-price {{ font-size: 28px; font-weight: 800; letter-spacing: -0.02em; }}
.mrp {{ font-size: 15px; color: var(--muted); text-decoration: line-through; }}
.kpi-grid {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px; margin-bottom: 12px; }}
.kpi {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 10px 12px; }}
.kpi-lbl {{ font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }}
.kpi-val {{ font-size: 18px; font-weight: 800; margin-top: 2px; }}
.kpi-sub {{ font-size: 11px; color: var(--muted); margin-top: 2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
.sec-head {{ display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 10px; }}
.sec-t {{ font-size: 13px; font-weight: 700; color: #e2e8f0; margin-bottom: 8px; }}
.ranges {{ display: flex; gap: 4px; }}
.r-btn {{ background: var(--card2); color: var(--muted); border: 1px solid var(--border); border-radius: 8px; padding: 5px 9px; font-size: 11px; font-weight: 700; cursor: pointer; min-height: 30px; }}
.r-btn.act {{ background: rgba(56,189,248,0.18); color: #7dd3fc; border-color: rgba(56,189,248,0.45); }}
.chart-box {{ position: relative; width: 100%; touch-action: pan-y; user-select: none; }}
.chart-svg {{ width: 100%; height: 210px; display: block; }}
.legend {{ display: flex; gap: 14px; font-size: 11px; color: var(--muted); margin-top: 6px; }}
.lg-i {{ display: inline-flex; align-items: center; gap: 5px; }}
.lg-dot {{ width: 10px; height: 3px; border-radius: 2px; }}
.tip {{ background: #0f172a; border: 1px solid #334155; border-radius: 10px; padding: 8px 10px; font-size: 12px; margin-bottom: 8px; display: flex; justify-content: space-between; align-items: center; gap: 8px; min-height: 40px; }}
.sz-wrap {{ display: flex; flex-wrap: wrap; gap: 6px; }}
.sz-pill {{ padding: 5px 10px; border-radius: 8px; font-size: 12px; font-weight: 700; }}
.sz-in {{ background: rgba(34,197,94,0.14); color: #4ade80; border: 1px solid rgba(34,197,94,0.35); }}
.sz-out {{ background: rgba(148,163,184,0.08); color: #64748b; border: 1px solid #1f2937; text-decoration: line-through; }}
.cp-list {{ display: flex; flex-direction: column; gap: 8px; }}
.cp-row {{ display: flex; align-items: center; justify-content: space-between; gap: 10px; background: var(--card2); border: 1px solid var(--border); border-radius: 10px; padding: 10px; }}
.cp-info {{ min-width: 0; flex: 1; }}
.cp-head {{ display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }}
.cp-code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-weight: 800; color: #f8fafc; font-size: 13px; }}
.cp-desc {{ font-size: 12px; color: var(--muted); margin-top: 3px; }}
.cp-btn {{ background: rgba(56,189,248,0.16); color: #7dd3fc; border: 1px solid rgba(56,189,248,0.4); border-radius: 8px; padding: 6px 12px; font-weight: 700; font-size: 12px; cursor: pointer; min-height: 36px; }}
.sticky-bar {{
  position: fixed; left: 0; right: 0; bottom: 0;
  background: rgba(11,15,23,0.92); backdrop-filter: blur(10px);
  border-top: 1px solid var(--border);
  padding: 10px 12px calc(10px + env(safe-area-inset-bottom));
  z-index: 50;
}}
.sticky-in {{ max-width: 640px; margin: 0 auto; display: flex; gap: 8px; }}
.sticky-in .btn {{ flex: 1; }}
</style>
</head>
<body>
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
        <button class="r-btn" data-d="7">7D</button>
        <button class="r-btn" data-d="30">30D</button>
        <button class="r-btn" data-d="90">90D</button>
        <button class="r-btn act" data-d="0">ALL</button>
      </div>
    </div>
    <div id="histLoader" style="display:none;padding:12px 10px 14px;border-radius:8px;background:var(--card2);border:1px solid var(--border);margin-bottom:10px">
      <div style="display:flex;justify-content:space-between;align-items:center;font-size:12.5px;font-weight:800;margin-bottom:7px">
        <span id="histLoadTxt">⚡ Scraping price history...</span>
        <span id="histLoadPct" class="num" style="color:var(--green)">12%</span>
      </div>
      <div style="height:8px;border-radius:99px;background:var(--border);overflow:hidden">
        <div id="histLoadBar" style="height:100%;width:12%;background:var(--green);border-radius:99px;transition:width .25s ease"></div>
      </div>
    </div>
    <div class="tip" id="tip"><span style="color:var(--muted)">Touch or drag chart to inspect points</span></div>
    <div class="chart-box" id="chartBox">
      <svg class="chart-svg" id="chartSvg" viewBox="0 0 360 200" preserveAspectRatio="none"></svg>
    </div>
    <div class="legend" style="align-items:center;flex-wrap:wrap">
      <span class="lg-i"><span class="lg-dot" style="background:#38bdf8"></span>Selling Price</span>
      <span class="lg-i"><span class="lg-dot" style="background:#22c55e;border-top:2px dashed #22c55e;height:0"></span>Final Payable</span>
      <span class="lg-i"><span class="lg-dot" style="background:#64748b"></span>Avg</span>
      {src_badge}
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
<button class="theme-tog" id="themeTog" type="button" onclick="toggleHistTheme()">🌙 Dark</button>
<div class="toast" id="toast">Copied!</div>

<script>
const DATA = {payload_json};
const tg = window.Telegram && window.Telegram.WebApp;
document.addEventListener("DOMContentLoaded", () => {{
  if (tg) {{
    tg.ready(); tg.expand();
    applyHistTheme((() => {{ try {{ return localStorage.getItem("dmrx_theme") === "dark"; }} catch(e) {{ return false; }} }})());
    if (["dash", "app"].includes(new URLSearchParams(location.search).get("from"))) {{
      tg.BackButton.show();
      tg.BackButton.onClick(() => history.back());
    }}
  }}
  renderChart(0);
  if (DATA.needAsync) loadAsyncHistory();
}});

function applyHistTheme(dark) {{
  document.documentElement.classList.toggle("dark", !!dark);
  try {{ localStorage.setItem("dmrx_theme", dark ? "dark" : "light"); }} catch(e) {{}}
  const b = document.getElementById("themeTog");
  if (b) b.textContent = dark ? "☀️ Light" : "🌙 Dark";
  if (tg) {{
    const bg = dark ? "#0e0e0d" : "#faf9f5";
    try {{ tg.setHeaderColor(bg); tg.setBackgroundColor(bg); }} catch(e) {{}}
  }}
}}
function toggleHistTheme() {{ applyHistTheme(!document.documentElement.classList.contains("dark")); }}
applyHistTheme((() => {{ try {{ return localStorage.getItem("dmrx_theme") === "dark"; }} catch(e) {{ return false; }} }})());
function showToast(msg) {{
  const t = document.getElementById("toast");
  t.textContent = msg; t.classList.add("show");
  setTimeout(() => t.classList.remove("show"), 1600);
}}
function copyCode(code) {{
  if (navigator.clipboard && navigator.clipboard.writeText) {{
    navigator.clipboard.writeText(code).catch(() => {{}});
  }}
  if (tg && tg.HapticFeedback) tg.HapticFeedback.selectionChanged();
  showToast("Copied " + code);
}}
function openExt(u) {{
  if (tg && tg.openLink) tg.openLink(u);
  else window.open(u, "_blank", "noopener");
}}
function openBuy() {{
  if (tg && tg.openLink) tg.openLink(DATA.buyUrl);
  else window.open(DATA.buyUrl, "_blank", "noopener");
}}

let activePts = [];
document.getElementById("ranges").addEventListener("click", (e) => {{
  const b = e.target.closest(".r-btn");
  if (!b) return;
  document.querySelectorAll(".r-btn").forEach(x => x.classList.remove("act"));
  b.classList.add("act");
  if (tg && tg.HapticFeedback) tg.HapticFeedback.selectionChanged();
  renderChart(parseInt(b.dataset.d, 10) || 0);
}});


async function loadAsyncHistory() {{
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
    const r = await fetch("/history_data" + location.search, {{cache: "no-store"}});
    const d = await r.json();
    clearInterval(iv);
    const totalS = d.elapsed_s != null ? d.elapsed_s : ((performance.now() - tStart) / 1000).toFixed(1);
    pct.textContent = "100%";
    bar.style.width = "100%";
    txt.textContent = `✅ History synced in ${{totalS}}s`;
    if (d && Array.isArray(d.points) && d.points.length) {{
      DATA.points = d.points;
      if (d.avg > 0) DATA.avg = d.avg;
      const eAtl = document.getElementById("kpiAtl");
      const eAth = document.getElementById("kpiAth");
      const eAvg = document.getElementById("kpiAvg");
      if (eAtl && d.atl > 0) eAtl.textContent = "₹" + Number(d.atl).toLocaleString("en-IN");
      if (eAth && d.ath > 0) eAth.textContent = "₹" + Number(d.ath).toLocaleString("en-IN");
      if (eAvg && d.avg > 0) eAvg.textContent = "₹" + Number(d.avg).toLocaleString("en-IN");
      const actBtn = document.querySelector(".r-btn.act");
      renderChart(actBtn ? (parseInt(actBtn.dataset.d, 10) || 0) : 0);
    }}
    setTimeout(() => {{ box.style.display = "none"; }}, 1400);
  }} catch (e) {{
    clearInterval(iv);
    txt.textContent = "⚠️ Live history unavailable — showing tracked points";
    pct.textContent = "";
    setTimeout(() => {{ box.style.display = "none"; }}, 2200);
  }}
}}

function renderChart(days) {{
  const svg = document.getElementById("chartSvg");
  const tip = document.getElementById("tip");
  const now = Date.now();
  let pts = DATA.points || [];
  if (days > 0 && pts.length > 1) {{
    const cut = now - days * 86400000;
    const f = pts.filter(p => p.t >= cut);
    if (f.length >= 1) pts = f;
  }}
  activePts = pts;
  if (!pts.length) {{
    svg.innerHTML = '<text x="180" y="105" text-anchor="middle" fill="#64748b" font-size="13">No price snapshots yet</text>';
    return;
  }}
  const W = 360, H = 200, PL = 44, PR = 12, PT = 14, PB = 22;
  const vals = pts.flatMap(p => [p.sp, p.fp]).concat(DATA.avg > 0 ? [DATA.avg] : []);
  let minV = Math.min(...vals), maxV = Math.max(...vals);
  if (minV === maxV) {{ minV = Math.max(0, minV - 100); maxV = maxV + 100; }}
  const pad = Math.max(10, Math.round((maxV - minV) * 0.1));
  minV = Math.max(0, minV - pad); maxV = maxV + pad;
  const t0 = pts[0].t, span = pts[pts.length - 1].t - t0;
  const xAt = i => span <= 0 ? (PL + W - PR) / 2 : PL + ((pts[i].t - t0) / span) * (W - PL - PR);
  const yAt = v => PT + (1 - (v - minV) / (maxV - minV)) * (H - PT - PB);

  const spPath = pts.map((p, i) => (i ? "L" : "M") + xAt(i).toFixed(1) + "," + yAt(p.sp).toFixed(1)).join(" ");
  const areaPath = spPath + " L" + xAt(pts.length - 1).toFixed(1) + "," + (H - PB) + " L" + xAt(0).toFixed(1) + "," + (H - PB) + " Z";
  const fpPath = pts.map((p, i) => (i ? "L" : "M") + xAt(i).toFixed(1) + "," + yAt(p.fp).toFixed(1)).join(" ");

  let atlIdx = 0;
  for (let i = 1; i < pts.length; i++) if (pts[i].sp < pts[atlIdx].sp) atlIdx = i;

  let grid = "";
  for (let g = 0; g <= 3; g++) {{
    const v = Math.round(minV + (maxV - minV) * (g / 3));
    const y = yAt(v).toFixed(1);
    grid += `<line x1="${{PL}}" y1="${{y}}" x2="${{W-PR}}" y2="${{y}}" stroke="#1f2937" stroke-width="1"/>`;
    grid += `<text x="${{PL-6}}" y="${{Number(y)+3}}" text-anchor="end" fill="#64748b" font-size="9">₹${{v}}</text>`;
  }}
  const avgY = DATA.avg > 0 ? yAt(DATA.avg).toFixed(1) : null;
  const avgLine = avgY ? `<line x1="${{PL}}" y1="${{avgY}}" x2="${{W-PR}}" y2="${{avgY}}" stroke="#64748b" stroke-dasharray="3,3" stroke-width="1"/>` : "";
  const firstLbl = pts[0].lbl.split(",")[0];
  const lastLbl = pts[pts.length - 1].lbl.split(",")[0];

  svg.innerHTML = `
    <defs><linearGradient id="spGrad" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#38bdf8" stop-opacity="0.28"/>
      <stop offset="100%" stop-color="#38bdf8" stop-opacity="0"/>
    </linearGradient></defs>
    ${{grid}}${{avgLine}}
    <path d="${{areaPath}}" fill="url(#spGrad)"/>
    <path d="${{spPath}}" fill="none" stroke="#38bdf8" stroke-width="2.2" stroke-linejoin="round"/>
    <path d="${{fpPath}}" fill="none" stroke="#22c55e" stroke-width="1.8" stroke-dasharray="4,3" stroke-linejoin="round"/>
    <circle cx="${{xAt(atlIdx).toFixed(1)}}" cy="${{yAt(pts[atlIdx].sp).toFixed(1)}}" r="3.8" fill="#22c55e" stroke="#0b0f17" stroke-width="1.5"/>
    <line id="scrubLine" x1="0" y1="${{PT}}" x2="0" y2="${{H-PB}}" stroke="#94a3b8" stroke-dasharray="2,2" stroke-width="1" visibility="hidden"/>
    <circle id="scrubDot" cx="0" cy="0" r="4.5" fill="#38bdf8" stroke="#fff" stroke-width="1.5" visibility="hidden"/>
    <text x="${{PL}}" y="${{H-5}}" fill="#64748b" font-size="9">${{firstLbl}}</text>
    <text x="${{W-PR}}" y="${{H-5}}" text-anchor="end" fill="#64748b" font-size="9">${{lastLbl}}</text>
  `;

  const last = pts[pts.length - 1];
  updateTip(last);

  function scrubAt(clientX) {{
    const rect = svg.getBoundingClientRect();
    const rel = Math.max(0, Math.min(1, (clientX - rect.left - rect.width * (PL / W)) / (rect.width * ((W - PL - PR) / W))));
    const want = t0 + rel * span;
    let idx = 0;
    for (let i = 1; i < pts.length; i++) if (Math.abs(pts[i].t - want) < Math.abs(pts[idx].t - want)) idx = i;
    const p = pts[idx];
    const sl = document.getElementById("scrubLine");
    const sd = document.getElementById("scrubDot");
    if (sl && sd) {{
      const cx = xAt(idx).toFixed(1), cy = yAt(p.sp).toFixed(1);
      sl.setAttribute("x1", cx); sl.setAttribute("x2", cx); sl.setAttribute("visibility", "visible");
      sd.setAttribute("cx", cx); sd.setAttribute("cy", cy); sd.setAttribute("visibility", "visible");
    }}
    updateTip(p);
  }}
  svg.onpointerdown = e => {{ scrubAt(e.clientX); }};
  svg.onpointermove = e => {{ if (e.buttons > 0 || e.pointerType === "touch") scrubAt(e.clientX); }};
}}

function updateTip(p) {{
  const tip = document.getElementById("tip");
  const cc = p.cc ? ` · 🎟️ ${{p.cc}}` : "";
  const sz = p.sz > 0 ? ` · 📏 ${{p.sz}} sizes` : "";
  tip.innerHTML = `<div class="num"><b>₹${{p.sp.toLocaleString("en-IN")}}</b> <span style="color:var(--green)">(Payable ₹${{p.fp.toLocaleString("en-IN")}})</span></div><div style="font-size:11px;color:var(--muted)">${{p.lbl}}${{cc}}${{sz}}</div>`;
}}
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
.sticky-flt {{ position: sticky; top: 0; z-index: 20; background: rgba(11,15,23,0.94); backdrop-filter: blur(8px); padding: 8px 0 10px; margin: 0 -12px 10px; padding-left: 12px; padding-right: 12px; border-bottom: 1px solid var(--border); }}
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
    try {{ tg.setHeaderColor("#0b0f17"); tg.setBackgroundColor("#0b0f17"); tg.BackButton.hide(); }} catch(e) {{}}
  }}
  buildTabs(); renderList();
}});

function esc(s) {{
  return String(s || "").replace(/[&<>"']/g, m => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[m]));
}}
function openBuy(u) {{
  if (tg && tg.openLink) tg.openLink(u);
  else window.open(u, "_blank", "noopener");
}}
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
        <button class="btn btn-buy" onclick='openBuy(${{JSON.stringify(it.buy)}})'>🛒 Buy</button>
      </div>
    </div>`;
  }}).join("");
}}
</script>
</body>
</html>"""
