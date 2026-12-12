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
from typing import Dict, Optional, Set

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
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

from ajio_auth import ACTIVE_SESSIONS, AjioLoginSession
from chart_gen import generate_price_chart_png
from database import (
    Alert,
    PriceSnapshot,
    Product,
    SessionLocal,
    UserWatch,
    get_setting_int,
    init_db,
    set_setting,
)
from scraper import (
    DEFAULT_DELIVERY_FEE,
    DEFAULT_FREE_DELIVERY_MIN,
    DEFAULT_PLATFORM_FEE,
    calculate_final_bill,
    clear_cookies,
    extract_ajio_sku,
    extract_all_ajio_urls,
    fetch_ajio_product,
    load_saved_cookies,
    save_cookies,
)

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("ajiopulse-bot")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_TELEGRAM_ID = int(os.getenv("ADMIN_TELEGRAM_ID", "0") or "0")
DEFAULT_CHECK_INTERVAL_MINUTES = int(os.getenv("CHECK_INTERVAL_MINUTES", "5"))
RETENTION_DAYS = int(os.getenv("RETENTION_DAYS", "730"))

# Interactive chat states
PENDING_PRICE_INPUT: Dict[int, int] = {}
PENDING_LOGIN_PHONE: Set[int] = set()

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


def reschedule_monitor_job(app: Application, minutes: int) -> None:
    if not app.job_queue:
        return
    for job in app.job_queue.get_jobs_by_name("ajio_monitor"):
        job.schedule_removal()
    if minutes > 0:
        app.job_queue.run_repeating(
            run_scheduled_checks,
            interval=minutes * 60,
            first=min(60, minutes * 60),
            name="ajio_monitor",
        )
        logger.info("Scheduled ajio_monitor every %s minute(s)", minutes)


def _get_fee_config(db):
    return (
        get_setting_int(db, "delivery_fee", DEFAULT_DELIVERY_FEE),
        get_setting_int(db, "free_delivery_min", DEFAULT_FREE_DELIVERY_MIN),
        get_setting_int(db, "platform_fee", DEFAULT_PLATFORM_FEE),
    )


def _get_interval_minutes(db) -> int:
    return max(1, get_setting_int(db, "check_interval_minutes", DEFAULT_CHECK_INTERVAL_MINUTES))


# ==================== CORE SCRAPE & FORMATTERS ====================
async def upsert_and_scrape_product(db, url: str, chat_id: Optional[int] = None) -> Product:
    scraped = await fetch_ajio_product(url)
    final_url = scraped.get("resolved_url") or url
    sku = scraped.get("sku") or extract_ajio_sku(final_url)
    now = datetime.now(timezone.utc)

    delivery_cfg, free_min_cfg, platform_cfg = _get_fee_config(db)
    price = scraped["current_price"]
    mrp = scraped["mrp"]
    sizes = scraped.get("sizes", [])
    coupons = scraped.get("coupons", [])

    bill = calculate_final_bill(
        selling_price=price,
        coupons=coupons,
        delivery_fee_cfg=delivery_cfg,
        free_delivery_min=free_min_cfg,
        platform_fee_cfg=platform_cfg,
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
    finally:
        db.close()

    cookies_count = len(load_saved_cookies())
    cookie_badge = f"🟢 Logged In ({cookies_count} cookies)" if cookies_count > 0 else "🔴 Not Logged In"

    return (
        "🔥 <b>❰ AJIOPULSE PRO BOT ❱</b>\n"
        f"<blockquote>"
        f"📦 <b>Tracked Products:</b> {watch_count}\n"
        f"🔔 <b>Active Alerts:</b> {alert_count}\n"
        f"⏱️ <b>Auto-Check Speed:</b> Every <b>{interval} min</b>\n"
        f"🔐 <b>Ajio Account:</b> {cookie_badge}\n"
        f"🚚 <b>Fee Rules:</b> Delivery ₹{d_fee} (Free ₹{free_min}+) | Platform ₹{p_fee}"
        f"</blockquote>\n"
        "<blockquote expandable>"
        "<b>💡 QUICK GUIDE</b>\n"
        "• Pehle <b>🔐 Ajio Account Login (OTP)</b> dabakar apna mobile number + OTP se login karein.\n"
        "• Phir koi bhi Ajio link (ya ek saath <b>25 links bulk mein</b>) paste kar dein!\n"
        "• 2 Year (730D) price graph, coupons, delivery &amp; platform fee breakdown sab milega.\n"
        "• Fees change karein: <code>/setfees 99 799 19</code>"
        "</blockquote>"
    )


def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [styled_btn("🔐 Ajio Account Login (OTP)", callback_data="menu:login", style="success")],
            [styled_btn("📋 My Watchlist", callback_data="menu:list", style="primary"),
             styled_btn("🔔 Active Alerts", callback_data="menu:alerts", style="primary")],
            [styled_btn("⚡ Check All Prices Now", callback_data="menu:checknow", style="success")],
            [styled_btn("⏱️ Check Speed (1m–60m)", callback_data="menu:speed", style="primary")],
            [styled_btn("📊 Export CSV", callback_data="menu:csv", style="primary"),
             styled_btn("📄 Export LaTeX", callback_data="menu:latex", style="primary")],
        ]
    )


