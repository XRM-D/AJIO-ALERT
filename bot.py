import asyncio
import csv
import html
import inspect
import io
import json
import logging
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

from database import (
    ActivityLog,
    Alert,
    add_activity_log,
    clear_activity_logs,
    PriceSnapshot,
    Product,
    SessionLocal,
    UserWatch,
    get_setting_int,
    get_setting_str,
    init_db,
    set_setting,
)
from scraper import (
    DEFAULT_DELIVERY_FEE,
    DEFAULT_FREE_DELIVERY_MIN,
    DEFAULT_PLATFORM_FEE,
    LAST_RAW_DEBUG,
    LAST_SHOT_META,
    _upgrade_ajio_image_hd,
    add_cookie_profile,
    calculate_final_bill,
    check_all_scraperapi_credits,
    clear_cookies,
    extract_ajio_sku,
    extract_all_ajio_urls,
    fetch_ajio_page_screenshot,
    fetch_ajio_product,
    is_product_out_of_stock,
    load_cookie_pool,
    mask_api_key,
    remove_cookie_profile,
    set_active_cookie_profile,
)

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("ajiopulse-bot")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_TELEGRAM_ID = int(os.getenv("ADMIN_TELEGRAM_ID", "0") or "0")
DEFAULT_CHECK_INTERVAL_MINUTES = int(os.getenv("CHECK_INTERVAL_MINUTES", "5"))
RETENTION_DAYS = int(os.getenv("RETENTION_DAYS", "730"))
MAX_API_KEYS = 25
IST = timezone(timedelta(hours=5, minutes=30))

# Interactive chat input states & runtime monitor telemetry
PENDING_INPUT: Dict[int, dict] = {}
SELECTED_COUPON: Dict[tuple, str] = {}
MONITOR_STATS: Dict[str, Any] = {
    "started_at": datetime.now(timezone.utc),
    "last_run_at": None,
    "last_checked": 0,
    "total_ok": 0,
    "total_err": 0,
    "last_error": "",
}

_BTN_HAS_NATIVE_STYLE = "style" in inspect.signature(InlineKeyboardButton.__init__).parameters


def styled_btn(
    text: str,
    callback_data: Optional[str] = None,
    url: Optional[str] = None,
    style: Optional[str] = None,
) -> InlineKeyboardButton:
    kwargs = {"text": text}
    if callback_data is not None:
        kwargs["callback_data"] = callback_data
    if url is not None:
        kwargs["url"] = url
    if style in ("primary", "success", "danger"):
        if _BTN_HAS_NATIVE_STYLE:
            kwargs["style"] = style
        else:
            kwargs["api_kwargs"] = {"style": style}
    return InlineKeyboardButton(**kwargs)


def _is_admin(chat_id: int) -> bool:
    return ADMIN_TELEGRAM_ID == 0 or chat_id == ADMIN_TELEGRAM_ID


def _migrate_legacy_platform_fee():
    """One-time upgrade: replaces legacy Rs 19 / Rs 99 defaults in bot_settings with Rs 23 / Rs 49."""
    db = SessionLocal()
    try:
        if get_setting_str(db, "fee_v23_migrated", "") != "1":
            if get_setting_str(db, "platform_fee", "") == "19":
                set_setting(db, "platform_fee", "23")
            if get_setting_str(db, "delivery_fee", "") == "99":
                set_setting(db, "delivery_fee", "49")
            set_setting(db, "fee_v23_migrated", "1")
    finally:
        db.close()


# ==================== MULTI-API KEY POOL HELPERS ====================
def _get_scraperapi_keys(db) -> List[str]:
    raw_list = get_setting_str(db, "scraperapi_keys_json", "")
    if raw_list:
        try:
            arr = json.loads(raw_list)
            if isinstance(arr, list):
                return [str(k).strip() for k in arr if str(k).strip()]
        except Exception:
            pass
    legacy = get_setting_str(db, "scraperapi_key", os.getenv("SCRAPERAPI_KEY", "")).strip()
    if legacy:
        parts = [p.strip() for p in re.split(r"[\s,;]+", legacy) if p.strip()]
        if parts:
            set_setting(db, "scraperapi_keys_json", json.dumps(parts[:MAX_API_KEYS]))
            return parts[:MAX_API_KEYS]
    return []


def _save_scraperapi_keys(db, keys: List[str]) -> List[str]:
    clean: List[str] = []
    seen = set()
    for k in keys:
        kk = (k or "").strip()
        if kk and kk not in seen:
            seen.add(kk)
            clean.append(kk)
    clean = clean[:MAX_API_KEYS]
    set_setting(db, "scraperapi_keys_json", json.dumps(clean))
    set_setting(db, "scraperapi_key", clean[0] if clean else "")
    return clean


def _add_scraperapi_keys(db, new_keys: List[str]) -> Tuple[List[str], int]:
    existing = _get_scraperapi_keys(db)
    before = len(existing)
    merged = _save_scraperapi_keys(db, existing + new_keys)
    return merged, max(0, len(merged) - before)


def _remove_scraperapi_key(db, idx: int) -> Optional[str]:
    keys = _get_scraperapi_keys(db)
    if 0 <= idx < len(keys):
        removed = keys.pop(idx)
        _save_scraperapi_keys(db, keys)
        return removed
    return None


def _clear_scraperapi_keys(db) -> None:
    _save_scraperapi_keys(db, [])


def _get_fee_config(db):
    return (
        get_setting_int(db, "delivery_fee", DEFAULT_DELIVERY_FEE),
        get_setting_int(db, "free_delivery_min", DEFAULT_FREE_DELIVERY_MIN),
        get_setting_int(db, "platform_fee", DEFAULT_PLATFORM_FEE),
    )


def _get_interval_minutes(db) -> int:
    return max(1, get_setting_int(db, "check_interval_minutes", DEFAULT_CHECK_INTERVAL_MINUTES))


def _time_ago(dt: Optional[datetime]) -> str:
    if not dt:
        return "Never"
    now = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    sec = max(0, int((now - dt).total_seconds()))
    if sec < 60:
        return f"{sec}s ago"
    mins = sec // 60
    if mins < 60:
        return f"{mins}m ago"
    hrs = mins // 60
    return f"{hrs}h {mins % 60}m ago"


# ==================== HEALTH SERVER (RENDER FREE TIER NON-SLEEP) ====================
class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status":"ok","service":"ajiopulse-telegram-bot"}')

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.getenv("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), _HealthHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    logger.info("Health server listening on port %s", port)


def start_monitor_ticker(app: Application) -> None:
    if not app.job_queue:
        return
    for job in app.job_queue.get_jobs_by_name("ajio_monitor"):
        job.schedule_removal()
    app.job_queue.run_repeating(
        run_scheduled_checks,
        interval=60,
        first=45,
        name="ajio_monitor",
    )
    logger.info("Started smart 1-min per-alert monitor ticker.")


async def _prewarm_screenshot_bg(url: str, sapi_keys: List[str]) -> None:
    try:
        if sapi_keys:
            await fetch_ajio_page_screenshot(url, scraperapi_keys=sapi_keys)
    except Exception:
        pass


# ==================== CORE SCRAPE & FORMATTERS ====================
async def upsert_and_scrape_product(db, url: str, chat_id: Optional[int] = None, trigger: str = "TRACK") -> Product:
    sapi_keys = _get_scraperapi_keys(db)
    try:
        scraped = await fetch_ajio_product(url, scraperapi_keys=sapi_keys)
    except Exception as exc:
        add_activity_log(
            db,
            event_type="ERROR",
            status="ERR",
            site_url=url,
            product_title=extract_ajio_sku(url),
            details=f"{trigger} failed: {str(exc)[:180]}",
            credits_used=0,
        )
        raise
    final_url = scraped.get("resolved_url") or url
    sku = scraped.get("sku") or extract_ajio_sku(final_url)
    now = datetime.now(timezone.utc)

    delivery_cfg, free_min_cfg, platform_cfg = _get_fee_config(db)
    eff_deliv = scraped["scraped_delivery_fee"] if scraped.get("scraped_delivery_fee") is not None else delivery_cfg
    eff_plat = scraped["scraped_platform_fee"] if scraped.get("scraped_platform_fee") is not None else platform_cfg
    price = scraped["current_price"]
    mrp = scraped["mrp"]
    sizes = scraped.get("sizes", [])
    coupons = scraped.get("coupons", [])

    bill = calculate_final_bill(
        selling_price=price,
        coupons=coupons,
        delivery_fee_cfg=eff_deliv,
        free_delivery_min=free_min_cfg,
        platform_fee_cfg=eff_plat,
    )

    prod = db.query(Product).filter(Product.sku == sku).first()
    if not prod:
        prod = Product(
            sku=sku,
            url=final_url,
            brand=scraped.get("brand", "Ajio"),
            title=scraped.get("title", f"Ajio {sku}"),
            image_url=scraped.get("image_url", ""),
            mrp=mrp,
            current_price=price,
            all_time_low=price,
            all_time_high=price,
            avg_price=price,
        )
        db.add(prod)
        db.flush()

    in_stock = [s["size"] for s in sizes if s.get("in_stock")]
    db.add(
        PriceSnapshot(
            product_id=prod.id,
            selling_price=price,
            mrp=mrp,
            final_payable=bill["final_payable"],
            best_coupon_code=bill["best_coupon_code"],
            in_stock_sizes=json.dumps(in_stock),
            recorded_at=now,
        )
    )
    db.flush()

    cutoff = now - timedelta(days=RETENTION_DAYS)
    db.query(PriceSnapshot).filter(
        PriceSnapshot.product_id == prod.id, PriceSnapshot.recorded_at < cutoff
    ).delete()

    snaps = db.query(PriceSnapshot).filter(PriceSnapshot.product_id == prod.id).all()
    prices = [s.selling_price for s in snaps if s.selling_price > 0] or [price]
    avg_p = int(round(sum(prices) / len(prices)))
    low_p = min(prices)
    high_p = max(prices)

    prod.url = final_url
    prod.brand = scraped.get("brand") or prod.brand
    prod.title = scraped.get("title") or prod.title
    prod.image_url = scraped.get("image_url") or prod.image_url
    prod.mrp = mrp
    prod.current_price = price
    prod.all_time_low = min(prod.all_time_low or low_p, low_p)
    prod.all_time_high = max(prod.all_time_high or high_p, high_p)
    prod.avg_price = avg_p
    prod.discount_pct = int(round(((mrp - price) / mrp) * 100)) if mrp > 0 else 0
    prod.coupons_json = json.dumps(coupons)
    prod.sizes_json = json.dumps(sizes)
    prod.delivery_fee = bill["delivery_fee"]
    prod.platform_fee = bill["platform_fee"]
    prod.final_payable = bill["final_payable"]
    prod.best_coupon_code = bill["best_coupon_code"]
    prod.best_coupon_savings = bill["best_coupon_savings"]
    prod.pre_sale_hike = price > int(avg_p * 1.12) and len(prices) >= 3
    prod.last_checked_at = now

    if chat_id is not None:
        exists_watch = (
            db.query(UserWatch)
            .filter(UserWatch.chat_id == chat_id, UserWatch.product_id == prod.id)
            .first()
        )
        if not exists_watch:
            db.add(UserWatch(chat_id=chat_id, product_id=prod.id))

    db.commit()
    db.refresh(prod)

    is_oos = is_product_out_of_stock(sizes)
    cr_used = int(scraped.get("credits_used") or 0)
    cr_rem = scraped.get("credits_remaining")
    cr_lim = scraped.get("credits_limit")
    visited = scraped.get("visited_url") or final_url
    method = scraped.get("fetch_method") or scraped.get("source") or "scraperapi"
    dur = scraped.get("duration_sec") or 0
    key_m = scraped.get("api_key_masked") or ""
    rem_txt = f" · Left: {cr_rem:,}/{cr_lim:,}" if (cr_rem is not None and cr_lim) else ""
    key_txt = f" · Key {key_m}{rem_txt}" if key_m else ""
    if is_oos:
        det = f"🚫 OOS (0 sizes) · {method} ({dur}s){key_txt}"
    else:
        cpn = f" · {bill['best_coupon_code']}" if bill.get("best_coupon_code") else ""
        det = f"Live ₹{price:,} · Bill ₹{bill['final_payable']:,}{cpn} · {method} ({dur}s){key_txt}"
    prod._last_log_meta = {
        "trigger": trigger,
        "status": "OOS" if is_oos else "OK",
        "visited_url": visited,
        "details": det,
        "credits_used": cr_used,
    }
    if trigger not in ("AUTO_CHECK", "CHECK_ALL"):
        add_activity_log(
            db,
            event_type=trigger,
            status="OOS" if is_oos else "OK",
            site_url=visited,
            product_title=f"{prod.brand} — {prod.title}"[:120],
            details=det,
            credits_used=cr_used,
        )
    return prod


def main_menu_text(chat_id: int) -> str:
    db = SessionLocal()
    try:
        watch_count = db.query(UserWatch).filter(UserWatch.chat_id == chat_id).count()
        alert_count = db.query(Alert).filter(Alert.chat_id == chat_id, Alert.is_active == True).count()
        interval = _get_interval_minutes(db)
        d_fee, free_min, p_fee = _get_fee_config(db)
        sapi_keys = _get_scraperapi_keys(db)
    finally:
        db.close()

    pool = load_cookie_pool()
    profs = pool.get("profiles") or []
    sapi_badge = f"🟢 {len(sapi_keys)} Key(s) Active" if sapi_keys else "🔴 Not Set"
    cookie_badge = f"🟢 {len(profs)} Account(s)" if profs else "⚪ Optional"

    return (
        "<b>⚡ AJIOPULSE PRO  ·  LIVE AJIO TRACKER</b>\n"
        f"<blockquote><b>"
        f"📦 Tracked: {watch_count}   |   🔔 Alerts: {alert_count}\n"
        f"🚀 ScraperAPI Pool: {sapi_badge}\n"
        f"🍪 Ajio Cookies: {cookie_badge}\n"
        f"⏱️ Default Speed: Every {interval}m\n"
        f"🧾 Charges: Delivery FREE (coupon / ≥₹{free_min}) · Platform ₹{p_fee}"
        f"</b></blockquote>\n"
        "<b>👇 Koi bhi Ajio App ya Web link paste karein (ek saath 25 links tak)!</b>"
    )


def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [styled_btn("📋 Watchlist", callback_data="menu:list", style="primary"),
             styled_btn("🔔 Manage Alerts", callback_data="menu:alerts", style="primary")],
            [styled_btn("⚡ Check All Live", callback_data="menu:checknow", style="success"),
             styled_btn("📡 Live Status", callback_data="menu:status", style="primary")],
            [styled_btn("📜 Bot Logs", callback_data="menu:logs", style="success"),
             styled_btn("⏱️ Speed", callback_data="menu:speed", style="primary")],
            [styled_btn("⚙️ Settings (APIs & Cookies)", callback_data="menu:settings", style="primary")],
            [styled_btn("📊 Export CSV", callback_data="menu:csv", style="primary"),
             styled_btn("📄 Export LaTeX", callback_data="menu:latex", style="primary")],
        ]
    )


