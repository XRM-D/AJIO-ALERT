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
import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl

from database import (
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
    return bool(row and row.value == "1")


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


def _product(p, db, hist_url, buy_url):
    sizes, oos = _sizes(p)
    price = int(p.current_price or 0)
    try:
        raw_cpns = json.loads(p.coupons_json or "[]")
        coupons = []
        for c in (raw_cpns if isinstance(raw_cpns, list) else [])[:12]:
            code = str(c.get("code") or "").strip()
            if code:
                coupons.append({
                    "code": code,
                    "sav": int(c.get("savings") or 0),
                    "desc": str(c.get("description") or c.get("label") or "")[:90],
                })
    except Exception:
        raw_cpns, coupons = [], []

    # Exact Order Bill calculation
    bill = {"selling_price": price, "best_coupon_code": p.best_coupon_code or "", "best_coupon_savings": int(getattr(p, "best_coupon_savings", 0) or 0), "delivery_fee": 0, "platform_fee": 0, "final_payable": int(p.final_payable or price)}
    if "plat_fees" in _CTX and "calc_bill" in _CTX:
        try:
            d_cfg, free_min, p_cfg = _CTX["plat_fees"](db, getattr(p, "platform", ""), getattr(p, "url", ""))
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
    return {
        "id": p.id,
        "store": (p.platform or "ajio").lower(),
        "brand": p.brand or "",
        "title": p.title or "Product",
        "color": (p.color or "")[:32],
        "colors": colors,
        "img": p.image_url if (p.image_url or "").startswith("http") else "",
        "price": price,
        "mrp": mrp_i,
        "off": int(p.discount_pct or 0),
        "pay": pay,
        "coupon": bill.get("best_coupon_code") or p.best_coupon_code or "",
        "coupon_sav": int(bill.get("best_coupon_savings") or 0),
        "deliv": int(bill.get("delivery_fee") or 0),
        "pfee": int(bill.get("platform_fee") or 0),
        "coupons": coupons,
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
    }


def _compute_accurate_log_stats(db) -> dict:
    """Accurate Logs Analytics matching bot.py (exact health %, real product spenders, <1% stores)."""
    stat_logs = db.query(ActivityLog).order_by(ActivityLog.id.desc()).limit(1000).all()
    ok_n, err_n, cr_sum = 0, 0, 0
    auto_n, auto_cr, track_n, track_cr, search_n, search_cr, ref_n, ref_cr, alert_n, other_n, other_cr = 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0
    prod_chk_cr, prod_chk_cnt = 0, 0
    store_map: dict = {}
    prod_map: dict = {}
    recent_errs: list = []

    CHECK_TYPES = {"AUTO_CHECK", "CHECK_ALL", "TRACK", "EXP_TRACK", "REFRESH", "COLOR_SWITCH", "EXP_SEARCH", "ERROR"}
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
    users = db.query(BotUser).order_by(BotUser.created_at.desc()).limit(50).all()
    today = _CTX["ist_today"]()
    u_map = {}
    user_rows = []
    for u in users:
        u_map[u.chat_id] = f"@{u.username}" if u.username else (u.full_name or str(u.chat_id))[:16]
        cr_t = int(u.credits_used_today or 0) if u.credits_reset_date == today else 0
        links_c = db.query(UserWatch).filter(UserWatch.chat_id == u.chat_id).count()
        alerts_c = db.query(Alert).filter(Alert.chat_id == u.chat_id, Alert.is_active == True).count()
        user_rows.append({
            "cid": u.chat_id,
            "name": (u.full_name or u.username or str(u.chat_id))[:24],
            "uname": u.username or "",
            "status": u.status or "pending",
            "cr_today": cr_t,
            "cr_total": int(u.credits_used_total or 0),
            "lim": int(getattr(u, "daily_credit_limit", 0) or 0),
            "links": links_c,
            "alerts": alerts_c,
        })

    logs = db.query(ActivityLog).order_by(ActivityLog.id.desc()).limit(60).all()
    log_rows = [_serialize_log_row(lg, u_map=u_map) for lg in logs]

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
        "users": user_rows,
        "logs": log_rows,
        "log_stats": _compute_accurate_log_stats(db),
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
    alerts = db.query(Alert).filter(Alert.chat_id == chat_id).order_by(Alert.id.desc()).limit(300).all()
    known = {p.id for p in rows}
    extra_ids = {a.product_id for a in alerts} - known
    if extra_ids:
        rows += db.query(Product).filter(Product.id.in_(extra_ids)).all()
    _, used_t, lim_t = check_user_credit_limit(db, chat_id, is_adm, _CTX["ist_today"]())
    out = {
        "products": [_product(p, db, _CTX["hist_url"], lambda u, pl: _CTX["wrap_url"](u, pl, db)) for p in rows],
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
    except Exception as exc:
        fut.cancel()
        logger.warning("Mini App async call failed: %s", exc)
        raise ApiError(f"Action fail ho gaya: {str(exc)[:90]}", 502)


def _run_bg_scrape(chat_id: int, url: str, hint: str = "", trigger: str = "TRACK", product_id=None) -> dict:
    with _BUSY_LOCK:
        if chat_id in _BUSY:
            raise ApiError("Pehla request abhi chal raha hai.", 429)
        _BUSY.add(chat_id)
    try:
        if not _ADD_SEM.acquire(timeout=5):
            raise ApiError("Server busy hai, thodi der me try karo.", 503)
        try:
            pid = _run_coro(_scrape(url, chat_id, hint, trigger=trigger, product_id=product_id), timeout=100)
            return {"pid": pid}
        finally:
            _ADD_SEM.release()
    finally:
        with _BUSY_LOCK:
            _BUSY.discard(chat_id)


def _add(chat_id: int, body: dict) -> dict:
    text = str(body.get("text") or "")[:2000]
    urls = extract_all_supported_urls(text)
    if not urls:
        raise ApiError("Valid Ajio / Myntra / Flipkart / Amazon link nahi mila.")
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


def handle_api(method: str, name: str, body: dict, init_data: str):
    """Returns (status, dict)."""
    try:
        chat_id = verify_init_data(init_data)
        db = SessionLocal()
        try:
            is_adm = _require_allowed(db, chat_id)
            if method == "GET" and name == "data":
                return 200, _data(db, chat_id, is_adm)
            if method == "GET" and name == "logs":
                _require_admin(chat_id)
                logs = db.query(ActivityLog).order_by(ActivityLog.id.desc()).limit(200).all()
                lines = []
                for lg in reversed(logs):
                    ts = lg.created_at
                    if ts and ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    ts_s = ts.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S IST") if ts else ""
                    lines.append(f"[{ts_s}] [{lg.event_type}/{lg.status}] {lg.product_title or ''} | {lg.details or ''} (cr={lg.credits_used or 0})")
                return 200, {"text": "\n".join(lines) or "No logs recorded."}

            if method != "POST":
                raise ApiError("Not found", 404)

            if name == "wallet":
                allowed_cards = {"hdfc", "icici", "sbi", "axis"}
                cards = [str(c).lower() for c in (body.get("cards") or []) if str(c).lower() in allowed_cards]
                set_setting(db, f"wallet_cards:{chat_id}", json.dumps(list(dict.fromkeys(cards))))
                return 200, {"ok": True}
            if name == "links":
                return 200, {"links": extract_all_supported_urls(str(body.get("text") or "")[:8000])}
            if name == "add":
                db.close()
                return 200, _add(chat_id, body)
            if name == "product/refresh":
                pid = _int(body, "pid", 1, 2**31)
                watched = db.query(UserWatch).filter(UserWatch.chat_id == chat_id, UserWatch.product_id == pid).first()
                prod = db.query(Product).filter(Product.id == pid).first()
                if not watched or not prod:
                    raise ApiError("Product nahi mila.", 404)
                p_url = prod.url
                db.close()
                return 200, _run_bg_scrape(chat_id, p_url, trigger="REFRESH", product_id=pid)
            if name == "product/color":
                c_url = str(body.get("url") or "").strip()[:1000]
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
                if op not in ("pause", "resume"):
                    raise ApiError("Invalid bulk op.")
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
                details = _run_coro(chk_fn(keys_now), timeout=45)
                active_keys = [k_s for k_s, d_i in zip(keys_now, details) if bool(d_i.get("ok") and int(d_i.get("remaining") or 0) > 0)]
                removed_cnt = len(keys_now) - len(active_keys)
                if removed_cnt > 0:
                    save_fn(db, active_keys)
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
                sort_by = str(body.get("sort") or "prce-asc")
                if sort_by not in ("prce-asc", "prce-desc", "discount-desc", "relevance"):
                    sort_by = "prce-asc"
                size_f = str(body.get("size") or "").strip().upper()
                cpn_only = bool(body.get("coupon_only", False))
                keys_now = _CTX["get_keys"](db)
                px_now = _CTX["get_proxies"](db)
                db.close()
                res = _run_coro(s_fn(q_str, min_price=min_p, max_price=max_p, page_size=45, scraperapi_keys=keys_now, proxies=px_now, sort_by=sort_by, max_pages=2), timeout=75)
                raw_items = res.get("items") or []
                out_items = []
                for it in raw_items:
                    sz_list = [str(x).upper() for x in (it.get("sizes") or [])]
                    if size_f and size_f not in ("ANY", "ALL") and size_f not in sz_list:
                        continue
                    if cpn_only and not it.get("coupon_code"):
                        continue
                    out_items.append({
                        "brand": it.get("brand") or "",
                        "title": (it.get("title") or "")[:64],
                        "price": int(it.get("price") or 0),
                        "mrp": int(it.get("mrp") or 0),
                        "off": int(it.get("discount_pct") or 0),
                        "pay": int(it.get("final_payable") or it.get("price") or 0),
                        "coupon": it.get("coupon_code") or "",
                        "sav": int(it.get("coupon_savings") or 0),
                        "sizes": sz_list[:8],
                        "img": it.get("image_url") or "",
                        "url": it.get("url") or "",
                    })
                    if len(out_items) >= 30:
                        break
                add_activity_log(None, event_type="EXP_SEARCH", status="OK", site_url="https://www.ajio.com/api/search", product_title=f"Ajio Search: {q_str}"[:120], details=f"Mini App Search · {len(out_items)} matched", credits_used=int(res.get("credits_used") or 0), chat_id=chat_id)
                return 200, {"items": out_items, "total_scanned": int(res.get("total_scanned") or len(raw_items)), "credits": int(res.get("credits_used") or 0)}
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
        return exc.status, {"error": str(exc)}
    except Exception:
        logger.exception("Mini App API error: %s", name)
        return 500, {"error": "Kuch gadbad ho gayi."}


# ---------- FULL-FEATURE TELEGRAM MINI-APP UI ----------
APP_HTML = r"""<!DOCTYPE html>
<html lang="en" class="dark"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,viewport-fit=cover">
<title>DMRX Alert</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{
  --bg:#f4f5f8;--surface:#ffffff;--surface2:#eaedf3;--line:#dce1ec;
  --text:#0f172a;--mute:#64748b;--acc:#0284c7;--acc-fg:#ffffff;
  --ok:#16a34a;--ok-bg:rgba(22,163,74,.12);--bad:#dc2626;--bad-bg:rgba(220,38,38,.12);
  --warn:#d97706;--warn-bg:rgba(217,119,6,.13);--dock:rgba(255,255,255,.95);
}
html.dark{
  --bg:#090d16;--surface:#111827;--surface2:#1b2436;--line:#253147;
  --text:#f8fafc;--mute:#94a3b8;--acc:#38bdf8;--acc-fg:#04111d;
  --ok:#34d399;--ok-bg:rgba(52,211,153,.14);--bad:#f87171;--bad-bg:rgba(248,113,113,.15);
  --warn:#fbbf24;--warn-bg:rgba(251,191,36,.14);--dock:rgba(13,19,31,.96);
}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent;margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:var(--bg);color:var(--text);font-size:13px;line-height:1.4;padding-bottom:78px;overflow-x:hidden}
button,input,textarea,select{font:inherit;color:inherit;outline:none}

/* Sticky Header — 1 clean line */
.hdr{position:sticky;top:0;z-index:40;display:flex;align-items:center;justify-content:space-between;gap:8px;padding:10px 12px;background:var(--dock);backdrop-filter:blur(14px);border-bottom:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:6px;font-weight:800;font-size:15px;letter-spacing:.3px;white-space:nowrap}
.hdr-r{display:flex;align-items:center;gap:6px;flex-shrink:0}
.pill{padding:4px 9px;border-radius:999px;font-size:11px;font-weight:700;background:var(--surface2);border:1px solid var(--line);white-space:nowrap}
.pill.ok{background:var(--ok-bg);color:var(--ok);border-color:transparent}
.pill.bad{background:var(--bad-bg);color:var(--bad);border-color:transparent}
.pill.warn{background:var(--warn-bg);color:var(--warn);border-color:transparent}
.icon-btn{width:32px;height:32px;border-radius:10px;border:1px solid var(--line);background:var(--surface2);display:inline-flex;align-items:center;justify-content:center;cursor:pointer;font-size:14px;flex-shrink:0}

/* Containers */
.wrap{padding:10px 12px;max-width:600px;margin:0 auto}
.page{display:none}.page.active{display:block}
.card{background:var(--surface);border:1px solid var(--line);border-radius:14px;padding:12px;margin-bottom:10px}
.sec-h{font-size:12px;font-weight:800;letter-spacing:.4px;color:var(--mute);text-transform:uppercase;margin:2px 0 8px;display:flex;align-items:center;justify-content:space-between;gap:6px}

/* STRICT 1-LINE BUTTON GRIDS */
.btn-row{display:grid;gap:6px;width:100%}
.btn-row.c2{grid-template-columns:repeat(2,minmax(0,1fr))}
.btn-row.c3{grid-template-columns:repeat(3,minmax(0,1fr))}
.btn-row.c4{grid-template-columns:repeat(4,minmax(0,1fr))}
.btn-row.c5{grid-template-columns:repeat(5,minmax(0,1fr))}
.btn{height:35px;padding:0 8px;border-radius:10px;border:1px solid var(--line);background:var(--surface2);color:var(--text);font-size:12px;font-weight:700;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;gap:4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;text-decoration:none}
.btn:active{transform:scale(.97)}
.btn.pri{background:var(--acc);color:var(--acc-fg);border-color:transparent}
.btn.ok{background:var(--ok-bg);color:var(--ok);border-color:transparent}
.btn.bad{background:var(--bad-bg);color:var(--bad);border-color:transparent}
.btn.warn{background:var(--warn-bg);color:var(--warn);border-color:transparent}
.btn.sm{height:30px;font-size:11px;border-radius:8px;padding:0 6px}

/* Horizontal 1-line scrollable chips */
.chips{display:flex;flex-wrap:nowrap;gap:6px;overflow-x:auto;padding-bottom:4px;margin-bottom:8px;scrollbar-width:none}
.chips::-webkit-scrollbar{display:none}
.chip{flex:0 0 auto;height:30px;padding:0 11px;border-radius:999px;border:1px solid var(--line);background:var(--surface);color:var(--mute);font-size:11.5px;font-weight:700;cursor:pointer;display:inline-flex;align-items:center;gap:4px;white-space:nowrap}
.chip.on{background:var(--acc);color:var(--acc-fg);border-color:transparent}

/* Inputs */
.inp{width:100%;height:38px;padding:0 11px;border-radius:10px;border:1px solid var(--line);background:var(--surface2);color:var(--text);font-size:13px;font-weight:600}
textarea.inp{height:92px;padding:10px;resize:vertical}
.field{margin-bottom:9px}
.lbl{display:block;font-size:11px;font-weight:700;color:var(--mute);margin-bottom:4px}

/* Product Cards */
.p-top{display:flex;gap:10px;margin-bottom:9px}
.p-img{width:76px;height:96px;border-radius:10px;object-fit:cover;background:var(--surface2);flex-shrink:0;border:1px solid var(--line)}
.p-info{flex:1;min-width:0}
.p-meta{display:flex;align-items:center;gap:5px;flex-wrap:wrap;margin-bottom:3px}
.p-title{font-size:13px;font-weight:800;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;margin-bottom:4px}
.p-price{display:flex;align-items:baseline;gap:6px;flex-wrap:wrap;margin-bottom:4px}
.p-now{font-size:17px;font-weight:900}
.p-mrp{font-size:12px;color:var(--mute);text-decoration:line-through}
.p-off{font-size:11px;font-weight:800;color:var(--ok)}
.sz-wrap{display:flex;flex-wrap:wrap;gap:4px;margin:6px 0 8px}
.sz{padding:2px 7px;border-radius:6px;font-size:10.5px;font-weight:800;background:var(--ok-bg);color:var(--ok)}
.sz.oos{background:var(--surface2);color:var(--mute);text-decoration:line-through;opacity:.65}
.bill{background:var(--surface2);border:1px dashed var(--line);border-radius:10px;padding:8px 10px;margin-bottom:8px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11.5px;font-weight:700}
.bill-r{display:flex;justify-content:space-between;padding:1.5px 0}
.bill-r.tot{border-top:1px solid var(--line);margin-top:4px;padding-top:4px;font-size:12.5px;color:var(--ok)}

/* Toggle Rows */
.trow{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:9px 0;border-bottom:1px solid var(--line)}
.trow:last-child{border-bottom:none}
.trow-t{font-weight:700;font-size:13px}
.trow-s{font-size:11px;color:var(--mute)}
.sw{width:42px;height:24px;border-radius:999px;background:var(--surface2);border:1px solid var(--line);position:relative;cursor:pointer;flex-shrink:0;transition:.18s}
.sw.on{background:var(--ok);border-color:var(--ok)}
.sw::after{content:'';position:absolute;top:2px;left:2px;width:18px;height:18px;border-radius:50%;background:#fff;transition:.18s}
.sw.on::after{left:20px}

/* Stats / Progress Bars */
.kpis{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;margin-bottom:10px}
.kpi{background:var(--surface2);border:1px solid var(--line);border-radius:10px;padding:8px;text-align:center}
.kpi-v{font-size:15px;font-weight:900}
.kpi-l{font-size:10.5px;color:var(--mute);font-weight:700}
.bar-bg{height:8px;border-radius:999px;background:var(--surface2);overflow:hidden;margin:6px 0}
.bar-fg{height:100%;background:var(--ok);border-radius:999px}

/* Logs */
.log-c{background:var(--surface2);border-left:3px solid var(--acc);border-radius:10px;padding:8px 10px;margin-bottom:7px}
.log-c.ok{border-left-color:var(--ok)}.log-c.bad{border-left-color:var(--bad)}.log-c.warn{border-left-color:var(--warn)}
.log-top{display:flex;justify-content:space-between;gap:6px;font-size:11px;font-weight:800;margin-bottom:2px}
.log-p{font-size:12px;font-weight:800;margin-bottom:2px}
.log-d{font-size:11.5px;color:var(--mute);word-break:break-word}

/* Bottom Navigation Dock — STRICT 1 LINE */
.dock{position:fixed;bottom:0;left:0;right:0;z-index:50;background:var(--dock);backdrop-filter:blur(16px);border-top:1px solid var(--line);display:grid;grid-auto-flow:column;grid-auto-columns:1fr;padding:6px 6px calc(6px + env(safe-area-inset-bottom));gap:4px}
.nav-b{border:none;background:transparent;color:var(--mute);display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;padding:5px 2px;border-radius:10px;cursor:pointer;font-size:10.5px;font-weight:800;white-space:nowrap}
.nav-b .ic{font-size:16px;line-height:1}
.nav-b.on{color:var(--acc);background:rgba(56,189,248,.12)}

/* Bottom Sheet Modal */
.modal-bg{position:fixed;inset:0;z-index:80;background:rgba(0,0,0,.62);display:none;align-items:flex-end;justify-content:center}
.modal-bg.open{display:flex}
.sheet{width:100%;max-width:600px;max-height:86vh;background:var(--surface);border-top-left-radius:18px;border-top-right-radius:18px;border-top:1px solid var(--line);display:flex;flex-direction:column;overflow:hidden}
.sh-hdr{display:flex;align-items:center;justify-content:space-between;padding:12px 14px;border-bottom:1px solid var(--line);font-weight:900;font-size:14px}
.sh-body{padding:12px 14px;overflow-y:auto;flex:1}

/* Toast */
.toast{position:fixed;top:58px;left:50%;transform:translateX(-50%);z-index:100;background:#0f172a;color:#fff;padding:8px 14px;border-radius:999px;font-size:12px;font-weight:700;box-shadow:0 8px 24px rgba(0,0,0,.35);display:none;max-width:92%;text-align:center}
.toast.show{display:block}
.empty{text-align:center;padding:28px 14px;color:var(--mute);font-weight:700}
</style></head>
<body>

<div class="hdr">
  <div class="brand">⚡ DMRX ALERT</div>
  <div class="hdr-r">
    <span id="crPill" class="pill">💳 —</span>
    <button class="icon-btn" id="btnReload" title="Refresh">↻</button>
    <button class="icon-btn" id="btnTheme" title="Theme">◐</button>
  </div>
</div>

<div class="wrap">
  <!-- 1. DEALS / WATCHLIST -->
  <div id="pg-deals" class="page active">
    <div class="field"><input id="qDeals" class="inp" placeholder="🔍 Search brand, title, coupon..."></div>
    <div id="storeChips" class="chips"></div>
    <div id="fltChips" class="chips"></div>
    <div id="dealsList"><div class="empty">Loading your tracked products...</div></div>
  </div>

  <!-- 2. TRACK & WALLET -->
  <div id="pg-track" class="page">
    <div class="card">
      <div class="sec-h"><span>➕ Track Product (Single or Bulk up to 25)</span></div>
      <div class="field"><textarea id="txtLinks" class="inp" placeholder="Paste Ajio / Myntra / Flipkart / Amazon product links (1 per line)..."></textarea></div>
      <div class="btn-row c2">
        <button class="btn pri" id="btnTrackRun">🚀 Track Links</button>
        <button class="btn" id="btnTrackClear">✕ Clear</button>
      </div>
      <div id="trackProg" style="margin-top:8px;font-size:12px;font-weight:700;color:var(--acc)"></div>
    </div>

    <div class="card">
      <div class="sec-h"><span>💳 Bank Card Wallet</span><span class="pill">Auto Discount</span></div>
      <div id="walletRow" class="btn-row c4"></div>
    </div>

    <div class="card">
      <div class="trow">
        <div><div class="trow-t">📱 Telegram Mini-App Mode</div><div class="trow-s">Show Mini-App launch button on /start</div></div>
        <div id="swWebview" class="sw"></div>
      </div>
    </div>
  </div>

  <!-- 3. ALERTS -->
  <div id="pg-alerts" class="page">
    <div class="card" style="padding:9px 10px">
      <div class="btn-row c2">
        <button class="btn ok" id="btnBulkResume">▶ Resume All</button>
        <button class="btn warn" id="btnBulkPause">⏸ Pause All</button>
      </div>
    </div>
    <div id="alertsList"><div class="empty">Loading alerts...</div></div>
  </div>

  <!-- 4. AJIO LIVE SEARCH (ADMIN) -->
  <div id="pg-search" class="page">
    <div class="card">
      <div class="sec-h"><span>🛍️ Ajio Live Search</span><span class="pill ok">Live API</span></div>
      <div class="field"><input id="sqQuery" class="inp" placeholder="e.g. PERFORMAX jacket men, NIKE shoes..."></div>
      <div class="btn-row c3" style="margin-bottom:8px">
        <input id="sqMin" class="inp" type="number" placeholder="Min ₹">
        <input id="sqMax" class="inp" type="number" placeholder="Max ₹">
        <input id="sqSize" class="inp" placeholder="Size (M, 9)">
      </div>
      <div class="btn-row c2" style="margin-bottom:8px">
        <select id="sqSort" class="inp">
          <option value="prce-asc">💰 Price: Low → High</option>
          <option value="discount-desc">🔥 Max Discount</option>
          <option value="prce-desc">💎 Price: High → Low</option>
          <option value="relevance">✨ Relevance</option>
        </select>
        <button class="btn" id="sqCpnBtn">🎟️ Coupon Only: OFF</button>
      </div>
      <button class="btn pri" style="width:100%" id="btnAjioSearch">🔍 Search Ajio Live</button>
    </div>
    <div id="searchMeta" style="font-size:11.5px;font-weight:700;color:var(--mute);margin:0 0 8px 2px"></div>
    <div id="searchResults"></div>
  </div>

  <!-- 5. ADMIN HUB -->
  <div id="pg-admin" class="page">
    <div id="admSubTabs" class="btn-row c5" style="margin-bottom:10px"></div>
    <div id="admBody"></div>
  </div>
</div>

<!-- Bottom Navigation Dock -->
<div id="dock" class="dock"></div>

<!-- Universal Bottom Sheet Modal -->
<div id="modalBg" class="modal-bg">
  <div class="sheet">
    <div class="sh-hdr"><span id="shTitle">Details</span><button class="icon-btn" id="shClose">✕</button></div>
    <div id="shBody" class="sh-body"></div>
  </div>
</div>

<div id="toast" class="toast"></div>

<script>
const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
if (tg) { try { tg.ready(); tg.expand(); } catch(e){} }

const S = {
  data: null,
  tab: 'deals',
  admTab: 'ctrl',
  store: 'all',
  flt: 'all',
  logFlt: 'all',
  sqCpnOnly: false,
  billOpen: {},
};

const STORE_IC = {ajio:'🛍️', myntra:'👗', flipkart:'🛒', amazon:'📦'};
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmt = n => '₹' + Number(n || 0).toLocaleString('en-IN');

function toast(msg, ms = 2400) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.remove('show'), ms);
}

async function api(method, path, body = null) {
  const initData = tg ? (tg.initData || '') : '';
  const opts = {method, headers: {'X-Init-Data': initData}};
  if (body !== null) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  const r = await fetch('/api/' + path, opts);
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || ('Error ' + r.status));
  return j;
}

function openModal(title, html) {
  document.getElementById('shTitle').textContent = title;
  document.getElementById('shBody').innerHTML = html;
  document.getElementById('modalBg').classList.add('open');
}
function closeModal() { document.getElementById('modalBg').classList.remove('open'); }
document.getElementById('shClose').onclick = closeModal;
document.getElementById('modalBg').onclick = e => { if (e.target.id === 'modalBg') closeModal(); };

function openExt(url) {
  if (!url) return;
  if (tg && tg.openLink) { try { tg.openLink(url); return; } catch(e){} }
  window.open(url, '_blank');
}

function copyText(txt) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(txt).then(() => toast('📋 Copied: ' + txt)).catch(() => toast('Copy failed'));
  } else {
    toast(txt);
  }
}

/* ---------- Navigation ---------- */
function renderDock() {
  const isAdm = !!(S.data && S.data.is_admin);
  const items = isAdm
    ? [['deals','📦','Deals'],['search','🛍️','Search'],['alerts','🔔','Alerts'],['track','➕','Track'],['admin','👑','Admin']]
    : [['deals','📦','Deals'],['track','➕','Track'],['alerts','🔔','Alerts']];
  document.getElementById('dock').innerHTML = items.map(([id, ic, lbl]) =>
    `<button class="nav-b ${S.tab===id?'on':''}" data-go="${id}"><span class="ic">${ic}</span><span>${lbl}</span></button>`
  ).join('');
}

function setTab(id) {
  S.tab = id;
  document.querySelectorAll('.page').forEach(p => p.classList.remove('active'));
  const pg = document.getElementById('pg-' + id);
  if (pg) pg.classList.add('active');
  renderDock();
  if (id === 'deals') renderDeals();
  if (id === 'alerts') renderAlerts();
  if (id === 'track') renderTrack();
  if (id === 'admin') renderAdmin();
}

/* ---------- 1. DEALS / WATCHLIST ---------- */
function renderDeals() {
  if (!S.data) return;
  const stores = ['all','ajio','myntra','flipkart','amazon'];
  document.getElementById('storeChips').innerHTML = stores.map(st =>
    `<button class="chip ${S.store===st?'on':''}" data-store="${st}">${st==='all'?'🌐 All':(STORE_IC[st]||'')+' '+st.toUpperCase()}</button>`
  ).join('');
  const flts = [['all','All'],['live','🟢 In Stock'],['drops','🔥 Drops / ATL'],['oos','⛔ OOS']];
  document.getElementById('fltChips').innerHTML = flts.map(([k, lbl]) =>
    `<button class="chip ${S.flt===k?'on':''}" data-flt="${k}">${lbl}</button>`
  ).join('');

  const q = (document.getElementById('qDeals').value || '').trim().toLowerCase();
  const list = (S.data.products || []).filter(p => {
    if (S.store !== 'all' && p.store !== S.store) return false;
    if (S.flt === 'live' && p.oos) return false;
    if (S.flt === 'oos' && !p.oos) return false;
    if (S.flt === 'drops' && !(p.low > 0 && p.price <= p.low) && p.off < 40) return false;
    if (q && !(p.brand + ' ' + p.title + ' ' + p.coupon).toLowerCase().includes(q)) return false;
    return true;
  });

  if (!list.length) {
    document.getElementById('dealsList').innerHTML = '<div class="empty">Koi product match nahi hua. ➕ Track tab se link add karo.</div>';
    return;
  }

  document.getElementById('dealsList').innerHTML = list.map(p => {
    const ic = STORE_IC[p.store] || '🛍️';
    const isLow = !p.oos && p.low > 0 && p.price <= p.low;
    const scorePill = p.oos ? '<span class="pill bad">⛔ OOS</span>'
      : (isLow ? '<span class="pill ok">🏆 ATL</span>'
      : (p.score >= 75 ? `<span class="pill ok">🔥 ${p.score}</span>` : `<span class="pill">${p.score}/100</span>`));
    const szHtml = (p.sizes || []).slice(0, 10).map(s => `<span class="sz ${s.in?'':'oos'}">${esc(s.size)}</span>`).join('');
    const showBill = !!S.billOpen[p.id];
    const billHtml = showBill ? `
      <div class="bill">
        <div class="bill-r"><span>🧾 ${esc(p.store.toUpperCase())} ORDER BILL</span><span></span></div>
        <div class="bill-r"><span>Selling Price</span><span>${fmt(p.price)}</span></div>
        ${p.coupon && p.coupon_sav > 0 ? `<div class="bill-r"><span>Coupon (${esc(p.coupon)})</span><span>-${fmt(p.coupon_sav)}</span></div>` : ''}
        <div class="bill-r"><span>Delivery Fee</span><span>${p.deliv === 0 ? 'FREE' : fmt(p.deliv)}</span></div>
        ${p.pfee > 0 ? `<div class="bill-r"><span>Platform Fee</span><span>${fmt(p.pfee)}</span></div>` : ''}
        <div class="bill-r tot"><span>FINAL PAYABLE</span><span>${fmt(p.pay)}</span></div>
      </div>` : '';

    return `<div class="card">
      <div class="p-top">
        ${p.img ? `<img class="p-img" src="${esc(p.img)}" loading="lazy">` : '<div class="p-img"></div>'}
        <div class="p-info">
          <div class="p-meta">
            <span class="pill">${ic} ${esc(p.store.toUpperCase())}</span>
            ${scorePill}
            ${p.coupon ? `<span class="pill ok">🎟️ ${esc(p.coupon)}</span>` : ''}
          </div>
          <div class="p-title">${esc((p.brand ? p.brand + ' · ' : '') + p.title)}</div>
          <div class="p-price">
            <span class="p-now">${fmt(p.pay)}</span>
            ${p.mrp > p.price ? `<span class="p-mrp">${fmt(p.mrp)}</span>` : ''}
            ${p.off > 0 ? `<span class="p-off">${p.off}% OFF</span>` : ''}
          </div>
          ${p.color ? `<div style="font-size:11px;color:var(--mute);font-weight:700">🎨 ${esc(p.color)}${p.colors && p.colors.length > 1 ? ` · ${p.colors.length} colours` : ''}</div>` : ''}
        </div>
      </div>
      ${szHtml ? `<div class="sz-wrap">${szHtml}</div>` : ''}
      ${billHtml}
      <div class="btn-row c4" style="margin-bottom:6px">
        <button class="btn pri sm" data-ext="${esc(p.buy)}">🛒 Buy</button>
        <button class="btn ok sm" data-pstats="${p.id}">📊 Stats</button>
        <button class="btn sm" data-ext="${esc(p.hist)}" ${p.hist?'':'disabled'}>📈 Chart</button>
        <button class="btn warn sm" data-addal="${p.id}">🔔 Alert</button>
      </div>
      <div class="btn-row c4">
        <button class="btn sm" data-bill="${p.id}">🧾 Bill</button>
        <button class="btn sm" data-cpns="${p.id}">🎟️ ${(p.coupons||[]).length || 0}</button>
        <button class="btn sm" data-pref="${p.id}">🔄 Live</button>
        <button class="btn bad sm" data-prem="${p.id}">🗑️ Del</button>
      </div>
    </div>`;
  }).join('');
}

/* ---------- Product Insights & Full Timeline Modal ---------- */
async function openProductStats(pid, aid = 0) {
  openModal('📊 Product Analytics', '<div class="empty">Loading timeline & stock history...</div>');
  try {
    const d = await api('POST', 'product/analytics', {pid, aid, scope: aid ? 'alert' : 'all'});
    renderStatsModal(pid, aid, d, 'all');
  } catch (e) {
    openModal('📊 Product Analytics', `<div class="empty">${esc(e.message)}</div>`);
  }
}

function renderStatsModal(pid, aid, d, tab) {
  const tabs = [['all','All'],['sizes','📦 Sizes'],['coupons','🎟️ Coupons'],['price','💰 Price']];
  let body = `
    <div style="font-weight:800;font-size:13px;margin-bottom:4px">${esc(d.name)}</div>
    <div style="font-size:11px;color:var(--mute);margin-bottom:10px">🚀 Since ${esc(d.started)} · ⏳ ${esc(d.tracked)} · 🔎 ${d.checks} checks · 💸 ${d.credits} cr</div>
    <div class="btn-row c4" style="margin-bottom:10px">
      ${tabs.map(([k,l]) => `<button class="btn sm ${tab===k?'pri':''}" data-sttab="${k}">${l}</button>`).join('')}
    </div>`;

  if (tab === 'all' || tab === 'sizes') {
    body += `<div class="sec-h"><span>📦 Size Stock Timeline</span><span>${(d.events||[]).length} moves</span></div>`;
    if (!(d.sizes || []).length) {
      body += '<div class="card">No size history recorded yet.</div>';
    } else {
      body += (d.sizes || []).slice(0, tab==='all'?4:12).map(s => `
        <div class="card" style="padding:9px 10px">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px">
            <b>${s.target?'🎯 ':'★ '}${esc(s.size)}</b>
            <span class="pill ${s.live?'ok':'bad'}">${s.live?'🟢 ':'⛔ '}${esc(s.status)}</span>
          </div>
          <div style="font-size:11.5px;color:var(--mute);margin-bottom:5px">🔁 ${s.in_cnt}× in · ${s.out_cnt}× out · ⏳ Live total: <b>${esc(s.total)}</b></div>
          ${(s.wins||[]).slice(0, tab==='all'?2:6).map(w =>
            `<div style="font-size:11px;padding:3px 6px;background:var(--surface2);border-radius:6px;margin-top:3px">↳ ${esc(w.start)} → <b>${esc(w.end)}</b> · ⏳ <b>${esc(w.dur)}</b></div>`
          ).join('')}
        </div>`).join('');
    }
    if ((d.events || []).length) {
      body += `<div class="sec-h"><span>⚡ Recent Stock Events</span></div>`;
      body += (d.events || []).slice(0, tab==='all'?6:25).map(ev =>
        `<div class="log-c ${ev.type==='IN'?'ok':'bad'}">
          <div class="log-top"><span>${ev.type==='IN'?'🟢 '+esc(ev.size)+' Restocked':'⛔ '+esc(ev.size)+' OOS'}</span><span>${esc(ev.time)}</span></div>
          <div class="log-d">${ev.type==='IN' ? `→ ${esc(ev.end)} · ⏳ ${esc(ev.dur)}` : `Was live ${esc(ev.dur)}`}</div>
        </div>`
      ).join('');
    }
  }

  if (tab === 'all' || tab === 'coupons') {
    body += `<div class="sec-h"><span>🎟️ Coupon Timeline</span><span>${(d.coupons||[]).length}</span></div>`;
    body += !(d.coupons||[]).length ? '<div class="card">No coupon history yet.</div>' : (d.coupons||[]).slice(0, tab==='all'?4:20).map(c =>
      `<div class="log-c ${c.active && c.has_code?'ok':(c.has_code?'warn':'bad')}">
        <div class="log-top"><span>${c.has_code?'🎟️ '+esc(c.code):'🔴 No Coupon'}${c.sav>0?' · -'+fmt(c.sav):''}</span><span>${c.active?'◀ NOW':'ENDED'}</span></div>
        <div class="log-d">${esc(c.start)} → ${esc(c.end)} · ⏳ <b>${esc(c.dur)}</b> · Pay ${fmt(c.pay)}</div>
      </div>`
    ).join('');
  }

  if (tab === 'all' || tab === 'price') {
    body += `<div class="sec-h"><span>💰 Price Timeline</span><span>${d.oos_ignored ? '🛡️ '+d.oos_ignored+' OOS ignored' : ''}</span></div>`;
    body += !(d.prices||[]).length ? '<div class="card">No in-stock price data yet.</div>' : (d.prices||[]).slice(0, tab==='all'?4:20).map(pr =>
      `<div class="log-c ${pr.diff<0?'ok':(pr.diff>0?'bad':'')}">
        <div class="log-top"><span>${pr.initial?'🏷️':'📊'} ${fmt(pr.price)}${pr.diff?` (${pr.diff>0?'+':''}${fmt(pr.diff)})`:''}</span><span>⏳ ${esc(pr.dur)}</span></div>
        <div class="log-d">${esc(pr.start)} → ${esc(pr.end)}</div>
      </div>`
    ).join('');
  }

  body += `<div class="btn-row c2" style="margin-top:10px">
    <button class="btn bad sm" id="btnResetStats">🧹 Reset Stats</button>
    <button class="btn sm" id="btnCloseStats">Close</button>
  </div>`;

  openModal('📊 Product Analytics', body);
  document.querySelectorAll('[data-sttab]').forEach(b => b.onclick = () => renderStatsModal(pid, aid, d, b.dataset.sttab));
  document.getElementById('btnCloseStats').onclick = closeModal;
  document.getElementById('btnResetStats').onclick = async () => {
    await api('POST', 'product/analytics/reset', {pid, aid});
    toast('🧹 Stats baseline reset!');
    openProductStats(pid, aid);
  };
}

/* ---------- Coupons & Colours Modal ---------- */
function openCouponsModal(pid) {
  const p = (S.data.products || []).find(x => x.id === pid);
  if (!p) return;
  let html = `<div class="sec-h"><span>🎟️ Coupons (${(p.coupons||[]).length})</span></div>`;
  if (!(p.coupons||[]).length) {
    html += '<div class="card">No coupons found for this product.</div>';
  } else {
    html += p.coupons.map(c => `
      <div class="card" style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:9px 10px">
        <div style="min-width:0"><b>${esc(c.code)}</b> ${c.sav>0?`<span class="pill ok">-${fmt(c.sav)}</span>`:''}<div style="font-size:11px;color:var(--mute)">${esc(c.desc)}</div></div>
        <button class="btn pri sm" style="flex-shrink:0" data-copy="${esc(c.code)}">📋 Copy</button>
      </div>`).join('');
  }
  if ((p.colors || []).length > 1) {
    html += `<div class="sec-h" style="margin-top:10px"><span>🎨 Colours (${p.colors.length})</span></div><div class="btn-row c2">` +
      p.colors.map(c => `<button class="btn sm" data-colurl="${esc(c.url)}">🎨 ${esc(c.name)}</button>`).join('') + '</div>';
  }
  openModal('🎟️ Coupons & Colours', html);
}

/* ---------- 2. TRACK & WALLET ---------- */
function renderTrack() {
  if (!S.data) return;
  const w = new Set(S.data.wallet || []);
  const cards = [['hdfc','HDFC'],['icici','ICICI'],['sbi','SBI'],['axis','AXIS']];
  document.getElementById('walletRow').innerHTML = cards.map(([k, lbl]) =>
    `<button class="btn sm ${w.has(k)?'pri':''}" data-wcard="${k}">${w.has(k)?'✓ ':''}${lbl}</button>`
  ).join('');
  document.getElementById('swWebview').classList.toggle('on', !!S.data.webview);
}

/* ---------- 3. ALERTS ---------- */
function renderAlerts() {
  if (!S.data) return;
  const prods = Object.fromEntries((S.data.products || []).map(p => [p.id, p]));
  const als = S.data.alerts || [];
  if (!als.length) {
    document.getElementById('alertsList').innerHTML = '<div class="empty">Koi alert set nahi hai. Deals tab me 🔔 Alert dabao.</div>';
    return;
  }
  document.getElementById('alertsList').innerHTML = als.map(a => {
    const p = prods[a.pid] || {brand:'', title:'Product #'+a.pid, price:0, store:'ajio'};
    return `<div class="card">
      <div style="display:flex;justify-content:space-between;gap:6px;margin-bottom:4px">
        <b style="font-size:13px">${STORE_IC[p.store]||'🛍️'} ${esc((p.brand?p.brand+' · ':'')+p.title).slice(0,48)}</b>
        <span class="pill ${a.active?'ok':'bad'}">${a.active?(a.snoozed?'🔕 Snoozed':'🟢 Active'):'⏸ Paused'}</span>
      </div>
      <div style="font-size:11.5px;color:var(--mute);margin-bottom:8px">
        🎯 ${a.target>0?'≤ '+fmt(a.target):'Any Price'} · 📏 ${esc(a.size)} · ⏱️ ${a.mins}m
        ${a.cpn_new?' · 🆕 Cpn':''}${a.cpn_rem?' · ❌ CpnRem':''}
      </div>
      <div class="btn-row c5">
        <button class="btn sm ${a.active?'warn':'ok'}" data-altog="${a.id}" data-alact="${a.active?0:1}">${a.active?'⏸':'▶'}</button>
        <button class="btn sm" data-alsnz="${a.id}" data-snzh="${a.snoozed?0:6}">${a.snoozed?'🔔':'🔕 6h'}</button>
        <button class="btn sm" data-aledit="${a.id}">✏️</button>
        <button class="btn ok sm" data-alstats="${a.pid}" data-alaid="${a.id}">📊</button>
        <button class="btn bad sm" data-aldel="${a.id}">🗑️</button>
      </div>
    </div>`;
  }).join('');
}

function openAlertModal(pid, existing = null) {
  const p = (S.data.products || []).find(x => x.id === pid) || {title:'Product', price:0, sizes:[]};
  const tgt = existing ? existing.target : (p.price > 0 ? Math.max(1, p.price - 1) : 0);
  const sz = existing ? existing.size : 'ALL';
  const mins = existing ? existing.mins : 5;
  const cNew = existing ? existing.cpn_new : false;
  const cRem = existing ? existing.cpn_rem : false;
  const szOpts = ['ALL', ...(p.sizes || []).map(s => s.size).slice(0, 10)];

  openModal(existing ? '✏️ Edit Alert' : '🔔 Set New Alert', `
    <div style="font-weight:800;margin-bottom:10px">${esc((p.brand?p.brand+' · ':'')+p.title)}</div>
    <div class="field"><label class="lbl">🎯 Target Price (₹ · 0 = Any Price / Restock)</label><input id="alTgt" class="inp" type="number" value="${tgt}"></div>
    <div class="field"><label class="lbl">📏 Target Size(s) (comma separated or ALL)</label><input id="alSz" class="inp" value="${esc(sz)}">
      <div class="chips" style="margin-top:6px">${szOpts.map(s => `<button type="button" class="chip" data-picksz="${esc(s)}">${esc(s)}</button>`).join('')}</div>
    </div>
    <div class="field"><label class="lbl">⏱️ Check Every (minutes)</label>
      <div class="btn-row c5">${[1,3,5,10,15].map(m => `<button type="button" class="btn sm ${mins===m?'pri':''}" data-pickm="${m}">${m}m</button>`).join('')}</div>
      <input id="alMin" type="hidden" value="${mins}">
    </div>
    <div class="trow"><div><div class="trow-t">🆕 New / Better Coupon Alert</div></div><div id="swCpnNew" class="sw ${cNew?'on':''}"></div></div>
    <div class="trow" style="margin-bottom:12px"><div><div class="trow-t">❌ Coupon Removed Alert</div></div><div id="swCpnRem" class="sw ${cRem?'on':''}"></div></div>
    <button class="btn pri" style="width:100%" id="btnSaveAl">${existing ? '💾 Save Changes' : '🔔 Create Alert'}</button>
  `);

  document.querySelectorAll('[data-picksz]').forEach(b => b.onclick = () => {
    const v = b.dataset.picksz;
    const inp = document.getElementById('alSz');
    if (v === 'ALL') { inp.value = 'ALL'; return; }
    const cur = inp.value.trim().toUpperCase();
    if (!cur || cur === 'ALL') inp.value = v;
    else {
      const parts = cur.split(',').map(x => x.trim()).filter(Boolean);
      if (!parts.includes(v.toUpperCase())) parts.push(v);
      inp.value = parts.join(',');
    }
  });
  document.querySelectorAll('[data-pickm]').forEach(b => b.onclick = () => {
    document.getElementById('alMin').value = b.dataset.pickm;
    document.querySelectorAll('[data-pickm]').forEach(x => x.classList.remove('pri'));
    b.classList.add('pri');
  });
  document.getElementById('swCpnNew').onclick = e => e.currentTarget.classList.toggle('on');
  document.getElementById('swCpnRem').onclick = e => e.currentTarget.classList.toggle('on');
  document.getElementById('btnSaveAl').onclick = async () => {
    try {
      const payload = {
        target: parseInt(document.getElementById('alTgt').value || '0', 10) || 0,
        size: document.getElementById('alSz').value.trim() || 'ALL',
        mins: parseInt(document.getElementById('alMin').value || '5', 10) || 5,
        cpn_new: document.getElementById('swCpnNew').classList.contains('on'),
        cpn_rem: document.getElementById('swCpnRem').classList.contains('on'),
      };
      if (existing) {
        payload.id = existing.id;
        await api('POST', 'alert/update', payload);
        toast('✅ Alert updated!');
      } else {
        payload.pid = pid;
        await api('POST', 'alert', payload);
        toast('🔔 Alert created!');
      }
      closeModal();
      await loadData();
    } catch (err) { toast('❌ ' + err.message); }
  };
}

/* ---------- 5. ADMIN HUB ---------- */
function renderAdmin() {
  if (!S.data || !S.data.admin) return;
  const adm = S.data.admin;
  const subTabs = [['ctrl','⚙️ Ctrl'],['keys','🔑 Keys'],['users','👥 Users'],['logs','📜 Logs'],['stats','📊 Stats']];
  document.getElementById('admSubTabs').innerHTML = subTabs.map(([k,l]) =>
    `<button class="btn sm ${S.admTab===k?'pri':''}" data-atab="${k}">${l}</button>`
  ).join('');

  const el = document.getElementById('admBody');
  if (S.admTab === 'ctrl') {
    const cfg = adm.config || {};
    el.innerHTML = `
      <div class="kpis">
        <div class="kpi"><div class="kpi-v">${adm.live.total_products}</div><div class="kpi-l">Products</div></div>
        <div class="kpi"><div class="kpi-v">${adm.live.active_alerts}</div><div class="kpi-l">Active Alerts</div></div>
        <div class="kpi"><div class="kpi-v">${(adm.pool_rem||0).toLocaleString('en-IN')}</div><div class="kpi-l">Pool Credits</div></div>
      </div>
      <div class="card">
        <div class="sec-h"><span>⚙️ Bot Switches</span></div>
        <div class="trow"><div><div class="trow-t">🌙 Quiet Hours (1–7 AM IST)</div><div class="trow-s">Save credits overnight</div></div><div class="sw ${adm.quiet?'on':''}" data-atog="quiet"></div></div>
        <div class="trow"><div><div class="trow-t">🧠 Adaptive Smart Polling</div><div class="trow-s">Slow down stale OOS checks</div></div><div class="sw ${adm.adaptive?'on':''}" data-atog="adaptive"></div></div>
        <div class="trow"><div><div class="trow-t">💰 Affiliate Links</div><div class="trow-s">Auto-wrap Buy buttons</div></div><div class="sw ${adm.aff?'on':''}" data-atog="aff"></div></div>
        <div class="trow"><div><div class="trow-t">📢 Loot Channel</div><div class="trow-s">Auto-post mega drops</div></div><div class="sw ${adm.loot?'on':''}" data-atog="loot"></div></div>
      </div>
      <div class="card">
        <div class="sec-h"><span>⏱️ Default Check Speed</span><span class="pill">${adm.interval} min</span></div>
        <div class="btn-row c5">${[1,3,5,10,15].map(m => `<button class="btn sm ${adm.interval===m?'pri':''}" data-asetm="${m}">${m}m</button>`).join('')}</div>
      </div>
      <div class="card">
        <div class="sec-h"><span>💰 Affiliate, Loot & Fees Setup</span></div>
        <div class="btn-row c2" style="margin-bottom:6px">
          <input id="cAmz" class="inp" placeholder="Amazon Tag" value="${esc(cfg.aff_amazon_tag||'')}">
          <input id="cFk" class="inp" placeholder="Flipkart AffID" value="${esc(cfg.aff_flipkart_id||'')}">
        </div>
        <div class="field"><input id="cTpl" class="inp" placeholder="Ajio/Myntra Affiliate Template URL" value="${esc(cfg.aff_custom_tpl||'')}"></div>
        <div class="btn-row c2" style="margin-bottom:6px">
          <input id="cLootCh" class="inp" placeholder="Loot Channel @id" value="${esc(cfg.loot_channel_id||'')}">
          <input id="cLootMin" class="inp" type="number" placeholder="Min % OFF" value="${cfg.loot_min_discount||60}">
        </div>
        <div class="btn-row c3" style="margin-bottom:8px">
          <input id="cDel" class="inp" type="number" placeholder="Delivery ₹" value="${cfg.fee_delivery||99}">
          <input id="cFree" class="inp" type="number" placeholder="Free Min ₹" value="${cfg.fee_free_min||799}">
          <input id="cPfee" class="inp" type="number" placeholder="Platform ₹" value="${cfg.fee_platform||23}">
        </div>
        <button class="btn pri" style="width:100%" id="btnSaveCfg">💾 Save Configuration</button>
      </div>
      <div class="card">
        <div class="sec-h"><span>🌐 Proxy Pool</span><span class="pill">${adm.proxies_count} Saved</span></div>
        <div class="field"><textarea id="txtPx" class="inp" style="height:64px" placeholder="ip:port:user:pass (1 per line)"></textarea></div>
        <div class="btn-row c2">
          <button class="btn pri sm" id="btnPxAdd">➕ Add Proxies</button>
          <button class="btn bad sm" id="btnPxClr">🗑️ Clear Proxies</button>
        </div>
      </div>`;
  } else if (S.admTab === 'keys') {
    el.innerHTML = `
      <div class="card">
        <div class="sec-h"><span>🔑 ScraperAPI Key Pool</span><span class="pill ok">${adm.keys.length} Keys</span></div>
        <div class="field"><textarea id="txtKeys" class="inp" style="height:68px" placeholder="Paste 1 or more ScraperAPI keys..."></textarea></div>
        <div class="btn-row c3">
          <button class="btn pri sm" id="btnKeyAdd">➕ Add</button>
          <button class="btn ok sm" id="btnKeyChk">🔄 Live</button>
          <button class="btn bad sm" id="btnKeyPrune">🧹 Expired</button>
        </div>
      </div>
      ${!adm.keys.length ? '<div class="empty">No API keys added yet.</div>' : adm.keys.map(k => `
        <div class="card" style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:9px 10px">
          <div><b>#${k.idx+1} <code>${esc(k.masked)}</code></b><div style="font-size:11px;color:var(--mute)">💳 ${k.rem!=null ? Number(k.rem).toLocaleString('en-IN')+' cr' : 'Tap Live'} ${k.exp ? '· 📅 '+esc(k.exp) : ''}</div></div>
          <button class="btn bad sm" style="width:54px" data-kdel="${k.idx}">🗑️</button>
        </div>`).join('')}`;
  } else if (S.admTab === 'users') {
    el.innerHTML = !adm.users.length ? '<div class="empty">No users yet.</div>' : adm.users.map(u => `
      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;margin-bottom:4px">
          <b>👤 ${esc(u.name)}${u.uname?' (@'+esc(u.uname)+')':''}</b>
          <span class="pill ${u.status==='allowed'?'ok':(u.status==='pending'?'warn':'bad')}">${esc(u.status)}</span>
        </div>
        <div style="font-size:11.5px;color:var(--mute);margin-bottom:8px">ID: ${u.cid} · 🔗 ${u.links} · 🔔 ${u.alerts} · 💳 ${u.cr_today} today / ${u.cr_total.toLocaleString('en-IN')} total · Limit: ${u.lim?u.lim+'/d':'∞'}</div>
        <div class="btn-row c4">
          <button class="btn ok sm" data-ulogs="${u.cid}" data-uname="${esc(u.name)}">📜 Logs</button>
          <button class="btn sm" data-ulinks="${u.cid}" data-uname="${esc(u.name)}">🔗 Links</button>
          <button class="btn sm" data-ulim="${u.cid}" data-curlim="${u.lim}">🎯 Limit</button>
          <button class="btn sm ${u.status==='allowed'?'bad':'ok'}" data-ust="${u.cid}" data-next="${u.status==='allowed'?'blocked':'allowed'}">${u.status==='allowed'?'⛔ Block':'✅ Allow'}</button>
        </div>
      </div>`).join('');
  } else if (S.admTab === 'logs') {
    const fLogs = (adm.logs || []).filter(l => {
      if (S.logFlt === 'check') return ['TRACK','AUTO_CHECK','CHECK_ALL','REFRESH','COLOR_SWITCH','EXP_SEARCH'].includes(l.ev);
      if (S.logFlt === 'alert') return ['ALERT_HIT','ALERT_SAVE','ALERT_BULK'].includes(l.ev) || l.st === 'ALERT';
      if (S.logFlt === 'error') return l.st === 'ERR' || l.ev === 'ERROR';
      return true;
    });
    el.innerHTML = `
      <div class="btn-row c4" style="margin-bottom:8px">
        ${[['all','All'],['check','Checks'],['alert','Alerts'],['error','Errors']].map(([k,l]) =>
          `<button class="btn sm ${S.logFlt===k?'pri':''}" data-lflt="${k}">${l}</button>`).join('')}
      </div>
      <div class="btn-row c2" style="margin-bottom:10px">
        <button class="btn sm" id="btnLogTxt">📥 Export .txt</button>
        <button class="btn bad sm" id="btnLogClr">🗑️ Clear Logs</button>
      </div>
      ${!fLogs.length ? '<div class="empty">No logs match this filter.</div>' : fLogs.map(l => `
        <div class="log-c ${l.st==='ERR'?'bad':(l.st==='ALERT'?'warn':'ok')}">
          <div class="log-top"><span>${esc(l.ev)} ${l.cr>0?'· -'+l.cr+' cr':''}${l.user?' · 👤 '+esc(l.user):''}</span><span>${esc(l.t)}</span></div>
          ${l.title ? `<div class="log-p">${esc(l.title)}</div>` : ''}
          <div class="log-d">${esc(l.det)}</div>
        </div>`).join('')}`;
  } else if (S.admTab === 'stats') {
    const st = adm.log_stats || {};
    const wk = st.work || {};
    el.innerHTML = `
      <div class="card">
        <div class="sec-h"><span>🩺 Bot Health</span><span class="pill ${st.err?'warn':'ok'}">${esc(st.ok_pct_str||'100%')} OK</span></div>
        <div class="bar-bg"><div class="bar-fg" style="width:${st.bar_pct||100}%"></div></div>
        <div class="kpis" style="margin-top:8px;margin-bottom:0">
          <div class="kpi"><div class="kpi-v">${(st.ok||0).toLocaleString('en-IN')}</div><div class="kpi-l">OK</div></div>
          <div class="kpi"><div class="kpi-v" style="color:var(--bad)">${st.err||0}</div><div class="kpi-l">Errors</div></div>
          <div class="kpi"><div class="kpi-v">${(st.credits||0).toLocaleString('en-IN')}</div><div class="kpi-l">Credits (${st.avg_cr||0}/chk)</div></div>
        </div>
      </div>
      <div class="card">
        <div class="sec-h"><span>⚡ Work Breakdown</span></div>
        <div class="trow"><span>🤖 Auto Checks</span><b>${(wk.auto||[0,0])[0]} (${(wk.auto||[0,0])[1]} cr)</b></div>
        <div class="trow"><span>➕ Tracks</span><b>${(wk.track||[0,0])[0]} (${(wk.track||[0,0])[1]} cr)</b></div>
        <div class="trow"><span>🔍 Ajio Search</span><b>${(wk.search||[0,0])[0]} (${(wk.search||[0,0])[1]} cr)</b></div>
        <div class="trow"><span>🔄 Refreshes</span><b>${(wk.refresh||[0,0])[0]} (${(wk.refresh||[0,0])[1]} cr)</b></div>
        <div class="trow"><span>🔔 Alerts Sent</span><b>${wk.alerts||0}</b></div>
      </div>
      <div class="card">
        <div class="sec-h"><span>🏪 Stores</span></div>
        ${(st.stores||[]).map(x => `<div class="trow"><span><b>${esc(x.name)}</b> (${esc(x.pct)})</span><span>${x.checks} chk · <b>${x.cr} cr</b>${x.err?' · ⚠️ '+x.err:''}</span></div>`).join('') || '<div class="empty">No store checks</div>'}
      </div>
      <div class="card">
        <div class="sec-h"><span>💳 Top Product Spenders</span></div>
        ${(st.spenders||[]).map((x,i) => `<div class="trow"><span>${i+1}. <b>${esc(x.name)}</b></span><span><b>${x.cr} cr</b> (${esc(x.pct)})</span></div>`).join('') || '<div class="empty">0 credits spent</div>'}
      </div>
      ${(st.errors||[]).length ? `<div class="card"><div class="sec-h"><span>⚠️ Recent Errors</span></div>${st.errors.map(e => `<div class="log-c bad"><div class="log-d">${esc(e)}</div></div>`).join('')}</div>` : ''}`;
  }
}

/* ---------- Load Data ---------- */
async function loadData(silent = false) {
  try {
    S.data = await api('GET', 'data');
    const cr = S.data.credits || {used:0, limit:0};
    document.getElementById('crPill').textContent = `💳 ${cr.used}${cr.limit ? '/' + cr.limit : ''}`;
    renderDock();
    setTab(S.tab);
    if (!silent) toast('✓ Synced');
  } catch (err) {
    document.getElementById('dealsList').innerHTML = `<div class="empty">❌ ${esc(err.message)}</div>`;
  }
}

/* ---------- Delegated Click Handlers ---------- */
document.addEventListener('click', async e => {
  const b = e.target.closest('button, .sw');
  if (!b) return;
  const d = b.dataset;

  try {
    if (d.go) return setTab(d.go);
    if (d.store) { S.store = d.store; return renderDeals(); }
    if (d.flt) { S.flt = d.flt; return renderDeals(); }
    if (d.ext) return openExt(d.ext);
    if (d.copy) return copyText(d.copy);
    if (d.bill) { S.billOpen[d.bill] = !S.billOpen[d.bill]; return renderDeals(); }
    if (d.cpns) return openCouponsModal(Number(d.cpns));
    if (d.pstats) return openProductStats(Number(d.pstats), 0);
    if (d.alstats) return openProductStats(Number(d.alstats), Number(d.alaid || 0));
    if (d.addal) return openAlertModal(Number(d.addal), null);
    if (d.aledit) {
      const al = (S.data.alerts || []).find(x => x.id === Number(d.aledit));
      if (al) openAlertModal(al.pid, al);
      return;
    }
    if (d.pref) {
      toast('🔄 Refreshing live...');
      await api('POST', 'product/refresh', {pid: Number(d.pref)});
      toast('✅ Refreshed!');
      return loadData(true);
    }
    if (d.colurl) {
      closeModal();
      toast('🎨 Switching colour...');
      await api('POST', 'product/color', {url: d.colurl});
      toast('✅ Colour tracked!');
      return loadData(true);
    }
    if (d.prem) {
      await api('POST', 'product/remove', {pid: Number(d.prem)});
      toast('🗑️ Removed');
      return loadData(true);
    }
    if (d.altog) {
      await api('POST', 'alert/update', {id: Number(d.altog), active: d.alact === '1'});
      toast(d.alact === '1' ? '▶ Resumed' : '⏸ Paused');
      return loadData(true);
    }
    if (d.alsnz) {
      await api('POST', 'alert/snooze', {id: Number(d.alsnz), hours: Number(d.snzh)});
      toast(Number(d.snzh) > 0 ? '🔕 Snoozed 6h' : '🔔 Unsnoozed');
      return loadData(true);
    }
    if (d.aldel) {
      await api('POST', 'alert/delete', {id: Number(d.aldel)});
      toast('🗑️ Alert deleted');
      return loadData(true);
    }
    if (d.wcard) {
      const w = new Set(S.data.wallet || []);
      if (w.has(d.wcard)) w.delete(d.wcard); else w.add(d.wcard);
      await api('POST', 'wallet', {cards: [...w]});
      S.data.wallet = [...w];
      toast('💳 Wallet updated');
      return renderTrack();
    }
    if (d.atab) { S.admTab = d.atab; return renderAdmin(); }
    if (d.lflt) { S.logFlt = d.lflt; return renderAdmin(); }
    if (d.atog) {
      await api('POST', 'admin/toggle', {key: d.atog});
      toast('✅ Updated');
      return loadData(true);
    }
    if (d.asetm) {
      await api('POST', 'admin/interval', {mins: Number(d.asetm)});
      toast(`⏱️ Speed: ${d.asetm}m`);
      return loadData(true);
    }
    if (d.kdel !== undefined) {
      await api('POST', 'admin/keys/remove', {idx: Number(d.kdel)});
      toast('🗑️ Key removed');
      return loadData(true);
    }
    if (d.ust) {
      await api('POST', 'admin/user', {cid: Number(d.ust), status: d.next});
      toast('✅ User ' + d.next);
      return loadData(true);
    }
    if (d.ulim) {
      const v = prompt('Daily credit limit (0 = Unlimited):', d.curlim || '0');
      if (v === null) return;
      await api('POST', 'admin/user/limit', {cid: Number(d.ulim), limit: parseInt(v, 10) || 0});
      toast('🎯 Limit saved');
      return loadData(true);
    }
    if (d.ulinks) {
      openModal('🔗 Links · ' + d.uname, '<div class="empty">Loading...</div>');
      const r = await api('POST', 'admin/user/links', {cid: Number(d.ulinks)});
      const items = r.links || [];
      openModal('🔗 Links · ' + d.uname, !items.length ? '<div class="empty">No tracked links.</div>' : items.map(it =>
        `<div class="card" style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:9px 10px">
          <div style="min-width:0"><b>${STORE_IC[it.store]||'🛍️'} ${esc(it.name)}</b><div style="font-size:11px;color:var(--ok)">${fmt(it.pay)}</div></div>
          <button class="btn pri sm" style="flex-shrink:0" data-ext="${esc(it.url)}">Open</button>
        </div>`).join(''));
      return;
    }
    if (d.ulogs) {
      openModal('📜 Logs · ' + d.uname, '<div class="empty">Loading user logs...</div>');
      const r = await api('POST', 'admin/user/logs', {cid: Number(d.ulogs), filter: 'all'});
      const logs = r.logs || [];
      openModal('📜 Logs · ' + d.uname, !logs.length ? '<div class="empty">No logs for this user yet.</div>' : logs.map(l =>
        `<div class="log-c ${l.st==='ERR'?'bad':(l.st==='ALERT'?'warn':'ok')}">
          <div class="log-top"><span>${esc(l.ev)} ${l.cr>0?'· -'+l.cr+' cr':''}</span><span>${esc(l.t)}</span></div>
          ${l.title ? `<div class="log-p">${esc(l.title)}</div>` : ''}
          <div class="log-d">${esc(l.det)}</div>
        </div>`).join(''));
      return;
    }
    if (d.qtrack) {
      toast('📌 Tracking product...');
      await api('POST', 'add', {text: d.qtrack});
      toast('✅ Added to Watchlist!');
      return loadData(true);
    }

    /* Static ID buttons */
    if (b.id === 'btnReload') return loadData();
    if (b.id === 'btnTheme') { document.documentElement.classList.toggle('dark'); return; }
    if (b.id === 'swWebview') {
      const nextOn = !S.data.webview;
      await api('POST', 'mode', {on: nextOn});
      S.data.webview = nextOn;
      renderTrack();
      return toast(nextOn ? '📱 Mini-App ON' : '📱 Mini-App OFF');
    }
    if (b.id === 'btnBulkResume' || b.id === 'btnBulkPause') {
      const op = b.id === 'btnBulkResume' ? 'resume' : 'pause';
      await api('POST', 'alert/bulk', {op});
      toast(op === 'resume' ? '▶ All alerts resumed' : '⏸ All alerts paused');
      return loadData(true);
    }
    if (b.id === 'btnTrackClear') { document.getElementById('txtLinks').value = ''; document.getElementById('trackProg').textContent = ''; return; }
    if (b.id === 'btnTrackRun') {
      const txt = document.getElementById('txtLinks').value.trim();
      if (!txt) return toast('Link paste karo pehle');
      const r = await api('POST', 'links', {text: txt});
      const links = (r.links || []).slice(0, 25);
      if (!links.length) return toast('❌ Valid store link nahi mila');
      const prog = document.getElementById('trackProg');
      let ok = 0;
      for (let i = 0; i < links.length; i++) {
        prog.textContent = `⏳ Tracking ${i+1}/${links.length}...`;
        try { await api('POST', 'add', {text: links[i]}); ok++; } catch (e) { toast(`#${i+1} fail: ${e.message}`); }
      }
      prog.textContent = `✅ Tracked ${ok}/${links.length} product(s)!`;
      document.getElementById('txtLinks').value = '';
      return loadData(true);
    }
    if (b.id === 'sqCpnBtn') {
      S.sqCpnOnly = !S.sqCpnOnly;
      b.textContent = S.sqCpnOnly ? '🎟️ Coupon Only: ON' : '🎟️ Coupon Only: OFF';
      b.classList.toggle('ok', S.sqCpnOnly);
      return;
    }
    if (b.id === 'btnAjioSearch') {
      const query = document.getElementById('sqQuery').value.trim();
      if (query.length < 2) return toast('Keyword daalo');
      document.getElementById('searchMeta').textContent = '⏳ Searching Ajio live...';
      document.getElementById('searchResults').innerHTML = '';
      const r = await api('POST', 'admin/ajio_search', {
        query,
        min_price: parseInt(document.getElementById('sqMin').value || '0', 10) || 0,
        max_price: parseInt(document.getElementById('sqMax').value || '0', 10) || 0,
        size: document.getElementById('sqSize').value.trim(),
        sort: document.getElementById('sqSort').value,
        coupon_only: S.sqCpnOnly,
      });
      document.getElementById('searchMeta').textContent = `⚡ Matched ${(r.items||[]).length} (Scanned ${r.total_scanned} · ${r.credits} cr)`;
      document.getElementById('searchResults').innerHTML = !(r.items||[]).length ? '<div class="empty">No matching products found.</div>' : r.items.map(it => `
        <div class="card">
          <div class="p-top">
            ${it.img ? `<img class="p-img" src="${esc(it.img)}" loading="lazy">` : '<div class="p-img"></div>'}
            <div class="p-info">
              <div class="p-meta"><span class="pill">🛍️ AJIO</span>${it.coupon?`<span class="pill ok">🎟️ ${esc(it.coupon)} (-${fmt(it.sav)})</span>`:''}</div>
              <div class="p-title">${esc((it.brand?it.brand+' · ':'')+it.title)}</div>
              <div class="p-price"><span class="p-now">${fmt(it.pay)}</span>${it.mrp>it.price?`<span class="p-mrp">${fmt(it.mrp)}</span>`:''}${it.off?`<span class="p-off">${it.off}% OFF</span>`:''}</div>
              <div class="sz-wrap">${(it.sizes||[]).map(s=>`<span class="sz">${esc(s)}</span>`).join('')}</div>
            </div>
          </div>
          <div class="btn-row c2">
            <button class="btn pri sm" data-qtrack="${esc(it.url)}">📌 Quick Track</button>
            <button class="btn sm" data-ext="${esc(it.url)}">🛒 Open Ajio</button>
          </div>
        </div>`).join('');
      return;
    }
    if (b.id === 'btnSaveCfg') {
      await api('POST', 'admin/config', {
        aff_amazon_tag: document.getElementById('cAmz').value,
        aff_flipkart_id: document.getElementById('cFk').value,
        aff_custom_tpl: document.getElementById('cTpl').value,
        loot_channel_id: document.getElementById('cLootCh').value,
        loot_min_discount: parseInt(document.getElementById('cLootMin').value || '60', 10) || 60,
        fee_delivery: parseInt(document.getElementById('cDel').value || '99', 10) || 0,
        fee_free_min: parseInt(document.getElementById('cFree').value || '799', 10) || 0,
        fee_platform: parseInt(document.getElementById('cPfee').value || '23', 10) || 0,
      });
      toast('💾 Settings saved!');
      return loadData(true);
    }
    if (b.id === 'btnKeyAdd') {
      const k = document.getElementById('txtKeys').value.trim();
      if (!k) return toast('Key paste karo');
      const r = await api('POST', 'admin/keys/add', {keys: k});
      toast(`✅ Added ${r.added} key(s)`);
      return loadData(true);
    }
    if (b.id === 'btnKeyChk') {
      toast('🔄 Checking live balances...');
      await api('POST', 'admin/keys/check', {});
      toast('✅ Live balances updated!');
      return loadData(true);
    }
    if (b.id === 'btnKeyPrune') {
      toast('🧹 Checking & removing expired keys...');
      const r = await api('POST', 'admin/keys/prune_expired', {});
      toast(r.removed > 0 ? `🧹 Removed ${r.removed} expired (${r.kept} kept)` : `✅ All ${r.kept} keys active!`);
      return loadData(true);
    }
    if (b.id === 'btnPxAdd') {
      const p = document.getElementById('txtPx').value.trim();
      if (!p) return toast('Proxy paste karo');
      const r = await api('POST', 'admin/proxies/add', {proxies: p});
      toast(`✅ Added ${r.added} (Total ${r.total})`);
      return loadData(true);
    }
    if (b.id === 'btnPxClr') {
      await api('POST', 'admin/proxies/clear', {});
      toast('🗑️ Proxies cleared');
      return loadData(true);
    }
    if (b.id === 'btnLogTxt') {
      const r = await api('GET', 'logs');
      const blob = new Blob([r.text || ''], {type: 'text/plain'});
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = 'dmrx_logs.txt';
      a.click();
      return toast('📥 Downloaded dmrx_logs.txt');
    }
    if (b.id === 'btnLogClr') {
      if (!confirm('Clear all activity logs?')) return;
      await api('POST', 'admin/logs/clear', {});
      toast('🗑️ Logs cleared');
      return loadData(true);
    }
  } catch (err) {
    toast('❌ ' + err.message);
  }
});

document.getElementById('qDeals').oninput = () => renderDeals();
loadData(true);
</script>
</body></html>
"""