def format_product_card(p: Product) -> str:
    sizes = json.loads(p.sizes_json or "[]")
    coupons = json.loads(p.coupons_json or "[]")

    in_stock = [s["size"] for s in sizes if s.get("in_stock")]
    oos = [s["size"] for s in sizes if not s.get("in_stock")]
    size_block = ""
    if sizes:
        size_block = (
            f"\n<blockquote expandable>"
            f"<b>👟 SIZE AVAILABILITY</b>\n"
            f"✅ In Stock: {', '.join(in_stock) if in_stock else 'None'}\n"
            f"❌ Out of Stock: {', '.join(oos) if oos else 'None'}"
            f"</blockquote>"
        )

    coupon_line = (
        f"🎟️ <b>Best Coupon:</b> <code>{html.escape(p.best_coupon_code)}</code> (-₹{p.best_coupon_savings:,})"
        if p.best_coupon_code and p.best_coupon_savings > 0
        else (f"🎟️ <b>Offers Found:</b> {len(coupons)} (tap Final Bill)" if coupons else "🎟️ <b>Coupons:</b> None detected")
    )

    hike_line = "\n⚠️ <b>PRE-SALE PRICE HIKE DETECTED!</b>" if p.pre_sale_hike else ""
    deliv_txt = "FREE" if p.delivery_fee == 0 else f"₹{p.delivery_fee}"

    return (
        f"🛍️ <b>❰ {html.escape(p.brand.upper())} ❱</b>\n"
        f"<b>{html.escape(p.title)}</b>\n"
        f"<blockquote>"
        f"💰 <b>Price:</b> ₹{p.current_price:,}  <s>₹{p.mrp:,}</s> ({p.discount_pct}% OFF)\n"
        f"📉 <b>All-Time Low:</b> ₹{p.all_time_low:,}  |  <b>Avg:</b> ₹{p.avg_price:,}\n"
        f"{coupon_line}\n"
        f"🚚 <b>Delivery:</b> {deliv_txt}  |  <b>Platform Fee:</b> ₹{p.platform_fee}\n"
        f"💳 <b>FINAL CHECKOUT BILL: ₹{p.final_payable:,}</b>"
        f"{hike_line}"
        f"</blockquote>"
        f"{size_block}"
    )


def product_keyboard(p: Product) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                styled_btn("📉 Set Price Alert", callback_data=f"al_price:{p.id}", style="success"),
                styled_btn("👟 Size Alert", callback_data=f"al_size:{p.id}", style="success"),
            ],
            [
                styled_btn("🧾 Final Bill & Coupons", callback_data=f"bill:{p.id}", style="primary"),
                styled_btn("🔄 Refresh Live", callback_data=f"refresh:{p.id}", style="primary"),
            ],
            [
                styled_btn("📊 30D", callback_data=f"graph:{p.id}:30", style="primary"),
                styled_btn("📊 90D", callback_data=f"graph:{p.id}:90", style="primary"),
                styled_btn("📊 1Y", callback_data=f"graph:{p.id}:365", style="primary"),
                styled_btn("📊 2Y", callback_data=f"graph:{p.id}:730", style="primary"),
            ],
            [
                styled_btn("🛒 Open on Ajio", url=p.url, style="success"),
                styled_btn("🗑️ Untrack", callback_data=f"untrack:{p.id}", style="danger"),
            ],
            [styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")],
        ]
    )