def settings_menu_text() -> str:
    db = SessionLocal()
    try:
        sapi_keys = _get_scraperapi_keys(db)
        d_fee, free_min, p_fee = _get_fee_config(db)
        interval = _get_interval_minutes(db)
    finally:
        db.close()

    pool = load_cookie_pool()
    profs = pool.get("profiles") or []
    active_idx = pool.get("active", 0)
    active_ck = profs[active_idx]["name"] if (profs and 0 <= active_idx < len(profs)) else "None"

    return (
        "<b>⚙️ SETTINGS &amp; CONFIGURATION</b>\n"
        f"<blockquote><b>"
        f"🚀 ScraperAPI Pool: {len(sapi_keys)} / {MAX_API_KEYS} key(s) (Auto-Rotate)\n"
        f"🍪 Ajio Cookies: {len(profs)} account(s) · Active: <code>{html.escape(active_ck)}</code>\n"
        f"⏱️ Default Speed: Every {interval} min\n"
        f"🧾 Fees: Delivery ₹{d_fee} (FREE with coupon / ≥₹{free_min}) | Platform ₹{p_fee}"
        f"</b></blockquote>"
    )


def settings_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [styled_btn("🚀 Manage API Keys & Credits", callback_data="cfg:api_menu", style="success")],
            [styled_btn("🍪 Manage Ajio Cookies", callback_data="cfg:cookie_menu", style="primary")],
            [styled_btn("🚚 Set Fees", callback_data="cfg:fees", style="primary"),
             styled_btn("⏱️ Check Speed", callback_data="menu:speed", style="primary")],
            [styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")],
        ]
    )


async def _render_api_manager(db) -> Tuple[str, InlineKeyboardMarkup]:
    keys = _get_scraperapi_keys(db)
    rows = [
        [styled_btn("➕ Add API Key(s)", callback_data="cfg:api_add", style="success"),
         styled_btn("🔄 Refresh Credits", callback_data="cfg:api_menu", style="primary")],
    ]
    if not keys:
        text = (
            f"<b>🚀 SCRAPERAPI KEY POOL (0 / {MAX_API_KEYS})</b>\n"
            "<blockquote><b>Koi API key add nahi hai. Neeche ➕ Add API Key(s) dabakar 1 ya zyada keys add karein.</b></blockquote>"
        )
    else:
        details = await check_all_scraperapi_credits(keys)
        total_rem = sum(d["remaining"] for d in details if d["ok"])
        total_lim = sum(d["limit"] for d in details if d["ok"])
        lines = []
        del_btns = []
        for idx, d in enumerate(details):
            dot = "🟢" if (d["ok"] and d["remaining"] > 0) else "🔴"
            lines.append(f"<b>{dot} #{idx + 1} <code>{html.escape(d['masked'])}</code> — {html.escape(d['summary'])}</b>")
            del_btns.append(
                styled_btn(
                    f"🗑️ Del #{idx + 1} ({d['masked']})",
                    callback_data=f"cfg:api_del:{idx}",
                    style="danger",
                )
            )
        for i in range(0, len(del_btns), 2):
            rows.append(del_btns[i : i + 2])
        rows.append([styled_btn("🧹 Remove ALL Keys", callback_data="cfg:api_clear", style="danger")])
        text = (
            f"<b>🚀 SCRAPERAPI KEY POOL ({len(keys)} / {MAX_API_KEYS})</b>\n"
            f"<b>Auto-rotates across all keys &amp; skips exhausted keys automatically.</b>\n\n"
            f"<blockquote>" + "\n".join(lines) + "</blockquote>\n"
            f"<b>💳 Total Credits Left: {total_rem:,} / {total_lim:,}</b>"
        )
    rows.append([
        styled_btn("⬅️ Settings", callback_data="menu:settings", style="primary"),
        styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary"),
    ])
    return text, InlineKeyboardMarkup(rows)


def _render_cookie_manager() -> Tuple[str, InlineKeyboardMarkup]:
    pool = load_cookie_pool()
    profs = pool.get("profiles") or []
    active_idx = pool.get("active", 0)
    rows = [
        [styled_btn("➕ Add Cookies (.json file)", callback_data="cfg:cookie_add", style="success")],
    ]
    if not profs:
        text = (
            "<b>🍪 AJIO COOKIES MANAGER (0 Accounts)</b>\n"
            "<blockquote><b>Koi cookie account saved nahi hai. ➕ Add Cookies dabakar ya sidha <code>.json</code> file bhejkar add karein.</b></blockquote>"
        )
    else:
        lines = []
        for idx, prof in enumerate(profs):
            is_act = (idx == active_idx)
            badge = "✅ Active" if is_act else "⚪ Saved"
            name = str(prof.get("name") or f"Account #{idx + 1}")
            cnt = len(prof.get("cookies") or [])
            lines.append(f"<b>#{idx + 1} <code>{html.escape(name)}</code> ({cnt} cookies) — {badge}</b>")
            rows.append([
                styled_btn(
                    f"{'✅ Active' if is_act else '🔄 Use'} #{idx + 1}",
                    callback_data=f"cfg:ck_use:{idx}",
                    style="success" if is_act else "primary",
                ),
                styled_btn(
                    f"🗑️ Del #{idx + 1}",
                    callback_data=f"cfg:ck_del:{idx}",
                    style="danger",
                ),
            ])
        rows.append([styled_btn("🧹 Remove ALL Cookies", callback_data="cfg:ck_clear", style="danger")])
        text = (
            f"<b>🍪 AJIO COOKIES MANAGER ({len(profs)} Account(s))</b>\n\n"
            f"<blockquote>" + "\n".join(lines) + "</blockquote>\n"
            "<b>Nayi .json file chat mein bhejne par wo DB mein permanently save ho jayegi.</b>"
        )
    rows.append([
        styled_btn("⬅️ Settings", callback_data="menu:settings", style="primary"),
        styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary"),
    ])
    return text, InlineKeyboardMarkup(rows)


