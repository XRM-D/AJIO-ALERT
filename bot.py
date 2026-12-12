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
from typing import Dict, List, Optional, Tuple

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
    Alert,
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

# Interactive chat input states:
# PENDING_INPUT[chat_id] = {"mode": ..., ...}
PENDING_INPUT: Dict[int, dict] = {}
SELECTED_COUPON: Dict[tuple, str] = {}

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
    """One-time upgrade: replaces legacy Rs 19 default in bot_settings with Ajio's current Rs 23."""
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
        set_setting(db, "scraperapi_keys_json", json.dumps([legacy]))
        return [legacy]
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
    """Runs a lightweight 1-min ticker that checks each product ONLY when its own alert/global interval is due."""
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
    """Pre-warms screenshot cache silently in the background right after a link is tracked."""
    try:
        if sapi_keys:
            await fetch_ajio_page_screenshot(url, scraperapi_keys=sapi_keys)
    except Exception:
        pass


# ==================== CORE SCRAPE & FORMATTERS ====================
async def upsert_and_scrape_product(db, url: str, chat_id: Optional[int] = None) -> Product:
    sapi_keys = _get_scraperapi_keys(db)
    scraped = await fetch_ajio_product(url, scraperapi_keys=sapi_keys)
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
        "⚡ <b>AJIOPULSE PRO</b>  ·  <i>Live Ajio Tracker</i>\n"
        f"<blockquote>"
        f"📦 <b>Tracked:</b> {watch_count}   |   🔔 <b>Alerts:</b> {alert_count}\n"
        f"🚀 <b>ScraperAPI Pool:</b> {sapi_badge}\n"
        f"🍪 <b>Ajio Cookies:</b> {cookie_badge}\n"
        f"⏱️ <b>Default Speed:</b> Every <b>{interval}m</b>\n"
        f"🧾 <b>Charges:</b> Delivery FREE (with coupon / ≥₹{free_min}) · Platform ₹{p_fee}"
        f"</blockquote>\n"
        "👇 Koi bhi <b>Ajio App ya Web link</b> paste karein (ek saath 25 links tak)!"
    )


def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [styled_btn("📋 Watchlist", callback_data="menu:list", style="primary"),
             styled_btn("🔔 Manage Alerts", callback_data="menu:alerts", style="primary")],
            [styled_btn("⚡ Check All Live", callback_data="menu:checknow", style="success"),
             styled_btn("⏱️ Check Speed", callback_data="menu:speed", style="primary")],
            [styled_btn("⚙️ Settings (APIs & Cookies)", callback_data="menu:settings", style="success")],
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
        "⚙️ <b>SETTINGS &amp; CONFIGURATION</b>\n"
        f"<blockquote>"
        f"🚀 <b>ScraperAPI Pool:</b> {len(sapi_keys)} / {MAX_API_KEYS} key(s) (Auto-Rotate)\n"
        f"🍪 <b>Ajio Cookies:</b> {len(profs)} account(s) · Active: <code>{html.escape(active_ck)}</code>\n"
        f"⏱️ <b>Default Speed:</b> Every {interval} min\n"
        f"🧾 <b>Fees:</b> Delivery ₹{d_fee} (FREE with coupon / ≥₹{free_min}) | Platform ₹{p_fee}"
        f"</blockquote>"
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
            f"🚀 <b>SCRAPERAPI KEY POOL (0 / {MAX_API_KEYS})</b>\n"
            "<blockquote>Koi API key add nahi hai. Neeche <b>➕ Add API Key(s)</b> dabakar 1 ya zyada keys add karein.</blockquote>"
        )
    else:
        details = await check_all_scraperapi_credits(keys)
        total_rem = sum(d["remaining"] for d in details if d["ok"])
        total_lim = sum(d["limit"] for d in details if d["ok"])
        lines = []
        del_btns = []
        for idx, d in enumerate(details):
            dot = "🟢" if (d["ok"] and d["remaining"] > 0) else "🔴"
            lines.append(f"{dot} <b>#{idx + 1}</b> <code>{html.escape(d['masked'])}</code> — {html.escape(d['summary'])}")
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
            f"🚀 <b>SCRAPERAPI KEY POOL ({len(keys)} / {MAX_API_KEYS})</b>\n"
            f"<i>Auto-rotates across all keys &amp; skips exhausted keys automatically.</i>\n\n"
            f"<blockquote>" + "\n".join(lines) + "</blockquote>\n"
            f"💳 <b>Total Credits Left: {total_rem:,}</b> / {total_lim:,}"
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
            "🍪 <b>AJIO COOKIES MANAGER (0 Accounts)</b>\n"
            "<blockquote>Koi cookie account saved nahi hai. <b>➕ Add Cookies</b> dabakar ya sidha <code>.json</code> file bhejkar add karein.</blockquote>"
        )
    else:
        lines = []
        for idx, prof in enumerate(profs):
            is_act = (idx == active_idx)
            badge = "✅ Active" if is_act else "⚪ Saved"
            name = str(prof.get("name") or f"Account #{idx + 1}")
            cnt = len(prof.get("cookies") or [])
            lines.append(f"<b>#{idx + 1}</b> <code>{html.escape(name)}</code> ({cnt} cookies) — {badge}")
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
            f"🍪 <b>AJIO COOKIES MANAGER ({len(profs)} Account(s))</b>\n\n"
            f"<blockquote>" + "\n".join(lines) + "</blockquote>\n"
            "<i>Nayi .json file chat mein bhejne par wo list mein add ho jayegi.</i>"
        )
    rows.append([
        styled_btn("⬅️ Settings", callback_data="menu:settings", style="primary"),
        styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary"),
    ])
    return text, InlineKeyboardMarkup(rows)


