"""DMRX ALERT — Complete 3D Dark-Luxury Telegram Mini App (/app).

Full bot control in WebView:
  - Deals / Watchlist (search, store tabs, Drops/ATL & In-Stock chips, Live Refresh, History, Buy, Remove)
  - Add / Bulk Track (up to 25 links across Ajio, Myntra, Flipkart, Amazon + instant Alert wizard)
  - Alerts (Create, Edit, Pause/Resume, Snooze 6h, Delete, Bulk Pause/Resume All)
  - Settings & Admin Hub (Web View ON/OFF, Quiet Hours, Affiliate, Loot Channel, Check Speed,
    ScraperAPI Key Pool, Proxy Pool, User Approvals, Live Bot Logs & .txt Export)

Every API call is verified with Telegram initData HMAC-SHA256; chat_id comes only from that.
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
from multi_scraper import extract_all_supported_urls, extract_share_title_hint

logger = logging.getLogger(__name__)
IST = timezone(timedelta(hours=5, minutes=30))

_CTX: dict = {}
_ADD_SEM = threading.BoundedSemaphore(3)
_BUSY: set = set()
_BUSY_LOCK = threading.Lock()
MAX_BODY = 16384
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


# ---------- serializers ----------
def _sizes(p):
    try:
        raw = json.loads(p.sizes_json or "[]")
        out = []
        for s in raw[:30]:
            name = str(s.get("size") or "").strip().replace(":", "")[:12]
            if name:
                out.append({"size": name, "in": bool(s.get("in_stock"))})
        return out, bool(raw) and not any(s.get("in_stock") for s in raw)
    except Exception:
        return [], False


def _product(p, hist_url, buy_url):
    sizes, oos = _sizes(p)
    price = int(p.current_price or 0)
    raw_pay = int(p.final_payable or 0)
    pay = raw_pay if (raw_pay >= int(price * 0.25)) else price
    h_u = hist_url(p.id) or ""
    if h_u and "from=" not in h_u:
        h_u = f"{h_u}&from=app" if "?" in h_u else f"{h_u}?from=app"
    try:
        cols = json.loads(p.colors_json or "[]")
        col_cnt = len(cols) if isinstance(cols, list) else 0
    except Exception:
        col_cnt = 0
    return {
        "id": p.id,
        "store": (p.platform or "ajio").lower(),
        "brand": p.brand or "",
        "title": p.title or "Product",
        "color": (p.color or "")[:32],
        "colors": col_cnt,
        "img": p.image_url if (p.image_url or "").startswith("http") else "",
        "price": price,
        "mrp": int(p.mrp or 0),
        "off": int(p.discount_pct or 0),
        "pay": pay,
        "coupon": p.best_coupon_code or "",
        "low": int(p.all_time_low or 0),
        "hike": bool(getattr(p, "pre_sale_hike", False)),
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
    }


def _admin_payload(db) -> dict:
    keys = _CTX["get_keys"](db) if "get_keys" in _CTX else []
    mask_fn = _CTX.get("mask_key") or (lambda k: k[:5] + "•••" + k[-4:] if len(k) > 9 else k)
    rem_map = _CTX.get("key_rem") or {}
    exp_map = _CTX.get("key_exp") or {}
    key_rows = []
    for idx, k in enumerate(keys):
        key_rows.append({
            "idx": idx,
            "masked": mask_fn(k),
            "rem": rem_map.get(k),
            "exp": exp_map.get(k, ""),
        })

    proxies = _CTX["get_proxies"](db) if "get_proxies" in _CTX else []
    users = db.query(BotUser).order_by(BotUser.created_at.desc()).limit(30).all()
    today = _CTX["ist_today"]()
    user_rows = []
    for u in users:
        cr_t = int(u.credits_used_today or 0) if u.credits_reset_date == today else 0
        user_rows.append({
            "cid": u.chat_id,
            "name": (u.full_name or u.username or str(u.chat_id))[:24],
            "uname": u.username or "",
            "status": u.status or "pending",
            "cr_today": cr_t,
            "cr_total": int(u.credits_used_total or 0), "lim": int(getattr(u, "daily_credit_limit", 0) or 0),
        })

    logs = db.query(ActivityLog).order_by(ActivityLog.id.desc()).limit(35).all()
    log_rows = []
    for lg in logs:
        ts = lg.created_at
        if ts and ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        log_rows.append({
            "t": ts.astimezone(IST).strftime("%d %b %I:%M %p") if ts else "",
            "ev": lg.event_type or "INFO",
            "st": lg.status or "OK",
            "title": (lg.product_title or "")[:55],
            "det": (lg.details or "")[:110],
            "cr": int(lg.credits_used or 0),
        })

    return {
        "quiet": get_setting_str(db, "quiet_hours_enabled", "0") == "1",
        "aff": get_setting_str(db, "aff_enabled", "0") == "1",
        "loot": get_setting_str(db, "loot_enabled", "0") == "1",
        "interval": max(1, get_setting_int(db, "check_interval_minutes", 5)),
        "keys": key_rows,
        "proxies_count": len(proxies),
        "users": user_rows,
        "logs": log_rows,
    }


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
        "products": [_product(p, _CTX["hist_url"], lambda u, pl: _CTX["wrap_url"](u, pl, db)) for p in rows],
        "watched": list(known),
        "alerts": [_alert(a) for a in alerts],
        "webview": is_webview_on(db, chat_id),
        "is_admin": is_adm,
        "credits": {"used": used_t, "limit": lim_t},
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
    return str(value or "ALL").strip().replace(":", "")[:12] or "ALL"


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


def _run_bg_scrape(chat_id: int, url: str, hint: str = "", trigger: str = "TRACK", product_id=None) -> dict:
    loop = _CTX.get("loop")
    if loop is None:
        raise ApiError("Bot abhi start ho raha hai, 10 sec baad try karo.", 503)
    with _BUSY_LOCK:
        if chat_id in _BUSY:
            raise ApiError("Pehla request abhi chal raha hai.", 429)
        _BUSY.add(chat_id)
    try:
        if not _ADD_SEM.acquire(timeout=5):
            raise ApiError("Server busy hai, thodi der me try karo.", 503)
        try:
            future = asyncio.run_coroutine_threadsafe(
                _scrape(url, chat_id, hint, trigger=trigger, product_id=product_id), loop
            )
            try:
                return {"pid": future.result(timeout=100)}
            except ApiError:
                raise
            except Exception as exc:
                future.cancel()
                logger.warning("Mini App scrape failed: %s", exc)
                raise ApiError("Product fetch nahi ho paya. Link check karke dobara try karo.", 502)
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


def handle_api(method: str, name: str, body: dict, init_data: str):
    """Returns (status, dict)."""
    try:
        chat_id = verify_init_data(init_data)
        db = SessionLocal()
        try:
            is_adm = _require_allowed(db, chat_id)
            if not is_adm:
                raise ApiError("🔒 Web View abhi sirf Owner ke liye active hai.", 403)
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
                    is_active=True,
                )
                db.add(al)
                db.commit()
                p = db.query(Product).filter(Product.id == pid).first()
                if p:
                    add_activity_log(db, event_type="ALERT_SAVE", status="ALERT", site_url=p.url, product_title=f"{p.brand} - {p.title}"[:120], details="Alert saved from Mini App")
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
                key_map = {"quiet": "quiet_hours_enabled", "aff": "aff_enabled", "loot": "loot_enabled"}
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
            if name == "admin/logs/clear":
                _require_admin(chat_id)
                db.query(ActivityLog).delete()
                db.commit()
                return 200, {"ok": True}

            raise ApiError("Not found", 404)
        finally:
            db.close()
    except ApiError as exc:
        return exc.status, {"error": str(exc)}
    except Exception:
        logger.exception("Mini App API error: %s", name)
        return 500, {"error": "Kuch gadbad ho gayi."}


# ---------- 3D DARK-LUXURY MINI-APP UI ----------
APP_HTML = r"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,viewport-fit=cover">
<title>DMRX Alert</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{
  --bg:#faf9f5;
  --surface:#ffffff;
  --surface2:#f0eee8;
  --line:#dedbd2;
  --line-strong:#c9c5b8;
  --text:#141413;
  --mute:#4a4842;
  --acc:#141413;
  --acc-fg:#ffffff;
  --ok:#15803d;
  --ok-bg:rgba(21,128,61,.12);
  --bad:#b91c1c;
  --bad-bg:rgba(185,28,28,.12);
  --warn:#b45309;
  --warn-bg:rgba(180,83,9,.13);
  --cy:#0369a1;
  --cy-bg:rgba(3,105,161,.12);
  --dock:rgba(250,249,245,.96);
}
html.dark{
  --bg:#0e0e0d;
  --surface:#171715;
  --surface2:#22211e;
  --line:#2e2d28;
  --line-strong:#43413a;
  --text:#f6f5f0;
  --mute:#bab7ad;
  --acc:#f6f5f0;
  --acc-fg:#111110;
  --ok:#34d399;
  --ok-bg:rgba(52,211,153,.16);
  --bad:#f87171;
  --bad-bg:rgba(248,113,113,.16);
  --warn:#fbbf24;
  --warn-bg:rgba(251,191,36,.16);
  --cy:#38bdf8;
  --cy-bg:rgba(56,189,248,.16);
  --dock:rgba(14,14,13,.96);
}
*{box-sizing:border-box;margin:0;padding:0;-webkit-tap-highlight-color:transparent}
body{
  background:var(--bg);
  color:var(--text);
  font:600 14.5px/1.45 -apple-system,BlinkMacSystemFont,Inter,Roboto,"Segoe UI",sans-serif;
  overflow-x:hidden;min-height:100vh;
  transition:background .16s ease,color .16s ease;
}
.wrap{max-width:640px;margin:0 auto;padding:14px 13px calc(92px + env(safe-area-inset-bottom))}
header{
  display:flex;justify-content:space-between;align-items:center;gap:8px;
  padding-bottom:12px;margin-bottom:14px;border-bottom:1.5px solid var(--line);
}
.brand{display:flex;gap:10px;align-items:center;font-weight:900;font-size:17px;letter-spacing:-.01em;color:var(--text)}
.logo{
  width:36px;height:36px;border-radius:8px;
  background:var(--acc);color:var(--acc-fg);
  display:grid;place-items:center;flex:none;
}
.sub{color:var(--mute);font-size:12px;font-weight:700}
.hdr-r{display:flex;align-items:center;gap:7px}
.theme-btn{
  border:1.5px solid var(--line-strong);background:var(--surface);color:var(--text);
  border-radius:7px;padding:6px 10px;font-family:inherit;font-size:12px;font-weight:800;
  cursor:pointer;display:inline-flex;align-items:center;gap:5px;white-space:nowrap;
}
.theme-btn:active{transform:scale(.97)}
.live-pill{
  display:inline-flex;align-items:center;gap:5px;padding:5px 9px;border-radius:7px;
  font-size:11px;font-weight:800;letter-spacing:.04em;text-transform:uppercase;
  background:var(--ok-bg);color:var(--ok);border:1px solid var(--ok);
}
.dot{width:7px;height:7px;border-radius:50%;background:var(--ok);animation:pulse 1.8s infinite}
@keyframes pulse{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.4;transform:scale(.82)}}
h2{font-size:19px;font-weight:900;margin-bottom:11px;letter-spacing:-.02em;color:var(--text)}
h3{font-size:12.5px;font-weight:900;color:var(--mute);text-transform:uppercase;letter-spacing:.06em;margin:14px 0 8px}
svg{width:18px;height:18px;fill:none;stroke:currentColor;stroke-width:2.3;stroke-linecap:round;stroke-linejoin:round}

/* Swiss Editorial Cards & KPI Tiles */
.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:12px}
.stat{
  background:var(--surface);border:1.5px solid var(--line);
  border-radius:9px;padding:11px 10px;
}
.stat b{font-size:22px;font-weight:900;display:block;font-variant-numeric:tabular-nums;color:var(--text)}
.stat span{color:var(--mute);font-size:11.5px;font-weight:800;text-transform:uppercase;letter-spacing:.03em}
.card{
  background:var(--surface);border:1.5px solid var(--line);
  border-radius:10px;padding:13px;margin-bottom:10px;
}
.card-in{
  background:var(--surface2);border:1px solid var(--line);
  border-radius:8px;padding:9px 11px;margin-top:8px;
}

/* Bold High-Contrast Search & Inputs */
input,textarea{
  width:100%;background:var(--surface);border:1.5px solid var(--line-strong);
  color:var(--text);border-radius:8px;padding:12px 13px;
  font-family:inherit;font-size:15px;font-weight:700;outline:none;
}
input::placeholder,textarea::placeholder{color:var(--mute);font-weight:700;opacity:1}
input:focus,textarea:focus{border-color:var(--acc);box-shadow:0 0 0 2px var(--line-strong)}
textarea{resize:vertical;min-height:92px}

.chips{display:flex;gap:7px;overflow-x:auto;padding:9px 0;scrollbar-width:none}
.chips::-webkit-scrollbar{display:none}
.chip{
  flex:none;background:var(--surface);border:1.5px solid var(--line-strong);color:var(--text);
  border-radius:7px;padding:7px 12px;font-family:inherit;font-weight:800;font-size:12.5px;
  cursor:pointer;text-transform:capitalize;white-space:nowrap;
}
.chip:active{transform:scale(.97)}
.chip.on{background:var(--acc);border-color:var(--acc);color:var(--acc-fg)}
.chip.out{text-decoration:line-through;opacity:.55}
.chip.out.on{opacity:1}

.row{display:flex;gap:12px}.grow{flex:1;min-width:0}
.pic{
  width:80px;height:100px;border-radius:8px;background:var(--surface2);object-fit:cover;flex:none;
  display:grid;place-items:center;color:var(--mute);border:1px solid var(--line);
}
.meta{font-size:11.5px;color:var(--mute);text-transform:uppercase;letter-spacing:.05em;font-weight:900}
.name{font-weight:800;font-size:14.5px;line-height:1.32;color:var(--text);margin-top:3px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.price{display:flex;gap:7px;align-items:baseline;flex-wrap:wrap;margin-top:6px}
.price b{font-size:20px;font-weight:900;font-variant-numeric:tabular-nums;color:var(--text)}
.price s{color:var(--mute);font-size:12.5px;font-weight:700}
.off{color:var(--ok);font-weight:900;font-size:12.5px}
.tag{font-size:11px;font-weight:800;border-radius:6px;padding:3px 8px;background:var(--surface2);color:var(--text);border:1px solid var(--line)}
.tag.ok{background:var(--ok-bg);color:var(--ok);border-color:var(--ok)}
.tag.bad{background:var(--bad-bg);color:var(--bad);border-color:var(--bad)}
.tag.warn{background:var(--warn-bg);color:var(--warn);border-color:var(--warn)}
.tag.cy{background:var(--cy-bg);color:var(--cy);border-color:var(--cy)}

/* Crisp Swiss Buttons */
.acts{display:flex;gap:7px;margin-top:11px;flex-wrap:wrap}
.btn{
  flex:1;min-height:40px;padding:0 10px;border-radius:8px;
  font-family:inherit;font-weight:800;font-size:13px;cursor:pointer;
  display:flex;align-items:center;justify-content:center;gap:5px;text-decoration:none;
  color:var(--text);background:var(--surface2);border:1.5px solid var(--line-strong);
  white-space:nowrap;transition:transform .08s ease;
}
.btn:active{transform:scale(.97)}
.btn.main{background:var(--acc);border-color:var(--acc);color:var(--acc-fg)}
.btn.buy{background:var(--ok);border-color:var(--ok);color:#ffffff}
.btn.del{color:var(--bad);flex:0 0 42px;background:var(--bad-bg);border-color:var(--bad)}
.btn.sm{min-height:35px;font-size:12px;border-radius:7px}
.btn:disabled{opacity:.5;pointer-events:none}
.big{width:100%;min-height:48px;font-size:15px;margin-top:12px}

label{display:block;color:var(--text);font-size:12px;font-weight:900;text-transform:uppercase;letter-spacing:.04em;margin:13px 0 6px}
.empty{text-align:center;color:var(--mute);font-weight:700;padding:40px 16px}
.empty .btn{margin:14px auto 0;max-width:210px}

/* Bottom Navigation Bar */
nav{
  position:fixed;left:0;right:0;bottom:0;
  max-width:640px;margin:0 auto;
  display:grid;grid-template-columns:repeat(4,1fr);gap:4px;
  background:var(--dock);backdrop-filter:blur(12px);
  border-top:1.5px solid var(--line);
  padding:7px 8px calc(8px + env(safe-area-inset-bottom));z-index:20;
}
nav button{
  background:none;border:0;color:var(--mute);font-family:inherit;font-weight:800;font-size:11.5px;
  display:flex;flex-direction:column;align-items:center;gap:3px;padding:7px 4px;cursor:pointer;border-radius:8px;
}
nav button.on{color:var(--acc-fg);background:var(--acc)}

.sw{
  width:50px;height:28px;border-radius:99px;background:var(--surface2);border:1.5px solid var(--line-strong);
  position:relative;cursor:pointer;flex:none;
}
.sw:after{
  content:"";position:absolute;width:20px;height:20px;border-radius:50%;
  background:var(--mute);top:2.5px;left:3px;transition:.16s ease;
}
.sw.on{background:var(--ok);border-color:var(--ok)}
.sw.on:after{left:24px;background:#ffffff}

.log-row{font-size:12px;font-weight:600;padding:8px 0;border-bottom:1px solid var(--line)}
.log-row:last-child{border-bottom:0}
.toast{
  position:fixed;left:14px;right:14px;bottom:82px;max-width:612px;margin:auto;
  background:var(--acc);color:var(--acc-fg);border:1.5px solid var(--line-strong);border-radius:9px;
  padding:12px 14px;font-weight:800;font-size:13.5px;z-index:40;display:none;
}
.toast.show{display:block}.toast.bad{background:var(--bad);color:#fff;border-color:var(--bad)}
.skel{height:120px;animation:p 1.2s infinite alternate}@keyframes p{to{opacity:.42}}
</style></head><body>
<div class="wrap">
<header>
  <div class="brand">
    <div class="logo"><svg viewBox="0 0 24 24"><path d="M6 8a6 6 0 0 1 12 0c0 7 3 7 3 9H3c0-2 3-2 3-9M10 21h4"/></svg></div>
    <div>DMRX ALERT<div class="sub">Price Tracker &amp; Control</div></div>
  </div>
  <div class="hdr-r">
    <button class="theme-btn" id="themeBtn" type="button">🌙 Dark</button>
    <span class="live-pill" id="live"><span class="dot"></span>Live</span>
  </div>
</header>
<main id="view"><div class="card skel"></div><div class="card skel"></div></main>
</div>
<div class="toast" id="toast"></div>
<div id="cfmBox" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:80;align-items:center;justify-content:center;padding:18px">
  <div class="card" style="width:100%;max-width:340px;margin:0;padding:16px">
    <div id="cfmTxt" style="font-size:15px;font-weight:800;margin-bottom:14px"></div>
    <div class="acts" style="margin-top:0">
      <button class="btn" id="cfmNo" type="button">Cancel</button>
      <button class="btn main" id="cfmYes" type="button">Confirm</button>
    </div>
  </div>
</div>
<nav id="nav"></nav>
<script>
const tg = window.Telegram && Telegram.WebApp;
const ICON = {
 deals:'<svg viewBox="0 0 24 24"><path d="M20 13 13 20l-9-9V4h7zM8 8h.01"/></svg>',
 add:'<svg viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg>',
 alerts:'<svg viewBox="0 0 24 24"><path d="M6 8a6 6 0 0 1 12 0c0 7 3 7 3 9H3c0-2 3-2 3-9M10 21h4"/></svg>',
 settings:'<svg viewBox="0 0 24 24"><path d="M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12M20 18h0M16 4v4M10 10v4M18 16v4"/></svg>',
 trash:'<svg viewBox="0 0 24 24"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"/></svg>'
};
const NAMES = {deals:"Deals", add:"Track", alerts:"Alerts", settings:"Control"};
let S = null, tab = "deals", store = "all", q = "", onlyDrops = false, onlyStock = false;
let form = null, edit = 0, busy = false, linkText = "", progress = "", refPid = 0;
let adminSub = "general";

const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const rs = n => "₹" + Number(n || 0).toLocaleString("en-IN");
const byId = id => S.products.find(p => p.id === id);

function toast(msg, bad) {
  const t = $("toast"); t.textContent = msg; t.className = "toast show" + (bad ? " bad" : "");
  clearTimeout(t._h); t._h = setTimeout(() => t.className = "toast", 3400);
  if (tg && tg.HapticFeedback) tg.HapticFeedback.notificationOccurred(bad ? "error" : "success");
}
async function api(name, body) {
  const r = await fetch("/api/" + name, {method: body ? "POST" : "GET",
    headers: {"X-Init-Data": tg ? tg.initData : "", "Content-Type": "application/json"},
    body: body ? JSON.stringify(body) : undefined});
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || "Server error");
  return d;
}
async function load() { S = await api("data"); render(); }
async function act(name, body, msg) {
  try { await api(name, body); await load(); if (msg) toast(msg); return true; }
  catch (e) { toast(e.message, true); return false; }
}

function pic(p) { return p.img ? `<img class="pic" src="${esc(p.img)}" alt="" loading="lazy">` : `<div class="pic">${ICON.deals}</div>`; }
function head(p) {
  const inSz = (p.sizes || []).filter(s => s.in).map(s => s.size);
  const szTxt = inSz.length ? `<span class="tag cy">📏 ${esc(inSz.slice(0,5).join(", "))}${inSz.length > 5 ? " +" + (inSz.length - 5) : ""}</span>` : "";
  const colTxt = p.color ? `<span class="tag">🎨 ${esc(p.color)}${p.colors > 1 ? " (+" + (p.colors - 1) + ")" : ""}</span>` : "";
  return `<div class="row">${pic(p)}<div class="grow">
    <div class="meta">${esc(p.store)} &middot; ${esc(p.brand)}</div><div class="name">${esc(p.title)}</div>
    <div class="price"><b>${rs(p.price)}</b>${p.mrp > p.price ? `<s>${rs(p.mrp)}</s>` : ""}${p.off ? `<span class="off">${p.off}% OFF</span>` : ""}</div>
    <div class="price">
      ${p.oos ? '<span class="tag bad">🔴 Sold Out</span>' : '<span class="tag ok">🟢 In Stock</span>'}
      ${p.hike ? '<span class="tag warn">⚠️ Pre-Sale Hike</span>' : (!p.oos && p.low && p.price <= p.low ? '<span class="tag warn">🏆 All-Time Low</span>' : "")}
      ${p.coupon ? `<span class="tag ok">🎟️ ${esc(p.coupon)} · ${rs(p.pay)}</span>` : ""}
      ${szTxt}${colTxt}
    </div></div></div>`;
}
function empty(text) { return `<div class="empty">${text}<button class="btn main" data-go="add">➕ Track Product</button></div>`; }

function dealCards() {
  const list = S.products.filter(p => {
    if (!S.watched.includes(p.id)) return false;
    if (store !== "all" && p.store !== store) return false;
    if (onlyStock && p.oos) return false;
    if (onlyDrops && !((!p.oos && p.low && p.price <= p.low) || (!p.oos && p.off >= 50))) return false;
    if (q && !(p.brand + " " + p.title).toLowerCase().includes(q.toLowerCase())) return false;
    return true;
  });
  return list.map(p => `<div class="card">${head(p)}<div class="acts">
    ${p.hist ? `<a class="btn" href="${esc(p.hist)}">📈 History</a>` : ""}
    <button class="btn" data-ref="${p.id}" ${refPid === p.id ? "disabled" : ""}>${refPid === p.id ? "⏳..." : "🔄 Live"}</button>
    <button class="btn main" data-set="${p.id}">🔔 Alert</button>
    <button class="btn buy" data-buy="${p.id}">🛒 Buy</button>
    <button class="btn del" data-remove="${p.id}" aria-label="Remove">${ICON.trash}</button>
  </div></div>`).join("") || empty("Koi matching product nahi mila.");
}

function deals() {
  const stores = ["all", ...new Set(S.products.map(p => p.store))];
  const inStock = S.products.filter(p => S.watched.includes(p.id) && !p.oos).length;
  return `<div class="stats">
      <div class="stat"><b>${S.watched.length}</b><span>📦 Tracking</span></div>
      <div class="stat"><b style="color:var(--ok)">${inStock}</b><span>🟢 In Stock</span></div>
      <div class="stat"><b style="color:var(--cyan)">${S.alerts.filter(a => a.active).length}</b><span>🔔 Alerts</span></div>
    </div>
    <input id="q" type="search" placeholder="🔍 Search brand or product..." value="${esc(q)}">
    <div class="chips">
      ${stores.map(s => `<button class="chip ${s === store ? "on" : ""}" data-store="${esc(s)}">${esc(s)}</button>`).join("")}
      <button class="chip ${onlyDrops ? "on" : ""}" id="chDrops">🔥 Drops / ATL</button>
      <button class="chip ${onlyStock ? "on" : ""}" id="chStock">🟢 In Stock</button>
    </div>
    <div id="cards">${dealCards()}</div>`;
}

function chips(kind, options, value) {
  return `<div class="chips">${options.map(([v, label, out]) =>
    `<button class="chip ${String(v) === String(value) ? "on" : ""} ${out ? "out" : ""}" data-pick="${kind}" data-v="${esc(v)}">${esc(label)}</button>`).join("")}</div>`;
}
function fields(p) {
  const sizes = [["ALL", "Any size"], ...p.sizes.map(s => [s.size, s.size, !s.in])];
  return `<label>Target price (khali = any drop / restock)</label>
    <input id="target" type="number" inputmode="numeric" min="0" placeholder="e.g. ${Math.round(p.price * .9)}" value="${esc(form.target)}">
    <label>Size</label>${chips("size", sizes, form.size)}
    <label>Check every</label>${chips("mins", [[5, "5 min"], [15, "15 min"], [30, "30 min"], [60, "1 hour"]], form.mins)}`;
}
function add() {
  const p = form && byId(form.pid);
  if (p) return `<h2>${edit ? "✏️ Edit Alert" : "🔔 Set Alert"}</h2><div class="card">${head(p)}</div>${fields(p)}
    <button class="btn main big" id="save">${edit ? "💾 Save Changes" : "🚀 Start Alert"}</button>
    <button class="btn big" data-go="${edit ? "alerts" : "deals"}">Cancel</button>`;
  return `<h2>➕ Track Product(s)</h2>
    <div class="card">
      <div class="sub" style="margin-bottom:8px">Ajio · Myntra · Flipkart · Amazon — single ya ek saath 25 links paste karo.</div>
      <textarea id="links" placeholder="Paste product link(s) here...">${esc(linkText)}</textarea>
      <button class="btn main big" id="fetch" ${busy ? "disabled" : ""}>${busy ? esc(progress) : "⚡ Fetch Live Price"}</button>
    </div>
    ${busy ? '<div class="card skel"></div>' : ""}`;
}

function alerts() {
  const bulkBar = S.alerts.length ? `<div class="acts" style="margin:0 0 12px">
    <button class="btn sm" data-bulk="pause">⏸️ Pause All</button>
    <button class="btn main sm" data-bulk="resume">▶️ Resume All</button>
  </div>` : "";
  return `<h2>🔔 My Alerts (${S.alerts.length})</h2>${bulkBar}` + (S.alerts.map(a => {
    const p = byId(a.pid); if (!p) return "";
    return `<div class="card">${head(p)}<div class="price" style="margin-top:8px">
      <span class="tag ${a.active ? (a.snoozed ? "warn" : "ok") : "bad"}">${a.snoozed ? "🔕 Snoozed" : (a.active ? "✅ Active" : "⏸️ Paused")}</span>
      <span class="tag">${a.target ? "🎯 ≤ " + rs(a.target) : "⚡ Any Drop"}</span>
      <span class="tag">📏 ${esc(a.size)}</span><span class="tag">⏱️ ${a.mins}m</span></div>
      <div class="acts">
        <button class="btn sm" data-edit="${a.id}">✏️ Edit</button>
        <button class="btn sm" data-toggle="${a.id}">${a.active ? "⏸️ Pause" : "▶️ Resume"}</button>
        <button class="btn sm" data-snooze="${a.id}">${a.snoozed ? "🔔 Wake" : "🔕 6h"}</button>
        <button class="btn del sm" data-delete="${a.id}" aria-label="Delete">${ICON.trash}</button>
      </div></div>`;
  }).join("") || empty("Koi alert set nahi hai."));
}

function settings() {
  let out = `<h2>⚙️ Control Center</h2>
    <div class="card row" style="align-items:center">
      <div class="grow"><b>📱 Web View Button</b><div class="sub">ON: /start pe "Open DMRX App" dikhega. OFF: sirf bot buttons.</div></div>
      <button class="sw ${S.webview ? "on" : ""}" id="mode"></button>
    </div>
    <div class="card row" style="align-items:center">
      <div class="grow"><b>🌓 Dark Mode</b><div class="sub">Editorial Paper Light / Ink Dark switch karo</div></div>
      <button class="sw ${isDark() ? "on" : ""}" id="darkSw"></button>
    </div>`;
  if (!S.is_admin) {
    const cr = S.credits || {used: 0, limit: 0};
    out += `<div class="card"><b>⚡ Daily Credits</b><div class="sub">${cr.limit ? cr.used + " / " + cr.limit + " used today" : "Unlimited"}</div></div>`;
    return out;
  }
  const A = S.admin || {};
  out += `<div class="chips">
    <button class="chip ${adminSub==="general"?"on":""}" data-asub="general">⚙️ Bot</button>
    <button class="chip ${adminSub==="keys"?"on":""}" data-asub="keys">🔑 Keys (${(A.keys||[]).length})</button>
    <button class="chip ${adminSub==="users"?"on":""}" data-asub="users">👥 Users (${(A.users||[]).length})</button>
    <button class="chip ${adminSub==="logs"?"on":""}" data-asub="logs">📜 Logs</button>
  </div>`;

  if (adminSub === "general") {
    out += `
    <div class="card row" style="align-items:center">
      <div class="grow"><b>🌙 Quiet Hours (1–7 AM IST)</b><div class="sub">Raat 1–7 AM auto-checks pause rahenge</div></div>
      <button class="sw ${A.quiet ? "on" : ""}" data-atog="quiet"></button>
    </div>
    <div class="card row" style="align-items:center">
      <div class="grow"><b>💰 Affiliate Links</b><div class="sub">Outbound store links me affiliate tag auto-add hoga</div></div>
      <button class="sw ${A.aff ? "on" : ""}" data-atog="aff"></button>
    </div>
    <div class="card row" style="align-items:center">
      <div class="grow"><b>📢 Loot Channel Auto-Post</b><div class="sub">≥60% OFF / ATL deals channel me auto-post honge</div></div>
      <button class="sw ${A.loot ? "on" : ""}" data-atog="loot"></button>
    </div>
    <div class="card">
      <b>⏱️ Default Check Interval (${A.interval || 5} min)</b>
      <div class="chips">${[1,5,10,15,30].map(m => `<button class="chip ${A.interval===m?"on":""}" data-aint="${m}">${m} min</button>`).join("")}</div>
    </div>
    <div class="card">
      <b>🌐 Proxy Pool (${A.proxies_count || 0} saved)</b>
      <textarea id="pxIn" style="min-height:66px;margin-top:8px" placeholder="http://user:pass@ip:port (1 per line)"></textarea>
      <div class="acts">
        <button class="btn main sm" id="pxAdd">➕ Add Proxies</button>
        <button class="btn del sm" style="flex:0.6" id="pxClr">Clear</button>
      </div>
    </div>`;
  } else if (adminSub === "keys") {
    const kRows = (A.keys || []).map(k => `<div class="card-in row" style="align-items:center">
      <div class="grow"><b>#${k.idx+1} <code>${esc(k.masked)}</code></b>
      <div class="sub">${k.rem != null ? k.rem.toLocaleString("en-IN") + " left" : "Live"} ${k.exp ? "· Exp " + esc(k.exp) : ""}</div></div>
      <button class="btn del sm" data-kdel="${k.idx}">${ICON.trash}</button>
    </div>`).join("") || '<div class="sub">No ScraperAPI keys added yet.</div>';
    out += `<div class="card"><b>🔑 ScraperAPI Key Pool</b>${kRows}
      <textarea id="keyIn" style="min-height:66px;margin-top:10px" placeholder="Paste ScraperAPI key(s)..."></textarea>
      <button class="btn main big" id="keyAdd">➕ Add Key(s)</button>
    </div>`;
  } else if (adminSub === "users") {
    const uRows = (A.users || []).map(u => `<div class="card">
      <div class="row" style="align-items:center">
        <div class="grow"><b>${esc(u.name)}</b> ${u.uname ? `<span class="sub">@${esc(u.uname)}</span>` : ""}
        <div class="sub">ID ${u.cid} · ${u.cr_today}/${u.lim || "∞"} today · ${u.cr_total} total</div></div>
        <span class="tag ${u.status==="allowed"?"ok":(u.status==="pending"?"warn":"bad")}">${esc(u.status)}</span>
      </div>
      <div class="acts">
        ${u.status !== "allowed" ? `<button class="btn buy sm" data-ust="allowed" data-ucid="${u.cid}">✅ Allow</button>` : ""}
        ${u.status !== "blocked" ? `<button class="btn del sm" style="flex:1" data-ust="blocked" data-ucid="${u.cid}">⛔ Block</button>` : ""}
        <button class="btn ${u.lim===50?"main":""} sm" data-ulim="50" data-ucid="${u.cid}">50/d</button>
        <button class="btn ${u.lim===250?"main":""} sm" data-ulim="250" data-ucid="${u.cid}">250/d</button>
        <button class="btn ${!u.lim?"main":""} sm" data-ulim="0" data-ucid="${u.cid}">∞</button>
      </div>
    </div>`).join("") || '<div class="empty">No users yet.</div>';
    out += uRows;
  } else if (adminSub === "logs") {
    const lRows = (A.logs || []).map(l => `<div class="log-row">
      <span class="tag ${l.st==="ERR"?"bad":(l.st==="ALERT"?"warn":"ok")}">${esc(l.ev)}</span>
      <span class="sub" style="margin-left:6px">${esc(l.t)}</span>
      <div style="margin-top:3px;font-weight:600">${esc(l.title || l.det)}</div>
      ${l.title ? `<div class="sub">${esc(l.det)}</div>` : ""}
    </div>`).join("") || '<div class="sub">No logs yet.</div>';
    out += `<div class="card">
      <div class="row" style="align-items:center;margin-bottom:8px">
        <b class="grow">📜 Recent Activity</b>
        <button class="btn main sm" style="flex:0 0 auto;padding:0 11px" id="dlLogs">📥 Copy .txt</button><button class="btn del sm" style="flex:0 0 auto;padding:0 10px" id="clrLogs">Clear</button>
      </div>
      ${lRows}
    </div>`;
  }
  return out;
}

function render() {
  if (!S) return;
  $("view").innerHTML = {deals, add, alerts, settings}[tab]();
  $("nav").innerHTML = Object.keys(NAMES).map(k => `<button class="${k === tab ? "on" : ""}" data-go="${k}">${ICON[k]}${NAMES[k]}</button>`).join("");
}
function go(t) { tab = t; if (!busy) { form = null; edit = 0; } render(); scrollTo(0, 0); }
function openForm(pid, a) {
  form = {pid, target: a && a.target ? a.target : "", size: a ? a.size : "ALL", mins: a ? a.mins : 5};
  edit = a ? a.id : 0; tab = "add"; render(); scrollTo(0, 0);
}
const ask = text => new Promise(res => {
  const box = $("cfmBox"), txt = $("cfmTxt"), yes = $("cfmYes"), no = $("cfmNo");
  if (!box) return res(true);
  txt.textContent = text;
  box.style.display = "flex";
  const done = v => { box.style.display = "none"; yes.onclick = null; no.onclick = null; res(v); };
  yes.onclick = () => done(true);
  no.onclick = () => done(false);
});

async function fetchLinks() {
  let links;
  try { links = (await api("links", {text: linkText})).links; } catch (e) { return toast(e.message, true); }
  if (!links.length) return toast("Valid store link nahi mila.", true);
  busy = true; let ok = 0, last = 0, error = "";
  for (let i = 0; i < links.length; i++) {
    progress = links.length > 1 ? `⚡ Fetching ${i + 1}/${links.length}...` : "⚡ Fetching live...";
    render();
    try {
      last = (await api("add", {text: links.length > 1 ? links[i] : linkText})).pid; ok++;
      if (links.length > 1) {
        await load();
        if (!S.alerts.some(a => a.pid === last)) await api("alert", {pid: last, target: 0, size: "ALL", mins: 5});
      }
    } catch (e) { error = e.message; }
  }
  busy = false;
  if (ok) linkText = "";
  try { await load(); } catch (e) { error = e.message; }
  if (!ok) return toast(error, true);
  if (links.length === 1) openForm(last);
  else { toast(`${ok}/${links.length} added + alert ON`, ok < links.length); go("alerts"); }
}

document.addEventListener("input", e => {
  if (e.target.id === "q") { q = e.target.value; $("cards").innerHTML = dealCards(); }
  if (e.target.id === "target") form.target = e.target.value;
  if (e.target.id === "links") linkText = e.target.value;
});
function isDark() { return document.documentElement.classList.contains("dark"); }
function applyTheme(dark) {
  document.documentElement.classList.toggle("dark", !!dark);
  try { localStorage.setItem("dmrx_theme", dark ? "dark" : "light"); } catch (e) {}
  const tb = $("themeBtn");
  if (tb) tb.textContent = dark ? "☀️ Light" : "🌙 Dark";
  if (tg) {
    const bg = dark ? "#0e0e0d" : "#faf9f5";
    try { tg.setHeaderColor(bg); tg.setBackgroundColor(bg); } catch (e) {}
  }
}
(function initTheme(){
  let saved = "light";
  try { saved = localStorage.getItem("dmrx_theme") || "light"; } catch (e) {}
  applyTheme(saved === "dark");
})();

document.addEventListener("click", async e => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.id === "themeBtn" || b.id === "darkSw") { applyTheme(!isDark()); if (S) render(); return; }
  if (!S) return;
  const d = b.dataset;
  if (d.go) return go(d.go);
  if (d.store) { store = d.store; return render(); }
  if (b.id === "chDrops") { onlyDrops = !onlyDrops; return render(); }
  if (b.id === "chStock") { onlyStock = !onlyStock; return render(); }
  if (d.asub) { adminSub = d.asub; return render(); }
  if (d.pick) { form[d.pick] = d.v; return render(); }
  if (d.set) return openForm(Number(d.set));
  if (d.buy) { const p = byId(Number(d.buy)); if (!p || !p.buy) return; try { if (tg && tg.openLink) return tg.openLink(p.buy); } catch (err) {} window.open(p.buy, "_blank", "noopener"); return; }
  if (d.ref) {
    refPid = Number(d.ref); render();
    const t0 = performance.now();
    const ok = await act("product/refresh", {pid: refPid});
    const sec = ((performance.now() - t0) / 1000).toFixed(1);
    refPid = 0; render();
    if (ok) toast(`⚡ Live price updated in ${sec}s!`);
    return;
  }
  if (d.edit) { const a = S.alerts.find(x => x.id === Number(d.edit)); return openForm(a.pid, a); }
  if (d.toggle) { const a = S.alerts.find(x => x.id === Number(d.toggle)); return act("alert/update", {id: a.id, active: !a.active}, a.active ? "Alert paused" : "Alert resumed"); }
  if (d.snooze) { const a = S.alerts.find(x => x.id === Number(d.snooze)); return act("alert/snooze", {id: a.id, hours: a.snoozed ? 0 : 6}, a.snoozed ? "Alert active again" : "Snoozed for 6h"); }
  if (d.bulk) return act("alert/bulk", {op: d.bulk}, d.bulk === "pause" ? "All alerts paused" : "All alerts resumed");
  if (d.delete) { if (await ask("Ye alert delete karein?")) act("alert/delete", {id: Number(d.delete)}, "Alert deleted"); return; }
  if (d.remove) { if (await ask("Product aur uske alerts hata dein?")) act("product/remove", {pid: Number(d.remove)}, "Removed"); return; }
  if (b.id === "mode") return act("mode", {on: !S.webview}, S.webview ? "Web View OFF" : "Web View ON");
  if (b.id === "fetch") return fetchLinks();
  if (b.id === "save") {
    b.disabled = true;
    const body = {target: Number(form.target || 0), size: form.size, mins: Number(form.mins)};
    const ok = await act(edit ? "alert/update" : "alert", edit ? {id: edit, ...body} : {pid: form.pid, ...body}, edit ? "Alert updated" : "Alert started");
    if (ok) go("alerts"); else b.disabled = false;
  }
  if (d.atog) return act("admin/toggle", {key: d.atog}, "Setting updated");
  if (d.aint) return act("admin/interval", {mins: Number(d.aint)}, "Check speed updated");
  if (b.id === "keyAdd") {
    const val = ($("keyIn") && $("keyIn").value || "").trim();
    if (!val) return toast("Key paste karo pehle", true);
    return act("admin/keys/add", {keys: val}, "API key(s) added");
  }
  if (d.kdel !== undefined) { if (await ask("Ye API key delete karein?")) act("admin/keys/remove", {idx: Number(d.kdel)}, "Key deleted"); return; }
  if (b.id === "pxAdd") {
    const val = ($("pxIn") && $("pxIn").value || "").trim();
    if (!val) return toast("Proxy paste karo pehle", true);
    return act("admin/proxies/add", {proxies: val}, "Proxies added");
  }
  if (b.id === "pxClr") { if (await ask("Saare proxies clear karein?")) act("admin/proxies/clear", {}, "Proxies cleared"); return; }
  if (d.ust) return act("admin/user", {cid: Number(d.ucid), status: d.ust}, "User " + d.ust);
  if (d.ulim !== undefined) return act("admin/user/limit", {cid: Number(d.ucid), limit: Number(d.ulim)}, "Daily limit updated");
  if (b.id === "clrLogs") { if (await ask("Saare logs clear karein?")) act("admin/logs/clear", {}, "Logs cleared"); return; }
  if (b.id === "dlLogs") {
    try {
      const res = await api("logs");
      const txt = String(res.text || "");
      let copied = false;
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(txt);
          copied = true;
        }
      } catch (ce) {}
      if (!copied) {
        const ta = document.createElement("textarea");
        ta.value = txt; ta.style.position = "fixed"; ta.style.opacity = "0";
        document.body.appendChild(ta); ta.focus(); ta.select();
        try { document.execCommand("copy"); copied = true; } catch (ce2) {}
        document.body.removeChild(ta);
      }
      toast(copied ? "Logs copied to clipboard!" : "Logs fetched (copy blocked by browser)", !copied);
    } catch (err) { toast(err.message, true); }
  }
});

if (tg) { tg.ready(); tg.expand(); try { applyTheme(isDark()); tg.BackButton.hide(); } catch (e) {} }
render();
load().catch(e => { $("live").hidden = true; $("view").innerHTML = `<div class="empty">${esc(e.message)}</div>`; });
</script></body></html>"""