def _render_status_dashboard(chat_id: int) -> Tuple[str, InlineKeyboardMarkup]:
    db = SessionLocal()
    try:
        watches = db.query(UserWatch).filter(UserWatch.chat_id == chat_id).all()
        active_alerts = db.query(Alert).filter(Alert.chat_id == chat_id, Alert.is_active == True).count()
        prod_lines = []
        for w in watches[:10]:
            p = w.product
            if not p:
                continue
            sizes = json.loads(p.sizes_json or "[]")
            st = "🚫 OOS" if is_product_out_of_stock(sizes) else f"🟢 ₹{p.final_payable:,}"
            al = _get_user_alert(db, chat_id, p.id)
            al_s = f" · 🔔 {al.check_interval_min or 5}m" if al else ""
            prod_lines.append(
                f"<b>• {html.escape(p.brand)} ({st}{al_s}) — {_time_ago(p.last_checked_at)}</b>"
            )
    finally:
        db.close()

    last_run = _time_ago(MONITOR_STATS.get("last_run_at"))
    uptime = _time_ago(MONITOR_STATS.get("started_at"))
    ok_cnt = MONITOR_STATS.get("total_ok", 0)
    err_cnt = MONITOR_STATS.get("total_err", 0)
    body = "\n".join(prod_lines) if prod_lines else "<b>Koi product tracked nahi hai.</b>"
    err_note = f"\n<b>⚠️ Last Error: {html.escape(str(MONITOR_STATS['last_error'])[:100])}</b>" if MONITOR_STATS.get("last_error") else ""

    text = (
        "<b>📡 LIVE MONITOR STATUS</b>\n"
        f"<blockquote><b>"
        f"🟢 Bot Running: Since {uptime}\n"
        f"🔄 Last Auto-Check: {last_run}\n"
        f"✅ Checks OK: {ok_cnt}  |  ❌ Errors: {err_cnt}\n"
        f"🔔 Active Alerts: {active_alerts}"
        f"</b></blockquote>\n"
        f"<b>📦 TRACKED PRODUCTS TIMESTAMPS</b>\n"
        f"<blockquote>{body}</blockquote>"
        f"{err_note}"
    )
    kb = InlineKeyboardMarkup(
        [
            [styled_btn("⚡ Check All Live Now", callback_data="menu:checknow", style="success"),
             styled_btn("🔄 Refresh Status", callback_data="menu:status", style="primary")],
            [styled_btn("📜 Bot Activity Logs", callback_data="menu:logs", style="success"),
             styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")],
        ]
    )
    return text, kb




def _short_site_url(url: str) -> str:
    if not url:
        return "—"
    u = re.sub(r"^https?://(www\.)?", "", url.strip())
    return (u[:46] + "…") if len(u) > 47 else u


def _fmt_ist_time(dt: Optional[datetime]) -> str:
    if not dt:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ist_dt = dt.astimezone(IST)
    today_ist = datetime.now(IST).date()
    if ist_dt.date() == today_ist:
        return ist_dt.strftime("%I:%M:%S %p IST")
    return ist_dt.strftime("%d %b %I:%M %p IST")


def _render_logs_viewer(filter_mode: str = "all", page: int = 0) -> Tuple[str, InlineKeyboardMarkup]:
    per_page = 6
    page = max(0, int(page or 0))
    db = SessionLocal()
    try:
        now_ist = datetime.now(IST)
        start_today_utc = now_ist.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        all_rows = db.query(ActivityLog).order_by(ActivityLog.id.desc()).all()

        credits_today = 0
        credits_total = 0
        ok_cnt = 0
        alert_cnt = 0
        err_cnt = 0
        for r in all_rows:
            cr = int(r.credits_used or 0)
            credits_total += cr
            dt = r.created_at
            if dt:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if dt >= start_today_utc:
                    credits_today += cr
            if r.status == "ERR":
                err_cnt += 1
            elif r.event_type in ("ALERT_HIT", "ALERT_SAVE") or r.status == "ALERT":
                alert_cnt += 1
            elif r.status in ("OK", "OOS"):
                ok_cnt += 1

        latest_prod = db.query(Product).order_by(Product.last_checked_at.desc()).first()
        if latest_prod:
            lp_sizes = json.loads(latest_prod.sizes_json or "[]")
            lp_st = "🚫 OOS" if is_product_out_of_stock(lp_sizes) else f"🟢 ₹{latest_prod.final_payable:,}"
            latest_line = f"{html.escape(latest_prod.brand)} ({lp_st}) · {_time_ago(latest_prod.last_checked_at)}"
        else:
            latest_line = "Abhi koi product check nahi hua"

        if filter_mode == "check":
            filtered = [r for r in all_rows if r.event_type in ("TRACK", "AUTO_CHECK", "CHECK_ALL", "REFRESH", "SCREENSHOT")]
            mode_label = "🔄 Checks &amp; Visits"
        elif filter_mode == "alert":
            filtered = [r for r in all_rows if r.event_type in ("ALERT_HIT", "ALERT_SAVE") or r.status == "ALERT"]
            mode_label = "🔔 Alerts"
        elif filter_mode == "error":
            filtered = [r for r in all_rows if r.status == "ERR" or r.event_type == "ERROR"]
            mode_label = "❌ Errors"
        else:
            filter_mode = "all"
            filtered = all_rows
            mode_label = "📋 All Activity"

        total_filtered = len(filtered)
        total_pages = max(1, (total_filtered + per_page - 1) // per_page)
        if page >= total_pages:
            page = total_pages - 1
        chunk = filtered[page * per_page : (page + 1) * per_page]

        icon_map = {
            "OK": "🟢",
            "OOS": "🟠",
            "ALERT": "🔔",
            "ERR": "🔴",
            "INFO": "🔵",
        }

        entry_blocks = []
        for r in chunk:
            ic = icon_map.get(r.status or "INFO", "🔵")
            ts_str = _fmt_ist_time(r.created_at)
            cr_str = f" · 💳 {r.credits_used} cr" if (r.credits_used or 0) > 0 else " · 💳 0 cr"
            lines = [f"<b>{ic} {ts_str} · {html.escape(r.event_type)}{cr_str}</b>"]
            if r.product_title:
                lines.append(f"<b>📦 {html.escape(r.product_title[:65])}</b>")
            if r.site_url:
                lines.append(f"<b>🌐 <code>{html.escape(_short_site_url(r.site_url))}</code></b>")
            if r.details:
                lines.append(f"<b>↳ {html.escape(r.details[:240])}</b>")
            entry_blocks.append("\n".join(lines))
    finally:
        db.close()

    body = "\n\n".join(entry_blocks) if entry_blocks else "<b>Koi log entry nahi mili. Koi product link bhejein ya Check All Live dabayein!</b>"

    text = (
        f"<b>📜 BOT ACTIVITY LOGS  ·  {mode_label}</b>\n"
        f"<blockquote><b>"
        f"💳 Credits Today (IST): {credits_today} cr  |  Total: {credits_total} cr\n"
        f"📦 Latest Check: {latest_line}\n"
        f"📊 Logs: {len(all_rows)}  (✅ {ok_cnt} · 🔔 {alert_cnt} · ❌ {err_cnt})"
        f"</b></blockquote>\n"
        f"<blockquote>{body}</blockquote>"
    )
    if len(text) > 3950:
        text = text[:3900] + "</b></blockquote>"

    row_filters = [
        styled_btn(("✓ All" if filter_mode == "all" else "📋 All"), callback_data="logs:all:0", style=("success" if filter_mode == "all" else "primary")),
        styled_btn(("✓ Checks" if filter_mode == "check" else "🔄 Checks"), callback_data="logs:check:0", style=("success" if filter_mode == "check" else "primary")),
        styled_btn(("✓ Alerts" if filter_mode == "alert" else "🔔 Alerts"), callback_data="logs:alert:0", style=("success" if filter_mode == "alert" else "primary")),
        styled_btn(("✓ Errors" if filter_mode == "error" else "❌ Errors"), callback_data="logs:error:0", style=("success" if filter_mode == "error" else "primary")),
    ]

    nav_row = []
    if page > 0:
        nav_row.append(styled_btn("◀️ Prev", callback_data=f"logs:{filter_mode}:{page - 1}", style="primary"))
    nav_row.append(styled_btn(f"📄 {page + 1}/{total_pages}", callback_data="logs:noop", style="primary"))
    if page + 1 < total_pages:
        nav_row.append(styled_btn("Next ▶️", callback_data=f"logs:{filter_mode}:{page + 1}", style="primary"))

    kb = InlineKeyboardMarkup(
        [
            row_filters,
            nav_row,
            [styled_btn("🔄 Refresh Logs", callback_data=f"logs:{filter_mode}:{page}", style="success"),
             styled_btn("🗑 Clear Logs", callback_data="logs:clear", style="danger")],
            [styled_btn("📡 Live Status", callback_data="menu:status", style="primary"),
             styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")],
        ]
    )
    return text, kb


def _receipt_line(label: str, value: str, width: int = 24) -> str:
    gap = max(1, width - len(label) - len(value))
    return f"{label}{' ' * gap}{value}"


def _get_user_alert(db, chat_id: Optional[int], product_id: int) -> Optional[Alert]:
    if db is None or not chat_id:
        return None
    return (
        db.query(Alert)
        .filter(Alert.chat_id == chat_id, Alert.product_id == product_id, Alert.is_active == True)
        .order_by(Alert.id.desc())
        .first()
    )


def format_product_card(p: Product, db=None, selected_coupon: str = "", active_alert: Optional[Alert] = None) -> str:
    sizes = json.loads(p.sizes_json or "[]")
    coupons = json.loads(p.coupons_json or "[]")
    is_oos = is_product_out_of_stock(sizes)
    checked_ist = datetime.now(IST).strftime("%I:%M %p IST")

    # 1) OUT OF STOCK CARD (No fake checkout bill, ALL BOLD)
    if is_oos:
        out_txt = ", ".join(s["size"] for s in sizes[:10])
        price_line = f"<b>MRP: ₹{p.mrp:,}</b>"
        if p.current_price and p.current_price != p.mrp:
            price_line += f"  |  <b>Last Price: ₹{p.current_price:,}</b>"
        al_line = (
            f"<b>✅ Alert Active: {_fmt_price_cond(active_alert.target_price)} · {html.escape(_fmt_size_cond(active_alert.target_size))} · Every {active_alert.check_interval_min or 5}m</b>"
            if active_alert
            else "<b>🔔 Neeche 'Notify Back in Stock' dabakar alert lagayein — stock aate hi turant message milega!</b>"
        )
        return (
            f"<b>🛍️ {html.escape(p.brand.upper())} — {html.escape(p.title[:65])}</b>\n"
            f"{price_line}\n\n"
            f"<blockquote>"
            f"<b>🚫 CURRENTLY OUT OF STOCK</b>\n"
            f"<b>👟 Sold Out Sizes: {html.escape(out_txt)}</b>\n"
            f"{al_line}"
            f"</blockquote>\n"
            f"<b>🕒 Checked: {checked_ist}</b>"
        )

    # 2) IN-STOCK CARD WITH CLEAN 24-CHAR BOLD RECEIPT
    if db is not None:
        d_cfg, free_min, p_cfg = _get_fee_config(db)
    else:
        d_cfg, free_min, p_cfg = DEFAULT_DELIVERY_FEE, DEFAULT_FREE_DELIVERY_MIN, DEFAULT_PLATFORM_FEE

    bill = calculate_final_bill(
        p.current_price, coupons, d_cfg, free_min, p_cfg, selected_coupon=selected_coupon
    )

    in_stock = [s["size"] for s in sizes if s.get("in_stock")]
    oos = [s["size"] for s in sizes if not s.get("in_stock")]
    if sizes:
        in_txt = ", ".join(in_stock[:8]) if in_stock else "None"
        out_txt = ", ".join(oos[:8]) if oos else "None"
        size_line = f"<b>👟 In Stock: <code>{html.escape(in_txt)}</code>  ·  Out: {html.escape(out_txt)}</b>"
    else:
        size_line = "<b>👟 Sizes: Check on Ajio</b>"

    deal_badge = "  🔥" if p.discount_pct >= 50 else ("  ✨" if p.discount_pct >= 30 else "")
    sep = "─" * 24
    sp_val = f"₹{bill['selling_price']:,}"
    rec_rows = [
        "<b>🧾 AJIO ORDER BILL</b>",
        f"<b><code>{sep}</code></b>",
        f"<b><code>{html.escape(_receipt_line('Selling Price', sp_val, 24))}</code></b>",
    ]
    if bill["best_coupon_code"] and bill["best_coupon_savings"] > 0:
        c_lbl = f"Coupon ({bill['best_coupon_code'][:8]})"
        sav_val = f"-₹{bill['best_coupon_savings']:,}"
        rec_rows.append(f"<b><code>{html.escape(_receipt_line(c_lbl, sav_val, 24))}</code></b>")
    else:
        rec_rows.append(f"<b><code>{html.escape(_receipt_line('Coupon', 'None', 24))}</code></b>")

    deliv_val = "FREE" if bill["delivery_fee"] == 0 else f"₹{bill['delivery_fee']}"
    rec_rows.append(f"<b><code>{html.escape(_receipt_line('Delivery Fee', deliv_val, 24))}</code></b>")

    if bill["platform_fee"] > 0:
        plat_val = f"₹{bill['platform_fee']}"
        rec_rows.append(f"<b><code>{html.escape(_receipt_line('Platform Fee', plat_val, 24))}</code></b>")

    fp_val = f"₹{bill['final_payable']:,}"
    rec_rows.extend([
        f"<b><code>{sep}</code></b>",
        f"<b><code>{html.escape(_receipt_line('FINAL PAYABLE', fp_val, 24))}</code></b>",
    ])
    receipt_block = "<blockquote>" + "\n".join(rec_rows) + "</blockquote>"

    al_badge = (
        f"<b>✅ Alert Active: {_fmt_price_cond(active_alert.target_price)} · {html.escape(_fmt_size_cond(active_alert.target_size))} · {active_alert.check_interval_min or 5}m</b>\n"
        if active_alert
        else ""
    )

    return (
        f"<b>🛍️ {html.escape(p.brand.upper())} — {html.escape(p.title[:65])}</b>\n"
        f"<b>MRP: <s>₹{p.mrp:,}</s>  |  Live: ₹{p.current_price:,} ({p.discount_pct}% OFF){deal_badge}</b>\n\n"
        f"{size_line}\n\n"
        f"{receipt_block}\n"
        f"{al_badge}"
        f"<b>🕒 Checked: {checked_ist}</b>"
    )


def product_keyboard(p: Product, active_alert: Optional[Alert] = None) -> InlineKeyboardMarkup:
    sizes = json.loads(p.sizes_json or "[]")
    is_oos = is_product_out_of_stock(sizes)
    if is_oos:
        al_btn = (
            styled_btn(f"✅ Alert Active ({active_alert.check_interval_min or 5}m) · Edit", callback_data=f"al_mg:{active_alert.id}", style="success")
            if active_alert
            else styled_btn("🔔 Notify Back in Stock", callback_data=f"al_start:{p.id}", style="success")
        )
        return InlineKeyboardMarkup(
            [
                [al_btn],
                [styled_btn("📸 Web Screenshot", callback_data=f"shot:{p.id}", style="primary"),
                 styled_btn("🔄 Refresh Live", callback_data=f"refresh:{p.id}", style="primary")],
                [styled_btn("🛒 View on Ajio", url=p.url, style="primary")],
                [styled_btn("🗑️ Untrack", callback_data=f"untrack:{p.id}", style="danger"),
                 styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")],
            ]
        )
    al_btn = (
        styled_btn(f"✅ Alert Active ({active_alert.check_interval_min or 5}m) · Edit", callback_data=f"al_mg:{active_alert.id}", style="success")
        if active_alert
        else styled_btn("🔔 Set Alert", callback_data=f"al_start:{p.id}", style="success")
    )
    return InlineKeyboardMarkup(
        [
            [styled_btn("🎟️ Change Coupon", callback_data=f"bill:{p.id}", style="primary"),
             styled_btn("📸 Web Screenshot", callback_data=f"shot:{p.id}", style="primary")],
            [al_btn,
             styled_btn("🔄 Refresh Live", callback_data=f"refresh:{p.id}", style="primary")],
            [styled_btn("🛒 Buy on Ajio", url=p.url, style="success")],
            [styled_btn("🗑️ Untrack", callback_data=f"untrack:{p.id}", style="danger"),
             styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")],
        ]
    )


async def _send_product_card(bot, chat_id: int, p: Product, db, selected_coupon: str = "", delete_msg=None):
    al = _get_user_alert(db, chat_id, p.id)
    caption = format_product_card(p, db=db, selected_coupon=selected_coupon, active_alert=al)
    kb = product_keyboard(p, active_alert=al)
    img = _upgrade_ajio_image_hd(p.image_url or "")
    if img.startswith("http") and len(caption) <= 1020:
        try:
            await bot.send_photo(chat_id=chat_id, photo=img, caption=caption, parse_mode=ParseMode.HTML, reply_markup=kb)
            if delete_msg:
                try:
                    await delete_msg.delete()
                except Exception:
                    pass
            return
        except Exception as exc:
            logger.debug("send_photo fallback to text: %s", exc)
    if delete_msg:
        await _edit_card(delete_msg, caption, kb)
    else:
        await bot.send_message(chat_id=chat_id, text=caption, parse_mode=ParseMode.HTML, reply_markup=kb)


async def _edit_card(msg, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None):
    """Safely edits either a photo caption or a text message; guards 1024-char photo caption limit."""
    try:
        if msg.photo:
            if len(text) <= 1020:
                await msg.edit_caption(caption=text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
            else:
                await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
        else:
            await msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
    except Exception as exc:
        if "not modified" not in str(exc).lower():
            try:
                await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
            except Exception:
                raise


def speed_keyboard(current_min: int) -> InlineKeyboardMarkup:
    opts = [(5, "⚡ 5m"), (15, "⏱️ 15m"), (30, "🕐 30m"), (60, "🕐 60m")]
    row1 = [styled_btn(f"{'✅ ' if m == current_min else ''}{lbl}", callback_data=f"speed:{m}", style="success" if m == current_min else "primary") for m, lbl in opts[:2]]
    row2 = [styled_btn(f"{'✅ ' if m == current_min else ''}{lbl}", callback_data=f"speed:{m}", style="success" if m == current_min else "primary") for m, lbl in opts[2:]]
    return InlineKeyboardMarkup([
        row1,
        row2,
        [styled_btn("✏️ Custom Time (Type Min)", callback_data="speed:custom", style="success")],
        [styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")],
    ])


# ==================== 3-STEP ALERT WIZARD & ALERT MANAGER ====================
def _fmt_price_cond(target_price: Optional[int]) -> str:
    return "Any Price (On Stock)" if (not target_price or target_price <= 0) else f"≤ ₹{target_price:,}"


def _fmt_size_cond(target_size: Optional[str]) -> str:
    return "Any Size (All)" if (not target_size or target_size == "ALL") else f"Size {target_size}"


async def _prompt_alert_price_step(reply_fn, chat_id: int, p: Product, edit_aid: int = 0):
    PENDING_INPUT[chat_id] = {"mode": "alert_price", "product_id": p.id, "edit_aid": edit_aid}
    p10 = max(1, int(round(p.current_price * 0.90)))
    p20 = max(1, int(round(p.current_price * 0.80)))
    prefix = f"al_ep:{edit_aid}" if edit_aid else f"al_p:{p.id}"
    kb = InlineKeyboardMarkup(
        [
            [styled_btn("⚡ Any Price (Jab Stock Aaye)", callback_data=f"{prefix}:0", style="success")],
            [styled_btn(f"📉 -10% (₹{p10:,})", callback_data=f"{prefix}:{p10}", style="primary"),
             styled_btn(f"📉 -20% (₹{p20:,})", callback_data=f"{prefix}:{p20}", style="primary")],
            [styled_btn("❌ Cancel", callback_data="cfg:cancel", style="danger")],
        ]
    )
    step_lbl = "Edit Target Price" if edit_aid else "Step 1/3 — Target Price chunein"
    await reply_fn(
        f"<b>🔔 {step_lbl}</b>\n"
        f"<b>🛍️ {html.escape(p.brand)} — {html.escape(p.title[:45])}</b>\n"
        f"<b>MRP: ₹{p.mrp:,} · Live: ₹{p.current_price:,}</b>\n\n"
        f"<b>• Any Price = stock/size aate hi us time ke price par notify karega.</b>\n"
        f"<b>• Ya apna Custom Price number sidha type kar dein (e.g. <code>450</code>):</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


async def _prompt_alert_size_step(reply_fn, p: Product, target_price: int, edit_aid: int = 0):
    sizes = json.loads(p.sizes_json or "[]")
    prefix = f"al_es:{edit_aid}" if edit_aid else f"al_sz:{p.id}:{target_price}"
    rows = [
        [styled_btn("✅ Any Size (All)", callback_data=f"{prefix}:ALL", style="success")]
    ]
    sz_btns = []
    for s in sizes[:15]:
        sz = str(s.get("size") or "").strip().replace(":", "")[:12]
        if not sz:
            continue
        dot = "🟢" if s.get("in_stock") else "🔴"
        sz_btns.append(
            styled_btn(
                f"{dot} {sz}",
                callback_data=f"{prefix}:{sz}",
                style="primary",
            )
        )
    for i in range(0, len(sz_btns), 3):
        rows.append(sz_btns[i : i + 3])
    rows.append([styled_btn("❌ Cancel", callback_data="cfg:cancel", style="danger")])

    step_lbl = "Edit Target Size" if edit_aid else "Step 2/3 — Size chunein"
    await reply_fn(
        f"<b>🔔 {step_lbl}</b>\n"
        f"<b>🛍️ {html.escape(p.brand)} — {html.escape(p.title[:45])}</b>\n"
        f"<b>💰 Price: {_fmt_price_cond(target_price)}</b>\n\n"
        f"<b>🟢 = In Stock · 🔴 = Out of Stock</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def _prompt_alert_time_step(reply_fn, chat_id: int, p: Product, target_price: int, target_size: str, edit_aid: int = 0):
    clean_sz = (target_size or "ALL").replace(":", "")[:12]
    PENDING_INPUT[chat_id] = {
        "mode": "alert_time",
        "product_id": p.id,
        "target_price": target_price,
        "target_size": clean_sz,
        "edit_aid": edit_aid,
    }
    prefix = f"al_et:{edit_aid}" if edit_aid else f"al_save:{p.id}:{target_price}:{clean_sz}"
    kb = InlineKeyboardMarkup(
        [
            [styled_btn("⚡ Every 5 min", callback_data=f"{prefix}:5", style="success"),
             styled_btn("⏱️ Every 15 min", callback_data=f"{prefix}:15", style="primary")],
            [styled_btn("🕐 Every 30 min", callback_data=f"{prefix}:30", style="primary"),
             styled_btn("🕐 Every 60 min", callback_data=f"{prefix}:60", style="primary")],
            [styled_btn("❌ Cancel", callback_data="cfg:cancel", style="danger")],
        ]
    )
    step_lbl = "Edit Check Timing" if edit_aid else "Step 3/3 — Check Timing chunein"
    await reply_fn(
        f"<b>⏱️ {step_lbl}</b>\n"
        f"<b>🛍️ {html.escape(p.brand)} — {html.escape(p.title[:45])}</b>\n"
        f"<b>💰 Price: {_fmt_price_cond(target_price)} · 👟 {_fmt_size_cond(clean_sz)}</b>\n\n"
        f"<b>Button select karein ya Custom Minutes type karein (e.g. <code>2</code> ya <code>10</code>):</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


def alert_notification_keyboard(p: Product, al: Alert) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [styled_btn("🛒 Buy on Ajio Now", url=p.url, style="success")],
            [styled_btn("⏸️ Pause Alert (Save Credits)", callback_data=f"al_pause:{al.id}", style="danger"),
             styled_btn("⚙️ Edit Alert", callback_data=f"al_mg:{al.id}", style="primary")],
            [styled_btn("📸 Web Screenshot", callback_data=f"shot:{p.id}", style="primary"),
             styled_btn("📜 Bot Logs", callback_data="menu:logs", style="primary")],
        ]
    )


def _render_single_alert_manager(a: Alert) -> Tuple[str, InlineKeyboardMarkup]:
    p = a.product
    pname = f"{p.brand} — {p.title[:45]}" if p else f"Product #{a.product_id}"
    status = "🟢 Active" if a.is_active else "⏸️ Paused"
    mins = a.check_interval_min or 5
    text = (
        f"<b>🔔 MANAGE ALERT #{a.id}</b>\n"
        f"<blockquote><b>"
        f"🛍️ {html.escape(pname)}\n"
        f"💰 Price: {_fmt_price_cond(a.target_price)}\n"
        f"👟 Size: {html.escape(_fmt_size_cond(a.target_size))}\n"
        f"⏱️ Check Every: {mins} min\n"
        f"📡 Status: {status}"
        f"</b></blockquote>"
    )
    kb = InlineKeyboardMarkup(
        [
            [styled_btn("💰 Edit Price", callback_data=f"al_mg_p:{a.id}", style="primary"),
             styled_btn("👟 Edit Size", callback_data=f"al_mg_s:{a.id}", style="primary")],
            [styled_btn("⏱️ Edit Time (5m / Custom)", callback_data=f"al_mg_t:{a.id}", style="primary")],
            [styled_btn("⏸️ Pause" if a.is_active else "▶️ Resume", callback_data=f"al_tog:{a.id}", style="success"),
             styled_btn("🗑️ Delete Alert", callback_data=f"del_al:{a.id}", style="danger")],
            [styled_btn("⬅️ All Alerts", callback_data="menu:alerts", style="primary"),
             styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")],
        ]
    )
    return text, kb


# ==================== COMMANDS ====================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        main_menu_text(update.effective_chat.id),
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu_keyboard(),
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, kb = _render_status_dashboard(update.effective_chat.id)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def cmd_logs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, kb = _render_logs_viewer("all", 0)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update.effective_chat.id):
        await update.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
        return
    await update.message.reply_text(settings_menu_text(), parse_mode=ParseMode.HTML, reply_markup=settings_menu_keyboard())


async def cmd_setkey(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not _is_admin(chat_id):
        await update.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
        return
    args = context.args or []
    if not args:
        PENDING_INPUT[chat_id] = {"mode": "scraperapi_add"}
        await update.message.reply_text(
            f"<b>🚀 Apna ScraperAPI Key paste karein (multiple keys new line mein bhej sakte hain — max {MAX_API_KEYS}):</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[styled_btn("❌ Cancel", callback_data="cfg:cancel", style="danger")]]),
        )
        return
    db = SessionLocal()
    try:
        _add_scraperapi_keys(db, args)
        text, kb = await _render_api_manager(db)
    finally:
        db.close()
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def cmd_credits(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update.effective_chat.id):
        await update.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
        return
    wait = await update.message.reply_text("<b>🧪 Saari API keys ke live credits check ho rahe hain...</b>", parse_mode=ParseMode.HTML)
    db = SessionLocal()
    try:
        text, kb = await _render_api_manager(db)
    finally:
        db.close()
    await _edit_card(wait, text, kb)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    PENDING_INPUT.pop(update.effective_chat.id, None)
    await update.message.reply_text(
        "<b>❌ Cancelled.</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")]]),
    )


async def cmd_setinterval(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args or []
    if len(args) != 1 or not args[0].isdigit():
        await update.message.reply_text("<b>Usage: <code>/setinterval 5</code></b>", parse_mode=ParseMode.HTML)
        return
    mins = max(1, min(1440, int(args[0])))
    db = SessionLocal()
    try:
        set_setting(db, "check_interval_minutes", str(mins))
    finally:
        db.close()
    await update.message.reply_text(f"<b>✅ Default auto-check speed set to every {mins} min!</b>", parse_mode=ParseMode.HTML)


async def cmd_setfees(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args or []
    if len(args) != 3:
        await update.message.reply_text("<b>Usage: <code>/setfees 49 799 23</code></b>", parse_mode=ParseMode.HTML)
        return
    try:
        d_fee, free_min, p_fee = int(args[0]), int(args[1]), int(args[2])
    except ValueError:
        await update.message.reply_text("<b>❌ Numbers daalein, e.g. <code>/setfees 49 799 23</code></b>", parse_mode=ParseMode.HTML)
        return
    db = SessionLocal()
    try:
        set_setting(db, "delivery_fee", str(d_fee))
        set_setting(db, "free_delivery_min", str(free_min))
        set_setting(db, "platform_fee", str(p_fee))
    finally:
        db.close()
    await update.message.reply_text(
        f"<b>✅ Fees updated! Delivery ₹{d_fee} (FREE with coupon / ≥ ₹{free_min}) | Platform ₹{p_fee}</b>",
        parse_mode=ParseMode.HTML,
    )


async def _send_watchlist(chat_id: int, reply_fn):
    db = SessionLocal()
    try:
        watches = db.query(UserWatch).filter(UserWatch.chat_id == chat_id).all()
        if not watches:
            await reply_fn(
                "<b>Abhi koi product tracked nahi hai. Koi bhi Ajio app ya web link paste karein!</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")]]),
            )
            return
        buttons = []
        lines = ["<b>📋 YOUR AJIO WATCHLIST</b>\n"]
        for idx, w in enumerate(watches, 1):
            p = w.product
            if not p:
                continue
            sizes = json.loads(p.sizes_json or "[]")
            al = _get_user_alert(db, chat_id, p.id)
            al_tag = f"  ·  🔔 Alert ON ({al.check_interval_min or 5}m)" if al else ""
            if is_product_out_of_stock(sizes):
                st = f"🚫 Out of Stock{al_tag}"
                btn_lbl = f"{'🔔' if al else '🚫'} {p.brand} · Out of Stock"
            else:
                st = f"Live ₹{p.current_price:,} → Final ₹{p.final_payable:,}{al_tag}"
                btn_lbl = f"{'🔔' if al else '🔍'} {p.brand} · ₹{p.final_payable:,}"
            short_t = (p.title[:44] + "…") if len(p.title) > 45 else p.title
            lines.append(f"<b>{idx}. {html.escape(p.brand)} — {html.escape(short_t)}\n   {st}</b>")
            buttons.append([styled_btn(btn_lbl, callback_data=f"open:{p.id}", style="primary")])
        buttons.append([styled_btn("🏠 Main Menu", callback_data="menu:home", style="success")])
        await reply_fn("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons[:16]))
    finally:
        db.close()


async def _send_alerts(chat_id: int, reply_fn):
    db = SessionLocal()
    try:
        alerts = db.query(Alert).filter(Alert.chat_id == chat_id).order_by(Alert.id.desc()).all()
        if not alerts:
            await reply_fn(
                "<b>Koi alert set nahi hai. Kisi bhi product card par 🔔 Set Alert dabayein!</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")]]),
            )
            return
        buttons = []
        lines = ["<b>🔔 YOUR ALERTS (Tap to Edit Price / Size / Time)</b>\n"]
        for a in alerts:
            p = a.product
            pname = f"{p.brand} {p.title[:24]}" if p else f"Product #{a.product_id}"
            dot = "🟢" if a.is_active else "⏸️"
            mins = a.check_interval_min or 5
            cond = f"{_fmt_price_cond(a.target_price)} · {_fmt_size_cond(a.target_size)} · {mins}m"
            lines.append(f"<b>{dot} {html.escape(pname)}\n   {html.escape(cond)}</b>")
            buttons.append([
                styled_btn(f"⚙️ Edit: {pname[:22]} ({mins}m)", callback_data=f"al_mg:{a.id}", style="primary")
            ])
        buttons.append([styled_btn("🏠 Main Menu", callback_data="menu:home", style="success")])
        await reply_fn("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons[:16]))
    finally:
        db.close()


async def _send_csv_export(chat_id: int, bot):
    db = SessionLocal()
    try:
        watches = db.query(UserWatch).filter(UserWatch.chat_id == chat_id).all()
        if not watches:
            await bot.send_message(chat_id, "<b>Export ke liye koi product tracked nahi hai.</b>", parse_mode=ParseMode.HTML)
            return
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["SKU", "Brand", "Title", "Status", "MRP", "SellingPrice", "BestCoupon", "CouponSavings", "DeliveryFee", "PlatformFee", "FinalPayable", "InStockSizes", "URL"])
        for w in watches:
            p = w.product
            if not p:
                continue
            sizes_arr = json.loads(p.sizes_json or "[]")
            in_sz = [s["size"] for s in sizes_arr if s.get("in_stock")]
            st = "OUT_OF_STOCK" if is_product_out_of_stock(sizes_arr) else "IN_STOCK"
            writer.writerow([p.sku, p.brand, p.title, st, p.mrp, p.current_price, p.best_coupon_code, p.best_coupon_savings, p.delivery_fee, p.platform_fee, p.final_payable, "|".join(in_sz), p.url])
        data = io.BytesIO(buf.getvalue().encode("utf-8"))
        data.name = "ajiopulse_watchlist.csv"
        await bot.send_document(chat_id=chat_id, document=data, caption="<b>📊 AjioPulse Watchlist CSV</b>", parse_mode=ParseMode.HTML)
    finally:
        db.close()


