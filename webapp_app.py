# DMRX ALERT | webapp_app.py | v69 · 19 Dec 2026 · 08:42 AM IST
"""DMRX ALERT — Full-Feature Telegram Mini App (/app).

Complete bot control inside Telegram WebView (all user & admin features):
  - Deals / Watchlist: Store tabs, search, Drops/In-Stock/OOS filters, Order Bill receipt,
    Coupons (1-tap copy), Colour switcher, Full Product Insights & Size/Coupon/Price Timeline,
    Interactive Price History Chart, Live Refresh, Buy, Remove
  - Track: Single & Bulk Track (up to 25 links across Ajio, Myntra, Flipkart, Amazon) +
    Bank Card Wallet + Mini-App ON/OFF toggle
  - Alerts: Create/Edit (Target Price, Multi-Size, Interval, New Coupon Alert, Coupon Removed Alert),
    Pause/Resume, Snooze 6h / Unsnooze, Bulk Pause/Resume, Delete, Product Stats
  - Ajio Live Search (Admin): Query + Min/Max Price + Size + Sort + Coupon-Only + 1-tap Quick Track
  - Admin Hub: Live Status, Settings (Quiet Hours, Adaptive Polling, Check Speed, Affiliate tags,
    Loot Channel, Delivery/Platform Fees), ScraperAPI Key Pool (Live Check, Add, Delete,
    Remove Expired Keys — NO Clear All), Proxy Pool, Users (Allow/Block, Daily Limit,
    Per-User Links, Per-User Logs), Global Logs (Filters + .txt Export + Clear) & Logs Analyse

Every API call is verified with Telegram initData HMAC-SHA256; chat_id comes strictly from initData.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl

from database import (
    PriceSnapshot,
    record_user_credits,
    ActivityLog,
    Alert,
    BotSetting,
    BotUser,
    Product,
    SessionLocal,
    UserWatch,
    add_activity_log,
    check_user_credit_limit,
    get_setting_int,
    get_setting_str,
    set_setting,
)
from multi_scraper import detect_platform, extract_all_supported_urls, extract_share_title_hint

logger = logging.getLogger(__name__)
IST = timezone(timedelta(hours=5, minutes=30))

_CTX: dict = {}
_ADD_SEM = threading.BoundedSemaphore(3)
_BUSY: set = set()
_BUSY_LOCK = threading.Lock()
MAX_BODY = 32768
MAX_AGE = 86400


def setup(**ctx):
    """Registers runtime hooks from bot.py without circular imports."""
    _CTX.update(ctx)


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ---------- per-user Web View ON/OFF ----------
def is_webview_on(db, chat_id: int) -> bool:
    row = db.query(BotSetting).filter(BotSetting.key == f"webapp_mode:{chat_id}").first()
    if row is None:
        return True
    return row.value != "0"


def set_webview(db, chat_id: int, on: bool) -> None:
    set_setting(db, f"webapp_mode:{chat_id}", "1" if on else "0")


# ---------- auth ----------
def verify_init_data(init_data: str) -> int:
    """Returns the verified Telegram user id, or raises ApiError."""
    try:
        data = dict(parse_qsl(init_data or "", keep_blank_values=True))
        given = data.pop("hash", "")
        check = "\n".join(f"{k}={data[k]}" for k in sorted(data))
        secret = hmac.new(b"WebAppData", _CTX["token"].encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not given or not hmac.compare_digest(calc.encode(), given.encode()):
            raise ValueError("bad hash")
        if time.time() - int(data.get("auth_date", "0")) > MAX_AGE:
            raise ValueError("expired")
        return int(json.loads(data["user"])["id"])
    except Exception:
        raise ApiError("Session expire ho gaya. App band karke bot se dobara kholo.", 401)


def _require_allowed(db, chat_id: int) -> bool:
    is_adm = bool(_CTX["is_admin"](chat_id))
    if is_adm:
        return True
    user = db.query(BotUser).filter(BotUser.chat_id == chat_id).first()
    if not user or user.status != "allowed":
        raise ApiError("Access abhi approve nahi hua. Bot me /start bhejo.", 403)
    return False


def _require_admin(chat_id: int) -> None:
    if not _CTX["is_admin"](chat_id):
        raise ApiError("Admin only action.", 403)


# ---------- helpers ----------
def _trim_words(text: str, max_len: int) -> str:
    t = re.sub(r"\s+", " ", (text or "")).strip()
    if len(t) <= max_len:
        return t
    cut = t[: max_len - 1].rsplit(" ", 1)[0].rstrip(" ,;:-(")
    return (cut if len(cut) >= max_len // 2 else t[: max_len - 1].rstrip()) + "…"


def _short_prod_name(title: str, max_len: int = 28) -> str:
    t = (title or "").strip()
    if not t:
        return "Product"
    if "—" in t:
        brand, rest = [x.strip() for x in t.split("—", 1)]
        rest_c = re.sub(r"\b(Men|Women|Unisex|Regular Fit|Active Lifestyle|Training|Running)\b", "", rest, flags=re.I)
        rest_c = re.sub(r"\s+", " ", rest_c).strip(" -·,") or rest
        comb = f"{brand} {rest_c}".strip() if brand.lower() not in rest_c.lower() else rest_c
    else:
        comb = re.sub(r"\s+", " ", t).strip()
    return _trim_words(comb, max_len)


def _fmt_ist_rel(dt_val, now_ist: datetime) -> str:
    if not dt_val:
        return "—"
    if dt_val.tzinfo is None:
        dt_val = dt_val.replace(tzinfo=timezone.utc)
    d_ist = dt_val.astimezone(IST)
    hm = d_ist.strftime("%I:%M %p").lstrip("0")
    if d_ist.date() == now_ist.date():
        return f"Today · {hm}"
    return f"{d_ist.strftime('%d %b').lstrip('0')} · {hm}"


def _sizes(p):
    try:
        raw = json.loads(p.sizes_json or "[]")
        out = []
        for s in raw[:30]:
            name = str(s.get("size") or "").strip().replace(":", "")[:14]
            if name:
                out.append({"size": name, "in": bool(s.get("in_stock"))})
        return out, bool(raw) and not any(s.get("in_stock") for s in raw)
    except Exception:
        return [], False


def _deal_score(price: int, mrp: int, avg_p: int, low_p: int, hike: bool, oos: bool) -> int:
    if oos or price <= 0:
        return 0
    if hike:
        return 25
    if low_p > 0 and price <= low_p:
        return 96
    score = 55
    if avg_p > 0:
        score += int(round(max(-25.0, min(35.0, ((avg_p - price) * 100.0 / float(avg_p)) * 1.4))))
    if mrp > price:
        disc = ((mrp - price) * 100.0) / float(mrp)
        score += 12 if disc >= 60 else (7 if disc >= 40 else 0)
    return max(10, min(99, score))


def _calc_coupon_savings(c: dict, price: int) -> tuple:
    """Compute exact rupee savings + status note for a coupon dict given selling price."""
    desc = str(c.get("description") or c.get("label") or "").strip()
    code = str(c.get("code") or "").strip().upper()
    sav = int(c.get("savings") or c.get("discount_amount") or c.get("discount") or 0)
    if c.get("is_free_deliv") or "freedel" in code.lower() or "free delivery" in desc.lower() or "free shipping" in desc.lower():
        return sav, "Free Delivery"
    if sav > 0 and c.get("eligible", True):
        return sav, ""
    if c.get("eligible") is False and int(c.get("min_cart") or 0) > 0:
        return 0, f"Min order ₹{int(c['min_cart']):,}"
    if price <= 0 or not desc:
        return 0, ""

    min_ord = 0
    m_min = re.search(r'(?:min(?:imum)?\s*(?:purchase|order|cart|spend|value)\s*(?:of)?|above|on)\s*(?:rs\.?|₹|inr)?\s*([0-9,]{3,7})', desc, re.I)
    if m_min:
        try:
            min_ord = int(m_min.group(1).replace(",", ""))
        except Exception:
            min_ord = 0
    if min_ord > 0 and price < min_ord:
        return 0, f"Min order ₹{min_ord:,}"

    m_pct = re.search(r'(\d{1,2}(?:\.\d+)?)\s*%', desc)
    if m_pct:
        pct = float(m_pct.group(1))
        calc = int(round(price * pct / 100.0))
        m_cap = re.search(r'(?:up\s*to|upto|max(?:imum)?)\s*(?:rs\.?|₹|inr)?\s*([0-9,]{2,7})', desc, re.I)
        if m_cap:
            try:
                cap = int(m_cap.group(1).replace(",", ""))
                if cap > 0:
                    calc = min(calc, cap)
            except Exception:
                pass
        return max(0, calc), ""

    m_flat = re.search(r'(?:flat|save|get|extra)?\s*(?:rs\.?|₹|inr)\s*([0-9,]{2,7})\s*(?:off|discount)?', desc, re.I)
    if m_flat:
        try:
            flat_v = int(m_flat.group(1).replace(",", ""))
            if 0 < flat_v < price:
                return flat_v, ""
        except Exception:
            pass
    return 0, ""


def _format_coupons_with_savings(raw_cpns, price: int) -> list:
    out = []
    for c in (raw_cpns if isinstance(raw_cpns, list) else [])[:15]:
        if not isinstance(c, dict):
            continue
        code = str(c.get("code") or "").strip()
        if not code:
            continue
        desc = str(c.get("description") or c.get("label") or "")[:110]
        sav, note = _calc_coupon_savings(c, int(price or 0))
        out.append({"code": code, "sav": sav, "note": note, "desc": desc})
    out.sort(key=lambda x: (-int(x["sav"]), 0 if not x["note"] else 1))
    return out[:12]


def _product(p, db, hist_url, buy_url, pf_cache=None, spd_map=None):
    sizes, oos = _sizes(p)
    price = int(p.current_price or 0)
    try:
        raw_cpns = json.loads(p.coupons_json or "[]")
        coupons = _format_coupons_with_savings(raw_cpns, price)
    except Exception:
        raw_cpns, coupons = [], []

    # Exact Order Bill calculation
    bill = {"selling_price": price, "best_coupon_code": p.best_coupon_code or "", "best_coupon_savings": int(getattr(p, "best_coupon_savings", 0) or 0), "delivery_fee": 0, "platform_fee": 0, "final_payable": int(p.final_payable or price)}
    if "plat_fees" in _CTX and "calc_bill" in _CTX:
        try:
            _pk = (getattr(p, "platform", "") or "ajio").lower()
            if pf_cache is not None and _pk in pf_cache:
                d_cfg, free_min, p_cfg = pf_cache[_pk]
            else:
                d_cfg, free_min, p_cfg = _CTX["plat_fees"](db, getattr(p, "platform", ""), getattr(p, "url", ""))
                if pf_cache is not None:
                    pf_cache[_pk] = (d_cfg, free_min, p_cfg)
            bill = _CTX["calc_bill"](price, raw_cpns if isinstance(raw_cpns, list) else [], d_cfg, free_min, p_cfg)
            if getattr(p, "platform", "") == "myntra" and getattr(p, "best_coupon_code", "") and int(getattr(p, "best_coupon_savings", 0) or 0) > 0:
                csav = int(p.best_coupon_savings)
                bill["best_coupon_code"] = str(p.best_coupon_code)
                bill["best_coupon_savings"] = csav
                bill["final_payable"] = max(0, price - csav + bill["delivery_fee"] + bill["platform_fee"])
        except Exception:
            pass

    raw_pay = int(bill.get("final_payable") or p.final_payable or 0)
    pay = raw_pay if (raw_pay >= int(price * 0.25)) else price
    h_u = hist_url(p.id) or ""
    if h_u and "from=" not in h_u:
        h_u = f"{h_u}&from=app" if "?" in h_u else f"{h_u}?from=app"
    try:
        cols_raw = json.loads(p.colors_json or "[]")
        colors = []
        if isinstance(cols_raw, list):
            for c in cols_raw[:10]:
                if isinstance(c, dict) and c.get("url"):
                    colors.append({"name": str(c.get("color") or c.get("name") or "Colour")[:22], "url": str(c.get("url"))})
    except Exception:
        colors = []

    mrp_i = int(p.mrp or 0)
    low_i = int(p.all_time_low or 0)
    avg_i = int(p.avg_price or 0)
    hike_b = bool(getattr(p, "pre_sale_hike", False))
    now_ist = datetime.now(IST)
    chk_dt = getattr(p, "last_checked_at", None)
    checked_at = "Never"
    checked_ago = "Not checked"
    checked_stale = True
    checked_epoch = 0
    if chk_dt:
        if chk_dt.tzinfo is None:
            chk_dt = chk_dt.replace(tzinfo=timezone.utc)
        chk_ist = chk_dt.astimezone(IST)
        checked_epoch = int(chk_ist.timestamp())
        checked_at = chk_ist.strftime("%d %b · %I:%M %p IST").lstrip("0")
        age_s = max(0, int((now_ist - chk_ist).total_seconds()))
        if age_s < 90:
            checked_ago = "Live · just now"
            checked_stale = False
        elif age_s < 900:
            checked_ago = f"Live · {age_s // 60}m ago"
            checked_stale = False
        elif age_s < 3600:
            checked_ago = f"{age_s // 60}m ago"
            checked_stale = True
        elif age_s < 86400:
            checked_ago = f"{age_s // 3600}h {(age_s % 3600) // 60}m ago"
            checked_stale = True
        else:
            checked_ago = f"{age_s // 86400}d ago"
            checked_stale = True
    _u_norm = (p.url or "").split("?")[0].strip().lower()
    _sm_row = (spd_map or {}).get(_u_norm) if _u_norm else None
    return {
        "id": p.id,
        "last_spd": _sm_row[0] if _sm_row else None,
        "last_cr": _sm_row[1] if _sm_row else None,
        "checked_at": checked_at,
        "checked_ago": checked_ago,
        "checked_stale": checked_stale,
        "checked_epoch": checked_epoch,
        "url": p.url or "",
        "sku": p.sku or "",
        "ath": int(getattr(p, "all_time_high", 0) or 0),
        "store": (p.platform or "ajio").lower(),
        "brand": p.brand or "",
        "title": p.title or "Product",
        "color": (p.color or "")[:32],
        "colors": colors,
        "img": p.image_url if (p.image_url or "").startswith("http") else "",
        "images": (lambda raw_j, fb: [u for u in (json.loads(raw_j or "[]") if raw_j else []) if isinstance(u, str) and u.startswith("http")][:12] or ([fb] if (fb or "").startswith("http") else []))(getattr(p, "images_json", "[]"), p.image_url),
        "price": price,
        "mrp": mrp_i,
        "off": int(p.discount_pct or 0),
        "pay": pay,
        "coupon": bill.get("best_coupon_code") or p.best_coupon_code or "",
        "coupon_sav": int(bill.get("best_coupon_savings") or 0),
        "deliv": int(bill.get("delivery_fee") or 0),
        "pfee": int(bill.get("platform_fee") or 0),
        "coupons": _format_coupons_with_savings(bill.get("evaluated_coupons"), price) if bill.get("evaluated_coupons") else coupons,
        "low": low_i,
        "avg": avg_i,
        "score": _deal_score(price, mrp_i, avg_i, low_i, hike_b, oos),
        "hike": hike_b,
        "oos": oos,
        "sizes": sizes,
        "hist": h_u,
        "buy": buy_url(p.url, p.platform or "ajio"),
    }


def _alert(a):
    now = datetime.now(timezone.utc)
    snz = getattr(a, "snoozed_until", None)
    if snz and snz.tzinfo is None:
        snz = snz.replace(tzinfo=timezone.utc)
    snoozed = bool(snz and snz > now)
    return {
        "id": a.id,
        "pid": a.product_id,
        "target": int(a.target_price or 0),
        "size": a.target_size or "ALL",
        "mins": int(a.check_interval_min or 5),
        "active": bool(a.is_active),
        "snoozed": snoozed,
        "cpn_new": bool(getattr(a, "coupon_alert", False)),
        "cpn_rem": bool(getattr(a, "coupon_remove_alert", False)),
    }


def _serialize_log_row(lg, u_map=None) -> dict:
    ts = lg.created_at
    if ts and ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    rcid = getattr(lg, "chat_id", None)
    return {
        "t": ts.astimezone(IST).strftime("%d %b · %I:%M %p").lstrip("0") if ts else "",
        "ev": lg.event_type or "INFO",
        "st": lg.status or "OK",
        "title": _short_prod_name(lg.product_title or "", 44) if lg.product_title else "",
        "det": (lg.details or "")[:140],
        "cr": int(lg.credits_used or 0),
        "user": (u_map or {}).get(rcid, "") if rcid else "",
        "url": lg.site_url or "",
    }


def _compute_accurate_log_stats(db, rows=None) -> dict:
    """Accurate Logs Analytics matching bot.py (exact health %, real product spenders, <1% stores)."""
    stat_logs = rows if rows is not None else db.query(ActivityLog).order_by(ActivityLog.id.desc()).limit(2000).all()
    ok_n, err_n, cr_sum = 0, 0, 0
    auto_n, auto_cr, track_n, track_cr, search_n, search_cr, ref_n, ref_cr, alert_n, other_n, other_cr = 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0
    prod_chk_cr, prod_chk_cnt = 0, 0
    store_map: dict = {}
    prod_map: dict = {}
    recent_errs: list = []

    CHECK_TYPES = {"AUTO_CHECK", "CHECK_ALL", "TRACK", "EXP_TRACK", "REFRESH", "COLOR_SWITCH", "EXP_SEARCH", "GRAPH", "ERROR"}
    PROD_CHECK_TYPES = {"AUTO_CHECK", "CHECK_ALL", "TRACK", "EXP_TRACK", "REFRESH", "COLOR_SWITCH"}

    for sl in stat_logs:
        st_u = (sl.status or "").upper()
        et_u = (sl.event_type or "").upper()
        cr_i = int(sl.credits_used or 0)
        cr_sum += cr_i
        if cr_i > 0 and et_u in PROD_CHECK_TYPES:
            prod_chk_cr += cr_i
            prod_chk_cnt += 1

        is_e = st_u in ("ERR", "ERROR", "FAIL") or et_u == "ERROR"
        if is_e:
            err_n += 1
            if len(recent_errs) < 5:
                raw_pt = (sl.product_title or "").strip()
                pc = detect_platform(sl.site_url or "") or "store"
                subj = f"{pc.title()} ({raw_pt})" if (raw_pt and " " not in raw_pt and len(raw_pt) <= 14) else (_short_prod_name(raw_pt, 24) if raw_pt else f"{pc.title()} link")
                recent_errs.append(f"{subj}: {_trim_words(sl.details or 'Failed', 90)}")
        else:
            ok_n += 1

        if et_u in ("AUTO_CHECK", "CHECK_ALL"):
            auto_n += 1; auto_cr += cr_i
        elif et_u in ("TRACK", "EXP_TRACK", "COLOR_SWITCH"):
            track_n += 1; track_cr += cr_i
        elif et_u == "EXP_SEARCH":
            search_n += 1; search_cr += cr_i
        elif et_u == "REFRESH":
            ref_n += 1; ref_cr += cr_i
        elif et_u in ("ALERT_HIT", "PRICE_DROP", "RESTOCK") or (st_u == "ALERT" and et_u != "ALERT_SAVE"):
            alert_n += 1
        else:
            other_n += 1; other_cr += cr_i

        su = (sl.site_url or "").lower()
        if su and et_u in CHECK_TYPES:
            pk = "Ajio" if ("ajio" in su or "ajiio" in su) else ("Myntra" if "myntra" in su else ("Flipkart" if ("flipkart" in su or "fkrt" in su) else ("Amazon" if ("amazon" in su or "amzn" in su) else "Other")))
            sm = store_map.setdefault(pk, [0, 0, 0])
            sm[0] += 1; sm[1] += cr_i
            if is_e:
                sm[2] += 1

        if cr_i > 0:
            raw_t = (sl.product_title or "").strip()
            if et_u == "EXP_SEARCH":
                q_part = re.sub(r"^Ajio Search:\s*", "", raw_t, flags=re.I).strip()
                key_p = f"SEARCH::{q_part.lower()[:30]}"
                lbl_p = f"🔍 Ajio Search ({_trim_words(q_part, 16)})" if q_part else "🔍 Ajio Search"
            else:
                clean_u = (sl.site_url or "").split("?")[0].strip().lower()
                key_p = clean_u or raw_t.lower()[:50] or et_u
                lbl_p = _short_prod_name(raw_t, 26) if raw_t else "Product"
            pm_i = prod_map.get(key_p)
            if pm_i is None:
                prod_map[key_p] = [lbl_p, 1, cr_i]
            else:
                pm_i[1] += 1; pm_i[2] += cr_i

    tot_n = len(stat_logs)
    if tot_n == 0:
        ok_pct_str, bar_pct = "100%", 100
    else:
        raw_ok = (ok_n * 100.0) / tot_n
        if err_n > 0 and raw_ok >= 99.95:
            ok_pct_str, bar_pct = "99.9%", 95
        elif err_n > 0 and raw_ok >= 99.0:
            ok_pct_str, bar_pct = f"{raw_ok:.1f}%", 95
        else:
            ok_pct_str, bar_pct = f"{int(round(raw_ok))}%", int(round(raw_ok))

    tot_store_cr = sum(v[1] for v in store_map.values()) or 1
    active_sc = len(store_map)
    top_stores = []
    for k, v in sorted(store_map.items(), key=lambda kv: (kv[1][1], kv[1][0]), reverse=True)[:4]:
        raw_sh = (v[1] * 100.0 / tot_store_cr) if cr_sum > 0 else 0.0
        sh_str = "<1%" if (0 < raw_sh < 1.0) else ("99.9%" if (active_sc > 1 and raw_sh >= 99.5) else f"{int(round(raw_sh))}%")
        top_stores.append({"name": k, "checks": v[0], "cr": v[1], "err": v[2], "pct": sh_str})

    top_spenders = []
    for lbl, cnt, crv in sorted(prod_map.values(), key=lambda x: (x[2], x[1]), reverse=True)[:5]:
        raw_ps = (crv * 100.0 / cr_sum) if cr_sum > 0 else 0.0
        ps_str = "<1%" if (0 < raw_ps < 1.0) else f"{int(round(raw_ps))}%"
        top_spenders.append({"name": lbl, "checks": cnt, "cr": crv, "pct": ps_str})

    return {
        "total": tot_n,
        "ok": ok_n,
        "err": err_n,
        "ok_pct_str": ok_pct_str,
        "bar_pct": bar_pct,
        "credits": cr_sum,
        "avg_cr": round(prod_chk_cr / prod_chk_cnt, 1) if prod_chk_cnt > 0 else 0.0,
        "work": {
            "auto": [auto_n, auto_cr],
            "track": [track_n, track_cr],
            "search": [search_n, search_cr],
            "refresh": [ref_n, ref_cr],
            "alerts": alert_n,
            "other": [other_n, other_cr],
        },
        "stores": top_stores,
        "spenders": top_spenders,
        "errors": recent_errs,
    }



def _query_filtered_logs(db, params: dict, chat_id: int, is_adm: bool) -> dict:
    """Date-filtered, searchable, paginated Activity Logs + Logs Analyse for that exact date range."""
    rng = str(params.get("range") or "today").strip().lower()
    custom_date = str(params.get("date") or "").strip()
    flt = str(params.get("filter") or "all").strip().lower()
    q_kw = str(params.get("q") or "").strip().lower()
    uid_raw = params.get("uid")
    page = max(1, int(params.get("page") or 1))
    per_page = max(20, min(500, int(params.get('per_page') or 200)))

    now_ist = datetime.now(IST)
    today_start = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
    start_utc = None
    end_utc = None
    label = "All-Time"

    if custom_date and re.match(r"^\d{4}-\d{2}-\d{2}$", custom_date):
        try:
            d_dt = datetime.strptime(custom_date, "%Y-%m-%d").replace(tzinfo=IST)
            start_utc = d_dt.astimezone(timezone.utc).replace(tzinfo=None)
            end_utc = (d_dt + timedelta(days=1)).astimezone(timezone.utc).replace(tzinfo=None)
            rng = "date"
            label = d_dt.strftime("%d %b %Y")
        except Exception:
            pass
    elif rng == "today":
        start_utc = today_start.astimezone(timezone.utc).replace(tzinfo=None)
        label = "Today"
    elif rng == "yesterday":
        y_start = today_start - timedelta(days=1)
        start_utc = y_start.astimezone(timezone.utc).replace(tzinfo=None)
        end_utc = today_start.astimezone(timezone.utc).replace(tzinfo=None)
        label = "Yesterday"
    elif rng == "7d":
        start_utc = (today_start - timedelta(days=6)).astimezone(timezone.utc).replace(tzinfo=None)
        label = "Last 7 Days"
    elif rng == "30d":
        start_utc = (today_start - timedelta(days=29)).astimezone(timezone.utc).replace(tzinfo=None)
        label = "Last 30 Days"

    q = db.query(ActivityLog)
    if start_utc is not None:
        q = q.filter(ActivityLog.created_at >= start_utc)
    if end_utc is not None:
        q = q.filter(ActivityLog.created_at < end_utc)
    if not is_adm:
        q = q.filter(ActivityLog.chat_id == chat_id)
    elif uid_raw not in (None, "", "0", 0):
        try:
            q = q.filter(ActivityLog.chat_id == int(uid_raw))
        except Exception:
            pass

    all_rows = q.order_by(ActivityLog.id.desc()).limit(3000).all()
    stats = _compute_accurate_log_stats(db, rows=all_rows)

    filtered = []
    for r in all_rows:
        et = (r.event_type or "").upper()
        st = (r.status or "").upper()
        if flt == "alerts" and not ("ALERT" in et or et in ("NOTIFY", "COUPON_ALERT", "PRICE_DROP", "RESTOCK") or st == "ALERT"):
            continue
        if flt == "errors" and not (st in ("ERR", "ERROR", "FAIL") or et == "ERROR"):
            continue
        if flt == "auto" and et not in ("AUTO_CHECK", "CHECK_ALL", "MONITOR", "CRON", "PRICE_CHECK"):
            continue
        if flt == "manual" and et in ("AUTO_CHECK", "CHECK_ALL", "MONITOR", "CRON", "PRICE_CHECK"):
            continue
        if q_kw:
            blob = f"{r.product_title or ''} {r.details or ''} {r.event_type or ''} {r.site_url or ''}".lower()
            if q_kw not in blob:
                continue
        filtered.append(r)

    u_map = {u.chat_id: (u.full_name or u.username or str(u.chat_id)) for u in db.query(BotUser).all()}
    total = len(filtered)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    chunk = filtered[(page - 1) * per_page : page * per_page]
    return {
        "logs": [_serialize_log_row(r, u_map) for r in chunk],
        "total": total,
        "page": page,
        "pages": pages,
        "range": rng,
        "date": custom_date,
        "label": label,
        "stats": stats,
    }

def _admin_payload(db) -> dict:
    keys = _CTX["get_keys"](db) if "get_keys" in _CTX else []
    mask_fn = _CTX.get("mask_key") or (lambda k: k[:5] + "•••" + k[-4:] if len(k) > 9 else k)
    rem_map = _CTX.get("key_rem") or {}
    exp_map = _CTX.get("key_exp") or {}
    key_rows = []
    total_rem = 0
    for idx, k in enumerate(keys):
        rv = rem_map.get(k)
        if isinstance(rv, int) and rv > 0:
            total_rem += rv
        key_rows.append({"idx": idx, "masked": mask_fn(k), "rem": rv, "exp": exp_map.get(k, "")})

    proxies = _CTX["get_proxies"](db) if "get_proxies" in _CTX else []
    from sqlalchemy import func as _sa_func
    users = db.query(BotUser).order_by(BotUser.created_at.desc()).limit(50).all()
    today = _CTX["ist_today"]()
    _u_ids = [u.chat_id for u in users]
    _w_cnt_map = dict(db.query(UserWatch.chat_id, _sa_func.count(UserWatch.id)).filter(UserWatch.chat_id.in_(_u_ids)).group_by(UserWatch.chat_id).all()) if _u_ids else {}
    _a_cnt_map = dict(db.query(Alert.chat_id, _sa_func.count(Alert.id)).filter(Alert.chat_id.in_(_u_ids), Alert.is_active == True).group_by(Alert.chat_id).all()) if _u_ids else {}
    u_map = {}
    user_rows = []
    for u in users:
        u_map[u.chat_id] = f"@{u.username}" if u.username else (u.full_name or str(u.chat_id))[:16]
        cr_t = int(u.credits_used_today or 0) if u.credits_reset_date == today else 0
        user_rows.append({
            "cid": u.chat_id,
            "name": (u.full_name or u.username or str(u.chat_id))[:24],
            "uname": u.username or "",
            "status": u.status or "pending",
            "cr_today": cr_t,
            "cr_total": int(u.credits_used_total or 0),
            "lim": int(getattr(u, "daily_credit_limit", 0) or 0),
            "links": int(_w_cnt_map.get(u.chat_id, 0)),
            "alerts": int(_a_cnt_map.get(u.chat_id, 0)),
        })

    _stat_logs = db.query(ActivityLog).order_by(ActivityLog.id.desc()).limit(1000).all()
    log_rows = [_serialize_log_row(lg, u_map=u_map) for lg in _stat_logs[:60]]

    return {
        "quiet": get_setting_str(db, "quiet_hours_enabled", "0") == "1",
        "aff": get_setting_str(db, "aff_enabled", "0") == "1",
        "loot": get_setting_str(db, "loot_enabled", "0") == "1",
        "adaptive": get_setting_str(db, "adaptive_polling", "1") == "1",
        "interval": max(1, get_setting_int(db, "check_interval_minutes", 5)),
        "config": {
            "aff_amazon_tag": get_setting_str(db, "aff_amazon_tag", ""),
            "aff_flipkart_id": get_setting_str(db, "aff_flipkart_id", ""),
            "aff_custom_tpl": get_setting_str(db, "aff_custom_tpl", ""),
            "loot_channel_id": get_setting_str(db, "loot_channel_id", ""),
            "loot_min_discount": get_setting_int(db, "loot_min_discount", 60),
            "fee_delivery": get_setting_int(db, "delivery_fee", 99),
            "fee_free_min": get_setting_int(db, "free_delivery_min", 799),
            "fee_platform": get_setting_int(db, "platform_fee", 23),
        },
        "keys": key_rows,
        "pool_rem": total_rem,
        "proxies_count": len(proxies),
        "proxies": [str(px) for px in proxies[:30]],
        "users": user_rows,
        "logs": log_rows,
        "log_stats": _compute_accurate_log_stats(db, rows=_stat_logs),
        "live": {
            "total_products": db.query(Product).count(),
            "active_alerts": db.query(Alert).filter(Alert.is_active == True).count(),
            "total_users": len(users),
        },
    }


def _get_wallet_cards(db, chat_id: int) -> list:
    raw = get_setting_str(db, f"wallet_cards:{chat_id}", "[]")
    try:
        arr = json.loads(raw or "[]")
        return [str(x) for x in arr if str(x)] if isinstance(arr, list) else []
    except Exception:
        return []


# ---------- actions ----------
def _data(db, chat_id: int, is_adm: bool) -> dict:
    rows = (
        db.query(Product)
        .join(UserWatch, UserWatch.product_id == Product.id)
        .filter(UserWatch.chat_id == chat_id)
        .order_by(UserWatch.id.desc())
        .limit(150)
        .all()
    )
    alerts = db.query(Alert).filter(Alert.chat_id == chat_id).order_by(Alert.is_active.desc(), Alert.id.desc()).limit(300).all()
    known = {p.id for p in rows}
    extra_ids = {a.product_id for a in alerts} - known
    if extra_ids:
        rows += db.query(Product).filter(Product.id.in_(extra_ids)).all()
    _, used_t, lim_t = check_user_credit_limit(db, chat_id, is_adm, _CTX["ist_today"]())
    _pf_cache = {}
    _spd_map = {}
    try:
        _recent_chk = (
            db.query(ActivityLog.site_url, ActivityLog.details, ActivityLog.credits_used)
            .filter(ActivityLog.event_type.in_(("TRACK", "REFRESH", "AUTO_CHECK", "COLOR_SWITCH", "EXP_TRACK")))
            .order_by(ActivityLog.id.desc())
            .limit(180)
            .all()
        )
        for _su, _sd, _scr in _recent_chk:
            _uk = (_su or "").split("?")[0].strip().lower()
            if not _uk or _uk in _spd_map:
                continue
            _ms = re.search(r"\((\d+(?:\.\d+)?)s\)", _sd or "")
            if _ms:
                _spd_map[_uk] = (float(_ms.group(1)), int(_scr or 0))
    except Exception:
        pass
    out = {
        "products": [_product(p, db, _CTX["hist_url"], lambda u, pl: _CTX["wrap_url"](u, pl, db), pf_cache=_pf_cache, spd_map=_spd_map) for p in rows],
        "watched": list(known),
        "alerts": [_alert(a) for a in alerts],
        "webview": is_webview_on(db, chat_id),
        "is_admin": is_adm,
        "credits": {"used": used_t, "limit": lim_t},
        "wallet": _get_wallet_cards(db, chat_id),
    }
    if is_adm:
        out["admin"] = _admin_payload(db)
    return out


def _int(body: dict, key: str, low: int, high: int, default=None) -> int:
    value = body.get(key, default)
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise ApiError(f"{key} galat hai.")
    if not low <= value <= high:
        raise ApiError(f"{key} {low} se {high} ke beech hona chahiye.")
    return value


def _clean_size(value) -> str:
    return str(value or "ALL").strip().replace(":", "")[:24] or "ALL"


async def _scrape(url: str, chat_id: int, hint: str, trigger: str = "TRACK", product_id=None) -> int:
    db = SessionLocal()
    try:
        allowed, used, limit = check_user_credit_limit(db, chat_id, _CTX["is_admin"](chat_id), _CTX["ist_today"]())
        if not allowed:
            raise ApiError(f"Aaj ki credit limit khatam ({used}/{limit}).", 429)
        p = await _CTX["scrape"](db, url, chat_id=chat_id, trigger=trigger, title_hint=hint, product_id=product_id)
        return p.id
    finally:
        db.close()


def _run_coro(coro, timeout: int = 90):
    loop = _CTX.get("loop")
    if loop is None:
        raise ApiError("Bot abhi start ho raha hai, 10 sec baad try karo.", 503)
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    try:
        return fut.result(timeout=timeout)
    except ApiError:
        raise
    except TimeoutError:
        fut.cancel()
        raise ApiError("Server slow response de raha hai — 2 sec baad retry karo.", 504)
    except Exception as exc:
        fut.cancel()
        logger.warning("Mini App async call failed: %s", exc)
        err_msg = str(exc).strip() or type(exc).__name__
        raise ApiError(f"Action fail ho gaya: {err_msg[:90]}", 502)


def _run_bg_scrape(chat_id: int, url: str, hint: str = "", trigger: str = "TRACK", product_id=None) -> dict:
    with _BUSY_LOCK:
        if chat_id in _BUSY:
            raise ApiError("Pehla request abhi chal raha hai.", 429)
        _BUSY.add(chat_id)
    try:
        if not _ADD_SEM.acquire(timeout=5):
            raise ApiError("Server busy hai, thodi der me try karo.", 503)
        try:
            _t0_sc = time.monotonic()
            pid = _run_coro(_scrape(url, chat_id, hint, trigger=trigger, product_id=product_id), timeout=100)
            elapsed_s = round(time.monotonic() - _t0_sc, 1)
            prod_out = None
            last_cr = None
            try:
                _db_s = SessionLocal()
                try:
                    _p_obj = _db_s.query(Product).filter(Product.id == pid).first()
                    if _p_obj:
                        _lg_last = (
                            _db_s.query(ActivityLog.credits_used)
                            .filter(ActivityLog.chat_id == chat_id)
                            .order_by(ActivityLog.id.desc())
                            .first()
                        )
                        if _lg_last:
                            last_cr = int(_lg_last[0] or 0)
                        _u_k = (_p_obj.url or "").split("?")[0].strip().lower()
                        prod_out = _product(
                            _p_obj,
                            _db_s,
                            _CTX["hist_url"],
                            lambda u, pl: _CTX["wrap_url"](u, pl, _db_s),
                            spd_map={_u_k: (elapsed_s, last_cr)} if _u_k else None,
                        )
                finally:
                    _db_s.close()
            except Exception:
                pass
            return {"pid": pid, "elapsed_s": elapsed_s, "credits_used": last_cr, "product": prod_out}
        finally:
            _ADD_SEM.release()
    finally:
        with _BUSY_LOCK:
            _BUSY.discard(chat_id)


def _extract_art_codes(text: str) -> list:
    """Extracts Ajio/Reliance tag ART codes (e.g. 443118128009, 443118128_stone, art:443118128009)."""
    raw = re.findall(r"(?:ART\s*[:#-]?\s*)?\b([4-7]\d{8}(?:\d{3})?(?:_[a-zA-Z0-9]+)?)\b", text or "", flags=re.I)
    out = []
    for c in raw:
        cl = c.strip()
        if cl and cl.lower() not in [x.lower() for x in out]:
            out.append(cl)
    return out[:12]


def _resolve_art_to_url(code: str) -> str:
    """Resolves a 9-12 digit Ajio ART code to its Ajio PDP URL using search_ajio_products (12-digit + base9 fallback)."""
    code = re.sub(r"^art:", "", (code or "").strip(), flags=re.I).strip()
    if not code:
        return ""
    if "_" in code:
        return f"https://www.ajio.com/p/{code.lower()}"
    s_fn = _CTX.get("ajio_search")
    if not s_fn:
        return ""
    db = SessionLocal()
    try:
        keys_now = _CTX["get_keys"](db)
        px_now = _CTX["get_proxies"](db)
    finally:
        db.close()
    base9 = code[:9]
    q_list = [code, base9] if len(code) > 9 else [code]
    for aq in q_list:
        try:
            sr = _run_coro(
                s_fn(query=aq, page_size=15, scraperapi_keys=keys_now, proxies=px_now, max_pages=1),
                timeout=30,
            ) or {}
            items = sr.get("items") or []
            for it in items:
                iu = str(it.get("url") or "")
                if base9 in iu and "/p/" in iu:
                    return iu
            if items and str(items[0].get("url") or "").startswith("http"):
                return str(items[0]["url"])
        except Exception:
            continue
    return ""


def _add(chat_id: int, body: dict) -> dict:
    text = str(body.get("text") or body.get("url") or "")[:2000]
    urls = extract_all_supported_urls(text)
    if not urls:
        arts = _extract_art_codes(text)
        if arts:
            resolved = _resolve_art_to_url(arts[0])
            if resolved:
                urls = [resolved]
            else:
                raise ApiError(f"ART {arts[0]} Ajio par resolve nahi hua — 10s baad retry karo.")
    if not urls:
        raise ApiError("Valid Ajio / Myntra / Flipkart / Amazon link ya Ajio ART No. nahi mila.")
    return _run_bg_scrape(chat_id, urls[0], hint=extract_share_title_hint(text), trigger="TRACK")


def _own_alert(db, chat_id: int, body: dict):
    al = db.query(Alert).filter(Alert.id == _int(body, "id", 1, 2**31), Alert.chat_id == chat_id).first()
    if not al:
        raise ApiError("Alert nahi mila.", 404)
    return al


def _build_product_analytics_json(db, pid: int, alert_id: int = 0, scope: str = "auto") -> dict:
    fn = _CTX.get("collect_analytics")
    if not fn:
        raise ApiError("Analytics engine unavailable.", 503)
    d = fn(db, pid, alert_id=alert_id, scope=scope)
    if not d:
        raise ApiError("Product nahi mila.", 404)
    _dur = d["_exact_dur"]
    now_ist = d["now_ist"]

    all_sz = list(dict.fromkeys(
        list(d["target_sizes_set"])
        + list(d["sz_restocks"].keys())
        + list(d["sz_removals"].keys())
        + list(d["sz_intervals"].keys())
        + list(d["cur_live_sizes"])
    ))
    all_sz.sort(key=lambda s: (
        0 if s.upper() in d["target_sizes_set"] else 1,
        0 if d["sz_live"].get(s, False) else 1,
        -d["sz_restocks"].get(s, 0),
        -d["sz_removals"].get(s, 0),
        -d["sz_total_sec"].get(s, 0.0),
        s,
    ))

    sz_cards = []
    for s in all_sz[:12]:
        wins = d["sz_intervals"].get(s) or []
        is_live_s = bool(d["sz_live"].get(s, False))
        cur_status = f"Live ({_dur(wins[-1]['dur'])})" if (is_live_s and wins) else ("Live" if is_live_s else (f"OOS ({_dur(max(0.0, (d['tail_end_dt'] - wins[-1]['end']).total_seconds()))})" if wins else "OOS"))
        sz_cards.append({
            "size": s,
            "target": s.upper() in d["target_sizes_set"],
            "live": is_live_s,
            "status": cur_status,
            "in_cnt": d["sz_restocks"].get(s, 0),
            "out_cnt": d["sz_removals"].get(s, 0),
            "total": _dur(d["sz_total_sec"].get(s, 0.0)),
            "wins": [
                {
                    "start": _fmt_ist_rel(w["start"], now_ist) + (" (start)" if w.get("is_initial") else ""),
                    "end": "Now" if w.get("is_live") else _fmt_ist_rel(w["end"], now_ist),
                    "dur": _dur(w.get("dur", 0.0)),
                    "live": bool(w.get("is_live")),
                }
                for w in reversed(wins[-6:])
            ],
        })

    events = []
    for ev in reversed(d["size_events"][-30:]):
        if ev["type"] == "IN":
            events.append({
                "type": "IN",
                "size": ev["size"],
                "time": _fmt_ist_rel(ev["time"], now_ist),
                "end": "Now" if ev.get("is_live") else _fmt_ist_rel(ev.get("end"), now_ist),
                "dur": _dur(ev.get("dur", 0.0)),
                "live": bool(ev.get("is_live")),
            })
        else:
            events.append({
                "type": "OUT",
                "size": ev["size"],
                "time": _fmt_ist_rel(ev["time"], now_ist),
                "dur": _dur(ev.get("stayed_sec", 0.0)),
            })

    coupons = []
    for idx_c, cr in enumerate(d["cpn_runs"]):
        is_lat = idx_c == len(d["cpn_runs"]) - 1
        r_code, r_sav, r_sp, r_fp, r_st, r_en = cr
        coupons.append({
            "code": r_code or "No Coupon",
            "has_code": bool(r_code),
            "sav": r_sav,
            "pay": r_fp or r_sp,
            "start": _fmt_ist_rel(r_st, now_ist),
            "end": "Now" if is_lat else _fmt_ist_rel(r_en, now_ist),
            "dur": _dur(max(0.0, (r_en - r_st).total_seconds())),
            "active": is_lat,
        })
    coupons.reverse()

    prices = []
    for idx_p, pr in enumerate(d["price_runs"]):
        is_lat = idx_p == len(d["price_runs"]) - 1
        rp, r_st, r_en, prev_rp = pr
        diff = (rp - prev_rp) if prev_rp is not None else 0
        prices.append({
            "price": rp,
            "diff": diff,
            "initial": prev_rp is None,
            "start": _fmt_ist_rel(r_st, now_ist),
            "end": "Now" if is_lat else _fmt_ist_rel(r_en, now_ist),
            "dur": _dur(max(0.0, (r_en - r_st).total_seconds())),
        })
    prices.reverse()

    return {
        "name": d["pname"],
        "scope": d["scope_badge"],
        "started": d["started_str"],
        "last_check": d["last_chk_str"],
        "tracked": _dur(d["tracked_sec"]),
        "checks": d["total_checks"],
        "credits": d["total_credits"],
        "oos_ignored": d["oos_snap_cnt"],
        "cur_p": d["cur_p"],
        "min_p": d["min_p"],
        "max_p": d["max_p"],
        "live_sizes": d["cur_live_sizes"],
        "oos_sizes": d["cur_oos_sizes"],
        "sizes": sz_cards,
        "events": events,
        "coupons": coupons[:20],
        "prices": prices[:20],
    }



# ---------- AUTO-QA DIAGNOSTIC RING BUFFER (v40) ----------
from collections import deque as _diag_deque
_DIAG_LOCK = threading.Lock()
_DIAG_EVENTS = _diag_deque(maxlen=200)


def record_diag_event(kind: str, name: str, ms: int = 0, status: int = 0, detail: str = "") -> None:
    try:
        clean_d = re.sub(r"(?:AQ\.[0-9A-Za-z._-]{15,}|AIza[0-9A-Za-z_-]{15,}|api_key=[^&\s]+|bot[0-9]+:[A-Za-z0-9_-]+)", "[REDACTED]", str(detail or ""))[:260]
        ev = {
            "ts": datetime.now(IST).strftime("%d %b %H:%M:%S") if "IST" in globals() else datetime.utcnow().strftime("%H:%M:%S"),
            "kind": str(kind or "INFO")[:24],
            "name": str(name or "")[:64],
            "ms": int(ms or 0),
            "status": int(status or 0),
            "detail": clean_d,
        }
        with _DIAG_LOCK:
            _DIAG_EVENTS.append(ev)
    except Exception:
        pass


def get_diag_snapshot(limit: int = 60) -> list:
    with _DIAG_LOCK:
        items = list(_DIAG_EVENTS)
    return items[-max(1, min(200, int(limit or 60))):]


def handle_api(method: str, name: str, body: dict, init_data: str):
    """Returns (status, dict)."""
    _t_api = time.monotonic()
    _api_uid = 0
    _api_st = 200
    try:
        chat_id = verify_init_data(init_data)
        _api_uid = chat_id
        db = SessionLocal()
        try:
            is_adm = _require_allowed(db, chat_id)
            if method == "GET" and name == "data":
                return 200, _data(db, chat_id, is_adm)
            if method == "GET" and name == "logs":
                return 200, _query_filtered_logs(db, body or {}, chat_id, is_adm)
            if method == "GET" and name == "admin/ocr_stats":
                _require_admin(chat_id)
                import os as _os
                _ok = str(get_setting_str(db, "ocrspace_api_key", "") or _os.getenv("OCRSPACE_API_KEY", "") or "").strip()
                _evs = get_diag_snapshot(80)
                return 200, {
                    "configured": bool(_ok),
                    "masked": (_ok[:4] + "•••" + _ok[-4:]) if len(_ok) >= 10 else ("Custom" if _ok else "helloworld (demo)"),
                    "engine": "OCR.Space Engine 2 → 1",
                    "quota": "25,000 / month (free)",
                    "js_errors": sum(1 for e in _evs if str(e.get("kind", "")).startswith("JS_")),
                    "api_errors": sum(1 for e in _evs if e.get("kind") == "API_ERR"),
                    "slow_apis": sum(1 for e in _evs if e.get("kind") == "SLOW_API"),
                    "events": _evs[-25:],
                }
            if method == "POST" and name == "admin/ocr_key":
                _require_admin(chat_id)
                _nk = str((body or {}).get("key") or "").strip()
                if not _nk:
                    set_setting(db, "ocrspace_api_key", "")
                    return 200, {"ok": True, "cleared": True}
                if len(_nk) < 6:
                    raise ApiError("Invalid OCR key format", 400)
                set_setting(db, "ocrspace_api_key", _nk)
                return 200, {"ok": True}
            if method == "POST" and name == "admin/diag/run":
                _require_admin(chat_id)
                import httpx as _hx
                _t_db = time.monotonic()
                from sqlalchemy import text as _sa_t
                db.execute(_sa_t("SELECT 1"))
                _db_ms = int((time.monotonic() - _t_db) * 1000)
                _evs = get_diag_snapshot(60)
                _js_e = [e for e in _evs if str(e.get("kind", "")).startswith("JS_")]
                _api_e = [e for e in _evs if e.get("kind") == "API_ERR"]
                _slow_e = [e for e in _evs if e.get("kind") == "SLOW_API"]
                _ai_summary = ""
                _raw_lines = [
                    f"=== DMRX AUTO-QA REPORT ===",
                    f"DB Ping: {_db_ms}ms | JS Errors: {len(_js_e)} | API Errors: {len(_api_e)} | Slow APIs (>=3s): {len(_slow_e)}",
                ]
                for _e in _evs[-15:]:
                    _raw_lines.append(f"[{_e.get('ts')}] [{_e.get('kind')}] {_e.get('name')} ({_e.get('ms')}ms) {_e.get('detail')}")
                return 200, {
                    "db_ping_ms": _db_ms,
                    "js_errors": len(_js_e),
                    "api_errors": len(_api_e),
                    "slow_apis": len(_slow_e),
                    "ai_summary": _ai_summary,
                    "events": _evs[-20:],
                    "raw_text": "\n".join(_raw_lines),
                }
            if method == "GET" and name == "diag/events":
                _require_admin(chat_id)
                return 200, {"events": get_diag_snapshot(80)}
            if method == "POST" and name == "client_diag":
                record_diag_event(
                    str((body or {}).get("kind") or "JS_ERR"),
                    str((body or {}).get("name") or "ui"),
                    int((body or {}).get("ms") or 0),
                    int((body or {}).get("status") or 0),
                    str((body or {}).get("detail") or ""),
                )
                return 200, {"ok": True}

            if method != "POST":
                raise ApiError("Not found", 404)

            if name == "wallet":
                allowed_cards = {"hdfc", "icici", "sbi", "axis"}
                cards = [str(c).lower() for c in (body.get("cards") or []) if str(c).lower() in allowed_cards]
                set_setting(db, f"wallet_cards:{chat_id}", json.dumps(list(dict.fromkeys(cards))))
                return 200, {"ok": True}
            if name == "links":
                _raw_lt = str(body.get("text") or "")[:8000]
                _found_l = extract_all_supported_urls(_raw_lt)
                if not _found_l:
                    _found_l = [f"art:{c}" for c in _extract_art_codes(_raw_lt)]
                return 200, {"links": _found_l}
            if name == "add":
                db.close()
                return 200, _add(chat_id, body)
            if name == "logs/query":
                return 200, _query_filtered_logs(db, body or {}, chat_id, is_adm)
            if name == "product/history":
                pid = _int(body, "pid", 1, 2**31)
                prod = db.query(Product).filter(Product.id == pid).first()
                if not prod:
                    raise ApiError("Product nahi mila.", 404)
                if not is_adm:
                    w = db.query(UserWatch).filter(UserWatch.chat_id == chat_id, UserWatch.product_id == pid).first()
                    al = db.query(Alert).filter(Alert.chat_id == chat_id, Alert.product_id == pid).first()
                    if not w and not al:
                        raise ApiError("Product nahi mila.", 404)
                h_fn = _CTX.get("history_json")
                if h_fn:
                    try:
                        res = h_fn(db, pid, force=bool(body.get("force", False)), chat_id=chat_id) or {}
                    except TypeError:
                        res = h_fn(db, pid, force=bool(body.get("force", False))) or {}
                else:
                    snaps = db.query(PriceSnapshot).filter(PriceSnapshot.product_id == pid).order_by(PriceSnapshot.recorded_at.asc()).limit(400).all()
                    pts = []
                    for s in snaps:
                        if int(s.selling_price or 0) <= 0:
                            continue
                        dt = s.recorded_at
                        if dt and dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        pts.append({"t": int(dt.timestamp() * 1000) if dt else 0, "sp": int(s.selling_price or 0), "fp": int(s.final_payable or s.selling_price or 0), "sz": 1})
                    sps = [pt["sp"] for pt in pts]
                    res = {
                        "points": pts,
                        "atl": min(sps) if sps else int(prod.current_price or 0),
                        "ath": max(sps) if sps else int(prod.current_price or 0),
                        "avg": int(round(sum(sps) / len(sps))) if sps else int(prod.current_price or 0),
                        "compare": [],
                        "elapsed_s": 0.1,
                    }
                res["cur"] = int(prod.current_price or 0)
                return 200, res
            if name == "product/refresh":
                pid = _int(body, "pid", 1, 2**31)
                watched = db.query(UserWatch).filter(UserWatch.chat_id == chat_id, UserWatch.product_id == pid).first()
                prod = db.query(Product).filter(Product.id == pid).first()
                if (not watched and not is_adm) or not prod:
                    raise ApiError("Product nahi mila.", 404)
                p_url = prod.url
                db.close()
                return 200, _run_bg_scrape(chat_id, p_url, trigger="REFRESH", product_id=pid)
            if name == "product/color":
                c_url = str(body.get("url") or "").strip()[:1000]
                if c_url.startswith("/"):
                    c_url = "https://www.ajio.com" + c_url
                if not extract_all_supported_urls(c_url):
                    raise ApiError("Valid colour URL nahi mila.")
                db.close()
                return 200, _run_bg_scrape(chat_id, c_url, trigger="COLOR_SWITCH")
            if name == "product/analytics":
                pid = _int(body, "pid", 1, 2**31)
                aid = _int(body, "aid", 0, 2**31, 0)
                scope = str(body.get("scope") or "auto")
                if not is_adm:
                    w = db.query(UserWatch).filter(UserWatch.chat_id == chat_id, UserWatch.product_id == pid).first()
                    al = db.query(Alert).filter(Alert.chat_id == chat_id, Alert.product_id == pid).first()
                    if not w and not al:
                        raise ApiError("Product nahi mila.", 404)
                return 200, _build_product_analytics_json(db, pid, alert_id=aid, scope=scope)
            if name == "product/analytics/reset":
                pid = _int(body, "pid", 1, 2**31)
                aid = _int(body, "aid", 0, 2**31, 0)
                if not is_adm:
                    w = db.query(UserWatch).filter(UserWatch.chat_id == chat_id, UserWatch.product_id == pid).first()
                    if not w:
                        raise ApiError("Product nahi mila.", 404)
                rk = f"stats_reset:a:{aid}" if aid > 0 else f"stats_reset:p:{pid}"
                set_setting(db, rk, str(time.time()))
                return 200, {"ok": True}
            if name == "alert":
                pid = _int(body, "pid", 1, 2**31)
                watched = db.query(UserWatch).filter(UserWatch.chat_id == chat_id, UserWatch.product_id == pid).first()
                if not watched:
                    raise ApiError("Pehle product add karo.", 404)
                existing_als = db.query(Alert).filter(Alert.chat_id == chat_id, Alert.product_id == pid).order_by(Alert.id.desc()).all()
                if existing_als:
                    al = existing_als[0]
                    for dup_al in existing_als[1:]:
                        db.delete(dup_al)
                    al.alert_type = "combo"
                    al.target_price = _int(body, "target", 0, 10_000_000, 0)
                    al.target_size = _clean_size(body.get("size"))
                    al.check_interval_min = _int(body, "mins", 1, 1440, 5)
                    al.coupon_alert = bool(body.get("cpn_new", False))
                    al.coupon_remove_alert = bool(body.get("cpn_rem", False))
                    al.is_active = True
                else:
                    al = Alert(
                        chat_id=chat_id,
                        product_id=pid,
                        alert_type="combo",
                        target_price=_int(body, "target", 0, 10_000_000, 0),
                        target_size=_clean_size(body.get("size")),
                        check_interval_min=_int(body, "mins", 1, 1440, 5),
                        coupon_alert=bool(body.get("cpn_new", False)),
                        coupon_remove_alert=bool(body.get("cpn_rem", False)),
                        is_active=True,
                    )
                    db.add(al)
                db.commit()
                p = db.query(Product).filter(Product.id == pid).first()
                if p:
                    add_activity_log(
                        db, event_type="ALERT_SAVE", status="ALERT", site_url=p.url,
                        product_title=f"{p.brand} — {p.title}"[:120],
                        details=f"Alert saved · Target {'Any' if al.target_price <= 0 else f'₹{al.target_price:,}'} · Size {al.target_size} · Every {al.check_interval_min}m",
                        credits_used=0, chat_id=chat_id,
                    )
                return 200, {"ok": True}
            if name == "alert/update":
                al = _own_alert(db, chat_id, body)
                if "target" in body:
                    al.target_price = _int(body, "target", 0, 10_000_000)
                if "size" in body:
                    al.target_size = _clean_size(body["size"])
                if "mins" in body:
                    al.check_interval_min = _int(body, "mins", 1, 1440)
                if "active" in body:
                    al.is_active = bool(body["active"])
                    if al.is_active:
                        al.snoozed_until = None
                if "cpn_new" in body:
                    al.coupon_alert = bool(body["cpn_new"])
                if "cpn_rem" in body:
                    al.coupon_remove_alert = bool(body["cpn_rem"])
                db.commit()
                return 200, {"ok": True}
            if name == "alert/snooze":
                al = _own_alert(db, chat_id, body)
                hrs = _int(body, "hours", 0, 72, 6)
                al.snoozed_until = (datetime.now(timezone.utc) + timedelta(hours=hrs)) if hrs > 0 else None
                db.commit()
                return 200, {"ok": True}
            if name == "alert/bulk":
                op = str(body.get("op") or "").strip().lower()
                if op not in ("pause", "resume", "delete"):
                    raise ApiError("Invalid bulk op.")
                if op == "delete":
                    db.query(Alert).filter(Alert.chat_id == chat_id).delete()
                else:
                    db.query(Alert).filter(Alert.chat_id == chat_id).update({"is_active": op == "resume"})
                db.commit()
                add_activity_log(db, event_type="ALERT_BULK", status="INFO", details=f"{'▶️ Resumed' if op == 'resume' else '⏸️ Paused'} all alerts from Mini App", credits_used=0, chat_id=chat_id)
                return 200, {"ok": True}
            if name == "alert/delete":
                db.delete(_own_alert(db, chat_id, body))
                db.commit()
                return 200, {"ok": True}
            if name == "product/remove":
                pid = _int(body, "pid", 1, 2**31)
                db.query(UserWatch).filter(UserWatch.chat_id == chat_id, UserWatch.product_id == pid).delete()
                db.query(Alert).filter(Alert.chat_id == chat_id, Alert.product_id == pid).delete()
                db.commit()
                return 200, {"ok": True}
            if name == "mode":
                set_webview(db, chat_id, bool(body.get("on")))
                return 200, {"ok": True}

            # ---------- ADMIN ACTIONS ----------
            if name == "admin/toggle":
                _require_admin(chat_id)
                key_map = {"quiet": "quiet_hours_enabled", "aff": "aff_enabled", "loot": "loot_enabled", "adaptive": "adaptive_polling"}
                sk = key_map.get(str(body.get("key") or ""))
                if not sk:
                    raise ApiError("Unknown setting.")
                cur_v = get_setting_str(db, sk, "0") == "1"
                set_setting(db, sk, "0" if cur_v else "1")
                return 200, {"ok": True}
            if name == "admin/interval":
                _require_admin(chat_id)
                mins = _int(body, "mins", 1, 1440)
                set_setting(db, "check_interval_minutes", str(mins))
                return 200, {"ok": True}
            if name == "admin/config":
                _require_admin(chat_id)
                str_fields = {
                    "aff_amazon_tag": "aff_amazon_tag",
                    "aff_flipkart_id": "aff_flipkart_id",
                    "aff_custom_tpl": "aff_custom_tpl",
                    "loot_channel_id": "loot_channel_id",
                }
                for bk, sk in str_fields.items():
                    if bk in body:
                        set_setting(db, sk, str(body.get(bk) or "").strip()[:300])
                if "loot_min_discount" in body:
                    set_setting(db, "loot_min_discount", str(_int(body, "loot_min_discount", 1, 95)))
                if "fee_delivery" in body:
                    set_setting(db, "delivery_fee", str(_int(body, "fee_delivery", 0, 1000)))
                if "fee_free_min" in body:
                    set_setting(db, "free_delivery_min", str(_int(body, "fee_free_min", 0, 20000)))
                if "fee_platform" in body:
                    set_setting(db, "platform_fee", str(_int(body, "fee_platform", 0, 500)))
                return 200, {"ok": True}
            if name == "admin/keys/add":
                _require_admin(chat_id)
                raw = str(body.get("keys") or "")[:4000]
                parts = [x.strip() for x in re.split(r"[\s,;]+", raw) if len(x.strip()) >= 12]
                if not parts:
                    raise ApiError("Valid ScraperAPI key paste karo.")
                _, added = _CTX["add_keys"](db, parts)
                return 200, {"ok": True, "added": added}
            if name == "admin/keys/remove":
                _require_admin(chat_id)
                idx = _int(body, "idx", 0, 50)
                _CTX["remove_key"](db, idx)
                return 200, {"ok": True}
            if name == "admin/keys/check":
                _require_admin(chat_id)
                keys_now = _CTX["get_keys"](db)
                chk_fn = _CTX.get("check_keys")
                if not chk_fn:
                    raise ApiError("Key checker unavailable.", 503)
                db.close()
                details = _run_coro(chk_fn(keys_now), timeout=45)
                rem_map = _CTX.get("key_rem") or {}
                exp_map = _CTX.get("key_exp") or {}
                for k_s, d_i in zip(keys_now, details):
                    rem_map[k_s] = int(d_i.get("remaining") or 0) if d_i.get("ok") else 0
                    if d_i.get("expiry_raw"):
                        exp_map[k_s] = str(d_i["expiry_raw"])[:10]
                return 200, {"ok": True, "checked": len(details)}
            if name == "admin/keys/prune_expired":
                _require_admin(chat_id)
                keys_now = _CTX["get_keys"](db)
                chk_fn = _CTX.get("check_keys")
                save_fn = _CTX.get("save_keys")
                if not chk_fn or not save_fn:
                    raise ApiError("Key prune unavailable.", 503)
                db.close()
                details = _run_coro(chk_fn(keys_now), timeout=45)
                active_keys = [k_s for k_s, d_i in zip(keys_now, details) if bool(d_i.get("ok") and int(d_i.get("remaining") or 0) > 0)]
                removed_cnt = len(keys_now) - len(active_keys)
                if removed_cnt > 0:
                    ldb = SessionLocal()
                    try:
                        save_fn(ldb, active_keys)
                    finally:
                        ldb.close()
                return 200, {"ok": True, "removed": removed_cnt, "kept": len(active_keys)}
            if name == "admin/proxies/add":
                _require_admin(chat_id)
                raw = str(body.get("proxies") or "")[:8000]
                added, total = _CTX["add_proxies"](db, raw)
                return 200, {"ok": True, "added": added, "total": total}
            if name == "admin/proxies/clear":
                _require_admin(chat_id)
                _CTX["clear_proxies"](db)
                return 200, {"ok": True}
            if name == "admin/user":
                _require_admin(chat_id)
                target_cid = _int(body, "cid", -10**15, 10**15)
                st = str(body.get("status") or "").strip().lower()
                if st not in ("allowed", "blocked"):
                    raise ApiError("Invalid status.")
                u = db.query(BotUser).filter(BotUser.chat_id == target_cid).first()
                if not u:
                    raise ApiError("User nahi mila.", 404)
                u.status = st
                db.commit()
                return 200, {"ok": True}
            if name == "admin/user/limit":
                _require_admin(chat_id)
                target_cid = _int(body, "cid", -10**15, 10**15)
                lim = _int(body, "limit", 0, 100000)
                u = db.query(BotUser).filter(BotUser.chat_id == target_cid).first()
                if not u:
                    raise ApiError("User nahi mila.", 404)
                u.daily_credit_limit = lim
                db.commit()
                return 200, {"ok": True}
            if name == "admin/user/links":
                _require_admin(chat_id)
                target_cid = _int(body, "cid", -10**15, 10**15)
                watches = db.query(UserWatch).filter(UserWatch.chat_id == target_cid).order_by(UserWatch.created_at.desc()).limit(30).all()
                items = []
                for w in watches:
                    if w.product:
                        items.append({
                            "id": w.product.id,
                            "store": (w.product.platform or "ajio").lower(),
                            "name": _short_prod_name(f"{w.product.brand} — {w.product.title}", 40),
                            "price": int(w.product.current_price or 0),
                            "pay": int(w.product.final_payable or 0),
                            "url": w.product.url,
                        })
                return 200, {"links": items}
            if name == "admin/user/logs":
                _require_admin(chat_id)
                target_cid = _int(body, "cid", -10**15, 10**15)
                fm = str(body.get("filter") or "all").lower()
                watches = db.query(UserWatch).filter(UserWatch.chat_id == target_cid).all()
                alerts_u = db.query(Alert).filter(Alert.chat_id == target_cid).all()
                u_urls = {w.product.url.strip() for w in watches if w.product and w.product.url} | {a.product.url.strip() for a in alerts_u if a.product and a.product.url}
                all_l = db.query(ActivityLog).order_by(ActivityLog.id.desc()).limit(1200).all()
                matched = [r for r in all_l if (getattr(r, "chat_id", None) == target_cid) or (getattr(r, "chat_id", None) is None and r.site_url and r.site_url.strip() in u_urls)]
                if fm == "check":
                    matched = [r for r in matched if r.event_type in ("TRACK", "AUTO_CHECK", "CHECK_ALL", "REFRESH", "COLOR_SWITCH", "EXP_SEARCH")]
                elif fm == "alert":
                    matched = [r for r in matched if r.event_type in ("ALERT_HIT", "ALERT_SAVE", "ALERT_BULK") or r.status == "ALERT"]
                elif fm == "error":
                    matched = [r for r in matched if r.status in ("ERR", "ERROR", "FAIL") or r.event_type == "ERROR"]
                return 200, {"logs": [_serialize_log_row(r) for r in matched[:50]], "total": len(matched)}
            if name == "admin/ajio_search":
                _require_admin(chat_id)
                s_fn = _CTX.get("ajio_search")
                if not s_fn:
                    raise ApiError("Ajio search unavailable.", 503)
                q_str = str(body.get("query") or "").strip()[:120]
                if len(q_str) < 2:
                    raise ApiError("Search keyword daalo (min 2 chars).")
                min_p = _int(body, "min_price", 0, 500000, 0)
                max_p = _int(body, "max_price", 0, 500000, 0)
                start_page = _int(body, "start_page", 0, 20, 0)
                sort_by = str(body.get("sort") or "prce-asc")
                if sort_by not in ("prce-asc", "prce-desc", "discount-desc", "deal", "relevance"):
                    sort_by = "prce-asc"
                size_f = str(body.get("size") or "").strip().upper()
                brand_f = str(body.get("brand") or "").strip().lower()
                cpn_only = bool(body.get("coupon_only", False))
                keys_now = _CTX["get_keys"](db)
                px_now = _CTX["get_proxies"](db)
                d_cfg, free_min, p_cfg = _CTX["plat_fees"](db, "ajio", "") if "plat_fees" in _CTX else (0, 499, 23)
                # Read live active Ajio coupons + real recent SKU sizes from DB (zero hardcoding, zero fake sizes!)
                _db_ajio_cpns = []
                _db_sku_stock = {}
                try:
                    _recent_aj = (
                        db.query(Product.url, Product.coupons_json, Product.sizes_json, Product.last_checked)
                        .filter(Product.platform == "ajio")
                        .order_by(Product.id.desc())
                        .limit(80)
                        .all()
                    )
                    _seen_c = set()
                    for (_pu, _cj, _sj, _lc) in _recent_aj:
                        if _cj and _cj != "[]":
                            for _co in (json.loads(_cj or "[]") or []):
                                if isinstance(_co, dict) and _co.get("code") and _co["code"].upper() not in _seen_c:
                                    _seen_c.add(_co["code"].upper())
                                    _clean_co = {k: v for k, v in _co.items() if k not in ("savings", "estimated_savings", "final_price", "best_price", "cart_verified", "cart_savings", "cart_eligible", "cart_shortfall")}
                                    _db_ajio_cpns.append(_clean_co)
                        if _pu and _sj:
                            _m_sk = re.search(r"/p/([A-Za-z0-9_-]+)", str(_pu))
                            if _m_sk:
                                _sk_k = _m_sk.group(1).lower()
                                try:
                                    _sd = json.loads(_sj or "{}")
                                    if isinstance(_sd, dict) and _sd:
                                        _in_s = [str(k).upper() for k, v in _sd.items() if bool(v)]
                                        _oo_s = [str(k).upper() for k, v in _sd.items() if not bool(v)]
                                        _db_sku_stock[_sk_k] = (_in_s, _oo_s, _lc)
                                except Exception:
                                    pass
                except Exception:
                    pass
                db.close()

                _sz_tokens = [t.strip().upper() for t in re.split(r"[\s,]+", size_f) if t.strip() and t.strip().upper() not in ("ANY", "ALL")]
                t0_s = time.monotonic()
                _sc_key = (q_str.lower(), min_p, max_p, sort_by, tuple(_sz_tokens), start_page)
                _sc_cache = globals().setdefault("_AJIO_SEARCH_CACHE", {})
                _sc_hit = _sc_cache.get(_sc_key)
                _sc_cached_res = dict(_sc_hit[1]) if (_sc_hit and (time.time() - _sc_hit[0]) < 15) else None
                sig_params = inspect.signature(s_fn).parameters
                call_kwargs = {
                    k: v for k, v in dict(
                        query=q_str,
                        min_price=min_p,
                        max_price=max_p,
                        page_size=45,
                        sort_by=sort_by,
                        sizes=_sz_tokens or None,
                        scraperapi_keys=keys_now,
                        proxies=px_now,
                        start_page=start_page,
                        max_pages=2,
                    ).items() if k in sig_params
                }
                if _sc_cached_res is not None:
                    res = _sc_cached_res
                    res["credits_used"] = 0
                else:
                    res = _run_coro(s_fn(**call_kwargs), timeout=45) or {}
                    if res.get("items") is not None:
                        if len(_sc_cache) > 40:
                            _sc_cache.clear()
                        _sc_cache[_sc_key] = (time.time(), dict(res))
                raw_items = list(res.get("items") or [])
                # ART number search upgrade in WebView: if 12-digit ART returned empty or blank redirect stub (price==0),
                # query base9 for full product cards (photo+price+MRP) or live-scrape the redirected PDP!
                _m_art_q = re.fullmatch(r"(?:ART\s*[:#-]?\s*)?([4-7]\d{8}(?:\d{3})?)", q_str, re.I)
                if _m_art_q:
                    _art_num = _m_art_q.group(1)
                    _art_b9 = _art_num[:9]
                    _is_stub = (not raw_items) or (len(raw_items) == 1 and int(raw_items[0].get("price") or 0) == 0)
                    if _is_stub and len(_art_num) > 9:
                        try:
                            _b9_kw = dict(call_kwargs, query=_art_b9, max_pages=1, page_size=15)
                            _b9_res = _run_coro(s_fn(**_b9_kw), timeout=30) or {}
                            _b9_items = list(_b9_res.get("items") or [])
                            if _b9_items:
                                raw_items = _b9_items
                                res["credits_used"] = int(res.get("credits_used") or 0) + int(_b9_res.get("credits_used") or 0)
                                res["total_scanned"] = len(raw_items)
                                res["total_on_ajio"] = int(_b9_res.get("total_on_ajio") or len(raw_items))
                        except Exception:
                            pass
                    # If still a redirect stub with URL, hydrate photo/price/title via live PDP scrape
                    if len(raw_items) == 1 and int(raw_items[0].get("price") or 0) == 0 and str(raw_items[0].get("url") or "").startswith("http"):
                        _pv_fn = _CTX.get("live_preview")
                        if _pv_fn:
                            try:
                                _live_d = _run_coro(_pv_fn(raw_items[0]["url"]), timeout=25) or {}
                                if _live_d and int(_live_d.get("price") or _live_d.get("current_price") or 0) > 0:
                                    raw_items[0]["brand"] = str(_live_d.get("brand") or raw_items[0].get("brand") or "Ajio")
                                    raw_items[0]["title"] = str(_live_d.get("title") or raw_items[0].get("title") or _art_num)
                                    raw_items[0]["price"] = int(_live_d.get("price") or _live_d.get("current_price") or 0)
                                    raw_items[0]["mrp"] = int(_live_d.get("mrp") or 0)
                                    raw_items[0]["discount_pct"] = int(_live_d.get("off") or _live_d.get("discount_pct") or 0)
                                    raw_items[0]["image_url"] = str(_live_d.get("img") or _live_d.get("image_url") or "")
                                    if _live_d.get("url"):
                                        raw_items[0]["url"] = str(_live_d["url"])
                            except Exception:
                                pass
                elapsed_s = round(time.monotonic() - t0_s, 1)

                _now_utc = datetime.utcnow()
                matched = []
                for it in raw_items:
                    sz_list = [str(x).upper() for x in (it.get("sizes") or []) if str(x).strip()]
                    oos_list = [str(x).upper() for x in (it.get("oos_sizes") or []) if str(x).strip()]
                    _sk_low = str(it.get("sku") or "").strip().lower()
                    _db_st = _db_sku_stock.get(_sk_low) if _sk_low else None
                    if not sz_list and _db_st:
                        sz_list = list(_db_st[0])
                        oos_list = list(_db_st[1])
                        it["_db_sizes"] = sz_list
                        it["_db_oos"] = oos_list
                    _db_fresh = bool(_db_st and _db_st[2] and (_now_utc - _db_st[2]).total_seconds() < 7200)
                    if size_f and size_f not in ("ANY", "ALL") and (sz_list or (_db_fresh and oos_list)):
                        _sz_eq = {"38": ("38", "S"), "39": ("39", "M"), "40": ("40", "M", "L"), "42": ("42", "L"), "44": ("44", "XL"), "46": ("46", "XXL"), "S": ("S", "38"), "M": ("M", "39", "40"), "L": ("L", "40", "42"), "XL": ("XL", "44"), "XXL": ("XXL", "46")}
                        want_sz = []
                        for tok in re.split(r'[\s,]+', size_f):
                            if tok:
                                want_sz.extend(_sz_eq.get(tok, (tok,)))
                        if want_sz and not any(ws in sz_list for ws in want_sz):
                            continue
                    if brand_f and str(it.get("brand") or "").strip().lower() != brand_f:
                        continue
                    has_cpn = int(it.get("coupon_savings") or 0) > 0 or bool(it.get("coupon_status")) or bool(it.get("coupon_code"))
                    if cpn_only and not has_cpn:
                        continue
                    matched.append(it)

                if sort_by == "discount-desc":
                    matched.sort(key=lambda x: (-int(x.get("discount_pct") or 0), int(x.get("price") or 0)))
                elif sort_by == "prce-desc":
                    matched.sort(key=lambda x: -int(x.get("price") or 0))
                elif sort_by == "deal":
                    matched.sort(key=lambda x: (int(x.get("offer_price") or x.get("final_payable") or x.get("price") or 0), -int(x.get("discount_pct") or 0)))
                elif sort_by == "prce-asc":
                    matched.sort(key=lambda x: int(x.get("price") or 0))

                out_items = []
                for it in matched[:150]:
                    sz_list = [str(x).upper() for x in (it.get("sizes") or it.get("_db_sizes") or []) if str(x).strip()]
                    oos_out = [str(x).upper() for x in (it.get("oos_sizes") or it.get("_db_oos") or []) if str(x).strip()]
                    p_val = int(it.get("price") or 0)
                    sav_val = int(it.get("coupon_savings") or 0)
                    if sav_val <= 0:
                        _off_p = int(it.get("offer_price") or 0)
                        if 0 < _off_p < p_val:
                            sav_val = p_val - _off_p
                    sub_val = max(0, p_val - sav_val)
                    deliv_val = 0 if (sav_val > 0 or p_val >= free_min or d_cfg <= 0) else d_cfg
                    pay_val = sub_val + deliv_val + max(0, int(p_cfg or 0))
                    _cpn_code = str(it.get("coupon_code") or "").strip()
                    if not _cpn_code and sav_val > 0 and _db_ajio_cpns and "calc_bill" in _CTX:
                        try:
                            _best_diff = 999999
                            for _co in _db_ajio_cpns:
                                _ev_1 = _CTX["calc_bill"](p_val, [_co], d_cfg, free_min, p_cfg)
                                _s1 = int(_ev_1.get("best_coupon_savings") or 0)
                                _d1 = abs(_s1 - sav_val)
                                if _s1 > 0 and _d1 <= 5 and _d1 < _best_diff:
                                    _best_diff = _d1
                                    _cpn_code = str(_ev_1.get("best_coupon_code") or _co.get("code") or "").strip()
                        except Exception:
                            pass
                    _cpn_lbl = (
                        f"{_cpn_code} -₹{sav_val:,}" if (_cpn_code and sav_val > 0)
                        else (_cpn_code or (f"Coupon -₹{sav_val:,}" if sav_val > 0 else str(it.get("coupon_status") or "").strip()))
                    )
                    out_items.append({
                        "sku": str(it.get("sku") or ""),
                        "brand": str(it.get("brand") or ""),
                        "title": str(it.get("title") or it.get("name") or "")[:80],
                        "price": p_val,
                        "mrp": int(it.get("mrp") or 0),
                        "off": int(it.get("discount_pct") or 0),
                        "pay": pay_val,
                        "coupon": _cpn_lbl,
                        "sav": sav_val,
                        "sizes": sz_list[:10],
                        "oos_sizes": oos_out[:10],
                        "img": str(it.get("image_url") or it.get("img") or ""),
                        "url": (lambda u, sk: ("https://www.ajio.com" + u) if u.startswith("/") else (u if u.startswith("http") else (f"https://www.ajio.com/p/{sk}" if sk else "")))(str(it.get("url") or it.get("pdp_url") or "").strip(), str(it.get("sku") or "").strip()),
                    })

                cr_used = int(res.get("credits_used") or 0)
                ldb = SessionLocal()
                try:
                    if cr_used > 0:
                        record_user_credits(ldb, chat_id, cr_used, _CTX["ist_today"]())
                    add_activity_log(
                        ldb,
                        event_type="EXP_SEARCH",
                        status="OK",
                        site_url=str(res.get("search_url") or "https://www.ajio.com/api/search"),
                        product_title=f"Ajio Search: {q_str}"[:120],
                        details=f"Mini App Search · {len(out_items)}/{len(raw_items)} matched ({elapsed_s}s)",
                        credits_used=cr_used,
                        chat_id=chat_id,
                    )
                finally:
                    ldb.close()

                return 200, {
                    "items": out_items,
                    "brands": list(res.get("brands") or [])[:16],
                    "total_scanned": int(res.get("total_scanned") or len(raw_items)),
                    "total_on_ajio": int(res.get("total_on_ajio") or 0),
                    "credits": cr_used,
                    "elapsed_s": elapsed_s,
                    "next_page": int(res.get("next_page") or (start_page + 1)),
                    "has_more": bool(res.get("has_more")),
                }
            if name == "search/preview":
                p_fn = _CTX.get("live_preview")
                if not p_fn:
                    raise ApiError("Live preview unavailable.", 503)
                u_str = str(body.get("url") or "").strip()[:1500]
                if not u_str.startswith(("http://", "https://")):
                    raise ApiError("Valid product URL nahi mila.")
                db.close()
                res = _run_coro(p_fn(u_str, chat_id), timeout=28) or {}
                res["coupons"] = _format_coupons_with_savings(res.pop("coupons_raw", []), int(res.get("price") or 0))
                return 200, res
            if name == "admin/render/health":
                _require_admin(chat_id)
                rh_fn = _CTX.get("render_health")
                if not rh_fn:
                    raise ApiError("Render health monitor unavailable.", 503)
                flt = str(body.get("filter") or "all").strip().lower()
                q_s = str(body.get("q") or "").strip()[:120]
                return 200, rh_fn(db, flt=flt, q=q_s)
            if name == "admin/logs/clear":
                _require_admin(chat_id)
                db.query(ActivityLog).delete()
                db.commit()
                return 200, {"ok": True}

            raise ApiError("Not found", 404)
        finally:
            try:
                db.close()
            except Exception:
                pass
    except ApiError as exc:
        _api_st = exc.status
        return exc.status, {"error": str(exc)}
    except Exception:
        _api_st = 500
        logger.exception("Mini App API error: %s", name)
        return 500, {"error": "Kuch gadbad ho gayi."}
    finally:
        _ms_api = int((time.monotonic() - _t_api) * 1000)
        if name != "logs" or _ms_api >= 250:
            logger.info("[PERF] API %s status=%d ms=%d uid=%s", name, _api_st, _ms_api, _api_uid)
        if name != "client_diag":
            _live_scrape_routes = {
                "add", "admin/ajio_search", "product/refresh", "product/color",
                "product/history", "admin/keys/check", "admin/keys/prune_expired",
            }
            _slow_thresh = 15000 if name in _live_scrape_routes else 3000
            if _api_st >= 400:
                record_diag_event("API_ERR", name, _ms_api, _api_st, f"HTTP {_api_st}")
            elif _ms_api >= _slow_thresh:
                record_diag_event("SLOW_API", name, _ms_api, _api_st, f"{round(_ms_api / 1000.0, 1)}s")


# ---------- FULL-FEATURE TELEGRAM MINI-APP UI ----------
APP_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<title>DMRX ALERT</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0;-webkit-tap-highlight-color:transparent}
:root,body[data-theme="quant"],body[data-theme="quant"][data-mode="dark"]{
  --bg:#0b0e11;--header:#0f1318;--surface:#131722;--surface2:#1a1f2e;
  --border:#262d3d;--text:#f1f5f9;--muted:#94a3b8;
  --accent:#00c853;--accent-fg:#031f0d;--pill-bg:rgba(0,200,83,.15);
  --ok:#00e676;--warn:#f59e0b;--err:#ff5252;--thumb:#1a1f2e;
  --r:10px;--rs:7px;--font:-apple-system,BlinkMacSystemFont,"Inter","Segoe UI",Roboto,sans-serif;
}
body[data-theme="quant"][data-mode="light"]{
  --bg:#f2f7f4;--header:#ffffff;--surface:#ffffff;--surface2:#eef5f0;
  --border:#cfe2d6;--text:#0b1f14;--muted:#4b6356;
  --accent:#00a846;--accent-fg:#ffffff;--pill-bg:rgba(0,168,70,.14);
  --ok:#15803d;--warn:#d97706;--err:#dc2626;--thumb:#eef5f0;
  --r:10px;--rs:7px;--font:-apple-system,BlinkMacSystemFont,"Inter","Segoe UI",Roboto,sans-serif;
}
body[data-theme="swiss"],body[data-theme="swiss"][data-mode="light"]{
  --bg:#f4f4f5;--header:#ffffff;--surface:#ffffff;--surface2:#f8fafc;
  --border:#d4d4d8;--text:#09090b;--muted:#52525b;
  --accent:#09090b;--accent-fg:#ffffff;--pill-bg:#e4e4e7;
  --ok:#15803d;--warn:#b45309;--err:#dc2626;--thumb:#f4f4f5;
  --r:10px;--rs:7px;--font:-apple-system,BlinkMacSystemFont,"Inter","Segoe UI",Roboto,sans-serif;
}
body[data-theme="swiss"][data-mode="dark"]{
  --bg:#09090b;--header:#111114;--surface:#16161a;--surface2:#202026;
  --border:#2e2e36;--text:#fafafa;--muted:#a1a1aa;
  --accent:#f4f4f5;--accent-fg:#09090b;--pill-bg:rgba(244,244,245,.14);
  --ok:#22c55e;--warn:#f59e0b;--err:#f87171;--thumb:#202026;
  --r:10px;--rs:7px;--font:-apple-system,BlinkMacSystemFont,"Inter","Segoe UI",Roboto,sans-serif;
}
body[data-theme="paper"],body[data-theme="paper"][data-mode="light"]{
  --bg:#f7f5f0;--header:#fdfcf9;--surface:#ffffff;--surface2:#f5f3ee;
  --border:#dfd9ce;--text:#1c1917;--muted:#57534e;
  --accent:#ea580c;--accent-fg:#ffffff;--pill-bg:rgba(234,88,12,.13);
  --ok:#15803d;--warn:#c2410c;--err:#b91c1c;--thumb:#f5f3ee;
  --r:12px;--rs:8px;--font:-apple-system,BlinkMacSystemFont,"Inter","Segoe UI",Roboto,sans-serif;
}
body[data-theme="paper"][data-mode="dark"]{
  --bg:#12100e;--header:#191613;--surface:#1e1a16;--surface2:#29231d;
  --border:#3b3128;--text:#faf6f0;--muted:#b5a898;
  --accent:#f97316;--accent-fg:#1a0c02;--pill-bg:rgba(249,115,22,.18);
  --ok:#22c55e;--warn:#fb923c;--err:#f87171;--thumb:#29231d;
  --r:12px;--rs:8px;--font:-apple-system,BlinkMacSystemFont,"Inter","Segoe UI",Roboto,sans-serif;
}
html,body{height:100%;background:var(--bg);color:var(--text);font-family:var(--font);font-size:13px;font-weight:700;-webkit-font-smoothing:antialiased;overflow:hidden}
.app{display:flex;flex-direction:column;height:100dvh;max-width:520px;margin:0 auto;background:var(--bg);position:relative;overflow:hidden}

/* Sticky 1-Line Header */
.hdr{display:flex;align-items:center;justify-content:space-between;gap:6px;padding:9px 11px;background:var(--header);border-bottom:1px solid var(--border);flex-shrink:0}
.hdr-l{display:flex;align-items:center;gap:7px;min-width:0}
.logo{width:24px;height:24px;border-radius:var(--rs);background:var(--accent);color:var(--accent-fg);display:grid;place-items:center;font-weight:900;font-size:13px;flex-shrink:0}
.brand{font-size:13.5px;font-weight:900;letter-spacing:-.02em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hdr-r{display:flex;align-items:center;gap:5px;flex-shrink:0}
.cr-pill{font-size:11px;font-weight:800;font-variant-numeric:tabular-nums;padding:4px 8px;border-radius:999px;background:var(--pill-bg);color:var(--accent);border:1px solid var(--border);white-space:nowrap;cursor:pointer;font-family:inherit}
.th-btn,.ic-btn{height:28px;padding:0 8px;border-radius:var(--rs);border:1px solid var(--border);background:var(--surface);color:var(--text);font-size:11px;font-weight:800;cursor:pointer;white-space:nowrap;font-family:inherit;display:inline-flex;align-items:center;justify-content:center}
.ic-btn{width:28px;padding:0;font-size:14px}

/* Main Scroll Area — CRITICAL: every child flex-shrink:0 so NOTHING collapses/hides */
.main,.sbody{flex:1;overflow-y:auto;overflow-x:hidden;padding:10px 11px 18px;display:flex;flex-direction:column;gap:9px}
.main>*,.sbody>*{flex-shrink:0}
.main::-webkit-scrollbar,.sbody::-webkit-scrollbar{width:3px}
.main::-webkit-scrollbar-thumb,.sbody::-webkit-scrollbar-thumb{background:var(--border);border-radius:3px}

/* Strict Single-Line Button Grids */
.brow{display:grid;gap:6px;width:100%}
.brow.c1{grid-template-columns:1fr}
.brow.c2{grid-template-columns:repeat(2,minmax(0,1fr))}
.brow.c3{grid-template-columns:repeat(3,minmax(0,1fr))}
.brow.c4{grid-template-columns:repeat(4,minmax(0,1fr))}
.brow.c5{grid-template-columns:repeat(5,minmax(0,1fr))}
.btn{height:35px;border-radius:var(--rs);border:1px solid var(--border);background:var(--surface2);color:var(--text);font-size:11.5px;font-weight:800;padding:0 8px;cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:inline-flex;align-items:center;justify-content:center;gap:4px;font-family:inherit;transition:opacity .12s}
.btn:active{opacity:.72}
.btn.sm{height:30px;font-size:11px;padding:0 6px}
.btn.pri{background:var(--accent);color:var(--accent-fg);border-color:var(--accent)}
.btn.ok{color:var(--ok);border-color:var(--ok)}
.btn.err{color:var(--err);border-color:var(--err)}
.btn:disabled{opacity:.45;cursor:not-allowed}

/* Inputs & Horizontal Chips */
.irow{display:flex;gap:6px;width:100%;align-items:center}
.inp,.sel,.ta{width:100%;min-width:0;height:36px;border-radius:var(--rs);border:1px solid var(--border);background:var(--surface);color:var(--text);padding:0 10px;font-size:12px;font-weight:700;outline:none;font-family:inherit}
.ta{height:78px;padding:8px 10px;resize:vertical}
.inp::placeholder,.ta::placeholder{color:var(--muted);font-weight:600}
.chips{display:flex;gap:6px;overflow-x:auto;scrollbar-width:none;padding:2px 0;min-height:32px;align-items:center}
.chips::-webkit-scrollbar{display:none}
.chip{flex:0 0 auto;height:28px;padding:0 11px;border-radius:999px;border:1px solid var(--border);background:var(--surface);color:var(--text);font-size:11px;font-weight:800;cursor:pointer;white-space:nowrap;font-family:inherit}
.chip.on{background:var(--accent);color:var(--accent-fg);border-color:var(--accent)}

/* Clean Tap-to-Open Product Card */
.dcard{background:var(--surface);border:1px solid var(--border);border-radius:var(--r);padding:10px;display:flex;gap:10px;cursor:pointer;transition:border-color .12s}
.dcard:active{border-color:var(--accent)}
.dthumb{width:66px;height:80px;border-radius:var(--rs);background:var(--thumb);border:1px solid var(--border);flex-shrink:0;position:relative;overflow:hidden;display:grid;place-items:center}
.dthumb img{width:100%;height:100%;object-fit:cover;display:block}
.dplat{position:absolute;bottom:3px;left:3px;right:3px;text-align:center;font-size:8.5px;font-weight:900;letter-spacing:.04em;padding:1px 3px;border-radius:3px;background:rgba(0,0,0,.78);color:#fff;text-transform:uppercase}
.dinfo{flex:1;min-width:0;display:flex;flex-direction:column;justify-content:space-between;gap:3px}
.dtop{display:flex;align-items:center;justify-content:space-between;gap:6px}
.dbrand{font-size:10.5px;font-weight:900;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.fresh{font-size:10px;font-weight:800;font-variant-numeric:tabular-nums;color:var(--ok);white-space:nowrap;flex-shrink:0}
.fresh.stale{color:var(--warn)}
.dtitle{font-size:12.5px;font-weight:800;line-height:1.28;color:var(--text);display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.dprow{display:flex;align-items:baseline;justify-content:space-between;gap:6px}
.dprices{display:flex;align-items:baseline;gap:5px;font-variant-numeric:tabular-nums;white-space:nowrap}
.pnow{font-size:15px;font-weight:900;color:var(--text)}
.pmrp{font-size:11px;font-weight:700;color:var(--muted);text-decoration:line-through}
.poff{font-size:11px;font-weight:800;color:var(--ok)}
.netpill{font-size:10.5px;font-weight:800;padding:2px 7px;border-radius:5px;background:var(--pill-bg);color:var(--accent);white-space:nowrap;font-variant-numeric:tabular-nums}
.dfoot{display:flex;align-items:center;justify-content:space-between;gap:6px;margin-top:1px}
.szmini{font-size:11px;font-weight:700;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.taphint{font-size:11px;font-weight:800;color:var(--accent);white-space:nowrap;flex-shrink:0}

/* Cards, Stats, Bill, Timeline */
.card{background:var(--surface);border:1px solid var(--border);border-radius:var(--r);padding:11px;display:flex;flex-direction:column;gap:8px}
.chead{display:flex;align-items:center;justify-content:space-between;gap:8px}
.ctitle{font-size:11.5px;font-weight:900;text-transform:uppercase;letter-spacing:.04em;color:var(--text)}
.mpill{font-size:10.5px;font-weight:800;font-variant-numeric:tabular-nums;padding:2px 8px;border-radius:999px;background:var(--pill-bg);color:var(--accent);white-space:nowrap}
.sgrid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px}
.sgrid.c4{grid-template-columns:repeat(4,minmax(0,1fr))}
.sbox{background:var(--surface2);border:1px solid var(--border);border-radius:var(--rs);padding:6px 7px}
.slbl{font-size:9.5px;font-weight:800;color:var(--muted);text-transform:uppercase;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.sval{font-size:13px;font-weight:900;font-variant-numeric:tabular-nums;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.bill{display:flex;flex-direction:column;gap:5px;font-size:12px;font-weight:700;font-variant-numeric:tabular-nums}
.bline{display:flex;justify-content:space-between;gap:8px;color:var(--muted)}
.bline b{color:var(--text);font-weight:800}
.bline.ok b{color:var(--ok)}
.btot{border-top:1px dashed var(--border);padding-top:7px;margin-top:2px;display:flex;justify-content:space-between;font-size:14px;font-weight:900;color:var(--text)}

/* Inline Interactive Price History Chart with Vertical Crosshair Line */
.cwrap{width:100%;height:164px;background:var(--surface2);border:1px solid var(--border);border-radius:var(--rs);padding:26px 8px 8px;position:relative;touch-action:none;user-select:none}
.csvg{width:100%;height:100%;display:block;overflow:visible}
.ctip{position:absolute;top:5px;left:8px;right:8px;display:flex;justify-content:space-between;align-items:center;font-size:11px;font-weight:900;font-variant-numeric:tabular-nums;color:var(--text);pointer-events:none}
.ctip-pill{background:var(--surface);border:1px solid var(--accent);padding:2px 8px;border-radius:5px;color:var(--text)}

/* Timeline & Log Items */
.tli{border-left:3px solid var(--border);padding:3px 0 3px 9px;display:flex;flex-direction:column;gap:2px}
.tli.live{border-left-color:var(--ok)}
.tli.oos{border-left-color:var(--err)}
.tli.warn{border-left-color:var(--warn)}
.tli-top{display:flex;justify-content:space-between;gap:6px;font-size:12px;font-weight:800}
.tli-sub{font-size:11px;font-weight:700;color:var(--muted);font-variant-numeric:tabular-nums;line-height:1.35;word-break:break-word}
.log-row{cursor:pointer;padding:8px 9px;border-radius:var(--rs);background:var(--surface2);border:1px solid var(--border);border-left:3px solid var(--ok);display:flex;flex-direction:column;gap:3px}
.log-row.err{border-left-color:var(--err)}
.log-row.warn{border-left-color:var(--warn)}

/* Full-Screen Detail Sheet & Modal */
.sheet{position:absolute;inset:0;background:var(--bg);z-index:30;display:flex;flex-direction:column}
.shead{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:9px 11px;background:var(--header);border-bottom:1px solid var(--border);flex-shrink:0}
.stitle{font-size:13px;font-weight:900;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;flex:1;text-align:center}
.mback{position:absolute;inset:0;background:rgba(0,0,0,.66);z-index:45;display:flex;align-items:flex-end;justify-content:center}
.mcard{width:100%;max-height:86dvh;background:var(--surface);border-top:1px solid var(--border);border-radius:16px 16px 0 0;display:flex;flex-direction:column;overflow:hidden}
.mhead{display:flex;align-items:center;justify-content:space-between;padding:11px 13px;border-bottom:1px solid var(--border);flex-shrink:0}
.mbody{padding:12px 13px 20px;overflow-y:auto;display:flex;flex-direction:column;gap:9px}
.mbody>*{flex-shrink:0}

/* Bottom Single-Line Dock */
.dock{display:grid;background:var(--header);border-top:1px solid var(--border);padding:5px 6px calc(6px + env(safe-area-inset-bottom,0px));gap:4px;flex-shrink:0}
.dock.c5{grid-template-columns:repeat(5,minmax(0,1fr))}
.dock.c4{grid-template-columns:repeat(4,minmax(0,1fr))}
.dbtn{border:none;background:transparent;color:var(--muted);border-radius:var(--rs);padding:5px 2px;display:flex;flex-direction:column;align-items:center;gap:2px;cursor:pointer;font-size:10.5px;font-weight:800;white-space:nowrap;font-family:inherit}
.dbtn .di{font-size:15px;line-height:1}
.dbtn.on{background:var(--pill-bg);color:var(--accent)}

.empty{text-align:center;color:var(--muted);padding:22px 12px;font-size:12px;font-weight:700}
.toast{position:absolute;bottom:64px;left:50%;transform:translateX(-50%);background:#111318;color:#fff;border:1px solid var(--accent);padding:8px 14px;border-radius:999px;font-size:12px;font-weight:800;white-space:nowrap;z-index:60;opacity:0;pointer-events:none;transition:opacity .16s;max-width:92%;overflow:hidden;text-overflow:ellipsis}
.toast.show{opacity:1}
.hide{display:none!important}
.lbl{font-size:10.5px;font-weight:800;color:var(--muted);text-transform:uppercase;margin-bottom:3px;display:block}
.chkrow{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:8px 10px;background:var(--surface2);border:1px solid var(--border);border-radius:var(--rs);font-size:12px;font-weight:800}

.gal-ov{position:fixed;inset:0;z-index:9999;background:rgba(0,0,0,.95);display:flex;flex-direction:column;justify-content:space-between;padding:14px 12px 18px;touch-action:pan-y}
.gal-ov.hide{display:none}
.gal-top{display:flex;justify-content:space-between;align-items:center;color:#fff;font-size:13px;font-weight:800}
.gal-cls{background:rgba(255,255,255,.16);color:#fff;border:none;border-radius:999px;width:34px;height:34px;font-size:18px;cursor:pointer;display:flex;align-items:center;justify-content:center}
.gal-stage{position:relative;flex:1;display:flex;align-items:center;justify-content:center;overflow:hidden;margin:8px 0}
.gal-stage img{max-width:100%;max-height:74vh;border-radius:10px;object-fit:contain;user-select:none;-webkit-user-drag:none}
.gal-nav{position:absolute;top:50%;transform:translateY(-50%);background:rgba(0,0,0,.55);color:#fff;border:1px solid rgba(255,255,255,.22);border-radius:999px;width:36px;height:36px;font-size:20px;cursor:pointer;display:flex;align-items:center;justify-content:center}
.gal-nav.prev{left:6px}.gal-nav.next{right:6px}
.gal-thumbs{display:flex;gap:6px;overflow-x:auto;justify-content:center;padding:4px 2px}
.gal-thumbs img{width:46px;height:58px;object-fit:cover;border-radius:6px;opacity:.5;border:2px solid transparent;cursor:pointer;flex-shrink:0}
.gal-thumbs img.on{opacity:1;border-color:var(--acc)}
.btn,button,.chip,.mpill,.tab,.navb{-webkit-user-select:none;user-select:none;-webkit-touch-callout:none;-webkit-tap-highlight-color:transparent}
</style>
</head>
<body data-theme="quant">
<div class="app">
  <header class="hdr">
    <div class="hdr-l">
      <div class="logo">⚡</div>
      <div class="brand">DMRX ALERT</div>
    </div>
    <div class="hdr-r">
      <button class="cr-pill" id="crPill" title="Open Credit Store">...</button>
      <button class="ic-btn" id="darkToggle" title="Dark / Light Mode">☀️</button>
      <button class="th-btn" id="thBtn" title="Switch Style">Quant</button>
      <button class="ic-btn" id="refAllBtn" title="Sync">↻</button>
    </div>
  </header>

  <main class="main" id="mainView">
    <div class="empty">Loading DMRX ALERT...</div>
  </main>

  <nav class="dock c4" id="dock"></nav>

  <section class="sheet hide" id="detailSheet"></section>

  <div class="mback hide" id="modalBack">
    <div class="mcard">
      <div class="mhead">
        <strong id="modalTitle" style="font-size:13.5px;font-weight:900">Details</strong>
        <button class="btn sm" id="modalClose" style="width:auto;padding:0 10px">✕</button>
      </div>
      <div class="mbody" id="modalBody"></div>
    </div>
  </div>

  <div id="galOv" class="gal-ov hide">
  <div class="gal-top"><span id="galCnt">1 / 1</span><button class="gal-cls" data-act="closeGallery">✕</button></div>
  <div class="gal-stage" id="galStage">
    <button class="gal-nav prev" id="galPrev" data-act="galPrev">‹</button>
    <img id="galImg" src="" alt="">
    <button class="gal-nav next" id="galNext" data-act="galNext">›</button>
  </div>
  <div class="gal-thumbs" id="galThumbs"></div>
</div>
<div class="toast" id="toast"></div>
</div>

<script>
const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
if (tg) { try { tg.ready(); tg.expand(); } catch(e){} }

const THEMES = [
  { id: 'paper', label: 'Paper' },
  { id: 'quant', label: 'Quant' },
  { id: 'swiss', label: 'Swiss' }
];
let themeIdx = 0;
let colorMode = 'light';
try {
  const savedT = localStorage.getItem('dmrx_theme');
  const idx = THEMES.findIndex(t => t.id === savedT);
  if (idx >= 0) themeIdx = idx;
  const savedM = localStorage.getItem('dmrx_mode');
  if (savedM === 'dark' || savedM === 'light') colorMode = savedM;
  else if (THEMES[themeIdx].id === 'quant') colorMode = 'dark';
} catch(e){}

function applyTheme() {
  const t = THEMES[themeIdx];
  document.body.setAttribute('data-theme', t.id);
  document.body.setAttribute('data-mode', colorMode);
  const b = document.getElementById('thBtn');
  if (b) b.textContent = t.label;
  const dm = document.getElementById('darkToggle');
  if (dm) dm.textContent = colorMode === 'dark' ? '☀️' : '🌙';
  try {
    localStorage.setItem('dmrx_theme', t.id);
    localStorage.setItem('dmrx_mode', colorMode);
  } catch(e){}
}
applyTheme();

const S = {
  data: null,
  tab: 'deals',
  plat: 'all',
  q: '',
  detailPid: null,
  detailHist: null,
  detailHistLoading: false,
  lastScrapeMeta: {},
  logStatsOpen: false,
  detailHistRange: 'All',
  detailAn: null,
  detailAnLoading: false,
  detailAnScope: 'auto',
  detailAnTab: 'all',
  sq: '', smin: '', smax: '', ssz: '', ssort: 'prce-asc', scpn: false, sbrand: '',
  sres: null, sresAll: [], sloading: false, pvCoupons: [],
  lrange: 'today', ldate: '', lflt: 'all', lq: '', lpage: 1, luid: 0, luidName: '',
  ldata: null, lloading: false,
  admSub: 'keys',
  rflt: 'all', rq: '', rdata: null, rloading: false,
  selCpn: {}
};

let _toastT = null;
function openGallery(imgs, startIdx = 0) {
  S.galImgs = (imgs || []).filter(Boolean);
  if (!S.galImgs.length) return;
  S.galIdx = Math.max(0, Math.min(startIdx, S.galImgs.length - 1));
  document.getElementById('galOv').classList.remove('hide');
  renderGallery();
}
function closeGallery() {
  const ov = document.getElementById('galOv');
  if (ov) ov.classList.add('hide');
}
function stepGallery(delta) {
  const n = (S.galImgs || []).length;
  if (n <= 1) return;
  S.galIdx = (S.galIdx + delta + n) % n;
  renderGallery();
}
function renderGallery() {
  const imgs = S.galImgs || [];
  if (!imgs.length) return;
  const idx = S.galIdx || 0;
  document.getElementById('galCnt').textContent = `${idx + 1} / ${imgs.length} · Swipe ↔`;
  document.getElementById('galImg').src = imgs[idx];
  document.getElementById('galPrev').style.display = imgs.length > 1 ? 'flex' : 'none';
  document.getElementById('galNext').style.display = imgs.length > 1 ? 'flex' : 'none';
  document.getElementById('galThumbs').innerHTML = imgs.length > 1
    ? imgs.map((u, i) => `<img src="${esc(u)}" class="${i === idx ? 'on' : ''}" data-act="galPick" data-gidx="${i}" alt="">`).join('')
    : '';
}
(function initGallerySwipe() {
  let sx = 0, sy = 0;
  document.addEventListener('touchstart', (e) => {
    const ov = document.getElementById('galOv');
    if (!ov || ov.classList.contains('hide') || !e.touches || !e.touches.length) return;
    sx = e.touches[0].clientX;
    sy = e.touches[0].clientY;
  }, { passive: true });
  document.addEventListener('touchend', (e) => {
    const ov = document.getElementById('galOv');
    if (!ov || ov.classList.contains('hide') || !e.changedTouches || !e.changedTouches.length) return;
    const dx = e.changedTouches[0].clientX - sx;
    const dy = e.changedTouches[0].clientY - sy;
    if (Math.abs(dx) > 35 && Math.abs(dx) > Math.abs(dy)) {
      stepGallery(dx < 0 ? 1 : -1);
    }
  }, { passive: true });
})();

function toast(msg) {
  const el = document.getElementById('toast');
  if (!el) return;
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(_toastT);
  _toastT = setTimeout(() => el.classList.remove('show'), 2300);
}

function _reportClientDiag(kind, name, ms, status, detail) {
  try {
    const initData = (tg && tg.initData) ? tg.initData : '';
    fetch('/api/client_diag', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Init-Data': initData },
      body: JSON.stringify({ kind, name, ms: Math.round(ms || 0), status: status || 0, detail: String(detail || '').slice(0, 240) }),
      keepalive: true,
    }).catch(() => {});
  } catch (_) {}
}
window.addEventListener('error', (ev) => {
  const loc = (ev && ev.filename ? String(ev.filename).split('/').pop() : '') + ':' + (ev && ev.lineno || 0);
  _reportClientDiag('JS_ERR', loc || 'window', 0, 0, (ev && ev.message) || 'Unknown JS error');
});
window.addEventListener('unhandledrejection', (ev) => {
  const msg = ev && ev.reason ? (ev.reason.message || String(ev.reason)) : 'Promise rejected';
  _reportClientDiag('JS_PROMISE', 'rejection', 0, 0, msg);
});
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function inr(n) {
  const v = Number(n || 0);
  return '₹' + Math.round(v).toLocaleString('en-IN');
}
function liveSizes(p) {
  return (p.sizes || []).map(s => (typeof s === 'string' ? { size: s, in: true } : s)).filter(s => s && s.in && s.size).map(s => String(s.size));
}
function oosSizes(p) {
  return (p.sizes || []).map(s => (typeof s === 'string' ? { size: s, in: true } : s)).filter(s => s && !s.in && s.size).map(s => String(s.size));
}
function _copyFallback(txt) {
  const ta = document.createElement('textarea');
  ta.value = txt;
  ta.setAttribute('readonly', '');
  ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0';
  document.body.appendChild(ta);
  ta.focus();
  ta.select();
  try { document.execCommand('copy'); } catch(_) {}
  ta.remove();
}
function copyText(txt, msg) {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(txt).catch(() => _copyFallback(txt));
    } else {
      _copyFallback(txt);
    }
    toast(msg || 'Copied!');
  } catch(e) {
    try { _copyFallback(txt); toast(msg || 'Copied!'); } catch(_) { toast('Copy failed'); }
  }
}
function itemEmoji(title) {
  const t = String(title || '').toLowerCase();
  if (/\b(jacket|hoodie|coat|blazer|sweatshirt|sweater|cardigan|pullover|windcheater|bomber|parka|shrug)\b/.test(t)) return '🧥';
  if (/\b(jeans|trouser|pant|jogger|track\s*pant|short|chino|legging|cargo|pyjama|pajama|dhoti|salwar|palazzo|tight)\b/.test(t)) return '👖';
  if (/\b(t-?shirt|tee|polo|jersey|vest|tank|crop\s*top|top)\b/.test(t)) return '👕';
  if (/\b(shirt|kurta|kurti|tunic|tie|formal|oxford|linen)\b/.test(t)) return '👔';
  if (/\b(dress|gown|frock|saree|sari|skirt|lehenga|jumpsuit|anarkali)\b/.test(t)) return '👗';
  if (/\b(sock|stocking)\b/.test(t)) return '🧦';
  if (/\b(boot|chelsea)\b/.test(t)) return '👢';
  if (/\b(slide|slipper|flip[- ]?flop|sandal|chappal|clog|floaters)\b/.test(t)) return '🩴';
  if (/\b(shoe|sneaker|running|loafer|trainer|footwear|derby|brogue|moccasin|heel|pump)\b/.test(t)) return '👟';
  if (/\b(cap|hat|beanie|bucket\s*hat|visor)\b/.test(t)) return '🧢';
  if (/\b(glove|mitten)\b/.test(t)) return '🧤';
  if (/\b(scarf|muffler|stole|dupatta|shawl)\b/.test(t)) return '🧣';
  if (/\b(sunglass|goggle|aviator|wayfarer)\b/.test(t)) return '🕶️';
  if (/\b(glass|eyewear|spectacle|frame)\b/.test(t)) return '👓';
  if (/\b(backpack|rucksack|duffle|duffel)\b/.test(t)) return '🎒';
  if (/\b(wallet|purse|clutch|pouch|card\s*holder)\b/.test(t)) return '👛';
  if (/\b(bag|tote|sling|handbag|satchel|messenger)\b/.test(t)) return '👜';
  if (/\b(watch|smartwatch)\b/.test(t)) return '⌚';
  return '👕';
}
function fmtAgo(epoch, fallbackTxt) {
  const ep = Number(epoch || 0);
  if (!ep) return { text: fallbackTxt || 'Not checked', stale: true };
  const age = Math.max(0, Math.floor(Date.now() / 1000) - ep);
  if (age < 90) return { text: 'Live · just now', stale: false };
  if (age < 900) return { text: 'Live · ' + Math.floor(age / 60) + 'm ago', stale: false };
  if (age < 3600) return { text: Math.floor(age / 60) + 'm ago', stale: true };
  if (age < 86400) return { text: Math.floor(age / 3600) + 'h ' + Math.floor((age % 3600) / 60) + 'm ago', stale: true };
  return { text: Math.floor(age / 86400) + 'd ago', stale: true };
}
function openExt(url) {
  if (!url) return;
  if (tg && tg.openLink) { try { tg.openLink(url); return; } catch(e){} }
  window.open(url, '_blank', 'noopener');
}

function _apiLabel(path) {
  const p = String(path || '').split('?')[0].split('/')[0].toLowerCase();
  const map = {
    data: 'Deals',
    search: 'Search',
    refresh: 'Refresh',
    add: 'Track',
    detail: 'Product',
    product: 'Product',
    product_detail: 'Product',
    preview: 'Preview',
    history: 'Graph',
    price_history: 'Graph',
    logs: 'Logs',
    admin: 'Admin',
    coupons: 'Coupons',
    alert: 'Alert',
    alerts: 'Alerts',
    delete: 'Remove',
    untrack: 'Untrack',
    keys: 'Keys',
  };
  return map[p] || (p ? p.charAt(0).toUpperCase() + p.slice(1) : 'Load');
}
async function api(method, path, body = null) {
  const _t0 = performance.now();
  const _key = String(path || '').split('?')[0].split('/')[0].toLowerCase();
  const _lbl = _apiLabel(path);
  const _silent = (_key === 'ping' || _key === 'perf' || _key === 'telemetry' || _key === 'poll' || (body && body.__silent) || String(path||'').includes('_silent=1'));
  const initData = (tg && tg.initData) ? tg.initData : '';
  const opts = { method, headers: { 'X-Init-Data': initData } };
  if (method === 'POST') {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body || {});
  }
  try {
    const resp = await fetch('/api/' + path, opts);
    const data = await resp.json().catch(() => ({}));
    const _secNum = (performance.now() - _t0) / 1000;
    const _sec = _secNum < 10 ? _secNum.toFixed(2) : _secNum.toFixed(1);
    if (!resp.ok) {
      if (!_silent) toast(`❌ ${_lbl} failed · ${_sec}s`);
      throw new Error(data.error || ('Error ' + resp.status));
    }
    if (!_silent) {
      const _ico = _secNum >= 5 ? '🐢' : '⚡';
      toast(`${_ico} ${_lbl} · ${_sec}s`);
    }
    return data;
  } catch (err) {
    const _secNum = (performance.now() - _t0) / 1000;
    const _sec = _secNum < 10 ? _secNum.toFixed(2) : _secNum.toFixed(1);
    if (!_silent && err && !String(err.message || '').startsWith('Error ')) {
      toast(`❌ ${_lbl} · ${_sec}s`);
    }
    throw err;
  }
}

function openModal(title, html) {
  document.getElementById('modalTitle').textContent = title;
  document.getElementById('modalBody').innerHTML = html;
  document.getElementById('modalBack').classList.remove('hide');
}
function closeModal() {
  S.pvReqId = (S.pvReqId || 0) + 1;
  document.getElementById('modalBack').classList.add('hide');
}


let _logsAutoT = null;
function _syncLogsAutoRefresh() {
  clearInterval(_logsAutoT);
  _logsAutoT = setInterval(() => {
    if (document.hidden || typeof S === 'undefined') return;
    if (S.tab === 'logs' && !S.lloading && (S.lpage || 1) === 1 && typeof loadLogs === 'function') {
      loadLogs(true);
    } else if (S.tab === 'admin' && S.admSub === 'keys' && typeof loadData === 'function') {
      loadData(true);
    }
  }, 15000);
}
_syncLogsAutoRefresh();
async function loadData(silent = false) {
  try {
    if (!silent && !S.data) {
      document.getElementById('mainView').innerHTML = '<div class="empty">Syncing live data...</div>';
    }
    S.data = await api('GET', 'data');
    updateHeader();
    renderDock();
    renderMain();
    if (S.detailPid) renderDetailSheet();
  } catch (e) {
    document.getElementById('mainView').innerHTML = `<div class="card"><div class="ctitle">Connection Error</div><div style="font-size:12px;color:var(--err)">${esc(e.message)}</div><button class="btn pri" onclick="loadData()">↻ Retry</button></div>`;
  }
}

function updateHeader() {
  const d = S.data || {};
  const cr = d.credits || {};
  const pill = document.getElementById('crPill');
  if (d.is_admin && d.admin) {
    const rem = Number(d.admin.pool_rem || 0) || (d.admin.keys || []).reduce((a, k) => a + (Number(k.rem) || 0), 0);
    pill.textContent = rem > 0 ? rem.toLocaleString('en-IN') + ' cr' : (cr.used || 0) + ' cr';
  } else {
    pill.textContent = (cr.used || 0) + (cr.limit > 0 ? '/' + cr.limit : '') + ' cr';
  }
}

function renderDock() {
  const isAdm = !!(S.data && S.data.is_admin);
  const items = isAdm
    ? [['deals','🛍️','Deals'],['search','🔎','Search'],['alerts','🔔','Alerts'],['logs','📜','Logs'],['admin','⚙️','Admin']]
    : [['deals','🛍️','Deals'],['alerts','🔔','Alerts'],['logs','📜','Logs'],['admin','⚙️','Settings']];
  const dock = document.getElementById('dock');
  dock.className = 'dock ' + (items.length === 5 ? 'c5' : 'c4');
  dock.innerHTML = items.map(([id, ic, lbl]) => `
    <button class="dbtn ${S.tab === id ? 'on' : ''}" data-nav="${id}">
      <span class="di">${ic}</span><span>${lbl}</span>
    </button>
  `).join('');
}

function renderMain() {
  const mv = document.getElementById('mainView');
  if (!S.data) return;
  if (S.tab === 'deals') mv.innerHTML = viewDeals();
  else if (S.tab === 'search') mv.innerHTML = viewSearch();
  else if (S.tab === 'alerts') mv.innerHTML = viewAlerts();
  else if (S.tab === 'logs') mv.innerHTML = viewLogs();
  else if (S.tab === 'admin') mv.innerHTML = viewAdmin();
}

/* ==================== 1. DEALS TAB ==================== */
function renderDealsCards() {
  const prods = (S.data.products || []).filter(p => {
    if (S.plat !== 'all' && p.store !== S.plat) return false;
    if (S.q) {
      const blob = `${p.brand} ${p.title} ${p.store} ${p.coupon}`.toLowerCase();
      if (!blob.includes(S.q.toLowerCase())) return false;
    }
    return true;
  });
  return !prods.length ? `<div class="empty">Koi tracked product nahi mila. Upar <b>+ Track</b> dabake link add karo.</div>` : prods.map(p => {
    const lsz = liveSizes(p);
    return `
      <div class="dcard" data-open-deal="${p.id}">
        <div class="dthumb">
          ${p.img ? `<img src="${esc(p.img)}" loading="lazy" alt="">` : '<span style="font-size:22px">🛍️</span>'}
          <span class="dplat">${esc(p.store)}</span>
        </div>
        <div class="dinfo">
          <div class="dtop">
            <span class="dbrand">${esc(p.brand || p.store)}</span>
            <span class="fresh ${p.checked_stale ? 'stale' : ''}">● ${esc(p.checked_ago || 'Checked')}</span>
          </div>
          <div class="dtitle">${esc(p.title)}</div>
          <div class="dprow">
            <div class="dprices">
              <span class="pnow">${inr(p.price)}</span>
              ${p.mrp > p.price ? `<span class="pmrp">${inr(p.mrp)}</span>` : ''}
              ${p.off > 0 ? `<span class="poff">${p.off}% off</span>` : ''}
            </div>
            <span class="netpill">Net ${inr(p.pay)}</span>
          </div>
          <div class="dfoot">
            <span class="szmini">${p.oos ? '⛔ Out of Stock' : ('Sizes: ' + (lsz.slice(0, 5).join(', ') || 'In Stock'))}${p.low > 0 && p.price <= p.low ? ' · 🏆 ATL' : ''}</span>
            <span class="taphint">Details ›</span>
          </div>
        </div>
      </div>
    `;
  }).join('');
}

function viewDeals() {
  return `
    <div class="irow">
      <input class="inp" id="dealSearch" placeholder="Search deals or paste URL..." value="${esc(S.q)}">
      <button class="btn pri" style="width:76px;flex-shrink:0" data-act="openTrackModal">+ Track</button>
    </div>
    <div class="chips">
      ${[['all','All'],['ajio','Ajio'],['myntra','Myntra'],['flipkart','Flipkart'],['amazon','Amazon']].map(([k,lbl]) => `
        <button class="chip ${S.plat === k ? 'on' : ''}" data-plat="${k}">${lbl}</button>
      `).join('')}
    </div>
    <div id="dealsList" style="display:flex;flex-direction:column;gap:9px">${renderDealsCards()}</div>
  `;
}

/* ==================== PRODUCT DETAIL SHEET (INLINE SCRUBBABLE CHART + ALL WORKING BUTTONS) ==================== */
async function openDeal(pid, scrollToAnalytics = false) {
  S.pvReqId = (S.pvReqId || 0) + 1;
  S.detailPid = pid;
  S.detailHistRange = 'All';
  S.histCache = S.histCache || {};
  S.anCache = S.anCache || {};
  const nowMs = Date.now();
  const hc = S.histCache[pid];
  const ac = S.anCache[pid + ':' + S.detailAnScope];
  S.detailHist = (hc && (nowMs - hc.t) < 60000) ? hc.d : null;
  S.detailAn = (ac && (nowMs - ac.t) < 60000) ? ac.d : null;
  S.detailHistLoading = !S.detailHist;
  S.detailAnLoading = !S.detailAn;
  const sh = document.getElementById('detailSheet');
  sh.classList.remove('hide');
  sh.scrollTop = 0;
  renderDetailSheet(true);

  const al = (S.data.alerts || []).find(a => a.pid === pid);
  const aid = al ? al.id : 0;

  if (S.detailHistLoading) {
    const _pollHist = (attempt) => {
      api('POST', 'product/history', { pid }).then(r => {
        if (S.detailPid !== pid) return;
        S.detailHist = r;
        S.detailHistLoading = false;
        if (r && r.warming && attempt < 8) {
          renderDetailSheet(false);
          setTimeout(() => { if (S.detailPid === pid) _pollHist(attempt + 1); }, 3000);
        } else {
          S.histCache[pid] = { t: Date.now(), d: r };
          renderDetailSheet(false);
        }
      }).catch(() => {
        if (S.detailPid === pid) { S.detailHistLoading = false; renderDetailSheet(false); }
      });
    };
    _pollHist(0);
  }
  if (S.detailAnLoading) {
    api('POST', 'product/analytics', { pid, aid, scope: S.detailAnScope }).then(r => {
      S.anCache[pid + ':' + S.detailAnScope] = { t: Date.now(), d: r };
      if (S.detailPid === pid) S.detailAn = r;
    }).catch(() => {}).finally(() => {
      if (S.detailPid === pid) {
        S.detailAnLoading = false;
        renderDetailSheet(false);
        if (scrollToAnalytics) {
          const el = document.getElementById('anSection');
          if (el) el.scrollIntoView({ behavior: 'smooth' });
        }
      }
    });
  } else if (scrollToAnalytics) {
    setTimeout(() => { const el = document.getElementById('anSection'); if (el) el.scrollIntoView({ behavior: 'smooth' }); }, 60);
  }
}

function closeDeal() {
  S.detailPid = null;
  S.detailSearch = null;
  S.pvReqId = (S.pvReqId || 0) + 1;
  document.getElementById('detailSheet').classList.add('hide');
}

async function openSearchDetail(it, forceRefresh = false) {
  if (!it || !it.url) return;
  S.detailPid = null;
  S.detailSearch = { item: it, loading: true, pv: null, err: '' };
  S.pvCoupons = [];
  S.pvImages = it.img ? [it.img] : [];

  const sh = document.getElementById('detailSheet');
  sh.classList.remove('hide');
  sh.scrollTop = 0;
  renderSearchDetailSheet(true);

  const _myPvId = (S.pvReqId = (S.pvReqId || 0) + 1);
  try {
    const res = await api('POST', 'add', { text: it.url, url: it.url });
    if (S.pvReqId !== _myPvId || !S.detailSearch || S.detailSearch.item.url !== it.url) return;
    await loadData(true);
    if (S.pvReqId !== _myPvId) return;
    const pid = Number((res && res.pid) || 0);
    if (pid > 0) {
      S.detailSearch = null;
      openDeal(pid);
      return;
    }
    const found = (S.data && S.data.products || []).find(p =>
      (it.sku && p.url && p.url.includes(it.sku)) || (p.url && p.url === it.url)
    );
    if (found) {
      S.detailSearch = null;
      openDeal(found.id);
      return;
    }
    S.detailSearch.loading = false;
    S.detailSearch.err = 'Product tracked, lekin detail ID nahi mila.';
    renderSearchDetailSheet(false);
  } catch (err) {
    if (S.pvReqId !== _myPvId || !S.detailSearch || S.detailSearch.item.url !== it.url) return;
    S.detailSearch.loading = false;
    S.detailSearch.err = err.message || 'Live product load fail ho gaya.';
    renderSearchDetailSheet(false);
  }
}

function renderSearchDetailSheet(resetScroll = false) {
  const sh = document.getElementById('detailSheet');
  const ds = S.detailSearch;
  if (!ds || !ds.item) { closeDeal(); return; }
  const prevBodyEl = sh.querySelector('.sbody');
  const prevBodyScroll = (resetScroll || !prevBodyEl) ? 0 : prevBodyEl.scrollTop;
  const it = ds.item;
  const pv = ds.pv;
  const loading = !!ds.loading;
  const title = (pv && pv.title) || it.title || 'Product';
  const brand = (pv && pv.brand) || it.brand || 'AJIO';
  const plat = ((pv && pv.platform) || 'ajio').toUpperCase();
  const img = (pv && pv.img) || it.img || '';
  const imgs = (pv && pv.images && pv.images.length) ? pv.images : (img ? [img] : []);
  const price = Number((pv && pv.price) || it.price || 0);
  const mrp = Number((pv && pv.mrp) || it.mrp || 0);
  const off = Number((pv && pv.off) || it.off || 0);
  const buyUrl = (pv && pv.buy) || it.url;
  const cList = (pv && pv.coupons) || [];
  const lsz = pv ? (pv.live_sizes || []) : (it.sz_list || []);
  const osz = pv ? (pv.oos_sizes || []) : [];
  const bestCpn = pv ? (pv.best_coupon || '') : (it.coupon || '');
  const cpnSav = pv ? Number(pv.coupon_sav || 0) : Number(it.coupon_sav || 0);
  const deliv = pv ? Number(pv.deliv || 0) : Number(it.deliv || 0);
  const pfee = pv ? Number(pv.pfee || 0) : Number(it.pfee || 23);
  const pay = pv ? Number(pv.pay || price) : Number(it.pay || price);

  sh.innerHTML = `
    <div class="shead">
      <button class="btn sm" style="width:auto;padding:0 10px" data-act="closeDeal">← Search</button>
      <span class="stitle">${esc(brand)} · ${esc(plat)}</span>
      <span class="fresh ${loading ? 'stale' : ''}">${loading ? '⏳ Loading...' : (ds.err ? '⚠ Retry' : '⚡ Live')}</span>
    </div>
    <div class="sbody">
      <div class="card">
        <div style="display:flex;gap:10px;align-items:flex-start">
          <div class="dthumb" style="width:76px;height:94px;cursor:pointer" data-act="openGallery" data-gsrc="preview">
            ${img ? `<img src="${esc(img)}" alt="">` : '<span style="font-size:24px">🛍️</span>'}
            ${imgs.length > 1 ? `<span style="position:absolute;top:3px;right:3px;background:rgba(0,0,0,.72);color:#fff;font-size:9px;font-weight:800;padding:1px 5px;border-radius:6px">🖼️ ${imgs.length}</span>` : ''}
            <span class="dplat">${esc(plat)}</span>
          </div>
          <div style="flex:1;min-width:0;display:flex;flex-direction:column;gap:4px">
            <div style="font-size:13.5px;font-weight:900;line-height:1.28">${esc(title)}</div>
            ${pv && pv.color ? `<div style="font-size:10.5px;color:var(--muted)">Colour: <b style="color:var(--text)">${esc(pv.color)}</b></div>` : ''}
            <div class="dprices">
              <span class="pnow" style="font-size:18px">${inr(price)}</span>
              ${mrp > price ? `<span class="pmrp">${inr(mrp)}</span>` : ''}
              ${off > 0 ? `<span class="poff">${off}% OFF</span>` : ''}
            </div>
            ${loading
              ? `<div style="font-size:11px;color:var(--muted)">${lsz.length ? '🟢 ' + esc(lsz.join(', ')) + ' · ' : ''}⏳ Live sizes & coupons check ho rahe hain...</div>`
              : `<div style="font-size:11.5px;color:${lsz.length ? 'var(--ok)' : 'var(--err)'}">${lsz.length ? '🟢 In Stock: ' + esc(lsz.join(', ')) : '⛔ Out of Stock'}</div>`
            }
            ${osz.length ? `<div style="font-size:10.5px;color:var(--err)">⛔ OOS: ${esc(osz.join(', '))}</div>` : ''}
          </div>
        </div>
        <div class="brow c4">
          <button class="btn pri" data-act="trackUrl" data-url="${esc(it.url)}">+ Track</button>
          <button class="btn" data-act="openPvCoupons" ${loading ? 'disabled' : ''}>🎟️ Cpn (${cList.length})</button>
          <button class="btn" data-act="refreshSearchDetail" ${loading ? 'disabled' : ''}>↻ Refresh</button>
          <button class="btn" data-act="buyProd" data-url="${esc(buyUrl)}">🛒 Buy</button>
        </div>
      </div>

      ${ds.err ? `<div class="card"><div class="empty" style="padding:10px">⚠️ ${esc(ds.err)}</div></div>` : ''}

      <div class="card">
        <div class="chead">
          <span class="ctitle">🧾 ${pv ? 'LIVE AJIO ORDER BILL' : 'ESTIMATED ORDER BILL'}</span>
          ${bestCpn ? `<button class="mpill" style="border:none;cursor:pointer" data-copy="${esc(bestCpn)}">${esc(bestCpn)} 📋</button>` : `<span class="mpill">${loading ? '⏳ Checking...' : 'No Coupon'}</span>`}
        </div>
        <div class="bill">
          <div class="bline"><span>Selling Price</span><b>${inr(price)}</b></div>
          ${cpnSav > 0 ? `<div class="bline ok"><span>Coupon (${esc(bestCpn || 'Best')})</span><b>-${inr(cpnSav)}</b></div>` : ''}
          <div class="bline"><span>Delivery Fee</span><b>${deliv > 0 ? inr(deliv) : 'FREE'}</b></div>
          <div class="bline"><span>Platform Fee</span><b>${pfee > 0 ? inr(pfee) : 'FREE'}</b></div>
          <div class="btot"><span>${pv ? 'FINAL PAYABLE' : 'EST. PAYABLE'}</span><span>${inr(pay)}</span></div>
        </div>
      </div>

      <div class="card">
        <div class="chead">
          <span class="ctitle">🔔 Price History & Stock Alerts</span>
          <span class="mpill">⏳ Tracking...</span>
        </div>
        <div style="font-size:11.5px;color:var(--muted);line-height:1.45">
          ⏳ Full product details, real sizes, coupons aur <b>Price History Graph</b> live load ho raha hai...
        </div>
      </div>
    </div>
  `;
  const newBodyEl = sh.querySelector('.sbody');
  if (newBodyEl) newBodyEl.scrollTop = prevBodyScroll;
}

function filterHistoryPoints(pts, range) {
  if (!pts || !pts.length) return [];
  if (range === 'All') return pts;
  const nowMs = Date.now();
  const winMap = { '24H': 86400e3, '7D': 7 * 86400e3, '30D': 30 * 86400e3, '90D': 90 * 86400e3 };
  const cut = nowMs - (winMap[range] || 30 * 86400e3);
  const sub = pts.filter(pt => (Number(pt.t) < 1e12 ? Number(pt.t) * 1000 : Number(pt.t)) >= cut);
  return sub.length >= 2 ? sub : pts.slice(-Math.min(pts.length, range === '24H' ? 12 : 30));
}

function fmtPtDate(t) {
  const ms = Number(t) < 1e12 ? Number(t) * 1000 : Number(t);
  return new Date(ms).toLocaleString('en-IN', { timeZone: 'Asia/Kolkata', day: '2-digit', month: 'short', hour: 'numeric', minute: '2-digit', hour12: true });
}

let _chartCoords = [];
function buildInlineChart(pts) {
  _chartCoords = [];
  if (!pts || !pts.length) {
    return '<div class="empty" style="padding:18px 8px">Price history points abhi collect ho rahe hain.</div>';
  }
  const w = 320, h = 124, pad = 10;
  const vals = pts.map(p => Number(p.sp || 0)).filter(v => v > 0);
  if (!vals.length) return '<div class="empty" style="padding:18px 8px">No valid price points yet.</div>';
  const min = Math.min(...vals);
  const max = Math.max(...vals);
  const flat = (max === min);
  const span = Math.max(1, max - min);
  const coords = pts.map((p, i) => {
    const x = pad + (i / Math.max(1, pts.length - 1)) * (w - pad * 2);
    const y = flat ? (h / 2) : (h - pad - ((Number(p.sp) - min) / span) * (h - pad * 2.2));
    return { x, y, sp: Number(p.sp), t: p.t };
  });
  _chartCoords = coords;
  const line = coords.map((c, i) => (i === 0 ? 'M' : 'L') + c.x.toFixed(1) + ',' + c.y.toFixed(1)).join(' ');
  const area = line + ` L${coords[coords.length - 1].x.toFixed(1)},${h - pad} L${coords[0].x.toFixed(1)},${h - pad} Z`;
  const last = coords[coords.length - 1];
  const accent = getComputedStyle(document.body).getPropertyValue('--accent').trim() || '#00c853';
  return `
    <div class="cwrap" id="chartBox">
      <div class="ctip">
        <span style="color:var(--muted);font-size:10px">← Slide Graph →</span>
        <span class="ctip-pill" id="chartTip">${inr(last.sp)} · ${esc(fmtPtDate(last.t))}</span>
      </div>
      <svg class="csvg" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">
        <defs>
          <linearGradient id="dmrxG" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="${accent}" stop-opacity="0.30"/>
            <stop offset="100%" stop-color="${accent}" stop-opacity="0"/>
          </linearGradient>
        </defs>
        <line x1="${pad}" y1="${pad}" x2="${w-pad}" y2="${pad}" stroke="currentColor" stroke-opacity="0.1" stroke-dasharray="3 3"/>
        <line x1="${pad}" y1="${(h/2).toFixed(0)}" x2="${w-pad}" y2="${(h/2).toFixed(0)}" stroke="currentColor" stroke-opacity="0.1" stroke-dasharray="3 3"/>
        <path d="${area}" fill="url(#dmrxG)"/>
        <path d="${line}" fill="none" stroke="${accent}" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"/>
        <line id="scrubLine" x1="${last.x.toFixed(1)}" y1="${pad}" x2="${last.x.toFixed(1)}" y2="${h - pad}" stroke="${accent}" stroke-width="1.5" stroke-dasharray="3 3" opacity="0.9"/>
        <circle id="scrubDot" cx="${last.x.toFixed(1)}" cy="${last.y.toFixed(1)}" r="5" fill="${accent}" stroke="var(--surface)" stroke-width="2"/>
      </svg>
    </div>
  `;
}

function bindChartScrub() {
  const box = document.getElementById('chartBox');
  const tip = document.getElementById('chartTip');
  const sLine = document.getElementById('scrubLine');
  const sDot = document.getElementById('scrubDot');
  if (!box || !tip || !_chartCoords.length) return;
  const upd = (clientX) => {
    const r = box.getBoundingClientRect();
    const pct = Math.max(0, Math.min(1, (clientX - r.left) / Math.max(1, r.width)));
    const idx = Math.min(_chartCoords.length - 1, Math.round(pct * (_chartCoords.length - 1)));
    const pt = _chartCoords[idx];
    tip.textContent = `${inr(pt.sp)} · ${fmtPtDate(pt.t)}`;
    if (sLine) { sLine.setAttribute('x1', pt.x.toFixed(1)); sLine.setAttribute('x2', pt.x.toFixed(1)); }
    if (sDot) { sDot.setAttribute('cx', pt.x.toFixed(1)); sDot.setAttribute('cy', pt.y.toFixed(1)); }
  };
  box.onpointerdown = (e) => { upd(e.clientX); };
  box.onpointermove = (e) => { if (e.buttons > 0 || e.pointerType === 'mouse') upd(e.clientX); };
  box.ontouchstart = (e) => { if (e.touches && e.touches[0]) upd(e.touches[0].clientX); };
  box.ontouchmove = (e) => { if (e.touches && e.touches[0]) upd(e.touches[0].clientX); };
}

function calcCustomBill(p) {
  const sel = S.selCpn[p.id];
  if (!sel) {
    return { code: p.coupon || '', sav: Number(p.coupon_sav || 0), deliv: Number(p.deliv || 0), pfee: Number(p.pfee || 0), pay: Number(p.pay || p.price || 0) };
  }
  if (sel === '__NONE__') {
    const deliv = Number(p.deliv || 0), pfee = Number(p.pfee || 0);
    return { code: '', sav: 0, deliv, pfee, pay: Number(p.price || 0) + deliv + pfee };
  }
  const c = (p.coupons || []).find(x => x.code === sel);
  if (!c) {
    return { code: p.coupon || '', sav: Number(p.coupon_sav || 0), deliv: Number(p.deliv || 0), pfee: Number(p.pfee || 0), pay: Number(p.pay || p.price || 0) };
  }
  const pfee = Number(p.pfee || 0);
  if (c.note === 'Free Delivery') {
    return { code: c.code, sav: 0, deliv: 0, pfee, pay: Number(p.price || 0) + pfee, freeDeliv: true };
  }
  const sav = Number(c.sav || 0);
  const deliv = Number(p.deliv || 0);
  return { code: c.code, sav, deliv, pfee, pay: Math.max(0, Number(p.price || 0) - sav) + deliv + pfee };
}

function renderDetailSheet(resetScroll = false) {
  const sh = document.getElementById('detailSheet');
  const prevShScroll = resetScroll ? 0 : sh.scrollTop;
  const prevBodyEl = sh.querySelector('.sbody');
  const prevBodyScroll = (resetScroll || !prevBodyEl) ? 0 : prevBodyEl.scrollTop;
  const p = (S.data && S.data.products || []).find(x => x.id === S.detailPid);
  if (!p) { closeDeal(); return; }
  const al = (S.data.alerts || []).find(a => a.pid === p.id);
  const lsz = liveSizes(p);
  const osz = oosSizes(p);
  const h = S.detailHist || {};
  const ptsAll = h.points || [];
  const ptsView = filterHistoryPoints(ptsAll, S.detailHistRange);
  const sps = ptsView.map(x => Number(x.sp || 0)).filter(v => v > 0);
  const lowV = sps.length ? Math.min(...sps) : (h.atl || p.low || p.price);
  const highV = sps.length ? Math.max(...sps) : (h.ath || p.ath || p.price);
  const avgV = sps.length ? Math.round(sps.reduce((a, b) => a + b, 0) / sps.length) : (h.avg || p.avg || p.price);

  const an = S.detailAn;
  let anHTML = '<div class="empty" style="padding:14px">Loading stock & coupon timelines...</div>';
  if (!S.detailAnLoading && an) {
    const tabs = [['all','All'],['sizes','Sizes'],['coupons','Coupons'],['price','Price']];
    const szs = an.sizes || [];
    const cps = an.coupons || [];
    const prs = an.prices || [];
    const evs = an.events || [];
    let inner = '';

    if (S.detailAnTab === 'all' || S.detailAnTab === 'sizes') {
      inner += `<div class="ctitle" style="margin-top:4px">${itemEmoji(p.title)} Size Stock Timeline (${szs.length})</div>`;
      inner += !szs.length ? '<div class="tli-sub">Abhi size timeline record nahi hua.</div>' : szs.map(s => `
        <div class="tli ${s.live ? 'live' : 'oos'}">
          <div class="tli-top">
            <span>${s.target ? '🎯 ' : ''}Size ${esc(s.size)} · ${s.live ? '🟢 LIVE' : '⛔ OOS'}</span>
            <span style="font-size:10.5px;color:var(--muted)">${s.in_cnt}× in · ${s.out_cnt}× out</span>
          </div>
          <div class="tli-sub">Status: <b style="color:var(--text)">${esc(s.status || '')}</b> · Live total: <b style="color:var(--text)">${esc(s.total || '0m')}</b></div>
          ${(s.wins || []).slice(0, S.detailAnTab === 'sizes' ? 12 : 3).map(w => `
            <div class="tli-sub">↳ ${esc(w.start)} → ${esc(w.end)} (${esc(w.dur)})</div>
          `).join('')}
        </div>
      `).join('');
    }
    if (S.detailAnTab === 'all' || S.detailAnTab === 'coupons') {
      inner += `<div class="ctitle" style="margin-top:6px">🎟️ Coupon Timeline (${cps.length})</div>`;
      inner += !cps.length ? '<div class="tli-sub">No coupon history yet.</div>' : cps.slice(0, S.detailAnTab === 'coupons' ? 15 : 4).map(c => `
        <div class="tli ${c.active ? 'live' : 'warn'}">
          <div class="tli-top">
            <span>${esc(c.code)} · -${inr(c.sav)} (${inr(c.pay)})</span>
            <span style="font-size:10px;color:${c.active ? 'var(--ok)' : 'var(--muted)'}">${c.active ? 'ACTIVE' : 'ENDED'}</span>
          </div>
          <div class="tli-sub">${esc(c.start)} → ${esc(c.end)} · ${esc(c.dur)}</div>
        </div>
      `).join('');
    }
    if (S.detailAnTab === 'all' || S.detailAnTab === 'price') {
      inner += `<div class="ctitle" style="margin-top:6px">💰 Price Levels (${prs.length})</div>`;
      inner += !prs.length ? '<div class="tli-sub">No price changes recorded yet.</div>' : prs.slice(0, S.detailAnTab === 'price' ? 15 : 5).map(pr => `
        <div class="tli">
          <div class="tli-top"><span>${inr(pr.price)}${pr.diff ? (pr.diff < 0 ? ' (↓' + inr(Math.abs(pr.diff)) + ')' : ' (↑' + inr(pr.diff) + ')') : (pr.initial ? ' (start)' : '')}</span><span style="font-size:10.5px;color:var(--muted)">${esc(pr.dur)}</span></div>
          <div class="tli-sub">${esc(pr.start)} → ${esc(pr.end)}</div>
        </div>
      `).join('');
    }
    if (S.detailAnTab === 'all' && evs.length) {
      inner += `<div class="ctitle" style="margin-top:6px">⚡ Recent Stock Events (${evs.length})</div>` + evs.slice(0, 8).map(ev => {
        const isIn = (ev.type || '').toUpperCase() === 'IN';
        const txt = isIn
          ? `Size ${ev.size} restocked · ${ev.live ? 'Live now' : ('was live ' + ev.dur)}`
          : `Size ${ev.size} removed · was live ${ev.dur || '0m'}`;
        return `
          <div class="tli ${isIn ? 'live' : 'oos'}">
            <div class="tli-top"><span>${isIn ? '🟢' : '⛔'} ${esc(txt)}</span><span style="font-size:10px;color:var(--muted)">${esc(ev.time)}</span></div>
          </div>
        `;
      }).join('');
    }
    anHTML = `
      <div class="sgrid">
        <div class="sbox"><div class="slbl">Checks</div><div class="sval">${an.checks || 0}</div></div>
        <div class="sbox"><div class="slbl">Credits</div><div class="sval">${an.credits || 0} cr</div></div>
        <div class="sbox"><div class="slbl">OOS Ignored</div><div class="sval">${an.oos_ignored || 0}</div></div>
      </div>
      <div class="brow c4">
        ${tabs.map(([k, lbl]) => `<button class="btn sm ${S.detailAnTab === k ? 'pri' : ''}" data-antab="${k}">${lbl}</button>`).join('')}
      </div>
      <div style="display:flex;flex-direction:column;gap:7px">${inner}</div>
      <div class="brow c2" style="margin-top:4px">
        <button class="btn sm" data-act="toggleAnScope">${S.detailAnScope === 'all' ? 'Scope: All-Time' : 'Scope: Since Reset'}</button>
        <button class="btn sm err" data-act="resetAn" data-pid="${p.id}" data-aid="${al ? al.id : 0}">🧹 Reset Stats</button>
      </div>
    `;
  }

  sh.innerHTML = `
    <div class="shead">
      <button class="btn sm" style="width:auto;padding:0 10px" data-act="closeDeal">← Deals</button>
      <span class="stitle">${esc(p.brand || p.store)} · ${esc(p.store.toUpperCase())}</span>
      ${(() => { const ag = fmtAgo(p.checked_epoch, p.checked_ago); return `<span class="fresh ${ag.stale ? 'stale' : ''}">● ${esc(ag.text)}</span>`; })()}
    </div>
    <div class="sbody">
      <div class="card">
        <div style="display:flex;gap:10px;align-items:flex-start">
          <div class="dthumb" style="width:70px;height:86px;cursor:pointer" data-act="openGallery" data-gsrc="detail">
            ${p.img ? `<img src="${esc(p.img)}" alt="">` : '<span style="font-size:24px">🛍️</span>'}
            ${(p.images && p.images.length > 1) ? `<span style="position:absolute;top:3px;right:3px;background:rgba(0,0,0,.72);color:#fff;font-size:9px;font-weight:800;padding:1px 5px;border-radius:6px">🖼️ ${p.images.length}</span>` : ''}
            <span class="dplat">${esc(p.store)}</span>
          </div>
          <div style="flex:1;min-width:0;display:flex;flex-direction:column;gap:4px">
            <div style="font-size:13.5px;font-weight:900;line-height:1.28">${esc(p.title)}</div>
            ${(() => { const sm = (S.lastScrapeMeta && S.lastScrapeMeta[p.id]) || (p.last_spd != null ? { s: p.last_spd, cr: p.last_cr } : null); return `<div style="font-size:10.5px;color:var(--muted)">${p.color ? esc(p.color) + ' · ' : ''}Scraped: <b style="color:var(--text)">${esc(p.checked_at)}</b>${sm ? ` · <b style="color:var(--ok)">⚡ ${sm.s}s${sm.cr != null ? ' · ' + sm.cr + ' cr' : ''}</b>` : ''}</div>`; })()}
            <div class="dprices">
              <span class="pnow" style="font-size:18px">${inr(p.price)}</span>
              ${p.mrp > p.price ? `<span class="pmrp">${inr(p.mrp)}</span>` : ''}
              ${p.off > 0 ? `<span class="poff">${p.off}% OFF</span>` : ''}
            </div>
            <div style="font-size:11px;font-weight:700;color:${lsz.length ? 'var(--ok)' : 'var(--err)'}">${lsz.length ? itemEmoji(p.title) + ' In Stock: ' + esc(lsz.join(', ')) : '⛔ Out of Stock'}</div>
            ${osz.length ? `<div style="font-size:10.5px;color:var(--err)">⛔ OOS: ${esc(osz.join(', '))}</div>` : ''}
          </div>
        </div>
        <div class="brow c4">
          <button class="btn pri" data-act="refreshProd" data-pid="${p.id}">↻ Refresh</button>
          <button class="btn" data-act="openAlertModal" data-pid="${p.id}">${al ? '🔔 Edit' : '🔔 Alert'}</button>
          <button class="btn" data-act="openCoupons" data-pid="${p.id}">🎟️ Cpn (${(p.coupons || []).length})</button>
          <button class="btn" data-act="buyProd" data-url="${esc(p.buy)}">🛒 Buy</button>
        </div>
        <div class="brow ${(p.colors || []).length ? 'c2' : 'c1'}">
          ${(p.colors || []).length ? `<button class="btn sm" data-act="openColors" data-pid="${p.id}">🎨 Colours (${p.colors.length})</button>` : ''}
          <button class="btn sm err" data-act="removeProd" data-pid="${p.id}">🗑️ Untrack</button>
        </div>
      </div>

      ${(() => {
        const b = calcCustomBill(p);
        return `
      <div class="card">
        <div class="chead">
          <span class="ctitle">🧾 ${esc(p.store.toUpperCase())} Order Bill</span>
          ${b.code ? `<button class="mpill" style="border:none;cursor:pointer" data-copy="${esc(b.code)}">${esc(b.code)} 📋</button>` : '<span class="mpill">No Coupon</span>'}
        </div>
        <div class="bill">
          <div class="bline"><span>Selling Price</span><b>${inr(p.price)}</b></div>
          ${b.sav > 0 ? `<div class="bline ok"><span>Coupon (${esc(b.code)})</span><b>-${inr(b.sav)}</b></div>` : (b.freeDeliv ? `<div class="bline ok"><span>Coupon (${esc(b.code)})</span><b>FREE DELIVERY</b></div>` : '')}
          <div class="bline"><span>Delivery Fee</span><b>${b.deliv > 0 ? inr(b.deliv) : 'FREE'}</b></div>
          <div class="bline"><span>Platform Fee</span><b>${b.pfee > 0 ? inr(b.pfee) : 'FREE'}</b></div>
          <div class="btot"><span>FINAL PAYABLE</span><span>${inr(b.pay)}</span></div>
        </div>
      </div>`;
      })()}

      <div class="card">
        <div class="chead">
          <span class="ctitle">📈 Price History</span>
          <div style="display:flex;align-items:center;gap:5px">
            <span class="mpill">${S.detailHistLoading ? '⏳ Loading...' : ((h.warming ? '⏳ Syncing... · ' : '') + ptsAll.length + ' pts')}</span>
            <button class="btn sm" style="width:auto;padding:0 7px;min-height:24px;font-size:11px" data-act="refreshHist" data-pid="${p.id}" ${S.detailHistLoading ? 'disabled' : ''}>↻</button>
          </div>
        </div>
        ${!S.detailHistLoading && (h.fetched_at_str || h.elapsed_s != null) ? (() => {
          const gSpd = h.elapsed_s != null ? ` · <b style="color:var(--ok)">⚡ ${h.elapsed_s}s</b>` : '';
          const gCr = h.credits_used != null ? (Number(h.credits_used) > 0 ? ` · <b>${h.credits_used} cr</b>` : (String(h.source || '').includes('cache') ? ' · 0 cr (Cached)' : ' · 0 cr')) : '';
          return `<div style="font-size:10.5px;color:var(--muted);margin-top:-3px">Synced: <b style="color:var(--text)">${esc(h.fetched_at_str || 'Just now')}</b>${gSpd}${gCr}</div>`;
        })() : ''}
        <div class="brow c5">
          ${['24H','7D','30D','90D','All'].map(r => `<button class="btn sm ${S.detailHistRange === r ? 'pri' : ''}" data-hrange="${r}">${r}</button>`).join('')}
        </div>
        <div class="sgrid c4">
          <div class="sbox"><div class="slbl">Now</div><div class="sval">${inr(p.price)}</div></div>
          <div class="sbox"><div class="slbl">Low</div><div class="sval" style="color:var(--ok)">${inr(lowV)}</div></div>
          <div class="sbox"><div class="slbl">Avg</div><div class="sval">${inr(avgV)}</div></div>
          <div class="sbox"><div class="slbl">High</div><div class="sval" style="color:var(--err)">${inr(highV)}</div></div>
        </div>
        ${S.detailHistLoading ? '<div class="empty" style="padding:18px">Loading live price history...</div>' : buildInlineChart(ptsView)}
      </div>

      <div class="card" id="anSection">
        <div class="chead">
          <span class="ctitle">📊 Detail Analytics & Timelines</span>
          <span class="mpill">${al ? 'Alert #' + al.id : 'Product'}</span>
        </div>
        ${anHTML}
      </div>
    </div>
  `;
  if (!S.detailHistLoading && ptsView.length) bindChartScrub();
  const newBodyEl = sh.querySelector('.sbody');
  if (newBodyEl) {
    newBodyEl.scrollTop = prevBodyScroll;
    if (prevBodyScroll > 0) requestAnimationFrame(() => { newBodyEl.scrollTop = prevBodyScroll; });
  }
  sh.scrollTop = prevShScroll;
}

/* ==================== 2. AJIO SEARCH TAB ==================== */
const SEARCH_PRICE_VALS = [100, 200, 300, 400, 500, 600, 700, 800, 900, 1000, 1100, 1200, 1300, 1400, 1500];
const SEARCH_SORT_OPTS = [
  ['prce-asc', 'Price: Low → High ↑'],
  ['prce-desc', 'Price: High → Low ↓'],
  ['discount-desc', 'Discount: High → Low ↓'],
  ['deal', 'Best Deal (Lowest Net)'],
  ['relevance', 'Ajio Relevance'],
];

function getSmartSizes(q) {
  const ql = String(q || '').toLowerCase();
  if (/\b(shoes?|sneakers?|sandals?|slippers?|sliders?|boots?|loafers?|clogs?|chappals?|footwear|trainers?|runners?|crocs|heels?|flats?)\b/.test(ql)) {
    return { tag: '👟 Shoes', list: [['Any',''],['UK 6','6'],['UK 7','7'],['UK 8','8'],['UK 9','9'],['UK 10','10'],['UK 11','11']] };
  }
  if (/\b(jeans?|denims?|trousers?|pants?|chinos?|cargos?|joggers?|shorts?|pyjamas?|pajamas?|track\s*pants?|bottoms?)\b/.test(ql)) {
    return { tag: '👖 Waist', list: [['Any',''],['28','28'],['30','30'],['32','32'],['34','34'],['36','36'],['38','38'],['40','40']] };
  }
  if (/\bshirts?\b/.test(ql) && !/\b(t[\s-]?shirts?|polos?|sweatshirts?)\b/.test(ql)) {
    return { tag: '👔 Shirt', list: [['Any',''],['S (38)','38'],['M (39)','39'],['M/L (40)','40'],['L (42)','42'],['XL (44)','44'],['XXL (46)','46']] };
  }
  if (/\b(kids?|boys?|girls?|baby|toddler|junior)\b/.test(ql)) {
    return { tag: '🧒 Kids', list: [['Any',''],['2-3Y','2-3Y'],['4-5Y','4-5Y'],['6-7Y','6-7Y'],['8-9Y','8-9Y'],['10-11Y','10-11Y'],['12-13Y','12-13Y']] };
  }
  if (/\b(caps?|beanies?|hats?|bags?|backpacks?|wallets?|belts?|watches?|sunglass\w*|perfumes?|socks?|towels?|bedsheets?)\b/.test(ql)) {
    return { tag: '🎒 Size', list: [['Any',''],['Free Size','FS']] };
  }
  return { tag: '👕 Size', list: [['Any',''],['XS','XS'],['S','S'],['M','M'],['L','L'],['XL','XL'],['XXL','XXL'],['3XL','3XL']] };
}

function renderSearchSizeChips(q) {
  const cfg = getSmartSizes(q);
  const picked = new Set(String(S.ssz || '').trim().toUpperCase().split(/[\s,]+/).filter(Boolean));
  return cfg.list.map(([lbl, val]) => {
    const vUp = val.toUpperCase();
    const isOn = vUp ? picked.has(vUp) : picked.size === 0;
    return `<button class="chip ${isOn ? 'on' : ''}" data-act="setSearchSize" data-szval="${esc(val)}">${esc(lbl)}</button>`;
  }).join('');
}

function viewSearch() {
  const sr = S.sres;
  const curMin = String(S.smin || '').trim();
  const curMax = String(S.smax || '').trim();
  return `
    <div class="card">
      <div class="chead">
        <span class="ctitle">🔎 Ajio Live Search</span>
        ${sr ? `<span class="mpill">${sr.items.length} matched · ${sr.elapsed_s}s</span>` : '<span class="mpill">Live API</span>'}
      </div>
      <div class="irow">
        <input class="inp" id="sqInp" placeholder="e.g. Netplay shirt, Levis jeans, ya ART No. 443118128009..." value="${esc(S.sq)}">
        <button class="btn pri" style="width:78px;flex-shrink:0" data-act="runAjioSearch" ${S.sloading ? 'disabled' : ''}>${S.sloading ? '...' : 'Search'}</button>
      </div>
      <div class="brow c3">
        <input class="inp" id="sminInp" type="number" placeholder="Min ₹" value="${esc(S.smin)}" data-act="focusPriceBox" data-ptgt="min" style="${S.priceTarget === 'min' ? 'border-color:var(--accent);box-shadow:0 0 0 1px var(--accent)' : ''}">
        <input class="inp" id="smaxInp" type="number" placeholder="Max ₹" value="${esc(S.smax)}" data-act="focusPriceBox" data-ptgt="max" style="${(S.priceTarget || 'max') === 'max' ? 'border-color:var(--accent);box-shadow:0 0 0 1px var(--accent)' : ''}">
        <input class="inp" id="sszInp" placeholder="Size (M, 39, 9)" value="${esc(S.ssz)}">
      </div>
      <div class="chips" style="margin-top:6px">
        <button class="chip ${!curMin && !curMax ? 'on' : ''}" data-act="setSearchPrice" data-pval="0">Any ₹</button>
        ${SEARCH_PRICE_VALS.map(v => {
          const vs = String(v);
          const isOn = (curMin === vs || curMax === vs);
          return `<button class="chip ${isOn ? 'on' : ''}" data-act="setSearchPrice" data-pval="${v}">₹${v}</button>`;
        }).join('')}
      </div>
      <div class="chips" id="szChipsRow" style="margin-top:5px">
        ${renderSearchSizeChips(S.sq)}
      </div>
      <div class="brow c2">
        <button class="btn" data-act="openSortModal" style="justify-content:space-between;padding:0 12px">
          <span>⇅ ${(SEARCH_SORT_OPTS.find(x => x[0] === S.ssort) || SEARCH_SORT_OPTS[0])[1].replace('Price: Low → High ↑', 'Sort: Price ↑').replace('Price: High → Low ↓', 'Sort: Price ↓').replace('Discount: High → Low ↓', 'Sort: Discount ↓').replace('Best Deal (Lowest Net)', 'Sort: Best Deal').replace('Ajio Relevance', 'Sort: Relevance')}</span>
          <span style="opacity:.65">▾</span>
        </button>
        <button class="btn ${S.scpn ? 'pri' : ''}" data-act="toggleSearchCpn">${S.scpn ? '🎟️ Coupon: ON' : '🎟️ Coupon: OFF'}</button>
      </div>
      ${sr && (sr.brands || []).length ? `
        <div class="chips">
          <button class="chip ${!S.sbrand ? 'on' : ''}" data-sbrand="">All Brands</button>
          ${sr.brands.slice(0, 12).map(b => `<button class="chip ${S.sbrand === (b.name || b) ? 'on' : ''}" data-sbrand="${esc(b.name || b)}">${esc(b.name || b)}${b.count ? ' (' + b.count + ')' : ''}</button>`).join('')}
        </div>
      ` : ''}
    </div>
    ${S.sloading ? '<div class="empty">Searching Ajio live catalog...</div>' : !sr ? '<div class="empty">Keyword daalke <b>Search</b> dabao.</div>' : !sr.items.length ? '<div class="empty">Is exact filter (Word + Price + Size) me koi item nahi mila. Price ya Size change karke try karo.</div>' : `
      ${sr.relaxed ? `<div class="card" style="padding:7px 10px;border-color:var(--warn);font-size:11px;color:var(--warn)">⚡ Exact filter range me 0 mila — closest ${sr.items.length} Ajio results dikha rahe hain.</div>` : ''}
      ${sr.items.map((it, idx) => `
        <div class="dcard" style="cursor:default">
          <div class="dthumb" style="cursor:pointer" data-act="openSearchFull" data-sidx="${idx}">
            ${it.img ? `<img src="${esc(it.img)}" loading="lazy" alt="">` : '<span style="font-size:20px">🛍️</span>'}
            <span class="dplat">AJIO</span>
          </div>
          <div class="dinfo">
            <div class="dtop">
              <span class="dbrand">${esc(it.brand || 'AJIO')}</span>
              ${it.coupon ? `<span class="fresh">🎟️ ${esc(it.coupon)}</span>` : ''}
            </div>
            <div class="dtitle" style="cursor:pointer" data-act="openSearchFull" data-sidx="${idx}">${esc(it.title)}</div>
            ${(it.sizes || []).length ? `<div class="dsz" style="color:var(--ok)">🟢 In Stock: ${esc(it.sizes.slice(0, 8).join(', '))}</div>` : `<div class="dsz" style="color:var(--muted)">📏 Tap for live sizes</div>`}
            ${(it.oos_sizes || []).length ? `<div class="dsz" style="color:var(--err)">⛔ OOS: ${esc(it.oos_sizes.slice(0, 8).join(', '))}</div>` : ''}
            <div class="dprow">
              <div class="dprices">
                <span class="pnow">${inr(it.price)}</span>
                ${it.mrp > it.price ? `<span class="pmrp">${inr(it.mrp)}</span>` : ''}
                ${it.off > 0 ? `<span class="poff">${it.off}%</span>` : ''}
              </div>
              <span class="netpill">Net ${inr(it.pay)}</span>
            </div>
            <div class="brow c2" style="margin-top:4px">
              <button class="btn sm pri" data-act="trackUrl" data-url="${esc(it.url)}">+ Track</button>
              <button class="btn sm" data-act="previewSearchItem" data-sidx="${idx}">👁️ Preview</button>
            </div>
          </div>
        </div>
      `).join('')}
      ${sr.has_more ? `<button class="btn pri" data-act="loadMoreAjio">Load More Results (Page ${sr.next_page + 1})</button>` : ''}
    `}
  `;
}

/* ==================== 3. ALERTS TAB (WITH PRODUCT PHOTOS & EXACT KEYS) ==================== */
function viewAlerts() {
  const alerts = S.data.alerts || [];
  const pmap = {};
  (S.data.products || []).forEach(p => { pmap[p.id] = p; });
  return `
    <div class="brow c3">
      <button class="btn sm" data-act="bulkAlert" data-op="pause">⏸ Pause All</button>
      <button class="btn sm ok" data-act="bulkAlert" data-op="resume">▶ Resume All</button>
      <button class="btn sm err" data-act="bulkAlert" data-op="delete">🗑️ Delete All</button>
    </div>
    ${!alerts.length ? '<div class="empty">Abhi koi alert set nahi hai. <b>Deals</b> me kisi product pe tap karke <b>🔔 Alert</b> set karo.</div>' : alerts.map(a => {
      const p = pmap[a.pid] || {};
      return `
        <div class="card">
          <div style="display:flex;gap:10px;align-items:flex-start">
            <div class="dthumb" style="width:56px;height:68px;cursor:pointer" data-open-deal="${a.pid}">
              ${p.img ? `<img src="${esc(p.img)}" loading="lazy" alt="">` : '<span style="font-size:20px">🔔</span>'}
              <span class="dplat">${esc(p.store || 'ALERT')}</span>
            </div>
            <div style="flex:1;min-width:0;display:flex;flex-direction:column;gap:3px">
              <div class="chead">
                <span class="ctitle">🔔 Alert #${a.id} · ${a.active ? (a.snoozed ? '😴 Snoozed' : '🟢 Active') : '⏸ Paused'}</span>
                <span class="mpill">Every ${a.mins || 5}m</span>
              </div>
              <div style="font-size:12.5px;font-weight:900;line-height:1.25">${esc(p.brand ? p.brand + ' ' : '')}${esc(p.title || ('Product #' + a.pid))}</div>
              <div style="font-size:11px;color:var(--muted)">
                Size: <b style="color:var(--text)">${esc(a.size || 'ALL')}</b> ·
                Target: <b style="color:var(--text)">${a.target > 0 ? inr(a.target) : 'Any Drop'}</b>
                ${a.cpn_new ? ' · 🎟️ New Cpn' : ''}${a.cpn_rem ? ' · 🚫 Cpn Rem' : ''}
              </div>
            </div>
          </div>
          <div class="brow c4">
            <button class="btn sm pri" data-act="alertAnalyse" data-pid="${a.pid}">Analyse</button>
            <button class="btn sm" data-act="openAlertModal" data-pid="${a.pid}">Edit</button>
            <button class="btn sm" data-act="toggleAlert" data-aid="${a.id}" data-on="${a.active ? '0' : '1'}">${a.active ? 'Pause' : 'Resume'}</button>
            <button class="btn sm err" data-act="delAlert" data-aid="${a.id}">Delete</button>
          </div>
        </div>
      `;
    }).join('')}
  `;
}

/* ==================== 4. LOGS & LOGS ANALYSE TAB ==================== */
async function loadLogs(silent = false) {
  if (silent && S.lloading) return;
  S.lloading = true;
  if (!silent && S.tab === 'logs') renderMain();
  try {
    const payload = {
      range: S.lrange,
      date: S.ldate,
      filter: S.lflt,
      q: S.lq,
      page: S.lpage,
      uid: S.luid || 0
    };
    if (silent) payload.__silent = true;
    S.ldata = await api('POST', 'logs/query', payload);
  } catch (e) {
    if (!silent) toast(e.message);
  } finally {
    S.lloading = false;
    if (S.tab === 'logs') renderMain();
  }
}

function viewLogs() {
  const isAdm = !!(S.data && S.data.is_admin);
  const ld = S.ldata;
  const st = (ld && ld.stats) || {};
  const wk = st.work || {};
  const autoA = wk.auto || [0, 0];
  const trkA = wk.track || [0, 0];
  const srchA = wk.search || [0, 0];
  const refA = wk.refresh || [0, 0];
  return `
    ${S.luid ? `
      <div class="card" style="padding:8px 10px">
        <div class="chead">
          <span class="ctitle">👤 User Logs: ${esc(S.luidName || S.luid)}</span>
          <button class="btn sm" style="width:auto;padding:0 10px" data-act="clearLogUid">All Users</button>
        </div>
      </div>
    ` : ''}
    <div class="chips">
      ${[['today','Today'],['yesterday','Yesterday'],['7d','7 Days'],['30d','30 Days'],['all','All-Time']].map(([k,lbl]) => `
        <button class="chip ${!S.ldate && S.lrange === k ? 'on' : ''}" data-lrange="${k}">${lbl}</button>
      `).join('')}
    </div>
    <div class="irow">
      <label style="position:relative;display:flex;align-items:center;justify-content:center;width:116px;flex-shrink:0;height:38px;border-radius:var(--rs);border:1px solid var(--border);background:var(--surface);font-size:11.5px;font-weight:800;color:${S.ldate ? 'var(--accent)' : 'var(--muted)'};cursor:pointer;overflow:hidden">
        <span>${S.ldate ? '📅 ' + esc(S.ldate) : '📅 Date'}</span>
        <input type="date" id="logDateInp" value="${esc(S.ldate)}" style="position:absolute;inset:0;opacity:0;width:100%;height:100%;cursor:pointer">
      </label>
      <input class="inp" id="logQInp" placeholder="Search logs..." value="${esc(S.lq)}">
      <button class="btn pri" style="width:52px;flex-shrink:0" data-act="searchLogs">Go</button>
    </div>
    <div class="chips">
      ${[['all','All'],['alerts','Alerts'],['errors','Errors'],['auto','Auto'],['manual','Manual']].map(([k,lbl]) => `
        <button class="chip ${S.lflt === k ? 'on' : ''}" data-lflt="${k}">${lbl}</button>
      `).join('')}
    </div>

    ${S.lloading && !ld ? '<div class="empty">Loading logs & analyse...</div>' : !ld ? '<div class="empty">Tap Go to load logs.</div>' : `
      <div class="card" style="padding:9px 11px;gap:6px">
        <div class="chead" style="gap:6px">
          <span class="ctitle" style="font-size:11.5px">📊 ${esc(ld.label || 'Today')} · <b style="color:var(--ok)">${st.ok || 0} OK</b> · <b style="color:var(--err)">${st.err || 0} Err</b> · ${(st.credits || 0).toLocaleString('en-IN')} cr</span>
          <div style="display:flex;gap:4px;flex-shrink:0">
            <button class="btn sm" style="width:auto;padding:0 7px;min-height:26px;font-size:11px" data-act="toggleLogStats">${S.logStatsOpen ? '▴' : '▾'}</button>
            <button class="btn sm" style="width:auto;padding:0 7px;min-height:26px;font-size:11px" data-act="reloadLogs">↻</button>
            <button class="btn sm pri" style="width:auto;padding:0 7px;min-height:26px;font-size:11px" data-act="copyActivityLogs">📋</button>
            ${isAdm ? `<button class="btn sm err" style="width:auto;padding:0 7px;min-height:26px;font-size:11px" data-act="clearAllLogs">🗑️</button>` : ''}
          </div>
        </div>
        ${S.logStatsOpen ? `
          <div style="font-size:11px;color:var(--muted);line-height:1.45">
            Auto: <b style="color:var(--text)">${autoA[0]}</b> (${autoA[1]} cr) · Tracks: <b style="color:var(--text)">${trkA[0]}</b> · Search: <b style="color:var(--text)">${srchA[0]}</b> · Refresh: <b style="color:var(--text)">${refA[0]}</b> · Alerts: <b style="color:var(--text)">${wk.alerts || 0}</b>
          </div>
          ${(st.stores || []).length ? `<div style="font-size:11px;color:var(--muted)"><b style="color:var(--text)">Stores:</b> ${st.stores.map(s => `${esc(s.name)} ${esc(s.pct)} (${s.checks} chk · ${s.cr} cr${s.err ? ' · ⚠' + s.err : ''})`).join(' · ')}</div>` : ''}
          ${(st.spenders || []).length ? `<div style="font-size:11px;color:var(--muted)"><b style="color:var(--text)">Top Spenders:</b> ${st.spenders.slice(0, 3).map((x, i) => `${i + 1}. ${esc(x.name)} (${x.cr} cr)`).join(' · ')}</div>` : ''}
        ` : ''}
      </div>

      <div class="card">
        <div class="chead">
          <span class="ctitle">Activity Feed (${ld.total} events)</span>
          <span class="mpill">Page ${ld.page}/${ld.pages}</span>
        </div>
        ${!(ld.logs || []).length ? '<div class="empty" style="padding:16px">Is date/filter me koi log nahi mila.</div>' : (ld.logs || []).map((lg, idx) => {
          const stU = String(lg.st || 'OK').toUpperCase();
          const isErr = stU === 'ERR' || stU === 'ERROR' || stU === 'FAIL' || String(lg.ev || '').toUpperCase() === 'ERROR';
          const isAlert = stU === 'ALERT' || String(lg.ev || '').toUpperCase().includes('ALERT');
          return `
            <div class="log-row ${isErr ? 'err' : (isAlert ? 'warn' : '')}" data-log-idx="${idx}">
              <div class="tli-top">
                <span>${isErr ? '🔴' : (isAlert ? '🔔' : '🟢')} ${esc(lg.ev || 'INFO')} · ${esc(lg.user || 'System')}</span>
                <span style="font-size:10px;color:var(--muted)">${esc(lg.t || '')}</span>
              </div>
              <div class="tli-sub"><b style="color:var(--text)">${esc(lg.title || 'Event')}</b> · ${lg.cr || 0} cr</div>
              ${lg.det ? `<div class="tli-sub">${esc(String(lg.det).replace(/\s*·\s*Key\s+[^|\n]+/gi, "").slice(0, 110))}</div>` : ''}
            </div>
          `;
        }).join('')}
        ${ld.pages > 1 ? `
          <div class="brow c2">
            <button class="btn sm" data-act="logPage" data-p="${ld.page - 1}" ${ld.page <= 1 ? 'disabled' : ''}>← Prev</button>
            <button class="btn sm" data-act="logPage" data-p="${ld.page + 1}" ${ld.page >= ld.pages ? 'disabled' : ''}>Next →</button>
          </div>
        ` : ''}
      </div>
    `}
  `;
}

/* ==================== 5. ADMIN / SETTINGS TAB (100% EXACT BACKEND KEYS) ==================== */
function viewAdmin() {
  const isAdm = !!(S.data && S.data.is_admin);
  const wvOn = !!(S.data && S.data.webview);
  const cards = (S.data && S.data.wallet) || [];
  if (!isAdm) {
    const cr = (S.data && S.data.credits) || {};
    return `
      <div class="card">
        <div class="chead"><span class="ctitle">💳 My Credits & Preferences</span><span class="mpill">${cr.used || 0} cr · Limit ${cr.limit > 0 ? cr.limit : '∞'}</span></div>
        <div class="chkrow"><span>📱 Mini-App Mode</span><button class="btn sm ${wvOn ? 'pri' : ''}" style="width:76px" data-act="toggleWebview" data-on="${wvOn ? '0' : '1'}">${wvOn ? 'ON' : 'OFF'}</button></div>
        <div>
          <span class="lbl">Bank Cards (Extra Offers)</span>
          <div class="brow c4">
            ${['hdfc','icici','sbi','axis'].map(c => `<button class="btn sm ${cards.includes(c) ? 'pri' : ''}" data-act="toggleWallet" data-card="${c}">${c.toUpperCase()}</button>`).join('')}
          </div>
        </div>
      </div>
    `;
  }

  const adm = S.data.admin || {};
  let subHTML = '';
  if (S.admSub === 'keys') {
    const keys = adm.keys || [];
    subHTML = `
      <div class="brow c3">
        <button class="btn sm pri" data-act="openAddKeys">+ Add Keys</button>
        <button class="btn sm" data-act="checkKeys">↻ Check All</button>
        <button class="btn sm err" data-act="pruneKeys">🧹 Expired</button>
      </div>
      <div class="card">
        <div class="chead"><span class="ctitle">🌐 IP API · Keys (${keys.length})</span><span class="mpill">${Number(adm.pool_rem || 0).toLocaleString('en-IN')} cr</span></div>
        ${!keys.length ? '<div class="empty" style="padding:12px">No IP API keys added.</div>' : keys.map((k, i) => `
          <div class="chkrow">
            <div style="min-width:0">
              <div style="font-size:12px;font-weight:900">#${i + 1} · IP API · ${esc(k.masked || 'Key')}</div>
              <div style="font-size:10.5px;color:var(--muted)">${k.rem != null ? Number(k.rem).toLocaleString('en-IN') + ' cr' : 'Unchecked'}${k.exp ? ' · Exp: ' + esc(k.exp) : ''}</div>
            </div>
            <button class="btn sm err" style="width:56px;flex-shrink:0" data-act="rmKey" data-idx="${k.idx}">Del</button>
          </div>
        `).join('')}
      </div>
    `;
  } else if (S.admSub === 'users') {
    const users = adm.users || [];
    subHTML = !users.length ? '<div class="empty">No users found.</div>' : users.map(u => `
      <div class="card">
        <div class="chead">
          <span class="ctitle">${esc(u.name || u.cid)}</span>
          <span class="mpill" style="color:${u.status==='allowed'?'var(--ok)':'var(--err)'}">${esc(u.status)}</span>
        </div>
        <div style="font-size:11px;color:var(--muted)">
          ID: <b style="color:var(--text)">${u.cid}</b> · Links: ${u.links} · Alerts: ${u.alerts} · Today: ${u.cr_today} cr · Limit: ${u.lim > 0 ? u.lim : '∞'}
        </div>
        <div class="brow c4">
          <button class="btn sm" data-act="userLinks" data-cid="${u.cid}" data-name="${esc(u.name || u.cid)}">Links</button>
          <button class="btn sm pri" data-act="userLogs" data-cid="${u.cid}" data-name="${esc(u.name || u.cid)}">Logs</button>
          <button class="btn sm" data-act="userLimit" data-cid="${u.cid}" data-cur="${u.lim}">Limit</button>
          <button class="btn sm ${u.status==='allowed'?'err':'ok'}" data-act="userStatus" data-cid="${u.cid}" data-st="${u.status==='allowed'?'blocked':'allowed'}">${u.status==='allowed'?'Block':'Allow'}</button>
        </div>
      </div>
    `).join('');
  } else if (S.admSub === 'proxies') {
    const pxs = adm.proxies || [];
    subHTML = `
      <div class="brow c2">
        <button class="btn sm pri" data-act="openAddProxies">+ Add Proxies</button>
        <button class="btn sm err" data-act="clearProxies">Clear Proxies</button>
      </div>
      <div class="card">
        <div class="chead"><span class="ctitle">Proxies (${adm.proxies_count || pxs.length})</span></div>
        ${!pxs.length ? '<div class="empty" style="padding:12px">No custom proxies configured.</div>' : pxs.map((px, i) => `<div class="tli-sub">#${i + 1} ${esc(px)}</div>`).join('')}
      </div>
    `;
  } else if (S.admSub === 'ocr') {
    const oc = S.ocrdata || {};
    const qa = S.qadata || null;
    subHTML = `
      <div class="card">
        <div class="chead">
          <span class="ctitle">📷 OCR Scanner & Auto-QA</span>
          <span class="mpill" style="color:${oc.configured ? 'var(--ok)' : 'var(--warn)'}">${oc.configured ? '● ' + esc(oc.masked || 'Custom') : '● Demo Key'}</span>
        </div>
        <div class="sgrid c4">
          <div class="sbox"><div class="slbl">Engine</div><div class="sval" style="font-size:12px">OCR E2</div></div>
          <div class="sbox"><div class="slbl">Free/mo</div><div class="sval" style="font-size:12px">25,000</div></div>
          <div class="sbox"><div class="slbl">JS Bugs</div><div class="sval" style="color:${(oc.js_errors||0)?'var(--err)':'var(--ok)'}">${oc.js_errors || 0}</div></div>
          <div class="sbox"><div class="slbl">Slow ≥3s</div><div class="sval" style="color:${(oc.slow_apis||0)?'var(--warn)':'var(--ok)'}">${oc.slow_apis || 0}</div></div>
        </div>
        <div class="irow">
          <input class="inp" id="ocrKeyInp" type="password" placeholder="Paste OCR.Space free API key">
          <button class="btn pri" style="width:72px;flex-shrink:0" data-act="saveOcrKey">Save</button>
        </div>
        <div class="brow c2">
          <button class="btn sm pri" data-act="runOcrDiag">${S.qaloading ? '⏳ Testing...' : '🧪 Run Auto-QA'}</button>
          <button class="btn sm" data-act="copyOcrDiag">📋 Copy QA Report</button>
        </div>
      </div>
      ${qa ? `
        <div class="card">
          <div class="chead"><span class="ctitle">📊 Live QA Result</span><span class="mpill">DB ${qa.db_ping_ms || 0}ms</span></div>
          <div style="font-size:11.5px;color:var(--muted)">JS Errors: <b style="color:${qa.js_errors?'var(--err)':'var(--ok)'}">${qa.js_errors||0}</b> · API Errors: <b style="color:${qa.api_errors?'var(--err)':'var(--ok)'}">${qa.api_errors||0}</b> · Slow APIs: <b style="color:${qa.slow_apis?'var(--warn)':'var(--ok)'}">${qa.slow_apis||0}</b></div>
        </div>
      ` : ''}
      <div class="card">
        <div class="chead"><span class="ctitle">🐞 Captured Bug & Slow Feed (${(oc.events || []).length})</span><button class="btn sm" style="width:auto;padding:0 10px" data-act="loadOcrStats">↻</button></div>
        ${!(oc.events || []).length ? '<div class="empty" style="padding:14px">Abhi koi JS/Button/API bug capture nahi hua ✅</div>' : (oc.events || []).slice().reverse().map(ev => `
          <div class="log-row ${String(ev.kind||'').includes('ERR') ? 'err' : 'warn'}">
            <div class="tli-top"><span>${esc(ev.kind)} · ${esc(ev.name)}</span><span style="font-size:10px;color:var(--muted)">${esc(ev.ts)} · ${ev.ms || 0}ms</span></div>
            <div class="tli-sub">${esc(ev.detail || '')}</div>
          </div>
        `).join('')}
      </div>
    `;
  } else if (S.admSub === 'render') {
    const rd = S.rdata;
    const stCol = !rd ? 'var(--muted)' : (rd.status === 'HEALTHY' ? 'var(--ok)' : (rd.status === 'CRITICAL' ? 'var(--err)' : 'var(--warn)'));
    subHTML = `
      <div class="card">
        <div class="chead">
          <span class="ctitle">🖥️ Render Server Health</span>
          <span class="mpill" style="color:${stCol}">${rd ? esc(rd.status) : 'Checking...'}</span>
        </div>
        ${S.rloading && !rd ? '<div class="empty" style="padding:14px">Checking Render RAM, DB & live logs...</div>' : !rd ? '<button class="btn pri" data-act="checkRender">↻ Run Health Check</button>' : `
          <div style="font-size:11px;color:var(--muted)">
            Deploy: <b style="color:var(--text)">#${esc(rd.deploy_num)} (${esc(rd.build)})</b> · Started: <b style="color:var(--text)">${esc(rd.started_at)}</b>
          </div>
          <div class="sgrid c4">
            <div class="sbox"><div class="slbl">RAM</div><div class="sval" style="color:${rd.ram_mb>=380?'var(--err)':'var(--ok)'}">${rd.ram_mb} MB</div></div>
            <div class="sbox"><div class="slbl">DB Ping</div><div class="sval" style="color:${rd.db_ok?'var(--ok)':'var(--err)'}">${rd.db_ok ? rd.db_ms + 'ms' : 'ERR'}</div></div>
            <div class="sbox"><div class="slbl">Uptime</div><div class="sval">${esc(rd.uptime)}</div></div>
            <div class="sbox"><div class="slbl">Errors</div><div class="sval" style="color:${rd.err_count>0?'var(--err)':'var(--ok)'}">${rd.err_count}</div></div>
          </div>
          <div style="font-size:11px;color:var(--muted)">
            DB: <b style="color:var(--text)">${esc(rd.db_mode)}</b> · Monitor: <b style="color:${rd.monitor_ok?'var(--ok)':'var(--err)'}">${esc(rd.monitor_ago)}</b> · Warns: <b style="color:var(--text)">${rd.warn_count}</b>
          </div>
          ${(rd.problems || []).length ? `
            <div class="card" style="background:var(--surface2);border-color:var(--err);padding:8px 10px;gap:4px">
              <div class="ctitle" style="color:var(--err)">⚠️ Problems Detected (${rd.problems.length})</div>
              ${rd.problems.map(pr => `<div class="tli-sub" style="color:var(--text)">• ${esc(pr)}</div>`).join('')}
            </div>
          ` : `<div style="font-size:11.5px;color:var(--ok)">✅ Koi server problem detect nahi hui — sab smooth chal raha hai.</div>`}
          <div class="brow c3">
            <button class="btn sm pri" data-act="checkRender">↻ Check</button>
            <button class="btn sm" data-act="copyRenderLogs">📋 Copy</button>
            <button class="btn sm" data-act="dlRenderLogs">⬇️ .txt</button>
          </div>
        `}
      </div>
      <div class="card">
        <div class="chead">
          <span class="ctitle">📄 Current Deploy Render Logs</span>
          <span class="mpill">${rd ? (rd.logs || []).length + '/' + (rd.total_buffered || 0) : '0'}</span>
        </div>
        <div class="chips">
          ${[['all','Since Deploy'],['err','Errors & Warns'],['1h','Last 1h'],['6h','Last 6h']].map(([k,lbl]) => `
            <button class="chip ${S.rflt === k ? 'on' : ''}" data-rflt="${k}">${lbl}</button>
          `).join('')}
        </div>
        <div class="irow">
          <input class="inp" id="renderQInp" placeholder="Filter Render logs (error, timeout, ajio)..." value="${esc(S.rq)}">
          <button class="btn pri" style="width:52px;flex-shrink:0" data-act="searchRenderLogs">Go</button>
        </div>
        ${!rd ? '' : !(rd.logs || []).length ? '<div class="empty" style="padding:14px">Is filter me koi Render log nahi mila.</div>' : (rd.logs || []).slice(0, 80).map((lg, i) => {
          const isE = lg.lvl === 'ERROR' || lg.lvl === 'CRITICAL';
          const isW = lg.lvl === 'WARNING';
          return `
            <div class="log-row ${isE ? 'err' : (isW ? 'warn' : '')}" data-rlog-idx="${i}">
              <div class="tli-top">
                <span>${isE ? '🔴' : (isW ? '🟡' : '🟢')} ${esc(lg.lvl)} · ${esc(lg.name)}</span>
                <span style="font-size:10px;color:var(--muted)">${esc(lg.t)}</span>
              </div>
              <div class="tli-sub" style="color:var(--text)">${esc(lg.msg.slice(0, 140))}</div>
            </div>
          `;
        }).join('')}
      </div>
    `;
  } else {
    const cfg = adm.config || {};
    subHTML = `
      <div class="card">
        <div class="chead"><span class="ctitle">Bot Controls</span></div>
        <div class="chkrow"><span>⚡ Adaptive Polling</span><button class="btn sm ${adm.adaptive ? 'pri' : ''}" style="width:74px" data-act="admToggle" data-key="adaptive">${adm.adaptive ? 'ON' : 'OFF'}</button></div>
        <div class="chkrow"><span>🌙 Quiet Hours</span><button class="btn sm ${adm.quiet ? 'pri' : ''}" style="width:74px" data-act="admToggle" data-key="quiet">${adm.quiet ? 'ON' : 'OFF'}</button></div>
        <div class="chkrow"><span>🔗 Affiliate Links</span><button class="btn sm ${adm.aff ? 'pri' : ''}" style="width:74px" data-act="admToggle" data-key="aff">${adm.aff ? 'ON' : 'OFF'}</button></div>
        <div class="chkrow"><span>🔥 Loot Auto-Post</span><button class="btn sm ${adm.loot ? 'pri' : ''}" style="width:74px" data-act="admToggle" data-key="loot">${adm.loot ? 'ON' : 'OFF'}</button></div>
        <div class="chkrow"><span>📱 Mini-App Mode</span><button class="btn sm ${wvOn ? 'pri' : ''}" style="width:74px" data-act="toggleWebview" data-on="${wvOn ? '0' : '1'}">${wvOn ? 'ON' : 'OFF'}</button></div>
        <div class="irow">
          <input class="inp" id="intInp" type="number" min="1" max="1440" value="${adm.interval || 5}" placeholder="Interval (min)">
          <button class="btn pri" style="width:108px;flex-shrink:0" data-act="saveInterval">Save Min</button>
        </div>
        <div>
          <span class="lbl">Bank Wallet Cards</span>
          <div class="brow c4">
            ${['hdfc','icici','sbi','axis'].map(c => `<button class="btn sm ${cards.includes(c) ? 'pri' : ''}" data-act="toggleWallet" data-card="${c}">${c.toUpperCase()}</button>`).join('')}
          </div>
        </div>
      </div>
      <div class="card">
        <div class="chead"><span class="ctitle">Fees & Affiliate Config</span></div>
        <div class="brow c3">
          <div><span class="lbl">Delivery ₹</span><input class="inp" id="cfgDeliv" type="number" value="${esc(cfg.fee_delivery ?? 99)}"></div>
          <div><span class="lbl">Free Min ₹</span><input class="inp" id="cfgFreeMin" type="number" value="${esc(cfg.fee_free_min ?? 799)}"></div>
          <div><span class="lbl">Platform ₹</span><input class="inp" id="cfgPlatFee" type="number" value="${esc(cfg.fee_platform ?? 23)}"></div>
        </div>
        <div class="brow c2">
          <div><span class="lbl">Amazon Tag</span><input class="inp" id="cfgAmzTag" value="${esc(cfg.aff_amazon_tag || '')}"></div>
          <div><span class="lbl">Flipkart ID</span><input class="inp" id="cfgFkId" value="${esc(cfg.aff_flipkart_id || '')}"></div>
        </div>
        <button class="btn pri" data-act="saveCfg">Save Config</button>
      </div>
    `;
  }

  return `
    <div class="brow c5">
      ${[['keys','Keys'],['users','Users'],['proxies','Proxies'],['cfg','Config'],['render','Render'],['ocr','📷 OCR']].map(([k,l]) => `<button class="btn sm ${S.admSub===k?'pri':''}" data-admsub="${k}">${l}</button>`).join('')}
    </div>
    ${subHTML}
  `;
}

/* ==================== GLOBAL EVENT HANDLERS ==================== */
document.getElementById('darkToggle').onclick = () => {
  colorMode = colorMode === 'dark' ? 'light' : 'dark';
  applyTheme();
  if (S.detailPid) renderDetailSheet();
};
document.getElementById('thBtn').onclick = () => {
  themeIdx = (themeIdx + 1) % THEMES.length;
  applyTheme();
  if (S.detailPid) renderDetailSheet();
};
document.getElementById('crPill').onclick = () => {
  closeDeal();
  const isAdm = !!(S.data && S.data.is_admin);
  S.tab = 'admin';
  if (isAdm) S.admSub = 'keys';
  renderDock();
  renderMain();
  toast(isAdm ? 'Credit Store opened' : 'My Credits & Settings');
};
document.getElementById('refAllBtn').onclick = () => { loadData(); if (S.tab === 'logs') loadLogs(); toast('Synced!'); };
document.getElementById('modalClose').onclick = closeModal;
document.getElementById('modalBack').onclick = (e) => { if (e.target.id === 'modalBack') closeModal(); };

document.addEventListener('input', (e) => {
  if (e.target.id === 'dealSearch') { S.q = e.target.value; const dl = document.getElementById('dealsList'); if (dl) dl.innerHTML = renderDealsCards(); }
  if (e.target.id === 'logDateInp') { S.ldate = e.target.value; S.lpage = 1; loadLogs(); }
  if (e.target.id === 'ssortSel') { S.ssort = e.target.value; if (S.sres) applySearchFilters(true); }
});

document.addEventListener('input', (e) => {
  if (e.target && e.target.id === 'sqInp') {
    S.sq = e.target.value;
    const row = document.getElementById('szChipsRow');
    if (row) row.innerHTML = renderSearchSizeChips(S.sq);
  }
  if (e.target && (e.target.id === 'sminInp' || e.target.id === 'smaxInp')) {
    if (e.target.id === 'sminInp') S.smin = e.target.value.trim();
    if (e.target.id === 'smaxInp') S.smax = e.target.value.trim();
  }
  if (e.target && e.target.id === 'sszInp') {
    S.ssz = e.target.value;
  }
});

document.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && e.target && e.target.id === 'sqInp') {
    S.sbrand = '';
    runAjioSearch(0);
  }
});

document.addEventListener('click', async (e) => {
  const nav = e.target.closest('[data-nav]');
  if (nav) {
    S.tab = nav.dataset.nav;
    closeDeal();
    renderDock();
    renderMain();
    if (S.tab === 'logs' && !S.ldata) loadLogs();
    return;
  }
  const plat = e.target.closest('[data-plat]');
  if (plat) { S.plat = plat.dataset.plat; renderMain(); return; }

  const openD = e.target.closest('[data-open-deal]');
  if (openD) { openDeal(Number(openD.dataset.openDeal)); return; }

  const hrange = e.target.closest('[data-hrange]');
  if (hrange) { S.detailHistRange = hrange.dataset.hrange; renderDetailSheet(); return; }

  const antab = e.target.closest('[data-antab]');
  if (antab) { S.detailAnTab = antab.dataset.antab; renderDetailSheet(); return; }

  const copyEl = e.target.closest('[data-copy]');
  if (copyEl) { copyText(copyEl.dataset.copy, `Copied ${copyEl.dataset.copy}`); return; }

  const lrange = e.target.closest('[data-lrange]');
  if (lrange) { S.lrange = lrange.dataset.lrange; S.ldate = ''; S.lpage = 1; loadLogs(); return; }

  const lflt = e.target.closest('[data-lflt]');
  if (lflt) { S.lflt = lflt.dataset.lflt; S.lpage = 1; loadLogs(); return; }

  const sbrand = e.target.closest('[data-sbrand]');
  if (sbrand) { S.sbrand = sbrand.dataset.sbrand; if (S.sresAll.length) applySearchFilters(true); else runAjioSearch(0); return; }

  const admsub = e.target.closest('[data-admsub]');
  if (admsub) {
    S.admSub = admsub.dataset.admsub;
    renderMain();
    if (S.admSub === 'render' && !S.rdata) loadRenderHealth();
    if (S.admSub === 'ocr' && !S.ocrdata) loadOcrStats();
    return;
  }
  const rflt = e.target.closest('[data-rflt]');
  if (rflt) { S.rflt = rflt.dataset.rflt; loadRenderHealth(); return; }
  const rlog = e.target.closest('[data-rlog-idx]');
  if (rlog && S.rdata && S.rdata.logs) {
    const lg = S.rdata.logs[Number(rlog.dataset.rlogIdx)];
    if (lg) {
      openModal('🖥️ Render Log Entry', `
        <div class="bill">
          <div class="bline"><span>Level</span><b>${esc(lg.lvl)}</b></div>
          <div class="bline"><span>Logger</span><b>${esc(lg.name)}</b></div>
          <div class="bline"><span>Time (IST)</span><b>${esc(lg.t)}</b></div>
        </div>
        <div class="card" style="background:var(--surface2)">
          <div style="font-size:11.5px;word-break:break-word;white-space:pre-wrap">${esc(lg.msg)}</div>
        </div>
        <button class="btn sm pri" data-copy="${esc(lg.msg)}">📋 Copy Message</button>
      `);
    }
    return;
  }

  const logRow = e.target.closest('[data-log-idx]');
  if (logRow && S.ldata && S.ldata.logs) {
    const lg = S.ldata.logs[Number(logRow.dataset.logIdx)];
    if (lg) {
      openModal('📜 Log Detail', `
        <div class="bill">
          <div class="bline"><span>Event</span><b>${esc(lg.ev || 'INFO')}</b></div>
          <div class="bline"><span>Status</span><b>${esc(lg.st || 'OK')}</b></div>
          <div class="bline"><span>Time (IST)</span><b>${esc(lg.t || '-')}</b></div>
          <div class="bline"><span>User</span><b>${esc(lg.user || 'System')}</b></div>
          <div class="bline"><span>Credits</span><b>${lg.cr || 0} cr</b></div>
        </div>
        <div class="card" style="background:var(--surface2)">
          <div class="ctitle">Product / Details</div>
          <div style="font-size:12.5px;font-weight:900">${esc(lg.title || '-')}</div>
          <div style="font-size:11.5px;color:var(--muted);word-break:break-word">${esc(lg.det || '-')}</div>
          ${lg.url ? `<button class="btn sm" data-act="buyProd" data-url="${esc(lg.url)}">Open Store URL ›</button>` : ''}
        </div>
      `);
    }
    return;
  }

  const actEl = e.target.closest('[data-act]');
  if (!actEl) return;
  const act = actEl.dataset.act;

  try {
    if (act === 'closeDeal') { closeDeal(); return; }
    if (act === 'openGallery') {
      const src = actEl.dataset.gsrc || 'detail';
      let imgs = [];
      if (src === 'preview') imgs = S.pvImages || [];
      else {
        const dp = (S.data && S.data.products || []).find(x => x.id === S.detailPid);
        imgs = (dp && dp.images && dp.images.length) ? dp.images : (dp && dp.img ? [dp.img] : []);
      }
      if (imgs.length) openGallery(imgs, 0);
      return;
    }
    if (act === 'closeGallery') { closeGallery(); return; }
    if (act === 'galPrev') { stepGallery(-1); return; }
    if (act === 'galNext') { stepGallery(1); return; }
    if (act === 'galPick') { S.galIdx = Number(actEl.dataset.gidx || 0); renderGallery(); return; }
    if (act === 'buyProd') { if (actEl._holdCopied) { actEl._holdCopied = false; return; } openExt(actEl.dataset.url); return; }

    if (act === 'openPvCoupons') {
      const list = S.pvCoupons || [];
      openModal(`🎟️ Coupons (${list.length})`, !list.length
        ? '<div class="empty">Koi active coupon nahi mila.</div>'
        : list.map(c => `
          <div class="card" style="background:var(--surface2)">
            <div class="chead">
              <strong style="font-size:13.5px">${esc(c.code)}</strong>
              <button class="btn sm pri" style="width:68px" data-copy="${esc(c.code)}">Copy</button>
            </div>
            <div style="font-size:12px;color:${c.sav > 0 || c.note === 'Free Delivery' ? 'var(--ok)' : 'var(--warn)'}">${c.sav > 0 ? 'Save ' + inr(c.sav) : esc(c.note || 'Applicable at checkout')}</div>
            ${c.desc ? `<div style="font-size:11px;color:var(--muted)">${esc(c.desc)}</div>` : ''}
          </div>
        `).join(''));
      return;
    }

    if (act === 'openSearchFull') {
      const it = S.sres && S.sres.items && S.sres.items[Number(actEl.dataset.sidx)];
      if (!it || !it.url) return;
      const existing = (S.data && S.data.products || []).find(p =>
        (it.sku && p.url && p.url.includes(it.sku)) || (p.url && p.url === it.url)
      );
      if (existing) {
        openDeal(existing.id);
        return;
      }
      openSearchDetail(it, false);
      return;
    }
    if (act === 'refreshSearchDetail') {
      if (S.detailSearch && S.detailSearch.item) openSearchDetail(S.detailSearch.item, true);
      return;
    }

    if (act === 'previewSearchItem') {
      const it = S.sres && S.sres.items && S.sres.items[Number(actEl.dataset.sidx)];
      if (!it) return;
      const mTitle = it.brand ? `${it.brand} · AJIO` : 'Live Product Preview';
      openModal(mTitle, `
        <div style="display:flex;gap:12px;align-items:flex-start">
          <div class="dthumb" style="width:86px;height:106px">
            ${it.img ? `<img src="${esc(it.img)}" alt="">` : '<span style="font-size:28px">🛍️</span>'}
            <span class="dplat">AJIO</span>
          </div>
          <div style="flex:1;min-width:0;display:flex;flex-direction:column;gap:5px">
            <div style="font-size:13px;font-weight:900;line-height:1.3">${esc(it.title)}</div>
            <div class="dprices">
              <span class="pnow" style="font-size:17px">${inr(it.price)}</span>
              ${it.mrp > it.price ? `<span class="pmrp">${inr(it.mrp)}</span>` : ''}
              ${it.off > 0 ? `<span class="poff">${it.off}% OFF</span>` : ''}
            </div>
            <div style="font-size:11.5px;color:var(--ok);font-weight:700">Est. Net ${inr(it.pay)}${it.coupon ? ' · 🎟️ ' + esc(it.coupon) : ''}</div>
            <div style="font-size:11px;color:var(--muted)">⏳ Live sizes & coupons fetch ho rahe hain...</div>
          </div>
        </div>
        <div class="brow c2" style="margin-top:10px">
          <button class="btn pri" data-act="trackUrl" data-url="${esc(it.url)}">+ Track Now</button>
          <button class="btn" data-act="buyProd" data-url="${esc(it.url)}">🛒 Buy</button>
        </div>
      `);
      const _myPvId = (S.pvReqId = (S.pvReqId || 0) + 1);
      try {
        S.pvCache = S.pvCache || {};
        const _c = S.pvCache[it.url];
        const pv = (_c && (Date.now() - _c.t) < 120000) ? _c.d : await api('POST', 'search/preview', { url: it.url });
        S.pvCache[it.url] = { t: Date.now(), d: pv };
        if (S.pvReqId !== _myPvId) return;
        const cList = pv.coupons || [];
        S.pvCoupons = cList;
        S.pvImages = (pv.images && pv.images.length) ? pv.images : (pv.img ? [pv.img] : []);
        openModal(pv.brand ? `${pv.brand} · ${pv.platform.toUpperCase()}` : mTitle, `
          <div style="display:flex;gap:12px;align-items:flex-start">
            <div class="dthumb" style="width:88px;height:110px;cursor:pointer" data-act="openGallery" data-gsrc="preview">
              ${pv.img ? `<img src="${esc(pv.img)}" alt="">` : '<span style="font-size:28px">🛍️</span>'}
              ${S.pvImages.length > 1 ? `<span style="position:absolute;top:3px;right:3px;background:rgba(0,0,0,.72);color:#fff;font-size:9px;font-weight:800;padding:1px 5px;border-radius:6px">🖼️ ${S.pvImages.length}</span>` : ''}
              <span class="dplat">${esc((pv.platform || 'ajio').toUpperCase())}</span>
            </div>
            <div style="flex:1;min-width:0;display:flex;flex-direction:column;gap:4px">
              <div style="font-size:13px;font-weight:900;line-height:1.3">${esc(pv.title)}</div>
              ${pv.color ? `<div style="font-size:11px;color:var(--muted)">Colour: ${esc(pv.color)}</div>` : ''}
              <div class="dprices">
                <span class="pnow" style="font-size:18px">${inr(pv.price)}</span>
                ${pv.mrp > pv.price ? `<span class="pmrp">${inr(pv.mrp)}</span>` : ''}
                ${pv.off > 0 ? `<span class="poff">${pv.off}% OFF</span>` : ''}
              </div>
              <div style="font-size:11.5px;color:${(pv.live_sizes || []).length ? 'var(--ok)' : 'var(--err)'}">
                ${(pv.live_sizes || []).length ? '🟢 In Stock: ' + esc(pv.live_sizes.join(', ')) : '⛔ Out of Stock'}
              </div>
              ${(pv.oos_sizes || []).length ? `<div style="font-size:10.5px;color:var(--err)">⛔ OOS: ${esc(pv.oos_sizes.join(', '))}</div>` : ''}
            </div>
          </div>
          <div class="card" style="background:var(--surface2);margin:0">
            <div class="chead">
              <span class="ctitle">🧾 Live Order Bill</span>
              ${pv.best_coupon ? `<button class="mpill" style="border:none;cursor:pointer" data-copy="${esc(pv.best_coupon)}">${esc(pv.best_coupon)} 📋</button>` : '<span class="mpill">No Coupon</span>'}
            </div>
            <div class="bill">
              <div class="bline"><span>Selling Price</span><b>${inr(pv.price)}</b></div>
              ${pv.coupon_sav > 0 ? `<div class="bline ok"><span>Coupon (${esc(pv.best_coupon)})</span><b>-${inr(pv.coupon_sav)}</b></div>` : ''}
              <div class="bline"><span>Delivery Fee</span><b>${pv.deliv > 0 ? inr(pv.deliv) : 'FREE'}</b></div>
              <div class="bline"><span>Platform Fee</span><b>${pv.pfee > 0 ? inr(pv.pfee) : 'FREE'}</b></div>
              <div class="btot"><span>FINAL PAYABLE</span><span>${inr(pv.pay)}</span></div>
            </div>
          </div>
          <div class="brow ${cList.length ? 'c3' : 'c2'}">
            <button class="btn pri" data-act="trackUrl" data-url="${esc(pv.url)}">+ Track</button>
            ${cList.length ? `<button class="btn" data-act="openPvCoupons">🎟️ Cpn (${cList.length})</button>` : ''}
            <button class="btn" data-act="buyProd" data-url="${esc(pv.buy)}">🛒 Buy</button>
          </div>
        `);
      } catch (err) {
        if (S.pvReqId !== _myPvId) return;
        openModal(mTitle, `
          <div class="empty" style="padding:14px">${esc(err.message || 'Live preview fetch fail ho gaya.')}</div>
          <div class="brow c2">
            <button class="btn pri" data-act="trackUrl" data-url="${esc(it.url)}">+ Track Now</button>
            <button class="btn" data-act="buyProd" data-url="${esc(it.url)}">🛒 Open Ajio</button>
          </div>
        `);
      }
      return;
    }

    if (act === 'openTrackModal') {
      openModal('+ Track Product Link(s)', `
        <span class="lbl">Paste Ajio / Myntra / Flipkart / Amazon URLs or Ajio ART No.</span>
        <textarea class="ta" id="trackUrlsTa" placeholder="https://www.ajio.com/... ya 443118128009"></textarea>
        <button class="btn pri" data-act="submitTrack">Start Tracking</button>
      `);
      return;
    }
    if (act === 'submitTrack') {
      const txt = (document.getElementById('trackUrlsTa')?.value || '').trim();
      if (!txt) return toast('Link paste karo');
      actEl.disabled = true; actEl.textContent = 'Tracking...';
      const ex = await api('POST', 'links', { text: txt });
      const links = ex.links || [];
      if (!links.length) { actEl.disabled = false; actEl.textContent = 'Start Tracking'; return toast('Koi valid store link nahi mila'); }
      let ok = 0;
      for (const u of links.slice(0, 8)) {
        try { await api('POST', 'add', { text: u, url: u }); ok++; } catch(_){}
      }
      closeModal();
      toast(`Tracked ${ok}/${links.length} product(s)!`);
      await loadData(true);
      return;
    }

    if (act === 'refreshProd') {
      const pid = Number(actEl.dataset.pid);
      actEl.disabled = true; actEl.textContent = '...';
      toast('Live scrape chal raha hai...');
      try {
        const r = await api('POST', 'product/refresh', { pid });
        if (r && r.product && S.data && Array.isArray(S.data.products)) {
          const idx = S.data.products.findIndex(x => x.id === pid);
          if (idx >= 0) S.data.products[idx] = r.product;
          else S.data.products.unshift(r.product);
        }
        if (r && r.elapsed_s != null) {
          S.lastScrapeMeta[pid] = { s: r.elapsed_s, cr: r.credits_used };
        }
        if (S.detailPid === pid) renderDetailSheet(false);
        renderMain();
        const spdTxt = (r && r.elapsed_s != null) ? (`⚡ Updated in ${r.elapsed_s}s` + (r.credits_used != null ? ` · ${r.credits_used} cr` : '')) : 'Live price updated!';
        toast(spdTxt);
        loadData(true);
      } catch (err) {
        actEl.disabled = false; actEl.textContent = '↻ Refresh';
        toast(err && err.message ? err.message : 'Refresh failed');
      }
      return;
    }

    if (act === 'refreshHist') {
      const pid = Number(actEl.dataset.pid);
      S.detailHistLoading = true;
      renderDetailSheet(false);
      toast('Live price graph sync ho raha hai...');
      try {
        const hr = await api('POST', 'product/history', { pid, force: true });
        if (S.detailPid === pid) {
          S.detailHist = hr;
          S.detailHistLoading = false;
          S.histCache = S.histCache || {};
          S.histCache[pid] = { t: Date.now(), d: hr };
          renderDetailSheet(false);
        }
        const crS = (hr && Number(hr.credits_used || 0) > 0) ? ` · ${hr.credits_used} cr` : ' · 0 cr';
        toast(`📈 Graph synced in ${(hr && hr.elapsed_s != null) ? hr.elapsed_s : '?'}s${crS}`);
        loadData(true);
      } catch (err) {
        if (S.detailPid === pid) { S.detailHistLoading = false; renderDetailSheet(false); }
        toast(err && err.message ? err.message : 'Graph sync failed');
      }
      return;
    }

    if (act === 'removeProd') {
      const pid = Number(actEl.dataset.pid);
      await api('POST', 'product/remove', { pid });
      closeDeal();
      toast('Product untracked');
      await loadData(true);
      return;
    }

    if (act === 'openCoupons') {
      const p = (S.data.products || []).find(x => x.id === Number(actEl.dataset.pid));
      if (!p) return;
      const list = p.coupons || [];
      const curB = calcCustomBill(p);
      openModal(`🎟️ Coupons (${list.length})`, !list.length
        ? '<div class="empty">Is product pe koi active coupon nahi mila.</div>'
        : list.map(c => {
            const isApplied = curB.code && curB.code === c.code;
            const canApply = c.sav > 0 || c.note === 'Free Delivery';
            return `
          <div class="card" style="background:var(--surface2);${isApplied ? 'border-color:var(--accent)' : ''}">
            <div class="chead">
              <strong style="font-size:13.5px">${esc(c.code)}</strong>
              <div style="display:flex;gap:6px;flex-shrink:0">
                ${canApply ? `<button class="btn sm ${isApplied ? 'pri' : ''}" style="width:76px" data-act="applyCoupon" data-pid="${p.id}" data-code="${esc(c.code)}">${isApplied ? '✓ Applied' : 'Apply'}</button>` : ''}
                <button class="btn sm ${canApply ? '' : 'pri'}" style="width:64px" data-copy="${esc(c.code)}">Copy</button>
              </div>
            </div>
            <div style="font-size:12px;color:${c.sav > 0 ? 'var(--ok)' : (c.note === 'Free Delivery' ? 'var(--ok)' : 'var(--warn)')}">${c.sav > 0 ? 'Save ' + inr(c.sav) : (c.note ? esc(c.note) : 'Applicable at checkout')}</div>
            ${c.desc ? `<div style="font-size:11px;color:var(--muted)">${esc(c.desc)}</div>` : ''}
          </div>`;
          }).join('') + `
          <button class="btn sm ${S.selCpn[p.id] === '__NONE__' ? 'pri' : ''}" data-act="applyCoupon" data-pid="${p.id}" data-code="__NONE__">🚫 No Coupon (Remove)</button>
        `);
      return;
    }
    if (act === 'applyCoupon') {
      const pid = Number(actEl.dataset.pid);
      const code = actEl.dataset.code || '';
      const p = (S.data.products || []).find(x => x.id === pid);
      if (!p) return;
      S.selCpn[pid] = code;
      closeModal();
      if (S.detailPid === pid) renderDetailSheet();
      const b = calcCustomBill(p);
      if (code === '__NONE__') toast('Coupon removed · Bill: ' + inr(b.pay));
      else if (b.freeDeliv) toast('Applied ' + code + ' (Free Delivery)');
      else toast('Applied ' + code + ' (-' + inr(b.sav) + ') · Bill: ' + inr(b.pay));
      return;
    }

    if (act === 'openColors') {
      const p = (S.data.products || []).find(x => x.id === Number(actEl.dataset.pid));
      if (!p) return;
      const _skuOf = (u) => {
        const m = String(u || '').match(/\/p\/([a-z0-9_-]+)/i);
        return m ? m[1].toLowerCase() : String(u || '').trim().toLowerCase().replace(/\?.*$/, '');
      };
      const curSku = _skuOf(p.url);
      const allProds = S.data.products || [];
      openModal(`🎨 Colours (${(p.colors || []).length})`, (p.colors || []).map(c => {
        const cUrl = String(c.url || '').startsWith('/') ? ('https://www.ajio.com' + c.url) : String(c.url || '');
        const cSku = _skuOf(cUrl);
        const isCur = curSku && cSku === curSku;
        const ex = !isCur ? allProds.find(x => _skuOf(x.url) === cSku) : null;
        let btnHtml = '';
        if (isCur) {
          btnHtml = `<span class="chip ok" style="padding:5px 10px">✓ Current</span>`;
        } else if (ex) {
          btnHtml = `<button class="btn sm ok" style="width:104px" data-act="switchColor" data-pid="${ex.id}" data-url="${esc(cUrl)}" data-cname="${esc(c.name)}">Switch · ${inr(ex.price)}</button>`;
        } else {
          btnHtml = `<button class="btn sm pri" style="width:104px" data-act="switchColor" data-url="${esc(cUrl)}" data-cname="${esc(c.name)}">View Colour</button>`;
        }
        return `
        <div class="chkrow">
          <span>${esc(c.name)}</span>
          ${btnHtml}
        </div>`;
      }).join(''));
      return;
    }

    if (act === 'switchColor') {
      const exPid = Number(actEl.dataset.pid || 0);
      const cName = actEl.dataset.cname || 'Colour';
      if (exPid > 0 && (S.data.products || []).some(x => x.id === exPid)) {
        closeModal();
        S.detailGalIdx = 0;
        openDeal(exPid);
        toast(`Switched to ${cName}`);
        return;
      }
      const prevTxt = actEl.textContent;
      actEl.disabled = true; actEl.textContent = 'Loading…';
      try {
        const res = await api('POST', 'product/color', { url: actEl.dataset.url });
        const newPid = Number((res && res.pid) || 0);
        if (res && res.product && S.data && Array.isArray(S.data.products)) {
          const idx = S.data.products.findIndex(x => x.id === newPid);
          if (idx >= 0) S.data.products[idx] = res.product;
          else S.data.products.unshift(res.product);
        }
        if (newPid > 0 && res && res.elapsed_s != null) {
          S.lastScrapeMeta[newPid] = { s: res.elapsed_s, cr: res.credits_used };
        }
        closeModal();
        if (newPid > 0 && (S.data.products || []).some(x => x.id === newPid)) {
          S.detailGalIdx = 0;
          openDeal(newPid);
          toast(`⚡ ${cName} (${res.elapsed_s != null ? res.elapsed_s + 's' : 'done'})`);
        } else {
          toast(`${cName} tracked!`);
        }
        loadData(true);
      } catch (err) {
        actEl.disabled = false; actEl.textContent = prevTxt;
        toast(err && err.message ? err.message : 'Colour load failed');
      }
      return;
    }

    if (act === 'openAlertModal') {
      const pid = Number(actEl.dataset.pid);
      const p = (S.data.products || []).find(x => x.id === pid) || {};
      const al = (S.data.alerts || []).find(a => a.pid === pid);
      const lsz = liveSizes(p);
      openModal(al ? `🔔 Edit Alert #${al.id}` : '🔔 Set Price / Stock Alert', `
        <div><span class="lbl">Target Price ₹ (0 = Any Drop)</span><input class="inp" id="alTarget" type="number" value="${al ? al.target : (p.price ? Math.max(0, p.price - 1) : 0)}"></div>
        <div><span class="lbl">Watch Size(s) (e.g. M or M,L or ALL)</span><input class="inp" id="alSize" value="${esc(al ? al.size : 'ALL')}" placeholder="${esc(lsz.slice(0,4).join(', ') || 'ALL')}"></div>
        <div><span class="lbl">Check Interval (minutes)</span><input class="inp" id="alInt" type="number" min="1" max="1440" value="${al ? (al.mins || 5) : 5}"></div>
        <label class="chkrow"><span>🎟️ Alert on New Coupon</span><input type="checkbox" id="alCpnNew" ${!al || al.cpn_new ? 'checked' : ''}></label>
        <label class="chkrow"><span>🚫 Alert on Coupon Removed</span><input type="checkbox" id="alCpnRem" ${al && al.cpn_rem ? 'checked' : ''}></label>
        <button class="btn pri" data-act="saveAlert" data-pid="${pid}" data-aid="${al ? al.id : 0}">Save Alert</button>
        ${al ? `
          <div class="brow c3">
            <button class="btn sm" data-act="snoozeAlert" data-aid="${al.id}" data-hrs="2">Snooze 2h</button>
            <button class="btn sm" data-act="snoozeAlert" data-aid="${al.id}" data-hrs="12">Snooze 12h</button>
            <button class="btn sm err" data-act="delAlert" data-aid="${al.id}">Delete</button>
          </div>
        ` : ''}
      `);
      return;
    }

    if (act === 'saveAlert') {
      const pid = Number(actEl.dataset.pid);
      const aid = Number(actEl.dataset.aid);
      const payload = {
        pid,
        id: aid,
        target: Number(document.getElementById('alTarget')?.value || 0),
        size: (document.getElementById('alSize')?.value || 'ALL').trim(),
        mins: Number(document.getElementById('alInt')?.value || 5),
        cpn_new: !!document.getElementById('alCpnNew')?.checked,
        cpn_rem: !!document.getElementById('alCpnRem')?.checked
      };
      await api('POST', aid > 0 ? 'alert/update' : 'alert', payload);
      closeModal();
      toast(aid > 0 ? 'Alert updated!' : 'Alert created!');
      await loadData(true);
      return;
    }

    if (act === 'snoozeAlert') {
      await api('POST', 'alert/snooze', { id: Number(actEl.dataset.aid), hours: Number(actEl.dataset.hrs) });
      closeModal();
      toast(`Snoozed ${actEl.dataset.hrs}h`);
      await loadData(true);
      return;
    }

    if (act === 'toggleAlert') {
      await api('POST', 'alert/update', { id: Number(actEl.dataset.aid), active: actEl.dataset.on === '1' });
      toast(actEl.dataset.on === '1' ? 'Alert resumed' : 'Alert paused');
      await loadData(true);
      return;
    }

    if (act === 'delAlert') {
      await api('POST', 'alert/delete', { id: Number(actEl.dataset.aid) });
      closeModal();
      toast('Alert deleted');
      await loadData(true);
      return;
    }

    if (act === 'bulkAlert') {
      await api('POST', 'alert/bulk', { op: actEl.dataset.op });
      toast(`Bulk ${actEl.dataset.op} done`);
      await loadData(true);
      return;
    }

    if (act === 'alertAnalyse') {
      await openDeal(Number(actEl.dataset.pid), true);
      return;
    }

    if (act === 'toggleAnScope') {
      S.detailAnScope = S.detailAnScope === 'all' ? 'auto' : 'all';
      if (S.detailPid) await openDeal(S.detailPid, true);
      return;
    }

    if (act === 'resetAn') {
      await api('POST', 'product/analytics/reset', { pid: Number(actEl.dataset.pid), aid: Number(actEl.dataset.aid) });
      toast('Analytics reset!');
      if (S.detailPid) await openDeal(S.detailPid, true);
      return;
    }

    if (act === 'toggleSearchCpn') { S.scpn = !S.scpn; if (S.sres) applySearchFilters(true); else renderMain(); return; }
    if (act === 'focusPriceBox') {
      S.priceTarget = actEl.dataset.ptgt === 'min' ? 'min' : 'max';
      const mn = document.getElementById('sminInp');
      const mx = document.getElementById('smaxInp');
      if (mn) { mn.style.borderColor = S.priceTarget === 'min' ? 'var(--accent)' : ''; mn.style.boxShadow = S.priceTarget === 'min' ? '0 0 0 1px var(--accent)' : ''; }
      if (mx) { mx.style.borderColor = S.priceTarget === 'max' ? 'var(--accent)' : ''; mx.style.boxShadow = S.priceTarget === 'max' ? '0 0 0 1px var(--accent)' : ''; }
      return;
    }
    if (act === 'setSearchPrice') {
      const pv = Number(actEl.dataset.pval || 0);
      if (!pv) {
        S.smin = '';
        S.smax = '';
      } else {
        const tgt = S.priceTarget === 'min' ? 'min' : 'max';
        if (tgt === 'min') {
          S.smin = (S.smin === String(pv)) ? '' : String(pv);
        } else {
          S.smax = (S.smax === String(pv)) ? '' : String(pv);
        }
      }
      if (S.sres) applySearchFilters(true); else renderMain();
      return;
    }
    if (act === 'setSearchSize') {
      const val = String(actEl.dataset.szval || '').trim().toUpperCase();
      if (!val) {
        S.ssz = '';
      } else {
        const curList = String(S.ssz || '').trim().toUpperCase().split(/[\s,]+/).filter(Boolean);
        const idx = curList.indexOf(val);
        if (idx >= 0) curList.splice(idx, 1);
        else curList.push(val);
        S.ssz = curList.join(', ');
      }
      if (S.sres) applySearchFilters(true); else renderMain();
      return;
    }
    if (act === 'openSortModal') {
      openModal('⇅ Sort Results', `
        <div style="display:flex;flex-direction:column;gap:8px">
          ${SEARCH_SORT_OPTS.map(([v, lbl]) => `
            <button class="btn ${S.ssort === v ? 'pri' : ''}" style="justify-content:space-between;padding:0 14px;height:42px" data-act="pickSearchSort" data-sval="${v}">
              <span>${lbl}</span>
              <span>${S.ssort === v ? '✓' : ''}</span>
            </button>
          `).join('')}
        </div>
      `);
      return;
    }
    if (act === 'pickSearchSort') {
      S.ssort = actEl.dataset.sval || 'prce-asc';
      closeModal();
      if (S.sres) applySearchFilters(true); else renderMain();
      return;
    }
    if (act === 'runAjioSearch') { S.sbrand = ''; await runAjioSearch(0); return; }
    if (act === 'loadMoreAjio') { await runAjioSearch((S.sres && S.sres.next_page) || 1); return; }
    if (act === 'trackUrl') {
      const u = actEl.dataset.url || '';
      if (!u) return toast('Product URL missing');
      actEl.disabled = true; actEl.textContent = 'Tracking...';
      try {
        const res = await api('POST', 'add', { text: u, url: u });
        actEl.textContent = '✓ Tracked';
        closeModal();
        await loadData(true);
        if (res && res.pid) {
          openDeal(Number(res.pid));
          toast('Tracked! Size & Target Price set karne ke liye Alert dabao.');
        } else {
          toast('Added to Deals!');
        }
      } catch (err) {
        actEl.disabled = false; actEl.textContent = '+ Track';
        toast(err.message || 'Track failed');
      }
      return;
    }

    if (act === 'searchLogs') { S.lq = (document.getElementById('logQInp')?.value || '').trim(); S.lpage = 1; loadLogs(); return; }
    if (act === 'toggleLogStats') { S.logStatsOpen = !S.logStatsOpen; renderMain(); return; }
    if (act === 'reloadLogs') { loadLogs(); return; }
    if (act === 'copyActivityLogs') {
      const ld = S.ldata || {};
      const rows = ld.logs || [];
      if (!rows.length) { toast('Copy karne ke liye koi log nahi hai'); return; }
      const hdr = `=== DMRX ALERT ACTIVITY LOGS (${rows.length}/${ld.total || rows.length}) | Range: ${ld.label || S.lrange || 'today'} | Filter: ${S.lflt || 'all'} ===`;
      const lines = rows.map(lg => {
        const det = String(lg.det || '').replace(/\s*·\s*Key\s+[^|\n]+/gi, '').trim();
        return `[${lg.t || ''}] [${lg.st || 'OK'}] [${lg.ev || 'INFO'}] ${lg.user ? lg.user + ' · ' : ''}${lg.title || ''} (${lg.cr || 0} cr)${det ? ' — ' + det : ''}`;
      });
      copyText(hdr + '\n' + lines.join('\n'), `📋 ${rows.length} logs copied!`);
      return;
    }
    if (act === 'copyAllLogsCombined') {
      toast('⏳ Gathering Render + Activity logs...');
      try {
        if (!S.rdata || !S.rdata.raw_text) {
          S.rdata = await api('POST', 'admin/render/health', { filter: S.rflt || 'all', q: S.rq || '' });
        }
        const _ldAll = await api('POST', 'logs/query', { range: S.lrange || 'today', date: S.ldate || '', filter: S.lflt || 'all', q: S.lq || '', uid: S.luid || 0, page: 1, per_page: 250 });
        const _rows = (_ldAll && _ldAll.logs) || [];
        const _rTxt = (S.rdata && S.rdata.raw_text) || '(No Render logs yet)';
        const _aHdr = `=== DMRX ALERT ACTIVITY LOGS (${_rows.length}/${(_ldAll && _ldAll.total) || _rows.length}) | Range: ${(_ldAll && _ldAll.label) || S.lrange || 'today'} | Filter: ${S.lflt || 'all'} ===`;
        const _aLines = _rows.map(lg => {
          const det = String(lg.det || '').replace(/\s*·\s*Key\s+[^|\n]+/gi, '').trim();
          return `[${lg.t || ''}] [${lg.st || 'OK'}] [${lg.ev || 'INFO'}] ${lg.user ? lg.user + ' · ' : ''}${lg.title || ''} (${lg.cr || 0} cr)${det ? ' — ' + det : ''}`;
        });
        const _combined = _rTxt.trim() + '\n\n' + _aHdr + '\n' + _aLines.join('\n');
        copyText(_combined, `📋 Combined Render + ${_rows.length} Activity logs copied!`);
      } catch (err) {
        toast(err.message || 'Copy All failed');
      }
      return;
    }
    if (act === 'clearLogUid') { S.luid = 0; S.luidName = ''; S.lrange = 'today'; S.lpage = 1; loadLogs(); return; }
    if (act === 'logPage') { S.lpage = Math.max(1, Number(actEl.dataset.p || 1)); loadLogs(); return; }
    if (act === 'clearAllLogs') { await api('POST', 'admin/logs/clear', {}); toast('Logs cleared'); loadLogs(); return; }
    if (act === 'checkRender') { await loadRenderHealth(); toast('Render health updated'); return; }
    if (act === 'loadOcrStats') { await loadOcrStats(); return; }
    if (act === 'saveOcrKey') {
      const k = (document.getElementById('ocrKeyInp')?.value || '').trim();
      await api('POST', 'admin/ocr_key', { key: k });
      toast(k ? '✅ OCR.Space Key saved!' : '🗑️ OCR Key cleared (demo active)');
      await loadOcrStats();
      return;
    }
    if (act === 'runOcrDiag') {
      S.qaloading = true; renderMain();
      try {
        S.qadata = await api('POST', 'admin/diag/run', {});
        await loadOcrStats(true);
      } finally {
        S.qaloading = false; renderMain();
      }
      return;
    }
    if (act === 'copyOcrDiag') {
      const txt = (S.qadata && S.qadata.raw_text) || JSON.stringify(S.ocrdata || {}, null, 2);
      copyText(txt, '📋 QA Report copied!');
      return;
    }
    if (act === 'searchRenderLogs') { S.rq = (document.getElementById('renderQInp')?.value || '').trim(); await loadRenderHealth(); return; }
    if (act === 'copyRenderLogs') {
      if (!S.rdata || !S.rdata.raw_text) return toast('Pehle Check Now dabao');
      copyText(S.rdata.raw_text, 'Current deploy Render logs copied!');
      return;
    }
    if (act === 'dlRenderLogs') {
      if (!S.rdata || !S.rdata.raw_text) return toast('Pehle Check Now dabao');
      try {
        const blob = new Blob([S.rdata.raw_text], { type: 'text/plain;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `dmrx_render_deploy_${S.rdata.deploy_num || 'live'}.txt`;
        document.body.appendChild(a); a.click(); a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1500);
        toast('Log file downloaded!');
      } catch (e) {
        copyText(S.rdata.raw_text, 'Copied logs (download blocked in WebView)');
      }
      return;
    }

    if (act === 'toggleWebview') { await api('POST', 'mode', { on: actEl.dataset.on === '1' }); toast('Mini-App mode updated'); await loadData(true); return; }
    if (act === 'toggleWallet') {
      const c = actEl.dataset.card;
      const cur = new Set((S.data && S.data.wallet) || []);
      cur.has(c) ? cur.delete(c) : cur.add(c);
      await api('POST', 'wallet', { cards: Array.from(cur) });
      await loadData(true);
      return;
    }
    if (act === 'admToggle') { await api('POST', 'admin/toggle', { key: actEl.dataset.key }); toast('Setting toggled'); await loadData(true); return; }
    if (act === 'saveInterval') { await api('POST', 'admin/interval', { mins: Number(document.getElementById('intInp')?.value || 5) }); toast('Interval saved'); await loadData(true); return; }
    if (act === 'saveCfg') {
      const numVal = (id, fb) => { const v = (document.getElementById(id)?.value ?? '').trim(); return v === '' ? fb : Number(v); };
      await api('POST', 'admin/config', {
        fee_delivery: numVal('cfgDeliv', 99),
        fee_free_min: numVal('cfgFreeMin', 799),
        fee_platform: numVal('cfgPlatFee', 23),
        aff_amazon_tag: (document.getElementById('cfgAmzTag')?.value || '').trim(),
        aff_flipkart_id: (document.getElementById('cfgFkId')?.value || '').trim()
      });
      toast('Config saved!');
      await loadData(true);
      return;
    }

    if (act === 'openAddKeys') {
      openModal('+ Add ScraperAPI Keys', `<textarea class="ta" id="keysTa" placeholder="One key per line..."></textarea><button class="btn pri" data-act="submitKeys">Save Keys</button>`);
      return;
    }
    if (act === 'submitKeys') {
      await api('POST', 'admin/keys/add', { keys: document.getElementById('keysTa')?.value || '' });
      closeModal(); toast('Keys added!'); await loadData(true); return;
    }
    if (act === 'checkKeys') {
      toast('Checking live key credits...');
      await api('POST', 'admin/keys/check', {});
      toast('Credits refreshed!'); await loadData(true); return;
    }
    if (act === 'pruneKeys') {
      const r = await api('POST', 'admin/keys/prune_expired', {});
      toast(`Removed ${r.removed || 0} expired key(s)`); await loadData(true); return;
    }
    if (act === 'rmKey') {
      await api('POST', 'admin/keys/remove', { idx: Number(actEl.dataset.idx) });
      toast('Key removed'); await loadData(true); return;
    }

    if (act === 'openAddProxies') {
      openModal('+ Add Proxies', `<textarea class="ta" id="pxTa" placeholder="http://user:pass@ip:port (one per line)"></textarea><button class="btn pri" data-act="submitProxies">Save Proxies</button>`);
      return;
    }
    if (act === 'submitProxies') {
      await api('POST', 'admin/proxies/add', { proxies: document.getElementById('pxTa')?.value || '' });
      closeModal(); toast('Proxies added!'); await loadData(true); return;
    }
    if (act === 'clearProxies') {
      await api('POST', 'admin/proxies/clear', {});
      toast('Proxies cleared'); await loadData(true); return;
    }

    if (act === 'userStatus') {
      await api('POST', 'admin/user', { cid: Number(actEl.dataset.cid), status: actEl.dataset.st });
      toast('User updated'); await loadData(true); return;
    }
    if (act === 'userLimit') {
      openModal('Set Daily Credit Limit', `
        <span class="lbl">0 = Unlimited</span>
        <input class="inp" id="uLimInp" type="number" min="0" value="${Number(actEl.dataset.cur || 0)}">
        <button class="btn pri" data-act="saveUserLim" data-cid="${actEl.dataset.cid}">Save Limit</button>
      `);
      return;
    }
    if (act === 'saveUserLim') {
      await api('POST', 'admin/user/limit', { cid: Number(actEl.dataset.cid), limit: Number(document.getElementById('uLimInp')?.value || 0) });
      closeModal(); toast('Limit saved'); await loadData(true); return;
    }
    if (act === 'userLinks') {
      const r = await api('POST', 'admin/user/links', { cid: Number(actEl.dataset.cid) });
      const ls = r.links || [];
      openModal(`🔗 ${actEl.dataset.name}'s Links (${ls.length})`, !ls.length ? '<div class="empty">No tracked links.</div>' : ls.map(x => `
        <div class="card" style="background:var(--surface2)">
          <div style="font-size:12.5px;font-weight:900">${esc(x.name || 'Product')}</div>
          <div class="tli-sub">${esc((x.store || '').toUpperCase())} · ${inr(x.price)} (Net ${inr(x.pay)})</div>
        </div>
      `).join(''));
      return;
    }
    if (act === 'userLogs') {
      S.luid = Number(actEl.dataset.cid || 0);
      S.luidName = actEl.dataset.name || '';
      S.tab = 'logs';
      S.lrange = 'all';
      S.ldate = '';
      S.lflt = 'all';
      S.lq = '';
      S.lpage = 1;
      renderDock();
      loadLogs();
      return;
    }
  } catch (err) {
    toast(err.message || 'Action failed');
  }
});

function applySearchFilters(doRender = true) {
  if (!S.sres) return;
  const minP = Number(S.smin || 0);
  const maxP = Number(S.smax || 0);
  const szEq = { '38':['38','S'], '39':['39','M'], '40':['40','M','L'], '42':['42','L'], '44':['44','XL'], '46':['46','XXL'], 'S':['S','38'], 'M':['M','39','40'], 'L':['L','40','42'], 'XL':['XL','44'], 'XXL':['XXL','46'] };
  const rawSz = (S.ssz || '').trim().toUpperCase().split(/[\s,]+/).filter(x => x && x !== 'ANY' && x !== 'ALL');
  const wantSz = rawSz.flatMap(t => szEq[t] || [t]);
  const brandF = (S.sbrand || '').trim().toLowerCase();
  const baseList = [...(S.sresAll || S.sres.items || [])];
  let list = baseList.filter(it => {
    const pr = Number(it.price || 0);
    if (minP > 0 && pr < minP) return false;
    if (maxP > 0 && pr > maxP) return false;
    if (brandF && String(it.brand || '').trim().toLowerCase() !== brandF) return false;
    if (S.scpn && !(Number(it.sav || 0) > 0 || (it.coupon && String(it.coupon).trim()))) return false;
    if (wantSz.length && (it.sizes || []).length) {
      const szU = it.sizes.map(s => String(s).toUpperCase().replace(/^(?:UK|IND|US)\s*/, '').trim());
      if (!wantSz.some(ws => szU.includes(ws.replace(/^(?:UK|IND|US)\s*/, '').trim()))) return false;
    }
    return true;
  });
  const relaxed = false;
  if (S.ssort === 'prce-asc') list.sort((a, b) => Number(a.price || 0) - Number(b.price || 0));
  else if (S.ssort === 'prce-desc') list.sort((a, b) => Number(b.price || 0) - Number(a.price || 0));
  else if (S.ssort === 'discount-desc') list.sort((a, b) => (Number(b.off || 0) - Number(a.off || 0)) || (Number(a.price || 0) - Number(b.price || 0)));
  else if (S.ssort === 'deal') list.sort((a, b) => (Number(a.pay || a.price || 0) - Number(b.pay || b.price || 0)) || (Number(b.off || 0) - Number(a.off || 0)));
  S.sres = { ...S.sres, items: list, relaxed };
  if (doRender && S.tab === 'search') renderMain();
}

async function runAjioSearch(startPage) {
  const qEl = document.getElementById('sqInp');
  if (qEl) S.sq = qEl.value.trim();
  const minEl = document.getElementById('sminInp');
  if (minEl) S.smin = minEl.value.trim();
  const maxEl = document.getElementById('smaxInp');
  if (maxEl) S.smax = maxEl.value.trim();
  const szEl = document.getElementById('sszInp');
  if (szEl) S.ssz = szEl.value.trim();
  const sortEl = document.getElementById('ssortSel');
  if (sortEl) S.ssort = sortEl.value;
  if (S.sq.length < 2) { toast('Kam se kam 2 letters daalo'); return; }
  S.sloading = true;
  renderMain();
  try {
    const r = await api('POST', 'admin/ajio_search', {
      query: S.sq,
      min_price: Number(S.smin || 0),
      max_price: Number(S.smax || 0),
      size: S.ssz,
      sort: S.ssort,
      coupon_only: S.scpn,
      brand: S.sbrand,
      start_page: startPage
    });
    if (startPage > 0 && S.sresAll.length) {
      const seen = new Set(S.sresAll.map(x => x.sku || x.url));
      const merged = [...S.sresAll];
      for (const it of (r.items || [])) {
        const k = it.sku || it.url;
        if (!seen.has(k)) { seen.add(k); merged.push(it); }
      }
      S.sresAll = merged;
      S.sres = { ...r, items: merged };
    } else {
      S.sresAll = [...(r.items || [])];
      S.sres = { ...r, items: [...S.sresAll] };
    }
    applySearchFilters(false);
  } catch (e) {
    toast(e.message || 'Search failed');
  } finally {
    S.sloading = false;
    renderMain();
  }
}

async function loadOcrStats(silent = false) {
  try {
    S.ocrdata = await api('GET', 'admin/ocr_stats' + (silent ? '?_silent=1' : ''));
    if (S.tab === 'admin' && S.admSub === 'ai') renderMain();
  } catch (e) {
    if (!silent) toast(e.message);
  }
}
async function loadRenderHealth() {
  S.rloading = true;
  if (S.tab === 'admin' && S.admSub === 'render') renderMain();
  try {
    S.rdata = await api('POST', 'admin/render/health', { filter: S.rflt, q: S.rq });
  } catch (e) {
    toast(e.message || 'Render health check failed');
  } finally {
    S.rloading = false;
    if (S.tab === 'admin' && S.admSub === 'render') renderMain();
  }
}

let _buyHoldT = null, _buyHoldBtn = null, _buyHoldX = 0, _buyHoldY = 0;
function _clearBuyHold() {
  if (_buyHoldT) { clearTimeout(_buyHoldT); _buyHoldT = null; }
  _buyHoldBtn = null;
}
document.addEventListener('pointerdown', (e) => {
  const btn = e.target.closest('[data-act="buyProd"]');
  if (!btn || !btn.dataset.url) return;
  _clearBuyHold();
  btn._holdCopied = false;
  _buyHoldBtn = btn;
  _buyHoldX = e.clientX || 0;
  _buyHoldY = e.clientY || 0;
  _buyHoldT = setTimeout(() => {
    if (_buyHoldBtn !== btn) return;
    btn._holdCopied = true; try { const s = window.getSelection && window.getSelection(); if (s) s.removeAllRanges(); } catch (_) {}
    _buyHoldT = null;
    try { if (tg && tg.HapticFeedback && tg.HapticFeedback.notificationOccurred) tg.HapticFeedback.notificationOccurred('success'); } catch(_){}
    copyText(btn.dataset.url, '📋 Product link copied!');
  }, 450);
});
document.addEventListener('pointermove', (e) => {
  if (!_buyHoldT) return;
  if (Math.abs((e.clientX || 0) - _buyHoldX) > 12 || Math.abs((e.clientY || 0) - _buyHoldY) > 12) _clearBuyHold();
});
document.addEventListener('pointerup', _clearBuyHold);
document.addEventListener('pointercancel', _clearBuyHold);
document.addEventListener('contextmenu', (e) => {
  if (e.target.closest('[data-act="buyProd"]')) e.preventDefault();
});

loadData();
</script>
</body>
</html>
"""