def _receipt_line(label: str, value: str, width: int = 24) -> str:
    gap = max(1, width - len(label) - len(value))
    return f"{label}{' ' * gap}{value}"


def format_product_card(p: Product, db=None, selected_coupon: str = "") -> str:
    sizes = json.loads(p.sizes_json or "[]")
    coupons = json.loads(p.coupons_json or "[]")
    is_oos = is_product_out_of_stock(sizes)
    checked_ist = datetime.now(IST).strftime("%I:%M %p IST")

    # 1) OUT OF STOCK CARD (No fake checkout bill!)
    if is_oos:
        out_txt = ", ".join(s["size"] for s in sizes[:10])
        price_line = f"MRP: <b>₹{p.mrp:,}</b>"
        if p.current_price and p.current_price != p.mrp:
            price_line += f"  |  Last Price: ₹{p.current_price:,}"
        return (
            f"🛍️ <b>{html.escape(p.brand.upper())}</b> — {html.escape(p.title[:65])}\n"
            f"{price_line}\n\n"
            f"<blockquote>"
            f"🚫 <b>CURRENTLY OUT OF STOCK</b>\n"
            f"👟 <b>Sold Out Sizes:</b> {html.escape(out_txt)}\n"
            f"🔔 <i>Neeche 'Notify Back in Stock' dabakar alert lagayein — stock aate hi turant message milega!</i>"
            f"</blockquote>\n"
            f"<i>🕒 Checked: {checked_ist}</i>"
        )

    # 2) IN-STOCK CARD WITH CLEAN 24-CHAR RECEIPT (zero line-wrap on mobile)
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
        size_line = f"👟 <b>In Stock:</b> <code>{html.escape(in_txt)}</code>  ·  <b>Out:</b> {html.escape(out_txt)}"
    else:
        size_line = "👟 <b>Sizes:</b> Check on Ajio"

    deal_badge = "  🔥" if p.discount_pct >= 50 else ("  ✨" if p.discount_pct >= 30 else "")
    sep = "─" * 24
    sp_val = f"₹{bill['selling_price']:,}"
    rec_rows = [
        "<b>🧾 AJIO ORDER BILL</b>",
        f"<code>{sep}</code>",
        f"<code>{html.escape(_receipt_line('Selling Price', sp_val, 24))}</code>",
    ]
    if bill["best_coupon_code"] and bill["best_coupon_savings"] > 0:
        c_lbl = f"Coupon ({bill['best_coupon_code'][:8]})"
        sav_val = f"-₹{bill['best_coupon_savings']:,}"
        rec_rows.append(f"<code>{html.escape(_receipt_line(c_lbl, sav_val, 24))}</code>")
    else:
        rec_rows.append(f"<code>{html.escape(_receipt_line('Coupon', 'None', 24))}</code>")

    deliv_val = "FREE" if bill["delivery_fee"] == 0 else f"₹{bill['delivery_fee']}"
    rec_rows.append(f"<code>{html.escape(_receipt_line('Delivery Fee', deliv_val, 24))}</code>")

    if bill["platform_fee"] > 0:
        plat_val = f"₹{bill['platform_fee']}"
        rec_rows.append(f"<code>{html.escape(_receipt_line('Platform Fee', plat_val, 24))}</code>")

    fp_val = f"₹{bill['final_payable']:,}"
    rec_rows.extend([
        f"<code>{sep}</code>",
        f"<b><code>{html.escape(_receipt_line('FINAL PAYABLE', fp_val, 24))}</code></b>",
    ])
    receipt_block = "<blockquote>" + "\n".join(rec_rows) + "</blockquote>"

    return (
        f"🛍️ <b>{html.escape(p.brand.upper())}</b> — {html.escape(p.title[:65])}\n"
        f"MRP: <s>₹{p.mrp:,}</s>  |  <b>Live: ₹{p.current_price:,}</b> <i>({p.discount_pct}% OFF)</i>{deal_badge}\n\n"
        f"{size_line}\n\n"
        f"{receipt_block}\n"
        f"<i>🕒 Checked: {checked_ist}</i>"
    )