def speed_keyboard(current_min: int) -> InlineKeyboardMarkup:
    opts = [(1, "⚡ 1 Min"), (2, "⚡ 2 Min"), (5, "🚀 5 Min"), (15, "⏱️ 15 Min"), (30, "🕐 30 Min"), (60, "🕐 60 Min")]
    row1 = [styled_btn(f"{'✅ ' if m == current_min else ''}{lbl}", callback_data=f"speed:{m}", style="success" if m == current_min else "primary") for m, lbl in opts[:3]]
    row2 = [styled_btn(f"{'✅ ' if m == current_min else ''}{lbl}", callback_data=f"speed:{m}", style="success" if m == current_min else "primary") for m, lbl in opts[3:]]
    return InlineKeyboardMarkup([row1, row2, [styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")]])


# ==================== LOGIN COMMANDS ====================
async def _prompt_ajio_login(chat_id: int, reply_fn):
    if not _is_admin(chat_id):
        await reply_fn("⛔ Sirf Admin apna Ajio account login kar sakta hai.")
        return
    old = ACTIVE_SESSIONS.pop(chat_id, None)
    if old:
        await old.close()
    PENDING_LOGIN_PHONE.add(chat_id)
    await reply_fn(
        "🔐 <b>❰ AJIO ACCOUNT OTP LOGIN ❱</b>\n"
        "<blockquote>Apna <b>10-digit Ajio mobile number</b> bhejein (e.g. <code>9876543210</code>).\n"
        "Bot Ajio par OTP bhejega, phir aap OTP reply kar dena!</blockquote>\n"
        "<i>(Cancel karne ke liye /cancel_login bhejein)</i>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[styled_btn("❌ Cancel Login", callback_data="login:cancel", style="danger")]]),
    )


async def cmd_login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _prompt_ajio_login(update.effective_chat.id, update.message.reply_text)


async def cmd_cancel_login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    PENDING_LOGIN_PHONE.discard(chat_id)
    sess = ACTIVE_SESSIONS.pop(chat_id, None)
    if sess:
        await sess.close()
    await update.message.reply_text("❌ Ajio login cancelled.", reply_markup=InlineKeyboardMarkup([[styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")]]))


async def cmd_logout_ajio(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not _is_admin(chat_id):
        await update.message.reply_text("⛔ Admin only command.")
        return
    clear_cookies()
    await update.message.reply_text("🔓 Saved Ajio cookies clear kar di gayi hain.", reply_markup=InlineKeyboardMarkup([[styled_btn("🔐 Login Again", callback_data="menu:login", style="success")]]))


# ==================== STANDARD COMMANDS ====================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        main_menu_text(update.effective_chat.id),
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu_keyboard(),
    )


async def cmd_setinterval(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args or []
    if len(args) != 1 or not args[0].isdigit():
        await update.message.reply_text("Usage: <code>/setinterval &lt;minutes&gt;</code> (e.g. <code>/setinterval 5</code>)", parse_mode=ParseMode.HTML)
        return
    mins = max(1, min(1440, int(args[0])))
    db = SessionLocal()
    try:
        set_setting(db, "check_interval_minutes", str(mins))
    finally:
        db.close()
    reschedule_monitor_job(context.application, mins)
    await update.message.reply_text(f"✅ Auto-check interval updated to every <b>{mins} minute(s)</b>!", parse_mode=ParseMode.HTML)


async def cmd_setfees(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args or []
    if len(args) != 3:
        await update.message.reply_text("Usage: <code>/setfees 99 799 19</code>", parse_mode=ParseMode.HTML)
        return
    try:
        d_fee, free_min, p_fee = int(args[0]), int(args[1]), int(args[2])
    except ValueError:
        await update.message.reply_text("Teeno values numbers hone chahiye.")
        return
    db = SessionLocal()
    try:
        set_setting(db, "delivery_fee", str(d_fee))
        set_setting(db, "free_delivery_min", str(free_min))
        set_setting(db, "platform_fee", str(p_fee))
    finally:
        db.close()
    await update.message.reply_text(f"✅ Fees updated! Delivery: ₹{d_fee} (Free ₹{free_min}+) | Platform Fee: ₹{p_fee}")


async def _send_watchlist(chat_id: int, reply_fn):
    db = SessionLocal()
    try:
        watches = db.query(UserWatch).filter(UserWatch.chat_id == chat_id).all()
        if not watches:
            await reply_fn("Abhi koi product tracked nahi hai. Koi bhi Ajio link paste karein!", reply_markup=InlineKeyboardMarkup([[styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")]]))
            return
        buttons = []
        lines = ["<b>📋 ❰ YOUR TRACKED AJIO WATCHLIST ❱</b>\n"]
        for idx, w in enumerate(watches, 1):
            p = w.product
            if not p:
                continue
            lines.append(f"{idx}. <b>{html.escape(p.brand)}</b> — {html.escape(p.title[:40])}\n   Now: ₹{p.current_price:,} | Final Bill: <b>₹{p.final_payable:,}</b> | ATL: ₹{p.all_time_low:,}")
            buttons.append([styled_btn(f"🔍 {p.brand} · ₹{p.current_price:,}", callback_data=f"open:{p.id}", style="primary")])
        buttons.append([styled_btn("🏠 Main Menu", callback_data="menu:home", style="success")])
        await reply_fn("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons[:16]))
    finally:
        db.close()


async def _send_alerts(chat_id: int, reply_fn):
    db = SessionLocal()
    try:
        alerts = db.query(Alert).filter(Alert.chat_id == chat_id, Alert.is_active == True).all()
        if not alerts:
            await reply_fn("Koi active alert nahi hai.", reply_markup=InlineKeyboardMarkup([[styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")]]))
            return
        buttons = []
        lines = ["<b>🔔 ❰ ACTIVE PRICE &amp; SIZE ALERTS ❱</b>\n"]
        for a in alerts:
            p = a.product
            pname = f"{p.brand} {p.title[:28]}" if p else f"Product #{a.product_id}"
            cond = f"≤ ₹{a.target_price:,}" if a.alert_type == "price" else f"Size {a.target_size} Restock"
            lines.append(f"• <b>{html.escape(pname)}</b> → {cond}")
            buttons.append([styled_btn(f"❌ Delete: {pname[:20]} ({cond})", callback_data=f"del_al:{a.id}", style="danger")])
        buttons.append([styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")])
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
        writer.writerow(["SKU", "Brand", "Title", "MRP", "SellingPrice", "AllTimeLow", "BestCoupon", "CouponSavings", "DeliveryFee", "PlatformFee", "FinalPayable", "InStockSizes", "URL"])
        for w in watches:
            p = w.product
            if not p:
                continue
            sizes = [s["size"] for s in json.loads(p.sizes_json or "[]") if s.get("in_stock")]
            writer.writerow([p.sku, p.brand, p.title, p.mrp, p.current_price, p.all_time_low, p.best_coupon_code, p.best_coupon_savings, p.delivery_fee, p.platform_fee, p.final_payable, "|".join(sizes), p.url])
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
            sizes = [s["size"] for s in json.loads(p.sizes_json or "[]") if s.get("in_stock")]
            rows.append(
                f"{_tex_escape(p.brand)} & {_tex_escape(p.title[:35])} & Rs.{p.current_price} & Rs.{p.all_time_low} & {_tex_escape(p.best_coupon_code or '-')} & Rs.{p.final_payable} & {_tex_escape(', '.join(sizes[:5]) or 'N/A')} \\\\"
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
            r"\textbf{Brand} & \textbf{Product} & \textbf{Price} & \textbf{ATL} & \textbf{Coupon} & \textbf{Final Bill} & \textbf{In-Stock Sizes} \\" "\n"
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
    await update.message.reply_text("⏳ Live Ajio price & stock check shuru ho raha hai...")
    count = await run_scheduled_checks(context)
    await update.message.reply_text(f"✅ Check complete! {count} product(s) updated.")


# ==================== MESSAGE HANDLERS ====================
async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    if not doc or not (doc.file_name or "").endswith(".json"):
        return
    if not _is_admin(update.effective_chat.id):
        await update.message.reply_text("⛔ Sirf Admin apna ajio_cookies.json upload kar sakta hai.")
        return
    tg_file = await doc.get_file()
    raw = await tg_file.download_as_bytearray()
    try:
        cookies = json.loads(raw.decode("utf-8"))
        if not isinstance(cookies, list):
            raise ValueError("JSON must be a list of cookie objects")
        save_cookies(cookies)
        await update.message.reply_text(
            f"✅ <b>{len(cookies)} Ajio session cookies saved!</b> Ab logged-in scraping active hai.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")]]),
        )
    except Exception as exc:
        await update.message.reply_text(f"❌ Invalid cookies JSON: {exc}")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    text = (update.message.text or "").strip()

    # 1) Interactive In-Bot Ajio Login Step 1: Mobile Number
    if chat_id in PENDING_LOGIN_PHONE:
        digits = re.sub(r"\D", "", text)
        if len(digits) == 12 and digits.startswith("91"):
            digits = digits[2:]
        if len(digits) != 10:
            await update.message.reply_text("❌ Valid 10-digit Indian mobile number bhejein (e.g. `9876543210`) ya /cancel_login karein.")
            return

        PENDING_LOGIN_PHONE.discard(chat_id)
        wait_msg = await update.message.reply_text(f"⏳ Ajio open karke <b>+91 {digits}</b> par OTP bheja ja raha hai...", parse_mode=ParseMode.HTML)

        session = AjioLoginSession(chat_id)
        ACTIVE_SESSIONS[chat_id] = session
        ok, msg, shot = await session.start_and_send_otp(digits)
        if not ok:
            ACTIVE_SESSIONS.pop(chat_id, None)
        await wait_msg.edit_text(msg, parse_mode=ParseMode.HTML)
        if shot:
            await update.message.reply_photo(photo=io.BytesIO(shot), caption="📸 Ajio Live Screen")
        return

    # 2) Interactive In-Bot Ajio Login Step 2: OTP Verification
    if chat_id in ACTIVE_SESSIONS and ACTIVE_SESSIONS[chat_id].step == "waiting_otp":
        otp = re.sub(r"\D", "", text)
        if not (4 <= len(otp) <= 8):
            await update.message.reply_text("❌ Valid 4 ya 6 digit OTP bhejein (ya /cancel_login karein).")
            return

        wait_msg = await update.message.reply_text("⏳ OTP verify karke Ajio session cookies save ki ja rahi hain...")
        session = ACTIVE_SESSIONS.pop(chat_id)
        ok, msg, shot = await session.verify_otp_and_save(otp)
        await wait_msg.edit_text(
            msg,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[styled_btn("🏠 Main Menu", callback_data="menu:home", style="success")]]),
        )
        if shot:
            await update.message.reply_photo(photo=io.BytesIO(shot), caption="📸 Post-Login Ajio Screen")
        return

    # 3) Custom Target Price Input
    if chat_id in PENDING_PRICE_INPUT and text.isdigit():
        pid = PENDING_PRICE_INPUT.pop(chat_id)
        target = int(text)
        db = SessionLocal()
        try:
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                db.add(Alert(chat_id=chat_id, product_id=p.id, alert_type="price", target_price=target, is_active=True))
                db.commit()
                await update.message.reply_text(
                    f"✅ <b>Price Alert Active!</b>\n{html.escape(p.brand)} — {html.escape(p.title)}\nTarget: ≤ <b>₹{target:,}</b>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")]]),
                )
        finally:
            db.close()
        return

    # 4) Single or Bulk Ajio URL Tracking
    urls = extract_all_ajio_urls(text)
    if not urls:
        await update.message.reply_text(
            "Koi bhi Ajio product link paste karein (single ya bulk mein 25 links tak) ya menu use karein:",
            reply_markup=main_menu_keyboard(),
        )
        return

    urls = urls[:25]
    status_msg = await update.message.reply_text(
        f"🔎 <b>{len(urls)} Ajio link(s)</b> mile! Live price, sizes, coupons &amp; final bill fetch ho raha hai...",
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
                await asyncio.sleep(1.5)
    finally:
        db.close()

    if len(urls) == 1 and success:
        p = success[0]
        await status_msg.edit_text(format_product_card(p), parse_mode=ParseMode.HTML, reply_markup=product_keyboard(p))
        return

    lines = [f"<b>✅ Bulk Track Complete ({len(success)}/{len(urls)} added):</b>\n"]
    buttons = []
    for p in success:
        lines.append(f"• <b>{html.escape(p.brand)}</b> — {html.escape(p.title[:35])} | Bill: <b>₹{p.final_payable:,}</b>")
        buttons.append([styled_btn(f"🔍 Manage {p.brand} (₹{p.current_price:,})", callback_data=f"open:{p.id}", style="primary")])
    if failed:
        lines.append(f"\n⚠️ <b>Failed ({len(failed)}):</b> {html.escape(failed[0][1][:160])}")
        buttons.append([styled_btn("🔐 Ajio Account Login (OTP)", callback_data="menu:login", style="success")])
    buttons.append([styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")])

    await status_msg.edit_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons[:14]))


# ==================== CALLBACK HANDLER ====================
async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    chat_id = q.message.chat_id
    parts = (q.data or "").split(":")
    action = parts[0]

    db = SessionLocal()
    try:
        if action == "login" and parts[1] == "cancel":
            PENDING_LOGIN_PHONE.discard(chat_id)
            sess = ACTIVE_SESSIONS.pop(chat_id, None)
            if sess:
                await sess.close()
            await q.message.reply_text("❌ Ajio login cancelled.", reply_markup=InlineKeyboardMarkup([[styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")]]))

        elif action == "menu":
            sub = parts[1]
            if sub == "home":
                await q.message.reply_text(main_menu_text(chat_id), parse_mode=ParseMode.HTML, reply_markup=main_menu_keyboard())
            elif sub == "login":
                await _prompt_ajio_login(chat_id, q.message.reply_text)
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
                cnt = await run_scheduled_checks(context)
                await q.message.reply_text(f"✅ Done! {cnt} product(s) refreshed.")
            elif sub == "speed":
                cur = _get_interval_minutes(db)
                await q.message.reply_text(
                    f"⏱️ <b>Auto-Check Speed Control</b>\nCurrent interval: <b>Every {cur} minute(s)</b>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=speed_keyboard(cur),
                )

        elif action == "speed":
            mins = max(1, int(parts[1]))
            set_setting(db, "check_interval_minutes", str(mins))
            reschedule_monitor_job(context.application, mins)
            await q.message.edit_text(
                f"✅ <b>Check Speed Updated: Every {mins} min!</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=speed_keyboard(mins),
            )

        elif action == "open":
            p = db.query(Product).filter(Product.id == int(parts[1])).first()
            if p:
                await q.message.reply_text(format_product_card(p), parse_mode=ParseMode.HTML, reply_markup=product_keyboard(p))

        elif action == "refresh":
            p = db.query(Product).filter(Product.id == int(parts[1])).first()
            if p:
                try:
                    p = await upsert_and_scrape_product(db, p.url, chat_id=chat_id)
                    await q.message.edit_text(format_product_card(p), parse_mode=ParseMode.HTML, reply_markup=product_keyboard(p))
                except Exception as exc:
                    await q.message.reply_text(f"❌ Refresh error: {exc}")

        elif action == "bill":
            p = db.query(Product).filter(Product.id == int(parts[1])).first()
            if not p:
                return
            coupons = json.loads(p.coupons_json or "[]")
            delivery_cfg, free_min_cfg, platform_cfg = _get_fee_config(db)
            bill = calculate_final_bill(p.current_price, coupons, delivery_cfg, free_min_cfg, platform_cfg)
            c_list = "\n".join(f"• <code>{html.escape(c['code'])}</code>: {html.escape(c['description'][:90])}" for c in coupons[:5]) or "• Koi active coupon detect nahi hua."
            deliv_note = f"₹0 (FREE ≥ ₹{free_min_cfg})" if bill["delivery_fee"] == 0 else f"₹{bill['delivery_fee']} (Free on ₹{free_min_cfg}+)"
            msg = (
                f"🧾 <b>❰ FINAL CHECKOUT BILL ❱</b>\n"
                f"<b>{html.escape(p.brand)} — {html.escape(p.title)}</b>\n"
                f"<blockquote>"
                f"• MRP: <s>₹{p.mrp:,}</s>\n"
                f"• Selling Price: <b>₹{bill['selling_price']:,}</b>\n"
                f"• Best Coupon ({html.escape(bill['best_coupon_code'] or 'None')}): <b>- ₹{bill['best_coupon_savings']:,}</b>\n"
                f"• Delivery Charge: <b>{deliv_note}</b>\n"
                f"• Platform / Convenience Fee: <b>+ ₹{bill['platform_fee']}</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"💳 <b>FINAL PAYABLE: ₹{bill['final_payable']:,}</b>"
                f"</blockquote>\n"
                f"<blockquote expandable><b>🎟️ SCRAPED COUPONS / OFFERS</b>\n{c_list}</blockquote>"
            )
            await q.message.reply_text(msg, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[styled_btn("🛒 Buy on Ajio", url=p.url, style="success")]]))

        elif action == "graph":
            pid, days = int(parts[1]), int(parts[2])
            p = db.query(Product).filter(Product.id == pid).first()
            if not p:
                return
            snaps = db.query(PriceSnapshot).filter(PriceSnapshot.product_id == pid).order_by(PriceSnapshot.recorded_at.asc()).all()
            points = [(s.recorded_at, s.selling_price) for s in snaps] or [(datetime.now(timezone.utc), p.current_price)]
            png_bytes = generate_price_chart_png(p.brand, p.title, points, days=days)
            await q.message.reply_photo(
                photo=io.BytesIO(png_bytes),
                caption=f"📊 {p.brand} — {p.title[:45]} ({days}D History)\nNow: ₹{p.current_price:,} | ATL: ₹{p.all_time_low:,}",
            )

        elif action == "al_price":
            pid = int(parts[1])
            p = db.query(Product).filter(Product.id == pid).first()
            if not p:
                return
            PENDING_PRICE_INPUT[chat_id] = pid
            p10 = max(1, int(round(p.current_price * 0.90)))
            p20 = max(1, int(round(p.current_price * 0.80)))
            kb = InlineKeyboardMarkup(
                [
                    [styled_btn(f"-10% (₹{p10:,})", callback_data=f"set_p:{pid}:{p10}", style="primary"),
                     styled_btn(f"-20% (₹{p20:,})", callback_data=f"set_p:{pid}:{p20}", style="primary")],
                    [styled_btn(f"🔥 All-Time Low (₹{p.all_time_low:,})", callback_data=f"set_p:{pid}:{p.all_time_low}", style="success")],
                ]
            )
            await q.message.reply_text(
                f"📉 <b>{html.escape(p.brand)}</b> ka target price select karein ya sidha number type karein (e.g. <code>1499</code>):",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )

        elif action == "set_p":
            pid, target = int(parts[1]), int(parts[2])
            PENDING_PRICE_INPUT.pop(chat_id, None)
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                db.add(Alert(chat_id=chat_id, product_id=pid, alert_type="price", target_price=target, is_active=True))
                db.commit()
                await q.message.reply_text(f"✅ Alert set! Jab <b>{html.escape(p.brand)}</b> ≤ <b>₹{target:,}</b> hoga, turant message aayega.", parse_mode=ParseMode.HTML)

        elif action == "al_size":
            pid = int(parts[1])
            p = db.query(Product).filter(Product.id == pid).first()
            if not p:
                return
            sizes = json.loads(p.sizes_json or "[]")
            oos = [s["size"] for s in sizes if not s.get("in_stock")]
            if not oos:
                await q.message.reply_text("✅ Is product ke saare sizes abhi In Stock hain (ya size info nahi mili).")
                return
            kb = InlineKeyboardMarkup([[styled_btn(f"🔔 Notify when {sz} is back", callback_data=f"set_sz:{pid}:{sz}", style="success")] for sz in oos[:10]])
            await q.message.reply_text("Kaunse Out-of-Stock size ka restock alert lagana hai?", reply_markup=kb)

        elif action == "set_sz":
            pid, sz = int(parts[1]), parts[2]
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                db.add(Alert(chat_id=chat_id, product_id=pid, alert_type="restock", target_size=sz, is_active=True))
                db.commit()
                await q.message.reply_text(f"✅ Size Restock Alert set! Size <b>{html.escape(sz)}</b> back in stock hote hi message aayega.", parse_mode=ParseMode.HTML)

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
            await q.message.reply_text("❌ Alert delete ho gaya.")
    finally:
        db.close()


# ==================== SCHEDULED BACKGROUND MONITOR ====================
async def run_scheduled_checks(context: ContextTypes.DEFAULT_TYPE) -> int:
    db = SessionLocal()
    checked = 0
    now = datetime.now(timezone.utc)
    try:
        products = db.query(Product).all()
        for prod in products:
            try:
                prod = await upsert_and_scrape_product(db, prod.url)
                checked += 1
            except Exception as exc:
                logger.warning("Failed checking SKU %s: %s", prod.sku, exc)
                continue

            sizes = json.loads(prod.sizes_json or "[]")
            in_stock_sizes = {s["size"] for s in sizes if s.get("in_stock")}
            alerts = db.query(Alert).filter(Alert.product_id == prod.id, Alert.is_active == True).all()

            for al in alerts:
                if al.last_triggered_at:
                    last_dt = al.last_triggered_at.replace(tzinfo=timezone.utc) if al.last_triggered_at.tzinfo is None else al.last_triggered_at
                    if (now - last_dt) < timedelta(hours=6):
                        continue

                reason = ""
                if al.alert_type == "price" and al.target_price and prod.current_price <= al.target_price:
                    reason = f"📉 <b>PRICE DROP ALERT!</b> Now ₹{prod.current_price:,} (Target ≤ ₹{al.target_price:,})"
                elif al.alert_type == "restock" and al.target_size and al.target_size in in_stock_sizes:
                    reason = f"👟 <b>SIZE BACK IN STOCK!</b> Size {html.escape(al.target_size)} available at ₹{prod.current_price:,}"

                if not reason:
                    continue

                msg = f"🔔 {reason}\n\n" + format_product_card(prod)
                try:
                    await context.bot.send_message(
                        chat_id=al.chat_id,
                        text=msg,
                        parse_mode=ParseMode.HTML,
                        reply_markup=product_keyboard(prod),
                    )
                    al.last_triggered_at = now
                    db.commit()
                except Exception as exc:
                    logger.warning("Failed sending alert to %s: %s", al.chat_id, exc)

            await asyncio.sleep(1.5)
    finally:
        db.close()
    return checked


def main():
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing in .env!")

    init_db()
    start_health_server()

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("login", cmd_login))
    app.add_handler(CommandHandler("cancel_login", cmd_cancel_login))
    app.add_handler(CommandHandler("logout_ajio", cmd_logout_ajio))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("alerts", cmd_alerts))
    app.add_handler(CommandHandler("setfees", cmd_setfees))
    app.add_handler(CommandHandler("setinterval", cmd_setinterval))
    app.add_handler(CommandHandler("export_csv", cmd_export_csv))
    app.add_handler(CommandHandler("export_latex", cmd_export_latex))
    app.add_handler(CommandHandler("checknow", cmd_checknow))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    db = SessionLocal()
    try:
        interval_min = _get_interval_minutes(db)
    finally:
        db.close()
    reschedule_monitor_job(app, interval_min)

    logger.info("AjioPulse Pro Telegram Bot started (Check Speed: %s min)!", interval_min)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
