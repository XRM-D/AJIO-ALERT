"""DMRX ALERT — Full Telegram Mini App (Deals, Add, Alerts, Settings).

bot.py calls setup() once with its own helpers, so this file never imports bot.py.
Every API call is verified with Telegram initData HMAC-SHA256; chat_id comes only from that.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import threading
import time
from urllib.parse import parse_qsl

from database import (
    Alert,
    BotSetting,
    BotUser,
    Product,
    SessionLocal,
    UserWatch,
    add_activity_log,
    check_user_credit_limit,
    set_setting,
)
from multi_scraper import extract_all_supported_urls, extract_share_title_hint

logger = logging.getLogger(__name__)

_CTX: dict = {}
_ADD_SEM = threading.BoundedSemaphore(3)
_BUSY: set = set()
_BUSY_LOCK = threading.Lock()
MAX_BODY = 8192
MAX_AGE = 86400


def setup(**ctx):
    """ctx: token, is_admin, scrape, ist_today, hist_url, wrap_url, loop"""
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


def _require_allowed(db, chat_id: int) -> None:
    if _CTX["is_admin"](chat_id):
        return
    user = db.query(BotUser).filter(BotUser.chat_id == chat_id).first()
    if not user or user.status != "allowed":
        raise ApiError("Access abhi approve nahi hua. Bot me /start bhejo.", 403)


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
    return {
        "id": p.id,
        "store": (p.platform or "ajio").lower(),
        "brand": p.brand or "",
        "title": p.title or "Product",
        "img": p.image_url if (p.image_url or "").startswith("http") else "",
        "price": price,
        "mrp": int(p.mrp or 0),
        "off": int(p.discount_pct or 0),
        "pay": pay,
        "coupon": p.best_coupon_code or "",
        "low": int(p.all_time_low or 0),
        "oos": oos,
        "sizes": sizes,
        "hist": h_u,
        "buy": buy_url(p.url, p.platform or "ajio"),
    }


def _alert(a):
    return {
        "id": a.id,
        "pid": a.product_id,
        "target": int(a.target_price or 0),
        "size": a.target_size or "ALL",
        "mins": int(a.check_interval_min or 5),
        "active": bool(a.is_active),
    }


# ---------- actions ----------
def _data(db, chat_id: int) -> dict:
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
    return {
        "products": [_product(p, _CTX["hist_url"], lambda u, pl: _CTX["wrap_url"](u, pl, db)) for p in rows],
        "watched": list(known),
        "alerts": [_alert(a) for a in alerts],
        "webview": is_webview_on(db, chat_id),
    }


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


async def _scrape(url: str, chat_id: int, hint: str) -> int:
    db = SessionLocal()
    try:
        allowed, used, limit = check_user_credit_limit(db, chat_id, _CTX["is_admin"](chat_id), _CTX["ist_today"]())
        if not allowed:
            raise ApiError(f"Aaj ki credit limit khatam ({used}/{limit}).", 429)
        p = await _CTX["scrape"](db, url, chat_id=chat_id, trigger="TRACK", title_hint=hint)
        return p.id
    finally:
        db.close()


def _add(chat_id: int, body: dict) -> dict:
    text = str(body.get("text") or "")[:2000]
    urls = extract_all_supported_urls(text)
    if not urls:
        raise ApiError("Valid Ajio / Myntra / Flipkart / Amazon link nahi mila.")
    loop = _CTX.get("loop")
    if loop is None:
        raise ApiError("Bot abhi start ho raha hai, 10 sec baad try karo.", 503)
    with _BUSY_LOCK:
        if chat_id in _BUSY:
            raise ApiError("Pehla link abhi fetch ho raha hai.", 429)
        _BUSY.add(chat_id)
    try:
        if not _ADD_SEM.acquire(timeout=5):
            raise ApiError("Server busy hai, thodi der me try karo.", 503)
        try:
            future = asyncio.run_coroutine_threadsafe(
                _scrape(urls[0], chat_id, extract_share_title_hint(text)), loop
            )
            try:
                return {"pid": future.result(timeout=100)}
            except ApiError:
                raise
            except Exception as exc:
                future.cancel()
                logger.warning("Mini App add failed: %s", exc)
                raise ApiError("Product fetch nahi ho paya. Link check karke dobara try karo.", 502)
        finally:
            _ADD_SEM.release()
    finally:
        with _BUSY_LOCK:
            _BUSY.discard(chat_id)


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
            _require_allowed(db, chat_id)
            if method == "GET" and name == "data":
                return 200, _data(db, chat_id)
            if method != "POST":
                raise ApiError("Not found", 404)
            if name == "links":
                return 200, {"links": extract_all_supported_urls(str(body.get("text") or "")[:8000])}
            if name == "add":
                db.close()
                return 200, _add(chat_id, body)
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
                    add_activity_log(
                        db,
                        event_type="ALERT_SAVE",
                        status="ALERT",
                        site_url=p.url,
                        product_title=f"{p.brand} - {p.title}"[:120],
                        details="Alert saved from Mini App",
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
            raise ApiError("Not found", 404)
        finally:
            db.close()
    except ApiError as exc:
        return exc.status, {"error": str(exc)}
    except Exception:
        logger.exception("Mini App API error: %s", name)
        return 500, {"error": "Kuch gadbad ho gayi."}


# ---------- UI ----------
APP_HTML = r"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,viewport-fit=cover">
<title>DMRX Alert</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{--bg:#0a0e14;--card:#121823;--card2:#1a2231;--line:#232d3f;--text:#eef2f8;--mute:#8b98ad;--acc:#4f8cff;--ok:#2fcb7e;--bad:#ff6b6b;--warn:#f5b041}
*{box-sizing:border-box;margin:0;padding:0;-webkit-tap-highlight-color:transparent}
body{background:var(--bg);color:var(--text);font:14px/1.45 -apple-system,BlinkMacSystemFont,Inter,Roboto,"Segoe UI",sans-serif;overflow-x:hidden}
.wrap{max-width:640px;margin:0 auto;padding:16px 14px calc(92px + env(safe-area-inset-bottom))}
header{display:flex;justify-content:space-between;align-items:center;margin-bottom:16px}
.brand{display:flex;gap:10px;align-items:center;font-weight:800;font-size:16px}
.logo{width:32px;height:32px;border-radius:10px;background:linear-gradient(135deg,#4f8cff,#7c5cff);display:grid;place-items:center}
.sub{color:var(--mute);font-size:12px;font-weight:500}
h2{font-size:20px;margin-bottom:12px;letter-spacing:-.01em}
svg{width:20px;height:20px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:12px}
.stat,.card{background:var(--card);border:1px solid var(--line);border-radius:16px}
.stat{padding:12px}.stat b{font-size:22px;display:block}.stat span{color:var(--mute);font-size:11px}
.card{padding:12px;margin-bottom:10px}
input,textarea{width:100%;background:var(--card);border:1px solid var(--line);color:var(--text);border-radius:12px;padding:13px;font:inherit;font-size:16px;outline:none}
input:focus,textarea:focus{border-color:var(--acc)}
textarea{resize:vertical;min-height:96px}
.chips{display:flex;gap:8px;overflow-x:auto;padding:10px 0;scrollbar-width:none}
.chips::-webkit-scrollbar{display:none}
.chip{flex:none;background:var(--card);border:1px solid var(--line);color:var(--mute);border-radius:99px;padding:8px 14px;font-family:inherit;font-weight:600;font-size:12px;cursor:pointer;text-transform:capitalize}
.chip.on{background:var(--acc);border-color:var(--acc);color:#fff}
.chip.out{text-decoration:line-through;opacity:.6}
.chip.out.on{opacity:1}
.row{display:flex;gap:12px}.grow{flex:1;min-width:0}
.pic{width:84px;height:104px;border-radius:12px;background:var(--card2);object-fit:cover;flex:none;display:grid;place-items:center;color:var(--mute)}
.meta{font-size:11px;color:var(--mute);text-transform:uppercase;letter-spacing:.04em;font-weight:700}
.name{font-weight:600;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.price{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;margin-top:6px}
.price b{font-size:19px}.price s{color:var(--mute);font-size:12px}
.off{color:var(--ok);font-weight:700;font-size:12px}
.tag{font-size:11px;font-weight:700;border-radius:6px;padding:2px 7px;background:var(--card2);color:var(--mute)}
.tag.ok{background:#2fcb7e22;color:var(--ok)}.tag.bad{background:#ff6b6b22;color:var(--bad)}.tag.warn{background:#f5b04122;color:var(--warn)}
.acts{display:flex;gap:8px;margin-top:12px}
.btn{flex:1;min-height:42px;border:1px solid var(--line);background:var(--card2);color:var(--text);border-radius:12px;font-family:inherit;font-weight:700;font-size:13px;cursor:pointer;display:flex;align-items:center;justify-content:center;gap:6px;text-decoration:none}
.btn.main{background:var(--acc);border-color:var(--acc);color:#fff}
.btn.del{color:var(--bad);flex:0 0 46px}
.btn:disabled{opacity:.55}
.big{width:100%;min-height:50px;font-size:15px;margin-top:14px}
label{display:block;color:var(--mute);font-size:12px;font-weight:700;margin:14px 0 6px}
.empty{text-align:center;color:var(--mute);padding:48px 16px}
.empty .btn{margin:16px auto 0;max-width:200px}
nav{position:fixed;left:0;right:0;bottom:0;display:grid;grid-template-columns:repeat(4,1fr);background:#0f1520f2;backdrop-filter:blur(12px);border-top:1px solid var(--line);padding:6px 6px calc(6px + env(safe-area-inset-bottom));z-index:5}
nav button{background:none;border:0;color:var(--mute);font-family:inherit;font-weight:600;font-size:11px;display:flex;flex-direction:column;align-items:center;gap:3px;padding:7px;cursor:pointer;border-radius:12px}
nav button.on{color:var(--acc);background:#4f8cff1a}
.sw{width:50px;height:30px;border-radius:99px;background:var(--line);border:0;position:relative;cursor:pointer;flex:none}
.sw:after{content:"";position:absolute;width:24px;height:24px;border-radius:50%;background:#fff;top:3px;left:3px;transition:.2s}
.sw.on{background:var(--ok)}.sw.on:after{left:23px}
.toast{position:fixed;left:14px;right:14px;bottom:88px;max-width:612px;margin:auto;background:var(--card2);border:1px solid var(--line);border-radius:12px;padding:12px 14px;font-weight:600;z-index:9;display:none}
.toast.show{display:block}.toast.bad{border-color:var(--bad)}
.skel{height:130px;animation:p 1.2s infinite alternate}@keyframes p{to{opacity:.45}}
</style></head><body>
<div class="wrap">
<header><div class="brand"><div class="logo"><svg><path d="M6 8a6 6 0 0 1 12 0c0 7 3 7 3 9H3c0-2 3-2 3-9M10 21h4"/></svg></div><div>DMRX Alert<div class="sub">Price &amp; stock tracker</div></div></div><span class="tag ok" id="live">Live</span></header>
<main id="view"><div class="card skel"></div><div class="card skel"></div></main>
</div>
<div class="toast" id="toast"></div>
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
const NAMES = {deals:"Deals", add:"Add", alerts:"Alerts", settings:"Settings"};
let S = null, tab = "deals", store = "all", q = "", form = null, edit = 0, busy = false, linkText = "", progress = "";

const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const rs = n => "₹" + Number(n).toLocaleString("en-IN");
const byId = id => S.products.find(p => p.id === id);

function toast(msg, bad) {
  const t = $("toast"); t.textContent = msg; t.className = "toast show" + (bad ? " bad" : "");
  clearTimeout(t._h); t._h = setTimeout(() => t.className = "toast", 3500);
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
  return `<div class="row">${pic(p)}<div class="grow">
    <div class="meta">${esc(p.store)} &middot; ${esc(p.brand)}</div><div class="name">${esc(p.title)}</div>
    <div class="price"><b>${rs(p.price)}</b>${p.mrp > p.price ? `<s>${rs(p.mrp)}</s>` : ""}${p.off ? `<span class="off">${p.off}% off</span>` : ""}</div>
    <div class="price">${p.oos ? '<span class="tag bad">Sold out</span>' : '<span class="tag ok">In stock</span>'}
    ${!p.oos && p.low && p.price <= p.low ? '<span class="tag warn">Lowest ever</span>' : ""}
    ${p.coupon ? `<span class="tag">${esc(p.coupon)} &middot; pay ${rs(p.pay)}</span>` : ""}</div></div></div>`;
}
function empty(text) { return `<div class="empty">${text}<button class="btn main" data-go="add">Add product</button></div>`; }

function dealCards() {
  const list = S.products.filter(p => S.watched.includes(p.id) && (store === "all" || p.store === store)
    && (p.brand + " " + p.title).toLowerCase().includes(q.toLowerCase()));
  return list.map(p => `<div class="card">${head(p)}<div class="acts">
    ${p.hist ? `<a class="btn" href="${esc(p.hist)}">History</a>` : ""}
    <button class="btn" data-buy="${p.id}">Buy</button>
    <button class="btn main" data-set="${p.id}">Set alert</button>
    <button class="btn del" data-remove="${p.id}" aria-label="Remove">${ICON.trash}</button></div></div>`).join("")
    || empty("Abhi koi product nahi hai.");
}
function deals() {
  const stores = ["all", ...new Set(S.products.map(p => p.store))];
  const inStock = S.products.filter(p => S.watched.includes(p.id) && !p.oos).length;
  return `<div class="stats"><div class="stat"><b>${S.watched.length}</b><span>Tracking</span></div>
    <div class="stat"><b>${inStock}</b><span>In stock</span></div>
    <div class="stat"><b>${S.alerts.filter(a => a.active).length}</b><span>Active alerts</span></div></div>
    <input id="q" type="search" placeholder="Search brand or product" value="${esc(q)}">
    <div class="chips">${stores.map(s => `<button class="chip ${s === store ? "on" : ""}" data-store="${esc(s)}">${esc(s)}</button>`).join("")}</div>
    <div id="cards">${dealCards()}</div>`;
}

function chips(kind, options, value) {
  return `<div class="chips">${options.map(([v, label, out]) =>
    `<button class="chip ${String(v) === String(value) ? "on" : ""} ${out ? "out" : ""}" data-pick="${kind}" data-v="${esc(v)}">${esc(label)}</button>`).join("")}</div>`;
}
function fields(p) {
  const sizes = [["ALL", "Any size"], ...p.sizes.map(s => [s.size, s.size, !s.in])];
  return `<label>Target price (khali = any price / restock)</label>
    <input id="target" type="number" inputmode="numeric" min="0" placeholder="e.g. ${Math.round(p.price * .9)}" value="${esc(form.target)}">
    <label>Size</label>${chips("size", sizes, form.size)}
    <label>Check every</label>${chips("mins", [[5, "5 min"], [15, "15 min"], [30, "30 min"], [60, "1 hour"]], form.mins)}`;
}
function add() {
  const p = form && byId(form.pid);
  if (p) return `<h2>${edit ? "Edit alert" : "New alert"}</h2><div class="card">${head(p)}</div>${fields(p)}
    <button class="btn main big" id="save">${edit ? "Save changes" : "Start alert"}</button>
    <button class="btn big" data-go="${edit ? "alerts" : "deals"}">Cancel</button>`;
  return `<h2>Add product</h2><textarea id="links" placeholder="Ajio / Myntra / Flipkart / Amazon link paste karo&#10;Bulk: ek saath 25 tak">${esc(linkText)}</textarea>
    <button class="btn main big" id="fetch" ${busy ? "disabled" : ""}>${busy ? esc(progress) : "Fetch product"}</button>
    ${busy ? '<div class="card skel" style="margin-top:14px"></div>' : ""}`;
}
function alerts() {
  return `<h2>My alerts</h2>` + (S.alerts.map(a => {
    const p = byId(a.pid); if (!p) return "";
    return `<div class="card">${head(p)}<div class="price">
      <span class="tag ${a.active ? "ok" : "warn"}">${a.active ? "Active" : "Paused"}</span>
      <span class="tag">${a.target ? "Below " + rs(a.target) : "Any price"}</span>
      <span class="tag">Size ${esc(a.size)}</span><span class="tag">${a.mins} min</span></div>
      <div class="acts"><button class="btn" data-edit="${a.id}">Edit</button>
      <button class="btn" data-toggle="${a.id}">${a.active ? "Pause" : "Resume"}</button>
      <button class="btn del" data-delete="${a.id}" aria-label="Delete">${ICON.trash}</button></div></div>`;
  }).join("") || empty("Koi alert set nahi hai."));
}
function settings() {
  return `<h2>Settings</h2><div class="card row" style="align-items:center"><div class="grow"><b>Web View mode</b>
    <div class="sub">ON: bot me "Open DMRX App" button dikhega. OFF: button hat jayega. Bot dono me chalta rahega.</div></div>
    <button class="sw ${S.webview ? "on" : ""}" id="mode" aria-label="Web View mode"></button></div>
    <div class="card"><b>Notifications</b><div class="sub">Alert hamesha Telegram chat me aayega, dono mode me.</div></div>`;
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
const ask = text => new Promise(res => tg && tg.isVersionAtLeast("6.2") ? tg.showConfirm(text, res) : res(confirm(text)));

async function fetchLinks() {
  let links;
  try { links = (await api("links", {text: linkText})).links; } catch (e) { return toast(e.message, true); }
  if (!links.length) return toast("Valid store link nahi mila.", true);
  busy = true; let ok = 0, last = 0, error = "";
  for (let i = 0; i < links.length; i++) {
    progress = links.length > 1 ? `Fetching ${i + 1}/${links.length}...` : "Fetching...";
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
  else { toast(`${ok}/${links.length} added, alert on`, ok < links.length); go("alerts"); }
}

document.addEventListener("input", e => {
  if (e.target.id === "q") { q = e.target.value; $("cards").innerHTML = dealCards(); }
  if (e.target.id === "target") form.target = e.target.value;
  if (e.target.id === "links") linkText = e.target.value;
});
document.addEventListener("click", async e => {
  const b = e.target.closest("button"); if (!b || !S) return;
  const d = b.dataset;
  if (d.go) return go(d.go);
  if (d.store) { store = d.store; return render(); }
  if (d.pick) { form[d.pick] = d.v; return render(); }
  if (d.set) return openForm(Number(d.set));
  if (d.buy) { const u = byId(Number(d.buy)).buy; return tg && tg.openLink ? tg.openLink(u) : open(u, "_blank"); }
  if (d.edit) { const a = S.alerts.find(x => x.id === Number(d.edit)); return openForm(a.pid, a); }
  if (d.toggle) { const a = S.alerts.find(x => x.id === Number(d.toggle)); return act("alert/update", {id: a.id, active: !a.active}, a.active ? "Paused" : "Resumed"); }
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
});

if (tg) { tg.ready(); tg.expand(); try { tg.setHeaderColor("#0a0e14"); tg.setBackgroundColor("#0a0e14"); tg.BackButton.hide(); } catch (e) {} }
render();
load().catch(e => { $("live").hidden = true; $("view").innerHTML = `<div class="empty">${esc(e.message)}</div>`; });
</script></body></html>"""