def product_keyboard(p: Product) -> InlineKeyboardMarkup:
    sizes = json.loads(p.sizes_json or "[]")
    is_oos = is_product_out_of_stock(sizes)
    if is_oos:
        return InlineKeyboardMarkup(
            [
                [styled_btn("🔔 Notify Back in Stock", callback_data=f"al_start:{p.id}", style="success")],
                [styled_btn("📸 Web Screenshot", callback_data=f"shot:{p.id}", style="primary"),
                 styled_btn("🔄 Refresh Live", callback_data=f"refresh:{p.id}", style="primary")],
                [styled_btn("🛒 View on Ajio", url=p.url, style="primary")],
                [styled_btn("🗑️ Untrack", callback_data=f"untrack:{p.id}", style="danger"),
                 styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")],
            ]
        )
    return InlineKeyboardMarkup(
        [
            [styled_btn("🎟️ Change Coupon", callback_data=f"bill:{p.id}", style="primary"),
             styled_btn("📸 Web Screenshot", callback_data=f"shot:{p.id}", style="primary")],
            [styled_btn("🔔 Set Alert", callback_data=f"al_start:{p.id}", style="success"),
             styled_btn("🔄 Refresh Live", callback_data=f"refresh:{p.id}", style="primary")],
            [styled_btn("🛒 Buy on Ajio", url=p.url, style="success")],
            [styled_btn("🗑️ Untrack", callback_data=f"untrack:{p.id}", style="danger"),
             styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")],
        ]
    )


async def _send_product_card(bot, chat_id: int, p: Product, db, selected_coupon: str = "", delete_msg=None):
    caption = format_product_card(p, db=db, selected_coupon=selected_coupon)
    kb = product_keyboard(p)
    img = _upgrade_ajio_image_hd(p.image_url or "")
    if img.startswith("http"):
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
        await delete_msg.edit_text(caption, parse_mode=ParseMode.HTML, reply_markup=kb)
    else:
        await bot.send_message(chat_id=chat_id, text=caption, parse_mode=ParseMode.HTML, reply_markup=kb)


async def _edit_card(msg, text: str, reply_markup: InlineKeyboardMarkup):
    try:
        if msg.photo:
            await msg.edit_caption(caption=text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
        else:
            await msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
    except Exception as exc:
        if "not modified" not in str(exc).lower():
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
        f"🔔 <b>{step_lbl}</b>\n"
        f"🛍️ {html.escape(p.brand)} — {html.escape(p.title[:45])}\n"
        f"MRP: ₹{p.mrp:,} · Live: ₹{p.current_price:,}\n\n"
        f"• <b>Any Price</b> = stock/size aate hi us time ke price par notify karega.\n"
        f"• Ya apna <b>Custom Price</b> number sidha type kar dein (e.g. <code>450</code>):",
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
        sz = str(s.get("size") or "").strip().replace(":", "")
        if not sz:
            continue
        dot = "🟢" if s.get("in_stock") else "🔴"
        sz_btns.append(
            styled_btn(
                f"{dot} {sz}",
                callback_data=f"{prefix}:{sz[:18]}",
                style="primary",
            )
        )
    for i in range(0, len(sz_btns), 3):
        rows.append(sz_btns[i : i + 3])
    rows.append([styled_btn("❌ Cancel", callback_data="cfg:cancel", style="danger")])

    step_lbl = "Edit Target Size" if edit_aid else "Step 2/3 — Size chunein"
    await reply_fn(
        f"🔔 <b>{step_lbl}</b>\n"
        f"🛍️ {html.escape(p.brand)} — {html.escape(p.title[:45])}\n"
        f"💰 Price: <b>{_fmt_price_cond(target_price)}</b>\n\n"
        f"<i>🟢 = In Stock · 🔴 = Out of Stock</i>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def _prompt_alert_time_step(reply_fn, chat_id: int, p: Product, target_price: int, target_size: str, edit_aid: int = 0):
    PENDING_INPUT[chat_id] = {
        "mode": "alert_time",
        "product_id": p.id,
        "target_price": target_price,
        "target_size": target_size,
        "edit_aid": edit_aid,
    }
    prefix = f"al_et:{edit_aid}" if edit_aid else f"al_save:{p.id}:{target_price}:{target_size}"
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
        f"⏱️ <b>{step_lbl}</b>\n"
        f"🛍️ {html.escape(p.brand)} — {html.escape(p.title[:45])}\n"
        f"💰 Price: <b>{_fmt_price_cond(target_price)}</b> · 👟 <b>{_fmt_size_cond(target_size)}</b>\n\n"
        f"Button select karein ya <b>Custom Minutes</b> type karein (e.g. <code>2</code> ya <code>10</code>):",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


def _render_single_alert_manager(a: Alert) -> Tuple[str, InlineKeyboardMarkup]:
    p = a.product
    pname = f"{p.brand} — {p.title[:45]}" if p else f"Product #{a.product_id}"
    status = "🟢 Active" if a.is_active else "⏸️ Paused"
    mins = a.check_interval_min or 5
    text = (
        f"🔔 <b>MANAGE ALERT #{a.id}</b>\n"
        f"<blockquote>"
        f"🛍️ <b>{html.escape(pname)}</b>\n"
        f"💰 <b>Price:</b> {_fmt_price_cond(a.target_price)}\n"
        f"👟 <b>Size:</b> {html.escape(_fmt_size_cond(a.target_size))}\n"
        f"⏱️ <b>Check Every:</b> {mins} min\n"
        f"📡 <b>Status:</b> {status}"
        f"</blockquote>"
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


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update.effective_chat.id):
        await update.message.reply_text("⛔ Admin only.")
        return
    await update.message.reply_text(settings_menu_text(), parse_mode=ParseMode.HTML, reply_markup=settings_menu_keyboard())


async def cmd_setkey(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not _is_admin(chat_id):
        await update.message.reply_text("⛔ Admin only.")
        return
    args = context.args or []
    if not args:
        PENDING_INPUT[chat_id] = {"mode": "scraperapi_add"}
        await update.message.reply_text(
            f"🚀 Apna <b>ScraperAPI Key</b> paste karein (multiple keys new line mein bhej sakte hain — max {MAX_API_KEYS}):",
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
        await update.message.reply_text("⛔ Admin only.")
        return
    wait = await update.message.reply_text("🧪 Saari API keys ke live credits check ho rahe hain...")
    db = SessionLocal()
    try:
        text, kb = await _render_api_manager(db)
    finally:
        db.close()
    await wait.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    PENDING_INPUT.pop(update.effective_chat.id, None)
    await update.message.reply_text(
        "❌ Cancelled.",
        reply_markup=InlineKeyboardMarkup([[styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")]]),
    )


async def cmd_setinterval(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args or []
    if len(args) != 1 or not args[0].isdigit():
        await update.message.reply_text("Usage: <code>/setinterval 5</code>", parse_mode=ParseMode.HTML)
        return
    mins = max(1, min(1440, int(args[0])))
    db = SessionLocal()
    try:
        set_setting(db, "check_interval_minutes", str(mins))
    finally:
        db.close()
    await update.message.reply_text(f"✅ Default auto-check speed set to every <b>{mins} min</b>!", parse_mode=ParseMode.HTML)


async def cmd_setfees(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args or []
    if len(args) != 3:
        await update.message.reply_text("Usage: <code>/setfees 49 799 23</code>", parse_mode=ParseMode.HTML)
        return
    try:
        d_fee, free_min, p_fee = int(args[0]), int(args[1]), int(args[2])
    except ValueError:
        await update.message.reply_text("Numbers daalein, e.g. /setfees 49 799 23")
        return
    db = SessionLocal()
    try:
        set_setting(db, "delivery_fee", str(d_fee))
        set_setting(db, "free_delivery_min", str(free_min))
        set_setting(db, "platform_fee", str(p_fee))
    finally:
        db.close()
    await update.message.reply_text(f"✅ Fees updated! Delivery ₹{d_fee} (FREE with coupon / ≥ ₹{free_min}) | Platform ₹{p_fee}")


async def _send_watchlist(chat_id: int, reply_fn):
    db = SessionLocal()
    try:
        watches = db.query(UserWatch).filter(UserWatch.chat_id == chat_id).all()
        if not watches:
            await reply_fn(
                "Abhi koi product tracked nahi hai. Koi bhi Ajio app ya web link paste karein!",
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
            if is_product_out_of_stock(sizes):
                st = "🚫 Out of Stock"
                btn_lbl = f"🚫 {p.brand} · OOS"
            else:
                st = f"Live ₹{p.current_price:,} → <b>Final ₹{p.final_payable:,}</b>"
                btn_lbl = f"🔍 {p.brand} · ₹{p.final_payable:,}"
            lines.append(f"{idx}. <b>{html.escape(p.brand)}</b> — {html.escape(p.title[:38])}\n   {st}")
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
                "Koi alert set nahi hai. Kisi bhi product card par <b>🔔 Set Alert</b> dabayein!",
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
            lines.append(f"{dot} <b>{html.escape(pname)}</b>\n   {html.escape(cond)}")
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
            await bot.send_message(chat_id, "Export ke liye koi product tracked nahi hai.")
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
        await bot.send_document(chat_id=chat_id, document=data, caption="📊 AjioPulse Watchlist CSV")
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
            await bot.send_message(chat_id, "LaTeX report ke liye koi product tracked nahi hai.")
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
        await bot.send_document(chat_id=chat_id, document=data, caption="📄 AjioPulse LaTeX (.tex) Report")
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
    await update.message.reply_text("⏳ Live Ajio price, stock, size & coupon check chal raha hai...")
    count = await run_scheduled_checks(context, force_all=True)
    await update.message.reply_text(f"✅ Check complete! {count} product(s) updated.")


async def cmd_debug_last(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update.effective_chat.id):
        await update.message.reply_text("⛔ Admin only.")
        return
    if not LAST_RAW_DEBUG:
        await update.message.reply_text("Abhi tak koi live fetch nahi hua. Pehle koi Ajio link bhejein.")
        return
    payload = json.dumps(LAST_RAW_DEBUG, indent=2, default=str)[:3500]
    await update.message.reply_text(
        f"🛠️ <b>Last Live Fetch Debug:</b>\n<blockquote><code>{html.escape(payload)}</code></blockquote>",
        parse_mode=ParseMode.HTML,
    )


# ==================== MESSAGE HANDLERS ====================
async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    if not doc or not (doc.file_name or "").endswith(".json"):
        return
    if not _is_admin(update.effective_chat.id):
        await update.message.reply_text("⛔ Admin only.")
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
            f"✅ <b>Cookie Account #{idx + 1} added</b> ({len(cookies)} cookies · Total: {total})\n\n" + text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
    except Exception as exc:
        await update.message.reply_text(f"❌ Invalid cookies JSON: {exc}")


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
                await update.message.reply_text("❌ Valid ScraperAPI key paste karein (ya /cancel karein).")
                return
            wait = await update.message.reply_text(f"🧪 {len(raw_keys)} key(s) add aur verify ho rahi hain...")
            db = SessionLocal()
            try:
                _, added_cnt = _add_scraperapi_keys(db, raw_keys)
                mgr_text, kb = await _render_api_manager(db)
            finally:
                db.close()
            await wait.edit_text(
                f"✅ <b>{added_cnt} new API key(s) added!</b>\n\n" + mgr_text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
            return

        if mode == "fees":
            nums = re.findall(r"\d+", text)
            if len(nums) != 3:
                await update.message.reply_text("❌ 3 numbers bhejein: `delivery_fee free_min platform_fee` (e.g. `49 799 23`)", parse_mode=ParseMode.MARKDOWN)
                return
            db = SessionLocal()
            try:
                set_setting(db, "delivery_fee", nums[0])
                set_setting(db, "free_delivery_min", nums[1])
                set_setting(db, "platform_fee", nums[2])
            finally:
                db.close()
            await update.message.reply_text(f"✅ Fees updated! Delivery ₹{nums[0]} (FREE with coupon / ≥ ₹{nums[1]}) | Platform ₹{nums[2]}")
            return

        if mode == "custom_speed":
            digits = re.sub(r"[^\d]", "", text)
            if not digits:
                PENDING_INPUT[chat_id] = state_obj
                await update.message.reply_text("❌ Valid minutes type karein (1–1440), e.g. `10`:", parse_mode=ParseMode.MARKDOWN)
                return
            mins = max(1, min(1440, int(digits)))
            db = SessionLocal()
            try:
                set_setting(db, "check_interval_minutes", str(mins))
            finally:
                db.close()
            await update.message.reply_text(
                f"✅ Default Check Speed updated: <b>Every {mins} min!</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=speed_keyboard(mins),
            )
            return

        if mode == "alert_price":
            digits = re.sub(r"[^\d]", "", text)
            if not digits:
                PENDING_INPUT[chat_id] = state_obj
                await update.message.reply_text("❌ Valid price number type karein (e.g. `450`) ya /cancel karein.", parse_mode=ParseMode.MARKDOWN)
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
                        await update.message.reply_text("✅ <b>Price updated!</b>\n\n" + t_msg, parse_mode=ParseMode.HTML, reply_markup=kb)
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
                await update.message.reply_text("❌ Valid minutes type karein (1–1440), e.g. `5` ya `10`:", parse_mode=ParseMode.MARKDOWN)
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
                        await update.message.reply_text(f"✅ <b>Check time updated ({mins} min)!</b>\n\n" + t_msg, parse_mode=ParseMode.HTML, reply_markup=kb)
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
                        await update.message.reply_text("✅ <b>Alert Saved!</b>\n\n" + t_msg, parse_mode=ParseMode.HTML, reply_markup=kb)
            finally:
                db.close()
            return

    # 2) Single or Bulk Ajio URL Tracking (supports ajioapps.onelink.me + ajio.com)
    urls = extract_all_ajio_urls(text)
    if not urls:
        await update.message.reply_text(
            "Koi bhi <b>Ajio App ya Web link</b> paste karein (ya /start dabakar menu kholein):",
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_keyboard(),
        )
        return

    urls = urls[:25]
    status_msg = await update.message.reply_text(
        f"🔎 <b>{len(urls)} Ajio link(s)</b> mile! Live stock, price, sizes &amp; coupons fetch ho rahe hain...",
        parse_mode=ParseMode.HTML,
    )

    db = SessionLocal()
    success, failed = [], []
    try:
        for url in urls:
            try:
                prod = await upsert_and_scrape_product(db, url, chat_id=chat_id)
                success.append(prod)
            except Exception as exc:
                failed.append((url, str(exc)))
            if len(urls) > 1:
                await asyncio.sleep(1.0)
        sapi_keys = _get_scraperapi_keys(db)
    finally:
        db.close()

    if len(urls) == 1 and success:
        p = success[0]
        db2 = SessionLocal()
        try:
            sel = SELECTED_COUPON.get((chat_id, p.id), "")
            await _send_product_card(context.bot, chat_id, p, db2, selected_coupon=sel, delete_msg=status_msg)
        finally:
            db2.close()
        # Pre-warm screenshot in background so tapping Web Screenshot is instant!
        asyncio.create_task(_prewarm_screenshot_bg(p.url, sapi_keys))
        return

    lines = [f"<b>✅ Track Complete ({len(success)}/{len(urls)} added):</b>\n"]
    buttons = []
    for p in success:
        sizes_arr = json.loads(p.sizes_json or "[]")
        if is_product_out_of_stock(sizes_arr):
            lines.append(f"• <b>{html.escape(p.brand)}</b> — {html.escape(p.title[:35])} | 🚫 <b>Out of Stock</b>")
            buttons.append([styled_btn(f"🚫 {p.brand} · OOS", callback_data=f"open:{p.id}", style="primary")])
        else:
            lines.append(f"• <b>{html.escape(p.brand)}</b> — {html.escape(p.title[:35])} | Final: <b>₹{p.final_payable:,}</b>")
            buttons.append([styled_btn(f"🔍 {p.brand} · ₹{p.final_payable:,}", callback_data=f"open:{p.id}", style="primary")])
    if failed:
        lines.append(f"\n⚠️ <b>Failed ({len(failed)}):</b> {html.escape(failed[0][1][:220])}")
        buttons.append([styled_btn("⚙️ Open Settings", callback_data="menu:settings", style="success")])
    buttons.append([styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")])
    await status_msg.edit_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons[:14]))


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
            lines.append(f"• <code>{esc_code}</code> — <b>FREE Delivery</b> ✅")
        elif ev["eligible"] and ev["savings"] > 0:
            fp = max(0, p.current_price - ev["savings"]) + bill["platform_fee"]
            is_active = (code.upper() == active_code)
            mark = "✅ " if is_active else "• "
            lines.append(f"{mark}<code>{esc_code}</code> (-₹{ev['savings']:,}) → <b>Final ₹{fp:,}</b>")
            coupon_btns.append(
                styled_btn(
                    f"{'✅ ' if is_active else '🎟️ '}{code} · ₹{fp:,}",
                    callback_data=f"apply_c:{p.id}:{code[:24]}",
                    style="success" if is_active else "primary",
                )
            )
        elif not ev["eligible"]:
            lines.append(f"• ❌ <code>{esc_code}</code> — Min ₹{ev['min_purchase']:,} <i>(Not Applicable)</i>")
            coupon_btns.append(
                styled_btn(
                    f"🔒 {code} (Min ₹{ev['min_purchase']:,})",
                    callback_data=f"apply_c:{p.id}:{code[:24]}",
                    style="danger",
                )
            )

    body = "\n".join(lines[:7]) if lines else "• Is product par koi active coupon nahi hai."
    note = f"\n⚠️ <i>{html.escape(bill['coupon_note'])}</i>" if bill["coupon_note"] else ""
    deliv_s = "FREE" if bill["delivery_fee"] == 0 else f"₹{bill['delivery_fee']}"
    plat_s = f" · Platform ₹{bill['platform_fee']}" if bill["platform_fee"] > 0 else ""

    msg = (
        f"🎟️ <b>SELECT COUPON</b> — {html.escape(p.brand)}\n"
        f"<i>Price ₹{p.current_price:,} · Delivery {deliv_s}{plat_s}</i>\n\n"
        f"<blockquote>{body}</blockquote>"
        f"{note}\n"
        f"💳 <b>Selected Final: ₹{bill['final_payable']:,}</b>"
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


# ==================== CALLBACK HANDLER ====================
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
            sub = parts[1]
            if sub == "cancel":
                PENDING_INPUT.pop(chat_id, None)
                await q.message.reply_text("❌ Cancelled.", reply_markup=InlineKeyboardMarkup([[styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")]]))
                return
            if not _is_admin(chat_id):
                await q.message.reply_text("⛔ Admin only.")
                return

            if sub == "api_menu":
                wait = await q.message.reply_text("🧪 Saari API keys ke live credits check ho rahe hain...")
                text, kb = await _render_api_manager(db)
                await wait.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            elif sub == "api_add":
                PENDING_INPUT[chat_id] = {"mode": "scraperapi_add"}
                await q.message.reply_text(
                    f"🚀 Apna <b>ScraperAPI Key</b> paste karein (multiple keys new line mein bhej sakte hain — max {MAX_API_KEYS}):",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[styled_btn("❌ Cancel", callback_data="cfg:cancel", style="danger")]]),
                )
            elif sub == "api_del":
                idx = int(parts[2])
                removed = _remove_scraperapi_key(db, idx)
                text, kb = await _render_api_manager(db)
                prefix = f"🗑️ <b>Removed Key #{idx + 1}</b> (<code>{html.escape(mask_api_key(removed or ''))}</code>)\n\n" if removed else ""
                await _edit_card(q.message, prefix + text, kb)
            elif sub == "api_clear":
                _clear_scraperapi_keys(db)
                text, kb = await _render_api_manager(db)
                await _edit_card(q.message, "🧹 <b>All API Keys removed!</b>\n\n" + text, kb)
            elif sub == "cookie_menu":
                text, kb = _render_cookie_manager()
                await q.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            elif sub == "cookie_add":
                await q.message.reply_text(
                    "🍪 Apni Ajio <code>.json</code> cookie file yahin chat mein attach/send karein — wo automatically Cookie Accounts list mein add ho jayegi!",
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
                prefix = f"🗑️ <b>Removed:</b> <code>{html.escape(removed_name)}</code>\n\n" if removed_name else ""
                await _edit_card(q.message, prefix + text, kb)
            elif sub == "ck_clear":
                clear_cookies()
                text, kb = _render_cookie_manager()
                await _edit_card(q.message, "🧹 <b>All Cookies removed!</b>\n\n" + text, kb)
            elif sub == "fees":
                PENDING_INPUT[chat_id] = {"mode": "fees"}
                await q.message.reply_text(
                    "🚚 3 numbers bhejein: <code>delivery_fee free_min platform_fee</code>\nExample: <code>49 799 23</code>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[styled_btn("❌ Cancel", callback_data="cfg:cancel", style="danger")]]),
                )

        elif action == "menu":
            sub = parts[1]
            if sub == "home":
                await q.message.reply_text(main_menu_text(chat_id), parse_mode=ParseMode.HTML, reply_markup=main_menu_keyboard())
            elif sub == "settings":
                if not _is_admin(chat_id):
                    await q.message.reply_text("⛔ Admin only.")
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
                await q.message.reply_text("⏳ Checking all tracked Ajio products live...")
                cnt = await run_scheduled_checks(context, force_all=True)
                await q.message.reply_text(f"✅ Done! {cnt} product(s) refreshed.")
            elif sub == "speed":
                cur = _get_interval_minutes(db)
                await q.message.reply_text(f"⏱️ <b>Default Auto-Check Speed</b>\nCurrent: <b>Every {cur} min</b>", parse_mode=ParseMode.HTML, reply_markup=speed_keyboard(cur))

        elif action == "speed":
            if parts[1] == "custom":
                PENDING_INPUT[chat_id] = {"mode": "custom_speed"}
                await q.message.reply_text(
                    "⏱️ Apna custom check interval <b>minutes</b> mein type karein (e.g. <code>2</code>, <code>10</code>, <code>45</code>):",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[styled_btn("❌ Cancel", callback_data="cfg:cancel", style="danger")]]),
                )
            else:
                mins = max(1, int(parts[1]))
                set_setting(db, "check_interval_minutes", str(mins))
                await q.message.edit_text(f"✅ <b>Default Check Speed Updated: Every {mins} min!</b>", parse_mode=ParseMode.HTML, reply_markup=speed_keyboard(mins))

        elif action == "open":
            p = db.query(Product).filter(Product.id == int(parts[1])).first()
            if p:
                sel = SELECTED_COUPON.get((chat_id, p.id), "")
                await _send_product_card(context.bot, chat_id, p, db, selected_coupon=sel)

        elif action == "refresh":
            p = db.query(Product).filter(Product.id == int(parts[1])).first()
            if p:
                try:
                    p = await upsert_and_scrape_product(db, p.url, chat_id=chat_id)
                    sel = SELECTED_COUPON.get((chat_id, p.id), "")
                    await _edit_card(q.message, format_product_card(p, db=db, selected_coupon=sel), product_keyboard(p))
                except Exception as exc:
                    await q.message.reply_text(f"❌ Refresh error: {exc}")

        elif action == "bill":
            p = db.query(Product).filter(Product.id == int(parts[1])).first()
            if not p:
                return
            sel = SELECTED_COUPON.get((chat_id, p.id), "")
            msg, kb = _render_bill_card_and_kb(p, db, selected_coupon=sel)
            await _edit_card(q.message, msg, kb)

        elif action == "apply_c":
            pid = int(parts[1])
            code = parts[2] if len(parts) > 2 else ""
            p = db.query(Product).filter(Product.id == pid).first()
            if not p:
                return
            SELECTED_COUPON[(chat_id, pid)] = code
            msg, kb = _render_bill_card_and_kb(p, db, selected_coupon=code)
            await _edit_card(q.message, msg, kb)

        elif action == "back_p":
            pid = int(parts[1])
            p = db.query(Product).filter(Product.id == pid).first()
            if not p:
                return
            sel = SELECTED_COUPON.get((chat_id, pid), "")
            await _edit_card(q.message, format_product_card(p, db=db, selected_coupon=sel), product_keyboard(p))

        elif action == "shot":
            pid = int(parts[1])
            p = db.query(Product).filter(Product.id == pid).first()
            if not p:
                return
            wait = await q.message.reply_text("📸 Live Ajio web screenshot fetch ho raha hai (fast mode)...")
            sapi_keys = _get_scraperapi_keys(db)
            png, err = await fetch_ajio_page_screenshot(p.url, scraperapi_keys=sapi_keys)
            if png:
                await q.message.reply_photo(
                    photo=io.BytesIO(png),
                    caption=f"📸 Live Ajio Web Screenshot — {p.brand}",
                )
                try:
                    await wait.delete()
                except Exception:
                    pass
            else:
                await wait.edit_text(f"❌ Screenshot error: {err}")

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
                await _prompt_alert_size_step(q.message.edit_text, p, target)

        elif action == "al_sz":
            pid, target, sz = int(parts[1]), int(parts[2]), parts[3]
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                await _prompt_alert_time_step(q.message.edit_text, chat_id, p, target, sz)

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
                db.refresh(al)
                t_msg, kb = _render_single_alert_manager(al)
                await q.message.edit_text("✅ <b>Alert Saved!</b>\n\n" + t_msg, parse_mode=ParseMode.HTML, reply_markup=kb)

        # --- MANAGE EXISTING ALERTS (EDIT PRICE / SIZE / TIME / PAUSE) ---
        elif action == "al_mg":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                t_msg, kb = _render_single_alert_manager(al)
                await q.message.reply_text(t_msg, parse_mode=ParseMode.HTML, reply_markup=kb)

        elif action == "al_mg_p":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al and al.product:
                await _prompt_alert_price_step(q.message.edit_text, chat_id, al.product, edit_aid=aid)

        elif action == "al_ep":
            aid, target = int(parts[1]), int(parts[2])
            PENDING_INPUT.pop(chat_id, None)
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                al.target_price = target
                db.commit()
                db.refresh(al)
                t_msg, kb = _render_single_alert_manager(al)
                await q.message.edit_text("✅ <b>Price updated!</b>\n\n" + t_msg, parse_mode=ParseMode.HTML, reply_markup=kb)

        elif action == "al_mg_s":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al and al.product:
                await _prompt_alert_size_step(q.message.edit_text, al.product, al.target_price or 0, edit_aid=aid)

        elif action == "al_es":
            aid, sz = int(parts[1]), parts[2]
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                al.target_size = sz
                db.commit()
                db.refresh(al)
                t_msg, kb = _render_single_alert_manager(al)
                await q.message.edit_text("✅ <b>Size updated!</b>\n\n" + t_msg, parse_mode=ParseMode.HTML, reply_markup=kb)

        elif action == "al_mg_t":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al and al.product:
                await _prompt_alert_time_step(q.message.edit_text, chat_id, al.product, al.target_price or 0, al.target_size or "ALL", edit_aid=aid)

        elif action == "al_et":
            aid, mins = int(parts[1]), max(1, int(parts[2]))
            PENDING_INPUT.pop(chat_id, None)
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                al.check_interval_min = mins
                db.commit()
                db.refresh(al)
                t_msg, kb = _render_single_alert_manager(al)
                await q.message.edit_text(f"✅ <b>Check time updated ({mins} min)!</b>\n\n" + t_msg, parse_mode=ParseMode.HTML, reply_markup=kb)

        elif action == "al_tog":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                al.is_active = not al.is_active
                db.commit()
                db.refresh(al)
                t_msg, kb = _render_single_alert_manager(al)
                await q.message.edit_text(t_msg, parse_mode=ParseMode.HTML, reply_markup=kb)

        elif action == "untrack":
            pid = int(parts[1])
            db.query(UserWatch).filter(UserWatch.chat_id == chat_id, UserWatch.product_id == pid).delete()
            db.query(Alert).filter(Alert.chat_id == chat_id, Alert.product_id == pid).delete()
            db.commit()
            await q.message.reply_text("🗑️ Product aur uske alerts remove kar diye gaye hain.")

        elif action == "del_al":
            aid = int(parts[1])
            db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).delete()
            db.commit()
            await q.message.edit_text("❌ Alert delete ho gaya.", reply_markup=InlineKeyboardMarkup([[styled_btn("🔔 All Alerts", callback_data="menu:alerts", style="primary")]]))
    finally:
        db.close()


# ==================== SMART PER-ALERT BACKGROUND MONITOR ====================
async def run_scheduled_checks(context: ContextTypes.DEFAULT_TYPE, force_all: bool = False) -> int:
    db = SessionLocal()
    checked = 0
    now = datetime.now(timezone.utc)
    try:
        global_interval = _get_interval_minutes(db)
        products = db.query(Product).all()
        for prod in products:
            active_alerts = db.query(Alert).filter(Alert.product_id == prod.id, Alert.is_active == True).all()
            if not force_all:
                # Determine due interval: fastest active alert on this product, or global default
                intervals = [a.check_interval_min for a in active_alerts if a.check_interval_min and a.check_interval_min > 0]
                due_min = min(intervals) if intervals else global_interval
                if prod.last_checked_at:
                    last_chk = prod.last_checked_at.replace(tzinfo=timezone.utc) if prod.last_checked_at.tzinfo is None else prod.last_checked_at
                    if (now - last_chk) < timedelta(minutes=due_min):
                        continue

            try:
                prod = await upsert_and_scrape_product(db, prod.url)
                checked += 1
            except Exception as exc:
                logger.warning("Failed checking SKU %s: %s", prod.sku, exc)
                continue

            sizes = json.loads(prod.sizes_json or "[]")
            is_oos = is_product_out_of_stock(sizes)
            in_stock_sizes = {s["size"] for s in sizes if s.get("in_stock")}
            alerts = db.query(Alert).filter(Alert.product_id == prod.id, Alert.is_active == True).all()

            for al in alerts:
                if al.last_triggered_at:
                    last_dt = al.last_triggered_at.replace(tzinfo=timezone.utc) if al.last_triggered_at.tzinfo is None else al.last_triggered_at
                    if (now - last_dt) < timedelta(hours=6):
                        continue

                # Never fire purchase alerts when product is completely out of stock
                if is_oos:
                    continue

                reason = ""
                if al.alert_type == "combo":
                    price_ok = (not al.target_price or al.target_price <= 0) or (prod.current_price <= al.target_price)
                    size_ok = (not al.target_size) or (al.target_size == "ALL") or (al.target_size in in_stock_sizes)
                    if price_ok and size_ok:
                        sz_txt = "In Stock" if (not al.target_size or al.target_size == "ALL") else f"Size {html.escape(al.target_size)} In Stock"
                        p_txt = f"Now ₹{prod.current_price:,}" if (not al.target_price or al.target_price <= 0) else f"₹{prod.current_price:,} (≤ ₹{al.target_price:,})"
                        reason = f"🔔 <b>ALERT MATCHED!</b> {p_txt} · {sz_txt}"
                elif al.alert_type == "price" and al.target_price and prod.current_price <= al.target_price:
                    reason = f"📉 <b>PRICE DROP ALERT!</b> Now ₹{prod.current_price:,} (Target ≤ ₹{al.target_price:,})"
                elif al.alert_type == "restock" and al.target_size and al.target_size in in_stock_sizes:
                    reason = f"👟 <b>SIZE BACK IN STOCK!</b> Size {html.escape(al.target_size)} available at ₹{prod.current_price:,}"

                if not reason:
                    continue

                msg = f"{reason}\n\n" + format_product_card(prod, db=db)
                try:
                    await context.bot.send_message(chat_id=al.chat_id, text=msg, parse_mode=ParseMode.HTML, reply_markup=product_keyboard(prod))
                    al.last_triggered_at = now
                    db.commit()
                except Exception as exc:
                    logger.warning("Failed sending alert to %s: %s", al.chat_id, exc)

            await asyncio.sleep(1.5)
    finally:
        db.close()
    return checked


async def post_init(app: Application) -> None:
    """Registers clean slash commands in Telegram's / menu button."""
    await app.bot.set_my_commands(
        [
            BotCommand("start", "Open AjioPulse Pro Dashboard"),
            BotCommand("list", "My Tracked Watchlist"),
            BotCommand("alerts", "Manage Alerts (Price, Size, Time)"),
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
