"""
DMRX ALERT — Zero-OOM Dark-Mode Telegram Mini-App Views (Pure Stdlib)
Serves:
  - GET /history?pid=<id>&sig=<hmac>
  - GET /dashboard?cid=<chat_id>&sig=<hmac>
"""
from __future__ import annotations

import html
import json
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Tuple

from database import Alert, PriceSnapshot, Product, UserWatch

IST = timezone(timedelta(hours=5, minutes=30))


_BUYHATKE_CACHE: Dict[str, Tuple[float, Dict[str, object]]] = {}
_BUYHATKE_TTL_SEC = 21600.0  # 6 hours


def _parse_buyhatke_html(raw_html: str) -> Dict[str, object]:
    """
    Extracts historical price points, ATL/ATH/Avg stats, and cross-store compare offers
    from BuyHatke's SSR SvelteKit HTML (0 credits, pure stdlib).
    """
    out: Dict[str, object] = {
        "points": [],
        "atl": 0,
        "ath": 0,
        "avg": 0,
        "deal_score": None,
        "compare": [],
    }
    if not raw_html or len(raw_html) < 400:
        return out

    pts_map: Dict[int, int] = {}

    # 1) Extract [timestamp, price] pairs (Highcharts / SvelteKit price series)
    for m in re.finditer(r"\[\s*(\d{10,13})\s*,\s*(\d{2,7}(?:\.\d+)?)\s*\]", raw_html):
        ts_raw = int(m.group(1))
        pr_val = int(round(float(m.group(2))))
        if pr_val < 10 or pr_val > 5_000_000:
            continue
        ts_ms = ts_raw * 1000 if ts_raw < 10_000_000_000 else ts_raw
        # Sanity check: between 2020-01-01 and 2032-01-01
        if 1577836800000 <= ts_ms <= 1956528000000:
            pts_map[ts_ms] = pr_val

    # 2) Extract ISO-date price objects e.g. {"date":"2026-10-12","price":2847} or {x:"2026-10-12",y:2847}
    if len(pts_map) < 3:
        for m in re.finditer(
            r'["\']?(?:date|time|x|recordedAt)["\']?\s*:\s*["\'](\d{4}-\d{2}-\d{2}[^"\']{0,16})["\']\s*,\s*["\']?(?:price|y|value|sellingPrice)["\']?\s*:\s*(\d{2,7})',
            raw_html,
            re.IGNORECASE,
        ):
            try:
                d_str = m.group(1)[:10]
                dt = datetime.strptime(d_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                pr_val = int(m.group(2))
                if 10 <= pr_val <= 5_000_000:
                    pts_map[int(dt.timestamp() * 1000)] = pr_val
            except Exception:
                continue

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
                "src": "bh",
            })
        out["points"] = sorted_pts
        vals = [p["sp"] for p in sorted_pts]
        out["atl"] = min(vals)
        out["ath"] = max(vals)
        out["avg"] = int(round(sum(vals) / len(vals)))

    # 3) Extract explicit lowest/highest/average stats if present in SSR JSON/text
    for key_out, pats in (
        ("atl", (r'["\']?(?:lowestPrice|minPrice|allTimeLow|lowest)["\']?\s*:\s*(\d{2,7})', r"All\s*time\s*low\s*price\s*\(?₹\s*([0-9,]+)\)?")),
        ("ath", (r'["\']?(?:highestPrice|maxPrice|allTimeHigh|highest)["\']?\s*:\s*(\d{2,7})',)),
        ("avg", (r'["\']?(?:avgPrice|averagePrice|average)["\']?\s*:\s*(\d{2,7})',)),
    ):
        if not out[key_out]:
            for pat in pats:
                mm = re.search(pat, raw_html, re.IGNORECASE)
                if mm:
                    val = int(re.sub(r"[^\d]", "", mm.group(1)) or "0")
                    if 10 <= val <= 5_000_000:
                        out[key_out] = val
                        break

    # 4) Extract cross-store comparison items if present
    comp: List[dict] = []
    seen_c = set()
    for m in re.finditer(
        r'["\']?(?:siteName|storeName|site|store)["\']?\s*:\s*["\']([A-Za-z][A-Za-z0-9 ]{1,20})["\'][^{}]{0,220}?["\']?(?:price|cur_price|sellingPrice)["\']?\s*:\s*(\d{2,7})[^{}]{0,220}?["\']?(?:link|url|productUrl)["\']?\s*:\s*["\'](https?://[^"\']+)["\']',
        raw_html,
        re.IGNORECASE,
    ):
        st_n = m.group(1).strip()
        pr_v = int(m.group(2))
        u_v = m.group(3).strip()
        k = (st_n.lower(), pr_v)
        if k not in seen_c and 10 <= pr_v <= 5_000_000:
            seen_c.add(k)
            comp.append({"store": st_n[:20], "price": pr_v, "url": u_v})
            if len(comp) >= 4:
                break
    out["compare"] = comp
    return out