def _tex_escape(s: str) -> str:
    rep = {"\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#", "_": r"\_", "{": r"\{", "}": r"\}"}
    for k, v in rep.items():
        s = s.replace(k, v)
    return s


async def _send_latex_export(chat_id: int, bot):
    db = SessionLocal()
    try:
        watches = db.query(UserWatch).filter(UserWatch.chat_id == chat_id).all()
        if not watches:
            await bot.send_message(chat_id, "<b>LaTeX report ke liye koi product tracked nahi hai.</b>", parse_mode=ParseMode.HTML)
            return
        rows = []
        for w in watches:
            p = w.product
            if not p:
                continue
            sizes_arr = json.loads(p.sizes_json or "[]")
            in_sz = [s["size"] for s in sizes_arr if s.get("in_stock")]
            st = "OOS" if is_product_out_of_stock(sizes_arr) else f"Rs.{p.final_payable}"
            rows.append(
                f"{_tex_escape(p.brand)} & {_tex_escape(p.title[:35])} & Rs.{p.mrp} & Rs.{p.current_price} & {_tex_escape(p.best_coupon_code or '-')} & {st} & {_tex_escape(', '.join(in_sz[:5]) or 'Out of Stock')} \\\\"
            )
        tex = (
            r"\documentclass[10pt,a4paper,landscape]{article}" "\n"
            r"\usepackage[margin=1.5cm]{geometry}" "\n"
            r"\usepackage{booktabs,longtable}" "\n"
            r"\begin{document}" "\n"
            r"\section*{AjioPulse Tracked Products \& Final Checkout Report}" "\n"
            f"Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}\\\\[6pt]\n"
            r"\begin{longtable}{lllllll}" "\n"
            r"\toprule" "\n"
            r"\textbf{Brand} & \textbf{Product} & \textbf{MRP} & \textbf{Live Price} & \textbf{Coupon} & \textbf{Final Bill} & \textbf{In-Stock Sizes} \\" "\n"
            r"\midrule" "\n"
            + "\n".join(rows) + "\n"
            r"\bottomrule" "\n"
            r"\end{longtable}" "\n"
            r"\end{document}" "\n"
        )
        data = io.BytesIO(tex.encode("utf-8"))
        data.name = "ajiopulse_report.tex"
        await bot.send_document(chat_id=chat_id, document=data, caption="<b>📄 AjioPulse LaTeX (.tex) Report</b>", parse_mode=ParseMode.HTML)
    finally:
        db.close()


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_watchlist(update.effective_chat.id, update.message.reply_text)