def _fetch_buyhatke_history(product_url: str) -> Dict[str, object]:
    """Fetches BuyHatke's public price history page via buyhatke.com/<url> (0 credits, 6h cache, fail-safe)."""
    clean_u = (product_url or "").strip()
    if not clean_u.startswith(("http://", "https://")):
        return {"points": [], "atl": 0, "ath": 0, "avg": 0, "compare": []}
    now_t = time.time()
    cached = _BUYHATKE_CACHE.get(clean_u)
    if cached and (now_t - cached[0]) < _BUYHATKE_TTL_SEC:
        return cached[1]
    bh_url = f"https://buyhatke.com/{clean_u}"
    res: Dict[str, object] = {"points": [], "atl": 0, "ath": 0, "avg": 0, "compare": []}
    try:
        req = urllib.request.Request(
            bh_url,
            headers={
                "User-Agent": "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-IN,en;q=0.9",
            },
        )
        with urllib.request.urlopen(req, timeout=5.5) as resp:
            raw_bytes = resp.read(700_000)
            res = _parse_buyhatke_html(raw_bytes.decode("utf-8", errors="ignore"))
    except Exception:
        pass
    _BUYHATKE_CACHE[clean_u] = (now_t, res)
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
  --bg: #0b0f17;
  --card: #131a26;
  --card2: #182232;
  --border: #1f2937;
  --text: #f8fafc;
  --muted: #94a3b8;
  --green: #22c55e;
  --cyan: #38bdf8;
  --amber: #f59e0b;
  --red: #ef4444;
  --purple: #a855f7;
}
* { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
html, body {
  margin: 0; padding: 0;
  background: var(--bg); color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
  font-size: 14px; line-height: 1.45;
  overflow-x: hidden;
}
.num { font-variant-numeric: tabular-nums; }
.wrap { max-width: 640px; margin: 0 auto; padding: 12px 12px 92px; }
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
  padding: 3px 8px; border-radius: 999px;
  text-transform: uppercase;
}
.pill-green { background: rgba(34,197,94,0.16); color: #4ade80; border: 1px solid rgba(34,197,94,0.35); }
.pill-amber { background: rgba(245,158,11,0.16); color: #fbbf24; border: 1px solid rgba(245,158,11,0.35); }
.pill-cyan  { background: rgba(56,189,248,0.16); color: #7dd3fc; border: 1px solid rgba(56,189,248,0.35); }
.pill-red   { background: rgba(239,68,68,0.16); color: #f87171; border: 1px solid rgba(239,68,68,0.35); }
.btn {
  display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  min-height: 44px; padding: 0 14px; border-radius: 12px;
  font-weight: 700; font-size: 14px; border: none; cursor: pointer;
  text-decoration: none; color: #fff;
  transition: transform 0.12s ease, opacity 0.12s ease;
}
.btn:active { transform: scale(0.98); opacity: 0.9; }
.btn-buy { background: linear-gradient(135deg, #22c55e, #16a34a); color: #04130a; }
.btn-hist { background: #1e293b; color: #e2e8f0; border: 1px solid #334155; }
.toast {
  position: fixed; left: 50%; bottom: 84px; transform: translateX(-50%) translateY(16px);
  background: #1e293b; color: #f8fafc; border: 1px solid #334155;
  padding: 8px 14px; border-radius: 999px; font-size: 12px; font-weight: 600;
  opacity: 0; pointer-events: none; transition: all 0.2s ease; z-index: 99;
}
.toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }
"""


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
        fp_i = int(fp or 0) or sp_i
        if sp_i <= 0:
            continue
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
            "fp": int(prod.final_payable or 0) or int(prod.current_price or 0),
            "cc": str(prod.best_coupon_code or "")[:32],
            "sz": 0,
        })

    bh_data = _fetch_buyhatke_history(prod.url)
    bh_pts = list(bh_data.get("points") or [])
    bh_compare = list(bh_data.get("compare") or [])
    has_bh = len(bh_pts) >= 2
    if has_bh:
        # Merge BuyHatke historical timeline + DMRX live snapshots chronologically
        first_dmrx_t = points[0]["t"] if points else 10**15
        merged_pts = [bp for bp in bh_pts if bp["t"] < first_dmrx_t] + points
        points = merged_pts

    points = _downsample_snapshots(points, max_points=120)

    plat = (prod.platform or "ajio").strip().lower()
    sm = _STORE_META.get(plat, {"name": plat.title(), "badge": "#38bdf8", "bg": "rgba(56,189,248,0.16)"})
    buy_url = wrap_url_fn(prod.url, plat) if wrap_url_fn else prod.url
    bh_direct_url = f"https://buyhatke.com/{prod.url}" if (prod.url or "").startswith("http") else ""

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
    if bh_avg > 0 and (len(rows) < 5 or avg <= 0):
        avg = bh_avg
    fp = int(prod.final_payable or 0) or cur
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
        st_n = html.escape(str(cmp_it.get("store") or "Store"))
        pr_v = int(cmp_it.get("price") or 0)
        u_v = str(cmp_it.get("url") or "")
        if not pr_v or not u_v.startswith("http"):
            continue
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
    src_badge = '<span class="badge pill-green">📡 BuyHatke + DMRX</span>' if has_bh else '<span class="badge pill-cyan">📊 DMRX Live</span>'
    bh_btn_html = '<button class="btn btn-hist" onclick="openBH()" style="flex:0.75">📊 BuyHatke</button>' if bh_direct_url else ""

    payload_json = _safe_json_for_script({
        "points": points,
        "avg": avg,
        "atl": atl,
        "buyUrl": buy_url,
        "bhUrl": bh_direct_url,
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
    <div class="kpi"><div class="kpi-lbl">🏆 All-Time Low</div><div class="kpi-val num" style="color:var(--green)">₹{atl:,}</div><div class="kpi-sub">Best recorded price</div></div>
    <div class="kpi"><div class="kpi-lbl">📈 All-Time High</div><div class="kpi-val num" style="color:var(--amber)">₹{ath:,}</div><div class="kpi-sub">Peak recorded price</div></div>
    <div class="kpi"><div class="kpi-lbl">📊 Average Price</div><div class="kpi-val num" style="color:var(--cyan)">₹{avg:,}</div><div class="kpi-sub">Historical mean</div></div>
    <div class="kpi"><div class="kpi-lbl">🧾 Final Payable</div><div class="kpi-val num">₹{fp:,}</div><div class="kpi-sub">{fp_sub}</div></div>
  </div>

  <div class="card">
    <div class="sec-head">
      <div class="sec-t" style="margin:0;display:flex;align-items:center;gap:6px">📉 Price History {src_badge}</div>
      <div class="ranges" id="ranges">
        <button class="r-btn" data-d="7">7D</button>
        <button class="r-btn" data-d="30">30D</button>
        <button class="r-btn" data-d="90">90D</button>
        <button class="r-btn act" data-d="0">ALL</button>
      </div>
    </div>
    <div class="tip" id="tip"><span style="color:var(--muted)">Touch or drag chart to inspect points</span></div>
    <div class="chart-box" id="chartBox">
      <svg class="chart-svg" id="chartSvg" viewBox="0 0 360 200" preserveAspectRatio="none"></svg>
    </div>
    <div class="legend">
      <span class="lg-i"><span class="lg-dot" style="background:#38bdf8"></span>Selling Price</span>
      <span class="lg-i"><span class="lg-dot" style="background:#22c55e;border-top:2px dashed #22c55e;height:0"></span>Final Payable</span>
      <span class="lg-i"><span class="lg-dot" style="background:#64748b"></span>Avg</span>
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
    {bh_btn_html}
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
    try {{ tg.setHeaderColor("#0b0f17"); tg.setBackgroundColor("#0b0f17"); }} catch(e) {{}}
    if (new URLSearchParams(location.search).get("from") === "dash") {{
      tg.BackButton.show();
      tg.BackButton.onClick(() => history.back());
    }}
  }}
  renderChart(0);
}});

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
function openBH() {{ if (DATA.bhUrl) openExt(DATA.bhUrl); }}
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
  const xAt = i => pts.length === 1 ? (PL + W - PR) / 2 : PL + (i / (pts.length - 1)) * (W - PL - PR);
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
    const idx = Math.round(rel * (pts.length - 1));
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
        fp = int(p.final_payable or 0) or cur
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