async def cmd_alerts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_alerts(update.effective_chat.id, update.message.reply_text)


async def cmd_export_csv(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_csv_export(update.effective_chat.id, context.bot)


async def cmd_export_latex(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_latex_export(update.effective_chat.id, context.bot)


async def cmd_checknow(update: Update, context: ContextTypes.DEFAULT_TYPE):
    wait = await update.message.reply_text("<b>⏳ Live Ajio price, stock, size &amp; coupon check chal raha hai...</b>", parse_mode=ParseMode.HTML)
    count = await run_scheduled_checks(context, force_all=True)
    await _edit_card(wait, f"<b>✅ Check complete! {count} product(s) updated live.</b>", InlineKeyboardMarkup([[styled_btn("📡 View Status", callback_data="menu:status", style="primary")]]))


async def cmd_debug_last(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update.effective_chat.id):
        await update.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
        return
    if not LAST_RAW_DEBUG:
        await update.message.reply_text("<b>Abhi tak koi live fetch nahi hua. Pehle koi Ajio link bhejein.</b>", parse_mode=ParseMode.HTML)
        return
    payload = json.dumps(LAST_RAW_DEBUG, indent=2, default=str)[:3500]
    await update.message.reply_text(
        f"<b>🛠️ Last Live Fetch Debug:</b>\n<blockquote><b><code>{html.escape(payload)}</code></b></blockquote>",
        parse_mode=ParseMode.HTML,
    )


# ==================== MESSAGE HANDLERS ====================
async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    if not doc or not (doc.file_name or "").endswith(".json"):
        return
    if not _is_admin(update.effective_chat.id):
        await update.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
        return
    tg_file = await doc.get_file()
    raw = await tg_file.download_as_bytearray()
    try:
        parsed_json = json.loads(raw.decode("utf-8"))
        cookies = (
            parsed_json["cookies"]
            if isinstance(parsed_json, dict) and isinstance(parsed_json.get("cookies"), list)
            else parsed_json
        )
        if not isinstance(cookies, list):
            raise ValueError("JSON must be a list of cookie objects")
        prof_name = os.path.splitext(doc.file_name or "")[0]
        idx, total = add_cookie_profile(prof_name, cookies)
        text, kb = _render_cookie_manager()
        await update.message.reply_text(
            f"<b>✅ Cookie Account #{idx + 1} added ({len(cookies)} cookies · Total: {total})</b>\n\n" + text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
    except Exception as exc:
        await update.message.reply_text(f"<b>❌ Invalid cookies JSON: {html.escape(str(exc))}</b>", parse_mode=ParseMode.HTML)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    text = (update.message.text or update.message.caption or "").strip()

    # 1) Pending Input Modes
    if chat_id in PENDING_INPUT:
        state_obj = PENDING_INPUT.pop(chat_id)
        mode = state_obj.get("mode")

        if mode == "scraperapi_add":
            raw_keys = [k.strip() for k in re.split(r"[\s,;]+", text) if len(k.strip()) >= 12]
            if not raw_keys:
                PENDING_INPUT[chat_id] = state_obj
                await update.message.reply_text("<b>❌ Valid ScraperAPI key paste karein (ya /cancel karein).</b>", parse_mode=ParseMode.HTML)
                return
            wait = await update.message.reply_text(f"<b>🧪 {len(raw_keys)} key(s) add aur verify ho rahi hain...</b>", parse_mode=ParseMode.HTML)
            db = SessionLocal()
            try:
                _, added_cnt = _add_scraperapi_keys(db, raw_keys)
                mgr_text, kb = await _render_api_manager(db)
            finally:
                db.close()
            await _edit_card(wait, f"<b>✅ {added_cnt} new API key(s) added!</b>\n\n" + mgr_text, kb)
            return

        if mode == "fees":
            nums = re.findall(r"\d+", text)
            if len(nums) != 3:
                await update.message.reply_text("<b>❌ 3 numbers bhejein: <code>delivery_fee free_min platform_fee</code> (e.g. <code>49 799 23</code>)</b>", parse_mode=ParseMode.HTML)
                return
            db = SessionLocal()
            try:
                set_setting(db, "delivery_fee", nums[0])
                set_setting(db, "free_delivery_min", nums[1])
                set_setting(db, "platform_fee", nums[2])
            finally:
                db.close()
            await update.message.reply_text(
                f"<b>✅ Fees updated! Delivery ₹{nums[0]} (FREE with coupon / ≥ ₹{nums[1]}) | Platform ₹{nums[2]}</b>",
                parse_mode=ParseMode.HTML,
            )
            return

        if mode == "custom_speed":
            digits = re.sub(r"[^\d]", "", text)
            if not digits:
                PENDING_INPUT[chat_id] = state_obj
                await update.message.reply_text("<b>❌ Valid minutes type karein (1–1440), e.g. <code>10</code>:</b>", parse_mode=ParseMode.HTML)
                return
            mins = max(1, min(1440, int(digits)))
            db = SessionLocal()
            try:
                set_setting(db, "check_interval_minutes", str(mins))
            finally:
                db.close()
            await update.message.reply_text(
                f"<b>✅ Default Check Speed updated: Every {mins} min!</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=speed_keyboard(mins),
            )
            return

        if mode == "alert_price":
            digits = re.sub(r"[^\d]", "", text)
            if not digits:
                PENDING_INPUT[chat_id] = state_obj
                await update.message.reply_text("<b>❌ Valid price number type karein (e.g. <code>450</code>) ya /cancel karein.</b>", parse_mode=ParseMode.HTML)
                return
            target = int(digits)
            pid = state_obj["product_id"]
            edit_aid = state_obj.get("edit_aid", 0)
            db = SessionLocal()
            try:
                if edit_aid:
                    al = db.query(Alert).filter(Alert.id == edit_aid, Alert.chat_id == chat_id).first()
                    if al:
                        al.target_price = target
                        db.commit()
                        db.refresh(al)
                        t_msg, kb = _render_single_alert_manager(al)
                        await update.message.reply_text("<b>✅ Price updated!</b>\n\n" + t_msg, parse_mode=ParseMode.HTML, reply_markup=kb)
                else:
                    p = db.query(Product).filter(Product.id == pid).first()
                    if p:
                        await _prompt_alert_size_step(update.message.reply_text, p, target)
            finally:
                db.close()
            return

        if mode == "alert_time":
            digits = re.sub(r"[^\d]", "", text)
            if not digits:
                PENDING_INPUT[chat_id] = state_obj
                await update.message.reply_text("<b>❌ Valid minutes type karein (1–1440), e.g. <code>5</code> ya <code>10</code>:</b>", parse_mode=ParseMode.HTML)
                return
            mins = max(1, min(1440, int(digits)))
            edit_aid = state_obj.get("edit_aid", 0)
            db = SessionLocal()
            try:
                if edit_aid:
                    al = db.query(Alert).filter(Alert.id == edit_aid, Alert.chat_id == chat_id).first()
                    if al:
                        al.check_interval_min = mins
                        db.commit()
                        db.refresh(al)
                        t_msg, kb = _render_single_alert_manager(al)
                        await update.message.reply_text(f"<b>✅ Check time updated ({mins} min)!</b>\n\n" + t_msg, parse_mode=ParseMode.HTML, reply_markup=kb)
                else:
                    pid = state_obj["product_id"]
                    target_price = state_obj["target_price"]
                    target_size = state_obj["target_size"]
                    p = db.query(Product).filter(Product.id == pid).first()
                    if p:
                        al = Alert(
                            chat_id=chat_id,
                            product_id=pid,
                            alert_type="combo",
                            target_price=target_price,
                            target_size=target_size,
                            check_interval_min=mins,
                            is_active=True,
                        )
                        db.add(al)
                        db.commit()
                        db.refresh(al)
                        t_msg, kb = _render_single_alert_manager(al)
                        await update.message.reply_text("<b>✅ Alert Saved!</b>\n\n" + t_msg, parse_mode=ParseMode.HTML, reply_markup=kb)
            finally:
                db.close()
            return

    # 2) Single or Bulk Ajio URL Tracking (concurrent up to 3x faster!)
    urls = extract_all_ajio_urls(text)
    if not urls:
        await update.message.reply_text(
            "<b>Koi bhi Ajio App ya Web link paste karein (ya /start dabakar menu kholein):</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_keyboard(),
        )
        return

    urls = urls[:25]
    status_msg = await update.message.reply_text(
        f"<b>🔎 {len(urls)} Ajio link(s) mile! Live stock, price, sizes &amp; coupons fetch ho rahe hain...</b>",
        parse_mode=ParseMode.HTML,
    )

    sem = asyncio.Semaphore(3)

    async def _scrape_one(u: str):
        async with sem:
            local_db = SessionLocal()
            try:
                p_obj = await upsert_and_scrape_product(local_db, u, chat_id=chat_id)
                return p_obj.id, None
            except Exception as exc:
                return None, (u, str(exc))
            finally:
                local_db.close()

    results = await asyncio.gather(*(_scrape_one(u) for u in urls))
    ok_ids = [pid for pid, err in results if pid is not None]
    failed = [err for pid, err in results if err is not None]

    db = SessionLocal()
    try:
        success = [db.query(Product).filter(Product.id == pid).first() for pid in ok_ids]
        success = [p for p in success if p is not None]
        sapi_keys = _get_scraperapi_keys(db)
        if len(urls) == 1 and success:
            p = success[0]
            sel = SELECTED_COUPON.get((chat_id, p.id), "")
            await _send_product_card(context.bot, chat_id, p, db, selected_coupon=sel, delete_msg=status_msg)
            asyncio.create_task(_prewarm_screenshot_bg(p.url, sapi_keys))
            return

        lines = [f"<b>✅ Track Complete ({len(success)}/{len(urls)} added):</b>\n"]
        buttons = []
        for p in success:
            sizes_arr = json.loads(p.sizes_json or "[]")
            if is_product_out_of_stock(sizes_arr):
                lines.append(f"<b>• {html.escape(p.brand)} — {html.escape(p.title[:35])} | 🚫 Out of Stock</b>")
                buttons.append([styled_btn(f"🚫 {p.brand} · Out of Stock", callback_data=f"open:{p.id}", style="primary")])
            else:
                lines.append(f"<b>• {html.escape(p.brand)} — {html.escape(p.title[:35])} | Final: ₹{p.final_payable:,}</b>")
                buttons.append([styled_btn(f"🔍 {p.brand} · ₹{p.final_payable:,}", callback_data=f"open:{p.id}", style="primary")])
        if failed:
            lines.append(f"\n<b>⚠️ Failed ({len(failed)}): {html.escape(failed[0][1][:220])}</b>")
            buttons.append([styled_btn("⚙️ Open Settings", callback_data="menu:settings", style="success")])
        buttons.append([styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")])
        await _edit_card(status_msg, "\n".join(lines), InlineKeyboardMarkup(buttons[:14]))
    finally:
        db.close()


def _render_bill_card_and_kb(p: Product, db, selected_coupon: str = ""):
    coupons = json.loads(p.coupons_json or "[]")
    d_cfg, free_min_cfg, p_cfg = _get_fee_config(db)
    bill = calculate_final_bill(
        p.current_price, coupons, d_cfg, free_min_cfg, p_cfg, selected_coupon=selected_coupon
    )
    evs = bill["evaluated_coupons"]
    active_code = bill["best_coupon_code"].upper()

    lines = []
    coupon_btns = []
    for ev in sorted(evs, key=lambda x: (not x["eligible"], x["is_free_deliv"], -x["savings"])):
        code = ev["code"]
        esc_code = html.escape(code)
        if ev["is_free_deliv"] and ev["eligible"]:
            lines.append(f"<b>• <code>{esc_code}</code> — FREE Delivery ✅</b>")
        elif ev["eligible"] and ev["savings"] > 0:
            fp = max(0, p.current_price - ev["savings"]) + bill["platform_fee"]
            is_active = (code.upper() == active_code)
            mark = "✅ " if is_active else "• "
            lines.append(f"<b>{mark}<code>{esc_code}</code> (-₹{ev['savings']:,}) → Final ₹{fp:,}</b>")
            coupon_btns.append(
                styled_btn(
                    f"{'✅ ' if is_active else '🎟️ '}{code} · ₹{fp:,}",
                    callback_data=f"apply_c:{p.id}:{code[:20]}",
                    style="success" if is_active else "primary",
                )
            )
        elif not ev["eligible"]:
            lines.append(f"<b>• ❌ <code>{esc_code}</code> — Min ₹{ev['min_purchase']:,} (Not Applicable)</b>")
            coupon_btns.append(
                styled_btn(
                    f"🔒 {code} (Min ₹{ev['min_purchase']:,})",
                    callback_data=f"apply_c:{p.id}:{code[:20]}",
                    style="danger",
                )
            )

    body = "\n".join(lines[:6]) if lines else "<b>• Is product par koi active coupon nahi hai.</b>"
    note = f"\n<b>⚠️ {html.escape(bill['coupon_note'])}</b>" if bill["coupon_note"] else ""
    deliv_s = "FREE" if bill["delivery_fee"] == 0 else f"₹{bill['delivery_fee']}"
    plat_s = f" · Platform ₹{bill['platform_fee']}" if bill["platform_fee"] > 0 else ""

    msg = (
        f"<b>🎟️ SELECT COUPON — {html.escape(p.brand)}</b>\n"
        f"<b>Price ₹{p.current_price:,} · Delivery {deliv_s}{plat_s}</b>\n\n"
        f"<blockquote>{body}</blockquote>"
        f"{note}\n"
        f"<b>💳 Selected Final: ₹{bill['final_payable']:,}</b>"
    )

    rows = []
    for i in range(0, len(coupon_btns[:6]), 2):
        rows.append(coupon_btns[i : i + 2])
    no_c_active = (selected_coupon == "__NONE__")
    no_c_bill = calculate_final_bill(p.current_price, coupons, d_cfg, free_min_cfg, p_cfg, selected_coupon="__NONE__")
    rows.append([
        styled_btn(
            f"{'✅ ' if no_c_active else '🚫 '}No Coupon · ₹{no_c_bill['final_payable']:,}",
            callback_data=f"apply_c:{p.id}:__NONE__",
            style="success" if no_c_active else "primary",
        )
    ])
    rows.append([
        styled_btn("⬅️ Back to Product", callback_data=f"back_p:{p.id}", style="success"),
        styled_btn("🛒 Buy on Ajio", url=p.url, style="primary"),
    ])
    return msg, InlineKeyboardMarkup(rows)


# ==================== CALLBACK HANDLER (ZERO SILENT FAILURES) ====================
async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        await q.answer()
    except Exception:
        pass
    chat_id = q.message.chat_id
    parts = (q.data or "").split(":")
    action = parts[0]

    db = SessionLocal()
    try:
        if action == "cfg":
            sub = parts[1] if len(parts) > 1 else ""
            if sub == "cancel":
                PENDING_INPUT.pop(chat_id, None)
                await q.message.reply_text("<b>❌ Cancelled.</b>", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")]]))
                return
            if not _is_admin(chat_id):
                await q.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
                return

            if sub == "api_menu":
                wait = await q.message.reply_text("<b>🧪 Saari API keys ke live credits check ho rahe hain...</b>", parse_mode=ParseMode.HTML)
                text, kb = await _render_api_manager(db)
                await _edit_card(wait, text, kb)
            elif sub == "api_add":
                PENDING_INPUT[chat_id] = {"mode": "scraperapi_add"}
                await q.message.reply_text(
                    f"<b>🚀 Apna ScraperAPI Key paste karein (multiple keys new line mein bhej sakte hain — max {MAX_API_KEYS}):</b>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[styled_btn("❌ Cancel", callback_data="cfg:cancel", style="danger")]]),
                )
            elif sub == "api_del":
                idx = int(parts[2])
                removed = _remove_scraperapi_key(db, idx)
                text, kb = await _render_api_manager(db)
                prefix = f"<b>🗑️ Removed Key #{idx + 1} (<code>{html.escape(mask_api_key(removed or ''))}</code>)</b>\n\n" if removed else ""
                await _edit_card(q.message, prefix + text, kb)
            elif sub == "api_clear":
                _clear_scraperapi_keys(db)
                text, kb = await _render_api_manager(db)
                await _edit_card(q.message, "<b>🧹 All API Keys removed!</b>\n\n" + text, kb)
            elif sub == "cookie_menu":
                text, kb = _render_cookie_manager()
                await q.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            elif sub == "cookie_add":
                await q.message.reply_text(
                    "<b>🍪 Apni Ajio <code>.json</code> cookie file yahin chat mein attach/send karein — wo automatically DB mein permanently save ho jayegi!</b>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[styled_btn("⬅️ Cookies Manager", callback_data="cfg:cookie_menu", style="primary")]]),
                )
            elif sub == "ck_use":
                idx = int(parts[2])
                set_active_cookie_profile(idx)
                text, kb = _render_cookie_manager()
                await _edit_card(q.message, text, kb)
            elif sub == "ck_del":
                idx = int(parts[2])
                removed_name = remove_cookie_profile(idx)
                text, kb = _render_cookie_manager()
                prefix = f"<b>🗑️ Removed: <code>{html.escape(removed_name)}</code></b>\n\n" if removed_name else ""
                await _edit_card(q.message, prefix + text, kb)
            elif sub == "ck_clear":
                clear_cookies()
                text, kb = _render_cookie_manager()
                await _edit_card(q.message, "<b>🧹 All Cookies removed!</b>\n\n" + text, kb)
            elif sub == "fees":
                PENDING_INPUT[chat_id] = {"mode": "fees"}
                await q.message.reply_text(
                    "<b>🚚 3 numbers bhejein: <code>delivery_fee free_min platform_fee</code>\nExample: <code>49 799 23</code></b>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[styled_btn("❌ Cancel", callback_data="cfg:cancel", style="danger")]]),
                )

        elif action == "menu":
            sub = parts[1] if len(parts) > 1 else "home"
            if sub == "home":
                await q.message.reply_text(main_menu_text(chat_id), parse_mode=ParseMode.HTML, reply_markup=main_menu_keyboard())
            elif sub == "status":
                text, kb = _render_status_dashboard(chat_id)
                await q.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            elif sub == "logs":
                text, kb = _render_logs_viewer("all", 0)
                await q.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            elif sub == "settings":
                if not _is_admin(chat_id):
                    await q.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
                    return
                await q.message.reply_text(settings_menu_text(), parse_mode=ParseMode.HTML, reply_markup=settings_menu_keyboard())
            elif sub == "list":
                await _send_watchlist(chat_id, q.message.reply_text)
            elif sub == "alerts":
                await _send_alerts(chat_id, q.message.reply_text)
            elif sub == "csv":
                await _send_csv_export(chat_id, context.bot)
            elif sub == "latex":
                await _send_latex_export(chat_id, context.bot)
            elif sub == "checknow":
                wait = await q.message.reply_text("<b>⏳ Checking all tracked Ajio products live...</b>", parse_mode=ParseMode.HTML)
                cnt = await run_scheduled_checks(context, force_all=True)
                await _edit_card(wait, f"<b>✅ Done! {cnt} product(s) refreshed live.</b>", InlineKeyboardMarkup([[styled_btn("📡 View Status", callback_data="menu:status", style="primary")]]))
            elif sub == "speed":
                cur = _get_interval_minutes(db)
                await q.message.reply_text(f"<b>⏱️ Default Auto-Check Speed\nCurrent: Every {cur} min</b>", parse_mode=ParseMode.HTML, reply_markup=speed_keyboard(cur))

        elif action == "logs":
            sub = parts[1] if len(parts) > 1 else "all"
            if sub == "noop":
                return
            elif sub == "clear":
                if not _is_admin(chat_id):
                    await q.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
                    return
                deleted = clear_activity_logs(db)
                text, kb = _render_logs_viewer("all", 0)
                await _edit_card(q.message, f"<b>🧹 {deleted} log(s) cleared!</b>\n\n" + text, kb)
            else:
                pg = int(parts[2]) if len(parts) > 2 else 0
                text, kb = _render_logs_viewer(sub, pg)
                await _edit_card(q.message, text, kb)

        elif action == "speed":
            if parts[1] == "custom":
                PENDING_INPUT[chat_id] = {"mode": "custom_speed"}
                await q.message.reply_text(
                    "<b>⏱️ Apna custom check interval minutes mein type karein (e.g. <code>2</code>, <code>10</code>, <code>45</code>):</b>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[styled_btn("❌ Cancel", callback_data="cfg:cancel", style="danger")]]),
                )
            else:
                mins = max(1, int(parts[1]))
                set_setting(db, "check_interval_minutes", str(mins))
                await _edit_card(q.message, f"<b>✅ Default Check Speed Updated: Every {mins} min!</b>", speed_keyboard(mins))

        elif action == "open":
            p = db.query(Product).filter(Product.id == int(parts[1])).first()
            if p:
                sel = SELECTED_COUPON.get((chat_id, p.id), "")
                await _send_product_card(context.bot, chat_id, p, db, selected_coupon=sel)
            else:
                await q.message.reply_text("<b>⚠️ Product not found in database. Link dobara bhejein.</b>", parse_mode=ParseMode.HTML)

        elif action == "refresh":
            p = db.query(Product).filter(Product.id == int(parts[1])).first()
            if p:
                p = await upsert_and_scrape_product(db, p.url, chat_id=chat_id, trigger="REFRESH")
                sel = SELECTED_COUPON.get((chat_id, p.id), "")
                al = _get_user_alert(db, chat_id, p.id)
                await _edit_card(q.message, format_product_card(p, db=db, selected_coupon=sel, active_alert=al), product_keyboard(p, active_alert=al))

        elif action == "bill":
            p = db.query(Product).filter(Product.id == int(parts[1])).first()
            if p:
                sel = SELECTED_COUPON.get((chat_id, p.id), "")
                msg, kb = _render_bill_card_and_kb(p, db, selected_coupon=sel)
                await _edit_card(q.message, msg, kb)

        elif action == "apply_c":
            pid = int(parts[1])
            code = parts[2] if len(parts) > 2 else ""
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                SELECTED_COUPON[(chat_id, pid)] = code
                msg, kb = _render_bill_card_and_kb(p, db, selected_coupon=code)
                await _edit_card(q.message, msg, kb)

        elif action == "back_p":
            pid = int(parts[1])
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                sel = SELECTED_COUPON.get((chat_id, pid), "")
                al = _get_user_alert(db, chat_id, p.id)
                await _edit_card(q.message, format_product_card(p, db=db, selected_coupon=sel, active_alert=al), product_keyboard(p, active_alert=al))

        elif action == "shot":
            pid = int(parts[1])
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                wait = await q.message.reply_text("<b>📸 Live Ajio web screenshot fetch ho raha hai (fast mode)...</b>", parse_mode=ParseMode.HTML)
                sapi_keys = _get_scraperapi_keys(db)
                png, err = await fetch_ajio_page_screenshot(p.url, scraperapi_keys=sapi_keys)
                if png:
                    meta = dict(LAST_SHOT_META)
                    add_activity_log(
                        db,
                        event_type="SCREENSHOT",
                        status="OK",
                        site_url=p.url,
                        product_title=f"{p.brand} — {p.title}"[:120],
                        details=f"📸 {meta.get('source', 'Capture')} ({meta.get('duration_sec', 0)}s)",
                        credits_used=int(meta.get("credits_used") or 0),
                    )
                    await q.message.reply_photo(
                        photo=io.BytesIO(png),
                        caption=f"<b>📸 Live Ajio Web Screenshot — {html.escape(p.brand)}</b>",
                        parse_mode=ParseMode.HTML,
                    )
                    try:
                        await wait.delete()
                    except Exception:
                        pass
                else:
                    add_activity_log(
                        db,
                        event_type="SCREENSHOT",
                        status="ERR",
                        site_url=p.url,
                        product_title=f"{p.brand} — {p.title}"[:120],
                        details=f"Screenshot failed: {err[:140]}",
                        credits_used=0,
                    )
                    await _edit_card(wait, f"<b>❌ Screenshot error: {html.escape(err)}</b>")

        # --- 3-STEP NEW ALERT WIZARD ---
        elif action == "al_start":
            pid = int(parts[1])
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                await _prompt_alert_price_step(q.message.reply_text, chat_id, p)

        elif action == "al_p":
            pid, target = int(parts[1]), int(parts[2])
            PENDING_INPUT.pop(chat_id, None)
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                await _prompt_alert_size_step(lambda t, **kw: _edit_card(q.message, t, kw.get("reply_markup")), p, target)

        elif action == "al_sz":
            pid, target, sz = int(parts[1]), int(parts[2]), parts[3]
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                await _prompt_alert_time_step(lambda t, **kw: _edit_card(q.message, t, kw.get("reply_markup")), chat_id, p, target, sz)

        elif action == "al_save":
            pid, target, sz, mins = int(parts[1]), int(parts[2]), parts[3], max(1, int(parts[4]))
            PENDING_INPUT.pop(chat_id, None)
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                al = Alert(
                    chat_id=chat_id,
                    product_id=pid,
                    alert_type="combo",
                    target_price=target,
                    target_size=sz,
                    check_interval_min=mins,
                    is_active=True,
                )
                db.add(al)
                db.commit()
                add_activity_log(
                    db,
                    event_type="ALERT_SAVE",
                    status="ALERT",
                    site_url=p.url,
                    product_title=f"{p.brand} — {p.title}"[:120],
                    details=f"Alert saved · Target {'Any' if target <= 0 else f'₹{target:,}'} · Size {sz} · Every {mins}m",
                    credits_used=0,
                )
                db.refresh(al)
                t_msg, kb = _render_single_alert_manager(al)
                await _edit_card(q.message, "<b>✅ Alert Saved!</b>\n\n" + t_msg, kb)

        # --- MANAGE EXISTING ALERTS ---
        elif action == "al_mg":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                t_msg, kb = _render_single_alert_manager(al)
                await q.message.reply_text(t_msg, parse_mode=ParseMode.HTML, reply_markup=kb)
            else:
                await q.message.reply_text("<b>⚠️ Alert delete ho chuka hai ya nahi mila.</b>", parse_mode=ParseMode.HTML)

        elif action == "al_mg_p":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al and al.product:
                await _prompt_alert_price_step(lambda t, **kw: _edit_card(q.message, t, kw.get("reply_markup")), chat_id, al.product, edit_aid=aid)

        elif action == "al_ep":
            aid, target = int(parts[1]), int(parts[2])
            PENDING_INPUT.pop(chat_id, None)
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                al.target_price = target
                db.commit()
                db.refresh(al)
                t_msg, kb = _render_single_alert_manager(al)
                await _edit_card(q.message, "<b>✅ Price updated!</b>\n\n" + t_msg, kb)

        elif action == "al_mg_s":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al and al.product:
                await _prompt_alert_size_step(lambda t, **kw: _edit_card(q.message, t, kw.get("reply_markup")), al.product, al.target_price or 0, edit_aid=aid)

        elif action == "al_es":
            aid, sz = int(parts[1]), parts[2]
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                al.target_size = sz
                db.commit()
                db.refresh(al)
                t_msg, kb = _render_single_alert_manager(al)
                await _edit_card(q.message, "<b>✅ Size updated!</b>\n\n" + t_msg, kb)

        elif action == "al_mg_t":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al and al.product:
                await _prompt_alert_time_step(lambda t, **kw: _edit_card(q.message, t, kw.get("reply_markup")), chat_id, al.product, al.target_price or 0, al.target_size or "ALL", edit_aid=aid)

        elif action == "al_et":
            aid, mins = int(parts[1]), max(1, int(parts[2]))
            PENDING_INPUT.pop(chat_id, None)
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                al.check_interval_min = mins
                db.commit()
                db.refresh(al)
                t_msg, kb = _render_single_alert_manager(al)
                await _edit_card(q.message, f"<b>✅ Check time updated ({mins} min)!</b>\n\n" + t_msg, kb)

        elif action == "al_tog":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                al.is_active = not al.is_active
                db.commit()
                db.refresh(al)
                st_lbl = "▶️ Resumed" if al.is_active else "⏸️ Paused (0 credits)"
                add_activity_log(
                    db,
                    event_type="ALERT_SAVE",
                    status="INFO",
                    site_url=al.product.url if al.product else "",
                    product_title=(f"{al.product.brand} — {al.product.title}"[:120] if al.product else ""),
                    details=f"{st_lbl} alert #{al.id}",
                    credits_used=0,
                )
                t_msg, kb = _render_single_alert_manager(al)
                await _edit_card(q.message, t_msg, kb)

        elif action == "al_pause":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                al.is_active = False
                db.commit()
                p_title = f"{al.product.brand} — {al.product.title}"[:120] if al.product else f"Alert #{aid}"
                add_activity_log(
                    db,
                    event_type="ALERT_SAVE",
                    status="INFO",
                    site_url=al.product.url if al.product else "",
                    product_title=p_title,
                    details="⏸️ Alert Paused — Auto-check band (0 credits use honge)",
                    credits_used=0,
                )
                kb = InlineKeyboardMarkup(
                    [
                        [styled_btn("▶️ Resume Alert", callback_data=f"al_resume:{al.id}", style="success"),
                         styled_btn("⚙️ Edit Alert", callback_data=f"al_mg:{al.id}", style="primary")],
                        [styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")],
                    ]
                )
                await q.message.reply_text(
                    f"<b>⏸️ Alert Paused!</b>\n"
                    f"<blockquote><b>📦 {html.escape(p_title[:75])}\n"
                    f"💳 Ab ye product auto-check nahi hoga (0 credits kharch honge).\n"
                    f"📋 Product tumhari Watchlist &amp; Alerts me safe hai — jab chahein Resume kar lein!</b></blockquote>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                )
            else:
                await q.message.reply_text("<b>⚠️ Alert nahi mila ya delete ho chuka hai.</b>", parse_mode=ParseMode.HTML)

        elif action == "al_resume":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                al.is_active = True
                db.commit()
                p_title = f"{al.product.brand} — {al.product.title}"[:120] if al.product else f"Alert #{aid}"
                add_activity_log(
                    db,
                    event_type="ALERT_SAVE",
                    status="ALERT",
                    site_url=al.product.url if al.product else "",
                    product_title=p_title,
                    details=f"▶️ Alert Resumed · Every {al.check_interval_min or 5}m",
                    credits_used=0,
                )
                kb = InlineKeyboardMarkup(
                    [
                        [styled_btn("⏸️ Pause Alert", callback_data=f"al_pause:{al.id}", style="danger"),
                         styled_btn("⚙️ Edit Alert", callback_data=f"al_mg:{al.id}", style="primary")],
                        [styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")],
                    ]
                )
                await _edit_card(
                    q.message,
                    f"<b>▶️ Alert Resumed!</b>\n"
                    f"<blockquote><b>📦 {html.escape(p_title[:75])}\n"
                    f"⏱️ Ab har {al.check_interval_min or 5} min me live check hota rahega!</b></blockquote>",
                    kb,
                )
            else:
                await q.message.reply_text("<b>⚠️ Alert nahi mila ya delete ho chuka hai.</b>", parse_mode=ParseMode.HTML)

        elif action == "untrack":
            pid = int(parts[1])
            db.query(UserWatch).filter(UserWatch.chat_id == chat_id, UserWatch.product_id == pid).delete()
            db.query(Alert).filter(Alert.chat_id == chat_id, Alert.product_id == pid).delete()
            db.commit()
            await q.message.reply_text("<b>🗑️ Product aur uske alerts remove kar diye gaye hain.</b>", parse_mode=ParseMode.HTML)

        elif action == "del_al":
            aid = int(parts[1])
            db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).delete()
            db.commit()
            await _edit_card(q.message, "<b>❌ Alert delete ho gaya.</b>", InlineKeyboardMarkup([[styled_btn("🔔 All Alerts", callback_data="menu:alerts", style="primary")]]))
    except Exception as exc:
        logger.exception("Callback error on %s", q.data)
        try:
            await q.message.reply_text(f"<b>⚠️ Action Error: {html.escape(str(exc)[:180])}</b>", parse_mode=ParseMode.HTML)
        except Exception:
            pass
    finally:
        db.close()


# ==================== FAST CONCURRENT PER-ALERT BACKGROUND MONITOR ====================
async def run_scheduled_checks(context: ContextTypes.DEFAULT_TYPE, force_all: bool = False) -> int:
    now = datetime.now(timezone.utc)
    db = SessionLocal()
    due_urls: List[Tuple[int, str]] = []
    try:
        global_interval = _get_interval_minutes(db)
        products = db.query(Product).all()
        for prod in products:
            active_alerts = db.query(Alert).filter(Alert.product_id == prod.id, Alert.is_active == True).all()
            if not force_all:
                # Zero-credit saver: paused or alert-less products are NOT auto-checked
                if not active_alerts:
                    continue
                intervals = [a.check_interval_min for a in active_alerts if a.check_interval_min and a.check_interval_min > 0]
                due_min = min(intervals) if intervals else global_interval
                if prod.last_checked_at:
                    last_chk = prod.last_checked_at.replace(tzinfo=timezone.utc) if prod.last_checked_at.tzinfo is None else prod.last_checked_at
                    if (now - last_chk) < timedelta(minutes=due_min):
                        continue
            due_urls.append((prod.id, prod.url))
    finally:
        db.close()

    if not due_urls:
        return 0

    sem = asyncio.Semaphore(3)
    checked = 0

    trig_name = "CHECK_ALL" if force_all else "AUTO_CHECK"

    async def _check_one(pid: int, url: str):
        nonlocal checked
        async with sem:
            ldb = SessionLocal()
            try:
                prod = await upsert_and_scrape_product(ldb, url, trigger=trig_name)
                checked += 1
                MONITOR_STATS["total_ok"] += 1

                sizes = json.loads(prod.sizes_json or "[]")
                is_oos = is_product_out_of_stock(sizes)
                in_stock_raw = [str(s.get("size") or "").strip() for s in sizes if s.get("in_stock") and str(s.get("size") or "").strip()]
                in_stock_norm = {x.upper().replace(":", "")[:12] for x in in_stock_raw}
                avail_preview = ", ".join(in_stock_raw[:6]) if in_stock_raw else "None"
                alerts = ldb.query(Alert).filter(Alert.product_id == prod.id, Alert.is_active == True).all()

                verdicts: List[str] = []
                for al in alerts:
                    tgt_sz_raw = (al.target_size or "ALL").strip()
                    tgt_sz_norm = tgt_sz_raw.upper().replace(":", "")[:12]

                    # No 6h cooldown: notify on every matching check until user pauses alert
                    if is_oos:
                        verdicts.append("⏭️ No Alert: Product completely Out of Stock")
                        continue

                    reason = ""
                    skip_why = ""
                    if al.alert_type == "combo":
                        price_ok = (not al.target_price or al.target_price <= 0) or (prod.current_price <= al.target_price)
                        size_ok = (not tgt_sz_norm) or (tgt_sz_norm == "ALL") or (tgt_sz_norm in in_stock_norm)
                        if price_ok and size_ok:
                            sz_txt = "In Stock" if (not tgt_sz_norm or tgt_sz_norm == "ALL") else f"Size {html.escape(tgt_sz_raw)} In Stock"
                            p_txt = f"Now ₹{prod.current_price:,}" if (not al.target_price or al.target_price <= 0) else f"₹{prod.current_price:,} (≤ ₹{al.target_price:,})"
                            reason = f"<b>🔔 ALERT MATCHED! {p_txt} · {sz_txt}</b>"
                        else:
                            why_parts = []
                            if not size_ok:
                                why_parts.append(f"Size {tgt_sz_raw} OOS (In Stock: {avail_preview})")
                            if not price_ok:
                                why_parts.append(f"Price ₹{prod.current_price:,} > Target ₹{al.target_price:,}")
                            skip_why = "⏭️ No Alert: " + " & ".join(why_parts)
                    elif al.alert_type == "price":
                        if al.target_price and prod.current_price <= al.target_price:
                            reason = f"<b>📉 PRICE DROP ALERT! Now ₹{prod.current_price:,} (Target ≤ ₹{al.target_price:,})</b>"
                        else:
                            skip_why = f"⏭️ No Alert: Price ₹{prod.current_price:,} > Target ₹{al.target_price:,}"
                    elif al.alert_type == "restock":
                        if tgt_sz_norm and tgt_sz_norm in in_stock_norm:
                            reason = f"<b>👟 SIZE BACK IN STOCK! Size {html.escape(tgt_sz_raw)} available at ₹{prod.current_price:,}</b>"
                        else:
                            skip_why = f"⏭️ No Alert: Size {tgt_sz_raw} OOS (In Stock: {avail_preview})"

                    if not reason:
                        if skip_why:
                            verdicts.append(skip_why)
                        continue

                    msg = f"{reason}\n\n" + format_product_card(prod, db=ldb, active_alert=al)
                    try:
                        await context.bot.send_message(chat_id=al.chat_id, text=msg, parse_mode=ParseMode.HTML, reply_markup=alert_notification_keyboard(prod, al))
                        al.last_triggered_at = now
                        ldb.commit()
                        verdicts.append(f"🔔 Alert Sent! (Size {tgt_sz_raw} · ₹{prod.current_price:,})")
                        add_activity_log(
                            ldb,
                            event_type="ALERT_HIT",
                            status="ALERT",
                            site_url=prod.url,
                            product_title=f"{prod.brand} — {prod.title}"[:120],
                            details=f"🔔 Alert sent! Live ₹{prod.current_price:,} · Target {al.target_price or 'Any'} · Size {tgt_sz_raw}",
                            credits_used=0,
                        )
                    except Exception as exc:
                        verdicts.append(f"❌ Alert Send Failed: {str(exc)[:60]}")
                        logger.warning("Failed sending alert to %s: %s", al.chat_id, exc)

                lmeta = getattr(prod, "_last_log_meta", None) or {}
                base_det = lmeta.get("details") or f"Live ₹{prod.current_price:,}"
                if verdicts:
                    full_det = f"{base_det} | " + " ; ".join(verdicts[:2])
                elif not alerts:
                    full_det = f"{base_det} | ℹ️ No active alert"
                else:
                    full_det = base_det
                add_activity_log(
                    ldb,
                    event_type=trig_name,
                    status=lmeta.get("status", "OOS" if is_oos else "OK"),
                    site_url=lmeta.get("visited_url", prod.url),
                    product_title=f"{prod.brand} — {prod.title}"[:120],
                    details=full_det,
                    credits_used=int(lmeta.get("credits_used") or 0),
                )
            except Exception as exc:
                MONITOR_STATS["total_err"] += 1
                MONITOR_STATS["last_error"] = str(exc)[:140]
                logger.warning("Failed checking product #%s: %s", pid, exc)
            finally:
                ldb.close()

    await asyncio.gather(*(_check_one(pid, url) for pid, url in due_urls))
    MONITOR_STATS["last_run_at"] = datetime.now(timezone.utc)
    MONITOR_STATS["last_checked"] = checked
    return checked


async def post_init(app: Application) -> None:
    """Registers clean slash commands in Telegram's / menu button."""
    await app.bot.set_my_commands(
        [
            BotCommand("start", "Open AjioPulse Pro Dashboard"),
            BotCommand("list", "My Tracked Watchlist"),
            BotCommand("alerts", "Manage Alerts (Price, Size, Time)"),
            BotCommand("status", "Live Monitor Health"),
            BotCommand("logs", "Bot Activity, Sites & Credit Logs"),
            BotCommand("checknow", "Check All Tracked Products Live"),
            BotCommand("settings", "Settings (API Keys, Cookies, Fees)"),
            BotCommand("setkey", "Add ScraperAPI Key(s) to Pool"),
            BotCommand("credits", "Check Credits of All API Keys"),
            BotCommand("setinterval", "Set Default Auto-Check Speed"),
            BotCommand("setfees", "Set Delivery & Platform Fees"),
            BotCommand("export_csv", "Export Watchlist as CSV"),
            BotCommand("export_latex", "Export Watchlist as LaTeX"),
            BotCommand("debug_last", "Inspect Last Live Fetch Debug"),
        ]
    )
    logger.info("Registered Telegram bot slash commands.")


def main():
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing in .env!")

    init_db()
    _migrate_legacy_platform_fee()
    db_mode = "PostgreSQL" if os.getenv("DATABASE_URL", "").startswith(("postgres://", "postgresql://")) else "SQLite"
    add_activity_log(None, event_type="BOOT", status="INFO", details=f"Bot started ({db_mode} DB) · Smart 1-min ticker active", credits_used=0)
    start_health_server()

    async def _on_error(update_obj, ctx):
        logger.warning("Handled Telegram error: %s", ctx.error)

    app = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .concurrent_updates(True)
        .post_init(post_init)
        .build()
    )
    app.add_error_handler(_on_error)
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("logs", cmd_logs))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CommandHandler("setkey", cmd_setkey))
    app.add_handler(CommandHandler("credits", cmd_credits))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("alerts", cmd_alerts))
    app.add_handler(CommandHandler("setfees", cmd_setfees))
    app.add_handler(CommandHandler("setinterval", cmd_setinterval))
    app.add_handler(CommandHandler("export_csv", cmd_export_csv))
    app.add_handler(CommandHandler("export_latex", cmd_export_latex))
    app.add_handler(CommandHandler("checknow", cmd_checknow))
    app.add_handler(CommandHandler("debug_last", cmd_debug_last))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND, handle_text))

    start_monitor_ticker(app)

    logger.info("AjioPulse Pro Telegram Bot started!")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
